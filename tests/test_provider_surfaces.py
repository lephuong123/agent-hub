"""plan-local-models PR6 — bề mặt người dùng của model local (Ollama): RPC `provider.*`, CLI `cfharness provider`, trạng thái hiển thị
"Chờ model local" + huy hiệu "local" / "cloud (dự phòng)", thẻ web "Model local" (bật LAN = bước 2), form agent (provider + hạ
`local_only` = bước 2), số đo theo provider (`cost --by provider`, `report`, digest), doctor (máy chung).

Không gọi `claude` thật (FakeRuntime / ScriptedRuntime), không chạm Ollama thật (`tests/fake_ollama.py`, probe tắt mặc định — fixture
`probe_on` bật lại).
"""

from __future__ import annotations

import argparse
import json

import pytest

from cfharness import auth
from cfharness.errors import HubError
from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI
from cfharness.provider_rpc import HUMAN_ONLY_PROVIDER, MUTATING_PROVIDER, SET_KEYS, status_text
from cfharness.store import now_iso
from cfharness.web import present as P
from fake_ollama import FakeOllama
from m7_fake import close, make_daemon, rpc


@pytest.fixture
def fake_ollama():
    f = FakeOllama(loaded_ctx=32768)
    yield f
    f.close()


@pytest.fixture
def probe_on(monkeypatch):
    monkeypatch.delenv("CFHARNESS_PROVIDER_PROBE", raising=False)


@pytest.fixture
async def dmn(hub_home):
    d = await make_daemon(hub_home)
    yield d
    d.hub.providers.stop()
    d.hub.fallback.stop()
    await close(d)


def _audit_kinds(d) -> list[str]:
    return [r["kind"] for r in d.hub.audit.query(limit=500)]


# ============================================================================ bảo mật: chỉ người, không điều phối viên
def test_provider_rpcs_human_only_not_manager_and_cli_blocked():
    for m in HUMAN_ONLY_PROVIDER:
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED, m
    assert set(MUTATING_PROVIDER) <= auth.all_mutating()
    assert HUB_HUMAN_ONLY_CLI["provider"] is None  # mọi lệnh con (kể cả status) chặn với agent


def test_classifier_forbids_agent_provider_cli(tmp_path):
    from cfharness.guard.classifier import GuardContext, classify
    from cfharness.guard.policy import PolicyStore

    ctx = GuardContext(cwd=tmp_path, policy=PolicyStore(tmp_path / "h").load())
    for cmd in ("cfharness provider enable", "cfharness provider set allow_lan true --confirm-lan", "cfharness provider status"):
        v = classify("Bash", {"command": cmd}, ctx)
        assert v.forbidden, (cmd, v)


# ============================================================================ RPC
async def test_status_enable_disable_set_audited(dmn):
    d = dmn
    st = await rpc(d, "provider.status")
    assert st["config"]["enabled"] is False and st["config"]["model"] == "qwen2.5:14b" and st["breaker"]["state"] == "closed"
    assert st["waiting"] == {"queue": {}, "queued_waiting": 0, "fallback_pending": [], "private_waiting": 0}
    st = await rpc(d, "provider.enable")
    assert st["config"]["enabled"] is True and d.hub.config.get("runtime.ollama.enabled") is True
    r = await rpc(d, "provider.set", {"key": "model", "value": "qwen3:8b"})
    assert r["key"] == "runtime.ollama.model" and r["value"] == "qwen3:8b" and d.hub.config.get("runtime.ollama.model") == "qwen3:8b"
    r = await rpc(d, "provider.set", {"key": "default_provider", "value": "ollama"})
    assert d.hub.config.get("runtime.default_provider") == "ollama"
    with pytest.raises(HubError, match="không đổi được"):
        await rpc(d, "provider.set", {"key": "enabled", "value": False})
    with pytest.raises(HubError):  # kiểm hợp lệ của config.set vẫn áp (tag sai)
        await rpc(d, "provider.set", {"key": "model", "value": "bad tag; rm"})
    await rpc(d, "provider.disable")
    assert d.hub.config.get("runtime.ollama.enabled") is False
    kinds = _audit_kinds(d)
    for k in ("provider.enable", "provider.set", "provider.disable"):
        assert k in kinds, k
    ev = [e.payload for e in d.hub.store.query_events(types=["hub.config_changed"])]
    assert any(p.get("key") == "runtime.ollama.enabled" for p in ev)


async def test_allow_lan_needs_explicit_confirm(dmn):
    d = dmn
    with pytest.raises(HubError, match="confirm_lan") as ei:
        await rpc(d, "provider.set", {"key": "allow_lan", "value": True})
    assert (ei.value.data or {}).get("needs") == "confirm_lan"
    assert d.hub.config.get("runtime.ollama.allow_lan") is False
    with pytest.raises(HubError):  # LAN khi chưa bật allow_lan → config.set từ chối (check_merged)
        await rpc(d, "provider.set", {"key": "base_url", "value": "http://192.168.1.20:11434"})
    await rpc(d, "provider.set", {"key": "allow_lan", "value": True, "confirm_lan": True})
    await rpc(d, "provider.set", {"key": "base_url", "value": "http://192.168.1.20:11434"})
    assert d.hub.config.get("runtime.ollama.base_url") == "http://192.168.1.20:11434"
    with pytest.raises(HubError):  # tắt LAN khi base_url còn là IP LAN → config.set từ chối
        await rpc(d, "provider.set", {"key": "allow_lan", "value": False})


async def test_test_probe_reports_ok_missing_and_down(dmn, fake_ollama, probe_on):
    d = dmn
    d.hub.config.set("runtime.ollama.base_url", fake_ollama.base_url)
    r = await rpc(d, "provider.test")  # chưa bật vẫn kiểm được
    assert r["ok"] is True and r["model"] == "qwen2.5:14b" and r["health"]["version"] == "0.30.11"
    r = await rpc(d, "provider.test", {"model": "khong-co:1b"})
    assert r["ok"] is False and r["problem"]["code"] == "model_not_found"
    fake_ollama.down = True
    r = await rpc(d, "provider.test")
    assert r["ok"] is False and r["problem"]["code"] == "provider_unavailable"
    assert all(c.split()[1].startswith("/api/") and c.split()[1] != "/api/generate" for c in fake_ollama.calls)  # chỉ probe chỉ đọc
    with pytest.raises(HubError):
        await rpc(d, "provider.test", {"model": "x y"})
    assert "provider.test" in _audit_kinds(d)


async def test_test_skipped_when_probe_disabled(dmn):
    r = await rpc(dmn, "provider.test")
    assert r["ok"] is None and "probe tắt" in r["skipped"]


async def test_status_waiting_private_and_fallback_today(dmn):
    d = dmn
    h = d.hub
    h.agents.create({"id": "loc", "name": "L", "provider": "ollama", "data_policy": "local_only"})
    h.agents.create({"id": "w1", "name": "W"})
    now = now_iso()
    h.store.insert_run({"id": "r_priv", "agent_id": "loc", "kind": "adhoc", "prompt": "x", "status": "queued", "queued_at": now,
                        "provider": "ollama", "run_opts": {"data_policy": "local_only"}})
    h.store.insert_run({"id": "r_busy", "agent_id": "loc", "kind": "adhoc", "prompt": "x", "status": "queued", "queued_at": now, "provider": "ollama"})
    h.store.insert_run({"id": "r_fb1", "agent_id": "w1", "kind": "adhoc", "prompt": "x", "status": "completed", "queued_at": now, "cost_usd": 0.02,
                        "run_opts": {"fallback_from": "ollama", "fallback_code": "provider_unavailable"}})
    h.store.insert_run({"id": "r_fb2", "agent_id": "w1", "kind": "task", "prompt": "x", "status": "completed", "queued_at": now,
                        "run_opts": {"fallback_from": "ollama", "fallback_code": "provider_busy"}})
    h.runs.queue_wait.update({"r_priv": "provider_down", "r_busy": "provider_busy", "r_other": "rate_limit"})
    h.store.state_set("providers.fallback_pending", {"r_priv": {"mode": "rerun", "code": "provider_unavailable", "wait_reason": "provider_down",
                                                                "since": now}})
    st = await rpc(d, "provider.status")
    w = st["waiting"]
    assert w["queue"] == {"provider_down": 1, "provider_busy": 1} and w["queued_waiting"] == 2 and w["private_waiting"] == 1
    assert w["fallback_pending"][0]["run_id"] == "r_priv" and w["fallback_pending"][0]["local_only"] is True
    assert st["fallback_today"]["count"] == 2 and st["fallback_today"]["by_code"] == {"provider_unavailable": 1, "provider_busy": 1}
    assert st["agents"] == ["loc"] and st["private_agents"] == ["loc"] and st["runs"]["queued"] == 2
    waits = await rpc(d, "provider.waits")
    assert waits == {"queue_wait": {"r_priv": "provider_down", "r_busy": "provider_busy"}}
    run = await rpc(d, "run.get", {"id": "r_priv"})
    assert run["queue_wait"] == "provider_down"
    text = status_text(st)
    assert "1 run riêng tư đang chờ" in text and "Fallback sang cloud hôm nay: 2" in text


async def test_budget_wait_display_state(dmn):
    """plan-reply-ux D7: run `waiting_human` đã quyết duyệt hết, chờ ngân sách → `provider.waits`/`run.get` mang `budget_wait`,
    trạng thái hiển thị "Chờ ngân sách" (không còn "Chờ duyệt" khi không còn gì để duyệt)."""
    from cfharness.web import present as P

    d = dmn
    h = d.hub
    h.agents.create({"id": "w1", "name": "W"})
    h.store.insert_run({"id": "r_bw", "agent_id": "w1", "kind": "adhoc", "prompt": "x", "status": "waiting_human", "queued_at": now_iso()})
    h.store.state_set(h.runs.BUDGET_WAIT_KEY, {"r_bw": {"since": now_iso(), "scope": "agent", "owner": "w1", "reason": "budget_exceeded"}})
    assert (await rpc(d, "provider.waits"))["queue_wait"] == {"r_bw": "budget_wait"}
    run = await rpc(d, "run.get", {"id": "r_bw"})
    assert run["queue_wait"] == "budget_wait" and P.run_state(run) == "budget_wait"
    assert P.RUN_STATUS["budget_wait"][0] == "Chờ ngân sách"
    # còn approval đang chờ → vẫn "Chờ duyệt"
    assert P.run_state(run, {"ap_run": {"r_bw": "waiting_human"}}) == "waiting_human"
    assert P.display_state("run", "waiting_human") == "waiting_human"


# ============================================================================ CLI (thin client)
def test_cli_parser_and_set_value_parsing(capsys):
    from cfharness.cli import build_parser
    from cfharness import provider_rpc as PR

    a = build_parser().parse_args(["provider", "set", "allow_lan", "true", "--confirm-lan"])
    calls = []

    class Ctx:
        args = a
        json = False

        def call(self, m, p):
            calls.append((m, p))
            return {"key": "runtime.ollama.allow_lan", "value": True}

        def out(self, data, text=None, view=None):
            print(text)

    assert PR.cmd_set(Ctx()) == 0
    assert calls == [("provider.set", {"key": "allow_lan", "value": True, "confirm_lan": True})]
    assert "runtime.ollama.allow_lan = true" in capsys.readouterr().out
    assert PR._parse_value("16384") == 16384 and PR._parse_value("qwen2.5:14b") == "qwen2.5:14b" and PR._parse_value("null") is None
    assert set(SET_KEYS) >= {"model", "base_url", "allow_lan", "default_provider"} and "enabled" not in SET_KEYS
    for sub in ("status", "test", "enable", "disable"):
        assert build_parser().parse_args(["provider", sub]).provider_cmd == sub
    with pytest.raises(SystemExit):
        build_parser().parse_args(["provider", "set", "extra_args", "x"])


def test_cli_test_exit_codes(capsys):
    from cfharness import provider_rpc as PR

    def ctx(res):
        class C:
            args = argparse.Namespace(model=None)

            def call(self, m, p):
                return res

            def out(self, data, text=None, view=None):
                print(text)
        return C()

    assert PR.cmd_test(ctx({"ok": True, "model": "q", "health": {"version": "1", "base_url": "http://127.0.0.1:11434"}})) == 0
    assert PR.cmd_test(ctx({"ok": False, "model": "q", "health": {"status": "up"}, "problem": {"code": "model_not_found", "reason": "thiếu"}})) == 1
    assert "LỖI — thiếu" in capsys.readouterr().out


# ============================================================================ trạng thái hiển thị + huy hiệu (present.py — hàm thuần)
def test_display_state_queue_wait_and_badges():
    assert P.display_state("run", "queued", queue_wait="provider_down") == "provider_down"
    assert P.display_state("run", "queued", queue_wait="rate_limit") == "queued"  # lý do khác không đổi nhãn
    assert P.display_state("run", "running", queue_wait="provider_down") == "running"
    assert P.display_state("run", "queued", approval="waiting_human", queue_wait="provider_busy") == "waiting_human"  # chờ duyệt thắng
    assert P.run_status("provider_down")[0] == "Chờ model local hoạt động lại" and P.run_status("external_busy")[0] == "Chờ Ollama rảnh"
    assert P.run_state({"id": "r1", "status": "queued"}, {"wait_run": {"r1": "provider_busy"}}) == "provider_busy"
    assert P.run_state({"id": "r1", "status": "queued", "queue_wait": "external_busy"}) == "external_busy"
    assert P.provider_badge({"kind": "adhoc", "provider": "ollama", "run_opts": None})[0] == "local"
    assert P.provider_badge({"kind": "adhoc", "provider": "cloud", "run_opts": {"fallback_from": "ollama", "fallback_code": "provider_busy"}})[0] \
        == "cloud (dự phòng)"
    assert P.provider_badge({"kind": "adhoc", "provider": "cloud", "run_opts": {}}) is None
    assert P.provider_badge({"id": "a", "provider": None}, default_provider="ollama")[0] == "local"  # agent theo mặc định hub
    assert P.privacy_badge({"id": "a", "data_policy": "local_only"}) and P.privacy_badge({"kind": "x", "run_opts": {"data_policy": "local_only"}})
    assert P.wait_reason("provider_down") == "model local (Ollama) không hoạt động"


# ============================================================================ số đo theo provider
def test_cost_by_provider_and_report_fallbacks(hub_home):
    from datetime import datetime, timedelta, timezone

    from cfharness import reports as R
    from cfharness.hub import Hub
    from cfharness.runtime import FakeRuntime

    h = Hub(hub_home, runtime=FakeRuntime())
    try:
        h.agents.create({"id": "w1", "name": "W"})
        now = now_iso()
        for rid, prov, opts, cost, usage in (
            ("r1", "ollama", None, 0, {"input_tokens": 1000, "output_tokens": 50}),
            ("r2", "cloud", {"fallback_from": "ollama", "fallback_code": "provider_unavailable"}, 0.1, {"input_tokens": 300, "output_tokens": 30}),
            ("r3", "cloud", None, 0.5, {"input_tokens": 10, "output_tokens": 1}),
        ):
            h.store.insert_run({"id": rid, "agent_id": "w1", "kind": "adhoc", "prompt": "x", "status": "completed", "queued_at": now, "ended_at": now,
                                "provider": prov, "run_opts": opts, "cost_usd": cost, "usage": usage, "outcome": "completed"})
        since = datetime.now(timezone.utc) - timedelta(days=1)
        rows = {x["provider"]: x for x in R.cost_breakdown(h.store.conn, since, "provider")}
        assert rows["ollama"]["input_tokens"] == 1000 and rows["ollama"]["cost_usd"] == 0
        assert rows["cloud_fallback"]["runs"] == 1 and rows["cloud"]["cost_usd"] == 0.5
        rep = R.report(h.store.conn, since)
        assert rep["providers"]["fallbacks"] == {"total": 1, "by_code": {"provider_unavailable": 1}}
        assert rep["providers"]["outcomes"]["ollama"] == {"completed": 1}
        assert "fallback sang cloud: 1" in R.render_text(rep)
        with pytest.raises(HubError):
            R.cost_breakdown(h.store.conn, since, "khong")
    finally:
        h.store.close()


def test_digest_line_with_fallbacks(hub_home):
    from datetime import datetime, timedelta, timezone

    from cfharness.hub import Hub
    from cfharness.learning_ops.digest import DigestService
    from cfharness.runtime import FakeRuntime

    h = Hub(hub_home, runtime=FakeRuntime())
    try:
        h.agents.create({"id": "w1", "name": "W"})
        h.store.insert_run({"id": "r2", "agent_id": "w1", "kind": "adhoc", "prompt": "x", "status": "completed", "queued_at": now_iso(),
                            "run_opts": {"fallback_from": "ollama", "fallback_code": "provider_busy"}})
        dg = DigestService(h)
        start = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        data = dg.collect(start, (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat())
        assert data["fallbacks"] == {"provider_busy": 1}
        assert "Model local: 1 run chuyển sang cloud dự phòng (provider_busy 1)" in dg.render(data)
        data["fallbacks"] = {}
        assert "Model local" not in dg.render(data)
    finally:
        h.store.close()


# ============================================================================ doctor (máy chung)
def test_doctor_ctx_churn_breaker_pending_and_import(hub_home):
    from cfharness import hub_doctor
    from cfharness.hub import Hub
    from cfharness.runtime import FakeRuntime

    h = Hub(hub_home, runtime=FakeRuntime())
    try:
        h.config.set("runtime.ollama.enabled", True)
        h.config.set("runtime.ollama.min_context_by_model", {"qwen2.5:14b": 16384})
        h.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
        h.store.insert_run({"id": "r_priv", "agent_id": "loc", "kind": "adhoc", "prompt": "x", "status": "failed", "queued_at": now_iso(),
                            "provider": "ollama", "run_opts": {"data_policy": "local_only"}})
        h.store.state_set("providers.health", {"ollama": {"status": "up", "base_url": "http://127.0.0.1:11434", "version": "0.30.11",
                                                          "models": {"qwen2.5:14b": {"present": True, "tools": True, "max_context": 32768}},
                                                          "loaded": [{"name": "qwen2.5:14b", "context_length": 32768, "embed": False}]}})
        h.store.state_set("providers.breaker", {"ollama": {"state": "open", "failures": [1, 2, 3]}})
        h.store.state_set("providers.fallback_pending", {"r_priv": {"mode": "rerun", "code": "provider_unavailable"}})
        h.store.state_set("import_ollama", {"agents": ["loc"], "reason": "model chưa có trong `ollama list`"})
    finally:
        h.store.close()
    rep = hub_doctor.run(hub_home)
    by = {c["id"]: c for c in rep["checks"]}
    assert by["ollama_ctx_churn"]["level"] == "warning" and "32768 ≠ ngữ cảnh chung 16384" in by["ollama_ctx_churn"]["detail"]
    assert by["ollama_breaker"]["level"] == "warning"
    assert "1 run riêng tư" in by["ollama_pending"]["detail"]
    assert "loc" in by["ollama_import"]["detail"]


# ============================================================================ web
@pytest.fixture
async def web(hub_home):
    from cfharness.runtime import FakeRuntime
    from test_web import ISOLATED, _start, _stop

    e = await _start(hub_home, FakeRuntime(ISOLATED))
    await e.login()
    yield e
    await _stop(e)


async def test_web_card_enable_and_lan_needs_step2(web):
    e = web
    r = await e.client.get("/settings/accounts")
    assert r.status_code == 200 and 'hx-get="/partials/provider"' in r.text
    r = await e.client.get("/partials/provider")
    assert r.status_code == 200 and "Model local (Ollama)" in r.text and "qwen2.5:14b" in r.text and "Bật model local" in r.text
    r = await e.post("/do/provider_enable", {"next": "/settings/accounts"})
    assert r.status_code == 200 and "Bật model local (Ollama)?" in r.text  # trang xác nhận, chưa ghi
    assert e.hub.config.get("runtime.ollama.enabled") is False
    r = await e.post("/do/provider_enable", {"confirm": "yes", "next": "/settings/accounts"})
    assert r.status_code == 303 and e.hub.config.get("runtime.ollama.enabled") is True
    # bật LAN: xác nhận → BƯỚC 2 (nêu hệ quả) → mới ghi
    r = await e.post("/do/provider_lan_on", {"confirm": "yes", "next": "/settings/accounts"})
    assert r.status_code == 200 and "Xác nhận lần 2" in r.text and "HTTP" in r.text and 'name="confirm2" value="yes"' in r.text
    assert e.hub.config.get("runtime.ollama.allow_lan") is False
    r = await e.post("/do/provider_lan_on", {"confirm": "yes", "confirm2": "yes", "next": "/settings/accounts"})
    assert r.status_code == 303 and e.hub.config.get("runtime.ollama.allow_lan") is True
    r = await e.post("/do/provider_model", {"model": "qwen3:8b", "confirm": "yes"})
    assert r.status_code == 303 and e.hub.config.get("runtime.ollama.model") == "qwen3:8b"
    r = await e.post("/do/provider_model", {"model": "x; rm", "confirm": "yes"})
    assert e.hub.config.get("runtime.ollama.model") == "qwen3:8b"
    chans = [x.get("channel") for x in e.hub.audit.query(limit=200) if x["kind"] in ("provider.enable", "provider.set")]
    assert chans and all(c == "web" for c in chans)


async def test_web_agent_form_provider_and_lower_privacy_step2(web):
    e = web
    e.hub.config.set("runtime.ollama.enabled", True)
    e.hub.agents.create({"id": "loc", "name": "L"})
    r = await e.client.get("/agents/loc/edit")
    assert 'name="ai"' in r.text and 'name="data_policy"' in r.text
    assert 'value="ollama"' in r.text and "Ollama (AI local)" in r.text
    a = e.hub.store.get_agent("loc")
    base = {"name": "L", "role": a.get("role") or "", "description": "", "soul": a.get("soul") or "", "model": "sonnet"}
    # đổi provider = thay đổi quyền → xác nhận; nâng lên local_only là sửa thường
    r = await e.post("/agents/loc/save", {**base, "provider": "ollama", "data_policy": "local_only"})
    assert r.status_code == 200 and "provider model" in r.text
    r = await e.post("/agents/loc/save", {**base, "provider": "ollama", "data_policy": "local_only", "confirm": "yes"})
    assert r.status_code == 303, r.text
    a = e.hub.store.get_agent("loc")
    assert a["provider"] == "ollama" and a["data_policy"] == "local_only" and a["model"] == "default"
    # hạ local_only → bước 1 rồi BƯỚC 2 bắt buộc
    r = await e.post("/agents/loc/save", {**base, "provider": "ollama", "data_policy": "", "confirm": "yes"})
    assert r.status_code == 200 and "Xác nhận lần 2" in r.text and "cloud" in r.text
    assert e.hub.store.get_agent("loc")["data_policy"] == "local_only"
    r = await e.post("/agents/loc/save", {**base, "provider": "ollama", "data_policy": "", "confirm": "yes", "confirm2": "yes"})
    assert r.status_code == 303 and e.hub.store.get_agent("loc")["data_policy"] is None
    r = await e.post("/agents/loc/save", {**base, "provider": "gpt", "confirm": "yes"})
    assert r.status_code == 400


async def test_web_runs_badges_and_wait_state(web):
    e = web
    h = e.hub
    h.agents.create({"id": "w1", "name": "W"})
    now = now_iso()
    h.store.insert_run({"id": "r_loc", "agent_id": "w1", "kind": "adhoc", "prompt": "việc local", "status": "queued", "queued_at": now, "provider": "ollama"})
    h.store.insert_run({"id": "r_fb", "agent_id": "w1", "kind": "adhoc", "prompt": "việc dự phòng", "status": "completed", "queued_at": now,
                        "provider": "cloud", "run_opts": {"fallback_from": "ollama", "fallback_code": "provider_unavailable"}})
    h.runs.queue_wait["r_loc"] = "provider_down"
    r = await e.client.get("/runs")
    assert r.status_code == 200
    assert "Chờ model local hoạt động lại" in r.text and ">local<" in r.text and "cloud (dự phòng)" in r.text
    r = await e.client.get("/runs/r_loc")
    assert "Chờ model local hoạt động lại" in r.text and ">local<" in r.text
    h.agents.update("w1", {"provider": "ollama"})
    r = await e.client.get("/agents")
    assert ">local<" in r.text


# ============================================================================ TUI
def test_tui_snapshot_row_has_provider(hub_home):
    from cfharness.hub import Hub
    from cfharness.runtime import FakeRuntime
    from cfharness.tui.rpc import snapshot

    h = Hub(hub_home, runtime=FakeRuntime())
    try:
        h.agents.create({"id": "loc", "name": "L", "provider": "ollama", "data_policy": "local_only"})
        rows = {r["id"]: r for r in snapshot(h)["agents"]}
        assert rows["loc"]["provider"] == "ollama" and rows["loc"]["data_policy"] == "local_only"
    finally:
        h.store.close()


def test_status_text_shapes():
    st = {"config": {"enabled": True, "default_provider": "cloud", "base_url": "http://127.0.0.1:11434", "model": "q", "min_context": 16384,
                     "max_concurrent": 1, "fallback": True},
          "health": {"status": "down", "error": "URLError: refused"}, "down_since": "2026-11-30T00:00:00+00:00", "problem": None,
          "breaker": {"state": "open", "cooldown_s": 300}, "fallback_today": {"count": 0}, "waiting": {}, "runs": {}, "agents": []}
    t = status_text(st)
    assert "KHÔNG phản hồi" in t and "Cầu dao: open" in t and json.dumps(st)


async def test_web_endpoint_and_secret(web):
    url = "http://127.0.0.1:11435"
    r = await web.post("/do/provider_endpoint", {"base_url": url})
    assert r.status_code == 200 and url in r.text
    assert web.hub.config.get("runtime.ollama.base_url") != url
    r = await web.post("/do/provider_endpoint", {"base_url": url, "confirm": "yes"})
    assert r.status_code == 303 and web.hub.config.get("runtime.ollama.base_url") == url
    keys = ["first-local-test-key", "replacement-local-test-key"]
    for key in keys:
        r = await web.post("/do/provider_key_save", {"api_key": key})
        assert r.status_code == 303 and key not in r.text
        assert web.hub.secrets.get("OLLAMA_API_KEY") == key
        assert web.hub.config.get("runtime.ollama.require_api_key") is True
        card = await web.client.get("/partials/provider")
        assert 'type="password"' in card.text and "Thay khoá" in card.text
        assert key not in card.text and key not in str(web.hub.audit.query(limit=100))
    await web.post("/do/provider_key_save", {"api_key": "bad test key"})
    assert web.hub.secrets.get("OLLAMA_API_KEY") == keys[-1]
    for action, required in [("off", False), ("on", True)]:
        r = await web.post(f"/do/provider_key_{action}", {})
        assert r.status_code == 303 and web.hub.config.get("runtime.ollama.require_api_key") is required
        assert web.hub.secrets.get("OLLAMA_API_KEY") == keys[-1]


async def test_model_selects_start_empty(web):
    web.hub.providers.data = {"base_url": web.hub.config.get("runtime.ollama.base_url"),
                              "available_models": ["another:7b", "qwen2.5:14b"]}
    for path in ("/partials/provider", "/provider/qualify"):
        html = (await web.client.get(path)).text
        assert '<input name="model"' not in html
        select = html.split('<select name="model"', 1)[1].split("</select>", 1)[0]
        assert '<option value="" selected disabled>Chọn model</option>' in select
        assert '<option value="another:7b">another:7b</option>' in select
        assert select.count("selected") == 1


async def test_web_ai_choice_create_switch_and_keep_model(web):
    web.hub.config.set("runtime.ollama.enabled", True)
    base = {"id": "local-ai", "name": "Local", "template": "researcher", "ai": "ollama", "confirm": "yes"}
    response = await web.post("/agents/create", {**base, "model": "ollama/qwen2.5:14b"})
    assert response.status_code == 303, response.text
    row = web.hub.store.get_agent("local-ai")
    assert (row["runtime"], row["provider"], row["model"]) == ("claude", "ollama", "qwen2.5:14b")
    form = await web.client.get("/agents/local-ai/edit")
    assert '<option value="ollama" selected>' in form.text
    await web.post("/agents/local-ai/save", {**base, "model": ""})
    assert web.hub.store.get_agent("local-ai")["model"] == "qwen2.5:14b"
    response = await web.post("/agents/local-ai/save", {**base, "ai": "claude", "model": ""})
    assert response.status_code == 303, response.text
    row = web.hub.store.get_agent("local-ai")
    assert (row["runtime"], row["provider"], row["model"]) == ("claude", "cloud", "sonnet")
