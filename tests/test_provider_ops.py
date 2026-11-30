"""plan-local-models PR2 — vận hành provider ollama: tách cổng cloud khỏi run local, ngân sách, trần đồng thời theo provider,
sức khoẻ Ollama (provider_health.py) + fail nhanh có `fail_code`, phát hiện cắt prompt, oneshot ghi usage, takeover cùng provider, doctor.

Không gọi `claude` thật (ScriptedRuntime / claude giả), không chạm Ollama thật: server giả `tests/fake_ollama.py` (cổng ngẫu nhiên trên
127.0.0.1). Bộ test chung tắt probe (`CFHARNESS_PROVIDER_PROBE=off`, conftest) — test cần probe bật lại bằng fixture `probe_on`.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from cfharness.claude_adapter import ClaudeStreamAdapter
from cfharness.errors import Blocked
from cfharness.hub import Hub
from cfharness.provider_health import probe_sync
from fake_ollama import FakeOllama
from m3_fake import ScriptedRuntime


async def settle(cond, timeout=6.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.02)
        if cond():
            return True
    raise AssertionError("hết giờ chờ điều kiện")


async def drain(hub, rt, runs, timeout=10.0):
    """Thả mọi run đang giữ (kể cả run vừa khởi chạy sau khi slot trống) tới khi cả lô kết thúc."""
    async def _all():
        while True:
            rt.release()
            if all((hub.store.get_run(r["id"]) or {}).get("status") not in ("queued", "running") for r in runs):
                return
            await asyncio.sleep(0.03)
    await asyncio.wait_for(_all(), timeout)


@pytest.fixture
def fake_ollama():
    f = FakeOllama(loaded_ctx=32768)
    yield f
    f.close()


@pytest.fixture
def probe_on(monkeypatch):
    monkeypatch.delenv("CFHARNESS_PROVIDER_PROBE", raising=False)


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(script=None, *, base_url=None, **cfg):
        rt = ScriptedRuntime(script or (lambda spec: {"text": "ok"}))
        h = Hub(hub_home, runtime=rt)
        h.config.set("tasks.tick_s", 0.05)
        h.config.set("runtime.ollama.enabled", True)
        if base_url:
            h.config.set("runtime.ollama.base_url", base_url)
        for k, v in cfg.items():
            h.config.set(k, v)
        h.start()
        hubs.append(h)
        return h, rt

    yield _make
    for h in hubs:
        h.runs.shutting_down = True
        h.providers.stop()
        h.auto_resume.stop()
        h.store.close()


def events_of(hub, typ):
    return [e for e in hub.store.query_events(epoch=hub.bus.epoch, since_seq=0) if e.type == typ]


# ---------------------------------------------------------------------------- cổng cloud không chặn run local
async def test_auth_block_blocks_cloud_not_ollama(make_hub):
    hub, _ = make_hub()
    hub.agents.create({"id": "cl", "name": "C"})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    hub.store.state_set("auth_block", {"message": "Not logged in · Please run /login", "at": "x"})
    with pytest.raises(Blocked, match="chưa đăng nhập"):
        hub.runs.submit("cl", "việc cloud")
    run = hub.runs.submit("loc", "việc local")
    final = await hub.runs.wait(run["id"], 10)
    assert final["outcome"] == "completed" and final["provider"] == "ollama"


def _mk_team(hub, worker_provider="ollama"):
    hub.agents.create({"id": "w", "name": "w", "role": "worker", "description": "work", "provider": worker_provider})
    hub.agents.create({"id": "c", "name": "c", "role": "worker", "description": "cloud work"})
    hub.teams.create({"id": "t", "name": "T", "charter": "c", "policies": {},
                      "members": [{"agent_id": "w", "role": "worker"}, {"agent_id": "c", "role": "worker"}]})


def _close_gate(hub):
    until = datetime.now(timezone.utc) + timedelta(hours=2)
    hub.dispatcher._close_gate(until, source="test", account=hub.dispatcher.active_account())


async def test_cloud_rate_limit_gate_does_not_stop_ollama_task(make_hub):
    hub, rt = make_hub()
    _mk_team(hub)
    _close_gate(hub)
    t_cloud = hub.tasks.create({"team": "t", "assignee": "c", "title": "cloud", "body": "x"})
    t_loc = hub.tasks.create({"team": "t", "assignee": "w", "title": "local", "body": "y"})
    await settle(lambda: hub.tasks.row(t_loc["id"])["status"] == "done")
    run = hub.store.get_run(hub.tasks.row(t_loc["id"])["current_run_id"] or hub.store.list_runs(agent_id="w", limit=1)[0]["id"])
    assert run["provider"] == "ollama"
    c = hub.tasks.row(t_cloud["id"])
    assert c["status"] == "ready" and c["wait_reason"] == "rate_limit_reset"  # task cloud vẫn chờ hạn mức reset
    assert not hub.store.list_runs(agent_id="c", limit=5)


async def test_cloud_throttle_does_not_limit_ollama_concurrency(make_hub):
    hub, rt = make_hub(lambda spec: {"hold": True}, **{"runtime.ollama.max_concurrent": 2, "ratelimit.throttle_concurrency": 1})
    hub.agents.create({"id": "cl", "name": "C"})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    hub.store.state_set("rate_limit", {"throttled": True})
    c1, c2 = hub.runs.submit("cl", "a"), hub.runs.submit("cl", "b")
    l1, l2 = hub.runs.submit("loc", "a"), hub.runs.submit("loc", "b")
    await settle(lambda: {r for r in hub.runs.active} >= {c1["id"], l1["id"], l2["id"]})
    assert c2["id"] not in hub.runs.active  # throttle cloud = 1 run cloud
    assert hub.runs.queue_wait.get(c2["id"]) == "rate_limit"
    await drain(hub, rt, [c1, c2, l1, l2])


# ---------------------------------------------------------------------------- ngân sách
async def test_budget_untouched_by_ollama(make_hub):
    hub, _ = make_hub(lambda spec: {"hold": True}, **{"budget.hub_usd_per_day": 1.0, "runtime.ollama.max_concurrent": 3})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama", "limits": {"budget_usd_per_day": 0.5, "max_budget_usd_per_run": 2}})
    hub.agents.create({"id": "cl", "name": "C", "limits": {"max_budget_usd_per_run": 0.4}})
    r = hub.runs.submit("loc", "việc local")
    assert r["max_budget_usd"] is None  # không trần --max-budget-usd, không giữ chỗ ngân sách
    assert hub.runs.reserved_budget("hub", "hub") == 0
    c = hub.runs.submit("cl", "việc cloud")
    assert c["max_budget_usd"] == 0.4 and hub.runs.reserved_budget("hub", "hub") == pytest.approx(0.4)
    await drain(hub, hub.runs._runtime, [r, c])
    assert hub.store.get_run(r["id"])["cost_usd"] == 0
    # hết ngân sách ngày toàn hub: cloud bị chặn, local vẫn chạy
    hub.store.conn.execute("UPDATE runs SET cost_usd=5 WHERE id=?", (c["id"],))
    with pytest.raises(Blocked):
        hub.runs.submit("cl", "nữa")
    r2 = hub.runs.submit("loc", "local vẫn chạy")
    await drain(hub, hub.runs._runtime, [r2])
    assert hub.store.get_run(r2["id"])["outcome"] == "completed"


def test_adapter_local_cost_is_zero():
    lines = [
        {"type": "system", "subtype": "init", "session_id": "s", "model": "qwen2.5:14b", "tools": [], "mcp_servers": []},
        {"type": "stream_event", "session_id": "s", "event": {"type": "message_start", "message": {"model": "qwen2.5:14b",
                                                                                              "usage": {"input_tokens": 9000}}}},
        {"type": "stream_event", "session_id": "s", "event": {"type": "message_delta", "usage": {"output_tokens": 400}}},
    ]
    cloud, local = ClaudeStreamAdapter("a", "r"), ClaudeStreamAdapter("a", "r", local_cost=True)
    for ad in (cloud, local):
        for ln in lines:
            ad.feed(json.dumps(ln))
    assert cloud.estimated_cost_usd() > 0 and local.estimated_cost_usd() == 0  # model lạ không còn tính theo giá sonnet
    assert local.call_inputs == [9000]
    evs = local.feed(json.dumps({"type": "result", "subtype": "success", "session_id": "s", "total_cost_usd": 0.9,
                                 "usage": {"input_tokens": 9000, "output_tokens": 400}, "modelUsage": {"qwen2.5:14b": {"costBasis": "unknown"}}}))
    ticks = [e for e in evs if e.type == "usage.tick"]
    done = [e for e in evs if e.type == "run.completed"][0]
    assert ticks[0].payload["cost_usd"] == 0 and done.payload["cost_usd"] == 0 and done.payload["cost_basis"] == "local"


# ---------------------------------------------------------------------------- trần đồng thời + external_busy
async def test_ollama_concurrency_cap_provider_busy(make_hub):
    hub, rt = make_hub(lambda spec: {"hold": True})  # mặc định max_concurrent = 1 (Ollama dùng chung cả máy)
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    hub.agents.create({"id": "cl", "name": "C"})
    a, b = hub.runs.submit("loc", "a"), hub.runs.submit("loc", "b")
    c = hub.runs.submit("cl", "cloud không bị trần Ollama chặn")
    # chờ cả cổng giữ của runtime giả: run vào `active` trước khi `start()` tạo cổng → release sớm sẽ rơi vào khoảng trống
    await settle(lambda: a["id"] in hub.runs.active and c["id"] in hub.runs.active and a["id"] in rt.gates)
    assert b["id"] not in hub.runs.active and hub.runs.queue_wait[b["id"]] == "provider_busy"
    rt.release(a["id"])
    await settle(lambda: b["id"] in hub.runs.active)
    await drain(hub, rt, [a, b, c])


async def test_external_busy_only_for_other_model(make_hub, fake_ollama, probe_on):
    hub, rt = make_hub(lambda spec: {"hold": True}, base_url=fake_ollama.base_url)
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    # model của TA đang nạp (do hub khác / job khác nạp — cùng tên) → không bận
    await hub.providers.probe()
    assert not hub.providers.external_busy("qwen2.5:14b")
    # model KHÁC nạp, của ta không → external_busy; model embedding bị bỏ qua
    fake_ollama.loaded = [{"name": "nomic-embed-text:latest", "context_length": 2048, "family": "nomic-bert"}]
    await hub.providers.probe()
    assert not hub.providers.external_busy("qwen2.5:14b")
    fake_ollama.loaded = [{"name": "llama3:8b", "context_length": 8192}]
    await hub.providers.probe()
    assert hub.providers.external_busy("qwen2.5:14b")
    r = hub.runs.submit("loc", "chờ model khác thôi nạp")
    await asyncio.sleep(0.2)
    assert r["id"] not in hub.runs.active and hub.runs.queue_wait[r["id"]] == "external_busy"
    fake_ollama.loaded = [{"name": "qwen2.5:14b", "context_length": 32768}]
    await hub.providers.probe()  # trạng thái đổi → hàng đợi được đánh thức
    await settle(lambda: r["id"] in hub.runs.active)
    await rt.release_held(r["id"])
    await hub.runs.wait(r["id"], 10)


async def test_external_busy_has_max_wait(make_hub, fake_ollama, probe_on):
    hub, rt = make_hub(base_url=fake_ollama.base_url, **{"runtime.ollama.external_busy_max_wait_s": 0})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    fake_ollama.loaded = [{"name": "llama3:8b", "context_length": 8192}]
    await hub.providers.probe()
    r = hub.runs.submit("loc", "không kẹt mãi")
    assert (await hub.runs.wait(r["id"], 10))["outcome"] == "completed"


async def test_dispatcher_ollama_provider_busy_wait_reason(make_hub):
    hub, rt = make_hub(lambda spec: {"hold": True})
    _mk_team(hub)
    hub.agents.create({"id": "solo", "name": "solo", "provider": "ollama"})
    hold = hub.runs.submit("solo", "giữ slot Ollama")
    await settle(lambda: hold["id"] in hub.runs.active)
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "local", "body": "y"})
    await settle(lambda: hub.tasks.row(t["id"])["wait_reason"] == "provider_busy")
    await drain(hub, rt, [hold])
    await settle(lambda: hub.tasks.row(t["id"])["status"] in ("running", "done"))

    async def _done():
        while hub.tasks.row(t["id"])["status"] != "done":
            rt.release()
            await asyncio.sleep(0.03)
    await asyncio.wait_for(_done(), 10)


# ---------------------------------------------------------------------------- sức khoẻ + fail nhanh
def test_probe_sync_reads_only(fake_ollama):
    h = probe_sync(fake_ollama.base_url, ["qwen2.5:14b", "nope:1b"])
    assert h["status"] == "up" and h["version"] == "0.30.11"
    assert h["models"]["qwen2.5:14b"] == {"present": True, "tools": True, "remote": False, "max_context": 32768}
    assert h["models"]["nope:1b"] == {"present": False}
    assert h["loaded"] == [{"name": "qwen2.5:14b", "context_length": 32768, "embed": False}]
    paths = {c.split(" ", 1)[1] for c in fake_ollama.calls}
    assert paths <= {"/api/version", "/api/tags", "/api/ps", "/api/show"}  # không bao giờ gọi model


async def test_health_down_fails_fast_with_fail_code(make_hub, fake_ollama, probe_on):
    # fallback tắt: PR2 fail nhanh (PR3 bật fallback → run cloud mới, xem tests/test_provider_fallback.py)
    hub, rt = make_hub(base_url=fake_ollama.base_url, **{"runtime.ollama.fallback": False})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    fake_ollama.down = True
    # chưa có kết quả probe → submit nhận; probe theo nhu cầu lúc spawn → failed ngay với fail_code
    r = hub.runs.submit("loc", "việc")
    final = await hub.runs.wait(r["id"], 10)
    assert final["outcome"] == "failed" and final["fail_code"] == "provider_unavailable"
    assert "không phản hồi" in final["error"]
    assert not rt.specs  # không spawn
    assert events_of(hub, "provider.down")
    # kết quả còn mới → submit từ chối ngay (Blocked + fail_code), không xếp hàng
    with pytest.raises(Blocked) as ei:
        hub.runs.submit("loc", "việc 2")
    assert ei.value.data["fail_code"] == "provider_unavailable"
    fake_ollama.down = False
    await hub.providers.probe()
    assert events_of(hub, "provider.up")
    r3 = hub.runs.submit("loc", "đã hồi phục")
    assert (await hub.runs.wait(r3["id"], 10))["outcome"] == "completed"


@pytest.mark.parametrize("setup,code", [
    (lambda f: f.models.clear(), "model_not_found"),
    (lambda f: f.models["qwen2.5:14b"].update(tools=False), "model_unsupported"),
    (lambda f: f.models["qwen2.5:14b"].update(remote=True), "model_unsupported"),
    (lambda f: setattr(f, "loaded", [{"name": "qwen2.5:14b", "context_length": 16384}]), "context_too_small"),
])
async def test_health_model_problems(make_hub, fake_ollama, probe_on, setup, code):
    hub, rt = make_hub(base_url=fake_ollama.base_url, **{"runtime.ollama.fallback": False})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    setup(fake_ollama)
    r = hub.runs.submit("loc", "việc")
    final = await hub.runs.wait(r["id"], 10)
    assert final["outcome"] == "failed" and final["fail_code"] == code, final["error"]
    assert not rt.specs


async def test_min_context_by_model_allows_shared_16k(make_hub, fake_ollama, probe_on):
    """Máy chung: server đặt OLLAMA_CONTEXT_LENGTH=16384 (khớp job khác) → người hạ ngưỡng cho đúng model đó."""
    hub, rt = make_hub(base_url=fake_ollama.base_url, **{"runtime.ollama.min_context_by_model": {"qwen2.5:14b": 16384}})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    fake_ollama.loaded = [{"name": "qwen2.5:14b", "context_length": 16384}]
    r = hub.runs.submit("loc", "việc")
    assert (await hub.runs.wait(r["id"], 10))["outcome"] == "completed"
    # bộ tool gọn mặc định cho run ollama
    assert rt.specs[r["id"]].tool_policy["tools"] == ["Read", "Grep", "Glob", "Edit", "Write", "Bash"]


async def test_probe_off_never_blocks(make_hub):
    """Bộ test chung: probe tắt → health chưa biết → không chặn (lỗi thật vẫn ra fail_code từ adapter)."""
    hub, _ = make_hub(base_url="http://127.0.0.1:9")
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    assert not hub.providers.enabled()
    r = hub.runs.submit("loc", "việc")
    assert (await hub.runs.wait(r["id"], 10))["outcome"] == "completed"


# ---------------------------------------------------------------------------- cắt prompt
async def test_context_truncation_detected(make_hub, fake_ollama, probe_on):
    fake_ollama.loaded = [{"name": "qwen2.5:14b", "context_length": 4096}]
    hub, _ = make_hub(lambda spec: {"stream_usage": {"input": 2050, "output": 3}}, base_url=fake_ollama.base_url,
                      **{"runtime.ollama.min_context": 2048})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    r = hub.runs.submit("loc", "prompt dài")
    await hub.runs.wait(r["id"], 10)
    await settle(lambda: events_of(hub, "provider.context_truncated"))
    ev = events_of(hub, "provider.context_truncated")[0]
    assert ev.run_id == r["id"] and ev.payload["input_tokens"] == 2050 and ev.payload["context"] == 4096
    assert "OLLAMA_CONTEXT_LENGTH" in ev.payload["hint"]
    assert hub.store.state_get("providers.health")["ollama"]["truncated"]["run_id"] == r["id"]


async def test_no_truncation_event_for_normal_prompt(make_hub, fake_ollama, probe_on):
    hub, _ = make_hub(lambda spec: {"stream_usage": {"input": 9000, "output": 3}}, base_url=fake_ollama.base_url)
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    r = hub.runs.submit("loc", "prompt thường")
    await hub.runs.wait(r["id"], 10)
    await asyncio.sleep(0.3)
    assert not events_of(hub, "provider.context_truncated")


# ---------------------------------------------------------------------------- oneshot usage + takeover
def test_oneshot_usage_whitelist():
    from cfharness.runtime.claude_cli import oneshot_usage

    assert oneshot_usage({"usage": {"input_tokens": 12, "output_tokens": 3, "server_tool_use": {"x": 1}, "service_tier": "std"}}) == \
        {"input_tokens": 12, "output_tokens": 3}
    assert oneshot_usage({}) == {}


async def test_judge_records_usage(hub_home, monkeypatch):
    from cfharness.evals import judge as J
    from cfharness.runtime.base import OneShotResult

    hub = Hub(hub_home)
    hub.start()
    try:
        hub.agents.create({"id": "a", "name": "a"})

        class RT:
            def __init__(self, *a, **k):
                pass

            async def oneshot(self, req):
                return OneShotResult(True, {"score": 1, "pass": True, "reason": "ok"}, 0.01, 5, usage={"input_tokens": 50, "output_tokens": 7})

        monkeypatch.setattr("cfharness.runtime.ClaudeCliRuntime", RT)
        await J.judge(hub, agent_id="a", spec={"rubric": "r", "pass_threshold": 0.5}, prompt="p", output_text="o", budget_usd=None)
        row = [r for r in hub.store.list_runs(agent_id="a", limit=5) if r["kind"] == "eval_judge"][0]
        assert row["usage"] == {"input_tokens": 50, "output_tokens": 7}
    finally:
        hub.store.close()


async def test_takeover_env_for_ollama_session(make_hub, monkeypatch):
    from cfharness.tui import takeover

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "env-oauth-SECRET")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://evil.example")
    hub, _ = make_hub()
    hub.secrets.set("CLAUDE_CODE_OAUTH_TOKEN", "hub-oauth-SECRET")
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    r = hub.runs.submit("loc", "việc")
    await hub.runs.wait(r["id"], 10)
    info = takeover.prepare(hub, r["id"])
    assert info["provider"] == "ollama"
    assert info["argv"][info["argv"].index("--model") + 1] == "qwen2.5:14b"
    env = takeover.takeover_env(info, hub.paths)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and "SECRET" not in json.dumps(env)
    assert env["ANTHROPIC_AUTH_TOKEN"] == "ollama" and env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:11434"
    # session cloud: như cũ (token OAuth của hub)
    hub.agents.create({"id": "cl", "name": "C"})
    rc = hub.runs.submit("cl", "việc cloud")
    await hub.runs.wait(rc["id"], 10)
    info_c = takeover.prepare(hub, rc["id"])
    assert info_c["provider"] == "cloud" and info_c["provider_env"] == {}
    assert takeover.takeover_env(info_c, hub.paths)["CLAUDE_CODE_OAUTH_TOKEN"] == "hub-oauth-SECRET"


# ---------------------------------------------------------------------------- doctor
def test_doctor_ollama_section(hub_home, fake_ollama, probe_on):
    from cfharness import hub_doctor
    from cfharness.config import HubConfig

    cfg = HubConfig(hub_home.config)
    cfg.set("runtime.ollama.enabled", True)
    cfg.set("runtime.ollama.base_url", fake_ollama.base_url)
    fake_ollama.loaded = [{"name": "qwen2.5:14b", "context_length": 16384}, {"name": "llama3:8b", "context_length": 8192}]
    rep = hub_doctor.run(hub_home, probe=True)
    by = {c["id"]: c for c in rep["checks"]}
    assert by["ollama"]["ok"] and "0.30.11" in by["ollama"]["detail"]
    assert by["ollama_model"]["ok"]
    assert not by["ollama_ctx"]["ok"] and "OLLAMA_CONTEXT_LENGTH" in by["ollama_ctx"]["fix"]
    assert by["ollama_shared"]["level"] == "warning" and "llama3:8b" in by["ollama_shared"]["detail"]
    # không --probe, daemon chưa probe → chỉ cảnh báo "chưa có kết quả" (RPC hub.doctor không probe mạng)
    rep2 = hub_doctor.run(hub_home)
    assert {c["id"]: c for c in rep2["checks"]}["ollama"]["level"] == "warning"


def test_authenticated_probe(fake_ollama, tmp_path):
    from cfharness.provider_health import probe_configured
    from cfharness.secrets import SecretStore

    cfg = {"base_url": fake_ollama.base_url, "require_api_key": True}
    store = SecretStore(tmp_path / "secrets")
    tags = ["qwen2.5:14b"]
    fake_ollama.required_key = "test-probe-token"
    assert probe_configured(cfg, tags, store)["status"] == "down"
    assert not fake_ollama.calls
    store.set("OLLAMA_API_KEY", "incorrect")
    assert probe_configured(cfg, tags, store)["error"] == "HTTP 401"
    store.set("OLLAMA_API_KEY", fake_ollama.required_key)
    fake_ollama.version = fake_ollama.required_key  # endpoint phản chiếu khoá trong metadata
    result = probe_configured(cfg, tags, store)
    assert result["models"][tags[0]]["tools"]
    assert fake_ollama.required_key not in str(result)
