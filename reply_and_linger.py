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

The linger heartbeat (linger_alive.json) is kept fresh for the WHOLE
call by a background thread, not just at the three step boundaries.
Before this, a slow send left linger_alive.json untouched past the 30 s
freshness window (a media round was measured at 95 s on 2026-12-01,
STATE.md), so the inbox hook concluded the live worker had died and
woke a rescue worker for a message this worker was already handling.

The send timeout scales with the batch: send_replies.py is allowed up
to 420 s per media reply, so a fixed 300 s parent timeout could kill a
two-message or media batch in flight. A killed send is the worst case
in this file: the replies were already claimed and truncated out of
replies.jsonl, so they are gone.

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
import threading
import time

BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
SEND_REPLIES = os.path.join(BRIDGE_DIR, "send_replies.py")
LINGER_WATCH = os.path.join(BRIDGE_DIR, "linger_watch.py")
CONFIG = os.path.join(BRIDGE_DIR, "bridge_config.json")
REPLIES = os.path.join(BRIDGE_DIR, "replies.jsonl")
ALIVE = os.path.join(BRIDGE_DIR, "linger_alive.json")
DEFAULT_BUDGET = 240
MAX_BUDGET = 300
DEFAULT_HEARTBEAT_SECS = 30

# Must not be tighter than send_replies.py's own per-line timeout:
# 180 s for text, 420 s for media (encrypt 60 s + two upload attempts
# ~280 s + sendmessage 30 s = 372 s worst case).
SEND_TIMEOUT_BASE = 120
SEND_TIMEOUT_PER_REPLY = 420
SEND_TIMEOUT_CAP = 1800


def load_heartbeat_secs():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            val = int(json.load(f).get("linger_heartbeat_secs",
                                       DEFAULT_HEARTBEAT_SECS))
        return val if val > 0 else DEFAULT_HEARTBEAT_SECS
    except (OSError, ValueError, TypeError):
        return DEFAULT_HEARTBEAT_SECS


def write_alive(started_ts):
    """Refresh linger_alive.json (atomic). Best effort, never raises."""
    try:
        # Per-process temp name: the heartbeat thread here and the
        # linger_watch subprocess both refresh this file. A shared
        # ".tmp" path lets one replace a file the other is still
        # writing (different JSON lengths), leaving invalid JSON that
        # the hook reads as a dead lingerer.
        tmp = "%s.%d.tmp" % (ALIVE, os.getpid())
        with open(tmp, "w") as f:
            json.dump({"pid": os.getpid(), "started_ts": started_ts,
                       "last_touch_ts": int(time.time()),
                       "writer": "reply_and_linger"}, f)
        os.replace(tmp, ALIVE)
    except OSError:
        pass


class Heartbeat:
    """Keep linger_alive.json fresh while this process is running.

    The hook hands new messages to a "live" lingerer instead of waking a
    second worker, and it judges liveness only by last_touch_ts. Doing
    that from a thread removes the dependency on where the worker's next
    exec call happens to land.
    """

    def __init__(self, started_ts):
        self.started_ts = started_ts
        self.interval = max(2.0, load_heartbeat_secs() / 2.0)
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self):
        while not self._stop.wait(self.interval):
            write_alive(self.started_ts)

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        write_alive(self.started_ts)


def count_reply_lines():
    try:
        with open(REPLIES, encoding="utf-8") as f:
            return sum(1 for line in f if line.strip())
    except OSError:
        return 0


def send_timeout_secs(lines):
    """Parent timeout for one send_replies.py run.

    send_replies.py sends sequentially, 180 s per reply at worst, so the
    parent must not be tighter than that; a killed sender loses the
    replies it already claimed.
    """
    n = max(1, int(lines))
    return min(SEND_TIMEOUT_CAP, SEND_TIMEOUT_BASE + SEND_TIMEOUT_PER_REPLY * n)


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
    beat = Heartbeat(started_ts).start()
    try:
        send = run_script(SEND_REPLIES, [],
                          timeout=send_timeout_secs(count_reply_lines()))
        wait = run_script(LINGER_WATCH, [budget], timeout=budget + 120)
    finally:
        beat.stop()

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
