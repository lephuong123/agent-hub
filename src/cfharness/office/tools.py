"""RPC `officeself.call {run_id, op: "office_convert", args: {path, to, overwrite?}}` — tool hub-self `office_convert`.

Daemon (NGOÀI sandbox của run) đọc tệp nguồn trong cwd của run, gửi cho dịch vụ chuyển đổi dùng chung (office/server.py), ghi kết
quả CẠNH tệp nguồn. Ràng buộc (kiểm ở DAEMON, không tin danh sách tool):
- run phải đang `running`; người gọi qua socket phải là tiến trình của CHÍNH run đó (như `memory.recall_self`); run chỉ đọc → từ chối;
- nguồn: tệp thường (không symlink) nằm trong cwd của run (`runs.cwd` = cwd thật lúc spawn) hoặc `extra_write_roots`; không thành phần
  đường dẫn nào bắt đầu bằng `.` (không đụng .git/.claude/…); đuôi + cỡ theo protocol;
- đích: `<tên>.<định dạng>` cùng thư mục, không symlink, có sẵn thì chỉ ghi đè khi `overwrite=true`; ghi tạm rồi `rename`.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import auth as _auth
from ..errors import Blocked, Conflict, HubError
from .protocol import MAX_IN_BYTES, OfficeError, check_formats, default_socket

if TYPE_CHECKING:
    from ..hub import Hub

OP = "office_convert"


def socket_path(hub: "Hub") -> Path:
    v = hub.config.get("tools.office.socket")
    return Path(str(v)) if v else default_socket()


def _roots(run: dict[str, Any]) -> list[Path]:
    out = []
    for r in [run.get("cwd"), *((run.get("run_opts") or {}).get("extra_write_roots") or [])]:
        if r:
            out.append(Path(os.path.realpath(str(r))))
    return out


def resolve_source(run: dict[str, Any], raw: Any) -> tuple[Path, Path]:
    """→ (đường dẫn thật của tệp nguồn, gốc chứa nó). Lỗi → HubError tiếng Việt (agent đọc được)."""
    s = str(raw or "").strip()
    if not s or "\0" in s:
        raise HubError("thiếu 'path' (tệp trong thư mục làm việc của run)", code=-32602)
    roots = _roots(run)
    if not roots:
        raise HubError("run không có thư mục làm việc")
    p = Path(s) if os.path.isabs(s) else roots[0] / s
    p = Path(os.path.normpath(str(p)))
    for root in roots:
        try:
            rel = p.relative_to(root)
        except ValueError:
            continue
        if any(part.startswith(".") for part in rel.parts):
            raise Blocked("không chuyển tệp trong thư mục/tệp ẩn (bắt đầu bằng '.')")
        cur = root
        for part in rel.parts:  # không theo symlink ở BẤT KỲ cấp nào (realpath của gốc đã tính sẵn)
            cur = cur / part
            if cur.is_symlink():
                raise Blocked("đường dẫn đi qua symlink — chỉ chuyển tệp thường trong thư mục làm việc")
        if not p.is_file():
            raise HubError(f"không có tệp '{rel}' trong thư mục làm việc")
        return p, root
    raise Blocked("tệp nằm ngoài thư mục làm việc của run")


def write_output(src: Path, data: bytes, dst_ext: str, overwrite: bool) -> Path:
    dst = src.with_name(f"{src.stem}.{dst_ext}")
    if dst.is_symlink():
        raise Blocked(f"'{dst.name}' là symlink — không ghi")
    if dst.exists() and not overwrite:
        raise Conflict(f"'{dst.name}' đã có — gọi lại với overwrite=true để ghi đè")
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{time.time_ns()}.part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dst)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:  # best-effort: tệp tạm đã mất
            pass
        raise
    return dst


class OfficeTools:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub

    def _run(self, p: dict[str, Any]) -> dict[str, Any]:
        run = self.hub.store.get_run(str(p.get("run_id") or ""))
        if run is None or run["status"] != "running":
            raise HubError("run không còn chạy — office_convert chỉ dùng được trong run đang chạy")
        c = _auth.current_caller()
        if c is not None and c.via == "socket" and not c.human and c.run_id != run["id"]:
            raise Blocked("office_convert: run_id không khớp tiến trình gọi (chỉ hub-self của chính run đó)", data={"caller": c.to_dict()})
        if (run.get("run_opts") or {}).get("read_only"):
            raise Blocked("run chỉ đọc — không ghi được tệp kết quả")
        agent = self.hub.store.get_agent(run["agent_id"])
        if agent is not None:
            from ..runs import _agent_read_only

            if _agent_read_only(agent):
                raise Blocked("agent chỉ đọc — không ghi được tệp kết quả")
        return run

    async def call(self, p: dict[str, Any]) -> dict[str, Any]:
        if p.get("op") != OP:
            raise HubError(f"op không hỗ trợ: {p.get('op')}", code=-32602)
        if self.hub.config.get("tools.office.enabled") is False:
            raise Blocked("chuyển đổi Office đang tắt trên hub này (tools.office.enabled=false)")
        from ..studio.entitlements import office_allowed

        if not office_allowed(self.hub):  # plan-studio-portal S6b: Studio chưa có addon tools.office
            raise Blocked("Studio chưa được bật chuyển đổi Office (addon tools.office)", data={"reason": "no_office"})
        run = self._run(p)
        args = dict(p.get("args") or {})
        limit = min(MAX_IN_BYTES, int(float(self.hub.config.get("tools.office.max_mb") or 64) * 1024 * 1024))
        timeout = float(self.hub.config.get("tools.office.timeout_s") or 180)
        sock = socket_path(self.hub)
        # đọc/gửi/ghi (≤ 64 MB, chờ LibreOffice) trên thread — không chặn event loop của daemon
        return await asyncio.to_thread(self._convert, run, args, limit, timeout, sock)

    @staticmethod
    def _convert(run: dict[str, Any], args: dict[str, Any], limit: int, timeout: float, sock: Path) -> dict[str, Any]:
        from .client import convert

        src, root = resolve_source(run, args.get("path"))
        t0 = time.monotonic()
        try:
            _src_ext, dst_ext = check_formats(src.name, str(args.get("to") or "pdf"))
            size = src.stat().st_size
            if size > limit:
                raise OfficeError("too_large", f"tệp quá lớn ({size // (1024 * 1024)} MB > {limit // (1024 * 1024)} MB)")
            out, _name = convert(sock, src.read_bytes(), src.name, dst_ext, timeout + 15)
        except OfficeError as e:
            raise HubError(f"chuyển đổi không được ({e.code}): {e.message}", data={"code": e.code}) from None
        dst = write_output(src, out, dst_ext, bool(args.get("overwrite")))
        return {"ok": True, "output": str(dst.relative_to(root)), "bytes": len(out), "seconds": round(time.monotonic() - t0, 1)}

    def status(self, p: dict[str, Any]) -> dict[str, Any]:
        """`office.status {}` — dịch vụ có trả lời không (chỉ metadata)."""
        from .client import ping

        path = socket_path(self.hub)
        try:
            info = ping(path)
            return {"ok": True, "socket": str(path), **{k: info.get(k) for k in ("workers", "busy", "sandbox", "timeout_s", "formats")}}
        except OfficeError as e:
            return {"ok": False, "socket": str(path), "code": e.code, "message": e.message}


def register(daemon: Any) -> OfficeTools:
    t = OfficeTools(daemon.hub)
    daemon.methods["officeself.call"] = t.call
    daemon.methods["office.status"] = lambda p: asyncio.to_thread(t.status, p)
    return t
