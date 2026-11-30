"""Rebuild Korado's knowledge layers from the whole corpus.

    docker compose exec web python -m scripts.build_knowledge            # all steps
    docker compose exec web python -m scripts.build_knowledge --only cards
    docker compose exec web python -m scripts.build_knowledge --only summaries --missing

Steps, in dependency order:
  summaries   episode reading pages, from the full transcript
  cards       topic cards from ALL knowledge facts
  principles  Korado's frames/values/heuristics from cards + summaries
Then the answer cache is flushed so nothing stale is served.
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("build_knowledge")


def step_summaries(missing_only: bool) -> dict:
    from app.database import get_db_cursor
    from app.ingest import generate_episode_summary
    with get_db_cursor() as cur:
        if missing_only:
            cur.execute("""SELECT e.id, e.title FROM episodes e
                           LEFT JOIN episode_summaries s ON s.episode_id = e.id
                           WHERE e.status = 'completed' AND s.id IS NULL ORDER BY e.id""")
        else:
            cur.execute("SELECT id, title FROM episodes WHERE status = 'completed' ORDER BY id")
        eps = [dict(r) for r in cur.fetchall()]
    with ThreadPoolExecutor(max_workers=8) as pool:
        ok = list(pool.map(lambda e: generate_episode_summary(e["id"], e["title"], force=True), eps))
    return {"episodes": len(eps), "ok": sum(ok), "failed": [e["title"] for e, r in zip(eps, ok) if not r]}


def step_cards() -> dict:
    from app.topic_cards import build_cards
    return build_cards()


def step_principles() -> dict:
    from app.persona_extract import build_persona
    return build_persona()


def flush_cache() -> int:
    from app.rag import redis_client
    n = 0
    for k in redis_client.scan_iter("qa:v*"):
        redis_client.delete(k)
        n += 1
    return n


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["summaries", "cards", "principles"])
    ap.add_argument("--missing", action="store_true", help="summaries: only episodes without one")
    args = ap.parse_args()

    from app.database import get_db_cursor
    with get_db_cursor() as cur:
        cur.execute(r"""UPDATE episodes SET air_date = to_date(
                          substring(title from '(\d{1,2}-\d{1,2}-\d{4})'), 'DD-MM-YYYY')
                        WHERE air_date IS NULL AND title ~ '\d{1,2}-\d{1,2}-\d{4}'""")

    steps = [args.only] if args.only else ["summaries", "cards", "principles"]
    report = {}
    for s in steps:
        t = time.time()
        log.info("=== %s ===", s)
        if s == "summaries":
            report[s] = step_summaries(args.missing)
        elif s == "cards":
            report[s] = step_cards()
        else:
            report[s] = step_principles()
        report[s]["seconds"] = round(time.time() - t)
        log.info("%s → %s", s, report[s])
    report["cache_keys_flushed"] = flush_cache()
    print(json.dumps(report, ensure_ascii=False, default=str, indent=2))


if __name__ == "__main__":
    main()
