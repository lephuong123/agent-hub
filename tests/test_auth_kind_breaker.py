"""plan-reply-ux D2: mất đăng nhập Claude phải CHẶN ngay (không để hàng trăm run lỗi) + ngắt mạch theo loại việc nền.

- `runs.AUTH_PATTERNS` khớp NGUYÊN VĂN thông điệp thật ("Failed to authenticate: OAuth session expired and could not be refreshed",
  "OAuth token revoked", 401 authentication_error) → run cloud lỗi như vậy dựng `auth_block`.
- Khi `auth_block`: submit eval/curator/schedule/review bị chặn; lượt một-lần cloud (`routed_oneshot`: graph_extract/judge/curator) bỏ lượt
  KHÔNG spawn; lượt local đi qua; lỗi đăng nhập của lượt một-lần cũng dựng `auth_block`; review job giữ `queued`; eval gate hoãn.
- `hub.kind_breaker`: ≥ 5 lỗi cùng loại + cùng lỗi trong 10 phút → dừng loại đó 30 phút + MỘT `run.repeated_failure{kind}`; run người giao
  không bị dừng; hết hạn / `auth.cleared` → mở.
- Thông báo: Telegram/Slack chữ cố định cho `auth.blocked` + `run.repeated_failure{kind}`; web banner trên mọi trang (nav badge).
Không gọi `claude` thật: FakeRuntime (fixture JSONL) + runtime một-lần giả.
"""

from __future__ import annotations

import json

import pytest

from cfharness import kind_breaker as KB
from cfharness.config import DEFAULTS, validate_setting
from cfharness.errors import Blocked
from cfharness.events import make_event
from cfharness.hub import Hub
from cfharness.provider_routing import _CloudGate, routed_oneshot
from cfharness.runs import AUTH_PATTERNS
from cfharness.runtime import FakeRuntime
from cfharness.runtime.base import OneShotRequest, OneShotResult

REAL_EXPIRED = "Failed to authenticate: OAuth session expired and could not be refreshed"
REAL_REVOKED = "OAuth token revoked"
REAL_401 = ('Failed to authenticate. API Error: 401 {"type":"error","error":{"type":"authentication_error",'
            '"message":"OAuth token has been revoked. Please obtain a new token or refresh an existing token."}}')


def _fixture(tmp_path, text, name="auth.jsonl"):
    fx = tmp_path / name
    fx.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": text, "total_cost_usd": 0}) + "\n",
                  encoding="utf-8")
    return fx


@pytest.fixture
def make_hub(hub_home):
    hubs = []

    def _make(fixture=None):
        h = Hub(hub_home, runtime=FakeRuntime(fixture) if fixture else FakeRuntime())
        h.start()
        h.agents.create({"id": "a", "name": "A"})
        hubs.append(h)
        return h

    yield _make
    for h in hubs:
        h.store.close()


def _events(h, etype):
    return [e for e in h.store.query_events(types=[etype])]


class _OneShot:
    """Runtime một-lần giả: đếm lời gọi, trả lỗi theo kịch bản."""

    def __init__(self, error="", ok=False):
        self.calls, self.error, self.ok = [], error, ok

    async def oneshot(self, req):
        self.calls.append(req)
        return OneShotResult(ok=self.ok, output={"x": 1} if self.ok else None, cost_usd=0.0, duration_ms=1, error=self.error,
                             provider=getattr(req, "provider", "cloud"))


def _req(provider="cloud"):
    return OneShotRequest(prompt="p", schema={"type": "object"}, system="s", model="haiku", provider=provider)


# ============================================================================ AUTH_PATTERNS
@pytest.mark.parametrize("msg", [REAL_EXPIRED, REAL_REVOKED, REAL_401, "Not logged in · Please run /login", "OAuth token has expired"])
def test_auth_patterns_match_real_cli_messages(msg):
    assert AUTH_PATTERNS.search(msg), msg


@pytest.mark.parametrize("msg", ["tool result could not be parsed", "token count 1200 over limit", "refreshed the cache", "session ended"])
def test_auth_patterns_no_false_positive_on_ordinary_errors(msg):
    assert not AUTH_PATTERNS.search(msg), msg


@pytest.mark.parametrize("msg", [REAL_EXPIRED, REAL_401])
async def test_real_oauth_failure_blocks_hub_after_first_run(make_hub, tmp_path, msg):
    """Trước đây thông điệp thật không khớp → `auth_block` không dựng → dispatcher/eval/lịch spawn tiếp (556 run lỗi / 30 ngày)."""
    h = make_hub(_fixture(tmp_path, msg))
    run = h.runs.submit("a", "x")
    final = await h.runs.wait(run["id"], 5)
    assert final["status"] == "failed"
    assert h.runs.auth_block and msg[:30] in h.runs.auth_block["message"]
    assert len(_events(h, "auth.blocked")) == 1
    for kind in ("adhoc", "eval", "schedule", "curator", "review"):
        with pytest.raises(Blocked, match="chưa đăng nhập"):
            h.runs.submit("a", "y", kind=kind)


# ============================================================================ đường một-lần (oneshot)
async def test_oneshot_cloud_skipped_under_auth_block_without_spawn(make_hub):
    h = make_hub()
    h.store.state_set("auth_block", {"message": REAL_EXPIRED, "run_id": None, "at": "2026-12-12T00:00:00Z"})
    for kind in ("graph_extract", "graph_mirror", "eval_judge", "curator"):
        rt = _OneShot(error="x")
        res, route = await routed_oneshot(h, kind, rt, _req())
        assert res is None and route.skip and route.reason == "auth_block", (kind, route)
        assert rt.calls == []  # không spawn `claude`


async def test_cloud_gate_lets_local_requests_through_under_auth_block(make_hub):
    """Model local (Ollama) không cần tài khoản Claude — cổng chỉ chặn lượt cloud."""
    h = make_hub()
    h.store.state_set("auth_block", {"message": "x"})
    rt = _OneShot(ok=True)
    res = await _CloudGate(h, rt).oneshot(_req("ollama"))
    assert res.ok and len(rt.calls) == 1


async def test_oneshot_auth_error_sets_auth_block(make_hub):
    h = make_hub()
    assert not h.runs.auth_block
    rt = _OneShot(error=REAL_EXPIRED)
    res, route = await routed_oneshot(h, "graph_extract", rt, _req())
    assert res is not None and not res.ok and route.provider == "cloud"
    assert h.runs.auth_block and len(_events(h, "auth.blocked")) == 1
    res2, route2 = await routed_oneshot(h, "graph_extract", rt, _req())  # lượt sau: bỏ lượt, không gọi
    assert res2 is None and route2.reason == "auth_block" and len(rt.calls) == 1


async def test_oneshot_auth_error_transient_does_not_block(make_hub):
    h = make_hub()

    async def ok_status():
        return True

    h.runs._runtime.auth_status = ok_status  # `claude auth status` vẫn đăng nhập → chỉ lượt này lỗi
    await routed_oneshot(h, "eval_judge", _OneShot(error=REAL_REVOKED), _req())
    assert not h.runs.auth_block and len(_events(h, "auth.transient")) == 1


# ============================================================================ review / eval gate
async def test_review_job_stays_queued_under_auth_block(hub_home):
    from cfharness.store import now_iso

    h = Hub(hub_home)
    try:
        h.agents.create({"id": "r1", "name": "R1", "model": "sonnet"})
        h.config.set("learning.review_debounce_s", 0)
        h.store.insert_run({"id": "r_src", "agent_id": "r1", "kind": "adhoc", "prompt": "x", "status": "completed", "outcome": "completed",
                            "session_id": "s_src", "queued_at": now_iso(), "started_at": now_iso(), "ended_at": now_iso()})
        h.store.conn.execute("INSERT INTO signals (id, agent_id, kind, source, created_at) VALUES (?,?,?,?,?)",
                             ("sg_1", "r1", "correction", "test", now_iso()))
        job = h.learning.reviews.enqueue("r1", "signal", signal_ids=["sg_1"], source_run_id="r_src", delay_s=0)
        h.store.state_set("auth_block", {"message": REAL_EXPIRED})
        assert h.learning.reviews.tick() == []
        assert h.learning.reviews.get(job["id"])["status"] == "queued"  # trước đây: failed → mất review
        h.runs.clear_auth_block(by="test")
        assert len(h.learning.reviews.tick()) == 1
    finally:
        h.store.close()


async def test_eval_gate_defers_when_auth_blocked_or_kind_paused(make_hub):
    h = make_hub()
    gate = h.evals.gate
    agent = h.store.get_agent("a")
    assert gate._paused(agent) is None
    h.store.state_set("auth_block", {"message": REAL_EXPIRED})
    assert gate._paused(agent).startswith("auth_block")
    h.store.state_set("auth_block", None)
    for _ in range(5):
        h.kind_breaker.record("eval", "failed", "API Error: 500")
    assert gate._paused(agent).startswith("kind_paused")


# ============================================================================ ngắt mạch theo loại
class _Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


def _breaker(h):
    c = _Clock()
    kb = KB.KindBreaker(h, clock=c)
    h.kind_breaker = kb
    return kb, c


async def test_kind_breaker_trips_once_after_threshold_same_error(make_hub):
    h = make_hub()
    kb, clock = _breaker(h)
    for i in range(4):
        assert kb.record("eval", "failed", f"{REAL_EXPIRED} (request r_{i:06d}abc)", run_id=f"r_{i}") is False
        clock.t += 60
    assert kb.paused("eval") is None
    assert kb.record("eval", "failed", f"{REAL_EXPIRED} (request r_999999abc)", run_id="r_5") is True
    e = kb.paused("eval")
    assert e and e["count"] == 5
    evs = [x for x in _events(h, "run.repeated_failure") if (x.payload or {}).get("kind") == "eval"]
    assert len(evs) == 1 and evs[0].payload["pause_s"] == 1800 and evs[0].payload["window_s"] == 600
    for _ in range(10):  # đang dừng: không phát lại
        kb.record("eval", "failed", REAL_EXPIRED)
    assert len([x for x in _events(h, "run.repeated_failure") if (x.payload or {}).get("kind") == "eval"]) == 1
    with pytest.raises(Blocked) as ei:
        h.runs.submit("a", "x", kind="eval")
    assert ei.value.data["kind_paused"]["kind"] == "eval"
    h.runs.submit("a", "x")  # run người giao không bị dừng
    clock.t += 1801  # hết hạn → tự mở
    assert kb.paused("eval") is None
    h.runs.submit("a", "x", kind="eval")


async def test_kind_breaker_window_error_and_kind_scope(make_hub):
    h = make_hub()
    kb, clock = _breaker(h)
    for _ in range(4):
        kb.record("curator", "failed", "boom A")
    clock.t += 700  # ra khỏi cửa sổ 10 phút
    assert kb.record("curator", "failed", "boom A") is False
    for _ in range(4):
        kb.record("curator", "failed", "boom B")  # lỗi khác: đếm riêng
    assert kb.paused("curator") is None
    for _ in range(6):
        kb.record("adhoc", "failed", "boom")  # không phải việc nền
        kb.record("graph_extract", "completed", "")  # không phải lỗi
        kb.record("schedule", "rate_limited", "429")  # hạn mức có cơ chế riêng
    assert not any(kb.paused(k) for k in ("adhoc", "graph_extract", "schedule"))
    h.config.set("runs.kind_breaker.enabled", False)
    for _ in range(6):
        kb.record("review", "failed", "x")
    assert kb.paused("review") is None


async def test_kind_breaker_cleared_on_auth_cleared(make_hub):
    h = make_hub()
    kb, _ = _breaker(h)
    for _ in range(5):
        kb.record("eval", "failed", REAL_EXPIRED)
    assert kb.paused("eval")
    h.publish(make_event("auth.cleared", None, {"by": "account_switch"}))
    assert kb.paused("eval") is None and not h.store.state_get(KB.STATE_KEY)


async def test_kind_breaker_from_real_failing_eval_runs(make_hub, tmp_path):
    """5 run eval thật (FakeRuntime) lỗi cùng lỗi KHÔNG phải đăng nhập → run eval thứ 6 bị chặn, adhoc vẫn chạy."""
    h = make_hub(_fixture(tmp_path, "API Error: 500 Internal server error"))
    for i in range(5):
        run = h.runs.submit("a", f"x{i}", kind="eval")
        assert (await h.runs.wait(run["id"], 5))["status"] == "failed"
    assert not h.runs.auth_block
    with pytest.raises(Blocked, match="tạm dừng"):
        h.runs.submit("a", "x6", kind="eval")
    evs = [x for x in _events(h, "run.repeated_failure") if (x.payload or {}).get("kind") == "eval"]
    assert len(evs) == 1 and evs[0].payload["count"] == 5
    h.runs.submit("a", "người giao")


def test_breaker_kind_maps_manager_schedule_turn():
    assert KB.breaker_kind("manager", {"manager_kind": "schedule"}) == "schedule"
    assert KB.breaker_kind("manager", {"manager_kind": "chat"}) == "manager"
    assert KB.breaker_kind("manager", None) == "manager"
    assert KB.breaker_kind("schedule", None) == "schedule"


async def test_kind_breaker_covers_manager_schedule_turns(make_hub):
    """F6: lượt lịch đích điều phối viên (run kind=manager, manager_kind=schedule) bị chặn khi loại `schedule` đang ngắt; lượt chat
    của điều phối viên vẫn chạy. Tham số manager_kind tự khai (không do ManagerService tạo) bị gỡ → không né/không giả được."""
    h = make_hub()
    kb, _ = _breaker(h)
    for _ in range(5):
        kb.record("schedule", "failed", "boom")
    assert kb.paused("schedule")
    opts = {"hub_self": "manager", "manager_conversation": "c1", "manager_kind": "schedule"}
    with pytest.raises(Blocked) as ei:
        h.runs.submit("a", "x", kind="manager", run_opts=opts, manager_issue=True)
    assert ei.value.data["kind_paused"]["kind"] == "schedule"
    h.runs.submit("a", "x", kind="manager", run_opts={**opts, "manager_kind": "chat"}, manager_issue=True)
    h.runs.submit("a", "x", kind="manager", run_opts=opts)  # không manager_issue: khoá manager bị gỡ → run thường


async def test_eval_gate_defers_when_judge_kind_paused_and_task_uses_judge(make_hub):
    """F6: golden task chấm bằng LLM judge + `eval_judge` đang ngắt → gate hoãn (trước đây judge bị bỏ lượt → điểm 0 giả)."""
    h = make_hub()
    gate = h.evals.gate
    agent = h.store.get_agent("a")
    judge_t = {"checker": {"kind": "all", "checks": [{"kind": "contains", "value": "x"}, {"kind": "llm_judge", "rubric": "r"}]}}
    plain_t = {"checker": {"kind": "contains", "value": "x"}}
    for _ in range(5):
        h.kind_breaker.record("eval_judge", "failed", "API Error: 500")
    assert gate._paused(agent, [judge_t]).startswith("kind_paused") and "eval_judge" in gate._paused(agent, [judge_t])
    assert gate._paused(agent, [plain_t]) is None  # chấm tất định: không cần judge
    assert gate._paused(agent) is None


async def test_oneshot_failures_trip_kind_breaker(make_hub):
    h = make_hub()
    rt = _OneShot(error="API Error: 529 overloaded")
    for _ in range(5):
        res, route = await routed_oneshot(h, "graph_extract", rt, _req())
        assert res is not None and not res.ok
    res, route = await routed_oneshot(h, "graph_extract", rt, _req())
    assert res is None and route.reason == "kind_paused" and len(rt.calls) == 5
    assert (await routed_oneshot(h, "eval_judge", _OneShot(ok=True), _req()))[0].ok  # loại khác vẫn chạy


def test_error_sig_ignores_ids_and_numbers():
    assert KB.error_sig("Run r_abc123 failed at 12:30 req 0123abcdef99") == KB.error_sig("Run r_zz9 failed at 09:01 req fedcba987654")
    assert KB.error_sig("boom A") != KB.error_sig("boom B")


def test_kind_breaker_config_defaults_and_validation():
    kb = DEFAULTS["runs"]["kind_breaker"]
    assert kb["threshold"] == 5 and kb["window_s"] == 600 and kb["pause_s"] == 1800 and "eval" in kb["kinds"] and "adhoc" not in kb["kinds"]
    validate_setting("runs.kind_breaker.threshold", 3)
    validate_setting("runs.kind_breaker", {"enabled": False, "kinds": ["eval"]})
    for k, v in (("runs.kind_breaker.threshold", 0), ("runs.kind_breaker.pause_s", "30"), ("runs.kind_breaker.enabled", "yes"),
                 ("runs.kind_breaker.kinds", "eval"), ("runs.kind_breaker", 5)):
        with pytest.raises(ValueError):
            validate_setting(k, v)


# ============================================================================ thông báo + web
def test_notify_texts_fixed_and_metadata_only():
    from cfharness.notify.slack import format_message as _slack_format
    from cfharness.notify.telegram import format_event

    secret_msg = REAL_EXPIRED + " /Users/an/.claude/.credentials.json"
    ev = make_event("auth.blocked", None, {"message": secret_msg, "run_id": "r_1"})
    for t in (_slack_format(ev), format_event(ev)):
        assert t and "Mất đăng nhập Claude" in t and ".credentials" not in t and "r_1" not in t
    ev2 = make_event("run.repeated_failure", None, {"kind": "eval", "count": 5, "window_s": 600, "pause_s": 1800, "error": "API Error: 500"})
    t2 = format_event(ev2)
    assert "eval" in t2 and "5 lần" in t2 and "10 phút" in t2 and "30 phút" in t2
    bad = make_event("run.repeated_failure", "a", {"kind": "<b>x</b>", "count": 3, "error": "e"})
    assert "<b>" not in (_slack_format(bad) or "")  # kind lạ → dạng cũ theo agent


def test_auth_blocked_in_default_notify_events():
    from cfharness import notify_events

    for ch in ("telegram", "slack"):
        assert "auth.blocked" in DEFAULTS["notify"][ch]["events"]
    notify_events.validate(["auth.blocked"])


async def test_estop_get_carries_auth_block_bool_for_web_banner(hub_home):
    from cfharness.daemon import Daemon

    d = Daemon(hub_home, runtime=FakeRuntime())
    try:
        r = await d._dispatch({"jsonrpc": "2.0", "id": 1, "method": "estop.get", "params": {}})
        assert r["result"]["auth_block"] is False and "on" in r["result"]
        d.hub.store.state_set("auth_block", {"message": REAL_EXPIRED + " secret"})
        r = await d._dispatch({"jsonrpc": "2.0", "id": 2, "method": "estop.get", "params": {}})
        assert r["result"]["auth_block"] is True and "secret" not in json.dumps(r["result"])  # chỉ bool, không thông điệp
    finally:
        d.hub.store.close()


def test_base_template_has_auth_banner():
    from pathlib import Path

    t = (Path(__file__).resolve().parents[1] / "src" / "cfharness" / "web" / "templates" / "base.html").read_text(encoding="utf-8")
    assert 'id="auth-banner"' in t and "badge.auth_block" in t and 'href="/settings/accounts"' in t


async def test_nav_badge_auth_block_from_estop_get(monkeypatch):
    from cfharness.web import app as A

    async def fake_rpc(request, method, params=None):
        return {"approval.list": [], "estop.get": {"on": False, "auth_block": True}, "hub.frozen": {}}.get(method)

    async def fake_q(request, status):
        return []

    monkeypatch.setattr(A, "rpc", fake_rpc)
    monkeypatch.setattr(A, "questions", fake_q)
    b = await A._nav_badge_core(None)
    assert b["auth_block"] is True and b["estop"] is False




async def test_manual_eval_run_blocked_when_eval_kinds_paused(make_hub):
    """`cfharness eval run` cùng điều kiện với gate: eval/eval_judge đang ngắt → Blocked ngay, không mở lượt eval chấm 0 giả."""
    h = make_hub()
    gate = h.evals.gate
    h.evals.golden.add({"agent_id": "a", "prompt": "p", "checker": {"kind": "llm_judge", "rubric": "answer must be correct"}}, created_by="user:cli")
    for _ in range(5):
        h.kind_breaker.record("eval_judge", "failed", "API Error: 500")
    before = h.store.conn.execute("SELECT COUNT(*) FROM eval_runs").fetchone()[0]
    with pytest.raises(Blocked) as ei:
        await gate.run_manual("a")
    assert ei.value.data["eval_paused"] == "kind_paused" and "eval_judge" in str(ei.value)
    assert h.store.conn.execute("SELECT COUNT(*) FROM eval_runs").fetchone()[0] == before
