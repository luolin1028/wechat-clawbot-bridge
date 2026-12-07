# 2026-12-07 三个并行分支的汇总评审

基线：`origin/main` @ `9e2280e`。评审时间：2026-12-07 14:06（上海时间）。

13:00–14:00 之间并行出现三个分支，都在改发送层/serve 层。本文件汇总各自内容、相互冲突、
已验证的缺陷与残留优化项。本文所在分支 `fix/retry-queue-self-contained` 基于
`origin/review/optimizations-batch1`，并修掉了其中一个跨模块缺陷。

## 一、三个分支各自做了什么

| 分支 | 提交 | 测试 | 核心内容 |
|---|---|---|---|
| `fix/media-retry-claim-timeout-dedupe` | `c4d095e` | 76 绿 | 媒体重试认领改为整批计价 + 每条发送前刷新租约、发完立即写回；媒体超时 360→420s；HTTP 4xx 判定确定未发、5xx 判定 unknown；认领键带上媒体路径，同消息两张同类型图都能发出 |
| `fix/send-loss-hardening` | `c579861` | 78 绿 | journal 写失败则本轮不认领；认领不再整文件清空（他人持有认领的行留在 replies.jsonl，崩溃可恢复）；`processed.json` 损坏时 claim/settle/入口全部 fail-closed，hook 见 prepare 退出码 2 保持 silent；settle 先写 media_retry/replies 再写 processed；终态行查不到联系人改为计数入队后写 `dropped-no-contact` |
| `review/optimizations-batch1` | `2318108`、`2b9aaa8` | 68 绿 | P0：`ack_immediate` 代码默认改 False、AGENTS 的 stale_secs 240→120、删 cmd_status 多余读；P1：`bridge.log` 轮转、心跳带 free_mb、`trigger_sender` 子进程 poll 回收、`compact_inbox()` 归档已处理 inbox 行、`clean_images()` 按 TTL 清理、新增 `bridge.py maintain`；超时常量收进 config |

三个分支的测试在 Linux 上都实测通过（`review` 分支作者在 Windows 上未能跑，我这边跑过）。

## 二、相互冲突（必须先定合并顺序）

| 组合 | 结果 |
|---|---|
| `send-loss-hardening` + `optimizations-batch1` | 可自动合并 |
| `media-retry-claim-timeout-dedupe` + `optimizations-batch1` | `send_state.py` 冲突 |
| `media-retry-claim-timeout-dedupe` + `send-loss-hardening` | `send_deliver.py`、`send_settle.py` 冲突 |

建议顺序：**先 `review/optimizations-batch1`（含本修复）→ 再 `fix/send-loss-hardening`（可自动合并）→ 最后把 `fix/media-retry-claim-timeout-dedupe` rebase 上来手工解冲突**。
理由：A 与 B 在改同一批不变量（认领租期、媒体重试的 settle 时机、认领键构成），谁后合谁负责把三方语义对齐；把冲突集中在一次解决最省。

## 三、本分支修掉的已验证缺陷：归档把媒体重试的联系人一起搬走

**跨模块交互缺陷，不是任何一方单独能看出来的。**

`review` 分支新增的 `compact_inbox()` 会把 `processed.json` 里已处理消息的 inbox 行搬进
`inbox.old.jsonl`。但媒体重试队列的存在前提正是「消息已关单、只是那张图没发出去」：
`load_lookup()` 只读 `inbox.jsonl`，行被归档后重试就查不到收件人。

实测复现（构造「文本已发出 + 图片失败入队」，跑一次 `compact_inbox()`）：

```
① compact_inbox 归档行数 = 1 | inbox 剩余 = 0
② 第1次重试 sent=[] kept=['m9']
   第2次重试 sent=[] kept=['m9']
   第3次重试 sent=[] kept=[] dropped=['m9']
③ unconfirmed 记录: ['media-dropped']
```

结果：那张图永远发不出去，而且消息已关单，不会有人重新 compose——用户只收到文本。
更糟的是 `compact_inbox()` 挂在 serve 启动和每日 `maintain`，属于必然触发的路径。

**修复（两处一起做）：**

1. 入队时把收件人写进条目：`queue_media_retry(rows, rc, lookup)` 存 `to_user_id` /
   `context_token`；`drain_media_retry` 在 inbox 查不到时回退到条目自带值 → 队列自包含，
   不再依赖 inbox 是否被归档。
2. `compact_inbox()` 跳过仍被引用的行：`media_retry.jsonl`、`to_reply.json`、
   `sending.json` 未过期认领里的 message_id 一律不归档
   （新增 `_referenced_message_ids()`）。

第 2 点是必要的补充：即使条目自带联系人，worker 侧仍可能按 message_id 回查 inbox。

**验证：** 新增 4 项测试；回退本修复后 4 项全部报错，加上后全绿。全量
`python3 tests/test_contract.py` → **72 项通过**。

## 四、对另两个分支的具体意见（未替他们改）

### A. `media-retry-claim-timeout-dedupe` 的 HTTP 状态分类建议再收一档

该分支把 `_classify_send_error` 改成「4xx（含 408/429）= 确定未发，可重试；5xx = unknown，不重试」。
方向对（旧逻辑一律 4xx/5xx 都算未发，会在网关已转发后重发），但有两个边界值得改：

- **408 不该算「确定未发」**：408 是服务端等待超时，请求可能已进入业务处理，重试会重复发送。
  建议 408（以及 425）归 unknown，429 与 400/401/403/404 保持 not-sent。
- **502/503 归 unknown 的代价是静默丢回复**：这两个码通常表示上游根本没收到请求，
  按 unknown 处理等于消息标已处理、永不重试。若接受「宁丢不重」的契约，至少要让它进
  `unconfirmed_sends.jsonl` 留痕（`send-loss-hardening` 的 dropped-no-contact 正是这个思路），
  而不是只落在 stdout 的 unknown 列表里。

### B. `send-loss-hardening` 的一处措辞与一处顺序

- 「其他进程持有认领的行留在文件里」让认领后崩溃可恢复，是本轮最有价值的改动；
  但 `replies.jsonl` 从此不再被认领动作清空，需要确认 `deliver()` 之后没有别处仍假设「认领即从文件消失」。
- settle 里 `media_retry`/`replies` 先写、`processed` 后写是对的；
  注意 `queue_media_retry` 目前在 settle 的锁内被调用，合并本分支的自包含条目时别把联系人写丢。

### C. `optimizations-batch1` 其余改动的观察

- `trigger_sender` 用模块级列表 + 主循环 `poll()` 回收子进程，避开了 `SIGCHLD=SIG_IGN`
  破坏 `subprocess.run` 取 returncode 的坑，是对的。
- `log()` 轮转标注了「跨进程竞态，最多丢一行日志」，可接受。
- `clean_images()` 按 mtime 删除 7 天前的入站图片：若一条消息卡住超过 7 天且
  `to_reply.json` 里仍引用 `image_paths`，worker 会读不到图。**本分支已一并修掉**
  （新增 `_referenced_image_paths()`，被待办任务引用的图片不论多久都不删）。
- `_sd_notify` 仍每心跳调用（cron 方案下是 no-op），他们已把清理列进 P3-2 未做。

## 五、残留优化项（按性价比）

1. **serve.log 没人轮转**：`bridge.py` 的 `log()` 轮转的是 `bridge.log`；serve 的 stdout 重定向到
   `serve.log`，只增不减，而看门狗每 120 秒 `grep` 整个 `serve.log` 找心跳。文件涨到几十 MB 后
   看门狗自己会变慢。建议二选一：看门狗改读 `bridge.log`（同一份内容，且已轮转），或给 serve.log 加轮转。
2. **看门狗时间解析仍依赖日志格式**：本仓库已把时区固定在进程内（`force_utc_logging`），
   但 `date -d` 解析失败时回退 0 → 判为 wedged → 重启。建议解析失败单独记一行，与「真的过期」区分开。
3. **`maintain()` 只在 serve 启动跑**：serve 约每 2 小时重启一次，所以实际会周期执行；
   但每次启动都做全量 inbox 扫描 + 图片目录遍历，重启频繁时是重复开销。建议加个「距上次 maintain
   不足 N 小时就跳过」的标记文件。
4. **`send_state.py` 与 `bridge.py` 的超时常量现在有两份定义**（`SEND_TIMEOUT_*` 在 state，
   `MEDIA_DOWNLOAD_TIMEOUT` 在 bridge）；A 分支还要再改媒体超时。合并前先把它们统一从 config 读，
   否则三个分支各改一处，下一轮又要对表。
5. **`docs/plan-review-optimizations.md` 里 P2-1（X-WECHAT-UIN 每请求随机）仍未核实**，
   这是唯一可能影响风控权重的未知项，值得优先做一次上游对照。
6. 老三样：语音/文件/视频入站（本分支的 `media_probe.jsonl` 已在等真实样本）、
   worker 冷启动、隔夜首条。

## 六、本分支改动清单

| 文件 | 改动 |
|---|---|
| `send_deliver.py` | `queue_media_retry(..., lookup=None)` 写入收件人；`drain_media_retry` 回退到条目自带收件人 |
| `send_settle.py` | `settle(..., lookup=None)` 透传给 `queue_media_retry` |
| `send_replies.py` | 调用 settle 时传入 lookup |
| `bridge.py` | 新增 `_referenced_message_ids()` / `_referenced_image_paths()`；`compact_inbox()` 跳过被引用行、`clean_images()` 跳过被引用图片；补 3 个状态文件路径常量 |
| `tests/test_contract.py` | 新增 5 项回归测试（共 73 项） |
| `docs/plan-review-optimizations.md` 之外 | 新增本文件 |
