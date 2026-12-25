"""Readable local products and opt-in cleanup, only after recording has stopped.

No recording, remuxing, network access or background service lives here. Source
intervals remain in the manifest when their verified TS files are removed.
"""
from __future__ import annotations

import copy
import datetime as dt
import fcntl
import json
import math
import os
import re
import subprocess
import unicodedata
import uuid
from pathlib import Path
from typing import Any

from .accounting import qualified_mp4s, summarize_mp4s
from .state import JobPaths, TERMINAL_PHASES
from .util import (atomic_write_json, file_signature, human_bytes, human_duration,
                   now_iso, parse_iso, pid_alive, read_json, sanitize_text, sha256_file)


class ProductUnsafe(RuntimeError):
    pass


def component(value: str, fallback: str = "直播", limit: int = 120) -> str:
    value = unicodedata.normalize("NFC", sanitize_text(str(value or "")))
    value = "".join("_" if unicodedata.category(char).startswith("C") or char in '<>:"/\\|?*'
                    or char.isspace() else char for char in value)
    value = re.sub(r"_+", "_", value).strip(" ._- ")
    value = value.encode("utf-8")[:limit].decode("utf-8", errors="ignore").rstrip(" ._")
    return value or fallback


def task_stamp(job: dict) -> str:
    created = parse_iso(job.get("created_at"))
    if created:
        return created.strftime("%Y-%m-%d_%H-%M-%S")
    match = re.search(r"(\d{8}_\d{6})(?:_\d+)?$", str(job.get("job_id") or ""))
    if match:
        return dt.datetime.strptime(match.group(1), "%Y%m%d_%H%M%S").strftime("%Y-%m-%d_%H-%M-%S")
    return "时间未知"


def session_basename(job: dict, title: str) -> str:
    return f"{task_stamp(job)}__{component(title)}"


def _available(path: Path, reserved: set[Path] | None = None) -> Path:
    original = path
    number = 2
    while path.exists() or path.is_symlink() or path in (reserved or set()):
        path = original.with_name(f"{original.stem}__{number}{original.suffix}")
        number += 1
    return path


def create_output_dir(root: Path, author: str, title: str, job: dict) -> Path:
    parent = root / ("@" + component(author.lstrip("@"), "unknown", 60))
    parent.mkdir(parents=True, exist_ok=True)
    base = parent / session_basename(job, title)
    while True:
        target = _available(base)
        try:
            target.mkdir()
            break
        except FileExistsError:
            continue
    (target / "segments").mkdir()
    (target / "mp4").mkdir()
    return target


def _product_name(job: dict, item: dict, index: int) -> str:
    prefix = component(str(job.get("author") or "unknown").lstrip("@"), "unknown", 60)
    fps = float(item.get("fps") or 0)
    rate = f"{round(fps):d}" if math.isfinite(fps) and abs(fps - round(fps)) < .02 else f"{fps:.2f}"
    quality = f"{item.get('height') or 0}p{rate}_{component(item.get('video_codec') or 'unknown', limit=20).upper()}"
    if job.get('recording_mode') == 'single':
        return f"{prefix}_{task_stamp(job)}_{quality}.mp4"
    return f"{prefix}_{task_stamp(job)}_{index:05d}_{quality}.mp4"


def _within(path: Path, parent: Path) -> bool:
    return path.is_absolute() and not path.is_symlink() and path.parent.resolve() == parent.resolve()


def assert_stopped(paths: JobPaths, status: dict, owner_pid: int | None = None) -> None:
    # Reuse the recorder's exact process checks. Never signal any process here.
    from .cli import _job_writer_pids, _worker_matches_or_unknown, find_processes
    if status.get("phase") not in TERMINAL_PHASES:
        raise ProductUnsafe("任务尚未结束，拒绝整理或删除源分段。")
    allowed = os.getpid() if owner_pid == os.getpid() else None
    pids = [status.get("pid")]
    if paths.worker_pid.exists():
        try:
            pids.append(int(paths.worker_pid.read_text().strip()))
        except ValueError as exc:
            raise ProductUnsafe("无法确认 worker.pid，保留所有文件。") from exc
    if any(pid and pid != allowed and pid_alive(pid) and _worker_matches_or_unknown(pid, paths) for pid in pids):
        raise ProductUnsafe("worker 仍在运行，拒绝整理或清理。")
    output = Path(status["output_dir"])
    paths.segments_dir, paths.mp4_dir = output / "segments", output / "mp4"
    if _job_writer_pids(paths, status) or find_processes("ffmpeg", str(output)):
        raise ProductUnsafe("输出目录仍有 FFmpeg 使用，保留所有文件。")


def _rewrite(value: Any, moves: list[tuple[Path, Path]]) -> Any:
    if isinstance(value, dict):
        return {key: _rewrite(item, moves) for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite(item, moves) for item in value]
    if isinstance(value, str):
        for source, target in sorted(moves, key=lambda pair: len(str(pair[0])), reverse=True):
            old = str(source)
            if value == old or value.startswith(old + os.sep):
                return str(target) + value[len(old):]
    return value


def _save(paths: JobPaths, status: dict, manifest: dict) -> None:
    accounting = summarize_mp4s(status.get("mp4_files") or [])
    status.update(accounting)
    status["summary"] = {**(manifest.get("summary") or {}), **(status.get("summary") or {}), **accounting}
    manifest.update({key: copy.deepcopy(value) for key, value in status.items() if key != "pid"})
    for path, data in ((paths.manifest_json, manifest),
                       (Path(status["output_dir"]) / "manifest.json", manifest), (paths.status_json, status)):
        if read_json(path) != data:
            atomic_write_json(path, data)


def _write_info(status: dict) -> None:
    records = qualified_mp4s(status.get("mp4_files") or [])
    qualities = sorted({f"{item.get('width')}×{item.get('height')} / {item.get('fps')} fps / "
                        f"{item.get('video_codec')} + {item.get('audio_codec')}" for item in records})
    cleanup = status.get("ts_cleanup") or {}
    lines = [f"主播：@{str(status.get('author') or 'unknown').lstrip('@')}",
             f"直播标题：{status.get('title') or '未知'}", f"任务：{status.get('job_id')}",
             f"直播 ID：{status.get('live_id') or '未知'}", f"任务启动：{status.get('created_at') or '未知'}",
             f"实际录制开始：{status.get('recording_started_at') or '未知'}",
             f"录制结束（worker 报告）：{status.get('recording_ended_at') or '未知'}",
             f"结束原因：{status.get('stop_reason') or '未知'}",
             f"有效成品：{status.get('mp4_ok_count', 0)} 个 MP4",
             f"成品容器时长合计：{human_duration(status.get('mp4_total_duration'))}",
             "时长合计不等于整场直播、连续完整录像或去重后的内容时长。",
             "分段画质：", *qualities,
             f"画质变化：{len(status.get('quality_history') or [])} 次（详情见 manifest.json）",
             f"TS 策略：{'录后验证清理' if status.get('keep_mp4_only') else '保留原始 TS'}",
             f"已清理 TS：{cleanup.get('deleted_count', 0)} 个，{human_bytes(cleanup.get('freed_bytes', 0))}",
             "失败的 MP4 位于 failed/；失败、疑似截断或无法确认对应关系的 TS 保留在 segments/。"]
    for anomaly in status.get("anomalies") or []:
        lines.append(f"异常：{anomaly.get('message') or ''}")
    for entry in cleanup.get("entries", {}).values():
        if entry.get("state") == "retained":
            lines.append(f"保留 {entry.get('segment')}：{entry.get('reason')}")
    if status.get("products_error"):
        lines.append(f"整理错误：{status['products_error']}")
    if status.get('recording_mode') == 'single':
        single = status.get('single_file') or {}
        lines.append('录制模式：单文件（无定时分段）')
        lines.append(f"单文件状态：{single.get('state') or '等待收尾'}")
        if single.get('output'):
            lines.append(f"最终文件：{single['output']}")
        if single.get('error'):
            lines.append(f"单文件说明：{single['error']}")
        coverage = status.get('coverage') or {}
        if coverage:
            lines.append(f"源片段通过：{coverage['passed']}/{coverage['total']}")
            lines.extend(f"待处理 {name}：{reason}" for name, reason in coverage['missing'].items())
    text = sanitize_text("\n".join(lines)) + "\n"
    path = Path(status["output_dir"]) / "录制信息.txt"
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        temporary = path.with_name(path.name + f".tmp.{os.getpid()}")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)


def _rollback(paths: JobPaths, journal: dict) -> None:
    for old, new in reversed(journal["moves"]):
        source, target = Path(old), Path(new)
        if target.exists() and not source.exists():
            source.parent.mkdir(parents=True, exist_ok=True)
            target.rename(source)
    for name, content in journal["originals"].items():
        path = Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes.fromhex(content))
    (paths.job_dir / "products.pending.json").unlink(missing_ok=True)


def _organize(paths: JobPaths, status: dict, job: dict, manifest: dict, migrate: bool, dry_run: bool) -> dict:
    source = Path(status["output_dir"])
    if source.is_symlink() or any((source / name).is_symlink() for name in ("mp4", "segments", "failed")):
        raise ProductUnsafe("产物目录是符号链接，拒绝自动整理。")
    if not source.is_dir() or not (source / "segments").is_dir() or not (source / "mp4").is_dir():
        raise ProductUnsafe("产物目录不完整，拒绝整理。")
    target = source
    if migrate and status.get("output_layout_version") != 2:
        root = Path(job.get("output_root") or source.parent.parent.parent)
        if not source.resolve().is_relative_to(root.resolve()):
            raise ProductUnsafe("产物不在该任务的输出根目录中。")
        desired = root / ("@" + component(str(job.get("author") or status.get("author") or "unknown").lstrip("@"), limit=60)) / session_basename(job, status.get("title") or manifest.get("title") or "")
        if desired != source:
            target = _available(desired)
    moves: list[tuple[Path, Path]] = [(source, target)] if source != target else []
    replacements: list[tuple[Path, Path]] = list(moves)
    reserved: set[Path] = set()
    seen: set[Path] = set()
    for index, item in enumerate(status.get("mp4_files") or [], 1):
        old = Path(item.get("output") or "")
        if not old.is_file() or old in seen:
            continue
        if not (_within(old, source / "mp4") or _within(old, source / "failed")):
            raise ProductUnsafe("MP4 清单指向目录之外或符号链接，拒绝移动。")
        seen.add(old)
        directory = "mp4" if item.get("ok") is True else "failed"
        filename = _product_name({**status, **job}, item, index) if directory == "mp4" else old.name
        wanted_old = source / directory / filename
        if wanted_old != old:
            wanted_old = _available(wanted_old, reserved)
        reserved.add(wanted_old)
        desired = target / wanted_old.relative_to(source)
        current = target / old.relative_to(source)
        replacements.append((old, desired))
        if current != desired:
            moves.append((current, desired))
    plan = {"source": str(source), "destination": str(target),
            "moves": [{"from": str(a), "to": str(b)} for a, b in moves]}
    if dry_run:
        return {**status, "product_plan": plan}
    journal = None
    if moves:
        files = [paths.job_json, paths.status_json, paths.manifest_json, source / "manifest.json",
                 paths.job_dir / "recovery.json", source / "录制信息.txt"]
        files.extend((source / "segments").glob("*.csv"))
        journal = {"moves": [[str(a), str(b)] for a, b in moves],
                   "originals": {str(path): path.read_bytes().hex() for path in files if path.is_file()},
                   "created_at": now_iso()}
        atomic_write_json(paths.job_dir / "products.pending.json", journal)
    try:
        for old, new in moves:
            new.parent.mkdir(parents=True, exist_ok=True)
            if new.exists() or new.is_symlink():
                raise ProductUnsafe(f"目标已存在，拒绝覆盖：{new.name}")
            old.rename(new)
        status = _rewrite(status, replacements)
        manifest = _rewrite(manifest, replacements)
        job = _rewrite(job, replacements)
        status["output_layout_version"] = 2 if migrate or status.get("output_layout_version") == 2 else 1
        job["output_dir"] = status["output_dir"]
        if read_json(paths.job_json) != job:
            atomic_write_json(paths.job_json, job)
        recovery_path = paths.job_dir / "recovery.json"
        recovery = read_json(recovery_path)
        if recovery is not None:
            rewritten = _rewrite(recovery, replacements)
            if rewritten != recovery:
                atomic_write_json(recovery_path, rewritten)
        if source != target:
            for csv in (target / "segments").glob("*.csv"):
                text = csv.read_text(encoding="utf-8")
                changed = text.replace(str(source) + os.sep, str(target) + os.sep)
                if text != changed:
                    csv.write_text(changed, encoding="utf-8")
        _save(paths, status, manifest)
        _write_info(status)
        if journal:
            (paths.job_dir / "products.pending.json").rename(
                paths.job_dir / f"products-backup-{uuid.uuid4().hex[:12]}.json")
    except Exception:
        if journal:
            _rollback(paths, journal)
        raise
    paths.segments_dir, paths.mp4_dir = target / "segments", target / "mp4"
    return status


def full_decode(path: Path, duration: float) -> dict:
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-xerror", "-err_detect", "explode",
               "-i", str(path), "-map", "0:v:0", "-map", "0:a:0", "-progress", "pipe:1", "-nostats",
               "-fps_mode:v", "passthrough", "-enc_time_base:v", "demux",
               "-f", "null", "-"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=max(30, min(600, duration * 2 + 30)))
    frames = [int(value) for value in re.findall(r"(?m)^frame=(\d+)\s*$", result.stdout or "")]
    if result.returncode or result.stderr.strip() or not frames or max(frames) <= 0 or "progress=end" not in result.stdout:
        raise ProductUnsafe("完整解码未通过：" + sanitize_text(result.stderr)[-500:])
    return {"full_decode": True, "decoded_frames": max(frames)}


def verify_product(source: Path, output: Path, item: dict) -> dict:
    from .record import probe_media
    if not item.get("sha256") or sha256_file(output) != item["sha256"]:
        raise ProductUnsafe("MP4 SHA-256 与封装时记录不一致。")
    if output.stat().st_size != item.get("size_bytes"):
        raise ProductUnsafe("MP4 大小与封装时记录不一致。")
    source_info, output_info = probe_media(source), probe_media(output)
    for kind in ("video", "audio"):
        src = next((s for s in source_info.get("streams", []) if s.get("codec_type") == kind), None)
        dst = next((s for s in output_info.get("streams", []) if s.get("codec_type") == kind), None)
        if not src or not dst or src.get("codec_name") != dst.get("codec_name") or dst.get("codec_name") != item.get(kind + "_codec"):
            raise ProductUnsafe("音视频流缺失或编码与源分段不一致。")
        if kind == "video" and any(src.get(key) != dst.get(key) or dst.get(key) != item.get(key) for key in ("width", "height")):
            raise ProductUnsafe("成品分辨率与源分段不一致。")
    src_duration = float(source_info.get("format", {}).get("duration") or 0)
    dst_duration = float(output_info.get("format", {}).get("duration") or 0)
    if not all(math.isfinite(value) and value > 0 for value in (src_duration, dst_duration)) or abs(src_duration - dst_duration) > .5 or abs(dst_duration - float(item.get("duration") or 0)) > .1:
        raise ProductUnsafe("成品与源分段时长不匹配。")
    from .timeline import check_copy, TimelineError
    try:
        check_copy(source, output, dst_duration)
    except TimelineError as exc:
        raise ProductUnsafe(str(exc)) from exc
    return {**full_decode(output, dst_duration), "sha256": item["sha256"], "duration": dst_duration}


def _cleanup(paths: JobPaths, status: dict, owner_pid: int | None) -> dict:
    manifest = read_json(paths.manifest_json, default={}) or {}
    cleanup = copy.deepcopy(status.get("ts_cleanup") or {"entries": {}})
    entries = cleanup.setdefault("entries", {})
    output_dir = Path(status["output_dir"])
    products = qualified_mp4s(status.get("mp4_files") or [])
    by_segment = {item.get("segment"): item for item in products}
    def persist():
        cleanup["deleted_count"] = sum(entry.get("state") == "deleted" for entry in entries.values())
        cleanup["freed_bytes"] = sum(entry.get("bytes", 0) for entry in entries.values() if entry.get("state") == "deleted")
        cleanup["retained_count"] = len(list(paths.segments_dir.glob("*.ts")))
        status["ts_cleanup"] = cleanup
        _save(paths, status, manifest)
    # Resume a deletion that was journaled before an interrupted unlink/save.
    for name, entry in entries.items():
        if Path(name).name == name and entry.get("state") == "deleting" and not (paths.segments_dir / name).exists():
            entry.update(state="deleted", completion_observed_on_resume=True)
    for source in sorted(paths.segments_dir.glob("*.ts")):
        if status.get("recording_mode") == "single" and (status.get("single_file") or {}).get("state") != "complete":
            entries[source.name] = {"segment": source.name, "state": "retained",
                                    "reason": "整场单文件尚未验证完成，保留源片段供修复或重新合并。"}
            continue
        if (status.get('single_file') or {}).get('part_count', 0) > 1 and (status.get('single_file') or {}).get('state') == 'complete':
            entries[source.name] = {'segment': source.name, 'state': 'retained',
                                    'reason': '断线连接已合为总文件，保留独立源文件以便恢复。'}
            persist()
            continue
        previous = entries.get(source.name) or {}
        if previous.get("state") == "deleted":
            continue  # Reappeared files never inherit permission from a prior deletion.
        item = by_segment.get(source.name)
        reason = "没有对应的校验通过 MP4。"
        try:
            if not item or item.get("decode_ok") is not True:
                raise ProductUnsafe(reason)
            if item.get("possibly_truncated"):
                raise ProductUnsafe("疑似截断尾段，保留源文件。")
            if not _within(source, paths.segments_dir) or Path(item.get("source") or "") != source:
                raise ProductUnsafe("源路径不匹配或为符号链接。")
            before = file_signature(source)
            if item.get("source_signature") != before:
                raise ProductUnsafe("源分段已变化或缺少封装时快照，保留源文件。")
            output = Path(item["output"])
            if not _within(output, output_dir / "mp4") or not output.is_file():
                raise ProductUnsafe("成品不存在或路径不安全。")
            owners = {r.get("segment") for r in status.get("mp4_files", []) if r.get("ok") and r.get("output") == str(output)}
            if owners != {source.name}:
                raise ProductUnsafe("同一成品对应多个源分段，拒绝清理。")
            output_before = file_signature(output)
            status["products_processing"] = {"state": "running", "segment": source.name, "pid": os.getpid()}
            persist()
            proof = verify_product(source, output, item)
            assert_stopped(paths, status, owner_pid)
            if file_signature(source) != before or file_signature(output) != output_before:
                raise ProductUnsafe("验证期间文件发生变化，保留源分段。")
            entry = {"segment": source.name, "source": str(source), "output": str(output), "state": "deleting",
                     "bytes": before["size_bytes"], "source_signature": before, "verified_at": now_iso(), **proof}
            entries[source.name] = entry
            persist()  # Durable deletion intent in BOTH manifests and status before unlink.
            source.unlink()
            entry.update(state="deleted", deleted_at=now_iso())
            persist()
        except (ProductUnsafe, OSError, ValueError, subprocess.SubprocessError) as exc:
            # If unlink succeeded but metadata I/O failed, retain the deletion intent.
            if source.exists() or source.is_symlink():
                entries[source.name] = {"segment": source.name, "state": "retained", "reason": sanitize_text(str(exc))}
            persist()
    status["products_processing"] = {"state": (status.get("single_file") or {}).get("state") or "complete"}
    persist()
    return status


def postprocess_job(paths: JobPaths, *, owner_pid: int | None = None, migrate: bool = False,
                    keep_mp4_only: bool | None = None, dry_run: bool = False) -> dict:
    with open(paths.job_dir / ".recover.lock", "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ProductUnsafe("已有恢复或整理操作在运行。") from exc
        status = read_json(paths.status_json, default={}) or {}
        if not status.get("output_dir"):
            return status
        assert_stopped(paths, status, owner_pid)
        pending = read_json(paths.job_dir / "products.pending.json")
        if pending:
            if dry_run:
                raise ProductUnsafe("有未完成的目录迁移，先用 organize --apply 恢复。")
            for old, new in pending["moves"][:1]:
                for directory in (old, new):
                    if Path(directory).is_dir():
                        assert_stopped(paths, {**status, "output_dir": directory}, owner_pid)
            _rollback(paths, pending)
            status = read_json(paths.status_json)
        job = read_json(paths.job_json, default={}) or {}
        manifest = read_json(paths.manifest_json, default={}) or read_json(Path(status["output_dir"]) / "manifest.json", default={}) or {}
        keep = bool(job.get("keep_mp4_only")) if keep_mp4_only is None else keep_mp4_only
        status["keep_mp4_only"] = keep
        if not dry_run:
            from .singlefile import finalize
            status = finalize(paths, status, lambda value: _save(paths, value, manifest), full_decode, manifest)
        status = _organize(paths, status, job, manifest, migrate, dry_run)
        if dry_run:
            status["product_plan"]["keep_mp4_only"] = keep
            return status
        if keep:
            status = _cleanup(paths, status, owner_pid)
        else:
            status["products_processing"] = {"state": (status.get("single_file") or {}).get("state") or "complete"}
            _save(paths, status, read_json(paths.manifest_json, default={}) or {})
        _write_info(status)
        return status
