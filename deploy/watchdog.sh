#!/usr/bin/env bash
# /opt/twinvisit/deploy/watchdog.sh - restarts a hung (not just dead) app.
for _ in 1 2 3; do
  curl -fsS -m 10 http://127.0.0.1:8000/health >/dev/null && exit 0
  sleep 10
done
logger -t twinvisit "health failed 3 times, restarting"
systemctl restart twinvisit
