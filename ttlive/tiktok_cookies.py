"""Load only usable TikTok website cookies from a user-selected Netscape file."""
from __future__ import annotations

from http.cookiejar import Cookie
from pathlib import Path
import re
import time

from requests.cookies import RequestsCookieJar


def load_site_cookies(path: Path) -> RequestsCookieJar:
    jar = RequestsCookieJar()
    now = time.time()
    if not path.is_file():
        raise OSError("Cookie 文件不可用")
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            fields = line.rstrip("\r\n").removeprefix("#HttpOnly_").split("\t")
            if len(fields) != 7:
                continue
            domain, subdomains, scope, _secure, expiry, name, value = fields
            domain = domain.lower().removeprefix(".")
            if not (domain == "tiktok.com" or domain.endswith(".tiktok.com")):
                continue
            if (not re.fullmatch(r"[a-z0-9.-]+", domain) or not scope.startswith("/")
                    or subdomains.upper() not in {"TRUE", "FALSE"} or _secure.upper() not in {"TRUE", "FALSE"}
                    or not re.fullmatch(r"[!#$%&'*+.^_`|~a-zA-Z0-9-]+", name)
                    or not value or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                continue
            try:
                expires = int(expiry or "0") or None  # Netscape exporters also use 0 for session cookies.
            except ValueError:
                continue
            if expires is not None and expires <= now:
                continue
            include_children = subdomains.upper() == "TRUE"
            jar.set_cookie(Cookie(
                version=0, name=name, value=value, port=None, port_specified=False,
                domain=("." if include_children else "") + domain, domain_specified=include_children,
                domain_initial_dot=include_children, path=scope, path_specified=True,
                secure=True, expires=expires, discard=expires is None,
                comment=None, comment_url=None, rest={}, rfc2109=False,
            ))
    return jar
