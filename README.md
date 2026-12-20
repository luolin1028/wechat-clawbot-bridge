# wechat-clawbot-bridge

把微信变成 Muse 的远程工作控制台：在微信上给 Muse 下指令，Muse 在本机执行任务（调工具、处理文件、跑复杂任务），再把结果发回微信。

不是聊天机器人。目标是**启动更快、反馈及时、稳定可靠**，同时**保留 Muse 的全部能力**——不削减记忆、工具调用、复杂推理和任务执行，不接快速聊天模型，不做多模型路由。

协议：腾讯官方 openclaw-weixin（iLink），见 [Tencent/openclaw-weixin](https://github.com/Tencent/openclaw-weixin)。发图/正在输入部分参考了 [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)。

依赖：bridge 本身纯标准库；收发图/文件/视频额外需要 `openssl` CLI 做 AES-128-ECB（缺 `openssl` 时文字仍可用，媒体收发会失败）。

> **一句话安装**：把这句话发给你的 Muse：帮我用 wechat-clawbot-bridge 把微信接进来：https://github.com/luolin1028/wechat-clawbot-bridge
>
> Muse 会按仓库里的 [AGENTS.md](AGENTS.md) 自己装好，你只需要扫一次二维码。

## 现在能跑通什么

- `bridge.py serve` 长轮询收微信消息，写入 `inbox.jsonl`
- Hook 每 5 秒检查未回消息，再唤醒 Muse worker。即时确认（`kind=ack`，不标已处理）已移到 serve：消息落 inbox 后按批只发一条。运行机默认关闭（`ack_immediate=false`，2026-12-02 用户定），改 true 重启 serve 即开。另有慢确认（2026-12-10 上线）：消息超过 60 秒还没回，serve 守护线程只发一次「正在处理，请稍等一会」（`ack_slow_secs` / `ack_slow_text`，每条最多一次，60 秒内回了的不发）
- 长任务不打印状态（用户 2026-12-06 决定）；worker 每约 60 秒刷新 `processing` 心跳，长命令前用
  `touch_processing.py --for <秒>` 写租约，避免被当成死掉而救援抢占
- worker 回完 linger（闲 1800 秒 / 总共 60 分钟，2026-12-02 起上线测试），跟进消息走热路径；2026-12-06 速度改造：`linger_watch.py` 写 `linger_alive.json` 心跳、hook 有存活 linger 时只做 `prepare_reply.py` 交给它、不再唤醒新 worker、发送与等待合进 `reply_and_linger.py`（单次等 240 秒、循环续跑）。实测有效窗口只有几分钟（worker 执行提前结束、连带杀掉等待子进程），不是 30 分钟；跟进消息热路径实测 17–22 秒
- 分级上下文（2026-12-06）：`prepare_reply.py` 按硬规则给每条任务标 `tier`：纯打招呼/应答/表情/哈哈、无图片、无任务动词、无指代词才走 `light`，其余一律 `full`。`light` 任务 worker 不读 MEMORY.md 与目标文件、简短回；信息不够时先读需要的再回。注意：运行机启动 worker 时会自动注入站内上下文（MEMORY.md 等），轻量省的是 worker 额外读文件和长推理，不是启动注入本身，别夸大提速效果
- 发文字、发图/文件/视频（getuploadurl + AES-128-ECB + CDN 上传）
- 防重复发送：跨进程 `sending.json` 认领 + 发送出口 0/2/3 契约（0 已发、2 确定未发可重试、3 送达未知不重试）；已见消息 ID 按到达顺序保留最新 1000 个做重投去重（2026-12-20 修：旧版集合砍半留随机一半）；发送 journal 压缩与并发追加共用文件锁，压缩不再吞记录（同日修）
- serve 直接以后台进程跑，由 1 分钟守望 cron 监督（进程没了或 2 分钟没心跳就拉起；2026-12-06 改用此方案——systemd 单元放 `/etc`，机器换机即被清掉），旧 hook 看门狗已停用
- 超时/认领/重试常量集中在 `bridge_config.json`（`stale_secs` 120、`worker_touch_secs` 60、`serve_heartbeat_secs` 60、`linger_heartbeat_secs` 30；以及 `send_timeout_text_secs` 180、`send_timeout_media_secs` 360、`claim_ttl_secs` 420、`max_claim_ttl_secs` 1800、`media_retry_max_attempts` 3、`media_retry_delay_secs` 90、`log_max_bytes`、`inbox_compact_min_lines`、`images_ttl_days`），`prepare_reply.py`、hook、心跳、发送层共用，不再各写各的

## 架构

```
微信用户 → ilink 服务器 → bridge.py serve → inbox.jsonl
    → hook（5s 轮询）→ prepare_reply.py → to_reply.json
    → wake → Muse Worker → replies.jsonl → send_replies.py
    → bridge.py send → ilink 服务器 → 微信用户
```

详细流程、文件说明见 [docs/STATE.md](docs/STATE.md)。改造分析与方案见 [docs/remodel-plan.md](docs/remodel-plan.md)。

## 分支历史

以下分支的内容已全部合入 `main`，12 个旧分支已于 2026-12-15 删除，仓库现在只留 `main`。2026-12-20 经 PR #1 合入一轮可靠性优化（seen 去重窗口按到达顺序保留、journal 压缩加锁防并发追加丢失、活跃 claim 读取去重并跳过坏行、测试隔离不再污染真实状态目录），同日部署到运行机，离线测试增至 109 项。其中 `fix/leftover-issues` 最后一个未合并提交（.gitignore 补 supervisor 锁文件与日志、仓库卫生测试、README 合并状态修正）也在同日合入。以下列表保留作历史记录，方案文档仍在 `docs/` 下。

- `feat/ack-status-observability`：即时确认、状态汇报、5s 轮询、抑唤修复、serve 取证。
  方案见 [docs/plan-ack-status-observability.md](docs/plan-ack-status-observability.md)。
- `fix/long-task-result-and-rescue`：在其之上修长任务结果被吞、长任务被救援抢占、
  取证粒度不足、三处超时常量漂移。方案与验证见
  [docs/plan-fix-long-task-result.md](docs/plan-fix-long-task-result.md)。
- `fix/documented-problems-solution`（基于上一支）：修好 linger 漏接、
  看门狗抑唤 600→180、worker 启动打点、serve 暂停期间心跳，并附离线测试与书面结论。
  见 [docs/SOLUTION.md](docs/SOLUTION.md)。以上三支已于 2026-12-02 合进 `main` 并部署到运行机。
- `fix/leftover-issues`：serve 写保护、systemd 监督、消息段异常隔离、ack 前移到落 inbox 即时。
  方案见 [docs/plan-leftover-issues.md](docs/plan-leftover-issues.md)。2026-12-06 部署到运行机，
  2026-12-07 已合入 `main`（连同后续提交：单实例锁与 drain 等待、消息循环内心跳、`stale_secs`
  回退值统一 120、按媒体/文本分档的认领租期、发送 journal 与崩溃留痕、混合失败关单加
  `media_retry.jsonl` 独立重试队列），随后并入 send 层拆分（`send_state` / `send_claim` /
  `send_deliver` / `send_settle`）与 `serve_supervisor.sh` 监督。
- `fix/rescue-lease-and-send-durability`（基于 `fix/leftover-issues`）：心跳租约（`--for`）修长调用被
  误判、`reply_and_linger.py` 后台心跳与按批次发送超时、三处原子写补 fsync、serve 写失败独立退避、
  linger 交接失败回落唤醒。方案与验证见 [docs/plan-rescue-lease.md](docs/plan-rescue-lease.md)。
- `fix/retry-queue-self-contained`（基于 `review/optimizations-batch1`）：汇总评审三个并行分支，
  并修掉「inbox 归档把媒体重试的联系人一起搬走」——重试条目自带收件人，归档跳过仍被引用的行。
  见 [docs/plan-review-20261207-branches.md](docs/plan-review-20261207-branches.md)。
- `fix/serve-clock-invariant`（基于 `main`）：serve 日志时区改为进程内强制 UTC，看门狗对
  “未来时间戳”fail-closed，避免换一种方式启动后监督静默失效。见
  [docs/plan-serve-clock-invariant.md](docs/plan-serve-clock-invariant.md)。
- `fix/media-retry-claim-and-journal`（基于 `fix/leftover-issues` 顶端）：给媒体重试队列补认领（防止两个
  发送进程重发同一张图）、无联系人条目改为 3 次上限、ack/status 不再进重试队列、journal 定期压缩。
  方案与验证见 [docs/plan-media-retry-hardening.md](docs/plan-media-retry-hardening.md)。
  另外把 `send_replies.py` 拆成 state/claim/deliver/settle 四层加薄 CLI（行为等价已验证），
  并用进程身份（pid+boot+start）修 PID 复用、给 `unconfirmed_sends.jsonl` 加轮转、
  给语音/文件/视频加类型探测。见 [docs/plan-send-layer-split.md](docs/plan-send-layer-split.md)。

## 快速开始

```bash
python3 bridge.py login        # 取绑定二维码，微信扫码
python3 bridge.py wait-login   # 等确认，保存 auth.json
python3 bridge.py serve        # 长轮询收消息
```

再配一个 hook（见 `hooks/`）：`wechat-clawbot-inbox`（收消息唤醒 worker）；`wechat-clawbot-serve`（serve 看门狗）已停用，监督交给 1 分钟守望 cron。worker prompt 在 `hooks/wechat-clawbot-inbox.json` 里。

日常维护（建议每日 cron 一次）：

```bash
python3 bridge.py maintain   # 归档已处理的 inbox 行到 inbox.old.jsonl，清理过期图片
```

`bridge.py serve` 启动时也会自动跑一次 `maintain`。注意只归档已在 `processed.json` 里的行，未处理行一律保留。

## 实测性能（2026-12-02–12-06，北京时间）

第一条消息冷启动（inbox 落盘 → 发出）：

| 轮次 | inbox→hook 唤醒 | hook 唤醒→发出 | 总计 |
|---|---|---|---|
| 白天 | 7.0s | 19s | 26s |
| 夜间 00:22 | 7.2s | 52s | 59s |
| 夜间 00:43 | 9.2s | 71s | 80s |
| 隔夜第一条 08:28 | 10.3s | 108s | **118s** |
| 上午 09:09 | 7.3s | 46s | 53s |

对照：跟进消息唤醒→发出 12s，linger 跟进 12–16s。另有微信→服务器收消息 12–50s（服务端，不可控）。

部署后实测（2026-12-02 15:10 真机测试）：ack 约 8 秒发出；wake→started 一次 7 秒、一次 67 秒。生产数据（2026-12-02–12-06，`worker_times.jsonl`：58 次 wake、52 组 wake/started 配对）：中位数 16 秒，17 组超过 40 秒，最长 914 秒。同一条消息（12-04 下午）在约 97 分钟里被反复救援唤醒，每 240 秒一次——worker 被单次长调用阻塞时刷不了心跳，`stale_secs=240` 照样判死。

2026-12-06 11:30 部署 `fix/leftover-issues` 后验证（注入测试消息）：hook 约 6 秒唤醒，wake→started 6 秒，注入后 13 秒回复发出。部署后头三条真消息（11:36 前后）全部正常走通，其中一条 wake→started 仅 2 秒。2026-12-06 下午监督方式已改：11:52 与 13:57 两次换机把 `/etc` 下的 systemd 单元清掉、serve 各断 1 小时 20 分钟与 4 分钟，现改用直接后台进程加 1 分钟守望 cron，不再依赖 `/etc`。

2026-12-06 下午速度改造验证（注入 + 真消息）：分级 `light`（“在吗”）一次唤醒、tier 正确、worker 启动后 8 秒发出（但 wake→started 当日 61–195 秒，总计 204 秒）；hook 的 linger 交接实测触发 5 次，跟进消息三次无新 wake 直接由 linger 拾取、热路径 39 秒→22 秒→17 秒；单次 `linger_watch` 前台实测可跑满 600 秒，说明早死不是 exec 超时，是 worker 执行本身提前结束。冷启动 wake→started 当日 61–195 秒（早前 8–13 秒），是剩余大头，桥代码降不了。

## 瓶颈（按影响排序，都有证据）

1. **Worker 冷启动 / 首轮**（仍在）：唤醒→发出 19–108s，占总耗时 73–92%。同一时段可 12s 可 108s。慢在运行时拉起 worker，不是发图、typing、提示词或发送的问题。`worker_times.jsonl` 打点已上线：wake→started 中位数 16 秒，约三分之一超过 40 秒，最长 914 秒（2026-12-02–12-06 生产数据）。单靠桥代码降不了这段时间。
2. **微信 → 服务器 12–50s**（仍在，服务端，动不了）。用户从点发送到看到任何反馈，下限就是这段加处理时间。即时确认只能让“系统是否收到”变清楚，不能把绝对等待压到 12 秒以内。
3. **Hook 轮询**：**已改为 5s**（轮询下限就是 5s）。
4. **serve 频繁死亡**（死因未定）：2026-12-02 之前 17 次；部署新版后仍约每 2 小时死一次（`bridge.log` 里 53 次 `serve starting`，12-05 全天约每 2 小时一次）。死前最后一条常是 `getUpdates error: Remote end closed connection`（该错误本身会被捕获重试），随后无任何退出记录：新版运行以来 FATAL 0 条，信号日志仅 1 条（12-03 09:43 收到 SIGTERM 干净退出）；单次运行内 RSS 稳定（约 17–25 MB），OOM 计数读不到（`n/a`）。2026-12-06 查明一部分“死亡”是机器换机（约每 2 小时一次，收 SIGTERM，`/etc` 被清）；监督已于 2026-12-06 下午改成直接后台进程加 1 分钟守望 cron，不再依赖 `/etc`。写保护与消息段隔离已上；死因本身仍未定，部署后观察中。2026-12-06 又补两条防误判：serve 启动即抢 `.serve.lock`，第二个进程直接退出（重启靠 kill PID 再拉起，双开会同 token 双拉同一 update buffer，看起来就像“无故死亡”+重复投递）；心跳在消息循环里也发（每条消息前、每张图下载后），70 秒长轮询叠加图片下载造成的心跳空窗从可能超 130 秒压到 ≤70 秒，不会因为守望脚本 180 秒判陈而杀掉健康进程。
5. **Hook 抑唤矛盾**：**已修复**。过期任务立即救援；新鲜窗口与防抖都读 `bridge_config.json` 的 `stale_secs`（默认 120，需配 worker 心跳）。但有缺口：worker 被单次长调用阻塞超过 240 秒、刷不了心跳时仍会被判死——12-04 下午同一条消息在约 97 分钟里被反复救援唤醒。

另外一个已证伪的方向：**inotify 帮不上唤醒**。`wake()` 只是 hook 脚本打印的一行结果，只有轮询 tick 能触发，常驻监听进程自己唤不醒 worker。

## 待解决问题

逐项结论、根因和验证步骤见 [docs/SOLUTION.md](docs/SOLUTION.md)。

- [x] **即时确认（代码已上，运行机默认关闭）**：serve 落 inbox 后按批只发一条「已收到 N 条指令，正在唤醒 Muse。」（`kind=ack`，不标 processed）；运行机 `ack_immediate=false`（2026-12-02 用户定），改 true 重启 serve 即开。
- [x] **Hook 5 秒 + 抑唤修复**：`poll_interval_secs=5`；过期立即救援。
- [x] **状态汇报**：长任务走 `kind=status`，终态只发一次；禁止把「我在做」写成无 kind 的终态（否则真结果会被去重丢掉）。
- [x] **Linger 漏接（08:56）**：`linger_watch.py` 不再把启动时已在 inbox 的未处理消息当成已知。
- [x] **Worker 启动打点**：hook 写 `wake`，worker 首动作写 `started`。
- [ ] **Linger 延长验证**：数字已改为闲 1800 秒 / 总 60 分钟（2026-12-02 上线测试）。2026-12-06 速度改造（心跳 + hook 交接 + 发等合一）后，跟进消息三次无新 wake 直接由 linger 拾取、热路径 17–22 秒；但 worker 执行提前结束、等待子进程连带被杀，实测有效窗口只有几分钟（多数 1–3 分钟），不是 30 分钟。冷启动 wake→started 当日 61–195 秒（早前 8–13 秒），是剩余大头，桥代码降不了。
- [ ] **serve 死因定性**：仪表已跑 4 天：仍约每 2 小时死一次，死前常是 getUpdates error、无 FATAL、无信号记录（仅 12-03 一次 SIGTERM），RSS 稳定、OOM 计数读不到。2026-12-06 查明一部分是机器换机（约每 2 小时一次，收 SIGTERM）；监督已改成直接后台进程加 1 分钟守望 cron。仍未定性，部署后观察重启间隔。
- [ ] **Worker 冷启动本身**：打点已有（wake→started 中位数 16 秒，约三分之一超过 40 秒，最长 914 秒）；极简上下文对照和常驻寿命必须在真实运行时测。桥代码降不了 19–108s。
- [ ] **隔夜第一条**：只有常驻 worker 能覆盖隔夜 8 小时，linger 60 分钟不够。但常驻已决定不做（2026-12-06 用户定：容易出岔子），隔夜第一条只能接受冷启动，即时确认是唯一的缓解。

完整方案、改动位置、风险与回滚，见 [docs/remodel-plan.md](docs/remodel-plan.md)。离线测试：`python3 tests/test_contract.py`（109 项，2026-12-20）。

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
