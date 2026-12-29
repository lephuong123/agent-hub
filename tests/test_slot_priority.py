"""Việc nền (review học, eval, curator) nhường slot toàn hub (`hub.max_concurrent_runs`) cho việc của người: task đang chờ slot nằm ở
dispatcher (`ready`, `wait_reason=concurrency`), KHÔNG ở `RunManager.queue`. Không gọi claude: ScriptedRuntime."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from cfharness.hub import Hub
from cfharness.runs import YIELD_WAIT
from cfharness.web import present as P
from m3_fake import ScriptedRuntime

REVIEW = {"kind": "review", "run_opts": {"learning_review": True, "read_only": True}}
EVAL = {"kind": "eval", "run_opts": {"no_session_persistence": True}}
CURATOR = {"kind": "curator", "run_opts": {"learning_review": True, "read_only": True, "curator_pass": True}}


async def settle(cond, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.01)
        if cond():
            return
    raise AssertionError("hết giờ")


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(limit=1, script=lambda spec: {"hold": True}, tick_s=3600, **cfg):
        """`tick_s` lớn: mọi chuyển động phải do sự kiện, không nhờ vòng định kỳ của dispatcher."""
        rt = ScriptedRuntime(script)
        h = Hub(hub_home, runtime=rt)
        h.config.set("tasks.tick_s", tick_s)
        h.config.set("hub.max_concurrent_runs", limit)
        for k, v in cfg.items():
            h.config.set(k.replace("__", "."), v)
        h.start()
        for a in ("w", "bg", "x"):
            h.agents.create({"id": a, "name": a})
        hubs.append(h)
        return h, rt

    yield _make
    for h in hubs:
        h.runs.shutting_down = True
        h.store.close()


def status(h, run):
    return h.store.get_run(run["id"])["status"]


def task(h, assignee="w", title="t"):
    return h.tasks.create({"assignee": assignee, "title": title, "body": "x"})


def wait_of(h, t):
    return h.tasks.row(t["id"])["wait_reason"]


async def finish(h, rt, run):
    await settle(lambda: status(h, run) == "running" and run["id"] in rt.gates)
    rt.release(run["id"])
    await h.runs.wait(run["id"], 5)


def age(h, run, seconds):
    h.store.update_run(run["id"], {"queued_at": (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()})


@pytest.mark.parametrize("bg", [REVIEW, EVAL, CURATOR], ids=["review", "eval", "curator"])
async def test_freed_slot_goes_to_ready_task_not_background(make_hub, bg):
    h, rt = make_hub()
    first = h.runs.submit("x", "giữ slot")
    b = h.runs.submit("bg", "việc nền", **bg)
    t = task(h)
    await settle(lambda: wait_of(h, t) == "concurrency")
    await finish(h, rt, first)
    await settle(lambda: h.tasks.row(t["id"])["status"] == "running")
    assert status(h, b) == "queued" and h.runs.queue_wait[b["id"]] == YIELD_WAIT
    tr = h.store.get_run(h.tasks.row(t["id"])["current_run_id"])
    await finish(h, rt, tr)  # hết việc chờ → việc nền chạy
    await settle(lambda: status(h, b) == "running")
    assert b["id"] not in h.runs.queue_wait


async def test_idle_hub_starts_background_at_once(make_hub):
    h, _ = make_hub()
    b = h.runs.submit("bg", "review", **REVIEW)
    assert b["id"] in h.runs.active


async def test_queued_work_run_goes_before_background(make_hub):
    h, rt = make_hub()
    first = h.runs.submit("x", "giữ slot")
    b = h.runs.submit("bg", "review", **REVIEW)
    work = h.runs.submit("w", "người giao")
    await finish(h, rt, first)
    assert work["id"] in h.runs.active and list(h.runs.queue) == [b["id"]]


async def test_work_blocked_by_other_reason_does_not_hold_background(make_hub):
    h, rt = make_hub()
    first = h.runs.submit("x", "giữ slot")
    b = h.runs.submit("bg", "review", **REVIEW)
    t = task(h)
    await settle(lambda: wait_of(h, t) == "concurrency")
    h.agents.set_paused("w", True)
    h.dispatcher.tick()
    assert wait_of(h, t) == "agent_paused"
    await finish(h, rt, first)
    assert b["id"] in h.runs.active


async def test_task_stops_waiting_for_slot_releases_background(make_hub):
    """`wait_reason` cũ (concurrency) trong khi agent vừa bị dừng: dispatcher tính lại lý do rồi thả việc nền, slot không để trống."""
    h, rt = make_hub()
    first = h.runs.submit("x", "giữ slot")
    b = h.runs.submit("bg", "review", **REVIEW)
    t = task(h)
    await settle(lambda: wait_of(h, t) == "concurrency")
    h.store.conn.execute("UPDATE agents SET status='paused' WHERE id='w'")
    await finish(h, rt, first)
    await settle(lambda: b["id"] in h.runs.active)
    assert wait_of(h, t) == "agent_paused"


async def test_stuck_queued_work_does_not_deadlock_task_and_background(make_hub):
    """Run việc kẹt trong hàng đợi (agent dừng) vẫn chiếm chỗ của task → task chưa chạy được → việc nền không chờ nó."""
    h, rt = make_hub()
    first = h.runs.submit("x", "giữ slot")
    h.runs.submit("w", "của agent sắp dừng")
    b = h.runs.submit("bg", "review", **REVIEW)
    h.agents.set_paused("w", True)
    t = task(h, assignee="x")
    await settle(lambda: wait_of(h, t) == "concurrency")
    await finish(h, rt, first)
    await settle(lambda: b["id"] in h.runs.active)


async def test_aged_background_is_treated_like_work(make_hub):
    h, rt = make_hub()
    first = h.runs.submit("x", "giữ slot")
    b = h.runs.submit("bg", "review", **REVIEW)
    t = task(h)
    await settle(lambda: wait_of(h, t) == "concurrency")
    age(h, b, 3601)
    await finish(h, rt, first)
    assert b["id"] in h.runs.active and h.tasks.row(t["id"])["status"] == "ready"


async def test_zero_means_never_yield(make_hub):
    h, rt = make_hub(hub__background_yield_max_s=0)
    first = h.runs.submit("x", "giữ slot")
    b = h.runs.submit("bg", "review", **REVIEW)
    t = task(h)
    await settle(lambda: wait_of(h, t) == "concurrency")
    await finish(h, rt, first)
    assert b["id"] in h.runs.active


async def test_unlimited_hub_never_checks_waiting_work(make_hub, monkeypatch):
    h, _ = make_hub(limit=None)
    monkeypatch.setattr(h.runs, "_work_waiting", lambda *a: (_ for _ in ()).throw(AssertionError("không được xét")))
    t = task(h)
    h.store.conn.execute("UPDATE tasks SET wait_reason='concurrency' WHERE id=?", (t["id"],))
    runs = [h.runs.submit("bg", "review", **REVIEW), h.runs.submit("x", "việc"), h.runs.submit("bg", "eval", **EVAL)]
    assert all(r["id"] in h.runs.active for r in runs)


async def test_waiting_work_is_checked_only_when_background_could_start(make_hub, monkeypatch):
    h, rt = make_hub(limit=2)
    calls = []
    real = h.runs._work_waiting
    monkeypatch.setattr(h.runs, "_work_waiting", lambda q: calls.append(1) or real(q))
    h.runs.submit("x", "a")
    h.runs.submit("w", "b")
    bs = [h.runs.submit("bg", f"review {i}", **REVIEW) for i in range(3)]
    h.runs.tick()
    assert calls == []  # hub đầy → không truy vấn
    task(h)
    await settle(lambda: len(rt.gates) == 2)
    rt.release(next(iter(h.runs.active)))
    await settle(lambda: calls)
    n = len(calls)
    h.runs.tick()
    assert len(calls) - n <= 1  # nhiều việc nền chờ → tối đa một lần mỗi tick
    assert [r for r in h.runs.queue if r in {b["id"] for b in bs}] == [b["id"] for b in bs][-len(h.runs.queue):]  # vẫn FIFO


async def test_task_reviewer_run_is_work(make_hub):
    """Run reviewer của task cũng mang kind `review` nhưng là việc của người: không nhường."""
    h, rt = make_hub()
    first = h.runs.submit("x", "giữ slot")
    rv = h.runs.submit("bg", "chấm task", kind="review", run_opts={"read_only": True, "hub_self": "reviewer"})
    t = task(h)
    await settle(lambda: wait_of(h, t) == "concurrency")
    await finish(h, rt, first)
    assert rv["id"] in h.runs.active


async def test_yielding_background_does_not_make_its_agent_busy(make_hub):
    h, rt = make_hub()
    h.agents.update("w", {"limits": {"max_concurrent_runs": 1}})
    first = h.runs.submit("x", "giữ slot")
    b = h.runs.submit("w", "eval của chính agent nhận task", **EVAL)
    t = task(h)
    await settle(lambda: wait_of(h, t) == "concurrency")  # không phải agent_busy
    await finish(h, rt, first)
    await settle(lambda: h.tasks.row(t["id"])["status"] == "running")
    assert status(h, b) == "queued"


async def test_running_background_is_not_stopped(make_hub):
    h, _ = make_hub()
    b = h.runs.submit("bg", "review", **REVIEW)
    t = task(h)
    await settle(lambda: wait_of(h, t) == "concurrency" and status(h, b) == "running")
    h.dispatcher.tick()
    assert b["id"] in h.runs.active


async def test_eval_gate_timeout_excludes_time_spent_yielding(make_hub):
    """`eval.run_timeout_s` không tính lúc nhường slot; nếu tính, hub bận là mẫu eval bị huỷ và chấm 0 điểm."""
    h, rt = make_hub(script=lambda spec: {"hold": True} if "giữ slot" in spec.prompt else {"text": "ok"})
    first = h.runs.submit("x", "giữ slot")
    e = h.runs.submit("bg", "eval", **EVAL)
    waiting = asyncio.create_task(h.evals.gate._wait_run(e["id"], 0.3))
    await asyncio.sleep(0.8)
    assert not waiting.done()
    await finish(h, rt, first)
    assert (await asyncio.wait_for(waiting, 5))["status"] == "completed"


def test_config_validation_and_labels(hub_home):
    from cfharness.manager.ops import WAIT_TEXT

    h = Hub(hub_home, runtime=ScriptedRuntime(lambda s: {}))
    try:
        assert h.config.get("hub.background_yield_max_s") == 3600
        for bad in (-1, True, "x", None, 1.5):
            with pytest.raises(ValueError):
                h.config.set("hub.background_yield_max_s", bad)
        h.config.set("hub.background_yield_max_s", 0)
    finally:
        h.store.close()
    assert P.display_state("run", "queued", queue_wait=YIELD_WAIT) == YIELD_WAIT
    assert P.run_status(YIELD_WAIT)[0].startswith("Nhường slot")
    assert YIELD_WAIT in P.WAIT_REASON and YIELD_WAIT in WAIT_TEXT


async def test_eval_gate_gives_one_more_timeout_after_yield_expires(make_hub):
    h, _ = make_hub()
    h.runs.submit("x", "giữ slot")
    e = h.runs.submit("bg", "eval", **EVAL)
    waiting = asyncio.create_task(h.evals.gate._wait_run(e["id"], 0.4))
    await asyncio.sleep(0.2)
    age(h, e, 4000)
    await asyncio.sleep(0.35)  # hạn đầu đã qua, vừa hết nhường → chưa bỏ cuộc
    assert not waiting.done()
    with pytest.raises(asyncio.TimeoutError):  # hàng đợi thường quá hạn → như trước
        await asyncio.wait_for(waiting, 3)
