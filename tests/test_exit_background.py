"""CLI không thoát sau `result` vì còn task nền: `keep_alive` không phải hoạt động, và hub chờ đúng việc cần chờ.

Fixture `tests/fixtures/claude-2.1.358/exit-*.jsonl` rút từ 4 run thật (chỉ giữ khung event và mốc thời gian, nội dung đã thay):
`exit-dev-server` = run đã `task_block` rồi treo 112 phút vì dev server; ba run còn lại có việc nền thật dài tới 2 giờ."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from cfharness.claude_adapter import ClaudeStreamAdapter, never_ending_tool
from cfharness.config import DEFAULTS
from cfharness.events import EVENT_LEVELS, NOT_PERSISTED
from cfharness.hub import Hub
from cfharness.prompt import LONG_COMMANDS
from cfharness.runtime import ClaudeCliRuntime
from cfharness.runtime.claude_cli import exit_wait_s
from conftest import FIXTURES, fake_cli

CFG = DEFAULTS["runtime"]["claude"]
DIR = FIXTURES / "claude-2.1.358"
SERVER = "cd /repo && npm start > dev.log 2>&1"
JOB = "bash job.sh > job.log 2>&1"


def replay(lines, cfg=CFG, adapter=None):
    """Phát lại log với đồng hồ của log. Trả (thời điểm hub cắt tính từ `result` gần nhất | None, số lượt đã xong lúc đó)."""
    ad = adapter or ClaudeStreamAdapter("a", "r")
    last = None
    beats = 0  # keep_alive cuối log (không có dòng nào sau) → suy thời gian từ nhịp 30 s
    for line in lines:
        o = json.loads(line)
        if o["type"] == "keep_alive":
            beats += 1
            ad.feed(line)
            continue
        stamp = o.get("written_at") or o.get("timestamp")
        now = datetime.fromisoformat(stamp).timestamp() if stamp else last
        wait = exit_wait_s(ad, cfg)
        if ad.result_count and wait is not None and last is not None and now - last >= wait:
            return wait, ad.result_count
        ad.feed(line)
        last, beats = now, 0
    wait = exit_wait_s(ad, cfg)
    return (wait, ad.result_count) if wait is not None and beats * 30 >= wait else (None, ad.result_count)


def bg(command, tool_id="T1", task_id="b1", name="Bash", **inp):
    """Các dòng CLI phát khi agent chạy một lệnh nền."""
    return [
        {"type": "system", "subtype": "init", "model": "m"},
        {"type": "assistant", "message": {"id": "m1", "content": [{"type": "tool_use", "id": tool_id, "name": name,
                                                                    "input": {"command": command, **inp}}]}},
        {"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": task_id}]},
        {"type": "system", "subtype": "task_started", "task_id": task_id, "tool_use_id": tool_id, "is_backgrounded": True},
    ]


def signal(op, ok=True):
    body = json.dumps({"ok": True, "recorded": op}) if ok else "task_block cần reason"
    return [
        {"type": "assistant", "message": {"id": "m2", "content": [{"type": "tool_use", "id": "S1", "name": f"mcp__hub-self__{op}", "input": {}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "S1", "is_error": not ok,
                                                   "content": [{"type": "text", "text": body}]}]}},
    ]


RESULT = {"type": "result", "subtype": "success", "result": "ok"}


def fed(*objs):
    ad = ClaudeStreamAdapter("a", "r")
    for o in objs:
        ad.feed(o)
    return ad


# ------------------------------------------------------------------------------------------------------------ keep_alive


def test_keep_alive_is_known_and_not_persisted():
    ad = ClaudeStreamAdapter("a", "r")
    evs = ad.feed('{"type":"keep_alive"}')
    assert [e.type for e in evs] == ["cli.keep_alive"] and ad.unknown_count == 0
    assert EVENT_LEVELS["cli.keep_alive"] == "debug" and "cli.keep_alive" in NOT_PERSISTED and not evs[0].persisted


# ------------------------------------------------------------------------------------------------------------ chính sách


def test_wait_policy():
    grace, server, finite = CFG["exit_grace_s"], CFG["background_server_wait_s"], CFG["background_wait_s"]
    assert grace < server < finite
    assert exit_wait_s(fed(RESULT), CFG) == grace  # không task nền
    assert exit_wait_s(fed(*bg(JOB), RESULT), CFG) == finite
    assert exit_wait_s(fed(*bg(SERVER), RESULT), CFG) == server
    # có việc hữu hạn bên cạnh server → chờ việc đó
    mixed = [*bg(SERVER), *bg(JOB, "T2", "b2")[1:2],
             {"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "b1"}, {"task_id": "b2"}]}]
    assert exit_wait_s(fed(*mixed, RESULT), CFG) == finite
    # agent đã báo xong/bị chặn với hub → không chờ gì nữa; báo HỎNG thì vẫn chờ
    for op in ("task_complete", "task_block", "task_request_review"):
        assert exit_wait_s(fed(*bg(JOB), *signal(op), RESULT), CFG) == grace
        assert exit_wait_s(fed(*bg(JOB), *signal(op, ok=False), RESULT), CFG) == finite


def test_wait_policy_turn_open_and_task_end():
    ad = fed(*bg(JOB), RESULT)
    ad.feed({"type": "system", "subtype": "task_updated", "task_id": "b1", "patch": {"status": "completed"}})
    assert exit_wait_s(ad, CFG) == CFG["exit_grace_s"]
    ad.feed({"type": "system", "subtype": "init"})  # lượt mới do task nền xong: đang làm việc, không cắt
    assert exit_wait_s(ad, CFG) is None
    ad.feed(RESULT)
    assert exit_wait_s(ad, CFG) == CFG["exit_grace_s"]


def test_foreground_task_and_subagent_lines():
    fg = {"type": "system", "subtype": "task_started", "task_id": "f1", "tool_use_id": "T9", "is_backgrounded": False}
    assert exit_wait_s(fed(fg, RESULT), CFG) == CFG["exit_grace_s"]
    moved = {"type": "system", "subtype": "task_updated", "task_id": "f1", "patch": {"is_backgrounded": True}}
    ad = fed(fg, moved, RESULT)
    assert exit_wait_s(ad, CFG) == CFG["background_wait_s"]
    # subagent nền còn nói sau `result` không phải lượt chính mới
    ad.feed({"type": "assistant", "parent_tool_use_id": "T9", "message": {"content": [{"type": "text", "text": "x"}]}})
    assert exit_wait_s(ad, CFG) == CFG["background_wait_s"]


def test_wait_limits_are_configurable():
    job, srv = fed(*bg(JOB), RESULT), fed(*bg(SERVER), RESULT)
    assert exit_wait_s(job, {**CFG, "background_wait_s": 90}) == 90
    assert exit_wait_s(srv, {**CFG, "background_server_wait_s": 0}) == CFG["background_wait_s"]  # tắt mức riêng cho server
    assert exit_wait_s(job, {**CFG, "background_wait_s": 0}) is None  # không trần riêng (max_runtime_s vẫn áp)
    assert exit_wait_s(srv, {**CFG, "background_wait_s": 0}) == CFG["background_server_wait_s"]


@pytest.mark.parametrize("cmd", [
    SERVER, "npm run dev", "yarn start:local", "pnpm run test:watch", "PORT=3001 npm start", "cfharness slot run -- npm start > x.log 2>&1",
    "npx vite --port 3000", "python -m http.server 8791 --bind 127.0.0.1", "uv run uvicorn app:app", "webpack serve", "npx tsc --watch",
    "tail -n +1 -f x.log", "npm run dev | tee dev.log",
])
def test_never_ending_commands(cmd):
    assert never_ending_tool("Bash", {"command": cmd})


@pytest.mark.parametrize("cmd", [
    JOB, "cfharness deps ensure . 2>&1 | tail -30", "npm run build", "npx vite build", "npm run test:ci", "timeout 60 npm start",
    "npm start & sleep 20; curl localhost:3000; kill %1", "gh pr checks 12 --watch", "tail -60 x.log", "npm run dev-build",
    "npx jest --watch=false", "", "cat > x <<E\nnpm start\nE",
])
def test_finite_commands(cmd):
    assert not never_ending_tool("Bash", {"command": cmd})


def test_persistent_monitor_is_never_ending():
    assert never_ending_tool("Monitor", {"command": JOB, "persistent": True})
    assert not never_ending_tool("Monitor", {"command": "tail -f x.log", "timeout_ms": 200000})  # CLI tự dừng khi hết hạn


# ------------------------------------------------------------------------------------------------------------ phát lại run thật


@pytest.mark.parametrize("name,expected", [
    ("exit-dev-server", (60, 1)),  # đã task_block → dừng sau grace, trước đây treo 112 phút
    ("exit-audit-queues", (None, 5)),  # chờ dài nhất 1 giờ 59 phút 29 giây
    ("exit-audit-complete", (None, 5)),
    ("exit-install-tests", (None, 6)),
])
def test_replay_recorded_runs(name, expected):
    assert replay((DIR / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()) == expected


# ------------------------------------------------------------------------------------------------------------ đồng hồ


async def test_machine_sleep_is_not_idle_time(monkeypatch):
    """Máy ngủ nhiều giờ khi đang chờ việc nền thật: lúc thức dậy không được coi là đã im lặng ngần ấy giờ."""
    rt = ClaudeCliRuntime({**CFG, "background_wait_s": 300})
    loop = asyncio.get_running_loop()
    clock = {"t": 1000.0}
    timers = []
    fake = SimpleNamespace(time=lambda: clock["t"], call_later=lambda d, fn, *a: timers.append((clock["t"] + d, fn, a)) or SimpleNamespace(cancel=lambda: None),
                           create_task=loop.create_task)
    monkeypatch.setattr("cfharness.runtime.claude_cli.asyncio.get_running_loop", lambda: fake)
    stopped = []

    async def stop(handle, grace_s=10.0):
        stopped.append(clock["t"])

    monkeypatch.setattr(rt, "stop", stop)
    h = SimpleNamespace(run_id="r", stop_requested=False, adapter=fed(*bg(JOB), RESULT),
                        internal={"proc": SimpleNamespace(returncode=None), "last_line_at": 1000.0})
    rt._arm_exit_grace(h)

    def fire(late=0.0):
        due, fn, a = timers.pop()
        clock["t"] = due + late
        fn(*a)

    fire()
    fire(late=8 * 3600)
    assert timers and "exit_grace_stopped" not in h.internal
    while timers:
        fire()
    await asyncio.sleep(0)
    assert h.internal["exit_grace_stopped"] and len(stopped) == 1
    assert 300 <= clock["t"] - 1000 - 8 * 3600 <= 360


# ------------------------------------------------------------------------------------------------------------ tiến trình giả


async def _run(hub_home, tmp_path, prompt, **cfg):
    h = Hub(hub_home, runtime=ClaudeCliRuntime({**CFG, "binary": str(fake_cli(tmp_path, Path(__file__).parent / "fake_claude.py")), **cfg}))
    h.start()
    try:
        h.agents.create({"id": "l", "name": "L", "limits": {"max_runtime_s": 60}})
        run = h.runs.submit("l", prompt)
        t0 = asyncio.get_running_loop().time()
        final = await h.runs.wait(run["id"], 45)
        return final, asyncio.get_running_loop().time() - t0, [e.type for e in h.store.query_events(run_id=run["id"], limit=500)]
    finally:
        h.store.close()


async def test_keep_alive_does_not_hold_a_reported_run(hub_home, tmp_path):
    """Dev server nền + `keep_alive` đều đặn, agent đã `task_complete` → dừng sau grace, giữ kết quả."""
    final, took, types = await _run(hub_home, tmp_path, "bgserver reported", exit_grace_s=1)
    assert final["outcome"] == "completed" and final["summary"] == "ok" and took < 30
    assert "raw.unknown" not in types and "cli.keep_alive" not in types


async def test_unreported_server_is_stopped_at_its_own_limit(hub_home, tmp_path):
    final, took, _ = await _run(hub_home, tmp_path, "bgserver", exit_grace_s=1, background_server_wait_s=3)
    assert final["outcome"] == "completed" and final["summary"] == "ok" and 3 <= took < 30


async def test_finite_background_work_opens_the_next_turn(hub_home, tmp_path):
    """Việc nền dài hơn grace: hub chờ, lượt sau (`init` thứ 2) chạy trọn và kết quả của NÓ là kết quả run."""
    final, _, _ = await _run(hub_home, tmp_path, "bgjob", exit_grace_s=1, background_server_wait_s=1)
    assert final["outcome"] == "completed" and final["summary"] == "after background"


# ------------------------------------------------------------------------------------------------------------ prompt


def test_prompt_tells_agent_to_stop_servers_and_wait_in_foreground():
    assert "stop every dev server" in LONG_COMMANDS and "foreground" in LONG_COMMANDS
