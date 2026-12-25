from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

GiB = 1024 ** 3


def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def file_signature(path: Path) -> dict[str, int]:
    stat = path.stat()
    return {"size_bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "device": stat.st_dev, "inode": stat.st_ino}


def parse_iso(value: str | None) -> _dt.datetime | None:
    if not value:
        return None
    try:
        return _dt.datetime.fromisoformat(value)
    except ValueError:
        return None


def human_duration(seconds: float | int | None) -> str:
    if seconds is None:
        return "-"
    seconds = max(0, int(round(float(seconds))))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def human_bytes(value: float | int | None) -> str:
    if value is None:
        return "-"
    value = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024.0 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} TiB"


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()


def sanitize_url(url: str) -> str:
    """Keep scheme/host/path, redact query and fragment."""
    try:
        parts = urlsplit(url)
        query = "<redacted>" if parts.query else ""
        return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
    except Exception:
        return "<invalid-url>"


def redact_url(url: str) -> str:
    """Log-safe URL: scheme://host/<redacted>."""
    try:
        parts = urlsplit(url)
        # netloc includes user:password; never preserve URL credentials.
        host = parts.netloc.rsplit("@", 1)[-1] or "<unknown>"
        return f"{parts.scheme or 'https'}://{host}/<redacted>"
    except Exception:
        return "<invalid-url>"


_URL_RE = re.compile(r"(?:https?|rtmps?|rtsp)://[^\s'\"<>]+(?:<redacted>)?", re.IGNORECASE)
# Cookie values contain arbitrary semicolon-separated names, and authorization
# values commonly contain spaces. Redact the WHOLE header, not its first token.
_SECRET_HEADER_RE = re.compile(
    r"(?im)(?<![\w-])((?:set-)?cookie|(?:proxy-)?authorization|x-tt-token)\b"
    r"[\"']?[ \t]*[:=][ \t]*[^\r\n]*"
)
_SECRET_RE = re.compile(
    r"(?i)\b(sessionid(?:_ss)?|sid_tt|sid_guard|[a-z0-9_-]*token|signature|sig|sign|expires?)\b"
    r"[\"']?[ \t]*[:=][ \t]*(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;]+)"
)


def sanitize_text(text: str) -> str:
    """Redact complete URLs/credential headers, retaining other diagnostics.

    Call with complete logical lines (or whole text), never arbitrary chunks:
    a credential split between chunks cannot be recognized independently.
    """
    if not text:
        return text
    text = _SECRET_HEADER_RE.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    text = _URL_RE.sub(lambda m: redact_url(m.group(0)), text)
    return _SECRET_RE.sub(lambda m: f"{m.group(1)}=<redacted>", text)


def tail_text(path: Path, max_lines: int = 40) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 64 * 1024))
            data = fh.read().decode("utf-8", errors="replace")
        lines = data.splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""


def disk_free_gib(path: Path) -> float:
    try:
        return shutil.disk_usage(path).free / GiB
    except OSError:
        return 0.0


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def pid_cmdline(pid: int | None) -> str:
    if not pid or pid <= 0:
        return ""
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def signal_pid(pid: int | None, sig: int, marker: str = "") -> bool:
    """Signal a PID only after verifying its command line contains marker."""
    if not pid_alive(pid):
        return False
    if marker and marker not in pid_cmdline(pid):
        return False
    try:
        os.kill(int(pid), sig)
        return True
    except OSError:
        return False


def wait_pid_gone(pid: int | None, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.2)
    return not pid_alive(pid)


def safe_name(value: str, fallback: str = "unknown") -> str:
    value = (value or "").strip()
    value = value.replace("/", "_").replace("\\", "_").replace(":", "_")
    value = re.sub(r"[^A-Za-z0-9@._-]+", "_", value)
    value = value.strip("._-")
    return value or fallback


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def find_executable(name: str, extra_dirs: list[Path] | None = None) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for directory in extra_dirs or []:
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def run_capture(cmd: list[str], timeout: float = 30, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(cwd) if cwd else None,
    )


def find_processes(name: str, marker: str) -> list[int]:
    """Find PIDs by executable name and a unique command-line marker."""
    try:
        out = run_capture(["ps", "-axo", "pid=,command="], timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    matches: list[int] = []
    for line in out.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        pid_text, command = parts
        if name in command and marker in command:
            try:
                matches.append(int(pid_text))
            except ValueError:
                pass
    return matches


def sha256_file(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_fraction(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        return float(value)
    except (ValueError, ZeroDivisionError):
        return 0.0


def file_birth_time(path: Path) -> float | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return getattr(st, "st_birthtime", None) or st.st_ctime


def file_mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def kill_process_group(pid: int, marker: str = "") -> None:
    """Best-effort process-group signal for a worker we started.

    Only used for the worker itself (not a broad pkill). The marker check keeps
    us from touching a recycled PID.
    """
    if not pid_alive(pid):
        return
    if marker and marker not in pid_cmdline(pid):
        return
    try:
        os.killpg(os.getpgid(int(pid)), signal.SIGTERM)
    except OSError:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass
