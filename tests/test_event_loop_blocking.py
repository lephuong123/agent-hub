"""Cổng hồi quy: vòng nền + guard.check của daemon KHÔNG chặn event loop (PR perf/event-loop-offload, `docs/dev-notes/perf-monitor.md`
mục "Dọn event loop — 2026-12").

Hub thật đứng hàng giây vì truy vấn SQLite / `git` / băm file chạy thẳng trên event loop (faults.log: `curation.idle_minutes`,
`graph_quality.settle/_bad_runs`, `regression._runs/metrics`, `manager._active_runs`, `accounts._usage` qua `hub_mcp_servers`,
`provider_routing.p01_waiting`, repo_deny `git rev-parse/remote -v`, băm file lease).

Cách đo (tất định, không phụ thuộc tốc độ máy CI):
- `LoopBlockDetector`: coroutine đập nhịp mỗi 5 ms; một thread phát hiện loop im > `SAMPLE_S` thì chụp stack của thread loop, ghi lại
  thời gian đứng dài nhất của lần đứng đó + stack.
- `slow_writer_conn`: progress handler trên kết nối GHI (chỉ dùng trên loop) ngủ theo khối lượng VM SQLite đã chạy — mô phỏng hub
  1,2 GB + máy đang phân trang: truy vấn quét bảng trên loop thành hàng trăm ms, truy vấn theo index vẫn vài ms. Kết nối chỉ đọc của
  luồng đọc (`Store.read`) không bị làm chậm — đúng chỗ việc đọc nặng phải chạy.
- Kịch bản: 4 agent, ~20k run lịch sử, lượt dùng fact graph, entry đang theo dõi hồi quy, run mới chạy xong, task được giao, điều phối
  viên có nhịp, `guard.check` qua RPC; rồi vòng nền curation / learning_ops (regression + graph quality) / nhịp điều phối viên.
Khẳng định: không lần đứng nào ≥ `BLOCK_S` có frame của `cfharness`. Đã chạy trên mã trước PR này (origin/main 5d11dbc9): đỏ ổn định —
`curation.tick → idle_minutes` ~420 ms, `learning_ops.tick → regression.check_agent → metrics` ~680 ms (gộp cả `graph_quality.settle`
chạy liền sau trong cùng callback, riêng nó ~400 ms); sau PR: không lần đứng nào > 80 ms.

Ca đơn vị: mỗi điểm đã chuyển trả ĐÚNG kết quả như đường cũ; I/O của guard (repo_deny, băm lease, `git diff --cached`) chạy ngoài loop.
Không gọi `claude`.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cfharness.daemon import Daemon
from cfharness.events import iso
from m3_fake import ScriptedRuntime

SAMPLE_S = 0.08  # loop im lâu hơn → chụp stack
BLOCK_S = 0.25  # lần đứng có frame cfharness dài hơn → đỏ
SRC = str(Path(__file__).resolve().parent.parent / "src" / "cfharness")


class LoopBlockDetector:
    """Phát hiện event loop bị chặn LÚC đang bị chặn (thread riêng) và giữ stack thread loop của mỗi lần đứng."""

    def __init__(self) -> None:
        self.last = time.monotonic()
        self.stalls: list[tuple[float, list[str]]] = []
        self._stop = threading.Event()
        self._tid: int | None = None
        self._beat_task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None

    async def _beat(self) -> None:
        while True:
            self.last = time.monotonic()
            await asyncio.sleep(0.005)

    def _watch(self) -> None:
        cur: list | None = None  # [mốc nhịp lúc đứng, stack]
        while not self._stop.is_set():
            time.sleep(0.005)
            last = self.last
            gap = time.monotonic() - last
            if gap > SAMPLE_S:
                if cur is None or cur[0] != last:
                    if cur is not None:
                        self.stalls.append((cur[2], cur[1]))
                    frame = sys._current_frames().get(self._tid or 0)
                    stack = [f"{fs.filename}:{fs.lineno}:{fs.name}" for fs in traceback.extract_stack(frame)] if frame else []
                    cur = [last, stack, gap]
                cur[2] = max(cur[2], gap)
            elif cur is not None and cur[0] != last:
                self.stalls.append((cur[2], cur[1]))
                cur = None
        if cur is not None:
            self.stalls.append((cur[2], cur[1]))

    async def __aenter__(self) -> "LoopBlockDetector":
        self._tid = threading.get_ident()
        self.last = time.monotonic()
        self._beat_task = asyncio.get_running_loop().create_task(self._beat(), name="test-loop-beat")
        await asyncio.sleep(0)
        self._thread = threading.Thread(target=self._watch, name="test-loop-detector", daemon=True)
        self._thread.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await asyncio.sleep(0.02)
        self._stop.set()
        assert self._thread is not None
        self._thread.join(2)
        assert self._beat_task is not None
        self._beat_task.cancel()

    def offenders(self) -> list[tuple[float, list[str]]]:
        """Lần đứng ≥ BLOCK_S mà stack thread loop có frame trong src/cfharness."""
        return [(g, st) for g, st in self.stalls if g >= BLOCK_S and any(f.startswith(SRC) for f in st)]


def slow_writer_conn(store, *, every: int = 400, sleep_s: float = 0.0006) -> None:
    """Kết nối GHI chậm theo khối lượng: mỗi `every` lệnh VM SQLite ngủ `sleep_s` (xem docstring module)."""

    def tick() -> int:
        time.sleep(sleep_s)
        return 0

    store._wconn.set_progress_handler(tick, every)


def _fmt(offenders) -> str:
    out = []
    for g, st in offenders:
        mine = [f.replace(SRC + "/", "") for f in st if f.startswith(SRC)]
        out.append(f"{g * 1000:.0f} ms: " + " > ".join(mine[-6:]))
    return "\n".join(out)


def _script(spec):
    if spec.prompt.lstrip().startswith(("[cfharness · OWNER", "[cfharness heartbeat", "[cfharness · key")):
        return {"text": "ok", "cost": 0.001}
    return {"text": "worker done", "cost": 0.001, "hold": "HOLD" in spec.prompt}


def _seed(d: Daemon, *, n_runs: int = 20000) -> None:
    """Lịch sử cỡ hub thật (rút gọn): run kết thúc rải 30 ngày, lượt dùng fact, entry hồi quy đang theo dõi."""
    h = d.hub
    s = h.store
    agents = ["w1", "w2", "w3", "w4"]
    for a in agents:
        h.agents.create({"id": a, "name": a, "model": "haiku", "role": "worker"})
    now = datetime.now(timezone.utc)
    rows = []
    for i in range(n_runs):
        q = now - timedelta(days=30) + timedelta(seconds=i * (29 * 86400 / n_runs))
        rows.append((f"r_old_{i}", agents[i % 4], "adhoc", "completed", "completed", iso(q), iso(q), iso(q + timedelta(minutes=2)), 0.001,
                     "x" * 400))  # cột chữ to như run thật (dòng `runs` dày)
    with s.tx():
        s.conn.executemany("INSERT INTO runs (id, agent_id, kind, status, outcome, queued_at, started_at, ended_at, cost_usd, error) "
                           "VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        uses = [(f"f_{i % 500}", f"r_old_{n_runs - 1 - (i % 3000)}", agents[i % 4], "prefetch", iso(now - timedelta(hours=1 + i % 200)))
                for i in range(6000)]
        s.conn.executemany("INSERT INTO mem_fact_uses (fact_id, run_id, agent_id, channel, used_at) VALUES (?,?,?,?,?)", uses)
        for k, a in enumerate(agents):
            s.conn.execute("INSERT INTO regression_watch (entry_id, agent_id, applied_at, target, target_ref, risk_class, unevaluated, status, "
                           "created_at, updated_at, actor) VALUES (?,?,?,?,?,?,0,'watching',?,?,?)",
                           (f"le_{k}", a, iso(now - timedelta(days=5)), "memory", "MEMORY.md", "L1", iso(now), iso(now), "learning"))
    # mọi lượt dùng chưa tới hạn chốt: settle chỉ ĐỌC (đo đúng phần đọc nặng)
    h.config.set("graph_memory.quality.settle_h", 10000)


@pytest.fixture
async def d(hub_home):
    dm = Daemon(hub_home, runtime=ScriptedRuntime(_script))
    dm.hub.config.set("tasks.tick_s", 0.05)
    dm.hub.config.set("manager.check_s", 3600)  # test tự gọi maybe_tick
    dm.hub.config.set("curation.min_idle_min", 10 ** 9)  # tick dừng ngay sau bước đo "rảnh" (không chạy curator thật)
    dm.hub.start()
    yield dm
    try:
        dm.hub.runs.runtime().release()  # type: ignore[attr-defined]
    except Exception:  # best-effort: dọn test
        pass
    await asyncio.sleep(0.05)
    dm.hub.runs.shutting_down = True
    await dm.hub.manager.stop()  # type: ignore[attr-defined]
    await dm.hub.dispatcher.stop()
    dm.hub.store.close()


async def _rpc(d: Daemon, method: str, params: dict | None = None):
    r = await d._dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params or {})})
    assert "error" not in r, r
    return r["result"]


async def _wait(d: Daemon, run_id: str, statuses: tuple[str, ...], timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        r = d.hub.store.get_run(run_id) or {}
        if r.get("status") in statuses:
            return r
        assert time.monotonic() < deadline, f"run {run_id} status={r.get('status')}"
        await asyncio.sleep(0.02)


# ============================================================================ cổng hồi quy (kịch bản)
async def test_background_loops_and_guard_do_not_block_event_loop(d):
    _seed(d)
    h = d.hub
    h.agents.create({"id": "boss", "name": "boss", "role": "hub boss", "model": "haiku", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    await _rpc(d, "manager.set", {"agent_id": "boss"})
    slow_writer_conn(h.store)
    async with LoopBlockDetector() as det:
        # run mới: hai run chạy xong, một run giữ ở running để guard.check
        done = [h.runs.submit(a, f"việc {a}")["id"] for a in ("w1", "w2")]
        held = h.runs.submit("w3", "HOLD việc dài")["id"]
        for rid in done:
            await _wait(d, rid, ("completed",))
        await _wait(d, held, ("running",))
        # task được giao cho worker
        t = h.tasks.create({"assignee": "w4", "title": "Việc nhỏ", "body": "làm đi"}, created_by="human")
        for _ in range(5):
            res = await _rpc(d, "guard.check", {"run_id": held, "tool_name": "Read", "tool_input": {"file_path": "README.md"}, "channel": "hook"})
            assert res["decision"] == "allow"
        # hết việc (curation chỉ đo "rảnh" khi không còn run chạy/chờ) → vòng nền
        h.runs.runtime().release()  # type: ignore[attr-defined]
        await _wait(d, held, ("completed",))
        deadline = time.monotonic() + 20
        while h.runs.active or h.runs.queue:
            assert time.monotonic() < deadline, "run chưa xong"
            await asyncio.sleep(0.02)
        await h.curation.tick()
        await h.learning_ops.tick(now_local=datetime.now().astimezone().replace(hour=0, minute=1))
        await h.manager.maybe_tick(force=True)
        await asyncio.sleep(0.2)
        task = h.store.conn.execute("SELECT status FROM tasks WHERE id=?", (t.get("task_id") or t.get("id"),)).fetchone()
        assert task is not None
    off = det.offenders()
    assert not off, "event loop bị chặn bởi code cfharness:\n" + _fmt(off)


# ============================================================================ ca đơn vị: kết quả không đổi
def test_last_activity_matches_coalesce_scan(hub_home):
    from cfharness.store import Store

    s = Store(hub_home.db)
    try:
        assert s.last_activity_at() is None
        s.conn.execute("PRAGMA foreign_keys=OFF")  # chỉ bảng runs (không cần agent thật)
        rows = [("a", "x", "completed", "2026-12-01T00:00:00.000Z", "2026-12-01T00:05:00.000Z"),
                ("b", "x", "queued", "2026-12-03T00:00:00.000Z", None),
                ("c", "x", "completed", "2026-12-02T00:00:00.000Z", "2026-12-02T08:00:00.000Z")]
        for rid, ag, st, q, e in rows:
            s.conn.execute("INSERT INTO runs (id, agent_id, status, queued_at, ended_at) VALUES (?,?,?,?,?)", (rid, ag, st, q, e))
        old = s.conn.execute("SELECT MAX(COALESCE(ended_at, queued_at)) FROM runs").fetchone()[0]
        assert s.last_activity_at() == old == "2026-12-03T00:00:00.000Z"
        s.conn.execute("UPDATE runs SET ended_at='2026-12-04T00:00:00.000Z' WHERE id='b'")
        assert s.last_activity_at() == s.conn.execute("SELECT MAX(COALESCE(ended_at, queued_at)) FROM runs").fetchone()[0]
    finally:
        s.close()


async def test_curation_idle_async_equals_sync(d):
    _seed(d, n_runs=50)
    c = d.hub.curation
    a, b = c.idle_minutes(), await c.idle_minutes_async()
    assert abs(a - b) < 0.1 and a > 60 * 24  # run cuối kết thúc ~1 ngày trước


async def test_graph_settle_async_equals_sync_and_no_double_bump(d):
    h = d.hub
    _seed(d, n_runs=200)
    h.config.set("graph_memory.quality.settle_h", 0)
    s = h.store
    s.conn.execute("INSERT INTO mem_facts (id, scope, owner_id, src_entity_id, relation, fact, folded, ingested_at, confidence, hits) "
                   "VALUES ('f_1','agent','w1','e1','rel','fact','fact', ?, 0.5, 0)", (iso(datetime.now(timezone.utc)),))
    gq = h.learning.graph_quality
    now = datetime.now(timezone.utc)
    rows, bad = gq._settle_read(now)
    snap = s.conn.execute("SELECT COUNT(*) FROM mem_fact_uses WHERE outcome IS NULL").fetchone()[0]
    st = await gq.settle_async(now=now)
    assert st["up"] > 0 and st["up"] + st["neutral"] + st["pending"] + st["down"] == snap
    conf = s.conn.execute("SELECT confidence FROM mem_facts WHERE id='f_1'").fetchone()[0]
    # lượt ghi thứ hai với CÙNG dữ liệu đọc cũ (mô phỏng RPC settle chen giữa đọc và ghi): không cộng lại
    again = gq._settle_apply(rows, bad, now)
    assert again["up"] == 0 and s.conn.execute("SELECT confidence FROM mem_facts WHERE id='f_1'").fetchone()[0] == conf
    assert gq.settle(now=now)["up"] == 0  # idempotent như trước


async def test_regression_check_agent_reads_off_loop_same_result(d):
    h = d.hub
    _seed(d, n_runs=400)
    lo = h.learning_ops
    calls: list[str] = []
    orig = h.store.read

    async def spy(fn, *a, **k):
        calls.append(getattr(fn, "__name__", "?"))
        return await orig(fn, *a, **k)

    h.store.read = spy  # type: ignore[method-assign]
    try:
        acts = await lo.regression.check_all()
    finally:
        h.store.read = orig  # type: ignore[method-assign]
    assert {"_watch_state", "_window_metrics", "_watching_agents"} <= set(calls)
    assert sorted(a["entry_id"] for a in acts if a["action"] == "passed") == ["le_0", "le_1", "le_2", "le_3"]
    win, base = lo.regression._window_metrics("w1", h.store.conn.execute("SELECT applied_at FROM regression_watch WHERE entry_id='le_0'").fetchone()[0], None, 10, 7)
    assert win["runs"] == 10 and base["runs"] > 0


async def test_manager_tick_reads_off_loop(d):
    h = d.hub
    h.agents.create({"id": "boss", "name": "boss", "role": "hub boss", "model": "haiku", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    await _rpc(d, "manager.set", {"agent_id": "boss"})
    seen: list[str] = []
    orig = h.store.read

    async def spy(fn, *a, **k):
        seen.append(getattr(fn, "__name__", "?"))
        return await orig(fn, *a, **k)

    h.store.read = spy  # type: ignore[method-assign]
    try:
        assert h.manager._tick_reads("boss") == (False, 0, h.manager._open_work_fp())
        res = await h.manager.maybe_tick()
    finally:
        h.store.read = orig  # type: ignore[method-assign]
    assert "_tick_reads" in seen and res.get("skipped") == "nothing_to_do"


def test_recent_run_point_lookup_matches_scan(hub_home):
    from cfharness.auth import CallerResolver
    from cfharness.hub import Hub
    from cfharness.runtime.fake import FakeRuntime

    h = Hub(hub_home, runtime=FakeRuntime())
    try:
        h.store.conn.execute("PRAGMA foreign_keys=OFF")  # chỉ bảng runs (không cần agent thật)
        now = datetime.now(timezone.utc)
        for i, (pid, ago) in enumerate([(4242, 2), (4242, 1), (5151, 3), (6161, 30)]):
            t = iso(now - timedelta(hours=ago))
            h.store.conn.execute("INSERT INTO runs (id, agent_id, status, queued_at, started_at, pid, pid_start_time) VALUES (?,?,?,?,?,?,?)",
                                 (f"r{i}", f"a{i}", "completed", t, t, pid, 100.0 + i))
        r = CallerResolver(h)
        assert r._recent_run(4242) == ("r1", "a1", 101.0)  # run mới nhất của pid
        assert r._recent_run(5151) == r._recent_runs()[5151]
        assert r._recent_run(6161) is None and 6161 not in r._recent_runs()  # quá 24 h
        assert r._recent_run(7777) is None
    finally:
        h.store.close()


def test_account_config_dir_does_not_build_account_usage(hub_home, monkeypatch):
    from cfharness.hub import Hub
    from cfharness.mcp_client import claude_source as cs
    from cfharness.runtime.fake import FakeRuntime

    h = Hub(hub_home, runtime=FakeRuntime())
    try:
        acc = h.accounts
        aid = acc.add_token("Tài khoản A", "sk-ant-oat01-" + "a" * 60)["id"]
        monkeypatch.setattr(acc, "active_id", lambda: aid)
        monkeypatch.setattr(acc, "_usage", lambda *_a: (_ for _ in ()).throw(AssertionError("không được dựng chi phí tài khoản")))
        got = cs.account_config_dir(h, None)
        assert got == (aid, acc.config_dir(aid))
        from cfharness.errors import NotFound

        with pytest.raises(NotFound):
            cs.account_config_dir(h, "a_khongco")
    finally:
        h.store.close()


async def test_runs_tick_skips_p01_scan_without_p2_run(d, monkeypatch):
    h = d.hub
    h.agents.create({"id": "w1", "name": "w1", "model": "haiku"})
    routing = getattr(h, "routing", None)
    if routing is None:
        pytest.skip("không có provider routing")
    monkeypatch.setattr(routing, "enabled", lambda: True)
    called: list[int] = []
    monkeypatch.setattr(routing, "p01_waiting", lambda *a, **k: called.append(1) or False)
    rid = h.runs.submit("w1", "việc")["id"]
    await _wait(d, rid, ("completed",))
    assert called == []  # không có run P2 ollama → không quét hàng đợi/tasks


# ============================================================================ ca đơn vị: I/O của guard ngoài loop
async def _ping_latency_during(coro, d: Daemon) -> tuple[object, float]:
    """Chạy `coro` song song với ping liên tục; trả (kết quả, độ trễ ping lớn nhất)."""
    worst = 0.0
    stop = asyncio.Event()

    async def pinger():
        nonlocal worst
        while not stop.is_set():
            t = time.monotonic()
            await asyncio.sleep(0.005)
            worst = max(worst, time.monotonic() - t - 0.005)

    p = asyncio.get_running_loop().create_task(pinger())
    try:
        res = await coro
    finally:
        stop.set()
        await p
    return res, worst


async def test_guard_check_repo_deny_runs_in_thread(d, monkeypatch):
    h = d.hub
    h.agents.create({"id": "w1", "name": "w1", "model": "haiku"})
    rid = h.runs.submit("w1", "HOLD việc")["id"]
    await _wait(d, rid, ("running",))
    loop_tid = threading.get_ident()
    where: list[int] = []

    def slow_repo_deny(cwd):
        where.append(threading.get_ident())
        time.sleep(0.4)  # như `git rev-parse` + `git remote -v` lúc máy bận
        return ["Bash(rm -rf:*)"]

    monkeypatch.setattr(h.guard, "repo_deny_patterns", slow_repo_deny)
    res, worst = await _ping_latency_during(
        _rpc(d, "guard.check", {"run_id": rid, "tool_name": "Read", "tool_input": {"file_path": "README.md"}, "channel": "hook"}), d)
    assert res["decision"] == "allow"
    assert where and loop_tid not in where and worst < 0.2


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"})


def test_lease_io_prefetch_matches_inline(tmp_path):
    from cfharness.guard import leases as L

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("A", encoding="utf-8")
    _git(repo, "add", "a.txt")
    need = {"sig": [str(repo / "a.txt"), str(repo / "none.txt")], "staged": [str(repo)]}
    io = L.run_io(need)
    assert io["sig"][str(repo / "a.txt")] == L.file_sig(str(repo / "a.txt"))
    assert io["sig"][str(repo / "none.txt")] is None
    assert io["staged"][str(repo)] == L.staged_paths(str(repo)) == ["a.txt"]


async def test_guard_lease_hashing_runs_in_thread(hub_home, tmp_path, monkeypatch):
    """Chế độ `files`: lấy lease cho Edit băm file trong thread (không trên loop); kết quả lease như cũ."""
    import uuid

    from cfharness.guard import leases as L
    from cfharness.hub import Hub
    from cfharness.runtime.fake import FakeRuntime
    from cfharness.store import now_iso

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("A\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    rt = FakeRuntime(hold=True)
    h = Hub(hub_home, runtime=rt)
    try:
        h.config.set("guard.repo_lock", "files")
        h.agents.create({"id": "a1", "name": "A1"})
        rid = "r_" + uuid.uuid4().hex[:12]
        h.store.insert_run({"id": rid, "agent_id": "a1", "kind": "adhoc", "prompt": "x", "session_id": "s1", "status": "running",
                            "queued_at": now_iso(), "cwd": str(repo)})
        assert h.runs.locks.try_acquire_many([str(repo.resolve())], "s1", rid)
        loop_tid = threading.get_ident()
        where: list[int] = []
        orig = L.file_sig

        def slow_sig(p):
            where.append(threading.get_ident())
            time.sleep(0.3)
            return orig(p)

        monkeypatch.setattr(L, "file_sig", slow_sig)
        ti = {"file_path": str(repo / "a.txt"), "old_string": "A", "new_string": "B"}
        res, worst = await _ping_latency_during(h.guard.check({"run_id": rid, "tool_name": "Edit", "tool_input": ti, "channel": "hook",
                                                               "cwd": str(repo)}), None)  # type: ignore[arg-type]
        assert res["decision"] != "deny" or "lease" not in str(res.get("reason", "")).lower(), res
        rows = h.runs.locks.leases.list()
        assert [r["rel"] for r in rows] == ["a.txt"] and rows[0]["sha256"] == orig(str(repo / "a.txt"))
        assert where and loop_tid not in where and worst < 0.2
    finally:
        rt.release()
        h.store.close()
