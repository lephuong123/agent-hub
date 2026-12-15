"""plan-reply-ux D1 — lượt chat của điều phối viên hỏng vì hạn mức / đăng nhập / mạng: tin tiếng Việt theo lớp lỗi + giữ câu hỏi chờ
và tự chạy lại ĐÚNG MỘT LẦN khi Claude dùng được lại (không chạy nếu người đã gửi tin mới). Daemon in-process + ScriptedRuntime."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from cfharness.events import make_event
from cfharness.manager import chatview
from cfharness.manager.turn_errors import RETRY_OPT, STATE_KEY, classify, fail_text
from cfharness.tui.chat import failure_text
from m7_fake import MgrScript, close, make_daemon, rpc, wait_status

RATE_ERR = "You've hit your 5-hour limit · resets 5pm (Asia/Ho_Chi_Minh)"
AUTH_ERR = "Failed to authenticate. API Error: 401 OAuth session expired and could not be refreshed"
NET_ERR = "API Error: Can't reach the Anthropic API (Connection error.)"


class FailScript(MgrScript):
    """Lượt điều phối viên: lấy hành vi từ hàng đợi `plan` (mặc định: trả lời bình thường)."""

    def __init__(self) -> None:
        super().__init__()
        self.hold_manager = False
        self.plan: list[dict[str, Any]] = []

    def __call__(self, spec: Any) -> dict[str, Any]:
        b = super().__call__(spec)
        if "[cfharness · OWNER" in spec.prompt and self.plan:
            return {**b, **self.plan.pop(0)}
        return b


def fail(err: str) -> dict[str, Any]:
    return {"subtype": "error_during_execution", "error_text": err, "hold": False}


@pytest.fixture
async def d(hub_home):
    dm = await make_daemon(hub_home, FailScript())
    dm.hub.agents.create({"id": "boss", "name": "boss", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    await rpc(dm, "manager.set", {"agent_id": "boss"})
    yield dm
    await close(dm)


def _replies(d, run_id):
    return [e.payload for e in d.hub.store.query_events(types=["manager.reply"]) if e.payload.get("run_id") == run_id]


async def _failed_turn(d, err: str, text: str = "có bản v4 chưa?", channel: str = "web") -> dict[str, Any]:
    d.script.plan.append(fail(err))
    res = await rpc(d, "manager.chat", {"channel": channel, "text": text})
    await wait_status(d, res["run_id"], ("failed", "rate_limited", "crashed"))
    await asyncio.sleep(0.05)
    return res


def _manager_runs(d, cid):
    rows = d.hub.store.conn.execute("SELECT id FROM runs WHERE kind='manager' ORDER BY queued_at").fetchall()
    return [r for r in (d.hub.store.get_run(x[0]) for x in rows) if (r["run_opts"] or {}).get("manager_conversation") == cid]


# ------------------------------------------------------------------ phân lớp + chữ (thuần)
def test_classify_real_cli_messages_and_ignores_agent_summary():
    assert classify({"outcome": "failed", "error": RATE_ERR}) == "rate_limit"
    assert classify({"outcome": "rate_limited", "error": None}) == "rate_limit"
    assert classify({"outcome": "failed", "error": AUTH_ERR}) == "auth"
    assert classify({"outcome": "failed", "error": "OAuth token revoked"}) == "auth"
    assert classify({"outcome": "failed", "error": "boom", "id": "r1"}, auth_block={"run_id": "r1"}) == "auth"
    assert classify({"outcome": "failed", "error": NET_ERR}) == "network"
    assert classify({"outcome": "crashed", "error": "ECONNRESET"}) == "network"
    # chữ của agent (summary) không bao giờ quyết lớp lỗi; lỗi khác / người huỷ → None
    assert classify({"outcome": "failed", "error": "guard chặn", "summary": RATE_ERR}) is None
    assert classify({"outcome": "cancelled", "error": RATE_ERR}) is None
    assert classify({"outcome": "budget_exceeded", "error": "hết ngân sách"}) is None


def test_fail_text_vietnamese_keeps_prefix_and_tui_parse():
    at = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(hours=1)
    t = fail_text("rate_limit", retry_at=at, will_retry=True)
    assert t.startswith(chatview.FAIL_PREFIX) and t.endswith(")")
    assert at.astimezone().strftime("%H:%M") in t and "tự trả lời" in t and "Tài khoản AI" in t
    assert "limit" not in t.lower()  # không còn chữ lỗi tiếng Anh
    assert failure_text(t).plain.startswith("✗ Điều phối viên không trả lời được (hết hạn mức Claude)")
    a = fail_text("auth", will_retry=True)
    assert "Phiên đăng nhập Claude đã hết hạn" in a and "Đăng nhập lại" in a
    n = fail_text("network", will_retry=True, network_delay_s=60)
    assert "thử lại sau 1 phút" in n
    assert "tự" not in fail_text("network", will_retry=False)


# ------------------------------------------------------------------ giữ câu hỏi + chạy lại
async def test_rate_limit_turn_shows_vietnamese_and_marks_pending_retry(d):
    res = await _failed_turn(d, RATE_ERR)
    cid = res["conversation_id"]
    p = _replies(d, res["run_id"])[-1]
    assert p["ok"] is False and p["fail_class"] == "rate_limit" and p["will_retry"] is True
    assert "hết hạn mức" in p["text"] and RATE_ERR not in p["text"]
    msgs = d.hub.manager.history(cid)
    assert msgs[-1]["role"] == "manager" and msgs[-1]["text"] == p["text"]
    e = d.hub.store.state_get(STATE_KEY)[cid]
    assert e["class"] == "rate_limit" and e["run_id"] == res["run_id"] and e["due"] is not None
    assert e["message_id"] == [m for m in msgs if m["role"] == "user"][-1]["id"]


async def test_retry_runs_original_question_once_then_stops(d):
    res = await _failed_turn(d, RATE_ERR)
    cid = res["conversation_id"]
    d.script.plan.append(fail(RATE_ERR))  # lượt chạy lại cũng hỏng → KHÔNG hẹn lần hai
    assert d.hub.manager.retry.fire(cid, "timer") == "submitted"
    assert STATE_KEY not in (d.hub.store.state_get(STATE_KEY) or {}) or cid not in d.hub.store.state_get(STATE_KEY)
    runs = _manager_runs(d, cid)
    assert len(runs) == 2
    retry = runs[-1]
    assert retry["run_opts"][RETRY_OPT] > 0
    assert "AUTOMATIC RETRY" in retry["prompt"] and "có bản v4 chưa?" in retry["prompt"]
    await wait_status(d, retry["id"], ("failed", "rate_limited"))
    await asyncio.sleep(0.05)
    p = _replies(d, retry["id"])[-1]
    assert p["will_retry"] is False and "Gửi lại câu hỏi" in p["text"]
    assert cid not in (d.hub.store.state_get(STATE_KEY) or {})
    assert d.hub.manager.retry.fire(cid, "timer") == "dropped:none"
    # tin người không bị nhân đôi khi chạy lại
    assert [m["text"] for m in d.hub.manager.history(cid) if m["role"] == "user"] == ["có bản v4 chưa?"]
    rows = d.hub.store.conn.execute("SELECT data FROM audit_log WHERE kind='manager.turn_retry'").fetchall()
    assert rows


async def test_newer_user_message_cancels_pending_retry(d):
    res = await _failed_turn(d, RATE_ERR)
    cid = res["conversation_id"]
    r2 = await rpc(d, "manager.chat", {"channel": "web", "text": "xong chưa có v4 chưa >", "conversation_id": cid})
    await wait_status(d, r2["run_id"], ("completed",))
    assert cid not in (d.hub.store.state_get(STATE_KEY) or {})
    assert d.hub.manager.retry.fire(cid, "timer") == "dropped:none"
    # đánh dấu sót lại (vd ghi tay) nhưng có tin mới hơn → vẫn không chạy lại
    e = {"message_id": 1, "run_id": res["run_id"], "class": "rate_limit", "channel": "web", "at": "x", "failed_ts": time.time(), "due": None}
    d.hub.store.state_set(STATE_KEY, {cid: e})
    assert d.hub.manager.retry.fire(cid, "timer") == "dropped:newer_message"
    assert len(_manager_runs(d, cid)) == 2


async def test_network_failure_retries_automatically_after_delay(d):
    d.hub.config.set("manager.turn_retry", {"enabled": True, "network_delay_s": 0.2, "fallback_s": 900})
    res = await _failed_turn(d, NET_ERR)
    cid = res["conversation_id"]
    p = _replies(d, res["run_id"])[-1]
    assert p["fail_class"] == "network" and p["will_retry"] is True and "Không kết nối được tới Claude" in p["text"]
    for _ in range(100):
        if len(_manager_runs(d, cid)) == 2:
            break
        await asyncio.sleep(0.02)
    runs = _manager_runs(d, cid)
    assert len(runs) == 2 and runs[-1]["run_opts"][RETRY_OPT]
    await wait_status(d, runs[-1]["id"], ("completed",))
    await asyncio.sleep(0.05)
    assert _replies(d, runs[-1]["id"])[-1]["ok"] is True


async def test_auth_failure_waits_for_auth_cleared(d):
    res = await _failed_turn(d, AUTH_ERR)
    cid = res["conversation_id"]
    d.hub.store.state_set("auth_block", {"message": "x", "run_id": res["run_id"], "at": "2026-12-12T00:00:00Z"})  # hub chặn đăng nhập
    p = _replies(d, res["run_id"])[-1]
    assert p["fail_class"] == "auth" and "retry_at" not in p and p["will_retry"] is True
    assert d.hub.store.state_get(STATE_KEY)[cid]["due"] is not None  # F5: hẹn dò `claude auth status` (không chỉ chờ event)
    assert d.hub.manager.retry.fire(cid, "timer") == "waiting:auth_probe"  # dò: runtime giả không xác định → hẹn lại
    for _ in range(50):
        if cid in d.hub.manager.retry._handles:
            break
        await asyncio.sleep(0.02)
    assert d.hub.store.state_get(STATE_KEY)[cid]["due"] > time.time() + 100
    assert d.hub.manager.retry.fire(cid, "run.completed") == "waiting:auth"  # cờ chặn còn → chờ
    assert len(_manager_runs(d, cid)) == 1
    d.hub.runs.clear_auth_block(by="human")  # → event auth.cleared → chạy lại
    for _ in range(100):
        if len(_manager_runs(d, cid)) == 2:
            break
        await asyncio.sleep(0.02)
    assert len(_manager_runs(d, cid)) == 2
    assert cid not in (d.hub.store.state_get(STATE_KEY) or {})


async def test_account_switch_retries_rate_limited_question_now(d):
    res = await _failed_turn(d, RATE_ERR)
    cid = res["conversation_id"]
    d.hub.publish(make_event("account.switched", None, {"from": "a", "to": "a", "by": "user"}))  # chọn lại đúng tài khoản → không
    await asyncio.sleep(0.05)
    assert len(_manager_runs(d, cid)) == 1
    d.hub.publish(make_event("account.switched", None, {"from": "a", "to": "b", "by": "user"}))
    for _ in range(100):
        if len(_manager_runs(d, cid)) == 2:
            break
        await asyncio.sleep(0.02)
    assert len(_manager_runs(d, cid)) == 2


async def test_rate_limit_gate_still_closed_rearms_instead_of_running(d):
    res = await _failed_turn(d, RATE_ERR)
    cid = res["conversation_id"]
    until = datetime.now(timezone.utc) + timedelta(hours=2)
    key = d.hub.dispatcher.active_account()
    d.hub.store.state_set("rate_limit_gates", {key: {"until": until.isoformat().replace("+00:00", "Z"), "source": "event"}})
    assert d.hub.manager.retry.fire(cid, "timer") == "waiting:rate_limit"
    assert abs(d.hub.store.state_get(STATE_KEY)[cid]["due"] - until.timestamp()) < 2
    assert len(_manager_runs(d, cid)) == 1


async def test_other_errors_and_ticks_are_not_held(d):
    res = await _failed_turn(d, "guard denied something")
    p = _replies(d, res["run_id"])[-1]
    assert "fail_class" not in p and p["text"].startswith(chatview.FAIL_PREFIX)
    assert not d.hub.store.state_get(STATE_KEY)
    # lượt nhịp (tick) hỏng vì hạn mức: chữ tiếng Việt nhưng không giữ/chạy lại
    run = dict(d.hub.store.get_run(res["run_id"]))
    run["run_opts"] = {**run["run_opts"], "manager_kind": "tick"}
    run.update(error=RATE_ERR)
    d.hub.manager._finish_run(run)
    p = _replies(d, res["run_id"])[-1]
    assert p["fail_class"] == "rate_limit" and p["will_retry"] is False
    assert not d.hub.store.state_get(STATE_KEY)


async def test_disabled_config_does_not_hold(d):
    d.hub.config.set("manager.turn_retry", {"enabled": False})
    res = await _failed_turn(d, RATE_ERR)
    p = _replies(d, res["run_id"])[-1]
    assert p["fail_class"] == "rate_limit" and p["will_retry"] is False
    assert not d.hub.store.state_get(STATE_KEY)


async def test_pending_retry_survives_restart_via_start(d):
    res = await _failed_turn(d, RATE_ERR)
    cid = res["conversation_id"]
    e = d.hub.store.state_get(STATE_KEY)[cid]
    d.hub.store.state_set(STATE_KEY, {cid: {**e, "due": 0}})  # đã tới hạn khi daemon khởi động lại
    for h in d.hub.manager.retry._handles.values():
        h.cancel()
    d.hub.manager.retry._handles.clear()
    d.hub.manager.retry.start()
    for _ in range(100):
        if len(_manager_runs(d, cid)) == 2:
            break
        await asyncio.sleep(0.02)
    assert len(_manager_runs(d, cid)) == 2


def test_telegram_hint_uses_channel_command():
    from cfharness.chat.manager_chat import ManagerChat

    class Bot:
        def cmd(self, name):
            return f"/{name}"

    mc = ManagerChat.__new__(ManagerChat)
    mc.bot = Bot()
    assert "/taikhoan" in mc._fail_hint({"ok": False, "fail_class": "rate_limit"})
    assert "/taikhoan" in mc._fail_hint({"ok": False, "fail_class": "auth"})
    assert mc._fail_hint({"ok": False, "fail_class": "network"}) == ""
    assert mc._fail_hint({"ok": True, "fail_class": "rate_limit"}) == ""


async def test_pending_retry_expires_after_a_day(d):
    res = await _failed_turn(d, AUTH_ERR)
    cid = res["conversation_id"]
    e = d.hub.store.state_get(STATE_KEY)[cid]
    d.hub.store.state_set(STATE_KEY, {cid: {**e, "failed_ts": e["failed_ts"] - 2 * 86400}})
    assert d.hub.manager.retry.fire(cid, "auth.cleared") == "dropped:expired"
    assert cid not in (d.hub.store.state_get(STATE_KEY) or {})


async def test_auth_probe_retries_when_login_works_again_without_auth_block(d, monkeypatch):
    """F5: lỗi đăng nhập thoáng qua không dựng `auth_block` → không bao giờ có `auth.cleared`; hẹn dò `claude auth status` → chạy lại."""
    d.hub.config.set("manager.turn_retry", {"enabled": True, "network_delay_s": 60, "fallback_s": 900, "auth_probe_s": 0.1})
    res = await _failed_turn(d, AUTH_ERR)
    cid = res["conversation_id"]
    d.hub.store.state_set("auth_block", None)  # thoáng qua: `claude auth status` vẫn đăng nhập → hub không chặn (không có auth.cleared)
    assert d.hub.store.state_get(STATE_KEY)[cid]["class"] == "auth"
    state = {"ok": None}

    async def auth_ok(_rt):
        return state["ok"]

    monkeypatch.setattr(d.hub.runs, "_auth_ok", auth_ok)
    await asyncio.sleep(0.35)  # vài lượt dò: chưa xác định → hẹn lại, không chạy
    assert len(_manager_runs(d, cid)) == 1 and cid in (d.hub.store.state_get(STATE_KEY) or {})
    state["ok"] = True
    for _ in range(100):
        if len(_manager_runs(d, cid)) == 2:
            break
        await asyncio.sleep(0.02)
    assert len(_manager_runs(d, cid)) == 2 and cid not in (d.hub.store.state_get(STATE_KEY) or {})
    row = d.hub.store.conn.execute("SELECT data FROM audit_log WHERE kind='manager.turn_retry' ORDER BY id DESC LIMIT 1").fetchone()
    assert "auth_probe" in row[0]


async def test_auth_probe_clears_stale_auth_block(d, monkeypatch):
    res = await _failed_turn(d, AUTH_ERR)
    cid = res["conversation_id"]
    d.hub.store.state_set("auth_block", {"message": "x", "run_id": res["run_id"], "at": "2026-12-12T00:00:00Z"})

    async def auth_ok(_rt):
        return True

    monkeypatch.setattr(d.hub.runs, "_auth_ok", auth_ok)
    assert d.hub.manager.retry.fire(cid, "timer") == "waiting:auth_probe"
    for _ in range(100):
        if len(_manager_runs(d, cid)) == 2:
            break
        await asyncio.sleep(0.02)
    assert len(_manager_runs(d, cid)) == 2 and not d.hub.runs.auth_block
    assert [e for e in d.hub.store.query_events(types=["auth.cleared"]) if e.payload.get("by") == "auto_recheck"]


async def test_retry_keeps_attachment_notes_of_original_message(d):
    """F5: tin lưu trong DB chỉ có tên tệp — lượt chạy lại phải mang lại ghi chú đính kèm (đường dẫn) của tin gốc."""
    import base64

    from cfharness.manager.turn_errors import ATTACH_OPT

    png = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                        "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
    d.script.plan.append(fail(RATE_ERR))
    res = await rpc(d, "manager.chat", {"channel": "web", "text": "xem ảnh này", "images": [{"name": "a.png", "data_b64": base64.b64encode(png).decode()}],
                                        "files": [{"name": "ghi chu.txt", "data_b64": base64.b64encode(b"hello").decode()}]})
    await wait_status(d, res["run_id"], ("failed", "rate_limited", "crashed"))
    await asyncio.sleep(0.05)
    cid = res["conversation_id"]
    first = d.hub.store.get_run(res["run_id"])
    note = first["run_opts"][ATTACH_OPT]
    assert "image(s)" in note and "file(s)" in note
    assert d.hub.store.state_get(STATE_KEY)[cid]["attach_note"] == note
    assert d.hub.manager.retry.fire(cid, "account.switched") == "submitted"
    retry = _manager_runs(d, cid)[-1]
    assert note in retry["prompt"] and "AUTOMATIC RETRY" in retry["prompt"] and "xem ảnh này" in retry["prompt"]
    assert ATTACH_OPT not in retry["run_opts"]


async def test_no_attachment_note_without_attachments(d):
    from cfharness.manager.turn_errors import ATTACH_OPT

    res = await _failed_turn(d, RATE_ERR)
    assert ATTACH_OPT not in d.hub.store.get_run(res["run_id"])["run_opts"]
    assert "attach_note" not in d.hub.store.state_get(STATE_KEY)[res["conversation_id"]]


# ------------------------------------------------------------------ F1: "Thử lại ngay" (manager.retry_now) + cờ trên lịch sử
async def test_history_marks_fail_class_and_pending_retry(d):
    res = await _failed_turn(d, NET_ERR)
    cid = res["conversation_id"]
    mgr = [m for m in d.hub.manager.history(cid) if m["role"] == "manager"][-1]
    assert mgr["fail_class"] == "network" and mgr["retry"] is True
    d.hub.manager.retry.clear(cid, "test")
    mgr = [m for m in d.hub.manager.history(cid) if m["role"] == "manager"][-1]
    assert mgr["fail_class"] == "network" and "retry" not in mgr


def test_fail_class_of_only_hub_fail_text():
    from cfharness.manager.turn_errors import fail_class_of

    assert fail_class_of(fail_text("auth", will_retry=True)) == "auth"
    assert fail_class_of(fail_text("rate_limit")) == "rate_limit"
    assert fail_class_of("(Điều phối viên không trả lời được: lỗi — x)") is None
    assert fail_class_of("phiên đăng nhập Claude hết hạn — x") is None


async def test_retry_now_runs_question_immediately_once(d):
    d.hub.config.set("manager.turn_retry", {"enabled": True, "network_delay_s": 3600, "fallback_s": 900})
    res = await _failed_turn(d, NET_ERR)
    cid = res["conversation_id"]
    r = await rpc(d, "manager.retry_now", {"conversation_id": cid})
    assert r["result"] == "submitted" and r["message"]
    runs = _manager_runs(d, cid)
    assert len(runs) == 2 and runs[-1]["run_opts"][RETRY_OPT]
    await wait_status(d, runs[-1]["id"], ("completed",))
    r2 = await rpc(d, "manager.retry_now", {"conversation_id": cid})
    assert r2["result"] == "none" and len(_manager_runs(d, cid)) == 2
    au = d.hub.store.conn.execute("SELECT data FROM audit_log WHERE kind='manager.turn_retry'").fetchall()
    assert au and '"manual"' in au[-1][0]
    assert d.hub.store.conn.execute("SELECT COUNT(*) FROM audit_log WHERE kind='manager.retry_now'").fetchone()[0] == 2


async def test_retry_now_still_waits_while_auth_blocked(d):
    res = await _failed_turn(d, AUTH_ERR)
    cid = res["conversation_id"]
    d.hub.store.state_set("auth_block", {"message": "x", "run_id": res["run_id"], "at": "2026-12-12T00:00:00Z"})
    r = await rpc(d, "manager.retry_now", {"conversation_id": cid})
    assert r["result"] == "waiting:auth" and "đăng nhập" in r["message"]
    assert len(_manager_runs(d, cid)) == 1 and cid in d.hub.store.state_get(STATE_KEY)  # vẫn giữ câu hỏi chờ


async def test_retry_now_early_press_waits_for_real_rate_limit_reset(d):
    """Cổng hạn mức đã gỡ (gate_peek None) nhưng giờ mở lại thật của lượt hỏng còn ở phía trước → bấm "Thử lại ngay" vẫn chờ, không đốt
    lượt chạy lại duy nhất của tin."""
    res = await _failed_turn(d, RATE_ERR)
    cid = res["conversation_id"]
    reset = time.time() + 3600
    e = d.hub.store.state_get(STATE_KEY)[cid]
    d.hub.store.state_set(STATE_KEY, {cid: {**e, "reset_ts": reset, "due": reset}})
    d.hub.store.state_set("rate_limit_gates", {})
    r = await rpc(d, "manager.retry_now", {"conversation_id": cid})
    assert r["result"] == "waiting:rate_limit"
    assert len(_manager_runs(d, cid)) == 1 and abs(d.hub.store.state_get(STATE_KEY)[cid]["due"] - reset) < 2
    d.hub.store.state_set(STATE_KEY, {cid: {**d.hub.store.state_get(STATE_KEY)[cid], "reset_ts": time.time() - 1}})
    r = await rpc(d, "manager.retry_now", {"conversation_id": cid})
    assert r["result"] == "submitted" and len(_manager_runs(d, cid)) == 2


async def test_retry_keeps_attachment_note_of_steered_message(d):
    """Tin có ảnh steer vào run đang chạy (không phải tin đầu của run) → run hỏng → lượt chạy lại vẫn thấy ảnh của tin đó."""
    import base64

    from cfharness.manager.turn_errors import STEER_ATTACH_KEY

    png = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                        "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
    d.script.hold_manager = True
    res = await rpc(d, "manager.chat", {"channel": "web", "text": "bắt đầu"})
    await wait_status(d, res["run_id"], ("running",))
    cid = res["conversation_id"]
    r2 = await rpc(d, "manager.chat", {"channel": "web", "text": "xem thêm ảnh", "conversation_id": cid,
                                       "images": [{"name": "b.png", "data_b64": base64.b64encode(png).decode()}]})
    assert r2["steered"]
    mid = d.hub.store.conn.execute("SELECT MAX(id) FROM manager_messages WHERE conversation_id=? AND role='user'", (cid,)).fetchone()[0]
    note = d.hub.store.state_get(STEER_ATTACH_KEY)[str(mid)]
    assert "image(s)" in note and "attachments/" in note
    # run hỏng (mô phỏng): giữ câu hỏi = tin steer (tin người cuối của run) kèm ghi chú của nó
    run = d.hub.store.get_run(res["run_id"])
    conv = d.hub.manager._conv_row(cid)
    entry = d.hub.manager.retry.hold(run, conv, "rate_limit", None)
    assert entry["message_id"] == mid and entry["attach_note"] == note
    await rpc(d, "run.stop", {"id": res["run_id"]})
    await wait_status(d, res["run_id"], ("cancelled", "completed", "failed"))
    d.script.hold_manager = False
    assert d.hub.manager.retry.fire(cid, "account.switched") == "submitted"
    retry = _manager_runs(d, cid)[-1]
    assert note in retry["prompt"] and "xem thêm ảnh" in retry["prompt"]


def test_steer_attach_notes_are_bounded(hub_home):
    from cfharness.hub import Hub
    from cfharness.manager.turn_errors import STEER_ATTACH_KEY, STEER_ATTACH_MAX

    h = Hub(hub_home)
    for i in range(STEER_ATTACH_MAX + 7):
        h.manager.retry.note_steer_attach(i, f"n{i}")
    d = h.store.state_get(STEER_ATTACH_KEY)
    assert len(d) == STEER_ATTACH_MAX and "0" not in d and d[str(STEER_ATTACH_MAX + 6)] == f"n{STEER_ATTACH_MAX + 6}"
