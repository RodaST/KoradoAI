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
from .database import get_db_cursor, atomic_transaction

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


def _extract_entities_with_llm(text: str) -> Dict[str, List[str]]:
    """Use Claude Haiku to extract entities from Croatian text.

    Returns dict with keys: persons, organizations, topics.
    Each value is a list of entity name strings.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return {"persons": [], "organizations": [], "topics": []}

    prompt = f"""Izvuci entitete iz sljedećeg hrvatskog teksta.

TEKST:
{text[:2000]}

Vrati JSON s točno ovim ključevima:
{{
  "persons": ["Ime Prezime", ...],           // osobe (puna imena ako su poznata)
  "organizations": ["Naziv organizacije", ...], // tvrtke, institucije, sveučilišta
  "topics": ["Tema", ...]                    // glavne teme (2-5 ključnih tema)
}}

Vrati SAMO JSON, bez objašnjenja. Ako nema entiteta određenog tipa, vrati prazan niz."""

    try:
        import anthropic as _anthropic
        client = _anthropic.Anthropic(api_key=api_key)
        msg = client.messages.create(
            model=os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001"),
            max_tokens=512,
            system=_LLM_EXTRACT_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = msg.content[0].text.strip()
        match = re.search(r'\{.*\}', raw, re.DOTALL)
        if match:
            data = json.loads(match.group(0))
            return {
                "persons": [str(p) for p in data.get("persons", [])],
                "organizations": [str(o) for o in data.get("organizations", [])],
                "topics": [str(t) for t in data.get("topics", [])],
            }
    except Exception as e:
        logger.warning("LLM entity extraction error: %s", e)

    return {"persons": [], "organizations": [], "topics": []}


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

    def extract_all_entities(self, text: str, known_guests: List[str] = None) -> Dict[str, List]:
        """Extract entities. Tries LLM first, falls back to rule-based."""
        llm_result = _extract_entities_with_llm(text)

        if llm_result["persons"] or llm_result["organizations"] or llm_result["topics"]:
            # LLM succeeded — convert names to (name, 0, 0) tuples for persons/orgs
            # (char offsets are 0,0 since LLM doesn't return positions)
            persons = [(name, 0, 0) for name in llm_result["persons"]]
            # Also add known guests from diarization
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

        # Fallback to rule-based
        return {
            "persons": self.extract_persons(text, known_guests),
            "organizations": self.extract_organizations(text),
            "topics": self.extract_topics(text),
        }


def normalize_entity_name(name: str) -> str:
    """Normalize entity name for deduplication."""
    # Remove extra whitespace, lowercase, remove diacritics for matching
    normalized = ' '.join(name.split()).strip()
    return normalized


def get_or_create_entity(entity_type: str, name: str, description: str = None) -> int:
    """Get existing entity or create new one."""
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
    
    with get_db_cursor() as cur:
        for mention_text, start_char, end_char in mentions:
            cur.execute("""
                INSERT INTO entity_mentions 
                (entity_id, segment_id, mention_text, start_char, end_char)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (entity_id, segment_id, start_char) DO NOTHING
            """, (entity_id, segment_id, mention_text, start_char, end_char))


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
    
    # Extract and store topics
    for topic_name in episode_topics:
        with get_db_cursor() as cur:
            cur.execute("SELECT id FROM topics WHERE name = %s", (topic_name,))
            topic_row = cur.fetchone()
            if topic_row:
                topic_id = topic_row['id']
                # Associate topic with episode
                cur.execute("""
                    INSERT INTO episode_topics (episode_id, topic_id, relevance_score)
                    VALUES (%s, %s, 0.5)
                    ON CONFLICT (episode_id, topic_id) DO NOTHING
                """, (episode_id, topic_id))
                stats['topics'] += 1
    
    # Process each segment for entity mentions
    entity_mentions_by_segment = defaultdict(list)  # segment_id -> [(entity_id, mentions)]
    
    for segment in segments:
        segment_id = segment['id']
        text = segment['text'] or ''
        
        if not text.strip():
            continue
        
        # Extract entities
        entities = extractor.extract_all_entities(text, known_guests)
        
        # Process persons
        for person_name, start_char, end_char in entities['persons']:
            entity_id = get_or_create_entity('person', person_name)
            entity_mentions_by_segment[segment_id].append((entity_id, [(person_name, start_char, end_char)]))
            stats['persons'] += 1
            stats['mentions'] += 1
        
        # Process organizations
        for org_name, start_char, end_char in entities['organizations']:
            entity_id = get_or_create_entity('organization', org_name)
            entity_mentions_by_segment[segment_id].append((entity_id, [(org_name, start_char, end_char)]))
            stats['organizations'] += 1
            stats['mentions'] += 1
    
    # Insert all mentions
    for segment_id, entity_data in entity_mentions_by_segment.items():
        for entity_id, mentions in entity_data:
            insert_entity_mentions(segment_id, entity_id, mentions)
    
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
