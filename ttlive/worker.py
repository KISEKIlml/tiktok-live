from __future__ import annotations

import datetime as dt
import json
import logging
import os
import platform
import signal
import subprocess
import threading
import time
from collections import Counter, deque
from dataclasses import replace
from pathlib import Path
from typing import Any

from .config import Settings
from .probe import Candidate, ProbeReport, any_rate_limited, direct_candidates, probe_streams
from .record import (
    Recorder,
    RemuxResult,
    SegmentRow,
    decode_check,
    ffmpeg_error_details,
    parse_segment_csv,
    probe_media,
)
from .resolve import ResolveError, ResolvedStream, resolve
from .retry import RetryBudget
from .timeline import LiveClocks
from .accounting import summarize_mp4s
from .state import JobPaths, StatusStore, new_job_id
from .util import (
    disk_free_gib,
    file_birth_time,
    file_mtime,
    now_iso,
    parse_fraction,
    read_json,
    safe_name,
    sanitize_text,
    signal_pid,
    tail_text,
    wait_pid_gone,
)

log = logging.getLogger(__name__)

RECONNECT_ADDRESS_MAX_AGE = 45.0


class Worker:
    def __init__(self, paths: JobPaths, url: str, settings: Settings):
        self.paths = paths
        self.url = url
        self.settings = settings
        self.status = StatusStore(paths)

        self.stop_event = threading.Event()
        self.stop_reason = ""
        self.final_phase: str | None = None
        self.final_error = ""
        self.resolve_after_stop: dict[str, Any] | None = None
        job = read_json(paths.job_json, default={}) or {}
        try:
            self.segment_seconds = int(job.get("segment_seconds", settings.segment_seconds))
        except (TypeError, ValueError):
            self.segment_seconds = settings.segment_seconds

        self.fast_start = bool(job.get("fast_start"))
        self.expected_id = job.get("expected_id")
        self.capture_fd: int | None = None
        self.offline_count = 0
        self.clocks = LiveClocks()
        self.track_ages = {}
        self.track_warning = ""
        self.resolved: ResolvedStream | None = None
        self.probe_report: ProbeReport | None = None
        self.candidate: Candidate | None = None
        self.quality: dict[str, Any] | None = None
        self.quality_warning: str | None = None
        self.upgrade_candidate: Candidate | None = None

        self.output_dir: Path | None = None
        self.recorders: list[Recorder] = []
        self.primary: Recorder | None = None
        self.adapters: dict[str, Any] = {}
        self.remuxer = None
        self.remuxer_started = False
        self.mp4_results: list[RemuxResult] = []
        self.tail_rows: list[SegmentRow] = []

        self.attempt_no = 0
        self.api_requests = 0
        self.ffmpeg_restarts = 0
        self.recording_started_at: str | None = None
        self.recording_ended_at: str | None = None
        self.possibly_truncated_tail = False
        self.retry_state: dict[str, Any] = {}
        self.caffeinate_pid: int | None = None
        self.upgrade_attempted = False
        self.switch_history: list[dict[str, Any]] = []
        self.retry_budget = RetryBudget(settings.retry_window_seconds, settings.retry_stable_seconds, settings.retry_max_attempts)
        self.products_processing = False

    # ---------------------------------------------------------------- lifecycle
    def run(self) -> int:
        self._install_signals()
        self._init_status()
        self._start_caffeinate()
        try:
            self._resolve_and_probe()
            if not self._stop_requested() and not self.final_phase:
                self._record_loop()
        except ResolveError as exc:
            self._handle_resolve_error(exc, initial=True)
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("worker crashed")
            self._set_final("failed", "worker_exception", f"{exc.__class__.__name__}: {exc}")
        finally:
            self._shutdown()
        self._finish_products()
        return 0

    def _finish_products(self) -> None:
        """Post-recording presentation/cleanup; never change media retry logic."""
        if not self.output_dir:
            return
        from .products import postprocess_job
        try:
            if any(rec.alive() for rec in self.recorders) or (
                self.remuxer is not None and self.remuxer.thread.is_alive()
            ):
                raise RuntimeError("录制或封装尚未退出，保留全部源文件。")
            self.products_processing = True
            self.status.update(products_processing={"state": "running", "pid": os.getpid()})
            self.status.data = postprocess_job(self.paths, owner_pid=os.getpid())
        except Exception as exc:
            # Reload because the organizer may already have committed new paths.
            self.status.data = read_json(self.paths.status_json, default={}) or self.status.data
            self.status.update(products_error=sanitize_text(str(exc)), products_processing={"state": "failed"})
            log.exception("product post-processing failed; unverified sources retained")
        finally:
            self.products_processing = False

    def _install_signals(self) -> None:
        def handler(signum: int, _frame: Any) -> None:
            self._request_stop("user" if self.paths.stop_flag.exists() else "worker_signal")
            log.info("received signal %s; stopping", signum)

        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)

    def _init_status(self) -> None:
        job = read_json(self.paths.job_json, default={}) or {}
        self.status.setdefault(
            job_id=self.paths.job_id,
            created_at=job.get("created_at") or now_iso(),
            url=self.url,
            requested_url=job.get("url") or self.url,
            author=job.get("author"),
            phase="starting",
            pid=os.getpid(),
            host=platform.node(),
            segment_seconds=self.segment_seconds,
            recording_mode="single" if self.segment_seconds == 0 else "segmented",
            api_requests=0,
            ffmpeg_restarts=0,
            anomalies=[],
            mp4_files=[],
            quality_candidates=[],
        )
        self.status.update(
            pid=os.getpid(),
            worker_started_at=now_iso(),
            phase="starting",
            disk_free_gib=round(disk_free_gib(self.output_dir or self.settings.output_root), 2),
        )
        self.status.event("worker_start", pid=os.getpid(), job_id=self.paths.job_id)

    def _start_caffeinate(self) -> None:
        try:
            proc = subprocess.Popen(
                ["caffeinate", "-dimsu", "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            self.caffeinate_pid = proc.pid
            self.status.update(caffeinate_pid=proc.pid)
            self.status.event("caffeinate_start", pid=proc.pid)
        except OSError as exc:
            self.status.append_anomaly(f"caffeinate unavailable: {exc.__class__.__name__}")
            log.warning("caffeinate failed: %s", exc)

    # ---------------------------------------------------------------- resolve/probe
    def _resolve_and_probe(self) -> None:
        self.status.update(phase="resolving")
        self.status.event("resolve_start", url=self.url)
        resolved = self._resolve_current()
        if self._stop_requested():
            return
        self.resolved = resolved

        author = resolved.author or self._job_author()
        live_id = resolved.live_id
        if not live_id or live_id in ("0", "None"):
            self._set_final("failed", "live_id_missing", "解析未返回真实直播 ID，拒绝用时间戳冒充并录制。")
            return
        if self.expected_id and live_id != self.expected_id:
            self._set_final("stopped", "live_id_changed", "监控发现的直播已结束，未录制其他场次。")
            return
        self.status.update(
            phase="probing",
            author=author,
            live_id=live_id,
            title=resolved.title,
            api_requests=self.api_requests,
        )
        self.status.event("resolved", author=author, live_id=live_id, streams=len(resolved.streams))
        if self._stop_requested():
            return

        self.output_dir = self._make_output_dir(author, live_id)
        self.status.update(output_dir=str(self.output_dir), output_layout_version=2)

        if self.fast_start:
            options = direct_candidates(resolved.streams)
            if options:
                self.probe_report = ProbeReport(candidates=options)
                self.candidate = options[0]
                return
            self._set_final("failed", "no_compatible_stream", "没有可用的视频档位")
            return

        report = probe_streams(
            resolved.streams,
            resolved.headers,
            self.paths.probes_dir,
            self.settings,
            stop_event=self.stop_event,
        )
        self.probe_report = report
        self.status.update(
            quality_candidates=[self._candidate_status(c) for c in report.sorted()],
            probe_error=report.error or None,
        )
        if self._stop_for_probe_restriction(report):
            return
        if self._stop_requested():
            return
        if not report.best:
            self._set_final("failed", "no_compatible_stream", report.error or "no usable stream")
            return
        if not report.best.has_audio:
            self._set_final("failed", "audio_missing", "所有可用候选都缺少音频，未开始录制。")
            return

        self.candidate = report.best
        best_potential = report.best.potential_score
        failed_higher = [
            c for c in report.candidates if not c.ok and c.potential_score >= best_potential
        ]
        if failed_higher:
            details = "; ".join(f"{c.name}: {(c.error or '')[:180]}" for c in failed_higher[:3])
            self.quality_warning = (
                f"最高候选未能通过探测（{details}）；"
                f"已选择兼容档 {report.best.name}。"
            )
            self.status.append_anomaly(self.quality_warning, kind="quality_fallback")
            # Try once, later, to prove the higher tier with a second live
            # connection. The fallback keeps recording until the new stream has
            # been verified with video, audio and sustained growth.
            self.upgrade_candidate = max(failed_higher, key=lambda c: c.potential_score)
        if not report.best.has_audio:
            extra = "所选档位探测不到音频，录制会缺少声音。"
            self.quality_warning = (self.quality_warning + " " + extra).strip() if self.quality_warning else extra
            self.status.append_anomaly(extra, kind="audio_missing")
        video_candidates = [c for c in report.candidates if c.ok]
        if video_candidates:
            video_best = max(
                video_candidates,
                key=lambda c: (
                    c.height,
                    c.width,
                    round(c.fps),
                    1 if c.codec == "hevc" else 0,
                    c.bitrate_kbps,
                ),
            )
            if video_best.name != report.best.name and not video_best.has_audio:
                extra = (
                    f"最高画质候选 {video_best.name} 探测不到音频；"
                    f"为保证有声音，已选择 {report.best.name}。"
                )
                self.quality_warning = (self.quality_warning + " " + extra).strip() if self.quality_warning else extra
                self.status.append_anomaly(extra, kind="audio_fallback")
        self.status.update(
            quality_warning=self.quality_warning,
            selected_candidate=report.best.name,
        )
        self.status.event(
            "selected_quality",
            name=report.best.name,
            resolution=report.best.resolution,
            fps=round(report.best.fps, 2),
            bitrate_kbps=round(report.best.bitrate_kbps, 1),
            codec=report.best.codec,
            adapter=report.best.adapter or None,
        )

    def _resolve_current(self, *, deadline: float | None = None) -> ResolvedStream:
        before = self.api_requests
        def audit(record: dict[str, Any]) -> None:
            if record.get("phase") == "start":
                self.api_requests += 1
                self.status.update(api_requests=self.api_requests)
            self.status.event("http_request", **record)
        try:
            resolved = resolve(self.url, self.settings, on_request=audit, deadline=deadline)
        except ResolveError as exc:
            if self.api_requests == before:
                self.api_requests += getattr(exc, "api_requests", 0)
            self.status.update(api_requests=self.api_requests)
            raise
        if self.api_requests == before:
            self.api_requests += resolved.api_requests
        self.status.update(api_requests=self.api_requests)
        return resolved

    def _stop_for_probe_restriction(self, report: ProbeReport) -> bool:
        import re
        for c in report.candidates:
            limited = getattr(c, "http_status", None) == 429 or bool(re.search(r"http(?:\s+error)?\s*429|too many requests", c.error, re.I))
            denied = getattr(c, "http_status", None) in (401, 403) or bool(re.search(r"http(?:\s+error)?\s*(?:401|403)|forbidden", c.error, re.I))
            if limited:
                wait = getattr(c, "retry_after", None)
                if wait is None:
                    match = re.search(r"retry_after=(\d+)", c.error)
                    wait = int(match.group(1)) if match else None
                self.resolve_after_stop = {"code": "rate_limited", "status": 429, "retry_after": wait, "source": "media_probe"}
                self._set_final("rate_limited", "rate_limited_media", "媒体探测返回 429；已停止所有自动尝试。")
                if self.recorders:
                    self.stop_event.set()
                return True
            if denied:
                self._set_final("stopped", "access_denied", "媒体探测遇到访问限制；已停止自动尝试。")
                if self.recorders:
                    self.stop_event.set()
                return True
        return False

    def _make_output_dir(self, author: str, live_id: str) -> Path:
        from .products import create_output_dir
        job = read_json(self.paths.job_json, default={}) or {"job_id": self.paths.job_id}
        base = create_output_dir(self.settings.output_root, job.get("author") or author,
                                 self.resolved.title if self.resolved else "", job)
        # Keep the large media files in the user-visible output tree, not in var/.
        self.paths.segments_dir = base / "segments"
        self.paths.mp4_dir = base / "mp4"
        try:
            (self.paths.job_dir / "segments").rmdir()
            (self.paths.job_dir / "mp4").rmdir()
        except OSError:
            pass
        return base

    def _job_author(self) -> str:
        job = read_json(self.paths.job_json, default={}) or {}
        return str(job.get("author") or "unknown")

    def _candidate_status(self, c: Candidate) -> dict[str, Any]:
        return {
            "name": c.name,
            "ok": c.ok,
            "codec": c.codec,
            "width": c.width,
            "height": c.height,
            "fps": round(c.fps, 2),
            "bitrate_kbps": round(c.bitrate_kbps, 1),
            "audio_codec": c.audio_codec,
            "adapter": c.adapter or None,
            "decode_ok": c.decode_ok,
            "error": sanitize_text(c.error) if c.error else "",
            "score": list(c.score),
        }

    # ---------------------------------------------------------------- recording
    def _has_recording_space(self) -> bool:
        free = disk_free_gib(self.output_dir or self.settings.output_root)
        if free >= self.settings.stop_free_gib:
            return True
        self.status.append_anomaly(
            f"磁盘剩余 {free:.2f} GiB，低于安全阈值 {self.settings.stop_free_gib:.2f} GiB，安全停止。",
            kind="low_disk",
        )
        self._request_stop("low_disk")
        return False

    def _stop_for_media_restriction(self, code: str) -> bool:
        if code == "rate_limited":
            self._set_final("rate_limited", "rate_limited_media", "媒体连接返回 429，已停止自动尝试。")
            return True
        if code == "access_denied":
            self._set_final("stopped", code, "媒体连接被拒绝，已停止自动尝试。")
            return True
        return False

    def _record_loop(self) -> None:
        self._start_primary()
        if not self.primary:
            return
        self.status.update(phase="recording")
        last_status = 0.0
        loop_started = time.monotonic()
        while not self._stop_requested():
            now = time.monotonic()
            if self.paths.stop_flag.exists():
                self._request_stop("user")
                break
            if not self._has_recording_space():
                break

            self._enqueue_closed()

            if self.primary and not self.primary.alive():
                detail = ffmpeg_error_details(self.primary.log_path, self.primary.exit_code)
                code = detail["code"]
                self.status.update(last_ffmpeg_error=detail, health={"state": "interrupted"})
                self.status.event("ffmpeg_exit", attempt=self.primary.tag, code=code, exit=self.primary.exit_code, details=detail)
                log.warning("primary ffmpeg exited code=%s classification=%s", self.primary.exit_code, code)
                if self._stop_for_media_restriction(code) or not self._retry_after_exit(code):
                    break

            if self.primary and self.primary.alive():
                snapshot = self.primary.progress_snapshot()
                last_progress = snapshot.get("updated_monotonic")
                age = now - last_progress if last_progress is not None else time.time() - (self.primary.started_at or time.time())
                path = self.primary.latest_segment()
                observed = time.monotonic()
                self.track_ages = self.clocks.observe(path, observed) if path else {}
                if self.clocks.warning and not self.track_warning:
                    self.track_warning = self.clocks.warning
                    self.status.append_anomaly(self.track_warning, kind="track_gap")
                    self.status.update(track_warning=self.track_warning)
                stalled = [kind for kind, seconds in self.track_ages.items() if seconds > self.settings.stall_seconds]
                if age > self.settings.stall_seconds or stalled:
                    kind = "、".join(stalled) or "媒体"
                    self.status.append_anomaly(f"{kind} 时间超过 {self.settings.stall_seconds} 秒未前进，进入有界重连。", kind="media_stalled")
                    self.primary.stop(grace=2)
                    detail = ffmpeg_error_details(self.primary.log_path, self.primary.exit_code)
                    if self._stop_for_media_restriction(detail["code"]) or not self._retry_after_exit("network"):
                        break
                elif (snapshot.get("updated_at") and age < 5 and len(self.clocks.last) == 2
                      and max(self.track_ages.values(), default=999) < 5 and self.retry_budget.observe_stable(now)):
                    self.retry_state = {"active": False, "stable_at": now_iso(), **self.retry_budget.snapshot(now)}
                    self.status.event("retry_episode_stable", stable_seconds=self.settings.retry_stable_seconds)

            if self.upgrade_candidate and not self.upgrade_attempted and self.retry_budget.deadline is None:
                if now - loop_started >= self.settings.upgrade_delay_seconds:
                    self._attempt_upgrade()

            if now - last_status >= 2:
                self._update_runtime_status()
                last_status = now
            self.stop_event.wait(1.5)

        self._update_runtime_status()

    def _start_primary(self) -> None:
        if not self.probe_report or not self.candidate:
            return
        if not self.remuxer_started:
            from .record import Remuxer

            self.remuxer = Remuxer(self.paths, self._on_remux, self.stop_event)
            self.remuxer.start()
            self.remuxer_started = True
        if self.fast_start:
            self._start_direct()
            return
        usable = [c for c in self.probe_report.sorted() if c.ok]
        attempts = 0
        for candidate in usable:
            if self._stop_requested():
                return
            attempts += 1
            if attempts > 3:
                break
            self.status.event("record_attempt", candidate=candidate.name, attempt=attempts)
            rec = self._start_recorder(candidate)
            ok, error, info = self._verify_recording(rec, candidate)
            if ok and rec.alive() and not self._stop_requested():
                self.candidate = candidate
                self._mark_recording_started(rec, candidate, info)
                return
            self._stop_recorder(rec)
            if self._writer_failed_terminally(rec):
                return
            self.status.append_anomaly(
                f"候选 {candidate.name} 探测通过但实际录制验证失败：{error}",
                kind="record_verify_failed",
            )
        self._set_final("failed", "record_verify_failed", "所有候选都无法通过实际录制验证。")

    def _writer_failed_terminally(self, rec: Recorder) -> bool:
        detail = ffmpeg_error_details(rec.log_path, rec.exit_code)
        self.status.update(last_ffmpeg_error=detail)
        if self._stop_requested() or self._stop_for_media_restriction(detail["code"]):
            return True
        if rec.alive():
            self._set_final("failed", "writer_still_active", "录制进程未退出，已停止切档。")
            return True
        return False

    def _start_direct(self) -> None:
        assert self.probe_report
        options = self.probe_report.candidates
        for candidate in options[:self.settings.max_probe_candidates]:
            if self._stop_requested() or not self._has_recording_space():
                return
            self.status.event("record_attempt", candidate=candidate.name, attempt=self.attempt_no + 1)
            self.status.update(selected_candidate=candidate.name, fast_start=True)
            rec = self._start_recorder(candidate)
            ok, error, info = self._verify_recording(rec, candidate, timeout=20)
            if ok and rec.alive() and not self._stop_requested():
                self.candidate = self.probe_report.best = candidate
                if candidate is not options[0]:
                    self.quality_warning = f"首选档验证失败，已切换至 {candidate.name}。"
                self._mark_recording_started(rec, candidate, info)
                return
            self._stop_recorder(rec)
            detail = ffmpeg_error_details(rec.log_path, rec.exit_code)
            candidate.error = error or detail["code"]
            self.status.update(last_ffmpeg_error=detail, quality_candidates=[self._candidate_status(c) for c in options])
            if self._stop_requested() or self._stop_for_media_restriction(detail["code"]):
                return
            if rec.alive():
                self._set_final("failed", "writer_still_active", "录制进程未退出，已停止切档。")
                return
            self.status.append_anomaly(f"快速开录 {candidate.name} 失败：{candidate.error}", kind="record_verify_failed")
        self._set_final("failed", "record_verify_failed", "没有档位通过音视频和持续写入校验。")

    def _start_recorder(self, candidate: Candidate, make_primary: bool = True) -> Recorder:
        self.attempt_no += 1
        self.ffmpeg_restarts += 1
        input_url = candidate.url
        headers = dict(self.resolved.headers) if self.resolved else {}
        if candidate.adapter == "legacy_hevc":
            from .flvfix import AdapterServer

            adapter = AdapterServer(
                candidate.url,
                headers=headers,
                log_path=self.paths.job_dir / f"adapter_a{self.attempt_no:02d}.log",
            )
            input_url = adapter.start()
            self.adapters[f"a{self.attempt_no:02d}"] = adapter
            headers = {}
        rec = Recorder(
            self.paths,
            self.attempt_no,
            input_url,
            headers,
            self.segment_seconds,
        )
        rec.fast_start = self.fast_start
        rec.start()
        self.recorders.append(rec)
        if make_primary:
            self.primary = rec
            self.status.update(
                ffmpeg_pid=rec.pid(),
                current_attempt=rec.tag,
                ffmpeg_restarts=self.ffmpeg_restarts,
            )
        else:
            self.status.update(
                upgrade_ffmpeg_pid=rec.pid(),
                ffmpeg_restarts=self.ffmpeg_restarts,
            )
        return rec

    def _attempt_upgrade(self) -> None:
        """Start the higher tier alongside the fallback, verify it, then switch.

        The old stream is stopped only after the new one has produced video,
        audio and sustained growth. If anything fails, the fallback is untouched.
        """
        cand = self.upgrade_candidate
        if not cand or self.upgrade_attempted or self._stop_requested() or not self.primary:
            return
        self.upgrade_attempted = True
        url = self.resolved.streams.get(cand.name) if self.resolved else None
        if not url or (self.candidate and cand.name == self.candidate.name):
            return
        # Probe the repaired candidate while the fallback stays on air. A failed
        # old probe is not a proof that its original adapter choice was correct.
        report = probe_streams({cand.name: url}, self.resolved.headers, self.paths.probes_dir / "upgrade", self.settings, stop_event=self.stop_event)
        if self._stop_for_probe_restriction(report):
            return
        if not report.best or not report.best.has_audio:
            self.status.append_anomaly(f"高档复验失败，继续当前兼容档：{report.error or cand.name}", kind="upgrade_failed")
            return
        cand = report.best
        old = self.primary
        old_quality = dict(self.quality or {})
        started = time.monotonic()
        self.status.update(phase="switching", upgrade_candidate=cand.name)
        self.status.event("upgrade_start", candidate=cand.name, from_quality=old_quality.get("label"))
        log.info("attempting quality upgrade to %s while %s keeps recording", cand.name, old_quality.get("label"))
        rec = self._start_recorder(cand, make_primary=False)
        ok, error, info = self._verify_recording(rec, cand, require_audio=True)
        if not ok or not rec.alive() or self._stop_requested():
            self._stop_recorder(rec)
            if self._writer_failed_terminally(rec):
                self.stop_event.set()
                return
            self.status.append_anomaly(
                f"并行修复 {cand.name} 失败：{error}；继续使用 {old_quality.get('label')}。",
                kind="upgrade_failed",
            )
            self.status.update(phase="recording", upgrade_candidate=None, upgrade_ffmpeg_pid=None)
            self.status.event("upgrade_failed", candidate=cand.name, error=error)
            return

        self.primary = rec
        self.clocks = LiveClocks()
        self.track_ages = {}
        self.candidate = cand
        if info:
            cand.codec = str(info.get("video_codec") or cand.codec)
            cand.width = int(info.get("width") or cand.width)
            cand.height = int(info.get("height") or cand.height)
            cand.fps = float(info.get("fps") or cand.fps)
            cand.audio_codec = str(info.get("audio_codec") or cand.audio_codec)
            cand.bitrate_kbps = float(info.get("bitrate_kbps") or cand.bitrate_kbps)
            cand.ok = True
        self.quality = cand.quality_dict()
        switched_at = now_iso()
        self.status.update(
            phase="recording",
            quality=self.quality,
            switched_at=switched_at,
            quality_history=self.switch_history,
            quality_warning=None,
            quality_switch_note=(
                f"已从 {old_quality.get('label')} 切换到 {cand.name}；"
                "新流先确认画面、声音和持续写入后才停止旧流。"
            ),
            upgrade_candidate=None,
            upgrade_ffmpeg_pid=None,
            ffmpeg_pid=rec.pid(),
            current_attempt=rec.tag,
        )
        # Stop the fallback only now.
        self._stop_recorder(old)
        stopping = now_iso()
        switch = {
            "at": switched_at,
            "from": old_quality,
            "to": cand.quality_dict(),
            "new_stream_started_at": self.status.data.get("recording_resumed_at") or switched_at,
            "old_stopped_at": stopping,
            "overlap_seconds": round(time.monotonic() - started, 1),
        }
        self.switch_history.append(switch)
        self.status.update(quality_history=self.switch_history)
        self.status.event("quality_switched", **switch)
        log.info("quality switched to %s; fallback stopped", cand.name)

    def _verify_recording(
        self, rec: Recorder, candidate: Candidate, require_audio: bool = True,
        *, timeout: float = 35,
    ) -> tuple[bool, str, dict[str, Any]]:
        # One deadline covers waiting, probing and decoding, including retries.
        deadline = time.monotonic() + max(0.0, timeout)
        def remaining(cap: float) -> float:
            return max(0.0, min(cap, deadline - time.monotonic()))
        def wait(seconds: float) -> bool:
            delay = remaining(seconds)
            if delay <= 0 or self.stop_event.wait(delay):
                return False
            return time.monotonic() < deadline
        fast = self.fast_start and not self.segment_seconds
        minimum = 16 * 1024 if fast else 256 * 1024
        latest = None
        size = 0
        while remaining(1) > 0:
            if self._stop_requested():
                return False, "stop requested", {}
            if not rec.alive():
                return False, "ffmpeg exited during recording verification", {}
            latest = rec.latest_segment()
            if latest is not None:
                try:
                    size = latest.stat().st_size
                except OSError:
                    size = 0
                if size >= minimum and (not fast or rec.progress_snapshot().get("media_seconds", 0) > 0):
                    break
            if not wait(0.08 if fast else 0.5):
                break
        if latest is None or size < minimum:
            return False, f"no segment data written (need >={minimum // 1024} KiB)", {}
        def written_bytes() -> int:
            total = 0
            for segment in rec.all_segments():
                try:
                    total += segment.stat().st_size
                except OSError:
                    continue
            return total
        before_bytes = written_bytes()
        progress_before = rec.progress_snapshot()
        growth = 4096 if fast else 32 * 1024
        if fast:
            while (written_bytes() <= before_bytes + growth or
                   rec.progress_snapshot().get("media_seconds", 0) <= progress_before.get("media_seconds", 0)):
                if not rec.alive() or self._stop_requested() or not wait(0.08):
                    return False, "media timestamps or writer stopped advancing", {}
        elif not wait(3):
            return False, "recording verification deadline or stop requested", {}
        newest = rec.latest_segment()
        try:
            if newest is not None and newest.stat().st_size >= 256 * 1024:
                latest = newest
            new_size = latest.stat().st_size
        except OSError:
            new_size = 0
        after_bytes = written_bytes()
        if after_bytes <= before_bytes + growth or not rec.alive():
            return False, "segment is not growing or writer exited", {}
        if remaining(1) <= 0:
            return False, "recording verification deadline", {}
        info = probe_media(latest, timeout=remaining(8))
        streams = info.get("streams") or []
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        if not video or not video.get("width") or not video.get("height"):
            return False, "recording has no usable video stream", {}
        if not audio:
            return False, "recording has video but no audio stream", {}
        duration_value = float((info.get("format") or {}).get("duration") or 0)
        if duration_value <= 0:
            return False, "recording has no measured media duration", {}
        if remaining(1) <= 0:
            return False, "recording verification deadline", {}
        # Decode a recent complete part, not the same good first frames forever.
        seek = max(0.0, duration_value - 4.0)
        ok, err = decode_check(latest, seconds=2, timeout=remaining(8), seek_seconds=seek)
        if not ok:
            return False, f"recent audio/video decode check failed: {err}", {}
        # TS AVIO output is buffered: a healthy low-bitrate stream may not
        # flush a new disk block every second. Allow one small bounded window.
        growth_deadline = min(deadline, time.monotonic() + (10 if fast else 3.5))
        while written_bytes() <= after_bytes:
            if not rec.alive() or time.monotonic() >= growth_deadline or not wait(0.08 if fast else 0.5):
                return False, "writer stopped growing after decode check", {}
        if not rec.alive() or self._stop_requested():
            return False, "writer exited after decode check", {}
        progress_after = rec.progress_snapshot()
        if progress_before.get("updated_at") and progress_after.get("media_seconds", 0) <= progress_before.get("media_seconds", 0):
            return False, "media timestamps are not advancing", {}
        return True, "", {
            "latest_segment": str(latest), "size_bytes": new_size,
            "video_codec": str(video.get("codec_name") or ""),
            "audio_codec": str(audio.get("codec_name") or ""),
            "width": int(video.get("width") or 0), "height": int(video.get("height") or 0),
            "fps": parse_fraction(video.get("avg_frame_rate")) or parse_fraction(video.get("r_frame_rate")),
            "duration": duration_value, "bitrate_kbps": (new_size * 8 / duration_value) / 1000,
        }

    def _mark_recording_started(self, rec: Recorder, candidate: Candidate, info: dict[str, Any]) -> None:
        self.clocks = LiveClocks()
        self.track_ages = {}
        first = rec.all_segments()[0] if rec.all_segments() else None
        birth = file_birth_time(first) if first else None
        if not self.recording_started_at:
            self.recording_started_at = (
                dt.datetime.fromtimestamp(birth).astimezone().isoformat(timespec="seconds") if birth else now_iso()
            )
            first_segment_value = str(first) if first else None
        else:
            self.status.update(recording_resumed_at=now_iso())
            first_segment_value = self.status.data.get("first_segment")
        candidate.codec = str(info.get("video_codec") or candidate.codec)
        candidate.width = int(info.get("width") or candidate.width)
        candidate.height = int(info.get("height") or candidate.height)
        candidate.fps = float(info.get("fps") or candidate.fps)
        candidate.audio_codec = str(info.get("audio_codec") or candidate.audio_codec)
        candidate.bitrate_kbps = float(info.get("bitrate_kbps") or candidate.bitrate_kbps)
        candidate.ok = candidate.decode_ok = True
        candidate.error = ""
        if self.fast_start and self.probe_report:
            self.probe_report.best = candidate
            self.probe_report.candidates = [candidate] + [
                c for c in self.probe_report.candidates if c.name != candidate.name]
            self.status.update(quality_candidates=[self._candidate_status(c) for c in self.probe_report.candidates])
        self.quality = candidate.quality_dict()
        self.status.update(
            phase="recording",
            health={"state": "ok", "verified_at": now_iso(), "ffmpeg_alive": True},
            quality=self.quality,
            recording_started_at=self.recording_started_at,
            selected_candidate=candidate.name,
            quality_warning=self.quality_warning,
            ffmpeg_pid=rec.pid(),
            current_attempt=rec.tag,
            first_segment=first_segment_value,
            last_write_at=now_iso(),
        )
        self.status.event(
            "recording_started",
            quality=candidate.name,
            adapter=candidate.adapter or None,
            output=str(self.output_dir),
        )
        log.info("recording started: %s -> %s", candidate.describe(), self.output_dir)

    # ---------------------------------------------------------------- retry
    def _refresh_for_retry(self, live_id: str, cause: str, deadline: float) -> ResolvedStream | None:
        try:
            resolved = self._resolve_current(deadline=deadline)
        except ResolveError as exc:
            self.status.event("resolve_failed", **exc.as_dict())
            self.retry_state["last_error"] = exc.code
            self.offline_count = self.offline_count + 1 if exc.code == "offline" else 0
            if self._stop_requested():
                return None
            if exc.code == "rate_limited":
                self.resolve_after_stop = exc.as_dict()
                if cause in ("eof", "truncated"):
                    self._set_final("stopped", "eof_then_resolve_429", "视频连接先中断，随后刷新直播地址时遇到 429。")
                else:
                    self._set_final("rate_limited", "rate_limited_api", "刷新直播地址时遇到 429，已停止自动尝试。")
            elif exc.code == "offline" and self.offline_count < 2:
                self.status.event("offline_pending", live_id=live_id)
                self.retry_state.update(stage="confirming_offline")
                self.status.update(retry=self.retry_state)
            elif exc.code in ("offline", "access_denied", "unsupported", "cookie_file", "live_id_changed"):
                self._set_final("offline" if exc.code == "offline" else "stopped", exc.code, exc.message)
            else:
                self.status.append_anomaly(f"刷新直播地址失败：{exc.message[:200]}", kind="retry_resolve")
            return None

        if self._stop_requested():
            return None
        self.offline_count = 0
        if not resolved.live_id or resolved.live_id in ("0", "None"):
            self.retry_state["last_error"] = "live_id_missing"
            self.status.event("resolve_failed", code="live_id_missing")
            return None
        if resolved.live_id != live_id:
            self._set_final("stopped", "live_id_changed", "直播 ID 已改变，已停止（不会自动录下一场）。")
            return None
        self.resolved = resolved
        self.status.event("re_resolved", live_id=live_id)
        return resolved

    def _reconnect_candidates(self, resolved: ResolvedStream, current: Candidate,
                              tries: Counter[str]) -> deque[Candidate]:
        verified = self.probe_report.sorted() if self.probe_report else []
        ordered = [current, *(c for c in verified if c.name != current.name and c.ok and c.has_audio)]
        if self.fast_start:
            # Untried tiers must pass the same writer checks before resuming.
            known = {c.name for c in ordered}
            ordered.extend(c for c in direct_candidates(resolved.streams) if c.name not in known)
        choices: deque[Candidate] = deque()
        seen: set[str] = set()
        for candidate in sorted(ordered, key=lambda item: tries[item.name]):
            url = resolved.streams.get(candidate.name)
            if url and url not in seen:
                seen.add(url)
                choices.append(replace(candidate, url=url))
        return choices

    def _retry_after_exit(self, code: str) -> bool:
        """Reopen the original broadcast and verify each new writer before resuming."""
        if self._stop_requested():
            return False
        current = self.candidate
        live_id = self.resolved.live_id if self.resolved else ""
        if current is None or not live_id or live_id in ("0", "None"):
            self._set_final("stopped", "live_id_missing", "缺少可核对的原直播 ID，已停止重连。")
            return False

        budget = self.retry_budget
        # A recovery that drops before the stable-write window should give a
        # different verified tier the first chance on its next connection.
        tries: Counter[str] = Counter([current.name] if budget.stable_since is not None else [])
        budget.begin(time.monotonic())
        self.retry_state = {"active": True, "started_at": now_iso(), "last_error": code,
                            **budget.snapshot(time.monotonic())}
        self.status.update(retry=self.retry_state, phase="reconnecting", health={"state": "reconnecting"})
        self.status.event("retry_start", code=code, window=budget.window_seconds, **budget.snapshot(time.monotonic()))
        if self.primary:
            self.primary.stop(grace=2)
            if self.primary.alive():
                self._set_final("failed", "writer_still_active", "旧录制进程未退出，已停止重连。")
                return False
            self._enqueue_closed()
            self._enqueue_tail(self.primary)
            self._stop_adapter(self.primary.tag)

        choices: deque[Candidate] = deque()
        fresh_at = 0.0
        while not self._stop_requested() and budget.take_attempt(time.monotonic()):
            attempt = budget.attempts
            delay = min(2 if self.offline_count else 2 ** min(attempt, 5), 30, budget.remaining(time.monotonic()))
            self.retry_state.update(attempt=attempt, stage="confirming_offline" if self.offline_count else "backoff",
                                    next_delay_seconds=round(delay, 1),
                                    **budget.snapshot(time.monotonic()))
            self.status.update(retry=self.retry_state)
            if self.stop_event.wait(delay) or self._stop_requested() or budget.remaining(time.monotonic()) < 5:
                break
            if not self._has_recording_space():
                return False

            if not choices or time.monotonic() - fresh_at >= RECONNECT_ADDRESS_MAX_AGE:
                choices.clear()
                self.retry_state.update(stage="confirming_offline" if self.offline_count else "resolving",
                                        next_delay_seconds=0)
                self.status.update(retry=self.retry_state)
                now = time.monotonic()
                resolved = self._refresh_for_retry(live_id, code, now + min(20, budget.remaining(now)))
                if self.final_phase or self._stop_requested():
                    return False
                if resolved is None:
                    continue
                fresh_at = time.monotonic()
                choices = self._reconnect_candidates(resolved, current, tries)
                if not choices:
                    self.retry_state["last_error"] = "quality_unavailable"
                    self.status.event("retry_no_candidate", attempt=attempt)
                    continue
            remaining = budget.remaining(time.monotonic())
            if remaining < 5:
                break
            if not self._has_recording_space():
                return False
            if self._stop_requested():
                break

            candidate = choices.popleft()
            tries[candidate.name] += 1
            self.retry_state.update(stage="connecting", candidate=candidate.name, next_delay_seconds=0)
            self.status.update(retry=self.retry_state)
            self.status.event("retry_connect", attempt=attempt, quality=candidate.name)
            rec = self._start_recorder(candidate)
            ok, error, info = self._verify_recording(rec, candidate, timeout=min(35, remaining))
            if ok and rec.alive() and not self._stop_requested():
                if candidate.name != current.name:
                    self.quality_warning = f"重连已从 {current.name} 切换至同场有声档 {candidate.name}。"
                    self.status.append_anomaly(self.quality_warning, kind="retry_quality_fallback")
                self.candidate = candidate
                self._mark_recording_started(rec, candidate, info)
                budget.recovered(time.monotonic())
                self.retry_state = {"active": False, "attempts": attempt, "last_error": code,
                                    "recovered_at": now_iso(), **budget.snapshot(time.monotonic())}
                self.status.update(retry=self.retry_state, stop_reason=None)
                self.status.event("retry_success", attempts=attempt, quality=candidate.name, provisional=True)
                return True
            self._stop_recorder(rec)
            detail = ffmpeg_error_details(rec.log_path, rec.exit_code)
            self.retry_state["last_error"] = detail["code"]
            self.status.update(last_ffmpeg_error=detail)
            self.status.event("retry_failed", attempt=attempt, quality=candidate.name, error=error, details=detail)
            if self._stop_requested() or self._stop_for_media_restriction(detail["code"]):
                return False
            if rec.alive():
                self._set_final("failed", "writer_still_active", "旧录制进程未退出，已停止重连。")
                return False
            self.status.append_anomaly(f"重连尝试 {attempt} 失败：{error}", kind="retry_verify_failed")
        self.retry_state.update(budget.snapshot(time.monotonic()))
        if not self._stop_requested():
            self._set_final("stopped", "retry_exhausted",
                            f"已用尽本场的重连预算（最多 {budget.max_attempts} 轮、{budget.window_seconds:g} 秒），已保留录制文件。")
        return False

    # ---------------------------------------------------------------- stop/finalize
    def _stop_requested(self) -> bool:
        if self.paths.stop_flag.exists() and not self.stop_event.is_set():
            self._request_stop("user")
        return self.stop_event.is_set()

    def _request_stop(self, reason: str) -> None:
        if self.products_processing:
            # Recording has already stopped. Do not overwrite newly committed
            # product paths with the recorder's pre-organization status snapshot.
            log.info("recording already stopped; product verification continues")
            return
        if reason == "user":
            self.final_phase, self.final_error = None, ""
        if not self.stop_reason or reason == "user":
            self.stop_reason = reason
        self.stop_event.set()
        self.status.update(phase="stopping", stop_requested_at=now_iso(), stop_reason=self.stop_reason, health={"state": "stopping"})

    def _set_final(self, phase: str, reason: str, error: str = "") -> None:
        if self._stop_requested() and self.stop_reason in ("user", "worker_signal", "low_disk"):
            return
        self.final_phase = phase
        self.stop_reason = reason
        self.final_error = error
        log.warning("final state: phase=%s reason=%s error=%s", phase, reason, sanitize_text(error)[:500])
        self.status.event("final_state", phase=phase, reason=reason, error=error)

    def _handle_resolve_error(self, exc: ResolveError, initial: bool) -> None:
        if self._stop_requested():
            return
        if exc.code == "rate_limited":
            self.resolve_after_stop = {**exc.as_dict(), "source": "live_info"}
        self.status.update(api_requests=self.api_requests, last_error=exc.as_dict(), resolve_after_stop=self.resolve_after_stop)
        if exc.code == "rate_limited":
            self._set_final("rate_limited", "rate_limited_api", exc.message)
        elif exc.code == "offline":
            self._set_final("offline", "offline", exc.message)
        elif exc.code in ("access_denied", "unsupported", "cookie_file", "stream_unavailable", "live_id_changed"):
            self._set_final("failed", exc.code, exc.message)
        else:
            self._set_final("failed", "resolve_failed" if initial else "reconnect_failed", exc.message)

    def _shutdown(self) -> None:
        had_recording = bool(self.recorders) or bool(self.recording_started_at)
        if had_recording and not self.final_phase:
            self.status.update(phase="finalizing")

        # Stop every ffmpeg we started. SIGINT makes the segment muxer close the
        # current segment and write its CSV row before exiting.
        for rec in reversed(self.recorders):
            if rec.alive():
                rec.stop(grace=20)
            self._enqueue_closed()
            self._enqueue_tail(rec)
            self._stop_adapter(rec.tag)
        if self.primary is not None:
            self.primary = None

        # Release only the capture reservation. The worker retains its per-job
        # ownership during remux and validation; it will never start a writer again.
        if self.recording_started_at and not any(r.alive() for r in self.recorders):
            self.recording_ended_at = now_iso()
            if self.capture_fd is not None:
                os.close(self.capture_fd)
                self.capture_fd = None
            self.status.update(capture_finished_at=self.recording_ended_at, phase="finalizing",
                               recording_ended_at=self.recording_ended_at, stop_reason=self.stop_reason,
                               ffmpeg_pid=None, upgrade_ffmpeg_pid=None)
        if self.remuxer_started and self.remuxer is not None:
            self._enqueue_closed()
            self.remuxer.drain(timeout=180)
            self.remuxer.stop()

        if self.paths.stop_flag.exists():
            self.stop_reason, self.final_phase, self.final_error = "user", "stopped", ""
        manifest = self._write_manifest()

        if self.caffeinate_pid:
            signal_pid(self.caffeinate_pid, signal.SIGTERM, marker="caffeinate")
            wait_pid_gone(self.caffeinate_pid, 2)
            self.caffeinate_pid = None

        rows = self._all_rows()
        self.retry_state = {**self.retry_state, "active": False, "provisional_recovery": False, "ended_at": now_iso()}
        mp4s = [r for r in (self.remuxer.results if self.remuxer else []) if r.ok]
        accounting = summarize_mp4s([r.as_dict() for r in (self.remuxer.results if self.remuxer else [])])
        total_mp4_duration = accounting.pop("mp4_total_duration")
        last_write_at = None
        if rows:
            mtimes = [r.mtime for r in rows if r.mtime]
            if mtimes:
                last_write_at = dt.datetime.fromtimestamp(max(mtimes)).astimezone().isoformat(timespec="seconds")
        phase = self.final_phase
        if not phase:
            if self.stop_reason in ("user", "low_disk", "eof", "retry_exhausted", "eof_then_resolve_429", "access_denied", "live_id_changed"):
                phase = "stopped"
            elif self.stop_reason.startswith("rate_limited"):
                phase = "rate_limited"
            elif had_recording:
                phase = "stopped"
            else:
                phase = "failed"
        status = self.status.update(
            phase=phase,
            stop_reason=self.stop_reason or None,
            error=sanitize_text(self.final_error) if self.final_error else None,
            finished_at=now_iso(),
            health={"state": "stopped", "ffmpeg_alive": False},
            recorded_duration_basis="validated_mp4_container_duration",
            **accounting,
            recording_started_at=self.recording_started_at,
            recording_ended_at=self.recording_ended_at,
            recorded_seconds=round(total_mp4_duration, 3),
            recorded_human=self._human(total_mp4_duration),
            ts_media_seconds=round(sum(r.duration for r in rows), 3),
            completed_segments=len(rows),
            current_segment=None,
            last_write_at=last_write_at,
            mp4_files=[r.as_dict() for r in (self.remuxer.results if self.remuxer else [])],
            mp4_total_duration=round(total_mp4_duration, 3),
            mp4_total_duration_human=self._human(total_mp4_duration),
            possibly_truncated_tail=self.possibly_truncated_tail,
            api_requests=self.api_requests,
            ffmpeg_restarts=self.ffmpeg_restarts,
            retry=self.retry_state or None,
            resolve_after_stop=self.resolve_after_stop,
            quality=self.quality,
            quality_warning=self.quality_warning,
            quality_history=self.switch_history,
            quality_switch_note=self.status.data.get("quality_switch_note"),
            quality_candidates=[self._candidate_status(c) for c in (self.probe_report.candidates if self.probe_report else [])],
            output_dir=str(self.output_dir) if self.output_dir else None,
            disk_free_gib=round(disk_free_gib(self.output_dir or self.settings.output_root), 2),
            summary=manifest.get("summary") if manifest else None,
            caffeinate_pid=None,
            ffmpeg_pid=None,
        )
        self.status.event("worker_end", phase=phase, stop_reason=self.stop_reason)
        log.info("worker finished phase=%s reason=%s", phase, self.stop_reason)
        _ = status

    @staticmethod
    def _human(seconds: float) -> str:
        from .util import human_duration

        return human_duration(seconds)

    def _stop_recorder(self, rec: Recorder) -> None:
        if rec.alive():
            rec.stop(grace=20)
        self._enqueue_closed()
        self._enqueue_tail(rec)
        self._stop_adapter(rec.tag)
        if self.primary is rec:
            self.primary = None

    def _stop_adapter(self, tag: str) -> None:
        adapter = self.adapters.pop(tag, None)
        if adapter is not None:
            try:
                adapter.stop()
            except Exception:
                log.exception("adapter stop failed for %s", tag)

    # ---------------------------------------------------------------- segment accounting
    def _all_rows(self) -> list[SegmentRow]:
        rows: list[SegmentRow] = []
        seen: set[str] = set()
        for rec in self.recorders:
            for row in rec.read_rows():
                if row.filename not in seen:
                    seen.add(row.filename)
                    rows.append(row)
        for row in self.tail_rows:
            if row.filename not in seen:
                seen.add(row.filename)
                rows.append(row)
        return rows

    def _enqueue_closed(self) -> None:
        if self.remuxer is None:
            return
        for rec in self.recorders:
            for row in rec.read_rows():
                self.remuxer.enqueue(row)

    def _enqueue_tail(self, rec: Recorder) -> None:
        if self.remuxer is None:
            return
        rows = rec.read_rows()
        known = {r.filename for r in rows}
        for path in rec.all_segments():
            if path.name in known:
                continue
            # Only process a tail after the writer is confirmed stopped.
            if rec.alive():
                continue
            duration = 0.0
            info = probe_media(path)
            try:
                duration = float((info.get("format") or {}).get("duration") or 0.0)
            except (TypeError, ValueError):
                duration = 0.0
            birth = file_birth_time(path)
            mtime = file_mtime(path)
            if duration <= 0 and birth and mtime:
                duration = max(0.0, mtime - birth)
            row = SegmentRow(
                attempt=rec.tag,
                filename=path.name,
                path=path,
                start=0.0,
                end=duration,
                birth=birth,
                mtime=mtime,
            )
            if self.remuxer.enqueue(row, tolerant=True):
                self.tail_rows.append(row)
                self.possibly_truncated_tail = True
                self.status.append_anomaly(
                    f"恢复未出现在 CSV 中的尾段 {path.name}；该段可能被截断。",
                    kind="tail_recovery",
                )

    def _on_remux(self, result: RemuxResult) -> None:
        self.mp4_results.append(result)
        if not result.ok:
            self.status.append_anomaly(
                f"封装失败 {Path(result.source).name}: {result.error[:300]}",
                kind="remux_failed",
            )
        if result.possibly_truncated:
            self.possibly_truncated_tail = True
        results = self.remuxer.results if self.remuxer else []
        accounting = summarize_mp4s([r.as_dict() for r in results])
        total = accounting.pop("mp4_total_duration")
        self.status.update(
            **accounting,
            mp4_files=[r.as_dict() for r in results],
            mp4_total_duration=round(total, 3),
            mp4_total_duration_human=self._human(total),
            last_remux_at=now_iso(),
        )

    def _update_runtime_status(self) -> None:
        rows = self._all_rows()
        alive = bool(self.primary and self.primary.alive())
        current = self.primary.latest_segment() if alive else None
        current_duration = 0.0
        snapshot = self.primary.progress_snapshot() if alive else {}
        if not isinstance(snapshot, dict):
            snapshot = {}
        if current is not None and snapshot:
            primary_rows = self.primary.read_rows()
            closed_end = max((r.end for r in primary_rows), default=0.0)
            if current.name not in {r.filename for r in primary_rows}:
                current_duration = max(0.0, float(snapshot.get("media_seconds") or 0.0) - closed_end)
        recorded = sum(r.duration for r in rows) + current_duration
        last_write = file_mtime(current) if current else None
        age = max(0.0, time.monotonic() - snapshot["updated_monotonic"]) if snapshot.get("updated_monotonic") is not None else None
        self.status.update(
            recorded_seconds=round(recorded, 3), recorded_human=self._human(recorded),
            recorded_duration_basis="media_progress" if snapshot else "closed_segments_only",
            completed_segments=len(rows), current_segment=current.name if current else None,
            last_write_at=dt.datetime.fromtimestamp(last_write).astimezone().isoformat(timespec="seconds") if last_write else self.status.data.get("last_write_at"),
            disk_free_gib=round(disk_free_gib(self.output_dir or self.settings.output_root), 2),
            ffmpeg_pid=self.primary.pid() if alive else None,
            health={"state": "track_warning" if alive and (self.track_warning or max(self.track_ages.values(), default=0) > 6) else "ok" if alive and age is not None and age <= self.settings.stall_seconds else "stalled" if alive else "not_recording", "ffmpeg_alive": alive,
                    "last_media_progress_at": snapshot.get("updated_at"), "seconds_since_media_progress": round(age, 1) if age is not None else None},
            retry={**self.retry_state, **self.retry_budget.snapshot(time.monotonic())} if self.retry_state else None,
            api_requests=self.api_requests, quality=self.quality, track_age_seconds=self.track_ages,
        )

    # ---------------------------------------------------------------- manifest
    def _write_manifest(self) -> dict[str, Any] | None:
        if not self.output_dir:
            return None
        rows = self._all_rows()
        results = self.remuxer.results if self.remuxer else []
        intervals = []
        for row in rows:
            if row.birth and row.mtime:
                intervals.append((row.birth, row.mtime, row))
        intervals.sort(key=lambda item: item[0])
        gaps: list[dict[str, Any]] = []
        overlaps: list[dict[str, Any]] = []
        for prev, nxt in zip(intervals, intervals[1:]):
            delta = nxt[0] - prev[1]
            if delta > 3.0:
                gaps.append(
                    {
                        "after": prev[2].filename,
                        "before": nxt[2].filename,
                        "seconds": round(delta, 1),
                    }
                )
            elif delta < -1.0:
                overlaps.append(
                    {
                        "after": prev[2].filename,
                        "before": nxt[2].filename,
                        "seconds": round(-delta, 1),
                    }
                )

        union_duration = 0.0
        if intervals:
            cur_start, cur_end, _ = intervals[0]
            for start, end, _row in intervals[1:]:
                if start <= cur_end:
                    cur_end = max(cur_end, end)
                else:
                    union_duration += max(0.0, cur_end - cur_start)
                    cur_start, cur_end = start, end
            union_duration += max(0.0, cur_end - cur_start)

        accounting = summarize_mp4s([r.as_dict() for r in results])
        mp4_total = accounting["mp4_total_duration"]
        manifest = {
            "job_id": self.paths.job_id,
            "source": self.url,
            "author": (self.resolved.author if self.resolved else None),
            "live_id": (self.resolved.live_id if self.resolved else None),
            "title": (self.resolved.title if self.resolved else None),
            "quality": self.quality,
            "quality_warning": self.quality_warning,
            "quality_history": self.switch_history,
            "quality_switch_note": self.status.data.get("quality_switch_note"),
            "recording_started_at": self.recording_started_at,
            "recording_ended_at": self.recording_ended_at,
            "output_dir": str(self.output_dir),
            "segment_seconds": self.segment_seconds,
            "recording_mode": "single" if self.segment_seconds == 0 else "segmented",
            "segments": [
                {
                    "attempt": r.attempt,
                    "filename": r.filename,
                    "start": round(r.start, 3),
                    "end": round(r.end, 3),
                    "duration": round(r.duration, 3),
                    "birth_time": r.birth,
                    "mtime": r.mtime,
                }
                for r in rows
            ],
            "gaps": gaps,
            "overlaps": overlaps,
            "interval_basis": "estimated_file_arrival_times_not_live_media_coverage",
            "unique_content_duration": None,
            "mp4_files": [r.as_dict() for r in results],
            "summary": {
                **accounting,
                "mp4_count": accounting["mp4_count"],
                "mp4_total_duration": round(mp4_total, 3),
                "timeline_duration": None,
                "file_write_span_estimate": round(union_duration, 3),
                "intervals_estimated": True,
                "unique_content_duration": None,
                "duration_semantics": "sum_of_validated_container_durations_not_unique_or_continuous_content",
                "remux_attempts": len(results),
                "mp4_failed_count": accounting["mp4_failed_count"],
                "segments": len(rows),
                "gaps": gaps,
                "overlaps": overlaps,
                "possibly_truncated_tail": self.possibly_truncated_tail,
                "note": (
                    "Recording started at the first captured segment; any earlier part of the "
                    "live stream was not recorded. File arrival gaps/overlaps are estimates, "
                    "not exact media coverage; summed MP4 duration is not deduplicated content."
                ),
            },
            "stop_reason": self.stop_reason or None,
            "resolve_after_stop": self.resolve_after_stop,
            "api_requests": self.api_requests,
        }
        from .util import atomic_write_json

        atomic_write_json(self.paths.manifest_json, manifest)
        atomic_write_json(self.output_dir / "manifest.json", manifest)
        return manifest
