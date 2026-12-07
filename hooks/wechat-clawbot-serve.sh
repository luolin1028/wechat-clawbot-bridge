#!/usr/bin/env bash
# Watchdog for the WeChat ClawBot bridge serve loop.
# Wakes Muse only when serve is dead or wedged while the bridge is logged in.
# Replaces the 1-minute cron (wechat-serve-watchdog, removed 2026-12-06):
# the cron woke a full agent 1440 times a day just to ask "is serve up?",
# this script is cheap bash polling and only wakes an agent when something
# is actually wrong.
set -euo pipefail
# serve.log timestamps are UTC (serve is started with TZ=UTC); parse them
# in UTC too, or the heartbeat age is off by the local offset.
export TZ=UTC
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
    # A timestamp in the future can only mean the line was written in local
    # time while this script parses UTC. Calling that "fresh" would blind the
    # watchdog until the next restart, so fail closed and say why: the
    # restart then writes UTC and the mismatch heals itself.
    if (( hb_epoch > now + 120 )); then
      log "heartbeat timestamp is in the future (TZ mismatch?); treating as stale" '{}'
    elif (( now - hb_epoch < STALE_SECS )); then
      silent "serve running, heartbeat fresh" "$(jq -cn --argjson pid "$serve_pid" '{serve:"running",pid:$pid}')"
    fi
  else
    # No heartbeat for this pid yet: a fresh serve takes ~76 s to write
    # its first heartbeat. Do not call it wedged before then, or the
    # watchdog wakes a worker that kills a healthy just-started serve
    # (this bit pid 6227 on 2026-12-06).
    start_line="$(grep -h "serve starting; pid=$serve_pid" "$BRIDGE_DIR/serve.log" 2>/dev/null | tail -n 1 || true)"
    if [[ -n "${start_line:-}" ]]; then
      start_ts="$(printf '%s' "$start_line" | cut -c1-19)"
      start_epoch="$(date -d "$start_ts" +%s 2>/dev/null || echo 0)"
      now="$(date +%s)"
      if (( start_epoch > now + 120 )); then
        log "serve start timestamp is in the future (TZ mismatch?)" '{}'
      elif (( now - start_epoch < STALE_SECS )); then
        silent "serve starting, no heartbeat yet" "$(jq -cn --argjson pid "$serve_pid" '{serve:"starting",pid:$pid}')"
      fi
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

# Boot identity: tells a machine replacement apart from a same-machine kill.
# bridge.py logs boot_id on every "serve starting" line; compare the dead
# serve's boot id with the current one. null when either side is unknown
# (e.g. the dead serve started before boot_id logging existed).
cur_boot="$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)"
last_boot="$(grep -h "serve starting" "$BRIDGE_DIR/serve.log" 2>/dev/null | tail -n 1 | grep -o 'boot_id=[0-9a-f-]*' | cut -d= -f2 || true)"
boot_changed_json=null
if [[ -n "${last_boot:-}" && "$cur_boot" != "unknown" ]]; then
  if [[ "$cur_boot" == "$last_boot" ]]; then boot_changed_json=false; else boot_changed_json=true; fi
fi

wake "wechat bridge serve is $status" "$(jq -cn --arg s "$status" --argjson pid "${serve_pid:-0}" --argjson bc "$boot_changed_json" '{serve:$s,pid:$pid,boot_changed:$bc}')"
