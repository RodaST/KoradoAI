# 04 — Data Model

## Schema Overview

```
podcasts (1)
    └── episodes (N)
            ├── segments (N)          ← raw transcript chunks
            ├── qa_pairs (N)          ← extracted question-answer pairs
            ├── knowledge_facts (N)   ← structured beliefs/opinions/experiences
            ├── episode_summaries (1) ← pre-computed summary per episode
            └── ingestion_jobs (N)    ← job tracking per ingestion attempt

entities (N) ←── entity_mentions (N) ──→ segments (N)
entities (N) ←── entity_relationships (N) ──→ entities (N)
entities (N) ←── episode_entities (N) ──→ episodes (N)
topics (N)   ←── episode_topics (N) ──→ episodes (N)

conversations (1) ──→ messages (N)   ← chat history (future use)
feedback (N)                          ← thumbs up/down per answer
system_metrics (N)                    ← operational metrics
```

---

## Core Tables

### `podcasts`
One row per podcast series. Currently the system has a single "Default Podcast" row.

```sql
podcasts (
    id              SERIAL PRIMARY KEY,
    series_name     VARCHAR(255) UNIQUE NOT NULL,
    guest_name      VARCHAR(255),          -- "Korado Korlević"
    guest_bio       TEXT,
    guest_speaker_id VARCHAR(50),          -- canonical diarization ID
    total_episodes  INTEGER DEFAULT 0,
    description     TEXT,
    created_at      TIMESTAMP,
    updated_at      TIMESTAMP
)
```

When running Korado AI for a single person's podcast, this table has exactly one row. The architecture supports multiple podcasts/personas on the same instance.

---

### `episodes`
One row per MP3 file. The `status` column drives the ingestion state machine.

```sql
episodes (
    id                          SERIAL PRIMARY KEY,
    podcast_id                  INTEGER REFERENCES podcasts(id),
    episode_number              INTEGER,
    title                       VARCHAR(500) NOT NULL,
    audio_path                  VARCHAR(500) UNIQUE NOT NULL,
    duration_seconds            FLOAT,
    
    -- State machine
    status                      VARCHAR(50) DEFAULT 'pending',
    --   pending → processing → completed | failed
    
    -- Speaker diarization results
    guest_speaker_id            VARCHAR(50),       -- "SPEAKER_01"
    speaker_filtered            BOOLEAN DEFAULT false,
    original_segment_count      INTEGER,
    filtered_segment_count      INTEGER,
    diarization_data            JSONB,
    
    -- Processing metadata
    processing_started_at       TIMESTAMP,
    processing_completed_at     TIMESTAMP,
    processing_duration_seconds INTEGER,
    error_message               TEXT,
    retry_count                 INTEGER DEFAULT 0
)
```

**Key field:** `speaker_filtered` — when `TRUE`, the episode's segments contain only the guest speaker's content. When `FALSE`, all speakers are included. RAG queries with `korado_only=true` filter to `speaker_filtered = TRUE`.

**Current issue:** `speaker_filtered` defaults to `FALSE` in the schema but is now hardcoded to `TRUE` in the ingestion code (recent fix). The schema default should also be changed to `TRUE` for consistency.

---

### `segments`
Raw transcript chunks with timestamps. Each segment is 5-30 seconds of speech.

```sql
segments (
    id              SERIAL PRIMARY KEY,
    episode_id      INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
    segment_index   INTEGER NOT NULL,
    start_time      FLOAT NOT NULL,        -- seconds from episode start
    end_time        FLOAT NOT NULL,
    text            TEXT NOT NULL,
    speaker_id      VARCHAR(50),           -- "SPEAKER_01" from diarization
    embedding       vector(384),           -- sentence-transformers embedding
    text_tsvector   GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    
    UNIQUE(episode_id, segment_index)
)
```

**Indexes:**
- `idx_segments_episode` — fast lookup by episode
- `idx_segments_embedding` — IVFFlat (lists=100) for approximate ANN
- `segments_embedding_hnsw_idx` — HNSW (m=16, ef=64) for higher-recall ANN
- `idx_segments_text_search` — GIN on tsvector for full-text
- `idx_segments_time` — for chronological retrieval in summary mode

**On the `english` tsvector language:** This is wrong for Croatian. Croatian is not in PostgreSQL's built-in language list, so `'simple'` (no stemming) is more accurate for our use case. The GENERATED column uses `'english'` which will incorrectly stem Croatian words.

**Fix needed:**
```sql
-- In new migrations:
text_tsvector tsvector GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED
```

---

### `qa_pairs`
Extracted question-answer pairs. The primary retrieval source for factual queries.

```sql
qa_pairs (
    id              SERIAL PRIMARY KEY,
    episode_id      INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
    segment_id      INTEGER REFERENCES segments(id) ON DELETE SET NULL,
    question        TEXT NOT NULL,
    answer          TEXT NOT NULL,
    qa_fingerprint  TEXT,              -- MD5(question + answer) for dedup
    embedding       vector(384),       -- embedded as: answer + "\n\n[Pitanje]: " + question
    confidence      FLOAT,             -- LLM confidence score (not yet used)
    created_at      TIMESTAMP
)
```

**Deduplication:** `UNIQUE INDEX ON qa_pairs(episode_id, qa_fingerprint) WHERE qa_fingerprint IS NOT NULL` prevents duplicate pairs when re-processing. The fingerprint is `MD5(question + answer[:200])`.

**Embedding strategy:** The QA pair is embedded as `answer\n\n[Pitanje]: question`, not just the question. This embeds the full semantic content of the exchange, making retrieval retrieve by answer content rather than just question similarity.

**Missing field:** `hhmm` (timestamp display). Currently computed on the fly from `segment.start_time` → `ep.audio_path`. Should be stored directly on `qa_pairs` for faster source display:

```sql
ALTER TABLE qa_pairs ADD COLUMN start_time_seconds FLOAT;
ALTER TABLE qa_pairs ADD COLUMN hhmm VARCHAR(10);  -- "1:23:45"
```

---

### `knowledge_facts`
Structured, typed facts about Korado extracted by Claude. These represent persistent knowledge — not what Korado said in a specific Q&A, but what Korado *thinks, believes, values, and recommends* across all his appearances.

```sql
knowledge_facts (
    id          SERIAL PRIMARY KEY,
    episode_id  INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
    fact_type   VARCHAR(20) CHECK (fact_type IN (
                    'opinion',          -- "Korado misli da X"
                    'fact',             -- "Korado je/ima/radi X"
                    'experience',       -- "Korado je jednom doživio X"
                    'belief',           -- "Korado duboko vjeruje X"
                    'recommendation'    -- "Korado preporučuje X"
                )),
    topic       TEXT NOT NULL,         -- "poduzetništvo", "obitelj", "tehnologija"
    statement   TEXT NOT NULL,         -- "Korado smatra da je fokus ključan za uspjeh"
    source_text TEXT,                  -- original transcript excerpt (max 200 chars)
    confidence  VARCHAR(10) CHECK (confidence IN ('high', 'medium', 'low')),
    embedding   vector(384),           -- embedded as: topic + ": " + statement
    created_at  TIMESTAMPTZ
)
```

**Index:** HNSW (`m=16, ef_construction=64`) on `embedding` — better recall than IVFFlat for the typically small number of facts per query (<500 in current system).

**Proposed additions:**
```sql
ALTER TABLE knowledge_facts ADD COLUMN is_contradicted BOOLEAN DEFAULT FALSE;
ALTER TABLE knowledge_facts ADD COLUMN contradicts_fact_id INTEGER REFERENCES knowledge_facts(id);
ALTER TABLE knowledge_facts ADD COLUMN verified_at TIMESTAMP;
```

`is_contradicted` handles the case where Korado changes his mind between episodes. If a new episode contains a statement contradicting an existing fact, we can mark the old fact rather than deleting it.

---

### `episode_summaries` (PROPOSED — NOT YET IMPLEMENTED)

Pre-computed per-episode summaries. This table does not exist yet and needs to be created.

```sql
CREATE TABLE episode_summaries (
    id              SERIAL PRIMARY KEY,
    episode_id      INTEGER REFERENCES episodes(id) UNIQUE ON DELETE CASCADE,
    summary_short   TEXT,       -- 2-3 sentences, used in episode list
    summary_long    TEXT,       -- 500-800 words, structured by topic
    topics          TEXT[],     -- ["poduzetništvo", "obitelj", "AI"]
    key_quotes      TEXT[],     -- 3-5 memorable quotes from Korado
    key_opinions    JSONB,      -- {"topic": "opinion statement", ...}
    guests_mentioned TEXT[],    -- other people mentioned in this episode
    model_used      VARCHAR(100),
    generated_at    TIMESTAMP DEFAULT NOW(),
    token_count     INTEGER     -- for cost tracking
);

CREATE INDEX idx_episode_summaries_episode ON episode_summaries(episode_id);
```

**Usage in RAG:** When `intent = "summary"`:
1. Check `episode_summaries` first
2. If found → return stored summary as context (no segments needed)
3. If not found → fall back to chronological segment retrieval, then store the generated summary

This converts every repeated summary query from a $0.003 LLM call into a $0 DB lookup.

---

### `ingestion_jobs`
Tracks individual ingestion jobs with per-step status. Currently underutilized — the system uses a JSON file for status instead of this table.

```sql
ingestion_jobs (
    id                  SERIAL PRIMARY KEY,
    job_id              VARCHAR(100) UNIQUE NOT NULL,   -- RQ job ID
    episode_id          INTEGER REFERENCES episodes(id),
    status              VARCHAR(50),   -- queued, running, completed, failed
    phase               VARCHAR(50),   -- diarization, transcription, qa_extraction, ...
    progress_percent    INTEGER DEFAULT 0,
    current_message     TEXT,
    started_at          TIMESTAMP,
    completed_at        TIMESTAMP,
    error_message       TEXT,
    retry_count         INTEGER DEFAULT 0,
    created_at          TIMESTAMP DEFAULT NOW()
)
```

**Proposed extension:** Store per-step outputs as JSONB so the pipeline can resume from any step:

```sql
ALTER TABLE ingestion_jobs ADD COLUMN step_results JSONB DEFAULT '{}';
-- e.g. {"diarization": "done", "transcription": "done", "qa_extraction": "running"}
```

---

### Knowledge Graph Tables

The schema includes a full knowledge graph (entities, relationships, mentions) that is not yet actively used by the RAG pipeline.

```
entity_types (person, topic, organization, location, concept, event)
    └── entities (id, canonical_name, description, metadata)
            ├── entity_mentions (segment_id, mention_text, confidence)
            └── entity_relationships (source_id, target_id, type, weight)

episode_entities (episode_id, entity_id, mention_count, importance_score)
topics (hierarchical: parent_topic_id)
episode_topics (episode_id, topic_id, relevance_score)
```

These tables support future features:
- "What topics did Korado discuss most?" (aggregation over `episode_entities`)
- "Which episodes mentioned X?" (query `entity_mentions` → `segments` → `episodes`)
- "What are Korado's views connected to entrepreneurship?" (graph traversal via `entity_relationships`)

The `get_entity_neighbors()` and `find_entity_path()` PostgreSQL functions are implemented but not yet exposed via API.

---

## Indexing Strategy

### Vector Index Selection

| Table | Column | Index Type | Why |
|---|---|---|---|
| `segments` | `embedding` | IVFFlat (lists=100) + HNSW | IVFFlat for fast approximate, HNSW for high recall |
| `qa_pairs` | `embedding` | IVFFlat (lists=100) | Standard ANN for main retrieval |
| `knowledge_facts` | `embedding` | HNSW (m=16) | Small table, HNSW overkill but correct |

**IVFFlat probes:** The `lists=100` setting and default `ivfflat.probes=1` means only 1% of the index is searched. Increasing `SET ivfflat.probes = 10` at query time gives 10x better recall at 10x the cost. For a dataset of <100K vectors, this is still under 10ms.

**HNSW vs IVFFlat:** HNSW has better recall (95%+ vs 85%+ for IVFFlat at typical settings) and does not require training data. The downside is higher memory usage. For production, HNSW should be the primary index on `qa_pairs` as the dataset grows.

### Recommended Index Additions

```sql
-- For faster episode-filtered vector search
CREATE INDEX idx_qa_pairs_episode_embedding 
    ON qa_pairs (episode_id, embedding vector_cosine_ops);

-- For recent episode prioritization
CREATE INDEX idx_episodes_completed_recent 
    ON episodes (status, processing_completed_at DESC) 
    WHERE status = 'completed';

-- For knowledge facts topic browsing
CREATE INDEX idx_knowledge_facts_type_topic 
    ON knowledge_facts (fact_type, topic);
```

---

## Data Retention and Cleanup

Currently there is no data retention policy. Over time:
- `system_metrics` will grow unboundedly
- `feedback` will grow unboundedly
- `ingestion_jobs` will grow with every ingestion attempt

Recommended cron jobs:
```sql
-- Keep system_metrics for 90 days
DELETE FROM system_metrics WHERE recorded_at < NOW() - INTERVAL '90 days';

-- Keep failed job records for 30 days
DELETE FROM ingestion_jobs WHERE status = 'failed' AND created_at < NOW() - INTERVAL '30 days';
```

---

## Migration Strategy

The system has no migration framework. Changes to `init.sql` only apply to fresh installs. For existing databases, changes must be applied manually.

**Recommended:** Add Alembic for migration management. The pattern:

```
alembic/
├── versions/
│   ├── 001_initial_schema.py
│   ├── 002_add_knowledge_facts.py
│   ├── 003_add_episode_summaries.py   ← next migration
│   └── 004_fix_tsvector_language.py   ← next migration
└── env.py
```

Until then, pending schema changes:
1. `CREATE TABLE episode_summaries` — needed for summary caching
2. `ALTER TABLE episodes ALTER COLUMN speaker_filtered SET DEFAULT TRUE` — consistency fix
3. `ALTER TABLE qa_pairs ADD COLUMN start_time_seconds FLOAT` — for source timestamps
4. Fix `text_tsvector` to use `'simple'` instead of `'english'`
