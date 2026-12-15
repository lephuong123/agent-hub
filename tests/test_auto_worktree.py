"""PR-B2 — worktree cho mọi việc ghi vào repo đang bận (busy_worktree.py, docs/dev-notes/workspace-parallel.md §G).

Repo git tạm + `ScriptedRuntime` (không gọi claude): task đứng một mình / run ad-hoc ghi vào repo đang bị session khác khoá → hub tách
worktree `cfh/<task|run>` (git trong thread) thay vì chờ; task xong → task Merge; run xong → nhánh trong kết quả + event. Thư mục không
git và `workspace.isolate_busy=false` giữ hành vi chờ khoá cũ."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from cfharness.hub import Hub
from m3_fake import ScriptedRuntime, kind_of


def git(cwd, *args, check=True) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=check, capture_output=True, text=True, encoding="utf-8").stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    r = tmp_path / "ws" / "app"
    r.mkdir(parents=True)
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "t")
    (r / "a.txt").write_text("a\n")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "init")
    return r


async def settle(cond, timeout=15.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.03)
        if cond():
            return
    raise AssertionError("hết giờ")


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(work):
        rt = ScriptedRuntime(lambda spec: work(spec) or {})
        h = Hub(hub_home, runtime=rt)
        h.config.set("tasks.tick_s", 0.05)
        h.start()
        for a in ("dev1", "dev2"):
            h.agents.create({"id": a, "name": a, "role": "coder"})
        hubs.append(h)
        return h, rt

    yield _make
    for h in hubs:
        h.runs.shutting_down = True
        h.store.close()


def _events(h, etype):
    return [e for e in h.store.query_events() if e.type == etype]


def _title(spec) -> str:
    return spec.prompt.split("## Task: ", 1)[1].splitlines()[0] if "## Task: " in spec.prompt else ""


def _task(h, who, title, path):
    return h.tasks.create({"assignee": who, "title": title, "body": title, "workspace": {"kind": "dir", "path": str(path)}})


# ============================================================================ task đứng một mình
async def test_two_standalone_tasks_same_repo_second_gets_worktree_and_merge_task(make_hub, repo):
    seen = {}

    def work(spec):
        title = _title(spec)
        if title.startswith("Merge: "):
            cwd = Path(spec.cwd)
            seen["merge_cwd"] = str(cwd.resolve())
            br = next(ln.split("`")[1] for ln in spec.prompt.splitlines() if ln.startswith("- Branch to merge:"))
            git(cwd, "merge", "--no-ff", "--no-edit", br)
            return {}
        if title == "First":
            return {"hold": True}
        return {"files": {"b.txt": "B\n"}, "hold": True}

    h, rt = make_hub(work)
    t1 = _task(h, "dev1", "First", repo)
    await settle(lambda: h.tasks.row(t1["id"])["status"] == "running" and len(rt.specs) == 1)
    t2 = _task(h, "dev2", "Second", repo)
    # cả hai chạy CÙNG LÚC: task 2 không chờ khoá mà sang worktree riêng
    await settle(lambda: len([s for s in rt.specs.values() if kind_of(s) == "task"]) == 2)
    r2 = h.tasks.row(t2["id"])
    ws = r2["workspace"]
    assert ws["isolation"]["standalone"] is True and ws["isolation"]["reason"] == "busy" and ws["isolation"]["root"] is None
    assert ws["worktree"]["branch"] == f"cfh/{t2['id']}" and ws["isolation"]["base"] == "main"
    spec2 = rt.specs[r2["current_run_id"]]
    assert str(Path(spec2.cwd).resolve()) == str(Path(ws["worktree"]["path"]).resolve()) != str(repo.resolve())
    assert "worktree" not in h.tasks.row(t1["id"])["workspace"]  # task 1 vẫn ở checkout chính
    ev = [e for e in _events(h, "task.isolated") if e.task_id == t2["id"]]
    assert ev and ev[0].payload["standalone"] is True and ev[0].payload["root_id"] is None
    rt.release()
    await settle(lambda: any(t["title"] == "Merge: Second" for t in h.tasks.list()), timeout=20)
    mt = next(t for t in h.tasks.list() if t["title"] == "Merge: Second")
    mt = h.tasks.row(mt["id"])
    assert mt["assignee_agent_id"] == "dev2" and mt["workspace"]["merge_for"] == t2["id"]
    assert Path(mt["workspace"]["path"]).resolve() == repo.resolve() and mt["workspace"]["isolate"] is False
    br = h.tasks.row(t2["id"])["workspace"]["isolation"]["merge"]
    assert br["branch"] == f"cfh/{t2['id']}" and br["ahead"] == 1 and br["merge_task"] == mt["id"]
    assert git(repo, "show", f"cfh/{t2['id']}:b.txt") == "B"  # hub auto-commit TRONG worktree
    assert git(repo, "log", "-1", "--format=%s", "main") == "init"  # checkout chính không bị hub đụng
    ready = _events(h, "task.branch_ready")
    assert ready and ready[0].payload["merge_task_id"] == mt["id"]
    await settle(lambda: h.tasks.row(mt["id"])["status"] == "done", timeout=20)
    assert seen["merge_cwd"] == str(repo.resolve())
    assert (repo / "b.txt").read_text() == "B\n"
    wt = Path(h.tasks.row(t2["id"])["workspace"]["worktree"]["path"])
    await settle(lambda: not wt.exists())  # nhánh đã ghép → gỡ worktree


async def test_standalone_task_without_changes_removes_worktree_no_merge_task(make_hub, repo):
    h, rt = make_hub(lambda spec: {"hold": True} if _title(spec) == "First" else {})
    t1 = _task(h, "dev1", "First", repo)
    await settle(lambda: h.tasks.row(t1["id"])["status"] == "running")
    t2 = _task(h, "dev2", "Nothing", repo)
    await settle(lambda: h.tasks.row(t2["id"])["status"] == "done")
    await settle(lambda: (h.tasks.row(t2["id"])["workspace"]["isolation"] or {}).get("merge") is not None)
    iso = h.tasks.row(t2["id"])["workspace"]["isolation"]
    assert iso["merge"]["ahead"] == 0 and iso["merge"]["merge_task"] is None
    assert not any(t["title"].startswith("Merge: ") for t in h.tasks.list())
    await settle(lambda: not Path(h.tasks.row(t2["id"])["workspace"]["worktree"]["path"]).exists())
    rt.release()


async def test_knob_off_keeps_waiting_for_lock(make_hub, repo):
    h, rt = make_hub(lambda spec: {"hold": True})
    h.config.set("workspace.isolate_busy", False)
    t1 = _task(h, "dev1", "First", repo)
    await settle(lambda: h.tasks.row(t1["id"])["status"] == "running")
    await settle(lambda: len(rt.specs) == 1)  # "running" được đặt lúc claim, trước khi spawn
    t2 = _task(h, "dev2", "Second", repo)
    await settle(lambda: h.tasks.row(t2["id"])["wait_reason"] == "workspace_locked")
    assert "worktree" not in h.tasks.row(t2["id"])["workspace"] and len(rt.specs) == 1
    r = h.runs.submit("dev2", "adhoc edit", cwd=str(repo))
    await asyncio.sleep(0.3)
    assert h.store.get_run(r["id"])["status"] == "queued" and h.runs.queue_wait.get(r["id"]) == "workspace_locked"
    assert git(repo, "branch", "--list", "cfh/*") == ""
    rt.release()
    await settle(lambda: h.tasks.row(t2["id"])["status"] == "done" or (rt.release() and False), timeout=20)
    with pytest.raises(ValueError):
        h.config.set("workspace.isolate_busy", "yes")


# ============================================================================ run ad-hoc
async def test_adhoc_run_on_busy_repo_gets_worktree_and_reports_branch(make_hub, repo):
    h, rt = make_hub(lambda spec: {"hold": True} if spec.prompt == "hold main" else {"files": {"new.txt": "N\n"}, "text": "đã sửa"})
    a = h.runs.submit("dev1", "hold main", cwd=str(repo))
    await settle(lambda: h.store.get_run(a["id"])["status"] == "running")
    b = h.runs.submit("dev2", "edit please", cwd=str(repo))
    await settle(lambda: h.store.get_run(b["id"])["status"] == "completed")
    run = h.store.get_run(b["id"])
    iso = run["run_opts"]["isolation"]
    assert iso["branch"] == f"cfh/{b['id']}" and iso["base"] == "main" and Path(iso["origin_cwd"]) == repo.resolve()
    assert Path(rt.specs[b["id"]].cwd).resolve() == Path(iso["path"]).resolve() and Path(run["cwd"]) == Path(iso["path"])
    assert iso["result"]["ahead"] == 1 and iso["result"]["committed"] is True
    assert git(repo, "show", f"cfh/{b['id']}:new.txt") == "N"
    assert not (repo / "new.txt").exists() and git(repo, "status", "--porcelain") == ""  # checkout chính không bị đụng
    assert f"cfh/{b['id']}" in run["summary"] and run["summary"].startswith("đã sửa")
    done = [e for e in _events(h, "run.completed") if e.run_id == b["id"] and e.source == "hub"]
    assert done and done[0].payload["isolation"]["branch"] == f"cfh/{b['id']}" and done[0].payload["isolation"]["ahead"] == 1
    isol = [e for e in _events(h, "run.isolated") if e.run_id == b["id"]]
    assert isol and isol[0].payload["ok"] is True
    rt.release()
    await settle(lambda: h.store.get_run(a["id"])["status"] == "completed")
    # run nối tiếp chạy CÙNG worktree, mang theo nhánh, không tách lại
    c = h.runs.continue_run(b["id"], "more")
    await settle(lambda: h.store.get_run(c["id"])["status"] == "completed")
    rc = h.store.get_run(c["id"])
    assert rc["run_opts"]["isolation"]["branch"] == f"cfh/{b['id']}" and Path(rc["cwd"]) == Path(iso["path"])
    assert len([e for e in _events(h, "run.isolated") if e.run_id == c["id"]]) == 0


async def test_isolated_run_does_not_take_main_repo_lock(make_hub, repo):
    """Khoá (cả lúc vào hàng lẫn khoá lười của guard) của run trên worktree là gốc WORKTREE — không bao giờ repo chính đang bận."""
    h, rt = make_hub(lambda spec: {"hold": True})
    a = h.runs.submit("dev1", "hold main", cwd=str(repo))
    await settle(lambda: h.store.get_run(a["id"])["status"] == "running")
    (repo / "sub").mkdir()
    b = h.runs.submit("dev2", "edit", cwd=str(repo), run_opts={"extra_write_roots": [str(repo / "sub")]})
    await settle(lambda: h.store.get_run(b["id"])["status"] == "running")
    rb = h.store.get_run(b["id"])
    wt = Path(rb["run_opts"]["isolation"]["path"])
    assert rb["run_opts"]["extra_write_roots"] == [str(wt / "sub")]
    res = await h.guard.check({"run_id": b["id"], "channel": "hook", "tool_name": "Write", "cwd": str(wt),
                               "tool_input": {"file_path": str(wt / "x.txt"), "content": "x\n"}})
    assert res.get("lock_denied") is None, res
    sid_b = rb["session_id"]
    main_key = str(repo.resolve())
    held = h.runs.locks.list()
    assert held.get(main_key, {}).get("session_id") != sid_b
    assert not [k for k, v in held.items() if v.get("session_id") == sid_b and Path(k).resolve() == repo.resolve()]
    rt.release()


async def test_non_git_dir_keeps_waiting(make_hub, tmp_path):
    d = tmp_path / "ws" / "plain"
    d.mkdir(parents=True)
    h, rt = make_hub(lambda spec: {"hold": True})
    a = h.runs.submit("dev1", "hold", cwd=str(d))
    await settle(lambda: h.store.get_run(a["id"])["status"] == "running")
    b = h.runs.submit("dev2", "edit", cwd=str(d))
    t = _task(h, "dev2", "T", d)
    await settle(lambda: h.tasks.row(t["id"])["wait_reason"] == "workspace_locked")
    assert h.store.get_run(b["id"])["status"] == "queued" and h.runs.queue_wait.get(b["id"]) == "workspace_locked"
    assert "isolation" not in (h.store.get_run(b["id"])["run_opts"] or {}) and "worktree" not in h.tasks.row(t["id"])["workspace"]
    assert not _events(h, "run.isolated") and not _events(h, "task.isolated")
    rt.release()
    await settle(lambda: h.store.get_run(b["id"])["status"] == "completed" or (rt.release() and False), timeout=20)


async def test_isolate_never_disables_busy_worktree(make_hub, repo):
    h, rt = make_hub(lambda spec: {"hold": True})
    h.config.set("workspace.isolate", "never")
    a = h.runs.submit("dev1", "hold", cwd=str(repo))
    await settle(lambda: h.store.get_run(a["id"])["status"] == "running")
    b = h.runs.submit("dev2", "edit", cwd=str(repo))
    await asyncio.sleep(0.3)
    assert h.runs.queue_wait.get(b["id"]) == "workspace_locked" and not _events(h, "run.isolated")
    rt.release()


def test_git_runs_off_event_loop(make_hub, repo):
    """Tách worktree khi có event loop: git chạy trong thread (`asyncio.to_thread`), không trong tick."""
    import threading

    from cfharness import busy_worktree as BW

    calls = []
    orig = BW.create

    def spy(*a, **kw):
        calls.append(threading.current_thread() is threading.main_thread())
        return orig(*a, **kw)

    async def body():
        h, rt = make_hub(lambda spec: {"hold": True})
        BW.create = spy
        try:
            a = h.runs.submit("dev1", "hold", cwd=str(repo))
            await settle(lambda: h.store.get_run(a["id"])["status"] == "running")
            b = h.runs.submit("dev2", "edit", cwd=str(repo))
            await settle(lambda: h.store.get_run(b["id"])["status"] == "running")
            rt.release()
        finally:
            BW.create = orig

    asyncio.run(body())
    assert calls == [False]
