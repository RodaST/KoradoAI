# Korado AI — Architecture

## System Overview

```
                        ┌─────────────────────────────────────┐
                        │           User / Browser            │
                        └────────────────┬────────────────────┘
                                         │ HTTP / SSE
                        ┌────────────────▼────────────────────┐
                        │         FastAPI (web:8000)           │
                        │   main.py — routes & orchestration   │
                        └──┬──────────┬──────────┬────────────┘
                           │          │          │
              ┌────────────▼──┐  ┌────▼────┐  ┌─▼──────────────┐
              │   RAG Engine  │  │  Admin  │  │  Ingest Trigger │
              │    rag.py     │  │ routes  │  │  /audio/ingest  │
              └──────┬────────┘  └────┬────┘  └─────┬──────────┘
                     │               │              │ enqueue job
              ┌──────▼───────────────▼──────┐  ┌───▼───────────┐
              │     PostgreSQL + pgvector    │  │  Redis (RQ)   │
              │  episodes, segments,         │  │  job queue    │
              │  qa_pairs, entities,         │  │  answer cache │
              │  knowledge graph             │  │  session mem  │
              └─────────────────────────────┘  └───────┬───────┘
                                                        │ dequeue
                                               ┌────────▼───────┐
                                               │  RQ Worker     │
                                               │  worker.py     │
                                               └────────┬───────┘
                                                        │
                                               ┌────────▼───────┐
                                               │ Ingest Pipeline│
                                               │  ingest.py     │
                                               └────────────────┘
```

---

## Ingestion Pipeline

Each MP3 goes through 8 sequential phases, executed by the RQ worker:

```
MP3 file
    │
    ▼
1. DIARIZATION (pyannote.audio)
   ├── Identify speakers: SPEAKER_00, SPEAKER_01, ...
   ├── Detect guest speaker (most speech time)
   └── Save diarization segments to DB + JSON

    │
    ▼
2. TRANSCRIPTION (Groq / OpenAI Whisper / Faster-Whisper)
   ├── Split audio into chunks (≤600s for Groq rate limits)
   ├── Transcribe each chunk
   └── Merge overlapping/duplicate segments

    │
    ▼
3. SPEAKER FILTERING
   ├── Keep only guest speaker segments
   └── Discard host speech

    │
    ▼
4. SEGMENT CHUNKING
   ├── Merge short segments into 300–1000 char chunks
   └── Preserve timestamps for citation

    │
    ▼
5. QA EXTRACTION (LLM — Claude Haiku preferred)
   ├── Batch segments, call LLM with Croatian prompt
   ├── Extract {"question": "...", "answer": "..."} pairs
   └── Validate lengths, deduplicate by fingerprint

    │
    ▼
6. KNOWLEDGE EXTRACTION (optional)
   ├── Entity extraction: persons, orgs, topics, locations
   ├── Fact extraction: opinions, recommendations, experiences
   └── Build entity relationship graph

    │
    ▼
7. EMBEDDING
   ├── Generate 1024-dim vectors (BGE-M3 via sentence-transformers)
   ├── Store in qa_pairs.embedding (pgvector)
   └── Build sliding-window segment index

    │
    ▼
8. INDEXING
   ├── HNSW index on embeddings (fast ANN search)
   ├── GIN index on full-text tsvector
   └── Flush Redis answer cache

Episode status: pending → processing → completed / failed
```

**Status streaming**: Each phase writes to Redis → `/admin/stream` (SSE) → real-time progress in UI.

---

## RAG Pipeline

```
User question
    │
    ▼
1. QUERY INTENT CLASSIFICATION
   └── summary / explanation / opinion / general

    │
    ▼
2. QUERY EXPANSION (optional, ENABLE_MULTI_QUERY)
   └── LLM rewrites query into 2 paraphrases

    │
    ▼
3. HYBRID RETRIEVAL (rag.py)
   ├── Vector search: cosine similarity on qa_pairs.embedding (pgvector HNSW)
   ├── Full-text search: BM25-like ranking on text_tsvector
   └── MMR (Maximal Marginal Relevance): diversity balancing (λ=0.5)

    │
    ▼
4. RE-RANKING (optional, ENABLE_RERANK)
   └── Cross-encoder scores candidate passages

    │
    ▼
5. CONTEXT BUILDING
   ├── Select top-K results (default: 5)
   ├── Format Q&A pairs with episode citations
   └── Truncate to MAX_CONTEXT_CHARS (default: 2200)

    │
    ▼
6. LLM ANSWER GENERATION
   ├── Prompt: "You are Korado, answer in first person, cite episodes"
   ├── Backend: Ollama / OpenAI / Anthropic (configurable)
   └── Streaming via SSE if requested

    │
    ▼
7. ANSWER VALIDATION (optional, ENABLE_ANSWER_VALIDATION)
   └── LLM scores faithfulness, relevance, hallucination risk

    │
    ▼
Answer + citations → User
```

**Caching**: Answers cached in Redis at `qa:v2:{question_hash}`. Cache invalidated on reindex.

---

## Agentic RAG

Two levels of agentic behavior on top of the base RAG:

### Level 2 — `agentic_rag_simple.py`

```
User question + session_id
    │
    ▼
Load conversation memory (Redis, last 10 turns)
    │
    ▼
Multi-tool context gathering (parallel):
  ├── Traditional RAG retrieval
  ├── Knowledge graph entity search
  ├── Entity context lookup
  └── Co-occurrence network query
    │
    ▼
LLM synthesis with memory context
  └── "Given our conversation about X, and that Korado said Y in episode Z..."
    │
    ▼
Save turn to session memory (TTL: 1 hour)
    │
    ▼
Answer → User
```

> **Note:** an earlier `agentic_rag.py` (Level 3 full tool-calling loop) was
> removed. The agentic answer path is `agentic_rag_simple.py`; the `/agents/*`
> endpoints are served by the separate `app/agents/` package.

---

## Database Schema

```
podcasts
  └── episodes (status: pending/processing/completed/failed)
        ├── segments (raw transcript segments)
        ├── segment_chunks (sliding-window chunks, embedding: vector(1024))
        ├── qa_pairs (extracted Q&A, embedding: vector(1024))
        ├── ingestion_jobs (RQ job tracking)
        └── episode_entities ──► entities
                                    ├── entity_mentions
                                    ├── entity_relationships
                                    └── knowledge_facts

conversations
  └── messages

system_metrics
feedback
```

**Key indexes** (embeddings are **BGE-M3, 1024-dim** since the 2026-06-27 migration; previously 384-dim multilingual MiniLM):
- `qa_pairs.embedding` — HNSW (m=16, ef_construction=64), cosine
- `segment_chunks.embedding` — vector ANN, cosine (ivfflat → HNSW per F18)
- `knowledge_facts.embedding`, `korado_principles.embedding` — HNSW, cosine
- QA full-text — GIN expression index on `to_tsvector('simple', question || ' ' || answer)`

**Knowledge graph functions** (PostgreSQL):
- `get_entity_neighbors(entity_id, relationship_type)` — 1-hop traversal
- `find_entity_path(start_id, end_id, max_depth=3)` — BFS shortest path

---

## Key Files

```
app/
├── main.py              # FastAPI routes (544 lines)
├── ingest.py            # Ingestion pipeline (807 lines)
├── rag.py               # RAG retrieval, RRF fusion, rerank & generation
├── evidence.py          # Typed Evidence objects (citations + context blocks)
├── kg_retrieval.py      # Knowledge-graph query expansion (entity linking)
├── agentic_rag_simple.py # Agentic RAG path
├── worker.py            # RQ job wrappers (112 lines)
├── database.py          # PostgreSQL connection pool & CRUD (357 lines)
├── diarize.py           # Speaker diarization (179 lines)
├── qa_extract.py        # LLM Q&A extraction (298 lines)
├── knowledge_graph.py   # Entity extraction & KG ops (441 lines)
├── knowledge_extract.py # Structured fact extraction (257 lines)
├── tts.py               # Text-to-speech (63 lines)
├── evaluation.py        # LLM-as-judge RAG evaluation (210 lines)
├── health_monitor.py    # Job health & auto-recovery (302 lines)
├── status.py            # SSE status tracking (68 lines)
├── log_handler.py       # Redis log buffer (45 lines)
└── agents/
    ├── base.py          # Agent base class
    ├── code_agent.py    # Code review agent
    ├── debug_agent.py   # System debugging agent
    ├── monitor_agent.py # Health snapshot agent
    └── tools.py         # Tool definitions
```

---

## Data Flow Summary

```
MP3 file → Diarization → Transcription → Speaker filter → Chunking
         → QA extraction → Embedding → pgvector index
                                              │
User question ────────────────────────────────┘
         → Hybrid retrieval (vector + BM25 + MMR)
         → Re-ranking (optional)
         → LLM answer generation
         → Streaming response → User
```

---

## External Dependencies

| Service | Used for | Required |
|---------|----------|----------|
| Hugging Face (`HF_TOKEN`) | pyannote.audio diarization model | YES |
| Groq API | Whisper transcription (fast, rate-limited) | Optional |
| Anthropic API | LLM answers + Q&A extraction | Optional |
| OpenAI API | LLM answers + embeddings | Optional |
| Ollama | Local LLM (no API key needed) | Optional |
| ElevenLabs | Voice cloning TTS | Optional |

At least one LLM backend must be configured. Anthropic Claude Haiku is recommended for Q&A extraction quality.

---

## Monitoring

- **Prometheus** (`:9090`): scrapes `/metrics` every 15s
- **Grafana** (`:3000`): dashboards for job metrics, ingestion progress, RAG quality
- **Worker metrics**: `worker_job_started_total`, `worker_job_succeeded_total`, `worker_job_failed_total`, `worker_job_duration_seconds`
- **Admin agents**: `/agents/monitor` runs a Claude-based health snapshot; `/agents/debug` diagnoses live issues
