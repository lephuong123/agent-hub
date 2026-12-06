"""Google OIDC (authorization code + PKCE S256 + state + nonce) — port `yourharness/cloud/controlplane/oidc.py` (plan §3.1).

- State: 32 byte ngẫu nhiên; `oidc_states` của portal.db giữ sha256(state) + nonce + code_verifier + next (≤ `STATE_TTL_S`, dùng MỘT lần —
  tiêu = xoá dòng); trình duyệt giữ state trong cookie host-only `__Host-cfh_<hệ>_oidc` → callback phải có `state` query == cookie
  (chống login CSRF) VÀ tiêu được dòng DB.
- `id_token`: CHỈ `RS256` (header kiểm trước; không có nhánh HS256/none), `kid` phải có trong JWKS (tải lại khi gặp kid lạ ≤ 1 lần/phút,
  cache 1 giờ), `iss` ∈ Google, `aud` == client_id (một chuỗi), `azp` (nếu có) == client_id, `exp`/`iat` bắt buộc, `nonce` khớp (hằng
  thời gian), `email_verified is True`. Chữ ký kiểm bằng `cryptography` (không phụ thuộc thư viện JWT).
- client secret ở vault của hệ (`google.client_secret`) — không bao giờ log/lưu DB. HTTP thay được (`http=`) → test dùng IdP GIẢ.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import time
from typing import Any, Callable
from urllib.parse import urlencode

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .http import HttpError, HttpFn, urllib_http
from .security import new_token, plausible_token, sha256_hex

AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
JWKS_URI = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
STATE_TTL_S = 600
JWKS_TTL_S = 3600
JWKS_REFRESH_MIN_S = 60
LEEWAY_S = 60
REASONS = ("state", "exchange", "token", "config", "unverified")


class OidcError(Exception):
    """`reason` ∈ `REASONS` (log/audit chỉ ghi reason)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason if reason in REASONS else "token"


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def _unb64(s: Any) -> bytes:
    if not isinstance(s, str):
        raise ValueError("không phải chuỗi")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def rsa_from_jwk(k: dict[str, Any]) -> rsa.RSAPublicKey | None:
    try:
        if k.get("kty") != "RSA" or k.get("alg", "RS256") != "RS256" or k.get("use", "sig") != "sig":
            return None
        n = int.from_bytes(_unb64(k["n"]), "big")
        e = int.from_bytes(_unb64(k["e"]), "big")
        if n.bit_length() < 2048:
            return None
        return rsa.RSAPublicNumbers(e, n).public_key()
    except (KeyError, ValueError, TypeError, binascii.Error):
        return None


class GoogleOidc:
    def __init__(self, *, client_id: Callable[[], str | None], client_secret: Callable[[], str | None], redirect_uri: str,
                 states: Any, http: HttpFn | None = None, clock: Callable[[], float] = time.time,
                 auth_endpoint: str = AUTH_ENDPOINT, token_endpoint: str = TOKEN_ENDPOINT, jwks_uri: str = JWKS_URI) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.states = states  # PortalStore (bảng oidc_states)
        self.http = http or urllib_http
        self.clock = clock
        self.auth_endpoint, self.token_endpoint, self.jwks_uri = auth_endpoint, token_endpoint, jwks_uri
        self._jwks: dict[str, rsa.RSAPublicKey] = {}
        self._jwks_at = -1e18

    def enabled(self) -> bool:
        return bool(self.client_id()) and bool(self.client_secret())

    # ------------------------------------------------------------------ bắt đầu
    def begin(self, *, next_path: str) -> tuple[str, str]:
        """→ (URL sang Google, state để đặt cookie)."""
        cid = self.client_id()
        if not cid or not self.client_secret():
            raise OidcError("config")
        state, nonce, verifier = new_token(32), new_token(24), new_token(48)
        now = float(self.clock())
        with self.states.tx() as c:
            c.execute("DELETE FROM oidc_states WHERE exp < ?", (now,))
            c.execute("INSERT INTO oidc_states(state_hash, verifier, nonce, next, exp, created_at) VALUES (?,?,?,?,?,?)",
                      (sha256_hex(state), verifier, nonce, next_path[:512], now + STATE_TTL_S, now))
        q = {"client_id": cid, "redirect_uri": self.redirect_uri, "response_type": "code", "scope": "openid email profile",
             "state": state, "nonce": nonce, "code_challenge": pkce_challenge(verifier), "code_challenge_method": "S256",
             "prompt": "select_account"}
        return f"{self.auth_endpoint}?{urlencode(q)}", state

    def consume_state(self, state: Any, cookie_state: Any) -> dict[str, Any]:
        """Kiểm state (query == cookie, hằng thời gian) rồi tiêu dòng DB (một lần, còn hạn)."""
        if not plausible_token(state) or not isinstance(cookie_state, str) or not hmac.compare_digest(state, cookie_state):
            raise OidcError("state")
        h = sha256_hex(state)
        now = float(self.clock())
        with self.states.tx() as c:
            row = c.execute("SELECT * FROM oidc_states WHERE state_hash=?", (h,)).fetchone()
            c.execute("DELETE FROM oidc_states WHERE state_hash=?", (h,))
        if row is None or float(row["exp"]) <= now:
            raise OidcError("state")
        return dict(row)

    # ------------------------------------------------------------------ đổi code
    async def exchange(self, code: Any, st: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(code, str) or not code or len(code) > 2048:
            raise OidcError("exchange")
        cid, secret = self.client_id(), self.client_secret()
        if not cid or not secret:
            raise OidcError("config")
        data = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri, "client_id": cid,
                "client_secret": secret, "code_verifier": st["verifier"]}
        try:
            status, body = await asyncio.to_thread(self.http, "POST", self.token_endpoint, data, {"Accept": "application/json"})
        except HttpError:
            raise OidcError("exchange") from None
        if status != 200:
            raise OidcError("exchange")
        try:
            id_token = json.loads(body).get("id_token")
        except (ValueError, AttributeError):
            raise OidcError("exchange") from None
        if not isinstance(id_token, str):
            raise OidcError("exchange")
        return await self.verify_id_token(id_token, nonce=st["nonce"])

    async def _key(self, kid: str) -> rsa.RSAPublicKey | None:
        now = float(self.clock())
        stale = now - self._jwks_at > JWKS_TTL_S
        if (stale or kid not in self._jwks) and (stale or now - self._jwks_at > JWKS_REFRESH_MIN_S):
            try:
                status, body = await asyncio.to_thread(self.http, "GET", self.jwks_uri, None, {"Accept": "application/json"})
                data = json.loads(body) if status == 200 else {}
            except (HttpError, ValueError):
                data = {}
            keys: dict[str, rsa.RSAPublicKey] = {}
            for k in data.get("keys", []) if isinstance(data, dict) else []:
                if isinstance(k, dict) and isinstance(k.get("kid"), str):
                    key = rsa_from_jwk(k)
                    if key is not None:
                        keys[k["kid"]] = key
            if keys:
                self._jwks, self._jwks_at = keys, now
        return self._jwks.get(kid)

    async def verify_id_token(self, token: str, *, nonce: str) -> dict[str, Any]:
        cid = self.client_id()
        if not cid:
            raise OidcError("config")
        if not isinstance(token, str) or len(token) > 8192 or token.count(".") != 2:
            raise OidcError("token")
        h64, p64, s64 = token.split(".")
        try:
            header = json.loads(_unb64(h64))
            claims = json.loads(_unb64(p64))
            sig = _unb64(s64)
        except (ValueError, binascii.Error, UnicodeDecodeError):
            raise OidcError("token") from None
        if not isinstance(header, dict) or header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise OidcError("token")
        key = await self._key(header["kid"])
        if key is None:
            raise OidcError("token")
        try:
            key.verify(sig, (h64 + "." + p64).encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        except (InvalidSignature, ValueError):
            raise OidcError("token") from None
        if not isinstance(claims, dict):
            raise OidcError("token")
        now = float(self.clock())
        exp, iat = claims.get("exp"), claims.get("iat")
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (exp, iat)):
            raise OidcError("token")
        if exp + LEEWAY_S <= now or iat > now + LEEWAY_S:
            raise OidcError("token")
        if claims.get("iss") not in ISSUERS or claims.get("aud") != cid or claims.get("azp") not in (None, cid):
            raise OidcError("token")
        sub = claims.get("sub")
        if not isinstance(sub, str) or not 1 <= len(sub) <= 255:
            raise OidcError("token")
        got = claims.get("nonce")
        if not isinstance(got, str) or not hmac.compare_digest(got, nonce):
            raise OidcError("token")
        if claims.get("email_verified") is not True:
            raise OidcError("unverified")
        return claims
