"""`cfharness office serve|status|install-agent` — dịch vụ chuyển đổi Office dùng chung của máy (∈ HUB_HUMAN_ONLY_CLI)."""

from __future__ import annotations

import argparse
import logging
import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

LABEL = "com.cfharness.office"


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    o = sub.add_parser("office", help="dịch vụ chuyển đổi Word/Excel/PowerPoint dùng chung của máy (tool office_convert) — chỉ người",
                       parents=[common])
    os_ = o.add_subparsers(dest="office_cmd", required=True)
    s = os_.add_parser("serve", help="chạy dịch vụ (trong PHIÊN ĐĂNG NHẬP GUI — LibreOffice macOS cần WindowServer)", parents=[common])
    s.add_argument("--socket", default=None, help="đường dẫn Unix socket (mặc định <thư mục chung>/office/convert.sock)")
    s.add_argument("--workers", type=int, default=2, help="số việc chạy song song (mỗi việc một profile LibreOffice riêng)")
    s.add_argument("--timeout", type=float, default=120.0, help="hạn giờ mỗi việc (giây) — quá thì giết cả nhóm tiến trình")
    s.add_argument("--allow-users", default=None, help="chỉ các user này (phẩy) — mặc định mọi tài khoản người (uid ≥ 500)")
    s.add_argument("--soffice", default=None, help="đường dẫn soffice (mặc định binary trong LibreOffice.app)")
    s.add_argument("--no-sandbox", action="store_true", help="không bọc soffice bằng sandbox-exec (chỉ để gỡ lỗi)")
    s.set_defaults(fn=cmd_serve)
    st = os_.add_parser("status", help="hub có gọi được dịch vụ chuyển đổi không", parents=[common])
    st.set_defaults(fn=cmd_status)
    ia = os_.add_parser("install-agent", help="in (hoặc --write: ghi + nạp) LaunchAgent chạy dịch vụ trong phiên GUI của bạn", parents=[common])
    ia.add_argument("--write", action="store_true", help="ghi ~/Library/LaunchAgents/com.cfharness.office.plist và nạp bằng launchctl")
    ia.add_argument("--allow-users", default=None, help="truyền cho serve --allow-users")
    ia.set_defaults(fn=cmd_install_agent)


def cmd_serve(ctx: Any) -> int:
    from .protocol import default_socket
    from .server import Converter, allowed_uids, find_soffice, serve

    a = ctx.args
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stderr)
    soffice = a.soffice or find_soffice()
    if not soffice:
        print("không tìm thấy LibreOffice (soffice) — cài: brew install --cask libreoffice", file=sys.stderr)
        return 1
    work = Path(os.path.realpath(tempfile.gettempdir())) / "cfharness-office"  # thư mục tạm RIÊNG của user (0700), ngoài $HOME
    conv = Converter(soffice, work, workers=a.workers, timeout_s=a.timeout, sandbox=not a.no_sandbox)
    users = [u.strip() for u in (a.allow_users or "").split(",") if u.strip()] or None
    serve(Path(a.socket) if a.socket else default_socket(), conv, allowed_uids(users))
    return 0


def cmd_status(ctx: Any) -> int:
    r = ctx.call("office.status", {})
    if r.get("ok"):
        text = (f"dịch vụ chuyển đổi Office: SẴN SÀNG ({r.get('socket')})\n  khe: {r.get('workers')} (đang bận {r.get('busy')}), "
                f"sandbox: {'có' if r.get('sandbox') else 'KHÔNG'}, hạn giờ {r.get('timeout_s')} s")
    else:
        text = f"dịch vụ chuyển đổi Office: KHÔNG DÙNG ĐƯỢC ({r.get('code')}) — {r.get('message')}"
    ctx.out(r, text)
    return 0 if r.get("ok") else 1


def plist_for(allow_users: str | None) -> dict[str, Any]:
    args = [sys.executable, "-m", "cfharness", "office", "serve"]
    if allow_users:
        args += ["--allow-users", allow_users]
    logp = str(Path.home() / "Library" / "Logs" / "cfharness-office.log")
    return {"Label": LABEL, "ProgramArguments": args, "RunAtLoad": True, "KeepAlive": True, "ProcessType": "Interactive",
            "LimitLoadToSessionType": "Aqua", "StandardOutPath": logp, "StandardErrorPath": logp, "ThrottleInterval": 30}


def cmd_install_agent(ctx: Any) -> int:
    from .protocol import default_socket

    a = ctx.args
    if sys.platform != "darwin":
        print("chỉ cần trên macOS (LibreOffice Linux chạy headless thật) — chạy `cfharness office serve` bằng systemd user nếu muốn")
        return 1
    uid = os.getuid()
    dest = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    data = plistlib.dumps(plist_for(a.allow_users))
    shared = default_socket().parent.parent
    gui = subprocess.run(["launchctl", "print", f"gui/{uid}"], capture_output=True).returncode == 0
    notes = []
    if not gui:
        notes.append("CẢNH BÁO: bạn không có phiên đăng nhập GUI (gui/%d) — dịch vụ phải chạy dưới user đang đăng nhập console" % uid)
    if not os.access(shared, os.W_OK):
        notes.append(f"thư mục chung {shared} không ghi được — tạo trước: sudo mkdir -p {shared}/office && sudo chown {os.environ.get('USER', '$USER')} "
                     f"{shared}/office && sudo chmod 755 {shared}/office")
    if not a.write:
        print(f"# {dest}\n{data.decode()}")
        print(f"# nạp:  launchctl bootstrap gui/{uid} {dest}")
        print(f"# kiểm: cfharness office status   ·  log: ~/Library/Logs/cfharness-office.log")
        for n in notes:
            print(f"# {n}")
        return 0
    if not gui:
        print(notes[0], file=sys.stderr)
        return 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True)
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(dest)], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"launchctl bootstrap lỗi: {r.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"đã ghi {dest} và nạp {LABEL}. Kiểm: cfharness office status")
    for n in notes:
        print(n)
    return 0
