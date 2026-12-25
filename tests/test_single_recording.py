"""Single-file recording and finalization regressions, local media only."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from ttlive import cli, products, record
from ttlive.accounting import summarize_mp4s
from ttlive.config import get_settings
from ttlive.state import JobPaths
from ttlive.util import atomic_write_json

SCRATCH = Path(tempfile.gettempdir())
MEDIA = Path(__file__).parent / 'media'


class SingleModeContractTests(unittest.TestCase):
    def test_default_is_single_file(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_settings().segment_seconds, 0)

    def test_explicit_segment_mode_remains_available(self):
        with mock.patch.dict(os.environ, {'TTLIVE_SEGMENT_SECONDS': '4'}):
            self.assertEqual(get_settings().segment_seconds, 4)

    def test_direct_writer_recognition_requires_its_output_path(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            paths = JobPaths.create(Path(tmp), 'identity')
            direct = ['ffmpeg', '-i', 'http://127.0.0.1/mock', '-c', 'copy',
                      '-f', 'mpegts', str(paths.segments_dir / 'a01.ts')]
            with mock.patch.object(cli, 'pid_cmdline', return_value=shlex.join(direct)):
                self.assertTrue(cli._is_segment_writer(123, paths))
            reader = ['ffmpeg', '-i', str(paths.segments_dir / 'a01.ts'), '-f', 'null', '-']
            with mock.patch.object(cli, 'pid_cmdline', return_value=shlex.join(reader)):
                self.assertFalse(cli._is_segment_writer(123, paths))


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Local FFmpeg required')
class SingleMediaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ttlive-single-', dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.paths = JobPaths.create(self.root / 'state', 'single_20261108_200000')
        self.job = {'job_id': self.paths.job_id, 'author': 'single', 'created_at': '2026-11-08T20:00:00+08:00',
                    'segment_seconds': 0, 'recording_mode': 'single', 'keep_mp4_only': False}
        self.output = products.create_output_dir(self.root / 'out', 'single', '单文件测试', self.job)
        self.paths.segments_dir, self.paths.mp4_dir = self.output / 'segments', self.output / 'mp4'
        self.job['output_dir'] = str(self.output)
        atomic_write_json(self.paths.job_json, self.job)

    def ffmpeg(self, *args):
        p = subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-n', *args],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)

    def make_parts(self, incompatible=False):
        results = []
        remux = record.Remuxer(self.paths, lambda _: None, threading.Event())
        for i in range(2):
            source = self.paths.segments_dir / f'a{i + 1:02d}.ts'
            if incompatible and i == 1:
                self.ffmpeg('-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=30',
                            '-f', 'lavfi', '-i', 'sine=sample_rate=44100', '-t', '2',
                            '-c:v', 'libx264', '-preset', 'ultrafast', '-threads:v', '1', '-c:a', 'aac', str(source))
            else:
                self.ffmpeg('-i', str(MEDIA / 'h264_short.flv'), '-t', '2', '-c', 'copy', str(source))
            info = record.probe_media(source)
            duration = float(info['format']['duration'])
            row = record.SegmentRow(f'a{i + 1:02d}', source.name, source, 0, duration)
            result = remux._remux(row, False)
            self.assertTrue(result.ok, result.error)
            results.append(result.as_dict())
            (self.paths.segments_dir / f'a{i + 1:02d}.csv').write_text(f'{source.name},0,{duration}\n')
        status = {**self.job, 'phase': 'stopped', 'pid': None, 'ffmpeg_pid': None,
                  'output_layout_version': 2, 'mp4_files': results, 'completed_segments': 2,
                  'recording_started_at': '2026-11-08T20:00:01+08:00'}
        status.update(summarize_mp4s(results))
        atomic_write_json(self.paths.status_json, status)
        atomic_write_json(self.paths.manifest_json, status)
        atomic_write_json(self.output / 'manifest.json', status)
        return status

    def test_direct_recorder_writes_one_source_without_timer_rotation(self):
        rec = record.Recorder(self.paths, 1, str(MEDIA / 'h264_short.flv'), {}, 0)
        self.addCleanup(lambda: rec.stop(grace=1))
        self.assertNotIn('-segment_time', rec.command())
        rec.start()
        rec.proc.wait(timeout=20)
        self.assertFalse(rec.alive())
        self.assertEqual(len(rec.all_segments()), 1)
        self.assertEqual(rec.all_segments()[0].name, 'a01.ts')
        rows = rec.read_rows()
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0].duration, 7.5)
        self.assertEqual(rows[0].path.name, 'a01.ts')

    def test_unfinished_source_is_not_presented_as_closed(self):
        rec = record.Recorder(self.paths, 1, 'http://127.0.0.1/mock', {}, 0)
        source = self.paths.segments_dir / 'a01.ts'
        source.write_bytes(b'not a finalized writer')
        self.assertEqual(rec.read_rows(), [])
        self.assertFalse(rec.csv_path.exists())

    def test_same_format_connections_become_one_mp4(self):
        original = self.make_parts()
        sources = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.paths.segments_dir.glob('*.ts')}
        final = products.postprocess_job(self.paths)
        self.assertEqual(final['mp4_ok_count'], 1)
        self.assertEqual(final['single_file']['state'], 'complete')
        self.assertEqual(final['single_file']['part_count'], 2)
        self.assertEqual(len(list(self.paths.mp4_dir.glob('*.mp4'))), 1)
        self.assertEqual(len({x['output'] for x in final['mp4_files']}), 1)
        for p, digest in sources.items():
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), digest)
        master = Path(final['single_file']['output'])
        self.assertGreater(float(record.probe_media(master)['format']['duration']), 3.8)

    def test_partial_inventory_survives_cleanup_and_a_repair_can_complete_it(self):
        status = self.make_parts()
        good, repair = status['mp4_files']
        # A failed remux, plus a TS left behind before a remux record was saved.
        status['mp4_files'] = [good, {**repair, 'ok': False, 'error': 'bad DTS'}]
        orphan = self.paths.segments_dir / 'a03.ts'
        orphan.write_bytes(b'local truncated fixture')
        atomic_write_json(self.paths.status_json, status)
        partial = products.postprocess_job(self.paths, keep_mp4_only=True)
        self.assertEqual(partial['single_file']['state'], 'partial')
        self.assertEqual(partial['coverage']['passed'], 1)
        self.assertEqual(set(partial['coverage']['missing']), {'a02.ts', 'a03.ts'})
        self.assertEqual(len(list(self.paths.segments_dir.glob('*.ts'))), 3)
        # A manifest-only source must still count after the disk copy is gone.
        orphan.unlink()
        manifest = json.loads(self.paths.manifest_json.read_text())
        manifest['segments'] = [{'filename': 'a03.ts'}]
        atomic_write_json(self.paths.manifest_json, manifest)
        self.assertIn('a03.ts', products.postprocess_job(self.paths)['coverage']['missing'])
        # Retry both unresolved sources. Old failed attempts remain in the ledger.
        manifest['segments'] = []
        atomic_write_json(self.paths.manifest_json, manifest)
        status = json.loads(self.paths.status_json.read_text())
        shutil.copyfile(self.paths.segments_dir / 'a01.ts', orphan)
        remux = record.Remuxer(self.paths, lambda _: None, threading.Event())
        for name in ('a02.ts', 'a03.ts'):
            source = self.paths.segments_dir / name
            item = remux._remux(record.SegmentRow(source.stem, name, source, 0, 2), False)
            self.assertTrue(item.ok, item.error)
            status['mp4_files'].append(item.as_dict())
        atomic_write_json(self.paths.status_json, status)
        final = products.postprocess_job(self.paths)
        self.assertEqual(final['coverage']['passed'], 3)
        self.assertEqual(final['single_file']['part_count'], 3)
        self.assertFalse(final['coverage']['missing'])
        self.assertEqual(final['single_file']['state'], 'complete')

    def test_merged_recovery_is_idempotent(self):
        self.make_parts()
        first = products.postprocess_job(self.paths)
        master = Path(first['single_file']['output'])
        digest = hashlib.sha256(master.read_bytes()).hexdigest()
        self.assertEqual(cli._recovery_inventory(self.paths, first)[1], [])
        recovered = cli.recover_job(self.paths, first)
        self.assertNotIn('recovery_error', recovered)
        self.assertEqual(recovered['mp4_ok_count'], 1)
        self.assertEqual(hashlib.sha256(master.read_bytes()).hexdigest(), digest)
        self.assertEqual(len(list(self.paths.mp4_dir.glob('*.mp4'))), 1)

    def test_incompatible_quality_is_preserved_and_reported(self):
        self.make_parts(incompatible=True)
        final = products.postprocess_job(self.paths)
        self.assertEqual(final['mp4_ok_count'], 2)
        self.assertEqual(final['single_file']['state'], 'incompatible')
        self.assertEqual(len(list(self.paths.mp4_dir.glob('*.mp4'))), 2)
        self.assertEqual(len(list(self.paths.segments_dir.glob('*.ts'))), 2)

    def test_failed_merge_validation_preserves_parts_and_sources(self):
        self.make_parts()
        with mock.patch.object(products, 'full_decode', side_effect=products.ProductUnsafe('test decode failure')):
            final = products.postprocess_job(self.paths)
        self.assertEqual(final['mp4_ok_count'], 2)
        self.assertEqual(final['single_file']['state'], 'failed')
        self.assertEqual(len(list(self.paths.mp4_dir.glob('*.mp4'))), 2)
        self.assertEqual(len(list(self.paths.segments_dir.glob('*.ts'))), 2)

    def test_grouped_sources_are_retained_for_recovery_with_keep_only(self):
        self.make_parts()
        final = products.postprocess_job(self.paths, keep_mp4_only=True)
        self.assertEqual(final['mp4_ok_count'], 1)
        self.assertEqual(len(list(self.paths.segments_dir.glob('*.ts'))), 2)

    def test_unrelated_reused_worker_pid_does_not_block_finalization(self):
        status = self.make_parts()
        status['pid'] = 123456
        with mock.patch.object(products, 'pid_alive', side_effect=lambda p: p == 123456), \
             mock.patch.object(cli, 'pid_cmdline', return_value='/System/Library/ScreenTimeMonitor'):
            products.assert_stopped(self.paths, status)


class SingleDefaultFlowTests(unittest.TestCase):
    def test_default_cli_records_one_file_and_ignores_recycled_terminal_pid(self):
        from tests.mock_server import MockServer, MockState
        from tests.test_all import base_env, cleanup, newest_job, read_status, run_cli, stop_job, wait_for_status
        with tempfile.TemporaryDirectory(prefix='ttlive-single-flow-', dir=SCRATCH) as tmp:
            root = Path(tmp)
            unrelated = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(120)'])
            state = MockState(author='single', live_id='single_live')
            state.streams = {'h264_360p30': str(MEDIA / 'h264_360p30.flv')}
            state.duration = {'h264_360p30': 40}
            server = MockServer(state).start()
            env = base_env(root, server.url + '/api/resolve')
            env.pop('TTLIVE_SEGMENT_SECONDS', None)
            legacy = root / 'state/jobs/single_20261107_010000'
            legacy.mkdir(parents=True)
            (legacy / 'status.json').write_text(json.dumps({'job_id': legacy.name, 'author': 'single',
                'phase': 'recovered', 'pid': unrelated.pid, 'ffmpeg_pid': None}))
            try:
                proc = run_cli('start', 'https://www.tiktok.com/@single/live', '--wait', '60', env=env, timeout=90)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                job = newest_job(root / 'state')
                active = wait_for_status(root / 'state', job, lambda s: s.get('recorded_seconds', 0) >= 8)
                self.assertEqual(active['segment_seconds'], 0)
                self.assertEqual(active['recording_mode'], 'single')
                output = Path(active['output_dir'])
                self.assertEqual(len(list((output / 'segments').glob('*.ts'))), 1)
                proc = stop_job(env, job)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                final = read_status(root / 'state', job)
                self.assertEqual(final['mp4_ok_count'], 1)
                self.assertEqual(final['mp4_failed_count'], 0)
                self.assertEqual(final['single_file']['state'], 'complete')
                self.assertEqual(len(list((output / 'mp4').glob('*.mp4'))), 1)
                self.assertIsNone(unrelated.poll())
                movie = Path(final['single_file']['output'])
                info = record.probe_media(movie)
                video = next(s for s in info['streams'] if s['codec_type'] == 'video')
                audio = next(s for s in info['streams'] if s['codec_type'] == 'audio')
                print(f"\nSINGLE_FILE_FLOW: MP4=1 TS=1 width={video['width']} height={video['height']} "
                      f"fps={video['r_frame_rate']} codecs={video['codec_name']}+{audio['codec_name']} "
                      f"duration={info['format']['duration']}s unrelated_pid_alive=True")
            finally:
                cleanup(root)
                server.stop()
                if unrelated.poll() is None:
                    unrelated.terminate()
                    unrelated.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
