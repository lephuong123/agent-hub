"""Khoá theo repo, lười (B1 + B3, docs/dev-notes/workspace-parallel.md "Khoá theo repo, lười — 2026-12").

Workspace là thư mục KHÔNG phải git chứa repo ("đa repo", vd `~/Workspace`) → không khoá lúc vào hàng; guard khoá repo lúc run GHI lần đầu
vào đó (session khác giữ → deny ngay, run không treo). Thư mục không git và không chứa repo vẫn khoá như cũ. `extra_write_roots` khoá lười
theo từng gốc. `waiting_human` quá `guard.lock_release_waiting_s` nhả khoá lười. `teams.default_max_in_progress` = 2.
Không gọi claude: Hub in-process (ScriptedRuntime giữ run ở `running`, hoặc run giả chèn thẳng vào DB) + `hub.guard.check` như hook gửi.
"""

from __future__ import annotations

import asyncio
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cfharness.guard.lazy_locks import bash_targets, write_targets
from cfharness.hub import Hub
from cfharness.store import now_iso
from cfharness.workspace import WorkspaceLocks, contains_git_repo
from m3_fake import ScriptedRuntime


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def mkrepo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("a\n")
    return path


@pytest.fixture
def ws(tmp_path):
    """`~/Workspace` giả: hai repo A, B + thư mục thường `notes/` (không repo) + file nằm thẳng trong gốc."""
    w = tmp_path / "Workspace"
    mkrepo(w / "A")
    mkrepo(w / "B")
    (w / "notes" / "sub").mkdir(parents=True)
    (w / "README.md").write_text("hi\n")
    return w.resolve()


async def settle(cond, timeout=8.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.02)
        if cond():
            return
    raise AssertionError("hết giờ")


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(script=lambda spec: {"hold": True}):
        rt = ScriptedRuntime(script)
        h = Hub(hub_home, runtime=rt)
        h.config.set("tasks.tick_s", 0.05)
        h.start()
        hubs.append((h, rt))
        return h, rt

    yield _make
    for h, rt in hubs:
        rt.release()
        h.runs.shutting_down = True
        h.store.close()


@pytest.fixture
def hub(hub_home):
    h = Hub(hub_home, runtime=ScriptedRuntime(lambda s: {}))
    for a in ("a1", "a2", "a3"):
        h.agents.create({"id": a, "name": a.upper()})
    yield h
    h.store.close()


def fake_run(hub, agent, cwd, status="running", **opts):
    rid = "r_" + uuid.uuid4().hex[:12]
    hub.store.insert_run({"id": rid, "agent_id": agent, "kind": "adhoc", "prompt": "x", "session_id": "s_" + uuid.uuid4().hex[:8],
                          "status": status, "queued_at": now_iso(), "cwd": str(cwd) if cwd else None, "run_opts": opts or None})
    return hub.store.get_run(rid)


async def check(hub, run, tool, ti, cwd):
    return await asyncio.wait_for(hub.guard.check({"run_id": run["id"], "tool_name": tool, "tool_input": ti, "channel": "hook",
                                                   "cwd": str(cwd)}), 20)


def write(path: Path) -> dict:
    return {"file_path": str(path), "content": "x\n"}


# ============================================================================ hàm thuần
def test_contains_git_repo_and_keys_for_lazy(hub, ws):
    locks: WorkspaceLocks = hub.runs.locks
    assert contains_git_repo(ws) and not contains_git_repo(ws / "notes")
    assert locks.multi_repo(str(ws)) and not locks.multi_repo(str(ws / "notes")) and not locks.multi_repo(str(ws / "A"))
    # lazy: thư mục cha đa repo không khoá lúc vào hàng; repo và thư mục thường vẫn khoá như cũ; extra_write_roots không khoá lúc vào hàng
    assert locks.keys_for(str(ws), "dir", lazy=True) == []
    assert locks.keys_for(str(ws / "A"), "dir", lazy=True) == [str(ws / "A")]
    assert locks.keys_for(str(ws / "notes"), "dir", lazy=True) == [str(ws / "notes")]
    assert locks.keys_for(None, "scratch", extra_write_roots=[str(ws / "B")], lazy=True) == []
    # không lazy (guard tắt / runtime khác): hành vi cũ — khoá cả cây
    assert locks.keys_for(str(ws), "dir") == [str(ws)]
    roots = locks.lazy_roots(str(ws), "dir", [str(ws / "B")])
    assert roots == [str(ws), str(ws / "B")]
    lk = locks.lazy_key
    assert lk(str(ws / "A" / "new" / "f.py"), [str(ws)]) == (str(ws / "A"), False)  # trong repo → gốc repo
    assert lk(str(ws / "notes" / "sub" / "x.md"), [str(ws)]) == (str(ws / "notes"), True)  # tổ tiên cao nhất không chứa repo
    assert lk(str(ws / "README.md"), [str(ws)]) == (str(ws), False)  # nằm thẳng trong gốc đa repo → chỉ đúng thư mục đó, không cây
    assert lk("/somewhere/else/f", [str(ws)]) is None


def test_bash_write_targets(tmp_path):
    w = tmp_path / "w"
    (w / "A").mkdir(parents=True)
    (w / "B").mkdir()
    cwd = str(w.resolve())
    s = cwd
    def P(x):  # noqa: E306
        return x.replace("/w", s, 1)
    assert bash_targets("ls -la && git status && cat a.txt | grep x", cwd) == []
    assert bash_targets("cd A && git log --oneline", cwd) == []
    assert bash_targets("cd A && npm test", cwd) == [P("/w/A")]
    assert bash_targets("git -C B commit -m x", cwd) == [P("/w/B")]
    assert bash_targets("echo hi > B/out.txt", cwd) == [P("/w/B/out.txt")]
    assert bash_targets("echo hi > /dev/null", cwd) == []
    assert bash_targets("sed -n 1p A/x", cwd) == [] and bash_targets("sed -i s/a/b/ A/x", cwd) == [P("/w"), P("/w/A/x")]
    assert bash_targets("bash -c 'cd B && make'", cwd) == [P("/w/B")]
    assert bash_targets("find . -name '*.pyc' -delete", cwd) == [P("/w"), P("/w")]
    assert write_targets("Edit", {"file_path": "A/x.py"}, cwd) == [P("/w/A/x.py")]
    assert write_targets("Read", {"file_path": "A/x.py"}, cwd) == []


# ============================================================================ guard: khoá lười lúc ghi
async def test_two_sessions_parent_workspace_different_repos_parallel(hub, ws):
    r1, r2 = fake_run(hub, "a1", ws), fake_run(hub, "a2", ws)
    assert hub.runs.lock_keys(r1, hub.store.get_agent("a1"))[1] == []  # không khoá lúc vào hàng
    assert (await check(hub, r1, "Write", write(ws / "A" / "x.txt"), ws))["decision"] == "allow"
    assert (await check(hub, r2, "Edit", {"file_path": str(ws / "B" / "a.txt"), "old_string": "a", "new_string": "b"}, ws))["decision"] == "allow"
    held = hub.runs.locks.list()
    assert held[str(ws / "A")]["session_id"] == r1["session_id"] and held[str(ws / "A")]["lazy"]
    assert held[str(ws / "B")]["session_id"] == r2["session_id"]
    # cùng session ghi tiếp cùng repo → không xin lại
    assert (await check(hub, r1, "Bash", {"command": "cd A && npm test"}, ws))["decision"] == "allow"


async def test_same_repo_second_session_gets_busy_denial(hub, ws):
    r1, r2 = fake_run(hub, "a1", ws), fake_run(hub, "a2", ws)
    assert (await check(hub, r1, "Write", write(ws / "A" / "x.txt"), ws))["decision"] == "allow"
    res = await check(hub, r2, "Bash", {"command": "cd A && git commit -am wip"}, ws)
    assert res["decision"] == "deny" and res["lock_denied"] == "repo_lock_busy"
    assert "is being modified by another session" in res["reason"] and "a1" in res["reason"]
    # đọc vẫn được; repo khác vẫn được
    assert (await check(hub, r2, "Bash", {"command": "cd A && git status"}, ws))["decision"] == "allow"
    assert (await check(hub, r2, "Write", write(ws / "B" / "y.txt"), ws))["decision"] == "allow"
    row = hub.store.conn.execute("SELECT matched_rule, action FROM guard_decisions WHERE run_id=? AND matched_rule='repo_lock_busy'",
                                 (r2["id"],)).fetchone()
    assert row is not None and row[1] == "deny"
    ev = hub.store.conn.execute("SELECT payload FROM events WHERE type='workspace.lock_blocked' ORDER BY seq DESC LIMIT 1").fetchone()
    assert ev is not None and '"lazy": true' in ev[0]
    # người giữ kết thúc → khoá lười nhả theo session chết → r2 lấy được
    hub.store.update_run(r1["id"], {"status": "completed", "ended_at": now_iso()})
    assert (await check(hub, r2, "Write", write(ws / "A" / "z.txt"), ws))["decision"] == "allow"


async def test_non_repo_parts_of_parent(hub, ws):
    r1, r2, r3 = (fake_run(hub, a, ws) for a in ("a1", "a2", "a3"))
    assert (await check(hub, r1, "Write", write(ws / "notes" / "sub" / "n.md"), ws))["decision"] == "allow"
    assert (await check(hub, r2, "Write", write(ws / "notes" / "m.md"), ws))["decision"] == "deny"  # cùng thư mục thường notes/
    # file nằm thẳng trong gốc: khoá đúng gốc (không cây) → không chặn repo con
    assert (await check(hub, r2, "Write", write(ws / "TODO.md"), ws))["decision"] == "allow"
    assert (await check(hub, r3, "Write", write(ws / "A" / "q.txt"), ws))["decision"] == "allow"
    assert (await check(hub, r3, "Write", write(ws / "README.md"), ws))["decision"] == "deny"


async def test_git_workspace_session_and_parent_writer_conflict(hub, ws):
    """Run có workspace = repo A (khoá lúc vào hàng như cũ) chặn run cha ghi vào A, và ngược lại không cần khoá cả cây."""
    ra = fake_run(hub, "a1", ws / "A")
    assert hub.runs.locks.try_acquire_many(hub.runs.lock_keys(ra, hub.store.get_agent("a1"))[1], ra["session_id"], ra["id"])
    rp = fake_run(hub, "a2", ws)
    assert (await check(hub, rp, "Write", write(ws / "A" / "x.txt"), ws))["decision"] == "deny"
    assert (await check(hub, rp, "Write", write(ws / "B" / "x.txt"), ws))["decision"] == "allow"


def test_non_git_folder_without_repos_still_serializes(hub, ws):
    """Thư mục thường không chứa repo: vẫn khoá lúc vào hàng (dispatcher/tick thấy) — hai run ghi cùng thư mục chạy lần lượt."""
    r1, r2 = fake_run(hub, "a1", ws / "notes", status="queued"), fake_run(hub, "a2", ws / "notes", status="queued")
    k1 = hub.runs.lock_keys(r1, hub.store.get_agent("a1"))[1]
    assert k1 == [str(ws / "notes")]
    locks = hub.runs.locks
    assert locks.try_acquire_many(k1, r1["session_id"], r1["id"])
    assert not locks.try_acquire_many(hub.runs.lock_keys(r2, hub.store.get_agent("a2"))[1], r2["session_id"], r2["id"])
    # repo con / thư mục anh em không bị khoá bởi nó
    assert locks.try_acquire_many([str(ws / "A")], "s_other", "r_other")


async def test_extra_write_roots_lazy_per_root(hub, ws, tmp_path):
    other = mkrepo(tmp_path / "other").resolve()
    r1 = fake_run(hub, "a1", ws / "A", extra_write_roots=[str(ws / "B"), str(other)])
    k = hub.runs.lock_keys(r1, hub.store.get_agent("a1"))[1]
    assert k == [str(ws / "A")]  # extra_write_roots không khoá lúc vào hàng
    assert hub.runs.locks.try_acquire_many(k, r1["session_id"], r1["id"])
    # repo phụ B bị session khác giữ → r1 vẫn chạy, chỉ ghi vào B bị từ chối; ghi vào other lấy khoá other
    assert hub.runs.locks.try_acquire_many([str(ws / "B")], "s_b", "r_b")
    hub.store.insert_run({"id": "r_b", "agent_id": "a2", "kind": "adhoc", "prompt": "x", "session_id": "s_b", "status": "running", "queued_at": now_iso()})
    ctx = hub.guard.context_for(r1, str(ws / "A"))
    res = await hub.guard.lazy_lock_check(r1, "hook", "Write", write(ws / "B" / "x.txt"), ctx)
    assert res is not None and res["decision"] == "deny"
    assert await hub.guard.lazy_lock_check(r1, "hook", "Write", write(other / "x.txt"), ctx) is None  # repo phụ khác: lấy khoá của nó
    assert hub.runs.locks.holder(str(other))["session_id"] == r1["session_id"] and hub.runs.locks.holder(str(other))["lazy"]


def test_lazy_disabled_when_guard_off_keeps_tree_lock(hub, ws):
    hub.config.set("guard.enabled", False)
    r1 = fake_run(hub, "a1", ws, status="queued", extra_write_roots=[str(ws / "B")])
    assert hub.runs.lock_keys(r1, hub.store.get_agent("a1"))[1] == [str(ws), str(ws / "B")]
    assert hub.runs.lazy_roots(r1, hub.store.get_agent("a1")) == []


async def test_files_mode_lazy_shared_then_lease(hub, ws):
    hub.config.set("guard.repo_lock", "files")
    r1, r2 = fake_run(hub, "a1", ws), fake_run(hub, "a2", ws)
    assert (await check(hub, r1, "Edit", {"file_path": str(ws / "A" / "a.txt"), "old_string": "a", "new_string": "b"}, ws))["decision"] == "allow"
    assert r1["session_id"] in hub.runs.locks.shared_holders(str(ws / "A"))
    res = await check(hub, r2, "Edit", {"file_path": str(ws / "A" / "a.txt"), "old_string": "a", "new_string": "c"}, ws)
    assert res["decision"] == "deny" and res.get("lease_denied") == "file_lease_held"  # cùng repo: lease theo file quyết
    assert (await check(hub, r2, "Write", write(ws / "A" / "other.txt"), ws))["decision"] == "allow"


# ============================================================================ waiting_human nhả khoá lười
async def test_waiting_human_releases_lazy_locks_after_threshold(hub, ws):
    r1, r2 = fake_run(hub, "a1", ws), fake_run(hub, "a2", ws)
    assert (await check(hub, r1, "Write", write(ws / "A" / "x.txt"), ws))["decision"] == "allow"
    old = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    hub.store.update_run(r1["id"], {"status": "waiting_human", "ended_at": old})
    assert (await check(hub, r2, "Write", write(ws / "A" / "y.txt"), ws))["decision"] == "deny"  # 600 s < 900 s
    hub.config.set("guard.lock_release_waiting_s", 300)
    assert (await check(hub, r2, "Write", write(ws / "A" / "y.txt"), ws))["decision"] == "allow"
    ev = hub.store.conn.execute("SELECT payload FROM events WHERE type='workspace.lock_released' ORDER BY seq DESC LIMIT 5").fetchall()
    assert any("waiting_release" in (r[0] or "") for r in ev)


async def test_waiting_human_keeps_queue_time_repo_lock(hub, ws):
    """Khoá lúc vào hàng của workspace git giữ nguyên theo TTL cũ (4 h) — chỉ khoá lười nhả sớm."""
    hub.config.set("guard.lock_release_waiting_s", 1)
    ra = fake_run(hub, "a1", ws / "A")
    assert hub.runs.locks.try_acquire_many([str(ws / "A")], ra["session_id"], ra["id"])
    old = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    hub.store.update_run(ra["id"], {"status": "waiting_human", "ended_at": old})
    assert hub.runs.locks.sweep() == []
    assert str(ws / "A") in hub.runs.locks.list()


# ============================================================================ end-to-end: dispatcher + run thật trong hub
async def test_dispatch_parent_workspace_tasks_run_concurrently(make_hub, ws):
    h, rt = make_hub()
    for a in ("c1", "c2"):
        h.agents.create({"id": a, "name": a})
    t1 = h.tasks.create({"assignee": "c1", "title": "A", "body": "a", "workspace": {"kind": "dir", "path": str(ws)}})
    t2 = h.tasks.create({"assignee": "c2", "title": "B", "body": "b", "workspace": {"kind": "dir", "path": str(ws)}})
    await settle(lambda: all(h.tasks.row(t["id"])["status"] == "running" for t in (t1, t2))
                 and all(h.tasks.row(t["id"])["current_run_id"] in rt.gates for t in (t1, t2)))
    assert all(h.tasks.row(t["id"])["wait_reason"] != "workspace_locked" for t in (t1, t2))
    r1 = h.store.get_run(h.tasks.row(t1["id"])["current_run_id"])
    r2 = h.store.get_run(h.tasks.row(t2["id"])["current_run_id"])
    assert (await check(h, r1, "Write", write(ws / "A" / "x.txt"), ws))["decision"] == "allow"
    assert (await check(h, r2, "Write", write(ws / "B" / "x.txt"), ws))["decision"] == "allow"
    res = await check(h, r2, "Write", write(ws / "A" / "y.txt"), ws)
    assert res["decision"] == "deny"  # cùng repo → bận, run không treo
    assert h.store.get_run(r2["id"])["status"] == "running"
    rt.release()
    await settle(lambda: all(h.tasks.row(t["id"])["status"] == "done" for t in (t1, t2)) or (rt.release() and False))
    assert h.runs.locks.list() == {}  # khoá lười nhả cùng run


async def test_default_max_in_progress_two_tasks_different_repos_not_same(make_hub, ws):
    h, rt = make_hub()
    h.agents.create({"id": "w1", "name": "w1"})
    h.teams.create({"id": "tm", "name": "tm"})
    h.teams.member_set("tm", "w1", "worker")
    assert h.teams.member("tm", "w1")["max_in_progress"] == 2
    ta = h.tasks.create({"team": "tm", "assignee": "w1", "title": "A1", "body": "x", "workspace": {"kind": "dir", "path": str(ws / "A")}})
    tb = h.tasks.create({"team": "tm", "assignee": "w1", "title": "B1", "body": "x", "workspace": {"kind": "dir", "path": str(ws / "B")}})
    await settle(lambda: all(h.tasks.row(t["id"])["status"] == "running" for t in (ta, tb)))
    ta2 = h.tasks.create({"team": "tm", "assignee": "w1", "title": "A2", "body": "x", "workspace": {"kind": "dir", "path": str(ws / "A")}})
    await settle(lambda: h.tasks.row(ta2["id"])["wait_reason"] in ("member_limit", "workspace_locked"))
    h.config.set("teams.default_max_in_progress", 3)
    h.agents.create({"id": "w2", "name": "w2"})
    h.teams.member_set("tm", "w2", "worker")
    assert h.teams.member("tm", "w2")["max_in_progress"] == 3
    h.teams.member_set("tm", "w1", "worker", 3)
    await asyncio.sleep(0.3)
    assert h.tasks.row(ta2["id"])["status"] != "running"  # cùng khoá repo A với task đang chạy → không giao cùng lúc
    assert h.tasks.row(ta2["id"])["wait_reason"] == "workspace_locked"
    await settle(lambda: all(h.tasks.row(t["id"])["status"] == "done" for t in (ta, tb, ta2)) or (rt.release() and False))


def test_workspace_default_warning(hub, ws):
    hub.agents.update("a1", {"workspace_default": str(ws)})
    assert "nhiều repo" in hub.agents.show("a1")["workspace_warning"]
    hub.agents.update("a1", {"workspace_default": str(ws / "A")})
    assert "workspace_warning" not in hub.agents.show("a1")
    hub.agents.update("a2", {"workspace_default": str(ws / "A")})
    assert "a2" in hub.agents.show("a1")["workspace_warning"]


def test_config_keys_and_validation():
    from cfharness.config import DEFAULTS, validate_setting

    assert DEFAULTS["teams"]["default_max_in_progress"] == 2 and DEFAULTS["guard"]["lock_release_waiting_s"] == 900
    with pytest.raises(ValueError):
        validate_setting("teams.default_max_in_progress", 0)
    with pytest.raises(ValueError):
        validate_setting("guard.lock_release_waiting_s", -1)
    validate_setting("guard.lock_release_waiting_s", None)


def test_workspace_rules_mention_lazy_repo_lock(hub, ws):
    from cfharness.learning.runtime import workspace_context
    from cfharness.prompt import workspace_rules_block

    run = fake_run(hub, "a1", ws, status="queued")
    ctx = workspace_context(hub, run, hub.store.get_agent("a1"))
    assert ctx and ctx.get("multi_repo") and "checkout" not in ctx
    text = workspace_rules_block(ctx)
    assert "several git repositories" in text and "git add -A" in text
    hub.config.set("guard.enabled", False)  # không có khoá lười → không hứa
    assert not (workspace_context(hub, run, hub.store.get_agent("a1")) or {}).get("multi_repo")
