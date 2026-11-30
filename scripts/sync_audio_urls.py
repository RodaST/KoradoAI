"""Store the broadcaster's public mp3 URL on every episode (episodes.audio_url).

    docker compose exec -T web python -m scripts.sync_audio_urls [--dry-run]

Local mp3 files are deleted after transcription (78 of 122 were gone), so
source links pointed at 404s. HRT keeps the audio online; this maps each
episode to it by air date, from two lists the HRT site itself uses:
  - the podcast RSS feed  https://feed.hrt.hr/podcast/explora.xml
  - the radio archive     https://radio.hrt.hr/api/getEpisodes?slug=explora&offset=N
Run weekly after fetching (scripts/fetch.sh). Read-only towards HRT.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date

import httpx

from scripts.fetch_episodes import FEED_URL, UA, parse_day

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("sync_audio_urls")

ARCHIVE = "https://radio.hrt.hr/api/getEpisodes?slug=explora&offset={}"


def from_feed() -> dict[date, str]:
    r = httpx.get(FEED_URL, headers=UA, timeout=30, follow_redirects=True)
    r.raise_for_status()
    out = {}
    for it in ET.fromstring(r.content).findall("./channel/item"):
        enc = it.find("enclosure")
        d = parse_day(it.findtext("title") or "")
        if d and enc is not None and (enc.get("url") or "").startswith("https://"):
            out[d] = enc.get("url")
    return out


def from_archive(max_pages: int = 60) -> dict[date, str]:
    out = {}
    for off in range(max_pages):
        r = httpx.get(ARCHIVE.format(off), headers=UA, timeout=30)
        r.raise_for_status()
        eps = ((r.json().get("data") or {}).get("lastAvailableEpisodes")) or []
        if not eps:
            break
        for e in eps:
            md = ((e.get("audio") or {}).get("metadata") or [None])[0] or {}
            url = md.get("path") or ""
            start = (((e.get("bag") or {}).get("contentItems") or [{}])[0].get("broadcastStart") or "")[:10]
            d = parse_day(e.get("caption") or "")
            if not d and start:
                try:
                    d = date.fromisoformat(start)
                except ValueError:
                    d = None
            if d and url.startswith("https://"):
                out.setdefault(d, url)
        time.sleep(0.3)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    urls = from_archive()
    urls.update(from_feed())  # the feed wins where both have one

    from app.database import get_db_cursor, transaction
    with get_db_cursor() as cur:
        cur.execute("SELECT id, air_date, audio_url FROM episodes WHERE air_date IS NOT NULL")
        eps = [dict(r) for r in cur.fetchall()]
    changes = [(urls[e["air_date"]], e["id"]) for e in eps
               if e["air_date"] in urls and e["audio_url"] != urls[e["air_date"]]]
    missing = sorted(str(e["air_date"]) for e in eps if e["air_date"] not in urls)
    log.info("HRT audio known for %d dates; episodes: %d; to update: %d; without HRT audio: %d %s",
             len(urls), len(eps), len(changes), len(missing), json.dumps(missing[:10]))
    if args.dry_run or not changes:
        return 0
    with transaction() as cur:
        cur.executemany("UPDATE episodes SET audio_url = %s WHERE id = %s", changes)
    log.info("Updated %d episodes", len(changes))
    return 0


if __name__ == "__main__":
    sys.exit(main())
