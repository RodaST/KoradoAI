# 01 — Services

## Docker Compose Stack

```
┌──────────────────────────────────────────────────────────────┐
│                     Host Machine                             │
│                                                              │
│  ┌─────────────┐   ┌─────────────┐   ┌────────────────────┐ │
│  │  Browser    │   │  Grafana    │   │  Prometheus        │ │
│  │  :8000      │   │  :3000      │   │  :9090             │ │
│  └──────┬──────┘   └──────┬──────┘   └────────┬───────────┘ │
│         │                 │                   │             │
│  ┌──────▼──────────────────────────────────────▼───────────┐ │
│  │              web  (FastAPI / uvicorn)                   │ │
│  │              app/main.py — port 8000                    │ │
│  └──────┬──────────────────────────────────────────────────┘ │
│         │ enqueue job                                        │
│  ┌──────▼──────────┐    ┌─────────────────────────────────┐ │
│  │  redis :6379    │◄───│  worker  (rq worker korado)     │ │
│  │  job queue      │    │  app/worker.py                  │ │
│  │  answer cache   │    └───────────────┬─────────────────┘ │
│  │  session memory │                    │                   │
│  └─────────────────┘    ┌───────────────▼─────────────────┐ │
│                         │  postgres :5432  (pgvector)      │ │
│                         │  episodes, segments, qa_pairs,   │ │
│                         │  knowledge_facts, entities       │ │
│                         └─────────────────────────────────┘ │
└──────────────────────────────────────────────────────────────┘
```

---

## Service Responsibilities

### `web` — FastAPI Application

**Image:** Custom Python build from `Dockerfile`
**Command:** `uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload`

The web service handles all synchronous user-facing operations:

- Serving the chat, ingest, and admin HTML pages as static files
- Accepting `POST /ask/stream` and `POST /ask` — the core RAG endpoints
- Accepting `POST /audio/ingest` — enqueues ingestion jobs into Redis
- Serving `GET /admin/stream` — SSE stream of ingestion status
- Serving `GET /admin/status`, `GET /admin/episodes`, `GET /admin/database/health`
- Serving `POST /feedback` and `POST /tts`
- Health check at `GET /health`

The web service does **not** do ingestion, transcription, or embedding. All of that goes to the worker. The web service reads the result of `status.py` (a JSON file on the shared volume) and streams it to the browser.

**Critical dependency:** Postgres must be healthy before web starts (`condition: service_healthy`).

**Volume mount:** The source directory `./` is mounted at `/app`, so code changes are picked up on reload without image rebuild. This means `app/*.py` edits take effect on the next request.

---

### `worker` — RQ Background Worker

**Command:** `rq worker --url redis://redis:6379/0 korado`

The worker processes background jobs enqueued by the web service. It handles the full ingestion pipeline:

1. Transcription (Groq API or local Whisper)
2. Speaker filtering
3. Segment storage and embedding
4. QA pair extraction (Claude Haiku)
5. Index rebuild
6. Knowledge fact extraction (Claude Haiku)

The worker runs in the same Docker image as `web` but has access to `GROQ_API_KEY`, `ANTHROPIC_API_KEY`, `HF_TOKEN`, and `WHISPER_MODEL` env vars that control which backends are used.

**Key design decision:** The worker and web share the same codebase but are separate processes. This means:
- A crash in the worker does not bring down the chat interface
- The worker can be scaled horizontally (run multiple instances) for parallel ingestion
- The worker can be rebuilt/updated without interrupting active conversations

**Current limitation:** Only one RQ worker process runs, so jobs are processed serially. Adding a second worker instance (same command, same queue) would allow parallel episode ingestion.

**Job timeout:** 7200 seconds (2 hours) per job. This is generous but necessary for 3-hour podcasts on CPU Whisper. With Groq transcription, typical job time is 3-8 minutes.

---

### `postgres` — PostgreSQL + pgvector

**Image:** `ankane/pgvector:latest` (PostgreSQL with pgvector extension pre-installed)

Postgres is the primary data store for all persistent state:

- Podcast and episode metadata
- Raw transcript segments with timestamps
- QA pairs with 384-dimensional embeddings (IVFFlat + HNSW indexes)
- Structured knowledge facts with 384-dimensional embeddings (HNSW index)
- Knowledge graph: entities, relationships, mentions
- Feedback records
- Job tracking

**Vector search:** pgvector supports cosine similarity (`<=>` operator), inner product (`<#>`), and L2 distance. The system uses cosine similarity throughout (normalized vectors, so inner product = cosine). Two index types are used:

- **IVFFlat** on `segments.embedding` and `qa_pairs.embedding` — faster for medium datasets (10K-1M vectors), lower memory
- **HNSW** on `knowledge_facts.embedding` and `segments.embedding` (secondary) — higher recall, better for complex queries

**Full-text search:** The `text_tsvector` column on `segments` is a `GENERATED ALWAYS AS` computed column that automatically maintains a tsvector index. The `pg_trgm` extension enables trigram similarity for fuzzy matching.

**Initialization:** `init.sql` runs once on first container start. It creates all tables, indexes, extensions, default data, and stored functions.

**Data directory:** Persisted via Docker volume `postgres_data`. Episodes ingested today survive container restarts and rebuilds.

---

### `redis` — Redis 7

**Image:** `redis:7-alpine`

Redis serves three distinct purposes in this system:

**1. Job Queue (RQ)**
RQ (Redis Queue) stores job definitions, job status, and job results in Redis keys. The worker polls the `korado` queue and processes jobs in FIFO order. Failed jobs are moved to a failed queue with the exception traceback stored.

**2. Answer Cache**
`rag.py` caches LLM answers in Redis with a 1-hour TTL. Cache key: `qa:v2:{md5(question + korado_only)}`. On a cache hit, the full answer dict is returned in <10ms instead of 8-15 seconds.

Current weakness: the cache key ignores `session_id`, so conversation-dependent answers are incorrectly served from cache. This needs to be fixed before the conversation memory system is meaningful.

**3. Conversation Memory**
`agentic_rag_simple.py` → `ConversationMemory` stores per-session turn history in Redis with key `korado:memory:{session_id}`. Up to 10 turns are kept. On each query, the last N turns are fetched and prepended to the user message as context.

**No persistence configured:** The current Redis setup has no persistence (`appendonly no` is the default). If Redis restarts, all job history, conversation memory, and cached answers are lost. For production, configure `appendonly yes` or use `redis-stack` with RDB snapshots.

---

### `prometheus` — Metrics Collection

Scrapes `/metrics` from the web service (prometheus_client Python library). Configured via `prometheus.yml`.

Currently collects:
- `http_requests_total` (by method, endpoint, status)
- `http_request_latency_seconds` (by endpoint)
- `worker_jobs_total` (by job type: success/failure)

The web service uses `prometheus_client` with `multiprocess` mode to handle multiple uvicorn workers correctly.

---

### `grafana` — Dashboards

Reads from Prometheus. Default admin password is `admin` (change in production).

No pre-configured dashboards exist yet. The key metrics to build dashboards for:
- Request latency by endpoint (p50, p95, p99)
- Cache hit rate
- Worker job success/failure rate
- QA pairs generated per episode
- Knowledge facts extracted per episode
- Answer confidence distribution

---

## Environment Variable Reference

All services share the same `.env` file. Variables are explicitly passed in `docker-compose.yml` — there is no auto-loading of `.env` into containers.

### LLM Backend
| Variable | Default | Options |
|---|---|---|
| `LLM_BACKEND` | `ollama` | `claude`, `openai`, `ollama` |
| `ANTHROPIC_API_KEY` | — | Required for Claude |
| `ANTHROPIC_MODEL` | `claude-haiku-4-5-20251001` | Any Claude model ID |
| `OPENAI_API_KEY` | — | Required for OpenAI |
| `OPENAI_MODEL` | `gpt-4o-mini` | Any OpenAI model ID |

### Transcription
| Variable | Default | Notes |
|---|---|---|
| `USE_GROQ_WHISPER` | `false` | Set `true` for fast cloud transcription |
| `GROQ_API_KEY` | — | Required when USE_GROQ_WHISPER=true |
| `GROQ_WHISPER_MODEL` | `whisper-large-v3-turbo` | Best quality/speed tradeoff |
| `WHISPER_MODEL` | `large-v3-turbo` | Local model size |
| `WHISPER_DEVICE` | `cpu` | `cpu` or `cuda` |
| `WHISPER_COMPUTE_TYPE` | `int8_float32` | Lower = faster, higher = more accurate |

### Embeddings
| Variable | Default | Notes |
|---|---|---|
| `EMBEDDING_MODEL` | `paraphrase-multilingual-MiniLM-L12-v2` | 384d, good Croatian support |
| `EMBEDDINGS_BACKEND` | `local` | `local` or `openai` |

### Diarization
| Variable | Default | Notes |
|---|---|---|
| `ENABLE_DIARIZATION` | `true` | Requires HF_TOKEN |
| `HF_TOKEN` | — | HuggingFace token for pyannote |

### RAG Tuning
| Variable | Default | Notes |
|---|---|---|
| `TOP_K` | `5` | Candidates retrieved per query |
| `MAX_CONTEXT_CHARS` | `2200` | Context window sent to LLM |
| `MAX_CONTEXT_ITEMS` | `3` | Max context pieces shown as sources |
| `CONF_WEAK_THRESHOLD` | `0.25` | Below this = weak confidence |
| `CONF_STRONG_THRESHOLD` | `0.45` | Above this = strong confidence |
| `MIN_SIM_THRESHOLD` | `0.2` | Below this = no answer |
| `ENABLE_MULTI_QUERY` | `false` | Query rewriting (costs extra LLM call) |
| `ENABLE_HYDE` | `true` | Hypothetical document expansion |
| `ENABLE_RERANK` | `true` | Cross-encoder reranking |
| `MMR_LAMBDA` | `0.5` | 0=max diversity, 1=max relevance |

### Persona
| Variable | Default | Notes |
|---|---|---|
| `KORADO_NAME` | `Korado` | Name used in system prompts |
| `GUEST_NAME` | `Korado` | Name used in knowledge extraction |

---

## Deployment Notes

**Current:** Single-host Docker Compose. All services on one machine.

**Scale bottleneck:** The worker is single-threaded. Adding a second worker instance requires only running a second `rq worker` process pointing at the same Redis queue and Postgres. No other changes needed.

**CPU vs GPU:** The `WHISPER_DEVICE=cpu` default means transcription runs on CPU. On a 4-core machine, a 60-minute episode takes ~40 minutes locally. With `WHISPER_DEVICE=cuda`, this drops to ~3 minutes. With `USE_GROQ_WHISPER=true`, it drops to ~30 seconds regardless of hardware.

**Recommended minimum hardware:**
- 4 vCPU
- 8GB RAM (4GB for the worker's ML models, 2GB for Postgres, 2GB for everything else)
- 20GB SSD (audio files + Postgres data)
