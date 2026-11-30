#!/usr/bin/env bash
# Weekly: fetch new Explora episodes from the HRT feed and queue them for ingest;
# also re-queues downloaded episodes whose earlier ingest failed.
# Run by the korado-fetch systemd user timer, Wednesday 08:00 (the show airs Tuesday).
# Log: ~/.local/state/korado/fetch.log
set -u
cd "$(dirname "$0")/.." || exit 1
. scripts/notify.sh
LOG="${HOME}/.local/state/korado/fetch.log"
mkdir -p "$(dirname "$LOG")"
out=$(docker compose exec -T web python -m scripts.fetch_episodes 2>&1)
rc=$?
{ echo "=== $(date -Is)"; echo "$out"; } >> "$LOG"
# Public HRT audio links for source playback (episodes ingested since last week).
docker compose exec -T web python -m scripts.sync_audio_urls >> "$LOG" 2>&1 || true
n=$(echo "$out" | grep -c " Queued ")
r=$(echo "$out" | grep -c " Re-queued ")
msg=""
if [ "$rc" != "0" ]; then
  msg="Dohvat novih emisija nije uspio. Vidi $LOG"
elif [ "$n" -gt 0 ] || [ "$r" -gt 0 ]; then
  msg="Preuzeto novih emisija: $n. Ponovno poslano na obradu: $r. Obrada traje oko 5 minuta po emisiji."
fi
if [ -n "$msg" ]; then
  if [ "$rc" != "0" ]; then korado_notify "$msg" critical; else korado_notify "$msg"; fi
fi
exit $rc
