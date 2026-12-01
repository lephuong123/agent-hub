"""Giao thức dịch vụ chuyển đổi Office qua Unix socket — CHỈ stdlib (dùng chung server/client).

Một kết nối = một yêu cầu: `>I` (độ dài header) + header JSON UTF-8 + `header["size"]` byte dữ liệu. Phản hồi cùng khung.
Yêu cầu: `{"v": 1, "op": "ping"}` hoặc `{"v": 1, "op": "convert", "name": "<tên tệp gốc>", "to": "<định dạng>", "size": N}` + N byte.
Phản hồi: `{"ok": true, ...}` (+ byte kết quả khi convert) hoặc `{"ok": false, "code": <mã>, "message": "<tiếng Việt>"}`.
"""

from __future__ import annotations

import json
import os
import socket
import struct
from pathlib import Path
from typing import Any

VERSION = 1
# Đuôi tệp nguồn nhận (LibreOffice mở được, không macro-enabled: .docm/.xlsm/.pptm bị từ chối)
IN_EXT = frozenset({"doc", "docx", "odt", "rtf", "txt", "xls", "xlsx", "ods", "csv", "ppt", "pptx", "odp"})
# Định dạng đích → đối số `--convert-to` của soffice
OUT_FILTERS: dict[str, str] = {
    "pdf": "pdf", "docx": "docx", "odt": "odt", "xlsx": "xlsx", "ods": "ods", "pptx": "pptx", "odp": "odp", "html": "html",
    "txt": "txt:Text (encoded):UTF8", "csv": "csv:Text - txt - csv (StarCalc):44,34,76",
}
MAX_IN_BYTES = 64 * 1024 * 1024
MAX_OUT_BYTES = 256 * 1024 * 1024
MAX_HEADER = 64 * 1024
ERROR_CODES = frozenset({"bad_request", "denied", "too_large", "unsupported", "busy", "timeout", "failed", "unavailable"})


class OfficeError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code if code in ERROR_CODES else "failed"
        self.message = message


def default_socket() -> Path:
    """`<thư mục chung>/office/convert.sock` — thư mục chung là HẰNG SỐ (admin_control.shared_root; test đổi qua biến môi trường)."""
    from ..admin_control import shared_root

    return shared_root() / "office" / "convert.sock"


def ext_of(name: str) -> str:
    base = os.path.basename(str(name or ""))
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def check_formats(name: str, to: str) -> tuple[str, str]:
    src = ext_of(name)
    dst = str(to or "").strip().lower().lstrip(".")
    if src not in IN_EXT:
        raise OfficeError("unsupported", f"không nhận tệp '.{src or '?'}' — chỉ {', '.join(sorted(IN_EXT))}")
    if dst not in OUT_FILTERS:
        raise OfficeError("unsupported", f"không đổi sang '{dst or '?'}' — chỉ {', '.join(sorted(OUT_FILTERS))}")
    if src == dst:
        raise OfficeError("unsupported", "tệp đã ở định dạng đích")
    return src, dst


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(1 << 20, n - len(buf)))
        if not chunk:
            raise OfficeError("bad_request", "kết nối đóng giữa chừng")
        buf += chunk
    return bytes(buf)


def send_frame(sock: socket.socket, header: dict[str, Any], data: bytes = b"") -> None:
    h = dict(header, size=len(data))
    raw = json.dumps(h, ensure_ascii=False).encode()
    sock.sendall(struct.pack(">I", len(raw)) + raw)
    if data:
        sock.sendall(data)


def recv_header(sock: socket.socket) -> dict[str, Any]:
    (n,) = struct.unpack(">I", _recv_exact(sock, 4))
    if n <= 0 or n > MAX_HEADER:
        raise OfficeError("bad_request", "header sai cỡ")
    try:
        h = json.loads(_recv_exact(sock, n))
    except ValueError:
        raise OfficeError("bad_request", "header không phải JSON") from None
    if not isinstance(h, dict):
        raise OfficeError("bad_request", "header không phải object")
    return h


def recv_body(sock: socket.socket, header: dict[str, Any], limit: int) -> bytes:
    try:
        size = int(header.get("size") or 0)
    except (TypeError, ValueError):
        raise OfficeError("bad_request", "size sai") from None
    if size < 0:
        raise OfficeError("bad_request", "size sai")
    if size > limit:
        raise OfficeError("too_large", f"tệp quá lớn ({size // (1024 * 1024)} MB > {limit // (1024 * 1024)} MB)")
    return _recv_exact(sock, size) if size else b""


def peer_uid(sock: socket.socket) -> int | None:
    """uid đầu kia Unix socket do KERNEL báo (macOS LOCAL_PEERCRED/xucred, Linux SO_PEERCRED). Không xác định được → None."""
    try:
        if hasattr(socket, "SO_PEERCRED"):
            _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
            return int(uid)
        raw = sock.getsockopt(0, 0x001, 76)  # SOL_LOCAL, LOCAL_PEERCRED → struct xucred {u_int cr_version; uid_t cr_uid; …}
        _ver, uid = struct.unpack("=II", raw[:8])
        return int(uid)
    except (OSError, struct.error):  # best-effort: không rõ người gọi → server từ chối (fail-closed ở bên gọi hàm này)
        return None


SYSTEM_NOTE = """# Office documents (Word/Excel/PowerPoint)
LibreOffice cannot run inside your sandbox on this machine: `soffice`/`libreoffice` hangs and is blocked, so never run it. To convert a
document (e.g. .docx/.xlsx/.pptx → PDF) call the cfharness tool `office_convert` with the file path in your working directory; the
result is written next to the source. If that tool is not available or reports the converter is unavailable, tell the human instead
of retrying or looking for workarounds."""


def system_note() -> str | None:
    """Khối system prompt cho MỌI run trên macOS (ổn định theo máy → không phá prompt cache); nơi khác None."""
    import sys

    return SYSTEM_NOTE if sys.platform == "darwin" else None
