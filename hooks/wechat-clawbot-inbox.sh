#!/usr/bin/env bash
# Wake Muse when the WeChat ClawBot bridge has unprocessed inbound messages.
# Read-only: only the worker marks messages processed (processed.json)
# or in-progress (processing.json).
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

BRIDGE_DIR="$HOME/workspace/wechat-clawbot-bridge"
INBOX="$BRIDGE_DIR/inbox.jsonl"
PROCESSED="$BRIDGE_DIR/processed.json"

if [[ ! -f "$INBOX" ]]; then
  silent "no inbox file yet" '{"count":0}'
fi

processed_ids='[]'
if [[ -f "$PROCESSED" ]]; then
  processed_ids="$(jq -c 'select(type=="array")' "$PROCESSED" 2>/dev/null || echo '[]')"
fi

# Messages a worker is already composing a reply for. Fresh entries
# count as handled so the hook does not wake a second worker for the
# same message; stale entries mean the worker died. Stale is 120 s,
# not 300: a live worker answers a text message within ~60 s (slowest
# legit round seen was 95 s, a media round), so a task untouched for
# 2 minutes means the worker is dead or cut off. A second worker
# composing the same message costs only tokens — send_replies.py
# dedupes by message id, so it can never double-send. (2026-12-01
# 14:47: a linger worker marked a message in-progress at 14:47:52
# and then never replied; with a 300 s window the hook stayed silent
# and the message sat unanswered for 5 minutes.)
# One shared number for every component (bridge_config.json): the worker
# refreshes its own in-progress mark every worker_touch_secs, so the window
# only has to outlast that plus the longest single blocking tool call.
STALE_SECS=240
if [[ -f "$BRIDGE_DIR/bridge_config.json" ]]; then
  cfg_stale="$(jq -r '.stale_secs // 240' "$BRIDGE_DIR/bridge_config.json" 2>/dev/null || echo 240)"
  if [[ "$cfg_stale" =~ ^[0-9]+$ ]] && (( cfg_stale > 0 )); then
    STALE_SECS="$cfg_stale"
  fi
fi

processing_ids='[]'
if [[ -f "$BRIDGE_DIR/processing.json" ]]; then
  now_proc="$(date +%s)"
  processing_ids="$(jq -c --argjson now "$now_proc" --argjson stale "$STALE_SECS" '
    [ to_entries[] | select(.value > ($now - $stale)) | .key ]
  ' "$BRIDGE_DIR/processing.json" 2>/dev/null || echo '[]')"
fi

unprocessed="$(jq -c -s --argjson done "$processed_ids" --argjson proc "$processing_ids" '
  [ .[] | select(.message_id? != null) | .message_id ]
  | unique | map(select(. as $id | (($done | index($id)) == null) and (($proc | index($id)) == null)))
' "$INBOX" 2>/dev/null || echo '[]')"
if ! printf '%s' "$unprocessed" | jq -e . >/dev/null 2>&1; then
  log "inbox parse failed, staying silent" '{"file":"inbox.jsonl"}'
  silent "inbox parse failed" '{"count":0}'
fi

count="$(printf '%s' "$unprocessed" | jq -r 'length')"
if [[ "$count" == "0" ]]; then
  silent "no new wechat messages" '{"count":0}'
fi

# A stale id means the worker died: wake the rescue worker right away
# instead of waiting out the old 600 s throttle (which blocked rescue for
# up to 10 minutes; the 120 s/600 s contradiction noted in README).
# prepare_reply.py refreshes the in-progress mark before the wake, so a
# healthy rescue is followed by one stale window of silence (ids that are fresh in
# processing.json are already excluded from "unprocessed" above). The
# STALE_SECS floor below is only a safety net for a failing prepare: never
# wake twice for the same unchanged set within one stale window.
state="$(hook_state_get)"
last_ids="$(printf '%s' "$state" | jq -c '.last_ids // []')"
last_ts="$(printf '%s' "$state" | jq -r '.last_ts // 0')"
now="$(date +%s)"
if [[ "$unprocessed" == "$last_ids" ]] && (( now - last_ts < STALE_SECS )); then
  silent "already woken for these messages" "{\"count\":$count}"
fi

# Prepare the reply task with a script (mechanical: set-difference +
# in-progress marks) so the worker only reads to_reply.json and composes.
# Capture its "added" list so genuinely new messages get an immediate ack.
prep_out=""
if ! prep_out="$(python3 "$BRIDGE_DIR/prepare_reply.py" 2>/dev/null)"; then
  log "prepare_reply failed" '{}'
  prep_out=""
fi
# The "已收到指令" ack used to be written here, which made it wait for the
# next 5 s hook tick (measured ~8 s end to end on the live box). It is now
# enqueued by bridge.py serve the moment the message is appended to
# inbox.jsonl (see enqueue_ack / trigger_sender), so prepare_reply.py's
# "added" list is no longer needed for the ack. The hook only wakes the
# worker; send_replies.py still owns every actual send, and acked.json
# still dedupes acks across runs and restarts.

# Typing indicator DISABLED 2026-12-01 14:54 per user request: the user
# never saw it on their side, and the 14:39 foreground call coincided
# with a 44 s round. Re-enable only if the user asks.
# to_id="$(jq -r '.[0].from_user_id // empty' "$BRIDGE_DIR/to_reply.json" 2>/dev/null || true)"
# to_ctx="$(jq -r '.[0].context_token // empty' "$BRIDGE_DIR/to_reply.json" 2>/dev/null || true)"
# if [[ -n "${to_id:-}" && -n "${to_ctx:-}" ]]; then
#   (python3 "$BRIDGE_DIR/bridge.py" typing --to "$to_id" --context "$to_ctx" start >/dev/null 2>&1 &)
# fi

# Best-effort wake timestamp. The worker's first action appends a matching
# "started" event via mark_worker_started.py; the gap is runtime launch cost.
jq -cn --argjson ids "$unprocessed" --argjson ts "$now"   '{event:"wake",message_ids:$ids,ts:$ts}' >> "$BRIDGE_DIR/worker_times.jsonl" 2>/dev/null || true

hook_state_set "$(jq -cn --argjson ids "$unprocessed" --argjson ts "$now" '{last_ids:$ids,last_ts:$ts}')"
wake "new wechat messages" "$(jq -cn --argjson ids "$unprocessed" --argjson n "$count" '{count:$n,message_ids:$ids}')"
