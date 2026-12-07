#!/usr/bin/env python3
"""Settle layer: close what was delivered, keep what was not.

Split out of send_replies.py (2026-12-07). One lock, one pass over the
state files: mark delivered messages processed, release this run's claims,
record acks, drop finished tasks from to_reply.json, park the unsent half
of a mixed failure in the retry queue, and put everything else back in
replies.jsonl so the next worker round can retry it.

The rule this layer exists to enforce: a message is closed only when it
delivered something, and nothing that was delivered is ever sent again.
"""
import send_state as st
from send_deliver import (queue_media_retry,
                          split_retry_rows)

from send_claim import claim_key, line_key


def settle(claimed, sent, unknown, failed, acked_add, requeue,
           lookup=None, no_contact=None):
    """Apply one run's outcome; returns (retry_rows, requeued_rows).

    Order is deliberate: the rows that must outlive a crash (the retry
    queue and anything put back in replies.jsonl) are written and fsynced
    BEFORE processed.json.
    Merged 2026-12-07: send-loss write order + retry-queue lookup
    passthrough + dedupe 4-part claim key (media path). If the machine dies in between, the next run
    re-sends those lines and only then re-closes the message; if processed
    were written first, the same crash would leave nothing to send and
    nothing to report. A corrupt processed.json aborts before any write:
    overwriting it would erase the only record of what was already sent.
    """
    no_contact = no_contact or []
    retry_rows = []
    with st.state_lock():
        processed = st.load_processed()   # raises StateCorrupt
        processed_set = set(str(x) for x in processed)
        processing = st.load_json(st.PROCESSING, {})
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
        # failure unprocessed lost twice: the hook only counts a processing
        # mark as fresh for stale_secs, so a rescue worker came back with a
        # full recompose and the text the user already had went out again;
        # meanwhile the re-queued media line sat in replies.jsonl with
        # nothing to trigger it. A closed message never touches the
        # conversation again; its unsent line goes to the retry queue,
        # which only re-sends that exact line.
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

        # 1. Durable queue writes first. A mixed failure must not go back
        #    into replies.jsonl (that means "still needs an answer" and
        #    would re-compose the delivered part); it goes to the retry
        #    queue only. A terminal line with no contact is parked there
        #    too, so it is counted and eventually reported instead of
        #    vanishing.
        retry_rows, requeue = split_retry_rows(requeue, mixed)
        retry_rows.extend(no_contact)
        if retry_rows:
            queue_media_retry(retry_rows, lookup=lookup)
        # 2. Re-queue everything else that definitely did not go out.
        requeued = []
        if requeue:
            pending = set()
            existing = []
            for obj in st.read_lines(st.REPLIES):
                key = line_key(obj)
                if key is not None:
                    pending.add(key)
                existing.append(obj)
            for r in requeue:
                obj = {"message_id": r["message_id"], "kind": r["kind"],
                       "text": r["text"]}
                if r.get("media_cmd"):
                    obj[st.MEDIA_CMD_FIELD[r["media_cmd"]]] = r["media_path"]
                key = line_key(obj)
                if key in pending:
                    continue
                existing.append(obj)
                pending.add(key)
                requeued.append(r)
            st.atomic_write_lines(st.REPLIES, existing)
        # 3. Acks that were delivered (or may have been) are never sent
        #    again; they are delivery evidence too, so they land before
        #    processed.json.
        acked = st.load_json(st.ACKED, [])
        if not isinstance(acked, list):
            acked = []
        acked_set = set(str(x) for x in acked)
        for mid in acked_add:
            if mid not in acked_set:
                acked.append(mid)
                acked_set.add(mid)
        st.atomic_write(st.ACKED, acked)
        # 4. Only now close the delivered messages.
        st.atomic_write(st.PROCESSED, processed)
        # 5. Release this run's sending claims (sent/unknown/failed alike:
        #    a failed send must be claimable again by the next run).
        sending = st.load_json(st.SENDING, {})
        if isinstance(sending, dict):
            for r in claimed:
                sending.pop(claim_key(r["message_id"], r["kind"],
                                      r.get("media_cmd"),
                                      r.get("media_path")), None)
            st.atomic_write(st.SENDING, sending)
        st.atomic_write(st.PROCESSING, processing)
        # Drop sent messages from the pending task list.
        to_reply = st.load_json(st.TO_REPLY, [])
        if isinstance(to_reply, list):
            remaining = [e for e in to_reply
                         if isinstance(e, dict)
                         and str(e.get("message_id")) not in processed_set]
            st.atomic_write(st.TO_REPLY, remaining)
    return retry_rows, requeued
