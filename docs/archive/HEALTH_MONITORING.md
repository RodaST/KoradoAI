# 🏥 Health Monitoring System

## Overview

The Korado AI system now includes **automatic health monitoring** to detect and recover from stuck or stalled ingestion jobs.

---

## 🎯 Features

### 1. **Automatic Stall Detection**
- ✅ Detects jobs stuck at same progress for >5 minutes
- ✅ Identifies jobs with no heartbeat for >5 minutes  
- ✅ Catches phase-specific timeouts
- ✅ Flags excessive runtime (>3x audio duration)

### 2. **Visual Warnings**
- ⚠️ Yellow warning banner appears when issues detected
- 📊 Shows issue type and recommendation
- 🔘 "Check Health" button for manual checks
- 🔄 "Attempt Recovery" button to terminate stuck jobs

### 3. **Auto-Recovery**
- 🔧 Terminates stuck jobs gracefully
- 📝 Logs failure reason for debugging
- 🔄 Clears Redis state to allow retry

### 4. **API Endpoints**
- `/admin/health/monitor` - Check all active jobs
- `/admin/health/job/{id}` - Check specific job
- `/admin/health/recover/{id}` - Recover stuck job

---

## 📊 Detection Rules

### Heartbeat Timeout
```
Issue: No updates for >5 minutes
Action: Job likely crashed or worker died
Fix: Restart worker or recover job
```

### Phase Timeout
```
Phase-specific timeouts:
- init: 1 minute
- diarizing: 15 minutes
- transcribing: 30 minutes (longest phase)
- speaker_filtering: 5 minutes
- qa_extract: 10 minutes
- kg_extract: 10 minutes
- embeddings: 10 minutes
- complete: 1 minute

Issue: Phase exceeds timeout
Action: Job may be stuck in infinite loop
Fix: Check logs and recover
```

### Progress Stalled
```
Issue: Same percentage for >5 minutes
Action: Job frozen at specific step
Fix: Worker may be blocked, recover job
```

### Excessive Runtime
```
Issue: Total runtime >3x audio duration
Action: Performance problem or stuck
Fix: Check CPU/GPU usage, recover if needed
```

---

## 🖥️ UI Features

### Ingest Page (`/ingest.html`)

**Progress Section Enhanced:**
- 🔘 "Check Health" button (top right)
- ⚠️ Warning banner (appears when issues detected)
- ⏱️ Shows "Started" and "Last update" timestamps
- 🔄 "Attempt Recovery" button (in warning banner)

**Automatic Monitoring:**
- Health check runs every 60 seconds during ingestion
- Initial check after 2 minutes (gives job time to start)
- Stops monitoring when job completes

**Visual Indicators:**
```html
<!-- Healthy State -->
Processing Status
[================> 45%] transcribing

<!-- Stuck State -->
⚠️ Job May Be Stuck
Progress stuck at 45% for 6 minutes. Job may be frozen.
[Attempt Recovery]
[================> 45%] transcribing
```

---

## 🔌 API Reference

### 1. Monitor All Jobs

**Endpoint:** `GET /admin/health/monitor`

**Response:**
```json
{
  "healthy_count": 0,
  "unhealthy_count": 1,
  "total_active": 1,
  "jobs": [
    {
      "video_id": "Explora 30-12-2025-",
      "healthy": false,
      "issue": "progress_stalled",
      "recommendation": "Progress stuck at 10% for 6 minutes. Job may be frozen.",
      "details": {
        "phase": "transcribing",
        "percent": 10.0,
        "stuck_since": "2026-01-06T21:35:49",
        "stuck_duration_sec": 360
      }
    }
  ]
}
```

### 2. Check Specific Job

**Endpoint:** `GET /admin/health/job/{video_id}`

**Response:**
```json
{
  "healthy": false,
  "issue": "heartbeat_timeout",
  "recommendation": "No updates for 8 minutes. Job may be stuck or crashed. Consider restarting the worker.",
  "details": {
    "active": true,
    "phase": "transcribing",
    "percent": 10.0,
    "time_since_update_sec": 480,
    "timeout_threshold_sec": 300
  }
}
```

### 3. Recover Stuck Job

**Endpoint:** `POST /admin/health/recover/{video_id}`

**Response:**
```json
{
  "success": true,
  "action_taken": "terminate",
  "message": "Job terminated due to progress_stalled"
}
```

---

## 🛠️ How to Use

### From Browser (Recommended)

1. **Start ingestion:**
   ```
   Visit: http://localhost:8000/ingest.html
   Click "Ingest" on a file
   ```

2. **Monitor progress:**
   - Progress bar shows current phase
   - Timestamps show start and last update
   - System auto-checks health every 60 seconds

3. **If warning appears:**
   ```
   ⚠️ Job May Be Stuck
   Progress stuck at 45% for 6 minutes. Job may be frozen.
   [Attempt Recovery]
   ```
   - Review the warning message
   - Click "Attempt Recovery" if needed
   - System will terminate and clear the job

4. **Restart ingestion:**
   - Reload the page
   - Click "Ingest" again on the same file
   - Fresh job starts from beginning

### From API (Advanced)

```bash
# Check all jobs
curl http://localhost:8000/admin/health/monitor

# Check specific job
curl http://localhost:8000/admin/health/job/Explora-30-12-2025-

# Recover stuck job
curl -X POST http://localhost:8000/admin/health/recover/Explora-30-12-2025-
```

---

## 🔍 Troubleshooting

### Issue: False Positive Warnings

**Problem:** Warning appears but job is actually progressing

**Solution:**
- Transcription can be slow for long files
- Check if percentage is actually increasing
- Look at "Last update" timestamp
- If truly stuck >10 min at same %, recover

### Issue: Recovery Doesn't Help

**Problem:** After recovery, new job also gets stuck

**Possible Causes:**
1. **Worker crashed** - Check logs: `docker compose logs worker`
2. **Resource exhaustion** - Check: `docker stats`
3. **Bad audio file** - Try different file first
4. **Configuration issue** - Check Whisper model settings

**Solutions:**
```bash
# Restart worker
docker compose restart worker

# Check worker logs
docker compose logs worker --tail=50

# Check system resources
docker stats

# Try smaller file first
# Place shorter MP3 in data/audio/
```

### Issue: Job Stuck at Transcribing

**This is normal for:**
- Long files (>1 hour)
- Large Whisper model (large-v3)
- CPU-only transcription (no GPU)

**Expected times:**
- 30-60 min file: 15-30 min transcription
- GPU: 2-5x faster than CPU
- Model size matters: tiny < base < small < medium < large

**When to worry:**
- No progress for >30 minutes
- System shows <5% CPU usage
- Worker logs show no activity

---

## 📈 Performance Tips

### Speed Up Transcription

1. **Use smaller Whisper model:**
   ```env
   WHISPER_MODEL=medium  # instead of large-v3
   ```

2. **Enable GPU (if available):**
   ```env
   DEVICE=cuda
   COMPUTE_TYPE=float16
   ```

3. **Process shorter segments:**
   - Split long podcasts into parts
   - Ingest separately

### Reduce False Positives

1. **Increase timeouts** (edit `app/health_monitor.py`):
   ```python
   PHASE_TIMEOUTS = {
       "transcribing": 3600,  # 60 minutes instead of 30
   }
   ```

2. **Increase heartbeat timeout:**
   ```python
   HEARTBEAT_TIMEOUT = 600  # 10 minutes instead of 5
   ```

---

## 🎯 Best Practices

### ✅ Do:
- Monitor first ingestion closely to establish baseline
- Note how long transcription takes for your files
- Use health check manually if concerned
- Check worker logs if recovery needed multiple times
- Keep Redis running (health data stored there)

### ❌ Don't:
- Recover immediately when warning appears (give it a minute)
- Panic if transcription takes 20+ minutes (normal for CPU)
- Spam recovery button (once is enough)
- Ignore persistent issues (check logs!)

---

## 🔧 Configuration

### Environment Variables

```env
# Redis connection (required for health monitoring)
REDIS_URL=redis://redis:6379/0

# Whisper settings (affects transcription speed)
WHISPER_MODEL=large-v3      # tiny, base, small, medium, large-v3
DEVICE=cpu                  # cpu or cuda
COMPUTE_TYPE=int8           # int8, float16, float32
```

### Custom Timeouts

Edit `app/health_monitor.py`:

```python
class HealthMonitor:
    # Adjust these based on your hardware/files
    PHASE_TIMEOUTS = {
        "init": 60,
        "diarizing": 900,        # Increase if needed
        "transcribing": 1800,    # Increase for long files
        "speaker_filtering": 300,
        "qa_extract": 600,
        "kg_extract": 600,
        "embeddings": 600,
        "complete": 60,
    }
    
    HEARTBEAT_TIMEOUT = 300      # Increase if false positives
```

---

## 📝 Logs

### Health Monitor Logs

```bash
# View health monitoring activity
docker compose logs web | grep health_monitor

# Example output:
WARNING:korado.health_monitor:Unhealthy job detected: Explora-30-12-2025- - progress_stalled - Progress stuck at 10% for 6 minutes.
INFO:korado.health_monitor:Auto-recovered job Explora-30-12-2025-: marked as failed due to progress_stalled
```

### Worker Logs

```bash
# Check if worker is actually processing
docker compose logs worker --tail=50 --follow

# Look for:
- "Processing segment X/Y"
- "Transcribing audio..."
- "Extracting entities..."
```

---

## 🚀 Quick Reference

### Monitor Job Health (Browser)
```
1. Visit: http://localhost:8000/ingest.html
2. Click: "Check Health" button
3. If warning appears, review recommendation
4. Click: "Attempt Recovery" if needed
```

### Monitor Job Health (API)
```bash
# All jobs
curl http://localhost:8000/admin/health/monitor | jq

# Specific job
curl http://localhost:8000/admin/health/job/YOUR_VIDEO_ID | jq

# Recover
curl -X POST http://localhost:8000/admin/health/recover/YOUR_VIDEO_ID | jq
```

### Check Worker Status
```bash
# Is worker running?
docker compose ps worker

# What is worker doing?
docker compose logs worker --tail=20

# Restart worker
docker compose restart worker
```

---

## ✨ Summary

The health monitoring system provides:
- ✅ Automatic detection of 4 types of issues
- ✅ Visual warnings in the UI
- ✅ Manual health checks on demand
- ✅ One-click recovery from stuck states
- ✅ API endpoints for programmatic monitoring
- ✅ Configurable timeouts and thresholds

**Result:** You'll know immediately if something's wrong and can fix it with one click! 🎉
