"""RAG Evaluation for Korado AI.

Implements LLM-as-judge evaluation instead of the ragas package
(which brings back LangChain dependencies we removed).

Metrics computed:
- faithfulness     : Is the answer grounded in the retrieved sources? (0-1)
- answer_relevance : Does the answer actually address the question? (0-1)
- context_recall   : Do the sources contain information needed to answer? (0-1)
- overall_score    : Weighted average of the above

All judgements are made by Claude Haiku via the Anthropic API.
Falls back to a heuristic scorer if ANTHROPIC_API_KEY is not set.
"""
import os
import json
import logging
from typing import List, Dict, Optional
from dataclasses import dataclass, field, asdict

logger = logging.getLogger("korado.evaluation")

# ── Default test questions (Croatian) ────────────────────────────────────────
DEFAULT_TEST_QUESTIONS = [
    "Što misliš o budućnosti umjetne inteligencije?",
    "Kako si počeo s podcastom?",
    "Kakvo je tvoje mišljenje o obrazovnom sustavu u Hrvatskoj?",
    "Što te motivira svaki dan?",
    "Kakav je tvoj pogled na poduzetništvo u Hrvatskoj?",
]


@dataclass
class EvalSample:
    question: str
    answer: str
    contexts: List[str]  # retrieved source texts
    faithfulness: float = 0.0
    answer_relevance: float = 0.0
    context_recall: float = 0.0
    overall_score: float = 0.0
    error: Optional[str] = None


@dataclass
class EvalReport:
    total_questions: int
    avg_faithfulness: float
    avg_answer_relevance: float
    avg_context_recall: float
    avg_overall_score: float
    samples: List[dict] = field(default_factory=list)
    model_used: str = "heuristic"


def _judge_with_llm(question: str, answer: str, contexts: List[str]) -> Dict[str, float]:
    """Ask Claude Haiku to score the answer on three metrics."""
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return _heuristic_judge(question, answer, contexts)

    context_block = "\n\n".join(
        f"[Izvor {i+1}]: {c[:500]}" for i, c in enumerate(contexts)
    )

    prompt = f"""Evaluiraj kvalitetu RAG odgovora na sljedećem zadatku. Vrati SAMO JSON, bez objašnjenja.

PITANJE: {question}

ODGOVOR: {answer}

DOSTUPNI IZVORI:
{context_block}

Ocijeni tri metrike na skali 0.0 do 1.0:
1. faithfulness     - Je li odgovor utemeljen u izvorima? (0=izmišljeno, 1=potpuno utemeljeno)
2. answer_relevance - Odgovara li odgovor na pitanje? (0=promašen, 1=direktan odgovor)
3. context_recall   - Sadrže li izvori dovoljno informacija za odgovor? (0=nema ništa, 1=sve je u izvorima)

Vrati SAMO JSON:
{{"faithfulness": 0.0, "answer_relevance": 0.0, "context_recall": 0.0, "reasoning": "..."}}"""

    try:
        import anthropic as _anthropic
        client = _anthropic.Anthropic(api_key=api_key)
        msg = client.messages.create(
            model=os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001"),
            max_tokens=256,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = msg.content[0].text.strip()
        # Extract JSON from response
        import re
        match = re.search(r'\{.*\}', raw, re.DOTALL)
        if match:
            data = json.loads(match.group(0))
            return {
                "faithfulness": float(data.get("faithfulness", 0.5)),
                "answer_relevance": float(data.get("answer_relevance", 0.5)),
                "context_recall": float(data.get("context_recall", 0.5)),
            }
    except Exception as e:
        logger.warning("LLM judge error: %s — falling back to heuristic", e)

    return _heuristic_judge(question, answer, contexts)


def _heuristic_judge(question: str, answer: str, contexts: List[str]) -> Dict[str, float]:
    """Simple heuristic scorer when no LLM is available."""
    # Faithfulness: check if answer words appear in contexts
    answer_words = set(answer.lower().split())
    context_words = set(" ".join(contexts).lower().split())
    overlap = len(answer_words & context_words) / max(len(answer_words), 1)
    faithfulness = min(1.0, overlap * 2)  # Scale up a bit

    # Relevance: check if question keywords appear in answer
    q_words = set(w for w in question.lower().split() if len(w) > 3)
    a_words = set(answer.lower().split())
    relevance = min(1.0, len(q_words & a_words) / max(len(q_words), 1))

    # Context recall: does any source have non-trivial content?
    context_recall = 1.0 if any(len(c) > 100 for c in contexts) else 0.0

    return {
        "faithfulness": round(faithfulness, 3),
        "answer_relevance": round(relevance, 3),
        "context_recall": round(context_recall, 3),
    }


def evaluate(
    questions: Optional[List[str]] = None,
    korado_only: bool = True,
) -> EvalReport:
    """Run evaluation over a set of questions.

    Args:
        questions: List of test questions. Defaults to DEFAULT_TEST_QUESTIONS.
        korado_only: Whether to restrict retrieval to Korado-filtered episodes.

    Returns:
        EvalReport with per-question scores and averages.
    """
    from .rag import ask as rag_ask

    questions = questions or DEFAULT_TEST_QUESTIONS
    samples: List[EvalSample] = []

    api_key = os.getenv("ANTHROPIC_API_KEY")
    model_used = "claude-haiku (LLM judge)" if api_key else "heuristic"

    for q in questions:
        logger.info("Evaluating: %s", q[:60])
        try:
            result = rag_ask(q, korado_only=korado_only)
            answer = result.get("answer", "")
            # Extract plain text from source objects
            raw_sources = result.get("sources", [])
            contexts = []
            for s in raw_sources:
                if isinstance(s, dict):
                    contexts.append(s.get("answer", s.get("text", str(s))))
                else:
                    contexts.append(str(s))

            scores = _judge_with_llm(q, answer, contexts)
            overall = round(
                scores["faithfulness"] * 0.4
                + scores["answer_relevance"] * 0.4
                + scores["context_recall"] * 0.2,
                3,
            )
            sample = EvalSample(
                question=q,
                answer=answer,
                contexts=contexts,
                faithfulness=scores["faithfulness"],
                answer_relevance=scores["answer_relevance"],
                context_recall=scores["context_recall"],
                overall_score=overall,
            )
        except Exception as e:
            logger.error("Eval error for %r: %s", q, e)
            sample = EvalSample(
                question=q, answer="", contexts=[], error=str(e)
            )

        samples.append(sample)

    scored = [s for s in samples if not s.error]
    n = max(len(scored), 1)

    report = EvalReport(
        total_questions=len(questions),
        avg_faithfulness=round(sum(s.faithfulness for s in scored) / n, 3),
        avg_answer_relevance=round(sum(s.answer_relevance for s in scored) / n, 3),
        avg_context_recall=round(sum(s.context_recall for s in scored) / n, 3),
        avg_overall_score=round(sum(s.overall_score for s in scored) / n, 3),
        samples=[asdict(s) for s in samples],
        model_used=model_used,
    )

    logger.info(
        "Eval complete — overall=%.3f faithfulness=%.3f relevance=%.3f recall=%.3f",
        report.avg_overall_score,
        report.avg_faithfulness,
        report.avg_answer_relevance,
        report.avg_context_recall,
    )
    return report
