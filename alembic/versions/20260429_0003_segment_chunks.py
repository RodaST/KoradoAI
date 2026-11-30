"""create segment_chunks table for chunk-level vector retrieval

Revision ID: 0003_segment_chunks
Revises: 0002_feedback_kg_seeds
Create Date: 2026-04-29

Decouples chunk-level embeddings from raw segments. Previously
build_segment_index() wrote a chunk embedding onto a single
"representative" segments row, leaving ~80% of segments with NULL
embedding and uncovered by vector search. New table stores one row
per sliding-window chunk with its own embedding, joined back to a
representative segment for timestamp/audio context.
"""
from __future__ import annotations

from alembic import op


revision = "0003_segment_chunks"
down_revision = "0002_feedback_kg_seeds"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS segment_chunks (
            id           SERIAL PRIMARY KEY,
            episode_id   INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
            segment_id   INTEGER REFERENCES segments(id) ON DELETE SET NULL,
            chunk_index  INTEGER NOT NULL,
            text         TEXT NOT NULL,
            start_time   DOUBLE PRECISION,
            embedding    vector(384),
            created_at   TIMESTAMP DEFAULT NOW(),
            UNIQUE (episode_id, chunk_index)
        );
        CREATE INDEX IF NOT EXISTS idx_segment_chunks_episode
            ON segment_chunks (episode_id);
        CREATE INDEX IF NOT EXISTS idx_segment_chunks_embedding
            ON segment_chunks
            USING ivfflat (embedding vector_cosine_ops)
            WITH (lists = 50);
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS segment_chunks;")
