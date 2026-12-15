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


def _exchange(s: socket.socket, header: dict[str, Any], data: bytes, limit: int) -> tuple[dict[str, Any], bytes]:
    """Gửi yêu cầu rồi đọc trả lời. Server có thể từ chối NGAY khi kết nối (uid không được phép) hoặc sau header (định dạng) rồi đóng
    trước khi client gửi xong → BrokenPipe/ConnectionReset lúc gửi: vẫn đọc khung lỗi server đã gửi để báo đúng lý do."""
    try:
        send_frame(s, header, data)
    except (BrokenPipeError, ConnectionResetError):  # best-effort: lý do từ chối nằm trong khung trả lời đọc bên dưới
        pass
    try:
        return _reply(s, limit)
    except OSError as e:
        raise OfficeError("failed", f"dịch vụ chuyển đổi đóng kết nối ({type(e).__name__})") from None


def ping(path: Path, timeout: float = 5.0) -> dict[str, Any]:
    s = _connect(path, timeout)
    with s:
        return _exchange(s, {"v": 1, "op": "ping"}, b"", 0)[0]


def convert(path: Path, data: bytes, name: str, to: str, timeout: float = 180.0) -> tuple[bytes, str]:
    s = _connect(path, timeout)
    with s:
        h, out = _exchange(s, {"v": 1, "op": "convert", "name": name, "to": to}, data, MAX_OUT_BYTES)
        return out, str(h.get("name") or "")
