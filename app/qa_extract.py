import os, re, json
from pathlib import Path
from .database import get_db_cursor, insert_qa_pairs_batch, transaction
import logging

logger = logging.getLogger("korado.qa_extract")

Q_WORDS = ("kako", "zašto", "što", "kada", "gdje", "koliko", "može li", "mogu li", "da li", "bi li")
MIN_Q = int(os.getenv("MIN_QUESTION_LEN", "10"))
MIN_A = int(os.getenv("MIN_ANSWER_LEN", "15"))
GUEST_NAME = os.getenv("GUEST_NAME", "Guest")
USE_LLM_EXTRACTION = os.getenv("USE_LLM_QA_EXTRACTION", "true").lower() == "true"

# Extraction system prompt — shared between backends
_EXTRACT_SYSTEM = (
    "Ti si precizni ekstraktor podataka. Izvlačiš parove pitanje-odgovor iz transkripata "
    "podcast razgovora na hrvatskom jeziku. Uvijek odgovaraš ISKLJUČIVO validnim JSON-om."
)

def _build_extract_prompt(text: str, guest_name: str) -> str:
    return f"""Izvuci parove pitanje-odgovor iz sljedećeg transkripta podcast razgovora.

KONTEKST: Razgovor ima VODITELJA (koji postavlja pitanja) i GOSTA {guest_name} (koji odgovara). Kad tekst ima oznake VODITELJ: i KORADO:, one govore tko što izgovara.
Cilj: pohraniti znanje i stavove gosta {guest_name} u obliku Q&A.

PRAVILA:
1. "question" mora biti pitanje koje postavlja voditelj
2. "answer" mora biti ISKLJUČIVO odgovor gosta {guest_name} — nikad odgovor voditelja
3. Odgovor mora biti potpun i razumljiv sam po sebi
4. Ne izmišljaj — koristi samo ono što piše u tekstu
5. Ako gost nije odgovorio na pitanje, NE vraćaj taj par (ne piši "nije odgovoreno")
6. "start" je broj sekundi iz oznake [123s-150s] odlomka u kojem počinje gostov odgovor
7. Ako nema jasnih parova, vrati prazan niz

TRANSKRIPT:
{text}

Vrati JSON array (bez ikakvih objašnjenja, samo JSON):
[{{"question": "...", "answer": "...", "start": 123}}, ...]

Ako nema parova: []"""


def _parse_json_pairs(raw: str, start_time: float, end_time: float) -> list:
    """Parse JSON response from LLM into QA pair dicts."""
    raw = raw.strip()
    # Find JSON array in response (some models wrap it in markdown)
    match = re.search(r'\[.*\]', raw, re.DOTALL)
    if match:
        raw = match.group(0)
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        return []
    pairs = []
    for item in items:
        if not isinstance(item, dict):
            continue
        q = str(item.get("question", "")).strip()
        a = str(item.get("answer", "")).strip()
        try:
            a_start = float(item.get("start"))
            if not (start_time - 1 <= a_start <= end_time + 1):
                a_start = start_time
        except (TypeError, ValueError):
            a_start = start_time
        if len(q) >= MIN_Q and len(a) >= MIN_A:
            pairs.append({
                "question": q,
                "answer": a,
                "q_start": start_time,
                "q_end": end_time,
                "a_start": a_start,
                "a_end": end_time,
                "speaker": GUEST_NAME,
            })
    return pairs


def _extract_with_anthropic(text: str, start_time: float, end_time: float) -> list:
    """Use Claude Haiku for high-quality JSON-structured QA extraction."""
    from . import llm
    if not os.getenv("ANTHROPIC_API_KEY"):
        return []
    guest_name = os.getenv("GUEST_NAME", "Korado")
    try:
        raw = llm.complete(_build_extract_prompt(text, guest_name), _EXTRACT_SYSTEM,
                           max_tokens=4000, effort="low")
        pairs = _parse_json_pairs(raw, start_time, end_time)
        logger.debug("Anthropic extraction: %d pairs from %d chars", len(pairs), len(text))
        return pairs
    except Exception as e:
        logger.warning("Anthropic QA extraction error: %s", e)
        return []


def is_question(t: str) -> bool:
    t = t.strip()
    if len(t) < MIN_Q: return False
    if t.endswith("?"): return True
    lower = t.lower()
    return any(lower.startswith(w) for w in Q_WORDS)

def extract_qa_with_llm(text: str, start_time: float, end_time: float) -> list:
    """Extract Q&A pairs with Claude (JSON output)."""
    return _extract_with_anthropic(text, start_time, end_time)

def extract_qa_for_episode(episode_db_id: int) -> int:
    """
    Extract Q&A pairs from segments for a given episode.
    Uses LLM-based extraction for better quality (falls back to pattern matching).
    Returns the count of Q&A pairs extracted.
    """
    try:
        with get_db_cursor() as cur:
            # Get all segments for this episode
            cur.execute("""
                SELECT start_time, end_time, COALESCE(labeled_text, text) AS text
                FROM segments
                WHERE episode_id = %s 
                ORDER BY start_time ASC
            """, (episode_db_id,))
            rows = cur.fetchall()

        if not rows:
            logger.warning(f"No segments found for episode {episode_db_id}")
            return 0

        qa_pairs = []

        # Try LLM-based extraction first (better quality)
        if USE_LLM_EXTRACTION:
            eligible = [r for r in rows if len((r['text'] or "").strip()) >= 100]
            logger.info(f"🤖 Starting LLM-based QA extraction for episode {episode_db_id}")
            logger.info(f"📊 Processing {len(eligible)} segments in batches (skipping short ones)")

            batch_size = int(os.getenv("QA_BATCH_SIZE", "10"))
            for batch_start in range(0, len(eligible), batch_size):
                batch = eligible[batch_start:batch_start + batch_size]
                # Combine batch into one text block with timestamps
                combined = "\n\n".join(
                    f"[{float(r['start_time']):.0f}s-{float(r['end_time']):.0f}s] {(r['text'] or '').strip()}"
                    for r in batch
                )
                seg_start = float(batch[0]['start_time'])
                seg_end = float(batch[-1]['end_time'])
                llm_pairs = extract_qa_with_llm(combined, seg_start, seg_end)
                qa_pairs.extend(llm_pairs)
                logger.info(f"⏳ Batch {batch_start // batch_size + 1}/{-(-len(eligible) // batch_size)}: "
                            f"{len(llm_pairs)} QA pairs (total so far: {len(qa_pairs)})")

            logger.info(f"✅ LLM extraction complete: {len(qa_pairs)} Q&A pairs from {len(eligible)} segments")
        
        # Fallback to pattern matching if LLM extraction didn't yield results
        if not qa_pairs:
            logger.info(f"Using pattern-based QA extraction for episode {episode_db_id}")
            last_q = None
            last_q_span = None

            for row in rows:
                start = float(row['start_time'])
                end = float(row['end_time'])
                text = (row['text'] or "").strip()
                
                if not text:
                    continue
                    
                if is_question(text):
                    last_q = text
                    last_q_span = (start, end)
                    continue
                    
                if last_q is not None:
                    answer = text.strip()
                    if len(answer) >= MIN_A:
                        qa_pairs.append({
                            "question": last_q,
                            "q_start": last_q_span[0],
                            "q_end": last_q_span[1],
                            "answer": answer,
                            "a_start": start,
                            "a_end": end,
                            "speaker": GUEST_NAME
                        })
                        last_q = None
                        last_q_span = None
            
            logger.info(f"Pattern matching extracted {len(qa_pairs)} Q&A pairs")

        # Insert Q&A pairs in one real transaction: delete-for-reprocessing and
        # insert commit together, so a failure can't wipe an episode's QA pairs.
        if qa_pairs:
            with transaction(dict_cursor=False) as cur:
                cur.execute("DELETE FROM qa_pairs WHERE episode_id = %s", (episode_db_id,))
                insert_qa_pairs_batch(episode_db_id, qa_pairs, cur=cur)
            
            logger.info(f"Extracted {len(qa_pairs)} Q&A pairs for episode {episode_db_id}")
        else:
            logger.info(f"No Q&A pairs found for episode {episode_db_id}")

        return len(qa_pairs)
        
    except Exception as e:
        logger.error(f"Failed to extract Q&A for episode {episode_db_id}: {e}")
        raise
