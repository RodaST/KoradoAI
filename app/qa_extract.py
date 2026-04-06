import os, re, json
from pathlib import Path
from .database import get_db_cursor, insert_qa_pairs_batch, atomic_transaction, get_connection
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

KONTEKST: Razgovor ima VODITELJA (koji postavlja pitanja) i GOSTA {guest_name} (koji odgovara).
Cilj: pohraniti znanje i stavove gosta {guest_name} u obliku Q&A.

PRAVILA:
1. "question" mora biti pitanje koje postavlja voditelj
2. "answer" mora biti ISKLJUČIVO odgovor gosta {guest_name} — nikad odgovor voditelja
3. Odgovor mora biti potpun i razumljiv sam po sebi
4. Ne izmišljaj — koristi samo ono što piše u tekstu
5. Ako nema jasnih parova, vrati prazan niz

TRANSKRIPT:
{text}

Vrati JSON array (bez ikakvih objašnjenja, samo JSON):
[{{"question": "...", "answer": "..."}}, ...]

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
        if len(q) >= MIN_Q and len(a) >= MIN_A:
            pairs.append({
                "question": q,
                "answer": a,
                "q_start": start_time,
                "q_end": end_time,
                "a_start": start_time,
                "a_end": end_time,
                "speaker": GUEST_NAME,
            })
    return pairs


def _extract_with_anthropic(text: str, start_time: float, end_time: float) -> list:
    """Use Claude Haiku for high-quality JSON-structured QA extraction."""
    import anthropic as _anthropic
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return []
    guest_name = os.getenv("GUEST_NAME", "Korado")
    try:
        client = _anthropic.Anthropic(api_key=api_key)
        msg = client.messages.create(
            model=os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001"),
            max_tokens=1024,
            system=_EXTRACT_SYSTEM,
            messages=[{"role": "user", "content": _build_extract_prompt(text, guest_name)}],
        )
        raw = msg.content[0].text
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
    """
    Extract Q&A pairs using the best available LLM backend:
    - Anthropic Claude Haiku (if ANTHROPIC_API_KEY set) — JSON output, most reliable
    - Ollama llama3.2:3b (fallback) — text parsing, good enough for local use
    Includes retry logic with exponential backoff.
    """
    # Prefer Anthropic when key is available — better JSON compliance
    if os.getenv("ANTHROPIC_API_KEY"):
        return _extract_with_anthropic(text, start_time, end_time)

    import requests
    import time

    max_retries = 3
    base_delay = 2

    guest_name = os.getenv("GUEST_NAME", "Korado")

    for attempt in range(max_retries):
        try:
            ollama_base_url = os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434")
            prompt = _build_extract_prompt(text, guest_name)

            response = requests.post(
                f"{ollama_base_url}/api/generate",
                json={
                    "model": "llama3.2:3b",
                    "prompt": prompt,
                    "stream": False,
                    "options": {
                        "temperature": 0.1,
                        "num_predict": 600,
                    },
                },
                timeout=90,
            )

            if response.status_code != 200:
                logger.warning("Ollama extraction status %s (attempt %d/%d)",
                               response.status_code, attempt + 1, max_retries)
                if attempt < max_retries - 1:
                    time.sleep(base_delay * (2 ** attempt))
                    continue
                return []

            raw = response.json().get("response", "").strip()
            if not raw or raw.upper() == "NEMA":
                return []

            # Try JSON parse first (newer Ollama models often comply)
            pairs = _parse_json_pairs(raw, start_time, end_time)
            if pairs:
                return pairs

            # Fallback: line-by-line "P:" / "O:" parsing
            qa_pairs = []
            lines = raw.split('\n')
            current_q = None
            for line in lines:
                line = line.strip()
                if line.startswith("P:"):
                    current_q = line[2:].strip()
                elif line.startswith("O:") and current_q:
                    answer = line[2:].strip()
                    if len(answer) >= MIN_A and len(current_q) >= MIN_Q:
                        qa_pairs.append({
                            "question": current_q,
                            "answer": answer,
                            "q_start": start_time,
                            "q_end": end_time,
                            "a_start": start_time,
                            "a_end": end_time,
                            "speaker": GUEST_NAME,
                        })
                    current_q = None
            return qa_pairs

        except requests.exceptions.Timeout:
            logger.warning("Ollama extraction timeout (attempt %d/%d)", attempt + 1, max_retries)
            if attempt < max_retries - 1:
                time.sleep(base_delay * (2 ** attempt))
                continue
            return []

        except Exception as e:
            logger.warning("Ollama extraction error: %s (attempt %d/%d)", e, attempt + 1, max_retries)
            if attempt < max_retries - 1:
                time.sleep(base_delay * (2 ** attempt))
                continue
            return []

    return []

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
                SELECT start_time, end_time, text 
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

        # Insert Q&A pairs in a transaction
        if qa_pairs:
            conn = get_connection()
            with atomic_transaction(conn):
                # Delete old Q&A pairs for idempotent reprocessing
                with get_db_cursor() as cur:
                    cur.execute("DELETE FROM qa_pairs WHERE episode_id = %s", (episode_db_id,))
                
                # Insert new Q&A pairs
                insert_qa_pairs_batch(episode_db_id, qa_pairs)
            
            logger.info(f"Extracted {len(qa_pairs)} Q&A pairs for episode {episode_db_id}")
        else:
            logger.info(f"No Q&A pairs found for episode {episode_db_id}")

        return len(qa_pairs)
        
    except Exception as e:
        logger.error(f"Failed to extract Q&A for episode {episode_db_id}: {e}")
        raise
