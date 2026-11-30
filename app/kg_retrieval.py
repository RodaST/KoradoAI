"""Knowledge-graph expansion for retrieval.

The project ships a populated knowledge graph (entities, entity_mentions,
episode_entities) but historically nothing in the answer path queried it — the
graph was a store and a viewer, never a reasoning input. This module closes that
gap with a single additive stage:

    question -> linked entities -> KG-relevant episodes -> entity-anchored QA
    candidates injected into the retrieval pool (+ entity annotations)

Injection happens *before* MMR/reranking, so the new candidates carry real
embeddings and compete on merit — they only ever *add* recall for entity-centric
questions (e.g. "što si rekao o Tesli"), never remove existing candidates. The
whole stage is gated by ENABLE_KG_EXPANSION so it is trivially reversible.
"""
from __future__ import annotations

import os
import re
import logging
from typing import Dict, List, Optional, Tuple

from .database import get_db_cursor

logger = logging.getLogger(__name__)

ENABLE_KG_EXPANSION = os.getenv("ENABLE_KG_EXPANSION", "true").lower() == "true"
KG_MAX_ENTITIES = int(os.getenv("KG_MAX_ENTITIES", "6"))
KG_MAX_EPISODES = int(os.getenv("KG_MAX_EPISODES", "6"))
KG_INJECT_QA = int(os.getenv("KG_INJECT_QA", "6"))
KG_MIN_ENTITY_LEN = int(os.getenv("KG_MIN_ENTITY_LEN", "3"))

# Process-cached entity list: (id, name_lower, display_name). Small table
# (~1k rows); reloaded lazily and only on first use per process.
_ENTITY_CACHE: Optional[List[Tuple[int, str, str]]] = None


def _load_entities() -> List[Tuple[int, str, str]]:
    global _ENTITY_CACHE
    if _ENTITY_CACHE is None:
        rows: List[Tuple[int, str, str]] = []
        seen: set = set()  # (entity_id, surface_lower) dedup across both sources
        try:
            with get_db_cursor() as cur:
                cur.execute("SELECT id, name, canonical_name FROM entities")
                names: Dict[int, str] = {}
                for r in cur.fetchall():
                    eid = int(r["id"])
                    name = (r.get("name") or r.get("canonical_name") or "").strip()
                    names[eid] = name
                    key = (eid, name.lower())
                    if len(name) >= KG_MIN_ENTITY_LEN and key not in seen:
                        seen.add(key)
                        rows.append((eid, name.lower(), name))

                # A8: index the actual inflected surface forms seen in transcripts
                # (entity_mentions.mention_text) so Croatian declensions like
                # "Tesli"/"Hrvatskoj" link to their entity without a lemmatizer.
                # The display name stays the canonical entity name.
                cur.execute(
                    "SELECT DISTINCT entity_id, lower(mention_text) AS form "
                    "FROM entity_mentions WHERE mention_text IS NOT NULL"
                )
                for r in cur.fetchall():
                    eid = int(r["entity_id"])
                    form = (r.get("form") or "").strip()
                    key = (eid, form)
                    if len(form) >= KG_MIN_ENTITY_LEN and key not in seen:
                        seen.add(key)
                        rows.append((eid, form, names.get(eid, form)))
        except Exception as e:
            logger.warning("KG entity load failed: %s", e)
        # Longest surface forms first so multi-word entities win over substrings.
        rows.sort(key=lambda t: len(t[1]), reverse=True)
        _ENTITY_CACHE = rows
    return _ENTITY_CACHE


def invalidate_entity_cache() -> None:
    """Drop the cached entity list (call after ingestion adds entities)."""
    global _ENTITY_CACHE
    _ENTITY_CACHE = None


def link_query_entities(question: str) -> List[Tuple[int, str]]:
    """Return (entity_id, display_name) for entities named in the question.

    Whole-word, case-insensitive substring match. Cheap and language-agnostic —
    no NER model required — and good enough for the named entities (people,
    orgs, places, topics) the graph stores.
    """
    if not question:
        return []
    q = question.lower()
    q_tokens = re.findall(r"[0-9a-zà-ž]+", q)
    found: List[Tuple[int, str]] = []
    seen_ids = set()
    for eid, name_lower, display in _load_entities():
        if eid in seen_ids:
            continue
        # 1. Exact, word-boundary match so "EU" doesn't fire inside "Europa".
        matched = bool(re.search(r"(?<!\w)" + re.escape(name_lower) + r"(?!\w)", q))
        # 2. Conservative prefix-stem fallback for Croatian declensions
        #    ("Tesla"->"Tesli", "Hrvatska"->"Hrvatskoj"). Single-token names of
        #    >=5 chars only, matched on the name minus its last char, with a
        #    bounded length delta — specific enough to avoid generic-word hits.
        #    (Consonant-mutation cases like "Amerika"->"Americi" still need a
        #    real lemmatizer; tracked as the remaining half of A8.)
        if not matched and " " not in name_lower and len(name_lower) >= 5:
            stem = name_lower[:-1]
            for t in q_tokens:
                if t.startswith(stem) and -1 <= len(t) - len(name_lower) <= 3:
                    matched = True
                    break
        if matched:
            found.append((eid, display))
            seen_ids.add(eid)
            if len(found) >= KG_MAX_ENTITIES:
                break
    return found


def kg_relevant_episodes(entity_ids: List[int]) -> Dict[int, float]:
    """Map episode_id -> aggregate KG importance for the linked entities."""
    if not entity_ids:
        return {}
    try:
        with get_db_cursor() as cur:
            cur.execute(
                """
                SELECT episode_id, SUM(GREATEST(importance_score, mention_count))::float AS score
                FROM episode_entities
                WHERE entity_id = ANY(%s)
                GROUP BY episode_id
                ORDER BY score DESC
                LIMIT %s
                """,
                (entity_ids, KG_MAX_EPISODES),
            )
            return {int(r["episode_id"]): float(r["score"]) for r in cur.fetchall()}
    except Exception as e:
        logger.warning("KG episode lookup failed: %s", e)
        return {}


def _kg_candidate_qa(q_vec, episode_ids: List[int], korado_only: bool, limit: int) -> List[Dict]:
    """Vector-search QA pairs restricted to the KG-relevant episodes.

    Returns dicts shaped exactly like _hybrid_search candidates so they merge
    into the existing pool transparently.
    """
    if not episode_ids or limit <= 0:
        return []
    try:
        qv = q_vec.tolist()
        speaker_clause = "AND e.speaker_filtered = TRUE" if korado_only else ""
        with get_db_cursor() as cur:
            cur.execute(
                f"""
                SELECT qa.id, qa.episode_id, qa.question, qa.answer, qa.embedding,
                       e.title, e.audio_path, e.audio_url, e.air_date, qa.start_time,
                       1 - (qa.embedding <=> %s::vector) AS similarity
                FROM qa_pairs qa
                JOIN episodes e ON e.id = qa.episode_id
                WHERE qa.embedding IS NOT NULL
                  AND qa.episode_id = ANY(%s)
                  {speaker_clause}
                ORDER BY qa.embedding <=> %s::vector
                LIMIT %s
                """,
                (qv, episode_ids, qv, limit),
            )
            out = []
            for r in cur.fetchall():
                d = dict(r)
                d["_source"] = "qa"
                d["_kg_injected"] = True
                out.append(d)
            return out
    except Exception as e:
        logger.warning("KG candidate QA search failed: %s", e)
        return []


def expand_candidates(question: str, q_vec, candidates: List[Dict], korado_only: bool) -> List[Dict]:
    """Augment the retrieval pool with knowledge-graph signal.

    1. Link entities named in the question.
    2. Find the episodes where those entities matter most.
    3. Annotate existing candidates from those episodes with linked entities and
       a normalized kg_boost (surfaced in Evidence / citations).
    4. Inject the top entity-anchored QA pairs from those episodes that aren't
       already present, so MMR/reranking can pick them on merit.

    Never removes candidates; safe to disable via ENABLE_KG_EXPANSION.
    """
    if not ENABLE_KG_EXPANSION or not candidates:
        return candidates

    linked = link_query_entities(question)
    if not linked:
        return candidates

    entity_ids = [eid for eid, _ in linked]
    entity_names = [name for _, name in linked]
    ep_scores = kg_relevant_episodes(entity_ids)
    if not ep_scores:
        return candidates

    max_score = max(ep_scores.values()) or 1.0

    # Annotate existing candidates whose episode is KG-relevant.
    for c in candidates:
        ep = c.get("episode_id")
        if ep in ep_scores:
            c["kg_boost"] = round(ep_scores[ep] / max_score, 4)
            c["entities"] = entity_names

    # Inject entity-anchored QA candidates not already in the pool.
    present = {(c.get("_source", "qa"), c.get("id")) for c in candidates}
    injected = []
    for cand in _kg_candidate_qa(q_vec, list(ep_scores.keys()), korado_only, KG_INJECT_QA):
        key = (cand["_source"], cand["id"])
        if key not in present:
            cand["kg_boost"] = round(ep_scores.get(cand["episode_id"], 0.0) / max_score, 4)
            cand["entities"] = entity_names
            injected.append(cand)
            present.add(key)

    if injected:
        logger.info(
            "KG expansion: linked %d entities %s -> %d episodes, injected %d QA candidates",
            len(linked), entity_names, len(ep_scores), len(injected),
        )
    return candidates + injected
