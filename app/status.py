import json, os, time
from pathlib import Path
from typing import Any, Dict

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
STATUS_PATH = DATA_DIR / "ingest_status.json"

def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")

class IngestStatus:
    """Coarse-grained ingest progress persisted to JSON for UI."""
    def __init__(self, path: Path = STATUS_PATH):
        self.path = path
        self.ensure_dir()

    def ensure_dir(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, payload: Dict[str, Any]):
        payload["updated_at"] = _now()
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def read(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {"active": False, "message": "idle"}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {"active": False, "message": "invalid status file"}

    # convenience helpers
    def start(self, video_id: str, title: str, url: str):
        self.write({
            "active": True, "phase": "starting", "percent": 0,
            "video_id": video_id, "title": title or "(bez naslova)", "url": url,
            "segments_done": 0, "segments_total": None, "eta_sec": None,
            "started_at": _now()
        })

    def set_phase(self, phase: str, percent: float | int | None = None, **kwargs):
        s = self.read()
        s["active"] = True
        s["phase"] = phase
        if percent is not None:
            s["percent"] = max(0, min(100, float(percent)))
        for k, v in kwargs.items():
            s[k] = v
        self.write(s)

    def queued(self, filename: str = ""):
        """Reset status immediately when a job is enqueued, before worker picks it up."""
        self.write({
            "active": True, "phase": "queued", "percent": 0,
            "title": filename or "...", "url": "",
            "segments_done": 0, "segments_total": None, "eta_sec": None,
            "started_at": _now()
        })

    def done(self, ok: bool = True, message: str = "done"):
        s = self.read()
        s["active"] = False
        s["phase"] = "done" if ok else "error"
        s["percent"] = 100 if ok else s.get("percent", 0)
        s["message"] = message
        self.write(s)
