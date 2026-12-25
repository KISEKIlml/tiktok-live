"""Local HEVC layouts: native legacy CTS vs lossless Enhanced FLV rewrite."""
from __future__ import annotations

import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from ttlive.flvfix import FLVStreamRewriter
from ttlive.probe import _run_probe_ffmpeg
from ttlive.record import Recorder, Remuxer, decode_check, probe_media
from ttlive.state import JobPaths
import threading

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = Path(tempfile.gettempdir())


def with_sequence_cts(data: bytes) -> bytes:
    offset = int.from_bytes(data[5:9], "big") + 4
    out = bytearray(data[:offset])
    while offset + 11 <= len(data):
        header = bytearray(data[offset:offset + 11])
        size = int.from_bytes(header[1:4], "big")
        payload = data[offset + 11:offset + 11 + size]
        offset += 11 + size + 4
        if header[0] == 9 and len(payload) >= 2 and (payload[0] & 15) == 12 and payload[1] == 0:
            payload = payload[:2] + b"\x00\x00\x00" + payload[2:]
        header[1:4] = len(payload).to_bytes(3, "big")
        out += header + payload + struct.pack(">I", len(payload) + 11)
    return bytes(out)


class HEVCLayoutTests(unittest.TestCase):
    def test_native_cts_legacy_and_adapted_frames_are_identical(self):
        source = ROOT / "tests/media/hevc_legacy_360p30.flv"
        self.assertTrue(source.is_file())
        with tempfile.TemporaryDirectory(prefix="ttlive-hevc-layout-", dir=SCRATCH) as td:
            root = Path(td)
            native = root / "legacy-cts.flv"
            native.write_bytes(with_sequence_cts(source.read_bytes()))
            fixed = root / "enhanced.flv"
            rewriter = FLVStreamRewriter()
            chunks = native.read_bytes()
            output = bytearray()
            for off in range(0, len(chunks), 3333):
                output += rewriter.feed(chunks[off:off + 3333])
            output += rewriter.flush()
            fixed.write_bytes(output)
            for path in (native, fixed):
                info = probe_media(path)
                video = next(s for s in info["streams"] if s["codec_type"] == "video")
                audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
                self.assertEqual((video["codec_name"], video["width"], video["height"], audio["codec_name"]), ("hevc", 640, 360, "aac"))
                ok, err = decode_check(path, seconds=2)
                self.assertTrue(ok, err)
            hashes = []
            for path in (native, fixed):
                proc = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file,pipe", "-i", str(path), "-t", "2", "-map", "0:v:0", "-map", "0:a:0", "-f", "framemd5", "-"], capture_output=True, text=True, timeout=20)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                hashes.append([line for line in proc.stdout.splitlines() if not line.startswith("#")])
            self.assertGreater(len(hashes[0]), 60)
            self.assertEqual(hashes[0], hashes[1], "Header-only adaptation changed decoded audio/video frames")
            ok, err = _run_probe_ffmpeg(str(native), root / "probe.ts", {}, 3, timeout=10)
            self.assertTrue(ok, err)
            info = probe_media(root / "probe.ts")
            self.assertEqual({s["codec_type"] for s in info["streams"]}, {"video", "audio"})

    def test_historical_risk_tail_is_not_strictly_healthy(self):
        path = ROOT / "tests/media/invalid-tail.mp4"
        if not path.is_file():
            self.skipTest("Historical readonly sample absent")
        ok, error = decode_check(path, seconds=3)
        self.assertFalse(ok)
        self.assertIn("Invalid data", error)


if __name__ == "__main__":
    unittest.main(verbosity=2)
