"""Retrieval-quality evaluation harness (F12 / A7).

Self-supervised: each QA pair's own question is a query whose single relevant
document is that QA pair. We retrieve and measure where the correct QA lands.

Two query modes:
  * verbatim (default)   — the QA's own question. Trivially saturates (a pair
                           retrieves itself) — only a sanity check that the
                           index works, not a quality signal.
  * --paraphrase         — the question reworded by the LLM (cached to disk).
                           This is the discriminating signal: it rewards an
                           embedder/reranker that generalizes beyond surface form.

Optional --rerank applies the cross-encoder (the real ask() pipeline) so you can
measure the reranker's contribution (A5).

Metrics (mean over the sample): Recall@k, MRR, nDCG@k, and seg_repr@k (share of
queries with >=1 segment candidate in the top k — diagnostic for A6).

    docker compose exec web python -m scripts.eval_retrieval --sample 40 --paraphrase --rerank
"""
from __future__ import annotations

import argparse
import json
import math
import random
from pathlib import Path

from app import rag
from app.database import get_db_cursor

PARAPHRASE_CACHE = Path(__file__).parent.parent / "tests" / "fixtures" / "paraphrase_cache.json"


def _sample_questions(n: int):
    with get_db_cursor() as cur:
        cur.execute(
            "SELECT id, question FROM qa_pairs "
            "WHERE embedding IS NOT NULL AND question IS NOT NULL AND length(question) > 8"
        )
        rows = [(int(r["id"]), r["question"]) for r in cur.fetchall()]
    random.shuffle(rows)
    return rows[:n]


def _paraphrase(question: str) -> str:
    """LLM reword, single line. Falls back to the original on any failure."""
    sys = ("Preformuliraj korisnicko pitanje drugim rijecima, zadrzi isto znacenje. "
           "Vrati SAMO preformulirano pitanje, bez objasnjenja ili navodnika.")
    try:
        from app import llm
        out = llm.complete(question, sys, max_tokens=1000, effort="low") or ""
        line = out.strip().splitlines()[0].strip().strip('"') if out.strip() else ""
        return line or question
    except Exception:
        return question


def _load_cache() -> dict:
    if PARAPHRASE_CACHE.exists():
        try:
            return json.loads(PARAPHRASE_CACHE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_cache(cache: dict) -> None:
    PARAPHRASE_CACHE.parent.mkdir(parents=True, exist_ok=True)
    PARAPHRASE_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


def _rank_of(qa_id: int, cands) -> int | None:
    rank = 0
    for c in cands:
        if c.get("_source", "qa") == "qa":
            rank += 1
            if int(c["id"]) == qa_id:
                return rank
    return None


def evaluate(sample: int, k: int, korado_only: bool, paraphrase: bool, rerank: bool) -> dict:
    items = _sample_questions(sample)
    if not items:
        raise SystemExit("No embedded QA pairs to evaluate (run the migration first).")

    cache = _load_cache() if paraphrase else {}
    recall = mrr = ndcg = seg_repr = 0.0
    pool = max(k, 20)
    for qa_id, question in items:
        if paraphrase:
            key = str(qa_id)
            if key not in cache:
                cache[key] = _paraphrase(question)
            query = cache[key]
        else:
            query = question

        q_vec = rag._embed_texts([query], prefix="query")[0]
        cands = rag._hybrid_search(query, q_vec, top_k=pool, korado_only=korado_only)
        if rerank:
            cands = rag._rerank_candidates(query, [dict(c) for c in cands], top_k=pool) or cands

        rank = _rank_of(qa_id, cands)
        if rank is not None and rank <= k:
            recall += 1.0
            ndcg += 1.0 / math.log2(rank + 1)
        if rank is not None:
            mrr += 1.0 / rank
        if any(c.get("_source", "qa") == "segment" for c in cands[:k]):
            seg_repr += 1.0

    if paraphrase:
        _save_cache(cache)

    n = len(items)
    return {
        "model": rag.EMB_MODEL,
        "query_mode": "paraphrase" if paraphrase else "verbatim",
        "rerank": rerank,
        "n": n,
        "k": k,
        f"recall@{k}": round(recall / n, 4),
        "mrr": round(mrr / n, 4),
        f"ndcg@{k}": round(ndcg / n, 4),
        f"seg_repr@{k}": round(seg_repr / n, 4),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=40)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--seed", type=int, default=13)
    ap.add_argument("--paraphrase", action="store_true", help="reword queries via LLM (discriminating)")
    ap.add_argument("--rerank", action="store_true", help="apply the cross-encoder reranker (A5)")
    ap.add_argument("--all-episodes", action="store_true")
    args = ap.parse_args()
    random.seed(args.seed)
    metrics = evaluate(args.sample, args.k, not args.all_episodes, args.paraphrase, args.rerank)
    width = max(len(k) for k in metrics)
    for key, val in metrics.items():
        print(f"  {key:<{width}} : {val}")


if __name__ == "__main__":
    main()
