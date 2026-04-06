# Legacy Code Cleanup Summary

**Date:** January 6, 2026  
**Reason:** System migrated from YouTube video ingestion to local MP3 processing

## Overview

The Korado podcast system was originally designed to download and process YouTube videos. It has since evolved to focus exclusively on processing local MP3 audio files with Croatian language support and Knowledge Graph entity extraction. This cleanup removes all legacy YouTube-related code and files.

## Files Removed

### 1. `data/yt_hr_transcripts.db`
- **Type:** SQLite 3.x database (40KB, 10 pages)
- **Last Modified:** September 28, 2024
- **Reason:** Replaced by PostgreSQL 15+ with pgvector extension
- **Backup:** `backup_20260106_234319/yt_hr_transcripts.db`

### 2. `scripts/backfill_driver.py`
- **Type:** Python script (81 lines)
- **Purpose:** Batch YouTube channel video ingestion
- **Dependencies:** Called `/ingest/backfill-next` endpoint (also removed)
- **Reason:** System no longer processes YouTube videos
- **Backup:** `backup_20260106_234319/backfill_driver.py`

### 3. Python Cache Files
- **Type:** `__pycache__` directories and `.pyc` files
- **Reason:** Routine cleanup for fresh bytecode compilation

## Code References Removed

### 1. `.env.production` (lines 36-38)
```env
# Removed YouTube Download section:
# YT_COOKIES=/app/cookies.txt
# YT_PO_TOKEN=your_token_here
```
- **Reason:** yt-dlp no longer used, cookies authentication not needed

### 2. `app/ingest.py` (lines 93-97)
```python
# Removed yt-dlp specific error handling:
# - "yt-dlp stderr: ..." message prefix
# - Cookie/authentication error hints
# - YouTube-specific error detection (403, private video, age-restricted)
```
- **Reason:** Subprocess error handling simplified for general-purpose use

### 3. `README.md`
- **Old:** "download audio/video (yt-dlp), transcribe..."
- **New:** "processing Croatian podcast audio files... transcribes using faster-whisper..."
- **Updated:** Service list from 3 to 6 (added postgres, prometheus, grafana)
- **Added:** Knowledge Graph, pgvector, health monitoring mentions

## API Endpoints Removed

### `/ingest/backfill-next` (POST)
- **Purpose:** Queue next video from YouTube channel for ingestion
- **Used By:** `scripts/backfill_driver.py`
- **Removed:** Line 153 in `app/main.py` has comment marking removal

## Architecture Changes

### Before (YouTube + SQLite)
- **Input:** YouTube video URLs via yt-dlp
- **Database:** SQLite file (`yt_hr_transcripts.db`)
- **Storage:** Local file-based
- **Authentication:** Cookies.txt for private videos

### After (MP3 + PostgreSQL)
- **Input:** Local MP3 files in `/app/data/audio/`
- **Database:** PostgreSQL 15+ with pgvector extension
- **Storage:** Database tables with ACID transactions
- **Features:** Knowledge Graph, Croatian NLP entity extraction, health monitoring

## Database Migration

| SQLite Tables | PostgreSQL Equivalent |
|---------------|----------------------|
| `transcripts` | `episodes`, `segments` |
| `embeddings` | `episodes.embedding` (pgvector) |
| N/A | `entities`, `entity_mentions`, `entity_relationships` (KG) |
| N/A | `entity_types`, `relationship_types`, `topics` (KG metadata) |

## Verification

All legacy references removed:
```bash
# No matches found for:
grep -r "yt-dlp" app/*.py
grep -r "YT_COOKIES" app/*.py
grep -r "cookies.txt" app/*.py

# Files confirmed deleted:
ls data/yt_hr_transcripts.db  # No such file
ls scripts/backfill_driver.py # No such file
```

## Current System Capabilities

1. **MP3 Ingestion:** Upload local audio files via `/ingest/start`
2. **Transcription:** Whisper large-v3 with Croatian language support
3. **Entity Extraction:** Persons, Organizations, Topics using Croatian NLP
4. **Knowledge Graph:** 8 tables with entity relationships and co-occurrence
5. **Vector Search:** pgvector for semantic episode retrieval
6. **QA Extraction:** Automatic question-answer pair generation
7. **Health Monitoring:** Automatic stuck job detection with recovery
8. **Metrics:** Prometheus + Grafana dashboard

## Backup Location

All removed files backed up to:
```
backup_20260106_234319/
├── yt_hr_transcripts.db    (40KB)
└── backfill_driver.py       (81 lines)
```

## Related Documentation

- `HEALTH_MONITORING.md` — Stuck job detection system
- `MONITORING_ENDPOINTS.md` — API endpoints documentation
- `SPEAKER_DIARIZATION.md` — Speaker identification pipeline
- `REFACTORING_SUMMARY.md` — SQLite to PostgreSQL migration notes
