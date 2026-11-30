"""DebugAgent — diagnoses live system issues by reading logs, DB state, and queue status."""
import os
from .base import BaseAgent
from . import tools

SYSTEM_PROMPT = """You are a systems debugger for the Korado AI podcast platform.
Stack: FastAPI, PostgreSQL + pgvector, Redis, RQ background workers.

When given an issue description:
1. Read app logs first — look for tracebacks, ERROR lines, or timeout messages.
2. Check Redis health and RQ queue status — are workers processing or stuck?
3. Check ingestion pipeline status — what phase is active, any errors?
4. Query the database to verify data integrity (episode counts, QA pair counts, stuck records).
5. Correlate findings and identify the root cause.

IMPORTANT: Only use SELECT queries. Never suggest mutations — only diagnostic reads.

Structure your final answer as:

## SYMPTOMS
What you observed in the logs and system state.

## ROOT CAUSE
The most likely explanation. Be specific — cite the exact error message, table counts, or queue state that points here.

## EVIDENCE
Bullet list of specific data points: log lines, DB counts, queue depths that support the root cause.

## FIX STEPS
Ordered, actionable remediation steps for a developer.
If you cannot determine the cause, say so and list what additional information would be needed.
"""

TOOL_DEFINITIONS = [
    {
        "name": "read_app_logs",
        "description": "Read the last N lines from the application log ring buffer in Redis.",
        "input_schema": {
            "type": "object",
            "properties": {
                "n_lines": {
                    "type": "integer",
                    "description": "Number of recent log lines to return. Max 500. Default 100.",
                    "default": 100,
                }
            },
            "required": [],
        },
    },
    {
        "name": "query_database",
        "description": (
            "Run a read-only SELECT query against PostgreSQL. "
            "Only SELECT statements are allowed. Results capped at 100 rows."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "A SELECT SQL statement. Must start with SELECT.",
                }
            },
            "required": ["sql"],
        },
    },
    {
        "name": "get_rq_status",
        "description": "Get detailed RQ queue status: queue counts and the last 10 failed job details with exception info.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_ingestion_status",
        "description": "Get the current ingestion pipeline status: phase, progress, last error message.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "check_redis_health",
        "description": "Check Redis connectivity, memory usage, uptime, and client count.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
]


class DebugAgent(BaseAgent):
    def __init__(self):
        super().__init__(
            model=os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5"),
            system_prompt=SYSTEM_PROMPT,
            tool_definitions=TOOL_DEFINITIONS,
        )
        self.register_tool("read_app_logs", tools.read_app_logs)
        self.register_tool("query_database", tools.query_database)
        self.register_tool("get_rq_status", tools.get_rq_status)
        self.register_tool("get_ingestion_status", tools.get_ingestion_status)
        self.register_tool("check_redis_health", tools.check_redis_health)
