from pydantic import BaseModel, Field
from typing import Literal

# Length caps exist because every one of these fields reaches a paid API or the
# database unbounded otherwise — a single request could bill an arbitrary amount.
MAX_QUESTION_CHARS = 2000
MAX_TEXT_CHARS = 2000
MAX_TTS_CHARS = 1000


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    korado_only: bool | None = None
    stream: bool = False
    # Replaces the old client-supplied session_id: the server resolves this
    # against conversations.user_id, so memory can no longer be addressed by
    # guessing someone else's identifier. None starts a new conversation.
    conversation_id: int | None = None
    # korado  — Korado answers in first person (his voice and frames)
    # explora — neutral answer from the knowledge of all Explora episodes
    mode: Literal["korado", "explora"] = "korado"

class ReindexRequest(BaseModel):
    korado_only: bool | None = None

class CodeAgentRequest(BaseModel):
    task: str = Field(max_length=MAX_TEXT_CHARS)
    file_path: str | None = Field(default=None, max_length=500)

class DebugAgentRequest(BaseModel):
    issue: str = Field(max_length=MAX_TEXT_CHARS)

class TtsRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TTS_CHARS)

class FeedbackRequest(BaseModel):
    question: str = Field(max_length=MAX_QUESTION_CHARS)
    answer: str = Field(max_length=20000)
    rating: Literal["up", "down"]
    comment: str | None = Field(default=None, max_length=MAX_TEXT_CHARS)
    query_id: str | None = Field(default=None, max_length=64)
    conversation_id: int | None = None
    reason_tag: Literal[
        "too_short", "off_topic", "generic", "wrong_source",
        "factually_wrong", "cyrillic", "correction", "other",
    ] | None = None
    correction_text: str | None = Field(default=None, max_length=MAX_TEXT_CHARS)
