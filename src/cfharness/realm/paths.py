"""Đường dẫn của hệ (realm). HẰNG SỐ; chỉ test (`CFHARNESS_TESTING=1` + `CFHARNESS_TEST_REALM_ROOT`) đổi được.

Bố cục thật:
```
/etc/cfharness/realms/<id>.yml               root:wheel 0644 — cấu hình hệ (config.py)
/var/db/cfharness-portal/<id>/               <user dịch vụ> 0700
    portal.db (0600) · portal.lock · handoff.pub (khoá công khai, cho admind đặt vào hub)
    router.db (0600) — gợi ý của router (`router_hints`): router GHI, portal chỉ ĐỌC (realm/router_db.py)
    vault/ (0700) — handoff.ed25519 (khoá ký riêng), google.client_secret, smtp.password …
```
Test: `<CFHARNESS_TEST_REALM_ROOT>/etc/realms/<id>.yml`, `<…>/data/<id>/`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REALMS_DIR = "/etc/cfharness/realms"
DATA_ROOT = "/var/db/cfharness-portal"
# guard/sandbox: agent của MỌI hub không đọc/ghi được (khoá ký handoff, CSDL tài khoản, cấu hình hệ). macOS: /etc, /var → /private/…
PROTECTED_ROOTS: tuple[str, ...] = (DATA_ROOT, "/private" + DATA_ROOT, REALMS_DIR, "/private" + REALMS_DIR)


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
