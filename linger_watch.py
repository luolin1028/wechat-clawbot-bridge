#!/usr/bin/env python3
"""Deterministic linger watch for the WeChat bridge worker.

Blocks until an unprocessed message is present in inbox.jsonl, or the
idle budget (default 300 s) runs out. Prints one JSON line and exits:

  {"found_new_unprocessed": ["<id>", ...], "elapsed_s": 12.3}

"Unprocessed" means: in inbox.jsonl and not in processed.json. It
deliberately does NOT consult processing.json: the worker calling this
is the live worker for this conversation, and a message it has not
replied to is its job even if another (stale) worker marked it
in-progress.

Messages already sitting in the inbox when this process starts are
reported immediately (elapsed_s ~ 0). The previous version snapshotted
every inbox id as "already known", so a follow-up that arrived while
the worker was still composing the previous reply was invisible for
the whole linger window and only got a cold wake afterwards (the
08:56 follow-up that took 68 s).

The worker runs this ONCE per linger wait (one exec call) instead of
inventing its own shell loop, so every worker watches the same signal
the same way. Poll interval 2 s.

Linger heartbeat (2026-12-06 speed fix): while waiting, this process
writes linger_alive.json ({"pid", "started_ts", "last_touch_ts"}) and
refreshes last_touch_ts every poll, so the inbox hook can tell a live
lingering worker exists and hand new messages to it instead of waking
a second worker. The file is deliberately NOT deleted on exit: between
two waits the worker is briefly between exec calls with no live pid,
so the hook judges liveness by last_touch_ts freshness only (within
linger_heartbeat_secs, bridge_config.json, default 30 s). A stale file
therefore delays a rescue wake by at most 30 s. reply_and_linger.py
deletes the file when the worker ends lingering for good (--done).
"""
import json
import os
import sys
import time
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent
INBOX = BRIDGE_DIR / "inbox.jsonl"
PROCESSED = BRIDGE_DIR / "processed.json"
CONFIG = BRIDGE_DIR / "bridge_config.json"
ALIVE = BRIDGE_DIR / "linger_alive.json"
DEFAULT_HEARTBEAT_SECS = 30


def load_heartbeat_secs():
    try:
        cfg = json.loads(CONFIG.read_text())
        val = int(cfg.get("linger_heartbeat_secs", DEFAULT_HEARTBEAT_SECS))
        return val if val > 0 else DEFAULT_HEARTBEAT_SECS
    except Exception:
        return DEFAULT_HEARTBEAT_SECS


HEARTBEAT_SECS = load_heartbeat_secs()


def write_alive(started_ts):
    """Refresh linger_alive.json (atomic). Best effort, never raises."""
    try:
        # Per-process temp name: reply_and_linger.py's heartbeat thread
        # writes the same file concurrently. A shared ".tmp" path can be
        # replaced mid-write and leave invalid JSON (reads as dead).
        tmp = "%s.%d.tmp" % (ALIVE, os.getpid())
        with open(tmp, "w") as f:
            json.dump({"pid": os.getpid(), "started_ts": started_ts,
                       "last_touch_ts": int(time.time()),
                       "writer": "linger_watch"}, f)
        os.replace(tmp, str(ALIVE))
    except OSError:
        pass


def load_processed():
    try:
        data = json.loads(PROCESSED.read_text())
        if not isinstance(data, list):
            return set()
        return set(str(x) for x in data)
    except Exception:
        return set()


def inbox_ids():
    ids = []
    try:
        for line in INBOX.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            mid = obj.get("message_id")
            if mid:
                ids.append(str(mid))
    except FileNotFoundError:
        pass
    return ids


def unprocessed_ids():
    processed = load_processed()
    found, seen = [], set()
    for mid in inbox_ids():
        if mid in processed or mid in seen:
            continue
        seen.add(mid)
        found.append(mid)
    return found


def main():
    budget = float(sys.argv[1]) if len(sys.argv) > 1 else 300.0
    interval = float(sys.argv[2]) if len(sys.argv) > 2 else 2.0
    start = time.time()
    started_ts = int(start)
    write_alive(started_ts)
    while True:
        elapsed = time.time() - start
        fresh = unprocessed_ids()
        if fresh:
            write_alive(started_ts)
            print(json.dumps({"found_new_unprocessed": fresh,
                              "elapsed_s": round(elapsed, 1)}))
            return 0
        if elapsed >= budget:
            write_alive(started_ts)
            print(json.dumps({"found_new_unprocessed": [],
                              "elapsed_s": round(elapsed, 1)}))
            return 0
        time.sleep(min(interval, max(0.0, budget - elapsed)))
        write_alive(started_ts)


if __name__ == "__main__":
    main()
