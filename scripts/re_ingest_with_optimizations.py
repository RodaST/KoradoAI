#!/usr/bin/env python3
"""
Re-ingest episode with new optimizations:
- Segment merging (300-1000 chars)
- LLM-based QA extraction
- Better context for answers
"""
import sys
import os
sys.path.insert(0, '/app')

from app.database import get_db_cursor, atomic_transaction, get_connection
from app.ingest import _transcribe_with_whisper, merge_short_segments, dedupe_and_merge_segments, insert_segments_batch
from app.qa_extract import extract_qa_for_episode
from app.rag import build_index
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def re_ingest_episode(episode_id: int):
    """Re-process episode with new segment merging and QA extraction."""
    
    # Get episode info
    with get_db_cursor() as cur:
        cur.execute("SELECT id, title, audio_path FROM episodes WHERE id = %s", (episode_id,))
        episode = cur.fetchone()
    
    if not episode:
        logger.error(f"Episode {episode_id} not found")
        return
    
    logger.info(f"Re-ingesting episode: {episode['title']}")
    logger.info(f"Audio path: {episode['audio_path']}")
    
    # Step 1: Delete old data
    logger.info("Deleting old segments and QA pairs...")
    with get_db_cursor() as cur:
        cur.execute("DELETE FROM qa_pairs WHERE episode_id = %s", (episode_id,))
        cur.execute("DELETE FROM segments WHERE episode_id = %s", (episode_id,))
    
    # Step 2: Re-transcribe (or load from existing SRT)
    audio_path = episode['audio_path']
    srt_path = audio_path.replace('/audio/', '/subs/').replace('.mp3', '.srt')
    
    logger.info(f"Looking for SRT: {srt_path}")
    
    if os.path.exists(srt_path):
        logger.info("Loading from existing SRT file...")
        # Parse SRT
        segments = parse_srt(srt_path)
    else:
        logger.info("SRT not found, would need to transcribe (skipping for now)")
        logger.info("Please ensure SRT file exists at: {srt_path}")
        return
    
    logger.info(f"Loaded {len(segments)} raw segments")
    
    # Step 3: Apply new deduplication
    segments = dedupe_and_merge_segments(segments)
    logger.info(f"After dedup: {len(segments)} segments")
    
    # Step 4: OPTIMIZATION - Merge short segments (300-1000 chars)
    logger.info("Applying segment merging optimization...")
    segments = merge_short_segments(segments, min_length=300, max_length=1000)
    logger.info(f"After merging: {len(segments)} segments")
    
    # Calculate stats
    if segments:
        avg_len = sum(len(s['text']) for s in segments) / len(segments)
        min_len = min(len(s['text']) for s in segments)
        max_len = max(len(s['text']) for s in segments)
        logger.info(f"Segment lengths: avg={avg_len:.0f}, min={min_len}, max={max_len}")
    
    # Step 5: Insert merged segments
    logger.info("Inserting new segments...")
    conn = get_connection()
    with atomic_transaction(conn):
        insert_segments_batch(episode_id, segments)
    
    # Step 6: Extract QA pairs with LLM (new optimization)
    logger.info("Extracting QA pairs with LLM...")
    qa_count = extract_qa_for_episode(episode_id)
    logger.info(f"Extracted {qa_count} QA pairs")
    
    # Step 7: Build vector index
    logger.info("Building vector index...")
    result = build_index(korado_only=False)
    logger.info(f"Index built: {result}")
    
    logger.info("✅ Re-ingestion complete!")
    
    # Show sample QA pairs
    with get_db_cursor() as cur:
        cur.execute("""
            SELECT question, LEFT(answer, 100) as answer_preview 
            FROM qa_pairs 
            WHERE episode_id = %s 
            LIMIT 5
        """, (episode_id,))
        samples = cur.fetchall()
    
    logger.info("\nSample QA pairs:")
    for i, qa in enumerate(samples, 1):
        logger.info(f"{i}. Q: {qa['question']}")
        logger.info(f"   A: {qa['answer_preview']}...")

def parse_srt(srt_path: str):
    """Parse SRT file into segments."""
    segments = []
    with open(srt_path, 'r', encoding='utf-8') as f:
        lines = f.readlines()
    
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        
        # Skip empty lines and index numbers
        if not line or line.isdigit():
            i += 1
            continue
        
        # Parse timestamp line
        if '-->' in line:
            times = line.split('-->')
            start_str = times[0].strip().replace(',', '.')
            end_str = times[1].strip().replace(',', '.')
            
            # Convert to seconds
            start_parts = start_str.split(':')
            start = float(start_parts[0]) * 3600 + float(start_parts[1]) * 60 + float(start_parts[2])
            
            end_parts = end_str.split(':')
            end = float(end_parts[0]) * 3600 + float(end_parts[1]) * 60 + float(end_parts[2])
            
            # Read text lines until next empty line
            i += 1
            text_lines = []
            while i < len(lines) and lines[i].strip():
                text_lines.append(lines[i].strip())
                i += 1
            
            text = ' '.join(text_lines)
            
            if text:
                segments.append({
                    'start': start,
                    'end': end,
                    'text': text,
                    'speaker_id': None
                })
        else:
            i += 1
    
    return segments

if __name__ == "__main__":
    episode_id = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    re_ingest_episode(episode_id)
