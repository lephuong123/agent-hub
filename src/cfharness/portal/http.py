"""HTTP ra ngoài của cổng (Google token/JWKS, Turnstile siteverify) — stdlib `urllib`, không theo chuyển hướng, trần cỡ, hạn giờ.

Hàm `Http = (method, url, data, headers) -> (status, body)` thay được: test truyền IdP/Turnstile GIẢ (không bao giờ gọi mạng thật).
Chỉ `https://` (trừ khi test truyền http giả). Lỗi mạng → `HttpError` (không mang URL/thân — có thể chứa secret).
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Protocol

MAX_BODY = 1024 * 1024
TIMEOUT_S = 10.0


class HttpError(Exception):
    pass


class Http(Protocol):
    def __call__(self, method: str, url: str, data: dict[str, str] | None = None,
                 headers: dict[str, str] | None = None) -> tuple[int, bytes]: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # type: ignore[no-untyped-def]
        return None


def _opener() -> urllib.request.OpenerDirector:
    # không proxy môi trường (HTTPS_PROXY lạ không được đọc token Google), không chuyển hướng
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def urllib_http(method: str, url: str, data: dict[str, str] | None = None, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    if not url.startswith("https://"):
        raise HttpError("chỉ nhận https")
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": "cfharness-portal", **(headers or {})})
    try:
        with _opener().open(req, timeout=TIMEOUT_S) as r:
            return int(r.status), r.read(MAX_BODY + 1)[:MAX_BODY]
    except urllib.error.HTTPError as e:
        try:
            return int(e.code), e.read(MAX_BODY)
        except OSError:
            return int(e.code), b""
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HttpError(e.__class__.__name__) from None


def urllib_http_any(method: str, url: str, data: dict[str, str] | None = None, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    """Như `urllib_http` nhưng nhận http:// — CHỈ dùng cho địa chỉ loopback đã kiểm (`admin.loopback_url`, hàng đợi AI local)."""
    from .admin import loopback_url

    if not loopback_url(url):
        raise HttpError("chỉ nhận địa chỉ loopback")
    req = urllib.request.Request(url, method=method, headers={"User-Agent": "cfharness-portal", **(headers or {})})
    try:
        with _opener().open(req, timeout=5.0) as r:
            return int(r.status), r.read(MAX_BODY + 1)[:MAX_BODY]
    except urllib.error.HTTPError as e:
        return int(e.code), b""
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HttpError(e.__class__.__name__) from None


HttpFn = Callable[..., tuple[int, bytes]]
