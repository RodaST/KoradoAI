#!/usr/bin/env bash
# Is Korado up? Run every 15 min by the korado-health systemd user timer.
# Reads /health (200 = all good; 503 lists the failed components), restarts only
# the failing service(s), waits for recovery and notifies either way (desktop,
# plus phone via ntfy when NTFY_TOPIC is set). Log: ~/.local/state/korado/health.log
set -u
cd "$(dirname "$0")/.." || exit 1
. scripts/notify.sh
LOG="${HOME}/.local/state/korado/health.log"
mkdir -p "$(dirname "$LOG")"
URL=http://127.0.0.1:8000/health
BODY=$(mktemp)
trap 'rm -f "$BODY"' EXIT

# Sets $code (HTTP status, 000 = no answer) and $BODY (JSON).
probe() { code=$(curl -s -m 10 -o "$BODY" -w '%{http_code}' "$URL"); }

running() { [ "$(docker compose ps --status running -q "$1" 2>/dev/null)" != "" ]; }

# Restart one compose service; create it if the container is missing.
# --no-recreate: never replace an existing container as a side effect.
fix() {
  local svc=$1
  if [ -z "$(docker compose ps -a -q "$svc" 2>/dev/null)" ]; then
    echo "$(date -Is) $svc: container missing — up -d" >> "$LOG"
    docker compose up -d --no-recreate "$svc" >> "$LOG" 2>&1
  else
    echo "$(date -Is) $svc: restart" >> "$LOG"
    docker compose restart "$svc" >> "$LOG" 2>&1
  fi
}

probe
[ "$code" = "200" ] && exit 0

# Map failed components to compose services.
svcs=()
add() { case " ${svcs[*]} " in *" $1 "*) ;; *) svcs+=("$1") ;; esac; }
if [ "$code" = "503" ]; then
  failed=$(jq -r '.failed | join(" ")' "$BODY" 2>/dev/null)
  timed_out=$(jq -r '.timeout // false' "$BODY" 2>/dev/null)
  # Only components that answered "fail". "unknown" (e.g. the worker while
  # Redis is down) is not restarted on its own; it recovers with Redis.
  for c in $(jq -r '.components // {} | to_entries[] | select(.value=="fail") | .key' "$BODY" 2>/dev/null); do
    case "$c" in
      db) add postgres ;;
      redis) add redis ;;
      worker) add worker ;;
    esac
  done
  if [ "$timed_out" = "true" ]; then
    # Checks hung: restart whatever is not running, else the web process itself.
    for s in postgres redis; do running "$s" || add "$s"; done
    [ ${#svcs[@]} -eq 0 ] && add web
  fi
else
  # No usable answer from the web app at all.
  for s in postgres redis; do running "$s" || add "$s"; done
  add web
fi
# Also bring up any core container that is not running, even if /health could not see it.
for s in postgres redis web worker; do running "$s" || add "$s"; done
[ ${#svcs[@]} -eq 0 ] && add web

echo "$(date -Is) health=$code failed=[${failed:-}] — fixing: ${svcs[*]}" >> "$LOG"
for s in "${svcs[@]}"; do fix "$s"; done

for _ in $(seq 1 24); do
  sleep 10
  probe
  [ "$code" = "200" ] && break
done

if [ "$code" = "200" ]; then
  echo "$(date -Is) recovered" >> "$LOG"
  korado_notify "Korado je imao kvar (${svcs[*]}) i ponovno je pokrenut. Sada radi."
else
  still=$(jq -r '.failed | join(", ")' "$BODY" 2>/dev/null)
  echo "$(date -Is) STILL DOWN health=$code failed=[${still:-}]" >> "$LOG"
  korado_notify "Korado ne radi ni nakon ponovnog pokretanja (${still:-web ne odgovara}). Vidi $LOG" critical
  exit 1
fi
