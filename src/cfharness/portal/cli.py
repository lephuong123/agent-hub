"""CLI `cfharness portal serve|settings|secret` (plan-studio-portal §2.2, S3).

- `serve --realm X` — dịch vụ web cổng của hệ (LaunchDaemon `com.cfharness.portal.<hệ>`, user dịch vụ `_cfh_p<id>`), CHỈ loopback.
- `settings show|set` — cấu hình không bí mật của cổng (Google client_id, SMTP host/port/user/from/tls, Turnstile site key, link điều khoản)
  trong bảng `settings` của portal.db. Ghi cần portal DỪNG (portal.db một writer — `PortalBusy`). Trang cài đặt hệ trên web là S6b.
- `secret set <tên>` — giá trị bí mật (`google.client_secret`, `smtp.password`, `turnstile.secret`) đọc từ STDIN vào vault của hệ (0600),
  không bao giờ qua argv/DB/log. Gmail: `smtp.host=smtp.gmail.com`, `smtp.port=587`, `smtp.tls=starttls`, `smtp.user=<gmail>`,
  `smtp.password` = "mật khẩu ứng dụng" 16 ký tự (Tài khoản Google → Bảo mật → Xác minh 2 bước → Mật khẩu ứng dụng).

Lệnh chỉ người (`portal` ∈ `guard.classifier.HUB_HUMAN_ONLY_CLI`) và chỉ hiện với root / user dịch vụ của hệ (như `realm`).
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    from ..realm.cli import cli_visible

    if not cli_visible():
        return
    p = sub.add_parser("portal", help="cổng đăng nhập của hệ (web loopback sau tunnel của hệ)", parents=[common])
    ps = p.add_subparsers(dest="portal_action", required=True)
    sv = ps.add_parser("serve", help="chạy web cổng của hệ (chỉ loopback)", parents=[common])
    sv.add_argument("--realm", required=True)
    sv.add_argument("--port", type=int, default=None, help="mặc định portal_port của hệ")
    sv.add_argument("--host", default="127.0.0.1", help="chỉ địa chỉ loopback")
    st = ps.add_parser("settings", help="xem/đặt cấu hình không bí mật của cổng (portal phải dừng khi ghi)", parents=[common])
    st.add_argument("settings_action", choices=("show", "set"))
    st.add_argument("--realm", required=True)
    st.add_argument("key", nargs="?")
    st.add_argument("value", nargs="?")
    se = ps.add_parser("secret", help="đặt giá trị bí mật (đọc từ stdin) vào vault của hệ", parents=[common])
    se.add_argument("secret_action", choices=("set", "rm", "status"))
    se.add_argument("--realm", required=True)
    se.add_argument("name", nargs="?")
    p.set_defaults(fn=cmd_portal)


def cmd_portal(ctx: Any) -> int:
    from ..realm.config import RealmConfigError, load

    a = ctx.args
    try:
        cfg = load(a.realm)
    except RealmConfigError as e:
        print(f"lỗi cấu hình hệ: {e}", file=sys.stderr)
        return 2
    if a.portal_action == "serve":
        return _serve(cfg, a)
    if a.portal_action == "settings":
        return _settings(ctx, cfg, a)
    return _secret(cfg, a)


def _serve(cfg: Any, a: Any) -> int:
    import uvicorn

    from ..logs import setup_process_logging
    from ..realm.paths import RealmPaths
    from ..realm.store import PortalBusy, PortalStore
    from .app import create_app
    from .service import PortalService

    if a.host not in LOOPBACK_HOSTS:
        print("portal chỉ nghe trên loopback (tunnel của hệ đưa traffic vào)", file=sys.stderr)
        return 2
    paths = RealmPaths.of(cfg.id)
    setup_process_logging(paths.root / "logs", "portal", "portal.jsonl")
    try:
        store = PortalStore.open(paths)
    except PortalBusy as e:
        print(f"portal.db đang có tiến trình khác giữ: {e}", file=sys.stderr)
        return 1
    svc = PortalService(cfg, store)
    app = create_app(svc)
    try:
        uvicorn.run(app, host=a.host, port=a.port or cfg.portal_port, log_level="warning", proxy_headers=False, server_header=False,
                    access_log=False)
    finally:
        store.close()
    return 0


def _settings(ctx: Any, cfg: Any, a: Any) -> int:
    from ..realm.paths import RealmPaths
    from ..realm.store import PortalBusy, PortalStore
    from .service import SECRET_NAMES, SETTINGS_SAFE

    paths = RealmPaths.of(cfg.id)
    if a.settings_action == "show":
        store = PortalStore.open(paths, writer=False)
        try:
            from ..admind.vault import Vault

            v = Vault(paths.vault)
            data = {k: store.get_setting(k) for k in SETTINGS_SAFE} | {n: ("đã đặt" if v.has(n) else "chưa đặt") for n in SECRET_NAMES}
        finally:
            store.close()
        if getattr(a, "json", False):
            print(json.dumps(data, ensure_ascii=False, indent=1))
        else:
            for k, val in data.items():
                print(f"{k}: {'' if val is None else val}")
        return 0
    if a.key not in SETTINGS_SAFE:
        print(f"khoá không hợp lệ — chọn: {', '.join(SETTINGS_SAFE)} (giá trị bí mật: `portal secret set`)", file=sys.stderr)
        return 2
    val: Any = a.value
    if a.key == "smtp.port":
        try:
            val = int(a.value)
        except (TypeError, ValueError):
            print("smtp.port phải là số", file=sys.stderr)
            return 2
    elif a.key == "smtp.tls" and a.value not in ("starttls", "ssl"):
        print("smtp.tls: starttls | ssl", file=sys.stderr)
        return 2
    elif a.key in ("terms.url", "privacy.url") and a.value and not str(a.value).startswith("https://"):
        print("link phải là https://", file=sys.stderr)
        return 2
    try:
        store = PortalStore.open(paths)
    except PortalBusy:
        print("portal đang chạy — dừng portal rồi đặt lại (trang cài đặt trên web có ở bản sau)", file=sys.stderr)
        return 1
    try:
        store.set_setting(a.key, val if val not in ("", None) else None, by="cli")
        store.audit(op="portal.setting", outcome="ok", actor="cli", target=a.key)
    finally:
        store.close()
    print(f"đã đặt {a.key}")
    return 0


def _secret(cfg: Any, a: Any) -> int:
    from ..admind.vault import Vault
    from ..realm.paths import RealmPaths
    from .service import SECRET_NAMES

    v = Vault(RealmPaths.of(cfg.id).vault)
    if a.secret_action == "status":
        for n in SECRET_NAMES:
            print(f"{n}: {'đã đặt' if v.has(n) else 'chưa đặt'}")
        return 0
    if a.name not in SECRET_NAMES:
        print(f"tên không hợp lệ — chọn: {', '.join(SECRET_NAMES)}", file=sys.stderr)
        return 2
    if a.secret_action == "rm":
        v.delete(a.name)
        print(f"đã gỡ {a.name}")
        return 0
    if sys.stdin.isatty():
        import getpass

        val = getpass.getpass(f"{a.name}: ")
    else:
        val = sys.stdin.readline()
    val = val.strip()
    if not val or len(val) > 4096:
        print("giá trị rỗng hoặc quá dài", file=sys.stderr)
        return 2
    v.set(a.name, val)
    print(f"đã đặt {a.name} (portal đang chạy tự đọc lại ở lần dùng tới)")
    return 0
