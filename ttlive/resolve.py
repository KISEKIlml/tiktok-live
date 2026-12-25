from __future__ import annotations

import logging
import math
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from urllib3.util import Timeout

from .config import Settings
from .util import now_iso, redact_url, sanitize_text

log = logging.getLogger(__name__)


_DEFAULT_COOKIE_PATH = Path(__file__).resolve().parent.parent / "secrets" / "cookies.txt"


def cookie_file() -> Path | None:
    """Only use a local file supplied by the user or saved by the app."""
    env = os.environ.get("TTLIVE_COOKIE_FILE", "").strip()
    path = Path(env).expanduser() if env else _DEFAULT_COOKIE_PATH
    try:
        return path if path.is_file() else None
    except OSError:
        return None


@dataclass
class ResolvedStream:
    author: str
    live_id: str
    title: str
    streams: dict[str, str]
    headers: dict[str, str] = field(default_factory=dict)
    api_requests: int = 1


class ResolveError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status: int | None = None,
        retry_after: int | None = None,
        api_requests: int = 0,
    ):
        self.message = sanitize_text(message)
        super().__init__(self.message)
        self.code = code
        self.status = status
        self.retry_after = retry_after
        self.api_requests = api_requests

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": sanitize_text(self.message),
            "status": self.status,
            "retry_after": self.retry_after,
            "api_requests": self.api_requests,
        }


def _retry_after_from_headers(headers: Any) -> int | None:
    value = headers.get("Retry-After") if headers else None
    if value is None and headers:
        value = headers.get("retry-after")
    if value is None:
        return None
    value = str(value).strip()
    try:
        return max(0, int(value))
    except ValueError:
        pass
    try:
        deadline = parsedate_to_datetime(value)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        return max(0, math.ceil(deadline.timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class _RequestAudit:
    """Audit the per-session adapter transport, not logical API calls.

    Requests' Session.send also performs redirects; wrapping its adapter.send
    gives one start/end pair for each wire attempt (including redirect hops).
    Default Requests adapters do not retry, and no retry policy is added here.
    """

    def __init__(self, on_request: Callable[[dict[str, Any]], None] | None, deadline: float | None):
        self.on_request = on_request
        self.deadline = deadline
        self.count = 0
        self.stopped: ResolveError | None = None
        self.room_response: requests.Response | None = None

    def room_status(self) -> int | None:
        if self.room_response is None:
            return None
        try:
            payload = self.room_response.json()
            if payload.get("statusCode") == 0:
                return int(payload["data"]["liveRoom"]["status"])
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        return None

    def _emit(self, record: dict[str, Any]) -> None:
        if self.on_request is not None:
            self.on_request(record)

    def attach(self, http: requests.Session, *, mock: bool = False) -> None:
        # Only mutate adapters owned by this new session, never class/global state.
        adapters = {adapter for prefix, adapter in http.adapters.items()
                    if prefix in ("http://", "https://")}
        for adapter in adapters:
            transport = adapter.send

            def send(request, *, _transport=transport, **kwargs):
                if self.stopped is not None:
                    raise self.stopped
                if self.deadline is not None:
                    remaining = self.deadline - time.monotonic()
                    if remaining <= 0:
                        raise ResolveError("network", "直播地址刷新超时")
                    kwargs["timeout"] = Timeout(total=remaining)
                parts = urlsplit(request.url)
                endpoint = "mock_resolver" if mock else "other_http"
                if not mock and (parts.hostname == "tiktok.com" or
                                 (parts.hostname or "").endswith(".tiktok.com")):
                    endpoint = ("tiktok_live_api" if parts.path.rstrip("/") == "/api-live/user/room"
                                else "tiktok_page")
                if parts.hostname == "twitcasting.tv" and parts.path == "/streamserver.php":
                    endpoint = "twitcasting_live_api"
                request_id = self.count + 1
                fields = {"request_id": request_id, "category": endpoint}
                self._emit({**fields, "phase": "start", "at": now_iso(),
                            "status": None, "retry_after": None})
                # A failing pre-send callback does not count as an HTTP attempt.
                self.count = request_id
                started = time.monotonic()
                response = None
                error = None
                try:
                    response = _transport(request, **kwargs)
                    if endpoint == "tiktok_live_api" and response.status_code == 200:
                        self.room_response = response
                    if response.status_code in (401, 403, 429):
                        # Preserve restrictions even if Streamlink's URL resolver swallows
                        # the HTTP error as NoPluginError. Block subsequent sends.
                        self.stopped = ResolveError(
                            "rate_limited" if response.status_code == 429 else "access_denied",
                            f"resolver returned HTTP {response.status_code}", status=response.status_code,
                            retry_after=_retry_after_from_headers(response.headers),
                        )
                    return response
                except Exception as exc:
                    error = exc.__class__.__name__
                    raise
                finally:
                    self._emit({**fields, "phase": "end", "at": now_iso(),
                                "status": response.status_code if response is not None else None,
                                "retry_after": _retry_after_from_headers(response.headers)
                                if response is not None else None,
                                "elapsed_seconds": round(time.monotonic() - started, 6),
                                "error": error})

            adapter.send = send


def _walk_exception(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    current: BaseException | None = exc
    for _ in range(8):
        if current is None or current in seen:
            break
        seen.append(current)
        current = current.__cause__ or current.__context__
    return seen


_HTTP_STATUS_RE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?(?:\s+error)?|status(?:\s+code)?)\s*[:=]?\s*([45]\d{2})\b",
    re.IGNORECASE,
)


def _classify_exception(exc: BaseException) -> ResolveError:
    text = sanitize_text(str(exc))
    status: int | None = None
    retry_after: int | None = None
    for item in _walk_exception(exc):
        for attr in ("status_code", "status", "code"):
            value = getattr(item, attr, None)
            if isinstance(value, int) and 100 <= value <= 599:
                status = value
                break
        response = getattr(item, "response", None)
        if response is not None:
            status = getattr(response, "status_code", status)
            retry_after = _retry_after_from_headers(getattr(response, "headers", None))
        if status:
            break
    lowered = text.lower()
    if status is None:
        match = _HTTP_STATUS_RE.search(lowered)
        if match:
            status = int(match.group(1))
        elif "too many requests" in lowered:
            status = 429
    if status == 429:
        return ResolveError("rate_limited", text or "HTTP 429", status=429, retry_after=retry_after)
    if status in (401, 403):
        return ResolveError("access_denied", text or f"HTTP {status}", status=status)
    if "offline" in lowered or "not currently live" in lowered:
        return ResolveError("offline", text or "channel is offline", status=status)
    if "no plugin" in lowered or "unsupported" in lowered:
        return ResolveError("unsupported", text or "unsupported URL", status=status)
    return ResolveError("network", text or exc.__class__.__name__, status=status, retry_after=retry_after)


def _resolve_mock(settings: Settings, audit: _RequestAudit) -> ResolvedStream:
    assert settings.mock_api
    with requests.Session() as http:
        audit.attach(http, mock=True)
        try:
            resp = http.get(settings.mock_api, timeout=15)
        except requests.RequestException as exc:
            raise ResolveError("network", f"mock resolver: {exc.__class__.__name__}") from exc
    if resp.status_code == 429:
        raise ResolveError(
            "rate_limited",
            "mock resolver returned HTTP 429",
            status=429,
            retry_after=_retry_after_from_headers(resp.headers),
        )
    if resp.status_code not in (200, 404):
        raise ResolveError("api", f"mock resolver HTTP {resp.status_code}", status=resp.status_code)
    try:
        data = resp.json()
    except ValueError as exc:
        raise ResolveError("api", "mock resolver returned invalid JSON") from exc
    if data.get("status") == 429:
        raise ResolveError(
            "rate_limited",
            "mock resolver status 429",
            status=429,
            retry_after=data.get("retry_after"),
        )
    if data.get("status") == 404 or data.get("offline"):
        raise ResolveError("offline", "mock channel is offline", status=404)
    if resp.status_code == 404:
        raise ResolveError("api", "mock resolver HTTP 404", status=404)
    streams = data.get("streams") or {}
    if not isinstance(streams, dict) or not streams:
        raise ResolveError("stream_unavailable", "mock resolver returned no streams")
    resolved = ResolvedStream(
        author=str(data.get("author") or "teststream"),
        live_id=str(data.get("live_id") or ""),
        title=str(data.get("title") or ""),
        streams={str(k): str(v) for k, v in streams.items() if v},
        headers=dict(data.get("headers") or {}),
        api_requests=1,
    )
    log.info("mock resolver: %s streams, live_id=%s", len(resolved.streams), resolved.live_id)
    return resolved


def _headers_from_session(session: Any, live_url: str) -> dict[str, str]:
    result = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        ),
        "Referer": live_url,
        "Origin": "https://www.tiktok.com",
    }
    try:
        headers = session.http.headers
        for key in ("User-Agent", "Referer", "Origin"):
            if headers.get(key):
                result[key] = headers[key]
    except Exception:
        pass
    # These headers are reused for different media hosts and redirects. Keep
    # website login cookies in the resolver's domain-aware HTTPS cookie jar.
    return result


def _resolve_streamlink(url: str, audit: _RequestAudit) -> ResolvedStream:
    started = time.monotonic()
    try:
        from streamlink import Streamlink
        from streamlink.exceptions import NoPluginError
    except Exception as exc:  # pragma: no cover
        raise ResolveError("api", f"streamlink import failed: {exc.__class__.__name__}") from exc

    session = Streamlink()
    audit.attach(session.http)
    session.set_option("http-timeout", 20)
    cookie_path = cookie_file()
    if cookie_path:
        from .tiktok_cookies import load_site_cookies
        try:
            session.http.cookies.update(load_site_cookies(cookie_path))
        except (OSError, UnicodeError):
            session.http.close()
            raise ResolveError("cookie_file", "无法读取 TikTok Cookie 文件，请在设置中重新选择。") from None
    try:
        try:
            _plugin_name, plugin_class, resolved_url = session.resolve_url(url)
        except NoPluginError as exc:
            raise ResolveError("unsupported", "no Streamlink plugin for this URL") from exc
        plugin = plugin_class(session, resolved_url)
        streams = plugin.streams()
        if not streams:
            if audit.room_status() == 4:
                raise ResolveError("offline", "channel is offline")
            raise ResolveError("stream_unavailable", "直播接口暂未返回可用媒体地址")

        urls: dict[str, str] = {}
        for name, stream in streams.items():
            stream_url = getattr(stream, "url", None)
            if not stream_url:
                try:
                    stream_url = stream.to_url()
                except Exception:
                    stream_url = None
            if stream_url:
                urls[str(name)] = str(stream_url)
        if not urls:
            raise ResolveError("unsupported", "Streamlink returned no HTTP-FLV stream URLs")

        author = str(getattr(plugin, "author", "") or "")
        live_id = str(getattr(plugin, "id", "") or "")
        title = str(getattr(plugin, "title", "") or "")
        headers = _headers_from_session(session, url)
        log.info(
            "resolved %s: %s streams in %.1fs, live_id=%s",
            redact_url(url), len(urls), time.monotonic() - started, live_id or "<missing>",
        )
        return ResolvedStream(
            author=author, live_id=live_id, title=title, streams=urls, headers=headers,
            api_requests=audit.count,
        )
    finally:
        session.http.close()


def _resolve_twitcasting(url: str, audit: _RequestAudit) -> ResolvedStream:
    """Public live HLS only. Keep TikTok cookies out of both transports."""
    from .urls import normalize_live_url
    target = normalize_live_url(url)
    headers = {"Referer": f"https://twitcasting.tv/{target.author}",
               "Origin": "https://twitcasting.tv", "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Safari/605.1.15"}
    with requests.Session() as http:
        audit.attach(http)
        response = http.get("https://twitcasting.tv/streamserver.php", headers=headers, timeout=15,
                            params={"target": target.author, "mode": "client", "player": "pc_web"})
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict) or "movie" not in data:
        raise ResolveError("api", "TwitCasting 未返回有效的场次信息")
    movie = data["movie"]
    if movie is not None and (not isinstance(movie, dict) or not movie):
        raise ResolveError("api", "TwitCasting 返回了异常的直播信息")
    if movie is None or movie.get("live") is False:
        # Even a pinned movie can temporarily report live=false. Only a
        # different live ID is definitive without a second observation.
        raise ResolveError("offline", "TwitCasting 频道未开播")
    live_id = str(movie.get("id") or "")
    if movie.get("live") is not True or not re.fullmatch("[1-9][0-9]*", live_id):
        raise ResolveError("stream_unavailable", "TwitCasting 直播信息尚未就绪")
    if target.movie_id and live_id != target.movie_id:
        raise ResolveError("live_id_changed", "指定场次已结束，未录制其他场次")
    streams = {}
    hls = data.get("tc-hls")
    variants = hls.get("streams") if isinstance(hls, dict) else None
    if not isinstance(variants, dict):
        raise ResolveError("stream_unavailable", "TwitCasting 暂未提供公开 HLS 视频流")
    for name, media in variants.items():
        if not isinstance(media, str) or not re.fullmatch("[a-zA-Z0-9_-]+", name):
            continue
        parts = urlsplit(media)
        if (parts.scheme == "https" and (parts.hostname or "").endswith(".twitcasting.tv")
                and not parts.username and not parts.port and "audio" not in name.lower()):
            streams["hls_" + name] = media
    if not streams:
        raise ResolveError("stream_unavailable", "未找到公开的 TwitCasting HLS 视频流")
    return ResolvedStream(target.author, live_id, str(movie.get("title") or ""), streams, headers)


def resolve(
    url: str,
    settings: Settings,
    *,
    on_request: Callable[[dict[str, Any]], None] | None = None,
    deadline: float | None = None,
) -> ResolvedStream:
    """Resolve once, auditing every HTTP attempt without URLs or credentials.

    on_request receives phase=start/end, request_id (local to this call), category,
    at (ISO time), status and parsed retry_after seconds. End records additionally
    contain elapsed_seconds and an exception class name (never exception text).
    api_requests counts actual adapter transmissions, including failures/redirects;
    callers using the callback must not add it again to their start-event count.
    A monotonic deadline limits transport timeouts across reconnect lookups.
    """
    audit = _RequestAudit(on_request, deadline)
    try:
        if settings.mock_api:
            result = _resolve_mock(settings, audit)
        elif url.startswith("https://twitcasting.tv/"):
            result = _resolve_twitcasting(url, audit)
        else:
            result = _resolve_streamlink(url, audit)
    except Exception as exc:
        error = audit.stopped or (exc if isinstance(exc, ResolveError) else _classify_exception(exc))
        error.api_requests = audit.count
        if error is exc:
            raise
        raise error from exc
    if audit.stopped is not None:
        audit.stopped.api_requests = audit.count
        raise audit.stopped
    result.api_requests = audit.count
    return result
