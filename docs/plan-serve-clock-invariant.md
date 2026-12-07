# serve 时钟约定收口（fix/serve-clock-invariant）

基线：`origin/main` @ `9e2280e`。日期：2026-12-07。

## 一、这一版改了什么（评审）

`743a6db` → `9e2280e` 四笔，目标是让 serve 死亡可归因：

1. `743a6db`：`serve starting` 行带 `boot_id`。
2. `85b92f2`：看门狗比较“上一条 serve starting 的 boot_id”与当前 boot_id，产出 `boot_changed`
   （true 换机 / false 同机 / null 未知），随 wake 一起交给 worker 报告。
3. `a9c0976`：刚启动但还没心跳的 serve 给 180 秒宽限（否则会杀掉健康的刚启动进程，12-06 真实发生过）；
   看门狗脚本 `export TZ=UTC` 解析日志。
4. `9e2280e`：重启命令加 `TZ=UTC` 前缀。

这四笔都成立，`boot_changed` 是把“换机”和“同机被杀”分开的关键证据，宽限期也补上了真实的误杀场景。

## 二、留下的一个洞：UTC 只靠启动命令维持

`bridge.py` 的 `log()` 用 `time.strftime()`，取的是**进程本地时区**。这一版通过两条外部约定让它变成 UTC：
看门狗脚本 `export TZ=UTC`，以及重启 prompt 里的 `TZ=UTC setsid nohup ...`。

问题在于“约定”不在进程里：

- 手工 `python3 bridge.py serve`、换一个 supervisor、或某天重新启用 `systemd/wechat-clawbot-serve.service`
  （该单元**没有** `Environment=TZ=UTC`）启动，serve 就写回本地时间（+8 小时）。
- 看门狗按 UTC 解析 → 心跳时间戳落在未来 → `now - hb_epoch` 为负 → 恒小于 `STALE_SECS`
  → **永远判为“心跳新鲜”**。serve 卡死也不报警，监督静默失效，而且日志里没有任何异常。

这正好是这段时间一直在追的那类故障：不是崩，是**监督自己失明**。

## 三、修复

### 1. 进程内强制 UTC（`bridge.py`）

新增 `force_utc_logging()`：`os.environ["TZ"]="UTC"` + `time.tzset()`，在 `cmd_serve()` 的**第一行**调用——
早于任何 `log()`、早于 `load_auth()` 的失败日志。这样无论谁、以什么方式启动，serve.log 都是 UTC，
不再依赖启动命令是否带前缀。看门狗和 prompt 的 `TZ=UTC` 保留，作为双保险，但不再是唯一保障。

### 2. 看门狗对未来时间戳 fail-closed（`hooks/wechat-clawbot-serve.sh`）

遇到无法解释的时间戳（超过当前时间 120 秒以上），不再当作“新鲜”，而是记一行
`heartbeat timestamp is in the future (TZ mismatch?); treating as stale` 后按“卡死”处理。
后果是有可能多重启一次健康进程；但重启后 `force_utc_logging()` 生效，格式自愈，
比“永远不报警”安全得多。启动行宽限分支同样处理。

## 四、验证

静态：`python3 -m py_compile bridge.py`、`bash -n hooks/wechat-clawbot-serve.sh`。
契约测试：`python3 tests/test_contract.py` → **71 项全绿**（新增 3 项：`force_utc_logging` 真的把进程切到 +0000、
`cmd_serve` 在第一条 log 之前调用它、看门狗含未来时间戳分支）。

看门狗行为用桩运行时实测四种情况（伪造一个 cmdline 匹配 `bridge.py serve$` 的进程）：

| 场景 | serve.log 内容 | 结果 |
|---|---|---|
| A 本地时间戳（领先 8 小时） | heartbeat 本地时间 | 记 `TZ mismatch?` 并 **WAKE**（自愈） |
| B UTC 新鲜心跳 | heartbeat 当前 UTC | SILENT `heartbeat fresh` |
| C 只有刚写下的启动行 | serve starting（UTC） | SILENT `starting, no heartbeat yet` |
| D 20 分钟前的心跳 | heartbeat（UTC，-20min） | WAKE `wedged` |

## 五、风险与回滚

| 改动 | 风险 | 回滚 |
|---|---|---|
| `force_utc_logging()` | 进程内 TZ 被改成 UTC：`bridge.log` 里其它行的时间也变 UTC（人类阅读需要换算，此前已按 UTC 约定） | 删除调用；但随之恢复“取决于启动方式”的老问题 |
| 看门狗 fail-closed | 时间戳格式异常时会多一次重启 | 去掉 `hb_epoch > now + 120` 分支（恢复静默失明） |

## 六、顺带记录，未改

- `systemd/wechat-clawbot-serve.service` 仍没有 `Environment=TZ=UTC`。现在不影响正确性
  （进程内强制），但如果哪天重新启用 systemd，建议补上，避免两份文档打架。
- `boot_changed` 依赖 serve.log 里“最后一条 serve starting”。若某天有别的机制在开机时自动拉起
  serve，换机后的第一次比较会读到新 boot 的行而返回 false；目前没有这种机制，先不处理。
- serve 死因仍未定性；这次只是让“换机 vs 同机被杀”可区分，以及让监督不会因为时区而静默失效。
