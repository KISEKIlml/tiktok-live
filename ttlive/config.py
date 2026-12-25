from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .util import GiB


@dataclass(frozen=True)
class Settings:
    project_root: Path
    state_root: Path
    output_root: Path
    segment_seconds: int
    min_free_gib: float
    stop_free_gib: float
    retry_window_seconds: int
    probe_seconds: int
    max_probe_candidates: int
    upgrade_delay_seconds: int
    mock_api: str | None
    venv_python: Path
    retry_stable_seconds: int = 60
    retry_max_attempts: int = 5
    stall_seconds: int = 20

    @property
    def jobs_dir(self) -> Path:
        return self.state_root / "jobs"

    @property
    def locks_dir(self) -> Path:
        return self.state_root / "locks"

    @property
    def logs_dir(self) -> Path:
        return self.state_root / "logs"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def get_settings() -> Settings:
    project_root = Path(__file__).resolve().parent.parent
    home = Path.home()
    state_root = Path(os.environ.get("TTLIVE_STATE", str(project_root / "var"))).expanduser()
    output_root = Path(os.environ.get("TTLIVE_OUTPUT_ROOT", str(home / "Movies" / "TikTok-LIVE"))).expanduser()
    segment_seconds = max(0, _env_int("TTLIVE_SEGMENT_SECONDS", 0))
    if segment_seconds:
        segment_seconds = max(2, segment_seconds)
    min_free = max(0.5, _env_float("TTLIVE_MIN_FREE_GIB", 6.0))
    stop_free = max(0.2, _env_float("TTLIVE_STOP_FREE_GIB", 2.0))
    if stop_free >= min_free and os.environ.get("TTLIVE_TEST_MODE") != "1":
        stop_free = max(0.2, min_free / 3)
    return Settings(
        project_root=project_root,
        state_root=state_root,
        output_root=output_root,
        segment_seconds=segment_seconds,
        min_free_gib=min_free,
        stop_free_gib=stop_free,
        retry_window_seconds=max(20, _env_int("TTLIVE_RETRY_WINDOW", 120)),
        probe_seconds=max(2, _env_int("TTLIVE_PROBE_SECONDS", 4)),
        max_probe_candidates=max(2, _env_int("TTLIVE_MAX_PROBES", 10)),
        upgrade_delay_seconds=max(0, _env_int("TTLIVE_UPGRADE_DELAY", 45)),
        mock_api=os.environ.get("TTLIVE_MOCK_API") or None,
        venv_python=project_root / ".venv" / "bin" / "python",
        retry_stable_seconds=max(10, _env_int("TTLIVE_RETRY_STABLE_SECONDS", 60)),
        retry_max_attempts=max(1, min(24, _env_int("TTLIVE_RETRY_MAX_ATTEMPTS", 5))),
        stall_seconds=max(10, _env_int("TTLIVE_STALL_SECONDS", 20)),
    )


def free_gib(path: Path) -> float:
    try:
        import shutil

        return shutil.disk_usage(path).free / GiB
    except OSError:
        return 0.0
