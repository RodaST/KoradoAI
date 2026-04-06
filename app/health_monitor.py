"""
Health monitoring system for detecting and recovering from stuck jobs.
"""
import logging
import time
import json
from datetime import datetime, timedelta
from typing import Optional
from redis import Redis

logger = logging.getLogger("korado.health_monitor")


class HealthMonitor:
    """
    Monitors job health and detects stalls/timeouts.
    """
    
    # Timeouts per phase (in seconds)
    PHASE_TIMEOUTS = {
        "init": 60,              # 1 minute
        "diarizing": 900,        # 15 minutes (can be slow for long files)
        "transcribing": 1800,    # 30 minutes (slowest phase)
        "speaker_filtering": 300, # 5 minutes
        "qa_extract": 600,       # 10 minutes
        "kg_extract": 600,       # 10 minutes
        "embeddings": 600,       # 10 minutes
        "complete": 60,          # 1 minute
    }
    
    # Maximum time without any update
    HEARTBEAT_TIMEOUT = 300  # 5 minutes
    
    def __init__(self, redis_client: Redis):
        self.redis = redis_client
        
    def check_job_health(self, video_id: str = None) -> dict:
        """
        Check if a job is healthy or stuck.
        
        Returns:
            {
                "healthy": bool,
                "issue": str or None,
                "recommendation": str or None,
                "details": dict
            }
        """
        # Get current status from file-based storage
        from .status import IngestStatus
        status_obj = IngestStatus()
        status = status_obj.read()
        
        # If video_id specified, check if it matches
        if video_id and status.get("video_id") != video_id:
            return {
                "healthy": True,
                "issue": None,
                "recommendation": None,
                "details": {}
            }
        
        if not status.get("active"):
            return {
                "healthy": True,
                "issue": None,
                "recommendation": None,
                "details": status
            }
        
        # Parse timestamps
        started_at_str = status.get("started_at")
        updated_at_str = status.get("updated_at")
        
        if not started_at_str or not updated_at_str:
            return {
                "healthy": True,
                "issue": "missing_timestamps",
                "recommendation": "Status data incomplete",
                "details": status
            }
        
        try:
            started_at = datetime.fromisoformat(started_at_str)
            updated_at = datetime.fromisoformat(updated_at_str)
        except (ValueError, TypeError) as e:
            logger.warning(f"Invalid timestamp format for {video_id}: {e}")
            return {
                "healthy": True,
                "issue": "invalid_timestamps",
                "recommendation": "Status data corrupted",
                "details": status
            }
        
        now = datetime.now()
        time_since_start = (now - started_at).total_seconds()
        time_since_update = (now - updated_at).total_seconds()
        
        phase = status.get("phase", "unknown")
        percent = status.get("percent", 0)
        
        # Check 1: Heartbeat timeout (no updates for too long)
        if time_since_update > self.HEARTBEAT_TIMEOUT:
            return {
                "healthy": False,
                "issue": "heartbeat_timeout",
                "recommendation": f"No updates for {int(time_since_update/60)} minutes. Job may be stuck or crashed. Consider restarting the worker.",
                "details": {
                    **status,
                    "time_since_update_sec": time_since_update,
                    "timeout_threshold_sec": self.HEARTBEAT_TIMEOUT
                }
            }
        
        # Check 2: Phase-specific timeout
        phase_timeout = self.PHASE_TIMEOUTS.get(phase, 600)  # Default 10 min
        
        # For phases with known duration, check if we're taking too long
        if time_since_update > phase_timeout:
            return {
                "healthy": False,
                "issue": "phase_timeout",
                "recommendation": f"Phase '{phase}' exceeded timeout ({int(phase_timeout/60)} min). Job may be stuck. Consider restarting.",
                "details": {
                    **status,
                    "time_since_update_sec": time_since_update,
                    "phase_timeout_sec": phase_timeout
                }
            }
        
        # Check 3: Progress stuck (same percentage for too long)
        # Store last known progress in Redis
        progress_key = f"ingest:progress_tracker:{video_id}"
        last_progress = self.redis.get(progress_key)
        
        if last_progress:
            try:
                last_data = json.loads(last_progress)
                last_percent = last_data.get("percent", 0)
                last_time = datetime.fromisoformat(last_data.get("time"))
                
                # If progress hasn't changed in 5 minutes
                if percent == last_percent and (now - last_time).total_seconds() > 300:
                    return {
                        "healthy": False,
                        "issue": "progress_stalled",
                        "recommendation": f"Progress stuck at {percent}% for {int((now - last_time).total_seconds()/60)} minutes. Job may be frozen.",
                        "details": {
                            **status,
                            "stuck_since": last_time.isoformat(),
                            "stuck_duration_sec": (now - last_time).total_seconds()
                        }
                    }
            except (ValueError, TypeError, json.JSONDecodeError):
                pass
        
        # Update progress tracker
        self.redis.setex(
            progress_key,
            3600,  # 1 hour TTL
            json.dumps({"percent": percent, "time": now.isoformat()})
        )
        
        # Check 4: Total job runtime excessive
        # Estimate: ~1-2x audio duration for full pipeline
        duration_sec = status.get("duration_sec")
        if duration_sec and time_since_start > (duration_sec * 3):
            return {
                "healthy": False,
                "issue": "excessive_runtime",
                "recommendation": f"Job running for {int(time_since_start/60)} minutes (3x audio duration). May indicate performance issues.",
                "details": {
                    **status,
                    "runtime_sec": time_since_start,
                    "expected_max_sec": duration_sec * 3
                }
            }
        
        # All checks passed
        return {
            "healthy": True,
            "issue": None,
            "recommendation": None,
            "details": status
        }
    
    def get_all_active_jobs(self) -> list:
        """Get all active ingestion jobs."""
        from .status import IngestStatus
        status_obj = IngestStatus()
        status = status_obj.read()
        
        jobs = []
        if status.get("active"):
            jobs.append({
                "video_id": status.get("video_id", "unknown"),
                "status": status
            })
        
        return jobs
    
    def monitor_all_jobs(self) -> dict:
        """
        Monitor all active jobs and return health report.
        
        Returns:
            {
                "healthy_count": int,
                "unhealthy_count": int,
                "jobs": [
                    {
                        "video_id": str,
                        "healthy": bool,
                        "issue": str or None,
                        "recommendation": str or None
                    }
                ]
            }
        """
        active_jobs = self.get_all_active_jobs()
        results = []
        healthy_count = 0
        unhealthy_count = 0
        
        for job in active_jobs:
            video_id = job["video_id"]
            health = self.check_job_health(video_id)
            
            if health["healthy"]:
                healthy_count += 1
            else:
                unhealthy_count += 1
                logger.warning(
                    f"Unhealthy job detected: {video_id} - {health['issue']} - {health['recommendation']}"
                )
            
            results.append({
                "video_id": video_id,
                **health
            })
        
        return {
            "healthy_count": healthy_count,
            "unhealthy_count": unhealthy_count,
            "total_active": len(active_jobs),
            "jobs": results
        }
    
    def auto_recover_job(self, video_id: str = None) -> dict:
        """
        Attempt to auto-recover a stuck job.
        
        Returns:
            {
                "success": bool,
                "action_taken": str,
                "message": str
            }
        """
        health = self.check_job_health(video_id)
        
        if health["healthy"]:
            return {
                "success": False,
                "action_taken": "none",
                "message": "Job is healthy, no recovery needed"
            }
        
        issue = health["issue"]
        
        # Mark job as failed and clear status
        try:
            from .status import IngestStatus
            status_obj = IngestStatus()
            status = status_obj.read()
            
            if status.get("active"):
                status_obj.done(
                    ok=False,
                    message=f"Job auto-terminated due to {issue}: {health['recommendation']}"
                )
                
                logger.info(f"Auto-recovered job {video_id or 'current'}: marked as failed due to {issue}")
                
                return {
                    "success": True,
                    "action_taken": "terminate",
                    "message": f"Job terminated due to {issue}"
                }
            else:
                return {
                    "success": False,
                    "action_taken": "none",
                    "message": "No active job to recover"
                }
        except Exception as e:
            logger.error(f"Failed to auto-recover job {video_id}: {e}")
            return {
                "success": False,
                "action_taken": "error",
                "message": str(e)
            }
