"""Định danh của hệ: Studio ID, tài khoản, user macOS sinh từ Studio ID (plan-studio-portal §5.5, Q7).

- Studio ID = `st_` + 10 ký tự base32 thường (`a-z2-7`, 50 bit ngẫu nhiên) — mọi nơi (portal, SAC, log, audit) định danh bằng ID này.
- User macOS = `<os_user_prefix>` + 10 ký tự của ID (vd `s7k2m9x4qa`) — chi tiết nội bộ, người không nhìn thấy.
- Nhãn host của Studio = `st-` + 10 ký tự của ID (`_` không hợp lệ trong hostname/chứng chỉ) — ánh xạ HAI CHIỀU, không trạng thái
  (`host_label` ↔ `studio_id_of_label`); origin của Studio = `https://<nhãn>.<hậu tố>` (`studio_origin`, plan-studio-id-routing).
  Không còn slug: Studio chỉ có ID (khoá) + tên hiển thị (không unique).
"""

from __future__ import annotations

import re
import secrets

B32 = "abcdefghijklmnopqrstuvwxyz234567"
STUDIO_ID_RE = re.compile(r"^st_[a-z2-7]{10}$")
STUDIO_ID_PATTERN = STUDIO_ID_RE.pattern
ACCOUNT_ID_RE = re.compile(r"^acc_[a-z2-7]{16}$")
HOST_LABEL_RE = re.compile(r"^st-[a-z2-7]{10}$")
SUFFIX_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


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


def valid_studio_id(v: object) -> bool:
    return isinstance(v, str) and bool(STUDIO_ID_RE.fullmatch(v))  # fullmatch: `$` của re khớp trước "\n" cuối


def host_label(studio_id: str) -> str:
    """`st_k7m2q9x4ab` → `st-k7m2q9x4ab` (nhãn DNS của origin Studio)."""
    if not valid_studio_id(studio_id):
        raise ValueError(f"Studio ID không hợp lệ: {studio_id!r}")
    return "st-" + studio_id[3:]


def studio_id_of_label(label: object) -> str | None:
    """Chiều ngược của `host_label` — khớp CHÍNH XÁC `^st-[a-z2-7]{10}$` (chỉ chữ thường); sai dạng → None."""
    if not isinstance(label, str) or not HOST_LABEL_RE.fullmatch(label):
        return None
    return "st_" + label[3:]


def studio_origin(studio_id: str, suffix: str) -> str:
    """Origin của Studio: `https://st-<10 base32>.<suffix>` (suffix = `studio_suffix` của hệ; hiện = zone)."""
    sfx = (suffix or "").strip().lower().rstrip(".")
    if not SUFFIX_RE.match(sfx):
        raise ValueError(f"hậu tố tên miền Studio không hợp lệ: {suffix!r}")
    return f"https://{host_label(studio_id)}.{sfx}"
