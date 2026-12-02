# 即时确认、状态汇报与 serve 取证：实现方案

分支：`feat/ack-status-observability`（主线 `main` 不动）。

注：本方案初稿的 120s 救援节奏与 3600s serve 心跳，已被后续分支改为 `stale_secs=240` 与 `serve_heartbeat_secs=60`（见 `docs/SOLUTION.md` 与 `bridge_config.json`），以 SOLUTION.md 为准。

本次只做五件事：

1. 即时确认（`kind=ack`，不标 processed）
2. 状态汇报（`kind=status`，复用同一套非终态机制）
3. hook 轮询 10s → 5s
4. 抑唤矛盾修复（600s 抑唤 vs `STALE_SECS=120`）
5. serve 日志取证（追加写 + PID + 心跳 + 未捕获异常 traceback）

**非目标**：图片/文件/语音入站、常驻 worker、冷启动优化、serve 死因定性、typing 重开。这些不在本分支处理。

---

## 一、总体设计

### 1.1 为什么需要 `kind`

现有 `send_replies.py` 把 `replies.jsonl` 里的每一行都当成**终态回复**：发完就写 `processed.json`、清 `processing.json`、从 `to_reply.json` 删除。

即时确认如果走这条路，消息会在真正回复之前就被标成已处理，worker 之后写出的真回复会被当成重复直接跳过——**确认会吃掉真回复**。所以必须区分终态与非终态：

| `kind` | 含义 | 发送后是否标 processed | 是否清 processing / 删 to_reply | 失败是否重排 |
|---|---|---|---|---|
| 缺省 / `final` | 最终回复（现有行为） | 是 | 是 | 是（保留消息待重试） |
| `ack` | 已收到的确认 | 否 | 否 | 是 |
| `status` | 执行中状态汇报 | 否 | 否 | 是 |

`ack` 与 `status` 都走 `send_replies.py` 这唯一发送出口，不新增第二条发送路径。

### 1.2 即时确认的触发时序

```
serve → inbox.jsonl
  → hook tick（5s）
  → prepare_reply.py（新增 added 字段：本轮新入队的消息 id）
  → hook 若 added 非空：
       1) 往 replies.jsonl 追加一行 {"message_id": 首条id, "kind":"ack", "text":"..."}
       2) setsid nohup python3 send_replies.py &（脱离，不阻塞唤醒）
  → hook wake worker（与确认并行）
```

- 确认基于**真实落盘**：只有 `prepare_reply.py` 本轮新加进 `to_reply.json` 的消息才确认，不自造。
- 一批多条只发一条确认，文案带数量，不刷屏。
- 确认与唤醒并行，确认失败只记日志，绝不阻塞 `wake`。
- `ack` 去重：`send_replies.py` 用 `acked.json` 记录已确认的消息 id，跨进程、跨重启都不会重复确认。

### 1.3 状态汇报的规则（写进 worker prompt）

- 只有工具/多步骤/长任务才发 `kind=status`；简单闲聊不发。
- 启动时发一次“Muse 已启动，正在执行。”；超过约 60s 未完成，报一次真实进度，之后约每 3 分钟最多一次。
- 只报真实状态，不编造进度，不刷屏。
- 失败用最终回复说明原因（终态，标 processed，不再重试）。
- `status` 即使晚于终态到达，也会因为 message_id 已在 `processed.json` 而被发送层跳过。

### 1.4 抑唤矛盾修复

现状：`processing.json` 里 120s 未更新就算过期、应该救援唤醒；但 hook 对同一批消息 600s 内一律不重复唤醒。消息卡死时最多要等 10 分钟。

修复要点：

1. `unprocessed` 本身已经排除 `processed.json` 和“120s 内新鲜的 `processing.json`”，所以集合里剩下的就是过期或从未处理的消息。**只要集合非空就唤醒救援**，不再受 600s 抑制。
2. `prepare_reply.py` 在唤醒前会把仍然存活（在 `to_reply.json` 里）但 processing 已过期的任务刷新为当前时间；下一次 tick 这些 id 会被排除，天然形成“120s 一次”的救援节奏，不会每 5s 重复唤醒。
3. 保留一个 120s 下限：集合与上次完全相同且距上次唤醒 <120s 时静默。这是 `prepare` 自身持续失败时的防抖兜底，不改变正常救援时效。

### 1.5 serve 取证

| 改动 | 目的 |
|---|---|
| 看门狗重启命令 `> serve.log` 改为 `>> serve.log` | 不再覆盖上一次的崩溃 stderr |
| `cmd_serve` 启动时记录 PID | 对齐进程与日志 |
| 每 3600s 写一行心跳（PID + RSS） | 判断是否 OOM/被运行时回收 |
| `main()` 顶层捕获未捕获异常，traceback 追加进 `bridge.log` 后退出 | 区分“代码异常”与“外部 SIGKILL” |
| 收到 SIGINT/SIGTERM 时记录信号 | 区分干净退出与外部强杀 |

`bridge.log` 本身就是追加写（`open(..., "a")`），本次不改这一点。

---

## 二、逐文件改动

### 2.1 `prepare_reply.py`

- 输出增加 `"added": [...]`：本轮从 inbox 新加进 `to_reply.json` 的消息 id。
- 自愈补回的任务**不计入** `added`（它此前已入队/已确认过，避免重复确认）。
- `to_reply.json` 里存活但 `processing.json` 已过期（或缺失）的任务，刷新其时间戳。否则抑唤条件收紧后，hook 会在每个 tick 都判定“worker 已死”而反复唤醒；刷新后救援节奏回到 120s 一次。
- 输出示例：`{"count": 2, "message_ids": ["a","b"], "added": ["a","b"]}`。

### 2.2 `send_replies.py`

- 认领键从 `(message_id, media)` 变为 `(message_id, kind, media)`：确认、状态、终态互不冲突。
- 新增 `acked.json`：`ack` 成功（exit 0）或送达未知（exit 3）后记入；已确认过的 id 再遇到 `ack` 直接跳过。
- 发送顺序：`ack` → `status` → `final`。
- 结算：
  - `final`：保持现有行为（0/3 标 processed，2 保留待重试）。
  - `ack` / `status`：成功或未知都不写 processed、不清 processing、不删 to_reply；确定失败（非 0/3）把原行追加回 `replies.jsonl` 等待下次重试。
  - 若 message_id 已在 `processed.json`，任何 kind 都跳过（终态已发，迟到的确认/状态无意义）。
- 输出在原有 `sent` / `unknown` / `failed` / `skipped` 之外增加 `ack_sent` / `ack_failed`（`status` 计入同一组非终态统计），便于日志核对；原有字段语义不变。

### 2.3 `hooks/wechat-clawbot-inbox.sh`

- `prepare_reply.py` 的输出改为捕获，解析 `added`。
- `added` 非空时写一行 `kind=ack` 到 `replies.jsonl`，并用 `setsid nohup ... &` 脱离启动 `send_replies.py`；任何失败只 `log`，不阻塞 `wake`。
- 抑唤块按 1.4 重写：过期集合立即唤醒，同一集合 120s 内不重复唤醒。
- 其他逻辑不动。

### 2.4 `hooks/wechat-clawbot-inbox.json`

- `poll_interval_secs`: 10 → 5。
- prompt 增加状态汇报规则（见 1.3），并说明 `kind=status` 行不会标 processed。

### 2.5 `hooks/wechat-clawbot-serve.json`

- 重启命令里的 `> serve.log` 改为 `>> serve.log`。
- 其余不动（看门狗抑唤时长不在本次范围）。

### 2.6 `bridge.py`

- 新增 `_rss_kb()`（Linux `/proc/self/statm`，失败返回 `None`）。
- `cmd_serve` 启动/退出记录 PID；循环内每 `HEARTBEAT_SECS=3600` 写一次心跳。
- `on_signal` 记录收到的信号编号。
- 新增 `entry()`：捕获未处理异常，把完整 traceback 写进 `bridge.log` 后以非零码退出。
- 发送出口 0/2/3 契约、`ret -14`、退避逻辑均不改。

---

## 三、验证计划

### 3.1 静态检查

```bash
python3 -m py_compile bridge.py prepare_reply.py send_replies.py linger_watch.py make_qr.py
bash -n hooks/wechat-clawbot-inbox.sh hooks/wechat-clawbot-serve.sh
jq empty hooks/wechat-clawbot-inbox.json hooks/wechat-clawbot-serve.json
```

### 3.2 `prepare_reply.py`

- 空状态 + 2 条 inbox → `added` 两条、`count=2`。
- 立刻重跑 → `added` 为空，`count` 仍为 2（任务不丢）。
- 把 `processing.json` 改旧（>120s）→ 重跑会保留任务并刷新时间戳，但 `added` 仍为空。

### 3.3 `send_replies.py`（桩 `bridge.py`，不联网）

1. 只有 `ack`：exit 0 → `processed.json` 不变、`to_reply.json` 不变、`acked.json` 记录、`replies.jsonl` 清空。
2. `ack` 失败（exit 2）→ 行被重排回 `replies.jsonl`，`acked.json` 不记录。
3. `ack` 送达未知（exit 3）→ 记为已确认、不重试。
4. `ack` + `final` 同一 id → 桩记录两次调用且顺序为 ack 在前；`final` 正常标 processed。
5. 重复 `ack`（同一 id 两行）→ 只发一次。
6. `status` + `final` → status 不发 processed；final 标 processed。
7. 已 processed 的消息再出现 `ack`/`status` → 跳过。

### 3.4 hook 脚本（桩 `HATCH_HOOK_RUNTIME`）

- 空 inbox → `silent`。
- 新消息 → `wake`，`to_reply.json` 生成，`replies.jsonl` 出现且仅出现一行 `kind=ack`。
- 同集合且 processing 新鲜 → 早退为 `silent`（不计入未处理），不重复唤醒。
- 同集合、processing 被删且距上次唤醒 <120s → 防抖 `silent`（兜底）。
- 同集合且 processing 过期、上次唤醒已超 120s → 再次 `wake`（救援），并刷新 processing。
- 2 条新消息 → 只写 1 行 ack，文案含数量。

### 3.5 serve 取证

- 本地桩 iLink HTTP 服务：启动 serve → `bridge.log` 出现 `serve pid=... started`、`serving; owner=...`；SIGINT 后出现信号与 `serve stopped`。
- 直接调用 `_rss_kb()` 返回整数或 `None`，心跳行格式正确。
- 构造一个顶层异常，确认 `bridge.log` 里有 `FATAL uncaught exception` 与 traceback。

---

## 四、风险与回滚

| 风险 | 缓解 | 回滚 |
|---|---|---|
| `kind` 判断写错，把 ack 当终态吃掉真回复 | 3.3 第 1、4 条测试卡住；ack 行永远带 `kind`，缺省才走终态 | revert `send_replies.py`，并先清空 `replies.jsonl` 里的 ack 行（旧版会把 ack 当终态发） |
| 确认重复发送（用户可见） | `acked.json` + `(message_id, kind)` 认领键双重去重 | 删 `acked.json` 不会造成重发；回滚代码即可 |
| `ack` 比真回复晚到（顺序错乱） | ack 由 hook 在 wake 前触发，通常早于 worker；极端情况下只是观感问题 | 关闭 hook 里的 ack 块 |
| 5s 轮询提高运行频率 | 每次 hook 约 50ms，翻倍可忽略 | 改回 10 |
| 抑唤收紧导致多唤醒 | 只多花 token，`send_replies.py` 去重保证不重复发送 | 恢复原 600s 判断 |
| 追加写导致日志变大 | 建议按天/大小轮转，保留 7 天；本次不加轮转工具 | 改回 `>` |
| 心跳/顶层捕获引入新异常 | 心跳函数全包 try/except，失败只记一行；顶层只记录不改变原退出路径 | revert `bridge.py` |

## 五、部署注意

- 本分支改了 `hooks/*.json` 和 `hooks/*.sh`，需要同步到运行机的 `~/hooks/definitions/` 与 `~/hooks/scripts/` 后才会生效。
- 生效顺序建议：先 `bridge.py` 取证（无行为变化）→ 再 hook 5s/抑唤 → 最后开启 ack/status。
- 首次部署后先造一条 fake 消息走完整链路，确认 `processed.json` 里没有 ack 的 id、`to_reply.json` 仍在、真回复照常发出。
