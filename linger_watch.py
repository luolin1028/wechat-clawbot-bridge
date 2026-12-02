#!/usr/bin/env python3
"""Deterministic linger watch for the WeChat bridge worker.

Blocks until a new unprocessed message appears in inbox.jsonl, or the
idle budget (default 300 s) runs out. Prints one JSON line and exits:

  {"found_new_unprocessed": ["<id>", ...], "elapsed_s": 12.3}

"New" means: in inbox.jsonl and not in processed.json. It deliberately
does NOT consult processing.json: the worker calling this is the live
worker for this conversation, and a message it has not replied to is
its job even if another (stale) worker marked it in-progress.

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
        return set(data) if isinstance(data, list) else set()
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
                ids.append(mid)
    except FileNotFoundError:
        pass
    return ids


def main():
    budget = float(sys.argv[1]) if len(sys.argv) > 1 else 300.0
    interval = float(sys.argv[2]) if len(sys.argv) > 2 else 2.0
    start = time.time()
    known = set(inbox_ids()) | load_processed()
    while True:
        elapsed = time.time() - start
        if elapsed >= budget:
            print(json.dumps({"found_new_unprocessed": [],
                              "elapsed_s": round(elapsed, 1)}))
            return 0
        fresh = [mid for mid in inbox_ids()
                 if mid not in known and mid not in load_processed()]
        if fresh:
            print(json.dumps({"found_new_unprocessed": fresh,
                              "elapsed_s": round(elapsed, 1)}))
            return 0
        time.sleep(min(interval, budget - elapsed))


if __name__ == "__main__":
    main()
