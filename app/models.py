from pydantic import BaseModel
from typing import Literal

class AskRequest(BaseModel):
    question: str
    korado_only: bool | None = None
    stream: bool = False
    session_id: str = "default"

class ReindexRequest(BaseModel):
    korado_only: bool | None = None

class CodeAgentRequest(BaseModel):
    task: str
    file_path: str | None = None

class DebugAgentRequest(BaseModel):
    issue: str

class FeedbackRequest(BaseModel):
    question: str
    answer: str
    rating: Literal["up", "down"]
    comment: str | None = None
