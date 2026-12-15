"""Trang MCP (Cài đặt › MCP): hai tầng.

- "MCP của cfharness" (tầng hub, mcp_client/hub_layer.py, plan-parallel-perf-mcp-accounts §C): thêm/sửa/bật/tắt/xoá/phát tán qua
  `ACTIONS` (`hub_mcp_*` → RPC `mcp.hub_*`, HUMAN_ONLY, audit `web`, hộp xác nhận). Giá trị bí mật chỉ là `${TÊN}` chọn từ secret store
  (tên, không bao giờ giá trị); form chỉ có `?edit=<tên>` (không JS bắt buộc). Ma trận phát tán server × tài khoản (`mode=accounts`).
- "MCP theo tài khoản": danh sách THÔ, CHỈ ĐỌC các MCP server do `claude` quản lý theo từng tài khoản (như trước).

MCP bên thứ ba do chính `claude` giữ (`claude mcp add/login`, connector claude.ai); hub không còn lớp chính sách nào (gán theo agent,
tin cậy, include/exclude/duyệt tool, annotations): mọi agent dùng mọi server của tài khoản Claude đang chạy run.

- `GET /mcp`: RPC `mcp.list` `{}` → `{"accounts": [{"id", "label", "config_path", "servers": [{"name", "transport", "target"}], "error"}]}`
  (đọc `.claude.json`, không có trạng thái kết nối). Nhóm theo tài khoản; lỗi theo tài khoản; trạng thái trống.
- URL cũ (`/mcp/{name}`, `/mcp/{name}/tool`, `/mcp/agent/{id}`) → chuyển về `/mcp` (bookmark cũ không 500).
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..rpc import DaemonUnavailable, RpcError
from .app import err_text, render, rpc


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
    edit_name = str(request.query_params.get("edit") or "")
    edit = next((x for x in hub.get("servers") or [] if isinstance(x, dict) and x.get("name") == edit_name), None)
    total = sum(len(a["servers"]) for a in accounts)
    return await render(request, "mcp.html", {"nav": "mcp", "accounts": accounts, "total": total, "error": error, "hub": hub,
                                              "hub_error": hub_error, "secret_names": secret_names, "edit": edit,
                                              "edit_form": form_values(edit), "runtimes": RUNTIMES})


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
    p: dict[str, Any] = {"name": name, "transport": tr, "scope": "agents" if agents else "all", "agents": agents,
                         "runtimes": [str(x) for x in f.getlist("runtimes") if str(x) in RUNTIMES] or list(RUNTIMES),
                         "mode": "accounts" if f.get("mode") == "accounts" else "run", "local_ok": f.get("local_ok") == "on",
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
    actions["hub_mcp_sync"] = Action("mcp.sync_accounts", lambda f: {"name": _req(f, "name", "tên")}, _sync_ok,
                                     confirm=lambda f: f"Phát tán MCP «{f.get('name')}» sang cấu hình claude của MỌI tài khoản còn thiếu "
                                                       "(claude mcp add --scope user)? Sau đó đăng nhập OAuth một lần trên mỗi tài khoản.")


def _sync_ok(r: Any, f: Any) -> str:
    res = (r or {}).get("results") or []
    added = sum(1 for x in res if x.get("status") == "added")
    errs = [str(x.get("account")) for x in res if x.get("status") == "error"]
    return f"Đã phát tán MCP {f.get('name')}: thêm vào {added} tài khoản" + (f"; lỗi ở {', '.join(errs)}" if errs else "")


async def legacy_redirect(request: Request) -> Response:
    """Trang chính sách MCP cũ đã gỡ → về danh sách."""
    return RedirectResponse("/mcp", status_code=303)


def routes() -> list[Any]:
    from starlette.routing import Route

    return [
        Route("/mcp", mcp_page),
        Route("/mcp/{rest:path}", legacy_redirect, methods=["GET", "HEAD", "POST"]),
    ]
