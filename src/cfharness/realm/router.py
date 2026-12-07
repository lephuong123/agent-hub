"""Router Studio của hệ — `cfharness realm router <hệ>` (plan-studio-id-routing PR3, Kiến trúc mới thành phần 2–3 + bảng An ninh).

Tunnel của hệ có MỘT luật wildcard `*.<studio_suffix> → 127.0.0.1:<router_port>`; router tra `Host → studio_id → web_port` trong
`portal.db` (CHỈ ĐỌC, `mode=ro`) rồi proxy stream tới hub của Studio trên loopback, giữ nguyên Host.

- Tiến trình RIÊNG (LaunchDaemon `com.cfharness.router.<hệ>`, user dịch vụ của hệ, không bao giờ user của Studio): response của Studio
  (coi là thù địch) không bao giờ được xử lý trong tiến trình giữ khoá ký handoff. Router không giữ secret, không kiểm quyền (quyết định
  quyền chỉ ở portal + hub), chỉ ghi `router.db` (`router_hints`, realm/router_db.py).
- Host: đúng `st-<10 base32>.<studio_suffix>` (chữ thường, không cổng); sai dạng / Studio không có / `deleted|deleting|locked|failed`
  → CÙNG một trang 404 (từng byte). `sleeping|provisioning` → 303 về `https://<portal>/s/<id>?next=<đường dẫn an toàn>` (router KHÔNG tự
  đánh thức — request ẩn danh không kích hoạt được việc đánh thức). `ready` → proxy (tra DB cache 2 s, chỉ cho `ready`).
- Upstream từ chối kết nối → 502 + link về portal + ghi `router_hints.stale_at` (tick của portal đối chiếu lại Studio đó).
- Stream hai chiều không buffer: thân request đọc từng mảnh từ ASGI (trần `max_body_mb`), response `aiter_raw` (giữ nguyên mã hoá của
  upstream); SSE: không timeout đọc, `Accept-Encoding: identity`; client ngắt → đóng kết nối upstream ngay.
- Lọc: Cookie chỉ chuyển tên `__Host-ahub_web_*` (≤ 8 KB, vượt → bỏ hết); bỏ `X-Forwarded-*`/`Forwarded`/`X-Real-IP` của client, tự đặt
  `X-Forwarded-Proto: https`, giữ `CF-Connecting-IP` (Cloudflare ghi đè); request mang `Service-Worker` → 403; response: bỏ `Set-Cookie`
  có `Domain=`, bỏ `Service-Worker-Allowed`, ép HSTS / `X-Frame-Options: DENY` / COOP same-origin / `nosniff`.
- Trần kết nối đồng thời theo Studio (`max_conns_per_studio`, mặc định 64) → 503 + `Retry-After`.
- Log CHỈ metadata: studio_id, method, status, bytes, thời gian — không đường dẫn/query (có thể mang token), không header, không thân.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import quote, unquote

from . import ids as RI

try:  # httpx2 (pydantic) là phụ thuộc của mcp; httpx gốc nếu có
    import httpx2 as _httpx
except ImportError:  # pragma: no cover
    import httpx as _httpx  # type: ignore[no-redef]

log = logging.getLogger("cfharness.realm.router")
for _n in ("httpx", "httpx2", "httpcore", "httpcore2"):
    logging.getLogger(_n).setLevel(logging.WARNING)

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]

COOKIE_PREFIXES: tuple[str, ...] = ("__Host-ahub_web_",)  # phiên hub + thiết bị tin cậy (`__Host-ahub_web_<hash>[_dev]`, PR4)
COOKIE_MAX_BYTES = 8 * 1024
DEFAULT_MAX_CONNS = 64
DEFAULT_MAX_BODY_MB = 4096  # = mặc định `transfer.max_upload_mb` của hub
CACHE_S = 2.0
ROUTABLE = ("ready", "sleeping", "provisioning")

HOP_BY_HOP = frozenset({"connection", "keep-alive", "proxy-connection", "proxy-authenticate", "proxy-authorization", "te", "trailer",
                        "trailers", "transfer-encoding", "upgrade"})
# Header client KHÔNG được tự khai cho hub (IP/giao thức giả) — router tự đặt X-Forwarded-Proto.
DROP_REQUEST = frozenset({"forwarded", "x-real-ip", "x-client-ip", "true-client-ip", "via", "expect", "service-worker", "cookie", "host",
                          "content-length", "accept-encoding"})
DROP_RESPONSE = frozenset({"service-worker-allowed", "server", "x-powered-by", "strict-transport-security", "x-frame-options",
                           "cross-origin-opener-policy", "x-content-type-options"})
SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("strict-transport-security", "max-age=31536000"),
    ("x-frame-options", "DENY"),
    ("cross-origin-opener-policy", "same-origin"),
    ("x-content-type-options", "nosniff"),
)
_NEXT_RE = re.compile(r"/[A-Za-z0-9/_\-.~%?=&+,:@]{0,511}")
_BAD_PATH = re.compile(rb"[\x00-\x20\x7f\\]")
_DOT_SEG = re.compile(r"(^|/)\.{1,2}(/|$)")

NOT_FOUND_BODY = (b"<!doctype html><html lang=\"vi\"><meta charset=\"utf-8\"><title>Kh\xc3\xb4ng t\xc3\xacm th\xe1\xba\xa5y</title>"
                  b"<p>Kh\xc3\xb4ng t\xc3\xacm th\xe1\xba\xa5y trang n\xc3\xa0y.</p></html>\n")


class _BodyTooLarge(Exception):
    pass


class _ClientGone(Exception):
    pass


# ============================================================================ tra Studio
class PortalLookup:
    """`SELECT state, web_port FROM studios WHERE id=?` trên `portal.db` (`mode=ro`). Cache `CACHE_S` CHỈ cho Studio `ready` (đổi trạng
    thái ngủ/khoá có hiệu lực ≤ 2 s). Lỗi mở/đọc DB → coi như không có (404) + log; lần sau mở lại."""

    def __init__(self, db: Path, *, clock: Callable[[], float] = time.monotonic, cache_s: float = CACHE_S) -> None:
        self.db = Path(db)
        self.clock = clock
        self.cache_s = cache_s
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, str, int | None]] = {}

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, check_same_thread=False, timeout=2)
        return self._conn

    def get(self, studio_id: str) -> tuple[str, int | None] | None:
        now = self.clock()
        with self._lock:
            hit = self._cache.get(studio_id)
            if hit is not None and now - hit[0] < self.cache_s:
                return hit[1], hit[2]
            try:
                row = self._connect().execute("SELECT state, web_port FROM studios WHERE id=?", (studio_id,)).fetchone()
            except sqlite3.Error as e:
                log.warning("đọc portal.db lỗi: %s", e.__class__.__name__)
                self.close_locked()
                return None
            if row is None:
                self._cache.pop(studio_id, None)
                return None
            state, port = str(row[0]), (int(row[1]) if row[1] is not None else None)
            if state == "ready":
                if len(self._cache) > 4096:
                    self._cache.clear()
                self._cache[studio_id] = (now, state, port)
            else:
                self._cache.pop(studio_id, None)
            return state, port

    def close_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error as e:  # pragma: no cover — đóng kết nối hỏng
                log.debug("đóng portal.db lỗi: %s", e.__class__.__name__, exc_info=True)
            self._conn = None

    def close(self) -> None:
        with self._lock:
            self.close_locked()


# ============================================================================ hàm thuần
def studio_of_host(host: str | None, suffix: str) -> str | None:
    """`st-<10 base32>.<suffix>` (khớp CHÍNH XÁC, chữ thường, không cổng) → Studio ID; còn lại → None."""
    if not host or not isinstance(host, str) or len(host) > 300:
        return None
    tail = "." + suffix
    if not host.endswith(tail):
        return None
    return RI.studio_id_of_label(host[: -len(tail)])


def path_ok(raw_path: bytes) -> bool:
    """Đường dẫn origin-form sạch: bắt đầu `/`, không `//`, không ký tự điều khiển/khoảng trắng/`\\`, không đoạn `.`/`..` (kể cả `%2e`)."""
    if not raw_path.startswith(b"/") or raw_path.startswith(b"//") or _BAD_PATH.search(raw_path) or len(raw_path) > 8192:
        return False
    path = raw_path.split(b"?", 1)[0]
    try:
        dec = unquote(path.decode("ascii"), errors="strict")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return False
    return not (_DOT_SEG.search(dec) or "\\" in dec or "\x00" in dec)


def filter_cookies(values: Iterable[str]) -> str | None:
    """Chỉ giữ cookie tên `__Host-ahub_web_*` (Studio bên cạnh không đặt được cookie `__Host-` lên host này). Kết quả > 8 KB → bỏ hết."""
    keep: list[str] = []
    for v in values:
        for part in v.split(";"):
            part = part.strip()
            name = part.split("=", 1)[0].strip()
            if "=" in part and name.startswith(COOKIE_PREFIXES):
                keep.append(part)
    if not keep:
        return None
    out = "; ".join(keep)
    return None if len(out.encode("latin-1", "replace")) > COOKIE_MAX_BYTES else out


def set_cookie_has_domain(value: str) -> bool:
    for attr in value.split(";")[1:]:
        if attr.split("=", 1)[0].strip().lower() == "domain":
            return True
    return False


def safe_next(raw_path: bytes, query: bytes) -> str | None:
    try:
        v = raw_path.decode("ascii") + (("?" + query.decode("ascii")) if query else "")
    except UnicodeDecodeError:
        return None
    if not _NEXT_RE.fullmatch(v) or v.startswith("//") or "/../" in v or "\\" in v:
        return None
    return v


def request_headers(raw: list[tuple[bytes, bytes]], *, sse: bool) -> tuple[list[tuple[str, str]], str | None]:
    """Header gửi upstream (Host giữ riêng) + Cookie đã lọc. Bỏ hop-by-hop (cả tên khai trong `Connection`), `X-Forwarded-*`."""
    hdrs = [(k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in raw]
    conn_tokens = {t.strip().lower() for k, v in hdrs if k == "connection" for t in v.split(",")}
    out: list[tuple[str, str]] = []
    for k, v in hdrs:
        if k in HOP_BY_HOP or k in conn_tokens or k in DROP_REQUEST or k.startswith("x-forwarded-"):
            continue
        out.append((k, v))
    cookie = filter_cookies(v for k, v in hdrs if k == "cookie")
    if cookie:
        out.append(("cookie", cookie))
    enc = [v for k, v in hdrs if k == "accept-encoding"]
    out.append(("accept-encoding", "identity" if sse or not enc else ", ".join(enc)))
    out.append(("x-forwarded-proto", "https"))
    return out, cookie


def response_headers(items: Iterable[tuple[str, str]], *, sse: bool) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    items = list(items)
    conn_tokens = {t.strip().lower() for k, v in items if k.lower() == "connection" for t in v.split(",")}
    for k, v in items:
        lk = k.lower()
        if lk in HOP_BY_HOP or lk in conn_tokens or lk in DROP_RESPONSE:
            continue
        if lk == "set-cookie" and set_cookie_has_domain(v):
            continue
        out.append((lk.encode("latin-1"), v.encode("latin-1", "replace")))
    if sse:
        out.append((b"x-accel-buffering", b"no"))
    out.extend((k.encode(), v.encode()) for k, v in SECURITY_HEADERS)
    return out


def _header(scope: Scope, name: bytes) -> list[bytes]:
    return [v for k, v in scope.get("headers") or [] if k.lower() == name]


# ============================================================================ ASGI
class Router:
    """App ASGI. `lookup(studio_id) -> (state, web_port) | None`; `hints` có `mark_stale(id)`/`clear(id)` (hoặc None)."""

    def __init__(self, cfg: Any, lookup: Callable[[str], tuple[str, int | None] | None], *, hints: Any = None,
                 max_conns_per_studio: int = DEFAULT_MAX_CONNS, max_body_mb: int = DEFAULT_MAX_BODY_MB, read_timeout_s: float = 300.0,
                 connect_timeout_s: float = 5.0, upstream_host: str = "127.0.0.1", transport: Any = None) -> None:
        self.cfg = cfg
        self.suffix = cfg.studio_suffix
        self.portal_origin = cfg.portal_origin
        self.port_range = tuple(cfg.port_range)
        self.lookup = lookup
        self.hints = hints
        self.max_conns = max(1, int(max_conns_per_studio))
        self.max_body = max(0, int(max_body_mb)) * 1024 * 1024
        self.read_timeout_s = read_timeout_s
        self.connect_timeout_s = connect_timeout_s
        self.upstream_host = upstream_host
        self.inflight: dict[str, int] = {}
        kw: dict[str, Any] = {"transport": transport} if transport is not None else {}
        self.client = _httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=None,
                                         limits=_httpx.Limits(max_connections=None, max_keepalive_connections=64), **kw)

    async def aclose(self) -> None:
        await self.client.aclose()

    # ---------------------------------------------------------------- phản hồi cố định
    @staticmethod
    def _sec() -> list[tuple[bytes, bytes]]:
        return [(k.encode(), v.encode()) for k, v in SECURITY_HEADERS]

    async def _simple(self, send: Send, status: int, body: bytes, *, extra: list[tuple[bytes, bytes]] = (),  # type: ignore[assignment]
                      ctype: bytes = b"text/html; charset=utf-8") -> None:
        headers = [(b"content-type", ctype), (b"content-length", str(len(body)).encode()), (b"cache-control", b"no-store"),
                   (b"content-security-policy", b"default-src 'none'; style-src 'unsafe-inline'"), *extra, *self._sec()]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def not_found(self, send: Send) -> None:
        await self._simple(send, 404, NOT_FOUND_BODY)

    def _portal_link(self, sid: str, nxt: str | None = None) -> str:
        url = f"{self.portal_origin}/s/{sid}"
        return url + ("?next=" + quote(nxt, safe="/") if nxt else "")

    async def bad_gateway(self, send: Send, sid: str, status: int = 502) -> None:
        link = self._portal_link(sid)
        body = ("<!doctype html><html lang=\"vi\"><meta charset=\"utf-8\"><title>Studio chưa sẵn sàng</title>"
                f"<p>Studio đang khởi động lại hoặc tạm không trả lời.</p><p><a href=\"{link}\">Quay lại cổng đăng nhập</a></p></html>\n")
        await self._simple(send, status, body.encode("utf-8"))

    # ---------------------------------------------------------------- vào
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope.get("type")
        if kind == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await self.aclose()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if kind != "http":
            return
        t0 = time.monotonic()
        status, nbytes, sid = await self._handle(scope, receive, send)
        if sid:
            log.info("router %s %s %s %dB %dms", sid, scope.get("method"), status, nbytes, int((time.monotonic() - t0) * 1000))

    async def _handle(self, scope: Scope, receive: Receive, send: Send) -> tuple[int, int, str | None]:
        hosts = _header(scope, b"host")
        host = hosts[0].decode("latin-1") if len(hosts) == 1 else None
        sid = studio_of_host(host, self.suffix)
        raw_path = scope.get("raw_path") or scope.get("path", "").encode("utf-8", "replace")
        if sid is None or not path_ok(raw_path):
            await self.not_found(send)
            return 404, 0, None
        if _header(scope, b"service-worker"):
            await self._simple(send, 403, "Studio không cho đăng ký service worker.\n".encode(), ctype=b"text/plain; charset=utf-8")
            return 403, 0, sid
        try:
            info = await asyncio.to_thread(self.lookup, sid)
        except Exception:  # fail-closed: lỗi tra cứu bất ngờ → 404 đồng nhất (không lộ chi tiết)
            log.warning("tra Studio lỗi", exc_info=True)
            info = None
        if info is None or info[0] not in ROUTABLE:
            await self.not_found(send)
            return 404, 0, None
        state, port = info
        if state in ("sleeping", "provisioning"):
            nxt = safe_next(raw_path, scope.get("query_string") or b"") if scope.get("method") in ("GET", "HEAD") else None
            await self._simple(send, 303, b"", extra=[(b"location", self._portal_link(sid, nxt).encode("ascii"))])
            return 303, 0, sid
        if not port or not (self.port_range[0] <= port <= self.port_range[1]):
            log.warning("Studio %s ready nhưng cổng web không hợp lệ", sid)
            await self.bad_gateway(send, sid)
            return 502, 0, sid
        if self.inflight.get(sid, 0) >= self.max_conns:
            await self._simple(send, 503, "Studio đang có quá nhiều kết nối — thử lại sau.\n".encode(), ctype=b"text/plain; charset=utf-8",
                               extra=[(b"retry-after", b"5")])
            return 503, 0, sid
        self.inflight[sid] = self.inflight.get(sid, 0) + 1
        try:
            st, n = await self._proxy(scope, receive, send, sid, port, raw_path)
        finally:
            left = self.inflight.get(sid, 1) - 1
            if left > 0:
                self.inflight[sid] = left
            else:
                self.inflight.pop(sid, None)
        return st, n, sid

    # ---------------------------------------------------------------- proxy
    async def _proxy(self, scope: Scope, receive: Receive, send: Send, sid: str, port: int, raw_path: bytes) -> tuple[int, int]:
        raw = list(scope.get("headers") or [])
        accept = b",".join(_header(scope, b"accept")).lower()
        sse = b"text/event-stream" in accept
        hdrs, _cookie = request_headers(raw, sse=sse)
        host = _header(scope, b"host")[0].decode("latin-1")
        cl = _header(scope, b"content-length")
        chunked = any(b"chunked" in v.lower() for v in _header(scope, b"transfer-encoding"))
        length: int | None = None
        if cl:
            try:
                length = int(cl[0])
            except ValueError:
                await self.not_found(send)
                return 404, 0
            if length > self.max_body:
                await self._simple(send, 413, "Tệp quá lớn.\n".encode(), ctype=b"text/plain; charset=utf-8")
                return 413, 0
        has_body = bool(length) or chunked
        body_done = asyncio.Event()
        if not has_body:
            body_done.set()
        state = {"total": 0, "gone": False, "too_large": False}

        async def body() -> Any:
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    state["gone"] = True
                    raise _ClientGone()
                chunk = msg.get("body", b"")
                state["total"] += len(chunk)
                if state["total"] > self.max_body:
                    state["too_large"] = True
                    raise _BodyTooLarge()
                if chunk:
                    yield chunk
                if not msg.get("more_body", False):
                    body_done.set()
                    return

        if length is not None:
            hdrs.append(("content-length", str(length)))
        hdrs.append(("host", host))
        query = scope.get("query_string") or b""
        url = f"http://{self.upstream_host}:{port}{raw_path.decode('ascii')}" + (("?" + query.decode("latin-1")) if query else "")
        timeout = _httpx.Timeout(connect=self.connect_timeout_s, read=None if sse else self.read_timeout_s, write=60.0, pool=5.0)
        req = self.client.build_request(scope["method"], url, headers=hdrs, content=body() if has_body else None, timeout=timeout)
        keep = {k for k, _v in hdrs} | {"content-length", "transfer-encoding", "host"}
        for k in list(req.headers.keys()):
            if k.lower() not in keep:
                del req.headers[k]  # bỏ header mặc định của httpx (User-Agent, Accept…) — upstream thấy đúng header của trình duyệt
        try:
            resp = await self.client.send(req, stream=True)
        except _httpx.ConnectError:
            if self.hints is not None:
                await asyncio.to_thread(self.hints.mark_stale, sid)
            await self.bad_gateway(send, sid)
            return 502, 0
        except (_httpx.TimeoutException,) as e:
            log.info("upstream %s quá giờ: %s", sid, e.__class__.__name__)
            await self.bad_gateway(send, sid, 504)
            return 504, 0
        except (_ClientGone, _BodyTooLarge, _httpx.HTTPError) as e:
            if state["gone"] or isinstance(e, _ClientGone):
                return 499, 0
            if state["too_large"] or isinstance(e, _BodyTooLarge):
                await self._simple(send, 413, "Tệp quá lớn.\n".encode(), ctype=b"text/plain; charset=utf-8")
                return 413, 0
            log.info("upstream %s lỗi: %s", sid, e.__class__.__name__)
            await self.bad_gateway(send, sid)
            return 502, 0
        if self.hints is not None:
            self.hints.clear(sid)
        resp_sse = "text/event-stream" in (resp.headers.get("content-type") or "").lower()
        sent = {"n": 0, "started": False}

        async def pump() -> None:
            try:
                await send({"type": "http.response.start", "status": resp.status_code,
                            "headers": response_headers(resp.headers.multi_items(), sse=resp_sse)})
                sent["started"] = True
                async for chunk in resp.aiter_raw():
                    if chunk:
                        sent["n"] += len(chunk)
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await send({"type": "http.response.body", "body": b""})
            finally:
                await resp.aclose()

        async def watch() -> None:
            await body_done.wait()
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    return

        pt = asyncio.ensure_future(pump())
        wt = asyncio.ensure_future(watch())
        try:
            done, _ = await asyncio.wait({pt, wt}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not pt.done():
                pt.cancel()  # client đã ngắt → huỷ pump → `resp.aclose()` đóng kết nối upstream
            wt.cancel()
            for t in (pt, wt):
                try:
                    await t
                except asyncio.CancelledError:
                    pass
                except (_httpx.HTTPError, OSError) as e:
                    log.info("stream %s dừng: %s", sid, e.__class__.__name__)
        if pt not in done or pt.cancelled():
            return 499, sent["n"]
        return resp.status_code, sent["n"]


# ============================================================================ chạy
def build(cfg: Any, paths: Any, **kw: Any) -> tuple[Router, PortalLookup, Any]:
    from .router_db import RouterHints

    lookup = PortalLookup(paths.db)
    hints = RouterHints(paths.router_db)
    return Router(cfg, lookup.get, hints=hints, **kw), lookup, hints


def serve(cfg: Any, paths: Any, *, host: str = "127.0.0.1", port: int | None = None, **kw: Any) -> int:  # pragma: no cover — tiến trình thật
    import uvicorn

    app, lookup, hints = build(cfg, paths, **kw)
    try:
        uvicorn.run(app, host=host, port=port or cfg.router_port, log_level="warning", proxy_headers=False, server_header=False,
                    access_log=False, date_header=False, timeout_keep_alive=75, h11_max_incomplete_event_size=64 * 1024)
    finally:
        lookup.close()
        hints.close()
    return 0
