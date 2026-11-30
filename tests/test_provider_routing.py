"""plan-local-models PR4 — định tuyến việc nền sang model local + hàng đợi slot P2 (provider_routing.py).

Không gọi `claude` thật (runtime oneshot giả / ScriptedRuntime), không chạm Ollama thật (probe tắt trong bộ test chung). Ca đỏ → xanh:
từng loại việc nền đi đúng provider; nguồn local_only không bao giờ cloud (local hoặc bỏ lượt); cloud bị khoá hạn mức → đảo chiều sang
local (việc nền + task của agent đã qualify); giờ cao điểm → cloud; P2 chờ slot rồi cloud / bỏ lượt; P0/P1 không bị P2 chiếm slot; JSON
local không hợp lệ = lượt hỏng (đếm theo loại việc); cầu dao nửa mở dành lượt thử cho P2.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from cfharness.hub import Hub
from cfharness.provider_routing import STATS_KEY, Route, in_windows, parse_window, schema_problem
from cfharness.runtime.base import OneShotResult
from m3_fake import ScriptedRuntime

SCHEMA = {"type": "object", "required": ["score"], "properties": {"score": {"type": "number"}}}


async def settle(cond, timeout=6.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.02)
        if cond():
            return True
    raise AssertionError("hết giờ chờ điều kiện")


class OneShot:
    """Runtime oneshot giả: ghi lại req (provider/model/env), trả `out` (dict) — hoặc hành vi riêng theo provider."""

    def __init__(self, out=None, *, local_out=None, local_raw=None, gate: asyncio.Event | None = None):
        self.out = out if out is not None else {"score": 1}
        self.local_out = local_out
        self.local_raw = local_raw
        self.gate = gate
        self.reqs = []

    async def oneshot(self, req):
        self.reqs.append(req)
        if self.gate is not None:
            await self.gate.wait()
        if req.provider == "ollama":
            if self.local_raw is not None:
                return OneShotResult(False, None, 0.0, 1, "loi", dict(self.local_raw), provider="ollama")
            o = self.local_out if self.local_out is not None else self.out
            ok = isinstance(o, dict)
            return OneShotResult(ok, o if ok else None, 0.0, 1, "" if ok else "không phải object",
                                 {"structured_output": o, "is_error": False}, provider="ollama")
        return OneShotResult(True, dict(self.out), 0.001, 1, "", {"structured_output": self.out}, provider="cloud")


def req(**kw):
    from cfharness.runtime import OneShotRequest

    return OneShotRequest(prompt="p", schema=kw.pop("schema", SCHEMA), system="s", model=kw.pop("model", "haiku"), budget_usd=0.05, **kw)


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(script=None, **cfg):
        rt = ScriptedRuntime(script or (lambda spec: {"text": "ok"}))
        h = Hub(hub_home, runtime=rt)
        h.config.set("tasks.tick_s", 0.05)
        h.config.set("runtime.ollama.enabled", True)
        for k, v in cfg.items():
            h.config.set(k, v)
        h.start()
        h.routing.poll_s = 0.02
        hubs.append(h)
        return h, rt

    yield _make
    for h in hubs:
        h.runs.shutting_down = True
        h.providers.stop()
        h.fallback.stop()
        h.auto_resume.stop()
        h.store.close()


def _close_gate(hub):
    hub.dispatcher._close_gate(datetime.now(timezone.utc) + timedelta(hours=2), source="test", account=hub.dispatcher.active_account())


def stats(hub, kind):
    return (hub.store.state_get(STATS_KEY) or {}).get(kind) or {}


# ============================================================================ hàm thuần
def test_peak_windows_and_validation():
    assert parse_window("09:00-18:00") == (540, 1080) and parse_window("9-18") is None and parse_window("25:00-01:00") is None
    noon, night = datetime(2026, 11, 30, 12, 0), datetime(2026, 11, 30, 23, 30)
    assert in_windows(["09:00-18:00"], noon) and not in_windows(["09:00-18:00"], night)
    assert in_windows(["22:00-06:00"], night) and not in_windows(["22:00-06:00"], noon)  # qua nửa đêm
    assert schema_problem({"score": 1}, SCHEMA) is None and schema_problem({"x": 1}, SCHEMA)


def test_config_keys_validated_and_security_branch(hub_home):
    from cfharness.config import validate_setting
    from cfharness.guard.integrity import SECURITY_KEYS

    assert "runtime" in SECURITY_KEYS  # mọi khoá định tuyến nằm dưới runtime.ollama → toàn vẹn + config.set chỉ người
    validate_setting("runtime.ollama.jobs", {"graph_extract": "local", "review": "auto"})
    validate_setting("runtime.ollama.peak_hours", ["08:30-17:30"])
    for k, v in [("runtime.ollama.jobs", {"manager": "local"}), ("runtime.ollama.jobs", {"review": "always"}),
                 ("runtime.ollama.peak_hours", ["8h-17h"]), ("runtime.ollama.p2_max_runtime_s", 1),
                 ("runtime.ollama.quota_invert_agents", ["Bad Id"])]:
        with pytest.raises(ValueError):
            validate_setting(k, v)


# ============================================================================ route() — từng loại việc
async def test_each_job_kind_routes_by_default(make_hub):
    hub, _ = make_hub()
    hub.agents.create({"id": "a", "name": "a"})
    ag = hub.store.get_agent("a")
    for kind in ("graph_extract", "graph_mirror", "eval_judge", "curator"):
        r = hub.routing.route(kind, agent=ag)
        assert (r.provider, r.reason, r.model) == ("ollama", "auto", "qwen2.5:14b"), kind
    assert hub.routing.route("review", agent=ag).provider == "cloud"  # review mặc định cloud
    for kind in ("manager", "lead", "eval_gate", "guard_second_opinion"):  # không bao giờ local
        assert hub.routing.route(kind, agent=ag).provider == "cloud"
    hub.config.set("runtime.ollama.small_model", "qwen2.5:3b")
    assert hub.routing.route("graph_extract", agent=ag).model == "qwen2.5:3b"
    hub.config.set("runtime.ollama.jobs", {"graph_extract": "cloud", "review": "local"})
    assert hub.routing.route("graph_extract", agent=ag).reason == "job_cloud"
    assert hub.routing.route("review", agent=ag).provider == "ollama"
    hub.config.set("runtime.ollama.enabled", False)  # tắt → như trước PR4
    assert {hub.routing.route(k, agent=ag).provider for k in ("graph_extract", "eval_judge", "curator", "review")} == {"cloud"}


async def test_auto_goes_cloud_when_ollama_down(make_hub):
    hub, _ = make_hub()
    hub.agents.create({"id": "a", "name": "a"})
    for i in range(3):
        hub.fallback.breaker.record({"id": f"x{i}", "fail_code": "provider_unavailable"})
    r = hub.routing.route("graph_extract", agent=hub.store.get_agent("a"))
    assert (r.provider, r.reason) == ("cloud", "provider_down")
    hub.config.set("runtime.ollama.jobs", {"graph_extract": "local"})
    assert hub.routing.route("graph_extract", agent=hub.store.get_agent("a")).provider == "ollama"  # local: chờ slot như P2


# ============================================================================ local_only
async def test_local_only_source_never_cloud(make_hub):
    hub, _ = make_hub()
    hub.agents.create({"id": "p", "name": "p", "provider": "ollama", "data_policy": "local_only"})
    hub.agents.create({"id": "c", "name": "c"})
    ag = hub.store.get_agent("p")
    # mọi loại việc — kể cả review (mặc định cloud) và chế độ `cloud` — đều local
    hub.config.set("runtime.ollama.jobs", {k: "cloud" for k in ("graph_extract", "graph_mirror", "eval_judge", "curator", "review")})
    for kind in ("graph_extract", "graph_mirror", "eval_judge", "curator", "review", "manager"):
        r = hub.routing.route(kind, agent=ag)
        assert r.provider in ("ollama", "skip") and r.local_only, kind
    # curator gộp liên agent: MỘT agent local_only là đủ
    assert hub.routing.route("curator", agent_ids=["c", "p"]).provider == "ollama"
    # session nguồn local_only (agent thường)
    hub.store.insert_run({"id": "r_src", "agent_id": "c", "kind": "adhoc", "status": "completed", "session_id": "s-lo", "queued_at": "2026-01-01T00:00:00Z"})
    hub.store.upsert_session("s-lo", "c", "r_src", provider="ollama", data_policy="local_only")
    assert hub.routing.route("graph_extract", source_run=hub.store.get_run("r_src")).local_only
    # Ollama tắt → bỏ lượt, KHÔNG cloud
    hub.config.set("runtime.ollama.enabled", False)
    r = hub.routing.route("graph_extract", agent=ag)
    assert r.skip and r.reason == "local_only_no_local"
    rt = OneShot()
    res, route = await hub.routing.oneshot("graph_extract", rt, req(), agent=ag)
    assert res is None and route.skip and rt.reqs == []
    assert stats(hub, "graph_extract")["skipped"] == 1 and stats(hub, "graph_extract")["last_skip"]["reason"] == "local_only_no_local"


async def test_local_only_waits_then_skips_when_slot_busy(make_hub):
    hub, rt = make_hub(lambda spec: {"hold": True})
    hub.agents.create({"id": "p", "name": "p", "provider": "ollama", "data_policy": "local_only"})
    hold = hub.runs.submit("p", "giữ slot")
    await settle(lambda: hold["id"] in hub.runs.active)
    one = OneShot()
    res, route = await hub.routing.oneshot("graph_extract", one, req(), agent=hub.store.get_agent("p"), max_wait_s=0.2)
    assert res is None and route.skip and route.reason == "local_only_busy" and one.reqs == []  # không bao giờ cloud
    rt.release()
    await hub.runs.wait(hold["id"], 10)


# ============================================================================ giờ cao điểm + hạn mức
async def test_peak_window_routes_cloud(make_hub):
    hub, _ = make_hub(**{"runtime.ollama.peak_hours": ["09:00-18:00"]})
    hub.agents.create({"id": "a", "name": "a"})
    ag = hub.store.get_agent("a")
    hub.routing.clock = lambda: datetime(2026, 11, 30, 10, 0).astimezone()
    assert hub.routing.route("eval_judge", agent=ag).reason == "peak"
    hub.config.set("runtime.ollama.jobs", {"eval_judge": "local"})  # local: kể cả giờ cao điểm
    assert hub.routing.route("eval_judge", agent=ag).provider == "ollama"
    hub.config.set("runtime.ollama.jobs", {})
    hub.routing.clock = lambda: datetime(2026, 11, 30, 20, 0).astimezone()
    assert hub.routing.route("eval_judge", agent=ag).provider == "ollama"


async def test_quota_lock_inverts_background_to_local(make_hub):
    hub, _ = make_hub(**{"runtime.ollama.peak_hours": ["00:00-24:00"]})
    hub.agents.create({"id": "a", "name": "a"})
    ag = hub.store.get_agent("a")
    assert hub.routing.route("graph_extract", agent=ag).reason == "peak"
    _close_gate(hub)
    r = hub.routing.route("graph_extract", agent=ag)
    assert (r.provider, r.reason) == ("ollama", "quota_inverted")
    assert hub.routing.route("review", agent=ag).provider == "cloud"  # chế độ cloud không đảo chiều
    hub.config.set("runtime.ollama.quota_invert", False)
    assert hub.routing.route("graph_extract", agent=ag).reason == "peak"


async def test_quota_lock_inverts_qualified_task_to_local(make_hub):
    hub, rt = make_hub(**{"runtime.ollama.quota_invert_agents": ["w"]})
    hub.agents.create({"id": "w", "name": "w", "role": "worker", "description": "work"})
    hub.agents.create({"id": "v", "name": "v", "role": "worker", "description": "other"})
    hub.teams.create({"id": "t", "name": "T", "charter": "c", "policies": {}, "members": [{"agent_id": "w", "role": "worker"},
                                                                                          {"agent_id": "v", "role": "worker"}]})
    _close_gate(hub)
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "x", "body": "y"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done", 10)
    run = hub.store.get_run(hub.tasks.row(t["id"])["current_run_id"] or "") or \
        hub.store.get_run(hub.store.conn.execute("SELECT id FROM runs WHERE task_id=?", (t["id"],)).fetchone()[0])
    assert run["provider"] == "ollama" and run["run_opts"]["quota_inverted"] is True
    # agent không được người chọn → chờ cổng mở như cũ
    t2 = hub.tasks.create({"team": "t", "assignee": "v", "title": "x2", "body": "y2"})
    await settle(lambda: hub.tasks.row(t2["id"])["wait_reason"] == "rate_limit_reset")
    assert hub.store.conn.execute("SELECT COUNT(*) FROM runs WHERE task_id=?", (t2["id"],)).fetchone()[0] == 0


# ============================================================================ lời gọi local: env, JSON, số đo
async def test_local_oneshot_request_and_json_validity(make_hub):
    hub, _ = make_hub()
    hub.agents.create({"id": "a", "name": "a"})
    ag = hub.store.get_agent("a")
    one = OneShot(local_out={"score": 0.5})
    res, route = await hub.routing.oneshot("eval_judge", one, req(), agent=ag)
    lr = one.reqs[0]
    assert route.local and res.ok and res.provider == "ollama"
    assert lr.provider == "ollama" and lr.model == "qwen2.5:14b" and lr.budget_usd is None and lr.timeout_s == 600
    assert lr.provider_env["ANTHROPIC_AUTH_TOKEN"] == "ollama" and lr.provider_env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:11434"
    # sai schema → lượt hỏng (không ném lỗi), đếm json_bad
    res2, _ = await hub.routing.oneshot("eval_judge", OneShot(local_out={"nope": 1}), req(), agent=ag)
    assert not res2.ok and res2.output is None and "JSON không hợp lệ" in res2.error
    res3, _ = await hub.routing.oneshot("eval_judge", OneShot(local_out="chữ thường"), req(), agent=ag)
    assert not res3.ok
    st = stats(hub, "eval_judge")
    assert st["local"] == 3 and st["json_ok"] == 1 and st["json_bad"] == 2
    assert hub.routing.active_local() == 0


async def test_local_provider_failure_feeds_breaker(make_hub):
    hub, _ = make_hub()
    hub.agents.create({"id": "a", "name": "a"})
    bad = OneShot(local_raw={"is_error": True, "result": "API Error: Connection refused (ECONNREFUSED 127.0.0.1:11434)"})
    for _ in range(3):
        res, _ = await hub.routing.oneshot("graph_extract", bad, req(), agent=hub.store.get_agent("a"))
        assert not res.ok
    assert hub.fallback.breaker._load()["state"] == "open"
    assert hub.routing.route("graph_extract", agent=hub.store.get_agent("a")).provider == "cloud"  # auto → cloud khi cầu dao mở


# ============================================================================ P2: chờ / tràn / không chiếm slot P0-P1
async def test_p2_waits_then_overflows_to_cloud(make_hub):
    hub, rt = make_hub(lambda spec: {"hold": True})
    hub.agents.create({"id": "loc", "name": "loc", "provider": "ollama"})
    hub.agents.create({"id": "a", "name": "a"})
    hold = hub.runs.submit("loc", "giữ slot")
    await settle(lambda: hold["id"] in hub.runs.active)
    one = OneShot()
    res, route = await hub.routing.oneshot("graph_extract", one, req(), agent=hub.store.get_agent("a"), max_wait_s=0.2)
    assert res.ok and route.provider == "cloud" and route.reason == "p2_wait:busy"
    assert [r.provider for r in one.reqs] == ["cloud"] and one.reqs[0].model == "haiku"  # model của việc (haiku), có trần tiền
    rt.release()
    await hub.runs.wait(hold["id"], 10)


async def test_p2_does_not_starve_p0(make_hub):
    hub, rt = make_hub(lambda spec: {"hold": True})
    hub.agents.create({"id": "loc", "name": "loc", "provider": "ollama"})
    hub.agents.create({"id": "a", "name": "a"})
    first = hub.runs.submit("loc", "P0 thứ nhất")
    await settle(lambda: first["id"] in hub.runs.active)
    gate = asyncio.Event()
    one = OneShot(gate=gate)
    p2 = asyncio.create_task(hub.routing.oneshot("graph_extract", one, req(), agent=hub.store.get_agent("a"), max_wait_s=30))
    await settle(lambda: hub.routing._waiters == 1)
    second = hub.runs.submit("loc", "P0 thứ hai")  # P0 đến SAU P2 nhưng được slot trước
    await settle(lambda: hub.runs.queue_wait.get(second["id"]) == "provider_busy")
    await rt.release_held(first["id"])
    await hub.runs.wait(first["id"], 10)
    await settle(lambda: second["id"] in hub.runs.active)
    assert one.reqs == [] and hub.routing.active_local() == 0  # P2 vẫn chờ
    # P2 đang chạy local → P0 mới chờ (không ngắt), chạy ngay khi P2 xong
    await rt.release_held(second["id"])
    await hub.runs.wait(second["id"], 10)
    await settle(lambda: hub.routing.active_local() == 1)
    third = hub.runs.submit("loc", "P0 thứ ba")
    await settle(lambda: hub.runs.queue_wait.get(third["id"]) == "provider_busy")
    assert hub.runs.capacity_left("ollama") <= 0  # lời gọi local chiếm slot
    gate.set()
    res, route = await p2
    assert route.local and res.ok and [r.provider for r in one.reqs] == ["ollama"]
    await settle(lambda: third["id"] in hub.runs.active)
    await rt.release_held(third["id"])
    await hub.runs.wait(third["id"], 10)


async def test_p2_queued_run_yields_to_p0_and_sweeps_to_cloud(make_hub):
    hub, rt = make_hub(lambda spec: {"hold": True} if spec.provider == "ollama" else {"text": "cloud"})
    hub.agents.create({"id": "loc", "name": "loc", "provider": "ollama"})
    hub.agents.create({"id": "bg", "name": "bg"})
    hold = hub.runs.submit("loc", "giữ slot")
    await settle(lambda: hold["id"] in hub.runs.active)
    p2 = hub.runs.submit("bg", "việc nền", kind="curator", provider="ollama",
                         run_opts={"priority": "p2", "job_kind": "curator", "cloud_model": "haiku"})
    p0 = hub.runs.submit("loc", "người giao")
    assert hub.runs.capacity_left("ollama") == 1 - 1 - 1  # trần − đang chạy − P0 xếp hàng; P2 xếp hàng không chiếm chỗ của task (P1)
    await rt.release_held(hold["id"])
    await hub.runs.wait(hold["id"], 10)
    await settle(lambda: p0["id"] in hub.runs.active)
    assert hub.store.get_run(p2["id"])["status"] == "queued"  # P2 xếp trước nhưng nhường P0
    hub.config.set("runtime.ollama.p2_max_wait_s", 0)
    new = hub.routing.sweep_p2()
    assert len(new) == 1
    nr = hub.store.get_run(new[0])
    assert nr["provider"] == "cloud" and nr["model"] == "haiku" and nr["run_opts"]["fallback_code"] == "p2_wait"
    assert hub.store.get_run(p2["id"])["status"] == "cancelled"
    await hub.runs.wait(new[0], 10)
    await rt.release_held(p0["id"])
    await hub.runs.wait(p0["id"], 10)


async def test_p2_queued_local_only_run_skipped_never_cloud(make_hub):
    hub, rt = make_hub(lambda spec: {"hold": True})
    hub.agents.create({"id": "loc", "name": "loc", "provider": "ollama"})
    hub.agents.create({"id": "lo", "name": "lo", "provider": "ollama", "data_policy": "local_only"})
    hold = hub.runs.submit("loc", "giữ slot")
    await settle(lambda: hold["id"] in hub.runs.active)
    p2 = hub.runs.submit("lo", "việc nền riêng tư", kind="curator", run_opts={"priority": "p2", "job_kind": "curator"})
    await settle(lambda: hub.runs.queue_wait.get(p2["id"]) == "provider_busy")
    hub.config.set("runtime.ollama.p2_max_wait_s", 0)
    assert hub.routing.sweep_p2() == []
    assert hub.store.get_run(p2["id"])["status"] == "cancelled"
    assert not hub.store.conn.execute("SELECT 1 FROM runs WHERE provider='cloud'").fetchone()
    assert stats(hub, "curator")["last_skip"]["reason"] == "local_only_wait"
    await rt.release_held(hold["id"])
    await hub.runs.wait(hold["id"], 10)


# ============================================================================ cầu dao nửa mở: lượt thử dành cho P2
async def test_half_open_trial_prefers_p2(make_hub):
    hub, rt = make_hub()
    hub.agents.create({"id": "loc", "name": "loc", "provider": "ollama"})
    hub.agents.create({"id": "a", "name": "a"})
    br = hub.fallback.breaker
    clock = [1000.0]
    br.clock = lambda: clock[0]
    for i in range(3):
        br.record({"id": f"x{i}", "fail_code": "provider_unavailable"})
    hub.config.set("runtime.ollama.jobs", {"graph_extract": "local"})
    gate = asyncio.Event()
    one = OneShot(gate=gate)
    p2 = asyncio.create_task(hub.routing.oneshot("graph_extract", one, req(), agent=hub.store.get_agent("a"), max_wait_s=30))
    await settle(lambda: hub.routing._waiters == 1)
    assert br.blocks(priority="p2")  # còn mở
    clock[0] += 400  # hết nguội → nửa mở (probe tắt = bỏ qua bước probe)
    assert br.state()["state"] == "half_open"
    assert br.blocks() is True  # run thường bị giữ khi có P2 chờ
    await settle(lambda: hub.routing.active_local() == 1)
    assert str(br._load().get("trial_run_id") or "").startswith("os_")
    gate.set()
    res, route = await p2
    assert route.local and res.ok
    assert br._load()["trial_run_id"] is None
    assert br._load()["state"] == "closed"  # probe (tắt = bỏ qua, tính 1) + lượt thử P2 thành công = đóng


# ============================================================================ nối dây từng loại việc
async def test_judge_and_curation_wired(make_hub):
    from cfharness.curation.llm import structured_call
    from cfharness.evals import judge as J

    hub, _ = make_hub()
    hub.agents.create({"id": "a", "name": "a"})
    hub.agents.create({"id": "lo", "name": "lo", "provider": "ollama", "data_policy": "local_only"})
    hub.judge_runtime = OneShot({"score": 1, "pass": True, "reason": "ok"})
    g = await J.judge(hub, agent_id="a", spec={"rubric": "r", "pass_threshold": 0.5}, prompt="p", output_text="o", budget_usd=0.02)
    assert g.passed and hub.judge_runtime.reqs[0].provider == "ollama"
    row = [r for r in hub.store.list_runs(agent_id="a", limit=5) if r["kind"] == "eval_judge"][0]
    assert row["provider"] == "ollama" and row["cost_basis"] == "local" and row["model"] == "qwen2.5:14b"
    # curation: cloud khi người đặt chế độ cloud — trừ khi có agent local_only trong cụm
    hub.config.set("runtime.ollama.jobs", {"curator": "cloud"})
    hub.curation_runtime = OneShot({"same_class": True, "reason": "x"})
    await structured_call(hub, agent_id="a", prompt="p", schema={"type": "object"}, system="s", label="l", budget_usd=0.1)
    await structured_call(hub, agent_id="a", prompt="p", schema={"type": "object"}, system="s", label="l", budget_usd=0.1, agent_ids=["a", "lo"])
    assert [r.provider for r in hub.curation_runtime.reqs] == ["cloud", "ollama"]


def test_graph_extract_and_mirror_wired(hub_home):
    from test_graph_memory_write import FakeExtractor, add_session, drain, fact, out

    from m5a_fake import make_hub as m5a

    h = m5a(hub_home)
    try:
        h.config.set("learning.graph_extract_min_chars", 10)
        h.config.set("runtime.ollama.enabled", True)
        ids = add_session(h, msgs=[("user", "Tôi là Phương, tôi thích báo cáo bằng tiếng Việt."), ("assistant", "Noted.")])
        fx = FakeExtractor(lambda p: out([fact("Phương", "prefers", "Phương prefers status reports in Vietnamese.", [ids["user0"]])]))
        h.learning.graph_extract.runtime = fx

        async def go(coro):
            res = await coro
            await drain()
            return res

        res = asyncio.run(go(h.learning.graph_extract.extract(h.store.get_run("r1"), "session_end")))
        assert res["status"] == "done" and fx.reqs[0].provider == "ollama" and fx.reqs[0].budget_usd is None
        xr = h.store.conn.execute("SELECT provider, model FROM runs WHERE kind='graph_extract'").fetchone()
        assert tuple(xr) == ("ollama", "qwen2.5:14b")
        # agent local_only + Ollama tắt → bỏ lượt, con trỏ không tiến
        h.store.conn.execute("UPDATE agents SET data_policy='local_only' WHERE id='a1'")  # nhãn do người đặt (không qua agents.update)
        h.config.set("runtime.ollama.enabled", False)
        add_session(h, msgs=[("user", "Thêm một sự thật mới về dự án web-1-hub nhé."), ("assistant", "OK.")])
        n = len(fx.reqs)
        res2 = asyncio.run(go(h.learning.graph_extract.extract(h.store.get_run("r1"), "session_end")))
        assert res2["status"] == "skipped" and "local_only" in res2["reason"] and len(fx.reqs) == n
        # mirror: cùng đường định tuyến
        h.config.set("runtime.ollama.enabled", True)
        pl = {"store": "memory", "action": "add", "content": "Build: cd web && npx vite build", "old_text": None}
        h.learning.pipeline.propose(target="memory", op="add", scope="agent", agent_id="a1", payload=pl, created_by="user")
        asyncio.run(go(h.learning.graph_mirror.sync("agent", "a1", "memory")))
        assert fx.reqs[-1].provider == "ollama" and "graph_mirror" in fx.reqs[-1].label
    finally:
        h.store.close()


async def test_review_digest_routes_local_and_fork_never_crosses(make_hub):
    from cfharness.session_search import indexer_for
    from cfharness.store import now_iso

    hub, rt = make_hub()
    hub.agents.create({"id": "a", "name": "a"})
    src = hub.runs.submit("a", "việc nguồn cloud")
    await hub.runs.wait(src["id"], 10)
    src = hub.store.get_run(src["id"])
    idx = indexer_for(hub.store)
    meta = {"run_id": src["id"], "agent_id": "a", "team_id": None, "session_id": src["session_id"], "kind": "adhoc"}
    for n, (role, text) in enumerate([("user", "làm việc X"), ("assistant", "đã xong X")]):
        idx.add(f"t:{src['id']}:{n}", "run", meta, role=role, text=text, ts=now_iso(), tool=None)
    rv = hub.learning.reviews
    job = rv.enqueue("a", trigger="manual", source_run_id=src["id"], delay_s=3600)
    hub.config.set("runtime.ollama.jobs", {"review": "local"})
    rid = rv._try_start(rv.get(job["id"]))
    run = hub.store.get_run(rid)
    assert run["provider"] == "ollama" and run["run_opts"]["review_digest"] and not run["resumed_from_session"]
    assert run["run_opts"]["priority"] == "p2" and run["max_runtime_s"] <= 600
    assert stats(hub, "review")["local"] >= 1
    await hub.runs.wait(rid, 10)


def test_route_dataclass():
    r = Route("skip", "x", local_only=True)
    assert r.skip and not r.local


# ============================================================================ nối PR7: cờ tạm ngưng tuyến local
async def test_route_pause_from_qualify_sends_background_to_cloud(make_hub):
    from cfharness.provider_qualify import pause_route, resume_route

    hub, _ = make_hub()
    hub.agents.create({"id": "a", "name": "a"})
    hub.agents.create({"id": "p", "name": "p", "provider": "ollama", "data_policy": "local_only"})
    ag, lo = hub.store.get_agent("a"), hub.store.get_agent("p")
    assert hub.routing.route("graph_extract", agent=ag).provider == "ollama"
    pause_route(hub, "graph_extract", "json_invalid")  # đúng loại việc
    assert (lambda r: (r.provider, r.reason))(hub.routing.route("graph_extract", agent=ag)) == ("cloud", "route_paused")
    assert hub.routing.route("eval_judge", agent=ag).provider == "ollama"  # loại khác không bị ảnh hưởng
    r = hub.routing.route("graph_extract", agent=lo)
    assert r.skip and r.local_only and r.reason == "route_paused"  # local_only: bỏ lượt, KHÔNG cloud
    resume_route(hub, every=True)
    pause_route(hub, "background", "json_invalid")  # nhóm việc nền
    assert {hub.routing.route(k, agent=ag).provider for k in ("graph_extract", "graph_mirror", "eval_judge", "curator")} == {"cloud"}
    resume_route(hub, every=True)
    pause_route(hub, "all", "fallback_rate")
    assert hub.routing.route("curator", agent=ag).reason == "route_paused"
    resume_route(hub, every=True)
    assert hub.routing.route("graph_extract", agent=ag).provider == "ollama"


async def test_route_pause_work_blocks_quota_inversion(make_hub):
    from cfharness.provider_qualify import pause_route

    hub, _ = make_hub(**{"runtime.ollama.quota_invert_agents": ["w"]})
    hub.agents.create({"id": "w", "name": "w"})
    hub.routing.quota_locked = lambda: True
    assert hub.routing.invert_task("w")
    pause_route(hub, "work", "failure_gap")
    assert not hub.routing.invert_task("w")
