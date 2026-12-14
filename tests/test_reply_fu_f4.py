"""F4 plan-reply-ux-followups: tài liệu báo cáo ở mọi bề mặt — thu gọn "Xem đầy đủ" chỉ cho tin người đọc (không khối mã duy nhất, ngưỡng
cấu hình `manager.report.collapse_chars`), thẻ "📄 tên — mở" trong chat 3D (`/office/chat` JSON + `/office/chat/doc`). Harness node của
DocCard: `tests/coord_doccard_check.mjs` (gọi từ test_coord_island.py). Không gọi `claude`, không mạng."""

from __future__ import annotations

from pathlib import Path

import pytest

from cfharness import config as C
from cfharness.manager import reports
from cfharness.runtime import FakeRuntime
from cfharness.web import manager_feed as F
from cfharness.web import manager_stub
from cfharness.web import office as O

from test_web import ISOLATED, _start, _stop, audit_rows  # noqa: F401
from test_web_manager import designate, snap

CID = "mc_0123456789"
LONG = "Đoạn dài. " * 600  # > 4.000 ký tự
STATIC = Path(__file__).resolve().parents[1] / "src" / "cfharness" / "web" / "static"


@pytest.fixture
async def menv(hub_home):
    e = await _start(hub_home, FakeRuntime(ISOLATED))
    e.stub = manager_stub.install(e.d)
    e.hub.agents.create({"id": "boss", "name": "Điều phối", "model": "haiku", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    yield e
    await _stop(e)


# =========================================================================== thu gọn: chỉ tin người đọc
def test_collapse_default_config():
    assert C.DEFAULTS["manager"]["report"]["collapse_chars"] == 4000 == F.LONG_CHARS
    assert F.collapse_limit(None) == F.LONG_CHARS and F.collapse_limit("12") == F.LONG_CHARS and F.collapse_limit(True) == F.LONG_CHARS
    assert F.collapse_limit(-1) == F.LONG_CHARS and F.collapse_limit(0) == 0 and F.collapse_limit(900) == 900


def test_collapsible_only_reader_messages():
    assert F.collapsible(LONG, {}, 4000)  # trả lời
    assert F.collapsible(LONG, {"notify": True}, 4000)  # tin báo
    assert not F.collapsible(LONG, {"tick": True}, 4000)  # nhịp định kỳ
    assert not F.collapsible(LONG, {"direct": {"notify_kind": "direct_done"}}, 4000)  # thẻ giao trực tiếp
    assert not F.collapsible(LONG, {}, 0)  # 0 = tắt
    assert not F.collapsible("ngắn", {}, 4000)
    assert F.collapsible("x" * 120, {}, 100)  # ngưỡng tuỳ chỉnh


@pytest.mark.parametrize("fence", ["```", "````", "~~~"])
def test_single_code_block_not_collapsed(fence):
    code = f"{fence}python\n" + "print('x')\n" * 600 + fence
    assert not F.collapsible(code, {}, 4000)
    assert not F.collapsible("\n  " + code + "\n\n", {}, 4000)  # khoảng trắng quanh khối


def test_code_block_with_prose_or_two_blocks_still_collapses():
    block = "```\n" + "x = 1\n" * 400 + "```"
    assert F.collapsible("Giải thích ở đây.\n\n" + block, {}, 2000)
    assert F.collapsible(block + "\n\nKết luận.", {}, 2000)
    assert F.collapsible(block + "\n" + block, {}, 2000)  # hai khối — không phải "một khối duy nhất"


def test_item_json_long_chars_param_and_converter():
    assert "full" not in F.item_json({"kind": "manager", "id": 5, "text": LONG, "tick": True}, "boss", CID)
    assert F.item_json({"kind": "manager", "id": 5, "text": "y" * 300}, "boss", CID, long_chars=200)["full"] == "/manager/message/5"
    assert "full" not in F.item_json({"kind": "manager", "id": 5, "text": LONG}, "boss", CID, long_chars=0)
    # SSE: ngưỡng của Converter (snapshot_json cập nhật từ cấu hình)
    cv = F.Converter()
    cv.mgr, cv.long_chars = "boss", 100
    ev = {"type": "manager.reply", "agent_id": "boss", "seq": 3, "ts": "2026-12-14T10:00:00+00:00",
          "payload": {"conversation_id": CID, "message_id": 9, "text": "z" * 150}}
    assert cv.convert(ev)[0][0]["item"]["full"] == "/manager/message/9"


def test_snapshot_json_sets_feed_threshold():
    feed = F.Feed(lambda *a, **k: None, lambda *a: None)
    ctx = {"m": {"available": True, "agent_id": "boss"}, "collapse_chars": 300, "conv": CID,
           "items": [{"kind": "manager", "id": 1, "text": "q" * 400}]}
    out = F.snapshot_json(ctx, None, feed)
    assert feed.conv.long_chars == 300 and out["items"][0]["full"] == "/manager/message/1"


async def test_collapse_threshold_from_config_end_to_end(menv):
    e = menv
    await e.login()
    await designate(e)
    m = e.hub.manager
    conv = m._new_conv("web", "boss", "Thử")
    mid = m._add_msg(conv["id"], "manager", "w" * 600, None)
    code_mid = m._add_msg(conv["id"], "manager", "```\n" + "a\n" * 400 + "```", None)
    s = await snap(e, f"?c={conv['id']}")
    assert "full" not in next(x for x in s["items"] if x.get("id") == f"m{mid}")  # 600 < 4.000 mặc định
    e.hub.config.set("manager.report.collapse_chars", 500)
    s = await snap(e, f"?c={conv['id']}")
    assert next(x for x in s["items"] if x.get("id") == f"m{mid}")["full"] == f"/manager/message/{mid}"
    assert "full" not in next(x for x in s["items"] if x.get("id") == f"m{code_mid}")


# =========================================================================== 3D: thẻ tài liệu trong chat (JSON, không HTML)
def test_chat_messages_doc_cards():
    card = "✅ Xong\n" + reports.attach_line("reports/20261214-100000-brd.md", "từ " * 12)
    tl = [{"kind": "manager", "text": card, "ts": "1", "run_id": "r1"}, {"kind": "user", "text": "[[file: a.md]]", "ts": "2"}]
    m = O.chat_messages(tl, CID)
    assert "[[file" not in m[0]["text"] and "Báo cáo đầy đủ" not in m[0]["text"] and m[0]["text"].startswith("✅ Xong")
    assert m[0]["docs"] == [{"name": "20261214-100000-brd.md", "words": 12, "path": f"conv-{CID}/reports/20261214-100000-brd.md"}]
    assert m[1]["text"] == "[[file: a.md]]" and "docs" not in m[1]  # chỉ tin điều phối viên
    # không biết hội thoại → theo run; tên độc hại là chữ một dòng
    m = O.chat_messages([{"kind": "manager", "text": "x\n[[file: reports/<b>x</b>‮.md]]", "run_id": "r_9"}])
    d = m[0]["docs"][0]
    assert d["run"] == "r_9" and d["path"] == "reports/<b>x</b>‮.md" and "‮" not in d["name"] and "html" not in m[0]


def test_chat_frames_reply_doc_cards():
    f = O.chat_frames(CID)
    out = f({"type": "manager.reply", "run_id": "r1", "payload": {"conversation_id": CID, "text": "Xong.\n[[file: reports/a.md]]"}})
    assert out == [{"t": "reply", "run": "r1", "conv": CID, "text": "Xong.", "notify": False,
                    "docs": [{"name": "a.md", "words": None, "path": f"conv-{CID}/reports/a.md"}]}]


async def test_office_chat_doc_reads_via_file_read(menv):
    e = menv
    assert (await e.client.get("/office/chat/doc?path=a.md")).status_code == 401  # API 3D: chưa đăng nhập → 401
    await e.login()
    assert (await e.client.get("/office/chat/doc?path=a.md")).status_code == 404  # chưa có điều phối viên
    await designate(e)
    conv = e.hub.manager._new_conv("web", "boss", "Thử")
    cwd = Path(e.hub.store.get_agent("boss")["home_path"]) / "workspaces" / f"conv-{conv['id']}"
    cwd.mkdir(parents=True, exist_ok=True)
    rel = reports.store_report(cwd, "BRD", "# Nội dung\n\n<script>alert(1)</script> chi tiết")
    mid = e.hub.manager._add_msg(conv["id"], "notify", "Xong\n" + reports.marker(rel), None)
    d = (await e.client.get(f"/office/chat?c={conv['id']}")).json()
    msg = next(x for x in d["messages"] if x["kind"] == "manager")
    assert "[[file" not in msg["text"] and msg["docs"][0]["path"] == f"conv-{conv['id']}/{rel}" and mid
    r = await e.client.get("/office/chat/doc", params={"path": msg["docs"][0]["path"], "agent": "ke-khac"})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store" and r.headers["content-type"].startswith("application/json")
    j = r.json()
    assert j["kind"] == "text" and "chi tiết" in j["text"] and j["truncated"] is False and j["name"].endswith(".md")
    assert audit_rows(e, "file.read")  # đọc tài liệu = RPC file.read có audit (kênh web)
    # ngoài gốc / tham số sai → lỗi JSON, không đọc
    assert (await e.client.get("/office/chat/doc", params={"path": "../../secrets/X"})).status_code in (400, 404)
    assert (await e.client.get("/office/chat/doc")).status_code == 400
    assert (await e.client.get("/office/chat/doc", params={"path": "a.md", "run": "bad id"})).status_code == 400


def test_office_chat_js_doc_view_uses_filltext_only():
    js = (STATIC / "office" / "chat.js").read_text(encoding="utf-8")
    assert "/office/chat/doc?path=" in js and "— mở" in js and "Quay lại" in js
    assert "innerHTML" not in js and "window.open" not in js and "location" not in js  # không HTML, không link sang 2D
