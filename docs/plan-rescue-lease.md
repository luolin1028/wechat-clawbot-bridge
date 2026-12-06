# 救援租约与发送可靠性（fix/rescue-lease-and-send-durability）

基线：`origin/fix/leftover-issues`（2026-12-06 最新，尚未合入 `main`）。
日期：2026-12-06（上海时间）。

本次只做六件事，每件都对着一条已记录的真机现象，不新增机制。

---

## 一、拉取后看到的仓库状态

`main` 已经收进 12-02 的三支（`feat/ack-status-observability`、`fix/long-task-result-and-rescue`、
`fix/documented-problems-solution`），并叠了 12-06 的分级上下文、linger 心跳、systemd 单元、
serve 写保护与消息级异常隔离。`fix/leftover-issues` **没有**合进 `main`（领先 4 个提交：
单实例锁、消息循环内心跳、stale 回退值统一、对应测试）。README 原先写“已合进 main”与事实不符，
本分支一并更正。

`main` 当前的关键取值：`stale_secs=120`、`worker_touch_secs=60`、`linger_heartbeat_secs=30`、
`ack_immediate=false`。

---

## 二、问题与修复

### ① 长调用被判死，反复救援（README 已记录：97 分钟里每 240 秒一次）

心跳只在 worker 能执行 exec 的时候写。一条 5 分钟的命令把 worker 卡住，`processing` 就停止更新，
窗口一过 hook 判定“worker 死了”，唤醒救援 worker。窗口调大只是把问题推后：调到 600 秒，
死 worker 的救援就要等 6 分钟。

**修复：心跳租约。** `touch_processing.py --for N <id>` 把时间戳写到 `now + N`（上限 1800 秒），
hook 的判据仍是 `value > now - stale`，未来时间戳天然满足，于是整个阻塞窗口都算“活着”。
worker prompt 要求在预计阻塞超过 90 秒的命令之前用租约形式，写入“预计秒数 + 60”。
窗口保持 120 秒不动——救援时效不变，长调用也不再误判。

### ② 发送期间心跳断档，活 worker 被当成死 linger

`reply_and_linger.py` 只在三个步骤边界刷新 `linger_alive.json`。一次媒体发送实测 95 秒
（STATE.md），超过 30 秒的判定窗口，hook 于是认为 linger 已死，为一条正在处理的消息唤醒救援 worker。

**修复：** 该进程内起一个后台线程，按 `linger_heartbeat_secs/2` 的频率持续刷新，进程退出时停。
判定逻辑不变，只是心跳不再依赖“worker 下一步恰好在哪”。

### ③ 固定 300 秒的父超时可能掐断多消息/媒体批次

`send_replies.py` 对每条回复给 180 秒，而 `reply_and_linger.py` 固定 300 秒。两条消息或一条媒体
就可能被中途 kill。被 kill 的发送是最坏情况：这批回复已经被认领并截断出 `replies.jsonl`，**直接丢失**。

**修复：** 发送超时按批次行数计算 `120 + 180 × n`，上限 1800 秒；`n` 在发送前从 `replies.jsonl` 统计。

### ④ 三个 `atomic_write` 没有 fsync

断电可能留下空文件，而空 `processed.json` 会让所有历史消息重新回复一遍。已在
`send_replies.py`、`prepare_reply.py`、`touch_processing.py` 三处补 `flush + fsync` 再 rename。

### ⑤ serve 写盘失败后空转

`append_inbox_entry` 失败时 `advance_cursor=False` 然后 `continue`，下一轮立刻重新长轮询，
同一批消息被反复重投。磁盘满时会变成对 iLink 服务器的高频空转。

**修复：** 该分支独立退避，2 → 4 → … → 60 秒，干净批次后复位；不与轮询退避混用。

### ⑥ hook 的 linger 交接在 prepare 失败时静默

原逻辑：只要 linger 心跳新鲜就调用 `prepare_reply.py`，失败也只记一行日志，然后 `silent` 退出。
但 linger worker 只读 `to_reply.json`，prepare 失败意味着这条消息**谁都看不见**，要等心跳过期才被救援。

**修复：** prepare 成功才交接并 silent；失败时记日志并继续走唤醒路径。

---

## 三、为什么没调大 `stale_secs`

README 记录了两种相反的事故：窗口太大，死 worker 让消息多等 7 分钟；窗口太小，长调用被误判。
调参数只能二选一。租约把两件事拆开了：窗口继续小（救援快），长调用由 worker 自己声明“我要忙到几点”。
所以本分支不动 120 秒。

---

## 四、验证

    python3 tests/test_contract.py     # 41 项，必须全绿
    python3 -m py_compile bridge.py reply_and_linger.py touch_processing.py

新增 13 项覆盖：

- 租约写入未来时间戳、`--for=N` 形式、1800 秒上限、普通形式仍写当前时间
- 租约不会为不存在的 id 创建标记（不谎报有人接管）
- 租约后的时间戳能被 hook 的判据判为新鲜
- 发送超时随批次增长并有上限
- 慢发送（3 秒）期间 `linger_alive.json` 仍被持续刷新（后台线程生效）
- `--done` 会删除心跳文件
- 三个脚本的原子写都含 `os.fsync`
- serve 写失败分支含独立退避

---

## 五、风险与回滚

| 改动 | 风险 | 回滚 |
|---|---|---|
| 租约 `--for` | worker 写错超长租约 → 死 worker 最长被隐藏 1800 秒；已设上限，prompt 要求“预计 + 60” | prompt 去掉租约句，脚本忽略 `--for` |
| 后台心跳线程 | 抢占极少量 GIL，可忽略；异常已在 `write_alive` 内吞掉 | 恢复仅在边界刷新 |
| 发送超时按批次 | 单批很大时等待变长（有 1800 秒上限） | 改回固定 300 |
| fsync | 每次落盘多一次 fsync，毫秒级 | 去掉 `f.flush/os.fsync` |
| serve 独立退避 | 磁盘故障时重投变慢（这是目的） | 恢复立即 `continue` |
| 交接失败回落唤醒 | 多一次唤醒（仅 prepare 失败时） | 恢复无条件 silent |

---

## 六、仍未做（需要单独提案）

1. **`send_replies.py` 认领后直接截断 `replies.jsonl`**：截断到发送之间崩溃，这批回复（尤其 `ack`/`status`）
   永久丢失。修法是把认领内容先落一条持久队列，结算后再删；这会改动最关键的发送路径，必须单独设计并做并发测试。
2. **崩溃遗留的租约**：worker 写完 `--for 600` 后被杀，这条消息会被“保护”到租约到期（最长 1800 秒）
   才被救援。属于用延迟换正确性的取舍，已在 prompt 里限制租约长度。
3. **语音/文件/视频入站**：类型号 3/4/5 仍来自代码注释，未在真机核实，实现前要先抓一条真实消息。
