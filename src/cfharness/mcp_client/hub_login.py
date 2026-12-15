"""Đăng nhập OAuth cho MCP tầng hub (`mode=accounts`) trên TỪNG tài khoản Claude — popup ở ma trận server × tài khoản
(plan-parallel-perf-mcp-accounts §C.2, phần trước đây để lại "chưa làm" ở plan-mcp-claude-native.md §6).

`hub.hub_mcp_logins` (`HubMcpLogins`) chạy `claude mcp login <tên> --no-browser` (`LOGIN_ARGS` — đã kiểm với claude thật 2.1.329 ở
plan-mcp-claude-native PR0/PR3: in link authorize rồi hỏi "Or paste the redirect URL here:") trong PTY của `accounts/login.py` (pywinpty
trên Windows), với `CLAUDE_CONFIG_DIR` = thư mục cấu hình của ĐÚNG tài khoản trong ma trận (cấu hình mặc định → không đặt biến, như
`HubMcpService.sync_plan`). Token OAuth do claude giữ (Keychain/thư mục theo `CLAUDE_CONFIG_DIR`) — hub không bao giờ thấy.

Luồng (RPC ở mcp_client/hub_rpc.py):
- `start(name, account)` → lượt `ml_…` {state: pending, url}. Mỗi (server, tài khoản) MỘT lượt đang mở (lượt thứ hai → Conflict); tổng
  ≤ `MAX_LOGINS`. Chỉ server `mode=accounts` http/sse đang bật và ĐÃ có trong cấu hình claude của tài khoản (ô `present`).
- `submit(login_id, code)`: người dán URL chuyển hướng (hoặc code nếu CLI hỏi) → gõ vào CLI ở NỀN (RPC trả ngay, state `verifying`);
  kết quả qua `status`. URL sai → `failed` (thông điệp cố định, không nhắc lại URL — nó chứa code dùng một lần).
- `status(login_id)`: pending | verifying | done | failed | cancelled | expired. Claude tự xong qua callback localhost (đăng nhập trên
  trình duyệt của chính máy hub) → `done`.
- `cancel(login_id)`: giết cả nhóm tiến trình. Hết `ttl_s` → giết + `expired`. `close_all` ở `Hub.stop`.
- Xong (`done`, CLI báo thành công) → ghi `hub_state hub_mcp.logins` {server: {tài khoản: thời điểm}} → ma trận hiện "đã đăng nhập"
  (khoá ∈ `hub_transfer.MACHINE_STATE`: token nằm ở máy này).

KHÔNG BAO GIỜ đưa vào log / audit / thông báo lỗi: code, URL chuyển hướng, token; link authorize chỉ trả trong kết quả `start`/`status`
(cho người mở), log chỉ ghi host. Ghi (start/code/cancel) ∈ `auth.HUMAN_ONLY` + MUTATING (handler gỡ `code` trước khi audit đọc params);
`status` chỉ đọc (không audit mỗi lần poll), vẫn HUMAN_ONLY (link authorize).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlsplit

from ..errors import Conflict, HubError, NotFound

if TYPE_CHECKING:
    from ..hub import Hub

log = logging.getLogger("cfharness.mcp_client.hub_login")

STATE_KEY = "hub_mcp.logins"  # hub_state {server: {tài khoản: iso}} — ∈ hub_transfer.MACHINE_STATE
LOGIN_TTL_S = 600.0
DONE_KEEP_S = 600.0  # giữ kết quả lượt đã xong để popup poll đọc được
MAX_LOGINS = 4
URL_WAIT_S = 45.0
DEFAULT_ACCOUNT = "default"
STATES = ("pending", "verifying", "done", "failed", "cancelled", "expired")
_STRIP_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE")


def login_args(name: str) -> tuple[str, ...]:
    """`claude mcp login <tên> --no-browser` — MỘT chỗ duy nhất (accounts/login.mcp_login_args, đã kiểm claude 2.1.329)."""
    from ..accounts.login import mcp_login_args

    return mcp_login_args(name)


def _host(url: str) -> str:
    try:
        return urlsplit(url).hostname or "?"
    except ValueError:
        return "?"


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class _Login:
    def __init__(self, handle: Any, name: str, account: str, ttl_s: float) -> None:
        self.handle = handle
        self.name = name
        self.account = account
        self.state = "pending"
        self.error: str | None = None
        self.confirmed = False
        self.deadline = time.monotonic() + ttl_s
        self.expires_at = _iso(time.time() + ttl_s)
        self.ended_at: float | None = None
        self.timer: asyncio.TimerHandle | None = None
        self.task: asyncio.Task[Any] | None = None

    @property
    def open(self) -> bool:
        return self.state in ("pending", "verifying")

    def view(self, login_id: str) -> dict[str, Any]:
        out: dict[str, Any] = {"login_id": login_id, "name": self.name, "account": self.account, "state": self.state,
                               "expires_at": self.expires_at}
        if self.state == "pending":
            out["url"] = self.handle.url
        if self.error:
            out["error"] = self.error
        if self.state == "done":
            out["confirmed"] = self.confirmed
        return out


Starter = Callable[..., Any]  # (binary, env, *, args, url_finder, what, cwd, timeout) → LoginHandle (awaitable)


class HubMcpLogins:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self.ttl_s = LOGIN_TTL_S
        self._logins: dict[str, _Login] = {}

    # ------------------------------------------------------------------ đích
    def _target(self, name: str, account: str) -> dict[str, Any]:
        svc = self.hub.hub_mcp  # type: ignore[attr-defined]
        row = svc.get(name)
        if row["mode"] != "accounts":
            raise HubError("chỉ server mode=accounts mới đăng nhập theo tài khoản (server mode=run do cfharness tự nạp)", code=-32602)
        if row["transport"] == "stdio":
            raise HubError(f"MCP '{name}' là stdio — không có đăng nhập OAuth", code=-32602)
        if not row["enabled"]:
            raise HubError(f"MCP '{name}' đang tắt — bật trước khi đăng nhập", code=-32602)
        t = next((x for x in svc._targets() if str(x["id"] or DEFAULT_ACCOUNT) == account), None)
        if t is None:
            raise NotFound(f"không có tài khoản '{account}' trong ma trận MCP")
        if name not in t["servers"]:
            raise HubError(f"tài khoản '{account}' chưa có MCP '{name}' — bấm «Phát tán» trước rồi đăng nhập", code=-32602)
        return t

    def _env(self, config_dir: str | None) -> dict[str, str]:
        from ..runtime.claude_cli import child_env

        env = child_env(self._claude_cfg())
        for k in list(env):
            if k in _STRIP_ENV or k.startswith("CLAUDE_CODE_"):
                env.pop(k, None)
        env.pop("CLAUDE_CONFIG_DIR", None)
        if config_dir:
            env["CLAUDE_CONFIG_DIR"] = config_dir
        else:
            from ..transfer_sessions import TEST_ENV

            if os.environ.get("CFHARNESS_TESTING") == "1" and os.environ.get(TEST_ENV):  # test: cấu hình mặc định = thư mục tạm
                env["CLAUDE_CONFIG_DIR"] = os.environ[TEST_ENV]
        return env

    def _claude_cfg(self) -> dict[str, Any]:
        return dict((self.hub.config.data.get("runtime") or {}).get("claude") or {})

    def _cwd(self) -> str:
        from pathlib import Path

        d = Path(self.hub.paths.home) / "claude-config" / ".mcp-cwd"  # cwd trung lập: không nạp .mcp.json project của cwd daemon
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        return str(d)

    # ------------------------------------------------------------------ vòng đời
    def _prune(self) -> None:
        now = time.monotonic()
        for lid, s in list(self._logins.items()):
            if not s.open and s.ended_at is not None and now - s.ended_at > DONE_KEEP_S:
                self._logins.pop(lid, None)

    def _active(self, name: str, account: str) -> str | None:
        for lid, s in self._logins.items():
            if s.open and s.name == name and s.account == account:
                return lid
        return None

    async def start(self, name: Any, account: Any) -> dict[str, Any]:
        from ..auth import require_human

        require_human("đăng nhập MCP theo tài khoản")
        name = str(name or "").strip()
        account = str(account or "").strip() or DEFAULT_ACCOUNT
        if not name:
            raise HubError("thiếu tham số 'name'", code=-32602)
        self._prune()
        t = self._target(name, account)
        if self._active(name, account):
            raise Conflict(f"đang có lượt đăng nhập MCP '{name}' cho tài khoản '{account}' — hoàn tất hoặc huỷ lượt đó trước")
        if sum(1 for s in self._logins.values() if s.open) >= MAX_LOGINS:
            raise Conflict(f"đã có {MAX_LOGINS} lượt đăng nhập MCP đang mở — hoàn tất hoặc huỷ bớt")
        from ..accounts.login import find_any_url, start_login

        starter: Starter = getattr(self.hub, "hub_mcp_login_starter", None) or start_login  # test có thể cắm starter giả
        binary = str(self._claude_cfg().get("binary") or "claude")
        lid = "ml_" + uuid.uuid4().hex[:12]
        # chỗ giữ TRƯỚC khi await (start mất tới URL_WAIT_S): lượt thứ hai cùng (server, tài khoản) trong lúc chờ link → Conflict
        placeholder = _Login(None, name, account, self.ttl_s)
        self._logins[lid] = placeholder
        try:
            handle = await starter(binary, self._env(t["config_dir"]), URL_WAIT_S, login_args(name), url_finder=find_any_url,
                                   what=f"claude mcp login {name}", cwd=self._cwd())
        except BaseException:
            self._logins.pop(lid, None)
            raise
        if not str(getattr(handle, "url", "") or "").startswith("https://"):
            self._logins.pop(lid, None)
            await handle.close()
            raise HubError("`claude mcp login` không đưa link https hợp lệ — thử lại")
        if self._logins.get(lid) is not placeholder:  # bị huỷ trong lúc chờ link
            await handle.close()
            raise HubError("lượt đăng nhập đã bị huỷ")
        placeholder.handle = handle
        try:
            placeholder.timer = asyncio.get_running_loop().call_later(self.ttl_s, self._expire_soon, lid)
        except RuntimeError:  # pragma: no cover — luôn trong loop của daemon
            pass
        log.info("mcp login: mở lượt %s (server %s, tài khoản %s, host %s)", lid, name, account, _host(handle.url))
        return placeholder.view(lid)

    def _get(self, login_id: Any) -> tuple[str, _Login]:
        lid = str(login_id or "")
        s = self._logins.get(lid)
        if s is None or s.handle is None:
            raise NotFound("lượt đăng nhập MCP không tồn tại hoặc đã hết hạn — bấm «Đăng nhập» lại")
        return lid, s

    async def submit(self, login_id: Any, code: Any) -> dict[str, Any]:
        from ..auth import require_human
        from ..redact import register_secret_values

        require_human("đăng nhập MCP theo tài khoản")
        value = str(code or "").strip()
        if not value:
            raise HubError("chưa dán URL chuyển hướng / code", code=-32602)
        register_secret_values(value)  # chứa code dùng một lần — che theo giá trị ngay (log/lỗi)
        lid, s = self._get(login_id)
        self._poll(lid, s)
        if s.state != "pending":
            raise Conflict("lượt đăng nhập này không còn chờ URL — bấm «Đăng nhập» lại")
        s.state = "verifying"
        from ..aiotasks import spawn

        s.task = spawn(self._finish(lid, s, value), name=f"mcp-login-submit:{lid}")
        return s.view(lid)

    async def _finish(self, lid: str, s: _Login, value: str) -> None:
        try:
            ok = await s.handle.submit_redirect(value)
        except asyncio.CancelledError:
            raise
        except HubError as e:  # thông điệp của login.py không bao giờ nhắc lại URL/code
            self._end(lid, s, "failed", error=e.message)
            return
        except Exception as e:  # fail-closed: lỗi lạ = thất bại, chỉ tên lớp lỗi
            log.debug("mcp login %s: lỗi %s", lid, type(e).__name__, exc_info=True)
            self._end(lid, s, "failed", error=f"lỗi khi gửi URL vào claude ({type(e).__name__}) — bấm «Đăng nhập» lại")
            return
        if ok:
            self._end(lid, s, "done", confirmed=True)
        else:
            self._end(lid, s, "failed", error="claude đã thoát mà không báo đăng nhập thành công — kiểm tra bằng `claude mcp list` "
                                               "trên tài khoản này, hoặc bấm «Đăng nhập» lại")

    def _end(self, lid: str, s: _Login, state: str, *, error: str | None = None, confirmed: bool = False) -> None:
        if not s.open:
            return
        s.state, s.error, s.confirmed, s.ended_at = state, error, confirmed, time.monotonic()
        if s.timer is not None:
            s.timer.cancel()
            s.timer = None
        if state == "done" and confirmed:
            self._record(s.name, s.account)
        log.info("mcp login: lượt %s kết thúc — %s", lid, state)

    def _poll(self, lid: str, s: _Login) -> None:
        """Lượt còn `pending`: tiến trình đã tự thoát (claude nhận callback localhost / lỗi) hoặc quá hạn → chốt trạng thái."""
        if s.state != "pending" or s.handle is None:
            return
        if time.monotonic() > s.deadline:
            self._end(lid, s, "expired", error="lượt đăng nhập đã hết hạn — bấm «Đăng nhập» lại")
            self._close_soon(s)
            return
        out = s.handle.exited_ok() if hasattr(s.handle, "exited_ok") else None
        if out is True:
            self._end(lid, s, "done", confirmed=True)
            self._close_soon(s)
        elif out is False:
            self._end(lid, s, "failed", error="claude mcp login đã thoát trước khi nhận URL chuyển hướng — bấm «Đăng nhập» lại")
            self._close_soon(s)

    def status(self, login_id: Any) -> dict[str, Any]:
        self._prune()
        lid, s = self._get(login_id)
        self._poll(lid, s)
        return s.view(lid)

    def list_open(self) -> list[dict[str, Any]]:
        """Lượt đang mở cho ma trận (`mcp.hub_list` — mọi người gọi đã xác thực đọc được): KHÔNG có link authorize (chỉ `mcp.login_status`,
        HUMAN_ONLY)."""
        out = []
        for lid, s in list(self._logins.items()):
            if s.handle is None:
                continue
            self._poll(lid, s)
            if s.open:
                out.append({"login_id": lid, "name": s.name, "account": s.account, "state": s.state})
        return out

    async def cancel(self, login_id: Any) -> dict[str, Any]:
        from ..auth import require_human

        require_human("đăng nhập MCP theo tài khoản")
        lid = str(login_id or "")
        s = self._logins.get(lid)
        if s is None:
            return {"login_id": lid, "state": "cancelled"}
        if s.handle is None:  # còn đang chờ link — start() tự đóng handle khi thấy chỗ giữ đã mất
            self._logins.pop(lid, None)
            return {"login_id": lid, "state": "cancelled"}
        self._end(lid, s, "cancelled")
        await self._close(s)
        return s.view(lid)

    async def _close(self, s: _Login) -> None:
        if s.timer is not None:
            s.timer.cancel()
            s.timer = None
        if s.task is not None and not s.task.done():
            s.task.cancel()
        if s.handle is not None:
            try:
                await s.handle.close()  # giết cả nhóm tiến trình (kill_tree)
            except Exception:  # best-effort: close idempotent, lỗi đóng không được che kết quả
                log.debug("không đóng được lượt đăng nhập MCP", exc_info=True)

    def _close_soon(self, s: _Login) -> None:
        from ..aiotasks import spawn

        try:
            spawn(self._close(s), name="mcp-login-close")
        except RuntimeError:  # pragma: no cover — ngoài loop
            pass

    def _expire_soon(self, lid: str) -> None:
        s = self._logins.get(lid)
        if s is None or not s.open:
            return
        if s.task is not None and not s.task.done():  # đang gửi URL — để submit_redirect tự hết giờ
            return
        self._end(lid, s, "expired", error="lượt đăng nhập đã hết hạn — bấm «Đăng nhập» lại")
        self._close_soon(s)

    async def close_all(self) -> None:
        for lid, s in list(self._logins.items()):
            self._end(lid, s, "cancelled")
            await self._close(s)
        self._logins.clear()

    # ------------------------------------------------------------------ ghi nhận đăng nhập (cho ma trận)
    def _record(self, name: str, account: str) -> None:
        try:
            st = self.hub.store.state_get(STATE_KEY)
            st = dict(st) if isinstance(st, dict) else {}
            per = dict(st.get(name) or {})
            per[account] = _iso(time.time())
            st[name] = per
            self.hub.store.state_set(STATE_KEY, st)
        except Exception:  # best-effort: chỉ là dấu cho ma trận — đăng nhập vẫn nằm ở claude
            log.debug("không ghi được dấu đăng nhập MCP", exc_info=True)


def recorded(hub: Any) -> dict[str, dict[str, str]]:
    """{server: {tài khoản: iso}} — các lần đăng nhập thành công qua hub (dấu cho ma trận, không phải nguồn sự thật)."""
    try:
        st = hub.store.state_get(STATE_KEY)
    except Exception:  # best-effort: không đọc được = chưa có dấu
        log.debug("không đọc được dấu đăng nhập MCP", exc_info=True)
        return {}
    return {str(k): {str(a): str(t) for a, t in (v or {}).items()} for k, v in (st or {}).items() if isinstance(v, dict)} \
        if isinstance(st, dict) else {}


def forget(hub: Any, name: str) -> None:
    """Server bị xoá khỏi tầng hub → bỏ dấu đăng nhập (thêm lại sau không hiện nhầm "đã đăng nhập")."""
    try:
        st = hub.store.state_get(STATE_KEY)
        if isinstance(st, dict) and name in st:
            st = dict(st)
            st.pop(name, None)
            hub.store.state_set(STATE_KEY, st)
    except Exception:  # best-effort: dấu cho ma trận
        log.debug("không xoá được dấu đăng nhập MCP", exc_info=True)


def attach(hub: "Hub") -> None:
    hub.hub_mcp_logins = HubMcpLogins(hub)  # type: ignore[attr-defined]


__all__ = ["HubMcpLogins", "STATE_KEY", "attach", "forget", "login_args", "recorded"]
