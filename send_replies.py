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
CLAIM_TTL_SECS = 420   # floor: covers one 360 s media send plus slack
MAX_CLAIM_TTL_SECS = 1800  # same ceiling reply_and_linger.py uses
JOURNAL = os.path.join(BRIDGE_DIR, "sending_lines.jsonl")
UNCONFIRMED = os.path.join(BRIDGE_DIR, "unconfirmed_sends.jsonl")
MEDIA_RETRY = os.path.join(BRIDGE_DIR, "media_retry.jsonl")
MEDIA_RETRY_MAX_ATTEMPTS = 3
MEDIA_RETRY_DELAY = 90
# The journal is append-only by design; without compaction it grows for as
# long as the bridge runs and every send_replies run re-parses the whole
# file. Compaction keeps the last record per claim key, drops settled
# records older than this, and never drops an unresolved "claimed" one.
JOURNAL_COMPACT_MIN_LINES = 5000
JOURNAL_MAX_AGE_SECS = 7 * 86400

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


def claim_ttl_secs(batch_size, media_count=0):
    """How long a claim stays valid: at least as long as its batch can take.

    A flat TTL only ever covers one send. reply_and_linger.py allows
    "120 + 180 x n" seconds for a batch of n lines and a single media line
    can itself take 360 s, so a two-media batch can run ~840 s while its
    claims expire after 420. Once a claim expires, a later run that meets
    the same (message, kind) no longer treats it as claimed and can send a
    second copy — the one thing the contract forbids. Claims therefore
    expire after the batch's own worst case (media and text priced
    separately) plus slack.
    """
    try:
        n = max(1, int(batch_size))
    except (TypeError, ValueError):
        n = 1
    try:
        m = max(0, min(n, int(media_count)))
    except (TypeError, ValueError):
        m = 0
    worst = SEND_TIMEOUT_MEDIA * m + SEND_TIMEOUT_TEXT * (n - m)
    return max(CLAIM_TTL_SECS, min(MAX_CLAIM_TTL_SECS, worst + 120))


def _pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def journal_append(records):
    """Durably record what was claimed and how each send ended.

    Claiming truncates replies.jsonl, so without this a process killed
    mid-send (machine swaps every ~2 h, kills by PID) leaves the claimed
    replies nowhere: no file, no retry, no trace. Appended and fsynced
    before the truncation for exactly that reason. Best effort: a journal
    failure must never block a send.
    """
    records = [r for r in records if r]
    if not records:
        return False
    try:
        with open(JOURNAL, "a", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return True
    except OSError:
        return False


def recover_journal(now=None):
    """Name the replies a dead run claimed but never reported an outcome for.

    Reads the journal, keeps the last state per claim key, and returns the
    ones still marked "claimed" whose owning pid is gone and whose claim is
    older than its TTL. They are copied to unconfirmed_sends.jsonl and
    reported, but never re-sent: after a crash an interrupted send and a
    completed one look exactly alike, and a duplicate reply is worse than a
    logged, visible loss.
    """
    now = int(time.time() if now is None else now)
    states = {}
    try:
        with open(JOURNAL) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                key = rec.get("ckey")
                if key:
                    states[key] = rec
    except FileNotFoundError:
        return []
    lost = []
    for key, rec in states.items():
        if rec.get("state") != "claimed":
            continue
        ttl = rec.get("expires_ts") or (int(rec.get("at") or 0) + CLAIM_TTL_SECS)
        if now < ttl:
            continue   # the run that claimed it may still be sending
        if _pid_alive(rec.get("pid")):
            continue
        lost.append(rec)
    if lost:
        journal_append([dict(r, state="unconfirmed", reported_ts=now) for r in lost])
        try:
            with open(UNCONFIRMED, "a", encoding="utf-8") as f:
                for r in lost:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            pass
    compact_journal(now)
    return lost


def compact_journal(now=None):
    """Keep the journal bounded without losing an unresolved claim.

    recover_journal only ever looks at the LAST record per claim key, so
    dropping superseded records changes no decision. Settled records older
    than JOURNAL_MAX_AGE_SECS are dropped for good; a record still marked
    "claimed" is always kept, however old, because that is the only
    evidence that a reply may have been lost.

    Runs only when the file is large, and rewrites atomically: the journal
    is the crash-forensics log, it must never be left half-written.
    """
    now = int(time.time() if now is None else now)
    try:
        with open(JOURNAL, encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    except OSError:
        return False
    if len(lines) < JOURNAL_COMPACT_MIN_LINES:
        return False
    last = {}
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        key = rec.get("ckey") or ("anon:%s" % rec.get("at"))
        last[key] = rec
    kept = []
    for rec in last.values():
        if rec.get("state") == "claimed":
            kept.append(rec)
            continue
        try:
            at = int(rec.get("at") or 0)
        except (TypeError, ValueError):
            at = 0
        if now - at <= JOURNAL_MAX_AGE_SECS:
            kept.append(rec)
    tmp = JOURNAL + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            for rec in kept:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, JOURNAL)
        return True
    except OSError:
        return False


def retry_parkable(row, mixed):
    """True for a failed line that belongs in the media retry queue.

    Only terminal lines. An ack/status that failed for a message whose
    answer already went out must not be sent minutes later: "已收到指令，
    正在唤醒 Muse。" arriving after the answer is worse than losing the
    confirmation. Such a row stays in replies.jsonl, and the next run drops
    it because the message is already in processed.json.
    """
    try:
        mid = row["message_id"]
    except (KeyError, TypeError):
        return False
    kind = row.get("kind") or "final"
    return kind == "final" and mid in mixed


def send_line(r, contact):
    """Run one send for a claimed line; returns the bridge exit code.

    0 = definitely sent, 3 = delivery unknown (treat as sent, never
    retried), anything else = definitely not sent.
    """
    to, token = contact
    media_cmd = r.get("media_cmd")
    if media_cmd:
        cmd = ["python3", os.path.join(BRIDGE_DIR, "bridge.py"), media_cmd,
               "--to", to, "--context", token, "--file", r["media_path"]]
    else:
        cmd = ["python3", os.path.join(BRIDGE_DIR, "bridge.py"), "send",
               "--to", to, "--context", token, "--text", r["text"]]
    try:
        timeout = SEND_TIMEOUT_MEDIA if media_cmd else SEND_TIMEOUT_TEXT
        proc = subprocess.run(cmd, cwd=BRIDGE_DIR, capture_output=True,
                              text=True, timeout=timeout)
        return proc.returncode
    except (subprocess.SubprocessError, OSError):
        return -1


def load_media_retry():
    entries = load_json(MEDIA_RETRY, [])
    return entries if isinstance(entries, list) else []


def queue_media_retry(rows, rc=None):
    """Park a composed line that failed *after* part of the reply went out.

    It must not go back into replies.jsonl: that file means "this message
    still needs an answer", so re-queuing there makes the next worker
    compose the whole reply again and the delivered part is repeated. The
    retry queue is send-only: same line, no new composition, no hooks.
    """
    entries = load_media_retry()
    index = {}
    for e in entries:
        if isinstance(e, dict) and e.get("message_id"):
            index[(str(e["message_id"]), e.get("kind"),
                   e.get("media_cmd"))] = e
    now = int(time.time())
    for r in rows:
        key = (str(r["message_id"]), r.get("kind"), r.get("media_cmd"))
        e = index.get(key)
        if e is None:
            e = {"message_id": str(r["message_id"]), "kind": r.get("kind"),
                 "text": r.get("text", ""), "media_cmd": r.get("media_cmd"),
                 "media_path": r.get("media_path"), "attempts": 0,
                 "first_ts": now}
            entries.append(e)
            index[key] = e
        e["last_rc"] = rc
        e["last_ts"] = now
    atomic_write(MEDIA_RETRY, entries)
    return entries


def media_retry_key(entry):
    return "%s|retry|%s" % (str(entry.get("message_id")),
                            entry.get("media_cmd") or "text")


def _load_sending(now):
    sending = load_json(SENDING, {})
    if not isinstance(sending, dict):
        sending = {}
    return {k: v for k, v in sending.items()
            if isinstance(v, dict) and isinstance(v.get("at"), int)
            and (v.get("expires_ts") or v["at"] + CLAIM_TTL_SECS) > now}


def claim_media_retry_entries(entries):
    """Claim retry lines the same way replies.jsonl lines are claimed.

    Without this, two senders that start at the same time (the worker's
    reply_and_linger and the 90 s scheduled retry, or a serve-triggered ack
    sender) both drain the queue and both send the same image: exactly the
    duplicate this project treats as the one forbidden outcome. Claims live
    in sending.json under their own keys and expire after one media send.
    """
    lock_fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        now = int(time.time())
        sending = _load_sending(now)
        expires = now + SEND_TIMEOUT_MEDIA + 120
        claimed, skipped = [], []
        for e in entries:
            if not isinstance(e, dict) or not e.get("message_id"):
                continue
            ckey = media_retry_key(e)
            if ckey in sending:
                skipped.append(e)
                continue
            sending[ckey] = {"at": now, "by": os.getpid(),
                             "expires_ts": expires}
            claimed.append(e)
        atomic_write(SENDING, sending)
        return claimed, skipped
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def release_media_retry_entries(entries):
    """Release retry claims so a failed line can be attempted again."""
    lock_fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        sending = load_json(SENDING, {})
        if isinstance(sending, dict):
            for e in entries:
                if isinstance(e, dict) and e.get("message_id"):
                    sending.pop(media_retry_key(e), None)
            atomic_write(SENDING, sending)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _queue_key(entry):
    return (str(entry.get("message_id")), entry.get("kind"),
            entry.get("media_cmd"))


def save_media_retry_merged(kept, settled):
    """Rewrite the retry queue under .state.lock, merging concurrent adds.

    The queue is read-modify-write from two places: queue_media_retry (under
    the state lock, from the bookkeeping path) and the drain (which runs
    before any lock and spends up to SEND_TIMEOUT_MEDIA seconds sending). A
    plain rewrite at the end of the drain dropped whatever another process
    queued in the meantime — a silent loss of exactly the line this queue
    exists to protect. Merge by claim key: keep everything now on disk that
    this run did not settle, and apply this run's attempt counters.
    """
    settled = set(settled)
    lock_fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        merged = {}
        for e in load_media_retry():
            if isinstance(e, dict) and e.get("message_id"):
                merged[_queue_key(e)] = e
        for e in kept:
            if isinstance(e, dict) and e.get("message_id"):
                merged[_queue_key(e)] = e
        for key in settled:
            merged.pop(key, None)
        atomic_write(MEDIA_RETRY, list(merged.values()))
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def split_retry_rows(rows, mixed):
    """Split failed terminal rows into (park, keep) for a mixed failure.

    Parked rows go to the media retry queue (resend that exact line, never
    re-compose). Everything else stays in replies.jsonl, as the ack/status
    docstring promises: such a row is dropped by the next run because the
    message is already in processed.json, and dropping it here would skip
    that record entirely.
    """
    park, keep = [], []
    for r in rows:
        (park if retry_parkable(r, mixed) else keep).append(r)
    return park, keep


def drain_media_retry(lookup, send=None, claim=False):
    """Retry parked lines; give up visibly after MEDIA_RETRY_MAX_ATTEMPTS.

    Returns (sent_ids, kept_ids, dropped). A dropped line is appended to
    unconfirmed_sends.jsonl and named on stderr: the user got the rest of
    the reply, this part never arrived, and we say so instead of looping.
    """
    send = send or send_line
    entries = load_media_retry()
    if not entries:
        return [], [], []
    busy = []
    if claim:
        entries, busy = claim_media_retry_entries(entries)
    sent_ids, kept, dropped = [], [], []
    settled = []
    # Lines another live run is retrying stay queued without counting an
    # attempt: nothing was tried, and counting would burn the 3-attempt
    # budget on a race. They must NOT go into `kept`: that list is the merge
    # input, so re-listing an entry the owner has already sent and removed
    # from disk would put it back and the next drain would send the same
    # image twice (2026-12-06, reproduced). Report them, leave the disk
    # record alone.
    busy_ids = [str(e["message_id"]) for e in busy]
    for e in entries:
        if not isinstance(e, dict) or not e.get("message_id"):
            continue
        mid = str(e["message_id"])
        contact = lookup.get(mid)
        if not contact or not contact[0] or not contact[1]:
            # Same cap as a failed send: an entry whose contact never
            # appears used to be kept forever, so the queue and the file
            # grew without bound and every run retried it.
            e["attempts"] = int(e.get("attempts") or 0) + 1
            if e["attempts"] >= MEDIA_RETRY_MAX_ATTEMPTS:
                dropped.append(e)
                settled.append(_queue_key(e))
            else:
                kept.append(e)
            continue
        rc = send(e, contact)
        journal_append([{"ckey": "%s|retry" % mid, "at": int(time.time()),
                         "state": {0: "sent", 3: "unknown"}.get(rc, "failed")}])
        if rc in (0, 3):
            sent_ids.append(mid)
            settled.append(_queue_key(e))
            continue
        e["attempts"] = int(e.get("attempts") or 0) + 1
        e["last_rc"] = rc
        e["last_ts"] = int(time.time())
        if e["attempts"] >= MEDIA_RETRY_MAX_ATTEMPTS:
            dropped.append(e)
            settled.append(_queue_key(e))
        else:
            kept.append(e)
    save_media_retry_merged(kept, settled)
    if claim and entries:
        release_media_retry_entries(entries)
    if dropped:
        try:
            with open(UNCONFIRMED, "a", encoding="utf-8") as f:
                for e in dropped:
                    f.write(json.dumps(dict(e, state="media-dropped"),
                                       ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            pass
        sys.stderr.write("WARNING: %d media line(s) never went out after %d "
                         "attempts; see %s\n"
                         % (len(dropped), MEDIA_RETRY_MAX_ATTEMPTS,
                            UNCONFIRMED))
    return sent_ids, [str(e["message_id"]) for e in kept] + busy_ids, dropped


def schedule_media_retry(delay=None):
    """Fire one detached retry so a parked line is not waiting on traffic.

    One hop only: the child runs with SEND_RETRY_SCHEDULED=1 and therefore
    never schedules another, so a permanently failing line cannot become a
    loop. Attempts are capped in drain_media_retry anyway.
    """
    if os.environ.get("SEND_RETRY_SCHEDULED"):
        return False
    if not os.path.exists(MEDIA_RETRY):
        return False
    delay = MEDIA_RETRY_DELAY if delay is None else delay
    env = dict(os.environ, SEND_RETRY_SCHEDULED="1")
    script = os.path.join(BRIDGE_DIR, "send_replies.py")
    try:
        subprocess.Popen(
            ["sh", "-c", "sleep %d; exec python3 %s" % (delay, script)],
            cwd=BRIDGE_DIR, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        return True
    except OSError:
        return False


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
    # Report (never resend) whatever a dead run claimed but never finished.
    lost = recover_journal()
    if lost:
        sys.stderr.write("WARNING: %d reply line(s) were claimed by a run "
                         "that never reported an outcome; see %s\n"
                         % (len(lost), UNCONFIRMED))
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

    # Parked media lines are retried here, before new claims: they belong
    # to replies the user already received in part.
    retried, retry_kept, retry_dropped = drain_media_retry(lookup, claim=True)

    # Claim the lines under the lock: dedupe, drop already-processed,
    # drop acks already confirmed (acked.json), drop anything another
    # live run already claimed (sending.json), then remove claimed
    # lines from replies.jsonl so no other run resends them.
    claimed = []
    skipped = []
    new_keys = []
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
                   and (v.get("expires_ts") or v["at"] + CLAIM_TTL_SECS) > now}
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
            new_keys.append(ckey)
            claimed.append({"message_id": mid, "text": r.get("text", ""),
                            "kind": kind, "media_cmd": media_cmd,
                            "media_path": media_path, "ckey": ckey})
        # A claim must outlive the batch it covers, not one send.
        expires = now + claim_ttl_secs(
            len(claimed), sum(1 for c in claimed if c.get("media_cmd")))
        for ckey in new_keys:
            sending[ckey]["expires_ts"] = expires
        # Journal first, truncate second: a kill between the two would
        # otherwise drop these replies with no record anywhere.
        journal_append([{"ckey": c["ckey"], "state": "claimed",
                         "at": now, "expires_ts": expires,
                         "pid": os.getpid(),
                         "message_id": c["message_id"],
                         "kind": c["kind"], "text": c.get("text", ""),
                         "media_cmd": c.get("media_cmd"),
                         "media_path": c.get("media_path")}
                        for c in claimed])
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
            # Record the outcome even here: a "claimed" entry with no
            # outcome would later be reported as a crash-loss that never
            # happened.
            journal_append([{"ckey": r.get("ckey"), "at": int(time.time()),
                             "state": "dropped-no-contact"}])
            if kind == "final":
                failed.append(mid)
            else:
                # No contact token: an ack/status cannot be delivered and
                # re-queuing it would just loop forever. Drop it.
                ack_failed.append(mid)
            continue
        rc = send_line(r, contact)
        journal_append([{"ckey": r.get("ckey"), "at": int(time.time()),
                         "state": {0: "sent", 3: "unknown"}.get(rc, "failed")}])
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
        # Close every message that delivered *something*. Leaving a mixed
        # failure unprocessed was the old behaviour, and it lost twice: the
        # hook only counts a processing mark as fresh for stale_secs (120),
        # so a rescue worker came back with a full recompose and the text
        # the user already had went out again; meanwhile the re-queued media
        # line sat in replies.jsonl with nothing to trigger it. A closed
        # message never touches the conversation again; its unsent line goes
        # to the media retry queue, which only re-sends that exact line.
        closed = set(delivered_any)
        mixed = failed_set & delivered_any
        pure_failed = failed_set - delivered_any
        for mid in closed:
            if mid not in processed_set:
                processed.append(mid)
                processed_set.add(mid)
            processing.pop(mid, None)
        for mid in pure_failed:
            # Nothing went out: drop the in-progress mark so the next wake
            # composes the whole reply again from replies.jsonl.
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
        # A mixed failure must not go back into replies.jsonl (that means
        # "still needs an answer" and would re-compose the delivered part);
        # it goes to the retry queue only.
        retry_rows, requeue = split_retry_rows(requeue, mixed)
        if retry_rows:
            queue_media_retry(retry_rows)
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

    if retry_rows:
        schedule_media_retry()
    print(json.dumps({"sent": sent, "unknown": unknown,
                      "failed": failed, "skipped": skipped,
                      "ack_sent": ack_sent, "ack_failed": ack_failed,
                      "unconfirmed": [r.get("message_id") for r in lost],
                      "media_retried": retried,
                      "media_retry_pending": retry_kept,
                      "media_dropped": [e.get("message_id")
                                        for e in retry_dropped],
                      "media_requeued": [r["message_id"]
                                         for r in retry_rows]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
