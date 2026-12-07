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
# same message; stale entries mean the worker died. Stale is 120 s
# (bridge_config.json stale_secs, the same number prepare_reply.py
# reads). A live worker refreshes its own in-progress mark every
# worker_touch_secs (60 s), so 120 s untouched means it stopped
# touching and is dead or cut off — even a slow legitimate round
# (148 s started-to-sent seen 2026-12-06) keeps touching while alive,
# so it is not mistaken for dead. A second worker composing the same
# message costs only tokens — send_replies.py dedupes by message id,
# so it can never double-send. (2026-12-01 14:47: a linger worker
# marked a message in-progress at 14:47:52 and then never replied;
# with a 300 s window the hook stayed silent and the message sat
# unanswered for 5 minutes. 2026-12-06: 240 s was still too long — a
# dead linger worker hid a message for 7 minutes before rescue.)
# One shared number for every component (bridge_config.json): the worker
# refreshes its own in-progress mark every worker_touch_secs, so the window
# only has to outlast that plus the longest single blocking tool call.
STALE_SECS=120
if [[ -f "$BRIDGE_DIR/bridge_config.json" ]]; then
  cfg_stale="$(jq -r '.stale_secs // 120' "$BRIDGE_DIR/bridge_config.json" 2>/dev/null || echo 120)"
  if [[ "$cfg_stale" =~ ^[0-9]+$ ]] && (( cfg_stale > 0 )); then
    STALE_SECS="$cfg_stale"
  fi
fi

processing_ids='[]'
if [[ -f "$BRIDGE_DIR/processing.json" ]]; then
  now_proc="$(date +%s)"
  processing_ids="$(jq -c --argjson now "$now_proc" --argjson stale "$STALE_SECS" '
    [ to_entries[]
      | select((.value | type) == "number" and .value > ($now - $stale))
      | .key ]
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

# Linger handoff (2026-12-06 speed fix): if a worker is already lingering
# (fresh heartbeat in linger_alive.json), hand these messages to it
# instead of waking a second worker. The lingering worker picks them up
# through linger_watch.py, which sees inbox minus processed and ignores
# processing.json; prepare_reply.py below puts the messages into
# to_reply.json for it. Liveness is judged by last_touch_ts freshness
# only (within linger_heartbeat_secs): between two waits the worker is
# briefly between exec calls with no live pid, so requiring a live pid
# would miss exactly the handoff window. A stale file delays a rescue
# wake by at most linger_heartbeat_secs.
ALIVE_FILE="$BRIDGE_DIR/linger_alive.json"
HB_SECS=30
if [[ -f "$BRIDGE_DIR/bridge_config.json" ]]; then
  cfg_hb="$(jq -r '.linger_heartbeat_secs // 30' "$BRIDGE_DIR/bridge_config.json" 2>/dev/null || echo 30)"
  if [[ "$cfg_hb" =~ ^[0-9]+$ ]] && (( cfg_hb > 0 )); then
    HB_SECS="$cfg_hb"
  fi
fi
linger_alive=0
if [[ -f "$ALIVE_FILE" ]]; then
  last_touch="$(jq -r '.last_touch_ts // 0' "$ALIVE_FILE" 2>/dev/null || echo 0)"
  now_hb="$(date +%s)"
  if [[ "$last_touch" =~ ^[0-9]+$ ]] && (( now_hb - last_touch < HB_SECS )); then
    linger_alive=1
  fi
fi
# Only hand off when the task really landed in to_reply.json: the lingering
# worker reads that file, it does not read the inbox. If prepare_reply.py
# fails, staying silent would leave the message visible to nobody, so fall
# through to the wake path instead.
if [[ "$linger_alive" == "1" ]]; then
  handoff_rc=0
  python3 "$BRIDGE_DIR/prepare_reply.py" >/dev/null 2>&1 || handoff_rc=$?
  if [[ "$handoff_rc" -eq 0 ]]; then
    log "linger handoff: worker alive, handed off" "$(jq -cn --argjson n "$count" '{count:$n}')"
    silent "linger worker alive, handed off" "$(jq -cn --argjson n "$count" '{count:$n}')"
    exit 0
  fi
  if [[ "$handoff_rc" -eq 2 ]]; then
    # Corrupt state: wake nobody. prepare_reply.py already refused; the
    # message stays in the inbox until a human fixes processed.json.
    log "prepare_reply refused (corrupt state); staying silent" '{}'
    silent "state corrupt, not waking" '{"count":0}'
    exit 0
  fi
  log "prepare_reply failed (linger handoff); falling through to wake" '{}'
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
# Only the exit code matters: the ack now comes from bridge.py serve
# (enqueue_ack), so the script's "added" list is not consumed here.
prepare_rc=0
python3 "$BRIDGE_DIR/prepare_reply.py" >/dev/null 2>&1 || prepare_rc=$?
if [[ "$prepare_rc" -eq 2 ]]; then
  # prepare_reply.py exits 2 only when processed.json is corrupt. Waking a
  # worker now would make it compose against an empty view of history.
  log "prepare_reply refused (corrupt state); staying silent" '{}'
  silent "state corrupt, not waking" '{"count":0}'
  exit 0
fi
if [[ "$prepare_rc" -ne 0 ]]; then
  log "prepare_reply failed" '{}'
fi

# Do not wake on an empty task list. prepare_reply.py can leave
# to_reply.json empty when a lingering worker already processed the
# message between the unprocessed check above and now; waking then
# spawns a worker with nothing to do and wastes a generation slot
# (an empty started event was seen 2026-12-06 15:09:50). If prepare
# failed, the next poll retries it, so staying silent here is safe.
to_reply_count="$(jq -r 'length' "$BRIDGE_DIR/to_reply.json" 2>/dev/null || echo 0)"
if [[ ! "$to_reply_count" =~ ^[0-9]+$ ]] || (( to_reply_count == 0 )); then
  silent "to_reply.json empty, nothing to wake for" '{"count":0}'
fi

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
