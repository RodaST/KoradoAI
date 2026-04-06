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
COMMENT ON TABLE episode_entities IS 'Aggregated entity-episode associations with importance scores';
