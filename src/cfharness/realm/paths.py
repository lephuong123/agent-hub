"""Đường dẫn của hệ (realm). HẰNG SỐ; chỉ test (`CFHARNESS_TESTING=1` + `CFHARNESS_TEST_REALM_ROOT`) đổi được.

Bố cục thật:
```
/etc/cfharness/realms/<id>.yml               root:wheel 0644 — cấu hình hệ (config.py)
/var/db/cfharness-portal/<id>/               <user dịch vụ> 0700
    portal.db (0600) · portal.lock · handoff.pub (khoá công khai, cho admind đặt vào hub)
    router.db (0600) — gợi ý của router (`router_hints`): router GHI, portal chỉ ĐỌC (realm/router_db.py)
/var/log/cfharness-<portal|tunnel|router>-<id>.log   log launchd của dịch vụ hệ
    vault/ (0700) — handoff.ed25519 (khoá ký riêng), google.client_secret, smtp.password …
```
Test: `<CFHARNESS_TEST_REALM_ROOT>/etc/realms/<id>.yml`, `<…>/data/<id>/`.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

REALMS_DIR = "/etc/cfharness/realms"
DATA_ROOT = "/var/db/cfharness-portal"
# guard/sandbox: agent của MỌI hub không đọc/ghi được (khoá ký handoff, CSDL tài khoản, cấu hình hệ, router.db). macOS: /etc, /var → /private/…
PROTECTED_ROOTS: tuple[str, ...] = (DATA_ROOT, "/private" + DATA_ROOT, REALMS_DIR, "/private" + REALMS_DIR)
# log launchd của dịch vụ hệ (realm/install.py): `/var/log/cfharness-<portal|tunnel|router>-<hệ>.log` — HẰNG SỐ, kể cả trong test
LOG_DIR = "/var/log"
LOG_KINDS = ("portal", "tunnel", "router")
LOG_NAME_RE = re.compile(r"cfharness-(?:portal|tunnel|router)-[a-z][a-z0-9_-]{0,7}\.log")
LOG_PATH_RE = re.compile(r"(?:/private)?/var/log/cfharness-(?:portal|tunnel|router)-[a-z][a-z0-9_-]{0,7}\.log(?![A-Za-z0-9_.\-])")


def log_file(kind: str, realm: str) -> str:
    """Đường dẫn log launchd của một dịch vụ hệ (`portal|tunnel|router`)."""
    if kind not in LOG_KINDS:
        raise ValueError(f"loại log lạ: {kind}")
    return f"{LOG_DIR}/cfharness-{kind}-{realm}.log"


def is_realm_log(p: str) -> bool:
    """`p` (đã chuẩn hoá) là log của dịch vụ hệ — mọi mã hệ, kể cả hệ chưa khai trên máy này (guard: agent không đọc/ghi)."""
    d, _, name = (p or "").rpartition("/")
    return d in (LOG_DIR, "/private" + LOG_DIR) and bool(LOG_NAME_RE.fullmatch(name))


def protected_files() -> tuple[str, ...]:
    """Log của mọi hệ khai trên máy (`/etc/cfharness/realms/*.yml`) — thêm vào vùng cấm của sandbox/`permissions.deny` (đường dẫn tường
    minh; luật glob không dùng được trong sandbox). Lỗi đọc thư mục → rỗng (classifier vẫn chặn theo mẫu `is_realm_log`)."""
    from .config import realm_ids

    out: list[str] = []
    for rid in realm_ids():
        for k in LOG_KINDS:
            f = log_file(k, rid)
            out += [f, "/private" + f]
    return tuple(out)


def _test_root() -> Path | None:
    if os.environ.get("CFHARNESS_TESTING") == "1" and os.environ.get("CFHARNESS_TEST_REALM_ROOT"):
        return Path(os.environ["CFHARNESS_TEST_REALM_ROOT"])
    return None


def testing() -> bool:
    return _test_root() is not None


def realms_dir() -> Path:
    t = _test_root()
    return t / "etc" / "realms" if t is not None else Path(REALMS_DIR)


def data_root() -> Path:
    t = _test_root()
    return t / "data" if t is not None else Path(DATA_ROOT)


@dataclass(frozen=True)
class RealmPaths:
    realm: str
    root: Path

    @classmethod
    def of(cls, realm: str) -> "RealmPaths":
        from .config import check_id

        check_id(realm)
        return cls(realm=realm, root=data_root() / realm)

    @property
    def config_file(self) -> Path:
        return realms_dir() / f"{self.realm}.yml"

    @property
    def db(self) -> Path:
        return self.root / "portal.db"

    @property
    def router_db(self) -> Path:
        return self.root / "router.db"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def lock(self) -> Path:
        return self.root / "portal.lock"

    @property
    def vault(self) -> Path:
        return self.root / "vault"

    @property
    def pubkey(self) -> Path:
        return self.root / "handoff.pub"

    def ensure(self, *, owner: tuple[int, int] | None = None) -> None:
        """Tạo thư mục dữ liệu (0700) + vault (0700). `owner` = (uid, gid) user dịch vụ khi chạy bằng root."""
        for p in (self.root, self.vault):
            p.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(p, 0o700)
                if owner is not None:
                    os.chown(p, *owner)  # type: ignore[attr-defined]
            except (OSError, AttributeError):  # pragma: no cover — Windows / không phải root
                pass
