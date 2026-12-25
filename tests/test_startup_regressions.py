"""Regressions for the 2026-11-08 false startup stops; entirely offline."""
from __future__ import annotations

from email.message import Message
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError

from ttlive import products, record, watch as W
from ttlive.probe import _candidate_from_probe
from ttlive.state import JobPaths

SCRATCH = Path(tempfile.gettempdir())


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Local FFmpeg required')
class LocalStartupValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        cls.tmp = tempfile.TemporaryDirectory(prefix='ttlive-startup-regression-', dir=SCRATCH)
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.flv = cls.root / 'bframes.flv'
        cls.ts = cls.root / 'bframes.ts'
        cls.hevc = cls.root / 'hevc.ts'
        cls.jitter = cls.root / 'jitter.mp4'
        cls.jitter_ts = cls.root / 'jitter.ts'
        cls.ffmpeg('-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=30',
                   '-f', 'lavfi', '-i', 'sine=sample_rate=48000', '-t', '12',
                   '-c:v', 'libx264', '-preset', 'veryfast', '-threads:v', '2',
                   '-x264-params', 'bframes=3:keyint=60:min-keyint=60:scenecut=0',
                   '-b:v', '1800k', '-c:a', 'aac', '-f', 'flv', str(cls.flv))
        cls.ffmpeg('-i', str(cls.flv), '-c', 'copy', '-t', '8', str(cls.ts))
        cls.ffmpeg('-f', 'lavfi', '-i', 'testsrc2=size=160x96:rate=30',
                   '-f', 'lavfi', '-i', 'sine=sample_rate=48000', '-t', '6',
                   '-c:v', 'libx265', '-preset', 'ultrafast', '-x265-params',
                   'pools=1:frame-threads=1:bframes=3:keyint=60:min-keyint=60:scenecut=0:log-level=error',
                   '-c:a', 'aac', str(cls.hevc))
        cls.ffmpeg('-f', 'lavfi', '-i', 'testsrc2=size=160x96:rate=30',
                   '-f', 'lavfi', '-i', 'sine=sample_rate=48000', '-t', '2',
                   '-vf', 'settb=1/90000,setpts=(floor(N*1000/30)+50)*90',
                   '-c:v', 'libx264', '-preset', 'ultrafast', '-threads:v', '1', '-bf', '0',
                   '-fps_mode:v', 'passthrough', '-enc_time_base:v', '1/90000',
                   '-video_track_timescale', '90000', '-c:a', 'aac', str(cls.jitter))
        cls.ffmpeg('-i', str(cls.jitter), '-c', 'copy', str(cls.jitter_ts))

    @staticmethod
    def ffmpeg(*args):
        p = subprocess.run(['ffmpeg', '-hide_banner', '-nostdin', '-v', 'error', '-n', *args],
                           capture_output=True, text=True, timeout=40)
        if p.returncode:
            raise AssertionError(p.stderr)

    def test_recent_bframe_ts_window_is_decodable(self):
        self.assertTrue(record.decode_check(self.ts, seconds=1)[0])
        for seek in (0.166333, 2.5):
            with self.subTest(seek=seek):
                ok, error = record.decode_check(self.ts, seconds=1, seek_seconds=seek)
                self.assertTrue(ok, error)

    def test_recent_hevc_ts_window_is_decodable(self):
        self.assertTrue(record.decode_check(self.hevc, seconds=1)[0])
        ok, error = record.decode_check(self.hevc, seconds=1, seek_seconds=.166333)
        self.assertTrue(ok, error)

    def test_valid_millisecond_clock_does_not_fail_null_muxer(self):
        ok, error = record.decode_check(self.jitter, seconds=3)
        self.assertTrue(ok, error)

    def test_probe_accepts_valid_millisecond_clock(self):
        candidate = _candidate_from_probe('h264_hd', 'http://127.0.0.1/mock', self.jitter_ts, '')
        self.assertTrue(candidate.ok, candidate.error)

    def test_full_product_decode_preserves_valid_clock(self):
        result = products.full_decode(self.jitter, 2)
        self.assertTrue(result['full_decode'])
        self.assertEqual(result['decoded_frames'], 59)

    def test_remux_accepts_valid_millisecond_clock(self):
        with tempfile.TemporaryDirectory(prefix='ttlive-remux-regression-', dir=SCRATCH) as tmp:
            paths = JobPaths.create(Path(tmp), 'remux')
            remux = record.Remuxer(paths, lambda _: None, threading.Event())
            row = record.SegmentRow('a01', self.jitter_ts.name, self.jitter_ts, 0, 2)
            result = remux._remux(row, False)
            self.assertTrue(result.ok, result.error)
            self.assertEqual((result.video_codec, result.audio_codec), ('h264', 'aac'))

    def test_bad_recent_gop_is_rejected_even_with_good_head(self):
        p = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_packets',
                            '-show_entries', 'packet=pts_time,pos,size,flags', '-of', 'json', str(self.ts)],
                           capture_output=True, text=True, check=True)
        key = next(q for q in json.loads(p.stdout)['packets']
                   if 'K' in q['flags'] and float(q.get('pts_time', 0)) > 3)
        raw = self.ts.read_bytes()
        pos = int(key['pos'])
        pid = ((raw[pos + 1] & 31) << 8) | raw[pos + 2]
        drop = next(i for i in range(pos + 188 * 2, pos + int(key['size']), 188)
                    if raw[i] == 0x47 and (((raw[i + 1] & 31) << 8) | raw[i + 2]) == pid)
        damaged = self.root / 'damaged.ts'
        damaged.write_bytes(raw[:drop] + raw[drop + 188:])
        self.assertTrue(record.decode_check(damaged, seconds=1)[0])
        ok, error = record.decode_check(damaged, seconds=1, seek_seconds=2.1)
        self.assertFalse(ok)
        self.assertTrue(error)

    def test_recent_window_keeps_timeout_budget(self):
        with mock.patch.object(record.subprocess, 'run', side_effect=subprocess.TimeoutExpired('ffmpeg', .25)) as run:
            ok, error = record.decode_check(self.ts, seek_seconds=2.5, timeout=.25)
        self.assertFalse(ok)
        self.assertEqual(error, 'decode timeout')
        self.assertEqual(run.call_args.kwargs['timeout'], .25)

    def test_real_cli_default_segments_survive_bframe_startup(self):
        from tests.mock_server import MockServer, MockState
        from tests.test_all import base_env, cleanup, newest_job, read_status, run_cli, stop_job
        with tempfile.TemporaryDirectory(prefix='ttlive-bframe-flow-', dir=SCRATCH) as tmp:
            root = Path(tmp)
            state = MockState(author='bframes', live_id='same_bframe_live')
            state.streams = {'h264_360p30': str(self.flv)}
            state.duration = {'h264_360p30': 12}
            server = MockServer(state).start()
            env = base_env(root, server.url + '/api/resolve')
            try:
                proc = run_cli('start', 'https://www.tiktok.com/@bframes/live',
                               '--segment-seconds', '300', '--wait', '60', env=env, timeout=90)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                job = newest_job(root / 'state')
                active = read_status(root / 'state', job)
                self.assertEqual(active['phase'], 'recording')
                self.assertEqual(active['segment_seconds'], 300)
                self.assertEqual(active['ffmpeg_restarts'], 1)
                proc = stop_job(env, job)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                final = read_status(root / 'state', job)
                self.assertEqual(final['stop_reason'], 'user')
                self.assertGreaterEqual(final['mp4_ok_count'], 1)
                self.assertEqual(final['mp4_failed_count'], 0)
                print(f"\nBFRAME_STARTUP_FLOW: segment_seconds=300 phase={active['phase']} "
                      f"MP4_ok={final['mp4_ok_count']} failed={final['mp4_failed_count']} "
                      f"quality={active['quality']['width']}x{active['quality']['height']} "
                      f"api_requests={final['api_requests']}")
            finally:
                cleanup(root)
                server.stop()


def _watch(**options):
    return W.Watch('https://www.tiktok.com/@startup/live', notify='none',
                   max_wait_hours=.05, retry_delay=30, retries=options.get('retries', 2))


def _recorded():
    return {'phase': 'stopped', 'stop_reason': 'not_found',
            'recording_started_at': '2026-11-08T19:07:59+08:00', 'recorded_seconds': 10}


class WatchStartupRegressions(unittest.TestCase):
    def run_watch(self, watch, statuses):
        with mock.patch.object(watch, '_wait_for_live', return_value={'live': True}) as wait, \
             mock.patch.object(watch, '_start_recording', side_effect=['job1', 'job2', 'job3']) as start, \
             mock.patch.object(watch, '_follow', side_effect=statuses), \
             mock.patch.object(W.time, 'sleep') as sleep, mock.patch.object(W, 'send_notify') as notify:
            code = watch.run()
        return code, start, wait, sleep, notify

    def test_failed_verification_retries_before_reporting_finish(self):
        code, start, _, _, _ = self.run_watch(_watch(), [
            {'phase': 'failed', 'stop_reason': 'record_verify_failed'}, _recorded()])
        self.assertEqual(code, W.EXIT_OK)
        self.assertEqual(start.call_count, 2)

    def test_offline_publication_race_does_not_consume_start_retry(self):
        code, start, _, _, _ = self.run_watch(_watch(retries=1), [
            {'phase': 'offline', 'stop_reason': 'offline'}, _recorded()])
        self.assertEqual(code, W.EXIT_OK)
        self.assertEqual(start.call_count, 2)

    def test_missing_live_id_resumes_original_wait_window(self):
        code, start, _, _, _ = self.run_watch(_watch(retries=1), [
            {'phase': 'failed', 'stop_reason': 'live_id_missing'}, _recorded()])
        self.assertEqual(code, W.EXIT_OK)
        self.assertEqual(start.call_count, 2)

    def test_unrecorded_terminal_failure_is_not_success(self):
        code, _, _, _, notify = self.run_watch(_watch(retries=1), [
            {'phase': 'failed', 'stop_reason': 'record_verify_failed'}])
        self.assertEqual(code, W.EXIT_START_FAILED)
        self.assertFalse(any('已开播，开始录制' in str(call) for call in notify.call_args_list))

    def test_startup_retries_remain_bounded(self):
        code, start, _, _, _ = self.run_watch(_watch(), [
            {'phase': 'failed', 'stop_reason': 'record_verify_failed'}] * 2)
        self.assertEqual(code, W.EXIT_START_FAILED)
        self.assertEqual(start.call_count, 2)

    def test_restriction_or_explicit_stop_never_retries(self):
        for phase, reason in [('rate_limited', 'rate_limited_api'), ('failed', 'access_denied'),
                              ('stopped', 'live_id_changed'), ('stopped', 'user'),
                              ('stopped', 'low_disk'), ('failed', 'unsupported'), ('stopped', 'not_found')]:
            with self.subTest(reason=reason):
                code, start, _, _, _ = self.run_watch(_watch(), [{'phase': phase, 'stop_reason': reason}])
                self.assertEqual(code, W.EXIT_START_FAILED)
                self.assertEqual(start.call_count, 1)

    def test_recorded_short_broadcast_is_not_started_again(self):
        code, start, _, _, _ = self.run_watch(_watch(), [_recorded()])
        self.assertEqual(code, W.EXIT_OK)
        self.assertEqual(start.call_count, 1)

    def test_original_deadline_is_shared_after_false_live(self):
        watch = _watch(retries=1)
        with mock.patch.object(watch, '_wait_for_live', side_effect=[{'live': True}, None]) as wait, \
             mock.patch.object(watch, '_start_recording', return_value='job1') as start, \
             mock.patch.object(watch, '_follow', return_value={'phase': 'offline', 'stop_reason': 'offline'}), \
             mock.patch.object(W.time, 'sleep'), mock.patch.object(W, 'send_notify'):
            self.assertEqual(watch.run(), W.EXIT_TIMEOUT)
        self.assertEqual(start.call_count, 1)
        self.assertEqual(wait.call_count, 2)
        self.assertEqual(wait.call_args_list[0].kwargs['deadline'], wait.call_args_list[1].kwargs['deadline'])

    def test_late_api_response_cannot_start_after_wait_deadline(self):
        watch = _watch()
        clock = [0.0]
        def late_response(*args, **kwargs):
            clock[0] = 181.0
            return {'live': True}
        with mock.patch.object(W.time, 'monotonic', side_effect=lambda: clock[0]), \
             mock.patch.object(W, 'query_live', side_effect=late_response), \
             mock.patch.object(watch, '_start_recording', side_effect=AssertionError('late start')) as start, \
             mock.patch.object(W, 'send_notify'):
            self.assertEqual(watch.run(), W.EXIT_TIMEOUT)
        start.assert_not_called()

    def test_wait_deadline_does_not_cut_off_a_started_recording(self):
        watch = _watch()
        clock = [0.0]
        def ended_after_deadline(*args):
            clock[0] = 181.0
            return _recorded()
        with mock.patch.object(W.time, 'monotonic', side_effect=lambda: clock[0]), \
             mock.patch.object(watch, '_wait_for_live', return_value={'live': True}), \
             mock.patch.object(watch, '_start_recording', return_value='job1') as start, \
             mock.patch.object(watch, '_follow', side_effect=ended_after_deadline), \
             mock.patch.object(W, 'send_notify'), mock.patch.object(W.subprocess, 'run') as command:
            self.assertEqual(watch.run(), W.EXIT_OK)
        start.assert_called_once()
        command.assert_not_called()

    def test_nonzero_cli_exit_cannot_be_accepted_from_job_banner(self):
        watch = _watch()
        completed = subprocess.CompletedProcess([], 2, 'job fake started (worker pid 1)', 'failed')
        with mock.patch.object(W.subprocess, 'run', return_value=completed):
            self.assertIsNone(watch._start_recording())

    def test_polling_429_stops_without_start_or_more_requests(self):
        watch = _watch()
        with mock.patch.object(W, 'query_live', return_value={'live': False, 'http_status': 429, 'retry_after': 37}) as query, \
             mock.patch.object(watch, '_start_recording') as start, \
             mock.patch.object(W.time, 'sleep', side_effect=AssertionError('must not poll after 429')), \
             mock.patch.object(W, 'send_notify'):
            self.assertEqual(watch.run(), W.EXIT_START_FAILED)
        query.assert_called_once()
        start.assert_not_called()


class FollowConfirmationRegressions(unittest.TestCase):
    def follow(self, statuses, alive):
        watch = _watch()
        with mock.patch.object(Path, 'read_text', side_effect=[json.dumps(s) for s in statuses]), \
             mock.patch('ttlive.cli._worker_matches', return_value=True), \
             mock.patch.object(W, 'pid_alive', side_effect=alive), \
             mock.patch.object(W.time, 'sleep'), mock.patch.object(W, 'send_notify') as notify:
            result = watch._follow('fake')
        return result, notify

    def test_start_notice_waits_for_healthy_recording(self):
        recorded = {'phase': 'recording', 'pid': 1, 'recording_started_at': 'now',
                    'quality': {'audio_codec': 'aac'}, 'health': {'state': 'ok', 'ffmpeg_alive': True}}
        result, notify = self.follow([{'phase': 'probing', 'pid': 1}, recorded,
                                      {**recorded, 'phase': 'stopped'}], [True, True, False])
        self.assertEqual(result['phase'], 'stopped')
        notify.assert_called_once()

    def test_unhealthy_recording_never_announces_success(self):
        result, notify = self.follow([{'phase': 'recording', 'pid': 1, 'health': {'state': 'interrupted'}},
                                      {'phase': 'failed', 'pid': 1}], [True, False])
        notify.assert_not_called()

    def test_terminal_worker_is_followed_until_it_exits(self):
        status = {'phase': 'failed', 'pid': 1}
        result, notify = self.follow([status, status], [True, False])
        self.assertEqual(result, status)
        notify.assert_not_called()

    def test_ctrl_c_interrupts_only_the_observer(self):
        watch = _watch()
        status = {'phase': 'recording', 'pid': 1, 'recording_started_at': 'now',
                  'quality': {'audio_codec': 'aac'}, 'health': {'state': 'ok'}}
        with mock.patch.object(Path, 'read_text', return_value=json.dumps(status)), \
             mock.patch.object(Path, 'write_text') as write, \
             mock.patch('ttlive.cli._worker_matches', return_value=True), \
             mock.patch.object(W, 'pid_alive', return_value=True), \
             mock.patch.object(W.time, 'sleep', side_effect=KeyboardInterrupt), \
             mock.patch.object(W, 'send_notify'), mock.patch.object(W.subprocess, 'run') as command:
            with self.assertRaises(KeyboardInterrupt):
                watch._follow('fake')
        write.assert_not_called()
        command.assert_not_called()


class QueryRestrictionRegressions(unittest.TestCase):
    def test_missing_retry_after_is_not_invented(self):
        error = HTTPError('https://www.tiktok.com/api-live/user/room/', 429, 'limited', None, None)
        with mock.patch.object(W.urllib.request, 'urlopen', side_effect=error):
            info = W.query_live('startup')
        self.assertEqual(info.get('http_status'), 429)
        self.assertIsNone(info.get('retry_after'))

    def test_http_restriction_is_structured_and_retry_after_preserved(self):
        for code in (401, 403, 429):
            with self.subTest(code=code):
                headers = Message()
                headers['Retry-After'] = '37'
                error = HTTPError('https://www.tiktok.com/api-live/user/room/', code, 'limited', headers, None)
                with mock.patch.object(W.urllib.request, 'urlopen', side_effect=error):
                    info = W.query_live('startup')
                self.assertFalse(info['live'])
                self.assertEqual(info.get('http_status'), code)
                self.assertEqual(info.get('retry_after'), 37)


if __name__ == '__main__':
    unittest.main()
