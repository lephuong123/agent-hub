"""Luồng D workspace song song — tự cô lập & tích hợp (docs/dev-notes/workspace-parallel.md §D).

Task con của một task gốc tách việc (`kind=root`) có thể được hub tách vào git worktree riêng lúc DISPATCH (không phải lúc tạo):
quyết định dựa trên trạng thái khoá THẬT ngay trước khi run chạy, và worktree được tạo đồng bộ trước `runs.submit`.

- Chế độ (`mode`): `workspace.isolate` (never|auto|always, mặc định auto) ← `policies.isolate` của team ghi đè. Task: `workspace.isolate`
  = true (lead yêu cầu qua kế hoạch / hub-self `task_create`) → cô lập khi chế độ ≠ never; = false → không cô lập task đó.
  `auto`: cô lập khi task yêu cầu, khi khoá repo đang bị giữ (`_lock_block`), khi có task mở KHÁC (không phải hậu duệ) cùng khoá
  (`TaskService._same_lock_tasks`), hoặc khi task gốc đã có nhánh tích hợp trên repo đó (giữ mọi phần việc về một chỗ).
  Không cô lập: task đã từng chạy (thay đổi dở nằm ở chỗ cũ), agent chỉ đọc, không phải repo git, task đã có worktree, task con
  có tổ tiên đã chạy thẳng trên checkout chính (cần thấy thay đổi chưa commit của nó).
- Nhánh: tích hợp `cfh/<root id>/integration` (worktree riêng, tạo lười từ nhánh hiện tại của repo ở lần cô lập đầu), task con
  `cfh/<root id>/<task id>` tách từ nhánh tích hợp. Vướng ref (`refs/heads/cfh/<root id>` của đường B cũ…) → tiền tố khác
  (`cfh/<root id>-int`, `cfharness-int/<root id>`).
- Task con `done` → ghép (giữ khoá cả worktree tích hợp lẫn worktree con): auto-commit thay đổi chưa commit của task con,
  `merge --no-ff` (rerere bật qua `-c`, không hook). Xung đột chỉ ở lockfile → lấy bản nhánh tích hợp + cờ `needs_lockfile_refresh`;
  thử lại `-Xignore-space-change` (chỉ khoảng trắng); còn lại → `merge --abort` + task `merge` cho assignee của task con (workspace =
  worktree tích hợp). Task merge xong mà nhánh chưa được ghép / bị blocked → task gốc `blocked` kèm lý do rõ.
- Task gốc xong → để nguyên nhánh tích hợp (không push; fast-forward base ở checkout chính chỉ khi
  `workspace.integrate.fast_forward` + checkout chính sạch + đang ở base), báo trong kết quả, gỡ worktree con (`remove_worktree`).

- PR-B2 (§G, busy_worktree.py): task ĐỨNG MỘT MÌNH trên repo đang bị khoá → worktree `cfh/<task>` (lý do `busy`, `isolation.standalone`),
  xong → task `Merge: …` trên checkout chính (`_standalone_done`). Git của mọi lần tách chạy trong THREAD (`_plan` loop → `_build_isolation`
  thread → `_apply_isolation` loop); task chờ `isolating`.

Trạng thái ở `tasks.workspace.integration` của task gốc: `{repo, branch, prefix, base, base_commit, path, worktree, children,
merged, conflicts, pending, needs_lockfile_refresh, finalized}`. Task con cô lập: `workspace.isolation = {root, reason,
origin_path, repo, at}`; task merge: `workspace.merge_for = <task con>`. Event `task.isolated`, `task.integrated`,
`task.integration_conflict`.

Task gốc ĐÃ nằm trên worktree hub tạo (nhánh ticket — §H): subtask `isolate: true` tách worktree con từ nhánh ticket; nhánh tích hợp
CHÍNH LÀ nhánh ticket (`integration.in_place`) nên việc phụ thuộc / push / PR vẫn chạy trên worktree ticket và thấy việc đã ghép.
Chỉ theo yêu cầu của lead (không tự tách khi trùng khoá); worktree ticket còn thay đổi chưa commit → không tách, chờ khoá như cũ.

Task gốc NHIỀU REPO (§G "đa repo", 2026-12): mỗi repo một nhánh tích hợp `cfh/<gốc>/integration` (trong repo đó) + worktree riêng.
`workspace.integration` giữ trạng thái của repo ĐẦU TIÊN (hình dạng cũ — task gốc cũ đọc được nguyên, không migration);
repo thứ hai trở đi ở `workspace.integrations = {<gốc repo đã chuẩn hoá>: <cùng hình dạng>}`. Mọi đường (tách, ghép, xung đột →
task Merge, gate, finalize/fast-forward, reconcile) chạy THEO TỪNG REPO: xung đột ở repo A chỉ xếp hàng việc ghép của repo A.
Task con biết repo của mình qua `isolation.repo` (task cũ không có → tra `integration.children` / `worktree.repo`).
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import subprocess
import time
from typing import TYPE_CHECKING, Any, Callable

from ..aiotasks import spawn
from ..errors import HubError
from ..store import now_iso

if TYPE_CHECKING:
    from ..hub import Hub

log = logging.getLogger("cfharness.dispatch.integrate")

ISOLATE_MODES = ("never", "auto", "always")
# lockfile: xung đột chỉ ở các file này → lấy bản của nhánh tích hợp, cờ needs_lockfile_refresh (sinh lại lockfile ngoài phạm vi)
MERGE_LOCKFILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "npm-shrinkwrap.json", "bun.lockb", "Cargo.lock", "poetry.lock",
                   "uv.lock", "Pipfile.lock", "Gemfile.lock", "composer.lock", "go.sum")
INTERNAL_WS_KEYS = ("integration", "integrations", "isolation", "merge_for")  # chỉ hub ghi — tasks.create bỏ khi nhận từ ngoài
_GIT_ID = ("-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false")
_DEFAULT_ID = ("-c", "user.name=cfharness", "-c", "user.email=cfharness@localhost")


class IntegrationError(HubError):
    """Lỗi git khi ghép (không phải xung đột nội dung) — task gốc bị chặn kèm lý do."""


# lỗi có thể gặp khi chạy git trong bước ghép: HubError (git status lỗi…), OSError (không chạy được git), git treo quá timeout
GIT_FAILURES = (HubError, OSError, subprocess.TimeoutExpired)
# cô lập thất bại với các lý do này → CHẶN task (không lặng lẽ chạy trên checkout chính, nơi việc của nó không vào nhánh tích hợp)
ISOLATE_STRICT = ("requested", "integration", "always")
TICKET = "ticket_worktree"  # lý do tách từ worktree của ticket (§H) — không strict: tách không được thì chờ khoá như cũ
ISOLATING = "isolating"  # wait reason: đang tạo worktree trong thread (PR-B2)
BUSY_JOBS_PER_REPO = 4  # số lần tách worktree song song trên một repo (nhánh khác nhau; git khoá ref/thư mục worktree riêng từng cái)


def _err_text(e: BaseException) -> str:
    return e.message if isinstance(e, HubError) else f"{type(e).__name__}: {e}"


def _rkey(repo: str) -> str:
    """Khoá của một repo trong `workspace.integrations` (gốc repo đã chuẩn hoá)."""
    return os.path.normcase(os.path.realpath(repo))


def is_lockfile(rel: str) -> bool:
    return rel.replace("\\", "/").rsplit("/", 1)[-1] in MERGE_LOCKFILES


class Integrator:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self._jobs: dict[str, float] = {}  # task id → lúc bắt đầu tách worktree (đang chạy trong thread)
        self._job_repos: dict[str, str] = {}  # task id → repo đang tách
        self._job_roots: dict[str, str | None] = {}  # task id → task gốc (None = task đứng riêng)

    @property
    def tasks(self):
        return self.hub.tasks

    @property
    def store(self):
        return self.hub.store

    # ------------------------------------------------------------------ chế độ
    def mode(self, t: dict[str, Any]) -> str:
        m = None
        if t.get("team_id"):
            try:
                m = self.hub.teams.policies(t["team_id"]).isolate
            except HubError:
                m = None
        if m is None:
            try:
                m = self.hub.config.get("workspace.isolate")
            except KeyError:
                m = None
        return m if m in ISOLATE_MODES else "auto"

    # ------------------------------------------------------------------ trạng thái trên task gốc
    @staticmethod
    def _ws(t: dict[str, Any] | None) -> dict[str, Any]:
        ws = (t or {}).get("workspace")
        return ws if isinstance(ws, dict) else {}

    def state(self, root: dict[str, Any] | None) -> dict[str, Any] | None:
        """Nhánh tích hợp của repo ĐẦU TIÊN (hình dạng cũ). Nhiều repo → `states` / `state_for`."""
        integ = self._ws(root).get("integration")
        return integ if isinstance(integ, dict) else None

    def states(self, root: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Mọi nhánh tích hợp của task gốc (repo đầu tiên trước). Đọc cả hình dạng cũ (chỉ `integration`)."""
        ws = self._ws(root)
        out: list[dict[str, Any]] = []
        first = ws.get("integration")
        if isinstance(first, dict):
            out.append(first)
        extra = ws.get("integrations")
        if isinstance(extra, dict):
            seen = {_rkey(str(x.get("repo") or "")) for x in out if x.get("repo")}
            for v in extra.values():
                if isinstance(v, dict) and v.get("repo") and _rkey(str(v["repo"])) not in seen:
                    seen.add(_rkey(str(v["repo"])))
                    out.append(v)
        return out

    def state_for(self, root: dict[str, Any] | None, repo: str | None) -> dict[str, Any] | None:
        """Nhánh tích hợp của task gốc trên `repo` (None = chưa có)."""
        if not repo:
            return None
        k = _rkey(repo)
        return next((x for x in self.states(root) if x.get("repo") and _rkey(str(x["repo"])) == k), None)

    def _integ_for_child(self, root: dict[str, Any] | None, t: dict[str, Any] | None) -> dict[str, Any] | None:
        """Nhánh tích hợp mà task con cô lập `t` ghép vào: theo `children` (mọi phiên bản), rồi `isolation.repo` / `worktree.repo`."""
        sts = self.states(root)
        if not sts or t is None:
            return None
        hit = next((x for x in sts if t["id"] in (x.get("children") or {})), None)
        if hit is not None:
            return hit
        ws = self._ws(t)
        repo = (ws.get("isolation") or {}).get("repo") if isinstance(ws.get("isolation"), dict) else None
        repo = repo or ((ws.get("worktree") or {}).get("repo") if isinstance(ws.get("worktree"), dict) else None)
        hit = self.state_for(root, str(repo)) if repo else None
        return hit if hit is not None else (sts[0] if len(sts) == 1 else None)

    def _save(self, root_id: str, integ: dict[str, Any], base_ws: dict[str, Any] | None = None) -> None:
        """Ghi trạng thái MỘT nhánh tích hợp: repo của `integration` (hoặc chưa có) → `integration`; repo khác → `integrations[repo]`."""
        root = self.tasks.row(root_id)
        ws = dict(self._ws(root) or base_ws or {})
        first = ws.get("integration")
        repo = str(integ.get("repo") or "")
        if not isinstance(first, dict) or not repo or not first.get("repo") or _rkey(str(first["repo"])) == _rkey(repo):
            ws["integration"] = integ
        else:
            extra = dict(ws["integrations"]) if isinstance(ws.get("integrations"), dict) else {}
            extra[_rkey(repo)] = integ
            ws["integrations"] = extra
        self.tasks.update(root_id, {"workspace": ws})

    def _root_of(self, t: dict[str, Any]) -> dict[str, Any] | None:
        rid = t.get("origin_task_id")
        root = self.tasks.maybe(rid) if rid else None
        return root if root is not None and root.get("kind") == "root" else None

    # ------------------------------------------------------------------ quyết định cô lập (lúc dispatch)
    def _ancestors(self, tid: str) -> list[dict[str, Any]]:
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        stack = list(self.tasks.parents(tid))
        while stack:
            p = stack.pop()
            if p in seen:
                continue
            seen.add(p)
            row = self.tasks.maybe(p)
            if row is not None:
                out.append(row)
                stack += self.tasks.parents(p)
        return out

    def wait_reason(self, t: dict[str, Any]) -> str | None:
        """Task con mà một tổ tiên (cô lập) chưa được ghép xong vào nhánh tích hợp → chờ (`integration_pending`): nhánh của nó tách
        từ nhánh tích hợp nên phải có việc của cha trước."""
        from ..workspace import lock_git_root

        root = self._root_of(t)
        sts = self.states(root)
        if not sts:
            return None
        merged = {m.get("task") for x in sts for m in x.get("merged") or []}
        tp = self._ws(t).get("path")
        mine = lock_git_root(str(tp)) if tp and not str(tp).startswith("filehub:") else None
        for a in self._ancestors(t["id"]):
            iso = self._ws(a).get("isolation")
            if isinstance(iso, dict) and iso.get("root") == (root or {}).get("id") and a["id"] not in merged:
                ai = self._integ_for_child(root, a)
                if mine and ai is not None and _rkey(str(ai.get("repo") or "")) != _rkey(mine):
                    continue  # tổ tiên ghép vào nhánh tích hợp của repo KHÁC → nhánh của task này không cần việc đó
                return "integration_pending"
        return None

    def _on_ticket_worktree(self, t: dict[str, Any], root: dict[str, Any] | None) -> bool:
        """`t` (lead yêu cầu `isolate`) dùng chung worktree của task gốc, và worktree đó do HUB tạo (sổ worktree — không tin metadata)."""
        from ..workspace import registered_worktree

        mine, theirs = self._ws(t).get("worktree"), self._ws(root).get("worktree")
        if root is None or self._ws(t).get("isolate") is not True or not isinstance(mine, dict) or not isinstance(theirs, dict):
            return False
        path = str(mine.get("path") or "")
        return bool(path) and _rkey(path) == _rkey(str(theirs.get("path") or "")) and registered_worktree(self.store, path) is not None

    def isolation_reason(self, t: dict[str, Any], agent_id: str, *, lock_blocked: Callable[[], bool]) -> str | None:
        from ..busy_worktree import enabled as busy_enabled
        from ..runs import _agent_read_only
        from ..workspace import lock_git_root

        ws = self._ws(t)
        if t.get("kind") != "task" or ws.get("kind") != "dir" or not ws.get("path"):
            return None
        if ws.get("merge_for") or ws.get("isolation"):
            return None
        root = self._root_of(t)
        ticket = ws.get("worktree") is not None
        if ticket and not self._on_ticket_worktree(t, root):
            return None
        if root is None and not busy_enabled(self.hub):
            return None  # task đứng riêng + `workspace.isolate_busy` tắt → hành vi cũ (chờ khoá / người tạo task kèm `worktree`)
        if int(t.get("attempts") or 0) > 0 or self.tasks.last_work_run(t["id"]) is not None:
            return None  # đã chạy ở chỗ cũ: thay đổi dở nằm đó, resume phải chạy cùng chỗ
        ag = self.store.get_agent(agent_id)
        if ag is None or _agent_read_only(ag):
            return None
        mode, want = self.mode(t), ws.get("isolate")
        if mode == "never" or want is False:
            return None
        repo = lock_git_root(str(ws["path"]))  # cache ngắn (cùng hàm tính khoá) — không thêm tiến trình git trên event loop mỗi tick
        if repo is None:
            return None
        if root is None:
            # PR-B2: task đứng một mình — CHỈ khi repo đang bận (khoá do session khác giữ / run ghi cùng repo đang xếp hàng): worktree
            # `cfh/<task>` thay vì chờ; xong → task Merge (không có nhánh tích hợp để ghép tự động)
            return "busy" if lock_blocked() else None
        if ticket:  # việc của tổ tiên nằm trong commit của nhánh ticket; còn thay đổi chưa commit → `_ticket_git` từ chối tách
            return TICKET
        for a in self._ancestors(t["id"]):  # tổ tiên đã ghi thẳng checkout chính của repo này → phải chạy cùng chỗ để thấy việc đó
            aws = self._ws(a)
            if aws.get("kind") == "dir" and aws.get("path") and not aws.get("worktree") and (lock_git_root(str(aws["path"])) or "") == repo \
                    and self.tasks.last_work_run(a["id"]) is not None:
                return None
        integ = self.state_for(root, repo)  # task gốc nhiều repo: mỗi repo một nhánh tích hợp (§G)
        if mode == "always":
            return "always"
        if want is True:
            return "requested"
        if integ:
            return "integration"
        if lock_blocked():
            return "conflict"
        exclude = {t["id"], root["id"], *self.tasks.descendants(t["id"])}
        if self.tasks._same_lock_tasks(str(ws["path"]), exclude):
            return "conflict"
        return None

    def maybe_isolate(self, t: dict[str, Any], agent_id: str, *, lock_blocked: Callable[[], bool]) -> dict[str, Any] | str | None:
        """Cô lập `t` nếu cần. Trả None = chạy như cũ; `ISOLATING` = đang tạo worktree trong thread (task chờ lý do `isolating`, tick
        sau chạy trên worktree); task `blocked` = cô lập bắt buộc thất bại; task đã cập nhật = đã cô lập xong (không có event loop —
        đường đồng bộ cho script/test). Git (`worktree add`, `link_deps`) LUÔN chạy ngoài event loop khi có loop (PR-B2).
        Lỗi git: lý do `conflict|busy` → ghi chú + task không tự cô lập nữa (`workspace.isolate=false`) + chạy như cũ (chờ khoá);
        lý do `requested|integration|always` → task bị CHẶN kèm lý do — chạy trên checkout chính thì việc của nó không vào nhánh tích hợp."""
        if t["id"] in self._jobs:
            return ISOLATING
        reason = self.isolation_reason(t, agent_id, lock_blocked=lock_blocked)
        if reason is None:
            return None
        try:
            plan = self._plan(t, reason)
        except GIT_FAILURES as e:
            return self._isolation_failed(t, reason, e)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:  # không có event loop (script/test đồng bộ): làm luôn
            try:
                built = self._build_isolation(plan)
            except GIT_FAILURES as e:
                return self._isolation_failed(t, reason, e)
            return self._apply_isolation(plan, built)
        same = [k for k, r in self._job_repos.items() if r == plan["repo"]]
        if same and (plan["root_id"] is not None or any(self._job_roots.get(k) for k in same) or len(same) >= BUSY_JOBS_PER_REPO):
            return ISOLATING  # task con: một lần tách mỗi repo (nhánh tích hợp dùng chung); task đứng riêng: ≤ BUSY_JOBS_PER_REPO song song
        self._jobs[t["id"]] = time.monotonic()
        self._job_repos[t["id"]] = plan["repo"]
        self._job_roots[t["id"]] = plan["root_id"]
        spawn(self._isolate_job(plan), name=f"isolate:{t['id']}")
        return ISOLATING

    async def _isolate_job(self, plan: dict[str, Any]) -> None:
        tid = plan["task_id"]
        try:
            try:
                built = await asyncio.to_thread(self._build_isolation, plan)
                err: BaseException | None = None
            except GIT_FAILURES as e:
                built, err = None, e
            row = self.tasks.maybe(tid)
            if err is not None:
                blocked = self._isolation_failed(row, plan["reason"], err) if row is not None else None
                disp = getattr(self.hub, "dispatcher", None)
                if blocked is not None and disp is not None:  # như đường đồng bộ trong `_dispatch_ready`: task gốc thấy task con bị chặn
                    disp._refresh_root(blocked)
            else:
                assert built is not None
                self._apply_isolation(plan, built)
        except Exception:  # pragma: no cover - lỗi bất ngờ: task không kẹt `isolating` (tick sau thử lại / chạy như cũ)
            log.exception("tách worktree cho task %s lỗi", tid)
        finally:
            self._jobs.pop(tid, None)
            self._job_repos.pop(tid, None)
            self._job_roots.pop(tid, None)
            disp = getattr(self.hub, "dispatcher", None)
            if disp is not None:
                disp.kick()

    def _isolation_failed(self, t: dict[str, Any], reason: str, e: BaseException) -> dict[str, Any] | None:
        msg = _err_text(e)[:300]
        log.warning("cô lập task %s thất bại (%s, lý do cô lập %s)", t["id"], msg, reason, exc_info=e)
        if reason in ISOLATE_STRICT:
            return self.tasks.set_status(
                t["id"], "blocked",
                reason=f"hub không tạo được worktree riêng cho task này ({msg}) — task cần chạy cô lập (lý do: {reason}) nên KHÔNG chạy "
                       f"trên checkout chính; sửa lỗi git (vd `git worktree prune`) rồi `cfharness task unblock {t['id']}`")
        cur = self.tasks.maybe(t["id"]) or t
        self.tasks.update(t["id"], {"workspace": {**self._ws(cur), "isolate": False}})  # không thử lại mỗi tick
        self.tasks.comment(t["id"], f"hub không tạo được worktree riêng cho task này ({msg}) — chạy trên workspace cũ (chờ khoá)",
                           author="hub", kind="system")
        return None

    def _prefix(self, repo: str, root_id: str) -> str:
        from ..workspace import ref_collision

        for p in (f"cfh/{root_id}", f"cfh/{root_id}-int", f"cfharness-int/{root_id}"):
            if ref_collision(repo, f"{p}/integration") is None:
                return p
        raise HubError(f"không chọn được tiền tố nhánh cho task gốc {root_id}: mọi tên `cfh/{root_id}…` đều vướng ref có sẵn")

    # ------------------------------------------------------------------ tách worktree: kế hoạch (loop) → git (thread) → ghi (loop)
    def _plan(self, t: dict[str, Any], reason: str) -> dict[str, Any]:
        """Phần trên event loop trước khi chạy git: đọc trạng thái + kiểm workspace hợp lệ (cùng kiểm của `ensure_worktree_meta`)."""
        from ..workspace import _deps_mode, lock_git_root, trusted_worktree_meta, validate_workspace

        ws = self._ws(t)
        path = str(ws["path"])
        repo = lock_git_root(path)
        if repo is None:
            raise HubError(f"không cô lập được: {path} không phải repo git")
        root = self._root_of(t)
        integ = self.state_for(root, repo) if root is not None else None
        meta = trusted_worktree_meta(self.store, ws.get("worktree")) if reason == TICKET else None
        src = str((meta or {}).get("repo") or repo)  # worktree con luôn tạo từ repo chính (thư mục `_wt` cạnh repo, node_modules)
        validate_workspace(self.hub, {"kind": "dir", "path": src}, "repo của worktree")
        validate_workspace(self.hub, {"kind": "dir", "path": os.path.join(os.path.dirname(src), "_wt")}, "thư mục worktree")
        return {"src": src, "ticket": meta, "task_id": t["id"], "reason": reason, "path": path, "repo": repo, "ws": dict(ws),
                "root_id": root["id"] if root else None,
                "integ": copy.deepcopy(integ) if integ else None, "deps_mode": _deps_mode(self.hub)}

    def _ticket_git(self, repo: str, root_id: str, integ: dict[str, Any] | None, meta: dict[str, Any]) -> dict[str, Any]:
        """§H: nhánh tích hợp = nhánh ticket đang mở ở worktree `repo` (thread-safe). Worktree phải ở đúng nhánh và sạch — worktree con
        tách từ commit nên thay đổi chưa commit sẽ thiếu."""
        from ..workspace import _git, _head, _status_paths

        branch = str((integ or {}).get("branch") or meta.get("branch") or "")
        head, cur = _head(repo)
        if not head or not branch or cur != branch:
            raise HubError(f"worktree {repo} đang ở {cur or 'HEAD tách rời'}, không phải nhánh {branch or '?'}")
        if _git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0 or _status_paths(repo):
            raise HubError(f"worktree {repo} còn thay đổi chưa commit")
        if integ:
            return {}
        return {"new": {"repo": repo, "branch": branch, "prefix": self._prefix(repo, root_id), "base": meta.get("base"), "base_commit": head,
                        "path": repo, "worktree": meta, "in_place": True, "created_at": now_iso(), "children": {}, "merged": [],
                        "conflicts": [], "pending": [], "needs_lockfile_refresh": []}}

    def _integration_git(self, th: Any, repo: str, root_id: str, integ: dict[str, Any] | None, deps_mode: str | None = None) -> dict[str, Any]:
        """GIT của nhánh tích hợp (thread-safe: không đụng DB). Trả `{"new": integ mới}` (chưa có), `{"repair": meta}` (thư mục bị xoá
        tay → dọn bản ghi worktree cũ của git rồi dựng lại) hoặc {} (dùng như cũ)."""
        from ..workspace import _git, _head_name, ensure_worktree_meta

        if integ:
            if os.path.isdir(str(integ.get("path") or "")):
                return {}
            _git(repo, "worktree", "prune")
            return {"repair": ensure_worktree_meta(th, repo, integ["branch"], integ.get("base"), deps_mode=deps_mode, validate=False)}
        base = _head_name(repo)
        head = _git(repo, "rev-parse", "--verify", "-q", "HEAD").stdout.strip()
        if not base or not head:
            raise HubError(f"repo {repo} chưa có commit nào — không tách nhánh tích hợp được")
        prefix = self._prefix(repo, root_id)
        branch = f"{prefix}/integration"
        meta = ensure_worktree_meta(th, repo, branch, base, deps_mode=deps_mode, validate=False)
        return {"new": {"repo": repo, "branch": branch, "prefix": prefix, "base": meta.get("base") or base, "base_commit": head,
                        "path": meta["path"], "worktree": meta, "created_at": now_iso(), "children": {}, "merged": [], "conflicts": [],
                        "pending": [], "needs_lockfile_refresh": []}}

    def _save_integration(self, root: dict[str, Any], git_res: dict[str, Any], child_ws: dict[str, Any], repo: str) -> dict[str, Any] | None:
        """Ghi kết quả `_integration_git` (trên loop): đăng ký sổ worktree + lưu trạng thái trên task gốc. Trả integ hiện hành của `repo`."""
        from ..workspace import register_worktree

        if git_res.get("new"):
            integ = git_res["new"]
            if not integ.get("in_place"):  # worktree ticket đã có trong sổ
                register_worktree(self.store, integ["worktree"])
            row = self.tasks.row(root["id"])
            cur = self.state_for(row, integ["repo"])
            if cur:  # (không xảy ra: một lần tách mỗi repo) — giữ bản đã có
                return cur
            others = self.states(row)
            base_ws = self._ws(root) if self._ws(root).get("kind") else {k: v for k, v in child_ws.items() if k not in ("isolate", *INTERNAL_WS_KEYS)}
            self._save(root["id"], integ, base_ws)
            if integ.get("in_place"):
                self.tasks.comment(root["id"], f"hub tách các phần việc `isolate` sang worktree riêng để chạy song song, xong thì ghép về "
                                               f"nhánh `{integ['branch']}` (worktree {integ['path']})", author="hub", kind="system")
                return integ
            where = f" trên repo {integ['repo']}" if others else ""
            self.tasks.comment(root["id"], f"hub mở nhánh tích hợp `{integ['branch']}`{where} (worktree {integ['path']}, tách từ `{integ['base']}`) "
                                           "để các phần việc chạy song song trên worktree riêng rồi ghép lại", author="hub", kind="system")
            return integ
        integ = self.state_for(self.tasks.row(root["id"]), repo)
        if git_res.get("repair") and integ:
            meta = git_res["repair"]
            register_worktree(self.store, meta)
            integ.update(path=meta["path"], worktree=meta)
            self._save(root["id"], integ)
        return integ

    def ensure_integration(self, root: dict[str, Any], repo: str, child_ws: dict[str, Any]) -> dict[str, Any]:
        """Worktree + nhánh tích hợp của task gốc (tạo lười), ĐỒNG BỘ (script/test). Base = nhánh hiện tại của repo lúc tạo."""
        from ..workspace import _deps_mode

        integ = self.state_for(root, repo)
        res = self._integration_git(self.hub, repo, root["id"], integ, _deps_mode(self.hub))
        out = self._save_integration(root, res, child_ws, repo)
        assert out is not None
        return out

    def _build_isolation(self, plan: dict[str, Any]) -> dict[str, Any]:
        """GIT của một lần tách (chạy trong THREAD khi có event loop): nhánh tích hợp (task con) + worktree của task. Không đụng DB."""
        from ..busy_worktree import create, mapped_path, thread_hub
        from ..workspace import ensure_worktree_meta, ref_collision

        th = thread_hub(self.hub)
        repo, tid = plan["repo"], plan["task_id"]
        if plan["root_id"] is None:
            out = create(th, repo, tid, plan["path"], plan["deps_mode"])
            return {**out, "integration": {}}
        if plan["ticket"] is not None:
            ig = self._ticket_git(repo, plan["root_id"], plan["integ"], plan["ticket"])
        else:
            ig = self._integration_git(th, repo, plan["root_id"], plan["integ"], plan["deps_mode"])
        integ = ig.get("new") or plan["integ"]
        assert integ is not None
        branch = f"{integ['prefix']}/{tid}"
        clash = ref_collision(repo, branch)
        if clash is not None:
            raise HubError(f"nhánh {branch} vướng ref {clash}")
        meta = ensure_worktree_meta(th, plan["src"], branch, integ["branch"], deps_mode=plan["deps_mode"], validate=False)
        return {"meta": meta, "branch": branch, "base": integ["branch"], "path": mapped_path(plan["path"], repo, meta["path"]),
                "integration": ig}

    def _apply_isolation(self, plan: dict[str, Any], built: dict[str, Any]) -> dict[str, Any] | None:
        """Ghi kết quả tách (trên loop): sổ worktree, trạng thái nhánh tích hợp, workspace của task, event `task.isolated`. Task đã đổi
        trong lúc chờ git (bị claim/huỷ/sửa workspace) → không gắn (worktree vẫn trong sổ — `cfharness worktree clean` dọn được)."""
        from ..workspace import register_worktree

        meta = built["meta"]
        register_worktree(self.store, meta)
        tid = plan["task_id"]
        t = self.tasks.maybe(tid)
        root = self.tasks.maybe(plan["root_id"]) if plan["root_id"] else None
        integ = self._save_integration(root, built["integration"], plan["ws"], plan["repo"]) if root is not None else None
        ws = self._ws(t)
        if t is None or t.get("status") != "ready" or t.get("current_run_id") or (ws.get("worktree") is not None and plan["ticket"] is None) \
                or str(ws.get("path") or "") != plan["path"] or (plan["root_id"] and root is None):
            log.info("task %s đổi trong lúc tách worktree — không gắn worktree %s", tid, meta.get("path"))
            return None
        iso: dict[str, Any] = {"root": plan["root_id"], "reason": plan["reason"], "origin_path": plan["path"], "repo": plan["repo"], "at": now_iso()}
        if root is None:
            iso.update(standalone=True, branch=built["branch"], base=built["base"])
        new_ws = {**ws, "kind": "dir", "path": built["path"], "worktree": meta, "isolation": iso}
        self.tasks.update(tid, {"workspace": new_ws})
        if root is not None and integ is not None:
            integ = self.state_for(self.tasks.row(root["id"]), plan["repo"]) or integ
            integ.setdefault("children", {})[tid] = {"branch": built["branch"], "path": meta["path"]}
            self._save(root["id"], integ)
        t2 = self.tasks.row(tid)
        self.tasks.publish("task.isolated", t2, {"root_id": plan["root_id"], "branch": built["branch"], "path": meta["path"],
                                                 "base": built["base"], "reason": plan["reason"], "standalone": root is None})
        if root is None:
            self.tasks.comment(tid, f"repo {plan['repo']} đang bận (session khác đang ghi) — hub cho task này chạy trên worktree riêng "
                                    f"{meta['path']} (nhánh `{built['branch']}`, tách từ `{built['base']}`) thay vì chờ; xong việc hub giao "
                                    "task Merge để ghép nhánh về", author="hub", kind="system")
        return t2

    def isolate(self, t: dict[str, Any], reason: str) -> dict[str, Any]:
        """Tách ĐỒNG BỘ (script/test): kế hoạch → git → ghi."""
        plan = self._plan(t, reason)
        out = self._apply_isolation(plan, self._build_isolation(plan))
        if out is None:
            raise HubError(f"task {t['id']} đổi trong lúc tách worktree")
        return out

    # ------------------------------------------------------------------ ghép
    def on_done(self, t: dict[str, Any]) -> None:
        """Task vừa `done` (gọi từ `TaskDispatcher._after_done`, TRƯỚC khi xét task gốc/thăng task con)."""
        t = self.tasks.maybe(t["id"]) or t
        ws = self._ws(t)
        iso = ws.get("isolation")
        if ws.get("merge_for"):
            self._on_merge_task_done(t)
        elif isinstance(iso, dict) and iso.get("standalone"):
            self._standalone_done(t)
        elif isinstance(iso, dict):
            self.integrate_child(t)

    # ------------------------------------------------------------------ PR-B2: task đứng một mình đã chạy trên worktree riêng
    def _standalone_done(self, t: dict[str, Any]) -> None:
        """Task đứng một mình (cô lập vì repo bận) vừa `done`: auto-commit trong worktree + đếm commit (THREAD) → có việc thì giao task
        Merge (workspace = checkout chính, cùng assignee) + event `task.branch_ready`; không có gì → gỡ worktree. Không bao giờ
        commit/merge trên checkout chính — việc đó là của task Merge (agent) hoặc người."""
        iso = self._ws(t).get("isolation") or {}
        if iso.get("merge") or t["id"] in self._jobs:
            return
        meta = self._ws(t).get("worktree") or {}
        wt, base = str(meta.get("path") or ""), iso.get("base")
        msg = f"cfh: task {t['id']} — {str(t.get('title') or '')[:150]}"
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            from ..busy_worktree import finish

            self._standalone_finished(t["id"], finish(wt, base, msg))
            return
        self._jobs[t["id"]] = time.monotonic()

        async def job() -> None:
            from ..busy_worktree import finish

            try:
                res = await asyncio.to_thread(finish, wt, base, msg)
                self._standalone_finished(t["id"], res)
            except Exception:  # pragma: no cover - không làm hỏng dispatcher; task vẫn done, nhánh còn đó
                log.exception("hoàn tất worktree của task %s lỗi", t["id"])
            finally:
                self._jobs.pop(t["id"], None)

        spawn(job(), name=f"isolate-done:{t['id']}")

    def _standalone_finished(self, tid: str, res: dict[str, Any]) -> None:
        from ..busy_worktree import merge_task_body

        t = self.tasks.maybe(tid)
        if t is None:
            return
        ws = self._ws(t)
        iso = dict(ws.get("isolation") or {})
        meta = ws.get("worktree") or {}
        branch, base, repo = str(iso.get("branch") or meta.get("branch") or ""), iso.get("base"), str(iso.get("repo") or meta.get("repo") or "")
        rec: dict[str, Any] = {"branch": branch, "base": base, "commit": res.get("commit"), "ahead": res.get("ahead"),
                               "committed": res.get("committed"), "at": now_iso()}
        if res.get("error"):
            rec["error"] = res["error"]
        mt = None
        if res.get("ahead") == 0 and not res.get("error"):
            rec["merge_task"] = None
            rec["note"] = "không có thay đổi"
            self._remove_standalone_worktree(t)
        else:
            try:
                mt = self.tasks.create({"team": t.get("team_id"), "assignee": t.get("assignee_agent_id"), "title": f"Merge: {t.get('title')}"[:200],
                                        "body": merge_task_body(t, branch, base, repo, res.get("ahead")),
                                        "workspace": {"kind": "dir", "path": str(iso.get("origin_path") or repo), "isolate": False},
                                        "origin_task_id": t.get("origin_task_id"), "overrides": t.get("overrides"), "priority": t.get("priority"),
                                        "decompose": False}, created_by="hub")
                self.tasks.update(mt["id"], {"workspace": {**self._ws(self.tasks.row(mt["id"])), "merge_for": tid}})
                rec["merge_task"] = mt["id"]
            except HubError as e:
                rec["merge_task"] = None
                rec["error"] = f"không giao được task Merge: {e.message}"[:300]
        iso["merge"] = rec
        self.tasks.update(tid, {"workspace": {**ws, "isolation": iso}})
        self.tasks.publish("task.branch_ready", self.tasks.row(tid), {"branch": branch, "base": base, "path": meta.get("path"),
                                                                       "ahead": res.get("ahead"), "merge_task_id": rec.get("merge_task")})
        if mt is not None:
            self.tasks.comment(tid, f"việc của task nằm trên nhánh `{branch}` ({res.get('ahead')} commit so với `{base}`, worktree "
                                    f"{meta.get('path')}) — đã giao task {mt['id']} để ghép vào checkout chính; hub KHÔNG tự merge/push",
                               author="hub", kind="system")
        elif rec.get("error"):
            self.tasks.comment(tid, f"việc của task nằm trên nhánh `{branch}` (worktree {meta.get('path')}) — {rec['error']}; ghép tay khi "
                                    "thấy ổn", author="hub", kind="system")
        disp = getattr(self.hub, "dispatcher", None)
        if disp is not None:
            disp.kick()

    def _remove_standalone_worktree(self, t: dict[str, Any]) -> None:
        """Gỡ worktree của task đứng một mình (hub tạo, không còn ai giữ khoá) — git trong THREAD khi có loop."""
        from ..workspace import forget_worktree, remove_worktree, trusted_worktree_meta, worktree_lock_holders

        meta = trusted_worktree_meta(self.store, self._ws(t).get("worktree"))
        if not meta.get("owned") or worktree_lock_holders(self.hub.runs.locks, meta.get("path") or ""):
            return

        def rm() -> None:
            remove_worktree(meta, locks=None)  # đã kiểm người giữ khoá trên loop ngay trên

        def done(ok: bool) -> None:
            if ok:
                forget_worktree(self.store, meta.get("path"))

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            try:
                rm()
                done(True)
            except HubError as e:
                log.info("không gỡ được worktree %s: %s", meta.get("path"), e.message)
            return

        async def job() -> None:
            try:
                await asyncio.to_thread(rm)
                done(True)
            except HubError as e:
                log.info("không gỡ được worktree %s: %s", meta.get("path"), e.message)
            except Exception:  # pragma: no cover
                log.exception("gỡ worktree %s lỗi", meta.get("path"))

        spawn(job(), name=f"isolate-rm:{t['id']}")

    def _standalone_merge_done(self, mt: dict[str, Any], child: dict[str, Any]) -> None:
        """Task Merge của task đứng một mình xong: nhánh đã nằm trong base → gỡ worktree (nhánh hub tạo + đã merge thì xoá luôn); chưa
        → ghi chú (không chặn gì: task gốc của nó đã done — người ghép tay)."""
        from ..busy_worktree import merged_into

        iso = self._ws(child).get("isolation") or {}
        repo, branch, base = str(iso.get("repo") or ""), str(iso.get("branch") or ""), iso.get("base")

        def finish(ok: bool) -> None:
            if ok:
                self.tasks.comment(child["id"], f"nhánh `{branch}` đã được ghép vào `{base}` (task {mt['id']})", author="hub", kind="system")
                self._remove_standalone_worktree(self.tasks.maybe(child["id"]) or child)
            else:
                self.tasks.comment(child["id"], f"task {mt['id']} đã xong nhưng nhánh `{branch}` chưa nằm trong `{base}` — ghép tay trong "
                                                f"{repo} khi thấy ổn", author="hub", kind="system")

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            finish(merged_into(repo, branch, base))
            return

        async def job() -> None:
            try:
                finish(await asyncio.to_thread(merged_into, repo, branch, base))
            except Exception:  # pragma: no cover
                log.exception("kiểm task Merge %s lỗi", mt["id"])

        spawn(job(), name=f"isolate-merged:{mt['id']}")

    def _open_conflicts(self, integ: dict[str, Any]) -> list[dict[str, Any]]:
        return [c for c in integ.get("conflicts") or [] if c.get("status") in ("open", "failed")]

    def integrate_child(self, t: dict[str, Any]) -> str:
        """Ghép nhánh của task con vào nhánh tích hợp. Trả `merged|pending|conflict|blocked|skip`."""
        iso = self._ws(t).get("isolation") or {}
        root = self.tasks.maybe(iso.get("root")) if iso.get("root") else None
        integ = self._integ_for_child(root, t)  # nhiều repo: nhánh tích hợp của repo task con này (§G)
        if root is None or integ is None or t.get("status") != "done":
            return "skip"
        if t["id"] in {m.get("task") for m in integ.get("merged") or []}:
            return "merged"
        if any(c.get("task") == t["id"] for c in self._open_conflicts(integ)):
            return "conflict"
        pending = list(integ.get("pending") or [])
        if self._open_conflicts(integ):  # đang có task merge làm trên worktree tích hợp → xếp hàng, ghép sau khi nó xong
            if t["id"] not in pending:
                integ["pending"] = pending + [t["id"]]
                self._save(root["id"], integ)
            return "pending"
        meta = self._ws(t).get("worktree") or {}
        locks = self.hub.runs.locks
        keys = [os.path.realpath(str(integ["path"])), os.path.realpath(str(meta.get("path") or integ["path"]))]
        sess = f"integrate:{root['id']}"
        # ĐỘC QUYỀN kể cả chế độ `files`: ghép đổi HEAD/index của worktree tích hợp — không ai khác được dùng cùng lúc
        if not locks.try_acquire_many(keys, sess, None, mode="exclusive"):
            if t["id"] not in pending:
                integ["pending"] = pending + [t["id"]]
                self._save(root["id"], integ)
            return "pending"
        try:
            res = self._merge(root, integ, t)
        except GIT_FAILURES as e:  # git lỗi/treo giữa chừng → ghi lỗi, chặn task gốc rõ ràng (không ném lại mỗi tick)
            log.warning("ghép task %s vào %s lỗi", t["id"], integ.get("branch"), exc_info=True)
            res = {"result": "error", "reason": _err_text(e)[:300]}
            self._abort_if_merging(str(integ["path"]))
        finally:
            locks.release_many(keys, sess, reason="integrated")
        integ = self.state_for(self.tasks.row(root["id"]), str(integ.get("repo") or "")) or integ
        integ["pending"] = [x for x in integ.get("pending") or [] if x != t["id"]]
        branch = (meta.get("branch") or (integ.get("children") or {}).get(t["id"], {}).get("branch"))
        if res["result"] == "merged":
            rec = {"task": t["id"], "branch": branch, "commit": res.get("commit"), "how": res["how"], "at": now_iso()}
            if res.get("lockfiles"):
                rec["lockfiles"] = res["lockfiles"]
                integ["needs_lockfile_refresh"] = sorted(set(integ.get("needs_lockfile_refresh") or []) | set(res["lockfiles"]))
            integ.setdefault("merged", []).append(rec)
            self._save(root["id"], integ)
            self.tasks.publish("task.integrated", self.tasks.row(t["id"]),
                               {"root_id": root["id"], "branch": branch, "into": integ["branch"], "commit": res.get("commit"), "how": res["how"],
                                "needs_lockfile_refresh": res.get("lockfiles") or []})
            return "merged"
        if res["result"] == "conflict":
            return self._open_merge_task(root, integ, t, branch, res["files"], uncommitted=res.get("uncommitted"))
        reason = (f"ghép nhánh {branch} vào {integ['branch']} lỗi: {res.get('reason')} — xử lý tay trong {integ['path']} (ghép nhánh đó) rồi "
                  f"`cfharness task unblock {root['id']}`")
        integ.setdefault("conflicts", []).append({"task": t["id"], "branch": branch, "files": [], "merge_task": None, "status": "failed",
                                                  "reason": reason[:500], "at": now_iso()})
        self._save(root["id"], integ)
        self._block_root(root["id"], reason)
        return "blocked"

    def _open_merge_task(self, root: dict[str, Any], integ: dict[str, Any], t: dict[str, Any], branch: str, files: list[str],
                         *, uncommitted: str | None = None) -> str:
        """`uncommitted` = worktree (của task con hoặc của ticket) còn thay đổi chưa commit nên hub chưa ghép (§H)."""
        ib, ip = integ["branch"], integ["path"]
        shown = files[:50]
        if uncommitted:
            why = (f"stopped because the worktree `{uncommitted}` has uncommitted changes. Before step 1, review them there and commit, by path "
                   "and on that worktree's current branch, only the files that are results of the work; leave temporary files and lockfile "
                   "changes from an investigation uncommitted. If you cannot tell whether a change belongs, call task_block.")
        else:
            why = "git reported conflicts it cannot resolve automatically. The hub aborted that merge; redo it here and resolve it."
        body = "\n".join([
            f"cfharness tried to merge the work of task {t['id']} (\"{t.get('title')}\") into the integration branch of task {root['id']} and {why}",
            "",
            f"- Working directory: the integration worktree `{ip}` (branch `{ib}`).",
            f"- Branch to merge: `{branch}` (the finished subtask). Integration branch: `{ib}`.",
            "- Uncommitted files:" if uncommitted else "- Conflicting files:", *[f"  - {f}" for f in shown], *(["  - …"] if len(files) > len(shown) else []),
            "",
            "Steps:",
            f"1. `git merge --no-ff {branch}` in the working directory.",
            "2. Resolve every conflict keeping the intent of BOTH sides (read the subtask's goal above and the integration branch's code).",
            "3. Build/test what the conflicting files touch if the project has a quick check.",
            "4. Commit the merge (`git commit --no-edit`). Do not push, do not switch branches, do not touch other worktrees"
            + (" except the one named above." if uncommitted else "."),
            "If you cannot resolve it safely, call task_block with what a human must decide.",
        ])
        team = root.get("team_id") or t.get("team_id")
        try:
            mt = self.tasks.create({"team": team, "assignee": t.get("assignee_agent_id"), "title": f"Merge: {t.get('title')}"[:200], "body": body,
                                    "workspace": {"kind": "dir", "path": ip, "worktree": integ.get("worktree"),
                                                  **({"extra_write_roots": [uncommitted]} if uncommitted and _rkey(uncommitted) != _rkey(ip) else {})},
                                    "origin_task_id": root["id"],
                                    "overrides": root.get("overrides"), "priority": t.get("priority"), "decompose": False}, created_by="hub")
        except HubError as e:
            reason = (f"ghép {branch} vào {ib} xung đột ở {len(files)} file ({', '.join(files[:5])}) và không giao được task merge: {e.message} — "
                      f"ghép tay trong {ip} rồi `cfharness task unblock {root['id']}`")
            integ.setdefault("conflicts", []).append({"task": t["id"], "branch": branch, "files": files[:200], "merge_task": None,
                                                      "status": "failed", "reason": reason[:500], "at": now_iso()})
            self._save(root["id"], integ)
            self._block_root(root["id"], reason)
            return "blocked"
        mws = {**self._ws(self.tasks.row(mt["id"])), "merge_for": t["id"]}
        self.tasks.update(mt["id"], {"workspace": mws})
        integ.setdefault("conflicts", []).append({"task": t["id"], "branch": branch, "files": files[:200], "merge_task": mt["id"],
                                                  "status": "open", "at": now_iso()})
        self._save(root["id"], integ)
        self.tasks.publish("task.integration_conflict", self.tasks.row(t["id"]),
                           {"root_id": root["id"], "branch": branch, "into": ib, "files": files[:50], "merge_task_id": mt["id"]})
        self.tasks.comment(root["id"], f"ghép `{branch}` vào `{ib}` xung đột ở {len(files)} file ({', '.join(files[:5])}"
                                       f"{'…' if len(files) > 5 else ''}) — đã giao task {mt['id']} cho {t.get('assignee_agent_id')}",
                           author="hub", kind="system")
        return "conflict"

    def _on_merge_task_done(self, mt: dict[str, Any]) -> None:
        child_id = self._ws(mt).get("merge_for")
        child = self.tasks.maybe(child_id) if child_id else None
        if child is not None and (self._ws(child).get("isolation") or {}).get("standalone"):
            self._standalone_merge_done(mt, child)
            return
        root = self.tasks.maybe(mt.get("origin_task_id")) if mt.get("origin_task_id") else None
        if root is None:
            return
        integ, entry = None, None
        for x in self.states(root):  # nhiều repo: xung đột nằm ở nhánh tích hợp của repo task con
            entry = next((c for c in x.get("conflicts") or [] if c.get("task") == child_id and c.get("status") in ("open", "failed")), None)
            if entry is not None:
                integ = x
                break
        if integ is None or entry is None:
            return
        ok, why = self._verify_merged(integ, entry["branch"], commit=True)
        if not ok:
            reason = (f"task merge {mt['id']} đã xong nhưng nhánh {entry['branch']} chưa được ghép vào {integ['branch']} ({why}) — "
                      f"ghép tay trong {integ['path']} rồi `cfharness task unblock {root['id']}`")
            entry.update(status="failed", reason=reason)
            self._save(root["id"], integ)
            self._block_root(root["id"], reason)
            return
        self._resolved(root, integ, entry, how="merge_task", commit=self._head_commit(str(integ["path"])))
        self.process_pending(root["id"])

    def _resolved(self, root: dict[str, Any], integ: dict[str, Any], entry: dict[str, Any], *, how: str, commit: str | None) -> None:
        entry.update(status="resolved", resolved_at=now_iso())
        integ.setdefault("merged", []).append({"task": entry["task"], "branch": entry["branch"], "commit": commit, "how": how,
                                               "merge_task": entry.get("merge_task"), "at": now_iso()})
        self._save(root["id"], integ)
        child = self.tasks.maybe(entry["task"])
        if child is not None:
            self.tasks.publish("task.integrated", child, {"root_id": root["id"], "branch": entry["branch"], "into": integ["branch"],
                                                          "commit": commit, "how": how, "merge_task_id": entry.get("merge_task"),
                                                          "needs_lockfile_refresh": []})

    def _verify_merged(self, integ: dict[str, Any], branch: str, *, commit: bool = False) -> tuple[bool, str]:
        """Nhánh `branch` đã nằm trong nhánh tích hợp (là tổ tiên của HEAD worktree tích hợp)? Merge còn dở (MERGE_HEAD): `commit=True`
        (task merge của agent vừa xong) → đã giải hết thì hub commit giúp (không hook); `commit=False` (người ghép tay) → KHÔNG BAO GIỜ
        commit hộ, coi như chưa ghép tới khi người tự commit. Lỗi git → (False, lý do)."""
        from ..workspace import _git

        ip = str(integ["path"])
        if not os.path.isdir(ip):
            return False, f"worktree tích hợp {ip} không còn"
        try:
            if _git(ip, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
                if not commit:
                    return False, f"merge trong {ip} còn dở (chưa commit) — giải xong thì `git commit` rồi mới gỡ chặn"
                if self._unmerged(ip):
                    return False, "còn file xung đột chưa giải"
                r = self._commit(ip, "--no-edit")
                if r.returncode != 0:
                    return False, f"không commit được merge: {(r.stderr or r.stdout).strip()[:200]}"
            if _git(ip, "rev-parse", "-q", "--verify", f"refs/heads/{branch}").returncode != 0:
                return False, f"nhánh {branch} không còn"
            if _git(ip, "merge-base", "--is-ancestor", f"refs/heads/{branch}", "HEAD").returncode != 0:
                return False, f"nhánh {branch} chưa nằm trong {integ['branch']}"
        except GIT_FAILURES as e:
            return False, f"lỗi git khi kiểm: {_err_text(e)[:200]}"
        return True, ""

    def process_pending(self, root_id: str) -> None:
        root = self.tasks.maybe(root_id)
        sts = self.states(root)
        if not sts:
            return
        for integ in sts:  # mỗi repo một hàng đợi: xung đột ở repo này không giữ việc ghép của repo khác
            for cid in list(integ.get("pending") or []):
                child = self.tasks.maybe(cid)
                if child is None or child.get("status") != "done":
                    continue
                if self.integrate_child(child) in ("conflict", "blocked", "pending"):
                    break
        disp = getattr(self.hub, "dispatcher", None)
        if disp is not None:
            disp.kick()

    def reconcile(self) -> None:
        """Mỗi tick: task gốc còn việc ghép dở (`pending` / xung đột `failed` người có thể đã ghép tay) → thử lại, rồi xét task gốc.
        Xung đột `failed` (ghép tay) chỉ được kiểm khi task gốc `running` — tức người đã `task unblock` sau khi tự ghép + commit; hub
        không commit hộ merge dở. Gỡ chặn mà nhánh chưa nằm trong nhánh tích hợp → chặn lại kèm lý do."""
        rows = self.store.conn.execute("SELECT id FROM tasks WHERE kind='root' AND status IN ('running','blocked') AND deleted_at IS NULL "
                                       "AND workspace LIKE '%\"integration\"%'").fetchall()
        disp = getattr(self.hub, "dispatcher", None)
        for (rid,) in rows:
            root = self.tasks.maybe(rid)
            if root is None:
                continue
            changed = blocked = pend = False
            for integ in self.states(root):  # nhiều repo: kiểm từng nhánh tích hợp (task gốc cũ = một phần tử)
                if integ.get("finalized"):
                    continue
                for c in list(integ.get("conflicts") or []):
                    if blocked or c.get("status") != "failed" or root.get("status") != "running":
                        continue
                    ok, why = self._verify_merged(integ, c["branch"], commit=False) if c.get("branch") else (False, "không rõ nhánh")
                    if ok:
                        self._resolved(root, integ, c, how="manual", commit=self._head_commit(str(integ["path"])))
                        changed = True
                    else:
                        self._block_root(rid, f"đã gỡ chặn nhưng nhánh {c.get('branch')} chưa được ghép vào {integ['branch']} ({why}) — ghép "
                                              f"tay trong {integ['path']}, commit, rồi `cfharness task unblock {rid}`")
                        blocked = True
                if integ.get("pending") and not self._open_conflicts(integ):
                    pend = True
            if pend:
                self.process_pending(rid)
                changed = True
            if changed and disp is not None:
                disp._refresh_root({"origin_task_id": rid})

    # ------------------------------------------------------------------ git
    def _ident(self, cwd: str) -> tuple[str, ...]:
        from ..workspace import _git

        have = _git(cwd, "config", "user.email").stdout.strip() and _git(cwd, "config", "user.name").stdout.strip()
        return _GIT_ID + (() if have else _DEFAULT_ID)

    def _commit(self, cwd: str, *args: str) -> Any:
        from ..workspace import _git

        return _git(cwd, *self._ident(cwd), "commit", "--no-verify", *args)

    @staticmethod
    def _unmerged(cwd: str) -> list[str]:
        from ..workspace import _names_z

        return _names_z(cwd, "diff", "--name-only", "-z", "--diff-filter=U")

    def _do_merge(self, ip: str, branch: str, msg: str, *extra: str) -> tuple[bool, list[str]]:
        from ..workspace import _git

        r = _git(ip, *self._ident(ip), "-c", "rerere.enabled=true", "-c", "rerere.autoUpdate=true", "merge", "--no-ff", "--no-verify",
                 "--no-edit", *extra, "-m", msg, f"refs/heads/{branch}")
        if r.returncode == 0:
            return True, []
        in_merge = _git(ip, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0
        if not in_merge:
            raise IntegrationError(f"git merge thất bại: {(r.stderr or r.stdout).strip()[:300]}")
        un = self._unmerged(ip)
        if not un:  # rerere đã giải hết (autoUpdate đã stage) → commit
            c = self._commit(ip, "--no-edit")
            if c.returncode != 0:
                raise IntegrationError(f"không commit được merge sau rerere: {(c.stderr or c.stdout).strip()[:300]}")
            return True, []
        return False, un

    def _take_ours(self, ip: str, files: list[str]) -> None:
        from ..workspace import _git

        for f in files:
            if _git(ip, "checkout", "--ours", "--", f).returncode == 0:
                _git(ip, "add", "--", f)
            else:  # phía nhánh tích hợp đã xoá file → giữ việc xoá
                _git(ip, "rm", "-q", "--ignore-unmatch", "--", f)
        if self._unmerged(ip):
            raise IntegrationError("không giải được xung đột lockfile")
        c = self._commit(ip, "--no-edit")
        if c.returncode != 0:
            raise IntegrationError(f"không commit được merge (lockfile): {(c.stderr or c.stdout).strip()[:300]}")

    def _abort(self, ip: str) -> None:
        from ..workspace import _git

        _git(ip, "merge", "--abort")

    def _abort_if_merging(self, ip: str) -> None:
        """Sau lỗi git giữa bước ghép: còn MERGE_HEAD → `merge --abort` để worktree tích hợp sạch cho lần sau (best-effort)."""
        from ..workspace import _git

        try:
            if os.path.isdir(ip) and _git(ip, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
                _git(ip, "merge", "--abort")
        except GIT_FAILURES:
            log.warning("merge --abort trong %s lỗi", ip, exc_info=True)

    @staticmethod
    def _head_commit(ip: str) -> str | None:
        from ..workspace import _git

        try:
            return _git(ip, "rev-parse", "HEAD").stdout.strip() or None
        except GIT_FAILURES:
            return None

    def _merge(self, root: dict[str, Any], integ: dict[str, Any], t: dict[str, Any]) -> dict[str, Any]:
        from ..workspace import _git, _head, _status_paths

        meta = self._ws(t).get("worktree") or {}
        wt, branch = str(meta.get("path") or ""), str(meta.get("branch") or "")
        ip = str(integ["path"])
        if not branch or _git(ip, "rev-parse", "-q", "--verify", f"refs/heads/{branch}").returncode != 0:
            raise IntegrationError(f"nhánh của task con không còn ({branch or '?'})")
        if not os.path.isdir(ip):
            raise IntegrationError(f"worktree tích hợp {ip} không còn")
        # 1. auto-commit việc chưa commit của task con (liên kết node_modules đã bị info/exclude bỏ qua)
        if os.path.isdir(wt):
            try:
                with os.scandir(wt) as it:
                    links = {x.name for x in it if x.is_junction() or x.is_symlink()}
                dirty = [p for p in _status_paths(wt) if p.rstrip("/") not in links]
            except (OSError, HubError) as e:
                raise IntegrationError(f"không đọc được trạng thái worktree {wt}: {e}") from e
            if dirty and integ.get("in_place"):
                # nhánh ticket sẽ được push/mở PR: không `add -A` hộ (lockfile, file tạm của việc điều tra) — agent chọn file nào là kết quả
                return {"result": "conflict", "files": sorted(dirty), "uncommitted": wt}
            if dirty:
                _git(wt, "add", "-A")
                c = self._commit(wt, "-m", f"cfh: task {t['id']} — {str(t.get('title') or '')[:150]}")
                if c.returncode != 0:
                    raise IntegrationError(f"không auto-commit được thay đổi của task {t['id']}: {(c.stderr or c.stdout).strip()[:300]}")
        # 2. worktree tích hợp phải sạch
        if integ.get("in_place"):
            cur = _head(ip)[1]
            if cur != integ["branch"]:
                raise IntegrationError(f"worktree {ip} đang ở {cur or 'HEAD tách rời'}, không phải {integ['branch']}")
            left = _status_paths(ip)
            if left:  # việc khác của ticket để lại thay đổi chưa commit: không commit hộ, không ghép đè — task Merge xử lý
                return {"result": "conflict", "files": sorted(left), "uncommitted": ip}
        if _git(ip, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0 or _status_paths(ip):
            raise IntegrationError(f"worktree tích hợp {ip} còn thay đổi/merge dở — dọn trước khi ghép tiếp")
        msg = f"cfh: ghép task {t['id']} — {str(t.get('title') or '')[:150]}"
        # 3. merge thường (rerere) → lockfile → thử lại bỏ qua khoảng trắng → lockfile → xung đột thật
        ok, un = self._do_merge(ip, branch, msg)
        how, lockfiles = "clean", []
        if not ok:
            if all(is_lockfile(f) for f in un):
                self._take_ours(ip, un)
                ok, how, lockfiles = True, "lockfile", un
            else:
                self._abort(ip)
                ok, un2 = self._do_merge(ip, branch, msg, "-Xignore-space-change")
                if ok:
                    how = "whitespace"
                elif all(is_lockfile(f) for f in un2):
                    self._take_ours(ip, un2)
                    ok, how, lockfiles = True, "whitespace+lockfile", un2
                else:
                    self._abort(ip)
                    return {"result": "conflict", "files": sorted(set(un) | set(un2))}
        return {"result": "merged", "how": how, "lockfiles": lockfiles, "commit": _git(ip, "rev-parse", "HEAD").stdout.strip() or None}

    # ------------------------------------------------------------------ task gốc
    def _block_root(self, root_id: str, reason: str) -> None:
        root = self.tasks.maybe(root_id)
        if root is None or root["status"] in ("done", "archived"):
            return
        if root["status"] != "blocked" or root.get("block_reason") != reason:
            self.tasks.set_status(root_id, "blocked", reason=reason)

    def gate(self, root: dict[str, Any], subs: list[dict[str, Any]]) -> tuple[str, str] | None:
        """Mọi task con đã `done`: task gốc chỉ xong khi mọi task con cô lập đã được ghép. Trả None (xong được), ("wait", lý do) hoặc
        ("blocked", lý do)."""
        sts = self.states(root)
        if not sts:
            return None
        failed = [c for x in sts for c in x.get("conflicts") or [] if c.get("status") == "failed"]
        if failed:
            return "blocked", str(failed[0].get("reason") or f"ghép nhánh {failed[0].get('branch')} thất bại")
        merged = {m.get("task") for x in sts for m in x.get("merged") or []}
        todo = [s for s in subs if (self._ws(s).get("isolation") or {}).get("root") == root["id"] and s["id"] not in merged]
        for s in todo:  # ghép chưa chạy (vd daemon dừng giữa chừng) → thử ngay; repo có xung đột tự xếp hàng (`pending`), repo khác vẫn ghép
            self.integrate_child(s)
        sts = self.states(self.tasks.row(root["id"])) or sts
        failed = [c for x in sts for c in x.get("conflicts") or [] if c.get("status") == "failed"]
        if failed:
            return "blocked", str(failed[0].get("reason"))
        merged = {m.get("task") for x in sts for m in x.get("merged") or []}
        left = [s["id"] for s in todo if s["id"] not in merged]
        if left:
            into = sorted({str(x.get("branch")) for x in sts})
            return "wait", f"chờ ghép {', '.join(left[:5])} vào {', '.join(into)}"
        return None

    def _fast_forward(self, root_id: str, repo: str, ib: str, base: str | None) -> dict[str, Any]:
        """Fast-forward `base` ở checkout chính tới nhánh tích hợp, GIỮ khoá độc quyền của checkout chính (session `integrate:<gốc>`,
        tất cả hoặc không). Bận → bỏ qua kèm lý do; nhả trong finally."""
        from ..workspace import _git, _head, _status_paths

        locks = self.hub.runs.locks
        key = locks.key_for(repo, "dir") or os.path.realpath(repo)
        sess = f"integrate:{root_id}"
        if not locks.try_acquire_many([key], sess, None, mode="exclusive"):
            h = locks.blocked_for(key, sess, mode="exclusive") or {}
            return {"done": False, "reason": f"checkout chính đang bị khoá bởi run {h.get('run_id') or '?'} (session {h.get('session_id') or '?'}) "
                                             "— không fast-forward"}
        try:
            _h, cur = _head(repo)
            if cur != base:
                return {"done": False, "reason": f"checkout chính đang ở {cur or 'HEAD tách rời'}, không phải {base}"}
            if _status_paths(repo):
                return {"done": False, "reason": "checkout chính còn thay đổi chưa commit"}
            r = _git(repo, "merge", "--ff-only", "--no-verify", f"refs/heads/{ib}")
            return {"done": True} if r.returncode == 0 else {"done": False, "reason": (r.stderr or r.stdout).strip()[:300]}
        except GIT_FAILURES as e:
            return {"done": False, "reason": f"lỗi git: {_err_text(e)[:300]}"}
        finally:
            locks.release_many([key], sess, reason="integrated")

    def finalize(self, root: dict[str, Any]) -> dict[str, Any] | None:
        """Task gốc sắp `done`: với TỪNG nhánh tích hợp (mỗi repo một nhánh) — fast-forward (nếu được phép), gỡ worktree con đã ghép.
        Trả `{result (repo đầu tiên — hình dạng cũ), results (mọi repo), open_extra, need_extra}`."""
        root = self.tasks.row(root["id"])
        sts = self.states(root)
        if not sts:
            return None
        multi = len(sts) > 1
        try:
            want_ff = bool(self.hub.config.get("workspace.integrate.fast_forward"))
        except KeyError:
            want_ff = False
        results: list[dict[str, Any]] = []
        need: list[str] = []
        open_extra: list[str] = []
        for integ in sts:
            res, n_need, n_open = self._finalize_one(root, integ, want_ff, multi)
            results.append(res)
            need += n_need
            open_extra += n_open
        return {"result": results[0], "results": results, "open_extra": open_extra, "need_extra": need}

    def _finalize_one(self, root: dict[str, Any], integ: dict[str, Any], want_ff: bool,
                      multi: bool) -> tuple[dict[str, Any], list[str], list[str]]:
        from ..workspace import (
            forget_worktree,
            git_root,
            remove_worktree,
            trusted_worktree_meta,
        )

        ib, ip, base = integ["branch"], integ["path"], integ.get("base")
        cleaned, kept = [], []
        for m in integ.get("merged") or []:
            child = self.tasks.maybe(m.get("task"))
            meta = self._ws(child).get("worktree") if child else None
            if not isinstance(meta, dict):
                continue
            meta = trusted_worktree_meta(self.store, meta)  # owned/branch_created chỉ tin sổ worktree của hub
            if not meta.get("owned"):
                continue
            try:
                remove_worktree(meta, locks=self.hub.runs.locks)
                forget_worktree(self.store, meta.get("path"))
                cleaned.append(meta.get("path"))
            except HubError as e:
                log.warning("không gỡ được worktree %s của task %s: %s", meta.get("path"), m.get("task"), e.message)
                kept.append({"path": meta.get("path"), "reason": e.message[:300]})
        ff: dict[str, Any] = {"done": False}
        repo = git_root(str(integ["repo"])) if integ.get("repo") else None
        if want_ff and repo and not integ.get("in_place"):
            ff = self._fast_forward(root["id"], repo, ib, base)
        integ.update(finalized=now_iso(), cleaned=cleaned, cleanup_kept=kept, fast_forward=ff)
        self._save(root["id"], integ)
        n = len(integ.get("merged") or [])
        where = f" của repo {integ.get('repo')}" if multi else ""
        if ff.get("done"):
            need = [f"Đã fast-forward `{base}` ở checkout chính{where} tới nhánh tích hợp `{ib}` ({n} phần việc làm song song) — chưa push."]
        elif integ.get("in_place"):
            need = [f"{n} phần việc làm song song đã ghép vào nhánh `{ib}`{where} (worktree {ip})."]
        else:
            need = [f"Xem nhánh tích hợp `{ib}`{where} (worktree {ip}, tách từ `{base}`): hub đã ghép {n} phần việc làm song song vào đó, "
                    f"KHÔNG push và KHÔNG đụng `{base}` — tự merge/push khi thấy ổn."]
        if not ff.get("done") and want_ff and ff.get("reason"):
            need.append(f"Không fast-forward `{base}`{where}: {ff['reason']}.")
        open_extra = []
        if integ.get("needs_lockfile_refresh"):
            open_extra.append(f"Lockfile {', '.join(integ['needs_lockfile_refresh'][:5])}{where} lấy bản của nhánh tích hợp khi ghép — chạy lại "
                              "trình quản lý gói (vd `npm install`) để cập nhật trước khi merge.")
        if kept:
            open_extra.append(f"{len(kept)} worktree con{where} chưa gỡ được — `cfharness worktree list`.")
        result = {"repo": integ.get("repo"), "branch": ib, "path": ip, "base": base, "merged": [m.get("task") for m in integ.get("merged") or []],
                  "needs_lockfile_refresh": integ.get("needs_lockfile_refresh") or [], "fast_forward": ff, "cleaned": cleaned}
        return result, need, open_extra


def strip_internal(ws: Any) -> Any:
    """Bỏ khoá trạng thái chỉ hub ghi (`integration`/`isolation`/`merge_for`) khỏi workspace nhận từ ngoài (task con kế thừa workspace
    task gốc, người/agent tạo task)."""
    if isinstance(ws, dict) and any(k in ws for k in INTERNAL_WS_KEYS):
        return {k: v for k, v in ws.items() if k not in INTERNAL_WS_KEYS}
    return ws
