"""Khoá ký handoff Ed25519 của hệ (plan-studio-portal §4) — port `yourharness/cloud/contracts.py` (generate/public_key_b64/key_id).

Khoá riêng CHỈ ở vault của hệ (`<data>/vault/handoff.ed25519`, 0600 trong thư mục 0700 của user dịch vụ) — không bao giờ vào DB, log,
audit, argv. Khoá công khai (32 byte thô, base64url không đệm) xuất ra `<data>/handoff.pub` để admind đặt vào `web.portal.pubkey` của hub.
"""

from __future__ import annotations

import base64
import hashlib
import os
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from ..admind.vault import Vault
from .paths import RealmPaths

VAULT_NAME = "handoff.ed25519"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    s = (s or "").strip()
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def generate() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def private_b64(key: Ed25519PrivateKey) -> str:
    return _b64(key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()))


def load_private(b64: str) -> Ed25519PrivateKey:
    raw = _unb64(b64)
    if len(raw) != 32:
        raise ValueError("khoá riêng Ed25519 phải đúng 32 byte")
    return Ed25519PrivateKey.from_private_bytes(raw)


def public_key_b64(key: Ed25519PublicKey | Ed25519PrivateKey) -> str:
    pub = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    return _b64(pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def load_public(b64: str) -> Ed25519PublicKey:
    try:
        raw = _unb64(b64)
    except (ValueError, TypeError):
        raise ValueError("khoá công khai không phải base64url") from None
    if len(raw) != 32:
        raise ValueError("khoá công khai Ed25519 phải đúng 32 byte")
    return Ed25519PublicKey.from_public_bytes(raw)


def key_id(key: Ed25519PublicKey | Ed25519PrivateKey | str) -> str:
    """kid = 16 hex đầu của sha256(khoá công khai thô) — tính được ở cả portal lẫn hub."""
    pub = load_public(key) if isinstance(key, str) else (key.public_key() if isinstance(key, Ed25519PrivateKey) else key)
    return hashlib.sha256(pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).hexdigest()[:16]


def _write_public(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".pub-")
    try:
        os.write(fd, (text + "\n").encode())
        try:
            os.fchmod(fd, 0o644)  # type: ignore[attr-defined]
        except (AttributeError, OSError):  # pragma: no cover — Windows
            pass
    finally:
        os.close(fd)
    os.replace(tmp, path)


def ensure_handoff_key(paths: RealmPaths) -> dict[str, str]:
    """Sinh khoá nếu chưa có (idempotent — KHÔNG thay khoá đã có: token đang lưu hành + hub đã đặt khoá công khai vẫn khớp).
    Trả {public_key, kid, created}. Luôn ghi lại `handoff.pub` từ khoá riêng (sửa file công khai bị sửa tay)."""
    v = Vault(paths.vault)
    created = False
    cur = v.get(VAULT_NAME)
    if cur:
        key = load_private(cur)
    else:
        key = generate()
        v.set(VAULT_NAME, private_b64(key))
        created = True
    pub = public_key_b64(key)
    _write_public(paths.pubkey, pub)
    return {"public_key": pub, "kid": key_id(key), "created": "yes" if created else "no"}


def read_public(paths: RealmPaths) -> str | None:
    """Khoá công khai đã xuất (admind đọc — root). None nếu chưa có/hỏng."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(paths.pubkey, flags)
    except OSError:
        return None
    try:
        text = os.read(fd, 256).decode("ascii", "replace").strip()
    finally:
        os.close(fd)
    try:
        load_public(text)
    except ValueError:
        return None
    return text


def signing_key(paths: RealmPaths) -> Ed25519PrivateKey | None:
    """Khoá riêng cho portal ký token handoff (S2/S4). Chỉ tiến trình portal của hệ gọi."""
    cur = Vault(paths.vault).get(VAULT_NAME)
    return load_private(cur) if cur else None
