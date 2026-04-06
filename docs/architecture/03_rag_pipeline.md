# 03 — RAG Pipeline

## Design Philosophy

This is not a generic RAG system. It is a **persona-bound knowledge retrieval system**. Every design decision must be evaluated against one question: does this help Korado answer more accurately and sound more like himself?

Consequences:
- Retrieval precision matters more than recall (returning wrong content = wrong persona)
- Answer generation must be grounded, not creative (hallucination = persona failure)
- Knowledge facts matter as much as segment retrieval (they capture Korado's worldview)
- Conversation context is mandatory, not optional (Korado remembers what he just said)

---

## Full Pipeline Diagram

```
User Question
      │
      ▼
┌─────────────────────────────────────────────────────────────┐
│  LAYER 1: QUERY PLANNING                                    │
│                                                             │
│  1a. Intent Classification                                  │
│      summary / factual / explanation / opinion              │
│                                                             │
│  1b. Episode Hint Extraction                               │
│      "epizoda 3" / "ep.2" / "#5" → force episode filter    │
│                                                             │
│  1c. Strategy Selection                                     │
│      factual → hybrid retrieval + rerank                   │
│      summary → chronological segments + episode summary     │
│      opinion → knowledge_facts priority                     │
│      explanation → wider context window + chain-of-thought  │
└───────────────────────┬─────────────────────────────────────┘
                        │
                        ▼
┌─────────────────────────────────────────────────────────────┐
│  LAYER 2: QUERY EXPANSION (when ENABLE_MULTI_QUERY=true)   │
│                                                             │
│  2a. HyDE (Hypothetical Document Embedding)                │
│      Generate a hypothetical answer → embed it             │
│      Use for retrieval instead of the raw question          │
│      Why: questions and answers live in different spaces    │
│                                                             │
│  2b. Multi-Query Rewrite                                    │
│      Generate 2 Croatian paraphrases of the question       │
│      Retrieve candidates for each, merge + deduplicate     │
│      Why: different wordings surface different results      │
└───────────────────────┬─────────────────────────────────────┘
                        │
                        ▼
┌─────────────────────────────────────────────────────────────┐
│  LAYER 3: HYBRID RETRIEVAL                                  │
│                                                             │
│  3a. Vector Search (pgvector cosine)                       │
│      Query: qa_pairs.embedding <=> query_vec               │
│      Filter: korado_only → speaker_filtered = TRUE         │
│      Returns: TOP_K × 2 candidates                         │
│                                                             │
│  3b. Full-Text Search (tsvector)                           │
│      plainto_tsquery('simple', question)                   │
│      On: qa_pairs.question || qa_pairs.answer              │
│      Returns: up to TOP_K candidates                       │
│                                                             │
│  3c. Merge + Deduplicate by qa_pair.id                    │
│      Vector-only candidates score × 0.7                   │
│      FTS-only candidates score × 0.3                      │
│      Appearing in both: max(vector_score, 0.5) + 0.3      │
└───────────────────────┬─────────────────────────────────────┘
                        │
                        ▼
┌─────────────────────────────────────────────────────────────┐
│  LAYER 4: MMR SELECTION                                     │
│                                                             │
│  Maximal Marginal Relevance with lambda=MMR_LAMBDA (0.5)   │
│  Picks TOP_K items that are:                               │
│    - Relevant to the query                                  │
│    - Diverse from each other                               │
│  Why: Without MMR, you get 5 near-identical passages       │
│       from the same 30-second segment                      │
└───────────────────────┬─────────────────────────────────────┘
                        │
                        ▼
┌─────────────────────────────────────────────────────────────┐
│  LAYER 5: CROSS-ENCODER RERANKING                          │
│                                                             │
│  Current: _rerank_candidates() — uses Claude Haiku to       │
│  score each candidate's relevance to the question          │
│                                                             │
│  Proposed improvement: use a dedicated cross-encoder model  │
│  (ms-marco-MiniLM-L-6-v2 or similar) for ~20ms reranking  │
│  vs ~1s Claude API call                                    │
│                                                             │
│  Output: reordered candidates, same set, different order   │
└───────────────────────┬─────────────────────────────────────┘
                        │
                        ▼
┌─────────────────────────────────────────────────────────────┐
│  LAYER 6: CONTEXT ASSEMBLY                                  │
│                                                             │
│  6a. Token-Aware Context Packing                           │
│      Current: MAX_CONTEXT_CHARS=2200 (char limit, naive)   │
│      Better: count estimated tokens, pack greedily         │
│      Group by episode to preserve narrative coherence      │
│                                                             │
│  6b. Knowledge Facts Injection                             │
│      get_knowledge_by_embedding(query_vec, limit=5)        │
│      Semantic search on knowledge_facts.embedding          │
│      Injected as "Moje poznate činjenice i stavovi:"       │
│      BEFORE the QA context in the prompt                   │
│                                                             │
│  6c. Conversation Memory Injection                         │
│      Last N turns from Redis (session_id keyed)            │
│      Prepended to the user message                         │
│      Format: "Prethodna pitanja:\n[Q1]\n[A1]\n..."         │
└───────────────────────┬─────────────────────────────────────┘
                        │
                        ▼
┌─────────────────────────────────────────────────────────────┐
│  LAYER 7: ANSWER GENERATION                                 │
│                                                             │
│  System prompt: Korado persona + grounding rules           │
│  User message: conversation context + knowledge facts       │
│              + retrieved QA pairs + user question          │
│                                                             │
│  Backends (LLM_BACKEND env):                               │
│    claude   → streaming via Anthropic SDK                  │
│    openai   → streaming via OpenAI SDK                     │
│    ollama   → streaming via local API                      │
│                                                             │
│  Streaming: tokens yield via _generate_stream()            │
│  Non-streaming: full response via _generate()              │
└───────────────────────┬─────────────────────────────────────┘
                        │
                        ▼
┌─────────────────────────────────────────────────────────────┐
│  LAYER 8: POST-PROCESSING                                   │
│                                                             │
│  8a. Answer Validation                                      │
│      _validate_answer(): checks for hallucination signals  │
│      Flags answers with suspiciously low source overlap    │
│                                                             │
│  8b. Confidence Classification                             │
│      Based on top_sim: strong / moderate / weak            │
│      Also uses retrieval_mode thresholds                   │
│                                                             │
│  8c. Suggestions Generation                                │
│      Claude Haiku: 3 follow-up questions in Croatian       │
│      Async: should not block the response                  │
│                                                             │
│  8d. Cache Write                                           │
│      Redis SETEX: key=hash(question), TTL=3600s            │
└─────────────────────────────────────────────────────────────┘
```

---

## Query Intent Classification

The `_classify_query_intent()` function determines which retrieval path to use.

```python
# Current logic (simplified)
if any keyword in SUMMARY_INTENT_KEYWORDS:  → "summary"
if starts with ["opisi", "ispričaj", ...]:  → "summary"
if any keyword in EXPLANATION_KEYWORDS:    → "explanation"
if len(words) >= 18 and questions <= 1:    → "summary"
else:                                       → "factual"
```

**Current gap:** There is no "opinion" intent. Questions like "Što Korado misli o..." or "Kakav je Koradov stav prema..." should trigger a knowledge-facts-first retrieval path, not standard QA retrieval. Korado's opinions are better captured in `knowledge_facts` than in `qa_pairs`.

**Proposed intent additions:**

| Intent | Trigger Examples | Strategy |
|---|---|---|
| `factual` | "Gdje je Korado studirao?" | Standard hybrid retrieval |
| `opinion` | "Što misli o AI?" "Kakav je stav..." | knowledge_facts first, QA as fallback |
| `summary` | "Sumiraj", "o čemu se govori" | Chronological segments + stored summary |
| `explanation` | "Zašto je...", "Kako funkcionira..." | Wider context, chain-of-thought |
| `narrative` | "Ispričaj mi o...", "Kako je..." | Segment-layer retrieval (not QA layer) |

---

## Summary Mode: Current vs Improved

### Current

1. Detect "summary" intent
2. Query DB for episodes (`speaker_filtered = TRUE`)
3. Fetch `SUMMARY_CHRON_LIMIT=25` segments chronologically
4. Divide 25 by number of episodes → 8 segments per episode
5. Send raw segments to LLM
6. LLM generates summary

**Problem:** 8 segments out of ~200 = 4% of the episode. Summary quality is low.

### Improved

Pre-compute episode summaries at ingestion time (step J in the improved pipeline):

```sql
CREATE TABLE episode_summaries (
    id SERIAL PRIMARY KEY,
    episode_id INTEGER REFERENCES episodes(id) UNIQUE,
    summary_short TEXT,    -- 2-3 sentences
    summary_long TEXT,     -- 500-800 words, structured
    topics TEXT[],         -- extracted topic list
    key_opinions JSONB,    -- {topic: opinion} pairs
    generated_at TIMESTAMP DEFAULT NOW()
);
```

On a summary query:
1. If a stored summary exists → return it directly (no LLM call needed)
2. If not → generate from segments and store for next time

For "all episodes" queries, join all `summary_long` fields and ask LLM to cross-compare. Much cheaper and faster.

---

## Retrieval Layer Comparison

The system has TWO retrieval layers that are used in different contexts:

| Layer | Source | When Used | What It Captures |
|---|---|---|---|
| QA Layer | `qa_pairs.embedding` | Factual queries, opinions | Structured knowledge: what Korado explicitly said in response to a question |
| Segment Layer | `segments.embedding` | Summary queries, narratives | Raw narrative: stories, digressions, context, anything not Q&A format |
| Knowledge Facts | `knowledge_facts.embedding` | Injected into all answers | Structured beliefs: Korado's persistent views on topics |

Most RAG systems have only one layer. Having all three is architecturally sound. The gap is that the segment layer is not used enough — it's only accessed in summary mode. For narrative questions ("Tell me about Korado's time in..."), segment retrieval would outperform QA retrieval.

---

## The Cache Problem

Current cache key: `hash(question + korado_only)` → ignores `session_id`.

This is wrong. Consider:

```
Turn 1: "Što misliš o startupu?" → answer cached
Turn 2: "A što je s financiranjem?" → new question, not cached
Turn 3: "Što misliš o startupu?" → cache HIT, returns turn-1 answer
```

But the user in turn 3 is asking in the context of turn 2's conversation about financing. The cached answer is the right text but the wrong context.

**Proposed fix:** Cache answers only for `session_id = "default"` (stateless queries). For session-aware queries, skip the cache entirely and always generate fresh.

```python
cache_key = None
if redis_client and (session_id == "default" or not conversation_context):
    cache_key = f"qa:v2:{hashlib.md5((question + str(korado_only)).encode()).hexdigest()}"
```

This preserves caching for the most common case (single questions without session) while keeping conversation-aware queries fresh.

---

## Hybrid Search Scoring (Current vs Proposed)

### Current
Vector results and FTS results are merged by deduplication only — no weighted scoring. A document that appears in both lists just gets deduplicated; it doesn't get a score boost.

### Proposed: Reciprocal Rank Fusion (RRF)

RRF is a parameter-free fusion method that works well across modalities:

```python
def rrf_score(rank: int, k: int = 60) -> float:
    return 1.0 / (k + rank)

# For each candidate:
score = rrf_score(vector_rank) + rrf_score(fts_rank)
# If only in one list: just that list's score
# If in both: sum of both scores (natural boost)
```

This naturally elevates candidates that appear in both lists without requiring calibration of separate weights.

---

## Context Packing Strategy

### Current
`MAX_CONTEXT_CHARS = 2200` — naive character limit. The last context item may be truncated mid-sentence.

### Proposed: Greedy Token-Aware Packing

```python
def pack_context(candidates: list, max_tokens: int = 800) -> str:
    packed = []
    token_count = 0
    
    # Group by episode to preserve narrative coherence
    by_episode = group_by_episode(candidates)
    
    for ep_title, ep_candidates in by_episode.items():
        ep_block = f"=== {ep_title} ===\n"
        for c in ep_candidates:
            snippet = f"[PITANJE] {c['question']}\n[ODGOVOR] {c['answer']}\n"
            estimated_tokens = len(snippet.split()) * 1.3
            if token_count + estimated_tokens > max_tokens:
                break
            ep_block += snippet
            token_count += estimated_tokens
        packed.append(ep_block)
    
    return "\n\n".join(packed)
```

This ensures:
1. Context is never cut mid-sentence
2. Related content from the same episode is grouped
3. Episode context headers tell the LLM where information comes from

---

## Multi-Step Generation (Draft → Critique → Refine)

For high-stakes queries or when confidence is borderline, use a two-step generation:

```python
def generate_with_critique(system, user, context):
    # Step 1: Draft
    draft = _generate(system, user)
    
    # Step 2: Self-critique (same or smaller model)
    critique_prompt = f"""
    Pogledaj ovaj odgovor i provjeri:
    1. Je li sve navedeno prisutno u kontekstu? (kontekst: {context[:500]})
    2. Ima li ikakvih tvrdnji koje nisu u kontekstu?
    3. Zvuči li odgovor kao Korado ili kao AI?
    
    Odgovor: {draft}
    
    Ako je sve točno, vrati originalni odgovor. 
    Ako treba ispraviti, vrati ispravljenu verziju.
    """
    return _generate(CRITIQUE_SYSTEM, critique_prompt)
```

This should only run when:
- `top_sim` is borderline (between `CONF_WEAK` and `CONF_STRONG`)
- Answer validation flags potential hallucination
- User's query contains specific claims that need verification

It adds ~1-2 seconds per query but significantly reduces hallucination on borderline cases.

---

## Hallucination Detection

Current `_validate_answer()` does basic checks. The full hallucination detection pipeline should check:

1. **Source overlap:** Does the answer contain claims not in any retrieved source?
2. **Name injection:** Does the answer introduce people/places not in the context?
3. **Temporal errors:** Does the answer state dates/years not supported by sources?
4. **Confident hedging mismatch:** Does the answer state something definitively that the source expressed as uncertain?

For Croatian, this is harder because NLP tools are limited. The pragmatic approach: use Claude Haiku as a judge with a structured prompt, triggered only when `top_sim < CONF_STRONG`.
