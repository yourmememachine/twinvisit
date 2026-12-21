#!/usr/bin/env bash
# After every deploy: scripts/smoke.sh https://twinvisit.com 48
set -u
BASE="${1:?base url}"; WANT="${2:?shell version}"; fail=0
ok(){ echo "PASS $1"; }; bad(){ echo "FAIL $1"; fail=1; }
curl -fsS -m 10 "$BASE/health" | grep -q '"ok": *true' && ok health || bad health
curl -fsS -m 10 "$BASE/api/build" | grep -q "\"shell\": *$WANT" && ok "server version" || bad "server version"
curl -fsS -m 10 "$BASE/sw.js" | grep -q "shell-v$WANT" && ok "service worker version" || bad "service worker version"
curl -fsS -m 10 "$BASE/" | grep -q "app.js?v=$WANT" && ok "page version" || bad "page version"
curl -fsSI -m 10 "$BASE/sw.js" -X GET | grep -qi 'cache-control: no-store' && ok "sw not cached" || bad "sw not cached"
job=$(curl -fsS -m 10 -H 'Content-Type: application/json' -d '{"text":"Release check.","language":"en-US"}' "$BASE/api/demo/voice")
key=$(printf '%s' "$job" | sed -n 's/.*"key": *"\([0-9a-f]*\)".*/\1/p')
got=000
for _ in $(seq 1 24); do
  got=$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$BASE/api/demo/voice-audio/$key")
  [ "$got" = 200 ] && break; sleep 0.5
done
[ "$got" = 200 ] && ok "Maya voice audio" || bad "Maya voice audio (job: $job, last HTTP $got)"
exit $fail
