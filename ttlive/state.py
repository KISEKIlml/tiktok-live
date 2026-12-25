from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .util import (
    append_jsonl,
    atomic_write_json,
    now_iso,
    pid_alive,
    read_json,
    safe_name,
    sanitize_text,
)


ACTIVE_PHASES = {
    "starting",
    "resolving",
    "probing",
    "recording",
    "reconnecting",
    "switching",
    "stopping",
    "finalizing",
}
TERMINAL_PHASES = {"completed", "stopped", "failed", "rate_limited", "offline", "crashed", "recovered"}


@dataclass
class JobPaths:
    job_dir: Path
    job_id: str
    job_json: Path
    status_json: Path
    worker_log: Path
    events_jsonl: Path
    segments_dir: Path
    mp4_dir: Path
    probes_dir: Path
    manifest_json: Path
    stop_flag: Path
    worker_pid: Path
    ffmpeg_pid: Path

    @classmethod
    def create(cls, state_root: Path, job_id: str) -> "JobPaths":
        job_dir = state_root / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=False)
        paths = cls(
            job_dir=job_dir,
            job_id=job_id,
            job_json=job_dir / "job.json",
            status_json=job_dir / "status.json",
            worker_log=job_dir / "worker.log",
            events_jsonl=job_dir / "events.jsonl",
            segments_dir=job_dir / "segments",
            mp4_dir=job_dir / "mp4",
            probes_dir=job_dir / "probe",
            manifest_json=job_dir / "manifest.json",
            stop_flag=job_dir / "STOP",
            worker_pid=job_dir / "worker.pid",
            ffmpeg_pid=job_dir / "ffmpeg.pid",
        )
        paths.segments_dir.mkdir()
        paths.mp4_dir.mkdir()
        paths.probes_dir.mkdir()
        return paths

    @classmethod
    def load(cls, state_root: Path, job_id: str) -> "JobPaths":
        job_dir = state_root / "jobs" / job_id
        return cls(
            job_dir=job_dir,
            job_id=job_id,
            job_json=job_dir / "job.json",
            status_json=job_dir / "status.json",
            worker_log=job_dir / "worker.log",
            events_jsonl=job_dir / "events.jsonl",
            segments_dir=job_dir / "segments",
            mp4_dir=job_dir / "mp4",
            probes_dir=job_dir / "probe",
            manifest_json=job_dir / "manifest.json",
            stop_flag=job_dir / "STOP",
            worker_pid=job_dir / "worker.pid",
            ffmpeg_pid=job_dir / "ffmpeg.pid",
        )


class StatusStore:
    """Thread-safe status.json + events.jsonl writer."""

    def __init__(self, paths: JobPaths):
        self.paths = paths
        self._lock = threading.RLock()
        self.data: dict[str, Any] = read_json(paths.status_json, default={}) or {}

    def update(self, **values: Any) -> dict[str, Any]:
        with self._lock:
            self.data.update(values)
            self.data["updated_at"] = now_iso()
            atomic_write_json(self.paths.status_json, self.data)
            return dict(self.data)

    def setdefault(self, **values: Any) -> dict[str, Any]:
        with self._lock:
            changed = False
            for key, value in values.items():
                if key not in self.data:
                    self.data[key] = value
                    changed = True
            if changed:
                self.data["updated_at"] = now_iso()
                atomic_write_json(self.paths.status_json, self.data)
            return dict(self.data)

    def append_anomaly(self, message: str, **extra: Any) -> None:
        with self._lock:
            anomalies = self.data.setdefault("anomalies", [])
            record = {"at": now_iso(), "message": sanitize_text(message)}
            record.update(extra)
            anomalies.append(record)
            self.data["updated_at"] = now_iso()
            atomic_write_json(self.paths.status_json, self.data)
            append_jsonl(self.paths.events_jsonl, {"event": "anomaly", **record})

    def event(self, event: str, **fields: Any) -> None:
        payload = {"at": now_iso(), "event": event}
        for key, value in fields.items():
            payload[key] = sanitize_text(str(value)) if isinstance(value, str) else value
        append_jsonl(self.paths.events_jsonl, payload)


class JobStore:
    def __init__(self, state_root: Path):
        self.state_root = state_root
        self.jobs_dir = state_root / "jobs"

    def paths(self, job_id: str) -> JobPaths:
        return JobPaths.load(self.state_root, job_id)

    def all_statuses(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if not self.jobs_dir.is_dir():
            return results
        for entry in sorted(self.jobs_dir.iterdir()):
            if not entry.is_dir():
                continue
            status = read_json(entry / "status.json")
            if isinstance(status, dict):
                status.setdefault("job_id", entry.name)
                results.append(status)
        results.sort(key=lambda s: s.get("created_at") or "", reverse=True)
        return results

    def active_statuses(self) -> list[dict[str, Any]]:
        active = []
        for status in self.all_statuses():
            phase = status.get("phase")
            pid = status.get("pid")
            if phase in ACTIVE_PHASES and pid_alive(pid):
                active.append(status)
        return active

    def find(self, query: str) -> dict[str, Any] | None:
        query = query.strip()
        if not query:
            return None
        statuses = self.all_statuses()
        exact = [s for s in statuses if s.get("job_id") == query]
        if exact:
            return exact[0]
        matches = [
            s
            for s in statuses
            if str(s.get("job_id", "")).startswith(query)
            or str(s.get("live_id", "")) == query
            or str(s.get("author", "")).lstrip("@").lower() == query.lstrip("@").lower()
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def find_many(self, query: str) -> list[dict[str, Any]]:
        statuses = self.all_statuses()
        return [
            s
            for s in statuses
            if str(s.get("job_id", "")).startswith(query)
            or str(s.get("live_id", "")) == query
            or str(s.get("author", "")).lstrip("@").lower() == query.lstrip("@").lower()
        ]


def new_job_id(author: str) -> str:
    from datetime import datetime

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{safe_name(author.lstrip('@'), 'tiktok')}_{stamp}"


def status_brief(status: dict[str, Any]) -> str:
    phase = status.get("phase", "?")
    quality = status.get("quality") or {}
    q = ""
    if quality:
        q = f" {quality.get('width', '?')}x{quality.get('height', '?')}@{quality.get('fps', '?')}fps"
    return f"{status.get('job_id')} [{phase}] @{status.get('author', '?')} live={status.get('live_id', '?')}{q}"
