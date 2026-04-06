# 02 — Ingestion Pipeline

## Overview

Ingestion converts a raw MP3 file into a fully indexed, searchable knowledge structure. It is the most expensive operation in the system (both in time and API cost) and the one most likely to fail partway through.

The current pipeline runs sequentially in a single RQ worker job. The improved design converts this into a DAG with parallel steps, per-step retries, and failure isolation.

---

## Current Pipeline (Sequential)

```
MP3 File Uploaded
      │
      ▼ [web] enqueue job → Redis queue
      │
      ▼ [worker] picks up job
      │
1. Speaker Diarization    (optional, ~2-5 min for 60min audio)
      │                    pyannote.audio, requires HF_TOKEN
      │                    output: list of {speaker, start, end} segments
      │
2. Transcription          (~30s Groq, ~40min local CPU Whisper)
      │                    Groq: split into 10min chunks at 64kbps → call API sequentially
      │                    Local: faster-whisper, large-v3-turbo, int8_float32
      │                    output: list of {text, start, end} segments
      │
3. CJK Hallucination Filter
      │                    unicodedata script detection, strips non-Latin characters
      │                    drops segments where >30% of chars are CJK/Arabic/etc.
      │
4. Speaker Filtering      (only if diarization succeeded)
      │                    match transcript segments to diarized speaker timeline
      │                    keep only segments attributed to the guest speaker
      │
5. Segment Storage        (PostgreSQL)
      │                    INSERT INTO segments (episode_id, start_time, end_time, text, speaker_id)
      │
6. Segment Embedding      (~30s for 200 segments)
      │                    SentenceTransformer.encode() in batches of 32
      │                    UPDATE segments SET embedding = %s
      │
7. QA Extraction          (~3-5 min for full episode)
      │                    batch 10 segments per Claude Haiku call
      │                    extract question-answer pairs
      │                    INSERT INTO qa_pairs
      │
8. Index Rebuild          (re-embeds ALL qa_pairs, not just new ones)
      │                    build_index() → embed all, UPDATE qa_pairs SET embedding
      │
9. Knowledge Extraction   (~2-3 min for full episode)
      │                    batch 8 segments per Claude Haiku call
      │                    extract facts (opinion, belief, experience, etc.)
      │                    INSERT INTO knowledge_facts
      │
      ▼
Episode status → completed
```

---

## Critical Problems with Current Design

### Problem 1: Full Re-embed on Every Ingestion

`build_index()` in step 8 fetches ALL qa_pairs from the database and embeds them all. If you have 3 episodes with 150 QA pairs each = 450 pairs. Adding a 4th episode with 120 new pairs triggers embedding of all 570 pairs, not just the 120 new ones.

Fix: Mark newly inserted QA pairs with `embedding IS NULL`. `build_index()` should only process rows where `embedding IS NULL`.

```sql
SELECT id, question, answer FROM qa_pairs WHERE embedding IS NULL
```

### Problem 2: Sequential Groq Chunks Without Rate-Limit Awareness

A 3-hour podcast = 18 chunks of 10 minutes. The current code calls Groq sequentially with no sleep between chunks. Groq's free tier is 7200 seconds/hour. 18 chunks × 10 minutes = 180 minutes of audio. This approaches the hourly limit in a single job.

Fix: After each Groq call, check the response headers for `x-ratelimit-remaining-audio-seconds`. If below a threshold, sleep until the window resets.

### Problem 3: No Retry at the Step Level

If Claude Haiku returns an error during QA extraction (network timeout, 503), the entire ingestion job fails. The episode is marked `failed` and must be re-ingested from scratch — including re-transcribing audio that already succeeded.

Fix: Persist step outputs. Store transcription segments in DB before QA extraction begins. If QA extraction fails, the next retry resumes from step 7, not step 1.

### Problem 4: Speaker Diarization Is All-or-Nothing

If diarization fails (no HF_TOKEN, model error, timeout), the system falls through and indexes ALL speakers' segments. This means the host's questions get indexed as Korado's answers. The `speaker_filtered` flag then becomes `False`, making the episode appear broken.

Current workaround: `speaker_filtered = True` is now hardcoded as the default (recent change). This is a band-aid. The proper fix is: if diarization fails, log a warning and mark the episode for manual review, but still index it (accepting some host content) rather than silently broken.

---

## Improved Pipeline (DAG-Based)

Convert the sequential pipeline into a directed acyclic graph where independent steps run in parallel and each step has its own retry logic.

```
MP3 File
    │
    ▼
[DAG Start] ─────────────────────────────────────────────────┐
    │                                                        │
    ▼                                                        ▼
[Step A] Extract Metadata              [Step B] Speaker Diarization
  ffprobe: duration, bitrate             pyannote.audio
  → store in episodes table             → {speaker, start, end} list
  ~1 second                             ~2-5 min for 60min audio
    │                                        │
    └──────────────┬─────────────────────────┘
                   ▼
         [Step C] Transcription
           Groq API (preferred) or local Whisper
           Rate-limit aware: track audio seconds used
           Retry: up to 3x with exponential backoff
           → raw segments with timestamps
                   │
                   ▼
         [Step D] Alignment + Cleaning
           Align transcript to diarization timeline
           CJK hallucination filter
           Guest speaker extraction (or full transcript if diarization failed)
           → cleaned, filtered segments
                   │
          ┌────────┴────────┐
          ▼                 ▼
    [Step E]           [Step F] 
    Store Segments     (reserved for future: SRT export)
    + Embed segments
    pgvector UPDATE
          │
    ┌─────┴────────────────────┐
    ▼                         ▼
[Step G] QA Extraction    [Step H] Knowledge Extraction
  Claude Haiku               Claude Haiku
  10 segments/batch          8 segments/batch
  Retry: 3x per batch        Retry: 3x per batch
  Quality gate: min length,  5 fact types
  semantic deduplication     embed + store
          │                         │
          └──────────┬──────────────┘
                     ▼
            [Step I] Index Update
              Only embed QA pairs where embedding IS NULL
              Incremental: ~5s for 120 new pairs
              NOT a full rebuild
                     │
                     ▼
            [Step J] Episode Summary Generation
              Claude Haiku or Sonnet
              Generate structured 500-word summary
              Store in episode_summaries table
              (one-time cost, reused on every summary query)
                     │
                     ▼
            Episode status → completed
```

---

## Retry Strategy

Each step should have independent retry logic:

| Step | Max Retries | Backoff | On Final Failure |
|---|---|---|---|
| Diarization | 2 | 60s | Skip, continue without speaker filter |
| Transcription (per chunk) | 3 | 30s × attempt | Fail episode |
| Segment storage | 1 | — | Fail episode |
| QA extraction (per batch) | 3 | 10s × attempt | Skip batch, continue |
| Knowledge extraction (per batch) | 3 | 10s × attempt | Skip batch, continue |
| Index update | 2 | 30s | Warn, episode still usable |
| Summary generation | 2 | 30s | Skip, will generate on first summary query |

The key insight: **QA extraction and knowledge extraction failures should be batch-level, not episode-level.** If Claude fails on batch 5 of 20, the remaining 15 batches should still run. The episode can be partially indexed and still useful.

---

## Proposed: Celery + Redis vs Current RQ

| Feature | RQ (current) | Celery | Temporal |
|---|---|---|---|
| Setup complexity | Low | Medium | High |
| DAG support | No (manual) | Yes (canvas/chord) | Yes (native) |
| Per-step retry | Manual | Built-in | Built-in |
| Step result persistence | No | Optional (result backend) | Yes |
| Visibility | RQ dashboard | Flower | Temporal UI |
| Cost | Free | Free | Free (self-hosted) |
| Recommended when | <10 episodes/day | <1000 jobs/day | Enterprise scale |

**Recommendation:** Stay with RQ but convert the single worker function into explicit checkpoints:

```python
def enqueue_ingest_single_mp3(mp3_path):
    episode_id = step_create_episode(mp3_path)          # creates DB record
    step_diarize(episode_id)                            # writes diarization_data to DB
    step_transcribe(episode_id)                         # writes segments to DB
    step_filter_and_embed(episode_id)                   # updates segments.embedding
    step_extract_qa(episode_id)                         # writes qa_pairs
    step_extract_knowledge(episode_id)                  # writes knowledge_facts  
    step_build_index_incremental(episode_id)            # embeds new qa_pairs only
    step_generate_summary(episode_id)                   # writes episode_summaries
    step_mark_completed(episode_id)
```

Each `step_*` function reads the current episode state from DB, skips if already done, executes if not, and writes its result before returning. This makes the pipeline **idempotent**: you can re-run any step or the full job without duplicating data.

---

## Ingestion Status Tracking

The current `IngestStatus` class writes a single JSON file (`data/ingest_status.json`). This works for one active job at a time. For parallel jobs, switch to DB-backed status:

```sql
-- ingestion_jobs table already exists in init.sql
UPDATE ingestion_jobs SET 
    phase = 'transcription',
    progress_percent = 35,
    current_message = 'Transcribing chunk 4/18...'
WHERE job_id = %s;
```

The SSE endpoint (`/admin/stream`) can then query the DB instead of reading a file.

---

## Cost Breakdown per Episode (60-minute podcast)

| Step | Tool | Cost |
|---|---|---|
| Transcription | Groq (free tier) | $0 |
| Transcription | Groq (paid, if >7200s/hr) | ~$0.06 |
| QA Extraction | Claude Haiku | ~$0.04 (200 segments × 10/batch × ~$0.002) |
| Knowledge Extraction | Claude Haiku | ~$0.03 (200 segments × 8/batch × ~$0.002) |
| Summary Generation | Claude Haiku | ~$0.003 |
| Embeddings | Local sentence-transformers | $0 |
| **Total per episode** | | **~$0.07-$0.10** |

This is extremely cost-efficient. The main opportunity for reduction is QA extraction — using a locally fine-tuned extraction model would eliminate this cost entirely.
