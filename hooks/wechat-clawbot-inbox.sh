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
processing_ids='[]'
if [[ -f "$BRIDGE_DIR/processing.json" ]]; then
  now_proc="$(date +%s)"
  processing_ids="$(jq -c --argjson now "$now_proc" '
    [ to_entries[] | select(.value > ($now - 120)) | .key ]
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

# Don't re-wake for the same set within 10 minutes; the worker is on it.
state="$(hook_state_get)"
last_ids="$(printf '%s' "$state" | jq -c '.last_ids // []')"
last_ts="$(printf '%s' "$state" | jq -r '.last_ts // 0')"
now="$(date +%s)"
if [[ "$unprocessed" == "$last_ids" ]] && (( now - last_ts < 600 )); then
  silent "already woken for these messages" "{\"count\":$count}"
fi

# Prepare the reply task with a script (mechanical: set-difference +
# in-progress marks) so the worker only reads to_reply.json and composes.
python3 "$BRIDGE_DIR/prepare_reply.py" >/dev/null 2>&1 || log "prepare_reply failed" '{}'

# Typing indicator DISABLED 2026-12-01 14:54 per user request: the user
# never saw it on their side, and the 14:39 foreground call coincided
# with a 44 s round. Re-enable only if the user asks.
# to_id="$(jq -r '.[0].from_user_id // empty' "$BRIDGE_DIR/to_reply.json" 2>/dev/null || true)"
# to_ctx="$(jq -r '.[0].context_token // empty' "$BRIDGE_DIR/to_reply.json" 2>/dev/null || true)"
# if [[ -n "${to_id:-}" && -n "${to_ctx:-}" ]]; then
#   (python3 "$BRIDGE_DIR/bridge.py" typing --to "$to_id" --context "$to_ctx" start >/dev/null 2>&1 &)
# fi

hook_state_set "$(jq -cn --argjson ids "$unprocessed" --argjson ts "$now" '{last_ids:$ids,last_ts:$ts}')"
wake "new wechat messages" "$(jq -cn --argjson ids "$unprocessed" --argjson n "$count" '{count:$n,message_ids:$ids}')"
