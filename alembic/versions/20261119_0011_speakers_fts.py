"""Speaker labels, verbatim chunks, QA/fact timestamps, HRT audio links, keyword indexes.

- segments.labeled_text: the segment with VODITELJ:/KORADO: turn markers
  (text-level speaker labelling, scripts/label_speakers.py). NULL = not labelled.
- segment_chunks.context_note: the LLM-written context sentence that used to be
  glued to the front of `text`. It still goes into the embedding input, but the
  evidence shown to the answer model is now only the transcript.
- qa_pairs.start_time, knowledge_facts.start_time: where in the episode the
  answer / statement is, for minute citations and audio deep links.
- episodes.audio_url: the broadcaster's public mp3 URL (local files get deleted).
- Diacritic-insensitive full-text indexes: users mostly type "sto", "djeca",
  "opcenito". translate() is immutable, so it can be indexed.

Revision ID: 0011_speakers_fts
Revises: 0010_chunks_hnsw
"""
from alembic import op

revision = "0011_speakers_fts"
down_revision = "0010_chunks_hnsw"
branch_labels = None
depends_on = None

FOLD = "translate(lower({col}), 'čćžšđ', 'cczsd')"


def upgrade() -> None:
    op.execute("ALTER TABLE segments ADD COLUMN IF NOT EXISTS labeled_text TEXT")
    op.execute("ALTER TABLE segment_chunks ADD COLUMN IF NOT EXISTS context_note TEXT")
    op.execute("ALTER TABLE qa_pairs ADD COLUMN IF NOT EXISTS start_time DOUBLE PRECISION")
    op.execute("ALTER TABLE knowledge_facts ADD COLUMN IF NOT EXISTS start_time DOUBLE PRECISION")
    op.execute("ALTER TABLE episodes ADD COLUMN IF NOT EXISTS audio_url TEXT")
    qa = FOLD.format(col="question || ' ' || answer")
    sc = FOLD.format(col="text")
    op.execute(f"CREATE INDEX IF NOT EXISTS idx_qa_fts_fold ON qa_pairs USING gin (to_tsvector('simple', {qa}))")
    op.execute(f"CREATE INDEX IF NOT EXISTS idx_chunks_fts_fold ON segment_chunks USING gin (to_tsvector('simple', {sc}))")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_chunks_fts_fold")
    op.execute("DROP INDEX IF EXISTS idx_qa_fts_fold")
    for t, c in [("episodes", "audio_url"), ("knowledge_facts", "start_time"),
                 ("qa_pairs", "start_time"), ("segment_chunks", "context_note"),
                 ("segments", "labeled_text")]:
        op.execute(f"ALTER TABLE {t} DROP COLUMN IF EXISTS {c}")
