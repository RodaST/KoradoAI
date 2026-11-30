"""baseline matching init.sql

Revision ID: 0001_baseline
Revises:
Create Date: 2026-04-23

This revision is intentionally empty. It represents the schema already
created by init.sql on first postgres boot. Run

    alembic stamp 0001_baseline

against any existing database to mark it as baselined. New schema changes
should be added as subsequent revisions AND mirrored into init.sql so
fresh-volume boots produce the same schema.
"""
from __future__ import annotations


revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
