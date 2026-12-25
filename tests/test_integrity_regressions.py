from __future__ import annotations

import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ttlive.record import Remuxer, SegmentRow, decode_check
from ttlive.state import JobPaths


class IntegrityRegressions(unittest.TestCase):
    def test_corrupt_tail_is_not_hidden_by_good_head(self):
        with tempfile.TemporaryDirectory(prefix="ttlive-integrity-", dir=Path(tempfile.gettempdir())) as td:
            root = Path(td)
            paths = JobPaths.create(root, "unit")
            source = paths.segments_dir / "a01_00000.ts"
            source.write_bytes(b"local-test" * 512)
            info = {"streams": [{"codec_type": "video", "codec_name": "h264", "width": 640, "height": 360, "avg_frame_rate": "30/1"}, {"codec_type": "audio", "codec_name": "aac"}], "format": {"duration": "10"}}
            def remux(cmd, **kwargs):
                Path(cmd[-1]).write_bytes(b"local-output" * 512)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            def decode(*args, **kwargs):
                return (False, "corrupt tail") if kwargs.get("seek_seconds", 0) > 0 else (True, "")
            row = SegmentRow("a01", source.name, source, 0, 10)
            with patch("ttlive.record.probe_media", return_value=info), patch("ttlive.record.subprocess.run", side_effect=remux), patch("ttlive.record.decode_check", side_effect=decode):
                result = Remuxer(paths, lambda _: None, threading.Event())._remux(row, False)
            self.assertFalse(result.ok)
            self.assertFalse(result.decode_ok)
            self.assertIn("tail", result.error)
            self.assertTrue(source.is_file())

    def test_zero_decoded_frames_is_not_success(self):
        completed = subprocess.CompletedProcess([], 0, "frame=0\nprogress=end\n", "")
        with patch("ttlive.record.subprocess.run", return_value=completed):
            ok, error = decode_check(Path("local-fixture.mp4"))
        self.assertFalse(ok)
        self.assertIn("no video frames", error)

    def test_zero_seek_is_omitted_not_input_seeked(self):
        completed = subprocess.CompletedProcess([], 0, "frame=1\nprogress=end\n", "")
        with patch("ttlive.record.subprocess.run", return_value=completed) as run:
            ok, error = decode_check(Path("local-fixture.mp4"), seek_seconds=0)
        self.assertTrue(ok, error)
        self.assertNotIn("-ss", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
