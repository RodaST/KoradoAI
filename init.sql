-- PostgreSQL + pgvector initialization for Korado AI
-- This script creates the database schema for podcast knowledge extraction

-- Enable required extensions
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;  -- For full-text search
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";  -- For UUID generation

-- Main podcast series table
CREATE TABLE podcasts (
    id SERIAL PRIMARY KEY,
    series_name VARCHAR(255) NOT NULL UNIQUE,
    guest_name VARCHAR(255),
    guest_bio TEXT,
    guest_speaker_id VARCHAR(50),  -- Consistent speaker ID across episodes
    total_episodes INTEGER DEFAULT 0,
    description TEXT,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

-- Individual podcast episodes
CREATE TABLE episodes (
    id SERIAL PRIMARY KEY,
    podcast_id INTEGER REFERENCES podcasts(id) ON DELETE CASCADE,
    episode_number INTEGER,
    title VARCHAR(500) NOT NULL,
    description TEXT,
    audio_path VARCHAR(500) NOT NULL UNIQUE,
    duration_seconds FLOAT,
    published_date DATE,
    
    -- Processing status
    status VARCHAR(50) DEFAULT 'pending',  -- pending, processing, completed, failed
    processing_started_at TIMESTAMP,
    processing_completed_at TIMESTAMP,
    processing_duration_seconds INTEGER,
    error_message TEXT,
    retry_count INTEGER DEFAULT 0,
    
    -- Speaker diarization results
    guest_speaker_id VARCHAR(50),  -- SPEAKER_00, SPEAKER_01, etc.
    diarization_data JSONB,  -- Full diarization results
    speaker_filtered BOOLEAN DEFAULT false,
    original_segment_count INTEGER,
    filtered_segment_count INTEGER,
    
    -- File paths
    srt_path VARCHAR(500),
    vtt_path VARCHAR(500),
    diarization_path VARCHAR(500),
    
    -- Metadata
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    
    UNIQUE(podcast_id, episode_number)
);

CREATE INDEX idx_episodes_status ON episodes(status);
CREATE INDEX idx_episodes_podcast ON episodes(podcast_id);
CREATE INDEX idx_episodes_audio_path ON episodes(audio_path);

-- Transcript segments with embeddings
CREATE TABLE segments (
    id SERIAL PRIMARY KEY,
    episode_id INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
    segment_index INTEGER NOT NULL,
    start_time FLOAT NOT NULL,
    end_time FLOAT NOT NULL,
    text TEXT NOT NULL,
    speaker_id VARCHAR(50),  -- From diarization
    
    -- Vector embedding for semantic search
    embedding vector(384),  -- sentence-transformers default dimension
    
    -- Full-text search (automatic tsvector)
    text_tsvector tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    
    created_at TIMESTAMP DEFAULT NOW(),
    
    UNIQUE(episode_id, segment_index)
);

CREATE INDEX idx_segments_episode ON segments(episode_id);
CREATE INDEX idx_segments_embedding ON segments USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);
CREATE INDEX idx_segments_text_search ON segments USING GIN (text_tsvector);
CREATE INDEX idx_segments_time ON segments(episode_id, start_time);

-- Q&A pairs extracted from transcripts
CREATE TABLE qa_pairs (
    id SERIAL PRIMARY KEY,
    episode_id INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
    segment_id INTEGER REFERENCES segments(id) ON DELETE SET NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    -- Deterministic fingerprint for idempotent inserts across retries/reprocessing
    qa_fingerprint TEXT,
    embedding vector(384),
    confidence FLOAT,
    created_at TIMESTAMP DEFAULT NOW()
);

-- Prevent duplicates when reprocessing or retrying inserts
CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_pairs_episode_fingerprint
    ON qa_pairs(episode_id, qa_fingerprint)
    WHERE qa_fingerprint IS NOT NULL;

CREATE INDEX idx_qa_episode ON qa_pairs(episode_id);
CREATE INDEX idx_qa_embedding ON qa_pairs USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

-- Background job tracking
CREATE TABLE ingestion_jobs (
    id SERIAL PRIMARY KEY,
    job_id VARCHAR(100) UNIQUE NOT NULL,  -- RQ job ID
    episode_id INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
    status VARCHAR(50) DEFAULT 'queued',  -- queued, running, completed, failed, cancelled
    phase VARCHAR(50),  -- diarization, transcription, embedding, qa_extraction, indexing
    progress_percent INTEGER DEFAULT 0,
    current_message TEXT,
    started_at TIMESTAMP,
    completed_at TIMESTAMP,
    error_message TEXT,
    retry_count INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX idx_jobs_status ON ingestion_jobs(status);
CREATE INDEX idx_jobs_episode ON ingestion_jobs(episode_id);
CREATE INDEX idx_jobs_job_id ON ingestion_jobs(job_id);

-- Chat conversation history
CREATE TABLE conversations (
    id SERIAL PRIMARY KEY,
    session_id UUID DEFAULT uuid_generate_v4(),
    user_id VARCHAR(100),  -- Optional user tracking
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE messages (
    id SERIAL PRIMARY KEY,
    conversation_id INTEGER REFERENCES conversations(id) ON DELETE CASCADE,
    role VARCHAR(20) NOT NULL,  -- user, assistant, system
    content TEXT NOT NULL,
    sources JSONB,  -- Array of {episode_id, segment_id, timestamp}
    mode VARCHAR(20),  -- assistant: korado | explora; NULL before 0012
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX idx_messages_conversation ON messages(conversation_id);
CREATE INDEX idx_messages_created ON messages(created_at DESC);

-- System metrics for monitoring
CREATE TABLE system_metrics (
    id SERIAL PRIMARY KEY,
    metric_name VARCHAR(100) NOT NULL,
    metric_value FLOAT NOT NULL,
    metadata JSONB,
    recorded_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX idx_metrics_name ON system_metrics(metric_name);
CREATE INDEX idx_metrics_time ON system_metrics(recorded_at DESC);

-- Helper functions
CREATE OR REPLACE FUNCTION update_updated_at_column()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ language 'plpgsql';

-- Triggers for auto-updating timestamps
CREATE TRIGGER update_podcasts_updated_at BEFORE UPDATE ON podcasts
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

CREATE TRIGGER update_episodes_updated_at BEFORE UPDATE ON episodes
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

-- Initial data
INSERT INTO podcasts (series_name, description) VALUES 
('Default Podcast', 'Default podcast series for imported episodes')
ON CONFLICT (series_name) DO NOTHING;

-- Grant permissions (if needed for specific user)
-- GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO korado;
-- GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO korado;

-- Vacuum and analyze for optimal performance
VACUUM ANALYZE;
-- Knowledge Graph Schema for Korado Podcast
-- Entities, relationships, and graph queries

-- Entity types table
CREATE TABLE IF NOT EXISTS entity_types (
    id SERIAL PRIMARY KEY,
    name VARCHAR(50) UNIQUE NOT NULL,  -- person, topic, organization, location, concept
    description TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);

-- Entities table (nodes in the knowledge graph)
CREATE TABLE IF NOT EXISTS entities (
    id SERIAL PRIMARY KEY,
    entity_type_id INTEGER REFERENCES entity_types(id),
    name VARCHAR(255) NOT NULL,
    canonical_name VARCHAR(255),  -- normalized form for deduplication
    description TEXT,
    metadata JSONB DEFAULT '{}',  -- flexible storage for entity properties
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(canonical_name, entity_type_id)
);

CREATE INDEX IF NOT EXISTS idx_entities_canonical ON entities(canonical_name);
CREATE INDEX IF NOT EXISTS idx_entities_type ON entities(entity_type_id);
CREATE INDEX IF NOT EXISTS idx_entities_metadata ON entities USING gin(metadata);

-- Entity mentions (occurrences in segments)
CREATE TABLE IF NOT EXISTS entity_mentions (
    id SERIAL PRIMARY KEY,
    entity_id INTEGER REFERENCES entities(id) ON DELETE CASCADE,
    segment_id INTEGER REFERENCES segments(id) ON DELETE CASCADE,
    mention_text VARCHAR(500),  -- actual text as it appears
    start_char INTEGER,  -- position in segment text
    end_char INTEGER,
    confidence FLOAT DEFAULT 1.0,  -- NER confidence score
    created_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(entity_id, segment_id, start_char)
);

CREATE INDEX IF NOT EXISTS idx_entity_mentions_entity ON entity_mentions(entity_id);
CREATE INDEX IF NOT EXISTS idx_entity_mentions_segment ON entity_mentions(segment_id);

-- Relationship types (edge types in the knowledge graph)
CREATE TABLE IF NOT EXISTS relationship_types (
    id SERIAL PRIMARY KEY,
    name VARCHAR(100) UNIQUE NOT NULL,  -- MENTIONS, DISCUSSES, RELATED_TO, etc.
    inverse_name VARCHAR(100),  -- for bidirectional relationships
    description TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);

-- Entity relationships (edges in the knowledge graph)
CREATE TABLE IF NOT EXISTS entity_relationships (
    id SERIAL PRIMARY KEY,
    source_entity_id INTEGER REFERENCES entities(id) ON DELETE CASCADE,
    target_entity_id INTEGER REFERENCES entities(id) ON DELETE CASCADE,
    relationship_type_id INTEGER REFERENCES relationship_types(id),
    weight FLOAT DEFAULT 1.0,  -- relationship strength/confidence
    evidence_segment_ids INTEGER[],  -- segments that support this relationship
    metadata JSONB DEFAULT '{}',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(source_entity_id, target_entity_id, relationship_type_id)
);

CREATE INDEX IF NOT EXISTS idx_relationships_source ON entity_relationships(source_entity_id);
CREATE INDEX IF NOT EXISTS idx_relationships_target ON entity_relationships(target_entity_id);
CREATE INDEX IF NOT EXISTS idx_relationships_type ON entity_relationships(relationship_type_id);

-- Episode-Entity associations (for quick lookup)
CREATE TABLE IF NOT EXISTS episode_entities (
    episode_id INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
    entity_id INTEGER REFERENCES entities(id) ON DELETE CASCADE,
    mention_count INTEGER DEFAULT 1,
    first_mention_time FLOAT,  -- timestamp in episode
    importance_score FLOAT DEFAULT 0.0,  -- calculated importance
    PRIMARY KEY (episode_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_episode_entities_episode ON episode_entities(episode_id);
CREATE INDEX IF NOT EXISTS idx_episode_entities_entity ON episode_entities(entity_id);
CREATE INDEX IF NOT EXISTS idx_episode_entities_importance ON episode_entities(importance_score DESC);

-- Topic clusters for hierarchical organization
CREATE TABLE IF NOT EXISTS topics (
    id SERIAL PRIMARY KEY,
    name VARCHAR(255) UNIQUE NOT NULL,
    parent_topic_id INTEGER REFERENCES topics(id),  -- for hierarchy
    description TEXT,
    keywords TEXT[],
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_topics_parent ON topics(parent_topic_id);

-- Episode-Topic associations
CREATE TABLE IF NOT EXISTS episode_topics (
    episode_id INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
    topic_id INTEGER REFERENCES topics(id) ON DELETE CASCADE,
    relevance_score FLOAT DEFAULT 0.0,
    PRIMARY KEY (episode_id, topic_id)
);

-- Insert default entity types
INSERT INTO entity_types (name, description) VALUES
    ('person', 'People mentioned in episodes (guests, hosts, referenced individuals)'),
    ('topic', 'Main topics and themes discussed'),
    ('organization', 'Companies, institutions, groups'),
    ('location', 'Geographic locations, places'),
    ('concept', 'Technical terms, theories, ideas'),
    ('event', 'Historical events, incidents, happenings')
ON CONFLICT (name) DO NOTHING;

-- Insert default relationship types
INSERT INTO relationship_types (name, inverse_name, description) VALUES
    ('MENTIONS', 'MENTIONED_BY', 'Entity is mentioned in context of another'),
    ('DISCUSSES', 'DISCUSSED_IN', 'Episode/segment discusses a topic'),
    ('RELATED_TO', 'RELATED_TO', 'General semantic relationship'),
    ('EXPERT_IN', 'HAS_EXPERT', 'Person is expert in topic/field'),
    ('PART_OF', 'CONTAINS', 'Hierarchical relationship (subtopic of)'),
    ('WORKS_AT', 'EMPLOYS', 'Person works at organization'),
    ('LOCATED_IN', 'LOCATION_OF', 'Entity located in place'),
    ('CO_OCCURS', 'CO_OCCURS', 'Entities frequently appear together')
ON CONFLICT (name) DO NOTHING;

-- Insert default topics (Korado podcast common themes)
INSERT INTO topics (name, description, keywords) VALUES
    ('Tehnologija', 'Technology and innovation', ARRAY['technology', 'innovation', 'digital']),
    ('Umjetna inteligencija', 'Artificial Intelligence and ML', ARRAY['AI', 'machine learning', 'neural networks']),
    ('Politika', 'Politics and governance', ARRAY['politics', 'government', 'policy']),
    ('Ekonomija', 'Economics and business', ARRAY['economy', 'business', 'finance']),
    ('Društvo', 'Society and culture', ARRAY['society', 'culture', 'social']),
    ('Znanost', 'Science and research', ARRAY['science', 'research', 'academia'])
ON CONFLICT (name) DO NOTHING;

-- Helper views for graph queries

-- View: Entity co-occurrence network
CREATE OR REPLACE VIEW entity_cooccurrences AS
SELECT 
    e1.id as entity1_id,
    e2.id as entity2_id,
    e1.name as entity1_name,
    e2.name as entity2_name,
    COUNT(DISTINCT em1.segment_id) as cooccurrence_count,
    ARRAY_AGG(DISTINCT em1.segment_id) as shared_segments
FROM entity_mentions em1
JOIN entity_mentions em2 ON em1.segment_id = em2.segment_id AND em1.entity_id < em2.entity_id
JOIN entities e1 ON em1.entity_id = e1.id
JOIN entities e2 ON em2.entity_id = e2.id
GROUP BY e1.id, e2.id, e1.name, e2.name
HAVING COUNT(DISTINCT em1.segment_id) >= 2;

-- View: Episode knowledge graph summary
CREATE OR REPLACE VIEW episode_kg_summary AS
SELECT 
    e.id as episode_id,
    e.title,
    COUNT(DISTINCT ee.entity_id) as unique_entities,
    COUNT(DISTINCT et.topic_id) as unique_topics,
    ARRAY_AGG(DISTINCT ent.name) FILTER (WHERE ent.entity_type_id = (SELECT id FROM entity_types WHERE name = 'person')) as persons,
    ARRAY_AGG(DISTINCT ent.name) FILTER (WHERE ent.entity_type_id = (SELECT id FROM entity_types WHERE name = 'topic')) as topics
FROM episodes e
LEFT JOIN episode_entities ee ON e.id = ee.episode_id
LEFT JOIN entities ent ON ee.entity_id = ent.id
LEFT JOIN episode_topics et ON e.id = et.episode_id
GROUP BY e.id, e.title;

-- Functions for graph operations

-- Function: Get entity neighbors (1-hop traversal)
CREATE OR REPLACE FUNCTION get_entity_neighbors(entity_id_param INTEGER, relationship_type_name VARCHAR DEFAULT NULL)
RETURNS TABLE (
    neighbor_id INTEGER,
    neighbor_name VARCHAR,
    relationship_type VARCHAR,
    weight FLOAT
) AS $$
BEGIN
    RETURN QUERY
    SELECT 
        e.id,
        e.name,
        rt.name,
        er.weight
    FROM entity_relationships er
    JOIN entities e ON er.target_entity_id = e.id
    JOIN relationship_types rt ON er.relationship_type_id = rt.id
    WHERE er.source_entity_id = entity_id_param
        AND (relationship_type_name IS NULL OR rt.name = relationship_type_name)
    UNION
    SELECT 
        e.id,
        e.name,
        rt.inverse_name,
        er.weight
    FROM entity_relationships er
    JOIN entities e ON er.source_entity_id = e.id
    JOIN relationship_types rt ON er.relationship_type_id = rt.id
    WHERE er.target_entity_id = entity_id_param
        AND (relationship_type_name IS NULL OR rt.name = relationship_type_name)
    ORDER BY weight DESC;
END;
$$ LANGUAGE plpgsql;

-- Function: Find shortest path between entities (BFS)
CREATE OR REPLACE FUNCTION find_entity_path(
    start_entity_id INTEGER,
    end_entity_id INTEGER,
    max_depth INTEGER DEFAULT 3
)
RETURNS TABLE (
    path INTEGER[],
    path_length INTEGER
) AS $$
WITH RECURSIVE entity_paths AS (
    -- Base case: start entity
    SELECT 
        ARRAY[start_entity_id] as path,
        start_entity_id as current_entity,
        0 as depth
    
    UNION ALL
    
    -- Recursive case: extend paths
    SELECT 
        ep.path || er.target_entity_id,
        er.target_entity_id,
        ep.depth + 1
    FROM entity_paths ep
    JOIN entity_relationships er ON ep.current_entity = er.source_entity_id
    WHERE 
        ep.depth < max_depth
        AND NOT er.target_entity_id = ANY(ep.path)  -- avoid cycles
)
SELECT path, array_length(path, 1) - 1 as path_length
FROM entity_paths
WHERE current_entity = end_entity_id
ORDER BY path_length
LIMIT 1;
$$ LANGUAGE sql;

COMMENT ON TABLE entities IS 'Knowledge graph nodes: people, topics, organizations, concepts';
COMMENT ON TABLE entity_relationships IS 'Knowledge graph edges: relationships between entities';
COMMENT ON TABLE entity_mentions IS 'Entity occurrences in specific segments';

-- Feedback table: thumbs-up/down on answers for quality monitoring and future fine-tuning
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

-- Knowledge facts extracted from episodes (structured Korado knowledge)
CREATE TABLE IF NOT EXISTS knowledge_facts (
    id          SERIAL PRIMARY KEY,
    episode_id  INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
    fact_type   VARCHAR(20) NOT NULL CHECK (fact_type IN ('opinion', 'fact', 'experience', 'belief', 'recommendation')),
    topic       TEXT NOT NULL,
    statement   TEXT NOT NULL,
    source_text TEXT,           -- original transcript excerpt
    confidence  VARCHAR(10) NOT NULL DEFAULT 'medium' CHECK (confidence IN ('high', 'medium', 'low')),
    embedding   vector(384),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_knowledge_facts_episode ON knowledge_facts(episode_id);
CREATE INDEX IF NOT EXISTS idx_knowledge_facts_type ON knowledge_facts(fact_type);
CREATE INDEX IF NOT EXISTS idx_knowledge_facts_topic ON knowledge_facts USING GIN (to_tsvector('simple', topic));
CREATE INDEX IF NOT EXISTS idx_knowledge_facts_embedding ON knowledge_facts USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64);

-- Additional HNSW index on segment embeddings for faster ANN search
-- (IVFFlat index already exists on segments.embedding — HNSW has better recall)
CREATE INDEX IF NOT EXISTS segments_embedding_hnsw_idx
    ON segments USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);
COMMENT ON TABLE episode_entities IS 'Aggregated entity-episode associations with importance scores';
