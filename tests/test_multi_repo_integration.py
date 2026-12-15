"""Task gốc NHIỀU REPO (docs/dev-notes/workspace-parallel.md §G): mỗi repo một nhánh tích hợp `cfh/<gốc>/integration`.

Repo git tạm + `ScriptedRuntime` (không gọi claude): workspace task gốc là thư mục cha (không git) chứa hai repo; lead trả `repo` cho
từng subtask → task con của mỗi repo tách worktree + ghép vào nhánh tích hợp của repo đó, hai repo chạy song song; xung đột ở một repo chỉ
sinh task Merge cho repo đó; finalize theo từng repo; trạng thái MỘT dict cũ (trước §G) vẫn đọc được sau khởi động lại."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cfharness.dispatch.integrate import Integrator
from cfharness.dispatch.plan import validate_plan
from cfharness.hub import Hub
from m3_fake import ScriptedRuntime, kind_of
from test_workspace_parallel_integrate import _events, _plan, git, settle


def _mk_repo(r: Path, files: dict[str, str]) -> Path:
    r.mkdir(parents=True)
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "t")
    git(r, "config", "core.autocrlf", "false")
    for k, v in files.items():
        (r / k).write_text(v)
    git(r, "add", "-A")
    git(r, "commit", "-qm", "init")
    return r


@pytest.fixture
def two_repos(tmp_path) -> tuple[Path, Path, Path]:
    parent = tmp_path / "ws" / "multi"
    app = _mk_repo(parent / "app", {"a.txt": "line1\nline2\nline3\n", "b.txt": "b1\n"})
    lib = _mk_repo(parent / "lib", {"x.txt": "x1\nx2\nx3\n", "y.txt": "y1\n"})
    return parent, app, lib


def _setup(h: Hub) -> None:
    h.config.set("tasks.tick_s", 0.05)
    h.agents.create({"id": "lead", "name": "Lead", "role": "planner"})
    for a in ("dev1", "dev2", "dev3", "dev4"):
        h.agents.create({"id": a, "name": a, "role": "coder"})
    h.teams.create({"id": "eng", "name": "Eng", "members": [{"agent_id": "lead", "role": "lead"},
                                                            *[{"agent_id": a, "role": "worker"} for a in ("dev1", "dev2", "dev3", "dev4")]]})


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(plan, work, *, setup=True):
        def script(spec):
            if kind_of(spec) == "lead":
                return {"structured": plan, "text": "plan"}
            title = spec.prompt.split("## Task: ", 1)[1].splitlines()[0] if "## Task: " in spec.prompt else ""
            return work(title, spec) or {}

        rt = ScriptedRuntime(script)
        h = Hub(hub_home, runtime=rt)
        h.start()
        if setup:
            _setup(h)
        hubs.append(h)
        return h, rt

    yield _make
    for h in hubs:
        h.runs.shutting_down = True
        h.store.close()


def _root(h, path, title="Two repos"):
    return h.tasks.create({"team": "eng", "title": title, "body": "x", "workspace": {"kind": "dir", "path": str(path)}})


def _integs(row):
    ws = row["workspace"]
    out = [ws["integration"]] if isinstance(ws.get("integration"), dict) else []
    return out + list((ws.get("integrations") or {}).values())


def _by_repo(row, repo: Path):
    return next(x for x in _integs(row) if Path(x["repo"]).resolve() == repo.resolve())


# ============================================================================ hai repo → hai nhánh tích hợp, chạy song song
async def test_two_repos_get_one_integration_branch_each_and_run_concurrently(make_hub, two_repos):
    parent, app, lib = two_repos
    # app: lead xin cô lập; lib: KHÔNG xin — hai task mở cùng khoá repo lib → tự cô lập (`conflict`), trước §G thì chờ khoá
    plan = _plan(("a1", "App one", "dev1", {"repo": "app", "isolate": True}), ("a2", "App two", "dev2", {"repo": "app", "isolate": True}),
                 ("l1", "Lib one", "dev3", {"repo": "lib"}), ("l2", "Lib two", "dev4", {"repo": "lib"}))
    files = {"App one": {"a.txt": "line1\nA\nline3\n"}, "App two": {"b.txt": "B\n"},
             "Lib one": {"x.txt": "x1\nX\nx3\n"}, "Lib two": {"y.txt": "Y\n"}}
    h, rt = make_hub(plan, lambda title, spec: {"files": files.get(title, {}), "hold": True})
    root = _root(h, parent)
    rid = root["id"]
    await settle(lambda: len([s for s in rt.specs.values() if kind_of(s) == "task"]) == 4)
    work = [s for s in rt.specs.values() if kind_of(s) == "task"]
    cwds = {str(Path(s.cwd).resolve()) for s in work}
    assert len(cwds) == 4 and not cwds & {str(app.resolve()), str(lib.resolve())}  # cả 4 chạy CÙNG LÚC, không trên checkout chính
    r = h.tasks.row(rid)
    assert "integration" in r["workspace"] and len(r["workspace"]["integrations"]) == 1  # repo đầu = hình dạng cũ, repo sau = map
    ia, il = _by_repo(r, app), _by_repo(r, lib)
    assert ia["branch"] == il["branch"] == f"cfh/{rid}/integration" and ia["path"] != il["path"]
    for s in h.tasks.subtasks(rid):
        iso = s["workspace"]["isolation"]
        repo = app if s["title"].startswith("App") else lib
        assert Path(iso["repo"]).resolve() == repo.resolve() and Path(s["workspace"]["worktree"]["repo"]).resolve() == repo.resolve()
        assert s["id"] in _by_repo(r, repo)["children"]
    assert {s["workspace"]["isolation"]["reason"] for s in h.tasks.subtasks(rid) if s["title"].startswith("Lib")} <= {"conflict", "integration"}
    rt.release()
    await settle(lambda: h.tasks.row(rid)["status"] == "done")
    r = h.tasks.row(rid)
    ib = f"cfh/{rid}/integration"
    assert git(app, "show", f"{ib}:a.txt") == "line1\nA\nline3" and git(app, "show", f"{ib}:b.txt") == "B"
    assert git(lib, "show", f"{ib}:x.txt") == "x1\nX\nx3" and git(lib, "show", f"{ib}:y.txt") == "Y"
    for repo in (app, lib):  # checkout chính không bị đụng
        assert git(repo, "status", "--porcelain") == "" and git(repo, "log", "-1", "--format=%s", "main") == "init"
    res = r["result_json"]
    assert len(res["integrations"]) == 2 and res["integration"] == res["integrations"][0]
    for x in res["integrations"]:
        assert len(x["merged"]) == 2 and not x["fast_forward"]["done"] and Path(x["path"]).is_dir() and len(x["cleaned"]) == 2
    assert str(app.resolve()) in r["result_summary"] or str(app) in r["result_summary"]
    assert all(x.get("finalized") for x in _integs(r))
    assert len(_events(h, "task.integrated")) == 4 and h.runs.locks.list() == {}
    from cfharness import housekeeping as HK

    paths = {Path(x["path"]).resolve() for x in HK.worktree_list(h.store.conn)["items"]}
    assert {Path(x["path"]).resolve() for x in res["integrations"]} <= paths  # cả hai worktree tích hợp đều trong `worktree list`


# ============================================================================ xung đột ở MỘT repo → task Merge chỉ cho repo đó
async def test_conflict_in_one_repo_creates_merge_task_only_for_that_repo(make_hub, two_repos):
    parent, app, lib = two_repos
    plan = _plan(("a1", "App one", "dev1", {"repo": "app", "isolate": True}), ("a2", "App two", "dev2", {"repo": "app", "isolate": True}),
                 ("l1", "Lib one", "dev3", {"repo": "lib", "isolate": True}), ("l2", "Lib two", "dev4", {"repo": "lib", "isolate": True}))
    seen = {}

    def work(title, spec):
        if title.startswith("Merge: "):
            cwd = Path(spec.cwd)
            seen["merge_cwd"] = str(cwd.resolve())
            br = next(ln.split("`")[1] for ln in spec.prompt.splitlines() if ln.startswith("- Branch to merge:"))
            git(cwd, "merge", "--no-ff", br, check=False)
            (cwd / "a.txt").write_text("line1\nONE+TWO\nline3\n")
            git(cwd, "add", "a.txt")
            git(cwd, "commit", "-q", "--no-edit")
            return {}
        if title.startswith("App"):  # cùng một dòng → xung đột thật ở repo app
            return {"files": {"a.txt": f"line1\n{'ONE' if title.endswith('one') else 'TWO'}\nline3\n"}, "hold": True}
        return {"files": {"x.txt" if title.endswith("one") else "y.txt": f"{title}\n"}, "hold": True}

    h, rt = make_hub(plan, work)
    root = _root(h, parent)
    rid = root["id"]
    await settle(lambda: len([s for s in rt.specs.values() if kind_of(s) == "task"]) == 4)
    rt.release()
    await settle(lambda: any(s["title"].startswith("Merge: ") for s in h.tasks.subtasks(rid)))
    merges = [s for s in h.tasks.subtasks(rid) if s["title"].startswith("Merge: ")]
    assert len(merges) == 1
    r = h.tasks.row(rid)
    ia, il = _by_repo(r, app), _by_repo(r, lib)
    assert Path(merges[0]["workspace"]["path"]) == Path(ia["path"])  # task Merge chạy trên worktree tích hợp của app
    ev = _events(h, "task.integration_conflict")
    assert len(ev) == 1 and ev[0].payload["files"] == ["a.txt"]
    assert not il.get("conflicts")
    await settle(lambda: h.tasks.row(rid)["status"] == "done")
    assert seen["merge_cwd"] == str(Path(ia["path"]).resolve())
    r = h.tasks.row(rid)
    assert {m["how"] for m in _by_repo(r, app)["merged"]} == {"clean", "merge_task"}
    assert {m["how"] for m in _by_repo(r, lib)["merged"]} == {"clean"} and len(_by_repo(r, lib)["merged"]) == 2
    ib = f"cfh/{rid}/integration"
    assert git(app, "show", f"{ib}:a.txt") == "line1\nONE+TWO\nline3"
    assert git(lib, "show", f"{ib}:x.txt") == "Lib one" and git(lib, "show", f"{ib}:y.txt") == "Lib two"


# ============================================================================ fast-forward theo từng repo
async def test_fast_forward_per_repo_skips_dirty_one(make_hub, two_repos):
    parent, app, lib = two_repos
    plan = _plan(("a1", "App one", "dev1", {"repo": "app", "isolate": True}), ("l1", "Lib one", "dev3", {"repo": "lib", "isolate": True}))
    h, rt = make_hub(plan, lambda title, spec: {"files": {"b.txt" if title.startswith("App") else "y.txt": "ff\n"}})
    h.config.set("workspace.integrate.fast_forward", True)
    (lib / "x.txt").write_text("human wip\n")  # checkout chính của lib bẩn → chỉ lib không fast-forward
    root = _root(h, parent)
    await settle(lambda: h.tasks.row(root["id"])["status"] == "done")
    r = h.tasks.row(root["id"])
    ff = {Path(x["repo"]).resolve(): x["fast_forward"] for x in r["result_json"]["integrations"]}
    assert ff[app.resolve()] == {"done": True} and ff[lib.resolve()]["done"] is False and "chưa commit" in ff[lib.resolve()]["reason"]
    assert (app / "b.txt").read_text() == "ff\n" and (lib / "y.txt").read_text() == "y1\n" and (lib / "x.txt").read_text() == "human wip\n"


# ============================================================================ `repo` của subtask phải nằm trong workspace task gốc
async def test_plan_repo_outside_root_workspace_is_protocol_violation(make_hub, two_repos, tmp_path):
    parent, _app, _lib = two_repos
    other = _mk_repo(tmp_path / "ws" / "other", {"o.txt": "o\n"})
    plan = _plan(("a1", "App one", "dev1", {"repo": "app"}), ("o1", "Other", "dev2", {"repo": str(other)}))
    h, _rt = make_hub(plan, lambda title, spec: {})
    root = _root(h, parent)
    await settle(lambda: h.tasks.row(root["id"])["status"] == "blocked")
    r = h.tasks.row(root["id"])
    assert "ngoài workspace" in r["block_reason"] and not h.tasks.subtasks(root["id"])  # không tạo dở task con nào


def test_validate_plan_repo_field():
    out = validate_plan({"subtasks": [{"key": "a", "title": "t", "body": "b", "repo": " app "}, {"key": "b", "title": "t", "body": "b"}]},
                        [], lead=None)
    assert [s["repo"] for s in out] == ["app", None]
    with pytest.raises(ValueError):
        validate_plan({"subtasks": [{"key": "a", "title": "t", "body": "b", "repo": 3}]}, [], lead=None)


# ============================================================================ trạng thái MỘT dict cũ + khởi động lại
async def test_restart_reconcile_reads_old_single_dict_state(make_hub, hub_home, tmp_path):
    repo = _mk_repo(tmp_path / "ws" / "app", {"a.txt": "line1\nline2\nline3\n"})
    plan = _plan(("a", "Edit A one", "dev1", {"isolate": True}), ("b", "Edit A two", "dev2", {"isolate": True}))

    def work(title, spec):
        if title.startswith("Merge: "):
            return {}  # agent báo xong mà không ghép → task gốc blocked
        return {"files": {"a.txt": f"line1\n{'ONE' if title.endswith('one') else 'TWO'}\nline3\n"}, "hold": True}

    h, rt = make_hub(plan, work)
    root = _root(h, repo)
    rid = root["id"]
    await settle(lambda: len([s for s in rt.specs.values() if kind_of(s) == "task"]) == 2)
    rt.release()
    await settle(lambda: h.tasks.row(rid)["status"] == "blocked")
    # đưa dữ liệu về hình dạng trước §G: task con không có `isolation.repo`, task gốc chỉ có `integration` (không `children`)
    for s in h.tasks.subtasks(rid):
        ws = s["workspace"]
        if isinstance(ws.get("isolation"), dict):
            ws["isolation"].pop("repo", None)
            h.tasks.update(s["id"], {"workspace": ws})
    ws = h.tasks.row(rid)["workspace"]
    ws.pop("integrations", None)
    ws["integration"].pop("children", None)
    h.tasks.update(rid, {"workspace": ws})
    h.runs.shutting_down = True
    h.store.close()
    # khởi động lại hub trên cùng home
    h2, _rt2 = make_hub(plan, work, setup=False)
    integ = h2.tasks.row(rid)["workspace"]["integration"]
    bad = [c for c in integ["conflicts"] if c["status"] == "failed"][0]
    ix = Integrator(h2)
    child = h2.tasks.row(bad["task"])
    assert ix._integ_for_child(h2.tasks.row(rid), child)["branch"] == integ["branch"]  # không `children`, không `isolation.repo`
    ip = Path(integ["path"])
    git(ip, "merge", "--no-ff", bad["branch"], check=False)
    (ip / "a.txt").write_text("line1\nHUMAN\nline3\n")
    git(ip, "add", "a.txt")
    git(ip, "commit", "-q", "--no-edit")
    h2.tasks.unblock(rid)
    await settle(lambda: h2.tasks.row(rid)["status"] == "done")
    r = h2.tasks.row(rid)
    assert "manual" in {m["how"] for m in r["workspace"]["integration"]["merged"]} and "integrations" not in r["workspace"]
    assert "integrations" not in r["result_json"] and r["result_json"]["integration"]["branch"] == integ["branch"]
    assert subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True).stdout == ""
