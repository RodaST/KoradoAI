Korado AI
=========

A conversational AI that answers questions **as Korado** — a Croatian podcast guest who has spoken across 100+ episodes. Instead of searching a podcast archive, you are talking directly to an AI trained on everything Korado has said.

The system ingests podcast audio, isolates Korado's voice (speaker diarization), transcribes his speech, extracts his answers into a knowledge base, and serves a chat interface where questions are answered in Korado's own voice and style.

---

How it works
------------

```
Audio file
    │
    ▼
Speaker diarization ──► isolates Korado's voice, discards host
    │
    ▼
Transcription (faster-whisper, Croatian)
    │
    ▼
QA extraction ──► host question + Korado answer pairs stored in PostgreSQL
    │
    ▼
Embedding ──► pgvector HNSW index
    │
    ▼
User asks question
    │
    ▼
Hybrid retrieval (vector + keyword + MMR + re-ranking)
    │
    ▼
LLM answers AS Korado in first person, citing episodes
```

---

Quick start (Docker Compose)
-----------------------------

1. Copy the example env file and fill in your keys:

```bash
cp .env.example .env
# Edit .env — at minimum set HF_TOKEN and KORADO_NAME
```

2. Build and start all services:

```bash
docker compose up --build -d
```

3. Open the UI at http://localhost:8000

4. Go to the Ingest page, select your MP3 files, and start ingestion.

5. Once ingestion completes, go to the Chat page and start asking questions.

---

Environment variables
---------------------

| Variable | Required | Description |
|---|---|---|
| `KORADO_NAME` | Yes | The guest's real name (e.g. "Ivan Korado"). Used in the AI persona prompt. |
| `GUEST_NAME` | Yes | Same name — used during QA extraction to attribute answers correctly. |
| `HF_TOKEN` | **Critical** | HuggingFace token for pyannote speaker diarization. Without this, all speakers (host + guest) are mixed. Get one at huggingface.co → Settings → Access Tokens. Also accept [pyannote/speaker-diarization-3.1](https://huggingface.co/pyannote/speaker-diarization-3.1) terms. |
| `ANTHROPIC_API_KEY` | Optional | Powers the in-app AI agents (Code, Debug, Monitor). |
| `OPENAI_API_KEY` | Optional | Alternative LLM backend for answer generation and query rewriting. |
| `OLLAMA_BASE_URL` | Optional | Local Ollama instance (default: `http://host.docker.internal:11434`). |
| `OLLAMA_ANSWER_MODEL` | Optional | Model for answer generation (default: `llama3.2:3b`). |
| `WHISPER_MODEL` | Optional | Whisper model size (default: `large-v3`). Smaller: `medium`, `small`. |
| `ADMIN_TOKEN` | Optional | If set, all `/admin/*` and `/agents/*` endpoints require `X-Admin-Token` header. |

---

Why HF_TOKEN is critical
------------------------

Without a HuggingFace token, speaker diarization is skipped. This means:

- Korado's speech is NOT separated from the host's speech
- The knowledge base contains answers from BOTH speakers mixed together
- The AI will sometimes answer as the host, not as Korado

To fix this:
1. Create a free account at huggingface.co
2. Go to Settings → Access Tokens → New token (read permission)
3. Accept the model terms at huggingface.co/pyannote/speaker-diarization-3.1
4. Add `HF_TOKEN=hf_...` to your `.env`

---

Services
--------

| Service | Port | Purpose |
|---|---|---|
| Web (FastAPI) | 8000 | Chat UI, ingest UI, admin UI, API |
| PostgreSQL | 5432 | Episodes, segments, QA pairs, vectors, knowledge graph |
| Redis | 6379 | Job queue (RQ), answer cache, log buffer |
| Prometheus | 9090 | Metrics collection |
| Grafana | 3000 | Monitoring dashboards (login: admin/admin) |

---

API overview
------------

```
POST /ask               — ask a question, get Korado's answer
POST /ask/agentic       — agentic RAG with session memory
POST /ingest            — trigger ingestion of all MP3s in /data/audio
POST /audio/ingest      — ingest a specific MP3 file
POST /reindex           — rebuild the vector index
GET  /admin/status      — current ingestion status
GET  /admin/stream      — SSE stream of ingestion progress
GET  /admin/episodes    — list all indexed episodes
GET  /health            — service health check

POST /agents/code       — AI code analyst for this codebase (requires ANTHROPIC_API_KEY)
POST /agents/debug      — AI system debugger
GET  /agents/monitor    — AI health monitor
```

---

Local development (without Docker)
------------------------------------

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Start Redis (required)
docker run -p 6379:6379 redis:7-alpine

# Start PostgreSQL with pgvector (required)
docker run -e POSTGRES_DB=korado -e POSTGRES_USER=korado \
  -e POSTGRES_PASSWORD=korado_secure_password \
  -p 5432:5432 ankane/pgvector

# Start web app
uvicorn app.main:app --reload

# Start worker (separate terminal)
rq worker --url redis://localhost:6379/0 korado
```

---

Ingestion pipeline phases
--------------------------

| Phase | Duration | Description |
|---|---|---|
| Diarization | 5–30 min | Identifies speakers, isolates Korado's voice |
| Transcription | 10–60 min | Whisper transcribes Croatian speech |
| QA Extraction | 5–20 min | LLM extracts host-question → Korado-answer pairs |
| KG Extraction | 2–5 min | Entities (people, topics, orgs) extracted |
| Embedding | 1–5 min | Vectors generated and stored in pgvector |
