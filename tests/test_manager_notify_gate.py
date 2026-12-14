"""plan-reply-ux A4 — cổng mã của `notify_owner` (manager/notify_gate.py): năm luật, ở lớp tool (`ManagerOps.call`) và đường RPC
(`managerself.call`); A5 — trả lời cuối quá dài → đoạn đầu + tài liệu. Daemon in-process + ScriptedRuntime, không gọi claude."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest

from cfharness.errors import HubError
from cfharness.manager import notify_gate
from cfharness.manager.ops import ManagerOps
from m7_fake import close, make_daemon, manager_run, rpc, tool, wait_status


@pytest.fixture
async def d(hub_home):
    dm = await make_daemon(hub_home)
    yield dm
    await close(dm)


def _notifies(d):
    return [e.payload for e in d.hub.store.query_events(types=["manager.reply"]) if e.payload.get("kind") == "notify"]


def _rejections(d):
    rows = d.hub.store.conn.execute("SELECT data, outcome, error_code FROM audit_log WHERE kind='manager.notify_rejected' ORDER BY id").fetchall()
    return [(json.loads(r[0]), r[1], r[2]) for r in rows]


def _failed_action_cards(d):
    return [e.payload for e in d.hub.store.query_events(types=["manager.action"])
            if e.payload.get("tool") == "notify_owner" and not e.payload.get("ok")]


async def _setup(d):
    """Hội thoại web của người + agent w1 (tạm dừng: task không tự chạy) + task giao TỪ hội thoại đó → (res chat, task_id)."""
    d.hub.config.set("manager.event_debounce_s", 0)
    res = await manager_run(d, text="sửa login")
    d.hub.agents.create({"id": "w1", "name": "w1"})
    d.hub.agents.set_paused("w1", True)
    t = await tool(d, res["run_id"], "task_create", {"title": "Sửa login", "body": "làm", "assignee": "w1"})
    d.hub.runs.runtime().release()
    await wait_status(d, res["run_id"], ("completed",))
    return res, t["task_id"]


async def _tick(d):
    """Một lượt nhịp đang chạy (sự kiện: một task blocked khác) → run tick."""
    m = d.hub.manager
    m.pending.clear()
    m._pending_keys.clear()
    other = d.hub.tasks.create({"assignee": "w1", "title": "khác", "body": "y"}, created_by="human")
    d.hub.tasks.set_status(other["id"], "blocked", reason="cần người")
    tk = await m.maybe_tick()
    return await wait_status(d, tk["run_id"])


async def _rejected(d, run_id, args, code):
    with pytest.raises(HubError) as ei:
        await tool(d, run_id, "notify_owner", args)
    assert (ei.value.data or {}).get("reason") == "notify_rejected" and ei.value.data["code"] == code
    assert code in ei.value.message  # thông điệp cho điều phối viên nêu mã luật
    return ei.value


# ------------------------------------------------------------------ luật 1: lượt chat → trả lời cuối là tin
async def test_chat_turn_into_own_conversation_rejected_use_final_reply_tool_and_rpc(d):
    res = await manager_run(d)
    await _rejected(d, res["run_id"], {"text": "Đã giao việc, anh không cần làm gì", "kind": "info"}, "use_final_reply")
    # lớp tool trực tiếp (không qua daemon dispatch)
    ops = ManagerOps(d.hub.manager, d.hub.store.get_run(res["run_id"]))
    with pytest.raises(HubError) as ei:
        await ops.call("notify_owner", {"text": "xong", "kind": "need_human"})
    assert ei.value.data["code"] == "use_final_reply"  # need_human cũng không: trả lời cuối của lượt đã là tin
    assert not _notifies(d)
    rej = _rejections(d)
    assert [r[0]["reason"] for r in rej] == ["use_final_reply", "use_final_reply"]
    assert rej[0][1] != "denied" and rej[0][2] == "use_final_reply"  # không làm nổ cảnh báo an ninh denied_burst
    assert "text" not in rej[0][0]  # chỉ metadata, không chữ
    assert rej[0][0]["conversation_id"] == res["conversation_id"] and rej[0][0]["chars"] > 0
    assert not _failed_action_cards(d)  # lỗi tool cho điều phối viên, không vẽ thẻ "thất bại" cho người


# ------------------------------------------------------------------ luật 2: hub đã gửi thẻ → chỉ "Đính chính" ngắn
async def test_already_reported_only_short_correction_within_window(d):
    res, tid = await _setup(d)
    d.hub.tasks.set_status(tid, "done", reason="ok", result_summary="Đã sửa login.\n\n**Cần bạn**\n- Duyệt PR #12")
    cards = [p for p in _notifies(d) if p.get("auto_report")]
    assert len(cards) == 1
    run = await _tick(d)
    rid = run["id"]
    await _rejected(d, rid, {"text": "Việc sửa login đã xong, cần anh duyệt PR.", "task_id": tid, "kind": "done"}, "already_reported")
    await _rejected(d, rid, {"text": "Cần anh duyệt PR #12", "task_id": tid, "kind": "need_human"}, "already_reported")
    await _rejected(d, rid, {"text": "Đính chính: " + "chi tiết " * 60, "task_id": tid}, "already_reported")  # > 300 ký tự
    ok = await tool(d, rid, "notify_owner", {"text": "Đính chính: PR là #13, không phải #12.", "task_id": tid})
    assert ok["conversation_id"] == res["conversation_id"]
    assert [p["text"] for p in _notifies(d) if not p.get("auto_report")] == ["Đính chính: PR là #13, không phải #12."]
    # audit notify của điều phối viên mang task_id (luật 3 + đo cặp ✅→lỗi)
    data = json.loads(d.hub.store.conn.execute("SELECT data FROM audit_log WHERE kind='manager.notify' AND actor!='hub' ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert data["task_id"] == tid


async def test_already_reported_expires_after_dedup_window(d):
    _res, tid = await _setup(d)
    d.hub.tasks.set_status(tid, "done", reason="ok", result_summary="Đã sửa login.")
    run = await _tick(d)
    await _rejected(d, run["id"], {"text": "Login đã sửa xong.", "task_id": tid}, "already_reported")
    d.hub.config.set("manager.report.dedup_window_s", 0)
    out = await tool(d, run["id"], "notify_owner", {"text": "Login đã sửa xong và đã lên bản thử.", "task_id": tid})
    assert out["delivered_to"] == "web"
    assert not notify_gate.auto_reported_recently(d.hub.store.conn, tid, 0)
    assert notify_gate.auto_reported_recently(d.hub.store.conn, tid, 3600)


# ------------------------------------------------------------------ luật 3: ≤ 1 notify mỗi task trong một run
async def test_one_notify_per_task_per_run(d):
    d.hub.config.set("manager.auto_report_tasks", False)  # hub không tự gửi → điều phối viên phải báo
    res, tid = await _setup(d)
    d.hub.tasks.set_status(tid, "done", reason="ok", result_summary="Đã sửa login.")
    assert not [p for p in _notifies(d) if p.get("auto_report")]
    run = await _tick(d)
    first = await tool(d, run["id"], "notify_owner", {"text": "Login đã sửa xong.", "task_id": tid, "kind": "done"})
    assert first["conversation_id"] == res["conversation_id"]
    await _rejected(d, run["id"], {"text": "Thêm: đã chạy test.", "task_id": tid, "kind": "done"}, "one_per_task")
    await _rejected(d, run["id"], {"text": "Cần anh xem lại", "task_id": tid, "kind": "need_human"}, "one_per_task")
    assert len([p for p in _notifies(d) if p.get("run_id") == run["id"]]) == 1


# ------------------------------------------------------------------ luật 4: tiến độ không thành tin
async def test_progress_narration_rejected_finished_work_and_need_human_allowed(d):
    d.hub.config.set("manager.auto_report_tasks", False)
    res, tid = await _setup(d)
    run = await _tick(d)
    rid = run["id"]
    await _rejected(d, rid, {"text": "Tôi đã giao par-ba, anh không cần làm gì."}, "progress_not_a_message")
    await _rejected(d, rid, {"text": "Đang làm phần login.", "task_id": tid, "kind": "info"}, "progress_not_a_message")  # task chưa xong
    await _rejected(d, rid, {"text": "Đã xong!", "kind": "done"}, "progress_not_a_message")  # "done" nhưng không gắn việc đã kết thúc
    d.hub.agents.create({"id": "w2", "name": "w2"})
    live = d.hub.runs.submit("w2", "ping")
    assert live["status"] == "queued"  # chưa chạy (loop chưa tới lượt) = chưa kết thúc
    await _rejected(d, rid, {"text": "Run đang chạy", "run_id": live["id"]}, "progress_not_a_message")
    ok = await tool(d, rid, "notify_owner", {"text": "Connector hết đăng nhập — cần anh đăng nhập lại thu-muc-ai.", "kind": "need_human"})
    assert ok["conversation_id"]
    await wait_status(d, live["id"], ("completed",))
    # F2: run lạ đã kết thúc (không thuộc hội thoại/task đang báo) không mở đường cho tin
    await _rejected(d, rid, {"text": "Kiểm tra ping xong: ổn.", "run_id": live["id"]}, "progress_not_a_message")
    # run (không phải điều phối viên) điều phối viên giao TỪ hội thoại này, đã kết thúc → được báo kết quả
    d.hub.manager.remember_origin("run", live["id"], res["conversation_id"])
    assert (await tool(d, rid, "notify_owner", {"text": "Kiểm tra ping xong: ổn.", "run_id": live["id"]}))["conversation_id"]
    # chính run tick không tính là "run đã kết thúc"
    await _rejected(d, rid, {"text": "x", "run_id": rid}, "progress_not_a_message")
    reasons = [r[0]["reason"] for r in _rejections(d)]
    assert reasons.count("progress_not_a_message") == 6


# ------------------------------------------------------------------ luật 5: quá dài → đoạn đầu + tài liệu
async def test_long_notify_stored_as_document(d):
    d.hub.config.set("manager.auto_report_tasks", False)
    res, tid = await _setup(d)
    d.hub.tasks.set_status(tid, "done", reason="ok", result_summary="xong")
    run = await _tick(d)
    long = "Login đã sửa xong, cần anh duyệt PR #12.\n\n" + "\n".join(f"- bước {i}: chi tiết thay đổi ở mô-đun xác thực" for i in range(60))
    out = await tool(d, run["id"], "notify_owner", {"text": long, "task_id": tid, "kind": "done"})
    rel = out["stored_as_document"]
    assert rel.startswith("reports/") and rel.endswith(".md") and "document" in out["note"]
    sent = [p for p in _notifies(d) if p.get("run_id") == run["id"]][0]["text"]
    assert len(sent) <= 800 and sent.startswith("Login đã sửa xong, cần anh duyệt PR #12.") and f"[[file: {rel}]]" in sent
    m = d.hub.manager
    f = Path(m._conv_cwd(m.agent_id(), res["conversation_id"])) / rel
    assert stat.S_IMODE(os.lstat(f).st_mode) == 0o600 and "bước 59" in f.read_text(encoding="utf-8")
    hist = await rpc(d, "manager.history", {"conversation_id": res["conversation_id"]})
    assert hist[-1]["text"] == sent  # DB giữ tin ngắn, không phải toàn văn


async def test_notify_budget_zero_disables_document(d):
    d.hub.config.set("manager.auto_report_tasks", False)
    d.hub.config.set("manager.report.notify_max_chars", 0)
    _res, tid = await _setup(d)
    d.hub.tasks.set_status(tid, "done", reason="ok", result_summary="xong")
    run = await _tick(d)
    long = "x " * 1000
    out = await tool(d, run["id"], "notify_owner", {"text": long, "task_id": tid})
    assert "stored_as_document" not in out
    assert [p for p in _notifies(d) if p.get("run_id") == run["id"]][0]["text"] == long.strip()


# ------------------------------------------------------------------ A5: trả lời cuối quá dài
async def test_long_final_reply_becomes_lead_plus_document_web(d):
    d.script.hold_manager = False
    lead = "BRD v4 đã xong và đã tải lên thư mục chung."
    d.script.reply = lead + "\n\n```python\n" + "print('x')\n\n" * 200 + "```\n\n" + "Chi tiết. " * 300
    d.hub.agents.create({"id": "boss", "name": "boss", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    await rpc(d, "manager.set", {"agent_id": "boss"})
    r = await rpc(d, "manager.chat", {"channel": "web", "text": "BRD v4?"})
    await wait_status(d, r["run_id"], ("completed",))
    await asyncio.sleep(0.05)
    p = [e.payload for e in d.hub.store.query_events(types=["manager.reply"]) if e.payload.get("run_id") == r["run_id"]][0]
    assert p["text"].startswith(lead + "\n\n📄 Trả lời đầy đủ (") and "```" not in p["text"]
    rel = p["text"].rsplit("[[file: ", 1)[1].rstrip("]")
    m = d.hub.manager
    body = (Path(m._conv_cwd(m.agent_id(), r["conversation_id"])) / rel).read_text(encoding="utf-8")
    assert body.count("print('x')") == 200  # toàn văn, khối mã nguyên vẹn


async def test_short_reply_and_tick_untouched_and_chat_channel_limit(d):
    m = d.hub.manager
    d.hub.config.set("manager.report.reply_max_chars", 3000)
    d.hub.config.set("manager.report.reply_max_chars_chat", 2500)
    assert m.reply_limit("web") == 3000 and m.reply_limit("telegram:1") == 2500 and m.reply_limit("slack:D1") == 2500
    d.script.hold_manager = False
    d.script.reply = "Ngắn gọn."
    d.hub.agents.create({"id": "boss", "name": "boss", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    await rpc(d, "manager.set", {"agent_id": "boss"})
    r = await rpc(d, "manager.chat", {"channel": "telegram:9", "text": "hi"})
    await wait_status(d, r["run_id"], ("completed",))
    await asyncio.sleep(0.05)
    p = [e.payload for e in d.hub.store.query_events(types=["manager.reply"]) if e.payload.get("run_id") == r["run_id"]][0]
    assert p["text"] == "Ngắn gọn."
    # lượt nhịp: không đụng (chữ cuối của nhịp không gửi người)
    run = dict(d.hub.store.get_run(r["run_id"]))
    run.update(summary="y " * 3000, run_opts={**(run.get("run_opts") or {}), "manager_kind": "tick"})
    m._finish_run(run)
    p = [e.payload for e in d.hub.store.query_events(types=["manager.reply"]) if e.payload.get("run_id") == r["run_id"]][-1]
    assert p["kind"] == "tick" and "[[file:" not in p["text"]


async def test_long_reply_local_only_keeps_full_text_no_document(d):
    d.script.hold_manager = False
    d.script.reply = "z " * 3000
    d.hub.agents.create({"id": "boss", "name": "boss", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    await rpc(d, "manager.set", {"agent_id": "boss"})
    r = await rpc(d, "manager.chat", {"channel": "web", "text": "dài"})
    await wait_status(d, r["run_id"], ("completed",))
    m = d.hub.manager
    run = dict(d.hub.store.get_run(r["run_id"]))
    run["data_label"] = "local_only"
    m._finish_run(run)
    p = [e.payload for e in d.hub.store.query_events(types=["manager.reply"]) if e.payload.get("run_id") == r["run_id"]][-1]
    assert p["text"] == d.script.reply.strip() and "[[file:" not in p["text"]


# ------------------------------------------------------------------ hàm thuần
def test_is_correction():
    assert notify_gate.is_correction("Đính chính: PR là #13.")
    assert notify_gate.is_correction("**Đính chính:** sai số")
    assert notify_gate.is_correction("Correction: wrong PR")
    assert not notify_gate.is_correction("Xong rồi. Đính chính: …")
    assert not notify_gate.is_correction("Đính chính: " + "x" * 300)
    assert set(notify_gate.MESSAGES) == set(notify_gate.REASONS)


# ------------------------------------------------------------------ prompt (A4/A5): nói cùng điều cổng ép
def test_tick_prompt_posted_card_wording_budget_and_format_notes():
    from cfharness.manager import prompts

    ev = [{"kind": "task_done", "summary": "task t_1 'A' DONE — cfharness ALREADY POSTED this result card …", "conversation_id": "c1"}]
    p = prompts.tick_prompt(ev, dropped=0, reason="events", open_work=0, conv_channels={"c1": "telegram:42"})
    assert "the owner already has the result card shown with it" in p and "'Đính chính:'" in p and "at most 2 sentences" in p
    assert "only to add" not in p and "a correction" not in p  # kẽ hở cũ ("để bổ sung… một đính chính") đã gỡ
    assert prompts.NOTIFY_BUDGET_NOTE in p and "Never narrate progress" in p and "MUST call notify_owner" in p
    assert prompts.TELEGRAM_FORMAT_NOTE in p and prompts.SLACK_FORMAT_NOTE not in p
    p2 = prompts.tick_prompt(ev + [{"kind": "task_done", "summary": "x", "conversation_id": "c2"}], dropped=0, reason="events",
                             open_work=0, conv_channels={"c1": "telegram:42", "c2": "slack:C9"})
    assert p2.count(prompts.TELEGRAM_FORMAT_NOTE) == 1 and prompts.SLACK_FORMAT_NOTE in p2
    p3 = prompts.tick_prompt([], dropped=0, reason="periodic", open_work=1)
    assert "no headings or tables" in p3 and prompts.TELEGRAM_FORMAT_NOTE not in p3


def test_response_style_and_manager_template_rules():
    from cfharness import templates
    from cfharness.prompt import RESPONSE_STYLE

    assert "A notify is one short paragraph: outcome and what the owner must do." in RESPONSE_STYLE
    assert "close the final reply with a brief summary" in RESPONSE_STYLE
    soul = Path(templates.__file__).with_name("manager.yaml").read_text(encoding="utf-8")
    assert "one message per finished task, never narrate progress" in soul


def test_hub_self_notify_owner_schema_documents_gate():
    from cfharness.mcp_server import hub_self

    t = hub_self.MANAGER_TOOLS["notify_owner"]
    blob = json.dumps(t, ensure_ascii=False)
    assert "run_id" in blob and "Đính chính" in blob and "stored_as_document" in blob and "progress narration" in blob


# ------------------------------------------------------------------ F2 plan-reply-ux-followups: cứng hoá đường báo cáo
async def test_concurrent_notifies_for_one_task_send_only_one(d):
    """Hai notify cùng lúc cho một việc (cả hai đều dài → có `await` ghi tài liệu giữa kiểm và ghi): đúng MỘT tin, tin kia
    bị `one_per_task`, không để lại tài liệu mồ côi."""
    d.hub.config.set("manager.auto_report_tasks", False)
    res, tid = await _setup(d)
    d.hub.tasks.set_status(tid, "done", reason="ok", result_summary="xong")
    run = await _tick(d)
    long = "Login đã sửa xong.\n\n" + "\n".join(f"- bước {i}: chi tiết thay đổi ở mô-đun xác thực" for i in range(60))
    got = await asyncio.gather(*(tool(d, run["id"], "notify_owner", {"text": long, "task_id": tid, "kind": "done"}) for _ in range(2)),
                               return_exceptions=True)
    oks = [g for g in got if not isinstance(g, BaseException)]
    errs = [g for g in got if isinstance(g, HubError)]
    assert len(oks) == 1 and len(errs) == 1 and errs[0].data["code"] == "one_per_task"
    assert len([p for p in _notifies(d) if p.get("run_id") == run["id"]]) == 1
    m = d.hub.manager
    docs = list((Path(m._conv_cwd(m.agent_id(), res["conversation_id"])) / "reports").glob("*.md"))
    assert [f"reports/{p.name}" for p in docs] == [oks[0]["stored_as_document"]]


async def test_hub_card_posted_while_doc_is_written_rejects_notify(d, monkeypatch):
    """Hub gửi thẻ kết quả của việc trong lúc notify dài đang ghi tài liệu (thread) → kiểm lại sau `await` → `already_reported`,
    tài liệu vừa ghi bị gỡ."""
    res, tid = await _setup(d)
    d.hub.config.set("manager.auto_report_tasks", False)
    d.hub.tasks.set_status(tid, "done", reason="ok", result_summary="Đã sửa login.")
    run = await _tick(d)
    m = d.hub.manager
    real = m.long_to_doc

    def slow(*a, **kw):
        out = real(*a, **kw)
        d.hub.audit.record("manager.notify", m.agent_id(), None, {"text": "thẻ", "kind": "task_report", "task_id": tid},
                           actor="hub", channel="manager", summary="hub.task_report")  # thẻ hub "đến" giữa chừng
        return out

    monkeypatch.setattr(m, "long_to_doc", slow)
    long = "Login đã sửa xong.\n\n" + "chi tiết " * 300
    await _rejected(d, run["id"], {"text": long, "task_id": tid, "kind": "done"}, "already_reported")
    reports_dir = Path(m._conv_cwd(m.agent_id(), res["conversation_id"])) / "reports"
    assert reports_dir.is_dir() and not list(reports_dir.glob("*.md"))


async def test_long_to_doc_with_cwd_never_touches_db(d, tmp_path, monkeypatch):
    """Đường thread của notify dài: `cwd` tra sẵn (Store.read) → `long_to_doc` không đọc DB (kết nối ghi không dùng từ thread pool)."""
    m = d.hub.manager
    monkeypatch.setattr(m, "agent_id", lambda: (_ for _ in ()).throw(AssertionError("đọc DB từ thread")))
    cwd = tmp_path / "conv-x"
    short = m.long_to_doc("x", "Mở đầu.\n\n" + "chữ " * 400, limit=200, label="Chi tiết", title_default="Tin", cwd=str(cwd))
    assert short and short[1].startswith("reports/") and (cwd / short[1]).is_file()
    assert m.store_report("x", "t", "nội dung", data_label="local_only", cwd=str(cwd)) is None


async def test_task_card_error_falls_back_to_manager_report(d, monkeypatch):
    """Dựng thẻ kết quả lỗi → hub không gửi gì và không làm mất tin: sự kiện `task_done` cho nhịp mang tóm tắt (`reported=False`)."""
    res, tid = await _setup(d)
    m = d.hub.manager
    m.pending.clear()
    monkeypatch.setattr(m, "_task_card", lambda *a, **kw: (_ for _ in ()).throw(ValueError("hỏng")))
    d.hub.tasks.set_status(tid, "done", reason="ok", result_summary="Đã sửa login.")
    assert not [p for p in _notifies(d) if p.get("auto_report")]
    ev = [e for e in m.pending if e["kind"] == "task_done" and e.get("task_id") == tid]
    assert ev and ev[0]["reported"] is False and "Đã sửa login" in ev[0]["summary"]


def test_rejected_counts_respects_agent_and_conversation_filters(hub_home):
    from cfharness.hub import Hub

    hub = Hub(hub_home)
    try:
        for aid, conv, reason in (("boss", "mc_aaa1", "use_final_reply"), ("boss", "mc_bbb2", "one_per_task"),
                                  ("khac", "mc_aaa1", "already_reported")):
            hub.audit.record("manager.notify_rejected", aid, None, {"reason": reason, "conversation_id": conv},
                             actor=f"manager:{aid}", channel="manager")
        since = "2000-01-01T00:00:00Z"
        assert notify_gate.rejected_counts(hub.store.conn, since) == {"use_final_reply": 1, "one_per_task": 1, "already_reported": 1}
        assert notify_gate.rejected_counts(hub.store.conn, since, agent_id="boss") == {"use_final_reply": 1, "one_per_task": 1}
        assert notify_gate.rejected_counts(hub.store.conn, since, conversation_id="mc_aaa") == {"use_final_reply": 1, "already_reported": 1}
        assert notify_gate.rejected_counts(hub.store.conn, "2999-01-01T00:00:00Z") == {}
    finally:
        hub.store.close()
