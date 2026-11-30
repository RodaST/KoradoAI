"""topic cards — Korado's stance per theme across all episodes

Revision ID: 0009_topic_cards
Revises: 0008_users_auth_history
Create Date: 2026-11-17

One row per theme ("Korado o Kini", "o obrazovanju" ...), built offline by
scripts/build_topic_cards.py from ALL knowledge_facts (clustered by embedding),
not from a truncated sample. The answer path pulls the 2 closest cards per
question so the model sees a theme across every episode, not 3 isolated clips.
"""
from __future__ import annotations

from alembic import op

revision = "0009_topic_cards"
down_revision = "0008_users_auth_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS topic_cards (
            id          SERIAL PRIMARY KEY,
            title       TEXT NOT NULL,
            card        TEXT NOT NULL,
            keywords    TEXT[] NOT NULL DEFAULT '{}',
            episode_ids INTEGER[] NOT NULL DEFAULT '{}',
            fact_count  INTEGER NOT NULL DEFAULT 0,
            first_date  DATE,
            last_date   DATE,
            embedding   vector(1024),
            model_used  TEXT,
            built_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_topic_cards_embedding "
        "ON topic_cards USING hnsw (embedding vector_cosine_ops)"
    )
    # Episode air date parsed from the title ("Explora 16-09-2025-"); the
    # published_date column was never filled. Needed to order a theme in time.
    op.execute("ALTER TABLE episodes ADD COLUMN IF NOT EXISTS air_date DATE")
    op.execute(
        r"""
        UPDATE episodes SET air_date = to_date(
            substring(title from '(\d{1,2}-\d{1,2}-\d{4})'), 'DD-MM-YYYY')
        WHERE air_date IS NULL AND title ~ '\d{1,2}-\d{1,2}-\d{4}'
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS topic_cards")
    op.execute("ALTER TABLE episodes DROP COLUMN IF EXISTS air_date")
