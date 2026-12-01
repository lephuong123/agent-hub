"""Client đồng bộ của dịch vụ chuyển đổi Office (daemon gọi trong thread; CLI `office status`)."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

from .protocol import MAX_OUT_BYTES, OfficeError, recv_body, recv_header, send_frame


def _connect(path: Path, timeout: float) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
    except OSError as e:
        s.close()
        raise OfficeError("unavailable", f"không kết nối được dịch vụ chuyển đổi Office ({type(e).__name__}) — người quản trị máy cần "
                                         "chạy `cfharness office install-agent` trong phiên đăng nhập GUI") from None
    return s


def _reply(s: socket.socket, limit: int) -> tuple[dict[str, Any], bytes]:
    try:
        h = recv_header(s)
        if not h.get("ok"):
            raise OfficeError(str(h.get("code") or "failed"), str(h.get("message") or "dịch vụ chuyển đổi báo lỗi")[:500])
        return h, recv_body(s, h, limit)
    except socket.timeout:
        raise OfficeError("timeout", "dịch vụ chuyển đổi không trả lời kịp") from None


def ping(path: Path, timeout: float = 5.0) -> dict[str, Any]:
    s = _connect(path, timeout)
    with s:
        send_frame(s, {"v": 1, "op": "ping"})
        return _reply(s, 0)[0]


def convert(path: Path, data: bytes, name: str, to: str, timeout: float = 180.0) -> tuple[bytes, str]:
    s = _connect(path, timeout)
    with s:
        try:
            send_frame(s, {"v": 1, "op": "convert", "name": name, "to": to}, data)
        except (BrokenPipeError, ConnectionResetError):  # server từ chối ngay sau header (định dạng/quyền) rồi đóng — đọc lý do bên dưới
            pass
        try:
            h, out = _reply(s, MAX_OUT_BYTES)
        except OSError as e:
            raise OfficeError("failed", f"dịch vụ chuyển đổi đóng kết nối ({type(e).__name__})") from None
        return out, str(h.get("name") or "")
