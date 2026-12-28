#!/usr/bin/env bash
# TwinVisit supervisor: health-check uvicorn + edge-forwarder + cloudflared,
# relaunch any dead piece in order. Idempotent; safe to run every 2 minutes.
#
# Install (cron binary is absent on this VM; systemd timer is the scheduler):
#   cp hidden_files/twinvisit-supervisor.{service,timer} /etc/systemd/system/
#   systemctl daemon-reload && systemctl enable --now twinvisit-supervisor.timer twinvisit-supervisor.service
# NOTE: /etc units do not survive VM replacement; this script + unit files live
# in the workspace, so re-running the two lines above restores supervision.
set -u
# Hard bound on the whole run: a hung supervisor must never hold the lock
# forever (2026-12-20 outage: stuck holder blocked every run, site stayed 530).
if [ -z "${TV_SUP_BOUNDED:-}" ]; then
  TV_SUP_BOUNDED=1 exec timeout -k 10 120 "$0" "$@"
fi
export HOME=/home/hatch
APP="$HOME/workspace/clonemelive"
LOG="$APP/hidden_files/supervisor.log"
mkdir -p "$APP/hidden_files"
ts() { date '+%Y-%m-%d %H:%M:%S %Z'; }
say() { echo "[$(ts)] $*" >> "$LOG"; }

# Single instance only, with stale-holder detection: a holder older than 90s
# (or with a dead/missing pid record) is killed and the lock broken, logged.
HOLDER="$APP/hidden_files/.supervisor.holder"
exec 9>"$APP/hidden_files/.supervisor.lock"
if ! flock -n 9; then
  read -r hpid hepoch < "$HOLDER" 2>/dev/null || { hpid=""; hepoch=0; }
  now=$(date +%s); age=$((now - ${hepoch:-0}))
  if [ -n "${hpid:-}" ] && kill -0 "$hpid" 2>/dev/null && [ "$age" -le 90 ]; then
    say "skip: supervisor pid $hpid running (${age}s)"; exit 0
  fi
  say "STALE LOCK: holder pid=${hpid:-unknown} age=${age}s; breaking lock"
  if [ -n "${hpid:-}" ] && kill -0 "$hpid" 2>/dev/null; then
    pkill -9 -P "$hpid" 2>/dev/null; kill -9 "$hpid" 2>/dev/null
  fi
  # Any other process still holding the lock fd is hung too; kill by fd scan.
  for proc in /proc/[0-9]*; do
    [ "$proc" = "/proc/$$" ] && continue
    if ls -l "$proc/fd" 2>/dev/null | grep -q '.supervisor.lock'; then
      say "killing lock-fd holder ${proc#/proc/}"; kill -9 "${proc#/proc/}" 2>/dev/null
    fi
  done
  flock -w 10 9 || { say "ERROR: lock still held after stale break"; exit 1; }
  say "stale lock broken, proceeding"
fi
echo "$$ $(date +%s)" > "$HOLDER"
trap 'rm -f "$HOLDER"' EXIT

# Proxy env (edge-forwarder needs credentialed https_proxy; systemd/cron
# don't inherit it, and /etc/profile.d/hatch-egress.sh has NO credentials
# -> proxy.username None crash, 2026-12-21 outage). Runtime cron refreshes
# hidden_files/proxy.env (0600) from the agent env; prefer it always.
if [ -f "$APP/hidden_files/proxy.env" ]; then
  # shellcheck disable=SC1091
  . "$APP/hidden_files/proxy.env"
elif [ -z "${https_proxy:-}" ] && [ -f /etc/profile.d/hatch-egress.sh ]; then
  # shellcheck disable=SC1091
  . /etc/profile.d/hatch-egress.sh
fi
export https_proxy http_proxy HTTPS_PROXY HTTP_PROXY 2>/dev/null || true
export no_proxy="${no_proxy:-localhost,127.0.0.1}" NO_PROXY="${NO_PROXY:-localhost,127.0.0.1}"

# --noproxy: localhost must never go via egress proxy (proxy.env sets
# https_proxy without NO_PROXY -> local health false-FAIL -> uvicorn
# restart loop, 2026-12-21).
local_ok() { curl -sf --noproxy '*' --connect-timeout 3 -m 5 http://127.0.0.1:8000/health 2>/dev/null | grep -q '"ok":true'; }
local_ok_retry() { local i; for i in 1 2 3; do local_ok && return 0; sleep 2; done; return 1; }
tunnel_ok() { curl -sf --connect-timeout 5 -m 15 https://twinvisit.com/health 2>/dev/null | grep -q '"ok":true'; }
# Per-component restart backoff (separate failure domains, 2026-12-21):
# never restart a live process for another domain's failure, never bounce
# all; a restart of one component at most once per backoff window.
STATE="$APP/hidden_files/.supervisor-state"; mkdir -p "$STATE"
backoff_ok() { # name seconds
  local f="$STATE/$1.last" last=0 now; now=$(date +%s)
  [ -f "$f" ] && last=$(cat "$f" 2>/dev/null || echo 0)
  [ $((now-last)) -ge "$2" ]
}
mark_restart() { date +%s > "$STATE/$1.last"; }
# Exact-argv process scan. pgrep -f matches agent shell command lines that
# merely mention the pattern (false-alive), and ss -p / /proc/<pid>/fd are
# permission-blind for non-dumpable processes started outside systemd
# (2026-12-28: log-mode server held :8000, supervisor saw no pid, declared
# uvicorn dead every minute and spawned API duplicates that could not bind).
# /proc/<pid>/cmdline stays readable, so match whole argv tokens there.
argv_pids() { # token... -> pids whose argv contains every token (exact or /suffix)
  python3 - "$@" <<'PYEOF'
import os, sys
want = sys.argv[1:]
me = str(os.getpid())
for pid in os.listdir('/proc'):
    if not pid.isdigit() or pid == me:
        continue
    try:
        raw = open(f'/proc/{pid}/cmdline', 'rb').read()
    except OSError:
        continue
    argv = [a.decode('utf-8', 'replace') for a in raw.split(b'\0') if a]
    if argv and all(any(a == w or a.endswith('/' + w) for a in argv) for w in want):
        print(pid)
PYEOF
}
running() { [ -n "$(argv_pids $1)" ]; } # $1 word-splits into argv tokens
kill_argv() { local pid; for pid in $(argv_pids $1); do kill "$pid" 2>/dev/null; done; }
port_open() { timeout 2 bash -c "exec 3<>/dev/tcp/127.0.0.1/$1" 2>/dev/null; }

start_uvicorn() {
  local i
  for i in $(seq 1 10); do port8000_listening || break; sleep 1; done
  if port8000_listening; then
    say "ERROR: :8000 still occupied (pid=$(port8000_pid)); not spawning a duplicate"
    return 1
  fi
  say "starting uvicorn"
  ln -sf "$APP/hidden_files/test-server.log" /tmp/twinvisit-server.log 2>/dev/null || true
  cd "$APP" && set -a && . "$APP/hidden_files/mail.env" && [ -f "$APP/hidden_files/brain.env" ] && . "$APP/hidden_files/brain.env"; [ -f "$APP/hidden_files/push.env" ] && . "$APP/hidden_files/push.env"; set +a && export https_proxy http_proxy HTTPS_PROXY HTTP_PROXY no_proxy NO_PROXY 2>/dev/null; setsid nohup env https_proxy="${https_proxy:-}" http_proxy="${http_proxy:-}" HTTPS_PROXY="${HTTPS_PROXY:-}" HTTP_PROXY="${HTTP_PROXY:-}" no_proxy="${no_proxy:-localhost,127.0.0.1}" TWINVISIT_MAIL_MODE=api TWINVISIT_CLONE_FAST=1 TWINVISIT_LOCAL_BRAIN=1 TWINVISIT_TRUST_PROXY=1 GEMINI_API_KEY="${GEMINI_API_KEY:-}" GOOGLE_API_KEY="${GOOGLE_API_KEY:-}" \
    .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-proxy-headers \
    >> "$APP/hidden_files/test-server.log" 2>&1 < /dev/null 9>&- &
  for _ in $(seq 1 30); do
    if curl -sf --noproxy '*' --connect-timeout 3 -m 5 http://127.0.0.1:8000/health 2>/dev/null | grep -q '"mail":"api"'; then
      say "uvicorn healthy (mail api)"; return 0
    fi
    sleep 1
  done
  say "ERROR: uvicorn did not become healthy with mail api in 30s"; return 1
}
start_forwarder() {
  say "starting edge-forwarder"
  setsid nohup python3 "$HOME/workspace/bin/edge-forwarder.py" \
    >> "$APP/hidden_files/edge-forwarder.log" 2>&1 < /dev/null 9>&- &
  for _ in $(seq 1 10); do
    if port_open 7844 && port_open 7845; then say "edge-forwarder listening 7844/7845"; return 0; fi
    sleep 1
  done
  say "ERROR: edge-forwarder ports not listening in 10s"; return 1
}
start_cloudflared() {
  say "starting cloudflared"
  setsid nohup "$HOME/workspace/bin/cloudflared" tunnel \
    --config "$HOME/.cloudflared/config.yml" --no-autoupdate --no-prechecks \
    --edge 127.0.0.1:7844 --edge 127.0.0.1:7845 run twinvisit \
    >> "$APP/hidden_files/cloudflared.log" 2>&1 < /dev/null 9>&- &
  sleep 3
  running "cloudflared tunnel" && say "cloudflared running" || say "ERROR: cloudflared exited immediately"
}

actions=0
# Separate failure domains (2026-12-21, tunnel 1033 flap): each component
# is restarted ONLY if its own process is dead (uvicorn also: sustained
# local-health failure, or readable env definitively wrong). Tunnel/public
# failure NEVER restarts uvicorn and NEVER bounces forwarder+cloudflared;
# cloudflared retries edge connections itself.
# 1. uvicorn domain
port8000_listening() { ss -tln 2>/dev/null | grep -qE ':8000[[:space:]]'; }
port8000_pid() {
  local pid
  pid=$(ss -tlnp 2>/dev/null | awk '/:8000[[:space:]]/ { if (match($0,/pid=[0-9]+/)) { print substr($0,RSTART+4,RLENGTH-4); exit } }')
  # Fallback: exact argv of the live server (see argv_pids note). Only
  # trusted while something is actually listening on :8000.
  if [ -z "$pid" ] && port8000_listening; then
    pid=$(argv_pids "uvicorn" "app.main:app" "--port" "8000" | head -1)
  fi
  echo "$pid"
}
uvicorn_env_state() { # ok | wrong | unknown -- ONLY the process serving :8000
  # (2026-12-28: any-pid check let a log-mode test server hold :8000 for an
  # hour because some other uvicorn had the right env; OTP mail silently
  # went to log. The live port's own process is the only one that counts.)
  local pid env
  pid=$(port8000_pid)
  [ -n "$pid" ] || { echo unknown; return; }
  env=$(tr '\0' '\n' < "/proc/$pid/environ" 2>/dev/null) || { echo unknown; return; }
  [ -n "$env" ] || { echo unknown; return; }
  if echo "$env" | grep -qx 'TWINVISIT_MAIL_MODE=api' && echo "$env" | grep -qx 'TWINVISIT_CLONE_FAST=1' && echo "$env" | grep -qx 'TWINVISIT_LOCAL_BRAIN=1' && echo "$env" | grep -qx 'TWINVISIT_TRUST_PROXY=1'; then
    echo ok
  else
    echo wrong
  fi
}
health_mail_state() { # api | other | unknown, from the live health payload
  local h
  h=$(curl -sf --noproxy '*' --connect-timeout 3 -m 5 http://127.0.0.1:8000/health 2>/dev/null) || { echo unknown; return; }
  case "$h" in
    *'"mail":"api"'*) echo api ;;
    *'"mail":'*) echo other ;;
    *) echo unknown ;;
  esac
}
stop_port8000() { # kill only the :8000 listener, never pkill by pattern
  local pid i
  pid=$(port8000_pid)
  [ -n "$pid" ] || return 0
  say "stopping :8000 listener pid $pid"
  kill "$pid" 2>/dev/null
  for i in 1 2 3 4 5; do port8000_listening || return 0; sleep 1; done
  kill -9 "$pid" 2>/dev/null
  for i in 1 2 3 4 5; do port8000_listening || return 0; sleep 1; done
  say "ERROR: :8000 still occupied after kill of pid $pid"
}
if ! port8000_listening; then
  if backoff_ok uvicorn 60; then
    say "uvicorn not listening on :8000; starting (its domain only)"
    mark_restart uvicorn; start_uvicorn; actions=$((actions+1))
  else say "uvicorn dead but in backoff; waiting"; fi
elif ! local_ok_retry; then
  # Live process, health failing: count sustained failures across runs;
  # restart only after 3 consecutive failed passes, with backoff.
  f="$STATE/uvicorn.healthfail"; n=$(( $(cat "$f" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$f"
  say "uvicorn alive but local health FAIL (sustained $n/3); not restarting yet"
  if [ "$n" -ge 3 ] && backoff_ok uvicorn 180; then
    say "uvicorn sustained health failure; restarting uvicorn only"
    echo 0 > "$f"; mark_restart uvicorn
    stop_port8000; start_uvicorn; actions=$((actions+1))
  fi
else
  echo 0 > "$STATE/uvicorn.healthfail"
  # Wrong-env live server (e.g. log-mode test server on :8000) is corrected
  # on health mail field OR port-process env, whichever proves it; short
  # backoff so OTP mail is never silently log-only for more than ~2 min.
  if { [ "$(health_mail_state)" = other ] || [ "$(uvicorn_env_state)" = wrong ]; } && backoff_ok uvicorn-wrongenv 60; then
    say "uvicorn healthy but wrong env/mail mode on :8000 (pid=$(port8000_pid) mail=$(health_mail_state) env=$(uvicorn_env_state)); restarting uvicorn only"
    mark_restart uvicorn-wrongenv; mark_restart uvicorn
    stop_port8000; start_uvicorn; actions=$((actions+1))
  fi
fi
# 2. edge-forwarder domain: start only if dead / ports closed. A live
# forwarder whose proxy token expired logs 407s; restart ONLY forwarder
# (cloudflared reconnects itself), at most once per 180s, so a fresh
# proxy.env from the runtime cron can take effect.
if ! running "edge-forwarder.py" || ! port_open 7844 || ! port_open 7845; then
  if backoff_ok forwarder 60; then
    say "edge-forwarder dead/ports closed; starting forwarder only"
    mark_restart forwarder
    kill_argv "edge-forwarder.py"; sleep 1
    start_forwarder; actions=$((actions+1))
  else say "edge-forwarder down but in backoff; waiting"; fi
elif awk '/^listening/{s=""} /407 Proxy Authentication/{s="407"} /-> 200, relaying/{s="200"} END{exit !(s=="407")}' "$APP/hidden_files/edge-forwarder.log" 2>/dev/null; then
  # Only act if the most recent CONNECT outcome since the forwarder last
  # started is a 407 (old 407s before a successful restart must not kill a
  # healthy forwarder; 2026-12-22 outage) AND tunnel is actually down.
  if ! tunnel_ok && backoff_ok forwarder 180; then
    say "edge-forwarder 407 (proxy token expired) + tunnel down; restarting forwarder only"
    mark_restart forwarder
    kill_argv "edge-forwarder.py"; sleep 1
    start_forwarder; actions=$((actions+1))
  fi
fi
# 3. cloudflared domain: start only if dead. Never bounce a live one.
if ! running "cloudflared tunnel"; then
  if backoff_ok cloudflared 60; then
    say "cloudflared dead; starting cloudflared only"
    mark_restart cloudflared; start_cloudflared; actions=$((actions+1))
  else say "cloudflared dead but in backoff; waiting"; fi
fi
# 4. tunnel end-to-end: observe only. Public failure with all processes
# alive = edge/proxy domain; cloudflared retries, runtime cron refreshes
# proxy token. Bouncing here caused the 2026-12-21 flap.
if local_ok && tunnel_ok; then
  say "ok local+tunnel healthy (actions=$actions)"
else
  say "UNHEALTHY after pass: local=$(local_ok && echo ok || echo FAIL) tunnel=$(tunnel_ok && echo ok || echo FAIL) actions=$actions (no bounce; per-domain backoff)"
fi
