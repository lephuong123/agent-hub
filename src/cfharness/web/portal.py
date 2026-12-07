"""Web hub ở `web.login_mode: portal` — vào Studio bằng token handoff của cổng đăng nhập (plan-studio-portal §4, S2).

Luồng: cổng (`https://hub.<zone>`) ký token Ed25519 ≤ 60 s rồi cho trình duyệt POST form tự gửi tới `https://st-<id>.<zone>/login/portal`
(token trong THÂN form — không bao giờ trong URL/lịch sử/Referer). Tiến trình web chuyển token cho daemon (`studio.portal_login`, token
loại `web`) — daemon kiểm chữ ký/iss/aud/hạn/jti/Host/sổ thành viên/thu hồi, ghi audit principal `portal:<realm>:<account_id>`. Đúng →
phiên hub như mọi đăng nhập (cookie HttpOnly + khoá `k` qua fragment + CSRF), phiên mang `account_id/role/email`.

Studio ID lấy từ khoá cấu hình `web.portal.studio_id` (claim `sid` của token phải khớp — daemon kiểm; plan-studio-id-routing PR4).
Biến thể `web.portal.handoff_page: true` (Studio trên tên miền RIÊNG, khác site với cổng): lượt 303 sau POST cross-site không mang cookie
SameSite=Strict → `/login/portal` trả trang 200 (đặt cookie) + `static/handoff.js` tự gửi POST CÙNG ORIGIN tới `/login/portal/finish`, nơi
khoá phiên được trao qua fragment như thường (một lần, ≤ 60 s) — khoá `k` không bao giờ nằm trong HTML.

Ở chế độ portal, TRÊN HOST PUBLIC: chưa đăng nhập → chuyển về `<portal>/s/<studio_id>?next=…`; `/login` không nhận mã TOTP/link/thiết bị;
`/enroll` + thiết bị tin cậy tắt; `/logout` xoá phiên hub rồi về cổng. `cfharness.localhost` + link một lần CLI giữ nguyên (chủ máy).
Chế độ `local` (mặc định): không có gì ở đây chạy — `WebState.portal is None`.

Thu hồi phiên (`studio.sessions_revoke`, sổ thành viên gỡ/hạ vai trò): daemon ghi `HUB_HOME/auth/portal-revoked.json`; `PortalRevocations`
đọc theo mtime — phiên portal tạo TRƯỚC mốc thu hồi chết ở lần request kế tiếp. File hỏng / không phải của mình → mọi phiên portal chết
(fail-closed).
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat as _stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..oscompat import owned_by_me
from ..paths import HubPaths

if TYPE_CHECKING:
    from .app import WebState

log = logging.getLogger("cfharness.web.portal")

LOGIN_PATH = "/login/portal"
FINISH_PATH = "/login/portal/finish"
HANDOFF_KEY = "portal_handoff"  # Session.extra: (đích, hạn) chờ bước 2 của biến thể handoff_page — dùng MỘT lần
HANDOFF_TTL_S = 60
REVOKED_FILE = "portal-revoked.json"  # = studio.service.REVOKED_FILE (web không import service của daemon)
REVOKED_MAX = 512 * 1024
_NEXT_RE = re.compile(r"/[A-Za-z0-9/_\-.~%?=&+,:@]*")


@dataclass
class PortalWeb:
    origin: str  # https://hub.<zone> (đã kiểm ở config.set)
    realm: str
    revocations: "PortalRevocations | None" = None
    studio_id: str | None = None  # `web.portal.studio_id` — None → mọi đăng nhập bị daemon từ chối (not_configured), link về trang chủ cổng
    handoff_page: bool = False  # `web.portal.handoff_page` — biến thể tên miền riêng (trang 200 + handoff.js thay cho 303)

    @classmethod
    def from_cfg(cls, cfg: dict[str, Any] | None, paths: HubPaths) -> "PortalWeb | None":
        """`cfg` = nhánh `web` của config. `login_mode != portal` → None (chế độ local, không đổi gì). Thiếu origin/realm → ValueError
        (web KHÔNG khởi động ở chế độ portal nửa vời — nếu không, host public sẽ không có đường đăng nhập nào hoặc quay về TOTP)."""
        cfg = cfg or {}
        if cfg.get("login_mode") != "portal":
            return None
        p = cfg.get("portal") if isinstance(cfg.get("portal"), dict) else {}
        origin, realm = p.get("origin"), p.get("realm")
        if not isinstance(origin, str) or not origin.startswith("https://") or not isinstance(realm, str) or not realm:
            raise ValueError("web.login_mode=portal cần web.portal.origin + web.portal.realm")
        from ..realm.ids import valid_studio_id

        sid = p.get("studio_id")
        return cls(origin=origin.rstrip("/"), realm=realm, revocations=PortalRevocations(paths),
                   studio_id=sid if valid_studio_id(sid) else None, handoff_page=p.get("handoff_page") is True)


@dataclass
class PortalRevocations:
    """Đọc `auth/portal-revoked.json` (daemon ghi) theo mtime. `ok(account, created)` False khi phiên tạo trước mốc thu hồi."""

    paths: HubPaths
    _stamp: tuple[int, int, int] | None = None
    _data: dict[str, float] | None = field(default_factory=dict)

    def path(self) -> Path:
        return self.paths.home / "auth" / REVOKED_FILE

    def _load(self) -> dict[str, float] | None:
        p = self.path()
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            self._stamp, self._data = None, {}
            return self._data
        except OSError:
            return None
        if not _stat.S_ISREG(st.st_mode) or not owned_by_me(st) or st.st_size > REVOKED_MAX:
            return None  # fail-closed: symlink / file lạ → mọi phiên portal chết
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        if stamp == self._stamp:
            return self._data
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            rev = d.get("revoked") if isinstance(d, dict) else None
            data = {str(k): float(v) for k, v in rev.items()} if isinstance(rev, dict) else None
        except (OSError, ValueError, TypeError, AttributeError):
            data = None
        self._stamp, self._data = stamp, data
        return data

    def ok(self, account_id: str, created: float) -> bool:
        data = self._load()
        if data is None:
            return False
        at = data.get(account_id)
        return at is None or created > at


def portal_of(request: Request) -> PortalWeb | None:
    return getattr(request.app.state.web, "portal", None)


def safe_next(v: Any) -> str:
    """Đường dẫn NỘI BỘ để quay lại sau đăng nhập: bắt đầu bằng `/`, không `//`, không `\\`, không fragment, ≤ 512; còn lại → ""."""
    if not isinstance(v, str) or not v or len(v) > 512 or v.startswith("//") or "\\" in v or "#" in v:
        return ""
    if v.startswith(("/login", "/logout", "/enroll")) or not _NEXT_RE.fullmatch(v):
        return ""
    return v


def portal_url(st: "WebState", next_path: str = "") -> str:
    """`<portal>/s/<studio_id>?next=…` (Studio ID = `web.portal.studio_id`) — chưa cấu hình → trang chủ cổng."""
    assert st.portal is not None
    sid = st.portal.studio_id
    if not sid:
        return st.portal.origin + "/"
    nxt = safe_next(next_path)
    return f"{st.portal.origin}/s/{sid}" + (f"?next={quote(nxt, safe='/')}" if nxt else "")


def portal_session(sess: Any) -> dict[str, Any] | None:
    p = getattr(sess, "portal", None)
    return p if isinstance(p, dict) and p.get("account_id") else None


def client_meta(sess: Any) -> dict[str, str]:
    """Trường gửi daemon trong `params._client` (daemon chỉ nhận với token web — `auth.clean_client_meta`)."""
    p = portal_session(sess)
    if p is None:
        return {}
    out = {"portal": f"{p['realm']}:{p['account_id']}", "portal_role": str(p.get("role") or "")}
    if isinstance(p.get("roster_seq"), int) and not isinstance(p.get("roster_seq"), bool):
        out["portal_seq"] = str(p["roster_seq"])  # S6: token mới hơn sổ → daemon tin vai trò trong phiên (như lúc đăng nhập)
    return out


# ============================================================================ trang
def _page(request: Request, tpl: str, ctx: dict[str, Any], status: int = 200) -> Response:
    st = request.app.state.web
    resp = st.templates.TemplateResponse(request, tpl, {"realm": st.portal.realm if st.portal else "", **ctx}, status_code=status)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _error(request: Request, status: int, text: str) -> Response:
    st = request.app.state.web
    back = portal_url(st) if st.portal is not None else "/"
    return _page(request, "portal_error.html", {"text": text, "back": back}, status)


async def login_portal(request: Request) -> Response:
    """POST /login/portal — form tự gửi từ cổng (thân `token`, tuỳ chọn `next`). Mọi lỗi → 4xx + trang "quay lại cổng" (không nêu lý do
    chi tiết; lý do nằm trong audit của daemon)."""
    from ..rpc import RpcError
    from .app import _login_ok, _web_notify, ws

    st = ws(request)
    if st.portal is None:
        return Response("Not Found", status_code=404, media_type="text/plain")
    if request.method != "POST":
        return _error(request, 405, "Đường vào Studio chỉ nhận yêu cầu từ cổng đăng nhập.")
    host = request.headers.get("host", "").lower()
    if not st.is_public(host):
        return _error(request, 403, "Địa chỉ không đúng — hãy vào Studio từ cổng đăng nhập.")
    if request.url.query:  # token không bao giờ được nằm trong URL (lịch sử, log proxy, Referer)
        return _error(request, 400, "Yêu cầu không hợp lệ — hãy vào lại từ cổng đăng nhập.")
    origin = request.headers.get("origin")
    if origin not in {st.portal.origin, *(o for o in st.origins if o.startswith("https://"))}:
        return _error(request, 403, "Yêu cầu không đến từ cổng đăng nhập.")
    form = await request.form()
    token = form.get("token")
    if not isinstance(token, str) or not token or len(token) > 4096:
        return _error(request, 400, "Yêu cầu không hợp lệ — hãy vào lại từ cổng đăng nhập.")
    try:
        r = await st.client.call("studio.portal_login", {"token": token, "host": host})
    except RpcError as e:
        log.info("đăng nhập qua cổng bị từ chối (%s)", (getattr(e, "data", None) or {}).get("reason") if isinstance(getattr(e, "data", None), dict) else "?")
        return _error(request, 401, "Phiên vào Studio không hợp lệ hoặc đã hết hạn. Quay lại cổng để vào lại.")
    sess = st.auth.new_session()
    sess.portal = {k: r.get(k) for k in ("account_id", "role", "email", "name", "realm", "roster_seq")}
    await _web_notify(request, "web.login", {"method": "portal", "ip": _ip_of(request), "ua_label": _ua_label_of(request)})
    target = safe_next(str(form.get("next") or ""))
    if st.portal.handoff_page:
        return _handoff_page(request, sess, target or "/manager")
    # 303 + khoá phiên trong FRAGMENT như mọi đăng nhập (`_login_ok`; khoá không bao giờ nằm trong HTML). Cookie SameSite=Strict vẫn được
    # gửi ở điều hướng kế tiếp vì cổng (`hub.<zone>`) và Studio (`st-<id>.<zone>`) CÙNG site — điều kiện của hợp đồng (docs/dev-notes/studio-s2.md).
    return _login_ok(request, sess, target=target or "/manager")


def _handoff_page(request: Request, sess: Any, target: str) -> Response:
    """Biến thể tên miền riêng: trang 200 đặt cookie phiên (đặt cookie trên phản hồi cross-site được — chỉ GỬI mới bị SameSite chặn) rồi
    `handoff.js` gửi form POST cùng origin tới `FINISH_PATH`. Trang KHÔNG chứa khoá `k` (chỉ đích nội bộ đã lọc bằng `safe_next`)."""
    import time as _t

    from .app import set_session_cookie

    sess.extra[HANDOFF_KEY] = (target, _t.time() + HANDOFF_TTL_S)
    resp = _page(request, "portal_handoff.html", {"next": target})
    resp.headers["Referrer-Policy"] = "no-referrer"
    set_session_cookie(request, resp, sess)
    return resp


async def login_portal_finish(request: Request) -> Response:
    """POST /login/portal/finish — bước 2 của `handoff_page`: form CÙNG ORIGIN (Origin = chính Studio, `Sec-Fetch-Site: same-origin`),
    phiên vừa tạo ở bước 1 (cookie đã gửi được vì điều hướng cùng site), dấu chờ còn hạn → tiêu dấu (một lần) → 303 `<đích>#k=…`."""
    import time as _t

    from .app import _login_ok, session_of, ws

    st = ws(request)
    if st.portal is None or not st.portal.handoff_page:
        return Response("Not Found", status_code=404, media_type="text/plain")
    host = request.headers.get("host", "").lower()
    origin = request.headers.get("origin")
    if (request.method != "POST" or not st.is_public(host) or origin not in {o for o in st.origins if o.startswith("https://")}
            or request.headers.get("sec-fetch-site") not in (None, "same-origin")):
        return _error(request, 403, "Yêu cầu không hợp lệ — hãy vào lại từ cổng đăng nhập.")
    sess = session_of(request)
    pend = sess.extra.pop(HANDOFF_KEY, None) if sess is not None and portal_session(sess) is not None else None
    if not isinstance(pend, tuple) or len(pend) != 2 or not isinstance(pend[1], float) or pend[1] < _t.time():
        return _error(request, 401, "Phiên vào Studio đã hết hạn. Quay lại cổng để vào lại.")
    return _login_ok(request, sess, target=safe_next(pend[0]) or "/manager")


def _ip_of(request: Request) -> str:
    from .app import _ip

    return _ip(request)


def _ua_label_of(request: Request) -> str:
    from .app import _ua_label

    return _ua_label(request)


def login_redirect(request: Request) -> Response:
    """`/login` trên host public ở chế độ portal: không có cách đăng nhập nào khác → về cổng (giữ `next`)."""
    st = request.app.state.web
    return RedirectResponse(portal_url(st, str(request.query_params.get("next") or "")), status_code=303)


__all__ = ["FINISH_PATH", "LOGIN_PATH", "PortalRevocations", "PortalWeb", "client_meta", "login_portal", "login_portal_finish",
           "login_redirect", "portal_session", "portal_url", "safe_next"]
