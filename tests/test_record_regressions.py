"""Offline regressions for recording, diagnostics and log confidentiality.

All generated files live in the temporary test directory. No TikTok/production writes.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from ttlive import record
from ttlive.state import JobPaths
from ttlive.util import redact_url, sanitize_text

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = Path(tempfile.gettempdir())


class ScratchTestCase(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix="ttlive-record-regression-", dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def details(self, text, code=183):
        path = self.root / "errors.log"
        path.write_text(text)
        return record.ffmpeg_error_details(path, code)


class SanitizationTests(unittest.TestCase):
    def test_cookie_and_auth_redact_entire_header_value(self):
        raw = ("Cookie: sessionid=FAKE_SESSION; other=FAKE_OTHER; preference=FAKE_PREF\r\n"
               "Set-Cookie: sid=FAKE_SID; Path=/; secret=FAKE_EXTRA\n"
               "Authorization: Bearer FAKE_BEARER\n"
               "[hevc] Invalid NAL unit size (9083 > 1526).\n")
        safe = sanitize_text(raw)
        self.assertFalse(any(secret in safe for secret in (
            "FAKE_SESSION", "FAKE_OTHER", "FAKE_PREF", "FAKE_SID", "FAKE_EXTRA", "FAKE_BEARER")))
        self.assertIn("Invalid NAL unit size", safe)

    def test_empty_headers_do_not_hide_next_diagnostic_and_sanitizer_is_idempotent(self):
        raw = "Cookie: \nInvalid NAL unit size\nAuthorization:\r\nError muxing a packet\n"
        safe = sanitize_text(raw)
        self.assertIn("Invalid NAL unit size", safe)
        self.assertIn("Error muxing a packet", safe)
        safe_url = sanitize_text("https://cdn.example/private?sign=FAKE\n")
        self.assertEqual(sanitize_text(safe_url), safe_url)

    def test_signed_urls_and_quoted_secrets_hide_userinfo_path_query(self):
        safe = sanitize_text("https://FAKE_USER:FAKE_PASSWORD@cdn.example/FAKE_PATH?sign=FAKE_SIGN&expire=FAKE_EXPIRE\n"
                             'sign="FAKE_VALUE"; token=FAKE_TOKEN\nError muxing a packet')
        self.assertFalse(any(secret in safe for secret in (
            "FAKE_USER", "FAKE_PASSWORD", "FAKE_PATH", "FAKE_SIGN", "FAKE_EXPIRE", "FAKE_VALUE", "FAKE_TOKEN")))
        self.assertIn("Error muxing a packet", safe)
        self.assertEqual(redact_url("https://user:password@cdn.example:8443/path"),
                         "https://cdn.example:8443/<redacted>")


class ClassificationTests(ScratchTestCase):
    def test_multi_layer_evidence_not_overridden_by_eof(self):
        details = self.details("[tls] IO error: End of file\n[hevc] Invalid NAL unit size (9083 > 1526).\n"
                               "[out] Error muxing a packet\n")
        self.assertEqual(details["code"], "truncated")
        self.assertEqual(details["exit_code"], 183)
        joined = "\n".join(details["evidence"])
        for token in ("network", "NAL unit", "mux", "End of file"):
            self.assertIn(token, joined)
        self.assertIn("truncated", details["summary"])
        self.assertEqual(record.classify_ffmpeg_error(self.root / "errors.log", 183), "truncated")

    def test_http_priorities_and_context(self):
        for suffix, expected in (("HTTP error 429", "rate_limited"),
                                 ("Server returned 403 Forbidden", "access_denied"),
                                 ("Server returned 404 Not Found", "not_found")):
            with self.subTest(expected=expected):
                self.assertEqual(self.details("Invalid NAL unit size\nEnd of file\n" + suffix)["code"], expected)
        self.assertEqual(self.details("path=/eof429/a183.ts\n", 183)["code"], "unknown")
        self.assertEqual(self.details("", 183)["code"], "unknown")

    def test_network_and_mux_demux_errors_are_not_clean_eof(self):
        for text, code in (("[tls] IO error: End of file", "network"),
                           ("Error during demuxing: Input/output error", "network"),
                           ("[tls] Unknown error", "network"),
                           ("Error muxing a packet\nEnd of file", "mux_error"),
                           ("Error during demuxing: broken input", "demux_error")):
            with self.subTest(code=code, text=text):
                self.assertEqual(self.details(text, 0)["code"], code)
        self.assertEqual(self.details("", 0)["code"], "eof")
        self.assertEqual(self.details("End of file", 0)["code"], "eof")

    def test_evidence_sanitized_before_truncation_and_scan_not_tail_only(self):
        text = ("HTTP error 429 https://cdn.example/path?sign=FAKE_SIGN\n"
                + "frame=1\n" * 20000 + "Error during demuxing: Input/output error\n")
        details = self.details(text, 0)
        self.assertEqual(details["code"], "rate_limited")
        self.assertNotIn("FAKE_SIGN", str(details))
        self.assertIn("Input/output error", "\n".join(details["evidence"]))

    def test_readonly_real_production_logs(self):
        paths = sorted((ROOT / "var/jobs").glob("*/ffmpeg_*.log"))
        if not paths:
            self.skipTest("No historical production logs available")
        checked = 0
        for path in paths:
            text = path.read_text(errors="replace")
            if "Invalid NAL unit size" in text:
                details = record.ffmpeg_error_details(path, 183)
                self.assertEqual(details["code"], "truncated", path.name)
                self.assertTrue(any("mux" in line.lower() for line in details["evidence"]), path.name)
                checked += 1
            elif "Error during demuxing: Input/output error" in text:
                self.assertEqual(record.ffmpeg_error_details(path, 0)["code"], "network", path.name)
                checked += 1
        self.assertGreater(checked, 0)


class RecorderOutputTests(ScratchTestCase):
    def recorder(self, script):
        paths = JobPaths.create(self.root, "fake")
        rec = record.Recorder(paths, 1, "https://cdn.example/FAKE_INPUT?sign=FAKE_INPUT_SIGN", {}, 5)
        rec.command = lambda: [sys.executable, "-u", "-c", script]
        self.addCleanup(lambda: rec.stop(grace=1))
        return rec

    def test_fake_process_chunked_secrets_cr_long_lines_and_pipe_pressure(self):
        script = '''import os,time
os.write(2,b"Cookie: first=FAKE_COOKIE_ONE;")
time.sleep(.03)
os.write(2,b" second=FAKE_COOKIE_TWO\\nAuthorization: Bearer FAKE_AUTH\\r")
os.write(1,b"https")
time.sleep(.03)
os.write(1,b"://user:FAKE_PASSWORD@cdn.example/FAKE_PATH?si")
time.sleep(.03)
os.write(1,b"gn=FAKE_SIGN&expire=FAKE_EXPIRE\\n")
os.write(2,b"https://cdn.example/"+b"X"*1000000+b"?sign=FAKE_LONG_SIGN\\r")
for i in range(6000):
    os.write(1,b"frame=123 fps=30 speed=1.0x\\r")
os.write(2,b"[hevc] Invalid NAL unit size (9083 > 1526).\\n")
os.write(2,b"unfinished https://cdn.example/FAKE_TAIL?sign=FAKE_TAIL_SIGN")
'''
        rec = self.recorder(script)
        rec.start()
        deadline = time.monotonic() + 10
        while rec.alive() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertFalse(rec.alive(), "child blocked on its output PIPE")
        self.assertEqual(rec.exit_code, 0)
        # Natural process exit must finalize its reader, even without stop().
        reader = getattr(rec, "_reader_thread", None)
        self.assertIsNotNone(reader, "Recorder needs a managed output reader")
        self.assertFalse(reader.is_alive(), "reader outlived child")
        self.assertIsNone(rec._log_handle)
        text = rec.log_path.read_text()
        self.assertFalse(any(secret in text for secret in (
            "FAKE_COOKIE_ONE", "FAKE_COOKIE_TWO", "FAKE_AUTH", "FAKE_PASSWORD", "FAKE_PATH",
            "FAKE_SIGN", "FAKE_EXPIRE", "FAKE_LONG_SIGN", "FAKE_TAIL", "FAKE_INPUT")), "raw secrets reached disk")
        self.assertIn("Invalid NAL unit size", text)
        self.assertIn("frame=123", text)
        self.assertLess(rec.log_path.stat().st_size, 500000)

    def test_stop_drains_output_and_joins_reader(self):
        rec = self.recorder('import os,signal,time\nsignal.signal(signal.SIGINT, lambda *_: (os.write(2,b"final Error muxing a packet\\n"),exit(0)))\nos.write(1,b"ready\\n")\nwhile True: time.sleep(.01)')
        rec.start()
        deadline = time.monotonic() + 3
        while "ready" not in rec.log_tail() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(rec.stop(grace=2), 0)
        self.assertIn("final Error muxing", rec.log_path.read_text())
        self.assertFalse(rec._reader_thread.is_alive())

    def test_progress_only_renews_when_media_time_advances(self):
        rec = self.recorder('import os,time\nos.write(1,b"out_time_us=1000000\\nprogress=continue\\n")\ntime.sleep(.35)\nos.write(1,b"out_time_ms=1000000\\nframe=100\\n")\ntime.sleep(.35)\nos.write(1,b"out_time_us=2500000\\nprogress=end\\n")')
        rec.start()
        deadline = time.monotonic() + 2
        while not rec.progress_snapshot() and time.monotonic() < deadline:
            time.sleep(.01)
        first = rec.progress_snapshot()
        self.assertEqual(first["media_seconds"], 1.0)
        time.sleep(.45)
        self.assertEqual(rec.progress_snapshot(), first, "Repeated timestamps must not look healthy")
        rec.proc.wait(timeout=3)
        self.assertFalse(rec.alive())
        last = rec.progress_snapshot()
        self.assertEqual(last["media_seconds"], 2.5)
        self.assertGreater(last["updated_monotonic"], first["updated_monotonic"])
        self.assertTrue(last["updated_at"])

    def test_stdout_progress_cannot_split_stderr_cookie_redaction(self):
        rec = self.recorder('import os,time\nos.write(2,b"Cookie: first=FAKE_FIRST; ")\nos.write(1,b"out_time_us=1000000\\n")\ntime.sleep(.05)\nos.write(2,b"second=FAKE_SECOND\\n")')
        rec.start()
        rec.proc.wait(timeout=3)
        self.assertFalse(rec.alive())
        text = rec.log_path.read_text()
        self.assertFalse(any(secret in text for secret in ("FAKE_FIRST", "FAKE_SECOND")), "Interleaved streams broke header redaction")
        self.assertEqual(rec.progress_snapshot()["media_seconds"], 1.0)

    def test_malformed_progress_does_not_kill_output_consumer(self):
        rec = self.recorder('import os\nos.write(1,b"out_time_us="+b"9"*6000+b"\\n")\nos.write(2,b"useful Error muxing a packet\\n")')
        rec.start()
        rec.proc.wait(timeout=3)
        self.assertFalse(rec.alive())
        self.assertIn("useful Error muxing", rec.log_path.read_text())
        self.assertEqual(rec.progress_snapshot(), {})

    def test_descendant_inherited_pipe_cannot_keep_reader_alive(self):
        rec = self.recorder('import subprocess,sys\nsubprocess.Popen([sys.executable,"-c","import time;time.sleep(2)"])\nprint("parent complete")')
        rec.start()
        rec.proc.wait(timeout=3)
        started = time.monotonic()
        self.assertFalse(rec.alive())
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertFalse(rec._reader_thread.is_alive())
        self.assertIn("parent complete", rec.log_path.read_text())

    def test_spawn_failure_closes_log(self):
        rec = self.recorder("")
        rec.command = lambda: [str(self.root / "no-such-ffmpeg")]
        with self.assertRaises(OSError):
            rec.start()
        self.assertIsNone(rec._log_handle)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Local FFmpeg required")
class LocalMediaTests(ScratchTestCase):
    sample = ROOT / "tests/media/h264_short.flv"

    def setUp(self):
        super().setUp()
        if not self.sample.is_file():
            self.skipTest("Bundled local FLV sample not available")

    def run_ffmpeg(self, *args):
        proc = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args],
                              capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, sanitize_text(proc.stderr.decode(errors="replace")))

    def test_record_and_remux_mandatory_audio_video_copy_maps(self):
        paths = JobPaths.create(self.root, "maps")
        rec = record.Recorder(paths, 1, str(self.sample), {}, 5)
        command = rec.command()
        self.assertNotIn("0:a:0?", command)
        self.assertIn("0:a:0", command)
        self.assertEqual(command[command.index("-c") + 1], "copy")
        video_only = self.root / "video-only.ts"
        self.run_ffmpeg("-i", str(self.sample), "-t", "2", "-an", "-c", "copy", str(video_only))
        remuxer = record.Remuxer(paths, lambda _: None, threading.Event())
        row = record.SegmentRow("a01", video_only.name, video_only, 0, 2)
        result = remuxer._remux(row, False)
        self.assertFalse(result.ok)
        self.assertFalse(Path(result.output).exists(), "Optional audio map silently wrote video-only MP4")
        self.assertTrue(video_only.exists())

    def test_decode_seek_all_audio_video_tracks_and_missing_audio(self):
        okay, error = record.decode_check(self.sample, seconds=1, seek_seconds=3)
        self.assertTrue(okay, error)
        video_only = self.root / "video-only.ts"
        self.run_ffmpeg("-i", str(self.sample), "-t", "2", "-an", "-c", "copy", str(video_only))
        okay, error = record.decode_check(video_only, seconds=1, seek_seconds=0)
        self.assertFalse(okay)
        self.assertTrue(error)
        completed = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(record.subprocess, "run", return_value=completed) as run:
            record.decode_check(self.sample, seconds=1, seek_seconds=3.5)
        command = run.call_args.args[0]
        maps = [command[i + 1] for i, value in enumerate(command) if value == "-map"]
        self.assertTrue("0" in maps or ("0:v" in maps and "0:a" in maps), "Must decode all A/V tracks")
        self.assertIn("3.5", command)

    def test_probe_media_accepts_timeout_budget(self):
        completed = subprocess.CompletedProcess([], 0, '{"streams": []}', "")
        with mock.patch.object(record.subprocess, "run", return_value=completed) as run:
            self.assertEqual(record.probe_media(self.sample, timeout=1.25), {"streams": []})
        self.assertEqual(run.call_args.kwargs["timeout"], 1.25)

    def test_decode_zero_exit_with_stderr_error_is_not_healthy(self):
        completed = subprocess.CompletedProcess([], 0, "", "Error during demuxing: Input/output error")
        with mock.patch.object(record.subprocess, "run", return_value=completed):
            okay, error = record.decode_check(self.sample)
        self.assertFalse(okay)
        self.assertIn("Input/output error", error)

    def test_truncated_local_input_diagnostics(self):
        truncated = self.root / "truncated.flv"
        data = self.sample.read_bytes()
        truncated.write_bytes(data[:len(data) // 2 + 17])
        okay, error = record.decode_check(truncated, seconds=20, seek_seconds=0)
        self.assertFalse(okay)
        self.assertTrue(error)
        path = self.root / "truncated.log"
        proc = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(truncated),
                               "-map", "0:v", "-map", "0:a", "-c", "copy", "-f", "null", "-"],
                              capture_output=True, text=True, timeout=30)
        path.write_text(sanitize_text(proc.stderr))
        self.assertNotEqual(record.ffmpeg_error_details(path, proc.returncode)["code"], "eof")

    def test_local_record_remux_copy_happy_path(self):
        paths = JobPaths.create(self.root, "local")
        rec = record.Recorder(paths, 1, str(self.sample), {}, 4)
        rec.start()
        deadline = time.monotonic() + 10
        while rec.alive() and time.monotonic() < deadline:
            time.sleep(.02)
        try:
            self.assertFalse(rec.alive())
            self.assertEqual(rec.exit_code, 0, rec.log_tail())
            rows = rec.read_rows()
            self.assertTrue(rows)
            # segment reset_timestamps must not reset FFmpeg's progress clock.
            self.assertGreaterEqual(rec.progress_snapshot()["media_seconds"], 7.5)
            self.assertLess(rec.progress_snapshot()["media_seconds"], 9)
            self.assertGreaterEqual(len(rows), 2)
            remuxer = record.Remuxer(paths, lambda _: None, threading.Event())
            result = remuxer._remux(rows[0], False)
            self.assertTrue(result.ok, result.error)
            self.assertEqual((result.video_codec, result.audio_codec), ("h264", "aac"))
            self.assertTrue(result.decode_ok)
        finally:
            rec.stop(grace=1)


if __name__ == "__main__":
    unittest.main()
