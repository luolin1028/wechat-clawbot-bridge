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
  itself is stdlib-only, no pip packages needed to run).
- The `qrcode` pip package only if you want to render the QR code to a PNG
  (`make_qr.py`); otherwise show the user the `qrcode_img_content` URL.
- A WeChat account the user can scan a QR code with. The account that
  scans becomes the bound owner: only that user is answered.
- A Muse environment with the hook runtime (for the inbox hook), and
  systemd as PID 1 (for serve supervision). Run `systemd-analyze verify`
  on the unit before enabling it.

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

## 3. Start serve (systemd)

```
cp systemd/wechat-clawbot-serve.service /etc/systemd/system/
systemctl daemon-reload
systemd-analyze verify /etc/systemd/system/wechat-clawbot-serve.service
systemctl enable --now wechat-clawbot-serve
systemctl status wechat-clawbot-serve   # expect active (running)
```

The unit runs serve as root from the bridge directory, `Type=notify` +
`WatchdogSec=300`, `Restart=always`. If there is no systemd on the box,
fall back to `setsid nohup python3 bridge.py serve >> serve.log 2>&1 &
</dev/null` and keep the `wechat-clawbot-serve` hook watchdog enabled.

## 4. Wire the inbox hook

Copy `hooks/wechat-clawbot-inbox.sh` to `~/hooks/scripts/` and
`hooks/wechat-clawbot-inbox.json` to `~/hooks/definitions/`. It polls every
5 s, runs `prepare_reply.py`, and wakes a worker. The worker prompt lives
in the `.json` — read it before changing anything about replies.

Do NOT enable the old `wechat-clawbot-serve` hook watchdog while systemd
supervises serve: two supervisors can double-start serve.

## 5. Verify

```
python3 tests/test_contract.py   # 28 offline contract tests, must all pass
```

Then ask the user to send a real message on WeChat and confirm the reply
arrives. A first reply should arrive within roughly a minute (cold worker
wake dominates; wake-to-started median 16 s in production).

## 6. Behavior notes (do not change without the user)

- `bridge_config.json` is the single source of truth for timeouts
  (`stale_secs` 240, `worker_touch_secs` 60, `serve_heartbeat_secs` 60)
  and for `ack_immediate` (default true: serve sends one batched
  "received" ack per batch the moment messages land in inbox).
- Never send status lines ("Muse 已启动，正在执行。" or similar).
- Typing indicator is disabled (it never showed on the user's side).
- Linger: after replying, the worker waits up to 1800 s idle / 3600 s
  total for follow-ups via `linger_watch.py`.
- Replies go through `send_replies.py` only — never call
  `bridge.py send` directly (two workers racing the same message both
  delivered it once, 2026-12-02).

## 7. Never commit

`auth.json`, `qr.json`, and all state files (`inbox.jsonl`,
`processed.json`, `processing.json`, `to_reply.json`, `replies.jsonl`,
`sending.json`, `cursor.json`, `typing.json`, `acked.json`, logs,
`images/`). They contain tokens and message content. `.gitignore`
already excludes them — check before pushing.
