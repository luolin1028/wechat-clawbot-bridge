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

The plain form covers normal work; the lease form covers one long blocking
command. `--for N` writes the mark N seconds INTO THE FUTURE, so the hook
sees it as fresh for that long and cannot mistake a worker blocked in a
5-minute build for a dead one (that misjudgement caused the rescue storm
documented on 2026-12-04: one message re-woken every stale window for ~97
minutes).

Usage:  python3 touch_processing.py [--for SECS] <message_id> [...]
Prints: {"touched": [...], "unknown": [...], "now": <epoch>, "lease_until": <epoch>}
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


# A lease longer than this is almost certainly a mistake, and a wrong lease
# is exactly how a dead worker stays hidden. 30 minutes caps the damage.
LEASE_CAP_SECS = 1800


def parse_args(argv):
    """Return (ids, lease_secs). Accepts `--for N` / `--for=N` anywhere."""
    args = [a for a in argv[1:] if a.strip()]
    lease, ids, i = 0, [], 0
    while i < len(args):
        a = args[i]
        if a == "--for" and i + 1 < len(args):
            try:
                lease = int(float(args[i + 1]))
            except ValueError:
                lease = 0
            i += 2
            continue
        if a.startswith("--for="):
            try:
                lease = int(float(a.split("=", 1)[1]))
            except ValueError:
                lease = 0
            i += 1
            continue
        ids.append(a)
        i += 1
    return ids, min(max(0, lease), LEASE_CAP_SECS)


def main(argv):
    ids, lease = parse_args(argv)
    now = int(time.time())
    # Plain touch = "alive right now"; lease = "alive until this moment".
    mark = now + lease
    if not ids:
        print(json.dumps({"touched": [], "unknown": [], "now": now,
                          "lease_until": mark}))
        return 0
    touched, unknown = [], []
    try:
        lock_fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        print(json.dumps({"touched": [], "unknown": ids, "now": now,
                          "lease_until": mark}))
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
                processing[mid] = mark
                touched.append(mid)
            else:
                unknown.append(mid)
        if touched:
            tmp = PROCESSING + ".tmp"
            with open(tmp, "w") as f:
                json.dump(processing, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, PROCESSING)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    print(json.dumps({"touched": touched, "unknown": unknown, "now": now,
                      "lease_until": mark}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
