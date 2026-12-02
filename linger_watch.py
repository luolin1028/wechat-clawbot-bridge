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
"""
import json
import sys
import time
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent
INBOX = BRIDGE_DIR / "inbox.jsonl"
PROCESSED = BRIDGE_DIR / "processed.json"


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
    while True:
        elapsed = time.time() - start
        fresh = unprocessed_ids()
        if fresh:
            print(json.dumps({"found_new_unprocessed": fresh,
                              "elapsed_s": round(elapsed, 1)}))
            return 0
        if elapsed >= budget:
            print(json.dumps({"found_new_unprocessed": [],
                              "elapsed_s": round(elapsed, 1)}))
            return 0
        time.sleep(min(interval, max(0.0, budget - elapsed)))


if __name__ == "__main__":
    main()
