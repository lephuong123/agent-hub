"""Lời gọi chặn event loop (`<x>.conn.execute`, `subprocess.run…`) viết thẳng trong `async def` — baseline theo file::hàm chỉ được
GIẢM (scripts/check_async_blocking.py). Daemon đứng 15–136 s vì vòng nền gọi SQLite đồng bộ trên loop (2026-12-07)."""

from __future__ import annotations

import importlib.util
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("check_async_blocking", ROOT / "scripts" / "check_async_blocking.py")
assert _spec and _spec.loader
cab = importlib.util.module_from_spec(_spec)
sys.modules["check_async_blocking"] = cab
_spec.loader.exec_module(cab)


def test_no_new_blocking_calls_in_async_functions() -> None:
    found = cab.scan()
    bad = cab.regressions(found, cab.read_baseline())
    assert not bad, ("lời gọi chặn event loop mới trong hàm async — đọc qua `await store.read(fn, …)`, hệ tệp/tiến trình qua "
                     "`await asyncio.to_thread(…)`:\n" + "\n".join(bad))


def test_check_mode_exit_code() -> None:
    assert cab.main(["--check"]) == 0


def test_scan_rules() -> None:
    src = textwrap.dedent("""
        import subprocess

        async def bad(self):
            self.hub.store.conn.execute("SELECT 1")
            subprocess.run(["git", "status"])

        async def good(self):
            await self.hub.store.read(lambda: self.hub.store.conn.execute("SELECT 1"))

            def inner():
                return self.conn.execute("SELECT 1")  # hàm lồng: chạy ở luồng đọc

            await asyncio.to_thread(subprocess.run, ["git", "status"])

        def sync_ok(self):
            self.conn.execute("SELECT 1")
    """)
    assert cab.scan_source(src) == [("bad", 5, "conn.execute"), ("bad", 6, "subprocess.run")]


def test_scan_rules_heavy_store_reads() -> None:
    """plan-reply-ux D4: hai chỗ làm daemon đứng 20–53 s (faults.log 2026-12-12) — `store.query_events` và `AdminExporter.export_once`
    (→ `_collect_v2 → store.cost_since`) gọi đồng bộ trên loop. Truyền HÀM vào `store.read` (không gọi) thì hợp lệ."""
    src = textwrap.dedent("""
        async def bad(self):
            evs = self.hub.store.query_events(run_id="r_1")
            self.export_once()
            self.hub.store.cost_since(t)

        async def good(self):
            store = self.hub.store
            evs = await store.read(store.query_events, run_id="r_1")
            await self.export_once_async()
    """)
    assert cab.scan_source(src) == [("bad", 3, "query_events"), ("bad", 4, "export_once"), ("bad", 5, "cost_since")]


def test_admin_export_loop_and_mcp_events_not_in_baseline() -> None:
    """Hai chỗ đã sửa (D4) không còn lời gọi chặn nào và không được ghi vào baseline (baseline chỉ được GIẢM)."""
    keys = cab.counts(cab.scan())
    base = cab.read_baseline()
    for k in ("src/cfharness/admin_overview.py::_loop", "src/cfharness/mcp_server/rpc.py::mcp_events", "src/cfharness/daemon.py::_run_get"):
        assert keys.get(k, 0) == 0 and base.get(k, 0) == 0, k
