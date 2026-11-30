"""Agent tool implementations.

All functions are pure module-level callables — no classes, no shared state.
Each agent imports this module and registers only the subset it needs.

Security invariants enforced here:
- read_file: only reads under APP_ROOT (/app/app/)
- query_database: only SELECT, 5s timeout, 100-row cap
- search_code: always searches /app/app/, never user-supplied root
- get_prometheus_metrics: hardcoded localhost:8000, 5s timeout
"""
import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger("korado.agents.tools")

APP_ROOT = Path("/app/app").resolve()
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
LOG_KEY = "korado:app_logs"


# ---------------------------------------------------------------------------
# Shared tools (used by DebugAgent + MonitorAgent)
# ---------------------------------------------------------------------------

def get_ingestion_status() -> dict:
    """Return the current ingestion pipeline status from the status JSON file."""
    try:
        from app.status import IngestStatus
        return IngestStatus().read()
    except Exception as exc:
        return {"error": str(exc)}


def check_redis_health() -> dict:
    """Return Redis connectivity, memory usage, and uptime."""
    try:
        import redis as redis_lib
        r = redis_lib.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True
        )
        r.ping()
        info = r.info()
        return {
            "connected": True,
            "used_memory_mb": round(info.get("used_memory", 0) / 1024 / 1024, 2),
            "uptime_seconds": info.get("uptime_in_seconds"),
            "connected_clients": info.get("connected_clients"),
            "redis_version": info.get("redis_version"),
        }
    except Exception as exc:
        return {"connected": False, "error": str(exc)}


def get_rq_queue_stats() -> dict:
    """Return RQ queue counts: queued, started, deferred, failed."""
    try:
        import redis as redis_lib
        from rq import Queue
        from rq.job import FailedJobRegistry, StartedJobRegistry, DeferredJobRegistry

        r = redis_lib.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=False
        )
        q = Queue("korado", connection=r)
        failed_registry = FailedJobRegistry(queue=q)
        started_registry = StartedJobRegistry(queue=q)
        deferred_registry = DeferredJobRegistry(queue=q)
        return {
            "queued": len(q),
            "started": len(started_registry),
            "deferred": len(deferred_registry),
            "failed": len(failed_registry),
        }
    except Exception as exc:
        return {"error": str(exc)}


# ---------------------------------------------------------------------------
# DebugAgent-only tools
# ---------------------------------------------------------------------------

def read_app_logs(n_lines: int = 100) -> dict:
    """Read the last N application log lines from the Redis ring buffer."""
    n_lines = min(int(n_lines), 500)
    try:
        import redis as redis_lib
        r = redis_lib.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True
        )
        lines = r.lrange(LOG_KEY, 0, n_lines - 1)
        if not lines:
            return {
                "lines": [],
                "note": "No logs in Redis buffer yet. The Redis log handler may not be installed.",
            }
        return {"lines": lines, "count": len(lines)}
    except Exception as exc:
        return {"error": str(exc)}


def _strip_sql_comments(sql: str) -> str:
    """Remove -- line and /* block */ comments so they can't hide a statement."""
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    sql = re.sub(r"--[^\n]*", " ", sql)
    return sql.strip()


def query_database(sql: str) -> dict:
    """Run a read-only SELECT query against PostgreSQL. Only SELECT is allowed."""
    normalized = _strip_sql_comments(sql)

    # Checking only the first token was not enough: psycopg2 executes every
    # statement in one execute(), so "SELECT 1; DELETE FROM feedback" passed the
    # guard and ran the DELETE. Reject anything that isn't a single statement.
    body = normalized.rstrip(";").strip()
    if ";" in body:
        return {"error": "Only a single SELECT statement is permitted."}

    first_token = body.upper().split()[0] if body.split() else ""
    if first_token != "SELECT":
        return {"error": "Only SELECT queries are permitted. Received: " + first_token}

    normalized = body
    # Inject LIMIT if not present to cap result size
    if "LIMIT" not in normalized.upper():
        normalized = normalized + " LIMIT 100"

    try:
        from app.database import get_db_cursor
        with get_db_cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '5000'")
            cur.execute(normalized)
            rows = cur.fetchall()
            # Convert RealDictRow to plain dict
            return {"rows": [dict(r) for r in rows], "count": len(rows)}
    except Exception as exc:
        return {"error": str(exc)}


def get_rq_status() -> dict:
    """Detailed RQ status: queue counts plus the last 10 failed job details."""
    try:
        import redis as redis_lib
        from rq import Queue
        from rq.job import FailedJobRegistry

        r = redis_lib.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=False
        )
        q = Queue("korado", connection=r)
        failed_registry = FailedJobRegistry(queue=q)

        base = get_rq_queue_stats()

        failed_details = []
        for job_id in failed_registry.get_job_ids()[-10:]:
            try:
                job = q.fetch_job(job_id)
                if job:
                    failed_details.append(
                        {
                            "job_id": job_id,
                            "ended_at": job.ended_at.isoformat() if job.ended_at else None,
                            "exc_info": (job.exc_info or "")[:500],
                        }
                    )
            except Exception:
                failed_details.append({"job_id": job_id, "error": "could not fetch"})

        base["recent_failures"] = failed_details
        return base
    except Exception as exc:
        return {"error": str(exc)}


# ---------------------------------------------------------------------------
# MonitorAgent-only tools
# ---------------------------------------------------------------------------

def get_rag_quality_stats() -> dict:
    """Query the database for RAG quality metrics and episode status counts."""
    try:
        from app.database import get_db_cursor
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT
                    COUNT(*) AS total_qa_pairs,
                    AVG(confidence) AS avg_confidence,
                    MIN(confidence) AS min_confidence,
                    MAX(confidence) AS max_confidence,
                    PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY confidence) AS median_confidence
                FROM qa_pairs
                WHERE confidence IS NOT NULL
            """)
            qa_row = dict(cur.fetchone() or {})

            cur.execute("""
                SELECT status, COUNT(*) AS count
                FROM episodes
                GROUP BY status
                ORDER BY status
            """)
            episode_rows = [dict(r) for r in cur.fetchall()]

            cur.execute("SELECT COUNT(*) AS total FROM qa_pairs")
            total_qa = (cur.fetchone() or {}).get("total", 0)

        # Round floats for readability
        for k in ("avg_confidence", "min_confidence", "max_confidence", "median_confidence"):
            if qa_row.get(k) is not None:
                qa_row[k] = round(float(qa_row[k]), 4)

        return {
            "qa_pairs": qa_row,
            "total_qa_pairs": total_qa,
            "episodes_by_status": episode_rows,
        }
    except Exception as exc:
        return {"error": str(exc)}


def get_disk_usage() -> dict:
    """Return disk usage for the DATA_DIR."""
    try:
        usage = shutil.disk_usage(str(DATA_DIR))
        gb = 1024 ** 3
        return {
            "path": str(DATA_DIR),
            "total_gb": round(usage.total / gb, 2),
            "used_gb": round(usage.used / gb, 2),
            "free_gb": round(usage.free / gb, 2),
            "percent_used": round(usage.used / usage.total * 100, 1),
        }
    except Exception as exc:
        return {"error": str(exc)}


def get_prometheus_metrics() -> dict:
    """Fetch and parse key Prometheus metrics from the local /metrics endpoint."""
    try:
        import httpx

        resp = httpx.get("http://localhost:8000/metrics", timeout=5.0)
        resp.raise_for_status()
        raw = resp.text

        parsed: dict[str, Any] = {}

        # Total request count per endpoint (sum all statuses)
        req_counts: dict[str, int] = {}
        for m in re.finditer(
            r'http_requests_total\{[^}]*endpoint="([^"]+)"[^}]*\}\s+([\d.e+]+)', raw
        ):
            endpoint, val = m.group(1), float(m.group(2))
            req_counts[endpoint] = req_counts.get(endpoint, 0) + int(val)
        parsed["request_counts_by_endpoint"] = req_counts

        # p99 latency per endpoint
        latency_p99: dict[str, float] = {}
        for m in re.finditer(
            r'http_request_latency_seconds\{[^}]*endpoint="([^"]+)"[^}]*quantile="0\.99"[^}]*\}\s+([\d.e+]+)',
            raw,
        ):
            latency_p99[m.group(1)] = round(float(m.group(2)), 3)
        parsed["latency_p99_seconds"] = latency_p99

        return parsed
    except Exception as exc:
        return {"error": str(exc)}


# ---------------------------------------------------------------------------
# CodeAgent-only tools
# ---------------------------------------------------------------------------

def read_file(path: str) -> dict:
    """Read a source file. Only files under /app/app/ are accessible."""
    try:
        # Resolve relative paths against APP_ROOT
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = APP_ROOT / path
        resolved = candidate.resolve()

        if not str(resolved).startswith(str(APP_ROOT)):
            return {"error": f"Access denied: '{path}' is outside the app directory"}

        if not resolved.exists():
            return {"error": f"File not found: {path}"}

        content = resolved.read_text(encoding="utf-8", errors="replace")
        truncated = len(content) > 8000
        return {
            "path": str(resolved.relative_to(APP_ROOT.parent)),
            "content": content[:8000],
            "truncated": truncated,
            "total_chars": len(content),
        }
    except Exception as exc:
        return {"error": str(exc)}


def list_files(pattern: str = "**/*.py") -> dict:
    """List files in the app directory matching a glob pattern. Max 50 results."""
    try:
        files = [
            str(p.relative_to(APP_ROOT.parent))
            for p in sorted(APP_ROOT.glob(pattern))
            if p.is_file()
        ][:50]
        return {"files": files, "count": len(files)}
    except Exception as exc:
        return {"error": str(exc)}


def search_code(query: str) -> dict:
    """Search for a pattern across all Python files in app/. Returns up to 30 matches."""
    try:
        result = subprocess.run(
            ["grep", "-rn", "--include=*.py", query, str(APP_ROOT)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        matches = []
        for line in result.stdout.splitlines()[:30]:
            parts = line.split(":", 2)
            if len(parts) >= 3:
                file_rel = str(Path(parts[0]).relative_to(APP_ROOT.parent))
                matches.append(
                    {"file": file_rel, "line_number": parts[1], "content": parts[2].strip()}
                )
        return {
            "matches": matches,
            "count": len(matches),
            "truncated": len(result.stdout.splitlines()) > 30,
        }
    except Exception as exc:
        return {"error": str(exc)}


def read_requirements() -> dict:
    """Read the requirements.txt file."""
    try:
        req_path = Path("/app/requirements.txt")
        if not req_path.exists():
            req_path = Path("/app/app/../requirements.txt")
        return {"content": req_path.read_text(encoding="utf-8")}
    except Exception as exc:
        return {"error": str(exc)}


def get_recent_errors() -> dict:
    """Return the last 20 ERROR/WARNING log lines from the Redis ring buffer."""
    try:
        import redis as redis_lib
        r = redis_lib.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True
        )
        all_lines = r.lrange(LOG_KEY, 0, 499)
        errors = [
            line
            for line in all_lines
            if " ERROR " in line or " WARNING " in line
        ][:20]
        return {"error_lines": errors, "count": len(errors)}
    except Exception as exc:
        return {"error": str(exc)}
