# Korado AI — Croatian Podcast RAG System

A conversational AI built on every episode of the Explora podcast, with two modes: **Korado** (answers in Korado's first person, voice and frames) and **Znanje Explore** (neutral answers from the knowledge of all episodes). Every answer separates what was said (cited) from what is derived from Korado's principles, then gives guidance. Model: Claude Haiku 5.5.

**Documentation**

| | |
|---|---|
| [docs/UPUTE.md](docs/UPUTE.md) | Operating manual (Croatian) — running it, passwords, users, metrics, backups, troubleshooting |
| [docs/DEPLOY.md](docs/DEPLOY.md) | Deployment runbook — migrations, secrets, going public via Tailscale Funnel |
| [docs/PROMJENE_2026-11-17.md](docs/PROMJENE_2026-11-17.md) | Two modes, three-layer answers, knowledge layers, Haiku 5.5, automation |
| [docs/PROMJENE_2026-08-17.md](docs/PROMJENE_2026-08-17.md) | What changed when the app became multi-user, and what is still open |

---

## Features

- **Speaker diarization** — isolates guest speech from host using pyannote.audio
- **Multi-backend transcription** — Groq Whisper, OpenAI Whisper, or local Faster-Whisper
- **Hybrid RAG retrieval** — vector search (pgvector HNSW) + BM25 full-text + MMR diversity
- **Knowledge layers** — full-transcript episode summaries, topic cards (stance per theme across all episodes), principles from the whole corpus (`make knowledge`)
- **Knowledge graph** — entity extraction, relationship mapping, co-occurrence analysis
- **Claude Haiku 5.5** via one module (`app/llm.py`), with prompt caching of the stable system prefix
- **Streaming answers** — Server-Sent Events for live chat responses
- **TTS** — ElevenLabs voice cloning or gTTS (Croatian)
- **Automation** — health check every 15 min, weekly usage + quality report (`make timers`)
- **Admin UI** — ingestion dashboard, episode management, job health
- **User accounts** — email/password login, admin approval or invite codes, per-user chat history

---

## Quick Start

### 1. Configure

```bash
cp .env.example .env
```

Edit `.env` and set at minimum:

| Variable | Required | Description |
|----------|----------|-------------|
| `HF_TOKEN` | **YES** | Hugging Face token for speaker diarization |
| `KORADO_NAME` | **YES** | Persona name (e.g. `Korado`) |
| `GUEST_NAME` | **YES** | Guest name used in Q&A extraction |
| `ANTHROPIC_API_KEY` | **YES** | Claude API key |
| `GROQ_API_KEY` | For transcription | Groq Whisper |

### 2. Add audio

Place MP3 files in `./data/audio/`.

### 3. Start

```bash
docker compose up -d
```

### 4. Create the first admin

Admin pages are admin-gated, so the first account is made from the shell:

```bash
make create-admin EMAIL=you@example.com
```

### 5. Ingest

Log in, then open http://localhost:8000/ingest.html, select files, click **Start Ingestion**.

### 6. Chat

Open http://localhost:8000 and start asking questions.

Other people register at `/register.html`. New accounts land in **pending** and
cannot chat until an admin approves them under **Korisnici** in `/admin.html`,
or they register with an invite code generated there. See
[docs/DEPLOY.md](docs/DEPLOY.md) for going public.

---

## Services

| Service | Port | Description |
|---------|------|-------------|
| **web** | 8000 | FastAPI app — chat UI, admin, API |
| **worker** | — | RQ background job worker |
| **postgres** | 5432 | PostgreSQL 15 + pgvector |
| **redis** | 6379 | Job queue, answer cache, session memory |

---

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/auth/register` | Create an account (public) |
| `POST` | `/auth/login` | Log in, sets the session cookie (public) |
| `POST` | `/auth/logout` | End the session |
| `GET` | `/auth/me` | Current account and daily quota |
| `DELETE` | `/auth/me` | Delete the account and its data |
| `GET` | `/conversations` | Own conversations |
| `POST` | `/conversations` | Start a conversation |
| `GET` | `/conversations/{id}/messages` | Transcript of one conversation |
| `DELETE` | `/conversations/{id}` | Delete a conversation |
| `POST` | `/ask` | Ask a question (traditional RAG) |
| `POST` | `/ask/stream` | Streaming answer (SSE); body takes `mode`: `korado` \| `explora` |
| `GET` | `/explora/episodes` | Episode reading pages (stored summaries) |
| `GET` | `/explora/topics` | Topic cards |
| `POST` | `/audio/ingest` | Ingest a specific MP3 |
| `GET` | `/audio/list` | List available MP3s |
| `GET` | `/admin/episodes` | All indexed episodes |
| `GET` | `/admin/status` | Current ingestion status |
| `GET` | `/admin/stream` | Live ingestion progress (SSE) |
| `POST` | `/reindex` | Rebuild vector index |
| `POST` | `/tts` | Text-to-speech (returns MP3) |
| `GET` | `/kg/entities/search` | Search knowledge graph |
| `GET` | `/metrics` | Prometheus metrics |
| `GET` | `/health` | Health check |

**Access levels.** `/health`, `/auth/login` and `/auth/register` are public.
Everything else needs a session cookie from an approved account; `/admin/*`,
`/agents/*`, `/ingest`, `/reindex`, `/audio/*` and `/metrics` additionally
require the `admin` role. Scripts and curl can use the `X-Admin-Token` header
instead of a cookie for the admin endpoints.

`/ask*` and `/tts` are capped per account per day (`ASK_DAILY_LIMIT`,
`TTS_DAILY_LIMIT`) because each call spends real API credit.

---

## Make Commands

```bash
make up            # Start all services
make down          # Stop all services
make logs          # Follow all logs
make logs-web      # Follow web service logs
make logs-worker   # Follow worker logs
make shell         # Shell into web container
make shell-db      # PostgreSQL shell
make db-backup     # Backup database
make status        # Health check
make rebuild       # Full clean rebuild
```

---

## Configuration Reference

Key `.env` variables beyond the required ones above:

| Variable | Default | Description |
|----------|---------|-------------|
| `WHISPER_MODEL` | `large-v3-turbo` | Transcription model |
| `WHISPER_DEVICE` | `cpu` | `cpu` or `cuda` |
| `EMBEDDING_MODEL` | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | Embedding model |
| `EMBEDDINGS_BACKEND` | `local` | `local` or `openai` |
| `ANTHROPIC_MODEL` | `claude-haiku-5-5` | Model for answers, rewrites and extraction |
| `ANSWER_EFFORT` | `low` | `low` / `medium` / `high` — answer thinking depth |
| `TOP_K` | `20` | Number of retrieval results |
| `MAX_CONTEXT_ITEMS` | `20` | Passages passed to the model |
| `MAX_CONTEXT_CHARS` | `30000` | Max context passed to LLM |
| `ENABLE_DIARIZATION` | `true` | Enable speaker separation |
| `ENABLE_RERANK` | `false` | Enable cross-encoder re-ranking |
| `ENABLE_MULTI_QUERY` | `false` | Enable query rewriting |
| `DEFAULT_KORADO_ONLY` | `true` | Retrieve guest-only segments |
| `ADMIN_TOKEN` | _(unset)_ | Token for protected endpoints |
| `ELEVENLABS_API_KEY` | _(unset)_ | ElevenLabs for voice cloning |

---

## Tech Stack

- **Python 3.11**, FastAPI, Uvicorn
- **PostgreSQL 15** + pgvector (vector similarity search)
- **Redis** + RQ (job queue, caching, session memory)
- **pyannote.audio** (speaker diarization)
- **Faster-Whisper / Groq / OpenAI Whisper** (transcription)
- **sentence-transformers** (local embeddings)
- **Anthropic Claude Haiku 5.5** (answers, extraction, knowledge builds)
- **Docker Compose** (deployment)
