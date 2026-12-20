#!/usr/bin/env python3
"""Delivery layer: run one send, and the media retry queue around it.

Split out of send_replies.py (2026-12-07). Owns the bridge.py subprocess
call and its exit-code contract (0 sent / 3 unknown / other not sent), plus
the retry queue that re-sends one composed line without re-composing.

Every queue write and every claim goes through send_state.state_lock();
this module never touches processed.json or to_reply.json.
"""
import json
import os
import subprocess
import sys
import time

import send_state as st
from send_claim import claim_ttl_secs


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
        cmd = ["python3", os.path.join(st.BRIDGE_DIR, "bridge.py"), media_cmd,
               "--to", to, "--context", token, "--file", r["media_path"]]
    else:
        cmd = ["python3", os.path.join(st.BRIDGE_DIR, "bridge.py"), "send",
               "--to", to, "--context", token, "--text", r["text"]]
    try:
        timeout = st.SEND_TIMEOUT_MEDIA if media_cmd else st.SEND_TIMEOUT_TEXT
        proc = subprocess.run(cmd, cwd=st.BRIDGE_DIR, capture_output=True,
                              text=True, timeout=timeout)
        return proc.returncode
    except (subprocess.SubprocessError, OSError):
        return -1

def load_media_retry():
    entries = st.load_json(st.MEDIA_RETRY, [])
    return entries if isinstance(entries, list) else []

def queue_media_retry(rows, rc=None, lookup=None):
    """Park a composed line that failed *after* part of the reply went out.

    It must not go back into replies.jsonl: that file means "this message
    still needs an answer", so re-queuing there makes the next worker
    compose the whole reply again and the delivered part is repeated. The
    retry queue is send-only: same line, no new composition, no hooks.

    The entry also carries the recipient (to_user_id / context_token) taken
    from `lookup`. A parked line belongs to a message that is already
    closed, so its inbox row is exactly the kind of row inbox compaction
    archives; without this copy the retry finds no recipient, burns its
    three attempts and drops the image (reproduced 2026-12-07).
    """
    entries = load_media_retry()
    index = {}
    for e in entries:
        if isinstance(e, dict) and e.get("message_id"):
            index[_queue_key(e)] = e
    now = int(time.time())
    for r in rows:
        key = _queue_key(r)
        e = index.get(key)
        if e is None:
            e = {"message_id": str(r["message_id"]), "kind": r.get("kind"),
                 "text": r.get("text", ""), "media_cmd": r.get("media_cmd"),
                 "media_path": r.get("media_path"), "attempts": 0,
                 "first_ts": now}
            entries.append(e)
            index[key] = e
        contact = (lookup or {}).get(str(r["message_id"]))
        if contact and contact[0] and contact[1]:
            e["to_user_id"] = contact[0]
            e["context_token"] = contact[1]
        e["last_rc"] = rc
        e["last_ts"] = now
    st.atomic_write(st.MEDIA_RETRY, entries)
    return entries

def media_retry_key(entry):
    """Claim key for one parked line in sending.json.

    Media keys carry the path, like claim_key does for replies.jsonl: two
    images parked for one message are two sends. Without the path both
    shared one claim, so the second was always "busy" behind the first.
    """
    mid = str(entry.get("message_id"))
    cmd = entry.get("media_cmd")
    if cmd:
        return "%s|retry|%s|%s" % (mid, cmd, entry.get("media_path") or "")
    return "%s|retry|text" % mid


def _legacy_retry_key(entry):
    """The pre-2026-12-20 claim key (no media path).

    Still honoured as "busy" so a sender started from the old code and one
    from the new code cannot both retry the same line during a deploy.
    """
    return "%s|retry|%s" % (str(entry.get("message_id")),
                            entry.get("media_cmd") or "text")


def _queue_key(entry):
    """Identity of one parked line: message, kind, media command AND path.

    The path used to be missing, so when a reply's text went out but two of
    its images failed, the second image merged into the first image's row
    and was never retried, never reported, and the message was closed:
    a silent loss.
    """
    return (str(entry.get("message_id")), entry.get("kind"),
            entry.get("media_cmd"),
            (entry.get("media_path") or "") if entry.get("media_cmd") else "")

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

    Each entry is settled on disk immediately after its own send (removed
    when done, counters updated when retryable), not at the end of the
    batch. The old end-of-run rewrite left already-sent rows claimable on
    disk for the whole drain; once their claim expired a concurrent sender
    could re-send the same image. The claim is also refreshed right before
    every send so it always covers that one 420 s send.
    """
    send = send or send_line
    entries = load_media_retry()
    if not entries:
        return [], [], []
    busy = []
    if claim:
        entries, busy = claim_media_retry_entries(entries)
    sent_ids, kept, dropped = [], [], []
    no_contact_dropped = []
    # Lines another live run is retrying stay queued without counting an
    # attempt: nothing was tried, and counting would burn the 3-attempt
    # budget on a race. They must NOT go into `kept`: that list is only for
    # entries this run handled, and re-writing a row the owner already
    # removed would put it back (duplicate image).
    busy_ids = [str(e["message_id"]) for e in busy]
    for e in entries:
        if not isinstance(e, dict) or not e.get("message_id"):
            continue
        mid = str(e["message_id"])
        contact = lookup.get(mid)
        if not contact or not contact[0] or not contact[1]:
            # The inbox row may already be archived (this message was closed
            # on purpose): fall back to the recipient stored with the entry.
            stored = (e.get("to_user_id"), e.get("context_token"))
            if stored[0] and stored[1]:
                contact = stored
        if not contact or not contact[0] or not contact[1]:
            # Same cap as a failed send: an entry whose contact never
            # appears used to be kept forever, so the queue and the file
            # grew without bound and every run retried it.
            e["attempts"] = int(e.get("attempts") or 0) + 1
            e["last_ts"] = int(time.time())
            if e["attempts"] >= st.MEDIA_RETRY_MAX_ATTEMPTS:
                dropped.append(e)
                no_contact_dropped.append(e)
                settle_media_retry_entry(e, remove=True, release=claim)
            else:
                kept.append(e)
                settle_media_retry_entry(e, remove=False, release=claim)
            continue
        if claim and not refresh_media_retry_claim(e):
            # The batch claim expired and another run took this entry over.
            # Sending now would deliver it twice; leave it to the owner.
            continue
        rc = send(e, contact)
        st.journal_append([{"ckey": media_retry_key(e), "at": int(time.time()),
                         "state": {0: "sent", 3: "unknown"}.get(rc, "failed")}])
        if rc in (0, 3):
            sent_ids.append(mid)
            settle_media_retry_entry(e, remove=True, release=claim)
            continue
        e["attempts"] = int(e.get("attempts") or 0) + 1
        e["last_rc"] = rc
        e["last_ts"] = int(time.time())
        if e["attempts"] >= st.MEDIA_RETRY_MAX_ATTEMPTS:
            dropped.append(e)
            settle_media_retry_entry(e, remove=True, release=claim)
        else:
            kept.append(e)
            settle_media_retry_entry(e, remove=False, release=claim)
    if dropped:
        lost_ids = {str(e.get("message_id")) for e in no_contact_dropped}
        st.append_unconfirmed([
            dict(e, state="dropped-no-contact"
                 if str(e.get("message_id")) in lost_ids else "media-dropped")
            for e in dropped])
        sys.stderr.write("WARNING: %d media line(s) never went out after %d "
                         "attempts; see %s\n"
                         % (len(dropped), st.MEDIA_RETRY_MAX_ATTEMPTS,
                            st.UNCONFIRMED))
    return sent_ids, [str(e["message_id"]) for e in kept] + busy_ids, dropped

def schedule_media_retry(delay=None):
    """Fire one detached retry so a parked line is not waiting on traffic.

    One hop only: the child runs with SEND_RETRY_SCHEDULED=1 and therefore
    never schedules another, so a permanently failing line cannot become a
    loop. Attempts are capped in drain_media_retry anyway.
    """
    if os.environ.get("SEND_RETRY_SCHEDULED"):
        return False
    if not os.path.exists(st.MEDIA_RETRY):
        return False
    delay = st.MEDIA_RETRY_DELAY if delay is None else delay
    env = dict(os.environ, SEND_RETRY_SCHEDULED="1")
    script = os.path.join(st.BRIDGE_DIR, "send_replies.py")
    try:
        subprocess.Popen(
            ["sh", "-c", "sleep %d; exec python3 %s" % (delay, script)],
            cwd=st.BRIDGE_DIR, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        return True
    except OSError:
        return False

def claim_media_retry_entries(entries):
    """Claim retry lines the same way replies.jsonl lines are claimed.

    Without this, two senders that start together (the worker's
    reply_and_linger and the 90 s scheduled retry, or a serve-triggered ack
    sender) both drain the queue and both send the same image: the one
    outcome this project forbids.

    The TTL covers the whole batch (same per-batch pricing as replies), and
    drain_media_retry refreshes it before each individual send, so a slow
    first image can never let later entries become claimable mid-batch.
    """
    claimed, skipped = [], []
    with st.state_lock():
        now = int(time.time())
        sending = st.load_sending(now)
        media = sum(1 for e in entries
                    if isinstance(e, dict) and e.get("media_cmd"))
        expires = now + claim_ttl_secs(len(entries), media)
        for e in entries:
            if not isinstance(e, dict) or not e.get("message_id"):
                continue
            ckey = media_retry_key(e)
            if ckey in sending or _legacy_retry_key(e) in sending:
                skipped.append(e)
                continue
            sending[ckey] = {"at": now, "by": os.getpid(),
                             "expires_ts": expires}
            claimed.append(e)
        st.atomic_write(st.SENDING, sending)
    return claimed, skipped


def refresh_media_retry_claim(entry):
    """Extend this entry's claim right before sending it.

    Returns False when the claim is gone or owned by another process: the
    batch TTL ran out during an earlier slow send and someone else may
    already be retrying this line, so sending it here would duplicate.
    """
    ckey = media_retry_key(entry)
    with st.state_lock():
        now = int(time.time())
        sending = st.load_sending(now)
        cur = sending.get(ckey)
        if not isinstance(cur, dict) or cur.get("by") != os.getpid():
            return False
        cur["expires_ts"] = now + st.SEND_TIMEOUT_MEDIA + 120
        st.atomic_write(st.SENDING, sending)
        return True


def settle_media_retry_entry(entry, remove, release=True):
    """Write one entry's outcome back immediately, under the state lock.

    `remove=True` deletes the row (sent / unknown / dropped); otherwise the
    row's updated attempts/last_rc are stored. The claim is released in the
    same lock so a failed line becomes retryable at once instead of at the
    end of a batch that may run for many minutes.
    """
    key = _queue_key(entry)
    with st.state_lock():
        out = []
        for e in load_media_retry():
            if not isinstance(e, dict) or not e.get("message_id"):
                continue
            if _queue_key(e) == key:
                if not remove:
                    out.append(entry)
                continue
            out.append(e)
        st.atomic_write(st.MEDIA_RETRY, out)
        if release:
            sending = st.load_sending(int(time.time()))
            sending.pop(media_retry_key(entry), None)
            st.atomic_write(st.SENDING, sending)


def deliver(claimed, lookup):
    """Send every claimed line in order and classify each outcome."""
    claimed.sort(key=lambda r: st.KIND_RANK[r["kind"]])
    sent, unknown, failed = [], [], []
    ack_sent, ack_failed = [], []
    acked_add, requeue, no_contact = [], [], []
    for r in claimed:
        mid = r["message_id"]
        kind = r["kind"]
        contact = lookup.get(mid)
        if not contact or not contact[0] or not contact[1]:
            # Record the outcome even here: a "claimed" entry with no
            # outcome would later be reported as a crash-loss that never
            # happened.
            st.journal_append([{"ckey": r.get("ckey"), "at": int(time.time()),
                                "state": "dropped-no-contact"}])
            if kind == "final":
                # The line itself is parked in the retry queue by settle so
                # the miss is counted and surfaced instead of vanishing.
                failed.append(mid)
                no_contact.append(r)
            else:
                ack_failed.append(mid)
            continue
        rc = send_line(r, contact)
        st.journal_append([{"ckey": r.get("ckey"), "at": int(time.time()),
                            "state": {0: "sent", 3: "unknown"}.get(rc, "failed")}])
        if kind == "final":
            if rc == 0:
                sent.append(mid)
            elif rc == 3:
                unknown.append(mid)
            else:
                failed.append(mid)
                requeue.append(r)
        else:
            if rc in (0, 3):
                ack_sent.append(mid)
                if kind == "ack":
                    acked_add.append(mid)
            else:
                ack_failed.append(mid)
                requeue.append(r)
    return {"sent": sent, "unknown": unknown, "failed": failed,
            "ack_sent": ack_sent, "ack_failed": ack_failed,
            "acked_add": acked_add, "requeue": requeue,
            "no_contact": no_contact}
