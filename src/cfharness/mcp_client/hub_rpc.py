"""RPC MCP tầng hub (mcp_client/hub_layer.py):

- `mcp.hub_list {}` → `{servers: [view], matrix: {accounts, servers}}` — đọc; mọi người gọi đã xác thực (điều phối viên đọc được). Không
  bao giờ giá trị secret (cấu hình chỉ chứa `${TÊN}` + chữ thường; `missing_secrets` = tên secret chưa đặt).
- `mcp.hub_add {name, transport, command?, args?, url?, env?, headers?, scope?, agents?, runtimes?, mode?, local_ok?, require_approval?,
  enabled?, description?}` → `{name, server, warnings}` · `mcp.hub_update {name, …trường cần đổi}` · `mcp.hub_rm {name}` ·
  `mcp.hub_enable {name, enabled}` · `mcp.sync_accounts {name}` → `{name, results: [{account, status, error?}]}`.
- Đăng nhập OAuth theo tài khoản (mcp_client/hub_login.py, §C.2): `mcp.login_start {name, account}` → `{login_id, state, url, …}` ·
  `mcp.login_code {login_id, code}` (URL chuyển hướng hoặc code; xử lý ở nền → `state: verifying`) · `mcp.login_status {login_id}` ·
  `mcp.login_cancel {login_id}`. Cả bốn ∈ HUMAN_ONLY; start/code/cancel ∈ MUTATING (handler gỡ `code` khỏi params trước khi audit đọc;
  kết quả audit chỉ `name`/`status`, không bao giờ link); status là đọc (popup poll 3 s — không ghi audit mỗi lần).
- `mode=oauth`: cùng RPC login, hub dùng PKCE và proxy riêng cho từng run. `mcp.probe` kiểm tra HTTP qua tools/list.
  `mcp.disconnect` ngắt các run đang dùng kết nối và xoá token.
Ghi ∈ `auth.HUMAN_ONLY` (không MANAGER_ALLOWED), ∈ `mcp_server.rpc.MUTATING` (bọc audit). Handler thay `env`/`headers` trong params bằng
danh sách KHOÁ trước khi audit đọc (audit append-only không giữ giá trị cấu hình).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from ..errors import HubError

if TYPE_CHECKING:
    from ..daemon import Daemon

MUTATING_HUB_MCP = ("mcp.hub_add", "mcp.hub_update", "mcp.hub_rm", "mcp.hub_enable", "mcp.sync_accounts", "mcp.probe", "mcp.disconnect")
MUTATING_LOGIN = ("mcp.login_start", "mcp.login_code", "mcp.login_cancel")
HUMAN_ONLY_LOGIN = (*MUTATING_LOGIN, "mcp.login_status")
SPEC_KEYS = ("transport", "command", "args", "url", "env", "headers", "scope", "agents", "runtimes", "mode", "local_ok", "require_approval",
             "enabled", "description")


def _name(p: dict[str, Any]) -> str:
    n = p.get("name")
    if not isinstance(n, str) or not n.strip():
        raise HubError("thiếu tham số 'name'", code=-32602)
    return n.strip()


def _take_spec(p: dict[str, Any]) -> dict[str, Any]:
    """Lấy cấu hình từ params và thay env/headers trong params bằng danh sách khoá (cho audit)."""
    spec = {k: p[k] for k in SPEC_KEYS if k in p}
    for k in ("env", "headers"):
        if isinstance(p.get(k), dict):
            p[k] = sorted(str(x) for x in p[k])
    return spec


def _principal() -> str | None:
    from ..trace import current

    return (current() or {}).get("principal") or None


def register(daemon: "Daemon") -> None:
    s = daemon.hub.hub_mcp  # type: ignore[attr-defined]

    shared = daemon.hub.shared_oauth

    def _list(p: dict[str, Any]) -> dict[str, Any]:
        return {"servers": [s.view(r) for r in s.list()], "matrix": s.matrix(), "logins": daemon.hub.hub_mcp_logins.list_open() + shared.opened()}  # type: ignore[attr-defined]

    def _add(p: dict[str, Any]) -> dict[str, Any]:
        spec = _take_spec(p)
        return s.add({"name": _name(p), **spec}, created_by=_principal())

    def _update(p: dict[str, Any]) -> dict[str, Any]:
        spec = _take_spec(p)
        if not spec:
            raise HubError("không có trường nào để sửa", code=-32602)
        return s.update(_name(p), spec)

    def _rm(p: dict[str, Any]) -> dict[str, Any]:
        return s.remove(_name(p))

    def _enable(p: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(p.get("enabled"), bool):
            raise HubError("enabled phải là true/false", code=-32602)
        return s.set_enabled(_name(p), p["enabled"])

    async def _sync(p: dict[str, Any]) -> dict[str, Any]:
        plan = s.sync_plan(_name(p))  # đọc DB trên luồng daemon; chỉ phần chạy `claude mcp add` sang thread (không chặn event loop)
        runner = getattr(daemon.hub, "hub_mcp_runner", None)  # test cắm runner giả — không bao giờ chạy claude thật
        return await asyncio.get_running_loop().run_in_executor(None, lambda: s.sync_run(plan, runner=runner))

    lg = daemon.hub.hub_mcp_logins  # type: ignore[attr-defined]

    def _login_id(p: dict[str, Any]) -> str:
        v = p.get("login_id")
        if not isinstance(v, str) or not v.strip():
            raise HubError("thiếu tham số 'login_id'", code=-32602)
        return v.strip()

    async def _login_start(p: dict[str, Any]) -> dict[str, Any]:
        if s.get(_name(p))["mode"] == "oauth":
            return await shared.start(_name(p), public=p.get("public") is True)
        return await lg.start(_name(p), p.get("account"))

    async def _login_code(p: dict[str, Any]) -> dict[str, Any]:
        code = p.pop("code", None)  # URL chuyển hướng chứa code dùng một lần — gỡ khỏi params TRƯỚC khi audit đọc
        p.pop("redirect_url", None)
        if p.get("login_id") is None:  # callback công khai của web: lượt tìm theo `state` trong URL (chỉ OAuth dùng chung)
            return await shared.callback(code)
        if _login_id(p) in shared.logins:
            return await shared.callback(code, _login_id(p))
        return await lg.submit(_login_id(p), code)

    def _login_status(p: dict[str, Any]) -> dict[str, Any]:
        if _login_id(p) in shared.logins:
            return shared.status(_login_id(p))
        return lg.status(_login_id(p))

    async def _login_cancel(p: dict[str, Any]) -> dict[str, Any]:
        if _login_id(p) in shared.logins:
            return shared.cancel(_login_id(p))
        return await lg.cancel(_login_id(p))

    async def _probe(p: dict[str, Any]) -> dict[str, Any]:
        return await shared.probe(_name(p))

    async def _disconnect(p: dict[str, Any]) -> dict[str, Any]:
        return await shared.disconnect(_name(p))

    daemon.methods.update({"mcp.probe": _probe, "mcp.disconnect": _disconnect})

    daemon.methods.update({"mcp.login_start": _login_start, "mcp.login_code": _login_code, "mcp.login_status": _login_status,
                           "mcp.login_cancel": _login_cancel})
    daemon.methods.update({"mcp.hub_list": _list, "mcp.hub_add": _add, "mcp.hub_update": _update, "mcp.hub_rm": _rm,
                           "mcp.hub_enable": _enable, "mcp.sync_accounts": _sync})


__all__ = ["HUMAN_ONLY_LOGIN", "MUTATING_HUB_MCP", "MUTATING_LOGIN", "register"]
