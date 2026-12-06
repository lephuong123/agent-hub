"""Telegram/Slack ở Studio qua cổng: ghép nối CÁ NHÂN gắn người trên nền tảng chat với MỘT `account_id` (plan-studio-portal §6.3, S6;
port `yourharness/cloud/cell/chat_links.py`).

Ở `login_mode=local`, người trong allowlist của bot = chủ máy (toàn quyền) — giữ nguyên. Ở `login_mode=portal`:

- Người ĐÃ đăng nhập web Studio tạo mã cá nhân (RPC `studio.chat_pair_me {platform}`, khả năng `chat`) → mã một lần `U` + 10 hex HOA,
  sống `PAIR_TTL_S`, gắn `account_id` của người tạo. Gửi mã cho bot (`/start <mã>` ở Telegram, `ghepnoi <mã>` ở Slack, chat riêng) →
  người gửi trên nền tảng được gắn với tài khoản đó (`hub_state <platform>.portal_links`) + chat riêng vào allowlist của bot.
- Mọi lệnh/nút từ chat → daemon tra liên kết (`identity`): chưa gắn → `viewer`; đã gắn → vai trò trong sổ thành viên → cùng cổng như web
  (`studio/permissions.py`). Chat do quản trị thêm tay (không qua mã cá nhân) = `viewer`.
- Đoán sai mã bị đếm: 5 lần / người gửi hoặc 50 lần / toàn bot trong 15 phút → khoá ghép nối cá nhân tới hết cửa sổ.
- Người bị gỡ khỏi Studio → liên kết của họ bị xoá (`unlink_account`, gọi từ `members_sync`).
"""

from __future__ import annotations

import logging
import secrets
import time
from typing import Any

from . import handoff as H

log = logging.getLogger("cfharness.studio")

PAIR_TTL_S = 600.0
MAX_CODES = 200
MAX_LINKS = 2000
FAIL_WINDOW_S = 900.0
MAX_FAILS_PER_SENDER = 5
MAX_FAILS_GLOBAL = 50
CODE_PREFIX = "U"
PLATFORMS = ("telegram", "slack")


def links_key(platform: str) -> str:
    return f"{platform}.portal_links"


def looks_personal(code: str) -> bool:
    c = str(code or "").strip().upper()
    return len(c) == 11 and c.startswith(CODE_PREFIX) and all(ch in "0123456789ABCDEF" for ch in c[1:])


class PersonalPairing:
    """Mã ghép nối cá nhân (RAM, một lần) + liên kết đã gắn (hub_state). Một đối tượng cho mỗi nền tảng (`pairing(hub, platform)`)."""

    def __init__(self, hub: Any, platform: str) -> None:
        if platform not in PLATFORMS:
            raise ValueError("platform phải là telegram | slack")
        self.hub = hub
        self.platform = platform
        self.codes: dict[str, dict[str, Any]] = {}
        self._fails: list[tuple[float, str | None]] = []

    def new_code(self, account: str, *, now: float | None = None) -> dict[str, Any]:
        if not isinstance(account, str) or not H.ACCOUNT_RE.fullmatch(account):
            raise ValueError("thiếu danh tính Studio")
        now = time.time() if now is None else now
        self.codes = {c: v for c, v in self.codes.items() if v["exp"] > now and v["account"] != account}  # mỗi người một mã sống
        if len(self.codes) >= MAX_CODES:
            self.codes.pop(min(self.codes, key=lambda c: self.codes[c]["exp"]))
        code = CODE_PREFIX + secrets.token_hex(5).upper()
        self.codes[code] = {"account": account, "exp": now + PAIR_TTL_S}
        return {"code": code, "ttl_s": PAIR_TTL_S}

    def locked_out(self, by: str | None, *, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        self._fails = [(t, b) for t, b in self._fails if now - t < FAIL_WINDOW_S]
        if len(self._fails) >= MAX_FAILS_GLOBAL:
            return True
        return by is not None and sum(1 for _, b in self._fails if b == by) >= MAX_FAILS_PER_SENDER

    def take(self, code: str, *, by: str | None = None, now: float | None = None) -> dict[str, Any] | None:
        """Tiêu mã (một lần), so khớp hằng thời gian. Đoán sai bị đếm; quá trần → từ chối mọi mã (kể cả đúng) tới hết cửa sổ."""
        now = time.time() if now is None else now
        by_s = str(by) if by is not None else None
        if self.locked_out(by_s, now=now):
            log.warning("studio: ghép nối chat cá nhân bị khoá tạm vì đoán sai nhiều", extra={"event": "studio.pair_locked"})
            return None
        code = str(code or "").strip().upper()
        hit = None
        for c in list(self.codes):
            if secrets.compare_digest(c, code):
                hit = c
        if hit is None or self.codes[hit]["exp"] <= now:
            self._fails.append((now, by_s))
            if hit is not None:
                self.codes.pop(hit, None)
            return None
        return self.codes.pop(hit)

    # ------------------------------------------------------------------ liên kết
    def links(self) -> dict[str, dict[str, Any]]:
        try:
            raw = self.hub.store.state_get(links_key(self.platform), {}) or {}
        except Exception:  # fail-closed: không đọc được → không ai được gắn (mọi chat = viewer)
            log.warning("không đọc được liên kết chat Studio", exc_info=True)
            return {}
        return {str(k): v for k, v in raw.items() if isinstance(v, dict) and H.ACCOUNT_RE.fullmatch(str(v.get("account") or ""))}

    def link(self, platform_user: str, account: str, chat_id: str) -> None:
        cur = self.links()
        cur[str(platform_user)] = {"account": account, "chat_id": str(chat_id), "at": time.time()}
        if len(cur) > MAX_LINKS:
            for k, _ in sorted(cur.items(), key=lambda kv: float(kv[1].get("at") or 0))[: len(cur) - MAX_LINKS]:
                cur.pop(k, None)
        self.hub.store.state_set(links_key(self.platform), cur)

    def unlink_account(self, account: str) -> list[dict[str, Any]]:
        """Xoá mọi liên kết của `account`; trả các liên kết đã xoá (để gỡ chat khỏi allowlist)."""
        cur = self.links()
        gone = [dict(v, platform_user=k) for k, v in cur.items() if v.get("account") == account]
        if gone:
            self.hub.store.state_set(links_key(self.platform), {k: v for k, v in cur.items() if v.get("account") != account})
        return gone

    def account_of(self, platform_user: str | None) -> str | None:
        if not platform_user:
            return None
        rec = self.links().get(str(platform_user))
        return str(rec["account"]) if rec else None

    def accounts_in_chat(self, chat_id: Any) -> set[str]:
        return {str(v.get("account")) for v in self.links().values() if str(v.get("chat_id")) == str(chat_id)}


def pairing(hub: Any, platform: str) -> PersonalPairing:
    reg = getattr(hub, "_studio_pairings", None)
    if reg is None:
        reg = {}
        hub._studio_pairings = reg
    p = reg.get(platform)
    if p is None:
        p = reg[platform] = PersonalPairing(hub, platform)
    return p


def identity(hub: Any, platform: str, platform_user: str | None) -> tuple[str | None, str]:
    """(account_id | None, vai trò hiệu lực) của người gửi/bấm trên chat. Chưa gắn / không còn trong sổ → `viewer`."""
    from .permissions import roster_role

    acc = pairing(hub, platform).account_of(platform_user)
    if acc is None:
        return None, "viewer"
    return acc, roster_role(hub, acc) or "viewer"


def unlink_everywhere(hub: Any, account: str) -> int:
    """Người bị gỡ khỏi Studio: xoá liên kết ở mọi nền tảng + gỡ chat riêng của họ khỏi allowlist của bot."""
    n = 0
    for platform in PLATFORMS:
        gone = pairing(hub, platform).unlink_account(account)
        n += len(gone)
        if not gone:
            continue
        try:
            cur = [str(x) for x in (hub.config.get(f"notify.{platform}.allowed_chat_ids") or [])]
            drop = {str(g.get("chat_id")) for g in gone}
            keep = [c for c in cur if c not in drop]
            if keep != cur:
                hub.config.set(f"notify.{platform}.allowed_chat_ids", keep)
            if platform == "slack":
                users = [str(x) for x in (hub.config.get("notify.slack.allowed_user_ids") or [])]
                dropu = {str(g.get("platform_user")) for g in gone}
                if any(u in dropu for u in users):
                    hub.config.set("notify.slack.allowed_user_ids", [u for u in users if u not in dropu])
        except Exception:  # fail-closed: liên kết đã xoá → chat đó chỉ còn vai trò viewer dù còn trong allowlist
            log.warning("không gỡ được chat khỏi allowlist %s", platform, exc_info=True)
    return n


__all__ = ["CODE_PREFIX", "PAIR_TTL_S", "PLATFORMS", "PersonalPairing", "identity", "links_key", "looks_personal", "pairing",
           "unlink_everywhere"]
