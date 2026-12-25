"""Offline recording contracts for both platforms."""
from __future__ import annotations

import json
import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch, Mock

from requests import Response

from ttlive.config import get_settings
from ttlive.probe import ProbeReport, direct_candidates
from ttlive.resolve import ResolveError, ResolvedStream, resolve
from ttlive.state import JobPaths
from ttlive.urls import normalize_live_url, UrlError
from ttlive.watch import Watch, EXIT_OK, EXIT_START_FAILED
from ttlive.worker import Worker

CHANNEL = "https://twitcasting.tv/c:demo"
MEDIA = "https://cdn.twitcasting.tv/media.m3u8?token=never-print"
LIVE = {"movie": {"live": True, "id": 55}, "tc-hls": {"streams": {"high": MEDIA}},
        "llfmp4": {"streams": {"main": "wss://cdn.twitcasting.tv/example"}}}


class TwitCastingTests(unittest.TestCase):
    def test_normalization_and_platform_namespace(self):
        target = normalize_live_url("www.twitcasting.tv/c%3Ademo/movie/55?ref=share")
        self.assertEqual((target.author, target.movie_id, target.url), ("c:demo", "55", CHANNEL + "/movie/55"))
        self.assertNotEqual(normalize_live_url("twitcasting.tv/demo").key,
                            normalize_live_url("tiktok.com/@demo").key)
        for link in ("twitcasting.tv/../a", "twitcasting.tv/f/movie/a", "twitcasting.tv.example.org/a"):
            with self.assertRaises(UrlError):
                normalize_live_url(link)

    def fetch(self, data=LIVE, status=200, url=CHANNEL):
        response = Response()
        response.status_code = status
        response._content = json.dumps(data).encode()
        response.headers["Retry-After"] = "37"
        self.events = []
        with patch("ttlive.resolve.cookie_file", side_effect=AssertionError("TikTok cookie access")), \
             patch("requests.adapters.HTTPAdapter.send", return_value=response) as send:
            try:
                return resolve(url, replace(get_settings(), mock_api=None), on_request=self.events.append)
            finally:
                self.assertNotIn("Cookie", send.call_args.args[0].headers)
                self.assertNotIn("never-print", str(self.events))

    def test_hls_only_with_movie_id(self):
        result = self.fetch(url=CHANNEL + "/movie/55")
        self.assertEqual((result.live_id, result.streams), ("55", {"hls_high": MEDIA}))
        self.assertEqual(result.headers["Origin"], "https://twitcasting.tv")
        self.assertEqual(self.events[0]["category"], "twitcasting_live_api")
        self.assertEqual(result.api_requests, 1)

    def test_no_replays_or_cross_broadcast(self):
        for payload, expected in [({"movie":{"live":False,"id":55}}, "offline"),
                                  (LIVE, "live_id_changed"),
                                  ({"movie":{"live":True,"id":33}}, "stream_unavailable")]:
            with self.assertRaises(ResolveError) as ctx:
                self.fetch(payload, url=CHANNEL + "/movie/33")
            self.assertEqual(ctx.exception.code, expected)

    def test_pinned_movie_offline_is_not_a_changed_id(self):
        with self.assertRaises(ResolveError) as ctx:
            self.fetch({"movie": {"id":55,"live":False}}, url=CHANNEL + "/movie/55")
        self.assertEqual(ctx.exception.code, "offline")

    def test_denied_does_not_retry(self):
        for status in (401,403,429):
            with self.assertRaises(ResolveError) as ctx:
                self.fetch(status=status)
            self.assertEqual((ctx.exception.status, ctx.exception.api_requests), (status, 1))
            if status == 429:
                self.assertEqual(ctx.exception.retry_after, 37)

    def test_watch_uses_platform_and_stops_on_restriction(self):
        watcher = Watch(CHANNEL, notify="none")
        with patch("ttlive.resolve.resolve", side_effect=ResolveError("rate_limited", "429", status=429)), \
             patch("ttlive.watch.query_live", side_effect=AssertionError("wrong platform")), \
             patch.object(watcher, "_start_recording", side_effect=AssertionError("unexpected start")):
            self.assertEqual(watcher.run(), EXIT_START_FAILED)

    def test_repeat_only_for_new_broadcast(self):
        watcher = Watch(CHANNEL, repeat=True, notify="none")
        def room(n):
            return ResolvedStream("c:demo", str(n), "", {"hls_high": MEDIA})
        def finished(reason):
            return dict(recording_started_at="now", live_id=watcher.expected_id, stop_reason=reason)
        ids = []
        with patch("ttlive.resolve.resolve", side_effect=[room(5), room(5), room(6)]), \
             patch.object(watcher, "_start_recording", side_effect=lambda: ids.append(watcher.expected_id) or "job"), \
             patch.object(watcher, "_follow", side_effect=lambda job: finished("offline" if len(ids)==1 else "user")), \
             patch("ttlive.watch.time.sleep"):
            self.assertEqual(watcher.run(), EXIT_OK)
        self.assertEqual(ids, ["5", "6"])
        with self.assertRaises(ValueError):
            Watch(CHANNEL + "/movie/55", repeat=True)


class FastTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        settings = replace(get_settings(), state_root=root, output_root=root)
        paths = JobPaths.create(root, "fast")
        paths.job_json.write_text(json.dumps({"fast_start":True}))
        self.worker = Worker(paths, "https://www.tiktok.com/@fast/live", settings)
        self.room = ResolvedStream("fast", "1", "", {"h264_hd":"second","h265_origin":"first"})

    def test_priority_and_legacy_adapter(self):
        options = direct_candidates({**self.room.streams, "best":"first","h265_ao":"audio","copy":"second"})
        self.assertEqual([(c.name, c.adapter, c.ok) for c in options],
                         [("h265_origin","legacy_hevc",False), ("h264_hd","",False)])
        self.assertEqual(direct_candidates({"hls_low":"low","hls_high":"high"})[0].url, "high")

    def test_watch_id_race_does_not_record(self):
        self.worker.expected_id = "2"
        with patch.object(self.worker, "_resolve_current", return_value=self.room):
            self.worker._resolve_and_probe()
        self.assertEqual(self.worker.stop_reason, "live_id_changed")
        self.assertIsNone(self.worker.output_dir)

    def test_no_upfront_probe_and_fallback_only_after_verification(self):
        w = self.worker
        with patch.object(w,"_resolve_current",return_value=self.room), \
             patch("ttlive.worker.probe_streams", side_effect=AssertionError("slow probe")):
            w._resolve_and_probe()
        self.assertIsNone(w.probe_report.best)
        failed, good = Mock(), Mock()
        failed.alive.return_value = False
        good.alive.return_value = True
        with patch.object(w, "_start_recorder", side_effect=[failed,good]), \
             patch.object(w, "_stop_recorder"), patch.object(w,"_mark_recording_started") as mark, \
             patch.object(w, "_verify_recording",side_effect=[(False,"no audio",{}),(True,"",{})]), \
             patch("ttlive.worker.ffmpeg_error_details",return_value={"code":"network"}):
            w._start_direct()
        self.assertEqual(mark.call_count, 1)
        self.assertEqual(mark.call_args.args[1].url, "second")
        self.assertEqual(w.probe_report.best.url, "second")

    def test_restriction_stops_all_tiers(self):
        w = self.worker
        w.probe_report = ProbeReport(direct_candidates(self.room.streams))
        with patch.object(w,"_start_recorder") as start, patch.object(w,"_stop_recorder"), \
             patch.object(w,"_verify_recording",return_value=(False,"writer exited",{})), \
             patch("ttlive.worker.ffmpeg_error_details",return_value={"code":"rate_limited"}):
            w._start_direct()
        self.assertEqual(w.final_phase,"rate_limited")
        start.assert_called_once()

    def test_refresh_never_reuses_stale_urls(self):
        w = self.worker
        options = direct_candidates(self.room.streams)
        w.probe_report = ProbeReport(options)
        fresh = replace(self.room, streams={"h264_hd":"new"})
        choices = w._reconnect_candidates(fresh, options[0], Counter())
        self.assertEqual([(c.url,c.ok) for c in choices], [("new",False)])
