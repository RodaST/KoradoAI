"""create korado_principles + unanswered_questions tables

Revision ID: 0004_korado_principles
Revises: 0003_segment_chunks
Create Date: 2026-05-08

Adds the persona layer (cross-episode principles/frames/heuristics aggregated
from per-episode knowledge_facts) and the open-questions log used by the
socratic answer mode in rag.py.
"""
from __future__ import annotations

from alembic import op


revision = "0004_korado_principles"
down_revision = "0003_segment_chunks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS korado_principles (
            id          SERIAL PRIMARY KEY,
            category    VARCHAR(30) NOT NULL
                         CHECK (category IN ('frame', 'value', 'heuristic', 'mental_model', 'idiom')),
            title       VARCHAR(160) NOT NULL,
            statement   TEXT NOT NULL,
            examples    JSONB NOT NULL DEFAULT '[]'::jsonb,
            weight      REAL NOT NULL DEFAULT 1.0,
            embedding   vector(384),
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (category, title)
        );
        CREATE INDEX IF NOT EXISTS idx_principles_category
            ON korado_principles (category);
        CREATE INDEX IF NOT EXISTS idx_principles_weight
            ON korado_principles (weight DESC);
        CREATE INDEX IF NOT EXISTS idx_principles_embedding
            ON korado_principles
            USING hnsw (embedding vector_cosine_ops)
            WITH (m = 16, ef_construction = 64);

        CREATE TABLE IF NOT EXISTS unanswered_questions (
            id              SERIAL PRIMARY KEY,
            question        TEXT NOT NULL,
            normalized      TEXT NOT NULL,
            intent          VARCHAR(20),
            top_sim         REAL,
            ask_count       INTEGER NOT NULL DEFAULT 1,
            embedding       vector(384),
            status          VARCHAR(20) NOT NULL DEFAULT 'open'
                             CHECK (status IN ('open', 'queued', 'answered', 'ignored')),
            first_asked_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_asked_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_unanswered_normalized
            ON unanswered_questions (normalized);
        CREATE INDEX IF NOT EXISTS idx_unanswered_status
            ON unanswered_questions (status, ask_count DESC);
        CREATE INDEX IF NOT EXISTS idx_unanswered_embedding
            ON unanswered_questions
            USING hnsw (embedding vector_cosine_ops)
            WITH (m = 16, ef_construction = 64);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS unanswered_questions;
        DROP TABLE IF EXISTS korado_principles;
        """
    )
