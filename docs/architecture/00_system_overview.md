# 00 — System Overview

## What Korado AI Is

Korado AI is a Croatian-language podcast intelligence platform. Its core purpose is to transform long-form audio recordings into a conversational interface where users can ask questions and receive answers *in Korado's own voice, from Korado's own knowledge* — not generic RAG answers, but persona-bound responses grounded in real transcript content.

This is harder than standard RAG. The system must:
1. Distinguish what Korado said from what the host said
2. Structure that knowledge into retrievable forms (QA pairs, facts, summaries)
3. Generate answers that feel like Korado speaking, not an AI assistant
4. Do all of this in Croatian, a low-resource language with limited model support

---

## Architecture Review

### Strengths (What Is Already Well-Designed)

**Hybrid retrieval** — the system queries both pgvector (semantic) and tsvector (keyword) and merges results. This is the right approach for Croatian where keyword matches on names, specific terms, and proper nouns matter.

**Dual retrieval layers** — QA pairs (structured knowledge) + raw segments (narrative content). Most RAG systems have one layer. Having both catches the 50% of what Korado said that never appears as a direct question-answer pair.

**MMR + cross-encoder reranking** — the pipeline does not just take top-K by cosine similarity. It applies Maximal Marginal Relevance for diversity, then a cross-encoder for precision. This is advanced and correct.

**Contextual enrichment** — `_contextual_enrich()` implements Anthropic's contextual retrieval technique: prepend a generated context summary to each chunk before embedding. This is a 2024 research result and it's already here.

**Knowledge facts layer** — `knowledge_extract.py` extracts structured facts (opinions, beliefs, recommendations) and stores them as embeddings. These are injected into every answer. This goes beyond standard RAG.

**Conversation memory** — Redis-based per-session memory with turn history. The system can handle follow-up questions.

**Streaming SSE** — responses stream token-by-token. This is not cosmetic; it's critical for long answers and user experience at latency.

**Speaker diarization** — pyannote.audio separates host from guest. Only Korado's segments are indexed. This is architecturally correct and prevents the system from answering as the host.

---

### Weaknesses (What Needs to Change)

**`build_index()` re-embeds all QA pairs on every run** — there is no incremental indexing. Every ingestion of a new episode triggers a full re-embedding of every QA pair in the database. At 3 episodes this costs seconds; at 50 episodes it costs minutes and wastes API calls.

**Redis cache ignores session_id** — the cache key is `hash(question + korado_only)`. If the same question is asked in two different sessions, the cached answer from session A is returned to session B. But session B may have different conversation history that changes the intended meaning. A follow-up like "what else did he say?" will return a cached answer that is semantically wrong for the new session.

**No episode-level summaries pre-computed** — when a user asks for a summary, the system fetches raw segments chronologically and sends them to the LLM. There is no stored episode summary. Every summary request hits the LLM fresh with the full raw transcript. Pre-computed summaries would cost pennies to generate and save dollars in repeated summary requests.

**SentenceTransformer is re-loaded on every `_get_embedding_model()` call** — `_get_embedding_model()` calls `SentenceTransformer(EMB_MODEL)` without any singleton caching. Loading a 480MB model from disk takes 2-4 seconds. This happens silently on every ingestion worker restart.

**SUMMARY_CHRON_LIMIT is 25 segments total, divided by episode count** — for 3 episodes, that is 8 segments per episode. A podcast episode has ~200 segments. The summary gets 4% of the content. This creates shallow, incomplete summaries that miss most of what was discussed.

**QA extraction quality is unverified** — `qa_extract.py` runs Claude Haiku and stores whatever it returns. There is no quality gate: no minimum answer length enforcement beyond 15 chars, no deduplication by semantic similarity (only by exact fingerprint), no scoring of which QA pairs are high-value vs noise.

**Knowledge facts are extracted once per episode and never updated** — if you re-ingest an episode (e.g., with a better Whisper model or fixed diarization), the knowledge facts are not refreshed. `ON CONFLICT DO NOTHING` means stale facts survive.

**No tiered retrieval strategy based on query type** — the system classifies queries into `summary / factual / explanation` but applies mostly the same retrieval regardless. A factual question ("Što Korado misli o poduzetništvu?") and a narrative question ("Ispričaj mi o Koradovom iskustvu u Silicijskoj dolini") need very different retrieval depths and sources.

**Groq rate limit is a single point of failure** — `transcribe_groq()` splits audio into 10-minute chunks and calls Groq sequentially. There is no retry with exponential backoff, no fallback to local Whisper on 429, and no rate-limit awareness. A 3-hour podcast = 18 chunks. If chunk 9 hits a rate limit, the entire ingestion fails.

**`suggestions` API call is always synchronous** — after generating the answer, the system makes an additional Claude Haiku call to generate 3 follow-up questions. This adds ~1-2 seconds to every response. It should be async/fire-and-forget.

---

### Risks

**Cache poisoning via session context mismatch** — described above. As conversation history grows, cached answers become increasingly wrong for follow-up questions. Specifically, questions like "a što još?" (what else?) will return cached stale answers that ignore the conversation history entirely.

**Hallucination surface on knowledge facts** — knowledge facts are extracted without source verification. Claude Haiku extracts "Korado believes X" from a segment where Korado may have been *quoting someone else* or speaking *hypothetically*. These unverified facts are then injected into every answer as ground truth.

**HNSW index builds fail silently on empty tables** — the HNSW index on `knowledge_facts.embedding` requires data to exist. On a fresh install with no episodes, index operations are no-ops but the code does not check this before attempting vector search, leading to silent empty results.

**Full rebuild under concurrent requests** — `build_index()` issues `UPDATE qa_pairs SET embedding = %s` in a loop inside a single transaction. If a user asks a question during this transaction, they get stale embeddings. There is no read/write separation.

**Memory growth in worker process** — the RQ worker loads `SentenceTransformer` into memory on first call, then keeps it alive for the process lifetime. If the model is loaded multiple times (due to how modules are imported), the worker process can exceed 2GB RAM on a small VM.

---

## Current vs Target State

| Dimension | Current | Target |
|---|---|---|
| Retrieval precision | Moderate (hybrid, no rerank tuning) | High (calibrated cross-encoder, episodic context) |
| Answer quality | Good for known topics | Consistent across all queries |
| Ingestion speed | 30s Groq + 5min processing | 30s Groq + 2min processing (parallel steps) |
| Cost per query | ~$0.002 (Claude Haiku) | ~$0.0005 (cache + routing) |
| Scalability | 10 episodes before noticeable degradation | 500+ episodes |
| Observability | Logs only | Full trace per query (retrieval → generation) |
| Memory system | Short-term (10 turns, Redis) | Short + long-term (user profiles, episode affinity) |

---

## Guiding Design Principles

**1. Knowledge is more valuable than retrieval.** Structuring Korado's knowledge (facts, opinions, summaries) at ingestion time is worth more than optimizing retrieval at query time. Pay the extraction cost once, not on every query.

**2. Every answer must be sourceable.** If the system cannot cite a specific segment timestamp and episode, it should not answer. Korado's persona requires accuracy, not plausible-sounding generation.

**3. Session context is not optional.** A chat interface that ignores conversation history is a search engine with extra steps. Every architectural decision should treat session_id as a first-class concept.

**4. Cache by meaning, not by string.** Caching `hash(question)` is wrong. Two semantically identical questions ("Što misli Korado o biznisu?" vs "Kakav je Koradov stav prema poslovanju?") will miss the cache. Semantic caching with a nearest-neighbor index on past query embeddings is the correct approach.

**5. Fail gracefully, always in character.** When retrieval returns nothing useful, Korado should say so in his own voice, not throw a generic error string. The persona is part of the product contract.
