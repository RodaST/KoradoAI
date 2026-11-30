"""Repair LLM-extraction steps for episodes ingested while the Anthropic
account was out of credits (2026-07-06 .. 2026-07-17).

Re-runs, per affected episode, using segments already in the DB (no audio /
re-transcription needed):
  - QA extraction        (replaces old pairs — extract_qa_for_episode deletes first)
  - knowledge facts      (ON CONFLICT DO NOTHING + embedding dedupe, safe on partials)
  - KG entities/topics   (mention insert is ON CONFLICT DO NOTHING)
  - episode summary      (skipped automatically if one already exists)

Selection: completed episodes with 0 knowledge facts, no summary, or fewer
than 15 QA pairs. Aborts before touching anything if a smoke-test Anthropic
call fails, so degraded data is never overwritten with more degraded data.

Run inside the worker container:
    docker compose exec -T worker python -m scripts.repair_extraction
"""
import logging
import os
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("repair_extraction")

from app.database import get_db_cursor
from app.qa_extract import extract_qa_for_episode
from app.knowledge_extract import extract_knowledge_for_episode
from app.knowledge_graph import extract_entities_for_episode
from app.ingest import generate_episode_summary
from app.worker import _flush_answer_cache


def anthropic_smoke_test() -> bool:
    """One minimal API call so we fail fast (and destructively touch nothing)
    if the credit balance is still empty."""
    import anthropic

    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    model = os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001")
    try:
        client.messages.create(
            model=model,
            max_tokens=8,
            messages=[{"role": "user", "content": "ping"}],
        )
        return True
    except Exception as e:
        logger.error("Anthropic smoke test failed — aborting repair: %s", e)
        return False


def episodes_needing_repair():
    with get_db_cursor() as cur:
        cur.execute("""
            SELECT e.id, e.title,
                   count(DISTINCT q.id)  AS qa,
                   count(DISTINCT kf.id) AS facts,
                   count(DISTINCT es.id) AS summaries
            FROM episodes e
            LEFT JOIN qa_pairs q          ON q.episode_id  = e.id
            LEFT JOIN knowledge_facts kf  ON kf.episode_id = e.id
            LEFT JOIN episode_summaries es ON es.episode_id = e.id
            WHERE e.status = 'completed'
            GROUP BY e.id
            HAVING count(DISTINCT q.id) < 15
                OR count(DISTINCT kf.id) = 0
                OR count(DISTINCT es.id) = 0
            ORDER BY e.id
        """)
        return cur.fetchall()


def main():
    if not os.getenv("ANTHROPIC_API_KEY"):
        logger.error("ANTHROPIC_API_KEY not set — nothing to repair with.")
        sys.exit(1)
    if not anthropic_smoke_test():
        sys.exit(1)

    targets = episodes_needing_repair()
    logger.info("Episodes needing repair: %s", [t["id"] for t in targets])

    ok, failed = [], []
    for ep in targets:
        eid, title = ep["id"], ep["title"]
        logger.info("=== Episode %d (%s) — before: qa=%d facts=%d summaries=%d",
                    eid, title, ep["qa"], ep["facts"], ep["summaries"])
        try:
            n_qa = extract_qa_for_episode(eid)
            logger.info("Episode %d: QA pairs -> %d", eid, n_qa)

            n_facts = extract_knowledge_for_episode(eid)
            logger.info("Episode %d: new knowledge facts -> %d", eid, n_facts)

            kg_stats = extract_entities_for_episode(eid, None)
            logger.info("Episode %d: KG -> %s", eid, kg_stats)

            generate_episode_summary(eid, title)
            logger.info("Episode %d: summary done", eid)
            ok.append(eid)
        except Exception:
            logger.exception("Episode %d: repair failed, continuing", eid)
            failed.append(eid)

    try:
        _flush_answer_cache()
        logger.info("Answer cache flushed")
    except Exception as e:
        logger.warning("Answer cache flush failed: %s", e)

    logger.info("Repair finished. ok=%s failed=%s", ok, failed)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
