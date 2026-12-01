"""Dịch vụ chuyển đổi Office dùng chung (`cfharness office serve`) — chạy trong PHIÊN GUI của người đăng nhập console (LaunchAgent).

An toàn:
- Chỉ user cục bộ được kết nối: uid ngang hàng do kernel báo (`protocol.peer_uid`), mặc định uid ≥ 500 (tài khoản người) — hoặc
  đúng danh sách `--allow-users`. Agent không tới được socket (sandbox Claude chặn Unix socket + denyRead thư mục chung).
- Tài liệu là DỮ LIỆU không tin cậy (của user khác/agent): `soffice` chạy dưới `sandbox-exec` — không mạng (trừ Unix socket IPC của
  chính nó), chỉ ghi thư mục việc + profile của khe + nút `/tmp` & `OSL_PIPE_*`, không đọc `$HOME` (trừ Library/Fonts). Không macro
  (`--norestore`, không nhận .docm/.xlsm/.pptm).
- Mỗi việc một thư mục 0700, xoá ngay sau đó; hạn giờ cứng → SIGKILL CẢ nhóm tiến trình (không để `soffice` mồ côi); khe có việc quá
  giờ bị xoá profile (có thể hỏng).
- Log chỉ METADATA (uid, đuôi, định dạng, cỡ, thời gian, kết quả) — không tên tệp, không nội dung.
"""

from __future__ import annotations

import logging
import os
import pwd
import queue
import shutil
import signal
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .protocol import (MAX_IN_BYTES, MAX_OUT_BYTES, OUT_FILTERS, VERSION, OfficeError, check_formats, peer_uid, recv_body, recv_header,
                       send_frame)

log = logging.getLogger("cfharness.office")

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
SOFFICE_CANDIDATES = ("/Applications/LibreOffice.app/Contents/MacOS/soffice", "/usr/bin/soffice", "/usr/local/bin/soffice",
                      "/opt/homebrew/bin/soffice")
MIN_HUMAN_UID = 500


def find_soffice() -> str | None:
    """Ưu tiên binary THẬT của app (wrapper Homebrew `/bin/sh … soffice` không exec → giết wrapper để lại soffice mồ côi)."""
    for c in SOFFICE_CANDIDATES:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    w = shutil.which("soffice") or shutil.which("libreoffice")
    return w


def _sb_str(p: str | Path) -> str:
    s = os.path.realpath(str(p))
    if any(ch in s for ch in ('"', "\\", "\n", "\r", "\0")):
        raise OfficeError("failed", "đường dẫn thư mục việc có ký tự không hỗ trợ")
    return s


def seatbelt_profile(job: Path, profile: Path, home: str | None) -> str:
    """Profile Seatbelt cho MỘT lần chạy soffice. Phần ghi `/tmp`: LibreOffice kiểm `access("/tmp", W_OK)` rồi bind socket
    `/tmp/OSL_PIPE_<uid>_SingleOfficeIPC_<băm>` (không đổi được chỗ) — chỉ cho đúng nút thư mục + tên đó (đã kiểm thật, LO 26.2)."""
    rules = [
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        "(allow network* (local unix-socket) (remote unix-socket))",
        "(deny file-write*)",
        f'(allow file-write* (subpath "{_sb_str(job)}") (subpath "{_sb_str(profile)}") (literal "/private/tmp")'
        ' (regex #"^(/private)?/tmp/OSL_PIPE_") (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/fd/"))',
    ]
    if home and os.path.isdir(home):
        h = _sb_str(home)
        rules += [f'(deny file-read* (subpath "{h}"))', f'(allow file-read* (subpath "{h}/Library/Fonts"))']
    return "\n".join(rules) + "\n"


def _killpg(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # best-effort: nhóm đã hết tiến trình
        pass


class Converter:
    def __init__(self, soffice: str, work_root: Path, *, workers: int = 2, timeout_s: float = 120.0, sandbox: bool = True) -> None:
        self.soffice = soffice
        self.work_root = Path(work_root)
        self.timeout_s = float(timeout_s)
        self.sandbox = bool(sandbox) and os.path.exists(SANDBOX_EXEC)
        self.workers = max(1, int(workers))
        self.slots: queue.Queue[int] = queue.Queue()
        for i in range(self.workers):
            self.slots.put(i)
        for d in (self.work_root, self.work_root / "jobs", self.work_root / "profiles"):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(d, 0o700)

    @property
    def busy(self) -> int:
        return self.workers - self.slots.qsize()

    def _profile(self, slot: int) -> Path:
        return self.work_root / "profiles" / f"slot{slot}"

    def _run_once(self, slot: int, job: Path, src: Path, filt: str) -> int:
        prof = self._profile(slot)
        prof.mkdir(mode=0o700, exist_ok=True)
        out = job / "out"
        argv = [self.soffice, f"-env:UserInstallation={prof.resolve().as_uri()}", "--headless", "--norestore", "--nolockcheck",
                "--nodefault", "--nologo", "--convert-to", filt, "--outdir", str(out), str(src)]
        if self.sandbox:
            sb = job / "sb.sb"
            sb.write_text(seatbelt_profile(job, prof, os.environ.get("HOME")))
            argv = [SANDBOX_EXEC, "-f", str(sb), *argv]
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.environ.get("HOME", "/"), "TMPDIR": str(job / "tmp"),
               "LANG": os.environ.get("LANG", "en_US.UTF-8"), "USER": os.environ.get("USER", "")}
        with open(job / "err.log", "wb") as err:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, env=env, cwd=str(job),
                                    start_new_session=True)
            try:
                rc = proc.wait(timeout=self.timeout_s)
            except subprocess.TimeoutExpired:
                _killpg(proc)
                proc.wait()
                shutil.rmtree(prof, ignore_errors=True)  # profile của khe có thể hỏng giữa chừng → khe dựng lại lần sau
                raise OfficeError("timeout", f"LibreOffice không xong sau {int(self.timeout_s)} giây") from None
            finally:
                _killpg(proc)  # tiến trình con còn sót trong nhóm (vd. tự khởi động lại lần đầu của profile)
        return rc

    def convert(self, data: bytes, name: str, to: str) -> tuple[bytes, str]:
        src_ext, dst = check_formats(name, to)
        try:
            slot = self.slots.get(timeout=self.timeout_s)
        except queue.Empty:
            raise OfficeError("busy", "dịch vụ chuyển đổi đang bận — thử lại sau") from None
        job = Path(tempfile.mkdtemp(prefix="j", dir=self.work_root / "jobs"))
        try:
            for d in ("out", "tmp"):
                (job / d).mkdir(mode=0o700)
            src = job / f"in.{src_ext}"
            src.write_bytes(data)
            fresh = not self._profile(slot).exists()
            result = job / "out" / f"in.{dst}"
            rc = self._run_once(slot, job, src, OUT_FILTERS[dst])
            if not result.is_file() and fresh:  # lần đầu của profile mới LibreOffice có thể tự khởi động lại mà không chuyển
                rc = self._run_once(slot, job, src, OUT_FILTERS[dst])
            if not result.is_file():
                raise OfficeError("failed", f"LibreOffice không tạo được tệp kết quả (mã {rc}) — tệp hỏng hoặc không đổi được sang {dst}")
            size = result.stat().st_size
            if size > MAX_OUT_BYTES:
                raise OfficeError("too_large", "tệp kết quả quá lớn")
            stem = os.path.basename(str(name)).rsplit(".", 1)[0] or "document"
            return result.read_bytes(), f"{stem}.{dst}"
        finally:
            shutil.rmtree(job, ignore_errors=True)
            self.slots.put(slot)


def allowed_uids(users: list[str] | None) -> set[int] | None:
    """None = mọi tài khoản người (uid ≥ 500) + chính mình; danh sách tên → đúng các uid đó (+ chính mình)."""
    if not users:
        return None
    out = {os.getuid()}
    for u in users:
        try:
            out.add(pwd.getpwnam(u).pw_uid)
        except KeyError:
            raise SystemExit(f"không có user '{u}'") from None
    return out


class _Handler(socketserver.BaseRequestHandler):
    server: "OfficeServer"

    def handle(self) -> None:
        sock: socket.socket = self.request
        sock.settimeout(60)
        srv = self.server
        uid = peer_uid(sock)
        t0 = time.monotonic()
        meta: dict[str, Any] = {"uid": uid}
        try:
            if uid is None or not srv.uid_ok(uid):
                raise OfficeError("denied", "user này không được dùng dịch vụ chuyển đổi")
            h = recv_header(sock)
            op = h.get("op")
            if op == "ping":
                send_frame(sock, {"ok": True, "v": VERSION, "workers": srv.conv.workers, "busy": srv.conv.busy, "sandbox": srv.conv.sandbox,
                                  "timeout_s": srv.conv.timeout_s, "formats": sorted(OUT_FILTERS)})
                return
            if op != "convert":
                raise OfficeError("bad_request", "op không hỗ trợ")
            name, to = str(h.get("name") or ""), str(h.get("to") or "")
            src, dst = check_formats(name, to)
            meta.update(src=src, to=dst)
            data = recv_body(sock, h, MAX_IN_BYTES)
            meta["in_bytes"] = len(data)
            sock.settimeout(None)
            out, out_name = srv.conv.convert(data, name, to)
            meta["out_bytes"] = len(out)
            send_frame(sock, {"ok": True, "name": out_name}, out)
            meta["outcome"] = "ok"
        except OfficeError as e:
            meta["outcome"] = e.code
            try:
                send_frame(sock, {"ok": False, "code": e.code, "message": e.message})
            except OSError:  # best-effort: bên gọi đã đóng kết nối
                pass
        except (OSError, ValueError) as e:
            meta["outcome"] = "io_error"
            log.debug("office: lỗi kết nối %s", type(e).__name__, exc_info=True)
        except Exception:
            meta["outcome"] = "failed"
            log.exception("office: lỗi xử lý yêu cầu")
            try:
                send_frame(sock, {"ok": False, "code": "failed", "message": "lỗi nội bộ của dịch vụ chuyển đổi"})
            except OSError:  # best-effort: bên gọi đã đóng kết nối
                pass
        finally:
            if meta.get("src") or meta.get("outcome") not in (None, "ok"):
                log.info("office.convert %s", {**meta, "ms": int((time.monotonic() - t0) * 1000)})


class OfficeServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path: str, conv: Converter, uids: set[int] | None) -> None:
        self.conv = conv
        self.uids = uids
        super().__init__(path, _Handler)

    def uid_ok(self, uid: int) -> bool:
        if uid == os.getuid():
            return True
        return uid >= MIN_HUMAN_UID if self.uids is None else uid in self.uids


def _alive(path: Path) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2)
    try:
        s.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        s.close()


def bind(path: Path, conv: Converter, uids: set[int] | None) -> OfficeServer:
    path = Path(path)
    if not path.parent.exists():
        path.parent.mkdir(parents=True)
        os.chmod(path.parent, 0o755)  # mọi user đi qua được tới socket; quyền thật = kiểm uid ngang hàng
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_socket():
            raise SystemExit(f"{path} đã có và không phải socket — không ghi đè")
        if _alive(path):
            raise SystemExit(f"đã có dịch vụ chuyển đổi đang nghe ở {path}")
        path.unlink()
    srv = OfficeServer(str(path), conv, uids)
    os.chmod(path, 0o666)
    return srv


def serve(path: Path, conv: Converter, uids: set[int] | None) -> None:
    srv = bind(path, conv, uids)

    def _stop(*_a: Any) -> None:
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("office: nghe ở %s (khe=%d, sandbox=%s)", path, conv.workers, conv.sandbox)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        try:
            path.unlink()
        except OSError:  # best-effort: socket đã bị xoá
            pass
