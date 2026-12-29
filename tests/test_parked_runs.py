"""Run ĐỖ (lượt đã xong, chỉ chờ lệnh nền của chính nó) không tính vào `hub.max_concurrent_runs`. Runtime giả nhận từng dòng stream-json
do test đẩy vào, đúng thứ tự CLI thật phát (đã đối chiếu log 3 run thật: mở lượt mới luôn bằng `system/init`)."""

from __future__ import annotations

import asyncio
import json
import subprocess

import pytest

from cfharness.claude_adapter import ClaudeStreamAdapter
from cfharness.hub import Hub
from cfharness.runs import YIELD_WAIT
from cfharness.runtime import FakeRuntime
from conftest import FIXTURES

INIT = {"type": "system", "subtype": "init", "model": "m"}
RESULT = {"type": "result", "subtype": "success", "result": "ok", "total_cost_usd": 0.001}


def jobs(*ids, kind="local_bash"):
    return {"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": i, "task_type": kind} for i in ids]}


class LiveRuntime(FakeRuntime):
    def __init__(self):
        super().__init__()
        self.lines: dict[str, asyncio.Queue] = {}
        self.stopped: list[str] = []

    async def start(self, spec):
        h = await super().start(spec)
        self.lines[spec.run_id] = asyncio.Queue()
        self.feed(spec.run_id, INIT)
        return h

    def feed(self, run_id, *objs):
        for o in objs:
            self.lines[run_id].put_nowait(o)

    async def events(self, handle):
        handle.spec.stderr_log_path.parent.mkdir(parents=True, exist_ok=True)
        handle.spec.stderr_log_path.write_text("", encoding="utf-8")
        q = self.lines[handle.run_id]
        while True:
            o = await q.get()
            if o is None:
                break
            for ev in handle.adapter.feed(o if isinstance(o, str) else json.dumps(o)):
                yield ev
        handle.exit_code = -2 if handle.stop_requested else 0

    async def stop(self, handle, grace_s=10.0):
        handle.stop_requested = True
        self.stopped.append(handle.run_id)
        self.lines[handle.run_id].put_nowait(None)


async def settle(cond, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.01)
        if cond():
            return
    raise AssertionError("hết giờ")


@pytest.fixture
async def make_hub(hub_home):
    hubs = []

    def _make(limit=1, **cfg):
        rt = LiveRuntime()
        h = Hub(hub_home, runtime=rt)
        h.config.set("tasks.tick_s", 3600)  # mọi chuyển động phải do sự kiện
        h.config.set("hub.max_concurrent_runs", limit)
        for k, v in cfg.items():
            h.config.set(k.replace("__", "."), v)
        h.start()
        for a in ("a", "b", "c", "d"):
            h.agents.create({"id": a, "name": a})
        hubs.append(h)
        return h, rt

    yield _make
    for h in hubs:
        h.runs.shutting_down = True
        tasks = [ar.task for ar in h.runs.active.values() if ar.task]
        for q in h.runs._runtime.lines.values():
            q.put_nowait(None)
        await asyncio.wait(tasks, timeout=3) if tasks else None
        h.store.close()


async def up(h, rt, run):
    await settle(lambda: run["id"] in rt.lines and h.store.get_run(run["id"])["status"] == "running")


async def park(h, rt, run):
    await up(h, rt, run)
    rt.feed(run["id"], jobs("j1"), RESULT)
    await settle(lambda: run["id"] in h.runs.parked())


async def quiet():
    for _ in range(15):
        await asyncio.sleep(0.01)


async def test_parked_run_frees_slot_for_queued_run_and_ready_task(make_hub):
    h, rt = make_hub()
    first = h.runs.submit("a", "x")
    t = h.tasks.create({"assignee": "b", "title": "t", "body": "x"})
    await settle(lambda: h.tasks.row(t["id"])["wait_reason"] == "concurrency")
    await up(h, rt, first)
    rt.feed(first["id"], jobs("j1"), RESULT)
    await settle(lambda: h.tasks.row(t["id"])["status"] == "running")
    assert first["id"] in h.runs.active and h.store.get_run(first["id"])["status"] == "running"
    assert h.status()["running"] == 2 and h.status()["parked"] == 1


async def test_resume_is_active_at_once_never_killed_and_blocks_new_starts(make_hub):
    h, rt = make_hub()
    first = h.runs.submit("a", "x")
    second = h.runs.submit("b", "y")
    third = h.runs.submit("c", "z")
    await park(h, rt, first)
    await settle(lambda: second["id"] in h.runs.active)
    rt.feed(first["id"], jobs(), INIT)  # việc nền xong → CLI mở lượt mới
    await settle(lambda: not h.runs.parked())
    await up(h, rt, second)
    h.runs.tick()
    assert set(h.runs.active) == {first["id"], second["id"]} and rt.stopped == []  # vượt trần tạm thời, không dừng ai
    rt.feed(second["id"], RESULT, None)
    await h.runs.wait(second["id"], 5)
    await quiet()
    assert third["id"] not in h.runs.active  # mới về đúng trần
    rt.feed(first["id"], RESULT, None)
    await settle(lambda: third["id"] in h.runs.active)
    assert h.store.get_run(first["id"])["status"] == "completed"


async def test_cap_limits_total_live_runs(make_hub):
    h, rt = make_hub(hub__parked_runs_max=2)
    runs = [h.runs.submit(a, "x") for a in ("a", "b", "c", "d")]
    for r in runs[:3]:
        await park(h, rt, r)
    await quiet()
    assert len(h.runs.parked()) == 3 and runs[3]["id"] not in h.runs.active  # trần 1 + 2


async def test_cap_zero_keeps_old_behaviour(make_hub):
    h, rt = make_hub(hub__parked_runs_max=0)
    first, second = h.runs.submit("a", "x"), h.runs.submit("b", "y")
    await park(h, rt, first)
    await quiet()
    assert second["id"] not in h.runs.active


async def test_repo_lock_and_agent_limit_still_held_while_parked(make_hub, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    h, rt = make_hub(limit=1, workspace__isolate_busy=False)
    h.agents.update("a", {"limits": {"max_concurrent_runs": 1}})
    first = h.runs.submit("a", "x", cwd=str(repo))
    same_repo = h.runs.submit("b", "y", cwd=str(repo))
    same_agent = h.runs.submit("a", "z")
    other = h.runs.submit("c", "w")
    await park(h, rt, first)
    await settle(lambda: other["id"] in h.runs.active)
    assert h.runs.queue_wait[same_repo["id"]] == "workspace_locked" and same_agent["id"] not in h.runs.active


async def test_throttle_and_admin_policy_still_count_parked(make_hub, monkeypatch):
    h, rt = make_hub(limit=3)
    first = h.runs.submit("a", "x")
    await park(h, rt, first)
    h.store.state_set("rate_limit", {"throttled": True})
    h.config.set("ratelimit.throttle_concurrency", 1)
    second = h.runs.submit("b", "y")
    assert second["id"] not in h.runs.active and h.runs.queue_wait[second["id"]] == "rate_limit"
    h.store.state_set("rate_limit", {})
    from cfharness import admin_policy

    monkeypatch.setattr(admin_policy, "_pol", lambda hub: {"runs": {"max_concurrent": 1}})
    h.runs.tick()
    assert second["id"] not in h.runs.active


@pytest.mark.parametrize("how", ["open_turn", "no_jobs", "subagent", "unknown_type", "failed_result", "line_lost", "approval_hold", "pausing", "steer"])
async def test_uncertain_or_waiting_for_others_is_active(make_hub, how):
    h, rt = make_hub()
    first, second = h.runs.submit("a", "x"), h.runs.submit("b", "y")
    await up(h, rt, first)
    ar = h.runs.active[first["id"]]
    lines = {"open_turn": [jobs("j1")], "no_jobs": [jobs("j1"), jobs(), RESULT], "subagent": [jobs("j1", kind="local_agent"), RESULT],
             "unknown_type": [{"type": "system", "subtype": "task_started", "task_id": "j1", "is_backgrounded": True}, RESULT],
             "failed_result": [jobs("j1"), {**RESULT, "subtype": "error_during_execution", "is_error": True, "result": "rate limit exceeded"}],
             }.get(how, [jobs("j1"), RESULT])
    if how == "approval_hold":
        h.runs.pause_clock(first["id"])
    elif how == "pausing":
        ar.pause_approval_id = "ap_1"
    elif how == "steer":
        ar.handle.internal["steer_pending"] = 1
    rt.feed(first["id"], *lines)
    if how == "line_lost":
        await settle(lambda: h.runs.parked() or second["id"] in h.runs.active)
        rt.feed(first["id"], "{không phải json")
        await settle(lambda: first["id"] not in h.runs.parked())
        return
    await quiet()
    assert h.runs.parked() == [] and second["id"] not in h.runs.active


async def test_background_review_still_yields_when_parked_run_frees_slot(make_hub):
    h, rt = make_hub()
    first = h.runs.submit("a", "x")
    review = h.runs.submit("c", "review", kind="review", run_opts={"learning_review": True, "read_only": True})
    t = h.tasks.create({"assignee": "b", "title": "t", "body": "x"})
    await settle(lambda: h.tasks.row(t["id"])["wait_reason"] == "concurrency")
    await park(h, rt, first)
    await settle(lambda: h.tasks.row(t["id"])["status"] == "running")
    assert review["id"] not in h.runs.active and h.runs.queue_wait[review["id"]] == YIELD_WAIT


async def test_estop_and_shutdown_stop_parked_runs(make_hub):
    h, rt = make_hub(limit=2)
    first, second = h.runs.submit("a", "x"), h.runs.submit("b", "y")
    await park(h, rt, first)
    await h.runs.set_estop(True, reason="t", stop_running=True)
    await settle(lambda: not h.runs.active)
    assert set(rt.stopped) == {first["id"], second["id"]}
    await h.runs.set_estop(False)
    third = h.runs.submit("c", "z")
    await park(h, rt, third)
    await h.runs.shutdown()
    assert third["id"] in rt.stopped and not h.runs.active


def test_real_log_is_parked_only_between_turns():
    ad = ClaudeStreamAdapter("a", "r")
    parked = 0
    for line in (FIXTURES / "claude-2.1.358" / "exit-install-tests.jsonl").read_text(encoding="utf-8").splitlines():
        ad.feed(line)
        if ad.waiting_for_shell_jobs:
            parked += 1
            assert ad.result_count and not ad.turn_open and ad.background
    assert parked


def test_config_validation(hub_home):
    h = Hub(hub_home, runtime=FakeRuntime())
    try:
        assert h.config.get("hub.parked_runs_max") == 2
        for bad in (-1, True, "x", None, 1.5):
            with pytest.raises(ValueError):
                h.config.set("hub.parked_runs_max", bad)
    finally:
        h.store.close()
