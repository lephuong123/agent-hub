"""CLI `cfharness realm init|show|admin-create` (plan-studio-portal §2.1, Q13).

Lệnh chỉ người (∈ `guard.classifier.HUB_HUMAN_ONLY_CLI` — agent gõ đều bị chặn) và chỉ hiện với root (sudo trên máy) hoặc user dịch vụ
của hệ (`_cfh_p<id>`) — user thường không thấy (VIS). `init` mặc định CHỈ in kế hoạch; `--write` (root) mới cài. `admin-create` in link
kích hoạt MỘT lần cho quản trị hệ đầu tiên (token chỉ hiện ở đây, DB giữ sha256).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0  # type: ignore[attr-defined]


def _me() -> str:
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name  # type: ignore[attr-defined]
    except (ImportError, KeyError, AttributeError):
        return ""


def cli_visible() -> bool:
    if os.environ.get("CFHARNESS_TESTING") == "1" and os.environ.get("CFHARNESS_TEST_SHOW_ADMIN_CLI") != "0":
        return True
    return _is_root() or _me().startswith("_cfh_p")


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    if not cli_visible():
        return
    r = sub.add_parser("realm", help="hệ cổng đăng nhập + Studio (cấu hình, cài đặt, quản trị hệ đầu tiên)", parents=[common])
    rs = r.add_subparsers(dest="realm_action", required=True)
    ini = rs.add_parser("init", help="kiểm cấu hình hệ, in (hoặc --write: cài) user dịch vụ + LaunchDaemon + portal.db + khoá ký",
                        parents=[common])
    ini.add_argument("realm")
    ini.add_argument("--write", action="store_true", help="cài thật (cần root)")
    ini.add_argument("--bootstrap-portal", action="store_true", help="nạp luôn LaunchDaemon portal (cần bản có `portal serve`)")
    ini.add_argument("--keys-only", action="store_true", help="chỉ tạo/kiểm portal.db + khoá ký (user dịch vụ hoặc root)")
    sh = rs.add_parser("show", help="cấu hình + trạng thái dữ liệu của hệ (không có secret)", parents=[common])
    sh.add_argument("realm", nargs="?")
    ac = rs.add_parser("admin-create", help="tạo quản trị hệ — in link kích hoạt MỘT lần (hạn 24 giờ)", parents=[common])
    ac.add_argument("realm")
    ac.add_argument("--email")
    ac.add_argument("--username")
    ac.add_argument("--name", required=True)
    r.set_defaults(fn=cmd_realm)


def _out(ctx: Any, obj: Any, text: str) -> None:
    if getattr(ctx, "json", False) or getattr(getattr(ctx, "args", None), "json", False):
        print(json.dumps(obj, ensure_ascii=False, default=str, indent=1))
    else:
        print(text)


def _fix_owner(cfg: Any) -> None:
    """Chạy bằng root: file mới (portal.db, -wal, khoá) phải thuộc user dịch vụ — portal (user dịch vụ) mới ghi được."""
    if not _is_root():
        return
    try:
        import pwd

        pw = pwd.getpwnam(cfg.service_user)
    except (ImportError, KeyError):
        print(f"cảnh báo: chưa có user {cfg.service_user} — chạy `realm init {cfg.id} --write` trước", file=sys.stderr)
        return
    from .paths import RealmPaths

    root = RealmPaths.of(cfg.id).root
    for dirpath, dirnames, filenames in os.walk(root):
        for n in [dirpath, *(os.path.join(dirpath, x) for x in dirnames + filenames)]:
            try:
                os.lchown(n, pw.pw_uid, pw.pw_gid)  # type: ignore[attr-defined]
            except OSError as e:
                print(f"cảnh báo: chown {n}: {e.strerror}", file=sys.stderr)


def _can_write_data() -> bool:
    from .paths import testing

    return testing() or _is_root() or _me().startswith("_cfh_p")


def cmd_realm(ctx: Any) -> int:
    from .config import RealmConfigError, load, load_all, template
    from .paths import RealmPaths, realms_dir

    a = ctx.args
    act = a.realm_action
    try:
        if act == "show" and not a.realm:
            cfgs = load_all(strict=False)
            _out(ctx, {k: v.public() for k, v in cfgs.items()},
                 "\n".join(f"{k}: {v.display_name} — {v.portal_host} (zone {v.zone})" for k, v in cfgs.items()) or
                 f"chưa có hệ nào trong {realms_dir()}")
            return 0
        try:
            cfg = load(a.realm)
        except RealmConfigError as e:
            if act == "init" and "không có cấu hình" in str(e):
                print(f"Chưa có cấu hình hệ. Tạo file sau (root:wheel 0644) rồi chạy lại:\n\n{template(a.realm)}", file=sys.stderr)
                return 1
            raise
        load_all(strict=False)  # kiểm chéo: hệ này không chồng zone/cổng/tunnel với hệ khác
    except RealmConfigError as e:
        print(f"lỗi cấu hình hệ: {e}", file=sys.stderr)
        return 2
    paths = RealmPaths.of(cfg.id)
    if act == "init":
        return _init(ctx, cfg, paths)
    if act == "show":
        return _show(ctx, cfg, paths)
    if act == "admin-create":
        return _admin_create(ctx, cfg, paths)
    return 2


def _keys(cfg: Any, paths: Any) -> dict[str, Any]:
    from .keys import ensure_handoff_key
    from .store import PortalStore

    with PortalStore.open(paths) as st:
        ver = st.version()
    k = ensure_handoff_key(paths)
    _fix_owner(cfg)
    return {"db_version": ver, **k}


def _init(ctx: Any, cfg: Any, paths: Any) -> int:
    from . import install
    from .store import PortalBusy

    a = ctx.args
    if a.keys_only:
        if not _can_write_data():
            print(f"lỗi: --keys-only chạy bằng root hoặc user {cfg.service_user}", file=sys.stderr)
            return 2
        try:
            r = _keys(cfg, paths)
        except PortalBusy as e:
            print(f"lỗi: {e}", file=sys.stderr)
            return 1
        _out(ctx, r, f"portal.db v{r['db_version']} · khoá ký handoff {'mới tạo' if r['created'] == 'yes' else 'đã có'} · "
                     f"kid {r['kid']}\nkhoá công khai: {r['public_key']}")
        return 0
    if not a.write:
        p = install.plan(cfg)
        print(f"# Hệ {cfg.id} — {cfg.display_name} ({cfg.portal_host})")
        print(f"# {cfg.ingress_path}\n{p['ingress']}")
        print(f"# {p['tunnel_plist']}\n{p['tunnel'].decode()}\n# {p['portal_plist']}\n{p['portal'].decode()}")  # type: ignore[union-attr]
        print("# lệnh (chạy bằng sudo, hoặc `sudo cfharness realm init " + cfg.id + " --write`):")
        for c in p["commands"]:  # type: ignore[attr-defined]
            print("sudo " + " ".join(c) if c[0] != "sudo" else " ".join(c))
        return 0
    if not _is_root():
        print("lỗi: --write cần root (sudo)", file=sys.stderr)
        return 2
    from ..admin_users import _default_runner

    for line in install.apply(cfg, _default_runner, bootstrap_portal=a.bootstrap_portal):
        print(line)
    try:
        r = _keys(cfg, paths)
    except PortalBusy as e:
        print(f"lỗi: {e}", file=sys.stderr)
        return 1
    print(f"portal.db v{r['db_version']} · khoá ký kid {r['kid']} · khoá công khai {r['public_key']}")
    print(f"Tiếp theo: sudo cfharness realm admin-create {cfg.id} --email <email> --name \"<Họ tên>\"")
    return 0


def _show(ctx: Any, cfg: Any, paths: Any) -> int:
    from .keys import key_id, read_public
    from .store import PortalStore, StoreError

    info: dict[str, Any] = {"config": cfg.public(), "data_dir": str(paths.root)}
    pub = read_public(paths)
    info["public_key"] = pub
    info["kid"] = key_id(pub) if pub else None
    try:
        st = PortalStore.open(paths, writer=False)
    except (StoreError, OSError) as e:
        info["db"] = {"error": str(e)[:200]}
    else:
        try:
            info["db"] = {"version": st.version(), **st.counts(), "audit": st.audit_verify()}
        finally:
            st.close()
    db = info["db"]
    lines = [f"Hệ {cfg.id}: {cfg.display_name}", f"  cổng: {cfg.portal_origin} (loopback :{cfg.portal_port}) · zone {cfg.zone}",
             f"  tunnel {cfg.tunnel_name} ({cfg.tunnel_id}) · ingress {cfg.ingress_path}",
             f"  cổng Studio {cfg.port_range[0]}..{cfg.port_range[1]} · nhóm {cfg.group} · user dịch vụ {cfg.service_user}",
             f"  khoá ký: {'kid ' + info['kid'] if pub else 'chưa có (realm init --write)'}"]
    if "error" in db:
        lines.append(f"  portal.db: không đọc được ({db['error']})")
    else:
        au = db["audit"]
        lines.append(f"  portal.db v{db['version']}: {db['accounts']} tài khoản ({db['realm_admins']} quản trị hệ), {db['studios']} Studio, "
                     f"audit {au['rows']} dòng — chuỗi {'nguyên vẹn' if au['ok'] else 'GÃY (' + au['reason'] + ')'}")
    _out(ctx, info, "\n".join(lines))
    return 0


def _admin_create(ctx: Any, cfg: Any, paths: Any) -> int:
    from .store import PortalBusy, PortalStore, StoreError

    a = ctx.args
    if not _can_write_data():
        print(f"lỗi: cần root (sudo) hoặc user {cfg.service_user} — thao tác chỉ chạy trên chính máy chủ", file=sys.stderr)
        return 2
    if not a.email and not a.username:
        print("lỗi: cần --email hoặc --username", file=sys.stderr)
        return 2
    try:
        with PortalStore.open(paths) as st:
            acct, token = st.create_realm_admin(email=a.email, username=a.username, name=a.name, by="cli:" + (_me() or "root"),
                                                ip="local")
    except PortalBusy as e:
        print(f"lỗi: {e}", file=sys.stderr)
        return 1
    except StoreError as e:
        print(f"lỗi: {e}", file=sys.stderr)
        return 1
    _fix_owner(cfg)
    url = f"{cfg.portal_origin}/admin/activate?t={token}"
    _out(ctx, {"account": acct, "activation_url": url},
         f"Đã tạo quản trị hệ {cfg.id}: {acct.get('email') or acct.get('username')} ({acct.get('id')})\n"
         f"Link kích hoạt (dùng MỘT lần, hạn 24 giờ — đặt mật khẩu + TOTP; link này không hiện lại):\n  {url}")
    return 0
