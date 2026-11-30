"""Knowledge Graph extraction and management for Korado podcast.

Entity extraction uses Claude Haiku (LLM) when ANTHROPIC_API_KEY is set,
falling back to rule-based regex extraction otherwise.

LLM extraction is significantly better for Croatian text:
- Correctly identifies persons even without "First Last" pattern
- Handles organizations that don't match ORG_KEYWORDS
- Extracts topics semantically rather than by keyword matching
"""
import os
import re
import json
import logging
from typing import List, Dict, Tuple, Optional, Set
from collections import defaultdict, Counter
from psycopg2.extras import execute_values
from .database import get_db_cursor

logger = logging.getLogger(__name__)

# Croatian stopwords and common words to filter
CROATIAN_STOPWORDS = {
    'i', 'je', 'u', 'se', 'na', 'za', 'da', 's', 'su', 'to', 'kao', 'od', 'iz',
    'bio', 'bila', 'bilo', 'biti', 'koja', 'koji', 'koje', 'kao', 'ima', 'ili',
    'ali', 'kada', 'može', 'mogu', 'sam', 'si', 'smo', 'ste', 'samo', 'već',
    'tako', 'ovaj', 'ova', 'ovo', 'taj', 'ta', 'to', 'moj', 'tvoj', 'njegov',
}

# Common Croatian name patterns (fallback)
CROATIAN_NAME_PATTERNS = [
    r'\b([A-ZČĆŠĐŽ][a-zčćšđž]+)\s+([A-ZČĆŠĐŽ][a-zčćšđž]+)\b',  # First Last
]

# Topic keywords for classification (fallback)
TOPIC_KEYWORDS = {
    'Tehnologija': ['tehnologij', 'digital', 'internet', 'softver', 'hardver', 'računal', 'mobitel'],
    'Umjetna inteligencija': ['ai', 'umjetna inteligencija', 'machine learning', 'neuron', 'algoritam', 'chatgpt', 'gpt'],
    'Politika': ['politič', 'vlad', 'ministrov', 'zakon', 'parlament', 'izbor', 'stranka'],
    'Ekonomija': ['ekonom', 'tržišt', 'cijena', 'novac', 'banka', 'poduzeć', 'poslovan'],
    'Društvo': ['društv', 'kultur', 'obrazovan', 'škol', 'zdravstv', 'socijal'],
    'Znanost': ['znanos', 'istraživanj', 'studij', 'znanstven', 'fakultet', 'universitet'],
}

ORG_KEYWORDS = ['fakultet', 'sveučilište', 'ministarstvo', 'tvrtka', 'kompanija', 'organizacija']

_LLM_EXTRACT_SYSTEM = (
    "Ti si precizni ekstraktor entiteta iz hrvatskog teksta. "
    "Uvijek odgovaraš ISKLJUČIVO validnim JSON-om bez ikakvog objašnjenja."
)


def _empty_entity_bucket() -> Dict[str, List[str]]:
    return {"persons": [], "organizations": [], "topics": []}


def _extract_entities_with_llm(text: str) -> Dict[str, List[str]]:
    """Use Claude Haiku to extract entities from a single Croatian text."""
    result = _extract_entities_batch_with_llm([text])
    return result[0] if result else _empty_entity_bucket()


def _extract_entities_batch_with_llm(texts: List[str]) -> List[Dict[str, List[str]]]:
    """Batch version: extract entities from many texts in one LLM call.

    Returns a list aligned with ``texts``. Falls back to empty buckets if
    ANTHROPIC_API_KEY is missing or the call fails.
    """
    n = len(texts)
    if n == 0:
        return []
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return [_empty_entity_bucket() for _ in texts]

    numbered = "\n\n".join(
        f"---SEGMENT {i}---\n{(t or '')[:1500]}" for i, t in enumerate(texts)
    )
    prompt = f"""Izvuci entitete iz svakog od sljedećih {n} segmenata hrvatskog teksta.

SEGMENTI:
{numbered}

Vrati JSON s jednim ključem "segments" — nizom od točno {n} objekata, po jedan po segmentu (istim redoslijedom):
{{
  "segments": [
    {{
      "index": 0,
      "persons": ["Ime Prezime", ...],
      "organizations": ["Naziv organizacije", ...],
      "topics": ["Tema", ...]
    }},
    ...
  ]
}}

Vrati SAMO JSON, bez objašnjenja. Ako segment nema entiteta određenog tipa, vrati prazan niz za taj ključ."""

    try:
        from . import llm
        raw = llm.complete(prompt, _LLM_EXTRACT_SYSTEM,
                           max_tokens=min(8000, 1000 + 180 * n), effort="low")
        match = re.search(r'\{.*\}', raw, re.DOTALL)
        if not match:
            return [_empty_entity_bucket() for _ in texts]
        data = json.loads(match.group(0))
        out = [_empty_entity_bucket() for _ in texts]
        for item in data.get("segments", []):
            idx = item.get("index")
            if isinstance(idx, int) and 0 <= idx < n:
                out[idx] = {
                    "persons": [str(p) for p in item.get("persons", [])],
                    "organizations": [str(o) for o in item.get("organizations", [])],
                    "topics": [str(t) for t in item.get("topics", [])],
                }
        return out
    except Exception as e:
        logger.warning("LLM batched entity extraction error: %s", e)
        return [_empty_entity_bucket() for _ in texts]


class EntityExtractor:
    """Entity extractor: uses Claude Haiku if available, else rule-based fallback."""

    def extract_persons(self, text: str, known_guests: List[str] = None) -> List[Tuple[str, int, int]]:
        persons = []
        known_guests = known_guests or []
        for guest in known_guests:
            if guest and guest.lower() in text.lower():
                for match in re.finditer(re.escape(guest), text, re.IGNORECASE):
                    persons.append((guest, match.start(), match.end()))
        for pattern in CROATIAN_NAME_PATTERNS:
            for match in re.finditer(pattern, text):
                full_name = match.group(0)
                if len(full_name) > 4 and full_name not in CROATIAN_STOPWORDS:
                    persons.append((full_name, match.start(), match.end()))
        return persons

    def extract_organizations(self, text: str) -> List[Tuple[str, int, int]]:
        orgs = []
        for keyword in ORG_KEYWORDS:
            pattern = rf'\b([A-ZČĆŠĐŽ][a-zčćšđž]+(?:\s+[A-ZČĆŠĐŽ][a-zčćšđž]+)*)\s+{keyword}\w*'
            for match in re.finditer(pattern, text, re.IGNORECASE):
                orgs.append((match.group(0), match.start(), match.end()))
        return orgs

    def extract_topics(self, text: str) -> List[str]:
        text_lower = text.lower()
        topics = []
        for topic, keywords in TOPIC_KEYWORDS.items():
            for keyword in keywords:
                if keyword in text_lower:
                    topics.append(topic)
                    break
        return topics

    def _shape_llm_result(
        self,
        text: str,
        llm_result: Dict[str, List[str]],
        known_guests: Optional[List[str]],
    ) -> Dict[str, List]:
        persons = [(name, 0, 0) for name in llm_result["persons"]]
        known_guests = known_guests or []
        for guest in known_guests:
            if guest and guest.lower() in text.lower():
                if not any(name.lower() == guest.lower() for name, _, _ in persons):
                    persons.append((guest, 0, 0))
        return {
            "persons": persons,
            "organizations": [(name, 0, 0) for name in llm_result["organizations"]],
            "topics": llm_result["topics"],
        }

    def _rule_based(self, text: str, known_guests: Optional[List[str]]) -> Dict[str, List]:
        return {
            "persons": self.extract_persons(text, known_guests),
            "organizations": self.extract_organizations(text),
            "topics": self.extract_topics(text),
        }

    def extract_all_entities(self, text: str, known_guests: List[str] = None) -> Dict[str, List]:
        """Extract entities. Tries LLM first, falls back to rule-based."""
        llm_result = _extract_entities_with_llm(text)
        if llm_result["persons"] or llm_result["organizations"] or llm_result["topics"]:
            return self._shape_llm_result(text, llm_result, known_guests)
        return self._rule_based(text, known_guests)

    def extract_all_entities_batch(
        self, texts: List[str], known_guests: List[str] = None
    ) -> List[Dict[str, List]]:
        """Batched variant: one LLM call per batch of segments.

        Falls back to rule-based extraction for any segment the LLM returned
        nothing for (e.g. credit exhaustion, JSON parse failure).
        """
        llm_results = _extract_entities_batch_with_llm(texts)
        out: List[Dict[str, List]] = []
        for text, res in zip(texts, llm_results):
            if res["persons"] or res["organizations"] or res["topics"]:
                out.append(self._shape_llm_result(text, res, known_guests))
            else:
                out.append(self._rule_based(text, known_guests))
        return out


def normalize_entity_name(name: str) -> str:
    """Normalize entity name for deduplication."""
    # Remove extra whitespace, lowercase, remove diacritics for matching
    normalized = ' '.join(name.split()).strip()
    return normalized


def get_or_create_entity(entity_type: str, name: str, description: str = None) -> int:
    """Get existing entity or create new one."""
    from .text_utils import to_latin
    name = to_latin(name)
    description = to_latin(description) if description else description
    canonical_name = normalize_entity_name(name)
    
    with get_db_cursor() as cur:
        # Get entity type ID
        cur.execute("SELECT id FROM entity_types WHERE name = %s", (entity_type,))
        type_row = cur.fetchone()
        if not type_row:
            raise ValueError(f"Unknown entity type: {entity_type}")
        type_id = type_row['id']
        
        # Check if entity exists
        cur.execute("""
            SELECT id FROM entities 
            WHERE canonical_name = %s AND entity_type_id = %s
        """, (canonical_name, type_id))
        
        existing = cur.fetchone()
        if existing:
            return existing['id']
        
        # Create new entity
        cur.execute("""
            INSERT INTO entities (entity_type_id, name, canonical_name, description)
            VALUES (%s, %s, %s, %s)
            RETURNING id
        """, (type_id, name, canonical_name, description))
        
        return cur.fetchone()['id']


def insert_entity_mentions(segment_id: int, entity_id: int, mentions: List[Tuple[str, int, int]]):
    """Insert entity mentions for a segment."""
    if not mentions:
        return

    rows = [
        (entity_id, segment_id, mention_text, start_char, end_char)
        for mention_text, start_char, end_char in mentions
    ]
    with get_db_cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO entity_mentions
                (entity_id, segment_id, mention_text, start_char, end_char)
            VALUES %s
            ON CONFLICT (entity_id, segment_id, start_char) DO NOTHING
            """,
            rows,
            page_size=500,
        )


def insert_entity_mentions_bulk(rows: List[Tuple[int, int, str, int, int]]):
    """Batch-insert entity mentions across many segments/entities in one call.

    rows: list of (entity_id, segment_id, mention_text, start_char, end_char).
    """
    if not rows:
        return
    with get_db_cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO entity_mentions
                (entity_id, segment_id, mention_text, start_char, end_char)
            VALUES %s
            ON CONFLICT (entity_id, segment_id, start_char) DO NOTHING
            """,
            rows,
            page_size=500,
        )


def extract_entities_for_episode(episode_id: int, guest_name: str = None) -> Dict[str, int]:
    """Extract entities from all segments of an episode."""
    logger.info(f"Extracting entities for episode {episode_id}")
    
    extractor = EntityExtractor()
    known_guests = [guest_name] if guest_name else []
    
    # Statistics
    stats = {'persons': 0, 'organizations': 0, 'topics': 0, 'mentions': 0}
    
    with get_db_cursor() as cur:
        # Get all segments for this episode
        cur.execute("""
            SELECT id, text, speaker_id 
            FROM segments 
            WHERE episode_id = %s 
            ORDER BY start_time
        """, (episode_id,))
        segments = cur.fetchall()
    
    if not segments:
        logger.warning(f"No segments found for episode {episode_id}")
        return stats
    
    # Combine all text for topic detection
    full_text = ' '.join(seg['text'] or '' for seg in segments)
    episode_topics = extractor.extract_topics(full_text)

    # Resolve topic IDs in one SELECT, then batch-insert episode_topics
    if episode_topics:
        with get_db_cursor() as cur:
            cur.execute(
                "SELECT id FROM topics WHERE name = ANY(%s)",
                (list(episode_topics),),
            )
            topic_ids = [r['id'] for r in cur.fetchall()]
            if topic_ids:
                execute_values(
                    cur,
                    """
                    INSERT INTO episode_topics (episode_id, topic_id, relevance_score)
                    VALUES %s
                    ON CONFLICT (episode_id, topic_id) DO NOTHING
                    """,
                    [(episode_id, tid, 0.5) for tid in topic_ids],
                    page_size=500,
                )
                stats['topics'] += len(topic_ids)
    
    # Process each segment for entity mentions (batched LLM calls)
    entity_mentions_by_segment = defaultdict(list)  # segment_id -> [(entity_id, mentions)]

    non_empty = [(seg['id'], (seg['text'] or '').strip()) for seg in segments]
    non_empty = [(sid, txt) for sid, txt in non_empty if txt]

    batch_size = int(os.getenv("KG_LLM_BATCH_SIZE", "8"))
    for start in range(0, len(non_empty), batch_size):
        batch = non_empty[start:start + batch_size]
        batch_texts = [txt for _, txt in batch]
        batch_results = extractor.extract_all_entities_batch(batch_texts, known_guests)

        for (segment_id, _text), entities in zip(batch, batch_results):
            for person_name, start_char, end_char in entities['persons']:
                entity_id = get_or_create_entity('person', person_name)
                entity_mentions_by_segment[segment_id].append(
                    (entity_id, [(person_name, start_char, end_char)])
                )
                stats['persons'] += 1
                stats['mentions'] += 1
            for org_name, start_char, end_char in entities['organizations']:
                entity_id = get_or_create_entity('organization', org_name)
                entity_mentions_by_segment[segment_id].append(
                    (entity_id, [(org_name, start_char, end_char)])
                )
                stats['organizations'] += 1
                stats['mentions'] += 1
    
    # Insert all mentions in a single batched call
    all_mention_rows: List[Tuple[int, int, str, int, int]] = []
    for segment_id, entity_data in entity_mentions_by_segment.items():
        for entity_id, mentions in entity_data:
            for mention_text, start_char, end_char in mentions:
                all_mention_rows.append(
                    (entity_id, segment_id, mention_text, start_char, end_char)
                )
    insert_entity_mentions_bulk(all_mention_rows)
    
    # Update episode_entities aggregation
    update_episode_entity_aggregates(episode_id)
    
    # Build co-occurrence relationships
    build_cooccurrence_relationships(episode_id)
    
    logger.info(f"Extracted entities for episode {episode_id}: {stats}")
    return stats


def update_episode_entity_aggregates(episode_id: int):
    """Update the episode_entities table with aggregated data."""
    with get_db_cursor() as cur:
        cur.execute("""
            INSERT INTO episode_entities (episode_id, entity_id, mention_count, first_mention_time, importance_score)
            SELECT 
                s.episode_id,
                em.entity_id,
                COUNT(*) as mention_count,
                MIN(s.start_time) as first_mention_time,
                COUNT(*) * 0.1 as importance_score  -- Simple scoring
            FROM entity_mentions em
            JOIN segments s ON em.segment_id = s.id
            WHERE s.episode_id = %s
            GROUP BY s.episode_id, em.entity_id
            ON CONFLICT (episode_id, entity_id) DO UPDATE
            SET mention_count = EXCLUDED.mention_count,
                first_mention_time = EXCLUDED.first_mention_time,
                importance_score = EXCLUDED.importance_score
        """, (episode_id,))


def build_cooccurrence_relationships(episode_id: int, min_cooccurrence: int = 2):
    """Build CO_OCCURS relationships based on entity co-occurrences in segments."""
    with get_db_cursor() as cur:
        # Get relationship type ID
        cur.execute("SELECT id FROM relationship_types WHERE name = 'CO_OCCURS'")
        rel_type_id = cur.fetchone()['id']
        
        # Find co-occurring entities
        cur.execute("""
            WITH segment_entities AS (
                SELECT DISTINCT em.segment_id, em.entity_id
                FROM entity_mentions em
                JOIN segments s ON em.segment_id = s.id
                WHERE s.episode_id = %s
            )
            SELECT 
                e1.entity_id as source_id,
                e2.entity_id as target_id,
                COUNT(*) as cooccurrence_count,
                ARRAY_AGG(DISTINCT e1.segment_id) as segment_ids
            FROM segment_entities e1
            JOIN segment_entities e2 ON e1.segment_id = e2.segment_id AND e1.entity_id < e2.entity_id
            GROUP BY e1.entity_id, e2.entity_id
            HAVING COUNT(*) >= %s
        """, (episode_id, min_cooccurrence))
        
        cooccurrences = cur.fetchall()
        
        # Insert relationships
        for cooc in cooccurrences:
            cur.execute("""
                INSERT INTO entity_relationships 
                (source_entity_id, target_entity_id, relationship_type_id, weight, evidence_segment_ids)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (source_entity_id, target_entity_id, relationship_type_id) DO UPDATE
                SET weight = GREATEST(entity_relationships.weight, EXCLUDED.weight),
                    evidence_segment_ids = entity_relationships.evidence_segment_ids || EXCLUDED.evidence_segment_ids,
                    updated_at = NOW()
            """, (cooc['source_id'], cooc['target_id'], rel_type_id, 
                  float(cooc['cooccurrence_count']) / 10.0, cooc['segment_ids']))


def get_entity_context(entity_id: int, limit: int = 5) -> List[Dict]:
    """Get context about an entity (mentions, relationships, episodes)."""
    with get_db_cursor() as cur:
        # Get entity info
        cur.execute("""
            SELECT e.name, e.canonical_name, et.name as entity_type
            FROM entities e
            JOIN entity_types et ON e.entity_type_id = et.id
            WHERE e.id = %s
        """, (entity_id,))
        entity = cur.fetchone()
        
        if not entity:
            return []
        
        # Get episodes where entity appears
        cur.execute("""
            SELECT 
                ep.id, ep.title, ee.mention_count, ee.importance_score
            FROM episode_entities ee
            JOIN episodes ep ON ee.episode_id = ep.id
            WHERE ee.entity_id = %s
            ORDER BY ee.importance_score DESC
            LIMIT %s
        """, (entity_id, limit))
        episodes = cur.fetchall()
        
        # Get related entities
        cur.execute("""
            SELECT 
                e.name, rt.name as relationship, er.weight
            FROM entity_relationships er
            JOIN entities e ON er.target_entity_id = e.id
            JOIN relationship_types rt ON er.relationship_type_id = rt.id
            WHERE er.source_entity_id = %s
            ORDER BY er.weight DESC
            LIMIT %s
        """, (entity_id, limit))
        relationships = cur.fetchall()
        
        return {
            'entity': dict(entity),
            'episodes': [dict(ep) for ep in episodes],
            'relationships': [dict(rel) for rel in relationships]
        }


def search_entities(query: str, entity_type: str = None, limit: int = 10) -> List[Dict]:
    """Search for entities by name."""
    with get_db_cursor() as cur:
        if entity_type:
            cur.execute("""
                SELECT e.id, e.name, et.name as entity_type, 
                       COUNT(DISTINCT ee.episode_id) as episode_count
                FROM entities e
                JOIN entity_types et ON e.entity_type_id = et.id
                LEFT JOIN episode_entities ee ON e.id = ee.entity_id
                WHERE e.name ILIKE %s AND et.name = %s
                GROUP BY e.id, e.name, et.name
                ORDER BY episode_count DESC
                LIMIT %s
            """, (f'%{query}%', entity_type, limit))
        else:
            cur.execute("""
                SELECT e.id, e.name, et.name as entity_type,
                       COUNT(DISTINCT ee.episode_id) as episode_count
                FROM entities e
                JOIN entity_types et ON e.entity_type_id = et.id
                LEFT JOIN episode_entities ee ON e.id = ee.entity_id
                WHERE e.name ILIKE %s
                GROUP BY e.id, e.name, et.name
                ORDER BY episode_count DESC
                LIMIT %s
            """, (f'%{query}%', limit))
        
        return [dict(row) for row in cur.fetchall()]
