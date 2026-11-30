"""RQ worker wrappers for background jobs.

This module provides thin wrappers that call into the existing ingest and rag modules
so that RQ workers can import and execute them. Keep the wrappers simple: they
should accept only serializable arguments (strings, numbers, booleans).

Run the worker with:
  rq worker korado --url redis://redis:6379/0

Or using the provided docker-compose which sets REDIS_URL.
"""
from redis import Redis
from rq import Queue
import os
import logging
from .status import IngestStatus
from . import ingest as ingest_mod
from . import rag as rag_mod
from prometheus_client import Counter, Histogram

logger = logging.getLogger("korado.worker")

def _flush_answer_cache():
    """Delete all cached RAG answers so fresh queries use the updated index.

    Matches every answer-cache version namespace (qa:v2:, qa:v3:, ...). The cache
    key version in rag._build_cache_key is bumped whenever answer semantics change;
    a fixed pattern here silently went stale (v2 vs v3) and left reindexed answers
    served from an outdated cache. The `qa:v*` glob keeps this self-healing.
    """
    try:
        redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        r = Redis.from_url(redis_url)
        keys = r.keys("qa:v*")
        if keys:
            r.delete(*keys)
            logger.info("Flushed %d cached answers after ingestion", len(keys))
    except Exception as e:
        logger.warning("Cache flush failed (non-fatal): %s", e)

status = IngestStatus()

# Prometheus metrics for worker jobs
WORKER_JOB_STARTED = Counter('worker_job_started_total', 'Total number of worker jobs started', ['job'])
WORKER_JOB_SUCCEEDED = Counter('worker_job_succeeded_total', 'Total number of worker jobs succeeded', ['job'])
WORKER_JOB_FAILED = Counter('worker_job_failed_total', 'Total number of worker jobs failed', ['job'])
WORKER_JOB_DURATION = Histogram('worker_job_duration_seconds', 'Worker job duration in seconds', ['job'])

# Helper functions that RQ will call. Keep names stable so enqueue can reference them.

def enqueue_ingest_all_mp3s_and_index():
    """Ingest all mp3 files and build index."""
    job_label = 'ingest_all_mp3s_and_index'
    WORKER_JOB_STARTED.labels(job=job_label).inc()
    import time
    start = time.time()
    try:
        status.set_phase("starting", percent=1)
        ingest_mod.ingest_all_mp3s()
        status.set_phase("indexing", percent=90)
        rag_mod.build_index()
        status.set_phase("segment_indexing", percent=95)
        rag_mod.build_segment_index()
        _flush_answer_cache()
        status.done(ok=True, message="mp3 ingest+index complete")
        WORKER_JOB_SUCCEEDED.labels(job=job_label).inc()
    except Exception as e:
        WORKER_JOB_FAILED.labels(job=job_label).inc()
        status.done(ok=False, message=str(e))
        raise
    finally:
        WORKER_JOB_DURATION.labels(job=job_label).observe(time.time() - start)

def enqueue_ingest_single_mp3_and_index(mp3_path: str):
    """Ingest a single mp3 file and build index."""
    from pathlib import Path
    job_label = 'ingest_single_mp3_and_index'
    WORKER_JOB_STARTED.labels(job=job_label).inc()
    import time
    start = time.time()
    try:
        status.set_phase("starting", percent=1)
        result = ingest_mod.ingest_single_mp3(
            Path(mp3_path),
            whisper_model=os.getenv("WHISPER_MODEL","large-v3"),
            device=os.getenv("WHISPER_DEVICE","auto"),
            compute_type=os.getenv("WHISPER_COMPUTE_TYPE","float16")
        )
        status.set_phase("indexing", percent=90)
        rag_mod.build_index()
        status.set_phase("segment_indexing", percent=95)
        rag_mod.build_segment_index(episode_id=result.get("episode_db_id"))
        _flush_answer_cache()
        status.done(ok=True, message="mp3 ingest+index complete")
        WORKER_JOB_SUCCEEDED.labels(job=job_label).inc()
    except Exception as e:
        WORKER_JOB_FAILED.labels(job=job_label).inc()
        status.done(ok=False, message=str(e))
        raise
    finally:
        WORKER_JOB_DURATION.labels(job=job_label).observe(time.time() - start)


## Removed: enqueue_ingest_single_and_index (YouTube logic)


def enqueue_reindex(korado_only: bool = True):
    job_label = 'reindex'
    WORKER_JOB_STARTED.labels(job=job_label).inc()
    import time
    start = time.time()
    try:
        status.set_phase('reindexing', percent=1)
        rag_mod.build_index(korado_only=korado_only)
        status.set_phase('reindex_done', percent=100)
        WORKER_JOB_SUCCEEDED.labels(job=job_label).inc()
    except Exception as e:
        WORKER_JOB_FAILED.labels(job=job_label).inc()
        status.done(ok=False, message=str(e))
        raise
    finally:
        WORKER_JOB_DURATION.labels(job=job_label).observe(time.time() - start)
