from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .util import find_executable, run_capture


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""


@dataclass
class EnvironmentReport:
    checks: list[Check] = field(default_factory=list)
    python_version: str = ""
    streamlink_version: str = ""
    ffmpeg_path: str = ""
    ffmpeg_version: str = ""
    ffprobe_path: str = ""
    ffprobe_version: str = ""

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    def add(self, name: str, ok: bool, detail: str, fix: str = "") -> None:
        self.checks.append(Check(name, ok, detail, fix))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "python_version": self.python_version,
            "streamlink_version": self.streamlink_version,
            "ffmpeg_path": self.ffmpeg_path,
            "ffmpeg_version": self.ffmpeg_version,
            "ffprobe_path": self.ffprobe_path,
            "ffprobe_version": self.ffprobe_version,
            "checks": [c.__dict__ for c in self.checks],
        }


def _first_line(text: str) -> str:
    return (text or "").splitlines()[0] if text else ""


def check_start(output_root: Path, *, tiktok: bool) -> EnvironmentReport:
    """Fast preflight. Full codec/format checks remain available in setup."""
    from importlib.util import find_spec
    from tempfile import TemporaryFile
    report = EnvironmentReport()
    for tool in ("ffmpeg", "ffprobe"):
        path = find_executable(tool)
        report.add(tool, bool(path), path or "not found")
    if tiktok:
        report.add("Streamlink", find_spec("streamlink") is not None, "module lookup")
    try:
        output_root.mkdir(parents=True, exist_ok=True)
        with TemporaryFile(dir=output_root) as test:
            test.write(b"ok")
    except OSError as exc:
        report.add("output directory writable", False, str(exc))
    return report


def check_environment(project_root: Path, output_root: Path | None = None, require_streamlink: bool = True) -> EnvironmentReport:
    report = EnvironmentReport()

    py = sys.version_info
    report.python_version = f"{py.major}.{py.minor}.{py.micro}"
    report.add(
        "Python >= 3.11",
        (py.major, py.minor) >= (3, 11),
        report.python_version,
        "Use the project venv (created by ./ttlive setup) or install Python 3.11+ from python.org.",
    )

    try:
        import streamlink

        report.streamlink_version = streamlink.__version__
        report.add("Streamlink", True, streamlink.__version__)
    except Exception as exc:  # pragma: no cover - depends on environment
        report.add(
            "Streamlink",
            not require_streamlink,
            f"not importable ({exc.__class__.__name__})",
            "./ttlive setup  # installs streamlink in .venv from PyPI",
        )

    ffmpeg = find_executable("ffmpeg", [Path("/opt/homebrew/bin"), Path("/usr/local/bin")])
    ffprobe = find_executable("ffprobe", [Path("/opt/homebrew/bin"), Path("/usr/local/bin")])
    report.ffmpeg_path = ffmpeg or ""
    report.ffprobe_path = ffprobe or ""

    if ffmpeg:
        try:
            out = run_capture([ffmpeg, "-version"], timeout=10)
            report.ffmpeg_version = _first_line(out.stdout)
            report.add("ffmpeg", out.returncode == 0, report.ffmpeg_version)
        except Exception as exc:
            report.add("ffmpeg", False, str(exc), "brew install ffmpeg")
    else:
        report.add("ffmpeg", False, "not found", "brew install ffmpeg  (or https://ffmpeg.org/download.html)")

    if ffprobe:
        try:
            out = run_capture([ffprobe, "-version"], timeout=10)
            report.ffprobe_version = _first_line(out.stdout)
            report.add("ffprobe", out.returncode == 0, report.ffprobe_version)
        except Exception as exc:
            report.add("ffprobe", False, str(exc), "brew install ffmpeg")
    else:
        report.add("ffprobe", False, "not found", "brew install ffmpeg")

    if ffmpeg:
        for name, args, needle in [
            ("FLV demuxer", [ffmpeg, "-hide_banner", "-demuxers"], " flv"),
            ("HLS demuxer", [ffmpeg, "-hide_banner", "-demuxers"], " hls"),
            ("MPEG-TS muxer", [ffmpeg, "-hide_banner", "-muxers"], " mpegts"),
            ("MP4 muxer", [ffmpeg, "-hide_banner", "-muxers"], " mp4"),
            ("segment muxer", [ffmpeg, "-hide_banner", "-muxers"], " segment"),
            ("HEVC decoder", [ffmpeg, "-hide_banner", "-decoders"], "hevc"),
            ("H.264 decoder", [ffmpeg, "-hide_banner", "-decoders"], "h264"),
            ("AAC decoder", [ffmpeg, "-hide_banner", "-decoders"], "aac"),
        ]:
            try:
                out = run_capture(args, timeout=10)
                report.add(name, needle in out.stdout, "present" if needle in out.stdout else "missing", "brew reinstall ffmpeg")
            except Exception as exc:
                report.add(name, False, str(exc), "brew reinstall ffmpeg")

    # segment muxer options are the core of the recorder
    if ffmpeg:
        try:
            out = run_capture([ffmpeg, "-hide_banner", "-h", "muxer=segment"], timeout=10)
            text = out.stdout + out.stderr
            ok = "segment_list_flags" in text and "segment_time" in text
            report.add("segment muxer options", ok, "segment_time / segment_list_flags" if ok else "missing options", "brew reinstall ffmpeg")
        except Exception as exc:
            report.add("segment muxer options", False, str(exc), "brew reinstall ffmpeg")

    if output_root:
        try:
            output_root.mkdir(parents=True, exist_ok=True)
            probe = output_root / ".ttlive_write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            report.add("output directory writable", True, str(output_root))
        except OSError as exc:
            report.add("output directory writable", False, str(exc), f"Check permissions: {output_root}")

    return report
