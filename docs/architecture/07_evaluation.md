# 07 — Evaluation System

## Why Evaluation Matters Here

In a standard RAG system, "does it answer correctly?" is a matter of fact. In a persona-bound system like Korado AI, it is a matter of accuracy AND authenticity. A technically correct answer that sounds nothing like Korado is a failure. An answer that sounds perfectly like Korado but contains a fabricated opinion is a worse failure.

The evaluation system must measure both dimensions.

---

## What Is Currently Tracked

### Structured Metrics (Prometheus)

```python
REQUEST_COUNT    # by method, endpoint, http_status
REQUEST_LATENCY  # by endpoint (histogram)
WORKER_JOB_SUCCEEDED / WORKER_JOB_FAILED  # by job type
```

### Unstructured Logs

The system logs:
- Cache hit/miss per question
- Intent classification result
- Number of candidates retrieved
- Top similarity score
- Answer generation backend used
- Low-quality queries to `system_metrics` (when `top_sim < MIN_SIM_THRESHOLD`)

### User Feedback

`POST /feedback` with `{question, answer, rating: "up"|"down", comment}` → stored in `feedback` table.

Currently: collected but not acted upon. The feedback data sits in the database unused.

---

## What Needs to Be Tracked

### Per-Query Trace

Every query should produce a structured trace record:

```python
{
    "query_id": "uuid",
    "session_id": "uuid",
    "question": "...",
    "intent": "factual",
    "retrieval_mode": "hybrid",
    "num_candidates": 8,
    "num_after_mmr": 5,
    "top_similarity": 0.68,
    "knowledge_facts_count": 3,
    "conversation_turns_used": 2,
    "llm_backend": "claude",
    "model": "claude-haiku-4-5-20251001",
    "answer_length_chars": 423,
    "confidence_label": "utemeljeno",
    "latency_ms": {
        "embedding": 45,
        "retrieval": 12,
        "reranking": 320,
        "generation": 1840,
        "suggestions": 680,
        "total": 2897
    },
    "cache_hit": false,
    "answer_hash": "md5...",
    "created_at": "2026-04-05T14:23:11Z"
}
```

Store in a `query_traces` table:

```sql
CREATE TABLE query_traces (
    id              SERIAL PRIMARY KEY,
    query_id        UUID DEFAULT uuid_generate_v4(),
    session_id      TEXT,
    question        TEXT NOT NULL,
    answer          TEXT,
    intent          VARCHAR(50),
    top_similarity  FLOAT,
    confidence      VARCHAR(50),
    latency_ms      JSONB,
    llm_backend     VARCHAR(50),
    model           VARCHAR(100),
    cache_hit       BOOLEAN DEFAULT FALSE,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX idx_query_traces_created ON query_traces(created_at DESC);
CREATE INDEX idx_query_traces_confidence ON query_traces(confidence);
CREATE INDEX idx_query_traces_intent ON query_traces(intent);
```

---

## Metrics to Monitor

### Retrieval Quality

**Top similarity distribution:** Plot histogram of `top_sim` across all queries. A healthy system has most queries above 0.45. If the distribution shifts left (more queries below 0.3), retrieval is degrading — usually means embeddings are stale or new topics are not covered.

```sql
SELECT 
    CASE 
        WHEN top_similarity >= 0.45 THEN 'strong'
        WHEN top_similarity >= 0.25 THEN 'moderate'
        ELSE 'weak'
    END as confidence_bucket,
    COUNT(*) as count,
    ROUND(100.0 * COUNT(*) / SUM(COUNT(*)) OVER (), 1) as pct
FROM query_traces
WHERE created_at > NOW() - INTERVAL '7 days'
GROUP BY 1 ORDER BY 1;
```

**No-answer rate:** Queries where `top_sim < MIN_SIM_THRESHOLD` (currently 0.2). These users got nothing useful. Target: <5% of queries.

**Cache hit rate:** Should be 20-40% for a mature system. Below 10% means users are asking diverse questions (good, but expensive). Above 60% means the question space is narrow or something is wrong with query diversity.

---

### Answer Quality

**User feedback ratio:** `up` vs `down` votes, by intent type, by episode, by day. Target: >80% positive.

**Answer length distribution:** Very short answers (<100 chars) or very long answers (>2000 chars) are signals of quality issues. Short = the system gave up. Long = the system is rambling.

**Confidence label distribution:** Weekly breakdown of `strong / moderate / weak / summary / error`. "Weak" increasing = retrieval degrading. "Error" increasing = something is broken.

---

### Operational Metrics

| Metric | Target | Alert if |
|---|---|---|
| p95 latency `/ask/stream` | <3s to first token | >5s |
| p95 latency `/ask` | <8s | >15s |
| Worker job success rate | >95% | <90% |
| Ingestion duration (60min ep) | <10min | >30min |
| Cache hit rate | 20-40% | <5% or >70% |
| No-answer rate | <5% | >15% |
| Feedback positive rate | >75% | <60% |

---

## Hallucination Detection

### Approach 1: Source Overlap Check (Current, Basic)

`_validate_answer()` in `rag.py` checks if key phrases from the answer appear in the retrieved context. If the answer mentions facts not in any source, it flags the answer.

This is a recall-based check: it catches the obvious case of the LLM generating a completely fabricated answer. It does not catch subtle hallucinations (wrong dates, misattributed opinions, invented emphases).

### Approach 2: LLM-as-Judge (Proposed)

For answers with borderline confidence (`top_sim` between 0.25 and 0.45):

```python
JUDGE_SYSTEM = """Ti si nepristrani evaluator. Procijeni je li odgovor utemeljen
isključivo na priloženom kontekstu ili sadrži izmišljene informacije."""

JUDGE_USER = """
Kontekst:
{context}

Odgovor:
{answer}

Procijeni:
1. Je li svaka tvrdnja u odgovoru prisutna u kontekstu? (da/ne)
2. Ima li tvrdnji koje su plauzibilne ali NISU u kontekstu? (nabroji ih ili "nema")
3. Ocjena utemeljenosti: "visoka", "srednja", "niska"

Vrati JSON: {"grounded": true/false, "suspicious_claims": [...], "score": "high/medium/low"}
"""
```

This runs asynchronously after the answer is delivered. The result is stored in `query_traces.hallucination_score`. High-scoring queries are surfaced in the admin dashboard for manual review.

**Cost:** ~$0.0001 per flagged query. Running it on all queries would cost $0.0001 × 1000 queries = $0.10/day. Acceptable.

### Approach 3: Semantic Entailment (Future)

Use a lightweight NLI (Natural Language Inference) model to check if the answer is entailed by the context. Models like `cross-encoder/nli-deberta-v3-small` can do this in <50ms locally. This is the most principled approach but requires Croatian language support, which is limited.

---

## Feedback Loop Design

The feedback data (thumbs up/down) should actively improve the system:

### Weekly Feedback Review

Every week, run:

```sql
SELECT 
    qt.question,
    qt.answer,
    qt.top_similarity,
    qt.intent,
    f.rating,
    f.comment
FROM feedback f
JOIN query_traces qt ON qt.question = f.question
WHERE f.created_at > NOW() - INTERVAL '7 days'
  AND f.rating = 'down'
ORDER BY f.created_at DESC;
```

Review the top 20 negative-feedback queries manually. Common patterns:
- **Wrong intent classification** → tune intent keywords
- **Low similarity + wrong answer** → need more QA pairs on that topic
- **Hallucinated facts** → tune system prompt grounding rules
- **Answer too long/short** → tune `max_tokens` or add length instruction
- **Out-of-character tone** → tune persona prompt

### QA Pair Promotion

When a user rates an answer positively AND the answer contains novel content (not already in QA pairs), consider adding it as a synthetic QA pair to improve future retrieval. This is a manual step for now.

### Automatic Re-ingestion Trigger

If a query's `top_sim < 0.25` and the same topic appears in 5+ consecutive queries, this signals a coverage gap. Trigger an alert to ingest more episodes on that topic.

---

## Evaluation Benchmark (Offline)

For testing prompt changes and retrieval improvements, maintain an offline test set:

```
eval/
├── golden_queries.jsonl     — 50 manually written Q&A pairs from real episodes
├── negative_queries.jsonl   — 20 questions that should get in-character refusals
└── run_eval.py              — runs all queries, scores against golden answers
```

### Golden Query Format

```json
{
    "question": "Što Korado misli o balans između posla i obitelji?",
    "expected_topics": ["obitelj", "posao", "balans"],
    "must_contain": ["obitelj"],
    "must_not_contain": ["AI", "tehnologija"],
    "min_similarity": 0.4,
    "episode_hint": null
}
```

### Scoring

```python
def score_answer(answer: str, golden: dict) -> dict:
    return {
        "contains_required_topics": all(t in answer.lower() for t in golden["must_contain"]),
        "avoids_forbidden_topics": not any(t in answer.lower() for t in golden["must_not_contain"]),
        "length_ok": 50 < len(answer) < 1500,
        "first_person": answer.lower().startswith(("ja ", "mislim", "smatram", "imam", "bio sam")),
        "in_croatian": detect_language(answer) == "hr",
    }
```

Run `python eval/run_eval.py` before merging any change to `rag.py` or `05_prompting.md`.

---

## Continuous Improvement Pipeline

```
User asks question
       │
       ▼
Answer generated + trace stored
       │
       ├── User rates: thumbs up/down
       │        │
       │        ▼
       │   Weekly review: analyze negative feedback
       │        │
       │        ▼
       │   Classify root cause:
       │     • intent error → tune keywords
       │     • coverage gap → ingest more content
       │     • hallucination → tune prompt
       │     • persona failure → tune persona prompt
       │
       └── Automatic: hallucination check (async)
                │
                ▼
           Flag for review if score = "low"
                │
                ▼
           Admin dashboard shows flagged queries
```
