"""RPC + CLI `studio.*` (plan-studio-portal S2). Mọi method ∈ `auth.HUMAN_ONLY`, không ở MANAGER_ALLOWED; ghi = `MUTATING_STUDIO` (tự bọc audit).

- `studio.me` (S6) — vai trò + bảng khả năng của người đang gọi (phiên web qua cổng) cho template; `studio.chat_pair_me {platform}` /
  `studio.chat_unpair` — ghép nối Telegram/Slack CÁ NHÂN (`chat_links.py`, khả năng `chat`).
- `studio.status` — chế độ đăng nhập, hệ, khoá đã đặt?, hub_id, seq sổ thành viên/entitlements (đọc, không bí mật).
- `studio.portal_login {token, host}` — CHỈ tiến trình web (token loại `web`); token bị gỡ trước audit.
- `studio.members_sync {seq, members}`, `studio.entitlements_sync {seq, entitlements}`, `studio.sessions_revoke {account_id}` — CHỈ CLI
  của người trên máy (admind: `sudo -u <user> cfharness studio members-sync --file -`), `service.require_machine_admin`.

CLI `cfharness studio status|members-sync|entitlements-sync|sessions-revoke` ∈ `HUB_HUMAN_ONLY_CLI` (agent gõ đều bị chặn).
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..daemon import Daemon

READ_STUDIO = ("studio.status", "studio.me")
MUTATING_STUDIO = ("studio.portal_login", "studio.members_sync", "studio.entitlements_sync", "studio.sessions_revoke", "studio.chat_pair_me",
                   "studio.chat_unpair")
HUMAN_ONLY_STUDIO = (*READ_STUDIO, *MUTATING_STUDIO)


def register_rpc(daemon: "Daemon") -> None:
    from ..mcp_server.rpc import wrap_with_audit

    svc = daemon.hub.studio  # type: ignore[attr-defined]
    methods: dict[str, Any] = {
        "studio.status": svc.status,
        "studio.portal_login": svc.portal_login,
        "studio.members_sync": svc.members_sync,
        "studio.entitlements_sync": svc.entitlements_sync,
        "studio.sessions_revoke": svc.sessions_revoke,
        "studio.me": svc.me,
        "studio.chat_pair_me": svc.chat_pair_me,
        "studio.chat_unpair": svc.chat_unpair,
    }
    for name in MUTATING_STUDIO:
        methods[name] = wrap_with_audit(daemon.hub, name, methods[name])
    daemon.methods.update(methods)
    try:
        svc.sync_revoked_file()
    except Exception:  # best-effort: file thu hồi cho web dựng lại ở lần thu hồi sau; hub_state vẫn chặn token cũ
        import logging

        logging.getLogger("cfharness.studio").warning("không dựng lại được file thu hồi phiên", exc_info=True)


# ---------------------------------------------------------------------------- CLI
def _read_json(src: str) -> Any:
    raw = sys.stdin.read() if src == "-" else open(src, encoding="utf-8").read()  # noqa: SIM115
    try:
        return json.loads(raw)
    except ValueError as e:
        raise SystemExit(f"lỗi: JSON không hợp lệ — {e}") from None


def cmd_status(ctx: Any) -> int:
    r = ctx.call("studio.status", {})
    lines = [f"Chế độ đăng nhập: {r['login_mode']}" + (f" (hệ {r['realm']}, cổng {r['portal_origin'] or '—'})" if r["login_mode"] == "portal" else ""),
             f"Khoá cổng: {'đã đặt' if r['pubkey_set'] else 'chưa đặt'} · hub_id {r['hub_id']}",
             f"Sổ thành viên: seq {r['roster_seq']}, {r['members']} người · entitlements seq {r['entitlements_seq'] or '—'} · thu hồi {r['revoked']}"]
    ctx.out(r, "\n".join(lines))
    return 0


def _src(ctx: Any) -> str:
    return "-" if getattr(ctx.args, "stdin", False) else ctx.args.file


def cmd_members(ctx: Any) -> int:
    d = _read_json(_src(ctx))
    seq = (d.get("seq") if d.get("seq") is not None else d.get("roster_seq")) if isinstance(d, dict) else None
    r = ctx.call("studio.members_sync", {"seq": seq, "members": d.get("members")} if isinstance(d, dict) else {})
    ctx.out(r, f"đã nhận sổ thành viên seq {r['seq']} ({r['members']} người)" + (f"; thu hồi phiên: {', '.join(r['revoked'])}" if r["revoked"] else ""))
    return 0


def cmd_entitlements(ctx: Any) -> int:
    d = _read_json(_src(ctx))
    if isinstance(d, dict) and d.get("entitlements") is None and ("studio" in d or "people" in d):
        d = {"seq": d.get("seq"), "entitlements": {"studio": d.get("studio") or {}, "people": d.get("people") or {}}}
    r = ctx.call("studio.entitlements_sync", {"seq": d.get("seq"), "entitlements": d.get("entitlements")} if isinstance(d, dict) else {})
    ctx.out(r, f"đã ghi entitlements seq {r['seq']} ({r['keys']} khoá)")
    return 0


def cmd_revoke(ctx: Any) -> int:
    r = ctx.call("studio.sessions_revoke", {"account_id": ctx.args.account_id})
    ctx.out(r, f"đã thu hồi mọi phiên hub của {r['account_id']}")
    return 0


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    sp = sub.add_parser("studio", help="Studio qua cổng đăng nhập: trạng thái, sổ thành viên, entitlements, thu hồi phiên — chỉ chủ máy chạy hub",
                        parents=[common])
    ss = sp.add_subparsers(dest="studio_cmd", required=True)
    ss.add_parser("status", help="chế độ đăng nhập + sổ thành viên", parents=[common]).set_defaults(fn=cmd_status)
    m = ss.add_parser("members-sync", help="nhận sổ thành viên {seq, members[{account_id, role}]} (JSON)", parents=[common])
    m.add_argument("--file", default="-", help="tệp JSON hoặc - (stdin)")
    m.add_argument("--stdin", action="store_true", help="đọc JSON từ stdin (admind) — như --file -")
    m.set_defaults(fn=cmd_members)
    e = ss.add_parser("entitlements-sync", help="ghi entitlements {seq, entitlements} (JSON) vào policy/entitlements.json", parents=[common])
    e.add_argument("--file", default="-", help="tệp JSON hoặc - (stdin)")
    e.add_argument("--stdin", action="store_true", help="đọc JSON từ stdin (admind) — như --file -")
    e.set_defaults(fn=cmd_entitlements)
    r = ss.add_parser("sessions-revoke", help="thu hồi mọi phiên hub của một tài khoản cổng", parents=[common])
    r.add_argument("account_id")
    r.set_defaults(fn=cmd_revoke)


__all__ = ["HUMAN_ONLY_STUDIO", "MUTATING_STUDIO", "READ_STUDIO", "add_parsers", "register_rpc"]
