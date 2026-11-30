"""One-off backfill for evidence already in the database (no model calls).

    docker compose exec -T web python -m scripts.backfill_evidence --dry-run
    docker compose exec -T web python -m scripts.backfill_evidence

1. notes      segment_chunks.text = "<model's context note>\\n\\n<transcript>" →
              context_note = note, text = transcript. The embedding is
              unchanged (it was made from note + transcript, as new chunks are).
2. qa_times   qa_pairs.start_time = start of the segment in the same episode
              whose words overlap the answer most.
3. fact_times knowledge_facts.start_time = the same, matched on the verbatim
              source_text (falls back to the statement).
Rows that already have a value are left alone.
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
from collections import defaultdict

from app.database import get_db_cursor, transaction

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("backfill_evidence")

_FOLD = str.maketrans("čćžšđ", "cczsd")
_WORD = re.compile(r"[a-z0-9]{3,}")


def words(t: str) -> set[str]:
    return set(_WORD.findall((t or "").lower().translate(_FOLD)))


def split_notes(dry: bool) -> int:
    with get_db_cursor() as cur:
        cur.execute("SELECT id, text FROM segment_chunks WHERE context_note IS NULL AND position(E'\\n\\n' in text) > 0")
        rows = cur.fetchall()
    upd = []
    for r in rows:
        note, chunk = r["text"].rsplit("\n\n", 1)
        # The transcript part is a single space-joined run of words; a newline
        # in it would mean the split point is wrong.
        if "\n" in chunk or len(chunk) < 200 or not note.strip():
            continue
        upd.append((note.strip(), chunk, r["id"]))
    log.info("notes: %d chunks with a glued note, %d safely splittable", len(rows), len(upd))
    if not dry and upd:
        with transaction() as cur:
            cur.executemany("UPDATE segment_chunks SET context_note = %s, text = %s WHERE id = %s", upd)
    return len(upd)


def _segments_by_episode():
    with get_db_cursor() as cur:
        cur.execute("SELECT episode_id, start_time, text FROM segments ORDER BY episode_id, start_time")
        by = defaultdict(list)
        for r in cur.fetchall():
            by[r["episode_id"]].append((float(r["start_time"]), words(r["text"])))
    return by


def _best_start(segs, target: set[str], min_overlap: float) -> float | None:
    if not target:
        return None
    best, best_s = 0.0, None
    for start, w in segs:
        ov = len(target & w) / len(target)
        if ov > best:
            best, best_s = ov, start
    return best_s if best >= min_overlap else None


def times(table: str, text_sql: str, dry: bool, segs_by) -> int:
    with get_db_cursor() as cur:
        cur.execute(f"SELECT id, episode_id, {text_sql} AS t FROM {table} WHERE start_time IS NULL")
        rows = cur.fetchall()
    upd = []
    for r in rows:
        s = _best_start(segs_by.get(r["episode_id"], []), words(r["t"]), 0.5)
        if s is not None:
            upd.append((s, r["id"]))
    log.info("%s: %d without time, matched %d", table, len(rows), len(upd))
    if not dry and upd:
        with transaction() as cur:
            cur.executemany(f"UPDATE {table} SET start_time = %s WHERE id = %s", upd)
    return len(upd)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    split_notes(args.dry_run)
    segs = _segments_by_episode()
    times("qa_pairs", "answer", args.dry_run, segs)
    times("knowledge_facts", "COALESCE(NULLIF(source_text, ''), statement)", args.dry_run, segs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
