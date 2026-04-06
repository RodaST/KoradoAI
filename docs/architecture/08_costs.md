# 08 — Cost Optimization

## Cost Map

Every dollar spent in this system falls into one of four buckets:

```
Ingestion (per episode)
  ├── Transcription: Groq API or local GPU
  ├── QA Extraction: Claude Haiku (batched)
  ├── Knowledge Extraction: Claude Haiku (batched)
  ├── Contextual Enrichment: Claude Haiku (per chunk, if enabled)
  └── Embeddings: Local sentence-transformers ($0)

Query Serving (per query)
  ├── Answer Generation: Claude Haiku/Sonnet or local
  ├── Suggestions Generation: Claude Haiku (per query)
  ├── Hallucination Check: Claude Haiku (optional, per flagged query)
  └── Embeddings: Local sentence-transformers ($0)

Infrastructure (fixed monthly)
  ├── Server/VM: depends on host
  ├── Groq API: free tier or $0.111/hr audio
  └── Redis, Postgres: included in VM cost
```

---

## Per-Episode Ingestion Cost (60-minute podcast)

| Step | Tool | Input | Output | Cost |
|---|---|---|---|---|
| Transcription | Groq free tier | 60 min audio | ~12,000 words | $0 (within 7200s/hr) |
| Transcription | Groq paid | 60 min audio | ~12,000 words | $6.66 (60min × $0.111/hr) |
| Transcription | Local CPU Whisper | 60 min audio | ~12,000 words | $0 (electricity) |
| QA Extraction | Claude Haiku | ~200 segments, 10/batch = 20 batches | ~120 QA pairs | ~$0.04 |
| Knowledge Extraction | Claude Haiku | ~200 segments, 8/batch = 25 batches | ~60 facts | ~$0.03 |
| Contextual Enrichment | Claude Haiku | ~200 chunks × 120 tokens | 120 tok output | ~$0.01 (optional) |
| Embeddings | Local | 320 texts (segments + QA) | 384d vectors | $0 |
| Summary Generation | Claude Haiku | ~25 segments | 600 word summary | ~$0.003 |
| **Total (Groq free)** | | | | **~$0.08** |
| **Total (Groq paid)** | | | | **~$6.75** |

**Key insight:** Stay on Groq free tier by spreading ingestion across the hour. 7200 seconds/hour limit = 2 hours of audio per hour. A 60-minute podcast needs only 60 seconds of quota, so you can ingest 2 episodes per hour without hitting limits.

---

## Per-Query Cost

| Step | Tool | Tokens (est.) | Cost |
|---|---|---|---|
| Query embedding | Local | — | $0 |
| pgvector retrieval | Postgres | — | $0 |
| Answer generation | Claude Haiku | ~1500 input + 500 output | ~$0.00065 |
| Suggestions | Claude Haiku | ~600 input + 200 output | ~$0.00020 |
| Hallucination check | Claude Haiku (optional) | ~800 input + 100 output | ~$0.00012 |
| **Total per query (no cache)** | | | **~$0.00085** |
| **Total per query (cache hit)** | | | **$0** |

At $0.00085/query, 10,000 queries/month = **$8.50/month** in LLM costs.
At 30% cache hit rate: 7,000 LLM calls × $0.00085 = **$5.95/month**.

This is very low. The main cost driver is infrastructure (server), not LLM calls.

---

## Where to Spend vs Save

### Spend More (Quality Is Worth It)

**Answer generation model:** Upgrading from Claude Haiku to Claude Sonnet 4.6 for answer generation costs ~6x more per query ($0.0055 vs $0.00085 total) but meaningfully improves persona fidelity and answer depth. For a system where answer quality is the product, this is worth it.

**Summary generation at ingestion:** Claude Sonnet for episode summaries (run once) vs Claude Haiku (run on every summary query). Cost difference: $0.03 per episode summary vs $0.003 × N queries. Break-even at 10 summary queries per episode. Correct tradeoff: pay more once at ingestion time.

**Knowledge extraction model:** Consider Claude Sonnet for knowledge extraction. The quality of extracted facts directly determines the quality of answers. Higher quality at ingestion = better answers forever.

### Save More (Current Over-Spending)

**Suggestions generation (currently synchronous):** The suggestions call ($0.00020/query) adds 0.5-1s of latency for low-value UX. Make it async — users can read the answer while suggestions load. No change in cost, but perceived latency improves.

**Contextual enrichment (optional, high cost for marginal gain):** The `_contextual_enrich()` function calls Claude Haiku for every chunk at index build time. At 200 chunks per episode × 20 episodes = 4,000 API calls = ~$0.80 one-time cost. Enable only when re-indexing with the improved architecture, not on every build.

**Cache the right things:** The current cache key ignores session_id (as discussed in 03_rag_pipeline.md). Fixing this will reduce cache hits for conversational queries — and that's correct, because those queries should not be cached. The trade-off is acceptable: pay slightly more for correct conversational behavior.

---

## Caching Strategy

### Layer 1: Redis Answer Cache (Current)

- Key: `hash(question + korado_only)`
- TTL: 3600 seconds
- Hit rate target: 20-40%
- Fix needed: exclude session-aware queries from cache

### Layer 2: Semantic Cache (Proposed)

Cache answers by semantic similarity, not exact string match. Two users asking "Što Korado misli o biznisu?" and "Kakav je Koradov stav prema poslovanju?" get the same answer:

```python
class SemanticCache:
    SIMILARITY_THRESHOLD = 0.92  # very high — must be near-identical
    
    def get(self, query_vec, korado_only: bool):
        # Search Redis index of past query embeddings
        # Return cached answer if similarity > threshold
        pass
    
    def set(self, query_vec, answer: dict, korado_only: bool):
        # Store (query_embedding, answer) in Redis
        # With TTL and LRU eviction
        pass
```

Implementation: use `redis-stack` (includes Redis Vector Search) or a separate FAISS index in the web process.

Expected cache hit rate improvement: +15% (from 20% to 35%).

### Layer 3: Episode Summary Cache (Proposed)

Pre-computed episode summaries in `episode_summaries` table. Every summary query is a DB lookup, not an LLM call. Cost reduction for summary queries: 100%.

---

## Model Routing Strategy

Not all queries need the same model. Route based on query complexity:

```python
def select_model(intent: str, top_sim: float, conversation_depth: int) -> str:
    # Cheap: simple factual with high retrieval confidence
    if intent == "factual" and top_sim > 0.5 and conversation_depth <= 1:
        return "claude-haiku-4-5-20251001"  # $0.25/$1.25 per MTok
    
    # Medium: opinion/belief questions where nuance matters
    if intent in ("opinion", "belief") or conversation_depth > 3:
        return "claude-haiku-4-5-20251001"  # same, but with more tokens
    
    # Expensive: summaries, explanations, or low-confidence answers
    if intent == "summary" or top_sim < 0.35:
        return "claude-sonnet-4-6"  # $3/$15 per MTok — worth it for quality
    
    return "claude-haiku-4-5-20251001"
```

This keeps the average cost close to Haiku while using Sonnet only where the quality difference is meaningful.

---

## Infrastructure Cost Reduction

### Current Architecture (All on One VM)

A typical small VM for this workload:
- 4 vCPU, 8GB RAM, 20GB SSD
- ~$15-30/month (DigitalOcean, Hetzner, etc.)

The SentenceTransformer model (480MB) lives in worker RAM. The worker uses 1.5-2GB at peak. Postgres uses 500MB-1GB. Web uses 200MB. Total: ~3GB comfortable.

### When to Scale

**Bottleneck 1: Worker processing time**
Multiple ingestion jobs queued = long wait. Solution: add a second RQ worker instance. Doubles worker capacity at $0 additional software cost, ~$15/month for a second small VM if needed.

**Bottleneck 2: Database query latency**
As QA pairs grow (50+ episodes = 6,000+ QA pairs), pgvector ANN search may slow. Switch IVFFlat to HNSW on `qa_pairs.embedding`. HNSW has better recall at similar latency for this scale. Already implemented on `knowledge_facts`, needs to be added to `qa_pairs`.

**Bottleneck 3: Concurrent users**
FastAPI with uvicorn handles async requests well. The blocking operations (embedding, pgvector) are the bottleneck. At >100 concurrent users, consider:
- Separate embedding service (separate process with the SentenceTransformer model)
- Connection pool tuning (asyncpg instead of psycopg2)

---

## Monthly Cost Estimate at Scale

| Scenario | Episodes | Queries/month | Infra | LLM | Total |
|---|---|---|---|---|---|
| Development | 5 | 500 | $15 | $0.50 | **$15.50** |
| Small audience | 20 | 5,000 | $25 | $4.25 | **$29.25** |
| Growing podcast | 50 | 20,000 | $40 | $17 | **$57** |
| Established show | 200 | 100,000 | $80 | $60 | **$140** |

Note: Ingestion costs are one-time per episode and included in "LLM" estimate. Groq transcription is on free tier at these volumes.

The system is very cost-efficient. At established scale (200 episodes, 100K queries/month), total cost is under $150/month — less than a single Anthropic API overage on a poorly optimized system.
