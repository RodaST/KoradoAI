-- Migration: add deterministic fingerprint column for QA idempotency
-- Date: 2026-01-19

ALTER TABLE qa_pairs
    ADD COLUMN IF NOT EXISTS qa_fingerprint TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_pairs_episode_fingerprint
    ON qa_pairs(episode_id, qa_fingerprint)
    WHERE qa_fingerprint IS NOT NULL;
