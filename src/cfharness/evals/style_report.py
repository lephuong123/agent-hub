"""Chấm offline phong cách câu trả lời THẬT (RPC chỉ đọc `eval.style`, CLI `cfharness eval style`). Chỉ SELECT, không ghi DB.

Nguồn:
- mặc định: tin `manager` / `notify` của điều phối viên (`manager_messages`) trong khoảng `since`; yêu cầu = tin `user` cùng run.
  Bỏ: tin lỗi do hub viết (`chatview.FAIL_PREFIX`), câu trả lời nhịp chỉ có `NO_ACTION` (tín hiệu nhịp, không gửi người).
- `run_id`: tin điều phối viên của run đó; run không phải điều phối viên → `runs.summary` với yêu cầu = `runs.prompt`.

Vai trò khi chấm: `notify` của điều phối viên (có run) → `notify`, `notify` không run (thẻ kết quả hub tự gửi) → `card` (luật `notify_budget`).
Chế độ khoảng thời gian (không `run_id`) thêm `notify_stats` (plan-reply-ux A7, đo trên TOÀN khoảng, không theo `limit`): số notify / tin
người, p50/p90/max độ dài notify theo loại kênh, số cặp "✅ rồi lỗi" (tin ✅ của một task rồi tin báo hỏng/đính chính cùng task trong
`OK_THEN_FAIL_S` giây — từ audit `manager.notify`), số lần cổng notify từ chối theo luật.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from ..errors import NotFound
from .style import RULES, StyleOptions, check_style

FAIL_PREFIX = "(Điều phối viên không trả lời được:"  # = manager.chatview.FAIL_PREFIX (không import để module này nhẹ)


OK_THEN_FAIL_S = 600
OK_ICON = "✅"
FAIL_ICONS = ("❌", "⚠️")
HEARTBEAT = "heartbeat"


def _item(src: dict[str, Any], reply: str, request: str, opts: StyleOptions) -> dict[str, Any]:
    r = check_style(reply, request, opts, role=str(src.get("role") or ""))
    return {**src, "score": r.score, "passed": r.passed, "chars": len(reply),
            "violations": [{"rule": v.rule, "detail": v.detail, "samples": v.samples} for v in r.violations],
            "checked": r.checked, "preview": " ".join(reply.split())[:120]}


def _request_for(conn, run_id: str | None) -> str:
    if not run_id:
        return ""
    row = conn.execute("SELECT text FROM manager_messages WHERE run_id=? AND role='user' ORDER BY id LIMIT 1", (run_id,)).fetchone()
    return str(row[0]) if row else ""


def _is_tick(conn, run_id: str | None) -> bool:
    return bool(run_id) and conn.execute("SELECT 1 FROM manager_messages WHERE run_id=? AND role='tick' LIMIT 1", (run_id,)).fetchone() is not None


def score_replies(store, *, run_id: str | None = None, since: str | None = None, agent_id: str | None = None,
                  conversation_id: str | None = None, limit: int = 50, options: dict[str, Any] | None = None) -> dict[str, Any]:
    from ..reports import _iso, parse_since

    conn = store.conn
    opts = StyleOptions.from_spec(options)
    items: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    if run_id:
        run = store.find_run(run_id)
        rid = run["id"] if run else run_id
        rows = conn.execute("SELECT id, conversation_id, role, text, run_id, ts FROM manager_messages WHERE run_id=? AND role IN ('manager','notify') ORDER BY id",
                            (rid,)).fetchall()
        if not rows and run is None:
            raise NotFound(f"không tìm thấy run '{run_id}'")
        if not rows and run is not None:
            reply = str(run.get("summary") or "")
            if not reply.strip():
                skipped["empty"] += 1
            else:
                items.append(_item({"source": "run", "run_id": run["id"], "agent_id": run.get("agent_id"), "kind": run.get("kind"),
                                    "ts": run.get("ended_at")}, reply, str(run.get("prompt") or ""), opts))
    else:
        where = ["m.role IN ('manager','notify')", "m.ts>=?"]
        args: list[Any] = [_iso(parse_since(since))]
        if agent_id:
            where.append("c.agent_id=?")
            args.append(agent_id)
        if conversation_id:
            where.append("m.conversation_id LIKE ?")
            args.append(conversation_id + "%")
        args.append(max(1, int(limit)))
        rows = conn.execute("SELECT m.id, m.conversation_id, m.role, m.text, m.run_id, m.ts FROM manager_messages m "
                            "JOIN manager_conversations c ON c.id=m.conversation_id WHERE " + " AND ".join(where) +
                            " ORDER BY m.id DESC LIMIT ?", args).fetchall()
    for row in rows:
        mid, cid, role, text, rid, ts = row[0], row[1], row[2], str(row[3] or ""), row[4], row[5]
        if text.startswith(FAIL_PREFIX):
            skipped["hub_failure"] += 1
            continue
        if not text.strip() or text.strip() == "(không có nội dung)":
            skipped["empty"] += 1
            continue
        tick = role == "manager" and _is_tick(conn, rid)
        if tick and text.strip() == "NO_ACTION":
            skipped["tick_no_action"] += 1
            continue
        shown = "tick" if tick else ("card" if role == "notify" and not rid else role)
        items.append(_item({"source": "manager", "message_id": mid, "conversation_id": cid, "role": shown,
                            "run_id": rid, "ts": ts}, text, "" if tick else _request_for(conn, rid), opts))
    by_rule = Counter(v["rule"] for it in items for v in it["violations"])
    n = len(items)
    stats = None if run_id else notify_stats(conn, _iso(parse_since(since)), agent_id=agent_id, conversation_id=conversation_id)
    return {
        **({"notify_stats": stats} if stats is not None else {}),
        "items": items,
        "summary": {"n": n, "passed": sum(1 for it in items if it["passed"]),
                    "avg_score": round(sum(it["score"] for it in items) / n, 4) if n else None,
                    "by_rule": {r: by_rule[r] for r in RULES if by_rule[r]}, "skipped": dict(skipped)},
        "options": {k: getattr(opts, k) for k in ("short_request_chars", "short_budget", "min_vi_ratio", "min_words", "default_lang",
                                                  "notify_budget", "card_budget")}
                   | {"skip": list(opts.skip)},
    }


def channel_kind(channel: str | None) -> str:
    """Loại kênh để gộp số đo: telegram (chat riêng) | telegram_group | slack | web | cli | khác."""
    ch = str(channel or "")
    if ch.startswith("telegram:-"):
        return "telegram_group"
    head = ch.split(":", 1)[0]
    return head if head in ("telegram", "slack", "web", "cli") else (head or "other")


def percentile(values: list[int], q: float) -> int | None:
    """Phân vị theo hạng gần nhất (q ∈ [0, 1]); rỗng → None."""
    if not values:
        return None
    import math

    xs = sorted(values)
    k = max(0, min(len(xs) - 1, math.ceil(q * len(xs)) - 1))
    return xs[k]


def _ratio(a: int, b: int) -> float | None:
    return round(a / b, 2) if b else None


def _is_fail_text(text: str) -> bool:
    from ..manager.notify_gate import CORRECTION_RE
    from ..task_report import has_fail_marker

    t = text.lstrip()
    return t.startswith(FAIL_ICONS) or bool(CORRECTION_RE.match(t)) or has_fail_marker(t)


def ok_then_fail_pairs(conn, since: str, *, agent_id: str | None = None, conversation_id: str | None = None,
                       window_s: int = OK_THEN_FAIL_S) -> int:
    """Số tin ✅ của một task mà trong `window_s` giây sau có tin báo hỏng/đính chính CÙNG task (audit `manager.notify`, cả hub lẫn
    điều phối viên). Mỗi tin ✅ đếm tối đa một lần."""
    import json
    from datetime import datetime

    by_task: dict[str, list[tuple[datetime, str]]] = {}
    for ts, data, aid in conn.execute("SELECT ts, data, agent_id FROM audit_log WHERE kind='manager.notify' AND ts>=? ORDER BY id", (since,)):
        if agent_id and aid != agent_id:
            continue
        try:
            d = json.loads(data or "{}")
        except (ValueError, TypeError):
            continue
        tid = d.get("task_id") if isinstance(d, dict) else None
        if not tid:
            continue
        if conversation_id and not str(d.get("conversation_id") or "").startswith(conversation_id):
            continue
        try:
            at = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            continue
        by_task.setdefault(str(tid), []).append((at, str(d.get("text") or "")))
    n = 0
    for msgs in by_task.values():
        for i, (at, text) in enumerate(msgs):
            if not text.lstrip().startswith(OK_ICON):
                continue
            if any(0 <= (bt - at).total_seconds() <= window_s and _is_fail_text(bt_text) for bt, bt_text in msgs[i + 1:]):
                n += 1
    return n


def notify_stats(conn, since: str, *, agent_id: str | None = None, conversation_id: str | None = None) -> dict[str, Any]:
    """Số đo A7 trên TOÀN khoảng `since` (không theo `limit`): tin người, notify, notify/tin người, p50/p90/max độ dài notify — tổng và
    theo loại kênh (bỏ hội thoại nhịp); notify của hub (thẻ, không run) tách riêng; số cặp ✅ → lỗi; số lần cổng notify từ chối."""
    from ..manager.notify_gate import rejected_counts

    where = ["m.ts>=?", "m.role IN ('user','notify')", "c.channel != ?"]
    args: list[Any] = [since, HEARTBEAT]
    if agent_id:
        where.append("c.agent_id=?")
        args.append(agent_id)
    if conversation_id:
        where.append("m.conversation_id LIKE ?")
        args.append(conversation_id + "%")
    rows = conn.execute("SELECT m.role, length(m.text), m.run_id, c.channel FROM manager_messages m JOIN manager_conversations c "
                        "ON c.id=m.conversation_id WHERE " + " AND ".join(where), args).fetchall()
    per: dict[str, dict[str, Any]] = {}
    tot = {"user": 0, "notify": 0, "hub_cards": 0, "lens": []}
    for role, ln, rid, ch in rows:
        b = per.setdefault(channel_kind(ch), {"user": 0, "notify": 0, "hub_cards": 0, "lens": []})
        for x in (b, tot):
            if role == "user":
                x["user"] += 1
            else:
                x["notify"] += 1
                x["lens"].append(int(ln or 0))
                if not rid:
                    x["hub_cards"] += 1

    def fold(x: dict[str, Any]) -> dict[str, Any]:
        lens = x.pop("lens")
        return {**x, "per_user_message": _ratio(x["notify"], x["user"]), "p50": percentile(lens, 0.5), "p90": percentile(lens, 0.9),
                "max": max(lens) if lens else None}

    return {"overall": fold(tot), "by_channel": {k: fold(v) for k, v in sorted(per.items())},
            "ok_then_fail": ok_then_fail_pairs(conn, since, agent_id=agent_id, conversation_id=conversation_id),
            "rejected": rejected_counts(conn, since, agent_id=agent_id, conversation_id=conversation_id)}
