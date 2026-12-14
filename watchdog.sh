#!/usr/bin/env bash
# watchdog.sh - restart the PATMOS-x Data Explorer (Sanic) inside tmux if it stops responding.
#
# Run it from cron once a minute (see the crontab line at the bottom).
# Every setting below can be overridden from the environment, e.g. PORT=8002 ./watchdog.sh

set -u
export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"   # cron's PATH is minimal

# ───────── CONFIG ─────────────────────────────────────
APP_DIR="${APP_DIR:-$HOME/patmosx-data-explorer}"   # folder containing patmosxDataExplorer.py
SESSION="${SESSION:-patmosx}"                       # tmux session that runs the server
PORT="${PORT:-51741}"
# A cheap endpoint that returns 200 when the app is healthy:
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:${PORT}/patmosx/access/data-visualizer/api/l3/date-range}"
START_CMD="${START_CMD:-sanic patmosxDataExplorer -r -p ${PORT} --host 0.0.0.0}"
ACTIVATE="${ACTIVATE:-}"      # e.g. 'source ~/miniconda3/etc/profile.d/conda.sh && conda activate patmosx'
MAX_FAILS="${MAX_FAILS:-3}"             # consecutive failed checks before restarting
CHECK_TIMEOUT="${CHECK_TIMEOUT:-20}"    # seconds to wait for a health response
STARTUP_GRACE="${STARTUP_GRACE:-30}"    # seconds to wait after a restart before re-checking
LOG="${LOG:-$APP_DIR/watchdog.log}"
# ──────────────────────────────────────────────────────

STATE_DIR="${XDG_RUNTIME_DIR:-/tmp}/patmosx-watchdog-$(id -u)"
FAIL_FILE="$STATE_DIR/fails"
mkdir -p "$STATE_DIR"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }

healthy() { curl -fsS --max-time "$CHECK_TIMEOUT" -o /dev/null "$HEALTH_URL" 2>/dev/null; }

port_pids() {
    if command -v lsof >/dev/null 2>&1; then
        lsof -t -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null
    else
        fuser "$PORT"/tcp 2>/dev/null
    fi
}

restart_server() {
    # 1. If the session exists, Ctrl-C the foreground process (stops the whole process group).
    if tmux has-session -t "$SESSION" 2>/dev/null; then
        # Leave copy mode (scrolled-up pane) or keystrokes won't reach the shell.
        tmux send-keys -t "$SESSION" -X cancel 2>/dev/null
        tmux send-keys -t "$SESSION" C-c; sleep 3
        tmux send-keys -t "$SESSION" C-c; sleep 2
    fi

    # 2. Anything still holding the port is hung: SIGTERM, then SIGKILL.
    local pids
    pids=$(port_pids)
    if [ -n "$pids" ]; then
        log "port $PORT still held by PID(s) $pids, sending SIGTERM"
        kill $pids 2>/dev/null; sleep 5
        pids=$(port_pids)
        if [ -n "$pids" ]; then
            log "still alive, sending SIGKILL to $pids"
            kill -9 $pids 2>/dev/null; sleep 1
        fi
    fi

    # 3. Make sure the tmux session exists, then type the start command into it.
    #    "9>&-" closes the lock file descriptor so a new tmux server doesn't inherit
    #    the lock and block every future watchdog run.
    tmux has-session -t "$SESSION" 2>/dev/null || \
        tmux new-session -d -s "$SESSION" -c "$APP_DIR" 9>&-
    sleep 1

    local cmd="cd '$APP_DIR'"
    [ -n "$ACTIVATE" ] && cmd="$cmd && $ACTIVATE"
    cmd="$cmd && $START_CMD"
    tmux send-keys -t "$SESSION" "$cmd" Enter
}

# ───────── main ────────────────────────────────────────────────────
# Only one watchdog run at a time (a restart takes a while).
exec 9>"$STATE_DIR/lock"
flock -n 9 || exit 0

if healthy; then
    rm -f "$FAIL_FILE"
    exit 0
fi

fails=$(( $(cat "$FAIL_FILE" 2>/dev/null || echo 0) + 1 ))
echo "$fails" > "$FAIL_FILE"
log "health check failed ($fails/$MAX_FAILS)"
[ "$fails" -lt "$MAX_FAILS" ] && exit 0

log "restarting server in tmux session '$SESSION'"
restart_server
rm -f "$FAIL_FILE"

sleep "$STARTUP_GRACE"
if healthy; then
    log "server is back up"
else
    log "server still not responding after restart; will retry on later runs"
fi

# ───────── install ─────────────────────────────────────────────────
#   chmod +x watchdog.sh
#   crontab -e      (as the SAME user that owns the tmux session)
#   * * * * * /full/path/to/watchdog.sh >> /full/path/to/watchdog.cron.log 2>&1