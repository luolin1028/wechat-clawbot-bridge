#!/usr/bin/env python3
"""Refresh the in-progress mark of a message this worker is still working on.

Why this exists: the hook decides "the worker died, wake a rescue worker"
from the age of the entry in processing.json. Before this script, a worker
doing a legitimately long task (research, a 5-minute build) looked exactly
like a dead worker, so a rescue worker got woken every stale window and
could send its own final reply first — marking the message processed and
making send_replies.py drop the original worker's real result as a
duplicate.

So: while a task runs, the worker calls this every ~60 s (see the timeout
in bridge_config.json, worker_touch_secs). A live worker keeps its own mark
fresh and is never rescued; a dead one goes stale and gets rescued.

Usage:  python3 touch_processing.py <message_id> [<message_id> ...]
Prints: {"touched": [...], "unknown": [...], "now": <epoch>}
Exit 0 always (a heartbeat must never fail a task).
"""
import fcntl
import json
import os
import sys
import time

BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
PROCESSING = os.path.join(BRIDGE_DIR, "processing.json")
LOCK = os.path.join(BRIDGE_DIR, ".state.lock")


def main(argv):
    ids = [a for a in argv[1:] if a.strip()]
    now = int(time.time())
    if not ids:
        print(json.dumps({"touched": [], "unknown": [], "now": now}))
        return 0
    touched, unknown = [], []
    try:
        lock_fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        print(json.dumps({"touched": [], "unknown": ids, "now": now}))
        return 0
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            with open(PROCESSING) as f:
                processing = json.load(f)
        except (FileNotFoundError, ValueError):
            processing = {}
        if not isinstance(processing, dict):
            processing = {}
        # Normalize keys to str so "123" and 123 cannot drift.
        processing = {str(k): v for k, v in processing.items()}
        # Only refresh marks that exist. Creating one here would tell the
        # hook a worker owns a message that nobody dispatched.
        for mid in ids:
            mid = str(mid)
            if mid in processing:
                processing[mid] = now
                touched.append(mid)
            else:
                unknown.append(mid)
        if touched:
            tmp = PROCESSING + ".tmp"
            with open(tmp, "w") as f:
                json.dump(processing, f, ensure_ascii=False)
            os.replace(tmp, PROCESSING)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    print(json.dumps({"touched": touched, "unknown": unknown, "now": now}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
