#!/usr/bin/env python3
"""Prepare the reply task for the WeChat worker (mechanical, no LLM).

Reads inbox.jsonl, processed.json, processing.json, and the existing
to_reply.json. Computes unprocessed messages (in inbox, not processed,
not freshly in-progress) and MERGES them into to_reply.json — it never
deletes a pending task (an earlier version overwrote to_reply.json,
which wiped a task when a second prepare ran before the worker read it).
Newly added messages are marked in-progress in processing.json
(atomic, under a file lock). Entries whose message is now in
processed.json are dropped from to_reply.json. A surviving task whose
in-progress mark is stale (or missing) gets its timestamp refreshed so
the hook wakes at most one rescue worker per 120 s window instead of one
per tick. Self-heal: a message that is freshly in-progress but missing
from to_reply.json gets its task re-created.

Prints {"count": N, "message_ids": [...], "added": [...]} where N is
the number of messages in to_reply.json after merging and "added" lists
the ids newly inserted into to_reply.json by this run (self-healed
tasks are not counted: they were queued before, so they may already
have been acknowledged). Exit 0 unless files are broken.
"""
import fcntl
import json
import os
import sys
import time

BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
INBOX = os.path.join(BRIDGE_DIR, "inbox.jsonl")
PROCESSED = os.path.join(BRIDGE_DIR, "processed.json")
PROCESSING = os.path.join(BRIDGE_DIR, "processing.json")
TO_REPLY = os.path.join(BRIDGE_DIR, "to_reply.json")
LOCK = os.path.join(BRIDGE_DIR, ".state.lock")
CONFIG = os.path.join(BRIDGE_DIR, "bridge_config.json")
# "Fresh in-progress" window, in seconds, read from bridge_config.json so
# this script, the hook and touch_processing.py can never disagree (the
# old hardcoded hook 600 s vs prepare 120 s mismatch is what let a
# stranded message wait 10 minutes). A live worker refreshes its own mark
# every worker_touch_secs, so the window only has to be comfortably
# longer than that plus the longest single blocking tool call.
DEFAULT_STALE_SECS = 240


def load_stale_secs():
    try:
        with open(CONFIG) as f:
            cfg = json.load(f)
        val = int(cfg.get("stale_secs", DEFAULT_STALE_SECS))
        return val if val > 0 else DEFAULT_STALE_SECS
    except (OSError, ValueError, TypeError):
        return DEFAULT_STALE_SECS


STALE_SECS = load_stale_secs()


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def main():
    lock_fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        processed = load_json(PROCESSED, [])
        if not isinstance(processed, list):
            processed = []
        processed_set = set(str(x) for x in processed)
        processing = load_json(PROCESSING, {})
        if not isinstance(processing, dict):
            processing = {}
        processing = {str(k): v for k, v in processing.items()}
        now = int(time.time())
        fresh = {k for k, v in processing.items()
                 if isinstance(v, int) and v > now - STALE_SECS}

        inbox = []
        try:
            with open(INBOX) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        inbox.append(json.loads(line))
                    except ValueError:
                        continue
        except FileNotFoundError:
            pass
        by_id = {}
        for entry in inbox:
            mid = str(entry.get("message_id") or "")
            if mid and mid not in by_id:
                by_id[mid] = entry

        # Existing pending tasks (preserve them; never wipe).
        existing = load_json(TO_REPLY, [])
        if not isinstance(existing, list):
            existing = []
        merged = []
        merged_ids = set()
        for e in existing:
            if not isinstance(e, dict):
                continue
            mid = str(e.get("message_id") or "")
            if not mid or mid in merged_ids:
                continue
            if mid in processed_set:
                continue  # already answered; drop from the task list
            merged_ids.add(mid)
            merged.append(e)
            # A pending task that is not fresh in processing.json means the
            # worker that owned it died. Keep the task (never wipe) and
            # refresh its in-progress timestamp so the hook does not wake a
            # rescue worker on every tick after this one; the stale_secs
            # window then applies to the new worker.
            if mid not in fresh:
                processing[mid] = now

        # Add newly discovered unprocessed messages.
        added = []
        for mid, entry in by_id.items():
            mid = str(mid)
            if mid in processed_set or mid in fresh or mid in merged_ids:
                continue
            merged.append({
                "message_id": mid,
                "from_user_id": entry.get("from_user_id", ""),
                "context_token": entry.get("context_token", ""),
                "text": entry.get("text", ""),
            })
            merged_ids.add(mid)
            processing[mid] = now
            added.append(mid)

        # Self-heal: freshly in-progress but missing from to_reply
        # (task lost) -> re-create the task from inbox.
        for mid, ts in list(processing.items()):
            mid = str(mid)
            if mid in processed_set or mid in merged_ids:
                continue
            if not isinstance(ts, int) or ts <= now - STALE_SECS:
                continue
            entry = by_id.get(mid) or by_id.get(str(mid))
            if not entry:
                continue
            merged.append({
                "message_id": mid,
                "from_user_id": entry.get("from_user_id", ""),
                "context_token": entry.get("context_token", ""),
                "text": entry.get("text", ""),
            })
            merged_ids.add(mid)

        atomic_write(PROCESSING, processing)
        atomic_write(TO_REPLY, merged)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
    print(json.dumps({"count": len(merged),
                      "message_ids": [t["message_id"] for t in merged],
                      "added": added},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
