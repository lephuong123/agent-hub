"""Task, DAG, comment (FR-TK-02..04, FR-TK-11) — phần DỮ LIỆU. Điều phối (claim, lease, retry, tách việc, review)
ở `dispatch/`.

Vòng đời (FR-TK-03): `triage → todo → ready → running → (review) → done | blocked | archived`. Chỉ hub chuyển trạng
thái (một writer); mỗi lần chuyển phát `task.status {task_id, from, to, reason}`.
- `triage`: task giao cho team (không chỉ định agent), team có lead và `auto_decompose` → lead tách việc.
- Task gốc đã tách (`kind=root`, `decomposed=1`) ở `running` tới khi mọi task con `done` → `done` với kết quả tổng hợp;
  task con `blocked` → task gốc `blocked` (lý do trỏ task con).
- `todo → ready` khi mọi cha `done` (dispatcher tick). Kết quả của cha được đưa vào prompt của con.
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any

from .errors import Conflict, HubError, NotFound
from .events import make_event
from .store import now_iso
from .task_report import REPORT_FORMAT

if TYPE_CHECKING:
    from .hub import Hub

STATUSES = ("triage", "todo", "ready", "running", "review", "done", "blocked", "archived")
OPEN = ("triage", "todo", "ready", "running", "review")
LIST_KEYS = (
    "id", "team_id", "assignee_agent_id", "role", "kind", "title", "status", "priority", "created_by", "origin_task_id", "decomposed",
    "current_run_id", "consecutive_failures", "attempts", "block_reason", "wait_reason", "wait_since", "not_before", "result_summary",
    "created_at", "updated_at", "started_at", "done_at", "workstream_id",
)
WORKSPACE_KINDS = ("dir", "scratch", "worktree", "filehub")


def _trunc(s: Any, n: int) -> Any:
    if isinstance(s, str) and len(s) > n:
        return s[:n] + "…"
    return s


class TaskService:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub

    @property
    def store(self):
        return self.hub.store

    @property
    def conn(self):
        return self.hub.store.conn

    # ------------------------------------------------------------------ events
    def publish(self, type_: str, task: dict[str, Any], payload: dict[str, Any], *, agent_id: str | None = None) -> None:
        ev = make_event(type_, agent_id or task.get("assignee_agent_id"), {"task_id": task["id"], **payload})
        ev.task_id = task["id"]
        ev.team_id = task.get("team_id")
        self.hub.publish(ev)

    # ------------------------------------------------------------------ đọc
    def row(self, task_id: str) -> dict[str, Any]:
        r = self.store._row("tasks", self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
        if r is None:
            rows = self.conn.execute("SELECT * FROM tasks WHERE id LIKE ? LIMIT 2", (task_id + "%",)).fetchall()
            if len(rows) == 1:
                r = self.store._row("tasks", rows[0])
        if r is None:
            raise NotFound(f"không tìm thấy task '{task_id}'")
        return r

    def maybe(self, task_id: str | None) -> dict[str, Any] | None:
        if not task_id:
            return None
        r = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return self.store._row("tasks", r)

    @staticmethod
    def finished(t: dict[str, Any] | None) -> bool:
        """Task đã xong và kết quả còn hiệu lực cho task con: `done`, hoặc `done` rồi mới lưu trữ (`archived` còn `done_at`)."""
        return bool(t) and (t["status"] == "done" or (t["status"] == "archived" and bool(t.get("done_at"))))  # type: ignore[index]

    def parents(self, task_id: str) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT parent_id FROM task_links WHERE child_id=? ORDER BY created_at", (task_id,))]

    def children(self, task_id: str) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT child_id FROM task_links WHERE parent_id=? ORDER BY created_at", (task_id,))]

    def subtasks(self, root_id: str) -> list[dict[str, Any]]:
        return [self.store._row("tasks", r) for r in self.conn.execute("SELECT * FROM tasks WHERE origin_task_id=? ORDER BY created_at", (root_id,))]  # type: ignore[misc]

    def comments(self, task_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM task_comments WHERE task_id=? ORDER BY created_at, rowid", (task_id,))]

    def cost(self, task_id: str) -> float:
        return float(self.conn.execute("SELECT COALESCE(SUM(cost_usd),0) FROM runs WHERE task_id=?", (task_id,)).fetchone()[0])

    def _list_row(self, t: dict[str, Any]) -> dict[str, Any]:
        out = {k: t.get(k) for k in LIST_KEYS}
        out["result_summary"] = _trunc(out["result_summary"], 300)
        out["parents"] = self.parents(t["id"])
        out["children"] = self.children(t["id"])
        out["cost_usd"] = round(self.cost(t["id"]), 8)
        return out

    def list(
        self, *, team: str | None = None, status: str | list[str] | None = None, assignee: str | None = None, origin: str | None = None,
        include_archived: bool = False, limit: int = 200, workstream: str | None = None,
    ) -> list[dict[str, Any]]:
        where, args = ["deleted_at IS NULL"], []
        if team:
            where.append("team_id=?")
            args.append(team)
        if status:
            sts = [status] if isinstance(status, str) else list(status)
            where.append(f"status IN ({','.join('?' * len(sts))})")
            args += sts
        elif not include_archived:
            where.append("status != 'archived'")
        if assignee:
            where.append("assignee_agent_id=?")
            args.append(assignee)
        if origin:
            where.append("origin_task_id=?")
            args.append(origin)
        if workstream:
            where.append("workstream_id=?")
            args.append(workstream)
        sql = "SELECT * FROM tasks WHERE " + " AND ".join(where) + " ORDER BY priority DESC, created_at ASC LIMIT ?"
        args.append(int(limit))
        return [self._list_row(self.store._row("tasks", r)) for r in self.conn.execute(sql, args)]  # type: ignore[arg-type]

    def get(self, task_id: str) -> dict[str, Any]:
        t = self.row(task_id)
        out = self._list_row(t)
        for k in ("body", "workspace", "overrides", "result_schema", "result_json", "max_retries", "idempotency_key", "retry_from_run_id", "review_rounds", "rate_limit_hits", "lease_expires_at", "last_heartbeat_at"):
            out[k] = t.get(k)
        out["result_summary"] = t.get("result_summary")
        out["parents"] = [self._brief(p) for p in self.parents(t["id"])]
        out["children"] = [self._brief(c) for c in self.children(t["id"])]
        out["subtasks"] = [{k: s.get(k) for k in ("id", "title", "status", "assignee_agent_id", "role", "block_reason")} for s in self.subtasks(t["id"])]
        out["comments"] = self.comments(t["id"])
        out["runs"] = [
            dict(r) for r in self.conn.execute(
                "SELECT id, agent_id, kind, status, outcome, cost_usd, queued_at, started_at, ended_at, session_id, parent_run_id, error FROM runs WHERE task_id=? ORDER BY queued_at",
                (t["id"],),
            )
        ]
        return out

    GET_MANY_MAX = 50
    MANY_KEYS = ("id", "title", "status", "assignee_agent_id", "team_id", "kind", "origin_task_id", "decomposed", "current_run_id",
                 "block_reason", "wait_reason", "wait_since", "created_at", "updated_at", "started_at", "done_at", "manager_conversation_id")

    def get_many(self, ids: Any) -> dict[str, dict[str, Any]]:
        """`task.get_many {ids}` (plan-reply-ux C7) → `{id: task}` — bản GỌN của `task.get` cho thẻ việc của web (trạng thái, run, task con),
        BA truy vấn cho cả lô thay vì N × (task + cha/con + bình luận + run) của `task.get`. Id không có/đã xoá bị bỏ (không lỗi).
        Mỗi task: `MANY_KEYS` + `result_summary` (≤ 300 ký tự như `task.list`) + `runs` (như `task.get`, không `error`) + `subtasks`
        (task con do lead tách — `origin_task_id`: id, title, status, assignee_agent_id, role, block_reason, current_run_id)."""
        want = [str(x) for x in (ids or []) if isinstance(x, str) and x][: self.GET_MANY_MAX]
        want = list(dict.fromkeys(want))
        if not want:
            return {}
        js = json.dumps(want)
        out: dict[str, dict[str, Any]] = {}
        for r in self.conn.execute(f"SELECT {', '.join(self.MANY_KEYS)}, result_summary FROM tasks "
                                   "WHERE id IN (SELECT value FROM json_each(?)) AND deleted_at IS NULL", (js,)):
            d = {k: r[k] for k in self.MANY_KEYS}
            d["result_summary"] = _trunc(r["result_summary"], 300)
            d["runs"], d["subtasks"] = [], []
            out[d["id"]] = d
        if not out:
            return {}
        have = json.dumps(list(out))
        for r in self.conn.execute(
                "SELECT id, task_id, agent_id, kind, status, outcome, queued_at, started_at, ended_at FROM runs "
                "WHERE task_id IN (SELECT value FROM json_each(?)) ORDER BY queued_at, rowid", (have,)):
            out[r["task_id"]]["runs"].append({k: r[k] for k in r.keys() if k != "task_id"})
        for r in self.conn.execute(
                "SELECT id, origin_task_id, title, status, assignee_agent_id, role, block_reason, current_run_id FROM tasks "
                "WHERE origin_task_id IN (SELECT value FROM json_each(?)) AND deleted_at IS NULL ORDER BY created_at, rowid", (have,)):
            out[r["origin_task_id"]]["subtasks"].append({k: r[k] for k in r.keys() if k != "origin_task_id"})
        return out

    def last_work_run(self, task_id: str) -> dict[str, Any] | None:
        # `+kind`: không cho SQLite chọn index runs_kind_queued (quét mọi run kind=task) thay vì runs_task
        r = self.conn.execute("SELECT id FROM runs WHERE task_id=? AND +kind='task' ORDER BY queued_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
        return self.store.get_run(r[0]) if r else None

    def _brief(self, tid: str) -> dict[str, Any]:
        t = self.maybe(tid)
        return {"id": tid, "title": t["title"] if t else None, "status": t["status"] if t else None}

    # ------------------------------------------------------------------ tạo
    MAX_EXTRA_WRITE_ROOTS = 5

    def _extra_write_roots(self, ws: dict[str, Any]) -> list[str]:
        """`workspace.extra_write_roots` (hồ sơ phê duyệt): thư mục NGOÀI repo mà run của task được ghi không cần duyệt (vd git worktree
        của ticket ở `~/Workspace/_wt/<tên>`). Mỗi thư mục: tuyệt đối, nằm TRONG workspace.allowed_roots (không phải chính gốc đó),
        không phải/không chứa vùng bảo vệ (validate_workspace), có thể chưa tồn tại (agent tạo worktree trong run)."""
        from pathlib import Path

        from .workspace import validate_workspace

        raw = ws.get("extra_write_roots")
        if raw in (None, []):
            return []
        if ws.get("kind") not in ("dir", "worktree", "scratch", "filehub"):
            raise HubError("extra_write_roots chỉ dùng với workspace dir|worktree|scratch|filehub")
        if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw) or len(raw) > self.MAX_EXTRA_WRITE_ROOTS:
            raise HubError(f"extra_write_roots phải là danh sách ≤ {self.MAX_EXTRA_WRITE_ROOTS} đường dẫn tuyệt đối")
        roots = []
        for r in self.hub.config.get("workspace.allowed_roots") or []:
            try:
                roots.append(Path(str(r)).expanduser().resolve())
            except (OSError, RuntimeError):
                continue
        out: list[str] = []
        for x in raw:
            p = Path(x.strip()).expanduser()
            if not p.is_absolute():
                raise HubError(f"extra_write_roots: '{x}' phải là đường dẫn tuyệt đối")
            try:
                rp = p.resolve()
            except (OSError, RuntimeError):
                raise HubError(f"extra_write_roots: đường dẫn không hợp lệ {x!r}") from None
            if any(rp == r or r.is_relative_to(rp) for r in roots):
                raise HubError(f"extra_write_roots: '{rp}' là/chứa cả một gốc workspace — quá rộng, chỉ định thư mục cụ thể (vd worktree)")
            validate_workspace(self.hub, {"kind": "dir", "path": str(rp)}, "extra_write_roots")
            out.append(str(rp))
        return list(dict.fromkeys(out))

    WORKTREE_META_KEYS = ("repo", "branch", "base", "path", "owned", "created_at", "branch_created", "deps")

    def _worktree_ws(self, ws: dict[str, Any] | None, repo: str, branch: str, base: Any, path: Any, warnings: list[str]) -> dict[str, Any]:
        """Tạo/dùng lại worktree (`ensure_worktree_meta`) → workspace `{"kind": "dir", "path": <worktree>, "worktree": <metadata>}`
        (giữ `extra_write_roots`). Cảnh báo: tạo/dùng lại, Windows chưa bật core.longpaths, cần `npm ci`."""
        from .workspace import ensure_worktree_meta, longpaths_warning

        meta = ensure_worktree_meta(self.hub, repo, branch, base, path)
        out: dict[str, Any] = {"kind": "dir", "path": meta["path"], "worktree": meta}
        if (ws or {}).get("extra_write_roots"):
            out["extra_write_roots"] = ws["extra_write_roots"]  # type: ignore[index]
        warnings.append(f"{'đã tạo' if meta['owned'] else 'dùng lại'} worktree {meta['path']} (nhánh {branch}, base {meta.get('base')}) — "
                        "dọn khi ghép xong: `cfharness worktree clean` (chỉ worktree hub tạo, sạch, nhánh đã merge)")
        lp = longpaths_warning(meta["repo"])
        if lp:
            warnings.append(lp)
        deps = meta.get("deps") or {}
        if deps.get("needs_install"):
            warnings.append(f"worktree chưa có node_modules ({deps.get('reason')}): agent chạy `cfharness deps ensure .` trong worktree trước khi build/test")
        return out

    def _check_worktree_meta(self, meta: Any, path: str) -> dict[str, Any]:
        """Metadata worktree truyền vào cùng workspace (task con kế thừa) phải khớp thực tế: `path` = workspace, là worktree git của
        `repo`. Chỉ giữ các khoá đã biết — không ai gắn được metadata giả để `worktree clean` gỡ thư mục khác."""
        import os

        from .workspace import git_root, worktree_paths

        if not isinstance(meta, dict) or not meta.get("repo") or not meta.get("path") or not meta.get("branch"):
            raise HubError("workspace.worktree phải là metadata {repo, branch, base, path, owned, created_at}")

        def same(a: str, b: str) -> bool:
            return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))

        root = git_root(str(meta["repo"]))
        if not same(str(meta["path"]), path) or root is None or same(root, path)                 or not any(same(path, x) for x in worktree_paths(root)):
            raise HubError(f"workspace.worktree không khớp: {meta.get('path')} không phải worktree của {meta.get('repo')}")
        out = {k: meta[k] for k in self.WORKTREE_META_KEYS if k in meta}
        # `owned`/`branch_created` KHÔNG BAO GIỜ lấy từ người gọi (agent tạo task được): ghi đè theo sổ worktree của hub
        from .workspace import registered_worktree

        ent = registered_worktree(self.hub.store, path)
        out["owned"] = ent is not None
        out["branch_created"] = bool(ent and ent.get("branch_created") and ent.get("branch") == out.get("branch"))
        return out

    def _same_lock_tasks(self, path: str, exclude: set[str]) -> list[str]:
        """Task đang mở dùng cùng khoá repo với `path` (dispatcher không cho chạy cùng lúc — `workspace_locked`). Bỏ task gốc
        (`root`, không tự chạy) và `exclude` (cha/gốc của task mới: đằng nào cũng chạy sau chúng)."""
        from .workspace import task_lock_target

        runs = self.hub.runs
        locks = runs.locks
        mine = runs.lock_keys({"cwd": path, "run_opts": {"workspace_kind": "dir"}}, None)[1]  # B1: cùng hàm tính khoá với run
        if not mine:
            return []
        cache: dict[str, list[str]] = {}
        out = []
        for r in self.conn.execute(f"SELECT id, workspace FROM tasks WHERE kind != 'root' AND status IN ({','.join('?' * len(OPEN))}) "
                                   "ORDER BY created_at DESC LIMIT 200", OPEN):
            if r[0] in exclude:
                continue
            try:
                ws = json.loads(r[1]) if isinstance(r[1], str) else (r[1] or {})
            except ValueError:
                continue
            if not isinstance(ws, dict) or not (ws.get("path") or ws.get("ref") or ws.get("extra_write_roots")):
                continue
            sig = json.dumps([ws, r[0] if ws.get("kind") == "worktree" else None], sort_keys=True, default=str)
            if sig not in cache:
                cache[sig] = runs.lock_keys(task_lock_target({"id": r[0], "workspace": ws}), None)[1]
            if any(locks.conflicts(a, b) for a in mine for b in cache[sig]):
                out.append(r[0])
        return out

    def create(self, data: dict[str, Any], *, created_by: str = "human") -> dict[str, Any]:
        key = data.get("idempotency_key")
        if key:
            r = self.conn.execute("SELECT id FROM tasks WHERE idempotency_key=?", (key,)).fetchone()
            if r:
                out = self.get(r[0])
                out["idempotent_replay"] = True
                return out
        title = (data.get("title") or "").strip()
        body = data.get("body") or ""
        if not title:
            if not body.strip():
                raise HubError("task cần title hoặc body")
            title = body.strip().splitlines()[0][:80]
        team_id = data.get("team") or data.get("team_id")
        assignee = data.get("assignee") or data.get("assignee_agent_id")
        team = None
        if team_id:
            team = self.hub.teams.row(team_id)
        if assignee:
            self.hub.agents.get_row(assignee)
            if team and not self.hub.teams.member(team_id, assignee):
                raise HubError(f"agent '{assignee}' không thuộc team '{team_id}' — `cfharness team member add {team_id} {assignee}` trước")
        if not team_id and not assignee:
            raise HubError("task cần team hoặc assignee")
        parents = [self.row(p)["id"] for p in (data.get("parents") or [])]
        ws = data.get("workspace")
        if isinstance(ws, str):
            if ws.startswith("filehub:"):
                ws = {"kind": "filehub", "ref": ws}
            else:
                ws = {"kind": "dir", "path": ws} if ws not in WORKSPACE_KINDS else {"kind": ws}
        if ws is None and team is not None:
            ws = self.hub.teams.policies(team).workspace
        from .dispatch.integrate import strip_internal

        ws = strip_internal(ws)  # `integration`/`isolation`/`merge_for` chỉ hub ghi (luồng D), không nhận từ người/agent
        warnings: list[str] = []
        # id + kiểu task tính TRƯỚC workspace: nhánh của worktree đổi từ đường B cũ cần id; task gốc (tách việc) giữ đường B để mỗi
        # task con tự có worktree riêng
        tid = "t_" + uuid.uuid4().hex[:10]
        origin = data.get("origin_task_id")
        decompose = data.get("decompose")
        lead = self.hub.teams.lead(team_id) if team_id else None
        if decompose is None:
            decompose = bool(team is not None and not assignee and not origin and lead and self.hub.teams.policies(team).auto_decompose)
        if decompose and not lead:
            raise HubError(f"team '{team_id}' chưa có lead — không tách việc được")
        wt = data.get("worktree")
        if wt:
            # worktree riêng do hub tạo → workspace dir = worktree: khoá repo theo gốc worktree, chạy song song với task khác cùng repo
            if not isinstance(wt, dict) or not wt.get("branch"):
                raise HubError("worktree cần {repo, branch, base?, path?}")
            repo = wt.get("repo") or (ws or {}).get("path")
            if not repo:
                raise HubError("worktree cần repo (hoặc workspace = đường dẫn repo)")
            ws = self._worktree_ws(ws, str(repo), str(wt["branch"]), wt.get("base"), wt.get("path"), warnings)
        elif ws and ws.get("kind") == "worktree" and ws.get("path") and not decompose:
            # đường B cũ (cwd = repo, `claude --worktree`): task mới đổi sang worktree do hub tạo trên nhánh `cfh/<name|task id>` —
            # khoá/checkpoint/diff/dọn như mọi worktree khác. Task gốc tách việc giữ nguyên: task con của nó đổi khi được tạo.
            from pathlib import Path

            from .workspace import validate_workspace

            rp = Path(str(ws["path"])).expanduser()
            if not rp.is_dir():
                raise HubError(f"workspace worktree: repo không tồn tại: {ws.get('path')}")
            validate_workspace(self.hub, {"kind": "dir", "path": str(rp)}, "repo của workspace worktree")
            branch = f"cfh/{str(ws.get('name') or '').strip() or tid}"
            ws = self._worktree_ws(ws, str(rp.resolve()), branch, None, None, warnings)
        if ws and data.get("extra_write_roots") is not None:
            ws = {**ws, "extra_write_roots": data["extra_write_roots"]}
        if ws:
            if ws.get("kind") not in WORKSPACE_KINDS:
                raise HubError("workspace.kind phải là dir|scratch|worktree|filehub")
            if ws.get("kind") == "worktree" and ws.get("path"):
                # worktree của repo `path` (claude --worktree tạo trong repo) — repo phải nằm trong gốc người cho phép
                from pathlib import Path

                from .workspace import validate_workspace

                wp = Path(str(ws["path"])).expanduser()
                if not wp.is_dir():
                    raise HubError(f"workspace worktree: repo không tồn tại: {ws.get('path')}")
                validate_workspace(self.hub, {"kind": "dir", "path": str(wp)}, "repo của workspace worktree")
                ws = {**ws, "path": str(wp.resolve())}
            if ws.get("kind") == "filehub":  # thư mục chung Không gian số qua cổng: `filehub:<tên>[/<con>]` (khoá theo gốc thư mục chung)
                ref = str(ws.get("ref") or ws.get("path") or "")
                if not ref.startswith("filehub:"):
                    ref = "filehub:" + ref
                lane_t = self.hub.filehub.lane_target(ref)  # type: ignore[attr-defined]
                if lane_t is None:  # thư mục đồng bộ cũ cần chuyển / tên sai → lỗi có giải thích
                    self.hub.filehub.resolve_ref(ref)  # type: ignore[attr-defined]
                # cổng cfharness: không bản sao — cây dựng lúc run chạy; khoá theo gốc trên server
                ws = {**ws, "ref": ref, "path": None, "folder": lane_t["folder"], "lane": True}
            if ws.get("extra_write_roots") is not None:
                ws = {**ws, "extra_write_roots": self._extra_write_roots(ws)}
            if ws.get("kind") == "dir":
                from pathlib import Path

                from .workspace import git_root

                p = Path(str(ws.get("path") or "")).expanduser()
                if not p.is_dir():
                    raise HubError(f"workspace dir không tồn tại: {ws.get('path')}")
                from .workspace import validate_workspace
                validate_workspace(self.hub, {"kind": "dir", "path": str(p)}, "workspace của task")
                ws = {**ws, "path": str(p.resolve())}
                if ws.get("worktree") is not None:  # metadata worktree (task con kế thừa workspace của task cha/gốc) — kiểm lại
                    ws = {**ws, "worktree": self._check_worktree_meta(ws["worktree"], ws["path"])}
                if git_root(p) is None:
                    warnings.append("thư mục không phải repo git: hub chỉ khoá + ghi danh sách file bị sửa, KHÔNG hoàn tác được (run revert)")
                same = self._same_lock_tasks(str(p.resolve()), set(parents) | {str(data.get("origin_task_id") or "")})
                from .guard.locks import repo_lock_mode

                if same and repo_lock_mode(self.hub.config) == "files":
                    warnings.append(f"cùng repo với task đang mở {', '.join(same[:5])}: chế độ khoá theo file (guard.repo_lock=files) "
                                    "cho chạy song song; hai task sửa CÙNG một file thì task đến sau bị từ chối ghi file đó")
                elif same:
                    warnings.append(f"cùng thư mục (khoá repo) với task đang mở {', '.join(same[:5])}: task này CHỜ các task đó xong "
                                    "(workspace_locked), không chạy song song. Muốn song song: tạo task với `worktree` "
                                    "{repo, branch, base} để hub tạo worktree riêng làm workspace (extra_write_roots không gỡ khoá)")
        overrides = dict(data.get("overrides") or {})
        for k in ("model", "effort", "budget_usd", "max_runtime_s"):
            if data.get(k) is not None:
                overrides[k] = data[k]
        ws_id = self.resolve_workstream(data.get("workstream_id") or data.get("workstream"))
        if ws_id is None and origin:  # task con (lead tách) thuộc luồng của task gốc
            r = self.conn.execute("SELECT workstream_id FROM tasks WHERE id=?", (origin,)).fetchone()
            ws_id = r[0] if r and r[0] else None
        if decompose:
            # cha chưa xong → `todo` như task thường: lead lập kế hoạch khi đã có kết quả của cha (dispatcher thăng lên `triage`)
            status, kind = "triage" if all(self.finished(self.row(p)) for p in parents) else "todo", "root"
        else:
            kind = "task"
            status = "ready" if all(self.finished(self.row(p)) for p in parents) else "todo"
        now = now_iso()
        row = {
            "id": tid, "team_id": team_id, "assignee_agent_id": assignee if not decompose else None, "role": data.get("role"), "kind": kind,
            "title": title, "body": body, "status": status, "priority": int(data.get("priority") or 0), "created_by": created_by,
            "workspace": ws, "overrides": overrides or None, "result_schema": data.get("result_schema"),
            "max_retries": data.get("max_retries"), "idempotency_key": key, "origin_task_id": origin, "plan_key": data.get("plan_key"),
            "created_at": now, "updated_at": now, "workstream_id": ws_id,
        }
        with self.store.tx():
            self.store._insert("tasks", row)
            for p in parents:
                self.conn.execute("INSERT OR IGNORE INTO task_links(parent_id, child_id, created_at) VALUES (?,?,?)", (p, tid, now))
        t = self.row(tid)
        self.publish("task.created", t, {"title": title, "status": status, "kind": kind, "parents": parents, "created_by": created_by})
        self.hub.dispatcher.kick()
        out = self.get(tid)
        out["warnings"] = warnings
        out["idempotent_replay"] = False
        return out

    def resolve_workstream(self, ref: Any) -> str | None:
        """Mã luồng (`ws_…`) hoặc khoá (vd. `LH-55166`, không phân biệt hoa thường) → id luồng. Rỗng → None; không có → NotFound."""
        ref = str(ref or "").strip()
        if not ref:
            return None
        r = self.conn.execute("SELECT id FROM workstreams WHERE id=? OR (key IS NOT NULL AND lower(key)=lower(?)) "
                              "ORDER BY (status='active') DESC, updated_at DESC LIMIT 1", (ref, ref)).fetchone()
        if r is None:
            raise NotFound(f"không có luồng việc '{ref}'")
        return str(r[0])

    def link(self, parent_id: str, child_id: str) -> dict[str, Any]:
        p, c = self.row(parent_id), self.row(child_id)
        if p["id"] == c["id"]:
            raise Conflict("không link task với chính nó")
        if p["id"] in self.descendants(c["id"]):
            raise Conflict(f"link {p['id']} → {c['id']} tạo chu trình — từ chối")
        if c["status"] not in ("todo", "ready", "triage"):
            raise HubError(f"task con {c['id']} đang {c['status']} — chỉ link khi con chưa chạy")
        self.conn.execute("INSERT OR IGNORE INTO task_links(parent_id, child_id, created_at) VALUES (?,?,?)", (p["id"], c["id"], now_iso()))
        if c["status"] in ("ready", "triage") and not self.finished(p):
            self.set_status(c["id"], "todo", reason=f"phụ thuộc {p['id']}")
        self.publish("task.linked", c, {"parent_id": p["id"]})
        return self.get(c["id"])

    def descendants(self, task_id: str) -> set[str]:
        seen: set[str] = set()
        stack = [task_id]
        while stack:
            cur = stack.pop()
            for ch in self.children(cur):
                if ch not in seen:
                    seen.add(ch)
                    stack.append(ch)
        return seen

    # ------------------------------------------------------------------ trạng thái
    def update(self, task_id: str, data: dict[str, Any]) -> None:
        data = {**data, "updated_at": now_iso()}
        self.store._update("tasks", "id", task_id, data)

    def set_status(self, task_id: str, to: str, *, reason: str | None = None, **fields: Any) -> dict[str, Any]:
        assert to in STATUSES, to
        t = self.row(task_id)
        frm = t["status"]
        data: dict[str, Any] = dict(fields)
        data["status"] = to
        if to == "running" and not t.get("started_at"):
            data["started_at"] = now_iso()
        if to == "done":
            data["done_at"] = now_iso()
            data.setdefault("block_reason", None)
        elif frm in ("done", "archived") and to != "archived":
            data.setdefault("done_at", None)  # mở lại (retry) → không còn "đã xong"; done → archived giữ done_at (`finished`)
        if to == "blocked":
            data["block_reason"] = reason
        if to in ("ready", "done", "blocked", "archived") and "wait_reason" not in data:
            data["wait_reason"] = None
        self.update(task_id, data)
        t2 = self.row(task_id)
        if frm != to:
            self.publish("task.status", t2, {"from": frm, "to": to, "reason": reason})
        return t2

    def comment(self, task_id: str, text: str, *, author: str = "human", kind: str = "comment", run_id: str | None = None) -> dict[str, Any]:
        t = self.row(task_id)
        if not text or not text.strip():
            raise HubError("comment rỗng")
        cid = "c_" + uuid.uuid4().hex[:10]
        self.conn.execute(
            "INSERT INTO task_comments(id, task_id, author, kind, text, run_id, created_at) VALUES (?,?,?,?,?,?,?)",
            (cid, t["id"], author, kind, text, run_id, now_iso()),
        )
        self.publish("task.comment", t, {"comment_id": cid, "author": author, "kind": kind, "text": _trunc(text, 500)})
        return {"comment_id": cid, "task_id": t["id"]}

    def block(self, task_id: str, reason: str) -> dict[str, Any]:
        t = self.row(task_id)
        if t["status"] in ("done", "archived"):
            raise HubError(f"task {t['id']} đang {t['status']}")
        return self.set_status(t["id"], "blocked", reason=reason or "blocked by human")

    def unblock(self, task_id: str) -> dict[str, Any]:
        t = self.row(task_id)
        if t["status"] != "blocked":
            raise HubError(f"task {t['id']} không ở trạng thái blocked (đang {t['status']})")
        if t["kind"] == "root" and t["decomposed"]:
            for s in self.subtasks(t["id"]):
                if s["status"] == "blocked":
                    self.unblock(s["id"])
            out = self.set_status(t["id"], "running", reason="unblock")
        elif t["kind"] == "root":
            to = "triage" if all(self.finished(self.maybe(p)) for p in self.parents(t["id"])) else "todo"
            out = self.set_status(t["id"], to, reason="unblock", consecutive_failures=0, not_before=None)
        else:
            to = "ready" if all(self.finished(self.maybe(p)) for p in self.parents(t["id"])) else "todo"
            out = self.set_status(t["id"], to, reason="unblock", consecutive_failures=0, not_before=None)
        self.hub.dispatcher.kick()
        return out

    def retry(self, task_id: str) -> dict[str, Any]:
        t = self.row(task_id)
        if t["status"] in ("running", "review") and t.get("current_run_id"):
            raise HubError(f"task {t['id']} đang chạy (run {t['current_run_id']})")
        if t["status"] == "blocked":
            return self.unblock(t["id"])
        if t["status"] in ("done", "archived"):
            out = self.set_status(t["id"], "triage" if t["kind"] == "root" else "ready", reason="retry", consecutive_failures=0, not_before=None, decomposed=0)
            self.hub.dispatcher.kick()
            return out
        self.update(t["id"], {"not_before": None, "consecutive_failures": 0})
        self.hub.dispatcher.kick()
        return self.row(t["id"])

    async def archive(self, task_id: str, *, reason: str | None = None, stop_running: bool = True) -> dict[str, Any]:
        t = self.row(task_id)
        if t["status"] == "archived":
            return t
        rid = t.get("current_run_id")
        out = self.set_status(t["id"], "archived", reason=reason or "archived", current_run_id=None, archived_at=now_iso())
        if rid and stop_running:
            run = self.store.get_run(rid)
            if run and run["status"] in ("queued", "running", "waiting_human"):
                try:
                    await self.hub.runs.stop(rid)
                except HubError:
                    pass
        if t["kind"] == "root":
            for s in self.subtasks(t["id"]):
                if s["status"] in OPEN or s["status"] == "blocked":
                    await self.archive(s["id"], reason=f"task gốc {t['id']} archived", stop_running=stop_running)
        if t.get("origin_task_id"):
            # task con bị huỷ có thể là task con CUỐI còn mở → xét lại task gốc (trước đây chỉ xét khi task con xong → task gốc
            # kẹt `running` mãi; sự cố 2026-11-14: t_b477adfb82, t_c9acb8faf7)
            disp = getattr(self.hub, "dispatcher", None)
            if disp is not None:
                disp._refresh_root(self.row(t["id"]))
        return out

    def reassign(self, task_id: str, assignee: str, *, by: str | None = None, reason: str | None = None) -> dict[str, Any]:
        """Đổi người làm task CHƯA CHẠY (todo/ready/blocked) mà GIỮ nguyên vị trí trong DAG/task gốc — thay cho "huỷ rồi tạo lại"
        (làm task gốc mất task con). Task đang chạy/review/xong/đã huỷ, hoặc task gốc → từ chối."""
        t = self.row(task_id)
        if t["kind"] == "root":
            raise HubError(f"task {t['id']} là task gốc — đổi người làm ở từng task con")
        if t["status"] not in ("todo", "ready", "blocked"):
            raise Conflict(f"task {t['id']} đang {t['status']} — chỉ đổi người làm được task chưa chạy (todo/ready/blocked)",
                           data={"status": t["status"]})
        if t.get("current_run_id"):
            raise Conflict(f"task {t['id']} đang có run {t['current_run_id']}", data={"run_id": t["current_run_id"]})
        assignee = str(assignee or "").strip()
        if not assignee:
            raise HubError("thiếu assignee")
        row = self.hub.agents.get_row(assignee)  # NotFound / đã archive → lỗi
        if row.get("archived_at"):
            raise HubError(f"agent '{assignee}' đã bị xoá mềm")
        if t.get("team_id") and not self.hub.teams.member(t["team_id"], assignee):
            raise HubError(f"agent '{assignee}' không thuộc team '{t['team_id']}' — `cfharness team member add {t['team_id']} {assignee}` trước")
        prev = t.get("assignee_agent_id")
        if prev == assignee:
            return t
        self.update(t["id"], {"assignee_agent_id": assignee, "not_before": None})
        out = self.row(t["id"])
        self.publish("task.reassigned", out, {"from": prev, "to": assignee, "by": by, "reason": reason})
        disp = getattr(self.hub, "dispatcher", None)
        if disp is not None:
            disp.kick()
        return out

    # ------------------------------------------------------------------ prompt
    def _parent_context(self, t: dict[str, Any]) -> str:
        parts = []
        for pid in self.parents(t["id"]):
            p = self.row(pid)
            res = p.get("result_summary") or "(no summary)"
            block = f"### {p['title']} ({p['id']}, by {p.get('assignee_agent_id') or '-'})\n{_trunc(res, 6000)}"
            if p.get("result_json") is not None:
                block += "\nStructured result: " + _trunc(json.dumps(p["result_json"], ensure_ascii=False), 4000)
            parts.append(block)
        return "\n\n".join(parts)

    def _comments_block(self, t: dict[str, Any]) -> str:
        cs = self.comments(t["id"])
        return "\n".join(f"- [{c['created_at']}] {c['author']} ({c['kind']}): {_trunc(c['text'], 2000)}" for c in cs)

    def _team_block(self, t: dict[str, Any], agent_id: str) -> str:
        if not t.get("team_id"):
            return ""
        team = self.hub.teams.find(t["team_id"])
        if not team:
            return ""
        m = self.hub.teams.member(team["id"], agent_id)
        # charter team nằm trong SYSTEM PROMPT (khối (3), FR-RT-10 — hardening H-15), không lặp ở đây
        s = f"You are a member of team '{team['name']}' ({team['id']}) with role '{(m or {}).get('role', 'worker')}'."
        return s + (" Follow the team charter in your system prompt." if (team.get("charter") or "").strip() else "")

    def worker_prompt(self, t: dict[str, Any], agent_id: str, *, hub_self: bool) -> str:
        lines = [f"[cfharness task {t['id']}] You have been assigned a task by cfharness."]
        tb = self._team_block(t, agent_id)
        if tb:
            lines.append(tb)
        lines.append(f"\n## Task: {t['title']}\n{t.get('body') or ''}".rstrip())
        pc = self._parent_context(t)
        if pc:
            lines.append("\n## Results of prerequisite tasks (already done — build on them)\n" + pc)
        cb = self._comments_block(t)
        if cb:
            lines.append("\n## Comments on this task (oldest first — address any requested changes)\n" + cb)
        proto = ["\n## Protocol", "- Do the task yourself in the current working directory. Prefer reasonable assumptions (state them)."
                 + (" If a decision genuinely needs someone else, call the `ask_human` tool with 2-5 concrete options, then end your turn; "
                    "the answer will appear in the task comments." if hub_self else " Do not ask questions.")]
        if hub_self:
            proto += [
                ("- When done, call the tool `mcp__hub-self__task_complete` with `summary` = the same task report as below (and "
                 "`result` if useful)."),
                "- If you cannot proceed without a human decision, call `mcp__hub-self__task_block` with the reason.",
            ]
        proto.append("- " + REPORT_FORMAT)
        lines += proto
        return "\n".join(lines)

    def resume_prompt(self, t: dict[str, Any], outcome: str) -> str:
        return (
            f"[cfharness task {t['id']}] Your previous attempt at this task ended unexpectedly (outcome: {outcome}). "
            "Continue the task from where you left off. Re-check the current state (files, results) before repeating any action "
            "that may already have run, then finish with the whole task result in the same format: the outcome in one sentence, then short "
            "bullets for what the reader needs."
        )

    def lead_prompt(self, t: dict[str, Any], lead_id: str) -> str:
        team = self.hub.teams.row(t["team_id"], allow_archived=True)
        roster = []
        for m in self.hub.teams.members(team["id"]):
            if m["agent_id"] == lead_id or m.get("agent_archived_at"):
                continue
            roster.append(f"- {m['agent_id']} (team role: {m['role']}; agent role: {m.get('agent_role') or '-'}): {m.get('agent_description') or ''}".rstrip())
        lines = [
            f"[cfharness plan {t['id']}] You are the LEAD of team '{team['name']}' ({team['id']}). Break the request below into subtasks for your team.",
        ]
        lines.append("Team members you can assign (use the exact id):\n" + ("\n".join(roster) or "(none)"))
        lines.append(f"\n## Request: {t['title']}\n{t.get('body') or ''}".rstrip())
        pc = self._parent_context(t)
        if pc:
            lines.append("\n## Results of prerequisite tasks (already done; copy what a subtask needs into its `body`)\n" + pc)
        cb = self._comments_block(t)
        if cb:
            lines.append("\n## Comments\n" + cb)
        lines.append(
            "\n## How to answer\n"
            "- Do NOT do the work yourself. Return only the plan as structured output.\n"
            "- Each subtask: `key` (short unique id), `title`, `body` (self-contained instructions — the worker sees only this plus the results of its parents), "
            "`assignee` (a member id from the list, matched by role/description; workers do the work, not reviewers), and `parents` (keys of subtasks whose output it needs).\n"
            "- Prefer few subtasks (2-5). Model real dependencies with `parents` (e.g. research before writing). Keep the plan acyclic.\n"
            "- `isolate: true` asks cfharness for a separate git worktree for that subtask: set it on every subtask that can run at the same "
            "time as another one in the same repo or worktree, whether it edits files or only runs builds, tests or an investigation there. "
            "Subtasks that share a worktree run one at a time, even when their instructions say read-only. The new worktree starts from the last "
            "commit, and cfharness merges its commits back. Leave it out for strictly sequential subtasks and for one that must work on the "
            "task's own branch (push it, open its PR). Workers never create worktrees themselves.\n"
            "- `repo` (optional): path of the git repository a subtask works in, relative to the task's workspace — only when that workspace "
            "holds several repositories; cfharness keeps one integration branch per repository.\n"
            "- `summary`: one sentence describing the plan."
        )
        return "\n".join(lines)

    def review_prompt(self, t: dict[str, Any], reviewer_id: str) -> str:
        lines = [f"[cfharness review {t['id']}] Review the result of a task done by '{t.get('assignee_agent_id')}'. You have read-only intent: do NOT modify files."]
        tb = self._team_block(t, reviewer_id)
        if tb:
            lines.append(tb)
        lines.append(f"\n## Task: {t['title']}\n{t.get('body') or ''}".rstrip())
        lines.append(f"\n## Worker's result\n{_trunc(t.get('result_summary') or '(no summary)', 8000)}")
        if t.get("result_json") is not None:
            lines.append("Structured result: " + _trunc(json.dumps(t["result_json"], ensure_ascii=False), 4000))
        run = self.last_work_run(t["id"])
        diff = (run or {}).get("diff") if run else None
        if diff and diff.get("files"):
            lines.append("Files changed: " + ", ".join(f"{f['path']} ({f['status']})" for f in diff["files"][:50]))
        cb = self._comments_block(t)
        if cb:
            lines.append("\n## Comments\n" + cb)
        lines.append(
            "\n## How to answer\nReturn structured output: `verdict` = \"approve\" if the result satisfies the task, otherwise \"request_changes\"; "
            "`comment` = concrete feedback (what to fix, or why it is acceptable)."
        )
        return "\n".join(lines)
