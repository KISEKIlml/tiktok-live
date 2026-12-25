from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

_USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SHORT_HOSTS = {"vm.tiktok.com", "vt.tiktok.com"}


class UrlError(ValueError):
    pass


@dataclass(frozen=True)
class LiveURL:
    url: str
    author: str
    platform: str = "tiktok"
    movie_id: str = ""

    @property
    def key(self) -> str:
        return channel_key(self.url, self.author)


TikTokUrl = LiveURL


def channel_key(url: str, author: str) -> str:
    prefix = "twitcasting/" if str(url).startswith("https://twitcasting.tv/") else ""
    return prefix + author.lstrip("@").lower()


def normalize_live_url(raw: str) -> LiveURL:
    value = (raw or "").strip().strip("<>")
    if not value.startswith(("https://", "http://")):
        value = "https://" + value.lstrip("/")
    parts = urlsplit(value)
    if parts.hostname not in ("twitcasting.tv", "www.twitcasting.tv"):
        return normalize_tiktok_url(raw)
    path = re.sub(r"%3a", ":", parts.path, flags=re.I)
    match = re.fullmatch(r"/((?:[a-z]:)?[A-Za-z0-9_-]{1,80})(?:/movie/([1-9][0-9]{0,24}))?/?", path)
    if not match or parts.username or parts.port:
        raise UrlError("请粘贴 TwitCasting 频道或 /movie/数字 链接")
    author, movie = match.groups()
    suffix = "/movie/" + movie if movie else ""
    return LiveURL(f"https://twitcasting.tv/{author}{suffix}", author, "twitcasting", movie or "")


def normalize_tiktok_url(raw: str, follow_short_links: bool = True, timeout: float = 15.0) -> TikTokUrl:
    """Normalize a TikTok LIVE URL and strip all tracking parameters.

    Accepted forms:
      https://www.tiktok.com/@user/live?...
      https://www.tiktok.com/@user
      https://vm.tiktok.com/SHORTCODE/
    """
    value = (raw or "").strip().strip("<>")
    if not value:
        raise UrlError("empty URL")
    if not value.startswith(("http://", "https://")):
        value = "https://" + value.lstrip("/")

    parts = urlsplit(value)
    host = (parts.hostname or "").lower()
    if host in _SHORT_HOSTS:
        if not follow_short_links:
            raise UrlError("short TikTok URL needs redirect resolution")
        import requests
        try:
            resp = requests.get(value, allow_redirects=True, timeout=timeout, stream=True)
            final = resp.url
            resp.close()
        except requests.RequestException as exc:
            raise UrlError(f"could not resolve short URL: {exc.__class__.__name__}") from exc
        return normalize_tiktok_url(final, follow_short_links=False, timeout=timeout)

    if host not in {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}:
        raise UrlError(f"not a TikTok URL: {host or value}")

    path = re.sub(r"/+", "/", parts.path or "/")
    match = re.fullmatch(r"/@([A-Za-z0-9._-]+)(?:/live)?/?", path)
    if not match:
        raise UrlError("URL must look like https://www.tiktok.com/@username/live")
    author = match.group(1)
    if not _USER_RE.fullmatch(author):
        raise UrlError("invalid TikTok username")
    return TikTokUrl(url=f"https://www.tiktok.com/@{author}/live", author=author)


def same_author(a: str, b: str) -> bool:
    return a.lstrip("@").lower() == b.lstrip("@").lower()
