"""Cài đặt một hệ lên máy (plan-studio-portal §2.1): user dịch vụ ẩn `_cfh_p<id>`, nhóm Studio `cfh-realm-<id>`, thư mục dữ liệu 0700,
LaunchDaemon portal (`com.cfharness.portal.<id>`, user dịch vụ) + tunnel riêng (`com.cfharness.tunnel.<id>`, root, cloudflared).

THUẦN ngoài `apply`: dựng plist + danh sách lệnh (in ra mặc định, giống `admind install`); `apply` (root) mới chạy. Portal chạy bản cài
dùng chung `/opt/cfharness` (root-owned) — không bao giờ chạy code trong thư mục user ghi được.
"""

from __future__ import annotations

import plistlib
from pathlib import Path
from typing import Callable

from ..systems.autostart import LAUNCH_DAEMONS_DIR, SYSTEM_PREFIX
from .config import RealmConfig
from .paths import RealmPaths

PROGRAM = f"{SYSTEM_PREFIX}/bin/cfharness"
PATH_ENV = f"{SYSTEM_PREFIX}/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
CLOUDFLARED = "/opt/homebrew/bin/cloudflared"
LOG_DIR = "/var/log"


def portal_plist(cfg: RealmConfig, program: str = PROGRAM) -> bytes:
    data = str(RealmPaths.of(cfg.id).root)
    return plistlib.dumps({
        "Label": cfg.portal_label,
        "UserName": cfg.service_user,
        "GroupName": cfg.service_user,
        "ProgramArguments": [program, "portal", "serve", "--realm", cfg.id, "--port", str(cfg.portal_port), "--host", "127.0.0.1"],
        "EnvironmentVariables": {"PATH": PATH_ENV, "HOME": data},
        "WorkingDirectory": data,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "Umask": 0o077,
        "StandardOutPath": f"{LOG_DIR}/cfharness-portal-{cfg.id}.log",
        "StandardErrorPath": f"{LOG_DIR}/cfharness-portal-{cfg.id}.log",
    })


def tunnel_plist(cfg: RealmConfig, cloudflared: str = CLOUDFLARED) -> bytes:
    """Tunnel RIÊNG của hệ (Q4) — tách khỏi tunnel `cfharness` chung. Root (giống `com.cfharness.tunnel` hiện có)."""
    return plistlib.dumps({
        "Label": cfg.tunnel_label,
        "ProgramArguments": [cloudflared, "tunnel", "--no-autoupdate", "--config", cfg.ingress_path, "run", cfg.tunnel_id],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "StandardOutPath": f"{LOG_DIR}/cfharness-tunnel-{cfg.id}.log",
        "StandardErrorPath": f"{LOG_DIR}/cfharness-tunnel-{cfg.id}.log",
    })


def ingress_template(cfg: RealmConfig) -> str:
    """File ingress ban đầu của tunnel hệ: host portal → portal loopback; Studio do admind thêm dần (realm.studio_create)."""
    cred = f"/etc/cfharness/tunnels/{cfg.tunnel_id}.json"
    return (f"tunnel: {cfg.tunnel_id}\ncredentials-file: {cred}\ningress:\n"
            f"  - hostname: {cfg.portal_host}\n    service: http://127.0.0.1:{cfg.portal_port}\n"
            "  - service: http_status:404\n")


def service_user_cmds(cfg: RealmConfig) -> list[list[str]]:
    if not cfg.service_uid:
        raise ValueError("cấu hình hệ thiếu service_uid (UID < 500, chưa dùng — vd 413 cho tt, 414 cho cc)")
    u, uid = cfg.service_user, str(cfg.service_uid)
    data = str(RealmPaths.of(cfg.id).root)
    return [
        ["dscl", ".", "-create", f"/Users/{u}"],
        ["dscl", ".", "-create", f"/Users/{u}", "UniqueID", uid],
        ["dscl", ".", "-create", f"/Users/{u}", "PrimaryGroupID", uid],
        ["dscl", ".", "-create", f"/Users/{u}", "UserShell", "/usr/bin/false"],
        ["dscl", ".", "-create", f"/Users/{u}", "NFSHomeDirectory", "/var/empty"],
        ["dscl", ".", "-create", f"/Users/{u}", "RealName", f"cfharness portal {cfg.id}"],
        ["dscl", ".", "-create", f"/Users/{u}", "IsHidden", "1"],
        ["dscl", ".", "-create", f"/Groups/{u}"],
        ["dscl", ".", "-create", f"/Groups/{u}", "PrimaryGroupID", uid],
        # nhóm của user Studio thuộc hệ (không phải nhóm của user dịch vụ)
        ["dseditgroup", "-o", "create", "-r", f"cfharness Studio {cfg.id}", cfg.group],
        ["mkdir", "-p", data, f"{data}/vault"],
        ["chown", "-R", f"{u}:{u}", data],
        ["chmod", "700", data, f"{data}/vault"],
    ]


def plan(cfg: RealmConfig, *, directory: Path = LAUNCH_DAEMONS_DIR) -> dict[str, object]:
    pp = directory / f"{cfg.portal_label}.plist"
    tp = directory / f"{cfg.tunnel_label}.plist"
    cmds = [*service_user_cmds(cfg),
            ["mkdir", "-p", str(Path(cfg.ingress_path).parent)],
            ["install", "-m", "0644", "-o", "root", "-g", "wheel", "<ingress.yml>", cfg.ingress_path],
            ["install", "-m", "0644", "-o", "root", "-g", "wheel", "<portal.plist>", str(pp)],
            ["install", "-m", "0644", "-o", "root", "-g", "wheel", "<tunnel.plist>", str(tp)],
            # khoá ký + portal.db: chạy bằng user dịch vụ (writer duy nhất)
            ["sudo", "-u", cfg.service_user, PROGRAM, "realm", "init", cfg.id, "--keys-only"],
            ["launchctl", "bootstrap", "system", str(tp)],
            ["launchctl", "bootstrap", "system", str(pp)]]
    return {"portal_plist": pp, "tunnel_plist": tp, "commands": cmds, "portal": portal_plist(cfg), "tunnel": tunnel_plist(cfg),
            "ingress": ingress_template(cfg)}


def apply(cfg: RealmConfig, runner: Callable[[list[str]], tuple[int, str, str]], *, directory: Path = LAUNCH_DAEMONS_DIR,
          bootstrap_portal: bool = False) -> list[str]:
    """Chạy bằng root. Idempotent: user/nhóm có rồi → dscl/dseditgroup báo lỗi vô hại; plist ghi đè; ingress KHÔNG ghi đè nếu đã có.
    `bootstrap_portal=False` (mặc định ở S1): plist portal được ghi nhưng chưa nạp — lệnh `portal serve` thuộc PR S3."""
    p = plan(cfg, directory=directory)
    out: list[str] = []
    for c in service_user_cmds(cfg):
        rc, _o, e = runner(c)
        out.append(f"{'ok' if rc == 0 else 'bỏ qua'}: {' '.join(c)}" + (f" ({e.strip()[:80]})" if rc else ""))
    ing = Path(cfg.ingress_path)
    ing.parent.mkdir(parents=True, exist_ok=True)
    if not ing.exists():
        ing.write_text(str(p["ingress"]), encoding="utf-8")
        ing.chmod(0o644)
        out.append(f"đã tạo {ing}")
    else:
        out.append(f"giữ nguyên {ing} (đã có)")
    for path, data in ((p["tunnel_plist"], p["tunnel"]), (p["portal_plist"], p["portal"])):
        Path(path).write_bytes(data)  # type: ignore[arg-type]
        Path(path).chmod(0o644)  # type: ignore[arg-type]
    for path, go in ((p["tunnel_plist"], True), (p["portal_plist"], bootstrap_portal)):
        if not go:
            out.append(f"chưa nạp {path} (portal serve có ở bản S3: sudo launchctl bootstrap system {path})")
            continue
        rc, _o, e = runner(["launchctl", "bootstrap", "system", str(path)])
        out.append(f"bootstrap {path}: {'ok' if rc == 0 else e.strip()[:120]}")
    return out
