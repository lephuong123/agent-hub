"""§A.2 + §A.3 (docs/dev-notes/plan-parallel-perf-mcp-accounts.md): RPC đắt + DB phình.

- `audit.verify` mặc định TĂNG DẦN từ dòng cuối đã kiểm liền mạch, nhớ kết quả khi bảng không đổi, `full` = cả bảng; kiểm cả bảng định kỳ ở nền.
- `perf.stats` nhớ 5 s (mất hiệu lực khi web đẩy ảnh chụp mới); perf.js không gửi theo nhịp khi tab ẩn.
- Telegram/Slack: chat lỗi vĩnh viễn hiện trên thẻ kênh (diagnose); Slack bỏ qua chat `channel_not_found`/`not_in_channel`, gỡ khi chat nhắn lại.
- Retention theo loại event (migration v45: trigger `events_no_delete` có mốc theo loại) — chỉ job retention xoá được.
- `EXPLAIN QUERY PLAN`: truy vấn nóng còn lại dùng index.
- Dọn hub.db: bỏ lượt khi đang sao lưu/xuất gói/có run; incremental_vacuum thu chỗ; VACUUM đầy đủ chuyển DB sang INCREMENTAL.
Không gọi `claude`, không mạng."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from cfharness.events import iso, make_event
from cfharness.store import MIGRATIONS, Store

from test_audit_chain import _fill, _raw


# ============================================================================ §A.2 audit.verify tăng dần
async def test_audit_verify_incremental_cache_full_and_tamper(hub_home):
    from cfharness.daemon import Daemon
    from cfharness.runtime.fake import FakeRuntime

    s = Store(hub_home.db)
    _fill(s, 20)
    s.close()
    d = Daemon(hub_home, runtime=FakeRuntime())
    d.hub.start()  # kiểm đuôi (≤ 1000 dòng = từ đầu) → mốc kiểm liền mạch = dòng cuối
    try:
        chain = d.hub.audit_chain
        vt = chain.verified_through()
        assert vt is not None and vt >= 20
        verify = d.methods["audit.verify"]
        r = await verify({})
        assert r["ok"] and r["mode"] == "incremental" and r["start_id"] == vt and r["checked"] <= 3, r
        # kết quả nhớ khi bảng không có dòng mới
        r2 = await verify({})
        assert r2.get("cached") is True and r2["ok"]
        # dòng mới → kiểm lại, chỉ phần mới
        _fill(d.hub.store, 5, start=100)
        r3 = await verify({})
        assert r3["ok"] and not r3.get("cached") and r3["mode"] == "incremental" and r3["checked"] <= 8
        assert chain.verified_through() >= r3["last_id"] - 0
        # cả bảng khi xin rõ
        rf = await verify({"full": True})
        assert rf["ok"] and rf["mode"] == "full" and rf["checked"] >= 25
        assert (rf.get("last_full") or {}).get("ok") is True
        # dòng CŨ bị sửa nội dung (không tính lại băm): tăng dần không thấy (đã tin), cả bảng thấy → xoá mốc → lần sau kiểm cả bảng
        c = _raw(hub_home.db)
        c.execute("UPDATE audit_log SET summary='sửa' WHERE id=3")
        c.close()
        _fill(d.hub.store, 1, start=200)
        assert (await verify({}))["ok"]
        bad = await verify({"full": True})
        assert not bad["ok"] and bad["break"]["id"] == 3
        assert chain.verified_through() is None
        again = await verify({})
        assert again["mode"] == "full" and not again["ok"]
    finally:
        await d.hub.stop()


async def test_audit_full_verify_tick_due_and_skipped_while_exporting(hub_home):
    from cfharness.daemon import Daemon
    from cfharness.runtime.fake import FakeRuntime

    s = Store(hub_home.db)
    _fill(s, 5)
    s.close()
    d = Daemon(hub_home, runtime=FakeRuntime())
    d.hub.start()
    try:
        chain = d.hub.audit_chain
        assert chain.full_due()  # chưa từng kiểm cả bảng
        d.hub.runs.quiesced = "export"
        assert await chain.full_verify_tick() is None  # đang xuất gói → bỏ lượt
        d.hub.runs.quiesced = None
        res = await chain.full_verify_tick()
        assert res is not None and res["ok"]
        assert chain.last_full()["ok"] is True and not chain.full_due()
        d.hub.config.set("audit.full_verify_interval_s", 0)
        assert not chain.full_due()  # 0 = tắt
    finally:
        await d.hub.stop()


def test_audit_verify_cli_full_flag():
    import argparse

    from cfharness.mcp_server.cli import add_parsers

    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd")
    add_parsers(sub, argparse.ArgumentParser(add_help=False))
    a = p.parse_args(["audit", "verify", "--full"])
    assert a.full is True


# ============================================================================ §A.2 perf
async def test_perf_stats_cached_and_invalidated_by_report(hub_home):
    from cfharness.daemon import Daemon
    from cfharness.runtime.fake import FakeRuntime

    d = Daemon(hub_home, runtime=FakeRuntime())
    stats, report = d.methods["perf.stats"], d.methods["perf.report"]
    a = await stats({"window_min": 5})
    b = await stats({"window_min": 5})
    assert a is b  # trong 5 s: bản nhớ
    assert (await stats({"window_min": 6})) is not a  # khoá khác
    await report({"backend": [{"key": "GET /x", "count": 1, "avg": 1, "p50": 1, "p95": 1, "max": 1}]})
    c = await stats({"window_min": 5})
    assert c is not a and c["web"]["backend"][0]["key"] == "GET /x"
    d.hub.store.close()


def test_perf_js_no_interval_flush_when_hidden():
    js = (Path(__file__).resolve().parents[1] / "src/cfharness/web/static/perf.js").read_text(encoding="utf-8")
    line = next(ln for ln in js.splitlines() if "setInterval(" in ln and "FLUSH_MS" in ln)
    assert "visibilityState" in line and "hidden" in line


# ============================================================================ §A.2 chat lỗi vĩnh viễn
def test_diagnose_surfaces_unreachable_chats():
    from cfharness.chat.diagnose import diagnose

    base = {"configured": True, "enabled": True, "polling": True, "allowed_chat_ids": ["1", "2"]}
    assert diagnose("telegram", base)["state"] == "ok" and diagnose("telegram", base)["code"] is None
    some = diagnose("telegram", {**base, "unreachable_chats": [{"chat_id": "2", "reason": "blocked"}]})
    assert some["state"] == "ok" and some["code"] == "some_unreachable" and "1 chat" in some["message_vi"]
    allx = diagnose("telegram", {**base, "unreachable_chats": [{"chat_id": "1"}, {"chat_id": "2"}]})
    assert allx["state"] == "error" and allx["code"] == "chats_unreachable" and allx["action"] == "pair"
    sl = {"configured": True, "enabled": True, "interactive": True, "app_token": True, "polling": True, "allowed_chat_ids": ["D1"],
          "unreachable_chats": [{"chat_id": "D1", "reason": "chat_not_found"}]}
    assert diagnose("slack", sl)["code"] == "chats_unreachable"


def test_permanent_slack_error_classification():
    from cfharness.chat.slack.api import SlackError
    from cfharness.chat.slack.bot import permanent_slack_error

    assert permanent_slack_error(SlackError("x", code="channel_not_found")) == "chat_not_found"
    assert permanent_slack_error(SlackError("x", code="not_in_channel")) == "blocked"
    assert permanent_slack_error(SlackError("x", code="is_archived")) == "blocked"
    assert permanent_slack_error(SlackError("x", code="ratelimited")) is None
    assert permanent_slack_error(SlackError("x", code="invalid_auth")) is None
    assert permanent_slack_error(SlackError("mạng")) is None


class _FakeSlackBot:
    def __init__(self, dead_api: set[str]) -> None:
        self.dead_api = dead_api
        self.state: dict[str, dict] = {}
        self.sent: list[str] = []

    def route_chats(self, run_id, conv):
        return ["D1", "D2"]

    def unreachable(self):
        return dict(self.state)

    def mark_unreachable(self, chat, reason, error=""):
        new = chat not in self.state
        self.state[chat] = {"reason": reason}
        return new

    def mark_reachable(self, chat):
        self.state.pop(chat, None)

    async def _send(self, api, chat, text, *a, **k):
        from cfharness.chat.slack.api import SlackError

        if chat in self.dead_api:
            raise SlackError("chat.postMessage: channel_not_found", code="channel_not_found")
        self.sent.append(chat)
        return {}


async def test_slack_notifier_skips_dead_chat_and_marks_it():
    from cfharness.chat.slack.bot import SlackChatNotifier

    bot = _FakeSlackBot({"D2"})
    n = SlackChatNotifier(SimpleNamespace(bus=None), bot)  # type: ignore[arg-type]
    ev = make_event("guard.blocked", "a", {"detail": "x"}, run_id="r1")
    out = await n._send({"api": object()}, ev, {"text": "x", "approval_id": None, "done": set()})
    assert out == {"chats": 1, "unreachable": 1} and bot.sent == ["D1"] and bot.state["D2"]["reason"] == "chat_not_found"
    out2 = await n._send({"api": object()}, ev, {"text": "y", "approval_id": None, "done": set()})
    assert out2["chats"] == 1 and bot.sent == ["D1", "D1"]  # chat chết bị bỏ qua (không gọi API)
    # mọi chat chết, phát hiện MỚI → lỗi vĩnh viễn (QueuedNotifier không thử lại)
    bot2 = _FakeSlackBot({"D1", "D2"})
    with pytest.raises(Exception) as ei:
        await SlackChatNotifier(SimpleNamespace(bus=None), bot2)._send({"api": object()}, ev, {"text": "x", "approval_id": None, "done": set()})  # type: ignore[arg-type]
    assert getattr(ei.value, "permanent", False) is True
    # đã biết chết hết → im lặng, không lỗi
    assert (await SlackChatNotifier(SimpleNamespace(bus=None), bot2)._send(  # type: ignore[arg-type]
        {"api": object()}, ev, {"text": "x", "approval_id": None, "done": set()})) == {"chats": 0, "unreachable": 2}


# ============================================================================ §A.3 retention theo loại + trigger v45
@pytest.fixture
def hub(hub_home):
    from cfharness.hub import Hub
    from cfharness.runtime.fake import FakeRuntime

    h = Hub(hub_home, runtime=FakeRuntime())
    yield h
    h.runs.shutting_down = True
    h.store.close()


def _ev(store: Store, typ: str, ts: datetime, seq: int, level: str = "summary") -> None:
    store.conn.execute("INSERT INTO events(epoch, seq, ts, type, level, source, payload) VALUES ('ep', ?, ?, ?, ?, 'hub', '{}')",
                       (seq, iso(ts), typ, level))


def test_v45_trigger_allows_only_per_type_cutoff(hub):
    st = hub.store
    assert st.schema_version == len(MIGRATIONS) >= 45
    old = datetime.now(timezone.utc) - timedelta(days=10)
    _ev(st, "hook.event", old, 1, "debug")
    _ev(st, "run.completed", old, 2)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        st.conn.execute("DELETE FROM events WHERE type='hook.event'")
    st.conn.execute("INSERT INTO retention_cutoff(name, cutoff, updated_at) VALUES ('events:hook.event', ?, ?)",
                    (iso(datetime.now(timezone.utc)), iso(datetime.now(timezone.utc))))
    assert st.conn.execute("DELETE FROM events WHERE type='hook.event'").rowcount == 1
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        st.conn.execute("DELETE FROM events WHERE type='run.completed'")  # mốc của loại KHÁC không mở loại này


def test_retention_short_types_purged_important_kept(hub):
    from cfharness.recovery import purge_retention, short_event_types

    st = hub.store
    types = short_event_types(hub.config.get)
    assert {"hook.event", "guard.decision", "status.update", "usage.tick"} <= set(types)
    assert "workspace.lock_acquired" not in types and "run.completed" not in types and "tool.complete" not in types
    now = datetime.now(timezone.utc)
    _ev(st, "hook.event", now - timedelta(days=5), 1, "debug")
    _ev(st, "usage.tick", now - timedelta(days=5), 2)
    _ev(st, "hook.event", now - timedelta(days=1), 3, "debug")  # còn trong 3 ngày
    _ev(st, "tool.complete", now - timedelta(days=5), 4)  # quan trọng: giữ 30 ngày
    _ev(st, "workspace.lock_acquired", now - timedelta(days=5), 5, "detail")  # báo cáo cần → giữ
    _ev(st, "run.completed", now - timedelta(days=40), 6)  # quá 30 ngày → xoá
    out = purge_retention(hub, now=now)
    assert out["events_short"] == 2 and out["events"] == 1, out
    left = {r[0] for r in st.conn.execute("SELECT seq FROM events WHERE epoch='ep'")}
    assert left == {3, 4, 5}
    cut = {r[0] for r in st.conn.execute("SELECT name FROM retention_cutoff")}
    assert "events:hook.event" in cut and "events" in cut
    # bỏ một loại khỏi danh sách ngắn → mốc của nó bị gỡ; tắt hẳn → không xoá gì thêm
    hub.config.set("retention.events_short_types", [])
    purge_retention(hub, now=now)
    assert "events:usage.tick" not in {r[0] for r in st.conn.execute("SELECT name FROM retention_cutoff")}
    hub.config.set("retention.events_debug_days", 0)
    _ev(st, "hook.event", now - timedelta(days=9), 7, "debug")
    assert purge_retention(hub, now=now)["events_short"] == 0


# ============================================================================ §A.3 EXPLAIN QUERY PLAN
def _plan(st: Store, sql: str, args: tuple = ()) -> str:
    return " | ".join(str(r[3]) for r in st.conn.execute("EXPLAIN QUERY PLAN " + sql, args))


def _no_scan(plan: str, table: str) -> bool:
    return f"SCAN {table}" not in plan or f"SCAN {table} USING" in plan


def test_hot_queries_use_indexes(hub):
    st = hub.store
    t = iso(datetime.now(timezone.utc))
    checks = [
        ("events", "SELECT payload FROM events WHERE type='workspace.lock_acquired' AND ts >= ?", (t,)),  # reports.lock_wait_stats
        ("events", "SELECT payload FROM events WHERE type='tool.start' AND ts >= ?", (t,)),  # reports
        ("events", "SELECT rowid FROM events WHERE type IN ('hook.event','usage.tick') AND ts < ?", (t,)),  # retention theo loại
        ("events", "SELECT rowid FROM events WHERE rowid < ? AND ts < ? ORDER BY rowid", (10, t)),  # retention (khoảng rowid)
        ("events", "SELECT * FROM events WHERE run_id=? ORDER BY ts, epoch, seq LIMIT 100", ("r",)),  # query_events(run_id)
        ("events", "SELECT * FROM events WHERE agent_id=? ORDER BY ts DESC, epoch DESC, seq DESC LIMIT 50", ("a",)),
        ("signals", "SELECT kind, COUNT(*) FROM signals WHERE created_at >= ? AND kind != 'failure_obs' GROUP BY 1", (t,)),  # reports
        ("signals", "SELECT task_id, run_id FROM signals WHERE kind IN ('correction','undo')", ()),  # golden._touch_index
        ("runs", "SELECT COALESCE(SUM(cost_usd),0) FROM runs WHERE ended_at >= ?", (t,)),  # cost_since / admin_overview
        ("runs", "SELECT 1 FROM runs WHERE status IN ('queued','running','waiting_human') LIMIT 1", ()),  # db_maintenance
        ("runs", "SELECT MAX(ended_at) FROM runs", ()),  # last_activity_at
    ]
    for table, sql, args in checks:
        p = _plan(st, sql, args)
        assert _no_scan(p, table), (sql, p)


def test_rowid_bound_matches_ts_cutoff(hub):
    from cfharness.recovery import _rowid_bound

    st = hub.store
    base = datetime.now(timezone.utc) - timedelta(days=50)
    for i in range(50):
        _ev(st, "run.completed", base + timedelta(days=i), i + 1)
    cutoff = iso(base + timedelta(days=20))
    b = _rowid_bound(st.conn, cutoff)
    old = [r[0] for r in st.conn.execute("SELECT rowid FROM events WHERE ts < ?", (cutoff,))]
    assert old and max(old) < b


# ============================================================================ §A.3 dọn hub.db
def _bloat(hub, n: int = 3000) -> None:
    st = hub.store
    with st.tx():
        st.conn.execute("CREATE TABLE IF NOT EXISTS _bloat(x BLOB)")
        st.conn.executemany("INSERT INTO _bloat VALUES (?)", [(b"x" * 4000,) for _ in range(n)])
    with st.tx():
        st.conn.execute("DELETE FROM _bloat")


def _quiet(hub) -> None:
    hub.config.set("db_maintenance.min_free_mb", 1)
    hub.config.set("db_maintenance.min_free_ratio", 0.01)
    hub.config.set("db_maintenance.idle_s", 0)
    hub.config.set("db_maintenance.quiet_hours", "")
    hub.config.set("backup.schedule", "off")


async def test_vacuum_skipped_during_backup_export_and_runs(hub):
    from cfharness import backup, hub_transfer

    dm = hub.db_maintenance
    _quiet(hub)
    assert dm.skip_reason() is None
    with backup._LOCK:
        assert dm.skip_reason() == "backup_or_transfer"
        assert await dm.tick() is None
    with hub_transfer._LOCK:
        assert dm.skip_reason() == "backup_or_transfer"
    hub.runs.quiesced = "export"
    assert dm.skip_reason() == "export_quiesced"
    hub.runs.quiesced = None
    hub.agents.create({"id": "x", "name": "X"})
    hub.store.insert_run({"id": "rq", "agent_id": "x", "kind": "adhoc", "status": "queued", "queued_at": iso(datetime.now(timezone.utc))})
    assert dm.skip_reason() == "runs_active"
    hub.store.update_run("rq", {"status": "completed", "ended_at": iso(datetime.now(timezone.utc))})
    hub.config.set("db_maintenance.idle_s", 3600)
    assert dm.skip_reason() == "not_idle"  # run vừa kết thúc
    hub.config.set("db_maintenance.idle_s", 0)
    hub.config.set("backup.schedule", "every 10m")
    assert dm.skip_reason() == "backup_window"
    hub.config.set("backup.schedule", "off")
    hub.config.set("db_maintenance.enabled", False)
    assert dm.skip_reason() == "disabled"


async def test_full_vacuum_converts_then_incremental_reclaims(hub):
    from cfharness.db_maintenance import db_stats

    dm = hub.db_maintenance
    _quiet(hub)
    _bloat(hub)
    st0 = db_stats(hub.store.conn)
    assert st0["auto_vacuum"] == 0 and st0["freelist"] > 1000
    rec = await dm.tick()
    assert rec is not None and rec["mode"] == "full" and rec["after_mb"] < rec["before_mb"]
    st1 = db_stats(hub.store.conn)
    assert st1["auto_vacuum"] == 2 and st1["freelist"] < 50
    assert hub.store.state_get("db_maintenance.last")["mode"] == "full"
    assert hub.store.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000  # trả lại
    # lần sau: DB đã INCREMENTAL → incremental_vacuum theo lô
    _bloat(hub)
    assert db_stats(hub.store.conn)["freelist"] > 1000
    rec2 = await dm.tick()
    assert rec2 is not None and rec2["mode"] == "incremental" and rec2["pages_freed"] > 0
    assert db_stats(hub.store.conn)["freelist"] < 1000
    # chưa đủ chỗ trống → không làm gì
    assert await dm.tick() is None


def test_full_vacuum_respects_interval_and_quiet_hours(hub):
    from cfharness.db_maintenance import _in_hours

    dm = hub.db_maintenance
    _quiet(hub)
    st = {"free_bytes": 100 * 1024 * 1024, "free_ratio": 0.5, "auto_vacuum": 0, "size_bytes": 200 * 1024 * 1024}
    assert dm.plan(st) == "full"
    hub.store.state_set("db_maintenance.last", {"at": iso(datetime.now(timezone.utc)), "mode": "full"})
    assert dm.plan(st) is None  # tối đa mỗi full_interval_days
    hub.store.state_set("db_maintenance.last", None)
    hub.config.set("db_maintenance.quiet_hours", "01:00-02:00")
    noon = datetime(2026, 12, 15, 12, 0)
    assert dm.plan(st, now=noon) is None
    assert _in_hours("23:00-02:00", datetime(2026, 1, 1, 1, 30)) and not _in_hours("23:00-02:00", datetime(2026, 1, 1, 3, 0))
    assert not _in_hours("hỏng", noon)
