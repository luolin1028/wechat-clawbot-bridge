#!/usr/bin/env python3
"""WeChat ClawBot bridge for Muse (own implementation, stdlib only).

Speaks Tencent's official openclaw-weixin (iLink) protocol directly:
  - login:  fetch a bind QR code, poll its status until confirmed,
            save the bot token to auth.json (chmod 600).
  - serve:  long-poll getUpdates, append inbound user text messages
            to inbox.jsonl for Muse to process.
  - send:   send one text reply via sendMessage.
  - send-image / send-file / send-video: AES-encrypt + CDN-upload
            the file, then send it as a media item (ported from
            upstream gfydfhcf/wechat-ilink-muse-bridge; AES via
            openssl CLI, no new dependency).
  - typing: show/cancel the "typing..." indicator (getconfig
            typing_ticket, cached 9 min; decorative, never fatal).
  - status: show login state and queue counts.

Design notes (see STATE.md):
  - Text messages in v1; inbound images received since 2026-12-03
    (downloaded + AES-decrypted to images/, inbox entry carries
    image_paths). Only the bound user (ilink_user_id)
    is treated as a valid sender; anything else is logged and ignored.
  - The bot token is never printed or logged. Auth lives in auth.json.
  - getUpdates ret -14 means a one-hour account session pause: sleep 3600s.
"""
import argparse
import base64
import faulthandler
import fcntl
import hashlib
import json
import os
import random
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
AUTH_FILE = os.path.join(BASE_DIR, "auth.json")
QR_FILE = os.path.join(BASE_DIR, "qr.json")
CURSOR_FILE = os.path.join(BASE_DIR, "cursor.json")
INBOX_FILE = os.path.join(BASE_DIR, "inbox.jsonl")
PROCESSED_FILE = os.path.join(BASE_DIR, "processed.json")
TYPING_FILE = os.path.join(BASE_DIR, "typing.json")
LOG_FILE = os.path.join(BASE_DIR, "bridge.log")

CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
MEDIA_MAX_BYTES = 100 * 1024 * 1024  # upstream cap: whole file is AES-encrypted + uploaded in one POST
IMAGES_DIR = os.path.join(BASE_DIR, "images")  # inbound images, decrypted
MEDIA_DOWNLOAD_TIMEOUT = 30  # one attempt, no retry: a slow/failed image
# must not stall the poll loop; the user can resend and the message
# itself is still queued even when its image download fails.

DEFAULT_BASE = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "2.4.8"
CLIENT_VERSION = (2 << 16) | (4 << 8) | 8  # 2.4.8 -> 132104
BOT_AGENT = "Muse/1.0"

# Serve writes a heartbeat line this often (default 60 s, from
# bridge_config.json). The old 3600 s was useless: serve was dying every
# 20-40 minutes on 2026-12-02 morning, so an hourly beat almost never fired
# and could not separate an OOM kill from an uncaught exception.
CONFIG_FILE = os.path.join(BASE_DIR, "bridge_config.json")
DEFAULT_HEARTBEAT_SECS = 60


def _cfg_int(key, default):
    """Read a positive int from bridge_config.json, falling back quietly."""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            val = int(json.load(f).get(key, default))
        return val if val > 0 else default
    except (OSError, ValueError, TypeError, AttributeError):
        return default

stop_requested = False

# Log rotation: bridge.log is append-only and grows forever (one heartbeat
# line per serve_heartbeat_secs plus one line per message). Keep a single
# previous generation so a long-running box cannot fill the disk with logs.
LOG_MAX_BYTES = _cfg_int("log_max_bytes", 5 * 1024 * 1024)


def force_utc_logging():
    """Write log timestamps in UTC no matter how serve was started.

    The watchdog parses serve.log as UTC. Relying on the launch command to
    carry TZ=UTC is fragile: a manual start, a different supervisor or the
    systemd unit omits it, serve then writes local time (+8 h), the
    watchdog sees a heartbeat "in the future" and either never reports a
    stale serve or kills a healthy one. Setting it in-process makes the
    invariant hold for every entry point.
    """
    os.environ["TZ"] = "UTC"
    try:
        time.tzset()
    except AttributeError:      # non-POSIX platform: nothing to do
        pass


def log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        # Rotate once past the cap, keeping one previous generation. Best
        # effort and racy across processes (serve + bridge.py subprocs); a
        # lost rename only costs a log line, never data.
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX_BYTES:
            try:
                os.replace(LOG_FILE, LOG_FILE + ".1")
            except OSError:
                pass
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _rss_kb():
    """Resident set size in KiB, or None when /proc is unavailable."""
    try:
        with open("/proc/self/statm") as f:
            pages = int(f.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") // 1024
    except (OSError, ValueError, IndexError):
        return None


def _cgroup_oom_kills():
    """Cumulative OOM-kill count for this cgroup, or None when unreadable.

    A kernel OOM kill is a SIGKILL: it leaves no traceback anywhere. This
    counter (together with dmesg) is what actually tells it apart from an
    exception, which is why the heartbeat records it.
    """
    for path in ("/sys/fs/cgroup/memory.events",
                 "/sys/fs/cgroup/memory/memory.oom_control"):
        try:
            with open(path) as f:
                for line in f:
                    key, _, val = line.partition(" ")
                    if key in ("oom_kill", "oom_kill_total"):
                        return int(val.strip())
        except (OSError, ValueError):
            continue
    return None


def _boot_id():
    """Kernel boot id (changes on every machine replacement), or None.

    The serve deaths leave no traceback: a SIGKILL (OOM) and a whole-VM
    replacement look identical in the log. The boot id is what tells them
    apart -- same boot id means the process was killed on this machine,
    a different one means the machine was swapped under it.
    """
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return None


def log_heartbeat():
    rss = _rss_kb()
    oom = _cgroup_oom_kills()
    free = _free_mb()
    log("heartbeat pid=%d rss_kb=%s cgroup_oom_kill=%s free_mb=%s"
        % (os.getpid(), "n/a" if rss is None else rss,
           "n/a" if oom is None else oom,
           "n/a" if free is None else free))
    # The same beat drives systemd's WatchdogSec: one liveness signal, two
    # consumers, so the log and the supervisor can never disagree.
    _sd_notify("WATCHDOG=1")
    _sd_notify("STATUS=serving pid=%d rss_kb=%s"
               % (os.getpid(), "n/a" if rss is None else rss))


def _beat_if_due(last, secs):
    """Write a heartbeat if one is due; return the (possibly updated) stamp."""
    if time.time() - last >= secs:
        log_heartbeat()
        return time.time()
    return last


MIN_FREE_MB = 50
ACKED_FILE = os.path.join(BASE_DIR, "acked.json")
REPLIES_FILE = os.path.join(BASE_DIR, "replies.jsonl")
SEND_LOG = os.path.join(BASE_DIR, "send.log")
SEND_REPLIES = os.path.join(BASE_DIR, "send_replies.py")
STATE_LOCK = os.path.join(BASE_DIR, ".state.lock")
SERVE_LOCK = os.path.join(BASE_DIR, ".serve.lock")
# Longer than one 70 s long poll plus slack: a SIGTERM-ed serve only
# releases the lock when its current poll returns.
SERVE_LOCK_WAIT_SECS = 95
ACK_TEXT = "已收到指令，正在唤醒 Muse。"
def _cfg_bool(key, default=True):
    """Read a boolean from bridge_config.json, falling back quietly."""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            val = json.load(f).get(key, default)
        return bool(val)
    except (OSError, ValueError, TypeError, AttributeError):
        return default


def _cfg_str(key, default):
    """Read a non-empty string from bridge_config.json, falling back quietly."""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            val = json.load(f).get(key, default)
        return val if isinstance(val, str) and val.strip() else default
    except (OSError, ValueError, TypeError, AttributeError):
        return default
def _free_mb(path=BASE_DIR):
    """Free space on the filesystem holding path, in MiB, or None."""
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize // (1024 * 1024)
    except (OSError, AttributeError):
        return None
def check_disk_space():
    """Probe free space once at startup and say so in the log.
    A full disk is one of the few ways to stop serve from writing
    inbox.jsonl while every other health signal still looks fine, so the
    number belongs in the log before the first message arrives.
    """
    free = _free_mb()
    if free is None:
        log("disk probe unavailable; continuing")
        return None
    if free < MIN_FREE_MB:
        log("WARNING low disk: %d MiB free (< %d MiB); inbox writes may fail"
            % (free, MIN_FREE_MB))
    else:
        log("disk free %d MiB" % free)
    return free
def _with_retry(what, fn, attempts=4, base_delay=0.5):
    """Run fn(), retrying OSError with exponential backoff; never raise.
    serve still exits about every two hours on the live box, but with
    FATAL 0 in bridge.log and no signal record, so a Python OSError is no
    longer the leading theory. These writes stay guarded anyway: an
    unguarded open().write()/save_json() in the poll loop is the one
    failure mode that would show up as a quiet death, and the guard costs
    nothing when the disk is healthy.
    """
    delay = base_delay
    for attempt in range(1, attempts + 1):
        try:
            fn()
            return True
        except OSError as e:
            log("%s failed (attempt %d/%d): %s" % (what, attempt, attempts, e))
            if attempt >= attempts:
                return False
            time.sleep(delay)
            delay *= 2
    return False
def append_inbox_entry(entry):
    """Append one inbox line, flushed to disk, with a bounded retry.

    Uses the shared .state.lock (via _append_locked) so a concurrent inbox
    compaction cannot rewrite the file between our read and write and drop
    the line. _append_locked is defined below; Python resolves it at call
    time.
    """
    line = json.dumps(entry, ensure_ascii=False)
    return _with_retry("inbox append", lambda: _append_locked(INBOX_FILE, line))
def save_cursor(state):
    """Persist the getUpdates cursor without letting a bad disk kill serve."""
    return _with_retry("cursor save", lambda: save_json(CURSOR_FILE, state))
def acquire_serve_lock(wait_secs=None):
    """Take an exclusive lock for the whole serve run; None if still taken.

    Two serve processes share one bot token, so both long-poll the same
    update buffer: messages get pulled twice and cursor.json flip-flops
    (docs/STATE.md already ruled out multi-path long-poll for exactly the
    cursor ordering). Supervision restarts serve by killing a PID and
    launching a new one, which makes an overlap easy.

    The wait matters, and the state log is why: SIGTERM only sets a flag,
    so the old serve holds its lock until the current long poll (up to
    70 s) returns, and docs/STATE.md records that a restart therefore
    "briefly runs two serves". A non-blocking check here would make the
    replacement exit while the old process is still draining, leaving no
    serve at all until the next watchdog tick (up to 120 s). So the new
    process waits up to SERVE_LOCK_WAIT_SECS for the old one to let go.
    """
    wait_secs = SERVE_LOCK_WAIT_SECS if wait_secs is None else wait_secs
    try:
        fd = os.open(SERVE_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as e:
        log("serve lock unavailable (%s); continuing without it" % e)
        return -1
    deadline = time.time() + max(0.0, wait_secs)
    waited = False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.time() >= deadline:
                os.close(fd)
                return None
            if not waited:
                waited = True
                log("another serve holds the lock; waiting up to %ds for it "
                    "to drain" % wait_secs)
            time.sleep(2.0)
    try:
        os.ftruncate(fd, 0)
        os.write(fd, ("%d\n" % os.getpid()).encode("utf-8"))
    except OSError:
        pass
    return fd
SEEN_MAX = 2000    # in-memory dedupe window grows to this ...
SEEN_KEEP = 1000   # ... then is cut back to the newest this many ids


def remember_seen(seen, mid):
    """Record mid as seen; return the (possibly pruned) seen dict.

    `seen` is an insertion-ordered dict used as an ordered set. It used to
    be a set pruned with set(list(seen)[-1000:]): set order is hash order,
    not arrival order, so each prune kept a random half and could forget
    the ids that just arrived, which is the one window a re-delivery
    dedupe exists for. commit_batch likewise saved sorted(seen)[-1000:],
    the lexicographically largest ids rather than the newest.
    """
    seen[mid] = None
    if len(seen) > SEEN_MAX:
        seen = dict.fromkeys(list(seen)[-SEEN_KEEP:])
    return seen


def commit_batch(cursor, new_cursor, seen):
    """Advance the cursor and persist state after a fully written batch.
    Returns the cursor to use for the next poll. Keeping this small is the
    point: the earlier version persisted the startup cursor forever,
    because new_cursor was read but never assigned back.
    """
    advanced = new_cursor or cursor
    save_cursor({"get_updates_buf": advanced,
                 "seen_ids": list(seen)[-SEEN_KEEP:]})   # newest, in order
    return advanced
def _sd_notify(message):
    """Send a systemd notification datagram; no-op when not under systemd.
    Type=notify needs READY=1 once and WATCHDOG=1 every WatchdogSec,
    otherwise systemd restarts a healthy serve. Outside systemd
    NOTIFY_SOCKET is unset and this returns False silently.
    """
    sock = os.environ.get("NOTIFY_SOCKET", "")
    if not sock:
        return False
    try:
        if sock.startswith("@"):
            sock = "\0" + sock[1:]
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            s.connect(sock)
            s.sendall(message.encode("utf-8"))
        finally:
            s.close()
        return True
    except OSError as e:
        log("sd_notify failed: %s" % e)
        return False
def _torn_tail(fd):
    """True when the file does not end in a newline (a torn last write).

    A write that fails half way (ENOSPC is the realistic case: the disk
    fills, write() stores part of the line and raises) leaves a fragment
    with no newline. _with_retry then appends the whole line again, glued
    onto that fragment: one unparseable line, every reader skips it, and
    the message is gone while serve believes the append succeeded and
    advances the cursor. Starting a new line first sacrifices only the
    fragment.
    """
    try:
        size = os.fstat(fd).st_size
        return size > 0 and os.pread(fd, 1, size - 1) != b"\n"
    except OSError:
        return False


def _append_locked(path, line):
    """Append one line under the shared .state.lock, fsynced.
    send_replies.py truncates replies.jsonl while holding this lock; an
    unlocked append can land between its read and its truncate and vanish.
    """
    fd = os.open(STATE_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with open(path, "a+", encoding="utf-8") as f:
            prefix = "\n" if _torn_tail(f.fileno()) else ""
            f.write(prefix + line + "\n")
            f.flush()
            os.fsync(f.fileno())
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
def enqueue_ack(mid, count=1):
    """Queue one "received" ack for a whole batch.
    The ack used to be written by the inbox hook, whose floor is one 5 s
    poll tick (measured ~8 s end to end on the live box); doing it here
    removes that wait. A batch gets a single ack carrying the count, the
    way the hook said "已收到 N 条指令" — sending three texts used to
    produce three identical confirmations. acked.json in send_replies.py
    keeps this from ever duplicating an ack.
    """
    text = ACK_TEXT if count <= 1 else "已收到 %d 条指令，正在唤醒 Muse。" % count
    line = json.dumps({"message_id": str(mid), "kind": "ack",
                       "text": text}, ensure_ascii=False)
    return _with_retry("ack enqueue", lambda: _append_locked(REPLIES_FILE, line),
                       attempts=2)


# --- Slow ack (2026-12-10, user decision 18:44) -------------------------
# A message that is still unprocessed ack_slow_secs (60 s) after it
# arrived gets ONE "正在处理，请稍等一会" (kind=ack, non-terminal, never
# marks processed). Messages answered within 60 s get nothing.
# Unlike ack_immediate this is not a confirmation on every message, so
# ack_immediate stays false. No status lines, no typing.
#
# Timing: the serve loop long-polls getUpdates for up to 35 s, so a check
# once per poll iteration would fire as late as ~95 s after arrival.
# A daemon thread checks every 10 s instead, so the ack lands at 60-70 s,
# and it never blocks the poll loop, never wakes a worker, and never holds
# the state lock across a sleep (enqueue is one flocked append, the send
# is fire-and-forget via trigger_sender, exactly like the immediate ack).
# A failed enqueue/send is only logged, never retried.
ACK_SLOW_DEFAULT_SECS = 60
ACK_SLOW_DEFAULT_TEXT = "正在处理，请稍等一会"
# message_ids already slow-acked in this serve process. acked.json (written
# by send_replies.py after a successful ack send) is the durable dedupe;
# this set only closes the gap between enqueue and that send, so a 10 s
# tick cannot enqueue the same ack twice.
_slow_acked = set()


def _load_id_set(path):
    """IDs from a JSON list file, or None if the file is missing/corrupt.

    Missing is not an error for acked.json (no ack ever sent); a corrupt
    processed.json must fail closed (returning [] would re-ack messages
    that may already have been answered), so callers treat None as
    "do not slow-ack anything this tick".
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    return set(str(x) for x in data)


def _pending_mids(now):
    """Message_ids with a reply line queued or a live send claim.

    Covers the gap between a slow ack being enqueued and acked.json
    recording it (and the same gap for a final reply that is about to
    land): a second slow ack must not be enqueued while the first one,
    or the final answer, is still in flight. A claim counts as live
    while its expires_ts is in the future; a claim without one falls
    back to at + 480 s (the old claim TTL).
    """
    pending = set()
    try:
        with open(REPLIES_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("message_id"):
                    pending.add(str(entry["message_id"]))
    except OSError:
        pass
    pending |= _live_claim_mids(now)
    return pending


def _live_claim_mids(now):
    """Message ids with an unexpired claim in sending.json.

    Shared by the slow-ack scan and inbox compaction, which each used to
    carry their own copy of this loop. A claim is live while its
    expires_ts is in the future; one without expires_ts falls back to
    at + claim_ttl_secs, the same rule send_state.prune_claims applies.
    A malformed claim is skipped rather than raising: the old copies let a
    non-numeric expires_ts escape as TypeError, which silently disabled
    the slow-ack scan (and inbox compaction) for as long as it stayed.
    """
    mids = set()
    try:
        with open(SENDING_FILE, encoding="utf-8") as f:
            sending = json.loads(f.read() or "{}")
    except (OSError, ValueError):
        return mids
    if not isinstance(sending, dict):
        return mids
    ttl = _cfg_int("claim_ttl_secs", 480)
    for key, val in sending.items():
        if not isinstance(key, str) or "|" not in key or not isinstance(val, dict):
            continue
        try:
            exp = int(val.get("expires_ts") or (int(val.get("at") or 0) + ttl))
        except (TypeError, ValueError):
            continue
        if exp > now:
            mids.add(key.split("|", 1)[0])
    return mids


def slow_ack_candidates(now=None):
    """Oldest-first message_ids due a slow ack right now.

    Due = in inbox.jsonl, not in processed.json, not in acked.json, not
    already slow-acked in this process, not already queued or being sent,
    and ts at least ack_slow_secs old. Entries without a usable ts, or
    with a future ts (clock skew), are never due. Pure: reads files,
    changes nothing.
    """
    now = int(now if now is not None else time.time())
    slow_secs = _cfg_int("ack_slow_secs", ACK_SLOW_DEFAULT_SECS)
    processed = _load_id_set(PROCESSED_FILE)
    if processed is None and os.path.exists(PROCESSED_FILE):
        return []
    if processed is None:
        processed = set()
    acked = _load_id_set(ACKED_FILE)
    if acked is None and os.path.exists(ACKED_FILE):
        return []
    if acked is None:
        acked = set()
    earliest = {}
    try:
        with open(INBOX_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue   # would abort the whole slow-ack scan
                mid = entry.get("message_id")
                ts = entry.get("ts")
                if not mid or not isinstance(ts, (int, float)):
                    continue
                mid = str(mid)
                if mid not in earliest or ts < earliest[mid]:
                    earliest[mid] = ts
    except OSError:
        return []
    pending = _pending_mids(now)
    due = [mid for mid, ts in earliest.items()
           if ts <= now and now - ts >= slow_secs
           and mid not in processed and mid not in acked
           and mid not in _slow_acked and mid not in pending]
    due.sort(key=lambda m: earliest[m])
    return due


def enqueue_slow_ack(mid):
    """Queue the slow ack line (kind=ack) for one message."""
    text = _cfg_str("ack_slow_text", ACK_SLOW_DEFAULT_TEXT)
    line = json.dumps({"message_id": str(mid), "kind": "ack",
                       "text": text}, ensure_ascii=False)
    return _with_retry("slow ack enqueue",
                       lambda: _append_locked(REPLIES_FILE, line),
                       attempts=2)


def maybe_send_slow_ack(now=None):
    """Send one slow ack for the oldest due message, if any.

    One ack covers the whole waiting batch (all due mids are marked
    covered, so a second message in the same batch does not get its own
    copy). Returns True only when an ack was enqueued and the sender
    was triggered. Never raises; a failed enqueue unmarks the batch so
    a later tick can retry once.
    """
    try:
        due = slow_ack_candidates(now)
    except Exception as e:
        log("slow-ack scan failed (ignored): %s" % e)
        return False
    if not due:
        return False
    for mid in due:
        _slow_acked.add(mid)
    if enqueue_slow_ack(due[0]):
        log("slow ack queued for %s (%d message(s) waiting)" % (due[0], len(due)))
        trigger_sender()
        return True
    for mid in due:
        _slow_acked.discard(mid)
    return False


def _slow_ack_loop():
    """Daemon watcher: check every 10 s until serve is asked to stop."""
    while not stop_requested:
        for _ in range(10):
            if stop_requested:
                return
            time.sleep(1)
        try:
            maybe_send_slow_ack()
        except Exception as e:
            log("slow-ack check failed (ignored): %s" % e)


def _start_slow_ack_thread():
    """Start the slow-ack watcher thread; never fatal if it cannot start."""
    try:
        thread = threading.Thread(target=_slow_ack_loop, name="slow-ack",
                                  daemon=True)
        thread.start()
        log("slow-ack watcher started (ack_slow_secs=%d)"
            % _cfg_int("ack_slow_secs", ACK_SLOW_DEFAULT_SECS))
        return thread
    except Exception as e:
        log("slow-ack thread failed to start (continuing without it): %s" % e)
        return None
# Popened sender children. serve is long-lived, so a child we never wait()
# for becomes a zombie until serve exits. We cannot use SIGCHLD=SIG_IGN: that
# would make every subprocess.run() (send_line, openssl AES, run_script) fail
# to collect its returncode. Instead keep the Popen objects and poll() them
# from the serve loop.
_sender_children = []


def _reap_children():
    """Drop finished sender children so they do not accumulate as zombies."""
    for p in list(_sender_children):
        if p.poll() is not None:
            _sender_children.remove(p)


def trigger_sender():
    """Fire-and-forget send_replies.py so the ack leaves now, not next tick.

    No throttle: enqueue_ack is called once per poll batch, not once per
    message, so the old 1 s window only served to drop the trigger for a
    second batch arriving within a second. The ack then sat in
    replies.jsonl until some later sender run. Concurrent senders are safe:
    they claim under .state.lock and de-duplicate.
    """
    try:
        with open(SEND_LOG, "a", encoding="utf-8") as out:
            proc = subprocess.Popen([sys.executable, SEND_REPLIES], cwd=BASE_DIR,
                                    stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT,
                                    start_new_session=True)
        _sender_children.append(proc)
        return True
    except OSError as e:
        log("ack sender launch failed: %s" % e)
        return False
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data, mode=0o600):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        # fsync before replace: without it a power cut can leave the new
        # name pointing at a zero-length file, and the cursor/claim state
        # would then be replayed from scratch.
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def random_uin():
    n = random.getrandbits(32)
    return base64.b64encode(str(n).encode("ascii")).decode("ascii")


def base_info():
    return {"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT}


def headers(token=None, qr_poll=False):
    h = {
        "Content-Type": "application/json",
        "iLink-App-Id": "bot",
        "iLink-App-ClientVersion": str(CLIENT_VERSION),
    }
    if not qr_poll:
        h["AuthorizationType"] = "ilink_bot_token"
        h["X-WECHAT-UIN"] = random_uin()
    if token:
        h["Authorization"] = "Bearer " + token
    return h


class HTTPStatusError(RuntimeError):
    """HTTP error response with the status code kept for classification.

    `send` must distinguish "the server rejected this" (4xx: safe to retry)
    from "something upstream failed after it may have forwarded the
    request" (5xx: delivery unknown, retrying can duplicate).
    """

    def __init__(self, status, path, body):
        self.status = status
        super().__init__("HTTP %s on %s: %s" % (status, path, body))


def post(base, path, body, token=None, timeout=30, qr_poll=False):
    url = base.rstrip("/") + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers(token, qr_poll), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise HTTPStatusError(
            e.code, path, e.read()[:300].decode("utf-8", "replace"))


def get(base, path, token=None, timeout=40):
    url = base.rstrip("/") + path
    req = urllib.request.Request(url, headers=headers(token, qr_poll=True), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise HTTPStatusError(
            e.code, path, e.read()[:300].decode("utf-8", "replace"))


def load_auth():
    auth = load_json(AUTH_FILE, None)
    if not auth or not auth.get("bot_token"):
        return None
    return auth


def cmd_login(args):
    auth = load_auth()
    local_tokens = []
    if auth:
        local_tokens = auth.get("local_tokens", [])[-10:]
    body = {"local_token_list": local_tokens}
    log("fetching bind QR code ...")
    resp = post(DEFAULT_BASE, "/ilink/bot/get_bot_qrcode?bot_type=3", body, timeout=90)
    qrcode = resp.get("qrcode")
    content = resp.get("qrcode_img_content")
    if not qrcode or not content:
        log("QR fetch failed, response: %s" % json.dumps(resp, ensure_ascii=False)[:500])
        return 1
    save_json(QR_FILE, {"qrcode": qrcode, "qrcode_img_content": content}, mode=0o600)
    log("QR code saved to qr.json (qrcode_img_content length %d)" % len(content))
    print("QR_CONTENT_TYPE: %s" % ("url" if content.startswith("http") else "inline"))
    print("QR_CONTENT_HEAD: %s" % content[:200])
    print("Scan the QR code with WeChat, then run: bridge.py wait-login")
    return 0


def cmd_wait_login(args):
    qr = load_json(QR_FILE, None)
    if not qr or not qr.get("qrcode"):
        log("no qr.json; run bridge.py login first")
        return 1
    qrcode = qr["qrcode"]
    base = DEFAULT_BASE
    verify_code = args.verify_code or ""
    refreshes = 0
    deadline = time.time() + 280
    while time.time() < deadline and not stop_requested:
        qs = "?qrcode=" + urllib.parse.quote(qrcode)
        if verify_code:
            qs += "&verify_code=" + urllib.parse.quote(verify_code)
        try:
            resp = get(base, "/ilink/bot/get_qrcode_status" + qs, timeout=40)
        except Exception as e:
            log("poll error (%s), retrying as wait" % e)
            time.sleep(2)
            continue
        status = str(resp.get("status", "wait"))
        log("qr status: %s" % status)
        if "need_verifycode" in status:
            print("NEED_VERIFYCODE: phone shows digits; rerun with --verify-code <digits>")
            save_json(QR_FILE, {"qrcode": qrcode, "qrcode_img_content": qr.get("qrcode_img_content", "")}, mode=0o600)
            return 2
        if status == "scaned":
            verify_code = ""
            continue
        if status == "scaned_but_redirect" and resp.get("redirect_host"):
            base = "https://" + resp["redirect_host"]
            log("redirecting polls to %s" % base)
            continue
        if status == "binded_redirect":
            log("already bound; no new credentials")
            return 0
        if status in ("expired", "verify_code_blocked"):
            refreshes += 1
            if refreshes > 3:
                log("too many QR refreshes; start over")
                return 1
            log("refreshing QR code ...")
            body = {"local_token_list": []}
            resp2 = post(DEFAULT_BASE, "/ilink/bot/get_bot_qrcode?bot_type=3", body, timeout=90)
            qrcode = resp2.get("qrcode")
            save_json(QR_FILE, {"qrcode": qrcode, "qrcode_img_content": resp2.get("qrcode_img_content", "")}, mode=0o600)
            print("QR_CONTENT_HEAD: %s" % (resp2.get("qrcode_img_content", "")[:200]))
            verify_code = ""
            continue
        if status == "confirmed":
            auth = {
                "bot_token": resp.get("bot_token"),
                "ilink_bot_id": resp.get("ilink_bot_id"),
                "baseurl": resp.get("baseurl") or base,
                "ilink_user_id": resp.get("ilink_user_id"),
                "local_tokens": [],
            }
            if not auth["bot_token"]:
                log("confirmed but no bot_token in response")
                return 1
            old = load_auth()
            tokens = (old.get("local_tokens", []) if old else []) + [auth["bot_token"]]
            auth["local_tokens"] = tokens[-10:]
            save_json(AUTH_FILE, auth, mode=0o600)
            log("login confirmed; bot id %s, user id %s" % (auth["ilink_bot_id"], auth["ilink_user_id"]))
            print("LOGIN_OK bot_id=%s user_id=%s" % (auth["ilink_bot_id"], auth["ilink_user_id"]))
            return 0
        time.sleep(1)
    log("wait-login timed out; rerun bridge.py wait-login to continue polling")
    return 1


def extract_text(msg):
    parts = []
    for item in msg.get("item_list") or []:
        if item.get("type") == 1 and item.get("text_item"):
            parts.append(item["text_item"].get("text", ""))
    return "".join(parts)


MEDIA_PROBE = os.path.join(BASE_DIR, "media_probe.jsonl")
MEDIA_TYPES = {3: "voice", 4: "file", 5: "video"}


def probe_media_shape(msg, mid):
    """Record the raw shape of a media message we cannot handle yet.

    The type numbers for voice/file/video come from a code comment and were
    never checked against a real message (docs/plan-leftover-issues.md says
    so). Instead of guessing, the first message of each unknown type dumps
    its type numbers and item key names here; the next real voice message
    then settles the mapping with evidence. Key names only: no text, no
    media bytes, no user id.
    """
    try:
        mt = msg.get("message_type")
        seen = set()
        if os.path.exists(MEDIA_PROBE):
            with open(MEDIA_PROBE, encoding="utf-8") as f:
                for line in f:
                    try:
                        seen.add(json.loads(line).get("message_type"))
                    except ValueError:
                        continue
        if mt in seen:
            return False
        items = [{"type": it.get("type"),
                  "keys": sorted(k for k in it.keys() if k != "type")}
                 for it in (msg.get("item_list") or [])]
        rec = {"message_type": mt,
               "guessed_kind": MEDIA_TYPES.get(mt, "unknown"),
               "items": items, "ts": int(time.time())}
        with open(MEDIA_PROBE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        log("media probe: message_type=%s guessed=%s items=%s"
            % (mt, rec["guessed_kind"], items))
        return True
    except OSError:
        return False


def _from_owner(msg, owner):
    """True only for a message from the bound user.

    Fail closed: with an empty owner every sender would pass, and a message
    whose from_user_id is missing used to pass too (the old check required
    a non-empty from_user_id before comparing). Neither is the bound user,
    so neither may be answered.
    """
    return bool(owner) and msg.get("from_user_id") == owner


def cmd_serve(args):
    # Before any log line: serve.log timestamps must be UTC for the watchdog.
    force_utc_logging()
    auth = load_auth()
    if not auth:
        log("not logged in; run bridge.py login first")
        log("exiting; code=1")
        return 1
    base = auth.get("baseurl") or DEFAULT_BASE
    token = auth["bot_token"]
    owner = auth.get("ilink_user_id") or ""
    if not owner:
        # Without ilink_user_id there is no whitelist we can enforce, and
        # answering every sender is worse than refusing to serve.
        log("auth.json has no ilink_user_id; refusing to serve "
            "(only the bound user may be answered)")
        log("exiting; code=1")
        return 1
    state = load_json(CURSOR_FILE, {})
    cursor = state.get("get_updates_buf", "")
    seen = dict.fromkeys(str(x) for x in (state.get("seen_ids") or []))
    lock_fd = acquire_serve_lock()
    if lock_fd is None:
        log("another serve already holds %s; exiting without joining" % SERVE_LOCK)
        log("exiting; code=0")
        return 0
    log("serve starting; pid=%d base=%s boot_id=%s" % (os.getpid(), base, _boot_id() or "n/a"))
    check_disk_space()
    try:
        _arch, _imgs = maintain()
        log("maintain: archived %d inbox line(s), removed %d old image(s)"
            % (_arch, _imgs))
    except Exception as e:
        log("maintain failed (continuing): %s" % e)
    try:
        post(base, "/ilink/bot/msg/notifystart", {"base_info": base_info()}, token=token, timeout=15)
    except Exception as e:
        log("notifyStart failed (continuing): %s" % e)
    _sd_notify("READY=1")
    _sd_notify("STATUS=serving owner=%s" % (owner or "any"))
    log("serving; owner=%s pid=%d" % (owner, os.getpid()))
    hb_secs = _cfg_int("serve_heartbeat_secs", DEFAULT_HEARTBEAT_SECS)
    # Default false, matching bridge_config.json and README/AGENTS ("a
    # confirmation on every message is noise"). This used to default True,
    # so a missing or corrupt config silently turned the ack back on.
    ack_immediate = _cfg_bool("ack_immediate", False)
    _start_slow_ack_thread()
    # Backoff for "client-side write failed, retry this batch". Separate from
    # the poll backoff: a full disk must not turn into a hot loop of
    # getUpdates calls that re-deliver the same batch dozens of times a second.
    write_retry_delay = 2
    # Per-run counters; a non-zero error line is the evidence that was
    # missing when serve exited (README: 死因未定, FATAL 0).
    stats = {"errors": 0}
    last_heartbeat = time.time()
    backoff = 5
    while not stop_requested:
        _reap_children()
        # Also called after each backoff sleep below, so a run of failed
        # polls cannot make the heartbeat look like a crash gap.
        last_heartbeat = _beat_if_due(last_heartbeat, hb_secs)
        try:
            resp = post(base, "/ilink/bot/getupdates",
                        {"get_updates_buf": cursor, "base_info": base_info()},
                        token=token, timeout=70)
        except Exception as e:
            log("getUpdates error: %s; backoff %ss" % (e, backoff))
            time.sleep(backoff)
            last_heartbeat = _beat_if_due(last_heartbeat, hb_secs)
            backoff = min(backoff * 2, 120)
            continue
        ret = resp.get("ret", 0)
        if ret == -14 or resp.get("errcode") == -14:
            log("ret -14: one-hour session pause; sleeping 3600s")
            # Sleep in heartbeat-sized slices so a one-hour pause cannot
            # be read as a silent crash in the serve log.
            pause_end = time.time() + 3600
            while not stop_requested and time.time() < pause_end:
                slice_s = min(hb_secs, pause_end - time.time())
                if slice_s <= 0:
                    break
                time.sleep(slice_s)
                last_heartbeat = _beat_if_due(last_heartbeat, hb_secs)
            continue
        if ret != 0:
            # Exponential backoff (was: fixed 5 s sleep, hammering the
            # server on persistent errors). Grows 5 -> 10 -> ... -> 120 s;
            # reset to 5 only after a successful (ret == 0) poll below.
            log("getUpdates ret=%s errmsg=%s; backoff %ss" % (ret, resp.get("errmsg"), backoff))
            time.sleep(backoff)
            last_heartbeat = _beat_if_due(last_heartbeat, hb_secs)
            backoff = min(backoff * 2, 120)
            continue
        backoff = 5
        new_cursor = resp.get("get_updates_buf") or ""
        # Only advance the server cursor once the batch is safely on disk.
        advance_cursor = True
        fresh = 0
        ack_mid = None
        ack_count = 0
        for msg in resp.get("msgs") or []:
            try:
                last_heartbeat = _beat_if_due(last_heartbeat, hb_secs)
                mid = str(msg.get("message_id", "")) or msg.get("client_id", "")
                if not mid or mid in seen:
                    continue
                seen = remember_seen(seen, mid)
                if not _from_owner(msg, owner):
                    log("ignoring message from non-owner sender")
                    continue
                text = extract_text(msg)
                # Inbound images (item type 2): download + decrypt each
                # one and save it under images/ (added 2026-12-03; before
                # this, any message_type != 1 was silently skipped, so
                # user-sent images never reached the inbox). A failed
                # download is logged only — the message itself is still
                # queued, without the image. Other media (voice/file/
                # video) is still skipped, with a log line.
                image_paths = []
                for _idx, _item in enumerate(msg.get("item_list") or []):
                    if _item.get("type") == 2 and _item.get("image_item"):
                        try:
                            image_paths.append(_receive_image_item(_item, mid, _idx))
                        except Exception as e:
                            log("image download failed for %s: %s" % (mid, e))
                        last_heartbeat = _beat_if_due(last_heartbeat, hb_secs)
                if not text.strip() and not image_paths:
                    if any((_it.get("type") in (3, 4, 5)) for _it in (msg.get("item_list") or [])):
                        log("ignoring non-image media message %s (voice/file/video not received yet)" % mid)
                        probe_media_shape(msg, mid)
                    continue
                entry = {
                    "message_id": mid,
                    "from_user_id": msg.get("from_user_id", ""),
                    "to_user_id": msg.get("to_user_id", ""),
                    "session_id": msg.get("session_id", ""),
                    "context_token": msg.get("context_token", ""),
                    "text": text if text.strip() else ("[图片]" if image_paths else ""),
                    "ts": int(time.time()),
                }
                if image_paths:
                    entry["image_paths"] = image_paths
                if append_inbox_entry(entry):
                    fresh += 1
                    # One ack per batch, not per message.
                    if ack_mid is None:
                        ack_mid = mid
                    ack_count += 1
                else:
                    # Keep the server cursor where it is and forget the id, so
                    # the next poll re-delivers this message instead of losing
                    # it silently: a failed write must never look like success.
                    advance_cursor = False
                    seen.pop(mid, None)
                    log("inbox write failed for %s; will re-deliver" % mid)
            except Exception:
                # One malformed message (or one image that blows up in a
                # way _receive_image_item did not catch) must never take the
                # whole bridge down: record it and keep the batch moving.
                stats["errors"] += 1
                log("message error (%d total): %s"
                    % (stats["errors"],
                       traceback.format_exc().replace("\n", " | ")))
                continue
        if fresh:
            log("queued %d new message(s)" % fresh)
        if not advance_cursor:
            log("not advancing cursor: batch is not fully in inbox.jsonl;"
                " retrying in %ss" % write_retry_delay)
            time.sleep(write_retry_delay)
            write_retry_delay = min(write_retry_delay * 2, 60)
            continue
        write_retry_delay = 2
        cursor = commit_batch(cursor, new_cursor, seen)
        if ack_immediate and ack_count:
            if enqueue_ack(ack_mid, ack_count):
                trigger_sender()
    try:
        post(base, "/ilink/bot/msg/notifystop", {"base_info": base_info()}, token=token, timeout=15)
    except Exception:
        pass
    if lock_fd is not None and lock_fd >= 0:
        try:
            os.close(lock_fd)
        except OSError:
            pass
    log("serve stopped; pid=%d" % os.getpid())
    log("exiting; code=0")
    return 0


# Exit codes for `bridge.py send` (consumed by send_replies.py):
#   0 = server returned ret 0, definitely sent.
#   2 = definitely NOT sent (explicit ret != 0, HTTP 4xx except 408,
#       HTTP 502/503, or the connection never established) - safe to retry.
#   3 = delivery UNKNOWN: the request was sent but the reply was lost
#       (e.g. the server closed the connection while we read the
#       response, or an HTTP 5xx from a gateway). The server may still
#       deliver it, so do NOT blindly retry - that sends a duplicate.
SEND_OK = 0
SEND_NOT_SENT = 2
SEND_UNKNOWN = 3


def _classify_send_error(e):
    """Classify a post() exception as NOT_SENT (retryable) or UNKNOWN."""
    import http.client
    import socket
    err = e
    # urllib wraps transport errors in URLError; unwrap to the cause.
    if isinstance(err, urllib.error.URLError):
        err = err.reason
    if isinstance(err, (http.client.RemoteDisconnected,
                        http.client.BadStatusLine,
                        ConnectionResetError,
                        socket.timeout, TimeoutError)):
        return SEND_UNKNOWN
    if isinstance(err, (ConnectionRefusedError, socket.gaierror)):
        return SEND_NOT_SENT
    if isinstance(err, HTTPStatusError):
        # 408: the server gave up waiting for the request. Usually that
        # means it never got the request, but through the proxy path we
        # cannot tell a never-received 408 from a gateway that already
        # forwarded it. Duplicates are forbidden, so treat it as unknown
        # (never retried) rather than definitely-not-sent.
        if err.status == 408:
            return SEND_UNKNOWN
        # 502/503: a gateway or an overloaded origin refusing load almost
        # always means the send was never processed. Closing it as
        # "unknown" silently drops the reply on the most common transient
        # failure, so retry it. (500/504 stay unknown: the origin may
        # already have run the handler when it failed.)
        if err.status in (502, 503):
            return SEND_NOT_SENT
        # Other 4xx (incl. 429): the server answered and did not accept
        # the message, so resending cannot duplicate it.
        return SEND_NOT_SENT if 400 <= err.status < 500 else SEND_UNKNOWN
    # Anything else: assume it may have been sent; do not duplicate.
    return SEND_UNKNOWN


def _send_msg(to, context, item_list, token, base):
    """Send one message (any item_list) via sendmessage.

    Returns (exit_code, resp): 0 definitely sent, 2 definitely not
    sent (safe to retry), 3 delivery unknown (do NOT retry).
    """
    msg = {
        "from_user_id": "",
        "to_user_id": to,
        "client_id": str(uuid.uuid4()),
        "message_type": 2,
        "message_state": 2,
        "item_list": item_list,
    }
    if context:
        msg["context_token"] = context
    body = {"msg": msg, "base_info": base_info()}
    try:
        resp = post(base, "/ilink/bot/sendmessage", body, token=token, timeout=30)
    except Exception as e:
        return _classify_send_error(e), None
    if resp.get("ret", 0) != 0:
        return SEND_NOT_SENT, resp
    return SEND_OK, resp


def _aes_ecb_encrypt(data, key):
    """AES-128-ECB with PKCS#7 padding, via the openssl CLI.

    stdlib has no AES and neither system python3 nor the bridge venv
    has `cryptography` installed; openssl is present on this machine.
    Verified against the FIPS-197 vector (key 000102..0f, plaintext
    001122..ff -> ciphertext 69c4e0d86a7b0430d8cdb78070b4c55a).
    """
    pad_len = 16 - (len(data) % 16)
    padded = data + bytes([pad_len]) * pad_len
    proc = subprocess.run(
        ["openssl", "enc", "-aes-128-ecb", "-K", key.hex(), "-nopad"],
        input=padded, capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("openssl AES encrypt failed: %s" % proc.stderr[:200].decode("utf-8", "replace"))
    return proc.stdout


def _parse_aes_key(aes_key_b64):
    """Parse a CDNMedia.aes_key into a raw 16-byte AES key.

    Two encodings are seen in the wild (upstream openclaw-weixin
    pic-decrypt.ts parseAesKey; Go SDK ParseAESKey agrees):
      - base64(raw 16 bytes) -> images;
      - base64(32 ASCII hex chars) -> file / voice / video: decode
        the base64, then parse the hex to recover the 16-byte key.
    """
    try:
        decoded = base64.b64decode(aes_key_b64, validate=True)
    except Exception as e:
        raise RuntimeError("aes_key is not valid base64: %s" % e)
    if len(decoded) == 16:
        return decoded
    if len(decoded) == 32:
        try:
            text = decoded.decode("ascii")
        except UnicodeDecodeError:
            text = ""
        if len(text) == 32 and all(c in "0123456789abcdefABCDEF" for c in text):
            return bytes.fromhex(text)
    raise RuntimeError("aes_key decoded to %d bytes, expected 16 raw or 32 hex chars" % len(decoded))


def _aes_ecb_decrypt(data, key):
    """AES-128-ECB decrypt via openssl, then strip PKCS#7 padding.

    openssl -nopad leaves the padding in place, so it is removed
    here and validated (bad padding means a wrong key or a download
    that is not the ciphertext we asked for).
    """
    if len(data) == 0 or len(data) % 16 != 0:
        raise RuntimeError("ciphertext length %d is not a multiple of 16" % len(data))
    proc = subprocess.run(
        ["openssl", "enc", "-d", "-aes-128-ecb", "-K", key.hex(), "-nopad"],
        input=data, capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("openssl AES decrypt failed: %s" % proc.stderr[:200].decode("utf-8", "replace"))
    plain = proc.stdout
    if not plain:
        raise RuntimeError("decrypt produced empty output")
    pad_len = plain[-1]
    if pad_len < 1 or pad_len > 16 or plain[-pad_len:] != bytes([pad_len]) * pad_len:
        raise RuntimeError("bad PKCS#7 padding (last byte %d)" % pad_len)
    return plain[:-pad_len]


def _cdn_download_url(media):
    """Download URL for a CDNMedia reference.

    Prefer a server-provided full_url when present; otherwise build
    {CDN_BASE_URL}/download?encrypted_query_param=... (upstream
    openclaw-weixin cdn-url.ts buildCdnDownloadUrl; Go SDK
    BuildCDNDownloadURL agrees). No filekey on download.
    """
    full_url = (media or {}).get("full_url") or ""
    if full_url:
        return full_url
    param = (media or {}).get("encrypt_query_param") or ""
    if not param:
        raise RuntimeError("media has no encrypt_query_param or full_url")
    return "%s/download?encrypted_query_param=%s" % (
        CDN_BASE_URL, urllib.parse.quote(param, safe=""))


def _download_media(media, label):
    """Download one CDN media reference and AES-decrypt it.

    Returns plaintext bytes. When the reference carries no aes key
    (upstream downloads it plain in that case), returns the raw bytes.
    Raises on any failure; the caller logs and continues.
    """
    url = _cdn_download_url(media)
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=MEDIA_DOWNLOAD_TIMEOUT) as resp:
            if resp.status != 200:
                raise RuntimeError("CDN download HTTP %s" % resp.status)
            ciphertext = resp.read(MEDIA_MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise RuntimeError("CDN download HTTP %s" % e.code)
    if len(ciphertext) > MEDIA_MAX_BYTES:
        raise RuntimeError("downloaded media exceeds %d bytes" % MEDIA_MAX_BYTES)
    aes_key_b64 = (media or {}).get("aes_key") or ""
    if not aes_key_b64:
        log("%s: no aes_key, keeping raw bytes (%d)" % (label, len(ciphertext)))
        return ciphertext
    key = _parse_aes_key(aes_key_b64)
    plain = _aes_ecb_decrypt(ciphertext, key)
    log("%s: downloaded %d bytes, decrypted to %d" % (label, len(ciphertext), len(plain)))
    return plain


def _guess_image_ext(data):
    """Extension from magic bytes (WeChat images are almost always JPEG)."""
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".bin"


def _receive_image_item(item, message_id, index):
    """Download + decrypt one inbound image item; save it, return its path.

    image_item carries media {encrypt_query_param, aes_key} and may
    also carry its own aeskey hex string (upstream media-download.ts:
    image_item.aeskey wins, else media.aes_key). Raises on failure;
    the caller logs and queues the message without the image.
    """
    img = item.get("image_item") or {}
    media = dict(img.get("media") or {})
    aeskey_hex = (img.get("aeskey") or "").strip()
    if aeskey_hex and not media.get("aes_key"):
        try:
            raw = bytes.fromhex(aeskey_hex)
        except ValueError:
            raw = b""
        if len(raw) == 16:
            media["aes_key"] = base64.b64encode(raw).decode("ascii")
    label = "image %s[%d]" % (message_id, index)
    plain = _download_media(media, label)
    ext = _guess_image_ext(plain)
    os.makedirs(IMAGES_DIR, exist_ok=True)
    # message_id comes from the server: a value like "../../x" must not be
    # able to write outside images/. Keep a readable name, drop separators
    # and any leading dots.
    safe_mid = str(message_id).replace("/", "_").replace("\\", "_").lstrip(".")
    if not safe_mid:
        safe_mid = "msg"
    path = os.path.join(IMAGES_DIR, "%s_%d%s" % (safe_mid, index, ext))
    with open(path, "wb") as f:
        f.write(plain)
    os.chmod(path, 0o600)
    return path


def _get_typing_ticket(to, context, token, base, force=False):
    """Fetch (or reuse, TTL 540 s) the typing_ticket for a user.

    Ported from upstream gfydfhcf/wechat-ilink-muse-bridge ilink.py:
    getconfig with {ilink_user_id, context_token} returns a
    typing_ticket; the ticket is cached per user in typing.json.
    Returns the ticket or None.
    """
    cache = load_json(TYPING_FILE, {})
    if not isinstance(cache, dict):
        cache = {}
    now = int(time.time())
    entry = cache.get(to) or {}
    if (not force and entry.get("typing_ticket")
            and entry.get("context_token") == context
            and now - entry.get("at", 0) < 540):
        return entry["typing_ticket"]
    try:
        resp = post(base, "/ilink/bot/getconfig",
                    {"ilink_user_id": to, "context_token": context,
                     "base_info": {"channel_version": CHANNEL_VERSION}},
                    token=token, timeout=20)
    except Exception as e:
        log("getconfig failed: %s" % e)
        return None
    ticket = resp.get("typing_ticket")
    if ticket:
        cache[to] = {"typing_ticket": ticket, "at": now, "context_token": context}
        save_json(TYPING_FILE, cache, mode=0o600)
    return ticket


def cmd_typing(args):
    """Show/cancel the "typing..." indicator. Decorative only: failure
    must never break the reply flow (callers should ignore failure)."""
    auth = load_auth()
    if not auth:
        log("not logged in; run bridge.py login first")
        print("NO_TOKEN")
        return 1
    status = {"start": 1, "stop": 2}.get(args.status)
    if status is None:
        print("TYPING_BAD_STATUS")
        return 2
    base = auth.get("baseurl") or DEFAULT_BASE
    token = auth["bot_token"]
    ticket = _get_typing_ticket(args.to, args.context, token, base)
    if not ticket:
        print("NO_TYPING_TICKET")
        return 1
    for attempt in (0, 1):
        try:
            resp = post(base, "/ilink/bot/sendtyping",
                        {"ilink_user_id": args.to, "typing_ticket": ticket,
                         "status": status,
                         "base_info": {"channel_version": CHANNEL_VERSION}},
                        token=token, timeout=20)
        except Exception as e:
            log("sendtyping error: %s" % e)
            print("TYPING_ERROR:%s" % e)
            return 1
        if resp.get("ret", 0) == 0:
            print("TYPING_OK")
            return 0
        if attempt == 1:
            break
        # Ticket may have expired: force-refresh once and retry.
        ticket = _get_typing_ticket(args.to, args.context, token, base, force=True)
        if not ticket:
            print("NO_TYPING_TICKET")
            return 1
    log("sendtyping failed: %s" % json.dumps(resp, ensure_ascii=False)[:300])
    print("TYPING_FAILED")
    return 1


def _upload_media(to, data, media_type, token, base):
    """AES-encrypt media bytes and upload them to the WeChat CDN.

    Ported from upstream ilink.py _upload_media. Protocol notes
    (verified upstream, see their comments): getuploadurl's aeskey
    is a hex string; the message's CDNMedia.aes_key is base64 of
    that hex string; getuploadurl's media_type is a different enum
    (1=IMG, 2=VID, 3=FILE, 4=VOICE) from the message item type
    (2=IMAGE, 3=VOICE, 4=FILE, 5=VIDEO), so it must be mapped.
    The CDN upload response header x-encrypted-param is the
    download parameter. Returns the dict _media_item needs.
    """
    key = os.urandom(16)
    aeskey_hex = key.hex()
    filekey = "%032x" % random.getrandbits(128)
    ciphertext = _aes_ecb_encrypt(data, key)
    upload_type = {2: 1, 3: 4, 4: 3, 5: 2}[media_type]
    body = {
        "filekey": filekey,
        "media_type": upload_type,
        "to_user_id": to,
        "rawsize": len(data),
        "rawfilemd5": hashlib.md5(data).hexdigest(),
        "filesize": len(ciphertext),
        "aeskey": aeskey_hex,
        "no_need_thumb": True,
        "base_info": {"channel_version": CHANNEL_VERSION},
    }
    # Retry once on transport failure: nothing has been sent as a
    # message yet, so re-uploading the same ciphertext is safe.
    # (The ilink server/CDN drops connections fairly often — the
    # serve long-poll hits the same "Remote end closed connection"
    # several times an hour — so a single retry is worth it here,
    # unlike sendmessage, where a retry can duplicate the message.)
    last_err = None
    for _attempt in (0, 1):
        try:
            r = post(base, "/ilink/bot/getuploadurl", body, token=token, timeout=20)
            upload_param = r.get("upload_param")
            full_url = r.get("upload_full_url")
            if not upload_param and not full_url:
                raise RuntimeError("getuploadurl no upload_param: %s" % str(r)[:200])
            # Prefer a server-provided full upload URL when present.
            url = full_url or (
                "%s/upload?encrypted_query_param=%s&filekey=%s" % (
                    CDN_BASE_URL,
                    urllib.parse.quote(upload_param, safe=""),
                    filekey))
            req = urllib.request.Request(url, data=ciphertext, method="POST",
                                         headers={"Content-Type": "application/octet-stream"})
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    download_param = resp.headers.get("x-encrypted-param")
            except urllib.error.HTTPError as e:
                raise RuntimeError("CDN upload HTTP %s" % e.code)
            if not download_param:
                raise RuntimeError("CDN upload: no x-encrypted-param header")
            break
        except Exception as e:
            last_err = e
            log("media upload attempt %d failed: %s" % (_attempt + 1, e))
            time.sleep(2)
    else:
        raise RuntimeError("media upload failed twice: %s" % last_err)
    return {
        "media": {"encrypt_query_param": download_param,
                  "aes_key": base64.b64encode(aeskey_hex.encode("ascii")).decode("ascii"),
                  "encrypt_type": 1},
        "md5": body["rawfilemd5"],
        "rawsize": len(data),
        "cipher_size": len(ciphertext),
    }


def _media_item(path, up, media_type):
    if media_type == 2:  # IMAGE
        return {"type": 2, "image_item": {"media": up["media"],
                                          "mid_size": up["cipher_size"]}}
    if media_type == 5:  # VIDEO
        return {"type": 5, "video_item": {"media": up["media"],
                                          "video_size": up["cipher_size"]}}
    # FILE
    return {"type": 4, "file_item": {"media": up["media"],
                                     "file_name": os.path.basename(path),
                                     "md5": up["md5"],
                                     "len": str(up["rawsize"])}}


def cmd_send_media(args, media_type):
    """Send an image/file/video (reply mode; --context may be empty,
    in which case the message is sent without a context_token —
    the server does not validate it, same as proactive sends)."""
    auth = load_auth()
    if not auth:
        log("not logged in; run bridge.py login first")
        print("NO_TOKEN")
        return 1
    base = auth.get("baseurl") or DEFAULT_BASE
    token = auth["bot_token"]
    try:
        size = os.path.getsize(args.file)
    except OSError as e:
        print("MEDIA_READ_ERROR:%s" % e)
        return 1
    if size > MEDIA_MAX_BYTES:
        print("MEDIA_TOO_LARGE:%s exceeds %d bytes" % (os.path.basename(args.file), MEDIA_MAX_BYTES))
        return 1
    try:
        with open(args.file, "rb") as f:
            data = f.read()
    except OSError as e:
        print("MEDIA_READ_ERROR:%s" % e)
        return 1
    try:
        up = _upload_media(args.to, data, media_type, token, base)
        item = _media_item(args.file, up, media_type)
        code, resp = _send_msg(args.to, args.context, [item], token, base)
    except Exception as e:
        # Upload failed: nothing was sent, safe to retry later.
        log("send-media failed: %s" % e)
        print("SEND_ERROR:%s" % e)
        return SEND_NOT_SENT
    if code == SEND_OK:
        log("sent media (%s, %d bytes) to %s" % (os.path.basename(args.file), size, args.to))
        print("SEND_OK")
        return SEND_OK
    if code == SEND_UNKNOWN:
        log("send-media unknown delivery, not retrying")
        print("SEND_UNKNOWN")
        return SEND_UNKNOWN

    log("send-media rejected: %s" % json.dumps(resp, ensure_ascii=False)[:500] if resp else "no response")
    print("SEND_FAILED")
    return SEND_NOT_SENT


def cmd_send(args):
    auth = load_auth()
    if not auth:
        log("not logged in; run bridge.py login first")
        return 1
    base = auth.get("baseurl") or DEFAULT_BASE
    token = auth["bot_token"]
    code, resp = _send_msg(
        args.to, args.context,
        [{"type": 1, "text_item": {"text": args.text}}],
        token, base)
    if code == SEND_OK:
        log("sent reply to %s (%d chars)" % (args.to, len(args.text)))
        return SEND_OK
    if code == SEND_UNKNOWN:
        log("sendMessage unknown delivery, not retrying")
        return SEND_UNKNOWN
    if resp is not None:
        log("sendMessage rejected: %s" % json.dumps(resp, ensure_ascii=False)[:500])
    else:
        log("sendMessage not sent (transport failed before server accepted it)")
    return SEND_NOT_SENT


INBOX_OLD = os.path.join(BASE_DIR, "inbox.old.jsonl")
MEDIA_RETRY_FILE = os.path.join(BASE_DIR, "media_retry.jsonl")
TO_REPLY_FILE = os.path.join(BASE_DIR, "to_reply.json")
SENDING_FILE = os.path.join(BASE_DIR, "sending.json")
INBOX_COMPACT_MIN_LINES = _cfg_int("inbox_compact_min_lines", 2000)
INBOX_OLD_MAX_BYTES = 5 * 1024 * 1024
IMAGES_TTL_DAYS = _cfg_int("images_ttl_days", 7)


def _read_lines_raw(path):
    """Read a jsonl file as raw lines, bytes->str, never raising."""
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def _referenced_message_ids():
    """Message ids that still have live work; compaction must keep their rows.

    compact_inbox only archives ids present in processed.json, but a closed
    message can still depend on its inbox row:
      - a parked line in media_retry.jsonl needs the recipient from that row;
      - a task still listed in to_reply.json needs its text and token;
      - an unexpired claim in sending.json is being sent right now.
    Archiving such a row makes the later read find nothing and fail quietly
    (the media then burns its attempts and is dropped).
    """
    ids = set()
    for path in (MEDIA_RETRY_FILE, TO_REPLY_FILE):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.loads(f.read() or "[]")
        except (OSError, ValueError):
            continue
        if isinstance(data, list):
            for e in data:
                if isinstance(e, dict) and e.get("message_id"):
                    ids.add(str(e["message_id"]))
    ids |= _live_claim_mids(int(time.time()))
    return ids


def compact_inbox():
    """Move already-processed inbox lines into inbox.old.jsonl.

    inbox.jsonl only ever grows: serve appends, and every reader (hook jq,
    linger_watch, prepare_reply, send_claim.load_lookup) scans the whole file
    every 2-5 s. Archiving the lines whose message ids are in processed.json
    keeps the hot file small without losing anything a reader still needs
    (unprocessed lines stay). Runs under .state.lock, the same lock
    append_inbox_entry now uses, so a line cannot slip between our read and
    rewrite. Returns the number of lines archived; 0 under the threshold.
    """
    if not os.path.exists(INBOX_FILE):
        return 0
    processed = set(str(x) for x in load_json(PROCESSED_FILE, []))
    protected = _referenced_message_ids()
    fd = os.open(STATE_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        lines = _read_lines_raw(INBOX_FILE)
        if len(lines) < INBOX_COMPACT_MIN_LINES:
            return 0
        kept, moved = [], []
        for line in lines:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                kept.append(line)  # unparseable: never drop
                continue
            if not isinstance(obj, dict):
                kept.append(line)  # not a message row: never drop either
                continue
            mid = str(obj.get("message_id") or "")
            if mid and mid in processed and mid not in protected:
                moved.append(line)
            else:
                kept.append(line)
        if not moved:
            return 0
        try:
            if (os.path.exists(INBOX_OLD)
                    and os.path.getsize(INBOX_OLD) > INBOX_OLD_MAX_BYTES):
                os.replace(INBOX_OLD, INBOX_OLD + ".1")
        except OSError:
            pass
        with open(INBOX_OLD, "a", encoding="utf-8") as f:
            for line in moved:
                f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        tmp = INBOX_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for line in kept:
                f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, INBOX_FILE)
        return len(moved)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _referenced_image_paths():
    """Image files still named by a pending task; never delete those.

    Same class of bug as the inbox compaction one: a message can sit pending
    (worker died, media retry waiting) while its inbound image ages past the
    TTL, and the worker would then read a path that no longer exists.
    """
    paths = set()
    try:
        with open(TO_REPLY_FILE, encoding="utf-8") as f:
            data = json.loads(f.read() or "[]")
    except (OSError, ValueError):
        return paths
    if not isinstance(data, list):
        return paths
    for task in data:
        if not isinstance(task, dict):
            continue
        for path in (task.get("image_paths") or []):
            if path:
                paths.add(os.path.abspath(str(path)))
    return paths


def clean_images():
    """Delete inbound images older than images_ttl_days. Best effort.

    Files still referenced by a pending task are kept regardless of age.
    """
    cutoff = time.time() - IMAGES_TTL_DAYS * 86400
    protected = _referenced_image_paths()
    removed = 0
    try:
        names = os.listdir(IMAGES_DIR)
    except OSError:
        return 0
    for name in names:
        path = os.path.join(IMAGES_DIR, name)
        try:
            if os.path.abspath(path) in protected:
                continue
            if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except OSError:
            continue
    return removed


def maintain():
    """Periodic housekeeping: archive processed inbox lines, prune images.

    Called once at serve startup and available as `bridge.py maintain` for a
    daily cron. Never raises: housekeeping must not stop the bridge.
    """
    archived = 0
    removed = 0
    try:
        archived = compact_inbox()
    except Exception as e:
        log("inbox compaction failed: %s" % e)
    try:
        removed = clean_images()
    except Exception as e:
        log("image cleanup failed: %s" % e)
    return archived, removed


def cmd_maintain(args):
    archived, removed = maintain()
    print(json.dumps({"archived": archived, "images_removed": removed},
                     ensure_ascii=False))
    return 0


def cmd_status(args):
    auth = load_auth()
    n_inbox = 0
    if os.path.exists(INBOX_FILE):
        with open(INBOX_FILE, encoding="utf-8") as f:
            n_inbox = sum(1 for _ in f)
    processed = set(load_json(PROCESSED_FILE, []))
    print("logged_in: %s" % bool(auth))
    if auth:
        print("bot_id: %s" % auth.get("ilink_bot_id"))
        print("user_id: %s" % auth.get("ilink_user_id"))
    print("inbox_messages: %d" % n_inbox)
    print("processed_ids: %d" % len(processed))
    return 0


def on_signal(signum, frame):
    global stop_requested
    log("signal %d received; stopping after the current poll" % signum)
    stop_requested = True


def main():
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    ap = argparse.ArgumentParser(description="WeChat ClawBot bridge for Muse")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login", help="fetch a bind QR code")
    w = sub.add_parser("wait-login", help="poll QR status until confirmed")

    w.add_argument("--verify-code", default="")
    sub.add_parser("serve", help="long-poll inbound messages into inbox.jsonl")
    s = sub.add_parser("send", help="send one text reply")
    s.add_argument("--to", required=True)
    s.add_argument("--context", default="")
    s.add_argument("--text", required=True)
    t = sub.add_parser("typing", help="show/cancel the typing indicator")
    t.add_argument("--to", required=True)
    t.add_argument("--context", required=True)
    t.add_argument("status", choices=["start", "stop"])
    for _name, _help in (("send-image", "send one image reply"),
                         ("send-file", "send one file reply"),
                         ("send-video", "send one video reply")):
        m = sub.add_parser(_name, help=_help)
        m.add_argument("--to", required=True)
        m.add_argument("--context", default="")
        m.add_argument("--file", required=True)
    sub.add_parser("status", help="show login state and queue counts")
    sub.add_parser("maintain", help="archive processed inbox lines, prune old images")
    sub.add_parser("slow-ack", help="send one slow ack if a message waited over ack_slow_secs")
    args = ap.parse_args()
    if args.cmd == "login":
        return cmd_login(args)
    if args.cmd == "wait-login":
        return cmd_wait_login(args)
    if args.cmd == "serve":
        return cmd_serve(args)
    if args.cmd == "send":
        return cmd_send(args)
    if args.cmd == "typing":
        return cmd_typing(args)
    if args.cmd in ("send-image", "send-file", "send-video"):
        return cmd_send_media(args, {"send-image": 2, "send-file": 4, "send-video": 5}[args.cmd])
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "maintain":
        return cmd_maintain(args)
    if args.cmd == "slow-ack":
        # Best effort, exit 0 either way: the serve thread is the real
        # path; this entry point is for manual runs and offline checks.
        print("slow_ack_sent: %s" % maybe_send_slow_ack())
        return 0
    return 2


def entry():
    """Run main(), recording an uncaught exception before exiting.

    The process may be started with `> serve.log` by a supervisor, which
    would destroy the previous crash's stderr. Writing the traceback to
    bridge.log (append-only) keeps the evidence.
    """
    # A fatal signal (SIGSEGV/SIGABRT/SIGBUS/SIGILL) in the interpreter
    # or a C extension kills the process with no Python traceback;
    # faulthandler dumps the traceback to stderr (serve.log) instead.
    # It cannot catch SIGKILL, which is why the supervisor records a
    # forensic snapshot at every serve exit.
    faulthandler.enable()
    try:
        return main()
    except SystemExit as e:
        log("exiting; code=%s" % (e.code,))
        raise
    except BaseException:
        log("FATAL uncaught exception:\n%s" % traceback.format_exc())
        raise


if __name__ == "__main__":
    raise SystemExit(entry())
