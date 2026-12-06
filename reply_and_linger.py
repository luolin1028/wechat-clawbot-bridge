#!/usr/bin/env python3
"""Send replies, then wait (linger) for follow-ups, in one step.

The worker calls this once per reply round instead of calling
send_replies.py and then having to remember to run linger_watch.py:
folding the wait into the send step means a worker cannot finish a
reply round without entering linger. (Before this, workers routinely
replied and exited straight away, so every follow-up paid a full
cold start; worker_times.jsonl 2026-12-06 14:50-14:53 shows three
wake+started pairs and zero no-wake started events.)

1. Run send_replies.py (subprocess) and parse its JSON summary.
2. Run linger_watch.py <budget> (subprocess) and parse its JSON.
   Budget defaults to 240 s and is clamped to 300 s: short enough to
   stay under the runtime's per-exec kill window (a linger_watch 1800
   was killed after ~9 min on 2026-12-06), so the worker loops,
   calling this script again, until its idle/total budget is spent.
3. Print one JSON line:
   {"sent": [...], "unknown": [...], "failed": [...],
    "new_message_ids": [...], "waited_s": ...}

The linger heartbeat (linger_alive.json) is written fresh at the start
of every call and again after the wait, so the inbox hook sees the
worker as lingering across the whole send+wait cycle and across the
brief gap while the worker decides to call again. linger_watch.py
refreshes it during the wait.

Usage:
  python3 reply_and_linger.py [seconds]   send, then wait up to
                                          `seconds` (default 240)
  python3 reply_and_linger.py --done      delete linger_alive.json:
                                          the worker is ending
                                          linger for good
"""
import json
import os
import subprocess
import sys
import time

BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
SEND_REPLIES = os.path.join(BRIDGE_DIR, "send_replies.py")
LINGER_WATCH = os.path.join(BRIDGE_DIR, "linger_watch.py")
ALIVE = os.path.join(BRIDGE_DIR, "linger_alive.json")
DEFAULT_BUDGET = 240
MAX_BUDGET = 300


def write_alive(started_ts):
    """Refresh linger_alive.json (atomic). Best effort, never raises."""
    try:
        tmp = ALIVE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"pid": os.getpid(), "started_ts": started_ts,
                       "last_touch_ts": int(time.time()),
                       "writer": "reply_and_linger"}, f)
        os.replace(tmp, ALIVE)
    except OSError:
        pass


def run_script(path, args, timeout):
    """Run a bridge script, return its parsed stdout JSON (or {})."""
    try:
        proc = subprocess.run(
            ["python3", path] + [str(a) for a in args],
            cwd=BRIDGE_DIR, capture_output=True, text=True, timeout=timeout)
        out = (proc.stdout or "").strip().splitlines()
        for line in reversed(out):
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    return data
            except ValueError:
                continue
        return {}
    except (subprocess.SubprocessError, OSError):
        return {}


def main(argv):
    if len(argv) > 1 and argv[1] == "--done":
        try:
            os.remove(ALIVE)
        except OSError:
            pass
        print(json.dumps({"done": True}, ensure_ascii=False))
        return 0
    budget = DEFAULT_BUDGET
    if len(argv) > 1:
        try:
            budget = int(argv[1])
        except ValueError:
            budget = DEFAULT_BUDGET
    budget = max(5, min(MAX_BUDGET, budget))

    started_ts = int(time.time())
    write_alive(started_ts)

    send = run_script(SEND_REPLIES, [], timeout=300)
    write_alive(started_ts)

    wait = run_script(LINGER_WATCH, [budget], timeout=budget + 120)
    write_alive(started_ts)

    result = {
        "sent": send.get("sent", []),
        "unknown": send.get("unknown", []),
        "failed": send.get("failed", []),
        "skipped": send.get("skipped", []),
        "ack_sent": send.get("ack_sent", []),
        "ack_failed": send.get("ack_failed", []),
        "new_message_ids": wait.get("found_new_unprocessed", []),
        "waited_s": wait.get("elapsed_s", 0),
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
