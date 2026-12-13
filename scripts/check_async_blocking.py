#!/usr/bin/env python3
"""Kiểm lời gọi CHẶN event loop viết thẳng trong hàm `async def` của `src/cfharness` — chỉ stdlib, dựa trên AST.

    python3 scripts/check_async_blocking.py            # in mọi vi phạm (path:line hàm lời_gọi) + tổng
    python3 scripts/check_async_blocking.py --check    # mã thoát 1 nếu (file, hàm) nào TĂNG so với baseline (hoặc hàm mới vi phạm)
    python3 scripts/check_async_blocking.py --update   # ghi lại scripts/async_blocking_baseline.txt

Vì sao: daemon là MỘT event loop; truy vấn SQLite hay tiến trình `git` chạy đồng bộ trong đó làm đứng cả hub (chat, web, Telegram)
— faults.log 2026-12-07: 508 lần đứng 15–136 s, gần hết từ vòng nền gọi `store.conn`/`subprocess` thẳng trên loop.
Cách đúng: đọc qua `await store.read(fn, …)` (luồng đọc, kết nối `mode=ro`); việc hệ tệp/tiến trình qua `await asyncio.to_thread(…)`;
ghi DB ngắn, theo lô, nhường loop (`await asyncio.sleep(0)`) giữa các lô.

Vi phạm = trong thân một `async def` (không tính hàm/lambda lồng bên trong):
  - `<x>.conn.execute(...)` / `<x>.conn.executemany(...)`
  - `subprocess.run|call|check_call|check_output(...)`
  - `<x>.query_events|cost_since|cost_today|export_once(...)` — hàm ĐỒNG BỘ quét bảng lớn (`events`/`runs`) đã từng làm daemon đứng
    20–53 s (faults.log 2026-12-12: `events.query`, `admin_overview._collect_v2 → store.cost_since`; plan-reply-ux D4). Trong async gọi
    qua `await store.read(store.query_events, …)` / `AdminExporter.export_once_async()`.
Hàm sync do hàm async gọi KHÔNG bị xét (không suy luận được tĩnh) — đó là lý do có `Store.read`/`*_async` ở các vòng nền.
Baseline = số vi phạm THEO (file, hàm). `--check` chỉ cho phép GIẢM.
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "cfharness"
BASELINE = ROOT / "scripts" / "async_blocking_baseline.txt"
SUBPROCESS_FNS = ("run", "call", "check_call", "check_output")
HEAVY_SYNC_FNS = ("query_events", "cost_since", "cost_today", "export_once")  # đồng bộ, quét bảng lớn — chỉ gọi trên luồng đọc


def scan_source(src: str) -> list[tuple[str, int, str]]:
    """[(hàm async, dòng, lời gọi)] trong một mã nguồn."""
    out: list[tuple[str, int, str]] = []
    tree = ast.parse(src)
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        todo: list[ast.AST] = list(ast.iter_child_nodes(fn))
        while todo:
            node = todo.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue  # hàm lồng: chạy ở nơi khác (to_thread/store.read) hoặc được xét riêng
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                a = node.func
                if a.attr in ("execute", "executemany") and isinstance(a.value, ast.Attribute) and a.value.attr == "conn":
                    out.append((fn.name, node.lineno, f"conn.{a.attr}"))
                elif a.attr in SUBPROCESS_FNS and isinstance(a.value, ast.Name) and a.value.id == "subprocess":
                    out.append((fn.name, node.lineno, f"subprocess.{a.attr}"))
                elif a.attr in HEAVY_SYNC_FNS:
                    out.append((fn.name, node.lineno, a.attr))
            todo.extend(ast.iter_child_nodes(node))
    return sorted(out, key=lambda x: x[1])


def scan() -> list[tuple[str, str, int, str]]:
    found: list[tuple[str, str, int, str]] = []
    for f in sorted(SRC.rglob("*.py")):
        rel = f.relative_to(ROOT).as_posix()
        try:
            hits = scan_source(f.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        found += [(rel, fn, line, call) for fn, line, call in hits]
    return found


def counts(found: list[tuple[str, str, int, str]]) -> Counter:
    return Counter(f"{rel}::{fn}" for rel, fn, _, _ in found)


def read_baseline() -> Counter:
    c: Counter = Counter()
    if BASELINE.exists():
        for ln in BASELINE.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                key, _, n = ln.rpartition(":")
                c[key] = int(n)
    return c


def regressions(found: list[tuple[str, str, int, str]], base: Counter) -> list[str]:
    cur = counts(found)
    bad = []
    for key, n in sorted(cur.items()):
        if n > base.get(key, 0):
            lines = [f"{rel}:{line} {call}" for rel, fn, line, call in found if f"{rel}::{fn}" == key]
            bad.append(f"{key}: {n} > baseline {base.get(key, 0)}  ({', '.join(lines)})")
    return bad


def write_baseline(found: list[tuple[str, str, int, str]]) -> None:
    head = ("# scripts/check_async_blocking.py — số lời gọi chặn loop viết thẳng trong hàm async, theo file::hàm. CHỈ được GIẢM.\n"
            "# Sửa một chỗ → chạy `python3 scripts/check_async_blocking.py --update`.\n")
    BASELINE.write_text(head + "".join(f"{k}:{n}\n" for k, n in sorted(counts(found).items())), encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--update", action="store_true")
    a = ap.parse_args(argv)
    found = scan()
    if a.update:
        write_baseline(found)
        print(f"đã ghi {BASELINE.relative_to(ROOT)} ({len(found)} vi phạm)")
        return 0
    if a.check:
        bad = regressions(found, read_baseline())
        for b in bad:
            print(b)
        return 1 if bad else 0
    for rel, fn, line, call in found:
        print(f"{rel}:{line} {fn} {call}")
    print(f"tổng: {len(found)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
