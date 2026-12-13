"""plan-reply-ux P4 (B2–B4): thẻ tài liệu `[[file:]]` trên web, thu gọn tin dài + "Xem đầy đủ" (`manager.message_get`), ghi chú nội dung dài
cho điều phối viên (web/Telegram/Slack), `chat.long_reply`. Phần Telegram/Slack 1 tin + tệp: `test_telegram_manager.py`, `test_slack*.py`.
Không gọi `claude`, không mạng."""

from __future__ import annotations

import pytest

from cfharness import auth, config as C
from cfharness.daemon import OFFLOAD_READS
from cfharness.manager import prompts, reports
from cfharness.runtime import FakeRuntime
from cfharness.studio.caps import METHOD_CAPS
from cfharness.studio.roles import Cap
from cfharness.web import manager_feed as F
from cfharness.web import manager_stub

from test_web import ISOLATED, _start, _stop  # noqa: F401
from test_web_manager import designate, snap

CID = "mc_0123456789"


# =========================================================================== B2: doc_cards / item_json (thuần)
def test_doc_cards_strips_marker_and_words_line():
    card = "✅ Xong — BRD v4\nCần bạn: duyệt.\n" + reports.attach_line("reports/20261212-151150-brd-v4.md", "từ " * 1950)
    text, docs = F.doc_cards(card, CID, "r_1")
    assert "[[file" not in text and "Báo cáo đầy đủ" not in text and "Cần bạn: duyệt." in text
    assert docs == [{"path": f"conv-{CID}/reports/20261212-151150-brd-v4.md", "name": "20261212-151150-brd-v4.md", "words": 1950}]


def test_doc_cards_coordinator_marker_without_words_and_run_fallback():
    text, docs = F.doc_cards("Kế hoạch ở tệp.\n[[file: reports/plan-x.md]]\n", None, "r_abc")
    assert text == "Kế hoạch ở tệp." and docs == [{"path": "reports/plan-x.md", "name": "plan-x.md", "words": None, "run": "r_abc"}]
    # không biết hội thoại lẫn run → không dựng link (dòng đánh dấu vẫn gỡ)
    text, docs = F.doc_cards("x\n[[file: a.md]]", None, None)
    assert text == "x" and docs == []


@pytest.mark.parametrize("bad", ["/etc/passwd", "~/x.md", "../conv-mc_ffff/reports/x.md", "a/../../b.md", "C:\\x.md", "a\\b.md",
                                 "c:/x.md", "a\x01b.md"])
def test_doc_cards_rejects_unsafe_paths(bad):
    text, docs = F.doc_cards(f"ok\n[[file: {bad}]]", CID, None)
    assert docs == [] and "[[file" not in text


def test_doc_cards_bad_conv_id_falls_back_to_run_and_caps_count():
    many = "\n".join(f"[[file: reports/r{i}.md]]" for i in range(9))
    _, docs = F.doc_cards("x\n" + many, "../evil", "r_1")
    assert len(docs) == F.DOCS_MAX and all(d.get("run") == "r_1" and d["path"].startswith("reports/") for d in docs)
    _, docs = F.doc_cards("x\n[[file: a.md]]", "mc_1; rm", "bad id with space")
    assert docs == []


def test_item_json_doc_card_and_xss_name_stays_data():
    it = {"kind": "manager", "id": 7, "text": "Xong.\n[[file: reports/<img src=x onerror=alert(1)>.md]]", "run_id": "r_1", "agent": "boss"}
    j = F.item_json(it, "boss", CID)
    assert j["docs"][0]["name"] == "<img src=x onerror=alert(1)>.md"  # dữ liệu thô — island chỉ đặt vào text node/thuộc tính
    assert "<img" not in j["html"] and "[[file" not in j["html"] and "[[file" not in j["text"]
    assert "full" not in j


def test_item_json_long_message_collapses_with_full_link():
    long = "Đoạn dài. " * 600  # > 4.000 ký tự
    j = F.item_json({"kind": "manager", "id": 42, "text": long}, "boss", CID)
    assert j["full"] == "/manager/message/42" and "docs" not in j
    short = F.item_json({"kind": "manager", "id": 43, "text": "ngắn"}, "boss", CID)
    assert "full" not in short
    sse = F.item_json({"kind": "manager", "_id": "e9", "text": long}, "boss", CID)  # chưa có id đã lưu → không có link toàn văn
    assert "full" not in sse


def test_item_json_plain_message_unchanged():
    j = F.item_json({"kind": "manager", "id": 1, "text": "Chào [[không phải dấu]]"}, "boss", CID)
    assert j["text"] == "Chào [[không phải dấu]]" and "docs" not in j


# =========================================================================== B2: RPC manager.message_get — quyền + luồng đọc
def test_message_get_is_human_only_offloaded_read():
    assert "manager.message_get" in auth.HUMAN_ONLY
    assert "manager.message_get" in OFFLOAD_READS
    assert METHOD_CAPS["manager.message_get"] == Cap.READ
    assert "manager.message_get" not in auth.all_mutating()
    assert "manager.message_get" not in auth.MANAGER_ALLOWED


@pytest.fixture
async def menv(hub_home):
    e = await _start(hub_home, FakeRuntime(ISOLATED))
    e.stub = manager_stub.install(e.d)
    e.hub.agents.create({"id": "boss", "name": "Điều phối", "model": "haiku", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    yield e
    await _stop(e)


async def _rpc(e, method, params):
    return await e.d._dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


async def test_message_get_rpc_and_web_panel(menv):
    e = menv
    await e.login()
    await designate(e)
    m = e.hub.manager
    conv = m._new_conv("web", "boss", "Thử")
    long = "## Báo cáo\n\n" + "Dòng chi tiết **đậm**. " * 400 + "\n\n<script>alert(1)</script>\n[x](javascript:alert(2))"
    mid = m._add_msg(conv["id"], "notify", long + "\n[[file: reports/plan.md]]", None)
    r = await _rpc(e, "manager.message_get", {"message_id": mid})
    assert r["result"]["text"].startswith("## Báo cáo") and r["result"]["conversation_id"] == conv["id"] and r["result"]["role"] == "notify"
    assert (await _rpc(e, "manager.message_get", {"message_id": 999999}))["error"]["code"] == -32004
    assert (await _rpc(e, "manager.message_get", {"message_id": "abc"}))["error"]["code"] == -32004
    assert "error" in await _rpc(e, "manager.message_get", {})

    # panel trượt: chỉ thân, có dấu hiệu files.js, chữ qua present.md (không script, không javascript:)
    p = await e.client.get(f"/manager/message/{mid}?panel=1")
    assert p.status_code == 200 and p.headers["cache-control"] == "no-store"
    body = p.text
    assert "fview-card" in body and "<h2>Báo cáo</h2>" in body and "<strong>đậm</strong>" in body
    assert "<script>alert(1)" not in body and "href=\"javascript:" not in body and "<html" not in body.lower()
    assert "[[file" not in body and "plan.md" in body and f"path=conv-{conv['id']}%2Freports%2Fplan.md" in body
    # trang riêng (tab mới / không JS) có khung trang
    full = await e.client.get(f"/manager/message/{mid}")
    assert full.status_code == 200 and "fview-card" in full.text and "<html" in full.text.lower()
    assert (await e.client.get("/manager/message/999999?panel=1")).status_code == 404
    assert (await e.client.get("/manager/message/abc")).status_code == 404  # không khớp `:int`

    # ảnh chụp island: tin dài → `full`, dòng đánh dấu → thẻ tài liệu
    s = await snap(e, f"?c={conv['id']}")
    it = next(x for x in s["items"] if x.get("id") == f"m{mid}")
    assert it["full"] == f"/manager/message/{mid}" and it["docs"][0]["path"] == f"conv-{conv['id']}/reports/plan.md"
    assert "[[file" not in it["html"]


async def test_message_panel_requires_login(menv):
    e = menv
    r = await e.client.get("/manager/message/1?panel=1")
    assert r.status_code in (303, 401)


async def test_doc_card_opens_report_via_file_view(menv):
    """Đường dẫn thẻ tài liệu mở được bằng /files/view?agent=<điều phối viên> (gốc `<home>/workspaces`) — tài liệu do `store_report` ghi."""
    from pathlib import Path

    e = menv
    await e.login()
    await designate(e)
    conv = e.hub.manager._new_conv("web", "boss", "Thử")
    cwd = Path(e.hub.store.get_agent("boss")["home_path"]) / "workspaces" / f"conv-{conv['id']}"
    cwd.mkdir(parents=True, exist_ok=True)
    rel = reports.store_report(cwd, "BRD v4", "# Nội dung\n\nchi tiết")
    _, docs = F.doc_cards("x\n" + reports.marker(rel), conv["id"], None)
    r = await e.client.get("/files/view", params={"agent": "boss", "path": docs[0]["path"], "panel": "1"})
    assert r.status_code == 200 and "fview-card" in r.text and "chi tiết" in r.text


# =========================================================================== B3: ghi chú nội dung dài cho điều phối viên
def test_long_content_note_on_web_telegram_slack():
    for ch in ("web", "telegram:111", "slack:D0BOSS"):
        p = prompts.chat_prompt(ch, "mc_1", "hi")
        assert "reports/" in p and "[[file: reports/" in p and "2-5 lines" in p, ch
    assert "document card" in prompts.chat_prompt("web", "mc_1", "hi")
    assert "Telegram document" in prompts.chat_prompt("telegram:111", "mc_1", "hi")
    assert "reports/" not in prompts.deliverables_note("cli") and prompts.deliverables_note("heartbeat") == ""


# =========================================================================== B4: cấu hình chat.long_reply
def test_long_reply_config_default_and_validation():
    assert C.DEFAULTS["chat"]["long_reply"] == "document"
    C.validate_setting("chat.long_reply", "split")
    C.validate_setting("chat", {"long_reply": "document"})
    for bad in ("pages", None, 4):
        with pytest.raises(ValueError):
            C.validate_setting("chat.long_reply", bad)
    with pytest.raises(ValueError):
        C.validate_setting("chat", "split")


# =========================================================================== B2: island (nguồn) — thẻ tài liệu + thu gọn, không HTML từ dữ liệu
def test_island_doc_card_and_collapse_source():
    from pathlib import Path

    v = (Path(__file__).resolve().parents[1] / "src" / "cfharness" / "web" / "static" / "coord" / "views.js").read_text(encoding="utf-8")
    assert "function DocCard" in v and "it.docs" in v and "fchip-view" in v and '"/files/raw?" + q + "&dl=1"' in v
    assert "encodeURIComponent(d.path)" in v and "encodeURIComponent(d.run)" in v  # tham số luôn mã hoá
    assert 'class="mm-more" href=${it.full} data-xpanel' in v and "mm-long" in v  # "Xem đầy đủ" → panel trượt (files.js)
    assert v.count("dangerouslySetInnerHTML") == 1 and "innerHTML" not in v.replace("dangerouslySetInnerHTML", "")
    css = (Path(__file__).resolve().parents[1] / "src" / "cfharness" / "web" / "static" / "app.css").read_text(encoding="utf-8")
    assert ".mm-doc {" in css and ".mm-md.mm-long > .md" in css


def test_sse_msg_done_carries_doc_cards_for_conversation():
    """Tin tới qua SSE (`manager.reply` → `msg.done`) cùng thẻ tài liệu với ảnh chụp (hội thoại lấy từ payload)."""
    cv = F.Converter()
    cv.mgr = "boss"
    ev = {"type": "manager.reply", "agent_id": "boss", "run_id": None, "seq": 5, "ts": "2026-12-13T10:00:00+00:00",
          "payload": {"conversation_id": CID, "kind": "notify", "message_id": 77,
                      "text": "✅ Xong\n" + reports.attach_line("reports/20261213-100000-x.md", "a b c")}}
    out = cv.convert(ev)
    msg = out[0][0]
    assert msg["t"] == "msg.done" and msg["item"]["id"] == "m77"
    assert msg["item"]["docs"] == [{"path": f"conv-{CID}/reports/20261213-100000-x.md", "name": "20261213-100000-x.md", "words": 3}]
    assert "[[file" not in msg["item"]["html"] and "Báo cáo đầy đủ" not in msg["item"]["text"]
