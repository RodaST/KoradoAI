"""Fetch new Explora episodes from the HRT podcast feed and queue them for ingest.

    docker compose exec -T web python -m scripts.fetch_episodes --dry-run   # list only
    docker compose exec -T web python -m scripts.fetch_episodes             # new since newest in base
    docker compose exec -T web python -m scripts.fetch_episodes --all       # also fill older gaps
    docker compose exec -T web python -m scripts.fetch_episodes --limit 1

Source: https://feed.hrt.hr/podcast/explora.xml (linked from
https://radio.hrt.hr/slusaonica/explora). An episode counts as present when its
air date is already in `episodes.air_date` or its mp3 already sits in the audio
folder. Files are saved as "Explora DD-MM-YYYY-.mp3", the naming the existing
episodes use, so titles and air dates parse the same way.

Retry: an mp3 that is on disk but not in the base (its ingest failed) is queued
again, unless it is still waiting in / being processed by the worker queue, or
was written less than RETRY_AFTER_HOURS (3) ago.

Every run also records HRT's audio URL of every feed episode in
data/audio_urls.json ({"<mp3 file name>": "<https url>"}), so the app can link
to the original recording. --dry-run writes nothing.

Each downloaded file is queued as one worker job (transcription, Q&A, knowledge
facts, summary, index). Topic cards and principles are NOT rebuilt here: they
are whole-corpus builds, run them with `make knowledge` when enough is new.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

import httpx

FEED_URL = os.getenv("EXPLORA_FEED_URL", "https://feed.hrt.hr/podcast/explora.xml")
AUDIO_DIR = Path(os.getenv("DATA_DIR", "/app/data")) / "audio"
AUDIO_URLS = Path(os.getenv("DATA_DIR", "/app/data")) / "audio_urls.json"
RETRY_AFTER_HOURS = 3
INGEST_FUNC = "app.worker.enqueue_ingest_single_mp3_and_index"
UA = {"User-Agent": "Mozilla/5.0 (podcast fetcher)"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("fetch_episodes")


def parse_day(title: str) -> date | None:
    """'Explora 17.11.2026.' -> 2026-11-17. Tolerates typos like '04.011.2025.'."""
    m = re.search(r"(\d{1,2})\.\s*(\d{1,3})\.\s*(\d{4})", title or "")
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def read_feed() -> list[dict]:
    r = httpx.get(FEED_URL, headers=UA, timeout=30, follow_redirects=True)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    out = []
    for it in root.findall("./channel/item"):
        enc = it.find("enclosure")
        title = (it.findtext("title") or "").strip()
        day = parse_day(title)
        if enc is None or not enc.get("url") or day is None:
            log.warning("Skipping feed item without audio or date: %r", title)
            continue
        out.append({"title": title, "day": day, "url": enc.get("url"),
                    "bytes": int(enc.get("length") or 0)})
    return sorted(out, key=lambda e: e["day"])


def known_days() -> set[date]:
    from app.database import get_db_cursor
    with get_db_cursor() as cur:
        cur.execute("SELECT air_date FROM episodes WHERE air_date IS NOT NULL")
        return {r["air_date"] for r in cur.fetchall()}


def file_for(day: date) -> Path:
    return AUDIO_DIR / f"Explora {day:%d-%m-%Y}-.mp3"


def download(url: str, dest: Path) -> None:
    part = dest.with_suffix(".mp3.part")
    with httpx.stream("GET", url, headers=UA, timeout=120, follow_redirects=True) as r:
        r.raise_for_status()
        with open(part, "wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
    if part.stat().st_size < 1_000_000:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"file too small, not an episode: {url}")
    part.rename(dest)


def _queue():
    from redis import Redis
    from rq import Queue
    return Queue("korado", connection=Redis.from_url(os.getenv("REDIS_URL", "redis://redis:6379/0")))


def enqueue(path: Path) -> None:
    _queue().enqueue(INGEST_FUNC, str(path), job_timeout=7200)


def in_flight() -> set[str] | None:
    """mp3 paths with an ingest job waiting in the queue or running now.
    None when Redis cannot be read (then only the file-age rule applies)."""
    try:
        from rq.job import Job
        from rq.registry import StartedJobRegistry
        q = _queue()
        ids = list(q.job_ids) + list(StartedJobRegistry(queue=q).get_job_ids())
        paths = set()
        for job in Job.fetch_many(ids, connection=q.connection):
            if job is not None and job.func_name == INGEST_FUNC and job.args:
                paths.add(str(job.args[0]))
        return paths
    except Exception as ex:
        log.warning("Could not read the worker queue (%s); using file age only", ex)
        return None


def needs_retry(path: Path, busy: set[str] | None) -> bool:
    """On disk but not in the base: retry unless it is (probably) still being processed."""
    if busy is not None and str(path) in busy:
        return False
    return time.time() - path.stat().st_mtime > RETRY_AFTER_HOURS * 3600


def save_audio_urls(feed: list[dict]) -> None:
    """Merge {mp3 file name: HRT audio url} into data/audio_urls.json (atomic write)."""
    try:
        urls = json.loads(AUDIO_URLS.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        urls = {}
    new = {file_for(e["day"]).name: e["url"] for e in feed}
    if all(urls.get(k) == v for k, v in new.items()):
        return
    urls.update(new)
    AUDIO_URLS.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=AUDIO_URLS.parent, prefix=".audio_urls.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(dict(sorted(urls.items())), f, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o644)
        os.replace(tmp, AUDIO_URLS)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    log.info("Audio URLs: %d in %s", len(urls), AUDIO_URLS.name)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="also older episodes missing from the base")
    ap.add_argument("--limit", type=int, default=0, help="at most N episodes, newest first")
    ap.add_argument("--dry-run", action="store_true", help="list what would be fetched")
    args = ap.parse_args()

    feed = read_feed()
    if not args.dry_run:
        save_audio_urls(feed)  # for every feed item, including ones already in the base
    have = known_days()
    newest = max(have) if have else date.min
    busy = in_flight()
    # New: newer than the base and not yet downloaded (--all: any missing day).
    # Retry: already on disk but not in the base, and not still in the queue.
    todo = []
    for e in feed:
        if e["day"] in have:
            continue
        path = file_for(e["day"])
        if path.exists():
            if needs_retry(path, busy):
                todo.append(e)
        elif args.all or e["day"] > newest:
            todo.append(e)
    todo.sort(key=lambda e: e["day"], reverse=True)
    if args.limit:
        todo = todo[: args.limit]

    log.info("Feed: %d episodes; base: %d; newest in base: %s; to fetch or retry: %d",
             len(feed), len(have), newest, len(todo))
    for e in todo:
        kind = "retry" if file_for(e["day"]).exists() else "new"
        log.info("  %s  %s  (%.0f MB, %s)", e["day"], e["title"], e["bytes"] / 1e6, kind)
    if args.dry_run or not todo:
        return 0

    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    failed = 0
    for e in todo:
        dest = file_for(e["day"])
        try:
            retry = dest.exists()
            if not retry:
                download(e["url"], dest)
            enqueue(dest)
            log.info("%s %s", "Re-queued" if retry else "Queued", dest.name)
        except Exception as ex:  # one bad episode must not stop the rest
            failed += 1
            log.error("Failed %s: %s", e["title"], ex)
    log.info("Done: %d queued, %d failed", len(todo) - failed, failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
