from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed, CancelledError
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Settings
from .flvfix import AdapterServer, sniff_flv_video_codec
from .util import parse_fraction, sanitize_text
from .resolve import _retry_after_from_headers

log = logging.getLogger(__name__)


@dataclass
class Candidate:
    name: str
    url: str
    ok: bool = False
    codec: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    bitrate_kbps: float = 0.0
    audio_codec: str = ""
    duration: float = 0.0
    size_bytes: int = 0
    adapter: str = ""
    error: str = ""
    probe_path: str = ""
    decode_ok: bool = False
    http_status: int | None = None
    retry_after: int | None = None

    @property
    def has_audio(self) -> bool:
        return bool(self.audio_codec)

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}" if self.width and self.height else "?"

    @property
    def score(self) -> tuple:
        # Audio first: a complete recording with sound beats a silent higher tier.
        # H.264 优先于同分辨率的 HEVC：实测 HEVC 1080p（7.9Mbps）反复在 remux 阶段
        # 报 non monotonically increasing dts，而 H.264 1080p（9.2Mbps）连续 60 秒零错误。
        # 要的是「真的录到 1080p」，不是「选了 1080p 但录不成」。
        return (
            1 if self.has_audio else 0,
            self.height,
            self.width,
            round(self.fps),
            1 if self.codec == "h264" else 0,
            self.bitrate_kbps,
        )

    @property
    def potential_score(self) -> int:
        """Label-based hint, used only to explain a failed higher tier."""
        name = self.name.lower()
        score = 0
        for key, value in (
            ("origin", 100),
            ("uhd_60", 95),
            ("uhd", 90),
            ("hd_60", 80),
            ("hd", 70),
            ("sd", 50),
            ("ld", 30),
            ("auto", 10),
        ):
            if key in name:
                score = max(score, value)
        if "h265" in name or "hevc" in name:
            score += 5
        if "60" in name:
            score += 1
        return score

    def quality_dict(self) -> dict[str, Any]:
        return {
            "label": self.name,
            "codec": self.codec,
            "width": self.width,
            "height": self.height,
            "fps": round(self.fps, 2),
            "bitrate_kbps": round(self.bitrate_kbps, 1),
            "audio_codec": self.audio_codec,
            "adapter": self.adapter or None,
            "resolution": self.resolution,
        }

    def describe(self) -> str:
        bits = [self.name, self.resolution, f"{self.fps:.0f}fps"]
        if self.codec:
            bits.append(self.codec)
        if self.bitrate_kbps:
            bits.append(f"~{self.bitrate_kbps:.0f}kbps")
        if self.audio_codec:
            bits.append(f"audio={self.audio_codec}")
        else:
            bits.append("NO-AUDIO")
        if self.adapter:
            bits.append(f"adapter={self.adapter}")
        return " ".join(bits)


@dataclass
class ProbeReport:
    candidates: list[Candidate] = field(default_factory=list)
    best: Candidate | None = None
    error: str = ""
    rate_limited: bool = False

    @property
    def ok(self) -> bool:
        return self.best is not None

    def sorted(self) -> list[Candidate]:
        return sorted(self.candidates, key=lambda c: c.score, reverse=True)


def _ffmpeg_headers(headers: dict[str, str]) -> str:
    safe = {}
    # Cookie 必须转发：部分 CDN 会校验登录态，缺了会 403。
    for key in ("User-Agent", "Referer", "Origin", "Cookie"):
        if headers.get(key):
            safe[key] = headers[key]
    return "".join(f"{k}: {v}\r\n" for k, v in safe.items())


def _run_probe_ffmpeg(
    input_url: str,
    out_path: Path,
    headers: dict[str, str],
    duration: int,
    timeout: float,
    cancel_event: threading.Event | None = None,
) -> tuple[bool, str]:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "warning",
        "-y",
        "-rw_timeout",
        "15000000",
    ]
    header_text = _ffmpeg_headers(headers)
    if header_text:
        cmd += ["-headers", header_text]
    cmd += [
        "-t",
        str(duration),
        "-i",
        input_url,
        "-t",
        str(duration),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-c",
        "copy",
        "-f",
        "mpegts",
        str(out_path),
    ]
    import time
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + timeout
    cancelled = False
    try:
        while True:
            if (cancel_event is not None and cancel_event.is_set()) or time.monotonic() >= deadline:
                cancelled = cancel_event is not None and cancel_event.is_set()
                proc.terminate()
                try:
                    _out, error = proc.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    _out, error = proc.communicate()
                return False, "probe cancelled" if cancelled else f"probe timeout after {timeout:.0f}s"
            try:
                _out, error = proc.communicate(timeout=min(0.2, max(0.01, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    if proc.returncode != 0:
        return False, sanitize_text((error or "").strip())[-1200:]
    if not out_path.is_file() or out_path.stat().st_size < 4096:
        return False, "probe produced no usable data"
    return True, ""


def _ffprobe(path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        return {}
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return {}


def _decode_check(path: Path, timeout: float = 25) -> tuple[bool, str]:
    from .record import decode_check
    return decode_check(path, seconds=2, timeout=timeout)


def _candidate_from_probe(
    name: str,
    url: str,
    probe_path: Path,
    adapter: str,
) -> Candidate:
    cand = Candidate(name=name, url=url, adapter=adapter, probe_path=str(probe_path))
    data = _ffprobe(probe_path)
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video:
        cand.error = "no video stream in probe"
        return cand
    cand.codec = str(video.get("codec_name") or "")
    cand.width = int(video.get("width") or 0)
    cand.height = int(video.get("height") or 0)
    cand.fps = parse_fraction(video.get("avg_frame_rate")) or parse_fraction(video.get("r_frame_rate"))
    if not cand.width or not cand.height:
        cand.error = "video dimensions unavailable"
        return cand
    if audio:
        cand.audio_codec = str(audio.get("codec_name") or "")
    fmt = data.get("format") or {}
    cand.duration = float(fmt.get("duration") or 0.0)
    if cand.duration <= 0:
        # Some live TS probes have no format duration; use packet duration if any.
        for stream in streams:
            if stream.get("duration"):
                try:
                    cand.duration = max(cand.duration, float(stream["duration"]))
                except (TypeError, ValueError):
                    pass
    cand.size_bytes = probe_path.stat().st_size
    try:
        bit_rate = float(fmt.get("bit_rate") or 0)
    except (TypeError, ValueError):
        bit_rate = 0
    if bit_rate <= 0 and cand.duration > 0:
        bit_rate = cand.size_bytes * 8 / cand.duration
    cand.bitrate_kbps = bit_rate / 1000.0
    ok, err = _decode_check(probe_path)
    cand.decode_ok = ok
    if not ok:
        cand.error = f"decode check failed: {err}"
        return cand
    cand.ok = True
    return cand


def _limited_or_denied(error: str) -> bool:
    import re
    return bool(re.search(r"http(?:\s+error)?\s*(?:401|403|429)|server returned (?:401|403|429)|too many requests|forbidden", error, re.I))


def _probe_one(
    name: str,
    url: str,
    headers: dict[str, str],
    work_dir: Path,
    settings: Settings,
    cancel_event: threading.Event | None = None,
) -> Candidate:
    cancel = cancel_event or threading.Event()
    if cancel.is_set():
        return Candidate(name=name, url=url, error="cancelled after access restriction")
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in name)
    directory = work_dir / safe
    directory.mkdir(parents=True, exist_ok=True)
    probe_path = directory / "probe.ts"

    kind, sniff_error = sniff_flv_video_codec(url, headers)
    is_hevc_name = "h265" in name.lower() or "hevc" in name.lower()
    if kind.startswith("http_"):
        status = int(kind.split("_", 1)[1])
        if status in (401, 403, 429):
            cancel.set()
        return Candidate(name=name, url=url, error=f"HTTP {status} retry_after={sniff_error or '-'}", probe_path=str(probe_path),
                         http_status=status, retry_after=_retry_after_from_headers({"Retry-After": sniff_error}))
    if cancel.is_set():
        return Candidate(name=name, url=url, error="cancelled after access restriction")
    if kind == "network":
        return Candidate(name=name, url=url, error=f"network: {sniff_error}", probe_path=str(probe_path))
    if kind == "legacy_hevc":
        # Some legacy streams (notably TikTok's real HEVC pull) are readable
        # by FFmpeg directly even though they use codec ID 0x0C. Direct is
        # preferable because it avoids an extra HTTP hop; only fall back to
        # the tag rewriter if the direct probe cannot establish dimensions.
        ok, direct_error = _run_probe_ffmpeg(
            url,
            probe_path,
            headers,
            settings.probe_seconds,
            timeout=max(8, settings.probe_seconds + 4),
            cancel_event=cancel,
        )
        if ok:
            cand = _candidate_from_probe(name, url, probe_path, adapter="")
            if cand.ok:
                log.info("probe %s: %s (direct legacy)", name, cand.describe())
                return cand
            direct_error = cand.error or direct_error
        if cancel.is_set():
            return Candidate(name=name, url=url, error="cancelled after access restriction")
        if _limited_or_denied(direct_error):
            cancel.set()
            return Candidate(name=name, url=url, error=direct_error, probe_path=str(probe_path))
        return _probe_with_adapter(
            name,
            url,
            headers,
            directory,
            probe_path,
            settings,
            f"direct failed: {direct_error[:200]}",
            cancel_event=cancel,
        )
    ok, error = _run_probe_ffmpeg(
        url,
        probe_path,
        headers,
        settings.probe_seconds,
        timeout=settings.probe_seconds + (8 if is_hevc_name else 12),
        cancel_event=cancel,
    )
    if ok:
        cand = _candidate_from_probe(name, url, probe_path, adapter="")
        if cand.ok:
            log.info("probe %s: %s", name, cand.describe())
            return cand
        error = cand.error or error

    if cancel.is_set():
        return Candidate(name=name, url=url, error="cancelled after access restriction")
    if _limited_or_denied(error):
        cancel.set()
        return Candidate(name=name, url=url, error=error, probe_path=str(probe_path))
    # Direct FFmpeg may reject TikTok's legacy HEVC-in-FLV. Try the lossless
    # tag rewriter, but only for HEVC-looking candidates or HEVC errors.
    lowered = f"{name} {error}".lower()
    if "h265" not in lowered and "hevc" not in lowered:
        cand = Candidate(name=name, url=url, error=error, probe_path=str(probe_path))
        log.warning("probe %s failed: %s", name, error[:300])
        return cand
    return _probe_with_adapter(name, url, headers, directory, probe_path, settings, "hevc", cancel_event=cancel)


def _probe_with_adapter(
    name: str,
    url: str,
    headers: dict[str, str],
    directory: Path,
    probe_path: Path,
    settings: Settings,
    reason: str,
    cancel_event: threading.Event | None = None,
) -> Candidate:
    server = AdapterServer(url, headers=headers, log_path=directory / "adapter.log")
    try:
        adapter_url = server.start()
        ok2, error2 = _run_probe_ffmpeg(
            adapter_url,
            probe_path,
            {},
            settings.probe_seconds,
            timeout=settings.probe_seconds + 12,
            cancel_event=cancel_event,
        )
        if ok2:
            cand = _candidate_from_probe(name, url, probe_path, adapter="legacy_hevc")
            if cand.ok:
                log.info("probe %s via legacy-HEVC adapter: %s", name, cand.describe())
                return cand
            error2 = cand.error or error2
        cand = Candidate(
            name=name,
            url=url,
            adapter="legacy_hevc",
            error=f"{reason}: adapter failed: {error2[:800]}",
            probe_path=str(probe_path),
        )
        log.warning("probe %s failed (adapter): %s", name, cand.error[:400])
        return cand
    finally:
        server.stop()


def direct_candidates(streams: dict[str, str]) -> list[Candidate]:
    """Hints only. Only a verified writer can promote one to ok."""
    weights = {"hls_high": 100, "hls_medium": 60, "hls_low": 30}
    def rank(name: str) -> tuple[int, bool]:
        lower = name.lower()
        tier = lower.removeprefix("h264_").removeprefix("h265_")
        quality = weights.get(lower, {"origin": 100, "uhd_60": 95, "uhd": 90,
                                     "hd_60": 80, "hd": 70, "sd": 50, "ld": 30, "auto": 10}.get(tier, 0))
        return quality, lower.startswith("h264")
    result = []
    seen = set()
    for name in sorted(streams, key=rank, reverse=True):
        if name in ("best", "worst") or name.endswith("_ao") or "audio" in name.lower():
            continue
        url = streams[name]
        if url and url not in seen:
            # Accept both legacy HEVC sequence-header layouts on the first
            # connection. The adapter passes enhanced FLV tags through.
            adapter = "legacy_hevc" if name.lower().startswith(("h265_", "hevc_")) else ""
            result.append(Candidate(name, url, adapter=adapter))
            seen.add(url)
    return result


def probe_streams(
    streams: dict[str, str],
    headers: dict[str, str],
    work_dir: Path,
    settings: Settings,
    *, stop_event: threading.Event | None = None,
) -> ProbeReport:
    work_dir.mkdir(parents=True, exist_ok=True)
    names = [
        name
        for name in streams.keys()
        if name not in ("best", "worst")
        and not name.endswith("_ao")
        and "audio" not in name.lower()
    ]
    if not names:
        names = list(streams.keys())

    def hint(n: str) -> int:
        low = n.lower()
        score = 0
        if "origin" in low:
            score += 100
        if "uhd" in low:
            score += 80
        if "hd" in low:
            score += 40
        if n.startswith("h265"):
            score += 5
        return score

    names.sort(key=hint, reverse=True)
    names = names[: settings.max_probe_candidates]
    log.info("probing %s candidate(s): %s", len(names), ", ".join(names))

    candidates: list[Candidate] = []
    # 并发探测会同时拉多个高档位流（实测 1080p×2 就要 ~19Mbps），
    # 带宽打满丢包会让 HEVC 解码失败、把最高画质误判为不可用。
    # 默认串行；网络充裕时可用 TTLIVE_PROBE_WORKERS 调大。
    try:
        want_workers = int(os.environ.get("TTLIVE_PROBE_WORKERS", "1"))
    except ValueError:
        want_workers = 1
    workers = max(1, min(want_workers, len(names)))
    cancel = stop_event or threading.Event()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="probe") as pool:
        futures = {
            pool.submit(_probe_one, name, streams[name], headers, work_dir, settings, cancel): name for name in names
        }
        for future in as_completed(futures):
            name = futures[future]
            try:
                candidate = future.result()
                candidates.append(candidate)
                if _limited_or_denied(candidate.error):
                    cancel.set()
                    for pending in futures:
                        if not pending.running():
                            pending.cancel()
            except CancelledError:
                continue
            except Exception as exc:  # pragma: no cover - defensive
                candidates.append(Candidate(name=name, url=streams[name], error=f"{exc.__class__.__name__}: {exc}"))
                log.exception("probe crashed for %s", name)

    report = ProbeReport(candidates=candidates)
    report.rate_limited = any_rate_limited(candidates)
    if any(_limited_or_denied(c.error) for c in candidates):
        report.error = "media access restricted; all queued requests cancelled"
        return report
    usable = [c for c in candidates if c.ok]
    if not usable:
        errors = "; ".join(f"{c.name}: {c.error[:160]}" for c in candidates if c.error)
        report.error = errors or "no usable stream candidate"
        return report
    usable.sort(key=lambda c: c.score, reverse=True)
    report.best = usable[0]
    return report


def any_rate_limited(candidates: list[Candidate]) -> bool:
    import re
    return any(c.http_status == 429 or re.search(r"http(?:\s+error)?\s*429|server returned 429|too many requests", c.error, re.I) for c in candidates)
