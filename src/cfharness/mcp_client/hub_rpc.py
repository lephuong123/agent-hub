"""RPC MCP tầng hub (mcp_client/hub_layer.py):

- `mcp.hub_list {}` → `{servers: [view], matrix: {accounts, servers}}` — đọc; mọi người gọi đã xác thực (điều phối viên đọc được). Không
  bao giờ giá trị secret (cấu hình chỉ chứa `${TÊN}` + chữ thường; `missing_secrets` = tên secret chưa đặt).
- `mcp.hub_add {name, transport, command?, args?, url?, env?, headers?, scope?, agents?, runtimes?, mode?, local_ok?, require_approval?,
  enabled?, description?}` → `{name, server, warnings}` · `mcp.hub_update {name, …trường cần đổi}` · `mcp.hub_rm {name}` ·
  `mcp.hub_enable {name, enabled}` · `mcp.sync_accounts {name}` → `{name, results: [{account, status, error?}]}`.
Ghi ∈ `auth.HUMAN_ONLY` (không MANAGER_ALLOWED), ∈ `mcp_server.rpc.MUTATING` (bọc audit). Handler thay `env`/`headers` trong params bằng
danh sách KHOÁ trước khi audit đọc (audit append-only không giữ giá trị cấu hình).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from ..errors import HubError

if TYPE_CHECKING:
    from ..daemon import Daemon

MUTATING_HUB_MCP = ("mcp.hub_add", "mcp.hub_update", "mcp.hub_rm", "mcp.hub_enable", "mcp.sync_accounts")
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

    def _list(p: dict[str, Any]) -> dict[str, Any]:
        return {"servers": [s.view(r) for r in s.list()], "matrix": s.matrix()}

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

    daemon.methods.update({"mcp.hub_list": _list, "mcp.hub_add": _add, "mcp.hub_update": _update, "mcp.hub_rm": _rm,
                           "mcp.hub_enable": _enable, "mcp.sync_accounts": _sync})


__all__ = ["MUTATING_HUB_MCP", "register"]
