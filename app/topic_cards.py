"""Topic cards — what Korado says about a theme across ALL episodes.

Build (offline, scripts/build_topic_cards.py):
  1. load every knowledge_fact with its embedding and the episode air date
  2. cluster by embedding (k-means on unit vectors ≈ cosine)
  3. per cluster, the model writes one card: stance, arguments, how the view
     moved over time (dated), tensions, what is not covered
  4. replace the topic_cards table in one transaction

Query time: get_cards(query_vec) returns the closest cards. They give the
answer model the whole arc of a theme, which isolated retrieved clips cannot.
"""
from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List

from datetime import date as _date

import numpy as np

from .database import get_db_cursor, transaction
from .text_utils import to_latin

logger = logging.getLogger("korado.topic_cards")

GUEST_NAME = os.getenv("GUEST_NAME", "Korado")
MIN_CLUSTER = 6

_SYSTEM = (
    "Ti si urednik baze znanja podcasta Explora. Iz popisa izjava gosta pišeš "
    "jednu karticu teme. Pišeš u trećem licu, točno, bez izmišljanja; svaka "
    "tvrdnja mora se oslanjati na navedene izjave. Hrvatski, latinica."
)


def _tag(text: str, name: str) -> str:
    m = re.search(rf"<{name}>(.*?)</{name}>", text, re.DOTALL)
    return m.group(1).strip() if m else ""


def _load_facts() -> List[Dict]:
    with get_db_cursor() as cur:
        cur.execute(
            """
            SELECT kf.id, kf.episode_id, kf.fact_type, kf.topic, kf.statement,
                   kf.embedding, e.title, e.air_date
            FROM knowledge_facts kf
            JOIN episodes e ON e.id = kf.episode_id
            WHERE kf.embedding IS NOT NULL AND kf.confidence IN ('high', 'medium')
            """
        )
        return [dict(r) for r in cur.fetchall()]


def _cluster(vecs: np.ndarray, k: int) -> np.ndarray:
    from sklearn.cluster import KMeans
    km = KMeans(n_clusters=k, n_init=4, random_state=7)
    return km.fit_predict(vecs)


def _card_prompt(facts: List[Dict]) -> str:
    lines = []
    for f in sorted(facts, key=lambda x: (x["air_date"] is None, x["air_date"] or _date.min,
                                          x["title"], x["id"])):
        d = f["air_date"].isoformat() if f["air_date"] else f["title"]
        lines.append(f"- [{d}] ({f['fact_type']}; tema: {f['topic']}) {f['statement']}")
    return (
        f"Izjave gosta {GUEST_NAME} iz više emisija, poredane po datumu emisije:\n"
        + "\n".join(lines)
        + "\n\nNapiši karticu teme. Vrati točno:\n"
        "<naslov>2-6 riječi, naziv teme</naslov>\n"
        "<kljucne_rijeci>5-10 ključnih riječi odvojenih zarezom</kljucne_rijeci>\n"
        "<kartica>Markdown, 200-450 riječi, ovi odjeljci:\n"
        f"**Stav** — što {GUEST_NAME} u biti misli o temi (2-4 rečenice).\n"
        "**Argumenti i primjeri** — glavni razlozi i konkretni primjeri koje navodi.\n"
        "**Kroz vrijeme** — kako se stav razvijao, s datumima emisija (samo ako ima razvoja).\n"
        "**Napetosti** — proturječja ili otvorena pitanja (izostavi ako ih nema).\n"
        "**Kako razmišlja o ovome** — obrazac razmišljanja koji se vidi iz izjava.</kartica>"
    )


def _write_card(facts: List[Dict]) -> Dict | None:
    from . import llm
    try:
        raw = llm.complete(_card_prompt(facts), _SYSTEM, max_tokens=8000,
                           effort="low", build=True)
    except Exception as e:
        logger.warning("Card generation failed: %s", e)
        return None
    title = to_latin(_tag(raw, "naslov"))[:120]
    card = to_latin(_tag(raw, "kartica"))
    if not title or len(card) < 150:
        logger.warning("Malformed card for cluster of %d facts", len(facts))
        return None
    dates = sorted(f["air_date"] for f in facts if f["air_date"])
    return {
        "title": title,
        "card": card,
        "keywords": [k.strip() for k in to_latin(_tag(raw, "kljucne_rijeci")).split(",") if k.strip()][:12],
        "episode_ids": sorted({f["episode_id"] for f in facts}),
        "fact_count": len(facts),
        "first_date": dates[0] if dates else None,
        "last_date": dates[-1] if dates else None,
    }


def build_cards(k: int | None = None, workers: int = 8) -> Dict:
    from . import llm, rag

    facts = _load_facts()
    if not facts:
        return {"status": "no_facts", "cards": 0}
    vecs = np.vstack([rag._parse_pgvector(f["embedding"]) for f in facts])
    k = k or max(20, min(120, len(facts) // 70))
    k = min(k, max(1, len(facts) // MIN_CLUSTER))
    labels = _cluster(vecs, k)
    groups: Dict[int, List[Dict]] = {}
    for f, lab in zip(facts, labels):
        groups.setdefault(int(lab), []).append(f)
    clusters = [g for g in groups.values() if len(g) >= MIN_CLUSTER]
    logger.info("%d facts → %d clusters (%d kept, min %d facts)",
                len(facts), k, len(clusters), MIN_CLUSTER)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        cards = [c for c in pool.map(_write_card, clusters) if c]
    if not cards:
        return {"status": "no_cards", "cards": 0}

    embs = rag._embed_texts([f"{c['title']}. {', '.join(c['keywords'])}\n{c['card']}" for c in cards],
                            prefix="passage")
    model = llm.model_name(build=True)
    with transaction() as cur:
        cur.execute("DELETE FROM topic_cards")
        for c, e in zip(cards, embs):
            cur.execute(
                """
                INSERT INTO topic_cards (title, card, keywords, episode_ids, fact_count,
                                         first_date, last_date, embedding, model_used)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector, %s)
                """,
                (c["title"], c["card"], c["keywords"], c["episode_ids"], c["fact_count"],
                 c["first_date"], c["last_date"], rag._to_pgvector_literal(e), model),
            )
    covered = sum(c["fact_count"] for c in cards)
    return {"status": "ok", "facts": len(facts), "clusters": k, "cards": len(cards),
            "facts_covered": covered}


def get_cards(query_vec, limit: int = 2, min_sim: float = 0.35) -> List[Dict]:
    try:
        with get_db_cursor() as cur:
            cur.execute(
                """
                SELECT title, card, fact_count, first_date, last_date,
                       1 - (embedding <=> %s::vector) AS similarity
                FROM topic_cards
                WHERE embedding IS NOT NULL
                ORDER BY embedding <=> %s::vector
                LIMIT %s
                """,
                (query_vec.tolist(), query_vec.tolist(), limit),
            )
            return [dict(r) for r in cur.fetchall() if r["similarity"] >= min_sim]
    except Exception as e:
        logger.warning("Topic card search failed: %s", e)
        return []


def list_titles() -> List[Dict]:
    try:
        with get_db_cursor() as cur:
            cur.execute("SELECT id, title, fact_count, first_date, last_date FROM topic_cards "
                        "ORDER BY fact_count DESC, id")
            return [dict(r) for r in cur.fetchall()]
    except Exception:
        return []
