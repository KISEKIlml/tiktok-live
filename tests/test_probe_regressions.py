from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ttlive.config import get_settings
from ttlive.probe import Candidate, _probe_one, probe_streams


class ProbeRegressions(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ttlive-probe-regression-", dir=Path(tempfile.gettempdir()))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_forbidden_does_not_retry_through_adapter(self):
        with patch("ttlive.probe.sniff_flv_video_codec", return_value=("http_403", "")), patch("ttlive.probe._probe_with_adapter") as adapter:
            c = _probe_one("h265_origin", "http://127.0.0.1/live", {}, self.root, get_settings())
        adapter.assert_not_called()
        self.assertEqual(c.http_status, 403)

    def test_network_error_is_not_misdiagnosed_as_codec_failure(self):
        with patch("ttlive.probe.sniff_flv_video_codec", return_value=("network", "ConnectionError")), patch("ttlive.probe._probe_with_adapter") as adapter:
            c = _probe_one("h265_origin", "http://127.0.0.1/live", {}, self.root, get_settings())
        adapter.assert_not_called()
        self.assertIn("ConnectionError", c.error)

    def test_429_cancels_queued_candidate_requests(self):
        streams = {f"h264_hd_{i}": "http://127.0.0.1/live" for i in range(9)}
        with patch("ttlive.probe.sniff_flv_video_codec", return_value=("http_429", "60")) as sniff, patch("ttlive.probe._run_probe_ffmpeg") as native:
            report = probe_streams(streams, {}, self.root, get_settings())
        self.assertLessEqual(sniff.call_count, 3, "Only already in-flight requests may finish after a 429")
        native.assert_not_called()
        self.assertTrue(report.rate_limited)
        self.assertIsNone(report.best)

    def test_native_legacy_success_does_not_use_adapter(self):
        c = Candidate("h265_origin", "http://127.0.0.1/live", ok=True, codec="hevc", width=960, height=1920, fps=25, audio_codec="aac")
        with patch("ttlive.probe.sniff_flv_video_codec", return_value=("legacy_hevc", "")), patch("ttlive.probe._run_probe_ffmpeg", return_value=(True, "")), patch("ttlive.probe._candidate_from_probe", return_value=c), patch("ttlive.probe._probe_with_adapter") as adapter:
            got = _probe_one(c.name, c.url, {}, self.root, get_settings())
        self.assertIs(got, c)
        adapter.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
