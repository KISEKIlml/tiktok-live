from __future__ import annotations

import json
import logging
import struct
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import requests

from .util import redact_url, sanitize_text

log = logging.getLogger(__name__)

FLV_TAG_AUDIO = 8
FLV_TAG_VIDEO = 9
FLV_TAG_SCRIPT = 18
FLV_CODEC_HEVC_LEGACY = 0x0C
FLV_VIDEO_ENHANCED = 0x80
FOURCC_HVC1 = b"hvc1"


@dataclass
class RewriterStats:
    bytes_in: int = 0
    bytes_out: int = 0
    tags_in: int = 0
    tags_out: int = 0
    video_tags_in: int = 0
    video_tags_rewritten: int = 0
    video_tags_dropped: int = 0
    truncated_tail_bytes: int = 0

    def as_dict(self) -> dict[str, int]:
        return self.__dict__.copy()


class FLVStreamRewriter:
    """Losslessly rewrite legacy HEVC-in-FLV (codec id 0x0C) to Enhanced FLV.

    TikTok's older HEVC FLV variant stores an HEVCDecoderConfigurationRecord in
    a legacy video tag. FFmpeg 8.x demuxes that tag type but fails to extract
    the extradata ("No start code is found"). Enhanced FLV uses the same HEVC
    payload behind a fourcc header, which FFmpeg handles. This rewriter only
    changes the tag header/4-byte codec marker; it never touches NALUs, audio
    or timestamps, so it is lossless.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self._header_done = False
        self._data_offset = 9
        self.stats = RewriterStats()

    def _need_header(self) -> int:
        if len(self._buf) < 9:
            return 9 + 4
        if self._buf[:3] != b"FLV":
            # Not FLV; pass through everything so ffmpeg can report the real error.
            self._header_done = True
            return 0
        self._data_offset = struct.unpack(">I", bytes(self._buf[5:9]))[0]
        if self._data_offset < 9 or self._data_offset > 1024:
            self._data_offset = 9
        return self._data_offset + 4

    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        self.stats.bytes_in += len(chunk)
        self._buf.extend(chunk)

        out = bytearray()
        if not self._header_done:
            need = self._need_header()
            if need and len(self._buf) < need:
                return b""
            if self._buf[:3] != b"FLV":
                out.extend(self._buf)
                self._buf.clear()
                self._header_done = True
                self.stats.bytes_out += len(out)
                return bytes(out)
            out.extend(self._buf[:need])
            del self._buf[:need]
            self._header_done = True

        while len(self._buf) >= 11:
            tag_type = self._buf[0]
            data_size = int.from_bytes(self._buf[1:4], "big")
            total = 11 + data_size + 4
            if len(self._buf) < total:
                break
            tag_header = bytes(self._buf[:11])
            data = bytes(self._buf[11 : 11 + data_size])
            prev_size = bytes(self._buf[11 + data_size : total])
            del self._buf[:total]
            self.stats.tags_in += 1

            new_data = data
            if tag_type == FLV_TAG_VIDEO and data:
                self.stats.video_tags_in += 1
                new_data = self._rewrite_video(data)
                if new_data is None:
                    self.stats.video_tags_dropped += 1
                    continue
                if new_data is not data:
                    self.stats.video_tags_rewritten += 1

            out.extend(self._build_tag(tag_header, new_data))
            self.stats.tags_out += 1

        self.stats.bytes_out += len(out)
        return bytes(out)

    def _rewrite_video(self, data: bytes) -> bytes | None:
        first = data[0]
        if first & FLV_VIDEO_ENHANCED:
            return data
        codec = first & 0x0F
        if codec != FLV_CODEC_HEVC_LEGACY:
            return data
        if len(data) < 2:
            return None
        frametype = (first >> 4) & 0x07
        packet_type = data[1]
        rest = data[2:]
        if packet_type == 0:
            # SequenceStart: no composition-time field. Some TikTok legacy
            # streams still carry a 3-byte zero CTS before the HEVC config;
            # strip it so FFmpeg can parse the extradata.
            if len(rest) >= 4 and rest[:3] == b"\x00\x00\x00" and rest[3] == 0x01:
                rest = rest[3:]
            return bytes([FLV_VIDEO_ENHANCED | 0x00]) + FOURCC_HVC1 + rest
        if packet_type == 1:
            # CodedFrames: preserve the 3-byte composition time in rest.
            return bytes([FLV_VIDEO_ENHANCED | ((frametype or 1) << 4) | 0x01]) + FOURCC_HVC1 + rest
        if packet_type == 2:
            # SequenceEnd: nothing meaningful to decode; drop.
            return None
        # Unknown legacy packet type: drop rather than feed garbage to ffmpeg.
        return None

    @staticmethod
    def _build_tag(original_header: bytes, data: bytes) -> bytes:
        tag_type = original_header[0]
        timestamp = int.from_bytes(original_header[4:7], "big") | (original_header[7] << 24)
        stream_id = original_header[8:11]
        header = (
            bytes([tag_type])
            + len(data).to_bytes(3, "big")
            + (timestamp & 0xFFFFFF).to_bytes(3, "big")
            + bytes([(timestamp >> 24) & 0xFF])
            + stream_id
        )
        return header + data + struct.pack(">I", 11 + len(data))

    def flush(self) -> bytes:
        if self._buf:
            self.stats.truncated_tail_bytes += len(self._buf)
            self._buf.clear()
        return b""


class _AdapterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "ttlive-flvfix/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        log.debug("adapter http: " + fmt, *args)

    def do_GET(self) -> None:  # noqa: N802
        if self.path not in ("/live.flv", "/"):
            self.send_error(404, "not found")
            return

        upstream = self.server.upstream_url  # type: ignore[attr-defined]
        headers = self.server.upstream_headers  # type: ignore[attr-defined]
        stats = self.server.stats  # type: ignore[attr-defined]
        log_path = self.server.adapter_log  # type: ignore[attr-defined]

        try:
            resp = requests.get(
                upstream,
                headers=headers,
                stream=True,
                timeout=(10, 30),
                allow_redirects=True,
            )
        except requests.RequestException as exc:
            self._log(log_path, "upstream_error", error=exc.__class__.__name__)
            self.send_error(502, "upstream unavailable")
            return

        if resp.status_code != 200:
            retry_after = resp.headers.get("Retry-After")
            self._log(
                log_path,
                "upstream_http_error",
                status=resp.status_code,
                retry_after=retry_after,
            )
            self.send_response(resp.status_code)
            if retry_after:
                self.send_header("Retry-After", retry_after)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            body = f"upstream HTTP {resp.status_code}".encode()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            resp.close()
            return

        self.send_response(200)
        self.send_header("Content-Type", "video/x-flv")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()

        rewriter = FLVStreamRewriter()
        started = time.monotonic()
        try:
            for chunk in resp.iter_content(chunk_size=16 * 1024):
                if not chunk:
                    continue
                out = rewriter.feed(chunk)
                if out:
                    self.wfile.write(out)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except requests.RequestException as exc:
            self._log(log_path, "upstream_read_error", error=exc.__class__.__name__)
        except OSError as exc:
            self._log(log_path, "write_error", error=exc.__class__.__name__)
        finally:
            try:
                tail = rewriter.flush()
                if tail:
                    self.wfile.write(tail)
                    self.wfile.flush()
            except OSError:
                pass
            resp.close()
            stats.update(rewriter.stats.as_dict())
            self._log(
                log_path,
                "stream_end",
                seconds=round(time.monotonic() - started, 1),
                **rewriter.stats.as_dict(),
            )

    @staticmethod
    def _log(path: str | None, event: str, **fields: Any) -> None:
        line = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **fields}
        text = sanitize_text(json.dumps(line, ensure_ascii=False))
        log.info("adapter %s", text)
        if path:
            try:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(text + "\n")
            except OSError:
                pass


def sniff_flv_video_codec(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: tuple[float, float] = (5, 10),
    max_bytes: int = 512 * 1024,
) -> tuple[str, str]:
    """Read only the first video tag to identify the FLV codec variant.

    Returns (kind, error) where kind is legacy_hevc, enhanced_hevc, h264,
    other, http_<status>, network, or unknown. This avoids waiting for
    FFmpeg's demuxer to time out on legacy HEVC.
    """
    req_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        ),
        "Referer": "https://www.tiktok.com/",
        "Accept": "*/*",
    }
    if headers:
        req_headers.update(headers)
    try:
        resp = requests.get(url, headers=req_headers, stream=True, timeout=timeout, allow_redirects=True)
    except requests.RequestException as exc:
        return "network", exc.__class__.__name__
    try:
        if resp.status_code != 200:
            return f"http_{resp.status_code}", resp.headers.get("Retry-After") or ""
        buf = bytearray()
        for chunk in resp.iter_content(chunk_size=8192):
            if not chunk:
                continue
            buf.extend(chunk)
            kind = _parse_first_video_tag(buf)
            if kind:
                return kind, ""
            if len(buf) >= max_bytes:
                break
        return "unknown", ""
    except requests.RequestException as exc:
        return "network", exc.__class__.__name__
    finally:
        resp.close()


def _parse_first_video_tag(buf: bytearray) -> str | None:
    if len(buf) < 13:
        return None
    if bytes(buf[:3]) != b"FLV":
        return "other"
    data_offset = int.from_bytes(bytes(buf[5:9]), "big")
    if data_offset < 9 or data_offset > 1024:
        data_offset = 9
    pos = data_offset + 4
    while pos + 11 <= len(buf):
        tag_type = buf[pos]
        size = int.from_bytes(bytes(buf[pos + 1 : pos + 4]), "big")
        if pos + 11 + size + 4 > len(buf):
            return None
        if tag_type == FLV_TAG_VIDEO and size >= 1:
            first = buf[pos + 11]
            if first & FLV_VIDEO_ENHANCED:
                fourcc = bytes(buf[pos + 12 : pos + 16]) if size >= 5 else b""
                if fourcc == FOURCC_HVC1:
                    return "enhanced_hevc"
                return "other"
            codec = first & 0x0F
            if codec == FLV_CODEC_HEVC_LEGACY:
                return "legacy_hevc"
            if codec == 7:
                return "h264"
            return "other"
        pos += 11 + size + 4
    return None


class AdapterServer:
    """Local, loopback-only HTTP server that serves the rewritten FLV stream."""

    def __init__(
        self,
        upstream_url: str,
        headers: dict[str, str] | None = None,
        log_path: Path | None = None,
    ) -> None:
        self.upstream_url = upstream_url
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
            ),
            "Referer": "https://www.tiktok.com/",
            "Accept": "*/*",
        }
        if headers:
            self.headers.update(headers)
        self.log_path = str(log_path) if log_path else None
        self.stats: dict[str, int] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _AdapterHandler)
        server.daemon_threads = True
        server.upstream_url = self.upstream_url  # type: ignore[attr-defined]
        server.upstream_headers = self.headers  # type: ignore[attr-defined]
        server.stats = self.stats  # type: ignore[attr-defined]
        server.adapter_log = self.log_path  # type: ignore[attr-defined]
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, name="ttlive-flvfix", daemon=True)
        self._thread.start()
        port = server.server_address[1]
        log.info("adapter listening on 127.0.0.1:%s for %s", port, redact_url(self.upstream_url))
        return f"http://127.0.0.1:{port}/live.flv"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
