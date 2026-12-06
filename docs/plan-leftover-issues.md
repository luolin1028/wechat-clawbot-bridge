---
title: wechat-clawbot-bridge 遗留问题解决方案（fix/leftover-issues）
summary: 以真实 clone 的 main（077347e）为基线重做 fix/leftover-issues：serve 的 inbox 追加与游标落盘加 OSError 退避重试并在失败时回退游标、启动探测磁盘余量、systemd Type=notify + WatchdogSec=300 接管监督、消息处理段逐条 try/except、ack 从 hook 5 秒 tick 前移到落 inbox 即时触发；重读后修正三点结论——serve 死亡不是未捕获异常（FATAL 0、无信号记录、RSS 稳定），图片入站已在 main 实现（voice/file/video 仍未做），常驻 worker 已由用户决定放弃，因此隔夜第一条暂无桥侧解法。
---

# 遗留问题解决方案

分支：`fix/leftover-issues`，基线 `main` @ `077347e`（2026-12-06 重新 clone 的真实文件）
日期：2026-12-06（上海时间）

## 一、这轮为什么重做

上一版是在 `54578f7` 上做的，且基线文件来自 raw 文本路径（少了空行）。这轮用真实 clone 重做，同时 `main` 已经前进了 3 个提交：

- `89fcb45` 把线上已验证的**图片接收**合进 main（`bridge.py` +172 行：`_parse_aes_key` / `_aes_ecb_decrypt` / `_cdn_download_url` / `_download_media` / `_guess_image_ext` / `_receive_image_item`）。
- `b1ace27` 让 README 对齐真机数据（serve 死亡、唤醒耗时、linger 实测）。
- `077347e` 记录「常驻 worker」经用户决定不做。

这三点直接改了两条结论，见第五节。

## 二、七条遗留项逐条

### ① serve 频繁死亡（约每 2 小时一次，死因未定）——守卫仍在，定性修正

真机证据（README，2026-12-02–12-06）：`bridge.log` 里 53 次 `serve starting`，12-05 全天约每 2 小时一次；死前最后一条常是 `getUpdates error: Remote end closed connection`（该错误本身被捕获重试）；**FATAL 0 条**，信号日志仅 1 条（12-03 09:43 SIGTERM 干净退出）；单次运行 RSS 稳定 17–25 MB；cgroup OOM 计数读不到（`n/a`）。

因此「循环里 `OSError` 打死进程」不再是首要嫌疑——真发生的话 `entry()` 会写下 FATAL traceback。守卫改为**防御性**保留：`_with_retry()`（4 次指数退避，绝不外抛）、`append_inbox_entry()`（flush+fsync）、`save_cursor()`；写入失败时**不推进服务端游标**并丢弃该 id 的 `seen` 记录，下一轮重新投递，避免静默丢消息；启动时 `check_disk_space()` 打剩余空间，低于 50 MiB 记 WARNING。

真正的止血是 ②：死因未定时，把「停机到被发现」从 15–36 分钟压到 5 秒，比继续猜根因更划算。

### ② 看门狗轮询停滞（15–36 分钟才检查一次）——systemd 接管

唯一调度来源是 hook 运行时，仓库里没有 systemd unit。新增 `systemd/wechat-clawbot-serve.service`：`Type=notify` + `WatchdogSec=300`（心跳 60 秒一次，`log_heartbeat()` 同时发 `WATCHDOG=1`；300 秒 = 五个节拍，漏一个节拍不会误杀）、`Restart=always` / `RestartSec=5`、进程退出立刻回来。看门狗取 300 而不是 120 秒的原因：一次 `getUpdates` 长轮询可占 70 秒，加上两条图片各 30 秒 CDN 下载，消息循环里健康进程也可能 130 秒没有心跳，120 秒会重启一个没病的 serve。不再用 `pgrep -f "bridge.py serve$"` 认领进程（PID 复用会认错、可能误杀），systemd 直接跟踪 child。加固：`User=root`、`NoNewPrivileges`、`ProtectSystem=strict`、`ReadWritePaths` 限定桥目录、`CapabilityBoundingSet=` 清空。

### ③ 消息处理段逐条 try/except（SOLUTION.md 写「故意未做」）——改，但不再声称治死因

原方案的顾虑是「死因未定前包一层会吞真 bug」。FATAL 0 说明退出不是未捕获异常，所以这里也不把 try/except 当死因解药；它的价值是隔离：一条格式异常的消息、或一张在 `_receive_image_item` 自身 except 之外炸掉的图片，只损失自己那条，不会让整批消息一起丢。异常记单行 traceback 与 `stats["errors"]` 计数后 `continue`。

### ④ 「已收到指令」ack 前移——真机 8 秒里能省的 0–5 秒

真机实测 ack 约 8 秒发出，其中包含等 hook 5 秒 tick。改为：本批消息全部落盘后，`enqueue_ack(ack_mid, ack_count)` 只写一条确认（首条 message_id，文案带数量，多条时为「已收到 N 条指令，正在唤醒 Muse。」），在 `.state.lock` 下追加进 `replies.jsonl`（fsync）→ `trigger_sender()` 1 秒节流拉起 `send_replies.py`。hook 里整段 ack 删除，只做 prepare 与 wake。仍走单一发送出口，`acked.json` 跨进程去重。`bridge_config.json` 新增 `ack_immediate`（默认 true）。

### ⑤ Linger 延长（闲 30 分钟 / 总 60 分钟）——已在 main 上线，仍待真机验证

数字已改为 1800/3600 并上线（`docs/SOLUTION.md`、README）。新证据是：worker 有时回完直接结束、不 linger，延长是否真的省下冷启动还要看真实使用。这条不需要再改代码。判据加时间界：只看**同一 15 分钟窗口内**出现 `wake` 却没有配对的 `started`（以及该窗口内的 rescue 次数），不要跨天比对——跨天会把「worker 当晚正常退出」误判成「延长没生效」。

### ⑥ 隔夜第一条——常驻 worker 已被否，桥侧无解

`077347e` 记录了用户决定不做常驻 worker。那么 60 分钟 linger 覆盖不了 8 小时空窗这件事，桥侧就没有替代路径了；能做的只有继续压缩冷启动（见 ⑦）与保持 ack 及时。文档保留这条为「已知无解」，不再提常驻保活方案。

### ⑦ Worker 冷启动——仍解决不了，但量化更清楚

真机生产数据（2026-12-02–12-06，58 次 wake、52 组配对）：wake→started 中位数 16 秒，17 组超过 40 秒，最长 914 秒。这段发生在「hook 打印 wake」到「运行时真把 worker 拉起来」之间，桥只发信号，动不了运行时。

### ⑧ 微信→服务器 12–50 秒——服务端，动不了

能压的只有自家这段（④ 的 ack 前移）。绝对下限由服务端决定。

### ⑨ 另一个真问题：长调用会触发每 240 秒的救援唤醒

README 记录：12-04 下午同一条消息在约 97 分钟里被反复救援唤醒，每 240 秒一次——worker 被单次长工具调用阻塞时刷不了心跳，`stale_secs=240` 照样判死。这不是七条里的一条，但是同一类「状态被误判」的问题。桥侧可做的：`stale_secs` 提到 600（代价是死 worker 的救援晚 6 分钟），或让 worker 在长调用前先 `touch_processing.py`。本分支不改，因为要配合 worker prompt 一起调。

## 三、图片 / 语音入站现状

- **图片已在 main 实现并上线验证**（类型 2）：`_receive_image_item()` 下载 CDN 密文、`_aes_ecb_decrypt()`（openssl 子进程，AES-128-ECB，PKCS#7）解密、按魔数猜扩展名存到 `images/`，条目里带上 `image_paths`；下载失败只记日志，消息仍然入队。失败路径落在 `try/except` 里，正好被 ③ 再兜一层。
- **语音 / 文件 / 视频仍未接收**：`extract_text()` 只处理 `type == 1`，图片走单独分支，类型 3/4/5 现在只打一行 `ignoring non-image media message ... (voice/file/video not received yet)`。**注意：`type 3/4/5 = 语音/文件/视频` 这个映射来自代码注释，未在真机抓包核实**，实现前应先用一条真实语音消息打印 `item_list` 确认类型号。要做的话照图片那条链复制：把 `encrypt_query_param` + `aes_key` 存进 inbox，worker 侧下载后 AES-128-ECB 解密，加大小上限（建议 10 MiB）与扩展名白名单。

## 四、部署顺序（单元落地当天必须做完）

1. 停掉旧的 `wechat-clawbot-serve` hook 看门狗（hook 里的 serve 检查/重启分支），否则 systemd 与 hook 会双监督、可能双拉 serve，`auth.json` 被两个进程同时长轮询。
2. 先把 `bridge.py` 拷到运行机，**再**拷 hook 脚本——顺序不能反：先拷 hook 的话，旧 serve 不写 ack、新 hook 也不写，确认会停摆直到 `bridge.py` 落地；反过来安全（`acked.json` 会挡掉旧 hook 的重复确认）。
3. `systemctl daemon-reload && systemctl enable --now wechat-clawbot-serve`，用 `systemctl status` 确认 `active (running)`、`WatchdogSec=5min`。
4. 在运行机上执行 `systemd-analyze verify /etc/systemd/system/wechat-clawbot-serve.service`（审查时已在运行机上对分支单元文件跑过，exit 0，仅有无关系统 timer 警告；落地时对正式路径再跑一次）。
5. `bridge_config.json` 的 `ack_immediate` 保持默认 true，不要置 false——置 false 会直接关掉确认，本分支的 hook 已删 ack 段，没有可回退的旧 ack 路径。
6. 观察 24 小时：`serve starting` 间隔、`watchdog` 重启次数、ack 入队时间。

## 五、验证

    python3 tests/test_contract.py     # 28 项离线契约测试，必须全绿
    python3 -m py_compile bridge.py

部署后确认：`bridge.log` 出现 `disk free N MiB`；`systemctl status wechat-clawbot-serve` 为 `active (running)` 且 watchdog 正常；发一条消息，ack 在 `inbox.jsonl` 落盘后约 1 秒内**入队**（真正发出还受 `send_replies.py` 与微信上行影响，不能按 1 秒承诺）；`journalctl -u wechat-clawbot-serve` 无 `sd_notify failed`。

## 六、重读后与上一版结论的差异

1. **serve 死因**：上一版把「循环里 OSError」当成主要根因；真机 FATAL 0 + 无信号记录 + RSS 稳定把这条降级为「防御性覆盖」，主因仍未定，缓解手段改为 systemd 秒级重启。
2. **图片入站**：上一版列为「没做但做得了」；main 已在 12-03 实现并上线，只剩语音/文件/视频未做。
3. **隔夜第一条**：上一版给的替代路径是「常驻 worker 保活」；`077347e` 已决定不做常驻，这条现在是已知无解，只剩压缩冷启动。
4. **新增**：长调用超过 240 秒会引发反复救援唤醒（12-04 实测 97 分钟内多次），属于同一类误判问题，本分支不动，留给 `stale_secs` 与 worker 心跳一起调。
5. **未变**：冷启动、微信上行、看门狗 tick、ack 延迟、消息段隔离的结论与上一版一致，只是量化更细（wake→started 中位数 16 秒、33% 超 40 秒、最长 914 秒）。

## 七、未纳入本分支

- `send_replies.py` 认领后 `open(REPLIES, "w").close()` 直接截断，认领落盘到 `sending.json`（`atomic_write`）：截断后、发送前崩溃，这批回复只能靠 `to_reply.json` 重新唤醒补回，`ack` 永久丢失。
- `prepare_reply.py` / `touch_processing.py` / `send_replies.py` 三处 `atomic_write` 没有 `fsync`，断电可能读到空文件并重放历史。本分支只在 serve 侧补了 fsync。
- `systemd` 单元已按运行机改完（`User=root`、`/home/hatch`、`WatchdogSec=300`、`TimeoutStopSec=90`，无 `%h`），`systemd-analyze verify` 已在运行机上对分支单元跑过（exit 0），落地时对正式路径再跑一次。
