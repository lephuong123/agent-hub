"""Web cổng đăng nhập của MỘT hệ (Starlette, chỉ loopback sau tunnel riêng của hệ) — plan-studio-portal §2.2, §3, §4, §5.1–5.4, Q1, Q11.

Định tuyến theo Host (`HostRouter`, pure ASGI):
- `<zone>` (tên gốc, vd `trungtamdhs.com`) → trang giới thiệu TĨNH + nút "Đăng nhập" (không phiên, không form).
- `<portal_host>` (`hub.<zone>`) → ứng dụng cổng: đăng nhập Google/mật khẩu, `/start`, tạo Studio, vào Studio (handoff), Tài khoản, `/admin`.
- Host loopback → CHỈ `/healthz`. Host khác → 421.

Lớp bảo vệ mọi request của cổng:
- Cookie phiên `__Host-cfh_<hệ>` (Secure, HttpOnly, SameSite=Lax, Path=/); cookie quản trị riêng `cfh_<hệ>_admin` (Path=/admin, SameSite=Strict
  — `__Host-` không đặt được Path, Q11). DB chỉ giữ sha256 của mã phiên.
- POST: `Origin` == origin cổng, `Sec-Fetch-Site` (nếu có) == same-origin, CSRF HMAC gắn phiên (hoặc cookie tiền phiên `__Host-cfh_<hệ>_pre`).
- CSP `'self'` (không script/style inline); NGOẠI LỆ có chủ đích: trang tạo Studio khi bật Turnstile (script + khung từ
  `challenges.cloudflare.com`) và trang vào Studio (`form-action` thêm đúng `https://<slug>.<zone>`). `Referrer-Policy:
  strict-origin-when-cross-origin` (form POST tự gửi sang Studio phải mang `Origin` của cổng — S2).
- IP người dùng: `CF-Connecting-IP` CHỈ khi peer là loopback (cloudflared), còn lại = peer.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .. import __version__
from . import security as S
from .members import mask_email
from .oidc import GoogleOidc, OidcError
from .service import ROLE_VI, PortalError, PortalService
from .turnstile import SCRIPT_ORIGIN, SCRIPT_URL, Turnstile

log = logging.getLogger("cfharness.portal.web")

HERE = Path(__file__).parent
LOOPBACK = ("127.0.0.1", "::1", "localhost")
PRE_TTL_S = 2 * 3600
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'; object-src 'none'")
HEADERS = {
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Strict-Transport-Security": "max-age=31536000",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Cross-Origin-Opener-Policy": "same-origin",
}
# trang vẫn mở khi tài khoản còn phải đổi mật khẩu tạm (must_change_pw)
MUST_CHANGE_OK = ("/password/new", "/logout", "/logged-out", "/static/", "/terms", "/privacy")
MEMBER_TOAST = {"revoked": "Đã thu hồi lời mời.", "role": "Đã đổi vai trò.", "removed": "Đã gỡ khỏi Studio.",
                "gone": "Người này không còn trong Studio.", "owner": "Bạn đã là Chủ Studio.",
                "transfer_cancelled": "Đã huỷ đề nghị chuyển quyền sở hữu."}
NOTICE_FALLBACK = ("removed", "demoted", "deleted", "locked")
ERR_TEXT = {
    "google_cancel": "Chưa đăng nhập bằng Google xong. Bạn có thể thử lại — chưa có gì thay đổi.",
    "blocked": "{realm} không nhận đăng ký mới bằng {email}.",
    "unverified": "Email Google này chưa được xác minh. Xác minh ở Google rồi thử lại.",
    "rate_limited": "Không tạo được tài khoản lúc này. Hãy thử lại sau hoặc liên hệ quản trị hệ.",
    "account_locked": "Quản trị hệ đã tạm khoá tài khoản này. Liên hệ quản trị hệ để biết thêm.",
    "pending": "Tài khoản này chưa kích hoạt. Mở link kích hoạt quản trị hệ đã gửi cho bạn.",
    "google_off": "Đăng nhập bằng Google chưa được bật ở {realm}. Dùng tài khoản do quản trị cấp.",
    "session": "Phiên đăng nhập đã hết. Đăng nhập lại để tiếp tục.",
    "form": "Biểu mẫu đã hết hạn. Tải lại trang rồi thử lại.",
    "sub_mismatch": "Email {email} đã gắn với một tài khoản Google khác. Đăng nhập bằng đúng tài khoản Google đó, hoặc nhờ quản trị hệ kiểm tra.",
}
SLUG_ERR = {
    "empty": "Cần địa chỉ Studio.", "short": "Địa chỉ cần ít nhất 3 ký tự.", "long": "Địa chỉ dài tối đa 40 ký tự.",
    "chars": "Chỉ dùng chữ thường không dấu, số và dấu gạch ngang.", "dash": "Không bắt đầu/kết thúc bằng dấu gạch ngang, không hai gạch liền nhau.",
    "reserved": "\"{slug}\" là tên dành riêng của {realm}. Chọn tên khác.",
    "taken": "Địa chỉ này đã có Studio khác dùng. Chọn một gợi ý hoặc thêm chữ:",
}


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    if peer in LOOPBACK:
        cf = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf and len(cf) <= 64 and all(c in "0123456789abcdefABCDEF.:" for c in cf):
            return cf
    return (peer or "?")[:64]


def hhmm(ts: float | None) -> str:
    return time.strftime("%H:%M", time.localtime(ts)) if ts else ""


def ddmmyyyy(ts: float | None) -> str:
    return time.strftime("%d/%m/%Y %H:%M", time.localtime(ts)) if ts else ""


def initials(name: str | None) -> str:
    parts = [p for p in (name or "").split() if p]
    if not parts:
        return "?"
    return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")).upper()


# ============================================================================ ASGI: định tuyến Host + header an toàn
class SecurityHeaders:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def _send(msg: dict) -> None:
            if msg["type"] == "http.response.start":
                hs = list(msg.get("headers") or [])
                have = {k.lower() for k, _ in hs}
                for k, v in HEADERS.items():
                    if k.lower().encode() not in have:
                        hs.append((k.lower().encode(), v.encode()))
                if b"content-security-policy" not in have:
                    hs.append((b"content-security-policy", CSP.encode()))
                if b"cache-control" not in have:
                    hs.append((b"cache-control", b"no-store"))
                msg = {**msg, "headers": hs}
            await send(msg)

        await self.app(scope, receive, _send)


class HostRouter:
    def __init__(self, *, portal_host: str, zone: str, portal: Any, landing: Any) -> None:
        self.portal_host, self.zone, self.portal, self.landing = portal_host.lower(), zone.lower(), portal, landing

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] == "lifespan":
            await self.portal(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        host = ""
        for k, v in scope.get("headers") or []:
            if k == b"host":
                host = v.decode("latin-1").lower()
                break
        name = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
        if name == self.portal_host:
            await self.portal(scope, receive, send)
        elif name == self.zone:
            await self.landing(scope, receive, send)
        elif name in ("127.0.0.1", "localhost", "[::1]") and scope.get("path") == "/healthz":
            await PlainTextResponse("ok")(scope, receive, send)
        else:
            await PlainTextResponse("Misdirected Request", status_code=421)(scope, receive, send)


# ============================================================================ ứng dụng cổng
class PortalWeb:
    def __init__(self, svc: PortalService, *, oidc: GoogleOidc | None = None, turnstile: Turnstile | None = None,
                 background: bool = True, tick_s: float = 60.0) -> None:
        self.svc = svc
        self.cfg = svc.cfg
        self.realm = svc.cfg.id
        self.cookie = f"__Host-cfh_{self.realm}"
        self.pre_cookie = f"__Host-cfh_{self.realm}_pre"
        self.oidc_cookie = f"__Host-cfh_{self.realm}_oidc"
        self.admin_cookie = f"cfh_{self.realm}_admin"
        self.origin = svc.origin
        self.oidc = oidc or GoogleOidc(client_id=lambda: svc.setting("google.client_id"), client_secret=lambda: svc.secret("google.client_secret"),
                                       redirect_uri=self.origin + "/auth/google/callback", states=svc.store, clock=svc.clock)
        self.turnstile = turnstile or Turnstile(site_key=lambda: svc.setting("turnstile.site_key"), secret=lambda: svc.secret("turnstile.secret"))
        self.background = background
        self.tick_s = tick_s
        self.env = Environment(loader=FileSystemLoader(str(HERE / "templates")), autoescape=select_autoescape(["html"]))
        self.env.filters.update(hhmm=hhmm, date=ddmmyyyy, initials=initials, role_vi=lambda r: ROLE_VI.get(r, r))
        logo = HERE / "static" / f"realm-{self.realm}.svg"
        self.logo = f"/static/realm-{self.realm}.svg" if logo.exists() else None

    # ------------------------------------------------------------------ dựng app
    def build(self) -> Any:
        r = self.routes()
        portal = Starlette(routes=r, lifespan=self._lifespan)
        landing = Starlette(routes=[Route("/", self.landing), Mount("/static", StaticFiles(directory=str(HERE / "static")), name="ls"),
                                    Route("/{rest:path}", self.landing_other)])
        return SecurityHeaders(HostRouter(portal_host=self.cfg.portal_host, zone=self.cfg.zone, portal=portal, landing=landing))

    def routes(self) -> list[Any]:
        R = Route
        return [
            R("/", self.home), R("/login", self.login, methods=["GET", "POST"]), R("/logout", self.logout, methods=["POST"]),
            R("/logged-out", self.logged_out), R("/auth/google/start", self.google_start), R("/auth/google/callback", self.google_callback),
            R("/password/new", self.password_new, methods=["GET", "POST"]), R("/password/forgot", self.forgot, methods=["GET", "POST"]),
            R("/password/reset", self.reset, methods=["GET", "POST"]), R("/start", self.start),
            R("/invites/{iid}/accept", self.invite_accept, methods=["POST"]), R("/studios/new", self.create, methods=["GET", "POST"]),
            R("/studios/check", self.slug_check), R("/studios/{sid}/progress", self.progress), R("/studios/{sid}/progress.json", self.progress_json),
            R("/studios/{sid}/retry", self.retry, methods=["POST"]), R("/studios/{sid}/cancel", self.cancel, methods=["POST"]),
            R("/capacity/notify", self.capacity_notify, methods=["POST"]), R("/s/{slug}", self.enter),
            R("/s/{slug}/status.json", self.enter_status), R("/account", self.account_page),
            R("/account/sessions/revoke", self.session_revoke, methods=["POST"]), R("/account/logout-all", self.logout_all, methods=["POST"]),
            R("/account/password", self.account_password, methods=["POST"]), R("/terms", self.terms), R("/privacy", self.terms),
            R("/healthz", lambda req: PlainTextResponse("ok")),
            *self.member_routes(),
            R("/admin/activate", self.admin_activate, methods=["GET", "POST"]), R("/admin/login", self.admin_login, methods=["GET", "POST"]),
            R("/admin/logout", self.admin_logout, methods=["POST"]), R("/admin", self.admin_home), R("/admin/accounts", self.admin_accounts),
            R("/admin/accounts/new", self.admin_issue, methods=["GET", "POST"]),
            R("/admin/accounts/{aid}/state", self.admin_state, methods=["POST"]),
            R("/admin/accounts/{aid}/reset", self.admin_reset, methods=["POST"]), R("/admin/studios", self.admin_studios),
            R("/admin/blocklist", self.admin_blocklist, methods=["GET", "POST"]),
            Mount("/static", StaticFiles(directory=str(HERE / "static")), name="static"),
        ]

    @contextlib.asynccontextmanager
    async def _lifespan(self, app: Any):  # noqa: ANN201
        task = asyncio.create_task(self._loop(), name="portal.tick") if self.background else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.svc.tick)
            except Exception:  # vòng nền không được chết vì một lượt lỗi (admind tạm vắng, DB bận) — log kèm traceback
                log.warning("vòng nền portal lỗi", exc_info=True)
            await asyncio.sleep(self.tick_s)

    # ------------------------------------------------------------------ phiên + CSRF
    def current(self, request: Request) -> tuple[dict[str, Any], dict[str, Any]] | None:
        return self.svc.session(request.cookies.get(self.cookie))

    def binding(self, request: Request, *, admin: bool = False) -> str:
        if admin:
            raw = request.cookies.get(self.admin_cookie)
            return "a:" + S.sha256_hex(raw) if raw else ""
        raw = request.cookies.get(self.cookie)
        if raw and self.svc.session(raw):
            return "s:" + S.sha256_hex(raw)
        pre = request.cookies.get(self.pre_cookie) or getattr(request.state, "new_pre", None)
        return "p:" + pre if pre else ""

    def csrf(self, request: Request, *, admin: bool = False) -> str:
        if not admin and not request.cookies.get(self.pre_cookie) and not getattr(request.state, "new_pre", None):
            request.state.new_pre = S.new_token(24)
        b = self.binding(request, admin=admin)
        return S.csrf_token(self.svc.server_key(), b) if b else ""

    async def form(self, request: Request, *, admin: bool = False) -> dict[str, Any] | None:
        """POST hợp lệ → dict trường; sai Origin/Sec-Fetch-Site/CSRF → None."""
        origin = request.headers.get("origin") or ""
        if origin != self.origin:
            return None
        sfs = request.headers.get("sec-fetch-site")
        if sfs and sfs != "same-origin":
            return None
        try:
            f = await request.form()
        except (ValueError, KeyError, AssertionError):  # thân hỏng / multipart lạ
            return None
        data = {k: (v if isinstance(v, str) else "") for k, v in f.items()}
        if not S.csrf_ok(self.svc.server_key(), self.binding(request, admin=admin), data.get("csrf")):
            return None
        return data

    def forbidden(self, request: Request) -> Response:
        return self.render(request, "message.html", status=403, title="Chưa gửi được", heading="Biểu mẫu đã hết hạn",
                           text=ERR_TEXT["form"], link=("/start", "Về trang bắt đầu"))

    # ------------------------------------------------------------------ hiển thị
    def ctx(self, request: Request, **kw: Any) -> dict[str, Any]:
        rid = self.realm if self.realm in ("tt", "cc") else ""
        return {"realm": self.cfg, "realm_attr": rid, "logo": self.logo, "csrf": kw.pop("csrf", None) or self.csrf(request),
                "google_on": self.oidc.enabled(), "mail_on": self.svc.mail_on(), "version": __version__,
                "terms_url": self.svc.setting("terms.url") or "/terms", "privacy_url": self.svc.setting("privacy.url") or "/privacy", **kw}

    def render(self, request: Request, tpl: str, *, status: int = 200, csp: str | None = None, **kw: Any) -> HTMLResponse:
        html = self.env.get_template(tpl).render(self.ctx(request, **kw))
        resp = HTMLResponse(html, status_code=status)
        if csp:
            resp.headers["content-security-policy"] = csp
        pre = getattr(request.state, "new_pre", None)
        if pre:
            resp.set_cookie(self.pre_cookie, pre, max_age=PRE_TTL_S, path="/", secure=True, httponly=True, samesite="lax")
        return resp

    def set_session(self, resp: Response, raw: str) -> None:
        resp.set_cookie(self.cookie, raw, max_age=30 * 86400, path="/", secure=True, httponly=True, samesite="lax")
        resp.delete_cookie(self.pre_cookie, path="/", secure=True, httponly=True, samesite="lax")

    def need(self, request: Request) -> tuple[dict[str, Any], dict[str, Any]] | Response:
        cur = self.current(request)
        if cur is None:
            nxt = S.safe_next(request.url.path + (("?" + request.url.query) if request.url.query else ""), "/start")
            return RedirectResponse("/login?" + urlencode({"next": nxt}), status_code=303)
        acct = cur[0]
        if acct.get("must_change_pw") and not any(request.url.path.startswith(p) for p in MUST_CHANGE_OK):
            return RedirectResponse("/password/new", status_code=303)
        return cur

    # ================================================================== tên gốc: trang giới thiệu tĩnh (Q1)
    async def landing(self, request: Request) -> Response:
        html = self.env.get_template("landing.html").render(self.ctx(request, csrf="-", tagline=self.svc.setting("landing.tagline")))
        return HTMLResponse(html)

    async def landing_other(self, request: Request) -> Response:
        return RedirectResponse("/", status_code=303)

    # ================================================================== đăng nhập
    async def home(self, request: Request) -> Response:
        return RedirectResponse("/start" if self.current(request) else "/login", status_code=303)

    def login_page(self, request: Request, *, status: int = 200, **kw: Any) -> Response:
        nxt = S.safe_next(request.query_params.get("next"), None) or kw.pop("next", None)
        err = kw.pop("err", None)
        email = kw.pop("email", None) or "email này"
        err_text = ERR_TEXT[err].format(realm=self.cfg.display_name, email=email) if err in ERR_TEXT else None
        return self.render(request, "login.html", status=status, next=nxt, err=err, err_text=err_text, **kw)

    async def login(self, request: Request) -> Response:
        if request.method == "GET":
            if self.current(request):
                return RedirectResponse("/start", status_code=303)
            return self.login_page(request, err=request.query_params.get("err") if request.query_params.get("err") in ERR_TEXT else None)
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        ip = client_ip(request)
        nxt = S.safe_next(f.get("next"), None)
        r = await asyncio.to_thread(self.svc.password_login, f.get("username"), f.get("password"), ip)
        if r.status != "ok":
            return self.login_page(request, status=401 if r.status == "bad" else 403, username=(f.get("username") or "")[:254],
                                   result=r.status, remaining=r.remaining, until=r.until, next=nxt)
        acct = r.account or {}
        raw = self.svc.create_session(acct["id"], method="password", ip=ip, ua=request.headers.get("user-agent", ""))
        dest = "/password/new" if acct.get("must_change_pw") else (nxt or "/start")
        resp = RedirectResponse(dest, status_code=303)
        self.set_session(resp, raw)
        return resp

    async def logout(self, request: Request) -> Response:
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        raw = request.cookies.get(self.cookie)
        cur = self.current(request)
        if raw and cur:
            self.svc.revoke_session(S.sha256_hex(raw), actor=cur[0]["id"], ip=client_ip(request))
        resp = RedirectResponse("/logged-out", status_code=303)
        resp.delete_cookie(self.cookie, path="/", secure=True, httponly=True, samesite="lax")
        return resp

    async def logged_out(self, request: Request) -> Response:
        why = request.query_params.get("why")
        return self.render(request, "logged_out.html", why=why if why in ("all", "expired", "password") else None,
                           n=request.query_params.get("n"))

    # ------------------------------------------------------------------ Google
    async def google_start(self, request: Request) -> Response:
        nxt = S.safe_next(request.query_params.get("next"), "/start") or "/start"
        try:
            url, state = self.oidc.begin(next_path=nxt)
        except OidcError:
            return self.login_page(request, status=503, err="google_off")
        resp = RedirectResponse(url, status_code=303)
        resp.set_cookie(self.oidc_cookie, state, max_age=600, path="/", secure=True, httponly=True, samesite="lax")
        return resp

    async def google_callback(self, request: Request) -> Response:
        q = request.query_params
        ip = client_ip(request)
        cookie_state = request.cookies.get(self.oidc_cookie)

        def fail(err: str, status: int = 400, **kw: Any) -> Response:
            resp = self.login_page(request, status=status, err=err, **kw)
            resp.delete_cookie(self.oidc_cookie, path="/", secure=True, httponly=True, samesite="lax")
            return resp

        if q.get("error"):
            with contextlib.suppress(OidcError):
                self.oidc.consume_state(q.get("state"), cookie_state)
            return fail("google_cancel")
        try:
            st = self.oidc.consume_state(q.get("state"), cookie_state)
            claims = await self.oidc.exchange(q.get("code"), st)
        except OidcError as e:
            self.svc.audit("login.google", outcome="denied", ip=ip, error_code=e.reason)
            return fail("unverified" if e.reason == "unverified" else "google_cancel")
        try:
            acct, reason = await asyncio.to_thread(self.svc.google_login, claims, ip)
        except PortalError as e:
            if e.code == "sub_mismatch":
                return fail("sub_mismatch", status=409, email=e.data.get("email"))
            return fail(e.code if e.code in ERR_TEXT else "google_cancel", status=403, email=e.data.get("email"))
        raw = self.svc.create_session(acct["id"], method="google", ip=ip, ua=request.headers.get("user-agent", ""))
        dest = S.safe_next(st.get("next"), "/start") or "/start"
        if reason == "linked":
            dest = "/start?linked=1" if dest == "/start" else dest
        resp = RedirectResponse(dest, status_code=303)
        resp.delete_cookie(self.oidc_cookie, path="/", secure=True, httponly=True, samesite="lax")
        self.set_session(resp, raw)
        return resp

    # ------------------------------------------------------------------ mật khẩu
    async def password_new(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct, sess = cur
        if acct["kind"] != "password" and not acct.get("pw_hash"):
            return RedirectResponse("/account", status_code=303)
        if request.method == "GET":
            return self.render(request, "password_new.html", acct=acct, first=bool(acct.get("must_change_pw")))
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        errs = []
        if f.get("password") != f.get("password2"):
            errs.append(("password2", "Hai mật khẩu chưa khớp. Gõ lại ô này."))
        if not errs:
            try:
                await asyncio.to_thread(self.svc.set_password, acct, f.get("password"), ip=client_ip(request),
                                        current_hash=sess["sid_hash"])
            except PortalError as e:
                errs.append(("password", e.message))
        if errs:
            rules = S.password_rules(f.get("password"), username=acct.get("username") or acct.get("email"))
            return self.render(request, "password_new.html", status=400, acct=acct, first=bool(acct.get("must_change_pw")), errs=errs,
                               rules=rules)
        return RedirectResponse("/start", status_code=303)

    async def forgot(self, request: Request) -> Response:
        if request.method == "GET":
            return self.render(request, "forgot.html", state=None if self.svc.mail_on() else "no_smtp")
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        res = await asyncio.to_thread(self.svc.request_reset, f.get("email"), ip=client_ip(request))
        return self.render(request, "forgot.html", status=400 if res == "invalid" else 200, state=res,
                           email=(S.normalize_email(f.get("email")) or (f.get("email") or "")[:254]))

    async def reset(self, request: Request) -> Response:
        token = request.query_params.get("t") if request.method == "GET" else None
        if request.method == "GET":
            acct = self.svc.reset_account(token)
            if acct is None:
                return self.render(request, "reset.html", status=410, state="expired")
            cur = self.current(request)
            other = cur is not None and cur[0]["id"] != acct["id"]
            return self.render(request, "reset.html", state="form", token=token, acct=acct, other=other)
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        token = f.get("t")
        acct = self.svc.reset_account(token)
        if acct is None:
            return self.render(request, "reset.html", status=410, state="expired")
        if f.get("password") != f.get("password2"):
            return self.render(request, "reset.html", status=400, state="form", token=token, acct=acct,
                               errs=[("password2", "Hai mật khẩu chưa khớp. Gõ lại ô này.")])
        try:
            await asyncio.to_thread(self.svc.reset_password, token, f.get("password"), ip=client_ip(request))
        except PortalError as e:
            if e.code == "expired":
                return self.render(request, "reset.html", status=410, state="expired")
            return self.render(request, "reset.html", status=400, state="form", token=token, acct=acct, errs=[("password", e.message)])
        resp = self.render(request, "reset.html", state="done")
        resp.delete_cookie(self.cookie, path="/", secure=True, httponly=True, samesite="lax")
        return resp

    # ================================================================== /start (A4: mọi tài khoản phải thuộc ≥ 1 Studio)
    async def start(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct, _ = cur
        nxt = S.safe_next(request.query_params.get("next"), None)
        if nxt and nxt.startswith("/s/"):
            return RedirectResponse(nxt, status_code=303)
        studios = self.svc.memberships(acct["id"])
        invites = self.svc.pending_invites(acct)
        transfers = self.svc.members.transfers_to(acct)
        owned = [s for s in studios if s["owner_account_id"] == acct["id"]]
        if not invites and not transfers and request.query_params.get("choose") != "1":
            if owned:
                o = owned[0]
                if o["state"] in ("provisioning", "failed"):
                    return RedirectResponse(f"/studios/{o['id']}/progress", status_code=303)
                if len(studios) == 1:
                    return RedirectResponse(f"/s/{o['slug']}", status_code=303)
            elif len(studios) == 1:
                return RedirectResponse(f"/s/{studios[0]['slug']}", status_code=303)
            elif not studios:
                return RedirectResponse("/studios/new", status_code=303)
        return self.render(request, "start.html", acct=acct, studios=studios, invites=invites,
                           can_create=self.svc.can_own_more(acct["id"]), linked=request.query_params.get("linked") == "1",
                           need_terms=acct.get("terms_at") is None, gone=request.query_params.get("gone") == "1", transfers=transfers,
                           left=request.query_params.get("left") == "1", declined=request.query_params.get("declined") == "1")

    async def invite_accept(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct, _ = cur
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        ip = client_ip(request)
        if acct.get("terms_at") is None:
            if f.get("terms") != "1":
                return RedirectResponse("/start?choose=1", status_code=303)
            self.svc.accept_terms(acct["id"], ip=ip)
        try:
            st = await asyncio.to_thread(self.svc.accept_invite, acct, request.path_params["iid"], ip=ip)
        except PortalError:
            return RedirectResponse("/start?choose=1&gone=1", status_code=303)
        return RedirectResponse(f"/s/{st['slug']}", status_code=303)

    # ================================================================== tạo Studio (§5.1)
    def create_csp(self) -> str | None:
        if not self.turnstile.enabled():
            return None
        return CSP.replace("script-src 'self'", f"script-src 'self' {SCRIPT_ORIGIN}").replace(
            "connect-src 'self'", f"connect-src 'self' {SCRIPT_ORIGIN}") + f"; frame-src {SCRIPT_ORIGIN}"

    def create_page(self, request: Request, acct: dict[str, Any], *, status: int = 200, **kw: Any) -> Response:
        return self.render(request, "create.html", status=status, csp=self.create_csp(), acct=acct,
                           turnstile_key=self.svc.setting("turnstile.site_key") if self.turnstile.enabled() else None,
                           turnstile_src=SCRIPT_URL, owned=not self.svc.can_own_more(acct["id"]), slug_err=SLUG_ERR, **kw)

    async def create(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct, _ = cur
        if request.method == "GET":
            if self.svc.realm_full():
                return self.render(request, "capacity.html", acct=acct, state="full")
            return self.create_page(request, acct, name="", slug="")
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        ip = client_ip(request)
        name, slug = (f.get("name") or "")[:80], (f.get("slug") or "").strip().lower()[:60]
        if not self.svc.can_own_more(acct["id"]):
            return self.create_page(request, acct, status=409, name=name, slug=slug)
        if self.svc.realm_full():
            return self.render(request, "capacity.html", status=503, acct=acct, state="full")
        errs: list[tuple[str, str]] = []
        chk = self.svc.slug_check(slug)
        if not S.clean_name(name, 60):
            errs.append(("name", "Cần tên Studio."))
        if not chk["ok"]:
            errs.append(("slug", SLUG_ERR[chk["code"]].format(slug=slug, realm=self.cfg.display_name)))
        if f.get("terms") != "1":
            errs.append(("terms", "Cần đồng ý Điều khoản sử dụng để tạo Studio."))
        if not errs and not await self.turnstile.verify(f.get("cf-turnstile-response"), ip=ip, hostname=self.cfg.portal_host):
            errs.append(("turnstile", "Chưa xác minh được. Bấm lại ô xác minh rồi gửi lại."))
        limit = self.cfg.limits.signups_per_ip_day
        if not errs and limit and self.svc.rl_count(f"create:ip:day:{ip}", 86400) >= limit:
            self.svc.audit("studio.create", outcome="denied", actor=acct["id"], ip=ip, error_code="ip_limit")
            return self.render(request, "capacity.html", status=429, acct=acct, state="full")
        if errs:
            return self.create_page(request, acct, status=400, name=name, slug=slug, errs=errs, chk=chk)
        self.svc.accept_terms(acct["id"], ip=ip)
        self.svc.rl_hit(f"create:ip:day:{ip}", 86400)
        try:
            st = await asyncio.to_thread(self.svc.create_studio, acct, name=name, slug=slug, ip=ip)
        except PortalError as e:
            if e.code == "full":
                return self.render(request, "capacity.html", status=503, acct=acct, state="full")
            if e.code == "owned":
                return self.create_page(request, acct, status=409, name=name, slug=slug)
            if e.code == "slug":
                c = e.data or chk
                return self.create_page(request, acct, status=409, name=name, slug=slug, chk=c,
                                        errs=[("slug", SLUG_ERR[c.get("code") or "taken"].format(slug=slug, realm=self.cfg.display_name))])
            return self.create_page(request, acct, status=503, name=name, slug=slug, errs=[("form", e.message)])
        return RedirectResponse(f"/studios/{st['id']}/progress", status_code=303)

    async def slug_check(self, request: Request) -> Response:
        if self.current(request) is None:
            return JSONResponse({"error": "login"}, status_code=401)
        if self.svc.rl_hit(f"slugcheck:{client_ip(request)}", 60) > 120:
            return JSONResponse({"error": "rate"}, status_code=429)
        c = self.svc.slug_check(request.query_params.get("slug"))
        msg = SLUG_ERR[c["code"]].format(slug=c["slug"], realm=self.cfg.display_name) if c["code"] else f"Dùng được: {c['url']}"
        return JSONResponse({"ok": c["ok"], "code": c["code"], "message": msg, "suggestions": c["suggestions"]})

    def _own(self, request: Request, acct: dict[str, Any]) -> dict[str, Any] | None:
        st = self.svc.studio(request.path_params["sid"])
        return st if st and st["owner_account_id"] == acct["id"] and st["state"] != "deleted" else None

    async def progress(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct, _ = cur
        st = self._own(request, acct)
        if st is None:
            return self.render(request, "message.html", status=404, title="Không thấy", heading="Không thấy Studio",
                               text="Studio này không có hoặc không thuộc tài khoản của bạn.", link=("/start", "Về trang bắt đầu"), acct=acct)
        info = await asyncio.to_thread(self.svc.refresh, st, ip=client_ip(request))
        st = self.svc.studio(st["id"]) or st
        done = sum(1 for x in info["steps"] if x["state"] == "done")
        return self.render(request, "progress.html", acct=acct, studio=st, info=info, done=done, total=len(info["steps"]),
                           attempts=int(st.get("create_attempts") or 0))

    async def progress_json(self, request: Request) -> Response:
        cur = self.current(request)
        if cur is None:
            return JSONResponse({"error": "login"}, status_code=401)
        st = self._own(request, cur[0])
        if st is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        info = await asyncio.to_thread(self.svc.refresh, st, ip=client_ip(request))
        steps = [x["state"] for x in info["steps"]]
        return JSONResponse({"state": info["state"], "steps": steps, "done": steps.count("done"),
                             "next": f"/s/{st['slug']}" if info["state"] == "ready" else None})

    async def retry(self, request: Request) -> Response:
        return await self._prov_action(request, "retry")

    async def cancel(self, request: Request) -> Response:
        return await self._prov_action(request, "cancel")

    async def _prov_action(self, request: Request, act: str) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct, _ = cur
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        st = self._own(request, acct)
        if st is None:
            return RedirectResponse("/start", status_code=303)
        try:
            if act == "retry":
                await asyncio.to_thread(self.svc.retry_create, st, acct, ip=client_ip(request))
            else:
                await asyncio.to_thread(self.svc.cancel_create, st, acct, ip=client_ip(request))
        except PortalError as e:
            return self.render(request, "message.html", status=409, title="Chưa làm được", heading="Chưa làm được", text=e.message,
                               link=(f"/studios/{st['id']}/progress", "Về trang tiến độ"), acct=acct)
        return RedirectResponse("/start" if act == "cancel" else f"/studios/{st['id']}/progress", status_code=303)

    async def capacity_notify(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        self.svc.waitlist(cur[0]["id"], ip=client_ip(request))
        return self.render(request, "capacity.html", acct=cur[0], state="noted")

    # ================================================================== vào Studio — handoff (§4)
    async def enter(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct, _ = cur
        slug = request.path_params["slug"]
        decision, data = await asyncio.to_thread(self.svc.enter, acct, slug, ip=client_ip(request))
        st = data.get("studio")
        if decision == "handoff":
            nxt = S.safe_next(request.query_params.get("next"), None)
            csp = CSP.replace("form-action 'self'", f"form-action 'self' https://{st['slug']}.{self.cfg.zone}")
            return self.render(request, "opening.html", csp=csp, acct=acct, studio=st, role=data["role"], token=data["token"],
                               action=data["action"], next=nxt)
        if decision == "progress":
            return RedirectResponse(f"/studios/{st['id']}/progress", status_code=303)
        if decision in ("waking", "queue"):
            return self.render(request, "waking.html", status=202, acct=acct, studio=st, queue=decision == "queue")
        if data.get("reason") == "not_member" and await asyncio.to_thread(self.svc.members.removed_from, acct, slug):
            return RedirectResponse("/notice?" + urlencode({"code": "removed", "studio": slug}), status_code=303)
        return self.render(request, "unavailable.html", status=403 if data.get("reason") in ("not_member", "locked") else 503, acct=acct,
                           reason=data.get("reason"), studio=st if data.get("reason") != "not_member" else None)

    async def enter_status(self, request: Request) -> Response:
        cur = self.current(request)
        if cur is None:
            return JSONResponse({"error": "login"}, status_code=401)
        st = self.svc.studio_by_slug(request.path_params["slug"])
        if not st or self.svc.role_in(cur[0]["id"], st["id"]) is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        if st["state"] == "sleeping":
            info = await asyncio.to_thread(self.svc.refresh, st, ip=client_ip(request))
            return JSONResponse({"state": info["state"]})
        return JSONResponse({"state": st["state"]})

    # ================================================================== thành viên Studio (S5, 20-members)
    def member_routes(self) -> list[Any]:
        R = Route
        b = "/studios/{slug}"
        return [
            R(b + "/members", self.members_page), R(b + "/members/invite", self.member_invite, methods=["GET", "POST"]),
            R(b + "/invites/{iid}/revoke", self.invite_revoke, methods=["POST"]),
            R(b + "/invites/{iid}/resend", self.invite_resend, methods=["POST"]),
            R(b + "/members/{aid}/role", self.member_role, methods=["GET", "POST"]),
            R(b + "/members/{aid}/remove", self.member_remove, methods=["GET", "POST"]),
            R(b + "/leave", self.member_leave, methods=["GET", "POST"]), R(b + "/transfer", self.transfer, methods=["GET", "POST"]),
            R(b + "/transfer/cancel", self.transfer_cancel, methods=["POST"]),
            R("/transfers/{tid}", self.transfer_offer), R("/transfers/{tid}/{act}", self.transfer_decide, methods=["POST"]),
            R("/invite/{token}", self.invite_open), R("/invite/{token}/{act}", self.invite_decide, methods=["POST"]),
            R("/notice", self.notice),
        ]

    def _members_view(self, request: Request, acct: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return self.svc.members.view(acct, request.path_params["slug"])
        except PortalError:
            return None

    async def _view_or_403(self, request: Request, acct: dict[str, Any]) -> dict[str, Any] | Response:
        v = await asyncio.to_thread(self._members_view, request, acct)
        if v is None:
            return self.render(request, "unavailable.html", status=403, acct=acct, reason="not_member", studio=None)
        return v

    async def members_page(self, request: Request, *, status: int = 200, **kw: Any) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct = cur[0]
        v = await self._view_or_403(request, acct)
        if isinstance(v, Response):
            return v
        toast = MEMBER_TOAST.get(request.query_params.get("t") or "")
        return self.render(request, "members.html", status=status, acct=acct, v=v, toast=toast, **kw)

    async def _post(self, request: Request) -> tuple[dict[str, Any], dict[str, Any]] | Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        return cur[0], f

    async def member_invite(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct = cur[0]
        v = await self._view_or_403(request, acct)
        if isinstance(v, Response):
            return v
        if request.method == "GET":
            return self.render(request, "invite.html", acct=acct, v=v, role="member", target="", send=True)
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        try:
            r = await asyncio.to_thread(self.svc.members.invite, acct, request.path_params["slug"], target=f.get("target"),
                                        role=f.get("role"), send=f.get("send") == "1", ip=client_ip(request))
        except PortalError as e:
            v = await self._view_or_403(request, acct)
            if isinstance(v, Response):
                return v
            return self.render(request, "invite.html", status=403 if e.code in ("forbidden", "stale") else 400, acct=acct, v=v, err=e.message,
                               err_code=e.code, role=f.get("role") or "member", target=(f.get("target") or "")[:254], send=f.get("send") == "1")
        v = await self._view_or_403(request, acct)
        if isinstance(v, Response):
            return v
        return self.render(request, "invite_sent.html", acct=acct, v=v, r=r)

    async def invite_revoke(self, request: Request) -> Response:
        p = await self._post(request)
        if isinstance(p, Response):
            return p
        slug = request.path_params["slug"]
        try:
            await asyncio.to_thread(self.svc.members.revoke_invite, p[0], slug, request.path_params["iid"], ip=client_ip(request))
        except PortalError as e:
            return await self.members_page(request, status=400, err=e.message)
        return RedirectResponse(f"/studios/{slug}/members?t=revoked", status_code=303)

    async def invite_resend(self, request: Request) -> Response:
        p = await self._post(request)
        if isinstance(p, Response):
            return p
        try:
            r = await asyncio.to_thread(self.svc.members.resend_invite, p[0], request.path_params["slug"], request.path_params["iid"],
                                        ip=client_ip(request))
        except PortalError as e:
            return await self.members_page(request, status=400, err=e.message)
        v = await self._view_or_403(request, p[0])
        if isinstance(v, Response):
            return v
        return self.render(request, "invite_sent.html", acct=p[0], v=v, r=r, resent=True)

    @staticmethod
    def _member_row(v: dict[str, Any], aid: str) -> dict[str, Any] | None:
        return next((m for m in v["members"] if m["account_id"] == aid), None)

    async def member_role(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct = cur[0]
        v = await self._view_or_403(request, acct)
        if isinstance(v, Response):
            return v
        aid, slug = request.path_params["aid"], request.path_params["slug"]
        m = self._member_row(v, aid)
        if m is None:
            return RedirectResponse(f"/studios/{slug}/members?t=gone", status_code=303)
        err = None
        if request.method == "POST":
            f = await self.form(request)
            if f is None:
                return self.forbidden(request)
            try:
                r = await asyncio.to_thread(self.svc.members.change_role, acct, slug, aid, f.get("role"), expect=f.get("expect"),
                                            confirm=f.get("confirm"), ip=client_ip(request))
            except PortalError as e:
                err = e.message
            else:
                if aid == acct["id"] and r.get("down"):
                    return RedirectResponse(f"/studios/{slug}/members?t=role", status_code=303)
                return RedirectResponse(f"/studios/{slug}/members?t=role", status_code=303)
        manage = v["role"] in ("owner", "admin")
        lock = None
        if m["role"] == "owner":
            lock = "Chỉ Chủ Studio đổi hoặc gỡ được Chủ Studio — muốn trao quyền sở hữu, Chủ Studio dùng “Chuyển quyền sở hữu”."
        elif not manage:
            lock = "Chỉ Quản trị hoặc Chủ Studio đổi vai trò được."
        return self.render(request, "member_role.html", status=400 if err else 200, acct=acct, v=v, m=m, err=err,
                           self_=aid == acct["id"], lock=lock)

    async def member_remove(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct = cur[0]
        v = await self._view_or_403(request, acct)
        if isinstance(v, Response):
            return v
        aid, slug = request.path_params["aid"], request.path_params["slug"]
        m = self._member_row(v, aid)
        if m is None:
            return RedirectResponse(f"/studios/{slug}/members?t=gone", status_code=303)
        if aid == acct["id"]:
            return RedirectResponse(f"/studios/{slug}/leave", status_code=303)
        err = None
        if request.method == "POST":
            f = await self.form(request)
            if f is None:
                return self.forbidden(request)
            try:
                await asyncio.to_thread(self.svc.members.remove, acct, slug, aid, expect=f.get("expect"), confirm=f.get("confirm"),
                                        ip=client_ip(request))
            except PortalError as e:
                err = e.message
            else:
                return RedirectResponse(f"/studios/{slug}/members?t=removed", status_code=303)
        lock = None
        if m["role"] == "owner":
            lock = "Chỉ Chủ Studio đổi hoặc gỡ được Chủ Studio."
        elif v["role"] not in ("owner", "admin"):
            lock = "Chỉ Quản trị hoặc Chủ Studio gỡ được thành viên."
        n_inv = sum(1 for i in v["invites"] if i["invited_by"] == aid)
        return self.render(request, "member_remove.html", status=400 if err else 200, acct=acct, v=v, m=m, err=err, n_inv=n_inv,
                           two_step=m["role"] == "admin", lock=lock)

    async def member_leave(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct = cur[0]
        v = await self._view_or_403(request, acct)
        if isinstance(v, Response):
            return v
        err = None
        if request.method == "POST":
            f = await self.form(request)
            if f is None:
                return self.forbidden(request)
            try:
                await asyncio.to_thread(self.svc.members.leave, acct, request.path_params["slug"], confirm=f.get("confirm"),
                                        ip=client_ip(request))
            except PortalError as e:
                err = e.message
            else:
                return RedirectResponse("/start?choose=1&left=1", status_code=303)
        n_inv = sum(1 for i in v["invites"] if i["invited_by"] == acct["id"])
        return self.render(request, "leave.html", status=400 if err else 200, acct=acct, v=v, err=err, n_inv=n_inv)

    async def transfer(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct = cur[0]
        v = await self._view_or_403(request, acct)
        if isinstance(v, Response):
            return v
        slug = request.path_params["slug"]
        if v["role"] != "owner":
            return self.render(request, "message.html", status=403, acct=acct, heading="Chỉ Chủ Studio chuyển được quyền sở hữu",
                               text="Bạn có thể nhờ Chủ Studio làm việc này.", link=(f"/studios/{slug}/members", "Về trang Thành viên"))
        f: dict[str, Any] = {}
        err = None
        step = 1
        if request.method == "POST":
            got = await self.form(request)
            if got is None:
                return self.forbidden(request)
            f = got
            if f.get("step") == "2":
                try:
                    await asyncio.to_thread(self.svc.members.transfer_start, acct, slug, f.get("to"), keep=f.get("keep") or "admin",
                                            confirm=f.get("confirm"), ip=client_ip(request))
                except PortalError as e:
                    err, step = e.message, (2 if e.code == "confirm" else 1)
                else:
                    return RedirectResponse(f"/studios/{slug}/transfer?t=sent", status_code=303)
            else:
                step = 2
        cands = await asyncio.to_thread(self.svc.members.transfer_candidates, v["studio"])
        pick = next((c for c in cands if c["account_id"] == f.get("to")), None)
        if step == 2 and (pick is None or pick["lock"] or f.get("keep") not in ("admin", "member", "viewer", "leave")):
            step, err = 1, err or "Chọn người nhận (chưa sở hữu Studio nào) và vai trò của bạn sau khi chuyển."
        v = await self._view_or_403(request, acct)
        if isinstance(v, Response):
            return v
        return self.render(request, "transfer.html", status=400 if err else 200, acct=acct, v=v, cands=cands, pick=pick, f=f, err=err,
                           step=step, sent=request.query_params.get("t") == "sent")

    async def transfer_cancel(self, request: Request) -> Response:
        p = await self._post(request)
        if isinstance(p, Response):
            return p
        slug = request.path_params["slug"]
        with contextlib.suppress(PortalError):
            await asyncio.to_thread(self.svc.members.transfer_cancel, p[0], slug, ip=client_ip(request))
        return RedirectResponse(f"/studios/{slug}/members?t=transfer_cancelled", status_code=303)

    async def transfer_offer(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        t = await asyncio.to_thread(self.svc.members.transfer_for, cur[0], request.path_params["tid"])
        if t is None:
            return self.render(request, "message.html", status=410, acct=cur[0], heading="Đề nghị không còn hiệu lực",
                               text="Đề nghị chuyển quyền sở hữu này đã hết hạn, đã được huỷ hoặc không dành cho bạn.",
                               link=("/start?choose=1", "Về Studio của tôi"))
        return self.render(request, "transfer_offer.html", acct=cur[0], t=t, can_own=self.svc.can_own_more(cur[0]["id"]))

    async def transfer_decide(self, request: Request) -> Response:
        p = await self._post(request)
        if isinstance(p, Response):
            return p
        act, tid = request.path_params["act"], request.path_params["tid"]
        try:
            if act == "accept":
                st = await asyncio.to_thread(self.svc.members.transfer_accept, p[0], tid, ip=client_ip(request))
                return RedirectResponse(f"/studios/{st['slug']}/members?t=owner", status_code=303)
            if act == "decline":
                await asyncio.to_thread(self.svc.members.transfer_decline, p[0], tid, ip=client_ip(request))
                return RedirectResponse("/start?choose=1", status_code=303)
        except PortalError as e:
            return self.render(request, "message.html", status=409, acct=p[0], heading="Chưa nhận được quyền sở hữu", text=e.message,
                               link=("/start?choose=1", "Về Studio của tôi"))
        return PlainTextResponse("not found", status_code=404)

    async def invite_open(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct = cur[0]
        inv = await asyncio.to_thread(self.svc.members.by_token, request.path_params["token"])
        state = await asyncio.to_thread(self.svc.members.check, acct, inv, ip=client_ip(request))
        masked = mask_email(inv.get("email")) if inv and inv.get("email") else None
        code = 200 if state in ("ok", "member") else 403 if state in ("wrong", "locked") else 410
        return self.render(request, "invite_open.html", status=code, acct=acct, inv=inv if state in ("ok", "member", "expired") else None,
                           state=state, masked=masked, need_terms=acct.get("terms_at") is None, token=request.path_params["token"])

    async def invite_decide(self, request: Request) -> Response:
        p = await self._post(request)
        if isinstance(p, Response):
            return p
        acct, f = p
        act, ip, token = request.path_params["act"], client_ip(request), request.path_params["token"]
        inv = await asyncio.to_thread(self.svc.members.by_token, token)
        if inv is None or act not in ("accept", "decline"):
            return RedirectResponse(f"/invite/{token}", status_code=303)
        try:
            if act == "decline":
                await asyncio.to_thread(self.svc.members.decline, acct, inv, ip=ip)
                return RedirectResponse("/start?choose=1&declined=1", status_code=303)
            if acct.get("terms_at") is None:
                if f.get("terms") != "1":
                    return RedirectResponse(f"/invite/{token}", status_code=303)
                self.svc.accept_terms(acct["id"], ip=ip)
            st = await asyncio.to_thread(self.svc.members.accept, acct, inv, ip=ip)
        except PortalError:
            return RedirectResponse(f"/invite/{token}", status_code=303)
        return RedirectResponse(f"/s/{st['slug']}", status_code=303)

    async def notice(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        code = request.query_params.get("code")
        n = await asyncio.to_thread(self.svc.members.notice, cur[0], request.query_params.get("studio"), code)
        shown = (n or {}).get("code") or (code if code in NOTICE_FALLBACK else None)
        return self.render(request, "notice.html", acct=cur[0], n=n, code=shown)

    # ================================================================== Tài khoản (11)
    async def account_page(self, request: Request, *, status: int = 200, **kw: Any) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct, sess = cur
        sessions = self.svc.sessions_of(acct["id"])
        return self.render(request, "account.html", status=status, acct=acct, sess=sess, sessions=sessions,
                           google=self.svc.has_google(acct["id"]), studios=self.svc.memberships(acct["id"]),
                           toast=request.query_params.get("t") if request.query_params.get("t") in ("revoked", "pw") else None, **kw)

    async def session_revoke(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        sid = f.get("sid") or ""
        if sid and sid != cur[1]["sid_hash"]:
            self.svc.revoke_session(sid, actor=cur[0]["id"], ip=client_ip(request), owner=cur[0]["id"])
        return RedirectResponse("/account?t=revoked", status_code=303)

    async def logout_all(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        r = await asyncio.to_thread(self.svc.revoke_all, cur[0]["id"], actor=cur[0]["id"], ip=client_ip(request))
        resp = RedirectResponse(f"/logged-out?why=all&n={int(r['sessions'])}", status_code=303)
        resp.delete_cookie(self.cookie, path="/", secure=True, httponly=True, samesite="lax")
        return resp

    async def account_password(self, request: Request) -> Response:
        cur = self.need(request)
        if isinstance(cur, Response):
            return cur
        acct, sess = cur
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        if not acct.get("pw_hash"):
            return RedirectResponse("/account", status_code=303)
        if f.get("password") != f.get("password2"):
            return await self.account_page(request, status=400, pw_err="Hai mật khẩu chưa khớp. Gõ lại ô này.")
        try:
            await asyncio.to_thread(self.svc.set_password, acct, f.get("password"), ip=client_ip(request), current_hash=sess["sid_hash"],
                                    logout_others=f.get("logout_others") == "1", require_current=f.get("current") or "")
        except PortalError as e:
            return await self.account_page(request, status=400, pw_err=e.message)
        return RedirectResponse("/account?t=pw", status_code=303)

    async def terms(self, request: Request) -> Response:
        cur = self.current(request)
        return self.render(request, "terms.html", acct=cur[0] if cur else None, privacy=request.url.path == "/privacy")

    # ================================================================== /admin (Q11, Q13 — cookie riêng Path=/admin, mật khẩu + TOTP)
    def admin_cur(self, request: Request) -> tuple[dict[str, Any], dict[str, Any]] | None:
        return self.svc.session(request.cookies.get(self.admin_cookie), "admin")

    def admin_need(self, request: Request) -> tuple[dict[str, Any], dict[str, Any]] | Response:
        cur = self.admin_cur(request)
        return cur if cur is not None else RedirectResponse("/admin/login", status_code=303)

    def admin_render(self, request: Request, tpl: str, *, status: int = 200, **kw: Any) -> HTMLResponse:
        kw.setdefault("csrf", self.csrf(request, admin=True) or "-")
        return self.render(request, tpl, status=status, **kw)

    async def admin_activate(self, request: Request) -> Response:
        if request.method == "GET":
            token = request.query_params.get("t")
            acct = self.svc.activation(token)
            if acct is None:
                return self.render(request, "message.html", status=410, title="Link hết hạn", heading="Link kích hoạt không còn dùng được",
                                   text="Link chỉ dùng một lần, trong 24 giờ. Nhờ người trực máy chạy lại `cfharness realm admin-create`.")
            return self._activate_page(request, acct, token)
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        token = f.get("t")
        acct = self.svc.activation(token)
        if acct is None:
            return self.render(request, "message.html", status=410, title="Link hết hạn", heading="Link kích hoạt không còn dùng được",
                               text="Link chỉ dùng một lần, trong 24 giờ.")
        if f.get("password") != f.get("password2"):
            return self._activate_page(request, acct, token, status=400, err="Hai mật khẩu chưa khớp.")
        try:
            await asyncio.to_thread(self.svc.activate_admin, token, f.get("password"), f.get("code"), ip=client_ip(request))
        except PortalError as e:
            return self._activate_page(request, acct, token, status=400, err=e.message)
        return RedirectResponse("/admin/login?activated=1", status_code=303)

    def _activate_page(self, request: Request, acct: dict[str, Any], token: Any, *, status: int = 200, err: str | None = None) -> Response:
        from ..web import totp

        secret = self.svc.totp_pending(acct["id"])
        uri = totp.otpauth_uri(secret, acct.get("email") or acct.get("username") or acct["id"], issuer=f"cfharness {self.cfg.display_name}")
        return self.render(request, "admin/activate.html", status=status, acct=acct, token=token, secret=secret, qr=totp.qr_svg(uri),
                           err=err)

    async def admin_login(self, request: Request) -> Response:
        if request.method == "GET":
            if self.admin_cur(request):
                return RedirectResponse("/admin", status_code=303)
            return self.render(request, "admin/login.html", activated=request.query_params.get("activated") == "1")
        f = await self.form(request)
        if f is None:
            return self.forbidden(request)
        ip = client_ip(request)
        r = await asyncio.to_thread(self.svc.admin_login, f.get("username"), f.get("password"), f.get("code"), ip)
        if r.status != "ok":
            return self.render(request, "admin/login.html", status=401, result=r.status, until=r.until, remaining=r.remaining,
                               username=(f.get("username") or "")[:254])
        raw = self.svc.create_session(r.account["id"], kind="admin", method="password+totp", ip=ip,  # type: ignore[index]
                                      ua=request.headers.get("user-agent", ""))
        resp = RedirectResponse("/admin", status_code=303)
        resp.set_cookie(self.admin_cookie, raw, max_age=8 * 3600, path="/admin", secure=True, httponly=True, samesite="strict")
        return resp

    async def admin_logout(self, request: Request) -> Response:
        cur = self.admin_cur(request)
        f = await self.form(request, admin=True)
        if f is None or cur is None:
            return RedirectResponse("/admin/login", status_code=303)
        self.svc.revoke_session(cur[1]["sid_hash"], actor=cur[0]["id"], ip=client_ip(request))
        resp = RedirectResponse("/admin/login", status_code=303)
        resp.delete_cookie(self.admin_cookie, path="/admin", secure=True, httponly=True, samesite="strict")
        return resp

    async def admin_home(self, request: Request) -> Response:
        cur = self.admin_need(request)
        if isinstance(cur, Response):
            return cur
        stats = await asyncio.to_thread(self.svc.machine_stats)
        return self.admin_render(request, "admin/home.html", admin=cur[0], nav="home", stats=stats, counts=self.svc.store.counts(),
                                 studios=self.svc.admin_studios()[:10])

    async def admin_accounts(self, request: Request) -> Response:
        cur = self.admin_need(request)
        if isinstance(cur, Response):
            return cur
        q = (request.query_params.get("q") or "")[:80]
        return self.admin_render(request, "admin/accounts.html", admin=cur[0], nav="accounts", q=q, accounts=self.svc.admin_accounts(q),
                                 reveal=None)

    async def admin_issue(self, request: Request) -> Response:
        cur = self.admin_need(request)
        if isinstance(cur, Response):
            return cur
        admin = cur[0]
        studios = [s for s in self.svc.admin_studios() if s["state"] not in ("failed", "deleting")]
        if request.method == "GET":
            return self.admin_render(request, "admin/issue.html", admin=admin, nav="accounts", studios=studios, f={})
        f = await self.form(request, admin=True)
        if f is None:
            return self.forbidden(request)
        try:
            res = await asyncio.to_thread(self.svc.issue_account, admin, username=f.get("username"), name=f.get("name"), email=f.get("email"),
                                          mode=f.get("mode") or "", studio_name=f.get("studio_name"), studio_slug=f.get("studio_slug"),
                                          studio_id=f.get("studio_id"), role=f.get("role") or "member", ip=client_ip(request))
        except PortalError as e:
            return self.admin_render(request, "admin/issue.html", status=400, admin=admin, nav="accounts", studios=studios, f=f, err=e.message)
        # mật khẩu tạm hiện MỘT lần trong phản hồi này (không lưu, không gửi lại)
        return self.admin_render(request, "admin/issued.html", admin=admin, nav="accounts", res=res)

    async def admin_state(self, request: Request) -> Response:
        cur = self.admin_need(request)
        if isinstance(cur, Response):
            return cur
        f = await self.form(request, admin=True)
        if f is None:
            return self.forbidden(request)
        try:
            await asyncio.to_thread(self.svc.admin_set_state, cur[0], request.path_params["aid"], f.get("state") or "", ip=client_ip(request))
        except PortalError as e:
            return self.admin_render(request, "message.html", status=400, title="Chưa làm được", heading="Chưa làm được", text=e.message,
                                     link=("/admin/accounts", "Về danh sách tài khoản"))
        return RedirectResponse("/admin/accounts", status_code=303)

    async def admin_reset(self, request: Request) -> Response:
        cur = self.admin_need(request)
        if isinstance(cur, Response):
            return cur
        f = await self.form(request, admin=True)
        if f is None:
            return self.forbidden(request)
        aid = request.path_params["aid"]
        if f.get("confirm") != "1":
            return self.admin_render(request, "admin/confirm_reset.html", admin=cur[0], nav="accounts", target=self.svc.account(aid))
        try:
            res = await asyncio.to_thread(self.svc.admin_reset_password, cur[0], aid, ip=client_ip(request))
        except PortalError as e:
            return self.admin_render(request, "message.html", status=400, title="Chưa làm được", heading="Chưa làm được", text=e.message,
                                     link=("/admin/accounts", "Về danh sách tài khoản"))
        return self.admin_render(request, "admin/issued.html", admin=cur[0], nav="accounts",
                                 res={"account": self.svc.account(aid), "temp_password": res["temp_password"], "mailed": res["mailed"],
                                      "studio": None, "reset": True})

    async def admin_studios(self, request: Request) -> Response:
        cur = self.admin_need(request)
        if isinstance(cur, Response):
            return cur
        return self.admin_render(request, "admin/studios.html", admin=cur[0], nav="studios", studios=self.svc.admin_studios())

    async def admin_blocklist(self, request: Request) -> Response:
        cur = self.admin_need(request)
        if isinstance(cur, Response):
            return cur
        err = None
        if request.method == "POST":
            f = await self.form(request, admin=True)
            if f is None:
                return self.forbidden(request)
            try:
                self.svc.block(cur[0], f.get("kind") or "", f.get("value"), note=f.get("note") or "", ip=client_ip(request),
                               remove=f.get("remove") == "1")
            except PortalError as e:
                err = e.message
            else:
                return RedirectResponse("/admin/blocklist", status_code=303)
        return self.admin_render(request, "admin/blocklist.html", status=400 if err else 200, admin=cur[0], nav="blocklist",
                                 items=self.svc.blocklist(), err=err)


def create_app(svc: PortalService, **kw: Any) -> Any:
    return PortalWeb(svc, **kw).build()

