"""Bề mặt người dùng của model local (Ollama) — plan-local-models PR6: RPC `provider.*` + CLI `cfharness provider …`.

RPC (MỌI method ∈ `auth.HUMAN_ONLY`, KHÔNG ∈ `MANAGER_ALLOWED` — điều phối viên không bao giờ bật/tắt/đổi provider):
- `provider.status` (đọc): cấu hình tóm tắt + sức khoẻ (`hub.providers`, kết quả probe gần nhất) + vấn đề chặn run + cầu dao
  (`hub.fallback.breaker`) + run đang chờ không fallback được (`providers.fallback_pending`) + hàng đợi theo lý do (`RunManager.queue_wait`)
  + "N run riêng tư đang chờ" + số fallback hôm nay theo `fail_code` + số agent dùng Ollama. Chỉ metadata (không prompt/kết quả).
- `provider.waits` (đọc, rẻ — RAM + một khoá `hub_state`): `{queue_wait: {run_id: lý do}}` cho trạng thái hiển thị của danh sách run (web); gồm cả `budget_wait` (run chờ ngân sách sau duyệt — plan-reply-ux D7) và `workspace_locked` (run xếp hàng vì khoá thư mục — đo thời gian chờ 2026-12).
- `provider.test {model?}`: probe CHỈ ĐỌC ngay (`/api/version|tags|show|ps` — không bao giờ gọi model) → `{ok, problem, health}`. Chạy cả khi
  provider chưa bật (để người kiểm trước khi bật). Bọc audit (cập nhật `hub_state providers.health`, có thể phát `provider.down|up`).
- `provider.enable` / `provider.disable` / `provider.set {key, value, confirm_lan?}`: ghi `runtime.ollama.*` / `runtime.default_provider` qua
  `config.set` (kiểm hợp lệ + toàn vẹn như cũ), bọc audit (`MUTATING_PROVIDER`). Bật `allow_lan` = NỚI (prompt đi trên LAN dạng HTTP thường)
  → bắt buộc `confirm_lan: true` (web: bước 2; CLI: `--confirm-lan`).

PR7 (provider_qualify.py, §4.6):
- `provider.qualify {model?, runs?, json_samples?, agent?, golden?}` (ghi, audit): job nền doctor → JSON → golden local vs cloud; một job một lúc.
- `provider.qualify_status` / `provider.qualify_results {limit?}` (đọc): job đang/vừa chạy + kết luận, tuyến đang tạm ngưng / 10 lần gần nhất.
- `provider.qualify_cancel` (ghi): huỷ job. `provider.route_resume {route}` (ghi): bật lại tuyến local đã bị rollback tự động tạm ngưng
  (`route` ∈ `provider_qualify.ROUTES`, hoặc `"*"` = mọi tuyến). `provider.enable` cũng bật lại MỌI tuyến đang ngưng.

CLI: `cfharness provider status|test|enable|disable|set|qualify|qualify-status|qualify-cancel|route-resume` — `provider` ∈ `HUB_HUMAN_ONLY_CLI`
(agent gõ, kể cả `status`, đều chặn).
"""

from __future__ import annotations

import argparse
import json
from typing import TYPE_CHECKING, Any

from .errors import HubError
from .providers import LOCAL_ONLY, default_provider, min_context_for, ollama_cfg

if TYPE_CHECKING:  # pragma: no cover
    from .daemon import Daemon
    from .hub import Hub

MUTATING_PROVIDER = ("provider.test", "provider.enable", "provider.disable", "provider.set",
                     # PR7 (provider_qualify.py): bắt đầu/huỷ qualify (run eval cloud tốn tiền), bật lại tuyến local đã tạm ngưng
                     "provider.qualify", "provider.qualify_cancel", "provider.route_resume")
READ_PROVIDER = ("provider.status", "provider.waits", "provider.qualify_status", "provider.qualify_results")
HUMAN_ONLY_PROVIDER = (*READ_PROVIDER, *MUTATING_PROVIDER)
# khoá `provider set` nhận (→ runtime.ollama.<khoá>; `default_provider` → runtime.default_provider). Không có `enabled` (dùng enable/disable).
SET_KEYS = ("default_provider", "base_url", "allow_lan", "require_api_key", "model", "small_model", "max_concurrent", "min_context", "min_context_by_model",
            "timeout_ms", "max_retries", "keep_alive", "fallback", "fallback_usd_per_day", "busy_overflow_s", "fallback_after_s",
            "fallback_model", "tools", "probe_interval_s", "external_busy_max_wait_s")
LAN_CONFIRM_TEXT = ("Bật endpoint LAN cho model local: toàn bộ prompt, nội dung file agent đọc và kết quả tool sẽ đi trên mạng LAN dạng HTTP "
                    "thường (không mã hoá), và máy chạy Ollama đó điều khiển được agent qua tool_use. Chỉ bật khi mạng LAN tin cậy.")
WAIT_KEYS = ("provider_down", "provider_busy", "external_busy")


# ============================================================================ đọc
def _config_summary(hub: "Hub") -> dict[str, Any]:
    oc = ollama_cfg(hub.config)
    model = str(oc.get("model") or "")
    return {"enabled": bool(oc.get("enabled")), "default_provider": default_provider(hub.config), "base_url": oc.get("base_url"),
            "require_api_key": bool(oc.get("require_api_key")), "api_key_set": hub.secrets.exists("OLLAMA_API_KEY"),
            "allow_lan": bool(oc.get("allow_lan")), "model": model, "small_model": oc.get("small_model"),
            "max_concurrent": oc.get("max_concurrent"), "min_context": min_context_for(hub.config, model) if model else oc.get("min_context"),
            "fallback": bool(oc.get("fallback")), "fallback_usd_per_day": oc.get("fallback_usd_per_day"), "fallback_model": oc.get("fallback_model"),
            "tools": oc.get("tools"), "timeout_ms": oc.get("timeout_ms")}


def fallback_today(hub: "Hub") -> dict[str, Any]:
    """Run fallback (`run_opts.fallback_from`) tạo từ đầu ngày (giờ máy): tổng, theo `fallback_code`, chi phí cloud."""
    from .events import iso

    rows = hub.store.conn.execute(
        "SELECT COALESCE(json_extract(run_opts, '$.fallback_code'), '?'), COUNT(*), COALESCE(SUM(COALESCE(cost_usd, 0)), 0) FROM runs "
        "WHERE json_extract(run_opts, '$.fallback_from') IS NOT NULL AND queued_at >= ? GROUP BY 1",
        (iso(hub.store.today_start()),)).fetchall()
    by = {str(r[0]): int(r[1]) for r in rows}
    return {"count": sum(by.values()), "by_code": by, "cost_usd": round(sum(float(r[2] or 0) for r in rows), 6)}


def _is_local_only_run(run: dict[str, Any] | None) -> bool:
    return ((run or {}).get("run_opts") or {}).get("data_policy") == LOCAL_ONLY


def waiting_summary(hub: "Hub") -> dict[str, Any]:
    """Hàng đợi chờ model local: `queue_wait` theo lý do + run ad-hoc chờ fallback (`fallback_pending`) + số run `local_only` đang chờ."""
    rm = hub.runs
    waits = {rid: why for rid, why in dict(rm.queue_wait).items() if why in WAIT_KEYS}
    fb = getattr(hub, "fallback", None)
    pending = fb.waiting() if fb is not None else {}
    by: dict[str, int] = {}
    for why in waits.values():
        by[why] = by.get(why, 0) + 1
    private = 0
    for rid in set(waits) | set(pending):
        if _is_local_only_run(hub.store.get_run(rid)):
            private += 1
    items = []
    for rid, ent in sorted(pending.items(), key=lambda kv: str((kv[1] or {}).get("since") or "")):
        run = hub.store.get_run(rid) or {}
        items.append({"run_id": rid, "agent_id": run.get("agent_id"), "mode": ent.get("mode"), "code": ent.get("code"),
                      "wait_reason": ent.get("wait_reason"), "since": ent.get("since"), "local_only": _is_local_only_run(run)})
    return {"queue": by, "queued_waiting": len(waits), "fallback_pending": items, "private_waiting": private}


def status(hub: "Hub") -> dict[str, Any]:
    cfg = _config_summary(hub)
    prov = getattr(hub, "providers", None)
    health = prov.summary() if prov is not None else {}
    available = (health.get("available_models") or []) if health.get("base_url") == cfg["base_url"] else []
    cfg["model_options"] = sorted(set(available) | ({cfg["model"]} if cfg["model"] else set()))
    prob = prov.problem(cfg["model"] or None, require_fresh=False) if prov is not None and cfg["enabled"] else None
    fb = getattr(hub, "fallback", None)
    breaker: dict[str, Any] = {}
    if fb is not None:
        st = fb.breaker.state()
        breaker = {"state": st.get("state"), "until": st.get("until"), "cooldown_s": st.get("cooldown_s"),
                   "failures": len(st.get("failures") or []), "changed_at": st.get("changed_at")}
    runs = {str(r[0]): int(r[1]) for r in hub.store.conn.execute(
        "SELECT status, COUNT(*) FROM runs WHERE provider='ollama' AND status IN ('queued','running') GROUP BY status")}
    dp = cfg["default_provider"]
    agents = [a["id"] for a in hub.agents.list() if (a.get("runtime") or "claude") == "claude"
              and ((a.get("provider") or dp) == "ollama")]
    private_agents = [a["id"] for a in hub.agents.list() if a.get("data_policy") == LOCAL_ONLY]
    return {"provider": "ollama", "config": cfg, "health": health, "problem": {"code": prob[0], "reason": prob[1]} if prob else None,
            "down_since": prov.down_since() if prov is not None else None, "breaker": breaker, "fallback_today": fallback_today(hub),
            "waiting": waiting_summary(hub), "runs": {"running": runs.get("running", 0), "queued": runs.get("queued", 0)},
            "agents": agents, "private_agents": private_agents,
            "qualify": hub.qualify.summary() if getattr(hub, "qualify", None) is not None else None}


# ============================================================================ RPC
def register_rpc(daemon: "Daemon") -> None:
    from .mcp_server.rpc import wrap_with_audit

    hub = daemon.hub

    async def _status(p: dict[str, Any]) -> dict[str, Any]:
        return status(hub)

    async def _waits(p: dict[str, Any]) -> dict[str, Any]:
        out = {rid: why for rid, why in dict(hub.runs.queue_wait).items() if why in WAIT_KEYS or why in ("workspace_locked", "yield_to_work")}
        out.update({rid: "budget_wait" for rid in hub.runs.budget_waits()})  # plan-reply-ux D7: run waiting_human chờ ngân sách
        return {"queue_wait": out}

    async def _test(p: dict[str, Any]) -> dict[str, Any]:
        from .provider_health import probe_disabled

        model = p.get("model")
        if model is not None:
            from .providers import OLLAMA_TAG_RE

            if not isinstance(model, str) or not OLLAMA_TAG_RE.match(model):
                raise HubError("model phải là tag Ollama (chữ, số, . _ : / -)", code=-32602)
        tag = model or str(ollama_cfg(hub.config).get("model") or "") or None
        if probe_disabled():
            return {"ok": None, "skipped": "probe tắt (CFHARNESS_PROVIDER_PROBE=off)", "health": hub.providers.summary(), "problem": None}
        await hub.providers.probe(tag)
        prob = hub.providers.problem(tag, require_fresh=False, force=True)
        info = (hub.providers.data.get("models") or {}).get(tag or "") or {}
        ok = hub.providers.data.get("status") == "up" and prob is None and (not tag or bool(info.get("present")))
        return {"ok": ok, "model": tag, "health": hub.providers.summary(), "problem": {"code": prob[0], "reason": prob[1]} if prob else None}

    def _set(key: str, value: Any) -> Any:
        return daemon._config_set({"key": key, "value": value})

    async def _enable(p: dict[str, Any]) -> dict[str, Any]:
        _set("runtime.ollama.enabled", True)
        from .provider_qualify import resume_route

        resume_route(hub, every=True)  # PR7: người bật model local = bật lại mọi tuyến bị rollback tự động tạm ngưng
        from .aiotasks import spawn
        from .provider_health import probe_disabled

        if not probe_disabled():
            spawn(hub.providers.probe(), name="provider-probe-enable")
        return status(hub)

    async def _disable(p: dict[str, Any]) -> dict[str, Any]:
        _set("runtime.ollama.enabled", False)
        return status(hub)

    async def _set_key(p: dict[str, Any]) -> dict[str, Any]:
        key = str(p.get("key") or "").strip()
        if key not in SET_KEYS:
            raise HubError(f"khoá không đổi được qua provider set: '{key}' (được: {', '.join(SET_KEYS)}; bật/tắt dùng provider enable|disable)",
                           code=-32602)
        value = p.get("value")
        full = "runtime.default_provider" if key == "default_provider" else f"runtime.ollama.{key}"
        if key == "allow_lan" and value is True and not ollama_cfg(hub.config).get("allow_lan") and p.get("confirm_lan") is not True:
            raise HubError("bật allow_lan cần xác nhận (confirm_lan) — " + LAN_CONFIRM_TEXT, code=-32602, data={"needs": "confirm_lan"})
        res = _set(full, value)
        return {"key": full, "value": res.get(full), "status": status(hub)}

    async def _qualify(p: dict[str, Any]) -> dict[str, Any]:
        model = p.get("model")
        if model is not None and not isinstance(model, str):
            raise HubError("model phải là chuỗi", code=-32602)
        agent = p.get("agent")
        if agent is not None and not isinstance(agent, str):
            raise HubError("agent phải là chuỗi", code=-32602)

        def _int(k: str) -> int | None:
            v = p.get(k)
            if v is None:
                return None
            if isinstance(v, bool) or not isinstance(v, int):
                raise HubError(f"{k} phải là số nguyên", code=-32602)
            return v

        from .trace import current

        ch = (current() or {}).get("audit_channel")
        return hub.qualify.start(model=model or None, runs=_int("runs"), json_samples=_int("json_samples"), agent=agent or None,
                                 golden=p.get("golden", True) is not False, channel=str(ch) if ch else None)

    async def _qualify_status(p: dict[str, Any]) -> dict[str, Any]:
        return {**hub.qualify.summary(), "running": hub.qualify.running()}

    async def _qualify_results(p: dict[str, Any]) -> dict[str, Any]:
        lim = p.get("limit", 10)
        lim = lim if isinstance(lim, int) and not isinstance(lim, bool) else 10
        return {"results": hub.qualify.results(lim)}

    async def _qualify_cancel(p: dict[str, Any]) -> dict[str, Any]:
        return hub.qualify.cancel()

    async def _route_resume(p: dict[str, Any]) -> dict[str, Any]:
        from .provider_qualify import pauses, resume_route

        route = str(p.get("route") or "").strip()
        done = resume_route(hub, every=True) if route in ("*", "every") else resume_route(hub, route or "all")
        return {"resumed": done, "pauses": {k: v for k, v in pauses(hub.store).items() if isinstance(v, dict) and v.get("paused")}}

    daemon.methods.update({
        "provider.qualify": wrap_with_audit(hub, "provider.qualify", _qualify),
        "provider.qualify_status": _qualify_status, "provider.qualify_results": _qualify_results,
        "provider.qualify_cancel": wrap_with_audit(hub, "provider.qualify_cancel", _qualify_cancel),
        "provider.route_resume": wrap_with_audit(hub, "provider.route_resume", _route_resume),
        "provider.status": _status, "provider.waits": _waits,
        "provider.test": wrap_with_audit(hub, "provider.test", _test),
        "provider.enable": wrap_with_audit(hub, "provider.enable", _enable),
        "provider.disable": wrap_with_audit(hub, "provider.disable", _disable),
        "provider.set": wrap_with_audit(hub, "provider.set", _set_key),
    })


# ============================================================================ CLI
def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    pp = sub.add_parser("provider", help="model local (Ollama): trạng thái, kiểm tra, bật/tắt, cấu hình — chỉ người", parents=[common])
    ps = pp.add_subparsers(dest="provider_cmd", required=True)
    s = ps.add_parser("status", help="trạng thái: cấu hình, sức khoẻ, cầu dao, fallback hôm nay, run đang chờ", parents=[common])
    s.set_defaults(fn=cmd_status)
    t = ps.add_parser("test", help="probe Ollama ngay (chỉ đọc /api/*, không gọi model)", parents=[common])
    t.add_argument("--model", default=None, help="tag cần kiểm (mặc định runtime.ollama.model)")
    t.set_defaults(fn=cmd_test)
    e = ps.add_parser("enable", help="bật model local (runtime.ollama.enabled=true)", parents=[common])
    e.set_defaults(fn=cmd_enable)
    d = ps.add_parser("disable", help="tắt model local (run ollama mới bị từ chối; fallback theo cấu hình)", parents=[common])
    d.set_defaults(fn=cmd_disable)
    st = ps.add_parser("set", help=f"đổi một khoá cấu hình ({', '.join(SET_KEYS)})", parents=[common])
    st.add_argument("key", choices=SET_KEYS)
    st.add_argument("value", help="giá trị (JSON: true, 16384, null, [\"Read\"]; còn lại là chuỗi)")
    st.add_argument("--confirm-lan", action="store_true", help="xác nhận khi bật allow_lan (prompt đi trên LAN dạng HTTP thường)")
    st.set_defaults(fn=cmd_set)
    q = ps.add_parser("qualify", help="kiểm định model local: doctor → JSON job nền → golden task local vs cloud (job nền trong daemon)",
                      parents=[common])
    q.add_argument("--model", default=None, help="tag cần kiểm định (mặc định runtime.ollama.model)")
    q.add_argument("--runs", type=int, default=None, help="số lần mỗi golden task trên local và trên cloud (mặc định 3)")
    q.add_argument("--json-samples", type=int, default=None, help="số lượt JSON job nền (mặc định 50; 0 = bỏ bước)")
    q.add_argument("--agent", default=None, help="chỉ golden task của agent này (mặc định: mọi agent dùng Ollama có golden task)")
    q.add_argument("--no-golden", action="store_true", help="bỏ bước golden (không tốn tiền cloud)")
    q.add_argument("--wait", action="store_true", help="chờ job xong rồi in kết quả")
    q.set_defaults(fn=cmd_qualify)
    qs = ps.add_parser("qualify-status", help="job qualify đang/vừa chạy + bảng so sánh lần gần nhất + tuyến đang tạm ngưng", parents=[common])
    qs.set_defaults(fn=cmd_qualify_status)
    qc = ps.add_parser("qualify-cancel", help="huỷ job qualify đang chạy", parents=[common])
    qc.set_defaults(fn=cmd_qualify_cancel)
    rr = ps.add_parser("route-resume", help="bật lại tuyến model local bị rollback tự động tạm ngưng", parents=[common])
    rr.add_argument("route", nargs="?", default="*", help="all|work|background|graph_extract|… (mặc định * = mọi tuyến đang ngưng)")
    rr.set_defaults(fn=cmd_route_resume)


def _parse_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def status_text(r: dict[str, Any]) -> str:
    c = r.get("config") or {}
    h = r.get("health") or {}
    lines = [f"Model local (Ollama): {'BẬT' if c.get('enabled') else 'tắt'} · provider mặc định {c.get('default_provider')} · "
             f"{c.get('base_url')}{' (LAN)' if c.get('allow_lan') else ''}",
             f"Model: {c.get('model') or '—'} · ngữ cảnh tối thiểu {c.get('min_context')} · tối đa {c.get('max_concurrent')} run đồng thời · "
             f"fallback {'bật' if c.get('fallback') else 'tắt'}"]
    if c.get("require_api_key"):
        lines.append("OLLAMA_API_KEY đã lưu" if c.get("api_key_set") else "Thiếu secret OLLAMA_API_KEY")
    if h.get("status") == "up":
        lines.append(f"Sức khoẻ: hoạt động (Ollama {h.get('version') or '?'}) · kiểm lúc {h.get('checked_at') or '?'}")
    elif h.get("status") == "down":
        lines.append(f"Sức khoẻ: KHÔNG phản hồi — {h.get('error') or '?'}" + (f" (từ {r['down_since']})" if r.get("down_since") else ""))
    else:
        lines.append("Sức khoẻ: chưa biết (chưa probe — `cfharness provider test`)")
    loaded = [m for m in h.get("loaded") or [] if isinstance(m, dict)]
    if loaded:
        lines.append("Đang nạp: " + ", ".join(f"{m.get('name')} (ctx {m.get('context_length') or '?'})" for m in loaded[:6]))
    if r.get("problem"):
        lines.append(f"Vấn đề: [{r['problem']['code']}] {r['problem']['reason']}")
    b = r.get("breaker") or {}
    if b.get("state") and b["state"] != "closed":
        lines.append(f"Cầu dao: {b['state']}" + (f" · nguội {int(b['cooldown_s'])} s" if b.get("cooldown_s") else ""))
    fb = r.get("fallback_today") or {}
    if fb.get("count"):
        lines.append(f"Fallback sang cloud hôm nay: {fb['count']} ("
                     + ", ".join(f"{k} {v}" for k, v in sorted((fb.get("by_code") or {}).items())) + f") · ${float(fb.get('cost_usd') or 0):.4f}")
    w = r.get("waiting") or {}
    if w.get("queued_waiting") or w.get("fallback_pending"):
        q = ", ".join(f"{k} {v}" for k, v in sorted((w.get("queue") or {}).items()))
        lines.append(f"Đang chờ: {w.get('queued_waiting', 0)} run trong hàng đợi{' (' + q + ')' if q else ''} · "
                     f"{len(w.get('fallback_pending') or [])} run chờ chạy lại")
    if w.get("private_waiting"):
        lines.append(f"{w['private_waiting']} run riêng tư đang chờ (local_only — không bao giờ chuyển sang cloud)")
    q = r.get("qualify") or {}
    lines += _pauses_text(q.get("pauses") or {})
    if q.get("last"):
        lines.append(f"Qualify gần nhất: {q['last'].get('model')} — {VERDICT_VI.get(str(q['last'].get('verdict')), q['last'].get('verdict'))} "
                     f"({q['last'].get('finished_at') or '?'})")
    rn = r.get("runs") or {}
    lines.append(f"Run Ollama: {rn.get('running', 0)} đang chạy, {rn.get('queued', 0)} xếp hàng · agent dùng Ollama: "
                 + (", ".join(r.get("agents") or []) or "(không)"))
    return "\n".join(lines)


def cmd_status(ctx: Any) -> int:
    r = ctx.call("provider.status", {})
    ctx.out(r, status_text(r))
    return 0


def cmd_test(ctx: Any) -> int:
    r = ctx.call("provider.test", {"model": ctx.args.model} if ctx.args.model else {})
    if r.get("skipped"):
        ctx.out(r, f"bỏ qua: {r['skipped']}")
        return 0
    h = r.get("health") or {}
    if r.get("ok"):
        text = f"OK — Ollama {h.get('version') or '?'} tại {h.get('base_url')}, model {r.get('model')} dùng được"
    else:
        why = (r.get("problem") or {}).get("reason") or (h.get("error") if h.get("status") != "up" else f"model {r.get('model')} không có")
        text = f"LỖI — {why}"
    ctx.out(r, text)
    return 0 if r.get("ok") else 1


def cmd_enable(ctx: Any) -> int:
    r = ctx.call("provider.enable", {})
    ctx.out(r, "đã bật model local\n" + status_text(r))
    return 0


def cmd_disable(ctx: Any) -> int:
    r = ctx.call("provider.disable", {})
    ctx.out(r, "đã tắt model local\n" + status_text(r))
    return 0


def cmd_set(ctx: Any) -> int:
    a = ctx.args
    params: dict[str, Any] = {"key": a.key, "value": _parse_value(a.value)}
    if a.confirm_lan:
        params["confirm_lan"] = True
    r = ctx.call("provider.set", params)
    ctx.out(r, f"{r['key']} = {json.dumps(r.get('value'), ensure_ascii=False)}")
    return 0


VERDICT_VI = {"pass": "ĐẠT", "fail": "KHÔNG ĐẠT", "incomplete": "CHƯA ĐỦ"}
CHECK_VI = {"doctor": "Doctor (probe chỉ đọc)", "json_valid": "JSON job nền hợp lệ", "golden_ratio": "Golden: điểm local / cloud",
            "tool_errors": "Lỗi tool (run local)", "p50_duration": "p50 thời lượng run local (giây)"}


def _fmt(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.3f}".rstrip("0").rstrip(".")
    return str(v)


def qualify_text(r: dict[str, Any] | None) -> str:
    """Bảng so sánh của một kết quả qualify (terminal)."""
    if not r:
        return "chưa có kết quả qualify"
    lines = [f"Qualify {r.get('model')} ({r.get('id')}): {VERDICT_VI.get(str(r.get('verdict')), r.get('verdict'))}"
             + (f" · {r.get('status')}" if r.get("status") not in (None, "completed") else "")
             + (f" · lỗi: {r.get('error')}" if r.get("error") else "") + f" · cloud ${float(r.get('cost_usd') or 0):.4f}"]
    for c in r.get("checks") or []:
        mark = {"pass": "✓", "fail": "✗", "skipped": "·"}.get(c.get("status"), "?")
        thr = f" (ngưỡng {_fmt(c.get('threshold'))})" if c.get("threshold") is not None else ""
        lines.append(f"  {mark} {CHECK_VI.get(c.get('name'), c.get('name'))}: {_fmt(c.get('value'))}{thr}"
                     + (f" — {c.get('detail')}" if c.get("detail") else ""))
    for a in ((r.get("golden") or {}).get("agents") or []):
        lines.append(f"  agent {a.get('agent_id')}: local {_fmt(a.get('local_mean'))} · cloud {_fmt(a.get('cloud_mean'))} · tỉ lệ "
                     f"{_fmt(a.get('ratio'))}{' (local_only — không chạy cloud)' if a.get('local_only') else ''}")
        for t in a.get("tasks") or []:
            lines.append(f"    - {t.get('id')}: local {_fmt(t.get('local'))} (n={t.get('n_local')}) · cloud {_fmt(t.get('cloud'))} (n={t.get('n_cloud')})")
    return "\n".join(lines)


def _pauses_text(pz: dict[str, Any]) -> list[str]:
    from .provider_qualify import CODE_VI, ROUTE_VI

    return [f"Tuyến model local TẠM NGƯNG: {k} ({ROUTE_VI.get(k, k)}) — {CODE_VI.get(str(v.get('code')), v.get('code'))} từ {v.get('since')}"
            for k, v in sorted(pz.items())]


def cmd_qualify(ctx: Any) -> int:
    import time

    a = ctx.args
    params: dict[str, Any] = {}
    for k in ("model", "runs", "json_samples", "agent"):
        v = getattr(a, k)
        if v is not None:
            params[k] = v
    if a.no_golden:
        params["golden"] = False
    job = ctx.call("provider.qualify", params)
    if not a.wait:
        ctx.out(job, f"đã bắt đầu qualify {job.get('model')} (job {job.get('id')}) — theo dõi: `cfharness provider qualify-status`")
        return 0
    while True:
        st = ctx.call("provider.qualify_status", {})
        if not st.get("running"):
            break
        time.sleep(5)
    res = ctx.call("provider.qualify_results", {"limit": 1}).get("results") or []
    r = res[0] if res else None
    ctx.out(r or {}, qualify_text(r))
    return 0 if r and r.get("verdict") == "pass" else 1


def cmd_qualify_status(ctx: Any) -> int:
    st = ctx.call("provider.qualify_status", {})
    res = ctx.call("provider.qualify_results", {"limit": 1}).get("results") or []
    j = st.get("job") or {}
    lines = []
    if j:
        pg = j.get("progress") or {}
        lines.append(f"Job {j.get('id')} ({j.get('model')}): {j.get('status')} · bước {j.get('step')} · {pg.get('done', 0)}/{pg.get('total', 0)}"
                     + (f" · lỗi: {j.get('error')}" if j.get("error") else ""))
    lines += _pauses_text(st.get("pauses") or {})
    lines.append(qualify_text(res[0] if res else None))
    ctx.out({**st, "last_result": res[0] if res else None}, "\n".join(lines))
    return 0


def cmd_qualify_cancel(ctx: Any) -> int:
    r = ctx.call("provider.qualify_cancel", {})
    ctx.out(r, f"đã huỷ qualify {r.get('id')}")
    return 0


def cmd_route_resume(ctx: Any) -> int:
    r = ctx.call("provider.route_resume", {"route": ctx.args.route})
    ctx.out(r, ("đã bật lại: " + ", ".join(r["resumed"])) if r.get("resumed") else "không có tuyến nào đang tạm ngưng")
    return 0


__all__ = ["MUTATING_PROVIDER", "READ_PROVIDER", "HUMAN_ONLY_PROVIDER", "SET_KEYS", "LAN_CONFIRM_TEXT", "add_parsers", "register_rpc",
           "status", "status_text", "fallback_today", "waiting_summary", "qualify_text"]
