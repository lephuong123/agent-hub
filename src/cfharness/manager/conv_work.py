"""Việc của MỘT cuộc trò chuyện với điều phối viên (plan-reply-ux C2): RPC đọc `manager.conv_work {conversation_id, limit=50}`.

Nguồn (chỉ đọc DB — chạy trên luồng đọc, `daemon.OFFLOAD_READS`):
- task người giao trong hội thoại (`tasks.manager_conversation_id = cid`, ghi bởi `ManagerService.remember_origin`); task con do lead tách
  (`origin_task_id`) KHÔNG thành mục riêng — chúng là `parts {done, total}` của task gốc;
- run điều phối viên khởi chạy trong hội thoại (`hub_state.manager_tracked.run_conv`) + run "giao trực tiếp" `@agent`
  (`run_opts.direct.conversation_id`, 7 ngày gần nhất). Run của chính điều phối viên (`kind=manager`) và run thuộc task đã liệt kê bị bỏ.

Mỗi mục: `{kind, id, title, agent, state, label, tone, bucket, started_at, ended_at, duration_s, parts, run_id, live, href}`. Trạng thái qua
`present.display_state` (MỘT nguồn cho mọi bề mặt: approval/câu hỏi đang chờ đè lên run còn sống). `bucket` ∈ need | running | waiting | done |
failed (nhóm của danh sách + số trên dải). Mục đã xong quá `DONE_WINDOW_S` (24 h) không trả (dải chỉ đếm "xong gần đây"). Bước hiện tại
(`step` — tool cuối của agent, chỉ có trong RAM) do web điền từ `flow.snapshot`. Chữ là chữ THÔ (web gán textContent).
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from ..errors import HubError
from ..tui.model import parse_ts
from ..web import present as P

if TYPE_CHECKING:
    from ..hub import Hub

LIMIT_MAX = 100
DONE_WINDOW_S = 24 * 3600
DIRECT_WINDOW_S = 7 * 24 * 3600
BUCKETS = ("need", "running", "waiting", "done", "failed")
_NEED = frozenset({"waiting_human", "asking"})
_RUNNING = frozenset({"running", "review", "with_manager", "working"})
_WAITING = frozenset({"queued", "triage", "todo", "ready", "interrupted", "waiting", "budget_wait", *P.QUEUE_WAIT_STATES})
_DONE = frozenset({"done", "completed", "archived", "resumed"})


def bucket(state: str | None) -> str:
    """Khoá trạng thái hiển thị → nhóm của dải "Việc của cuộc trò chuyện này". Trạng thái lạ/kết thúc xấu → `failed`."""
    s = state or ""
    if s in _NEED:
        return "need"
    if s in _RUNNING:
        return "running"
    if s in _WAITING:
        return "waiting"
    if s in _DONE:
        return "done"
    return "failed"


def counts(items: list[dict[str, Any]]) -> dict[str, int]:
    out = {b: 0 for b in BUCKETS}
    for it in items:
        b = it.get("bucket")
        if b in out:
            out[b] += 1
    out["total"] = len(items)
    return out


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dur(start: Any, end: Any, now: float) -> int | None:
    a = parse_ts(start)
    if a is None:
        return None
    b = parse_ts(end) if end else now
    return max(0, int((b or now) - a))


def _state_run(r: dict[str, Any], idx: dict[str, dict[str, str]]) -> tuple[str, str, str]:
    st = P.run_state(r, idx)
    label, tone = P.run_status(st)
    return st, label, tone


def task_item(t: dict[str, Any], idx: dict[str, dict[str, str]], now: float) -> dict[str, Any]:
    """Một task (dạng `TaskService.get_many`) → mục. Trạng thái = run còn sống gần nhất (thống nhất với thẻ việc / `/runs`), không thì trạng
    thái task."""
    runs = [r for r in t.get("runs") or [] if isinstance(r, dict)]
    live = next((r for r in reversed(runs) if P.is_live_run(r)), None)
    last = live or (runs[-1] if runs else None)
    status = str(t.get("status") or "")
    if live and status not in ("done", "archived"):
        st, label, tone = _state_run(live, idx)
    else:
        st = status
        label, tone = P.TASK_STATUS.get(status, (status or "—", "muted"))
    subs = [s for s in t.get("subtasks") or [] if isinstance(s, dict)]
    ended = t.get("done_at") if status in ("done", "archived") else (t.get("updated_at") if bucket(st) == "failed" else None)
    started = t.get("started_at") or next((r.get("started_at") for r in runs if r.get("started_at")), None)
    return {"kind": "task", "id": t.get("id"), "title": P.first_line(t.get("title") or t.get("id"), 120),
            "agent": (last or {}).get("agent_id") or t.get("assignee_agent_id"), "state": st, "label": label, "tone": tone,
            "bucket": bucket(st), "started_at": started, "ended_at": ended, "duration_s": _dur(started, ended, now) if started else None,
            "parts": {"done": sum(1 for s in subs if s.get("status") == "done"), "total": len(subs)} if subs else None,
            "run_id": (last or {}).get("id"), "live": bool(live), "href": f"/tasks/{t.get('id')}", "created_at": t.get("created_at")}


def run_item(r: dict[str, Any], idx: dict[str, dict[str, str]], now: float) -> dict[str, Any]:
    st, label, tone = _state_run(r, idx)
    live = P.is_live_run(r)
    ended = None if live else r.get("ended_at")
    return {"kind": "run", "id": r.get("id"), "title": P.run_title(r, n=120), "agent": r.get("agent_id"), "state": st, "label": label,
            "tone": tone, "bucket": bucket(st), "started_at": r.get("started_at"), "ended_at": ended,
            "duration_s": _dur(r.get("started_at"), ended, now) if r.get("started_at") else None, "parts": None, "run_id": r.get("id"),
            "live": live, "href": f"/runs/{r.get('id')}", "created_at": r.get("queued_at")}


def _keep(it: dict[str, Any], now: float) -> bool:
    if it["bucket"] != "done":
        return True
    end = parse_ts(it.get("ended_at"))
    return end is None or now - end <= DONE_WINDOW_S


def conv_work(hub: "Hub", cid: str, limit: int = 50, *, now: float | None = None) -> dict[str, Any]:
    """`manager.conv_work` → `{conversation_id, items, counts}`. Hội thoại không có → NotFound (như `manager.history`)."""
    if not cid:
        raise HubError("thiếu tham số 'conversation_id'", code=-32602)
    hub.manager._conv_row(cid)  # type: ignore[attr-defined]
    now = time.time() if now is None else now
    limit = max(1, min(int(limit or 50), LIMIT_MAX))
    conn = hub.store.conn
    idx = P.need_index(hub.approvals.list("pending", limit=500), hub.questions.list("pending", limit=500))  # type: ignore[attr-defined]
    # lý do run còn chờ (như `provider.waits`): model local + `budget_wait` (đã duyệt, chờ ngân sách — plan-reply-ux D7)
    waits = {rid: why for rid, why in dict(getattr(hub.runs, "queue_wait", {}) or {}).items() if why in P.QUEUE_WAIT_STATES}
    waits.update({rid: "budget_wait" for rid in hub.runs.budget_waits()})
    idx["wait_run"] = waits

    tids = [r[0] for r in conn.execute("SELECT id FROM tasks WHERE manager_conversation_id=? AND deleted_at IS NULL "
                                       "ORDER BY created_at DESC LIMIT ?", (cid, LIMIT_MAX))]
    tasks: dict[str, dict[str, Any]] = {}
    step = hub.tasks.GET_MANY_MAX  # type: ignore[attr-defined]
    for i in range(0, len(tids), step):  # trần mỗi lần gọi của get_many < LIMIT_MAX → chia lô (plan-reply-ux-followups F3)
        tasks.update(hub.tasks.get_many(tids[i:i + step]))  # type: ignore[attr-defined]
    items = [task_item(tasks[t], idx, now) for t in tids if t in tasks]

    tracked = (hub.store.state_get("manager_tracked") or {}).get("run_conv") or {}
    rids = [r for r, c in tracked.items() if c == cid]
    since = _iso(now - DIRECT_WINDOW_S)
    cols = hub.store._runs_list_cols()
    rows = list(conn.execute(f"SELECT {cols} FROM runs WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(rids),))) if rids else []
    rows += list(conn.execute(f"SELECT {cols} FROM runs WHERE queued_at >= ? AND kind != 'manager' AND json_valid(run_opts) "
                              "AND json_extract(run_opts, '$.direct.conversation_id') = ? ORDER BY queued_at DESC LIMIT ?",
                              (since, cid, LIMIT_MAX)))
    seen: set[str] = set()
    for raw in rows:
        r = hub.store._row("runs", raw) or {}
        if not r.get("id") or r["id"] in seen or r.get("kind") == "manager" or (r.get("task_id") and r["task_id"] in tasks):
            continue
        seen.add(r["id"])
        items.append(run_item(r, idx, now))

    items = [it for it in items if _keep(it, now)]
    items.sort(key=lambda it: str(it.get("created_at") or ""), reverse=True)
    items = items[:limit]
    return {"conversation_id": cid, "items": items, "counts": counts(items)}
