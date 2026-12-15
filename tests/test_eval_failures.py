"""Eval hỏng 74 % (2026-12, docs/dev-notes/M4-B.md mục "Eval hỏng 74 % — 2026-12"): mỗi lớp lỗi thật của hub một ca.

- rate limit / mất đăng nhập / run không khởi chạy → mẫu "inconclusive": KHÔNG tính điểm 0 (không eval_failed/rollback giả),
  dừng lấy mẫu tiếp, không chạy biến thể còn lại.
- mọi run baseline lỗi → không chạy ứng viên (trước đây chạy đủ hai biến thể → gấp đôi số run lỗi).
- proposal hoãn vì môi trường → thử lại giãn dần 1 → 2 → 4 … ≤ 24 h (trước đây mỗi giờ, mãi mãi).
- run eval không bao giờ mở approval (điều phối viên tốn lượt, run treo chờ, bản sao bị dọn → "không resume được").
- `eval.health`: tỉ lệ hỏng theo agent + loại lỗi (chỉ số đếm).
Không gọi claude: ScriptedRuntime / FakeRuntime.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest

from cfharness.evals.gate import inconclusive_reason
from cfharness.hub import Hub
from cfharness.runtime import FakeRuntime
from m3_fake import ScriptedRuntime
from m4b_fake import attach_fake_ledger

REAL_EXPIRED = "Failed to authenticate: OAuth session expired and could not be refreshed"
RL_ERR = {"subtype": "error_during_execution", "error_text": "API Error: rate limit exceeded", "api_error_status": 429}


def good(spec):
    return {"text": "ANSWER: 42", "cost": 0.01}


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(script=good, **cfg):
        rt = ScriptedRuntime(script)
        h = Hub(hub_home, runtime=rt)
        h.config.set("eval.baseline_cache_h", 0)
        for k, v in cfg.items():
            h.config.set(k, v)
        h.start()
        h.agents.create({"id": "a", "name": "A", "model": "sonnet"})
        hubs.append(h)
        return h, rt

    yield _make
    for h in hubs:
        h.runs.shutting_down = True
        h.store.close()


def add_golden(h, n=2):
    for i in range(n):
        h.evals.golden.add({"agent_id": "a", "prompt": f"Q{i}: what is 6*7?", "checker": {"kind": "regex", "pattern": r"\b42\b"}}, created_by="user:cli")


def proposal(**changes):
    return {"id": "p1", "scope": "agent", "agent_id": "a", "target": "config", "op": "patch", "target_ref": ",".join(changes), "payload": {"changes": changes}}


def test_inconclusive_reason_classes():
    assert inconclusive_reason("rate_limited") == "rate_limited"
    assert inconclusive_reason("not_started") == "not_started"
    assert inconclusive_reason("waiting_human") == "waiting_human"
    assert inconclusive_reason("failed", {"error": REAL_EXPIRED}) == "auth"
    assert inconclusive_reason("failed", {"error": "x", "fail_code": "provider_unavailable"}) == "provider_unavailable"
    # lỗi thường / hết giờ / chết có thể do ứng viên → vẫn chấm điểm 0
    assert inconclusive_reason("failed", {"error": "Traceback: boom"}) is None
    assert inconclusive_reason("timed_out", {"error": ""}) is None
    assert inconclusive_reason("crashed", {"error": "exit=1"}) is None


async def test_rate_limited_candidate_is_inconclusive_not_regression(make_hub):
    """Trước: mẫu rate_limited = điểm 0 → ứng viên "tụt" 100 % → eval_failed + Signal failure (hồi quy giả)."""
    h, rt = make_hub(lambda spec: {**RL_ERR, "cost": 0.0} if spec.model == "haiku" else good(spec))
    add_golden(h, 2)
    v = await h.evals.gate.check(proposal(model="haiku"))
    assert v.status == "deferred_no_eval", v
    assert "inconclusive" in v.flags and v.reason.startswith("inconclusive: rate_limited")
    assert not h.store.conn.execute("SELECT 1 FROM signals WHERE agent_id='a'").fetchall()  # không Signal failure
    cand = [s for s in rt.specs.values() if s.model == "haiku"]
    assert len(cand) == 1  # dừng ngay sau mẫu ứng viên đầu tiên (không thử lại mù 4 lần)
    row = h.store.conn.execute("SELECT status, reason FROM eval_runs WHERE id=?", (v.eval_id,)).fetchone()
    assert row[0] == "deferred_no_eval" and row[1].startswith("inconclusive:")


async def test_rate_limited_baseline_skips_candidate(make_hub):
    h, rt = make_hub(lambda spec: {**RL_ERR, "cost": 0.0})
    add_golden(h, 2)
    v = await h.evals.gate.check(proposal(model="haiku"))
    assert v.status == "deferred_no_eval" and "inconclusive" in v.flags
    assert len(rt.specs) == 1 and not any(s.model == "haiku" for s in rt.specs.values())


async def test_auth_failure_is_inconclusive_and_stops(make_hub):
    """464 run eval lỗi "Failed to authenticate: OAuth session expired…" (04–06/12): một mẫu đủ để dừng cả lần gate."""
    h, rt = make_hub(lambda spec: {"subtype": "error_during_execution", "error_text": REAL_EXPIRED, "cost": 0.0})
    add_golden(h, 2)
    v = await h.evals.gate.check(proposal(model="haiku"))
    assert v.status == "deferred_no_eval" and "inconclusive" in v.flags, v
    assert len(rt.specs) == 1


async def test_all_baseline_failed_skips_candidate(make_hub):
    """Lỗi thường (không phải môi trường) ở MỌI run baseline: không chạy ứng viên — trước đây vẫn chạy đủ → gấp đôi run lỗi."""
    h, rt = make_hub(lambda spec: {"subtype": "error_during_execution", "error_text": "tool crashed", "cost": 0.0})
    add_golden(h, 1)
    v = await h.evals.gate.check(proposal(model="haiku"))
    assert v.status == "deferred_no_eval" and v.reason.startswith("baseline_runs_failed"), v
    assert len(rt.specs) == 2 and not any(s.model == "haiku" for s in rt.specs.values())  # N=2 baseline, 0 ứng viên


async def test_estop_blocked_sample_stops_after_first(make_hub):
    h, rt = make_hub()
    add_golden(h, 2)
    await h.runs.set_estop(True, reason="test")
    v = await h.evals.gate.check(proposal(model="haiku"))
    assert v.status == "deferred_no_eval" and v.reason.startswith("inconclusive: not_started")
    assert h.store.conn.execute("SELECT COUNT(*) FROM eval_results WHERE eval_id=?", (v.eval_id,)).fetchone()[0] == 1


async def test_post_apply_rate_limited_never_rolls_back(make_hub):
    state = {"rl": False}
    h, rt = make_hub(lambda spec: {**RL_ERR, "cost": 0.0} if state["rl"] else good(spec))
    add_golden(h, 1)
    lg = attach_fake_ledger(h)
    e = lg.apply_config("a", {"model": "haiku"}, risk_class="L2")
    state["rl"] = True
    v = await h.evals.gate.post_apply(e)
    assert v.status == "deferred_no_eval" and {"inconclusive", "unevaluated"} <= set(v.flags)
    assert not v.rolled_back and not lg.rollbacks and h.agents.get_row("a")["model"] == "haiku"
    # không ghi eval_entry_log → lô L1 sau chấm lại
    assert not h.store.conn.execute("SELECT 1 FROM eval_entry_log WHERE entry_id=?", (e["id"],)).fetchall()


async def test_gate_timeout_still_scores_zero(make_hub):
    """Hết run_timeout_s của gate (ứng viên lặp vô hạn) KHÔNG phải "inconclusive": vẫn là điểm 0 như trước."""
    h, rt = make_hub(lambda spec: {"text": "x", "hold": True} if spec.model == "haiku" else good(spec), **{"eval.run_timeout_s": 0.3, "eval.samples": 1})
    add_golden(h, 1)
    v = await h.evals.gate.check(proposal(model="haiku"))
    assert v.status == "eval_failed", v
    outs = [r[0] for r in h.store.conn.execute("SELECT outcome FROM eval_results WHERE eval_id=? AND variant='candidate'", (v.eval_id,))]
    assert outs == ["timed_out"]


def test_pipeline_backoff_on_environment_deferrals(hub_home):
    from cfharness.learning.pipeline import Pipeline

    h = Hub(hub_home, runtime=FakeRuntime())
    try:
        pl = Pipeline.__new__(Pipeline)
        pl.hub = h
        evals: dict[str, dict] = {}
        pl.get = lambda pid: {"id": pid, "eval": evals.get(pid)}  # type: ignore[method-assign]
        hours = []
        for _ in range(7):
            v = {"status": "deferred_no_eval", "reason": "inconclusive: rate_limited — …", "flags": ["inconclusive"]}
            h_, misses = pl._eval_retry_backoff({"id": "p1"}, v)
            evals["p1"] = {"env_misses": misses}
            hours.append(h_)
        assert hours == [1, 2, 4, 8, 16, 24, 24]
        assert pl._eval_retry_backoff({"id": "p2"}, {"status": "deferred_no_eval", "reason": "baseline_runs_failed: …"})[0] == 1
        assert pl._eval_retry_backoff({"id": "p1"}, {"status": "deferred_no_eval", "reason": "no_golden_tasks: …"}) == (1.0, 0)
        assert pl._eval_retry_backoff({"id": "p1"}, {"status": "passed"}) == (1.0, 0)
    finally:
        h.store.close()


async def test_eval_run_never_opens_approval(hub_home, tmp_path):
    """48 approval của run eval tới điều phối viên (tốn lượt), 7 run treo chờ duyệt rồi "không resume được" vì bản sao đã bị dọn."""
    rt = FakeRuntime(hold=True)
    h = Hub(hub_home, runtime=rt)
    h.config.set("approval.timeout_s", 5)
    try:
        h.agents.create({"id": "w", "name": "W"})
        r = h.runs.submit("w", "x")
        for _ in range(500):
            if (h.store.get_run(r["id"]) or {}).get("status") == "running":
                break
            await asyncio.sleep(0.01)
        h.store.update_run(r["id"], {"run_opts": {"eval_overlay": {"home": str(tmp_path / "ov"), "config": {}, "files": {}}}})
        res = await asyncio.wait_for(h.guard.check({"run_id": r["id"], "tool_name": "Bash", "tool_input": {"command": "git push --force origin main"},
                                                    "channel": "hook"}), 2)
        assert res["decision"] == "deny" and res.get("decided_by") == "eval_no_approval", res
        assert "evaluation run" in res["reason"]
        assert not h.store.conn.execute("SELECT 1 FROM approval_requests WHERE run_id=?", (r["id"],)).fetchall()
        row = h.store.conn.execute("SELECT classifier, action FROM guard_decisions WHERE run_id=? ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()
        assert tuple(row) == ("eval_no_approval", "deny")
    finally:
        rt.release()
        h.store.close()


def test_eval_health_counts_by_agent(hub_home):
    h = Hub(hub_home, runtime=FakeRuntime())
    try:
        h.agents.create({"id": "a", "name": "A"})
        h.agents.create({"id": "b", "name": "B"})
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        rows = [("a", "completed", None), ("a", "failed", REAL_EXPIRED), ("a", "failed", REAL_EXPIRED), ("a", "rate_limited", "rate limit"),
                ("a", "failed", "không resume được sau khi duyệt: cwd …"), ("b", "completed", None), ("b", "failed", "boom")]
        for i, (aid, st, err) in enumerate(rows):
            h.store.conn.execute("INSERT INTO runs (id, agent_id, kind, status, outcome, queued_at, error) VALUES (?,?,?,?,?,?,?)",
                                 (f"r_t{i}", aid, "eval", st, st, now, err))
        h.store.conn.execute("INSERT INTO runs (id, agent_id, kind, status, queued_at) VALUES ('r_x', 'a', 'adhoc', 'failed', ?)", (now,))
        h.store.conn.execute("INSERT INTO eval_runs (id, kind, agent_id, status, reason, created_at) VALUES ('ev_1','check','a','deferred_no_eval','inconclusive: auth — x',?)", (now,))
        r = _Rpc(h).eval_health({"days": 14})
        by = {a["agent_id"]: a for a in r["agents"]}
        assert by["a"]["runs"] == 5 and by["a"]["failed"] == 4 and by["a"]["failure_rate"] == 0.8
        assert by["a"]["classes"] == {"auth": 2, "rate_limited": 1, "approval_resume": 1}
        assert by["a"]["gates"] == {"inconclusive": 1}
        assert by["b"]["classes"] == {"failed": 1} and by["b"]["failure_rate"] == 0.5
        json.dumps(r)  # chỉ số đếm, tuần tự hoá được
        assert "OAuth" not in json.dumps(r)  # không chữ lỗi
    finally:
        h.store.close()


class _Rpc:
    def __init__(self, hub):
        self.hub = hub

    from cfharness.learning_ops.rpc import LearningOpsRpc as _L

    eval_health = _L.eval_health
