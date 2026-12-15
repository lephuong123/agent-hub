"""plan-reply-ux D3 — task treo mà người không biết: phụ thuộc đã mất → blocked{dep_gone}; bộ dò "đứng yên" → event `task.stale`
(điều phối viên quyết, hub không tự huỷ); `block_reason` có lệnh cho người → câu hỏi cho NGƯỜI có khối lệnh copy được; danh sách
task treo CHỈ ĐỌC (`task.stuck` / `cfharness task stuck`). Không gọi claude: ScriptedRuntime."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from cfharness import auth
from cfharness.daemon import OFFLOAD_READS
from cfharness.dispatch.stuck import BLOCKQ_KEY, DEP_GONE, DONE_LABEL, STALE_KEY, human_commands
from cfharness.events import EVENT_LEVELS
from cfharness.hub import Hub
from m3_fake import ScriptedRuntime


async def settle(cond, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await asyncio.sleep(0.02)
        if cond():
            return
    raise AssertionError("hết giờ chờ điều kiện")


@pytest.fixture
def hub(hub_home):
    rt = ScriptedRuntime(lambda spec: {"text": "ok", "hold": "HOLD" in spec.prompt})
    h = Hub(hub_home, runtime=rt)
    h.config.set("tasks.tick_s", 0.05)
    h.start()
    h.agents.create({"id": "w1", "name": "w1", "role": "worker"})
    h.rt = rt  # type: ignore[attr-defined]
    yield h
    try:
        rt.release()
    except RuntimeError:  # loop của test đã đóng trước teardown fixture đồng bộ (thỉnh thoảng) — cổng giữ không còn ai chờ
        pass
    h.runs.shutting_down = True
    h.store.close()


def _ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def _age(h: Hub, tid: str, hours: float) -> None:
    h.store.conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (_ago(hours), tid))


def _events(h: Hub, typ: str):
    return list(h.store.query_events(types=[typ]))


# ------------------------------------------------------------------ trích lệnh (thuần)
def test_human_commands_extraction():
    r = "Sandbox chặn git. Bạn chạy tay giúp:\n```bash\ngit add -A && git commit -m 'x'\n```\nrồi báo lại."
    assert human_commands(r) == ["git add -A && git commit -m 'x'"]
    assert human_commands("Cần chạy:\n$ launchctl kickstart -k gui/501/io.app\n$ ls") == ["launchctl kickstart -k gui/501/io.app", "ls"]
    # khối không khai ngôn ngữ: cần từ gợi ý chạy lệnh + dòng đầu giống lệnh
    assert human_commands("Bạn chạy tay giúp:\n```\ngit -C ~/repo push origin main\n```") == ["git -C ~/repo push origin main"]
    assert human_commands("Khối shell khai rõ, lệnh một từ:\n```sh\nmake\n```") == ["make"]
    many = "\n".join(f"$ echo {i}" for i in range(9))
    assert len(human_commands(many)) == 5
    assert human_commands("```bash\n" + "x" * 900 + "\n```")[0] == "x" * 500


def test_human_commands_negative_cases():
    """F5: chặt hơn — chỉ khối mã shell / khối không ngôn ngữ kèm gợi ý / dòng `$ …`; không mở câu hỏi "chạy lệnh" nhầm."""
    # backtick một dòng (kể cả có từ gợi ý) không còn là lệnh cho người
    assert human_commands("Hãy chạy lệnh `sudo launchctl bootstrap system /Library/x.plist` trên máy") == []
    assert human_commands("file `STATE.md` thiếu mục `goal`") == []
    assert human_commands("thiếu quyền ghi `src/a.py`, sandbox chặn") == []
    # khối mã ngôn ngữ khác / log / traceback
    assert human_commands("Lệnh lỗi, code:\n```python\nimport os\nos.remove('x')\n```") == []
    assert human_commands("Chạy thất bại:\n```\nTraceback (most recent call last):\n  File \"a.py\", line 1\n```") == []
    assert human_commands("Kết quả:\n```json\n{\"ok\": false}\n```") == []
    # khối không ngôn ngữ mà không có từ gợi ý chạy lệnh → chỉ là trích dẫn
    assert human_commands("Thiếu dữ liệu, trích log:\n```\nERROR upstream timeout after 30s\n```") == []
    assert human_commands("Bị chặn:\n```\n{\"ok\": false}\n```") == []
    assert human_commands("") == [] and human_commands(None) == []
    assert human_commands("Giá $ 30 mỗi tháng") == []  # `$` giữa dòng không phải dấu nhắc lệnh


def test_human_commands_ignore_log_lines_even_with_cue():
    """Lý do chặn có từ gợi ý ("chạy", "run", "sandbox") + khối log/thông báo lỗi không khai ngôn ngữ → không phải lệnh cho người."""
    for log_block in ("ERROR upstream timeout after 30s", "Permission denied (publickey).", "npm ERR! code E404",
                      "warning unused variable x in a.py", "fatal error: no such file", "Connection refused by host db:5432",
                      "2026-12-13 10:00:01 worker started pid=12", "[10:00] job queued", "build failed with exit code 1",
                      "Killed process 4242 (python)", "INFO server listening on :8080"):
        assert human_commands(f"Chạy thất bại, log:\n```\n{log_block}\n```") == [], log_block
        assert human_commands(f"run failed in sandbox:\n```\n{log_block}\n```") == [], log_block
    # khối shell khai rõ nhưng là output lỗi
    assert human_commands("Lệnh chạy ra:\n```console\nERROR Failed to bind :8080\n```") == []
    # dòng `$ ` mà là log (dấu nhắc in lại trong output) — vẫn nhận lệnh thật
    assert human_commands("Chạy tay giúp:\n$ git push origin main") == ["git push origin main"]
    assert human_commands("output:\n$ ERROR denied") == []
    # lệnh thật trong khối không ngôn ngữ, kể cả có dòng output phía sau không mang dấu log
    assert human_commands("Bạn chạy tay giúp:\n```\n./scripts/deploy.sh --prod\n```") == ["./scripts/deploy.sh --prod"]
    assert human_commands("Sandbox chặn, chạy giúp:\n```\nsudo launchctl kickstart -k system/io.app\n```") == ["sudo launchctl kickstart -k system/io.app"]


# ------------------------------------------------------------------ phụ thuộc đã mất
async def test_child_of_archived_parent_becomes_blocked_dep_gone(hub):
    p = hub.tasks.create({"title": "parent", "body": "HOLD", "assignee": "w1"})
    c = hub.tasks.create({"title": "child", "body": "x", "assignee": "w1", "parents": [p["id"]]})
    assert hub.tasks.row(c["id"])["status"] == "todo"
    await settle(lambda: hub.tasks.row(p["id"])["status"] == "running")
    await hub.tasks.archive(p["id"], reason="người huỷ")
    hub.dispatcher.tick()
    t = hub.tasks.row(c["id"])
    assert t["status"] == "blocked" and t["block_reason"].startswith(DEP_GONE) and p["id"] in t["block_reason"]
    ev = [e for e in _events(hub, "task.status") if e.task_id == c["id"] and e.payload["to"] == "blocked"]
    assert ev and ev[-1].payload["reason"].startswith(DEP_GONE)
    # gỡ blocked mà cha vẫn mất → lại blocked (không bao giờ chạy với phụ thuộc đã mất)
    hub.tasks.unblock(c["id"])
    hub.dispatcher.tick()
    assert hub.tasks.row(c["id"])["status"] == "blocked"


async def test_parent_done_then_archived_does_not_block_child(hub):
    """F5: cha đã `done` rồi mới lưu trữ — kết quả vẫn dùng được → con chạy bình thường, không `dep_gone`."""
    p = hub.tasks.create({"title": "parent", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(p["id"])["status"] == "done")
    await hub.tasks.archive(p["id"], reason="dọn bảng")
    assert hub.tasks.row(p["id"])["done_at"]
    c = hub.tasks.create({"title": "child", "body": "HOLD", "assignee": "w1", "parents": [p["id"]]})
    assert hub.tasks.row(c["id"])["status"] == "ready"  # tạo sau khi cha đã lưu trữ
    c2 = hub.tasks.create({"title": "child2", "body": "HOLD", "assignee": "w1"})
    hub.store.conn.execute("INSERT INTO task_links(parent_id, child_id, created_at) VALUES (?,?,?)", (p["id"], c2["id"], _ago(0)))
    hub.store.conn.execute("UPDATE tasks SET status='todo' WHERE id=?", (c2["id"],))
    assert hub.dispatcher.stuck.gone_parents(hub.tasks.row(c2["id"])) == []
    hub.dispatcher._promote()
    assert hub.tasks.row(c2["id"])["status"] == "ready"
    assert DEP_GONE not in [r for it in hub.dispatcher.stuck.stuck_list()["tasks"] for r in it["reasons"]]


async def test_reopened_then_archived_parent_still_counts_as_gone(hub):
    """Cha xong → mở lại (retry) → huỷ: kết quả cũ không còn hiệu lực (done_at bị xoá khi mở lại) → con vẫn `dep_gone`."""
    p = hub.tasks.create({"title": "parent", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(p["id"])["status"] == "done")
    hub.tasks.update(p["id"], {"body": "HOLD"})
    hub.tasks.retry(p["id"])
    assert hub.tasks.row(p["id"])["done_at"] is None
    c = hub.tasks.create({"title": "child", "body": "x", "assignee": "w1", "parents": [p["id"]]})
    await hub.tasks.archive(p["id"], reason="huỷ")
    hub.dispatcher.tick()
    assert hub.tasks.row(c["id"])["status"] == "blocked" and hub.tasks.row(c["id"])["block_reason"].startswith(DEP_GONE)


async def test_child_of_deleted_parent_becomes_blocked(hub):
    p = hub.tasks.create({"title": "parent", "body": "HOLD", "assignee": "w1"})
    c = hub.tasks.create({"title": "child", "body": "x", "assignee": "w1", "parents": [p["id"]]})
    hub.store.conn.execute("UPDATE tasks SET deleted_at=? WHERE id=?", (_ago(0), p["id"]))
    hub.dispatcher.tick()
    t = hub.tasks.row(c["id"])
    assert t["status"] == "blocked" and "đã xoá" in t["block_reason"]


async def test_manager_gets_task_blocked_event_for_dep_gone(hub):
    hub.agents.create({"id": "boss", "name": "boss", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    hub.manager.set("boss")
    p = hub.tasks.create({"title": "parent", "body": "HOLD", "assignee": "w1"})
    c = hub.tasks.create({"title": "child", "body": "x", "assignee": "w1", "parents": [p["id"]]})
    await settle(lambda: hub.tasks.row(p["id"])["status"] == "running")
    await hub.tasks.archive(p["id"])
    hub.dispatcher.tick()
    ev = [e for e in hub.manager.pending if e["kind"] == "task_blocked" and e.get("task_id") == c["id"]]
    assert ev and DEP_GONE in ev[0]["summary"]


# ------------------------------------------------------------------ đứng yên
async def test_stale_scan_reports_once_per_update_and_never_cancels(hub):
    t = hub.tasks.create({"title": "kẹt", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done")
    b = hub.tasks.create({"title": "đợi người", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(b["id"])["status"] == "done")
    hub.tasks.set_status(b["id"], "blocked", reason="cần quyết định của chủ")
    _age(hub, b["id"], 30)
    assert hub.dispatcher.stuck.scan() == [b["id"]]
    ev = [e for e in _events(hub, "task.stale") if e.task_id == b["id"]]
    assert len(ev) == 1 and ev[0].payload["status"] == "blocked" and ev[0].payload["idle_h"] >= 29
    assert ev[0].payload["blocked"] is True
    assert hub.dispatcher.stuck.scan() == []  # cùng updated_at → không báo lại
    assert hub.store.state_get(STALE_KEY) == {b["id"]: hub.tasks.row(b["id"])["updated_at"]}
    assert hub.tasks.row(b["id"])["status"] == "blocked"  # không tự huỷ
    hub.tasks.comment(b["id"], "ping")  # không đổi updated_at của task
    _age(hub, b["id"], 40)  # đổi rồi lại đứng yên → báo lần nữa
    assert hub.dispatcher.stuck.scan() == [b["id"]]


async def test_stale_scan_skips_live_runs_future_not_before_and_children_of_stale(hub):
    live = hub.tasks.create({"title": "đang chạy", "body": "HOLD", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(live["id"])["status"] == "running")
    _age(hub, live["id"], 48)
    p = hub.tasks.create({"title": "cha kẹt", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(p["id"])["status"] == "done")
    hub.tasks.set_status(p["id"], "blocked", reason="kẹt")
    c = hub.tasks.create({"title": "con chờ", "body": "x", "assignee": "w1", "parents": [p["id"]]})
    wait = hub.tasks.create({"title": "chờ hạn mức", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(wait["id"])["status"] == "done")
    hub.tasks.set_status(wait["id"], "ready", reason="rate_limited")
    hub.tasks.update(wait["id"], {"not_before": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()})
    for tid in (p["id"], c["id"], wait["id"]):
        _age(hub, tid, 48)
    out = hub.dispatcher.stuck.scan()
    assert out == [p["id"]]  # chỉ gốc rễ; run sống / có hẹn / con của task kẹt không báo


async def test_stale_disabled_and_throttled(hub):
    hub.config.set("tasks.stale_after_h", 0)
    b = hub.tasks.create({"title": "x", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(b["id"])["status"] == "done")
    hub.tasks.set_status(b["id"], "blocked", reason="kẹt")
    _age(hub, b["id"], 100)
    assert hub.dispatcher.stuck.scan() == []
    hub.config.set("tasks.stale_after_h", 24)
    hub.dispatcher.stuck._last_scan = 0.0
    assert hub.dispatcher.stuck.maybe_scan() == [b["id"]]
    _age(hub, b["id"], 120)
    assert hub.dispatcher.stuck.maybe_scan() == []  # chưa tới stale_check_s


async def test_manager_receives_task_stale_event(hub):
    hub.agents.create({"id": "boss", "name": "boss", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    hub.manager.set("boss")
    b = hub.tasks.create({"title": "đứng yên", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(b["id"])["status"] == "done")
    hub.tasks.set_status(b["id"], "blocked", reason="kẹt")
    hub.manager.pending.clear()
    hub.manager._pending_keys.clear()
    _age(hub, b["id"], 30)
    hub.dispatcher.stuck.scan()
    ev = [e for e in hub.manager.pending if e["kind"] == "task_stale"]
    assert ev and ev[0]["task_id"] == b["id"] and "STALE" in ev[0]["summary"] and "ask_owner_permission" in ev[0]["summary"]


def test_task_stale_event_registered():
    assert EVENT_LEVELS["task.stale"] == "summary"


# ------------------------------------------------------------------ lệnh cho người → câu hỏi
async def test_block_reason_with_command_opens_human_question_and_answer_unblocks(hub):
    hub.agents.create({"id": "boss", "name": "boss", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    hub.manager.set("boss")  # có điều phối viên sẵn sàng — câu hỏi lệnh vẫn thẳng tới NGƯỜI
    t = hub.tasks.create({"title": "commit bản BRD", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done")
    reason = "Sandbox chặn git. Bạn chạy tay:\n```\ngit -C ~/repo add -A && git -C ~/repo commit -m brd\n```"
    hub.tasks.set_status(t["id"], "blocked", reason=reason)
    qs = hub.questions.pending_for_task(t["id"])
    assert len(qs) == 1
    q = qs[0]
    assert q["routed_to"] == "human" and q["status"] == "open" and q["source"] == "block_command"
    assert [o["label"] for o in q["options"]] == [DONE_LABEL]
    assert "```\ngit -C ~/repo add -A && git -C ~/repo commit -m brd\n```" in q["text"] and t["id"] in q["text"]
    assert hub.store.state_get(BLOCKQ_KEY)[t["id"]]
    a = hub.store.conn.execute("SELECT actor, channel FROM audit_log WHERE kind='question.open' ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(a) == ("hub:stuck", "hub")  # F5: hub soạn câu hỏi từ lý do chặn — không ghi như agent hỏi
    hub.questions.answer(q["id"], keys=["1"], by="user", channel="web")
    row = hub.tasks.row(t["id"])
    assert row["status"] in ("ready", "running", "done")  # gỡ blocked → chạy tiếp
    assert any(c["kind"] == "answer" for c in hub.tasks.get(t["id"])["comments"])


async def test_command_question_not_reopened_for_same_reason(hub):
    t = hub.tasks.create({"title": "x", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done")
    reason = "Cần chạy:\n$ launchctl kickstart -k gui/501/io.cfh"
    hub.tasks.set_status(t["id"], "blocked", reason=reason)
    q = hub.questions.pending_for_task(t["id"])[0]
    hub.questions.cancel(q["id"], reason="tự làm", by="user")
    _age(hub, t["id"], 30)
    hub.dispatcher.stuck.scan()  # quét đứng yên cũng thử hỏi — cùng lý do → không hỏi lại
    assert hub.questions.pending_for_task(t["id"]) == []
    assert hub.dispatcher.stuck.maybe_command_question(hub.tasks.row(t["id"])) is None


async def test_block_reason_without_command_opens_no_question(hub):
    t = hub.tasks.create({"title": "x", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done")
    hub.tasks.set_status(t["id"], "blocked", reason="thiếu dữ liệu đầu vào từ khách hàng")
    assert hub.questions.pending_for_task(t["id"]) == []


async def test_stale_running_root_with_command_in_block_reason_gets_question(hub):
    """Ca thật: task gốc `running` nhiều ngày, `block_reason` là lệnh người phải chạy — bộ dò đứng yên mở câu hỏi."""
    t = hub.tasks.create({"title": "gốc", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done")
    hub.tasks.update(t["id"], {"status": "running", "block_reason": "Chạy tay giúp:\n$ launchctl kickstart -k gui/501/io.x"})
    _age(hub, t["id"], 72)
    hub.dispatcher.stuck.scan()
    q = hub.questions.pending_for_task(t["id"])
    assert q and "launchctl kickstart -k gui/501/io.x" in q[0]["text"]


def _spy_manager(hub, monkeypatch):
    pushed: list[tuple[str, str, str]] = []
    monkeypatch.setattr(hub.manager, "agent_id", lambda: "mgr")
    monkeypatch.setattr(hub.manager, "_push", lambda kind, key, text, **kw: pushed.append((kind, key, text)))
    return pushed


async def test_stale_running_root_command_answer_moves_task_on(hub, monkeypatch):
    """Review P6: trả lời "Đã chạy xong" cho task gốc `running` (không blocked) phải làm task đi tiếp — trước đây không làm gì."""
    pushed = _spy_manager(hub, monkeypatch)
    t = hub.tasks.create({"title": "gốc", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done")
    reason = "Chạy tay giúp:\n```bash\nlaunchctl kickstart -k gui/501/io.x\n```"
    hub.tasks.update(t["id"], {"status": "running", "block_reason": reason})
    _age(hub, t["id"], 72)
    hub.dispatcher.stuck.scan()
    row = hub.tasks.row(t["id"])
    assert row["status"] == "blocked" and row["block_reason"] == reason  # chuyển sang blocked, giữ nguyên lý do
    assert not [p for p in pushed if p[0] in ("task_blocked", "task_stale")]  # đã có câu hỏi cho người — không làm phiền điều phối viên
    q = hub.questions.pending_for_task(t["id"])[0]
    hub.questions.answer(q["id"], keys=["1"], by="user", channel="web")
    assert hub.questions.get(q["id"])["resumed_at"]
    assert hub.tasks.row(t["id"])["status"] != "blocked"
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done")  # dispatcher nhận lại task và chạy xong
    assert t["id"] not in (hub.store.state_get(STALE_KEY) or {})


async def test_command_answer_refreshes_decomposed_root(hub, monkeypatch):
    """Task gốc đã tách việc, mọi task con xong nhưng gốc kẹt `running` vì lệnh người → trả lời xong thì gốc được gộp kết quả ngay."""
    _spy_manager(hub, monkeypatch)
    r = hub.tasks.create({"title": "gốc", "body": "x", "assignee": "w1"})
    c = hub.tasks.create({"title": "con", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(r["id"])["status"] == "done" and hub.tasks.row(c["id"])["status"] == "done")
    hub.tasks.update(c["id"], {"origin_task_id": r["id"]})
    hub.tasks.update(r["id"], {"kind": "root", "decomposed": 1, "status": "running", "result_summary": None,
                               "block_reason": "Bạn chạy tay:\n$ git -C ~/repo push origin main"})
    _age(hub, r["id"], 30)
    _age(hub, c["id"], 30)
    hub.dispatcher.stuck.scan()
    assert hub.tasks.row(r["id"])["status"] == "blocked"
    q = hub.questions.pending_for_task(r["id"])[0]
    hub.questions.answer(q["id"], keys=["1"], by="user", channel="cli")
    assert hub.tasks.row(r["id"])["status"] == "done"


async def test_command_question_cancel_tells_coordinator(hub, monkeypatch):
    pushed = _spy_manager(hub, monkeypatch)
    t = hub.tasks.create({"title": "x", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done")
    hub.tasks.set_status(t["id"], "blocked", reason="Cần chạy:\n$ launchctl kickstart -k gui/501/io.cfh")
    assert not [p for p in pushed if p[0] == "task_blocked"]
    q = hub.questions.pending_for_task(t["id"])[0]
    hub.questions.cancel(q["id"], reason="không chạy", by="user")
    hit = [p for p in pushed if p[0] == "task_blocked"]
    assert len(hit) == 1 and t["id"] in hit[0][2] and q["id"] in hit[0][2]


async def test_after_command_running_without_live_run_tells_coordinator(hub, monkeypatch):
    """Nhánh dự phòng: task không blocked, không run sống sau "Đã chạy xong" → điều phối viên nhận mục, không treo im lặng."""
    pushed = _spy_manager(hub, monkeypatch)
    t = hub.tasks.create({"title": "x", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(t["id"])["status"] == "done")
    hub.tasks.update(t["id"], {"status": "running"})
    hub.dispatcher.stuck.after_command(t["id"], "q_x")
    assert [p for p in pushed if p[0] == "task_owner_done" and t["id"] in p[2]]


# ------------------------------------------------------------------ danh sách cho chủ hub (CHỈ ĐỌC)
async def test_stuck_list_reasons_and_suggestions_readonly(hub):
    p = hub.tasks.create({"title": "cha", "body": "HOLD", "assignee": "w1"})
    c = hub.tasks.create({"title": "con", "body": "x", "assignee": "w1", "parents": [p["id"]]})
    await settle(lambda: hub.tasks.row(p["id"])["status"] == "running")
    await hub.tasks.archive(p["id"])
    b = hub.tasks.create({"title": "lệnh", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(b["id"])["status"] == "done")
    hub.tasks.set_status(b["id"], "blocked", reason="Bạn chạy tay:\n$ git push origin main")
    s = hub.tasks.create({"title": "đứng", "body": "x", "assignee": "w1"})
    await settle(lambda: hub.tasks.row(s["id"])["status"] == "done")
    hub.tasks.set_status(s["id"], "blocked", reason="chờ")
    _age(hub, s["id"], 50)
    before = {r[0]: r[1] for r in hub.store.conn.execute("SELECT id, status FROM tasks")}
    r = hub.dispatcher.stuck.stuck_list()
    after = {r_[0]: r_[1] for r_ in hub.store.conn.execute("SELECT id, status FROM tasks")}
    assert before == after  # chỉ đọc
    by = {t["id"]: t for t in r["tasks"]}
    assert DEP_GONE in by[c["id"]]["reasons"] and by[c["id"]]["gone_parents"] == [{"id": p["id"], "status": "archived"}]
    assert "needs_command" in by[b["id"]]["reasons"] and by[b["id"]]["commands"] == ["git push origin main"]
    assert by[b["id"]]["question_id"] and by[b["id"]]["suggest"][0].startswith("cfharness answer ")
    assert "stale" in by[s["id"]]["reasons"] and f"cfharness task unblock {s['id']}" in by[s["id"]]["suggest"]
    assert all(f"cfharness task archive {t['id']}" in t["suggest"] for t in r["tasks"])
    assert r["stale_after_h"] == 24 and r["tasks"][0]["id"] == s["id"]  # lâu nhất trước
    from cfharness.dispatch.cli import _stuck_text

    txt = _stuck_text(r)
    assert "KHÔNG tự huỷ" in txt and "git push origin main" in txt and "phụ thuộc đã mất" in txt
    assert "Không có task treo" in _stuck_text({"tasks": [], "stale_after_h": 24})


def test_task_stuck_rpc_is_human_only_offloaded_and_cli_forbidden_for_agents():
    from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI

    assert "task.stuck" in auth.HUMAN_ONLY and "task.stuck" in OFFLOAD_READS
    assert "stuck" in HUB_HUMAN_ONLY_CLI["task"]


async def test_task_stuck_rpc_via_daemon(hub_home):
    from m7_fake import close, make_daemon, rpc

    d = await make_daemon(hub_home)
    try:
        r = await rpc(d, "task.stuck", {"hours": 1})
        assert r["tasks"] == [] and r["stale_after_h"] == 1
        agent = auth.Caller(via="socket", pid=1, token_ok=False, run_id="r_x", agent_id="w1", evidence=["env:CFHARNESS_RUN_ID"])
        with pytest.raises(Exception, match="(?i)người|human|chỉ"):
            await rpc(d, "task.stuck", {}, as_caller=agent)
    finally:
        await close(d)
