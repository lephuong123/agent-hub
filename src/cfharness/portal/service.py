"""Nghiệp vụ cổng đăng nhập của MỘT hệ (plan-studio-portal §3, §4, §5.1–5.4) — đồng bộ, dùng `PortalStore` (writer duy nhất portal.db).

Không I/O web ở đây: app.py gọi các hàm này (qua `asyncio.to_thread` khi có scrypt/admind/SMTP). Mọi thay đổi trạng thái ghi audit chuỗi
băm của hệ (`store.audit`) — không bao giờ ghi mật khẩu/token/secret (chỉ mã đối chiếu). Lỗi nghiệp vụ → `PortalError(code, message, data)`
với chữ tiếng Việt hiển thị được cho người dùng.

Bất biến:
- Mỗi tài khoản sở hữu ≤ `studio.max_owned` Studio (mặc định 1 — chỉ mục duy nhất `studios(owner_account_id, owner_slot)` của S1).
- Mọi tài khoản phải thuộc ≥ 1 Studio (A4): chưa có → chỉ `/start` + `/account` (app.py); quản trị cấp tài khoản phải chọn tạo Studio mới
  hoặc thêm vào Studio có sẵn.
- Liên kết Google (port `yourharness/cloud/controlplane/service.py`): `sub` đã biết → tài khoản đó; `sub` mới + email trùng tài khoản CHƯA có
  Google → liên kết; email trùng tài khoản đã gắn `sub` KHÁC → từ chối (không tự đổi liên kết); không trùng → tài khoản mới.
- Token handoff ký bằng khoá của hệ (`realm/keys.signing_key`), `iss` = mã hệ, `aud` = hub_id của Studio, ≤ 60 s, `jti` một lần (hub kiểm).
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..admind.vault import Vault
from ..realm import ids
from ..realm.config import RealmConfig
from ..realm.store import PortalStore, loads
from . import mailer as M
from . import security as S
from .admind import AdmindError, AdmindUnavailable, RealmAdmind

log = logging.getLogger("cfharness.portal")

SESSION_MAX_S = 30 * 86400
SESSION_IDLE_S = 14 * 86400
ADMIN_SESSION_MAX_S = 8 * 3600
ADMIN_SESSION_IDLE_S = 30 * 60
TOUCH_EVERY_S = 60
LOCK_AFTER = 5                 # 02-B: 5 lần sai / 15 phút theo tài khoản + IP
LOCK_WINDOW_S = 15 * 60
LOCK_S = 15 * 60
ACCOUNT_LOCK_AFTER = 20        # mọi IP cộng lại (dò phân tán)
IP_FAIL_MAX = 50               # tên đăng nhập lạ / mọi tài khoản từ một IP
RESET_TTL_S = 30 * 60
RESET_PER_HOUR = 5
RESET_RESEND_S = 60
HANDOFF_TTL_S = 45
MAX_CREATE_ATTEMPTS = 3
SETTINGS_SAFE = ("google.client_id", "smtp.host", "smtp.port", "smtp.user", "smtp.from", "smtp.tls", "turnstile.site_key",
                 "terms.url", "privacy.url", "landing.tagline", "ai.queue_url")
SECRET_NAMES = ("google.client_secret", "smtp.password", "turnstile.secret")
HUB_STATE = {"creating": "provisioning", "create_failed": "failed", "active": "ready", "sleeping": "sleeping", "suspended": "locked",
             "deleting": "deleting", "revoked": "deleting", "deleted": "deleted"}
# bước job studio.create (admind) → 6 bước người hiểu (FLOW 10-auth §3 `prov.steps`)
PROV_STEPS = ("Giữ địa chỉ Studio", "Chuẩn bị không gian riêng", "Cài Studio", "Mở địa chỉ trên Internet", "Kết nối AI dùng chung",
              "Kiểm tra lần cuối")
PROV_NOTES = ("", "Mỗi Studio có vùng dữ liệu tách biệt, Studio khác không đọc được.", "Cài điều phối viên và các công cụ.", "", "",
              "")
STEP_GROUP = {"os_user": 1, "realm_group": 1, "shared_install": 2, "config": 2, "launchd": 2, "manager": 2, "shared_dirs": 2,
              "domain": 3, "portal_config": 4, "doctor": 5, "finish": 5}
ROLE_VI = {"owner": "Chủ Studio", "admin": "Quản trị", "member": "Thành viên", "viewer": "Người xem"}


class PortalError(Exception):
    def __init__(self, code: str, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.data = code, message, data or {}


@dataclass
class LoginResult:
    status: str                       # ok | bad | locked | account_locked | pending
    account: dict[str, Any] | None = None
    remaining: int = 0
    until: float | None = None


class PortalService:
    def __init__(self, cfg: RealmConfig, store: PortalStore, *, admind: RealmAdmind | None = None, mailer: Any | None = None,
                 vault: Vault | None = None, clock: Callable[[], float] | None = None) -> None:
        self.cfg = cfg
        self.store = store
        self.admind = admind or RealmAdmind(cfg.id)
        self.vault = vault or Vault(store.paths.vault)
        self.clock = clock or store.clock
        self.mailer = mailer if mailer is not None else M.SmtpMailer(store.get_setting, lambda: self.secret("smtp.password"),
                                                                   display_name=cfg.display_name)
        self._key: bytes | None = None
        from .admin import AdminOps
        from .http import urllib_http_any
        from .members import Members

        self.members = Members(self)
        self.admin = AdminOps(self, http=urllib_http_any)

    # ================================================================== cấu hình / secret
    @property
    def origin(self) -> str:
        return self.cfg.portal_origin

    def now(self) -> float:
        return float(self.clock())

    def setting(self, key: str, default: Any = None) -> Any:
        return self.store.get_setting(key, default)

    def secret(self, name: str) -> str | None:
        v = self.vault.get(name)
        return v.strip() if v else None

    def server_key(self) -> bytes:
        """Khoá HMAC của cổng (CSRF) — vault `portal.secret`, sinh lần đầu."""
        if self._key is None:
            cur = self.secret("portal.secret")
            if not cur:
                cur = secrets.token_hex(32)
                self.vault.set("portal.secret", cur)
            self._key = bytes.fromhex(cur)
        return self._key

    def mail_on(self) -> bool:
        try:
            return bool(self.mailer.configured())
        except (OSError, ValueError):  # best-effort: cấu hình SMTP hỏng = coi như chưa có thư
            return False

    def _send(self, to: str | None, mail: tuple[str, str]) -> bool:
        if not to or not self.mail_on():
            return False
        return bool(self.mailer.send(to, *mail))

    def audit(self, op: str, *, outcome: str = "ok", actor: str | None = None, ip: str | None = None, target: str | None = None,
              conn: Any = None, error_code: str | None = None, **params: Any) -> None:
        self.store.audit(op=op, outcome=outcome, actor=actor, ip=ip, target=target, params=params or None, error_code=error_code,
                         conn=conn)

    # ================================================================== giới hạn tốc độ (portal.db — sống qua khởi động lại)
    def rl_hit(self, key: str, window_s: int, *, conn: Any = None) -> int:
        w = int(self.now() // window_s)

        def _do(c: Any) -> int:
            c.execute("INSERT INTO login_attempts(key, window, count) VALUES (?,?,1) ON CONFLICT(key, window) DO UPDATE SET count=count+1",
                      (key, w))
            return int(c.execute("SELECT count FROM login_attempts WHERE key=? AND window=?", (key, w)).fetchone()[0])

        if conn is not None:
            return _do(conn)
        with self.store.tx() as c:
            return _do(c)

    def rl_count(self, key: str, window_s: int) -> int:
        r = self.store.one("SELECT count FROM login_attempts WHERE key=? AND window=?", (key, int(self.now() // window_s)))
        return int(r["count"]) if r else 0

    def rl_locked(self, key: str) -> float | None:
        r = self.store.one("SELECT locked_until FROM login_attempts WHERE key=? AND window=-1", (key,))
        until = r and r["locked_until"]
        return float(until) if until and float(until) > self.now() else None

    def rl_lock(self, key: str, until: float, *, conn: Any) -> None:
        conn.execute("INSERT INTO login_attempts(key, window, count, locked_until) VALUES (?,-1,0,?) ON CONFLICT(key, window) DO UPDATE "
                     "SET locked_until=excluded.locked_until", (key, until))

    def rl_clear(self, key: str) -> None:
        self.store.exec("DELETE FROM login_attempts WHERE key=?", (key,))

    def cleanup(self) -> None:
        """Dọn dòng hết hạn (gọi định kỳ): đếm cũ, state OIDC, phiên hết hạn > 30 ngày, token thư đã dùng/hết hạn > 7 ngày."""
        now = self.now()
        with self.store.tx() as c:
            c.execute("DELETE FROM login_attempts WHERE window >= 0 AND window < ?", (int((now - 2 * 86400) // 60),))
            c.execute("DELETE FROM login_attempts WHERE window >= 0 AND key LIKE '%:day:%' AND window < ?", (int((now - 3 * 86400) // 86400),))
            c.execute("DELETE FROM login_attempts WHERE window = -1 AND locked_until < ?", (now,))
            c.execute("DELETE FROM oidc_states WHERE exp < ?", (now,))
            c.execute("DELETE FROM sessions WHERE expires_at < ? OR revoked_at < ?", (now - 30 * 86400, now - 30 * 86400))
            c.execute("DELETE FROM email_tokens WHERE exp < ? AND purpose IN ('reset','verify')", (now - 7 * 86400,))

    # ================================================================== tài khoản
    def account(self, aid: str | None) -> dict[str, Any] | None:
        return self.store.one("SELECT * FROM accounts WHERE id=?", (aid,)) if aid else None

    def find_login(self, ident: Any) -> dict[str, Any] | None:
        if not isinstance(ident, str) or not ident.strip() or len(ident) > 254:
            return None
        v = ident.strip().lower()
        return self.store.one("SELECT * FROM accounts WHERE username=? OR email=?", (v, v))

    def has_google(self, aid: str) -> bool:
        return self.store.one("SELECT 1 FROM identities WHERE account_id=? AND kind='google'", (aid,)) is not None

    def blocked(self, email: str) -> bool:
        return self.store.one("SELECT 1 FROM blocklist WHERE (kind='email' AND value=?) OR (kind='domain' AND value=?)",
                              (email, S.email_domain(email))) is not None

    def password_login(self, ident: Any, pw: Any, ip: str, *, clear_pair: bool = True) -> LoginResult:
        """Đăng nhập tài khoản do quản trị cấp. CÙNG một kết quả `bad` cho "không có tài khoản" và "sai mật khẩu" (02-A); trạng thái khoá
        tài khoản chỉ lộ SAU khi mật khẩu đúng (02-F). `clear_pair=False` (đăng nhập /admin): KHÔNG xoá bộ đếm cặp tài khoản+IP khi mật
        khẩu đúng — chỉ xoá sau khi CẢ HAI yếu tố đúng (`admin_login`)."""
        ip = (ip or "?")[:64]
        acct = self.find_login(ident)
        ipkey = f"pw:ip:{ip}"
        if self.rl_count(ipkey, LOCK_WINDOW_S) >= IP_FAIL_MAX:
            self.audit("login.password", outcome="denied", ip=ip, error_code="ip_limit")
            return LoginResult("locked", until=self.now() + LOCK_S)
        if acct is not None:
            for k in (f"pw:pair:{acct['id']}:{ip}", f"pw:acct:{acct['id']}"):
                until = self.rl_locked(k)
                if until:
                    self.audit("login.password", outcome="denied", actor=acct["id"], ip=ip, error_code="locked")
                    return LoginResult("locked", until=until)
        ok = S.check_password(pw, (acct or {}).get("pw_hash") or S.DUMMY_HASH) and acct is not None and bool(acct.get("pw_hash"))
        if not ok:
            with self.store.tx() as c:
                self.rl_hit(ipkey, LOCK_WINDOW_S, conn=c)
                remaining = LOCK_AFTER
                until = None
                if acct is not None:
                    n = self.rl_hit(f"pw:pair:{acct['id']}:{ip}", LOCK_WINDOW_S, conn=c)
                    na = self.rl_hit(f"pw:acct:{acct['id']}", LOCK_WINDOW_S, conn=c)
                    remaining = max(0, LOCK_AFTER - n)
                    if n >= LOCK_AFTER:
                        until = self.now() + LOCK_S
                        self.rl_lock(f"pw:pair:{acct['id']}:{ip}", until, conn=c)
                    if na >= ACCOUNT_LOCK_AFTER:
                        until = self.now() + LOCK_S
                        self.rl_lock(f"pw:acct:{acct['id']}", until, conn=c)
                self.audit("login.password", outcome="denied", actor=acct and acct["id"], ip=ip, conn=c,
                           error_code="locked_now" if until else "bad_credentials")
            if until:
                return LoginResult("locked", until=until)
            return LoginResult("bad", remaining=remaining)
        assert acct is not None
        if clear_pair:
            self.rl_clear(f"pw:pair:{acct['id']}:{ip}")
        if acct["state"] == "pending":
            self.audit("login.password", outcome="denied", actor=acct["id"], ip=ip, error_code="pending")
            return LoginResult("pending", account=acct)
        if acct["state"] != "active":
            self.audit("login.password", outcome="denied", actor=acct["id"], ip=ip, error_code="account_locked")
            return LoginResult("account_locked", account=acct)
        self.store.exec("UPDATE accounts SET last_login_at=? WHERE id=?", (self.now(), acct["id"]))
        self.audit("login.password", actor=acct["id"], ip=ip, must_change=bool(acct["must_change_pw"]))
        return LoginResult("ok", account=acct)

    def google_login(self, claims: dict[str, Any], ip: str) -> tuple[dict[str, Any], str]:
        """→ (tài khoản, reason ∈ known|linked|created). Lỗi → PortalError(code: sub_mismatch|blocked|rate_limited|account_locked|pending|
        unverified)."""
        sub = claims.get("sub")
        email = S.normalize_email(claims.get("email"))
        if not isinstance(sub, str) or not sub or email is None:
            raise PortalError("unverified", "Tài khoản Google chưa có email đã xác minh.")
        now = self.now()
        name = S.clean_name(claims.get("name")) or email.split("@", 1)[0]
        reason = "known"
        with self.store.tx() as c:
            row = c.execute("SELECT account_id FROM identities WHERE kind='google' AND subject=?", (sub,)).fetchone()
            aid = row["account_id"] if row else None
            if aid is None:
                u = c.execute("SELECT * FROM accounts WHERE email=?", (email,)).fetchone()
                if u is not None:
                    bound = c.execute("SELECT 1 FROM identities WHERE account_id=? AND kind='google'", (u["id"],)).fetchone()
                    if bound is not None:
                        self.audit("login.google", outcome="denied", ip=ip, target=u["id"], error_code="sub_mismatch", conn=c)
                        raise PortalError("sub_mismatch", "", {"email": email})
                    if u["state"] == "pending":
                        self.audit("login.google", outcome="denied", ip=ip, target=u["id"], error_code="pending", conn=c)
                        raise PortalError("pending", "")
                    aid, reason = u["id"], "linked"
                    c.execute("UPDATE accounts SET email_verified=1 WHERE id=?", (aid,))
                else:
                    if self.blocked(email):
                        self.audit("login.google", outcome="denied", ip=ip, error_code="blocked", conn=c)
                        raise PortalError("blocked", "", {"email": email})
                    limit = self.cfg.limits.signups_per_ip_day
                    if limit and self.rl_hit(f"signup:ip:day:{ip}", 86400, conn=c) > limit:
                        self.audit("login.google", outcome="denied", ip=ip, error_code="signup_limit", conn=c)
                        raise PortalError("rate_limited", "")
                    aid, reason = ids.new_account_id(), "created"
                    c.execute("INSERT INTO accounts(id, email, email_verified, name, kind, state, created_by, created_at) "
                              "VALUES (?,?,1,?,'google','active','google',?)", (aid, email, name, now))
                c.execute("INSERT INTO identities(account_id, kind, subject, created_at) VALUES (?,'google',?,?)", (aid, sub, now))
            acct = dict(c.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone())
            if acct["state"] != "active":
                self.audit("login.google", outcome="denied", actor=aid, ip=ip, error_code="account_locked", conn=c)
                raise PortalError("account_locked", "")
            c.execute("UPDATE accounts SET last_login_at=? WHERE id=?", (now, aid))
            self.audit("login.google", actor=aid, ip=ip, reason=reason, conn=c)
        return acct, reason

    # ================================================================== phiên
    def create_session(self, aid: str, *, kind: str = "portal", method: str = "password", ip: str = "", ua: str = "") -> str:
        raw = S.new_token(32)
        now = self.now()
        ttl = ADMIN_SESSION_MAX_S if kind == "admin" else SESSION_MAX_S
        self.store.exec("INSERT INTO sessions(sid_hash, account_id, kind, created_at, last_seen, expires_at, ip, ua_hash, method, step_up_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)", (S.sha256_hex(raw), aid, kind, now, now, now + ttl, ip[:64],
                                                        S.sha256_hex(ua or "")[:16], method, now if kind == "admin" else None))
        return raw

    def session(self, raw: Any, kind: str = "portal") -> tuple[dict[str, Any], dict[str, Any]] | None:
        if not S.plausible_token(raw):
            return None
        h = S.sha256_hex(raw)
        s = self.store.one("SELECT * FROM sessions WHERE sid_hash=? AND kind=?", (h, kind))
        now = self.now()
        idle = ADMIN_SESSION_IDLE_S if kind == "admin" else SESSION_IDLE_S
        if s is None or s["revoked_at"] is not None or s["expires_at"] <= now or s["last_seen"] + idle <= now:
            return None
        acct = self.account(s["account_id"])
        if acct is None or acct["state"] != "active" or (kind == "admin" and not acct["is_realm_admin"]):
            return None
        if now - s["last_seen"] >= TOUCH_EVERY_S:
            self.store.exec("UPDATE sessions SET last_seen=? WHERE sid_hash=?", (now, h))
        return acct, s

    def revoke_session(self, sid_hash: str, *, actor: str | None, ip: str = "", owner: str | None = None) -> bool:
        q = "UPDATE sessions SET revoked_at=? WHERE sid_hash=? AND revoked_at IS NULL" + (" AND account_id=?" if owner else "")
        n = self.store.exec(q, (self.now(), sid_hash, owner) if owner else (self.now(), sid_hash))
        if n:
            self.audit("session.revoke", actor=actor, ip=ip, target=S.session_ref(sid_hash))
        return bool(n)

    def revoke_all(self, aid: str, *, except_hash: str | None = None, actor: str | None = None, ip: str = "",
                   hubs: bool = True) -> dict[str, int]:
        """Huỷ mọi phiên cổng của tài khoản (trừ `except_hash`) + phiên hub ở mọi Studio đang có (admind `realm.sessions_revoke`)."""
        n = self.store.exec("UPDATE sessions SET revoked_at=? WHERE account_id=? AND revoked_at IS NULL AND sid_hash != ?",
                            (self.now(), aid, except_hash or ""))
        studios_n = 0
        if hubs:
            for st in self.store.all("SELECT s.* FROM studios s JOIN memberships m ON m.studio_id=s.id WHERE m.account_id=? "
                                     "AND s.hub_ref IS NOT NULL AND s.state IN ('ready','sleeping','locked')", (aid,)):
                try:
                    self.admind.call("realm.sessions_revoke", {"hub_ref": st["hub_ref"], "account_id": aid}, ip=ip)
                    studios_n += 1
                except (AdmindError, AdmindUnavailable) as e:  # Studio ngủ / admind tạm lỗi: phiên hub hết theo hạn + sổ thu hồi
                    log.warning("huỷ phiên hub %s lỗi: %s", st["id"], getattr(e, "code", e.__class__.__name__))
        self.audit("session.revoke_all", actor=actor or aid, ip=ip, target=aid, sessions=n, studios=studios_n)
        return {"sessions": n, "studios": studios_n}

    def sessions_of(self, aid: str) -> list[dict[str, Any]]:
        return self.store.all("SELECT sid_hash, kind, created_at, last_seen, ip, method FROM sessions WHERE account_id=? AND kind='portal' "
                              "AND revoked_at IS NULL AND expires_at > ? ORDER BY last_seen DESC LIMIT 50", (aid, self.now()))

    # ================================================================== mật khẩu
    def set_password(self, acct: dict[str, Any], new: Any, *, ip: str = "", current_hash: str | None = None,
                     logout_others: bool = True, require_current: Any = None) -> None:
        if require_current is not None and not S.check_password(require_current, acct.get("pw_hash")):
            raise PortalError("bad_current", "Mật khẩu hiện tại chưa đúng.")
        old_ok = not (acct.get("pw_hash") and S.check_password(new, acct["pw_hash"]))
        prob = S.password_problem(new, username=acct.get("username") or acct.get("email"), old_ok=old_ok)
        if prob:
            raise PortalError("weak", prob)
        h = S.hash_password(new)
        with self.store.tx() as c:
            c.execute("UPDATE accounts SET pw_hash=?, must_change_pw=0 WHERE id=?", (h, acct["id"]))
            self.audit("password.change", actor=acct["id"], ip=ip, target=acct["id"], conn=c)
        if logout_others:
            self.revoke_all(acct["id"], except_hash=current_hash, actor=acct["id"], ip=ip)
        self._send(acct.get("email"), M.password_changed_mail(self.cfg.display_name, self.origin))

    def request_reset(self, email_in: Any, *, ip: str = "") -> str:
        """Gửi link đặt lại. Trả `sent` (CÙNG câu dù email có hay không), `invalid` (sai dạng), `no_smtp`, `limited`."""
        email = S.normalize_email(email_in)
        if email is None:
            return "invalid"
        if not self.mail_on():
            return "no_smtp"
        if self.rl_hit(f"reset:ip:{ip}", 3600) > 20 or self.rl_hit(f"reset:email:{email}", 3600) > RESET_PER_HOUR:
            self.audit("password.reset_request", outcome="denied", ip=ip, error_code="rate_limited")
            return "sent"
        acct = self.store.one("SELECT * FROM accounts WHERE email=?", (email,))
        if acct is None or acct["state"] != "active" or not acct.get("pw_hash"):
            self.audit("password.reset_request", outcome="denied", ip=ip, error_code="no_account")
            return "sent"
        last = self.store.one("SELECT MAX(created_at) t FROM email_tokens WHERE account_id=? AND purpose='reset'", (acct["id"],))
        if last and last["t"] and self.now() - float(last["t"]) < RESET_RESEND_S:
            return "sent"
        token = S.new_token(32)
        now = self.now()
        with self.store.tx() as c:
            c.execute("UPDATE email_tokens SET used_at=? WHERE account_id=? AND purpose='reset' AND used_at IS NULL", (now, acct["id"]))
            c.execute("INSERT INTO email_tokens(hash, account_id, email, purpose, exp, created_at) VALUES (?,?,?,'reset',?,?)",
                      (S.sha256_hex(token), acct["id"], email, now + RESET_TTL_S, now))
            self.audit("password.reset_request", actor=acct["id"], ip=ip, conn=c)
        self._send(email, M.reset_mail(self.cfg.display_name, f"{self.origin}/password/reset?t={token}"))
        return "sent"

    def reset_account(self, token: Any) -> dict[str, Any] | None:
        if not S.plausible_token(token):
            return None
        r = self.store.one("SELECT * FROM email_tokens WHERE hash=? AND purpose='reset'", (S.sha256_hex(token),))
        if not r or r["used_at"] is not None or float(r["exp"]) <= self.now():
            return None
        acct = self.account(r["account_id"])
        return acct if acct and acct["state"] == "active" else None

    def reset_password(self, token: Any, new: Any, *, ip: str = "") -> dict[str, Any]:
        acct = self.reset_account(token)
        if acct is None:
            raise PortalError("expired", "")
        self.set_password(acct, new, ip=ip, logout_others=False)
        self.store.exec("UPDATE email_tokens SET used_at=? WHERE hash=?", (self.now(), S.sha256_hex(token)))
        self.revoke_all(acct["id"], actor=acct["id"], ip=ip)
        self.audit("password.reset", actor=acct["id"], ip=ip, target=acct["id"])
        return acct

    def accept_terms(self, aid: str, *, ip: str = "") -> None:
        n = self.store.exec("UPDATE accounts SET terms_at=? WHERE id=? AND terms_at IS NULL", (self.now(), aid))
        if n:
            self.audit("terms.accept", actor=aid, ip=ip)

    # ================================================================== Studio — xem
    def reserved(self) -> set[str]:
        return self.cfg.reserved_labels()

    def studio(self, sid: str) -> dict[str, Any] | None:
        return self.store.one("SELECT * FROM studios WHERE id=?", (sid,))

    def studio_by_slug(self, slug: str) -> dict[str, Any] | None:
        return self.store.one("SELECT * FROM studios WHERE slug=? AND state!='deleted'", (slug,))

    def owned(self, aid: str) -> list[dict[str, Any]]:
        return self.store.all("SELECT * FROM studios WHERE owner_account_id=? AND state!='deleted' ORDER BY created_at", (aid,))

    def memberships(self, aid: str) -> list[dict[str, Any]]:
        return self.store.all("SELECT s.*, m.role FROM memberships m JOIN studios s ON s.id=m.studio_id WHERE m.account_id=? "
                              "AND s.state NOT IN ('deleted','deleting') ORDER BY (s.owner_account_id=m.account_id) DESC, "
                              "COALESCE(s.last_active_at, s.created_at) DESC", (aid,))

    def role_in(self, aid: str, studio_id: str) -> str | None:
        r = self.store.one("SELECT role FROM memberships WHERE studio_id=? AND account_id=?", (studio_id, aid))
        return r["role"] if r else None

    def pending_invites(self, acct: dict[str, Any]) -> list[dict[str, Any]]:
        if not acct.get("email") and not acct.get("username"):
            return []
        return self.store.all(
            "SELECT i.*, s.name AS studio_name, s.slug, s.state AS studio_state, a.name AS inviter_name FROM invitations i "
            "JOIN studios s ON s.id=i.studio_id LEFT JOIN accounts a ON a.id=i.invited_by "
            "WHERE i.accepted_at IS NULL AND i.revoked_at IS NULL AND i.declined_at IS NULL AND i.exp > ? AND s.state NOT IN ('deleted','deleting','failed') "
            "AND ((i.email IS NOT NULL AND i.email=?) OR (i.username IS NOT NULL AND i.username=?)) "
            "AND NOT EXISTS (SELECT 1 FROM memberships m WHERE m.studio_id=i.studio_id AND m.account_id=?) ORDER BY i.created_at",
            (self.now(), acct.get("email") or "", acct.get("username") or "", acct["id"]))

    def addon(self, aid: str, key: str) -> Any:
        return self.store.effective_addons(aid, now=self.now()).get(key)

    def can_own_more(self, aid: str) -> bool:
        return len(self.owned(aid)) < max(1, int(self.addon(aid, "studio.max_owned") or 1))

    def realm_full(self) -> bool:
        n = self.store.one("SELECT COUNT(*) n FROM studios WHERE state NOT IN ('deleted','failed')")
        return int((n or {"n": 0})["n"]) >= self.cfg.limits.max_studios

    def active_full(self) -> bool:
        n = self.store.one("SELECT COUNT(*) n FROM studios WHERE state='ready'")
        return int((n or {"n": 0})["n"]) >= self.cfg.limits.max_active_studios

    def slug_check(self, slug: Any) -> dict[str, Any]:
        """{ok, code, slug, suggestions} — code ∈ empty|short|long|chars|dash|reserved|taken (chữ ở template)."""
        s = slug.strip().lower() if isinstance(slug, str) else ""
        code = S.slug_problem(s, self.reserved())
        out: dict[str, Any] = {"slug": s, "ok": code is None, "code": code, "suggestions": [],
                               "url": f"https://{s}.{self.cfg.zone}" if code is None else None}
        if code == "chars" and s:
            out["suggestions"] = [x for x in [S.slug_from_name(s)] if x and S.slug_problem(x, self.reserved()) is None]
        if code is None and self.store.one("SELECT 1 FROM studios WHERE slug=?", (s,)):
            out.update(ok=False, code="taken", url=None)
            sugg = []
            for suf in ("studio", "team", str(secrets.randbelow(90) + 10), str(secrets.randbelow(900) + 100)):
                cand = f"{s[:40 - len(suf) - 1]}-{suf}"
                if S.slug_problem(cand, self.reserved()) is None and not self.store.one("SELECT 1 FROM studios WHERE slug=?", (cand,)):
                    sugg.append(cand)
            out["suggestions"] = sugg[:3]
        return out

    # ================================================================== Studio — tạo (§5.1)
    def create_studio(self, owner: dict[str, Any], *, name: Any, slug: Any, ip: str = "", by: str | None = None) -> dict[str, Any]:
        name_c = S.clean_name(name, 60)
        if not name_c:
            raise PortalError("name", "Cần tên Studio.")
        chk = self.slug_check(slug)
        if not chk["ok"]:
            raise PortalError("slug", "", chk)
        if not self.can_own_more(owner["id"]):
            raise PortalError("owned", "Tài khoản đã sở hữu Studio.")
        if self.realm_full():
            raise PortalError("full", "", {"reason": "realm_full"})
        sid, now = ids.new_studio_id(), self.now()
        slot = len(self.owned(owner["id"]))
        actor = by or owner["id"]
        try:
            with self.store.tx() as c:
                c.execute("INSERT INTO studios(id, slug, name, owner_account_id, owner_slot, state, roster_seq, created_at, updated_at) "
                          "VALUES (?,?,?,?,?,'provisioning',1,?,?)", (sid, chk["slug"], name_c, owner["id"], slot, now, now))
                c.execute("INSERT INTO memberships(studio_id, account_id, role, added_by, created_at) VALUES (?,?,'owner',?,?)",
                          (sid, owner["id"], actor, now))
                self.audit("studio.create", actor=actor, ip=ip, target=sid, conn=c, slug=chk["slug"], owner=owner["id"])
        except sqlite3.IntegrityError:  # hai tab cùng tạo (UNIQUE chủ/slug)
            if not self.can_own_more(owner["id"]):
                raise PortalError("owned", "Tài khoản đã sở hữu Studio.") from None
            raise PortalError("slug", "", {**chk, "ok": False, "code": "taken"}) from None
        try:
            res = self.admind.call("realm.studio_create", {"studio_id": sid, "slug": chk["slug"], "name": name_c}, ip=ip)
        except (AdmindError, AdmindUnavailable) as e:
            self._drop_studio(sid, actor=actor, ip=ip, why=getattr(e, "code", "unavailable"))
            reason = (getattr(e, "data", None) or {}).get("reason") if isinstance(getattr(e, "data", None), dict) else None
            if reason in ("realm_full", "machine_full"):
                raise PortalError("full", "", {"reason": reason}) from None
            if getattr(e, "code", "") == "conflict" and "tên miền" in getattr(e, "message", ""):
                raise PortalError("slug", "", {**chk, "ok": False, "code": "taken"}) from None
            raise PortalError("admind", "Máy chủ chưa nhận yêu cầu tạo Studio. Thử lại sau ít phút.") from None
        self.store.exec("UPDATE studios SET hub_ref=?, job_id=?, create_attempts=1, updated_at=? WHERE id=?",
                        (res.get("hub_ref"), res.get("job_id"), self.now(), sid))
        return self.studio(sid) or {}

    def _drop_studio(self, sid: str, *, actor: str | None, ip: str, why: str) -> None:
        """Gỡ hẳn dòng Studio CHƯA có gì trên máy (admind từ chối / huỷ tạo) → trả lại địa chỉ."""
        with self.store.tx() as c:
            c.execute("UPDATE studios SET state='deleted', deleted_at=? WHERE id=?", (self.now(), sid))
            c.execute("DELETE FROM memberships WHERE studio_id=?", (sid,))
            c.execute("DELETE FROM invitations WHERE studio_id=?", (sid,))
            c.execute("DELETE FROM studios WHERE id=?", (sid,))
            self.audit("studio.drop", actor=actor, ip=ip, target=sid, conn=c, why=why[:40])

    def refresh(self, st: dict[str, Any], *, ip: str = "") -> dict[str, Any]:
        """Đối chiếu trạng thái với admind (`realm.studio_get`) → cập nhật `studios.state`/`hub_id`. Trả tiến độ để hiển thị."""
        if not st.get("hub_ref"):
            return {"state": st["state"], "steps": [], "job": None}
        try:
            info = self.admind.call("realm.studio_get", {"hub_ref": st["hub_ref"]}, ip=ip)
        except (AdmindError, AdmindUnavailable) as e:
            log.warning("studio_get %s lỗi: %s", st["id"], getattr(e, "code", e.__class__.__name__))
            return {"state": st["state"], "steps": self.prov_steps(None, st["state"]), "job": None, "unavailable": True}
        hub_state = info.get("state")
        job = info.get("job") or None
        new = HUB_STATE.get(str(hub_state), st["state"])
        if st["state"] == "locked" and new == "ready":
            new = "locked"  # khoá của quản trị hệ thắng (S6b)
        if job and job.get("kind") == "studio.create" and job.get("state") == "failed":
            new = "failed"
        upd: dict[str, Any] = {}
        if new != st["state"]:
            upd["state"] = new
        if info.get("hub_id") and info.get("hub_id") != st.get("hub_id"):
            upd["hub_id"] = info["hub_id"]
        if job and job.get("error"):
            upd["error_code"] = str(job.get("id") or "")[-8:]
        if upd:
            sets = ", ".join(f"{k}=?" for k in upd) + ", updated_at=?"
            self.store.exec(f"UPDATE studios SET {sets} WHERE id=?", (*upd.values(), self.now(), st["id"]))
            if upd.get("state") in ("ready", "failed", "sleeping") and upd["state"] != st["state"]:
                self.audit("studio.state", target=st["id"], ip=ip, state=upd["state"], previous=st["state"])
            if upd.get("state") == "ready" and st["state"] == "provisioning":
                owner = self.account(st["owner_account_id"])
                self._send(owner and owner.get("email"), M.studio_ready_mail(self.cfg.display_name, self.origin, st["slug"]))
                self.push_roster(st["id"])
            elif upd.get("state") == "ready" and st["state"] != "ready":
                self.push_roster_if_stale(st["id"])  # vừa thức dậy: thay đổi thành viên lúc ngủ phải tới hub NGAY
        return {"state": upd.get("state", st["state"]), "steps": self.prov_steps(job, upd.get("state", st["state"])), "job": job}

    @staticmethod
    def prov_steps(job: dict[str, Any] | None, state: str) -> list[dict[str, Any]]:
        groups: list[list[str]] = [[] for _ in PROV_STEPS]
        for s in (job or {}).get("steps") or []:
            g = STEP_GROUP.get(s.get("name"))
            if g is not None:
                groups[g].append(str(s.get("state")))
        out = []
        current_set = False
        for i, title in enumerate(PROV_STEPS):
            st = groups[i]
            if i == 0 or state == "ready" or (st and all(x in ("done", "skipped") for x in st)):
                v = "done"
            elif any(x == "failed" for x in st):
                v = "failed"
            elif not current_set:
                v = "current"
                current_set = True
            else:
                v = "pending"
            out.append({"title": title, "note": PROV_NOTES[i], "state": v})
        if state == "failed" and not any(x["state"] == "failed" for x in out):
            for x in out:
                if x["state"] == "current":
                    x["state"] = "failed"
        return out

    def retry_create(self, st: dict[str, Any], actor: dict[str, Any], *, ip: str = "") -> None:
        if st["owner_account_id"] != actor["id"] or st["state"] != "failed":
            raise PortalError("state", "Studio không ở trạng thái thử lại được.")
        if int(st.get("create_attempts") or 0) >= MAX_CREATE_ATTEMPTS:
            raise PortalError("attempts", "Đã thử lại nhiều lần — cần quản trị hệ kiểm tra.")
        try:
            self.admind.call("realm.studio_retry", {"hub_ref": st["hub_ref"]}, ip=ip)
        except (AdmindError, AdmindUnavailable) as e:
            raise PortalError("admind", "Máy chủ chưa nhận yêu cầu thử lại. Thử lại sau ít phút.") from e
        self.store.exec("UPDATE studios SET state='provisioning', create_attempts=create_attempts+1, error_code=NULL, updated_at=? "
                        "WHERE id=?", (self.now(), st["id"]))
        self.audit("studio.retry", actor=actor["id"], ip=ip, target=st["id"])

    def cancel_create(self, st: dict[str, Any], actor: dict[str, Any], *, ip: str = "") -> None:
        if st["owner_account_id"] != actor["id"] or st["state"] != "failed":
            raise PortalError("state", "Chỉ huỷ được Studio tạo chưa xong.")
        try:
            self.admind.call("realm.studio_cancel", {"hub_ref": st["hub_ref"]}, ip=ip)
        except (AdmindError, AdmindUnavailable) as e:
            raise PortalError("admind", "Máy chủ chưa huỷ được. Thử lại sau ít phút.") from e
        self._drop_studio(st["id"], actor=actor["id"], ip=ip, why="cancel")

    # ================================================================== lời mời (S5 làm đủ; S4 chỉ nhận ở /start)
    def accept_invite(self, acct: dict[str, Any], inv_id: Any, *, ip: str = "") -> dict[str, Any]:
        """Nhận lời mời từ /start (lời mời khớp đúng email/tên đăng nhập của tài khoản) — cùng luật với link `/invite/<token>`."""
        inv = next((i for i in self.pending_invites(acct) if i["id"] == inv_id), None)
        if inv is None:
            raise PortalError("invite_gone", "")
        return self.members.accept(acct, inv, ip=ip)

    def push_roster(self, studio_id: str) -> bool:
        """Đẩy sổ thành viên vào hub (admind `realm.members_push`) — best-effort: hub ngủ/chưa có bản hỗ trợ → lần sau đẩy lại."""
        st = self.studio(studio_id)
        if not st or not st.get("hub_ref") or st["state"] not in ("ready",):
            return False
        members = [{"account_id": m["account_id"], "role": m["role"], "name": m["name"] or "", "email": m["email"] or ""}
                   for m in self.store.all("SELECT m.account_id, m.role, a.name, a.email FROM memberships m JOIN accounts a "
                                           "ON a.id=m.account_id WHERE m.studio_id=?", (studio_id,))]
        seq = max(1, int(st["roster_seq"]))
        try:
            self.admind.call("realm.members_push", {"hub_ref": st["hub_ref"], "roster_seq": seq, "members": members})
        except (AdmindError, AdmindUnavailable) as e:
            log.info("đẩy sổ thành viên %s chưa được: %s", studio_id, getattr(e, "code", e.__class__.__name__))
            return False
        self.store.exec("UPDATE studios SET roster_pushed_seq=MAX(roster_pushed_seq, ?) WHERE id=?", (seq, studio_id))
        return True

    def push_roster_if_stale(self, studio_id: str) -> bool:
        """Đẩy lại sổ khi bản trong hub cũ hơn bản ở cổng (lần đẩy trước lỗi / Studio đang ngủ lúc đổi thành viên) — nếu không, người bị gỡ
        hoặc hạ vai trò vẫn giữ vai trò cũ trong hub qua Telegram/Slack (review S6b)."""
        st = self.studio(studio_id)
        if not st or max(1, int(st.get("roster_seq") or 0)) <= int(st.get("roster_pushed_seq") or 0):
            return False
        return self.push_roster(studio_id)

    def push_stale_rosters(self) -> int:
        n = 0
        for r in self.store.all("SELECT id FROM studios WHERE state='ready' AND hub_ref IS NOT NULL "
                                "AND MAX(1, roster_seq) > roster_pushed_seq"):
            n += 1 if self.push_roster(r["id"]) else 0
        return n

    # ================================================================== vào Studio (§4) + ngủ/đánh thức (Q8, §5.4)
    def enter(self, acct: dict[str, Any], slug: str, *, ip: str = "") -> tuple[str, dict[str, Any]]:
        """→ (quyết định, dữ liệu): handoff | waking | queue | progress | unavailable. KHÔNG phân biệt "không có Studio" với "không phải
        thành viên" (cùng `unavailable`)."""
        st = self.studio_by_slug(slug) if ids.valid_slug(slug or "") else None
        role = self.role_in(acct["id"], st["id"]) if st else None
        if st is None or role is None:
            self.audit("studio.enter", outcome="denied", actor=acct["id"], ip=ip, error_code="not_member", slug=(slug or "")[:40])
            return "unavailable", {"reason": "not_member"}
        if st["state"] in ("provisioning", "failed"):
            if st["owner_account_id"] == acct["id"]:
                return "progress", {"studio": st}
            return "unavailable", {"reason": "not_ready", "studio": st}
        if st["state"] == "locked":
            return "unavailable", {"reason": "locked", "studio": st}
        if st["state"] == "sleeping":
            return self._wake(st, acct, ip=ip)
        if st["state"] != "ready":
            return "unavailable", {"reason": "not_ready", "studio": st}
        if not st.get("hub_id"):
            self.refresh(st, ip=ip)
            st = self.studio(st["id"]) or st
            if not st.get("hub_id"):
                return "unavailable", {"reason": "no_hub_id", "studio": st}
        token = self.mint_handoff(acct, st, role)
        self.store.exec("UPDATE studios SET last_active_at=? WHERE id=?", (self.now(), st["id"]))
        self.audit("studio.handoff", actor=acct["id"], ip=ip, target=st["id"], role=role)
        return "handoff", {"studio": st, "role": role, "token": token, "action": f"https://{st['slug']}.{self.cfg.zone}/login/portal"}

    def _wake(self, st: dict[str, Any], acct: dict[str, Any], *, ip: str) -> tuple[str, dict[str, Any]]:
        info = self.refresh(st, ip=ip)
        if info["state"] == "ready":
            return self.enter(acct, st["slug"], ip=ip)
        job = info.get("job") or {}
        if job.get("kind") == "studio.wake" and job.get("state") in ("queued", "running"):
            return "waking", {"studio": st, "since": job.get("created_at")}
        if self.active_full():
            return "queue", {"studio": st}
        try:
            res = self.admind.call("realm.studio_wake", {"hub_ref": st["hub_ref"]}, ip=ip)
        except AdmindError as e:
            if e.code == "conflict":  # đang có thao tác khác (vd job đánh thức của tab khác) → chờ
                return "waking", {"studio": st}
            log.warning("đánh thức %s lỗi: %s", st["id"], e.code)
            return "unavailable", {"reason": "wake_failed", "studio": st}
        except AdmindUnavailable:
            return "unavailable", {"reason": "wake_failed", "studio": st}
        self.store.exec("UPDATE studios SET job_id=?, updated_at=? WHERE id=?", (res.get("job_id"), self.now(), st["id"]))
        self.audit("studio.wake", actor=acct["id"], ip=ip, target=st["id"])
        return "waking", {"studio": st}

    def mint_handoff(self, acct: dict[str, Any], st: dict[str, Any], role: str) -> str:
        from ..realm.keys import signing_key
        from . import handoff

        key = signing_key(self.store.paths)
        if key is None:
            raise PortalError("no_key", "Hệ chưa có khoá ký — quản trị chạy `cfharness realm init --keys-only`.")
        return handoff.mint(key, iss=self.cfg.id, aud=str(st["hub_id"]), sub=acct["id"], role=role, name=acct.get("name") or "",
                            email=acct.get("email") or "", roster_seq=int(st.get("roster_seq") or 0), ttl_s=HANDOFF_TTL_S,
                            now=self.now())

    def sleep_idle(self) -> int:
        """Cho ngủ Studio không ai vào ≥ `limits.sleep_after_days` (trừ chủ có addon `studio.no_sleep`). Không bao giờ xoá (Q8)."""
        cutoff = self.now() - self.cfg.limits.sleep_after_days * 86400
        n = 0
        for st in self.store.all("SELECT * FROM studios WHERE state='ready' AND COALESCE(last_active_at, created_at) < ?", (cutoff,)):
            if self.addon(st["owner_account_id"], "studio.no_sleep"):
                continue
            try:
                self.admind.call("realm.studio_sleep", {"hub_ref": st["hub_ref"]})
            except (AdmindError, AdmindUnavailable) as e:
                log.info("cho ngủ %s chưa được: %s", st["id"], getattr(e, "code", e.__class__.__name__))
                continue
            self.store.exec("UPDATE studios SET state='sleeping', updated_at=? WHERE id=?", (self.now(), st["id"]))
            self.audit("studio.sleep", actor="portal", target=st["id"])
            n += 1
        return n

    def tick(self) -> None:
        """Vòng nền: đối chiếu Studio đang tạo/đánh thức, cho ngủ Studio rảnh, dọn bảng."""
        for st in self.store.all("SELECT * FROM studios WHERE state='provisioning' OR (state='sleeping' AND job_id IS NOT NULL)"):
            self.refresh(st)
        self.push_stale_rosters()  # lần đẩy trước lỗi / thay đổi lúc Studio ngủ (review S6b)
        self.sleep_idle()
        self.admin.tick()
        self.cleanup()

    def waitlist(self, aid: str, *, ip: str = "") -> None:
        n = self.store.exec("INSERT OR IGNORE INTO capacity_waitlist(account_id, created_at) VALUES (?,?)", (aid, self.now()))
        if n:
            self.audit("capacity.waitlist", actor=aid, ip=ip)

    # ================================================================== quản trị hệ (Q13 + S4: cấp tài khoản, khoá, chặn, tải máy)
    def activation(self, token: Any) -> dict[str, Any] | None:
        if not S.plausible_token(token):
            return None
        r = self.store.one("SELECT * FROM email_tokens WHERE hash=? AND purpose='activate'", (S.sha256_hex(token),))
        if not r or r["used_at"] is not None or float(r["exp"]) <= self.now():
            return None
        acct = self.account(r["account_id"])
        return acct if acct and acct["state"] == "pending" and acct["is_realm_admin"] else None

    def totp_pending(self, aid: str, *, rotate: bool = False) -> str:
        from ..web import totp

        name = f"totp-pending.{aid}"
        cur = None if rotate else self.secret(name)
        if not cur:
            cur = totp.new_secret()
            self.vault.set(name, cur)
        return cur

    def activate_admin(self, token: Any, pw: Any, code: Any, *, ip: str = "") -> dict[str, Any]:
        from ..web import totp

        acct = self.activation(token)
        if acct is None:
            raise PortalError("expired", "Link kích hoạt đã dùng hoặc hết hạn — chạy lại `cfharness realm admin-create`.")
        prob = S.password_problem(pw, username=acct.get("username") or acct.get("email"))
        if prob:
            raise PortalError("weak", prob)
        secret = self.totp_pending(acct["id"])
        step = totp.match_step(secret, code, now=self.now())
        if step is None:
            raise PortalError("totp", "Mã xác minh chưa đúng. Kiểm tra giờ trên điện thoại rồi nhập mã mới.")
        self.vault.set(f"totp.{acct['id']}", secret)
        self.vault.delete(f"totp-pending.{acct['id']}")
        with self.store.tx() as c:
            c.execute("UPDATE accounts SET pw_hash=?, must_change_pw=0, state='active', totp_on=1, totp_step=? WHERE id=?",
                      (S.hash_password(pw), step, acct["id"]))
            c.execute("UPDATE email_tokens SET used_at=? WHERE hash=?", (self.now(), S.sha256_hex(token)))
            self.audit("admin.activate", actor=acct["id"], ip=ip, target=acct["id"], conn=c)
        return self.account(acct["id"]) or {}

    def admin_login(self, ident: Any, pw: Any, code: Any, ip: str) -> LoginResult:
        """Vào /admin: mật khẩu + TOTP (Q11/Q13). Chỉ tài khoản quản trị hệ có TOTP. Cùng bộ đếm khoá với đăng nhập cổng.

        Sai TOTP đếm ở khoá RIÊNG theo tài khoản (`totp:acct:<id>`, mật khẩu đúng không xoá được) + cộng vào cặp tài khoản+IP, tài khoản
        và IP như sai mật khẩu; đủ `LOCK_AFTER` → khoá. Bộ đếm cặp/TOTP chỉ được xoá khi CẢ HAI yếu tố đúng (review S6b: chống dò mã 6 số
        khi đã lộ mật khẩu)."""
        from ..web import totp

        ip = (ip or "?")[:64]
        r = self.password_login(ident, pw, ip, clear_pair=False)
        if r.status != "ok":
            return r
        acct = r.account or {}
        aid = acct.get("id")
        tkey, pkey = f"totp:acct:{aid}", f"pw:pair:{aid}:{ip}"
        until = self.rl_locked(tkey)
        if until:
            self.audit("admin.login", outcome="denied", actor=aid, ip=ip, error_code="locked")
            return LoginResult("locked", until=until)
        secret = self.secret(f"totp.{aid}")
        if not acct.get("is_realm_admin") or not acct.get("totp_on") or not secret:
            self.rl_clear(pkey)  # mật khẩu đúng của tài khoản thường: như đăng nhập cổng
            self.audit("admin.login", outcome="denied", actor=aid, ip=ip, error_code="not_admin")
            return LoginResult("bad", remaining=LOCK_AFTER)
        step = totp.match_step(secret, code, now=self.now(), after_step=int(acct.get("totp_step") or -1))
        if step is None:
            locked_until = None
            with self.store.tx() as c:
                nt = self.rl_hit(tkey, LOCK_WINDOW_S, conn=c)
                n = self.rl_hit(pkey, LOCK_WINDOW_S, conn=c)
                na = self.rl_hit(f"pw:acct:{aid}", LOCK_WINDOW_S, conn=c)
                self.rl_hit(f"pw:ip:{ip}", LOCK_WINDOW_S, conn=c)
                if nt >= LOCK_AFTER:
                    locked_until = self.now() + LOCK_S
                    self.rl_lock(tkey, locked_until, conn=c)
                if n >= LOCK_AFTER:
                    locked_until = self.now() + LOCK_S
                    self.rl_lock(pkey, locked_until, conn=c)
                if na >= ACCOUNT_LOCK_AFTER:
                    locked_until = self.now() + LOCK_S
                    self.rl_lock(f"pw:acct:{aid}", locked_until, conn=c)
                self.audit("admin.login", outcome="denied", actor=aid, ip=ip, conn=c, error_code="totp_locked" if locked_until else "totp")
            if locked_until:
                return LoginResult("locked", until=locked_until)
            return LoginResult("bad", remaining=max(0, LOCK_AFTER - max(nt, n)))
        self.rl_clear(pkey)
        self.rl_clear(tkey)
        self.store.exec("UPDATE accounts SET totp_step=? WHERE id=?", (step, aid))
        self.audit("admin.login", actor=aid, ip=ip)
        return LoginResult("ok", account=acct)

    def issue_account(self, admin: dict[str, Any], *, username: Any, name: Any, email: Any = None, mode: str,
                      studio_name: Any = None, studio_slug: Any = None, studio_id: Any = None, role: Any = "member",
                      ip: str = "") -> dict[str, Any]:
        """Quản trị cấp tài khoản mật khẩu (§3.2). A4: BẮT BUỘC `mode` = `new` (tạo Studio cho người này) hoặc `existing` (+ vai trò).
        Trả {account, temp_password (hiện MỘT lần), mailed, studio}."""
        uname = S.normalize_username(username)
        if uname is None:
            raise PortalError("username", "Tên đăng nhập 3–40 ký tự: chữ thường không dấu, số, dấu chấm/gạch.")
        nm = S.clean_name(name)
        if not nm:
            raise PortalError("name", "Cần họ tên.")
        em = None
        if email not in (None, ""):
            em = S.normalize_email(email)
            if em is None:
                raise PortalError("email", "Email chưa đúng dạng.")
        if mode not in ("new", "existing"):
            raise PortalError("mode", "Chọn tạo Studio mới cho người này hoặc thêm vào Studio có sẵn.")
        target = None
        if mode == "existing":
            target = self.studio(str(studio_id or ""))
            if not target or target["state"] in ("deleted", "deleting", "failed"):
                raise PortalError("studio", "Không thấy Studio đã chọn.")
            if role not in ("admin", "member", "viewer"):
                raise PortalError("role", "Vai trò không hợp lệ.")
        else:
            chk = self.slug_check(studio_slug)
            if not chk["ok"]:
                raise PortalError("slug", "Địa chỉ Studio không dùng được.", chk)
            if not S.clean_name(studio_name, 60):
                raise PortalError("studio_name", "Cần tên Studio.")
        temp = S.temp_password()
        aid, now = ids.new_account_id(), self.now()
        try:
            with self.store.tx() as c:
                c.execute("INSERT INTO accounts(id, username, email, email_verified, name, kind, pw_hash, must_change_pw, state, created_by, "
                          "created_at) VALUES (?,?,?,0,?,'password',?,1,'active',?,?)",
                          (aid, uname, em, nm, S.hash_password(temp), admin["id"], now))
                if target is not None:
                    c.execute("INSERT INTO memberships(studio_id, account_id, role, added_by, created_at) VALUES (?,?,?,?,?)",
                              (target["id"], aid, role, admin["id"], now))
                    c.execute("UPDATE studios SET roster_seq=roster_seq+1, updated_at=? WHERE id=?", (now, target["id"]))
                self.audit("admin.account_issue", actor=admin["id"], ip=ip, target=aid, conn=c, username=uname, mode=mode,
                           studio=target and target["id"], role=role if target else "owner")
        except sqlite3.IntegrityError:  # trùng tên đăng nhập/email
            raise PortalError("taken", "Tên đăng nhập hoặc email đã có tài khoản.") from None
        acct = self.account(aid) or {}
        studio = target
        if mode == "new":
            try:
                studio = self.create_studio(acct, name=studio_name, slug=studio_slug, ip=ip, by=admin["id"])
            except PortalError:
                with self.store.tx() as c:  # A4: không để tài khoản không thuộc Studio nào
                    c.execute("UPDATE accounts SET state='disabled' WHERE id=?", (aid,))
                    self.audit("admin.account_issue_rollback", actor=admin["id"], ip=ip, target=aid, conn=c)
                raise
        else:
            self.push_roster(target["id"])  # type: ignore[index]
        mailed = self._send(em, M.credentials_mail(self.cfg.display_name, self.origin, uname, temp))
        return {"account": acct, "temp_password": temp, "mailed": mailed, "studio": studio}

    def admin_set_state(self, admin: dict[str, Any], aid: str, state: str, *, ip: str = "") -> None:
        if state not in ("active", "locked"):
            raise PortalError("state", "Trạng thái không hợp lệ.")
        acct = self.account(aid)
        if not acct or acct["state"] == "pending":
            raise PortalError("not_found", "Không thấy tài khoản.")
        if aid == admin["id"]:
            raise PortalError("self", "Không tự khoá tài khoản của chính mình.")
        self.store.exec("UPDATE accounts SET state=? WHERE id=?", (state, aid))
        self.audit("admin.account_state", actor=admin["id"], ip=ip, target=aid, state=state)
        if state == "locked":
            self.revoke_all(aid, actor=admin["id"], ip=ip)

    def admin_reset_password(self, admin: dict[str, Any], aid: str, *, ip: str = "") -> dict[str, Any]:
        acct = self.account(aid)
        if not acct or acct["kind"] != "password" or acct["state"] == "pending":
            raise PortalError("not_found", "Chỉ đặt lại được tài khoản mật khẩu đang dùng.")
        temp = S.temp_password()
        self.store.exec("UPDATE accounts SET pw_hash=?, must_change_pw=1 WHERE id=?", (S.hash_password(temp), aid))
        self.audit("admin.password_reset", actor=admin["id"], ip=ip, target=aid)
        self.revoke_all(aid, actor=admin["id"], ip=ip)
        mailed = self._send(acct.get("email"), M.credentials_mail(self.cfg.display_name, self.origin, acct.get("username") or "", temp))
        return {"temp_password": temp, "mailed": mailed}

    def block(self, admin: dict[str, Any], kind: str, value: Any, *, note: str = "", ip: str = "", remove: bool = False) -> None:
        if kind not in ("email", "domain"):
            raise PortalError("kind", "Loại chặn không hợp lệ.")
        v = S.normalize_email(value) if kind == "email" else (str(value or "").strip().lower().lstrip("@") or None)
        if not v or (kind == "domain" and not S.normalize_email("x@" + v)):
            raise PortalError("value", "Giá trị chưa đúng dạng.")
        if remove:
            self.store.exec("DELETE FROM blocklist WHERE kind=? AND value=?", (kind, v))
        else:
            self.store.exec("INSERT OR IGNORE INTO blocklist(kind, value, note, created_by, created_at) VALUES (?,?,?,?,?)",
                            (kind, v, S.clean_name(note, 200), admin["id"], self.now()))
        self.audit("admin.block_remove" if remove else "admin.block", actor=admin["id"], ip=ip, target=f"{kind}:{v}")

    def admin_accounts(self, q: Any = None, limit: int = 200) -> list[dict[str, Any]]:
        sql = ("SELECT a.id, a.username, a.email, a.name, a.kind, a.state, a.is_realm_admin, a.created_at, a.last_login_at, "
               "(SELECT COUNT(*) FROM memberships m JOIN studios s ON s.id=m.studio_id WHERE m.account_id=a.id AND s.state!='deleted') "
               "AS studios FROM accounts a")
        if isinstance(q, str) and q.strip():
            like = "%" + q.strip().lower()[:80].replace("%", "").replace("_", "") + "%"
            return self.store.all(sql + " WHERE a.email LIKE ? OR a.username LIKE ? OR lower(a.name) LIKE ? OR a.id=? "
                                  "ORDER BY a.created_at DESC LIMIT ?", (like, like, like, q.strip(), limit))
        return self.store.all(sql + " ORDER BY a.created_at DESC LIMIT ?", (limit,))

    def admin_studios(self) -> list[dict[str, Any]]:
        return self.store.all("SELECT s.id, s.slug, s.name, s.state, s.created_at, s.last_active_at, a.name AS owner_name, "
                              "a.email AS owner_email, (SELECT COUNT(*) FROM memberships m WHERE m.studio_id=s.id) AS members "
                              "FROM studios s JOIN accounts a ON a.id=s.owner_account_id WHERE s.state!='deleted' ORDER BY s.created_at DESC")

    def machine_stats(self) -> dict[str, Any] | None:
        try:
            return self.admind.call("realm.machine_stats", {})
        except (AdmindError, AdmindUnavailable) as e:
            log.info("machine_stats lỗi: %s", getattr(e, "code", e.__class__.__name__))
            return None

    def blocklist(self) -> list[dict[str, Any]]:
        return self.store.all("SELECT kind, value, note, created_at FROM blocklist ORDER BY created_at DESC LIMIT 500")

    def settings_public(self) -> dict[str, Any]:
        return {k: self.setting(k) for k in SETTINGS_SAFE} | {f"{n} (vault)": self.vault.has(n) for n in SECRET_NAMES}


def now_s() -> float:
    return time.time()


__all__ = ["LoginResult", "PortalError", "PortalService", "ROLE_VI", "loads"]
