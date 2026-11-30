"""Per-conversation working memory in Redis (last 10 turns, 1h TTL).

Postgres holds the permanent transcript (app/conversations.py); this is the
fast copy the answer path reads. Moved here from the retired
agentic_rag_simple.py, which only ever used it for this.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Dict, List

import redis


class ConversationMemory:
    def __init__(self, redis_client, ttl: int = 3600):
        self.redis = redis_client
        self.ttl = ttl

    def save_turn(self, session_id: str, question: str, answer: str,
                  entities: List[str] | None = None, topics: List[str] | None = None,
                  episodes: List[int] | None = None):
        key = f"session:{session_id}"
        self.redis.rpush(key, json.dumps({
            "question": question,
            "answer": answer,
            "entities": entities or [],
            "topics": topics or [],
            "episodes": [int(e) for e in (episodes or [])],
            "timestamp": datetime.now().isoformat(),
        }))
        self.redis.expire(key, self.ttl)
        self.redis.ltrim(key, -10, -1)

    def get_history(self, session_id: str) -> List[Dict]:
        return [json.loads(h) for h in self.redis.lrange(f"session:{session_id}", 0, -1)]

    def last_episodes(self, session_id: str) -> List[int]:
        """Episodes the previous answer cited; follow-ups search them first."""
        history = self.get_history(session_id)
        return list(history[-1].get("episodes") or []) if history else []

    def get_context_summary(self, session_id: str, turns: int = 3,
                            answer_chars: int = 1500) -> str:
        """The recent dialogue as text, or "" for a fresh conversation.

        Must stay "" when there is no history: ask() skips the answer cache
        whenever this is truthy, so a placeholder would disable caching.
        Answers are included (trimmed) so follow-ups like "a zašto?" resolve.
        """
        history = self.get_history(session_id)
        if not history:
            return ""
        lines = []
        for t in history[-turns:]:
            ans = (t.get("answer") or "").strip()
            # Headings and the reliability line carry no content for follow-ups.
            ans = "\n".join(l for l in ans.splitlines()
                            if not l.startswith("#") and not l.startswith("**Pouzdanost"))
            if len(ans) > answer_chars:
                ans = ans[:answer_chars] + " …"
            lines.append(f"Korisnik: {t['question']}\nOdgovor: {ans}")
        return "\n\n".join(lines)


memory = ConversationMemory(redis.from_url(os.getenv("REDIS_URL", "redis://redis:6379/0")))
