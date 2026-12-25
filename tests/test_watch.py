"""watch 子命令的离线测试：不请求网络、不启动录制。"""

from __future__ import annotations

import datetime as dt
import io
import json
import time
import unittest
from unittest import mock

from ttlive import watch as W


def _api_payload(status: int, stream_id: str = "7700000000000000001") -> bytes:
    return json.dumps({
        "data": {
            "liveRoom": {
                "status": status,
                "streamId": stream_id,
                "title": "测试直播",
                # 离线时这些字段会残留，确保代码不靠它们判断
                "startTime": 1700000000,
                "streamData": {"pull_data": {"stream_data": "{}"}},
            }
        }
    }).encode()


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ParseStartAtTests(unittest.TestCase):
    def test_none_means_now(self):
        self.assertIsNone(W.parse_start_at(None))

    def test_past_time_starts_immediately(self):
        past = (dt.datetime.now() - dt.timedelta(minutes=5)).strftime("%H:%M")
        self.assertLess(abs(W.parse_start_at(past) - time.time()), 10)

    def test_future_time_is_respected(self):
        future = (dt.datetime.now() + dt.timedelta(minutes=30)).strftime("%H:%M")
        delta = W.parse_start_at(future) - time.time()
        self.assertGreater(delta, 25 * 60)
        self.assertLess(delta, 35 * 60)

    def test_iso_format(self):
        stamp = W.parse_start_at("2026-11-08T20:00")
        self.assertEqual(
            dt.datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M"),
            "2026-11-08 20:00",
        )

    def test_invalid_raises(self):
        with self.assertRaises(ValueError):
            W.parse_start_at("明天晚上")


class QueryLiveTests(unittest.TestCase):
    def test_status_two_is_live(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(_api_payload(2))):
            info = W.query_live("someone")
        self.assertTrue(info["live"])
        self.assertEqual(info["status"], 2)
        self.assertEqual(info["room_id"], "7700000000000000001")

    def test_status_four_is_offline_despite_leftover_fields(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(_api_payload(4))):
            info = W.query_live("someone")
        self.assertFalse(info["live"])
        self.assertEqual(info["status"], 4)

    def test_network_error_is_not_live(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("boom")):
            info = W.query_live("someone")
        self.assertFalse(info["live"])
        self.assertIn("boom", info["error"])

    def test_empty_data_is_not_live(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(b'{"data":{}}')):
            info = W.query_live("someone")
        self.assertFalse(info["live"])

    def test_zero_room_id_normalized(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(_api_payload(4, "0"))):
            info = W.query_live("someone")
        self.assertEqual(info["room_id"], "")


class FollowTests(unittest.TestCase):
    def _watch(self, tmpdir: str) -> W.Watch:
        watch = W.Watch.__new__(W.Watch)          # 跳过 __init__ 的网络/URL 处理
        watch.settings = mock.Mock()
        watch.settings.jobs_dir = __import__("pathlib").Path(tmpdir)
        watch.author = "tester"
        watch.repeat = False
        watch.poll = 0.01
        return watch

    def test_terminal_phase_exits(self):
        with __import__("tempfile").TemporaryDirectory() as tmp:
            job_dir = __import__("pathlib").Path(tmp) / "job1"
            job_dir.mkdir()
            (job_dir / "status.json").write_text(json.dumps({
                "phase": "stopped", "pid": None,
                "recorded_human": "00:42", "mp4_ok_count": 1, "mp4_count": 1,
                "output_dir": "/tmp/x",
                "quality": {"label": "h264_origin", "resolution": "1920x1080"},
            }))
            watch = self._watch(tmp)
            status = watch._follow("job1")
        self.assertEqual(status["phase"], "stopped")

    def test_summary_contains_key_facts(self):
        watch = self._watch("/tmp")
        text = watch._summary({
            "phase": "recovered", "stop_reason": "user", "recorded_human": "01:57",
            "mp4_ok_count": 1, "mp4_count": 1, "output_dir": "/tmp/x",
            "coverage": {"passed": 1, "total": 2, "missing": {"a02.ts": "bad DTS"}},
            "quality": {"label": "h265_hd_60", "resolution": "1280x720"},
        })
        self.assertIn("@tester", text)
        self.assertIn("01:57", text)
        self.assertIn("1280x720", text)
        self.assertIn("1/2", text)
        self.assertIn("a02.ts", text)


class NotifyTests(unittest.TestCase):
    def test_none_target_skips(self):
        with mock.patch("subprocess.run") as run:
            self.assertFalse(W.send_notify("hi", "none"))
        run.assert_not_called()

    def test_targets_are_split(self):
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as run:
            self.assertTrue(W.send_notify("hi", "telegram, qqbot"))
        self.assertEqual(run.call_count, 2)


class StartRecordingTests(unittest.TestCase):
    def test_parses_job_id(self):
        watch = W.Watch.__new__(W.Watch)
        watch.settings = mock.Mock()
        watch.settings.project_root = "/tmp"
        watch.url = "https://www.tiktok.com/@a/live"
        done = mock.Mock(returncode=0, stdout="job abc_20260101_000000 started (worker pid 1)", stderr="")
        with mock.patch("subprocess.run", return_value=done):
            self.assertEqual(watch._start_recording(), "abc_20260101_000000")

    def test_failure_returns_none(self):
        watch = W.Watch.__new__(W.Watch)
        watch.settings = mock.Mock()
        watch.settings.project_root = "/tmp"
        watch.url = "https://www.tiktok.com/@a/live"
        done = mock.Mock(returncode=2, stdout="", stderr="offline")
        with mock.patch("subprocess.run", return_value=done):
            self.assertIsNone(watch._start_recording())


if __name__ == "__main__":
    unittest.main()
