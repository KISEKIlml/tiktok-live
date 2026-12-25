"""Product layout, migration and destructive-cleanup safety regressions."""
from __future__ import annotations

import copy
import fcntl
import os
import shlex
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ttlive import cli, products
from ttlive.record import Remuxer, SegmentRow
from ttlive.state import JobPaths
from ttlive.util import atomic_write_json, file_signature, read_json, sha256_file


class ProductTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ttlive-products-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.paths = JobPaths.create(self.root / "state", "tester_20261107_012434")
        self.output = self.root / "out/@tester/2026-11-07/live001"
        (self.output / "segments").mkdir(parents=True)
        (self.output / "mp4").mkdir()
        self.job = {"job_id": self.paths.job_id, "author": "tester",
                    "created_at": "2026-11-07T01:24:34+08:00", "output_root": str(self.root / "out")}
        self.status = {**self.job, "phase": "stopped", "pid": None, "ffmpeg_pid": None,
                       "output_dir": str(self.output), "title": "中文 / 日本語:直播",
                       "mp4_files": [], "completed_segments": 1,
                       "recording_started_at": "2026-11-07T01:25:16+08:00",
                       "summary": {"segments": 1, "note": "preserve timing evidence"}}
        self.source = self.output / "segments/a01_00000.ts"
        self.source.write_bytes(b"original transport stream")
        self.media = self.output / "mp4/part_00001.mp4"
        self.media.write_bytes(b"validated product")
        self.item = {"segment": self.source.name, "source": str(self.source), "output": str(self.media),
                     "ok": True, "decode_ok": True, "duration": 2.0, "height": 1080,
                     "width": 1920, "fps": 59.999, "video_codec": "h264", "audio_codec": "aac",
                     "size_bytes": self.media.stat().st_size, "sha256": sha256_file(self.media),
                     "source_signature": file_signature(self.source), "possibly_truncated": False}
        self.status["mp4_files"] = [self.item]
        self.persist()

    def persist(self):
        atomic_write_json(self.paths.job_json, self.job)
        atomic_write_json(self.paths.status_json, self.status)
        manifest = {**self.status, "segments": [{"filename": self.source.name, "attempt": "a01",
                                                "start": 0, "end": 2, "duration": 2}]}
        atomic_write_json(self.paths.manifest_json, manifest)
        atomic_write_json(self.output / "manifest.json", manifest)

    def test_unicode_title_safe_length_and_unique_directory(self):
        title = "日本語/中文:\n" + "好" * 150
        first = products.create_output_dir(self.root / "new", "tester", title, self.job)
        second = products.create_output_dir(self.root / "new", "tester", title, self.job)
        self.assertEqual(first.parent.name, "@tester")
        self.assertTrue(first.name.startswith("2026-11-07_01-24-34__日本語_中文"))
        self.assertLess(len(first.name.encode()), 240)
        self.assertNotEqual(first, second)
        self.assertNotIn("\n", first.name)
        self.assertTrue((first / "segments").is_dir())

    def test_dry_run_does_not_move_or_delete(self):
        before = self.paths.status_json.read_bytes()
        result = products.postprocess_job(self.paths, migrate=True, keep_mp4_only=True, dry_run=True)
        self.assertTrue(result["product_plan"]["moves"])
        self.assertEqual(self.paths.status_json.read_bytes(), before)
        self.assertTrue(self.source.exists())
        self.assertTrue(self.media.exists())

    def test_migration_updates_both_manifests_recovery_and_separates_failures(self):
        bad = self.output / "mp4/part_00002.mp4"
        bad.write_bytes(b"failed output")
        self.status["mp4_files"].append({"segment": "bad.ts", "output": str(bad), "ok": False})
        self.persist()
        atomic_write_json(self.paths.job_dir / "recovery.json", {"nested": {"output": str(self.media)}})
        result = products.postprocess_job(self.paths, migrate=True)
        destination = Path(result["output_dir"])
        self.assertEqual(destination.parent, self.root / "out/@tester")
        self.assertIn("中文", destination.name)
        self.assertFalse(self.output.exists())
        good = Path(result["mp4_files"][0]["output"])
        self.assertEqual(good.parent, destination / "mp4")
        self.assertIn("tester_2026-11-07_01-24-34_00001_1080p60_H264", good.name)
        self.assertEqual(Path(result["mp4_files"][1]["output"]).parent, destination / "failed")
        self.assertTrue((destination / "segments" / self.source.name).exists())
        self.assertEqual(read_json(self.paths.manifest_json), read_json(destination / "manifest.json"))
        self.assertEqual(read_json(self.paths.job_dir / "recovery.json")["nested"]["output"], str(good))
        self.assertIn("01:25:16", (destination / "录制信息.txt").read_text())
        self.assertTrue(list(self.paths.job_dir.glob("products-backup-*.json")))

    def test_repeated_organize_is_idempotent(self):
        first = products.postprocess_job(self.paths, migrate=True)
        second = products.postprocess_job(self.paths, migrate=True)
        self.assertEqual(first["output_dir"], second["output_dir"])
        self.assertEqual(first["mp4_files"], second["mp4_files"])
        self.assertEqual(len(list(Path(second["output_dir"]).glob("mp4/*.mp4"))), 1)

    def test_migration_rolls_back_when_metadata_commit_fails(self):
        original = products.atomic_write_json
        failed = False
        def fail_once(path, payload):
            nonlocal failed
            if path == self.paths.status_json and not failed:
                failed = True
                raise OSError("injected metadata write failure")
            return original(path, payload)
        with patch.object(products, "atomic_write_json", side_effect=fail_once):
            with self.assertRaises(OSError):
                products.postprocess_job(self.paths, migrate=True)
        self.assertTrue(self.source.exists())
        self.assertTrue(self.media.exists())
        self.assertEqual(read_json(self.paths.status_json)["output_dir"], str(self.output))

    def test_interrupted_directory_move_is_recovered_on_next_organize(self):
        rename = Path.rename
        def interrupted(path, target):
            result = rename(path, target)
            if path == self.output:
                raise KeyboardInterrupt("interrupted immediately after directory rename")
            return result
        with patch.object(Path, "rename", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                products.postprocess_job(self.paths, migrate=True)
        self.assertTrue((self.paths.job_dir / "products.pending.json").exists())
        result = products.postprocess_job(self.paths, migrate=True)
        self.assertFalse((self.paths.job_dir / "products.pending.json").exists())
        self.assertEqual(sha256_file(Path(result["mp4_files"][0]["output"])), self.item["sha256"])
        self.assertTrue((Path(result["output_dir"]) / "segments" / self.source.name).exists())

    def test_migration_never_overwrites_existing_destination(self):
        target = self.root / "out/@tester" / products.session_basename(self.job, self.status["title"])
        target.mkdir()
        marker = target / "keep.txt"
        marker.write_text("existing unrelated session")
        result = products.postprocess_job(self.paths, migrate=True)
        self.assertNotEqual(Path(result["output_dir"]), target)
        self.assertEqual(marker.read_text(), "existing unrelated session")

    def test_cleanup_requires_explicit_opt_in(self):
        with patch.object(products, "verify_product") as verify:
            products.postprocess_job(self.paths)
        verify.assert_not_called()
        self.assertTrue(self.source.exists())

    def test_cleanup_deletes_only_verified_source_and_is_idempotent(self):
        with patch.object(products, "verify_product", return_value={"full_decode": True}) as verify:
            result = products.postprocess_job(self.paths, keep_mp4_only=True)
            repeated = products.postprocess_job(self.paths, keep_mp4_only=True)
        self.assertEqual(verify.call_count, 1)
        self.assertFalse(self.source.exists())
        self.assertEqual(result["ts_cleanup"]["deleted_count"], 1)
        self.assertEqual(repeated["ts_cleanup"]["freed_bytes"], len(b"original transport stream"))
        self.assertEqual(result["completed_segments"], 1)
        self.assertEqual(read_json(self.paths.manifest_json)["segments"][0]["duration"], 2)
        self.assertTrue(Path(result["mp4_files"][0]["output"]).exists())

    def test_cleanup_preserves_failure_truncated_changed_or_untracked_source(self):
        cases = ["failed", "truncated", "changed", "missing_signature", "missing_product", "wrong_hash"]
        for case in cases:
            with self.subTest(case=case):
                item = copy.deepcopy(self.item)
                self.source.write_bytes(b"original transport stream")
                item["source_signature"] = file_signature(self.source)
                if case == "failed": item["ok"] = False
                if case == "truncated": item["possibly_truncated"] = True
                if case == "changed": self.source.write_bytes(b"source changed")
                if case == "missing_signature": item.pop("source_signature")
                if case == "missing_product": item["output"] = str(self.output / "mp4/missing.mp4")
                if case == "wrong_hash": item["sha256"] = "0" * 64
                self.media.write_bytes(b"validated product")
                self.status["mp4_files"] = [item]
                self.persist()
                with patch.object(products, "full_decode", return_value={"frames": 60}):
                    products.postprocess_job(self.paths, keep_mp4_only=True)
                self.assertTrue(self.source.exists(), case)

    def test_full_decode_error_preserves_source(self):
        with patch.object(products, "verify_product", side_effect=products.ProductUnsafe("corrupt middle")):
            result = products.postprocess_job(self.paths, keep_mp4_only=True)
        self.assertTrue(self.source.exists())
        self.assertEqual(result["ts_cleanup"]["deleted_count"], 0)
        self.assertIn("corrupt middle", str(result["ts_cleanup"]))

    def test_source_changed_during_validation_is_preserved(self):
        def change(*args):
            self.source.write_bytes(b"changed while validating")
            return {"full_decode": True}
        with patch.object(products, "verify_product", side_effect=change):
            products.postprocess_job(self.paths, keep_mp4_only=True)
        self.assertTrue(self.source.exists())

    def test_live_worker_and_concurrent_recover_block_processing(self):
        self.status["pid"] = os.getpid()
        self.persist()
        # Model the actual worker command; a live, unrelated test-runner PID is
        # the PID-reuse case and may legitimately coexist with a stopped job.
        command = shlex.join(["ttlive", "_worker", str(self.paths.job_dir)])
        with patch.object(cli, "pid_cmdline", return_value=command), self.assertRaises(products.ProductUnsafe):
            products.postprocess_job(self.paths, keep_mp4_only=True)
        self.status["pid"] = None
        self.persist()
        with open(self.paths.job_dir / ".recover.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(products.ProductUnsafe):
                products.postprocess_job(self.paths)
        self.assertTrue(self.source.exists())

    def test_external_symlink_is_never_deleted_or_moved(self):
        external = self.root / "outside.ts"
        external.write_bytes(b"keep external")
        self.source.unlink()
        self.source.symlink_to(external)
        self.item["source_signature"] = file_signature(external)
        self.persist()
        with patch.object(products, "verify_product", return_value={}):
            products.postprocess_job(self.paths, keep_mp4_only=True)
        self.assertTrue(external.exists())
        self.assertTrue(self.source.is_symlink())

    def test_deletion_intent_survives_interruption_after_unlink(self):
        unlink = Path.unlink
        def interrupted(path, *args, **kwargs):
            result = unlink(path, *args, **kwargs)
            if path == self.source:
                raise KeyboardInterrupt("interrupted after deleting verified source")
            return result
        with patch.object(products, "verify_product", return_value={"full_decode": True}), patch.object(Path, "unlink", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                products.postprocess_job(self.paths, keep_mp4_only=True)
        self.assertFalse(self.source.exists())
        self.assertEqual(read_json(self.paths.manifest_json)["ts_cleanup"]["entries"][self.source.name]["state"], "deleting")
        resumed = products.postprocess_job(self.paths, keep_mp4_only=True)
        self.assertEqual(resumed["ts_cleanup"]["deleted_count"], 1)
        self.assertEqual(resumed["summary"]["segments"], 1)

    def test_cleaner_preserves_product_modified_during_validation(self):
        def change(source, output, item):
            output.write_bytes(b"replaced during decode")
            return {"full_decode": True}
        with patch.object(products, "verify_product", side_effect=change):
            products.postprocess_job(self.paths, keep_mp4_only=True)
        self.assertTrue(self.source.exists())

    def test_full_decode_rejects_zero_exit_without_frames_or_completed_progress(self):
        for stdout, stderr in (("progress=end\n", ""), ("frame=20\n", ""), ("frame=20\nprogress=end\n", "decode error")):
            with self.subTest(stdout=stdout, stderr=stderr):
                done = subprocess.CompletedProcess([], 0, stdout, stderr)
                with patch.object(products.subprocess, "run", return_value=done) as run:
                    with self.assertRaises(products.ProductUnsafe):
                        products.full_decode(self.media, 10)
                self.assertNotIn("-t", run.call_args.args[0], "Must decode the whole file")

    def test_cli_start_watch_and_organize_flags(self):
        parser = cli.build_parser()
        for command in ("start", "watch"):
            args = parser.parse_args([command, "https://www.tiktok.com/@tester/live", "--keep-mp4-only"])
            self.assertTrue(args.keep_mp4_only)
        self.assertFalse(parser.parse_args(["organize", self.paths.job_id]).apply)

    def test_watch_and_detached_watch_forward_cleanup_option(self):
        from ttlive.watch import Watch
        watch = Watch("https://www.tiktok.com/@tester/live", keep_mp4_only=True)
        with patch("ttlive.watch.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "job demo started", "")) as run:
            self.assertEqual(watch._start_recording(), "demo")
        self.assertIn("--keep-mp4-only", run.call_args.args[0])
        args = cli.build_parser().parse_args(["watch", watch.url, "--detach", "--keep-mp4-only"])
        with patch("ttlive.cli.get_settings") as settings, patch("ttlive.cli.subprocess.Popen") as spawn:
            settings.return_value.logs_dir = self.root / "logs"
            settings.return_value.project_root = self.root
            cli._spawn_watch_detached(args)
        self.assertIn("--keep-mp4-only", spawn.call_args.args[0])

    def test_stop_during_cleanup_does_not_signal_or_kill_worker(self):
        self.status.update(pid=1000001, products_processing={"state": "running"})
        self.persist()
        with patch("ttlive.cli.get_settings") as settings, patch.object(cli, "pid_alive", return_value=True), \
             patch.object(cli, "_worker_matches", return_value=True), patch.object(cli, "signal_pid") as signaler, \
             patch.object(cli, "_wait_terminal", return_value=self.status), patch.object(cli, "_print_status_detail"):
            settings.return_value.state_root = self.root / "state"
            args = cli.build_parser().parse_args(["stop", self.paths.job_id])
            self.assertEqual(cli.cmd_stop(args), 0)
        signaler.assert_not_called()
        self.assertFalse(self.paths.stop_flag.exists())

    def test_real_copy_remux_full_decode_cleanup_and_recovery_keep_metadata(self):
        sample = Path(__file__).parent / "media/h264_short.flv"
        proc = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(sample),
                               "-t", "2", "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
                               "-f", "mpegts", str(self.source)], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.paths.segments_dir = self.output / "segments"
        self.paths.mp4_dir = self.output / "mp4"
        self.media.unlink()
        result = Remuxer(self.paths, lambda _: None, threading.Event())._remux(
            SegmentRow("a01", self.source.name, self.source, 0, 2), False)
        self.assertTrue(result.ok, result.error)
        self.status["mp4_files"] = [result.as_dict()]
        self.persist()
        cleaned = products.postprocess_job(self.paths, keep_mp4_only=True)
        self.assertFalse(self.source.exists())
        self.assertEqual(cleaned["ts_cleanup"]["deleted_count"], 1)
        # A later recover must not erase the interval of an intentionally removed TS.
        recovered = cli.recover_job(self.paths, cleaned)
        self.assertEqual(recovered["completed_segments"], 1)
        self.assertEqual(read_json(self.paths.manifest_json)["summary"]["segments"], 1)
        self.assertEqual(recovered["mp4_ok_count"], 1)
        # A newly discovered closed segment must retain the cleaned predecessor.
        second = self.output / "segments/a02_00000.ts"
        proc = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", cleaned["mp4_files"][0]["output"],
                               "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-f", "mpegts", str(second)],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        (self.output / "segments/a02.csv").write_text(f"{second.name},0,2\n")
        recovered = cli.recover_job(self.paths, recovered)
        self.assertEqual(recovered["completed_segments"], 2)
        self.assertEqual(len(read_json(self.paths.manifest_json)["segments"]), 2)
        self.assertEqual(recovered["mp4_ok_count"], 2)


if __name__ == "__main__":
    unittest.main()
