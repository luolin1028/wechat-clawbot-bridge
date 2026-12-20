#!/usr/bin/env python3
"""Claim layer: pick reply lines out of replies.jsonl, exactly once.

Split out of send_replies.py (2026-12-07). Owns the claim key format, the
claim TTL and the under-lock read-dedupe-truncate step. It never sends and
never settles: a claimed line is removed from replies.jsonl and only exists
as a claim in sending.json plus a journal record until the settle layer
finishes with it.
"""
import json
import os
import sys
import time

import send_state as st


def claim_key(mid, kind, media_cmd, media_path=None):
    """Key for one send claim.

    Media rows include the path: two images for the same message are two
    legitimate sends, while a repeated identical line still collapses to
    one claim. Text/ack keys keep the old shape.
    """
    if media_cmd:
        return "%s|%s|%s|%s" % (mid, kind, media_cmd, media_path or "")
    return "%s|%s|text" % (mid, kind)

def claim_ttl_secs(batch_size, media_count=0):
    """How long a claim stays valid: at least as long as its batch can take.

    A flat TTL only ever covers one send. reply_and_linger.py allows
    "120 + 420 x n" seconds for a batch of n lines and a single media line
    can itself take 420 s, so a two-media batch can run ~960 s while its
    claims expire after 480. Once a claim expires, a later run that meets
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
    worst = st.SEND_TIMEOUT_MEDIA * m + st.SEND_TIMEOUT_TEXT * (n - m)
    return max(st.CLAIM_TTL_SECS, min(st.MAX_CLAIM_TTL_SECS, worst + 120))

def line_key(obj):
    """(message_id, kind, media field, media path) for a replies row."""
    if not isinstance(obj, dict):
        return None
    mid = obj.get("message_id")
    if mid is None:
        return None
    kind = obj.get("kind") or "final"
    if kind not in st.KIND_RANK:
        kind = "final"
    for field, _cmd in st.MEDIA_FIELDS:
        path = obj.get(field)
        if path:
            return (str(mid), kind, field, str(path))
    return (str(mid), kind, "text", "")


def load_lookup():
    """message_id -> (from_user_id, context_token) from inbox.jsonl."""
    lookup = {}
    try:
        with open(st.INBOX) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(e, dict):
                    # One non-object row used to raise AttributeError here
                    # and abort every send_replies.py run until removed.
                    continue
                mid = e.get("message_id")
                if mid and str(mid) not in lookup:
                    lookup[str(mid)] = (e.get("from_user_id", ""),
                                        e.get("context_token", ""))
    except FileNotFoundError:
        pass
    return lookup


def claim_replies():
    """Claim reply lines under the state lock; returns (claimed, skipped).

    Dedupe within the file, drop already-processed ids, drop acks already
    confirmed, drop anything another live run holds, then remove the claimed
    lines from replies.jsonl so no other run can resend them. Journal first,
    rewrite second: a kill in between must leave a record.

    Two failure paths matter more than the happy one:
    - journal write failed: nothing is claimed and nothing is touched, so
      the lines stay in replies.jsonl for the next run.
    - processed.json is corrupt: refusing to claim is the only safe answer;
      treating it as empty would re-answer every message ever received.
    A line held by another live run is left in replies.jsonl, not swept
    away with the claimed ones: if this run crashes before delivering, the
    next run must still see it.
    """
    claimed, skipped, new_keys = [], [], []
    with st.state_lock():
        try:
            processed = st.load_processed()
        except st.StateCorrupt as e:
            sys.stderr.write("WARNING: refusing to claim replies: %s\n" % e)
            return [], []
        processed_set = set(str(x) for x in processed)
        acked = st.load_json(st.ACKED, [])
        if not isinstance(acked, list):
            acked = []
        acked_set = set(str(x) for x in acked)
        now = int(time.time())
        sending = st.load_sending(now)
        seen = set()
        keep = []
        dropped = False
        for r in st.read_lines(st.REPLIES):
            key = line_key(r)
            if key is None:
                # Unparseable row shape: not claimable, but not ours to
                # delete either. Keep it for a human to inspect.
                keep.append(r)
                continue
            mid, kind, media_field, media_path = key
            if key in seen:
                # Exact duplicate of a line already handled this pass.
                dropped = True
                continue
            seen.add(key)
            if mid in processed_set:
                skipped.append(mid)
                dropped = True
                continue
            if kind == "ack" and mid in acked_set:
                skipped.append(mid)
                dropped = True
                continue
            media_cmd = None
            if media_field != "text":
                media_cmd = dict(st.MEDIA_FIELDS)[media_field]
            ckey = claim_key(mid, kind, media_cmd, media_path)
            if ckey in sending:
                # Another run is responsible for this line. Leaving it in
                # place is what makes a claim-then-crash recoverable.
                skipped.append(mid)
                keep.append(r)
                continue
            sending[ckey] = {"at": now, "by": os.getpid()}
            new_keys.append(ckey)
            claimed.append({"message_id": mid, "text": r.get("text", ""),
                            "kind": kind, "media_cmd": media_cmd,
                            "media_path": media_path, "ckey": ckey})
            dropped = True
        # A claim must outlive the batch it covers, not one send.
        expires = now + claim_ttl_secs(
            len(claimed), sum(1 for c in claimed if c.get("media_cmd")))
        for ckey in new_keys:
            sending[ckey]["expires_ts"] = expires
        if claimed:
            ident = st.run_identity()
            ok = st.journal_append([{"ckey": c["ckey"], "state": "claimed",
                                     "at": now, "expires_ts": expires,
                                     "pid": os.getpid(), "ident": ident,
                                     "message_id": c["message_id"],
                                     "kind": c["kind"],
                                     "text": c.get("text", ""),
                                     "media_cmd": c.get("media_cmd"),
                                     "media_path": c.get("media_path")}
                                    for c in claimed])
            if not ok:
                # Without a durable record, removing these lines would lose
                # them on a crash. Leave replies.jsonl and sending.json as
                # they were; the next run retries the whole claim.
                sys.stderr.write(
                    "WARNING: journal write failed; %d reply line(s) left "
                    "unclaimed in %s\n" % (len(claimed), st.REPLIES))
                return [], skipped
            st.atomic_write(st.SENDING, sending)
        if dropped:
            # Rewrite only what was actually claimed/processed; a line held
            # by another run stays on disk. Never clear the whole file.
            st.atomic_write_lines(st.REPLIES, keep)
    return claimed, skipped
