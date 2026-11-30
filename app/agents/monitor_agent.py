"""MonitorAgent — proactive health snapshot across all Korado subsystems."""
import os
from .base import BaseAgent
from . import tools

SYSTEM_PROMPT = """You are a proactive health monitor for the Korado AI podcast platform.
The system consists of: FastAPI web service, RQ background workers, PostgreSQL + pgvector, Redis, and a data disk.

Your job is to run ALL available monitoring tools and produce a clear health report.

For each subsystem assign one of: OK | DEGRADED | CRITICAL

Criteria:
- Ingestion pipeline: CRITICAL if active job is stuck (no update >5min), DEGRADED if phase is "error"
- RQ workers: CRITICAL if failed>5, DEGRADED if failed>0 or queued>10
- Redis: CRITICAL if not connected, DEGRADED if used_memory_mb > 500
- RAG quality: DEGRADED if avg_confidence < 0.3 or total_qa_pairs < 10
- Disk: CRITICAL if percent_used > 90, DEGRADED if percent_used > 75

Structure your final answer exactly as:

## OVERALL STATUS: <OK|DEGRADED|CRITICAL>

## SUBSYSTEM STATUSES
| Subsystem | Status | Key Metric | Notes |
|-----------|--------|------------|-------|
| ... | ... | ... | ... |

## ALERTS
- <list any DEGRADED or CRITICAL issues; "None" if everything is OK>

## RECOMMENDATIONS
- <optional suggestions if everything is OK, or remediation steps for alerts>
"""

TOOL_DEFINITIONS = [
    {
        "name": "get_ingestion_status",
        "description": "Get the current ingestion pipeline phase, progress percentage, and last error.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_rq_queue_stats",
        "description": "Get RQ queue counts: queued, started, deferred, and failed jobs.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_rag_quality_stats",
        "description": "Query the database for avg/min/max confidence scores, QA pair counts, and episode status breakdown.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_disk_usage",
        "description": "Check disk usage (total, used, free GB and percent used) for the data directory.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_prometheus_metrics",
        "description": "Fetch and parse key Prometheus metrics: request counts per endpoint and p99 latency.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "check_redis_health",
        "description": "Check Redis connectivity, memory usage, uptime, and connected client count.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
]


class MonitorAgent(BaseAgent):
    def __init__(self):
        super().__init__(
            model=os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5"),
            system_prompt=SYSTEM_PROMPT,
            tool_definitions=TOOL_DEFINITIONS,
        )
        self.register_tool("get_ingestion_status", tools.get_ingestion_status)
        self.register_tool("get_rq_queue_stats", tools.get_rq_queue_stats)
        self.register_tool("get_rag_quality_stats", tools.get_rag_quality_stats)
        self.register_tool("get_disk_usage", tools.get_disk_usage)
        self.register_tool("get_prometheus_metrics", tools.get_prometheus_metrics)
        self.register_tool("check_redis_health", tools.check_redis_health)
