"""Real CLI + local mock CDN acceptance for the opt-in cleanup policy."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.mock_server import MockServer, MockState
from tests.test_all import (MEDIA, assert_mp4, base_env, cleanup, newest_job,
                            read_status, run_cli, stop_job, wait_for_status)


class ProductFlowTests(unittest.TestCase):
    def test_cli_keep_mp4_only_preserves_accounting_and_recover_is_idempotent(self):
        with tempfile.TemporaryDirectory(prefix="ttlive-products-flow-") as temporary:
            root = Path(temporary)
            state = MockState(author="products", live_id="products_live", title="日本語 中文 / 场次")
            state.streams = {"h264_360p30": str(MEDIA / "h264_360p30.flv")}
            # The bundled fixture contains 40 s; the mock uses this value to
            # pace bytes, not to extend the recording. Keep real-time pacing.
            state.duration = {"h264_360p30": 40}
            server = MockServer(state).start()
            env = base_env(root, server.url + "/api/resolve")
            try:
                proc = run_cli("start", "https://www.tiktok.com/@products/live", "--keep-mp4-only",
                               "--wait", "70", env=env, timeout=100)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                job = newest_job(root / "state")
                active = wait_for_status(root / "state", job, lambda data: data.get("completed_segments", 0) >= 2)
                output = Path(active["output_dir"])
                self.assertEqual(output.parent, root / "out/@products")
                self.assertIn("日本語_中文_场次", output.name)
                self.assertGreaterEqual(len(list(output.glob("segments/*.ts"))), 2, "TS removed while recording")
                proc = stop_job(env, job)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                status = read_status(root / "state", job)
                self.assertNotIn("products_error", status)
                self.assertEqual(status["products_processing"]["state"], "complete")
                self.assertGreaterEqual(status["ts_cleanup"]["deleted_count"], 2)
                self.assertGreater(status["ts_cleanup"]["freed_bytes"], 0)
                self.assertGreaterEqual(status["completed_segments"], 2)
                manifest = json.loads((output / "manifest.json").read_text())
                self.assertEqual(manifest["summary"]["segments"], status["completed_segments"])
                self.assertEqual(manifest["mp4_files"], status["mp4_files"])
                for item in status["mp4_files"]:
                    if item["ok"]:
                        path = Path(item["output"])
                        self.assertEqual(path.parent, output / "mp4")
                        self.assertTrue(path.name.startswith("products_"))
                        info = assert_mp4(path, "h264")
                        video = next(stream for stream in info["streams"] if stream["codec_type"] == "video")
                        self.assertEqual((video["width"], video["height"], video["r_frame_rate"]), (640, 360, "30/1"))
                before = (status["completed_segments"], status["mp4_ok_count"], status["mp4_total_duration"], status["ts_cleanup"]["freed_bytes"])
                proc = run_cli("recover", job, env=env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                recovered = read_status(root / "state", job)
                self.assertEqual(before, (recovered["completed_segments"], recovered["mp4_ok_count"], recovered["mp4_total_duration"], recovered["ts_cleanup"]["freed_bytes"]))
                print(f"\nPRODUCT_FLOW: MP4={status['mp4_ok_count']} TS_deleted={status['ts_cleanup']['deleted_count']} "
                      f"freed_bytes={status['ts_cleanup']['freed_bytes']} retained={status['ts_cleanup']['retained_count']} "
                      f"duration={status['mp4_total_duration']}s; ffprobe={video['codec_name']} "
                      f"{video['width']}x{video['height']} {video['r_frame_rate']}fps")
            finally:
                cleanup(root)
                server.stop()


if __name__ == "__main__":
    unittest.main()
