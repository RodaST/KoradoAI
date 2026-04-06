# 09 — Roadmap

## Current State (April 2026)

- 3 episodes ingested, ~450 QA pairs, 174 knowledge facts
- Streaming chat with conversation memory (10-turn Redis)
- Hybrid retrieval (vector + keyword), MMR, cross-encoder reranking
- Knowledge facts injection in every answer
- Groq Whisper transcription (~30s per episode)
- Claude Haiku for QA extraction, knowledge extraction, suggestions
- ChatGPT-inspired UI with dark sidebar, streaming, suggestions
- Speaker diarization available (pyannote, requires HF_TOKEN)
- Prometheus + Grafana monitoring (no dashboards configured yet)
- Docker Compose single-host deployment

---

## Priority 1: Fix Known Bugs (Days 1-7)

These are correctness issues that affect every query right now.

### 1.1 — Incremental Index Build

**Problem:** `build_index()` re-embeds ALL QA pairs on every ingestion.

**Fix:** Change the SQL query to only process rows where `embedding IS NULL`:
```python
cur.execute("SELECT id, question, answer FROM qa_pairs WHERE embedding IS NULL")
```
Estimated time: 30 minutes. Impact: 10x faster re-indexing at scale.

### 1.2 — Session-Aware Cache

**Problem:** Redis cache key ignores `session_id`. Cached answers are served to follow-up questions in different conversation contexts.

**Fix:** Skip cache for session-aware queries (when `conversation_context` is not None).
Estimated time: 1 hour. Impact: correct conversational behavior.

### 1.3 — Session Persistence Across Page Reloads

**Problem:** `SESSION_ID = crypto.randomUUID()` on every page load destroys conversation history on refresh.

**Fix:** Store in `localStorage` and retrieve on load.
Estimated time: 30 minutes. Impact: conversations survive page reloads.

### 1.4 — Async Suggestions Generation

**Problem:** Suggestions call blocks the response by ~0.8s.

**Fix:** Send the answer first as `data: {"token": ...}` events, then send suggestions as a final `data: {"suggestions": [...]}` event after the answer stream closes. The suggestions call happens concurrently with the user reading the answer.
Estimated time: 2 hours. Impact: perceived latency drops by ~0.8s.

### 1.5 — tsvector Language Fix

**Problem:** `segments.text_tsvector` uses `'english'` language config, incorrectly stemming Croatian.

**Fix:** Migration to change the generated column to `'simple'`.
Estimated time: 1 hour (write migration + apply to existing data).

---

## Priority 2: Retrieval Quality Improvements (Weeks 2-4)

These directly improve answer quality and should be done before scaling to more episodes.

### 2.1 — Pre-Computed Episode Summaries

Create `episode_summaries` table. Add Step J to the ingestion pipeline to generate and store a structured summary per episode. Update summary-mode RAG to use stored summaries instead of raw segments.

Expected outcome: summary quality improves dramatically (from 4% of content to full coverage). Summary query cost drops to $0 (DB lookup).

Estimated time: 1 day (table + ingestion step + RAG integration).

### 2.2 — Opinion Intent Classification

Add `opinion` intent type: when a user asks "što Korado misli o..." or "kakav je stav prema...", retrieve from `knowledge_facts` first, use QA pairs as fallback. Currently all factual/opinion queries go through the same path.

Estimated time: 4 hours.

### 2.3 — Reciprocal Rank Fusion

Replace the current naive merge of vector + FTS results with RRF scoring. Documents appearing in both result sets get a natural score boost.

Estimated time: 2 hours.

### 2.4 — Cross-Encoder Reranking with Local Model

Replace the current LLM-based reranking with a local cross-encoder (`cross-encoder/ms-marco-MiniLM-L-6-v2`). Reduces reranking latency from ~1s (Claude API round-trip) to ~20ms (local inference). The model is 66MB.

Note: This cross-encoder is trained on English. For Croatian, using Claude Haiku is actually more accurate despite being slower. Keep the current approach until a Croatian-language cross-encoder is available, or fine-tune on Korado's data.

Estimated time: 3 hours.

### 2.5 — Segment-Layer Retrieval for Narrative Queries

Add a `narrative` intent type. For queries like "Ispričaj mi o Koradovom iskustvu s..." retrieve from `segments` (raw transcript) rather than `qa_pairs`. The segment layer captures stories and digressions that are never in Q&A form.

Estimated time: 4 hours.

---

## Priority 3: Knowledge Quality (Weeks 4-8)

These improve the depth and accuracy of Korado's knowledge base.

### 3.1 — Re-Extract Knowledge Facts with First-Person Statements

The current knowledge_facts use third-person statements ("Korado smatra..."). Change the extraction prompt to produce first-person statements ("Smatram..."). Re-run extraction on all 3 existing episodes. This improves how facts are injected into the persona prompt.

Estimated time: 2 hours (prompt change + re-run).

### 3.2 — Contradiction Detection

When extracting knowledge facts from a new episode, check if any new fact contradicts an existing fact on the same topic. Flag contradictions for review rather than silently adding conflicting beliefs.

```python
# After extracting facts from episode N:
for fact in new_facts:
    similar_existing = get_knowledge_by_embedding(embed(fact["statement"]), limit=3)
    if any(is_contradiction(fact, existing) for existing in similar_existing):
        fact["contradicts"] = existing["id"]
        flag_for_review(fact)
```

Estimated time: 1 day.

### 3.3 — Topic Cluster Taxonomy

Build a canonical topic list for Korado's content:
- Poduzetništvo (startup, biznis, investicije)
- Obitelj i vrijednosti (djeca, brak, životne vrijednosti)
- Tehnologija (AI, software, inovacije)
- Hrvatska (politika, kultura, društvo)
- Osobni razvoj (navike, produktivnost, motivacija)

Map extracted topics to canonical clusters. This enables "browse by topic" features and more precise retrieval.

Estimated time: 2 days (taxonomy + mapping logic + UI).

### 3.4 — Knowledge Base API

Expose `GET /knowledge?topic=poduzetništvo&type=opinion` — a read-only API for browsing Korado's structured knowledge. Useful for building external integrations (e.g., Korado's website, newsletters).

Estimated time: 4 hours.

---

## Priority 4: Evaluation Infrastructure (Weeks 8-12)

The system is currently blind. We don't know which queries fail, why they fail, or whether changes improve things.

### 4.1 — Query Trace Logging

Add `query_traces` table. Log every query with retrieval stats, latency breakdown, and answer metadata. Takes 30 minutes to implement.

### 4.2 — Grafana Dashboards

Build dashboards for:
- Request latency (p50, p95, p99) by endpoint
- Cache hit rate over time
- Confidence distribution by day
- Feedback positive rate by week
- Top 10 failed queries (by `top_sim < 0.25`)

Estimated time: 4 hours.

### 4.3 — Offline Evaluation Benchmark

Write 50 golden Q&A pairs manually from real episode content. Write 20 adversarial queries (off-topic, hallucination traps). Build `eval/run_eval.py`. Integrate into development workflow: run before any change to `rag.py`.

Estimated time: 1 week (writing golden queries is the bottleneck).

### 4.4 — Feedback Action Pipeline

Weekly automated report: top 20 negative-feedback queries with root cause classification. Manual review → action (ingest more content, tune prompt, fix intent classification).

---

## Priority 5: Scale and Polish (Month 3+)

### 5.1 — Ingest More Episodes

Target: 20+ episodes. The system's knowledge quality scales directly with episode count. Each new episode adds ~120 QA pairs and ~60 knowledge facts.

### 5.2 — Multi-Language Support

The UI and fallback messages are in Croatian. Claude can answer in other languages if asked. Currently there's no explicit handling for non-Croatian queries. Add language detection and either:
- Translate the query to Croatian before retrieval, then answer in the user's language
- Or instruct the system prompt to detect and match the user's language

### 5.3 — Redis Persistence

Configure Redis with `appendonly yes` (AOF persistence). Currently all cache and conversation memory is lost on Redis restart.

### 5.4 — Admin Authentication

Enable `ADMIN_TOKEN` via `.env`. Currently the admin panel is publicly accessible. Any user can see episode metadata, trigger reindexing, and view system metrics.

### 5.5 — Horizontal Worker Scaling

Add a second RQ worker instance for parallel episode ingestion. This is a single `docker compose scale worker=2` command and a config change in `docker-compose.yml`.

---

## Long-Term Vision (6+ Months)

### Korado Persona API

A public API that other products can use: "Ask Korado anything." Rate-limited, paid tier.

### Fine-Tuned Extraction Model

Train a small Croatian-language model specifically for QA extraction from this style of podcast. This would replace the Claude Haiku extraction calls with a local model, reducing per-episode ingestion cost to near $0.

### Voice Interface

The TTS system (`app/tts.py` with ElevenLabs) is already implemented. Adding a voice input pipeline (speech → text → RAG → TTS → audio stream) would enable a fully voice-based conversation with Korado.

### Multi-Persona Support

The architecture is designed for one podcast/persona but the data model supports multiple (`podcasts` table is the root). Adding a second podcast would require:
1. Separate diarization configuration per podcast
2. Separate knowledge fact extraction prompts (guest name)
3. UI toggle for podcast selection

---

## Decision Log

| Date | Decision | Reason | Alternative Considered |
|---|---|---|---|
| Early 2026 | Groq Whisper over local | 30s vs 40min. Free tier sufficient | Local GPU Whisper |
| Early 2026 | pgvector over Qdrant/Pinecone | Single DB, no extra infra, sufficient performance | Qdrant (faster but more complex) |
| Early 2026 | Claude Haiku for extraction | Best Croatian quality at low cost | GPT-4o-mini (worse Croatian) |
| Apr 2026 | speaker_filtered=TRUE default | Diarization unreliable without HF_TOKEN | Require HF_TOKEN for ingestion |
| Apr 2026 | RQ over Celery | Simpler, sufficient for current volume | Celery + Canvas for DAG support |
| Apr 2026 | SSE over WebSocket | Simpler, no connection management needed | WebSocket (overkill for one-directional stream) |
