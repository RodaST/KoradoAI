"""Capture a fixed set of high-confidence historical queries as regression fixtures.

Reads from the `query_traces` table (populated by rag.ask) and picks up to N
question/top-1-QA rows that are (a) not cache hits, (b) confidence starts
with 'utemeljeno' or 'jako utemeljeno', so we only anchor regressions on
queries the system already answers well today.

Writes JSON to tests/fixtures/rag_regression.json. This fixture file is the
input for tests/test_rag_regression.py.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database import get_db_cursor  # noqa: E402
from app import rag as rag_mod  # noqa: E402


def _fetch_top1_qa(question: str, korado_only: bool) -> dict | None:
    q_vec = rag_mod._embed_texts([question], prefix="query")[0]
    cands = rag_mod._hybrid_search(question, q_vec, top_k=3, korado_only=korado_only)
    qa_cands = [c for c in cands if c.get("_source", "qa") == "qa"]
    if not qa_cands:
        return None
    top = qa_cands[0]
    return {"qa_id": int(top["id"]), "episode_id": int(top.get("episode_id") or 0)}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--output", type=Path, default=Path("tests/fixtures/rag_regression.json"))
    args = p.parse_args()

    with get_db_cursor() as cur:
        cur.execute(
            """
            SELECT question, intent, confidence
            FROM query_traces
            WHERE cache_hit = false
              AND confidence IS NOT NULL
              AND (confidence LIKE 'utemeljeno%%' OR confidence LIKE 'jako utemeljeno%%')
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (args.limit * 3,),  # over-fetch, dedupe by question
        )
        rows = cur.fetchall()

    seen = set()
    fixtures = []
    for r in rows:
        q = r["question"].strip()
        if q in seen:
            continue
        seen.add(q)
        top1 = _fetch_top1_qa(q, korado_only=True)
        if not top1:
            continue
        fixtures.append(
            {
                "question": q,
                "intent": r["intent"],
                "frozen_top1": top1,
            }
        )
        if len(fixtures) >= args.limit:
            break

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps({"fixtures": fixtures}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"Wrote {len(fixtures)} fixtures to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
