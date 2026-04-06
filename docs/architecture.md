# Korado AI — Architecture Overview

## What Is It?

Korado AI is a Croatian-language podcast RAG (Retrieval-Augmented Generation) system. It ingests podcast episodes, transcribes them, extracts knowledge, and serves a chat interface where users can ask questions and get answers *as if Korado himself is speaking* — in his voice, from his knowledge, in his style.

---

## High-Level Architecture

```
┌─────────────────────────────────────────────────────────┐
│                     Browser (User)                      │
│         chat.html / ingest.html / admin.html            │
└────────────────────────┬────────────────────────────────┘
                         │ HTTP / SSE
                         ▼
┌─────────────────────────────────────────────────────────┐
│               Web Service  (FastAPI)                    │
│   /ask/stream   /ask   /audio/ingest   /admin/*         │
│   app/main.py   app/rag.py   app/status.py              │
└────────┬──────────────┬───────────────┬─────────────────┘
         │              │               │
    RQ Queue        Redis Cache     PostgreSQL
    (enqueue)       (answers,       (pgvector)
         │          sessions)            │
         ▼                               │
┌─────────────────────┐                 │
│   Worker Service    │                 │
│   app/worker.py     │─────────────────┘
│   app/ingest.py     │
│   app/qa_extract.py │
│   app/knowledge_    │
│       extract.py    │
└─────────────────────┘
```

---

## Services (Docker Compose)

| Service    | Image / Code        | Port | Role |
|------------|---------------------|------|------|
| `web`      | Python (FastAPI)    | 8000 | API + chat UI + SSE streaming |
| `worker`   | Python (RQ)         | —    | Background ingestion jobs |
| `postgres` | ankane/pgvector     | 5432 | Main database + vector search |
| `redis`    | redis:7-alpine      | 6379 | Job queue + answer cache + conversation memory |
| `prometheus` | prom/prometheus   | 9090 | Metrics scraping |
| `grafana`  | grafana/grafana     | 3000 | Metrics dashboards |

---

## Ingestion Pipeline

When an MP3 is uploaded or triggered via admin UI, a job is enqueued in Redis and the worker processes it in these steps:

```
MP3 File
   │
   ▼ Step 1: Speaker Diarization (optional, requires HF_TOKEN)
   │   pyannote.audio → identifies which segments belong to guest vs host
   │
   ▼ Step 2: Transcription
   │   ├── Groq API (default, USE_GROQ_WHISPER=true)
   │   │     whisper-large-v3-turbo via OpenAI-compatible API
   │   │     Audio split into 10-min chunks at 64kbps, ~30s total
   │   └── Local Whisper (fallback, CPU, 20-40 min)
   │         faster-whisper, large-v3-turbo model
   │
   ▼ Step 3: Speaker Filtering
   │   If diarization succeeded → keep only guest speaker segments
   │   Clean CJK/hallucinated characters with unicodedata
   │
   ▼ Step 4: Segment Storage
   │   Segments stored in PostgreSQL segments table
   │   Each segment: start_time, end_time, text, speaker_id
   │
   ▼ Step 5: Embedding
   │   sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 (384d)
   │   Stored in segments.embedding (pgvector)
   │
   ▼ Step 6: QA Extraction
   │   Claude Haiku batches 10 segments per API call
   │   Extracts question-answer pairs from transcript
   │   QA pairs embedded and stored in qa_pairs table
   │
   ▼ Step 7: RAG Index Build
   │   build_index() fetches all QA pairs, embeds them if needed
   │
   ▼ Step 8: Knowledge Extraction
       Claude Haiku processes segments in batches of 8
       Extracts structured facts about Korado:
         opinion, fact, experience, belief, recommendation
       Facts embedded and stored in knowledge_facts table
```

---

## RAG Pipeline (Ask Flow)

When a user asks a question:

```
Question
   │
   ▼ 1. Intent Classification
   │   summary / overview / factual / explanation
   │
   ▼ 2. HyDE Expansion (optional)
   │   Hypothetical Document Embeddings — generates a hypothetical answer
   │   to improve retrieval recall on vague questions
   │
   ▼ 3. Multi-Query Rewrite (optional)
   │   Generates 2 alternative phrasings of the question
   │
   ▼ 4. Hybrid Retrieval from PostgreSQL
   │   ├── Vector search: qa_pairs.embedding <=> query_vec (pgvector cosine)
   │   └── Keyword search: tsvector full-text on qa_pairs
   │   Results merged and deduplicated
   │
   ▼ 5. MMR Selection (Maximal Marginal Relevance)
   │   Picks TOP_K candidates that are both relevant AND diverse
   │
   ▼ 6. Re-ranking (cross-encoder)
   │   Reorders candidates by relevance to the specific question
   │
   ▼ 7. Knowledge Facts Enrichment
   │   get_knowledge_by_embedding(query_vec, limit=5)
   │   Fetches structured facts from knowledge_facts table
   │   Injected into system prompt as "Moje poznate činjenice i stavovi"
   │
   ▼ 8. Conversation Memory
   │   ConversationMemory reads last 10 turns from Redis per session_id
   │   Prepended to user message as context
   │
   ▼ 9. Answer Generation
   │   LLM backend (configured via LLM_BACKEND env):
   │     claude  → Anthropic Claude (Haiku / Sonnet)
   │     openai  → OpenAI GPT
   │     ollama  → local Ollama (llama3.1:8b)
   │   System prompt: "Ti si Korado. Govori u prvom licu..."
   │
   ▼ 10. Suggestions Generation
   │   Claude generates 3 follow-up questions in Croatian
   │
   ▼ 11. Answer Validation
   │   Checks answer quality, flags hallucinations
   │
   ▼ 12. Cache + Return
       Redis cache (1h TTL) by question + korado_only hash
       Returns: answer, confidence, sources, suggestions, validation
```

---

## Summary Mode

Triggered by keywords: `sažetak`, `sumiraj`, `pregled`, `o čemu`, etc.

- If question contains `sve epizode` → summarizes ALL episodes
- Otherwise → summarizes the target episode (or all if none specified)
- Bypasses similarity threshold
- Fetches segments chronologically (not by similarity)
- Builds per-episode context sections
- System prompt instructs Claude to write structured summary in first person

---

## Streaming (SSE)

`POST /ask/stream` returns Server-Sent Events:

```
data: {"token": "Ja"}
data: {"token": " mislim"}
data: {"token": " da..."}
data: {"sources": [...], "confidence": "...", "suggestions": [...]}
data: [DONE]
```

Frontend (`app.js`) reads chunks via `response.body.getReader()` and appends tokens word-by-word to the chat bubble.

---

## Database Schema

```
podcasts
  └── episodes (audio_path, status, speaker_filtered, duration_seconds)
        ├── segments (start_time, end_time, text, embedding[384])
        ├── qa_pairs (question, answer, embedding[384], qa_fingerprint)
        └── knowledge_facts (fact_type, topic, statement, confidence, embedding[384])

Knowledge Graph (entities/relationships):
  entities → entity_mentions → segments
  entity_relationships (source → target, weight)
  episode_entities (importance_score)
  topics / episode_topics

Supporting:
  ingestion_jobs (RQ job tracking)
  conversations / messages (chat history)
  feedback (thumbs up/down per answer)
  system_metrics (monitoring)
```

Vector indexes:
- `segments.embedding` — IVFFlat + HNSW (cosine)
- `qa_pairs.embedding` — IVFFlat (cosine)
- `knowledge_facts.embedding` — HNSW (cosine)

---

## Key Configuration (`.env`)

| Variable | Default | Description |
|---|---|---|
| `LLM_BACKEND` | `ollama` | `claude` / `openai` / `ollama` |
| `ANTHROPIC_MODEL` | `claude-haiku-4-5-20251001` | Claude model for generation |
| `USE_GROQ_WHISPER` | `false` | Use Groq API for transcription |
| `GROQ_WHISPER_MODEL` | `whisper-large-v3-turbo` | Groq Whisper model |
| `EMBEDDING_MODEL` | `paraphrase-multilingual-MiniLM-L12-v2` | Sentence transformer model |
| `ENABLE_DIARIZATION` | `true` | Speaker separation via pyannote |
| `HF_TOKEN` | — | Required for diarization |
| `WHISPER_DEVICE` | `cpu` | `cpu` or `cuda` |
| `ENABLE_MULTI_QUERY` | `false` | Multi-query rewriting |
| `MAX_CONTEXT_CHARS` | `2200` | Max context sent to LLM |
| `TOP_K` | `5` | Candidates retrieved per query |
| `KORADO_NAME` | `Korado` | Name used in persona prompt |
| `GUEST_NAME` | `Korado` | Name used in knowledge extraction |

---

## Frontend Pages

| Page | Path | Description |
|---|---|---|
| Chat | `/chat.html` | ChatGPT-style chat interface with SSE streaming, suggestions, sources |
| Ingest | `/ingest.html` | Upload MP3s, monitor ingestion progress |
| Admin | `/admin.html` | Episode list, DB health, reindex, metrics |

---

## Key Files

```
app/
├── main.py           — FastAPI app, all HTTP endpoints
├── rag.py            — RAG pipeline, retrieval, generation, caching
├── ingest.py         — Full ingestion pipeline (transcription → embedding → QA)
├── worker.py         — RQ job handlers
├── qa_extract.py     — Claude-based QA pair extraction
├── knowledge_extract.py — Claude-based structured fact extraction
├── knowledge_graph.py   — Entity/relationship extraction (NER)
├── diarize.py        — Speaker diarization (pyannote)
├── agentic_rag_simple.py — ConversationMemory class (Redis)
├── tts.py            — Text-to-speech (ElevenLabs)
├── status.py         — Ingestion progress tracker (JSON file)
├── database.py       — PostgreSQL connection helpers
├── models.py         — Pydantic request/response models
└── static/
    ├── chat.html     — Main chat UI
    ├── app.js        — Chat logic, streaming, session management
    ├── style.css     — ChatGPT-inspired dark sidebar + clean chat design
    ├── ingest.html   — Ingestion management UI
    └── admin.html    — Admin dashboard
```

---

## Data Flow Summary

```
MP3 → [Worker] → Transcript → Segments → QA Pairs → Knowledge Facts
                                                          │
User Question → [Web] → RAG Retrieval → LLM → Answer (streamed) → UI
                              │
                        Knowledge Facts
                        Conversation Memory
```
