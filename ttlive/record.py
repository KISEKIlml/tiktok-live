from __future__ import annotations

import json
import logging
import math
import os
import queue
import re
import selectors
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .state import JobPaths
from .util import (
    file_birth_time,
    file_mtime,
    file_signature,
    human_duration,
    now_iso,
    parse_fraction,
    redact_url,
    sanitize_text,
    sha256_file,
    tail_text,
    wait_pid_gone,
)

log = logging.getLogger(__name__)


@dataclass
class SegmentRow:
    attempt: str
    filename: str
    path: Path
    start: float
    end: float
    birth: float | None = None
    mtime: float | None = None

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class RemuxResult:
    segment: str
    source: str
    output: str
    ok: bool
    video_codec: str = ""
    audio_codec: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    duration: float = 0.0
    size_bytes: int = 0
    sha256: str = ""
    decode_ok: bool = False
    error: str = ""
    possibly_truncated: bool = False
    timeline_failed: bool = False
    source_signature: dict[str, int] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "segment": self.segment,
            "source": self.source,
            "output": self.output,
            "ok": self.ok,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "width": self.width,
            "height": self.height,
            "fps": round(self.fps, 2),
            "duration": round(self.duration, 3),
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "decode_ok": self.decode_ok,
            "error": sanitize_text(self.error),
            "possibly_truncated": self.possibly_truncated,
            "timeline_failed": self.timeline_failed,
            "source_signature": self.source_signature,
        }


def _ffmpeg_headers(headers: dict[str, str]) -> str:
    safe = {}
    # Cookie 必须转发：部分 CDN 会校验登录态，缺了会 403。
    for key in ("User-Agent", "Referer", "Origin", "Cookie"):
        if headers.get(key):
            safe[key] = headers[key]
    return "".join(f"{k}: {v}\r\n" for k, v in safe.items())


class Recorder:
    """One FFmpeg connection; zero segment_seconds writes one continuous TS."""

    def __init__(
        self,
        paths: JobPaths,
        attempt_no: int,
        input_url: str,
        headers: dict[str, str],
        segment_seconds: int,
    ) -> None:
        self.paths = paths
        self.attempt_no = attempt_no
        self.tag = f"a{attempt_no:02d}"
        self.input_url = input_url
        self.fast_start = False
        self.headers = headers
        self.segment_seconds = segment_seconds
        self.csv_path = paths.segments_dir / f"{self.tag}.csv"
        self.pattern = paths.segments_dir / (f"{self.tag}_%05d.ts" if segment_seconds else f"{self.tag}.ts")
        self.log_path = paths.job_dir / f"ffmpeg_{self.tag}.log"
        self.proc: subprocess.Popen[bytes] | None = None
        self.started_at: float | None = None
        self.exit_code: int | None = None
        self._log_handle = None
        self._reader_thread: threading.Thread | None = None
        self._reader_stop = threading.Event()
        self._progress_lock = threading.Lock()
        self._progress: dict[str, Any] = {}
        self._progress_ended = False

    def command(self) -> list[str]:
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "info",
            "-stats_period",
            "0.5" if self.fast_start else "2",
            "-progress",
            "pipe:1",
            "-nostats",
            "-y",
            "-rw_timeout",
            "20000000",
        ]
        if self.fast_start:
            cmd += ["-analyzeduration", "350000", "-probesize", "524288"]
        header_text = _ffmpeg_headers(self.headers)
        if header_text:
            cmd += ["-headers", header_text]
        cmd += [
            "-i",
            self.input_url,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c",
            "copy",
            "-max_muxing_queue_size",
            "4096",
        ]
        if self.fast_start:
            cmd += ["-flush_packets", "1"]
        if not self.segment_seconds:
            return cmd + ["-f", "mpegts", str(self.pattern)]
        cmd += [
            "-f",
            "segment",
            "-segment_time",
            str(self.segment_seconds),
            "-segment_format",
            "mpegts",
            "-reset_timestamps",
            "1",
            "-segment_list",
            str(self.csv_path),
            "-segment_list_type",
            "csv",
            "-segment_list_flags",
            "+live",
            "-segment_start_number",
            "0",
            str(self.pattern),
        ]
        return cmd

    def start(self) -> None:
        self._log_handle = open(self.log_path, "ab", buffering=0)
        self._log_handle.write(
            f"\n=== attempt {self.tag} at {time.strftime('%Y-%m-%d %H:%M:%S')} input={redact_url(self.input_url)} ===\n".encode()
        )
        try:
            self.proc = subprocess.Popen(
                self.command(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                start_new_session=False,
                close_fds=True,
            )
        except BaseException:
            self._close_log()
            raise
        self._reader_stop.clear()
        self._reader_thread = threading.Thread(
            target=self._read_output, name=f"ttlive-log-{self.tag}", daemon=True,
        )
        self._reader_thread.start()
        self.started_at = time.time()
        try:
            self.paths.ffmpeg_pid.write_text(str(self.proc.pid), encoding="utf-8")
        except OSError:
            pass
        log.info("ffmpeg started attempt=%s pid=%s", self.tag, self.proc.pid)

    def alive(self) -> bool:
        if self.proc is None:
            return False
        code = self.proc.poll()
        if code is not None:
            self.exit_code = code
            self._close_log()
            return False
        return True

    def pid(self) -> int | None:
        return self.proc.pid if self.proc else None

    def stop(self, grace: float = 20.0) -> int | None:
        if self.proc is None:
            return self.exit_code
        if self.proc.poll() is not None:
            self.exit_code = self.proc.returncode
            self._close_log()
            return self.exit_code
        try:
            self.proc.send_signal(signal.SIGINT)
        except OSError:
            pass
        try:
            self.exit_code = self.proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            log.warning("ffmpeg %s did not exit after SIGINT; sending SIGTERM", self.tag)
            try:
                self.proc.terminate()
            except OSError:
                pass
            try:
                self.exit_code = self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                log.warning("ffmpeg %s did not exit after SIGTERM; sending SIGKILL", self.tag)
                try:
                    self.proc.kill()
                except OSError:
                    pass
                try:
                    self.exit_code = self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.exit_code = None
        self._close_log()
        log.info("ffmpeg stopped attempt=%s exit=%s", self.tag, self.exit_code)
        return self.exit_code

    def _close_log(self) -> None:
        reader = self._reader_thread
        if reader is not None and reader is not threading.current_thread():
            # The reader drains concurrently with wait(), so PIPE cannot fill.
            # It also bounds inherited-pipe lifetime after our direct child exits.
            reader.join(timeout=3)
            if reader.is_alive():
                self._reader_stop.set()
                reader.join(timeout=2)
            if reader.is_alive():
                log.error("ffmpeg log reader did not finish attempt=%s", self.tag)
                return  # Never close a descriptor another thread is writing.
        self._finish_log()

    def _finish_log(self) -> None:
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None

    def _write_log_line(self, line: bytes) -> None:
        text = line.decode("utf-8", errors="replace")
        if text.strip() == "progress=end":
            self._progress_ended = True
        match = re.fullmatch(r"out_time_(?:us|ms)=(-?\d{1,18})", text.strip())
        if match:
            # FFmpeg's legacy out_time_ms is ALSO microseconds, not ms.
            seconds = int(match.group(1)) / 1_000_000
            with self._progress_lock:
                if seconds > self._progress.get("media_seconds", 0.0):
                    self._progress = {
                        "media_seconds": seconds,
                        "updated_monotonic": time.monotonic(),
                        "updated_at": now_iso(),
                    }
        if self._log_handle is not None:
            try:
                self._log_handle.write((sanitize_text(text) + "\n").encode("utf-8"))
            except OSError:
                # Disk/log errors must not abandon a PIPE and deadlock FFmpeg.
                self._finish_log()
                log.error("ffmpeg log write failed attempt=%s", self.tag)

    def _read_output(self) -> None:
        """Nonblocking, bounded logical-line consumer for stdout AND stderr.

        Keep independent line state per pipe: merging raw streams lets stdout
        progress insert a newline into a partial stderr Cookie/URL. Never redact
        individual chunks. Drop oversized lines in full, through the delimiter.
        """
        assert self.proc is not None
        assert self.proc.stdout is not None and self.proc.stderr is not None
        proc = self.proc
        pipes = (proc.stdout, proc.stderr)
        pending = {pipe.fileno(): bytearray() for pipe in pipes}
        dropping: set[int] = set()
        line_limit = 16 * 1024
        exited_at: float | None = None
        try:
            with selectors.DefaultSelector() as selector:
                for pipe in pipes:
                    os.set_blocking(pipe.fileno(), False)
                    selector.register(pipe, selectors.EVENT_READ)
                while selector.get_map() and not self._reader_stop.is_set():
                    if proc.poll() is not None:
                        self.exit_code = proc.returncode
                        if exited_at is None:
                            exited_at = time.monotonic()
                        if time.monotonic() - exited_at > 1:
                            break
                    events = selector.select(timeout=0.1)
                    if not events:
                        if exited_at is not None:
                            break
                        continue
                    for key, _ in events:
                        fd = key.fd
                        buffer = pending[fd]
                        try:
                            chunk = os.read(fd, 64 * 1024)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            selector.unregister(key.fileobj)
                            if buffer and fd not in dropping:
                                self._write_log_line(bytes(buffer))
                            buffer.clear()
                            continue
                        # CR progress updates are complete logical records too.
                        parts = re.split(br"[\r\n]", chunk)
                        for index, part in enumerate(parts):
                            if fd not in dropping:
                                if len(buffer) + len(part) > line_limit:
                                    buffer.clear()
                                    dropping.add(fd)
                                    self._write_log_line(b"[overlong ffmpeg log line omitted]")
                                else:
                                    buffer.extend(part)
                            if index < len(parts) - 1:
                                if buffer:
                                    self._write_log_line(bytes(buffer))
                                buffer.clear()
                                dropping.discard(fd)
                for fd, buffer in pending.items():
                    if buffer and fd not in dropping:
                        self._write_log_line(bytes(buffer))
        except (OSError, ValueError):
            log.error("ffmpeg log reader failed attempt=%s", self.tag)
        finally:
            for pipe in pipes:
                pipe.close()
            self._finish_log()

    def progress_snapshot(self) -> dict[str, Any]:
        """Cumulative muxed media time; empty until a positive timestamp arrives."""
        with self._progress_lock:
            return dict(self._progress)

    def latest_segment(self) -> Path | None:
        if not self.segment_seconds:
            return self.pattern if self.pattern.is_file() else None
        files = sorted(self.paths.segments_dir.glob(f"{self.tag}_*.ts"), key=lambda p: p.stat().st_mtime)
        return files[-1] if files else None

    def all_segments(self) -> list[Path]:
        if not self.segment_seconds:
            return [self.pattern] if self.pattern.is_file() else []
        return sorted(self.paths.segments_dir.glob(f"{self.tag}_*.ts"))

    def read_rows(self) -> list[SegmentRow]:
        if not self.segment_seconds:
            if self.proc is None or self.alive() or not self._progress_ended or self.exit_code not in (0, 255):
                return []
            if not self.csv_path.exists() and self.pattern.is_file():
                info = probe_media(self.pattern)
                duration = float((info.get("format") or {}).get("duration") or self.progress_snapshot().get("media_seconds") or 0)
                if not math.isfinite(duration) or duration <= 0:
                    return []
                temporary = self.csv_path.with_suffix('.csv.tmp')
                temporary.write_text(f'{self.pattern.name},0.000000,{duration:.6f}\n', encoding='utf-8')
                os.replace(temporary, self.csv_path)
        return parse_segment_csv(self.csv_path, self.tag, self.paths.segments_dir)

    def log_tail(self, lines: int = 100) -> str:
        return sanitize_text(tail_text(self.log_path, lines))


def parse_segment_csv(csv_path: Path, attempt: str, segments_dir: Path) -> list[SegmentRow]:
    rows: list[SegmentRow] = []
    try:
        raw = csv_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows
    if not raw:
        return rows
    complete = raw.splitlines()
    # A line without a trailing newline may still be being written; however,
    # +live only writes closed segments, so a complete line is safe.
    for line in complete:
        line = line.strip().strip('"')
        if not line or line.startswith("#"):
            continue
        parts = line.split(",")
        if len(parts) < 3:
            continue
        name = parts[0].strip().strip('"')
        try:
            start = float(parts[1])
            end = float(parts[2])
        except ValueError:
            continue
        path = Path(name)
        if not path.is_absolute():
            path = segments_dir / path.name
        if not path.is_file():
            path = segments_dir / Path(name).name
        if path.is_file():
            rows.append(
                SegmentRow(
                    attempt=attempt,
                    filename=path.name,
                    path=path,
                    start=start,
                    end=end,
                    birth=file_birth_time(path),
                    mtime=file_mtime(path),
                )
            )
    return rows


def probe_media(path: Path, timeout: float = 40) -> dict[str, Any]:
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
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {}
    if proc.returncode != 0:
        return {}
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return {}


def decode_check(
    path: Path, seconds: float = 3, timeout: float = 30, *, seek_seconds: float = 0,
) -> tuple[bool, str]:
    seek = ["-ss", str(float(seek_seconds))] if seek_seconds > 0 else []
    # MPEG-TS input seeking can land on a P/B picture without its references.
    # Decode up to the recent window instead. Indexed MP4 tail checks retain
    # their fast input seek and all callers retain their existing time budgets.
    output_seek = Path(path).suffix.lower() in (".ts", ".m2ts", ".mts")
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-xerror",
        "-err_detect",
        "explode",
        # Input seeking to exactly zero breaks reference acquisition for some
        # otherwise valid legacy HEVC FLV files in FFmpeg. Do not seek at zero.
        *(seek if not output_seek else []),
        "-i",
        str(path),
        *(seek if output_seek else []),
        "-progress",
        "pipe:1",
        "-nostats",
        "-map",
        "0:v",
        "-map",
        "0:a",
        "-t",
        str(seconds),
        # A throwaway null output must not quantize millisecond input PTS to
        # 1/fps and invent duplicate DTS. Keep strict decoding/error checks.
        "-fps_mode:v",
        "passthrough",
        "-enc_time_base:v",
        "demux",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "decode timeout"
    if proc.returncode != 0 or (proc.stderr or "").strip():
        return False, sanitize_text(proc.stderr or "").strip()[-1000:] or f"decode exit {proc.returncode}"
    frames = [int(value) for value in re.findall(r"(?m)^frame=(\d+)\s*$", proc.stdout or "")]
    if not frames or max(frames) <= 0:
        return False, "decode produced no video frames"
    return True, ""


class Remuxer:
    """Single background thread that remuxes closed TS segments to MP4."""

    def __init__(
        self,
        paths: JobPaths,
        on_result: Callable[[RemuxResult], None],
        stop_event: threading.Event,
        existing: list[RemuxResult] | None = None,
    ) -> None:
        self.paths = paths
        self.on_result = on_result
        self.stop_event = stop_event
        self.queue: queue.Queue[tuple[SegmentRow, bool] | None] = queue.Queue()
        self.thread = threading.Thread(target=self._run, name="ttlive-remux", daemon=True)
        self.seen: set[str] = set()
        self.results: list[RemuxResult] = list(existing or [])
        self.counter = len(self.results)
        self._lock = threading.Lock()

    def start(self) -> None:
        self.thread.start()

    def enqueue(self, row: SegmentRow, tolerant: bool = False) -> bool:
        key = f"{row.attempt}:{row.filename}"
        with self._lock:
            if key in self.seen:
                return False
            self.seen.add(key)
        self.queue.put((row, tolerant))
        return True

    def stop(self) -> None:
        self.queue.put(None)
        self.thread.join(timeout=10)

    def drain(self, timeout: float = 180) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.queue.unfinished_tasks == 0:
                return
            time.sleep(0.2)
        log.warning("remux queue did not drain within %.0fs", timeout)

    def _run(self) -> None:
        while True:
            item = self.queue.get()
            try:
                if item is None:
                    return
                row, tolerant = item
                result = self._remux(row, tolerant)
                with self._lock:
                    self.results.append(result)
                try:
                    self.on_result(result)
                except Exception:
                    log.exception("remux callback failed")
            finally:
                self.queue.task_done()

    def _remux(self, row: SegmentRow, tolerant: bool) -> RemuxResult:
        with self._lock:
            self.counter += 1
            index = self.counter
            output = self.paths.mp4_dir / f"part_{index:05d}.mp4"
            while output.exists():
                self.counter += 1
                index = self.counter
                output = self.paths.mp4_dir / f"part_{index:05d}.mp4"
        result = RemuxResult(
            segment=row.filename,
            source=str(row.path),
            output=str(output),
            ok=False,
            possibly_truncated=tolerant,
            source_signature=file_signature(row.path),
        )
        info = probe_media(row.path)
        streams = info.get("streams") or []
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        if video:
            result.video_codec = str(video.get("codec_name") or "")
            result.width = int(video.get("width") or 0)
            result.height = int(video.get("height") or 0)
            result.fps = parse_fraction(video.get("avg_frame_rate")) or parse_fraction(video.get("r_frame_rate"))
        if audio:
            result.audio_codec = str(audio.get("codec_name") or "")

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
        ]
        if tolerant:
            cmd += ["-fflags", "+genpts", "-err_detect", "ignore_err"]
        cmd += [
            "-i",
            str(row.path),
            "-copyts", "-start_at_zero",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c",
            "copy",
            "-avoid_negative_ts",
            "make_zero",
        ]
        if result.video_codec == "hevc":
            cmd += ["-tag:v", "hvc1"]
        cmd += ["-movflags", "+faststart", str(output)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            result.error = "remux timeout"
            return result
        if proc.returncode != 0:
            result.error = sanitize_text(proc.stderr or "").strip()[-1500:]
            return result
        if not output.is_file() or output.stat().st_size < 1024:
            result.error = "remux produced no usable output"
            return result

        out_info = probe_media(output)
        out_streams = out_info.get("streams") or []
        out_video = next((s for s in out_streams if s.get("codec_type") == "video"), None)
        out_audio = next((s for s in out_streams if s.get("codec_type") == "audio"), None)
        if not out_video:
            result.error = "remuxed MP4 has no video stream"
            return result
        result.duration = float((out_info.get("format") or {}).get("duration") or 0.0)
        result.size_bytes = output.stat().st_size
        result.sha256 = sha256_file(output)
        ok, err = decode_check(output, seconds=3)
        if ok and result.duration > 6:
            ok, err = decode_check(output, seconds=3, seek_seconds=max(0, result.duration - 4))
            if not ok:
                err = f"tail: {err}"
        result.decode_ok = ok
        if not ok:
            result.error = f"decode check failed: {err}"
            return result
        if not out_audio:
            result.error = "no audio stream in remuxed MP4"
            # Keep the MP4, but mark it not fully OK.
            return result
        from .timeline import check_copy, TimelineError
        try:
            check_copy(row.path, output, result.duration)
        except TimelineError as exc:
            result.timeline_failed = True
            result.error = f"时间轴异常，保留 TS：{exc}"
            return result
        result.ok = True
        if file_signature(row.path) != result.source_signature:
            # An unchanged snapshot is mandatory for later destructive cleanup.
            result.source_signature = None
        log.info(
            "remuxed %s -> %s (%s, %.1fs, %s)",
            row.filename,
            output.name,
            f"{result.width}x{result.height}",
            result.duration,
            result.video_codec,
        )
        return result


_HTTP_STATUS = r"(?:http(?:/\d(?:\.\d)?)?(?:\s+error)?|server returned|status(?:\s+code)?)\s*[:=]?\s*"
_ERROR_PATTERNS = {
    # Insertion order is the primary-cause precedence, NOT an early-return scan.
    "rate_limited": re.compile(_HTTP_STATUS + r"429\b|\btoo many requests\b", re.I),
    "access_denied": re.compile(_HTTP_STATUS + r"(?:401|403)\b|\b(?:forbidden|unauthorized)\b", re.I),
    "not_found": re.compile(_HTTP_STATUS + r"404\b|\b404\s+not found\b|\bno such file or directory\b", re.I),
    "truncated": re.compile(
        r"invalid (?:data found|nal unit|nalu)|\btruncat(?:ed|ion)\b|packet corrupt|corrupt(?:ed)? (?:input|packet)|"
        r"error splitting.*nal|failed to parse header.*nalu|error (?:while )?decoding|no start code is found", re.I,
    ),
    "mux_error": re.compile(
        r"error muxing|av_interleaved_write_frame|error (?:submitting.*muxer|applying bitstream filters)|"
        r"error writing (?:trailer|header)|could not write header|failed to (?:write|mux)", re.I,
    ),
    "network": re.compile(
        r"connection (?:reset|refused|timed out|closed)|(?:input/output|i/o|io) error|"
        r"timed out|network is unreachable|broken pipe|failed to resolve|"
        r"\b(?:tls|ssl)\b.*(?:error|eof|end of file|failed)", re.I,
    ),
    "demux_error": re.compile(r"error (?:during )?demuxing|demux(?:er)?[^\r\n]*failed", re.I),
    "ffmpeg_error": re.compile(
        r"conversion failed|task finished with error code:\s*-?[1-9]\d*|matches no streams|"
        r"does not contain any stream|error opening (?:input|output)", re.I,
    ),
    "eof": re.compile(r"\beof\b|\bend of file\b", re.I),
}


def ffmpeg_error_details(log_path: Path, exit_code: int | None) -> dict[str, Any]:
    """Classify diagnostics while preserving independent, log-safe evidence.

    Scan all records, not merely a tail which can hide an early HTTP failure.
    Evidence is bounded (four examples/category, 600 chars/example). Exit 183
    alone has no diagnostic meaning; exit 0 is clean EOF only without errors.
    """
    found: dict[str, list[str]] = {}
    try:
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            while True:
                line = fh.readline(64 * 1024 + 1)
                if not line:
                    break
                if len(line) > 64 * 1024 and not line.endswith("\n"):
                    # Do not classify/copy arbitrary suffixes of an oversized URL.
                    while line and not line.endswith("\n"):
                        line = fh.readline(64 * 1024 + 1)
                    continue
                safe = sanitize_text(line).strip()
                for category, pattern in _ERROR_PATTERNS.items():
                    if pattern.search(safe):
                        examples = found.setdefault(category, [])
                        example = safe[:600]
                        if len(examples) < 4 and example not in examples:
                            examples.append(example)
    except OSError:
        pass
    categories = [category for category in _ERROR_PATTERNS if category in found]
    code = categories[0] if categories else ("eof" if exit_code == 0 else "unknown")
    evidence = [f"[{category}] {example}" for category in categories for example in found[category]]
    summary = f"{code} (exit={exit_code}); evidence: {', '.join(categories) or 'none'}"
    return {"code": code, "exit_code": exit_code, "evidence": evidence, "summary": summary}


def classify_ffmpeg_error(log_path: Path, exit_code: int | None) -> str:
    """Backward-compatible primary classification; details retain all evidence."""
    return str(ffmpeg_error_details(log_path, exit_code)["code"])


def summarize_rows(rows: list[SegmentRow]) -> dict[str, Any]:
    total = sum(r.duration for r in rows)
    return {
        "count": len(rows),
        "duration": round(total, 3),
        "duration_human": human_duration(total),
    }


def remux_result_from_dict(data: dict[str, Any]) -> RemuxResult:
    return RemuxResult(
        segment=str(data.get("segment") or ""),
        source=str(data.get("source") or ""),
        output=str(data.get("output") or ""),
        ok=bool(data.get("ok")),
        video_codec=str(data.get("video_codec") or ""),
        audio_codec=str(data.get("audio_codec") or ""),
        width=int(data.get("width") or 0),
        height=int(data.get("height") or 0),
        fps=float(data.get("fps") or 0),
        duration=float(data.get("duration") or 0),
        size_bytes=int(data.get("size_bytes") or 0),
        sha256=str(data.get("sha256") or ""),
        decode_ok=bool(data.get("decode_ok")),
        error=str(data.get("error") or ""),
        possibly_truncated=bool(data.get("possibly_truncated")),
        timeline_failed=bool(data.get("timeline_failed")),
        source_signature=data.get("source_signature"),
    )
