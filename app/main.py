import logging
import os
from pathlib import Path
from fastapi import FastAPI, HTTPException, BackgroundTasks, Depends, Header, Query
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST
from prometheus_client import CollectorRegistry
from prometheus_client import multiprocess
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from .models import AskRequest, ReindexRequest, CodeAgentRequest, DebugAgentRequest, FeedbackRequest, TtsRequest
from .auth import (
    auth_middleware,
    require_admin,
    require_approved_user,
    router as auth_router,
    admin_router as auth_admin_router,
    check_rate,
)
from .conversations import (
    router as conversations_router,
    resolve_conversation,
    save_turn,
    warm_memory,
    memory_session_id,
)
from . import ingest as ingest_mod
from . import rag as rag_mod
from .status import IngestStatus
from .database import get_db_cursor, check_database_health
from redis import Redis
from rq import Queue
from . import worker as worker_mod
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse
import asyncio, json, io

logger = logging.getLogger(__name__)

status = IngestStatus()


app = FastAPI(title="Korado AI")

# Registered before the Prometheus middleware below so that one ends up
# outermost and still records requests this gate rejects.
app.middleware("http")(auth_middleware)

app.include_router(auth_router)
app.include_router(auth_admin_router)
app.include_router(conversations_router)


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
        # F22: label by the matched route *template* (e.g. /kg/entities/{entity_id}),
        # not the raw path — otherwise every distinct id explodes the series count.
        # Unmatched paths (404s) collapse to a single bounded label.
        route = request.scope.get("route")
        endpoint = getattr(route, "path", None) or "unmatched"
        REQUEST_COUNT.labels(method=request.method, endpoint=endpoint, http_status=response.status_code).inc()
        REQUEST_LATENCY.labels(endpoint=endpoint).observe(resp_time)
    except Exception:
        pass
    return response


@app.get('/metrics')
def metrics(_admin=Depends(require_admin)):
    # Use the default collector registry (multiprocess support omitted for single-process)
    data = generate_latest()
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)

# --- API routes ---

@app.get("/audio/list")
def list_audio_files(_admin=Depends(require_admin)):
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
    
    audio_dir = (Path(os.getenv("DATA_DIR", "/app/data")) / "audio").resolve()
    # Reject path traversal (F5): only a bare filename directly inside audio_dir.
    safe_name = Path(filename).name
    mp3_path = (audio_dir / safe_name).resolve()
    if (
        safe_name != filename
        or mp3_path.parent != audio_dir
        or not mp3_path.name.endswith(".mp3")
        or not mp3_path.exists()
    ):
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
    # Fallback when Redis/RQ is unavailable — must mirror
    # worker.enqueue_ingest_single_mp3_and_index: rebuild only this episode's
    # segment chunks (a no-arg build_segment_index re-enriches the whole corpus
    # through the LLM) and flush the answer cache so stale answers don't survive.
    try:
        status.set_phase("starting", percent=1)
        result = ingest_mod.ingest_single_mp3(
            mp3_path,
            whisper_model=os.getenv("WHISPER_MODEL","large-v3"),
            device=os.getenv("WHISPER_DEVICE","auto"),
            compute_type=os.getenv("WHISPER_COMPUTE_TYPE","float16")
        )
        status.set_phase("indexing", percent=90)
        rag_mod.build_index()
        status.set_phase("segment_indexing", percent=95)
        rag_mod.build_segment_index(episode_id=result.get("episode_db_id"))
        worker_mod._flush_answer_cache()
        status.done(ok=True, message="mp3 ingest+index complete")
    except Exception as e:
        status.done(ok=False, message=str(e))

@app.get("/admin/status")
def admin_status(_admin=Depends(require_admin)):
    return JSONResponse(content=status.read())

@app.get("/admin/stream")
async def admin_stream(request: Request, _admin=Depends(require_admin)):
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
        status.set_phase("segment_indexing", percent=95)
        rag_mod.build_segment_index()
        worker_mod._flush_answer_cache()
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
def admin_episodes(_admin=Depends(require_admin)):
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
                    e.diarization_applied,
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
            "diarization_applied": bool(r['diarization_applied']),
            "created_at": str(r['created_at']),
            "segments_count": int(r['segments_count']),
            "qa_count": int(r['qa_count']),
        } for r in rows]
        
        return {"items": items}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/admin/database/health")
def admin_database_health(_admin=Depends(require_admin)):
    """Check database health and return statistics."""
    try:
        health = check_database_health()
        return health
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/admin/analytics")
def admin_analytics(days: int = Query(30, ge=1, le=365), _admin=Depends(require_admin)):
    """Aggregate feedback + query-trace analytics for the last N days.

    Powers /analytics.html. Admin-only: the response embeds users' questions
    and free-text corrections verbatim.
    """
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT
                    COUNT(*)::int AS total_queries,
                    COUNT(DISTINCT session_id)::int AS sessions,
                    SUM(CASE WHEN cache_hit THEN 1 ELSE 0 END)::int AS cache_hits,
                    AVG(top_similarity)::float AS avg_top_sim
                FROM query_traces
                WHERE created_at > NOW() - (%s || ' days')::interval
            """, (days,))
            volume = cur.fetchone() or {}

            cur.execute("""
                SELECT rating, COUNT(*)::int AS n
                FROM feedback
                WHERE created_at > NOW() - (%s || ' days')::interval
                GROUP BY rating
            """, (days,))
            rating_rows = cur.fetchall()
            ratings = {r["rating"]: r["n"] for r in rating_rows}

            cur.execute("""
                SELECT reason_tag, COUNT(*)::int AS n
                FROM feedback
                WHERE rating = 'down'
                  AND reason_tag IS NOT NULL
                  AND created_at > NOW() - (%s || ' days')::interval
                GROUP BY reason_tag
                ORDER BY n DESC
            """, (days,))
            reasons = [{"reason": r["reason_tag"], "count": r["n"]} for r in cur.fetchall()]

            cur.execute("""
                SELECT intent, COUNT(*)::int AS n
                FROM query_traces
                WHERE created_at > NOW() - (%s || ' days')::interval
                  AND intent IS NOT NULL
                GROUP BY intent
                ORDER BY n DESC
            """, (days,))
            intents = [{"intent": r["intent"], "count": r["n"]} for r in cur.fetchall()]

            cur.execute("""
                SELECT
                    CASE
                        WHEN confidence LIKE 'jako utemeljeno%%' THEN 'jako utemeljeno'
                        WHEN confidence LIKE 'utemeljeno%%'      THEN 'utemeljeno'
                        WHEN confidence LIKE 'slabo%%'           THEN 'slabo utemeljeno'
                        ELSE 'other'
                    END AS bucket,
                    COUNT(*)::int AS n
                FROM query_traces
                WHERE created_at > NOW() - (%s || ' days')::interval
                GROUP BY bucket
                ORDER BY n DESC
            """, (days,))
            confidence_dist = [{"bucket": r["bucket"], "count": r["n"]} for r in cur.fetchall()]

            cur.execute("""
                SELECT
                    f.question,
                    COUNT(*)::int AS down_count,
                    MAX(f.created_at) AS last_at,
                    STRING_AGG(DISTINCT f.reason_tag, ', ') AS reasons
                FROM feedback f
                WHERE f.rating = 'down'
                  AND f.created_at > NOW() - (%s || ' days')::interval
                GROUP BY f.question
                ORDER BY down_count DESC, last_at DESC
                LIMIT 20
            """, (days,))
            top_failing = [
                {
                    "question": r["question"],
                    "down_count": r["down_count"],
                    "last_at": r["last_at"].isoformat() if r["last_at"] else None,
                    "reasons": r["reasons"],
                } for r in cur.fetchall()
            ]

            cur.execute("""
                SELECT
                    f.id, f.question, f.answer, f.correction_text, f.reason_tag,
                    f.created_at, f.query_id,
                    qt.intent, qt.top_similarity, qt.confidence
                FROM feedback f
                LEFT JOIN query_traces qt ON qt.query_id = f.query_id
                WHERE f.correction_text IS NOT NULL
                  AND f.correction_text <> ''
                  AND f.created_at > NOW() - (%s || ' days')::interval
                ORDER BY f.created_at DESC
                LIMIT 50
            """, (days,))
            corrections = [
                {
                    "id": r["id"],
                    "question": r["question"],
                    "answer": (r["answer"] or "")[:400],
                    "correction": r["correction_text"],
                    "reason_tag": r["reason_tag"],
                    "intent": r["intent"],
                    "top_sim": r["top_similarity"],
                    "confidence": r["confidence"],
                    "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                } for r in cur.fetchall()
            ]

            cur.execute("""
                SELECT DATE_TRUNC('day', created_at)::date AS day,
                       COUNT(*)::int AS queries
                FROM query_traces
                WHERE created_at > NOW() - (%s || ' days')::interval
                GROUP BY day
                ORDER BY day
            """, (days,))
            daily = [{"day": r["day"].isoformat(), "queries": r["queries"]} for r in cur.fetchall()]

        return {
            "days": days,
            "volume": {
                "total_queries": int(volume.get("total_queries") or 0),
                "sessions": int(volume.get("sessions") or 0),
                "cache_hits": int(volume.get("cache_hits") or 0),
                "avg_top_sim": float(volume["avg_top_sim"]) if volume.get("avg_top_sim") is not None else None,
            },
            "ratings": {
                "up": int(ratings.get("up", 0)),
                "down": int(ratings.get("down", 0)),
            },
            "reasons": reasons,
            "intents": intents,
            "confidence_dist": confidence_dist,
            "top_failing": top_failing,
            "corrections": corrections,
            "daily": daily,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


_HEALTH_TIMEOUT_S = 1.5
_health_pool = None
_health_redis = None


def _health_checks() -> dict:
    """Probe DB, Redis and the RQ worker. Each value is "ok", "fail" or
    "unknown"; plus queue length and worker count when Redis answers.
    Exceptions are logged here and never returned to the caller."""
    global _health_redis
    out = {"db": "fail", "redis": "fail", "worker": "unknown"}
    try:
        with get_db_cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 1000")
            cur.execute("SELECT 1")
        out["db"] = "ok"
    except Exception:
        logger.warning("health: database check failed", exc_info=True)
    try:
        if _health_redis is None:
            # Short socket timeouts so a hung Redis cannot stall /health.
            _health_redis = Redis.from_url(
                os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                socket_connect_timeout=1, socket_timeout=1)
        _health_redis.ping()
        out["redis"] = "ok"
    except Exception:
        logger.warning("health: redis check failed", exc_info=True)
        return out
    try:
        from rq import Worker
        q = Queue("korado", connection=_health_redis)
        # A worker's registration key expires unless it keeps sending
        # heartbeats, so presence here means a live process.
        workers = Worker.all(queue=q)
        out["workers"] = len(workers)
        out["queue_length"] = q.count
        out["worker"] = "ok" if workers else "fail"
    except Exception:
        logger.warning("health: worker check failed", exc_info=True)
        out["worker"] = "fail"
    return out


@app.get('/health')
def health():
    """Unauthenticated health probe for scripts/healthcheck.sh.

    200 when database, Redis and at least one worker are up; 503 otherwise,
    with `failed` naming the components. Bounded to ~1.5 s: checks run in a
    helper thread, and anything not answered in time counts as failed.
    """
    import concurrent.futures as cf
    global _health_pool
    if _health_pool is None:
        _health_pool = cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="health")
    try:
        result = _health_pool.submit(_health_checks).result(timeout=_HEALTH_TIMEOUT_S)
    except cf.TimeoutError:
        logger.warning("health: checks timed out after %.1fs", _HEALTH_TIMEOUT_S)
        result = {"db": "unknown", "redis": "unknown", "worker": "unknown", "timeout": True}
    components = {k: result[k] for k in ("db", "redis", "worker")}
    failed = [k for k, v in components.items() if v != "ok"]
    body = {"status": "ok" if not failed else "fail", "components": components, "failed": failed}
    for k in ("queue_length", "workers", "timeout"):
        if k in result:
            body[k] = result[k]
    return JSONResponse(body, status_code=200 if not failed else 503)

def _enforce_quota(bucket: str, user: dict, limit_env: str, default: str, window: int, message: str):
    """Per-user spend cap. Each answered question costs real LLM credit, so the
    ceiling is per account rather than per IP — an IP is free to change.

    Admins are exempt: they own the API keys being spent, and a limit that locks
    the operator out of their own system during ingestion testing is worse than
    no limit.
    """
    if user.get("role") == "admin":
        return
    limit = int(os.getenv(limit_env, default))
    if not check_rate(bucket, str(user["user_id"]), limit, window):
        raise HTTPException(status_code=429, detail=message)


def _ask_quota(user: dict):
    _enforce_quota("ask_daily", user, "ASK_DAILY_LIMIT", "30", 86400,
                   "Dosegli ste dnevni limit pitanja. Pokušajte ponovno sutra.")
    _enforce_quota("ask_burst", user, "ASK_BURST_PER_MIN", "10", 60,
                   "Previše pitanja u kratkom vremenu. Pričekajte minutu.")


@app.post("/ask")
def ask(req: AskRequest, user=Depends(require_approved_user)):
    """Traditional RAG endpoint — fast single-shot retrieval."""
    _ask_quota(user)
    conversation_id = resolve_conversation(user["user_id"], req.conversation_id)
    warm_memory(conversation_id)
    try:
        result = rag_mod.ask(
            req.question,
            korado_only=req.korado_only,
            session_id=memory_session_id(conversation_id),
            user_id=user["user_id"],
            mode=req.mode,
        )
        result["conversation_id"] = conversation_id
        save_turn(conversation_id, req.question, result.get("answer", ""), result.get("sources"),
                  mode=result.get("mode", req.mode))
        return result
    except Exception as e:
        logger.exception("Ask failed")
        raise HTTPException(status_code=500, detail="Interna pogreška")


@app.post("/ask/stream")
def ask_stream(req: AskRequest, user=Depends(require_approved_user)):
    """Streaming RAG — returns Server-Sent Events (text/event-stream).

    Streams real LLM tokens as they are generated (true time-to-first-token),
    then a final metadata event with sources/confidence/suggestions, then
    'data: [DONE]'. Cached/canned answers are emitted as a single token frame.
    """
    _ask_quota(user)
    conversation_id = resolve_conversation(user["user_id"], req.conversation_id)
    warm_memory(conversation_id)

    def event_gen():
        import json as _json
        answer_parts: list[str] = []
        final_meta: dict = {}
        try:
            for kind, val in rag_mod.ask_streaming(
                req.question,
                korado_only=req.korado_only,
                session_id=memory_session_id(conversation_id),
                user_id=user["user_id"],
                mode=req.mode,
            ):
                if kind == "sources":
                    # Sent before the answer streams, so sources show at once.
                    yield f"data: {_json.dumps({'early_sources': val})}\n\n"
                elif kind == "token":
                    answer_parts.append(val)
                    yield f"data: {_json.dumps({'token': val})}\n\n"
                elif kind == "error":
                    yield f"data: {_json.dumps({'error': val})}\n\n"
                elif kind == "meta":
                    final_meta = val
                    meta = {
                        'sources': val.get('sources', []),
                        'confidence': val.get('confidence', ''),
                        'suggestions': val.get('suggestions', []),
                        'query_id': val.get('query_id'),
                        'answer_mode': val.get('answer_mode', 'grounded'),
                        'follow_up_questions': val.get('follow_up_questions', []),
                        'validation': val.get('validation'),
                        'conversation_id': conversation_id,
                        'mode': val.get('mode', req.mode),
                    }
                    yield f"data: {_json.dumps(meta)}\n\n"
            # Persisted after the stream completes so the transcript records the
            # answer the user actually saw.
            answer = final_meta.get("answer") or "".join(answer_parts)
            if answer:
                save_turn(conversation_id, req.question, answer, final_meta.get("sources"),
                          mode=final_meta.get("mode", req.mode))
            yield "data: [DONE]\n\n"
        except Exception:
            logger.exception("Streaming ask failed")
            yield f"data: {_json.dumps({'error': 'Interna pogreška'})}\n\n"
            yield "data: [DONE]\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@app.get("/explora/episodes")
def explora_episodes(user=Depends(require_approved_user)):
    """Reading pages for every episode — stored summaries, no LLM call."""
    with get_db_cursor() as cur:
        cur.execute(
            """
            SELECT e.id, e.title, e.air_date, e.duration_seconds, e.audio_url,
                   s.summary_short, s.summary_long, s.topics, s.key_quotes
            FROM episodes e
            LEFT JOIN episode_summaries s ON s.episode_id = e.id
            WHERE e.status = 'completed'
            ORDER BY e.air_date DESC NULLS LAST, e.id DESC
            """
        )
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["air_date"] = r["air_date"].isoformat() if r["air_date"] else None
    return {"episodes": rows}


@app.get("/explora/topics")
def explora_topics(user=Depends(require_approved_user)):
    """Topic cards — Korado's stance per theme across all episodes."""
    with get_db_cursor() as cur:
        cur.execute(
            """
            SELECT id, title, card, keywords, fact_count, first_date, last_date,
                   cardinality(episode_ids) AS episode_count
            FROM topic_cards ORDER BY fact_count DESC
            """
        )
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        for k in ("first_date", "last_date"):
            r[k] = r[k].isoformat() if r[k] else None
    return {"topics": rows}


@app.post("/feedback")
def submit_feedback(req: FeedbackRequest, user=Depends(require_approved_user)):
    """Store structured user feedback on an answer for quality monitoring and future tuning."""
    _enforce_quota("feedback_daily", user, "FEEDBACK_DAILY_LIMIT", "60", 86400,
                   "Dosegli ste dnevni limit ocjena.")
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                INSERT INTO feedback
                    (question, answer, rating, comment, query_id, reason_tag,
                     correction_text, user_id, conversation_id, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            """, (
                req.question, req.answer, req.rating, req.comment,
                req.query_id, req.reason_tag, req.correction_text,
                user["user_id"], req.conversation_id,
            ))
        return {"status": "ok"}
    except Exception:
        logger.exception("Feedback insert failed")
        raise HTTPException(status_code=500, detail="Interna pogreška")


@app.post("/tts")
def text_to_speech(req: TtsRequest, user=Depends(require_approved_user)):
    """Convert text to speech (MP3). Uses ElevenLabs if configured, else gTTS.

    Was a query parameter with no length limit — a public URL that billed the
    ElevenLabs account per character.
    """
    _enforce_quota("tts_daily", user, "TTS_DAILY_LIMIT", "10", 86400,
                   "Dosegli ste dnevni limit izgovorenih odgovora.")
    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Tekst je obavezan")
    try:
        from .tts import synthesize
        audio_bytes = synthesize(text)
        return StreamingResponse(
            io.BytesIO(audio_bytes),
            media_type="audio/mpeg",
            headers={"Content-Disposition": "inline; filename=korado.mp3"},
        )
    except Exception:
        logger.exception("TTS failed")
        raise HTTPException(status_code=500, detail="Interna pogreška")


# --- Knowledge Graph API ---
@app.get("/kg/entities/search")
def search_kg_entities(q: str = Query(max_length=200), entity_type: str = Query(None, max_length=50),
                       limit: int = Query(10, ge=1, le=100), _user=Depends(require_approved_user)):
    """Search for entities in the knowledge graph."""
    try:
        from .knowledge_graph import search_entities
        return {"entities": search_entities(q, entity_type, limit)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/kg/entities/{entity_id}")
def get_kg_entity(entity_id: int, _user=Depends(require_approved_user)):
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
def get_episode_kg_entities(episode_id: int, _user=Depends(require_approved_user)):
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
def get_episode_kg_topics(episode_id: int, _user=Depends(require_approved_user)):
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
def get_kg_cooccurrences(min_count: int = Query(2, ge=1, le=1000),
                         limit: int = Query(50, ge=1, le=200), _user=Depends(require_approved_user)):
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


@app.get("/admin/unanswered")
def admin_unanswered(
    status_filter: str = "open",
    limit: int = 100,
    _=Depends(require_admin),
):
    """List socratic-mode questions that lacked sufficient grounding.

    Useful for spotting topics users care about that aren't yet covered by
    indexed episodes. Filter by status: open | queued | answered | ignored | all.
    """
    try:
        with get_db_cursor() as cur:
            if status_filter == "all":
                cur.execute(
                    """
                    SELECT id, question, intent, top_sim, ask_count, status,
                           first_asked_at, last_asked_at
                    FROM unanswered_questions
                    ORDER BY ask_count DESC, last_asked_at DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
            else:
                cur.execute(
                    """
                    SELECT id, question, intent, top_sim, ask_count, status,
                           first_asked_at, last_asked_at
                    FROM unanswered_questions
                    WHERE status = %s
                    ORDER BY ask_count DESC, last_asked_at DESC
                    LIMIT %s
                    """,
                    (status_filter, limit),
                )
            rows = cur.fetchall()
        return {"count": len(rows), "items": [dict(r) for r in rows]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.patch("/admin/unanswered/{qid}")
def admin_unanswered_update(
    qid: int,
    payload: dict,
    _=Depends(require_admin),
):
    """Update an unanswered_questions row — typically to set status."""
    new_status = (payload or {}).get("status")
    if new_status not in ("open", "queued", "answered", "ignored"):
        raise HTTPException(status_code=400, detail="Invalid status")
    try:
        with get_db_cursor() as cur:
            cur.execute(
                "UPDATE unanswered_questions SET status = %s WHERE id = %s",
                (new_status, qid),
            )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Not found")
        return {"id": qid, "status": new_status}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/admin/persona")
def admin_persona_list(_=Depends(require_admin)):
    """List all Korado persona principles (admin curation UI)."""
    try:
        from .persona_extract import list_all_principles
        items = list_all_principles()
        return {"count": len(items), "items": items}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


import threading as _threading

_PERSONA_LOCK_KEY = "persona_build:lock"
_PERSONA_STATUS_KEY = "persona_build:status"


def _persona_status_set(state: str, message: str = "", extra: dict | None = None):
    payload = {"state": state, "message": message}
    if extra:
        payload.update(extra)
    try:
        rag_mod.redis_client.set(_PERSONA_STATUS_KEY, json.dumps(payload), ex=3600)
    except Exception:
        pass


def _run_persona_build():
    """Background worker: extract → verify embeddings → flush answer cache."""
    try:
        _persona_status_set("running", "Ekstrakcija principa u tijeku…")
        from .persona_extract import build_persona
        result = build_persona()
        # Verify embeddings landed (right dimension, no NULLs).
        with get_db_cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n, count(*) FILTER (WHERE embedding IS NULL) AS nulls "
                "FROM korado_principles"
            )
            row = cur.fetchone()
        # Flush cached answers so the new persona takes effect immediately
        # (persona feeds every system prompt; the answer cache wouldn't otherwise
        # reflect it until the per-key TTL expired).
        flushed = 0
        try:
            client = rag_mod.redis_client
            keys = list(client.scan_iter("qa:v*"))
            if keys:
                flushed = len(keys)
                client.delete(*keys)
        except Exception:
            pass
        _persona_status_set("done", "Gotovo.", {
            "result": result,
            "principles": int(row["n"]),
            "null_embeddings": int(row["nulls"]),
            "cache_flushed": flushed,
        })
    except Exception as e:
        _persona_status_set("error", str(e))
    finally:
        try:
            rag_mod.redis_client.delete(_PERSONA_LOCK_KEY)
        except Exception:
            pass


@app.post("/admin/persona/build")
def admin_persona_build(_=Depends(require_admin)):
    """Start a safe persona re-extraction in the background.

    Single-flight via a Redis lock so two clicks can't load the embedding model
    twice and OOM the host. Returns immediately; poll /admin/persona/build/status.
    """
    client = getattr(rag_mod, "redis_client", None)
    if client is not None:
        got = client.set(_PERSONA_LOCK_KEY, "1", nx=True, ex=1200)
        if not got:
            raise HTTPException(status_code=409, detail="Re-extract je već u tijeku.")
    _persona_status_set("running", "Pokrećem…")
    _threading.Thread(target=_run_persona_build, daemon=True).start()
    return {"status": "started"}


@app.get("/admin/persona/build/status")
def admin_persona_build_status(_=Depends(require_admin)):
    try:
        raw = rag_mod.redis_client.get(_PERSONA_STATUS_KEY)
        return json.loads(raw) if raw else {"state": "idle"}
    except Exception:
        return {"state": "idle"}


@app.patch("/admin/persona/{pid}")
def admin_persona_update(
    pid: int,
    payload: dict,
    _=Depends(require_admin),
):
    """Edit a principle (category/title/statement/weight)."""
    try:
        from .persona_extract import update_principle
        ok = update_principle(pid, payload or {})
        if not ok:
            raise HTTPException(status_code=404, detail="Not found or no valid fields")
        return {"id": pid, "updated": True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/admin/persona/{pid}")
def admin_persona_delete(pid: int, _=Depends(require_admin)):
    try:
        from .persona_extract import delete_principle
        ok = delete_principle(pid)
        if not ok:
            raise HTTPException(status_code=404, detail="Not found")
        return {"id": pid, "deleted": True}
    except HTTPException:
        raise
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
