import os, json, re
from pathlib import Path
from typing import List, Dict, Tuple, Optional
import logging
import redis
import hashlib

from .text_utils import to_latin as _latin  # noqa: F401 — kept as _latin for call sites
from .evidence import Evidence
from . import kg_retrieval
from . import llm

import numpy as np
from sentence_transformers import SentenceTransformer
from openai import OpenAI
from psycopg2.extras import execute_values
from dotenv import load_dotenv
from .database import get_db_cursor, transaction

load_dotenv()

logger = logging.getLogger(__name__)

import concurrent.futures as _futures
# Shared background pool for fire-and-forget side work (follow-up suggestions)
# and parallel query expansion (HyDE + rewrites). Previously each ask() created
# a ThreadPoolExecutor and never shut it down, leaking a thread per query (F10).
# 8 workers: each request may hold up to 3 slots (hyde, rewrites, suggestions).
_BG_POOL = _futures.ThreadPoolExecutor(max_workers=8)

# Redis client for caching
redis_client = None
try:
    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    redis_client = redis.from_url(redis_url, decode_responses=True)
    logger.info("Redis caching enabled")
except Exception as e:
    logger.warning(f"Redis caching disabled: {e}")

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))

EMB_MODEL = os.getenv("EMBEDDING_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
EMB_BACKEND = os.getenv("EMBEDDINGS_BACKEND","local")  # local | openai
OPENAI_EMB_MODEL = os.getenv("OPENAI_EMBEDDING_MODEL","text-embedding-3-small")

# BGE-M3 does symmetric, instruction-free dense retrieval — prepending the
# e5-style "query:"/"passage:" prefix used by the legacy MiniLM/e5 path puts
# queries and passages in different sub-spaces and hurts recall. Disable the
# prefix for BGE models (override explicitly with EMB_USE_PREFIX).
_DEFAULT_USE_PREFIX = "false" if "bge" in EMB_MODEL.lower() else "true"
EMB_USE_PREFIX = os.getenv("EMB_USE_PREFIX", _DEFAULT_USE_PREFIX).lower() == "true"

TOP_K = int(os.getenv("TOP_K", "20"))
# Relevance gate: after MMR, keep passages within REL_DROP of the best passage
# of the same kind (QA pair / transcript chunk) and above REL_FLOOR, but never
# fewer than MIN_CONTEXT_ITEMS. Filling all 20 slots regardless padded the
# context with neighbouring topics the model then wove in (measured: 3 of 20
# passages on topic for a crypto question).
REL_DROP = float(os.getenv("REL_DROP", "0.10"))
REL_FLOOR = float(os.getenv("REL_FLOOR", "0.40"))
MIN_CONTEXT_ITEMS = int(os.getenv("MIN_CONTEXT_ITEMS", "6"))
FACT_REL_DROP = float(os.getenv("FACT_REL_DROP", "0.08"))
ON_TOPIC_SIM = float(os.getenv("ON_TOPIC_SIM", "0.55"))
MAX_CONTEXT_CHARS = int(os.getenv("MAX_CONTEXT_CHARS", "30000"))
MAX_CONTEXT_ITEMS = int(os.getenv("MAX_CONTEXT_ITEMS", "20"))
CONF_WEAK = float(os.getenv("CONF_WEAK_THRESHOLD", "0.25"))
CONF_STRONG = float(os.getenv("CONF_STRONG_THRESHOLD", "0.45"))
MIN_SIM_THRESHOLD = float(os.getenv("MIN_SIM_THRESHOLD", "0.2"))
SUMMARY_MAX_EPISODES = int(os.getenv("SUMMARY_MAX_EPISODES", "2"))
SUMMARY_SEGMENTS_PER_EPISODE = int(os.getenv("SUMMARY_SEGMENTS_PER_EPISODE", "3"))
SUMMARY_CONF_WEAK = float(os.getenv("SUMMARY_CONF_WEAK_THRESHOLD", str(max(CONF_WEAK - 0.05, 0.15))))
SUMMARY_CONF_STRONG = float(os.getenv("SUMMARY_CONF_STRONG_THRESHOLD", str(max(CONF_STRONG - 0.05, 0.3))))
SUMMARY_MMR_LAMBDA = float(os.getenv("SUMMARY_MMR_LAMBDA", "0.3"))
SUMMARY_CHRON_LIMIT = int(os.getenv("SUMMARY_CHRON_LIMIT", "25"))
DEFAULT_KORADO_ONLY = os.getenv("DEFAULT_KORADO_ONLY", "true").lower() == "true"

# Answer budget. One answer reads up to MAX_CONTEXT_ITEMS retrieved passages
# (was 3 passages / 2200 chars — about half a page out of 76 hours of talk).
REWRITE_FRESH_QUESTIONS = os.getenv("REWRITE_FRESH_QUESTIONS", "false").lower() == "true"
KNOWLEDGE_FACTS_LIMIT = int(os.getenv("KNOWLEDGE_FACTS_LIMIT", "15"))
ANSWER_MAX_TOKENS = int(os.getenv("ANSWER_MAX_TOKENS", "4000"))

ENABLE_MULTI_QUERY = os.getenv("ENABLE_MULTI_QUERY", "true").lower() == "true"
NUM_QUERY_REWRITES = int(os.getenv("NUM_QUERY_REWRITES", "2"))
MMR_LAMBDA = float(os.getenv("MMR_LAMBDA", "0.5"))

# High/Medium improvements toggles
ENABLE_HYDE = os.getenv("ENABLE_HYDE", "true").lower() == "true"
# Off by default: the cross-encoder only reorders the 20 passages MMR already
# chose, all of which reach the model, and costs ~20 s on CPU per question.
ENABLE_RERANK = os.getenv("ENABLE_RERANK", "false").lower() == "true"
ENABLE_ANSWER_VALIDATION = os.getenv("ENABLE_ANSWER_VALIDATION", "true").lower() == "true"

# Only explicit "summarise" wording is a summary request. The old list also
# caught "govori o", "stavovi o", "kako", "zašto" and every 18+ word question,
# sending real opinion questions down the summary path.
SUMMARY_INTENT_KEYWORDS = [
    "sažetak", "sazetak", "sažmi", "sazmi", "sumiraj", "ukratko", "summary", "summarize",
    "glavne teme", "o čemu je bila", "o cemu je bila", "o čemu se pričalo", "pregled epizode",
    "pregled emisije",
]
OPINION_INTENT_KEYWORDS = [
    "što misliš", "sta mislis", "što misli", "kakav je tvoj stav", "kakav je stav",
    "tvoje mišljenje", "tvoj stav", "što smatraš", "što preporučuješ", "tvoj savjet",
    "kako bi ti", "što bi ti", "kako gledaš", "kako vidiš",
]

_EMB_MODEL_CACHE: Optional[SentenceTransformer] = None

def _get_embedding_model() -> SentenceTransformer:
    """Return the shared SentenceTransformer, loading once per process."""
    global _EMB_MODEL_CACHE
    if _EMB_MODEL_CACHE is None:
        _EMB_MODEL_CACHE = SentenceTransformer(EMB_MODEL)
    return _EMB_MODEL_CACHE


def _to_pgvector_literal(vec) -> str:
    """Format a numpy array or list as a pgvector text literal: '[0.1,0.2,...]'."""
    if hasattr(vec, "tolist"):
        vec = vec.tolist()
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


def _parse_pgvector(val) -> Optional[np.ndarray]:
    """Parse a pgvector column value into a unit-normalized float32 vector.

    psycopg2 returns vector columns as the text literal '[0.1,0.2,...]' (no
    vector type registration in this codebase), but lists/arrays are also
    handled defensively. Returns None when the value is missing/empty so callers
    can fall back to re-embedding just that row.
    """
    if val is None:
        return None
    try:
        if isinstance(val, str):
            s = val.strip().strip("[]")
            if not s:
                return None
            arr = np.array([float(x) for x in s.split(",")], dtype="float32")
        elif hasattr(val, "tolist"):
            arr = np.asarray(val.tolist(), dtype="float32")
        else:
            arr = np.asarray(list(val), dtype="float32")
    except Exception:
        return None
    if arr.size == 0:
        return None
    norm = float(np.linalg.norm(arr)) + 1e-12
    return arr / norm


def _candidate_vectors(cands: List[Dict]) -> np.ndarray:
    """Return a matrix of candidate embeddings, reusing vectors already stored
    in the DB and only re-embedding rows that are missing one.

    Previously every query re-encoded all candidate texts through the
    SentenceTransformer on the hot path — a full forward pass per question even
    though qa_pairs.embedding / segment_chunks.embedding already hold those
    vectors (built with the same 'passage' prefix). Reusing them removes that
    cost and is strictly more correct for segment chunks, whose stored embedding
    is of the enriched chunk text rather than the reconstructed cand_text.
    """
    vecs: List[Optional[np.ndarray]] = []
    missing_idx: List[int] = []
    for i, c in enumerate(cands):
        v = _parse_pgvector(c.get("embedding"))
        if v is None:
            missing_idx.append(i)
            vecs.append(None)
        else:
            vecs.append(v)

    if missing_idx:
        texts = [
            f"{cands[i].get('answer','')}\n\n[Pitanje]: {cands[i].get('question','')}"
            for i in missing_idx
        ]
        embs = _embed_texts(texts, prefix="passage")
        for j, i in enumerate(missing_idx):
            vecs[i] = embs[j]
        logger.debug(
            "Candidate vectors: reused %d stored, re-embedded %d missing",
            len(cands) - len(missing_idx), len(missing_idx),
        )

    return np.vstack(vecs)

def _embed_texts(texts: List[str], prefix: str = "passage") -> np.ndarray:
    """Generate embeddings for texts using local or OpenAI backend."""
    prefixed = [f"{prefix}: {t}" for t in texts] if EMB_USE_PREFIX else list(texts)
    
    if EMB_BACKEND == "openai":
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        vecs = []
        for t in prefixed:
            resp = client.embeddings.create(model=OPENAI_EMB_MODEL, input=t)
            vecs.append(resp.data[0].embedding)
        embs = np.array(vecs, dtype="float32")
    else:
        model = _get_embedding_model()
        embs = model.encode(prefixed, batch_size=32, convert_to_numpy=True,
                          show_progress_bar=False, normalize_embeddings=True)
    
    # Normalize for cosine similarity
    norms = np.linalg.norm(embs, axis=1, keepdims=True) + 1e-12
    embs = embs / norms
    return embs

def build_index(korado_only: bool = True) -> Dict:
    """
    Incrementally embed QA pairs that don't yet have embeddings.
    Uses pgvector for efficient similarity search.
    Only processes rows where embedding IS NULL — never re-embeds existing vectors.
    """
    logger.info(f"Building index incrementally (korado_only={korado_only})")

    try:
        # Fetch only QA pairs without embeddings (incremental — never re-embeds)
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT
                    qa.id,
                    qa.episode_id,
                    qa.question,
                    qa.answer,
                    e.title,
                    e.audio_path
                FROM qa_pairs qa
                JOIN episodes e ON e.id = qa.episode_id
                WHERE qa.embedding IS NULL
                ORDER BY qa.episode_id, qa.id
            """)
            rows = cur.fetchall()

        if not rows:
            logger.info("Index already up to date — no new QA pairs to embed")
            return {"built": True, "count": 0, "reason": "already_indexed"}

        logger.info(f"Found {len(rows)} new QA pairs to embed")
        
        # Prepare texts for embedding
        texts = []
        qa_ids = []
        for row in rows:
            # Format: answer first, then question (for retrieval)
            text = f"{row['answer']}\n\n[Pitanje]: {row['question']}"
            texts.append(text)
            qa_ids.append(row['id'])
        
        # Generate embeddings
        logger.info("Generating embeddings...")
        embeddings = _embed_texts(texts, prefix="passage")
        
        # Store embeddings in database (batched via execute_values)
        logger.info("Storing embeddings in database...")
        with transaction(dict_cursor=False) as cur:
            rows_to_update = [
                (qa_id, _to_pgvector_literal(embedding))
                for qa_id, embedding in zip(qa_ids, embeddings)
            ]
            execute_values(
                cur,
                """
                UPDATE qa_pairs AS qa
                SET embedding = data.embedding::vector
                FROM (VALUES %s) AS data(id, embedding)
                WHERE qa.id = data.id
                """,
                rows_to_update,
                template="(%s, %s)",
                page_size=500,
            )
        
        logger.info(f"Successfully embedded {len(rows)} new QA pairs")
        return {"built": True, "count": len(rows), "korado_only": korado_only}
        
    except Exception as e:
        logger.error(f"Failed to build index: {e}")
        raise

def _contextual_enrich(chunk_text: str, surrounding_text: str) -> str:
    """Prepend a brief LLM-generated context summary to a chunk before embedding.

    Based on Anthropic's 'contextual retrieval' technique (2024):
    embedding (context + chunk) improves recall ~50% vs embedding chunk alone.
    Uses Claude Haiku if ANTHROPIC_API_KEY is set, otherwise returns chunk unchanged.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key or not surrounding_text:
        return chunk_text
    try:
        prompt = (
            "Ovdje je isječak iz podcast transkripta:\n\n"
            f"<document>\n{surrounding_text[:2000]}\n</document>\n\n"
            f"Isječak koji treba ugraditi:\n<chunk>\n{chunk_text}\n</chunk>\n\n"
            "Napiši 1-2 rečenice koje opisuju što Korado objašnjava u ovom isječku, "
            "koristeći kontekst cijelog dokumenta. Samo kontekst, ništa drugo."
        )
        context_summary = llm.complete(prompt, max_tokens=300, effort="low")
        return f"{context_summary}\n\n{chunk_text}"
    except Exception as e:
        logger.debug("Contextual enrichment skipped: %s", e)
        return chunk_text


def build_segment_index(
    korado_only: bool = True,
    chunk_size: int = 400,
    overlap: int = 80,
    episode_id: int | None = None,
) -> Dict:
    """Build a sliding-window embedding index over raw transcript segments.

    Writes one row per chunk into the segment_chunks table. Each chunk row
    references a representative segment for timestamp/audio context but is
    stored separately so chunk granularity is independent of segment granularity.
    Replaces an earlier scheme that wrote chunk embeddings onto segments rows
    and left ~80% of segments uncovered by vector search.

    chunk_size / overlap are in approximate word counts.
    Contextual enrichment is applied when ANTHROPIC_API_KEY is set.
    When episode_id is provided, only that episode is rebuilt; other episodes'
    chunks are left untouched. This avoids re-enriching the whole corpus on
    every per-episode ingest (which scaled linearly with corpus size).
    """
    logger.info(
        "Building segment index (korado_only=%s, chunk_size=%s, episode_id=%s)",
        korado_only, chunk_size, episode_id,
    )
    try:
        with get_db_cursor() as cur:
            if episode_id is not None:
                cur.execute("""
                    SELECT s.id, s.episode_id, COALESCE(s.labeled_text, s.text) AS text, s.start_time, s.end_time,
                           e.title, e.audio_path
                    FROM segments s
                    JOIN episodes e ON e.id = s.episode_id
                    WHERE s.episode_id = %s
                    ORDER BY s.segment_index
                """, (episode_id,))
            elif korado_only:
                cur.execute("""
                    SELECT s.id, s.episode_id, COALESCE(s.labeled_text, s.text) AS text, s.start_time, s.end_time,
                           e.title, e.audio_path
                    FROM segments s
                    JOIN episodes e ON e.id = s.episode_id
                    WHERE e.speaker_filtered = TRUE
                    ORDER BY s.episode_id, s.segment_index
                """)
            else:
                cur.execute("""
                    SELECT s.id, s.episode_id, COALESCE(s.labeled_text, s.text) AS text, s.start_time, s.end_time,
                           e.title, e.audio_path
                    FROM segments s
                    JOIN episodes e ON e.id = s.episode_id
                    ORDER BY s.episode_id, s.segment_index
                """)
            rows = cur.fetchall()

        if not rows:
            return {"built": False, "reason": "No segments in DB"}

        from collections import defaultdict
        by_ep: dict = defaultdict(list)
        for r in rows:
            by_ep[r["episode_id"]].append(r)

        chunks_per_ep: Dict[int, List[Dict]] = {}
        texts_to_embed: List[str] = []

        for ep_id, segs in by_ep.items():
            # Map each word to its source segment so a chunk's representative
            # segment (timestamp deep-link) is exact. The previous
            # full_text.find() scan was O(n²) per chunk and picked a wrong
            # segment whenever the same phrase appeared twice in an episode.
            words: List[str] = []
            word_seg: List[int] = []
            for si, s in enumerate(segs):
                seg_words = (s["text"] or "").split()
                words.extend(seg_words)
                word_seg.extend([si] * len(seg_words))
            full_text = " ".join(words)
            ep_chunks: List[Dict] = []
            for i in range(0, max(1, len(words) - chunk_size + 1), chunk_size - overlap):
                chunk_words = words[i : i + chunk_size]
                chunk = " ".join(chunk_words)
                if len(chunk) < 40:
                    continue
                rep_seg = segs[word_seg[i]] if word_seg else segs[0]
                enriched = _contextual_enrich(chunk, full_text[:3000])
                note = enriched[: -len(chunk)].strip() if enriched.endswith(chunk) else ""
                # The context note helps retrieval (it goes into the embedding)
                # but is a model's summary, so the answer model sees only the
                # transcript: `text` is the chunk, the note is kept apart.
                ep_chunks.append({
                    "segment_id": rep_seg["id"],
                    "text": chunk,
                    "context_note": note or None,
                    "start_time": rep_seg["start_time"],
                })
                texts_to_embed.append(enriched)
            chunks_per_ep[ep_id] = ep_chunks

        if not texts_to_embed:
            return {"built": False, "reason": "No chunks produced"}

        logger.info("Embedding %d segment chunks...", len(texts_to_embed))
        embeddings = _embed_texts(texts_to_embed, prefix="passage")

        emb_iter = iter(embeddings)
        # One real transaction: the DELETE and INSERT land atomically, so a
        # crash mid-rebuild can no longer leave an episode without chunks.
        with transaction(dict_cursor=False) as cur:
            ep_ids = list(chunks_per_ep.keys())
            if ep_ids:
                cur.execute(
                    "DELETE FROM segment_chunks WHERE episode_id = ANY(%s)",
                    (ep_ids,),
                )
            rows_to_insert = []
            for ep_id, ep_chunks in chunks_per_ep.items():
                for idx, c in enumerate(ep_chunks):
                    emb = next(emb_iter)
                    rows_to_insert.append((
                        ep_id,
                        c["segment_id"],
                        idx,
                        c["text"],
                        c["context_note"],
                        c["start_time"],
                        _to_pgvector_literal(emb),
                    ))
            if rows_to_insert:
                execute_values(
                    cur,
                    """
                    INSERT INTO segment_chunks
                        (episode_id, segment_id, chunk_index, text, context_note, start_time, embedding)
                    VALUES %s
                    """,
                    rows_to_insert,
                    template="(%s, %s, %s, %s, %s, %s, %s::vector)",
                    page_size=500,
                )

        logger.info("Segment index built: %d chunks across %d episodes", len(texts_to_embed), len(by_ep))
        return {"built": True, "chunks": len(texts_to_embed), "episodes": len(by_ep)}
    except Exception as e:
        logger.error("Failed to build segment index: %s", e)
        raise


def _seconds_to_hhmmss(s: float) -> str:
    s = int(s); h = s // 3600; m = (s % 3600) // 60; ss = s % 60
    return f"{h:02d}:{m:02d}:{ss:02d}"

def _ts_link(url: str, start_sec: float) -> str:
    s = int(start_sec); sep = "&" if "?" in url else "?"
    return f"{url}{sep}t={s}s"

def _rewrite_queries(base_q: str, conversation_context: str = "") -> List[str]:
    """Return [primary, *variants]. With a conversation, the primary query is
    the follow-up rewritten as a standalone question ("a zašto?" → "Zašto
    Korado misli da …"), so retrieval searches for the right thing."""
    if not ENABLE_MULTI_QUERY or NUM_QUERY_REWRITES <= 0:
        return [base_q]
    if conversation_context:
        prompt = (
            f"Dosadašnji razgovor:\n{conversation_context[-3000:]}\n\n"
            f"Zadnje pitanje korisnika: {base_q}\n\n"
            "Napiši zadnje pitanje kao samostalno pitanje (razumljivo bez razgovora) u prvom retku, "
            f"zatim još {NUM_QUERY_REWRITES} preformulacije u zasebnim retcima. Samo pitanja, bez numeracije."
        )
    else:
        prompt = (
            f"Preformuliraj upit na hrvatskom u {NUM_QUERY_REWRITES} varijante koje bi mogle bolje dohvatiti "
            "relevantne dijelove razgovora iz podcasta, zadržavajući isto značenje. "
            "Vrati samo varijante, svaku u zasebnom retku, bez numeracije.\n\n"
            f"Upit: {base_q}"
        )
    try:
        text = llm.complete(prompt, max_tokens=1200, effort="low")
        variants = [l.strip("-•*0123456789.) ").strip() for l in text.splitlines() if l.strip()]
        variants = [v for v in variants if len(v) > 3]
        if conversation_context:
            return variants[: NUM_QUERY_REWRITES + 1] or [base_q]
        return [base_q] + variants[:NUM_QUERY_REWRITES]
    except Exception:
        return [base_q]


def _expand_query_with_hyde(question: str) -> str:
    """HyDE was only ever wired to Ollama and was a no-op on Claude; retired.
    Multi-query rewrites cover the same recall gap."""
    return question

def _mmr_select(query_vec, cand_vecs, top_k, lambda_=0.5):
    cand_idx = list(range(len(cand_vecs)))
    selected = []
    if not cand_idx: return selected
    sims = cand_vecs @ query_vec
    first = int(np.argmax(sims))
    selected.append(first)
    cand_idx.remove(first)
    while len(selected) < min(top_k, len(cand_vecs)) and cand_idx:
        mmr_scores = []
        for i in cand_idx:
            rel = sims[i]
            div = max([float(cand_vecs[i] @ cand_vecs[j]) for j in selected]) if selected else 0.0
            mmr_scores.append(lambda_ * rel - (1 - lambda_) * div)
        pick = cand_idx[int(np.argmax(mmr_scores))]
        selected.append(pick)
        cand_idx.remove(pick)
    return selected


def _to_public_url(audio_path: str) -> str:
    """Local mp3 served under /data/audio — only if the file still exists
    (78 of 122 were deleted after transcription; those links were 404s)."""
    if not audio_path or not audio_path.startswith("/app/data/"):
        return ""
    if not Path(audio_path).exists():
        return ""
    return audio_path.replace("/app/data/", "/data/")


def _classify_query_intent(question: str) -> str:
    """summary | opinion | factual. Only `summary` changes the pipeline; the
    other labels go to query traces for analysis."""
    normalized = (question or "").strip().lower()
    if any(k in normalized for k in SUMMARY_INTENT_KEYWORDS):
        return "summary"
    if any(k in normalized for k in OPINION_INTENT_KEYWORDS):
        return "opinion"
    return "factual"


# Match date fragments like "14-04-2026" or "14.04.2026" or "14/04/2026"
_EPISODE_DATE_PATTERN = re.compile(
    r"\b(\d{1,2})\s*[-./]\s*(\d{1,2})\s*[-./]\s*(\d{2,4})\b"
)


def _extract_episode_date(question: str) -> Optional[str]:
    """Return 'D-M-YYYY' if the question names an episode by its date."""
    if not question:
        return None
    m = _EPISODE_DATE_PATTERN.search(question)
    if not m:
        return None
    day, month, year = m.group(1), m.group(2), m.group(3)
    if len(year) == 2:
        year = "20" + year
    return f"{day}-{month}-{year}"


def _resolve_date_hint(date_str: str) -> Optional[str]:
    """Episode id for a 'D-M-YYYY' date, by air date (titles are inconsistent:
    'Explora 3-2-2026-', 'Explora 03-02-2026-')."""
    try:
        from datetime import date as _d
        d, m, y = (int(x) for x in date_str.split("-"))
        with get_db_cursor() as cur:
            cur.execute("SELECT id FROM episodes WHERE air_date = %s AND status = 'completed' "
                        "ORDER BY id LIMIT 1", (_d(y, m, d),))
            row = cur.fetchone()
            return str(row["id"]) if row else None
    except Exception:
        return None


def _latest_episode_id() -> Optional[str]:
    try:
        with get_db_cursor() as cur:
            cur.execute("SELECT id FROM episodes WHERE status = 'completed' AND air_date IS NOT NULL "
                        "ORDER BY air_date DESC LIMIT 1")
            row = cur.fetchone()
            return str(row["id"]) if row else None
    except Exception:
        return None


def _extract_episode_hint(question: str) -> Optional[str]:
    """Episode named in the question: by date, or "zadnja emisija".

    Numbers ("epizoda 5", "#5") are deliberately NOT used: they were read as the
    database id, which has nothing to do with broadcast order (id 1 aired
    30. 12. 2025), so "sažmi epizodu 5" summarised an arbitrary episode."""
    if not question:
        return None
    d = _extract_episode_date(question)
    if d:
        return _resolve_date_hint(d)
    from .periods import parse_period
    p = parse_period(question)
    if p and p[0] == "latest":
        return _latest_episode_id()
    return None


def _log_low_quality(question: str, intent: str, reason: str, scores: List[float], meta: Optional[Dict] = None):
    payload = {
        "question": question,
        "intent": intent,
        "reason": reason,
        "scores": [round(float(s), 3) for s in (scores or [])],
        "meta": meta or {},
    }
    try:
        logger.warning("low_quality_rag %s", json.dumps(payload, ensure_ascii=False))
    except Exception:
        logger.warning("low_quality_rag %s", payload)


def _relevance_gate(selected_info: List[Dict]) -> List[Dict]:
    """Drop passages far below the best of their kind (QA pairs and transcript
    chunks have different similarity scales), keep at least MIN_CONTEXT_ITEMS."""
    if len(selected_info) <= MIN_CONTEXT_ITEMS:
        return selected_info
    best: Dict[str, float] = {}
    for info in selected_info:
        src = info["cand"].get("_source", "qa")
        best[src] = max(best.get(src, -1.0), info["sim"])
    keep = [i for i in selected_info
            if i["sim"] >= max(REL_FLOOR, best[i["cand"].get("_source", "qa")] - REL_DROP)]
    if len(keep) < MIN_CONTEXT_ITEMS:
        rest = sorted((i for i in selected_info if i not in keep), key=lambda i: i["sim"], reverse=True)
        keep += rest[: MIN_CONTEXT_ITEMS - len(keep)]
    order = {id(i): n for n, i in enumerate(selected_info)}
    return sorted(keep, key=lambda i: order[id(i)])


def _build_factual_context(
    question: str,
    candidates: List[Dict],
    cand_vecs: np.ndarray,
    query_vec: np.ndarray,
) -> Tuple[List[Dict], List[float], List[Dict], str, float]:
    if cand_vecs.size == 0 or not candidates:
        return [], [], [], "", 0.0

    sel_indices = _mmr_select(query_vec, cand_vecs, TOP_K, lambda_=MMR_LAMBDA)
    if not sel_indices:
        sel_indices = list(range(min(TOP_K, len(cand_vecs))))

    selected_info = []
    for idx in sel_indices:
        cand = dict(candidates[idx])
        sim = float(cand_vecs[idx] @ query_vec)
        selected_info.append({"cand": cand, "idx": idx, "sim": sim})

    if selected_info:
        try:
            reranked = _rerank_candidates(question, [info["cand"] for info in selected_info], top_k=TOP_K)
            if not reranked:
                # Hard cutoff triggered — all candidates irrelevant, return nothing
                return [], [], [], "", 0.0
            if reranked:
                # Key by (source, id): qa_pairs and segment_chunks IDs both start
                # at 1, so a bare-id map collides a QA with a segment of the same id.
                def _ck(c):
                    return (c.get("_source", "qa"), c.get("id"))
                info_map = {_ck(info["cand"]): info for info in selected_info}
                ordered = []
                seen = set()
                for cand in reranked:
                    info = info_map.get(_ck(cand))
                    if info:
                        info["cand"] = cand
                        ordered.append(info)
                        seen.add(_ck(cand))
                # Append any items that were not included in reranked result to preserve coverage
                for info in selected_info:
                    if _ck(info["cand"]) not in seen:
                        ordered.append(info)
                if ordered:
                    selected_info = ordered
        except Exception:
            pass

    selected_info = _relevance_gate(selected_info)

    picked: List[Dict] = []
    sims: List[float] = []
    ctx_parts: List[str] = []
    seen_episodes: Dict[str, Evidence] = {}  # episode -> best Evidence for citation

    for rank, info in enumerate(selected_info, start=1):
        cand = info["cand"]
        sim = float(info["sim"])
        sims.append(sim)
        picked.append(cand)

        ev = Evidence.from_candidate(cand, similarity=sim)

        if rank <= MAX_CONTEXT_ITEMS:
            ctx_parts.append(ev.to_context_block(rank))
            # Deduplicate citations: keep the highest-sim evidence per episode
            key = str(ev.episode_id or ev.audio_path)
            prev = seen_episodes.get(key)
            if prev is None or ev.similarity > prev.similarity:
                seen_episodes[key] = ev

    # Build ranked citation list (one per unique episode, sorted by score)
    ranked_ev = sorted(seen_episodes.values(), key=lambda e: e.similarity, reverse=True)
    md_cites = [
        ev.to_citation(i, ev.public_url() or _to_public_url(ev.audio_path))
        for i, ev in enumerate(ranked_ev, start=1)
    ]

    # Whole blocks only: slicing the joined string cut the last passage mid-way.
    kept, total = [], 0
    for part in ctx_parts:
        if total + len(part) > MAX_CONTEXT_CHARS and kept:
            break
        kept.append(part)
        total += len(part) + 2
    context = "\n\n".join(kept)
    top_sim = max(sims) if sims else 0.0
    return picked, sims, md_cites, context, top_sim


def _build_summary_context(
    candidates: List[Dict],
    cand_vecs: np.ndarray,
    query_vec: np.ndarray,
) -> Tuple[List[Dict], List[float], List[Dict], str, float]:
    if cand_vecs.size == 0 or not candidates:
        return [], [], [], "", 0.0

    grouped: Dict[str, Dict] = {}
    for idx, cand_row in enumerate(candidates):
        cand = dict(cand_row)
        simil = float(cand_vecs[idx] @ query_vec)
        episode_id = str(cand.get("episode_id", f"qa:{cand.get('id')}"))
        entry = grouped.setdefault(
            episode_id,
            {
                "title": cand.get("title", "Nepoznata epizoda"),
                "audio_path": cand.get("audio_path", ""),
                "indices": [],
                "sims": [],
                "vec_sum": np.zeros_like(query_vec),
                "items": [],
            },
        )
        entry["indices"].append(idx)
        entry["sims"].append(simil)
        entry["vec_sum"] += cand_vecs[idx]
        entry["items"].append({"idx": idx, "sim": simil, "cand": cand})

    episode_ids = list(grouped.keys())
    if not episode_ids:
        return [], [], [], "", 0.0

    episode_vecs = []
    for eid in episode_ids:
        entry = grouped[eid]
        avg_vec = entry["vec_sum"] / max(len(entry["indices"]), 1)
        norm = np.linalg.norm(avg_vec) + 1e-12
        entry["avg_vec"] = avg_vec / norm
        entry["best_sim"] = max(entry["sims"], default=0.0)
        episode_vecs.append(entry["avg_vec"])

    episode_vecs = np.vstack(episode_vecs) if episode_vecs else np.empty((0, len(query_vec)))
    sel_eps = _mmr_select(query_vec, episode_vecs, SUMMARY_MAX_EPISODES, lambda_=SUMMARY_MMR_LAMBDA)
    if not sel_eps:
        sel_eps = list(range(min(SUMMARY_MAX_EPISODES, len(episode_ids))))

    picked: List[Dict] = []
    sims: List[float] = []
    md_cites: List[Dict] = []
    ctx_parts: List[str] = []
    best_sim = 0.0

    for rank, ep_idx in enumerate(sel_eps, start=1):
        eid = episode_ids[ep_idx]
        entry = grouped[eid]
        items = sorted(entry["items"], key=lambda x: x["sim"], reverse=True)
        selected_items = items[:SUMMARY_SEGMENTS_PER_EPISODE]
        selected_items.sort(key=lambda x: x["cand"].get("id", 0))

        summary_lines = []
        episode_best = 0.0
        for item in selected_items:
            answer = (item["cand"].get("answer", "") or "").strip()
            question_text = (item["cand"].get("question", "") or "").strip()
            if answer:
                if question_text:
                    summary_lines.append(f"- {question_text} → {answer}")
                else:
                    summary_lines.append(f"- {answer}")
            sims.append(item["sim"])
            episode_best = max(episode_best, item["sim"])
            picked.append(item["cand"])

        best_sim = max(best_sim, episode_best)
        md_cites.append({
            "rank": rank,
            "title": entry["title"],
            "url": _to_public_url(entry.get("audio_path", "")),
            "score": float(episode_best),
        })

        block = f"[EPIZODA {rank}] {entry['title']}\n" + "\n".join(summary_lines)
        ctx_parts.append(block)

    context = ("\n\n".join(ctx_parts))[:MAX_CONTEXT_CHARS]
    return picked, sims, md_cites, context, best_sim

# --- Re-ranking (cross-encoder) ---
_reranker = None

def _get_reranker():
    global _reranker
    if _reranker is None:
        from sentence_transformers import CrossEncoder
        # Use multilingual re-ranker — the English-only ms-marco model hurts Croatian retrieval
        model_name = os.getenv("RERANK_MODEL", "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1")
        _reranker = CrossEncoder(model_name)
        logger.info("Loaded re-ranker: %s", model_name)
    return _reranker

RERANK_MIN_SCORE = float(os.getenv("RERANK_MIN_SCORE", "-2.0"))
RERANK_HARD_CUTOFF = float(os.getenv("RERANK_HARD_CUTOFF", "-4.0"))

def _rerank_candidates(question: str, candidates: List[Dict], top_k: int = 5) -> List[Dict]:
    if (not ENABLE_RERANK) or (not candidates):
        return candidates[:top_k]
    try:
        reranker = _get_reranker()
        pairs = []
        for cand in candidates:
            doc_text = f"{cand.get('question','')} {cand.get('answer','')}"
            pairs.append([question, doc_text])

        scores = reranker.predict(pairs)
        for i, cand in enumerate(candidates):
            cand["rerank_score"] = float(scores[i])
            cand["original_rank"] = i + 1

        reranked = sorted(candidates, key=lambda x: x.get("rerank_score", -1e9), reverse=True)

        # Log scores for tuning
        for c in reranked:
            logger.info("Rerank score=%.3f ep=%s q=%.60s", c["rerank_score"], c.get("episode_id"), c.get("question", ""))

        best_score = reranked[0].get("rerank_score", -1e9) if reranked else -1e9

        # If even the best candidate is clearly irrelevant, return nothing — let FAST_FAIL handle it
        if best_score < RERANK_HARD_CUTOFF:
            logger.info("Reranker: best score %.3f below hard cutoff %.1f — returning no candidates", best_score, RERANK_HARD_CUTOFF)
            return []

        # Filter out candidates below soft minimum score, keep at least 1
        above = [c for c in reranked if c.get("rerank_score", -1e9) >= RERANK_MIN_SCORE]
        filtered = above[:top_k] if above else reranked[:1]
        logger.info("Reranker kept %d/%d candidates (min_score=%.1f)", len(filtered), len(reranked), RERANK_MIN_SCORE)
        return filtered
    except Exception as e:
        logger.warning("Re-ranking failed (%s). Falling back to original ranking.", e)
        return candidates[:top_k]

# --- Answer validation (lightweight, fast) ---
_DISCLAIMER_MARKERS = (
    "smatram", "vjerujem", "vjerujem da", "moja interpretacija",
    "moje tumačenje", "zaključujem", "pretpostavljam", "moj dojam",
    "moja procjena", "po mom mišljenju", "po mojem mišljenju",
    "moj stav", "na temelju mog", "iz mog iskustva", "moja ekstrapolacija",
)


def _has_disclaimer(sentence_lc: str) -> bool:
    return any(m in sentence_lc for m in _DISCLAIMER_MARKERS)


def _validate_answer(answer: str, picked_sources: List[Dict], answer_mode: str = "grounded") -> Dict:
    """Heuristic validation: checks token overlap between answer sentences and sources.

    Adds mode-aware enforcement for extrapolated answers:
      * grounded     — same as before; ratio thresholds drive label
      * extrapolated — unsupported sentences are tolerated ONLY if they contain
                       disclaimer markers ("smatram", "vjerujem", ...). Naked
                       (unsupported AND undisclaimed) sentences degrade the label.
      * socratic     — skipped (no factual claims to validate)
    """
    if answer_mode == "socratic":
        return {"support_ratio": None, "validation": None, "mode_compliant": True}

    if (not ENABLE_ANSWER_VALIDATION) or (not answer):
        return {"support_ratio": None, "validation": None, "mode_compliant": True}

    try:
        src_text = " ".join(
            [f"{s.get('question','')} {s.get('answer','')}" for s in (picked_sources or [])[:5]]
        ).lower()

        sentences = [s.strip() for s in re.split(r"[\.!?]", answer) if len(s.strip()) >= 20]
        if not sentences:
            return {"support_ratio": None, "validation": None, "mode_compliant": True}

        supported = 0
        disclaimed_unsupported = 0
        naked_unsupported = 0
        for sent in sentences:
            sent_lc = sent.lower()
            tokens = [t for t in re.findall(r"[0-9A-Za-zÀ-ž]{4,}", sent_lc) if len(t) >= 4]
            if not tokens:
                continue
            is_supported = False
            if src_text:
                hits = sum(1 for t in set(tokens) if t in src_text)
                if hits >= max(2, int(0.25 * len(set(tokens)))):
                    is_supported = True
            if is_supported:
                supported += 1
            elif _has_disclaimer(sent_lc):
                disclaimed_unsupported += 1
            else:
                naked_unsupported += 1

        n = max(1, len(sentences))
        ratio = supported / n
        naked_ratio = naked_unsupported / n

        if answer_mode == "extrapolated":
            mode_compliant = naked_ratio <= 0.25
            if mode_compliant:
                label = "utemeljeno (ekstrapolacija)" if (supported + disclaimed_unsupported) / n >= 0.7 else "slabo utemeljeno (ekstrapolacija)"
            else:
                label = "neutemeljeno (ekstrapolacija bez markera)"
            return {
                "support_ratio": round(ratio, 3),
                "naked_unsupported_ratio": round(naked_ratio, 3),
                "validation": label,
                "mode_compliant": mode_compliant,
            }

        if not picked_sources:
            return {"support_ratio": None, "validation": None, "mode_compliant": True}

        if ratio >= 0.66:
            label = "utemeljeno"
        elif ratio >= 0.33:
            label = "slabo utemeljeno"
        else:
            label = "neutemeljeno"
        return {
            "support_ratio": round(ratio, 3),
            "validation": label,
            "mode_compliant": True,
        }
    except Exception:
        return {"support_ratio": None, "validation": None, "mode_compliant": True}

def _generate(system, user, use_sft=False, max_tokens=1024, token_callback=None, cache_prefix=None):
    """Generate the final answer (streams to token_callback when given). See app/llm.py.
    Raises llm.LLMFailure on API errors."""
    cb = (lambda t: token_callback(_latin(t))) if token_callback else None
    return _latin(llm.generate(system, user, max_tokens=max_tokens,
                               token_callback=cb, cache_prefix=cache_prefix))

def _generate_stream(system, user, use_sft=False, max_tokens=1024):
    """Stream answer tokens (text only)."""
    try:
        for tok in llm.stream(user, system, max_tokens=max_tokens,
                              effort=os.getenv("ANSWER_EFFORT", "low")):
            yield _latin(tok)
    except Exception as e:
        logger.error("Streaming error: %s", e)
        yield "Greška pri generiranju odgovora. Pokušaj ponovno za minutu."

_FOLD_TABLE = str.maketrans("čćžšđ", "cczsd")
# Must match the expressions of the GIN indexes in migration 0011 exactly.
_QA_FTS = "to_tsvector('simple', translate(lower(qa.question || ' ' || qa.answer), 'čćžšđ', 'cczsd'))"
_SC_FTS = "to_tsvector('simple', translate(lower(sc.text), 'čćžšđ', 'cczsd'))"
# Extraction leftovers like "Nije direktno odgovoren u transkriptu…" are not answers.
_QA_NOT_JUNK = r"qa.answer !~* '^\s*(nije (direktno |jasno |izravno )?odgovor|nema (jasnog |izravnog )?odgovor|odgovor nije)'"

_KW_STOP = set("""
sto sta što šta kako zasto zašto koji koja koje kojeg kojem kojoj kada kad gdje koliko
je li da ne se su sam si smo ste bi bih bio bila bilo biti ima imas imam nema
mi ti on ona ono oni one me te ga mu joj nam vam ih
to ta taj tog tom toj ovo ova ovaj ove ovog ovom ono onaj tome toga tim
od do za na u o s sa iz po pri kod nad pod uz kroz prema bez oko izmedu
ali ili pa a i te jer ako dok kao vec jos samo bas
korado korada koradu koradom korlevic explora explori explore emisija emisiji emisije
kaze kazes kazao rekao rekla rece reci govorio govori govoris pricao prica pricas spominjao
misli mislis mislite misljenje smatras smatra stav stavovi stavu tvoj tvoja tvoje tvom tvome njegov
mozes moze mogu treba trebam trebao zelim zanima molim objasni opisi
opcenito uopce nesto nekako jako vrlo puno vise manje sve svi sva svoj svoje
napraviti napravi napravio napravila uraditi uciniti dobiti imati ici doci znati znas zna
kazati vidjeti vidis misliti najbolji najbolja najbolje bolje bolji dobar dobra dobro novi nova novo
veliki velika malo mali danas sada uvijek nikad zapravo stvar stvari nacin nacinu primjer dali jeli jel
""".split())


def _query_stems(question: str) -> List[str]:
    """Meaningful words of the question, diacritics folded, cut to a crude
    stem (Croatian inflects endings): "kriptovalutama" → kriptovaluta,
    "djecu" → djec, "Kini" → kin."""
    words = re.findall(r"[a-z0-9]+", (question or "").lower().translate(_FOLD_TABLE))
    stems: List[str] = []
    for w in words:
        if len(w) < 3 or w in _KW_STOP or w.isdigit():
            continue
        if len(w) >= 5:
            stem = w[: max(4, len(w) - 2)]
        elif len(w) == 4:
            stem = w[:3]
        else:
            stem = w
        if stem not in stems:
            stems.append(stem)
    return stems[:8]


def _keyword_tsquery(question: str) -> Optional[str]:
    """OR-query of the question's stems as prefixes. The old plainto_tsquery
    ANDed every word incl. "sto"/"korado", so 9 of 135 real questions matched
    anything."""
    stems = _query_stems(question)
    return " | ".join(f"{t}:*" for t in stems) if stems else None


def _mentions(text: str, stems: List[str]) -> bool:
    folded = (text or "").lower().translate(_FOLD_TABLE)
    return any(re.search(r"\b" + re.escape(s), folded) for s in stems)


def _date_clause(date_range) -> Tuple[str, tuple]:
    if not date_range:
        return "", ()
    return " AND e.air_date BETWEEN %s AND %s", (date_range[0], date_range[1])


def _order_by_distance(col: str, filtered: bool) -> str:
    # With a WHERE filter, pgvector 0.5's HNSW scan returns its ~40 nearest rows
    # and THEN filters, so a date-limited search could come back nearly empty.
    # "+ 0" stops the planner from using the index; an exact scan over a few
    # thousand rows takes milliseconds.
    return f"({col} <=> %s::vector) + 0" if filtered else f"{col} <=> %s::vector"


def _segment_vector_search(q_vec, top_k: int, korado_only: bool = True,
                           date_range=None, episode_ids=None) -> List[Dict]:
    """Transcript chunks nearest to the query. `korado_only` is accepted for
    compatibility; there is no per-speaker filtering at chunk level (all
    episodes have speaker_filtered=TRUE, which only means "ingested")."""
    dsql, dparams = _date_clause(date_range)
    esql, eparams = ("", ())
    if episode_ids:
        esql, eparams = " AND sc.episode_id = ANY(%s)", (list(episode_ids),)
    filtered = bool(dsql or esql)
    qv = q_vec.tolist()
    try:
        with get_db_cursor() as cur:
            cur.execute(f"""
                SELECT sc.id, sc.episode_id, sc.text AS answer, '' AS question,
                       sc.embedding, e.title, e.audio_path, e.audio_url, e.air_date,
                       sc.start_time, 1 - (sc.embedding <=> %s::vector) AS similarity
                FROM segment_chunks sc
                JOIN episodes e ON e.id = sc.episode_id
                WHERE sc.embedding IS NOT NULL{dsql}{esql}
                ORDER BY {_order_by_distance('sc.embedding', filtered)}
                LIMIT %s
            """, (qv, *dparams, *eparams, qv, top_k))
            return [dict(r, _source="segment") for r in cur.fetchall()]
    except Exception as e:
        logger.warning("Segment vector search failed: %s", e)
        return []


def _qa_vector_search(q_vec, top_k: int, date_range=None, episode_ids=None) -> List[Dict]:
    dsql, dparams = _date_clause(date_range)
    esql, eparams = ("", ())
    if episode_ids:
        esql, eparams = " AND qa.episode_id = ANY(%s)", (list(episode_ids),)
    filtered = bool(dsql or esql)
    qv = q_vec.tolist()
    with get_db_cursor() as cur:
        cur.execute(f"""
            SELECT qa.id, qa.episode_id, qa.question, qa.answer, qa.embedding,
                   e.title, e.audio_path, e.audio_url, e.air_date, qa.start_time,
                   1 - (qa.embedding <=> %s::vector) AS similarity
            FROM qa_pairs qa
            JOIN episodes e ON e.id = qa.episode_id
            WHERE qa.embedding IS NOT NULL AND {_QA_NOT_JUNK}{dsql}{esql}
            ORDER BY {_order_by_distance('qa.embedding', filtered)}
            LIMIT %s
        """, (qv, *dparams, *eparams, qv, top_k))
        return [dict(r, _source="qa") for r in cur.fetchall()]


def _keyword_search(question: str, top_k: int, date_range=None) -> Tuple[List[Dict], List[Dict]]:
    """Keyword hits in QA pairs and in transcript chunks, best first."""
    tsq = _keyword_tsquery(question)
    if not tsq:
        return [], []
    dsql, dparams = _date_clause(date_range)
    qa_rows, sc_rows = [], []
    try:
        with get_db_cursor() as cur:
            cur.execute(f"""
                SELECT qa.id, qa.episode_id, qa.question, qa.answer, qa.embedding,
                       e.title, e.audio_path, e.audio_url, e.air_date, qa.start_time,
                       ts_rank_cd({_QA_FTS}, to_tsquery('simple', %s)) AS rank
                FROM qa_pairs qa
                JOIN episodes e ON e.id = qa.episode_id
                WHERE {_QA_FTS} @@ to_tsquery('simple', %s) AND {_QA_NOT_JUNK}{dsql}
                ORDER BY rank DESC
                LIMIT %s
            """, (tsq, tsq, *dparams, top_k))
            qa_rows = [dict(r, _source="qa") for r in cur.fetchall()]
            cur.execute(f"""
                SELECT sc.id, sc.episode_id, '' AS question, sc.text AS answer, sc.embedding,
                       e.title, e.audio_path, e.audio_url, e.air_date, sc.start_time,
                       ts_rank_cd({_SC_FTS}, to_tsquery('simple', %s)) AS rank
                FROM segment_chunks sc
                JOIN episodes e ON e.id = sc.episode_id
                WHERE {_SC_FTS} @@ to_tsquery('simple', %s){dsql}
                ORDER BY rank DESC
                LIMIT %s
            """, (tsq, tsq, *dparams, top_k))
            sc_rows = [dict(r, _source="segment") for r in cur.fetchall()]
    except Exception as e:
        logger.warning("Keyword search failed: %s", e)
    return qa_rows, sc_rows


def _hybrid_search(question: str, q_vec, top_k: int, korado_only: bool = True,
                   date_range=None, episode_ids=None):
    """QA-pair vectors + transcript-chunk vectors + keyword hits, fused with
    Reciprocal Rank Fusion: score = Σ w / (60 + rank).

    The lists are weighted equally (keyword half). Earlier weights (0.55 QA,
    0.25 chunks) meant chunk rank 1 scored below QA rank 40, so transcript
    text never reached the answer (measured 18. 11. 2026: 0 of 40)."""
    qa_vec = _qa_vector_search(q_vec, top_k, date_range, episode_ids)
    seg_vec = _segment_vector_search(q_vec, top_k, korado_only, date_range, episode_ids)
    kw_qa, kw_seg = ([], []) if episode_ids else _keyword_search(question, top_k // 2, date_range)

    def _rid(r):
        return (r.get("_source", "qa"), r["id"])

    k = 60
    scores: Dict[tuple, float] = {}
    rows: Dict[tuple, Dict] = {}
    for lst, w in ((qa_vec, 1.0), (seg_vec, 1.0), (kw_qa, 0.5), (kw_seg, 0.5)):
        for rank, r in enumerate(lst, start=1):
            rid = _rid(r)
            scores[rid] = scores.get(rid, 0.0) + w / (k + rank)
            rows.setdefault(rid, r)
    merged = sorted(rows.values(), key=lambda r: scores[_rid(r)], reverse=True)
    logger.debug("Hybrid search: %d qa + %d seg + %d/%d kw = %d", len(qa_vec), len(seg_vec),
                 len(kw_qa), len(kw_seg), len(merged))
    return merged[:top_k]


def _fetch_segments_chronological(episode_id: int, limit: int, korado_only: bool) -> list:
    """Fetch segments ordered by start_time for summary queries."""
    try:
        with get_db_cursor() as cur:
            if korado_only:
                cur.execute("""
                    SELECT s.id, s.episode_id, s.start_time, s.end_time, s.text,
                           e.title, e.audio_path
                    FROM segments s
                    JOIN episodes e ON e.id = s.episode_id
                    WHERE s.episode_id = %s AND e.speaker_filtered = TRUE
                    ORDER BY s.start_time ASC LIMIT %s
                """, (episode_id, limit))
            else:
                cur.execute("""
                    SELECT s.id, s.episode_id, s.start_time, s.end_time, s.text,
                           e.title, e.audio_path
                    FROM segments s
                    JOIN episodes e ON e.id = s.episode_id
                    WHERE s.episode_id = %s
                    ORDER BY s.start_time ASC LIMIT %s
                """, (episode_id, limit))
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.warning("Chronological segment fetch failed: %s", e)
        return []


def _build_chronological_summary_context(segments: list, episode_title: str, audio_path: str):
    """Build context from chronologically ordered segments for summary queries."""
    ctx_lines = []
    total_chars = 0
    picked = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        line = f"[{_seconds_to_hhmmss(seg['start_time'])}] {text}"
        if total_chars + len(line) > MAX_CONTEXT_CHARS:
            break
        ctx_lines.append(line)
        total_chars += len(line) + 1
        picked.append(seg)
    context = f"[EPIZODA] {episode_title}\n" + "\n".join(ctx_lines)
    md_cites = [{"rank": 1, "title": episode_title, "url": _to_public_url(audio_path), "score": 1.0}]
    return picked, [1.0] * len(picked), md_cites, context, 1.0


def _generate_suggestions(question: str, answer: str) -> list:
    """3 follow-up questions. `answer` may be the answer or the retrieved
    passages (ask() runs this in parallel with generation)."""
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return []
    try:
        raw = llm.complete(
            "Korisnik je postavio pitanje o podcastu Explora. Na temelju pitanja i izvora predloži točno 3 "
            "kratka pitanja za nastavak razgovora, na hrvatskom. Vrati SAMO JSON array s 3 stringa.\n\n"
            f"Pitanje: {question}\nIzvori: {answer[:1500]}",
            max_tokens=400, effort="low",
        )
        match = re.search(r'\[.*\]', raw, re.DOTALL)
        if match:
            suggestions = json.loads(match.group(0))
            return [s for s in suggestions if isinstance(s, str)][:3]
    except Exception as e:
        logger.debug("Suggestions generation failed: %s", e)
    return []


# Answers depend on the LLM backend/models and retrieval thresholds, not just
# the question — bake a config fingerprint into the key so changing e.g.
# LLM_BACKEND or ANTHROPIC_MODEL stops serving answers generated under the old
# config (previously that required a manual version bump + cache flush).
# Keeps the "qa:v*" prefix so existing flush globs still match.
_CACHE_CONFIG_FINGERPRINT = hashlib.md5("|".join([
    llm.model_name(), os.getenv("ANSWER_EFFORT", "low"),
    EMB_MODEL,
    str(TOP_K), str(MAX_CONTEXT_CHARS), str(MAX_CONTEXT_ITEMS), str(REL_DROP), str(REL_FLOOR), "v6",
]).encode()).hexdigest()[:8]


def _build_cache_key(question: str, korado_only: bool, mode: str = "korado") -> str:
    # v6 — verbatim evidence, period filter. The knowledge version is part of
    # the key so a rebuild (new episodes, cards, principles) retires old answers
    # at once instead of after the 1 h TTL. Today's date too: "ove jeseni" and
    # "zadnja emisija" mean something else tomorrow.
    from datetime import date as _date
    q_hash = hashlib.md5(f"{question}|{korado_only}|{mode}|{_date.today()}".encode()).hexdigest()
    kv = hashlib.md5(_knowledge_version().encode()).hexdigest()[:6]
    return f"qa:v6:{_CACHE_CONFIG_FINGERPRINT}:{kv}:{q_hash}"


def _read_answer_cache(cache_key: Optional[str]) -> Optional[Dict]:
    if not (redis_client and cache_key):
        return None
    try:
        cached = redis_client.get(cache_key)
        if cached:
            return json.loads(cached)
    except Exception as e:
        logger.warning(f"Cache read error: {e}")
    return None


def _write_answer_cache(cache_key: Optional[str], result: Dict, ttl: int = 3600) -> None:
    if not (redis_client and cache_key):
        return
    try:
        redis_client.setex(cache_key, ttl, json.dumps(result))
    except Exception as e:
        logger.warning(f"Cache write error: {e}")


def _save_turn_and_trace(
    memory,
    session_id: str,
    question: str,
    answer: str,
    intent: str,
    top_sim: Optional[float],
    confidence: Optional[str],
    cache_hit: bool = False,
    user_id: Optional[int] = None,
    episodes: Optional[List[int]] = None,
) -> Optional[str]:
    """Persist conversation memory + query_traces row. Returns query_id (UUID str) or None. Never raises."""
    if memory and session_id != "default":
        try:
            memory.save_turn(session_id, question, answer, [], [], episodes=episodes or [])
        except Exception:
            pass
    try:
        with get_db_cursor() as _cur:
            _cur.execute(
                """
                INSERT INTO query_traces
                    (session_id, question, answer, intent, top_similarity,
                     confidence, llm_backend, cache_hit, user_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING query_id
                """,
                (
                    session_id,
                    question,
                    (answer or "")[:2000],
                    intent,
                    float(top_sim) if top_sim is not None else None,
                    confidence,
                    llm.model_name(),
                    cache_hit,
                    user_id,
                ),
            )
            row = _cur.fetchone()
            return str(row["query_id"]) if row else None
    except Exception:
        return None  # trace logging must never block the answer


# ---------------------------------------------------------------------------
# Answer path: two modes, one three-layer answer.
#
#   korado  — Korado answers in first person, in his voice and frames.
#   explora — neutral analyst with the knowledge of every Explora episode.
#
# Every answer separates what was SAID (cited: episode + minute) from what is
# DERIVED (Korado's frames applied to something the episodes don't cover) and
# ends with guidance. This replaced the grounded/extrapolated/socratic switch,
# whose "extrapolate" branch fired on ~2% of real questions (threshold 0.25 vs
# a typical top similarity of 0.45-0.60) while the grounded prompt forbade
# exactly the reasoning the product is for.
#
# The stable part of the system prompt (identity, rules, all principles, theme
# catalogue) is identical for every request in a mode and is prompt-cached.
# ---------------------------------------------------------------------------

MODES = ("korado", "explora")

_PREFIX_CACHE: Dict[str, Tuple[str, str]] = {}


def _knowledge_version() -> str:
    """Changes whenever principles, cards or episodes are rebuilt, so the cached
    prefix is rebuilt at once instead of serving stale principles."""
    try:
        with get_db_cursor() as cur:
            cur.execute("""SELECT (SELECT max(updated_at)::text || ':' || count(*) FROM korado_principles) || '|' ||
                                  (SELECT max(built_at) FROM topic_cards)::text || '|' ||
                                  (SELECT count(*) FROM episodes WHERE status = 'completed')::text AS v""")
            r = cur.fetchone()
            return r["v"] or ""
    except Exception:
        return ""


def _principles_block() -> str:
    try:
        from .persona_extract import list_all_principles
        items = list_all_principles()
    except Exception:
        items = []
    if not items:
        return ""
    labels = {
        "frame": "OKVIRI MIŠLJENJA", "value": "VRIJEDNOSTI",
        "heuristic": "PRAVILA ODLUČIVANJA", "mental_model": "MENTALNI MODELI",
        "idiom": "KARAKTERISTIČNI IZRAZI",
    }
    examples = _principle_examples()
    parts = ["# KORADOVI PRINCIPI (izvedeni iz svih emisija)"]
    for cat in ("frame", "value", "heuristic", "mental_model", "idiom"):
        rows = [p for p in items if p["category"] == cat]
        if rows:
            parts.append(f"\n## {labels[cat]}")
            for p in rows:
                parts.append(f"- **{p['title']}** — {p['statement']}")
                ex = examples.get(p.get("id"))
                if ex:
                    parts.append(f"  primjer: {ex}")
    return "\n".join(parts)


def _principle_examples() -> Dict[int, str]:
    """One verbatim quote per principle: the nearest knowledge fact's source
    text, with its episode. Principles alone are abstractions; the quote shows
    how Korado actually says it. Free (vector lookups), cached with the prefix."""
    out: Dict[int, str] = {}
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT p.id, f.source_text, e.air_date
                FROM korado_principles p
                CROSS JOIN LATERAL (
                    SELECT kf.source_text, kf.episode_id
                    FROM knowledge_facts kf
                    WHERE kf.embedding IS NOT NULL AND length(kf.source_text) BETWEEN 25 AND 200
                    ORDER BY kf.embedding <=> p.embedding
                    LIMIT 1
                ) f
                JOIN episodes e ON e.id = f.episode_id
                WHERE p.embedding IS NOT NULL
            """)
            for r in cur.fetchall():
                q = (r["source_text"] or "").strip().strip('"„“”')
                if q:
                    when = f" (Explora {r['air_date']:%d-%m-%Y})" if r["air_date"] else ""
                    out[r["id"]] = f"„{q}“{when}"
    except Exception as e:
        logger.debug("Principle examples unavailable: %s", e)
    return out


_MIN_SUFFIX = re.compile(r"\s*\(\d+\. min\)\s*$")


def _voice_block() -> str:
    """Short verbatim lines in Korado's own words, so the first-person voice
    sounds like him rather than a generic narrator. One per episode, newest first."""
    try:
        with get_db_cursor() as cur:
            cur.execute("""
                SELECT DISTINCT ON (e.id) e.air_date, q
                FROM episode_summaries s
                JOIN episodes e ON e.id = s.episode_id,
                     unnest(s.key_quotes) q
                WHERE length(q) BETWEEN 30 AND 180 AND e.air_date IS NOT NULL
                ORDER BY e.id, length(q) DESC
            """)
            rows = sorted(cur.fetchall(), key=lambda r: r["air_date"], reverse=True)[:24]
    except Exception:
        return ""
    if not rows:
        return ""
    lines = ["- " + _MIN_SUFFIX.sub("", r["q"]).strip() for r in rows]
    return ("# KAKO KORADO GOVORI (doslovne rečenice iz emisija — uzor za ton i ritam, "
            "ne za sadržaj odgovora)\n" + "\n".join(lines))


def _catalogue_block() -> str:
    try:
        from .topic_cards import list_titles
        cards = list_titles()
    except Exception:
        cards = []
    if not cards:
        return ""
    return "# TEME KOJE EXPLORA POKRIVA\n" + "; ".join(c["title"] for c in cards)


def _episode_span() -> str:
    try:
        with get_db_cursor() as cur:
            cur.execute("SELECT count(*) n, min(air_date) a, max(air_date) b FROM episodes "
                        "WHERE status = 'completed'")
            r = cur.fetchone()
        if r and r["a"]:
            return f"{r['n']} emisija ({r['a']:%d. %m. %Y.} – {r['b']:%d. %m. %Y.})"
        if r:
            return f"{r['n']} emisija"
    except Exception:
        pass
    return "sve dostupne emisije"


_HEADINGS = {
    "korado": ("Što sam rekao", "Kako ja to vidim", "Što bih ti savjetovao"),
    "explora": ("Što kaže Explora", "Šira slika", "Smjernice za razmišljanje"),
}


def _stable_prefix(mode: str) -> str:
    """Identity + rules + principles + theme catalogue. Deterministic per mode
    (same bytes on every request) so the prompt cache hits."""
    version = _knowledge_version()
    hit = _PREFIX_CACHE.get(mode)
    if hit and hit[0] == version and version:
        return hit[1]

    name = os.getenv("KORADO_NAME", "Korado")
    span = _episode_span()
    h1, h2, h3 = _HEADINGS[mode]
    if mode == "korado":
        identity = (
            f"Ti si {name}, glas podcasta Explora. Razgovaraš s korisnikom kao u chatu: prirodno, "
            f"izravno, u prvom licu. Tvoje znanje je ono što si rekao u {span}, a tvoj način "
            "razmišljanja opisan je u principima niže. Kad netko traži mišljenje o nečemu što nisi "
            "obradio, ne odbijaš: razmisliš naglas kako bi ti tome pristupio i to jasno kažeš.\n"
            "Ako te netko iskreno pita jesi li stvarna osoba, reci istinu: ti si AI model izgrađen "
            f"iz {name}ovih emisija i ne govoriš u njegovo ime izvan onoga što je rekao."
        )
        said = "U emisiji od [datum] sam rekao…"
        derived = "O ovome nisam izravno govorio, ali po tome kako gledam na X…"
    else:
        identity = (
            f"Ti si Explora mozak: baza znanja cijelog podcasta Explora u kojem govori {name} — "
            f"{span}. Odgovaraš u trećem licu, kao analitičar koji poznaje sve emisije: povezuješ "
            "ih, pokazuješ kako se stav mijenjao kroz vrijeme i, kad tema nije izravno obrađena, "
            f"izvodiš kako bi joj se pristupilo po {name}ovim okvirima."
        )
        said = f"U emisiji od [datum] {name} tvrdi…"
        derived = f"Explora ovo ne obrađuje izravno; po {name}ovom okviru X…"

    rules = f"""
# PRAVILA
1. Dvije vrste tvrdnji, uvijek jasno odvojene:
   - REČENO: samo ono što stoji u IZVORIMA (prijepis, pitanja i odgovori) ili u doslovnom dijelu IZJAVA („doslovno: …“). Uz svaku takvu tvrdnju navedi emisiju točno kako piše u zaglavlju izvora, npr. (Explora 17-11-2026, 12:34) — minutu samo kad je u zaglavlju. Primjer: "{said}"
   - IZVEDENO: primjena principa na ono što izvori ne pokrivaju. Uvijek najavi i imenuj princip na koji se oslanjaš, npr. "{derived}"
2. SAŽECI TEMA su pomoć za razmišljanje i pregled razvoja kroz vrijeme, ali NISU doslovne izjave: ne citiraj ih i ne navodi ih kao "rečeno".
3. Prijepis je automatski. Kad u izvoru postoje oznake VODITELJ: i KORADO:, {name}u pripiši samo ono iza KORADO:. Pitanja i tvrdnje voditelja nisu {name}ovi stavovi.
4. Nikad ne izmišljaj citate, datume, brojke, imena ili događaje kojih nema u izvorima. Ne pripisuj {name}u stav koji nije u izvorima ili ne slijedi jasno iz njegovih principa. Ako izvori ne pokrivaju dio pitanja, reci to.
5. Ne odbijaj pitanje zbog slabe pokrivenosti — izvedi odgovor i reci koliko je pouzdan.
6. Ako je pitanje nastavak razgovora, oslanjaj se na dosadašnji razgovor.
7. Hrvatski jezik, latinica, gramatički ispravne i kratke rečenice. Bez praznih fraza ("živimo u vremenu promjena").

# FORMAT
Za pozdrav ili jednostavno činjenično pitanje odgovori kratko, bez naslova.
Inače Markdown s ovim naslovima:
## {h1}
(rečeno, s izvorima; ako ništa nije izravno rečeno, napiši to u jednoj rečenici)
## {h2}
(izvedeno: razmišljanje, povezivanje, razvoj stava kroz vrijeme)
## {h3}
(samo kad korisnik traži savjet, mišljenje, preporuku ili smjer: 2-4 konkretne smjernice; inače izostavi cijeli odjeljak)

Zadnji red: **Pouzdanost:** visoka / srednja / niska — jednom rečenicom zašto, na temelju SIGNALA POUZDANOSTI iz poruke (koliko izvora je izravno o temi, iz kojih emisija).
Duljina 150-450 riječi, osim ako korisnik traži drukčije."""

    parts = [identity, rules]
    pb = _principles_block()
    if pb:
        parts.append(pb)
    if mode == "korado":
        vb = _voice_block()
        if vb:
            parts.append(vb)
    cb = _catalogue_block()
    if cb:
        parts.append(cb)
    text = _latin("\n\n".join(parts))
    # Cache only a complete prefix: a degraded one (DB hiccup) would silently
    # drop the persona and break byte-identity for the prompt cache.
    if pb and cb and span != "sve dostupne emisije":
        _PREFIX_CACHE[mode] = (version, text)
    return text


def _retrieve_candidates(
    question: str, korado_only: bool, conversation_context: str = "",
    date_range=None, focus_episodes: Optional[List[int]] = None,
) -> Tuple[List[Dict], np.ndarray, np.ndarray, str, str]:
    """Expand query, embed variants, run hybrid search, dedupe.

    Returns (unique_cands, q_vecs, primary_q_vec, intent, search_question) —
    search_question is the standalone form of a follow-up (else the question).
    `date_range` limits the search to episodes aired in that range; if that
    leaves too little, the unfiltered search fills up. `focus_episodes` (the
    episodes the previous answer cited) get an extra search on follow-ups.
    """
    intent = _classify_query_intent(question)

    # Fresh questions search as typed: with 20 passages per answer the extra
    # recall from LLM paraphrases is small and cost ~4 s. Follow-ups always get
    # rewritten into a standalone question.
    if conversation_context or REWRITE_FRESH_QUESTIONS:
        rewrites = _rewrite_queries(question, conversation_context)
    else:
        rewrites = [question]
    queries = rewrites if conversation_context else [question] + rewrites[1:]
    q_vecs = _embed_texts(queries, prefix="query")
    primary_q_vec = q_vecs[0]

    cand_results = []
    for qv in q_vecs:
        cand_results.extend(_hybrid_search(queries[0], qv, TOP_K * 2, korado_only, date_range=date_range))
    if date_range and len({(r.get("_source"), r["id"]) for r in cand_results}) < MIN_CONTEXT_ITEMS * 2:
        cand_results.extend(_hybrid_search(queries[0], primary_q_vec, TOP_K * 2, korado_only))
    if focus_episodes:
        cand_results = _hybrid_search(queries[0], primary_q_vec, 8, korado_only,
                                      episode_ids=focus_episodes) + cand_results

    seen_ids = set()
    unique_cands = []
    for r in cand_results:
        rid = (r.get("_source", "qa"), r["id"])
        if rid not in seen_ids:
            seen_ids.add(rid)
            unique_cands.append(r)

    unique_cands = kg_retrieval.expand_candidates(
        queries[0], primary_q_vec, unique_cands, korado_only
    )
    # The knowledge-graph step adds QA pairs on its own; keep them inside the
    # asked period too (they used to bring 2024 episodes into "ove jeseni").
    if date_range:
        in_range = [r for r in unique_cands
                    if r.get("air_date") is None or date_range[0] <= r["air_date"] <= date_range[1]]
        if len(in_range) >= MIN_CONTEXT_ITEMS:
            unique_cands = [r for r in in_range if r.get("air_date") is not None]
    return unique_cands, q_vecs, primary_q_vec, intent, queries[0]


def _facts_for(query_vec, limit: int, date_range=None) -> List[Dict]:
    """Nearest knowledge facts with their verbatim source quote and air date,
    cut at a relative drop from the best one (the tail was a flat 0.50-0.52)."""
    dsql, dparams = _date_clause(date_range)
    qv = query_vec.tolist()
    try:
        with get_db_cursor() as cur:
            cur.execute(f"""
                SELECT kf.fact_type, kf.statement, kf.source_text, kf.start_time,
                       e.title AS episode_title, e.air_date,
                       1 - (kf.embedding <=> %s::vector) AS similarity
                FROM knowledge_facts kf
                JOIN episodes e ON e.id = kf.episode_id
                WHERE kf.embedding IS NOT NULL AND kf.confidence IN ('high', 'medium'){dsql}
                ORDER BY {_order_by_distance('kf.embedding', bool(dsql))}
                LIMIT %s
            """, (qv, *dparams, qv, limit))
            rows = [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.warning("Fact search failed: %s", e)
        return []
    if not rows:
        return []
    top = float(rows[0]["similarity"])
    return [r for r in rows if float(r["similarity"]) >= max(REL_FLOOR, top - FACT_REL_DROP)]


def _fact_line(f: Dict) -> str:
    ep = f"Explora {f['air_date']:%d-%m-%Y}" if f.get("air_date") else f["episode_title"].rstrip("-")
    quote = (f.get("source_text") or "").strip().strip('"„“”')
    q = f" — doslovno: „{quote}“" if quote else ""
    return f"- ({ep}) {f['statement']}{q}"


def _confidence_label(top_sim: float) -> str:
    if top_sim >= CONF_STRONG:
        return "jako utemeljeno"
    if top_sim >= CONF_WEAK:
        return "utemeljeno"
    return "slabo utemeljeno — pretežno izvedeno"


def _summary_answer(question: str, mode: str, episode_hint: Optional[str],
                    conversation_context: str, token_callback) -> Optional[Dict]:
    """Episode summaries from the stored reading pages. None = not a summary
    request we can serve; the caller falls through to the normal path."""
    name = os.getenv("KORADO_NAME", "Korado")
    voice = ("Odgovaraj u prvom licu kao " + name) if mode == "korado" else \
            ("Odgovaraj u trećem licu, kao baza znanja Explore")
    with get_db_cursor() as cur:
        if episode_hint:
            cur.execute("""SELECT e.id, e.title, e.air_date, e.audio_url, s.summary_long, s.key_quotes
                           FROM episodes e JOIN episode_summaries s ON s.episode_id = e.id
                           WHERE e.id = %s""", (int(episode_hint),))
        else:
            # Short summaries alone were generic ("obrađuje niz tema…"); the
            # topic list carries the actual content at little extra length.
            cur.execute("""SELECT e.id, e.title, e.air_date, e.audio_url,
                                  s.summary_short || COALESCE(E'\nTeme: ' || array_to_string(s.topics, ', '), '')
                                      AS summary_long,
                                  NULL AS key_quotes
                           FROM episodes e JOIN episode_summaries s ON s.episode_id = e.id
                           ORDER BY e.air_date NULLS LAST, e.id""")
        rows = cur.fetchall()
    if not rows:
        return None
    def _lbl(r):
        return f"Explora {r['air_date']:%d-%m-%Y}" if r.get("air_date") else r["title"].rstrip("-")

    ctx = "\n\n".join(
        f"=== {_lbl(r)} ===\n{r['summary_long']}"
        + (("\nCitati: " + " | ".join(r["key_quotes"])) if r.get("key_quotes") else "")
        for r in rows
    )
    system = (
        f"Sažimaš emisije podcasta Explora. {voice}, na hrvatskom, latinicom. "
        "Koristi samo priložene sažetke; uz svaku tvrdnju navedi emisiju točno kako piše u zaglavlju "
        "(npr. Explora 17-11-2026). "
        "Ako korisnik traži određeni broj točaka ili temu, poštuj to."
    )
    conv = f"Dosadašnji razgovor:\n{conversation_context}\n\n" if conversation_context else ""
    user = _latin(f"{conv}Zahtjev: {question}\n\nSažeci:\n{ctx}")
    answer = _generate(system, user, max_tokens=4000, token_callback=token_callback)
    return {
        "answer": answer,
        "answer_mode": "summary",
        "confidence": "utemeljeno (sažeci emisija)",
        "sources": [{"rank": i + 1, "title": _lbl(r), "episode_id": r["id"],
                     "url": r.get("audio_url") or "", "hhmm": ""}
                    for i, r in enumerate(rows[:20])],
        "suggestions": [],
    }


def _fmt_date(d) -> str:
    return f"{d.day}. {d.month}. {d.year}."


def _prepare_answer(question: str, korado_only: bool, conversation_context: str = "",
                    episode_hint: Optional[str] = None,
                    focus_episodes: Optional[List[int]] = None) -> Dict:
    """Retrieve everything one answer reads and build the user message.
    Side-effect free (no traces, no cache) so evaluation can reuse it."""
    from datetime import date as _date
    from .periods import parse_period

    period = None if episode_hint else parse_period(question)
    if period and period[0] == "latest":
        period = None
    date_range = (period[0], period[1]) if period else None

    unique_cands, q_vecs, primary_q_vec, intent, search_q = _retrieve_candidates(
        question, korado_only, conversation_context, date_range=date_range,
        focus_episodes=focus_episodes,
    )
    if episode_hint:
        hinted = [r for r in unique_cands if str(r.get("episode_id")) == str(episode_hint)]
        if hinted:
            unique_cands = hinted

    picked: List[Dict] = []
    sims: List[float] = []
    md_cites: List[Dict] = []
    context = ""
    top_sim = 0.0
    if unique_cands:
        cand_vecs = _candidate_vectors(unique_cands)
        picked, sims, md_cites, context, top_sim = _build_factual_context(
            search_q, unique_cands, cand_vecs, primary_q_vec
        )

    # Theme cards: the whole arc of a topic across episodes. They are a model's
    # summary of model-extracted statements — orientation, not quotable.
    cards_section = ""
    try:
        from .topic_cards import get_cards
        cards = get_cards(primary_q_vec, limit=2)
        if cards:
            cards_section = "\n\n".join(
                f"[KARTICA] {c['title']} ({c['fact_count']} izjava, "
                f"{c['first_date'] or '?'} – {c['last_date'] or '?'})\n{c['card']}"
                for c in cards
            )
    except Exception:
        pass

    facts = _facts_for(primary_q_vec, KNOWLEDGE_FACTS_LIMIT, date_range)
    facts_section = "\n".join(_fact_line(f) for f in facts)

    # Measured signals for the reliability line (the model used to guess). A
    # passage counts as on topic when it is very close in meaning or literally
    # mentions a word of the question; similarity alone could not tell "torta
    # od jagoda" (0.47, nothing on topic) from "reci mi sve o Kini" (0.47).
    stems = _query_stems(search_q)
    on_topic = sum(1 for c, x in zip(picked, sims)
                   if x >= ON_TOPIC_SIM or _mentions(f"{c.get('question', '')} {c.get('answer', '')}", stems))
    dates = sorted({c.get("air_date") for c in picked if c.get("air_date")})
    signals = [f"izravno relevantnih izvora: {on_topic} od {len(picked)}",
               f"izjava: {len(facts)}"]
    if dates:
        signals.append(f"emisije od {_fmt_date(dates[0])} do {_fmt_date(dates[-1])}, ukupno {len(dates)}")
    if period:
        in_range = [d for d in dates if date_range[0] <= d <= date_range[1]]
        signals.append(f"traženo razdoblje {_fmt_date(date_range[0])} – {_fmt_date(date_range[1])}: "
                       f"{len(in_range)} emisija u izvorima")

    parts = [f"DANAS JE: {_fmt_date(_date.today())}"]
    if conversation_context:
        parts.append(f"DOSADAŠNJI RAZGOVOR:\n{conversation_context}")
    if period:
        parts.append(f"TRAŽENO RAZDOBLJE: {_fmt_date(date_range[0])} – {_fmt_date(date_range[1])} "
                     "Izvori su ograničeni na emisije iz tog razdoblja kad ih ima; ne tvrdi da nešto "
                     "nije rečeno u razdoblju ako to ne slijedi iz izvora.")
    if cards_section:
        parts.append("SAŽECI TEMA (orijentacija za razmišljanje; NISU doslovne izjave, ne citiraj ih kao rečeno):\n"
                     + cards_section)
    parts.append("IZVORI IZ EMISIJA:\n" + (context or "(nema izravno podudarnih isječaka)"))
    if facts_section:
        parts.append("IZJAVE IZ EMISIJA (prepričano; za 'rečeno' se oslanjaj na doslovni dio):\n" + facts_section)
    parts.append("SIGNALI POUZDANOSTI: " + "; ".join(signals))
    parts.append(f"PITANJE: {question}")
    user = _latin("\n\n".join(parts))

    return {"user": user, "picked": picked, "sources": md_cites, "top_sim": top_sim,
            "intent": intent, "query_vec": primary_q_vec, "context": context,
            "cards": cards_section, "facts": facts_section, "fact_rows": facts,
            "period": period, "on_topic": on_topic}


_CITE_RE = re.compile(r"Explora(?:\s+od)?\s+(\d{1,2})\s*[-.]\s*(\d{1,2})\s*[-.]\s*(\d{4})")


def _check_citations(answer: str, picked: List[Dict], fact_rows: List[Dict]) -> Dict:
    """Every episode the answer cites must be among the episodes it was given.
    Deterministic and free; replaces the old word-overlap "validation", which
    ignored cards, facts and transcript chunks and so meant little."""
    allowed = {(d.day, d.month, d.year) for d in
               (r.get("air_date") for r in list(picked) + list(fact_rows or [])) if d}
    cited = [(int(a), int(b), int(c)) for a, b, c in _CITE_RE.findall(answer or "")]
    unknown = sorted({f"{d:02d}-{m:02d}-{y}" for d, m, y in cited if (d, m, y) not in allowed})
    if unknown:
        logger.warning("Answer cites episodes not in its sources: %s", unknown)
    return {"cited": len(cited), "unknown_citations": unknown, "ok": not unknown}


def ask(question: str, korado_only: bool | None = None, session_id: str = "default",
        token_callback=None, user_id: Optional[int] = None, mode: str = "korado",
        sources_callback=None) -> Dict:
    """Answer a question in `mode` ("korado" | "explora").

    `sources_callback`: called with the source list as soon as retrieval is
    done, before generation, so the UI can show sources while the answer streams.

    `token_callback`: when provided, the answer is streamed token-by-token to it
    (used by ask_streaming / /ask/stream). Cached answers do not invoke it; the
    streaming wrapper emits those as a single token frame.
    """
    if korado_only is None:
        korado_only = DEFAULT_KORADO_ONLY
    if mode not in MODES:
        mode = "korado"

    try:
        from .memory import memory as _memory
        conversation_context = _memory.get_context_summary(session_id) if session_id != "default" else ""
        focus_episodes = _memory.last_episodes(session_id) if conversation_context else []
    except Exception:
        _memory = None
        conversation_context = ""
        focus_episodes = []

    cache_key = _build_cache_key(question, korado_only, mode) if not conversation_context else None
    cached = _read_answer_cache(cache_key)
    if cached is not None:
        return cached

    logger.info("Answering (mode=%s): %s", mode, question)

    episode_hint = _extract_episode_hint(question)

    # Summary of one named episode, or of all of them.
    intent = _classify_query_intent(question)
    all_requested = bool(re.search(
        r"\b(sve epizode|sve emisije|svim epizodama|svih epizoda|svih emisija|cijele explore|cijelu exploru|all episodes)\b",
        question.lower()))
    if intent == "summary" and (episode_hint or all_requested):
        try:
            result = _summary_answer(question, mode, episode_hint, conversation_context, token_callback)
        except Exception as e:
            logger.warning("Summary path failed: %s", e)
            result = None
        if result:
            result["mode"] = mode
            result["query_id"] = _save_turn_and_trace(
                _memory, session_id, question, result["answer"], intent="summary",
                top_sim=1.0, confidence=result["confidence"], user_id=user_id)
            _write_answer_cache(cache_key, result, ttl=3600)
            return result

    prep = _prepare_answer(question, korado_only, conversation_context, episode_hint,
                           focus_episodes=focus_episodes)
    intent, picked, md_cites, top_sim, user = (
        prep["intent"], prep["picked"], prep["sources"], prep["top_sim"], prep["user"])
    if top_sim < CONF_WEAK:
        _log_unanswered(question, intent, top_sim=top_sim or None, query_vec=prep["query_vec"])
    if sources_callback:
        try:
            sources_callback(md_cites)
        except Exception:
            pass
    # Follow-up suggestions run alongside the answer instead of after it (they
    # used to add up to 6 s before sources and chips appeared). They see the
    # question and the passages, not the finished answer.
    sugg_future = _BG_POOL.submit(_generate_suggestions, question, prep["context"][:1500])

    try:
        answer = _generate(None, user, max_tokens=ANSWER_MAX_TOKENS,
                           token_callback=token_callback, cache_prefix=_stable_prefix(mode))
    except llm.LLMFailure:
        if token_callback:
            token_callback("\n\n" + llm.ERROR_TEXT)
        return {"answer": llm.ERROR_TEXT, "mode": mode, "answer_mode": "error",
                "confidence": "", "sources": [], "suggestions": [], "error": True}

    validation = _check_citations(answer, picked, prep.get("fact_rows"))
    try:
        suggestions = sugg_future.result(timeout=3.0)
    except Exception:
        suggestions = []

    n_on = prep.get("on_topic", 0)
    label = ("jako utemeljeno" if n_on >= 6 else "utemeljeno" if n_on >= 3
             else "slabo utemeljeno — pretežno izvedeno")
    confidence = f"{label} ({n_on} izravno relevantnih izvora)"
    result = {
        "answer": answer,
        "mode": mode,
        "answer_mode": "three_layer",
        "confidence": confidence,
        "sources": md_cites,
        "validation": validation,
        "suggestions": suggestions,
    }
    result["query_id"] = _save_turn_and_trace(
        _memory, session_id, question, answer, intent=intent, top_sim=top_sim,
        confidence=confidence, user_id=user_id,
        episodes=[c["episode_id"] for c in md_cites if c.get("episode_id")][:5],
    )
    _write_answer_cache(cache_key, result, ttl=3600)
    return result


_FOLLOWUP_RE = re.compile(r"^\s*(?:\d+[.)]|[-*•])\s*(.+?)\?\s*$", re.MULTILINE)


def _parse_followups(answer: str) -> List[str]:
    """Pull numbered/bulleted question lines from a socratic answer for UI chips."""
    if not answer:
        return []
    found = [m.group(1).strip() + "?" for m in _FOLLOWUP_RE.finditer(answer)]
    seen = set()
    out = []
    for q in found:
        key = q.lower()
        if key in seen or len(q) < 8:
            continue
        seen.add(key)
        out.append(q)
    return out[:4]



def _log_unanswered(
    question: str,
    intent: str,
    top_sim: Optional[float],
    query_vec: Optional[np.ndarray],
) -> None:
    """Record a socratic-mode question for admin review.

    Idempotent on normalized form: re-asks bump ask_count + last_asked_at.
    Best-effort — never raises.
    """
    if not question:
        return
    normalized = " ".join((question or "").lower().strip().split())[:500]
    if not normalized:
        return
    embedding = None
    if query_vec is not None:
        try:
            embedding = query_vec.tolist() if hasattr(query_vec, "tolist") else list(query_vec)
        except Exception:
            embedding = None
    try:
        with get_db_cursor() as cur:
            cur.execute(
                """
                INSERT INTO unanswered_questions
                    (question, normalized, intent, top_sim, embedding, last_asked_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (normalized) DO UPDATE SET
                    ask_count = unanswered_questions.ask_count + 1,
                    last_asked_at = NOW(),
                    top_sim = COALESCE(EXCLUDED.top_sim, unanswered_questions.top_sim)
                """,
                (
                    question[:1000],
                    normalized,
                    intent,
                    float(top_sim) if top_sim is not None else None,
                    embedding,
                ),
            )
    except Exception as e:
        logger.debug("log_unanswered failed: %s", e)



def ask_streaming(question: str, korado_only: bool | None = None, session_id: str = "default",
                  user_id: Optional[int] = None, mode: str = "korado"):
    """Run ask() and yield real generation events for SSE.

    Yields tuples:
      ("sources", list) — the sources, as soon as retrieval is done
      ("token", str)  — a chunk of the answer as the LLM produces it
      ("error", str)  — generation failed
      ("meta",  dict) — the full ask() result (sources, confidence, suggestions,
                        query_id, answer_mode, follow_up_questions, validation)

    ask() runs in a background thread and pushes tokens through a queue while
    this generator (running in the request thread) drains it — so tokens reach
    the client as they are generated. Cached/canned answers don't stream any
    tokens; in that case the full answer is emitted as a single token frame so
    the UI (which renders only token events) still shows it.
    """
    import queue as _queue
    import threading

    q: "_queue.Queue" = _queue.Queue()
    _SENTINEL = object()
    holder: Dict = {}

    def _cb(tok: str):
        if tok:
            q.put(("token", tok))

    def _sources(cites):
        q.put(("sources", cites))

    def _run():
        try:
            holder["result"] = ask(
                question, korado_only=korado_only, session_id=session_id,
                token_callback=_cb, user_id=user_id, mode=mode, sources_callback=_sources,
            )
        except Exception as e:  # noqa: BLE001 — logged; the client gets a generic message
            logger.exception("ask_streaming failed: %s", e)
            holder["error"] = llm.ERROR_TEXT
        finally:
            q.put((_SENTINEL, None))

    threading.Thread(target=_run, daemon=True).start()

    streamed_any = False
    while True:
        kind, val = q.get()
        if kind is _SENTINEL:
            break
        if kind == "sources":
            yield ("sources", val)
            continue
        streamed_any = True
        yield ("token", val)

    if "error" in holder:
        yield ("error", holder["error"])
        return

    result = holder.get("result") or {}
    if not streamed_any and result.get("answer"):
        # Cached or canned (non-LLM) answer — emit it so the UI renders something.
        yield ("token", result["answer"])
    yield ("meta", result)
