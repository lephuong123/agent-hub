"""`cfharness chat` — chat qua lại với điều phối viên trên terminal (manager/repl.py + chatview.py + termsafe.py).

Daemon IN-PROCESS trên Unix socket thật + ScriptedRuntime (giữ run điều phối viên ở `running` để kiểm chữ chạy/steer/stop).
Không gọi `claude`.
"""

from __future__ import annotations

import sys
import asyncio
import io
import json

import pytest

from cfharness import cli
from cfharness.daemon import Daemon
from cfharness.events import make_event
from cfharness.manager import chatview as V
from cfharness.manager import repl
from cfharness.termsafe import clean, one_line
from cfharness.tui.client import AsyncHubClient
from m3_fake import ScriptedRuntime
from m7_fake import MgrScript, wait_status

WIN = sys.platform == "win32"  # Windows: quyền POSIX (0600/0700) không áp dụng — hồ sơ người dùng bảo vệ bằng ACL

EVIL = ("A\x1b]8;;http://evil.example\x07bấm\x1b]8;;\x07 \x1b[31mĐỎ\x1b[0m \x1b]0;pwned\x07 ‮gnp.exe ​ẩn "
        "[link=http://x]y[/link] [bold]B[/bold] \x9b2J\rghi đè\x07\x08")


async def until(pred, timeout: float = 10.0) -> bool:
    for _ in range(int(timeout / 0.02)):
        if pred():
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.fixture
async def env(hub_home):
    s = MgrScript()
    d = Daemon(hub_home, runtime=ScriptedRuntime(s))
    d.hub.config.set("tasks.tick_s", 0.05)
    d.hub.config.set("manager.check_s", 3600)
    task = asyncio.create_task(d.serve())
    assert await until(lambda: hub_home.socket.exists())
    d.hub.agents.create({"id": "boss", "name": "Điều phối", "role": "hub boss", "model": "haiku", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    d.script = s  # type: ignore[attr-defined]
    yield d
    d.hub.runs.runtime().release()  # type: ignore[attr-defined]
    d.stopping.set()
    try:
        await asyncio.wait_for(task, 20)
    except Exception:
        pass


async def designate(d) -> None:
    resp = await d._dispatch({"jsonrpc": "2.0", "id": 1, "method": "manager.set", "params": {"agent_id": "boss"}})
    assert "error" not in resp, resp


def session(hub_home, *, color: bool = False, **kw) -> tuple[repl.ChatSession, io.StringIO]:
    buf = io.StringIO()
    s = repl.ChatSession(AsyncHubClient(hub_home.socket, channel="cli"), repl.Out(color=color, file=buf, width=120), **kw)
    return s, buf


# =========================================================================== termsafe (thuần)
def test_termsafe_strips_escapes_controls_bidi():
    out = clean(EVIL)
    for bad in ("\x1b", "\x07", "\x08", "\x9b", "\r", "‮", "​", "http://evil.example", "pwned"):
        assert bad not in out, (bad, out)
    assert "bấm" in out and "ĐỎ" in out and "[link=http://x]y[/link]" in out and "ghi đè" in out
    assert clean("a\r\nb\tc") == "a\nb\tc"
    assert one_line("a\n\nb   c", 4) == "a b…"


def test_render_never_interprets_markup_or_ansi():
    from rich.console import Console

    for item in ({"kind": "manager", "text": EVIL}, {"kind": "user", "text": EVIL}, {"kind": "notify", "text": EVIL},
                 {"kind": "action", "summary": EVIL, "target": {"label": EVIL}, "ok": False, "error": EVIL},
                 {"kind": "approval", "request_id": "ap_1", "preview": EVIL, "reason": EVIL}, {"kind": "note", "text": EVIL}):
        buf = io.StringIO()
        Console(file=buf, force_terminal=True, color_system="truecolor", width=200, markup=False, highlight=False).print(V.render(item))
        s = buf.getvalue()
        assert "\x1b]" not in s and "http://evil" not in s and "‮" not in s and "\x9b" not in s and "\x07" not in s, (item["kind"], s)
        assert "\x1b[31mĐỎ" not in s  # mã màu của agent bị bỏ (rich chỉ phát mã của chính nó)
        if item["kind"] in ("manager", "user", "notify", "note"):
            assert "[link=http://x]y[/link]" in s and "[bold]B[/bold]" in s  # markup hiện nguyên văn


def test_chatstate_tracks_continuation_and_filters_other_conversations():
    st = V.ChatState("boss", "c1")
    st.sent({"conversation_id": "c1", "run_id": "r1"}, "hi")
    assert st.busy and st.active_run == "r1"
    assert st.apply({"type": "message.delta", "run_id": "rX", "payload": {"text": "khác"}}) == []
    st.apply({"type": "message.delta", "run_id": "r1", "payload": {"text": "Đang "}})
    st.apply({"type": "message.delta", "run_id": "r1", "payload": {"text": "xem"}})
    assert st.draft == "Đang xem" and "Đang xem" in st.status_text(200).plain
    # approval → run tiếp nối (parent_run_id) vẫn thuộc hội thoại
    items = st.apply({"type": "approval.open", "run_id": "r1", "payload": {"request_id": "ap_9", "preview": "rm -rf x"}})
    assert items[0]["kind"] == "approval" and "chờ bạn duyệt ap_9" in st.status_text(200).plain
    st.apply({"type": "run.queued", "run_id": "r2", "payload": {"parent_run_id": "r1"}})
    assert "r2" in st.runs and st.active_run == "r2"
    act = st.apply({"type": "manager.action", "run_id": "r2", "payload": {"tool": "agent_create", "target": "agent:x", "summary": "tạo x", "ok": True}})
    assert act[0]["kind"] == "action" and act[0]["target"]["href"]
    assert st.apply({"type": "manager.reply", "payload": {"conversation_id": "c2", "kind": "reply", "text": "khác"}}) == []
    assert st.apply({"type": "manager.reply", "payload": {"conversation_id": "c1", "kind": "tick", "text": "nhịp"}}) == []
    out = st.apply({"type": "manager.reply", "run_id": "r2", "payload": {"conversation_id": "c1", "kind": "reply", "text": "xong", "ok": True}})
    assert out[0]["kind"] == "manager" and not st.busy and st.draft == ""


# =========================================================================== phiên chat với daemon thật
async def test_no_manager_friendly_guidance(env, hub_home):
    s, buf = session(hub_home)
    assert await s.open() is False
    assert "Chưa có điều phối viên" in buf.getvalue() and "cfharness manager set" in buf.getvalue()


async def test_stream_actions_reply_and_audit_channel_cli(env, hub_home):
    d = env
    await designate(d)
    s, buf = session(hub_home, new=True)
    assert await s.open()
    try:
        res = await s.send("xin chào điều phối viên")
        rid = res["run_id"]
        await wait_status(d, rid)
        assert s.state.busy and s.state.active_run == rid
        d.hub.publish(make_event("message.delta", "boss", {"text": "Mình đang tạo "}, run_id=rid))
        d.hub.publish(make_event("message.delta", "boss", {"text": "agent researcher"}, run_id=rid))
        d.hub.publish(make_event("manager.action", "boss", {"tool": "agent_create", "target": "agent:researcher", "summary": "Tạo agent researcher", "ok": True}, run_id=rid))
        d.hub.publish(make_event("manager.action", "boss", {"tool": "agent_update", "target": "agent:boss", "summary": "Sửa chính mình", "ok": False, "error": "không được"}, run_id=rid))
        assert await until(lambda: "agent researcher" in s.state.draft and "Sửa chính mình" in buf.getvalue())
        assert "agent researcher" in s.state.status_text(200).plain and "đang nghĩ" in s.state.status_text(200).plain
        d.hub.runs.runtime().release(rid)  # type: ignore[attr-defined]
        assert await s.wait_idle(10)
        out = buf.getvalue()
        assert "❯ Bạn" in out and "xin chào điều phối viên" in out
        assert "✓ Tạo agent researcher" in out
        assert "✗ Sửa chính mình" in out and "không được" in out
        assert "◆ Điều phối" in out and "Đã giao việc." in out
        assert out.index("Tạo agent researcher") < out.index("Đã giao việc.")
        row = d.hub.store.conn.execute("SELECT actor, channel FROM audit_log WHERE kind='manager.chat' ORDER BY id DESC LIMIT 1").fetchone()
        assert row and row["channel"] == "cli" and row["actor"] == "user"
    finally:
        await s.close()


async def test_steer_while_running_and_stop_turn(env, hub_home):
    d = env
    await designate(d)
    s, buf = session(hub_home, new=True)
    assert await s.open()
    try:
        res = await s.send("việc 1")
        rid = res["run_id"]
        await wait_status(d, rid)
        await asyncio.sleep(0.1)  # để run qua phần init (steer cần tiến trình nhận stdin)
        r2 = await s.send("thêm ý: làm nhanh nhé")
        assert r2 and r2.get("steered") and r2["run_id"] == rid
        assert "đã chèn tin vào lượt" in buf.getvalue()
        assert s.state.busy  # steer không kết thúc lượt
        assert await s.handle("/stop")
        assert await s.wait_idle(10)
        out = buf.getvalue()
        assert "đã yêu cầu dừng lượt" in out and "không trả lời được" in out
        assert d.hub.store.get_run(rid)["status"] == "cancelled"
        # Ctrl-C/stop khi rảnh → chỉ báo, không lỗi
        assert await s.stop_turn() is False
    finally:
        await s.close()


async def test_commands_new_list_open_history_and_shared_conversation(env, hub_home):
    d = env
    await designate(d)
    d.script.hold_manager = False
    s, buf = session(hub_home, new=True)
    assert await s.open()
    try:
        await s.send("tin đầu tiên")
        assert await s.wait_idle(10)
        c1 = s.state.conversation_id
        assert await s.handle("/new") and s.state.conversation_id is None
        await s.send("hội thoại thứ hai")
        assert await s.wait_idle(10)
        c2 = s.state.conversation_id
        assert c2 and c2 != c1
        buf.truncate(0)
        buf.seek(0)
        assert await s.handle("/list")
        assert c1 in buf.getvalue() and f"▸ {c2}" in buf.getvalue()
        assert await s.handle(f"/open {c1}")
        assert s.state.conversation_id == c1 and "tin đầu tiên" in buf.getvalue()
        assert await s.handle("/open c_khong_co")
        assert "không có hội thoại" in buf.getvalue()
        buf.truncate(0)
        buf.seek(0)
        assert await s.handle("/history 1")
        assert "Đã giao việc." in buf.getvalue() and "tin đầu tiên" not in buf.getvalue()
        assert await s.handle("/help") and "/history" in buf.getvalue()
        assert await s.handle("/xyz") and "lệnh không rõ" in buf.getvalue()
        assert await s.handle("/quit") is False
    finally:
        await s.close()
    # phiên mới (vd mở lại terminal, hoặc TUI) mặc định nối vào hội thoại cli gần nhất + in lại tin trước
    s2, buf2 = session(hub_home)
    assert await s2.open()
    await s2.close()
    assert s2.state.conversation_id == c2 and "2 tin trước" in buf2.getvalue() and "hội thoại thứ hai" in buf2.getvalue()


async def test_manager_injection_rendered_as_data(env, hub_home):
    d = env
    await designate(d)
    d.script.hold_manager = False
    d.script.reply = EVIL
    s, buf = session(hub_home, color=True, new=True)
    assert await s.open()
    try:
        await s.send("thử")
        assert await s.wait_idle(10)
        out = buf.getvalue()
        assert "ghi đè" in out and "[link=http://x]y[/link]" in out
        for bad in ("\x1b]", "http://evil", "pwned", "‮", "​", "\x9b", "\x07", "\x1b[31mĐỎ", "\r"):
            assert bad not in out, bad
    finally:
        await s.close()


async def test_plain_mode_reads_stdin_lines(env, hub_home):
    d = env
    await designate(d)
    d.script.hold_manager = False
    s, buf = session(hub_home, new=True)
    assert await s.open()
    lines = iter(["chào bạn\n", "/history\n", ""])
    try:
        code = await repl.run_plain(s, timeout=10, readline=lambda: next(lines))
    finally:
        await s.close()
    assert code == 0
    out = buf.getvalue()
    assert out.count("Đã giao việc.") >= 2 and "\x1b[" not in out  # trả lời + lịch sử; không màu


async def test_tty_prompt_loop_with_pipe_input(env, hub_home):
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    d = env
    await designate(d)
    d.script.hold_manager = False
    s, buf = session(hub_home, new=True)
    assert await s.open()
    try:
        with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
            inp.send_text("chào từ tty\r")

            async def later():
                assert await until(lambda: s.state.conversation_id is not None and not s.state.busy and "Đã giao việc." in buf.getvalue())
                inp.send_text("/quit\r")

            t = asyncio.ensure_future(later())
            code = await asyncio.wait_for(repl.run_tty(s, hub_home.home), 15)
            await t
    finally:
        await s.close()
    assert code == 0
    assert "chào từ tty" in buf.getvalue()
    hist = hub_home.home / "cli_history"
    assert hist.exists() and (WIN or (hist.stat().st_mode & 0o777) == 0o600) and "chào từ tty" in hist.read_text(encoding="utf-8")


async def test_oneshot_cli_waits_via_events(env, hub_home, capsys):
    d = env
    await designate(d)
    d.script.hold_manager = False
    code = await asyncio.to_thread(cli.main, ["manager", "chat", "báo", "cáo", "--json"])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["reply"] == "Đã giao việc." and out["conversation_id"] and out["run_id"]
    # `cfharness chat "<tin>"` = cùng hành vi, nối vào hội thoại cli gần nhất
    code = await asyncio.to_thread(cli.main, ["chat", "tiếp", "nhé"])
    assert code == 0
    cap = capsys.readouterr()
    assert "Đã giao việc." in cap.out and "đang chờ điều phối viên" in cap.err
    convs = await AsyncHubClient(hub_home.socket).call("manager.conversations", {"channel": "cli"})
    assert len(convs) == 1 and convs[0]["messages"] == 4
    # REPL không hỗ trợ --json
    assert await asyncio.to_thread(cli.main, ["chat", "--json"]) == 1


# =========================================================================== kéo–thả đường dẫn + ảnh
def drag(p) -> str:
    """Chuỗi terminal dán khi kéo–thả `p`: macOS Terminal.app/iTerm escape dấu cách; Windows Terminal bọc nháy kép."""
    return f'"{p}"' if WIN else str(p).replace(" ", "\\ ")


PNG_1PX = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                        "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


def test_dragged_path_is_text_not_command(tmp_path):
    from cfharness.manager import attachments as A

    folder = tmp_path / "Dự án X"
    folder.mkdir()
    cmds = repl.COMMANDS
    assert A.is_command("/new", cmds) and A.is_command("/open mc_1", cmds)
    assert A.is_command("/neww", cmds)  # gõ nhầm lệnh → vẫn báo "lệnh không rõ"
    dragged = drag(folder)
    assert not A.is_command(dragged + " ", cmds)
    assert not A.is_command(f"'{folder}' xem giúp", cmds)
    assert not A.is_command("/khong/ton/tai/a", cmds)  # có `/` bên trong → chữ
    p = A.parse_input(f"{dragged} xem thư mục này")
    assert p.text == f'"{folder}" xem thư mục này' and p.paths == [str(folder)] and not p.images


def test_parse_input_images_from_drag_and_clipboard(tmp_path):
    from cfharness.manager import attachments as A

    img = tmp_path / "ảnh chụp.png"
    img.write_bytes(PNG_1PX)
    p = A.parse_input(f"{drag(img)} lỗi gì đây? [Ảnh #1] [Ảnh #9]", {1: A.Attachment("clipboard-1.png", PNG_1PX)})
    assert [a.name for a in p.images] == ["ảnh chụp.png", "clipboard-1.png"]
    assert p.text == "[ảnh: ảnh chụp.png] lỗi gì đây? [ảnh: clipboard-1.png] [Ảnh #9]"
    big = tmp_path / "big.png"
    big.write_bytes(PNG_1PX + b"\0" * (A.MAX_IMAGE_BYTES + 1))
    p = A.parse_input(str(big))
    assert not p.images and p.errors and "quá lớn" in p.errors[0]


def test_large_paste_collapses_to_marker_and_expands():
    from cfharness.manager import attachments as A

    body = '\r\ndreemShotMapping:\r\n{\r\n    "shotGroups": []\r\n}\r\n'
    s = repl.ChatSession(None, repl.Out(color=False))  # type: ignore[arg-type]
    assert s.paste_text("một dòng ngắn") == "một dòng ngắn" and not s.pasted_text
    m1 = s.paste_text(body)
    m2 = s.paste_text("x" * (A.PASTE_MAX_CHARS + 1))
    assert (m1, m2) == ("[Pasted text #1 +4 lines]", "[Pasted text #2 +1 line]")
    full = A.expand_pastes(f"xem {m1} và {m2} [Pasted text #9 +2 lines]", s.pasted_text)
    assert full == 'xem dreemShotMapping:\n{\n    "shotGroups": []\n} và ' + "x" * (A.PASTE_MAX_CHARS + 1) + " [Pasted text #9 +2 lines]"


async def test_send_folder_and_image_saved_for_manager(env, hub_home, tmp_path):
    d = env
    await designate(d)
    folder = tmp_path / "repo A"
    folder.mkdir()
    img = tmp_path / "loi.png"
    img.write_bytes(PNG_1PX)
    s, buf = session(hub_home, new=True)
    assert await s.open()
    try:
        assert await s.handle(drag(folder) + " làm việc ở đây")
        assert "lệnh không rõ" not in buf.getvalue()
        rid = s.state.active_run
        await wait_status(d, rid)
        assert f'"{folder}" làm việc ở đây' in d.hub.store.get_run(rid)["prompt"]
        d.hub.runs.runtime().release(rid)  # type: ignore[attr-defined]
        assert await s.wait_idle(10)
        s.pasted = {1: repl.A.Attachment("clipboard-1.png", PNG_1PX)}
        assert await s.handle(f"{img} và [Ảnh #1] — lỗi gì?")
        rid2 = s.state.active_run
        await wait_status(d, rid2)
        run = d.hub.store.get_run(rid2)
        files = sorted((d.hub.store.get_run(rid2)["cwd"] and __import__("pathlib").Path(run["cwd"]) / "attachments").iterdir())
        assert len(files) == 2 and all(f.read_bytes() == PNG_1PX and (WIN or (f.stat().st_mode & 0o777) == 0o600) for f in files)
        assert "Read tool" in run["prompt"] and all(f"attachments/{f.name}" in run["prompt"] for f in files)
        assert "📎 loi.png" in buf.getvalue()
        hist = await s.client.call("manager.history", {"conversation_id": s.state.conversation_id})
        assert "📎 2 ảnh" in [m for m in hist if m["role"] == "user"][-1]["text"]
        row = d.hub.store.conn.execute("SELECT data FROM audit_log WHERE kind='manager.chat' ORDER BY id DESC LIMIT 1").fetchone()
        data = json.loads(row["data"])
        assert data["params"]["images"][0]["b64_chars"] > 0 and "data_b64" not in row["data"]
        d.hub.runs.runtime().release(rid2)  # type: ignore[attr-defined]
        assert await s.wait_idle(10)
    finally:
        await s.close()


async def test_daemon_rejects_non_image_payload(env, hub_home):
    import base64

    d = env
    await designate(d)
    c = AsyncHubClient(hub_home.socket, channel="cli")
    for bad in ([{"name": "x.png", "data_b64": base64.b64encode(b"#!/bin/sh\nrm -rf ~").decode()}],
                [{"name": "x.png", "data_b64": "!!!"}],
                [{"name": "a", "data_b64": base64.b64encode(PNG_1PX).decode()}] * 5):
        with pytest.raises(Exception):
            await c.call("manager.chat", {"channel": "cli", "text": "x", "images": bad}, audit=True)
    assert d.hub.store.conn.execute("SELECT COUNT(*) FROM manager_messages").fetchone()[0] == 0


# =========================================================================== /search + /open <số>
async def test_search_and_open_result(env, hub_home):
    d = env
    await designate(d)
    d.script.hold_manager = False
    d.hub.agents.create({"id": "w", "name": "Worker"})
    d.hub.store.insert_run({"id": "r_w1", "agent_id": "w", "kind": "adhoc", "prompt": "kiểm tra kangaroo trên máy chủ " + EVIL,
                            "status": "completed", "queued_at": "2026-10-01T00:00:00Z", "session_id": "s_w1"})
    s, buf = session(hub_home, color=True, new=True)
    assert await s.open()
    try:
        await s.send("nhắc tôi về con kangaroo")
        assert await s.wait_idle(10)
        c1 = s.state.conversation_id
        assert await s.handle("/new")
        await s.send("chuyện khác hẳn")
        assert await s.wait_idle(10)
        c2 = s.state.conversation_id
        assert await s.handle("/search")
        assert "cần từ khoá" in buf.getvalue()
        buf.truncate(0)
        buf.seek(0)
        assert await s.handle("/search kangaroo")  # người thấy mọi luồng (hội thoại điều phối viên + run của agent khác)
        out = buf.getvalue()
        assert "Tìm" in out and "kangaroo" in out and c1 in out and "s_w1" in out
        for bad in ("\x1b]", "http://evil", "pwned", "‮", "​", "\x9b", "\x07"):
            assert bad not in out, bad
        kinds = {(t["thread"]["type"], t["thread"]["id"]): i for i, t in enumerate(s.search_results, 1)}
        n_conv, n_run = kinds[("conversation", c1)], kinds[("session", "s_w1")]
        assert s.search_results[n_conv - 1]["cli"] and not s.search_results[n_run - 1]["cli"]
        assert [c for c, _ in repl._arg_choices(s, "/open")] == [str(i) for i in range(1, len(s.search_results) + 1)]
        # /open <số> hội thoại cli → chuyển sang
        assert s.state.conversation_id == c2
        assert await s.handle(f"/open {n_conv}")
        assert s.state.conversation_id == c1
        # /open <số> luồng của agent khác → đoạn transcript quanh tin khớp, chỉ xem (không đổi hội thoại)
        buf.truncate(0)
        buf.seek(0)
        assert await s.handle(f"/open {n_run}")
        out = buf.getvalue()
        assert s.state.conversation_id == c1
        assert "chỉ xem" in out and "kiểm tra kangaroo" in out and "/attach r_w1" in out
        for bad in ("\x1b]", "http://evil", "pwned", "‮", "\x9b", "\x07"):
            assert bad not in out, bad
        assert await s.handle("/open 99") and "không có kết quả số 99" in buf.getvalue()
        assert await s.handle("/help") and "/search" in buf.getvalue()
    finally:
        await s.close()


# =========================================================================== lệnh trực tiếp @agent / @team (plan-mention-direct, PR3)
def test_mention_of_only_at_start_with_body():
    assert V.mention_of("@nghien-cuu tóm tắt 3 PR") == ("@nghien-cuu", None, "nghien-cuu")
    assert V.mention_of("  @team:web-dev thêm nút\ndòng 2") == ("@team:web-dev", "team", "web-dev")
    assert V.mention_of("@Agent:Boss2 làm") == ("@Agent:Boss2", "agent", "boss2")
    for no in ("hỏi @nghien-cuu xem", "@nghien-cuu", "@nghien-cuu   ", "\\@nghien-cuu làm", "@-x làm", "email a@b.c"):
        assert V.mention_of(no) is None, no


def test_mention_entries_sanitize_and_filter():
    res = {"agents": [{"kind": "agent", "id": "nghien-cuu", "name": "Nghiên cứu " + EVIL, "desc": EVIL, "state": "running", "running": 2,
                       "insert": "@evil\x1b[31m "},
                      {"id": "nghiep-vu", "name": "Nghiệp vụ", "desc": "xử lý hồ sơ", "state": "paused", "disabled": True, "reason": "agent tạm dừng"},
                      {"id": "BAD ID; rm -rf /", "name": "x"}, {"id": "\x1b[2Jx"}, "rác"],
           "teams": [{"id": "web-dev", "name": "Web dev", "desc": "giao diện", "members": 3, "state": "estop", "disabled": True, "reason": "team ESTOP"},
                     {"id": "nghien-cuu", "name": "Nhóm NC", "state": "ok"}]}
    es = V.mention_entries(res)
    assert [(e["kind"], e["id"]) for e in es] == [("team", "web-dev"), ("team", "nghien-cuu"), ("agent", "nghien-cuu"), ("agent", "nghiep-vu")]
    ins = {(e["kind"], e["id"]): e["insert"] for e in es}
    assert ins[("team", "web-dev")] == "@team:web-dev " and ins[("agent", "nghiep-vu")] == "@nghiep-vu "  # không tin chuỗi chèn lạ
    assert ins[("agent", "nghien-cuu")] == "@agent:nghien-cuu "  # trùng id một team → tiền tố rõ (daemon từ chối `@x` mơ hồ)
    for e in es:
        blob = " ".join(str(v) for v in e.values()) + V.mention_meta(e)
        for bad in ("\x1b", "\x07", "\x9b", "\n", "‮", "http://evil"):
            assert bad not in blob, (bad, e)
    assert "đang chạy 2" in V.mention_meta(es[2]) and V.mention_meta(es[3]) == "⊘ agent tạm dừng"
    assert [e["id"] for e in V.filter_mentions(es, "nghien")] == ["nghien-cuu", "nghien-cuu"]
    assert [(e["kind"], e["id"]) for e in V.filter_mentions(es, "team:")] == [("team", "web-dev"), ("team", "nghien-cuu")]
    assert [e["id"] for e in V.filter_mentions(es, "ho so")] == ["nghiep-vu"]  # mô tả, gấp dấu
    assert V.filter_mentions(es, "zzz") == []
    assert V.mention_entries(None) == [] and V.mention_entries({"agents": "x"}) == []


def test_snapshot_fallback_skips_manager_and_disables_paused():
    rows = [{"id": "boss", "name": "Điều phối", "status": "idle"}, {"id": "w1", "name": "W", "status": "working", "role": "coder " + EVIL},
            {"id": "w2", "name": "W2", "status": "paused"}]
    es = V.snapshot_mentions(rows, "boss")
    assert [(e["id"], e["state"], e["disabled"]) for e in es] == [("w1", "running", False), ("w2", "paused", True)]
    assert "\x1b" not in es[0]["desc"] and es[1]["reason"]


def test_direct_response_and_notify_rendering():
    from rich.console import Console

    st = V.ChatState("boss", "c1")
    out = st.sent({"conversation_id": "c1", "run_id": "r_a", "direct": {"kind": "agent", "target": "nghien-cuu", "run_id": "r_a",
                                                                       "task_id": None, "mode": "continue"}}, "@nghien-cuu tiếp")
    assert not st.busy and st.active_run is None and "r_a" not in st.runs  # điều phối viên không chạy; run agent không thuộc hội thoại
    assert out == [{"kind": "direct", "text": "đã giao trực tiếp cho nghien-cuu · tiếp phiên trước · run r_a", "target": "nghien-cuu",
                    "mode": "continue"}]
    ev = {"type": "manager.reply", "payload": {"conversation_id": "c1", "kind": "notify", "notify_kind": "direct_started", "direct": True,
                                               "agent_id": "nghien-cuu", "run_id": "r_a", "text": "▶ Đã giao"}}
    assert st.apply(ev) == []  # đã in dòng phản hồi cho chính lệnh này
    done = st.apply({**ev, "payload": {**ev["payload"], "notify_kind": "direct_done", "text": "Tóm tắt: " + EVIL}})
    assert done[0]["kind"] == "notify" and done[0]["notify_kind"] == "direct_done" and done[0]["target"] == "nghien-cuu"
    team = st.sent({"conversation_id": "c1", "run_id": None, "direct": {"kind": "team", "target": "web-dev", "task_id": "t_1", "mode": "new"}}, "x")
    assert team[0]["text"] == "đã giao trực tiếp cho team:web-dev · lượt mới · task t_1"
    tw = st.apply({"type": "manager.reply", "payload": {"conversation_id": "c1", "kind": "notify", "notify_kind": "direct_waiting",
                                                        "team_id": "web-dev", "task_id": "t_2", "text": "cần duyệt"}})
    assert tw[0]["target"] == "team:web-dev"
    items = [{"kind": "user", "text": "@nghien-cuu " + EVIL}, out[0], done[0], tw[0],
             {"kind": "notify", "notify_kind": "direct_failed", "target": "x", "text": EVIL}]
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=True, color_system="truecolor", width=200, markup=False, highlight=False)
    for it in items:
        con.print(V.render(it))
    s = buf.getvalue()
    for bad in ("\x1b]", "http://evil", "‮", "\x9b", "\x07", "\x1b[31mĐỎ", "pwned"):
        assert bad not in s, bad
    plain = io.StringIO()
    pc = Console(file=plain, width=200, markup=False, highlight=False, no_color=True)
    for it in items:
        pc.print(V.render(it))
    p = plain.getvalue()
    assert "→ giao trực tiếp nghien-cuu" in p and "@nghien-cuu Abấm" in p and "✓ Xong — nghien-cuu" in p
    assert "⏸ Cần bạn duyệt — team:web-dev" in p and "✗ Không xong — x" in p and "[bold]B[/bold]" in p
    # lịch sử: dòng notify có notify_kind → vẫn vẽ kiểu lệnh trực tiếp
    h = V.history_items([{"role": "notify", "text": "xong", "notify_kind": "direct_done", "agent_id": "a1", "run_id": "r9"}])
    assert h[0]["notify_kind"] == "direct_done" and h[0]["target"] == "a1"


def test_candidates_note():
    t = V.candidates_text("không có agent/team 'ngh'", {"candidates": [{"kind": "agent", "id": "nghien-cuu", "insert": "@nghien-cuu "},
                                                                     {"kind": "team", "id": "nghiep-vu"}, {"kind": "agent", "id": "\x1b[31mx"}]})
    assert t == "chưa giao: không có agent/team 'ngh' — ý bạn là: @nghien-cuu, @team:nghiep-vu"
    assert V.candidates_text("x", None) is None and V.candidates_text("x", {"candidates": "a"}) is None
    assert "/new" in V.help_text().plain and "@team:<team> <việc>" in V.help_text().plain


async def test_mention_completion_rpc_and_fallback(env, hub_home):
    d = env
    await designate(d)
    d.hub.agents.create({"id": "nghien-cuu", "name": "Nghiên cứu", "role": "research", "model": "haiku"})
    d.hub.agents.create({"id": "nghiep-vu", "name": "Nghiệp vụ", "role": "ops", "model": "haiku"})
    d.hub.agents.set_paused("nghiep-vu", True)
    # 1) daemon chưa có `manager.mentions` (PR1 chưa vào) → dự phòng ảnh chụp agent; không gọi lại RPC
    d.methods.pop("manager.mentions", None)
    s, _ = session(hub_home, new=True)
    assert await s.open()
    try:
        got = await s.load_mentions("ngh")
        assert s._mention_rpc is False
        assert [(e["id"], e["disabled"]) for e in got] == [("nghien-cuu", False), ("nghiep-vu", True)]
        assert "boss" not in [e["id"] for e in await s.load_mentions("")]  # điều phối viên không có trong danh sách
        comp = repl._mention_completions(s, "ngh")
        assert comp[0][:2] == ("@nghien-cuu ", "@nghien-cuu")
        assert comp[1][0] == "@ngh" and "⊘" in comp[1][2]  # mục tạm dừng: chọn cũng không chèn đích
    finally:
        await s.close()
    # 2) có RPC → dùng kết quả của daemon (mô tả độc hại đã làm sạch), cache theo chuỗi tìm
    calls: list[dict] = []

    def mentions(p):
        calls.append({k: v for k, v in (p or {}).items() if not k.startswith("_")})
        return {"agents": [{"kind": "agent", "id": "nghien-cuu", "name": "Nghiên cứu", "desc": EVIL, "state": "idle", "running": 0,
                            "disabled": False, "reason": None, "insert": "@nghien-cuu "}],
                "teams": [{"kind": "team", "id": "web-dev", "name": "Web", "desc": "", "members": 2, "state": "estop", "disabled": True,
                           "reason": "team ESTOP", "insert": "@team:web-dev "}]}

    d.methods["manager.mentions"] = mentions
    s, _ = session(hub_home, new=True)
    assert await s.open()
    try:
        assert await until(lambda: any(c.get("q") == "" for c in calls))  # nạp sẵn lúc mở phiên
        got = await s.load_mentions("")
        assert calls[-1] == {"q": "", "limit": repl.MENTION_LIMIT}
        assert [(e["kind"], e["id"]) for e in got] == [("team", "web-dev"), ("agent", "nghien-cuu")]
        await asyncio.sleep(0.1)
        n = len(calls)
        comp = repl._mention_completions(s, "")
        assert comp[0] == ("@", "@team:web-dev ⊘", "⊘ team ESTOP") and comp[1][0] == "@nghien-cuu "
        for _, disp, meta in comp:
            assert "\x1b" not in disp + meta and "http://evil" not in meta and "\x07" not in meta
        repl._mention_completions(s, "")
        await asyncio.sleep(0.1)
        assert len(calls) == n, calls  # cache còn hạn → không gọi lại daemon mỗi phím
    finally:
        await s.close()


async def test_send_direct_shows_hub_line_and_candidates(env, hub_home):
    from cfharness.errors import Conflict

    d = env
    await designate(d)
    real_chat = d.methods["manager.chat"]
    sent: list[dict] = []

    def chat(p):
        text = str((p or {}).get("text") or "")
        if text.startswith("@ngh "):
            raise Conflict("không có agent/team 'ngh'", data={"candidates": [{"kind": "agent", "id": "nghien-cuu", "insert": "@nghien-cuu "}]})
        if text.startswith("@nghien-cuu"):
            sent.append(dict(p))
            cid = p.get("conversation_id") or "conv_direct"
            return {"conversation_id": cid, "run_id": "r_direct", "workstream_id": None,
                    "direct": {"kind": "agent", "target": "nghien-cuu", "run_id": "r_direct", "task_id": None, "mode": "new"}}
        return real_chat(p)

    d.methods["manager.chat"] = chat
    s, buf = session(hub_home, new=True)
    assert await s.open()
    try:
        await s.send("@ngh làm gì đó")
        assert "chưa giao: không có agent/team 'ngh' — ý bạn là: @nghien-cuu" in buf.getvalue()
        res = await s.send("@nghien-cuu tóm tắt 3 PR")
        assert res and res["direct"]["mode"] == "new" and not s.state.busy and s.state.conversation_id == "conv_direct"
        assert sent[0]["text"] == "@nghien-cuu tóm tắt 3 PR" and "direct_new" not in sent[0]
        out = buf.getvalue()
        assert "→ giao trực tiếp nghien-cuu" in out and "đã giao trực tiếp cho nghien-cuu · lượt mới · run r_direct" in out
        d.hub.publish(make_event("manager.reply", "boss", {"conversation_id": "conv_direct", "kind": "notify", "notify_kind": "direct_done",
                                                           "direct": True, "agent_id": "nghien-cuu", "run_id": "r_direct", "text": "Đã tóm tắt."}))
        assert await until(lambda: "✓ Xong — nghien-cuu" in buf.getvalue() and "Đã tóm tắt." in buf.getvalue())
        assert not s.state.busy
    finally:
        await s.close()
