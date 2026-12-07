"""`hub.studio` — phía hub của cổng đăng nhập (plan-studio-portal §4, §6.3, §6b.2; S2).

- `portal_login(token, host)` (RPC `studio.portal_login`, CHỈ tiến trình web — token loại `web`): kiểm token handoff bằng
  `web.portal.pubkey` (đọc cấu hình MỖI lần — đổi khoá có hiệu lực ngay), `iss` = `web.portal.realm`, `aud` = hub_id,
  `sid` = `web.portal.studio_id` (bắt buộc — thiếu cấu hình → `not_configured`), hạn, jti một lần
  (RAM + `hub_state studio.portal_jti` — sống qua khởi động lại), Host = host của `web.public_origin`, sổ thành viên, danh sách thu hồi.
  Thành công → `{account_id, role, …}`; tiến trình web tạo phiên hub như đăng nhập thường. Audit principal `portal:<realm>:<account_id>`.
- `members_sync {seq, members[{account_id, role}]}` — sổ thành viên do portal đẩy qua admind; `seq` phải TĂNG (bản cũ/trùng → Conflict).
  Tài khoản bị gỡ / hạ vai trò → thu hồi phiên hub của họ ngay.
- `entitlements_sync {seq, entitlements}` — ghi `HUB_HOME/policy/entitlements.json` (thuộc bản chuẩn toàn vẹn: writer hợp lệ được bọc
  trong `guard/integrity.attach`; agent/điều phối viên/chủ Studio sửa tay → bị khôi phục). S2 = CHỈ lưu, chưa áp (S6b).
- `sessions_revoke {account_id}` — thu hồi mọi phiên hub của tài khoản: `hub_state studio.revoked` + file `HUB_HOME/auth/portal-revoked.json`
  (0600) mà tiến trình web đọc theo mtime (`web/portal.py`). Token handoff có `iat` ≤ mốc thu hồi cũng bị từ chối.

Ba method ghi sổ/entitlements/thu hồi CHỈ nhận người gọi là CLI của người trên máy (token người — admind chạy `sudo -u <user> cfharness
studio …`) hoặc nội bộ daemon; web/MCP/chat/điều phối viên/agent bị từ chối (`require_machine_admin`).
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..errors import Blocked, Conflict, HubError
from . import handoff as H

if TYPE_CHECKING:
    from ..hub import Hub

log = logging.getLogger("cfharness.studio")

MODES = ("local", "portal")
JTI_KEY = "studio.portal_jti"
ROSTER_KEY = "studio.roster"
REVOKED_KEY = "studio.revoked"
ENTITLEMENTS_FILE = "entitlements.json"
REVOKED_FILE = "portal-revoked.json"
MEMBERS_MAX = 1000
ENTITLEMENTS_MAX_BYTES = 64 * 1024
REVOKE_KEEP_S = 31 * 86400  # ≥ tuổi tối đa của phiên web (`web.session_max_age_s` ≤ 30 ngày)
REASON_TEXT = {
    "not_portal": "hub này không bật đăng nhập qua cổng",
    "not_configured": "chưa cấu hình khoá cổng đăng nhập",
    "bad_host": "sai địa chỉ Studio",
    "bad_studio": "token dành cho Studio khác",
    "not_member": "tài khoản không còn là thành viên Studio",
    "revoked": "phiên của tài khoản đã bị thu hồi",
}


def portal_cfg(hub: "Hub") -> dict[str, Any]:
    """`{mode, pubkey, origin, realm, studio_id, public_origin}` từ nhánh `web` của config (đọc mới mỗi lần)."""
    try:
        web = hub.config.get("web") or {}
    except (KeyError, TypeError, ValueError):
        web = {}
    p = web.get("portal") if isinstance(web.get("portal"), dict) else {}
    mode = web.get("login_mode") if web.get("login_mode") in MODES else "local"
    return {"mode": mode, "pubkey": p.get("pubkey"), "origin": p.get("origin"), "realm": p.get("realm"), "studio_id": p.get("studio_id"),
            "public_origin": web.get("public_origin")}


def require_machine_admin(what: str) -> None:
    """Chỉ CLI của người trên máy (token người `<socket>.auth` — admind gọi `sudo -u <user> cfharness studio …`) hoặc nội bộ daemon.
    Web (kể cả phiên chủ Studio), MCP, Telegram/Slack, điều phối viên, agent → Blocked + audit `auth.denied`."""
    from ..auth import CURRENT_CALLER

    c = CURRENT_CALLER.get()
    if c is None or c.internal:
        return
    if c.via == "socket" and c.human and c.cred in (None, "human"):
        return
    from ..approvals import audit_record

    try:
        audit_record("auth.denied", c.agent_id, c.run_id, {"what": what, "layer": "service", **c.to_dict(), "actor": "user", "channel": c.via})
    except Exception:  # fail-closed: audit lỗi không mở cổng — vẫn từ chối bên dưới
        log.debug("không ghi được auth.denied cho %s", what, exc_info=True)
    raise Blocked(f"{what}: chỉ quản trị máy (CLI trên máy chạy hub) được làm", data={"reason": "not_machine_admin"})


class StudioService:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self._jti: H.JtiCache | None = None

    # ------------------------------------------------------------------ đọc
    def cfg(self) -> dict[str, Any]:
        return portal_cfg(self.hub)

    def hub_id(self) -> str:
        from ..admin_overview import hub_id

        return hub_id(self.hub.paths.home)

    def roster(self) -> dict[str, Any]:
        r = self.hub.store.state_get(ROSTER_KEY, None)
        return r if isinstance(r, dict) else {"seq": 0, "members": []}

    def entitlements_path(self) -> Path:
        return self.hub.paths.home / "policy" / ENTITLEMENTS_FILE

    def entitlements(self) -> dict[str, Any] | None:
        try:
            d = json.loads(self.entitlements_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return d if isinstance(d, dict) else None

    def status(self, p: dict[str, Any] | None = None) -> dict[str, Any]:
        c = self.cfg()
        ent = self.entitlements() or {}
        r = self.roster()
        from . import entitlements as E

        return {"login_mode": c["mode"], "realm": c["realm"], "portal_origin": c["origin"], "pubkey_set": bool(c["pubkey"]),
                "hub_id": self.hub_id(), "roster_seq": int(r.get("seq") or 0), "members": len(r.get("members") or []),
                "entitlements_seq": ent.get("seq"), "revoked": len(self._revoked()),
                "entitlements": E.summary(self.hub) if c["mode"] == "portal" else None}

    # ------------------------------------------------------------------ đăng nhập qua portal
    def _cache(self) -> H.JtiCache:
        if self._jti is None:
            self._jti = H.JtiCache()
            self._jti.load(self.hub.store.state_get(JTI_KEY, {}))
        return self._jti

    def portal_login(self, p: dict[str, Any]) -> dict[str, Any]:
        from ..auth import CURRENT_CALLER

        token = p.pop("token", None)  # KHÔNG BAO GIỜ vào audit/log
        host = str(p.get("host") or "").lower()
        c = CURRENT_CALLER.get()
        if c is not None and not c.internal and c.cred != "web":
            raise Blocked("studio.portal_login: chỉ tiến trình web của hub được gọi", data={"reason": "not_web"})
        cfg = self.cfg()
        if cfg["mode"] != "portal":
            return self._fail("not_portal")
        if not cfg["pubkey"] or not cfg["realm"] or not cfg["origin"] or not cfg["studio_id"]:
            return self._fail("not_configured")
        from ..web.public import public_hosts

        try:
            hosts = public_hosts(cfg["public_origin"]) if cfg["public_origin"] else set()
        except ValueError:
            hosts = set()
        if not host or host not in hosts:
            return self._fail("bad_host")
        try:
            key = H.load_public_key(cfg["pubkey"])
        except ValueError:
            return self._fail("not_configured")
        cache = self._cache()
        try:
            claims = H.verify(token, public_key=key, issuer=str(cfg["realm"]), audience=self.hub_id(), studio_id=str(cfg["studio_id"]),
                              replay=cache)
        except H.HandoffInvalid as e:
            return self._fail(e.reason)
        try:
            self.hub.store.state_set(JTI_KEY, cache.snapshot())  # jti đã tiêu sống qua khởi động lại
        except Exception:  # best-effort: jti đã tiêu trong RAM (chặn lặp trong tiến trình này); lỗi DB không chặn đăng nhập hợp lệ
            log.warning("không lưu được studio.portal_jti", exc_info=True)
        role = claims.role
        roster = self.roster()
        rseq = int(roster.get("seq") or 0)
        if rseq > 0 and rseq >= claims.roster_seq:  # sổ mới bằng/hơn token → tài khoản phải có trong sổ; token mới hơn sổ → tin token
            m = next((x for x in roster["members"] if x.get("account_id") == claims.sub), None)
            if m is None:
                return self._fail("not_member", account=claims.sub)
            role = H.min_role(role, str(m.get("role")))
        rv = self._revoked().get(claims.sub)
        if rv is not None and claims.iat <= rv:
            return self._fail("revoked", account=claims.sub)
        self._set_principal(claims.iss, claims.sub)
        out = {**claims.public(), "role": role, "token_role": claims.role}
        return out

    def _fail(self, reason: str, *, account: str | None = None) -> dict[str, Any]:
        log.info("đăng nhập qua cổng bị từ chối: %s", reason)
        raise Blocked("không vào được Studio: " + REASON_TEXT.get(reason, "token không hợp lệ hoặc đã hết hạn"),
                      data={"reason": reason, **({"account_id": account} if account and H.ACCOUNT_RE.fullmatch(account) else {})})

    @staticmethod
    def _set_principal(realm: str, account: str) -> None:
        """Dòng audit của lượt đăng nhập mang principal của người vừa vào (không phải `web:anon`)."""
        from .. import trace

        ctx = trace.current()
        if ctx is not None and H.REALM_RE.fullmatch(realm) and H.ACCOUNT_RE.fullmatch(account):
            ctx["principal"] = f"portal:{realm}:{account}"

    # ------------------------------------------------------------------ sổ thành viên
    def members_sync(self, p: dict[str, Any]) -> dict[str, Any]:
        require_machine_admin("studio.members_sync")
        seq = p.get("seq") if p.get("seq") is not None else p.get("roster_seq")  # admind gửi `roster_seq` (realm.members_push)
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
            raise HubError("seq phải là số nguyên dương")
        raw = p.get("members")
        if not isinstance(raw, list) or len(raw) > MEMBERS_MAX:
            raise HubError(f"members phải là danh sách ≤ {MEMBERS_MAX} mục")
        members: list[dict[str, str]] = []
        seen: set[str] = set()
        for m in raw:
            acc = m.get("account_id") if isinstance(m, dict) else None
            role = m.get("role") if isinstance(m, dict) else None
            if not isinstance(acc, str) or not H.ACCOUNT_RE.fullmatch(acc) or role not in H.ROLES or acc in seen:
                raise HubError("members: mỗi mục {account_id, role} hợp lệ, không trùng")
            seen.add(acc)
            members.append({"account_id": acc, "role": role})
        if members and not any(m["role"] == "owner" for m in members):
            raise HubError("members: Studio phải có ít nhất một Chủ Studio (owner)")
        with self.hub.store.tx():
            old = self.roster()
            if seq <= int(old.get("seq") or 0):
                raise Conflict(f"sổ thành viên cũ (seq {seq} ≤ {old.get('seq')}) — bỏ qua", data={"reason": "stale_seq", "current": old.get("seq")})
            self.hub.store.state_set(ROSTER_KEY, {"seq": seq, "members": members, "at": int(time.time())})
        before = {m.get("account_id"): m.get("role") for m in (old.get("members") or []) if isinstance(m, dict)}
        now_roles = {m["account_id"]: m["role"] for m in members}
        drop = sorted(a for a, r in before.items() if isinstance(a, str) and (a not in now_roles or H.ROLE_RANK.get(now_roles[a], -1) < H.ROLE_RANK.get(str(r), -1)))
        if drop:
            self._revoke(drop)
        gone = sorted(a for a in before if isinstance(a, str) and a not in now_roles)
        moved = self._after_removal(gone, members) if gone else 0
        return {"seq": seq, "members": len(members), "revoked": drop, "removed": gone, "schedules_moved": moved}

    def _after_removal(self, gone: list[str], members: list[dict[str, str]]) -> int:
        """Người rời/bị gỡ: gỡ ghép nối chat cá nhân + chuyển lịch họ tạo sang Chủ Studio (quyết định S5: lịch của người rời → chủ)."""
        from . import chat_links
        from .permissions import principal_for

        owner = next((m["account_id"] for m in members if m["role"] == "owner"), None)
        moved = 0
        for acc in gone:
            try:
                chat_links.unlink_everywhere(self.hub, acc)
            except Exception:  # best-effort: phiên đã thu hồi; liên kết chat còn sót chỉ mang vai trò viewer (không còn trong sổ)
                log.warning("không gỡ được ghép nối chat của %s", acc, exc_info=True)
            if owner:
                cur = self.hub.store.conn.execute("UPDATE schedules SET created_by=? WHERE created_by=?",
                                                  (principal_for(self.hub, owner), principal_for(self.hub, acc)))
                moved += int(cur.rowcount or 0)
        return moved

    # ------------------------------------------------------------------ người đang dùng web (S6)
    def me(self, p: dict[str, Any] | None = None) -> dict[str, Any]:
        """Vai trò của người đang gọi (phiên web qua cổng) + bảng khả năng cho template (chỉ UX — daemon mới chặn)."""
        from .permissions import active, current_actor, ui_caps
        from .roles import ROLE_VI

        cur = current_actor()
        c = self.cfg()
        if cur is None:
            return {"login_mode": c["mode"], "portal": False, "role": None, "caps": None}
        members_url = f"{str(c['origin']).rstrip('/')}/studios" if c.get("origin") else None
        from . import entitlements as E

        return {"login_mode": c["mode"], "portal": active(self.hub) or bool(cur), "account_id": cur.get("account"), "role": cur.get("role"),
                "role_vi": ROLE_VI.get(str(cur.get("role")), ""), "caps": ui_caps(cur.get("role")), "members_url": members_url,
                "entitlements": E.summary(self.hub, cur.get("account")) if active(self.hub) else None}

    def chat_pair_me(self, p: dict[str, Any]) -> dict[str, Any]:
        """Mã ghép nối Telegram/Slack CÁ NHÂN cho người đang đăng nhập web Studio (khả năng `chat`)."""
        from . import chat_links
        from .permissions import current_actor

        platform = str(p.get("platform") or "")
        if platform not in chat_links.PLATFORMS:
            raise HubError("platform phải là telegram | slack")
        cur = current_actor()
        if cur is None or not cur.get("account"):
            raise Blocked("chỉ người của Studio đăng nhập qua cổng mới tạo được mã ghép nối cá nhân", data={"reason": "not_portal"})
        r = chat_links.pairing(self.hub, platform).new_code(str(cur["account"]))
        bot = getattr(self.hub, platform, None)
        link = None
        if platform == "telegram" and bot is not None:
            try:
                username = (getattr(bot, "info", None) or {}).get("username")
            except Exception:  # best-effort: không có tên bot → người tự gõ /start <mã>
                username = None
            if username:
                link = f"https://t.me/{username}?start={r['code']}"
        how = (f"Gửi cho bot: /start {r['code']}" if platform == "telegram" else f"Nhắn riêng cho bot: ghepnoi {r['code']}")
        return {"platform": platform, "code": r["code"], "ttl_s": int(r["ttl_s"]), "deep_link": link, "how": how}

    def chat_unpair(self, p: dict[str, Any]) -> dict[str, Any]:
        from . import chat_links
        from .permissions import current_actor

        cur = current_actor()
        if cur is None or not cur.get("account"):
            raise Blocked("chỉ người của Studio đăng nhập qua cổng", data={"reason": "not_portal"})
        return {"removed": chat_links.unlink_everywhere(self.hub, str(cur["account"]))}

    # ------------------------------------------------------------------ entitlements (S2: chỉ lưu)
    def entitlements_sync(self, p: dict[str, Any]) -> dict[str, Any]:
        require_machine_admin("studio.entitlements_sync")
        seq = p.get("seq")
        ent = p.get("entitlements")
        if ent is None and ("studio" in p or "people" in p):  # admind gửi {realm, seq, studio, people} (realm.entitlements_push)
            ent = {"studio": p.get("studio") or {}, "people": p.get("people") or {}}
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
            raise HubError("seq phải là số nguyên dương")
        if not isinstance(ent, dict):
            raise HubError("entitlements phải là mapping")
        from . import entitlements as E

        ent = E.validate(ent)  # S6b: theo danh mục addon (khoá/phạm vi/kiểu) — sai → không ghi gì
        body = json.dumps({"v": 1, "seq": seq, "at": int(time.time()), "entitlements": ent}, ensure_ascii=False, sort_keys=True, indent=1)
        if len(body.encode("utf-8")) > ENTITLEMENTS_MAX_BYTES:
            raise HubError(f"entitlements quá lớn (> {ENTITLEMENTS_MAX_BYTES // 1024} KiB)")
        cur = self.entitlements() or {}
        if isinstance(cur.get("seq"), int) and seq <= cur["seq"]:
            raise Conflict(f"entitlements cũ (seq {seq} ≤ {cur['seq']}) — bỏ qua", data={"reason": "stale_seq", "current": cur["seq"]})
        self.write_entitlements(body)
        byok_removed = False
        if not ent["studio"].get("ai.byok"):  # gỡ/hết hạn addon ai.byok → khoá API của chủ Studio bị xoá ngay (không còn dùng được)
            try:
                byok_removed = bool(self.hub.secrets.delete(E.BYOK_SECRET))  # type: ignore[attr-defined]
            except Exception:  # best-effort: run vẫn không dùng khoá (RunSpec.byok chỉ khi addon bật)
                log.warning("không xoá được secret %s", E.BYOK_SECRET, exc_info=True)
        return {"seq": seq, "keys": len(ent["studio"]) + len(ent["people"]), "byok_removed": byok_removed}

    def write_entitlements(self, body: str) -> None:
        """Writer HỢP LỆ duy nhất của `policy/entitlements.json` — `guard/integrity.attach` bọc để chụp lại bản chuẩn sau khi ghi."""
        path = self.entitlements_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, path)

    # ------------------------------------------------------------------ thu hồi phiên
    def _revoked(self) -> dict[str, float]:
        d = self.hub.store.state_get(REVOKED_KEY, {})
        return {k: float(v) for k, v in d.items() if isinstance(k, str) and isinstance(v, (int, float))} if isinstance(d, dict) else {}

    def revoked_path(self) -> Path:
        return self.hub.paths.home / "auth" / REVOKED_FILE

    def _revoke(self, accounts: list[str]) -> dict[str, float]:
        now = round(time.time(), 3)  # mốc chính xác tới ms: phiên tạo trước mốc chết, phiên/ token sau mốc sống
        cur = {k: v for k, v in self._revoked().items() if v > now - REVOKE_KEEP_S}
        for a in accounts:
            cur[a] = now
        self.hub.store.state_set(REVOKED_KEY, cur)
        self._write_revoked(cur)
        return cur

    def _write_revoked(self, cur: dict[str, float]) -> None:
        path = self.revoked_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            log.debug("không chmod được thư mục auth", exc_info=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"v": 1, "revoked": cur}, f)
        os.replace(tmp, path)

    def sessions_revoke(self, p: dict[str, Any]) -> dict[str, Any]:
        require_machine_admin("studio.sessions_revoke")
        acc = p.get("account_id")
        if not isinstance(acc, str) or not H.ACCOUNT_RE.fullmatch(acc):
            raise HubError("account_id không hợp lệ")
        cur = self._revoke([acc])
        return {"account_id": acc, "revoked_at": cur[acc]}

    def sync_revoked_file(self) -> None:
        """Lúc daemon khởi động: dựng lại file cho web từ `hub_state` (file bị xoá/hỏng → không mất thu hồi)."""
        cur = self._revoked()
        if cur or self.revoked_path().exists():
            try:
                self._write_revoked(cur)
            except OSError:
                log.warning("không ghi được %s", REVOKED_FILE, exc_info=True)


def validate_setting(key: str, value: Any) -> None:
    """`config set web.login_mode|web.portal[.…]` — gọi từ `web/public.validate_setting`. Sai → ValueError."""
    if key == "web.login_mode":
        if value not in MODES:
            raise ValueError("web.login_mode phải là local | portal")
    elif key == "web.portal":
        if not isinstance(value, dict):
            raise ValueError("web.portal phải là mapping")
        for k, v in value.items():
            validate_setting(f"web.portal.{k}", v)
    elif key == "web.portal.pubkey":
        if value is not None:
            H.load_public_key(value)
    elif key == "web.portal.origin":
        if value is not None:
            from ..web.public import parse_public_origin

            if parse_public_origin(value) != str(value).rstrip("/").lower() or urlsplit(str(value)).port not in (None, 443):
                raise ValueError("web.portal.origin phải là https://<host> (không path, không cổng lạ), vd https://hub.example.com")
    elif key == "web.portal.realm":
        if value is not None and (not isinstance(value, str) or not H.REALM_RE.fullmatch(value)):
            raise ValueError("web.portal.realm phải là mã hệ 1..8 ký tự [a-z0-9_-], bắt đầu bằng chữ (vd tt, cc)")
    elif key == "web.portal.studio_id":
        from ..realm.ids import valid_studio_id

        if value is not None and not valid_studio_id(value):
            raise ValueError("web.portal.studio_id phải là Studio ID dạng st_<10 ký tự a-z2-7>")
    elif key == "web.portal.handoff_page":
        if not isinstance(value, bool):
            raise ValueError("web.portal.handoff_page phải là true | false")
    else:
        raise ValueError(f"khoá lạ {key} (web.portal.pubkey | origin | realm | studio_id | handoff_page)")


def check_merged(merged: dict[str, Any]) -> None:
    """Kiểm CHÉO trên cấu hình đã gộp (gọi ở `Config.set` cho khoá `web[.…]`): có cả `web.portal.studio_id` và `web.public_origin` thì
    nhãn đầu của host public PHẢI là `host_label(studio_id)` (`st_abc…` ↔ `st-abc…`) — hub không thể nhận token của Studio này trên
    địa chỉ của Studio khác. Chưa đặt một trong hai → không kiểm (thứ tự `config set` tuỳ ý). Sai → ValueError, không ghi."""
    web = merged.get("web") if isinstance(merged.get("web"), dict) else {}
    p = web.get("portal") if isinstance(web.get("portal"), dict) else {}
    sid, origin = p.get("studio_id"), web.get("public_origin")
    if not sid or not origin:
        return
    from ..realm.ids import host_label

    host = (urlsplit(str(origin)).hostname or "").lower()
    if host.split(".", 1)[0] != host_label(str(sid)):
        raise ValueError(f"web.public_origin ({origin}) không khớp web.portal.studio_id ({sid}) — địa chỉ Studio phải là "
                         f"https://{host_label(str(sid))}.<tên miền của hệ>")


def attach(hub: "Hub") -> StudioService:
    svc = StudioService(hub)
    hub.studio = svc  # type: ignore[attr-defined]
    return svc


__all__ = ["MODES", "StudioService", "attach", "check_merged", "portal_cfg", "require_machine_admin", "validate_setting"]
