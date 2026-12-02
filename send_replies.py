#!/usr/bin/env python3
"""Send worker-composed WeChat replies and update bookkeeping (no LLM).

Reads replies.jsonl (one {"message_id","text"} per line, or
{"message_id","image"|"file"|"video": "/path"} for a media reply).
Under a file lock it claims the replies (removes them from
replies.jsonl) so a concurrent run cannot send the same reply twice,
then sends each one via bridge.py send / send-image / send-file /
send-video (no lock held during network calls). For each reply:
- skip if message_id is already in processed.json (re-checked at send time)
- dedupe within the file (first reply per id wins)
- cross-run claim (sending.json): a (message_id, kind) claimed by
  another live run is skipped, so two runs racing the same message
  (e.g. a rescue worker and a direct send seconds apart) cannot both
  deliver it. Claims go stale after 240 s so a crashed run never
  blocks a retry forever. This closed the 2026-12-02 01:31 duplicate:
  two runs each claimed different lines for the same two message ids
  and both delivered, because the old claim only covered one file
  snapshot at a time.
- on exit 0 mark processed (remove from processing, append to
  processed.json, remove from to_reply.json); on exit 3 (delivery
  unknown, reply lost - the server usually still delivers it) also
  mark processed and report it as "unknown" instead of retrying
  (retrying duplicates the message); on any other failure remove
  from processing, do NOT mark processed, and report the failure
  (the message will be retried later).

Prints {"sent": [...], "unknown": [...], "failed": [...], "skipped": [...]}.
"""
import fcntl
import json
import os
import subprocess
import sys
import time

BRIDGE_DIR = os.path.dirname(os.path.abspath(__file__))
INBOX = os.path.join(BRIDGE_DIR, "inbox.jsonl")
PROCESSED = os.path.join(BRIDGE_DIR, "processed.json")
PROCESSING = os.path.join(BRIDGE_DIR, "processing.json")
REPLIES = os.path.join(BRIDGE_DIR, "replies.jsonl")
TO_REPLY = os.path.join(BRIDGE_DIR, "to_reply.json")
LOCK = os.path.join(BRIDGE_DIR, ".state.lock")
SENDING = os.path.join(BRIDGE_DIR, "sending.json")
CLAIM_TTL_SECS = 240  # longer than any single send timeout (180 s)


def claim_key(mid, media_cmd):
    return "%s|%s" % (mid, media_cmd or "text")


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


def read_lines(path):
    out = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    return out


def main():
    # Contact info lookup (reads only, no lock needed).
    lookup = {}
    try:
        with open(INBOX) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                mid = e.get("message_id")
                if mid and mid not in lookup:
                    lookup[mid] = (e.get("from_user_id", ""),
                                   e.get("context_token", ""))
    except FileNotFoundError:
        pass

    # Claim the replies under the lock: dedupe, drop already-processed,
    # drop anything another live run already claimed (cross-run claim
    # in sending.json), remove claimed lines from replies.jsonl so no
    # other run resends them.
    claimed = []
    skipped = []
    lock_fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        processed = load_json(PROCESSED, [])
        if not isinstance(processed, list):
            processed = []
        processed_set = set(processed)
        sending = load_json(SENDING, {})
        if not isinstance(sending, dict):
            sending = {}
        now = int(time.time())
        sending = {k: v for k, v in sending.items()
                   if isinstance(v, dict) and isinstance(v.get("at"), int)
                   and v["at"] > now - CLAIM_TTL_SECS}
        raw = read_lines(REPLIES)
        seen_ids = set()
        for r in raw:
            if not isinstance(r, dict):
                continue
            mid = r.get("message_id")
            text = r.get("text", "")
            media_cmd = None
            media_path = None
            for _field, _cmd in (("image", "send-image"), ("file", "send-file"),
                                 ("video", "send-video")):
                if r.get(_field):
                    media_cmd, media_path = _cmd, r[_field]
                    break
            if not mid or (mid, media_cmd or "text") in seen_ids:
                continue
            seen_ids.add((mid, media_cmd or "text"))
            if mid in processed_set:
                skipped.append(mid)
                continue
            key = claim_key(mid, media_cmd)
            if key in sending:
                # Another live run is already sending this (message, kind);
                # drop our duplicate compose so only one copy goes out.
                skipped.append(mid)
                continue
            sending[key] = {"at": now, "by": os.getpid()}
            claimed.append({"message_id": mid, "text": text,
                            "media_cmd": media_cmd, "media_path": media_path})
        atomic_write(SENDING, sending)
        open(REPLIES, "w").close()
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    # Send without holding the lock. bridge.py send exit codes:
    #   0 = definitely sent; 3 = delivery unknown (reply lost, the
    #   server usually still delivers it) -> treat as sent, do NOT
    #   retry (retrying duplicates the message); anything else =
    #   definitely not sent -> failed, retry later. send-image /
    #   send-file / send-video use the same exit-code contract.
    sent, unknown, failed = [], [], []
    for r in claimed:
        mid = r["message_id"]
        contact = lookup.get(mid)
        if not contact or not contact[0] or not contact[1]:
            failed.append(mid)
            continue
        to, token = contact
        if r.get("media_cmd"):
            cmd = ["python3", os.path.join(BRIDGE_DIR, "bridge.py"), r["media_cmd"],
                   "--to", to, "--context", token, "--file", r["media_path"]]
        else:
            cmd = ["python3", os.path.join(BRIDGE_DIR, "bridge.py"), "send",
                   "--to", to, "--context", token, "--text", r["text"]]
        try:
            proc = subprocess.run(
                cmd, cwd=BRIDGE_DIR, capture_output=True, text=True, timeout=180)
            rc = proc.returncode
        except (subprocess.SubprocessError, OSError):
            rc = -1
        if rc == 0:
            sent.append(mid)
        elif rc == 3:
            unknown.append(mid)
        else:
            failed.append(mid)

    # Bookkeeping under the lock (re-read state fresh, re-check processed).
    lock_fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        processed = load_json(PROCESSED, [])
        if not isinstance(processed, list):
            processed = []
        processed_set = set(processed)
        processing = load_json(PROCESSING, {})
        if not isinstance(processing, dict):
            processing = {}
        for mid in sent + unknown:
            if mid not in processed_set:
                processed.append(mid)
                processed_set.add(mid)
            processing.pop(mid, None)
        for mid in failed:
            # Failed sends stay unprocessed; drop the in-progress mark so
            # the next wake retries them.
            processing.pop(mid, None)
        # Release this run's sending claims (sent/unknown/failed alike:
        # a failed send must be claimable again by the next run).
        sending = load_json(SENDING, {})
        if isinstance(sending, dict):
            for r in claimed:
                sending.pop(claim_key(r["message_id"], r.get("media_cmd")), None)
            atomic_write(SENDING, sending)
        atomic_write(PROCESSED, processed)
        atomic_write(PROCESSING, processing)
        # Drop sent messages from the pending task list.
        to_reply = load_json(TO_REPLY, [])
        if isinstance(to_reply, list):
            remaining = [e for e in to_reply
                         if isinstance(e, dict)
                         and e.get("message_id") not in processed_set]
            atomic_write(TO_REPLY, remaining)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    print(json.dumps({"sent": sent, "unknown": unknown,
                      "failed": failed, "skipped": skipped},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
