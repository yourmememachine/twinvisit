#!/usr/bin/env bash
# /opt/twinvisit/deploy/watchdog.sh - restarts a hung (not just dead) app,
# and a wrong-environment app: a log-mode test server holding the live
# port answers health fine while account codes go to a log, not email
# (2026-12-28). Health must report the real mail mode, not just ok.
for _ in 1 2 3; do
  h=$(curl -fsS -m 10 http://127.0.0.1:8000/health 2>/dev/null) || { sleep 10; continue; }
  case "$h" in
    *'"mail":"log"'*|*'"mail":"capture"'*|*'"mail":"unconfigured"'*)
      logger -t twinvisit "live port in non-delivery mail mode, restarting"
      systemctl restart twinvisit
      exit 0
      ;;
    *)
      exit 0
      ;;
  esac
done
logger -t twinvisit "health failed 3 times, restarting"
systemctl restart twinvisit
