#!/usr/bin/env python3
"""
Recovery script to complete failed ingestion from existing SRT files.
Usage: python scripts/recover_ingestion.py <episode_id>
"""

import sys
import os
import re
from pathlib import Path

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from app.database import (
    get_connection,
    atomic_transaction,
    delete_episode_data,
    insert_segments_batch,
    update_episode_status,
    get_db_cursor
)
from app.status import IngestStatus
from app.qa_extract import extract_qa_for_episode
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
SUBS_DIR = DATA_DIR / "subs"

def parse_srt_time(time_str):
    """Parse SRT timestamp (HH:MM:SS,mmm) to seconds."""
    h, m, rest = time_str.split(':')
    s, ms = rest.split(',')
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0

def load_segments_from_srt(srt_path: Path):
    """Parse SRT file and return segments list."""
    segments = []
    
    with open(srt_path, 'r', encoding='utf-8') as f:
        content = f.read()
    
    # Split by double newline to get subtitle blocks
    blocks = content.strip().split('\n\n')
    
    for block in blocks:
        lines = block.strip().split('\n')
        if len(lines) < 3:
            continue
            
        # Parse timestamp line (format: 00:00:00,000 --> 00:00:05,000)
        time_match = re.search(r'(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})', lines[1])
        if not time_match:
            continue
            
        start = parse_srt_time(time_match.group(1))
        end = parse_srt_time(time_match.group(2))
        text = '\n'.join(lines[2:])
        
        segments.append({
            'start': start,
            'end': end,
            'text': text,
            'speaker': None  # No speaker info in basic SRT
        })
    
    return segments

def get_episode_id_from_db(title: str):
    """Find episode_id in database by title."""
    with get_db_cursor() as cur:
        cur.execute("SELECT id FROM episodes WHERE title = %s", (title,))
        row = cur.fetchone()
        return row['id'] if row else None

def recover_ingestion(episode_title: str, guest_speaker: str = None):
    """Complete ingestion from existing SRT file."""
    logger.info(f"Starting recovery for: {episode_title}")
    
    # Find SRT file - try exact match first, then pattern
    srt_files = list(SUBS_DIR.glob("*.srt"))
    logger.info(f"Found {len(srt_files)} SRT files in {SUBS_DIR}")
    
    # Filter by title (flexible matching)
    matching = [f for f in srt_files if episode_title.replace(' ', '_') in f.name or episode_title in f.name]
    
    if not matching:
        logger.error(f"No SRT file found for {episode_title}")
        logger.info(f"Available files: {[f.name for f in srt_files]}")
        return False
    
    srt_files = matching
    
    srt_path = srt_files[0]
    vtt_path = srt_path.with_suffix('.vtt')
    logger.info(f"Found SRT: {srt_path}")
    
    # Parse segments
    segments = load_segments_from_srt(srt_path)
    logger.info(f"Loaded {len(segments)} segments from SRT")
    
    if not segments:
        logger.error("No segments found in SRT file")
        return False
    
    # Get episode ID from database
    episode_db_id = get_episode_id_from_db(episode_title)
    if not episode_db_id:
        logger.error(f"Episode not found in database: {episode_title}")
        return False
    
    logger.info(f"Found episode in database: ID={episode_db_id}")
    
    status = IngestStatus()
    
    # Step 1: Store segments in database
    try:
        status.set_phase("writing_db", percent=93)
        logger.info("Storing segments in database...")
        
        conn = get_connection()
        with atomic_transaction(conn):
            # Delete old data for idempotent reprocessing
            delete_episode_data(episode_db_id)
            
            # Insert segments
            insert_segments_batch(episode_db_id, segments)
            
            # Update episode status to completed
            update_episode_status(episode_db_id, "completed")
        
        logger.info(f"✓ Stored {len(segments)} segments in database")
    except Exception as e:
        logger.error(f"Database storage failed: {e}")
        status.done(ok=False, message=f"Database error: {e}")
        return False
    
    # Step 2: Extract Q&A pairs
    try:
        status.set_phase("qa_extract", percent=94)
        logger.info("Extracting Q/A pairs...")
        qa_count = extract_qa_for_episode(episode_db_id)
        logger.info(f"✓ Extracted {qa_count} Q/A pairs")
    except Exception as e:
        logger.warning(f"QA extraction failed: {e}")
        # Continue anyway
    
    # Step 3: Extract entities and build knowledge graph
    try:
        status.set_phase("kg_extract", percent=97)
        logger.info("Extracting entities for knowledge graph...")
        from app.knowledge_graph import extract_entities_for_episode
        kg_stats = extract_entities_for_episode(episode_db_id, guest_speaker)
        logger.info(f"✓ KG extraction complete: {kg_stats}")
    except Exception as e:
        logger.warning(f"Knowledge graph extraction failed: {e}")
        # Continue anyway
    
    # Step 4: Build embeddings (done later via build_index)
    # Embeddings are built from QA pairs, not directly from segments
    # Users can call /admin/rebuild-index endpoint after ingestion
    
    # Done!
    status.done(ok=True, message="Recovery completed successfully")
    logger.info(f"✅ Recovery complete for episode: {episode_title}")
    return True

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python scripts/recover_ingestion.py <episode_title> [guest_speaker]")
        print("\nExample:")
        print("  python scripts/recover_ingestion.py 'Explora 30-12-2025-'")
        sys.exit(1)
    
    episode_title = sys.argv[1]
    guest_speaker = sys.argv[2] if len(sys.argv) > 2 else None
    
    success = recover_ingestion(episode_title, guest_speaker)
    sys.exit(0 if success else 1)
