"""Trang MCP (Cài đặt › MCP): hai tầng.

- "MCP của cfharness" (tầng hub, mcp_client/hub_layer.py, plan-parallel-perf-mcp-accounts §C): thêm/sửa/bật/tắt/xoá/phát tán qua
  `ACTIONS` (`hub_mcp_*` → RPC `mcp.hub_*`, HUMAN_ONLY, audit `web`, hộp xác nhận). Giá trị bí mật chỉ là `${TÊN}` chọn từ secret store
  (tên, không bao giờ giá trị); form chỉ có `?edit=<tên>` (không JS bắt buộc). Ma trận phát tán server × tài khoản (`mode=accounts`).
- Đăng nhập OAuth theo ô ma trận (§C.2, mcp_client/hub_login.py): nút «Đăng nhập» → popup (`<dialog id="modal-dlg">` + partial htmx
  `GET /mcp/login?name=&account=`, như popup Tài khoản AI) → form POST `/do/hub_mcp_login_start` (CSRF + khoá phiên) → `/mcp?login=<id>`
  mở sẵn popup `GET /mcp/login/<id>`: link authorize (CHỈ chữ "Mở trang đăng nhập · <host>", `rel=noopener noreferrer`, chỉ https) + ô dán
  URL chuyển hướng (`type=password`, `secret_fields` — không bao giờ vào trang xác nhận/HTML/audit) → `/do/hub_mcp_login_code`; trong popup
  một ô nhỏ poll `GET /mcp/login/<id>?poll=1` mỗi 3 s (không đè ô đang dán) — trạng thái đổi → trả cả popup (`HX-Retarget: #modal-body`);
  xong → `data-modal-done` (app.js đóng popup + tải lại `/mcp` để ô ma trận cập nhật).
- "MCP theo tài khoản": danh sách THÔ, CHỈ ĐỌC các MCP server do `claude` quản lý theo từng tài khoản (như trước).

MCP bên thứ ba do chính `claude` giữ (`claude mcp add/login`, connector claude.ai); hub không còn lớp chính sách nào (gán theo agent,
tin cậy, include/exclude/duyệt tool, annotations): mọi agent dùng mọi server của tài khoản Claude đang chạy run.

- `GET /mcp`: RPC `mcp.list` `{}` → `{"accounts": [{"id", "label", "config_path", "servers": [{"name", "transport", "target"}], "error"}]}`
  (đọc `.claude.json`, không có trạng thái kết nối). Nhóm theo tài khoản; lỗi theo tài khoản; trạng thái trống.
- URL cũ (`/mcp/{name}`, `/mcp/{name}/tool`, `/mcp/agent/{id}`) → chuyển về `/mcp` (bookmark cũ không 500).
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlencode, urlsplit

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from ..rpc import DaemonUnavailable, RpcError
from .app import err_text, render, rpc, session_of, ws

LOGIN_ID_RE = re.compile(r"^ml_[0-9a-f]{12}$")
ACCOUNT_RE = re.compile(r"^(default|[A-Za-z0-9_\-]{1,40})$")
SERVER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
OPEN_STATES = ("pending", "verifying")


def accounts_view(res: Any) -> list[dict[str, Any]]:
    """Kết quả `mcp.list` → danh sách tài khoản đã chuẩn hoá cho template (bỏ phần tử sai kiểu, không bao giờ ném)."""
    out: list[dict[str, Any]] = []
    raw = res.get("accounts") if isinstance(res, dict) else None
    for a in raw if isinstance(raw, list) else []:
        if not isinstance(a, dict):
            continue
        servers = [{"name": str(s.get("name") or ""), "transport": str(s.get("transport") or ""), "target": str(s.get("target") or "")}
                   for s in a.get("servers") or [] if isinstance(s, dict)]
        out.append({"id": a.get("id"), "label": str(a.get("label") or a.get("id") or "Mặc định của máy"),
                    "config_path": str(a.get("config_path") or ""), "servers": servers, "error": a.get("error") or None})
    return out


async def mcp_page(request: Request) -> Response:
    error = hub_error = None
    try:
        accounts = accounts_view(await rpc(request, "mcp.list", {}))
    except (RpcError, DaemonUnavailable, OSError) as e:
        accounts, error = [], err_text(e)
    hub: dict[str, Any] = {"servers": [], "matrix": {"accounts": [], "servers": []}}
    secret_names: list[str] = []
    try:
        res = await rpc(request, "mcp.hub_list", {})
        if isinstance(res, dict):
            hub = res
        sl = await rpc(request, "secret.list", {})
        secret_names = sorted(str(x.get("name")) for x in sl or [] if isinstance(x, dict) and x.get("name"))
    except (RpcError, DaemonUnavailable, OSError) as e:
        hub_error = err_text(e)
    lid = str(request.query_params.get("login") or "")
    autoopen = f"/mcp/login/{lid}" if LOGIN_ID_RE.match(lid) else None
    edit_name = str(request.query_params.get("edit") or "")
    edit = next((x for x in hub.get("servers") or [] if isinstance(x, dict) and x.get("name") == edit_name), None)
    total = sum(len(a["servers"]) for a in accounts)
    return await render(request, "mcp.html", {"nav": "mcp", "accounts": accounts, "total": total, "error": error, "hub": hub,
                                              "hub_error": hub_error, "secret_names": secret_names, "edit": edit,
                                              "edit_form": form_values(edit), "runtimes": RUNTIMES, "login_autoopen": autoopen,
                                              "open_logins": open_logins(hub), "login_url": login_url})


# ------------------------------------------------------------------ đăng nhập OAuth theo tài khoản (popup)
def login_url(name: str, account: str) -> str:
    return "/mcp/login?" + urlencode({"name": name, "account": account})


def open_logins(hub: Any) -> dict[str, str]:
    """`mcp.hub_list.logins` → {"<server>|<tài khoản>": login_id} cho ô ma trận đang có lượt mở."""
    out: dict[str, str] = {}
    for x in (hub or {}).get("logins") or []:
        if isinstance(x, dict) and LOGIN_ID_RE.match(str(x.get("login_id") or "")) and x.get("state") in OPEN_STATES:
            out[f"{x.get('name')}|{x.get('account')}"] = str(x["login_id"])
    return out


def link_host(url: Any) -> str | None:
    """Host của link authorize — chỉ https (không đưa `javascript:`/link lạ vào href)."""
    u = str(url or "")
    if not u.startswith("https://"):
        return None
    try:
        return urlsplit(u).hostname or None
    except ValueError:
        return None


async def _login_modal(request: Request, ctx: dict[str, Any]) -> Response:
    sess = session_of(request)
    ctx["csrf"] = sess.csrf if sess else ""
    if request.headers.get("hx-request"):
        return ws(request).templates.TemplateResponse(request, "_mcp_login_modal.html", ctx)
    return await render(request, "mcp_login.html", {"nav": "mcp", **ctx})


async def login_new(request: Request) -> Response:
    """Popup bước 1: xác nhận mở lượt đăng nhập cho (server, tài khoản). Chỉ GET + vẽ form (ghi = POST /do/hub_mcp_login_start)."""
    name = str(request.query_params.get("name") or "")
    account = str(request.query_params.get("account") or "")
    if not SERVER_RE.match(name) or not ACCOUNT_RE.match(account):
        raise HTTPException(400, "Server hoặc tài khoản không hợp lệ")
    label = account
    try:
        hub = await rpc(request, "mcp.hub_list", {}) or {}
        label = next((str(a.get("label") or account) for a in (hub.get("matrix") or {}).get("accounts") or []
                      if isinstance(a, dict) and a.get("id") == account), account)
        busy = open_logins(hub).get(f"{name}|{account}")
    except (RpcError, DaemonUnavailable, OSError):
        busy = None
    return await _login_modal(request, {"view": "start", "name": name, "account": account, "account_label": label, "busy": busy})


async def login_view(request: Request) -> Response:
    """Popup bước 2: trạng thái lượt (link + ô dán / đang kiểm / xong / lỗi). `?poll=1`: chỉ ô trạng thái nhỏ — đổi trạng thái thì trả
    cả popup (HX-Retarget) để ô người đang dán không bị đè khi chưa có gì mới."""
    lid = request.path_params["login_id"]
    if not LOGIN_ID_RE.match(lid):
        raise HTTPException(404, "Không có lượt đăng nhập này")
    try:
        st = await rpc(request, "mcp.login_status", {"login_id": lid}) or {}
        error = None
    except (RpcError, DaemonUnavailable, OSError) as e:
        st, error = {"login_id": lid, "state": "gone"}, err_text(e)
    state = str(st.get("state") or "gone")
    poll = request.query_params.get("poll") == "1" and request.headers.get("hx-request")
    since = str(request.query_params.get("s") or "")
    host = link_host(st.get("url"))
    if st.get("account") == "shared" and str(st.get("url") or "").startswith("http://127.0.0.1:"):
        host = "127.0.0.1"
    ctx = {"view": "status", "lg": st, "state": state, "lid": lid, "host": host, "error": error,
           "done_to": "/mcp#mcp-hub"}
    if poll and state == since and state in OPEN_STATES:
        return ws(request).templates.TemplateResponse(request, "_mcp_login_poll.html", ctx)
    resp = await _login_modal(request, ctx)
    if poll:
        resp.headers["HX-Retarget"] = "#modal-body"
        resp.headers["HX-Reswap"] = "innerHTML"
    return resp



# ------------------------------------------------------------------ MCP tầng hub: form ↔ params
RUNTIMES = ("claude", "codex", "grok", "gemini")


def form_values(row: dict[str, Any] | None) -> dict[str, Any]:
    """Dòng tầng hub → giá trị điền sẵn của form (textarea một mục mỗi dòng)."""
    r = row or {}
    return {"name": r.get("name") or "", "transport": r.get("transport") or "stdio", "command": r.get("command") or "",
            "args": "\n".join(str(a) for a in r.get("args") or []), "url": r.get("url") or "",
            "env": "\n".join(f"{k}={v}" for k, v in (r.get("env") or {}).items()),
            "headers": "\n".join(f"{k}: {v}" for k, v in (r.get("headers") or {}).items()),
            "agents": ",".join(r.get("agents") or []), "runtimes": list(r.get("runtimes") or RUNTIMES), "mode": r.get("mode") or "run",
            "local_ok": bool(r.get("local_ok")), "require_approval": bool(r.get("require_approval")),
            "enabled": True if row is None else bool(r.get("enabled")), "description": r.get("description") or ""}


def _lines(v: Any) -> list[str]:
    return [x.strip() for x in str(v or "").replace("\r", "").split("\n") if x.strip()]


def _pairs(v: Any, sep: str, what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for ln in _lines(v):
        if sep not in ln:
            raise ValueError(f"{what}: mỗi dòng dạng KHOÁ{sep}GIÁ_TRỊ")
        k, x = ln.split(sep, 1)
        out[k.strip()] = x.strip()
    return out


def hub_params(f: Any) -> dict[str, Any]:
    """Form → params `mcp.hub_add|hub_update`. Daemon kiểm hợp lệ (giá trị trông như secret bị từ chối)."""
    name = str(f.get("name") or "").strip()
    if not name:
        raise ValueError("thiếu tên")
    tr = str(f.get("transport") or "stdio")
    if tr not in ("stdio", "http", "sse"):
        raise ValueError("kiểu không hợp lệ")
    headers = _pairs(f.get("headers"), ":", "Header")
    auth_secret = str(f.get("auth_secret") or "").strip()
    if auth_secret:  # chọn secret theo TÊN → header Authorization: Bearer ${TÊN}
        headers["Authorization"] = f"Bearer ${{{auth_secret}}}"
    agents = [x.strip() for x in str(f.get("agents") or "").split(",") if x.strip()]
    if f.get("mode") == "oauth" and not any(x in RUNTIMES for x in f.getlist("runtimes")):
        raise ValueError("Chọn ít nhất một runtime được dùng OAuth.")
    p: dict[str, Any] = {"name": name, "transport": tr, "scope": "agents" if agents else "all", "agents": agents,
                         "runtimes": [str(x) for x in f.getlist("runtimes") if str(x) in RUNTIMES] or list(RUNTIMES),
                         "mode": str(f.get("mode") or "run"), "local_ok": f.get("local_ok") == "on",
                         "require_approval": f.get("require_approval") == "on", "enabled": f.get("enabled") == "on",
                         "description": str(f.get("description") or "").strip() or None}
    if tr == "stdio":
        p.update({"command": str(f.get("command") or "").strip(), "args": _lines(f.get("args")), "env": _pairs(f.get("env"), "=", "Env"),
                  "url": None, "headers": {}})
    else:
        p.update({"url": str(f.get("url") or "").strip(), "headers": headers, "command": None, "args": [], "env": {}})
    return p


def _warn(r: Any) -> str:
    w = (r or {}).get("warnings") or []
    return ("" if not w else " — cảnh báo: " + "; ".join(str(x) for x in w))


def register_actions(actions: dict[str, Any], Action: Any, _req: Any) -> None:
    """Thao tác MCP tầng hub (`/do/hub_mcp_*`): RPC `mcp.hub_*` ∈ HUMAN_ONLY, daemon ghi audit kênh `web` (đã gỡ giá trị env/headers)."""
    actions["hub_mcp_add"] = Action("mcp.hub_add", hub_params, lambda r, f: f"Đã thêm MCP {f.get('name')}" + _warn(r),
                                    confirm=lambda f: f"Thêm MCP «{f.get('name')}» vào tầng hub? cfharness sẽ nạp server này vào run của "
                                                      "các agent trong phạm vi (server chạy NGOÀI sandbox của agent).",
                                    goto=lambda r, f: "/mcp")
    actions["hub_mcp_update"] = Action("mcp.hub_update", hub_params, lambda r, f: f"Đã lưu MCP {f.get('name')}" + _warn(r),
                                       confirm=lambda f: f"Lưu thay đổi MCP «{f.get('name')}»? Run mới dùng cấu hình mới.",
                                       goto=lambda r, f: "/mcp")
    actions["hub_mcp_rm"] = Action("mcp.hub_rm", lambda f: {"name": _req(f, "name", "tên")}, lambda r, f: f"Đã xoá MCP {f.get('name')}",
                                   confirm=lambda f: f"Xoá MCP «{f.get('name')}» khỏi tầng hub? Run mới không còn server này.", danger=True)
    actions["hub_mcp_enable"] = Action("mcp.hub_enable", lambda f: {"name": _req(f, "name", "tên"), "enabled": True},
                                       lambda r, f: f"Đã bật MCP {f.get('name')}",
                                       confirm=lambda f: f"Bật MCP «{f.get('name')}»? Run mới của các agent trong phạm vi sẽ nạp server này.")
    actions["hub_mcp_disable"] = Action("mcp.hub_enable", lambda f: {"name": _req(f, "name", "tên"), "enabled": False},
                                        lambda r, f: f"Đã tắt MCP {f.get('name')}")
    actions["hub_mcp_probe"] = Action("mcp.probe", lambda f: {"name": _req(f, "name", "tên")},
                                     lambda r, f: f"Đã kiểm tra {f.get('name')} · {len(r.get('tools', []))} tool"
                                     if r.get("status") == "connected" else "Chưa kết nối được. Xem trạng thái server trong bảng MCP.",
                                     goto=lambda r, f: "/mcp#mcp-hub")
    actions["hub_mcp_disconnect"] = Action("mcp.disconnect", lambda f: {"name": _req(f, "name", "tên")},
                                          lambda r, f: "Đã ngắt kết nối và gửi yêu cầu thu hồi token." if r.get("revoked")
                                          else "Đã ngắt tại hub. Kiểm tra quyền đã cấp bên nhà cung cấp nếu cần thu hồi hoàn toàn.",
                                          confirm=lambda f: f"Ngắt kết nối {f.get('name')} cho mọi agent, kể cả run đang chạy?",
                                          danger=True, goto=lambda r, f: "/mcp#mcp-hub")
    actions["hub_mcp_sync"] = Action("mcp.sync_accounts", lambda f: {"name": _req(f, "name", "tên")}, _sync_ok,
                                     confirm=lambda f: f"Phát tán MCP «{f.get('name')}» sang cấu hình claude của MỌI tài khoản còn thiếu "
                                                       "(claude mcp add --scope user)? Sau đó đăng nhập OAuth một lần trên mỗi tài khoản.")


    # đăng nhập OAuth theo tài khoản (popup ma trận): start/code/cancel ∈ HUMAN_ONLY + MUTATING; `code` (URL chuyển hướng) chỉ ở POST cuối
    actions["hub_mcp_login_start"] = Action("mcp.login_start", lambda f: {"name": _req(f, "name", "tên"), "account": _req(f, "account", "tài khoản")},
                                            "Đã mở lượt đăng nhập — mở trang đăng nhập rồi dán URL chuyển hướng vào popup",
                                            goto=_login_goto, call=_login_start)
    actions["hub_mcp_login_code"] = Action("mcp.login_code", lambda f: {"login_id": _login_id(f), "code": _code(f)},
                                           "Đã nhận URL chuyển hướng", goto=_login_goto, secret_fields=("code",))
    actions["hub_mcp_login_cancel"] = Action("mcp.login_cancel", lambda f: {"login_id": _login_id(f)}, "Đã huỷ lượt đăng nhập MCP",
                                             goto=lambda r, f: "/mcp#mcp-hub")


def _login_id(f: Any) -> str:
    v = str(f.get("login_id") or "")
    if not LOGIN_ID_RE.match(v):
        raise ValueError("lượt đăng nhập không hợp lệ")
    return v


def _code(f: Any) -> str:
    v = str(f.get("code") or "").strip()
    if not v:
        raise ValueError("chưa dán URL chuyển hướng")
    if any(c.isspace() for c in v) or len(v) > 8192:  # thông điệp lỗi KHÔNG chứa giá trị đã dán
        raise ValueError("URL chuyển hướng không hợp lệ — chép NGUYÊN địa chỉ trên thanh trình duyệt")
    return v


def _login_goto(r: Any, f: Any) -> str:
    lid = str((r or {}).get("login_id") or "") if isinstance(r, dict) else ""
    return f"/mcp?login={lid}#mcp-hub" if LOGIN_ID_RE.match(lid) else "/mcp#mcp-hub"


def _sync_ok(r: Any, f: Any) -> str:
    res = (r or {}).get("results") or []
    added = sum(1 for x in res if x.get("status") == "added")
    errs = [str(x.get("account")) for x in res if x.get("status") == "error"]
    return f"Đã phát tán MCP {f.get('name')}: thêm vào {added} tài khoản" + (f"; lỗi ở {', '.join(errs)}" if errs else "")


async def legacy_redirect(request: Request) -> Response:
    """Trang chính sách MCP cũ đã gỡ → về danh sách."""
    return RedirectResponse("/mcp", status_code=303)


# ------------------------------------------------------------------ callback OAuth dùng chung qua link public (như #137)
OAUTH_CALLBACK = "/mcp/oauth/callback"  # = mcp_client.shared_oauth.PUBLIC_CALLBACK_PATH
_DONE_PAGE = ('<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
              '<meta http-equiv="refresh" content="2;url=/mcp#mcp-hub"><title>MCP</title></head><body>'
              '<p>{msg}</p><p><a href="/mcp#mcp-hub">Quay lại trang MCP</a></p></body></html>')


async def oauth_callback(request: Request) -> Response:
    """Nhà cung cấp OAuth quay về đây khi người bấm Kết nối qua link public (127.0.0.1 là máy CỦA HỌ). Công khai vì cookie phiên
    `SameSite=Strict` không đi theo chuyển hướng khác site; bảo vệ = `state` 256 bit, một lần, ≤ 10 phút do daemon giữ (kẻ không biết
    state không gắn được tài khoản của họ vào hub). Chỉ nhận trên host public; URL (chứa code) chỉ đi qua RPC — không log, không vẽ lại."""
    st = ws(request)
    if not st.public_origin or not st.is_public(request.headers.get("host") or ""):
        raise HTTPException(404)
    query = request.scope.get("query_string", b"").decode("ascii", "replace")
    ok = False
    if len(query) <= 8000 and "state" in request.query_params:
        try:
            await rpc(request, "mcp.login_code", {"code": f"{st.public_origin}{OAUTH_CALLBACK}?{query}"}, audit=True)
            ok = True
        except (RpcError, DaemonUnavailable, OSError):  # fail-closed: lỗi chỉ hiện chữ cố định — URL chứa mã một lần nên không ghi log
            ok = False
    msg = "Đã kết nối MCP. Đang quay lại trang MCP…" if ok else "Không kết nối được. Hãy quay lại trang MCP và thử lại."
    return HTMLResponse(_DONE_PAGE.format(msg=msg), status_code=200 if ok else 400,
                        headers={"cache-control": "no-store", "referrer-policy": "no-referrer"})


async def _login_start(request: Request, p: dict[str, Any]) -> Any:
    """Vào qua link public → daemon dùng callback trên `web.public_origin` thay cho proxy 127.0.0.1 (chỉ đúng trên chính máy hub)."""
    if ws(request).is_public(request.headers.get("host") or ""):
        p = {**p, "public": True}
    return await rpc(request, "mcp.login_start", p, audit=True)


def routes() -> list[Any]:
    from starlette.routing import Route

    return [
        Route("/mcp", mcp_page),
        Route("/mcp/login", login_new),  # TRƯỚC /mcp/{rest:path}
        Route("/mcp/login/{login_id}", login_view),
        Route(OAUTH_CALLBACK, oauth_callback),  # công khai (GuardMiddleware.PUBLIC) — TRƯỚC /mcp/{rest:path}
        Route("/mcp/{rest:path}", legacy_redirect, methods=["GET", "HEAD", "POST"]),
    ]
