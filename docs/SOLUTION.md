# 文档问题的处理结论与用法

分支：`fix/documented-problems-solution`  
基线：`fix/long-task-result-and-rescue`（已包含 `feat/ack-status-observability`，再叠在 `main` 的 `acd7072` 上）  
日期：2026-12-02（上海时间）

仓库里没有 GitHub Issue / PR / Discussion。文档化的问题写在 `README.md`「待解决问题」、`docs/remodel-plan.md`，以及后两个分支的方案文档里。本文件说明每一项现在的状态、根因、改了什么、怎么验证，以及哪些做不了。

---

## 一、本分支相对前两支还多做了什么

前两支已经实现了即时确认、状态汇报、5s 轮询、抑唤修复、长任务结果不再被吞、worker 心跳、配置同源、serve 取证。核对代码后，仍有几处文档写了但没做完、或代码里还能验证的缺陷，本分支补上：

1. **Linger 漏接（08:56 跟进花了 68 秒）**  
   根因在 `linger_watch.py`：启动时把当时 inbox 里所有 id 都放进 `known`，只侦测“启动之后新出现”的 id。worker 在写上一句回复、跑 `send_replies.py` 的空档里到达的跟进消息，已经在 inbox 里，整个 linger 窗口都会被当成“已知”而忽略，只能等 hook 再冷启动。这与“跟进却走了 68 秒冷路径”吻合。  
   修复：改为按文档语义检测 **未处理**（inbox 有、processed 没有）的消息，启动时已在 inbox 的未处理消息立刻返回。

2. **看门狗抑唤 600s（remodel-plan 1-8 漏改）**  
   `feat` 只把重启命令改成了 `>> serve.log`，脚本里仍是 600 秒内不重复唤醒。serve 重启失败时，最多要再等 10 分钟才会再试。已改为 180 秒（两个 120s 轮询间隔，够一次重启尝试，失败也可较快重试）。

3. **Worker 冷启动打点（remodel-plan 2-1）**  
   hook 在 `wake` 前向 `worker_times.jsonl` 追加 `event=wake`；worker 的第一个动作跑 `mark_worker_started.py`，追加 `event=started`。用这两条时间戳可以把「唤醒→发出」拆成「唤醒→启动」和「启动→发出」。这只是仪表，不能单独把冷启动从 19–108 秒降下来。

4. **serve 取证补洞**  
   `ret -14` 的 3600 秒会话暂停原先整段死睡，日志上会像崩溃空窗；现按心跳间隔切片睡眠并补心跳。`cmd_serve` 正常退出或未登录退出时写 `exiting; code=`，不再只在 `sys.exit` 时才有这条记录。

5. **可重复的离线契约测试**  
   前两支提到测过，但仓库里没有测试文件。现有 `tests/test_contract.py`（22 项，不联网）。

另外把 `message_id` 在 prepare / send / linger / touch 里统一按字符串比较，避免 `"7"` 和 `7` 对不上。

---

## 二、逐项结论

| 文档问题 | 写在哪里 | 结论 |
|---|---|---|
| 即时确认（`kind=ack`，发完不标 processed） | README 待办、remodel-plan 第四节 | **本分支已具备**（来自 feat，本分支回归测试覆盖） |
| Hook 5 秒 + 抑唤修复 | README 待办、remodel-plan 1-1/1-3 | **本分支已具备**；轮询 5s，过期立即救援，同集合防抖窗口改读 `stale_secs` |
| 长任务结果被吞（先发无 kind 的“我在做”，真结果被当重复丢掉） | `docs/plan-fix-long-task-result.md` | **本分支已具备**（来自 fix）：prompt 禁止把简报当终态，长任务走 `kind=status` |
| 长任务被救援 worker 抢占 | 同上 | **本分支已具备**：`touch_processing.py` 心跳 + `stale_secs=240` |
| 超时常量三处漂移（hook 600 vs prepare 120） | 同上 | **本分支已具备**：统一读 `bridge_config.json` |
| ack 追加与 `send_replies` 截断抢锁 | 同上 | **本分支已具备**：hook 持 `.state.lock` 再追加 |
| serve 取证（追加写、PID、心跳、traceback、OOM 计数） | README、remodel-plan 1-7/1-8、fix 方案 | **仪表已具备**；**死因仍不能定性**，需要部署后观察 24–48 小时，并看 `dmesg` / 退出码 |
| 看门狗抑唤 600→180 | remodel-plan 1-8 | **本分支已修**（前两支漏了） |
| Linger 漏接（08:56） | README、remodel-plan 5.2 | **本分支已修**（见上一节）并有回归测试 |
| Linger 延长到闲 30 分钟 / 总 60 分钟 | README、remodel-plan 1-6 / 第九节需确认 | **2026-12-02 已改为 1800/3600 上线测试**（漏接根因已修；同时把「不足 2 分钟」改为「不足 5 分钟」）。风险仍在：运行时会不会在长 linger 里杀掉 worker 未知，若 worker 在 linger 中被杀，下条消息回落到冷启动，不丢消息；观察一段时间，若常被杀则改回 300/600 |
| Worker 冷启动拆解（启动打点） | README、remodel-plan 2-1 | **打点已加上**。极简上下文对照、常驻寿命测试必须在真实运行时环境做，这边跑不了 |
| 状态汇报 | README、remodel-plan 3-1 | **本分支已具备**（prompt 规则 + 发送层 `kind=status`） |
| Worker 冷启动 19–108s 本身 | README 瓶颈 1、remodel-plan 2.3/5.3 | **桥代码解决不了**。跟进走同一套代码只要 12s，慢在运行时拉起 worker |
| 微信 → 服务器 12–50s | README 瓶颈 2 | **服务端，动不了**。即时确认也压不了这段 |
| 隔夜第一条 | README 待办、remodel-plan 5.3 | **做不了**。linger 60 分钟覆盖不了隔夜 8 小时，只有常驻 worker 能解决；常驻要先测寿命、上下文和额度，不能在这台离线环境里立项 |
| 看门狗自身轮询停滞（15–36 分钟才检查一次） | remodel-plan 第三节第 4 点 | **这边改不了**。慢的是 hook 运行时没有按 `poll_interval_secs` 触发，不在本仓库脚本里。仓库侧已尽量让一次唤醒失败后 180s 可再试 |
| 消息处理段逐条 try/except | remodel-plan 2-2 | **按方案故意未做**。死因未定前包一层可能吞掉真 bug；等取证确认是处理段未捕获异常后再做 |
| 图片/文件/语音入站 | 两份 plan 的非目标 | 未做，也不是 README 待办里的项 |

---

## 三、用法与验证

### 部署

把本分支的文件同步到运行机的 `~/workspace/wechat-clawbot-bridge/`，并把 `hooks/` 下的脚本和 json 拷到 hook 运行时使用的 `~/hooks/scripts/`、`~/hooks/definitions/`（路径以你机器上现有的为准）。然后：

1. 确认 `bridge_config.json` 在桥目录里（`stale_secs=240`，`worker_touch_secs=60`，`serve_heartbeat_secs=60`）。
2. 用 `>> serve.log` 重启 `bridge.py serve`（不要用 `>`），或等看门狗按新 prompt 拉起。
3. 造一条 fake 消息走完整链路，确认：先收到「已收到指令，正在唤醒 Muse。」，`processed.json` 里还没有该 id，随后真回复发出，该 id 进入 `processed.json`，`to_reply.json` 清空。
4. 再造一条“长任务”消息，确认中间只有 `kind=status` 的进度，最后收到的是结果，而不是一句“我在做”。
5. 观察 `worker_times.jsonl` 里成对的 `wake` / `started`，以及 `bridge.log` 里的 `sent` / 心跳 / `exiting; code=`。

回滚即时确认前，先排空 `replies.jsonl` 里的 `ack`/`status` 行，再还原旧版 `send_replies.py`。旧版会把确认当终态发出并标已处理，真回复会被吃掉。

### 离线测试

在仓库根目录：

```bash
python3 tests/test_contract.py
```

覆盖：linger 漏接回归、已处理忽略、等待中新消息、id 类型、prepare 的 added/过期刷新/配置同源、touch 只刷新已有 mark、ack/status/final 结算、简报吞结果复现、status 后终态可达、失败 ack 重排、并发只发一次、语法检查。

### 确认文案

hook 现在用的是方案选项 A：「已收到指令，正在唤醒 Muse。」（多条时「已收到 N 条指令，正在唤醒 Muse。」）。跟进消息若 worker 已在 linger，措辞会轻微失实。若要改成中性的 B「已收到指令，正在处理。」，只改 `hooks/wechat-clawbot-inbox.sh` 里两处 `ack_text`。

---

## 四、剩余风险

- Worker 是否每次都执行「先跑 `mark_worker_started.py`、长任务刷心跳、只用 `kind=status` 报进度」取决于它是否遵守 prompt，代码拦不住漏做心跳。漏做时，超过 240 秒仍可能被救援。
- 阻塞超过 240 秒、期间又没能提前 touch 的单次工具调用，仍可能被误判为死亡。
- serve 死因未定：仪表就位后仍需结合 `dmesg -T | grep -i oom` 或 systemd 退出信号来定性。未定之前不要给消息处理循环加“吞异常并跳过”的逻辑。
- hook 运行时若再次出现 15–36 分钟才轮询一次，发现 serve 死亡仍然会偏晚，这不是本仓库脚本能单独治好的。
