"""Mảnh an toàn THUẦN của cổng đăng nhập (plan-studio-portal §2.2, §3.2) — port `yourharness/cloud/controlplane/security.py`.

Băm mật khẩu scrypt, quy tắc mật khẩu, token + băm, chuẩn hoá email, CSRF HMAC, kiểm đường dẫn chuyển hướng, slug Studio gợi ý.
Không I/O (trừ đồng hồ truyền vào). Không bao giờ ghi mật khẩu/token ra log/audit — chỉ băm.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import unicodedata
from typing import Any

# ------------------------------------------------------------------------------------------------------------- mật khẩu
SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
PASSWORD_MIN = 12          # 03-first-password-change: "Ít nhất 12 ký tự"
PASSWORD_MAX = 256
TEMP_PASSWORD_LEN = 16
_MAXMEM = 256 * 1024 * 1024
# danh sách ngắn mật khẩu hay bị đoán (so sau khi gấp chữ thường, bỏ số cuối) — chặn những cái phổ biến nhất; không thay được độ dài
COMMON = frozenset({
    "password", "matkhau", "123456789012", "qwertyuiop", "abc123456789", "iloveyou", "admin", "administrator", "welcome", "letmein",
    "trustno1", "passw0rd", "p@ssw0rd", "matkhau123", "qwerty", "1q2w3e4r5t6y", "zaq12wsxcde3", "abcdefghijkl", "aaaaaaaaaaaa",
    "hanoi", "vietnam", "saigon", "trungtam", "cchc",
})


def hash_password(pw: str, *, n: int = SCRYPT_N, r: int = SCRYPT_R, p: int = SCRYPT_P) -> str:
    """`scrypt$n$r$p$salt_hex$hash_hex` (stdlib `hashlib.scrypt`, salt 16 byte ngẫu nhiên)."""
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=_MAXMEM, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${h.hex()}"


def check_password(pw: Any, stored: str | None) -> bool:
    """So hằng thời gian. Chuỗi lưu hỏng/khác thuật toán/mật khẩu không phải chuỗi → False (không ném)."""
    if not isinstance(pw, str) or len(pw) > PASSWORD_MAX:
        return False
    try:
        algo, n, r, p, salt, h = str(stored or "").split("$")
        if algo != "scrypt" or int(n) > 2**20 or int(r) > 32 or int(p) > 16:
            return False
        got = hashlib.scrypt(pw.encode("utf-8"), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), maxmem=_MAXMEM,
                             dklen=len(bytes.fromhex(h)))
        return hmac.compare_digest(got, bytes.fromhex(h))
    except (ValueError, TypeError):
        return False


# băm giả để tài khoản không tồn tại tốn cùng thời gian (không dò được tên đăng nhập qua độ trễ)
DUMMY_HASH = "scrypt$32768$8$1$" + "00" * 16 + "$" + "00" * 32


def password_rules(pw: Any, *, username: str | None = None, old_ok: bool = True) -> dict[str, bool]:
    """Từng điều kiện (`.p-pwrules`): len, not_old, no_username, not_common."""
    s = pw if isinstance(pw, str) else ""
    low = s.lower()
    core = re.sub(r"[\d\W_]+$", "", low)
    u = (username or "").lower().split("@", 1)[0]
    return {"len": PASSWORD_MIN <= len(s) <= PASSWORD_MAX, "not_old": bool(old_ok),
            "no_username": not (len(u) >= 3 and u in low), "not_common": low not in COMMON and core not in COMMON and len(set(s)) > 3}


def password_problem(pw: Any, *, username: str | None = None, old_ok: bool = True) -> str | None:
    """Lý do mật khẩu không dùng được (tiếng Việt) hoặc None."""
    r = password_rules(pw, username=username, old_ok=old_ok)
    if not r["len"]:
        return f"Mật khẩu cần {PASSWORD_MIN}–{PASSWORD_MAX} ký tự."
    if not r["not_old"]:
        return "Mật khẩu mới phải khác mật khẩu tạm/cũ."
    if not r["no_username"]:
        return "Mật khẩu không được chứa tên đăng nhập."
    if not r["not_common"]:
        return "Mật khẩu này nằm trong danh sách hay bị đoán. Chọn cụm khác dài hơn."
    return None


def temp_password() -> str:
    """Mật khẩu tạm (quản trị cấp/đặt lại) — chữ dễ đọc, không ký tự dễ nhầm."""
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(TEMP_PASSWORD_LEN))
        if password_problem(pw) is None:
            return pw


# ------------------------------------------------------------------------------------------------------------- token
def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")


def plausible_token(value: Any) -> bool:
    return isinstance(value, str) and _TOKEN_RE.fullmatch(value) is not None


def session_ref(token: str) -> str:
    """`sess_<8 hex>` — mã đối chiếu phiên cho audit, không đảo ngược được."""
    return "sess_" + sha256_hex(token)[:8]


# ------------------------------------------------------------------------------------------------------------- email / tên đăng nhập
_EMAIL_RE = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                       r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+")
USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,38}[a-z0-9]")


def normalize_email(value: Any) -> str | None:
    """Email chữ thường đã bỏ khoảng trắng, hoặc None nếu không hợp lệ (ASCII, ≤ 254 ký tự, không ký tự điều khiển)."""
    if not isinstance(value, str):
        return None
    e = value.strip().lower()
    if len(e) > 254 or not _EMAIL_RE.fullmatch(e):
        return None
    return e


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].lower()


def normalize_username(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    u = value.strip().lower()
    return u if USERNAME_RE.fullmatch(u) and ".." not in u else None


_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩﻿]")


def clean_name(value: Any, n: int = 120) -> str:
    """Tên người/Studio: một dòng, bỏ ký tự điều khiển/bidi/vô hình, gộp khoảng trắng."""
    if not isinstance(value, str):
        return ""
    return " ".join(_CTRL.sub("", value).split())[:n]


# ------------------------------------------------------------------------------------------------------------- CSRF
def csrf_token(key: bytes, binding: str) -> str:
    """Token CSRF = HMAC(khoá server, gắn với phiên hoặc cookie tiền phiên). Không lưu trạng thái."""
    return hmac.new(key, b"csrf:" + binding.encode("utf-8"), hashlib.sha256).hexdigest()


def csrf_ok(key: bytes, binding: str, given: Any) -> bool:
    return isinstance(given, str) and bool(binding) and hmac.compare_digest(csrf_token(key, binding), given)


# ------------------------------------------------------------------------------------------------------------- chuyển hướng
_NEXT_RE = re.compile(r"/[A-Za-z0-9/_\-.~%?=&+,:@]{0,511}")


def safe_next(value: Any, default: str | None = "/start") -> str | None:
    """Đường dẫn TƯƠNG ĐỐI cùng host (chống open redirect): `/…`, không `//`, không `\\`, không `/\\`, ≤ 512. Sai → default."""
    if not isinstance(value, str) or not _NEXT_RE.fullmatch(value) or value.startswith("//") or "/../" in value or "\\" in value:
        return default
    return value


# ------------------------------------------------------------------------------------------------------------- slug Studio
def slug_from_name(name: str, max_len: int = 30) -> str:
    """"Phòng Kế hoạch" → `phong-ke-hoach` (bỏ dấu, chữ thường, a-z0-9 nối bằng `-`)."""
    s = unicodedata.normalize("NFKD", (name or "").replace("đ", "d").replace("Đ", "D"))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    s = re.sub(r"-{2,}", "-", s)[:max_len].strip("-")
    return s


def slug_problem(slug: Any, reserved: set[str] | frozenset[str]) -> str | None:
    """Mã lỗi: empty | short | long | chars | dash | reserved (chữ ở template)."""
    from ..realm import ids

    if not isinstance(slug, str) or not slug:
        return "empty"
    if len(slug) < 3:
        return "short"
    if len(slug) > 40:
        return "long"
    if not re.fullmatch(r"[a-z0-9-]+", slug):
        return "chars"
    if slug.startswith("-") or slug.endswith("-") or "--" in slug:
        return "dash"
    if not ids.valid_slug(slug):
        return "chars"
    if slug in reserved:
        return "reserved"
    return None
