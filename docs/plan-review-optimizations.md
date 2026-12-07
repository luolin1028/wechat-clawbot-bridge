# 评审：可落地优化与分批计划

日期：2026-12-07
范围：对 `main`（含已合入的发送层拆分 `send_state/claim/deliver/settle`）做一次静态评审，聚焦「README 未列出、或列了但代码未落地」的优化点。
原则：不削减 Muse 能力、不引入消息丢失或重复、改动分批、每批单独验证。

## 一、总体结论

链路的工程化程度已经很高：发送层四拆分、认领去重、0/2/3 发送出口契约、journal 崩溃取证、`identity`（pid+boot+start）防 PID 复用、`tier` 分级、linger 心跳与 hook 交接都成立。README 自列的几条大瓶颈（worker 冷启动 19–108s、微信端 12–50s、serve 死因、linger 有效窗口只有几分钟、隔夜首条）确属桥代码之外的运行时问题，本评审不重复处理。

本评审只给出能在本仓库落地、且不改变既有契约的优化，按 `P0/P1/P2/P3` 分级，见第四节分批计划。

## 二、问题清单（分级）

### P0 一致性问题（先修，零/低风险）

- **P0-1 `AGENTS.md` 的 `stale_secs` 写 240，实际全链路 120。**
  `bridge_config.json`、`prepare_reply.py`（`DEFAULT_STALE_SECS`）、hook（`STALE_SECS` 缺省）都是 120。部署者照 240 调参会把救援延迟拉大一倍，重现「死 linger worker 藏消息数分钟」的坑。→ 统一为 120。

- **P0-2 `ack_immediate` 代码默认 `True`，与文档「默认 false」相反。**
  `bridge.py` `cmd_serve` 原为 `_cfg_bool("ack_immediate", True)`。配置缺失/损坏时回落 `True`，行为反转为「每条都发确认」，正是用户明确否掉的行为。→ 默认改 `False`。

- **P1-0（原 P0-3）「超时常量集中在 `bridge_config.json`」名不副实。**
  config 仅 5 项；真正决定成败的 `SEND_TIMEOUT_TEXT/MEDIA`(180/360)、`CLAIM_TTL_SECS/MAX`(420/1800)、`SERVE_LOCK_WAIT_SECS`(95)、`MEDIA_DOWNLOAD_TIMEOUT`(30)、`MAX_BUDGET`/`SEND_TIMEOUT_BASE/PER/CAP`(300/120/360/1800)、`MEDIA_RETRY_DELAY/MAX_ATTEMPTS`(90/3) 仍硬编码。→ 第二批把 `SEND_TIMEOUT_*`、`CLAIM_TTL_*`、`MEDIA_RETRY_*` 收进 config。

### P1 长期运行的资源问题（跑数周才显现）

- **P1-1 `inbox.jsonl` 只增不减且被高频全量读。** 写入 `append_inbox_entry` 只追加；读取端全是全量扫描：hook 每 5s `jq` 读整文件、`linger_watch.py` 每 2s `inbox_ids()`、`prepare_reply.py` 全量建 `by_id`、`send_claim.load_lookup()` 全量。已被 `processed.json` 覆盖的 inbox 行应归档到 `inbox.old.jsonl`，否则 5s 轮询的 IO/CPU 单调上升。

- **P1-2 `images/` 无 TTL 清理。** 每张收到的图永久落盘（0600），只增不删。→ 按 mtime 保留 N 天，清理挂在 serve 启动/心跳。

- **P1-3 `bridge.log` 无轮转。** 每 60s 一行心跳 + 每消息日志，长期增长；`unconfirmed_sends.jsonl` 已有上限轮转，主日志没有。→ `log()` 超阈值时 rotate（保留一代）。

- **P1-4 `trigger_sender()` 不回收子进程。** `subprocess.Popen(..., start_new_session=True)` 后从不 `wait()`，serve 长期运行会累积 zombie（当前 `ack_immediate=false` 不触发；开启后即脏）。
  **注意：不可用 `SIGCHLD=SIG_IGN` 修**——那会让 `subprocess.run`（`send_line`、openssl AES、`run_script`）拿不到 `returncode`。正确修法：把 Popen 存进模块级列表，serve 主循环每轮 `poll()` 回收已退出的。

- **P1-5 `check_disk_space()` 只在启动查一次。** 长运行磁盘满时只有 `_with_retry` 静默失败和重投。→ 把 `_free_mb()` 塞进 `log_heartbeat()`，心跳带 free。

### P2 协议/性能细节（需实测再定）

- **P2-1 `X-WECHAT-UIN` 每请求 `random_uin()`。** 设备指纹每请求漂移，可能提高风控识别。**先对照上游 `gfydfhcf/wechat-ilink-muse-bridge`、官方 demo 与 Go SDK 确认**；若上游固定，则改为登录后固定一次。

- **P2-2 图片下载在轮询主循环内同步串行**（单张 30s 超时）。已用「每张图后补心跳」缓解误杀，但多图会拖慢同批与轮询节奏。可选：decrypt+落盘丢后台线程/队列，主循环只入队（增加复杂度，需权衡）。

- **P2-3 `settle()` 在锁内做 5 次独立 `atomic_write`（各带 fsync+rename）。** 可合并为一次多文件写或对非关键文件降级。微优化，看性能数据。

- **P2-4 AES 走 `openssl` 子进程**，每图一次 fork、依赖 PATH。属刻意的「不加依赖」选择，保留；但需在安装条件里显式点明「机器必须有 openssl，否则收发图失败」。

### P3 可维护性

- **P3-1 `bridge.py` 仍是 53KB 单体**（login/serve/send/media/typing/status 全在一文件）。发送侧已拆四模块，建议对称拆出 media（AES/CDN/upload）与 cli（argparse+子命令），serve 单独 `bridge_serve.py`，`bridge.py` 只做入口路由。`tests/test_contract.py`（49KB 单文件）随之按模块对齐。

- **P3-2 `_sd_notify` 为死代码残留。** README/AGENTS 已弃用 systemd 改守望 cron，但 `_sd_notify("WATCHDOG=1"/"STATUS=serving"/"READY=1")` 仍在每心跳调用（非 systemd 为 no-op）。→ 清掉，避免误导。

- **P3-3 `cmd_status()` 有一处多余读**：先 `load_json(INBOX_FILE, None)`（jsonl 当 JSON 必失败返回 None），再逐行计数。→ 删除第一次 load（本批已含）。

## 三、明确不纳入优化的

以下为 README 已承认、桥代码降不了的问题，本评审不列为优化项：worker 冷启动 19–108s、微信端 12–50s、serve 死因定性、linger 有效窗口只有几分钟（worker 执行提前结束连带杀等待子进程）、隔夜首条只能接受冷启动。inotify 已被证伪。

## 四、分批计划

### Batch 1（本提交，零/低风险，静态可验）
1. `AGENTS.md`：`stale_secs` 240 → 120。（P0-1）
2. `bridge.py`：`ack_immediate` 代码默认 `True` → `False`，并加注释说明。（P0-2）
3. `bridge.py`：`cmd_status()` 删除多余的 `load_json(INBOX_FILE, None)`。（P3-3）
4. 新增本文件：完整评审与后续分批计划。

不改任何运行时行为契约；`ack_immediate` 读值仍以 config 为准（自带 config 为 false，行为不变），仅在配置缺失时与文档保持一致。

### Batch 2（资源自愈，需在运行机验证）
- P1-1 inbox 归档、P1-2 images TTL、P1-3 日志轮转、P1-4 子进程回收（poll 列表，**不用 SIG_IGN**）、P1-5 心跳带 free。
- P1-0 超时常量收口到 `bridge_config.json`。

### Batch 3（重构/协议，需数据支撑）
- P2-1 先核对上游再定；P2-2 图片下载异步化；P2-3 settle 合并写；P2-4 安装条件说明。
- P3-1 `bridge.py` 按模块拆分；P3-2 清 `_sd_notify`。

## 五、验证状态与限制

- 本批改动已用 `python -m py_compile` 做语法检查（Windows 本机可过）。
- **契约测试 `tests/test_contract.py` 无法在本机运行**：仓库为 Linux-only（`fcntl`、`/proc`、`openssl` CLI），当前环境是 Windows。请在 Linux 运行机跑 `python3 tests/test_contract.py` 后再合入/部署。
- Batch 1 的三处改动不改变任何状态机逻辑，预期不触及契约测试；若测试对 `ack_immediate` 缺省或 `cmd_status` 有断言，以测试结果为准并回退该处。

## 六、回滚

- 纯文本/常量与一处等价删除：`git revert` 本提交即可，无状态文件迁移、无数据重放风险。

## 七、Batch 2/3 落地情况（第二次提交）

### 已落地（Batch 2 + 部分 Batch 3）

- **P1-0 超时常量收口**：`send_state.py` 的 `SEND_TIMEOUT_TEXT/MEDIA`、`CLAIM_TTL_SECS`、`MAX_CLAIM_TTL_SECS`、`MEDIA_RETRY_MAX_ATTEMPTS`、`MEDIA_RETRY_DELAY` 改从 `bridge_config.json` 读（键 `send_timeout_text_secs` 等），缺省回落原值，行为等价。config 已同步补键。
- **P1-1 inbox 归档**：新增 `compact_inbox()`，在 `.state.lock` 下把 `processed.json` 命中的 inbox 行移入 `inbox.old.jsonl`（超 5MB 轮转 `.1`）；`append_inbox_entry` 改走同一 `.state.lock`（`_append_locked`），避免读改写丢行；未处理与不可解析行一律保留；行数低于 `inbox_compact_min_lines`（默认 2000）不动作。
- **P1-2 images TTL**：新增 `clean_images()`，删除 `images/` 下 mtime 早于 `images_ttl_days`（默认 7）的文件。
- **P1-3 日志轮转**：`log()` 超 `log_max_bytes`（默认 5MB）时把 `bridge.log` 轮转为 `.1`，保留一代。
- **P1-4 子进程回收**：`trigger_sender` 保存 `Popen` 到 `_sender_children`，serve 每轮 `_reap_children()` 用 `poll()` 回收。**未用 `SIGCHLD=SIG_IGN`**（会破坏 `subprocess.run` 的 returncode）。
- **P1-5 心跳带磁盘**：`log_heartbeat` 增加 `free_mb`。
- **运维入口**：新增 `bridge.py maintain`；serve 启动自动跑一次 `maintain()`。
- **P2-4 文档**：README/AGENTS 补 `openssl` 依赖与每日 `maintain` cron。

### 未落地（明确不做，附原因）

- **P2-2 图片下载异步化**：会改变「消息落 inbox 时 `image_paths` 是否就绪」的语义，worker 可能读到未就绪的图；需真机并发验证，本轮不改。
- **P2-3 settle 合并写**：动核心状态机（processed/sending/processing/acked/to_reply 的一致性边界），收益仅 fsync 次数；无法本地跑契约测试时不值得冒风险。
- **P3-1 `bridge.py` 大拆分**：大重构，必须配合完整契约测试分批做，本轮不做。
- **P3-2 清 `_sd_notify`**：`systemd/` 仍作为可选监督方式保留，清掉会破坏其 `Type=notify`/Watchdog；保留。
- **P2-1 `X-WECHAT-UIN`**：需对照上游实现确认；未确认前不动，避免引入风控回归。

### 验证与风险

- 12 个 `.py` 全部 `python -m py_compile` 通过。
- 契约测试仍未在本机运行（Linux-only）。已核对 `tests/test_contract.py` 硬断言：`SEND_TIMEOUT_MEDIA(360) > SEND_TIMEOUT_TEXT(180)`、`CLAIM_TTL_SECS(420) > SEND_TIMEOUT_MEDIA(360)` 在默认值下仍成立；未发现对 config 键集的精确断言。合入前请在运行机跑 `python3 tests/test_contract.py`。
- inbox 归档与 serve 追加都走 `.state.lock`；读者（hook/linger/prepare）读文件，归档用 atomic rename，不会读到半写文件。