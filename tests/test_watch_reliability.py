"""Regression cases from the 1.1.0 audit. Local-only, no user state."""
import json
import os
import subprocess
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from ttlive import watch, record, products, resolve
from ttlive.config import get_settings
from ttlive.probe import Candidate, ProbeReport
from ttlive.state import JobPaths
from ttlive.worker import Worker


class Reliability(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = JobPaths.create(root, 'local')
        self.settings = replace(get_settings(), state_root=root, output_root=root, mock_api=None)
        self.observer = watch.Watch('https://www.tiktok.com/@demo/live', notify='none', poll=15)
        self.observer.settings = self.settings
        self.w = Worker(self.paths, self.observer.url, self.settings)

    def test_stop_wins_over_late_response_and_prevents_restart(self):
        self.paths.stop_flag.touch()
        self.w._request_stop('user')
        self.w._handle_resolve_error(resolve.ResolveError('offline','late'), initial=True)
        self.assertEqual(self.w.stop_reason, 'user')
        o = self.observer
        with patch.object(o, '_wait_for_live', side_effect=[{'stream_id':'11'}, None]), \
             patch.object(o, '_start_recording', return_value='local') as start, \
             patch.object(o, '_follow', return_value={'phase':'offline','stop_reason':'offline'}), \
             patch('ttlive.watch.time.sleep') as sleep:
            o.run()
            start.assert_called_once()
            sleep.assert_not_called()

    def test_first_offline_is_provisional(self):
        offline = resolve.ResolveError('offline','ended')
        room = resolve.ResolvedStream('demo','11','',{'hd':'new'})
        with patch.object(self.w, '_resolve_current', side_effect=[offline, room, offline, offline]):
            for expected in (None,room,None,None):
                self.assertIsNone(self.w.final_phase)
                self.assertEqual(self.w._refresh_for_retry('11','network',100),expected)
            self.assertEqual(self.w.stop_reason,'offline')

    def test_one_shot_pins_id_and_retries_quickly(self):
        o = self.observer
        with patch.object(o,'_wait_for_live',side_effect=[{'stream_id':'11'},{'stream_id':'22'},None]), \
             patch.object(o,'_start_recording',return_value='local') as start, \
             patch.object(o,'_follow',return_value={'phase':'failed','stop_reason':'resolve_failed'}), \
             patch('ttlive.watch.time.sleep') as delay:
            self.assertEqual(o.run(),watch.EXIT_START_FAILED)
            start.assert_called_once()
            delay.assert_called_once_with(2)

    def test_recorded_interruptions_not_success(self):
        o = self.observer
        for reason in ('retry_exhausted','eof_then_resolve_429','low_disk','worker_exception'):
            with patch.object(o,'_wait_for_live',return_value={'stream_id':'11'}), \
                 patch.object(o,'_start_recording',return_value='local'), \
                 patch.object(o,'_follow',return_value={'phase':'stopped','recording_started_at':'now','stop_reason':reason}):
                self.assertEqual(o.run(),watch.EXIT_START_FAILED)

    def test_repeat_retires_exhausted_id_and_accepts_next(self):
        o = self.observer
        o.repeat = True
        rooms = [{'live':True,'stream_id':i} for i in ('11','11','22')]
        ended = {'phase':'stopped','recording_started_at':'now','stop_reason':'retry_exhausted','live_id':'11'}
        with patch('ttlive.watch.query_live',side_effect=rooms),patch('ttlive.watch.time.sleep'), \
             patch.object(o,'_start_recording',return_value='local') as start, \
             patch.object(o,'_follow',side_effect=[ended,{**ended,'live_id':'22','stop_reason':'user'}]):
            o.run()
            self.assertEqual(start.call_count,2)
            self.assertEqual(o.expected_id,'22')

    def test_pid_reuse_and_finalization(self):
        state = {'phase':'stopped','pid':os.getpid(),'job_id':'local','stop_reason':'user'}
        self.paths.status_json.write_text(json.dumps(state))
        with patch('ttlive.watch.time.sleep', side_effect=AssertionError('waited for wrong process')):
            self.assertEqual(self.observer._follow('local')['phase'],'stopped')
        self.observer.repeat = True
        state.update(phase='finalizing',capture_finished_at='now',stop_reason='offline',recording_started_at='earlier')
        self.paths.status_json.write_text(json.dumps(state))
        with patch('ttlive.cli._worker_matches',return_value=True), \
             patch('ttlive.watch.time.sleep',side_effect=AssertionError('waited for full decode')):
            self.assertEqual(self.observer._follow('local')['stop_reason'],'offline')

    def test_bad_json_is_transient(self):
        for data in ([], {'data':{'liveRoom':[1]}}):
            with patch('urllib.request.urlopen') as get:
                get.return_value.__enter__.return_value.read.return_value=json.dumps(data).encode()
                self.assertTrue(watch.query_live('test')['error'])
        response=requests.Response()
        response.status_code=200
        response._content=b'{}'
        with patch('requests.adapters.HTTPAdapter.send',return_value=response), self.assertRaises(resolve.ResolveError) as ctx:
            resolve.resolve('https://twitcasting.tv/demo',self.settings)
        self.assertNotEqual(ctx.exception.code,'offline')

    def test_full_probe_restrictions(self):
        self.w.remuxer_started=True
        self.w.candidate=Candidate('hd','url',ok=True,audio_codec='aac')
        self.w.probe_report=ProbeReport([self.w.candidate,replace(self.w.candidate,name='sd')],self.w.candidate)
        rec=Mock(log_path=self.paths.job_dir/'writer.log',exit_code=8)
        rec.alive.return_value=False
        for code in (401,403,429):
            rec.log_path.write_text(f'HTTP error {code}')
            with patch.object(self.w,'_start_recorder',return_value=rec) as start,patch.object(self.w,'_stop_recorder'):
                self.w._start_primary()
                start.assert_called_once()
                self.assertEqual(self.w.stop_reason,'rate_limited_media' if code==429 else 'access_denied')

    def test_missing_audio_keeps_timestamps_and_blocks_cleanup(self):
        src=self.paths.segments_dir/'a01.ts'
        subprocess.run(['ffmpeg','-v','error','-i',Path(__file__).parent/'media/h264_360p30.flv','-t','23',
                        '-c:v','copy','-af',"aselect='not(between(t,5,17))'",'-c:a','aac',src],check=True)
        remux=record.Remuxer(self.paths,lambda _:None,threading.Event())
        result=remux._remux(record.SegmentRow('a01',src.name,src,0,23),False)
        dst=Path(result.output)
        data=subprocess.check_output(['ffprobe','-v','error','-select_streams','a:0','-show_entries',
                                     'packet=pts_time','-of','csv=p=0',dst],text=True)
        pts=[float(x.split(',')[0]) for x in data.splitlines() if x]
        self.assertGreater(max(b-a for a,b in zip(pts,pts[1:])),11.9)
        self.assertFalse(result.ok)
        self.assertTrue(result.timeline_failed)
        from ttlive.cli import _recovery_inventory
        self.assertFalse(_recovery_inventory(self.paths, {"mp4_files":[result.as_dict()]})[1])
        self.assertIn('音频',result.error)
        with self.assertRaises(products.ProductUnsafe):
            products.verify_product(src,dst,result.as_dict())
        self.assertTrue(src.exists())
