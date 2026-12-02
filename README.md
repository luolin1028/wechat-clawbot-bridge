# wechat-clawbot-bridge

把微信变成 Muse 的远程工作控制台：在微信上给 Muse 下指令，Muse 在本机执行任务（调工具、处理文件、跑复杂任务），再把结果发回微信。

不是聊天机器人。目标是**启动更快、反馈及时、稳定可靠**，同时**保留 Muse 的全部能力**——不削减记忆、工具调用、复杂推理和任务执行，不接快速聊天模型，不做多模型路由。

协议：腾讯官方 openclaw-weixin（iLink），见 [Tencent/openclaw-weixin](https://github.com/Tencent/openclaw-weixin)。发图/正在输入部分参考了 [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)。

## 现在能跑通什么

- `bridge.py serve` 长轮询收微信消息，写入 `inbox.jsonl`
- Hook 每 5 秒检查未回消息，新消息立即发「已收到」确认（`kind=ack`，不标已处理），再唤醒 Muse worker
- 长任务用 `kind=status` 报真实进度；worker 每约 60 秒刷新 `processing` 心跳，避免被当成死掉而救援抢占
- worker 回完 linger（闲 300 秒 / 总共 10 分钟），跟进消息走热路径
- 发文字、发图/文件/视频（getuploadurl + AES-128-ECB + CDN 上传）
- 防重复发送：跨进程 `sending.json` 认领 + 发送出口 0/2/3 契约（0 已发、2 确定未发可重试、3 送达未知不重试）
- serve 死亡看门狗：120 秒检查，死了唤醒 worker 重启

## 架构

```
微信用户 → ilink 服务器 → bridge.py serve → inbox.jsonl
    → hook（5s 轮询）→ prepare_reply.py → to_reply.json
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
- `fix/documented-problems-solution`（基于上一支，**当前完整方案**）：修好 linger 漏接、
  看门狗抑唤 600→180、worker 启动打点、serve 暂停期间心跳，并附离线测试与书面结论。
  见 [docs/SOLUTION.md](docs/SOLUTION.md)。`main` 尚未合并这些改动。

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

1. **Worker 冷启动 / 首轮**（仍在）：唤醒→发出 19–108s，占总耗时 73–92%。同一时段可 12s 可 108s。慢在运行时拉起 worker，不是发图、typing、提示词或发送的问题。本分支已加上 `worker_times.jsonl` 打点（wake / started），用来拆「唤醒→启动」和「启动→发出」，但单靠桥代码降不了这段时间。
2. **微信 → 服务器 12–50s**（仍在，服务端，动不了）。用户从点发送到看到任何反馈，下限就是这段加处理时间。即时确认只能让“系统是否收到”变清楚，不能把绝对等待压到 12 秒以内。
3. **Hook 轮询**：**已改为 5s**（轮询下限就是 5s）。
4. **serve 频繁死亡**（死因未定）：17 次（12-01 7 次，12-02 10 次），12-02 上午加速到 20–40 分钟一次。错误 `getUpdates error: Remote end closed connection` 会被捕获重试、不能单独致死。日志已改为追加写，并有 PID、60s 心跳（含 RSS 与 cgroup OOM 计数）、未捕获异常 traceback、退出码；部署观察 24–48 小时并结合 `dmesg` 才能定性。
5. **Hook 抑唤矛盾**：**已修复**。过期任务立即救援；新鲜窗口与防抖都读 `bridge_config.json` 的 `stale_secs`（默认 240，需配 worker 心跳）。

另外一个已证伪的方向：**inotify 帮不上唤醒**。`wake()` 只是 hook 脚本打印的一行结果，只有轮询 tick 能触发，常驻监听进程自己唤不醒 worker。

## 待解决问题

逐项结论、根因和验证步骤见 [docs/SOLUTION.md](docs/SOLUTION.md)。

- [x] **即时确认**：消息新入队后发「已收到指令，正在唤醒 Muse。」（`kind=ack`，不标 processed）。
- [x] **Hook 5 秒 + 抑唤修复**：`poll_interval_secs=5`；过期立即救援。
- [x] **状态汇报**：长任务走 `kind=status`，终态只发一次；禁止把「我在做」写成无 kind 的终态（否则真结果会被去重丢掉）。
- [x] **Linger 漏接（08:56）**：`linger_watch.py` 不再把启动时已在 inbox 的未处理消息当成已知。
- [x] **Worker 启动打点**：hook 写 `wake`，worker 首动作写 `started`。
- [ ] **Linger 延长测试**：闲 30 分钟 / 总 60 分钟。漏接已修，只改 prompt 里两个数字即可（必须同时改）；会不会被运行时杀掉仍需你确认后再改。
- [ ] **serve 死因定性**：仪表已就绪，需在运行机上观察 24–48 小时并看 `dmesg` / 退出信号。
- [ ] **Worker 冷启动本身**：打点已有；极简上下文对照和常驻寿命必须在真实运行时测。桥代码降不了 19–108s。
- [ ] **隔夜第一条**：只有常驻 worker 能覆盖隔夜 8 小时，linger 60 分钟不够。需先测常驻寿命再立项。

完整方案、改动位置、风险与回滚，见 [docs/remodel-plan.md](docs/remodel-plan.md)。离线测试：`python3 tests/test_contract.py`。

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
