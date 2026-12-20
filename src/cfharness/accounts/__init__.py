"""Danh sách tài khoản Claude (`hub.accounts`): token `claude setup-token` của nhiều tài khoản, NGƯỜI bấm đổi tài khoản đang dùng.

- service.py — `AccountService`: thêm (dán token / đăng nhập qua `claude setup-token`), đổi, đổi tên, xoá, kiểm `claude auth status`.
- rpc.py — RPC `account.*` (ghi ∈ HUMAN_ONLY, tự bọc audit — `MUTATING_ACCOUNTS`).
- cli.py — `cfharness account list|add|login|use|rename|rm|check`.
- login.py — (luồng LOGIN) chạy `claude setup-token` trong PTY.
- claude_config.py — thư mục cấu hình claude riêng của từng tài khoản token (phiên claude.ai / connector riêng).
- retire.py — bỏ "Đăng nhập của máy" (2026-12-20): dọn con trỏ `machine` một lần + báo người (hub không dùng đăng nhập sẵn của máy).

KHÔNG tự đổi tài khoản (đã chốt 2026-11-13). Hợp đồng: docs/dev-notes/plan-claude-accounts.md.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .service import AccountService

if TYPE_CHECKING:
    from ..hub import Hub

__all__ = ["AccountService", "attach"]


def attach(hub: "Hub") -> None:
    hub.accounts = AccountService(hub)  # type: ignore[attr-defined]
    # token Claude trong env của daemon (shell có export) = đăng nhập của MÁY — không bao giờ dùng (kể cả migrate_legacy bên dưới
    # chỉ đọc secret store); bỏ khỏi env trước mọi thứ khác
    AccountService.drop_env_token()
    try:  # lần đầu: CLAUDE_CODE_OAUTH_TOKEN sẵn có trong secret store → tài khoản "Mặc định"
        hub.accounts.migrate_legacy()  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover — migrate lỗi không được chặn hub khởi động
        import logging

        logging.getLogger("cfharness.accounts").exception("không migrate được CLAUDE_CODE_OAUTH_TOKEN sang danh sách tài khoản")
    try:  # bỏ "Đăng nhập của máy": dọn con trỏ `machine` (một lần) — báo người ở `Hub.start` (retire_notify)
        from .retire import retire_state

        retire_state(hub)
    except Exception:  # pragma: no cover — dọn lỗi không chặn hub khởi động; chặn run vẫn tính trực tiếp (không phụ thuộc bước này)
        import logging

        logging.getLogger("cfharness.accounts").exception("không dọn được trạng thái đăng nhập của máy")
