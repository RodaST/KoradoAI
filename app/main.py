import os
from pathlib import Path
from fastapi import FastAPI, HTTPException, BackgroundTasks, Depends, Header
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST
from prometheus_client import CollectorRegistry
from prometheus_client import multiprocess
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from .models import AskRequest, ReindexRequest, CodeAgentRequest, DebugAgentRequest, FeedbackRequest
from . import ingest as ingest_mod
from . import rag as rag_mod
from . import agentic_rag_simple as agentic_rag
from .status import IngestStatus
from .database import get_db_cursor, check_database_health
from redis import Redis
from rq import Queue
from . import worker as worker_mod
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse
import asyncio, json, io

status = IngestStatus()


def require_admin(x_admin_token: str | None = Header(None)):
    """If ADMIN_TOKEN is set in env, require incoming header X-Admin-Token to match.
    If ADMIN_TOKEN is not set, allow access (convenience for dev).
    """
    token = os.getenv("ADMIN_TOKEN")
    if token:
        if x_admin_token != token:
            raise HTTPException(status_code=401, detail="Unauthorized")
    return None

app = FastAPI(title="Korado AI")


@app.on_event("startup")
def _install_redis_log_handler():
    try:
        from .log_handler import install as install_log_handler
        install_log_handler()
    except Exception:
        pass  # Non-fatal: app works without log buffering


# Prometheus metrics
REQUEST_COUNT = Counter('http_requests_total', 'Total HTTP requests', ['method', 'endpoint', 'http_status'])
REQUEST_LATENCY = Histogram('http_request_latency_seconds', 'HTTP request latency', ['endpoint'])


@app.middleware("http")
async def prometheus_middleware(request, call_next):
    import time
    start = time.time()
    response = await call_next(request)
    resp_time = time.time() - start
    try:
        REQUEST_COUNT.labels(method=request.method, endpoint=request.url.path, http_status=response.status_code).inc()
        REQUEST_LATENCY.labels(endpoint=request.url.path).observe(resp_time)
    except Exception:
        pass
    return response


@app.get('/metrics')
def metrics():
    # Use the default collector registry (multiprocess support omitted for single-process)
    data = generate_latest()
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)

# --- API routes ---

@app.get("/audio/list")
def list_audio_files():
    """Return a list of available MP3 files in the audio folder."""
    audio_dir = Path(os.getenv("DATA_DIR", "/app/data")) / "audio"
    files = [f.name for f in audio_dir.glob("*.mp3")]
    return {"files": files}

@app.post("/audio/ingest")
async def ingest_audio_file(request: Request, background_tasks: BackgroundTasks, _=Depends(require_admin)):
    """Ingest a specific MP3 file by filename from the audio folder."""
    body = await request.json()
    filename = body.get("filename")
    if not filename:
        raise HTTPException(status_code=400, detail="filename is required")
    
    audio_dir = Path(os.getenv("DATA_DIR", "/app/data")) / "audio"
    mp3_path = audio_dir / filename
    if not mp3_path.exists() or not mp3_path.name.endswith(".mp3"):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        try:
            redis_conn = Redis.from_url(redis_url)
            q = Queue("korado", connection=redis_conn)
            status.queued(filename)
            q.enqueue("app.worker.enqueue_ingest_single_mp3_and_index", str(mp3_path), job_timeout=7200)
        except Exception:
            background_tasks.add_task(_background_ingest_single_mp3_and_index, mp3_path)
        return {"status": "scheduled", "file": filename}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

def _background_ingest_single_mp3_and_index(mp3_path: Path):
    try:
        status.set_phase("starting", percent=1)
        ingest_mod.ingest_single_mp3(
            mp3_path,
            whisper_model=os.getenv("WHISPER_MODEL","large-v3"),
            device=os.getenv("WHISPER_DEVICE","auto"),
            compute_type=os.getenv("WHISPER_COMPUTE_TYPE","float16")
        )
        status.set_phase("indexing", percent=90)
        rag_mod.build_index()
        status.done(ok=True, message="mp3 ingest+index complete")
    except Exception as e:
        status.done(ok=False, message=str(e))

@app.get("/admin/status")
def admin_status():
    return JSONResponse(content=status.read())

@app.get("/admin/stream")
async def admin_stream(request: Request):
    async def event_gen():
        last = None
        while True:
            if await request.is_disconnected():
                break
            s = status.read()
            if s != last:
                yield f"data: {json.dumps(s, ensure_ascii=False)}\n\n"
                last = s
            await asyncio.sleep(1.0)
    return StreamingResponse(event_gen(), media_type="text/event-stream")

@app.post("/ingest")
def ingest(background_tasks: BackgroundTasks, _=Depends(require_admin)):
    """Trigger ingestion of all mp3 files in AUDIO_DIR."""
    try:
        redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        try:
            redis_conn = Redis.from_url(redis_url)
            q = Queue("korado", connection=redis_conn)
            status.queued("batch")
            q.enqueue("app.worker.enqueue_ingest_all_mp3s_and_index", job_timeout=7200)
        except Exception:
            background_tasks.add_task(_background_ingest_all_mp3s_and_index)
        return {"status": "scheduled", "kind": "mp3_batch"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

def _background_ingest_all_mp3s_and_index():
    try:
        status.set_phase("starting", percent=1)
        res = ingest_mod.ingest_all_mp3s()
        status.set_phase("indexing", percent=90)
        rag_mod.build_index()
        status.done(ok=True, message="mp3 ingest+index complete")
    except Exception as e:
        status.done(ok=False, message=str(e))

## Removed: /ingest/backfill-next endpoint and related logic

## Removed: /ingest/check-new endpoint and related logic

@app.post("/reindex")
def reindex(req: ReindexRequest, background_tasks: BackgroundTasks, _=Depends(require_admin)):
    try:
        redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        try:
            redis_conn = Redis.from_url(redis_url)
            q = Queue("korado", connection=redis_conn)
            q.enqueue("app.worker.enqueue_reindex", req.korado_only if req.korado_only is not None else True, job_timeout=3600)
        except Exception:
            background_tasks.add_task(_background_reindex, req.korado_only if req.korado_only is not None else True)
        return {"scheduled": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _background_reindex(korado_only: bool):
    try:
        status.set_phase('reindexing', percent=1)
        res = rag_mod.build_index(korado_only=korado_only)
        status.set_phase('reindex_done', percent=100)
    except Exception as e:
        status.done(ok=False, message=str(e))
    
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))

@app.get("/admin/episodes")
def admin_episodes():
    """
    Returns all episodes with: episode_id, title, podcast name, duration, 
    segments_count, qa_count, status.
    """
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT
                    e.id,
                    e.title,
                    p.series_name AS podcast_name,
                    e.duration_seconds,
                    e.status,
                    e.created_at,
                    COALESCE(seg.cnt, 0) AS segments_count,
                    COALESCE(qa.cnt, 0) AS qa_count
                FROM episodes e
                JOIN podcasts p ON p.id = e.podcast_id
                LEFT JOIN (
                    SELECT episode_id, COUNT(*) AS cnt FROM segments GROUP BY episode_id
                ) seg ON seg.episode_id = e.id
                LEFT JOIN (
                    SELECT episode_id, COUNT(*) AS cnt FROM qa_pairs GROUP BY episode_id
                ) qa ON qa.episode_id = e.id
                ORDER BY e.created_at DESC
            """)
            rows = cur.fetchall()
            
        items = [{
            "id": r['id'],
            "title": r['title'] or "(no title)",
            "podcast": r['podcast_name'],
            "duration_sec": int(r['duration_seconds'] or 0),
            "status": r['status'],
            "created_at": str(r['created_at']),
            "segments_count": int(r['segments_count']),
            "qa_count": int(r['qa_count']),
        } for r in rows]
        
        return {"items": items}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/admin/database/health")
def admin_database_health():
    """Check database health and return statistics."""
    try:
        health = check_database_health()
        return health
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get('/health')
def health():
    return {"status": "ok"}

@app.post("/ask/agentic")
def ask_agentic_endpoint(req: AskRequest, session_id: str = None):
    """
    Agentic RAG endpoint (Level 2) - uses planning, tools, and memory.
    
    Args:
        req: Question request
        session_id: Optional session ID for conversation memory
    
    Returns:
        Answer with sources, confidence, and reasoning steps
    """
    try:
        session = session_id or req.dict().get("session_id", "default")
        result = agentic_rag.ask_agentic(req.question, session_id=session)
        return result
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/ask")
def ask(req: AskRequest):
    """Traditional RAG endpoint — fast single-shot retrieval."""
    try:
        return rag_mod.ask(req.question, korado_only=req.korado_only, session_id=req.session_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/ask/stream")
def ask_stream(req: AskRequest):
    """Streaming RAG — returns Server-Sent Events (text/event-stream).
    Each SSE event carries a token chunk. Final event is 'data: [DONE]'.
    """
    def event_gen():
        try:
            import json as _json
            result = rag_mod.ask(req.question, korado_only=req.korado_only, session_id=req.session_id)
            answer = result.get("answer", "")
            sources = result.get("sources", [])
            suggestions = result.get("suggestions", [])
            # Stream answer word-by-word for smooth UX
            words = answer.split(" ")
            for i, word in enumerate(words):
                chunk = word if i == 0 else " " + word
                yield f"data: {_json.dumps({'token': chunk})}\n\n"
            # Send sources + suggestions as final metadata event
            yield f"data: {_json.dumps({'sources': sources, 'confidence': result.get('confidence', ''), 'suggestions': suggestions})}\n\n"
            yield "data: [DONE]\n\n"
        except Exception as e:
            yield f"data: {_json.dumps({'error': str(e)})}\n\n"
            yield "data: [DONE]\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@app.post("/feedback")
def submit_feedback(req: FeedbackRequest):
    """Store user thumbs-up/down feedback on an answer for quality monitoring."""
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                INSERT INTO feedback (question, answer, rating, comment, created_at)
                VALUES (%s, %s, %s, %s, NOW())
            """, (req.question, req.answer, req.rating, req.comment))
        return {"status": "ok"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tts")
def text_to_speech(text: str):
    """Convert text to speech (MP3). Uses ElevenLabs if configured, else gTTS."""
    if not text or not text.strip():
        raise HTTPException(status_code=400, detail="text is required")
    try:
        from .tts import synthesize
        audio_bytes = synthesize(text.strip())
        return StreamingResponse(
            io.BytesIO(audio_bytes),
            media_type="audio/mpeg",
            headers={"Content-Disposition": "inline; filename=korado.mp3"},
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# --- Knowledge Graph API ---
@app.get("/kg/entities/search")
def search_kg_entities(q: str, entity_type: str = None, limit: int = 10):
    """Search for entities in the knowledge graph."""
    try:
        from .knowledge_graph import search_entities
        return {"entities": search_entities(q, entity_type, limit)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/kg/entities/{entity_id}")
def get_kg_entity(entity_id: int):
    """Get detailed information about an entity."""
    try:
        from .knowledge_graph import get_entity_context
        context = get_entity_context(entity_id)
        if not context:
            raise HTTPException(status_code=404, detail="Entity not found")
        return context
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/kg/episode/{episode_id}/entities")
def get_episode_kg_entities(episode_id: int):
    """Get all entities mentioned in an episode."""
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT 
                    e.id, e.name, et.name as entity_type,
                    ee.mention_count, ee.importance_score
                FROM episode_entities ee
                JOIN entities e ON ee.entity_id = e.id
                JOIN entity_types et ON e.entity_type_id = et.id
                WHERE ee.episode_id = %s
                ORDER BY ee.importance_score DESC
            """, (episode_id,))
            entities = [dict(row) for row in cur.fetchall()]
        return {"episode_id": episode_id, "entities": entities}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/kg/episode/{episode_id}/topics")
def get_episode_kg_topics(episode_id: int):
    """Get topics discussed in an episode."""
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT 
                    t.id, t.name, t.description,
                    et.relevance_score
                FROM episode_topics et
                JOIN topics t ON et.topic_id = t.id
                WHERE et.episode_id = %s
                ORDER BY et.relevance_score DESC
            """, (episode_id,))
            topics = [dict(row) for row in cur.fetchall()]
        return {"episode_id": episode_id, "topics": topics}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/kg/graph/cooccurrences")
def get_kg_cooccurrences(min_count: int = 2, limit: int = 50):
    """Get entity co-occurrence network."""
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT 
                    entity1_name as source,
                    entity2_name as target,
                    cooccurrence_count as weight
                FROM entity_cooccurrences
                WHERE cooccurrence_count >= %s
                ORDER BY cooccurrence_count DESC
                LIMIT %s
            """, (min_count, limit))
            edges = [dict(row) for row in cur.fetchall()]
        return {"edges": edges}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# --- Health Monitoring Endpoints ---

@app.get("/admin/health/monitor")
def monitor_all_jobs(_=Depends(require_admin)):
    """Monitor all active jobs and detect stuck/stalled jobs."""
    try:
        redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        redis_conn = Redis.from_url(redis_url)
        
        from .health_monitor import HealthMonitor
        monitor = HealthMonitor(redis_conn)
        
        report = monitor.monitor_all_jobs()
        return report
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/admin/health/job/{video_id}")
def check_job_health(video_id: str, _=Depends(require_admin)):
    """Check health of a specific job."""
    try:
        redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        redis_conn = Redis.from_url(redis_url)
        
        from .health_monitor import HealthMonitor
        monitor = HealthMonitor(redis_conn)
        
        health = monitor.check_job_health(video_id)
        return health
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/admin/health/recover/{video_id}")
def recover_stuck_job(video_id: str, _=Depends(require_admin)):
    """Attempt to auto-recover a stuck job."""
    try:
        redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        redis_conn = Redis.from_url(redis_url)
        
        from .health_monitor import HealthMonitor
        monitor = HealthMonitor(redis_conn)
        
        result = monitor.auto_recover_job(video_id)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# --- Agentic endpoints ---

@app.post("/agents/code")
def agents_code(req: CodeAgentRequest, _=Depends(require_admin)):
    """CodeAgent: analyze the codebase and propose fixes/improvements for a given task."""
    try:
        from .agents import CodeAgent
        agent = CodeAgent()
        message = req.task
        if req.file_path:
            message += f"\n\nFocus on file: {req.file_path}"
        return agent.run(message)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/agents/debug")
def agents_debug(req: DebugAgentRequest, _=Depends(require_admin)):
    """DebugAgent: diagnose a live system issue using logs, DB state, and queue status."""
    try:
        from .agents import DebugAgent
        agent = DebugAgent()
        return agent.run(req.issue)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/agents/monitor")
def agents_monitor(verbose: bool = False, _=Depends(require_admin)):
    """MonitorAgent: full health snapshot across ingestion pipeline, workers, RAG quality, and disk."""
    try:
        from .agents import MonitorAgent
        agent = MonitorAgent()
        message = "Perform a full system health check."
        if verbose:
            message += " Include detailed metrics for every subsystem."
        return agent.run(message)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/admin/evaluate")
def run_evaluation(
    questions: list[str] | None = None,
    korado_only: bool = True,
    _=Depends(require_admin),
):
    """Run LLM-as-judge RAG evaluation.

    POST body (optional JSON array of questions):
      ["Što misliš o AI?", "Kako si počeo s podcastom?"]

    Returns per-question faithfulness / relevance / recall scores + averages.
    This is a long-running call (1-2 min for default 5 questions).
    """
    try:
        from .evaluation import evaluate, DEFAULT_TEST_QUESTIONS
        qs = questions or DEFAULT_TEST_QUESTIONS
        report = evaluate(qs, korado_only=korado_only)
        from dataclasses import asdict
        return asdict(report)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# --- Static file serving ---
# Serve audio files from /data/audio
data_dir = Path(os.getenv("DATA_DIR", "/app/data"))
audio_dir = data_dir / "audio"
if audio_dir.exists():
    app.mount("/data/audio", StaticFiles(directory=str(audio_dir)), name="audio")

# --- Static UI (mount last so it doesn't shadow API routes) ---
static_dir = Path(__file__).parent / "static"
app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
