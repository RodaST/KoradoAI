-- Migration: 20260405_add_summaries_traces
-- Adds episode_summaries, query_traces tables and fixes tsvector language to 'simple'

-- 1. Pre-computed episode summaries
CREATE TABLE IF NOT EXISTS episode_summaries (
    id            SERIAL PRIMARY KEY,
    episode_id    INTEGER REFERENCES episodes(id) UNIQUE ON DELETE CASCADE,
    summary_short TEXT,
    summary_long  TEXT,
    topics        TEXT[],
    key_opinions  JSONB DEFAULT '{}',
    key_quotes    TEXT[],
    model_used    VARCHAR(100),
    token_count   INTEGER,
    generated_at  TIMESTAMP DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_episode_summaries_episode ON episode_summaries(episode_id);

-- 2. Query traces for evaluation and monitoring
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
CREATE INDEX IF NOT EXISTS idx_query_traces_created    ON query_traces(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_query_traces_confidence ON query_traces(confidence);
CREATE INDEX IF NOT EXISTS idx_query_traces_intent     ON query_traces(intent);

-- 3. Fix tsvector language: 'english' → 'simple' (Croatian-safe, no incorrect stemming)
ALTER TABLE segments DROP COLUMN IF EXISTS text_tsvector;
ALTER TABLE segments ADD COLUMN text_tsvector tsvector
    GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED;
DROP INDEX IF EXISTS idx_segments_text_search;
CREATE INDEX idx_segments_text_search ON segments USING GIN (text_tsvector);
