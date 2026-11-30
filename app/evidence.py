"""Typed evidence objects for the RAG pipeline.

Historically the retrieval pipeline passed bare ``dict`` candidates from
``_hybrid_search`` straight through MMR, reranking, citation building, and answer
validation. That made every downstream consumer re-derive structure with
``cand.get("answer", "")`` and couples them to ad-hoc keys. ``Evidence`` is the
single canonical structure those stages share.

The class is a pure data container — it imports nothing from ``rag`` (to avoid a
cycle) and does no DB work. ``rag`` adapts its candidate dicts via
``Evidence.from_candidate`` and renders citations/context blocks from the typed
object, so the LLM answers from structured evidence rather than loose text.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional


def _seconds_to_hhmmss(s: Optional[float]) -> str:
    """Format a start offset in seconds as H:MM:SS / M:SS (empty if unknown)."""
    if s is None:
        return ""
    try:
        s = int(float(s))
    except (TypeError, ValueError):
        return ""
    if s < 0:
        return ""
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


@dataclass
class Evidence:
    """One retrieved unit of grounding for an answer.

    A QA pair or a transcript chunk, with its provenance (episode, timestamp),
    retrieval signals (similarity, rerank score), and any knowledge-graph
    enrichment (linked entities, graph boost). ``confidence`` is derived, so the
    generator and validator can reason about *how* well-supported a claim is
    rather than treating every snippet as equally authoritative.
    """

    source_type: str          # "qa" | "segment"
    source_id: int
    episode_id: Optional[int]
    episode_title: str
    audio_path: str
    text: str                 # the answer / chunk body the LLM reads
    question: str = ""        # only QA pairs carry an explicit question
    start_time: Optional[float] = None
    similarity: float = 0.0
    rerank_score: Optional[float] = None
    # Knowledge-graph enrichment (populated by the graph-expansion stage).
    entities: List[str] = field(default_factory=list)
    kg_boost: float = 0.0
    air_date: Optional[object] = None   # datetime.date of the broadcast
    audio_url: str = ""                 # broadcaster's public mp3, if known

    @classmethod
    def from_candidate(cls, cand: Dict, similarity: Optional[float] = None) -> "Evidence":
        """Adapt a raw ``_hybrid_search`` candidate dict into an Evidence object.

        ``_source`` is "qa" for qa_pairs and "segment" for segment_chunks; both
        tables reuse integer IDs from 1, so callers must key on (source, id).
        """
        sim = similarity if similarity is not None else float(cand.get("similarity") or 0.0)
        return cls(
            source_type=cand.get("_source", "qa"),
            source_id=int(cand.get("id")),
            episode_id=(int(cand["episode_id"]) if cand.get("episode_id") is not None else None),
            episode_title=cand.get("title") or "Nepoznata epizoda",
            audio_path=cand.get("audio_path") or "",
            text=(cand.get("answer") or "").strip(),
            question=(cand.get("question") or "").strip(),
            start_time=cand.get("start_time"),
            similarity=sim,
            rerank_score=(float(cand["rerank_score"]) if cand.get("rerank_score") is not None else None),
            entities=list(cand.get("entities") or []),
            kg_boost=float(cand.get("kg_boost") or 0.0),
            air_date=cand.get("air_date"),
            audio_url=cand.get("audio_url") or "",
        )

    @property
    def timestamp_hhmm(self) -> str:
        return _seconds_to_hhmmss(self.start_time)

    @property
    def confidence(self) -> str:
        """Coarse support label derived from the strongest available signal.

        Prefers the cross-encoder rerank score (calibrated, query-aware) and
        falls back to cosine similarity when reranking is disabled.
        """
        if self.rerank_score is not None:
            if self.rerank_score >= 0.0:
                return "visoka"
            if self.rerank_score >= -2.0:
                return "srednja"
            return "niska"
        if self.similarity >= 0.6:
            return "visoka"
        if self.similarity >= 0.4:
            return "srednja"
        return "niska"

    @property
    def episode_label(self) -> str:
        """'Explora 17-11-2026' — the exact form the answer must cite, so the
        citation check can match it. Falls back to the stored title."""
        if self.air_date:
            return f"Explora {self.air_date:%d-%m-%Y}"
        return self.episode_title.rstrip("-")

    def to_context_block(self, rank: int) -> str:
        """Render the block the LLM reads for this piece of evidence."""
        ts = f", {self.timestamp_hhmm}" if self.timestamp_hhmm else ""
        if self.question:
            kind = "pitanje voditelja i Koradov odgovor, izvučeno iz prijepisa"
            body = f"PITANJE: {self.question}\nODGOVOR: {self.text}"
        else:
            kind = "doslovni prijepis (automatski, može imati greške u riječima)"
            body = self.text
        return f"[IZVOR {rank}] ({self.episode_label}{ts}) — {kind}\n{body}\n"

    def public_url(self) -> str:
        """Link to the audio at this passage: the broadcaster's mp3 with a
        media fragment (#t=seconds) so browsers start playback there."""
        if not self.audio_url:
            return ""
        if self.start_time is not None:
            try:
                return f"{self.audio_url}#t={int(float(self.start_time))}"
            except (TypeError, ValueError):
                pass
        return self.audio_url

    def to_citation(self, rank: int, url: str) -> Dict:
        """Render the structured citation surfaced to the API/UI.

        Richer than the legacy citation: carries episode_id, source_type,
        timestamp, the retrieval score, and a confidence label so the frontend
        can deep-link into the audio and show how well-grounded the source is.
        """
        return {
            "rank": rank,
            "title": self.episode_label,
            "url": url,
            "start": (int(float(self.start_time)) if self.start_time is not None else None),
            "episode_id": self.episode_id,
            "source_type": self.source_type,
            "hhmm": self.timestamp_hhmm,
            "score": round(self.similarity, 4),
            "rerank_score": (round(self.rerank_score, 4) if self.rerank_score is not None else None),
            "confidence": self.confidence,
        }
