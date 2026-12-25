from __future__ import annotations

"""Generate local test media. No network and no TikTok requests."""

import json
import struct
import subprocess
import sys
from pathlib import Path


MEDIA = Path(__file__).resolve().parent / "media"


def run(cmd: list[str]) -> None:
    print("+", " ".join(cmd))
    proc = subprocess.run(cmd, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"command failed: {cmd}")


def make_h264(name: str, width: int, height: int, seconds: int, bitrate: str, fps: int = 30) -> Path:
    out = MEDIA / name
    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={width}x{height}:rate={fps}",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100",
            "-t",
            str(seconds),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-g",
            str(fps * 2),
            "-keyint_min",
            str(fps * 2),
            "-sc_threshold",
            "0",
            "-b:v",
            bitrate,
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-f",
            "flv",
            str(out),
        ]
    )
    return out


def make_hevc_legacy(name: str, width: int, height: int, seconds: int, bitrate: str, fps: int = 30) -> Path:
    enhanced = MEDIA / (name + ".enhanced.tmp.flv")
    run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={width}x{height}:rate={fps}",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=660:sample_rate=44100",
            "-t",
            str(seconds),
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-x265-params",
            f"log-level=error:keyint={fps * 2}:min-keyint={fps * 2}:scenecut=0",
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            bitrate,
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-f",
            "flv",
            str(enhanced),
        ]
    )
    data = enhanced.read_bytes()
    out = bytearray(data[:13])
    off = int.from_bytes(data[5:9], "big")
    pos = off + 4
    while pos + 11 <= len(data):
        tag_type = data[pos]
        size = int.from_bytes(data[pos + 1 : pos + 4], "big")
        timestamp = int.from_bytes(data[pos + 4 : pos + 7], "big") | (data[pos + 7] << 24)
        stream_id = data[pos + 8 : pos + 11]
        payload = data[pos + 11 : pos + 11 + size]
        pos += 11 + size + 4
        if tag_type == 9 and payload and payload[0] & 0x80:
            packet_type = payload[0] & 0x0F
            frametype = (payload[0] >> 4) & 0x07
            if payload[1:5] != b"hvc1":
                continue
            rest = payload[5:]
            if packet_type == 0:
                new_payload = bytes([(1 << 4) | 0x0C, 0]) + rest
            elif packet_type == 1:
                new_payload = bytes([((frametype or 1) << 4) | 0x0C, 1]) + rest
            else:
                continue
        else:
            new_payload = payload
        out += (
            bytes([tag_type])
            + len(new_payload).to_bytes(3, "big")
            + (timestamp & 0xFFFFFF).to_bytes(3, "big")
            + bytes([(timestamp >> 24) & 0xFF])
            + stream_id
            + new_payload
            + struct.pack(">I", 11 + len(new_payload))
        )
    target = MEDIA / name
    target.write_bytes(out)
    enhanced.unlink(missing_ok=True)
    return target


def main() -> int:
    MEDIA.mkdir(parents=True, exist_ok=True)
    files = {}
    files["h264_720p30.flv"] = make_h264("h264_720p30.flv", 1280, 720, 40, "2500k")
    files["h264_360p30.flv"] = make_h264("h264_360p30.flv", 640, 360, 40, "800k")
    files["h264_360p30_low.flv"] = make_h264("h264_360p30_low.flv", 640, 360, 40, "350k")
    files["h264_short.flv"] = make_h264("h264_short.flv", 640, 360, 8, "600k")
    files["hevc_legacy_360p30.flv"] = make_hevc_legacy("hevc_legacy_360p30.flv", 640, 360, 40, "600k")
    meta = {}
    for name, path in files.items():
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
        )
        duration = 0.0
        try:
            duration = float(json.loads(probe.stdout)["format"]["duration"])
        except Exception:
            pass
        meta[name] = {"path": str(path), "duration": duration, "size": path.stat().st_size}
    (MEDIA / "index.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
