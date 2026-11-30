"""add honest diarization_applied flag to episodes

Revision ID: 0006_diarization_applied
Revises: 0005_qa_fts_index
Create Date: 2026-06-24

`episodes.speaker_filtered` has been set TRUE unconditionally at ingest, even
though speaker diarization only runs when HF_TOKEN is set — so it does not mean
"this episode was filtered to the guest's voice." Retrieval gates on it, which
is fine as an *eligibility* flag but silently misrepresents whether host speech
was actually removed, and would mix states unsafely once diarization works for
only some episodes.

This adds a separate, honest boolean `diarization_applied` that is TRUE only
when pyannote diarization actually ran and the transcript was filtered to the
guest. `speaker_filtered` keeps its de-facto meaning ("ingested / eligible for
korado_only retrieval") so existing retrieval behavior is unchanged. Backfill is
honest: TRUE only where diarization artifacts already exist.
"""
from __future__ import annotations

from alembic import op


revision = "0006_diarization_applied"
down_revision = "0005_qa_fts_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE episodes
            ADD COLUMN IF NOT EXISTS diarization_applied BOOLEAN NOT NULL DEFAULT FALSE;

        -- Honest backfill: only episodes that actually have diarization output.
        UPDATE episodes
           SET diarization_applied = TRUE
         WHERE diarization_data IS NOT NULL
            OR guest_speaker_id IS NOT NULL;
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE episodes DROP COLUMN IF EXISTS diarization_applied;")
