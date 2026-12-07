"""Trang Admin của hệ trên web (`hub.<zone>/admin`, plan-studio-portal §6b.1, S6b + nhập hub cũ S7). Route thêm vào `PortalWeb`.

Cùng cổng với các trang /admin sẵn có: cookie quản trị riêng (`Path=/admin`, đăng nhập mật khẩu + TOTP), mọi POST qua `form(admin=True)`
(Origin + Sec-Fetch-Site + CSRF gắn phiên quản trị), không script/style inline. Thao tác nặng cần BƯỚC 2 (trang `admin/confirm.html`): xoá
Studio (gõ lại địa chỉ), đổi chủ, gỡ addon AI (`ai.claude`/`ai.byok`), ESTOP toàn máy, tắt đăng nhập qua cổng, thay khoá bí mật / thêm token
Claude (giá trị bí mật CHỈ nhập ở bước 2, không bao giờ hiện lại). Nghiệp vụ ở `admin.AdminOps` (`svc.admin`).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from .admin import ALERT_DEF, ESTOP_REASONS, AdminError

if TYPE_CHECKING:
    from .app import PortalWeb

ACTION_VI = {"wake": "Đánh thức", "sleep": "Cho ngủ", "lock": "Khoá", "unlock": "Mở khoá"}
SECRET_VI = {"google.client_secret": "Google OAuth — client secret", "smtp.password": "SMTP — mật khẩu ứng dụng Gmail",
             "turnstile.secret": "Turnstile — secret key"}
SETTING_VI = {"google.client_id": "Google OAuth — client ID", "smtp.host": "SMTP — máy chủ", "smtp.port": "SMTP — cổng",
              "smtp.user": "SMTP — tài khoản", "smtp.from": "SMTP — người gửi", "smtp.tls": "SMTP — mã hoá (starttls/ssl)",
              "turnstile.site_key": "Turnstile — site key", "terms.url": "Link điều khoản", "privacy.url": "Link quyền riêng tư",
              "landing.tagline": "Khẩu hiệu trang giới thiệu", "ai.queue_url": "Hàng đợi AI local (địa chỉ trên máy này)"}


class AdminWeb:
    def __init__(self, w: "PortalWeb") -> None:
        self.w = w
        self.svc = w.svc
        self.ops = w.svc.admin

    def routes(self) -> list[Any]:
        R = Route
        P = ["POST"]
        return [
            R("/admin", self.overview), R("/admin/estop", self.estop, methods=P), R("/admin/alerts/{code}/ack", self.alert_ack, methods=P),
            R("/admin/accounts/{aid}/view", self.account), R("/admin/accounts/{aid}/sessions/revoke", self.sessions_revoke, methods=P),
            R("/admin/accounts/{aid}/addons", self.grant, methods=["GET", "POST"]),
            R("/admin/accounts/{aid}/addons/{addon}/revoke", self.revoke, methods=P),
            R("/admin/studios", self.studios), R("/admin/studios/{sid:studio_id}/view", self.studio),
            R("/admin/studios/{sid:studio_id}/action", self.studio_action, methods=P), R("/admin/studios/{sid:studio_id}/transfer", self.transfer, methods=P),
            R("/admin/studios/{sid:studio_id}/delete", self.delete, methods=P), R("/admin/studios/{sid:studio_id}/portal", self.portal, methods=P),
            R("/admin/studios/{sid:studio_id}/push", self.push, methods=P),
            R("/admin/addons", self.addons), R("/admin/addons/{addon}/default", self.addon_default, methods=P),
            R("/admin/ai", self.ai), R("/admin/ai/claude", self.claude_add, methods=P),
            R("/admin/infra", self.infra), R("/admin/audit", self.audit),
            R("/admin/settings", self.settings, methods=["GET", "POST"]), R("/admin/settings/secret", self.secret, methods=P),
            R("/admin/import", self.imports, methods=["GET", "POST"]),
        ]

    # ------------------------------------------------------------------ tiện ích
    def ip(self, request: Request) -> str:
        from .app import client_ip

        return client_ip(request)

    def page(self, request: Request, admin: dict[str, Any], tpl: str, nav: str, *, status: int = 200, **kw: Any) -> Response:
        return self.w.admin_render(request, tpl, status=status, admin=admin, nav=nav, **kw)

    def fail(self, request: Request, admin: dict[str, Any], e: AdminError, back: tuple[str, str], nav: str = "home") -> Response:
        return self.page(request, admin, "message.html", nav, status=400, title="Chưa làm được", heading="Chưa làm được", text=e.message,
                         link=back)

    def confirm(self, request: Request, admin: dict[str, Any], nav: str, **kw: Any) -> Response:
        """Trang bước 2: `action`, `fields` (ẩn), `title`, `text`, `items` (hậu quả), `danger`, `submit`, `back`, `typed`/`secret_input`."""
        kw.setdefault("danger", True)
        return self.page(request, admin, "admin/confirm.html", nav, **kw)

    async def guard(self, request: Request) -> tuple[dict[str, Any], dict[str, Any]] | Response:
        cur = self.w.admin_need(request)
        if isinstance(cur, Response):
            return cur
        if request.method == "POST":
            f = await self.w.form(request, admin=True)
            if f is None:
                return self.w.forbidden(request)
            return cur[0], f
        return cur[0], {}

    # ================================================================== tổng quan
    async def overview(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        data = await asyncio.to_thread(self.ops.overview)
        return self.page(request, g[0], "admin/home.html", "home", o=data, studios=self.ops.studios()[:8], reasons=ESTOP_REASONS)

    async def estop(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        on, scope, reason = f.get("on") == "1", f.get("scope") or "", f.get("reason") or "other"
        if on and scope == "machine" and f.get("confirm") != "1":
            return self.confirm(request, admin, "home", action="/admin/estop", title="Dừng khẩn cấp TOÀN MÁY?",
                                text="Mọi Studio trên máy — của cả hệ khác — dừng giao việc mới và dừng lượt đang chạy. Chỉ hệ này gỡ được cờ này.",
                                fields={"on": "1", "scope": "machine", "reason": reason}, submit="Dừng toàn máy", back=("/admin", "Không dừng"))
        try:
            await asyncio.to_thread(self.ops.estop, admin, on=on, scope=scope, reason=reason, ip=self.ip(request))
        except AdminError as e:
            return self.fail(request, admin, e, ("/admin", "Về Tổng quan"))
        return RedirectResponse("/admin", status_code=303)

    async def alert_ack(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        try:
            mute = int(f.get("mute") or 0)
        except ValueError:
            mute = -1
        try:
            self.ops.alert_ack(admin, request.path_params["code"], mute_h=mute, ip=self.ip(request))
        except AdminError as e:
            return self.fail(request, admin, e, ("/admin/audit", "Về nhật ký & cảnh báo"))
        return RedirectResponse(f.get("back") if f.get("back") in ("/admin", "/admin/audit") else "/admin", status_code=303)

    # ================================================================== tài khoản
    async def account(self, request: Request, *, status: int = 200, **kw: Any) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        d = self.ops.account_detail(request.path_params["aid"])
        if d is None:
            return self.page(request, g[0], "message.html", "accounts", status=404, title="Không thấy", heading="Không thấy tài khoản",
                             text="Tài khoản không có trong hệ.", link=("/admin/accounts", "Về danh sách tài khoản"))
        return self.page(request, g[0], "admin/account.html", "accounts", status=status, d=d, **kw)

    async def sessions_revoke(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, _f = g
        aid = request.path_params["aid"]
        try:
            await asyncio.to_thread(self.ops.revoke_sessions, admin, aid, ip=self.ip(request))
        except AdminError as e:
            return self.fail(request, admin, e, (f"/admin/accounts/{aid}/view", "Về tài khoản"), "accounts")
        return RedirectResponse(f"/admin/accounts/{aid}/view?done=sessions", status_code=303)

    async def grant(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        aid = request.path_params["aid"]
        acct = self.svc.account(aid)
        if acct is None:
            return RedirectResponse("/admin/accounts", status_code=303)
        claude = await asyncio.to_thread(self.ops.claude_list) or []
        if request.method == "GET":
            return self.page(request, admin, "admin/grant.html", "accounts", acct=acct, catalog=self.ops.catalog(), claude=claude,
                             f={"addon": request.query_params.get("addon") or ""})
        try:
            pv = await asyncio.to_thread(self.ops.grant_preview, aid, f.get("addon") or "", f.get("value"), f.get("days"))
            if f.get("confirm") != "1":
                return self.page(request, admin, "admin/grant_preview.html", "accounts", pv=pv, f=f)
            await asyncio.to_thread(self.ops.grant, admin, aid, f.get("addon") or "", f.get("value"), f.get("days"), note=f.get("note") or "",
                                    ip=self.ip(request))
        except AdminError as e:
            return self.page(request, admin, "admin/grant.html", "accounts", status=400, acct=acct, catalog=self.ops.catalog(), claude=claude,
                             f=f, err=e.message)
        return RedirectResponse(f"/admin/accounts/{aid}/view?done=grant", status_code=303)

    async def revoke(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        aid, addon = request.path_params["aid"], request.path_params["addon"]
        back = (f"/admin/accounts/{aid}/view", "Về tài khoản")
        try:
            pv = await asyncio.to_thread(self.ops.grant_preview, aid, addon, None, remove=True)
            if pv["heavy"] and f.get("confirm") != "1":
                return self.confirm(request, admin, "accounts", action=f"/admin/accounts/{aid}/addons/{addon}/revoke",
                                    title=f"Gỡ {pv['addon']['description']}?", fields={},
                                    text=f"{pv['account']['name']} sẽ không còn quyền này. Lượt đang chạy chạy hết lượt; lượt mới theo mặc định của hệ.",
                                    items=[f"{s['name']} ({s['id']})" for s in pv["studios"]], submit="Gỡ addon", back=back)
            await asyncio.to_thread(self.ops.revoke, admin, aid, addon, ip=self.ip(request))
        except AdminError as e:
            return self.fail(request, admin, e, back, "accounts")
        return RedirectResponse(f"/admin/accounts/{aid}/view?done=revoke", status_code=303)

    # ================================================================== Studio
    async def studios(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        q = (request.query_params.get("q") or "")[:80]
        return self.page(request, g[0], "admin/studios.html", "studios", studios=self.ops.studios(q), q=q)

    async def studio(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        d = self.ops.studio_detail(request.path_params["sid"])
        if d is None:
            return self.page(request, g[0], "message.html", "studios", status=404, title="Không thấy", heading="Không thấy Studio",
                             text="Studio không có trong hệ.", link=("/admin/studios", "Về danh sách Studio"))
        return self.page(request, g[0], "admin/studio.html", "studios", d=d, action_vi=ACTION_VI, done=request.query_params.get("done"))

    def _sid_back(self, request: Request) -> tuple[str, tuple[str, str]]:
        sid = request.path_params["sid"]
        return sid, (f"/admin/studios/{sid}/view", "Về Studio")

    async def studio_action(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        sid, back = self._sid_back(request)
        try:
            await asyncio.to_thread(self.ops.studio_action, admin, sid, f.get("action") or "", ip=self.ip(request))
        except AdminError as e:
            return self.fail(request, admin, e, back, "studios")
        return RedirectResponse(f"/admin/studios/{sid}/view?done={f.get('action')}", status_code=303)

    async def transfer(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        sid, back = self._sid_back(request)
        to, keep = f.get("to") or "", f.get("keep") or "admin"
        if f.get("confirm") != "1":
            st, new = self.svc.studio(sid), self.svc.account(to)
            if not st or not new:
                return self.fail(request, admin, AdminError("not_found", "Chọn người nhận trong danh sách thành viên."), back, "studios")
            return self.confirm(request, admin, "studios", action=f"/admin/studios/{sid}/transfer", title=f"Chuyển “{st['name']}” cho {new['name']}?",
                                text="Người nhận thành Chủ Studio ngay (không cần họ đồng ý). Addon cấp Studio (AI, hạn mức, tích hợp) theo chủ mới.",
                                fields={"to": to, "keep": keep}, submit="Chuyển quyền sở hữu", back=back)
        try:
            await asyncio.to_thread(self.ops.studio_transfer, admin, sid, to, keep=keep, ip=self.ip(request))
        except AdminError as e:
            return self.fail(request, admin, e, back, "studios")
        return RedirectResponse(f"/admin/studios/{sid}/view?done=transfer", status_code=303)

    async def delete(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        sid, back = self._sid_back(request)
        st = self.svc.studio(sid)
        if not st or st["state"] == "deleted":
            return RedirectResponse("/admin/studios", status_code=303)
        if f.get("confirm") != "1":
            n = len(self.svc.store.all("SELECT 1 FROM memberships WHERE studio_id=?", (sid,)))
            return self.confirm(request, admin, "studios", action=f"/admin/studios/{sid}/delete", title=f"Xoá Studio “{st['name']}”?",
                                text="Không hoàn tác được từ trang này. Máy sao lưu (mã hoá) rồi xoá vùng dữ liệu của Studio.",
                                items=[f"{n} người mất quyền vào Studio", f"Địa chỉ {self.svc.studio_origin(st)} ngừng hoạt động",
                                       "Cuộc trò chuyện, việc, tệp của Studio bị xoá khỏi máy"],
                                fields={}, typed={"name": "confirm_name", "label": f"Gõ tên Studio “{st['name']}” để xác nhận"}, submit="Xoá Studio",
                                back=back)
        try:
            await asyncio.to_thread(self.ops.studio_delete, admin, sid, f.get("confirm_name"), ip=self.ip(request))
        except AdminError as e:
            return self.fail(request, admin, e, back, "studios")
        return RedirectResponse("/admin/studios?done=delete", status_code=303)

    async def portal(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        sid, back = self._sid_back(request)
        on = f.get("on") == "1"
        if not on and f.get("confirm") != "1":
            return self.confirm(request, admin, "studios", action=f"/admin/studios/{sid}/portal", title="Tắt đăng nhập qua cổng cho Studio này?",
                                text="Studio quay lại đăng nhập riêng của hub (đường quay lại khi chuyển hub cũ gặp sự cố). Thành viên đăng nhập "
                                     "bằng cổng sẽ không vào được cho tới khi bật lại.", fields={"on": "0"}, submit="Tắt đăng nhập qua cổng", back=back)
        try:
            await asyncio.to_thread(self.ops.portal_switch, admin, sid, on=on, ip=self.ip(request))
        except AdminError as e:
            return self.fail(request, admin, e, back, "studios")
        return RedirectResponse(f"/admin/studios/{sid}/view?done={'portal_on' if on else 'portal_off'}", status_code=303)

    async def push(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        sid, _back = self._sid_back(request)
        ok = await asyncio.to_thread(self.ops.push, sid, force=True)
        self.svc.audit("admin.addon_push", actor=g[0]["id"], ip=self.ip(request), target=sid, outcome="ok" if ok else "error")
        return RedirectResponse(f"/admin/studios/{sid}/view?done={'push' if ok else 'push_failed'}", status_code=303)

    # ================================================================== addon
    async def addons(self, request: Request, *, status: int = 200, err: str | None = None) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        return self.page(request, g[0], "admin/addons.html", "addons", status=status, catalog=self.ops.catalog(), err=err)

    async def addon_default(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        try:
            await asyncio.to_thread(self.ops.set_default, admin, request.path_params["addon"], f.get("value"), ip=self.ip(request))
        except AdminError as e:
            return self.page(request, admin, "admin/addons.html", "addons", status=400, catalog=self.ops.catalog(), err=e.message)
        return RedirectResponse("/admin/addons?done=1", status_code=303)

    # ================================================================== AI
    async def ai(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        claude, queue = await asyncio.gather(asyncio.to_thread(self.ops.claude_list), asyncio.to_thread(self.ops.ai_queue))
        users = self.svc.store.all("SELECT g.account_id, g.value, g.expires_at, a.name, a.email FROM account_addons g JOIN accounts a "
                                   "ON a.id=g.account_id WHERE g.addon_id='ai.claude' ORDER BY a.name")
        return self.page(request, g[0], "admin/ai.html", "ai", claude=claude, queue=queue, users=users,
                         queue_url=self.svc.setting("ai.queue_url"))

    async def claude_add(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        if f.get("confirm") != "1":
            return self.confirm(request, admin, "ai", action="/admin/ai/claude", title="Thêm tài khoản Claude vào kho của hệ",
                                text="Dán khoá do `claude setup-token` in ra. Khoá chỉ vào kho của máy (admind), không hiện lại ở đâu.",
                                fields={}, typed={"name": "name", "label": "Tên gợi nhớ"},
                                secret_input={"name": "token", "label": "Khoá Claude (setup-token)"}, submit="Thêm vào kho",
                                back=("/admin/ai", "Thôi"), danger=False)
        try:
            await asyncio.to_thread(self.ops.claude_add, admin, f.get("name"), f.get("token"), ip=self.ip(request))
        except AdminError as e:
            return self.fail(request, admin, e, ("/admin/ai", "Về trang AI"), "ai")
        return RedirectResponse("/admin/ai?done=claude", status_code=303)

    # ================================================================== hạ tầng / nhật ký
    async def infra(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        return self.page(request, g[0], "admin/infra.html", "infra", infra=await asyncio.to_thread(self.ops.infra))

    async def audit(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        qp = request.query_params
        rows = self.ops.audit_rows(before=qp.get("before"), q=qp.get("q"))
        verify = self.svc.store.audit_verify() if qp.get("verify") == "1" else None
        return self.page(request, g[0], "admin/audit.html", "audit", rows=rows, verify=verify, q=(qp.get("q") or "")[:60],
                         alerts=self.ops.alerts(), alert_def=ALERT_DEF)

    # ================================================================== cài đặt hệ
    async def settings(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        err = None
        if request.method == "POST":
            try:
                self.ops.set_setting(admin, f.get("key") or "", f.get("value"), ip=self.ip(request))
            except AdminError as e:
                err = e.message
            else:
                return RedirectResponse("/admin/settings?done=1", status_code=303)
        return self.page(request, admin, "admin/settings.html", "settings", status=400 if err else 200, s=self.ops.settings(), err=err,
                         labels=SETTING_VI, secret_vi=SECRET_VI, done=request.query_params.get("done"))

    async def secret(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        name = f.get("name") or ""
        if name not in SECRET_VI:
            return self.fail(request, admin, AdminError("key", "Tên khoá bí mật không hợp lệ."), ("/admin/settings", "Về Cài đặt hệ"), "settings")
        remove = f.get("remove") == "1"
        if f.get("confirm") != "1":
            if remove:
                return self.confirm(request, admin, "settings", action="/admin/settings/secret", title=f"Gỡ {SECRET_VI[name]}?",
                                    text="Tính năng dùng khoá này ngừng hoạt động cho tới khi đặt khoá mới.", fields={"name": name, "remove": "1"},
                                    submit="Gỡ khoá", back=("/admin/settings", "Giữ khoá cũ"))
            return self.confirm(request, admin, "settings", action="/admin/settings/secret", title=f"Thay {SECRET_VI[name]}",
                                text="Khoá mới thay khoá cũ ngay. Giá trị không hiện lại ở đâu (kể cả trang này).", fields={"name": name},
                                secret_input={"name": "value", "label": "Khoá mới"}, submit="Thay khoá", back=("/admin/settings", "Giữ khoá cũ"),
                                danger=False)
        try:
            self.ops.set_secret(admin, name, f.get("value"), ip=self.ip(request), remove=remove)
        except AdminError as e:
            return self.fail(request, admin, e, ("/admin/settings", "Về Cài đặt hệ"), "settings")
        return RedirectResponse("/admin/settings?done=secret", status_code=303)

    # ================================================================== nhập hub cũ (S7)
    async def imports(self, request: Request) -> Response:
        g = await self.guard(request)
        if isinstance(g, Response):
            return g
        admin, f = g
        err = None
        if request.method == "POST":
            try:
                st = await asyncio.to_thread(self.ops.import_hub, admin, f.get("os_user"), owner=f.get("owner"), name=f.get("name"),
                                             keep_claude=f.get("keep_claude") == "1", portal=f.get("portal") == "1", ip=self.ip(request))
            except AdminError as e:
                err = e.message
            else:
                return RedirectResponse(f"/admin/studios/{st['id']}/view?done=import", status_code=303)
        data = await asyncio.to_thread(self.ops.import_candidates)
        return self.page(request, admin, "admin/import.html", "import", status=400 if err else 200, d=data, err=err)


__all__ = ["AdminWeb"]
