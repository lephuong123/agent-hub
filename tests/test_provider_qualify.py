"""plan-local-models PR7 — qualify model local trong hub + rollback tự động (provider_qualify.py, §4.6).

Không gọi `claude` thật (ScriptedRuntime: hành vi run theo `spec.provider`; `oneshot_results` của FakeRuntime cho bước JSON), không chạm
Ollama thật (probe tắt trong bộ test chung). Ca đỏ → xanh: run local của qualify không bao giờ bị fallback sang cloud; agent local_only không
chạy baseline cloud; kết luận theo ngưỡng; cờ tạm ngưng tuyến không sửa cấu hình agent, tuyến `work` chuyển run session mới sang cloud trừ
local_only; luật rollback chỉ xét số liệu sau lúc người bật lại; RPC chỉ người + audit; trạng thái gắn với máy không đi theo gói.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from cfharness import auth
from cfharness.errors import HubError
from cfharness.events import make_event
from cfharness.hub import Hub
from cfharness.notify.slack import format_message
from cfharness.provider_qualify import (JOB_KEY, MONITOR_KEY, PAUSE_KEY, RESULTS_KEY, json_job, pause_route, qualify_problem, resume_route,
                                        route_paused, schema_valid)
from cfharness.provider_rpc import HUMAN_ONLY_PROVIDER, MUTATING_PROVIDER, qualify_text
from m3_fake import ScriptedRuntime


async def settle(cond, timeout=15.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.02)
        if cond():
            return True
    raise AssertionError("hết giờ chờ điều kiện")


class Script:
    def __init__(self, local="42", cloud="42"):
        self.local, self.cloud = local, cloud
        self.specs = []

    def __call__(self, spec):
        self.specs.append(spec)
        return {"text": self.local if spec.provider == "ollama" else self.cloud, "cost": 0.0 if spec.provider == "ollama" else 0.002}


def _valid_output(req):
    job = req.label.split(":", 1)[1]
    return {"graph_extract": {"facts": [{"subject": "a", "predicate": "b", "object": "c", "evidence": "d"}]},
            "eval_judge": {"score": 0.9, "pass": True, "reason": "ok"},
            "curator": {"merge": True, "keep": "deploy-staging", "reason": "same"},
            "review": {"operations": [{"action": "add", "text": "x"}]},
            "classify": {"category": "infra", "confidence": 0.8}}[job]


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(script=None, oneshot=None, **cfg):
        rt = ScriptedRuntime(script or Script())
        rt.oneshot_results = oneshot or _valid_output
        h = Hub(hub_home, runtime=rt)
        h.config.set("tasks.tick_s", 0.05)
        h.config.set("runtime.ollama.enabled", True)
        h.config.set("runtime.ollama.fallback", True)  # mặc định TẮT (2026-12-03) — các ca đối chứng cần fallback bật
        h.config.set("eval.run_timeout_s", 20)
        for k, v in cfg.items():
            h.config.set(k, v)
        h.start()
        hubs.append(h)
        return h, rt

    yield _make
    for h in hubs:
        h.runs.shutting_down = True
        h.providers.stop()
        h.fallback.stop()
        h.qualify.stop()
        h.auto_resume.stop()
        h.store.close()


def _agent(h, aid="loc", **kw):
    h.agents.create({"id": aid, "name": aid, "provider": "ollama", **kw})
    h.evals.golden.add({"agent_id": aid, "title": "sáu nhân bảy", "prompt": "what is 6*7?", "checker": {"kind": "regex", "pattern": r"\b42\b"}},
                       created_by="user:cli")


async def _qualify(h, **kw):
    job = h.qualify.start(**kw)
    await settle(lambda: not h.qualify.running(), timeout=30)
    return job, h.qualify.results(1)[0]


def events_of(h, typ):
    return [e for e in h.store.query_events(epoch=h.bus.epoch, since_seq=0) if e.type == typ]


# ============================================================================ thuần
def test_json_jobs_rotate_and_validate():
    jobs = {json_job(i)["job"] for i in range(5)}
    assert jobs == {"graph_extract", "eval_judge", "curator", "review", "classify"}
    assert json_job(0)["prompt"] != json_job(5)["prompt"]  # đoạn văn khác ở vòng sau
    j = json_job(1)
    assert schema_valid(j["schema"], {"score": 0.5, "pass": False, "reason": "r"})
    assert not schema_valid(j["schema"], {"score": 2, "pass": False, "reason": "r"}) and not schema_valid(j["schema"], None)


def test_qualify_config_validation(hub_home):
    assert qualify_problem("qualify", {"json_samples": 10, "monitor": {"enabled": False, "json_min_valid": 0.8}}) is None
    assert qualify_problem("qualify.golden_min_ratio", 1.5)
    assert qualify_problem("qualify.monitor.interval_s", 1)
    assert qualify_problem("qualify.bogus", 1)
    assert qualify_problem("qualify.monitor.enabled", "yes")
    h = Hub(hub_home, runtime=ScriptedRuntime(Script()))
    try:
        h.config.set("runtime.ollama.qualify.json_samples", 20)
        assert h.qualify.cfg()["json_samples"] == 20 and h.qualify.cfg()["monitor"]["json_window"] == 50
        with pytest.raises(ValueError):
            h.config.set("runtime.ollama.qualify.golden_runs", 99)
        from cfharness.guard.integrity import SECURITY_KEYS

        assert "runtime" in SECURITY_KEYS  # nhánh runtime (gồm runtime.ollama.qualify.*) thuộc kiểm toàn vẹn
    finally:
        h.store.close()


def test_machine_state_not_exported():
    from cfharness.hub_transfer import MACHINE_STATE

    for k in (JOB_KEY, RESULTS_KEY, PAUSE_KEY, MONITOR_KEY):
        assert k in MACHINE_STATE, k


def test_rpcs_human_only_and_audited():
    for m in ("provider.qualify", "provider.qualify_status", "provider.qualify_results", "provider.qualify_cancel", "provider.route_resume"):
        assert m in HUMAN_ONLY_PROVIDER and m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED, m
    for m in ("provider.qualify", "provider.qualify_cancel", "provider.route_resume"):
        assert m in MUTATING_PROVIDER and m in auth.all_mutating()


def test_notify_labels_and_fixed_text():
    from cfharness.notify_events import EVENT_GROUPS

    assert {"provider.route_paused", "provider.route_resumed", "provider.qualify"} <= set(EVENT_GROUPS["local_model"]["events"])
    t = format_message(make_event("provider.route_paused", None, {"route": "background", "code": "json_invalid", "evil": "<script>"}))
    assert "việc nền" in t and "JSON" in t and "<script>" not in t
    t = format_message(make_event("provider.route_paused", None, {"route": "x; rm -rf", "code": "??"}))
    assert "rm -rf" not in t
    assert "ĐẠT" in format_message(make_event("provider.qualify", None, {"state": "completed", "verdict": "pass"}))


# ============================================================================ qualify
async def test_qualify_pass_local_vs_cloud(make_hub):
    script = Script()
    h, rt = make_hub(script)
    _agent(h)
    job, r = await _qualify(h, json_samples=10, runs=2)
    assert r["status"] == "completed" and r["verdict"] == "incomplete"  # doctor bị bỏ (probe tắt) → chưa đủ, không bước nào hỏng
    checks = {c["name"]: c for c in r["checks"]}
    assert checks["doctor"]["status"] == "skipped"
    assert checks["json_valid"]["status"] == "pass" and r["json"]["valid"] == 10
    assert checks["golden_ratio"]["status"] == "pass" and r["golden"]["ratio"] == 1.0
    assert checks["tool_errors"]["status"] == "pass" and checks["p50_duration"]["status"] == "pass"
    # bước JSON: provider ollama + env provider (token Ollama, không OAuth)
    calls = rt.oneshot_calls
    assert len(calls) == 10 and all(c.provider == "ollama" and c.provider_env.get("ANTHROPIC_AUTH_TOKEN") == "ollama"
                                    and "CLAUDE_CODE_OAUTH_TOKEN" not in c.provider_env for c in calls)
    # bước golden: 2 run local (provider ollama, no_fallback) + 2 run cloud, kind eval
    runs = [dict(x) for x in h.store.conn.execute("SELECT * FROM runs WHERE kind='eval'")]
    loc = [x for x in runs if x["provider"] == "ollama"]
    cl = [x for x in runs if (x["provider"] or "cloud") == "cloud"]
    assert len(loc) == 2 and len(cl) == 2
    assert all(json.loads(x["run_opts"]).get("no_fallback") for x in loc)
    assert [sp.model for sp in script.specs if sp.provider == "ollama"] == ["qwen2.5:14b"] * 2
    ev = h.store.conn.execute("SELECT kind, status FROM eval_runs").fetchall()
    assert [tuple(x) for x in ev] == [("qualify", "qualify_passed")]
    states = [e.payload["state"] for e in events_of(h, "provider.qualify")]
    assert states == ["started", "completed"]
    assert h.qualify.job()["status"] == "completed" and "audit" and any(
        x["kind"] == "provider.qualify_result" for x in h.audit.query(limit=50))
    assert "golden" in qualify_text(r).lower() or "Golden" in qualify_text(r)
    # không cache lẫn với eval gate: biến thể qualify_* không phải baseline
    assert {x[0] for x in h.store.conn.execute("SELECT variant FROM eval_results")} == {"qualify_local", "qualify_cloud"}


async def test_qualify_fail_on_golden_and_json(make_hub):
    n = {"i": 0}

    def half(req):
        n["i"] += 1
        return _valid_output(req) if n["i"] % 2 else {"wrong": True}

    h, rt = make_hub(Script(local="I do not know", cloud="42"), oneshot=half)
    _agent(h)
    _, r = await _qualify(h, json_samples=10, runs=1)
    checks = {c["name"]: c for c in r["checks"]}
    assert r["verdict"] == "fail"
    assert checks["json_valid"]["status"] == "fail" and r["json"]["valid_rate"] == 0.5
    assert checks["golden_ratio"]["status"] == "fail" and r["golden"]["ratio"] == 0.0


async def test_local_runs_never_fall_back_to_cloud(make_hub):
    """Cầu dao mở / Ollama coi là hỏng: run local của qualify vẫn là run ollama (số đo phải là của model local)."""
    h, _ = make_hub()
    _agent(h)
    agent = h.store.get_agent("loc")
    for i in range(3):
        h.fallback.breaker.record({"id": f"x{i}", "fail_code": "provider_unavailable"})
    assert h.fallback.breaker.state()["state"] == "open"
    prov, model, opts, info = h.fallback.at_submit(agent, "ollama", "qwen2.5:14b", {"no_fallback": True}, resume_session_id=None,
                                                   parent_run_id=None, task_id=None, team_id=None, fallback=None, kind="eval")
    assert prov == "ollama" and info is None
    prov2, *_ = h.fallback.at_submit(agent, "ollama", "qwen2.5:14b", {}, resume_session_id=None, parent_run_id=None, task_id=None,
                                     team_id=None, fallback=None, kind="adhoc")
    assert prov2 == "cloud"  # đối chứng: run thường thì fallback


async def test_local_only_agent_skips_cloud_baseline(make_hub):
    h, _ = make_hub()
    _agent(h, data_policy="local_only")
    _, r = await _qualify(h, json_samples=0, runs=2)
    a = r["golden"]["agents"][0]
    assert a["local_only"] and a["cloud_mean"] is None and r["golden"]["absolute_only"]
    assert not [x for x in h.store.conn.execute("SELECT provider FROM runs WHERE kind='eval'") if (x[0] or "cloud") == "cloud"]
    assert {c["name"]: c for c in r["checks"]}["golden_ratio"]["status"] == "pass"


async def test_qualify_start_guards(make_hub):
    h, _ = make_hub()
    with pytest.raises(HubError, match="không có agent"):
        h.qualify.start(agent="loc-missing")
    h.agents.create({"id": "nog", "name": "nog"})
    with pytest.raises(HubError, match="golden"):
        h.qualify.start(agent="nog")
    with pytest.raises(HubError):
        h.qualify.start(model="bad tag; rm")
    with pytest.raises(HubError):
        h.qualify.start(runs=0)
    h.config.set("runtime.ollama.enabled", False)
    with pytest.raises(HubError, match="chưa bật"):
        h.qualify.start()


async def test_no_golden_agents_is_incomplete_and_cancel(make_hub):
    h, rt = make_hub()
    _, r = await _qualify(h, json_samples=3)
    assert r["golden"]["skipped"] and r["verdict"] == "incomplete"
    # huỷ giữa chừng
    gate = asyncio.Event()
    orig = rt.oneshot

    async def blocking(req):
        await gate.wait()
        return await orig(req)

    rt.oneshot = blocking
    h.qualify.start(json_samples=5)
    await asyncio.sleep(0.05)
    h.qualify.cancel()
    await settle(lambda: not h.qualify.running())
    assert h.qualify.job()["status"] == "cancelled" and h.qualify.results(1)[0]["verdict"] == "incomplete"


def test_interrupted_job_on_restart(hub_home):
    h = Hub(hub_home, runtime=ScriptedRuntime(Script()))
    h.store.state_set(JOB_KEY, {"id": "q_x", "status": "running"})
    h.store.close()
    h2 = Hub(hub_home, runtime=ScriptedRuntime(Script()))
    try:
        assert h2.qualify.job()["status"] == "interrupted"
    finally:
        h2.store.close()


# ============================================================================ cờ tạm ngưng tuyến
async def test_route_pause_accessor_and_work_route_to_cloud(make_hub):
    h, _ = make_hub()
    _agent(h)
    h.agents.create({"id": "priv", "name": "priv", "provider": "ollama", "data_policy": "local_only"})
    before = dict(h.store.get_agent("loc"))
    assert pause_route(h, "background", "json_invalid", {"samples": 50, "valid_rate": 0.5})
    assert not pause_route(h, "background", "slot_wait")  # đã ngưng → không lặp
    assert route_paused(h, "graph_extract")["route"] == "background" and route_paused(h, "review")
    assert route_paused(h, "work") is None and route_paused(h, "adhoc") is None and route_paused(h, None) is None
    pause_route(h, "work", "outcome_gap")
    assert route_paused(h, "task")["code"] == "outcome_gap"
    # tuyến work: run session mới → cloud (fallback_code route_paused); local_only → vẫn local; cấu hình agent KHÔNG đổi
    r = h.runs.submit("loc", "hi")
    assert r["provider"] == "cloud" and r["run_opts"]["fallback_code"] == "route_paused"
    r2 = h.runs.submit("priv", "hi")
    assert r2["provider"] == "ollama"
    assert dict(h.store.get_agent("loc")) == before
    assert [e.payload["route"] for e in events_of(h, "provider.route_paused")] == ["background", "work"]
    assert any(x["kind"] == "provider.route_pause" and x["actor"] == "hub" for x in h.audit.query(limit=50))
    assert sorted(resume_route(h, every=True)) == ["background", "work"]
    assert route_paused(h, "graph_extract") is None and len(events_of(h, "provider.route_resumed")) == 2
    r3 = h.runs.submit("loc", "hi again")
    assert r3["provider"] == "ollama"


def _run(h, *, provider="ollama", kind="adhoc", status="completed", outcome=None, ago_s=60, wait_s=1, fail_code=None, run_opts=None,
         reverted=False):
    now = datetime.now(timezone.utc)
    q = now - timedelta(seconds=ago_s + wait_s)
    st = now - timedelta(seconds=ago_s)
    iso = lambda d: d.isoformat().replace("+00:00", "Z")  # noqa: E731
    h.store.insert_run({"id": "r_" + uuid.uuid4().hex[:10], "agent_id": "loc", "kind": kind, "prompt": "x", "status": status,
                        "outcome": outcome or status, "queued_at": iso(q), "started_at": iso(st), "ended_at": iso(now - timedelta(seconds=ago_s - 1)),
                        "provider": provider, "fail_code": fail_code, "run_opts": run_opts,
                        "reverted_at": iso(now) if reverted else None})


async def test_monitor_rules_pause_and_respect_resume(make_hub):
    h, _ = make_hub()
    _agent(h)
    assert h.qualify.check_live() == []  # chưa có số liệu
    # (1) JSON job nền: 12/25 lỗi → background
    for i in range(25):
        _run(h, kind="graph_extract", status="failed" if i < 12 else "completed")
    for i in range(10):  # lỗi provider không tính là JSON hỏng
        _run(h, kind="eval_judge", status="failed", fail_code="provider_unavailable")
    fired = h.qualify.check_live()
    assert [(f["route"], f["code"]) for f in fired] == [("background", "json_invalid")]
    snap = h.store.state_get(MONITOR_KEY)
    assert snap["json"]["samples"] == 25
    # bật lại → số liệu cũ không tính nữa
    resume_route(h, "background")
    assert h.qualify.check_live() == []


async def test_monitor_outcome_gap_fallback_and_slot_wait(make_hub):
    h, _ = make_hub()
    _agent(h)
    for i in range(10):
        _run(h, provider="ollama", status="failed" if i < 4 else "completed")  # 40 % hỏng
        _run(h, provider="cloud", status="completed", reverted=i == 0)  # 10 %
    fired = {(f["route"], f["code"]) for f in h.qualify.check_live()}
    assert ("work", "outcome_gap") in fired
    # fallback: 10 run fallback / 20 run local hôm nay → 33 % > 30 % → all
    for _ in range(10):
        _run(h, provider="cloud", kind="adhoc", run_opts={"fallback_from": "ollama", "fallback_code": "provider_unavailable"})
    for _ in range(10):  # route_paused không tính (không tự nuôi luật)
        _run(h, provider="cloud", kind="adhoc", run_opts={"fallback_from": "ollama", "fallback_code": "route_paused"})
    fired = {(f["route"], f["code"]) for f in h.qualify.check_live()}
    assert ("all", "fallback_rate") in fired
    resume_route(h, every=True)
    # chờ slot: 6 run chờ 40 phút → background
    for _ in range(6):
        _run(h, provider="ollama", kind="graph_extract", wait_s=2400)
    fired = {(f["route"], f["code"]) for f in h.qualify.check_live()}
    assert ("background", "slot_wait") in fired


async def test_monitor_disabled_and_regression_listener(make_hub):
    h, _ = make_hub()
    _agent(h)
    h.agents.create({"id": "cl", "name": "cl"})
    h.publish(make_event("regression.detected", "cl", {"source": "regression_monitor"}))
    assert route_paused(h, "work") is None  # agent cloud: không liên quan
    h.publish(make_event("regression.detected", "loc", {"source": "regression_monitor"}))
    assert route_paused(h, "work")["code"] == "regression"
    resume_route(h, every=True)
    h.config.set("runtime.ollama.qualify.monitor.enabled", False)
    for i in range(25):
        _run(h, kind="graph_extract", status="failed")
    assert h.qualify.check_live() == []


def test_monitor_loop_skips_while_quiesced():
    import inspect

    from cfharness.provider_qualify import Qualifier

    assert "export_quiesced(" in inspect.getsource(Qualifier._loop)


# ============================================================================ RPC + CLI
@pytest.fixture
async def dmn(hub_home):
    from m7_fake import close, make_daemon

    d = await make_daemon(hub_home)
    d.hub.runs.runtime().oneshot_results = _valid_output
    yield d
    d.hub.providers.stop()
    d.hub.fallback.stop()
    d.hub.qualify.stop()
    await close(d)


async def test_rpc_qualify_and_route_resume_audited(dmn):
    from m7_fake import rpc

    d = dmn
    with pytest.raises(HubError, match="chưa bật"):
        await rpc(d, "provider.qualify", {})
    await rpc(d, "provider.enable")
    job = await rpc(d, "provider.qualify", {"json_samples": 2, "golden": False})
    assert job["status"] == "running"
    await settle(lambda: not d.hub.qualify.running())
    st = await rpc(d, "provider.qualify_status")
    assert st["running"] is False and st["last"]["verdict"] == "incomplete"
    res = await rpc(d, "provider.qualify_results", {"limit": 1})
    assert res["results"][0]["json"]["valid"] == 2
    with pytest.raises(HubError):
        await rpc(d, "provider.qualify", {"runs": "3"})
    pause_route(d.hub, "work", "manual", auto=False)
    s = await rpc(d, "provider.status")
    assert "work" in s["qualify"]["pauses"]
    r = await rpc(d, "provider.route_resume", {"route": "work"})
    assert r["resumed"] == ["work"]
    with pytest.raises(HubError):
        await rpc(d, "provider.route_resume", {"route": "nope"})
    pause_route(d.hub, "background", "manual", auto=False)
    await rpc(d, "provider.enable")  # bật model local = bật lại mọi tuyến
    assert route_paused(d.hub, "graph_extract") is None
    kinds = [x["kind"] for x in d.hub.audit.query(limit=200)]
    assert "provider.qualify" in kinds and "provider.route_resume" in kinds


def test_cli_parsers():
    import argparse

    from cfharness.provider_rpc import add_parsers

    root = argparse.ArgumentParser()
    sub = root.add_subparsers()
    add_parsers(sub, argparse.ArgumentParser(add_help=False))
    a = root.parse_args(["provider", "qualify", "--model", "qwen3:8b", "--runs", "2", "--json-samples", "0", "--agent", "x", "--no-golden"])
    assert a.model == "qwen3:8b" and a.runs == 2 and a.json_samples == 0 and a.no_golden
    assert root.parse_args(["provider", "route-resume"]).route == "*"
    root.parse_args(["provider", "qualify-status"])
    root.parse_args(["provider", "qualify-cancel"])


# ============================================================================ web
@pytest.fixture
async def web(hub_home):
    from cfharness.runtime import FakeRuntime
    from test_web import ISOLATED, _start, _stop

    e = await _start(hub_home, FakeRuntime(ISOLATED))
    await e.login()
    yield e
    await _stop(e)


async def test_web_qualify_page_and_actions(web):
    e = web
    e.hub.config.set("runtime.ollama.enabled", True)
    e.hub.store.state_set(RESULTS_KEY, [{"id": "q_1", "model": "qwen2.5:14b", "verdict": "fail", "finished_at": "2026-11-30T00:00:00Z",
                                         "checks": [{"name": "golden_ratio", "value": 0.5, "threshold": 0.9, "status": "fail", "detail": "<b>x</b>"}],
                                         "golden": {"agents": [{"agent_id": "loc", "local_mean": 0.4, "cloud_mean": 0.8, "ratio": 0.5,
                                                                "tasks": [{"id": "g1", "title": "<script>t</script>", "local": 0.4, "cloud": 0.8,
                                                                           "n_local": 3, "n_cloud": 3}]}]}, "cost_usd": 0.01}])
    pause_route(e.hub, "background", "json_invalid", {"samples": 50})
    r = await e.client.get("/partials/provider")
    assert "KHÔNG ĐẠT" in r.text and "/provider/qualify" in r.text and "Tạm ngưng model local cho việc nền" in r.text
    r = await e.client.get("/provider/qualify")
    assert r.status_code == 200 and "Chạy qualify" in r.text and "Golden: điểm local / cloud" in r.text
    assert "<script>t</script>" not in r.text and "&lt;script&gt;" in r.text  # autoescape
    r = await e.post("/do/provider_qualify", {"json_samples": "1", "no_golden": "1", "next": "/provider/qualify"})
    assert r.status_code == 200 and "Chạy qualify model local" in r.text  # xác nhận, chưa chạy
    assert not e.hub.qualify.running() and not e.hub.qualify.job()
    r = await e.post("/do/provider_route_resume", {"route": "background", "confirm": "yes"})
    assert r.status_code == 303 and route_paused(e.hub, "graph_extract") is None
    r = await e.post("/do/provider_route_resume", {"route": "evil", "confirm": "yes"})
    assert route_paused(e.hub, "graph_extract") is None
    chans = [x.get("channel") for x in e.hub.audit.query(limit=100) if x["kind"] == "provider.route_resume"]
    assert chans and all(c == "web" for c in chans)


# ============================================================================ selftest --provider ollama (§4.6 bước 4)
def test_selftest_provider_ollama_config(tmp_path):
    import yaml

    from cfharness import selftest as st

    opts = st.Options(provider="ollama", ollama_base_url="http://127.0.0.1:11434", ollama_model="qwen2.5:14b", ollama_min_context=16384)
    st.write_config(tmp_path, opts, tmp_path)
    cfg = yaml.safe_load((tmp_path / "config.yaml").read_text())
    oc = cfg["runtime"]["ollama"]
    assert oc["enabled"] is True and oc["fallback"] is False and oc["min_context_by_model"] == {"qwen2.5:14b": 16384}
    a = st.agent_config(opts)
    assert a["provider"] == "ollama" and a["model"] == "qwen2.5:14b"
    cloud = st.Options()
    st.write_config(tmp_path, cloud, tmp_path)
    assert "ollama" not in yaml.safe_load((tmp_path / "config.yaml").read_text())["runtime"]
    assert "provider" not in st.agent_config(cloud)
