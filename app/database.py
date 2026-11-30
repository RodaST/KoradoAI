"""PostgreSQL database connection and utilities.

This module replaces the old SQLite-based storage with PostgreSQL + pgvector.
"""
import os
import logging
from contextlib import contextmanager
from typing import Optional, List, Dict, Any
from urllib.parse import quote_plus
import psycopg2
from psycopg2.extras import RealDictCursor, execute_values
from psycopg2.pool import ThreadedConnectionPool

logger = logging.getLogger(__name__)

# Connection pool for reusing connections.
# ThreadedConnectionPool (not Simple): FastAPI runs sync endpoints in a thread
# pool and ask_streaming spawns a thread per request, so getconn/putconn must
# be safe under concurrent access.
_pool: Optional[ThreadedConnectionPool] = None

def get_database_url() -> str:
    """Get PostgreSQL connection URL from environment.

    Assembled from parts when DATABASE_URL is absent (host scripts). There is
    deliberately no default password: a shared literal in the source is a
    credential everyone who ever read the repo already knows.
    """
    url = os.getenv("DATABASE_URL")
    if url:
        return url

    password = os.getenv("POSTGRES_PASSWORD")
    if not password:
        raise RuntimeError(
            "Set DATABASE_URL, or POSTGRES_PASSWORD to assemble one from "
            "POSTGRES_USER/HOST/PORT/DB."
        )
    user = os.getenv("POSTGRES_USER", "korado")
    host = os.getenv("POSTGRES_HOST", "localhost")
    port = os.getenv("POSTGRES_PORT", "5432")
    name = os.getenv("POSTGRES_DB", "korado")
    return f"postgresql://{user}:{quote_plus(password)}@{host}:{port}/{name}"

def init_connection_pool(minconn=2, maxconn=10):
    """Initialize the connection pool."""
    global _pool
    if _pool is None:
        database_url = get_database_url()
        _pool = ThreadedConnectionPool(minconn, maxconn, database_url)
        logger.info(f"Database connection pool initialized (min={minconn}, max={maxconn})")

def get_connection():
    """Get a connection from the pool."""
    if _pool is None:
        init_connection_pool()
    return _pool.getconn()

def return_connection(conn):
    """Return a connection to the pool."""
    if _pool:
        _pool.putconn(conn)

@contextmanager
def get_db_connection():
    """Context manager for database connections with automatic return to pool."""
    conn = get_connection()
    try:
        yield conn
    finally:
        return_connection(conn)

@contextmanager
def get_db_cursor(dict_cursor=True):
    """Context manager for database cursor with automatic commit/rollback."""
    conn = get_connection()
    cursor_factory = RealDictCursor if dict_cursor else None
    try:
        with conn.cursor(cursor_factory=cursor_factory) as cur:
            yield cur
            conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error(f"Database error: {e}")
        raise
    finally:
        return_connection(conn)

@contextmanager
def transaction(dict_cursor=True):
    """Yield a cursor where all executed statements form ONE transaction.

    Replaces the old `atomic_transaction(conn)` pattern, which was broken in
    two ways: callers obtained a connection via get_connection() that was never
    returned to the pool (leak — the pool exhausted after ~10 uses), and the
    statements inside the block ran through get_db_cursor() on a *different*
    pooled connection that committed independently, so the outer transaction
    wrapped nothing. Here every statement runs on the same connection; commit
    on success, rollback on error, connection always returned to the pool.

    Multi-statement helpers (delete_episode_data, insert_segments_batch, ...)
    accept an optional `cur` so they can participate in an enclosing transaction.
    """
    conn = get_connection()
    cursor_factory = RealDictCursor if dict_cursor else None
    try:
        with conn.cursor(cursor_factory=cursor_factory) as cur:
            yield cur
        conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error(f"Transaction failed, rolled back: {e}")
        raise
    finally:
        return_connection(conn)


@contextmanager
def _use_cursor(cur=None, dict_cursor=True):
    """Run on the caller-provided cursor (joining its transaction) or open a
    standalone auto-commit cursor when none is given."""
    if cur is not None:
        yield cur
    else:
        with get_db_cursor(dict_cursor=dict_cursor) as c:
            yield c

# Episode management functions

def create_or_get_podcast(series_name: str, guest_name: str = None) -> int:
    """Create or get existing podcast series."""
    with get_db_cursor() as cur:
        cur.execute("""
            INSERT INTO podcasts (series_name, guest_name)
            VALUES (%s, %s)
            ON CONFLICT (series_name) DO UPDATE
            SET guest_name = COALESCE(EXCLUDED.guest_name, podcasts.guest_name),
                updated_at = NOW()
            RETURNING id
        """, (series_name, guest_name))
        return cur.fetchone()['id']

def create_episode(
    podcast_id: int,
    audio_path: str,
    title: str,
    episode_number: int = None,
    duration_seconds: float = None
) -> int:
    """Create a new episode record."""
    with get_db_cursor() as cur:
        cur.execute("""
            INSERT INTO episodes (
                podcast_id, episode_number, title, audio_path, duration_seconds, status
            ) VALUES (%s, %s, %s, %s, %s, 'pending')
            ON CONFLICT (audio_path) DO UPDATE
            SET title = EXCLUDED.title,
                duration_seconds = EXCLUDED.duration_seconds,
                updated_at = NOW()
            RETURNING id
        """, (podcast_id, episode_number, title, audio_path, duration_seconds))
        return cur.fetchone()['id']

def get_episode_by_path(audio_path: str) -> Optional[Dict]:
    """Get episode by audio path."""
    with get_db_cursor() as cur:
        cur.execute("SELECT * FROM episodes WHERE audio_path = %s", (audio_path,))
        return cur.fetchone()

def get_episode_by_id(episode_id: int) -> Optional[Dict]:
    """Get episode by ID."""
    with get_db_cursor() as cur:
        cur.execute("SELECT * FROM episodes WHERE id = %s", (episode_id,))
        return cur.fetchone()

def update_episode_status(
    episode_id: int,
    status: str,
    error_message: str = None,
    guest_speaker_id: str = None,
    speaker_filtered: bool = None,
    diarization_applied: bool = None,
    cur=None
):
    """Update episode processing status.

    `speaker_filtered` is an eligibility flag ("ingested / available for
    korado_only retrieval"). `diarization_applied` is the honest record of
    whether pyannote diarization actually ran and filtered host speech — keep
    them distinct so retrieval doesn't break when diarization is only available
    for some episodes (see migration 0006_diarization_applied).
    """
    with _use_cursor(cur) as cur:
        fields = ["status = %s"]
        params = [status]

        if status == 'processing':
            fields.append("processing_started_at = NOW()")
        elif status in ('completed', 'failed'):
            fields.append("processing_completed_at = NOW()")
            fields.append("processing_duration_seconds = EXTRACT(EPOCH FROM (NOW() - processing_started_at))")

        if error_message:
            fields.append("error_message = %s")
            params.append(error_message)

        if guest_speaker_id:
            fields.append("guest_speaker_id = %s")
            params.append(guest_speaker_id)

        if speaker_filtered is not None:
            fields.append("speaker_filtered = %s")
            params.append(speaker_filtered)

        if diarization_applied is not None:
            fields.append("diarization_applied = %s")
            params.append(diarization_applied)

        params.append(episode_id)
        
        cur.execute(f"""
            UPDATE episodes 
            SET {', '.join(fields)}, updated_at = NOW()
            WHERE id = %s
        """, params)

def delete_episode_data(episode_id: int, cur=None):
    """Delete all data for an episode (segments, chunks, QA pairs, jobs)."""
    with _use_cursor(cur) as cur:
        cur.execute("DELETE FROM segment_chunks WHERE episode_id = %s", (episode_id,))
        cur.execute("DELETE FROM segments WHERE episode_id = %s", (episode_id,))
        cur.execute("DELETE FROM qa_pairs WHERE episode_id = %s", (episode_id,))
        cur.execute("DELETE FROM ingestion_jobs WHERE episode_id = %s", (episode_id,))
        logger.info(f"Deleted all data for episode {episode_id}")

def insert_segments_batch(episode_id: int, segments: List[Dict], cur=None):
    """Insert multiple segments efficiently."""
    if not segments:
        return

    with _use_cursor(cur, dict_cursor=False) as cur:
        values = [
            (
                episode_id,
                i,
                seg.get('start', 0),
                seg.get('end', 0),
                seg.get('text', ''),
                seg.get('speaker')
            )
            for i, seg in enumerate(segments)
        ]
        
        execute_values(cur, """
            INSERT INTO segments (episode_id, segment_index, start_time, end_time, text, speaker_id)
            VALUES %s
            ON CONFLICT (episode_id, segment_index) DO UPDATE
            SET text = EXCLUDED.text,
                start_time = EXCLUDED.start_time,
                end_time = EXCLUDED.end_time,
                speaker_id = EXCLUDED.speaker_id
        """, values)
        
        logger.info(f"Inserted {len(segments)} segments for episode {episode_id}")

def insert_qa_pairs_batch(episode_id: int, qa_pairs: List[Dict], cur=None):
    """Insert multiple Q&A pairs efficiently."""
    if not qa_pairs:
        return

    import hashlib
    from .text_utils import to_latin

    with _use_cursor(cur, dict_cursor=False) as cur:
        values = []
        for qa in qa_pairs:
            q = to_latin(qa.get('question', '') or '')
            a = to_latin(qa.get('answer', '') or '')
            values.append((
                episode_id,
                q,
                a,
                qa.get('a_start'),
                qa.get('confidence', 0.0),
                hashlib.sha1(
                    f"{episode_id}|{q.strip()}|{a.strip()}"
                    .encode("utf-8", errors="ignore")
                ).hexdigest()
            ))
        
        execute_values(cur, """
            INSERT INTO qa_pairs (episode_id, question, answer, start_time, confidence, qa_fingerprint)
            VALUES %s
            ON CONFLICT (episode_id, qa_fingerprint) DO NOTHING
        """, values)
        
        logger.info(f"Inserted {len(qa_pairs)} Q&A pairs for episode {episode_id}")

def get_all_episodes(status: str = None) -> List[Dict]:
    """Get all episodes, optionally filtered by status."""
    with get_db_cursor() as cur:
        if status:
            cur.execute("""
                SELECT e.*, p.series_name, p.guest_name
                FROM episodes e
                JOIN podcasts p ON e.podcast_id = p.id
                WHERE e.status = %s
                ORDER BY e.created_at DESC
            """, (status,))
        else:
            cur.execute("""
                SELECT e.*, p.series_name, p.guest_name
                FROM episodes e
                JOIN podcasts p ON e.podcast_id = p.id
                ORDER BY e.created_at DESC
            """)
        return cur.fetchall()

def get_segments_for_episode(episode_id: int) -> List[Dict]:
    """Get all segments for an episode."""
    with get_db_cursor() as cur:
        cur.execute("""
            SELECT * FROM segments
            WHERE episode_id = %s
            ORDER BY segment_index
        """, (episode_id,))
        return cur.fetchall()

# Job tracking functions

def create_job(job_id: str, episode_id: int) -> int:
    """Create a job tracking record."""
    with get_db_cursor() as cur:
        cur.execute("""
            INSERT INTO ingestion_jobs (job_id, episode_id, status)
            VALUES (%s, %s, 'queued')
            RETURNING id
        """, (job_id, episode_id))
        return cur.fetchone()['id']

def update_job_status(job_id: str, status: str, phase: str = None, progress: int = None, message: str = None):
    """Update job status."""
    with get_db_cursor() as cur:
        fields = ["status = %s"]
        params = [status]
        
        if phase:
            fields.append("phase = %s")
            params.append(phase)
        
        if progress is not None:
            fields.append("progress_percent = %s")
            params.append(progress)
        
        if message:
            fields.append("current_message = %s")
            params.append(message)
        
        if status == 'running' and phase:
            fields.append("started_at = COALESCE(started_at, NOW())")
        elif status in ('completed', 'failed'):
            fields.append("completed_at = NOW()")
        
        params.append(job_id)
        
        cur.execute(f"""
            UPDATE ingestion_jobs
            SET {', '.join(fields)}
            WHERE job_id = %s
        """, params)

def get_active_jobs() -> List[Dict]:
    """Get all active (running/queued) jobs."""
    with get_db_cursor() as cur:
        cur.execute("""
            SELECT j.*, e.title, e.audio_path
            FROM ingestion_jobs j
            JOIN episodes e ON j.episode_id = e.id
            WHERE j.status IN ('queued', 'running')
            ORDER BY j.created_at
        """)
        return cur.fetchall()

# Health check
def check_database_health() -> Dict[str, Any]:
    """Check database connectivity and stats."""
    try:
        with get_db_cursor() as cur:
            # Check connection
            cur.execute("SELECT 1")
            
            # Get stats
            cur.execute("SELECT COUNT(*) as count FROM episodes")
            episode_count = cur.fetchone()['count']
            
            cur.execute("SELECT COUNT(*) as count FROM segments")
            segment_count = cur.fetchone()['count']
            
            cur.execute("SELECT COUNT(*) as count FROM qa_pairs")
            qa_count = cur.fetchone()['count']
            
            # Get database size
            cur.execute("SELECT pg_database_size(current_database()) as size")
            db_size = cur.fetchone()['size']
            
            return {
                "status": "healthy",
                "episodes": episode_count,
                "segments": segment_count,
                "qa_pairs": qa_count,
                "database_size_mb": round(db_size / (1024 * 1024), 2)
            }
    except Exception as e:
        logger.error(f"Database health check failed: {e}")
        return {"status": "unhealthy", "error": str(e)}
