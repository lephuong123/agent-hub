"""Độ trễ hook mỗi tool call: realpath nhớ theo MỘT lần phân loại, PostToolUse chạy nền, hook không kéo asyncio."""

from __future__ import annotations

import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from cfharness.guard import pathmemo
from cfharness.guard.classifier import GuardContext, classify
from cfharness.guard.policy import PolicyStore
from cfharness.hub import Hub
from cfharness.observe_hook import add_observe_hooks


@pytest.fixture
def hub(hub_home):
    h = Hub(hub_home)
    yield h
    h.store.close()


@pytest.fixture
def calls(monkeypatch):
    seen: Counter[str] = Counter()
    real = os.path.realpath

    def spy(p, *a, **k):
        seen[str(p)] += 1
        return real(p, *a, **k)

    monkeypatch.setattr(os.path, "realpath", spy)
    return seen


def test_memo_only_lives_inside_scope(calls, tmp_path):
    p = str(tmp_path)
    with pathmemo.scope():
        pathmemo.realpath(p)
        with pathmemo.scope():
            pathmemo.realpath(p)
        pathmemo.realpath(p)
    assert calls[p] == 1
    with pathmemo.scope():  # lệnh kế tiếp hỏi lại đĩa → thấy symlink vừa đổi
        pathmemo.realpath(p)
    pathmemo.realpath(p)
    assert calls[p] == 3


def test_memo_does_not_keep_errors_and_clears_after_exception():
    n = []

    def boom():
        n.append(1)
        raise OSError("x")

    with pytest.raises(OSError), pathmemo.scope():
        with pytest.raises(OSError):
            pathmemo.memo("k", boom)
        pathmemo.memo("k", boom)
    assert len(n) == 2
    assert pathmemo._local.memo is None


def test_many_targets_do_not_rescan_path_dirs(calls, hub_home, tmp_path):
    ctx = GuardContext(policy=PolicyStore(hub_home.home).load(), cwd=tmp_path)
    classify("Bash", {"command": "cp a b"}, ctx)
    one = sum(calls.values())
    calls.clear()
    classify("Bash", {"command": " && ".join(f"cp a{i} b{i}" for i in range(20))}, ctx)
    assert sum(calls.values()) < one * 3  # trước: mỗi đích quét lại toàn bộ $PATH (≈ 20 lần)


@pytest.mark.parametrize("flag", [True, False])
def test_only_post_tool_use_may_run_in_background(flag):
    guard = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "guard || exit 2"}]}]}}
    s, evs = add_observe_hooks(guard, run_id="r", socket_path="/s", hub_home="/h", python="py", cfg=None, post_tool_async=flag)
    assert ("async" in s["hooks"]["PostToolUse"][-1]["hooks"][0]) is flag
    for ev in ["PreToolUse", *evs]:
        if ev != "PostToolUse":
            assert "async" not in s["hooks"][ev][-1]["hooks"][0]


@pytest.mark.parametrize("mod", ["cfharness.guard.hook", "cfharness.observe_hook"])
def test_hooks_do_not_import_asyncio(mod):
    src = str(Path(__file__).resolve().parent.parent / "src")
    r = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {src!r}); import {mod}; print('asyncio' in sys.modules)"],
                       capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == "False", r.stderr


def test_last_work_run_uses_task_index(hub):
    sql: list[str] = []
    hub.store.conn.set_trace_callback(sql.append)
    hub.tasks.last_work_run("t_x")
    hub.store.conn.set_trace_callback(None)
    q = next(x for x in sql if "FROM runs WHERE task_id" in x)
    plan = " ".join(str(tuple(r)) for r in hub.store.conn.execute("EXPLAIN QUERY PLAN " + q))
    assert "runs_task" in plan
