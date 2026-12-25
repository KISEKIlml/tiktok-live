"""Offline regressions: no TikTok access and no production paths."""
from __future__ import annotations

import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ttlive.config import get_settings
from ttlive.probe import Candidate, ProbeReport
from ttlive.resolve import ResolveError, ResolvedStream
from ttlive.retry import RetryBudget
from ttlive.state import JobPaths
from ttlive.worker import Worker


class WorkerRegressions(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ttlive-worker-regression-", dir=Path(tempfile.gettempdir()))
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.settings = replace(get_settings(), state_root=root / "state", output_root=root / "out")
        self.settings.output_root.mkdir()
        self.worker = Worker(JobPaths.create(self.settings.state_root, "unit"), "https://www.tiktok.com/@unit/live", self.settings)

    def _candidate(self, **values):
        data = dict(name="h264_origin", url="http://127.0.0.1/flv", ok=True, codec="h264", width=640, height=360, fps=30, audio_codec="aac")
        data.update(values)
        return Candidate(**data)

    def _recorder(self):
        media = Mock(spec=Path)
        media.stat.side_effect = lambda: SimpleNamespace(st_size=self._size())
        media.name = "a01_00000.ts"
        media.__str__ = Mock(return_value="local-test.ts")
        rec = Mock()
        rec.tag = "a01"
        rec.pid.return_value = 12345
        rec.latest_segment.return_value = media
        rec.all_segments.return_value = [media]
        rec.alive.return_value = True
        rec.started_at = 0
        rec.progress_snapshot.return_value = {"media_seconds": 10.0, "updated_monotonic": 0}
        self.bytes = 300000
        return rec

    def _size(self):
        self.bytes += 100000
        return self.bytes

    def _info(self, audio=True):
        streams = [{"codec_type": "video", "codec_name": "h264", "width": 640, "height": 360, "avg_frame_rate": "30/1"}]
        if audio:
            streams.append({"codec_type": "audio", "codec_name": "aac"})
        return {"streams": streams, "format": {"duration": "10"}}

    def test_missing_live_id_refuses_without_creating_output(self):
        resolved = ResolvedStream("unit", "", "", {"h264_origin": "http://127.0.0.1/live"})
        with patch("ttlive.worker.resolve", return_value=resolved), patch("ttlive.worker.probe_streams", return_value=ProbeReport()):
            self.worker._resolve_and_probe()
        self.assertEqual(self.worker.stop_reason, "live_id_missing")
        self.assertEqual(list(self.settings.output_root.iterdir()), [])

    def test_any_probe_429_stops_even_when_another_tier_is_usable(self):
        resolved = ResolvedStream("unit", "live_1", "", {"h264_origin": "http://127.0.0.1/live"})
        good = self._candidate()
        limited = self._candidate(name="h265_origin", ok=False, error="HTTP 429 retry_after=120")
        report = ProbeReport(candidates=[good, limited], best=good)
        with patch("ttlive.worker.resolve", return_value=resolved), patch("ttlive.worker.probe_streams", return_value=report):
            self.worker._resolve_and_probe()
        self.assertEqual(self.worker.final_phase, "rate_limited")
        self.assertIsNone(self.worker.candidate)

    def test_verification_requires_audio_even_if_candidate_lacked_it(self):
        rec = self._recorder()
        with patch("ttlive.worker.time.sleep"), patch.object(self.worker.stop_event, "wait", return_value=False), patch("ttlive.worker.probe_media", return_value=self._info(False)), patch("ttlive.worker.decode_check", return_value=(True, "")):
            ok, error, _ = self.worker._verify_recording(rec, self._candidate(audio_codec=""))
        self.assertFalse(ok)
        self.assertIn("audio", error)

    def test_verification_rechecks_writer_after_decode(self):
        rec = self._recorder()
        def decode(*args, **kwargs):
            rec.alive.return_value = False
            return True, ""
        with patch("ttlive.worker.time.sleep"), patch.object(self.worker.stop_event, "wait", return_value=False), patch("ttlive.worker.probe_media", return_value=self._info()), patch("ttlive.worker.decode_check", side_effect=decode):
            ok, _, _ = self.worker._verify_recording(rec, self._candidate())
        self.assertFalse(ok, "A writer that died during verification must not be reported recording")

    def test_verification_decodes_recent_tail_not_only_old_head(self):
        rec = self._recorder()
        def decode(*args, **kwargs):
            return (False, "bad tail") if kwargs.get("seek_seconds", 0) > 0 else (True, "")
        with patch("ttlive.worker.time.sleep"), patch.object(self.worker.stop_event, "wait", return_value=False), patch("ttlive.worker.probe_media", return_value=self._info()), patch("ttlive.worker.decode_check", side_effect=decode):
            ok, _, _ = self.worker._verify_recording(rec, self._candidate())
        self.assertFalse(ok, "A valid old head must not hide a corrupt newest tail")

    def test_verification_accepts_growth_across_segment_rotation(self):
        rec = self._recorder()
        old = rec.latest_segment.return_value
        old.stat.side_effect = None
        old.stat.return_value = SimpleNamespace(st_size=400000)
        new = Mock(spec=Path)
        new.name = "a01_00001.ts"
        new.stat.side_effect = lambda: SimpleNamespace(st_size=self._size())
        new.__str__ = Mock(return_value="new-local-test.ts")
        rec.latest_segment.side_effect = [old, new, new, new]
        rec.all_segments.return_value = [old, new]
        with patch.object(self.worker.stop_event, "wait", return_value=False), patch("ttlive.worker.probe_media", return_value=self._info()), patch("ttlive.worker.decode_check", return_value=(True, "")):
            ok, error, _ = self.worker._verify_recording(rec, self._candidate())
        self.assertTrue(ok, error)

    def test_runtime_duration_uses_media_progress_not_wall_clock(self):
        p = Path(self.temp.name) / "a01_00000.ts"
        p.write_bytes(b"local")
        rec = Mock()
        rec.tag = "a01"
        rec.pid.return_value = 12345
        rec.alive.return_value = True
        rec.latest_segment.return_value = p
        rec.read_rows.return_value = []
        rec.progress_snapshot.return_value = {"media_seconds": 10.0, "updated_monotonic": 0}
        self.worker.primary = rec
        self.worker.recorders = [rec]
        with patch("ttlive.worker.file_birth_time", return_value=1):
            self.worker._update_runtime_status()
        self.assertEqual(self.worker.status.data["recorded_seconds"], 10.0)
        self.assertEqual(self.worker.status.data["recorded_duration_basis"], "media_progress")


    def test_stop_during_probe_keeps_user_reason(self):
        resolved = ResolvedStream("unit", "live_1", "", {"h264_origin": "http://127.0.0.1/live"})
        def probe(*args, **kwargs):
            self.worker._request_stop("user")
            return ProbeReport()
        with patch("ttlive.worker.resolve", return_value=resolved), patch("ttlive.worker.probe_streams", side_effect=probe):
            self.worker._resolve_and_probe()
        self.assertEqual(self.worker.stop_reason, "user")
        self.assertIsNone(self.worker.final_phase)

    def test_media_retry_restriction_never_launches_second_recorder(self):
        c = self._candidate()
        self.worker.candidate = c
        self.worker.resolved = ResolvedStream("unit", "live_1", "", {c.name: c.url})
        rec = self._recorder()
        rec.log_path = Path(self.temp.name) / "restricted.log"
        rec.log_path.write_text("Server returned 429 Too Many Requests")
        rec.exit_code = 1
        with (
            patch.object(self.worker.stop_event, "wait", return_value=False),
            patch.object(self.worker, "_resolve_current", return_value=self.worker.resolved) as refresh,
            patch.object(self.worker, "_start_recorder", return_value=rec) as start,
            patch.object(self.worker, "_verify_recording", return_value=(False, "HTTP 429", {})),
            patch.object(self.worker, "_stop_recorder"),
        ):
            self.assertFalse(self.worker._retry_after_exit("network"))
        refresh.assert_called_once()
        self.assertEqual(start.call_count, 1)
        self.assertEqual(self.worker.stop_reason, "rate_limited_media")

    def test_disappeared_quality_uses_only_verified_audio_in_refreshed_room(self):
        origin = self._candidate()
        hd = self._candidate(name="h264_hd", width=320)
        gone = self._candidate(name="gone", width=1920)
        silent = self._candidate(name="silent", width=1920, audio_codec="")
        unverified = self._candidate(name="unverified", width=1920, ok=False)
        w = self.worker
        w.candidate = origin
        w.probe_report = ProbeReport([origin, hd, gone, silent, unverified], origin)
        w.resolved = ResolvedStream("unit", "same_room", "", {c.name: c.url for c in w.probe_report.candidates})
        new = ResolvedStream("unit", "same_room", "", {c.name: "http://127.0.0.1/new/" + c.name for c in [hd, silent, unverified]})
        with patch.object(w, "_resolve_current", return_value=new) as refresh, patch.object(w.stop_event, "wait", return_value=False), patch.object(w, "_start_recorder", return_value=self._recorder()) as start, patch.object(w, "_verify_recording", return_value=(True, "", {})), patch.object(w, "_mark_recording_started"):
            self.assertTrue(w._retry_after_exit("network"))
        self.assertEqual(start.call_args.args[0].name, hd.name)
        self.assertEqual(start.call_args.args[0].url, new.streams[hd.name])
        self.assertEqual(w.retry_budget.attempts, 1)
        refresh.assert_called_once()

    def test_tls_outage_keeps_retrying_then_rotates_only_through_fresh_addresses(self):
        w = self.worker
        current = self._candidate(name="h264_hd", url="http://127.0.0.1/old-hd")
        origin = self._candidate(name="h265_origin", codec="hevc", url="http://127.0.0.1/old-origin")
        w.candidate = current
        w.probe_report = ProbeReport([current, origin], current)
        w.resolved = ResolvedStream("unit", "same_room", "", {c.name: c.url for c in (current, origin)})
        w.retry_budget = RetryBudget(window_seconds=600, max_attempts=24)
        fresh = ResolvedStream("unit", "same_room", "", {
            current.name: "http://127.0.0.1/fresh-hd",
            origin.name: "http://127.0.0.1/fresh-origin",
        })
        clock = [1000.0]

        def wait(seconds):
            clock[0] += seconds
            return False

        def refresh(**_):
            if clock[0] < 1400:
                raise ResolveError("network", "TLS EOF")
            return fresh

        rec = self._recorder()
        rec.log_path = Path(self.temp.name) / "failed.log"
        rec.exit_code = 187
        rec.alive.return_value = False
        rec.log_path.write_text("TLS transport error: End of file\n")
        with (
            patch("ttlive.worker.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(w.stop_event, "wait", side_effect=wait),
            patch.object(w, "_resolve_current", side_effect=refresh) as resolve_room,
            patch.object(w, "_start_recorder", side_effect=[rec, self._recorder()]) as start,
            patch.object(w, "_verify_recording", side_effect=[(False, "TLS EOF", {}), (True, "", {})]),
            patch.object(w, "_stop_recorder"),
            patch.object(w, "_mark_recording_started"),
        ):
            self.assertTrue(w._retry_after_exit("network"))

        self.assertGreater(resolve_room.call_count, 5)
        self.assertEqual([call.args[0].url for call in start.call_args_list],
                         [fresh.streams[current.name], fresh.streams[origin.name]])
        self.assertEqual(w.candidate.name, origin.name)
        self.assertEqual(w.resolved.live_id, "same_room")
        self.assertIsNone(w.final_phase)
        self.assertLess(clock[0], 1600)


class RetryBudgetRegressions(unittest.TestCase):
    def test_short_recovery_cannot_reset_episode(self):
        budget = RetryBudget(120, 60, 5)
        budget.begin(0)
        self.assertTrue(budget.take_attempt(1))
        budget.recovered(5)
        budget.begin(20)
        self.assertEqual(budget.deadline, 120)
        self.assertEqual(budget.attempts, 1)
        self.assertFalse(budget.take_attempt(121))

    def test_stable_progress_can_reset_episode(self):
        budget = RetryBudget(120, 60, 5)
        budget.begin(0)
        budget.take_attempt(1)
        budget.recovered(10)
        self.assertFalse(budget.observe_stable(69))
        self.assertTrue(budget.observe_stable(70))
        budget.begin(80)
        self.assertEqual(budget.deadline, 200)
        self.assertEqual(budget.attempts, 0)

    def test_attempt_cap_enforced_even_inside_time_window(self):
        budget = RetryBudget(120, 60, 3)
        budget.begin(0)
        self.assertEqual([budget.take_attempt(t) for t in (1, 2, 3, 4)], [True, True, True, False])


if __name__ == "__main__":
    unittest.main(verbosity=2)
