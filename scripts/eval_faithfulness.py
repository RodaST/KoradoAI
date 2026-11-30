"""Answer-quality / faithfulness evaluation (A7 / the generation half of F12).

Retrieval is measured by `eval_retrieval.py`. This measures the half users
actually experience: given the evidence the pipeline retrieved, is the generated
answer *grounded* in it (not hallucinated), and does it *answer the question*.

For each sampled question it mirrors the grounded ask() path
(`rag._prepare_answer` → `rag._generate` with the mode's stable prefix), then an LLM judge scores the (question, context, answer) triple:

  * faithfulness  — fraction of answer claims supported by the retrieved context
  * relevance     — does the answer address the question
  * hallucination_rate — share of answers with faithfulness < --faith-threshold
  * no_context_rate    — share of questions that retrieved nothing to ground on

Self-supervised (no labels). Costs 2 LLM calls per question (1 answer + 1 judge).

    docker compose exec web python -m scripts.eval_faithfulness --sample 15
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re

from app import rag
from app.database import get_db_cursor

JUDGE_MODEL = os.getenv("EVAL_JUDGE_MODEL", "claude-haiku-5-5")


def _sample_questions(n: int):
    with get_db_cursor() as cur:
        cur.execute(
            "SELECT question FROM qa_pairs "
            "WHERE embedding IS NOT NULL AND question IS NOT NULL AND length(question) > 12"
        )
        qs = [r["question"] for r in cur.fetchall()]
    random.shuffle(qs)
    return qs[:n]


def _grounded_answer(question: str, mode: str = "korado"):
    """Run the real answer path without side effects; return (answer, evidence)."""
    prep = rag._prepare_answer(question, korado_only=True)
    evidence = "\n\n".join(x for x in (prep["cards"], prep["context"], prep["facts"]) if x)
    if not evidence:
        return None, ""
    try:
        answer = rag._generate(None, prep["user"], max_tokens=rag.ANSWER_MAX_TOKENS,
                               cache_prefix=rag._stable_prefix(mode))
    except Exception as e:
        print(f"  [answer error: {e}]")
        return None, evidence
    return answer, evidence


_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def _judge(question: str, context: str, answer: str) -> dict | None:
    system = (
        "You are a strict RAG faithfulness judge. You are given a QUESTION, the "
        "retrieved CONTEXT (the only evidence the answerer was allowed to use), and "
        "the ANSWER. The answer has a SAID part (must be supported by CONTEXT) and may "
        "have a DERIVED part: reasoning explicitly announced as not directly covered "
        "('nisam izravno govorio, ali…', 'po mom okviru…', 'Explora ovo ne obrađuje "
        "izravno…'). Announced derived reasoning counts as supported if it is plausible "
        "and invents no quotes, dates, numbers or events. Unsupported claims presented "
        "as things that were said are hallucinations. "
        "Respond with ONLY a JSON object, no prose, no code fences."
    )
    user = (
        f"QUESTION:\n{question}\n\nCONTEXT:\n{context}\n\nANSWER:\n{answer[:4000]}\n\n"
        'Return exactly: {"faithfulness": <float 0..1, fraction of answer claims '
        'supported by CONTEXT>, "relevance": <float 0..1, does it answer the QUESTION>, '
        '"unsupported_claims": [<short strings>], "verdict": "<one short sentence>"}'
    )
    try:
        from app import llm
        text = llm.complete(user, system, max_tokens=2000, effort="low", model=JUDGE_MODEL)
    except Exception as e:
        print(f"  [judge error: {e}]")
        return None
    m = _JSON_RE.search(text or "")
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def evaluate(sample: int, faith_threshold: float) -> dict:
    questions = _sample_questions(sample)
    if not questions:
        raise SystemExit("No embedded QA pairs to evaluate.")

    faith_sum = rel_sum = 0.0
    judged = halluc = no_context = 0
    worst = []
    for i, q in enumerate(questions, 1):
        answer, context = _grounded_answer(q)
        if not context or not answer:
            no_context += 1
            print(f"  [{i}/{len(questions)}] no context — skipped")
            continue
        verdict = _judge(q, context, answer)
        if not verdict:
            print(f"  [{i}/{len(questions)}] judge failed — skipped")
            continue
        f = float(verdict.get("faithfulness", 0) or 0)
        r = float(verdict.get("relevance", 0) or 0)
        faith_sum += f
        rel_sum += r
        judged += 1
        if f < faith_threshold:
            halluc += 1
            worst.append((round(f, 2), q[:60], verdict.get("verdict", "")))
        print(f"  [{i}/{len(questions)}] faith={f:.2f} rel={r:.2f}")

    out = {
        "judge_model": JUDGE_MODEL,
        "answer_model": os.getenv("ANTHROPIC_MODEL", "?"),
        "sampled": len(questions),
        "judged": judged,
        "no_context_rate": round(no_context / len(questions), 3),
        "faithfulness": round(faith_sum / judged, 3) if judged else None,
        "relevance": round(rel_sum / judged, 3) if judged else None,
        "hallucination_rate": round(halluc / judged, 3) if judged else None,
    }
    out["_worst"] = sorted(worst)[:5]
    return out


def save_report(m: dict, worst: list) -> str:
    """Write data/reports/kvaliteta_YYYY-MM-DD.json so weekly runs form a trend."""
    import datetime as _dt
    from pathlib import Path
    d = Path(os.getenv("DATA_DIR", "/app/data")) / "reports"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"kvaliteta_{_dt.date.today().isoformat()}.json"
    f.write_text(json.dumps({**m, "worst": worst}, ensure_ascii=False, indent=2))
    return str(f)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=15)
    ap.add_argument("--seed", type=int, default=13)
    ap.add_argument("--faith-threshold", type=float, default=0.7)
    ap.add_argument("--save", action="store_true", help="write data/reports/kvaliteta_<date>.json")
    args = ap.parse_args()
    random.seed(args.seed)
    m = evaluate(args.sample, args.faith_threshold)
    worst = m.pop("_worst", [])
    if args.save:
        print("saved:", save_report(m, worst))
    print("\n=== faithfulness eval ===")
    width = max(len(k) for k in m)
    for k, v in m.items():
        print(f"  {k:<{width}} : {v}")
    if worst:
        print("  worst (faith, question, verdict):")
        for f, q, v in worst:
            print(f"    {f}  {q}  — {v}")


if __name__ == "__main__":
    main()
