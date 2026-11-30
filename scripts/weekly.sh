#!/usr/bin/env bash
# Weekly: usage report (free) + answer-quality check on the fixed question set
# (scripts/eval_gold.py, ~64 questions, about $0.3 on Haiku 5.5) + delete query traces older than 90 days (retention policy, same
# SQL as `make prune-traces`). Run by the korado-weekly systemd user timer,
# Monday 07:30. Reports land in data/reports/. Every step runs even if an earlier
# one fails; any failure is reported and makes the script exit 1.
set -u
cd "$(dirname "$0")/.." || exit 1
. scripts/notify.sh
LOG="${HOME}/.local/state/korado/weekly.log"
mkdir -p "$(dirname "$LOG")"

failed=()
step() {  # step "<name shown to the user>" command...
  local name=$1; shift
  echo "--- $name" >> "$LOG"
  "$@" >> "$LOG" 2>&1 || { echo "!!! $name: exit $?" >> "$LOG"; failed+=("$name"); }
}

echo "=== $(date -Is)" >> "$LOG"
step "izvještaj o korištenju" docker compose exec -T web python -m scripts.weekly_report
step "provjera kvalitete" docker compose exec -T web python -m scripts.eval_gold --save
step "brisanje starih tragova pitanja" docker compose exec -T postgres psql -U korado -d korado \
  -v ON_ERROR_STOP=1 -c "DELETE FROM query_traces WHERE created_at < NOW() - INTERVAL '90 days';"

# Share of "said" claims backed by verbatim transcript text (first occurrence =
# the summary block at the top of the report).
THRESHOLD=${QUALITY_THRESHOLD:-0.85}
faith=$(grep -h '"said_precision"' "data/reports/zlatni_$(date +%F).json" 2>/dev/null | grep -oE '[0-9.]+' | head -1)
msg="Tjedni izvještaj je u data/reports/. Točnost rečenog: ${faith:-nepoznata}."
urgency=normal
if [ -n "${faith:-}" ] && awk "BEGIN{exit !($faith < $THRESHOLD)}"; then
  msg="PAD KVALITETE: točnost rečenog ${faith} (prag ${THRESHOLD}). Vidi data/reports/."
  urgency=critical
fi
if [ ${#failed[@]} -gt 0 ]; then
  msg="$msg Nije uspjelo: $(IFS=,; echo "${failed[*]}" | sed 's/,/, /g'). Vidi $LOG"
  urgency=critical
fi
korado_notify "$msg" "$urgency"
[ ${#failed[@]} -eq 0 ]
