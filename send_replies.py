#!/usr/bin/env python3
"""Send worker-composed WeChat replies and update bookkeeping (no LLM).

Reads replies.jsonl (one JSON object per line). Each line is either a
final reply {"message_id","text"} (or {"message_id","image"|"file"|
"video": "/path"}) or a non-terminal message carrying "kind":
  - "ack":    the "received, waking Muse" confirmation
  - "status": a progress update while a task is running
Lines without "kind" (or with kind "final") are terminal replies.

Under a file lock it claims the lines (removes them from
replies.jsonl) so a concurrent run cannot send the same line twice,
then sends each one via bridge.py send / send-image / send-file /
send-video (no lock held during network calls).

The claim key is (message_id, kind, media_cmd): an ack, a status update
and the final reply for the same message are independent, while two
runs racing the same (message, kind) cannot both deliver it. Claims go
stale after 420 s (longer than the 360 s media send timeout) so a crashed
run never blocks a retry forever. "ack"
is additionally deduped across runs and restarts via acked.json, so
the user is never sent the same confirmation twice.

Settlement:
- final: exit 0 (sent) or 3 (delivery unknown, the server usually
  still delivered it) -> mark processed, remove from processing and
  from to_reply.json; anything else -> keep unprocessed, retry later.
- ack/status: sent or delivery-unknown -> do NOT mark processed and do
  NOT clear processing / to_reply (the real reply is still coming); a
  definite failure (anything except 0/3) is re-queued in replies.jsonl
  for the next run. A delivered ack is recorded in acked.json.
- Any kind whose message_id is already in processed.json is skipped:
  the final reply already went out, a late ack/status is only noise.

Prints {"sent": [...], "unknown": [...], "failed": [...],
"skipped": [...], "ack_sent": [...], "ack_failed": [...]}. The first
four keep their old meaning (terminal replies only).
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
ACKED = os.path.join(BRIDGE_DIR, "acked.json")
# Per-send subprocess timeouts. Media is much slower than text: bridge.py
# send-image/send-file/send-video can do two getuploadurl (20 s) + two CDN
# uploads (120 s) + sendmessage (30 s), ~310 s worst case, so the old shared
# 180 s timeout could kill a legitimate upload mid-flight. The claim TTL must
# stay above the longest timeout, or a second run can steal the claim of a
# slow but live sender.
SEND_TIMEOUT_TEXT = 180
SEND_TIMEOUT_MEDIA = 360
CLAIM_TTL_SECS = 420

# Non-terminal kinds: sending them must never close the message.
KIND_RANK = {"ack": 0, "status": 1, "final": 2}
MEDIA_FIELDS = (("image", "send-image"), ("file", "send-file"),
                ("video", "send-video"))
MEDIA_CMD_FIELD = {"send-image": "image", "send-file": "file",
                   "send-video": "video"}


def claim_key(mid, kind, media_cmd):
    return "%s|%s|%s" % (mid, kind, media_cmd or "text")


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
        # Flush before the rename: without fsync a power cut can leave an
        # empty or truncated .json file behind the atomic rename, and an
        # empty processed.json replays history (every message re-answered).
        f.flush()
        os.fsync(f.fileno())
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


def line_key(obj):
    """(message_id, kind, media kind) for a replies.jsonl object."""
    if not isinstance(obj, dict):
        return None
    mid = obj.get("message_id")
    if mid is None:
        return None
    kind = obj.get("kind") or "final"
    if kind not in KIND_RANK:
        kind = "final"
    for field, _cmd in MEDIA_FIELDS:
        if obj.get(field):
            return (str(mid), kind, field)
    return (str(mid), kind, "text")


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
                if mid and str(mid) not in lookup:
                    lookup[str(mid)] = (e.get("from_user_id", ""),
                                        e.get("context_token", ""))
    except FileNotFoundError:
        pass

    # Claim the lines under the lock: dedupe, drop already-processed,
    # drop acks already confirmed (acked.json), drop anything another
    # live run already claimed (sending.json), then remove claimed
    # lines from replies.jsonl so no other run resends them.
    claimed = []
    skipped = []
    lock_fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        processed = load_json(PROCESSED, [])
        if not isinstance(processed, list):
            processed = []
        processed_set = set(str(x) for x in processed)
        acked = load_json(ACKED, [])
        if not isinstance(acked, list):
            acked = []
        acked_set = set(str(x) for x in acked)
        sending = load_json(SENDING, {})
        if not isinstance(sending, dict):
            sending = {}
        now = int(time.time())
        sending = {k: v for k, v in sending.items()
                   if isinstance(v, dict) and isinstance(v.get("at"), int)
                   and v["at"] > now - CLAIM_TTL_SECS}
        seen = set()
        for r in read_lines(REPLIES):
            key = line_key(r)
            if key is None:
                continue
            mid, kind, media_field = key
            if key in seen:
                continue
            seen.add(key)
            if mid in processed_set:
                # Final reply already delivered; late ack/status is noise.
                skipped.append(mid)
                continue
            if kind == "ack" and mid in acked_set:
                skipped.append(mid)
                continue
            media_cmd = None
            media_path = None
            for field, cmd in MEDIA_FIELDS:
                if r.get(field):
                    media_cmd, media_path = cmd, r[field]
                    break
            ckey = claim_key(mid, kind, media_cmd)
            if ckey in sending:
                # Another live run is already sending this (message, kind);
                # drop our duplicate so only one copy goes out.
                skipped.append(mid)
                continue
            sending[ckey] = {"at": now, "by": os.getpid()}
            claimed.append({"message_id": mid, "text": r.get("text", ""),
                            "kind": kind, "media_cmd": media_cmd,
                            "media_path": media_path})
        atomic_write(SENDING, sending)
        open(REPLIES, "w").close()
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    # Confirmations first, then status updates, then final replies.
    claimed.sort(key=lambda r: KIND_RANK[r["kind"]])

    # Send without holding the lock. bridge.py send exit codes:
    #   0 = definitely sent; 3 = delivery unknown (reply lost, the
    #   server usually still delivers it) -> treat as sent, do NOT
    #   retry (retrying duplicates the message); anything else =
    #   definitely not sent -> failed, retry later. send-image /
    #   send-file / send-video use the same exit-code contract.
    sent, unknown, failed = [], [], []
    ack_sent, ack_failed = [], []
    acked_add = []
    requeue = []
    for r in claimed:
        mid = r["message_id"]
        kind = r["kind"]
        contact = lookup.get(mid)
        if not contact or not contact[0] or not contact[1]:
            if kind == "final":
                failed.append(mid)
            else:
                # No contact token: an ack/status cannot be delivered and
                # re-queuing it would just loop forever. Drop it.
                ack_failed.append(mid)
            continue
        to, token = contact
        if r.get("media_cmd"):
            cmd = ["python3", os.path.join(BRIDGE_DIR, "bridge.py"), r["media_cmd"],
                   "--to", to, "--context", token, "--file", r["media_path"]]
        else:
            cmd = ["python3", os.path.join(BRIDGE_DIR, "bridge.py"), "send",
                   "--to", to, "--context", token, "--text", r["text"]]
        try:
            timeout = (SEND_TIMEOUT_MEDIA if r.get("media_cmd")
                       else SEND_TIMEOUT_TEXT)
            proc = subprocess.run(
                cmd, cwd=BRIDGE_DIR, capture_output=True, text=True,
                timeout=timeout)
            rc = proc.returncode
        except (subprocess.SubprocessError, OSError):
            rc = -1
        if kind == "final":
            if rc == 0:
                sent.append(mid)
            elif rc == 3:
                unknown.append(mid)
            else:
                # Definitely not sent: re-queue the composed line so the
                # next run retries this exact text/media instead of losing
                # it with the claim that was truncated out of replies.jsonl.
                failed.append(mid)
                requeue.append(r)
        else:
            if rc in (0, 3):
                ack_sent.append(mid)
                if kind == "ack":
                    # Only the "received" confirmation is permanently
                    # deduped; status updates are allowed to repeat.
                    acked_add.append(mid)
            else:
                ack_failed.append(mid)
                requeue.append(r)

    # Bookkeeping under the lock (re-read state fresh, re-check processed).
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
        # A message is only closed when *every* terminal line for it was
        # delivered. If its text went out but its image did not (or vice
        # versa), marking it processed would drop the failed part forever,
        # because every later run skips a message id in processed.json.
        failed_set = set(failed)
        delivered_any = set(sent + unknown)  # at least one terminal line out
        closed = delivered_any - failed_set  # every terminal line out
        for mid in closed:
            if mid not in processed_set:
                processed.append(mid)
                processed_set.add(mid)
            processing.pop(mid, None)
        for mid in failed_set:
            # Pure failure: drop the in-progress mark so the next wake
            # retries it. Mixed failure (part of the reply already went
            # out): keep the mark so the owner (or a rescue after the stale
            # window) retries only the failed line via replies.jsonl
            # instead of recomposing the part the user already received.
            if mid not in delivered_any:
                processing.pop(mid, None)
        # Release this run's sending claims (sent/unknown/failed alike:
        # a failed send must be claimable again by the next run).
        sending = load_json(SENDING, {})
        if isinstance(sending, dict):
            for r in claimed:
                sending.pop(claim_key(r["message_id"], r["kind"],
                                      r.get("media_cmd")), None)
            atomic_write(SENDING, sending)
        atomic_write(PROCESSED, processed)
        atomic_write(PROCESSING, processing)
        # Acks that were delivered (or may have been) are never sent again.
        acked = load_json(ACKED, [])
        if not isinstance(acked, list):
            acked = []
        acked_set = set(str(x) for x in acked)
        for mid in acked_add:
            if mid not in acked_set:
                acked.append(mid)
                acked_set.add(mid)
        atomic_write(ACKED, acked)
        # Drop sent messages from the pending task list.
        to_reply = load_json(TO_REPLY, [])
        if isinstance(to_reply, list):
            remaining = [e for e in to_reply
                         if isinstance(e, dict)
                         and str(e.get("message_id")) not in processed_set]
            atomic_write(TO_REPLY, remaining)
        # Re-queue ack/status lines that definitely did not go out.
        if requeue:
            pending = set()
            for obj in read_lines(REPLIES):
                key = line_key(obj)
                if key is not None:
                    pending.add(key)
            with open(REPLIES, "a") as f:
                for r in requeue:
                    key = (r["message_id"], r["kind"],
                           MEDIA_CMD_FIELD.get(r.get("media_cmd"), "text"))
                    if key in pending:
                        continue
                    obj = {"message_id": r["message_id"], "kind": r["kind"],
                           "text": r["text"]}
                    if r.get("media_cmd"):
                        obj[MEDIA_CMD_FIELD[r["media_cmd"]]] = r["media_path"]
                    f.write(json.dumps(obj, ensure_ascii=False) + "\n")
                    pending.add(key)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    print(json.dumps({"sent": sent, "unknown": unknown,
                      "failed": failed, "skipped": skipped,
                      "ack_sent": ack_sent, "ack_failed": ack_failed},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
