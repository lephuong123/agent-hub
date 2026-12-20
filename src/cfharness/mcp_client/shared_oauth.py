"""Một phiên OAuth MCP cho các runtime được phép. Mã uỷ quyền và PKCE chỉ ở RAM, token trong kho riêng của daemon."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from ..auth import require_human
from ..errors import Conflict, HubError, NotFound
from ..redact import redact_str, register_secret_values
from ..secrets import SecretStore
from .hub_login import MAX_LOGINS, LOGIN_TTL_S
from .oauth_http import client_post, discover
from .oauth_proxy import OAuthProxy


@dataclass
class Login:
    name: str
    deadline: float
    state: str = "verifying"
    redirect: str = ""
    url: str = field(default="", repr=False)
    verifier: str = field(default="", repr=False)
    nonce: str = field(default="", repr=False)
    record: dict | None = field(default=None, repr=False)

    def finish(self, state: str) -> None:
        self.state = state
        self.record = None
        self.verifier = self.nonce = self.url = ""


# Người bấm Kết nối qua link public (tunnel): 127.0.0.1 trỏ về máy CỦA HỌ → nhà cung cấp quay về route công khai này của web
# (`web/mcp_pages.py`, `state` một lần là lớp bảo vệ như #137). Gốc lấy từ `web.public_origin` của daemon, không từ tham số.
PUBLIC_CALLBACK_PATH = "/mcp/oauth/callback"


def _key(name: str) -> str:
    return "MCP_OAUTH_" + hashlib.sha256(name.encode()).hexdigest().upper()


class SharedOAuth:
    def __init__(self, hub: Any):
        self.hub = hub
        # Tách hẳn khỏi secret có thể tham chiếu qua ${TÊN} và gói chuyển máy.
        self.store = SecretStore(hub.secrets.dir / "mcp-oauth", env_fallback=False)
        self.proxy = OAuthProxy(self)
        self.locks = defaultdict(asyncio.Lock)
        self.logins: dict[str, Login] = {}
        self.checks: dict[str, dict] = {}
        self.generation: dict[str, int] = defaultdict(int)

    def row(self, name: str) -> dict:
        row = self.hub.hub_mcp.get(name)
        if not row["enabled"] or row["mode"] != "oauth":
            raise HubError("Cần bật server HTTP ở chế độ OAuth dùng chung.")
        return row

    def record(self, row: dict) -> dict | None:
        try:
            rec = json.loads(self.store.get(_key(row["name"])) or "null")
            if isinstance(rec, dict) and rec.get("server") == row["url"] and rec.get("access_token"):
                register_secret_values(rec["access_token"], rec.get("refresh_token"), rec.get("client_secret"))
                return rec
        except (ValueError, OSError):
            pass
        return None

    def mark(self, name: str, state: str, tools: list[str] | None = None) -> None:
        from ..store import now_iso

        check = {"status": state, "checked_at": now_iso()}
        if tools is not None:
            check["tools"] = tools
        elif state == "connected" and "tools" in self.checks.get(name, {}):
            check["tools"] = self.checks[name]["tools"]
        self.checks[name] = check

    def view(self, row: dict) -> dict:
        check = self.checks.get(row["name"], {"status": "unchecked"})
        if row["mode"] != "oauth":
            return check
        rec = self.record(row)
        if not rec:
            return {"status": "needs-auth", "linked": False}
        if rec.get("expires_at") is not None and rec["expires_at"] <= time.time():
            return {"status": "expired", "linked": True, "refreshable": bool(rec.get("refresh_token"))}
        return {**check, "linked": True}

    def invalidate(self, name: str, *, forget: bool) -> None:
        self.generation[name] += 1
        self.proxy.revoke(name=name)
        self.checks.pop(name, None)
        for login in self.logins.values():
            if login.name == name and login.state in ("pending", "verifying"):
                login.finish("cancelled")
        if forget:
            self.store.delete(_key(name))

    def _prune(self) -> None:
        now = time.monotonic()
        for lid, login in list(self.logins.items()):
            if now > login.deadline and login.state in ("pending", "verifying"):
                login.finish("expired")
            if now > login.deadline + 600:
                del self.logins[lid]

    def status(self, lid: str) -> dict:
        self._prune()
        if lid not in self.logins:
            raise NotFound("Lượt đăng nhập đã hết hạn.")
        login = self.logins[lid]
        return {"login_id": lid, "name": login.name, "account": "shared", "state": login.state, "url": login.url}

    def cancel(self, lid: str) -> dict:
        require_human("huỷ đăng nhập MCP dùng chung")
        if self.status(lid)["state"] in ("pending", "verifying"):
            self.logins[lid].finish("cancelled")
        return self.status(lid)

    def opened(self) -> list[dict]:
        self._prune()
        return [{"login_id": lid, "name": l.name, "account": "shared", "state": l.state}
                for lid, l in self.logins.items() if l.state in ("pending", "verifying")]

    def public_redirect(self) -> str:
        from ..web.public import parse_public_origin

        try:
            origin = parse_public_origin(self.hub.config.get("web.public_origin"))
        except ValueError:
            origin = None
        if not origin:
            raise HubError("Chưa cấu hình địa chỉ public của web (web.public_origin) — hãy kết nối từ chính máy chạy hub.")
        return origin + PUBLIC_CALLBACK_PATH

    async def start(self, name: str, *, public: bool = False) -> dict:
        from mcp.client.auth.oauth2 import PKCEParameters

        require_human("kết nối MCP dùng chung")
        row = self.row(name)
        opened = self.opened()
        if len(opened) >= MAX_LOGINS:
            raise Conflict("Có quá nhiều lượt đăng nhập đang mở.")
        if any(l["name"] == name for l in opened):
            raise Conflict("Đang có lượt đăng nhập MCP này.")
        lid = "ml_" + secrets.token_hex(6)
        login = self.logins[lid] = Login(name, time.monotonic() + LOGIN_TTL_S)
        try:
            async with asyncio.timeout(25):
                await self.proxy.start()
                redirect = self.public_redirect() if public else self.proxy.base + "/callback"
                login.redirect = redirect
                rec = await discover(row["url"], redirect)
            if login.state != "verifying":
                raise Conflict("Lượt đăng nhập đã huỷ.")
            pkce = PKCEParameters.generate()
            login.verifier = pkce.code_verifier
            login.nonce = secrets.token_urlsafe(32)
            login.record = rec
            query = {"response_type": "code", "redirect_uri": redirect, "client_id": rec["client_id"],
                     "state": login.nonce, "code_challenge": pkce.code_challenge, "code_challenge_method": "S256",
                     "resource": rec["resource"]}
            if rec.get("scope"):
                query["scope"] = rec["scope"]
            ep = rec["authorize"]
            login.url = ep + ("&" if "?" in ep else "?") + urlencode(query)
            login.state = "pending"
            return self.status(lid)
        except HubError:
            login.finish("failed")
            raise
        except Exception:
            login.finish("failed")
            raise HubError("Không tải được thông tin OAuth hoặc đăng ký ứng dụng MCP.") from None

    async def callback(self, url: str, lid: str | None = None) -> dict:
        self._prune()
        if not isinstance(url, str) or "#" in url or len(url) > 8192:
            raise HubError("Hãy dán nguyên URL chuyển hướng của lượt này.")
        q = parse_qs(urlsplit(url).query)
        matches = [k for k, l in self.logins.items() if l.state == "pending" and q.get("state") == [l.nonce]]
        if len(matches) != 1 or lid is not None and lid != matches[0]:
            raise HubError("Lượt đăng nhập không khớp hoặc đã kết thúc.")
        lid = matches[0]
        login = self.logins[lid]
        redirect = login.redirect
        if not redirect or not url.startswith(redirect + "?"):
            raise HubError("Hãy dán nguyên URL chuyển hướng của lượt này.")
        rec = login.record
        assert rec is not None
        if (("iss" in q or rec["iss_required"]) and q.get("iss") != [rec["issuer"]]) or "error" in q or len(q.get("code", [])) != 1:
            login.finish("failed")
            raise HubError("Máy chủ cấp quyền không khớp hoặc chưa cấp quyền.")
        login.state = "verifying"  # tiêu thụ state trước await
        register_secret_values(q["code"][0], login.verifier)
        try:
            async with asyncio.timeout(20), self.locks[login.name]:
                await self._exchange(login.name, rec, {"grant_type": "authorization_code", "code": q["code"][0],
                                                      "redirect_uri": redirect, "code_verifier": login.verifier}, login)
            self.proxy.revoke(name=login.name)  # run cũ không được mượn danh tính mới
            login.finish("done")
        except Exception:
            login.finish("failed")
            raise HubError("Không đổi được mã OAuth. Hãy đăng nhập lại.") from None
        return self.status(lid)

    async def _exchange(self, name: str, rec: dict, form: dict, login: Login | None = None) -> None:
        version = self.generation[name]
        status, data = await client_post(rec, rec["token"], {**form, "resource": rec["resource"]})
        if version != self.generation[name] or (login and (login.state != "verifying" or time.monotonic() > login.deadline)):
            raise HubError("Phiên OAuth đã thay đổi.")
        if (status != 200 or str(data.get("token_type", "")).lower() != "bearer"
                or not isinstance(data.get("access_token"), str) or not data["access_token"]
                or data.get("refresh_token") is not None and not isinstance(data["refresh_token"], str)):
            if not login and data.get("error") in ("invalid_grant", "invalid_client"):
                self.store.delete(_key(name))
                self.mark(name, "needs-auth")
            raise HubError("Máy chủ từ chối mã hoặc token OAuth.")
        ttl = int(data["expires_in"]) if data.get("expires_in") is not None else None
        now = time.time()
        rec.update(access_token=data["access_token"], refresh_token=data.get("refresh_token") or rec.get("refresh_token"),
                   expires_at=now + ttl if ttl is not None else None, refresh_at=now + max(.8 * ttl, ttl - 60) if ttl else None)
        register_secret_values(rec["access_token"], rec["refresh_token"], rec.get("client_secret"))
        self.store.set(_key(name), json.dumps(rec))
        self.checks.pop(name, None)

    async def bearer(self, name: str, url: str, *, rejected: str | None = None) -> str:
        """Gộp các yêu cầu làm mới đồng thời, kể cả 401 của token đã được thay thế."""
        async with self.locks[name]:
            row = self.row(name)
            rec = self.record(row)
            if not rec or row["url"] != url:
                raise HubError("Cần kết nối lại MCP.")
            expired = rec["expires_at"] is not None and rec["expires_at"] <= time.time()
            due = rec["refresh_at"] is not None and rec["refresh_at"] <= time.time()
            if expired or rejected == rec["access_token"] or (due and rec.get("refresh_token")):
                if not rec.get("refresh_token"):
                    self.mark(name, "expired" if expired else "needs-auth")
                    raise HubError("Cần đăng nhập lại MCP.")
                try:
                    async with asyncio.timeout(15):
                        await self._exchange(name, rec, {"grant_type": "refresh_token", "refresh_token": rec["refresh_token"]})
                except Exception:
                    raise HubError("Không làm mới được token OAuth.") from None
            return rec["access_token"]

    async def disconnect(self, name: str) -> dict:
        require_human("ngắt kết nối MCP dùng chung")
        row = self.hub.hub_mcp.get(name)
        if row["mode"] != "oauth":
            raise HubError("Chỉ ngắt kết nối OAuth dùng chung.")
        rec = self.record(row)
        self.invalidate(name, forget=True)
        revoked = False
        if rec and rec.get("revoke"):
            try:
                async with asyncio.timeout(8):
                    revoked = True
                    for key in ("refresh_token", "access_token"):
                        if rec.get(key):
                            status, _ = await client_post(rec, rec["revoke"], {"token": rec[key], "token_type_hint": key})
                            revoked = revoked and status == 200
            except Exception:  # best-effort: đã xoá token tại hub, báo riêng nếu không thu hồi được ở máy chủ
                revoked = False
        return {"name": name, "revoked": revoked, "status": "needs-auth"}

    async def probe(self, name: str) -> dict:
        """Chỉ initialize và liệt kê tool qua cùng đường truyền của run, không chạy tool."""
        import httpx2
        from mcp import ClientSession, types
        from mcp.client.streamable_http import streamable_http_client

        require_human("kiểm tra kết nối MCP")
        row = self.hub.hub_mcp.get(name)
        if not row["enabled"] or row["mode"] not in ("oauth", "run") or row["transport"] != "http":
            raise HubError("Chỉ kiểm tra server HTTP đang bật của hub.")
        if row["mode"] == "oauth" and not self.record(row):
            return self.view(row)
        self.checks.pop(name, None)
        run = "probe_" + secrets.token_hex(12)
        version = self.generation[name]
        try:
            async with asyncio.timeout(20):
                await self.proxy.start()
                if version != self.generation[name]:
                    raise Conflict("Cấu hình MCP đã đổi.")
                entry = self.proxy.register(run, row)
                tools = []
                async with httpx2.AsyncClient(headers=entry["headers"], trust_env=False) as client:
                    async with streamable_http_client(entry["url"], http_client=client) as streams:
                        async with ClientSession(*streams) as session:
                            await session.initialize()
                            cursor = None
                            for _ in range(20):
                                page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor) if cursor else None)
                                tools.extend(redact_str(t.name)[:128] for t in page.tools)
                                if len(tools) > 2000:
                                    raise HubError("Danh sách tool quá lớn.")
                                cursor = page.next_cursor
                                if not cursor:
                                    break
                            if cursor:
                                raise HubError("Danh sách tool quá lớn.")
                if version == self.generation[name]:
                    self.mark(name, "connected", tools)
        except Exception:  # fail-closed: không để lỗi từ server ngoài lộ URL hay dữ liệu xác thực
            if version == self.generation[name] and self.checks.get(name, {}).get("status") != "needs-auth":
                self.mark(name, "failed")
        finally:
            self.proxy.revoke(run=run)
        return self.view(self.hub.hub_mcp.get(name))
