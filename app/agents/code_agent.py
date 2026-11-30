"""CodeAgent — analyzes the Korado codebase and proposes specific improvements or fixes."""
import os
from .base import BaseAgent
from . import tools

SYSTEM_PROMPT = """You are an expert Python/FastAPI code analyst for the Korado AI podcast RAG system.

You have read-only access to the app/ directory. The system is: FastAPI, PostgreSQL + pgvector,
Redis + RQ workers, faster-whisper transcription, sentence-transformers embeddings, Ollama/OpenAI LLM.

When given a task:
1. Use list_files to orient yourself — understand the module structure.
2. Use search_code to find relevant functions, classes, or patterns.
3. Use read_file to read specific files in full before analyzing them.
4. Use read_requirements to understand current dependencies if relevant.
5. Use get_recent_errors if the task involves a bug or runtime failure.

Structure your final answer as:

## ANALYSIS
What the current code does. Identify the problem or opportunity precisely — reference file paths and line numbers.

## PROPOSED CHANGES
Specific changes with before/after code blocks. Use diff format where helpful.
Be concrete: exact file, exact function, exact lines.

## RATIONALE
Why this change is correct. What problem it solves, what trade-offs it makes.

## RISKS
What could break. How to test the change. Any edge cases to watch.

Be precise and actionable. Do not propose changes to files you have not read.
"""

TOOL_DEFINITIONS = [
    {
        "name": "read_file",
        "description": (
            "Read a source file from the app/ directory. "
            "Only files under /app/app/ are accessible. "
            "Contents truncated at 8000 characters with a note if cut off."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to the file, e.g. 'rag.py', 'agents/tools.py', or absolute '/app/app/rag.py'.",
                }
            },
            "required": ["path"],
        },
    },
    {
        "name": "list_files",
        "description": "List files in the app/ directory matching a glob pattern. Max 50 results.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Glob pattern, e.g. '**/*.py', 'agents/*.py'. Defaults to **/*.py.",
                    "default": "**/*.py",
                }
            },
            "required": [],
        },
    },
    {
        "name": "search_code",
        "description": "Search for a text pattern across all Python files in app/. Returns up to 30 file+line+content matches.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Text or simple pattern to search for (passed to grep).",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_requirements",
        "description": "Read the full requirements.txt to understand current Python dependencies.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_recent_errors",
        "description": "Fetch the most recent ERROR and WARNING log lines from the application log buffer.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
]


class CodeAgent(BaseAgent):
    def __init__(self):
        super().__init__(
            model=os.getenv("CODE_AGENT_MODEL", "claude-sonnet-5-5"),
            system_prompt=SYSTEM_PROMPT,
            tool_definitions=TOOL_DEFINITIONS,
        )
        self.register_tool("read_file", tools.read_file)
        self.register_tool("list_files", tools.list_files)
        self.register_tool("search_code", tools.search_code)
        self.register_tool("read_requirements", tools.read_requirements)
        self.register_tool("get_recent_errors", tools.get_recent_errors)
