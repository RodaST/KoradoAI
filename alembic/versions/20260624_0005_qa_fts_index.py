"""add GIN full-text index for qa_pairs keyword search

Revision ID: 0005_qa_fts_index
Revises: 0004_korado_principles
Create Date: 2026-06-24

The hybrid retriever's keyword branch runs
    to_tsvector('simple', qa.question || ' ' || qa.answer) @@ plainto_tsquery('simple', :q)
on every query. qa_pairs had NO matching index, so this was a sequential scan
that recomputed the tsvector for every row on every keyword search. The stored
segments.text_tsvector column (config 'english') is unrelated and unused by QA
search — and 'english' stemming is wrong for Croatian anyway.

This adds an expression GIN index that matches the query's tsvector expression
exactly (config 'simple'), so Postgres can use it. 'simple' avoids English
stemming; pair with unaccent later if diacritic-insensitive matching is wanted.
"""
from __future__ import annotations

from alembic import op


revision = "0005_qa_fts_index"
down_revision = "0004_korado_principles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_qa_pairs_fts_simple
            ON qa_pairs
            USING GIN (to_tsvector('simple', question || ' ' || answer));
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_qa_pairs_fts_simple;")
