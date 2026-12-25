"""Measure packaged start -> first TS data and healthy status, using a local paced CDN."""
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

from mock_server import MockServerContext, MockState

ROOT = Path(__file__).resolve().parents[1]


def run(version, hevc=False):
    engine = ROOT / 'dist' / version / 'TikTok LIVE Recorder.app/Contents/Resources/Backend/ttlive-engine'
    with tempfile.TemporaryDirectory() as tmp, MockServerContext(MockState()) as server:
        home = Path(tmp)
        out = home / 'movies'
        media = ROOT / 'tests/media'
        server.set_streams({f'h264_{tier}': media / f'h264_{size}p30.flv'
                            for tier, size in [('origin',720), ('hd',720), ('sd',360), ('ld',360), ('auto',360)]})
        if hevc:
            from test_hevc_layouts import with_sequence_cts
            source = home / "legacy_cts.flv"
            source.write_bytes(with_sequence_cts((media / "hevc_legacy_360p30.flv").read_bytes()))
            server.set_streams({"h265_origin":source, "h265_hd":source, "h264_hd":media / "h264_360p30.flv",
                                "h265_sd":source, "h265_ld":source})
        env = {k:v for k,v in os.environ.items() if not k.startswith("TTLIVE_")}
        env.update(TTLIVE_DESKTOP_HOME=tmp, TTLIVE_OUTPUT_ROOT=str(out), TTLIVE_MOCK_API=server.url+'/api/resolve')
        def command(*args):
            result = subprocess.run([engine, "desktop", *args], env=env, text=True, capture_output=True, timeout=120)
            data = json.loads(result.stdout)
            assert data['ok'], data
        start = time.monotonic()
        command('start','https://www.tiktok.com/@teststream/live')
        job, = (home/'var/jobs').iterdir()
        first = None
        try:
            while time.monotonic()-start < 95:
                status = json.loads((job/'status.json').read_text())
                if first is None and any(f.stat().st_size >= 188 for f in out.glob('**/segments/*.ts')):
                    first = time.monotonic()-start
                if status['phase']=='recording' and status.get('recording_started_at'):
                    healthy = time.monotonic()-start
                    break
                assert status['phase'] not in ('failed','offline','stopped','rate_limited'), status.get('stop_reason')
                time.sleep(.02)
            else:
                raise TimeoutError()
        finally:
            command('stop',job.name)
        movie, = out.rglob('*.mp4')
        subprocess.run(['ffmpeg','-v','error','-xerror','-i',movie,'-map','0:v:0','-map','0:a:0','-f','null','-'], check=True)
        print(version, round(first,3),round(healthy,3),status["quality"]["label"],server.state.stream_requests,flush=True)
        return first, healthy


if __name__ == '__main__':
    trials = [run(sys.argv[1], "--hevc" in sys.argv) for _ in range(int(sys.argv[2]))]
    print('median', *map(statistics.median,zip(*trials)))
