from __future__ import annotations

import argparse
import builtins
import copy
import datetime as dt
import fcntl
import math
import re
import shlex
import shutil
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .accounting import qualified_mp4s, summarize_mp4s
from .config import get_settings
from .deps import check_environment, check_start
from .record import Remuxer, SegmentRow, parse_segment_csv, probe_media, remux_result_from_dict
from .state import (
    ACTIVE_PHASES,
    TERMINAL_PHASES,
    JobPaths,
    JobStore,
    new_job_id,
    status_brief,
)
from .urls import UrlError, channel_key, normalize_live_url
from .util import (
    atomic_write_json,
    disk_free_gib,
    human_duration,
    now_iso,
    parse_iso,
    pid_alive,
    pid_cmdline,
    read_json,
    safe_name,
    sanitize_text,
    signal_pid,
    tail_text,
    wait_pid_gone,
)

CHECK = "✓"
CROSS = "✗"

_SECRET_KEYS = {"cookie", "setcookie", "authorization", "proxyauthorization", "xtttoken",
                "sessionid", "token", "signature", "sig", "password", "secret", "apikey",
                "accesstoken", "refreshtoken"}
_HEADER_SECRET_RE = re.compile(
    r"(?im)\b(?:cookie|set-cookie|authorization|proxy-authorization|x-tt-token)[\"']?\s*[:=][^\r\n]*"
)


def _safe_text(value: str) -> str:
    # Redact again at the display boundary: old logs may predate safe writers.
    return _HEADER_SECRET_RE.sub("credential=<redacted>", sanitize_text(value))


def _safe_print(*values: Any, **kwargs: Any) -> None:
    builtins.print(*(_safe_text(str(value)) for value in values), **kwargs)


def _sanitize_data(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            sanitize_text(str(key)): (
                "<redacted>" if re.sub(r"[^a-z0-9]", "", str(key).lower()) in _SECRET_KEYS
                else _sanitize_data(item)
            ) for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_data(item) for item in value]
    return _safe_text(value) if isinstance(value, str) else value


def _print_json(value: Any) -> None:
    # Sanitize values BEFORE encoding, never regex-rewrite serialized JSON.
    builtins.print(json.dumps(_sanitize_data(value), ensure_ascii=False, indent=2))


def _start_confirmed(status: dict[str, Any]) -> bool:
    if status.get("phase") != "recording":
        return False
    quality = status.get("quality") or {}
    if not quality.get("audio_codec"):
        return False
    health = status.get("health", status.get("live_health"))
    if health is None:  # Old workers predate live health; phase was their verification gate.
        return True
    if not isinstance(health, dict):
        return health in (True, "healthy", "ok", "recording")
    if health.get("ok") is not True and health.get("status", health.get("state")) not in ("healthy", "ok"):
        return False
    return not any(health.get(key) is False for key in
                   ("audio_ok", "audio_present", "has_audio", "video_ok", "decode_ok", "writer_alive", "ffmpeg_alive", "media_advancing", "growing"))


# --------------------------------------------------------------------------- setup
def cmd_setup(args: argparse.Namespace) -> int:
    settings = get_settings()
    if not settings.venv_python.is_file():
        _safe_print(f"{CROSS} project venv not found: {settings.venv_python}")
        _safe_print("Create it first (Python 3.11+; 3.13 recommended):")
        _safe_print(f"  cd {settings.project_root}")
        _safe_print("  python3.13 -m venv .venv")
        _safe_print('  .venv/bin/python -m pip install -U pip "streamlink==8.6.2"')
        return 1

    try:
        import streamlink  # noqa: F401
    except Exception:
        if args.check:
            _safe_print(f"{CROSS} Streamlink is not installed in the project venv.")
            _safe_print('  .venv/bin/python -m pip install "streamlink==8.6.2"')
            return 1
        _safe_print("Installing Streamlink 8.6.2 into the project venv ...")
        proc = subprocess.run(
            [str(settings.venv_python), "-m", "pip", "install", "streamlink==8.6.2"],
            text=True,
        )
        if proc.returncode != 0:
            _safe_print(f"{CROSS} install failed")
            return 1

    report = check_environment(settings.project_root, settings.output_root)
    _safe_print(f"ttlive setup — {settings.project_root}")
    _safe_print(f"Python: {report.python_version}")
    _safe_print(f"Streamlink: {report.streamlink_version or 'missing'}")
    _safe_print(f"FFmpeg: {report.ffmpeg_version or 'missing'}")
    _safe_print(f"FFprobe: {report.ffprobe_version or 'missing'}")
    _safe_print()
    for check in report.checks:
        mark = CHECK if check.ok else CROSS
        _safe_print(f"  {mark} {check.name}: {check.detail}")
        if not check.ok and check.fix:
            _safe_print(f"      fix: {check.fix}")

    if not report.ok:
        _safe_print("\nSetup incomplete. Install missing tools from official sources:")
        _safe_print("  FFmpeg/ffprobe: brew install ffmpeg   (or https://ffmpeg.org/download.html)")
        _safe_print('  Streamlink:     .venv/bin/python -m pip install "streamlink==8.6.2"  (PyPI)')
        return 1

    settings.state_root.mkdir(parents=True, exist_ok=True)
    settings.jobs_dir.mkdir(parents=True, exist_ok=True)
    settings.locks_dir.mkdir(parents=True, exist_ok=True)
    settings.output_root.mkdir(parents=True, exist_ok=True)
    (settings.state_root / "versions.json").write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    free = disk_free_gib(settings.output_root)
    _safe_print(f"\nOutput root: {settings.output_root}")
    _safe_print(f"Free space:  {free:.1f} GiB (start requires >= {settings.min_free_gib:.1f} GiB; stop at < {settings.stop_free_gib:.1f} GiB)")
    _safe_print("\nSetup OK. No recording was started.")
    return 0


# --------------------------------------------------------------------------- start
def _job_status(paths: JobPaths) -> dict[str, Any]:
    return read_json(paths.status_json, default={}) or {}


def _wait_for_start(paths: JobPaths, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    status: dict[str, Any] = _job_status(paths)
    while time.monotonic() < deadline:
        status = _job_status(paths)
        phase = status.get("phase")
        if phase == "recording":
            return status
        if phase in TERMINAL_PHASES:
            return status
        pid = status.get("pid")
        if phase in ACTIVE_PHASES and pid and not pid_alive(pid):
            # Give the worker a moment to write its final status.
            time.sleep(1.0)
            status = _job_status(paths)
            if status.get("phase") in TERMINAL_PHASES:
                return status
            break
        time.sleep(0.5)
    return status


def _print_start_result(paths: JobPaths, status: dict[str, Any]) -> None:
    phase = status.get("phase")
    job_id = status.get("job_id") or paths.job_id
    if phase == "recording":
        q = status.get("quality") or {}
        if not _start_confirmed(status):
            _safe_print(f"{CROSS} 未确认开录：必要 audio 缺失或 live health 未通过；phase=recording 不代表健康。")
            _safe_print(f"  status: ./bin/ttlive status {job_id}")
            return
        if status.get("health", status.get("live_health")) is None:
            _safe_print(f"{CHECK} 已开录 — legacy worker 已确认音轨；缺少独立 live health 字段，当前健康未知。")
        else:
            _safe_print(f"{CHECK} 已开录 — 已确认画面、声音和持续写入；live health 通过")
        _safe_print(f"  job:      {job_id}")
        _safe_print(f"  live:     @{status.get('author')}  id={status.get('live_id')}")
        _safe_print(f"  quality:  {q.get('label')}  {q.get('width')}x{q.get('height')}@{q.get('fps')}fps  {q.get('codec')}")
        if q.get("adapter"):
            _safe_print(f"  adapter:  {q.get('adapter')} (无损 FLV 封装适配)")
        if status.get("quality_warning"):
            _safe_print(f"  warning:  {status.get('quality_warning')}")
        _safe_print(f"  output:   {status.get('output_dir')}")
        _safe_print(f"  started:  {status.get('recording_started_at')}")
        _safe_print(f"  status:   ./bin/ttlive status {job_id}")
        _safe_print(f"  stop:     ./bin/ttlive stop {job_id}")
        return
    if phase == "rate_limited":
        retry = status.get("resolve_after_stop") or {}
        wait = retry.get("retry_after")
        _safe_print(f"{CROSS} 未开录：直播信息接口返回 429（限流）。")
        if wait:
            _safe_print(f"  建议等待约 {wait} 秒后再试（Retry-After）。")
        else:
            _safe_print("  建议等待至少 10–15 分钟再试。")
        _safe_print("  已停止自动尝试；不会绕过限制，也不会自动录下一场。")
        return
    if phase == "offline":
        _safe_print(f"{CROSS} 未开录：主播当前不在直播。")
        return
    if phase in TERMINAL_PHASES:
        _safe_print(f"{CROSS} 未开录：{phase} — {status.get('stop_reason') or status.get('error') or 'unknown'}")
        log_tail = tail_text(paths.worker_log, 30)
        if log_tail:
            _safe_print("\nworker log (tail):")
            _safe_print(log_tail)
        return
    _safe_print(f"… worker still starting ({phase}). job={job_id}")
    _safe_print(f"  status: ./bin/ttlive status {job_id}")


def cmd_start(args: argparse.Namespace, *, on_create: Callable[[JobPaths], None] | None = None) -> int:
    settings = get_settings()
    try:
        target = normalize_live_url(args.url)
    except UrlError as exc:
        _safe_print(f"{CROSS} URL: {exc}")
        return 2

    fast = bool(getattr(args, "fast_start", False) or target.platform == "twitcasting")
    report = (check_start(settings.output_root, tiktok=target.platform == "tiktok") if fast else
              check_environment(settings.project_root, settings.output_root))
    if not report.ok:
        _safe_print(f"{CROSS} environment is not ready; run ./bin/ttlive setup")
        for check in report.checks:
            if not check.ok:
                _safe_print(f"  - {check.name}: {check.detail}")
        return 1

    free = disk_free_gib(settings.output_root)
    if free < settings.min_free_gib:
        _safe_print(
            f"{CROSS} 磁盘剩余 {free:.1f} GiB，低于启动阈值 {settings.min_free_gib:.1f} GiB。"
            " 请先清理空间；不会开始录制。"
        )
        return 1

    settings.output_root.mkdir(parents=True, exist_ok=True)
    settings.jobs_dir.mkdir(parents=True, exist_ok=True)
    settings.locks_dir.mkdir(parents=True, exist_ok=True)
    store = JobStore(settings.state_root)

    for status in store.all_statuses():
        same_author = channel_key(status.get("url", ""), str(status.get("author", ""))) == target.key
        if not same_author:
            continue
        old_paths = JobPaths.load(settings.state_root, status.get("job_id") or "")
        if status.get("output_dir"):
            old_paths.segments_dir = Path(status["output_dir"]) / "segments"
        worker_alive = pid_alive(status.get("pid")) and _worker_matches_or_unknown(status["pid"], old_paths)
        writer_alive = pid_alive(status.get("ffmpeg_pid")) and _is_segment_writer(status["ffmpeg_pid"], old_paths)
        if status.get("capture_finished_at") and not writer_alive:
            continue
        if status.get("phase") in ACTIVE_PHASES or worker_alive or writer_alive:
            _safe_print(f"{CROSS} 已有同一主播的活动任务：{status.get('job_id')} [{status.get('phase')}]")
            if writer_alive and not worker_alive:
                _safe_print(f"  worker 已退出但 ffmpeg 仍在写；先运行：./bin/ttlive recover {status.get('job_id')}")
            else:
                _safe_print(f"  先查看：./bin/ttlive status {status.get('job_id')}")
            return 2

    lock_path = settings.locks_dir / (target.key + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        holder = ""
        try:
            holder = os.read(lock_fd, 256).decode("utf-8", errors="replace").strip()
        except OSError:
            pass
        os.close(lock_fd)
        _safe_print(f"{CROSS} 同一主播已有任务在运行（lock: {lock_path.name} {holder}）。")
        return 2

    job_id = new_job_id(target.author)
    suffix = 1
    while (settings.jobs_dir / job_id).exists():
        suffix += 1
        job_id = f"{new_job_id(target.author)}_{suffix}"
    paths = JobPaths.create(settings.state_root, job_id)
    segment_seconds = int(args.segment_seconds if args.segment_seconds is not None else settings.segment_seconds)
    if segment_seconds < 0:
        os.close(lock_fd)
        _safe_print("分段秒数不能为负数；0 表示单文件录制。")
        return 2
    if segment_seconds:
        segment_seconds = max(2, segment_seconds)
    job = {
        "job_id": job_id,
        "url": target.url,
        "author": target.author,
        "fast_start": fast,
        "platform": target.platform,
        "expected_id": getattr(args, "expected_id", None),
        "created_at": now_iso(),
        "segment_seconds": segment_seconds,
        "recording_mode": "single" if segment_seconds == 0 else "segmented",
        "output_root": str(settings.output_root),
        "keep_mp4_only": bool(getattr(args, "keep_mp4_only", False)),
        "pid": None,
    }
    atomic_write_json(paths.job_json, job)
    atomic_write_json(
        paths.status_json,
        {
            "job_id": job_id,
            "phase": "starting",
            "created_at": job["created_at"],
            "url": target.url,
            "author": target.author,
            "pid": None,
            "segment_seconds": segment_seconds,
            "recording_mode": "single" if segment_seconds == 0 else "segmented",
            "anomalies": [],
            "mp4_files": [],
            "keep_mp4_only": job["keep_mp4_only"],
        },
    )
    os.ftruncate(lock_fd, 0)
    os.write(lock_fd, f"{job_id}\n".encode())
    os.fsync(lock_fd)

    env = os.environ.copy()
    env["TTLIVE_SEGMENT_SECONDS"] = str(segment_seconds)
    env["TTLIVE_CAPTURE_FD"] = str(lock_fd)
    env.setdefault("TTLIVE_STATE", str(settings.state_root))
    env.setdefault("TTLIVE_OUTPUT_ROOT", str(settings.output_root))
    log_handle = open(paths.worker_log, "ab", buffering=0)
    try:
        if on_create is not None:
            on_create(paths)
        proc = subprocess.Popen(
            [sys.executable, "-m", "ttlive", "_worker", str(paths.job_dir)],
            cwd=str(settings.project_root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
            pass_fds=(lock_fd,),
        )
    except OSError as exc:
        log_handle.close()
        os.close(lock_fd)
        status = _job_status(paths)
        status.update({"phase": "failed", "error": f"worker launch failed: {exc}", "finished_at": now_iso()})
        atomic_write_json(paths.status_json, status)
        _safe_print(f"{CROSS} 无法启动 worker：{exc}")
        return 1
    finally:
        try:
            log_handle.close()
        except OSError:
            pass

    paths.worker_pid.write_text(str(proc.pid), encoding="utf-8")
    status = _job_status(paths)
    status["pid"] = proc.pid
    atomic_write_json(paths.status_json, status)
    os.close(lock_fd)  # the worker inherited a duplicate and keeps the lock

    _safe_print(f"job {job_id} started (worker pid {proc.pid}); resolving/probing ...")
    if args.no_wait:
        _safe_print(f"  status: ./bin/ttlive status {job_id}")
        return 0
    status = _wait_for_start(paths, args.wait)
    _print_start_result(paths, status)
    return 0 if _start_confirmed(status) else 1


# --------------------------------------------------------------------------- status
def _relative_time(value: str | None) -> str:
    moment = parse_iso(value)
    if not moment:
        return "-"
    if moment.tzinfo is None:
        moment = moment.astimezone()
    delta = (now_iso_datetime() - moment).total_seconds()
    if delta < 3:
        return "刚刚"
    if delta < 60:
        return f"{int(delta)} 秒前"
    if delta < 3600:
        return f"{int(delta // 60)} 分钟前"
    return f"{int(delta // 3600)} 小时前"


def now_iso_datetime():
    import datetime as _dt

    return _dt.datetime.now().astimezone()


def _quality_line(q: dict[str, Any] | None) -> str:
    if not q:
        return "-"
    bits = [
        str(q.get("label") or "?"),
        f"{q.get('width')}x{q.get('height')}",
        f"{q.get('fps')}fps",
        str(q.get("codec") or ""),
    ]
    if q.get("bitrate_kbps"):
        bits.append(f"~{q['bitrate_kbps']}kbps")
    if q.get("audio_codec"):
        bits.append(f"audio={q['audio_codec']}")
    if q.get("adapter"):
        bits.append(f"adapter={q['adapter']}")
    return "  ".join(b for b in bits if b)


def _warn_if_stale(paths: JobPaths, status: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    phase = status.get("phase")
    pid = status.get("pid")
    ffmpeg_pid = status.get("ffmpeg_pid")
    if phase in ACTIVE_PHASES and pid and not pid_alive(pid):
        warnings.append("worker 进程已不在运行，但状态仍是活动状态。")
    if ffmpeg_pid and pid_alive(ffmpeg_pid):
        if phase in ACTIVE_PHASES and pid and not pid_alive(pid):
            warnings.append(f"ffmpeg 仍在写文件 (pid {ffmpeg_pid})；先运行 ./bin/ttlive recover {paths.job_id}。")
        elif phase in TERMINAL_PHASES:
            warnings.append(f"ffmpeg 进程仍在运行 (pid {ffmpeg_pid})；可能是残留写入进程。")
    return warnings


_STOP_REASONS = {
    "user": "用户请求本地停止；不代表主播下播",
    "low_disk": "低磁盘触发本地保护停止；不代表主播下播",
    "retry_exhausted": "本地重试预算耗尽；不代表主播下播",
    "eof": "媒体连接 EOF；不能据此断定整场直播已结束",
    "eof_then_resolve_429": "视频先 EOF，随后查询 429；不是 429 切断录像",
    "access_denied": "媒体访问被拒绝，本地停止",
    "live_id_changed": "直播 ID 改变；拒绝自动录下一场",
    "worker_killed": "本地 worker 被强制终止；尾段需检查",
    "worker_exited": "本地 worker 已退出；不能据此断定主播下播",
}


def _status_for_display(paths: JobPaths, status: dict[str, Any]) -> dict[str, Any]:
    data = copy.deepcopy(status)
    accounting = summarize_mp4s(data.get("mp4_files") or [])
    data.update(accounting)
    data["summary"] = {**(data.get("summary") or {}), **accounting}
    summary = data["summary"]
    for name in ("gaps", "overlaps"):
        for interval in summary.get(name) or []:
            interval.setdefault("estimated", True)
            interval.setdefault("basis", "file birth/mtime; not exact live media loss/overlap")
    summary["timeline_duration_semantics"] = "File birth/mtime estimate only; not unique media coverage."
    data["stop_reason_detail"] = _STOP_REASONS.get(data.get("stop_reason"), data.get("stop_reason") or "unknown")
    data.setdefault("recording_started_at_semantics", "worker-reported capture start; legacy workers may use file birth-time estimates")
    data.setdefault("recording_ended_at_semantics", "worker-reported capture end; legacy workers may report finalization time, not exact media end")
    data.setdefault("recorded_seconds_semantics", "Worker interval estimate; may include file-clock durations; not unique media coverage")
    data["last_write_at_worker_snapshot"] = data.get("last_write_at")
    data["last_write_source"] = "worker snapshot (not a source-media clock)"
    if data.get("output_dir"):
        try:
            mtimes = [path.stat().st_mtime for path in (Path(data["output_dir"]) / "segments").glob("a*.ts") if path.is_file()]
            if mtimes:
                data["last_write_at"] = dt.datetime.fromtimestamp(max(mtimes)).astimezone().isoformat(timespec="seconds")
                data["last_write_source"] = "current filesystem mtime query; not a source-media clock"
        except OSError as exc:
            data["last_write_query_error"] = str(exc)
    last_write = parse_iso(data.get("last_write_at"))
    if last_write is not None:
        if last_write.tzinfo is None:
            last_write = last_write.astimezone()
        data["last_write_age_seconds"] = round(max(0, (now_iso_datetime() - last_write).total_seconds()), 1)
    else:
        data["last_write_age_seconds"] = None
    output_value = data.get("output_dir")
    data["disk_free_gib_snapshot"] = data.get("disk_free_gib")
    data["disk_free_gib_snapshot_at"] = data.get("updated_at")
    data["disk_free_gib_current"] = None
    data["disk_free_gib_current_path"] = output_value
    data["disk_free_gib_current_source"] = "current query (output filesystem); not worker snapshot"
    if output_value:
        try:
            data["disk_free_gib_current"] = round(shutil.disk_usage(output_value).free / (1024 ** 3), 2)
            data["disk_free_gib_current_at"] = now_iso()
        except (OSError, ValueError, TypeError) as exc:
            data["disk_free_gib_current_error"] = str(exc)
    return data


def _accounting_line(data: dict[str, Any]) -> str:
    return (f"MP4: remux_attempts={data['remux_attempts']}  files={data['mp4_file_count']}  "
            f"ok={data['mp4_ok_count']}  failed_segments={data['mp4_failed_count']}  "
            f"container_duration={human_duration(data['mp4_total_duration'])} ({data['mp4_total_duration']}s)")


def _print_status_detail(paths: JobPaths, status: dict[str, Any], as_json: bool = False) -> None:
    status = _status_for_display(paths, status)
    if as_json:
        _print_json(status)
        return
    _safe_print(f"Job:       {status.get('job_id') or paths.job_id}")
    _safe_print(f"Phase:     {status.get('phase')}  ({status.get('stop_reason') or '—'})")
    _safe_print(f"Stop:      {status['stop_reason_detail']}")
    _safe_print(f"Live:      @{status.get('author')}  id={status.get('live_id')}  {status.get('title') or ''}".rstrip())
    _safe_print(f"Quality:   {_quality_line(status.get('quality') or {})}")
    _safe_print(f"Started:   {status.get('recording_started_at') or 'unknown (no capture-start evidence)'}")
    _safe_print(f"Ended:     {status.get('recording_ended_at') or 'unknown (not inferred from finalization/recovery time)'}")
    for key in ("recording_started_at_semantics", "recording_ended_at_semantics"):
        if status.get(key):
            _safe_print(f"Time basis:{status[key]}")
    _safe_print(f"Last write: {status.get('last_write_at') or '—'}  ({_relative_time(status.get('last_write_at'))}; age_seconds={status['last_write_age_seconds']}; {status['last_write_source']})")
    for label, key in (("Health", "health"), ("Last FFmpeg error", "last_ffmpeg_error"), ("Retry", "retry")):
        value = status.get(key, status.get('live_health') if key == 'health' else None)
        _safe_print(f"{label}: {json.dumps(_sanitize_data(value), ensure_ascii=False) if value is not None else 'unknown (legacy worker did not provide field)'}")
    _safe_print(f"Segments:  closed={status.get('completed_segments', 0)} current={status.get('current_segment') or '—'}; worker duration={status.get('recorded_seconds')}s (may include file-clock estimates; not unique coverage)")
    _safe_print(f"Disk free: {status['disk_free_gib_snapshot']} GiB (worker snapshot at {status['disk_free_gib_snapshot_at'] or 'unknown'})")
    _safe_print(f"           {status['disk_free_gib_current']} GiB (current query of output filesystem, at {status.get('disk_free_gib_current_at') or 'unavailable'})")
    _safe_print(f"Output:    {status.get('output_dir') or '—'}")
    _safe_print(_accounting_line(status))
    if status.get("products_processing"):
        _safe_print(f"Products:  {status['products_processing'].get('state')}")
    coverage = status.get("coverage") or {}
    if coverage:
        _safe_print(f"源片段通过 {coverage['passed']}/{coverage['total']}")
        for segment, reason in coverage.get("missing", {}).items():
            _safe_print(f"  待处理 {segment}: {reason}")
    if status.get("ts_cleanup"):
        cleanup = status["ts_cleanup"]
        _safe_print(f"TS cleanup: deleted={cleanup.get('deleted_count', 0)}  freed_bytes={cleanup.get('freed_bytes', 0)}  retained={cleanup.get('retained_count', 0)}")
    _safe_print(f"Duration:  {status['duration_semantics']} unique coverage={status['unique_coverage']}; 非去重内容/连续直播时长。")
    _safe_print(f"Files scope: {status['mp4_file_count_scope']}")
    for field, label in (("quality_warning", "Warning"), ("quality_switch_note", "Switch"), ("recovery_error", "Recovery error"), ("products_error", "Product error")):
        if status.get(field):
            _safe_print(f"{label}: {status[field]}")
    history = status.get("quality_history") or []
    if history:
        last = history[-1]
        _safe_print(f"History:   {last.get('from', {}).get('label')} -> {last.get('to', {}).get('label')} at {last.get('at')}")
    if status.get("resolve_after_stop"):
        extra = status["resolve_after_stop"]
        _safe_print(f"After media exit: 查询返回 {extra.get('code')} (status={extra.get('status')}, Retry-After={extra.get('retry_after')})")
        if status.get("stop_reason") == "eof_then_resolve_429":
            _safe_print("           视频连接先 EOF 结束；录像不是被 429 切断的。")
    for warning in _warn_if_stale(paths, status):
        _safe_print(f"⚠ {warning}")
    anomalies = status.get("anomalies") or []
    if anomalies:
        _safe_print("Anomalies:")
        for item in anomalies[-6:]:
            _safe_print(f"  - {item.get('at')} {item.get('message')}")
    for name in ("gaps", "overlaps"):
        intervals = status["summary"].get(name) or []
        if intervals:
            _safe_print(f"{name} (估算 / birth/mtime unless explicit source-media evidence; 非精确直播缺失/重复):")
            for interval in intervals:
                _safe_print(f"  - ~{interval.get('seconds')}s between {interval.get('after')} and {interval.get('before')} [{interval.get('basis')}]")
    if status.get("possibly_truncated_tail"):
        _safe_print("Note:      尾段可能是截断的（已标记 possibly_truncated）。")


def cmd_status(args: argparse.Namespace) -> int:
    settings = get_settings()
    store = JobStore(settings.state_root)
    if args.all or not args.job:
        statuses = store.all_statuses()
        if args.json and (args.all or len(statuses) != 1):
            _print_json([_status_for_display(store.paths(item["job_id"]), item) for item in statuses])
            return 0
        if not statuses:
            _safe_print("没有任务。")
            return 0
        if not args.all and len(statuses) == 1:
            status = statuses[0]
            _print_status_detail(store.paths(status["job_id"]), status, as_json=args.json)
            return 0
        for status in statuses:
            _safe_print(status_brief(status))
            _safe_print("  " + _accounting_line(_status_for_display(store.paths(status["job_id"]), status)))
            _safe_print("  Duration: validated container sum; unique coverage unknown, not continuous live duration.")
        return 0

    status = store.find(args.job)
    if not status:
        matches = store.find_many(args.job)
        if args.json:
            _print_json({"error": "ambiguous_job" if matches else "job_not_found", "query": args.job,
                         "matches": [_status_for_display(store.paths(item["job_id"]), item) for item in matches]})
            return 2
        if matches:
            _safe_print(f"匹配到多个任务，请用完整 job id：")
            for item in matches:
                _safe_print("  " + status_brief(item))
        else:
            _safe_print(f"找不到任务：{args.job}")
        return 2
    _print_status_detail(store.paths(status["job_id"]), status, as_json=args.json)
    return 0


# --------------------------------------------------------------------------- stop/recover
def _wait_terminal(paths: JobPaths, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    status = _job_status(paths)
    while time.monotonic() < deadline:
        status = _job_status(paths)
        if not pid_alive(status.get("pid")):
            return status
        time.sleep(0.5)
    return status


class RecoveryUnsafe(RuntimeError):
    pass


def find_processes(name: str, marker: str) -> list[int]:
    """Fail closed if the local process table cannot be inspected."""
    proc = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=10)
    if proc.returncode:
        raise RecoveryUnsafe("无法检查进程表，不能确认 writer 已停。")
    matches = []
    for line in proc.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) == 2 and name in fields[1] and marker in fields[1]:
            try:
                argv = shlex.split(fields[1])
                if argv and Path(argv[0]).name == name:
                    matches.append(int(fields[0]))
            except ValueError:
                raise RecoveryUnsafe("写入进程命令行有歧义，拒绝自动选择。")
    return matches


def _is_segment_writer(pid: int, paths: JobPaths) -> bool:
    try:
        argv = shlex.split(pid_cmdline(pid))
    except ValueError:
        return False
    if not argv or Path(argv[0]).name != "ffmpeg":
        return False
    segment_mode = any(argv[index:index + 2] == ["-f", "segment"] for index in range(len(argv) - 1))
    direct_mode = any(argv[index:index + 2] == ["-f", "mpegts"] for index in range(len(argv) - 1))
    if not segment_mode and not direct_mode and "-segment_list" not in argv:
        return False
    target = paths.segments_dir.resolve()
    # Only OUTPUT evidence authorizes signalling: an input TS in this job is insufficient.
    output = Path(argv[-1])
    if output.is_absolute() and output.parent.resolve() == target and output.suffix == ".ts":
        return True
    if "-segment_list" in argv:
        index = argv.index("-segment_list")
        if index + 1 < len(argv):
            listing = Path(argv[index + 1])
            return listing.is_absolute() and listing.parent.resolve() == target
    return False


def _job_writer_pids(paths: JobPaths, status: dict[str, Any]) -> list[int]:
    pids = set(find_processes("ffmpeg", str(paths.segments_dir)))
    tracked = status.get("ffmpeg_pid")
    if tracked and pid_alive(tracked):
        pids.add(tracked)
    writers = []
    for pid in sorted(pids):
        if not pid_alive(pid):
            continue
        if _is_segment_writer(pid, paths):
            writers.append(pid)
        elif (pid == tracked or not pid_cmdline(pid)
              or re.search(r"(?:-f\s+segment\b|-segment_list\b)", pid_cmdline(pid))):
            raise RecoveryUnsafe(f"ffmpeg pid {pid} 命令行不匹配或不可验证，拒绝发送信号/封装。")
        # Untracked remux/probe processes are not segment writers and are never signalled.
    if len(writers) > 1:
        raise RecoveryUnsafe(f"找到多个可能的 ffmpeg 写入进程 {writers}，拒绝自动选择。")
    return writers


def _stop_orphan_ffmpeg(paths: JobPaths, status: dict[str, Any]) -> bool:
    """True only after inspection proves no identified writer remains."""
    writers = _job_writer_pids(paths, status)
    if writers:
        pid = writers[0]
        marker = str(paths.segments_dir)
        _safe_print(f"停止残留 ffmpeg (pid {pid}) ...")
        for sig, timeout in ((signal.SIGINT, 20), (signal.SIGTERM, 8), (signal.SIGKILL, 3)):
            if not pid_alive(pid):
                break
            if not _is_segment_writer(pid, paths):
                raise RecoveryUnsafe("writer 身份已变化，拒绝继续发送信号。")
            if not signal_pid(pid, sig, marker=marker) and pid_alive(pid):
                raise RecoveryUnsafe("无法向已确认的 writer 发送信号，拒绝封装。")
            if wait_pid_gone(pid, timeout):
                break
        if pid_alive(pid):
            raise RecoveryUnsafe("写入进程仍在运行，拒绝封装可能仍在写入的文件。")
    if _job_writer_pids(paths, status):
        raise RecoveryUnsafe("仍发现 writer，拒绝封装。")
    return True


def _source_signature(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {"size_bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "device": stat.st_dev, "inode": stat.st_ino}


def _recovery_inventory(paths: JobPaths, status: dict[str, Any]) -> tuple[list[SegmentRow], list[tuple[Path, bool]]]:
    rows = {}
    for csv_path in sorted(paths.segments_dir.glob("a*.csv")):
        for row in parse_segment_csv(csv_path, csv_path.stem, paths.segments_dir):
            if row.path.resolve().parent != paths.segments_dir.resolve():
                raise RecoveryUnsafe("CSV 指向片段目录之外，拒绝恢复。")
            rows[row.filename] = row
    successful = {item.get("segment") for item in status.get("mp4_files") or [] if qualified_mp4s([item])}
    previous = status.get("recovery_attempts") or {}
    pending = []
    for path in sorted(paths.segments_dir.glob("a*.ts")):
        if path.resolve().parent != paths.segments_dir.resolve():
            raise RecoveryUnsafe("片段链接指向目录之外，拒绝恢复。")
        if path.name in successful:
            continue
        signature = _source_signature(path)
        if previous.get(path.name) == signature:
            continue
        # A second remux of an unchanged, discontinuous timeline cannot
        # restore missing packets. Keep its first diagnostic MP4 and original.
        if any(item.get("timeline_failed") and item.get("segment") == path.name
               and item.get("source_signature") == signature and Path(item.get("output") or "").is_file()
               for item in status.get("mp4_files") or []):
            continue
        # Legacy tolerant failures already attempted this unchanged stopped tail.
        legacy_tail_failure = any(item.get("segment") == path.name and item.get("possibly_truncated")
                                  and not item.get("ok") for item in status.get("mp4_files") or [])
        if path.name not in previous and path.name not in rows and legacy_tail_failure:
            continue
        pending.append((path, path.name not in rows))
    return list(rows.values()), pending


def _needs_recovery(paths: JobPaths, status: dict[str, Any]) -> bool:
    if not status.get("output_dir"):
        return False
    paths.segments_dir = Path(status["output_dir"]) / "segments"
    if not paths.segments_dir.is_dir():
        return False
    try:
        return bool(_job_writer_pids(paths, status) or _recovery_inventory(paths, status)[1])
    except (OSError, subprocess.SubprocessError, RecoveryUnsafe):
        return True  # Unknown writer state must go through the explicit fail-closed gate.


def recover_job(paths: JobPaths, status: dict[str, Any]) -> dict[str, Any]:
    """Recover a stopped local job. Callers must explicitly select the job."""
    status = copy.deepcopy(status)
    status.pop("recovery_error", None)
    try:
        with open(paths.job_dir / ".recover.lock", "a+") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RecoveryUnsafe("已有恢复操作在运行，拒绝并发封装。")
            saved = read_json(paths.status_json, default={}) or {}
            # A caller may have waited for another recovery with a stale snapshot.
            if saved.get("recovered_at") and (
                len(saved.get("mp4_files") or []) > len(status.get("mp4_files") or [])
                or saved.get("recovery_attempts") != status.get("recovery_attempts")
            ):
                status = saved
            status = _recover_stopped_job(paths, status)
        # Reuse the same per-job lock after recovery releases it. This keeps
        # naming/cleanup outside the remux and recovery state machine.
        from .products import ProductUnsafe, postprocess_job
        try:
            status = postprocess_job(paths)
        except (ProductUnsafe, RecoveryUnsafe, OSError, subprocess.SubprocessError) as exc:
            status = read_json(paths.status_json, default={}) or status
            status["products_error"] = _safe_text(str(exc))
            atomic_write_json(paths.status_json, status)
        return status
    except (OSError, subprocess.SubprocessError, RecoveryUnsafe) as exc:
        status["recovery_error"] = _safe_text(str(exc))
        _safe_print(f"{CROSS} {status['recovery_error']}")
        return status


def _recover_stopped_job(paths: JobPaths, status: dict[str, Any]) -> dict[str, Any]:
    worker_pid = None
    if paths.worker_pid.is_file():
        try:
            worker_pid = int(paths.worker_pid.read_text().strip())
        except ValueError:
            raise RecoveryUnsafe("worker.pid 无法解释，拒绝恢复。")
    if any(pid_alive(pid) and _worker_matches_or_unknown(pid, paths) for pid in (status.get("pid"), worker_pid)):
        raise RecoveryUnsafe(f"worker 仍在运行；请先 ./bin/ttlive stop {paths.job_id}")
    if not status.get("output_dir"):
        raise RecoveryUnsafe("状态里没有 output_dir，无法恢复。")
    output_dir = Path(status["output_dir"])
    paths.segments_dir, paths.mp4_dir = output_dir / "segments", output_dir / "mp4"
    if not output_dir.is_dir() or not paths.segments_dir.is_dir() or not paths.mp4_dir.is_dir():
        raise RecoveryUnsafe(f"输出/片段/成品目录不存在：{output_dir}")
    _stop_orphan_ffmpeg(paths, status)
    rows, pending = _recovery_inventory(paths, status)
    records = copy.deepcopy(status.get("mp4_files") or [])
    accounting = summarize_mp4s(records)
    # Media no-op: do not launch a thread, re-probe, append attempts, or change recovery time.
    if not pending:
        status.update(accounting)
        status.update(ffmpeg_pid=None, current_segment=None)
        if status.get("phase") not in TERMINAL_PHASES:
            status["phase"] = "recovered"
            status["stop_reason"] = status.get("stop_reason") or (
                "user" if status.get("requested_stop_reason") == "user" else "worker_exited")
        manifest = read_json(output_dir / "manifest.json", default={}) or {}
        manifest.update(read_json(paths.manifest_json, default={}) or {})
        status["summary"] = {**(manifest.get("summary") or {}), **(status.get("summary") or {}), **accounting}
        status["summary"]["timeline_duration_semantics"] = "File birth/mtime estimate only; not unique media coverage."
        for name in ("gaps", "overlaps"):
            for interval in status["summary"].get(name) or []:
                interval.setdefault("estimated", True)
                interval.setdefault("basis", "file birth/mtime; not exact live media loss/overlap")
        manifest.update(accounting)
        manifest["summary"] = status["summary"]
        manifest["mp4_files"] = records
        manifest.update(phase=status.get("phase"), stop_reason=status.get("stop_reason"),
                        current_segment=None, ffmpeg_pid=None)
        # Reconcile old counters without pretending a new remux happened.
        for path, payload in ((paths.manifest_json, manifest), (output_dir / "manifest.json", manifest),
                              (paths.status_json, status)):
            if read_json(path, default={}) != payload:
                atomic_write_json(path, payload)
        _safe_print("没有新的待处理片段；未重复封装（历史失败仍保留）。")
        return status
    existing = [remux_result_from_dict(item) for item in records]
    remuxer = Remuxer(paths, lambda result: None, threading.Event(), existing=existing)
    signatures = dict(status.get("recovery_attempts") or {})
    known = {row.filename: row for row in rows}
    row_metadata = {row.filename: "segment CSV media interval" for row in rows}
    old_manifest = read_json(paths.manifest_json, default={}) or read_json(output_dir / "manifest.json", default={}) or {}
    for item in old_manifest.get("segments") or []:
        name = item.get("filename")
        if not name or name in known or Path(name).name != name:
            continue
        source = paths.segments_dir / name
        cleanup_entry = (old_manifest.get("ts_cleanup") or {}).get("entries", {}).get(name, {})
        if source.is_file() or cleanup_entry.get("state") in ("deleted", "deleting"):
            known[name] = SegmentRow(str(item.get("attempt") or name.split("_", 1)[0]), name, source,
                                     float(item.get("start") or 0), float(item.get("end") or 0),
                                     item.get("birth_time"), item.get("mtime"))
            row_metadata[name] = item.get("duration_basis") or "previous source interval (possibly estimated)"
    queue_entries = []
    for path, tolerant in pending:
        signature = _source_signature(path)
        row = None if tolerant else known.get(path.name)
        if row is None:
            stat = path.stat()
            birth = getattr(stat, "st_birthtime", None)
            info = probe_media(path)
            try:
                duration = float((info.get("format") or {}).get("duration") or 0)
            except (TypeError, ValueError):
                duration = 0
            basis = "ffprobe container duration (possibly truncated tail)"
            if not math.isfinite(duration) or duration <= 0:
                duration = max(0, stat.st_mtime - birth) if birth else 0
                basis = "file birth/mtime estimate; not exact live media duration"
            row = SegmentRow(path.stem.split("_", 1)[0], path.name, path, 0, duration, birth, stat.st_mtime)
            known[path.name] = row
            row_metadata[path.name] = basis
        queue_entries.append((row, tolerant, signature))
    # A changed source or newly appeared writer invalidates the stopped-writer snapshot.
    if _job_writer_pids(paths, status):
        raise RecoveryUnsafe("封装前发现 writer，拒绝恢复。")
    if any(_source_signature(row.path) != signature for row, _, signature in queue_entries):
        raise RecoveryUnsafe("片段在检查期间发生变化，不能确认 writer 已停。")
    remuxer.start()
    queued = 0
    try:
        for row, tolerant, signature in queue_entries:
            if remuxer.enqueue(row, tolerant=tolerant):
                signatures[row.filename] = signature
                queued += 1
        remuxer.drain(timeout=300)
    finally:
        remuxer.stop()
    new_records = [result.as_dict() for result in remuxer.results[len(existing):]]
    if len(new_records) != queued:
        raise RecoveryUnsafe("封装未全部完成，拒绝报告恢复成功；保留原始文件。")
    records.extend(new_records)  # Never discard or reinterpret historic failed attempts.
    accounting = summarize_mp4s(records)
    truncated = bool(status.get("possibly_truncated_tail") or any(tolerant for _, tolerant, _ in queue_entries))
    manifest = read_json(paths.manifest_json, default={}) or read_json(output_dir / "manifest.json", default={}) or {}
    summary = {**(manifest.get("summary") or {}), **(status.get("summary") or {}), **accounting,
               "segments": len(known), "possibly_truncated_tail": truncated,
               "timeline_duration_semantics": "File birth/mtime estimate only; not unique media coverage."}
    for name in ("gaps", "overlaps"):
        for interval in summary.get(name) or []:
            interval.setdefault("estimated", True)
            interval.setdefault("basis", "file birth/mtime; not exact live media loss/overlap")
    recovery = {"at": now_iso(), "queued": queued, "new_results": new_records,
                "possibly_truncated": truncated, "source_signatures": signatures}
    status.update(accounting)
    status.update(phase="recovered", recovered_at=recovery["at"], updated_at=now_iso(),
                  mp4_files=records, summary=summary, possibly_truncated_tail=truncated,
                  ffmpeg_pid=None, current_segment=None, recovered_segments=queued,
                  recovery_attempts=signatures, completed_segments=len(known))
    # Recovering is post-processing, not evidence the live ran until recovered_at.
    status["recorded_seconds"] = round(sum(row.duration for row in known.values()), 3)
    status["recorded_human"] = human_duration(status["recorded_seconds"])
    status["recorded_seconds_semantics"] = "Sum of source intervals; tails may use file-clock estimates; not unique coverage."
    manifest.update({key: value for key, value in status.items() if key not in ("pid", "recovery_error")})
    manifest["recovery"] = recovery
    previous_segments = {item.get("filename"): item for item in manifest.get("segments") or []}
    previous_segments.update({row.filename: {"attempt": row.attempt, "filename": row.filename,
                             "start": row.start, "end": row.end, "duration": row.duration,
                             "birth_time": row.birth, "mtime": row.mtime,
                             "duration_basis": row_metadata.get(row.filename, "source interval")}
                             for row in known.values()})
    manifest["segments"] = list(previous_segments.values())
    atomic_write_json(paths.manifest_json, manifest)
    atomic_write_json(output_dir / "manifest.json", manifest)
    atomic_write_json(paths.status_json, status)
    atomic_write_json(paths.job_dir / "recovery.json", recovery)
    return status


def _worker_matches(pid: int, paths: JobPaths) -> bool:
    try:
        argv = shlex.split(pid_cmdline(pid))
        index = argv.index("_worker")
        return index + 1 < len(argv) and Path(argv[index + 1]).resolve() == paths.job_dir.resolve()
    except (ValueError, OSError):
        return False


def _worker_matches_or_unknown(pid: int, paths: JobPaths) -> bool:
    return not pid_cmdline(pid) or _worker_matches(pid, paths)


def cmd_stop(args: argparse.Namespace) -> int:
    settings = get_settings()
    store = JobStore(settings.state_root)
    status = store.find(args.job)
    if not status:
        matches = store.find_many(args.job)
        if matches:
            _safe_print("匹配到多个任务，请用完整 job id：")
            for item in matches:
                _safe_print("  " + status_brief(item))
        else:
            _safe_print(f"找不到任务：{args.job}")
        return 2
    paths = store.paths(status["job_id"])
    pid = status.get("pid")
    phase = status.get("phase")

    if not pid_alive(pid):
        if phase in TERMINAL_PHASES and not _needs_recovery(paths, status):
            _safe_print(f"任务已结束（{phase}），没有待恢复的尾段。")
            _print_status_detail(paths, status)
            return 0
        _safe_print("worker 不在运行；检查残留写入进程并恢复尾段 ...")
        status = recover_job(paths, status)
        _print_status_detail(paths, status)
        return 1 if status.get("recovery_error") else 0

    if not _worker_matches(pid, paths):
        _safe_print(f"{CROSS} worker pid {pid} 命令行不匹配 {paths.job_dir}；拒绝停止、发送信号或恢复。")
        return 1
    if status.get("capture_finished_at") or (status.get("products_processing") or {}).get("state") == "running":
        _safe_print("录制已停止，正在完整解码校验与 TS 清理；等待整理结束。")
        status = _wait_terminal(paths, args.timeout)
        _print_status_detail(paths, status)
        return 1 if status.get("products_error") else 0
    requested_at = now_iso()
    status.update(stop_requested_at=requested_at, requested_stop_reason="user", phase="stopping", updated_at=requested_at)
    atomic_write_json(paths.status_json, status)
    _safe_print(f"请求停止 {paths.job_id}（只停止这个任务）...")
    paths.stop_flag.write_text(requested_at + "\n", encoding="utf-8")
    # Wake verification/probing/retry waits now; STOP alone is not a wakeup mechanism.
    sent = signal_pid(pid, signal.SIGTERM, marker=str(paths.job_dir))
    if not sent and pid_alive(pid):
        _safe_print(f"{CROSS} 无法向已校验 worker pid {pid} 发送停止信号；拒绝恢复，未确认停止。")
        return 1
    status = _wait_terminal(paths, args.timeout)
    if pid_alive(status.get("pid")) and (status.get("capture_finished_at") or (status.get("products_processing") or {}).get("state") == "running"):
        _safe_print("录制已停止，完整解码校验和 TS 清理仍在进行；不会强制中断整理。")
        _safe_print(f"  status: ./bin/ttlive status {paths.job_id}")
        return 0
    if pid_alive(status.get("pid")):
        if not _worker_matches(status["pid"], paths):
            _safe_print(f"{CROSS} worker PID 身份改变；拒绝继续发信号或恢复。")
            return 1
        _safe_print("worker 未在等待时间内退出；再次发送 SIGTERM ...")
        if not signal_pid(status["pid"], signal.SIGTERM, marker=str(paths.job_dir)) and pid_alive(status["pid"]):
            _safe_print(f"{CROSS} 停止信号失败；拒绝恢复。")
            return 1
        status = _wait_terminal(paths, 15)
    if pid_alive(status.get("pid")):
        if not _worker_matches(status["pid"], paths):
            _safe_print(f"{CROSS} worker PID 身份改变；拒绝发送 SIGKILL 或恢复。")
            return 1
        _safe_print("worker 仍未退出；发送 SIGKILL（仅该 PID）...")
        signal_pid(status["pid"], signal.SIGKILL, marker=str(paths.job_dir))
        if not wait_pid_gone(status["pid"], 5) or pid_alive(status["pid"]):
            _safe_print(f"{CROSS} worker 仍在运行，拒绝恢复。")
            return 1
        status = _job_status(paths)
        status["phase"] = "crashed"
        status["stop_reason"] = "worker_killed"
        atomic_write_json(paths.status_json, status)

    if _needs_recovery(paths, status) or status.get("phase") not in TERMINAL_PHASES:
        status = recover_job(paths, status)

    status = _status_for_display(paths, status)
    _print_status_detail(paths, status)

    # Explicitly list deliverables and gaps.
    mp4s = status.get("mp4_files") or []
    ok_mp4s = qualified_mp4s(mp4s)
    _safe_print(f"\nRemux history (effective validated container total {human_duration(status.get('mp4_total_duration') or 0)}; not unique coverage):")
    if mp4s:
        for item in mp4s:
            state = ("effective ok" if any(item is good for good in ok_mp4s) else
                     "historic ok / superseded or missing" if item.get("ok") else
                     f"FAILED attempt: {item.get('error', '')[:120]}")
            _safe_print(
                f"  [{state}] {item.get('output')}  "
                f"{human_duration(item.get('duration'))}  sha256={item.get('sha256', '')[:16]}..."
            )
        if len(ok_mp4s) != len(mp4s):
            _safe_print(f"  effective products={len(ok_mp4s)}, historic remux attempts={len(mp4s)}")
    else:
        _safe_print("  (no completed MP4)")
    gaps = (status.get("summary") or {}).get("gaps") or []
    if gaps:
        _safe_print("Estimated gaps (birth/mtime 估算；非精确直播缺失):")
        for gap in gaps:
            _safe_print(f"  {gap.get('seconds')}s between {gap.get('after')} and {gap.get('before')}")
    overlaps = (status.get("summary") or {}).get("overlaps") or []
    if overlaps:
        _safe_print("Estimated overlaps (birth/mtime 估算；不证明内容重复):")
        for overlap in overlaps:
            _safe_print(f"  {overlap.get('seconds')}s between {overlap.get('after')} and {overlap.get('before')}")
    _safe_print(
        "\nNote: this is a recording starting from the moment recording began; "
        "the earlier part of the live stream was not captured."
    )
    return 1 if status.get("recovery_error") else 0


def cmd_recover(args: argparse.Namespace) -> int:
    settings = get_settings()
    store = JobStore(settings.state_root)
    status = store.find(args.job)
    if not status:
        _safe_print(f"找不到任务：{args.job}")
        return 2
    paths = store.paths(status["job_id"])
    if pid_alive(status.get("pid")):
        _safe_print(f"{CROSS} worker 仍在运行；请先 ./bin/ttlive stop {paths.job_id}")
        return 1
    status = recover_job(paths, status)
    _print_status_detail(paths, status)
    return 1 if status.get("recovery_error") else 0


def cmd_organize(args: argparse.Namespace) -> int:
    from .products import postprocess_job
    store = JobStore(get_settings().state_root)
    status = store.find(args.job)
    if not status:
        _safe_print("找不到唯一任务，请使用完整 job id。")
        return 2
    result = postprocess_job(store.paths(status["job_id"]), migrate=True,
                             keep_mp4_only=args.keep_mp4_only, dry_run=not args.apply)
    if not args.apply:
        _print_json(result.get("product_plan") or {"message": "没有产物目录"})
        _safe_print("以上为预览；添加 --apply 执行。TS 仅在显式选择 --keep-mp4-only 时进行验证清理。")
    else:
        _print_status_detail(store.paths(status["job_id"]), result)
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    settings = get_settings()
    store = JobStore(settings.state_root)
    status = store.find(args.job)
    if not status:
        _safe_print(f"找不到任务：{args.job}")
        return 2
    paths = store.paths(status["job_id"])
    _safe_print(f"== worker.log ==")
    _safe_print(tail_text(paths.worker_log, args.tail))
    _safe_print(f"\n== events.jsonl ==")
    _safe_print(tail_text(paths.events_jsonl, args.tail))
    if args.ffmpeg:
        for log_path in sorted(paths.job_dir.glob("ffmpeg_*.log")):
            _safe_print(f"\n== {log_path.name} ==")
            _safe_print(tail_text(log_path, args.tail))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    settings = get_settings()
    store = JobStore(settings.state_root)
    statuses = store.all_statuses()
    if not statuses:
        _safe_print("没有任务。")
        return 0
    for status in statuses:
        _safe_print(status_brief(status))
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    """按需盯一场：等到 --at，轮询开播，开播即调 start，然后跟随到结束。"""
    if args.detach:
        return _spawn_watch_detached(args)

    from .watch import run_watch

    return run_watch(
        args.url,
        at=args.at,
        poll=args.poll,
        max_wait_hours=args.max_wait,
        notify=args.notify,
        retries=args.retry,
        keep_mp4_only=args.keep_mp4_only,
        repeat=args.repeat, fast_start=args.fast_start,
    )


def _spawn_watch_detached(args: argparse.Namespace) -> int:
    """后台常驻靠 start_new_session；不注册 LaunchAgent、不进 cron。"""
    settings = get_settings()
    log_dir = settings.logs_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = log_dir / f"watch_{stamp}.log"

    command = [
        sys.executable, "-m", "ttlive", "watch", args.url,
        "--poll", str(args.poll),
        "--max-wait", str(args.max_wait),
        "--retry", str(args.retry),
        "--notify", args.notify,
    ]
    if args.fast_start:
        command.append("--fast-start")
    if args.repeat:
        command.append("--repeat")
    if args.at:
        command += ["--at", args.at]
    if args.keep_mp4_only:
        command.append("--keep-mp4-only")

    with open(log_path, "ab") as handle:
        proc = subprocess.Popen(
            command,
            stdout=handle, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True, cwd=str(settings.project_root),
        )
    _safe_print(f"后台监控已启动 pid={proc.pid}")
    _safe_print(f"日志: {log_path}")
    _safe_print(f"停止监控: kill {proc.pid}   （只停监控，不影响已经开始录制的 job）")
    return 0


# --------------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ttlive", description="Local TikTok LIVE / TwitCasting recorder")
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="check/install dependencies and prepare directories")
    p_setup.add_argument("--check", action="store_true", help="check only, do not install")
    p_setup.set_defaults(func=cmd_setup)

    p_start = sub.add_parser("start", help="start recording a currently-running TikTok or TwitCasting LIVE")
    p_start.add_argument("url", help="TikTok LIVE or TwitCasting URL")
    p_start.add_argument("--fast-start", action="store_true", help="record first, verify the actual output")
    p_start.add_argument("--segment-seconds", type=int, default=None, help="0: one continuous file (default); positive: explicitly enable timed segments")
    p_start.add_argument("--expected-id", help=argparse.SUPPRESS)
    p_start.add_argument("--wait", type=float, default=80.0, help="seconds to wait for recording confirmation")
    p_start.add_argument("--no-wait", action="store_true", help="return immediately after launching worker")
    p_start.add_argument("--keep-mp4-only", action="store_true", help="after recording, delete only TS whose matching MP4 passes full validation; retain failed/uncertain sources")
    p_start.set_defaults(func=cmd_start)

    p_status = sub.add_parser("status", help="show job status")
    p_status.add_argument("job", nargs="?", help="job id, live id or @author")
    p_status.add_argument("--all", action="store_true", help="list all jobs")
    p_status.add_argument("--json", action="store_true", help="sanitized JSON with recomputed accounting")
    p_status.set_defaults(func=cmd_status)

    p_stop = sub.add_parser("stop", help="stop one job and finalize its last segment")
    p_stop.add_argument("job", help="job id, live id or @author")
    p_stop.add_argument("--timeout", type=float, default=90.0)
    p_stop.set_defaults(func=cmd_stop)

    p_recover = sub.add_parser("recover", help="stop an orphan writer and remux unprocessed tail segments")
    p_recover.add_argument("job")
    p_recover.set_defaults(func=cmd_recover)

    p_organize = sub.add_parser("organize", help="preview or apply product layout migration for one stopped job")
    p_organize.add_argument("job")
    p_organize.add_argument("--apply", action="store_true", help="apply the previewed layout")
    p_organize.add_argument("--keep-mp4-only", action="store_true", help="also verify and clean eligible TS; otherwise keep all TS")
    p_organize.set_defaults(func=cmd_organize)

    p_logs = sub.add_parser("logs", help="show job logs")
    p_logs.add_argument("job")
    p_logs.add_argument("--tail", type=int, default=80)
    p_logs.add_argument("--ffmpeg", action="store_true", help="include ffmpeg logs")
    p_logs.set_defaults(func=cmd_logs)

    p_list = sub.add_parser("list", help="list jobs")
    p_list.set_defaults(func=cmd_list)

    p_watch = sub.add_parser("watch", help="wait for a scheduled LIVE to start, then record it")
    p_watch.add_argument("url")
    p_watch.add_argument("--fast-start", action="store_true", help="verify the actual writer without upfront tier probes")
    p_watch.add_argument("--repeat", action="store_true", help="record new broadcasts within one finite monitoring window")
    p_watch.add_argument("--at", help="start watching at HH:MM or ISO time (default: now)")
    p_watch.add_argument("--poll", type=float, default=60.0, help="seconds between liveness checks")
    p_watch.add_argument("--max-wait", type=float, default=6.0, help="hours to wait for the stream to start")
    p_watch.add_argument("--retry", type=int, default=6, help="start attempts once the stream is live")
    p_watch.add_argument("--notify", default="telegram",
                         help="comma-separated hermes send targets, or 'none'")
    p_watch.add_argument("--detach", action="store_true", help="run in background, survive terminal exit")
    p_watch.add_argument("--keep-mp4-only", action="store_true", help="pass the opt-in post-recording TS cleanup policy to start")
    p_watch.set_defaults(func=cmd_watch)

    p_worker = sub.add_parser("_worker")
    p_worker.add_argument("job_dir")
    p_worker.set_defaults(func=cmd_worker)
    return parser


def cmd_worker(args: argparse.Namespace) -> int:
    settings = get_settings()
    job_dir = Path(args.job_dir).resolve()
    job_id = job_dir.name
    paths = JobPaths.load(settings.state_root, job_id)
    job = read_json(paths.job_json, default={}) or {}
    url = job.get("url")
    if not url:
        _safe_print(f"job.json missing url: {paths.job_json}", file=sys.stderr)
        return 1
    from .worker import Worker

    worker = Worker(paths, str(url), settings)
    raw_fd = os.environ.pop("TTLIVE_CAPTURE_FD", "")
    if raw_fd.isdigit():
        fd = int(raw_fd)
        # Never close an unrelated inherited descriptor.
        lock = settings.locks_dir / (channel_key(url, job["author"]) + ".lock")
        if fd > 2 and os.path.samestat(os.fstat(fd), lock.stat()) and os.pread(fd, 512, 0) == f"{job_id}\n".encode():
            worker.capture_fd = fd
    return worker.run()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        _safe_print("\ninterrupted")
        return 130
    except Exception as exc:
        _safe_print(f"{CROSS} {exc.__class__.__name__}: {sanitize_text(str(exc))}", file=sys.stderr)
        return 1
