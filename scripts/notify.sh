# Shared notification helper, sourced by healthcheck.sh, weekly.sh and fetch.sh.
#   korado_notify "<message>" [urgency]     urgency: low | normal | critical
# Desktop notification via notify-send (when available) and, if NTFY_TOPIC is
# set, a phone push via https://ntfy.sh/<topic>. NTFY_TOPIC comes from the
# environment or from the NTFY_TOPIC line of the repo's .env; only that one line
# is read and the value is never printed.

korado_ntfy_topic() {
  if [ -n "${NTFY_TOPIC:-}" ]; then
    printf '%s' "$NTFY_TOPIC"
    return
  fi
  local env_file
  env_file="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.env"
  [ -r "$env_file" ] || return
  grep -m1 -E '^[[:space:]]*NTFY_TOPIC=' "$env_file" 2>/dev/null \
    | sed -E 's/^[[:space:]]*NTFY_TOPIC=//; s/^["'\'']//; s/["'\'']?[[:space:]]*$//'
}

korado_notify() {
  local msg="$1" urgency="${2:-normal}" topic
  if command -v notify-send >/dev/null; then
    notify-send -u "$urgency" "Korado" "$msg" 2>/dev/null || true
  fi
  topic="$(korado_ntfy_topic)"
  if [ -n "$topic" ]; then
    local prio=default
    [ "$urgency" = "critical" ] && prio=high
    curl -s -m 15 -o /dev/null -H "Title: Korado" -H "Priority: $prio" \
      -d "$msg" "https://ntfy.sh/$topic" || true
  fi
}
