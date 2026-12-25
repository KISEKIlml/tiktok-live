"""Offline unittest coverage; all job/output writes stay in scratch fixtures.

Run: .venv/bin/python -m unittest discover -s tests -p test_accounting_cli.py -v
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import shutil
import copy
import tempfile
import unittest
from unittest.mock import patch

from ttlive import cli
from ttlive.record import RemuxResult
from ttlive.state import JobPaths
from ttlive.util import atomic_write_json, read_json

SCRATCH = Path(tempfile.gettempdir())


class Fixture(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="ttlive-accounting-", dir=SCRATCH)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.paths = JobPaths.create(self.root / "state", "offline_fixture")
        self.output = self.root / "output"
        (self.output / "segments").mkdir(parents=True)
        (self.output / "mp4").mkdir()
        self.status = {"job_id": self.paths.job_id, "phase": "stopped", "pid": None,
                       "ffmpeg_pid": None, "output_dir": str(self.output), "mp4_files": []}
        self.env = patch.dict(os.environ, {"TTLIVE_STATE": str(self.root / "state"),
                                          "TTLIVE_OUTPUT_ROOT": str(self.output)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.net = patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden"))
        self.net.start()
        self.addCleanup(self.net.stop)

    def file(self, name, data=b"fixture"):
        path = self.output / "mp4" / name
        path.write_bytes(data)
        return path

    def capture(self, fn, *args, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = fn(*args, **kwargs)
        return result, out.getvalue()

    def persist(self):
        atomic_write_json(self.paths.status_json, self.status)


class AccountingTests(Fixture):
    def summarize(self, items):
        from ttlive.accounting import summarize_mp4s
        return summarize_mp4s(items)

    def test_separates_attempts_files_valid_products_and_failed_segments(self):
        good = self.file("good.mp4")
        failed = self.file("failed.mp4", b"")
        items = [{"segment": "a01_0.ts", "output": str(good), "ok": True, "duration": 1.125},
                 {"segment": "a01_1.ts", "output": str(failed), "ok": False, "duration": 99},
                 {"segment": "a01_2.ts", "output": str(self.output / "missing.mp4"), "ok": True, "duration": 90}]
        result = self.summarize(items)
        self.assertEqual((result["remux_attempts"], result["mp4_file_count"], result["mp4_ok_count"],
                          result["mp4_count"], result["mp4_failed_count"], result["mp4_total_duration"]),
                         (3, 2, 1, 1, 2, 1.125))
        self.assertEqual(result["unique_coverage"], "unknown")
        self.assertIn("container", result["duration_semantics"])

    def test_last_qualified_product_per_segment_only_and_preserves_history(self):
        first, last, bad = self.file("first.mp4"), self.file("last.mp4"), self.file("bad.mp4")
        items = [{"segment": "s.ts", "output": str(first), "ok": True, "duration": 2},
                 {"segment": "s.ts", "output": str(last), "ok": True, "duration": 3},
                 {"segment": "s.ts", "output": str(bad), "ok": False, "duration": 99}]
        before = json.dumps(items)
        result = self.summarize(items)
        self.assertEqual((result["remux_attempts"], result["mp4_file_count"], result["mp4_ok_count"],
                          result["mp4_failed_count"], result["mp4_total_duration"]), (3, 3, 1, 0, 3))
        self.assertEqual(json.dumps(items), before)

    def test_deduplicates_output_aliases_and_does_not_invent_duration(self):
        output = self.file("same.mp4")
        alias = output.with_name("alias.mp4")
        alias.symlink_to(output)
        items = [{"segment": "one.ts", "output": str(output), "ok": True, "duration": "NaN"},
                 {"segment": "two.ts", "output": str(alias), "ok": True, "duration": 4}]
        result = self.summarize(items)
        self.assertEqual((result["mp4_file_count"], result["mp4_ok_count"], result["mp4_total_duration"]), (1, 1, 4))

    def test_empty_output_is_not_a_valid_product(self):
        output = self.file("empty.mp4", b"")
        result = self.summarize([{"segment": "s.ts", "output": str(output), "ok": True, "duration": 999}])
        self.assertEqual((result["mp4_file_count"], result["mp4_ok_count"], result["mp4_failed_count"], result["mp4_total_duration"]), (1, 0, 1, 0))


class OutputTests(Fixture):
    secret_url = "https://example.invalid/private/key?signature=FAKE_SECRET#fragment"

    def test_logs_resanitize_legacy_worker_events_and_ffmpeg(self):
        for path in (self.paths.worker_log, self.paths.events_jsonl, self.paths.job_dir / "ffmpeg_a01.log"):
            path.write_text(f"input {self.secret_url} Cookie: sessionid=FAKE_COOKIE\n")
        self.persist()
        result, out = self.capture(cli.cmd_logs, argparse.Namespace(job=self.paths.job_id, tail=80, ffmpeg=True))
        self.assertEqual(result, 0)
        self.assertNotIn("FAKE_SECRET", out)
        self.assertNotIn("FAKE_COOKIE", out)
        self.assertNotIn("/private/key", out)

    def test_json_recursively_sanitizes_values_and_sensitive_keys(self):
        self.status.update(error=self.secret_url, nested={"Cookie": "FAKE_COOKIE", "Authorization": "Bearer FAKE_AUTH",
                                                        "url": self.secret_url, "list": [{"token": "FAKE_TOKEN"}]})
        _, out = self.capture(cli._print_status_detail, self.paths, self.status, as_json=True)
        payload = json.loads(out)
        self.assertNotIn("FAKE_", out)
        self.assertNotIn("/private/key", out)
        self.assertEqual(payload["nested"]["Cookie"], "<redacted>")
        self.assertEqual(self.status["nested"]["Cookie"], "FAKE_COOKIE")

    def test_status_exposes_accounting_health_retry_times_and_disk_provenance(self):
        good, failed = self.file("good.mp4"), self.file("bad.mp4")
        self.status.update(recording_started_at="2026-01-01T00:00:00+00:00", recording_ended_at="2026-01-01T00:00:02+00:00",
                           last_write_at="2026-01-01T00:00:02+00:00", stop_reason="low_disk", disk_free_gib=6,
                           health={"ok": False, "reason": "stalled"}, last_ffmpeg_error={"code": "network"},
                           retry={"active": False, "remaining_seconds": 5, "deadline_seconds": 20},
                           mp4_files=[{"segment": "a.ts", "output": str(good), "ok": True, "duration": 2},
                                      {"segment": "b.ts", "output": str(failed), "ok": False, "duration": 99}])
        _, out = self.capture(cli._print_status_detail, self.paths, self.status)
        for expected in ("Ended:", "Health:", "Last FFmpeg error:", "Retry:", "remux_attempts=2", "files=2", "ok=1", "failed_segments=1", "container", "unknown", "低磁盘", "snapshot", "current query"):
            self.assertIn(expected, out)
        _, raw = self.capture(cli._print_status_detail, self.paths, self.status, as_json=True)
        data = json.loads(raw)
        self.assertEqual((data["mp4_total_duration"], data["summary"]["mp4_total_duration"]), (2, 2))
        self.assertIn("disk_free_gib_current", data)
        self.assertIn("last_write_age_seconds", data)

    def test_status_queries_latest_local_mtime_and_marks_worker_snapshot(self):
        source = self.output / "segments/a01_00000.ts"
        source.write_bytes(b"offline fixture")
        self.status["last_write_at"] = "2020-01-01T00:00:00+00:00"
        _, raw = self.capture(cli._print_status_detail, self.paths, self.status, as_json=True)
        data = json.loads(raw)
        self.assertNotEqual(data["last_write_at"], self.status["last_write_at"])
        self.assertEqual(data["last_write_at_worker_snapshot"], self.status["last_write_at"])
        self.assertLess(data["last_write_age_seconds"], 10)
        self.assertIn("mtime", data["last_write_source"])
        self.assertIn("worker-reported", data["recording_ended_at_semantics"])

    def test_all_json_is_valid_array_and_recomputed(self):
        self.persist()
        other = JobPaths.create(self.root / "state", "offline_other")
        atomic_write_json(other.status_json, {**self.status, "job_id": other.job_id, "error": self.secret_url})
        _, out = self.capture(cli.cmd_status, argparse.Namespace(all=True, job=None, json=True))
        data = json.loads(out)
        self.assertEqual(len(data), 2)
        self.assertNotIn("FAKE_SECRET", out)
        self.assertTrue(all("mp4_ok_count" in entry for entry in data))

    def test_start_does_not_claim_success_with_no_audio_or_unhealthy_writer(self):
        for extra in ({"quality": {"audio_codec": ""}},
                      {"quality": {"audio_codec": "aac"}, "health": {"ok": False}},
                      {"quality": {"audio_codec": "aac"}, "health": {"ok": True, "audio_ok": False}}):
            _, out = self.capture(cli._print_start_result, self.paths, {**self.status, "phase": "recording", **extra})
            self.assertNotIn("✓ 已开录", out)
            self.assertIn("未确认", out)

    def test_start_allows_old_audio_job_but_marks_legacy_health(self):
        _, out = self.capture(cli._print_start_result, self.paths, {**self.status, "phase": "recording", "quality": {"audio_codec": "aac"}})
        self.assertIn("✓ 已开录", out)
        self.assertIn("legacy", out)
        self.assertIn("./bin/ttlive", out)
        self.assertNotIn("./ttlive ", out)

    def test_start_accepts_parent_worker_state_health_but_not_stalled(self):
        healthy = {**self.status, "phase": "recording", "quality": {"audio_codec": "aac"},
                   "health": {"state": "ok", "ffmpeg_alive": True}}
        self.assertTrue(cli._start_confirmed(healthy))
        healthy["health"] = {"state": "stalled", "ffmpeg_alive": True}
        self.assertFalse(cli._start_confirmed(healthy))
        healthy["health"] = {"state": "ok", "ffmpeg_alive": False}
        self.assertFalse(cli._start_confirmed(healthy))

    def test_json_missing_job_returns_json_not_plaintext(self):
        _, out = self.capture(cli.cmd_status, argparse.Namespace(all=False, job="not_found", json=True))
        self.assertEqual(json.loads(out)["error"], "job_not_found")

    def test_gap_labels_are_estimates_not_exact_missing_periods(self):
        self.status["summary"] = {"gaps": [{"seconds": 5, "after": "a.ts", "before": "b.ts"}]}
        _, out = self.capture(cli._print_status_detail, self.paths, self.status)
        self.assertIn("估算", out)
        self.assertIn("birth/mtime", out)
        self.assertNotIn("Missing periods", out)


class SynchronousRemuxer:
    """Deterministic substitute for the local remux dependency, not media evidence."""
    calls = []
    succeed = False

    def __init__(self, paths, on_result, stop_event, existing=None):
        self.paths, self.on_result = paths, on_result
        self.results = list(existing or [])
        self.seen = set()

    def start(self):
        pass

    def enqueue(self, row, tolerant=False):
        if row.filename in self.seen:
            return False
        self.seen.add(row.filename)
        self.calls.append(row.filename)
        output = self.paths.mp4_dir / f"part_{len(self.results) + 1:05d}.mp4"
        if self.succeed:
            output.write_bytes(b"offline-test-product")
        result = RemuxResult(segment=row.filename, source=str(row.path), output=str(output),
                             ok=self.succeed, duration=2 if self.succeed else 999,
                             possibly_truncated=tolerant, error="" if self.succeed else "bad tail")
        self.results.append(result)
        self.on_result(result)
        return True

    def drain(self, timeout=0):
        pass

    def stop(self):
        pass


class RecoveryTests(Fixture):
    def setUp(self):
        super().setUp()
        self.tail = self.output / "segments/a01_00000.ts"
        self.tail.write_bytes(b"invalid test tail")
        SynchronousRemuxer.calls = []
        SynchronousRemuxer.succeed = False
        patcher = patch.object(cli, "Remuxer", SynchronousRemuxer)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(cli, "probe_media", return_value={"format": {"duration": "2"}})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.persist()

    def test_unchanged_failed_tail_is_not_retried_but_changed_source_can_recover(self):
        status, _ = self.capture(cli.recover_job, self.paths, self.status)
        self.assertEqual(len(SynchronousRemuxer.calls), 1)
        self.assertEqual(status["mp4_ok_count"], 0)
        status, _ = self.capture(cli.recover_job, self.paths, read_json(self.paths.status_json))
        self.assertEqual(len(SynchronousRemuxer.calls), 1)
        self.assertFalse(cli._needs_recovery(self.paths, status))
        self.tail.write_bytes(b"changed local fixture tail")
        self.assertTrue(cli._needs_recovery(self.paths, status))
        SynchronousRemuxer.succeed = True
        status, _ = self.capture(cli.recover_job, self.paths, status)
        self.assertEqual((len(SynchronousRemuxer.calls), len(status["mp4_files"])), (2, 2))
        self.assertEqual((status["mp4_ok_count"], status["mp4_failed_count"], status["mp4_total_duration"]), (1, 0, 2))
        first_recovered_at = status["recovered_at"]
        status, _ = self.capture(cli.recover_job, self.paths, status)
        self.assertEqual((len(SynchronousRemuxer.calls), status["recovered_at"]), (2, first_recovered_at))
        local = read_json(self.paths.manifest_json)
        output = read_json(self.output / "manifest.json")
        saved = read_json(self.paths.status_json)
        self.assertEqual(local, output)
        self.assertEqual(local["summary"], saved["summary"])
        self.assertEqual(local["mp4_files"], saved["mp4_files"])
        self.assertEqual(local["mp4_total_duration"], 2)

    def test_successful_tail_is_not_remuxed_a_second_time(self):
        SynchronousRemuxer.succeed = True
        first, _ = self.capture(cli.recover_job, self.paths, self.status)
        second, _ = self.capture(cli.recover_job, self.paths, first)
        self.assertEqual(len(SynchronousRemuxer.calls), 1)
        self.assertEqual((second["mp4_ok_count"], second["mp4_total_duration"]), (1, 2))
        self.assertEqual(second["completed_segments"], 1)

    def test_ambiguous_writers_block_even_if_status_has_a_tracked_pid(self):
        self.status["ffmpeg_pid"] = 1000001
        def alive(pid):
            return pid in (1000001, 1000002)
        commands = {pid: f"ffmpeg -i fixture -f segment {self.output}/segments/a01_%05d.ts" for pid in (1000001, 1000002)}
        with patch.object(cli, "pid_alive", side_effect=alive), patch.object(cli, "find_processes", return_value=list(commands)), patch.object(cli, "pid_cmdline", side_effect=lambda pid: commands[pid]), patch.object(cli, "signal_pid") as signals, patch.object(cli, "wait_pid_gone", return_value=True):
            status, _ = self.capture(cli.recover_job, self.paths, self.status)
        self.assertFalse(signals.called)
        self.assertEqual(SynchronousRemuxer.calls, [])
        self.assertIn("recovery_error", status)

    def test_unverified_process_blocks_and_returns_nonzero_cli(self):
        self.status["ffmpeg_pid"] = 1000001
        self.persist()
        with patch.object(cli, "pid_alive", side_effect=lambda pid: pid == 1000001), patch.object(cli, "pid_cmdline", return_value="ffmpeg unrelated"), patch.object(cli, "find_processes", return_value=[]):
            code, _ = self.capture(cli.cmd_recover, argparse.Namespace(job=self.paths.job_id))
        self.assertEqual(code, 1)
        self.assertEqual(SynchronousRemuxer.calls, [])

    def test_csv_failures_are_also_idempotent(self):
        (self.output / "segments/a01.csv").write_text(f"{self.tail.name},0,2\n")
        first, _ = self.capture(cli.recover_job, self.paths, self.status)
        second, _ = self.capture(cli.recover_job, self.paths, first)
        self.assertEqual(len(SynchronousRemuxer.calls), 1)
        self.assertEqual(second["mp4_failed_count"], 1)

    def test_new_tail_does_not_drop_previous_tail_from_segment_accounting(self):
        SynchronousRemuxer.succeed = True
        first, _ = self.capture(cli.recover_job, self.paths, self.status)
        (self.output / "segments/a02_00000.ts").write_bytes(b"second offline fixture")
        second, _ = self.capture(cli.recover_job, self.paths, first)
        self.assertEqual((second["completed_segments"], second["mp4_ok_count"], second["recorded_seconds"]), (2, 2, 4))

    def test_stale_snapshot_does_not_repeat_already_completed_recovery(self):
        stale = copy.deepcopy(self.status)
        self.capture(cli.recover_job, self.paths, self.status)
        self.capture(cli.recover_job, self.paths, stale)
        self.assertEqual(len(SynchronousRemuxer.calls), 1)

    def test_no_pending_recovery_reconciles_legacy_accounting_and_both_manifests(self):
        good = self.file("good.mp4")
        self.status["mp4_files"] = [{"segment": self.tail.name, "source": str(self.tail), "output": str(good), "ok": True, "duration": 2}]
        self.status["mp4_total_duration"] = 999
        self.status["summary"] = {"mp4_count": 99, "mp4_total_duration": 999,
                                  "gaps": [{"after": "a.ts", "before": "b.ts", "seconds": 5}]}
        self.persist()
        atomic_write_json(self.output / "manifest.json", {"unrelated_metadata": "keep", "summary": self.status["summary"]})
        status, _ = self.capture(cli.recover_job, self.paths, self.status)
        self.assertEqual(SynchronousRemuxer.calls, [])
        saved = read_json(self.paths.status_json)
        local = read_json(self.paths.manifest_json)
        output = read_json(self.output / "manifest.json")
        self.assertEqual(saved["mp4_total_duration"], 2)
        self.assertEqual(local, output)
        self.assertEqual(saved["summary"], output["summary"])
        self.assertEqual(output["unrelated_metadata"], "keep")
        self.assertNotIn("recovered_at", status)
        self.assertTrue(output["summary"]["gaps"][0]["estimated"])
        self.assertIn("estimate", output["summary"]["timeline_duration_semantics"].lower())
        _, shown = self.capture(cli._print_status_detail, self.paths, saved, as_json=True)
        self.assertEqual(json.loads(shown)["summary"], saved["summary"])

    def test_stale_active_status_without_pending_media_becomes_terminal_after_writer_gate(self):
        good = self.file("good.mp4")
        self.status.update(phase="stopping", current_segment=self.tail.name,
                           mp4_files=[{"segment": self.tail.name, "output": str(good), "ok": True, "duration": 2}])
        self.persist()
        result, _ = self.capture(cli.recover_job, self.paths, self.status)
        self.assertIn(result["phase"], cli.TERMINAL_PHASES)
        self.assertIsNone(result["current_segment"])
        self.assertIsNone(result["ffmpeg_pid"])
        self.assertEqual(SynchronousRemuxer.calls, [])

    def test_process_scan_failure_is_fail_closed(self):
        with patch.object(cli.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "denied")):
            result, _ = self.capture(cli.recover_job, self.paths, self.status)
        self.assertIn("recovery_error", result)
        self.assertEqual(SynchronousRemuxer.calls, [])

    def test_untracked_remux_is_never_signalled_as_a_writer(self):
        with patch.object(cli, "find_processes", return_value=[1000001]), patch.object(cli, "pid_alive", side_effect=lambda pid: pid == 1000001), patch.object(cli, "pid_cmdline", return_value=f"ffmpeg -i {self.tail} -c copy {self.output}/mp4/out.mp4"), patch.object(cli, "signal_pid") as signaler:
            status, _ = self.capture(cli.recover_job, self.paths, self.status)
        self.assertFalse(signaler.called)
        self.assertNotIn("recovery_error", status)

    def test_segment_input_in_job_dir_does_not_authorize_signalling_other_output(self):
        self.status["ffmpeg_pid"] = 1000001
        command = f"ffmpeg -i {self.tail} -f segment {self.root}/unrelated_%05d.ts"
        with patch.object(cli, "find_processes", return_value=[1000001]), patch.object(cli, "pid_alive", side_effect=lambda pid: pid == 1000001), patch.object(cli, "pid_cmdline", return_value=command), patch.object(cli, "signal_pid") as signaler, patch.object(cli, "wait_pid_gone", return_value=True):
            result, _ = self.capture(cli.recover_job, self.paths, self.status)
        self.assertFalse(signaler.called)
        self.assertIn("recovery_error", result)

    def test_untracked_ambiguous_segment_writer_is_not_silently_ignored(self):
        command = f"ffmpeg -i input -f segment {self.output}/segments with spaces/a01_%05d.ts"
        with patch.object(cli, "find_processes", return_value=[1000001]), patch.object(cli, "pid_alive", side_effect=lambda pid: pid == 1000001), patch.object(cli, "pid_cmdline", return_value=command), patch.object(cli, "signal_pid") as signaler, patch.object(cli, "wait_pid_gone", return_value=True):
            result, _ = self.capture(cli.recover_job, self.paths, self.status)
        self.assertFalse(signaler.called)
        self.assertIn("recovery_error", result)
        self.assertEqual(SynchronousRemuxer.calls, [])

    def test_worker_pid_file_blocks_even_if_status_lost_pid(self):
        self.paths.worker_pid.write_text("1000001")
        with patch.object(cli, "pid_alive", side_effect=lambda pid: pid == 1000001):
            result, _ = self.capture(cli.recover_job, self.paths, self.status)
        self.assertIn("recovery_error", result)
        self.assertEqual(SynchronousRemuxer.calls, [])

    def test_live_worker_is_never_recovered(self):
        self.status["pid"] = 1000001
        with patch.object(cli, "pid_alive", side_effect=lambda pid: pid == 1000001):
            status, _ = self.capture(cli.recover_job, self.paths, self.status)
        self.assertEqual(SynchronousRemuxer.calls, [])
        self.assertIn("recovery_error", status)


class StopTests(Fixture):
    def test_stop_requests_immediately_signal_verified_worker_before_waiting(self):
        self.status.update(pid=1000001, phase="reconnecting")
        self.persist()
        final = {**self.status, "phase": "stopped", "pid": None, "stop_reason": "user"}
        seen = []
        def send(pid, sig, marker):
            saved = read_json(self.paths.status_json)
            self.assertEqual((saved["phase"], saved["requested_stop_reason"]), ("stopping", "user"))
            self.assertIn("stop_requested_at", saved)
            self.assertTrue(self.paths.stop_flag.is_file())
            self.assertEqual((pid, marker), (1000001, str(self.paths.job_dir)))
            seen.append("signal")
            return True
        def wait(paths, timeout):
            self.assertEqual(seen, ["signal"])
            return final
        with patch.object(cli, "pid_alive", side_effect=lambda pid: pid == 1000001), patch.object(cli, "pid_cmdline", return_value=f"python -m ttlive _worker {self.paths.job_dir}"), patch.object(cli, "signal_pid", side_effect=send), patch.object(cli, "_wait_terminal", side_effect=wait):
            code, out = self.capture(cli.cmd_stop, argparse.Namespace(job=self.paths.job_id, timeout=90))
        self.assertEqual(code, 0)
        self.assertIn("remux_attempts=0", out)

    def test_stop_rejects_recycled_worker_pid_without_stop_or_recovery(self):
        self.status.update(pid=1000001, phase="probing")
        self.persist()
        with patch.object(cli, "pid_alive", side_effect=lambda pid: pid == 1000001), patch.object(cli, "pid_cmdline", return_value="python unrelated"), patch.object(cli, "signal_pid") as sender, patch.object(cli, "recover_job") as recover, patch.object(cli, "_wait_terminal") as wait:
            code, _ = self.capture(cli.cmd_stop, argparse.Namespace(job=self.paths.job_id, timeout=90))
        self.assertEqual(code, 1)
        self.assertFalse(sender.called)
        self.assertFalse(wait.called)
        self.assertFalse(recover.called)
        self.assertFalse(self.paths.stop_flag.exists())

    def test_failed_immediate_signal_does_not_wait_or_report_success(self):
        self.status.update(pid=1000001, phase="probing")
        self.persist()
        with patch.object(cli, "pid_alive", side_effect=lambda pid: pid == 1000001), patch.object(cli, "pid_cmdline", return_value=f"python -m ttlive _worker {self.paths.job_dir}"), patch.object(cli, "signal_pid", return_value=False), patch.object(cli, "recover_job") as recover, patch.object(cli, "_wait_terminal") as wait:
            code, _ = self.capture(cli.cmd_stop, argparse.Namespace(job=self.paths.job_id, timeout=90))
        self.assertEqual(code, 1)
        self.assertFalse(wait.called)
        self.assertFalse(recover.called)

    def test_wait_terminal_returns_promptly_if_worker_died_before_final_status(self):
        self.status.update(pid=1000001, phase="stopping")
        self.persist()
        with patch.object(cli, "pid_alive", return_value=False), patch.object(cli.time, "sleep", side_effect=AssertionError("must not wait on a dead worker")):
            status = cli._wait_terminal(self.paths, 90)
        self.assertEqual(status["phase"], "stopping")


class RealRecoveryTests(Fixture):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local FFmpeg/ffprobe required")
    def test_real_local_remux_and_cli_status_agree_and_are_idempotent(self):
        root = Path(__file__).resolve().parent.parent
        source = root / "tests/media/h264_short.flv"
        self.assertTrue(source.is_file(), "requires the repository's offline media fixture")
        tail = self.output / "segments/a01_00000.ts"
        proc = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", str(source),
                               "-t", "2", "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-f", "mpegts", str(tail)],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.persist()
        recovered, _ = self.capture(cli.recover_job, self.paths, self.status)
        self.assertNotIn("recovery_error", recovered)
        self.assertEqual((recovered["remux_attempts"], recovered["mp4_file_count"], recovered["mp4_ok_count"], recovered["mp4_failed_count"]), (1, 1, 1, 0))
        self.assertGreater(recovered["mp4_total_duration"], 0)
        again, _ = self.capture(cli.recover_job, self.paths, recovered)
        self.assertEqual(again["mp4_files"], recovered["mp4_files"])
        self.assertEqual(len(list((self.output / "mp4").glob("*.mp4"))), 1)
        proc = subprocess.run([str(root / "bin/ttlive"), "status", self.paths.job_id, "--json"],
                              cwd=root, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        displayed = json.loads(proc.stdout)
        manifest = read_json(self.paths.manifest_json)
        self.assertEqual(manifest, read_json(self.output / "manifest.json"))
        self.assertEqual(manifest["summary"], read_json(self.paths.status_json)["summary"])
        self.assertEqual(displayed["mp4_total_duration"], manifest["summary"]["mp4_total_duration"])
        self.assertEqual(displayed["summary"], manifest["summary"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local FFmpeg/ffprobe required")
    def test_real_bad_tail_is_not_remuxed_repeatedly(self):
        (self.output / "segments/a01_00000.ts").write_bytes(b"not media")
        self.persist()
        first, _ = self.capture(cli.recover_job, self.paths, self.status)
        second, _ = self.capture(cli.recover_job, self.paths, first)
        self.assertEqual((second["remux_attempts"], second["mp4_ok_count"], second["mp4_failed_count"], second["mp4_total_duration"]), (1, 0, 1, 0))
        self.assertEqual(first["mp4_files"], second["mp4_files"])


if __name__ == "__main__":
    unittest.main()
