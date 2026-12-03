"""plan-local-models PR3 — fallback tự động Ollama → cloud (§4.3) + cầu dao provider (provider_fallback.py).

Không gọi `claude` thật (ScriptedRuntime: hành vi theo `spec.provider`), không chạm Ollama thật (probe tắt trong bộ test chung; ca cần
health bật dùng server giả `tests/fake_ollama.py`). Ca đỏ → xanh: fallback luôn session MỚI, không bao giờ với local_only (run, agent,
session, task/giao lại, resume/continue), qua đủ cổng cloud (rate limit, chưa đăng nhập, ngân sách, trần `fallback_usd_per_day`),
`provider_unavailable` không tính lỗi/`attempts` của task, chuỗi đã fallback ở lại cloud.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from cfharness.auto_resume import transient_cause
from cfharness.errors import Blocked
from cfharness.events import make_event
from cfharness.hub import Hub
from cfharness.notify.slack import format_message
from cfharness.provider_fallback import COOLDOWN_MAX_S, COOLDOWN_S, HANDOFF_PROMPT
from fake_ollama import FakeOllama
from m3_fake import ScriptedRuntime

UNAVAILABLE = {"subtype": "error_during_execution", "error_text": "API Error: Connection refused (ECONNREFUSED 127.0.0.1:11434)"}


async def settle(cond, timeout=6.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.02)
        if cond():
            return True
    raise AssertionError("hết giờ chờ điều kiện")


class Script:
    """Hành vi theo provider: `ollama` = danh sách hành vi lần lượt (hết → phần tử cuối), cloud = ok."""

    def __init__(self, ollama=None, cloud=None):
        self.ollama = list(ollama or [{"text": "ok"}])
        self.cloud = list(cloud or [{"text": "cloud ok"}])
        self.n = {"ollama": 0, "cloud": 0}

    def __call__(self, spec):
        lst = self.ollama if spec.provider == "ollama" else self.cloud
        key = "ollama" if spec.provider == "ollama" else "cloud"
        b = lst[min(self.n[key], len(lst) - 1)]
        self.n[key] += 1
        return dict(b)


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(script=None, **cfg):
        rt = ScriptedRuntime(script or Script())
        h = Hub(hub_home, runtime=rt)
        h.config.set("tasks.tick_s", 0.05)
        h.config.set("runtime.ollama.enabled", True)
        h.config.set("runtime.ollama.fallback", True)  # mặc định TẮT (2026-12-03) — file này kiểm hành vi khi người bật
        h.config.set("recovery.auto_resume_backoff_s", 0)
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
        h.auto_resume.stop()
        h.store.close()


def events_of(hub, typ):
    return [e for e in hub.store.query_events(epoch=hub.bus.epoch, since_seq=0) if e.type == typ]


def audits(hub, kind):
    return [dict(r) for r in hub.store.conn.execute("SELECT * FROM audit_log WHERE kind=? ORDER BY id", (kind,))]


def open_breaker(hub):
    for i in range(3):
        hub.fallback.breaker.record({"id": f"x{i}", "fail_code": "provider_unavailable"})
    assert hub.fallback.breaker.state()["state"] == "open"


def _close_gate(hub):
    hub.dispatcher._close_gate(datetime.now(timezone.utc) + timedelta(hours=2), source="test", account=hub.dispatcher.active_account())


def _team(hub, *, data_policy=None, extra=()):
    spec = {"id": "w", "name": "w", "role": "worker", "description": "work", "provider": "ollama"}
    if data_policy:
        spec["data_policy"] = data_policy
    hub.agents.create(spec)
    members = [{"agent_id": "w", "role": "worker"}]
    for a in extra:
        hub.agents.create({"id": a["id"], "name": a["id"], "role": "worker", "description": "w2", **{k: v for k, v in a.items() if k != "id"}})
        members.append({"agent_id": a["id"], "role": "worker"})
    hub.teams.create({"id": "t", "name": "T", "charter": "c", "policies": {}, "members": members})


def task_runs(hub, tid):
    return [dict(r) for r in hub.store.conn.execute("SELECT id FROM runs WHERE task_id=? ORDER BY queued_at, rowid", (tid,))]


def runs_of(hub, tid):
    return [hub.store.get_run(r["id"]) for r in task_runs(hub, tid)]


# ============================================================================ (a) lúc giải provider
async def test_resolution_falls_back_when_breaker_open(make_hub):
    hub, rt = make_hub()
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    open_breaker(hub)
    r = hub.runs.submit("loc", "làm việc này")
    assert r["provider"] == "cloud" and r["model"] == "sonnet"
    assert r["run_opts"]["fallback_from"] == "ollama" and r["run_opts"]["fallback_code"] == "provider_unavailable"
    final = await hub.runs.wait(r["id"], 10)
    assert final["outcome"] == "completed"
    assert rt.specs[r["id"]].provider == "cloud" and not rt.specs[r["id"]].resume_session_id
    ev = events_of(hub, "provider.fallback")
    assert ev and ev[0].payload == {"run_id": None, "new_run_id": r["id"], "from": "ollama", "to": "cloud", "fail_code": "provider_unavailable"}
    a = audits(hub, "provider.fallback")
    assert a and a[0]["actor"] == "hub" and a[0]["run_id"] == r["id"]
    assert events_of(hub, "provider.breaker")[0].payload["state"] == "open"


async def test_resolution_falls_back_when_health_down(make_hub, monkeypatch):
    monkeypatch.delenv("CFHARNESS_PROVIDER_PROBE", raising=False)
    f = FakeOllama(loaded_ctx=32768)
    try:
        hub, rt = make_hub(**{"runtime.ollama.base_url": f.base_url})
        hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
        f.down = True
        await hub.providers.probe()
        r = hub.runs.submit("loc", "việc")
        assert r["provider"] == "cloud" and r["run_opts"]["fallback_code"] == "provider_unavailable"
        f.down = False
        f.models.clear()  # thiếu model → fallback với model_not_found
        await hub.providers.probe()
        r2 = hub.runs.submit("loc", "việc 2")
        assert r2["provider"] == "cloud" and r2["run_opts"]["fallback_code"] == "model_not_found"
        await hub.runs.wait(r2["id"], 10)
    finally:
        f.close()


async def test_resume_never_falls_back_across_backends(make_hub):
    """Session đã ghim ollama: continue khi cầu dao mở → vẫn ollama (chờ provider_down), không bao giờ resume trên cloud."""
    hub, rt = make_hub()
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    r = hub.runs.submit("loc", "việc")
    assert (await hub.runs.wait(r["id"], 10))["outcome"] == "completed"
    open_breaker(hub)
    c = hub.runs.continue_run(r["id"], "tiếp")
    assert c["provider"] == "ollama" and not (c.get("run_opts") or {}).get("fallback_from")
    await settle(lambda: hub.runs.queue_wait.get(c["id"]) == "provider_down")
    hub.fallback.sweep_queued()  # resume không bao giờ được chuyển
    assert hub.store.get_run(c["id"])["status"] == "queued" and c["id"] not in rt.specs


# ============================================================================ local_only không bao giờ fallback
async def test_local_only_never_falls_back(make_hub, monkeypatch):
    hub, rt = make_hub()
    hub.agents.create({"id": "priv", "name": "P", "provider": "ollama", "data_policy": "local_only"})
    open_breaker(hub)
    r = hub.runs.submit("priv", "dữ liệu riêng")
    assert r["provider"] == "ollama"
    await settle(lambda: hub.runs.queue_wait.get(r["id"]) == "provider_down")
    hub.fallback.sweep_queued()
    assert hub.store.get_run(r["id"])["status"] == "queued" and r["id"] not in rt.specs
    with pytest.raises(Blocked, match="local_only"):  # yêu cầu fallback tường minh cũng bị từ chối
        hub.runs.submit("priv", "x", fallback={"code": "provider_unavailable"})
    # run local_only theo run_opts (agent không nhãn)
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    r2 = hub.runs.submit("loc", "riêng", run_opts={"data_policy": "local_only"})
    assert r2["provider"] == "ollama"
    assert not events_of(hub, "provider.fallback")


async def test_local_only_health_down_blocked_with_wait_reason(make_hub, monkeypatch):
    monkeypatch.delenv("CFHARNESS_PROVIDER_PROBE", raising=False)
    f = FakeOllama(loaded_ctx=32768)
    try:
        hub, rt = make_hub(**{"runtime.ollama.base_url": f.base_url})
        hub.agents.create({"id": "priv", "name": "P", "provider": "ollama", "data_policy": "local_only"})
        f.down = True
        await hub.providers.probe()
        with pytest.raises(Blocked) as ei:
            hub.runs.submit("priv", "riêng")
        assert ei.value.data["wait_reason"] == "provider_down" and ei.value.data["fail_code"] == "provider_unavailable"
    finally:
        f.close()


async def test_local_only_spawn_failure_waits_then_reruns_on_ollama(make_hub):
    hub, rt = make_hub(Script(ollama=[UNAVAILABLE, {"text": "ok local"}]))
    hub.agents.create({"id": "priv", "name": "P", "provider": "ollama", "data_policy": "local_only"})
    r = hub.runs.submit("priv", "riêng")
    final = await hub.runs.wait(r["id"], 10)
    assert final["fail_code"] == "provider_unavailable"
    await settle(lambda: r["id"] in hub.fallback.waiting())
    assert hub.fallback.waiting()[r["id"]]["wait_reason"] == "provider_down"
    new = hub.fallback.sweep_pending()  # Ollama "dùng được" lại (cầu dao đóng, probe tắt) → chạy lại TRÊN OLLAMA
    assert len(new) == 1
    nr = hub.store.get_run(new[0])
    assert nr["provider"] == "ollama" and not (nr.get("run_opts") or {}).get("fallback_from")
    assert (await hub.runs.wait(nr["id"], 10))["outcome"] == "completed"
    assert all(s.provider == "ollama" for s in rt.specs.values())


# ============================================================================ (b) hỏng trước tool_use đầu
async def test_failure_before_tool_use_falls_back_with_original_prompt(make_hub):
    hub, rt = make_hub(Script(ollama=[UNAVAILABLE]))
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    r = hub.runs.submit("loc", "viết báo cáo X")
    await settle(lambda: (hub.store.get_run(r["id"]) or {}).get("continued_in_run_id"))
    old = hub.store.get_run(r["id"])
    assert old["fail_code"] == "provider_unavailable"
    nr = hub.store.get_run(old["continued_in_run_id"])
    assert nr["provider"] == "cloud" and nr["prompt"] == "viết báo cáo X"
    assert nr["parent_run_id"] == r["id"] and nr["resume_reason"] == "provider_fallback"
    assert nr["session_id"] != old["session_id"] and not nr["resumed_from_session"]
    assert (await hub.runs.wait(nr["id"], 10))["outcome"] == "completed"
    ev = [e for e in events_of(hub, "provider.fallback") if e.payload["new_run_id"] == nr["id"]]
    assert ev and ev[0].payload["run_id"] == r["id"] and ev[0].payload["fail_code"] == "provider_unavailable"


# ============================================================================ (c) hỏng giữa chừng
async def test_midrun_failure_resumes_same_provider_then_handoff(make_hub):
    fail_mid = {**UNAVAILABLE, "tool_use": True}
    hub, rt = make_hub(Script(ollama=[fail_mid]), **{"recovery.auto_resume_max_attempts": 1})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    r = hub.runs.submit("loc", "sửa file Y")
    await settle(lambda: (hub.store.get_run(r["id"]) or {}).get("continued_in_run_id"))
    r2 = hub.store.get_run(hub.store.get_run(r["id"])["continued_in_run_id"])
    assert r2["provider"] == "ollama" and r2["resumed_from_session"] == hub.store.get_run(r["id"])["session_id"]  # cùng provider, cùng session
    await settle(lambda: (hub.store.get_run(r2["id"]) or {}).get("continued_in_run_id"))
    r3 = hub.store.get_run(hub.store.get_run(r2["id"])["continued_in_run_id"])
    assert r3["provider"] == "cloud" and not r3["resumed_from_session"] and r3["session_id"] != r2["session_id"]
    assert r3["prompt"] == HANDOFF_PROMPT.format(code="provider_unavailable", prompt="sửa file Y")
    assert (await hub.runs.wait(r3["id"], 10))["outcome"] == "completed"
    assert not any(s.resume_session_id and s.provider == "cloud" for s in rt.specs.values())


async def test_midrun_defers_while_down_without_consuming_quota(make_hub):
    hub, rt = make_hub(Script(ollama=[{**UNAVAILABLE, "tool_use": True}]),
                       **{"recovery.auto_resume_backoff_s": 300, "runtime.ollama.fallback_after_s": 3600})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    r = hub.runs.submit("loc", "việc dài")
    await hub.runs.wait(r["id"], 10)
    await settle(lambda: r["id"] in (hub.store.state_get("auto_resume_pending") or {}))
    open_breaker(hub)
    assert hub.auto_resume.fire(r["id"]) is None  # Ollama còn down → hoãn, không tạo run
    assert not hub.store.get_run(r["id"]).get("continued_in_run_id")
    assert [e for e in events_of(hub, "run.auto_resume") if e.payload["status"] == "deferred"]
    assert r["id"] in (hub.store.state_get("auto_resume_pending") or {})
    hub.config.set("runtime.ollama.fallback_after_s", 0)  # down quá lâu → bàn giao sang cloud
    hub.auto_resume.fire(r["id"])
    nid = hub.store.get_run(r["id"]).get("continued_in_run_id")
    assert nid and hub.store.get_run(nid)["provider"] == "cloud" and not hub.store.get_run(nid)["resumed_from_session"]
    await hub.runs.wait(nid, 10)


async def test_local_only_midrun_never_handoff(make_hub):
    hub, rt = make_hub(Script(ollama=[{**UNAVAILABLE, "tool_use": True}]),
                       **{"recovery.auto_resume_backoff_s": 300, "runtime.ollama.fallback_after_s": 0})
    hub.agents.create({"id": "priv", "name": "P", "provider": "ollama", "data_policy": "local_only"})
    r = hub.runs.submit("priv", "riêng")
    await hub.runs.wait(r["id"], 10)
    await settle(lambda: r["id"] in (hub.store.state_get("auto_resume_pending") or {}))
    open_breaker(hub)
    hub.auto_resume.fire(r["id"])
    assert not hub.store.get_run(r["id"]).get("continued_in_run_id")
    assert all(s.provider == "ollama" for s in rt.specs.values())


def test_transient_cause_distinguishes_provider_from_network():
    base = {"outcome": "failed", "error": "API Error: Connection refused (ECONNREFUSED)"}
    assert transient_cause(base) == "network"
    assert transient_cause({**base, "fail_code": "provider_unavailable"}) == "provider_unavailable"
    assert transient_cause({**base, "fail_code": "model_not_found"}) == "model_not_found"


# ============================================================================ cầu dao
async def test_breaker_transitions(make_hub):
    hub, _ = make_hub()
    br = hub.fallback.breaker
    now = [1000.0]
    br.clock = lambda: now[0]
    for i in range(2):
        br.record({"id": f"a{i}", "fail_code": "provider_unavailable"})
    assert br.state()["state"] == "closed" and not br.blocks()
    now[0] += 601  # lỗi cũ hơn 10 phút không tính
    br.record({"id": "a2", "fail_code": "provider_unavailable"})
    assert br.state()["state"] == "closed"
    br.record({"id": "a3", "fail_code": "provider_unavailable"})
    br.record({"id": "a4", "fail_code": "provider_unavailable"})
    st = br.state()
    assert st["state"] == "open" and st["cooldown_s"] == COOLDOWN_S and br.blocks()
    now[0] += COOLDOWN_S
    st = br.state()  # hết nguội → nửa mở; probe tắt → bỏ qua bước probe
    await settle(lambda: br._load().get("probe_ok"))
    assert br.state()["state"] == "half_open" and not br.blocks()
    br.claim_trial("r_trial")
    assert br._load()["trial_run_id"] == "r_trial"
    # run thử hỏng → mở lại, nguội ×2
    br.record({"id": "r_trial", "fail_code": "provider_unavailable"})
    st = br.state()
    assert st["state"] == "open" and st["cooldown_s"] == COOLDOWN_S * 2
    for _ in range(6):  # mỗi lần mở lại ×2, trần 60 phút
        now[0] += float(br._load()["cooldown_s"])
        br.state()
        await settle(lambda: br._load().get("probe_ok"))
        br.record({"id": "r", "fail_code": "provider_unavailable"})
    assert br._load()["cooldown_s"] == COOLDOWN_MAX_S
    # nửa mở + run thử thành công → đóng (probe + run = 2 lần)
    now[0] += COOLDOWN_MAX_S
    br.state()
    await settle(lambda: br._load().get("probe_ok"))
    br.claim_trial("r_ok")
    br.record({"id": "r_ok", "outcome": "completed"})
    assert br.state()["state"] == "closed" and not br.blocks()
    states = [e.payload["state"] for e in events_of(hub, "provider.breaker")]
    assert states[:3] == ["open", "half_open", "open"] and states[-1] == "closed"


async def test_breaker_periodic_probes_do_not_close(make_hub):
    hub, _ = make_hub()
    br = hub.fallback.breaker
    now = [1000.0]
    br.clock = lambda: now[0]
    open_breaker(hub)
    now[0] += COOLDOWN_S
    br.state()
    await settle(lambda: br._load().get("probe_ok"))
    for _ in range(5):  # probe thành công lặp lại
        br._probe_result("up")
    assert br.state()["state"] == "half_open"
    br._probe_result("down")  # probe nửa mở thất bại → mở lại
    assert br.state()["state"] == "open"


async def test_breaker_half_open_one_trial_run(make_hub):
    """Nửa mở: đúng MỘT run ollama được spawn làm run thử; run thứ hai (local_only) chờ provider_down."""
    hub, rt = make_hub(Script(ollama=[{"hold": True}]))
    hub.agents.create({"id": "priv", "name": "P", "provider": "ollama", "data_policy": "local_only"})
    br = hub.fallback.breaker
    now = [1000.0]
    br.clock = lambda: now[0]
    open_breaker(hub)
    now[0] += COOLDOWN_S
    br.state()
    await settle(lambda: br._load().get("probe_ok"))
    a = hub.runs.submit("priv", "a")
    await settle(lambda: a["id"] in hub.runs.active)
    assert br._load()["trial_run_id"] == a["id"]
    b = hub.runs.submit("priv", "b")
    await settle(lambda: hub.runs.queue_wait.get(b["id"]) in ("provider_down", "provider_busy"))
    await rt.release_held(a["id"])
    await hub.runs.wait(a["id"], 10)
    await settle(lambda: br.state()["state"] == "closed")
    await settle(lambda: b["id"] in hub.runs.active)
    await rt.release_held(b["id"])
    await hub.runs.wait(b["id"], 10)


async def test_breaker_opens_after_three_run_failures(make_hub):
    hub, rt = make_hub(Script(ollama=[UNAVAILABLE]), **{"runtime.ollama.fallback": False})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    for i in range(3):
        r = hub.runs.submit("loc", f"v{i}")
        await hub.runs.wait(r["id"], 10)
    await settle(lambda: hub.fallback.breaker._load()["state"] == "open")


# ============================================================================ dispatcher
async def test_task_provider_failure_not_counted_and_falls_back(make_hub):
    hub, rt = make_hub(Script(ollama=[UNAVAILABLE]))
    _team(hub)
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "local", "body": "nội dung việc"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done", 10)
    row = hub.tasks.row(t["id"])
    assert row["attempts"] == 1 and row["consecutive_failures"] == 0
    rs = runs_of(hub, t["id"])
    assert [r["provider"] for r in rs] == ["ollama", "cloud"]
    assert rs[1]["parent_run_id"] == rs[0]["id"] and rs[1]["resume_reason"] == "provider_fallback"
    assert not rs[1]["resumed_from_session"] and rs[1]["run_opts"]["fallback_from"] == "ollama"
    assert "nội dung việc" in rs[1]["prompt"]


async def test_task_midrun_waits_then_handoff(make_hub):
    hub, rt = make_hub(Script(ollama=[{**UNAVAILABLE, "tool_use": True}]), **{"runtime.ollama.fallback_after_s": 3600})
    _team(hub)
    for i in range(2):  # lỗi thứ 3 (run của task) mở cầu dao ngay lúc run hỏng — trước lượt dispatch kế tiếp
        hub.fallback.breaker.record({"id": f"x{i}", "fail_code": "provider_unavailable"})
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "local", "body": "sửa repo"})
    await settle(lambda: len(task_runs(hub, t["id"])) >= 1 and runs_of(hub, t["id"])[0]["status"] == "failed")
    # status ghi DB trước khi phát event; cầu dao ghi nhận qua call_soon ở nhịp loop sau → chờ, không kiểm ngay
    await settle(lambda: hub.fallback.breaker.state()["state"] == "open")
    await settle(lambda: hub.tasks.row(t["id"])["wait_reason"] == "provider_down")
    await asyncio.sleep(0.2)
    assert len(task_runs(hub, t["id"])) == 1  # chờ resume cùng provider, không tạo run
    hub.config.set("runtime.ollama.fallback_after_s", 0)
    hub.dispatcher.kick()
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done", 10)
    rs = runs_of(hub, t["id"])
    assert rs[-1]["provider"] == "cloud" and not rs[-1]["resumed_from_session"]
    assert rs[-1]["prompt"].startswith("[cfharness] A previous attempt") and "sửa repo" in rs[-1]["prompt"]
    assert hub.tasks.row(t["id"])["attempts"] == 1


async def test_task_retry_never_resumes_across_backends(make_hub):
    """Run ollama crashed (resumable) → người đổi agent sang cloud → retry mở session MỚI, không resume session ollama."""
    hub, rt = make_hub()

    def script(spec):
        if spec.provider == "ollama":
            hub.agents.update("w", {"provider": "cloud"})  # người đổi agent sang cloud trong lúc run ollama đang chạy
            return {"crash": True}
        return {"text": "ok"}

    rt.script = script
    _team(hub)
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "x", "body": "y"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done", 10)
    rs = runs_of(hub, t["id"])
    assert rs[-1]["provider"] == "cloud" and not rs[-1]["resumed_from_session"]


async def test_task_resume_same_provider_kept(make_hub):
    """Ngược lại: cùng provider → retry resume như cũ (FR-TK-05)."""
    hub, rt = make_hub(Script(ollama=[{"crash": True}, {"text": "ok"}]))
    _team(hub)
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "x", "body": "y"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done", 10)
    rs = runs_of(hub, t["id"])
    assert rs[-1]["provider"] == "ollama" and rs[-1]["resumed_from_session"] == rs[0]["session_id"]


async def test_task_local_only_never_falls_back(make_hub):
    hub, rt = make_hub()
    _team(hub, data_policy="local_only")
    open_breaker(hub)
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "x", "body": "y"})
    await settle(lambda: hub.tasks.row(t["id"])["wait_reason"] == "provider_down")
    await asyncio.sleep(0.2)
    assert not task_runs(hub, t["id"])


async def test_task_reassigned_from_local_only_never_falls_back(make_hub):
    """Task đã có run local_only (nhãn dính theo task) → giao lại cho agent ollama không nhãn: vẫn không fallback."""
    hub, rt = make_hub(Script(ollama=[UNAVAILABLE]))
    _team(hub, data_policy="local_only", extra=[{"id": "w2", "provider": "ollama"}])
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "x", "body": "riêng tư"})
    await settle(lambda: runs_of(hub, t["id"]) and runs_of(hub, t["id"])[0]["status"] == "failed", 10)
    open_breaker(hub)
    hub.tasks.update(t["id"], {"assignee_agent_id": "w2"})
    hub.dispatcher.kick()
    await settle(lambda: hub.tasks.row(t["id"])["wait_reason"] == "provider_down")
    await asyncio.sleep(0.2)
    assert all(r["provider"] == "ollama" for r in runs_of(hub, t["id"]))
    assert not events_of(hub, "provider.fallback")


async def test_rate_limit_gate_prevents_fallback(make_hub):
    hub, rt = make_hub()
    _team(hub)
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    open_breaker(hub)
    _close_gate(hub)
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "x", "body": "y"})
    await settle(lambda: hub.tasks.row(t["id"])["wait_reason"] == "rate_limit_reset")
    r = hub.runs.submit("loc", "ad-hoc")  # (a) cloud bị chặn → giữ ollama, chờ trong hàng đợi
    assert r["provider"] == "ollama"
    await settle(lambda: hub.runs.queue_wait.get(r["id"]) == "provider_down")
    hub.fallback.sweep_queued()
    assert hub.store.get_run(r["id"])["status"] == "queued"
    assert not task_runs(hub, t["id"]) and not events_of(hub, "provider.fallback")


async def test_auth_block_prevents_fallback(make_hub):
    hub, rt = make_hub(Script(ollama=[UNAVAILABLE]))
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    hub.store.state_set("auth_block", {"message": "Not logged in", "at": "x"})
    r = hub.runs.submit("loc", "việc")  # cầu dao đóng → chạy ollama → hỏng trước tool_use
    await hub.runs.wait(r["id"], 10)
    await settle(lambda: r["id"] in hub.fallback.waiting())
    assert hub.fallback.waiting()[r["id"]]["wait_reason"] == "auth"
    assert not hub.store.get_run(r["id"]).get("continued_in_run_id")
    hub.runs.clear_auth_block()
    open_breaker(hub)
    new = hub.fallback.sweep_pending()
    assert len(new) == 1 and hub.store.get_run(new[0])["provider"] == "cloud"
    await hub.runs.wait(new[0], 10)


# ============================================================================ ngân sách
async def test_day_budget_blocks_fallback(make_hub):
    hub, rt = make_hub(Script(ollama=[UNAVAILABLE]), **{"budget.hub_usd_per_day": 0.5})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    hub.agents.create({"id": "cl", "name": "C"})
    spent = hub.runs.submit("cl", "tiêu tiền")
    rt.script = lambda spec: {"cost": 0.6} if spec.provider == "cloud" else dict(UNAVAILABLE)
    await hub.runs.wait(spent["id"], 10)
    r = hub.runs.submit("loc", "việc")
    await hub.runs.wait(r["id"], 10)
    await settle(lambda: r["id"] in hub.fallback.waiting())
    assert hub.fallback.waiting()[r["id"]]["wait_reason"] == "budget"


async def test_fallback_usd_per_day_cap(make_hub):
    script = Script(ollama=[UNAVAILABLE], cloud=[{"cost": 0.6}])
    hub, rt = make_hub(script, **{"runtime.ollama.fallback_usd_per_day": 0.5, "runs.default_max_budget_usd": 2.0})
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    open_breaker(hub)
    r1 = hub.runs.submit("loc", "v1")
    assert r1["provider"] == "cloud" and r1["max_budget_usd"] == 0.5  # trần run fallback ≤ phần còn lại của trần fallback
    await hub.runs.wait(r1["id"], 10)
    assert hub.fallback.fallback_left() < 0
    r2 = hub.runs.submit("loc", "v2")  # trần fallback đã hết → không fallback, giữ ollama chờ
    assert r2["provider"] == "ollama"
    with pytest.raises(Blocked) as ei:
        hub.runs.submit("loc", "v3", fallback={"code": "provider_unavailable"})
    assert ei.value.data["wait_reason"] == "budget"
    _team(hub)
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "x", "body": "y"})
    await settle(lambda: hub.tasks.row(t["id"])["wait_reason"] == "budget")


# ============================================================================ (d) tràn khi bận
async def test_busy_overflow_task_goes_cloud(make_hub):
    hub, rt = make_hub(Script(ollama=[{"hold": True}]), **{"runtime.ollama.busy_overflow_s": 0})
    _team(hub)
    hub.agents.create({"id": "solo", "name": "solo", "provider": "ollama"})
    hold = hub.runs.submit("solo", "giữ slot")
    await settle(lambda: hold["id"] in hub.runs.active)
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "x", "body": "y"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done", 10)
    r = runs_of(hub, t["id"])[0]
    assert r["provider"] == "cloud" and r["run_opts"]["fallback_code"] == "provider_busy"
    assert [e for e in events_of(hub, "provider.fallback") if e.payload["fail_code"] == "provider_busy"]
    # run người giao (P0) không bao giờ tràn
    second = hub.runs.submit("solo", "ad-hoc thứ hai")
    await settle(lambda: hub.runs.queue_wait.get(second["id"]) == "provider_busy")
    assert second["provider"] == "ollama"
    rt.release()
    await hub.runs.wait(hold["id"], 10)
    await settle(lambda: second["id"] in hub.runs.active)
    await rt.release_held(second["id"])
    await hub.runs.wait(second["id"], 10)


async def test_busy_waits_below_threshold_and_local_only_never_overflows(make_hub):
    hub, rt = make_hub(Script(ollama=[{"hold": True}]), **{"runtime.ollama.busy_overflow_s": 3600})
    _team(hub)
    hub.agents.create({"id": "solo", "name": "solo", "provider": "ollama"})
    hold = hub.runs.submit("solo", "giữ slot")
    await settle(lambda: hold["id"] in hub.runs.active)
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "x", "body": "y"})
    await settle(lambda: hub.tasks.row(t["id"])["wait_reason"] == "provider_busy")
    hub.config.set("runtime.ollama.busy_overflow_s", 0)
    hub.agents.update("w", {"data_policy": "local_only"})
    hub.dispatcher.kick()
    await asyncio.sleep(0.3)
    assert hub.tasks.row(t["id"])["wait_reason"] == "provider_busy" and not task_runs(hub, t["id"])
    rt.release()
    await hub.runs.wait(hold["id"], 10)


# ============================================================================ hàng đợi + chống dao động
async def test_queued_run_rerouted_when_breaker_opens(make_hub):
    hub, rt = make_hub(Script(ollama=[{"hold": True}]))
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    a = hub.runs.submit("loc", "a")
    await settle(lambda: a["id"] in hub.runs.active)
    b = hub.runs.submit("loc", "việc b")
    await settle(lambda: hub.runs.queue_wait.get(b["id"]) == "provider_busy")
    open_breaker(hub)
    hub.runs.tick()
    await settle(lambda: (hub.store.get_run(b["id"]) or {}).get("continued_in_run_id"))
    old = hub.store.get_run(b["id"])
    assert old["status"] == "cancelled"
    nr = hub.store.get_run(old["continued_in_run_id"])
    assert nr["provider"] == "cloud" and nr["prompt"] == "việc b" and nr["parent_run_id"] == b["id"]
    await hub.runs.wait(nr["id"], 10)
    rt.release()
    await hub.runs.wait(a["id"], 10)


async def test_fallen_back_chain_stays_on_cloud(make_hub):
    """Chuỗi retry của task đã fallback ở lại cloud dù cầu dao đã đóng (chống dao động)."""
    script = Script(ollama=[UNAVAILABLE, {"text": "ok"}], cloud=[{"subtype": "error_during_execution", "error_text": "boom"}, {"text": "ok"}])
    hub, rt = make_hub(script)
    _team(hub)
    t = hub.tasks.create({"team": "t", "assignee": "w", "title": "x", "body": "y", "max_retries": 5})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done", 10)
    rs = runs_of(hub, t["id"])
    assert [r["provider"] for r in rs] == ["ollama", "cloud", "cloud"]
    assert rs[2]["run_opts"]["fallback_from"] == "ollama"
    assert len(events_of(hub, "provider.fallback")) == 1  # chỉ lần fallback thật phát event


# ============================================================================ thông báo
def test_notify_text_is_fixed_metadata_only(hub_home):
    secret = "http://10.0.0.5:11434 lỗi bí mật"
    down = format_message(make_event("provider.down", None, {"provider": "ollama", "error": secret, "base_url": secret}, source="hub"))
    assert down and secret not in down and "10.0.0.5" not in down
    assert format_message(make_event("provider.up", None, {"provider": "ollama"}, source="hub"))
    for st in ("open", "half_open", "closed"):
        assert format_message(make_event("provider.breaker", None, {"provider": "ollama", "state": st, "cooldown_s": 600}, source="hub"))
    h = Hub(hub_home)
    try:
        for ch in ("telegram", "slack"):
            evs = h.config.get(f"notify.{ch}.events")
            assert {"provider.down", "provider.up", "provider.breaker"} <= set(evs)
            assert "provider.fallback" not in evs  # chỉ đổi trạng thái — không báo từng run
    finally:
        h.store.close()


def test_event_types_registered():
    from cfharness.events import EVENT_LEVELS

    schema = json.load(open("docs/schema/event.v1.json", encoding="utf-8"))
    for t in ("provider.fallback", "provider.breaker"):
        assert t in EVENT_LEVELS and t in json.dumps(schema)


def test_fallback_config_validation(hub_home):
    h = Hub(hub_home)
    try:
        h.config.set("runtime.ollama.fallback_after_s", 30)
        with pytest.raises(ValueError):
            h.config.set("runtime.ollama.fallback_after_s", -1)
        h.config.set("runtime.ollama.fallback_model", "claude-sonnet-5")
        with pytest.raises(ValueError):
            h.config.set("runtime.ollama.fallback_model", "qwen2.5:14b")
    finally:
        h.store.close()


def test_fallback_off_by_default(hub_home):
    """Chủ repo 2026-12-03: mặc định Ollama lỗi → báo lỗi / chờ, KHÔNG sang cloud."""
    h = Hub(hub_home, runtime=ScriptedRuntime(Script()))
    h.config.set("runtime.ollama.enabled", True)
    assert h.config.get("runtime.ollama.fallback") is False
    assert h.fallback.enabled() is False
    h.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    open_breaker(h)
    r = h.runs.submit("loc", "làm việc này")  # cầu dao mở: bật fallback thì thành run cloud (test_resolution_falls_back_when_breaker_open)
    assert r["provider"] == "ollama" and not (r.get("run_opts") or {}).get("fallback_from")
