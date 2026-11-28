"""`cfharness chat` fullscreen (tui/chat.py) — Textual Pilot + daemon IN-PROCESS (socket thật, ScriptedRuntime). Không gọi `claude`.

Kiểm: chữ đang chạy + dòng tool của điều phối viên (click mở rộng), thẻ hành động click → mở đích, thẻ duyệt click → ĐIỀN SẴN lệnh
(chỉ duyệt sau Enter + y), bảng agent đang chạy → click mở màn xem agent kiểu Claude Code (AgentViewScreen), kéo chọn chữ → copy, lịch sử ô nhập dùng chung tệp với REPL,
chữ agent là DỮ LIỆU (không markup/ANSI). Ảnh SVG: `CFHARNESS_SCREENSHOTS=docs/screenshots/m2`.
"""

from __future__ import annotations

from textual.widgets import Footer, Header, Input, Static

from cfharness.events import make_event
from cfharness.manager import attachments as A
from cfharness.tui import chat as C
from cfharness.tui.agent_view import AgentViewScreen
from cfharness.tui.app import ConfirmScreen, TasksScreen
from m7_fake import wait_status
from test_manager_repl import EVIL, designate, env  # noqa: F401  (fixture daemon + điều phối viên)
from test_tui import SIZE, shot, until


def items(scr: C.ChatScreen) -> list[C.Item]:
    return [w for w in scr.chat_log.children if isinstance(w, C.Item)]


def log_text(scr: C.ChatScreen) -> str:
    return "\n".join(str(getattr(w.render(), "plain", w.render())) for w in items(scr))


def item_with(scr: C.ChatScreen, needle: str) -> C.Item | None:
    return next((w for w in items(scr) if needle in str(getattr(w.render(), "plain", ""))), None)


async def click_item(app, pilot, w) -> None:
    """Click một Item của log khi nó ĐÃ bố trí xong và nằm trong khung nhìn. Item vừa thêm có thể chưa có vùng/chưa cuộn tới
    (CI chậm): `pilot.click(w)` bấm vào tâm vùng cũ → trúng widget khác, thẻ không điền sẵn lệnh."""
    def on_top() -> bool:
        w.scroll_visible(animate=False)
        if not w.region.area:
            return False
        try:
            hit, _ = app.screen.get_widget_at(*w.region.center)
        except Exception:
            return False
        return hit is w or w in hit.ancestors
    assert await until(on_top, pilot=pilot)
    await pilot.click(w)


async def open_chat(app, pilot) -> C.ChatScreen:
    assert await until(lambda: isinstance(app.screen, C.ChatScreen) and app.screen.session is not None, pilot=pilot)
    scr = app.screen
    assert await until(lambda: scr.session.state is not None or "Chưa có điều phối viên" in log_text(scr), pilot=pilot)
    return scr


async def send(pilot, scr: C.ChatScreen, text: str) -> None:
    inp = scr.query_one("#chat-input", Input)
    inp.focus()
    inp.value = text
    await pilot.press("enter")


def no_native_clipboard(monkeypatch) -> list[str]:
    """Test không được ghi clipboard thật của máy."""
    got: list[str] = []
    monkeypatch.setattr(A, "clipboard_set", lambda text: got.append(text) or True)
    return got


# =========================================================================== thuần
def test_flatten_makes_selectable_text_and_tool_text():
    from rich.console import Group
    from rich.padding import Padding
    from rich.text import Text

    t = C.flatten(Group(Text(""), Text("hdr"), Padding(Text("a\nb"), (0, 0, 0, 2))))
    assert isinstance(t, Text) and t.plain == "\nhdr\n  a\n  b"
    it = {"name": "Bash", "args": "ls -la", "result": "\n".join(f"line {i}" for i in range(10)), "done": True, "duration_s": 1.25,
          "input": {"command": "ls -la"}}
    short = C.tool_text(it, expanded=False).plain
    assert "● Bash(ls -la)  1.2s" in short and "line 2" in short and "line 3" not in short and "+7 dòng (click để mở)" in short
    full = C.tool_text(it, expanded=True).plain
    assert "line 9" in full and '"command": "ls -la"' in full and "click để mở" not in full
    run = C.tool_text({"name": "Read", "args": "a.py", "started": 0.0}, expanded=False, now=3.0).plain
    assert run.startswith("● Read(a.py)  3s") and "⎿  Đang chạy…" in run
    assert C.tool_text({"name": "Read", "started": 0.0}, expanded=False, now=3.0, blink=False).plain.startswith("  Read")  # nhấp nháy
    mcp = C.tool_text({"name": "mcp__hub__task_create", "done": True}, expanded=False).plain
    assert mcp.startswith("● task_create@hub")
    evil = C.tool_text({"name": "x", "args": EVIL, "result": EVIL, "done": True}, expanded=True).plain + C.text_item(EVIL).plain
    assert "\x1b" not in evil and "http://evil" not in evil and "\x07" not in evil


def test_claude_style_items():
    assert C.item_text({"kind": "user", "text": "chào\ndòng 2"}).plain == "> chào\n  dòng 2"
    assert C.item_text({"kind": "manager", "text": "Xong."}).plain == "● Xong."
    bad = C.item_text({"kind": "manager", "text": "lỗi", "ok": False})
    assert bad.plain == "● lỗi" and any("#FF6B80" in str(sp.style).upper() for sp in bad.spans)
    assert C.item_text({"kind": "notify", "text": "nhắc"}).plain == "● ✉ nhắc"
    act = C.item_text({"kind": "action", "summary": "Giao task", "target": {"label": "task t1"}, "ok": True}).plain
    assert act == "● Giao task\n  ⎿  → task t1"
    assert C.item_text({"kind": "note", "text": "ghi chú"}).plain == "  ⎿  ghi chú"
    assert C.item_text({"kind": "note", "text": "cẩn thận", "tone": "warn"}).plain == "⚠ cẩn thận"
    w = C.welcome_text("boss", None).plain
    assert w.startswith("✻ Chào mừng tới cfharness chat!") and "/help để xem lệnh" in w and "điều phối viên: boss" in w
    assert "hội thoại: (mới)" in w
    menu = C.slash_menu("/ap")
    assert menu is not None and menu.plain.startswith("/approvals") and "/approve <id>" in menu.plain
    assert C.slash_menu("/zzz") is None
    evil = "".join(C.item_text({"kind": k, "text": EVIL, "summary": EVIL, "target": {"label": EVIL}}).plain
                   for k in ("user", "manager", "notify", "action", "note"))
    assert "\x1b" not in evil and "http://evil" not in evil


def test_history_file_shared_with_repl_format(tmp_path):
    from prompt_toolkit.history import FileHistory

    p = tmp_path / "cli_history"
    FileHistory(str(p)).store_string("từ REPL\ndòng 2")
    C.append_history(p, "từ fullscreen")
    assert C.load_history(p) == ["từ REPL\ndòng 2", "từ fullscreen"]
    assert list(FileHistory(str(p)).load_history_strings()) == ["từ fullscreen", "từ REPL\ndòng 2"]


def test_live_state_emits_tools_and_interim_text():
    st = C.LiveChatState("boss", "c1")
    st.sent({"conversation_id": "c1", "run_id": "r1"}, "hi")
    st.apply({"type": "message.delta", "run_id": "r1", "payload": {"text": "Để mình xem"}})
    out = st.apply({"type": "tool.start", "run_id": "r1", "payload": {"tool_id": "t1", "name": "Read", "args_preview": "a.py", "input": {"file_path": "a.py"}}})
    assert [o["kind"] for o in out] == ["interim", "tool"] and out[0]["text"] == "Để mình xem" and st.draft == ""
    assert st.activity == "Read"
    done = st.apply({"type": "tool.complete", "run_id": "r1", "payload": {"tool_id": "t1", "duration_s": 0.4, "result_preview": "x"}})
    assert done[0]["kind"] == "tool_done" and done[0]["result"] == "x"
    assert st.apply({"type": "tool.start", "run_id": "rX", "payload": {"tool_id": "t9", "name": "Bash"}}) == []  # run khác


# =========================================================================== app + daemon thật
async def test_no_manager_shows_guidance(env, hub_home):
    app = C.ChatApp(hub_home.socket, home=hub_home.home)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_chat(app, pilot)
        assert "Chưa có điều phối viên" in log_text(scr) and "cfharness manager set" in log_text(scr)
        assert scr.query_one("#chat-input", Input).disabled


async def test_stream_tools_click_expand_actions_and_reply(env, hub_home, monkeypatch):
    d = env
    no_native_clipboard(monkeypatch)
    await designate(d)
    d.hub.agents.create({"id": "w1", "name": "w1", "role": "worker", "model": "haiku"})
    task = d.hub.tasks.create({"assignee": "w1", "title": "Tóm tắt README"})
    app = C.ChatApp(hub_home.socket, home=hub_home.home)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_chat(app, pilot)
        # kiểu Claude Code: không thanh tiêu đề/Footer; mục đầu = hộp chào; spinner ẩn khi rảnh
        assert not app.screen.query(Footer) and not app.screen.query(Header) and not scr.query("#chat-head")
        first = items(scr)[0]
        assert first.has_class("welcome") and "✻ Chào mừng tới cfharness chat!" in first.render().plain
        assert "điều phối viên:" in first.render().plain
        status = scr.query_one("#chat-status", Static)
        assert not status.display
        assert "hội thoại" in scr.query_one("#chat-foot-right", Static).render().plain
        await send(pilot, scr, "giao việc tóm tắt README cho w1")
        assert await until(lambda: scr.session.state.active_run is not None, pilot=pilot)
        rid = scr.session.state.active_run
        await wait_status(d, rid)
        user = item_with(scr, "giao việc tóm tắt README")
        assert user is not None and user.render().plain.startswith("> giao việc")
        assert await until(lambda: status.display and "esc để dừng" in status.render().plain, pilot=pilot)
        assert "Đang nghĩ…" in status.render().plain
        # chữ đang chạy hiện trong transcript
        d.hub.publish(make_event("message.delta", "boss", {"text": "Để mình xem README trước. " + EVIL}, run_id=rid))
        draft = scr.query_one("#chat-draft", Static)
        assert await until(lambda: draft.display and "Để mình xem README" in draft.render().plain, pilot=pilot)
        assert "\x1b" not in draft.render().plain and "http://evil" not in draft.render().plain
        # tool → đoạn chữ trước đó được giữ, dòng tool đang chạy rồi xong
        out = "\n".join(f"dòng {i}" for i in range(12))
        d.hub.publish(make_event("tool.start", "boss", {"tool_id": "t1", "name": "Read", "args_preview": "README.md", "input": {"file_path": "README.md"}}, run_id=rid))
        assert await until(lambda: item_with(scr, "Read(README.md)") is not None, pilot=pilot)
        assert item_with(scr, "Để mình xem README trước.") is not None and not draft.display
        d.hub.publish(make_event("tool.complete", "boss", {"tool_id": "t1", "name": "Read", "duration_s": 0.3, "result_preview": out}, run_id=rid))
        tool = item_with(scr, "Read(README.md)")
        assert await until(lambda: "+9 dòng (click để mở)" in tool.render().plain, pilot=pilot)
        await click_item(app, pilot, tool)
        assert await until(lambda: "dòng 11" in tool.render().plain and '"file_path": "README.md"' in tool.render().plain, pilot=pilot)
        await click_item(app, pilot, tool)
        assert await until(lambda: "dòng 11" not in tool.render().plain, pilot=pilot)
        # Ctrl-O: mở rộng mọi tool
        await pilot.press("ctrl+o")
        assert await until(lambda: "dòng 11" in tool.render().plain, pilot=pilot)
        await pilot.press("ctrl+o")
        # thẻ hành động: click → mở đích (task → TasksScreen); đích lạ → chỉ thông báo
        d.hub.publish(make_event("manager.action", "boss", {"tool": "task_create", "target": f"task:{task['id']}", "summary": "Giao task cho w1", "ok": True}, run_id=rid))
        d.hub.publish(make_event("manager.action", "boss", {"tool": "x", "target": "javascript:alert(1)", "summary": "Đích lạ", "ok": True}, run_id=rid))
        assert await until(lambda: item_with(scr, "Đích lạ") is not None, pilot=pilot)
        shot(app, "20-chat-dang-lam.svg")
        await click_item(app, pilot, item_with(scr, "Đích lạ"))
        await pilot.pause(0.2)
        assert app.screen is scr
        await click_item(app, pilot, item_with(scr, "Giao task cho w1"))
        assert await until(lambda: isinstance(app.screen, TasksScreen), pilot=pilot)
        await pilot.press("escape")
        assert await until(lambda: app.screen is scr, pilot=pilot)
        # trả lời
        d.hub.runs.runtime().release(rid)  # type: ignore[attr-defined]
        assert await until(lambda: not scr.session.state.busy and item_with(scr, "Đã giao việc.") is not None, pilot=pilot)
        assert not draft.display
        assert item_with(scr, "Đã giao việc.").render().plain.startswith("● ")
        assert item_with(scr, "Giao task cho w1").render().plain.startswith("● Giao task cho w1")
        assert await until(lambda: not status.display, pilot=pilot)
        shot(app, "21-chat-xong.svg")


async def test_agent_panel_opens_attach_and_approval_card_prefills(env, hub_home, monkeypatch):
    d = env
    no_native_clipboard(monkeypatch)
    await designate(d)
    d.hub.agents.create({"id": "w1", "name": "Worker một", "role": "worker", "model": "haiku"})
    rt = d.hub.runs.runtime()
    orig = rt.script
    rt.script = lambda spec: {**(orig(spec) or {}), "hold": True} if spec.agent_id == "w1" else orig(spec)  # type: ignore[attr-defined]
    app = C.ChatApp(hub_home.socket, home=hub_home.home)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_chat(app, pilot)
        run = d.hub.runs.submit("w1", "dọn thư mục build")
        await wait_status(d, run["id"])
        box = scr.query_one("#chat-agents-box")
        agents = scr.query_one("#chat-agents", C.AgentList)
        assert await until(lambda: box.display and agents.option_count >= 1, pilot=pilot)
        assert "1 agent đang chạy" in scr.query_one("#chat-agents-head", Static).render().plain
        row = agents.get_option_at_index(0).prompt.plain
        assert "◐ Worker một" in row and "dọn thư mục build" in row and not row.startswith("❯")
        # ↓ ở ô nhập trống → vào bảng (dòng chọn có ❯); ↑ → về ô nhập
        await pilot.press("down")
        assert await until(lambda: agents.has_focus, pilot=pilot)
        assert await until(lambda: agents.get_option_at_index(0).prompt.plain.startswith("❯ ◐ Worker một"), pilot=pilot)
        await pilot.press("up")
        assert await until(lambda: scr.query_one("#chat-input", Input).has_focus, pilot=pilot)
        # click dòng agent → xem agent chạy live; Esc → về chat
        await pilot.click(agents, offset=(4, 0))
        assert await until(lambda: isinstance(app.screen, AgentViewScreen) and app.screen.run_id == run["id"], pilot=pilot)
        shot(app, "22-chat-attach.svg")
        await pilot.press("escape")
        assert await until(lambda: app.screen is scr, pilot=pilot)
        # thẻ duyệt: click chỉ ĐIỀN SẴN lệnh; duyệt thật sau Enter + y
        ap = d.hub.approvals.open(d.hub.store.get_run(run["id"]), tool_name="Bash", tool_input={"command": "rm -rf build/"}, tool_use_id="toolu_1",
                                  fingerprint="fp-1", verdict={"klass": "fs_delete", "rule": "rm_recursive", "verdict": "destructive", "reason": "xoá đệ quy"},
                                  channel="hook")
        assert await until(lambda: item_with(scr, "Cần bạn duyệt") is not None, pilot=pilot)
        card = item_with(scr, "Cần bạn duyệt")
        assert "rm -rf build/" in card.render().plain and card.has_class("card")  # hộp viền như hộp xin phép của Claude Code
        assert not card.render().plain.startswith("\n")
        shot(app, "23-chat-duyet.svg")
        await click_item(app, pilot, card)
        inp = scr.query_one("#chat-input", Input)
        assert await until(lambda: inp.value == f"/approve {ap['id']} ", pilot=pilot)
        assert d.hub.approvals.get(ap["id"])["status"] == "open"  # chưa làm gì
        await pilot.press("enter")
        assert await until(lambda: isinstance(app.screen, ConfirmScreen), pilot=pilot)
        await pilot.press("y")
        assert await until(lambda: d.hub.approvals.get(ap["id"])["status"] != "open", pilot=pilot)
        got = d.hub.approvals.get(ap["id"])
        assert got["status"] == "allowed" and got["resolved_channel"] == "cli"
        rt.release(run["id"])  # type: ignore[attr-defined]


async def test_drag_select_copies_and_ctrl_c(env, hub_home, monkeypatch):
    d = env
    native = no_native_clipboard(monkeypatch)
    await designate(d)
    app = C.ChatApp(hub_home.socket, home=hub_home.home)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_chat(app, pilot)
        scr.add_item({"kind": "note", "text": "chép dòng này nhé"})
        await pilot.pause(0.2)
        w = item_with(scr, "chép dòng này nhé")
        col = w.render().plain.index("chép")
        await pilot.mouse_down(w, offset=(col, 0))
        await pilot.hover(w, offset=(col + 12, 0))
        await pilot.mouse_up(w, offset=(col + 12, 0))
        assert await until(lambda: native and native[-1].startswith("chép dòng"), pilot=pilot)
        assert app.clipboard == native[-1]  # OSC 52 qua copy_to_clipboard của Textual
        assert "Đã copy" in " ".join(str(n.message) for n in app._notifications)
        # kéo chọn không bị coi là click (không đổi màn, không điền ô nhập)
        assert app.screen is scr and scr.query_one("#chat-input", Input).value == ""
        # Ctrl-C khi rảnh, không có vùng chọn: lần 1 nhắc, lần 2 thoát
        scr.clear_selection()
        await pilot.press("ctrl+c")
        await pilot.pause(0.1)
        assert app.is_running
        await pilot.press("ctrl+c")
        assert await until(lambda: not app.is_running, pilot=pilot)


async def test_history_up_down_and_slash_hint(env, hub_home, monkeypatch):
    d = env
    no_native_clipboard(monkeypatch)
    await designate(d)
    C.append_history(hub_home.home / "cli_history", "tin cũ từ REPL")
    app = C.ChatApp(hub_home.socket, home=hub_home.home)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_chat(app, pilot)
        inp = scr.query_one("#chat-input", Input)
        inp.value = "đang gõ"
        await pilot.press("up")
        assert inp.value == "tin cũ từ REPL"
        await pilot.press("down")
        assert inp.value == "đang gõ"
        inp.value = ""
        await pilot.press("/", "a", "p")
        hint = scr.query_one("#chat-hint", Static)
        assert await until(lambda: hint.display and "/approve" in hint.render().plain, pilot=pilot)
        assert not scr.query_one("#chat-foot").display  # menu lệnh thay chỗ dòng `? phím tắt`
        await pilot.press("escape")
        assert not hint.display
        # `?` ở ô nhập TRỐNG → bảng phím tắt (không gõ chữ `?`); `?` lần nữa → đóng; ô có chữ → gõ `?` bình thường
        inp.value = ""
        await pilot.pause(0.05)
        keys = scr.query_one("#chat-keys", Static)
        assert "? phím tắt" in scr.query_one("#chat-foot-left", Static).render().plain
        await pilot.press("question_mark")
        assert await until(lambda: keys.display, pilot=pilot)
        assert inp.value == "" and "ctrl + o" in keys.render().plain and not scr.query_one("#chat-foot").display
        shot(app, "24-chat-phim-tat.svg")
        await pilot.press("question_mark")
        assert await until(lambda: not keys.display, pilot=pilot)
        inp.value = "sao"
        inp.cursor_position = 3
        await pilot.press("question_mark")
        assert inp.value == "sao?" and not keys.display


async def test_search_results_clickable_open(env, hub_home, monkeypatch):
    """`/search` trong chat fullscreen: mỗi luồng một mục click được (= `/open <số>`); có trong menu `/` và bảng phím tắt."""
    d = env
    no_native_clipboard(monkeypatch)
    await designate(d)
    d.hub.agents.create({"id": "w", "name": "Worker"})
    d.hub.store.insert_run({"id": "r_w1", "agent_id": "w", "kind": "adhoc", "prompt": "dọn log wombat " + EVIL, "status": "completed",
                            "queued_at": "2026-10-01T00:00:00Z", "session_id": "s_w1"})
    menu = C.slash_menu("/se")
    assert menu is not None and menu.plain.startswith("/search")
    assert "/search" in C.shortcuts_text().plain
    app = C.ChatApp(hub_home.socket, home=hub_home.home)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_chat(app, pilot)
        await send(pilot, scr, "/search wombat")
        assert await until(lambda: item_with(scr, "s_w1") is not None, pilot=pilot)
        hit = item_with(scr, "s_w1")
        assert hit.has_class("clickable") and hit.meta == {"kind": "search_hit", "n": 1}
        assert "\x1b" not in hit.render().plain and "http://evil" not in hit.render().plain
        shot(app, "25-chat-tim-kiem.svg")
        await click_item(app, pilot, hit)
        assert await until(lambda: item_with(scr, "chỉ xem") is not None, pilot=pilot)
        assert "dọn log wombat" in item_with(scr, "chỉ xem").render().plain
        assert item_with(scr, "/attach r_w1") is not None


async def test_multiline_paste_shows_marker_and_sends_full_text(env, hub_home, monkeypatch):
    from textual import events

    d = env
    no_native_clipboard(monkeypatch)
    await designate(d)
    body = 'dreemShotMapping:\n{\n    "shotGroups": [],\n    "shotOverview": {"totalShots": 27}\n}'
    app = C.ChatApp(hub_home.socket, home=hub_home.home)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_chat(app, pilot)
        inp = scr.query_one("#chat-input", Input)
        inp.focus()
        inp.value = "model: "
        inp.cursor_position = len(inp.value)
        inp.post_message(events.Paste("\r\n" + body.replace("\n", "\r\n") + "\r\n"))  # Windows Terminal: CRLF, dòng trống đầu/cuối
        assert await until(lambda: inp.value == "model: [Pasted text #1 +5 lines]", pilot=pilot)
        await pilot.press("enter")
        assert await until(lambda: scr.session.state.active_run is not None, pilot=pilot)
        rid = scr.session.state.active_run
        await wait_status(d, rid)
        assert "model: " + body in d.hub.store.get_run(rid)["prompt"]
        assert item_with(scr, "[Pasted text #1 +5 lines]") is not None and not scr.session.pasted_text
        d.hub.runs.runtime().release(rid)  # type: ignore[attr-defined]
        assert await until(lambda: not scr.session.state.busy, pilot=pilot)


def test_failure_welcome_foot_and_usage():
    from cfharness.manager import chatview as Vw

    stop = f"{Vw.FAIL_PREFIX} run r_1 kết thúc 'cancelled' — prompt_check: stopped)"
    assert C.failure_text(stop).plain == "  ⎿  Đã dừng lượt\n     prompt_check: stopped · run r_1"
    err = C.failure_text(f"{Vw.FAIL_PREFIX} run r_2 kết thúc 'failed')").plain
    assert err == "✗ Điều phối viên không trả lời được (failed)\n     run r_2"
    assert C.failure_text("lạ").plain == "● lạ"
    assert C.item_text({"kind": "manager", "text": stop, "ok": False}).plain.startswith("  ⎿  Đã dừng lượt")
    # lịch sử đọc lại: tin lỗi → ok False
    assert Vw.history_items([{"role": "manager", "text": stop}])[0]["ok"] is False
    assert Vw.history_items([{"role": "manager", "text": "Xong."}])[0]["ok"] is True

    w = C.welcome_text("Điều phối", "mc_1", title="Slack", resumed=3, model="sonnet").plain
    assert "điều phối viên: Điều phối · sonnet" in w and "hội thoại: mc_1 — Slack" in w and "3 tin trước" in w
    assert "·" not in C.welcome_text("Điều phối", None).plain.split("\n")[4]

    st = C.LiveChatState("m1", "mc_1", name="Điều phối")
    assert C.foot_text(st, "sonnet").plain == "Điều phối · sonnet · hội thoại mc_1"
    st.sent({"conversation_id": "mc_1", "run_id": "r_main"}, "hi")
    st.runs.add("r_child")
    st.apply({"type": "usage.tick", "run_id": "r_main", "payload": {"total_tokens": 12345, "cost_usd": 0.01}})
    st.apply({"type": "usage.tick", "run_id": "r_child", "payload": {"total_tokens": 10, "cost_usd": 0.04}})
    st.apply({"type": "usage.tick", "run_id": "r_other", "payload": {"total_tokens": 10, "cost_usd": 9}})  # run lạ: bỏ
    assert C.foot_text(st).plain == "Điều phối · lượt 12.3k token $0.010 · tổng $0.050 · hội thoại mc_1"


# =========================================================================== lệnh trực tiếp @agent / @team (plan-mention-direct, PR3)
MENTIONS = {"agents": [{"kind": "agent", "id": "nghien-cuu", "name": "Nghiên cứu", "desc": "tra cứu " + EVIL, "state": "running", "running": 1,
                        "disabled": False, "reason": None, "insert": "@nghien-cuu "},
                       {"kind": "agent", "id": "nghiep-vu", "name": "Nghiệp vụ", "desc": "", "state": "paused", "running": 0,
                        "disabled": True, "reason": "agent tạm dừng", "insert": "@nghiep-vu "}],
            "teams": [{"kind": "team", "id": "web-dev", "name": "Web dev", "desc": "giao diện", "members": 3, "state": "ok",
                       "disabled": False, "reason": None, "insert": "@team:web-dev "}]}


def test_direct_items_and_mention_menu():
    from cfharness.manager import chatview as Vw
    from cfharness.tui import cc_render as cc

    u = C.item_text({"kind": "user", "text": "@nghien-cuu tóm tắt\ndòng 2"})
    assert u.plain == "> @nghien-cuu tóm tắt\n  dòng 2"
    assert any(u.plain[sp.start:sp.end] == "@nghien-cuu" and cc.MENTION in str(sp.style) for sp in u.spans)
    plain = C.item_text({"kind": "user", "text": "hỏi @nghien-cuu xem"})
    assert not any(cc.MENTION in str(sp.style) for sp in plain.spans)  # giữa câu: không phải lệnh trực tiếp
    assert C.item_text({"kind": "direct", "text": "đã giao trực tiếp cho x · lượt mới"}).plain == "  ⎿  đã giao trực tiếp cho x · lượt mới"
    done = C.item_text({"kind": "notify", "notify_kind": "direct_done", "target": "nghien-cuu", "text": "Tóm tắt\nhai dòng"}).plain
    assert done == "● ✓ Xong — nghien-cuu\n  ⎿  Tóm tắt\n     hai dòng"
    assert C.item_text({"kind": "notify", "notify_kind": "direct_started", "target": "team:web-dev", "text": ""}).plain == "● ▶ Giao trực tiếp → team:web-dev"
    menu = C.mention_menu(Vw.filter_mentions(Vw.mention_entries(MENTIONS), "ngh")).plain
    assert menu.startswith("@nghien-cuu") and "đang chạy 1" in menu and "@nghiep-vu" in menu and "⊘ agent tạm dừng" in menu
    assert "tab chèn đích" in menu
    assert "không có agent/team khớp" in C.mention_menu([]).plain
    evil = (menu + C.item_text({"kind": "user", "text": "@x " + EVIL}).plain
            + C.item_text({"kind": "notify", "notify_kind": "direct_failed", "target": "x", "text": EVIL}).plain)
    for bad in ("\x1b", "\x07", "\x9b", "http://evil", "‮"):
        assert bad not in evil, bad
    assert any("@agent <việc>" in str(row) for row in C.SHORTCUTS)


async def test_at_menu_tab_insert_and_direct_send(env, hub_home, monkeypatch):
    from cfharness.errors import Conflict

    d = env
    no_native_clipboard(monkeypatch)
    await designate(d)
    d.methods["manager.mentions"] = lambda p: MENTIONS
    real_chat = d.methods["manager.chat"]

    def chat(p):
        text = str((p or {}).get("text") or "")
        if text.startswith("@zz "):
            raise Conflict("không có agent/team 'zz'", data={"candidates": [{"kind": "team", "id": "web-dev", "insert": "@team:web-dev "}]})
        if text.startswith("@nghien-cuu "):
            return {"conversation_id": p.get("conversation_id") or "conv_d", "run_id": "r_d", "workstream_id": None,
                    "direct": {"kind": "agent", "target": "nghien-cuu", "run_id": "r_d", "task_id": None, "mode": "steer"}}
        return real_chat(p)

    d.methods["manager.chat"] = chat
    app = C.ChatApp(hub_home.socket, home=hub_home.home)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_chat(app, pilot)
        inp = scr.query_one("#chat-input", Input)
        hint = scr.query_one("#chat-hint", Static)
        inp.focus()
        await pilot.press("@", "n", "g", "h")
        assert await until(lambda: hint.display and "@nghien-cuu" in hint.render().plain, pilot=pilot)
        assert "⊘ agent tạm dừng" in hint.render().plain and "\x1b" not in hint.render().plain
        assert not scr.query_one("#chat-foot").display
        assert await until(lambda: inp._suggestion == "@nghien-cuu ", pilot=pilot)  # gợi ý mờ = mục đầu giao được
        shot(app, "25-chat-goi-y-agent.svg")
        await pilot.press("tab")
        assert inp.value == "@nghien-cuu " and not hint.display  # đã có khoảng trắng → menu đóng
        inp.value = ""
        await send(pilot, scr, "@zz làm gì")
        assert await until(lambda: "ý bạn là: @team:web-dev" in log_text(scr), pilot=pilot)
        await send(pilot, scr, "@nghien-cuu thêm ý này")
        assert await until(lambda: "đã giao trực tiếp cho nghien-cuu · chèn vào lượt đang chạy · run r_d" in log_text(scr), pilot=pilot)
        assert "> @nghien-cuu thêm ý này" in log_text(scr) and not scr.session.state.busy
        d.hub.publish(make_event("manager.reply", "boss", {"conversation_id": "conv_d", "kind": "notify", "notify_kind": "direct_failed",
                                                           "direct": True, "agent_id": "nghien-cuu", "run_id": "r_d", "text": "lỗi " + EVIL}))
        assert await until(lambda: "● ✗ Không xong — nghien-cuu" in log_text(scr), pilot=pilot)
        assert "\x1b" not in log_text(scr) and "http://evil" not in log_text(scr)
