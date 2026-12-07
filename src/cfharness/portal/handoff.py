"""Ký token handoff cổng → hub (plan §4) — đúng hợp đồng S2 (`docs/dev-notes/studio-s2.md`, `studio/handoff.verify` phía hub).

JWS compact `b64u(header).b64u(payload).b64u(chữ ký)`, Ed25519, header `{"alg":"EdDSA","typ":"cfh-handoff+jwt"}`.
Payload `{iss: <mã hệ>, aud: <hub_id 16 hex>, sid: <studio_id>, sub: <account_id>, name, email, role, roster_seq, jti, iat, exp}`,
`exp - iat ≤ 60`. `sid` BẮT BUỘC (plan-studio-id-routing PR4) — hub so với `web.portal.studio_id` của mình.
Khoá riêng CHỈ trong tiến trình portal (vault của hệ). Token không bao giờ vào URL/log/audit — chỉ trong thân form POST tự gửi.
`decode_unverified` chỉ cho test/chẩn đoán (KHÔNG kiểm chữ ký).
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import time
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

TYP = "cfh-handoff+jwt"
ALG = "EdDSA"
MAX_TTL_S = 60
ROLES = ("owner", "admin", "member", "viewer")
_HUB_ID = re.compile(r"[0-9a-f]{16}")
_STUDIO_ID = re.compile(r"st_[a-z2-7]{10}")


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def mint(key: Ed25519PrivateKey, *, iss: str, aud: str, sid: str, sub: str, role: str, name: str = "", email: str = "", roster_seq: int = 0,
         ttl_s: int = 45, now: float | None = None) -> str:
    if role not in ROLES:
        raise ValueError("vai trò không hợp lệ")
    if not _HUB_ID.fullmatch(aud or ""):
        raise ValueError("aud phải là hub_id 16 hex")
    if not isinstance(sid, str) or not _STUDIO_ID.fullmatch(sid):
        raise ValueError("sid phải là Studio ID st_<10 ký tự a-z2-7>")
    ttl = max(1, min(int(ttl_s), MAX_TTL_S))
    iat = int(time.time() if now is None else now)
    payload = {"iss": iss, "aud": aud, "sid": sid, "sub": sub, "name": (name or "")[:120], "email": (email or "")[:254], "role": role,
               "roster_seq": int(roster_seq), "jti": secrets.token_urlsafe(18), "iat": iat, "exp": iat + ttl}
    signing = b64u(json.dumps({"alg": ALG, "typ": TYP}, separators=(",", ":")).encode()) + "." + \
        b64u(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
    return signing + "." + b64u(key.sign(signing.encode("ascii")))


def decode_unverified(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    h, p, _ = token.split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
    return json.loads(base64.urlsafe_b64decode(pad(h))), json.loads(base64.urlsafe_b64decode(pad(p)))
