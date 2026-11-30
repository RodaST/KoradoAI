"""user accounts, invite codes, per-user conversation history

Revision ID: 0008_users_auth_history
Revises: 0007_bge_m3_embeddings
Create Date: 2026-08-17

Turns Korado from a single-user localhost app into a multi-user one. Three
distinct jobs, deliberately in one revision because a fresh database needs all
of them before the app will start:

1. Repairs two pieces of schema drift. `query_traces` and `episode_summaries`
   were only ever created by scripts/migrations/20260405_add_summaries_traces.sql,
   outside the Alembic chain; `feedback.query_id / reason_tag / correction_text`
   were ALTERed onto the dev database by hand and exist in no migration at all,
   yet app/main.py reads and writes them. A database built purely from init.sql
   plus Alembic was therefore broken on /feedback and /admin/analytics.

2. Adds `users` and `invite_codes`.

3. Wakes the `conversations` / `messages` tables that init.sql has always
   declared but nothing ever used, retyping `conversations.user_id` from the
   placeholder VARCHAR(100) to a real FK.

Every statement is guarded so the revision applies cleanly both to the live
dev database (where 1 and parts of 3 are already true) and to an empty one.
"""
from __future__ import annotations

from alembic import op

revision = "0008_users_auth_history"
down_revision = "0007_bge_m3_embeddings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # --- 1a. Drift: tables that live only in scripts/migrations/ ---------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS episode_summaries (
            id            SERIAL PRIMARY KEY,
            -- Column-constraint order corrected here: the source script wrote
            -- `REFERENCES episodes(id) UNIQUE ON DELETE CASCADE`, which Postgres
            -- rejects — ON DELETE must follow REFERENCES directly.
            episode_id    INTEGER UNIQUE REFERENCES episodes(id) ON DELETE CASCADE,
            summary_short TEXT,
            summary_long  TEXT,
            topics        TEXT[],
            key_opinions  JSONB DEFAULT '{}',
            key_quotes    TEXT[],
            model_used    VARCHAR(100),
            token_count   INTEGER,
            generated_at  TIMESTAMP DEFAULT NOW()
        );
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_episode_summaries_episode ON episode_summaries(episode_id);")

    op.execute("""
        CREATE TABLE IF NOT EXISTS query_traces (
            id               SERIAL PRIMARY KEY,
            query_id         UUID DEFAULT uuid_generate_v4(),
            session_id       TEXT,
            question         TEXT NOT NULL,
            answer           TEXT,
            intent           VARCHAR(50),
            top_similarity   FLOAT,
            confidence       VARCHAR(50),
            latency_total_ms INTEGER,
            llm_backend      VARCHAR(50),
            cache_hit        BOOLEAN DEFAULT FALSE,
            created_at       TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_query_traces_created    ON query_traces(created_at DESC);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_query_traces_confidence ON query_traces(confidence);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_query_traces_intent     ON query_traces(intent);")

    # --- 1b. Drift: feedback columns written by app/main.py --------------------
    op.execute("ALTER TABLE feedback ADD COLUMN IF NOT EXISTS query_id        UUID;")
    op.execute("ALTER TABLE feedback ADD COLUMN IF NOT EXISTS reason_tag      VARCHAR(32);")
    op.execute("ALTER TABLE feedback ADD COLUMN IF NOT EXISTS correction_text TEXT;")
    op.execute("CREATE INDEX IF NOT EXISTS feedback_query_id_idx   ON feedback (query_id);")
    op.execute("CREATE INDEX IF NOT EXISTS feedback_reason_tag_idx ON feedback (reason_tag);")
    # Mirrors the Literal set in app/models.py FeedbackRequest.reason_tag.
    op.execute("""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'feedback_reason_tag_check') THEN
                ALTER TABLE feedback ADD CONSTRAINT feedback_reason_tag_check
                CHECK (reason_tag IS NULL OR reason_tag IN (
                    'too_short','off_topic','generic','wrong_source',
                    'factually_wrong','cyrillic','correction','other'));
            END IF;
        END $$;
    """)

    # --- 2. Accounts ----------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id              SERIAL PRIMARY KEY,
            email           VARCHAR(255) NOT NULL,
            password_hash   TEXT NOT NULL,
            display_name    VARCHAR(100),
            role            VARCHAR(10) NOT NULL DEFAULT 'user'
                            CHECK (role IN ('user','admin')),
            status          VARCHAR(10) NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending','approved','blocked')),
            invite_code_used VARCHAR(64),
            consent_at      TIMESTAMPTZ,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_login_at   TIMESTAMPTZ,
            approved_at     TIMESTAMPTZ,
            approved_by     INTEGER REFERENCES users(id) ON DELETE SET NULL
        );
    """)
    # Case-insensitive uniqueness without requiring the citext extension.
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email_lower_idx ON users (LOWER(email));")
    op.execute("CREATE INDEX IF NOT EXISTS users_status_idx ON users (status);")

    op.execute("""
        CREATE TABLE IF NOT EXISTS invite_codes (
            code       VARCHAR(64) PRIMARY KEY,
            created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            max_uses   INTEGER NOT NULL DEFAULT 1,
            used_count INTEGER NOT NULL DEFAULT 0,
            note       VARCHAR(200),
            expires_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)

    # --- 3. Wake the dormant history tables -----------------------------------
    # init.sql declared user_id as VARCHAR(100) "optional user tracking" and no
    # code ever wrote it, so retyping to a real FK cannot lose data. Guarded by
    # the current type so a re-run doesn't drop a populated integer column.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='conversations' AND column_name='user_id'
                  AND data_type <> 'integer'
            ) THEN
                ALTER TABLE conversations DROP COLUMN user_id;
            END IF;
        END $$;
    """)
    op.execute("""
        ALTER TABLE conversations
            ADD COLUMN IF NOT EXISTS user_id    INTEGER REFERENCES users(id) ON DELETE CASCADE,
            ADD COLUMN IF NOT EXISTS title      VARCHAR(200),
            ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_conversations_user
            ON conversations (user_id, updated_at DESC);
    """)

    # --- 4. Attribution -------------------------------------------------------
    # Ratings outlive accounts: ON DELETE SET NULL anonymizes rather than erases,
    # so a GDPR deletion keeps the quality signal (see DELETE /auth/me).
    op.execute("""
        ALTER TABLE feedback
            ADD COLUMN IF NOT EXISTS user_id         INTEGER REFERENCES users(id) ON DELETE SET NULL,
            ADD COLUMN IF NOT EXISTS conversation_id INTEGER REFERENCES conversations(id) ON DELETE SET NULL;
    """)
    op.execute("ALTER TABLE query_traces ADD COLUMN IF NOT EXISTS user_id INTEGER;")
    op.execute("CREATE INDEX IF NOT EXISTS idx_query_traces_user ON query_traces (user_id, created_at DESC);")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_query_traces_user;")
    op.execute("ALTER TABLE query_traces DROP COLUMN IF EXISTS user_id;")
    op.execute("ALTER TABLE feedback DROP COLUMN IF EXISTS conversation_id;")
    op.execute("ALTER TABLE feedback DROP COLUMN IF EXISTS user_id;")
    op.execute("DROP INDEX IF EXISTS idx_conversations_user;")
    op.execute("ALTER TABLE conversations DROP COLUMN IF EXISTS updated_at;")
    op.execute("ALTER TABLE conversations DROP COLUMN IF EXISTS title;")
    op.execute("ALTER TABLE conversations DROP COLUMN IF EXISTS user_id;")
    op.execute("ALTER TABLE conversations ADD COLUMN user_id VARCHAR(100);")
    op.execute("DROP TABLE IF EXISTS invite_codes;")
    op.execute("DROP TABLE IF EXISTS users;")
    # The drift repairs in 1a/1b are intentionally NOT reverted: those objects
    # predate this revision on every existing database and dropping them would
    # destroy live feedback and trace data.
