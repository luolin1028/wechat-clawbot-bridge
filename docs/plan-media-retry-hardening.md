# 媒体重试队列加固（fix/media-retry-claim-and-journal）

基线：`origin/fix/leftover-issues` 顶端（`f2171ca`，已含 `fix/review-confirmed-defects` 的 8 处修正）。
日期：2026-12-06（上海时间）。

这轮先通读了新合入的三笔提交（`e3e27cd`、`373a262`、`f2171ca`），它们本身是对的：
混合失败关单、独立媒体重试、journal 留痕、按媒体/文本分档的认领租期、受控用户校验失败关闭、
图片文件名消毒、`processed.json` 损坏时拒绝运行。我没有重复这些工作，只补新路径上仍然存在的四个缺口。

---

## 一、缺口一：媒体重试没有认领，两个发送进程会重复发同一张图

`drain_media_retry()` 在拿 `.state.lock` 之前运行，队列本身也没有认领记录。触发 `send_replies.py` 的路径
有三条，彼此可以重叠：

- worker 的 `reply_and_linger.py`（每轮回复）
- `bridge.py serve` 在消息落盘后拉起的 ack 发送进程
- 媒体入队 90 秒后的 `schedule_media_retry()` 脱离进程

两条同时启动时，都会读到同一条待重试记录并各发一次。这正是项目契约里唯一禁止的错误（重复回复），
而且重试的是一条已经失败过一次的图片，用户会看到两张一样的图。

**修复：** 重试和主路径用同一套认领机制。`claim_media_retry_entries()` 在 `.state.lock` 下把
`message_id|retry|media_cmd` 写进 `sending.json`（租期 = 媒体发送超时 + 120 秒），发送结束后释放；
已被其他活进程认领的记录本轮不发送、不计入 3 次尝试，留在队列里等下一次。

## 二、缺口二：找不到联系人时无限重试

`drain_media_retry()` 对“inbox 里查不到这条消息的联系人”的分支只做了 `attempts += 1` 然后原样留着，
没有走 3 次上限。队列条目和文件永远不会消失，每次发送都重试一次，`attempts` 无上限增长——
与“3 次后可见丢弃”的契约直接矛盾。

**修复：** 与发送失败同一条计数与丢弃路径，达到上限写入 `unconfirmed_sends.jsonl`
（`state=media-dropped`）并在 stderr 点名。

## 三、缺口三：ack/status 被塞进媒体重试队列

关单逻辑把“该消息所有失败行”送进重试队列，判断条件是 `message_id in mixed`，没区分类型。
于是一条没发出去的 `kind=ack` 会进队列，在用户已经收到答案之后，再由重试进程补发
“已收到指令，正在唤醒 Muse。”——比丢失确认更糟。

**修复：** 抽出 `retry_parkable()`，只收终态行（`final`）。失败的非终态行仍留在 `replies.jsonl`，
下一轮因为该 id 已在 `processed.json` 而直接丢弃，不会补发。

## 四、缺口四：journal 只增不减

`sending_lines.jsonl` 每次认领、每次发送结果各追加一行，从不清理；`recover_journal()` 每次启动
解析整个文件。按每天几十条回复算，几周后就是上万行，恢复变慢、磁盘缓慢增长。

**修复：** `compact_journal()`：只保留每个认领键的最后一条记录（`recover_journal` 本来就只看最后一条，
所以决策完全不变），settled 记录超过 7 天丢弃；**状态仍是 `claimed` 的记录永远保留**——那是“可能丢过一条回复”
的唯一证据。仅在文件达到 5000 行时触发，原子重写。

---

## 五、验证

    python3 tests/test_contract.py     # 62 项，全绿
    python3 -m py_compile send_replies.py

新增 4 项：

- 已有活认领时第二个发送进程不发送、不计尝试、条目保留
- 无联系人条目 3 次后可见丢弃（`media-dropped`），队列清空
- compaction 丢弃过期 settled、保留近期与未结案认领，且每个键只留一条
- `retry_parkable()` 只放行 `final`，ack/status/其他消息一律不放行

原有 55 项全部保持通过（含混合失败关单、journal 只报一次、媒体队列合并、单跳重试守卫）。

不变量（未改变）：文本终态已送达即关单；未送达行只重发该行、不重新 compose；重复回复仍是唯一禁止项。

---

## 六、风险与回滚

| 改动 | 风险 | 回滚 |
|---|---|---|
| 重试认领 | 认领过期前该条不会被别处重试（媒体最长 420 秒 + 120 秒松弛）；进程崩溃靠租期自然恢复 | 删除 `claim_media_retry_entries` 调用（`claim=False`） |
| 无联系人计数 | 联系人永久缺失时第 3 次即丢弃并留痕（原本会无限重试） | 恢复只 `kept.append` |
| 只放行最终行 | 失败的 ack 不再补发（本来在答案之后补发也没有意义） | 去掉 `retry_parkable` 的 kind 判断 |
| journal compaction | 若实现有误会丢历史取证；只删“已被后续记录取代”与“7 天前已结算”两类，`claimed` 永不删 | 删除 `compact_journal(now)` 调用，文件原样保留 |

---

## 七、仍未处理（明确留白）

1. **PID 复用**：`recover_journal()` 以 `os.kill(pid, 0)` 判活。若崩溃进程的 PID 被系统复用，
   那条已过期认领会被当成“仍在发送”，既不报也不重发，直到 compaction 也不会删（因为它是 `claimed`）。
   要彻底解决需要给每次运行一个 boot-id/start-time 身份，属于额外机制，未在本轮引入。
2. **`unconfirmed_sends.jsonl` 无轮转**：只在真正丢失时写入，量极小，未加清理。
3. **语音/文件/视频入站**：仍缺，且类型号 3/4/5 未经真机核实。

---

## 八、接续评审（9923661）与第五个缺口

`9923661`（2026-12-06 20:42）在我的 5112699 之上补了两处，**两处都成立**：

1. **队列写回会吞并新入队**：我原来的 `atomic_write(MEDIA_RETRY, kept)` 用的是轮次开始时的快照，
   发送一条媒体最长 420 秒，期间别的进程新入队的行会被整文件覆盖抹掉。改为
   `save_media_retry_merged()`：在 `.state.lock` 下按 `(message_id, kind, media_cmd)` 与磁盘现状合并，
   只删除本轮已结算的行。
2. **非终态失败行被静默删除**：我原来的 `requeue = [r for r in requeue if r["message_id"] not in mixed]`
   把同一条消息的 ack/status 也一并移出，既不入队也不回 `replies.jsonl`，与
   `retry_parkable()` 文档里写的“留在 replies、下一轮因 processed 跳过”不一致。改为
   `split_retry_rows()`，只移出入队的行。

### 第五个缺口：被他人认领的行会被“复活”，导致重复发图

合并写回引入了一个新副作用。`drain_media_retry()` 会把“被另一个活进程认领、本轮跳过”的条目也放进
`kept`；而 `kept` 是合并的输入。于是：

1. A 进程扫描队列，发现 x1 已被 B 认领（B 正在发这张图），把 x1 放进 `kept`；
2. B 发送成功，按自己的结算把 x1 从磁盘删除；
3. A 收尾合并时把 x1 从 `kept` 又写回队列 → x1 复活；
4. 下一次 drain 再发一次同一张图。

这正是本项目唯一禁止的错误（重复回复）。复现已验证：旧实现下队列变成 `['x1','x2']`，修复后 `['x2']`。

**修复：** 认领在外的条目只报告、不回写。`busy_ids` 单独统计用于输出，`kept` 只装本轮真正处理过的行；
磁盘上属于别人的记录原样保留，别人结算后就不会被我们重新造出来。

**回归测试：** `test_busy_retry_entry_is_not_resurrected`——在 send 回调里模拟对方发完并删除，
断言本进程收尾后该行不在队列里。回退修复后该测试失败（已实测），修复后通过。

验证：`python3 tests/test_contract.py` → **62 项全绿**。
