"""Re-embed all vector columns with the configured embedding model (BGE-M3).

One-shot, idempotent migration: switches every embedding column from 384-dim
(MiniLM) to the new model's dimensionality and re-embeds the source text using
the app's own embedding function (so query/passage encoding stays consistent).

Per table: drop the vector index -> NULL the column -> ALTER the column to the
new dimension -> re-embed source text in batches -> rebuild the index.

Run with the target model in the environment, e.g.:

    docker compose exec -e EMBEDDING_MODEL=BAAI/bge-m3 web \
        python -m scripts.migrate_embeddings_bge_m3
"""
from __future__ import annotations

import sys
import logging

from app import rag
from app.database import get_connection

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("reembed")

BATCH = 32

# Each table: how to fetch source rows, how to build the embed text, and how to
# rebuild its index after re-embedding. `text_cols` are SELECTed; `build` turns
# a row tuple into the exact string the app embeds for that table.
TABLES = [
    {
        "table": "qa_pairs",
        "text_cols": "answer, question",
        "build": lambda r: f"{r[0]}\n\n[Pitanje]: {r[1]}",
        "index": "CREATE INDEX IF NOT EXISTS idx_qa_embedding ON qa_pairs USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64)",
        "drop_index": "DROP INDEX IF EXISTS idx_qa_embedding",
    },
    {
        "table": "segment_chunks",
        "text_cols": "text",
        "build": lambda r: r[0] or "",
        # F18: standardize on HNSW (was ivfflat lists=50, mis-tuned for a small corpus).
        "index": "CREATE INDEX IF NOT EXISTS idx_segment_chunks_embedding ON segment_chunks USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64)",
        "drop_index": "DROP INDEX IF EXISTS idx_segment_chunks_embedding",
    },
    {
        "table": "knowledge_facts",
        "text_cols": "statement",
        "build": lambda r: r[0] or "",
        "index": "CREATE INDEX IF NOT EXISTS idx_knowledge_facts_embedding ON knowledge_facts USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64)",
        "drop_index": "DROP INDEX IF EXISTS idx_knowledge_facts_embedding",
    },
    {
        "table": "korado_principles",
        "text_cols": "statement",
        "build": lambda r: r[0] or "",
        "index": "CREATE INDEX IF NOT EXISTS idx_principles_embedding ON korado_principles USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64)",
        "drop_index": "DROP INDEX IF EXISTS idx_principles_embedding",
    },
    # Unused-in-retrieval columns: just resize the dimension, leave NULL.
    {"table": "segments", "text_cols": None, "index": None,
     "drop_index": None},
    {"table": "unanswered_questions", "text_cols": None,
     "index": "CREATE INDEX IF NOT EXISTS idx_unanswered_embedding ON unanswered_questions USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64)",
     "drop_index": "DROP INDEX IF EXISTS idx_unanswered_embedding"},
]


def _new_dim() -> int:
    vec = rag._embed_texts(["dimenzija"], prefix="passage")
    return int(vec.shape[1])


def _current_dim(conn, table: str):
    """Current vector dimension of <table>.embedding (pgvector stores it in atttypmod)."""
    cur = conn.cursor()
    cur.execute(
        "SELECT a.atttypmod FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "WHERE c.relname = %s AND a.attname = 'embedding'",
        (table,),
    )
    row = cur.fetchone()
    cur.close()
    return int(row[0]) if row and row[0] and row[0] > 0 else None


def migrate_table(conn, dim: int, cfg: dict) -> None:
    """Resumable per-table migration.

    Only resizes (drop index / NULL / ALTER) tables not already at the target
    dimension, and only re-embeds rows whose embedding is NULL — so a re-run
    after an interruption finishes the remaining work instead of redoing it.
    """
    table = cfg["table"]
    cur = conn.cursor()

    if _current_dim(conn, table) != dim:
        log.info("[%s] resizing to vector(%d)...", table, dim)
        if cfg.get("drop_index"):
            cur.execute(cfg["drop_index"])
        cur.execute(f"UPDATE {table} SET embedding = NULL")
        cur.execute(f"ALTER TABLE {table} ALTER COLUMN embedding TYPE vector({dim})")
        conn.commit()
    else:
        log.info("[%s] already vector(%d) — resuming.", table, dim)

    if cfg.get("text_cols"):
        cur.execute(
            f"SELECT id, {cfg['text_cols']} FROM {table} WHERE embedding IS NULL ORDER BY id"
        )
        rows = cur.fetchall()
        if rows:
            log.info("[%s] re-embedding %d NULL rows...", table, len(rows))
            done = 0
            for i in range(0, len(rows), BATCH):
                chunk = rows[i:i + BATCH]
                texts = [cfg["build"](r[1:]) for r in chunk]
                embs = rag._embed_texts(texts, prefix="passage")
                for (rid, *_), emb in zip(chunk, embs):
                    cur.execute(
                        f"UPDATE {table} SET embedding = %s::vector WHERE id = %s",
                        (rag._to_pgvector_literal(emb), rid),
                    )
                conn.commit()
                done += len(chunk)
                log.info("[%s]   %d/%d", table, done, len(rows))
        else:
            log.info("[%s] no NULL embeddings — skip.", table)

    if cfg.get("index"):
        log.info("[%s] ensuring index...", table)
        cur.execute(cfg["index"])  # CREATE INDEX IF NOT EXISTS ...
        conn.commit()
    cur.close()


def main() -> int:
    log.info("Embedding model: %s | prefix=%s", rag.EMB_MODEL, rag.EMB_USE_PREFIX)
    dim = _new_dim()
    log.info("Detected embedding dimension: %d", dim)
    if dim == 384:
        log.warning("Dimension is still 384 — is EMBEDDING_MODEL set to BAAI/bge-m3? Aborting.")
        return 1

    conn = get_connection()
    for cfg in TABLES:
        migrate_table(conn, dim, cfg)
    conn.close()
    log.info("Done. Re-embedded all columns to vector(%d).", dim)
    return 0


if __name__ == "__main__":
    sys.exit(main())
