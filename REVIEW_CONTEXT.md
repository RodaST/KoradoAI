# Korado — Review Context

> Self-contained summary for a code reviewer. Facts verified against the live system and working tree on **2026-06-27**.

## 1. What it is
A **FastAPI RAG system for Croatian podcast audio**. It ingests podcast episodes, transcribes them, extracts entities / Q&A pairs / knowledge facts, builds a knowledge graph + vector index, and serves a chat UI that answers questions grounded in the episodes using a "Korado persona" answering style.

## 2. Stack
- **Web:** FastAPI + Uvicorn — port 8000 (`app/main.py`)
- **Background jobs:** RQ (Redis Queue) worker (`app/worker.py`)
- **DB:** PostgreSQL + pgvector (embeddings + knowledge graph)
- **Queue/cache:** Redis
- **Transcription:** faster-whisper (`large-v3-turbo`) local + Groq/OpenAI Whisper fallback
- **Embeddings:** sentence-transformers `paraphrase-multilingual-MiniLM-L12-v2` (multilingual / Croatian)
- **LLM backend:** pluggable via `LLM_BACKEND` (`openai` | `ollama`); Anthropic also wired (`claude-haiku-4-5`, some paths `claude-sonnet-4-6`)
- **Diarization:** pyannote.audio (gated behind `HF_TOKEN` — currently unset)
- **TTS:** gTTS / ElevenLabs (`app/tts.py`)
- **Monitoring:** Prometheus (9090) + Grafana (3000)
- **Deploy:** Docker Compose — 6 services: postgres, redis, web, worker, prometheus, grafana

## 3. Code layout (`app/`, ~7,400 LOC)
- `main.py` — FastAPI app + all routes
- `ingest.py` — per-episode pipeline (transcribe → diarize → segment → QA → knowledge → KG → summary)
- `rag.py` — retrieval, vector/segment index, KG-enhanced search, `ask`
- `agentic_rag_simple.py` — agentic answering path
- `qa_extract.py`, `knowledge_extract.py`, `knowledge_graph.py`, `persona_extract.py` — extraction
- `diarize.py`, `tts.py`, `evaluation.py`, `health_monitor.py`, `status.py`, `text_utils.py`
- `agents/` — `code_agent.py`, `debug_agent.py`, `monitor_agent.py`, `base.py`, `tools.py`
- `static/` — chat.html, admin.html, analytics.html, ingest.html, index.html, app.js, style.css
- `models.py` — Pydantic **request** models only; **DB schema lives in `init.sql` + Alembic**, not in ORM models

## 4. API surface (from `main.py`)
- **Ingestion:** `POST /ingest`, `POST /audio/ingest`, `GET /audio/list`, `POST /reindex`
- **Q&A:** `POST /ask`, `POST /ask/stream`, `POST /ask/agentic`, `POST /feedback`, `POST /tts`
- **Knowledge graph:** `GET /kg/entities/search`, `/kg/entities/{id}`, `/kg/episode/{id}/entities`, `/kg/episode/{id}/topics`, `/kg/graph/cooccurrences`
- **Admin:** `/admin/status`, `/admin/stream`, `/admin/episodes`, `/admin/database/health`, `/admin/analytics`, `/admin/evaluate`, `/admin/unanswered` (+ patch), `/admin/persona` (+ build / patch / delete)
- **Health/recovery:** `/admin/health/monitor`, `/admin/health/job/{video_id}`, `/admin/health/recover/{video_id}`
- **Agents:** `POST /agents/code`, `POST /agents/debug`, `GET /agents/monitor`
- **Ops:** `GET /health`, `GET /metrics`

## 5. Data model (`init.sql`, 19 tables)
- **Core:** `podcasts`, `episodes`, `segments`, `qa_pairs`, `ingestion_jobs`, `conversations`, `messages`, `system_metrics`
- **Knowledge graph:** `entity_types`, `entities`, `entity_mentions`, `relationship_types`, `entity_relationships`, `episode_entities`, `topics`, `episode_topics`
- **Other:** `feedback`, `knowledge_facts`
- **Migrations:** Alembic, 6 revisions: baseline → KG seeds → segment_chunks → korado_principles → qa_fts_index → diarization_applied

## 6. Live system state (verified 2026-06-27)
| Metric | Value |
|---|---|
| Episodes | **33** (oldest 2026-04-04, newest 2026-06-27 — ingestion active) |
| Segments | 2,874 |
| Segments with `speaker_id` | **0** (diarization off) |
| `diarization_applied` | 0 / 33 |
| `speaker_filtered` | 33 / 33 (eligibility flag, all TRUE) |
| QA pairs | 1,289 |
| Knowledge facts | 2,043 |
| Entities | 1,233 |
| Feedback | 9 |

All 6 Docker services up; web serves `200` on `/` and `/health` → `{"status":"ok"}`.

## 7. Known gaps / things to scrutinize in review
1. **Diarization is effectively off** — `HF_TOKEN` unset, so `ingest.py` skips it; `segments.speaker_id` is NULL on all 2,874 rows.
2. **`speaker_filtered` flag is semantically muddy** — set unconditionally (TRUE for all). Repurposed as an *eligibility* flag; the honest truth moved to `episodes.diarization_applied` (migration 0006). Retrieval still gates on `speaker_filtered`, so the filter is currently a no-op that includes everything.
3. **DB seed gotcha** — `init.sql` seeds run only on first init of an empty Postgres volume; seeds added later must be applied to the live DB or via Alembic (previously caused empty `entity_types` / `topics`).
4. **Config sprawl** — Whisper / embedding / LLM model defaults differ between `docker-compose.yml` and Python defaults; multiple LLM backends partially wired (openai / ollama / anthropic).
5. **Thin tests** — only `tests/test_rag_regression.py` (fixture-based RAG regression).
6. **Version control** — repo has a **single commit (2026-04-06)**; everything since (incl. `alembic/`, `tests/`, `persona_extract.py`, `analytics.html`, F17 diarization work on 2026-06-24) is **uncommitted working-tree changes**. Review the working tree, not git history.

## 8. How to run / verify
```bash
docker compose up -d              # 6 services
curl localhost:8000/health        # {"status":"ok"}
# DB: user=korado db=korado pass=korado_secure_password
docker compose exec postgres psql -U korado -d korado
```
