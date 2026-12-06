"""Định danh của hệ: Studio ID, tài khoản, user macOS sinh từ Studio ID (plan-studio-portal §5.5, Q7).

- Studio ID = `st_` + 10 ký tự base32 thường (`a-z2-7`, 50 bit ngẫu nhiên) — mọi nơi (portal, SAC, log, audit) định danh bằng ID này.
- User macOS = `<os_user_prefix>` + 10 ký tự của ID (vd `s7k2m9x4qa`) — chi tiết nội bộ, người không nhìn thấy.
"""

from __future__ import annotations

import re
import secrets

B32 = "abcdefghijklmnopqrstuvwxyz234567"
STUDIO_ID_RE = re.compile(r"^st_[a-z2-7]{10}$")
STUDIO_ID_PATTERN = STUDIO_ID_RE.pattern
ACCOUNT_ID_RE = re.compile(r"^acc_[a-z2-7]{16}$")
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,38}[a-z0-9])$")


def _b32(n: int) -> str:
    return "".join(secrets.choice(B32) for _ in range(n))


def new_studio_id() -> str:
    return "st_" + _b32(10)


def new_account_id() -> str:
    return "acc_" + _b32(16)


def new_id(prefix: str, n: int = 16) -> str:
    return f"{prefix}_" + _b32(n)


def os_user_for(studio_id: str, prefix: str = "s") -> str:
    if not STUDIO_ID_RE.match(studio_id or ""):
        raise ValueError(f"Studio ID không hợp lệ: {studio_id!r}")
    if not re.match(r"^[a-z]{1,3}$", prefix or ""):
        raise ValueError("os_user_prefix không hợp lệ")
    return prefix + studio_id[3:]


def valid_slug(slug: str) -> bool:
    """Slug Studio (nhãn DNS dưới zone): 3–40 ký tự a-z0-9-, không đầu/cuối bằng `-`, không `--` (punycode)."""
    return bool(SLUG_RE.match(slug or "")) and "--" not in slug
