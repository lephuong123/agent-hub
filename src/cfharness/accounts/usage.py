"""Số liệu sử dụng theo tài khoản AI cho trang Cài đặt → Tài khoản AI (plan-parallel-perf-mcp-accounts §D.4, PR-D3). CHỈ ĐỌC DB.

Nguồn: `runs.account_key` (`<kind>:<id>`, migration v44) — run model local (Ollama) không có tài khoản: khoá giả `ollama` = mọi run
`provider='ollama'`; event `ratelimit.gate` (dispatcher: `open=false` đóng cổng tới `until`, `open=true` mở lại; `payload.account` =
khoá cổng `runtime.accounts.gate_key(account_key)`); `hub_state.rate_limit_gates` / `rate_limit_by_account` (cổng + cửa sổ hạn mức).

RPC (accounts/rpc.py; HUMAN_ONLY vì lộ id/chi phí theo agent; ∈ `daemon.OFFLOAD_READS` → chạy trên luồng đọc của Store, không chặn loop):
- `account.usage {account_key, days?: 1..90 = 30}` → `usage()`
- `account.summary {}` → `summary()` (thẻ gọn: chi phí/run hôm nay theo khoá, cổng đang đóng, cửa sổ hạn mức theo khoá cổng)

Hàm nhận kết nối SQLite (trên luồng đọc: kết nối chỉ đọc) — không đụng trạng thái RAM của daemon.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from ..errors import HubError
from ..runtime.accounts import gate_key

OLLAMA_KEY = "ollama"
KEY_RE = re.compile(r"^[a-z][a-z0-9]{0,15}:[A-Za-z0-9_\-]{1,40}$")
DAYS_MAX = 90
TOP_AGENTS = 5
GATES_KEY = "rate_limit_gates"
RL_BY_ACCOUNT_KEY = "rate_limit_by_account"


def check_key(key: Any) -> str:
    k = str(key or "")
    if k != OLLAMA_KEY and not KEY_RE.match(k):
        raise HubError("account_key phải dạng <loại>:<id> (vd claude:a_1234abcd, codex:a_1234abcd) hoặc 'ollama'", code=-32602)
    return k


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse(v: Any) -> datetime | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _midnight(now: datetime) -> datetime:
    """0 giờ hôm nay theo giờ máy (cùng mốc "hôm nay" với `account.list.cost_today_usd`)."""
    return now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)


def _where(key: str) -> tuple[str, tuple[Any, ...]]:
    if key == OLLAMA_KEY:
        return "provider = 'ollama'", ()
    return "account_key = ?", (key,)


def _state(conn: sqlite3.Connection, name: str) -> dict[str, Any]:
    try:
        r = conn.execute("SELECT value FROM hub_state WHERE key=?", (name,)).fetchone()
    except sqlite3.Error:
        return {}
    try:
        v = json.loads(r[0]) if r else {}
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def closed_spans(events: list[tuple[datetime, bool, datetime | None]], start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Quãng cổng đóng từ chuỗi event `(ts, open, until)` đã sắp theo ts: đóng tại `ts` tới `until` (lần đóng chồng lên → gộp, kéo dài),
    event mở cắt quãng đang đóng. Quãng cắt theo [start, end] (end = bây giờ: quãng còn đóng chỉ tính tới hiện tại). THUẦN."""
    spans: list[tuple[datetime, datetime]] = []
    cur: list[datetime] | None = None
    for ts, is_open, until in events:
        if is_open:
            if cur is not None:
                spans.append((cur[0], min(cur[1], ts)))
                cur = None
            continue
        u = until or ts
        if cur is not None and ts <= cur[1]:
            cur[1] = max(cur[1], u)
        else:
            if cur is not None:
                spans.append((cur[0], cur[1]))
            cur = [ts, u]
    if cur is not None:
        spans.append((cur[0], cur[1]))
    out = []
    for a, b in spans:
        a, b = max(a, start), min(b, end)
        if b > a:
            out.append((a, b))
    return out


def _gate_events(conn: sqlite3.Connection, gkey: str, since: datetime) -> list[tuple[datetime, bool, datetime | None]]:
    # index events(type, ts) (migration v5); lọc khoá trong Python — payload là JSON, số event cổng nhỏ
    rows = conn.execute("SELECT ts, payload FROM events WHERE type = 'ratelimit.gate' AND ts >= ? ORDER BY ts", (_iso(since),)).fetchall()
    out = []
    for ts, payload in rows:
        try:
            p = json.loads(payload)
        except (TypeError, ValueError):
            continue
        if not isinstance(p, dict) or str(p.get("account") or "") != gkey:
            continue
        t = _parse(ts)
        if t is not None:
            out.append((t, bool(p.get("open")), _parse(p.get("until"))))
    return out


def usage(conn: sqlite3.Connection, account_key: Any, days: Any = 30, *, now: datetime | None = None) -> dict[str, Any]:
    """Sử dụng của MỘT tài khoản: tổng hôm nay / 7 / 30 ngày (run, token vào-ra, chi phí), cột theo ngày cho `days` ngày gần nhất, lần
    chạm hạn mức (event đóng cổng + run kết thúc `rate_limited`) + thời gian cổng đóng, top agent (theo chi phí rồi số run)."""
    key = check_key(account_key)
    try:
        n = int(days)
    except (TypeError, ValueError):
        raise HubError("days phải là số nguyên 1..90", code=-32602) from None
    if not 1 <= n <= DAYS_MAX:
        raise HubError("days phải là số nguyên 1..90", code=-32602)
    now = now or datetime.now(timezone.utc)
    today = _midnight(now)
    span = max(n, 30)
    since = today - timedelta(days=span - 1)
    where, args = _where(key)
    daily: dict[str, dict[str, Any]] = {}
    for d, runs, cost, tin, tout, rl in conn.execute(
            f"SELECT date(ended_at, 'localtime') AS d, COUNT(*), COALESCE(SUM(cost_usd), 0), "
            "COALESCE(SUM(json_extract(usage, '$.input_tokens')), 0), COALESCE(SUM(json_extract(usage, '$.output_tokens')), 0), "
            f"SUM(CASE WHEN outcome = 'rate_limited' THEN 1 ELSE 0 END) FROM runs WHERE {where} AND ended_at >= ? GROUP BY d",
            (*args, _iso(since))):
        if d:
            daily[str(d)] = {"runs": int(runs), "cost_usd": round(float(cost or 0), 6), "input_tokens": int(tin or 0),
                             "output_tokens": int(tout or 0), "rate_limited_runs": int(rl or 0)}

    def _total(k: int) -> dict[str, Any]:
        keys = {(today - timedelta(days=i)).date().isoformat() for i in range(k)}
        rows = [v for d, v in daily.items() if d in keys]
        return {"runs": sum(r["runs"] for r in rows), "cost_usd": round(sum(r["cost_usd"] for r in rows), 6),
                "input_tokens": sum(r["input_tokens"] for r in rows), "output_tokens": sum(r["output_tokens"] for r in rows)}

    zero = {"runs": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "rate_limited_runs": 0}
    chart = [{"date": (today - timedelta(days=i)).date().isoformat(), **daily.get((today - timedelta(days=i)).date().isoformat(), zero)}
             for i in range(n - 1, -1, -1)]
    win_start = today - timedelta(days=n - 1)
    agents = [{"agent_id": str(a), "runs": int(r), "cost_usd": round(float(c or 0), 6), "tokens": int(t or 0)} for a, r, c, t in conn.execute(
        f"SELECT agent_id, COUNT(*), COALESCE(SUM(cost_usd), 0), COALESCE(SUM(COALESCE(json_extract(usage, '$.input_tokens'), 0) + "
        f"COALESCE(json_extract(usage, '$.output_tokens'), 0)), 0) FROM runs WHERE {where} AND ended_at >= ? GROUP BY agent_id "
        "ORDER BY 3 DESC, 2 DESC, agent_id LIMIT ?", (*args, _iso(win_start), TOP_AGENTS))]
    rate: dict[str, Any] = {"hits": 0, "closed_s": 0, "rate_limited_runs": sum(c["rate_limited_runs"] for c in chart), "open_until": None}
    gk = gate_key(key) if key != OLLAMA_KEY else None
    if gk:
        evs = _gate_events(conn, gk, win_start - timedelta(days=8))  # cổng đóng trước cửa sổ vẫn có thể kéo dài vào trong (trần 8 ngày)
        rate["hits"] = sum(1 for ts, op, _ in evs if not op and ts >= win_start)
        rate["closed_s"] = int(sum((b - a).total_seconds() for a, b in closed_spans(evs, win_start, now)))
        g = _state(conn, GATES_KEY).get(gk)
        until = _parse(g.get("until")) if isinstance(g, dict) else None
        if until is not None and until > now:
            rate["open_until"] = _iso(until)
    totals = {"today": _total(1), "d7": _total(7), "d30": _total(30)}
    return {"account_key": key, "days": n, "totals": totals, "daily": chart, "top_agents": agents, "rate": rate,
            # chi phí 0 mà có run = gói thuê bao (Claude Max/Pro, ChatGPT/Grok) hoặc model local — trang hiện chữ thay vì "0 USD"
            "subscription": key != OLLAMA_KEY and totals["d30"]["runs"] > 0 and totals["d30"]["cost_usd"] == 0, "local": key == OLLAMA_KEY}


def _windows(st: dict[str, Any]) -> list[dict[str, Any]]:
    """Cửa sổ hạn mức từ trạng thái `rate_limit_by_account` (dispatcher): `windows` (5 giờ / 7 ngày — Claude `unifiedWindows`) hoặc chỉ
    `utilization` + `type` của event gần nhất (bản cũ)."""
    out = []
    w = st.get("windows")
    if isinstance(w, dict):
        for name, v in w.items():
            if isinstance(v, dict) and isinstance(v.get("utilization"), (int, float)):
                out.append({"type": str(name)[:40], "utilization": float(v["utilization"]), "resets_at": v.get("resets_at")})
    if not out and isinstance(st.get("utilization"), (int, float)) and st.get("type"):
        out.append({"type": str(st["type"])[:40], "utilization": float(st["utilization"]), "resets_at": st.get("resets_at")})
    return out


def summary(conn: sqlite3.Connection, *, now: datetime | None = None) -> dict[str, Any]:
    """Thẻ gọn của lưới tài khoản: `{by_key: {<account_key>: {runs_today, cost_today_usd}}, gates: {<gate_key>: {until, set_at}} (chỉ cổng
    còn đóng), windows: {<gate_key>: [{type, utilization, resets_at}]}}`. Khoá `ollama` = run model local."""
    now = now or datetime.now(timezone.utc)
    since = _iso(_midnight(now))
    by_key: dict[str, dict[str, Any]] = {}
    for k, runs, cost in conn.execute(
            "SELECT CASE WHEN provider = 'ollama' THEN 'ollama' ELSE account_key END AS k, COUNT(*), COALESCE(SUM(cost_usd), 0) FROM runs "
            "WHERE ended_at >= ? GROUP BY k", (since,)):
        if k:
            by_key[str(k)] = {"runs_today": int(runs), "cost_today_usd": round(float(cost or 0), 6)}
    gates = {}
    for k, g in _state(conn, GATES_KEY).items():
        until = _parse(g.get("until")) if isinstance(g, dict) else None
        if until is not None and until > now:
            gates[str(k)] = {"until": g.get("until"), "set_at": g.get("set_at")}
    windows = {str(k): w for k, st in _state(conn, RL_BY_ACCOUNT_KEY).items() if isinstance(st, dict) and (w := _windows(st))}
    return {"by_key": by_key, "gates": gates, "windows": windows}
