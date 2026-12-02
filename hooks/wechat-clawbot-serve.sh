#!/usr/bin/env bash
# Watchdog for the WeChat ClawBot bridge serve loop.
# Wakes Muse only when serve is dead while the bridge is logged in.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

BRIDGE_DIR="$HOME/workspace/wechat-clawbot-bridge"

if [[ ! -f "$BRIDGE_DIR/auth.json" ]]; then
  silent "bridge not logged in, nothing to supervise" '{"serve":"not-logged-in"}'
fi

if pgrep -f "bridge.py serve$" >/dev/null 2>&1; then
  silent "serve running" '{"serve":"running"}'
fi

# Serve is dead. Don't spam: re-wake at most every 10 minutes.
state="$(hook_state_get)"
last_ts="$(printf '%s' "$state" | jq -r '.last_ts // 0')"
now="$(date +%s)"
if (( now - last_ts < 600 )); then
  silent "serve dead, already woken recently" '{"serve":"dead"}'
fi

hook_state_set "$(jq -cn --argjson ts "$now" '{last_ts:$ts}')"
wake "wechat bridge serve is dead" '{"serve":"dead"}'
