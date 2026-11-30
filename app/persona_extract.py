"""
Persona extraction — cross-episode synthesis of Korado's recurring frames,
values, heuristics, mental models, and idioms.

Unlike `knowledge_extract.py` (per-episode facts), this module aggregates
across ALL episodes to surface patterns that repeat. The output populates
the `korado_principles` table and is injected into the system prompt so the
RAG layer can answer in Korado's voice even on under-covered topics.

Two-pass design:
  Pass 1 — candidates:  feed grouped knowledge_facts + summaries to Claude,
                        get raw candidate principles (over-generates).
  Pass 2 — consolidate: dedupe, merge near-duplicates, weight by support
                        count, drop low-evidence items.

Run via `scripts/build_persona.py`. Idempotent — UPSERT on (category, title).
"""
from __future__ import annotations

import os
import json
import re
import logging
from typing import List, Dict, Tuple

from .database import get_db_cursor, transaction

logger = logging.getLogger("korado.persona_extract")

GUEST_NAME = os.getenv("GUEST_NAME", "Korado")

VALID_CATEGORIES = ("frame", "value", "heuristic", "mental_model", "idiom")

_PASS1_SYSTEM = (
    "Ti si analitičar koji čita transkripte i stavove podcast gosta i izvlači "
    "OBRASCE — ponavljajuće okvire mišljenja, vrijednosti, heuristike, mentalne "
    "modele i idiome. Odgovaraš ISKLJUČIVO validnim JSON-om."
)

_PASS2_SYSTEM = (
    "Ti si urednik koji konsolidira listu kandidata u definitivnu listu "
    "Koradovih principa. Spajaš slične, brišeš slabe, dodjeljuješ pouzdanost. "
    "Odgovaraš ISKLJUČIVO validnim JSON-om."
)


def _build_pass1_prompt(grouped_facts: str, summaries: str, guest_name: str) -> str:
    return f"""Analiziraj činjenice i sažetke iz podcast emisija s gostom {guest_name}.
Tvoj zadatak: identificiraj OBRASCE — stvari koje se ponavljaju kroz više epizoda.

Za svaki obrazac napiši:
- "category": jedna od: "frame", "value", "heuristic", "mental_model", "idiom"
    * frame        = način postavljanja teme (npr. "Moć se ne nalazi gdje izgleda da se nalazi")
    * value        = što {guest_name} drži važnim (npr. "Skepsa prema centraliziranoj moći")
    * heuristic    = pravilo odlučivanja (npr. "Pogledaj tko ima logističku korist, ne tko ima ideološki")
    * mental_model = način analize svijeta (npr. "Imperiji propadaju kad istroše strateške rezerve")
    * idiom        = karakteristični izraz/fraza (npr. "grickati prema istoku")
- "title": kratki naslov (max 100 znakova) u prvom licu ako moguće
- "statement": 2-3 rečenice koje precizno opisuju obrazac, u prvom licu ({guest_name} govori)
- "evidence_count": koliko različitih činjenica/sažetaka podupire ovaj obrazac (1-N)
- "confidence": "high" / "medium" / "low"

PRAVILA:
1. Ne izmišljaj — samo ono što vidiš u materijalu
2. Obrazac mora imati **najmanje 2 različite potkrepe** osim ako je vrlo karakterističan idiom
3. Svaki obrazac mora biti jedinstven — ne ponavljaj istu ideju u različitim kategorijama
4. Cilj: 30-60 obrazaca ukupno
5. Statement mora zvučati kao da {guest_name} govori sebe, ne treća osoba

KARTICE TEMA (svaka sažima sve izjave o temi iz svih emisija):
{grouped_facts}

SAŽETCI EPIZODA:
{summaries}

Vrati JSON array (samo JSON):
[{{"category": "...", "title": "...", "statement": "...", "evidence_count": N, "confidence": "..."}}]"""


def _build_pass2_prompt(candidates_json: str, guest_name: str) -> str:
    return f"""Imam listu kandidata za Koradove principe. Konsolidiraj je:

1. SPOJI duplikate — ako dva kandidata izražavaju istu ideju različitim riječima, spoji u jedan; zbroji evidence_count
2. OBRIŠI slabe — bilo što s evidence_count < 2 i confidence != "high"
3. RAZVRSTAJ ispravno — ako je kandidat krivo kategoriziran, popravi
4. NORMALIZIRAJ statement u prvom licu ({guest_name} govori) — kratko, izravno, bez fluff-a

Cilj: 30-50 finalnih principa, distribuiranih kroz sve kategorije.

KANDIDATI:
{candidates_json}

Vrati JSON array istog formata, bez objašnjenja:
[{{"category": "...", "title": "...", "statement": "...", "evidence_count": N, "confidence": "..."}}]"""


def _call_claude(system: str, user: str, max_tokens: int = 4096, model_env: str = "PERSONA_MODEL") -> str:
    """Single Claude call (BUILD_MODEL, medium effort)."""
    from . import llm
    return llm.complete(user, system, max_tokens=max_tokens, effort="medium", build=True)


def _parse_json_array(raw: str) -> List[Dict]:
    match = re.search(r"\[.*\]", raw, re.DOTALL)
    if not match:
        return []
    try:
        items = json.loads(match.group(0))
    except json.JSONDecodeError as e:
        logger.warning("JSON parse failed: %s", e)
        return []
    return [i for i in items if isinstance(i, dict)]


def _validate_principle(item: Dict) -> Dict | None:
    cat = item.get("category", "").strip().lower()
    if cat not in VALID_CATEGORIES:
        return None
    title = (item.get("title") or "").strip()
    statement = (item.get("statement") or "").strip()
    if len(title) < 4 or len(title) > 160:
        return None
    if len(statement) < 15:
        return None
    try:
        ev = int(item.get("evidence_count", 1))
    except (TypeError, ValueError):
        ev = 1
    return {
        "category": cat,
        "title": title[:160],
        "statement": statement[:1200],
        "evidence_count": max(1, ev),
        "confidence": item.get("confidence", "medium"),
    }


def _gather_corpus() -> Tuple[str, str]:
    """Pass-1 input: every topic card + every episode's short summary.

    The old version fed raw knowledge_facts cut at 40k chars — alphabetical by
    topic, so only ~6% of facts (topics up to "Atl...") ever reached the model.
    Topic cards already condense ALL facts per theme, so the whole corpus now
    fits (~70 cards + 90 short summaries, well under the context window).
    """
    with get_db_cursor() as cur:
        cur.execute("SELECT title, card, fact_count FROM topic_cards ORDER BY fact_count DESC")
        cards = cur.fetchall()
        if cards:
            grouped_facts = "\n\n".join(
                f"## {c['title']} ({c['fact_count']} izjava)\n{c['card']}" for c in cards
            )
        else:
            raise RuntimeError(
                "Nema kartica tema — prvo pokreni `make knowledge` (ili --only cards)."
            )
        cur.execute(
            """
            SELECT e.title, COALESCE(s.summary_short, left(s.summary_long, 600)) AS summary
            FROM episodes e JOIN episode_summaries s ON s.episode_id = e.id
            ORDER BY e.air_date NULLS LAST, e.id
            """
        )
        summaries = "\n".join(f"- {r['title']}: {r['summary']}" for r in cur.fetchall() if r["summary"])
    return grouped_facts, summaries


def _embed_principles(principles: List[Dict]) -> List[Dict]:
    if not principles:
        return principles
    try:
        # Reuse the app's shared, cached embedding model via rag._embed_texts —
        # same model + prefix handling as queries, and crucially NOT a second
        # in-memory copy of the model (BGE-M3 is ~2.2GB; a second copy alongside
        # the serving model OOMs this host). Dimension therefore always matches
        # the qa/segment vectors, so persona retrieval stays in one space.
        from . import rag
        texts = [f"{p['title']}: {p['statement']}" for p in principles]
        embeddings = rag._embed_texts(texts, prefix="passage")
        for p, emb in zip(principles, embeddings):
            p["embedding"] = emb.tolist()
    except Exception as e:
        logger.warning("Principle embedding failed: %s", e)
    return principles


def _upsert_principles(principles: List[Dict]) -> int:
    if not principles:
        return 0
    from .text_utils import to_latin
    inserted = 0
    with transaction() as cur:
        # Full rebuild: the previous set was distilled from ~6% of the corpus.
        cur.execute("DELETE FROM korado_principles")
        for p in principles:
            weight = float(p.get("evidence_count", 1))
            if p.get("confidence") == "low":
                weight *= 0.5
            elif p.get("confidence") == "high":
                weight *= 1.5
            cur.execute(
                """
                INSERT INTO korado_principles
                    (category, title, statement, weight, embedding, updated_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (category, title) DO UPDATE SET
                    statement = EXCLUDED.statement,
                    weight = EXCLUDED.weight,
                    embedding = EXCLUDED.embedding,
                    updated_at = NOW()
                RETURNING (xmax = 0) AS inserted
                """,
                (
                    p["category"],
                    to_latin(p["title"]),
                    to_latin(p["statement"]),
                    weight,
                    p.get("embedding"),
                ),
            )
            row = cur.fetchone()
            if row and row.get("inserted"):
                inserted += 1
    return inserted


def build_persona() -> Dict:
    """Run the full two-pass extraction. Returns a summary dict."""
    logger.info("Gathering corpus (knowledge_facts + summaries)...")
    grouped_facts, summaries = _gather_corpus()
    if not grouped_facts.strip():
        return {"status": "no_facts", "principles": 0}

    logger.info("Pass 1: candidate extraction (Claude)...")
    pass1_raw = _call_claude(
        system=_PASS1_SYSTEM,
        user=_build_pass1_prompt(grouped_facts, summaries, GUEST_NAME),
        max_tokens=32000,
    )
    candidates = [
        v for v in (_validate_principle(i) for i in _parse_json_array(pass1_raw))
        if v is not None
    ]
    logger.info("Pass 1 produced %d valid candidates", len(candidates))
    if not candidates:
        return {"status": "no_candidates", "principles": 0}

    logger.info("Pass 2: consolidation (Claude)...")
    pass2_raw = _call_claude(
        system=_PASS2_SYSTEM,
        user=_build_pass2_prompt(json.dumps(candidates, ensure_ascii=False), GUEST_NAME),
        max_tokens=32000,
    )
    finals = [
        v for v in (_validate_principle(i) for i in _parse_json_array(pass2_raw))
        if v is not None
    ]
    logger.info("Pass 2 produced %d final principles", len(finals))
    if not finals:
        finals = candidates

    finals = _embed_principles(finals)
    new_count = _upsert_principles(finals)

    by_cat: Dict[str, int] = {}
    for p in finals:
        by_cat[p["category"]] = by_cat.get(p["category"], 0) + 1

    return {
        "status": "ok",
        "principles": len(finals),
        "newly_inserted": new_count,
        "by_category": by_cat,
    }


def get_principles_by_embedding(query_vec, limit: int = 8) -> List[Dict]:
    """Retrieve principles closest to a query — used by RAG."""
    try:
        with get_db_cursor() as cur:
            cur.execute(
                """
                SELECT category, title, statement, weight,
                       1 - (embedding <=> %s::vector) AS similarity
                FROM korado_principles
                WHERE embedding IS NOT NULL
                ORDER BY embedding <=> %s::vector
                LIMIT %s
                """,
                (query_vec.tolist(), query_vec.tolist(), limit),
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.warning("Principles embedding search failed: %s", e)
        return []


def get_top_principles(per_category: int = 5) -> List[Dict]:
    """Return highest-weight principles per category — used as the always-on prompt block."""
    try:
        with get_db_cursor() as cur:
            cur.execute(
                """
                SELECT category, title, statement, weight FROM (
                    SELECT category, title, statement, weight,
                           ROW_NUMBER() OVER (PARTITION BY category ORDER BY weight DESC, created_at) AS rn
                    FROM korado_principles
                ) t
                WHERE rn <= %s
                ORDER BY category, weight DESC
                """,
                (per_category,),
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.warning("get_top_principles failed: %s", e)
        return []


def list_all_principles() -> List[Dict]:
    """All principles, ordered by category and weight — admin UI."""
    try:
        with get_db_cursor() as cur:
            cur.execute(
                """
                SELECT id, category, title, statement, weight, created_at, updated_at
                FROM korado_principles
                ORDER BY category, weight DESC, title
                """
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.warning("list_all_principles failed: %s", e)
        return []


def update_principle(pid: int, fields: Dict) -> bool:
    allowed = {"category", "title", "statement", "weight"}
    sets = []
    params = []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = %s")
            params.append(v)
    if not sets:
        return False
    sets.append("updated_at = NOW()")
    params.append(pid)
    try:
        with get_db_cursor() as cur:
            cur.execute(
                f"UPDATE korado_principles SET {', '.join(sets)} WHERE id = %s",
                params,
            )
            return cur.rowcount > 0
    except Exception as e:
        logger.warning("update_principle failed: %s", e)
        return False


def delete_principle(pid: int) -> bool:
    try:
        with get_db_cursor() as cur:
            cur.execute("DELETE FROM korado_principles WHERE id = %s", (pid,))
            return cur.rowcount > 0
    except Exception as e:
        logger.warning("delete_principle failed: %s", e)
        return False
