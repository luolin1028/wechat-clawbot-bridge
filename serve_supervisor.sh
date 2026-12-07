#!/usr/bin/env bash
# Local supervisor for the WeChat ClawBot bridge serve loop.
#
# Why this exists: serve dies silently a few times a day. Most deaths are
# whole-machine replacements (boot_id changes) -- no in-machine supervisor
# can survive those. But some are same-machine SIGKILLs with no traceback
# (2026-12-07: pid 2151 ~05:00 and pid 1888 ~09:40, both 1-3 min after
# starting, no signal line, no FATAL, no watchdog kill order, no OOM
# record visible from inside the cell), and the hook + worker restart
# takes 1-4 min each time. This loop restarts serve within seconds of
# ANY in-machine death and records a forensic snapshot (free memory,
# pressure, top processes) at each death, so the next one leaves evidence.
# The 120 s watchdog hook stays as the second layer: it covers a wedged
# serve (alive but not heartbeating), a dead supervisor, and the
# machine-replacement case (a new machine has no supervisor until a
# worker starts one).
#
# Safety:
# - Never starts a second serve: if one is already running (started by a
#   worker or an earlier supervisor), it waits for that one to exit first.
#   The serve lock is a second layer under this check.
# - Single instance via flock on .supervisor.lock.
# - If the child lives < 30 s, wait 30 s before restarting, so a
#   persistent startup failure (e.g. bad auth) cannot hot-loop.
# - The child is started with setsid, so it survives this supervisor
#   dying; a later supervisor finds it via pgrep and waits for it.
# - Deliberate stop (deploy): kill THIS supervisor's PID with SIGTERM.
#   The trap forwards SIGTERM to the child, which drains (up to one 70 s
#   poll) and exits; then deploy, then start the supervisor again.
#   Never start `bridge.py serve` directly while the supervisor runs.
set -u
export TZ=UTC
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG_FILE="$DIR/supervisor.log"
LOCK_FILE="$DIR/.supervisor.lock"
SERVE_PATTERN="${SUPERVISOR_PATTERN:-bridge.py serve$}"
SERVE_CMD="${SUPERVISOR_CMD:-python3 bridge.py serve}"

log() {
    printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >> "$LOG_FILE"
}

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    log "another supervisor already holds $LOCK_FILE; exiting"
    exit 0
fi

serve_running() { pgrep -f "$SERVE_PATTERN" >/dev/null 2>&1; }

log "supervisor starting; pid=$$ pattern=$SERVE_PATTERN"

# Forward SIGTERM/SIGINT to the child so a deliberate stop is clean.
CHILD=""
trap 'log "supervisor got signal; stopping child ${CHILD:-none}"; [ -n "$CHILD" ] && kill -TERM "$CHILD" 2>/dev/null; exit 0' TERM INT

while true; do
    # A serve started by a worker (or a previous supervisor) is already
    # running: do not start a second one, just wait for it to exit.
    while serve_running; do
        sleep 2
    done
    start_ts=$(date +%s)
    log "starting serve: $SERVE_CMD"
    # Word-splitting $SERVE_CMD is intended: it is "python3 bridge.py serve"
    # (or the SUPERVISOR_CMD test override).
    # shellcheck disable=SC2086
    setsid $SERVE_CMD >> "$DIR/serve.log" 2>&1 < /dev/null &
    CHILD=$!
    log "serve started pid=$CHILD"
    wait "$CHILD"
    code=$?
    lived=$(( $(date +%s) - start_ts ))
    # Forensic snapshot: the death left no traceback, so record the
    # machine state at the moment serve vanished.
    mem_line="$(free -m 2>/dev/null | awk '/^Mem:/ {print "mem total="$2" used="$3" free="$4" avail="$7}' || echo "mem n/a")"
    pressure="$(cat /proc/pressure/memory 2>/dev/null | head -n 1 || echo "pressure n/a")"
    top_procs="$(ps -eo pid,rss,comm --sort=-rss 2>/dev/null | head -n 4 | tr '\n' ';' || echo "ps n/a")"
    log "serve pid=$CHILD exited code=$code lived=${lived}s; $mem_line; $pressure; top: $top_procs"
    CHILD=""
    if [ "$lived" -lt 30 ]; then
        log "child lived <30s; backing off 30s before restart"
        sleep 30
    else
        sleep 2
    fi
done
