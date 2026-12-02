# 微信 ClawBot 改造：分析与方案（讨论稿，不改代码）

整理：2026-12-02 13:05。依据：桥代码实读（bridge.py 701 行、prepare_reply.py、send_replies.py、linger_watch.py、两 hook 脚本/定义、STATE.md）+ 日志取证（bridge.log、hook 日志、inbox/processed/cursor）。

定位：Muse 的微信远程工作控制台，不是聊天机器人。保留 Muse 全部能力（记忆、工具、复杂推理、任务执行），不加快速聊天模型，不做多模型路由。

---

## 一、当前完整消息处理流程

```mermaid
flowchart LR
    U[微信用户] -->|发送| S[ilink 服务器]
    S -->|getUpdates 长轮询| SV[bridge.py serve]
    SV -->|append| IN[inbox.jsonl]
    IN -->|每 10s 检查| H[hook wechat-clawbot-inbox]
    H -->|prepare_reply.py| TR[to_reply.json + processing.json]
    H -->|wake| W[Muse Worker]
    W -->|读 to_reply.json，思考/调工具/做任务| RP[replies.jsonl]
    W -->|linger_watch.py 循环等新消息| IN
    RP -->|send_replies.py| SD[bridge.py send]
    SD -->|sendMessage| S
    S -->|推送| U
    SV -.->|死亡| WD[看门狗 hook wechat-clawbot-serve，每 120s 检查]
    WD -->|唤醒 worker 重启 serve| SV
```

文字版链路（每一步的责任方）：

1. **收消息**：`bridge.py serve`（cmd_serve，bridge.py:237）长轮询 `getUpdates`（HTTP 超时 70s），把属主的文本消息 append 到 `inbox.jsonl`，每轮保存 `cursor.json`（游标 + seen_ids）。`ret -14` 时睡 3600s。
2. **发现消息**：hook `wechat-clawbot-inbox` 每 10s 运行脚本（`~/hooks/scripts/wechat-clawbot-inbox.sh`），用 jq 算未回消息（inbox − processed − 120s 内新鲜的 processing），0 条则 silent。
3. **准备任务**：hook 运行 `prepare_reply.py`（合并进 `to_reply.json`，绝不删 pending 任务；新消息在 `processing.json` 标在途，STALE_SECS=120）。
4. **唤醒**：hook 调 `wake`，运行时拉起一个 Muse worker。worker prompt 在 `~/hooks/definitions/wechat-clawbot-inbox.json`（3666 字符，约 572 词）。
5. **执行与回复**：worker 读 `to_reply.json`，做任务，把回复以 JSON 行写 `replies.jsonl`，跑一次 `send_replies.py`（经 `bridge.py send` 发出，更新 processed/processing，0=已发、2=确定未发可重试、3=送达未知不重试；跨进程 `sending.json` 认领防重复发送）。
6. **linger**：worker 回完后跑 `linger_watch.py`（单次阻塞 exec，每 2s 查 inbox），闲 300s / 总共 600s 内新消息由同一 worker 直接回。
7. **收消息侧看门狗**：hook `wechat-clawbot-serve` 每 120s 检查 `pgrep bridge.py serve`，死了就唤醒 worker 按固定套路重启（`setsid nohup python3 bridge.py serve > serve.log 2>&1 &`）。

补充：主动通知（任务完成）不走 hook，由主 agent 直接调 `bridge.py send`，用固定占位 context_token（服务器不校验 token，2026-12-01 13:19 实测）。

---

## 二、第一条消息冷启动：详细耗时分析

### 2.1 分段实测（5 个真实冷启动轮次，全部按 epoch 对齐，时间均为 CST）

| 轮次（inbox 落盘时刻） | inbox→hook 唤醒 | hook 唤醒→发出 | inbox→发出 |
|---|---|---|---|
| 12-01 13:22:54 | 7.0s | 19s | **26s** |
| 12-02 00:22:08 | 7.2s | 52s | **59s** |
| 12-02 00:43:26 | 9.2s | 71s | **80s** |
| 12-02 08:28:00（隔夜第一条） | 10.3s | 108s | **118s** |
| 12-02 09:09:23 | 7.3s | 46s | **53s** |

对照组（同一时段的热路径）：12-02 08:53:36 跟进，唤醒→发出 **12s**，总计 16s；linger 跟进一贯 12–16s。

### 2.2 各段拆解

| 段 | 耗时 | 说明 |
|---|---|---|
| 用户发送 → inbox 落盘 | **12–50s** | 服务端。2026-12-01 13:27–13:30 三连测 12/20/50s。**日志里没有用户侧发送时间戳，无法从日志精确测量**，这是现有观测的一个缺口。 |
| inbox → hook 唤醒 | **7–10s** | 5 轮全部落在 7–10s，稳定。10s 轮询的期望值。hook 脚本本身每次只跑 47–53ms。 |
| hook 唤醒 → 发出 | **19–108s，占总耗时 73–92%** | 唯一大幅波动的段。同一时段可 12s 可 108s。 |
| 发送（bridge.py send 单次） | **1–3s** | 稳定，不是瓶颈。 |

### 2.3 一个关键缺口：唤醒→发出内部拆不开

hook 日志只有唤醒时刻；worker 的首次动作（读 to_reply、写 replies、调 send_replies）**没有任何时间戳**；下一个可观测点就是 bridge.log 的 `sent reply` 行。所以现在只能证明“慢在唤醒→发出这一段”，拆不出“worker 启动” vs “思考” vs “发送”各占多少。**第一阶段必须先补这个仪表**（见第五节第 1 条），否则第二阶段优化是盲的。

### 2.4 结论

冷启动多出的 30–90s 全在唤醒→发出段，且与回复内容、桥代码无关（跟进走同一套代码只要 12s）。白天 13–17s、晚上 44–80s、隔夜 118s 的差距，是 worker 启动/首轮成本随运行时负载波动，不是桥代码回归。

---

## 三、真正的性能瓶颈及证据

按影响排序：

**1. Worker 冷启动/首轮（最大瓶颈，运行时侧，桥代码碰不到）**
证据：上表 5 轮 + 跟进对照（12s vs 46–108s）；三方复核（独立审计、Gemini、星驰 GPT）一致；worker prompt 只有 3666 字符，linger 轮次用同一 prompt 只要 12s，prompt 长度不是驱动因素。

**2. 微信 → 服务器收消息 12–50s（服务端，不可控）**
证据：2026-12-01 三连测。后果：用户从点发送到看到任何反馈（确认或回复），下限就是这 12–50s 加上处理时间。**即时确认能解决“不知道系统收到没有”，但不能把绝对等待压到 12 秒以内**，这点必须跟用户说清楚。

**3. Hook 轮询 10s（inbox→唤醒 7–10s）**
证据：5 轮实测 + hook 日志（严格 10s 间隔，每次 47–53ms）。改 5s 可省约 5s。这是代码层唯一能稳定省下的几秒。

**4. serve 频繁死亡 + 看门狗自身停滞（可靠性瓶颈，与回复慢并列）**
取证结果（17 次死亡：12-01 7 次，12-02 10 次；另 2 次人为重启不计）：
- 12-01 约每 2 小时一次；12-02 上午加速到 20–40 分钟一次。
- 17 次里 15 次死亡前最后一条日志都是 `getUpdates error: Remote end closed connection without response; backoff 5s`。但这个错误本身**不能致死**——cmd_serve 会捕获并退避重试，全天 69 次同类错误绝大多数都被消化。能杀死进程的只剩两类位置：(a) try 块之外的消息处理段（bridge.py:282–311，解析消息、写 inbox、存 cursor），其中任何未捕获异常直接冲出 cmd_serve；(b) 外部 SIGKILL（OOM 或运行时杀进程）。**现有日志区分不了 (a) 和 (b)**。
- 无退出码、无信号、无 traceback、无 `serve stopped`（只出现在两次人为停机）。SIGINT/SIGTERM 会走干净退出并记日志，所以死亡不是干净信号退出。
- **证据正在被销毁**：`main()` 没有 try/except，未捕获异常的 traceback 只打印到 stderr；而看门狗重启命令用 `> serve.log` 覆盖写，每次重启都把上一个进程的 stderr（含 traceback）盖掉。serve.log 现在只剩 1 行。
- 看门狗重启本身可靠（唤醒后 3–35s，17/17 成功）；**但 12-02 10:01–12:39 看门狗自身轮询停滞**：每小时只有 12/6/16 条检查记录（正常 30 条），连续 6 次间隔 906–2195s（15–36 分钟），死亡检测窗口随之扩大到 15–36 分钟。慢的是发现，不是重启。
- 黑窗内消息：**丢 0 条，迟 3 条**（12-01 23:28:05、12-02 01:27:49、01:28:45，均事后发出）。inbox 83 行 id 唯一，processed 含全部 83 个；重启后均从 cursor.json 续接，无重复入 inbox。cursor 续接机制是有效的。
- 另：23:39–23:41 两次 `serving` 相隔 2 分钟，是 23:40 退避修复的人为重启重叠所致，不是死亡。

**5. Hook 自身的设计矛盾（已记录在 STATE.md，改造时顺手修）**
`processing.json` 120s 算过期、应救援唤醒；但 hook 脚本 56–62 行对同一批消息 600s 内不重复唤醒。消息卡死时，救援实际最多等 **10 分钟**，不是 2 分钟。2026-12-01 14:47 的 5 分钟黑窗就是这个机制的产物。

---

## 四、即时确认机制的实现方案（最高优先级）

### 4.1 原则

- 确认建立在**真实落盘**之上：只有 `prepare_reply.py` 本轮新标记的消息才发确认，不提前虚报。
- 走现有统一出口 `send_replies.py`（不直接调 `bridge.py send`），但确认**绝不能走现有“发完标已处理”的路径**——否则消息会被标成已处理，真正的回复永远发不出。这是整个方案最关键的一处。

### 4.2 机制：给 send_replies.py 增加“非终态消息”类型

`replies.jsonl` 的行增加可选字段 `kind`：`"ack"`（确认）、`"status"`（第三阶段的状态汇报）、缺省为最终回复。

- `send_replies.py` 认领时用 `(message_id, kind)` 做 claim key：确认与最终回复互不冲突、不互相去重。
- `kind=ack/status` 的行：照常经 `bridge.py send` 发出，但**不写 processed、不清 processing、不从 to_reply.json 删除**。失败的确认行**重新排队**（留在 replies.jsonl 里，下一次 send_replies 再发），不丢弃。
- 最终回复（无 kind）保持现有行为不变。

这个机制一次做好，第三阶段的状态汇报直接复用，不用再改发送层。

### 4.3 触发时序（都在 hook 脚本里，不新增常驻进程）

1. hook tick（5s 轮询下，inbox 落盘后 0–5s，最多 5s）→ 运行 `prepare_reply.py`。
2. `prepare_reply.py` 输出增加 `"added": [...]`（本轮新标记的消息 id；现有输出只有 count 和全量 message_ids）。
3. hook 若 `added` 非空，向 `replies.jsonl` 写**一行**确认（以本批第一条消息的 id 为 key；多条时文案带数量，如“已收到 3 条指令，正在唤醒 Muse。”），然后用 `setsid nohup python3 send_replies.py ... &` **脱离启动**（不阻塞唤醒；`setsid` 是为了 hook 脚本退出时不被运行时连带杀掉，看门狗重启 serve 用的就是同一套路）。
4. hook 随后照常 `wake`。确认发送与唤醒并行，确认不拖慢唤醒。

预期时序（inbox 落盘为起点）：hook tick 0–5s + 准备 0.1s + 发送 1–3s = **确认在 inbox 后约 1–8s 发出**；用户从点发送算起约 14–58s（12–50s 服务端一段 + 1–8s）。出站（服务器→微信）耗时尚未精确测过，第一阶段要做一次计时测试（见 4.5）。

### 4.4 文案

GPT 稿的文案「已收到指令，正在唤醒 Muse。」在冷启动（正是用户最在意的首条）时是真实的。但跟进消息到达时 worker 可能已在 linger（已醒着），“正在唤醒”就轻微失实。hook 侧没有可靠的“worker 是否活着”信号（linger worker 不写心跳），所以两个选项请用户定：

- A（按 GPT 稿）：“已收到指令，正在唤醒 Muse。”——首条准确，跟进时措辞略有出入。
- B（中性）：“已收到指令，正在处理。”——冷热都真实，少一点临场感。

### 4.5 验收测试（改完必须跑，fake 消息全流程）

1. 造 1 条 fake 消息进 inbox → hook tick → 确认发出，且 `processed.json` 里**没有**该 id、`to_reply.json` 里**还在**、随后 worker 的真回复照常发出（确认不吃掉真回复）。
2. 连续 2 条消息 → 只发 1 条确认（按批合并，不刷屏）。
3. 确认发送失败（模拟 exit 2）→ 确认行被重新排队，下一次发送时补发，不丢。
4. 出站耗时计时：从确认发出到用户手机看到，实测 3 次，确认出站段不是新的瓶颈。

---

## 五、Muse Worker 冷启动优化方案

### 5.1 第一阶段：先补仪表，再谈优化（必须做的）

worker 被唤醒后的**第一个动作**：写一个带时间戳的启动标记（例如 `worker_started.json`：`{message_id, wake_epoch, started_epoch}`，或往一个 worker 日志追加一行）。这一个动作把“唤醒→发出”拆成两段：

- 唤醒→启动（运行时拉起 worker、加载上下文的成本）；
- 启动→发出（思考 + 发送）。

没有这个拆分，第二阶段的所有优化都是盲测。成本：一次文件写，约 0s；风险：无。

同时记下每次冷启动的三个数（inbox ts、唤醒时刻、启动标记、发出时刻），攒一周数据再看分时段规律。

### 5.2 逐项评估

| 方向 | 结论 | 证据/理由 |
|---|---|---|
| Hook 10s → 5s | **做**。省约 5s，稳定。 | 5 轮实测 inbox→唤醒 7–10s；hook 轮询下限就是 5s（STATE.md）。改动 = 定义文件一个字段。 |
| inotify 事件监听 | **不做**。 | 刚查了 hook 运行时（`~/hooks/runtime/hatch_hook_runtime.sh:56`）：`wake()` 只是 hook 脚本打印的一行结果，只有轮询 tick 才能触发，常驻监听进程自己唤不醒 worker。inotify 最多让准备工作提前跑，省不到时间；且 `inotifywait` 未安装，要用需 ctypes 直调 libc。5s 轮询就是下限。 |
| 提示词瘦身 | **基本不做**。 | prompt 只有 3666 字符/572 词；linger 轮次用同一 prompt 只要 12s，prompt 长度不是驱动因素。安全条款（防重发、防直调发送）一字不能动；最多修掉个别重复措辞，预期省 <1s。 |
| 代码接管机械活 | **已做到头**。 | 准备、发送、去重、linger 监听全是代码了；worker 只剩“读任务 + 思考 + 写回复”。再往代码挪，已没有机械活可挪。 |
| 重复初始化排查 | **代码里没有**。 | prepare 每唤醒跑一次（0.1s 级）；worker 只读一次 to_reply.json；无重复重初始化。初始化成本在运行时侧（拉起 agent、加载上下文），桥代码里没有可去重的。 |
| 提前初始化 | **能提前的已提前**。 | prepare 在唤醒前跑；其余的“提前”只能是常驻 worker（见下）。任务本身是数据依赖的，无法预先组合。 |
| Linger 延长（闲 30 分钟 / 总 60 分钟） | **测试**。只改 worker prompt 里的两个数字（`linger_watch.py` 本身接受参数，不用改代码）。**必须同时改空闲和总时长**：只改总时长没用，空闲 300s 照样退（星驰 GPT 已指出）。另：08:56 那次 linger 漏接尚未破案，延长前先确认漏接原因，否则只是延长一个还会漏的 watcher。观察项：worker 是否会被运行时在某个时长上限杀掉、上下文增长、额度消耗。 | 08:52（隔 23 分钟）、09:09（隔 10 分钟）两条“首条”若在窗口内可直接走 12s 热路径；隔夜第一条救不了。 |
| 常驻 Muse worker（24 小时值班） | **第二阶段重点测试**。唯一既保住 Muse 全部能力、又消灭冷启动的办法。 | 未知项：运行时会不会杀长命 worker、上下文上限、额度。先测“一个 worker 能活几小时”，再定。 |
| 极简上下文 worker | **第二阶段对照实验，未证实的假设**。 | 假设：worker 冷启动的大头在加载继承来的对话上下文（本侧聊已很长且多次压缩）。实验：同任务、极简 prompt 的 worker 与 hook worker 并行计时。若差值大，再研究“唤醒时只给最小 prompt + 按需读 MEMORY.md/STATE.md”的方案；记忆与工具能力不削减是硬约束。 |
| 定时预热 | **第二阶段研究，不承诺**。 | 没有“无消息唤醒”的接口；夜间每 50 分钟唤醒一次要烧额度，且每次唤醒都需要触发器。先看常驻 worker 测试结果。 |

### 5.3 诚实的天花板

没有任何代码改动能让冷启动的 Muse worker 回得快。快回复只有三条路：worker 常驻保暖（linger 延长 / 常驻 worker）、不用 Muse 回这句（用户已明确排除快速模型，此路不走）、把唤醒成本压小（极简上下文，未证实）。**验收目标第 3 条（隔夜第一条明显下降）只有常驻 worker 能实现**，linger 60 分钟覆盖不了隔夜 8 小时。这个结论要在实施前确认，避免期望错位。

---

## 六、需要修改的文件及具体修改位置

### 第一阶段

| # | 文件 | 位置 | 改动 |
|---|---|---|---|
| 1-1 | `~/hooks/definitions/wechat-clawbot-inbox.json` | 第 7 行 `"poll_interval_secs": 10` | 改为 5。 |
| 1-2 | `~/workspace/wechat-clawbot-bridge/prepare_reply.py` | 末尾打印（139–141 行） | 输出增加 `"added": [...]`（本轮新标记的 id 列表）。 |
| 1-3 | `~/hooks/scripts/wechat-clawbot-inbox.sh` | 56–62 行抑唤块 | 只在“未处理集与上次相同 **且** 其中所有 id 在 processing.json 里都新鲜（<120s）”时才抑唤；一旦有 id 过期，立即唤醒救援。修掉 600s vs 120s 的矛盾。 |
| 1-4 | `~/hooks/scripts/wechat-clawbot-inbox.sh` | 65 行 prepare 调用之后、77 行 `wake` 之前 | 若 `added` 非空：写一行 ack 到 `replies.jsonl`，`setsid nohup python3 send_replies.py ... &` 脱离启动；失败只记日志，绝不阻塞 `wake`。 |
| 1-5 | `~/workspace/wechat-clawbot-bridge/send_replies.py` | claim/dedupe（约 100–155 行）与结算（约 195–230 行） | 识别 `kind` 字段：`"ack"`/`"status"` 用 `(message_id, kind)` 认领、照常发送，但不写 processed、不清 processing、不删 to_reply；失败的 ack/status 行重新排队（不丢弃）。 |
| 1-6 | `~/hooks/definitions/wechat-clawbot-inbox.json` | prompt 内 linger 数字（“300 seconds…10 minutes”、“300-second idle”、“10-minute total”、“less than 2 minutes remain”） | 闲 300→1800s、总 600→3600s、“<2 分钟”相应改为“<5 分钟”。只改数字，不改机制。 |
| 1-7 | `~/workspace/wechat-clawbot-bridge/bridge.py` | `cmd_serve`（237 行起）与 `main()`（657 行起） | 顶层 try/except：未捕获异常记 traceback 到 `bridge.log` 再退出；启动时记 PID；每小时记一次心跳（含 RSS 内存）供 OOM 排查。 |
| 1-8 | `~/hooks/definitions/wechat-clawbot-serve.json` | 第 6 行 prompt 内的 `> serve.log` | 改为 `>> serve.log`（追加写，不再销毁崩溃证据）。同时把看门狗抑唤 600s 改为 180s（serve 死了比重复唤醒更贵）。 |

### 第二阶段

| # | 文件 | 位置 | 改动 |
|---|---|---|---|
| 2-1 | `~/hooks/definitions/wechat-clawbot-inbox.json` | prompt 开头 | worker 首动作：写启动时间戳标记（拆分唤醒→启动 vs 启动→发出）。 |
| 2-2 | `~/workspace/wechat-clawbot-bridge/bridge.py` | `cmd_serve` 消息处理段（282–311 行） | 待死因定性后：逐条消息 try/except，单条异常记日志并跳过该条（不推进游标，下轮重取；seen 去重保证不重复入 inbox）。死因未定前不动。 |
| 2-3 | 常驻 worker 测试 | 无代码改动 | 另起一个 worker 跑 linger 循环，观察存活时长、上下文、额度。结果决定是否立项。 |
| 2-4 | 极简上下文对照实验 | 无代码改动（临时用 subagent 模拟） | 同任务计时对比，决定是否改 hook prompt 的上下文策略。 |

### 第三阶段

| # | 文件 | 位置 | 改动 |
|---|---|---|---|
| 3-1 | `~/hooks/definitions/wechat-clawbot-inbox.json` | prompt“任务”段 | 状态汇报规则：用工具/多步骤任务先发 `kind=status`“Muse 已启动，正在执行。”；进行中超过 60s 未完，报一次真实进度（只报已发生的，不编造），之后每 ~3 分钟最多一次；失败以最终回复说明原因（终态，标已处理，不再重试）；简单闲聊不发状态（确认 + 回复已够）。 |
| 3-2 | `send_replies.py` | 复用 1-5 的 kind 机制 | 无新增改动。 |

每次改动前按已有惯例备份（`*.bak-YYYYMMDD-<改动名>`），改完跑对应测试再汇报。

---

## 七、每项修改的风险和回滚方案

| 改动 | 风险 | 回滚 |
|---|---|---|
| 1-1 Hook 10→5s | 几乎无。hook 每次 50ms，翻倍运行量可忽略。 | 改回 10。 |
| 1-2 prepare 输出加 `added` | 几乎无（只加字段）。 | 删字段。 |
| 1-3 抑唤逻辑收紧 | 救援唤醒变多：一个慢 worker（媒体轮次可达 95s）可能被第二个 worker 并发跟进，只多花 token，**不重复发送**（send_replies 去重）。 | 恢复原 600s 判断。 |
| 1-4/1-5 即时确认 | **最高风险项**：(a) kind 判断写错会把确认当终态、标已处理吃掉真回复——用 4.5 的 fake 全流程测试卡住；(b) 确认可能比真回复晚到（顺序错乱，轻微）；(c) 脱离启动的 sender 成孤儿进程（send_replies 自带 180s 超时；锁只在 claim/结算瞬间持有，不会卡住）。**回滚特别注意：先排空 `replies.jsonl` 里的 ack/status 行再 revert 旧版 send_replies.py**——旧版会把 ack 行当最终回复发出并标已处理，直接吃掉真回复。 | 备份文件 revert + 排空 ack 行 + 跑一次 fake 验证。 |
| 1-6 Linger 30/60 | worker 可能被运行时在未知时长上限杀掉（测试会暴露）；上下文随消息增长；额度：闲置 linger 是一次阻塞 exec，成本低，贵的是每条新消息重新处理增长的上下文。08:56 漏接未破案，延长可能白延。 | prompt 数字改回 300/600。 |
| 1-7/1-8 serve 日志 | 几乎无（只加日志）。serve.log 改追加写会变大，定期轮转（保留最近 7 天）。 | revert。 |
| 2-1 启动时间戳 | 几乎无（一次文件写）。 | 删 prompt 要求。 |
| 2-2 消息处理段 try/except | 若实现不当会吞掉真 bug 导致静默跳消息。 mitigation：逐条记日志 + 不推进游标（下轮重取），且只在死因定性为 (a) 类异常后才做。 | revert。 |
| 2-3 常驻 worker | 额度与稳定性未知，**先测试再立项**，不直接上生产。 | 停掉测试 worker。 |
| 2-4 极简上下文 | worker 可能丢失上下文导致回复质量下降。 mitigation：先读 MEMORY.md/STATE.md；只做对照实验，不直接改 hook。 | 不采纳。 |
| 3-1 状态汇报 | 噪声（规则已限流：只对工具/多步骤/长任务）；状态晚于终态到达（轻微）。 | prompt 删掉状态规则。 |

### 全局回滚原则

- 任何一步改坏，立即 revert 该文件备份 + 跑一次 fake 消息全流程验证（prepare → hook → worker 回复 → 发送），确认 processed/to_reply 状态正常再继续。
- 改动分批上，每批只动一个机制（确认、hook、linger、日志各一批），不批量改，方便定位。
- 备份目录沿用 `~/workspace/backups/wechat-bridge-YYYYMMDD-HHMM/`。

---

## 八、与 GPT 稿的核对（逐条）

| GPT 稿要点 | 核对结果 |
|---|---|
| 即时确认最高优先级 | 同意。机制见第四节。 |
| Hook 10→5s | 同意，一行 JSON。 |
| inotify 研究 | **纠正**：唤醒只能由轮询 tick 触发，外部监听唤不醒 worker；inotify 省不到时间，且 inotifywait 未安装。建议放弃，5s 轮询即下限。 |
| Linger 闲 30 分钟 / 总 60 分钟 | 同意测试，但**必须同时改两个数**；另需先破 08:56 漏接案。 |
| 状态汇报 | 同意，复用 ack 的 kind 机制；补了噪声控制与失败终态规则。 |
| serve 排查 | 同意，但顺序是**先加仪表再定因**：目前日志区分不了“处理段未捕获异常”和“外部 SIGKILL”，直接修等于盲修。 |
| GPT 稿没提的 | 600s 抑唤 vs 120s 过期矛盾；serve.log 覆盖销毁证据；看门狗自身轮询停滞（15–36 分钟才检查一次）；main() 无 traceback 捕获。以上四项已列入第一阶段。 |
| 验收目标第 3 条（隔夜第一条明显下降） | **诚实提醒**：linger 60 分钟覆盖不了隔夜 8 小时；只有常驻 worker 能实现。实施前请确认这个期望。 |

---

## 九、请用户确认的事（定方案用）

1. 确认文案选 A「已收到指令，正在唤醒 Muse。」还是 B「已收到指令，正在处理。」。
2. Linger 延长到闲 30 分钟 / 总 60 分钟，是否同意测试（含“worker 可能被运行时杀掉”的未知风险）。
3. 是否接受“隔夜第一条只有常驻 worker 能解决”的结论，并同意第二阶段先测常驻 worker 寿命再立项。
4. 第一阶段实施顺序是否同意：仪表（1-7/1-8）→ Hook 5s（1-1）→ 抑唤修复（1-3）→ 即时确认（1-2/1-4/1-5）→ Linger（1-6），每批单独验证。

确认后按此顺序实施，每批改完跑测试再汇报。
