"""按需短时监控：等到指定时间 → 轮询开播 → 自动开录 → 跟随到结束。

刻意不做的事（和已停用的 ttlive-watcher 划清界限）：
- 不做常驻 daemon、不存监控名单、不装 LaunchAgent、不挂 cron；
- 不归档、不改名、不动录制核心；
- 一次只盯一个目标，默认只录一场；显式指定 repeat 才在原窗口内继续等下一场。
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import get_settings
from .state import JobPaths, TERMINAL_PHASES
from .urls import normalize_live_url
from .util import pid_alive

LIVE_API = (
    "https://www.tiktok.com/api-live/user/room/"
    "?aid=1988&app_name=tiktok_web&device_platform=web_pc"
    "&uniqueId={handle}&sourceType=54"
)
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)

EXIT_OK = 0
EXIT_TIMEOUT = 2          # 窗口内没等到开播
EXIT_START_FAILED = 3     # 开播了但没起来
EXIT_INTERRUPTED = 130


def log(message: str) -> None:
    stamp = dt.datetime.now().strftime("%H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


def valid_id(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return ""
    text = str(value).strip()
    return text if text not in ("0", "None", "null") and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", text) else ""


def query_live(handle: str, timeout: float = 20.0) -> dict[str, Any]:
    """只有 status == 2 才是真在播。

    离线时 liveRoom 里的 startTime / title / streamData 全是上一场的残留值，
    拿它们判断会误报开播。
    """
    request = urllib.request.Request(
        LIVE_API.format(handle=handle),
        headers={"User-Agent": UA, "Referer": "https://www.tiktok.com/"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        from .resolve import _retry_after_from_headers
        return {"live": False, "status": None, "room_id": "", "error": f"HTTP {exc.code}",
                "http_status": exc.code, "retry_after": _retry_after_from_headers(exc.headers)}
    except (
        urllib.error.URLError,
        json.JSONDecodeError,
        TimeoutError,
        OSError,
        http.client.HTTPException,   # IncompleteRead / RemoteDisconnected
        ValueError,
    ) as exc:
        return {"live": False, "status": None, "room_id": "", "error": f"{type(exc).__name__}: {exc}"}

    if not isinstance(payload, dict):
        return {"live": False, "error": "invalid_room_response"}
    data = payload.get("data") or {}
    if not isinstance(data, dict) or not data:
        return {"live": False, "status": None, "room_id": "", "error": payload.get("message") or "no_data"}

    room = data.get("liveRoom")
    if not isinstance(room, dict):
        return {"live": False, "error": "invalid_live_room"}
    try:
        status_int: int | None = int(room.get("status"))
    except (TypeError, ValueError):
        status_int = None

    stream_id = valid_id(room.get("streamId"))
    room_id = stream_id or valid_id(room.get("roomId"))
    if room_id in ("0", "None"):
        room_id = ""
    return {
        "live": status_int == 2,
        "status": status_int,
        "room_id": room_id,
        "stream_id": stream_id,
        "title": str(room.get("title") or "")[:80],
        "error": None,
    }


def parse_start_at(value: str | None) -> float | None:
    """把 `20:00` / `20:00:00` / ISO 时间转成时间戳。

    已经过去的时刻按「现在就开始」处理：用户明确提了要录，不该静默等到明天。
    """
    if not value:
        return None
    now = dt.datetime.now()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            moment = dt.datetime.strptime(value, fmt).time()
        except ValueError:
            continue
        target = dt.datetime.combine(now.date(), moment)
        if target < now - dt.timedelta(seconds=30):
            log(f"--at {value} 已经过去，立即开始监控")
            return now.timestamp()
        return target.timestamp()
    try:
        return dt.datetime.fromisoformat(value).timestamp()
    except ValueError as exc:
        raise ValueError(f"看不懂的时间格式: {value}（用 HH:MM 或 ISO，如 20:00 / 2026-11-07T20:00）") from exc


def send_notify(text: str, targets: str) -> bool:
    """`targets` 是逗号分隔的 hermes send 目标；失败不影响录制。"""
    if not targets or targets.strip().lower() == "none":
        return False
    ok = False
    for target in [t.strip() for t in targets.split(",") if t.strip()]:
        try:
            done = subprocess.run(
                ["hermes", "send", "-t", target, text],
                capture_output=True, text=True, timeout=40,
            )
            if done.returncode == 0:
                ok = True
            else:
                log(f"通知 {target} 失败: {(done.stderr or done.stdout or '').strip()[:120]}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            log(f"通知 {target} 异常: {exc}")
    return ok


class Watch:
    def __init__(
        self,
        url: str,
        *,
        poll: float = 60.0,
        max_wait_hours: float = 6.0,
        start_at: float | None = None,
        notify: str = "telegram",
        retries: int = 6,
        retry_delay: float = 30.0,
        keep_mp4_only: bool = False,
        repeat: bool = False,
        fast_start: bool = False,
    ) -> None:
        self.settings = get_settings()
        target = normalize_live_url(url)
        self.twitcasting = target.platform == "twitcasting"
        self.movie_id = target.movie_id
        if repeat and target.movie_id:
            raise ValueError("连续监控请使用频道主页，不能指定单场 movie 链接")
        if repeat and not 0.05 <= max_wait_hours <= 72:
            raise ValueError("连续监控时长需为 0.05–72 小时")
        self.repeat = repeat
        self.completed_ids: set[str] = set()
        self.fast_start = fast_start
        self.url = target.url
        self.author = target.author
        self.poll = max(15.0, float(poll))
        self.max_wait_hours = max(0.05, float(max_wait_hours))
        self.start_at = start_at
        self.notify = notify
        self.retries = max(1, int(retries))
        self.retry_delay = max(1.0, min(30.0, float(retry_delay)))
        self.expected_id = ""
        self.last_job = ""
        self.interruptions = 0
        self.last_problem = ""
        self.launch_error = ""
        self.keep_mp4_only = keep_mp4_only

    # ------------------------------------------------------------------ 运行

    def _user_stopped(self) -> bool:
        return bool(self.last_job and (self.settings.jobs_dir / self.last_job / "STOP").exists())

    def _fail(self, message: str) -> int:
        log(message)
        send_notify(message, self.notify)
        return EXIT_START_FAILED

    def _next_broadcast(self, live_id: str, reason: str, interrupted: bool) -> None:
        self.completed_ids.add(live_id)
        self.expected_id = ""
        if interrupted:
            self.interruptions += 1
            self.last_problem = f"场次 {live_id} 异常结束（{reason}）"
        log((self.last_problem or "本场结束") + "，继续等待下一场")

    def run(self) -> int:
        log(f"目标 @{self.author}")
        if self.start_at is not None:
            delay = self.start_at - time.time()
            if delay > 0:
                log(f"将在 {dt.datetime.fromtimestamp(self.start_at):%H:%M:%S} 开始监控（还有 {delay / 60:.0f} 分钟）")
                if not self._sleep_until(self.start_at):
                    return EXIT_INTERRUPTED

        # Reuse one wait window even if the public API announces status=2
        # before the authenticated resolver can obtain a real stream/live ID.
        deadline = time.monotonic() + self.max_wait_hours * 3600
        failures = 0
        while True:
            info = self._wait_for_live(deadline=deadline)
            if info is None:
                restricted = getattr(self, "_wait_failure", None)
                if not restricted and self.completed_ids:
                    if self.interruptions:
                        return self._fail(f"监控窗口结束，{self.interruptions} 场异常。{self.last_problem}")
                    log(f"监控窗口结束，共录制 {len(self.completed_ids)} 场。")
                    return EXIT_OK
                if restricted:
                    message = restricted.get("message") or (
                        f"@{self.author}: 监控接口 HTTP {restricted['http_status']}，已停止自动尝试。")
                    if restricted.get("retry_after") is not None:
                        message += f" Retry-After={restricted['retry_after']} 秒。"
                    code = EXIT_START_FAILED
                else:
                    message = f"@{self.author}: {self.max_wait_hours:g} 小时监控窗口已结束，未确认开录。"
                    code = EXIT_TIMEOUT
                message += f"\n直播间: {self.url}"
                log(message)
                send_notify(message, self.notify)
                return code

            if self._user_stopped():
                log("已手动停止，不再启动新任务")
                return EXIT_OK
            announced_id = valid_id(info.get("stream_id"))
            if self.expected_id and announced_id and self.expected_id != announced_id:
                if not self.repeat:
                    return self._fail(f"原场次 {self.expected_id} 已结束，取消重试，未录制其他场次。")
                self._next_broadcast(self.expected_id, "启动期间换场", True)
                failures = 0
            self.expected_id = self.expected_id or announced_id
            if time.monotonic() >= deadline:
                return EXIT_TIMEOUT
            self.launch_error = ""
            job_id = self._start_recording()
            if self.launch_error:
                return self._fail(self.launch_error)
            status: dict[str, Any] = {}
            if job_id:
                self.last_job = job_id
                log(f"任务已创建 job={job_id}，等待画面、声音和持续写入验证；Ctrl-C 不会停止录制")
                status = self._follow(job_id)
                if self._user_stopped():
                    if (status.get("single_file") or {}).get("state") in ("partial", "failed") or status.get("products_error"):
                        return self._fail("已手动停止，录制文件需要检查，原始片段已保留。")
                    log("已手动停止录制，监控结束")
                    return EXIT_OK
                reason = status.get("stop_reason") or ""
                live_id = valid_id(status.get("live_id")) or self.expected_id
                self.expected_id = self.expected_id or live_id
                recorded = bool(status.get("recording_started_at"))
                if recorded:
                    summary = self._summary(status)
                    log(summary)
                    send_notify(summary, self.notify)
                    natural = reason in ("offline", "live_id_changed", "eof")
                    if (self.repeat and live_id and (natural or reason == "retry_exhausted")
                            and status.get("phase") not in ("crashed", "rate_limited", "failed")
                            and time.monotonic() < deadline):
                        self._next_broadcast(live_id, reason, not natural)
                        failures = 0
                        continue
                    if (status.get("phase") in ("failed", "crashed", "rate_limited")
                            or reason not in ("", "user", "not_found", "offline", "live_id_changed", "eof")
                            or status.get("products_error")
                            or (status.get("single_file") or {}).get("state") in ("failed", "partial")):
                        return self._fail(f"录制异常结束（{reason or status.get('phase')}），请检查已保存的片段。")
                    return EXIT_OK

                if reason == "live_id_changed" and self.repeat and live_id:
                    self._next_broadcast(live_id, reason, True)
                    failures = 0
                    continue
                if (status.get("phase") in ("rate_limited", "crashed") or reason.startswith("rate_limited")
                        or reason in ("access_denied", "not_found", "unsupported", "live_id_changed", "cookie_file",
                                      "user", "worker_signal", "low_disk", "writer_still_active",
                                      "worker_exception", "worker_lost", "orphan_writer", "no_compatible_stream")):
                    return self._fail(self._summary(status))
                if status.get("phase") == "offline" or reason in ("live_id_missing", "stream_unavailable"):
                    log("直播流或真实 live ID 尚未就绪，回到原监控窗口继续等待")
                    time.sleep(min(self.poll, max(0.0, deadline - time.monotonic())))
                    continue

            failures += 1
            if failures >= self.retries:
                if self.repeat and self.expected_id and time.monotonic() < deadline:
                    self._next_broadcast(self.expected_id, "启动重试耗尽", True)
                    failures = 0
                    continue
                return self._fail(f"@{self.author} 连续 {failures} 次启动失败，已停止尝试。")
            delay = min((2, 5, 10, 15, 30)[min(failures-1, 4)], self.retry_delay,
                        max(0.0, deadline - time.monotonic()))
            log(f"第 {failures} 次启动验证失败，{delay:.0f} 秒后在原监控窗口重试")
            time.sleep(delay)

    def _sleep_until(self, target: float) -> bool:
        while True:
            remaining = target - time.time()
            if remaining <= 0:
                return True
            time.sleep(min(remaining, 30.0))

    # ------------------------------------------------------------------ 等开播

    def _wait_for_live(self, *, deadline: float | None = None) -> dict[str, Any] | None:
        if deadline is None:
            deadline = time.monotonic() + self.max_wait_hours * 3600
        self._wait_failure = None
        announced = False
        offline_count = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # When the App has a saved login, use the same domain-scoped
            # session and stream identity as the recorder, not an anonymous poll.
            cookie = os.environ.get("TTLIVE_COOKIE_FILE")
            if self.twitcasting or self.settings.mock_api or (cookie and Path(cookie).expanduser().is_file()):
                from .resolve import resolve, ResolveError
                try:
                    room = resolve(self.url, self.settings, deadline=min(deadline, time.monotonic() + 20))
                    info = {"live": True, "room_id": room.live_id, "stream_id": room.live_id, "title": room.title}
                except ResolveError as exc:
                    offline_count = offline_count + 1 if exc.code == "offline" else 0
                    if self.movie_id and offline_count >= 2:
                        self._wait_failure = {"message": "指定场次连续两次确认离线，已结束监控。"}
                        return None
                    if exc.code in ("live_id_changed", "cookie_file", "unsupported", "access_denied", "rate_limited"):
                        log(exc.message)
                        self._wait_failure = {"message": exc.message, "retry_after": exc.retry_after}
                        return None
                    info = {"live": False, "error": exc.code, "http_status": exc.status, "retry_after": exc.retry_after}
            else:
                info = query_live(self.author, timeout=min(20.0, remaining))
            if info.get("http_status") in (401, 403, 429):
                self._wait_failure = info
                return None
            if time.monotonic() >= deadline:
                break
            live_id = valid_id(info.get("stream_id"))
            if info.get("live") and not (self.completed_ids and (
                    not live_id or live_id in self.completed_ids)):
                log(f"开播: live_id={info.get('room_id') or '?'} {info.get('title') or ''}".rstrip())
                return info
            if not announced:
                detail = "等待新的直播 ID" if self.completed_ids else (info.get("error") or f"status={info.get('status')}")
                label = "接口暂不可用" if info.get("error") and info["error"] != "offline" else "等待开播"
                log(f"{label}（{detail}），每 {self.poll:.0f} 秒查一次")
                announced = True
            time.sleep(min(self.poll, max(0.0, deadline - time.monotonic())))
        return None

    # ------------------------------------------------------------------ 启动

    def _start_recording(self) -> str | None:
        command = [sys.executable, "-m", "ttlive", "start", self.url, "--no-wait"]
        if getattr(self, "fast_start", False):
            command.append("--fast-start")
        if getattr(self, "expected_id", "") not in ("", "0", "None"):
            command.extend(["--expected-id", self.expected_id])
        if getattr(self, "keep_mp4_only", False):
            command.append("--keep-mp4-only")
        try:
            done = subprocess.run(
                command, capture_output=True, text=True, timeout=240,
                cwd=str(self.settings.project_root),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log(f"启动命令异常: {exc}")
            return None
        blob = f"{done.stdout or ''}\n{done.stderr or ''}"
        match = re.search(r"job\s+(\S+)\s+started", blob)
        if done.returncode != 0 or not match:
            if any(token in blob for token in ("磁盘剩余", "environment is not ready", "已有", "已取消监控")):
                self.launch_error = "启动受阻，已停止监控。" + blob.strip()[:240]
            tail = blob.strip().splitlines()[-3:]
            log("启动失败: " + " / ".join(line.strip()[:100] for line in tail))
            return None
        return match.group(1)

    # ------------------------------------------------------------------ 跟随

    def _follow(self, job_id: str) -> dict[str, Any]:
        from .cli import _worker_matches, _job_writer_pids, RecoveryUnsafe
        paths = JobPaths.load(self.settings.jobs_dir.parent, job_id)
        status_path = self.settings.jobs_dir / job_id / "status.json"
        last_phase: str | None = None
        gone_since: float | None = None
        announced = False
        while True:
            try:
                status = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                status = {}

            phase = status.get("phase")
            pid = status.get("pid")
            alive = pid_alive(pid) and _worker_matches(pid, paths)
            if self.repeat and status.get("capture_finished_at") and status.get("stop_reason") in (
                    "offline", "live_id_changed", "eof", "retry_exhausted"):
                return status

            if phase != last_phase:
                extra = f"  已录 {status['recorded_human']}" if status.get("recorded_human") else ""
                log(f"阶段 → {phase or '未知'}{extra}")
                last_phase = phase

            if (not announced and phase == "recording" and alive
                    and status.get("recording_started_at")
                    and (status.get("quality") or {}).get("audio_codec")):
                health = status.get("health", status.get("live_health"))
                healthy = health is None or health is True or health in ("healthy", "ok", "recording")
                if isinstance(health, dict):
                    healthy = (health.get("ok") is True or health.get("status", health.get("state")) in ("healthy", "ok"))
                    healthy = healthy and not any(health.get(key) is False for key in
                        ("audio_ok", "audio_present", "has_audio", "video_ok", "decode_ok",
                         "writer_alive", "ffmpeg_alive", "media_advancing", "growing"))
                if healthy:
                    log(f"已验证开录 job={job_id}；本进程只跟随，Ctrl-C 不会停止录制")
                    send_notify(f"@{self.author} 已开播，开始录制\njob: {job_id}", self.notify)
                    announced = True

            if phase in TERMINAL_PHASES and not alive:
                return status
            if not alive:
                if status.get("output_dir"):
                    paths.segments_dir = Path(status["output_dir"]) / "segments"
                    try:
                        writing = bool(_job_writer_pids(paths, status))
                    except (OSError, RecoveryUnsafe, subprocess.SubprocessError):
                        writing = True
                    if writing:
                        return {**status, "phase": "crashed", "stop_reason": "orphan_writer"}
                if gone_since is None:
                    gone_since = time.monotonic()
                elif time.monotonic() - gone_since >= 6:
                    log("录制进程已退出且未正常收尾，保留现有文件")
                    return {**status, "phase": "crashed", "stop_reason": "worker_lost"}
            else:
                gone_since = None
            time.sleep(min(self.poll, 1 if self.repeat else 3))

    # ------------------------------------------------------------------ 汇报

    def _summary(self, status: dict[str, Any]) -> str:
        if status.get("phase") == "finalizing":
            return f"@{self.author} 采集结束（{status.get('stop_reason')}），正在后台封装和校验。"
        quality = status.get("quality") or {}
        lines = [
            f"{'录制结束' if status.get('recording_started_at') else '未确认开录'}: @{self.author}",
            f"阶段: {status.get('phase') or '未知'}"
            + (f"  原因: {status['stop_reason']}" if status.get("stop_reason") else ""),
            f"画质: {quality.get('label') or '?'} {quality.get('resolution') or ''}".rstrip(),
            f"时长: {status.get('recorded_human') or '?'}",
            f"成品: {status.get('mp4_ok_count') or 0} 个 MP4",
            f"目录: {status.get('output_dir') or '?'}",
        ]
        coverage = status.get("coverage") or {}
        if coverage:
            lines.append(f"源片段通过 {coverage['passed']}/{coverage['total']}")
            if coverage.get("missing"):
                lines.append("待修复：" + "、".join(coverage["missing"]))
        return "\n".join(lines)


def run_watch(
    url: str,
    *,
    at: str | None = None,
    poll: float = 60.0,
    max_wait_hours: float = 6.0,
    notify: str = "telegram",
    retries: int = 6,
    keep_mp4_only: bool = False,
    repeat: bool = False,
    fast_start: bool = False,
) -> int:
    try:
        watch = Watch(
            url,
            poll=poll,
            max_wait_hours=max_wait_hours,
            start_at=parse_start_at(at),
            notify=notify,
            retries=retries,
            keep_mp4_only=keep_mp4_only, repeat=repeat, fast_start=fast_start,
        )
    except ValueError as exc:
        log(f"参数错误: {exc}")
        return 2
    return watch.run()
