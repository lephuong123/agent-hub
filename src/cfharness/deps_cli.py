"""CLI `cfharness deps ensure|detach|status|gc` (deps_cache.py) và `cfharness slot run|status` (slots.py).

Chạy CỤC BỘ, không gọi daemon (agent gọi từ Bash trong run; daemon không cần sống). Agent ĐƯỢC dùng `deps ensure|detach|status`
và `slot run|status`; guard phân loại lệnh bên trong `slot run --` như chính lệnh đó (guard/classifier.py `unwrap`).
"""

from __future__ import annotations

import argparse
import time
from typing import Any


def _config(ctx: Any) -> Any:
    from .config import HubConfig

    return HubConfig(ctx.paths.config)


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    d = sub.add_parser("deps", help="node_modules dùng chung theo lockfile: ensure (liên kết/cài một lần), detach, status, gc",
                       parents=[common])
    ds = d.add_subparsers(dest="deps_cmd", required=True)
    en = ds.add_parser("ensure", help="node_modules khớp lockfile: dùng bản cài trong cache, chưa có thì cài một lần rồi cache lại",
                       parents=[common])
    en.add_argument("path", nargs="?", default=".", help="thư mục dự án (mặc định: thư mục hiện tại)")
    en.add_argument("--replace", action="store_true", help="node_modules riêng không khớp lockfile / cài dở: thay bằng bản đúng "
                    "(bản cũ được chuyển ra ngoài repo rồi tự xoá; cài lỗi thì trả lại)")
    en.set_defaults(fn=cmd_ensure)
    dt = ds.add_parser("detach", help="gỡ liên kết node_modules tới cache (không xoá cache)", parents=[common])
    dt.add_argument("path", nargs="?", default=".")
    dt.set_defaults(fn=cmd_detach)
    st = ds.add_parser("status", help="trạng thái node_modules + cache của một thư mục, hoặc danh sách cache (--all)", parents=[common])
    st.add_argument("path", nargs="?", default=".")
    st.add_argument("--all", action="store_true", help="liệt kê mọi mục trong cache")
    st.set_defaults(fn=cmd_status)
    g = ds.add_parser("gc", help="xoá mục cache không còn liên kết và lâu không dùng", parents=[common])
    g.add_argument("--older-than-days", type=float, default=14.0)
    g.add_argument("--dry-run", action="store_true")
    g.set_defaults(fn=cmd_gc)

    s = sub.add_parser("slot", help="giới hạn lệnh nặng chạy cùng lúc: slot run -- <lệnh>, slot status", parents=[common])
    ss = s.add_subparsers(dest="slot_cmd", required=True)
    r = ss.add_parser("run", help="chạy lệnh khi có slot trống (workspace.heavy.slots); hết slot thì chờ", parents=[common])
    r.add_argument("argv", nargs=argparse.REMAINDER, help="-- <lệnh> [đối số…]")
    r.set_defaults(fn=cmd_slot_run)
    sst = ss.add_parser("status", help="slot đang bị giữ (pid, lệnh, thư mục, từ lúc nào) và hàng chờ", parents=[common])
    sst.set_defaults(fn=cmd_slot_status)


def cmd_ensure(ctx: Any) -> int:
    from . import deps_cache

    t0 = time.monotonic()
    r = deps_cache.ensure(ctx.args.path, config=_config(ctx), home=ctx.paths.home, replace=ctx.args.replace)
    r["elapsed_s"] = round(time.monotonic() - t0, 1)
    msg = {
        "already": "node_modules đã liên kết đúng bản cài trong cache",
        "linked": "đã liên kết node_modules tới bản cài có sẵn trong cache",
        "installed": "đã cài một lần và đưa vào cache, node_modules liên kết tới đó",
        "own": r.get("note") or "giữ node_modules riêng",
        "local": f"đã cài tại chỗ, không dùng cache ({r.get('reason')})" if r.get("ok")
                 else f"cài tại chỗ lỗi (mã {r.get('exit_code')}) — xem log phía trên",
        "install_failed": f"cài phụ thuộc lỗi (mã {r.get('exit_code')}) — xem log phía trên"
                          + ("; đã trả lại node_modules cũ" if r.get("restored") else ""),
        "incomplete": r.get("note"),
        "busy": r.get("note"),
    }.get(r.get("action"), str(r.get("action")))
    ctx.out(r, f"{msg} · {r['elapsed_s']} s" + (f"\n  → {r['target']}" if r.get("target") else ""))
    return 0 if r.get("ok") else 1


def cmd_detach(ctx: Any) -> int:
    from . import deps_cache

    r = deps_cache.detach(ctx.args.path)
    ctx.out(r, f"đã gỡ liên kết node_modules (→ {r['target']}) — thư mục không còn node_modules" if r["detached"] else r["note"])
    return 0


def cmd_status(ctx: Any) -> int:
    from . import deps_cache

    cfg = _config(ctx)
    if ctx.args.all:
        es = deps_cache.entries(cfg)
        lines = [f"cache: {deps_cache.cache_dir(cfg)} · {len(es)} mục"]
        for e in es:
            age = (time.time() - float(e.get("last_used") or 0)) / 86400
            lines.append(f"  {e['key']}  dùng {age:.1f} ngày trước · {len(e['live_links'])} liên kết · node {e.get('node') or '?'}"
                         f" · từ {e.get('source') or '?'}")
        ctx.out(es, "\n".join(lines))
        return 0
    r = deps_cache.status(ctx.args.path, cfg)
    if not r.get("node"):
        ctx.out(r, "không phải dự án node (không có package.json)")
        return 0
    txt = [f"{r['project']}", f"  lockfile: {r.get('lockfile') or 'KHÔNG CÓ'} · node_modules: {r['node_modules']}"
           + (f" → {r['target']}" if r.get("target") else "")]
    if r.get("uncacheable"):
        txt.append(f"  không cache được: {r['uncacheable']}")
    elif r.get("key"):
        txt.append(f"  khoá {r['key']} · {'đã có trong cache' if r.get('cached') else 'chưa có trong cache'}"
                   + (" · đang dùng" if r.get("current") else ""))
    ctx.out(r, "\n".join(txt))
    return 0


def cmd_gc(ctx: Any) -> int:
    from . import deps_cache

    r = deps_cache.gc(_config(ctx), older_than_days=ctx.args.older_than_days, dry_run=ctx.args.dry_run)
    ctx.out(r, f"{'sẽ xoá' if r['dry_run'] else 'đã xoá'} {len(r['removed'])} mục, giữ {len(r['kept'])}"
            + "".join(f"\n  - {k}" for k in r["removed"])
            + (f"\nnode_modules cũ trong thùng rác: đã xoá {r['trash']['removed']}, còn {r['trash']['left']}"
               if any(r["trash"].values()) else ""))
    return 0


def _slots_n(ctx: Any) -> int:
    from . import slots

    try:
        return int(_config(ctx).get("workspace.heavy.slots") or slots.DEFAULT_SLOTS)
    except (KeyError, TypeError, ValueError):
        return slots.DEFAULT_SLOTS


def cmd_slot_run(ctx: Any) -> int:
    from . import slots

    argv = list(ctx.args.argv or [])
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        raise ValueError("thiếu lệnh: cfharness slot run -- <lệnh> [đối số…]")
    return slots.run(ctx.paths.home, _slots_n(ctx), argv)


def cmd_slot_status(ctx: Any) -> int:
    from . import slots

    n = _slots_n(ctx)
    hs = slots.holders(ctx.paths.home, n)
    lines = [f"{len(hs)}/{n} slot nặng đang bận"] + [f"  #{h['slot']} pid {h.get('pid', '?')} từ {h.get('since', '?')} · "
                                                     f"{str(h.get('label') or '')[:100]} · {h.get('cwd', '')}" for h in hs]
    ws = slots.waiters(ctx.paths.home)
    lines += [f"{len(ws)} lệnh đang chờ (đến trước ở trên)"] if ws else []
    lines += [f"  {k}. pid {w['pid']} · run {w['run'] or '-'}" for k, w in enumerate(ws, 1)]
    ctx.out({"slots": n, "busy": hs, "waiting": ws}, "\n".join(lines))
    return 0
