from __future__ import annotations

"""End-to-end and unit tests using local media and a mock resolver.

Run: .venv/bin/python tests/test_all.py
No request is made to TikTok.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.mock_server import MockServer, MockState  # noqa: E402
from ttlive.flvfix import FLVStreamRewriter  # noqa: E402
from ttlive.probe import probe_streams  # noqa: E402
from ttlive.urls import UrlError, normalize_tiktok_url  # noqa: E402
from ttlive.config import get_settings  # noqa: E402

MEDIA = ROOT / "tests" / "media"
CLI = ROOT / "bin" / "ttlive"
PY = ROOT / ".venv" / "bin" / "python"


def now() -> float:
    return time.time()


def assert_true(value, message: str) -> None:
    if not value:
        raise AssertionError(message)


def ffprobe_json(path: Path, entries: str) -> dict:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", entries, "-of", "json", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert_true(proc.returncode == 0, f"ffprobe failed for {path}: {proc.stderr[-500:]}")
    return json.loads(proc.stdout)


def decode_check(path: Path, seconds: int = 3) -> None:
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-xerror", "-i", str(path), "-t", str(seconds), "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert_true(proc.returncode == 0, f"decode failed for {path}: {proc.stderr[-1000:]}")


def run_cli(*args: str, env: dict[str, str], timeout: float = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(CLI), *args],
        cwd=str(ROOT),
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def base_env(root: Path, mock_url: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "TTLIVE_STATE": str(root / "state"),
            "TTLIVE_OUTPUT_ROOT": str(root / "out"),
            "TTLIVE_MOCK_API": mock_url,
            "TTLIVE_SEGMENT_SECONDS": "4",
            "TTLIVE_PROBE_SECONDS": "3",
            "TTLIVE_MAX_PROBES": "6",
            "TTLIVE_RETRY_WINDOW": "20",
            "TTLIVE_MIN_FREE_GIB": "0.5",
            "TTLIVE_STOP_FREE_GIB": "0.2",
            "TTLIVE_TEST_MODE": "1",
            "PYTHONUNBUFFERED": "1",
        }
    )
    if extra:
        env.update(extra)
    return env


def newest_job(state_root: Path) -> str:
    jobs = [p for p in (state_root / "jobs").iterdir() if p.is_dir()]
    assert_true(bool(jobs), "no job directory created")

    def stamp(path: Path) -> str:
        # 不能按目录 mtime：录制中的 job 会不断原子写 status.json（tmp + rename），
        # 把目录 mtime 一直顶到最新，取「最新 job」就会永远返回正在录的那个。
        # job_id 末尾是 YYYYMMDD_HHMMSS，字典序就是时间序。
        match = re.search(r"(\d{8}_\d{6})$", path.name)
        return match.group(1) if match else ""

    return max(jobs, key=lambda p: (stamp(p), p.stat().st_mtime)).name


def read_status(state_root: Path, job_id: str) -> dict:
    path = state_root / "jobs" / job_id / "status.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def wait_for_status(state_root: Path, job_id: str, predicate, timeout: float = 40) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = read_status(state_root, job_id)
        if predicate(last):
            return last
        time.sleep(0.5)
    raise AssertionError(f"status predicate not met after {timeout}s; last={json.dumps(last, ensure_ascii=False)[-2000:]}")


def stop_job(env: dict[str, str], job_id: str, timeout: float = 90) -> subprocess.CompletedProcess[str]:
    return run_cli("stop", job_id, "--timeout", str(timeout), env=env, timeout=timeout + 60)


def cleanup(root: Path) -> None:
    state = root / "state"
    jobs = state / "jobs"
    if jobs.is_dir():
        for job in jobs.iterdir():
            status = read_status(state, job.name)
            pid = status.get("pid")
            if pid and _alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
                for _ in range(20):
                    if not _alive(pid):
                        break
                    time.sleep(0.2)
                if _alive(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
            ff = status.get("ffmpeg_pid")
            if ff and _alive(ff):
                try:
                    os.kill(ff, signal.SIGINT)
                except OSError:
                    pass


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def assert_mp4(path: Path, expect_codec: str | None = None) -> dict:
    info = ffprobe_json(path, "stream=index,codec_type,codec_name,width,height,r_frame_rate,codec_tag_string:format=duration")
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    assert_true(video is not None, f"{path} has no video")
    assert_true(audio is not None, f"{path} has no audio")
    assert_true(float((info.get("format") or {}).get("duration") or 0) > 0, f"{path} duration is zero")
    if expect_codec:
        assert_true(video.get("codec_name") == expect_codec, f"{path} codec {video.get('codec_name')} != {expect_codec}")
    if expect_codec == "hevc":
        assert_true(video.get("codec_tag_string") == "hvc1", f"{path} HEVC tag is {video.get('codec_tag_string')}")
    decode_check(path, 2)
    return info


# --------------------------------------------------------------------------- tests
def test_url_normalization() -> None:
    cases = [
        ("https://www.tiktok.com/@example_channel/live?is_from_webapp=1&sender_device=pc", "example_channel"),
        ("https://www.tiktok.com/@a.b_c-d", "a.b_c-d"),
        ("tiktok.com/@Foo/live/", "Foo"),
    ]
    for raw, author in cases:
        target = normalize_tiktok_url(raw, follow_short_links=False)
        assert_true(target.author == author, f"author {target.author} != {author}")
        assert_true(target.url == f"https://www.tiktok.com/@{author}/live", target.url)
        assert_true("?" not in target.url, "tracking query not stripped")
    try:
        normalize_tiktok_url("https://example.com/@x/live", follow_short_links=False)
    except UrlError:
        pass
    else:
        raise AssertionError("non-TikTok URL accepted")


def test_flv_rewriter() -> None:
    h264 = (MEDIA / "h264_360p30.flv").read_bytes()
    rw = FLVStreamRewriter()
    out = b""
    for i in range(0, len(h264), 5000):
        out += rw.feed(h264[i : i + 5000])
    out += rw.flush()
    assert_true(out == h264, "H.264 passthrough changed bytes")
    assert_true(rw.stats.video_tags_rewritten == 0, "H.264 was rewritten")

    legacy_path = MEDIA / "hevc_legacy_360p30.flv"
    legacy = legacy_path.read_bytes()
    rw = FLVStreamRewriter()
    out = b""
    for i in range(0, len(legacy), 3333):
        out += rw.feed(legacy[i : i + 3333])
    out += rw.flush()
    assert_true(rw.stats.video_tags_rewritten > 100, "legacy HEVC tags were not rewritten")
    with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir())) as td:
        rewritten = Path(td) / "hevc_legacy_360p30.rewritten.flv"
        rewritten.write_bytes(out)
        info = ffprobe_json(rewritten, "stream=index,codec_type,codec_name,width,height,r_frame_rate")
        video = next((s for s in info["streams"] if s.get("codec_type") == "video"), None)
        audio = next((s for s in info["streams"] if s.get("codec_type") == "audio"), None)
        assert_true(video and video.get("codec_name") == "hevc" and video.get("width") == 640, "rewritten HEVC metadata wrong")
        assert_true(audio is not None, "rewritten stream lost audio")
        decode_check(rewritten, 2)
    # Truncated input must not throw.
    rw2 = FLVStreamRewriter()
    rw2.feed(legacy[: len(legacy) // 2])
    rw2.flush()


def test_flv_rewriter_tiktok_sequence_header() -> None:
    """TikTok's legacy sequence header can carry a 3-byte zero CTS."""
    import struct

    data = (MEDIA / "hevc_legacy_360p30.flv").read_bytes()
    out = bytearray(data[:13])
    off = int.from_bytes(data[5:9], "big")
    pos = off + 4
    while pos + 11 <= len(data):
        tag_type = data[pos]
        size = int.from_bytes(data[pos + 1 : pos + 4], "big")
        timestamp = int.from_bytes(data[pos + 4 : pos + 7], "big") | (data[pos + 7] << 24)
        stream_id = data[pos + 8 : pos + 11]
        payload = data[pos + 11 : pos + 11 + size]
        pos += 11 + size + 4
        if tag_type == 9 and len(payload) >= 2 and (payload[0] & 0x0F) == 0x0C and payload[1] == 0:
            payload = payload[:2] + b"\x00\x00\x00" + payload[2:]
        out += (
            bytes([tag_type])
            + len(payload).to_bytes(3, "big")
            + (timestamp & 0xFFFFFF).to_bytes(3, "big")
            + bytes([(timestamp >> 24) & 0xFF])
            + stream_id
            + payload
            + struct.pack(">I", 11 + len(payload))
        )
    with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir())) as td:
        source = Path(td) / "tiktok_style_legacy.flv"
        source.write_bytes(out)
        rw = FLVStreamRewriter()
        rewritten = rw.feed(out) + rw.flush()
        target = Path(td) / "fixed.flv"
        target.write_bytes(rewritten)
        info = ffprobe_json(target, "stream=index,codec_type,codec_name,width,height,r_frame_rate")
        video = next((s for s in info["streams"] if s.get("codec_type") == "video"), None)
        audio = next((s for s in info["streams"] if s.get("codec_type") == "audio"), None)
        assert_true(video and video.get("codec_name") == "hevc", "TikTok-style header did not demux as HEVC")
        assert_true(video.get("width") == 640 and video.get("height") == 360, "dimensions missing after strip")
        assert_true(audio is not None, "audio lost")
        decode_check(target, 2)


def test_probe_ranking() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-probe"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="probe", live_id="probe_1")
    st.streams = {
        "h264_720p30": str(MEDIA / "h264_720p30.flv"),
        "h264_360p30": str(MEDIA / "h264_360p30.flv"),
        "h265_360p30": str(MEDIA / "hevc_legacy_360p30.flv"),
    }
    st.duration = {"h264_720p30": 40, "h264_360p30": 40, "h265_360p30": 40}
    srv = MockServer(st).start()
    try:
        streams = {k: f"{srv.url}/flv/{k}" for k in st.streams}
        report = probe_streams(streams, {}, root / "probe", get_settings())
        assert_true(report.best is not None, f"no best candidate: {report.error}")
        assert_true(report.best.name == "h264_720p30", f"wrong best: {report.best.name}")
        hevc = next(c for c in report.candidates if c.name == "h265_360p30")
        assert_true(hevc.ok and hevc.adapter == "legacy_hevc", "HEVC adapter probe failed")
        # 同分辨率同帧率必须 H.264 优先（HEVC 1080p 在实录里反复 dts 失败）
        order = [c.name for c in report.sorted() if c.ok]
        assert_true(
            order.index("h264_360p30") < order.index("h265_360p30"),
            f"同分辨率下 H.264 应排在 HEVC 前: {order}",
        )
    finally:
        srv.stop()
        shutil.rmtree(root, ignore_errors=True)


def test_h264_record_stop() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-h264"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="h264stream", live_id="live_h264_001")
    st.streams = {"h264_360p30": str(MEDIA / "h264_360p30.flv")}
    st.duration = {"h264_360p30": 40}
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve")
    try:
        proc = run_cli("start", "https://www.tiktok.com/@h264stream/live?foo=bar", "--wait", "70", env=env, timeout=100)
        assert_true(proc.returncode == 0, f"start failed: {proc.stdout[-2000:]} {proc.stderr[-1000:]}")
        job = newest_job(root / "state")
        time.sleep(9)
        status = read_status(root / "state", job)
        assert_true(status.get("phase") == "recording", f"not recording: {status.get('phase')}")
        assert_true((status.get("completed_segments") or 0) >= 2, "not enough closed segments")
        assert_true(status.get("last_write_at"), "last_write_at missing")
        proc = stop_job(env, job)
        assert_true(proc.returncode == 0, f"stop failed: {proc.stdout[-2000:]}")
        status = read_status(root / "state", job)
        assert_true(status.get("phase") in ("stopped", "completed", "recovered"), f"phase {status.get('phase')}")
        assert_true(status.get("stop_reason") == "user", f"reason {status.get('stop_reason')}")
        mp4s = list((root / "out").glob("**/mp4/*.mp4"))
        assert_true(len(mp4s) >= 2, f"expected >=2 mp4, got {len(mp4s)}")
        for mp4 in mp4s:
            assert_mp4(mp4, "h264")
        manifest = json.loads(next((root / "out").rglob("manifest.json")).read_text())
        assert_true(manifest["summary"]["mp4_count"] == len(mp4s), "manifest mp4 count mismatch")
        assert_true(manifest["summary"]["segments"] >= 2, "manifest segments missing")
        assert_true(manifest["summary"]["note"], "missing completeness note")
        assert_true(len(list((root / "out").rglob("a*.ts"))) >= 2, "original TS segments not retained")
        assert_true(status.get("mp4_total_duration", 0) > 0, "mp4 total duration missing")
    finally:
        cleanup(root)
        srv.stop()


def test_hevc_adapter_record() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-hevc"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="hevcstream", live_id="live_hevc_001")
    # 只提供 HEVC 一路：本用例验证的是 legacy HEVC 适配器能不能用。
    # 有同分辨率 H.264 竞争时按新规则会选 H.264（排序由 test_probe_ranking 覆盖）。
    st.streams = {
        "h265_origin": str(MEDIA / "hevc_legacy_360p30.flv"),
    }
    st.duration = {"h265_origin": 40}
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve")
    try:
        proc = run_cli("start", "https://www.tiktok.com/@hevcstream/live", "--wait", "70", env=env, timeout=100)
        assert_true(proc.returncode == 0, f"start failed: {proc.stdout[-2000:]}")
        job = newest_job(root / "state")
        time.sleep(8)
        status = read_status(root / "state", job)
        assert_true(status.get("quality", {}).get("codec") == "hevc", f"wrong codec: {status.get('quality')}")
        assert_true(status.get("quality", {}).get("adapter") == "legacy_hevc", "adapter not recorded")
        proc = stop_job(env, job)
        assert_true(proc.returncode == 0, f"stop failed: {proc.stdout[-2000:]}")
        mp4s = list((root / "out").glob("**/mp4/*.mp4"))
        assert_true(len(mp4s) >= 2, f"expected >=2 mp4, got {len(mp4s)}")
        for mp4 in mp4s:
            assert_mp4(mp4, "hevc")
        status = read_status(root / "state", job)
        assert_true(status.get("stop_reason") == "user", f"reason {status.get('stop_reason')}")
    finally:
        cleanup(root)
        srv.stop()


def test_fallback_quality() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-fallback"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    broken = root / "broken_hevc.flv"
    broken.write_bytes(b"not-an-flv\n" * 2048)
    st = MockState(author="fallbackstream", live_id="live_fallback_001")
    st.streams = {"h265_origin": str(broken), "h264_origin": str(MEDIA / "h264_360p30.flv")}
    st.duration = {"h265_origin": 3, "h264_origin": 40}
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve")
    try:
        proc = run_cli("start", "https://www.tiktok.com/@fallbackstream/live", "--wait", "80", env=env, timeout=110)
        assert_true(proc.returncode == 0, f"start failed: {proc.stdout[-2500:]}")
        job = newest_job(root / "state")
        status = read_status(root / "state", job)
        assert_true(status.get("quality", {}).get("codec") == "h264", f"did not fallback: {status.get('quality')}")
        assert_true("h265_origin" in (status.get("quality_warning") or ""), "fallback warning missing")
        stop_job(env, job)
    finally:
        cleanup(root)
        srv.stop()


def test_initial_429() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-429"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="ratelimit", live_id="live_429")
    st.streams = {"h264_origin": str(MEDIA / "h264_360p30.flv")}
    st.api_mode = "429"
    st.api_retry_after = 120
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve")
    try:
        proc = run_cli("start", "https://www.tiktok.com/@ratelimit/live", "--wait", "40", env=env, timeout=70)
        assert_true(proc.returncode == 1, f"expected failure, got {proc.returncode}")
        job = newest_job(root / "state")
        status = read_status(root / "state", job)
        assert_true(status.get("phase") == "rate_limited", f"phase {status.get('phase')}")
        assert_true(status.get("stop_reason") == "rate_limited_api", f"reason {status.get('stop_reason')}")
        assert_true(st.api_calls == 1, f"unexpected API retries: {st.api_calls}")
        assert_true(not list((root / "out").rglob("*.ts")), "recorded despite 429")
    finally:
        cleanup(root)
        srv.stop()


def test_eof_then_429() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-eof429"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="eofstream", live_id="live_eof_001")
    st.streams = {"h264_short": str(MEDIA / "h264_short.flv")}
    st.duration = {"h264_short": 8}
    st.api_429_after = 1
    st.api_retry_after = 120
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve")
    try:
        proc = run_cli("start", "https://www.tiktok.com/@eofstream/live", "--wait", "70", env=env, timeout=100)
        assert_true(proc.returncode == 0, f"start failed: {proc.stdout[-2000:]}")
        job = newest_job(root / "state")
        # After the initial connection starts, make reconnects fail so the
        # worker reaches the 429 on its single re-resolve.
        st.stream_fail_first["h264_short"] = 100
        status = wait_for_status(
            root / "state",
            job,
            lambda s: s.get("phase") in ("stopped", "failed", "rate_limited"),
            timeout=50,
        )
        assert_true(status.get("stop_reason") == "eof_then_resolve_429", f"reason {status.get('stop_reason')}")
        assert_true((status.get("resolve_after_stop") or {}).get("code") == "rate_limited", "429 not recorded")
        assert_true((status.get("resolve_after_stop") or {}).get("retry_after") == 120, "Retry-After not recorded")
        assert_true(status.get("phase") == "stopped", f"phase {status.get('phase')}")
    finally:
        cleanup(root)
        srv.stop()


def test_live_id_change_stops() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-liveid"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="idstream", live_id="live_id_001")
    st.streams = {"h264_origin": str(MEDIA / "h264_360p30.flv")}
    st.duration = {"h264_origin": 40}
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve")
    try:
        proc = run_cli("start", "https://www.tiktok.com/@idstream/live", "--wait", "70", env=env, timeout=100)
        assert_true(proc.returncode == 0, f"start failed: {proc.stdout[-2000:]}")
        job = newest_job(root / "state")
        time.sleep(2)
        status = read_status(root / "state", job)
        ff = status.get("ffmpeg_pid")
        assert_true(ff and _alive(ff), "ffmpeg pid missing")
        st.stream_fail_first["h264_origin"] = 100
        st.live_id = "live_id_002"
        os.kill(ff, signal.SIGKILL)
        status = wait_for_status(
            root / "state",
            job,
            lambda s: s.get("phase") in ("stopped", "failed", "rate_limited"),
            timeout=45,
        )
        assert_true(status.get("stop_reason") == "live_id_changed", f"reason {status.get('stop_reason')}")
        assert_true(status.get("live_id") == "live_id_001", "worker switched to a new live ID")
    finally:
        cleanup(root)
        srv.stop()


def test_crash_recovery() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-crash"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="crashstream", live_id="live_crash_001")
    st.streams = {"h264_origin": str(MEDIA / "h264_360p30.flv")}
    st.duration = {"h264_origin": 40}
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve")
    try:
        proc = run_cli("start", "https://www.tiktok.com/@crashstream/live", "--wait", "70", env=env, timeout=100)
        assert_true(proc.returncode == 0, f"start failed: {proc.stdout[-2000:]}")
        job = newest_job(root / "state")
        time.sleep(6)
        status = read_status(root / "state", job)
        worker_pid = status.get("pid")
        assert_true(worker_pid and _alive(worker_pid), "worker pid missing")
        os.kill(worker_pid, signal.SIGKILL)
        time.sleep(1)
        proc = run_cli("recover", job, env=env, timeout=120)
        assert_true(proc.returncode == 0, f"recover failed: {proc.stdout[-2500:]} {proc.stderr[-1000:]}")
        status = read_status(root / "state", job)
        assert_true(status.get("phase") == "recovered", f"phase {status.get('phase')}")
        mp4s = list((root / "out").glob("**/mp4/*.mp4"))
        assert_true(bool(mp4s), "no mp4 after recovery")
        for mp4 in mp4s:
            assert_mp4(mp4, "h264")
    finally:
        cleanup(root)
        srv.stop()


def test_duplicate_refused() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-dupe"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="dupestream", live_id="live_dupe_001")
    st.streams = {"h264_origin": str(MEDIA / "h264_360p30.flv")}
    st.duration = {"h264_origin": 40}
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve")
    try:
        proc = run_cli("start", "https://www.tiktok.com/@dupestream/live", "--wait", "70", env=env, timeout=100)
        assert_true(proc.returncode == 0, f"first start failed: {proc.stdout[-2000:]}")
        job = newest_job(root / "state")
        second = run_cli("start", "https://www.tiktok.com/@dupestream/live?x=1", "--wait", "10", env=env, timeout=30)
        assert_true(second.returncode == 2, f"duplicate not refused: {second.returncode} {second.stdout}")
        assert_true("已有同一主播" in second.stdout, "duplicate message missing")
        stop_job(env, job)
    finally:
        cleanup(root)
        srv.stop()


def test_low_disk_stop() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-lowdisk"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="diskstream", live_id="live_disk_001")
    st.streams = {"h264_origin": str(MEDIA / "h264_360p30.flv")}
    st.duration = {"h264_origin": 40}
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve", {"TTLIVE_STOP_FREE_GIB": "1000"})
    try:
        proc = run_cli("start", "https://www.tiktok.com/@diskstream/live", "--no-wait", env=env, timeout=50)
        assert_true(proc.returncode == 0, f"start failed: {proc.stdout[-2000:]}")
        job = newest_job(root / "state")
        status = wait_for_status(
            root / "state",
            job,
            lambda s: s.get("phase") in ("stopped", "failed", "rate_limited") and not _alive(s.get("pid") or 0),
            timeout=40,
        )
        assert_true(status.get("stop_reason") == "low_disk", f"reason {status.get('stop_reason')}")
        assert_true(bool(list((root / "out").glob("**/mp4/*.mp4"))), "no mp4 after low-disk stop")
    finally:
        cleanup(root)
        srv.stop()


def test_upgrade_quality() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-upgrade"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="upgradestream", live_id="live_upgrade_001")
    st.streams = {
        "h265_origin": str(MEDIA / "hevc_legacy_360p30.flv"),
        "h264_origin": str(MEDIA / "h264_360p30.flv"),
    }
    st.duration = {"h265_origin": 40, "h264_origin": 40}
    # A network error is not a codec failure: the initial request fails once;
    # the later parallel repair re-probes and selects the required adapter.
    st.stream_fail_first["h265_origin"] = 1
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve", {"TTLIVE_UPGRADE_DELAY": "2"})
    try:
        proc = run_cli("start", "https://www.tiktok.com/@upgradestream/live", "--wait", "80", env=env, timeout=110)
        assert_true(proc.returncode == 0, f"start failed: {proc.stdout[-2500:]}")
        job = newest_job(root / "state")
        status = read_status(root / "state", job)
        assert_true(status.get("quality", {}).get("codec") == "h264", f"initial quality {status.get('quality')}")
        status = wait_for_status(
            root / "state",
            job,
            lambda s: s.get("quality", {}).get("codec") == "hevc" and s.get("quality_history"),
            timeout=50,
        )
        assert_true(status.get("quality", {}).get("adapter") == "legacy_hevc", "upgraded stream did not use adapter")
        assert_true(status.get("quality_switch_note"), "switch note missing")
        assert_true((status.get("ffmpeg_restarts") or 0) >= 2, "new ffmpeg attempt not recorded")
        stop_job(env, job)
        mp4s = list((root / "out").glob("**/mp4/*.mp4"))
        codecs = set()
        for mp4 in mp4s:
            info = assert_mp4(mp4)
            video = next(s for s in info["streams"] if s.get("codec_type") == "video")
            codecs.add(video.get("codec_name"))
        assert_true("hevc" in codecs and "h264" in codecs, f"expected both codecs, got {codecs}")
        manifest = json.loads(next((root / "out").rglob("manifest.json")).read_text())
        assert_true(manifest.get("quality_history"), "manifest quality history missing")
    finally:
        cleanup(root)
        srv.stop()


def test_retry_success_same_live() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-retry"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="retrystream", live_id="live_retry_001")
    st.streams = {"h264_origin": str(MEDIA / "h264_360p30.flv")}
    st.duration = {"h264_origin": 40}
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve")
    try:
        proc = run_cli("start", "https://www.tiktok.com/@retrystream/live", "--wait", "70", env=env, timeout=100)
        assert_true(proc.returncode == 0, f"start failed: {proc.stdout[-2000:]}")
        job = newest_job(root / "state")
        time.sleep(2)
        status = read_status(root / "state", job)
        ff = status.get("ffmpeg_pid")
        assert_true(ff and _alive(ff), "ffmpeg pid missing")
        os.kill(ff, signal.SIGKILL)
        status = wait_for_status(
            root / "state",
            job,
            lambda s: (s.get("retry") or {}).get("recovered_at") and s.get("phase") == "recording",
            timeout=45,
        )
        assert_true((status.get("ffmpeg_restarts") or 0) >= 2, "retry did not restart ffmpeg")
        assert_true((status.get("retry") or {}).get("attempts", 0) >= 1, "retry attempts missing")
        stop_job(env, job)
        status = read_status(root / "state", job)
        assert_true(status.get("stop_reason") == "user", f"reason {status.get('stop_reason')}")
        assert_true(bool(list((root / "out").glob("**/mp4/*.mp4"))), "no mp4 after retry")
    finally:
        cleanup(root)
        srv.stop()


def test_stop_only_target() -> None:
    root = Path(tempfile.gettempdir()) / "ttlive-test-target"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    st = MockState(author="stream_a", live_id="live_a_001")
    st.streams = {"h264_origin": str(MEDIA / "h264_360p30.flv")}
    st.duration = {"h264_origin": 40}
    srv = MockServer(st).start()
    env = base_env(root, srv.url + "/api/resolve")
    try:
        proc = run_cli("start", "https://www.tiktok.com/@stream_a/live", "--wait", "70", env=env, timeout=100)
        assert_true(proc.returncode == 0, f"start A failed: {proc.stdout[-2000:]}")
        job_a = newest_job(root / "state")
        time.sleep(1)
        st.author = "stream_b"
        st.live_id = "live_b_001"
        proc = run_cli("start", "https://www.tiktok.com/@stream_b/live", "--wait", "70", env=env, timeout=100)
        assert_true(proc.returncode == 0, f"start B failed: {proc.stdout[-2000:]}")
        job_b = newest_job(root / "state")
        assert_true(job_a != job_b, "same job returned for A/B")
        proc = stop_job(env, job_a)
        assert_true(proc.returncode == 0, f"stop A failed: {proc.stdout[-1500:]}")
        status_b = read_status(root / "state", job_b)
        assert_true(status_b.get("phase") == "recording", f"B was stopped too: {status_b.get('phase')}")
        assert_true(_alive(status_b.get("pid") or 0), "B worker died")
        stop_job(env, job_b)
    finally:
        cleanup(root)
        srv.stop()


TESTS = [
    test_url_normalization,
    test_flv_rewriter,
    test_flv_rewriter_tiktok_sequence_header,
    test_probe_ranking,
    test_h264_record_stop,
    test_hevc_adapter_record,
    test_fallback_quality,
    test_initial_429,
    test_eof_then_429,
    test_live_id_change_stops,
    test_crash_recovery,
    test_duplicate_refused,
    test_low_disk_stop,
    test_upgrade_quality,
    test_retry_success_same_live,
    test_stop_only_target,
]


def main() -> int:
    if not (MEDIA / "index.json").is_file():
        print("test media missing; run tests/gen_media.py first")
        return 2
    failures = []
    started = time.monotonic()
    print(f"ttlive tests — {len(TESTS)} cases; no TikTok requests")
    for test in TESTS:
        t0 = time.monotonic()
        print(f"\n=== {test.__name__} ===", flush=True)
        try:
            test()
            print(f"PASS {test.__name__} ({time.monotonic() - t0:.1f}s)")
        except Exception as exc:
            failures.append((test.__name__, exc, traceback.format_exc()))
            print(f"FAIL {test.__name__} ({time.monotonic() - t0:.1f}s): {exc}")
    print(f"\n=== summary === {len(TESTS) - len(failures)}/{len(TESTS)} passed in {time.monotonic() - started:.1f}s")
    for name, exc, tb in failures:
        print(f"\n--- {name} ---")
        print(tb)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
