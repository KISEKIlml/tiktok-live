"""Independent audio/video clocks during recording and before accepting products."""
from __future__ import annotations

import math
import subprocess
import tempfile
from pathlib import Path

LABEL = {"audio": "音频", "video": "视频"}
GAP = 0.75
EDGE = 0.5
WRAP = (1 << 33) / 90000


class TimelineError(ValueError):
    pass


def packet_clocks(path: Path, duration: float) -> dict:
    """Scan packet presentation times in bounded memory, without decoding frames."""
    command = ["ffprobe", "-v", "error", "-show_entries", "packet=codec_type,pts_time",
               "-of", "csv=p=0", str(path)]
    clocks = {}
    try:
        with tempfile.TemporaryFile() as out:
            proc = subprocess.run(command, stdout=out, stderr=subprocess.DEVNULL,
                                  timeout=max(30, min(1800, duration / 4 + 30)))
            if proc.returncode:
                raise TimelineError("无法读取音视频时间戳")
            out.seek(0)
            for line in out:
                parts = line.split(b",", 2)
                if parts[0] not in (b"audio", b"video"):
                    continue
                kind = parts[0].decode()
                pts = float(parts[1])
                if not math.isfinite(pts):
                    raise TimelineError("音视频时间戳无效")
                if kind not in clocks:
                    clocks[kind] = [pts, pts, 1]
                    continue
                c = clocks[kind]
                # PTS may be slightly out of order for B pictures.
                delta = pts - c[1]
                if abs(delta) > GAP:
                    raise TimelineError(f"{LABEL[kind]}时间戳在 {c[1]-c[0]:.2f} 秒处跳变 {delta:+.3f} 秒")
                c[0] = min(c[0], pts)
                c[1] = max(c[1], pts)
                c[2] += 1
    except TimelineError:
        raise
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
        raise TimelineError("音视频时间轴无法核实，保留源文件") from exc
    if not all(k in clocks and clocks[k][2] >= 2 for k in LABEL):
        raise TimelineError("音频或视频有效包不足")
    for index, edge in enumerate(("起点", "终点")):
        delta = clocks["audio"][index] - clocks["video"][index]
        if abs(delta) > EDGE:
            raise TimelineError(f"音频与视频{edge}相差 {delta:+.3f} 秒")
    return clocks


def check_copy(source: Path, output: Path, duration: float) -> None:
    src = packet_clocks(source, duration)
    dst = packet_clocks(output, duration)
    for kind in LABEL:
        if src[kind][2] != dst[kind][2]:
            raise TimelineError(f"{LABEL[kind]}包数量在封装前后不一致")
        for i in (0, 1):
            left = src[kind][i] - src["video"][0]
            right = dst[kind][i] - dst["video"][0]
            if abs(left - right) > 0.1:
                raise TimelineError(f"{LABEL[kind]}相对时间发生偏移 {right-left:+.3f} 秒")


class LiveClocks:
    """Read only new 188-byte TS packets. FFmpeg writes video/audio PES headers."""
    def __init__(self):
        self.path = None
        self.offset = 0
        self.last = {}
        self.advanced = {}
        self.warning = ""

    def observe(self, path: Path, now: float) -> dict:
        for kind in LABEL:
            self.advanced.setdefault(kind, now)
        if path != self.path:
            self.path, self.offset, self.last = path, 0, {}
        try:
            with path.open("rb") as f:
                size = path.stat().st_size
                end = size - size % 188
                if end < self.offset or end - self.offset > 188 * 65536:
                    self.offset = max(0, end - 188 * 65536)
                    self.last.clear()
                f.seek(self.offset)
                data = f.read(end - self.offset)
        except OSError:
            return {}
        length = len(data) // 188 * 188
        self.offset += length
        for i in range(0, length, 188):
            # Payload-unit start, no transport error, payload present.
            if data[i] != 0x47 or data[i+1] & 0xc0 != 0x40 or not data[i+3] & 16:
                continue
            pos = i + 4
            if data[i+3] & 32:
                pos += data[pos] + 1
            if pos+14 > i+188 or data[pos:pos+3] != b"\x00\x00\x01" or not data[pos+7] & 128:
                continue
            stream = data[pos+3]
            if not 0xc0 <= stream < 0xf0:
                continue
            kind = "video" if stream >= 0xe0 else "audio"
            a,b,c,d,e = data[pos+9:pos+14]
            pts = (((a & 14) << 29) | (b << 22) | ((c & 254) << 14) | (d << 7) | (e >> 1)) / 90000
            previous = self.last.get(kind)
            if previous is not None:
                delta = (pts - previous + WRAP/2) % WRAP - WRAP/2
                if abs(delta) > GAP:
                    self.warning = f"{path.name} {LABEL[kind]}时间戳 {previous:.2f} 秒处跳变 {delta:+.3f} 秒"
                if -GAP <= delta <= 0:
                    continue
            self.last[kind] = pts
            self.advanced[kind] = now
        return {kind: round(now - self.advanced.get(kind, now), 2) for kind in LABEL}
