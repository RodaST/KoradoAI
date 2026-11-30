"""segment_chunks: replace the IVFFlat vector index with HNSW.

The IVFFlat index (lists=50) is queried with the default ivfflat.probes = 1, so
each search looked at about 1/50 of the transcript chunks and returned ~15 rows
instead of top_k. Measured 18. 11. 2026: for "raketa Vulcan problemi" the exact
top 40 held 15 chunks of the 17. 11. 2026 episode, the index returned none.
HNSW (as on every other vector table here) needs no probes setting and stays
accurate as rows are added.

Revision ID: 0010_chunks_hnsw
Revises: 0009_topic_cards
"""
from alembic import op

revision = "0010_chunks_hnsw"
down_revision = "0009_topic_cards"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_segment_chunks_embedding")
    op.execute(
        "CREATE INDEX idx_segment_chunks_embedding ON segment_chunks "
        "USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_segment_chunks_embedding")
    op.execute(
        "CREATE INDEX idx_segment_chunks_embedding ON segment_chunks "
        "USING ivfflat (embedding vector_cosine_ops) WITH (lists = 50)"
    )
