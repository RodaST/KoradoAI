"""Remember which answer mode (korado | explora) wrote each assistant message.

Nullable on purpose: messages saved before this revision have no recorded mode,
and the UI shows them without a label instead of guessing.

Revision ID: 0012_message_mode
Revises: 0011_speakers_fts
"""
from alembic import op

revision = "0012_message_mode"
down_revision = "0011_speakers_fts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS mode VARCHAR(20)")


def downgrade() -> None:
    op.execute("ALTER TABLE messages DROP COLUMN IF EXISTS mode")
