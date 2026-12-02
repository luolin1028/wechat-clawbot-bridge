#!/usr/bin/env python3
"""Record the moment a Muse worker actually starts handling a wake.

The hook already appends a "wake" event to worker_times.jsonl when it
calls wake(). This script is the worker's first action: it appends a
"started" event with the same message ids. The gap between those two
timestamps is the runtime's cost to launch the worker; the gap from
"started" to bridge.log's "sent" / send_replies output is think+send.
Without this split, "wake -> sent" cannot be diagnosed.

Usage:  python3 mark_worker_started.py <message_id> [<message_id> ...]
Prints: {"event":"started","message_ids":[...],"ts": <epoch>}
Exit 0 always (instrumentation must never fail a task).
"""
import json
import os
import sys
import time

BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
TIMES = os.path.join(BRIDGE_DIR, "worker_times.jsonl")


def main(argv):
    ids, seen = [], set()
    for a in argv[1:]:
        mid = str(a).strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        ids.append(mid)
    rec = {"event": "started", "message_ids": ids, "ts": int(time.time())}
    try:
        with open(TIMES, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
    print(json.dumps(rec, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
