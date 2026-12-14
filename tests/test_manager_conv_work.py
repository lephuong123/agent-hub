"""plan-reply-ux P5 (C2–C7) phía daemon + feed: `manager.conv_work`, `task.get_many`, `flow.snapshot`, tin báo gắn task (`mark_notify`,
`present.notify_meta`), khung SSE `work` của `manager_feed.Converter`, phần thuần của `web/flow.py` ("Vừa xong", task con).

Không gọi `claude`: Daemon in-process (FakeRuntime, không start) + dữ liệu chèn thẳng vào DB tạm."""

from __future__ import annotations

import time
from collections import OrderedDict
from datetime import datetime, timezone

import pytest

from cfharness import auth
from cfharness.daemon import OFFLOAD_READS, Daemon
from cfharness.errors import HubError
from cfharness.manager import conv_work as CW
from cfharness.runtime import FakeRuntime
from cfharness.web import flow as FL
from cfharness.web import manager_feed as F
from cfharness.web import present as P

from m7_fake import rpc
from test_web import ISOLATED

NOW = time.time()


def iso(sec_ago: float) -> str:
    return datetime.fromtimestamp(NOW - sec_ago, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def d(hub_home):
    dm = Daemon(hub_home, runtime=FakeRuntime(ISOLATED))
    for aid in ("boss", "dev", "qa"):
        dm.hub.agents.create({"id": aid, "name": aid, "role": "x", "model": "haiku"})
    yield dm
    dm.hub.store.close_readers()


def add_task(h, tid, *, status="running", conv=None, origin=None, assignee="dev", created=600, done_at=None, title=None, **kw):
    h.store._insert("tasks", {"id": tid, "title": title or f"Việc {tid}", "status": status, "assignee_agent_id": assignee,
                              "manager_conversation_id": conv, "origin_task_id": origin, "created_at": iso(created),
                              "updated_at": iso(created - 1), "started_at": iso(created - 2), "done_at": done_at, **kw})


def add_run(h, rid, *, agent="dev", status="running", task=None, kind="task", queued=500, ended=None, run_opts=None, prompt="làm việc"):
    h.store.insert_run({"id": rid, "agent_id": agent, "task_id": task, "kind": kind, "status": status, "prompt": prompt, "queued_at": iso(queued),
                        "started_at": iso(queued - 1), "ended_at": ended, "run_opts": run_opts})


# =========================================================================== manager.conv_work (C2)
def test_bucket_mapping_covers_task_and_run_states():
    assert [CW.bucket(s) for s in ("waiting_human", "asking", "running", "review", "with_manager")] == ["need", "need", "running", "running", "running"]
    assert [CW.bucket(s) for s in ("queued", "todo", "ready", "triage", "provider_busy")] == ["waiting"] * 5
    assert [CW.bucket(s) for s in ("done", "completed", "archived")] == ["done"] * 3
    assert [CW.bucket(s) for s in ("failed", "blocked", "cancelled", "crashed", "timed_out", "lạ", None)] == ["failed"] * 7
    c = CW.counts([{"bucket": "need"}, {"bucket": "done"}, {"bucket": "done"}, {"bucket": "x"}])
    assert c == {"need": 1, "running": 0, "waiting": 0, "done": 2, "failed": 0, "total": 4}


async def test_conv_work_tasks_parts_runs_and_windows(d):
    h = d.hub
    conv = h.manager._new_conv("web", "boss", "chat")["id"]
    other = h.manager._new_conv("web", "boss", "khác")["id"]
    add_task(h, "t_root", conv=conv, assignee=None, created=900)
    add_task(h, "t_s1", origin="t_root", status="done", created=800, done_at=iso(100))
    add_task(h, "t_s2", origin="t_root", status="running", assignee="qa", created=790)
    add_run(h, "r_s2", agent="qa", task="t_s2", queued=300)
    add_task(h, "t_old", conv=conv, status="done", created=4 * 86400, done_at=iso(2 * 86400))  # xong quá 24 h → không trả
    add_task(h, "t_fail", conv=conv, status="blocked", created=700)
    add_task(h, "t_other", conv=other, created=600)  # hội thoại khác → không lẫn
    add_task(h, "t_wait", conv=conv, status="running", created=650)
    add_run(h, "r_wait", task="t_wait", queued=200)
    h.approvals.conn.execute("INSERT INTO approval_requests (id, run_id, agent_id, tool_name, tool_input, action_fingerprint, status, opened_at) "
                             "VALUES ('ap_x', 'r_wait', 'dev', 'Bash', '{}', 'fp', 'waiting_human', ?)", (iso(10),))
    # run điều phối viên khởi chạy trong hội thoại + run @agent trực tiếp + run của chính điều phối viên (bỏ)
    add_run(h, "r_adhoc", kind="adhoc", status="completed", queued=400, ended=iso(350), task=None)
    h.store.state_set("manager_tracked", {"run_conv": {"r_adhoc": conv, "r_x": other}})
    add_run(h, "r_direct", kind="adhoc", status="running", queued=100, run_opts={"direct": {"conversation_id": conv}})
    add_run(h, "r_mgr", agent="boss", kind="manager", status="running", queued=50, run_opts={"manager_conversation": conv, "direct": {"conversation_id": conv}})

    res = await rpc(d, "manager.conv_work", {"conversation_id": conv})
    by = {it["id"]: it for it in res["items"]}
    assert set(by) == {"t_root", "t_fail", "t_wait", "r_adhoc", "r_direct"}
    assert [it["id"] for it in res["items"]] == ["r_direct", "r_adhoc", "t_wait", "t_fail", "t_root"]  # mới trước
    root = by["t_root"]
    assert root["parts"] == {"done": 1, "total": 2} and root["label"] == "Đang làm" and root["bucket"] == "running"
    assert by["t_wait"]["state"] == "waiting_human" and by["t_wait"]["bucket"] == "need" and by["t_wait"]["live"] is True  # approval đè lên run
    assert by["t_fail"]["bucket"] == "failed" and by["t_fail"]["label"] == "Bị chặn"
    a = by["r_adhoc"]
    assert a["kind"] == "run" and a["bucket"] == "done" and a["ended_at"] and a["duration_s"] == 49 and a["href"] == "/runs/r_adhoc"
    assert by["r_direct"]["live"] is True and by["r_direct"]["ended_at"] is None
    assert res["counts"] == {"need": 1, "running": 2, "waiting": 0, "done": 1, "failed": 1, "total": 5}
    assert len((await rpc(d, "manager.conv_work", {"conversation_id": conv, "limit": 2}))["items"]) == 2
    with pytest.raises(HubError):
        await rpc(d, "manager.conv_work", {"conversation_id": "mc_khongco"})


async def test_conv_work_over_get_many_cap_and_budget_wait(d):
    """followups F3: hội thoại có > GET_MANY_MAX task vẫn đủ mục (chia lô); run đã duyệt chờ ngân sách → "Chờ ngân sách", nhóm "đang chờ"."""
    h = d.hub
    conv = h.manager._new_conv("web", "boss", "chat")["id"]
    n = h.tasks.GET_MANY_MAX + 7
    for i in range(n):
        add_task(h, f"t_many{i:03d}", conv=conv, status="todo", created=900 - i)
    add_task(h, "t_bw", conv=conv, status="running", created=100)
    add_run(h, "r_bw", task="t_bw", status="waiting_human", queued=50)
    h.store.state_set(h.runs.BUDGET_WAIT_KEY, {"r_bw": {"since": iso(10), "reason": "budget_exceeded"}})
    res = await rpc(d, "manager.conv_work", {"conversation_id": conv, "limit": 100})
    by = {it["id"]: it for it in res["items"]}
    assert len(by) == n + 1 and all(f"t_many{i:03d}" in by for i in range(n))
    assert by["t_bw"]["state"] == "budget_wait" and by["t_bw"]["label"] == "Chờ ngân sách" and by["t_bw"]["bucket"] == "waiting"
    assert CW.bucket("budget_wait") == "waiting"


def test_conv_work_is_human_only_and_offloaded(d):
    assert "manager.conv_work" in auth.HUMAN_ONLY
    for m in ("manager.conv_work", "task.get_many", "flow.snapshot"):
        assert m in OFFLOAD_READS
        assert getattr(d.methods[m], "offloaded", False), m  # bọc chạy trên luồng đọc (không chặn event loop)


async def test_conv_work_rejected_for_agent_caller(d):
    conv = d.hub.manager._new_conv("web", "boss", "chat")["id"]
    with pytest.raises(HubError):
        await rpc(d, "manager.conv_work", {"conversation_id": conv}, as_caller=auth.Caller(via="socket", run_id="r_z", agent_id="dev"))


# =========================================================================== task.get_many (C7)
async def test_task_get_many_batches_runs_and_subtasks(d):
    h = d.hub
    add_task(h, "t_a", status="done", result_summary="x" * 500)
    add_task(h, "t_b")
    add_task(h, "t_c", origin="t_b", status="todo", assignee="qa")
    add_task(h, "t_gone", deleted_at=iso(1))
    add_run(h, "r_a1", task="t_a", status="completed", queued=300)
    add_run(h, "r_a2", task="t_a", status="failed", queued=200)
    got = await rpc(d, "task.get_many", {"ids": ["t_a", "t_b", "t_gone", "t_none", 5, "t_a"]})
    assert set(got) == {"t_a", "t_b"}
    a = got["t_a"]
    assert [r["id"] for r in a["runs"]] == ["r_a1", "r_a2"] and "task_id" not in a["runs"][0] and len(a["result_summary"]) <= 301
    assert got["t_b"]["subtasks"] == [{"id": "t_c", "title": "Việc t_c", "status": "todo", "assignee_agent_id": "qa", "role": None,
                                       "block_reason": None, "current_run_id": None}]
    assert await rpc(d, "task.get_many", {"ids": []}) == {}
    # mỗi task đúng như work_task cần: trạng thái theo run còn sống/thẻ việc
    w = FL.work_task(got["t_b"], {}, [])
    assert w["parts"] == {"done": 0, "total": 1} and w["subs"][0]["label"] == "Cần làm"


# =========================================================================== flow.snapshot (C7)
async def test_flow_snapshot_light_rows(d):
    h = d.hub
    add_run(h, "r_live", agent="dev", status="running", queued=100)
    add_run(h, "r_done", agent="qa", status="completed", queued=900, ended=iso(600))
    h.store.update_run("r_done", {"cost_usd": 0.25})
    snap = await rpc(d, "flow.snapshot")
    rows = {r["id"]: r for r in snap["agents"]}
    assert rows["dev"]["status"] == "working" and rows["dev"]["current_run_id"] == "r_live" and rows["dev"]["task"] == "làm việc"
    assert rows["dev"]["last_run_ended_at"] is None
    assert rows["qa"]["status"] == "idle" and rows["qa"]["last_run_id"] == "r_done" and rows["qa"]["last_run_status"] == "completed"
    assert rows["qa"]["last_run_ended_at"] == iso(600)
    assert set(rows["qa"]) == {"id", "name", "status", "current_run_id", "waiting_human", "task", "last_tool", "run_started_at", "last_run_id",
                               "last_run_status", "last_run_ended_at"}  # gọn: không token/chi phí/sandbox/trust
    assert snap["hub"]["running"] == 1 and snap["hub"]["queued"] == 0 and snap["approvals"] == []


# =========================================================================== "Vừa xong" + task con (C3, C5) — thuần
def test_recent_json_window_cap_and_excludes_busy():
    rows = [{"id": "boss", "status": "idle", "last_run_status": "completed", "last_run_ended_at": iso(10)},
            {"id": "busy", "status": "working", "last_run_status": "running", "last_run_ended_at": None},
            {"id": "old", "status": "idle", "last_run_status": "completed", "last_run_ended_at": iso(3 * 3600)},
            {"id": "f", "status": "idle", "last_run_status": "failed", "last_run_ended_at": iso(60), "last_run_id": "r_f"}]
    rows += [{"id": f"a{i}", "status": "idle", "last_run_status": "completed", "last_run_ended_at": iso(100 + i)} for i in range(10)]
    rc = FL.recent_json(rows, {}, "boss", now=NOW)
    assert len(rc) == FL.RECENT_MAX and rc[0]["id"] == "f" and rc[0]["label"] == "Lỗi" and rc[0]["run_id"] == "r_f"
    assert not {"boss", "busy", "old"} & {x["id"] for x in rc}


def test_sub_json_shows_agent_waiting_and_step():
    rows = [{"id": "qa", "status": "working", "current_run_id": "r_1", "last_tool": "Bash"}]
    s = FL.sub_json({"id": "t_s", "title": "Phần 2", "status": "running", "assignee_agent_id": "qa"}, {}, rows)
    assert (s["label"], s["step"], s["href"]) == ("Đang làm", "Đang dùng Bash", "/tasks/t_s")
    idx = P.need_index([{"agent_id": "qa", "run_id": "r_1", "status": "waiting_human"}], [])
    assert FL.sub_json({"id": "t_s", "status": "running", "assignee_agent_id": "qa"}, idx, rows)["label"] == "Chờ duyệt"


# =========================================================================== tin báo gắn task (C6)
async def test_notify_marks_flow_into_history_and_items(d):
    h = d.hub
    m = h.manager
    conv = m._new_conv("web", "boss", "chat")["id"]
    add_task(h, "t_rep", conv=conv, status="done")
    mid = m._add_msg(conv, "notify", "✅ Xong việc", None)
    m.mark_notify(mid, "done", "t_rep")
    mid2 = m._add_msg(conv, "notify", "tin lạ", None)
    m.mark_notify(mid2, "info", "../x")  # id không phải task → bỏ task_id
    hist = m.history(conv)
    assert hist[-2]["notify_kind"] == "done" and hist[-2]["task_id"] == "t_rep"
    assert hist[-1]["notify_kind"] == "info" and "task_id" not in hist[-1]
    it = F.item_json(P.mgr_message(hist[-2]))
    assert it["task_id"] == "t_rep" and it["notify_kind"] == "done" and "direct" not in it
    # present lọc theo danh sách trắng: id/loại lạ không bao giờ tới island
    bad = P.mgr_message({"role": "notify", "text": "x", "task_id": 't_1"><script>', "notify_kind": "Done<b>"})
    assert "task_id" not in bad and "notify_kind" not in bad
    assert "task_id" not in P.mgr_message({"role": "manager", "text": "x", "task_id": "t_1"})  # chỉ tin notify


async def test_auto_report_marks_notify_with_task(d):
    h = d.hub
    m = h.manager
    conv = m._new_conv("web", "boss", "chat")["id"]
    add_task(h, "t_done", conv=conv, status="done", result_summary="Đã làm:\n- xong")
    h.store.state_set("manager", {"agent_id": "boss"})
    assert m._report_task_done(h.tasks.row("t_done"))  # True, hoặc chính thẻ kết quả đã gửi (plan-reply-ux P2/P3)
    last = m.history(conv)[-1]
    assert last["role"] == "notify" and last["task_id"] == "t_done" and last["notify_kind"] in ("done", "need_human")


# =========================================================================== khung SSE `work` (C4)
def _ev(t, **kw):
    return {"type": t, "agent_id": kw.pop("agent_id", "dev"), "ts": "2026-12-13T01:02:03Z", "seq": 7, **kw}


def test_work_frames_only_for_known_ids_and_only_keywords():
    c = F.Converter(OrderedDict())
    c.mgr = "boss"
    assert c.convert(_ev("task.status", payload={"task_id": "t_1", "to": "running"})) == []  # chưa ghi nhận → không khung
    c.note_work(["t_1", "r_1", "bad id", "agent:x"], "mc_a")
    assert list(c.work) == ["t_1", "r_1"]
    out = c.convert(_ev("task.status", payload={"task_id": "t_1", "from": "running", "to": "done", "reason": "<b>chữ tự do</b>"}),
                    conv_ws={"mc_a": "_"})
    (msg, sc), = out
    assert msg == {"t": "work", "conv": "mc_a", "ws": "_", "id": "t_1", "state": "done", "label": "Xong", "tone": "muted",
                   "ended_at": "2026-12-13T01:02:03Z"}
    assert sc.conv == "mc_a" and "chữ tự do" not in str(msg)
    st = c.convert(_ev("run.started", run_id="r_1", payload={"prompt": "bí mật"}))
    assert st[0][0]["state"] == "running" and st[0][0]["ended_at"] is None and "bí mật" not in str(st)
    end = c.convert(_ev("run.failed", run_id="r_1", source="hub", payload={"outcome": "failed", "error": "stack"}))
    assert [m for m, _ in end if m["t"] == "work"][0]["label"] == "Lỗi" and "stack" not in str(end)
    assert c.convert(_ev("run.failed", run_id="r_1", source="adapter", payload={})) == []  # chỉ event kết thúc của hub
    wh = c.convert(_ev("run.waiting_human", run_id="r_1", source="hub", payload={}))
    assert wh[0][0]["state"] == "waiting_human" and wh[0][0]["ended_at"] is None
    assert c.convert(_ev("task.status", payload={"task_id": "t_1", "to": "Bad State"})) == []  # từ khoá lạ → bỏ


def test_act_item_registers_target_and_feed_keeps_map_across_epoch():
    feed = F.Feed(lambda m, p: None, lambda p: None)  # type: ignore[arg-type,return-value]
    feed.conv.mgr = "boss"
    ev = _ev("manager.action", agent_id="boss", run_id="r_m",
             payload={"tool": "task_create", "target": "task:t_new", "summary": "giao", "conversation_id": "mc_b", "ok": True})
    feed.conv.convert(ev, F.Scope(conv="mc_b"))
    assert feed.work_ids.get("t_new") == ("mc_b",)
    feed.conv = F.Converter(feed.work_ids)  # đổi epoch: Converter mới vẫn thấy bản đồ id → hội thoại
    assert feed.conv.convert(_ev("task.status", payload={"task_id": "t_new", "to": "running"}))[0][0]["id"] == "t_new"
    for i in range(F.WORK_IDS_MAX + 5):
        feed.conv.note_work([f"t_{i}"], "mc_b")
    assert len(feed.work_ids) == F.WORK_IDS_MAX


def test_work_frames_one_per_conversation_and_budget_wait():
    """followups F3: một task hiện ở hai hội thoại → khung `work` tới cả hai; run chờ ngân sách sau duyệt → khung `budget_wait`."""
    c = F.Converter(OrderedDict())
    c.mgr = "boss"
    c.note_work(["t_1"], "mc_a")
    c.note_work(["t_1", "r_9"], "mc_b")
    c.note_work(["t_1"], "mc_a")  # ghi lại → không lặp, mc_a mới nhất
    assert c.work["t_1"] == ("mc_b", "mc_a")
    out = c.convert(_ev("task.status", payload={"task_id": "t_1", "to": "running"}), conv_ws={"mc_a": "_", "mc_b": "w_1"})
    assert sorted((m["conv"], m["ws"], sc.conv) for m, sc in out) == [("mc_a", "_", "mc_a"), ("mc_b", "w_1", "mc_b")]
    for i in range(F.WORK_CONVS_MAX + 3):
        c.note_work(["t_1"], f"mc_x{i}")
    assert len(c.work["t_1"]) == F.WORK_CONVS_MAX and c.work["t_1"][-1] == f"mc_x{F.WORK_CONVS_MAX + 2}"
    (msg, _), = c.convert(_ev("run.resume_deferred", run_id="r_9", source="hub", payload={"reason": "budget", "scope": "agent"}))
    assert msg["id"] == "r_9" and msg["state"] == "budget_wait" and msg["label"] == "Chờ ngân sách" and msg["ended_at"] is None


def test_work_frame_documented_in_island_contract():
    from pathlib import Path

    doc = (Path(__file__).resolve().parents[1] / "docs" / "dev-notes" / "dieu-phoi-island.md").read_text(encoding="utf-8")
    assert "| `work` | hội thoại" in doc and "CHỈ id + từ khoá" in doc


def test_conv_id_whitelist():
    assert FL.conv_id("mc_abc123") == "mc_abc123"
    assert FL.conv_id("../x") is None and FL.conv_id("mc_<x>") is None and FL.conv_id(None) is None


def test_task_item_and_run_item_durations():
    t = {"id": "t_1", "title": "A", "status": "done", "done_at": iso(0), "started_at": iso(300), "runs": [], "subtasks": []}
    it = CW.task_item(t, {}, NOW)
    assert it["duration_s"] == 300 and it["bucket"] == "done" and it["parts"] is None
    r = CW.run_item({"id": "r_1", "status": "running", "started_at": iso(120), "prompt": "x"}, {}, NOW)
    assert r["duration_s"] == 120 and r["ended_at"] is None and r["live"] is True
