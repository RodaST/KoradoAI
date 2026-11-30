"""Per-user conversations and durable chat history.

Before this module the only notion of a conversation was a UUID the browser
generated into localStorage and sent with each question. That made memory
client-controlled (anyone who guessed a UUID read that history) and transient
(Redis only, one hour TTL, nothing on reload).

Now the server owns it: a conversation is a row in `conversations` owned by a
user, Redis keeps the short-term working memory under `conv:{id}`, and the full
transcript is written to `messages` so it survives the TTL and container
restarts. Reopening a conversation whose Redis key has expired warms it back
from Postgres, so follow-up questions keep working days later.
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from .auth import require_approved_user
from .database import get_db_cursor, transaction

logger = logging.getLogger(__name__)

MEMORY_TURNS = 10  # matches ConversationMemory's ltrim window
TITLE_LENGTH = 60

router = APIRouter(prefix="/conversations", tags=["conversations"])


def memory_session_id(conversation_id: int) -> str:
    """Redis memory key suffix. Derived server-side from an owned row, so a
    client can no longer point itself at someone else's history."""
    return f"conv:{conversation_id}"


# --- Data access -------------------------------------------------------------


def _owned_conversation(conversation_id: int, user_id: int, cur) -> Optional[dict]:
    cur.execute(
        "SELECT id, title, created_at, updated_at FROM conversations WHERE id = %s AND user_id = %s",
        (conversation_id, user_id),
    )
    row = cur.fetchone()
    return dict(row) if row else None


def create_conversation(user_id: int, cur=None) -> int:
    sql = "INSERT INTO conversations (user_id, updated_at) VALUES (%s, NOW()) RETURNING id"
    if cur is not None:
        cur.execute(sql, (user_id,))
        return cur.fetchone()["id"]
    with get_db_cursor() as c:
        c.execute(sql, (user_id,))
        return c.fetchone()["id"]


def resolve_conversation(user_id: int, conversation_id: Optional[int]) -> int:
    """Return a conversation id the caller owns, creating one when none given.

    Raises 404 rather than 403 for someone else's id: confirming that an id
    exists but belongs to another account is itself a small leak.
    """
    if conversation_id is None:
        return create_conversation(user_id)

    with get_db_cursor() as cur:
        if not _owned_conversation(conversation_id, user_id, cur):
            raise HTTPException(404, "Razgovor ne postoji")
    return conversation_id


def load_messages(conversation_id: int, limit: int = 200) -> list[dict]:
    """The newest `limit` messages, oldest first. (ORDER BY id ASC LIMIT n took
    the OLDEST n, so a reopened long conversation warmed memory with its first
    turns and follow-ups resolved against them.)"""
    with get_db_cursor() as cur:
        cur.execute(
            """
            SELECT role, content, sources, mode, created_at FROM (
                SELECT id, role, content, sources, mode, created_at
                  FROM messages WHERE conversation_id = %s
                 ORDER BY id DESC LIMIT %s
            ) t ORDER BY id ASC
            """,
            (conversation_id, limit),
        )
        return [dict(r) for r in cur.fetchall()]


def save_turn(conversation_id: int, question: str, answer: str, sources: list | None,
              mode: Optional[str] = None) -> None:
    """Persist one question/answer pair. Never raises — a history write must not
    fail a request whose answer the user already received."""
    try:
        with transaction() as cur:
            cur.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (%s, 'user', %s)",
                (conversation_id, question),
            )
            cur.execute(
                "INSERT INTO messages (conversation_id, role, content, sources, mode) "
                "VALUES (%s, 'assistant', %s, %s, %s)",
                (conversation_id, answer, json.dumps(sources or []), mode),
            )
            # First question doubles as the conversation's name in the sidebar.
            cur.execute(
                """
                UPDATE conversations
                   SET updated_at = NOW(),
                       title = COALESCE(title, LEFT(%s, %s))
                 WHERE id = %s
                """,
                (question, TITLE_LENGTH, conversation_id),
            )
    except Exception as e:
        logger.error("Failed to persist conversation %s: %s", conversation_id, e)


def warm_memory(conversation_id: int) -> None:
    """Rebuild the Redis working memory from Postgres when the TTL has expired."""
    from .memory import memory as _memory

    session_id = memory_session_id(conversation_id)
    try:
        if _memory.get_history(session_id):
            return
    except Exception as e:
        logger.error("Memory read failed while warming %s: %s", session_id, e)
        return

    rows = load_messages(conversation_id, limit=MEMORY_TURNS * 2)
    pending_question = None
    for row in rows:
        if row["role"] == "user":
            pending_question = row["content"]
        elif row["role"] == "assistant" and pending_question is not None:
            try:
                _memory.save_turn(session_id, pending_question, row["content"], [], [])
            except Exception as e:
                logger.error("Memory warm-up write failed for %s: %s", session_id, e)
                return
            pending_question = None


# --- Endpoints ---------------------------------------------------------------


class ConversationCreate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)


@router.get("")
def list_conversations(user=Depends(require_approved_user), limit: int = Query(100, ge=1, le=200)):
    with get_db_cursor() as cur:
        cur.execute(
            """
            SELECT c.id, c.title, c.created_at, c.updated_at,
                   (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
              FROM conversations c
             WHERE c.user_id = %s
             ORDER BY c.updated_at DESC
             LIMIT %s
            """,
            (user["user_id"], limit),
        )
        return {"conversations": [dict(r) for r in cur.fetchall()]}


@router.post("")
def new_conversation(payload: ConversationCreate | None = None, user=Depends(require_approved_user)):
    with transaction() as cur:
        conversation_id = create_conversation(user["user_id"], cur)
        if payload and payload.title:
            cur.execute(
                "UPDATE conversations SET title = %s WHERE id = %s",
                (payload.title, conversation_id),
            )
    return {"id": conversation_id, "title": payload.title if payload else None}


@router.get("/{conversation_id}/messages")
def get_messages(conversation_id: int, user=Depends(require_approved_user)):
    with get_db_cursor() as cur:
        conversation = _owned_conversation(conversation_id, user["user_id"], cur)
    if not conversation:
        raise HTTPException(404, "Razgovor ne postoji")
    return {"conversation": conversation, "messages": load_messages(conversation_id)}


@router.delete("/{conversation_id}")
def delete_conversation(conversation_id: int, user=Depends(require_approved_user)):
    from .memory import memory as _memory

    with transaction() as cur:
        if not _owned_conversation(conversation_id, user["user_id"], cur):
            raise HTTPException(404, "Razgovor ne postoji")
        cur.execute("DELETE FROM conversations WHERE id = %s", (conversation_id,))  # messages CASCADE

    try:
        _memory.redis.delete(f"session:{memory_session_id(conversation_id)}")
    except Exception as e:
        logger.error("Failed to clear memory for conversation %s: %s", conversation_id, e)

    return {"deleted": True}
