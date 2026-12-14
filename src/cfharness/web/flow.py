"""Luồng việc ngay trong chat (`docs/dev-notes/ux-flow-in-chat.md`): `GET /api/manager/flow` — một ảnh chụp gọn cho island Điều phối:

- `need`: khay "Cần bạn" ghim trên ô nhập — thao tác phá huỷ chờ duyệt + câu hỏi chờ BẠN của MỌI agent, đếm bằng đúng định nghĩa của huy hiệu
  menu (`present.need_count`); câu hỏi còn ở điều phối viên chỉ là số `with_manager`. Mục cùng dạng với `actions` của ảnh chụp v2
  (`manager_feed.approval_json` / `question_json`) → island vẽ bằng CÙNG thẻ duyệt/câu hỏi, duyệt qua CÙNG `/api/manager/act/*` (`plan_action`,
  bước xác nhận, bước 2 → trang Duyệt).
- `team`: "Đội đang làm gì" (panel phải) — agent đang làm / chờ / hỏi, trạng thái qua `present.display_state` (dùng chung mọi bề mặt).
- `work`: thẻ việc sống trong hội thoại — `?work=t_…,r_…` (đích task/run của thẻ hành động điều phối viên) → trạng thái, agent, bước hiện tại,
  task con (`subs`, `parts` — plan-reply-ux C3).
- `recent`: "Vừa xong" — agent có lượt kết thúc trong `RECENT_WINDOW_S` (2 h), tối đa `RECENT_MAX` (C5).
- `conv_work` + `conv_counts` (khi có `?conv=mc_…`): dải "Việc của cuộc trò chuyện này" (C2, RPC `manager.conv_work`); id của các mục (và
  thẻ việc) được ghi vào `Feed.work_ids` → event trạng thái của chúng tới island qua khung SSE `work` (C4).

Chỉ RPC ĐỌC, chạy trên luồng đọc của daemon (`flow.snapshot` — thay `tui.snapshot` nặng —, `task.get_many` — MỘT lô thay N × `task.get` —,
`manager.conv_work`; cộng `question.list`, `manager.get`, `run.get`) (C7). Mọi chữ là chữ THÔ (island gán textContent).
"""

from __future__ import annotations

import re
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ..rpc import METHOD_NOT_FOUND, DaemonUnavailable, RpcError
from ..tui.model import parse_ts
from . import present as P

WORK_MAX = 12  # số thẻ việc tối đa mỗi lần hỏi
MANY_CHUNK = 50  # = TaskService.GET_MANY_MAX: trần mỗi lời gọi `task.get_many` ở daemon — web chia lô (plan-reply-ux-followups F3)
SUBS_MAX = 20  # task con hiện trong một thẻ (phần còn lại chỉ đếm trong `parts`)
RECENT_WINDOW_S = 2 * 3600
RECENT_MAX = 8
_WORK_ID = re.compile(r"^[tr]_[A-Za-z0-9_\-]{1,64}$")
_CONV_ID = re.compile(r"^mc_[A-Za-z0-9]{1,40}$")
# thứ tự "Đội đang làm gì": cần bạn trước, rồi đang làm, xếp hàng, chờ điều phối viên
_TEAM_ORDER = {"waiting_human": 0, "waiting": 1, "asking": 2, "working": 3, "with_manager": 4}


def _line(v: Any, n: int) -> str:
    s = " ".join(str(v or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _state(kind: str, key: str) -> dict[str, str]:
    if kind == "agent":
        ic, label, tone = P.agent_status(key)
        return {"state": key, "label": label, "tone": tone, "icon": ic}
    label, tone = P.run_status(key)
    return {"state": key, "label": label, "tone": tone}


def need_json(approvals: Any, qs: Any) -> dict[str, Any]:
    """Khay "Cần bạn": duyệt trước (chờ quá hạn → trước), rồi câu hỏi chờ bạn (cũ trước). `count` = `present.need_count` (= huy hiệu menu)."""
    from .manager_feed import approval_json, question_json

    aps = sorted([a for a in approvals or [] if isinstance(a, dict) and a.get("status", "open") in P.AP_PENDING],
                 key=lambda a: (a.get("status") != "waiting_human", str(a.get("opened_at") or "")))
    qopen = sorted([q for q in qs or [] if isinstance(q, dict) and q.get("status") == "open"], key=lambda q: str(q.get("created_at") or ""))
    items = [approval_json(a) for a in aps] + [{"kind": "question", **question_json(q)} for q in qopen]
    return {"count": P.need_count(approvals, qs), "approvals": len(aps), "questions": len(qopen),
            "with_manager": sum(1 for q in qs or [] if isinstance(q, dict) and q.get("status") == "with_manager"), "items": items}


def team_json(rows: Any, idx: dict[str, dict[str, str]], manager_id: str | None) -> list[dict[str, Any]]:
    """Agent KHÔNG rảnh (trừ điều phối viên — nó là người đang chat), cần bạn trước. Việc = tiêu đề task / nhãn thân thiện của prompt."""
    out = []
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("id") or r.get("id") == manager_id:
            continue
        st = P.agent_state(r, idx)
        if st not in _TEAM_ORDER:
            continue
        task = r.get("task")
        out.append({"id": r["id"], "name": r.get("name") or r["id"], "avatar": P.avatar_tone(r.get("name") or r["id"]), **_state("agent", st),
                    "task": P.run_title({"prompt": task}, n=90) if task else "", "tool": P.short_tool(r["last_tool"]) if r.get("last_tool") else "",
                    "run_id": r.get("current_run_id") or r.get("waiting_human") or r.get("last_run_id"), "started_at": r.get("run_started_at")})
    out.sort(key=lambda x: (_TEAM_ORDER.get(x["state"], 9), x["id"]))
    return out


def recent_json(rows: Any, idx: dict[str, dict[str, str]], manager_id: str | None, *, now: float | None = None) -> list[dict[str, Any]]:
    """"Vừa xong" (C5): agent đang rảnh có lượt gần nhất KẾT THÚC trong `RECENT_WINDOW_S` (pill kết quả + giờ), mới nhất trước, ≤ RECENT_MAX.
    Agent đang có việc (đã ở "Đang làm") và điều phối viên không có."""
    import time

    now = time.time() if now is None else now
    out = []
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("id") or r.get("id") == manager_id or P.agent_state(r, idx) in _TEAM_ORDER:
            continue
        st, end = r.get("last_run_status"), r.get("last_run_ended_at")
        t = parse_ts(end)
        if not st or st in P.LIVE_RUN or t is None or now - t > RECENT_WINDOW_S:
            continue
        label, tone = P.run_status(st)
        out.append({"id": r["id"], "name": r.get("name") or r["id"], "avatar": P.avatar_tone(r.get("name") or r["id"]), "state": st,
                    "label": label, "tone": tone, "run_id": r.get("last_run_id"), "ended_at": end})
    out.sort(key=lambda x: str(x["ended_at"]), reverse=True)
    return out[:RECENT_MAX]


def _step_agent(agent: str | None, rows: Any) -> str:
    for r in rows or []:
        if isinstance(r, dict) and agent and r.get("id") == agent and r.get("current_run_id") and r.get("last_tool"):
            return "Đang dùng " + P.short_tool(r["last_tool"])
    return ""


def sub_json(s: dict[str, Any], idx: dict[str, dict[str, str]], rows: Any) -> dict[str, Any]:
    """Một task con (C3): trạng thái task; đang chạy mà agent đang chờ duyệt/hỏi → trạng thái hiển thị của agent (present.display_state)."""
    st = str(s.get("status") or "")
    label, tone = P.TASK_STATUS.get(st, (st or "—", "muted"))
    ag = s.get("assignee_agent_id")
    if st == "running" and ag:
        row = next((r for r in rows or [] if isinstance(r, dict) and r.get("id") == ag), None)
        a = P.agent_state(row, idx) if row else ""
        if a in ("waiting_human", "asking"):
            label, tone = P.run_status(a)
            st = a
    return {"id": s.get("id"), "title": _line(s.get("title") or s.get("id"), 100), "agent": ag, "state": st, "label": label, "tone": tone,
            "step": _step_agent(ag, rows) if s.get("status") == "running" else "", "href": f"/tasks/{s.get('id')}"}


def _step(run_id: str | None, rows: Any) -> str:
    """Bước hiện tại của một run đang chạy = tool cuối của agent đang giữ run đó (`tui.snapshot.last_tool`)."""
    for r in rows or []:
        if isinstance(r, dict) and run_id and r.get("current_run_id") == run_id and r.get("last_tool"):
            return "Đang dùng " + P.short_tool(r["last_tool"])
    return ""


def work_task(t: dict[str, Any], idx: dict[str, dict[str, str]], rows: Any) -> dict[str, Any]:
    """Thẻ việc của một task: trạng thái = run gần nhất còn sống (thống nhất với /runs) hoặc trạng thái task."""
    runs = [r for r in t.get("runs") or [] if isinstance(r, dict)]
    live = next((r for r in reversed(runs) if P.is_live_run(r)), None)
    last = live or (runs[-1] if runs else None)
    if live and t.get("status") not in ("done", "archived"):
        s = _state("run", P.run_state(live, idx))
    else:
        label, tone = P.TASK_STATUS.get(str(t.get("status") or ""), (str(t.get("status") or "—"), "muted"))
        s = {"state": str(t.get("status") or ""), "label": label, "tone": tone}
    done = t.get("status") == "done"
    subs = [x for x in t.get("subtasks") or [] if isinstance(x, dict)]
    return {"kind": "task", "id": t.get("id"), "title": _line(t.get("title") or t.get("id"), 120), "agent": (last or {}).get("agent_id") or t.get("assignee_agent_id"),
            **s, "live": bool(live), "end": done or t.get("status") in ("archived",), "step": _step(live["id"] if live else None, rows),
            "run_id": (last or {}).get("id"), "href": f"/tasks/{t.get('id')}", "result": _line(t.get("result_summary"), 200) if done else "",
            "started_at": (live or last or {}).get("started_at"), "ended_at": t.get("done_at") if done else None,
            "parts": {"done": sum(1 for x in subs if x.get("status") == "done"), "total": len(subs)} if subs else None,
            "subs": [sub_json(x, idx, rows) for x in subs[:SUBS_MAX]]}


def work_run(r: dict[str, Any], idx: dict[str, dict[str, str]], rows: Any, titles: dict[str, str] | None = None) -> dict[str, Any]:
    if r.get("kind") == "manager":  # lượt của chính điều phối viên = chính cuộc trò chuyện này — không thành thẻ việc
        return {"kind": "run", "id": r.get("id"), "skip": True}
    live = P.is_live_run(r)
    return {"kind": "run", "id": r.get("id"), "title": P.run_title(r, titles, n=120), "agent": r.get("agent_id"), **_state("run", P.run_state(r, idx)),
            "live": live, "end": not live, "step": _step(r.get("id"), rows) if live else "", "run_id": r.get("id"), "href": f"/runs/{r.get('id')}",
            "result": _line(r.get("summary"), 200) if r.get("status") == "completed" else "", "started_at": r.get("started_at"),
            "ended_at": None if live else r.get("ended_at")}


async def _snapshot(request: Request) -> dict[str, Any]:
    """`flow.snapshot` (gọn, luồng đọc); daemon cũ chưa có → `tui.snapshot` (cùng các khoá flow dùng)."""
    from .app import rpc

    try:
        return await rpc(request, "flow.snapshot") or {}
    except RpcError as e:
        if e.code != METHOD_NOT_FOUND:
            raise
        return await rpc(request, "tui.snapshot") or {}


async def tasks_many(request: Request, ids: list[str]) -> dict[str, dict[str, Any]]:
    """`task.get_many` (lô ≤ `MANY_CHUNK` id mỗi lời gọi — trần của daemon; nhiều lô chạy đồng thời); daemon cũ → `task.get` từng id.
    Id không có → bỏ."""
    from .app import gather_ordered, rpc

    ids = list(dict.fromkeys(i for i in ids if i))
    if not ids:
        return {}
    try:
        out: dict[str, dict[str, Any]] = {}
        for part in await gather_ordered(*(rpc(request, "task.get_many", {"ids": ids[i:i + MANY_CHUNK]})
                                           for i in range(0, len(ids), MANY_CHUNK))):
            out.update(part or {})
        return out
    except RpcError as e:
        if e.code != METHOD_NOT_FOUND:
            raise

    async def _one(tid: str) -> tuple[str, dict[str, Any] | None]:
        try:
            return tid, await rpc(request, "task.get", {"id": tid})
        except RpcError:
            return tid, None

    return {k: v for k, v in await gather_ordered(*(_one(t) for t in ids)) if v}


async def _conv_work(request: Request, conv: str | None) -> dict[str, Any] | None:
    from .app import rpc

    if not conv:
        return None
    try:
        return await rpc(request, "manager.conv_work", {"conversation_id": conv}) or None
    except RpcError:  # hội thoại không có / daemon cũ → không có dải
        return None


async def flow_data(request: Request, work: list[str], conv: str | None = None) -> dict[str, Any]:
    from .app import gather_ordered, questions, rpc

    async def _mgr() -> str | None:
        try:
            return (await rpc(request, "manager.get") or {}).get("agent_id")
        except RpcError:
            return None

    async def _waits() -> dict[str, str]:
        # lý do run còn chờ (RAM): model local bận/down, `budget_wait` (đã duyệt, chờ ngân sách — plan-reply-ux D7) — như trang /runs
        try:
            return (await rpc(request, "provider.waits") or {}).get("queue_wait") or {}
        except RpcError:
            return {}

    async def _run(rid: str) -> tuple[str, dict[str, Any] | None]:
        try:
            return rid, await rpc(request, "run.get", {"id": rid}) or {}
        except RpcError:
            return rid, None

    tids = [w for w in work if w.startswith("t_")]
    rids = [w for w in work if w.startswith("r_")]
    snap, qs, mid, waits, tasks, cw, *runs = await gather_ordered(_snapshot(request), questions(request, "pending"), _mgr(), _waits(),
                                                                  tasks_many(request, tids), _conv_work(request, conv), *(_run(r) for r in rids))
    rows, aps = snap.get("agents") or [], snap.get("approvals") or []
    idx = {**P.need_index(aps, qs), "wait_run": waits}
    run_rows = {k: v for k, v in runs if v is not None}
    # tiêu đề task của thẻ run (MỘT lô)
    extra = [r["task_id"] for r in run_rows.values() if r.get("task_id") and r["task_id"] not in tasks]
    titles_src = {**tasks, **(await tasks_many(request, extra) if extra else {})}
    titles = {k: str(v.get("title") or "") for k, v in titles_src.items()}
    got: dict[str, dict[str, Any]] = {t: work_task(tasks[t], idx, rows) for t in tids if t in tasks}
    for k, r in run_rows.items():
        got[k] = work_run(r, idx, rows, titles)
    h = snap.get("hub") or {}
    out: dict[str, Any] = {"need": need_json(aps, qs), "team": team_json(rows, idx, mid), "recent": recent_json(rows, idx, mid),
                           "idle": sum(1 for r in rows if P.agent_state(r, idx) == "idle"),
                           "running": int(h.get("running") or 0), "queued": int(h.get("queued") or 0), "cost_today": P.fmt_cost(h.get("cost_today_usd") or 0),
                           "work": {w: got[w] for w in work if w in got}}
    if cw is not None:
        items = [it for it in cw.get("items") or [] if isinstance(it, dict)]
        for it in items:
            it["step"] = _step(it.get("run_id"), rows) if it.get("live") else ""
        out["conv_work"], out["conv_counts"] = items, cw.get("counts") or {}
    if conv:
        # cả run ĐỨNG SAU thẻ/mục task (`run_id`): run đó chờ duyệt / chạy lại → khung `work` đổi thẻ ngay, không đợi poll
        cards = [*got.values(), *(out.get("conv_work") or [])]
        _note_work(request, conv, [*work, *(it.get("id") for it in out.get("conv_work") or []), *(w.get("run_id") for w in cards),
                                   *(sub.get("id") for w in got.values() for sub in w.get("subs") or [])])
    return out


def _note_work(request: Request, conv: str, ids: list[Any]) -> None:
    """Id đang hiện trong hội thoại → `Feed.work_ids` (khung SSE `work`, C4). Feed chưa bật (chưa ai mở luồng) thì vẫn ghi — rẻ."""
    from .manager_feed import feed_of

    try:
        feed_of(request).conv.note_work([i for i in ids if isinstance(i, str)], conv)
    except Exception:  # best-effort: không có Feed (test thuần) — thẻ vẫn cập nhật bằng poll
        pass


def work_ids(raw: str | None) -> list[str]:
    out: list[str] = []
    for x in str(raw or "").split(","):
        x = x.strip()
        if _WORK_ID.match(x) and x not in out:
            out.append(x)
    return out[:WORK_MAX]


def conv_id(raw: str | None) -> str | None:
    s = str(raw or "").strip()
    return s if _CONV_ID.match(s) else None


async def api_flow(request: Request) -> Response:
    """`GET /api/manager/flow?work=t_…,r_…&conv=mc_…` → `{need, team, recent, idle, running, queued, cost_today, work, conv_work?, conv_counts?}`
    (no-store; hết phiên → 401 JSON)."""
    try:
        data = await flow_data(request, work_ids(request.query_params.get("work")), conv_id(request.query_params.get("conv")))
    except (RpcError, DaemonUnavailable, OSError) as e:
        return JSONResponse({"error": str(e)}, status_code=503, headers={"Cache-Control": "no-store"})
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


def routes() -> list[Any]:
    from starlette.routing import Route

    return [Route("/api/manager/flow", api_flow)]
