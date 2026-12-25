"""Account for remux history without claiming de-duplicated media coverage.

``ok`` is the stored validation result, not a fresh full-file decode. A valid
product must also still exist and be non-empty. Counts only cover paths named
by the supplied records; this helper does not scan directories for orphan MP4s.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from typing import Any

DURATION_SEMANTICS = (
    "Sum of validated container durations (last qualified product per source segment); "
    "not deduplicated content coverage or continuous live-stream duration."
)


def _file_identity(item: dict) -> tuple[int, int] | None:
    output = item.get("output")
    if not output:
        return None
    try:
        path = Path(output)
        if not path.is_file():
            return None
        stat = path.stat()
        return stat.st_dev, stat.st_ino
    except (OSError, TypeError, ValueError):
        return None


def _segment_key(item: dict, index: int) -> str:
    return Path(str(item.get("segment") or item.get("source") or item.get("output") or f"unknown:{index}")).name


def qualified_segments(items: list[dict]) -> dict[str, dict]:
    """Select the last usable remux per source, even when several share one master."""
    latest = {}
    for index, item in enumerate(items):
        if item.get("ok") is not True or _file_identity(item) is None:
            continue
        try:
            if Path(item["output"]).stat().st_size <= 0:
                continue
        except OSError:
            continue
        key = _segment_key(item, index)
        latest.pop(key, None)
        latest[key] = item
    return latest


def qualified_mp4s(items: list[dict]) -> list[dict]:
    """Count distinct deliverable files; a merged master can cover many segments."""
    files: dict[tuple[int, int], dict] = {}
    for item in qualified_segments(items).values():
        identity = _file_identity(item)
        if identity is not None:
            files[identity] = item
    return list(files.values())


def source_coverage(status: dict, manifest: dict, segments_dir: Path) -> dict:
    """Reconcile recorder inventory, extant TS files, and remux attempts by source."""
    items = status.get("mp4_files") or []
    passed = qualified_segments(items)
    previous = status.get("coverage") or {}
    missing = {str(name): "已记录的片段尚无通过校验的 MP4" for name in previous.get("sources", [])}
    for part in (status.get("single_file") or {}).get("parts") or []:
        name = part.get("segment") or part.get("source")
        if name:
            missing[Path(name).name] = "旧合并清单中有此片段"
    for row in manifest.get("segments") or []:
        if row.get("filename"):
            missing[Path(row["filename"]).name] = "清单中有此片段，尚无通过校验的 MP4"
    for source in segments_dir.glob("a*.ts"):
        if re.fullmatch(r"a\d+(?:_\d+)?\.ts", source.name):
            missing[source.name] = "尚无通过校验的 MP4"
    for index, item in enumerate(items):
        for name in item.get("aggregate_sources") or []:
            missing.setdefault(Path(name).name, "旧合并清单中有此片段")
        key = _segment_key(item, index)
        missing[key] = item.get("error") or "MP4 不存在、为空或未通过校验"
    sources = sorted(missing.keys() | passed.keys())
    for name in passed:
        missing.pop(name, None)
    total = max(len(sources), int(status.get("completed_segments") or 0), int(previous.get("total") or 0))
    return {"passed": len(passed), "total": total, "sources": sources, "missing": dict(sorted(missing.items()))}


def summarize_mp4s(items: list[dict]) -> dict[str, Any]:
    """Separate attempts, actual files, effective products and unresolved segments.

    ``mp4_count`` is the backwards-compatible alias for ``mp4_ok_count``.
    ``mp4_failed_count`` counts distinct source segments without any qualified
    product, not historic failures for subsequently recovered segments.
    ``remux_failed_attempts`` retains that separate historic failure count.
    Files are deduplicated by filesystem identity, not by media content. Without
    packet/media-clock analysis, unique coverage remains unknown.
    """
    effective = qualified_mp4s(items)
    all_segments = {_segment_key(item, index) for index, item in enumerate(items)}
    # Alias records for the same file can cover multiple named source records;
    # they are not failed segments merely because their file was counted once.
    good_segments = set()
    for index, item in enumerate(items):
        if qualified_mp4s([item]):
            good_segments.add(_segment_key(item, index))
    total = Decimal(0)
    for item in effective:
        try:
            duration = Decimal(str(item.get("duration") or 0))
        except (InvalidOperation, ValueError):
            continue
        if duration.is_finite() and duration > 0:
            total += duration
    identities = {_file_identity(item) for item in items}
    identities.discard(None)
    return {
        "remux_attempts": len(items),
        "remux_failed_attempts": sum(item.get("ok") is not True for item in items),
        "mp4_file_count": len(identities),
        "mp4_ok_count": len(effective),
        "mp4_count": len(effective),
        "mp4_failed_count": len(all_segments - good_segments),
        "mp4_total_duration": float(round(total, 3)),
        "duration_semantics": DURATION_SEMANTICS,
        "unique_coverage": "unknown",
        "unique_coverage_seconds": None,
        "unique_coverage_note": "No deduplicated media/packet-clock evidence; file identity is not content deduplication.",
        "mp4_file_count_scope": "Existing unique files referenced by mp4_files; not a directory census.",
    }
