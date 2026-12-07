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
        contact = (lookup or {}).get(str(r["message_id"]))
        if contact and contact[0] and contact[1]:
            e["to_user_id"] = contact[0]
            e["context_token"] = contact[1]
        e["last_rc"] = rc
        e["last_ts"] = now
    st.atomic_write(st.MEDIA_RETRY, entries)
    return entries

def media_retry_key(entry):
    return "%s|retry|%s" % (str(entry.get("message_id")),
                            entry.get("media_cmd") or "text")

def _queue_key(entry):
    return (str(entry.get("message_id")), entry.get("kind"),
            entry.get("media_cmd"))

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
            if e["attempts"] >= st.MEDIA_RETRY_MAX_ATTEMPTS:
                dropped.append(e)
                settled.append(_queue_key(e))
            else:
                kept.append(e)
            continue
        rc = send(e, contact)
        st.journal_append([{"ckey": "%s|retry" % mid, "at": int(time.time()),
                         "state": {0: "sent", 3: "unknown"}.get(rc, "failed")}])
        if rc in (0, 3):
            sent_ids.append(mid)
            settled.append(_queue_key(e))
            continue
        e["attempts"] = int(e.get("attempts") or 0) + 1
        e["last_rc"] = rc
        e["last_ts"] = int(time.time())
        if e["attempts"] >= st.MEDIA_RETRY_MAX_ATTEMPTS:
            dropped.append(e)
            settled.append(_queue_key(e))
        else:
            kept.append(e)
    save_media_retry_merged(kept, settled)
    if claim and entries:
        release_media_retry_entries(entries)
    if dropped:
        st.append_unconfirmed([dict(e, state="media-dropped") for e in dropped])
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
    """
    claimed, skipped = [], []
    with st.state_lock():
        now = int(time.time())
        sending = st.load_sending(now)
        expires = now + st.SEND_TIMEOUT_MEDIA + 120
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
        st.atomic_write(st.SENDING, sending)
    return claimed, skipped


def release_media_retry_entries(entries):
    """Release retry claims so a failed line can be attempted again."""
    with st.state_lock():
        sending = st.load_json(st.SENDING, {})
        if isinstance(sending, dict):
            for e in entries:
                if isinstance(e, dict) and e.get("message_id"):
                    sending.pop(media_retry_key(e), None)
            st.atomic_write(st.SENDING, sending)


def save_media_retry_merged(kept, settled):
    """Rewrite the retry queue under the lock, merging concurrent adds.

    The drain runs outside any lock and can spend up to SEND_TIMEOUT_MEDIA
    seconds sending; a plain rewrite at the end would drop whatever another
    process queued meanwhile. Merge by claim key: keep everything now on
    disk that this run did not settle, and apply this run's counters.
    """
    settled = set(settled)
    with st.state_lock():
        merged = {}
        for e in load_media_retry():
            if isinstance(e, dict) and e.get("message_id"):
                merged[_queue_key(e)] = e
        for e in kept:
            if isinstance(e, dict) and e.get("message_id"):
                merged[_queue_key(e)] = e
        for key in settled:
            merged.pop(key, None)
        st.atomic_write(st.MEDIA_RETRY, list(merged.values()))


def deliver(claimed, lookup):
    """Send every claimed line in order and classify each outcome."""
    claimed.sort(key=lambda r: st.KIND_RANK[r["kind"]])
    sent, unknown, failed = [], [], []
    ack_sent, ack_failed = [], []
    acked_add, requeue = [], []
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
                failed.append(mid)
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
            "acked_add": acked_add, "requeue": requeue}
