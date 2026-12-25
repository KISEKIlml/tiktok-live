"""Desktop boundary around the unchanged ttlive CLI/worker.

No server, daemon, or start-at-login component. Each invocation does one thing.
Only jobs with our ownership marker in our private state tree can be stopped.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import fcntl
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid

APP_ID = "org.example.ttlive.recorder"
HOME = Path(os.environ.get("TTLIVE_DESKTOP_HOME") or
            Path.home() / "Library/Application Support/TikTok LIVE Recorder").expanduser().resolve()
STATE = HOME / "var"
WATCHES = STATE / "desktop/watches"
ID_PATTERN = re.compile(r"[A-Za-z0-9_.-]+\Z")


def native_argv(pid: int | None) -> list[str]:
    """Read argument boundaries on macOS; ps flattens paths containing spaces.

    The recorder's existing strict PID checks consume shlex-safe command lines.
    KERN_PROCARGS2 constants are from the macOS SDK's sys/sysctl.h.
    Nothing from this buffer (which can also contain environment data) is logged.
    """
    if not pid or sys.platform != "darwin":
        return []
    import ctypes
    import struct
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, int(pid))
    buffer = ctypes.create_string_buffer(1024 * 1024)
    length = ctypes.c_size_t(len(buffer))
    if libc.sysctl(mib, 3, buffer, ctypes.byref(length), None, 0) != 0:
        return []
    raw = buffer.raw[:length.value]
    if len(raw) < 5:
        return []
    argc = struct.unpack_from("i", raw)[0]
    if not 0 < argc < 8192:
        return []
    try:
        position = raw.index(b"\0", 4) + 1
        while raw[position] == 0:
            position += 1
        return [os.fsdecode(part) for part in raw[position:].split(b"\0", argc)[:argc]]
    except (ValueError, IndexError):
        return []


def prepare_runtime() -> None:
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.umask(0o077)
    os.environ["TTLIVE_STATE"] = str(STATE)
    os.environ["TTLIVE_SEGMENT_SECONDS"] = "0"
    os.environ.setdefault("TTLIVE_RETRY_WINDOW", "600")
    os.environ.setdefault("TTLIVE_RETRY_MAX_ATTEMPTS", "24")
    # The app and its detached children use the login explicitly saved in
    # Settings. A missing file means anonymous access until the user signs in.
    os.environ.setdefault("TTLIVE_COOKIE_FILE", str(HOME / "secrets/cookies.txt"))
    os.environ.setdefault("TTLIVE_OUTPUT_ROOT", str(Path.home() / "Movies/TikTok-LIVE"))
    os.environ["PYTHONUNBUFFERED"] = "1"
    if getattr(sys, "frozen", False):
        media = Path(sys._MEIPASS) / "media/bin"
        os.environ["PATH"] = str(media) + ":/usr/bin:/bin:/usr/sbin:/sbin"
        # The independent worker must survive its short-lived launcher.
        os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    import ttlive.config as config
    original = config.get_settings

    def desktop_settings():
        return dataclasses.replace(original(), project_root=HOME, venv_python=Path(sys.executable))

    config.get_settings = desktop_settings
    import ttlive.util as util
    original_pid_cmdline = util.pid_cmdline
    util.pid_cmdline = lambda pid: shlex.join(native_argv(pid)) or original_pid_cmdline(pid)



def load(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save(path: Path, value: dict) -> None:
    from ttlive.util import atomic_write_json
    atomic_write_json(path, value)


def safe(value) -> str:
    from ttlive.cli import _safe_text
    return _safe_text(str(value or ""))


def emit(value: dict) -> None:
    print(json.dumps(value, ensure_ascii=False), flush=True)


def process_table() -> dict[int, str]:
    result = subprocess.run(["/bin/ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=10)
    table = {}
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            pid = int(parts[0])
            table[pid] = (shlex.join(native_argv(pid)) or parts[1]) if "_worker" in parts[1] or "_watch" in parts[1] else parts[1]
    return table


def worker_matches(command: str, path: Path) -> bool:
    try:
        argv = shlex.split(command)
        index = argv.index("_worker")
        return Path(argv[index + 1]).resolve() == path.resolve()
    except (ValueError, IndexError, OSError):
        return False


def owned(path: Path) -> bool:
    return (path.parent.resolve() == (STATE / "jobs").resolve()
            and load(path / "desktop-owner.json").get("app_id") == APP_ID)


def job_path(identifier: str) -> Path:
    if not ID_PATTERN.fullmatch(identifier):
        raise ValueError("任务 ID 无效")
    path = STATE / "jobs" / identifier
    if path.resolve().parent != (STATE / "jobs").resolve() or not owned(path):
        raise ValueError("这不是本 App 创建的任务，拒绝停止或接管")
    return path


def external_jobs(table: dict[int, str]) -> list[tuple[Path, dict]]:
    found = []
    for pid, command in table.items():
        if "_worker" not in command:
            continue
        try:
            argv = shlex.split(command)
            index = argv.index("_worker")
            path = Path(argv[index + 1]).resolve()
        except (ValueError, IndexError, OSError):
            continue
        if path.parent == (STATE / "jobs").resolve():
            continue
        status = load(path / "status.json")
        if status.get("pid") == pid and worker_matches(command, path):
            found.append((path, status))
    return found


def writing_history(path: Path, status: dict) -> tuple[list[dict], int]:
    from ttlive.util import parse_iso
    start = parse_iso(status.get("recording_started_at"))
    if not start:
        return [], 0
    end = parse_iso(status.get("recording_ended_at"))
    end_time = end.timestamp() if end else time.time()
    last = start.timestamp()
    writing = True
    spans = []
    recoveries = 0
    try:
        with (path / "events.jsonl").open(encoding="utf-8") as events:
            for line in events:
                try:
                    event = json.loads(line)
                except ValueError:  # A new JSON line may still be in flight.
                    continue
                kind = event.get("event")
                if kind not in {"recording_started", "retry_success", "ffmpeg_exit", "retry_start"}:
                    continue
                stamp = parse_iso(event.get("at"))
                if not stamp or stamp.timestamp() < start.timestamp():
                    continue
                if kind == "retry_success":
                    recoveries += 1
                next_writing = kind in {"recording_started", "retry_success"}
                if next_writing != writing:
                    edge = min(end_time, max(last, stamp.timestamp()))
                    if edge > last:
                        spans.append({"writing": writing, "seconds": edge - last})
                    last, writing = edge, next_writing
    except OSError:
        return [], 0
    if end_time > last:
        spans.append({"writing": writing, "seconds": end_time - last})
    return spans, recoveries


def job_summary(path: Path, status: dict, table: dict[int, str], external: bool = False) -> dict:
    from ttlive.accounting import source_coverage
    quality = status.get("quality") or {}
    health = status.get("health") or {}
    alive = worker_matches(table.get(status.get("pid"), ""), path)
    output = str(status.get("output_dir") or "")
    writer = table.get(status.get("ffmpeg_pid"), "")
    writer_alive = bool(output and "ffmpeg" in writer and str(Path(output) / "segments") in writer)
    phase = status.get("phase") or "unknown"
    from ttlive.state import TERMINAL_PHASES
    stale = phase not in TERMINAL_PHASES and not alive and not writer_alive
    source_bytes = total_bytes = 0
    if output:
        for folder in (Path(output) / "segments", Path(output) / "mp4"):
            try:
                size = sum(p.stat().st_size for p in folder.iterdir() if p.is_file())
                total_bytes += size
                if folder.name == "segments":
                    source_bytes = size
            except OSError:
                pass
    reason = status.get("stop_reason") or ""
    problem = {
        "retry_exhausted": "重连已耗尽", "eof_then_resolve_429": "断流后请求受限",
        "access_denied": "访问被拒绝", "low_disk": "磁盘空间不足", "worker_signal": "进程被中断",
        "worker_exception": "录制进程异常", "writer_still_active": "写入进程未退出",
    }.get(reason, "请求受限" if reason.startswith("rate_limited") else "")
    if not problem and status.get("track_warning"):
        problem = "音视频时间轴异常"
    details = [problem, status.get("track_warning"), status.get("quality_warning"), status.get("error"), reason]
    if phase == "probing" and status.get("fast_start"):
        phase = "verifying" if source_bytes else "connecting"
        details.insert(0, f"{status.get('selected_candidate')} · 正在验证画面、声音与写入进度")
    if phase == "reconnecting":
        retry = status.get("retry") or {}
        stage = {
            "backoff": "等待下一轮",
            "resolving": "刷新直播地址", "confirming_offline": "复核是否下播",
            "connecting": f"验证 {retry.get('candidate') or '当前档'} 的音视频写入",
        }.get(retry.get("stage"), "检查直播状态")
        attempt, limit = retry.get("attempt"), retry.get("max_attempts")
        details.insert(0, f"重连 {attempt}/{limit} · {stage}" if attempt and limit else f"重连中 · {stage}")
    single = status.get("single_file") or {}
    details.append(single.get("error") or single.get("reason"))
    details.append(status.get("products_error"))
    if stale:
        details.insert(0, "写入进程已退出，可对本 App 任务执行停止与收尾")
    health_value = health.get("state", health.get("status", "")) if isinstance(health, dict) else str(health)
    coverage = {"total": 0, "passed": 0, "missing": {}}
    if output and phase in TERMINAL_PHASES:
        manifest = {} if status.get("coverage") else load(path / "manifest.json")
        coverage = source_coverage(status, manifest, Path(output) / "segments")
    timeline, reconnects = writing_history(path, status) if alive or writer_alive else ([], 0)
    return {
        "id": str(status.get("job_id") or path.name), "author": safe(status.get("author")),
        "channel": channel_url(status), "title": safe(status.get("title")), "phase": phase, "external": external,
        "owned": not external and owned(path), "active": alive or writer_alive,
        "canStop": not external and owned(path) and (writer_alive or stale or (alive and phase not in TERMINAL_PHASES and not status.get("capture_finished_at"))),
        "seconds": float(status.get("recorded_seconds") or 0), "bytes": total_bytes,
        "quality": safe(" · ".join(str(v) for v in [quality.get("label"), quality.get("resolution"),
                         (f"{quality['fps']:g} fps" if quality.get("fps") else None),
                         quality.get("codec"), quality.get("audio_codec")] if v)),
        "bitrate": float(quality.get("bitrate_kbps") or 0),
        "problem": safe(problem), "health": safe(health_value), "startedAt": safe(status.get("recording_started_at")),
        "lastWriteAt": safe(status.get("last_write_at")), "output": output,
        "message": safe("；".join(str(v) for v in details if v)),
        "mp4Count": int(status.get("mp4_ok_count") or 0),
        "resolution": str(quality.get("resolution") or ""), "fps": float(quality.get("fps") or 0),
        "sourceBytes": source_bytes, "timeline": timeline, "reconnects": reconnects,
        "passed": coverage["passed"], "expected": coverage["total"],
        "missing": {safe(name): safe(reason)[:240] for name, reason in coverage["missing"].items()},
        "productState": single.get("state") or "", "fullDecode": bool(single.get("full_decode")),
        "processing": (status.get("products_processing") or {}).get("state") or "",
        "createdAt": safe(status.get("created_at")),
    }


def watch_matches(command: str, identifier: str) -> bool:
    try:
        argv = shlex.split(command)
        index = argv.index("_watch")
        return argv[index - 1] == "desktop" and argv[index + 1] == identifier
    except (ValueError, IndexError):
        return False


def channel_url(status: dict) -> str:
    from ttlive.urls import normalize_live_url
    try:
        url = str(status.get("url") or "")
        if not url.startswith(("https://www.tiktok.com/@", "https://twitcasting.tv/")):
            return ""
        return normalize_live_url(url).url.split("/movie/")[0]
    except ValueError:
        return ""


def snapshot() -> dict:
    import shutil
    table = process_table()
    jobs = []
    for path in (STATE / "jobs").glob("*"):
        status = load(path / "status.json")
        if status and owned(path):
            jobs.append(job_summary(path, status, table))
    jobs.sort(key=lambda j: j["createdAt"], reverse=True)
    jobs.extend(job_summary(path, status, table, True) for path, status in external_jobs(table))
    watches = []
    for path in WATCHES.glob("*/watch.json"):
        value = load(path)
        if value.get("app_id") != APP_ID:
            continue
        value["active"] = watch_matches(table.get(watch_pid(path.parent, value), ""), path.parent.name)
        if not value["active"] and value.get("state") in ("waiting", "following", "retrying", "waiting_after_error"):
            value["state"] = "interrupted"
        # Never return arbitrary raw log lines or browser credentials.
        watches.append({**{k: value.get(k) for k in ("id", "author", "at", "hours", "state", "active", "createdAt", "message")},
                        "channel": channel_url(value), "repeatMode": bool(value.get("repeat")),
                        "poll": value.get("poll") or 60})
    watches.sort(key=lambda w: w.get("createdAt") or "", reverse=True)
    output = Path(os.environ["TTLIVE_OUTPUT_ROOT"]).expanduser()
    output.mkdir(parents=True, exist_ok=True)
    cookie = Path(os.environ.get("TTLIVE_COOKIE_FILE") or HOME / "secrets/cookies.txt").expanduser()
    version = "development"
    if getattr(sys, "frozen", False):
        plist = Path(sys.executable).resolve().parents[2] / "Info.plist"
        if plist.is_file():
            with plist.open("rb") as file:
                version = plistlib.load(file).get("CFBundleShortVersionString", version)
    return {"ok": True, "jobs": jobs, "watches": watches, "freeGiB": shutil.disk_usage(output).free / 2**30,
            "outputRoot": str(output), "stateRoot": str(STATE), "cookiePath": str(cookie),
            "cookieExists": cookie.is_file(), "version": version}


@contextlib.contextmanager
def author_start_lock(author: str):
    # normalize_live_url has validated the platform and username. Direct starts and
    # watch registrations use the same case-insensitive reservation.
    path = STATE / "desktop/locks" / (author.lower() + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock


def duplicate_guard(author: str, table: dict[int, str]) -> None:
    from ttlive.urls import channel_key
    for path, status in external_jobs(table):
        if channel_key(status.get("url"), str(status.get("author", ""))) == author:
            raise ValueError(f"@{author} 已有从其他入口启动的录制，本 App 不会重复开录或接管它")
    for path in WATCHES.glob("*/watch.json"):
        value = load(path)
        if (channel_key(value.get("url"), value.get("author", "")) == author
                and value.get("id") != os.environ.get("TTLIVE_DESKTOP_WATCH_ID")
                and watch_matches(table.get(watch_pid(path.parent, value), ""), path.parent.name)):
            raise ValueError(f"@{author} 已有本 App 的开播监控，请先取消该监控")


def install_start_boundary() -> None:
    import ttlive.cli as cli
    original = cli.cmd_start

    def guarded_start(args):
        from ttlive.urls import normalize_live_url
        from ttlive.util import now_iso
        target = normalize_live_url(args.url)
        with author_start_lock(target.key):
            duplicate_guard(target.key, process_table())
            monitor = os.environ.get("TTLIVE_DESKTOP_WATCH_ID")
            if monitor and (WATCHES / monitor / "CANCEL").exists():
                raise ValueError("已取消监控，不再启动新任务")
            def mark_owner(paths):
                save(paths.job_dir / "desktop-owner.json", {"app_id": APP_ID, "created_at": now_iso(), "watch_id": monitor})
            args.url = target.url
            return original(args, on_create=mark_owner)

    cli.cmd_start = guarded_start


def run_cli(arguments: list[str]) -> int:
    from ttlive.cli import main
    return main(arguments)


def captured_cli(arguments: list[str]) -> dict:
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
        code = run_cli(arguments)
    output = safe(stream.getvalue()).strip()
    return {"ok": code == 0, "message": output[-6000:], "code": code}


def start_watch(args) -> dict:
    from ttlive.urls import normalize_live_url, channel_key
    from ttlive.watch import parse_start_at
    from ttlive.util import now_iso
    from ttlive.state import ACTIVE_PHASES
    target = normalize_live_url(args.url)
    if args.repeat and target.movie_id:
        raise ValueError("连续监控请使用频道主页，不能指定单场 movie 链接")
    parse_start_at(args.at)  # Validate before detaching.
    with author_start_lock(target.key) as lock:
        table = process_table()
        duplicate_guard(target.key, table)
        for path in (STATE / "jobs").glob("*/status.json"):
            status = load(path)
            if not status.get("capture_finished_at") and channel_key(status.get("url"), str(status.get("author") or "")) == target.key and (
                status.get("phase") in ACTIVE_PHASES or worker_matches(table.get(status.get("pid"), ""), path.parent)
            ):
                raise ValueError("这个主播已有本 App 的录制任务，请查看对应任务。")
        identifier = uuid.uuid4().hex
        folder = WATCHES / identifier
        folder.mkdir(parents=True)
        value = {"app_id": APP_ID, "id": identifier, "url": target.url, "author": target.author,
                 "repeat": args.repeat, "fast_start": not args.full_probe,
                 "at": args.at or "立即", "hours": args.hours, "poll": args.poll,
                 "keep_mp4_only": args.keep_mp4_only, "state": "waiting", "createdAt": now_iso(), "message": "等待开播"}
        save(folder / "watch.json", value)
        try:
            with (folder / "watch.log").open("ab", buffering=0) as log:
                fd = lock.fileno()
                proc = subprocess.Popen([sys.executable, "desktop", "_watch", identifier, "--registration-fd", str(fd)],
                                        cwd=HOME, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                        start_new_session=True, pass_fds=(fd,))
        except OSError:
            save(folder / "watch.json", {**value, "state": "failed", "message": "未能启动监控进程。"})
            raise
        (folder / "watch.pid").write_text(str(proc.pid), encoding="ascii")
    # PID has its own file so the parent cannot overwrite the child's evolving state.
    mode = "连续监控" if args.repeat else "单场监控"
    return {"ok": True, "message": f"已创建 @{target.author} 的{mode}，监控窗口 {args.hours:g} 小时", "id": identifier, "pid": proc.pid}


def run_watch(identifier: str, registration_fd: int | None = None) -> int:
    if not ID_PATTERN.fullmatch(identifier):
        raise ValueError("监控 ID 无效")
    path = WATCHES / identifier / "watch.json"
    value = load(path)
    if value.get("app_id") != APP_ID:
        raise ValueError("监控归属不匹配")
    value["pid"] = os.getpid()
    save(path, value)
    # Both launchers can now discover this exact watcher, even if the parent
    # died before writing watch.pid. Release before the watch can launch a job.
    if registration_fd is not None:
        os.close(registration_fd)
    os.environ["TTLIVE_DESKTOP_WATCH_ID"] = identifier
    import ttlive.watch as watch
    # Reuse its finite monitoring/verification/retry behavior; sanitize the display boundary.
    def desktop_log(message):
        text = safe(message)
        print(text, flush=True)
        value["message"] = text[-500:]
        if text.startswith(("任务已创建", "已验证开录")):
            value["state"] = "following"
        elif text.startswith("第 ") and "启动验证失败" in text:
            value["state"] = "retrying"
        elif text.startswith(("等待开播", "接口暂不可用", "直播流或真实")) or text.endswith("继续等待下一场"):
            if text.endswith("继续等待下一场") and "异常结束" in text:
                value["problem"] = text
            value["state"] = "waiting_after_error" if value.get("problem") else "waiting"
            if value.get("problem") and value["problem"] != text:
                value["message"] = value["problem"] + "。" + text
        save(path, value)

    watch.log = desktop_log
    original_start = watch.Watch._start_recording
    cancel_path = path.parent / "CANCEL"

    def desktop_start(instance):
        if cancel_path.exists():
            raise KeyboardInterrupt
        # Let a launcher finish recording ownership before honouring cancellation.
        # Python's subprocess.run would otherwise kill that launcher on Ctrl-C.
        previous = signal.signal(signal.SIGINT, lambda *_: cancel_path.touch(mode=0o600))
        try:
            result = original_start(instance)
        finally:
            signal.signal(signal.SIGINT, previous)
        if cancel_path.exists():
            raise KeyboardInterrupt
        return result

    watch.Watch._start_recording = desktop_start
    try:
        if cancel_path.exists():
            raise KeyboardInterrupt
        code = watch.run_watch(value["url"], at=None if value["at"] == "立即" else value["at"],
                               poll=value["poll"], max_wait_hours=value["hours"], notify="none",
                               keep_mp4_only=value["keep_mp4_only"], repeat=value.get("repeat", False),
                               fast_start=value.get("fast_start", True))
        value["state"] = {0: "completed", 2: "timeout", 130: "cancelled"}.get(code, "failed")
        if code == 130:
            value["message"] = "已取消等候，已创建的录制任务保持独立运行"
        elif code == 0 and value.get("problem"):
            value.update(state="interrupted", message=value["problem"] + "。监控已结束。")
        elif not value.get("message"):
            value["message"] = "监控结束" if code == 0 else "监控异常，请查看任务详情"
    except KeyboardInterrupt:
        code = 130
        value.update(state="cancelled", message="已取消等候；已创建的录制任务保持独立运行")
    except Exception as exc:
        code = 1
        value.update(state="failed", message=safe(exc))
    save(path, value)
    return code


def watch_pid(folder: Path, value: dict):
    try:
        return int((folder / "watch.pid").read_text(encoding="ascii"))
    except (OSError, ValueError):
        return value.get("pid")


def stop_watch(identifier: str) -> dict:
    if not ID_PATTERN.fullmatch(identifier):
        raise ValueError("监控 ID 无效")
    folder = WATCHES / identifier
    value = load(folder / "watch.json")
    if value.get("app_id") != APP_ID:
        raise ValueError("这不是本 App 的监控")
    (folder / "CANCEL").touch(mode=0o600)
    pid = watch_pid(folder, value)
    value.update(state="cancelled", message="已取消等候；已创建的录制任务保持独立运行")
    save(folder / "watch.json", value)
    if watch_matches(process_table().get(pid, ""), identifier):
        os.kill(pid, signal.SIGINT)  # Exact owned watcher only; no process groups.
    return {"ok": True, "message": "已取消开播等候；已创建的录制任务请在对应任务上停止"}


def main(arguments: list[str]) -> int:
    prepare_runtime()
    install_start_boundary()
    if arguments[:2] == ["-m", "ttlive"]:
        arguments = arguments[2:]
    if not arguments or arguments[0] != "desktop":
        return run_cli(arguments)
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ["snapshot", "check", "check-cookie-file"]:
        sub.add_parser(name)
    for name in ["start", "watch"]:
        p = sub.add_parser(name)
        p.add_argument("url")
        p.add_argument("--keep-mp4-only", action="store_true")
        p.add_argument("--full-probe", action="store_true")
        if name == "watch":
            p.add_argument("--repeat", action="store_true")
            p.add_argument("--at")
            p.add_argument("--hours", type=float, default=6)
            p.add_argument("--poll", type=float, default=15)
    for name in ["stop", "cancel-watch"]:
        sub.add_parser(name).add_argument("id")
    watcher = sub.add_parser("_watch")
    watcher.add_argument("id")
    watcher.add_argument("--registration-fd", type=int)
    args = parser.parse_args(arguments[1:])
    try:
        if args.command == "_watch":
            return run_watch(args.id, args.registration_fd)
        if args.command == "snapshot":
            result = snapshot()
        elif args.command == "check":
            result = captured_cli(["setup", "--check"])
            if result["ok"]:
                from streamlink import Streamlink
                session = Streamlink()
                matched = session.plugins.match_url("https://www.tiktok.com/@desktop_packaging_check/live")
                if not matched or matched[0] != "tiktok":
                    raise RuntimeError("内置 TikTok 插件不可用")
                result["message"] += "\n✓ TikTok 插件可加载（未请求网络）"
        elif args.command == "check-cookie-file":
            from ttlive.tiktok_cookies import load_site_cookies
            try:
                count = len(load_site_cookies(Path(os.environ["TTLIVE_COOKIE_FILE"]).expanduser()))
            except (OSError, UnicodeError):
                count = 0
            result = {"ok": bool(count), "message": (f"文件含 {count} 条可用的 TikTok Cookie。"
                      if count else "文件不可读，或未包含有效期内的 TikTok Cookie。请选择 Netscape 格式的文件。")}
        elif args.command == "start":
            result = captured_cli(["start", args.url, "--no-wait", "--segment-seconds", "0"] +
                                  ([] if args.full_probe else ["--fast-start"]) +
                                  (["--keep-mp4-only"] if args.keep_mp4_only else []))
        elif args.command == "watch":
            if not 0.05 <= args.hours <= 72 or not 15 <= args.poll <= 3600:
                raise ValueError("等待时长需为 0.05–72 小时，检查间隔需为 15–3600 秒")
            # parse_start_at can print its past-time notice. Keep stdout JSON-only.
            with contextlib.redirect_stdout(io.StringIO()):
                result = start_watch(args)
        elif args.command == "cancel-watch":
            result = stop_watch(args.id)
        else:
            path = job_path(args.id)
            result = captured_cli(["stop", path.name, "--timeout", "90"])
        emit(result)
        return 0 if result.get("ok") else 1
    except Exception as exc:
        emit({"ok": False, "message": safe(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
