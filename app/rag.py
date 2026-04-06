import os, json, re
from pathlib import Path
from typing import List, Dict, Tuple, Optional
import logging
import redis
import hashlib

# Serbian Cyrillic → Latin transliteration (applied to all context before sending to LLM)
_CYR_PAIRS = [
    ("љ","lj"),("Љ","Lj"),("њ","nj"),("Њ","Nj"),("џ","dž"),("Џ","Dž"),
    ("а","a"),("б","b"),("в","v"),("г","g"),("д","d"),("ђ","đ"),("е","e"),
    ("ж","ž"),("з","z"),("и","i"),("ј","j"),("к","k"),("л","l"),("м","m"),
    ("н","n"),("о","o"),("п","p"),("р","r"),("с","s"),("т","t"),("ћ","ć"),
    ("у","u"),("ф","f"),("х","h"),("ц","c"),("ч","č"),("ш","š"),
    ("А","A"),("Б","B"),("В","V"),("Г","G"),("Д","D"),("Ђ","Đ"),("Е","E"),
    ("Ж","Ž"),("З","Z"),("И","I"),("Ј","J"),("К","K"),("Л","L"),("М","M"),
    ("Н","N"),("О","O"),("П","P"),("Р","R"),("С","S"),("Т","T"),("Ћ","Ć"),
    ("У","U"),("Ф","F"),("Х","H"),("Ц","C"),("Ч","Č"),("Ш","Š"),
]

def _latin(text: str) -> str:
    """Transliterate any Serbian Cyrillic in text to Latin."""
    for src, dst in _CYR_PAIRS:
        text = text.replace(src, dst)
    return text

import numpy as np
from sentence_transformers import SentenceTransformer
from openai import OpenAI
from dotenv import load_dotenv
from .database import get_db_cursor, atomic_transaction, get_connection

load_dotenv()

logger = logging.getLogger(__name__)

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

TOP_K = int(os.getenv("TOP_K", "5"))
MAX_CONTEXT_CHARS = int(os.getenv("MAX_CONTEXT_CHARS", "2200"))
MAX_CONTEXT_ITEMS = int(os.getenv("MAX_CONTEXT_ITEMS", "3"))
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

# When retrieval confidence is very low, avoid slow LLM calls and respond safely.
FAST_FAIL_ON_WEAK = os.getenv("FAST_FAIL_ON_WEAK", "true").lower() == "true"

# Limit generation to keep CPU-only Ollama responsive.
OLLAMA_NUM_PREDICT = int(os.getenv("OLLAMA_NUM_PREDICT", "256"))

ENABLE_MULTI_QUERY = os.getenv("ENABLE_MULTI_QUERY", "true").lower() == "true"
NUM_QUERY_REWRITES = int(os.getenv("NUM_QUERY_REWRITES", "2"))
MMR_LAMBDA = float(os.getenv("MMR_LAMBDA", "0.5"))

# High/Medium improvements toggles
ENABLE_HYDE = os.getenv("ENABLE_HYDE", "true").lower() == "true"
ENABLE_RERANK = os.getenv("ENABLE_RERANK", "true").lower() == "true"
ENABLE_ANSWER_VALIDATION = os.getenv("ENABLE_ANSWER_VALIDATION", "true").lower() == "true"

SUMMARY_INTENT_KEYWORDS = [
    "sažetak", "ukratko", "glavne teme", "pregled", "overview", "o čemu", "što se priča",
    "što se govori", "opis", "opći dojam", "generalni dojam", "što je bilo", "highlight",
    "sumiraj", "summary", "summarize",
]
EXPLANATION_INTENT_KEYWORDS = [
    "objasni", "objasnite", "pojasni", "pojasnite", "zašto", "kako", "što znači", "što se dogodilo",
]
OPINION_INTENT_KEYWORDS = [
    "što misli", "što misliš", "kakav je stav", "kakav je tvoj stav",
    "što misliš o", "kakvo je tvoje mišljenje", "kakvo je mišljenje",
    "što smatraš", "tvoj stav", "tvoje mišljenje", "tvoja perspektiva",
    "tvoje iskustvo", "tvoj savjet", "što preporučuješ", "tvoji savjeti",
    "tvoje mišljenje o", "tvoj dojam",
]

def _get_embedding_model():
    """Lazy load embedding model to avoid loading on every import."""
    return SentenceTransformer(EMB_MODEL)

def _embed_texts(texts: List[str], prefix: str = "passage") -> np.ndarray:
    """Generate embeddings for texts using local or OpenAI backend."""
    prefixed = [f"{prefix}: {t}" for t in texts]
    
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
        
        # Store embeddings in database
        logger.info("Storing embeddings in database...")
        conn = get_connection()
        with atomic_transaction(conn):
            with get_db_cursor() as cur:
                for qa_id, embedding in zip(qa_ids, embeddings):
                    # Convert numpy array to list for pgvector
                    emb_list = embedding.tolist()
                    cur.execute("""
                        UPDATE qa_pairs 
                        SET embedding = %s
                        WHERE id = %s
                    """, (emb_list, qa_id))
        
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
        import anthropic as _anthropic
        client = _anthropic.Anthropic(api_key=api_key)
        prompt = (
            "Ovdje je isječak iz podcast transkripta:\n\n"
            f"<document>\n{surrounding_text[:2000]}\n</document>\n\n"
            f"Isječak koji treba ugraditi:\n<chunk>\n{chunk_text}\n</chunk>\n\n"
            "Napiši 1-2 rečenice koje opisuju što Korado objašnjava u ovom isječku, "
            "koristeći kontekst cijelog dokumenta. Samo kontekst, ništa drugo."
        )
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=120,
            messages=[{"role": "user", "content": prompt}],
        )
        context_summary = resp.content[0].text.strip()
        return f"{context_summary}\n\n{chunk_text}"
    except Exception as e:
        logger.debug("Contextual enrichment skipped: %s", e)
        return chunk_text


def build_segment_index(korado_only: bool = True, chunk_size: int = 400, overlap: int = 80) -> Dict:
    """Build a sliding-window embedding index over raw transcript segments.

    This is the second retrieval layer alongside QA pairs. Raw segments capture
    narrative content, opinions, and explanations that are never in Q&A form —
    typically 50-60% of what Korado actually said.

    chunk_size / overlap are in approximate word counts.
    Contextual enrichment is applied when ANTHROPIC_API_KEY is set.
    """
    logger.info("Building segment index (korado_only=%s, chunk_size=%s)", korado_only, chunk_size)
    try:
        with get_db_cursor() as cur:
            if korado_only:
                cur.execute("""
                    SELECT s.id, s.episode_id, s.text, s.start_time, s.end_time,
                           e.title, e.audio_path
                    FROM segments s
                    JOIN episodes e ON e.id = s.episode_id
                    WHERE e.speaker_filtered = TRUE
                    ORDER BY s.episode_id, s.segment_index
                """)
            else:
                cur.execute("""
                    SELECT s.id, s.episode_id, s.text, s.start_time, s.end_time,
                           e.title, e.audio_path
                    FROM segments s
                    JOIN episodes e ON e.id = s.episode_id
                    ORDER BY s.episode_id, s.segment_index
                """)
            rows = cur.fetchall()

        if not rows:
            return {"built": False, "reason": "No segments in DB"}

        # Group by episode for context window
        from collections import defaultdict
        by_ep: dict = defaultdict(list)
        for r in rows:
            by_ep[r["episode_id"]].append(r)

        texts_to_embed: List[str] = []
        seg_ids: List[int] = []

        for ep_id, segs in by_ep.items():
            # Build a single episode text for surrounding context
            full_text = " ".join(s["text"] for s in segs)
            words = full_text.split()
            # Sliding window over words
            for i in range(0, max(1, len(words) - chunk_size + 1), chunk_size - overlap):
                chunk_words = words[i : i + chunk_size]
                chunk = " ".join(chunk_words)
                if len(chunk) < 40:
                    continue
                # Best matching segment id for this word window
                char_pos = len(" ".join(words[:i]))
                best_seg = segs[0]
                for s in segs:
                    s_start = full_text.find(s["text"])
                    if s_start <= char_pos:
                        best_seg = s
                enriched = _contextual_enrich(chunk, full_text[:3000])
                texts_to_embed.append(enriched)
                seg_ids.append(best_seg["id"])

        if not texts_to_embed:
            return {"built": False, "reason": "No chunks produced"}

        logger.info("Embedding %d segment chunks...", len(texts_to_embed))
        embeddings = _embed_texts(texts_to_embed, prefix="passage")

        conn = get_connection()
        with atomic_transaction(conn):
            with get_db_cursor() as cur:
                for seg_id, emb in zip(seg_ids, embeddings):
                    cur.execute(
                        "UPDATE segments SET embedding = %s WHERE id = %s",
                        (emb.tolist(), seg_id),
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

def _rewrite_queries(base_q: str) -> List[str]:
    if not ENABLE_MULTI_QUERY or NUM_QUERY_REWRITES <= 0:
        return [base_q]

    # If we're running primarily with Ollama (common in Docker), don't call OpenAI.
    # This avoids long retries/429s that block the whole /ask request.
    if os.getenv("LLM_BACKEND", "openai") == "ollama":
        return [base_q]

    # If there's no usable OpenAI key, also skip.
    if not os.getenv("OPENAI_API_KEY"):
        return [base_q]

    client = OpenAI(base_url=os.getenv("OPENAI_BASE_URL"), api_key=os.getenv("OPENAI_API_KEY","no-key"))
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    prompt = (
        "Preformuliraj upit na hrvatskom u 2 varijante koje bi mogle bolje dohvatiti relevantne odgovore iz razgovora, "
        "zadržavajući isto značenje. Vrati samo varijante, svaku u zasebnom retku.\n\n"
        f"Upit: {base_q}"
    )
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role":"user","content":prompt}],
            temperature=0.3
        )
        text = resp.choices[0].message.content.strip()
        variants = [l.strip("-• ").strip() for l in text.splitlines() if l.strip()]
        base = [base_q]
        return base + variants[:NUM_QUERY_REWRITES]
    except Exception:
        return [base_q]

def _expand_query_with_hyde(question: str) -> str:
    """HyDE: generate a short hypothetical answer and embed (q + hypo) for retrieval.

    Uses Ollama if available, otherwise returns original question.
    """
    if not ENABLE_HYDE:
        return question

    llm_backend = os.getenv("LLM_BACKEND", "openai")
    if llm_backend != "ollama":
        return question

    try:
        import requests

        ollama_base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
        prompt = (
            "Zamisli da je u transkriptu već dan dobar odgovor na ovo pitanje. "
            "Napiši kratak, neutralan odgovor (2-3 rečenice) na hrvatskom, bez izmišljanja konkretnih činjenica.\n\n"
            f"Pitanje: {question}\n\nOdgovor:"
        )

        resp = requests.post(
            f"{ollama_base_url}/api/generate",
            json={
                "model": "llama3.2:3b",
                "prompt": prompt,
                "stream": False,
                "options": {"temperature": 0.7, "num_predict": 160},
            },
            timeout=12,
        )
        if resp.status_code != 200:
            return question
        hypo = (resp.json().get("response", "") or "").strip()
        if not hypo:
            return question
        # Combine original query + hypothetical answer for embedding
        return f"{question}\n\n{hypo}"
    except Exception:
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
    if not audio_path:
        return ""
    if audio_path.startswith("/app/data/"):
        return audio_path.replace("/app/data/", "/data/")
    return audio_path


def _classify_query_intent(question: str) -> str:
    normalized = (question or "").strip().lower()
    if not normalized:
        return "factual"

    if any(keyword in normalized for keyword in SUMMARY_INTENT_KEYWORDS):
        return "summary"

    if any(normalized.startswith(prefix) for prefix in ["opisi", "opisi mi", "ispričaj", "daj mi pregled"]):
        return "summary"

    if any(keyword in normalized for keyword in EXPLANATION_INTENT_KEYWORDS):
        return "explanation"

    if any(keyword in normalized for keyword in OPINION_INTENT_KEYWORDS):
        return "opinion"

    if len(normalized.split()) >= 18 and normalized.count("?") <= 1:
        return "summary"

    return "factual"


EPISODE_HINT_PATTERNS = [
    re.compile(r"epizod[aeiouy]*\s*(broj\s*)?(?P<num>\d+)", re.IGNORECASE),
    re.compile(r"\b(?P<num>\d+)\.\s*epizod", re.IGNORECASE),
    re.compile(r"\bep\.?\s*(?P<num>\d+)\b", re.IGNORECASE),
    re.compile(r"#(?P<num>\d+)"),
]


def _extract_episode_hint(question: str) -> Optional[str]:
    if not question:
        return None
    for pattern in EPISODE_HINT_PATTERNS:
        match = pattern.search(question)
        if match:
            num = match.groupdict().get("num") or match.group(1)
            if num:
                return str(int(num))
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
            if reranked:
                info_map = {info["cand"].get("id"): info for info in selected_info}
                ordered = []
                seen = set()
                for cand in reranked:
                    cid = cand.get("id")
                    info = info_map.get(cid)
                    if info:
                        info["cand"] = cand
                        ordered.append(info)
                        seen.add(cid)
                # Append any items that were not included in reranked result to preserve coverage
                for info in selected_info:
                    cid = info["cand"].get("id")
                    if cid not in seen:
                        ordered.append(info)
                if ordered:
                    selected_info = ordered
        except Exception:
            pass

    picked: List[Dict] = []
    sims: List[float] = []
    ctx_parts: List[str] = []
    seen_episodes: Dict[str, Dict] = {}  # audio_path -> best cite entry

    for rank, info in enumerate(selected_info, start=1):
        cand = info["cand"]
        sim = float(info["sim"])
        sims.append(sim)
        picked.append(cand)

        if rank <= MAX_CONTEXT_ITEMS:
            cite_title = cand.get("title", "Nepoznata epizoda")
            audio_path = cand.get("audio_path", "")
            # Deduplicate: keep the highest-sim entry per episode
            if audio_path not in seen_episodes or sim > seen_episodes[audio_path]["score"]:
                seen_episodes[audio_path] = {
                    "title": cite_title,
                    "url": _to_public_url(audio_path),
                    "score": sim,
                    "hhmm": cand.get("hhmm", ""),
                }
            snippet = f"[ODGOVOR] {cand.get('answer','').strip()}\n[PITANJE] {cand.get('question','').strip()}"
            ctx_parts.append(f"[IZVOR {rank}] {cite_title}\n{snippet}\n")

    # Build ranked cite list (one per unique episode, sorted by score)
    md_cites = sorted(seen_episodes.values(), key=lambda x: x["score"], reverse=True)
    for i, c in enumerate(md_cites, start=1):
        c["rank"] = i

    context = ("\n\n".join(ctx_parts))[:MAX_CONTEXT_CHARS]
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
        return reranked[:top_k]
    except Exception as e:
        logger.warning("Re-ranking failed (%s). Falling back to original ranking.", e)
        return candidates[:top_k]

# --- Answer validation (lightweight, fast) ---
def _validate_answer(answer: str, picked_sources: List[Dict]) -> Dict:
    """Heuristic validation: checks overlap between answer sentences and sources.

    This avoids adding heavy MNLI models in Docker by default.
    Returns a support ratio and suggested confidence label.
    """
    if (not ENABLE_ANSWER_VALIDATION) or (not answer) or (not picked_sources):
        return {"support_ratio": None, "validation": None}

    try:
        import re

        src_text = " ".join(
            [f"{s.get('question','')} {s.get('answer','')}" for s in picked_sources[:5]]
        ).lower()

        sentences = [s.strip() for s in re.split(r"[\.!?]", answer) if len(s.strip()) >= 20]
        if not sentences:
            return {"support_ratio": None, "validation": None}

        supported = 0
        for sent in sentences:
            tokens = [t for t in re.findall(r"[0-9A-Za-zÀ-ž]{4,}", sent.lower()) if len(t) >= 4]
            if not tokens:
                continue
            hits = sum(1 for t in set(tokens) if t in src_text)
            if hits >= max(2, int(0.25 * len(set(tokens)))):
                supported += 1

        ratio = supported / max(1, len(sentences))
        if ratio >= 0.66:
            label = "utemeljeno"
        elif ratio >= 0.33:
            label = "slabo utemeljeno"
        else:
            label = "neutemeljeno"
        return {"support_ratio": ratio, "validation": label}
    except Exception:
        return {"support_ratio": None, "validation": None}

def _generate(system, user, use_sft=False):
    llm_backend = os.getenv("LLM_BACKEND", "openai")  # openai | ollama
    
    if llm_backend == "ollama":
        # OPTIMIZATION: Model routing based on query complexity
        # Use smaller 3B model for simple queries, 8B for complex ones
        import requests
        # In Docker, OLLAMA often runs on the host.
        # Use host.docker.internal by default for container->host reachability.
        ollama_base_url = os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434")

        # Allow overriding request timeouts since CPU-only generation can exceed 60s.
        # Note: requests' timeout applies to both connect+read when passed as a single number.
        ollama_timeout_small = int(os.getenv("OLLAMA_TIMEOUT_SMALL", "180"))
        ollama_timeout_large = int(os.getenv("OLLAMA_TIMEOUT_LARGE", "600"))
        
        # CPU-only Ollama can be slow; prefer a small model for answering unless overridden.
        # You can force a larger model by setting OLLAMA_MODEL explicitly.
        default_answer_model = os.getenv("OLLAMA_ANSWER_MODEL", "llama3.2:3b")
        # Prefer a dedicated answer model (fast) and only fall back to OLLAMA_MODEL.
        ollama_model = os.getenv("OLLAMA_ANSWER_MODEL") or os.getenv("OLLAMA_MODEL") or default_answer_model
        timeout = ollama_timeout_large if ollama_model != "llama3.2:3b" else ollama_timeout_small
        logger.debug("Using Ollama model for answering: %s (timeout=%s)", ollama_model, timeout)
        
        prompt = f"{system}\n\nUser: {user}\n\nAssistant:"
        logger.info("Ollama request starting (model=%s, timeout=%s)", ollama_model, timeout)

        try:
            response = requests.post(
                f"{ollama_base_url}/api/generate",
                json={
                    "model": ollama_model,
                    "prompt": prompt,
                    "stream": False,
                    "options": {
                        "temperature": 0.2,
                        "num_predict": OLLAMA_NUM_PREDICT
                    }
                },
                timeout=timeout
            )
            
            logger.info("Ollama request finished (status=%s)", response.status_code)

            if response.status_code == 200:
                return response.json().get("response", "").strip()
            else:
                logger.error(f"Ollama error: {response.status_code}")
                return "Nisam mogao generirati odgovor zbog tehničkih poteškoća."
        except requests.exceptions.ReadTimeout as e:
            fallback_tokens = max(64, OLLAMA_NUM_PREDICT // 2)
            logger.warning("Ollama timeout after %ss. Retrying with num_predict=%s", timeout, fallback_tokens)
            try:
                response = requests.post(
                    f"{ollama_base_url}/api/generate",
                    json={
                        "model": ollama_model,
                        "prompt": prompt[:MAX_CONTEXT_CHARS],
                        "stream": False,
                        "options": {
                            "temperature": 0.2,
                            "num_predict": fallback_tokens
                        }
                    },
                    timeout=timeout
                )
                logger.info("Ollama fallback finished (status=%s)", response.status_code)
                if response.status_code == 200:
                    return response.json().get("response", "").strip()
                logger.error(f"Ollama fallback error: {response.status_code}")
                return "Nisam mogao generirati odgovor zbog tehničkih poteškoća."
            except Exception as e2:
                logger.error(f"Ollama fallback generation error: {e2}")
                return f"Greška pri generiranju odgovora: {str(e2)}"
        except Exception as e:
            logger.error(f"Ollama generation error: {e}")
            return f"Greška pri generiranju odgovora: {str(e)}"

    elif llm_backend == "anthropic":
        import anthropic as _anthropic
        api_key = os.getenv("ANTHROPIC_API_KEY")
        if not api_key:
            logger.error("ANTHROPIC_API_KEY not set")
            return "Greška: ANTHROPIC_API_KEY nije postavljen."
        try:
            client = _anthropic.Anthropic(api_key=api_key)
            model = os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001")
            msg = client.messages.create(
                model=model,
                max_tokens=1024,
                system=system,
                messages=[{"role": "user", "content": user}],
            )
            return msg.content[0].text.strip()
        except Exception as e:
            logger.error(f"Anthropic generation error: {e}")
            return f"Greška pri generiranju odgovora: {str(e)}"

    else:
        # OpenAI (default)
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            logger.error("OPENAI_API_KEY not set")
            return "Greška: OPENAI_API_KEY nije postavljen."
        try:
            client = OpenAI(
                base_url=os.getenv("OPENAI_BASE_URL"),
                api_key=api_key,
            )
            model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=0.3,
                max_tokens=1024,
            )
            return resp.choices[0].message.content.strip()
        except Exception as e:
            logger.error(f"OpenAI generation error: {e}")
            return f"Greška pri generiranju odgovora: {str(e)}"


def _generate_stream(system, user, use_sft=False):
    """Stream LLM response token-by-token for better UX."""
    llm_backend = os.getenv("LLM_BACKEND", "openai")
    
    if llm_backend == "ollama":
        import requests
        ollama_base_url = os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434")

        ollama_timeout_small = int(os.getenv("OLLAMA_TIMEOUT_SMALL", "180"))
        ollama_timeout_large = int(os.getenv("OLLAMA_TIMEOUT_LARGE", "600"))

        default_answer_model = os.getenv("OLLAMA_ANSWER_MODEL", "llama3.2:3b")
        # Prefer a dedicated answer model (fast) and only fall back to OLLAMA_MODEL.
        ollama_model = os.getenv("OLLAMA_ANSWER_MODEL") or os.getenv("OLLAMA_MODEL") or default_answer_model
        timeout = ollama_timeout_large if ollama_model != "llama3.2:3b" else ollama_timeout_small
        logger.debug("Using Ollama model for streaming: %s (timeout=%s)", ollama_model, timeout)
        
        prompt = f"{system}\n\nUser: {user}\n\nAssistant:"
        logger.info("Ollama streaming request starting (model=%s, timeout=%s)", ollama_model, timeout)

        try:
            response = requests.post(
                f"{ollama_base_url}/api/generate",
                json={
                    "model": ollama_model,
                    "prompt": prompt,
                    "stream": True,  # ENABLE STREAMING
                    "options": {
                        "temperature": 0.2,
                        "num_predict": OLLAMA_NUM_PREDICT
                    }
                },
                stream=True,
                timeout=timeout
            )
            
            logger.info("Ollama streaming request finished (status=%s)", response.status_code)

            if response.status_code == 200:
                for line in response.iter_lines():
                    if line:
                        try:
                            chunk = json.loads(line)
                            if 'response' in chunk and chunk['response']:
                                yield chunk['response']
                        except json.JSONDecodeError:
                            continue
            else:
                logger.error(f"Ollama streaming error: {response.status_code}")
                yield "Nisam mogao generirati odgovor zbog tehničkih poteškoća."
                
        except Exception as e:
            logger.error(f"Ollama streaming error: {e}")
            yield f"Greška pri generiranju odgovora: {str(e)}"

    elif llm_backend == "anthropic":
        import anthropic as _anthropic
        api_key = os.getenv("ANTHROPIC_API_KEY")
        if not api_key:
            yield "Greška: ANTHROPIC_API_KEY nije postavljen."
            return
        try:
            client = _anthropic.Anthropic(api_key=api_key)
            model = os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001")
            with client.messages.stream(
                model=model,
                max_tokens=1024,
                system=system,
                messages=[{"role": "user", "content": user}],
            ) as stream:
                for text in stream.text_stream:
                    yield text
        except Exception as e:
            logger.error(f"Anthropic streaming error: {e}")
            yield f"Greška pri generiranju odgovora: {str(e)}"

    else:
        # OpenAI streaming
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            yield "Greška: OPENAI_API_KEY nije postavljen."
            return
        try:
            client = OpenAI(base_url=os.getenv("OPENAI_BASE_URL"), api_key=api_key)
            model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
            with client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=0.3,
                max_tokens=1024,
                stream=True,
            ) as stream:
                for chunk in stream:
                    delta = chunk.choices[0].delta.content
                    if delta:
                        yield delta
        except Exception as e:
            logger.error(f"OpenAI streaming error: {e}")
            yield f"Greška pri generiranju odgovora: {str(e)}"

def _segment_vector_search(q_vec, top_k: int, korado_only: bool) -> List[Dict]:
    """Search the raw segment embedding index for transcript-level context.

    Returns results in the same shape as QA pairs so they can be fused with RRF.
    Segments that have no embedding yet are silently skipped.
    """
    try:
        with get_db_cursor() as cur:
            qv_list = q_vec.tolist()
            if korado_only:
                cur.execute("""
                    SELECT
                        s.id,
                        s.episode_id,
                        s.text AS answer,
                        '' AS question,
                        e.title,
                        e.audio_path,
                        s.start_time,
                        1 - (s.embedding <=> %s::vector) AS similarity
                    FROM segments s
                    JOIN episodes e ON e.id = s.episode_id
                    WHERE s.embedding IS NOT NULL
                      AND e.speaker_filtered = TRUE
                    ORDER BY s.embedding <=> %s::vector
                    LIMIT %s
                """, (qv_list, qv_list, top_k))
            else:
                cur.execute("""
                    SELECT
                        s.id,
                        s.episode_id,
                        s.text AS answer,
                        '' AS question,
                        e.title,
                        e.audio_path,
                        s.start_time,
                        1 - (s.embedding <=> %s::vector) AS similarity
                    FROM segments s
                    JOIN episodes e ON e.id = s.episode_id
                    WHERE s.embedding IS NOT NULL
                    ORDER BY s.embedding <=> %s::vector
                    LIMIT %s
                """, (qv_list, qv_list, top_k))
            rows = cur.fetchall()
            # Mark as segment source so downstream can distinguish
            results = []
            for r in rows:
                d = dict(r)
                d["_source"] = "segment"
                results.append(d)
            return results
    except Exception as e:
        logger.warning("Segment vector search failed: %s", e)
        return []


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


def _hybrid_search(question: str, q_vec, top_k: int, korado_only: bool):
    """Hybrid search: QA vector + QA keyword + raw segment vector, fused with RRF.

    Three sources give maximum coverage:
    - QA pairs (explicit host→Korado pairs)
    - Keyword search on QA pairs (exact phrase matches)
    - Raw segment embeddings (narrative, opinions, anything not in Q&A form)
    """
    
    # 1. Vector search results
    vector_results = []
    with get_db_cursor() as cur:
        qv_list = q_vec.tolist()
        
        if korado_only:
            # Only return QA pairs from episodes where speaker diarization
            # filtered to the guest (Korado) — ensuring answers are his alone.
            cur.execute("""
                SELECT
                    qa.id,
                    qa.episode_id,
                    qa.question,
                    qa.answer,
                    e.title,
                    e.audio_path,
                    1 - (qa.embedding <=> %s::vector) as similarity
                FROM qa_pairs qa
                JOIN episodes e ON e.id = qa.episode_id
                WHERE qa.embedding IS NOT NULL
                  AND e.speaker_filtered = TRUE
                ORDER BY qa.embedding <=> %s::vector
                LIMIT %s
            """, (qv_list, qv_list, top_k))
        else:
            cur.execute("""
                SELECT
                    qa.id,
                    qa.episode_id,
                    qa.question,
                    qa.answer,
                    e.title,
                    e.audio_path,
                    1 - (qa.embedding <=> %s::vector) as similarity
                FROM qa_pairs qa
                JOIN episodes e ON e.id = qa.episode_id
                WHERE qa.embedding IS NOT NULL
                ORDER BY qa.embedding <=> %s::vector
                LIMIT %s
            """, (qv_list, qv_list, top_k))
        
        vector_results = cur.fetchall()
    
    # 2. Full-text keyword search using PostgreSQL tsvector
    keyword_results = []
    with get_db_cursor() as cur:
        # Use Croatian text search configuration
        cur.execute("""
            SELECT 
                qa.id,
                qa.episode_id,
                qa.question,
                qa.answer,
                e.title,
                e.audio_path,
                ts_rank(
                    to_tsvector('simple', qa.question || ' ' || qa.answer), 
                    plainto_tsquery('simple', %s)
                ) as rank
            FROM qa_pairs qa
            JOIN episodes e ON e.id = qa.episode_id
            WHERE to_tsvector('simple', qa.question || ' ' || qa.answer) @@ 
                  plainto_tsquery('simple', %s)
            ORDER BY rank DESC
            LIMIT %s
        """, (question, question, top_k))
        keyword_results = cur.fetchall()
    
    # 3. Raw segment vector search (captures narrative not in Q&A pairs)
    segment_results = _segment_vector_search(q_vec, top_k, korado_only)

    # 4. Merge using Reciprocal Rank Fusion (RRF)
    # RRF formula: score(d) = sum(1 / (k + rank(d))) where k=60 is standard
    # Weights: 55% QA vector, 25% segment vector, 20% keyword
    k = 60
    scores = {}

    for rank, result in enumerate(vector_results, start=1):
        rid = ("qa", result["id"])
        scores[rid] = scores.get(rid, 0) + (1.0 / (k + rank)) * 0.55

    for rank, result in enumerate(keyword_results, start=1):
        rid = ("qa", result["id"])
        scores[rid] = scores.get(rid, 0) + (1.0 / (k + rank)) * 0.20

    for rank, result in enumerate(segment_results, start=1):
        rid = ("seg", result["id"])
        scores[rid] = scores.get(rid, 0) + (1.0 / (k + rank)) * 0.25

    # Merge results — use composite (source, id) keys to avoid collisions between
    # qa_pairs and segments tables (both use sequential integer IDs starting at 1)
    merged = []
    seen_ids = set()

    for result in vector_results + keyword_results + segment_results:
        source = result.get("_source", "qa")
        rid = (source, result["id"])
        if rid not in seen_ids:
            seen_ids.add(rid)
            merged.append(result)

    # Sort by RRF score using composite key
    merged.sort(key=lambda x: scores.get((x.get("_source", "qa"), x["id"]), 0), reverse=True)

    logger.debug(f"Hybrid search: {len(vector_results)} vector + {len(keyword_results)} keyword + {len(segment_results)} segment = {len(merged)} merged")
    return merged[:top_k]

def _generate_suggestions(question: str, answer: str) -> list:
    """Generate 3 follow-up questions based on the Q&A exchange."""
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return []
    try:
        import anthropic as _anthropic
        client = _anthropic.Anthropic(api_key=api_key)
        msg = client.messages.create(
            model=os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001"),
            max_tokens=200,
            messages=[{"role": "user", "content": (
                f"Na temelju ovog pitanja i odgovora, predloži točno 3 kratka follow-up pitanja na hrvatskom jeziku. "
                f"Vrati SAMO JSON array s 3 stringa, bez objašnjenja.\n\n"
                f"Pitanje: {question}\nOdgovor: {answer[:400]}"
            )}],
        )
        raw = msg.content[0].text.strip()
        match = re.search(r'\[.*\]', raw, re.DOTALL)
        if match:
            suggestions = json.loads(match.group(0))
            return [s for s in suggestions if isinstance(s, str)][:3]
    except Exception as e:
        logger.debug("Suggestions generation failed: %s", e)
    return []


def ask(question: str, korado_only: bool | None = None, session_id: str = "default") -> Dict:
    """
    Answer a question using hybrid search (vector + keyword) with Redis caching.
    OPTIMIZATIONS:
    - Redis caching: <10ms for repeated queries (vs 8-12s)
    - Hybrid search: Vector + full-text for better accuracy
    - Model routing: 3B for simple, 8B for complex queries
    """
    if korado_only is None:
        korado_only = DEFAULT_KORADO_ONLY

    # Load conversation memory
    try:
        from .agentic_rag_simple import memory as _memory
        conversation_context = _memory.get_context_summary(session_id) if session_id != "default" else None
    except Exception:
        _memory = None
        conversation_context = None

    # OPTIMIZATION: Check Redis cache first (skip for session-aware queries)
    cache_key = None
    if redis_client and not conversation_context:
        # Only cache stateless queries — conversation-aware queries must not use stale cached answers
        cache_key = f"qa:v2:{hashlib.md5((question + str(korado_only)).encode()).hexdigest()}"
        try:
            cached = redis_client.get(cache_key)
            if cached:
                logger.info(f"Cache HIT for question (took <1ms)")
                return json.loads(cached)
        except Exception as e:
            logger.warning(f"Cache read error: {e}")
    
    logger.info(f"Cache MISS - Processing question (korado_only={korado_only}): {question}")
    
    try:
        # Check if we have any embeddings
        with get_db_cursor() as cur:
            cur.execute("SELECT COUNT(*) as cnt FROM qa_pairs WHERE embedding IS NOT NULL")
            count = cur.fetchone()['cnt']
            
        if count == 0:
            logger.warning("No embeddings found, building index...")
            bi = build_index(korado_only=korado_only)
            if not bi.get("built"):
                return {
                    "answer": "Nema izgrađenog indeksa i nema QA parova.",
                    "confidence": "n/a",
                    "sources": []
                }
        intent = _classify_query_intent(question)
        retrieval_mode = "summary" if intent in ("summary", "overview", "explanation") else "factual"
        logger.info("Detected query intent: %s (mode=%s)", intent, retrieval_mode)

        # High improvement: HyDE expansion (improves recall on ambiguous queries)
        expanded = _expand_query_with_hyde(question)

        # Generate query variants
        queries = _rewrite_queries(expanded)
        logger.info(f"Generated {len(queries)} query variants")
        
        # Embed all queries
        q_vecs = _embed_texts(queries, prefix="query")
        primary_q_vec = q_vecs[0]
        
        # OPTIMIZATION: Use hybrid search (vector + keyword) for better retrieval
        cand_results = []
        for qv in q_vecs:
            hybrid_results = _hybrid_search(question, qv, TOP_K * 2, korado_only)
            cand_results.extend(hybrid_results)
        
        # Remove duplicates (keep first occurrence) — composite key avoids QA/segment collisions
        seen_ids = set()
        unique_cands = []
        for r in cand_results:
            rid = (r.get("_source", "qa"), r["id"])
            if rid not in seen_ids:
                seen_ids.add(rid)
                unique_cands.append(r)
        
        episode_hint = _extract_episode_hint(question)

        if episode_hint:
            hinted = [r for r in unique_cands if str(r.get("episode_id")) == episode_hint]
            if hinted:
                unique_cands = hinted
                logger.info("Episode hint %s applied (%d candidates)", episode_hint, len(unique_cands))
            else:
                _log_low_quality(
                    question,
                    intent,
                    "episode_hint_missing",
                    [],
                    {"episode_hint": episode_hint}
                )
                result = {
                    "answer": f"Tu epizodu još nisam imao prilike obraditi, ili je broj netočan. Dostupne epizode možeš vidjeti u gornjem izborniku — pitaj me o nekoj od njih!",
                    "confidence": "n/a",
                    "sources": [],
                    "validation": None,
                }
                if redis_client and cache_key:
                    try:
                        redis_client.setex(cache_key, 1800, json.dumps(result))
                    except Exception:
                        pass
                return result

        # OPINION INTENT: prioritise knowledge_facts over QA retrieval
        if intent == "opinion":
            try:
                from .knowledge_extract import get_knowledge_by_embedding
                k_facts_opinion = get_knowledge_by_embedding(primary_q_vec, limit=8)
                if len(k_facts_opinion) >= 3:
                    korado_name = os.getenv("KORADO_NAME", "Korado")
                    opinion_system = (
                        f"Ti si {korado_name}. Korisnik pita za tvoj osobni stav ili mišljenje.\n"
                        "Odgovaraj ISKLJUČIVO na temelju priloženih stavova i činjenica iz epizoda.\n"
                        "PRAVILA:\n"
                        "- Svaki stav mora biti ukorijenjen u konkretnoj izjavi: 'Rekao sam da...', 'U epizodi sam govorio o...'\n"
                        "- Razlikuj što si eksplicitno izrekao od onoga što interpretiraš\n"
                        "- Nema generičkih fraza — samo konkretni stavovi iz izvora\n"
                        "- Ako stav nije pokriven izvorima: 'Nisam to eksplicitno obradio u epizodama'\n"
                        "- Na kraju naznači: Sigurnost — Visoka / Srednja / Niska\n"
                        "Odgovaraj u prvom licu, NA HRVATSKOM JEZIKU, latiničnim pismom."
                    )
                    facts_lines = [
                        f"- [{f['fact_type'].upper()}] {f['statement']}"
                        for f in k_facts_opinion
                    ]
                    conv_prefix = f"[Kontekst: {conversation_context}]\n\n" if conversation_context else ""
                    opinion_user = _latin(
                        f"{conv_prefix}Pitanje: {question}\n\n"
                        f"Moji stavovi i iskustva:\n" + "\n".join(facts_lines)
                    )
                    opinion_answer = _generate(opinion_system, opinion_user)
                    opinion_suggestions = []
                    import concurrent.futures as _cf2
                    try:
                        opinion_suggestions = _cf2.ThreadPoolExecutor(max_workers=1).submit(
                            _generate_suggestions, question, opinion_answer
                        ).result(timeout=4.0)
                    except Exception:
                        pass
                    if _memory and session_id != "default":
                        try:
                            _memory.save_turn(session_id, question, opinion_answer, [], [])
                        except Exception:
                            pass
                    # Log trace
                    try:
                        with get_db_cursor() as _cur:
                            _cur.execute(
                                "INSERT INTO query_traces (session_id, question, answer, intent, top_similarity, confidence, llm_backend, cache_hit) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                                (session_id, question, opinion_answer[:2000], "opinion", 1.0, "utemeljeno (opinion)", os.getenv("LLM_BACKEND","ollama"), False)
                            )
                    except Exception:
                        pass
                    return {
                        "answer": opinion_answer,
                        "confidence": "utemeljeno (opinion)",
                        "sources": [],
                        "suggestions": opinion_suggestions,
                    }
            except Exception as _oe:
                logger.debug("Opinion fast-path failed, falling through: %s", _oe)
            # Fall through to standard retrieval if facts insufficient

        # SUMMARY INTENT: fetch segments chronologically, bypass similarity threshold
        if intent == "summary":
            # Detect if user wants ALL episodes summarized
            q_lower = question.lower()
            all_episodes_requested = any(w in q_lower for w in ["sve epizode", "sve episode", "svim epizodama", "all episodes", "sve"])

            # Fetch all available episode IDs
            all_episode_ids = []
            try:
                with get_db_cursor() as cur:
                    if korado_only:
                        cur.execute("SELECT id, title FROM episodes WHERE speaker_filtered = TRUE ORDER BY id ASC")
                    else:
                        cur.execute("SELECT id, title FROM episodes WHERE status = 'completed' ORDER BY id ASC")
                    all_episode_ids = [dict(r) for r in cur.fetchall()]
            except Exception:
                pass

            if episode_hint:
                target_ids = [{"id": int(episode_hint), "title": f"Epizoda {episode_hint}"}]
            elif all_episodes_requested or len(all_episode_ids) > 1:
                target_ids = all_episode_ids
            else:
                target_ids = all_episode_ids  # single or empty

            # Fast path: use pre-computed stored summaries when available
            if target_ids and len(target_ids) == 1:
                # Single-episode summary: check episode_summaries table first
                try:
                    with get_db_cursor() as cur:
                        cur.execute(
                            "SELECT summary_long FROM episode_summaries WHERE episode_id = %s",
                            (target_ids[0]["id"],)
                        )
                        row = cur.fetchone()
                    if row and row["summary_long"]:
                        logger.info("Using pre-computed summary for episode %d", target_ids[0]["id"])
                        if _memory and session_id != "default":
                            try:
                                _memory.save_turn(session_id, question, row["summary_long"], [], [])
                            except Exception:
                                pass
                        return {
                            "answer": row["summary_long"],
                            "confidence": "utemeljeno (summary)",
                            "sources": [{"title": target_ids[0]["title"], "score": 1.0, "url": "", "hhmm": ""}],
                            "suggestions": [],
                        }
                except Exception as _se:
                    logger.debug("Stored summary lookup failed: %s", _se)

            elif target_ids and len(target_ids) > 1:
                # All-episodes summary: check if all have stored summaries
                try:
                    with get_db_cursor() as cur:
                        cur.execute("""
                            SELECT e.title, es.summary_long
                            FROM episode_summaries es
                            JOIN episodes e ON e.id = es.episode_id
                            WHERE es.summary_long IS NOT NULL
                            ORDER BY e.id ASC
                        """)
                        stored = cur.fetchall()
                    if len(stored) == len(all_episode_ids) and stored:
                        stored_context = "\n\n".join(
                            f"=== {s['title']} ===\n{s['summary_long']}" for s in stored
                        )
                        korado_name = os.getenv("KORADO_NAME", "Korado")
                        all_sys = (
                            f"Ti si {korado_name}. Na temelju sažetaka svih tvojih epizoda napiši strukturirani pregled.\n"
                            "PRAVILA:\n"
                            "- Navodi KONKRETNE teme i stavove iz epizoda — bez generičkih izjava\n"
                            "- Za svaku tvrdnju naznači iz koje epizode dolazi\n"
                            "- Razlikuj što si eksplicitno rekao od interpretacije\n"
                            "- Koristi format: Teme / Konkretni stavovi / Ograničenja\n"
                            "Odgovaraj u prvom licu, NA HRVATSKOM JEZIKU, latiničnim pismom."
                        )
                        all_user = f"Sažeci epizoda:\n{stored_context}"
                        all_answer = _generate(all_sys, all_user)
                        if _memory and session_id != "default":
                            try:
                                _memory.save_turn(session_id, question, all_answer, [], [])
                            except Exception:
                                pass
                        return {
                            "answer": all_answer,
                            "confidence": "utemeljeno (summary)",
                            "sources": [{"title": s["title"], "score": 1.0, "url": "", "hhmm": ""} for s in stored],
                            "suggestions": [],
                        }
                except Exception as _ase:
                    logger.debug("All-episodes stored summary lookup failed: %s", _ase)

            if target_ids:
                all_contexts = []
                all_picked = []
                all_cites = []
                for ep in target_ids:
                    segs = _fetch_segments_chronological(ep["id"], max(5, SUMMARY_CHRON_LIMIT // len(target_ids)), korado_only)
                    if segs:
                        ep_title = segs[0].get("title", ep.get("title", f"Epizoda {ep['id']}"))
                        ep_audio = segs[0].get("audio_path", "")
                        picked_ep, _, cites_ep, ctx_ep, _ = _build_chronological_summary_context(segs, ep_title, ep_audio)
                        all_contexts.append(f"=== {ep_title} ===\n{ctx_ep}")
                        all_picked.extend(picked_ep)
                        all_cites.extend(cites_ep)

                if all_contexts:
                    picked, sims, md_cites, context, top_sim = all_picked, [1.0]*len(all_picked), all_cites, "\n\n".join(all_contexts), 1.0
                    korado_name = os.getenv("KORADO_NAME", "Korado")
                    is_multi = len(target_ids) > 1
                    system = (
                        f"Ti si {korado_name}. Korisnik traži {'sažetak svih epizoda' if is_multi else 'sažetak epizode'} podcastu. "
                        f"Na temelju transkripta{'a' if is_multi else ''}, napiši strukturiran sažetak: "
                        f"koje teme su obrađene, koji stavovi su izrečeni i koja je bila glavna poruka{'svake epizode' if is_multi else ''}. "
                        f"{'Za svaku epizodu napiši poseban odjeljak s naslovom.' if is_multi else ''} "
                        f"Odgovaraj NA HRVATSKOM JEZIKU u prvom licu. "
                        f"Ne izmišljaj ništa što nije u transkriptu."
                    )
                    user = _latin(f"Zahtjev: {question}\n\nTranskripti (kronološki):\n{context}")
                    mode = os.getenv("INFERENCE_MODE", "hybrid")
                    answer = _generate(system, user, use_sft=mode in ("sft", "hybrid"))
                    validation = _validate_answer(answer, picked)
                    result = {
                        "answer": answer,
                        "confidence": "utemeljeno (summary)",
                        "sources": md_cites,
                        "validation": validation,
                    }
                    if redis_client and cache_key:
                        try:
                            redis_client.setex(cache_key, 3600, json.dumps(result))
                        except Exception:
                            pass
                    return result

        if not unique_cands:
            _log_low_quality(question, intent, "no_candidates", [])
            return {
                "answer": "Hmm, o tome konkretno nisam puno govorio u epizodama koje su trenutno dostupne. Pokušaj pitanje postaviti drugačije ili pitaj o nekoj specifičnoj temi iz epizode.",
                "confidence": "slabo utemeljeno",
                "sources": []
            }
        
        logger.info(f"Found {len(unique_cands)} unique candidates")
        
        # Re-embed candidates for downstream selection
        cand_texts = [f"{c['answer']}\n\n[Pitanje]: {c['question']}" for c in unique_cands]
        cand_vecs = _embed_texts(cand_texts, prefix="passage")
        
        md_cites: List[Dict] = []
        if retrieval_mode == "summary":
            picked, sims, md_cites, context, top_sim = _build_summary_context(unique_cands, cand_vecs, primary_q_vec)
        else:
            picked, sims, md_cites, context, top_sim = _build_factual_context(question, unique_cands, cand_vecs, primary_q_vec)

        if not picked:
            _log_low_quality(question, intent, "no_context_after_selection", sims)
            return {
                "answer": "Nisam siguran da imam dobar odgovor na to — materijal koji imam ne pokriva tu temu dovoljno dobro. Možda sam o tome govorio u nekoj epizodi koja još nije indeksirana.",
                "confidence": "slabo utemeljeno",
                "sources": md_cites,
                "validation": None,
            }

        # Determine confidence with intent-aware thresholds
        if retrieval_mode == "summary":
            weak_thr = SUMMARY_CONF_WEAK
            strong_thr = SUMMARY_CONF_STRONG
        else:
            weak_thr = CONF_WEAK
            strong_thr = CONF_STRONG

        confidence = (
            "jako utemeljeno" if top_sim >= strong_thr else
            "utemeljeno" if top_sim >= weak_thr else
            "slabo utemeljeno"
        )

        logger.info("Top similarity: %.3f (mode=%s, confidence=%s)", top_sim, retrieval_mode, confidence)

        if top_sim < weak_thr:
            _log_low_quality(
                question,
                intent,
                "weak_similarity",
                sims,
                {"top_sim": round(top_sim, 3), "mode": retrieval_mode}
            )

        min_required = max(MIN_SIM_THRESHOLD, weak_thr)

        if FAST_FAIL_ON_WEAK and top_sim < min_required and retrieval_mode != "summary":
            korado_name = os.getenv("KORADO_NAME", "Korado")
            answer = f"O tome nisam detaljno govorio u epizodama koje su trenutno dostupne. Pokušaj konkretnije pitanje — možda sam to dotaknuo u nekom drugom kontekstu ili u epizodi koja još nije indeksirana."
            _log_low_quality(
                question,
                intent,
                "below_min_similarity",
                sims,
                {"top_sim": round(top_sim, 3), "mode": retrieval_mode}
            )
            validation = _validate_answer(answer, picked)
            result = {
                "answer": answer,
                "confidence": f"{confidence} (top_sim={top_sim:.3f})",
                "sources": md_cites,
                "validation": validation,
            }
            if redis_client and cache_key:
                try:
                    redis_client.setex(cache_key, 3600, json.dumps(result))
                except Exception:
                    pass
            return result

        # Generate answer using LLM
        mode = os.getenv("INFERENCE_MODE", "hybrid")
        use_sft = mode in ("sft", "hybrid")
        
        korado_name = os.getenv("KORADO_NAME", "Korado")
        system = (
            f"Ti si {korado_name}. Odgovaraš isključivo na temelju onoga što si stvarno rekao u podcast epizodama.\n"
            "\n# KRITIČNA PRAVILA\n"
            "\n1. NEMA GENERIČKIH IZJAVA. Svaka tvrdnja mora biti konkretna i vezana za stvarni sadržaj izvora."
            " Zabranjene su fraze poput 'živimo u vremenu promjena', 'tehnologija se brzo razvija',"
            " 'ovo je važno za budućnost'. Ako nema konkretnog izvora za tvrdnju — ne izriči je.\n"
            "\n2. UTEMELJENOST U IZVORIMA. Kad parafraziraš nešto što si rekao, koristi:"
            " 'U jednoj epizodi sam rekao da...', 'Konkretno, spominjao sam...', 'Na temelju onoga što sam govorio o [tema]...'."
            " Ako ne postoji izvor koji podupire tvrdnju — reci to jasno.\n"
            "\n3. RAZLIKOVANJE ČINJENICA I TUMAČENJA."
            " Što je stvarno izrečeno u epizodi — navedi kao činjenicu."
            " Što interpretiraš ili zaključuješ — označi jasno: 'Moje tumačenje je...' ili 'Zaključujem da...'.\n"
            "\n4. NEMA HALUCINACIJA. Ne izmišljaj događaje, ne uvodi vanjsko znanje, ne preuveličavaj."
            " Ako nisi siguran: 'Nisam to eksplicitno obradio u epizodama.'\n"
            "\n5. KONKRETAN STIL. Kratke, izravne rečenice. Bez filozofskog tona, bez dugih apstraktnih paragrafima."
            " Umjesto 'Vjerujem u važnost fokusa' — napiši 'Govorio sam o mRNA tehnologiji kao primjeru disruptivne promjene...'\n"
            "\n6. GRAMATIKA. Svaka rečenica mora biti gramatički potpuna i ispravna na hrvatskom jeziku."
            " Nikad ne ostavljaj rečenicu bez predikata. Primjer loše rečenice: 'Privatne kompanije ne glede na kvalifikacije'."
            " Ispravno: 'Privatne kompanije ne gledaju na formalne kvalifikacije.'\n"
            "\n6. IDENTITET: Nikad ne govori 'Kao AI...' ili 'Kao jezični model...'. Ti si živa osoba čiji su"
            f" stavovi zabilježeni u podcastima. Govori u prvom licu.\n"
            "\n# FORMAT ODGOVORA (obavezno)\n"
            "\n## Ključne teme (temeljeno na epizodama)\n"
            "- Za svaku relevantnu temu: što si konkretno rekao + zašto je važno\n"
            "\n## Konkretni stavovi\n"
            "- Citat ili parafraza iz epizode + kontekst (koja epizoda / tema)\n"
            "\n## Moje tumačenje\n"
            "- Jasno odvojeno od činjenica — što zaključuješ ili interpretiraš\n"
            "\n## Ograničenja odgovora\n"
            "- Što nije pokriveno u dostupnim epizodama\n"
            "\n## Sigurnost odgovora\n"
            "- Visoka (više izvora) / Srednja (djelomično pokriveno) / Niska (pretežno interpretacija)\n"
            "\nJEZIK: Odgovaraj NA HRVATSKOM JEZIKU, latiničnim pismom."
        )
        # Enrich with structured knowledge facts
        knowledge_section = ""
        try:
            from .knowledge_extract import get_knowledge_by_embedding
            k_facts = get_knowledge_by_embedding(primary_q_vec, limit=5)
            if k_facts:
                lines = [f"- [{f['fact_type'].upper()}] {f['statement']} (epizoda: {f['episode_title']})" for f in k_facts]
                knowledge_section = "\n\nMoje poznate činjenice i stavovi:\n" + "\n".join(lines)
        except Exception:
            pass

        conv_prefix = f"[Kontekst razgovora: {conversation_context}]\n\n" if conversation_context and conversation_context != "Nova konverzacija" else ""
        user = _latin(f"{conv_prefix}Pitanje: {question}\n\nDostupni izvodi iz mojih epizoda:\n{context if context else '(nema podudarnih izvora)'}{knowledge_section}")
        
        answer = _generate(system, user, use_sft=use_sft)

        validation = _validate_answer(answer, picked)

        # Run suggestions concurrently — don't block the answer on them
        import concurrent.futures as _cf
        _suggestion_future = _cf.ThreadPoolExecutor(max_workers=1).submit(
            _generate_suggestions, question, answer
        )

        # Save turn to conversation memory
        if _memory and session_id != "default":
            try:
                _memory.save_turn(session_id, question, answer, [], [])
            except Exception:
                pass

        # Collect suggestions (with timeout so we never hang)
        try:
            suggestions = _suggestion_future.result(timeout=4.0)
        except Exception:
            suggestions = []

        result = {
            "answer": answer,
            "confidence": f"{confidence} (top_sim={top_sim:.3f})",
            "sources": md_cites,
            "validation": validation,
            "suggestions": suggestions,
        }

        # Log query trace (non-blocking, best-effort)
        try:
            with get_db_cursor() as _cur:
                _cur.execute("""
                    INSERT INTO query_traces
                        (session_id, question, answer, intent, top_similarity,
                         confidence, llm_backend, cache_hit)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    session_id,
                    question,
                    answer[:2000],
                    intent,
                    float(top_sim) if top_sim is not None else None,
                    result.get("confidence"),
                    os.getenv("LLM_BACKEND", "ollama"),
                    False,
                ))
        except Exception:
            pass  # trace logging must never block the answer

        # OPTIMIZATION: Cache the result in Redis for 1 hour
        if redis_client and cache_key:
            try:
                redis_client.setex(cache_key, 3600, json.dumps(result))
                logger.debug(f"Cached result for 1 hour")
            except Exception as e:
                logger.warning(f"Cache write error: {e}")

        return result
        
    except Exception as e:
        logger.error(f"Error in ask(): {e}", exc_info=True)
        raise
