"""Báo cáo insights (FR-OB-06) và chi phí theo agent/team/ngày/tài khoản/runtime (FR-OB-02/03; tài khoản = `runs.account_key`, v43). Chỉ đọc DB, không gọi LLM.

`report(since)`: số run theo outcome, top tool, top lỗi, chi phí (tổng/agent/team/ngày), tỷ lệ cache
`cache_read / (input + cache_read + cache_creation)`, số signal theo loại, proposal/rollback (bảng của M4 — `null` khi
chưa có), task theo trạng thái, `waits` (đo thời gian chờ 2026-12: thời gian task không chạy theo lý do từ `task_waits`, chờ khoá
thư mục từ `workspace.lock_acquired.wait_s`, thời gian guard/chờ duyệt theo tool từ `tool.complete.guard_ms|approval_wait_ms`).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from .errors import HubError


def parse_since(since: str | None, default_days: int = 7) -> datetime:
    """`7d`, `24h`, `30m`, ngày ISO `2026-10-01`, hoặc None (= `default_days` ngày)."""
    now = datetime.now(timezone.utc)
    if not since:
        return now - timedelta(days=default_days)
    m = re.fullmatch(r"\s*(\d+)\s*([dhm])\s*", since)
    if m:
        n, u = int(m.group(1)), m.group(2)
        return now - {"d": timedelta(days=n), "h": timedelta(hours=n), "m": timedelta(minutes=n)}[u]
    try:
        dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
    except ValueError:
        raise HubError(f"--since không hợp lệ: {since} (vd 7d, 24h, 2026-10-01)") from None
    return dt if dt.tzinfo else dt.astimezone()


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _table_exists(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


# plan-local-models PR6 (§4.5): nhóm theo provider — "cloud_fallback" = run cloud do fallback từ model local (`run_opts.fallback_from`)
PROVIDER_KEY = ("CASE WHEN provider = 'ollama' THEN 'ollama' WHEN json_extract(run_opts, '$.fallback_from') IS NOT NULL THEN 'cloud_fallback' "
                "ELSE 'cloud' END")


def cost_breakdown(conn, since: datetime, by: str = "agent") -> list[dict[str, Any]]:
    col = {"agent": "agent_id", "team": "COALESCE(team_id, '(adhoc)')", "day": "substr(ended_at, 1, 10)", "kind": "kind", "model": "COALESCE(model, '-')",
           "provider": PROVIDER_KEY, "account": "COALESCE(account_key, '-')", "runtime": "COALESCE(runtime, '-')"}.get(by)
    if col is None:
        raise HubError("--by phải là agent|team|day|kind|model|provider|account|runtime")
    if by == "provider":  # token vào/ra theo provider (run local tốn 0 USD — token mới là thước đo "hạn mức đã đỡ")
        rows = conn.execute(
            f"SELECT {col} AS k, COUNT(*), COALESCE(SUM(cost_usd),0), COALESCE(SUM(json_extract(usage, '$.input_tokens')),0), "
            "COALESCE(SUM(json_extract(usage, '$.output_tokens')),0) FROM runs WHERE ended_at >= ? GROUP BY k ORDER BY 2 DESC", (_iso(since),)
        ).fetchall()
        return [{by: r[0], "runs": r[1], "cost_usd": round(float(r[2]), 8), "input_tokens": int(r[3] or 0), "output_tokens": int(r[4] or 0)}
                for r in rows]
    rows = conn.execute(
        f"SELECT {col} AS k, COUNT(*), COALESCE(SUM(cost_usd),0) FROM runs WHERE ended_at >= ? GROUP BY k ORDER BY 3 DESC", (_iso(since),)
    ).fetchall()
    return [{by: r[0], "runs": r[1], "cost_usd": round(float(r[2]), 8)} for r in rows]


def provider_report(conn, since: datetime) -> dict[str, Any]:
    """§4.5 tối thiểu: run/chi phí/token theo provider + số fallback theo `fail_code` (run cloud mới tạo từ run local hỏng) + kết quả run
    theo provider (để so tỉ lệ lỗi local vs cloud)."""
    s = _iso(since)
    fb = {str(r[0]): int(r[1]) for r in conn.execute(
        "SELECT COALESCE(json_extract(run_opts, '$.fallback_code'), '?'), COUNT(*) FROM runs "
        "WHERE json_extract(run_opts, '$.fallback_from') IS NOT NULL AND queued_at >= ? GROUP BY 1 ORDER BY 2 DESC", (s,))}
    outcomes: dict[str, dict[str, int]] = {}
    for p, o, n in conn.execute(f"SELECT {PROVIDER_KEY}, COALESCE(outcome, status), COUNT(*) FROM runs WHERE queued_at >= ? GROUP BY 1, 2", (s,)):
        outcomes.setdefault(str(p), {})[str(o)] = int(n)
    fail_codes = {str(r[0]): int(r[1]) for r in conn.execute(
        "SELECT fail_code, COUNT(*) FROM runs WHERE provider='ollama' AND fail_code IS NOT NULL AND queued_at >= ? GROUP BY 1", (s,))} \
        if "fail_code" in {c[1] for c in conn.execute("PRAGMA table_info(runs)")} else {}
    return {"by_provider": cost_breakdown(conn, since, "provider"), "fallbacks": {"total": sum(fb.values()), "by_code": fb},
            "outcomes": outcomes, "ollama_fail_codes": fail_codes}


def outcome_counts(conn, since: datetime) -> dict[str, int]:
    """Số run đã KẾT THÚC từ `since` theo outcome (tổng quan máy — admin_overview.py)."""
    return {str(r[0]): int(r[1]) for r in conn.execute(
        "SELECT COALESCE(outcome, status), COUNT(*) FROM runs WHERE ended_at >= ? GROUP BY 1", (_iso(since),))}


def _pct(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    v = sorted(vals)
    return v[min(len(v) - 1, int(round(q * (len(v) - 1))))]


def _wait_key(reason: str) -> str:
    """`blocked:<thông điệp>` (dispatcher) → `blocked` — gom theo LÝ DO, không theo chữ tự do."""
    return reason.split(":", 1)[0] if reason.startswith("blocked:") else reason


def task_wait_breakdown(conn, since: datetime, until: datetime | None = None) -> dict[str, Any]:
    """Thời gian task không chạy theo lý do (bảng `task_waits`, v43): mỗi quãng chờ cắt theo cửa sổ [since, until]; quãng còn mở tính tới
    `until`. Trả `{by_reason: [{reason, seconds, spans, open}], total_s}` (None khi DB chưa có bảng)."""
    if not _table_exists(conn, "task_waits"):
        return {"by_reason": [], "total_s": 0.0, "available": False}
    until = until or datetime.now(timezone.utc)
    s, u = _iso(since), _iso(until)
    agg: dict[str, dict[str, Any]] = {}
    for reason, started, ended in conn.execute(
            "SELECT reason, started_at, ended_at FROM task_waits WHERE started_at <= ? AND (ended_at IS NULL OR ended_at >= ?)", (u, s)):
        try:
            a = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
            b = datetime.fromisoformat(str(ended).replace("Z", "+00:00")) if ended else until
        except ValueError:
            continue
        secs = max(0.0, (min(b, until) - max(a, since)).total_seconds())
        k = _wait_key(str(reason))
        e = agg.setdefault(k, {"reason": k, "seconds": 0.0, "spans": 0, "open": 0})
        e["seconds"] += secs
        e["spans"] += 1
        e["open"] += 0 if ended else 1
    rows = sorted(agg.values(), key=lambda e: -e["seconds"])
    for e in rows:
        e["seconds"] = round(e["seconds"], 1)
    return {"by_reason": rows, "total_s": round(sum(e["seconds"] for e in rows), 1), "available": True}


def lock_wait_stats(conn, since: datetime) -> dict[str, Any]:
    """Chờ khoá thư mục của run (event `workspace.lock_acquired.wait_s` — 0 = lấy được ngay; event cũ không có `wait_s` bị bỏ)."""
    vals: list[float] = []
    for (p,) in conn.execute("SELECT payload FROM events WHERE +type='workspace.lock_acquired' AND ts >= ?", (_iso(since),)):
        try:
            w = json.loads(p).get("wait_s")
        except (ValueError, AttributeError):
            continue
        if isinstance(w, (int, float)):
            vals.append(float(w))
    waited = [v for v in vals if v > 0]
    return {"acquired": len(vals), "waited": len(waited), "total_s": round(sum(waited), 1),
            "p50_s": _pct(waited, 0.5), "p90_s": _pct(waited, 0.9), "max_s": max(waited) if waited else None}


def report(conn, since: datetime, *, top: int = 10) -> dict[str, Any]:
    s = _iso(since)
    out: dict[str, Any] = {"since": s, "until": _iso(datetime.now(timezone.utc))}
    out["runs_by_outcome"] = {r[0] or "(running)": r[1] for r in conn.execute("SELECT COALESCE(outcome, status), COUNT(*) FROM runs WHERE queued_at >= ? GROUP BY 1 ORDER BY 2 DESC", (s,))}
    out["runs_total"] = sum(out["runs_by_outcome"].values())
    out["runs_by_kind"] = {r[0]: r[1] for r in conn.execute("SELECT kind, COUNT(*) FROM runs WHERE queued_at >= ? GROUP BY 1", (s,))}
    tools: Counter[str] = Counter()
    tool_err: Counter[str] = Counter()
    for (p,) in conn.execute("SELECT payload FROM events WHERE type='tool.start' AND ts >= ?", (s,)):
        try:
            tools[json.loads(p).get("name") or "?"] += 1
        except ValueError:
            pass
    gtimes: dict[str, dict[str, list[float]]] = {}
    for (p,) in conn.execute("SELECT payload FROM events WHERE type='tool.complete' AND ts >= ?", (s,)):
        try:
            d = json.loads(p)
        except ValueError:
            continue
        if d.get("is_error"):
            tool_err[d.get("name") or "?"] += 1
        if isinstance(d.get("guard_ms"), (int, float)):  # đo thời gian chờ 2026-12: chỉ event có guard_ms (bản cũ không có)
            g = gtimes.setdefault(str(d.get("name") or "?"), {"guard": [], "approval": [], "total": []})
            g["guard"].append(float(d["guard_ms"]))
            if isinstance(d.get("approval_wait_ms"), (int, float)):
                g["approval"].append(float(d["approval_wait_ms"]))
            if isinstance(d.get("duration_s"), (int, float)):
                g["total"].append(float(d["duration_s"]))
    out["top_tools"] = [{"tool": k, "calls": v, "errors": tool_err.get(k, 0)} for k, v in tools.most_common(top)]
    guard_rows = []
    for name, g in sorted(gtimes.items(), key=lambda kv: -sum(kv[1]["guard"]))[:top]:
        guard_rows.append({"tool": name, "calls": len(g["guard"]), "guard_p50_ms": _pct(g["guard"], 0.5), "guard_p90_ms": _pct(g["guard"], 0.9),
                           "approvals": len(g["approval"]), "approval_wait_s": round(sum(g["approval"]) / 1000, 1),
                           "duration_p90_s": _pct(g["total"], 0.9)})
    out["waits"] = {"tasks": task_wait_breakdown(conn, since), "locks": lock_wait_stats(conn, since), "guard": guard_rows}
    errs: Counter[str] = Counter()
    for (e,) in conn.execute("SELECT error FROM runs WHERE queued_at >= ? AND error IS NOT NULL AND error != ''", (s,)):
        key = re.sub(r"\b(r|t|ap|sg)_[0-9a-f]{6,}\b", "<id>", e.splitlines()[0])[:160]
        errs[key] += 1
    out["top_errors"] = [{"error": k, "count": v} for k, v in errs.most_common(top)]
    total = conn.execute("SELECT COALESCE(SUM(cost_usd),0), COUNT(*) FROM runs WHERE ended_at >= ?", (s,)).fetchone()
    out["cost"] = {
        "total_usd": round(float(total[0]), 8),
        "by_agent": cost_breakdown(conn, since, "agent"),
        "by_team": cost_breakdown(conn, since, "team"),
        "by_day": cost_breakdown(conn, since, "day"),
    }
    out["providers"] = provider_report(conn, since)
    inp = cr = cc = 0
    for (u,) in conn.execute("SELECT usage FROM runs WHERE ended_at >= ? AND usage IS NOT NULL", (s,)):
        try:
            d = json.loads(u) or {}
        except ValueError:
            continue
        inp += int(d.get("input_tokens") or 0)
        cr += int(d.get("cache_read_input_tokens") or 0)
        cc += int(d.get("cache_creation_input_tokens") or 0)
    denom = inp + cr + cc
    out["cache"] = {"input_tokens": inp, "cache_read_tokens": cr, "cache_creation_tokens": cc, "hit_ratio": round(cr / denom, 4) if denom else None}
    out["signals"] = {r[0]: r[1] for r in conn.execute("SELECT kind, COUNT(*) FROM signals WHERE created_at >= ? AND kind != 'failure_obs' GROUP BY 1", (s,))} if _table_exists(conn, "signals") else None
    out["proposals"] = (
        {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM proposals WHERE created_at >= ? GROUP BY 1", (s,))} if _table_exists(conn, "proposals") else None
    )
    out["rollbacks"] = (
        conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE op='rollback' AND applied_at >= ?", (s,)).fetchone()[0] if _table_exists(conn, "ledger_entries") else None
    )
    out["tasks_by_status"] = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM tasks WHERE created_at >= ? GROUP BY 1", (s,))} if _table_exists(conn, "tasks") else None
    return out


def render_text(r: dict[str, Any]) -> str:
    lines = [f"Báo cáo từ {r['since']} tới {r['until']}", ""]
    lines.append(f"Run: {r['runs_total']}  " + ", ".join(f"{k}={v}" for k, v in r["runs_by_outcome"].items()))
    c = r["cost"]
    lines.append(f"Chi phí: ${c['total_usd']:.4f}")
    for k in ("by_agent", "by_team"):
        if c[k]:
            key = k.split("_")[1]
            lines.append(f"  theo {key}: " + ", ".join(f"{x[key]}=${x['cost_usd']:.4f}" for x in c[k][:8]))
    pv = r.get("providers") or {}
    if any(x.get("provider") != "cloud" for x in pv.get("by_provider") or []) or (pv.get("fallbacks") or {}).get("total"):
        lines.append("Provider: " + ", ".join(f"{x['provider']} {x['runs']} run/${x['cost_usd']:.4f}/{x.get('input_tokens', 0)}+{x.get('output_tokens', 0)} token"
                                              for x in pv.get("by_provider") or []))
        fb = pv.get("fallbacks") or {}
        if fb.get("total"):
            lines.append(f"  fallback sang cloud: {fb['total']} (" + ", ".join(f"{k} {v}" for k, v in (fb.get("by_code") or {}).items()) + ")")
    ca = r["cache"]
    lines.append(f"Cache: hit_ratio={ca['hit_ratio']} (read {ca['cache_read_tokens']}, creation {ca['cache_creation_tokens']}, input {ca['input_tokens']})")
    if r["top_tools"]:
        lines.append("Top tool: " + ", ".join(f"{t['tool']}×{t['calls']}" + (f" (lỗi {t['errors']})" if t["errors"] else "") for t in r["top_tools"]))
    if r["top_errors"]:
        lines.append("Top lỗi:")
        lines += [f"  {e['count']}× {e['error']}" for e in r["top_errors"]]
    lines.append(f"Signal: {r['signals'] or {}}   Proposal: {r['proposals'] if r['proposals'] is not None else 'n/a (M4)'}   Rollback: {r['rollbacks'] if r['rollbacks'] is not None else 'n/a (M4)'}")
    if r.get("tasks_by_status"):
        lines.append("Task: " + ", ".join(f"{k}={v}" for k, v in r["tasks_by_status"].items()))
    lines += render_waits(r.get("waits") or {})
    return "\n".join(lines)


def _dur(sec: float | None) -> str:
    if sec is None:
        return "—"
    sec = float(sec)
    if sec < 60:
        return f"{sec:.0f}s"
    if sec < 3600:
        return f"{sec / 60:.1f} phút"
    return f"{sec / 3600:.1f} giờ"


def render_waits(w: dict[str, Any]) -> list[str]:
    """Phần "thời gian chờ" của báo cáo (chữ)."""
    lines: list[str] = []
    t = w.get("tasks") or {}
    if t.get("by_reason"):
        lines.append(f"Thời gian task không chạy theo lý do (tổng {_dur(t.get('total_s'))}):")
        lines += [f"  {e['reason']}: {_dur(e['seconds'])} ({e['spans']} lần" + (f", {e['open']} đang chờ" if e.get("open") else "") + ")"
                  for e in t["by_reason"][:10]]
    lk = w.get("locks") or {}
    if lk.get("acquired"):
        lines.append(f"Khoá thư mục: {lk['acquired']} lần lấy, {lk['waited']} lần phải chờ (tổng {_dur(lk.get('total_s'))}, "
                     f"p50 {_dur(lk.get('p50_s'))}, p90 {_dur(lk.get('p90_s'))}, lâu nhất {_dur(lk.get('max_s'))})")
    g = w.get("guard") or []
    if g:
        lines.append("Guard theo tool (p50/p90 ms; chờ duyệt; p90 tổng thời gian tool):")
        lines += [f"  {x['tool']}: {x['calls']} lần, guard {x['guard_p50_ms']:.0f}/{x['guard_p90_ms']:.0f} ms"
                  + (f", chờ duyệt {x['approvals']} lần/{_dur(x['approval_wait_s'])}" if x.get("approvals") else "")
                  + (f", p90 {_dur(x['duration_p90_s'])}" if x.get("duration_p90_s") is not None else "") for x in g]
    return lines
