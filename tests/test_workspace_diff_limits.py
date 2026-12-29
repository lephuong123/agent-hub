"""Diff sau run phải nhanh, có trần và huỷ được (3 run thật từng kẹt 4–9 giờ vì spawn git theo từng file, repo có node_modules.old-*)."""

import asyncio
import difflib
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from cfharness import workspace as W
from cfharness.config import DEFAULTS, validate_setting
from cfharness.errors import HubError
from cfharness.hub import Hub
from cfharness.oscompat import IS_WINDOWS
from m3_fake import ScriptedRuntime


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, encoding="utf-8").stdout


def put(p, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data.encode() if isinstance(data, str) else data)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    for k, v in (("user.email", "t@example.com"), ("user.name", "t"), ("core.autocrlf", "false")):
        git(r, "config", k, v)
    put(r / "a.txt", "a1\n")
    put(r / "b.txt", "b1\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return r


def by_path(diff):
    return {f["path"]: f for f in diff["files"]}


# ============================================================================ 1. thư mục rác
JUNK = ("node_modules/x/i.js", "node_modules.old-1/x/i.js", "packages/p/node_modules.partial-2/y/i.js", "packages/p/node_modules/z/i.js")
KEPT = ("node_modules.txt", "src/node_modulesx/k.js", "packages/p/new.js", "packages/p/ünï có dấu.txt")


def test_junk_dirs_skipped_ordinary_untracked_kept(repo, tmp_path):
    put(repo / "packages/q/node_modules.old-0/pre.js", "x")
    cp = W.take_checkpoint(repo, tmp_path / "cp")
    assert cp["dirty"] == {}
    for rel in (*JUNK, *KEPT):
        put(repo / rel, "n\n")
    diff = W.compute_diff(cp, tmp_path / "cp")
    assert set(by_path(diff)) == set(KEPT)
    assert diff["revertible"] and not diff["truncated"]


def test_tracked_file_in_node_modules_still_diffed(repo, tmp_path):
    put(repo / "vendor/node_modules/lib/i.js", "v1\n")
    git(repo, "add", "-f", "-A")
    git(repo, "commit", "-q", "-m", "vendored")
    cp = W.take_checkpoint(repo, tmp_path / "cp")
    put(repo / "vendor/node_modules/lib/i.js", "v2\n")
    put(repo / "vendor/node_modules/lib/other.js", "rác\n")
    diff = W.compute_diff(cp, tmp_path / "cp")
    assert {p: f["status"] for p, f in by_path(diff).items()} == {"vendor/node_modules/lib/i.js": "modified"}
    W.revert(diff, tmp_path / "cp")
    assert (repo / "vendor/node_modules/lib/i.js").read_bytes() == b"v1\n"


def test_preexisting_junk_file_committed_by_run_is_never_deleted_by_revert(repo, tmp_path):
    """File rác có sẵn không nằm trong checkpoint; run `git add -f` nó → hub không biết bản trước → không được coi là file run tạo."""
    put(repo / "node_modules.old-1/x.js", "của người\n")
    cp = W.take_checkpoint(repo, tmp_path / "cp")
    git(repo, "add", "-f", "node_modules.old-1/x.js")
    git(repo, "commit", "-q", "-m", "run")
    diff = W.compute_diff(cp, tmp_path / "cp")
    assert not diff["revertible"] and not by_path(diff)["node_modules.old-1/x.js"]["revertible"]
    with pytest.raises(HubError):
        W.revert(diff, tmp_path / "cp")
    assert (repo / "node_modules.old-1/x.js").exists()


# ============================================================================ 2. gộp lệnh git
def test_git_spawns_do_not_grow_with_files(repo, tmp_path, monkeypatch):
    for i in range(60):
        put(repo / f"t/{i}.txt", f"{i}\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "more")
    cp = W.take_checkpoint(repo, tmp_path / "cp")
    for i in range(60):
        put(repo / f"t/{i}.txt", f"sửa {i}\n")
        put(repo / f"u/{i}.txt", f"mới {i}\n")
    n = []
    real = subprocess.Popen

    class Counting(real):
        def __init__(self, *a, **kw):
            n.append(a)
            super().__init__(*a, **kw)

    monkeypatch.setattr(subprocess, "Popen", Counting)
    diff = W.compute_diff(cp, tmp_path / "cp")
    assert len(diff["files"]) == 120 and len(n) <= 10
    assert diff["stat"] == {"files": 120, "insertions": 120, "deletions": 60}


CONTENTS = {"lf.txt": b"a\nb\n", "crlf.txt": b"a\r\nb\r\n", "noeol.txt": b"x", "empty.txt": b"", "bin.dat": bytes(range(256)) * 20,
            "dấu cách/tên é.txt": b"q\nw\n", "forced.sh": b"s\nt\n", "missing-ish.txt": b"\nabc missing\n\nabc blob 3\n"}


@pytest.mark.parametrize("autocrlf", ["true", "false"])
@pytest.mark.parametrize("windows", [True, False])
def test_batched_blobs_same_bytes_as_single(repo, monkeypatch, autocrlf, windows):
    git(repo, "config", "core.autocrlf", "false")
    put(repo / ".gitattributes", "forced.sh eol=crlf\n")
    for rel, data in CONTENTS.items():
        put(repo / rel, data)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "c")
    git(repo, "config", "core.autocrlf", autocrlf)
    monkeypatch.setattr(W, "IS_WINDOWS", windows)
    head = git(repo, "rev-parse", "HEAD").strip()
    got = {}
    for rel, known, data in W._head_blobs(str(repo), head, [*CONTENTS, "không-có.txt"], W.Budget()):
        assert known
        got[rel] = data
    assert got == {rel: W._git_blob(str(repo), head, rel) for rel in [*CONTENTS, "không-có.txt"]}
    assert got["không-có.txt"] is None and got["bin.dat"] == CONTENTS["bin.dat"]
    if windows:
        assert got["forced.sh"] == b"s\r\nt\r\n"


def test_autocrlf_revert_restores_checkout_bytes(repo, tmp_path):
    git(repo, "config", "core.autocrlf", "true")
    (repo / "a.txt").unlink()
    git(repo, "checkout", "--", "a.txt")
    before = (repo / "a.txt").read_bytes()
    assert before == b"a1\r\n"
    cp = W.take_checkpoint(repo, tmp_path / "cp")
    put(repo / "a.txt", "run\r\n")
    W.revert(W.compute_diff(cp, tmp_path / "cp"), tmp_path / "cp")
    if IS_WINDOWS:
        assert (repo / "a.txt").read_bytes() == before
        assert git(repo, "status", "--porcelain") == ""
    else:  # ngoài Windows checkpoint giữ blob thô (LF), không qua filter eol
        assert (repo / "a.txt").read_bytes() == b"a1\n"


def test_unified_matches_difflib():
    pairs = [(b"a\nb\nc\n", b"a\nx\nc\n"), (b"a\n" * 30 + b"z", b"a\n" * 29 + b"y\n"), (None, b"n\nm"), (b"o\n", None), (None, b""), (b"\xff", b"a")]
    for b, a in pairs:
        text, i, d = W._unified("f", b, a)
        if b == b"\xff":
            assert text == "Binary file f differs\n"
            continue
        want = difflib.unified_diff((b or b"").decode().splitlines(True), (a or b"").decode().splitlines(True),
                                    "a/f" if b is not None else "/dev/null", "b/f" if a is not None else "/dev/null")
        assert text == "".join(x if x.endswith("\n") else x + "\n\\ No newline at end of file\n" for x in want)


# ============================================================================ 3. trần + ngân sách thời gian
def test_max_files_truncates_and_blocks_revert(repo, tmp_path):
    cp = W.take_checkpoint(repo, tmp_path / "cp")
    for i in range(10):
        put(repo / f"n{i}.txt", "x\n")
    put(repo / "a.txt", "sửa\n")
    diff = W.compute_diff(cp, tmp_path / "cp", max_files=4)
    assert len(diff["files"]) == 4 and "a.txt" in by_path(diff)  # file track đi trước
    assert diff["truncated"] and diff["incomplete"] and diff["truncated_reason"] == "files" and not diff["revertible"]
    with pytest.raises(HubError, match="không đầy đủ"):
        W.revert(diff, tmp_path / "cp")
    assert (repo / "n0.txt").exists()
    assert not W.compute_diff(cp, tmp_path / "cp", max_files=11)["truncated"]  # vừa đúng trần


def test_time_budget_returns_promptly(repo, tmp_path, monkeypatch):
    cp = W.take_checkpoint(repo, tmp_path / "cp")
    for i in range(300):
        put(repo / f"n{i}.txt", "x\n")
    real = W._read_hashed
    monkeypatch.setattr(W, "_read_hashed", lambda *a, **k: (time.sleep(0.05), real(*a, **k))[1])
    t = time.monotonic()
    diff = W.compute_diff(cp, tmp_path / "cp", timeout_s=1.5)
    assert time.monotonic() - t < 8  # quét hết: ≥ 15 s
    assert diff["truncated_reason"] == "time" and diff["incomplete"] and not diff["revertible"] and len(diff["files"]) < 300


def test_hung_git_is_killed_by_budget(repo, tmp_path):
    """git treo (filter smudge chạy lâu) không giữ diff quá ngân sách."""
    b = W.Budget(0.5)
    t = time.monotonic()
    with pytest.raises(W.BudgetExceeded) as e:
        W._git_run(str(repo), "-c", "alias.zz=!sleep 6", "zz", budget=b)
    assert e.value.reason == "time" and time.monotonic() - t < 4


def test_truncated_checkpoint_does_not_report_preexisting_files(repo, tmp_path):
    put(repo / "a.txt", "người sửa dở\n")
    put(repo / "b.txt", "người sửa dở\n")
    for i in range(8):
        put(repo / f"pre{i}.txt", "có sẵn\n")
    cp = W.take_checkpoint(repo, tmp_path / "cp", max_files=1)
    assert cp["truncated"] and len(cp["dirty"]) == 1
    put(repo / "new.txt", "run\n")
    diff = W.compute_diff(cp, tmp_path / "cp")
    assert set(by_path(diff)) == {"new.txt"}
    assert diff["truncated"] and diff["truncated_reason"] == "checkpoint" and diff["revertible"] and not diff["incomplete"]
    # run đụng file có sẵn nằm ngoài checkpoint: báo đúng loại, nhưng không hoàn tác được (không có bản trước)
    put(repo / "b.txt", "run ghi đè lên bản sửa dở\n")
    (repo / "pre7.txt").unlink()
    diff = W.compute_diff(cp, tmp_path / "cp")
    assert {p: (f["status"], f["revertible"]) for p, f in by_path(diff).items()} == {
        "new.txt": ("added", True), "b.txt": ("modified", False), "pre7.txt": ("deleted", False)}
    assert not diff["revertible"]


def test_legacy_truncated_diff_is_not_revertible(repo, tmp_path):
    """Diff do bản cũ ghi (truncated, không có lý do) có thể gọi nhầm file có sẵn là "added" → hoàn tác sẽ XOÁ file của người."""
    put(repo / "pre.txt", "có sẵn\n")
    legacy = {"kind": "git", "root": str(repo), "truncated": True, "revertible": True,
              "files": [{"path": "pre.txt", "status": "added", "before_sha": None, "after_sha": W._sha("có sẵn\n".encode()),
                         "before_blob": None, "after_blob": None, "revertible": True}]}
    with pytest.raises(HubError):
        W.revert(legacy, tmp_path / "cp")
    assert (repo / "pre.txt").exists()


def test_huge_text_patch_is_capped_but_still_revertible(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(W, "PATCH_FILE_MAX_BYTES", 1000)
    cp = W.take_checkpoint(repo, tmp_path / "cp")
    put(repo / "a.txt", "dòng dài\n" * 500)
    put(repo / "b.txt", "b2\n")
    diff = W.compute_diff(cp, tmp_path / "cp")
    f = by_path(diff)
    assert f["a.txt"]["patch_omitted"] and "patch_omitted" not in f["b.txt"] and diff["patch_truncated"]
    assert diff["revertible"] and "a/a.txt" not in (tmp_path / "cp" / "diff.patch").read_text(encoding="utf-8")
    W.revert(diff, tmp_path / "cp")
    assert (repo / "a.txt").read_bytes() == b"a1\n"


def test_pathological_difflib_is_interrupted(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(W, "PATCH_FILE_MAX_S", 0.2)
    put(repo / "a.txt", "".join(f"l{i % 150}\n" for i in range(14000)))
    git(repo, "commit", "-qam", "big")
    cp = W.take_checkpoint(repo, tmp_path / "cp")
    put(repo / "a.txt", "".join(f"l{(i * 7) % 149}\n" for i in range(14000)))
    t = time.monotonic()
    diff = W.compute_diff(cp, tmp_path / "cp")
    assert time.monotonic() - t < 6 and by_path(diff)["a.txt"].get("patch_omitted") and diff["revertible"]


def test_unchanged_oversized_dirty_file_not_reported(repo, tmp_path):
    put(repo / "big.bin", b"x" * 5000)
    cp = W.take_checkpoint(repo, tmp_path / "cp", max_file_bytes=1000)
    assert W.compute_diff(cp, tmp_path / "cp", max_file_bytes=1000)["files"] == []
    put(repo / "big.bin", b"y" * 5000)
    f = by_path(W.compute_diff(cp, tmp_path / "cp", max_file_bytes=1000))["big.bin"]
    assert f["status"] == "modified" and not f["revertible"] and f["patch_omitted"]


def test_plain_dir_truncated_checkpoint_and_junk(tmp_path):
    d = tmp_path / "plain"
    for i in range(6):
        put(d / f"p{i}.txt", "x")
    put(d / "node_modules.old-1/x.js", "x")
    cp = W.take_checkpoint(d, tmp_path / "cp", max_files=3)
    assert cp["truncated"]
    diff = W.compute_diff(cp, tmp_path / "cp")
    assert diff["files"] == [] and diff["truncated"]
    full = W.take_checkpoint(d, tmp_path / "cp")
    assert len(full["files"]) == 6 and not full["truncated"]


# ============================================================================ 4. huỷ hợp tác
def test_cancel_event_stops_diff_and_checkpoint(repo, tmp_path):
    cp = W.take_checkpoint(repo, tmp_path / "cp")
    put(repo / "n.txt", "x\n")
    ev = threading.Event()
    ev.set()
    diff = W.compute_diff(cp, tmp_path / "cp", cancel=ev)
    assert diff["kind"] == "git" and diff["truncated_reason"] == "cancelled" and diff["incomplete"] and not diff["revertible"]
    with pytest.raises(W.BudgetExceeded):
        W.take_checkpoint(repo, tmp_path / "cp2", cancel=ev)


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(script):
        h = Hub(hub_home, runtime=ScriptedRuntime(script))
        h.config.set("tasks.tick_s", 0.05)
        h.start()
        h.agents.create({"id": "c1", "name": "C1"})
        hubs.append(h)
        return h

    yield _make
    for h in hubs:
        h.runs.shutting_down = True
        h.store.close()


async def settle(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        await asyncio.sleep(0.02)
        if cond():
            return
    raise AssertionError("hết giờ")


@pytest.fixture
def slow_diff(monkeypatch):
    """Diff chậm nhưng biết nghe lệnh huỷ — như một repo có hàng chục nghìn file."""
    real = W.compute_diff
    st = SimpleNamespace(started=threading.Event(), stubborn=False)

    def slow(cp, store, **kw):
        st.started.set()
        if st.stubborn:
            time.sleep(4)
        kw["cancel"].wait(30)
        return real(cp, store, **kw)

    monkeypatch.setattr(W, "compute_diff", slow)
    return st


async def _in_diff(hub, repo, st, **sub):
    run = hub.runs.submit("c1", "x", cwd=str(repo), **sub)
    await settle(st.started.is_set)
    return run["id"], hub.runs.active[run["id"]]


@pytest.mark.parametrize("script,outcome", [
    ({"text": "xong"}, "completed"),
    ({"subtype": "error_during_execution", "error_text": "hỏng"}, "failed"),
    ({"crash": True}, "cancelled"),
])
async def test_stop_during_diff_ends_run_and_keeps_outcome(make_hub, repo, slow_diff, script, outcome):
    hub = make_hub(lambda spec: {**script, "files": {"n.txt": "x"}})
    rid, _ = await _in_diff(hub, repo, slow_diff)
    t = time.monotonic()
    await hub.runs.stop(rid)
    await hub.runs.wait(rid, 5)
    run = hub.store.get_run(rid)
    assert time.monotonic() - t < 3 and run["status"] == outcome
    assert run["diff"]["truncated_reason"] == "cancelled"
    await settle(lambda: hub.runs.locks.list() == {} and rid not in hub.runs.active)


async def test_estop_and_timeout_during_diff(make_hub, repo, slow_diff):
    hub = make_hub(lambda spec: {"text": "xong"})
    rid, ar = await _in_diff(hub, repo, slow_diff)
    await hub.runs.set_estop(True, stop_running=True)
    await hub.runs.wait(rid, 5)
    assert hub.store.get_run(rid)["status"] == "completed"
    await hub.runs.set_estop(False)
    slow_diff.started.clear()
    rid, ar = await _in_diff(hub, repo, slow_diff)
    hub.runs._on_timeout(ar)
    await hub.runs.wait(rid, 5)
    assert hub.store.get_run(rid)["status"] == "completed"


async def test_shutdown_during_diff_keeps_result(make_hub, repo, slow_diff):
    """Daemon dừng khi agent đã xong, chỉ còn diff: run giữ kết quả thật, không thành `interrupted` rồi bị chạy lại."""
    hub = make_hub(lambda spec: {"text": "xong"})
    rid, _ = await _in_diff(hub, repo, slow_diff)
    t = time.monotonic()
    await hub.runs.shutdown()
    assert time.monotonic() - t < 5 and hub.store.get_run(rid)["status"] == "completed"
    assert rid not in (hub.store.state_get("pending_resume", []) or [])


async def test_unresponsive_diff_thread_is_abandoned(make_hub, repo, slow_diff, monkeypatch):
    from cfharness import runs as R

    monkeypatch.setattr(R, "DIFF_CANCEL_GRACE_S", 0.3)
    slow_diff.stubborn = True
    hub = make_hub(lambda spec: {"text": "xong"})
    rid, _ = await _in_diff(hub, repo, slow_diff)
    t = time.monotonic()
    await hub.runs.stop(rid)
    await hub.runs.wait(rid, 5)
    run = hub.store.get_run(rid)
    assert time.monotonic() - t < 2 and run["status"] == "completed"
    assert run["diff"]["incomplete"] and not run["diff"]["revertible"] and run["diff"]["files"] == []


async def test_stop_while_checkpointing_releases_lock(make_hub, repo, monkeypatch):
    real, started = W.take_checkpoint, threading.Event()

    def slow(*a, **kw):
        started.set()
        kw["cancel"].wait(30)
        return real(*a, **kw)

    monkeypatch.setattr(W, "take_checkpoint", slow)
    hub = make_hub(lambda spec: {"text": "xong"})
    run = hub.runs.submit("c1", "x", cwd=str(repo))
    await settle(started.is_set)
    await hub.runs.stop(run["id"])
    await settle(lambda: run["id"] not in hub.runs.active, 5)
    assert hub.store.get_run(run["id"])["status"] == "cancelled" and hub.runs.locks.list() == {}


async def test_stop_running_agent_still_gets_full_diff(make_hub, repo):
    """Huỷ khi agent còn chạy: vẫn cần diff đầy đủ của phần đã làm (để hoàn tác)."""
    hub = make_hub(lambda spec: {"hold": True, "files": {"n.txt": "x"}})
    run = hub.runs.submit("c1", "x", cwd=str(repo))
    await settle(lambda: hub.store.get_run(run["id"])["status"] == "running")
    await hub.runs.stop(run["id"])
    await hub.runs.wait(run["id"], 10)
    r = hub.store.get_run(run["id"])
    assert r["status"] == "cancelled" and [f["path"] for f in r["diff"]["files"]] == ["n.txt"] and not r["diff"]["truncated"]


# ============================================================================ nơi hiển thị + cấu hình
def test_web_view_explains_incomplete_diff():
    from cfharness.web.extra_pages import diff_view

    base = {"kind": "git", "root": "/r", "files": [], "stat": {"files": 0}, "truncated": True}
    dv = diff_view({"diff": {**base, "incomplete": True, "truncated_reason": "time", "revertible": False}}, {"status": "completed"})
    assert not dv["can_revert"] and "không đầy đủ" in dv["why_not"] and dv["incomplete"]
    legacy = {**base, "revertible": True, "files": [{"path": "x", "status": "added", "revertible": True}]}
    assert not diff_view({"diff": legacy}, {"status": "completed"})["can_revert"]


def test_config_keys_validated():
    assert DEFAULTS["workspace"]["diff_timeout_s"] == 60 and DEFAULTS["workspace"]["diff_max_files"] > 0
    validate_setting("workspace.diff_timeout_s", 5)
    validate_setting("workspace.diff_max_files", 100)
    for key, bad in (("diff_timeout_s", 0), ("diff_timeout_s", "x"), ("diff_timeout_s", 10_000), ("diff_max_files", 0), ("diff_max_files", 1.5),
                     ("diff_max_files", True)):
        with pytest.raises(ValueError):
            validate_setting(f"workspace.{key}", bad)
    with pytest.raises(ValueError):
        validate_setting("workspace", {"diff_timeout_s": 0})
