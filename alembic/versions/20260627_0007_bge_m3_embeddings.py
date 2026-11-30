"""resize embedding columns from 384 to 1024 dims for BGE-M3

Revision ID: 0007_bge_m3_embeddings
Revises: 0006_diarization_applied
Create Date: 2026-06-27

Switches the embedding model from paraphrase-multilingual-MiniLM-L12-v2 (384d)
to BAAI/bge-m3 (1024d) — a large multilingual retrieval-quality upgrade for the
Croatian corpus. Every pgvector column moves from vector(384) to vector(1024).

On an *existing* database the actual re-embedding is done by
`scripts/migrate_embeddings_bge_m3.py` (it clears, resizes, re-embeds from
source text, and rebuilds each index in one pass). This migration exists so a
*fresh* database created via Alembic gets the right column dimensions; it clears
and resizes the columns and drops the vector indexes, which the index builders /
the re-embed script recreate. Embeddings are model-specific, so there is no
data-preserving path — the columns are nulled, not converted.

Set EMBEDDING_MODEL=BAAI/bge-m3 (compose default) before running ingest so new
rows embed at 1024 dims.
"""
from __future__ import annotations

from alembic import op

revision = "0007_bge_m3_embeddings"
down_revision = "0006_diarization_applied"
branch_labels = None
depends_on = None

_VECTOR_COLUMNS = [
    ("qa_pairs", "idx_qa_embedding"),
    ("segment_chunks", "idx_segment_chunks_embedding"),
    ("segments", None),
    ("knowledge_facts", "idx_knowledge_facts_embedding"),
    ("korado_principles", "idx_principles_embedding"),
    ("unanswered_questions", "idx_unanswered_embedding"),
]


def _resize(dim: int) -> None:
    for table, index in _VECTOR_COLUMNS:
        if index:
            op.execute(f"DROP INDEX IF EXISTS {index};")
        op.execute(f"UPDATE {table} SET embedding = NULL;")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN embedding TYPE vector({dim});")


def upgrade() -> None:
    _resize(1024)


def downgrade() -> None:
    _resize(384)
