# 长任务结果被吞、救援抢占与 serve 取证：修复方案

分支：`fix/long-task-result-and-rescue`（基线 `feat/ack-status-observability`，不直接改 `main`）。

这份文档只讲四件事，每件都有复现或代码依据：

1. 长任务的最终结果会被静默吞掉（`main` 就存在，`feat/ack-status-observability` 没修，还留着冲突指令）。
2. 120 s 固定阈值会在长任务执行中唤醒救援 worker，抢在真正干活的 worker 前面发回复。
3. serve 取证粒度不够：1 小时心跳对 20–40 分钟一次的死亡几乎采不到样本。
4. 同一个超时概念散在三处（hook、prepare、prompt），必然漂移。

**非目标**：常驻 worker、隔夜第一条、linger 30/60、图片入站、serve 死因定性。这些要么是需要先做寿命测试的产品决策，要么依赖本分支的取证结果。

---

## 一、问题一：长任务的结果被吞

### 现象与复现

`send_replies.py` 对每条消息做终态去重：一旦某个 `message_id` 进入 `processed.json`，之后同 id 的回复一律 skip。而原来的 worker prompt 明确要求：

> if it will take a while, first write a brief reply to `replies.jsonl` and run `send_replies.py`, then continue the work and send the result the same way.

这条指令发出去的“稍等，我在做”是一条**没有 `kind` 的终态行**，发完就把消息标成已处理；等真正的结果写进 `replies.jsonl`，它会被当成重复回复丢掉。

摘桩测试（`main` 与分支结果一致）：

```
run1: {"sent": ["L1"], ...}                      # “收到，稍后给结果”
run2: {"sent": [], "skipped": ["L1"], ...}       # 【真正的完整结果】被 skip
实际发出: ['收到，我开始做了，稍后给结果。']
```

用户视角：微信里只看到一句“我在做”，报告永远不来。项目越适合长任务，这个 bug 命中率越高。

### 修复

只改 prompt，不动发送层去重（去重是 2026-12-02 01:31 重复发送事件的产物，不能放松）：

- 删掉“先发 brief reply 再发结果”整句。
- 明确写：没有 `kind` 的行就是终态，会标 processed，后续同 id 回复会被丢弃，并把这个复现写进 prompt 作为说明。
- 长任务一律用 `kind=status` 报进度，最终结果只发一次终态。

### 为什么不改成“允许同 id 多条终态”

那会直接拆掉防重复发送的地基。01:31 的事故是两个 worker 对同一条消息各写了一份文本，两路都发出；允许同 id 多条终态正是那次的成因。正确做法是保证“一条消息只有一条终态”，而不是放宽去重。

---

## 二、问题二：120 s 救援抢占长任务

### 机制

`feat/ack-status-observability` 把救援逻辑改成“`processing` 超过 120 s 没更新 = worker 死了，立刻唤醒救援”。但 `processing` 的时间戳只在 prepare 时写一次，worker 干活期间不会更新——**“活着但很忙”和“已经死了”在数据上完全一样**。

后果链：任务超过 120 s → 每 120 s 唤醒一个新 worker → 新 worker 读到同一个 `to_reply.json` → 它可能先发一条终态回复 → 触发问题一 → 原 worker 的真结果被丢弃。

### 修复：worker 心跳

新增 `touch_processing.py`：worker 在自己还在干活时刷新 `processing[mid]`。

- 只刷新已存在的 mark，不会凭空创建（创建等于谎报“有人接管了”）。
- 拿 `.state.lock`，与 prepare / send 的写入串行。
- 任何异常都返回 0，心跳失败绝不能连累任务本身。

prompt 增加两条要求：

- 任务运行期间每约 60 秒跑一次 `touch_processing.py <message_id>`。
- 在跑任何预计阻塞超过 90 秒的单条命令之前也刷新一次——命令阻塞时刷不了心跳。

### 阈值为什么是 240 s

窗口必须同时满足两个约束：

- **下限**：大于心跳间隔（60 s）加抖动，否则正常 worker 会被误判。
- **下限二**：大于最长的一次阻塞工具调用。Muse 的工具调用经常几分钟，这段时间 worker 无法刷心跳，窗口太短必然误判。

代价是：worker 真死时，救援从 120 s 变成最多 240 s。这是个明确的取舍——**晚 2 分钟救回，好过每 2 分钟被抢一次、结果还丢了**。而且现在即时确认已经保证用户不会面对纯静默。

三个数字（`stale_secs` / `worker_touch_secs` / `serve_heartbeat_secs`）集中在 `bridge_config.json`，`prepare_reply.py`、hook 脚本、`bridge.py` 都从这里读。原来 hook 的 600 s 抑制和 prepare 的 120 s 过期就是各写各的，才让卡死消息最多等 10 分钟。

---

## 三、问题三：serve 取证

| 项 | 原值 | 新值 | 理由 |
|---|---|---|---|
| 心跳间隔 | 3600 s | 60 s（可配） | 12-02 上午 20–40 分钟死一次，1 小时心跳几乎不落点，等于没采 |
| 心跳内容 | PID + RSS | PID + RSS + cgroup `oom_kill` | OOM 是 SIGKILL，不留 traceback，只有这个计数和 dmesg 能定性 |
| 退出记录 | 无 | `exiting; code=<code>` | 区分正常退出码与异常退出 |
| 退避期间 | 心跳可能断档 | 每次退避睡眠后补一次心跳 | 避免把“连续失败重试”误读成“进程卡死” |
| 启动/退出 | 有 PID | 保留 | 与日志时间对齐 |

`_cgroup_oom_kills()` 依次尝试 cgroup v2 的 `/sys/fs/cgroup/memory.events` 和 v1 的 `memory.oom_control`，读不到就记 `n/a`，不影响主循环。

**这仍然只是取证，不是定性。** 定性还需要一步：看 `dmesg -T | grep -i oom`，或把 serve 交给 systemd（`Restart=always`）记下每次的退出码/信号。心跳只能告诉你“死前内存涨没涨、有没有被 OOM 计数”，两者互补。

---

## 四、问题四：ack 写入的锁竞争

hook 往 `replies.jsonl` 追加 ack 时不持锁，而 `send_replies.py` 是在 `.state.lock` 下“读取 → 截断”。追加如果正好落在这个窗口里，会被截断直接吃掉：确认不发出，也没有任何重试。

修复：hook 用同一个 `.state.lock` 加 `flock` 后再追加（`flock` 不可用时退化为无锁追加，只影响这一请求的可靠性）。顺手把 `( ... & ) || log` 这个永远返回 0 的写法拆开，`setsid` 不存在时回退到 `nohup`。

---

## 五、逐文件改动

| 文件 | 改动 |
|---|---|
| `bridge_config.json`（新） | 三个超时参数的唯一来源，含解释性 `_comment` |
| `touch_processing.py`（新） | worker 心跳，刷新已有 `processing` 时间戳，加锁、永不失败 |
| `prepare_reply.py` | `STALE_SECS` 从 120 改为从 `bridge_config.json` 读取（默认 240） |
| `hooks/wechat-clawbot-inbox.sh` | 新鲜窗口与 120 s 防抖统一读配置；ack 追加加 `flock`；`setsid` 回退；启动失败可记录 |
| `hooks/wechat-clawbot-inbox.json` | 删“先发简报再发结果”；加终态语义说明、心跳要求；`poll_interval_secs` 保持 5 |
| `bridge.py` | 心跳 60 s、含 cgroup OOM 计数、退避后补心跳、退出码记录；配置读取失败静默回默认 |
| `README.md` | 增加“分支”一节，指向两份方案文档 |

未改 `send_replies.py`：本分支不动发送层语义，降低回滚面。

---

## 六、验证

### 已跑（桩环境，不联网）

发送层 20 项、`prepare_reply` 6 项全部通过，覆盖：hook 端到端 12 项是在桩 HATCH_HOOK_RUNTIME 下手工跑过的场景（新消息唤醒并发出 1 条 ack、新鲜 processing 不重复唤醒、同集合 4 分钟内防抖、过期触发救援、救援不重复 ack、两条消息合并成一条 ack），验证脚本未入库——仓库 `tests/` 目前只有 `tests/test_contract.py`。

- ack 成功不标 processed、不删 to_reply、记入 `acked.json`
- ack 确定失败重排、送达未知不重排
- ack 先于终态、重复 ack 只发一次、已 processed 的迟到 ack 跳过
- status 不标 processed、final 照常标 processed
- prepare 的 `added` 首次正确、重跑为空、过期时间戳刷新、已处理任务移除
- 两个进程并发抢同一条 ack / final 均只发一次
- hook：新消息唤醒并端到端发出 1 条 ack、新鲜 processing 不重复唤醒、同集合 4 分钟内防抖、过期触发救援、救援不重复 ack、两条消息合并成一条 ack

### 本分支新增，需要补跑

1. `touch_processing.py`：有 mark 时刷新、无 mark 时进 `unknown` 且不创建、并发写不坏 JSON、缺 `processing.json` 时返回 0。
2. 心跳生效链路：prepare 后 90 s 内跑 touch → hook 不唤醒；270 s 不 touch → hook 唤醒。
3. 配置漂移：把 `stale_secs` 改成 60，hook 与 prepare 必须同时按 60 判断（这是原来 600/120 那类 bug 的回归测试）。
4. serve：桩服务 + SIGINT，确认心跳行含 `oom_kill` 字段、退避期间心跳不断档、`exiting; code=0` 出现。
5. prompt 回归：一条“长任务”消息走完整链路，确认用户最终收到真结果，而不是只有 status。

### 上线顺序

`bridge_config.json` + `touch_processing.py`（纯新增，零行为变化）→ `bridge.py`（只加日志）→ hook 与 prepare（窗口 120→240）→ prompt（终态语义 + 心跳）。每步单独观察一轮，不做批量切换。

部署后必须造一条 fake 长任务消息走完整链路，确认：`processed.json` 里最终有该 id、`to_reply.json` 清空、用户端收到的是结果而不是“我在做”。

---

## 七、风险与回滚

| 改动 | 风险 | 回滚 |
|---|---|---|
| prompt 删“先发简报” | worker 可能长时间静默（只有 status） | 恢复原句；但会同时恢复吞结果 |
| 心跳 + 240 s 窗口 | 真死时救援慢 2 分钟；worker 阻塞超 4 分钟仍可能被误判 | 把 `stale_secs` 调回 120（会恢复抢占风险） |
| `touch_processing.py` | 与 prepare 抢锁，极端情况下短暂阻塞（毫秒级） | 删脚本，prompt 去掉心跳要求 |
| hook 加 `flock` | 锁被长时间占用时 hook 阻塞（send 只在认领/结算瞬间持锁） | 走 `flock` 不可用分支 |
| serve 心跳 60 s | 日志量约 1440 行/天 | 调大 `serve_heartbeat_secs`；建议按天轮转 |

全局：每步改坏就 revert 单文件 + 跑一次 fake 长任务全流程，确认 `processed` / `to_reply` 状态正常再继续。

---

## 八、还没解决、需要单独决策的

1. **冷启动 19–108 s**：桥代码碰不到，必须先做 worker 启动打点（唤醒→启动 / 启动→发出），否则后续优化没有基线。
2. **隔夜第一条**：只有常驻 worker 能覆盖 8 小时，需要先测“一个 worker 能活多久、上下文和额度能否承受”。
3. **linger 30/60**：只改 prompt 两个数字即可，但 08:56 漏接未破案，延长一个还会漏的 watcher 意义有限，建议先破案。
4. **serve 死因**：本分支只保证证据不再被覆盖；定性还需 `dmesg` 或 systemd 退出码。