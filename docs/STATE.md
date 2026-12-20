# WeChat ClawBot bridge — design notes

Own implementation (stdlib Python only) of Tencent's official
openclaw-weixin (iLink) protocol, from the official protocol doc
(`Tencent/openclaw-weixin`, `docs/protocol.md`).
Base URL: `https://ilinkai.weixin.qq.com`.

Branch status (2026-12-20): all 12 historical branches were merged into `main` and deleted; only `main` remains. PR #1 (merged 2026-12-20, deployed same day) fixed the seen-id dedupe window to keep the newest ids in arrival order, locked the send journal so compaction cannot drop concurrent appends, deduplicated the live-claim reader (malformed rows are skipped), and isolated tests from the live state dir. Offline tests: 109. Branch names mentioned below are historical.

## Files

- `bridge.py` — the bridge. Commands: `login`, `wait-login`, `serve`,
  `send`, `status`, `typing`, `send-image`, `send-file`, `send-video`.
- `typing.json` (chmod 600) — per-user typing_ticket cache
  ({to: {typing_ticket, at, context_token}}, TTL 540 s).
- `test-image.png` — test image used for the first live send-image
  verification (2026-12-01 14:37).
- `auth.json` (chmod 600) — `bot_token`, `ilink_bot_id`, `baseurl`,
  `ilink_user_id`, `local_tokens`. Never in chat or memory.
- `qr.json` (chmod 600) — current bind QR code value and content.
- `cursor.json` (chmod 600) — `get_updates_buf` cursor + seen message ids.
- `inbox.jsonl` — inbound user text messages, one JSON object per line.
- `processed.json` — message ids Muse already replied to.
- `prepare_reply.py` — mechanical prep (no LLM): set-difference of
  inbox/processed/processing, marks unprocessed in-progress, writes
  `to_reply.json`. Run by the hook before wake and by the worker
  when a new message arrives during linger.
- `send_replies.py` — sends worker-composed replies from
  `replies.jsonl` via `bridge.py send`, updates `processed.json` /
  `processing.json`, dedupes and re-checks processed at send time.
  Also holds the cross-run sending claim (`sending.json`): a
  (message_id, kind) claimed by a live run is skipped by any other
  run, so two runs racing the same message cannot both deliver it
  (added 2026-12-02 01:45 after the 01:31 duplicate; claims expire
  after 240 s).
- `linger_watch.py` — deterministic linger wait for the worker:
  blocks until a new unprocessed message appears or the budget
  (default 300 s) runs out, prints one JSON line
  {"found_new_unprocessed": [...], "elapsed_s": ...}. The worker
  prompt names this as the only linger method (2026-12-02 01:46).
- `to_reply.json` — prepared reply task: [{message_id,
  from_user_id, context_token, text}].
- `replies.jsonl` — worker-composed replies, one {"message_id",
  "text"} per line; cleared by send_replies.py after sending.
- `processing.json` — message ids a worker is composing for
  (id -> unix ts); fresh (<120 s) counts as handled by the hook
  (cut from 300 s on 2026-12-01 14:47, see below).
- `.state.lock` — file lock serializing prepare/send state updates.
- `bridge.log` — logs. The token is never logged.

## Flow

1. `bridge.py login` — POST `get_bot_qrcode?bot_type=3` with
   `{"local_token_list": []}`. Saves the QR code; show
   `qrcode_img_content` to the user to scan with WeChat.
   **Verified 2026-12-01 12:41 CST:** fetch works (~1 s on retry;
   first attempt hit a 30 s read timeout, transient — login timeout
   is now 90 s). `qrcode_img_content` is a `liteapp.weixin.qq.com`
   URL; render it with `venv/bin/python make_qr.py` into `qr.png`
   and send the PNG to the user to scan.
2. `bridge.py wait-login` — polls `get_qrcode_status` (35 s long poll)
   until `confirmed`, then saves auth. Handles `need_verifycode`
   (rerun with `--verify-code <digits>`), `expired` /
   `verify_code_blocked` (refresh QR, max 3), `scaned_but_redirect`.
   **Verified 2026-12-01:** poll returns `{"ret": 0, "status":
   "wait"}` after a ~31 s long poll for an unscanned QR.
   Note: the QR fetched on 2026-12-01 12:41 was a test only — it
   will expire unscanned. Fetch a fresh one at the real login.

## Current state (2026-12-01 12:44 CST)

- **Login confirmed 12:43:24.** User scanned the fresh QR.
  Bot id `<bot-id>@im.bot`, user id
  `<user-id>@im.wechat`. auth.json saved.
- **serve running** (pid 7676, started 12:44:26, long-polling
  getUpdates, owner = the user id above).
- **Outbound-first send does NOT work:** `bridge.py send` without a
  context_token returns `{"ret": -2, "errmsg": "prepare failed"}`.
  This channel is reply-only until the user sends a message first;
  replies must carry the inbound message's `context_token`.
- **Hook `wechat-clawbot-inbox` enabled** (poll **10 s** since
  2026-12-01 ~13:00 CST — was 60 s; user asked for faster replies,
  hook minimum is 5 s). Wakes a worker to answer new inbox
  messages and send replies via `bridge.py send`. Live-verified:
  user messages at 12:45 and 12:52 were answered; a 12:56 message
  was answered 12:57:31.
- **Notifications via the bridge confirmed:** user asked 12:56
  for task-done notifications on WeChat (no email); a test send
  with the latest context_token went out 12:56:42 and the user
  confirmed receipt 12:57. **Update 2026-12-01 13:22: the server
  does NOT validate context_token** — a send with a fabricated
  token ("FAKE_TOKEN") returned ret 0 at 13:19:37 and the user
  confirmed receipt on WeChat. Proactive notifications can use a
  fixed placeholder token and no longer depend on context expiry;
  fall back to the latest real context_token if a placeholder
  send ever fails.
- **Media + typing (ported 2026-12-01 14:36-14:40 CST, from upstream
  gfydfhcf/wechat-ilink-muse-bridge ilink.py, README + source read):**
  `bridge.py typing --to <id> --context <ctx> start|stop` (getconfig
  typing_ticket, cached 9 min in typing.json, force-refresh + one
  retry on failure; decorative, callers ignore failure) and
  `bridge.py send-image|send-file|send-video --to <id> --context <ctx>
  --file <path>` (getuploadurl with AES-key hex + media_type mapping
  {image 2->1, file 4->3, video 5->2}, AES-128-ECB encrypt via the
  openssl CLI — stdlib has no AES and neither python has
  `cryptography`; FIPS-197 vector verified — then CDN upload, prefer
  the server's upload_full_url, read x-encrypted-param, send as a
  media item). Same 0/2/3 exit-code contract as text sends (0 sent,
  2 definitely not sent, 3 unknown — do NOT retry). Upload retries
  once on transport failure (nothing sent yet, so safe — unlike
  sendmessage). `send_replies.py` accepts
  {"message_id": ..., "image"|"file"|"video": "/abs/path"} lines in
  replies.jsonl, so the worker can reply with media; text + media
  for the same message_id are both delivered. Hook
  `wechat-clawbot-inbox` lights typing the moment it wakes (before
  worker cold start) and its worker prompt now says to renew typing
  while composing, stop it after sending, and use the media reply
  format. Backup of pre-media bridge.py:
  bridge.py.bak-20261201-before-media. **Live test 2026-12-01:**
  typing start + stop both TYPING_OK; send-image first attempt
  failed at the upload step ("Remote end closed connection", same
  flakiness as the serve long-poll) — nothing sent, retried, and
  the second attempt returned SEND_OK 14:37:51 (test-image.png,
  5124 bytes). User confirmation of the image + typing indicator
  on their phone still pending.
- **Image receiving — researched 2026-12-01 23:17, NOT implemented
  (user: 先不实现, awaiting his go-ahead):** user asked for the
  best plan + a DeepSeek/Gemini check on overall optimization.
  Plan: serve accepts type=2 image items, takes image_item.media
  download params + aes_key, CDN download, AES-128-ECB decrypt,
  save under images/, inbox records image_path, worker views the
  image and replies. Download via a single-thread queue (no text
  blocking, no reordering); failures logged only, never drop the
  message; cleanup via scheduled task; text path untouched.
  Gemini pitfalls: aes_key must be base64-decoded then fromhex
  before use; manually strip PKCS#7 padding after decrypt;
  multi-image inbox writes need a lock. Multi-path long-poll NOT
  recommended (cursor would get out of order). Open item before
  implementing: verify the exact CDN download URL construction
  against upstream source (gfydfhcf/wechat-ilink-muse-bridge).
- **Slow reply 2026-12-01 14:39 (typing made it worse):** user
  message queued 14:39:01, hook woke 14:39:08 but that wake took
  2385 ms (normal ~50 ms) because the hook ran `typing start` in
  the foreground before waking; text reply sent 14:39:52 — 44 s
  after wake vs 13-17 s before. The worker then tried to send the
  avatar image the user asked for twice (14:39:59, 14:40:35);
  both uploads failed twice each ("Remote end closed connection"),
  and sendtyping also failed at 14:40:34/45 — the server was
  dropping connections across the board that hour. Fix applied
  14:42: typing is now fire-and-forget background in both the
  hook script and the worker prompt (returns in 0 ms; if the
  runtime kills the background child, typing just doesn't light),
  and the prompt now says never to retry a failed media send
  yourself — leave it unprocessed for the hook to retry. Also
  14:41:55 user said in WeChat the test image "displays wrong"
  on their side — cause not yet established (the screenshot they
  sent here looks like the image as generated).
- **Linger-worker stall 2026-12-01 14:47 (blackout bug):** user
  message "再来试试回复速度" queued 14:47:44; the lingering
  worker from the 14:39 wake detected it, ran prepare_reply at
  14:47:52 (processing.json marked, to_reply.json written), and
  then never replied — no new worker was ever spawned (no agent
  dir after 14:40, no hook wake entry for that id). The hook
  stayed silent because the processing entry was fresh (<300 s),
  so the message would have sat until 14:52:52. Main agent
  replied directly at 14:49:55 via send_replies.py (33 chars,
  sent OK); send_replies' processed re-check protects against
  a duplicate if the stalled worker later tries. Fix: hook
  "fresh processing" window cut 300 s -> 120 s (a live worker
  answers text within ~60 s, slowest legit round 95 s for media;
  a second worker composing the same message costs only tokens,
  never a double send), and the worker prompt now says: if a new
  message arrives with <2 min left of the 10-min linger budget,
  answer it and end at once, don't start another linger wait.
- **My own bug in the typing fix (2026-12-01 14:50):** the
  background-typing edit dropped the to_id/to_ctx assignments
  from the hook script, so any wake path crashed with
  "to_id: unbound variable" (set -u) before waking — caught by
  hooks.dry_run, which failed. It stuck the 14:50:20 message
  ("这是我收到后的回复"): hook's prepare had marked it
  in-progress, then crashed before waking. Fixed by restoring
  the assignments (with ${var:-} guards), cleared that bogus
  processing entry (no worker was behind it), and ran a live
  hook run: wake in 120 ms (vs 2385 ms with foreground typing),
  fresh worker spawned for the message. Lesson: a hook-script
  edit must be dry-run on a path that actually reaches the
  changed lines — a silent dry run (count 0) never executes them.
- **Watchdog hook `wechat-clawbot-serve` enabled** (120 s poll).
  Watches the serve process (`pgrep -f "bridge.py serve$"`; loosened
  2026-12-01 13:48 from the anchored `^python3 ...` so it still matches
  if serve is ever started with an absolute path).
  Both branches dry-run verified 2026-12-01: alive -> silent
  "serve running"; dead -> wake "wechat bridge serve is dead"
  (tested by stopping serve 12:47, dry-run woke, serve restarted
  12:47:18 as pid 7970, polling again). Re-wake at most every
  10 min for the same outage. Worker prompt restarts serve with
  the safe pattern (cd first, then background launch separately).
  **Serve died once 2026-12-01 ~13:31:48** (abrupt, no traceback, no
  "serve stopped" line — likely OOM/runtime kill, cause unconfirmed);
  restarted manually 13:32:24 as pid 1784. Cursor resumes on restart,
  so messages are delayed, not lost. Serve died 3 more times the
  same day (~15:28, ~19:25, ~21:27), each restarted by the watchdog
  within ~2 min (new PIDs 1969, 1707, 1884). Before the deaths
  bridge.log repeatedly shows `getUpdates error: Remote end closed
  connection without response` with 5s/10s/20s backoff — the
  server-side long-poll drops are the recurring pre-death signature;
  whether they cause the exit (vs. an unrelated kill) is still
  unconfirmed. If it dies again, check the bridge.log tail for the
  last exception/traceback and whether the process was OOM-killed.
- **Audit 2026-12-01 13:48:** prepare_reply.py, send_replies.py,
  bridge.py send, both hook scripts re-read; no further correctness
  bugs found. Residuals: (a) hook 10-min re-wake throttle can delay
  recovery from a dead worker by up to 10 min; (b) linger-vs-hook race
  can cause a duplicate compose (wasted tokens) but never a duplicate
  send (send_replies.py dedupes); (c) a permanently invalid cursor
  would wedge serve (no evidence it has happened).
  **Quota:** wakes/message 1.00 (baseline 12:43-13:03) -> 0.82
  (13:20-13:48, scripts period); per-wake tool calls also down
  (scripts + single blocking linger loop replaced dozens of calls).
  The per-message reply composition is the floor and is unchanged,
  so the saving is real but modest.
- **Backoff fix 2026-12-01 23:40 CST (user: 先备份改一版试试):** backup in ~/workspace/backups/wechat-bridge-20261201-2338/ (bridge.py, prepare/send scripts, hook json+sh). Gemini review (flash-lite) picked one change: `cmd_serve` ret != 0 branch used a fixed 5 s sleep with no growth, hammering the server on persistent errors. Now exponential backoff 5 -> 10 -> ... -> 120 s, reset to 5 only after a successful (ret == 0) poll; send/text path untouched, no speed impact. First implementation attempt kept a stray `backoff = 5` reset after the except block — caught by the local test (sleeps were [5,5] not [5,10,5]); fixed, re-tested: simulated sequence ret -1, ret -1, ret 0, ret -1 gives sleeps [5, 10, 5] (BACKOFF_OK, py_compile clean). Serve restarted on the new code (old pid 1814 stopped 23:40:00, new pid 4035 serving from 23:39:48). Note: SIGTERM only sets a flag — old serve exits when its current long poll (up to 70 s) returns, so a restart briefly runs two serves; cursor/seen dedupe held, no duplicate inbox entry observed. **Audit 2026-12-02 01:44 later showed this change was a no-op in practice: the ret != 0 branch fired 0 times all day; all 69 getUpdates errors were transport exceptions, which already used exponential backoff before the change.**
- **Slow first reply, root-cause investigation 2026-12-02 01:30-01:50 CST (user: 现在来看你这次优化应该是有问题的):** clean numbers (inbox -> sent, simple text rounds, typing already off since 14:54): daytime baseline 13-17 s; evening 00:22 59 s, 00:23 72 s, 00:43 80 s, 01:00 61 s, 01:26 49 s; linger follow-ups still 12-16 s. Hook wake itself 117-214 ms, inbox -> wake 5-10 s (10 s poll). The 23:28 (404 s) and 23:36 (260 s) rounds are NOT evidence of reply slowness — that worker was doing a backup + bridge.py edit + serve restart. **Verdict: the port (media/typing/120 s window/prompt) is NOT the cause.** The extra 30-60 s sits entirely in the cold worker's wake -> sent segment, in code paths identical to linger rounds; it is worker startup / first-turn cost above the bridge (runtime load / evening peak is the leading hypothesis, unproven — needs trivial cold-wake timings at different times of day to confirm). Nothing in bridge.py, send_replies.py or the hook script explains it; do not chase it in bridge code. Gemini second opinion agreed the increment is above the send code (its "trim the prompt" suggestion is weak: linger rounds use the same prompt and stay 12-16 s).
- **Duplicate replies 2026-12-02 01:31 (found during the same investigation):** user messages 01:27:49 and 01:28:45 each got TWO replies ~2 s apart (32 + 44 chars, 22 + 15 chars). Root cause: send_replies.py's claim only deduped within one file snapshot; a stalled worker's run and the main agent's direct run each claimed different lines for the same ids seconds apart and both delivered (check-then-act race across runs). **Fix 2026-12-02 01:45:** cross-run claim in sending.json — a (message_id, kind) claimed by a live run is skipped by any other run; claims expire after 240 s (longer than the 180 s send timeout) so a crashed run never blocks a retry. Verified with a stub bridge: two concurrent runs racing the same id -> exactly 1 send; stale claim (300 s) -> takeover works; fresh foreign claim -> blocked. Backups: send_replies.py.bak-20261202-before-claim, prepare_reply.py.bak-20261202-before-stale. Also aligned prepare_reply.py STALE_SECS 300 -> 120 to match the hook's window. Worker prompt now also says never to call bridge.py send/send-image/send-file/send-video directly (only send_replies.py sends).
- **Linger unreliability (same investigation):** some workers never linger at all (no linger exec logs for the 00:22, 01:26, 01:28 workers; the 00:23:40 message arrived 33 s after a reply and still needed a fresh wake), and each worker invented its own watch loop (6+ variants seen in a day). **Fix:** `linger_watch.py` (deterministic, one exec call, 2 s poll of inbox.jsonl + processed.json; tested: detects a new id in ~3 s, ignores already-processed ids, times out cleanly) is now the only linger method named in the worker prompt (updated 2026-12-02 01:46, dry-run silent count 0). If linger holds, follow-ups stay on the 12-16 s hot path and cold wakes only hit the true first message.
- **Typing ticket cache never hits (design flaw, no impact while disabled):** the cache keys the ticket by context_token, but every inbox message carries a different context_token, so every typing start does a fresh getconfig. If typing is ever re-enabled, key the cache by user id only.
- **Serve dies about every 2 h (7 times on 2026-12-01: ~13:32, 15:28, 17:27, 19:25, 21:27, 23:29, 01:29);** watchdog restarts within ~2 min each time. No traceback — abrupt exit, cause unconfirmed (OOM/runtime kill suspected; getUpdates "Remote end closed connection" storms precede the deaths). Each death is up to ~2 min of no receipt; separate from the reply-speed issue, still to be chased.
- **"好的" 01:32:10 took 186 s, exit 3 (unknown delivery, probably delivered):** reply sent 01:35:16, marked processed. The 01:32:41 typing call in typing.json was the main agent's own foreground typing test (latest context), not a worker.
3. `bridge.py serve` — `notifyStart`, then loops `getUpdates`
   (35 s long poll). Inbound user text messages (message_type 1)
   from the bound user only are appended to `inbox.jsonl`.
   `ret -14` means a one-hour session pause: sleep 3600 s.
4. Muse replies by running `bridge.py send --to <user id>
   --context <context_token> --text <reply>`, then records the
   message id in `processed.json`.

## Reply loop (how Muse answers)

`serve` only collects. A wake mechanism (hook preferred: wake only
when `inbox.jsonl` has unprocessed entries; a cron is the fallback)
runs Muse to answer new inbox entries. Text only in v1. One WeChat
account, single chat only. Reply delay is now roughly 20-40 s (10 s
hook poll + worker startup), but the dominant and most variable part
is receipt: WeChat -> ilinkai server -> inbox can take 12-50 s
(observed 2026-12-01 13:27-13:30: 12 s, 20 s, 50 s for three
consecutive follow-ups), server-side and unmeasurable from here;
serve's long-poll notices a message once the server delivers it. **Script-driven replies (added 2026-12-01 ~13:20 CST):**
mechanical work is done by local scripts, not the worker — the hook
runs `prepare_reply.py` before waking (it writes `to_reply.json` and
marks messages in-progress); the worker only reads `to_reply.json`,
composes replies, appends them to `replies.jsonl`, and runs
`send_replies.py` once, which sends them via `bridge.py send` and
updates `processed.json` / `processing.json` (dedupes, re-checks
processed at send time). The worker never calls `bridge.py send`
directly and never edits the state files. Both scripts were verified
with fake messages 2026-12-01 13:19 (prepare set-difference +
in-progress exclusion, send skip/dedupe). **Bug found 2026-12-01 13:25 CST (live test):** the first `prepare_reply.py` overwrote `to_reply.json` with the current unprocessed set, so a second prepare run (hook + lingering worker racing) wiped a task that had just been created but not yet read — the message stayed in `processing.json` (hook silent) with an empty `to_reply.json` (no worker replied). Fixed 13:27: prepare now MERGES (never deletes a pending task; drops only processed ids) and self-heals a message that is in-progress but missing from `to_reply.json`; `send_replies.py` now also removes sent ids from `to_reply.json`. The stuck message was recovered (reply sent 13:27:22) and the next message was answered through the fixed flow (13:28:26). Lesson: test two consecutive live messages before reporting a flow change. **Duplicate-send bug (2026-12-01 13:41 CST):** `bridge.py send` crashed with an uncaught exception when the server closed the connection while we read the reply (same "Remote end closed connection" the serve long-poll also hit 13:39/13:41) — no log line, exit 1, so `send_replies.py` treated it as failed and retried, sending a duplicate (user: "你重复发送了"). The server had usually already delivered the first attempt. Fixed: `bridge.py send` now returns distinct exit codes — 0 sent, 2 definitely not sent (explicit ret != 0 / HTTP error / connection never established, safe to retry), 3 delivery unknown (reply lost, likely delivered, do NOT retry) — and always logs the outcome; `send_replies.py` marks exit-3 as processed and reports it as "unknown" (worker prompt updated: unknown must NOT be retried). Verified with local simulated servers (response-lost -> 3, conn-refused -> 2, ret -1 -> 2, ret 0 -> 0; send_replies.py marks unknown processed and a second run sends nothing): 6/6 pass. **Linger (added 2026-12-01 ~13:03 CST):** after replying,
the worker stays and re-reads `inbox.jsonl` every 2 s for up to
300 s idle (raised from 120 s on 2026-12-01 14:05 CST — message-gap
data showed 300 s catches 18/23 follow-ups vs 15/23 at 120 s;
max 10 min total), answering follow-ups in the same
run instead of waiting for a fresh wake — rapid back-and-forth
chats are near real-time. **Quota:** the linger watch must be a
single blocking shell loop inside one exec call, not one tool
call per check (added 2026-12-01 ~13:16 CST — repeated model
turns would re-process the growing context each time). It
re-checks `processed.json` right before each send to avoid
duplicate replies. **In-progress marker
(added 2026-12-01 ~13:08 CST):** the worker marks a message in
`processing.json` (id -> unix ts) before composing, and removes it
when the id moves to `processed.json`. The hook treats fresh (<300 s)
processing entries as handled, so it does not wake a second worker
while one is already composing; stale entries (>300 s) mean the
worker died and the hook re-wakes. Both branches dry-run verified
with a fake message (fresh -> silent, stale -> wake). Race found
2026-12-01 13:04: the hook woke a second worker at 13:04:45 for a
message the first worker was still composing. Task-done
notifications are sent directly by the main agent via
`bridge.py send` with the latest context_token — no hook involved.

## Security

- Only the bound user (`ilink_user_id`) is answered; messages from
  anyone else are logged and ignored.
- Only `ilinkai.weixin.qq.com` (or a `redirect_host` returned by the
  server during login) is ever contacted.
- The token lives only in `auth.json`. Keep it out of logs, chat,
  memory files, and command lines shown to the user.

## Update 2026-12-06 (16:52 CST)

### Solved

- **Image receiving (2026-12-03 17:40, live-verified).** `bridge.py
  serve` no longer skips images: it downloads every type-2 image
  item and AES-128-ECB decrypts it (openssl, PKCS#7 stripped and
  validated) to `images/<message_id>_<idx>.<ext>` (magic-byte
  extension, chmod 600); the inbox entry carries `image_paths` and
  `prepare_reply.py` passes them through to `to_reply.json`, so the
  worker opens the image before replying. A real user test image
  arrived and the worker saw its content. One attempt, 30 s timeout,
  no retry: a failed download is logged only and the message is
  still queued without the image.
- **Serve outage 2026-12-06 11:52-13:16.** The machine restarted /
  swapped and `/etc/systemd/system` was wiped (it does not persist
  with the home directory), so the systemd unit was gone and serve
  (pid 34184) stopped on SIGTERM with no supervisor to restart it;
  the old hook watchdog had already been turned off at deploy time.
  About 1 h 20 min down (last real message 11:36). A manual restart
  at 13:02 also died around 13:13 with repeated `getUpdates` 403s
  (transient; a direct urllib probe at 13:13 was already through).
  Fixed 13:15-13:16 by re-installing the unit from the repo main
  branch (daemon-reload, enable, start); serve pid 27340, active,
  heartbeat normal, no `getUpdates` errors. **Second outage
  13:57:** the machine swapped again, serve pid 27340 stopped on
  SIGTERM and the unit was wiped again; the watchdog found it at
  14:01 and restored the unit from the home-directory backup and
  restarted serve (pid 3072, heartbeat normal by 14:02:28) — about
  4 minutes. Lesson: the unit file must also live in the persistent
  home directory (`wechat-clawbot-bridge/systemd/`), which it now
  does.
- **Supervision changed 2026-12-06 14:40: systemd to direct
  process.** The machine swaps about every 2 h and clears `/etc`
  every time, so a systemd unit is a recurring single point of
  failure. Serve now runs as a direct background process (`setsid
  nohup python3 bridge.py serve`, verified to survive after the
  launching exec exits); the systemd unit is disabled and removed
  from `/etc` (kept in the repo as a fallback for a stable server).
  The 1-minute watchdog (formerly a cron, now the light hook
  `wechat-clawbot-serve`, every 120 s) checks the process with
  `pgrep` AND a fresh heartbeat in `serve.log` within 2 minutes, and
  kills by PID and restarts on dead or wedged. Serve pid 25853
  verified 14:41-14:42: serving normal, heartbeat normal, no
  `getUpdates` errors. `README.md` and `AGENTS.md` in the repo were
  already updated for this on 2026-12-06 14:47-14:48 (direct
  process, no systemd; step 3 is now `setsid nohup`).
- **Tiered context + linger fix (2026-12-06 afternoon).**
  `prepare_reply.py` now assigns a tier in the scheduler:
  "light" only for plain greetings / acknowledgements / laughter /
  pure emoji with no image, no task verb and no deictic word;
  everything else is "full". The tier is decided in the scheduler,
  never by the worker judging itself (by the time the worker starts,
  its context is already loaded). `linger_watch.py` writes a
  heartbeat (`linger_alive.json`, refreshed every poll); the inbox
  hook checks the heartbeat before waking and hands new messages to
  a live lingering worker instead of waking a second one. New
  `reply_and_linger.py` folds send + wait into one step (send via
  `send_replies.py`, then wait up to 240 s for a follow-up), so a
  worker cannot reply and exit without entering linger.
  `stale_secs` 240 -> 120 (a live worker touches its in-progress
  mark every 60 s, so 120 s untouched means dead; a 148 s slow
  reply that keeps touching is not mistaken for dead). The hook
  only wakes when `to_reply.json` is non-empty (no empty wake
  burning a generation slot). The hook prompt was trimmed by 307
  words with `updated_at_ms` bumped (a hook-definition change
  without the bump is silently ignored — the runtime keeps using
  the cached old prompt). Verified: linger pickup works, hot path
  17-22 s; a light "in test" reply went out 8 s after start; a
  later injected test took 65 s (linger pickup, 24 s after start).
- **Quota saving (2026-12-06 15:31-15:47).** The two 1-minute
  crons that woke a full agent (approval reminder, serve watchdog)
  were replaced by light hooks and the crons deleted:
  `approval-quiet-watch` (bash every 60 s, wakes a checker only
  when an agent session has been quiet for 60 s) and
  `wechat-clawbot-serve` (bash every 120 s, pgrep + heartbeat
  freshness). No agent is woken unless something actually needs
  one. Remaining agent-waking schedules are hourly / daily only.

### State audit 2026-12-06 17:20 CST (what the repo can and cannot prove)

- The repo has **no `.state/` directory and no runtime artifacts**:
  `bridge.log`, `cursor.json`, `replies.jsonl`, `sending.json`,
  `acked.json`, `worker_times.jsonl`, `serve.log` are all gitignored, so
  the only runtime evidence in-tree is this document plus README numbers.
  Claims that need those files (does the cursor really advance? did an ack
  get lost?) cannot be confirmed from the repo; they are code-path
  conclusions, not observations.
- `.serve.lock` (added with the single-instance lock) was **not** in
  `.gitignore`; fixed, otherwise a PID-bearing lock file could be
  committed by accident.
- Serve deaths are now **mostly explained**: machine swaps about every
  2 h (SIGTERM, `/etc` wiped; outages 11:52-13:16 and 13:57) plus
  server-side `getUpdates` storms (403, "Remote end closed connection",
  caught and retried every 1-2 min with a fresh heartbeat at 16:47). What
  is left unexplained is an occasional exit with no traceback and no
  signal record.
- Single-instance lock must **wait, not exit**: this log already records
  that a SIGTERM-ed serve keeps running until its current long poll
  returns, so "a restart briefly runs two serves". An immediate-exit lock
  would leave nothing running for up to one watchdog tick. The lock now
  waits up to 95 s (one 70 s poll plus slack) for the old pid to drain.

### Send durability follow-up 2026-12-06 18:2x CST

- **Claim lifetime was shorter than the batch it covered.** `sending.json`
  claims expired after a flat 240 s ("longer than any single send timeout"),
  but `reply_and_linger.py` now allows `120 + 180 x n` seconds per batch.
  A batch of two or more could outlive its own claim, and a later run that
  met the same (message, kind) would no longer treat it as claimed. Claims
  now carry `expires_ts` from `claim_ttl_secs(n)` (floor 240, ceiling 1800).
- **Crash loss is now visible, not silent.** Claiming rewrites
  `replies.jsonl` (only claimed/processed lines leave; a line held by
  another live run stays on disk), so a process killed mid-send (machine
  swaps ~every 2 h, kills by PID) left the claimed lines nowhere. Every
  claim is appended to `sending_lines.jsonl` (fsync) before the rewrite,
  each send appends its outcome, and `recover_journal()` copies claims
  whose pid is gone and whose TTL passed into `unconfirmed_sends.jsonl`
  plus a stderr warning. They are not re-sent on purpose: after a crash a
  finished send and an interrupted one are indistinguishable, and a
  duplicate reply is worse than a logged loss. **This is the remaining
  exactly-once gap; closing it needs a server-side idempotency key, which
  iLink does not expose.**

### Mixed-failure policy 2026-12-06 19:0x CST (decided, was ambiguous)

What used to happen: text delivered, image failed. The message stayed
unprocessed and the image line went back into `replies.jsonl` so it stayed
retryable. Two holes: the hook only treats a `processing` mark as fresh for
`stale_secs` (120 s), so a rescue worker recomposed the whole reply and the
text the user already had went out again; and nothing triggered a send for
the re-queued line (only a worker run does), so the image could wait
indefinitely.

Decision: **close the message and park the line in `media_retry.jsonl`.**
- A message with at least one delivered terminal line is marked processed,
  so the conversation is never re-opened for it and the delivered part can
  never be re-sent. Duplicates are the one thing the contract forbids;
  silence is bad but recoverable.
- The unsent line is retried from the queue, which re-sends that exact line,
  never a recomposition. It is drained at the start of every send run, plus
  one detached retry 90 s later (`SEND_RETRY_SCHEDULED=1` in the child, so it
  never schedules another — one hop, no loop).
- After `MEDIA_RETRY_MAX_ATTEMPTS` (3) the line is appended to
  `unconfirmed_sends.jsonl` with `state=media-dropped` and named on stderr:
  a visible loss instead of an endless retry.
- Pure failure (nothing delivered) keeps the old behaviour: unprocessed,
  line back in `replies.jsonl`, next wake composes the reply again.

Why not the other way round (keep it open, rely on the re-queue): that is
what the 120 s window defeats — a rescue worker recomposes, which is a
duplicate the user sees, and the re-queued line still has no trigger.

### Unsolved

- **`getUpdates` "Remote end closed connection without response"
  storms.** Frequent on 2026-12-06 16:47: serve pid 2728 alive
  with a fresh heartbeat, but the error repeats every 1-2 min with
  a 5 s backoff. The same error precedes serve deaths, but it is
  caught and retried and cannot by itself kill serve; the cause is
  unconfirmed, server-side.
- **Serve dies about every 2 h.** The machine swaps about every
  2 h and clears `/etc`; the watchdog window is now about 1 min,
  but a gap remains between a swap and the next watchdog tick.
  A fully automatic reinstall on boot has not been found for this
  host.
- **Memory is the hard constraint.** Total 7.7 GB; the Balloon
  driver holds 6.29 GB (host-controlled, no guest-side interface),
  processes use only about 500 MB, usable is about 1.64 GB with
  about 170 MB free. Cold start was 61-195 s while memory was
  full; the linger effective window is only minutes, not 30 min
  (documented as such in README/AGENTS.md). Mitigations are
  limited to shortening blind waits and avoiding duplicate wakes.
- **Typing ticket cache never hits.** The cache is keyed by
  `context_token`, which differs per message, so it can never hit.
  Fix by keying by user id if typing is ever re-enabled. Typing
  stays disabled per user request (it never showed on the user's
  side).
- **Serve silent deaths, root cause 2026-12-07 (8 deaths that day).**
  Audited serve.log + the watchdog hook log per pid. 6 of 8 were whole-
  machine replacements (boot_id changed at the next start; hook wake
  reported boot_changed=true). 2 were same-machine silent SIGKILLs with
  no traceback, no signal line, no watchdog kill order and no OOM record
  visible from inside the cell: pid 2151 (~04:59-05:01, lived ~2-4 min)
  and pid 1888 (~09:39-09:41, lived ~2 min). Code audit: there is no
  silent exit path in bridge.py -- every Python-level exit logs (FATAL /
  exiting / signal / serve stopped), log() flushes both stdout and
  bridge.log, and the getUpdates "Remote end closed connection" error is
  a catchable RemoteDisconnected (proven with a stub server that closes
  without responding). No cron, no systemd unit, no kill/pkill in any
  bridge or hook script, no wedged wake named either pid, kernel OOM
  journal empty, systemd-oomd inactive, serve RSS only ~26 MB vs the
  456 MB hatch daemon. Both same-machine deaths fell within ~10 min of
  a machine boot while the host's os-intent apt replay was running --
  timing only, unproven. The killer itself is still unidentified
  (host/platform-side SIGKILL is the remaining explanation by exclusion).
  Fix (2026-12-07): local supervisor `serve_supervisor.sh` (bash loop,
  flock single-instance, never double-starts serve, <30 s lived child
  backs off 30 s, records free memory / pressure / top processes at
  every exit to supervisor.log) + `faulthandler.enable()` in bridge.py
  entry() so a future SIGSEGV/SIGABRT leaves a traceback in serve.log.
  The 120 s watchdog hook stays as the second layer (wedged serve, dead
  supervisor, machine replacement); its worker prompt now restarts the
  supervisor, never serve directly. Deliberate stop: kill the supervisor
  PID (it forwards SIGTERM to serve). Also synced the merged serve-clock
  hook script (fail-closed on future timestamps) to ~/hooks/scripts/;
  the four-branch deploy had not copied it. Deployed 2026-12-07 ~10:08
  UTC: supervisor pid 19857, serve restarted as pid 20111, heartbeat
  normal. Backup in backups/pre-serve-supervisor-20261207-1007/.
  Residual risks: machine replacements still take 2-38 min to recover
  (new machine boot + hook + worker cold start; hook log showed a 38 min
  gap 04:18-04:57 on 2026-12-07); a same-machine death within 30 s of
  starting waits out the 30 s backoff; supervisor.log itself is not
  rotated.
