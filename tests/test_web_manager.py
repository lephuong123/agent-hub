"""Trang "Điều phối" (M7 MGR-UI) — daemon IN-PROCESS + FakeRuntime, app Starlette qua ASGITransport (như tests/test_web.py).

Trang là island (`web/coord.py`) — nội dung kiểm qua ảnh chụp JSON `GET /api/manager/snapshot` (cùng dữ liệu island vẽ); trang cũ đã gỡ.

Daemon chưa có `manager.*` của MGR-CORE → cài stub cùng chữ ký (`cfharness.web.manager_stub`). Test cần điều khiển nội dung
trả lời (XSS) cài stub bắt buộc (`force=True`). Không gọi `claude`.
"""

from __future__ import annotations

import asyncio
import base64
import re

import pytest

from cfharness.events import make_event
from cfharness.web import manager_stub
from cfharness.web import present as P

from test_web import ISOLATED, _start, _stop, audit_rows, until  # noqa: F401  (dùng lại hạ tầng test web)
from cfharness.runtime import FakeRuntime


XSS = '<script>alert("x")</script><img src=x onerror=alert(1)>[bấm](javascript:alert(2)) <a href="http://evil">duyệt</a>'


@pytest.fixture
async def menv(hub_home):
    e = await _start(hub_home, FakeRuntime(ISOLATED))
    e.stub = manager_stub.install(e.d)  # None nếu daemon đã có manager.* thật
    e.hub.agents.create({"id": "boss", "name": "Điều phối", "model": "haiku", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})  # M7 MGR-8: manager chỉ đọc
    e.hub.agents.create({"id": "researcher", "name": "researcher", "model": "haiku"})
    yield e
    await _stop(e)


@pytest.fixture
async def stubbed(hub_home):
    e = await _start(hub_home, FakeRuntime(ISOLATED))
    e.stub = manager_stub.install(e.d, force=True)
    e.hub.agents.create({"id": "boss", "name": "Điều phối", "model": "haiku", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})  # M7 MGR-8: manager chỉ đọc
    yield e
    await _stop(e)


async def designate(e, agent: str = "boss") -> None:
    r = await e.post("/do/manager_set", {"agent_id": agent, "confirm": "yes", "next": "/manager"})
    assert r.status_code == 303, r.text
    resp = await e.d._dispatch({"jsonrpc": "2.0", "id": 1, "method": "manager.get", "params": {}})
    assert resp["result"]["agent_id"] == agent


async def mgr_rpc(e, method: str, params: dict | None = None):
    resp = await e.d._dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert "error" not in resp, resp
    return resp["result"]


async def send(e, text: str, conv: str | None = None) -> dict:
    data = {"text": text, **({"c": conv} if conv else {})}
    r = await e.post("/manager/send", data, headers={"X-Ahub-Fetch": "1"})
    assert r.status_code == 200, r.text
    return r.json()


async def snap(e, query: str = "") -> dict:
    """Ảnh chụp JSON của trang Điều phối (island vẽ từ đây)."""
    r = await e.client.get("/api/manager/snapshot" + query)
    assert r.status_code == 200, r.text
    return r.json()


# =========================================================================== menu + chưa có điều phối viên
async def test_menu_first_and_guidance_when_no_manager(menv):
    await menv.login()
    r = await menv.client.get("/manager")
    assert r.status_code == 200
    side = r.text.split('<aside class="side"', 1)[1]
    assert side.index('href="/manager?new=1"') < side.index('<nav class="nav"')  # chat-first: "Cuộc trò chuyện mới" trên cùng
    assert 'href="/"' not in re.search(r'<nav class="nav".*?</nav>', r.text, re.S).group(0)
    assert "Chưa có điều phối viên" in r.text and 'action="/do/manager_set"' in r.text
    assert "cfharness manager set" in r.text
    assert 'data-confirm=' in r.text.split('action="/do/manager_set"', 1)[1][:400]  # có hộp xác nhận
    # Hoạt động (Tổng quan cũ): khung nhỏ hướng dẫn chỉ định
    r = await menv.client.get("/activity")
    assert "Điều phối viên" in r.text and "Chỉ định ở trang Điều phối" in r.text


async def test_designate_needs_confirmation_session_key_and_is_human_only(menv):
    await menv.login()
    # không xác nhận → trang xác nhận phía server (nêu rõ quyền), chưa đổi gì
    r = await menv.post("/do/manager_set", {"agent_id": "boss", "next": "/manager"})
    assert r.status_code == 200 and "ĐIỀU PHỐI VIÊN" in r.text and "duyệt thao tác phá huỷ" in r.text
    assert (await mgr_rpc(menv, "manager.get"))["agent_id"] is None
    # cookie + CSRF nhưng thiếu khoá phiên ngoài cookie (WT-1) → 403
    r = await menv.client.post("/do/manager_set", data={"csrf": menv.csrf, "agent_id": "boss", "confirm": "yes"})
    assert r.status_code == 403
    assert (await mgr_rpc(menv, "manager.get"))["agent_id"] is None
    await designate(menv)
    r = await menv.client.get("/manager")
    assert 'id="coord"' in r.text and "Chưa có điều phối viên" not in r.text  # có điều phối viên → island
    assert (await snap(menv))["manager"]["agent_id"] == "boss"
    if menv.stub is None:  # MGR-CORE thật: manager.set HUMAN_ONLY + audit kênh web
        rows = audit_rows(menv, "manager.set")
        assert rows and rows[-1]["channel"] == "web" and rows[-1]["actor"] == "user"
    # huỷ chỉ định cũng cần xác nhận
    r = await menv.post("/do/manager_unset", {"current": "boss", "next": "/manager"})
    assert r.status_code == 200 and "Huỷ chỉ định" in r.text
    r = await menv.post("/do/manager_unset", {"current": "boss", "confirm": "yes", "next": "/manager"})
    assert r.status_code == 303 and (await mgr_rpc(menv, "manager.get"))["agent_id"] is None


# =========================================================================== chat
async def test_chat_send_reply_history_actions_and_links(menv):
    await menv.login()
    await designate(menv)
    j = await send(menv, "Tạo agent researcher để tóm tắt README rồi giao việc đó")
    conv, run = j["conversation_id"], j["run_id"]
    assert conv and run
    assert set(j) == {"conversation_id", "run_id", "steered"}  # JSON thuần — island tự vẽ tin người + khung "đang trả lời"
    # thẻ hành động của run này (MGR-CORE phát `manager.action` cho mọi thao tác ghi)
    menv.hub.publish(make_event("manager.action", "boss", {"tool": "agent_create", "target": "agent:researcher", "summary": "Đã tạo agent researcher",
                                                         "audit_id": 7}, run_id=run))
    menv.hub.publish(make_event("manager.action", "boss", {"tool": "task_create", "target": {"kind": "task", "id": "t_abc"},
                                                         "summary": "Đã giao task t_abc cho team docs"}, run_id=run))

    async def replied() -> bool:
        h = await mgr_rpc(menv, "manager.history", {"conversation_id": conv, "limit": 50})
        return any(P.mgr_message(m) and P.mgr_message(m)["kind"] == "manager" for m in h)

    for _ in range(200):
        if await replied():
            break
        await asyncio.sleep(0.05)
    assert await replied()
    assert (await menv.client.get(f"/manager?c={conv}")).status_code == 200
    s = await snap(menv, f"?c={conv}")
    items = s["items"]
    ui = next(i for i, it in enumerate(items) if it["kind"] == "user")
    assert "Tạo agent researcher để tóm tắt README" in items[ui]["text"]
    assert any(it["kind"] == "manager" for it in items)  # trả lời của điều phối viên
    ai = next(i for i, it in enumerate(items) if it["kind"] == "actions")
    acts = {a["summary"]: a for it in items if it["kind"] == "actions" for a in it["items"]}
    assert acts["Đã tạo agent researcher"]["target"]["href"] == "/agents/researcher"
    assert acts["Đã giao task t_abc cho team docs"]["target"]["href"] == "/tasks/t_abc"
    assert ui < ai  # theo thứ tự thời gian
    assert any(c["id"] == conv for c in s["conversations"])  # danh sách cuộc trò chuyện web
    assert {"last_tick", "next_tick"} <= set(s["manager"])
    # tin tiếp theo giữ conversation; "Cuộc trò chuyện mới" mở conversation khác
    j2 = await send(menv, "Còn gì đang kẹt không?", conv)
    assert j2["conversation_id"] == conv
    s = await snap(menv, "?new=1")
    assert s["conv"] is None and s["items"] == []
    j3 = await send(menv, "Việc khác")
    assert j3["conversation_id"] != conv
    # form thuần (không JS fetch) → 303 về trang cuộc trò chuyện
    r = await menv.post("/manager/send", {"text": "form thuần", "c": conv})
    assert r.status_code == 303 and r.headers["location"].startswith(f"/manager?c={conv}&run=")


async def test_send_guards_and_errors(menv):
    c = menv.client
    assert (await c.post("/manager/send", data={"text": "x"})).status_code == 401
    await menv.login()
    r = await c.post("/manager/send", data={"csrf": menv.csrf, "text": "x"})  # thiếu khoá phiên
    assert r.status_code == 403
    r = await menv.post("/manager/send", {"text": "x", "csrf": "sai"})
    assert r.status_code == 403
    # chưa có điều phối viên → lỗi rõ ràng (JSON), không tạo run
    r = await menv.post("/manager/send", {"text": "xin chào"}, headers={"X-Ahub-Fetch": "1"})
    assert r.status_code == 400 and r.json()["error"]
    assert not menv.hub.store.list_runs(agent_id="boss")
    r = await menv.post("/manager/send", {"text": "   "}, headers={"X-Ahub-Fetch": "1"})
    assert r.status_code == 400


# =========================================================================== đính kèm (nút 📎 / kéo–thả / dán ảnh)
PNG_1PX = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6300010000050001"
                        "0d0a2db40000000049454e44ae426082")


async def post_files(e, files: list[tuple[str, bytes, str]], text: str = "", conv: str | None = None):
    data = {"csrf": e.csrf, "k": e.key, "text": text, **({"c": conv} if conv else {})}
    return await e.client.post("/manager/send", data=data, files=[("attach", f) for f in files], headers={"X-Ahub-Fetch": "1"})


async def test_send_with_image_and_text_file_attachments(menv):
    await menv.login()
    await designate(menv)
    seen: list[dict] = []
    orig = menv.d.methods["manager.chat"]

    def spy(p):  # ghi lại tham số web gửi daemon; chỉ chuyển tiếp phần chữ (test không phụ thuộc cách daemon lưu tệp)
        seen.append(dict(p))
        return orig({**{k: v for k, v in p.items() if k not in ("images", "files")}, "text": p.get("text") or "(xem tệp đính kèm)"})

    menv.d.methods["manager.chat"] = spy
    md = "# Kế hoạch\nviệc 1".encode()
    r = await post_files(menv, [("chup man hinh.png", PNG_1PX, "image/png"), ("ghi chú.md", md, "text/markdown")], text="xem giúp tôi")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["conversation_id"] and j["run_id"]
    p = seen[-1]
    assert p["channel"] == "web" and p["text"] == "xem giúp tôi"
    assert [i["name"] for i in p["images"]] == ["chup man hinh.png"] and base64.b64decode(p["images"][0]["data_b64"]) == PNG_1PX
    assert [f["name"] for f in p["files"]] == ["ghi chú.md"] and base64.b64decode(p["files"][0]["data_b64"]) == md
    # chỉ ảnh, không chữ → vẫn gửi (daemon tự điền nội dung). Chờ lượt đầu xong: hội thoại đang bận thì daemon từ chối (Conflict)
    from cfharness.runs import TERMINAL_STATUSES
    assert await until(lambda: (menv.hub.store.get_run(j["run_id"]) or {}).get("status") in TERMINAL_STATUSES, 10)
    r = await post_files(menv, [("a.png", PNG_1PX, "image/png")], conv=j["conversation_id"])
    assert r.status_code == 200, r.text
    assert seen[-1]["text"] == "" and len(seen[-1]["images"]) == 1 and "files" not in seen[-1]


async def test_office_document_attachment_forwarded(menv):
    from test_doc_extract import XLSX

    await menv.login()
    await designate(menv)
    seen: list[dict] = []
    orig = menv.d.methods["manager.chat"]

    def spy(p):
        seen.append(dict(p))
        return orig({k: v for k, v in p.items() if k != "files"})

    menv.d.methods["manager.chat"] = spy
    r = await post_files(menv, [("Rà soát.xlsx", XLSX, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                                ("bao-cao.pdf", b"%PDF-1.7\n\x00\xff binary", "application/pdf")], text="File này")
    assert r.status_code == 200, r.text
    assert [f["name"] for f in seen[-1]["files"]] == ["Rà soát.xlsx", "bao-cao.pdf"]
    assert base64.b64decode(seen[-1]["files"][0]["data_b64"]) == XLSX


async def test_unsupported_or_oversized_attachment_rejected_before_daemon(menv):
    await menv.login()
    await designate(menv)
    r = await post_files(menv, [("cai-dat.exe", b"MZ\x90\x00\xff\xfe binary", "application/octet-stream")], text="đọc giúp")
    assert r.status_code == 400 and "chưa hỗ trợ" in r.json()["error"]
    # đuôi .xlsx nhưng nội dung không phải zip Office → từ chối (không tin đuôi)
    r = await post_files(menv, [("gia.xlsx", b"\x00\x01 not a zip", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")])
    assert r.status_code == 400 and "chưa hỗ trợ" in r.json()["error"]
    # đuôi .png nhưng nội dung không phải ảnh, cũng không phải UTF-8 → từ chối (phân loại theo nội dung, không theo tên)
    r = await post_files(menv, [("gia.png", b"\xff\x00\x01 nope", "image/png")])
    assert r.status_code == 400
    r = await post_files(menv, [(f"{i}.png", PNG_1PX, "image/png") for i in range(5)])
    assert r.status_code == 400 and "tối đa 4 ảnh" in r.json()["error"]
    assert not menv.hub.store.list_runs(agent_id="boss")  # không gửi gì khi có tệp hỏng


# =========================================================================== XSS — chữ điều phối viên = markdown đã cứng hoá (Q1), tin người = chữ thô
MD_EVIL = XSS + "\n\n**đậm** ![ảnh](http://x/a.png) [a](http://evil.example/p) [js](javascript:alert(4))\n\n```py\nprint('<b>')\n```"
ON_ATTR = re.compile(r"<[^>]+\son[a-z]+\s*=", re.I)


async def test_manager_content_is_hardened_markdown_user_text_plain(stubbed):
    """Q1 (2026-11-13): chữ điều phối viên = markdown qua present.md() đã cứng hoá; tin người vẫn là chữ thô. XSS vẫn bị vô hiệu."""
    e = stubbed
    await e.login()
    await designate(e)
    j = await send(e, XSS + " **không đậm**")  # tin của người chỉ là dữ liệu — không markdown
    conv, run = j["conversation_id"], j["run_id"]
    assert await until(lambda: run not in e.stub.run_conv)
    e.stub.convs[conv]["messages"].append({"role": "manager", "text": MD_EVIL, "ts": "2099-01-01T00:00:00+00:00", "run_id": run})
    e.hub.publish(make_event("manager.action", "boss", {"tool": "agent_create", "target": "javascript:alert(3)", "summary": XSS}, run_id=run))
    e.hub.publish(make_event("manager.action", "boss", {"tool": "agent_update", "target": "agent:../../logout", "summary": "x"}, run_id=run))
    for path in (f"/manager?c={conv}", "/activity"):
        t = (await e.client.get(path)).text
        # thẻ <a> THÔ của agent không lọt qua (URL trần trong chữ đã escape được linkify thành link cứng hoá class="ext" — hợp lệ)
        assert "<script>alert" not in t and "<img src=x" not in t and '<a href="http://evil">' not in t
        assert not re.search(r'href="\s*javascript:', t, re.I)
    r = await e.client.get(f"/manager?c={conv}")
    assert "script-src 'self'" in r.headers["content-security-policy"]
    s = await snap(e, f"?c={conv}")
    user = next(it for it in s["items"] if it["kind"] == "user")
    assert user["text"] == XSS + " **không đậm**" and "html" not in user  # tin người: chữ thô (island gán textContent)
    mgr = next(it for it in s["items"] if it["kind"] == "manager" and "đậm" in it["text"])
    h = mgr["html"]  # HTML DUY NHẤT trong ảnh chụp: present.md() đã cứng hoá
    assert "<img" not in h and not ON_ATTR.search(h) and "<script" not in h and not re.search(r'href="\s*javascript:', h, re.I)
    assert "&lt;script&gt;" in h and '<a href="http://evil">' not in h
    # markdown của điều phối viên: đậm, khối code có header + nút chép, ảnh → link chữ, link ngoài có rel + tên miền, javascript: không là link
    assert "<strong>đậm</strong>" in h and 'class="tx-code' in h and "tx-copy" in h
    assert re.search(r'<a [^>]*href="http://evil\.example/p"[^>]*rel="nofollow noopener noreferrer"', h) or \
        re.search(r'<a [^>]*rel="nofollow noopener noreferrer"[^>]*href="http://evil\.example/p"', h)
    assert 'class="ext-host"' in h and "evil.example" in h
    assert 'href="http://x/a.png"' in h  # ảnh chỉ còn là link chữ
    assert mgr["text"] == MD_EVIL  # chữ gốc cho Sao chép = markdown gốc
    acts = [a for it in s["items"] if it["kind"] == "actions" for a in it["items"]]
    assert acts and all(a["target"]["href"] is None for a in acts)  # javascript:/id không an toàn → không có link
    assert any(a["summary"] == XSS for a in acts)  # tóm tắt = chữ thô (island gán textContent)


@pytest.fixture
async def mheld(hub_home):
    """Điều phối viên THẬT (MGR-CORE) + runtime giữ run ở trạng thái running → thử nút Dừng."""
    rt = FakeRuntime(ISOLATED, line_delay_s=0.01, hold=True)
    e = await _start(hub_home, rt)
    e.stub = manager_stub.install(e.d)
    e.hub.agents.create({"id": "boss", "name": "Điều phối", "model": "haiku", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    e.hub.agents.create({"id": "other", "name": "other", "model": "haiku"})
    yield e
    rt.release()
    await _stop(e)


async def test_stop_button_route_guards_scope_and_audit(mheld):
    e = mheld
    await e.login()
    await designate(e)
    j = await send(e, "làm việc dài")
    conv, run = j["conversation_id"], j["run_id"]
    assert await until(lambda: (e.hub.store.get_run(run) or {}).get("status") == "running")
    assert ((await snap(e, f"?c={conv}"))["pending"] or {}).get("run") == run  # khung "đang trả lời" (nút Dừng) của lượt này
    calls: list[dict] = []
    orig = e.d.methods["run.stop"]

    def spy(p):
        calls.append(dict(p))
        return orig(p)

    e.d.methods["run.stop"] = spy
    # chưa đăng nhập → 401; thiếu khoá phiên / CSRF sai → 403; không gọi run.stop
    c = e.client
    assert (await c.post("/manager/stop", data={"csrf": e.csrf, "run": run, "c": conv})).status_code == 403
    assert (await e.post("/manager/stop", {"run": run, "c": conv, "csrf": "sai"})).status_code == 403
    # run của agent khác → 403, không dừng
    other = e.hub.runs.submit("other", "việc khác")
    r = await e.post("/manager/stop", {"run": other["id"], "c": conv}, headers={"X-Ahub-Fetch": "1"})
    assert r.status_code == 403 and r.json()["error"]
    assert not calls
    # đúng lượt của điều phối viên → run.stop, audit kênh web, run bị huỷ
    r = await e.post("/manager/stop", {"run": run, "c": conv}, headers={"X-Ahub-Fetch": "1"})
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert calls and calls[-1]["id"] == run
    final = await e.hub.runs.wait(run, 20)
    assert final["status"] == "cancelled"
    rows = audit_rows(e, "run.stop")
    assert rows and rows[-1]["channel"] == "web" and rows[-1]["actor"] == "user"
    # form thuần (không JS) → 303 về hội thoại
    r = await e.post("/manager/stop", {"run": run, "c": conv})
    assert r.status_code == 303 and r.headers["location"].startswith(f"/manager?c={conv}")
    await c.post("/logout", data={"csrf": e.csrf})
    assert (await c.post("/manager/stop", data={"run": run})).status_code in (401, 403)


async def test_retry_now_button_on_pending_fail_message_and_route_guards(menv):
    """F1: tin lỗi tạm thời của hub mang `fail` (+ `retry` khi câu hỏi còn chờ) trong ảnh chụp island; POST /manager/retry_now qua
    post_guard (CSRF + khoá phiên) → `manager.retry_now` (HUMAN_ONLY), audit kênh web; câu hỏi chạy lại một lần."""
    import time as _t

    from cfharness.manager.turn_errors import STATE_KEY, fail_text

    e = menv
    if e.stub is not None:
        pytest.skip("daemon chưa có manager.* thật")
    await e.login()
    await designate(e)
    j = await send(e, "có bản v4 chưa?")
    conv, run = j["conversation_id"], j["run_id"]
    await e.hub.runs.wait(run, 20)
    assert await until(lambda: any(m["role"] == "manager" for m in e.hub.manager.history(conv)))
    m = e.hub.manager
    uid = [x for x in m.history(conv) if x["role"] == "user"][-1]["id"]
    m._add_msg(conv, "manager", fail_text("auth", will_retry=True), run)
    e.hub.store.state_set(STATE_KEY, {conv: {"message_id": uid, "run_id": run, "class": "auth", "channel": "web", "at": "x",
                                             "failed_ts": _t.time(), "due": None}})
    s = await snap(e, f"?c={conv}")
    it = [x for x in s["items"] if x["kind"] == "manager"][-1]
    assert it["fail"] == "auth" and it["retry"] is True
    assert (await e.client.post("/manager/retry_now", data={"csrf": e.csrf, "c": conv})).status_code == 403  # thiếu khoá phiên
    assert (await e.post("/manager/retry_now", {"c": conv, "csrf": "sai"})).status_code == 403
    assert conv in e.hub.store.state_get(STATE_KEY)
    r = await e.post("/manager/retry_now", {"c": conv}, headers={"X-Ahub-Fetch": "1"})
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["result"] == "submitted", r.text
    assert conv not in (e.hub.store.state_get(STATE_KEY) or {})
    rows = audit_rows(e, "manager.retry_now")
    assert rows and rows[-1]["channel"] == "web" and rows[-1]["actor"] == "user"
    r = await e.post("/manager/retry_now", {"c": conv}, headers={"X-Ahub-Fetch": "1"})
    assert r.json()["ok"] is False and r.json()["result"] == "none" and r.json()["message"]


def test_auth_banner_links_accounts_page_as_button():
    from pathlib import Path

    t = (Path(P.__file__).parent / "templates" / "base.html").read_text(encoding="utf-8")
    assert '<a class="btn sm" href="/settings/accounts">Đăng nhập lại hoặc đổi tài khoản</a>' in t
    st = Path(P.__file__).parent / "static" / "coord"
    assert 'n="FailActs"' in (st / "views.js").read_text(encoding="utf-8")  # tin lỗi tạm thời → phần nạp lười (ngoài ngân sách tải đầu)
    js = (st / "lazy" / "work.js").read_text(encoding="utf-8")
    assert "export function FailActs" in js and "Thử lại ngay" in js and 'href="/settings/accounts"' in js and "/manager/retry_now" in js


def test_manager_templates_have_no_handlers_and_template_scan_covers_them():
    from pathlib import Path

    tdir = Path(P.__file__).parent / "templates"
    for name in ("manager.html", "manager_next.html", "_manager_status.html"):
        s = (tdir / name).read_text(encoding="utf-8")
        assert not re.search(r"\son[a-z]+\s*=", s, re.I) and not re.search(r"\sstyle\s*=", s, re.I), name
    for gone in ("_manager.html", "_manager_shell.html", "_manager_tabs.html"):  # trang Điều phối cũ đã gỡ
        assert not (tdir / gone).exists(), gone
    js = (tdir.parent / "static" / "app.js").read_text(encoding="utf-8")
    assert "initManager" not in js and "mgrBoot" not in js and "/sse/manager" not in js
    assert "scroll-behavior" not in (tdir.parent / "static" / "app.css").read_text(encoding="utf-8").split(".mgr-log {", 1)[1].split("}", 1)[0]


# =========================================================================== Tổng quan
async def test_overview_card_status_and_quick_send(menv):
    await menv.login()
    await designate(menv)
    j = await send(menv, "chào")
    r = await menv.client.get("/activity")
    t = r.text
    assert "Điều phối viên" in t and 'action="/manager/send"' in t and 'id="mgr-quick"' in t
    assert f'name="c" value="{j["conversation_id"]}"' in t  # gửi nhanh tiếp tục cuộc trò chuyện web gần nhất
    assert "Kiểm tra định kỳ gần nhất" in t
    r = await menv.client.get("/partials/manager?compact=1")
    assert r.status_code == 200 and "Kiểm tra định kỳ kế tiếp" in r.text
    r = await menv.post("/manager/send", {"text": "gửi nhanh từ tổng quan", "c": j["conversation_id"]})
    assert r.status_code == 303 and r.headers["location"].startswith("/manager?c=")


async def test_page_explains_when_daemon_has_no_manager_rpc(hub_home):
    e = await _start(hub_home, FakeRuntime(ISOLATED))
    try:
        if "manager.get" in e.d.methods:
            pytest.skip("daemon đã có manager.* thật (MGR-CORE)")
        await e.login()
        r = await e.client.get("/manager")
        assert r.status_code == 200 and "chưa có chức năng điều phối viên" in r.text
        assert (await e.client.get("/activity")).status_code == 200
    finally:
        await _stop(e)


# =========================================================================== thuần
def test_mgr_target_links_only_internal_and_safe():
    assert P.mgr_target("agent:researcher")["href"] == "/agents/researcher"
    assert P.mgr_target({"kind": "task", "id": "t_1"})["href"] == "/tasks/t_1"
    assert P.mgr_target("r_9", "mcp__hub-self__run_start")["href"] == "/runs/r_9"
    assert P.mgr_target("docs", "team_create")["href"] == "/teams#team-docs"
    assert P.mgr_target("researcher", "agent_create")["label"] == "agent researcher"
    for bad in ("javascript:alert(1)", "agent:../x", "agent:a b", "agent:" + "x" * 200, "http://evil/x", {"kind": "agent", "id": "//evil"}):
        assert P.mgr_target(bad)["href"] is None, bad
    assert P.mgr_target(None)["href"] is None
    m = P.mgr_message({"role": "assistant", "content": "hi", "run_id": "r1"})
    assert m["kind"] == "manager" and m["text"] == "hi"
    assert P.mgr_message({"role": "system", "text": "x"}) is None
    s = P.mgr_message({"role": "schedule", "text": "⏰ Lịch 'Sáng' (hằng ngày 08:00) chạy.", "run_id": "r2"})
    assert s["kind"] == "note" and s["schedule"] and s["run_id"] == "r2"


# =========================================================================== #7: chạy nhịp ngay, tin lịch (lưu trữ: conv_archive + test_manager_archive.py)
async def _replied(e, conv: str) -> None:
    for _ in range(200):
        h = await mgr_rpc(e, "manager.history", {"conversation_id": conv, "limit": 50})
        if any(m["role"] == "manager" for m in h):
            runs = [e.hub.store.get_run(m["run_id"]) for m in h if m.get("run_id")]
            if all(r and r["status"] not in ("queued", "running") for r in runs):
                return
        await asyncio.sleep(0.05)
    raise AssertionError("điều phối viên chưa trả lời")


async def test_tick_now_from_web(menv):
    await menv.login()
    await designate(menv)
    r = await menv.post("/do/manager_tick", {"next": "/manager"})
    assert r.status_code == 200 and "Chạy một nhịp" in r.text  # xác nhận trước (tốn tiền)
    r = await menv.post("/do/manager_tick", {"next": "/manager", "confirm": "yes"})
    assert r.status_code == 303 and r.headers["location"].startswith("/manager?c=mc_")
    assert audit_rows(menv, "manager.tick")[-1]["channel"] == "web"


async def test_schedule_message_shown_in_conversation(menv):
    await menv.login()
    await designate(menv)
    conv = (await send(menv, "xin chào"))["conversation_id"]
    await _replied(menv, conv)
    menv.hub.manager._add_msg(conv, "schedule", "⏰ Lịch 'Nhắc <b>uống nước</b>' (mỗi 15 phút) chạy.", None)
    notes = [it for it in (await snap(menv, f"?c={conv}"))["items"] if it["kind"] == "note"]
    assert any(n["tone"] == "info" and "Nhắc <b>uống nước</b>" in n["text"] for n in notes)  # chữ thô — island gán textContent


async def test_manager_reply_mentioned_files_get_view_open_chips(stubbed):
    """Đường dẫn file tuyệt đối trong chữ điều phối viên → chip Xem/Mở/Thư mục theo agent điều phối viên (file-open.md §6).
    Link trần → link thật. Tin của người: không gắn chip."""
    e = stubbed
    await e.login()
    await designate(e)
    j = await send(e, r"file C:\Users\x\note.md đâu?")
    conv, run = j["conversation_id"], j["run_id"]
    assert await until(lambda: run not in e.stub.run_conv)
    text = (r"Ở đây: `C:\Users\x\.cfharness\agents\boss\workspaces\conv-1\notes.md`. Thư mục `C:\Users\x\ws` "
            "và https://jira.example/browse/LH-1")
    e.stub.convs[conv]["messages"].append({"role": "manager", "text": text, "ts": "2099-01-01T00:00:00+00:00", "run_id": run})
    s = await snap(e, f"?c={conv}")
    mgr = next(it for it in s["items"] if it["kind"] == "manager" and "notes.md" in it["text"])
    user = next(it for it in s["items"] if it["kind"] == "user")
    assert [f["path"] for f in mgr["files"]] == [r"C:\Users\x\.cfharness\agents\boss\workspaces\conv-1\notes.md"]  # thư mục không có chip
    assert mgr["files"][0]["name"] == "notes.md" and mgr["agent"] == "boss"  # chip Xem/Mở/Thư mục theo agent điều phối viên
    assert re.search(r'<a href="https://jira\.example/browse/LH-1"[^>]*rel="nofollow noopener noreferrer"', mgr["html"])
    assert "files" not in user

async def test_send_with_files_waits_longer_and_timeout_is_clear(menv, monkeypatch):
    # tệp kèm: daemon trích PDF trước khi trả → web chờ `CHAT_FILES_TIMEOUT_S` (không phải 60 s mặc định); hết giờ → 504 + lời báo
    # "tin có thể vẫn đã được nhận" (không phải lỗi 500, không xui người gửi lại → lượt trùng)
    from cfharness.web import manager as web_manager

    await menv.login()
    await designate(menv)
    orig = menv.d.methods["manager.chat"]
    timeouts: list = []

    async def slow(p):
        await asyncio.sleep(1.0)
        return await orig({k: v for k, v in p.items() if k != "files"})

    menv.d.methods["manager.chat"] = slow
    from cfharness.tui.client import AsyncHubClient

    real = AsyncHubClient.call

    async def spy_call(self, method, params=None, *, audit=False, timeout=None):
        if method == "manager.chat":
            timeouts.append(timeout)
        return await real(self, method, params, audit=audit, timeout=timeout)

    monkeypatch.setattr(AsyncHubClient, "call", spy_call)
    monkeypatch.setattr(web_manager, "CHAT_FILES_TIMEOUT_S", 0.2)
    r = await post_files(menv, [("ghi chú.md", b"# a", "text/markdown")], text="xem")
    assert r.status_code == 504 and "có thể vẫn đã được nhận" in r.json()["error"]
    assert timeouts == [0.2]
    monkeypatch.setattr(web_manager, "CHAT_FILES_TIMEOUT_S", 30.0)
    r = await post_files(menv, [("ghi chú.md", b"# a", "text/markdown")], text="xem")
    assert r.status_code == 200, r.text
    await send(menv, "không tệp")
    assert timeouts[1:] == [30.0, None]  # tin không tệp: hạn mặc định của client
