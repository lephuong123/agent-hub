"""RPC + CLI riêng tư local_only (plan-local-models PR5, privacy.py).

- `privacy.status {agent?}` — chỉ số đếm nhãn + agent/team local_only + cấu hình `data_policy` (không nội dung).
- `privacy.knowledge {agent}` — định danh (không nội dung) tri thức có nhãn của agent: cho hộp thoại hạ mức.
- `privacy.raise {agent|team}` — nâng mức (thêm local_only): người hoặc điều phối viên (MANAGER_ALLOWED).
- `privacy.lower {agent|team, confirm}` — hạ mức: CHỈ người (HUMAN_ONLY, không MANAGER_ALLOWED); nhãn cũ giữ nguyên.
- `privacy.declassify {kind, …}` — giải mật MỘT mục: chỉ người.
- `privacy.reset_knowledge {agent, confirm}` — gỡ tri thức có nhãn của agent qua pipeline (ledger, rollback được): chỉ người.
Mọi ghi bọc audit (`MUTATING_PRIVACY`); service còn `require_human` ở tầng service (lớp 3).
"""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .daemon import Daemon

READ_PRIVACY = ("privacy.status", "privacy.knowledge")
MUTATING_PRIVACY = ("privacy.raise", "privacy.lower", "privacy.declassify", "privacy.reset_knowledge")
# tất cả chỉ người ở cổng RPC; `privacy.raise` thêm MANAGER_ALLOWED (nâng mức = siết, an toàn)
HUMAN_ONLY_PRIVACY = (*READ_PRIVACY, *MUTATING_PRIVACY)


def register_rpc(daemon: "Daemon") -> None:
    from .mcp_server.rpc import wrap_with_audit

    svc = daemon.hub.privacy  # type: ignore[attr-defined]
    methods: dict[str, Any] = {
        "privacy.status": svc.status,
        "privacy.knowledge": lambda p: svc.labelled_knowledge(str(p.get("agent") or "")),
        "privacy.raise": svc.raise_,
        "privacy.lower": svc.lower,
        "privacy.declassify": svc.declassify,
        "privacy.reset_knowledge": svc.reset_knowledge,
    }
    for name in MUTATING_PRIVACY:
        methods[name] = wrap_with_audit(daemon.hub, name, methods[name])
    daemon.methods.update(methods)


# ---------------------------------------------------------------------------- CLI
def _target(a: Any) -> dict[str, Any]:
    return {"team": a.team} if getattr(a, "team", None) else {"agent": a.agent}


def cmd_status(ctx: Any) -> int:
    r = ctx.call("privacy.status", {"agent": ctx.args.agent} if ctx.args.agent else {})
    lab = r.get("labelled") or {}
    lines = [f"Agent local_only: {', '.join(r.get('agents') or []) or '(không)'}", f"Team local_only: {', '.join(r.get('teams') or []) or '(không)'}",
             "Mục mang nhãn: " + ", ".join(f"{k}={v}" for k, v in lab.items() if v) if any(lab.values()) else "Chưa có mục nào mang nhãn"]
    ctx.out(r, "\n".join(lines))
    return 0


def cmd_raise(ctx: Any) -> int:
    r = ctx.call("privacy.raise", _target(ctx.args))
    ctx.out(r, f"đã đặt local_only cho {r['kind']} {r['id']} — session cloud cũ thôi dùng")
    return 0


def cmd_lower(ctx: Any) -> int:
    a = ctx.args
    tgt = _target(a)
    ident = a.team or a.agent
    if not a.yes:
        import sys

        print(f"Gỡ local_only của {ident}: run MỚI có thể chạy trên Claude cloud. Dữ liệu cũ vẫn giữ nhãn (không gửi lên cloud) cho tới khi "
              "bạn giải mật từng mục hoặc đặt lại tri thức agent.", file=sys.stderr)
        if input(f"Gõ lại '{ident}' để xác nhận: ").strip() != ident:
            print("đã huỷ", file=sys.stderr)
            return 1
    r = ctx.call("privacy.lower", {**tgt, "confirm": ident})
    kept = {k: v for k, v in (r.get("labels_kept") or {}).items() if v}
    ctx.out(r, f"đã gỡ local_only của {ident}; nhãn cũ giữ nguyên: {kept or '(không có)'}")
    return 0


def cmd_declassify(ctx: Any) -> int:
    a = ctx.args
    p: dict[str, Any] = {"kind": a.kind}
    for k in ("id", "scope", "owner", "name", "store", "entry_sha"):
        if getattr(a, k, None):
            p[k] = getattr(a, k)
    r = ctx.call("privacy.declassify", p)
    msg = f"đã giải mật {r['kind']} {r['ref']}"
    if r.get("still_labelled"):
        msg += f" — NHƯNG {r.get('note') or 'mục này vẫn mang nhãn thừa kế'}"
    ctx.out(r, msg)
    return 0


def cmd_reset(ctx: Any) -> int:
    a = ctx.args
    if not a.yes:
        if input(f"Gỡ MỌI tri thức có nhãn local_only của agent {a.agent}? Gõ lại '{a.agent}': ").strip() != a.agent:
            return 1
    r = ctx.call("privacy.reset_knowledge", {"agent": a.agent, "confirm": a.agent})
    ctx.out(r, f"memory {r['memory_entries']} mục · skill {len(r['skills'])} · graph {r['graph_facts']} fact"
            + (f" · lỗi: {'; '.join(r['errors'])}" if r.get("errors") else ""))
    return 0


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    pp = sub.add_parser("privacy", help="riêng tư local_only: trạng thái, nâng/hạ mức, giải mật, đặt lại tri thức — chỉ người", parents=[common])
    ps = pp.add_subparsers(dest="privacy_cmd", required=True)
    s = ps.add_parser("status", help="số mục mang nhãn + agent/team local_only", parents=[common])
    s.add_argument("--agent", default=None)
    s.set_defaults(fn=cmd_status)
    for name, fn, hlp in (("raise", cmd_raise, "đặt local_only cho agent/team"), ("lower", cmd_lower, "gỡ local_only (nhãn cũ giữ nguyên)")):
        x = ps.add_parser(name, help=hlp, parents=[common])
        g = x.add_mutually_exclusive_group(required=True)
        g.add_argument("--agent")
        g.add_argument("--team")
        if name == "lower":
            x.add_argument("--yes", action="store_true", help="bỏ hỏi lại (đã xác nhận)")
        x.set_defaults(fn=fn)
    d = ps.add_parser("declassify", help="giải mật một mục (run/session/task/comment/question/approval/skill/memory_entry/graph_*)", parents=[common])
    d.add_argument("kind")
    d.add_argument("--id")
    d.add_argument("--scope")
    d.add_argument("--owner")
    d.add_argument("--name")
    d.add_argument("--store", choices=["memory", "user"])
    d.add_argument("--entry-sha", dest="entry_sha")
    d.set_defaults(fn=cmd_declassify)
    r = ps.add_parser("reset-knowledge", help="gỡ tri thức có nhãn của agent (qua ledger, rollback được)", parents=[common])
    r.add_argument("agent")
    r.add_argument("--yes", action="store_true")
    r.set_defaults(fn=cmd_reset)


__all__ = ["READ_PRIVACY", "MUTATING_PRIVACY", "HUMAN_ONLY_PRIVACY", "register_rpc", "add_parsers"]
