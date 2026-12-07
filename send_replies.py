#!/usr/bin/env python3
"""Send worker-composed WeChat replies and update bookkeeping (thin CLI).

The work is split into four layers (2026-12-07); this file only wires them
together so `python3 send_replies.py` keeps working as the single entry
point that worker prompts and hooks call:

  send_state.py    paths, constants, .state.lock, atomic JSON IO, journal,
                   process identity (pid + boot id + start time)
  send_claim.py    claim reply lines out of replies.jsonl exactly once
  send_deliver.py  run one send, and the media retry queue around it
  send_settle.py   close delivered messages, release claims, re-queue the rest

Contract that must not change:
- replies.jsonl is the inbound queue; claiming removes lines under the lock
  and journals them first, so a kill can never lose them silently.
- exit codes from bridge.py: 0 sent, 3 delivery unknown (never retried),
  anything else not sent (retryable).
- a message is closed only when it delivered something; anything delivered
  is never sent again. Duplicate replies are the one forbidden outcome.
- terminal vs non-terminal is `kind` (ack / status / final, default final).
"""
import json
import os
import sys

import send_state as st
from send_claim import (claim_key, claim_replies, claim_ttl_secs, line_key,
                        load_lookup)
from send_deliver import (claim_media_retry_entries, deliver,
                          drain_media_retry, load_media_retry,
                          media_retry_key, queue_media_retry,
                          release_media_retry_entries, retry_parkable,
                          save_media_retry_merged, schedule_media_retry,
                          send_line, split_retry_rows)
from send_state import (ACKED, CLAIM_TTL_SECS, INBOX, JOURNAL,
                        JOURNAL_COMPACT_MIN_LINES, JOURNAL_MAX_AGE_SECS,
                        LOCK, MAX_CLAIM_TTL_SECS, MEDIA_RETRY,
                        MEDIA_RETRY_MAX_ATTEMPTS, PROCESSED, PROCESSING,
                        REPLIES, SENDING, SEND_TIMEOUT_MEDIA,
                        SEND_TIMEOUT_TEXT, TO_REPLY, UNCONFIRMED,
                        compact_journal, journal_append, recover_journal)
from send_settle import settle


def main():
    # Fail closed before sending anything: a corrupt processed.json must not
    # be "repaired" by overwriting it, and claims must not be taken.
    try:
        st.load_processed()
    except st.StateCorrupt as e:
        sys.stderr.write("WARNING: send blocked, state is corrupt: %s\n" % e)
        return 2

    # Report (never resend) whatever a dead run claimed but never finished.
    lost = recover_journal()
    if lost:
        sys.stderr.write("WARNING: %d reply line(s) were claimed by a run "
                         "that never reported an outcome; see %s\n"
                         % (len(lost), UNCONFIRMED))
    lookup = load_lookup()

    # Parked media lines are retried before new claims: they belong to
    # replies the user already received in part.
    retried, retry_kept, retry_dropped = drain_media_retry(lookup, claim=True)

    try:
        claimed, skipped = claim_replies()
        result = deliver(claimed, lookup)
        retry_rows, _requeued = settle(
            claimed, result["sent"], result["unknown"], result["failed"],
            result["acked_add"], result["requeue"],
            no_contact=result.get("no_contact"))
    except st.StateCorrupt as e:
        sys.stderr.write("WARNING: send aborted, no state overwritten: %s\n"
                         % e)
        return 2
    if retry_rows:
        schedule_media_retry()

    print(json.dumps({"sent": result["sent"], "unknown": result["unknown"],
                      "failed": result["failed"], "skipped": skipped,
                      "ack_sent": result["ack_sent"],
                      "ack_failed": result["ack_failed"],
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
