"""Nghiệp vụ trang Admin của MỘT hệ (plan-studio-portal §6b, S6b) + nhập hub cũ (§5.3, S7). Đồng bộ — app.py gọi qua `asyncio.to_thread`.

Phạm vi: admin hệ là quyền cao nhất (A1–A4, chốt 2026-12-06) — không super admin, không four-eyes; thao tác nặng (xoá Studio, gỡ AI cloud,
đổi chủ, đặt lại mật khẩu chủ Studio, ESTOP toàn máy, thay khoá bí mật) cần bước 2 ở app.py. Admin chỉ thấy METADATA (không hội thoại/run/tệp).

Bất biến:
- Addon chỉ cấp cho tài khoản đã thuộc ≥ 1 Studio còn sống (A4). Giá trị kiểm theo kiểu của danh mục (`PortalStore.check_addon_value`).
- Quyền hiệu lực đẩy vào hub = mặc định hệ ⊕ cấp riêng còn hạn: addon cấp Studio theo CHỦ Studio, cấp người theo từng thành viên
  (`entitlements_for`). `tick` so băm bản hiện tại với bản đã đẩy → đẩy lại khi khác (hết hạn, đổi chủ, đổi mặc định, Studio vừa thức).
  `seq` tăng dần theo Studio (`studios.ent_seq`) — hub bỏ bản cũ.
- Mọi thao tác ghi → audit chuỗi băm của hệ (`svc.audit`). Không bao giờ ghi giá trị bí mật/token/mật khẩu (chỉ tên + "đã đặt").
- `ai.queue_url` (hàng đợi gateway AI local) CHỈ http(s) tới loopback; lời gọi qua `self.http` thay được (test truyền giả).
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import sqlite3
from typing import Any, Callable
from urllib.parse import urlsplit

from ..realm import ids
from ..realm.store import ADDON_CATALOG, PortalStore, StoreError, dumps, loads
from . import security as S
from .admind import AdmindError, AdmindUnavailable

log = logging.getLogger("cfharness.portal.admin")

PERSON_ADDONS = tuple(k for k, v in ADDON_CATALOG.items() if v[1] == "person")
STUDIO_ADDONS = tuple(k for k, v in ADDON_CATALOG.items() if v[1] == "studio")
HEAVY_ADDONS = ("ai.claude", "ai.byok")      # gỡ = bước 2
ALERT_DEF: dict[str, tuple[str, str]] = {
    "swap_high": ("danger", "Máy đang dùng swap vượt 70 % — Studio sẽ chậm. Cho bớt Studio ngủ hoặc giảm model AI local."),
    "disk_low": ("warn", "Đĩa máy còn ít chỗ trống."),
    "studio_failed": ("warn", "Có Studio tạo hoặc đánh thức lỗi."),
    "signup_burst": ("warn", "Nhiều đăng ký bất thường trong một giờ qua."),
    "ai_queue_long": ("warn", "Hàng đợi AI local đang dài."),
    "tamper": ("danger", "Chuỗi băm nhật ký của hệ không khớp — có dấu hiệu sửa nhật ký."),
    "admind_down": ("warn", "Không liên lạc được admind (dịch vụ máy)."),
}
SWAP_MAX = 0.70
DISK_WARN_GB, DISK_DANGER_GB = 40.0, 15.0
SIGNUP_BURST_PER_H = 30
QUEUE_WAIT_MAX_S = 300
SETTING_RULES: dict[str, str] = {
    "google.client_id": "text", "smtp.host": "host", "smtp.port": "port", "smtp.user": "text", "smtp.from": "text", "smtp.tls": "tls",
    "turnstile.site_key": "text", "terms.url": "https", "privacy.url": "https", "landing.tagline": "text", "ai.queue_url": "loopback_url",
}
ESTOP_REASONS = ("maintenance", "budget", "security", "policy", "incident", "other")


class AdminError(Exception):
    def __init__(self, code: str, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.data = code, message, data or {}


def validate_setting(key: str, value: Any) -> Any:
    """Kiểm một cấu hình không bí mật của cổng. Rỗng = gỡ (None). Sai → AdminError."""
    rule = SETTING_RULES.get(key)
    if rule is None:
        raise AdminError("key", "Khoá cấu hình không hợp lệ.")
    v = "" if value is None else str(value).strip()
    if v == "":
        return None
    if len(v) > 300 or any(ord(ch) < 32 for ch in v):
        raise AdminError("value", "Giá trị quá dài hoặc có ký tự điều khiển.")
    if rule == "port":
        if not v.isdigit() or not 1 <= int(v) <= 65535:
            raise AdminError("value", "Cổng phải là số 1–65535.")
        return int(v)
    if rule == "tls" and v not in ("starttls", "ssl"):
        raise AdminError("value", "Chọn starttls hoặc ssl.")
    if rule == "host" and (" " in v or "/" in v):
        raise AdminError("value", "Tên máy chủ chưa đúng dạng.")
    if rule == "https" and not v.startswith("https://"):
        raise AdminError("value", "Link phải bắt đầu bằng https://")
    if rule == "loopback_url" and not loopback_url(v):
        raise AdminError("value", "Chỉ nhận địa chỉ trên chính máy này (http://127.0.0.1:<cổng>/…).")
    return v


def loopback_url(v: str) -> bool:
    try:
        u = urlsplit(v)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
            return False
        if u.hostname == "localhost":
            return True
        return ipaddress.ip_address(u.hostname).is_loopback
    except ValueError:
        return False


def _hash(obj: Any) -> str:
    return hashlib.sha256(dumps(obj).encode("utf-8")).hexdigest()


class AdminOps:
    def __init__(self, svc: Any, *, http: Callable[..., tuple[int, bytes]] | None = None) -> None:
        self.svc = svc
        self.store: PortalStore = svc.store
        self.http = http

    def now(self) -> float:
        return self.svc.now()

    def _call(self, op: str, params: dict[str, Any] | None = None, *, ip: str = "") -> Any:
        try:
            return self.svc.admind.call(op, params or {}, ip=ip)
        except AdmindError as e:
            raise AdminError("admind", _admind_text(e), {"admind_code": e.code}) from None
        except AdmindUnavailable:
            raise AdminError("admind", "Không liên lạc được dịch vụ máy (admind). Thử lại sau ít phút.") from None

    def _try(self, op: str, params: dict[str, Any] | None = None) -> Any:
        try:
            return self.svc.admind.call(op, params or {})
        except (AdmindError, AdmindUnavailable) as e:
            log.info("%s chưa được: %s", op, getattr(e, "code", e.__class__.__name__))
            return None

    # ================================================================== tổng quan + cảnh báo
    def overview(self) -> dict[str, Any]:
        stats = self.svc.machine_stats()
        st = self.store
        day = self.now() - 86400
        counts = {r["state"]: int(r["n"]) for r in st.all("SELECT state, COUNT(*) n FROM studios WHERE state!='deleted' GROUP BY state")}
        signups = int((st.one("SELECT COUNT(*) n FROM accounts WHERE created_at > ?", (day,)) or {"n": 0})["n"])
        gauges = machine_gauges(stats)
        return {"stats": stats, "gauges": gauges, "studios": counts, "signups_today": signups, "counts": st.counts(),
                "queue": self.ai_queue(), "alerts": self.alerts(active=True), "estop": self._try("realm.estop_status")}

    def ai_queue(self) -> dict[str, Any] | None:
        """Hàng đợi gateway AI local (`ai.queue_url`) — chỉ con số. Chưa cấu hình/lỗi → None."""
        url = self.svc.setting("ai.queue_url")
        if not url or not loopback_url(str(url)) or self.http is None:
            return None
        try:
            code, body = self.http("GET", str(url), None, {"Accept": "application/json"})
        except Exception:  # best-effort: gateway vắng = không có số liệu hàng đợi (không làm hỏng trang)
            return None
        if code != 200:
            return None
        data = loads(body.decode("utf-8", "replace") if isinstance(body, bytes) else body, {})
        if not isinstance(data, dict):
            return None
        out: dict[str, Any] = {}
        for k in ("running", "waiting", "rejected_1h", "slots", "max_wait_s"):
            v = data.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                out[k] = v
        return out

    def evaluate_alerts(self, stats: dict[str, Any] | None = None, queue: dict[str, Any] | None = None) -> dict[str, bool]:
        """Tính lại điều kiện cảnh báo → mở/đóng dòng `alerts`. Trả {code: đang bật}."""
        on: dict[str, Any] = {}
        if stats is None:
            on["admind_down"] = True
        else:
            g = machine_gauges(stats)
            if g.get("swap_pct") is not None and g["swap_pct"] > SWAP_MAX * 100:
                on["swap_high"] = g["swap_pct"]
            free = g.get("disk_free_gb")
            if free is not None and free < DISK_WARN_GB:
                on["disk_low"] = free
        failed = int((self.store.one("SELECT COUNT(*) n FROM studios WHERE state='failed'") or {"n": 0})["n"])
        if failed:
            on["studio_failed"] = failed
        hour = int((self.store.one("SELECT COUNT(*) n FROM accounts WHERE created_at > ?", (self.now() - 3600,)) or {"n": 0})["n"])
        if hour > SIGNUP_BURST_PER_H:
            on["signup_burst"] = hour
        if queue and (queue.get("max_wait_s") or 0) > QUEUE_WAIT_MAX_S:
            on["ai_queue_long"] = queue["max_wait_s"]
        if not self.store.audit_verify().get("ok"):
            on["tamper"] = 1
        now = self.now()
        with self.store.tx() as c:
            for code, (level, _t) in ALERT_DEF.items():
                cur = c.execute("SELECT * FROM alerts WHERE code=?", (code,)).fetchone()
                if code in on:
                    lv = "danger" if code == "disk_low" and float(on[code]) < DISK_DANGER_GB else level
                    if cur is None or cur["state"] == "resolved":
                        c.execute("INSERT INTO alerts(code, level, state, value, opened_at, updated_at) VALUES (?,?, 'open', ?,?,?) "
                                  "ON CONFLICT(code) DO UPDATE SET level=excluded.level, state='open', value=excluded.value, "
                                  "opened_at=excluded.opened_at, updated_at=excluded.updated_at, acked_by=NULL, acked_at=NULL, resolved_at=NULL",
                                  (code, lv, float(on[code]), now, now))
                        self.svc.audit("alert.open", actor="portal", target=code, conn=c)
                    else:
                        c.execute("UPDATE alerts SET level=?, value=?, updated_at=? WHERE code=?", (lv, float(on[code]), now, code))
                elif cur is not None and cur["state"] != "resolved":
                    c.execute("UPDATE alerts SET state='resolved', resolved_at=?, updated_at=? WHERE code=?", (now, now, code))
                    self.svc.audit("alert.resolve", actor="portal", target=code, conn=c)
        return {k: True for k in on}

    def alerts(self, *, active: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM alerts" + (" WHERE state!='resolved'" if active else "") + " ORDER BY updated_at DESC LIMIT 200"
        out = []
        for a in self.store.all(sql):
            lv, text = ALERT_DEF.get(a["code"], ("warn", a["code"]))
            a["text"] = text
            a["muted"] = bool(a["muted_until"] and a["muted_until"] > self.now())
            out.append(a)
        return out

    def alert_ack(self, admin: dict[str, Any], code: str, *, mute_h: int = 0, ip: str = "") -> None:
        if code not in ALERT_DEF:
            raise AdminError("not_found", "Không có cảnh báo này.")
        if mute_h not in (0, 1, 4, 24):
            raise AdminError("value", "Tắt tiếng 1, 4 hoặc 24 giờ.")
        now = self.now()
        n = self.store.exec("UPDATE alerts SET state=CASE WHEN state='open' THEN 'acked' ELSE state END, acked_by=?, acked_at=?, "
                            "muted_until=?, updated_at=? WHERE code=? AND state!='resolved'",
                            (admin["id"], now, now + mute_h * 3600 if mute_h else None, now, code))
        if not n:
            raise AdminError("not_found", "Cảnh báo đã đóng.")
        self.svc.audit("alert.ack", actor=admin["id"], ip=ip, target=code, mute_h=mute_h)

    # ================================================================== ESTOP (hệ / toàn máy)
    def estop(self, admin: dict[str, Any], *, on: bool, scope: str, reason: str = "other", ip: str = "") -> dict[str, Any]:
        if scope not in ("realm", "machine"):
            raise AdminError("scope", "Phạm vi không hợp lệ.")
        if reason not in ESTOP_REASONS:
            reason = "other"
        res = self._call("realm.estop_on" if on else "realm.estop_off", {"scope": scope, "reason_code": reason}, ip=ip)
        self.svc.audit("admin.estop_on" if on else "admin.estop_off", actor=admin["id"], ip=ip, target=scope, reason=reason if on else None)
        return res or {}

    # ================================================================== tài khoản
    def accounts(self, q: Any = None, limit: int = 200) -> list[dict[str, Any]]:
        base = ("SELECT a.id, a.username, a.email, a.name, a.kind, a.state, a.is_realm_admin, a.created_at, a.last_login_at, "
                "(SELECT COUNT(*) FROM memberships m JOIN studios s ON s.id=m.studio_id WHERE m.account_id=a.id AND s.state!='deleted') "
                "AS studios FROM accounts a")
        if isinstance(q, str) and q.strip():
            raw = q.strip().lower()[:80]
            like = "%" + raw.replace("%", "").replace("_", "") + "%"
            return self.store.all(base + " WHERE a.email LIKE ? OR a.username LIKE ? OR lower(a.name) LIKE ? OR a.id=? OR EXISTS "
                                  "(SELECT 1 FROM memberships m JOIN studios s ON s.id=m.studio_id WHERE m.account_id=a.id "
                                  "AND s.state!='deleted' AND (lower(s.name) LIKE ? OR s.id=?)) "
                                  "ORDER BY a.created_at DESC LIMIT ?", (like, like, like, raw, like, raw, limit))
        return self.store.all(base + " ORDER BY a.created_at DESC LIMIT ?", (limit,))

    def account_detail(self, aid: str) -> dict[str, Any] | None:
        acct = self.svc.account(aid)
        if not acct:
            return None
        studios = self.store.all("SELECT s.id, s.name, s.state, m.role, (s.owner_account_id = ?) AS owner FROM memberships m "
                                 "JOIN studios s ON s.id=m.studio_id WHERE m.account_id=? AND s.state!='deleted' ORDER BY owner DESC, s.name",
                                 (aid, aid))
        grants = self.store.all("SELECT addon_id, value, granted_by, granted_at, expires_at, note FROM account_addons WHERE account_id=? "
                                "ORDER BY addon_id", (aid,))
        for g in grants:
            g["value"] = loads(g["value"])
            g["expired"] = bool(g["expires_at"] and g["expires_at"] <= self.now())
        eff = self.store.effective_addons(aid, now=self.now())
        sessions = self.store.all("SELECT kind, method, created_at, last_seen, expires_at, ip FROM sessions WHERE account_id=? "
                                  "AND revoked_at IS NULL AND expires_at > ? ORDER BY last_seen DESC LIMIT 20", (aid, self.now()))
        events = self.store.all("SELECT seq, ts, actor, op, target, outcome FROM audit WHERE target=? OR actor=? ORDER BY seq DESC LIMIT 30",
                                (aid, aid))
        return {"account": acct, "studios": studios, "grants": grants, "effective": eff, "sessions": sessions, "events": events,
                "google": self.svc.has_google(aid), "catalog": self.catalog()}

    def revoke_sessions(self, admin: dict[str, Any], aid: str, *, ip: str = "") -> int:
        acct = self.svc.account(aid)
        if not acct:
            raise AdminError("not_found", "Không thấy tài khoản.")
        if aid == admin["id"]:
            raise AdminError("self", "Không tự huỷ phiên quản trị đang dùng ở đây — dùng Đăng xuất.")
        res = self.svc.revoke_all(aid, actor=admin["id"], ip=ip)  # phiên cổng + phiên hub ở mọi Studio (admind)
        self.svc.audit("admin.sessions_revoke", actor=admin["id"], ip=ip, target=aid)
        return int(res.get("sessions", 0))

    # ================================================================== Studio
    def studios(self, q: Any = None) -> list[dict[str, Any]]:
        sql = ("SELECT s.id, s.name, s.state, s.web_port, s.created_at, s.last_active_at, s.ent_seq, s.ent_pushed_at, "
               "a.id AS owner_id, a.name AS owner_name, a.email AS owner_email, "
               "(SELECT COUNT(*) FROM memberships m WHERE m.studio_id=s.id) AS members FROM studios s JOIN accounts a "
               "ON a.id=s.owner_account_id WHERE s.state!='deleted'")
        if isinstance(q, str) and q.strip():
            like = "%" + q.strip().lower()[:80].replace("%", "").replace("_", "") + "%"
            return self.store.all(sql + " AND (lower(s.name) LIKE ? OR s.id=? OR a.email LIKE ?) ORDER BY s.created_at DESC",
                                  (like, q.strip(), like))
        return self.store.all(sql + " ORDER BY s.created_at DESC")

    def studio_detail(self, sid: str) -> dict[str, Any] | None:
        st = self.svc.studio(sid)
        if not st or st["state"] == "deleted":
            return None
        members = self.store.all("SELECT m.account_id, m.role, a.name, a.email, a.username FROM memberships m JOIN accounts a "
                                 "ON a.id=m.account_id WHERE m.studio_id=? ORDER BY CASE m.role WHEN 'owner' THEN 0 WHEN 'admin' THEN 1 "
                                 "WHEN 'member' THEN 2 ELSE 3 END, a.name", (sid,))
        owner = self.svc.account(st["owner_account_id"]) or {}
        ent = self.entitlements_for(st)
        return {"studio": st, "owner": owner, "members": members, "entitlements": ent,
                "pending_push": _hash(ent) != (st.get("ent_hash") or ""),
                "candidates": [m for m in members if m["role"] != "owner" and self.svc.can_own_more(m["account_id"])]}

    def _studio(self, sid: str) -> dict[str, Any]:
        st = self.svc.studio(sid)
        if not st or st["state"] == "deleted":
            raise AdminError("not_found", "Không thấy Studio.")
        return st

    def studio_action(self, admin: dict[str, Any], sid: str, action: str, *, ip: str = "") -> dict[str, Any]:
        st = self._studio(sid)
        allowed = {"wake": ("sleeping",), "sleep": ("ready",), "lock": ("ready", "sleeping"), "unlock": ("locked",)}
        if action not in allowed:
            raise AdminError("action", "Thao tác không hợp lệ.")
        if st["state"] not in allowed[action]:
            raise AdminError("state", "Studio đang ở trạng thái không làm được thao tác này.")
        op = {"wake": "realm.studio_wake", "sleep": "realm.studio_sleep", "lock": "realm.studio_suspend", "unlock": "realm.studio_resume"}[action]
        params: dict[str, Any] = {"studio_id": st["id"]}
        if action == "lock":
            params["reason_code"] = "policy"
        res = self._call(op, params, ip=ip) or {}
        new = {"sleep": "sleeping", "lock": "locked", "unlock": "ready"}.get(action)
        if new:
            self.store.exec("UPDATE studios SET state=?, updated_at=? WHERE id=?", (new, self.now(), sid))
        elif action == "wake":
            self.store.exec("UPDATE studios SET job_id=?, updated_at=? WHERE id=?", (res.get("job_id"), self.now(), sid))
        self.svc.audit(f"admin.studio_{action}", actor=admin["id"], ip=ip, target=sid)
        return res

    def studio_transfer(self, admin: dict[str, Any], sid: str, to: str, *, keep: str = "admin", ip: str = "") -> dict[str, Any]:
        """Admin chuyển chủ trực tiếp (không cần người nhận đồng ý — A1): người nhận phải là thành viên và chưa hết suất sở hữu."""
        st = self._studio(sid)
        if st["state"] in ("provisioning", "failed", "deleting"):
            raise AdminError("state", "Studio đang tạo hoặc đang xoá.")
        if keep not in ("admin", "member", "viewer", "leave"):
            raise AdminError("keep", "Vai trò giữ lại không hợp lệ.")
        old = st["owner_account_id"]
        if to == old:
            raise AdminError("same", "Người này đã là Chủ Studio.")
        role = self.svc.role_in(to, sid)
        if role is None:
            raise AdminError("not_member", "Người nhận phải là thành viên của Studio.")
        if not self.svc.can_own_more(to):
            raise AdminError("own_limit", "Người nhận đã sở hữu đủ số Studio được phép.")
        now = self.now()
        slot = len(self.svc.owned(to))
        try:
            with self.store.tx() as c:
                c.execute("UPDATE ownership_transfers SET cancelled_at=?, end_code='admin' WHERE studio_id=? AND accepted_at IS NULL "
                          "AND declined_at IS NULL AND cancelled_at IS NULL", (now, sid))
                c.execute("UPDATE memberships SET role='owner' WHERE studio_id=? AND account_id=?", (sid, to))
                if keep == "leave":
                    c.execute("DELETE FROM memberships WHERE studio_id=? AND account_id=?", (sid, old))
                else:
                    c.execute("UPDATE memberships SET role=? WHERE studio_id=? AND account_id=?", (keep, sid, old))
                c.execute("UPDATE studios SET owner_account_id=?, owner_slot=?, roster_seq=roster_seq+1, updated_at=? WHERE id=?",
                          (to, slot, now, sid))
                for aid, code, r in ((old, "transfer_done", None if keep == "leave" else keep), (to, "promoted", "owner")):
                    c.execute("INSERT INTO notices(account_id, studio_id, code, by_account, role, created_at) VALUES (?,?,?,?,?,?)",
                              (aid, sid, code, admin["id"], r, now))
                self.svc.audit("admin.studio_transfer", actor=admin["id"], ip=ip, target=sid, conn=c, old_owner=old, new_owner=to, keep=keep)
        except sqlite3.IntegrityError:
            raise AdminError("own_limit", "Người nhận đang sở hữu Studio khác.") from None
        self.svc.push_roster(sid)
        self.push(sid)
        if st["state"] in ("ready", "locked"):
            self._try("realm.sessions_revoke", {"studio_id": st["id"], "account_id": old})
        return self.svc.studio(sid) or {}

    def studio_delete(self, admin: dict[str, Any], sid: str, confirm: Any, *, ip: str = "") -> dict[str, Any]:
        """Xoá Studio trực tiếp (A1): gõ lại đúng TÊN Studio. admind: thu hồi địa chỉ → sao lưu → xoá user macOS."""
        st = self._studio(sid)
        if not S.name_matches(confirm, st["name"]):
            raise AdminError("confirm", "Gõ đúng tên Studio để xác nhận.")
        if st["state"] in ("provisioning", "deleting"):
            raise AdminError("state", "Studio đang tạo hoặc đang xoá.")
        if st["state"] != "failed":
            res = self._call("realm.studio_delete", {"studio_id": st["id"]}, ip=ip) or {}
        else:
            res = self._call("realm.studio_cancel", {"studio_id": st["id"]}, ip=ip) or {}
        now = self.now()
        with self.store.tx() as c:
            c.execute("UPDATE studios SET state='deleting', job_id=?, updated_at=? WHERE id=?", (res.get("job_id"), now, sid))
            c.execute("UPDATE invitations SET revoked_at=? WHERE studio_id=? AND accepted_at IS NULL AND revoked_at IS NULL", (now, sid))
            for m in c.execute("SELECT account_id FROM memberships WHERE studio_id=? AND role!='owner'", (sid,)).fetchall():
                c.execute("INSERT INTO notices(account_id, studio_id, code, by_account, created_at) VALUES (?,?, 'removed', ?, ?)",
                          (m["account_id"], sid, admin["id"], now))
            self.svc.audit("admin.studio_delete", actor=admin["id"], ip=ip, target=sid, conn=c)
        return res

    def finish_deleting(self) -> int:
        """Studio `deleting` mà admind báo đã xoá xong → `deleted` + gỡ thành viên (trả chỗ sở hữu)."""
        n = 0
        for st in self.store.all("SELECT * FROM studios WHERE state='deleting'"):
            info = self._try("realm.studio_get", {"studio_id": st["id"]})
            if not info or info.get("state") not in ("deleted", "revoked"):
                continue
            with self.store.tx() as c:
                c.execute("UPDATE studios SET state='deleted', deleted_at=? WHERE id=?", (self.now(), st["id"]))
                c.execute("DELETE FROM memberships WHERE studio_id=?", (st["id"],))
                self.svc.audit("studio.deleted", actor="portal", target=st["id"], conn=c)
            n += 1
        return n

    # ================================================================== addon
    def catalog(self) -> list[dict[str, Any]]:
        rows = self.store.all("SELECT a.*, (SELECT COUNT(*) FROM account_addons g WHERE g.addon_id=a.id AND (g.expires_at IS NULL OR "
                              "g.expires_at > ?)) AS grants FROM addons a ORDER BY a.scope DESC, a.id", (self.now(),))
        for r in rows:
            r["default"] = loads(r["default_value"])
            r["code"] = loads(r["code_default"])
            r["heavy"] = r["id"] in HEAVY_ADDONS
        return rows

    def addon_row(self, addon_id: str) -> dict[str, Any]:
        r = self.store.one("SELECT * FROM addons WHERE id=?", (addon_id,))
        if not r:
            raise AdminError("addon", "Không có addon này.")
        return r

    def parse_value(self, addon_id: str, raw: Any) -> Any:
        a = self.addon_row(addon_id)
        kind = a["kind"]
        v: Any = raw
        if isinstance(raw, str):
            s = raw.strip()
            if kind == "flag":
                v = {"1": True, "true": True, "on": True, "0": False, "false": False, "off": False}.get(s.lower(), s)
            elif kind in ("number", "level"):
                v = int(s) if s.isdigit() else s
            elif kind == "ref":
                v = s or None
        try:
            PortalStore.check_addon_value(kind, v)
        except StoreError as e:
            raise AdminError("value", str(e)) from None
        if addon_id == "ai.claude" and v is not None and v != "hub" and not ids_ok(v):
            raise AdminError("value", "Chọn một tài khoản Claude trong kho của hệ.")
        return v

    def _member_studios(self, aid: str) -> list[dict[str, Any]]:
        return self.store.all("SELECT s.* FROM memberships m JOIN studios s ON s.id=m.studio_id WHERE m.account_id=? AND "
                              "s.state NOT IN ('deleted','deleting')", (aid,))

    def grant_preview(self, aid: str, addon_id: str, raw: Any, expires_days: Any = None, *, remove: bool = False) -> dict[str, Any]:
        acct = self.svc.account(aid)
        if not acct or acct["state"] in ("pending", "disabled"):
            raise AdminError("not_found", "Không thấy tài khoản đang dùng.")
        a = self.addon_row(addon_id)
        member = self._member_studios(aid)
        if not member and not remove:
            raise AdminError("no_studio", "Chỉ cấp addon cho tài khoản đã thuộc một Studio.")
        value = None if remove else self.parse_value(addon_id, raw)
        exp = None
        if not remove and expires_days not in (None, "", "0", 0):
            try:
                d = int(expires_days)
            except (TypeError, ValueError):
                raise AdminError("expires", "Hạn tính bằng số ngày.") from None
            if not 1 <= d <= 3650:
                raise AdminError("expires", "Hạn 1–3650 ngày.")
            exp = self.now() + d * 86400
        before = self.store.effective_addons(aid, now=self.now()).get(addon_id)
        default = loads(a["default_value"])
        after = default if remove else value
        owned = [s for s in member if s["owner_account_id"] == aid]
        affected = owned if a["scope"] == "studio" else member
        warn = None
        if a["scope"] == "studio" and not owned:
            warn = "Không có tác dụng — người này chưa sở hữu Studio; chỉ có hiệu lực khi họ làm chủ một Studio."
        return {"account": acct, "addon": a, "value": value, "expires_at": exp, "before": before, "after": after, "remove": remove,
                "studios": [{"id": s["id"], "name": s["name"], "state": s["state"]} for s in affected],
                "warn": warn, "heavy": remove and addon_id in HEAVY_ADDONS}

    def grant(self, admin: dict[str, Any], aid: str, addon_id: str, raw: Any, expires_days: Any = None, *, note: Any = "",
              ip: str = "") -> dict[str, Any]:
        pv = self.grant_preview(aid, addon_id, raw, expires_days)
        now = self.now()
        with self.store.tx() as c:
            c.execute("INSERT INTO account_addons(account_id, addon_id, value, granted_by, granted_at, expires_at, note) VALUES (?,?,?,?,?,?,?) "
                      "ON CONFLICT(account_id, addon_id) DO UPDATE SET value=excluded.value, granted_by=excluded.granted_by, "
                      "granted_at=excluded.granted_at, expires_at=excluded.expires_at, note=excluded.note",
                      (aid, addon_id, dumps(pv["value"]), admin["id"], now, pv["expires_at"], S.clean_name(note, 200)))
            self.svc.audit("admin.addon_grant", actor=admin["id"], ip=ip, target=aid, conn=c, addon=addon_id, value=pv["value"],
                           expires_at=pv["expires_at"])
        self._claude_sync(aid, addon_id, pv["value"], ip=ip)
        self.push_account(aid)
        return pv

    def revoke(self, admin: dict[str, Any], aid: str, addon_id: str, *, ip: str = "") -> dict[str, Any]:
        self.addon_row(addon_id)
        cur = self.store.one("SELECT value FROM account_addons WHERE account_id=? AND addon_id=?", (aid, addon_id))
        if not cur:
            raise AdminError("not_found", "Tài khoản không có cấp riêng addon này.")
        with self.store.tx() as c:
            c.execute("DELETE FROM account_addons WHERE account_id=? AND addon_id=?", (aid, addon_id))
            self.svc.audit("admin.addon_revoke", actor=admin["id"], ip=ip, target=aid, conn=c, addon=addon_id)
        if addon_id == "ai.claude" and ids_ok(loads(cur["value"])):
            for s in self._member_studios(aid):
                if s["owner_account_id"] == aid and s["state"] in ("ready", "locked", "sleeping"):
                    self._try("realm.claude_unassign", {"studio_id": s["id"]})
        self.push_account(aid)
        return {"account_id": aid, "addon": addon_id}

    def set_default(self, admin: dict[str, Any], addon_id: str, raw: Any, *, ip: str = "") -> Any:
        a = self.addon_row(addon_id)
        if addon_id == "ai.claude" and raw not in (None, "", "null"):
            raise AdminError("value", "Không đặt mặc định cho AI Claude — gán theo tài khoản (kho Claude của hệ).")
        v = self.parse_value(addon_id, raw)
        self.store.exec("UPDATE addons SET default_value=?, updated_at=?, updated_by=? WHERE id=?", (dumps(v), self.now(), admin["id"], a["id"]))
        self.svc.audit("admin.addon_default", actor=admin["id"], ip=ip, target=addon_id, value=v)
        self.push_all()
        return v

    def _claude_sync(self, aid: str, addon_id: str, value: Any, *, ip: str = "") -> None:
        """`ai.claude` = mã tài khoản trong kho → gán token cho Studio người này SỞ HỮU (admind). "hub" = giữ token sẵn có của hub (nhập)."""
        if addon_id != "ai.claude" or not ids_ok(value):
            return
        for s in self._member_studios(aid):
            if s["owner_account_id"] == aid and s["state"] in ("ready", "locked", "sleeping"):
                self._call("realm.claude_assign", {"studio_id": s["id"], "account_id": value}, ip=ip)

    # ------------------------------------------------------------------ đẩy quyền hiệu lực vào hub
    def entitlements_for(self, st: dict[str, Any]) -> dict[str, Any]:
        now = self.now()
        own = self.store.effective_addons(st["owner_account_id"], now=now)
        studio = {k: own.get(k) for k in STUDIO_ADDONS}
        people: dict[str, dict[str, Any]] = {}
        for m in self.store.all("SELECT account_id FROM memberships WHERE studio_id=? ORDER BY account_id", (st["id"],)):
            eff = self.store.effective_addons(m["account_id"], now=now)
            people[m["account_id"]] = {k: eff.get(k) for k in PERSON_ADDONS}
        return {"studio": studio, "people": people}

    def push(self, sid: str, *, force: bool = False) -> bool:
        st = self.svc.studio(sid)
        if not st or st["state"] not in ("ready", "locked"):
            return False
        ent = self.entitlements_for(st)
        h = _hash(ent)
        if not force and h == (st.get("ent_hash") or ""):
            return True
        seq = int(st.get("ent_seq") or 0) + 1
        try:
            self.svc.admind.call("realm.entitlements_push", {"studio_id": st["id"], "seq": seq, **ent})
        except (AdmindError, AdmindUnavailable) as e:
            log.info("đẩy addon %s chưa được: %s", sid, getattr(e, "code", e.__class__.__name__))
            self.store.exec("UPDATE studios SET ent_seq=? WHERE id=?", (seq, sid))  # seq đã dùng — lần sau tăng tiếp
            return False
        self.store.exec("UPDATE studios SET ent_seq=?, ent_hash=?, ent_pushed_at=? WHERE id=?", (seq, h, self.now(), sid))
        return True

    def push_account(self, aid: str) -> None:
        for s in self._member_studios(aid):
            self.push(s["id"])

    def push_all(self) -> int:
        return sum(1 for s in self.store.all("SELECT id FROM studios WHERE state IN ('ready','locked')") if self.push(s["id"]))

    # ================================================================== cài đặt hệ
    def settings(self) -> dict[str, Any]:
        from .service import SECRET_NAMES

        safe = {k: self.svc.setting(k) for k in SETTING_RULES}
        secrets = []
        for n in SECRET_NAMES:
            age = self.svc.vault.age_days(n, self.now()) if self.svc.vault.has(n) else None
            secrets.append({"name": n, "set": self.svc.vault.has(n), "age_days": round(age, 1) if age is not None else None})
        return {"safe": safe, "secrets": secrets, "limits": self.svc.cfg.limits, "display_name": self.svc.cfg.display_name}

    def set_setting(self, admin: dict[str, Any], key: str, value: Any, *, ip: str = "") -> Any:
        v = validate_setting(key, value)
        self.store.set_setting(key, v, by=admin["id"])
        self.svc.audit("admin.setting", actor=admin["id"], ip=ip, target=key)
        return v

    def set_secret(self, admin: dict[str, Any], name: str, value: Any, *, ip: str = "", remove: bool = False) -> None:
        from .service import SECRET_NAMES

        if name not in SECRET_NAMES:
            raise AdminError("key", "Tên khoá bí mật không hợp lệ.")
        if remove:
            self.svc.vault.delete(name)
        else:
            v = str(value or "").strip()
            if not v or len(v) > 4096 or any(ord(ch) < 32 for ch in v):
                raise AdminError("value", "Giá trị rỗng, quá dài hoặc có ký tự điều khiển.")
            self.svc.vault.set(name, v)
        self.svc.audit("admin.secret_remove" if remove else "admin.secret_set", actor=admin["id"], ip=ip, target=name)

    # ================================================================== AI: kho Claude của hệ
    def claude_list(self) -> list[dict[str, Any]] | None:
        return self._try("realm.claude_list")

    def claude_add(self, admin: dict[str, Any], name: Any, token: Any, *, ip: str = "") -> str:
        nm = S.clean_name(name, 60)
        tok = str(token or "").strip()
        if not nm:
            raise AdminError("name", "Cần tên gợi nhớ cho tài khoản Claude.")
        if not 20 <= len(tok) <= 400:
            raise AdminError("token", "Khoá chưa đúng dạng (chạy `claude setup-token` để lấy).")
        res = self._call("realm.claude_add", {"name": nm, "token": tok}, ip=ip) or {}
        self.svc.audit("admin.claude_add", actor=admin["id"], ip=ip, target=res.get("id"), name=nm)
        return str(res.get("id") or "")

    # ================================================================== nhật ký
    def audit_rows(self, *, before: Any = None, q: Any = None, limit: int = 100) -> list[dict[str, Any]]:
        args: list[Any] = []
        where = []
        if isinstance(before, str) and before.isdigit():
            where.append("seq < ?")
            args.append(int(before))
        if isinstance(q, str) and q.strip():
            like = "%" + q.strip()[:60].replace("%", "").replace("_", "") + "%"
            where.append("(op LIKE ? OR target LIKE ? OR actor LIKE ?)")
            args += [like, like, like]
        sql = "SELECT seq, ts, actor, ip, op, target, outcome, error_code FROM audit"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return self.store.all(sql + " ORDER BY seq DESC LIMIT ?", (*args, limit))

    # ================================================================== hạ tầng (chỉ đọc)
    def infra(self) -> dict[str, Any] | None:
        return self._try("realm.infra")

    # ================================================================== nhập hub cũ (§5.3, S7)
    def import_candidates(self) -> dict[str, Any]:
        scan = self._try("realm.import_scan")
        items = []
        for c in scan or []:
            acct = self.store.one("SELECT id, name, email, username, state FROM accounts WHERE email=?", (c.get("email") or "",)) \
                if c.get("email") else None
            if acct and acct["state"] in ("pending", "disabled"):
                acct = None
            rl = self._relink_target(c) if c.get("relink") else None
            items.append({**c, "owner": acct, "relink_studio": {"id": rl["id"], "name": rl["name"]} if rl else None})
        imported = self.store.all("SELECT s.id, s.name, s.state, s.hub_id, a.name AS owner_name, a.email AS owner_email "
                                  "FROM studios s JOIN accounts a ON a.id=s.owner_account_id WHERE s.imported=1 AND s.state!='deleted' "
                                  "ORDER BY s.created_at DESC")
        return {"scan_ok": scan is not None, "candidates": items, "imported": imported}

    def import_hub(self, admin: dict[str, Any], os_user: Any, *, owner: Any = None, name: Any = None, keep_claude: bool = True,
                   portal: bool = False, ip: str = "") -> dict[str, Any]:
        """Nhận MỘT hub cũ: Studio ID mới (portal sinh) → admind gắn hub vào hệ với ID đó → dòng Studio → chủ (email khớp, hoặc admin chọn tay) → đẩy sổ +
        addon; `keep_claude` = cấp `ai.claude="hub"` cho chủ (giữ token Claude sẵn có của hub); `portal` = bật đăng nhập qua cổng ngay."""
        ou = str(os_user or "").strip()
        cand = next((c for c in (self._try("realm.import_scan") or []) if c.get("os_user") == ou), None)
        if cand is None:
            raise AdminError("not_found", "Hub này không còn trong danh sách chờ nhập.")
        if cand.get("relink"):
            st = self._relink_target(cand)
            if st is not None:
                return self._relink(admin, ou, st, portal=portal, ip=ip)
        acct = self._owner_for(owner, cand.get("email"))
        if acct is None:
            raise AdminError("owner", "Chưa khớp chủ theo email — chọn tài khoản làm Chủ Studio (email hoặc tên đăng nhập).")
        sid = ids.new_studio_id()
        res = self._call("realm.import_existing", {"os_user": ou, "studio_id": sid}, ip=ip) or {}
        now = self.now()
        slot = len(self.svc.owned(acct["id"]))
        nm = S.clean_name(name, 60) or S.clean_name(cand.get("full_name"), 60) or S.clean_name(cand.get("host"), 60) or ou
        state = "locked" if res.get("state") == "suspended" else "ready"
        with self.store.tx() as c:
            c.execute("INSERT INTO studios(id, name, owner_account_id, owner_slot, hub_id, state, roster_seq, created_at, "
                      "updated_at, last_active_at, imported) VALUES (?,?,?,?,?,?,1,?,?,?,1)",
                      (sid, nm, acct["id"], slot, res.get("hub_id"), state, now, now, now))
            c.execute("INSERT INTO memberships(studio_id, account_id, role, added_by, created_at) VALUES (?,?, 'owner', ?, ?)",
                      (sid, acct["id"], admin["id"], now))
            if keep_claude and not self.store.one("SELECT 1 FROM account_addons WHERE account_id=? AND addon_id='ai.claude'", (acct["id"],)):
                c.execute("INSERT INTO account_addons(account_id, addon_id, value, granted_by, granted_at, note) VALUES (?, 'ai.claude', ?, ?, ?, ?)",
                          (acct["id"], dumps("hub"), admin["id"], now, "nhập hub cũ — giữ AI Claude sẵn có"))
            self.svc.audit("admin.studio_import", actor=admin["id"], ip=ip, target=sid, conn=c, os_user=ou,
                           owner=acct["id"], matched=bool(cand.get("email") and acct.get("email") == cand.get("email")), keep_claude=keep_claude)
        self.svc.push_roster(sid)
        self.push(sid)
        if portal:
            self.portal_switch(admin, sid, on=True, ip=ip)
        return self.svc.studio(sid) or {}

    def _relink_target(self, cand: dict[str, Any]) -> dict[str, Any] | None:
        """Studio nhập sẵn có trong portal.db cho hub kẹt (nhập trước định tuyến theo ID: sac.db thiếu `studio_id`) — khớp theo `hub_id`."""
        hid = str(cand.get("hub_id") or "")
        if not hid:
            return None
        return self.store.one("SELECT * FROM studios WHERE hub_id=? AND imported=1 AND state NOT IN ('deleting','deleted') "
                              "ORDER BY created_at DESC LIMIT 1", (hid,))

    def _relink(self, admin: dict[str, Any], os_user: str, st: dict[str, Any], *, portal: bool, ip: str) -> dict[str, Any]:
        """Nối lại hub kẹt vào ĐÚNG Studio sẵn có (giữ Studio ID, chủ, thành viên) — admind ghi `studio_id` vào sac.db."""
        sid = st["id"]
        self._call("realm.import_existing", {"os_user": os_user, "studio_id": sid}, ip=ip)
        self.svc.audit("admin.studio_relink", actor=admin["id"], ip=ip, target=sid, os_user=os_user)
        self.svc.push_roster(sid)
        self.push(sid, force=True)
        if portal:
            self.portal_switch(admin, sid, on=True, ip=ip)
        return self.svc.studio(sid) or {}

    def _owner_for(self, owner: Any, email: Any) -> dict[str, Any] | None:
        q = str(owner or "").strip().lower()
        row = None
        if q:
            row = self.store.one("SELECT * FROM accounts WHERE email=? OR username=? OR id=?", (q, q, str(owner).strip()))
        elif email:
            row = self.store.one("SELECT * FROM accounts WHERE email=?", (str(email).strip().lower(),))
        if row is None or row["state"] in ("pending", "disabled"):
            return None
        return row

    def portal_switch(self, admin: dict[str, Any], sid: str, *, on: bool, ip: str = "") -> dict[str, Any]:
        st = self._studio(sid)
        res = self._call("realm.portal_enable" if on else "realm.portal_disable", {"studio_id": st["id"]}, ip=ip) or {}
        if on and res.get("hub_id") and res["hub_id"] != st.get("hub_id"):
            self.store.exec("UPDATE studios SET hub_id=? WHERE id=?", (res["hub_id"], sid))
        port = res.get("web_port") if on else None
        if isinstance(port, int) and not isinstance(port, bool) and 1024 <= port <= 65535 and port != st.get("web_port"):
            self.store.exec("UPDATE studios SET web_port=? WHERE id=?", (port, sid))  # hub nhập: router cần cổng web (st-<id> → 127.0.0.1:<cổng>)
        self.svc.audit("admin.portal_enable" if on else "admin.portal_disable", actor=admin["id"], ip=ip, target=sid)
        if on:
            self.svc.push_roster(sid)
            self.push(sid, force=True)
        return res

    # ================================================================== vòng nền
    def tick(self) -> None:
        self.finish_deleting()
        self.push_all()
        stats = self.svc.machine_stats()
        self.evaluate_alerts(stats, self.ai_queue())


def ids_ok(v: Any) -> bool:
    """Mã tài khoản trong kho Claude của admind (`ca_` + 16 ký tự hex)."""
    return isinstance(v, str) and v.startswith("ca_") and 4 <= len(v) <= 40 and v[3:].isalnum()


def machine_gauges(stats: dict[str, Any] | None) -> dict[str, Any]:
    """Số đo đã tính sẵn cho thanh đo (phần trăm làm tròn) — chỉ con số."""
    out: dict[str, Any] = dict.fromkeys(("swap_pct", "swap_used_gb", "swap_total_gb", "disk_free_gb", "disk_total_gb", "disk_used_pct",
                                         "load1", "cpu_pct", "ram_total_gb"))
    if not stats:
        return out
    sw = stats.get("swap") or {}
    tot, used = sw.get("total_mb"), sw.get("used_mb")
    out["swap_pct"] = round(100.0 * used / tot, 1) if isinstance(tot, (int, float)) and tot and isinstance(used, (int, float)) else (
        0.0 if tot == 0 else None)
    out["swap_used_gb"] = round(used / 1024, 1) if isinstance(used, (int, float)) else None
    out["swap_total_gb"] = round(tot / 1024, 1) if isinstance(tot, (int, float)) else None
    disk = stats.get("disk") or {}
    out["disk_free_gb"] = disk.get("free_gb")
    out["disk_total_gb"] = disk.get("total_gb")
    if disk.get("total_gb") and disk.get("free_gb") is not None:
        out["disk_used_pct"] = round(100.0 * (disk["total_gb"] - disk["free_gb"]) / disk["total_gb"], 1)
    load = stats.get("load") or []
    cpus = stats.get("cpus") or 0
    out["load1"] = load[0] if load else None
    out["cpu_pct"] = round(min(100.0, 100.0 * load[0] / cpus), 1) if load and cpus else None
    out["ram_total_gb"] = stats.get("ram_total_gb")
    return out


def _admind_text(e: AdmindError) -> str:
    return {"forbidden": "Dịch vụ máy từ chối: thao tác này không thuộc quyền của hệ (vd ESTOP do nơi khác bật).",
            "conflict": "Studio đang có thao tác khác — thử lại sau ít phút.", "not_found": "Dịch vụ máy không thấy đối tượng này.",
            "invalid": "Dịch vụ máy từ chối giá trị gửi lên."}.get(e.code, "Dịch vụ máy chưa làm được thao tác — thử lại sau ít phút.")


__all__ = ["ALERT_DEF", "AdminError", "AdminOps", "SETTING_RULES", "loopback_url", "machine_gauges", "validate_setting"]
