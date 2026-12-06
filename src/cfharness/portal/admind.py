"""Kênh portal → admind của MỘT hệ: socket riêng `<run>/cfharness-realm-<id>/admind.sock` (S1), op `realm.*` (admind kiểm uid người gọi =
user dịch vụ của hệ). Portal không bao giờ chạy lệnh máy trực tiếp — tạo user macOS, LaunchDaemon, DNS, ngủ/đánh thức, huỷ phiên hub đều qua đây.

Test: `RealmAdmind(client=AdmindClient(transport=…))` gọi thẳng `Dispatcher.handle` với `Peer(uid=<uid dịch vụ>)` hoặc admind GIẢ.
"""

from __future__ import annotations

import asyncio
from typing import Any

from ..admind.client import AdmindClient, AdmindError, AdmindUnavailable

__all__ = ["AdmindError", "AdmindUnavailable", "RealmAdmind"]


class RealmAdmind:
    def __init__(self, realm: str, *, client: Any | None = None, timeout: float = 30.0) -> None:
        if client is None:
            from ..admind.paths import AdmindPaths

            client = AdmindClient(AdmindPaths.default().realm_socket(realm), timeout=timeout)
        self.realm = realm
        self.client = client

    def call(self, op: str, params: dict[str, Any] | None = None, *, ip: str = "", ua: str = "") -> Any:
        if not op.startswith("realm."):
            raise ValueError("portal chỉ gọi op realm.*")
        return self.client.call(op, params or {}, ip=ip, ua=ua[:200])

    async def acall(self, op: str, params: dict[str, Any] | None = None, *, ip: str = "", ua: str = "") -> Any:
        return await asyncio.to_thread(self.call, op, params, ip=ip, ua=ua)
