"""Token handoff portal → hub (plan-studio-portal §4) — hàm THUẦN + cache jti. Không I/O, không đọc cấu hình.

Định dạng: JWS compact `base64url(header).base64url(payload).base64url(chữ ký)`, Ed25519 (`alg=EdDSA`), `typ=cfh-handoff+jwt`.
Payload: `{iss: <realm>, aud: <hub_id>, sid: <studio_id>, sub: <account_id>, name, email, role, roster_seq, jti, iat, exp}` với
`exp - iat ≤ 60 s`. `sid` BẮT BUỘC (plan-studio-id-routing PR4): token chỉ dùng được ở đúng Studio có `web.portal.studio_id` = `sid` —
cùng `aud` + kiểm Host là ba lớp ràng token vào một Studio.
Khoá RIÊNG chỉ ở vault của hệ (portal); hub chỉ giữ khoá CÔNG KHAI (`web.portal.pubkey`, 32 byte thô base64url/base64).

`verify` kiểm theo thứ tự: dạng → header (alg/typ ghim cứng, không có `kid`/`jku`/`x5u` nào được dùng) → chữ ký → `iss` → `aud` → `sid` →
`iat`/`exp` (lệch đồng hồ ≤ 30 s) → trường bắt buộc + định dạng → `jti` một lần (`replay`). Lỗi → `HandoffInvalid(reason)` với
`reason` thuộc từ vựng cố định `REASONS` (log/audit chỉ ghi reason, KHÔNG BAO GIỜ ghi token).
Tự viết (cryptography) thay vì PyJWT: hub không phụ thuộc thư viện JWT, không có nhánh `alg=none`/HS256 nào để nhầm.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

TYP = "cfh-handoff+jwt"
ALG = "EdDSA"
MAX_TTL_S = 60
MAX_SKEW_S = 30
TOKEN_MAX = 4096
ROLES = ("owner", "admin", "member", "viewer")
ROLE_RANK = {"viewer": 0, "member": 1, "admin": 2, "owner": 3}
REALM_RE = re.compile(r"[a-z][a-z0-9_-]{0,7}")
ACCOUNT_RE = re.compile(r"[A-Za-z0-9_-]{3,40}")
HUB_ID_RE = re.compile(r"[0-9a-f]{16}")
STUDIO_ID_RE = re.compile(r"st_[a-z2-7]{10}")  # = realm/ids.STUDIO_ID_RE (hub không import realm ở đường kiểm token)
JTI_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")
NAME_MAX = 120
EMAIL_MAX = 254
REASONS = ("malformed", "bad_header", "bad_signature", "bad_issuer", "bad_audience", "bad_studio", "bad_claims", "ttl_too_long",
           "not_yet_valid", "expired", "missing_jti", "replayed")


class HandoffInvalid(ValueError):
    """Token bị từ chối. `reason` ∈ `REASONS` — chỉ ghi reason, không bao giờ ghi token."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason if reason in REASONS else "malformed"


@dataclass(frozen=True, slots=True)
class HandoffClaims:
    iss: str
    aud: str
    sid: str
    sub: str
    name: str
    email: str
    role: str
    roster_seq: int
    jti: str
    iat: int
    exp: int

    def public(self) -> dict[str, Any]:
        return {"realm": self.iss, "studio_id": self.sid, "account_id": self.sub, "name": self.name, "email": self.email, "role": self.role,
                "roster_seq": self.roster_seq, "iat": self.iat, "exp": self.exp}


# ============================================================================ base64url + khoá
def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def unb64u(s: str) -> bytes:
    if not isinstance(s, str) or not re.fullmatch(r"[A-Za-z0-9_-]*", s):
        raise ValueError("base64url không hợp lệ")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def public_key_b64(key: Ed25519PublicKey | Ed25519PrivateKey) -> str:
    pub = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    return b64u(pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def load_public_key(value: Any) -> Ed25519PublicKey:
    """Khoá công khai Ed25519 = 32 byte thô, base64url (không đệm) hoặc base64 chuẩn. Sai → ValueError."""
    if not isinstance(value, str) or not 40 <= len(value.strip()) <= 64:
        raise ValueError("web.portal.pubkey phải là khoá công khai Ed25519 32 byte (base64url)")
    s = value.strip()
    try:
        raw = unb64u(s.replace("+", "-").replace("/", "_").rstrip("="))
    except (ValueError, binascii.Error):
        raise ValueError("web.portal.pubkey phải là khoá công khai Ed25519 32 byte (base64url)") from None
    if len(raw) != 32:
        raise ValueError("web.portal.pubkey phải đúng 32 byte")
    return Ed25519PublicKey.from_public_bytes(raw)


def _one_line(v: Any, n: int) -> str | None:
    if not isinstance(v, str) or len(v) > n:
        return None
    if any(ord(c) < 32 or 0x7F <= ord(c) < 0xA0 or 0x202A <= ord(c) <= 0x202E or 0x2066 <= ord(c) <= 0x2069
           or c in "​‌‍⁠﻿" for c in v):
        return None
    return v


# ============================================================================ ký (portal — và test)
def mint(private_key: Ed25519PrivateKey, *, iss: str, aud: str, sid: str, sub: str, role: str, name: str = "", email: str = "", roster_seq: int = 0,
         ttl_s: int = 30, now: float | None = None, jti: str | None = None, header: dict[str, Any] | None = None,
         extra: dict[str, Any] | None = None) -> str:
    """Ký token handoff. THUẦN trừ `jti` ngẫu nhiên khi không truyền. `header`/`extra` chỉ để test ca đỏ (không kiểm)."""
    iat = int(time.time() if now is None else now)
    payload: dict[str, Any] = {"iss": iss, "aud": aud, "sid": sid, "sub": sub, "name": name, "email": email, "role": role, "roster_seq": roster_seq,
                               "jti": secrets.token_urlsafe(18) if jti is None else jti, "iat": iat, "exp": iat + int(ttl_s)}
    if extra:
        payload.update(extra)
        payload = {k: v for k, v in payload.items() if v is not ...}
    hdr = header if header is not None else {"alg": ALG, "typ": TYP}
    signing = (b64u(json.dumps(hdr, separators=(",", ":")).encode()) + "." + b64u(json.dumps(payload, separators=(",", ":")).encode()))
    return signing + "." + b64u(private_key.sign(signing.encode("ascii")))


# ============================================================================ kiểm (hub)
def verify(token: Any, *, public_key: Ed25519PublicKey, issuer: str, audience: str, studio_id: str, now: float | None = None,
           skew_s: int = MAX_SKEW_S, replay: "JtiCache | None" = None) -> HandoffClaims:
    """Kiểm token handoff. Ném `HandoffInvalid(reason)`. `studio_id` = `web.portal.studio_id` của hub (bắt buộc — rỗng/sai dạng → mọi
    token bị từ chối `bad_studio`). `replay=None` CHỈ cho test thuần — đường đăng nhập luôn truyền cache."""
    if not isinstance(token, str) or not 0 < len(token) <= TOKEN_MAX or token.count(".") != 2:
        raise HandoffInvalid("malformed")
    skew = max(0, min(int(skew_s), MAX_SKEW_S))
    t = time.time() if now is None else float(now)
    h64, p64, s64 = token.split(".")
    try:
        header = json.loads(unb64u(h64))
        sig = unb64u(s64)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise HandoffInvalid("malformed") from None
    if not isinstance(header, dict) or header.get("alg") != ALG or header.get("typ") != TYP or set(header) - {"alg", "typ", "kid"}:
        raise HandoffInvalid("bad_header")
    try:
        public_key.verify(sig, (h64 + "." + p64).encode("ascii"))
    except (InvalidSignature, ValueError):
        raise HandoffInvalid("bad_signature") from None
    try:
        claims = json.loads(unb64u(p64))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise HandoffInvalid("malformed") from None
    if not isinstance(claims, dict):
        raise HandoffInvalid("malformed")
    if not isinstance(claims.get("iss"), str) or claims["iss"] != issuer:
        raise HandoffInvalid("bad_issuer")
    if not isinstance(claims.get("aud"), str) or claims["aud"] != audience:  # đúng MỘT chuỗi, không nhận danh sách
        raise HandoffInvalid("bad_audience")
    sid = claims.get("sid")  # đúng MỘT chuỗi, bằng hệt Studio ID của hub (thiếu → từ chối: token cũ không có sid không còn dùng được)
    if not isinstance(studio_id, str) or not STUDIO_ID_RE.fullmatch(studio_id) or not isinstance(sid, str) or sid != studio_id:
        raise HandoffInvalid("bad_studio")
    iat, exp = claims.get("iat"), claims.get("exp")
    if not all(isinstance(x, int) and not isinstance(x, bool) for x in (iat, exp)):
        raise HandoffInvalid("bad_claims")
    if exp <= iat or exp - iat > MAX_TTL_S:
        raise HandoffInvalid("ttl_too_long")
    if iat > t + skew:
        raise HandoffInvalid("not_yet_valid")
    if exp + skew <= t:
        raise HandoffInvalid("expired")
    jti = claims.get("jti")
    if jti is None or jti == "":
        raise HandoffInvalid("missing_jti")
    sub, role, seq = claims.get("sub"), claims.get("role"), claims.get("roster_seq", 0)
    name = _one_line(claims.get("name") or "", NAME_MAX)
    email = _one_line(claims.get("email") or "", EMAIL_MAX)
    if (not isinstance(jti, str) or not JTI_RE.fullmatch(jti) or not isinstance(sub, str) or not ACCOUNT_RE.fullmatch(sub)
            or role not in ROLES or not isinstance(seq, int) or isinstance(seq, bool) or not 0 <= seq < 2**53
            or name is None or email is None or (email and ("@" not in email or len(email) < 3))):
        raise HandoffInvalid("bad_claims")
    if replay is not None and not replay.check_and_add(jti, exp + skew, now=t):
        raise HandoffInvalid("replayed")
    return HandoffClaims(iss=issuer, aud=audience, sid=studio_id, sub=sub, name=name, email=email, role=role, roster_seq=seq, jti=jti, iat=iat, exp=exp)


class JtiCache:
    """jti đã dùng → hạn (epoch). RAM + bản chụp để daemon lưu vào `hub_state` (sống qua khởi động lại). Đầy sau khi dọn → từ chối
    (fail-closed). Mục hết hạn được dọn — token hết hạn đã bị `verify` loại trước khi tới đây nên không cần giữ jti của nó."""

    def __init__(self, max_entries: int = 20_000) -> None:
        self._seen: dict[str, int] = {}
        self._max = max_entries
        self._lock = threading.Lock()

    def load(self, data: Any, *, now: float | None = None) -> None:
        t = time.time() if now is None else now
        with self._lock:
            if isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(k, str) and JTI_RE.fullmatch(k) and isinstance(v, int) and not isinstance(v, bool) and v > t:
                        self._seen[k] = v

    def prune(self, now: float | None = None) -> None:
        t = time.time() if now is None else now
        self._seen = {k: v for k, v in self._seen.items() if v > t}

    def check_and_add(self, jti: str, until: int, *, now: float | None = None) -> bool:
        t = time.time() if now is None else now
        with self._lock:
            self.prune(t)
            if jti in self._seen or len(self._seen) >= self._max:
                return False
            self._seen[jti] = int(until)
            return True

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._seen)

    def __len__(self) -> int:
        return len(self._seen)


def min_role(a: str, b: str) -> str:
    """Vai trò thấp hơn (sổ thành viên thắng vai trò trong token nếu thấp hơn — plan §6.3)."""
    return a if ROLE_RANK.get(a, -1) <= ROLE_RANK.get(b, -1) else b


__all__ = ["ACCOUNT_RE", "HandoffClaims", "HandoffInvalid", "JtiCache", "MAX_SKEW_S", "MAX_TTL_S", "REALM_RE", "REASONS", "ROLES",
           "ROLE_RANK", "STUDIO_ID_RE", "load_public_key", "min_role", "mint", "public_key_b64", "verify"]
