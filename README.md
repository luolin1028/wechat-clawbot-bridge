# wechat-clawbot-bridge

把微信变成 Muse 的远程工作控制台：在微信上给 Muse 下指令，Muse 在本机执行任务（调工具、处理文件、跑复杂任务），再把结果发回微信。

不是聊天机器人。目标是**启动更快、反馈及时、稳定可靠**，同时**保留 Muse 的全部能力**——不削减记忆、工具调用、复杂推理和任务执行，不接快速聊天模型，不做多模型路由。

协议：腾讯官方 openclaw-weixin（iLink），见 [Tencent/openclaw-weixin](https://github.com/Tencent/openclaw-weixin)。发图/正在输入部分参考了 [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)。

## 现在能跑通什么

- `bridge.py serve` 长轮询收微信消息，写入 `inbox.jsonl`
- Hook 每 10 秒检查未回消息，唤醒 Muse worker 回复
- worker 回完 linger（闲 300 秒 / 总共 10 分钟），跟进消息走热路径
- 发文字、发图/文件/视频（getuploadurl + AES-128-ECB + CDN 上传）
- 防重复发送：跨进程 `sending.json` 认领 + 发送出口 0/2/3 契约（0 已发、2 确定未发可重试、3 送达未知不重试）
- serve 死亡看门狗：120 秒检查，死了唤醒 worker 重启

## 架构

```
微信用户 → ilink 服务器 → bridge.py serve → inbox.jsonl
    → hook（10s 轮询）→ prepare_reply.py → to_reply.json
    → wake → Muse Worker → replies.jsonl → send_replies.py
    → bridge.py send → ilink 服务器 → 微信用户
```

详细流程、文件说明见 [docs/STATE.md](docs/STATE.md)。改造分析与方案见 [docs/remodel-plan.md](docs/remodel-plan.md)。

## 分支

- `feat/ack-status-observability`：即时确认、状态汇报、5s 轮询、抑唤修复、serve 取证。
  方案见 [docs/plan-ack-status-observability.md](docs/plan-ack-status-observability.md)。
- `fix/long-task-result-and-rescue`：在其之上修长任务结果被吞、长任务被救援抢占、
  取证粒度不足、三处超时常量漂移。方案与验证见
  [docs/plan-fix-long-task-result.md](docs/plan-fix-long-task-result.md)。

## 快速开始

```bash
python3 bridge.py login        # 取绑定二维码，微信扫码
python3 bridge.py wait-login   # 等确认，保存 auth.json
python3 bridge.py serve        # 长轮询收消息
```

再配两个 hook（见 `hooks/`）：`wechat-clawbot-inbox`（收消息唤醒 worker）和 `wechat-clawbot-serve`（serve 看门狗）。worker prompt 在 `hooks/wechat-clawbot-inbox.json` 里。

## 实测性能（2026-12-02，北京时间）

第一条消息冷启动（inbox 落盘 → 发出）：

| 轮次 | inbox→hook 唤醒 | hook 唤醒→发出 | 总计 |
|---|---|---|---|
| 白天 | 7.0s | 19s | 26s |
| 夜间 00:22 | 7.2s | 52s | 59s |
| 夜间 00:43 | 9.2s | 71s | 80s |
| 隔夜第一条 08:28 | 10.3s | 108s | **118s** |
| 上午 09:09 | 7.3s | 46s | 53s |

对照：跟进消息唤醒→发出 12s，linger 跟进 12–16s。另有微信→服务器收消息 12–50s（服务端，不可控）。

## 瓶颈（按影响排序，都有证据）

1. **Worker 冷启动 / 首轮**：唤醒→发出 19–108s，占总耗时 73–92%。同一时段可 12s 可 108s。慢在运行时拉起 worker 那一段，桥代码里没有对应的耗时点——不是发图、typing、提示词或发送的问题（三方复核一致）。
2. **微信 → 服务器 12–50s**：服务端，动不了。用户从点发送到看到任何反馈，下限就是这段加处理时间。
3. **Hook 轮询 10s**：inbox→唤醒 7–10s。改 5s 可省约 5s（轮询下限就是 5s）。
4. **serve 频繁死亡**：17 次（12-01 7 次，12-02 10 次），12-02 上午加速到 20–40 分钟一次。死亡前最后一条日志基本都是 `getUpdates error: Remote end closed connection`，但这个错误本身会被捕获重试、不能致死；死因在“消息处理段未捕获异常”和“外部 SIGKILL”之间还区分不了——因为重启命令用 `>` 覆盖写日志，崩溃现场每次都被盖掉。
5. **Hook 自身的设计矛盾**：`processing.json` 120 秒算过期应救援唤醒，但 hook 对同一批消息 600 秒内不重复唤醒，消息卡死时救援实际最多等 10 分钟。

另外一个已证伪的方向：**inotify 帮不上唤醒**。`wake()` 只是 hook 脚本打印的一行结果，只有轮询 tick 能触发，常驻监听进程自己唤不醒 worker。

## 待解决问题（欢迎来帮忙）

- [ ] **即时确认**（最高优先级）：消息落盘后尽快发“已收到指令，正在唤醒 Muse。”。难点：确认必须走 `send_replies.py`，但它现在发完就把消息标已处理——要加一种“非终态消息”类型，确认发了不标已处理。方案在 [docs/remodel-plan.md](docs/remodel-plan.md) 第四节。
- [ ] **Hook 5 秒 + 抑唤修复**：`poll_interval_secs` 10→5；抑唤只在“消息集相同且全部新鲜”时生效。
- [ ] **Linger 延长测试**：闲 30 分钟 / 总 60 分钟。注意必须同时改两个数，只改总时长没用；另有一次 linger 漏接（08:56 跟进花了 68 秒）尚未破案。
- [ ] **serve 死因定性**：先加仪表（日志追加写、未捕获异常记 traceback、记 PID、每小时心跳含内存），观察 24–48 小时再定是代码异常还是外部 kill。
- [ ] **Worker 冷启动拆解**：worker 首动作写时间戳，把“唤醒→发出”拆成“唤醒→启动”和“启动→发出”两段；再测极简上下文 worker 对照、常驻 worker 寿命。
- [ ] **状态汇报**：已收到、已启动、正在执行、进度、完成、失败原因——只报真实状态，不编造进度，不刷屏。
- [ ] **隔夜第一条**：只有常驻 worker 能解决，linger 60 分钟覆盖不了隔夜 8 小时。

完整方案、改动位置（精确到行）、每项风险与回滚，见 [docs/remodel-plan.md](docs/remodel-plan.md)。

## 约束（帮这个项目请先读）

- Muse 是唯一完整任务执行引擎；不加快速聊天模型，不做多模型路由。
- 不削减记忆、工具调用、复杂推理和任务执行能力。
- 所有微信消息统一经过 `send_replies.py` 发送；绝不直接调 `bridge.py send`（2026-12-02 01:31 两路抢发重复发送的根子）。
- 不允许因为优化引入消息丢失或重复回复。
- 先分析再动手，改动分批上，每批单独验证；改前备份。

## 安全

- `auth.json` 里是 bot token（chmod 600），**绝不提交**。`.gitignore` 已覆盖全部状态文件（`*.jsonl`、processed/processing/to_reply/replies/sending/cursor/typing、`*.log`、qr.json）。
- 只回复绑定用户（`ilink_user_id`）的消息，其他发送者直接忽略。
- 只连接 `ilinkai.weixin.qq.com`（或登录时服务器返回的 redirect_host）。
