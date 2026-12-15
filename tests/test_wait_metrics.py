"""Đo thời gian chờ (docs/dev-notes/workspace-parallel.md "Đo thời gian chờ — 2026-12"): `queue_wait=workspace_locked` + `wait_s` của
`workspace.lock_acquired`, `tasks.wait_since` + bảng `task_waits` (v43), `guard_ms`/`approval_wait_ms` trên `tool.complete`, báo cáo `waits`."""

import asyncio
import subprocess
import time

import pytest

from cfharness import reports
from cfharness.events import make_event
from cfharness.hub import Hub
from cfharness.runtime import FakeRuntime
from cfharness.web import present as P
from m3_fake import ScriptedRuntime


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "t")
    (r / "a.txt").write_text("a\n")
    (r / "sub").mkdir()
    (r / "sub" / "s.txt").write_text("s\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return r


async def settle(cond, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.02)
        if cond():
            return
    raise AssertionError("hết giờ")


def _events(hub, typ):
    return [e for e in hub.store.query_events(types=[typ])]


async def test_second_run_same_repo_waits_workspace_locked_and_lock_wait_s(hub_home, repo):
    rt = ScriptedRuntime(lambda spec: {"hold": True})
    h = Hub(hub_home, runtime=rt)
    h.config.set("workspace.isolate_busy", False)  # test cơ chế khoá: tắt PR-B2 (repo bận → worktree riêng thay vì chờ)
    try:
        h.agents.create({"id": "c1", "name": "C1"})
        h.agents.create({"id": "c2", "name": "C2"})
        r1 = h.runs.submit("c1", "x", cwd=str(repo))
        r2 = h.runs.submit("c2", "y", cwd=str(repo / "sub"))
        assert h.store.get_run(r2["id"])["status"] == "queued"
        assert h.runs.queue_wait.get(r2["id"]) == "workspace_locked"
        assert h.runs.queue_wait_holder.get(r2["id"]) == r1["id"]
        assert P.display_state("run", "queued", queue_wait="workspace_locked") == "workspace_locked"
        assert P.run_status("workspace_locked")[0].startswith("Chờ thư mục")
        first = [e.payload for e in _events(h, "workspace.lock_acquired") if e.run_id == r1["id"]]
        assert first and first[0]["wait_s"] == 0.0  # không tranh chấp
        await settle(lambda: h.store.get_run(r1["id"])["status"] == "running")
        await asyncio.sleep(0.15)
        rt.release(r1["id"])
        await settle(lambda: h.store.get_run(r2["id"])["status"] == "running")
        assert r2["id"] not in h.runs.queue_wait and r2["id"] not in h.runs.queue_wait_holder
        second = [e.payload for e in _events(h, "workspace.lock_acquired") if e.run_id == r2["id"]]
        assert second and second[0]["wait_s"] >= 0.1
        rt.release(r2["id"])
        await settle(lambda: h.store.get_run(r2["id"])["status"] == "completed")
        stats = reports.lock_wait_stats(h.store.conn, reports.parse_since("1h"))
        assert stats["acquired"] >= 2 and stats["waited"] == 1 and stats["max_s"] >= 0.1
    finally:
        h.runs.shutting_down = True
        h.store.close()


def test_task_wait_since_set_changed_cleared_and_breakdown(hub_home):
    h = Hub(hub_home, runtime=FakeRuntime())
    try:
        h.agents.create({"id": "c1", "name": "C1"})
        h.config.set("tasks.tick_s", 3600)
        t = h.tasks.create({"assignee": "c1", "title": "a", "body": "a"})
        tid = t["id"]
        conn = h.store.conn
        conn.execute("UPDATE tasks SET wait_reason=NULL, wait_since=NULL WHERE id=?", (tid,))
        conn.execute("DELETE FROM task_waits WHERE task_id=?", (tid,))
        h.tasks.update(tid, {"wait_reason": "workspace_locked"})
        row = h.tasks.row(tid)
        assert row["wait_since"] and row["wait_since"].endswith("Z")
        since1 = row["wait_since"]
        h.tasks.update(tid, {"wait_reason": "workspace_locked"})  # cùng lý do → giữ mốc
        assert h.tasks.row(tid)["wait_since"] == since1
        time.sleep(0.01)
        h.tasks.update(tid, {"wait_reason": "blocked:không chạy được vì X"})
        assert h.tasks.row(tid)["wait_since"] >= since1
        h.tasks.update(tid, {"wait_reason": None})
        assert h.tasks.row(tid)["wait_since"] is None
        spans = conn.execute("SELECT reason, started_at, ended_at FROM task_waits WHERE task_id=? ORDER BY id", (tid,)).fetchall()
        assert [s[0] for s in spans] == ["workspace_locked", "blocked:không chạy được vì X"]
        assert all(s[2] for s in spans)
        # quãng còn mở tính tới bây giờ; `blocked:<chữ>` gom về `blocked`
        conn.execute("INSERT INTO task_waits(task_id, reason, started_at) VALUES (?, 'agent_busy', '2000-01-01T00:00:00.000Z')", (tid,))
        b = reports.task_wait_breakdown(conn, reports.parse_since("1h"))
        by = {e["reason"]: e for e in b["by_reason"]}
        assert set(by) == {"workspace_locked", "blocked", "agent_busy"}
        assert by["agent_busy"]["open"] == 1 and 3500 <= by["agent_busy"]["seconds"] <= 3700  # cắt theo cửa sổ 1 giờ
        h.tasks.update(tid, {"wait_reason": "agent_busy"})
        listed = [x for x in h.tasks.list() if x["id"] == tid]
        assert listed and listed[0]["wait_since"] and listed[0]["wait_reason"] == "agent_busy"
        r = reports.report(conn, reports.parse_since("1h"))
        assert r["waits"]["tasks"]["by_reason"]
        assert "Thời gian task không chạy theo lý do" in reports.render_text(r)
    finally:
        h.store.close()


def test_waited_filter():
    assert P.waited(None) == ""
    now = time.time()
    assert P.waited("2026-01-01T00:00:00Z", now=P.parse_ts("2026-01-01T00:12:00Z")) == "12m00"
    assert now > 0


@pytest.fixture
def ghub(hub_home):
    rt = FakeRuntime(hold=True)
    h = Hub(hub_home, runtime=rt)
    h.config.set("approval.timeout_s", 0.3)
    yield h
    rt.release()


async def _running(h, agent="w"):
    h.agents.create({"id": agent, "name": agent.upper()})
    r = h.runs.submit(agent, "x")
    await settle(lambda: (h.store.get_run(r["id"]) or {}).get("status") == "running")
    return h.store.get_run(r["id"])


async def test_guard_ms_attached_to_tool_complete(ghub):
    h = ghub
    run = await _running(h)
    res = await h.guard.check({"run_id": run["id"], "tool_name": "Read", "tool_input": {"file_path": str(run["cwd"]) + "/a.txt"},
                               "channel": "hook", "tool_use_id": "tu_read"})
    assert res["decision"] == "allow"
    published = []
    orig = h.publish
    h.publish = lambda ev: (published.append(ev), orig(ev))[1]  # type: ignore[method-assign]
    ar = h.runs.active[run["id"]]
    h.runs._on_event(ar, make_event("tool.complete", run["agent_id"], {"tool_id": "tu_read", "name": "Read", "duration_s": 0.5, "is_error": False,
                                                                        "result_preview": ""}, run_id=run["id"]))
    ev = next(e for e in published if e.type == "tool.complete")
    assert isinstance(ev.payload["guard_ms"], int) and ev.payload["guard_checks"] == 1 and "approval_wait_ms" not in ev.payload
    assert h.guard.pop_timing(run["id"], "tu_read") is None  # lấy một lần
    # tool không có thời gian guard (vd guard tắt) → payload giữ nguyên
    h.runs._on_event(ar, make_event("tool.complete", run["agent_id"], {"tool_id": "tu_other", "name": "Read", "duration_s": 0.1, "is_error": False,
                                                                        "result_preview": ""}, run_id=run["id"]))
    ev2 = [e for e in published if e.type == "tool.complete"][-1]
    assert "guard_ms" not in ev2.payload


async def test_approval_wait_ms_when_approval_held(ghub):
    h = ghub
    run = await _running(h)
    res = await h.guard.check({"run_id": run["id"], "tool_name": "Bash", "tool_input": {"command": "rm -rf /Users/someone/important"},
                               "channel": "hook", "tool_use_id": "tu_rm", "cwd": str(run["cwd"])})
    assert res["decision"] == "deny" and res.get("approval_id")
    t = h.guard.pop_timing(run["id"], "tu_rm")
    assert t is not None and t["approval_wait_ms"] >= 200 and t["guard_ms"] >= t["approval_wait_ms"]


def test_timings_bounded(ghub):
    g = ghub.guard
    for i in range(g.TIMINGS_MAX + 10):
        g._note_timing("r", f"tu_{i}", 1, None)
    assert len(g._timings) == g.TIMINGS_MAX and g.pop_timing("r", "tu_0") is None
