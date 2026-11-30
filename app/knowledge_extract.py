"""
Knowledge Extraction Pipeline

Extracts structured facts about Korado from podcast transcript segments.
Facts are stored in the knowledge_facts table and embedded for semantic search.

Fact types:
  - opinion     : "Korado thinks X about Y"
  - fact        : "Korado is/has/does X"
  - experience  : "Korado once experienced X"
  - belief      : "Korado deeply believes X"
  - recommendation : "Korado recommends X"
"""

import os
import json
import re
import logging
from typing import List, Dict

from .database import get_db_cursor, transaction

logger = logging.getLogger("korado.knowledge_extract")

GUEST_NAME = os.getenv("GUEST_NAME", "Korado")

_EXTRACT_SYSTEM = (
    "Ti si precizni ekstraktor znanja. Iz transkripata podcast razgovora izvlačiš "
    "strukturirane činjenice o gostu. Uvijek odgovaraš ISKLJUČIVO validnim JSON-om."
)

def _build_extract_prompt(text: str, guest_name: str) -> str:
    return f"""Iz sljedećeg transkripta podcast razgovora izvuci strukturirane činjenice o gostu {guest_name}.

Za svaku činjenicu odredi:
- "fact_type": jedna od vrijednosti: "opinion", "fact", "experience", "belief", "recommendation"
- "topic": kratka tema (1-4 riječi, npr. "poduzetništvo", "obitelj", "tehnologija")
- "statement": jasna rečenica u PRVOM LICU koja opisuje što {guest_name} misli/radi/vjeruje (npr. "Smatram da je fokus ključan za uspjeh", "Vjerujem da...")
- "confidence": "high" ako je eksplicitno izrečeno, "medium" ako se može zaključiti, "low" ako je nejasno
- "source_text": DOSLOVNI citat iz transkripta, riječ po riječ, koji podupire ovu činjenicu (max 150 znakova) — mora biti ono što je rekao {guest_name}
- "start": broj sekundi iz oznake [123s] ispred odlomka u kojem je citat

PRAVILA:
1. Izvlači SAMO ono što je rekao gost {guest_name}. Kad tekst ima oznake VODITELJ: i KORADO:, koristi samo dijelove iza KORADO:. Pitanja, tvrdnje i iskustva voditelja NISU {guest_name}ove činjenice (npr. ako voditelj kaže "Korado, ti si išao u…", to nije izjava gosta dok je gost ne potvrdi).
2. Svaka činjenica mora biti smislena sama po sebi
3. Ne izmišljaj — samo ono što je u tekstu
4. Ako nema jasnih činjenica, vrati prazan niz

TRANSKRIPT:
{text}

Vrati JSON array (samo JSON, bez objašnjenja):
[{{"fact_type": "...", "topic": "...", "statement": "...", "confidence": "...", "source_text": "...", "start": 0}}]

Ako nema činjenica: []"""


def _num(v):
    try:
        return float(v) if v is not None and str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _extract_facts_with_claude(text: str) -> List[Dict]:
    """Call Claude to extract structured facts from a text segment."""
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return []
    try:
        from . import llm
        raw = llm.complete(_build_extract_prompt(text, GUEST_NAME), _EXTRACT_SYSTEM,
                           max_tokens=4000, effort="low")
        match = re.search(r'\[.*\]', raw, re.DOTALL)
        if not match:
            return []
        items = json.loads(match.group(0))
        valid = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if not all(k in item for k in ("fact_type", "topic", "statement")):
                continue
            if item.get("fact_type") not in ("opinion", "fact", "experience", "belief", "recommendation"):
                continue
            if len(item.get("statement", "")) < 10:
                continue
            valid.append({
                "fact_type": item["fact_type"],
                "topic": item.get("topic", "general")[:100],
                "statement": item["statement"][:500],
                "confidence": item.get("confidence", "medium"),
                "source_text": item.get("source_text", "")[:200],
                "start": _num(item.get("start")),
            })
        return valid
    except Exception as e:
        logger.warning("Claude fact extraction failed: %s", e)
        return []


def _embed_facts(facts: List[Dict]) -> List[Dict]:
    """Add embeddings to facts using the same model as RAG."""
    if not facts:
        return facts
    try:
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(
            os.getenv("EMBEDDING_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
        )
        texts = [f"{f['topic']}: {f['statement']}" for f in facts]
        embeddings = model.encode(texts, normalize_embeddings=True)
        for fact, emb in zip(facts, embeddings):
            fact["embedding"] = emb.tolist()
    except Exception as e:
        logger.warning("Fact embedding failed: %s", e)
    return facts


def _deduplicate_facts(episode_id: int, new_facts: List[Dict]) -> List[Dict]:
    """Remove facts that are already stored for this episode (by statement similarity)."""
    try:
        with get_db_cursor() as cur:
            cur.execute(
                "SELECT statement FROM knowledge_facts WHERE episode_id = %s",
                (episode_id,)
            )
            existing = {row["statement"].lower().strip() for row in cur.fetchall()}
        return [f for f in new_facts if f["statement"].lower().strip() not in existing]
    except Exception as e:
        logger.warning("Deduplication check failed: %s", e)
        return new_facts


def _insert_facts_batch(episode_id: int, facts: List[Dict]):
    """Insert extracted facts into the database."""
    if not facts:
        return
    from .text_utils import to_latin
    with transaction() as cur:
        for fact in facts:
            embedding = fact.get("embedding")
            cur.execute("""
                INSERT INTO knowledge_facts
                    (episode_id, fact_type, topic, statement, source_text, confidence, embedding, start_time)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
            """, (
                episode_id,
                fact["fact_type"],
                to_latin(fact["topic"]),
                to_latin(fact["statement"]),
                to_latin(fact.get("source_text", "")),
                fact.get("confidence", "medium"),
                embedding,
                fact.get("start"),
            ))


def extract_knowledge_for_episode(episode_id: int) -> int:
    """
    Extract structured knowledge facts from all segments of an episode.
    Returns the count of new facts stored.
    """
    logger.info("🧠 Starting knowledge extraction for episode %d", episode_id)

    # Fetch segments
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT start_time, end_time, COALESCE(labeled_text, text) AS text
                FROM segments
                WHERE episode_id = %s
                ORDER BY start_time ASC
            """, (episode_id,))
            rows = cur.fetchall()
    except Exception as e:
        logger.error("Failed to fetch segments: %s", e)
        return 0

    if not rows:
        logger.warning("No segments found for episode %d", episode_id)
        return 0

    # Group segments into batches of 8 for efficiency
    batch_size = 8
    eligible = [r for r in rows if len((r["text"] or "").strip()) >= 50]
    logger.info("📊 Processing %d segments in batches of %d", len(eligible), batch_size)

    all_facts = []
    for i in range(0, len(eligible), batch_size):
        batch = eligible[i:i + batch_size]
        combined = "\n\n".join(f"[{float(r['start_time']):.0f}s] {(r['text'] or '').strip()}" for r in batch)
        facts = _extract_facts_with_claude(combined)
        all_facts.extend(facts)
        logger.info("Batch %d/%d: %d facts extracted",
                    i // batch_size + 1, -(-len(eligible) // batch_size), len(facts))

    if not all_facts:
        logger.info("No knowledge facts found for episode %d", episode_id)
        return 0

    # Deduplicate against existing facts
    new_facts = _deduplicate_facts(episode_id, all_facts)
    logger.info("After deduplication: %d new facts (from %d total)", len(new_facts), len(all_facts))

    # Embed
    new_facts = _embed_facts(new_facts)

    # Store
    _insert_facts_batch(episode_id, new_facts)
    logger.info("✅ Stored %d knowledge facts for episode %d", len(new_facts), episode_id)

    return len(new_facts)


def get_knowledge_for_topic(topic: str, limit: int = 10) -> List[Dict]:
    """
    Retrieve knowledge facts by topic (keyword search).
    Used by RAG to enrich answers with structured knowledge.
    """
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT kf.fact_type, kf.topic, kf.statement, kf.confidence,
                       kf.source_text, e.title as episode_title
                FROM knowledge_facts kf
                JOIN episodes e ON e.id = kf.episode_id
                WHERE to_tsvector('simple', kf.topic || ' ' || kf.statement)
                      @@ plainto_tsquery('simple', %s)
                ORDER BY kf.confidence DESC, kf.created_at DESC
                LIMIT %s
            """, (topic, limit))
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.warning("Knowledge topic search failed: %s", e)
        return []


def get_knowledge_by_embedding(query_vec, limit: int = 5) -> List[Dict]:
    """
    Retrieve knowledge facts by semantic similarity.
    Used by RAG to find relevant Korado knowledge for any question.
    """
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT kf.fact_type, kf.topic, kf.statement, kf.confidence,
                       kf.source_text, e.title as episode_title,
                       1 - (kf.embedding <=> %s::vector) as similarity
                FROM knowledge_facts kf
                JOIN episodes e ON e.id = kf.episode_id
                WHERE kf.embedding IS NOT NULL
                ORDER BY kf.embedding <=> %s::vector
                LIMIT %s
            """, (query_vec.tolist(), query_vec.tolist(), limit))
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.warning("Knowledge embedding search failed: %s", e)
        return []
