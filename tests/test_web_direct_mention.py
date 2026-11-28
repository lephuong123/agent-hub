"""Web của lệnh trực tiếp `@agent` / `@team` (docs/dev-notes/plan-mention-direct.md PR2, hợp đồng §8b).

Daemon IN-PROCESS + stub `manager.*` (`web/manager_stub.py`, bản rút gọn của hợp đồng: `manager.mentions`, `direct`, Conflict có
`data.candidates`) — PR1 (lõi daemon) làm song song. Không gọi `claude`.
"""

from __future__ import annotations

import pytest

from cfharness.web import app as _app  # noqa: F401  (nạp app trước web.manager — tránh vòng import)
from cfharness.web import manager_feed as F
from cfharness.web import manager_stub
from cfharness.web import present as P
from cfharness.web.manager import direct_candidates, direct_json
from cfharness.rpc import RpcError
from cfharness.errors import CONFLICT

from test_web import ISOLATED, _start, _stop, until  # noqa: F401
from test_web_manager import XSS, designate, snap
from cfharness.runtime import FakeRuntime


@pytest.fixture
async def denv(hub_home):
    e = await _start(hub_home, FakeRuntime(ISOLATED))
    e.stub = manager_stub.install(e.d, force=True)
    e.hub.agents.create({"id": "boss", "name": "Điều phối", "model": "haiku", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    e.hub.agents.create({"id": "nghien-cuu", "name": "Nghiên cứu " + XSS, "model": "haiku", "description": XSS + "\ndòng hai\x1b[31m"})
    e.hub.agents.create({"id": "nghi-ngoi", "name": "Nghỉ", "model": "haiku"})
    e.hub.agents.set_paused("nghi-ngoi", True)
    e.hub.teams.create({"id": "web-dev", "name": "Web dev"})
    yield e
    await _stop(e)


async def test_mentions_endpoint_auth_shape_and_manager_excluded(denv):
    e = denv
    r = await e.client.get("/api/manager/mentions?q=")
    assert r.status_code == 401  # GuardMiddleware.API: 401 (không chuyển hướng /login) — island tải lại trang
    await e.login()
    await designate(e)
    r = await e.client.get("/api/manager/mentions?q=&limit=8")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    j = r.json()
    assert j["supported"] is True
    ids = [a["id"] for a in j["agents"]]
    assert "boss" not in ids and "nghien-cuu" in ids  # điều phối viên không có trong danh sách
    a = next(a for a in j["agents"] if a["id"] == "nghien-cuu")
    assert a["insert"] == "@nghien-cuu " and a["kind"] == "agent" and a["disabled"] is False
    assert "\n" not in a["desc"] and "\x1b" not in a["desc"] and len(a["desc"]) <= 60  # một dòng, bỏ ký tự điều khiển, cắt ngắn
    assert a["name"].startswith("Nghiên cứu <script>")  # chữ THÔ (JSON) — island gán textContent, không bao giờ innerHTML
    off = next(a for a in j["agents"] if a["id"] == "nghi-ngoi")
    assert off["disabled"] is True and off["reason"] and off["state"] == "paused"
    [t] = j["teams"]
    assert t == {"kind": "team", "id": "web-dev", "name": "Web dev", "desc": "", "state": "ok", "disabled": False, "reason": None,
                 "insert": "@team:web-dev ", "members": 0}
    j = (await e.client.get("/api/manager/mentions?q=nghien&limit=99")).json()
    assert [a["id"] for a in j["agents"]] == ["nghien-cuu"] and j["teams"] == []


async def test_mentions_old_daemon_returns_empty_lists(denv):
    e = denv
    await e.login()
    e.d.methods.pop("manager.mentions")  # daemon cũ (trước PR1) → METHOD_NOT_FOUND
    r = await e.client.get("/api/manager/mentions?q=x")
    assert r.status_code == 200 and r.json() == {"agents": [], "teams": [], "supported": False}


def test_mention_json_rebuilds_insert_and_drops_bad_rows():
    assert F.mention_json({"id": "../x"}, "agent") is None and F.mention_json("x", "team") is None
    a = F.mention_json({"id": "ab", "insert": "@evil ", "state": "weird", "running": "3", "desc": "x" * 200}, "agent")
    assert a["insert"] == "@ab " and a["state"] == "idle" and a["running"] == 3 and len(a["desc"]) == 60
    assert F.mention_json({"id": "ab", "insert": "@agent:ab "}, "agent")["insert"] == "@agent:ab "
    t = F.mention_json({"id": "t1", "insert": "@t1 ", "state": "estop", "disabled": True, "reason": "ESTOP\nteam"}, "team")
    assert t["insert"] == "@team:t1 " and t["state"] == "estop" and t["disabled"] and "\n" not in t["reason"]


async def test_direct_send_forwards_direct_new_and_renders_direct_items(denv):
    e = denv
    await e.login()
    await designate(e)
    r = await e.post("/manager/send", {"text": "@nghien-cuu tóm tắt 3 PR " + XSS, "direct_new": "1"}, headers={"X-Ahub-Fetch": "1"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert e.stub.last_chat.get("direct_new") is True
    d = j["direct"]
    assert d["kind"] == "agent" and d["target"] == "nghien-cuu" and d["run_id"] and d["mode"] == "new"
    assert j["run_id"] is None  # không có lượt điều phối viên → island không mở khung "đang trả lời"
    assert not e.hub.store.list_runs(agent_id="boss") and e.hub.store.list_runs(agent_id="nghien-cuu")
    # không có "Phiên mới" → không gửi direct_new
    r = await e.post("/manager/send", {"text": "@nghien-cuu tiếp", "c": j["conversation_id"]}, headers={"X-Ahub-Fetch": "1"})
    assert r.status_code == 200 and "direct_new" not in e.stub.last_chat
    s = await snap(e, "?c=" + j["conversation_id"])
    users = [it for it in s["items"] if it["kind"] == "user"]
    assert users[0]["text"].startswith("@nghien-cuu tóm tắt") and "html" not in users[0]  # tin người: chữ thô (chip vẽ ở client)
    notes = [it for it in s["items"] if it["kind"] == "manager" and it.get("direct")]
    assert notes and notes[0]["direct"] == {"notify_kind": "direct_started", "agent_id": "nghien-cuu", "run_id": d["run_id"]}
    assert notes[0]["notify"] is True and "<script" not in notes[0]["html"]


async def test_direct_conflict_returns_candidates_text_only(denv):
    e = denv
    await e.login()
    await designate(e)
    r = await e.post("/manager/send", {"text": "@nghien làm gì đó"}, headers={"X-Ahub-Fetch": "1"})
    assert r.status_code == 409
    j = r.json()
    assert "nghien" in j["error"] and {"kind": "agent", "id": "nghien-cuu", "insert": "@nghien-cuu "} in j["candidates"]
    assert not e.hub.store.list_runs(agent_id="nghien-cuu") and not e.hub.store.list_runs(agent_id="boss")
    # không có JS: flash chữ kèm gợi ý
    r = await e.post("/manager/send", {"text": "@nghien làm gì đó"})
    assert r.status_code == 303


def test_direct_candidates_and_direct_json_sanitize():
    e = RpcError(CONFLICT, "x", {"candidates": [{"kind": "team", "id": "web", "insert": "<b>"}, {"id": "A B"}, {"kind": "?", "id": "ok"}]})
    assert direct_candidates(e) == [{"kind": "team", "id": "web", "insert": "@team:web "}, {"kind": "agent", "id": "ok", "insert": "@ok "}]
    assert direct_candidates(RpcError(-32001, "x", {"candidates": [{"id": "ok"}]})) == []  # chỉ Conflict
    assert direct_json({"target": "../x"}) is None
    assert direct_json({"kind": "team", "target": "web", "run_id": "r 1", "task_id": "t_1", "mode": "boom"}) == \
        {"kind": "team", "target": "web", "run_id": None, "task_id": "t_1", "mode": "new"}


def test_direct_meta_whitelists_kinds_and_ids():
    m = P.mgr_message({"role": "notify", "text": "x", "notify_kind": "direct_done", "run_id": "r_1", "agent_id": '"><img>', "task_id": "a(b)"})
    assert m["direct"] == {"notify_kind": "direct_done", "run_id": "r_1"}
    assert "direct" not in P.mgr_message({"role": "notify", "text": "x", "notify_kind": "other"})
    assert "direct" not in P.mgr_message({"role": "manager", "text": "x", "notify_kind": "direct_done"})  # chỉ tin hub (notify)


def test_converter_passes_direct_meta_on_msg_done():
    c = F.Converter()
    c.mgr = "boss"
    ev = {"type": "manager.reply", "agent_id": "boss", "run_id": "r_9", "seq": 3, "ts": "t",
          "payload": {"conversation_id": "mc_1", "run_id": "r_9", "text": "**xong**", "kind": "notify", "notify_kind": "direct_done",
                      "direct": True, "agent_id": "nghien-cuu", "message_id": 5}}
    [(m, _)] = c.convert(ev, F.Scope(conv="mc_1"), {})
    assert m["t"] == "msg.done" and m["item"]["direct"] == {"notify_kind": "direct_done", "agent_id": "nghien-cuu", "run_id": "r_9"}
    assert "<strong>xong</strong>" in m["item"]["html"]


def test_island_sources_use_text_for_mentions():
    from pathlib import Path

    src = (Path(F.__file__).parent / "static" / "coord")
    comp, views = (src / "composer.js").read_text(encoding="utf-8"), (src / "views.js").read_text(encoding="utf-8")
    # combobox ARIA + id cũ giữ cho voice.js
    for s in ('role="combobox"', 'role="listbox"', "aria-activedescendant", 'role="option"', 'id="mgr-text"', 'id="mgr-form"', 'name="voice"'):
        assert s in comp, s
    assert "/api/manager/mentions" in comp and "direct_new" in comp
    assert "innerHTML" not in comp and "dangerouslySetInnerHTML" not in comp
    assert views.count("dangerouslySetInnerHTML") == 1 and "DirectCard" in views and "MENTION" in views
