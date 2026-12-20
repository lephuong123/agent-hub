"""Ứng dụng Starlette của `cfharness web` — client thuần của daemon (RPC qua Unix socket, như TUI).

Luồng hằng ngày: Tổng quan (agent nào đang làm gì, chờ duyệt gì) → bấm vào run xem live (SSE) → duyệt / chỉ đạo (steer) /
dừng → tạo agent từ template + gán MCP bằng checkbox → giao việc bằng form → xem kết quả & chi phí.

Thao tác ghi = form POST `/do/<action>` (bảng `ACTIONS`) hoặc form riêng (tạo/sửa agent): kiểm CSRF + Origin, thao tác
nhạy cảm cần `confirm=yes` (JS hiện hộp xác nhận; không có JS → trang xác nhận phía server). Mọi lời gọi ghi gửi
`_audit.channel=web` (approval: `channel=web`) → `audit_log` kênh `web`.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import mimetypes
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from markupsafe import Markup
from starlette.applications import Starlette
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request, cookie_parser
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.middleware.gzip import GZipMiddleware
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from .. import auth as _auth
from ..errors import BLOCKED
from ..events import TERMINAL_RUN_EVENTS
from ..paths import HubPaths
from ..providers import AI_LABELS, agent_ai, ai_fields
from ..rpc import METHOD_NOT_FOUND, DaemonUnavailable, RpcError
from ..termsafe import one_line
from ..tui.client import AsyncHubClient, subscribe
from ..tui.model import STATUS_ORDER
from . import desktop as _desktop
from . import perf_pages as _perf_pages
from . import portal as _portal
from . import present as P
from . import settings_schema as _settings
from .public import LoginLimiter, client_ip, public_hosts
from .security import KEY_FIELD, KEY_HEADER, WEB_HOST, Session, WebAuth, allowed_hosts, cookie_name, is_loopback
from .devices import DeviceStore
from .totp import TotpStore

log = logging.getLogger("cfharness.web")
HERE = Path(__file__).parent
HTMX = "htmx-2.0.4.min.js"
HEARTBEAT_S = 15.0
CHANNEL = "web"
MODELS = ("sonnet", "opus", "haiku", "fable")
RUNTIME_CHOICES = (("claude", "claude (mặc định)"), ("codex", "codex — gói ChatGPT"), ("grok", "grok — Grok Build"),
                   ("gemini", "gemini — Gemini CLI (Google Business)"))
# plan-local-models PR6: provider model của runtime claude + chính sách dữ liệu (agents.provider / agents.data_policy — chỉ người đặt)
PROVIDER_CHOICES = (("cloud", "cloud — Claude"), ("ollama", "ollama — model local"))
DATA_POLICY_CHOICES = (("local_only", "local_only — chỉ chạy trên máy"),)
DATA_POLICY_LOWER_TEXT = ("Gỡ nhãn local_only của agent {aid}: run MỚI của agent có thể chạy trên Claude cloud (và tự fallback sang cloud khi "
                          "model local hỏng). Session/run cũ vẫn giữ nhãn local_only (không bao giờ resume trên cloud); memory/skill/graph có nhãn không vào prompt "
                          "cloud cho tới khi bạn giải mật từng mục hoặc đặt lại tri thức agent (`cfharness privacy declassify|reset-knowledge`).")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
PERMISSION_MODES = ("default", "acceptEdits", "plan", "auto", "dontAsk", "manual")
BROWSERS = ("none", "playwright", "auto", "chrome")  # tool_policy.browser (Claude in Chrome — browser.py)
# Slack có HAI wizard ở Cài đặt, mỗi người một app riêng (không chia sẻ token):
# - Một chiều (`SLACK_MANIFEST`): manifest điền sẵn → Create + Install rồi dán Incoming Webhook URL → chỉ nhận thông báo.
# - Hai chiều (`SLACK_MANIFEST_2WAY`, web/slack_pages.py): Socket Mode — bot tự mở WebSocket RA Slack nên hub vẫn chỉ nghe loopback;
#   duyệt bằng nút, lệnh `/cfh`, nhắn điều phối viên trong DM. Dán bot token `xoxb-` + app token `xapp-` → RPC `slack.setup`.
SLACK_WEBHOOK_SECRET = "SLACK_WEBHOOK_URL"
SLACK_WEBHOOK_PREFIX = "https://hooks.slack.com/services/"
SLACK_MANIFEST: dict[str, Any] = {
    "display_information": {"name": "cfharness", "description": "Thông báo từ cfharness: chờ duyệt, guard chặn, run lỗi, digest hằng ngày",
                            "background_color": "#1f2937"},
    "features": {"bot_user": {"display_name": "cfharness", "always_online": False}},
    "oauth_config": {"scopes": {"bot": ["incoming-webhook", "chat:write"]}},
    "settings": {"org_deploy_enabled": False, "socket_mode_enabled": False, "token_rotation_enabled": False},
}
SLACK_CREATE_URL = "https://api.slack.com/apps?new_app=1&manifest_json=" + quote(json.dumps(SLACK_MANIFEST, ensure_ascii=False, separators=(",", ":")), safe="")
# Manifest app 2 chiều (docs/plan/slack-2way.md). Lệnh slash lấy từ `notify.slack.slash_command` lúc dựng URL (`slack_2way_create_url`).
# `app_mention` + `app_mentions:read`: tag bot trong kênh giao việc — chỉ có tác dụng khi bật `allow_channels` và người trong allowlist.
# P8: `message.channels`/`message.groups` + `channels:history`/`groups:history` để nói tiếp trong thread KHÔNG cần tag lại (như Claude
# Tag) và đọc ngữ cảnh thread (`conversations.replies`, chỉ khi `thread_context`). Đánh đổi: Slack giờ gửi MỌI tin của kênh có bot về
# daemon — bot bỏ ngay (không trả lời, không tải tệp, không log/audit nội dung) mọi tin không phải trả lời trong thread bot đang tham gia
# từ người trong allowlist (chat/slack/bot.py `_on_channel_message`). Bot chỉ thấy kênh nó được mời vào.
SLACK_SLASH_DEFAULT = "/cfh"
SLACK_MANIFEST_2WAY: dict[str, Any] = {
    "display_information": {"name": "cfharness", "description": "cfharness 2 chiều: duyệt bằng nút, lệnh /cfh, nhắn điều phối viên trong DM",
                            "background_color": "#1f2937"},
    "features": {"bot_user": {"display_name": "cfharness", "always_online": True},
                 "app_home": {"messages_tab_enabled": True, "messages_tab_read_only_enabled": False},
                 "slash_commands": [{"command": SLACK_SLASH_DEFAULT, "description": "Điều khiển cfharness",
                                     "usage_hint": "canban | giaoviec <agent> <yêu cầu> | help"}]},
    "oauth_config": {"scopes": {"bot": ["chat:write", "im:history", "im:read", "im:write", "commands", "users:read", "files:read", "files:write",
                                          "app_mentions:read", "channels:history", "groups:history",
                                          "reactions:write"]}},
    "settings": {"socket_mode_enabled": True, "interactivity": {"is_enabled": True},
                 "event_subscriptions": {"bot_events": ["message.im", "app_mention", "message.channels", "message.groups"]},
                 "org_deploy_enabled": False, "token_rotation_enabled": False},
}
_SLASH_RE = re.compile(r"^/[a-z0-9][a-z0-9_\-]{0,30}$")


def slack_slash(v: Any) -> str:
    """Tên lệnh slash hợp lệ cho manifest (Slack: chữ thường, ≤ 32 ký tự kể cả `/`); sai dạng → `/cfh`."""
    s = str(v or "").strip().lower()
    return s if _SLASH_RE.match(s) else SLACK_SLASH_DEFAULT


def slack_2way_manifest(slash: Any = None) -> dict[str, Any]:
    m = json.loads(json.dumps(SLACK_MANIFEST_2WAY))  # bản sao sâu — không sửa hằng số
    m["features"]["slash_commands"][0]["command"] = slack_slash(slash)
    return m


def slack_2way_create_url(slash: Any = None) -> str:
    return "https://api.slack.com/apps?new_app=1&manifest_json=" + quote(json.dumps(slack_2way_manifest(slash), ensure_ascii=False, separators=(",", ":")), safe="")
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; font-src 'self'; "
       "frame-ancestors 'none'; form-action 'self'; base-uri 'none'; object-src 'none'")
SECURITY_HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),  # no-referrer làm Chrome gửi `Origin: null` cho form POST
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"cross-origin-resource-policy", b"same-origin"),
    (b"permissions-policy", b"camera=(), microphone=(self), geolocation=()"),  # micro: chỉ cùng origin — nhập bằng giọng nói (static/voice.js)
]


# ============================================================================ trạng thái + middleware
@dataclass
class WebState:
    paths: HubPaths
    auth: WebAuth
    host: str
    port: int
    client: AsyncHubClient
    templates: Jinja2Templates
    name: str = WEB_HOST  # host công khai (Host header + cookie host-only) — khác bind host (WT-1)
    # web public qua tunnel TLS (web/public.py, docs/dev-notes/web-public.md): `https://host[:port]` đã chuẩn hoá, hoặc None
    public_origin: str | None = None
    ip_header: str = "x-forwarded-for"
    limiter: LoginLimiter = field(default_factory=LoginLimiter)
    totp: TotpStore | None = None
    devices: DeviceStore | None = None  # "Tin cậy thiết bị này" (web/devices.py) — chỉ dùng trên host public https
    _dev_rejects: dict[str, float] = field(default_factory=dict)  # giới hạn ghi audit `web.device_rejected` theo IP
    # directory hub (C5, web/desktop.py): giới hạn lần sai token + trần lần trả danh mục — chỉ RAM
    dir_limiter: Any = field(default_factory=lambda: _desktop.directory_limiter())
    dir_window: Any = field(default_factory=lambda: _desktop.SuccessWindow())
    perf: _perf_pages.WebPerf = field(default_factory=_perf_pages.WebPerf)  # đo hiệu năng (perf.py, web/perf_pages.py) — chỉ RAM
    badge_gen: int = 0  # thế hệ cache số trên menu (`nav_badge`): POST của người tăng → mọi phiên hỏi lại daemon
    # plan-studio-portal S2: `web.login_mode=portal` (web/portal.py) — None = chế độ local (hành vi cũ, không đổi gì)
    portal: _portal.PortalWeb | None = None

    @property
    def public_hosts(self) -> set[str]:
        return public_hosts(self.public_origin)

    @property
    def dev_cookie(self) -> str:
        """`__Host-` = trình duyệt chỉ nhận khi Secure + Path=/ + không Domain (không bị subdomain/http ghi đè)."""
        return f"__Host-{self.cookie}_dev"

    def devices_on(self, host: str, *, need_totp: bool = True) -> bool:
        """Thiết bị tin cậy CHỈ trên host public https (không bao giờ trên cfharness.localhost — cookie không tách cổng, WT-1);
        public_origin có cổng ≠ 443 (nhiều hub cùng host) → tắt trừ khi người bật `web.trusted_devices.allow_port`."""
        d = self.devices
        if self.portal is not None:  # chế độ portal: không còn thiết bị tin cậy (đăng nhập ở cổng)
            return False
        if d is None or not d.cfg["enabled"] or not self.is_public(host) or (need_totp and not (self.totp and self.totp.enrolled())):
            return False
        port = urlsplit(self.public_origin or "").port
        return port in (None, 443) or bool(d.cfg["allow_port"])

    @property
    def cookie(self) -> str:
        return cookie_name(self.paths.home)

    @property
    def hosts(self) -> set[str]:
        return allowed_hosts(self.name, self.port) | self.public_hosts

    def is_public(self, host: str) -> bool:
        return bool(self.public_origin) and host.lower() in self.public_hosts

    @property
    def base_url(self) -> str:
        n = f"[{self.name}]" if ":" in self.name and not self.name.startswith("[") else self.name
        return f"http://{n}:{self.port}"

    @property
    def origins(self) -> set[str]:
        out = {f"http://{h}" for h in allowed_hosts(self.name, self.port)}
        if self.public_origin:
            out |= {self.public_origin} | {f"https://{h}" for h in self.public_hosts}
        return out


# ES module `.mjs` (static/vendor — island Điều phối): Windows thường đăng ký `.mjs` là text/plain → trình duyệt từ chối module (MIME chặt +
# nosniff). Ghi đè bảng MIME của tiến trình trước khi StaticFiles đoán kiểu.
mimetypes.add_type("text/javascript", ".mjs")
STATIC_IMMUTABLE = b"public, max-age=31536000, immutable"  # tệp tĩnh có phiên bản trong URL (`static_url`)
GZIP_MIN = 1024  # byte — response nhỏ hơn không nén (SSE `text/event-stream` không bao giờ nén: GZipMiddleware tự loại trừ)


class GzipMiddleware:
    """Nén gzip response (HTML/JS/CSS/JSON) — trừ luồng SSE (`/sse/`, mọi bản starlette: bản cũ chưa tự loại `text/event-stream`) và
    tải gói hub (đã nén, rất lớn). ASGI thuần, đặt TRONG Guard (header bảo mật/Cache-Control vẫn được gắn)."""

    SKIP = ("/sse/", "/hub-transfer")

    def __init__(self, app: Any) -> None:
        self.app = app
        self.gz = GZipMiddleware(app, minimum_size=GZIP_MIN)

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and not str(scope.get("path") or "").startswith(self.SKIP):
            await self.gz(scope, receive, send)
        else:
            await self.app(scope, receive, send)


class GuardMiddleware:
    """ASGI thuần (không đệm response → SSE chạy được): kiểm Host, gắn phiên, chặn khi chưa đăng nhập, thêm header bảo mật."""

    # well-known: app desktop nhận diện hub (chỉ {kind, schema, app_api})
    # /mcp/oauth/callback: OAuth MCP dùng chung qua link public — cookie Strict không theo chuyển hướng khác site; `state` là lớp bảo vệ,
    # route tự từ chối host không phải public (web/mcp_pages.oauth_callback)
    # directory: công khai nhưng có token (C5, hub admin — web/desktop.directory: sai → 404, giới hạn tốc độ)
    PUBLIC = ("/login", "/enroll", "/favicon.ico", "/.well-known/cfharness.json",
              "/.well-known/cfharness-directory", "/mcp/oauth/callback")
    # JSON do trang gọi bằng fetch (polling): chưa đăng nhập → 401 (không chuyển hướng), không gia hạn phiên — như /sse/, /partials/
    # `/app/` = API cho app desktop (web/desktop.py: /app/badge) — 401 dạng JSON
    # `/api/manager/` = hợp đồng v2 trang Điều phối (manager_feed.py) — island đọc JSON, hết phiên → 401 rồi tự tải lại trang
    API = ("/office/state", "/office/approval/", "/office/question/", "/office/chat", "/office/do/", "/app/", "/api/manager/")  # tiền tố

    def __init__(self, app: Any, state: WebState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        path = scope.get("path") or "/"
        host = headers.get("host", "").lower()
        hsts = self.state.is_public(host)  # web public chỉ https (tunnel TLS) → trình duyệt luôn dùng https cho host này
        versioned = path.startswith("/static/") and b"v=" in (scope.get("query_string") or b"")

        async def send_headers(msg: dict) -> None:
            if msg["type"] == "http.response.start":
                h = list(msg.get("headers") or [])
                names = {k.lower() for k, _ in h}
                h += [(k, v) for k, v in SECURITY_HEADERS if k not in names]
                if hsts and b"strict-transport-security" not in names:
                    h.append((b"strict-transport-security", b"max-age=31536000"))
                if b"cache-control" not in names:
                    # tĩnh có `?v=<mtime>` (static_url): đổi tệp là đổi URL → cache vĩnh viễn, không hỏi lại. Tĩnh không phiên bản: luôn
                    # hỏi lại server (ETag → 304) để bản cập nhật có hiệu lực ngay. Còn lại: không lưu.
                    if path.startswith("/static/"):
                        h.append((b"cache-control", STATIC_IMMUTABLE if versioned else b"no-cache"))
                    else:
                        h.append((b"cache-control", b"no-store"))
                msg = {**msg, "headers": h}
            await send(msg)

        if host not in self.state.hosts:
            hn, _, hp = host.rpartition(":")
            if scope.get("method") == "GET" and hp == str(self.state.port) and is_loopback(hn):
                # 127.0.0.1/localhost:port → chuyển sang host riêng (không bao giờ đặt cookie trên 127.0.0.1 — WT-1)
                qs = scope.get("query_string") or b""
                loc = self.state.base_url + path + (("?" + qs.decode("latin-1")) if qs else "")
                await RedirectResponse(loc, status_code=303)(scope, receive, send_headers)
                return
            # chống DNS rebinding: chỉ phục vụ đúng Host đã định
            await PlainTextResponse(f"Host không hợp lệ — mở {self.state.base_url}/", status_code=421)(scope, receive, send_headers)
            return
        if "cfharnessdesktop/" in headers.get("user-agent", "").lower():
            _desktop.note_app_ua(headers.get("user-agent", ""))  # C7: chỉ ghi log, không đổi giao diện
        sid = cookie_parser(headers.get("cookie", "")).get(self.state.cookie)
        # polling/SSE không gia hạn phiên — chỉ thao tác của người (trang, POST) mới gia hạn
        poll = path.startswith(("/sse/", "/partials/")) or path.startswith(self.API) or path == _perf_pages.BEACON_PATH  # beacon không gia hạn
        # GET JSON của cảnh 3D không gia hạn; POST /office/do (thao tác của người) thì có
        sess = self.state.auth.get(sid, touch=not poll or (path.startswith(self.API) and scope.get("method") != "GET"))
        scope.setdefault("state", {})["session"] = sess
        public = path in self.PUBLIC or path.startswith("/static/") or (self.state.portal is not None and path == _portal.LOGIN_PATH)
        if sess is None and not public:
            if scope.get("method") == "GET" and not poll and "hx-request" not in headers:
                if self.state.portal is not None and self.state.is_public(host):  # chế độ portal: host public chỉ vào qua cổng
                    qs = (scope.get("query_string") or b"").decode("latin-1")
                    resp: Response = RedirectResponse(_portal.portal_url(self.state, path + (f"?{qs}" if qs else "")), status_code=303)
                else:
                    resp = RedirectResponse("/login", status_code=303)
            elif path.startswith("/app/"):
                resp = JSONResponse({"error": "unauthenticated"}, status_code=401)
            else:
                resp = PlainTextResponse("Chưa đăng nhập — mở /login (mã TOTP) hoặc chạy `cfharness web --open` trên máy chạy hub.", status_code=401)
            await resp(scope, receive, send_headers)
            return
        tok = WEB_CLIENT.set(web_client_meta(self.state, scope, headers, host, sid if sess is not None else None, sess))
        # thao tác của người (POST…) có thể đổi số duyệt/câu hỏi/ESTOP → bỏ cache số trên menu, trước VÀ sau khi xử lý (trang GET chạy
        # song song lúc POST đang xử lý không giữ số cũ). Beacon hiệu năng không đổi gì.
        mutating = scope.get("method") not in ("GET", "HEAD", "OPTIONS") and path != _perf_pages.BEACON_PATH
        if mutating:
            invalidate_nav_badge(self.state)
        try:
            await self.app(scope, receive, send_headers)
        finally:
            WEB_CLIENT.reset(tok)
            if mutating:
                invalidate_nav_badge(self.state)


# L3 (plan-logging.md A2): metadata client của yêu cầu đang xử lý → `params._client` của mọi RPC (AsyncHubClient cred="web"). CHỈ băm
# (8 hex sha256 của device_id / sid — không bao giờ sid, khoá phiên, token thô) + ip CHỈ khi yêu cầu đến qua public_origin.
WEB_CLIENT: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar("cfharness_web_client", default=None)


def web_client_meta(state: "WebState", scope: dict, headers: dict[str, str], host: str, sid: str | None, sess: Any) -> dict[str, str] | None:
    import hashlib

    out: dict[str, str] = {}
    dev = getattr(sess, "device_id", "") if sess is not None else ""
    if dev:
        out["session_ref"] = "dev_" + hashlib.sha256(str(dev).encode()).hexdigest()[:8]
    elif sid:
        out["session_ref"] = "sess_" + hashlib.sha256(str(sid).encode()).hexdigest()[:8]
    if sess is not None and getattr(sess, "portal", None):
        out.update(_portal.client_meta(sess))  # audit principal portal:<realm>:<account_id> (daemon chỉ nhận với token web)
    if state.is_public(host):
        ip = client_ip(scope, headers, public=True, header=state.ip_header)
        if ip and ip != "?":
            out["ip"] = ip
    return out or None


def with_wait(rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """approval.list không tính thời gian đã chờ (chỉ tui.snapshot có) → tính từ opened_at."""
    import time as _t

    out = []
    for a in rows or []:
        if a.get("wait_s") is None:
            t0 = P.parse_ts(a.get("opened_at"))
            a["wait_s"] = round(_t.time() - t0, 1) if t0 else None
        out.append(a)
    return out


def ws(request: Request) -> WebState:
    return request.app.state.web


def session_of(request: Request) -> Session | None:
    return request.scope.get("state", {}).get("session")


_NEXT_RE = re.compile(r"^/(?![/\\])[A-Za-z0-9/_\-.~?=&%#+,:]*$")


def safe_next(v: Any, default: str = "/") -> str:
    """Chỉ đường dẫn nội bộ: bắt đầu `/`, không `//`, `/\\`, không ký tự điều khiển/khoảng trắng (WT-7)."""
    s = str(v or "")
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in s) or not _NEXT_RE.match(s):
        return default
    return s


async def post_guard(request: Request, *, need_key: bool = True) -> tuple[Session, FormData]:
    """CSRF + cùng nguồn + bí mật phiên NGOÀI cookie (WT-1) cho mọi POST đã đăng nhập.

    `k` (form) / `X-Ahub-Key` (header) = `Session.key`: chỉ trao cho trình duyệt MỘT lần qua fragment `#k=` lúc đăng nhập, JS giữ trong
    localStorage của origin web và gắn vào mọi form POST. HTML không bao giờ chứa nó → kẻ có cookie (vd dev server ở cổng khác cùng
    host nhận cookie) đọc HTML lấy CSRF vẫn không POST được."""
    sess = session_of(request)
    if sess is None:
        raise HTTPException(401, "Chưa đăng nhập")
    origin_guard(request)
    form = await request.form()
    if not WebAuth.csrf_ok(sess, form.get("csrf") or request.headers.get("x-csrf-token")):
        raise HTTPException(403, "Token CSRF sai hoặc thiếu — tải lại trang rồi thử lại")
    if need_key and not WebAuth.key_ok(sess, form.get(KEY_FIELD) or request.headers.get(KEY_HEADER)):
        raise HTTPException(403, "Trình duyệt này thiếu khoá phiên (cần JavaScript; hoặc phiên mở ở tab/trình duyệt khác) — "
                                 "chạy `cfharness web --open` để đăng nhập lại")
    return sess, form


def origin_guard(request: Request) -> None:
    """Cùng nguồn (Origin / Referer / Sec-Fetch-Site) — phần không đọc thân của `post_guard`; dùng riêng cho POST thân thô (tải gói lên)."""
    st = ws(request)
    origin = request.headers.get("origin")
    if origin and origin not in st.origins:
        raise HTTPException(403, "Origin không hợp lệ")
    if not origin:
        ref = request.headers.get("referer")
        if ref and urlsplit(ref).netloc.lower() not in st.hosts:
            raise HTTPException(403, "Referer không hợp lệ")
    sfs = request.headers.get("sec-fetch-site")
    if sfs and sfs not in ("same-origin", "none"):
        raise HTTPException(403, "Yêu cầu khác nguồn bị từ chối")


# ============================================================================ RPC
_UNAUDITED_HUMAN = None


def _needs_extra_audit(method: str) -> bool:
    """Method chỉ-người mà daemon KHÔNG tự ghi audit theo `_audit` (approval.* tự ghi theo `channel`). Lượt đọc nhạy cảm
    (`SENSITIVE_READS`, L3) daemon tự ghi `read:<method>` → không ghi thêm ở đây (tránh dòng đôi)."""
    global _UNAUDITED_HUMAN
    if _UNAUDITED_HUMAN is None:
        from ..mcp_server.rpc import SENSITIVE_READS

        _UNAUDITED_HUMAN = frozenset(m for m in _auth.HUMAN_ONLY - _auth.all_mutating() - SENSITIVE_READS
                                     if not m.startswith("approval.") and m != "agent.purge")
    return method in _UNAUDITED_HUMAN


async def rpc(request: Request, method: str, params: dict[str, Any] | None = None, *, audit: bool = False,
              timeout: float | None = None) -> Any:
    st = ws(request)
    res = await st.client.call(method, params or {}, audit=audit, timeout=timeout)
    if audit and _needs_extra_audit(method):
        try:
            await st.client.call("audit.record", {"kind": method, "actor": "user", "channel": CHANNEL, "summary": method,
                                                  "target": str((params or {}).get("id") or (params or {}).get("name") or "")})
        except Exception:  # pragma: no cover
            log.exception("không ghi được audit web cho %s", method)
    return res


async def gather_ordered(*aws: Awaitable[Any]) -> list[Any]:
    """Chạy các lời gọi ĐỘC LẬP đồng thời (asyncio.gather) nhưng giữ ngữ nghĩa lỗi của bản tuần tự: chờ TẤT CẢ xong rồi ném lỗi của
    lời gọi đầu tiên (theo thứ tự đối số) bị lỗi — không phải lỗi nào tới trước. Mỗi task chép contextvar của request → `perf.CURRENT`
    (cùng một `ReqTiming`) và `WEB_CLIENT` vẫn đúng; `rpc;dur` trong Server-Timing khi đó là TỔNG thời gian các RPC (có thể > `app`)."""
    res = await asyncio.gather(*aws, return_exceptions=True)
    for r in res:
        if isinstance(r, BaseException):
            raise r
    return list(res)


def err_text(e: Exception) -> str:
    if isinstance(e, RpcError):
        msg = e.message
        fields = (e.data or {}).get("fields") if isinstance(e.data, dict) else None
        if fields:
            msg += " — " + "; ".join(f"{f.get('field')}: {f.get('error')}" for f in fields if isinstance(f, dict))
        if e.code == BLOCKED:
            msg = "Bị chặn: " + msg
        if e.code == METHOD_NOT_FOUND:  # web mới hơn daemon (vd daemon khởi động trước khi kéo code) — trang không tự sửa được
            msg += (" — daemon đang chạy bản cũ hơn web. Khởi động lại daemon (`cfharness daemon stop` rồi `cfharness daemon start`; "
                    "run đang chạy sẽ bị dừng) rồi tải lại trang.")
        return msg
    if isinstance(e, DaemonUnavailable):
        return "Daemon cfharness không chạy — chạy `cfharness daemon start` rồi tải lại trang."
    return str(e)


NAV_BADGE_TTL_S = 2.0  # chuyển tab liên tục không hỏi lại daemon; số đếm/ESTOP trễ tối đa 2 s (POST của người → làm mới ngay)
NAV_BADGE_KEY = "_nav_badge"


async def _nav_badge_core(request: Request) -> dict[str, Any]:
    """approval.list + estop.get + question.list + hub.frozen — 4 lời gọi độc lập, chạy đồng thời. Lỗi (RpcError/daemon dừng/OSError)
    của một trong ba cái đầu → `{"down": True}` như trước; `hub.frozen` thiếu (daemon cũ) → None."""

    async def _frozen() -> Any:
        try:  # chuyển nhà (hub_freeze.py): banner "đã chuyển sang máy khác" — daemon cũ chưa có method thì bỏ qua
            return ((await rpc(request, "hub.frozen")) or {}).get("migrated_to")
        except RpcError:
            return None

    try:
        pend, es, qs, migrated = await gather_ordered(rpc(request, "approval.list", {"limit": 500}), rpc(request, "estop.get"),
                                                      questions(request, "open"), _frozen())
    except (RpcError, DaemonUnavailable, OSError):
        return {"down": True}
    return {"approvals": len(pend or []), "waiting_human": sum(1 for a in pend or [] if a.get("status") == "waiting_human"),
            "need": P.need_count(pend, qs),  # = approvals + questions (định nghĩa chung với 3D `hub.need`, present.need_count)
            "estop": bool((es or {}).get("on")), "admin_estop": bool((es or {}).get("admin")), "questions": len(qs),
            "auth_block": bool((es or {}).get("auth_block")),  # plan-reply-ux D2: banner "Mất đăng nhập Claude" (base.html)
            "account_required": bool((es or {}).get("account_required")),  # chưa có tài khoản Claude → banner "Cần đăng nhập tài khoản"
            # F5: kênh mà cảnh báo an ninh không tới chat nào (chỉ tên kênh đã biết) → banner base.html
            "alerts_lost": [c for c in (es or {}).get("alerts_undeliverable") or [] if c in ("telegram", "slack")],
            "migrated_to": migrated}


async def nav_badge(request: Request, sess: Session) -> dict[str, Any]:
    """Số trên menu cho mọi trang. Cache NAV_BADGE_TTL_S theo PHIÊN (`Session.extra`, chỉ RAM — phiên khác không dùng chung) và theo
    `WebState.badge_gen` (mọi POST của người tăng → bỏ cache, xem GuardMiddleware). Không cache trạng thái "daemon dừng" (lên lại là
    thấy ngay). Mục admin/hộp việc chỉ hỏi khi daemon chạy (chúng tự cache 60 s / 30 s)."""
    st = ws(request)
    now = time.monotonic()
    hit = sess.extra.get(NAV_BADGE_KEY)
    if hit and hit[1] == st.badge_gen and now - hit[0] < NAV_BADGE_TTL_S:
        return dict(hit[2])
    gen = st.badge_gen
    badge = await _nav_badge_core(request)
    if badge.get("down"):
        sess.extra.pop(NAV_BADGE_KEY, None)
        return badge
    adm, inbox = await gather_ordered(_admin_pages.nav_badges(request), _inbox_pages.badge(request))
    badge.update(adm)
    badge.update(inbox)
    sess.extra[NAV_BADGE_KEY] = (now, gen, dict(badge))
    return badge


def invalidate_nav_badge(state: "WebState") -> None:
    state.badge_gen += 1


STUDIO_ME_KEY = "studio_me"
STUDIO_ME_TTL_S = 2.0


async def studio_me(request: Request, sess: Session | None) -> dict[str, Any] | None:
    """Vai trò Studio của phiên (plan-studio-portal S6) — CHỈ phiên tạo qua cổng; None = phiên thường (local: không đổi gì).
    Daemon tính vai trò hiệu lực (thấp hơn giữa phiên và sổ thành viên). Cache 2 s theo phiên + `badge_gen` như số trên menu."""
    if sess is None or not getattr(sess, "portal", None):
        return None
    st = ws(request)
    now = time.monotonic()
    hit = sess.extra.get(STUDIO_ME_KEY)
    if hit and hit[1] == st.badge_gen and now - hit[0] < STUDIO_ME_TTL_S:
        return dict(hit[2])
    try:
        me = await rpc(request, "studio.me")
    except (RpcError, DaemonUnavailable, OSError):
        me = {"portal": True, "role": "viewer", "caps": {"read": True}}  # fail-closed: không hỏi được daemon → chỉ hiện quyền xem
    if not isinstance(me, dict) or not me.get("caps"):
        me = {"portal": True, "role": "viewer", "caps": {"read": True}, **({} if not isinstance(me, dict) else {"members_url": me.get("members_url")})}
    sess.extra[STUDIO_ME_KEY] = (now, st.badge_gen, dict(me))
    return me


def _role_helpers(me: dict[str, Any] | None) -> dict[str, Any]:
    """`can(cap)` / `lock_reason(cap)` cho template — CÙNG bảng khả năng với daemon (studio/roles.py). Chỉ là UX: daemon mới chặn.
    Phiên thường (local) → mọi `can` True, không lý do khoá."""
    from ..studio.roles import lock_reason as _lr

    if not me:
        return {"studio_role": None, "can": lambda cap: True, "lock_reason": lambda cap: None, "act_lock": lambda name, fields=None: None}
    caps = me.get("caps") or {}
    role = me.get("role")

    def lock(cap: Any) -> str | None:
        return None if caps.get(str(cap)) else _lr(str(cap), role)

    def act_lock(name: str, fields: Any = None) -> str | None:
        """Lý do khoá nút `/do/<name>` — khả năng lấy từ CÙNG bảng `METHOD_CAPS` qua RPC của thao tác."""
        from ..studio.caps import cap_for

        a = ACTIONS.get(str(name))
        if a is None:
            return None
        f = fields if isinstance(fields, dict) else {}
        if a.method in ("estop.set", "team.estop"):
            cap: Any = "estop_off" if str(f.get("on")) in ("0", "false", "False") else "estop_on"
        elif name in ("approve_always", "approve_rule"):
            cap = "approve_destructive"
        else:
            cap = cap_for(a.method).value
        return lock(cap)

    return {"studio_role": me, "can": lambda cap: bool(caps.get(str(cap))), "lock_reason": lock, "act_lock": act_lock}


async def render(request: Request, name: str, ctx: dict[str, Any] | None = None, status: int = 200) -> Response:
    st = ws(request)
    sess = session_of(request)
    badge: dict[str, Any] = await nav_badge(request, sess) if sess is not None else {}
    me = await studio_me(request, sess)
    # chấm "có bản cập nhật" ở menu người dùng: chỉ đọc giá trị đã cache (manager.update_flag — nạp lười cùng thanh bên hội thoại)
    upd = getattr(st, "_upd_flag", None)
    base = {"csrf": sess.csrf if sess else "", "flashes": sess.pop_flashes() if sess else [], "badge": badge, "nav": "", "htmx": HTMX,
            "path": request.url.path, "update_available": bool(upd and upd[1]), **_role_helpers(me)}
    return st.templates.TemplateResponse(request, name, {**base, **(ctx or {})}, status_code=status)


def flash_redirect(request: Request, url: str, kind: str | None = None, text: str | None = None) -> RedirectResponse:
    sess = session_of(request)
    if sess is not None and kind and text:
        sess.flash(kind, text)
    return RedirectResponse(url, status_code=303)


# ============================================================================ đăng nhập
def _token_from(v: str) -> str:
    v = (v or "").strip()
    if "t=" in v:
        q = parse_qs(urlsplit(v).query or v.split("?", 1)[-1])
        v = (q.get("t") or [""])[0]
    return v


def _login_ok(request: Request, sess: Session, *, device: tuple[str, float] | None = None, target: str = "/manager") -> Response:
    """`device` = (token thiết bị, hạn tuyệt đối) → đặt cookie `__Host-…_dev`; fragment thêm `d=1` để app.js nhớ "trình duyệt này
    có thiết bị tin cậy" (tự đăng nhập lần sau — cookie HttpOnly nên JS không tự biết)."""
    import time as _t

    # khoá phiên đi trong FRAGMENT (không gửi lên server, không vào log/Referer); app.js lưu vào localStorage rồi xoá khỏi URL
    resp = RedirectResponse(f"{target}#{KEY_FIELD}={sess.key}" + ("&d=1" if device or sess.device_id else ""), status_code=303)
    # web public (tunnel TLS): cookie `Secure` — chỉ gửi qua https; host cục bộ http://cfharness.localhost giữ như cũ
    secure = ws(request).is_public(request.headers.get("host", ""))
    resp.set_cookie(ws(request).cookie, sess.sid, httponly=True, samesite="strict", path="/", secure=secure, max_age=ws(request).auth.max_s)
    if device is not None:
        resp.set_cookie(ws(request).dev_cookie, device[0], httponly=True, samesite="strict", path="/", secure=True,
                        max_age=max(1, int(device[1] - _t.time())))
    return resp


def _forget_device_cookie(request: Request, resp: Response) -> None:
    resp.delete_cookie(ws(request).dev_cookie, path="/", secure=True, httponly=True, samesite="strict")


def _pre_session_origin_ok(request: Request) -> None:
    """POST trước khi có phiên (đăng nhập/đăng ký): Origin cùng nguồn (không có CSRF vì chưa có phiên)."""
    st = ws(request)
    origin = request.headers.get("origin")
    if (origin and origin not in st.origins) or (request.headers.get("sec-fetch-site") not in (None, "same-origin", "none")):
        raise HTTPException(403, "Origin không hợp lệ")


def _ip(request: Request) -> str:
    st = ws(request)
    return client_ip(request.scope, {k.lower(): v for k, v in request.headers.items()}, public=bool(st.public_origin), header=st.ip_header)


async def _audit_login(request: Request, kind: str, data: dict[str, Any]) -> None:
    """`web.login` / `web.login_failed` / `web.login_locked` / `web.totp_*` vào audit_log (kênh web). Daemon tắt → chỉ log."""
    try:
        await ws(request).client.call("audit.record", {"kind": kind, "actor": "user" if kind in ("web.login", "web.totp_confirmed") else "anonymous",
                                                       "channel": CHANNEL, "summary": kind, "target": data.get("ip"), "data": data})
    except Exception:  # noqa: BLE001 — không để lỗi audit chặn đăng nhập/khoá
        log.warning("không ghi được audit %s (%s)", kind, data.get("ip"))


async def _web_notify(request: Request, kind: str, data: dict[str, Any]) -> None:
    """Sự kiện vào/ra web + thiết bị tin cậy → RPC `web.notify` (HUMAN_ONLY: audit + event → Telegram). Chỉ METADATA — daemon lọc lại
    theo danh sách trắng (web_events.sanitize). Daemon cũ/tắt → ghi audit thường / chỉ log, không chặn đăng nhập."""
    try:
        await ws(request).client.call("web.notify", {"kind": kind, "data": data, "channel": CHANNEL})
    except RpcError as e:
        if getattr(e, "code", None) == METHOD_NOT_FOUND:
            await _audit_login(request, kind, data)
        else:
            log.warning("không gửi được web.notify %s: %s", kind, e)
    except Exception:  # best-effort: đã log warning (chỉ kind + ip); không exc_info để không lộ data  # noqa: BLE001
        log.warning("không gửi được web.notify %s (%s)", kind, data.get("ip"))


def _ua(request: Request) -> str:
    return request.headers.get("user-agent", "")


def _ua_label(request: Request) -> str:
    from .devices import ua_label

    return ua_label(_ua(request))


UNLOCK_FILE = "web-unlock"  # `cfharness web unlock-login` chạm file này (ACC-02) → web xoá khoá đăng nhập sai ở lần thử kế tiếp


def unlock_path(paths: HubPaths) -> Path:
    return paths.home / "auth" / UNLOCK_FILE


def _maybe_unlock(st: Any) -> None:
    try:
        m = unlock_path(st.paths).stat().st_mtime
    except (OSError, AttributeError):
        return
    if m > float(getattr(st, "_unlock_seen", 0.0)):
        st._unlock_seen = m
        st.limiter = LoginLimiter(**{k: getattr(st.limiter, k) for k in ("ip_max_failures", "global_max_failures", "window_s", "lockout_s",
                                                                           "day_max_failures", "day_lockout_s")}, clock=st.limiter.clock)


def _lock_text(left: float) -> str:
    return f"Đăng nhập tạm khoá do nhập sai quá nhiều lần — thử lại sau {max(1, int(left // 60) + 1)} phút."


async def _code_attempt(request: Request, check: Callable[[], bool], method: str) -> tuple[bool, str | None, int]:
    """Một lần thử mã TOTP qua bộ giới hạn tốc độ → (đúng?, lỗi hiển thị, mã HTTP)."""
    st = ws(request)
    ip = _ip(request)
    _maybe_unlock(st)
    lk = st.limiter.locked(ip)
    if lk is not None:
        await _audit_login(request, "web.login_failed", {"ip": ip, "method": method, "reason": f"locked_{lk[1]}"})
        return False, _lock_text(lk[0]), 429
    if check():
        st.limiter.success(ip)
        return True, None, 200
    scope = st.limiter.fail(ip)
    await _audit_login(request, "web.login_failed", {"ip": ip, "method": method, "reason": "bad_code"})
    if scope is not None:
        await _web_notify(request, "web.login_locked", {"ip": ip, "scope": scope})
        lk = st.limiter.locked(ip)
        return False, _lock_text(lk[0] if lk else st.limiter.lockout_s), 429
    return False, "Mã không đúng hoặc đã dùng — đợi mã mới trên ứng dụng xác thực rồi thử lại.", 401


def _login_page(request: Request, err: str | None, status: int, *, device_failed: bool = False) -> Response:
    st = ws(request)
    host = request.headers.get("host", "")
    dev = st.devices_on(host)
    ctx = {"error": err, "htmx": HTMX, "badge": {}, "csrf": "", "flashes": [], "nav": "",
           "totp": bool(st.totp and st.totp.enrolled()) and st.portal is None, "public": st.is_public(host), "devices": dev,
           "device_days": st.devices.cfg["ttl_days"] if st.devices else 0,
           # app.js tự POST "tiếp tục bằng thiết bị" MỘT lần — chỉ trên trang GET (phản hồi POST không có → không lặp)
           "device_auto": dev and request.method == "GET" and not err, "device_failed": device_failed}
    return st.templates.TemplateResponse(request, "login.html", ctx, status_code=status)


async def _trust_device(request: Request) -> tuple[str, float, str] | None:
    """Tin cậy thiết bị vừa nhập mã TOTP đúng (ô "Tin cậy thiết bị này") → (token, hạn, did); thông báo thiết bị mới / bị loại."""
    st = ws(request)
    if st.devices is None:
        return None
    ip = _ip(request)
    try:
        token, pub, evicted = st.devices.trust(ip=ip, ua=_ua(request))
    except (ValueError, OSError) as e:
        log.warning("không tin cậy được thiết bị: %s", e)
        return None
    for did in evicted:
        st.auth.drop_device(did)
        await _web_notify(request, "web.device_revoked", {"did": did, "reason": "evicted", "ip": ip})
    await _web_notify(request, "web.device_trusted", {"did": pub["did"], "ip": ip, "ua_label": pub["ua_label"]})
    return token, float(pub["expires_at"]), pub["did"]


async def _device_login(request: Request) -> Response:
    """POST /login `device=1` (app.js tự gửi; SameSite=Strict nên link từ chat không mang cookie khi mở trang): cookie thiết bị hợp lệ →
    xoay token → phiên mới. KHÔNG đi qua bộ giới hạn mã TOTP (token 256 bit không dò nổi — người thật vào được kể cả khi đang bị khoá)."""
    import time as _t

    st = ws(request)
    host = request.headers.get("host", "")
    tok = request.cookies.get(st.dev_cookie)
    if not st.devices_on(host) or st.devices is None or not tok:
        return _login_page(request, None, 200, device_failed=True)
    ip = _ip(request)
    status, new, pub = st.devices.redeem_and_rotate(tok, ip=ip, ua=_ua(request))
    if status == "ok" and new and pub:
        sess = st.auth.new_session(device_id=pub["did"])
        await _web_notify(request, "web.login", {"method": "device", "ip": ip, "ua_label": pub["ua_label"], "did": pub["did"]})
        if pub.get("ua_changed_from"):
            await _audit_login(request, "web.device_ua_changed", {"ip": ip, "did": pub["did"], "from": pub["ua_changed_from"], "to": pub["ua_label"]})
        return _login_ok(request, sess, device=(new, float(pub["expires_at"])))
    if status == "reuse" and pub:
        st.auth.drop_device(pub["did"])
        await _web_notify(request, "web.device_reuse_detected", {"did": pub["did"], "ip": ip, "ua_label": pub["ua_label"]})
    else:
        now = _t.time()
        if now - st._dev_rejects.get(ip, 0.0) > 60:  # tối đa 1 dòng audit / IP / phút (cookie rác không làm phình audit)
            if len(st._dev_rejects) > 5000:
                st._dev_rejects.clear()
            st._dev_rejects[ip] = now
            await _audit_login(request, "web.device_rejected", {"ip": ip, "reason": status, "did": DeviceStore.did_of(tok)})
    resp = _login_page(request, "Thiết bị này không còn được tin cậy — đăng nhập lại bằng mã.", 401, device_failed=True)
    _forget_device_cookie(request, resp)
    return resp


async def login(request: Request) -> Response:
    st = ws(request)
    if st.portal is not None:  # plan-studio-portal S2
        early = await _portal_login_gate(request)
        if early is not None:
            return early
    err = None
    status = 200
    tok = ""
    if request.method == "POST":
        _pre_session_origin_ok(request)
        form = await request.form()
        code = str(form.get("code") or "").strip()
        if not code and form.get("device") == "1":
            return await _device_login(request)
        if code:  # đăng nhập bằng mã TOTP (web public — người dùng không có terminal trên máy chạy hub)
            if st.totp is None or not st.totp.enrolled():
                return _login_page(request, "Hub này chưa bật đăng nhập bằng mã (admin: `cfharness web totp enroll`).", 401)
            ok, err, status = await _code_attempt(request, lambda: st.totp.verify(code), "totp")
            if ok:
                dev = await _trust_device(request) if form.get("trust") == "1" and st.devices_on(request.headers.get("host", "")) else None
                await _web_notify(request, "web.login", {"ip": _ip(request), "method": "totp", "ua_label": _ua_label(request), "trusted": dev is not None})
                return _login_ok(request, st.auth.new_session(device_id=dev[2] if dev else ""), device=dev[:2] if dev else None)
            return _login_page(request, err, status)
        tok = _token_from(str(form.get("link") or ""))
    else:
        tok = request.query_params.get("t") or ""
        if not tok and session_of(request) is not None:
            return RedirectResponse("/manager", status_code=303)
    if tok:
        sess = st.auth.redeem(tok)
        if sess is not None:
            await _web_notify(request, "web.login", {"ip": _ip(request), "method": "link", "ua_label": _ua_label(request)})
            return _login_ok(request, sess)
        err = "Link đăng nhập không hợp lệ, đã dùng rồi hoặc đã hết hạn. Chạy lại `cfharness web --open` để lấy link mới."
    return _login_page(request, err, 401 if err or request.method == "POST" else status)


async def _portal_login_gate(request: Request) -> Response | None:
    """`web.login_mode=portal`: host public KHÔNG có đường đăng nhập nào ngoài `/login/portal` (GET → về cổng, POST → từ chối);
    host cục bộ (`cfharness.localhost`) chỉ còn link một lần CLI (không mã TOTP). None = đi tiếp luồng cũ."""
    st = ws(request)
    host = request.headers.get("host", "")
    if st.is_public(host):
        if request.method == "GET" and session_of(request) is not None:
            return RedirectResponse("/manager", status_code=303)
        if request.method == "POST":
            return _portal._error(request, 403, "Studio này đăng nhập qua cổng — hãy vào lại từ cổng đăng nhập.")
        return _portal.login_redirect(request)
    if request.method == "POST":
        _pre_session_origin_ok(request)
        form = await request.form()
        if str(form.get("code") or "").strip():
            return _login_page(request, "Hub này đăng nhập qua cổng — trên máy chạy hub hãy dùng link một lần (`cfharness web --open`).", 403)
    return None


async def enroll(request: Request) -> Response:
    """Đăng ký app xác thực bằng link một lần do admin cấp (`cfharness web totp enroll`).

    GET: chỉ hiện nút "Hiện mã" (không tiêu link — bộ xem trước link của chat không làm hỏng nó). POST `show`: hiện bí mật MỘT lần.
    POST `confirm` + mã: kích hoạt, tiêu link, tạo phiên. Mã sai đi qua cùng bộ giới hạn tốc độ với đăng nhập."""
    st = ws(request)
    tpl = "enroll.html"
    base = {"htmx": HTMX, "badge": {}, "csrf": "", "flashes": [], "nav": ""}
    if st.totp is None or st.portal is not None:  # chế độ portal: không có TOTP của hub
        raise HTTPException(404, "Không hỗ trợ")
    if request.method == "GET":
        tok = request.query_params.get("t") or ""
        ok = st.totp.pending(tok) is not None
        return st.templates.TemplateResponse(request, tpl, {**base, "stage": "start" if ok else "invalid", "t": tok if ok else ""},
                                             status_code=200 if ok else 401)
    _pre_session_origin_ok(request)
    form = await request.form()
    tok, act = str(form.get("t") or ""), str(form.get("action") or "")
    if act == "show":
        secret = st.totp.reveal(tok)
        if secret is None:
            await _audit_login(request, "web.login_failed", {"ip": _ip(request), "method": "enroll", "reason": "enroll_link_invalid_or_viewed"})
            return st.templates.TemplateResponse(request, tpl, {**base, "stage": "invalid", "t": ""}, status_code=401)
        from markupsafe import Markup

        from .totp import otpauth_uri, qr_svg

        account = st.public_hosts and sorted(st.public_hosts)[0] or st.name
        uri = otpauth_uri(secret, account)
        qr = qr_svg(uri)  # SVG do server tự sinh từ URI của chính hub (không có dữ liệu người dùng/agent) → an toàn để chèn nguyên
        resp = st.templates.TemplateResponse(request, tpl, {**base, "stage": "show", "t": tok, "uri": uri, "qr": Markup(qr) if qr else None,
                                                            "devices": st.devices_on(request.headers.get("host", ""), need_totp=False),
                                                            "device_days": st.devices.cfg["ttl_days"] if st.devices else 0,
                                                            "secret": " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))})
        resp.headers["Cache-Control"] = "no-store"  # trang mang bí mật: không lưu vào cache trình duyệt/proxy
        return resp
    if act == "confirm":
        if st.totp.pending(tok) is None:
            return st.templates.TemplateResponse(request, tpl, {**base, "stage": "invalid", "t": ""}, status_code=401)
        code = str(form.get("code") or "")
        ok, err, status = await _code_attempt(request, lambda: st.totp.confirm(tok, code), "enroll")
        if ok:
            await _audit_login(request, "web.totp_confirmed", {"ip": _ip(request)})
            dev = await _trust_device(request) if form.get("trust") == "1" and st.devices_on(request.headers.get("host", "")) else None
            await _web_notify(request, "web.login", {"ip": _ip(request), "method": "enroll", "ua_label": _ua_label(request), "trusted": dev is not None})
            return _login_ok(request, st.auth.new_session(device_id=dev[2] if dev else ""), device=dev[:2] if dev else None)
        return st.templates.TemplateResponse(request, tpl, {**base, "stage": "confirm", "t": tok, "error": err,
                                                            "devices": st.devices_on(request.headers.get("host", ""), need_totp=False)},
                                             status_code=status)
    raise HTTPException(400, "Thao tác không hợp lệ")


async def logout(request: Request) -> Response:
    """Đăng xuất GIỮ thiết bị tin cậy (lần sau không cần mã); `forget=1` ("Đăng xuất và quên thiết bị này") → thu hồi + xoá cookie thiết bị."""
    _, form = await post_guard(request, need_key=False)
    st = ws(request)
    ck = st.cookie
    was_portal = _portal.portal_session(session_of(request)) is not None
    st.auth.logout(request.cookies.get(ck))
    resp = RedirectResponse("/login", status_code=303)
    if st.portal is not None and (was_portal or st.is_public(request.headers.get("host", ""))):
        resp = RedirectResponse(st.portal.origin + "/", status_code=303)  # xoá phiên hub rồi về cổng (cổng có "Đăng xuất mọi nơi")
    resp.delete_cookie(ck, path="/")
    forget = form.get("forget") == "1"
    ip = _ip(request)
    if forget:
        did = DeviceStore.did_of(request.cookies.get(st.dev_cookie))
        if did and st.devices is not None:
            pub = st.devices.revoke(did)
            st.auth.drop_device(did)
            if pub:
                await _web_notify(request, "web.device_revoked", {"did": did, "reason": "logout_forget", "ip": ip, "ua_label": pub["ua_label"]})
        _forget_device_cookie(request, resp)
    await _web_notify(request, "web.logout", {"ip": ip, "ua_label": _ua_label(request), "forget": forget})
    return resp


# ============================================================================ câu hỏi (UX)
async def questions(request: Request, status: str = "pending", **flt: Any) -> list[dict[str, Any]]:
    """`question.list` — rỗng nếu daemon chưa có `question.*` (bản cũ)."""
    try:
        return await rpc(request, "question.list", {"status": status, "limit": 200, **{k: v for k, v in flt.items() if v}}) or []
    except RpcError:
        return []


# ============================================================================ trang
def _sort_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    order = {**STATUS_ORDER, "asking": 1.5, "with_manager": 2.5}  # cần bạn lên đầu (thứ tự của present.display_state)
    return sorted(rows, key=lambda r: (order.get(r.get("status") or "", 9), r.get("team") or "~", r["id"]))


async def overview_data(request: Request) -> dict[str, Any]:
    snap = await rpc(request, "tui.snapshot")
    qs = await questions(request, "pending")
    # trạng thái hiển thị thống nhất (present.display_state): chờ duyệt > chờ bạn trả lời > … ; chờ điều phối viên thay "Rảnh"
    rows = _sort_rows(P.mark_agents(snap.get("agents") or [], snap.get("approvals"), qs))
    appr = sorted(snap.get("approvals") or [], key=lambda a: a.get("opened_at") or "")
    return {"hub": snap.get("hub") or {}, "rows": rows, "approvals": appr, "questions": [q for q in qs if q["status"] == "open"],
            "questions_mgr": [q for q in qs if q["status"] == "with_manager"]}


async def overview(request: Request) -> Response:
    data = await overview_data(request)
    agents = [r["id"] for r in data["rows"]]
    from .manager import _web_convs, mgr_state

    try:
        mgr = await mgr_state(request)
        if mgr.get("agent_id"):
            mgr["web_conv"] = next((c["id"] for c in await _web_convs(request)), None)
    except RpcError:
        mgr = {"available": False, "agent_id": None}
    try:  # hub vừa cài, chưa có gì → thẻ nổi bật "Nhập hub từ máy khác" (web/transfer_pages.py)
        fresh = bool(((await rpc(request, "hub.transfer_status")) or {}).get("fresh"))
    except RpcError:
        fresh = False
    # chưa kênh chat nào hoạt động → thẻ "Nhận yêu cầu duyệt trên điện thoại" (plan-chat-setup-web §3.4; ẩn được — app.js, localStorage)
    chans = await chat_channels(request)
    chat_cta = not any(c["state"] == "ok" for c in chans) and not all(c["state"] == "unknown" for c in chans)
    return await render(request, "overview.html", {**data, "nav": "overview", "agents": agents, "mgr": mgr, "fresh": fresh, "chat_cta": chat_cta})


async def home(request: Request) -> Response:
    """`/` → trang Trò chuyện (chat-first). Trang "Hoạt động" (Tổng quan cũ) ở `/activity`. Chưa đăng nhập: middleware đã đưa về /login."""
    return RedirectResponse("/manager", status_code=302)


async def partial_overview(request: Request) -> Response:
    data = await overview_data(request)
    sess = session_of(request)
    return ws(request).templates.TemplateResponse(request, "_overview.html", {**data, "csrf": sess.csrf if sess else ""})


async def agents_page(request: Request) -> Response:
    rows = await rpc(request, "agent.list", {})
    snap = await rpc(request, "tui.snapshot")
    live = {r["id"]: r for r in P.mark_agents(snap.get("agents") or [], snap.get("approvals"), await questions(request, "pending"))}
    trash = [t for t in (await rpc(request, "trash.list") or []) if t.get("kind") in (None, "agent")]
    return await render(request, "agents.html", {"nav": "agents", "rows": rows, "live": live, "trash": trash})


async def _agent_form_ctx(request: Request, agent: dict[str, Any] | None, values: dict[str, Any] | None = None, error: str | None = None) -> dict[str, Any]:
    templates_ = await rpc(request, "template.list")
    v: dict[str, Any] = values or {}
    if agent and not values:
        tp = agent.get("tool_policy") or {}
        lim = agent.get("limits") or {}
        v = {
            "id": agent["id"], "name": agent.get("name"), "role": agent.get("role"), "description": agent.get("description"),
            "ai": agent_ai(agent),
            "model": agent.get("model"), "effort": agent.get("effort") or "", "permission_mode": tp.get("permission_mode") or "",
            "browser": tp.get("browser") or "",
            "tools": ", ".join(tp.get("tools") or []),
            "web_allow_domains": ", ".join(tp.get("web_allow_domains") or []),
            "connector_slugs": list(tp.get("connectors") or []),
            "max_budget_usd_per_run": lim.get("max_budget_usd_per_run") or "", "budget_usd_per_day": lim.get("budget_usd_per_day") or "",
            "max_runtime_s": lim.get("max_runtime_s") or "", "max_concurrent_runs": lim.get("max_concurrent_runs") or "",
            "workspace_default": agent.get("workspace_default") or "", "soul": agent.get("soul") or "",
            "provider": agent.get("provider") or "", "data_policy": agent.get("data_policy") or "",
        }
    conn = await _connector_hints(request, agent)
    from ..manager.permissions import connector_slug
    if values is not None:  # form gửi lại sau lỗi → giữ đúng lựa chọn của người
        v["connector_slugs"] = [connector_slug(x) for x in _form_connectors_raw(values)]
    v.setdefault("connector_slugs", [])
    opt_slugs = {o["slug"] for o in conn["connector_options"]}
    if values is None or "connectors_extra" not in v:
        v["connectors_extra"] = ", ".join(x for x in v["connector_slugs"] if x not in opt_slugs)
    local_config = {}
    try:
        local = (await rpc(request, "provider.status")) or {}
        local_config = local.get("config") or {}
    except RpcError:
        pass
    return {"nav": "agents", "agent": agent, "templates": templates_, "v": v, "error": error, "models": MODELS, "efforts": EFFORTS,
            "local_config": local_config,
            "modes": PERMISSION_MODES, "browsers": BROWSERS,
            "data_policies": DATA_POLICY_CHOICES, **conn}


_CONNECTOR_TOOL_RE = re.compile(r"^mcp__claude_ai_([A-Za-z0-9_-]+?)__")


def connector_gaps(tool_policy: dict[str, Any] | None) -> list[str]:
    """Slug connector mà `allowed_tools` cho gọi (`mcp__claude_ai_X__*`) nhưng `connectors` chưa bật → run không nạp được tool đó
    (`--setting-sources ""` + `--strict-mcp-config`). Đây là lỗi khiến jira-ops 'mất' Atlassian MCP (2026-11-19)."""
    tp = tool_policy or {}
    on = {str(x) for x in (tp.get("connectors") or [])}
    seen: list[str] = []
    for t in tp.get("allowed_tools") or []:
        m = _CONNECTOR_TOOL_RE.match(str(t))
        if m and m.group(1) not in on and m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


async def _connector_hints(request: Request, agent: dict[str, Any] | None) -> dict[str, Any]:
    """Gợi ý cho ô connector: danh sách connector của điều phối viên (tên người đã nhập) + slug suy từ allowed_tools; cờ guard."""
    async def cfg(key: str) -> Any:
        try:
            return await rpc(request, "config.get", {"key": key})
        except RpcError:
            return None
    from ..manager.permissions import connector_slug
    opts: dict[str, str] = {}  # slug → tên hiển thị
    for n in (await cfg("manager.capabilities.connectors")) or []:
        if isinstance(n, str) and n.strip():
            opts.setdefault(connector_slug(n), n.strip())
    tp = (agent or {}).get("tool_policy") or {}
    gaps = connector_gaps(tp)
    on = [str(x) for x in tp.get("connectors") or []]
    for g in [*on, *gaps]:  # đang bật / allowed_tools cần mà điều phối viên chưa có → vẫn hiện để tick
        opts.setdefault(g, g)
    ordered = [s for s in on if s in opts] + sorted((s for s in opts if s not in on), key=lambda s: opts[s].lower())
    return {"connector_options": [{"slug": s, "name": opts[s]} for s in ordered], "connector_gaps": gaps,
            "guard_enabled": (await cfg("guard.enabled")) is not False}


def _form_connectors_raw(form: Any) -> list[str]:
    """Checkbox `connector` + ô `connectors_extra` (phân cách dấu phẩy) → danh sách tên, bỏ trùng theo slug; 'none' = tắt."""
    from ..manager.permissions import connector_slug
    picked = form.getlist("connector") if hasattr(form, "getlist") else list(form.get("connector") or [])
    extra = str(form.get("connectors_extra") or "").split(",")
    out: dict[str, str] = {}
    for x in [*picked, *extra]:
        x = str(x).strip()
        if x and x.lower() != "none":
            out.setdefault(connector_slug(x), x)
    return list(out.values())


async def agent_new(request: Request) -> Response:
    ctx = await _agent_form_ctx(request, None, {"template": request.query_params.get("template") or "researcher"})
    return await render(request, "agent_form.html", ctx)


async def agent_edit(request: Request) -> Response:
    agent = await rpc(request, "agent.get", {"id": request.path_params["id"]})
    return await render(request, "agent_form.html", await _agent_form_ctx(request, agent))


def _num(v: Any, kind: type, label: str) -> Any:
    s = str(v or "").strip().replace(",", ".")
    if not s:
        return None
    try:
        return kind(float(s)) if kind is int else kind(s)
    except ValueError:
        raise ValueError(f"{label}: '{s}' không phải số") from None


def agent_changes(form: FormData, *, creating: bool, from_template: bool, current: dict[str, Any] | None = None) -> dict[str, Any]:
    """Form → `changes` cho agent.update / overrides cho agent.create_from_template. Ô trống khi tạo từ template = theo template."""
    sparse = creating and from_template
    ch: dict[str, Any] = {}
    for k in ("name", "role", "description", "model", "workspace_default"):
        val = str(form.get(k) or "").strip()
        if val or not sparse:
            if k == "workspace_default":
                ch[k] = val or None
            elif k == "model":
                if val:
                    ch[k] = val
            elif k == "name" and not val:
                continue
            else:
                ch[k] = val
    rt_kind = str(form.get("runtime") or "").strip()
    if rt_kind and rt_kind not in dict(RUNTIME_CHOICES):
        raise ValueError(f"runtime '{rt_kind}' không hợp lệ (chỉ {', '.join(dict(RUNTIME_CHOICES))})")
    if rt_kind and (rt_kind != "claude" or not creating):  # form không có ô (client cũ) → giữ nguyên
        ch["runtime"] = rt_kind
    eff = str(form.get("effort") or "").strip()
    if eff or not sparse:
        ch["effort"] = eff or None
    for k, choices in (("provider", PROVIDER_CHOICES), ("data_policy", DATA_POLICY_CHOICES)):  # PR6 — form không có ô (client cũ) → giữ nguyên
        if k not in form:
            continue
        val = str(form.get(k) or "").strip()
        if val and val not in dict(choices):
            raise ValueError(f"{k} '{val}' không hợp lệ (chỉ {', '.join(dict(choices))})")
        if val or not sparse:
            ch[k] = val or None
    if "ai" in form:
        ai = str(form.get("ai") or "default")
        if ai != "default" or not sparse:
            ch.update(ai_fields(ai))
        switched = current is not None and ai != agent_ai(current)
        if "model" not in ch and (switched or (creating and ai == "ollama")):
            ch["model"] = "default"
        if ai in ("claude", "codex", "grok", "gemini") and ch.get("data_policy", (current or {}).get("data_policy")) == "local_only":
            raise ValueError("Agent có nhãn local_only chỉ dùng được Ollama.")
        if ai != "ollama" and str(ch.get("model") or "").startswith("ollama/"):
            raise ValueError("Hãy chọn Ollama (AI local) để dùng model Ollama.")
    tp: dict[str, Any] = {}
    pm = str(form.get("permission_mode") or "").strip()
    if pm and pm not in PERMISSION_MODES:
        raise ValueError(f"chế độ quyền '{pm}' không được phép từ web (chỉ {', '.join(PERMISSION_MODES)})")
    if pm or not sparse:
        tp["permission_mode"] = pm or None
    br = str(form.get("browser") or "").strip()
    if br and br not in BROWSERS:
        raise ValueError(f"trình duyệt '{br}' không hợp lệ (chỉ {', '.join(BROWSERS)})")
    if br or (not sparse and "browser" in form):  # form không có ô (client cũ) → giữ nguyên giá trị đang có
        tp["browser"] = br or None  # trống = theo mặc định hub (runtime.claude.chrome.default_mode)
    tools = [t.strip() for t in re.split(r"[,\s]+", str(form.get("tools") or "")) if t.strip()]
    if tools or not sparse:
        tp["tools"] = tools or None
    if "web_allow_domains" in form:  # form không có ô (client cũ) → giữ nguyên; trống = không giới hạn ([] = chặn hết: đặt qua CLI)
        doms = [d.strip() for d in re.split(r"[,\s]+", str(form.get("web_allow_domains") or "")) if d.strip()]
        if doms or not sparse:
            tp["web_allow_domains"] = doms or None
    if "connectors_form" in form:  # form không có phần connector (client cũ) → giữ nguyên; không chọn gì = tắt
        names = _form_connectors_raw(form)
        if names or not sparse:
            tp["connectors"] = names or None
    if tp:
        ch["tool_policy"] = tp
    lim: dict[str, Any] = {}
    for k, kind, label in (("max_budget_usd_per_run", float, "Ngân sách mỗi run"), ("budget_usd_per_day", float, "Ngân sách mỗi ngày"),
                           ("max_runtime_s", int, "Thời gian chạy tối đa"), ("max_concurrent_runs", int, "Số run đồng thời")):
        val = _num(form.get(k), kind, label)
        if val is not None or not sparse:  # form đầy đủ: để trống = không giới hạn
            lim[k] = val
    if lim:
        ch["limits"] = lim
    return ch


async def agent_create(request: Request) -> Response:
    _, form = await post_guard(request)
    aid = str(form.get("id") or "").strip()
    tpl = str(form.get("template") or "").strip()
    values = {k: form.get(k) for k in form.keys()}
    values["connector"] = form.getlist("connector")
    try:
        ch = agent_changes(form, creating=True, from_template=bool(tpl))
        soul = str(form.get("soul") or "").strip() or None
        if form.get("confirm") != "yes":
            tp = ch.get("tool_policy") or {}
            msg = (f"Tạo agent {aid or '?'}" + (f" từ mẫu {tpl}" if tpl else "") + "?"
                   + f"\nChế độ quyền: {tp.get('permission_mode') or '(theo mẫu)'} · Tool: {', '.join(tp.get('tools') or []) or '(theo mẫu)'}"
                   + (f"\nConnector claude.ai: {', '.join(tp['connectors'])} (run nạp cấu hình user ~/.claude)" if tp.get("connectors") else ""))
            if form.get("ai") in AI_LABELS:
                msg += f"\nAI: {AI_LABELS[form['ai']]}"
            return await render(request, "confirm.html", {"message": msg, "fields": carry(form), "action": "/agents/create", "danger": False,
                                                          "back": "/agents/new", "note": None})
        if tpl:
            await rpc(request, "agent.create_from_template", {"id": aid, "template": tpl, "overrides": ch, **({"soul": soul} if soul else {})}, audit=True)
        else:
            await rpc(request, "agent.create", {"config": {"id": aid, **ch}, "soul": soul}, audit=True)
    except (RpcError, ValueError) as e:
        return await render(request, "agent_form.html", await _agent_form_ctx(request, None, values, err_text(e)), status=400)
    return flash_redirect(request, f"/agents/{aid}", "ok", f"Đã tạo agent {aid}" + (f" từ template {tpl}" if tpl else ""))


def _web_domains_label(d: Any) -> str:
    return "không giới hạn" if d is None else ", ".join(d) or "chặn mọi WebFetch"


async def agent_update(request: Request) -> Response:
    _, form = await post_guard(request)
    aid = request.path_params["id"]
    values = {k: form.get(k) for k in form.keys()}
    values["connector"] = form.getlist("connector")
    try:
        cur = await rpc(request, "agent.get", {"id": aid})
        ch = agent_changes(form, creating=False, from_template=False, current=cur)
        tp_old = cur.get("tool_policy") or {}
        tp_new = ch.get("tool_policy") or {}
        risky = []
        if (tp_new.get("permission_mode") or None) != (tp_old.get("permission_mode") or None):
            risky.append(f"chế độ quyền: {tp_old.get('permission_mode') or 'mặc định'} → {tp_new.get('permission_mode') or 'mặc định'}")
        if "browser" in tp_new and (tp_new.get("browser") or None) != (tp_old.get("browser") or None):
            risky.append(f"trình duyệt: {tp_old.get('browser') or 'mặc định hub'} → {tp_new.get('browser') or 'mặc định hub'}"
                         + (" (Claude in Chrome điều khiển Chrome THẬT của bạn)" if tp_new.get("browser") in ("chrome", "auto") else ""))
        if tp_old.get("web_allow_domains") == [] and tp_new.get("web_allow_domains") is None:
            tp_new.pop("web_allow_domains", None)  # ô trống không phân biệt được "chặn hết" với "không giới hạn" → giữ nguyên (bỏ qua CLI --web-domains any)
        if "web_allow_domains" in tp_new and tp_new.get("web_allow_domains") != tp_old.get("web_allow_domains"):
            risky.append(f"domain WebFetch: {_web_domains_label(tp_old.get('web_allow_domains'))} → {_web_domains_label(tp_new.get('web_allow_domains'))}")
        if "connectors" in tp_new:
            from ..manager.permissions import connector_slug
            new_c = list(dict.fromkeys(connector_slug(x) for x in tp_new.get("connectors") or []))
            if new_c != list(tp_old.get("connectors") or []):
                risky.append(f"connector claude.ai: {', '.join(tp_old.get('connectors') or []) or '(không)'} → {', '.join(new_c) or '(không)'}"
                             + (" (run nạp cấu hình user ~/.claude; agent ghi bằng tài khoản thật của bạn, chỉ thao tác xoá phải duyệt)" if new_c else ""))
            else:
                tp_new.pop("connectors")  # không đổi → không ghi lại
        if (tp_new.get("tools") or None) != (tp_old.get("tools") or None):
            risky.append(f"tool: {', '.join(tp_old.get('tools') or []) or 'mặc định'} → {', '.join(tp_new.get('tools') or []) or 'mặc định'}")
        if "provider" in ch and (ch["provider"] or None) == (cur.get("provider") or None):
            ch.pop("provider")  # không đổi → không ghi lại
        elif "provider" in ch and "ai" not in form:
            risky.append(f"provider model: {cur.get('provider') or 'mặc định hub'} → {ch['provider'] or 'mặc định hub'}")
        if "ai" in form and str(form["ai"]) != agent_ai(cur):
            risky.append(f"AI: {AI_LABELS.get(agent_ai(cur), 'mặc định hub')} → {AI_LABELS.get(form['ai'], 'mặc định hub')} (phiên mới)")
        lowering = False
        if "data_policy" in ch and (ch["data_policy"] or None) == (cur.get("data_policy") or None):
            ch.pop("data_policy")
        elif "data_policy" in ch and cur.get("data_policy") == "local_only":
            lowering = True  # HẠ mức riêng tư = nới → bước 2 bắt buộc (plan-local-models §5.1); nâng lên local_only là sửa thường
            risky.append(f"chính sách dữ liệu: local_only → {ch['data_policy'] or 'không giới hạn'} (GỠ nhãn riêng tư)")
        if risky and form.get("confirm") != "yes":
            return await render(request, "confirm.html", {"message": f"Đổi quyền của agent {aid}?\n" + "\n".join(risky), "fields": carry(form),
                                                          "action": f"/agents/{aid}/save", "danger": True, "back": f"/agents/{aid}/edit", "note": None})
        if lowering and form.get("confirm2") != "yes":
            return await render(request, "confirm.html", {"message": DATA_POLICY_LOWER_TEXT.format(aid=aid), "fields": [*carry(form), ("confirm2", "yes")],
                                                          "action": f"/agents/{aid}/save", "danger": True, "back": f"/agents/{aid}/edit", "note": None,
                                                          "heading": "Xác nhận lần 2 — gỡ nhãn riêng tư"})
        soul = str(form.get("soul") or "")
        params: dict[str, Any] = {"id": aid, "changes": ch}
        if soul.strip() and soul.replace("\r\n", "\n").strip() != (cur.get("soul") or "").strip():
            params["soul"] = soul.replace("\r\n", "\n")
        if lowering:
            # PR5: hạ mức chỉ qua RPC HUMAN_ONLY `privacy.lower` (audit, nhãn cũ giữ nguyên) — agent.update từ chối gỡ local_only.
            # Sửa cấu hình TRƯỚC, gỡ SAU: sửa lỗi (kiểm hợp lệ, workspace…) thì agent vẫn giữ local_only (review #256)
            ch.pop("data_policy", None)
            res = await rpc(request, "agent.update", params, audit=True) if ch or "soul" in params else None
            await rpc(request, "privacy.lower", {"agent": aid, "confirm": aid}, audit=True)
            if res is None:
                return flash_redirect(request, f"/agents/{aid}", "ok", f"Đã gỡ local_only của agent {aid} — dữ liệu cũ vẫn giữ nhãn riêng tư")
        else:
            res = await rpc(request, "agent.update", params, audit=True)
    except (RpcError, ValueError) as e:
        try:
            cur = await rpc(request, "agent.get", {"id": aid})
        except RpcError:
            cur = {"id": aid}
        return await render(request, "agent_form.html", await _agent_form_ctx(request, cur, values, err_text(e)), status=400)
    return flash_redirect(request, f"/agents/{aid}", "ok", f"Đã lưu agent {aid} (revision {res.get('config_revision')})")


async def agent_page(request: Request) -> Response:
    aid = request.path_params["id"]
    agent = await rpc(request, "agent.get", {"id": aid})
    runs = await rpc(request, "run.list", {"agent": aid, "limit": 25})
    revs = await rpc(request, "agent.revisions", {"id": aid})
    pend = with_wait(await rpc(request, "approval.list", {"agent_id": aid}))
    try:
        sandbox = await rpc(request, "guard.sandbox.get", {"id": aid}) or {}
    except RpcError:
        sandbox = {}
    try:
        pol = (await rpc(request, "learn.policy_get", {}) or {}).get("agents") or {}
        learn_on = (pol.get(aid) or {}).get("enabled") if isinstance(pol.get(aid), dict) else None
    except RpcError:
        learn_on = None
    snap = await rpc(request, "tui.snapshot")
    live = next((r for r in snap.get("agents") or [] if r["id"] == aid), None)
    aqs = await questions(request, "pending", agent_id=aid)
    if live:
        P.mark_agents([live], pend, aqs)
    return await render(request, "agent.html", {"nav": "agents", "a": agent, "connector_gaps": connector_gaps(agent.get("tool_policy")), "runs": runs, "revs": list(reversed(revs or []))[:15], "pend": pend,
                                                "learn_on": learn_on, "live": live, "sandbox": sandbox, "titles": await task_titles(request, runs),
                                                "idx": P.need_index(pend, aqs)})


async def runs_page(request: Request) -> Response:
    return await render(request, "runs.html", await runs_data(request))


async def partial_runs(request: Request) -> Response:
    """Bảng /runs (cùng bộ lọc query) — app.js tải lại khi SSE `/sse/runs` báo đổi (plan-reply-ux C8)."""
    sess = session_of(request)
    return ws(request).templates.TemplateResponse(request, "_runs_table.html", {**await runs_data(request), "csrf": sess.csrf if sess else ""})


async def runs_data(request: Request) -> dict[str, Any]:
    q = request.query_params
    params: dict[str, Any] = {"limit": int(q.get("limit") or 100)}
    if q.get("agent"):
        params["agent"] = q["agent"]
    want = q.get("status") or ""
    if want == "waiting_human":
        # "Chờ duyệt" = trạng thái HIỂN THỊ (khớp pill): gồm cả run đang chạy/xếp hàng có thao tác phá huỷ chờ duyệt (present.display_state)
        lists = await gather_ordered(*(rpc(request, "run.list", {**params, "status": s}) for s in P.LIVE_RUN))
        by_id = {r["id"]: r for rs in lists for r in rs or []}
        runs = sorted(by_id.values(), key=lambda r: str(r.get("queued_at") or ""), reverse=True)
    else:
        if want:
            params["status"] = want
        runs = await rpc(request, "run.list", params)
    agents = [a["id"] for a in await rpc(request, "agent.list", {})]
    idx = await need_idx(request) if any(P.is_live_run(r) for r in runs or []) else {}
    if any(r.get("status") in ("queued", "waiting_human") for r in runs or []):  # PR6 + D7 (chờ ngân sách sau duyệt): run xếp hàng vì model local (RAM của daemon) → "Chờ model local"
        try:
            idx = {**idx, "wait_run": (await rpc(request, "provider.waits") or {}).get("queue_wait") or {}}
        except RpcError:
            pass
    if want == "waiting_human":
        runs = [r for r in runs if P.run_state(r, idx) == "waiting_human"]
    return {"nav": "runs", "runs": runs, "agents": agents, "q": dict(q), "statuses": P.RUN_STATUS,
            "titles": await task_titles(request, runs), "idx": idx}


async def need_idx(request: Request, **flt: Any) -> dict[str, dict[str, str]]:
    """Chỉ mục việc đang chờ (approval + câu hỏi) cho trạng thái hiển thị thống nhất (`present.display_state`)."""
    try:
        aps = await rpc(request, "approval.list", {"limit": 500, **{k: v for k, v in flt.items() if v}}) or []
    except RpcError:
        aps = []
    return P.need_index(aps, await questions(request, "pending", **flt))


async def task_titles(request: Request, runs: list[dict[str, Any]]) -> dict[str, str]:
    """task_id → tiêu đề (để danh sách run hiện tiêu đề người đọc được thay vì prompt thô của hub)."""
    if not any(r.get("task_id") for r in runs or []):
        return {}
    try:
        return {t["id"]: t.get("title") or "" for t in await rpc(request, "task.list", {"limit": 1000}) or []}
    except RpcError:
        return {}


def replay_tx(events: list[dict[str, Any]]) -> P.Transcript:
    """Phát lại từ DB — cùng bộ gộp `P.Transcript` với luồng live (`_run_converter`), nên HTML cuối giống hệt.
    `.items` = danh sách phẳng; `.blocks()` = cây để vẽ (nhóm tool P1-2, subagent lồng P1-3)."""
    tx = P.Transcript()
    for ev in sorted(events, key=lambda e: (e.get("ts") or "", int(e.get("seq") or 0))):
        tx.feed(ev)
    return tx


def replay_items(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return replay_tx(events).items


async def _task_title(request: Request, tid: str | None) -> str | None:
    if not tid:
        return None
    try:
        return (await rpc(request, "task.get", {"id": tid}) or {}).get("title")
    except RpcError:
        return None


async def _agent_live(request: Request, aid: str) -> dict[str, Any] | None:
    """Dòng live của MỘT agent (`tui.agent_state`, chỉ truy vấn của agent đó) — daemon cũ chưa có thì rơi về `tui.snapshot`."""
    try:
        return ((await rpc(request, "tui.agent_state", {"id": aid})) or {}).get("agent")
    except RpcError as e:
        if e.code != METHOD_NOT_FOUND:
            raise
    snap = await rpc(request, "tui.snapshot")
    return next((r for r in snap.get("agents") or [] if r["id"] == aid), None)


async def _none() -> None:
    return None


async def _run_ctx(request: Request, rid: str, run: dict[str, Any] | None = None) -> dict[str, Any]:
    """`run` = bản `run.get` người gọi đã có (trang run) → không hỏi lại. Các lời gọi độc lập chạy đồng thời (plan-api-caching PR4)."""
    if run is None:
        run = await rpc(request, "run.get", {"id": rid})
    live_run = P.is_live_run(run)
    pend, title, live, rqs = await gather_ordered(
        rpc(request, "approval.list", {"run_id": run["id"]}),
        _task_title(request, run.get("task_id")),
        _agent_live(request, run["agent_id"]) if live_run else _none(),
        questions(request, "pending", run_id=run["id"]) if live_run else _none(),
    )
    pend = with_wait(pend)
    if title is not None:
        run["task_title"] = title
    tokens = P.tokens_of(run.get("usage"))
    if live and live.get("current_run_id") == run["id"]:
        tokens = live.get("run_tokens") or tokens
    # trạng thái hiển thị thống nhất: run đang chạy mà có thao tác chờ duyệt / câu hỏi chờ → "Chờ duyệt" / "Chờ bạn trả lời" (như /runs)
    state = P.run_state(run, P.need_index(pend, rqs or []))
    return {"run": run, "pend": pend, "tokens": tokens, "live": live, "run_disp": state}


async def run_page(request: Request) -> Response:
    rid = request.path_params["id"]
    run = await rpc(request, "run.get", {"id": rid, "events": True})
    events = run.pop("events", []) or []
    panel = request.query_params.get("panel") == "1"
    # plan-api-caching PR4: không hỏi lại run.get trong _run_ctx; các lời gọi độc lập chạy đồng thời
    status, ctx, runs, qs = await gather_ordered(
        rpc(request, "hub.status"),
        _run_ctx(request, run["id"], dict(run)),
        _none() if panel else rpc(request, "run.list", {"agent": run["agent_id"], "limit": 50}),
        _none() if panel else questions(request, "all", run_id=run["id"]),
    )
    epoch = status["epoch"]
    since = max([int(e.get("seq") or 0) for e in events if e.get("epoch") == epoch] or [0])
    if panel:
        # panel trượt bên phải của trang Điều phối (static/files.js, nút "Xem" của thẻ việc / "Đội đang làm gì"): chỉ phần diễn biến gần
        # nhất, không khung trang. Cùng bộ gộp + macro với trang run (chữ agent autoescape, chỉ md() đã cứng hoá là |safe).
        tx = replay_tx(events)
        P.mark_final(tx.items)
        blocks, _, hidden = P.page_blocks(tx.blocks())
        return ws(request).templates.TemplateResponse(request, "_run_panel.html", {**ctx, "items": blocks, "hidden": hidden},
                                                      headers={"Cache-Control": "no-store"})
    children = [r for r in (runs or []) if r.get("parent_run_id") == run["id"]]
    qs = qs or []
    tx = replay_tx(events)
    final_text = P.mark_final(tx.items)
    blocks, before, hidden = P.page_blocks(tx.blocks())  # P2: run dài → chỉ vẽ phần cuối + nút "Hiện các mục trước"
    return await render(request, "run.html", {**ctx, "nav": "runs", "items": blocks, "older": before, "older_n": hidden, "since": since, "epoch": epoch,
                                              "children": children, "run_questions": [q for q in qs if q["status"] in ("open", "with_manager")],
                                              "summary_dup": P.same_text(ctx["run"].get("summary"), final_text),
                                              "started_iso": P.iso_ts(ctx["run"].get("started_at") or ctx["run"].get("created_at"))})


async def partial_run_items(request: Request) -> Response:
    """P2: phần transcript TRƯỚC mốc `before` (seq của event tạo khối đầu tiên đang hiện) của run dài — cùng bộ gộp + macro với trang run
    (nhóm tool nguyên vẹn, subagent lồng). Cần đăng nhập như mọi trang (GuardMiddleware). Mốc không hợp lệ → 400."""
    rid = request.path_params["id"]
    try:
        before = int(request.query_params.get("before") or "")
    except ValueError:
        return Response("before phải là số", status_code=400)
    run = await rpc(request, "run.get", {"id": rid, "events": True})
    tx = replay_tx(run.pop("events", []) or [])
    P.mark_final(tx.items)
    blocks, more, hidden = P.page_blocks(tx.blocks(), before)
    return ws(request).templates.TemplateResponse(request, "_run_items.html", {"items": blocks, "before": more, "hidden": hidden, "run_id": run["id"]},
                                                  headers={"Cache-Control": "no-store"})


async def partial_run(request: Request) -> Response:
    ctx = await _run_ctx(request, request.path_params["id"])
    sess = session_of(request)
    # run đã xong + htmx đang poll → 286: htmx vẽ lần cuối rồi NGỪNG poll (trang không còn tải lại khi run kết thúc)
    done = request.headers.get("hx-request") == "true" and not P.is_live_run(ctx["run"])
    return ws(request).templates.TemplateResponse(request, "_run_bar.html", {**ctx, "csrf": sess.csrf if sess else ""}, status_code=286 if done else 200)


async def partial_run_result(request: Request) -> Response:
    """Thẻ Kết quả (+ nói tiếp, chỗ tải diff) khi run live vừa kết thúc — client thay vào chỗ ô steer, KHÔNG tải lại trang
    (giữ thinking live và các khối đang mở trong transcript). Run còn chạy → 204 (chưa có gì để thay)."""
    rid = request.path_params["id"]
    run = await rpc(request, "run.get", {"id": rid, "events": True})
    if P.is_live_run(run):
        return Response(status_code=204)
    final_text = P.mark_final(replay_items(run.pop("events", []) or []))
    sess = session_of(request)
    return ws(request).templates.TemplateResponse(request, "_run_result.html", {"run": run, "csrf": sess.csrf if sess else "", "oob": True,
                                                                               "summary_dup": P.same_text(run.get("summary"), final_text)})


async def inbox_page(request: Request) -> Response:
    """"Cần bạn": yêu cầu duyệt + câu hỏi chờ bạn + câu hỏi đang ở điều phối viên + task bị chặn không có câu hỏi."""
    # P1-8: việc đang chặn agent lên trước — approval đã quá hạn chờ (waiting_human) trước, rồi chờ lâu nhất trước
    pend = sorted(with_wait(await rpc(request, "approval.list", {"limit": 500})),
                  key=lambda a: (a.get("status") != "waiting_human", a.get("opened_at") or ""))
    qs = sorted(await questions(request, "pending"), key=lambda q: (not (q.get("task_id") or q.get("run_id")), q.get("created_at") or ""))
    try:
        blocked = await rpc(request, "task.list", {"status": "blocked", "limit": 100}) or []
    except RpcError:
        blocked = []
    asked = {q.get("task_id") for q in qs}
    blocked = [t for t in blocked if t.get("status") == "blocked" and t["id"] not in asked]
    recent = [q for q in await questions(request, "answered") if q.get("answered_at")][:8]
    from .filehub_pages import held_batches

    try:  # lô xoá hàng loạt trên Không gian số đang chờ người (run đang chạy hoặc đã kết thúc) — Cho xoá / Không xoá ngay tại đây
        batches = held_batches(await rpc(request, "filehub.lane_status"))
    except RpcError:
        batches = []
    held_task = {t: b["root_id"] for b in batches for t in b["tasks"]}
    return await render(request, "inbox.html", {"nav": "inbox", "pend": pend, "q_open": [q for q in qs if q["status"] == "open"],
                                                 "q_mgr": [q for q in qs if q["status"] == "with_manager"], "blocked": blocked, "recent": recent,
                                                 "batches": batches, "held_task": held_task})


async def approvals_page(request: Request) -> Response:
    pend = with_wait(await rpc(request, "approval.list", {"limit": 500}))
    hist = [a for a in await rpc(request, "approval.list", {"status": "all", "limit": 60}) if a.get("status") not in ("open", "waiting_human")]
    return await render(request, "approvals.html", {"nav": "approvals", "pend": sorted(pend, key=lambda a: a.get("opened_at") or ""), "hist": hist})


async def _tasks_board(request: Request) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Dữ liệu bảng kanban (dùng chung cho trang /tasks và partial /partials/tasks — cùng tham số team, all)."""
    q = request.query_params
    params: dict[str, Any] = {"limit": 500}
    if q.get("team"):
        params["team"] = q["team"]
    tasks = await rpc(request, "task.list", params)
    asking = {q.get("task_id"): q for q in await questions(request, "pending") if q.get("task_id")}
    for t in tasks:
        t["question"] = asking.get(t["id"])
    cols = {c: [t for t in tasks if t.get("status") == c] for c in P.TASK_COLUMNS}
    if not q.get("all"):
        cols["done"] = cols["done"][:15]
    return tasks, {"cols": cols, "q": dict(q)}


async def tasks_page(request: Request) -> Response:
    tasks, board = await _tasks_board(request)
    teams = await rpc(request, "team.list", {})
    agents = [a["id"] for a in await rpc(request, "agent.list", {})]
    open_tasks = [t for t in tasks if t.get("status") not in ("done", "archived")]
    return await render(request, "tasks.html", {"nav": "tasks", **board, "teams": teams, "agents": agents, "open_tasks": open_tasks})


async def partial_tasks(request: Request) -> Response:
    _, board = await _tasks_board(request)
    sess = session_of(request)
    return ws(request).templates.TemplateResponse(request, "_tasks_board.html", {**board, "csrf": sess.csrf if sess else ""})


async def _task_ctx(request: Request) -> dict[str, Any]:
    t = await rpc(request, "task.get", {"id": request.path_params["id"]})
    qs = await questions(request, "all", task_id=t["id"])
    return {"nav": "tasks", "t": t, "task_questions": [q for q in qs if q["status"] in ("open", "with_manager")]}


async def task_page(request: Request) -> Response:
    ctx = await _task_ctx(request)
    if request.query_params.get("panel") == "1":
        # panel trượt bên phải của trang Điều phối (static/files.js, link việc của thẻ việc / dải việc — plan-reply-ux-followups F3):
        # chỉ phần tóm tắt, không khung trang; thao tác ở trang đầy đủ.
        return ws(request).templates.TemplateResponse(request, "_task_panel.html", ctx, headers={"Cache-Control": "no-store"})
    return await render(request, "task.html", ctx)


async def partial_task(request: Request) -> Response:
    ctx = await _task_ctx(request)
    sess = session_of(request)
    return ws(request).templates.TemplateResponse(request, "_task_main.html", {**ctx, "csrf": sess.csrf if sess else "", "oob": True})


async def teams_page(request: Request) -> Response:
    teams = await rpc(request, "team.list", {"include_archived": True})
    agents = [{"id": a["id"], "name": a.get("name") or a["id"]} for a in await rpc(request, "agent.list", {})]
    return await render(request, "teams.html", {"nav": "teams", "teams": teams, "agents": agents})


async def learnings_page(request: Request) -> Response:
    q = request.query_params
    feed_types = ("learning.applied", "learning.rolled_back", "learning.eval_failed", "learning.deferred", "guard.blocked", "learning.canary", "learning.promoted")
    feed = [x for x in await rpc(request, "learn.feed", {"days": int(q.get("days") or 7), "limit": 300, **({"agent": q["agent"]} if q.get("agent") else {})})
            if x.get("type") in feed_types]
    ledger = await rpc(request, "learn.ledger", {"limit": 60, **({"agent": q["agent"]} if q.get("agent") else {})})
    golden = await rpc(request, "golden.list", {"all": True})
    golden_sugg = await rpc(request, "golden.suggestions", {"limit": 30})
    digest = await rpc(request, "digest.show", {})
    agents = await rpc(request, "agent.list", {})
    policy = await rpc(request, "learn.policy_get", {})
    agent_pol = (policy or {}).get("agents") or {}
    learn = [{"id": a["id"], "enabled": (agent_pol.get(a["id"]) or {}).get("enabled", True) if isinstance(agent_pol.get(a["id"]), dict) else True} for a in agents]
    return await render(request, "learnings.html", {"nav": "learnings", "feed": feed, "ledger": ledger, "golden": (golden or {}).get("tasks") or [],
                                                    "golden_sugg": golden_sugg or [],
                                                    "digest": digest or {}, "learn": learn, "policy": policy or {}, "q": dict(q), "agents": [a["id"] for a in agents]})


async def ledger_entry(request: Request) -> Response:
    e = await rpc(request, "learn.show", {"id": request.path_params["id"]})
    return await render(request, "ledger.html", {"nav": "learnings", "e": e})


async def costs_page(request: Request) -> Response:
    q = request.query_params
    days = int(q.get("days") or 7)
    from datetime import datetime, timedelta, timezone

    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    by_agent = await rpc(request, "report.cost", {"by": "agent", "since": since})
    by_day = await rpc(request, "report.cost", {"by": "day", "since": since})
    by_team = await rpc(request, "report.cost", {"by": "team", "since": since})
    by_account = await rpc(request, "report.cost", {"by": "account", "since": since})
    rep = await rpc(request, "report.get", {"since": since})
    snap = await rpc(request, "tui.snapshot")
    return await render(request, "costs.html", {"nav": "costs", "by_agent": by_agent, "by_day": by_day, "by_team": by_team, "by_account": by_account,
                                                "rep": rep, "days": days,
                                                "hub": snap.get("hub") or {}})


AUDIT_WEB_FILTERS = ("channel", "agent_id", "kind", "principal", "actor", "outcome", "req_id", "since", "until", "q", "before_id")


async def audit_page(request: Request) -> Response:
    """L5 (A7): lọc theo principal/actor/kết quả/mã yêu cầu/khoảng thời gian (`24h` hoặc ISO)/chuỗi con trong tóm tắt-đích, phân trang `before_id`,
    thẻ "Hoạt động theo người" (`audit.activity`). Chữ là dữ liệu: autoescape (không `|safe`)."""
    q = request.query_params
    try:
        limit = max(1, min(int(q.get("limit") or 200), 1000))
    except ValueError:
        limit = 200
    params: dict[str, Any] = {"limit": limit}
    for k in AUDIT_WEB_FILTERS:
        v = (q.get(k) or "").strip()
        if v:
            params[k] = v[:200]
    error = None
    try:
        rows = await rpc(request, "audit.list", params)
    except RpcError as e:
        rows, error = [], err_text(e)
    try:
        activity = await rpc(request, "audit.activity", {"days": 7})
    except RpcError:
        activity = None
    older = None
    if rows and len(rows) >= limit:
        nq = {k: v for k, v in params.items() if k not in ("before_id", "limit")}
        nq["before_id"] = min(int(r["id"]) for r in rows)
        from urllib.parse import urlencode

        older = "/audit?" + urlencode(nq)
    return await render(request, "audit.html", {"nav": "audit", "rows": rows, "q": dict(q), "activity": activity, "older": older, "error": error})


# ============================================================================ khu Cài đặt (layout 2 cột, tab /settings/<tab>)
# /settings = trang danh mục (điện thoại: danh sách → vào chi tiết; app.js chuyển link cũ /settings#<id> sang tab mới). Mỗi tab chỉ gọi đúng RPC
# nó cần. Nhóm cấu hình "notify" nằm ở tab Thông báo & kênh; khoá bảo mật chỉ xem ở tab Bảo mật & thiết bị.
async def settings_index(request: Request) -> Response:
    # dòng "Thông báo & kênh" mô tả theo trạng thái THẬT của hai kênh (hai RPC trạng thái trong RAM của daemon — rẻ)
    return await render(request, "settings/index.html", {"nav": "settings", "set_desc": {"settings_notifications": P.channels_summary(await chat_channels(request))}})


async def _gates_mode(request: Request) -> str:
    try:
        return await rpc(request, "config.get", {"key": "gates.mode"}) or "human"
    except RpcError:
        return "human"


async def _tab_safety(request: Request) -> dict[str, Any]:
    return {"estop": await rpc(request, "estop.get"), "gates": await _gates_mode(request)}


def _local(request: Request) -> bool:
    """Web đang dùng trên CHÍNH máy chạy hub → khoá bảo vệ sửa được (qua link public: chỉ xem)."""
    from .file_pages import is_local_request

    try:
        return is_local_request(request)
    except Exception:  # noqa: BLE001 — fail-closed: không xác định được = coi như public (chỉ xem)
        return False


async def _tab_accounts(request: Request) -> dict[str, Any]:
    status = await rpc(request, "hub.status")
    # khối "Tài khoản Claude" (web/account_pages.py) + công tắc connector (main #235) + thẻ ChatGPT (Codex)/Grok vẽ NGAY từ cache
    groups = _settings.view(await rpc(request, "config.get") or {})["groups"]
    acct = await _account_pages.accounts_ctx(request, status)
    rt = await _rt_account_pages.ctx(request)
    # lưới thẻ + popup (web/accounts_popup.py, plan-parallel-perf-mcp-accounts §D.4): thẻ mỗi loại, gợi ý đổi tài khoản, popup mở sẵn
    grid = await _accounts_popup.grid_ctx(request, status, acct, rt)
    return {"status": status, **acct, **rt, **grid,
            "conn_group": next((g for g in groups if g["id"] == "connectors"), None),
            "groups": [g for g in groups if g["id"] == "runtimes"], "cfg_local": _local(request)}


async def _tab_config(request: Request) -> dict[str, Any]:
    cfg = _settings.view(await rpc(request, "config.get") or {})  # danh mục khoá + kiểu ô (web/settings_schema.py)
    # khoá bảo vệ ở Bảo mật & thiết bị; runtime codex/grok ở Tài khoản AI; connector dưới khối connector (Tài khoản AI)
    return {"groups": [g for g in cfg["groups"] if g["id"] not in ("notify", "security", "runtimes", "connectors")], "cfg_local": _local(request)}


async def _tab_notifications(request: Request) -> dict[str, Any]:
    raw = await rpc(request, "config.get") or {}
    tg, sl = await gather_ordered(_telegram_pages.tab_status(request), _slack_pages.tab_status(request))  # trạng thái THẬT (+ diagnosis)
    groups = [g for g in _settings.view(raw)["groups"] if g["id"] == "notify"]
    nev = _notify_pages.ctx(raw, groups[0] if groups else None)  # "Nhận thông báo gì" (web/notify_pages.py) — hàng events theo kênh vào Nâng cao
    rows = [r for g in groups for r in g["rows"] if r["s"].key not in _settings.EVENT_KEYS]

    def _pick(prefix: str) -> list[dict[str, Any]]:
        return [r for r in rows if r["s"].key.startswith(prefix)]

    # thẻ kênh (plan-chat-setup-web §3.1): một trạng thái/kênh từ present.channel_state; cấu hình riêng kênh vào "Nâng cao" của thẻ
    chan_groups = {"telegram": {"id": "notify-telegram", "title": "Nâng cao — Telegram", "rows": _pick("notify.telegram.")},
                   "slack": {"id": "notify-slack", "title": "Nâng cao — Slack", "rows": _pick("notify.slack.")}}
    general = [{**g, "rows": [r for r in rows if not r["s"].key.startswith(("notify.telegram.", "notify.slack."))]} for g in groups]
    return {**nev, "tg": tg, "slack2": sl, "chans": channel_states(tg, sl), "chan_groups": chan_groups, "groups": general}


def channel_states(tg: dict[str, Any] | None, sl: dict[str, Any] | None) -> list[dict[str, Any]]:
    """[Telegram, Slack] theo `present.channel_state` — dùng chung cho thẻ kênh, trang Hoạt động, danh mục Cài đặt."""
    return [P.channel_state("telegram", tg), P.channel_state("slack", sl, webhook=bool((sl or {}).get("webhook")))]


async def chat_channels(request: Request) -> list[dict[str, Any]]:
    """Đọc `telegram.status` + `slack.status` (rẻ: trạng thái trong RAM của daemon) → trạng thái hiển thị hai kênh."""
    tg, sl = await gather_ordered(_telegram_pages.tab_status(request), _slack_pages.tab_status(request))
    return channel_states(tg, sl)


async def _tab_secrets(request: Request) -> dict[str, Any]:
    return {"secrets": await rpc(request, "secret.list")}


async def _tab_security(request: Request) -> dict[str, Any]:
    cfg = _settings.view(await rpc(request, "config.get") or {})
    return {"trusted": _devices_view(request), "groups": [g for g in cfg["groups"] if g["id"] == "security"], "cfg_local": _local(request)}


async def _tab_system(request: Request) -> dict[str, Any]:
    st = ws(request)
    return {"status": await rpc(request, "hub.status"), "integ": await rpc(request, "guard.integrity.status"),
            "web": {"host": st.host, "port": st.port, "sessions": len(st.auth.sessions)}}


async def _tab_static(request: Request) -> dict[str, Any]:
    return {}  # tab chỉ nạp lười partial (htmx) — không RPC lúc render


async def _tab_desktop(request: Request) -> dict[str, Any]:
    return {"desktop_dl": _desktop.DOWNLOADS}


SETTINGS_TABS: dict[str, Callable[[Request], Awaitable[dict[str, Any]]]] = {
    "safety": _tab_safety, "accounts": _tab_accounts, "config": _tab_config, "notifications": _tab_notifications, "secrets": _tab_secrets,
    "filehub": _tab_static, "security": _tab_security, "system": _tab_system, "backup": _tab_static, "support": _tab_static,
    "desktop": _tab_desktop,
}


async def settings_tab(request: Request) -> Response:
    tab = request.path_params["tab"]
    fn = SETTINGS_TABS.get(tab)
    if fn is None:
        raise HTTPException(404, "Không có mục cài đặt này")
    return await render(request, f"settings/{tab}.html", {"nav": f"settings_{tab}", **await fn(request)})


def _devices_view(request: Request) -> dict[str, Any]:
    """Khối "Thiết bị tin cậy" ở Cài đặt: danh sách (không hash/token), đánh dấu thiết bị đang dùng (cookie chỉ gửi trên host public)."""
    from datetime import datetime

    st = ws(request)
    if st.devices is None:
        return {"enabled": False, "rows": []}
    cur = DeviceStore.did_of(request.cookies.get(st.dev_cookie))

    def _t(v: Any) -> str:
        try:
            return datetime.fromtimestamp(float(v)).strftime("%d/%m/%Y %H:%M")
        except (TypeError, ValueError, OSError):
            return "—"

    rows = [{**r, "current": r["did"] == cur, "created": _t(r.get("created_at")), "expires": _t(r.get("expires_at")),
             "used": _t(r.get("last_used_at"))} for r in st.devices.list()]
    return {"enabled": bool(st.devices.cfg["enabled"]) and bool(st.public_origin) and st.portal is None, "rows": rows, "ttl_days": st.devices.cfg["ttl_days"],
            "max": st.devices.cfg["max_devices"], "here": st.devices_on(request.headers.get("host", ""))}


async def _device_revoke(request: Request, p: dict[str, Any]) -> dict[str, Any]:
    """Thu hồi MỘT thiết bị (cục bộ trong tiến trình web — file `auth/` không qua daemon) + huỷ phiên của nó + thông báo."""
    st = ws(request)
    if st.devices is None:
        raise RpcError(-32000, "tính năng thiết bị tin cậy không bật")
    pub = st.devices.revoke(p["did"])
    if pub is None:
        raise RpcError(-32000, f"không có thiết bị {p['did']}")
    st.auth.drop_device(p["did"])
    await _web_notify(request, "web.device_revoked", {"did": p["did"], "reason": "user", "ip": _ip(request), "ua_label": pub["ua_label"]})
    return pub


async def _device_revoke_all(request: Request, p: dict[str, Any]) -> dict[str, Any]:
    st = ws(request)
    if st.devices is None:
        raise RpcError(-32000, "tính năng thiết bị tin cậy không bật")
    dids = [r["did"] for r in st.devices.list()]
    n = st.devices.revoke_all()
    for did in dids:
        st.auth.drop_device(did)
    await _web_notify(request, "web.devices_revoked_all", {"count": n, "reason": "user", "ip": _ip(request)})
    return {"count": n}


def _did(f: FormData) -> str:
    v = _req(f, "did", "thiết bị")
    if DeviceStore.did_of(v + ".x") != v:
        raise ValueError("mã thiết bị không hợp lệ")
    return v


# ============================================================================ thao tác (POST /do/<tên>)
def _req(form: FormData, key: str, label: str | None = None) -> str:
    v = str(form.get(key) or "").strip()
    if not v:
        raise ValueError(f"thiếu {label or key}")
    return v


def _opt_float(form: FormData, key: str, label: str) -> float | None:
    return _num(form.get(key), float, label)


@dataclass
class Action:
    method: str
    build: Callable[[FormData], dict[str, Any]]
    ok: Callable[[dict[str, Any], FormData], str] | str
    confirm: Callable[[FormData], str] | str | None = None
    danger: bool = False
    audit: bool = True
    goto: Callable[[Any, FormData], str | None] | None = None
    note: str | None = None  # nhãn ô ghi chú trong hộp xác nhận (vd lý do từ chối)
    secret_fields: tuple[str, ...] = ()  # trường mang giá trị bí mật — KHÔNG đưa sang trang xác nhận
    call: Callable[[Request, dict[str, Any]], Awaitable[Any]] | None = None  # thao tác nhiều RPC (mặc định: một RPC `method`)
    step2: Callable[[FormData], str] | str | None = None  # bước 2 BẮT BUỘC (thao tác NỚI quyền) — trang xác nhận lần 2 nêu rõ hệ quả
    # ô người phải gõ (lại) Ở BƯỚC 2 — (tên, nhãn, kiểu input): passphrase không bao giờ đi qua trang xác nhận (`secret_fields`) nên được
    # nhập đúng ở POST cuối cùng; id gói gõ lại (web/transfer_pages.py)
    reenter: Callable[[FormData], list[tuple[str, str, str]]] | None = None
    # chữ bổ sung cho trang xác nhận, đọc từ DAEMON lúc xác nhận (vd danh sách tệp agent muốn xoá) — không lấy từ form
    preview: Callable[[Request, FormData], Awaitable[str]] | None = None


async def _config_set(request: Request, p: dict[str, Any]) -> Any:
    """`config.set` từ trang Cài đặt. `files.*` NỚI LỎNG (thêm đuôi được mở, bớt mẫu bí mật, bật tải qua cloud, tăng trần) chỉ nhận
    khi web dùng trên CHÍNH máy chạy hub — phiên qua link public chỉ được siết (docs/dev-notes/file-open.md)."""
    key = str(p.get("key") or "")
    if key in ("connectors.auto", "runtime.claude.connectors_auth"):
        from .file_pages import is_local_request

        if not is_local_request(request):
            try:
                old = await rpc(request, "config.get", {"key": key})
            except RpcError:
                old = None
            if _settings.connectors_loosens(key, old, p.get("value")):
                raise RpcError(-32003, "Bật connector chỉ đổi được khi dùng web trên chính máy chạy hub "
                                       "(hoặc `cfharness config set` trong terminal). Qua link public chỉ được tắt.")
    if key.startswith("files."):
        from ..config import get_path
        from ..fileview import loosens
        from .file_pages import is_local_request

        if not is_local_request(request):
            try:
                old = get_path(await rpc(request, "config.get") or {}, key)
            except KeyError:
                old = None
            if loosens(key, old, p.get("value")):
                raise RpcError(-32003, "Thay đổi này nới lỏng bảo vệ file — chỉ đổi được khi dùng web trên chính máy chạy hub "
                                       "(hoặc `cfharness config set` trong terminal). Qua link public chỉ được siết lại.")
    return await rpc(request, "config.set", p, audit=True)


PROTECTED_LOCAL_ONLY = ("Khoá bảo vệ chỉ đổi được khi dùng web trên CHÍNH máy chạy hub (không qua link public/tunnel) — "
                        "hoặc `cfharness config set` trong terminal.")


async def _config_set_protected(request: Request, p: dict[str, Any]) -> Any:
    """Khoá BẢO VỆ (settings_schema `protected`: guard, sandbox, hồ sơ phê duyệt, khung điều phối viên, runtime, web public…) — có thể
    nới lỏng lớp bảo vệ: CHỈ nhận khi web dùng trên chính máy chạy hub; qua link public bị từ chối (chỉ xem). Đã qua xác nhận 2 bước."""
    from .file_pages import is_local_request

    if not is_local_request(request):
        raise RpcError(-32003, PROTECTED_LOCAL_ONLY)
    return await rpc(request, "config.set", p, audit=True)


def _protected_step2(f: FormData) -> str:
    key, value = _settings.parse_form(f, protected=True)
    s = _settings.BY_KEY[key]
    return (f"Khoá bảo vệ «{s.label}» ({key}) → {_settings.show(value)}.\n\nThay đổi này có thể NỚI LỎNG lớp bảo vệ của hub "
            "(agent được làm nhiều hơn mà không hỏi bạn). Có hiệu lực ngay cho run mới, được ghi nhật ký kiểm toán. Chắc chắn đổi?")


def _run_goto(res: Any, form: FormData) -> str | None:
    rid = (res or {}).get("id") or (res or {}).get("run_id")
    return f"/runs/{rid}" if rid else None


def _slack_webhook(f: FormData) -> dict[str, Any]:
    url = _req(f, "webhook", "Webhook URL")
    if not url.startswith(SLACK_WEBHOOK_PREFIX) or any(c.isspace() for c in url):
        raise ValueError(f"Webhook URL phải bắt đầu bằng {SLACK_WEBHOOK_PREFIX}")
    return {"url": url}


async def _slack_connect(request: Request, p: dict[str, Any]) -> dict[str, Any]:
    """Lưu webhook vào secret store, bật `notify.slack.enabled` nếu đang tắt, rồi gửi tin thử. Mỗi bước là RPC có audit sẵn."""
    await rpc(request, "secret.set", {"name": SLACK_WEBHOOK_SECRET, "value": p["url"]}, audit=True)
    if await rpc(request, "config.get", {"key": "notify.slack.enabled"}) is False:
        await rpc(request, "config.set", {"key": "notify.slack.enabled", "value": True}, audit=True)
    return await rpc(request, "notify.test", {"text": ":white_check_mark: cfharness đã kết nối Slack — thông báo sẽ đến kênh này"}, audit=True)


NOTIFY_TEST_CHANNELS = {"slack_webhook": "Slack (webhook)", "slack": "Slack 2 chiều", "telegram": "Telegram"}


def _notify_test_params(f: FormData) -> dict[str, Any]:
    """"Gửi thử" (plan-chat-setup-web Q4): `channel=all` (mặc định) → mọi kênh đang bật; một kênh → đúng kênh đó. RPC `notify.test{channels}`
    (CLI `cfharness notify test` không đổi: không truyền `channels` = Slack một chiều như cũ)."""
    ch = str(f.get("channel") or "all")
    if ch != "all" and ch not in NOTIFY_TEST_CHANNELS:
        raise ValueError("kênh gửi thử không hợp lệ")
    return {"channels": "all" if ch == "all" else [ch]}


def _notify_test_line(ch: str, r: dict[str, Any]) -> str:
    label = NOTIFY_TEST_CHANNELS.get(ch, ch)
    if r.get("sent"):
        n = r.get("chats")
        return f"{label}: đã gửi" + (f" ({n} chat)" if isinstance(n, int) else "")
    return f"{label}: {'bỏ qua' if r.get('skipped') else 'lỗi'} — {one_line(r.get('reason') or '?', 160)}"


async def _notify_test(request: Request, p: dict[str, Any]) -> dict[str, Any]:
    r = await rpc(request, "notify.test", p, audit=True) or {}
    chans = r.get("channels") if isinstance(r.get("channels"), dict) else {}
    if not r.get("sent"):  # không kênh nào nhận được → báo lỗi (flash đỏ), nêu lý do từng kênh
        tried = {k: v for k, v in chans.items() if isinstance(v, dict) and not v.get("skipped")}
        if not tried:
            raise RpcError(-32000, "Chưa có kênh nào đang bật — kết nối Telegram hoặc Slack trước")
        raise RpcError(-32000, "Gửi thử chưa được: " + " · ".join(_notify_test_line(k, v) for k, v in tried.items()))
    return r


def _notify_test_ok(r: Any, f: FormData) -> str:
    chans = (r or {}).get("channels") or {}
    lines = [_notify_test_line(k, v) for k, v in chans.items() if isinstance(v, dict) and not v.get("skipped")]
    return "Gửi thử — " + " · ".join(lines) if lines else "Đã gửi tin thử"


def _slack_ok(r: Any, f: FormData) -> str:
    r = r or {}
    if r.get("sent"):
        return "Đã kết nối Slack — đã gửi tin thử, kiểm tra kênh bạn chọn lúc Install"
    return f"Đã lưu webhook nhưng gửi thử lỗi: {r.get('reason') or '?'} — kiểm tra lại URL rồi dán lại"


GATES_LABEL = {"human": "Người duyệt", "manager": "Điều phối viên duyệt", "off": "Tắt hết"}
GATES_DESC = {
    "human": "Mọi approval, task bị chặn chờ chủ, câu hỏi và xin phép đều chờ BẠN như trước.",
    "manager": "Điều phối viên quyết thay bạn MỌI approval (kể cả push/deploy), task bị chặn, câu hỏi và xin phép — có lý do + audit; "
               "chỉ approval của chính điều phối viên vẫn hỏi bạn.",
    "off": "Hub tự cho phép MỌI thao tác lẽ ra phải hỏi (forbidden/ESTOP/sandbox vẫn giữ); task bị chặn, câu hỏi, xin phép do điều phối viên quyết.",
}


def _gates_value(f: FormData) -> str:
    v = str(f.get("mode") or "")
    if v not in GATES_LABEL:
        raise ValueError("chế độ cổng không hợp lệ")
    return v


GRANT_FOR = {"": None, "8h": 8 * 3600, "24h": 24 * 3600, "7d": 7 * 86400, "30d": 30 * 86400}


def _grant_for(f: FormData) -> float | None:
    k = str(f.get("grant_for") or "")
    if k not in GRANT_FOR:
        raise ValueError("thời hạn không hợp lệ")
    return GRANT_FOR[k]


def _grant_ok(r: Any) -> str:
    g = (r or {}).get("rule_grant") or {}
    rel = f"; cho phép luôn {len(g['released'])} yêu cầu đang chờ cùng luật" if g.get("released") else ""
    return (f"Đã cho phép — từ nay {g.get('agent_id')} không bị hỏi lại luật {g.get('rule')}"
            + (f" tới {g['until']}" if g.get("until") else "") + rel)


ACTIONS: dict[str, Action] = {
    # ---- thiết bị tin cậy (web/devices.py): file `auth/` do tiến trình web ghi trực tiếp (`call=`), thông báo qua `web.notify`
    "device_revoke": Action("web.notify", lambda f: {"did": _did(f)}, lambda r, f: f"Đã thu hồi thiết bị {f.get('did')}",
                            confirm=lambda f: f"Thu hồi thiết bị tin cậy {f.get('did')}? Phiên đang mở trên thiết bị đó bị đăng xuất ngay.",
                            danger=True, audit=False, call=_device_revoke),
    "device_revoke_all": Action("web.notify", lambda f: {}, lambda r, f: f"Đã thu hồi {(r or {}).get('count', 0)} thiết bị tin cậy",
                                confirm="Thu hồi MỌI thiết bị tin cậy? Mọi phiên mở từ thiết bị tin cậy (kể cả trình duyệt này) bị đăng xuất ngay.",
                                danger=True, audit=False, call=_device_revoke_all),
    # ---- duyệt thao tác phá huỷ (FR-UI-04) — approval.* tự ghi audit theo `channel`
    "approve": Action("approval.approve", lambda f: {"id": _req(f, "id"), "channel": CHANNEL, "by": "user", "note": f.get("note") or None},
                      "Đã cho phép thao tác", confirm=lambda f: f"Cho phép agent thực hiện thao tác phá huỷ này MỘT lần?\n{f.get('preview') or ''}", audit=False),
    "approve_fp": Action("approval.approve", lambda f: {"id": _req(f, "id"), "channel": CHANNEL, "by": "user", "false_positive": True, "note": "báo nhầm (web)"},
                         "Đã cho phép và đánh dấu báo nhầm", confirm="Cho phép và đánh dấu đây là BÁO NHẦM của bộ phân loại?", audit=False),
    # "luôn cho phép" (LLM-2): luật hẹp do daemon dựng (`always_prepare`); LUÔN qua trang bước 2 nói rõ luật (dù không nặng)
    "approve_always": Action("approval.approve", lambda f: {"id": _req(f, "id"), "channel": CHANNEL, "by": "user", "always": True,
                                                            "note": "luôn cho phép (web)"},
                             lambda r, f: "Đã cho phép và tạo luật luôn cho phép " + str(((r or {}).get("always_rule") or {}).get("id") or ""),
                             confirm="Cho phép thao tác này VÀ tạo luật luôn cho phép (không hỏi lại thao tác y hệt)?", audit=False),
    # "luôn cho phép agent này theo luật này" (kể cả phá huỷ) — không hỏi lại; bước 2 BẮT BUỘC (approve2.html nhánh grant, chọn thời hạn)
    "approve_rule": Action("approval.approve", lambda f: {"id": _req(f, "id"), "channel": CHANNEL, "by": "user", "grant_rule": True,
                                                          "grant_for_s": _grant_for(f), "note": "luôn cho phép theo luật (web)"},
                           lambda r, f: _grant_ok(r), audit=False),
    "deny": Action("approval.deny", lambda f: {"id": _req(f, "id"), "channel": CHANNEL, "by": "user", "note": f.get("note") or None},
                   "Đã từ chối thao tác", confirm=lambda f: f"Từ chối thao tác này?\n{f.get('preview') or ''}", danger=True, audit=False,
                   note="Ghi chú cho agent (tuỳ chọn)"),
    # ---- câu hỏi của agent (UX) — question.* HUMAN_ONLY ở daemon, tự audit theo `_audit.channel=web`
    "question_answer": Action("question.answer", lambda f: _answer_params(f), "Đã gửi câu trả lời — agent sẽ làm tiếp"),
    "question_take": Action("question.escalate", lambda f: {"id": _req(f, "id"), "note": "người lấy về tự trả lời (web)", "channel": CHANNEL},
                            "Câu hỏi đã chuyển về bạn — trả lời ngay bên dưới"),
    "question_cancel": Action("question.cancel", lambda f: {"id": _req(f, "id"), "reason": "người huỷ từ web", "channel": CHANNEL}, "Đã huỷ câu hỏi",
                              confirm="Huỷ câu hỏi này? Agent sẽ không nhận được câu trả lời.", danger=True),
    # ---- run
    "run_start": Action("run.start", lambda f: {"agent": _req(f, "agent", "agent"), "prompt": _req(f, "prompt", "nội dung công việc"),
                                                **({"cwd": str(f.get("cwd")).strip()} if str(f.get("cwd") or "").strip() else {}),
                                                **({"budget_usd": b} if (b := _opt_float(f, "budget_usd", "Ngân sách")) is not None else {})},
                        lambda r, f: f"Đã giao việc cho {f.get('agent')} — run {r.get('id')}", goto=_run_goto),
    "run_continue": Action("run.continue", lambda f: {"id": _req(f, "id"), "prompt": _req(f, "prompt", "tin nhắn")},
                           lambda r, f: f"Đã gửi tiếp — run mới {r.get('id')}", goto=_run_goto),
    "run_resume": Action("run.resume", lambda f: {"id": _req(f, "id")}, lambda r, f: f"Đã tiếp tục — run mới {r.get('id')}", goto=_run_goto),
    "steer": Action("run.steer", lambda f: {"id": _req(f, "id"), "text": _req(f, "text", "nội dung chỉ đạo"), "channel": CHANNEL, "by": "user"},
                    lambda r, f: f"Đã gửi chỉ đạo (lần {r.get('steer_count')})"),
    "stop": Action("run.stop", lambda f: {"id": _req(f, "id")}, "Đã yêu cầu dừng run", confirm=lambda f: f"Dừng run {f.get('id')}? Agent sẽ ngừng việc đang làm.",
                   danger=True),
    "feedback": Action("feedback.record", lambda f: {"run_id": _req(f, "run_id"), "kind": _req(f, "kind"), "note": f.get("note") or None, "source": CHANNEL},
                       "Đã ghi nhận phản hồi — agent sẽ học từ đây"),
    # ---- agent
    "agent_pause": Action("agent.pause", lambda f: {"id": _req(f, "id")}, "Đã tạm dừng agent (không nhận việc mới)",
                          confirm=lambda f: f"Tạm dừng agent {f.get('id')}?"),
    "agent_resume": Action("agent.resume", lambda f: {"id": _req(f, "id")}, "Agent đã hoạt động lại",
                           confirm=lambda f: f"Cho agent {f.get('id')} hoạt động lại (nhận việc mới)?"),
    "agent_delete": Action("agent.delete", lambda f: {"id": _req(f, "id"), **({"detach_teams": True} if f.get("detach_teams") == "1" else {})},
                           lambda r, f: f"Đã chuyển agent {f.get('id')} vào thùng rác (khôi phục được)",
                           confirm=lambda f: f"Xoá agent {f.get('id')}? (xoá mềm — vào thùng rác, khôi phục được trong thời hạn giữ)"
                           + (" Agent sẽ được gỡ khỏi mọi team trước." if f.get("detach_teams") == "1" else ""), danger=True,
                           goto=lambda r, f: "/agents"),
    "agent_restore": Action("trash.restore", lambda f: {"id": _req(f, "id"), "kind": "agent"}, lambda r, f: f"Đã khôi phục agent {f.get('id')}",
                            confirm=lambda f: f"Khôi phục agent {f.get('id')} từ thùng rác (kèm cấu hình, quyền, MCP cũ)?",
                            goto=lambda r, f: f"/agents/{f.get('id')}"),
    "agent_revert": Action("agent.revert", lambda f: {"id": _req(f, "id"), "to": int(_req(f, "to", "revision"))},
                           lambda r, f: f"Đã đưa agent về cấu hình revision {f.get('to')}", confirm=lambda f: f"Đưa agent {f.get('id')} về cấu hình revision {f.get('to')}?"),
    # SEC §8: ngoại lệ sandbox localhost theo agent — HUMAN_ONLY, service tự ghi audit `guard.sandbox_override` theo `channel`
    "sandbox_localhost": Action("guard.sandbox.set", lambda f: {"id": _req(f, "id"), "allow_localhost": f.get("on") == "1", "by": "user", "channel": CHANNEL},
                                lambda r, f: f"Đã {'BẬT' if f.get('on') == '1' else 'tắt'} ngoại lệ localhost cho {f.get('id')} (áp dụng từ run kế tiếp)",
                                confirm=lambda f: (f"BẬT ngoại lệ sandbox cho agent {f.get('id')}?\nAgent sẽ được MỞ CỔNG và GỌI MỌI DỊCH VỤ trên máy này "
                                                   "(127.0.0.1/::1): DB/dev server cục bộ, cổng debug Chrome nếu đang mở… Chỉ người tắt được.")
                                if f.get("on") == "1" else f"Tắt ngoại lệ localhost cho agent {f.get('id')}?", danger=True, audit=False),
    "learn_toggle": Action("learn.policy_set", lambda f: {"key": f"agents.{_req(f, 'agent')}.enabled", "value": f.get("on") == "1", "parse": False},
                           lambda r, f: f"Đã {'bật' if f.get('on') == '1' else 'tắt'} tự học cho {f.get('agent')}",
                           confirm=lambda f: f"{'Bật' if f.get('on') == '1' else 'Tắt'} tự học cho agent {f.get('agent')}?"),
    # ---- task / team
    "task_create": Action("task.create", lambda f: {k: v for k, v in {"title": str(f.get("title") or "").strip(), "body": str(f.get("body") or ""),
                                                                    "assignee": str(f.get("assignee") or "").strip() or None, "team": str(f.get("team") or "").strip() or None,
                                                                    "parents": [str(x) for x in f.getlist("parents") if str(x).strip()],
                                                                    "priority": int(f.get("priority") or 0)}.items() if v not in (None, "", [])},
                          lambda r, f: f"Đã tạo task {r.get('id')}", goto=lambda r, f: f"/tasks/{r.get('id')}" if (r or {}).get("id") else None),
    "task_comment": Action("task.comment", lambda f: {"id": _req(f, "id"), "text": _req(f, "text", "bình luận"), "author": "human", "steer": f.get("steer") == "1"},
                           "Đã thêm bình luận"),
    "task_block": Action("task.block", lambda f: {"id": _req(f, "id"), "reason": f.get("reason") or "người chặn từ web"}, "Đã chặn task"),
    "task_unblock": Action("task.unblock", lambda f: {"id": _req(f, "id")}, "Đã gỡ chặn task"),
    "task_retry": Action("task.retry", lambda f: {"id": _req(f, "id")}, "Đã cho chạy lại task"),
    "task_archive": Action("task.archive", lambda f: {"id": _req(f, "id")}, "Đã lưu trữ task", confirm=lambda f: f"Lưu trữ task {f.get('id')}?", danger=True,
                           goto=lambda r, f: "/tasks"),
    "team_create": Action("team.create", lambda f: {"config": {"id": _req(f, "id", "id team"), "name": str(f.get("name") or "").strip() or None,
                                                               "charter": str(f.get("charter") or "")}}, lambda r, f: f"Đã tạo team {f.get('id')}"),
    "team_member": Action("team.member_set", lambda f: {"team": _req(f, "team"), "agent": _req(f, "agent"), "role": f.get("role") or "worker"},
                          lambda r, f: f"Đã thêm {f.get('agent')} vào team {f.get('team')}",
                          confirm=lambda f: f"Thêm {f.get('agent')} vào team {f.get('team')} với vai trò {f.get('role') or 'worker'}?"),
    "team_member_rm": Action("team.member_rm", lambda f: {"team": _req(f, "team"), "agent": _req(f, "agent")}, "Đã gỡ thành viên",
                             confirm=lambda f: f"Gỡ {f.get('agent')} khỏi team {f.get('team')}?", danger=True),
    "team_archive": Action("team.archive", lambda f: {"id": _req(f, "id")}, "Đã lưu trữ team", confirm=lambda f: f"Lưu trữ team {f.get('id')}?", danger=True),
    "team_restore": Action("team.restore", lambda f: {"id": _req(f, "id")}, "Đã khôi phục team"),
    "team_estop": Action("team.estop", lambda f: {"id": _req(f, "id"), "on": f.get("on") == "1", "stop_running": f.get("stop_running") == "1",
                                                  "reason": f.get("reason") or "web"},
                         lambda r, f: f"ESTOP team {f.get('id')}: {'BẬT' if f.get('on') == '1' else 'tắt'}",
                         confirm=lambda f: f"{'BẬT' if f.get('on') == '1' else 'Tắt'} dừng khẩn cấp cho team {f.get('id')}?", danger=True),
    # ---- học
    "learn_rollback": Action("learn.rollback", lambda f: {"id": _req(f, "id"), "reason": f.get("note") or "người rollback từ web", "chain": f.get("chain") == "1"},
                             lambda r, f: f"Đã rollback {f.get('id')}", confirm=lambda f: f"Rollback thay đổi học {f.get('id')}? Nội dung sẽ về bản trước.", danger=True,
                             note="Lý do (tuỳ chọn)"),
    "pin": Action("knowledge.pin", lambda f: {"agent": _req(f, "agent"), "target": _req(f, "target"), "ref": _req(f, "ref"), "on": f.get("on") == "1"},
                  lambda r, f: f"Đã {'ghim' if f.get('on') == '1' else 'bỏ ghim'} {f.get('target')}:{f.get('ref')}"),
    "golden_rm": Action("golden.rm", lambda f: {"id": _req(f, "id")}, "Đã xoá golden task (xoá mềm)", confirm=lambda f: f"Xoá golden task {f.get('id')}?", danger=True),
    "golden_restore": Action("golden.restore", lambda f: {"id": _req(f, "id")}, "Đã khôi phục golden task",
                             confirm=lambda f: f"Khôi phục golden task {f.get('id')}?"),
    "golden_from_run": Action("golden.from_run", lambda f: {"run_id": _req(f, "run_id")}, lambda r, f: f"Đã tạo golden task {(r or {}).get('id')} từ run",
                              confirm="Lấy run này làm golden task (bài kiểm tra chuẩn cho agent)?"),
    # đề xuất golden do hub tự đề xuất từ task done — NGƯỜI duyệt một chạm (RPC HUMAN_ONLY, audit kênh web)
    "golden_suggestion_approve": Action("golden.suggestion_approve", lambda f: {"id": _req(f, "id")},
                                        lambda r, f: f"Đã tạo golden task {(r or {}).get('golden_task_id')} từ đề xuất {f.get('id')}"),
    "golden_suggestion_reject": Action("golden.suggestion_reject", lambda f: {"id": _req(f, "id")}, lambda r, f: f"Đã bỏ đề xuất {f.get('id')}"),
    "digest_run": Action("digest.run", lambda f: {"no_send": True}, "Đã tạo bản tin học"),
    # ---- an toàn & cài đặt
    "estop": Action("estop.set", lambda f: {"on": f.get("on") == "1", "stop_running": f.get("stop_running") == "1", "reason": f.get("note") or "web"},
                    lambda r, f: "ESTOP đã BẬT — không run mới nào được chạy" if f.get("on") == "1" else "ESTOP đã tắt",
                    confirm=lambda f: "BẬT dừng khẩn cấp (ESTOP)? Không run mới nào được chạy" + (" và mọi run đang chạy sẽ bị dừng." if f.get("stop_running") == "1" else ".")
                    if f.get("on") == "1" else "Tắt ESTOP — cho phép chạy lại?", danger=True, note="Lý do (tuỳ chọn)"),
    # công tắc CHUNG mọi cổng chờ người (guard/profiles.gates_mode) — nới lỏng bảo vệ nên luôn hỏi xác nhận
    "gates_set": Action("config.set", lambda f: {"key": "gates.mode", "value": _gates_value(f)},
                        lambda r, f: f"Cổng duyệt: {GATES_LABEL[_gates_value(f)]}",
                        confirm=lambda f: f"Đổi cổng duyệt sang «{GATES_LABEL.get(str(f.get('mode')), '?')}»?\n{GATES_DESC.get(str(f.get('mode')), '')}",
                        danger=True),
    "config_set": Action("config.set", lambda f: dict(zip(("key", "value"), _settings.parse_form(f))),
                         lambda r, f: f"Đã đặt {f.get('key')} = {json.dumps((r or {}).get(f.get('key')), ensure_ascii=False)}",
                         confirm=lambda f: f"Đổi cấu hình {f.get('key')} thành '{_settings.show(_settings.parse_form(f)[1])}'?", call=_config_set),
    "config_set_protected": Action("config.set", lambda f: dict(zip(("key", "value"), _settings.parse_form(f, protected=True))),
                                   lambda r, f: f"Đã đổi khoá bảo vệ {f.get('key')}",
                                   confirm=lambda f: f"Đổi khoá bảo vệ {f.get('key')} thành '{_settings.show(_settings.parse_form(f, protected=True)[1])}'?",
                                   step2=_protected_step2, danger=True, call=_config_set_protected),
    "secret_set": Action("secret.set", lambda f: {"name": _req(f, "name", "tên secret"), "value": _req(f, "value", "giá trị")},
                         lambda r, f: f"Đã lưu secret {r.get('name')} (giá trị không bao giờ hiển thị lại)",
                         confirm=lambda f: f"Lưu secret {f.get('name')}? Nếu đã có secret cùng tên, giá trị cũ bị GHI ĐÈ.", danger=True, secret_fields=("value",)),
    "secret_rm": Action("secret.rm", lambda f: {"name": _req(f, "name")}, lambda r, f: f"Đã xoá secret {f.get('name')}", confirm=lambda f: f"Xoá secret {f.get('name')}?",
                        danger=True),
    "notify_test": Action("notify.test", _notify_test_params, _notify_test_ok, call=_notify_test),
    "slack_connect": Action("secret.set", _slack_webhook, _slack_ok, secret_fields=("webhook",), call=_slack_connect,
                            confirm=f"Lưu Slack webhook vào secret {SLACK_WEBHOOK_SECRET}? Nếu đã có, URL cũ bị GHI ĐÈ.", danger=True),
    "auth_reset": Action("auth.reset", lambda f: {}, "Đã xoá cờ 'claude chưa đăng nhập' — run sẽ chạy lại"),
}


def _answer_params(f: FormData) -> dict[str, Any]:
    keys = [str(x) for x in f.getlist("keys") if str(x).strip()]
    text = str(f.get("text") or "").strip()
    if not keys and not text:
        raise ValueError("chọn một phương án hoặc nhập câu trả lời")
    return {"id": _req(f, "id"), "keys": keys, "text": text or None, "channel": CHANNEL}


def carry(form: FormData) -> list[tuple[str, str]]:
    """Trường form mang sang trang xác nhận — KHÔNG BAO GIỜ gồm csrf/khoá phiên (khoá không được nằm trong HTML)."""
    return [(k, v) for k, v in form.multi_items() if k not in ("csrf", "confirm", "confirm2", KEY_FIELD) and isinstance(v, str)]


HEAVY_EXTRA = ("file",)


def heavy_approval(ap: dict[str, Any], classes: list[str] | tuple[str, ...]) -> bool:
    from ..notify.telegram import is_heavy

    return is_heavy(ap, tuple(classes or ()) + HEAVY_EXTRA)


@dataclass
class Plan:
    """Quyết định của cổng thao tác (`plan_action`) — dùng chung cho web 2D (`do_action`) và cảnh 3D (`/office/do`, web/office.py).

    `step`: `invalid` (form thiếu/sai — `error`), `error` (RPC đọc lỗi / không đủ điều kiện — `error`), `confirm` (chưa `confirm=yes` —
    `message`, `fields`, `danger`, `note`), `step2` (bước 2 chưa `confirm2=yes` — `kind` heavy|always|grant, `ap`, `fields`), `go` (được làm — `params`)."""

    step: str
    act: Action
    params: dict[str, Any] | None = None
    error: str | None = None
    message: str | None = None
    fields: list[tuple[str, str]] | None = None
    kind: str | None = None
    ap: dict[str, Any] | None = None


async def plan_action(request: Request, name: str, form: FormData, act: Action) -> Plan:
    """Cổng thao tác: dựng tham số → xác nhận (`confirm=yes`) → bước 2 (`confirm2=yes`) cho duyệt nặng / luôn cho phép / cho phép theo luật.
    KHÔNG gọi RPC ghi nào; chỉ trả `go` khi mọi bước đã qua. Không bao giờ nới: thêm điều kiện ở đây là áp cho cả 2D lẫn 3D."""
    try:
        params = act.build(form)
    except ValueError as e:
        return Plan("invalid", act, error=f"Chưa đủ thông tin: {e}")
    if act.confirm and form.get("confirm") != "yes":
        msg = act.confirm(form) if callable(act.confirm) else act.confirm
        fields = [(k, v) for k, v in carry(form) if k not in act.secret_fields]  # giá trị secret không vào HTML
        if act.preview is not None:
            try:
                extra = await act.preview(request, form)
            except (RpcError, DaemonUnavailable, OSError):
                extra = ""
            msg = msg + ("\n\n" + extra if extra else "")
        # ô bí mật không đi qua trang xác nhận: thao tác có `reenter` hỏi lại ở BƯỚC 2 (không cần nhập lại ở Cài đặt)
        return Plan("confirm", act, params, message=msg + ("\n(Nhập lại giá trị ở trang Cài đặt và tích ô xác nhận.)" if act.secret_fields and not act.reenter else ""),
                    fields=fields)
    if act.step2 and form.get("confirm2") != "yes":
        # thao tác nới quyền (vd gỡ tài nguyên bảo vệ — web/perm_pages.py): bước 2 nêu rõ hệ quả, như "luôn cho phép"
        return Plan("step2", act, params, kind="generic", message=act.step2(form) if callable(act.step2) else act.step2,
                    fields=[(k, v) for k, v in carry(form) if k not in act.secret_fields])  # giá trị secret không vào HTML (cả bước 2)
    if name == "approve_always" and form.get("confirm2") != "yes":
        # bước 2 BẮT BUỘC: trang nói rõ luật sẽ tạo (agent + tool + dấu vân tay / agent + host) — `always_offer` do daemon tính
        try:
            ap = await rpc(request, "approval.get", {"id": params["id"]})
        except RpcError as e:
            return Plan("error", act, params, error=err_text(e))
        if not ap.get("always_offer"):
            return Plan("error", act, params, error=f"Yêu cầu {ap.get('id')} không đủ điều kiện 'luôn cho phép' — chỉ cho phép một lần")
        return Plan("step2", act, params, kind="always", ap=ap, fields=carry(form))
    if name == "approve_rule" and form.get("confirm2") != "yes":
        try:
            ap = await rpc(request, "approval.get", {"id": params["id"]})
        except RpcError as e:
            return Plan("error", act, params, error=err_text(e))
        if not ap.get("matched_rule"):
            return Plan("error", act, params, error=f"Yêu cầu {ap.get('id')} không có luật để cho phép luôn — chỉ cho phép một lần")
        return Plan("step2", act, params, kind="grant", ap=ap, fields=[(k, v) for k, v in carry(form) if k != "grant_for"])
    if name in ("approve", "approve_fp") and form.get("confirm2") != "yes":
        # thao tác phá huỷ NẶNG (tài nguyên bảo vệ / lớp trong notify.telegram.confirm_classes + file) → bước 2, như Telegram (WT-5/6)
        try:
            ap = await rpc(request, "approval.get", {"id": params["id"]})
            classes = await rpc(request, "config.get", {"key": "notify.telegram.confirm_classes"}) or []
        except RpcError as e:
            return Plan("error", act, params, error=err_text(e))
        if heavy_approval(ap, classes):
            return Plan("step2", act, params, kind="heavy", ap=ap, fields=carry(form))
    return Plan("go", act, params)


async def do_action(request: Request) -> Response:
    _, form = await post_guard(request)
    name = request.path_params["name"]
    act = ACTIONS.get(name)
    if act is None:
        raise HTTPException(404, "Không có thao tác này")
    back = safe_next(form.get("next"), "/")
    plan = await plan_action(request, name, form, act)
    if plan.step in ("invalid", "error"):
        return flash_redirect(request, back, "error", plan.error)
    if plan.step == "confirm":
        return await render(request, "confirm.html", {"message": plan.message, "fields": plan.fields, "action": f"/do/{name}", "danger": act.danger,
                                                      "back": back, "note": act.note})
    if plan.step == "step2" and plan.kind == "generic":
        return await render(request, "confirm.html", {"message": plan.message, "fields": [*(plan.fields or []), ("confirm2", "yes")], "action": f"/do/{name}",
                                                      "danger": True, "back": back, "note": None, "heading": "Xác nhận lần 2",
                                                      "reenter": act.reenter(form) if act.reenter else []})
    if plan.step == "step2":
        ap = plan.ap or {}
        ctx = {"a": ap, "view": P.action_view(ap), "fields": plan.fields, "action": f"/do/{name}", "back": back}
        if plan.kind == "always":
            ctx["always"] = ap["always_offer"]
        elif plan.kind == "grant":
            ctx["grant"] = True
        return await render(request, "approve2.html", ctx)
    params = plan.params or {}
    try:
        res = await act.call(request, params) if act.call else await rpc(request, act.method, params, audit=act.audit)
    except RpcError as e:
        return flash_redirect(request, back, "error", err_text(e))
    msg = act.ok(res, form) if callable(act.ok) else act.ok
    dest = (act.goto(res, form) if act.goto else None) or back
    if request.headers.get("hx-request"):
        sess = session_of(request)
        if sess:
            sess.flash("ok", msg)
        return Response(status_code=204, headers={"HX-Redirect": dest})
    return flash_redirect(request, dest, "ok", msg)


# ============================================================================ SSE
def _sse(obj: dict[str, Any]) -> str:
    data = json.dumps(obj, ensure_ascii=False)
    return f"data: {data}\n\n"


async def _stream(request: Request, params: dict[str, Any], convert: Callable[[dict[str, Any]], list[dict[str, Any]]], *,
                  stamp: bool = False) -> AsyncIterator[str]:
    """`stamp`: gắn `ets` (ts của event, ISO) vào message CUỐI của mỗi event → static/perf.js đo độ trễ giao event (perf-monitor.md)."""
    st = ws(request)
    q: asyncio.Queue = asyncio.Queue(maxsize=20_000)
    sub = subscribe(st.client, params)

    async def pump() -> None:
        try:
            async for msg in sub:
                await q.put(msg)
                if "end" in msg:
                    break
        except Exception as e:  # best-effort: lỗi gửi cho trình duyệt dạng end.reason (daemon tắt, run không có…)
            await q.put({"end": {"reason": err_text(e)}})
        finally:
            await q.put(None)

    task = asyncio.create_task(pump())
    try:
        yield "retry: 3000\n\n"
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), HEARTBEAT_S)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            if msg is None:
                yield _sse({"t": "end", "reason": "closed"})
                break
            if "subscribed" in msg:
                info = msg["subscribed"] or {}
                # epoch: client nối lại gửi kèm since+epoch; daemon đổi epoch (khởi động lại) → phát lại từ đầu (since=0)
                yield _sse({"t": "hello", "truncated": bool(info.get("truncated")), "epoch": info.get("epoch")})
                continue
            if "end" in msg:
                yield _sse({"t": "end", "reason": (msg["end"] or {}).get("reason") or "closed"})
                break
            outs = convert(msg)
            if stamp and outs and isinstance(outs[-1], dict) and isinstance(msg.get("ts"), str):
                outs[-1] = {**outs[-1], "ets": msg["ts"]}
            for out in outs:
                yield _sse(out)
    finally:
        sub.close()
        task.cancel()


PART_EVERY_S = 0.25  # P1-1: markdown của khối đang chạy chữ render lại tối đa mỗi 250 ms…
PART_EVERY_CHARS = 400  # …hoặc khi đã thêm từng này ký tự
PART_MAX = 8000  # khối dài hơn → thôi gửi `part` (client vẫn nối chữ thô; message.complete thay bằng bản cuối)


def run_status_line(ev: dict[str, Any]) -> dict[str, Any] | None:
    """P2: dòng trạng thái kiểu Claude Code ở đáy transcript live ("✳ Đang nghĩ… 12s · 3.4k token"). Message
    `{t:"status", state, label}` (state: think|tool|wait) hoặc `{t:"status", think_tokens}` (ước lượng token suy nghĩ, `reasoning.progress`).
    Không bao giờ có HTML — client gán textContent; số giây do client đếm từ lúc run bắt đầu, token lấy từ `stats.out`."""
    t = ev.get("type")
    p = ev.get("payload") or {}
    sub = bool(ev.get("subagent_id"))
    if t == "turn.start" and not sub:
        return {"t": "status", "state": "think", "label": "Đang nghĩ…"}
    if t == "reasoning.progress" and not sub and isinstance(p.get("estimated_tokens"), (int, float)):
        return {"t": "status", "think_tokens": "~" + P.fmt_tokens(p["estimated_tokens"])}
    if t == "tool.generating":
        return {"t": "status", "state": "tool", "label": ("Subagent · " if sub else "") + f"Đang soạn lệnh {P.short_tool(str(p.get('name') or '?'))}…"}
    if t == "tool.start":
        inp = p.get("input") if isinstance(p.get("input"), dict) else None
        v = P.tool_view(str(p.get("name") or "?"), inp, summary=str(p.get("args_preview") or ""))
        label = " ".join(x for x in (v.get("verb"), v.get("target")) if x)[:100]
        return {"t": "status", "state": "tool", "label": ("Subagent · " if sub else "") + label + "…"}
    if t == "tool.complete" and not sub:
        return {"t": "status", "state": "think", "label": "Đang nghĩ…"}
    if t == "approval.waiting_human":
        return {"t": "status", "state": "wait", "label": "Chờ duyệt…"}
    if t == "approval.open":
        return {"t": "status", "state": "wait", "label": "Chờ duyệt…"}
    if t == "question.open" or t == "question.escalated":
        return {"t": "status", "state": "wait", "label": "Chờ câu trả lời…"}
    if t in ("approval.resolved", "question.answered"):
        return {"t": "status", "state": "think", "label": "Đang nghĩ…"}
    return None


def _run_converter(templates: Jinja2Templates, clock: Callable[[], float] = time.monotonic,
                   prime: list[dict[str, Any]] | None = None) -> Callable[[dict[str, Any]], list[dict[str, Any]]]:
    """event → message SSE của trang run. Hợp đồng (client `txAppend` trong app.js):
    - `{t:"delta", k:"text"|"reasoning", text}`: chữ thô nối bằng textContent;
    - `{t:"part", k:"text", html}` (P1-1): markdown của CẢ khối đang chạy chữ do server render (`P.md`, có điều tiết) — client thay
      nội dung khối bằng HTML này rồi tiếp tục nối delta sau nó;
    - `{t:"item", kind, dom, html, parent?, heads?}`: HTML server vẽ. `parent` = id khung chứa (nhóm `grp-…` hoặc tool cha `tool-…`);
      `heads` = [{dom, html}] các khung NGOÀI → TRONG (bản rỗng/chỉ tiêu đề) để tạo nhóm còn thiếu + cập nhật tiêu đề (P1-2/P1-3).
    `prime` = các event trang đã vẽ sẵn (≤ since): nạp vào bộ gộp mà KHÔNG phát gì → tool.complete live vẫn gộp với tool.start cũ
    (giữ input/đích), tool mới nối vào đúng nhóm đang có trên trang, mục subagent tìm được tool cha."""
    mod = templates.env.get_template("_items.html").module
    txm = templates.env.get_template("_transcript.html").module
    tx = P.Transcript()  # cùng bộ gộp với replay_items: tool.complete giữ input/diff/chip của tool.start, steer.ack → ✓ …
    for pev in sorted(prime or [], key=lambda e: (e.get("ts") or "", int(e.get("seq") or 0))):
        tx.feed(pev)
    buf = {"text": "", "at": 0.0, "sent": 0}

    def head(h: dict[str, Any]) -> dict[str, Any]:
        html = txm.tx_group(h, True) if h.get("kind") == "group" else txm.tx_tool(h, True)
        return {"dom": h.get("dom"), "html": str(html)}

    def conv(ev: dict[str, Any]) -> list[dict[str, Any]]:
        t = ev.get("type")
        p = ev.get("payload") or {}
        if t in ("message.delta", "reasoning.delta"):
            if ev.get("subagent_id"):
                return []
            text = p.get("text") or ""
            out_d: list[dict[str, Any]] = [{"t": "delta", "k": "text" if t == "message.delta" else "reasoning", "text": text, "seq": ev.get("seq")}]
            if t == "reasoning.delta":
                if buf["text"]:  # suy nghĩ mới sau chữ trả lời → client mở khối mới; khối chữ sau đó cũng là khối mới
                    buf.update(text="", sent=0)
                return out_d
            buf["text"] += text
            n = len(buf["text"])
            now = clock()
            if n <= PART_MAX and (now - buf["at"] >= PART_EVERY_S or n - buf["sent"] >= PART_EVERY_CHARS):
                buf.update(at=now, sent=n)
                out_d.append({"t": "part", "k": "text", "html": P.md(buf["text"]), "seq": ev.get("seq")})
            return out_d
        out: list[dict[str, Any]] = []
        s = P.stats_of(ev)
        if s:
            out.append({"t": "stats", **s})
        st = run_status_line(ev)
        if st:
            out.append(st)
        nodes = tx.nodes
        items = tx.feed(ev)
        if tx.nodes != nodes or (t == "message.complete" and not ev.get("subagent_id")):
            buf.update(text="", sent=0)  # client cũng mở khối chữ mới khi có khối cấp ngoài mới (txAppend)
        for it in items:
            msg: dict[str, Any] = {"t": "item", "kind": it["kind"], "dom": it.get("dom"), "seq": ev.get("seq"), "html": str(mod.item(tx.tree(it)))}
            heads = tx.heads(it)
            if heads:
                msg["parent"] = heads[-1]["dom"]
                msg["heads"] = [head(h) for h in heads]
            out.append(msg)
        if t in ("approval.open", "approval.waiting_human", "approval.resolved", "user.message", "steer.ack") or (t or "").startswith(("run.", "question.")):
            out.append({"t": "refresh"})
        return out

    return conv


async def sse_run(request: Request) -> Response:
    rid = request.path_params["id"]
    q = request.query_params
    since, epoch = int(q.get("since") or 0), q.get("epoch") or None
    params = {"run_id": rid, "since_seq": since, "epoch": epoch, "level": "detail", "until_run_end": True}
    prime: list[dict[str, Any]] = []
    if since:  # trang đã vẽ các event ≤ since — nạp lại vào bộ gộp live (xem _run_converter)
        try:
            evs = (await rpc(request, "run.get", {"id": rid, "events": True}) or {}).get("events") or []
        except RpcError:
            evs = []
        prime = [e for e in evs if not (str(e.get("epoch")) == str(epoch) and int(e.get("seq") or 0) > since)]
    return StreamingResponse(_stream(request, params, _run_converter(ws(request).templates, prime=prime), stamp=True), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


OVERVIEW_DIRTY_PREFIXES = ("run.", "approval.", "question.", "task.", "agent.", "team.", "hub.", "estop.", "manager.")


def overview_dirty(ev: dict[str, Any]) -> bool:
    """Event (mức summary) có thể đổi bảng Hoạt động (trạng thái agent, việc chờ, chi phí) không — hàm thuần. Rộng tay: thừa chỉ tốn
    một lần tải lại đã gom loạt; thiếu thì poll dự phòng 30 s bù."""
    t = ev.get("type") or ""
    return t.startswith(OVERVIEW_DIRTY_PREFIXES) and t != "task.background"


async def sse_firehose(request: Request) -> Response:
    mod = ws(request).templates.env.get_template("_items.html").module

    def conv(ev: dict[str, Any]) -> list[dict[str, Any]]:
        it = P.activity_item(ev)
        out = [{"t": "line", "html": str(mod.line(it))}] if it else []
        if overview_dirty(ev):
            out.append({"t": "dirty"})  # app.js gom loạt rồi tải lại #overview (thay poll 3 s — plan-api-caching PR5)
        return out

    st = await rpc(request, "hub.status")
    params = {"level": "summary", "since_seq": max(0, int(st.get("last_seq") or 0) - 300), "epoch": st.get("epoch")}
    return StreamingResponse(_stream(request, params, conv, stamp=True), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# Bảng Công việc realtime (docs/dev-notes/tasks-realtime.md): chỉ báo "vẽ lại", trình duyệt gom loạt rồi tải /partials/tasks
TASK_REFRESH_RUN_EVENTS = frozenset({"run.started", *TERMINAL_RUN_EVENTS})


def tasks_refresh(ev: dict[str, Any], task_ids: frozenset[str] | None = None) -> bool:
    """Event có làm đổi thẻ/cột trên bảng Công việc (hoặc trang một task khi có `task_ids`) không — hàm thuần."""
    t = ev.get("type") or ""
    tid = ev.get("task_id") or (ev.get("payload") or {}).get("task_id")
    if t.startswith("task.") and t != "task.background":  # task.background = tool Task của claude (detail), không phải task hub
        hit = True
    elif t.startswith("question.") or t in TASK_REFRESH_RUN_EVENTS:  # câu hỏi/run chỉ liên quan khi gắn task (chi phí, "chờ bạn")
        hit = tid is not None
    else:
        return False
    return hit and (task_ids is None or tid in task_ids)


# /runs realtime (plan-reply-ux C8): cùng mẫu /sse/tasks — chỉ báo "vẽ lại", không mang dữ liệu event
RUNS_REFRESH_EVENTS = frozenset({"run.queued", "run.started", "run.resumed", "run.resume_deferred", *TERMINAL_RUN_EVENTS,
                                 "approval.open", "approval.waiting_human", "approval.resolved"})


def runs_refresh(ev: dict[str, Any], agent: str | None = None) -> bool:
    """Event có làm đổi một dòng của /runs không (hàm thuần). Event kết thúc run chỉ nhận `source=="hub"`; `agent` = bộ lọc trang."""
    t = ev.get("type") or ""
    if t in TERMINAL_RUN_EVENTS and ev.get("source", "hub") != "hub":
        return False
    if t in RUNS_REFRESH_EVENTS or (t.startswith("question.") and ev.get("run_id")):
        return agent is None or ev.get("agent_id") == agent
    return False


async def sse_runs(request: Request) -> Response:
    agent = request.query_params.get("agent") or None

    def conv(ev: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"t": "refresh"}] if runs_refresh(ev, agent) else []

    st = await rpc(request, "hub.status")
    params = {"level": "summary", "since_seq": int(st.get("last_seq") or 0), "epoch": st.get("epoch")}
    return StreamingResponse(_stream(request, params, conv, stamp=True), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


async def sse_tasks(request: Request) -> Response:
    ids = frozenset(x for x in (request.query_params.get("task") or "").split(",") if x) or None

    def conv(ev: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"t": "refresh"}] if tasks_refresh(ev, ids) else []

    st = await rpc(request, "hub.status")  # không phát lại: trang vừa vẽ (hoặc nối lại → client tự tải lại một lần)
    params = {"level": "summary", "since_seq": int(st.get("last_seq") or 0), "epoch": st.get("epoch")}
    return StreamingResponse(_stream(request, params, conv, stamp=True), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ============================================================================ lỗi
async def http_error(request: Request, exc: Exception) -> Response:
    code = getattr(exc, "status_code", 500)
    detail = getattr(exc, "detail", "Lỗi")
    if request.url.path.startswith(("/sse/", "/partials/")) or request.url.path.startswith(GuardMiddleware.API) or request.method != "GET":
        return PlainTextResponse(str(detail), status_code=code)
    st = ws(request)
    return st.templates.TemplateResponse(request, "error.html", {"code": code, "message": detail, "htmx": HTMX, "badge": {}, "csrf": "", "flashes": [], "nav": ""},
                                         status_code=code)


async def rpc_error(request: Request, exc: Exception) -> Response:
    msg = err_text(exc)
    code = (404 if isinstance(exc, RpcError) and exc.code == -32004 else
            503 if isinstance(exc, (DaemonUnavailable, OSError)) or (isinstance(exc, RpcError) and exc.code == METHOD_NOT_FOUND) else 400)
    if request.url.path.startswith(("/sse/", "/partials/")) or request.url.path.startswith(GuardMiddleware.API):
        return PlainTextResponse(msg, status_code=code)
    st = ws(request)
    sess = session_of(request)
    return st.templates.TemplateResponse(request, "error.html", {"code": code, "message": msg, "htmx": HTMX, "badge": {"down": code == 503},
                                                                 "csrf": sess.csrf if sess else "", "flashes": [], "nav": ""}, status_code=code)


async def favicon(request: Request) -> Response:
    return RedirectResponse("/static/favicon.svg", status_code=301)


# ============================================================================ dựng app
def _manager_routes() -> list[Any]:
    from .manager import routes as _r

    return _r()


def _debug_routes() -> list[Any]:
    from .debug_pages import routes as _r  # /logs, /trace/{id} — công cụ debug (L6, docs/dev-notes/plan-logging.md B6)

    return _r()


def _extra_routes() -> list[Any]:
    from . import extra_pages as _x  # lịch chạy, tìm kiếm hội thoại, diff/revert run, sức khoẻ (+ thao tác vào ACTIONS)

    _x.register_actions(ACTIONS, Action, _req)
    return _x.routes()


def _office_routes() -> list[Any]:
    from .office import routes as _r  # /office, /office/state, /sse/office — chế độ 3D (docs/dev-notes/office-3d.md)

    return _r()


def _skill_routes() -> list[Any]:
    from .skill_pages import routes as _r  # /skills… — quản lý skill (RPC knowledge.skill_*), web/skill_pages.py

    return _r()


def _memory_routes() -> list[Any]:
    from .memory_pages import routes as _r  # /memory… — xem + quản lý memory và graph memory, web/memory_pages.py

    return _r()


def _perm_routes() -> list[Any]:
    from . import perm_pages as _pp  # /permissions — "Quyền đã cấp" (grant/trust/luôn cho phép/sandbox/tài nguyên bảo vệ)

    _pp.register_actions(ACTIONS, Action, _req)
    return _pp.routes()


def _systems_routes() -> list[Any]:
    from . import systems_pages as _sp  # /systems — "Hệ thống ngoài" (app + job launchd, systems/; docs/dev-notes/systems.md)

    _sp.register_actions(ACTIONS, Action, _req)
    return _sp.routes()


def _mcp_routes() -> list[Any]:
    from .mcp_pages import routes as _r

    return _r()


_STATIC_V: dict[str, tuple[float, str]] = {}
STATIC_V_TTL_S = 2.0  # macro icon() gọi cho MỖI icon (~30/trang, ~70 µs/stat trên Windows) → nhớ ngắn; sửa tệp thấy sau ≤ 2 s


def static_url(name: str) -> str:
    """`/static/<name>?v=<mtime>` — đổi tệp là đổi URL, trình duyệt không dùng lại bản cũ trong cache."""
    now = time.monotonic()
    hit = _STATIC_V.get(name)
    if hit and now - hit[0] < STATIC_V_TTL_S:
        return hit[1]
    try:
        v = format(int((HERE / "static" / name).stat().st_mtime), "x")
        url = f"/static/{name}?v={v}"
    except OSError:
        url = f"/static/{name}"
    _STATIC_V[name] = (now, url)
    return url


class TimedTemplates(Jinja2Templates):
    """Jinja2Templates đo thời gian render (Starlette render ngay trong `TemplateResponse`) → phân rã request (perf.py)."""

    def TemplateResponse(self, *args: Any, **kw: Any) -> Any:  # noqa: N802 - tên API của Starlette
        from ..perf import note_render

        t0 = time.perf_counter()
        try:
            return super().TemplateResponse(*args, **kw)
        finally:
            note_render((time.perf_counter() - t0) * 1000.0)


def make_templates() -> Jinja2Templates:
    t = TimedTemplates(directory=str(HERE / "templates"))
    env = t.env
    env.autoescape = True
    env.globals.update({"ai_choices": AI_LABELS, "agent_ai": agent_ai,
                        "agent_status": P.agent_status, "run_status": P.run_status, "task_status": lambda s: P.TASK_STATUS.get(s or "", (s or "—", "muted")),
                        "is_live_run": P.is_live_run, "action_view": P.action_view, "wait_reason": P.wait_reason, "tokens_of": P.tokens_of, "TASK_COLUMNS": P.TASK_COLUMNS,
                        "question_view": P.question_view, "run_title": P.run_title, "static": static_url, "cut_note": P.cut_note,
                        "run_state": P.run_state, "agent_state": P.agent_state, "board_columns": P.board_columns, "run_kind": P.run_kind,
                        "destructive_why": P.destructive_why, "provider_badge": P.provider_badge, "privacy_badge": P.privacy_badge})
    env.filters.update({"cost": P.fmt_cost, "tok": P.fmt_tokens, "dur": P.fmt_dur, "ts": P.fmt_ts, "ago": P.ago, "waited": P.waited, "first": P.first_line,
                        "tool": P.short_tool, "md": lambda s: Markup(P.md(s)), "usd": lambda v: "—" if v is None else f"${float(v):.4f}",
                        "j": lambda v: json.dumps(v, ensure_ascii=False, indent=2, default=str), "iso": P.iso_ts, "avatar": P.avatar_tone,
                        "fpaths": P.mentioned_paths, "pname": P.path_name})
    return t


def create_app(paths: HubPaths, *, auth: WebAuth | None = None, host: str = "127.0.0.1", port: int = 8765, name: str = WEB_HOST,
               public_origin: str | None = None, ip_header: str = "x-forwarded-for", limiter: LoginLimiter | None = None,
               trusted_devices: dict[str, Any] | None = None, web_cfg: dict[str, Any] | None = None) -> Starlette:
    """`public_origin` (đã kiểm bằng `public.parse_public_origin`) = `web.public_origin` do CLI đọc qua RPC `config.get` lúc khởi động;
    `trusted_devices` = nhánh `web.trusted_devices` (web/devices.py)."""
    from .public import parse_public_origin

    state = WebState(paths=paths, auth=auth or WebAuth(), host=host, port=port,
                     client=AsyncHubClient(paths.socket, channel=CHANNEL, timeout=60.0, cred="web", client_meta=WEB_CLIENT.get),
                     templates=make_templates(), name=name, public_origin=parse_public_origin(public_origin), ip_header=ip_header,
                     limiter=limiter or LoginLimiter(), totp=TotpStore(paths), devices=DeviceStore(paths, trusted_devices))
    state.auth.device_ok = state.devices.valid if state.devices is not None else None
    # plan-studio-portal S2: `web_cfg` = nhánh `web` của config; login_mode=portal → đăng nhập qua cổng (web/portal.py). Local → None.
    state.portal = _portal.PortalWeb.from_cfg(web_cfg, paths)
    if state.portal is not None:
        if not state.public_origin:
            raise ValueError("web.login_mode=portal cần web.public_origin (địa chỉ https của Studio)")
        state.auth.portal_ok = state.portal.revocations.ok if state.portal.revocations is not None else None
    routes = [
        Route("/", home),
        Route("/activity", overview),
        Route("/login", login, methods=["GET", "POST"]),
        Route("/enroll", enroll, methods=["GET", "POST"]),
        Route("/logout", logout, methods=["POST"]),
        *([Route(_portal.LOGIN_PATH, _portal.login_portal, methods=["GET", "POST"])] if state.portal is not None else []),
        Route("/favicon.ico", favicon),
        Route("/partials/overview", partial_overview),
        Route("/agents", agents_page),
        Route("/agents/new", agent_new),
        Route("/agents/create", agent_create, methods=["POST"]),
        Route("/agents/{id}", agent_page),
        Route("/agents/{id}/edit", agent_edit),
        Route("/agents/{id}/save", agent_update, methods=["POST"]),
        Route("/runs", runs_page),
        Route("/runs/{id}", run_page),
        Route("/partials/run/{id}", partial_run),
        Route("/partials/run/{id}/result", partial_run_result),
        Route("/partials/run/{id}/items", partial_run_items),
        Route("/inbox", inbox_page),
        Route("/approvals", approvals_page),
        Route("/tasks", tasks_page),
        Route("/tasks/{id}", task_page),
        Route("/partials/tasks", partial_tasks),
        Route("/partials/runs", partial_runs),
        Route("/partials/task/{id}", partial_task),
        Route("/teams", teams_page),
        Route("/learnings", learnings_page),
        Route("/learnings/{id}", ledger_entry),
        *_mcp_routes(),  # /mcp: danh sách MCP chỉ đọc theo tài khoản claude; URL cũ /mcp/... → /mcp (web/mcp_pages.py)
        Route("/costs", costs_page),
        Route("/audit", audit_page),
        *_debug_routes(),  # /logs "Nhật ký hệ thống" + /trace/{id} — chỉ đọc (web/debug_pages.py, L6)
        Route("/settings", settings_index),
        *_accounts_popup.routes(),  # /settings/accounts/m/<popup> — popup tài khoản AI (lưới thẻ, PR-D3) + URL cũ (TRƯỚC /settings/{tab})
        Route("/settings/{tab}", settings_tab),
        Route("/do/{name}", do_action, methods=["POST"]),
        Route("/sse/run/{id}", sse_run),
        Route("/sse/firehose", sse_firehose),
        Route("/sse/tasks", sse_tasks),
        Route("/sse/runs", sse_runs),
        *_manager_routes(),
        *_extra_routes(),
        *_perm_routes(),
        *_systems_routes(),
        *_office_routes(),
        *_skill_routes(),
        *_memory_routes(),
        *_slack_pages.routes(),  # /settings/notifications/slack + /partials/slack/pending — trang Slack (stepper 4 bước)
        *_telegram_pages.routes(),  # /settings/notifications/telegram + /partials/telegram/pending — wizard Telegram
        *_update_pages.routes(),  # /update, /partials/update — nút "Cập nhật hệ thống"
        *_rt_account_pages.routes(),  # /partials/runtime-accounts — thẻ tài khoản ChatGPT (Codex) / Grok
        *_filehub_pages.routes(),  # /partials/filehub[/lane] + /filehub/open — thẻ "Không gian số" ở Cài đặt (filehub/)
        *_backup_pages.routes(),  # /partials/backup — thẻ "Sao lưu" ở Cài đặt (backup.py)
        *_provider_pages.routes(),  # /partials/provider — thẻ "Model local" (Ollama) ở Cài đặt → Tài khoản AI (provider_rpc.py)
        *_support_pages.routes(),  # /partials/support + /support + tải gói một lần — "Gói chẩn đoán" (support_bundle.py, L7)
        *_transfer_pages.routes(),  # /hub-transfer — xuất/nhập toàn bộ hub (hub_transfer_web.py, web/transfer_pages.py)
        *_inbox_pages.routes(),  # /team-inbox — "Việc được giao" từ Team user (team_inbox.py)
        *_admin_pages.routes(),  # /admin/overview — "Tổng quan máy" (chỉ đọc, admin_overview.py)
        *_desktop.routes(),  # /.well-known/cfharness.json + /app/badge — app desktop (web/desktop.py, docs/dev-notes/desktop-app.md)
        *_file_pages.routes(),  # /files/view|raw|open — xem/mở file agent đã thao tác (web/file_pages.py, docs/dev-notes/file-open.md)
        *_perf_pages.routes(),  # /perf "Hiệu năng", /perf.json, POST /perf/beacon — đo hiệu năng (web/perf_pages.py, perf-monitor.md)
        Mount("/static", app=StaticFiles(directory=str(HERE / "static")), name="static"),
    ]
    app = Starlette(routes=routes, exception_handlers={HTTPException: http_error, RpcError: rpc_error, DaemonUnavailable: rpc_error})
    app.state.web = state
    app.add_middleware(GzipMiddleware)  # TRONG cùng: HTML/JS/CSS/JSON nén khi trình duyệt nhận gzip
    app.add_middleware(GuardMiddleware, state=state)
    app.add_middleware(_perf_pages.PerfMiddleware, state=state)  # NGOÀI cùng: đo cả Guard; Server-Timing (web/perf_pages.py)
    return app


# M7 MGR-UI: thao tác ghi của trang Điều phối (manager_set / manager_unset) — module manager dùng lại helper của app
from . import manager as _mgr  # noqa: E402

_mgr.register_actions(ACTIONS, Action, _req)

# Wizard Slack 2 chiều (P5): slack2_setup / pair / allow / revoke / test / disable + khối ở Cài đặt
from . import slack_pages as _slack_pages  # noqa: E402

_slack_pages.register_actions(ACTIONS, Action, _req)

# Wizard Telegram (docs/dev-notes/plan-chat-setup-web.md PR1): tg_setup / pair / allow / allow_confirm / revoke / test / disable + trang riêng
from . import telegram_pages as _telegram_pages  # noqa: E402

_telegram_pages.register_actions(ACTIONS, Action, _req)

# "Nhận thông báo gì" (notify_events.py, plan-chat-setup-web PR4): notify_events = một preset cho cả Slack + Telegram
from . import notify_pages as _notify_pages  # noqa: E402

_notify_pages.register_actions(ACTIONS, Action, _req)

# Tài khoản Claude (docs/dev-notes/plan-claude-accounts.md): account_use / rename / rm / check / login_* / add_token + khối ở Cài đặt
from . import account_pages as _account_pages  # noqa: E402

_account_pages.register_actions(ACTIONS, Action, _req)

# MCP tầng hub (mcp_client/hub_layer.py): hub_mcp_add / update / rm / enable / disable / sync → RPC mcp.hub_* (HUMAN_ONLY) — trang /mcp
from . import mcp_pages as _mcp_pages  # noqa: E402

_mcp_pages.register_actions(ACTIONS, Action, _req)

# Tài khoản ChatGPT (Codex) / Grok (runtime/accounts.py): rtacct_login / cancel / logout / refresh / config + thẻ ở Cài đặt → Tài khoản
from . import runtime_account_pages as _rt_account_pages  # noqa: E402

_rt_account_pages.register_actions(ACTIONS, Action, _req)
# Lưới thẻ + popup Tài khoản AI (PR-D3): chỉ GET + RPC đọc; ghi vẫn qua các ACTIONS ở trên
from . import accounts_popup as _accounts_popup  # noqa: E402

# Nút "Cập nhật hệ thống" (updater.py): update_start + thẻ ở đầu Cài đặt, trang /update
from . import update_pages as _update_pages  # noqa: E402

_update_pages.register_actions(ACTIONS, Action, _req)

# Thẻ "Sao lưu" (backup.py): backup_create + /partials/backup; khôi phục chỉ hiện lệnh CLI
from . import backup_pages as _backup_pages  # noqa: E402

_backup_pages.register_actions(ACTIONS, Action, _req)

# Thẻ "Model local" (plan-local-models PR6): provider_test / enable / disable / model / lan_on (bước 2) / lan_off + /partials/provider
from . import provider_pages as _provider_pages  # noqa: E402

_provider_pages.register_actions(ACTIONS, Action, _req)

# Thẻ "Gói chẩn đoán" (support_bundle.py, L7): support_create / support_create_raw (bước 2) + tải về bằng link một lần
from . import support_pages as _support_pages  # noqa: E402

_support_pages.register_actions(ACTIONS, Action, _req)

# "Chuyển hub sang máy khác" (hub_transfer_web.py): hub_export / hub_import (bước 2 bắt buộc, passphrase chỉ ở bước 2) / hub_unfreeze
from . import transfer_pages as _transfer_pages  # noqa: E402

_transfer_pages.register_actions(ACTIONS, Action, _req)

# Thẻ "Không gian số — cổng cfharness" (filehub/): khoá cổng, thư mục chung, lô xoá đang giữ, cây mồ côi + link "Mở trên Không gian số"
from . import filehub_pages as _filehub_pages  # noqa: E402

_filehub_pages.register_actions(ACTIONS, Action, _req)

# Quản trị máy (admin_overview.py, admin_rpc.py): /admin/overview|users|alerts|audit (nhóm cfharness-admin) + /machine (phía user);
# ghi DUY NHẤT = ESTOP admin (admin_estop_on|off, có xác nhận); chính sách chỉ hiện lệnh sudo
from . import admin_pages as _admin_pages  # noqa: E402

_admin_pages.register_actions(ACTIONS, Action, _req)
# "Việc được giao" (Team user của Super Admin Console): /inbox + inbox_accept|reject|submit — team_inbox.py
from . import inbox_pages as _inbox_pages  # noqa: E402

_inbox_pages.register_actions(ACTIONS, Action, _req)
# Xem/mở file agent đã thao tác (chip file): /files/view, /files/raw, POST /files/open — RPC file.read|file.open của daemon
from . import file_pages as _file_pages  # noqa: E402

__all__ = ["create_app", "ACTIONS", "agent_changes", "replay_items", "WebState", "urlencode"]
