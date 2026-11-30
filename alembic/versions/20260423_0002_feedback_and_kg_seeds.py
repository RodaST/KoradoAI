"""create feedback table and reseed kg lookup tables

Revision ID: 0002_feedback_kg_seeds
Revises: 0001_baseline
Create Date: 2026-04-23

Reconciles databases whose volume predated the init.sql edits of 2026-04-04:
- creates feedback table (referenced by /feedback endpoint)
- reseeds entity_types / relationship_types / topics if empty
"""
from __future__ import annotations

from alembic import op


revision = "0002_feedback_kg_seeds"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS feedback (
            id          SERIAL PRIMARY KEY,
            question    TEXT NOT NULL,
            answer      TEXT NOT NULL,
            rating      VARCHAR(4) NOT NULL CHECK (rating IN ('up', 'down')),
            comment     TEXT,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS feedback_rating_idx ON feedback (rating);
        CREATE INDEX IF NOT EXISTS feedback_created_at_idx ON feedback (created_at DESC);
        """
    )

    op.execute(
        """
        INSERT INTO entity_types (name, description) VALUES
            ('person', 'Individual humans'),
            ('organization', 'Companies, institutions, governments'),
            ('location', 'Countries, cities, places'),
            ('event', 'Named events, occurrences'),
            ('concept', 'Abstract concepts and ideas'),
            ('product', 'Products, services, works')
        ON CONFLICT (name) DO NOTHING;

        INSERT INTO relationship_types (name, description) VALUES
            ('MENTIONS', 'Generic mention relationship'),
            ('WORKS_AT', 'Person works at organization'),
            ('AFFILIATED_WITH', 'Person or organization affiliated with another'),
            ('LOCATED_IN', 'Entity located in a place'),
            ('PART_OF', 'Entity is part of another entity'),
            ('CREATED_BY', 'Entity was created by another'),
            ('CO_OCCURS', 'Entities co-occur in the same context'),
            ('DISCUSSES', 'Person or episode discusses a topic')
        ON CONFLICT (name) DO NOTHING;

        INSERT INTO topics (name, description) VALUES
            ('Tehnologija', 'Technology, digital, software, hardware'),
            ('Umjetna inteligencija', 'AI, machine learning, neural networks'),
            ('Politika', 'Politics, government, law'),
            ('Ekonomija', 'Economy, market, money, business'),
            ('Društvo', 'Society, culture, education, health'),
            ('Znanost', 'Science, research, academia')
        ON CONFLICT (name) DO NOTHING;
        """
    )


def downgrade() -> None:
    # Intentionally narrow: drop the feedback table only. Seed rows are shared
    # state and may be referenced by entities/topics FKs, so we never remove.
    op.execute("DROP INDEX IF EXISTS feedback_created_at_idx;")
    op.execute("DROP INDEX IF EXISTS feedback_rating_idx;")
    op.execute("DROP TABLE IF EXISTS feedback;")
