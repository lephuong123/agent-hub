"""Lệnh trực tiếp `@agent` / `@team` trong ô chat điều phối (manager/direct.py, docs/dev-notes/plan-mention-direct.md PR1).

Daemon in-process + ScriptedRuntime (m7_fake) — không gọi claude."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import pytest

from cfharness import auth
from cfharness.errors import BLOCKED, CONFLICT, NOT_FOUND, USER_ERROR, HubError
from cfharness.manager.direct import Mention, parse, unescape
from m7_fake import MgrScript, close, make_daemon, manager_run, rpc, wait_status


class HoldScript(MgrScript):
    def __call__(self, spec: Any) -> dict[str, Any]:
        out = super().__call__(spec)
        if "HOLD" in spec.prompt:
            out["hold"] = True
        return out


@pytest.fixture
async def d(hub_home):
    dm = await make_daemon(hub_home, HoldScript())
    yield dm
    await close(dm)


def _events(d, type_):
    return [e for e in d.hub.store.query_events(types=[type_])]


def _direct_replies(d, conv_id: str) -> list[dict[str, Any]]:
    return [e.payload for e in _events(d, "manager.reply") if e.payload.get("direct") and e.payload["conversation_id"] == conv_id]


async def _setup(d, *, hold_manager: bool = False) -> None:
    d.script.hold_manager = hold_manager
    d.hub.agents.create({"id": "boss", "name": "boss", "role": "hub boss", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    d.hub.agents.create({"id": "w1", "name": "Nghiên cứu", "description": "Tóm tắt tài liệu và PR"})
    await rpc(d, "manager.set", {"agent_id": "boss"})


async def _wait_reply(d, conv_id: str, kind: str, n: int = 1, timeout: float = 5.0) -> list[dict[str, Any]]:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        got = [p for p in _direct_replies(d, conv_id) if p["notify_kind"] == kind]
        if len(got) >= n:
            return got
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"không thấy {n} tin {kind}: {[p['notify_kind'] for p in _direct_replies(d, conv_id)]}")
        await asyncio.sleep(0.02)


# ------------------------------------------------------------------ parse (thuần)
@pytest.mark.parametrize("text, want", [
    ("@w1 tóm tắt PR", Mention(None, "w1", "tóm tắt PR")),
    ("  @W1   làm\nnhiều dòng", Mention(None, "w1", "làm\nnhiều dòng")),
    ("@agent:x việc", Mention("agent", "x", "việc")),
    ("@team:web-dev thêm nút", Mention("team", "web-dev", "thêm nút")),
    ("@w1", Mention(None, "w1", "")),
    ("hỏi @w1 xem", None),
    ("\\@w1 gửi nguyên văn", None),
    ("@gmail.com xin chào", None),
    ("@-x việc", None),
    ("email a@b.c", None),
])
def test_parse_table(text, want):
    assert parse(text) == want


def test_unescape():
    assert unescape("\\@w1 hi") == "@w1 hi" and unescape("  \\@x") == "  @x" and unescape("a \\@b") == "a \\@b"


# ------------------------------------------------------------------ agent: run + báo kết quả
async def test_agent_direct_run_and_notify_while_manager_busy(d):
    res = await manager_run(d, text="hello")  # run điều phối viên đang GIỮ (bận) — lệnh trực tiếp không phụ thuộc
    d.hub.agents.create({"id": "w1", "name": "w1"})
    cid = res["conversation_id"]
    out = await rpc(d, "manager.chat", {"channel": "web", "conversation_id": cid, "text": "@w1 tóm tắt 3 PR"})
    dr = out["direct"]
    assert out["conversation_id"] == cid and dr == {"kind": "agent", "target": "w1", "run_id": out["run_id"], "task_id": None, "mode": "new"}
    run = d.hub.store.get_run(out["run_id"])
    assert run["agent_id"] == "w1" and run["kind"] == "adhoc" and run["prompt"] == "tóm tắt 3 PR"
    assert run["run_opts"]["direct"] == {"conversation_id": cid, "channel": "web", "by": "user"}
    assert "manager_conversation" not in run["run_opts"] and run["run_opts"].get("hub_self") != "manager"
    await wait_status(d, out["run_id"], ("completed",))
    done = await _wait_reply(d, cid, "direct_done")
    assert done[0]["agent_id"] == "w1" and done[0]["run_id"] == out["run_id"] and "worker done" in done[0]["text"]
    assert [p["notify_kind"] for p in _direct_replies(d, cid)] == ["direct_started", "direct_done"]
    hist = await rpc(d, "manager.history", {"conversation_id": cid})
    assert [(h["role"], h["text"][:3]) for h in hist[-3:]] == [("user", "@w1"), ("notify", "▶ Đ"), ("notify", "✅ *")]
    assert done[0]["target_kind"] == "agent" and done[0]["target"] == "w1"
    ev = [e for e in _events(d, "manager.reply") if e.payload.get("notify_kind") == "direct_done"][0]
    assert ev.agent_id == "boss"  # envelope = điều phối viên, đích ở payload
    marked = [h for h in hist if h.get("direct")]
    assert [h["notify_kind"] for h in marked] == ["direct_started", "direct_done"] and marked[1]["target"] == "w1"
    assert marked[1]["target_kind"] == "agent" and marked[1]["run_id"] == out["run_id"]
    # _finish_run KHÔNG chạy cho run trực tiếp (không có tin role=manager cho run này)
    assert not [h for h in hist if h["role"] == "manager" and h["run_id"] == out["run_id"]]
    # nhịp điều phối viên không bị đánh thức
    assert not [p for p in d.hub.manager.pending if p.get("run_id") == out["run_id"]]
    rows = [r for r in d.hub.audit.query(limit=200) if r["kind"] == "manager.direct"]
    assert rows and rows[0]["data"]["target"] == "w1" and rows[0]["data"]["conversation_id"] == cid
    assert "tóm tắt" not in str(rows[0]["data"])  # audit chỉ metadata, không prompt


async def test_continue_steer_and_new_session(d):
    await _setup(d)
    o1 = await rpc(d, "manager.chat", {"channel": "web", "text": "@w1 việc một"})
    cid = o1["conversation_id"]
    r1 = await wait_status(d, o1["run_id"], ("completed",))
    o2 = await rpc(d, "manager.chat", {"channel": "web", "conversation_id": cid, "text": "@w1 việc hai"})
    assert o2["direct"]["mode"] == "continue"
    r2 = d.hub.store.get_run(o2["run_id"])
    assert r2["parent_run_id"] == r1["id"] and r2["session_id"] == r1["session_id"]
    assert r2["run_opts"]["direct"]["conversation_id"] == cid  # continue_run kế thừa run_opts.direct
    await wait_status(d, o2["run_id"], ("completed",))
    o3 = await rpc(d, "manager.chat", {"channel": "web", "conversation_id": cid, "text": "@w1 HOLD việc dài", "direct_new": True})
    assert o3["direct"]["mode"] == "new"
    r3 = await wait_status(d, o3["run_id"])
    assert r3["session_id"] != r1["session_id"] and not r3.get("parent_run_id")
    o4 = await rpc(d, "manager.chat", {"channel": "web", "conversation_id": cid, "text": "@w1 thêm ý này"})
    assert o4["direct"]["mode"] == "steer" and o4["run_id"] == o3["run_id"]
    steers = [e for e in _events(d, "user.message") if e.run_id == o3["run_id"] and e.payload.get("steer")]
    assert steers and "thêm ý này" in steers[-1].payload["text"]
    # hội thoại khác → phiên khác (không tiếp run của hội thoại này)
    o5 = await rpc(d, "manager.chat", {"channel": "web", "text": "@w1 việc ba"})
    assert o5["conversation_id"] != cid and o5["direct"]["mode"] == "new"
    d.hub.runs.runtime().release()


async def test_waiting_run_conflicts(d):
    await _setup(d)
    o1 = await rpc(d, "manager.chat", {"channel": "web", "text": "@w1 việc"})
    await wait_status(d, o1["run_id"], ("completed",))
    d.hub.store.conn.execute("UPDATE runs SET status='waiting_human' WHERE id=?", (o1["run_id"],))
    with pytest.raises(HubError) as ei:
        await rpc(d, "manager.chat", {"channel": "web", "conversation_id": o1["conversation_id"], "text": "@w1 tiếp"})
    assert ei.value.code == CONFLICT and "chờ duyệt" in ei.value.message


# ------------------------------------------------------------------ team: task + báo cáo
async def test_team_direct_creates_task_and_reports(d):
    await _setup(d)
    d.hub.agents.create({"id": "w2", "name": "w2"})
    d.hub.agents.set_paused("w2", True)  # dispatcher không tự chạy — test tự chốt task
    d.hub.teams.create({"id": "web", "name": "Web dev", "members": [{"agent_id": "w2", "role": "worker"}]})
    ws = await rpc(d, "workstream.create", {"title": "Epic CSV"})
    conv = d.hub.manager._new_conv("web", "boss", "x", workstream_id=ws["id"])
    out = await rpc(d, "manager.chat", {"channel": "web", "conversation_id": conv["id"], "text": "@team:web thêm nút xuất CSV\nchi tiết thêm"})
    dr = out["direct"]
    assert dr["kind"] == "team" and dr["target"] == "web" and dr["mode"] == "new" and dr["run_id"] is None and out["run_id"] is None
    t = d.hub.tasks.row(dr["task_id"])
    assert t["team_id"] == "web" and t["title"] == "thêm nút xuất CSV" and "chi tiết thêm" in t["body"]
    assert t["created_by"] == "user" and t["workstream_id"] == ws["id"] and t["manager_conversation_id"] == conv["id"]
    started = await _wait_reply(d, conv["id"], "direct_started")
    assert started[0]["team_id"] == "web" and started[0]["task_id"] == t["id"]
    m = d.hub.manager
    m.pending.clear()
    m._pending_keys.clear()
    d.hub.tasks.set_status(t["id"], "done", reason="ok", result_summary="Đã thêm nút.\n\n**Đã làm**\n- nút CSV")
    done = await _wait_reply(d, conv["id"], "direct_done")
    assert done[0]["task_id"] == t["id"] and done[0]["auto_report"] and done[0]["text"].startswith("✅ Đã xong — thêm nút xuất CSV")
    # P2 plan-reply-ux: "Đã làm" không vào thẻ — toàn văn nằm trong tài liệu reports/ gắn kèm (một dòng [[file: …]])
    from cfharness.chat.media import extract_file_markers

    _, files = extract_file_markers(done[0]["text"])
    assert len(files) == 1 and files[0].startswith("reports/") and "nút CSV" not in done[0]["text"]
    assert "nút CSV" in (Path(m._conv_cwd(m.agent_id(), conv["id"])) / files[0]).read_text(encoding="utf-8")
    assert done[0]["target_kind"] == "team" and done[0]["target"] == "web" and started[0]["target"] == "web"
    hist = await rpc(d, "manager.history", {"conversation_id": conv["id"]})
    assert [(h["notify_kind"], h["target"], h["task_id"]) for h in hist if h.get("direct")] == [("direct_started", "web", t["id"]),
                                                                                                ("direct_done", "web", t["id"])]
    assert not [p for p in m.pending if p.get("task_id") == t["id"]]  # không đánh thức nhịp


async def test_team_direct_blocked_by_estop_and_frozen(d):
    await _setup(d)
    d.hub.teams.create({"id": "web"})
    d.hub.store.state_set("migrated_to", {"at": "2026-11-28T00:00:00Z", "export_id": "x"})
    for text in ("@team:web việc", "@w1 việc"):
        with pytest.raises(HubError) as ei:
            await rpc(d, "manager.chat", {"channel": "web", "text": text})
        assert ei.value.code == BLOCKED
    d.hub.store.state_set("migrated_to", None)
    await d.hub.runs.set_estop(True, reason="test")
    for text in ("@team:web việc", "@w1 việc"):
        with pytest.raises(HubError) as ei:
            await rpc(d, "manager.chat", {"channel": "web", "text": text})
        assert ei.value.code == BLOCKED and "ESTOP" in ei.value.message
    assert not d.hub.manager.conversations("web")  # không để lại hội thoại rỗng
    assert not d.hub.tasks.list(team="web")


# ------------------------------------------------------------------ đích / cú pháp
async def test_resolution_rules(d):
    await _setup(d)
    d.hub.agents.create({"id": "dup", "name": "dup"})
    d.hub.teams.create({"id": "dup"})
    with pytest.raises(HubError) as ei:
        await rpc(d, "manager.chat", {"channel": "web", "text": "@nghien làm"})
    assert ei.value.code == CONFLICT and ei.value.data["candidates"][0] == {"kind": "agent", "id": "w1", "insert": "@w1 "}
    with pytest.raises(HubError) as ei:
        await rpc(d, "manager.chat", {"channel": "web", "text": "@dup làm"})
    assert ei.value.code == CONFLICT and {c["insert"] for c in ei.value.data["candidates"]} == {"@agent:dup ", "@team:dup "}
    o = await rpc(d, "manager.chat", {"channel": "web", "text": "@agent:dup làm"})
    assert o["direct"]["kind"] == "agent"
    with pytest.raises(HubError) as ei:
        await rpc(d, "manager.chat", {"channel": "web", "text": "@w1"})
    assert ei.value.code == USER_ERROR and "thiếu yêu cầu" in ei.value.message
    d.hub.agents.set_paused("w1", True)
    with pytest.raises(HubError) as ei:
        await rpc(d, "manager.chat", {"channel": "web", "text": "@w1 làm"})
    assert ei.value.code == BLOCKED
    d.hub.agents.create({"id": "old", "name": "old"})
    d.hub.agents.remove("old")
    with pytest.raises(HubError) as ei:
        await rpc(d, "manager.chat", {"channel": "web", "text": "@old làm"})
    assert ei.value.code == NOT_FOUND
    assert not [c for c in d.hub.manager.conversations("web") if c["messages"] == 0]
    # đích là điều phối viên → chat thường (bỏ token)
    o = await rpc(d, "manager.chat", {"channel": "web", "text": "@boss chào"})
    assert "direct" not in o and d.hub.store.get_run(o["run_id"])["kind"] == "manager"
    assert "chào" in d.hub.store.get_run(o["run_id"])["prompt"] and "@boss" not in d.hub.store.get_run(o["run_id"])["prompt"]


async def test_escape_voice_disabled_and_attachments(d):
    await _setup(d)
    o = await rpc(d, "manager.chat", {"channel": "web", "text": "\\@w1 gửi nguyên văn"})
    assert "direct" not in o and "@w1 gửi nguyên văn" in d.hub.store.get_run(o["run_id"])["prompt"]
    await wait_status(d, o["run_id"], ("completed",))
    o = await rpc(d, "manager.chat", {"channel": "web", "text": "@w1 nói", "voice": "conversation"})
    assert "direct" not in o and d.hub.store.get_run(o["run_id"])["kind"] == "manager"
    o = await rpc(d, "manager.chat", {"channel": "web", "text": "@w1 đọc chép", "voice": "dictation"})
    assert o["direct"]["target"] == "w1"
    d.hub.config.set("manager.direct.enabled", False)
    o = await rpc(d, "manager.chat", {"channel": "web", "text": "@w1 tắt"})
    assert "direct" not in o
    d.hub.config.set("manager.direct.enabled", True)
    n = len(d.hub.manager.conversations("web"))
    with pytest.raises(HubError, match="tệp đính kèm"):
        await rpc(d, "manager.chat", {"channel": "web", "text": "@w1 xem tệp",
                                      "files": [{"name": "a.txt", "data_b64": base64.b64encode(b"hello").decode()}]})
    assert len(d.hub.manager.conversations("web")) == n


# ------------------------------------------------------------------ điều phối viên biết (khối §4.4)
async def test_manager_note_once_in_next_chat_prompt(d):
    await _setup(d)
    o = await rpc(d, "manager.chat", {"channel": "web", "text": "hello"})
    cid = o["conversation_id"]
    await wait_status(d, o["run_id"], ("completed",))
    dr = await rpc(d, "manager.chat", {"channel": "web", "conversation_id": cid, "text": "@w1 tóm tắt PR"})
    await wait_status(d, dr["run_id"], ("completed",))
    await _wait_reply(d, cid, "direct_done")
    o2 = await rpc(d, "manager.chat", {"channel": "web", "conversation_id": cid, "text": "tiếp theo?"})
    p2 = d.hub.store.get_run(o2["run_id"])["prompt"]
    assert "[hub] Since your last turn" in p2 and "agent w1" in p2 and "worker done" in p2 and "<untrusted-data" in p2
    note = p2[p2.index("[hub] Since your last turn"):]
    assert len(note.split("\n\n(Your final message")[0]) <= 1500
    await wait_status(d, o2["run_id"], ("completed",))
    o3 = await rpc(d, "manager.chat", {"channel": "web", "conversation_id": cid, "text": "còn gì?"})
    assert "Since your last turn" not in d.hub.store.get_run(o3["run_id"])["prompt"]  # không lặp
    d.hub.config.set("manager.direct.note_to_manager", False)
    await wait_status(d, o3["run_id"], ("completed",))
    dr = await rpc(d, "manager.chat", {"channel": "web", "conversation_id": cid, "text": "@w1 việc nữa"})
    await wait_status(d, dr["run_id"], ("completed",))
    o4 = await rpc(d, "manager.chat", {"channel": "web", "conversation_id": cid, "text": "ok"})
    assert "Since your last turn" not in d.hub.store.get_run(o4["run_id"])["prompt"]


# ------------------------------------------------------------------ RPC manager.mentions
async def test_mentions_rpc(d):
    await _setup(d)
    d.hub.agents.create({"id": "zz", "name": "zz"})
    d.hub.agents.set_paused("zz", True)
    d.hub.teams.create({"id": "web-dev", "name": "Web dev", "members": [{"agent_id": "zz", "role": "worker"}]})
    out = await rpc(d, "manager.mentions", {"q": "nghien"})
    assert [a["id"] for a in out["agents"]] == ["w1"]
    a = out["agents"][0]
    assert a == {"kind": "agent", "id": "w1", "name": "Nghiên cứu", "desc": "Tóm tắt tài liệu và PR", "state": "idle", "running": 0,
                 "disabled": False, "reason": None, "insert": "@w1 "}
    allv = await rpc(d, "manager.mentions", {})
    assert "boss" not in [x["id"] for x in allv["agents"]]
    zz = [x for x in allv["agents"] if x["id"] == "zz"][0]
    assert zz["disabled"] and zz["state"] == "paused" and zz["reason"]
    assert allv["teams"] == [{"kind": "team", "id": "web-dev", "name": "Web dev", "desc": "", "members": 1, "state": "ok", "disabled": False,
                              "reason": None, "insert": "@team:web-dev "}]
    assert (await rpc(d, "manager.mentions", {"q": "@team:web", "limit": 1}))["teams"][0]["id"] == "web-dev"
    # chỉ người
    with pytest.raises(HubError) as ei:
        await rpc(d, "manager.mentions", {}, as_caller=auth.Caller(via="socket", run_id="r_w", agent_id="w1", evidence=["env_run_id"]))
    assert ei.value.code == BLOCKED
