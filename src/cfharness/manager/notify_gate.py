"""Cổng mã của `notify_owner` (A4 plan-reply-ux): một việc = một tin kết quả; tiến độ không thành tin.

Prompt chỉ NÓI; cổng này BẮT BUỘC (`ManagerOps.op_notify_owner` gọi `check` trước khi ghi tin). Năm luật, theo thứ tự:

1. `use_final_reply`        — lượt CHAT/lịch (không phải nhịp) gửi vào CHÍNH hội thoại đang chạy: trả lời cuối của lượt đã là tin.
2. `already_reported`       — hub đã gửi thẻ kết quả của `task_id` trong `manager.report.dedup_window_s` (mặc định 1.800 s): chỉ nhận tin
                              bắt đầu bằng "Đính chính" / "Correction" và ≤ `CORRECTION_MAX` ký tự.
3. `one_per_task`           — ≤ 1 notify cho mỗi `task_id` trong một run.
4. `progress_not_a_message` — tin không gắn việc ĐÃ KẾT THÚC (task `done|archived`, hoặc run `run_id` đã kết thúc THUỘC đúng task /
                              hội thoại đang báo — F2) và không phải `kind=need_human` → tường thuật tiến độ ("đã giao…", "đang làm…")
                              — hiển thị bằng thẻ việc, không thành tin.
5. (không từ chối) > `manager.report.notify_max_chars` (800) → hub tự rút thành đoạn đầu + tài liệu `reports/` (`stored_as_document`).

Kiểm trùng → ghi tin chạy dưới `lock_for(svc, hội thoại)` và kiểm lại sau mỗi `await` (F2: hai notify cùng lúc cho một việc).

Bị từ chối → `HubError(data={"reason": "notify_rejected", "code": <luật>})` (lỗi tool cho điều phối viên — thông điệp tiếng Anh, prompt
gửi agent) + audit `manager.notify_rejected{reason}` (chỉ metadata: mã luật, task, hội thoại, độ dài — không chữ) để đo.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from datetime import timedelta
from typing import Any, AsyncIterator

from ..events import iso, utcnow

REASONS = ("use_final_reply", "already_reported", "one_per_task", "progress_not_a_message")
CORRECTION_MAX = 300
CORRECTION_RE = re.compile(r"^[\s*_>]*(?:đính\s+chính|correction)\b", re.I | re.U)
FINISHED_TASK = frozenset({"done", "archived"})
LIVE_RUN = frozenset({"queued", "running", "waiting_human"})

MESSAGES = {
    "use_final_reply": ("notify_owner rejected (use_final_reply): this is a conversation turn and your final reply IS the message to "
                        "the owner. Put the outcome in your final reply instead; send nothing now."),
    "already_reported": ("notify_owner rejected (already_reported): cfharness already posted the result card for this task to the "
                         "owner. Send nothing. Only if that card is factually wrong, send ONE message starting 'Đính chính:' of at most "
                         f"{CORRECTION_MAX} characters (2 sentences)."),
    "one_per_task": ("notify_owner rejected (one_per_task): you already sent a message about this task in this turn. One message per "
                     "task — send nothing more about it."),
    "progress_not_a_message": ("notify_owner rejected (progress_not_a_message): progress ('assigned', 'working on it', 'no action "
                               "needed') is not a message — the owner sees live status on the work cards. Message the owner only "
                               "about a FINISHED task (pass its task_id), or with kind=need_human when the owner must act and no "
                               "ask_owner_permission kind fits."),
}


def is_correction(text: str) -> bool:
    return bool(CORRECTION_RE.match(text or "")) and len((text or "").strip()) <= CORRECTION_MAX


def auto_reported_recently(conn: Any, task_id: str, window_s: float) -> bool:
    """Hub đã gửi thẻ kết quả (audit `manager.notify` actor `hub`, `data.task_id`) của task trong `window_s` giây gần đây."""
    if window_s <= 0:
        return False
    since = iso(utcnow() - timedelta(seconds=float(window_s)))
    r = conn.execute("SELECT 1 FROM audit_log WHERE kind='manager.notify' AND ts>=? AND actor='hub' "
                     "AND json_extract(data, '$.task_id')=? LIMIT 1", (since, str(task_id))).fetchone()
    return r is not None


def notified_in_run(conn: Any, run_id: str, task_id: str) -> bool:
    r = conn.execute("SELECT 1 FROM audit_log WHERE run_id=? AND kind='manager.notify' AND json_extract(data, '$.task_id')=? LIMIT 1",
                     (str(run_id), str(task_id))).fetchone()
    return r is not None


def _finished_task(hub: Any, task_id: Any) -> bool:
    if not task_id:
        return False
    t = hub.tasks.maybe(str(task_id))
    return bool(t) and str(t.get("status")) in FINISHED_TASK


def _finished_run(ops: Any, run_id: Any, task_id: str | None, cid: str | None) -> bool:
    """Run `run_id` đã kết thúc, không phải run điều phối viên, VÀ thuộc việc đang báo: cùng `task_id`, hoặc hội thoại gốc của run
    (run do điều phối viên giao / task của run) là chính hội thoại nhận tin `cid`. Run lạ đã xong không mở đường cho tin tiến độ."""
    if not run_id or str(run_id) == ops.run["id"]:
        return False
    r = ops.hub.store.get_run(str(run_id))
    if not r or r.get("kind") == "manager" or str(r.get("status")) in LIVE_RUN:
        return False
    if task_id and r.get("task_id") == task_id:
        return True
    return bool(cid) and ops.svc.origin_conversation(task_id=r.get("task_id"), run_id=r["id"]) == cid


def check(ops: Any, a: dict[str, Any], text: str, cid: str | None) -> str | None:
    """Mã luật bị vi phạm (∈ `REASONS`) hoặc None = cho gửi. `ops` = `ManagerOps` của run đang gọi."""
    run = ops.run
    opts = run.get("run_opts") or {}
    kind = str(a.get("kind") or "info")
    task_id = str(a.get("task_id") or "") or None
    if cid and opts.get("manager_kind", "chat") != "tick" and cid == opts.get("manager_conversation"):
        return "use_final_reply"
    conn = ops.hub.store.conn
    if task_id:
        window = ops.svc.report_cfg("dedup_window_s", 1800)
        if auto_reported_recently(conn, task_id, window) and not is_correction(text):
            return "already_reported"
        if notified_in_run(conn, run["id"], task_id):
            return "one_per_task"
    if kind != "need_human" and not _finished_task(ops.hub, task_id) and not _finished_run(ops, a.get("run_id"), task_id, cid):
        return "progress_not_a_message"
    return None


@contextlib.asynccontextmanager
async def lock_for(svc: Any, key: str) -> AsyncIterator[None]:
    """Khoá theo hội thoại (asyncio, trên event loop của daemon) quanh "kiểm trùng → ghi tin". Tự dọn khi không còn ai chờ."""
    locks: dict[str, list[Any]] = svc.__dict__.setdefault("_notify_locks", {})
    ent = locks.get(key)
    if ent is None:
        ent = locks[key] = [asyncio.Lock(), 0]
    ent[1] += 1
    try:
        async with ent[0]:
            yield
    finally:
        ent[1] -= 1
        if ent[1] <= 0 and locks.get(key) is ent:
            del locks[key]


def audit_rejection(ops: Any, reason: str, a: dict[str, Any], text: str, cid: str | None) -> None:
    ops.hub.audit.record("manager.notify_rejected", ops.mid, ops.run["id"],
                         {"reason": reason, "task_id": a.get("task_id"), "kind": str(a.get("kind") or "info"), "conversation_id": cid,
                          "chars": len(text)},
                         actor=ops.actor, channel="manager", target=cid, summary=f"manager.notify_rejected: {reason}",
                         error_code=reason)  # KHÔNG outcome=denied: quy tắc hiển thị, không phải từ chối an ninh (audit_watch denied_burst)


def rejected_counts(conn: Any, since: str, *, agent_id: str | None = None, conversation_id: str | None = None) -> dict[str, int]:
    """Đếm lần bị từ chối theo luật từ `since` (đo hành vi — `cfharness eval style`), cùng bộ lọc agent / hội thoại (tiền tố id)
    với phần còn lại của `notify_stats`."""
    out: dict[str, int] = {}
    q = "SELECT data FROM audit_log WHERE kind='manager.notify_rejected' AND ts>=?"
    args: list[Any] = [since]
    if agent_id:
        q += " AND agent_id=?"
        args.append(agent_id)
    for (data,) in conn.execute(q, args):
        try:
            d = json.loads(data or "{}")
            r = str(d.get("reason") or "?")
            conv = str(d.get("conversation_id") or "")
        except (ValueError, TypeError, AttributeError):
            r, conv = "?", ""
        if conversation_id and not conv.startswith(conversation_id):
            continue
        out[r] = out.get(r, 0) + 1
    return out
