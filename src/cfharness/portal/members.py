"""Thành viên Studio trên cổng (plan-studio-portal S5, §6; thiết kế `design/studio-portal/20-members/`).

`PortalService.members` — đồng bộ, dùng `PortalStore` (writer duy nhất portal.db). Không I/O web; app.py gọi qua `asyncio.to_thread`.

Quyết định đã chốt (Q-S5):
- MỘT Chủ Studio. Đổi vai trò không bao giờ tạo/gỡ owner (`studio.roles.can_assign_role`); quyền sở hữu chỉ đổi bằng CHUYỂN QUYỀN — người nhận
  phải đồng ý trong 7 ngày và lúc nhận vẫn chưa sở hữu Studio nào.
- Lời mời đang chờ GIỮ CHỖ trong `studio.members_max` (addon của CHỦ): thành viên + lời mời chờ ≤ giới hạn.
- Lời mời: theo email hoặc tên đăng nhập, hạn 7 ngày, chỉ nhận được bằng tài khoản có ĐÚNG email/tên đó; ≥ 5 tài khoản khác mở link → khoá link
  1 giờ. Người mời mất quyền quản lý thành viên (bị gỡ/hạ/rời) → lời mời của họ hết hiệu lực. "Gửi lại" = link mới (link cũ chết), ≤ 3 lần/ngày.
- "Ít nhất một chủ": mọi thay đổi vai trò chạy trong `BEGIN IMMEDIATE` (khoá ghi — đọc lại vai trò TRONG transaction), cộng TRIGGER của v1.
- Mỗi thay đổi sổ: `studios.roster_seq + 1` trong cùng transaction → `push_roster` (admind `realm.members_push` → hub `studio.members_sync`).
  Bị gỡ / bị hạ vai trò → thu hồi phiên hub của người đó (`realm.sessions_revoke`, best-effort — hub cũng tự thu hồi khi nhận sổ) + thông báo
  (`notices`) cho trang `/notice`.
- Thao tác lên chính mình (tự hạ vai trò, rời Studio), gỡ một Quản trị, chuyển quyền sở hữu = 2 bước: gõ đúng địa chỉ Studio (so ở server).
"""

from __future__ import annotations

import logging
import sqlite3
import time
from typing import TYPE_CHECKING, Any

from ..realm import ids
from ..studio import roles as R
from . import mailer as M
from . import security as S
from .admind import AdmindError, AdmindUnavailable

if TYPE_CHECKING:
    from .service import PortalService

log = logging.getLogger("cfharness.portal.members")

INVITE_TTL_S = 7 * 86400
TRANSFER_TTL_S = 7 * 86400
RESEND_PER_DAY = 3
WRONG_ACCOUNT_MAX = 5
WRONG_LOCK_S = 3600
ASSIGNABLE = ("admin", "member", "viewer")
KEEP_ROLES = ("admin", "member", "viewer", "leave")
NOTICE_CODES = ("removed", "demoted", "promoted", "transfer_offer", "transfer_done")
LIVE_INVITE = "i.accepted_at IS NULL AND i.revoked_at IS NULL AND i.declined_at IS NULL AND i.exp > ?"
OPEN_TRANSFER = "accepted_at IS NULL AND declined_at IS NULL AND cancelled_at IS NULL"


def _err(code: str, message: str = "", **data: Any) -> Exception:
    from .service import PortalError

    return PortalError(code, message, data)


def ddmmyyyy(ts: float | None) -> str:
    return time.strftime("%d/%m/%Y", time.localtime(ts)) if ts else ""


def mask_email(email: str | None) -> str:
    """`quynh@cchchn.vn` → `q•••@cchchn.vn` (06b: không lộ địa chỉ người được mời cho tài khoản khác)."""
    if not email or "@" not in email:
        return "•••"
    local, dom = email.split("@", 1)
    return f"{local[:1]}•••@{dom}"


class Members:
    def __init__(self, svc: "PortalService") -> None:
        self.svc = svc
        self.store = svc.store

    # ================================================================== tra cứu
    def now(self) -> float:
        return self.svc.now()

    def studio_of(self, acct: dict[str, Any], slug: Any) -> tuple[dict[str, Any], str]:
        """→ (Studio, vai trò của `acct`). Không phải thành viên / không có Studio → cùng một lỗi `not_member`."""
        st = self.svc.studio_by_slug(slug) if isinstance(slug, str) and ids.valid_slug(slug) else None
        role = self.svc.role_in(acct["id"], st["id"]) if st else None
        if st is None or role is None or st["state"] in ("deleting", "deleted"):
            raise _err("not_member", "Không tìm thấy Studio này trong danh sách của bạn.")
        return st, role

    def capacity(self, st: dict[str, Any]) -> dict[str, int]:
        mx = int(self.svc.addon(st["owner_account_id"], "studio.members_max") or 0) or 5
        n = self.store.one("SELECT COUNT(*) n FROM memberships WHERE studio_id=?", (st["id"],))
        p = self.store.one(f"SELECT COUNT(*) n FROM invitations i WHERE i.studio_id=? AND {LIVE_INVITE}", (st["id"], self.now()))
        members, pending = int((n or {"n": 0})["n"]), int((p or {"n": 0})["n"])
        return {"max": mx, "members": members, "pending": pending, "used": members + pending, "free": max(0, mx - members - pending)}

    def invite_lock(self, role: str, cap: dict[str, int]) -> str | None:
        """Lý do khoá nút "Mời thành viên" (None = được mời)."""
        if not R.can(role, R.Cap.MANAGE_MEMBERS):
            return f"Bạn đang là {R.ROLE_VI.get(role, role)}. Chỉ Quản trị hoặc Chủ Studio mới mời được người mới."
        if cap["free"] <= 0:
            return (f"Đã dùng hết {cap['used']}/{cap['max']} chỗ. Thu hồi một lời mời, gỡ một người, hoặc xin quản trị hệ nâng giới hạn.")
        return None

    def members_of(self, studio_id: str) -> list[dict[str, Any]]:
        return self.store.all(
            "SELECT m.account_id, m.role, m.created_at AS joined_at, a.name, a.email, a.username, a.last_login_at FROM memberships m "
            "JOIN accounts a ON a.id=m.account_id WHERE m.studio_id=? ORDER BY CASE m.role WHEN 'owner' THEN 0 WHEN 'admin' THEN 1 "
            "WHEN 'member' THEN 2 ELSE 3 END, a.name", (studio_id,))

    def invites_of(self, studio_id: str) -> list[dict[str, Any]]:
        return self.store.all(
            f"SELECT i.*, a.name AS inviter_name FROM invitations i LEFT JOIN accounts a ON a.id=i.invited_by WHERE i.studio_id=? AND "
            f"{LIVE_INVITE} ORDER BY i.created_at", (studio_id, self.now()))

    def open_transfer(self, studio_id: str) -> dict[str, Any] | None:
        t = self.store.one(f"SELECT t.*, a.name AS to_name, a.email AS to_email, a.username AS to_username FROM ownership_transfers t "
                           f"JOIN accounts a ON a.id=t.to_account WHERE t.studio_id=? AND {OPEN_TRANSFER}", (studio_id,))
        if t and float(t["exp"]) <= self.now():
            self._end_transfer(t["id"], "expired")
            return None
        return t

    def view(self, acct: dict[str, Any], slug: Any) -> dict[str, Any]:
        """Dữ liệu trang Thành viên. Thành viên/Người xem chỉ thấy SỐ lời mời chờ, không thấy địa chỉ (E19)."""
        st, role = self.studio_of(acct, slug)
        cap = self.capacity(st)
        manage = R.can(role, R.Cap.MANAGE_MEMBERS)
        invites = self.invites_of(st["id"]) if manage else []
        tr = self.open_transfer(st["id"])
        return {"studio": st, "role": role, "members": self.members_of(st["id"]), "invites": invites, "pending": cap["pending"],
                "cap": cap, "manage": manage, "invite_lock": self.invite_lock(role, cap), "transfer": tr,
                "is_owner": role == "owner"}

    # ================================================================== mời
    def _target(self, raw: Any) -> tuple[str | None, str | None]:
        """Ô "email hoặc tên đăng nhập" → (email, username) đã chuẩn hoá."""
        v = (raw or "").strip() if isinstance(raw, str) else ""
        if not v or len(v) > 254:
            raise _err("target", "Nhập email hoặc tên đăng nhập của người được mời.")
        if "@" in v:
            e = S.normalize_email(v)
            if not e:
                raise _err("target", "Email chưa đúng dạng. Ví dụ: ten@example.org")
            return e, None
        u = S.normalize_username(v)
        if not u:
            raise _err("target", "Tên đăng nhập chưa đúng dạng (chữ thường, số, dấu chấm/gạch).")
        return None, u

    def _link(self, token: str) -> str:
        return f"{self.svc.origin}/invite/{token}"

    def _mail_invite(self, st: dict[str, Any], inv: dict[str, Any], inviter: dict[str, Any], token: str) -> bool:
        to = inv.get("email")
        if not to and inv.get("username"):
            a = self.store.one("SELECT email FROM accounts WHERE username=?", (inv["username"],))
            to = a and a["email"]
        if not to:
            return False
        try:
            return self.svc._send(to, M.invite_mail(self.svc.cfg.display_name, st["name"], inviter.get("name") or inviter.get("username") or "",
                                                     R.ROLE_VI.get(inv["role"], inv["role"]), self._link(token), ddmmyyyy(inv["exp"])))
        except OSError:  # best-effort: SMTP lỗi → người mời chép link (lời mời vẫn còn)
            log.info("gửi thư mời %s chưa được", inv["id"])
            return False

    def invite(self, acct: dict[str, Any], slug: Any, *, target: Any, role: Any, send: bool = True, ip: str = "") -> dict[str, Any]:
        st, my = self.studio_of(acct, slug)
        if role not in ASSIGNABLE or not R.can_assign_role(my, None, role):
            raise _err("forbidden", self.invite_lock(my, self.capacity(st)) or "Bạn không trao được vai trò này.")
        email, username = self._target(target)
        if email and self.svc.blocked(email):
            raise _err("target", "Địa chỉ này không nhận được lời mời của hệ.")
        now = self.now()
        token = S.new_token(24)
        inv_id = ids.new_id("iv")
        with self.store.tx() as c:
            my2 = c.execute("SELECT role FROM memberships WHERE studio_id=? AND account_id=?", (st["id"], acct["id"])).fetchone()
            if my2 is None or not R.can_assign_role(my2["role"], None, role):
                raise _err("stale", "Vai trò của bạn vừa thay đổi. Tải lại trang.")
            if username:
                who = c.execute("SELECT id, name FROM accounts WHERE username=?", (username,)).fetchone()
                if who is None:  # E10: tên đăng nhập (tài khoản cấp) — người mời đã là thành viên đăng nhập, báo được
                    raise _err("target", f"Chưa thấy tài khoản có tên đăng nhập “{username}” trong hệ.")
            else:
                who = c.execute("SELECT id, name FROM accounts WHERE email=?", (email,)).fetchone()
            if who is not None:
                m = c.execute("SELECT role FROM memberships WHERE studio_id=? AND account_id=?", (st["id"], who["id"])).fetchone()
                if m is not None:
                    raise _err("member", f"{who['name'] or username or email} đã ở trong Studio ({R.ROLE_VI.get(m['role'])}). "
                                         "Muốn đổi quyền, dùng “Đổi vai trò”.")
            dup = c.execute(f"SELECT exp FROM invitations i WHERE i.studio_id=? AND {LIVE_INVITE} AND "
                            "((? IS NOT NULL AND i.email=?) OR (? IS NOT NULL AND i.username=?))",
                            (st["id"], now, email, email, username, username)).fetchone()
            if dup is not None:
                raise _err("dup", f"Đã có lời mời đang chờ cho địa chỉ này (hết hạn {ddmmyyyy(dup['exp'])}). Dùng “Gửi lại” trong danh sách.")
            mx = int(self.svc.addon(st["owner_account_id"], "studio.members_max") or 0) or 5
            used = int(c.execute("SELECT COUNT(*) FROM memberships WHERE studio_id=?", (st["id"],)).fetchone()[0])
            used += int(c.execute(f"SELECT COUNT(*) FROM invitations i WHERE i.studio_id=? AND {LIVE_INVITE}", (st["id"], now)).fetchone()[0])
            if used >= mx:
                raise _err("full", f"Đã dùng hết {used}/{mx} chỗ. Thu hồi một lời mời, gỡ một người, hoặc xin quản trị hệ nâng giới hạn.")
            c.execute("INSERT INTO invitations(id, studio_id, email, username, role, invited_by, token_hash, exp, created_at, send_count, "
                      "last_sent_at) VALUES (?,?,?,?,?,?,?,?,?,1,?)",
                      (inv_id, st["id"], email, username, role, acct["id"], S.sha256_hex(token), now + INVITE_TTL_S, now, now))
            self.svc.audit("invite.create", actor=acct["id"], ip=ip, target=st["id"], conn=c, invite=inv_id, role=role,
                           kind="email" if email else "username")
        inv = self.store.one("SELECT * FROM invitations WHERE id=?", (inv_id,)) or {}
        mailed = self._mail_invite(st, inv, acct, token) if send else False
        return {"invite": inv, "link": self._link(token), "mailed": mailed, "studio": st}

    def _own_invite(self, acct: dict[str, Any], slug: Any, inv_id: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        st, my = self.studio_of(acct, slug)
        if not R.can(my, R.Cap.MANAGE_MEMBERS):
            raise _err("forbidden", self.invite_lock(my, self.capacity(st)) or "")
        inv = self.store.one(f"SELECT * FROM invitations i WHERE i.id=? AND i.studio_id=? AND {LIVE_INVITE}",
                             (str(inv_id or ""), st["id"], self.now()))
        if inv is None:
            raise _err("invite_gone", "Lời mời này không còn chờ nữa.")
        return st, inv

    def revoke_invite(self, acct: dict[str, Any], slug: Any, inv_id: Any, *, ip: str = "") -> dict[str, Any]:
        st, inv = self._own_invite(acct, slug, inv_id)
        with self.store.tx() as c:
            c.execute("UPDATE invitations SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (self.now(), inv["id"]))
            self.svc.audit("invite.revoke", actor=acct["id"], ip=ip, target=st["id"], conn=c, invite=inv["id"])
        return inv

    def resend_invite(self, acct: dict[str, Any], slug: Any, inv_id: Any, *, ip: str = "") -> dict[str, Any]:
        """Link mới (link cũ chết) + hạn mới 7 ngày; ≤ `RESEND_PER_DAY` lần trong 24 giờ."""
        st, inv = self._own_invite(acct, slug, inv_id)
        now = self.now()
        if self.svc.rl_count(f"inv:resend:{inv['id']}", 86400) >= RESEND_PER_DAY:
            raise _err("resend_limit", f"Đã gửi lại {RESEND_PER_DAY} lần trong hôm nay. Thử lại ngày mai, hoặc thu hồi và mời lại.")
        token = S.new_token(24)
        with self.store.tx() as c:
            self.svc.rl_hit(f"inv:resend:{inv['id']}", 86400, conn=c)
            c.execute("UPDATE invitations SET token_hash=?, exp=?, send_count=send_count+1, last_sent_at=? WHERE id=?",
                      (S.sha256_hex(token), now + INVITE_TTL_S, now, inv["id"]))
            c.execute("DELETE FROM invite_attempts WHERE invitation_id=?", (inv["id"],))
            self.svc.audit("invite.resend", actor=acct["id"], ip=ip, target=st["id"], conn=c, invite=inv["id"])
        inv = self.store.one("SELECT * FROM invitations WHERE id=?", (inv["id"],)) or inv
        return {"invite": inv, "link": self._link(token), "mailed": self._mail_invite(st, inv, acct, token), "studio": st}

    # ================================================================== nhận lời mời bằng link
    def by_token(self, token: Any) -> dict[str, Any] | None:
        if not S.plausible_token(token):
            return None
        return self.store.one("SELECT i.*, s.name AS studio_name, s.slug, s.state AS studio_state, a.name AS inviter_name FROM invitations i "
                              "JOIN studios s ON s.id=i.studio_id LEFT JOIN accounts a ON a.id=i.invited_by WHERE i.token_hash=?",
                              (S.sha256_hex(str(token)),))

    def _matches(self, acct: dict[str, Any], inv: dict[str, Any]) -> bool:
        if inv.get("email"):
            return (acct.get("email") or "").lower() == inv["email"]
        return bool(inv.get("username")) and (acct.get("username") or "") == inv["username"]

    def _locked(self, inv_id: str) -> bool:
        n = self.store.one("SELECT COUNT(*) n FROM invite_attempts WHERE invitation_id=? AND at > ?", (inv_id, self.now() - WRONG_LOCK_S))
        return int((n or {"n": 0})["n"]) >= WRONG_ACCOUNT_MAX

    def inviter_ok(self, inv: dict[str, Any]) -> bool:
        """E8: người mời bị gỡ/hạ khỏi quyền quản lý thành viên → lời mời hết hiệu lực (không nêu lý do)."""
        return R.can(self.svc.role_in(inv["invited_by"], inv["studio_id"]), R.Cap.MANAGE_MEMBERS)

    def check(self, acct: dict[str, Any], inv: dict[str, Any] | None, *, ip: str = "", record: bool = True) -> str:
        """Trạng thái lời mời với tài khoản đang đăng nhập: ok | gone | expired | member | wrong | locked."""
        if inv is None or inv.get("revoked_at") or inv.get("declined_at") or inv.get("studio_state") in ("deleting", "deleted", "failed"):
            return "gone"
        if inv.get("accepted_at"):
            return "member" if inv.get("accepted_by") == acct["id"] else "gone"
        if float(inv["exp"]) <= self.now():
            return "expired"
        if not self.inviter_ok(inv):
            return "gone"
        if self.svc.role_in(acct["id"], inv["studio_id"]) is not None:
            return "member"
        if self._locked(inv["id"]):
            return "locked"
        if not self._matches(acct, inv):
            if record:
                with self.store.tx() as c:
                    c.execute("INSERT INTO invite_attempts(invitation_id, account_id, at) VALUES (?,?,?) ON CONFLICT DO UPDATE SET at=excluded.at",
                              (inv["id"], acct["id"], self.now()))
                    self.svc.audit("invite.wrong_account", outcome="denied", actor=acct["id"], ip=ip, target=inv["studio_id"], conn=c,
                                   invite=inv["id"], error_code="wrong_account")
            return "locked" if self._locked(inv["id"]) else "wrong"
        return "ok"

    def accept(self, acct: dict[str, Any], inv: dict[str, Any], *, ip: str = "") -> dict[str, Any]:
        state = self.check(acct, inv, ip=ip, record=False)
        if state == "member":
            return self.svc.studio(inv["studio_id"]) or {}
        if state != "ok":
            raise _err("invite_" + state, "")
        now = self.now()
        try:
            with self.store.tx() as c:
                cur = c.execute(f"SELECT 1 FROM invitations i WHERE i.id=? AND {LIVE_INVITE}", (inv["id"], now)).fetchone()
                if cur is None:
                    raise _err("invite_gone", "")
                c.execute("INSERT INTO memberships(studio_id, account_id, role, added_by, created_at) VALUES (?,?,?,?,?)",
                          (inv["studio_id"], acct["id"], inv["role"], inv["invited_by"], now))
                c.execute("UPDATE invitations SET accepted_at=?, accepted_by=? WHERE id=?", (now, acct["id"], inv["id"]))
                c.execute("UPDATE studios SET roster_seq=roster_seq+1, updated_at=? WHERE id=?", (now, inv["studio_id"]))
                self.svc.audit("invite.accept", actor=acct["id"], ip=ip, target=inv["studio_id"], conn=c, invite=inv["id"], role=inv["role"])
        except sqlite3.IntegrityError:  # hai tab cùng nhận
            return self.svc.studio(inv["studio_id"]) or {}
        self.svc.push_roster(inv["studio_id"])
        return self.svc.studio(inv["studio_id"]) or {}

    def decline(self, acct: dict[str, Any], inv: dict[str, Any], *, ip: str = "") -> None:
        if self.check(acct, inv, ip=ip, record=False) != "ok":
            raise _err("invite_gone", "")
        with self.store.tx() as c:
            c.execute("UPDATE invitations SET declined_at=? WHERE id=? AND declined_at IS NULL", (self.now(), inv["id"]))
            self.svc.audit("invite.decline", actor=acct["id"], ip=ip, target=inv["studio_id"], conn=c, invite=inv["id"])

    # ================================================================== đổi vai trò / gỡ / rời
    def _confirm(self, st: dict[str, Any], confirm: Any) -> None:
        if not isinstance(confirm, str) or confirm.strip().lower() != st["slug"]:
            raise _err("confirm", f"Gõ đúng địa chỉ Studio “{st['slug']}” để xác nhận.")

    @staticmethod
    def needs_confirm(*, actor_id: str, target_id: str, current: str, new: str | None) -> bool:
        """2 bước: thao tác lên chính mình, hoặc gỡ một Quản trị (giữ bí mật + quyền duyệt)."""
        return actor_id == target_id or (new is None and current == "admin")

    def _drop_invites_of(self, c: sqlite3.Connection, studio_id: str, aid: str) -> int:
        return int(c.execute("UPDATE invitations SET revoked_at=? WHERE studio_id=? AND invited_by=? AND accepted_at IS NULL AND revoked_at IS NULL "
                             "AND declined_at IS NULL", (self.now(), studio_id, aid)).rowcount)

    def _notice(self, c: sqlite3.Connection, aid: str, studio_id: str, code: str, by: str | None, role: str | None = None) -> None:
        c.execute("INSERT INTO notices(account_id, studio_id, code, by_account, role, created_at) VALUES (?,?,?,?,?,?)",
                  (aid, studio_id, code, by, role, self.now()))

    def _revoke_hub(self, st: dict[str, Any], aid: str, *, ip: str = "") -> None:
        if not st.get("hub_ref") or st["state"] in ("provisioning", "failed", "deleting", "deleted"):
            return
        try:
            self.svc.admind.call("realm.sessions_revoke", {"hub_ref": st["hub_ref"], "account_id": aid}, ip=ip)
        except (AdmindError, AdmindUnavailable) as e:  # hub tự thu hồi khi nhận sổ mới (vai trò thấp hơn thắng phiên)
            log.info("thu hồi phiên hub %s/%s chưa được: %s", st["id"], aid, getattr(e, "code", e.__class__.__name__))

    def _lock_rows(self, c: sqlite3.Connection, st: dict[str, Any], actor_id: str, target_id: str) -> tuple[str | None, str | None]:
        my = c.execute("SELECT role FROM memberships WHERE studio_id=? AND account_id=?", (st["id"], actor_id)).fetchone()
        tg = c.execute("SELECT role FROM memberships WHERE studio_id=? AND account_id=?", (st["id"], target_id)).fetchone()
        return (my["role"] if my else None), (tg["role"] if tg else None)

    def change_role(self, acct: dict[str, Any], slug: Any, target_id: Any, new: Any, *, expect: Any = None, confirm: Any = None,
                    ip: str = "") -> dict[str, Any]:
        st, _ = self.studio_of(acct, slug)
        target_id = str(target_id or "")
        if new not in ASSIGNABLE:
            raise _err("role", "Chọn một vai trò: Quản trị, Thành viên hoặc Người xem.")
        now = self.now()
        try:
            with self.store.tx() as c:  # BEGIN IMMEDIATE: khoá ghi — vai trò đọc dưới đây không đổi tới khi COMMIT
                my, cur = self._lock_rows(c, st, acct["id"], target_id)
                if cur is None:
                    raise _err("gone", "Người này không còn trong Studio.")
                if expect and expect != cur:
                    raise _err("stale", "Vai trò vừa thay đổi ở nơi khác. Tải lại trang rồi thử lại.")
                if cur == "owner":
                    raise _err("forbidden", "Chỉ Chủ Studio đổi được quyền sở hữu — dùng “Chuyển quyền sở hữu”.")
                if not R.can_assign_role(my, cur, new):
                    raise _err("forbidden", "Bạn không đổi được vai trò này. Chỉ Quản trị hoặc Chủ Studio đổi vai trò được.")
                if cur == new:
                    return {"changed": False, "role": cur}
                if self.needs_confirm(actor_id=acct["id"], target_id=target_id, current=cur, new=new):
                    self._confirm(st, confirm)
                c.execute("UPDATE memberships SET role=? WHERE studio_id=? AND account_id=?", (new, st["id"], target_id))
                dropped = 0
                if R.can(cur, R.Cap.MANAGE_MEMBERS) and not R.can(new, R.Cap.MANAGE_MEMBERS):
                    dropped = self._drop_invites_of(c, st["id"], target_id)
                down = R.ROLE_RANK[new] < R.ROLE_RANK[cur]
                if target_id != acct["id"]:
                    self._notice(c, target_id, st["id"], "demoted" if down else "promoted", acct["id"], new)
                c.execute("UPDATE studios SET roster_seq=roster_seq+1, updated_at=? WHERE id=?", (now, st["id"]))
                self.svc.audit("member.role", actor=acct["id"], ip=ip, target=st["id"], conn=c, account=target_id, old=cur, new=new,
                               invites_revoked=dropped)
        except sqlite3.IntegrityError:  # TRIGGER "ít nhất một chủ" — không xảy ra với luật trên, giữ phòng hờ
            raise _err("last_owner", "Studio phải luôn có một Chủ Studio.") from None
        self.svc.push_roster(st["id"])
        if down:
            self._revoke_hub(st, target_id, ip=ip)
        return {"changed": True, "old": cur, "role": new, "down": down, "invites_revoked": dropped}

    def remove(self, acct: dict[str, Any], slug: Any, target_id: Any, *, expect: Any = None, confirm: Any = None, ip: str = "") -> dict[str, Any]:
        st, _ = self.studio_of(acct, slug)
        target_id = str(target_id or "")
        if target_id == acct["id"]:
            raise _err("self", "Muốn tự rời Studio, dùng “Rời Studio”.")
        try:
            with self.store.tx() as c:
                my, cur = self._lock_rows(c, st, acct["id"], target_id)
                if cur is None:
                    raise _err("gone", "Người này không còn trong Studio.")
                if expect and expect != cur:
                    raise _err("stale", "Vai trò vừa thay đổi ở nơi khác. Tải lại trang rồi thử lại.")
                if cur == "owner":
                    raise _err("forbidden", "Chỉ Chủ Studio đổi hoặc gỡ được Chủ Studio.")
                if not R.can_assign_role(my, cur, None):
                    raise _err("forbidden", "Chỉ Quản trị hoặc Chủ Studio gỡ được thành viên.")
                if self.needs_confirm(actor_id=acct["id"], target_id=target_id, current=cur, new=None):
                    self._confirm(st, confirm)
                info = self._detach(c, st, target_id, by=acct["id"], notice=True)
                self.svc.audit("member.remove", actor=acct["id"], ip=ip, target=st["id"], conn=c, account=target_id, old=cur, **info)
        except sqlite3.IntegrityError:
            raise _err("last_owner", "Studio phải luôn có một Chủ Studio.") from None
        self.svc.push_roster(st["id"])
        self._revoke_hub(st, target_id, ip=ip)
        return {"removed": target_id, "old": cur, **info}

    def _detach(self, c: sqlite3.Connection, st: dict[str, Any], aid: str, *, by: str | None, notice: bool) -> dict[str, int]:
        c.execute("DELETE FROM memberships WHERE studio_id=? AND account_id=?", (st["id"], aid))
        dropped = self._drop_invites_of(c, st["id"], aid)
        tr = int(c.execute(f"UPDATE ownership_transfers SET cancelled_at=?, end_code='recipient_gone' WHERE studio_id=? AND to_account=? AND "
                           f"{OPEN_TRANSFER}", (self.now(), st["id"], aid)).rowcount)
        if notice:
            self._notice(c, aid, st["id"], "removed", by)
        c.execute("UPDATE studios SET roster_seq=roster_seq+1, updated_at=? WHERE id=?", (self.now(), st["id"]))
        return {"invites_revoked": dropped, "transfers_cancelled": tr}

    def leave(self, acct: dict[str, Any], slug: Any, *, confirm: Any = None, ip: str = "") -> dict[str, Any]:
        st, role = self.studio_of(acct, slug)
        if role == "owner":
            raise _err("owner", "Bạn là Chủ Studio duy nhất. Chuyển quyền sở hữu cho một thành viên trước, rồi mới rời được.")
        self._confirm(st, confirm)
        with self.store.tx() as c:
            r = c.execute("SELECT role FROM memberships WHERE studio_id=? AND account_id=?", (st["id"], acct["id"])).fetchone()
            if r is None:
                raise _err("gone", "Bạn không còn trong Studio.")
            if r["role"] == "owner":
                raise _err("owner", "Bạn là Chủ Studio duy nhất. Chuyển quyền sở hữu trước, rồi mới rời được.")
            info = self._detach(c, st, acct["id"], by=None, notice=False)
            self.svc.audit("member.leave", actor=acct["id"], ip=ip, target=st["id"], conn=c, old=r["role"], **info)
        self.svc.push_roster(st["id"])
        self._revoke_hub(st, acct["id"], ip=ip)
        return {"left": st["id"], **info}

    # ================================================================== chuyển quyền sở hữu (7 ngày, người nhận đồng ý)
    def transfer_candidates(self, st: dict[str, Any]) -> list[dict[str, Any]]:
        """Thành viên (trừ chủ) + lý do khoá nếu họ đã sở hữu Studio (E4)."""
        out = []
        for m in self.members_of(st["id"]):
            if m["role"] == "owner":
                continue
            own = self.svc.owned(m["account_id"])
            lock = None
            if not self.svc.can_own_more(m["account_id"]):
                name = own[0]["name"] if own else ""
                lock = f"{m['name'] or m['username'] or ''} đang sở hữu Studio “{name}”. Cần chuyển hoặc xoá Studio đó trước."
            out.append({**m, "lock": lock, "members_max": int(self.svc.addon(m["account_id"], "studio.members_max") or 0) or 5})
        return out

    def transfer_start(self, acct: dict[str, Any], slug: Any, to: Any, *, keep: Any = "admin", confirm: Any = None,
                       ip: str = "") -> dict[str, Any]:
        st, role = self.studio_of(acct, slug)
        if role != "owner":
            raise _err("forbidden", "Chỉ Chủ Studio chuyển được quyền sở hữu.")
        if keep not in KEEP_ROLES:
            raise _err("keep", "Chọn vai trò của bạn sau khi chuyển.")
        to = str(to or "")
        if to == acct["id"]:
            raise _err("to", "Chọn một thành viên khác.")
        cand = next((m for m in self.transfer_candidates(st) if m["account_id"] == to), None)
        if cand is None:
            raise _err("to", "Người nhận phải đang là thành viên của Studio.")
        if cand["lock"]:
            raise _err("own_limit", cand["lock"])
        self._confirm(st, confirm)
        if self.open_transfer(st["id"]) is not None:
            raise _err("pending", "Đang có một đề nghị chuyển quyền chờ trả lời. Huỷ đề nghị đó trước.")
        tid, now = ids.new_id("ot"), self.now()
        try:
            with self.store.tx() as c:
                c.execute("INSERT INTO ownership_transfers(id, studio_id, from_account, to_account, keep_role, exp, created_at) "
                          "VALUES (?,?,?,?,?,?,?)", (tid, st["id"], acct["id"], to, keep, now + TRANSFER_TTL_S, now))
                self._notice(c, to, st["id"], "transfer_offer", acct["id"])
                self.svc.audit("owner.transfer_start", actor=acct["id"], ip=ip, target=st["id"], conn=c, transfer=tid, to=to, keep=keep)
        except sqlite3.IntegrityError:
            raise _err("pending", "Đang có một đề nghị chuyển quyền chờ trả lời.") from None
        if cand.get("email"):
            try:
                self.svc._send(cand["email"], M.transfer_mail(self.svc.cfg.display_name, st["name"], acct.get("name") or "",
                                                              f"{self.svc.origin}/transfers/{tid}", ddmmyyyy(now + TRANSFER_TTL_S)))
            except OSError:  # best-effort: người nhận vẫn thấy đề nghị ở /start
                log.info("gửi thư chuyển quyền %s chưa được", tid)
        return self.store.one("SELECT * FROM ownership_transfers WHERE id=?", (tid,)) or {}

    def _end_transfer(self, tid: str, code: str, *, actor: str | None = None, ip: str = "") -> None:
        col = {"declined": "declined_at"}.get(code, "cancelled_at")
        with self.store.tx() as c:
            n = c.execute(f"UPDATE ownership_transfers SET {col}=?, end_code=? WHERE id=? AND {OPEN_TRANSFER}", (self.now(), code, tid)).rowcount
            if n:
                self.svc.audit("owner.transfer_end", actor=actor, ip=ip, conn=c, transfer=tid, code=code)

    def transfer_cancel(self, acct: dict[str, Any], slug: Any, *, ip: str = "") -> None:
        st, role = self.studio_of(acct, slug)
        tr = self.open_transfer(st["id"])
        if role != "owner" or tr is None:
            raise _err("gone", "Không có đề nghị chuyển quyền nào đang chờ.")
        self._end_transfer(tr["id"], "cancelled", actor=acct["id"], ip=ip)

    def transfer_for(self, acct: dict[str, Any], tid: Any) -> dict[str, Any] | None:
        """Đề nghị đang mở gửi tới `acct` (None nếu không phải người nhận / đã đóng / hết hạn)."""
        t = self.store.one(f"SELECT t.*, s.name AS studio_name, s.slug, a.name AS from_name FROM ownership_transfers t JOIN studios s "
                           f"ON s.id=t.studio_id JOIN accounts a ON a.id=t.from_account WHERE t.id=? AND t.to_account=? AND {OPEN_TRANSFER}",
                           (str(tid or ""), acct["id"]))
        if t and float(t["exp"]) <= self.now():
            self._end_transfer(t["id"], "expired")
            return None
        if t:
            st = self.svc.studio(t["studio_id"]) or {}
            t["members_max_new"] = int(self.svc.addon(acct["id"], "studio.members_max") or 0) or 5
            t["members_now"] = self.capacity(st)["members"] if st else 0
        return t

    def transfers_to(self, acct: dict[str, Any]) -> list[dict[str, Any]]:
        rows = self.store.all(f"SELECT id FROM ownership_transfers WHERE to_account=? AND {OPEN_TRANSFER}", (acct["id"],))
        return [t for t in (self.transfer_for(acct, r["id"]) for r in rows) if t]

    def transfer_accept(self, acct: dict[str, Any], tid: Any, *, ip: str = "") -> dict[str, Any]:
        t = self.transfer_for(acct, tid)
        if t is None:
            raise _err("gone", "Đề nghị chuyển quyền không còn hiệu lực.")
        st = self.svc.studio(t["studio_id"]) or {}
        if not self.svc.can_own_more(acct["id"]):  # OWN-LIMIT kiểm lại lúc nhận
            self._end_transfer(t["id"], "own_limit", actor=acct["id"], ip=ip)
            raise _err("own_limit", "Bạn vừa sở hữu một Studio khác nên chưa nhận được. Chủ Studio cần gửi lại đề nghị khi bạn đã sẵn sàng.")
        now = self.now()
        slot = len(self.svc.owned(acct["id"]))
        keep = t["keep_role"]
        try:
            with self.store.tx() as c:
                my, frm = self._lock_rows(c, st, acct["id"], t["from_account"])
                if my is None or frm != "owner" or st.get("owner_account_id") != t["from_account"]:
                    raise _err("gone", "Đề nghị chuyển quyền không còn hiệu lực.")
                c.execute("UPDATE memberships SET role='owner' WHERE studio_id=? AND account_id=?", (st["id"], acct["id"]))
                if keep == "leave":
                    c.execute("DELETE FROM memberships WHERE studio_id=? AND account_id=?", (st["id"], t["from_account"]))
                else:
                    c.execute("UPDATE memberships SET role=? WHERE studio_id=? AND account_id=?", (keep, st["id"], t["from_account"]))
                dropped = 0 if keep == "admin" else self._drop_invites_of(c, st["id"], t["from_account"])
                c.execute("UPDATE studios SET owner_account_id=?, owner_slot=?, roster_seq=roster_seq+1, updated_at=? WHERE id=?",
                          (acct["id"], slot, now, st["id"]))
                c.execute("UPDATE ownership_transfers SET accepted_at=?, end_code='accepted' WHERE id=?", (now, t["id"]))
                self._notice(c, t["from_account"], st["id"], "transfer_done", acct["id"], None if keep == "leave" else keep)
                self.svc.audit("owner.transfer_accept", actor=acct["id"], ip=ip, target=st["id"], conn=c, transfer=t["id"],
                               old_owner=t["from_account"], keep=keep, invites_revoked=dropped)
        except sqlite3.IntegrityError:
            raise _err("own_limit", "Bạn đang sở hữu một Studio khác.") from None
        self.svc.push_roster(st["id"])
        self._revoke_hub(st, t["from_account"], ip=ip)
        return self.svc.studio(st["id"]) or {}

    def transfer_decline(self, acct: dict[str, Any], tid: Any, *, ip: str = "") -> None:
        t = self.transfer_for(acct, tid)
        if t is None:
            raise _err("gone", "Đề nghị chuyển quyền không còn hiệu lực.")
        self._end_transfer(t["id"], "declined", actor=acct["id"], ip=ip)

    # ================================================================== thông báo (/notice)
    def notice(self, acct: dict[str, Any], slug: Any = None, code: Any = None) -> dict[str, Any] | None:
        """Thông báo mới nhất cho `acct` (lọc theo Studio/mã nếu có). Tên người gỡ tra từ portal.db — không lấy từ URL."""
        q = ("SELECT n.*, s.name AS studio_name, s.slug, a.name AS by_name FROM notices n JOIN studios s ON s.id=n.studio_id "
             "LEFT JOIN accounts a ON a.id=n.by_account WHERE n.account_id=?")
        args: list[Any] = [acct["id"]]
        if isinstance(slug, str) and ids.valid_slug(slug):
            q += " AND s.slug=?"
            args.append(slug)
        if code in NOTICE_CODES:
            q += " AND n.code=?"
            args.append(code)
        n = self.store.one(q + " ORDER BY n.id DESC LIMIT 1", tuple(args))
        if n is not None:
            n["by_role"] = self.svc.role_in(n["by_account"], n["studio_id"]) if n.get("by_account") else None
            if n.get("seen_at") is None:
                self.store.exec("UPDATE notices SET seen_at=? WHERE id=?", (self.now(), n["id"]))
        return n

    def removed_from(self, acct: dict[str, Any], slug: Any) -> bool:
        if not isinstance(slug, str) or not ids.valid_slug(slug):
            return False
        return self.store.one("SELECT 1 FROM notices n JOIN studios s ON s.id=n.studio_id WHERE n.account_id=? AND s.slug=? AND n.code='removed'",
                              (acct["id"], slug)) is not None


__all__ = ["Members", "ddmmyyyy", "mask_email"]
