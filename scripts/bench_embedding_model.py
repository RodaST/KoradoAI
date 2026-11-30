"""Benchmark two embedding models head-to-head on a set of gold questions.

Designed as a stopgap harness until a proper evaluation rig exists. Compares
the currently-deployed model (default: paraphrase-multilingual-MiniLM-L12-v2,
384-dim) against a candidate (default: intfloat/multilingual-e5-large,
1024-dim) using the SAME corpus of qa_pairs stored in the database.

For each gold question:
1. Embed with both models.
2. Fetch the already-stored passage embeddings (MiniLM) for the current
   baseline, OR re-embed the corpus in memory with the candidate model.
3. Compare top-K retrieval overlap + per-question top-1 similarity.

Usage:
    docker compose exec web python -m scripts.bench_embedding_model \\
        --questions scripts/bench_questions.txt --top-k 5

The script does NOT write to the database. Nothing on disk changes.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import List, Tuple

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database import get_db_cursor  # noqa: E402


def _load_questions(path: Path) -> List[str]:
    return [q.strip() for q in path.read_text(encoding="utf-8").splitlines() if q.strip()]


def _load_corpus() -> Tuple[List[int], List[str]]:
    with get_db_cursor() as cur:
        cur.execute(
            """
            SELECT qa.id,
                   qa.question,
                   qa.answer,
                   e.title
            FROM qa_pairs qa
            JOIN episodes e ON e.id = qa.episode_id
            ORDER BY qa.id
            """
        )
        rows = cur.fetchall()
    ids = [r["id"] for r in rows]
    texts = [f"{r['answer']}\n\n[Pitanje]: {r['question']}" for r in rows]
    return ids, texts


def _embed(model_name: str, texts: List[str], prefix: str) -> np.ndarray:
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(model_name)
    prefixed = [f"{prefix}: {t}" for t in texts]
    embs = model.encode(
        prefixed,
        batch_size=16,
        convert_to_numpy=True,
        show_progress_bar=False,
        normalize_embeddings=True,
    )
    norms = np.linalg.norm(embs, axis=1, keepdims=True) + 1e-12
    return embs / norms


def _topk_indices(sims: np.ndarray, k: int) -> List[int]:
    return list(np.argsort(-sims)[:k])


def _run(
    baseline: str,
    candidate: str,
    questions: List[str],
    top_k: int,
) -> dict:
    ids, corpus_texts = _load_corpus()
    if not corpus_texts:
        raise SystemExit("qa_pairs corpus is empty; ingest episodes first.")

    print(f"Corpus: {len(corpus_texts)} qa_pairs", file=sys.stderr)
    print(f"Questions: {len(questions)}", file=sys.stderr)

    results: dict = {"baseline": baseline, "candidate": candidate, "per_question": []}

    t0 = time.time()
    base_corpus = _embed(baseline, corpus_texts, prefix="passage")
    base_q = _embed(baseline, questions, prefix="query")
    t_base = time.time() - t0

    t0 = time.time()
    cand_corpus = _embed(candidate, corpus_texts, prefix="passage")
    cand_q = _embed(candidate, questions, prefix="query")
    t_cand = time.time() - t0

    overlaps = []
    top1_deltas = []

    for i, question in enumerate(questions):
        b_sims = base_corpus @ base_q[i]
        c_sims = cand_corpus @ cand_q[i]
        b_top = _topk_indices(b_sims, top_k)
        c_top = _topk_indices(c_sims, top_k)
        overlap = len(set(b_top) & set(c_top)) / top_k
        overlaps.append(overlap)
        b_top1 = float(b_sims[b_top[0]])
        c_top1 = float(c_sims[c_top[0]])
        top1_deltas.append(c_top1 - b_top1)
        results["per_question"].append(
            {
                "question": question,
                "overlap@k": overlap,
                "baseline_top1_sim": round(b_top1, 4),
                "candidate_top1_sim": round(c_top1, 4),
                "baseline_top1_qa_id": int(ids[b_top[0]]),
                "candidate_top1_qa_id": int(ids[c_top[0]]),
            }
        )

    results["summary"] = {
        "mean_overlap@k": round(float(np.mean(overlaps)), 4),
        "mean_top1_sim_delta": round(float(np.mean(top1_deltas)), 4),
        "baseline_embed_seconds": round(t_base, 2),
        "candidate_embed_seconds": round(t_cand, 2),
        "baseline_dim": int(base_corpus.shape[1]),
        "candidate_dim": int(cand_corpus.shape[1]),
    }
    return results


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument(
        "--baseline",
        default=os.getenv(
            "BENCH_BASELINE_MODEL",
            "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        ),
    )
    p.add_argument(
        "--candidate",
        default=os.getenv("BENCH_CANDIDATE_MODEL", "intfloat/multilingual-e5-large"),
    )
    p.add_argument("--questions", type=Path, required=True)
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--output", type=Path, default=None)
    args = p.parse_args()

    questions = _load_questions(args.questions)
    report = _run(args.baseline, args.candidate, questions, args.top_k)

    payload = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        args.output.write_text(payload, encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
