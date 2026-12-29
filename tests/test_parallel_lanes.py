"""Việc đáng lẽ song song lại chạy tuần tự (docs/dev-notes/workspace-parallel.md §H).

- Task gốc (team tách việc) có `parents` chưa xong → chờ `todo`, lead chưa lập kế hoạch (trước đây lead + task con chạy ngay, giành khoá
  với chính việc mà nó phụ thuộc).
- Subtask `isolate: true` của task gốc ĐÃ nằm trên worktree hub tạo → mỗi việc một worktree con tách từ nhánh ticket, ghép về chính nhánh đó.
Repo git tạm + `ScriptedRuntime` (không gọi claude)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from cfharness.hub import Hub
from cfharness.workspace import ensure_worktree_meta
from m3_fake import ScriptedRuntime, kind_of

BRANCH = "s1/LH-1-ticket"


def git(cwd, *args, check=True) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=check, capture_output=True, text=True, encoding="utf-8").stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    r = tmp_path / "ws" / "app"
    r.mkdir(parents=True)
    git(r, "init", "-q", "-b", "main")
    for k, v in (("user.email", "t@example.com"), ("user.name", "t"), ("core.autocrlf", "false")):
        git(r, "config", k, v)
    (r / "a.txt").write_text("a\n")
    (r / "b.txt").write_text("b\n")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "init")
    return r


async def settle(cond, timeout=60.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.03)
        if cond():
            return
    raise AssertionError("hết giờ")


def _title(spec) -> str:
    return spec.prompt.split("## Task: ", 1)[1].splitlines()[0] if "## Task: " in spec.prompt else ""


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(plan, work):
        def script(spec):
            if kind_of(spec) == "lead":
                return {"structured": plan, "text": "plan"}
            return work(_title(spec), spec) or {"text": "ok"}

        rt = ScriptedRuntime(script)
        h = Hub(hub_home, runtime=rt)
        h.config.set("tasks.tick_s", 0.05)
        h.start()
        h.agents.create({"id": "lead", "name": "Lead", "role": "planner"})
        for a in ("dev1", "dev2"):
            h.agents.create({"id": a, "name": a, "role": "coder"})
        h.teams.create({"id": "eng", "name": "Eng", "members": [{"agent_id": "lead", "role": "lead"}, {"agent_id": "dev1", "role": "worker"},
                                                                {"agent_id": "dev2", "role": "worker"}]})
        hubs.append(h)
        return h, rt

    yield _make
    for h in hubs:
        h.runs.shutting_down = True
        h.store.close()


def _plan(*subs):
    return {"summary": "s", "subtasks": [{"key": k, "title": t, "body": t, "assignee": who, **extra} for k, t, who, extra in subs]}


def _runs(h, kind):
    return [r for r in h.store.list_runs() if r["kind"] == kind]


def commit(cwd, files):
    for name, text in files.items():
        (Path(cwd) / name).write_text(text, newline="\n")
        git(cwd, "add", "--", name)
    git(cwd, "commit", "-qm", "work")


def _titles(rt):
    return [_title(s) for s in rt.specs.values() if kind_of(s) == "task"]


ONE = _plan(("a", "Child", "dev2", {}))


# ============================================================================ task gốc chờ task cha
async def test_root_waits_for_parents_before_lead_plans(make_hub):
    h, rt = make_hub(ONE, lambda title, spec: {"text": "PR is #77", "hold": title == "First"})
    first = h.tasks.create({"team": "eng", "assignee": "dev1", "title": "First", "body": "x"})
    root = h.tasks.create({"team": "eng", "title": "Review it", "body": "y", "parents": [first["id"]]})
    assert root["status"] == "todo" and root["kind"] == "root"
    await settle(lambda: "First" in _titles(rt))
    await asyncio.sleep(0.3)
    assert _runs(h, "lead") == [] and h.tasks.subtasks(root["id"]) == []
    rt.release()
    await settle(lambda: h.tasks.row(root["id"])["status"] == "done")
    lead = next(s for s in rt.specs.values() if kind_of(s) == "lead")
    assert "PR is #77" in lead.prompt  # lead lập kế hoạch với kết quả thật của task cha


async def test_link_and_unblock_keep_root_behind_open_parent(make_hub):
    h, rt = make_hub(ONE, lambda title, spec: {"hold": title == "First"})
    first = h.tasks.create({"team": "eng", "assignee": "dev1", "title": "First", "body": "x"})
    root = h.tasks.create({"team": "eng", "title": "Later", "body": "y"})
    h.tasks.link(first["id"], root["id"])
    assert h.tasks.row(root["id"])["status"] == "todo"
    h.tasks.block(root["id"], "tạm dừng")
    h.tasks.unblock(root["id"])
    assert h.tasks.row(root["id"])["status"] == "todo"
    # bản ghi cũ (trước bản sửa) còn `triage` dù cha chưa xong → dispatcher đưa về `todo`, không gọi lead
    h.tasks.update(root["id"], {"status": "triage"})
    h.dispatcher.kick()
    await settle(lambda: h.tasks.row(root["id"])["status"] == "todo")
    assert _runs(h, "lead") == []
    await settle(lambda: "First" in _titles(rt))
    rt.release()
    await settle(lambda: h.tasks.row(root["id"])["status"] == "done")


async def test_root_with_cancelled_parent_is_blocked_with_reason(make_hub):
    h, rt = make_hub(ONE, lambda title, spec: {"hold": title == "First"})
    first = h.tasks.create({"team": "eng", "assignee": "dev1", "title": "First", "body": "x"})
    root = h.tasks.create({"team": "eng", "title": "Later", "body": "y", "parents": [first["id"]]})
    await h.tasks.archive(first["id"])
    await settle(lambda: h.tasks.row(root["id"])["status"] == "blocked")
    assert "dep_gone" in h.tasks.row(root["id"])["block_reason"] and _runs(h, "lead") == []


# ============================================================================ isolate trên worktree của ticket
def _wt_root(h, repo):
    return h.tasks.create({"team": "eng", "title": "Ticket", "body": "x", "worktree": {"repo": str(repo), "branch": BRANCH, "base": "main"}})


TWO = _plan(("a", "Edit A", "dev1", {"isolate": True}), ("b", "Edit B", "dev2", {"isolate": True}),
            ("c", "Ship", "dev1", {"parents": ["a", "b"]}))


async def test_isolated_siblings_of_ticket_worktree_run_together_and_merge_into_ticket_branch(make_hub, repo):
    files = {"Edit A": {"a.txt": "A\n"}, "Edit B": {"b.txt": "B\n"}}
    seen: dict[str, tuple[str, str]] = {}

    def work(title, spec):
        if title == "Ship":
            seen["ship"] = (str(Path(spec.cwd).resolve()), (Path(spec.cwd) / "a.txt").read_text() + (Path(spec.cwd) / "b.txt").read_text())
            return {"text": "shipped"}
        commit(spec.cwd, files[title])
        return {"hold": True}

    h, rt = make_hub(TWO, work)
    root = _wt_root(h, repo)
    wt = Path(root["workspace"]["path"]).resolve()
    await settle(lambda: {"Edit A", "Edit B"} <= set(_titles(rt)))  # CÙNG LÚC: cả hai còn `hold`
    cwds = {Path(s.cwd).resolve() for s in rt.specs.values() if kind_of(s) == "task"}
    assert len(cwds) == 2 and wt not in cwds and repo.resolve() not in cwds
    rt.release()
    await settle(lambda: h.tasks.row(root["id"])["status"] == "done")
    # việc phụ thuộc chạy NGAY TRÊN worktree của ticket, thấy việc của cả hai trên nhánh ticket
    assert seen["ship"] == (str(wt), "A\nB\n")
    assert git(wt, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH and git(wt, "status", "--porcelain") == ""
    assert (repo / "a.txt").read_text() == "a\n" and git(repo, "log", "-1", "--format=%s", "main") == "init"
    for s in h.tasks.subtasks(root["id"]):
        if s["title"] != "Ship":
            assert not Path(s["workspace"]["worktree"]["path"]).exists()
    res = h.tasks.row(root["id"])["result_json"]["integration"]
    assert res["branch"] == BRANCH and len(res["merged"]) == 2
    assert h.runs.locks.list() == {}


async def test_siblings_without_isolate_still_run_one_at_a_time_on_ticket_worktree(make_hub, repo):
    plan = _plan(("a", "Edit A", "dev1", {}), ("b", "Edit B", "dev2", {}))
    h, rt = make_hub(plan, lambda title, spec: {"hold": True})
    root = _wt_root(h, repo)
    await settle(lambda: len(_titles(rt)) == 1)
    await asyncio.sleep(0.4)
    assert len(_titles(rt)) == 1
    waiting = next(s for s in h.tasks.subtasks(root["id"]) if s["status"] == "ready")
    assert waiting["wait_reason"] == "workspace_locked" and "isolation" not in waiting["workspace"]


async def test_dirty_ticket_worktree_falls_back_to_waiting(make_hub, repo):
    """Việc chưa commit trên worktree ticket không có trong nhánh → không tách (task con sẽ thiếu nó), chạy lần lượt như cũ."""
    h, rt = make_hub(TWO, lambda title, spec: {"hold": True})
    meta = ensure_worktree_meta(h, str(repo), BRANCH, "main")
    (Path(meta["path"]) / "wip.txt").write_text("wip\n")
    root = _wt_root(h, repo)
    await settle(lambda: len(_titles(rt)) == 1)
    await asyncio.sleep(0.4)
    assert len(_titles(rt)) == 1 and Path(next(s for s in rt.specs.values() if kind_of(s) == "task").cwd).resolve() == Path(meta["path"]).resolve()
    assert all("isolation" not in s["workspace"] and s["status"] != "blocked" for s in h.tasks.subtasks(root["id"]))


async def test_worktree_not_created_by_hub_is_never_split(make_hub, repo, tmp_path):
    h, rt = make_hub(TWO, lambda title, spec: {"hold": True})
    own = tmp_path / "ws" / "mine"
    git(repo, "worktree", "add", "-q", "-b", "mine", str(own), "main")
    root = h.tasks.create({"team": "eng", "title": "Ticket", "body": "x", "worktree": {"repo": str(repo), "branch": "mine", "path": str(own)}})
    await settle(lambda: len(_titles(rt)) == 1)
    await asyncio.sleep(0.4)
    assert len(_titles(rt)) == 1 and all("isolation" not in s["workspace"] for s in h.tasks.subtasks(root["id"]))


async def test_uncommitted_leftovers_at_merge_become_a_merge_task(make_hub, repo):
    """Worktree ticket còn thay đổi chưa commit lúc ghép → giao task Merge (agent commit rồi ghép), không commit hộ, không chặn cả ticket."""
    def work(title, spec):
        if title.startswith("Merge:"):
            git(spec.cwd, "add", "-A")
            git(spec.cwd, "commit", "-qm", "wip")
            br = spec.prompt.split("Branch to merge: `", 1)[1].split("`", 1)[0]
            git(spec.cwd, "merge", "-q", "--no-ff", "--no-edit", br)
            return {"text": "merged"}
        commit(spec.cwd, {"a.txt": "A\n"})
        return {"hold": True}

    h, rt = make_hub(_plan(("a", "Edit A", "dev1", {"isolate": True})), work)
    root = _wt_root(h, repo)
    wt = Path(root["workspace"]["path"])
    await settle(lambda: _titles(rt) == ["Edit A"])
    (wt / "wip.txt").write_text("wip\n")
    rt.release()
    await settle(lambda: h.tasks.row(root["id"])["status"] in ("done", "blocked"))
    assert h.tasks.row(root["id"])["status"] == "done", h.tasks.row(root["id"])["block_reason"]
    assert (wt / "a.txt").read_text() == "A\n" and git(wt, "show", "HEAD:wip.txt") == "wip"


async def test_child_leftovers_never_land_on_ticket_branch_by_themselves(make_hub, repo):
    """Việc điều tra để lại file tạm / lockfile đổi: hub không tự commit vào nhánh ticket (nhánh sẽ mở PR) — task Merge chọn file."""
    prompts = []

    def work(title, spec):
        if title.startswith("Merge:"):
            prompts.append(spec.prompt)
            return {"text": "nothing to commit"}
        return {"files": {"junk.log": "tmp\n"}}

    h, rt = make_hub(_plan(("a", "Audit A", "dev1", {"isolate": True})), work)
    root = _wt_root(h, repo)
    wt = Path(root["workspace"]["path"])
    head = git(wt, "rev-parse", "HEAD")
    await settle(lambda: h.tasks.row(root["id"])["status"] in ("done", "blocked"))
    assert h.tasks.row(root["id"])["status"] == "done", h.tasks.row(root["id"])["block_reason"]
    assert len(prompts) == 1 and "junk.log" in prompts[0]
    assert git(wt, "rev-parse", "HEAD") == head and git(wt, "status", "--porcelain") == ""
    child = next(s for s in h.tasks.subtasks(root["id"]) if s["title"] == "Audit A")
    assert (Path(child["workspace"]["worktree"]["path"]) / "junk.log").exists()  # worktree con còn thay đổi → giữ lại, không xoá


async def test_audit_without_changes_adds_no_commit(make_hub, repo):
    h, rt = make_hub(_plan(("a", "Audit A", "dev1", {"isolate": True}), ("b", "Audit B", "dev2", {"isolate": True})), lambda title, spec: {})
    root = _wt_root(h, repo)
    wt = Path(root["workspace"]["path"])
    head = git(wt, "rev-parse", "HEAD")
    await settle(lambda: h.tasks.row(root["id"])["status"] in ("done", "blocked"))
    assert h.tasks.row(root["id"])["status"] == "done" and git(wt, "rev-parse", "HEAD") == head
    assert len(h.tasks.subtasks(root["id"])) == 2
