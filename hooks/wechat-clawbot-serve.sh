#!/usr/bin/env bash
# Watchdog for the WeChat ClawBot bridge serve loop.
# Wakes Muse only when serve is dead or wedged while the bridge is logged in.
# Replaces the 1-minute cron (wechat-serve-watchdog, removed 2026-12-06):
# the cron woke a full agent 1440 times a day just to ask "is serve up?",
# this script is cheap bash polling and only wakes an agent when something
# is actually wrong.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

BRIDGE_DIR="$HOME/workspace/wechat-clawbot-bridge"
# Heartbeats land about every 76 s; poll runs every 120 s, so allow 180 s
# before calling a heartbeat stale (the old cron used 120 s with 60 s polls).
STALE_SECS=180

if [[ ! -f "$BRIDGE_DIR/auth.json" ]]; then
  silent "bridge not logged in, nothing to supervise" '{"serve":"not-logged-in"}'
fi

serve_pid="$(pgrep -f "bridge.py serve$" 2>/dev/null | head -n 1 || true)"

status="dead"
if [[ -n "${serve_pid:-}" ]]; then
  status="wedged"
  last_hb="$(grep -h "heartbeat pid=$serve_pid" "$BRIDGE_DIR/serve.log" 2>/dev/null | tail -n 1 || true)"
  if [[ -n "${last_hb:-}" ]]; then
    hb_ts="$(printf '%s' "$last_hb" | cut -c1-19)"
    hb_epoch="$(date -d "$hb_ts" +%s 2>/dev/null || echo 0)"
    now="$(date +%s)"
    if (( now - hb_epoch < STALE_SECS )); then
      silent "serve running, heartbeat fresh" "$(jq -cn --argjson pid "$serve_pid" '{serve:"running",pid:$pid}')"
    fi
  fi
fi

# Serve is dead or wedged. Don't spam: re-wake at most every 180 s.
state="$(hook_state_get)"
last_ts="$(printf '%s' "$state" | jq -r '.last_ts // 0')"
now="$(date +%s)"
if (( now - last_ts < 180 )); then
  silent "serve down, already woken recently" "$(jq -cn --arg s "$status" '{serve:$s}')"
fi

hook_state_set "$(jq -cn --argjson ts "$now" '{last_ts:$ts}')"
wake "wechat bridge serve is $status" "$(jq -cn --arg s "$status" --argjson pid "${serve_pid:-0}" '{serve:$s,pid:$pid}')"
