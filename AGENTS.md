# AGENTS.md — instructions for the agent deploying this bridge

You are an AI agent (typically Muse) whose user asked you to connect WeChat
to yourself using this repository. Follow these steps. Only one step needs
the human: scanning a QR code.

## 0. What this is

WeChat as a remote work console for Muse: the user sends instructions on
WeChat, Muse executes tasks locally (tools, files, complex work) and reports
back. Stdlib-only Python bridge for Tencent's official openclaw-weixin
(iLink) protocol. Not a chatbot: keep Muse's full capability — no fast chat
models, no multi-model routing.

## 1. Prerequisites

- Python 3.10+ and the `openssl` CLI (AES-128-ECB via openssl; the bridge
  itself is stdlib-only, no pip packages needed to run). Without `openssl`
  on PATH, image/file/video send and receive fail; plain text still works.
- The `qrcode` pip package only if you want to render the QR code to a PNG
  (`make_qr.py`); otherwise show the user the `qrcode_img_content` URL.
- A WeChat account the user can scan a QR code with. The account that
  scans becomes the bound owner: only that user is answered.
- A Muse environment with the hook runtime (for the inbox hook). No
  systemd needed: serve runs as a direct background process (see step 3).

## 2. Log in (human scans once)

```
python3 bridge.py login        # fetches a bind QR code, saves qr.json (0600)
# Render it: python3 make_qr.py  (needs `qrcode`), or show the user the
# qrcode_img_content URL from qr.json. The user scans it with WeChat.
python3 bridge.py wait-login   # polls until confirmed, saves auth.json (0600)
python3 bridge.py status       # shows login state and queue counts
```

`wait-login` polls up to ~280 s; if it reports NEED_VERIFYCODE, the user's
phone shows digits — rerun with `--verify-code <digits>`.

## 3. Start serve (supervised)

```
cd <bridge-dir>
TZ=UTC setsid nohup bash serve_supervisor.sh >> supervisor.log 2>&1 < /dev/null &
```

`serve_supervisor.sh` is a tiny bash loop (flock single-instance): it
starts `bridge.py serve`, waits for it, and restarts it within seconds
when it exits, logging each exit with a forensic snapshot (free memory,
pressure, top processes) to `supervisor.log`. It never starts a second
serve: if one is already running it waits for that one to exit first.
Do NOT start `bridge.py serve` directly while the supervisor runs.
To stop serve deliberately (deploy): kill the supervisor PID with plain
`kill` -- it forwards SIGTERM to serve, which drains (up to one 70 s
poll) and exits; then deploy, then start the supervisor again.
Do not use systemd for serve: on ephemeral VMs the unit file in
`/etc/systemd/system` is wiped on every machine replacement, and serve
stays down until something reinstalls it. The `systemd/` unit is kept
only as an optional alternative for stable servers where `/etc` persists.

The `wechat-clawbot-serve` hook (120 s poll) is the second layer: it
wakes a worker when serve is dead or wedged, or the supervisor is down.
Its worker prompt (in `hooks/wechat-clawbot-serve.json`) restarts the
supervisor, never serve directly. The hook script lives in the repo
under `hooks/`; copy it to `~/hooks/scripts/` when it changes.

Also run `python3 bridge.py maintain` once a day (cron or equivalent): it
archives already-processed inbox lines into `inbox.old.jsonl` and deletes
inbound images older than `images_ttl_days`. serve also runs it at startup.

## 4. Wire the inbox hook

Copy `hooks/wechat-clawbot-inbox.sh` to `~/hooks/scripts/` and
`hooks/wechat-clawbot-inbox.json` to `~/hooks/definitions/`. It polls every
5 s, runs `prepare_reply.py`, and wakes a worker. The worker prompt lives
in the `.json` — read it before changing anything about replies.

Also copy `hooks/wechat-clawbot-serve.sh` to `~/hooks/scripts/` and
`hooks/wechat-clawbot-serve.json` to `~/hooks/definitions/` (the serve
watchdog, second layer under the supervisor; see step 3). When you edit
either hook definition, bump `updated_at_ms` (see step 6).

## 5. Verify

```
python3 tests/test_contract.py   # 94 offline contract tests, must all pass
```

Then ask the user to send a real message on WeChat and confirm the reply
arrives. A first reply should arrive within roughly a minute (cold worker
wake dominates; wake-to-started median 16 s in production).

## 6. Behavior notes (do not change without the user)

- `bridge_config.json` is the single source of truth for timeouts
  (`stale_secs` 120, `worker_touch_secs` 60, `serve_heartbeat_secs` 60,
  `linger_heartbeat_secs` 30; plus send/claim/retry timeouts, `log_max_bytes`,
  `inbox_compact_min_lines`, `images_ttl_days`) and for `ack_immediate` (default false:
  the user decided a confirmation on every message is noise; set true
  and restart serve to enable one batched ack per batch).
- Never send status lines ("Muse 已启动，正在执行。" or similar).
- Typing indicator is disabled (it never showed on the user's side).
- Linger: after replying, the worker waits up to 1800 s idle / 3600 s
  total for follow-ups. The wait is folded into the send step:
  `reply_and_linger.py` sends via `send_replies.py` and then waits
  (240 s per call, loop until the idle/total budget is spent, then
  `reply_and_linger.py --done` to clear the heartbeat). `linger_watch.py`
  writes `linger_alive.json` while waiting; the inbox hook hands new
  messages to a live lingering worker instead of waking a second one.
  Measured effective window is only a few minutes (typically 1-3 min):
  worker executions end early and take their waiting child down with
  them, so the 30 min / 60 min numbers are design targets, not what
  was observed. A single foreground `linger_watch` was verified to run
  a full 600 s, so this is not an exec timeout.
- Tier: `prepare_reply.py` tags every task `light` or `full` by hard
  rules (light only for a plain greeting / acknowledgement / laughter /
  pure emoji with no image, no task verb, no deictic word; everything
  else is full). A light task is answered briefly from the message
  itself without reading MEMORY.md or goal files; if information is
  missing, read the specific thing needed first, then reply. Note: the
  runtime injects site context (MEMORY.md etc.) when it starts a
  worker, so the light tier saves the worker's own file reads and long
  reasoning, not the startup injection — do not overstate the speedup.
- Hook definitions: when you edit `hooks/wechat-clawbot-inbox.json`, bump
  `updated_at_ms` to the current time, or the runtime keeps using its
  cached copy of the prompt and your change never reaches newly woken
  workers (observed 2026-12-06: a prompt edit without the bump was
  ignored for a worker woken minutes later).
- `send_replies.py` is a thin CLI over four modules that must be copied
  with it: `send_state.py` (paths/lock/JSON/journal/identity),
  `send_claim.py` (claim), `send_deliver.py` (send + media retry queue),
  `send_settle.py` (settle). Copying `send_replies.py` alone breaks it.
- Replies go through `reply_and_linger.py` (which calls
  `send_replies.py`) only — never call `bridge.py send` directly (two
  workers racing the same message both delivered it once, 2026-12-02).

## 7. Never commit

`auth.json`, `qr.json`, and all state files (`inbox.jsonl`,
`processed.json`, `processing.json`, `to_reply.json`, `replies.jsonl`,
`sending.json`, `cursor.json`, `typing.json`, `acked.json`, logs,
`images/`). They contain tokens and message content. `.gitignore`
already excludes them — check before pushing.
