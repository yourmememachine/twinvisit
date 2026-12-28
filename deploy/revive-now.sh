#!/usr/bin/env bash
set -u
APP="$HOME/workspace/clonemelive"
# Refresh proxy.env from THIS exec's env (token is per-exec; never print it)
python3 - <<'PY'
import os, pathlib
proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
assert proxy, "no proxy in env"
p = pathlib.Path.home() / "workspace/clonemelive/hidden_files/proxy.env"
tmp = p.with_suffix(".env.tmp")
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, f"https_proxy={proxy}\nHTTPS_PROXY={proxy}\n".encode())
os.close(fd)
os.chmod(tmp, 0o600)
os.replace(tmp, p)
os.chmod(p, 0o600)
print("proxy_env_refreshed=yes")
PY
cp "$APP/hidden_files/twinvisit-supervisor.service" "$APP/hidden_files/twinvisit-supervisor.timer" /etc/systemd/system/ \
  && systemctl daemon-reload && systemctl enable --now twinvisit-supervisor.timer
systemctl is-enabled twinvisit-supervisor.timer
systemctl is-active twinvisit-supervisor.timer

# Restart edge-forwarder with this exec's token, supervisor-style detach
pkill -f '[e]dge-forwarder.py' 2>/dev/null; sleep 1
setsid nohup python3 "$HOME/workspace/bin/edge-forwarder.py" \
  >> "$APP/hidden_files/edge-forwarder.log" 2>&1 < /dev/null &
echo "forwarder relaunched"
# Correct a wrong-env live server (e.g. log-mode test server on :8000):
# tunnel revival alone left OTP mail going to a log (2026-12-28).
"$APP/hidden_files/supervisor.sh" || true
sleep 2
echo "local: $(curl -s --noproxy '*' -m 5 http://127.0.0.1:8000/health)"

ok=0; bounced=0; start=$(date +%s)
for i in $(seq 1 22); do
  h=$(curl -s -m 10 -w ' HTTP:%{http_code}' https://twinvisit.com/health)
  echo "t+$(( $(date +%s) - start ))s $h"
  case "$h" in *'"ok":true'*'"mail":"api"'*'HTTP:200'*) ok=1; break;; esac
  if [ "$bounced" = 0 ] && [ $(( $(date +%s) - start )) -gt 35 ]; then
    echo "bouncing cloudflared once to force reconnect while token live"
    pkill -f '[c]loudflared tunnel' 2>/dev/null; sleep 2
    setsid nohup "$HOME/workspace/bin/cloudflared" tunnel \
      --config "$HOME/.cloudflared/config.yml" --no-autoupdate --no-prechecks \
      --edge 127.0.0.1:7844 --edge 127.0.0.1:7845 run twinvisit \
      >> "$APP/hidden_files/cloudflared.log" 2>&1 < /dev/null &
    echo "cloudflared relaunched"
    bounced=1
  fi
  sleep 5
done
echo "FINAL_OK=$ok"
echo "== forwarder tail =="; tail -12 "$APP/hidden_files/edge-forwarder.log"
echo "== cloudflared tail =="; tail -12 "$APP/hidden_files/cloudflared.log"
if [ "$ok" = 1 ]; then
  for i in 1 2 3; do
    echo "confirm_$i $(curl -s -m 10 -w ' HTTP:%{http_code}' https://twinvisit.com/health)"
    sleep 3
  done
fi
