# 发送层拆分与三个收尾缺陷（2026-12-07）

基线：`fix/media-retry-claim-and-journal`（`9946ee5`，含 9923661、5112699 的媒体重试加固）。

## 一、为什么拆

`send_replies.py` 到 876 行，同一件事写了好几遍：

- `.state.lock` 的 `os.open + flock + finally 解锁` 出现在认领、媒体重试认领、媒体重试释放、结算四处；
- `sending.json` 的“丢掉过期认领”过滤出现两处；
- `unconfirmed_sends.jsonl` 的追加（json + flush + fsync）出现两处；
- JSON 读写三份拷贝（`load_json` / `atomic_write` / `read_lines`）。

路径和超时全挤在入口文件里，测试只能靠改模块属性来重定向，每加一个状态文件就要再记一次。

## 二、拆成什么

| 文件 | 职责 |
|---|---|
| `send_state.py` | 路径与常量、`state_lock()` 上下文管理器、`load_json/atomic_write/read_lines`、发送 journal（追加/恢复/压缩）、进程身份、`append_unconfirmed`（含轮转） |
| `send_claim.py` | `claim_key` / `claim_ttl_secs` / `line_key`、`load_lookup()`、`claim_replies()`：锁内去重 → 标记 → 先写 journal 再截断 `replies.jsonl` |
| `send_deliver.py` | `send_line()` 与 0/2/3 契约、媒体重试队列（入队/认领/合并写回/drain/计划重试）、`deliver()` |
| `send_settle.py` | `settle()`：关单规则、释放认领、acked/to_reply、混合失败拆分与重排 |
| `send_replies.py` | 83 行入口：恢复 journal → 读 lookup → drain 重试 → 认领 → 发送 → 结算 → 输出 |

`python3 send_replies.py` 仍是唯一入口，worker prompt、hook、`reply_and_linger.py` 都不用改。
但**部署必须连四个模块一起拷**（AGENTS.md 已写明），只拷入口会 ImportError。

### 为什么不用包（`sendcore/`）

运行机是“把文件拷进目录就能跑”的部署方式，加一层包目录意味着多一个会被漏拷的层级；
四个同级模块加一个入口在同样风险下更直观，也不改变 `sys.path` 行为（脚本所在目录天然在
`sys.path[0]`）。

## 三、行为等价的验证方式

不只依赖单元测试。用 `git show HEAD:send_replies.py` 取出重构前脚本，与新版放在两个独立目录，
同一份桩 `bridge.py`，跑四组固定场景：

1. 混合失败（文本成功 + 图片失败 + ack）
2. 纯失败（终态文本 exit 2）
3. 媒体重试队列里有一条可成功的记录
4. 重复终态行 + 同消息 ack

逐项比对：stdout JSON、`processed`、`processing`、`acked`、`to_reply`、`media_retry`（含 attempts）、
`replies.jsonl` 剩余行、`bridge.py` 调用顺序与参数。**四组全部 IDENTICAL**。
契约测试 62 项同时全绿。

## 四、三个收尾缺陷

### ① PID 复用导致过期认领永不恢复

`recover_journal()` 原来用 `os.kill(pid, 0)` 判活。崩溃进程的 PID 被系统复用后，那条已过期的
认领会被当成“仍在发送”，既不报也不再重试，等于永久沉默。

**修复：** 认领时把进程身份写进 journal 与 `sending.json`：
`{pid, boot_id, proc_start, hostname}`。判活要求四项全部匹配——同一台机器、同一个 boot、
pid 存在，且 `/proc/<pid>/stat` 的 starttime 与记录一致。PID 被复用、换机、重启后身份都对不上，
记录会被正确判死并写入 `unconfirmed_sends.jsonl`。`boot_id` 或 `/proc` 不可读时退化为原来的
pid 判活，不引入新失败点。

### ② `unconfirmed_sends.jsonl` 无轮转

只在真正丢失时写入，但没有任何上限，极端连续故障会把磁盘写满。

**修复：** `append_unconfirmed()` 在追加前检查大小，超过 1 MiB 就把现有文件改名为 `.1`
（保留一代），再写新文件。仍是“证据文件”，不做内容合并。

### ③ 语音/文件/视频的类型号没人核实

`3/4/5 = 语音/文件/视频` 只来自代码注释，真机从没验证过；直接照它写解析有猜错的风险。

**修复（取证，不是实现）：** 首次遇到未知媒体类型时，把 `message_type`、`guessed_kind`
和每个 item 的 `type` 与**键名列表**写入 `media_probe.jsonl`，每种类型只记一次。
只记结构，不记文本、不记媒体内容、不记用户 id。下一条真实语音消息落地后，就能用这份记录
确认映射，再决定实现方式。日志里同时打一行，方便当场看。

## 五、验证

    python3 tests/test_contract.py     # 68 项全绿
    python3 -m py_compile bridge.py send_replies.py send_state.py \
        send_claim.py send_deliver.py send_settle.py

新增 6 项：身份识别活进程、拒绝复用 PID、拒绝已死/异地身份、journal 恢复用身份而非裸 PID、
`unconfirmed` 超限轮转、媒体探测每种类型只记一次且不含内容。

## 六、风险与回滚

| 改动 | 风险 | 回滚 |
|---|---|---|
| 拆模块 | 部署漏拷模块 → ImportError，发送停摆 | 保留旧 `send_replies.py`（本提交前的版本）即可整体回退；模块间无隐藏状态 |
| 身份判活 | `/proc` 不可读时退化为 pid 判活（原有行为） | 删除 `ident` 字段，恢复只看 pid |
| unconfirmed 轮转 | 轮转后旧一代被覆盖（保留一代） | 调大 `UNCONFIRMED_MAX_BYTES` 或去掉轮转 |
| 媒体探测 | 每类型写一行，可忽略；只记结构 | 删 `probe_media_shape` 调用 |

## 七、仍未做

- 语音/文件/视频入站实现：等 `media_probe.jsonl` 收到真实样本、确认类型号之后再写解析。
- `media_probe.jsonl` 与 `unconfirmed_sends.jsonl` 都在 `.gitignore` 里，属于运行期状态。
