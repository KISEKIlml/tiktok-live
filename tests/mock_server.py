from __future__ import annotations

"""Local mock TikTok resolver + FLV CDN for tests.

The worker talks to this over HTTP exactly like it talks to Streamlink/TikTok,
but no external request is ever made.
"""

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit


@dataclass
class MockState:
    author: str = "teststream"
    live_id: str = "live_test_001"
    title: str = "Test Live"
    streams: dict[str, str] = field(default_factory=dict)  # name -> file path
    api_mode: str = "ok"  # ok | offline | 429
    api_429_after: int | None = None
    api_retry_after: int = 60
    api_fail_first: int = 0
    api_calls: int = 0
    stream_fail_first: dict[str, int] = field(default_factory=dict)
    stream_requests: dict[str, int] = field(default_factory=dict)
    rate: float = 1.0
    duration: dict[str, float] = field(default_factory=dict)


class MockServer:
    def __init__(self, state: MockState):
        self.state = state
        self.httpd = _QuietServer(("127.0.0.1", 0), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.state = state  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> "MockServer":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def set_streams(self, streams: dict[str, Path | str], duration: dict[str, float] | None = None) -> None:
        self.state.streams = {k: str(v) for k, v in streams.items()}
        if duration:
            self.state.duration.update(duration)


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:  # noqa: ANN001
        # Clients intentionally abort probes/recordings; keep test output clean.
        pass


class MockServerContext:
    def __init__(self, state: MockState):
        self.server = MockServer(state).start()

    def __enter__(self) -> MockServer:
        return self.server

    def __exit__(self, *exc: Any) -> None:
        self.server.stop()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        pass

    @property
    def state(self) -> MockState:
        return self.server.state  # type: ignore[attr-defined]

    def _json(self, code: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parts = urlsplit(self.path)
        if parts.path == "/api/resolve":
            self._handle_api()
        elif parts.path.startswith("/flv/"):
            self._handle_flv(unquote(parts.path[len("/flv/") :]))
        elif parts.path == "/health":
            self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "not found"})

    def _handle_api(self) -> None:
        st = self.state
        st.api_calls += 1
        if st.api_fail_first > 0:
            st.api_fail_first -= 1
            self._json(500, {"error": "temporary mock error"})
            return
        if st.api_mode == "429" or (st.api_429_after is not None and st.api_calls > st.api_429_after):
            self._json(
                429,
                {"error": "rate limited"},
                headers={"Retry-After": str(st.api_retry_after)},
            )
            return
        if st.api_mode == "offline":
            self._json(404, {"offline": True})
            return
        base = f"http://127.0.0.1:{self.server.server_address[1]}"  # type: ignore[attr-defined]
        streams = {name: f"{base}/flv/{name}" for name in st.streams}
        self._json(
            200,
            {
                "status": 200,
                "author": st.author,
                "live_id": st.live_id,
                "title": st.title,
                "streams": streams,
            },
        )

    def _handle_flv(self, name: str) -> None:
        st = self.state
        st.stream_requests[name] = st.stream_requests.get(name, 0) + 1
        fail = st.stream_fail_first.get(name, 0)
        if fail > 0:
            st.stream_fail_first[name] = fail - 1
            self._json(500, {"error": "temporary stream error"})
            return
        path_value = st.streams.get(name)
        if not path_value:
            self._json(404, {"error": "stream not found"})
            return
        path = Path(path_value)
        if not path.is_file():
            self._json(404, {"error": "file not found"})
            return
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "video/x-flv")
        self.send_header("Content-Length", str(size))
        self.send_header("Connection", "close")
        self.end_headers()
        duration = st.duration.get(name) or 40.0
        bytes_per_second = max(1.0, size / max(duration, 0.1)) * max(st.rate, 0.01)
        started = time.monotonic()
        sent = 0
        try:
            with open(path, "rb") as fh:
                while sent < size:
                    chunk = fh.read(32 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    sent += len(chunk)
                    target = sent / bytes_per_second
                    delay = target - (time.monotonic() - started)
                    if delay > 0:
                        time.sleep(delay)
        except (BrokenPipeError, ConnectionResetError):
            pass
