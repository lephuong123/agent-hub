"""PR-B2 "worktree cho mọi việc ghi vào repo đang bận" (docs/dev-notes/workspace-parallel.md §G) — phần GIT thuần, chạy trong THREAD.

Task đứng một mình (không thuộc task gốc tách việc) và run ad-hoc ghi vào một repo git ĐANG BỊ KHOÁ bởi session khác không chờ khoá
nữa: hub tách một worktree `cfh/<task|run id>` (từ nhánh hiện tại của repo) và cho chạy ở đó. Xong việc → nhánh để người/điều phối
viên merge (task: hub giao task Merge; run ad-hoc: nhánh ghi trong kết quả run + event).

Module này KHÔNG đụng DB/bus/config sống: mọi hàm nhận đủ dữ liệu qua tham số và chỉ chạy git/hệ tệp — bên gọi đặt nó trong
`asyncio.to_thread` rồi ghi kết quả trên event loop (đăng ký sổ worktree, cập nhật task/run, phát event). Không bao giờ commit/stash
trên checkout chính: chỉ commit TRONG worktree hub vừa tạo.

Công tắc: `workspace.isolate_busy` (mặc định true); `workspace.isolate=never` (hoặc `policies.isolate` của team) cũng tắt.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from types import SimpleNamespace
from typing import Any

from .aiotasks import spawn
from .errors import HubError
from .events import make_event

log = logging.getLogger("cfharness.busy_worktree")

_GIT_ID = ("-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false")
_DEFAULT_ID = ("-c", "user.name=cfharness", "-c", "user.email=cfharness@localhost")


def enabled(hub: Any) -> bool:
    try:
        v = hub.config.get("workspace.isolate_busy")
    except KeyError:
        return True
    return v is not False


def thread_hub(hub: Any) -> Any:
    """Bản "hub" tối thiểu cho `ensure_worktree_meta` trong thread: chỉ `config` (đọc `workspace.deps*`) + `paths`, KHÔNG có `store`
    (không ghi sổ worktree từ thread — sqlite của daemon chỉ dùng trên event loop)."""
    return SimpleNamespace(config=hub.config, paths=hub.paths, store=None)


def branch_for(repo: str, ident: str) -> str:
    """Tên nhánh cho task/run `ident`: `cfh/<ident>`; vướng ref có sẵn → `cfh/<ident>-wt`, `cfharness-wt/<ident>`."""
    from .workspace import _git, ref_collision

    for b in (f"cfh/{ident}", f"cfh/{ident}-wt", f"cfharness-wt/{ident}"):
        if _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{b}").returncode == 0:
            continue  # nhánh đã có (lần tách trước bỏ dở…) → không dùng lại việc của người khác
        if ref_collision(repo, b) is None:
            return b
    raise HubError(f"không chọn được tên nhánh cho {ident}: mọi tên `cfh/{ident}…` đều vướng ref có sẵn")


def create(th: Any, repo: str, ident: str, origin_path: str, deps_mode: str) -> dict[str, Any]:
    """Tạo worktree + nhánh mới cho `ident` từ nhánh hiện tại của `repo` (HEAD tách rời → từ commit HEAD). Trả
    `{meta, branch, base, path}` — `path` = thư mục tương ứng với `origin_path` trong worktree (giữ thư mục con)."""
    from .workspace import _git, _head_name, ensure_worktree_meta

    if _git(repo, "rev-parse", "--verify", "-q", "HEAD").returncode != 0:
        raise HubError(f"repo {repo} chưa có commit nào — không tách worktree được")
    base = _head_name(repo)
    branch = branch_for(repo, ident)
    meta = ensure_worktree_meta(th, repo, branch, base, deps_mode=deps_mode, validate=False)
    return {"meta": meta, "branch": branch, "base": meta.get("base") or base, "path": mapped_path(origin_path, repo, meta["path"])}


def mapped_path(origin_path: str, repo: str, wt_path: str) -> str:
    """Thư mục con `origin_path` của repo → thư mục tương ứng trong worktree (không có → gốc worktree)."""
    rel = os.path.relpath(os.path.realpath(origin_path), os.path.realpath(repo))
    p = wt_path if rel in (".", "") or rel.startswith("..") else os.path.join(wt_path, rel)
    return p if os.path.isdir(p) else wt_path


def _ident_args(cwd: str) -> tuple[str, ...]:
    from .workspace import _git

    have = _git(cwd, "config", "user.email").stdout.strip() and _git(cwd, "config", "user.name").stdout.strip()
    return _GIT_ID + (() if have else _DEFAULT_ID)


def finish(wt: str, base: str | None, message: str) -> dict[str, Any]:
    """Việc trong worktree xong: auto-commit thay đổi chưa commit (trong WORKTREE, không bao giờ checkout chính; bỏ liên kết
    node_modules), rồi đếm commit của nhánh chưa có trong `base`. Trả `{committed, commit, ahead, error?}` (không ném lỗi git)."""
    from .workspace import _git, _status_paths

    out: dict[str, Any] = {"committed": False, "commit": None, "ahead": None}
    if not os.path.isdir(wt):
        out["error"] = f"worktree {wt} không còn"
        return out
    try:
        with os.scandir(wt) as it:
            links = {x.name for x in it if x.is_junction() or x.is_symlink()}
        dirty = [p for p in _status_paths(wt) if p.rstrip("/") not in links]
        if dirty:
            _git(wt, "add", "-A")
            for name in links:  # liên kết deps đã bị info/exclude bỏ qua; phòng hờ khi chưa — không bao giờ commit liên kết
                _git(wt, "reset", "-q", "--", name)
            c = _git(wt, *_ident_args(wt), "commit", "--no-verify", "-m", message[:300])
            out["committed"] = c.returncode == 0
            if c.returncode != 0:
                out["error"] = (c.stderr or c.stdout).strip()[:300] or "git commit thất bại"
        out["commit"] = _git(wt, "rev-parse", "HEAD").stdout.strip() or None
        if base and _git(wt, "rev-parse", "--verify", "-q", f"{base}^{{commit}}").returncode == 0:
            r = _git(wt, "rev-list", "--count", f"{base}^{{commit}}..HEAD")
            out["ahead"] = int(r.stdout.strip() or 0) if r.returncode == 0 else None
    except (HubError, OSError, ValueError) as e:
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    return out


def merged_into(repo: str, branch: str, base: str | None) -> bool:
    """Nhánh `branch` đã nằm trong `base` (ở repo chính)?"""
    from .workspace import _git

    if not base:
        return False
    if _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").returncode != 0:
        return False
    return _git(repo, "merge-base", "--is-ancestor", f"refs/heads/{branch}", f"{base}^{{commit}}").returncode == 0


def merge_task_body(t: dict[str, Any], branch: str, base: str | None, repo: str, ahead: int | None) -> str:
    """Prompt (tiếng Anh) của task Merge cho task đứng một mình đã làm trong worktree riêng."""
    tgt = f"`{base}`" if base else "the branch currently checked out"
    return "\n".join([
        f"cfharness ran task {t['id']} (\"{t.get('title')}\") in a separate git worktree because the repository was busy with another "
        f"session. Its work is on branch `{branch}` ({ahead if ahead is not None else 'some'} commit(s) ahead of {tgt}). Merge it into the "
        "main checkout.",
        "",
        f"- Working directory: the main checkout `{repo}`.",
        f"- Branch to merge: `{branch}`. Target branch: {tgt}.",
        "",
        "Steps:",
        f"1. Check `git status` and the current branch. If the checkout is not on {tgt}, or has uncommitted changes in files the branch "
        "touches, do NOT stash, reset, discard or switch branches: call task_block explaining what a human must decide.",
        f"2. `git merge --no-ff {branch}`.",
        "3. Resolve every conflict keeping the intent of BOTH sides; build/test what the conflicting files touch if the project has a "
        "quick check.",
        "4. Commit the merge (`git commit --no-edit`). Do not push, do not delete the branch, do not touch other worktrees.",
        "If you cannot merge safely, call task_block with what a human must decide.",
    ])


# ============================================================================ run ad-hoc / lịch (RunManager.tick)
MAX_JOBS_PER_REPO = 4  # = dispatch.integrate.BUSY_JOBS_PER_REPO
AUTO_RUN_KINDS = ("adhoc", "schedule")  # run task đi qua dispatcher (Integrator); run kỹ thuật/điều phối viên không có cwd repo người


class RunIsolator:
    """Run ad-hoc/lịch MỚI (không resume, không run cha) có cwd trong repo git mà khoá repo đang bị session khác giữ → tách worktree
    `cfh/<run id>` trong THREAD, đổi cwd của run sang worktree rồi `tick` lại (khoá lấy ĐỒNG BỘ trong tick như mọi run — H-21). Run
    xong → `finalize` auto-commit TRONG worktree (thread) và ghi nhánh vào kết quả run + event `run.completed{isolation}`."""

    def __init__(self, runs: Any) -> None:
        self.runs = runs
        self.hub = runs.hub
        self._jobs: dict[str, str] = {}  # run id → repo đang tách
        self._skip: set[str] = set()  # run đã thử tách thất bại → chờ khoá như cũ (không thử lại mỗi tick)

    def pending(self, rid: str) -> bool:
        return rid in self._jobs

    def _eligible(self, run: dict[str, Any], primary: str | None) -> str | None:
        """Gốc repo nếu run được tách, ngược lại None. Chỉ đọc RAM/DB + `lock_git_root` (cache ngắn) — gọi trong tick."""
        from .workspace import lock_git_root

        if not primary or run["id"] in self._skip or not enabled(self.hub):
            return None
        try:
            if self.hub.config.get("workspace.isolate") == "never":
                return None
        except KeyError:
            pass
        opts = run.get("run_opts") or {}
        if run.get("kind") not in AUTO_RUN_KINDS or run.get("task_id") or run.get("resumed_from_session") or run.get("parent_run_id"):
            return None
        if opts.get("isolation") or opts.get("read_only") or opts.get("workspace_kind") not in (None, "dir") or opts.get("filehub_lane"):
            return None
        cwd = run.get("cwd")
        if not cwd or str(cwd).startswith("filehub:"):
            return None
        repo = lock_git_root(str(cwd))
        if repo is None or os.path.normcase(repo) != os.path.normcase(os.path.realpath(primary)):
            return None  # khoá đang chặn không phải repo của cwd (vd extra_write_roots) → worktree không giúp gì
        if not self.runs.locks.blockers([primary], run.get("session_id")):
            return None
        return repo

    def maybe_start(self, run: dict[str, Any], primary: str | None) -> bool:
        """Gọi trong `RunManager.tick` khi run không lấy được khoá. True = đang tách (run chờ `isolating`)."""
        rid = run["id"]
        if rid in self._jobs:
            return True
        repo = self._eligible(run, primary)
        if repo is None:
            return False
        if sum(1 for r in self._jobs.values() if r == repo) >= MAX_JOBS_PER_REPO:
            return True  # đủ số lần tách song song trên repo này → lượt sau
        from .workspace import _deps_mode, validate_workspace

        try:
            validate_workspace(self.hub, {"kind": "dir", "path": repo}, "repo của worktree")
            validate_workspace(self.hub, {"kind": "dir", "path": os.path.join(os.path.dirname(repo), "_wt")}, "thư mục worktree")
            asyncio.get_running_loop()
        except (HubError, RuntimeError) as e:
            log.info("không tách worktree cho run %s: %s", rid, e)
            self._skip.add(rid)
            return False
        self._jobs[rid] = repo
        spawn(self._job(rid, repo, str(run["cwd"]), _deps_mode(self.hub)), name=f"isolate-run:{rid}")
        return True

    async def _job(self, rid: str, repo: str, cwd: str, deps_mode: str) -> None:
        try:
            try:
                built = await asyncio.to_thread(create, thread_hub(self.hub), repo, rid, cwd, deps_mode)
            except (HubError, OSError, subprocess.TimeoutExpired) as e:
                log.warning("tách worktree cho run %s thất bại — chờ khoá như cũ", rid, exc_info=True)
                self._skip.add(rid)
                self.hub.publish(make_event("run.isolated", (self.hub.store.get_run(rid) or {}).get("agent_id"),
                                            {"ok": False, "repo": repo, "error": str(getattr(e, "message", e))[:300]}, run_id=rid))
                return
            self._apply(rid, repo, cwd, built)
        except Exception:  # pragma: no cover - run không kẹt `isolating`: lượt sau chờ khoá như cũ
            log.exception("tách worktree cho run %s lỗi", rid)
            self._skip.add(rid)
        finally:
            self._jobs.pop(rid, None)
            self.runs.tick()

    def _apply(self, rid: str, repo: str, cwd: str, built: dict[str, Any]) -> None:
        from .store import now_iso
        from .workspace import register_worktree

        meta = built["meta"]
        register_worktree(self.hub.store, meta)
        run = self.hub.store.get_run(rid)
        if run is None or run.get("status") != "queued" or str(run.get("cwd") or "") != cwd:
            log.info("run %s đổi trong lúc tách worktree — không gắn worktree %s", rid, meta.get("path"))
            return
        opts = dict(run.get("run_opts") or {})
        extra = opts.get("extra_write_roots")
        if extra:  # gốc ghi thêm nằm trong repo → thư mục tương ứng trong worktree (không ghi/khoá repo chính)
            opts["extra_write_roots"] = [_remap(str(x), repo, meta["path"]) for x in extra]
        opts["isolation"] = {"reason": "busy", "repo": repo, "branch": built["branch"], "base": built["base"], "path": meta["path"],
                             "origin_cwd": cwd, "at": now_iso()}
        self.hub.store.update_run(rid, {"cwd": built["path"], "run_opts": opts})
        self.hub.publish(make_event("run.isolated", run["agent_id"], {"ok": True, "repo": repo, "branch": built["branch"], "base": built["base"],
                                                                      "path": meta["path"], "origin_cwd": cwd}, run_id=rid,
                                    session_id=run.get("session_id")))

    @staticmethod
    def inherit(parent: dict[str, Any] | None, cwd: str | None) -> dict[str, Any] | None:
        """Run nối tiếp (continue/resume/khôi phục) chạy CÙNG worktree với run cha → mang theo `isolation` (không tách lại)."""
        iso = ((parent or {}).get("run_opts") or {}).get("isolation")
        if not isinstance(iso, dict) or not cwd or not parent or not parent.get("cwd"):
            return None
        if os.path.normcase(os.path.realpath(str(cwd))) != os.path.normcase(os.path.realpath(str(parent["cwd"]))):
            return None
        return {k: v for k, v in iso.items() if k != "result"}

    async def finalize(self, run_id: str, outcome: str) -> dict[str, Any] | None:
        """Run có `isolation` vừa kết thúc: auto-commit trong worktree (THREAD) + ghi kết quả vào `run_opts.isolation.result`. Trả
        `{branch, base, path, origin_cwd, commit, ahead, committed}` cho payload event; None = run không chạy trên worktree tách."""
        run = self.hub.store.get_run(run_id) or {}
        opts = dict(run.get("run_opts") or {})
        iso = opts.get("isolation")
        if not isinstance(iso, dict) or not iso.get("path"):
            return None
        res: dict[str, Any] = {}
        if outcome in ("completed", "blocked"):
            res = await asyncio.to_thread(finish, str(iso["path"]), iso.get("base"), f"cfh: run {run_id}")
        out = {k: iso.get(k) for k in ("branch", "base", "path", "origin_cwd")}
        out.update({k: res.get(k) for k in ("commit", "ahead", "committed", "error") if res.get(k) is not None})
        opts["isolation"] = {**iso, "result": {k: v for k, v in out.items() if k in ("commit", "ahead", "committed", "error")}}
        self.hub.store.update_run(run_id, {"run_opts": opts})
        return out


def _remap(path: str, repo: str, wt: str) -> str:
    rp = os.path.realpath(path)
    rel = os.path.relpath(rp, os.path.realpath(repo))
    if rel == "." or not rel.startswith(".."):
        return wt if rel == "." else os.path.join(wt, rel)
    return path


def note(iso: dict[str, Any]) -> str:
    """Dòng hub (tiếng Việt) nối vào tóm tắt run: việc nằm trên nhánh nào, merge thế nào."""
    ahead = iso.get("ahead")
    more = f"{ahead} commit so với `{iso.get('base')}`" if ahead is not None else f"tách từ `{iso.get('base')}`"
    return (f"[cfharness] Repo {iso.get('origin_cwd')} đang bận nên run chạy trên worktree riêng {iso.get('path')} — việc nằm trên nhánh "
            f"`{iso.get('branch')}` ({more}). Hub KHÔNG merge/push: tự merge vào checkout chính khi thấy ổn.")
