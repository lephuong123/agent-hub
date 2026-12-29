"""`cfharness deps ensure --replace` không để lại gì trong cây repo: thùng rác ngoài repo, dọn an toàn với junction, khôi phục khi cài
lỗi; và không giữ khoá lockfile trong lúc chờ slot nặng. Không gọi npm: hàm cài giả, thư mục tạm."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cfharness import deps_cache, slots
from cfharness.prompt import LONG_COMMANDS
from cfharness.workspace import _make_dir_link
from test_deps_cache_heavy import Cfg, FakeInstall, _until, project

REAL_SPAWN_PURGE = deps_cache._spawn_purge


def quiet(_s: str) -> None:
    pass


@pytest.fixture
def cache(tmp_path) -> Path:
    return tmp_path / "cache"


@pytest.fixture(autouse=True)
def purges(monkeypatch) -> list:
    """Không sinh tiến trình dọn nền trong test (trừ test gọi thẳng REAL_SPAWN_PURGE); chỉ ghi lại lời gọi."""
    calls: list = []
    monkeypatch.setattr(deps_cache, "_spawn_purge", lambda cache, roots: calls.append(roots))
    monkeypatch.setattr(deps_cache, "POLL_S", 0.02)
    monkeypatch.setattr(deps_cache, "RENAME_WAIT_S", 0.01)
    return calls


def git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


def repo(d: Path) -> Path:
    project(d)
    (d / ".gitignore").write_text("/node_modules\n")
    git(d, "init", "-q")
    git(d, "add", "-A")
    git(d, "commit", "-qm", "x")
    return d


def own(p: Path) -> Path:
    (p / "node_modules" / "old-pkg").mkdir(parents=True)
    (p / "node_modules" / "old-pkg" / "f.js").write_text("old")
    return p


def untracked(d: Path) -> str:
    return git(d, "status", "--porcelain", "--untracked-files=all")


# ------------------------------------------------------------------------------------------------------------ thùng rác


def test_replace_leaves_repo_clean_and_trash_is_purged(tmp_path, cache, purges):
    a = own(repo(tmp_path / "a"))
    r = deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(), replace=True, log=quiet)
    assert r["action"] == "installed"
    assert untracked(a) == "" and not list(a.glob("node_modules.*"))
    aside = Path(r["moved_aside"])
    assert (aside / "old-pkg" / "f.js").is_file() and cache.resolve() in aside.parents
    assert purges  # dọn ở nền, không chặn ensure
    assert deps_cache.purge_trash([cache / "trash"])["removed"] == 1
    assert not aside.exists() and (a / "node_modules" / "is-number").is_dir()


def test_replace_with_cache_hit_moves_aside_and_links(tmp_path, cache):
    deps_cache.ensure(project(tmp_path / "b"), config=Cfg(cache), run=FakeInstall(), log=quiet)
    a = own(repo(tmp_path / "a"))
    inst = FakeInstall()
    r = deps_cache.ensure(a, config=Cfg(cache), run=inst, replace=True, log=quiet)
    assert r["action"] == "linked" and not inst.calls and untracked(a) == ""


@pytest.mark.parametrize("sub", ["", "web/app"])
@pytest.mark.parametrize("linked", [False, True])
def test_replace_other_volume_uses_git_excluded_folder(tmp_path, cache, monkeypatch, sub, linked):
    """Cache khác ổ: rename vẫn trong cùng ổ (trong dự án) nhưng git bỏ qua — cả ở worktree liên kết và dự án trong thư mục con."""
    main = repo(tmp_path / "main")
    if sub:
        project(main / sub)
        (main / sub / ".gitignore").write_text("node_modules\n")
        git(main, "add", "-A")
        git(main, "commit", "-qm", "sub")
    top = main
    if linked:
        top = tmp_path / "wt"
        git(main, "worktree", "add", "-q", str(top))
    p = own(top / sub if sub else top)
    monkeypatch.setattr(deps_cache, "_same_volume", lambda a, b: False)
    r = deps_cache.ensure(p, config=Cfg(cache), run=FakeInstall(), replace=True, log=quiet)
    assert r["action"] == "local" and r["ok"]
    aside = Path(r["moved_aside"])
    assert aside.is_dir() and p.resolve() in aside.parents
    assert untracked(top) == ""
    deps_cache.purge_trash([p / deps_cache.LOCAL_TRASH])
    assert not (p / deps_cache.LOCAL_TRASH).exists() and (p / "node_modules" / "is-number").is_dir()


def test_replace_refuses_when_fallback_cannot_be_ignored(tmp_path, cache, monkeypatch):
    a = own(repo(tmp_path / "a"))
    (a / ".gitignore").write_text(f"/node_modules\n!{deps_cache.LOCAL_TRASH}/\n")  # .gitignore thắng info/exclude
    monkeypatch.setattr(deps_cache, "_same_volume", lambda a, b: False)
    inst = FakeInstall()
    r = deps_cache.ensure(a, config=Cfg(cache), run=inst, replace=True, log=quiet)
    assert not r["ok"] and r["action"] == "busy" and not inst.calls
    assert (a / "node_modules" / "old-pkg").is_dir()


def test_purge_never_follows_links(tmp_path, cache):
    src = tmp_path / "my-lib"  # gói npm link tới mã nguồn thật
    (src / "deep").mkdir(parents=True)
    (src / "deep" / "code.ts").write_text("precious")
    a = own(project(tmp_path / "a"))
    _make_dir_link(src, a / "node_modules" / "my-lib")
    (a / "node_modules" / "@s").mkdir()
    _make_dir_link(src, a / "node_modules" / "@s" / "lib")
    r = deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(), replace=True, log=quiet)
    deps_cache.purge_trash([cache / "trash"])
    assert not Path(r["moved_aside"]).exists()
    assert (src / "deep" / "code.ts").read_text() == "precious"


def test_purge_only_touches_hub_entries(tmp_path, cache):
    trash = cache / "trash"
    (trash / "foreign" / "node_modules").mkdir(parents=True)  # không có owner.json
    outside = tmp_path / "outside"
    (outside / "node_modules").mkdir(parents=True)
    (outside / "owner.json").write_text(json.dumps({"by": "cfharness", "state": "disposable", "created": 0}))
    _make_dir_link(outside, trash / "linked")  # mục là liên kết → không đi theo
    extra = trash / "extra"
    (extra / "node_modules").mkdir(parents=True)
    (extra / "notes.txt").write_text("foreign")
    (extra / "owner.json").write_text(json.dumps({"by": "cfharness", "state": "disposable", "created": 0}))
    deps_cache.purge_trash([trash])
    assert (trash / "foreign" / "node_modules").is_dir()
    assert (outside / "node_modules").is_dir()
    assert (extra / "notes.txt").is_file()


def test_purge_keeps_held_entries_until_expired(tmp_path, cache):
    """Tiến trình bị kill giữa lúc cài: bản cũ còn ở trạng thái `held` — không bị dọn ngay."""
    e = cache / "trash" / "1-1"
    (e / "node_modules").mkdir(parents=True)
    owner = {"by": "cfharness", "state": "held", "created": time.time(), "project": "x"}
    (e / "owner.json").write_text(json.dumps(owner))
    assert deps_cache.purge_trash([cache / "trash"])["removed"] == 0 and e.is_dir()
    (e / "owner.json").write_text(json.dumps({**owner, "created": time.time() - 30 * 86400}))
    assert deps_cache.purge_trash([cache / "trash"])["removed"] == 1 and not e.exists()


def test_purge_tolerates_file_in_use_and_retries(tmp_path, cache, monkeypatch):
    a = own(project(tmp_path / "a"))
    (a / "node_modules" / "old-pkg" / "g.js").write_text("x")
    r = deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(), replace=True, log=quiet)
    real = os.unlink

    def locked(p, *x, **k):
        if str(p).endswith("f.js"):
            raise PermissionError(13, "in use", str(p))
        return real(p, *x, **k)

    monkeypatch.setattr(deps_cache.os, "unlink", locked)
    assert deps_cache.purge_trash([cache / "trash"]) == {"removed": 0, "left": 1}
    assert not (Path(r["moved_aside"]) / "old-pkg" / "g.js").exists()
    monkeypatch.setattr(deps_cache.os, "unlink", real)
    assert deps_cache.purge_trash([cache / "trash"]) == {"removed": 1, "left": 0}


def test_background_purge_process(tmp_path, cache):
    a = own(project(tmp_path / "a"))
    r = deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(), replace=True, log=quiet)
    REAL_SPAWN_PURGE(cache, [cache / "trash"])
    _until(lambda: not Path(r["moved_aside"]).parent.exists(), 30)


def test_gc_purges_trash_but_dry_run_does_not(tmp_path, cache):
    a = own(project(tmp_path / "a"))
    r = deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(), replace=True, log=quiet)
    assert deps_cache.gc(Cfg(cache), dry_run=True)["trash"] == {"removed": 0, "left": 1}
    assert deps_cache.gc(Cfg(cache))["trash"] == {"removed": 1, "left": 0}
    assert not Path(r["moved_aside"]).exists()


def test_existing_old_folders_in_repo_are_untouched(tmp_path, cache):
    a = own(project(tmp_path / "a"))
    (a / "node_modules.old-1-1").mkdir()
    deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(), replace=True, log=quiet)
    deps_cache.gc(Cfg(cache))
    assert (a / "node_modules.old-1-1").is_dir()


# ------------------------------------------------------------------------------------------------------------ cài lỗi / dở


def test_failed_install_restores_old_node_modules(tmp_path, cache):
    a = own(repo(tmp_path / "a"))
    r = deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(rc=1), replace=True, log=quiet)
    assert r["action"] == "install_failed" and not r["ok"] and r["restored"] and "moved_aside" not in r
    assert (a / "node_modules" / "old-pkg" / "f.js").read_text() == "old"
    assert not (a / "node_modules" / "is-number").exists()  # bản cài dở không trộn vào bản cũ
    assert untracked(a) == ""


def test_interrupted_install_restores_old_node_modules(tmp_path, cache):
    a = own(project(tmp_path / "a"))

    def boom(argv, cwd):
        FakeInstall()(argv, cwd)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        deps_cache.ensure(a, config=Cfg(cache), run=boom, replace=True, log=quiet)
    assert (a / "node_modules" / "old-pkg").is_dir() and not (a / "node_modules" / "is-number").exists()


def test_locked_node_modules_reports_busy_and_changes_nothing(tmp_path, cache, monkeypatch):
    a = own(project(tmp_path / "a"))
    real = os.rename

    def rename(s, d, *x, **k):
        if Path(s) == a.resolve() / "node_modules":
            raise PermissionError(13, "in use")
        return real(s, d, *x, **k)

    monkeypatch.setattr(deps_cache.os, "rename", rename)
    inst = FakeInstall()
    r = deps_cache.ensure(a, config=Cfg(cache), run=inst, replace=True, log=quiet)
    assert r["action"] == "busy" and not r["ok"] and not inst.calls
    assert (a / "node_modules" / "old-pkg").is_dir() and not list((cache / "trash").glob("*-*"))


def test_partial_install_is_not_reported_as_own(tmp_path, cache):
    """Trước đây: cài lỗi để lại node_modules dở, lần `ensure` sau báo "own" ok → agent tự đổi tên `node_modules.partial-*`."""
    a = project(tmp_path / "a")
    deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(rc=1), log=quiet)
    r = deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(), log=quiet)
    assert r["action"] == "incomplete" and not r["ok"] and "--replace" in r["note"]
    assert deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(), replace=True, log=quiet)["action"] == "installed"
    assert deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(), log=quiet)["action"] == "already"


def test_retry_after_kill_restores_original_not_the_partial(tmp_path, cache, monkeypatch):
    """ensure --replace bị kill giữa chừng rồi chạy lại mà vẫn lỗi: trả về bản GỐC, không phải bản cài dở."""
    a = own(project(tmp_path / "a"))
    with monkeypatch.context() as m:
        m.setattr(deps_cache._Swap, "put_back", lambda self: False)  # kill cứng: không có bước khôi phục nào chạy
        deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(rc=1), replace=True, log=quiet)
    r = deps_cache.ensure(a, config=Cfg(cache), log=quiet)
    assert r["action"] == "incomplete" and "trash" in r["note"]
    r = deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(rc=1), replace=True, log=quiet)
    assert r["restored"] and (a / "node_modules" / "old-pkg").is_dir() and not (a / "node_modules" / "is-number").exists()


def test_partial_then_finished_by_hand_is_own(tmp_path, cache):
    a = project(tmp_path / "a")
    deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(rc=1), log=quiet)
    (a / "node_modules" / ".package-lock.json").write_text("{}")  # npm ≥ 7 ghi file này khi cài xong
    assert deps_cache.ensure(a, config=Cfg(cache), log=quiet)["action"] == "own"


def test_own_note_does_not_suggest_replace_when_it_matches(tmp_path, cache):
    a = own(project(tmp_path / "a"))
    pk = {"node_modules/x": {"version": "1.0.0"}, "node_modules/fsevents": {"version": "2.0.0", "optional": True}}
    (a / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "packages": {"": {}, **pk}}))
    hidden = a / "node_modules" / ".package-lock.json"
    hidden.write_text(json.dumps({"packages": {"node_modules/x": {"version": "1.0.0"}}}))
    r = deps_cache.ensure(a, config=Cfg(cache), log=quiet)
    assert r["action"] == "own" and r["matches_lockfile"] is True and "--replace" not in r["note"]
    hidden.write_text(json.dumps({"packages": {"node_modules/x": {"version": "0.9.0"}}}))
    r = deps_cache.ensure(a, config=Cfg(cache), log=quiet)
    assert r["matches_lockfile"] is False and "--replace" in r["note"]


# ------------------------------------------------------------------------------------------------------------ chờ khoá / slot


def bg(fn, *a, **k):
    out: list = []
    t = threading.Thread(target=lambda: out.append(fn(*a, **k)), daemon=True)
    t.start()
    return t, out


def test_waiting_for_slot_does_not_hold_key_or_move_node_modules(tmp_path, cache, monkeypatch):
    """Đang chờ slot thì chưa đụng node_modules và không giữ khoá lockfile: tiến trình khác có slot cài được, bên chờ dùng lại ngay."""
    monkeypatch.setattr(deps_cache, "_spawn", lambda argv, cwd, env: pytest.fail("không được cài lại"))
    a, b = own(project(tmp_path / "a")), project(tmp_path / "b")
    home = tmp_path / "home"
    with slots.acquire(home, 1, run_id="other"):
        cfg = Cfg(cache, **{"workspace.heavy.slots": 1})
        t, out = bg(deps_cache.ensure, a, config=cfg, home=home, replace=True, log=quiet)
        _until(lambda: len(slots.waiters(home)) == 1)
        assert (a / "node_modules" / "old-pkg").is_dir()
        t2, out2 = bg(deps_cache.ensure, b, config=cfg, run=FakeInstall(), log=quiet)
        t2.join(10)
        assert out2 and out2[0]["action"] == "installed"
        t.join(10)  # slot VẪN bận
        assert out and out[0]["action"] == "linked"
    assert slots.waiters(home) == []


def test_nested_in_slot_does_not_deadlock_with_waiting_ensure(tmp_path, cache, monkeypatch):
    """`slot run -- cfharness deps ensure .` khi một ensure khác cùng lockfile đang chờ đúng slot đó (trước đây: khoá chéo)."""
    monkeypatch.setattr(deps_cache, "_spawn", lambda argv, cwd, env: FakeInstall()(argv, cwd))
    a, b = project(tmp_path / "a"), project(tmp_path / "b")
    home = tmp_path / "home"
    cfg = Cfg(cache, **{"workspace.heavy.slots": 1})
    with slots.acquire(home, 1) as i:
        t, out = bg(deps_cache.ensure, a, config=cfg, home=home, log=quiet)
        _until(lambda: len(slots.waiters(home)) == 1)
        with monkeypatch.context() as m:
            m.setattr(slots, "held_by_parent", lambda *x, **k: True)
            t2, out2 = bg(deps_cache.ensure, b, config=cfg, home=home, log=quiet)
            t2.join(10)
        assert i == 0 and out2 and out2[0]["action"] == "installed"
        t.join(10)
        assert out and out[0]["action"] == "linked"


def test_second_ensure_in_same_project_waits_for_running_install(tmp_path, cache):
    a = project(tmp_path / "a")
    started, go = threading.Event(), threading.Event()

    def slow(argv, cwd):
        FakeInstall()(argv, cwd)
        started.set()
        go.wait(10)
        return 0

    t, out = bg(deps_cache.ensure, a, config=Cfg(cache), run=slow, log=quiet)
    assert started.wait(10)
    t2, out2 = bg(deps_cache.ensure, a, config=Cfg(cache), run=FakeInstall(), log=quiet)
    time.sleep(0.2)
    assert not out2  # node_modules đang cài dở KHÔNG được báo là "own"
    go.set()
    t.join(10)
    t2.join(10)
    assert out[0]["action"] == "installed" and out2[0]["action"] == "already"


def test_slot_is_released_before_moving_into_cache(tmp_path, cache, monkeypatch):
    home = tmp_path / "home"
    seen: list = []
    monkeypatch.setattr(deps_cache, "_spawn", lambda argv, cwd, env: FakeInstall()(argv, cwd))
    real = deps_cache._store
    monkeypatch.setattr(deps_cache, "_store", lambda *a, **k: (seen.append(slots.holders(home, 2)), real(*a, **k))[1])
    r = deps_cache.ensure(project(tmp_path / "a"), config=Cfg(cache), home=home, log=quiet)
    assert r["action"] == "installed" and seen == [[]]


def test_failed_store_keeps_finished_install(tmp_path, cache, monkeypatch):
    """Cài xong (có thể mất cả giờ) mà bước đổi tên cuối vào cache lỗi → bản cài quay về dự án, không mất."""
    a = project(tmp_path / "a")
    real = os.rename

    def rename(s, d, *x, **k):
        if ".tmp-" in Path(s).name:
            raise PermissionError(13, "in use")
        return real(s, d, *x, **k)

    monkeypatch.setattr(deps_cache.os, "rename", rename)
    r = deps_cache.ensure(a, config=Cfg(cache), run=FakeInstall(), log=quiet)
    assert r["action"] == "local" and r["ok"] and (a / "node_modules" / "is-number").is_dir()


def test_slot_env_reaches_install(tmp_path, cache, monkeypatch):
    envs: list = []
    monkeypatch.setattr(deps_cache, "_spawn", lambda argv, cwd, env: (envs.append(env), FakeInstall()(argv, cwd))[1])
    deps_cache.ensure(project(tmp_path / "a"), config=Cfg(cache), home=tmp_path / "home", log=quiet)
    assert envs[0][slots.ENV_HELD].endswith(f":{os.getpid()}")


def test_prompt_tells_agents_not_to_rename_node_modules():
    assert "--replace" in LONG_COMMANDS and "node_modules.old" in LONG_COMMANDS


def test_cli_ensure_replace_end_to_end(tmp_path, cache):
    """CLI thật (tiến trình con, HOME hub tạm): cache đã có sẵn → --replace chỉ liên kết, repo sạch."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(json.dumps({"workspace": {"deps_cache": {"dir": str(cache)}}}))
    deps_cache.ensure(project(tmp_path / "b"), config=Cfg(cache), run=FakeInstall(), log=quiet)
    a = own(repo(tmp_path / "a"))
    r = subprocess.run([sys.executable, "-m", "cfharness.cli", "deps", "ensure", str(a), "--replace"], capture_output=True,
                       encoding="utf-8", timeout=60, env={**os.environ, "CFHARNESS_HOME": str(home), "PYTHONUTF8": "1"})
    assert r.returncode == 0, r.stderr
    assert deps_cache.linked_into_cache(a, cache) and untracked(a) == ""
    _until(lambda: not list((cache / "trash").glob("*-*")), 30)
