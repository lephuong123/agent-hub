"""Slack 2 chiều — Socket Mode + duyệt bằng nút + lệnh /cfh + trả lời trong thread. Slack GIẢ cục bộ (tests/slack_fake.py),
daemon IN-PROCESS (`Daemon` + FakeRuntime), không gọi Slack/claude thật."""

from __future__ import annotations

import asyncio
import time

import pytest
import yaml

from cfharness import auth
from cfharness.chat.slack import render
from cfharness.daemon import Daemon
from cfharness.errors import BLOCKED
from cfharness.guard.classifier import GuardContext, classify
from cfharness.runtime import FakeRuntime

from slack_fake import APP_TOKEN, BOT_TOKEN, TEAM, FakeSlack

BOSS, OTHER, STRANGER = "U0BOSS001", "U0OTHER01", "U0STRANGE"
DM_BOSS, DM_OTHER, DM_STRANGER = "D0BOSS001", "D0OTHER01", "D0STRANGE"


async def until(fn, timeout: float = 10.0, step: float = 0.02):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        v = fn()
        if v:
            return v
        await asyncio.sleep(step)
    raise AssertionError("hết giờ chờ điều kiện")


@pytest.fixture
def sk():
    f = FakeSlack()
    yield f
    f.close()


async def stop(d: Daemon) -> None:
    if not getattr(d, "_stopped", False):
        d._stopped = True  # type: ignore[attr-defined]
        rt = getattr(d, "_rt", None)
        if rt is not None and hasattr(rt, "release"):
            rt.release()
        await asyncio.wait_for(d.hub.stop(), 15)


@pytest.fixture
async def make(hub_home, sk):
    daemons: list[Daemon] = []

    async def _m(*, users=(BOSS,), chats=(DM_BOSS,), token=True, interactive=True, runtime=None, sl_cfg=None, cfg=None, connect=True):
        c = {"guard": {"git_probe": False},
             "notify": {"slack": {"api_base": sk.url, "interactive": interactive, "idle_check_s": 0.05, "backoff_base_s": 0.05,
                                  "team_id": TEAM, "allowed_chat_ids": list(chats), "allowed_user_ids": list(users), **(sl_cfg or {})}}}
        c.update(cfg or {})
        hub_home.config.write_text(yaml.safe_dump(c))
        rt = runtime or FakeRuntime()
        d = Daemon(hub_home, runtime=rt)
        d._rt = rt  # type: ignore[attr-defined]
        if token:
            d.hub.secrets.set("SLACK_BOT_TOKEN", BOT_TOKEN)
            d.hub.secrets.set("SLACK_APP_TOKEN", APP_TOKEN)
        d.hub.start()
        daemons.append(d)
        _BOTS.append(d.hub.slack)
        sk.hubs.append(d.hub)
        if token and interactive and connect:
            await until(lambda: d.hub.slack.info.get("polling") and sk.connected())
        return d

    yield _m
    _BOTS.clear()
    for d in daemons:
        try:
            await stop(d)
        except Exception:
            pass


async def rpc(d: Daemon, method: str, params: dict | None = None):
    resp = await d._dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    if "error" in resp:
        raise AssertionError(resp["error"])
    return resp["result"]


_BOTS: list = []  # bot Slack của các daemon test đang chạy (deliver chờ hàng đợi của chúng xử lý xong)


def _idle() -> bool:
    return all(b._inbox is None or b._inbox._unfinished_tasks == 0 for b in _BOTS)  # type: ignore[attr-defined]


async def deliver(sk: FakeSlack, eid: str) -> None:
    """ACK tới TRƯỚC khi xử lý → chờ worker tiêu hết hàng đợi (không ngủ cố định: máy tải nặng thì chậm hơn), rồi chờ thêm chút
    cho tác vụ nền do handler sinh (gửi tin…)."""
    await until(lambda: sk.acked(eid))
    await asyncio.sleep(0.05)
    await until(_idle, timeout=20)
    await asyncio.sleep(0.1)


def texts(sk: FakeSlack, ch: str) -> list[str]:
    return [sk.text_of(m) for m in sk.sent(ch)]


def open_approval(d: Daemon, run_id: str, *, klass: str = "file", cmd: str = "rm -rf dummy", fp: str = "fp1"):
    run = d.hub.store.get_run(run_id)
    return d.hub.approvals.open(run, tool_name="Bash", tool_input={"command": cmd}, tool_use_id="t1", fingerprint=fp,
                                verdict={"klass": klass, "rule": "delete_not_run_created", "verdict": "destructive", "reason": "rm -r thư mục có sẵn",
                                         "protected_id": None}, channel="hook")


async def held_run(d: Daemon, agent: str = "coder") -> str:
    d.hub.agents.create({"id": agent, "name": agent})
    r = d.hub.runs.submit(agent, "làm việc")
    await until(lambda: d.hub.store.get_run(r["id"])["status"] == "running")
    return r["id"]


def approval_msg(sk: FakeSlack, ch: str, aid: str) -> dict:
    m = sk.msg_for(ch, aid)  # tin gọn không in id → tra qua nút
    assert m is not None
    return m


# ============================================================================ render (mrkdwn injection)
def test_render_escapes_and_keeps_agent_inside_code():
    md = render.html_to_mrkdwn("<b>[cfharness] Yêu cầu ap_1</b>\n<pre>" + render.escape("<!channel> <@U1> <http://x|bấm> ```thoát``` *đậm*") + "</pre>")
    assert "<!channel>" not in md and "<@U1>" not in md and "<http" not in md
    assert "&lt;!channel&gt;" in md
    body = md.split("```\n", 1)[1].rsplit("\n```", 1)[0]
    assert "```" not in body  # agent không đóng được khối mã
    plain = render.message("a <!here> & b")
    assert "<!here>" not in plain["blocks"][0]["text"]["text"] and plain["blocks"][0]["text"]["verbatim"] is True


def test_render_agent_quote_links_clickable_but_safe():
    """Trả lời điều phối viên (`<blockquote>`): trích dẫn gọn, markdown nhẹ, link http(s) bấm được; không ping kênh, `<@…>` sai dạng ID không thành mention, không giả đích link."""
    from cfharness.notify.telegram import esc
    body = ("## Kết quả\n- Xem https://app.example.io/a?x=1&y=2. rồi [PR #57](https://github.com/o/r/pull/57)\n"
            "- giả: [https://good.com](https://evil.com) <!channel> <@U1> <http://x|bấm> javascript:alert(1)\n"
            "```\ncode https://no.link `x`\n```\n**xong**")
    m = render.message(f"<b>📣 Điều phối viên báo</b>\n<blockquote>{esc(body)}</blockquote>\n<small>↩ Tag bot để nói tiếp</small>", html=True)
    sec = m["blocks"][0]["text"]["text"]
    assert m["blocks"][-1]["type"] == "context" and m["blocks"][-1]["elements"][0]["text"] == "↩ Tag bot để nói tiếp"
    assert sec.startswith("*📣 Điều phối viên báo*\n> *Kết quả*\n> • Xem <https://app.example.io/a?x=1&amp;y=2>. rồi")
    assert "<https://github.com/o/r/pull/57|PR #57>" in sec
    assert "<https://evil.com>" in sec and "|https://good.com" not in sec  # nhãn trông như URL → hiện URL thật
    assert "<!channel>" not in sec and "<@U1>" not in sec and "<http://x|" not in sec and "<javascript" not in sec
    assert "> code https://no.link ˋxˋ" in sec and sec.endswith("> *xong*")  # trong khối mã: không link, không thoát được
    assert all(ln.startswith(">") for ln in sec.split("\n")[1:])  # mọi dòng agent nằm trong trích dẫn


def test_render_agent_quote_user_mention_pings():
    """Điều phối viên tag được MỘT người (`<@U…>` đúng dạng ID) — không broadcast, không nhãn giả, không trong code."""
    from cfharness.notify.telegram import esc
    body = ("<@U03KMLH8XNV> anh review giúp em PR\n"
            "- khác: <@W0ABCDEF12> <!channel> <!here> <!subteam^S0ABCDEF12> <@U03KMLH8XNV|sếp> <@u03kmlh8xnv>\n"
            "- `<@U03KMLH8XNV>`\n```\n<@U03KMLH8XNV>\n```")
    sec = render.message(f"<b>📣 Điều phối viên báo</b>\n<blockquote>{esc(body)}</blockquote>", html=True)["blocks"][0]["text"]["text"]
    assert "\n> <@U03KMLH8XNV> anh review giúp em PR\n" in sec and "<@W0ABCDEF12>" in sec
    assert "<!channel>" not in sec and "<!here>" not in sec and "<!subteam" not in sec
    assert "<@U03KMLH8XNV|" not in sec and "<@u03" not in sec
    assert "> • `&lt;@U03KMLH8XNV&gt;`" in sec and "> &lt;@U03KMLH8XNV&gt;" in sec  # trong code: không ping


def test_render_splits_long_quote_keeps_quote():
    from cfharness.notify.telegram import esc
    body = "```\n" + "\n".join(f"dòng {i} " + "x" * 80 for i in range(120)) + "\n```"
    parts = render.split_sections(render.to_mrkdwn(f"<blockquote>{esc(body)}</blockquote>", html=True))
    assert len(parts) > 1 and all(len(p) <= 3000 for p in parts)
    assert all(ln.startswith(">") for p in parts for ln in p.split("\n"))


def test_render_splits_long_code_block():
    md = "<pre>" + "\n".join(f"dòng {i} " + "x" * 80 for i in range(120)) + "</pre>"
    parts = render.split_sections(render.html_to_mrkdwn(md))
    assert len(parts) > 1 and all(len(p) <= 3000 for p in parts)
    assert all(p.count("```") % 2 == 0 for p in parts)  # mỗi đoạn tự đóng khối mã


def test_render_agent_quote_table_italic_hr():
    """P1-9 (chat/mdconv.py): bảng không còn `|` thô, `*nghiêng*` → `_nghiêng_` (không thành đậm), `---` bỏ."""
    from cfharness.notify.telegram import esc
    body = ("Một chữ *nghiêng* và **đậm**.\n\n---\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n"
            "| Dịch vụ | Trạng thái | Ghi chú | Chủ |\n|---|---|---|---|\n| web | chạy | ổn | Phương |")
    sec = render.message(f"<b>💬 Điều phối viên</b>\n<blockquote>{esc(body)}</blockquote>", html=True)["blocks"][0]["text"]["text"]
    assert "> Một chữ _nghiêng_ và *đậm*." in sec and "---" not in sec and "|" not in sec
    assert "> ```\n> A  B\n> ─  ─\n> 1  2\n> ```" in sec and "> • *web*: Trạng thái: chạy · Ghi chú: ổn · Chủ: Phương" in sec
    assert all(ln.startswith(">") for ln in sec.split("\n")[1:])


def test_manager_reply_fence_across_messages_reopened(hub_home):
    """P1-9: trả lời dài chia TRƯỚC khi render theo khối markdown — khối mã vắt qua hai tin được đóng ở tin trước và mở lại ở tin sau
    (trước đây cắt cứng 3500 ký tự → tin sau mất khối mã, ``` lệch)."""
    from cfharness.hub import Hub

    h = Hub(hub_home, runtime=FakeRuntime())
    code = "\n".join(f"buoc_{i} = chay('việc số {i}')  # ghi chú" for i in range(200))
    md = "Kế hoạch:\n\n```python\n" + code + "\n```\n\nXong."
    one = h.slack.manager.format_reply(md, agent=None, chat="D1")  # B4 plan-reply-ux: mặc định document → MỘT tin (khối đầu) + tệp .md
    assert len(one) == 1 and "tệp .md đính kèm" in one[0]
    body = render.message(one[0], html=True)
    assert "\n".join(b["text"]["text"] for b in body["blocks"] if b["type"] == "section").count("```") % 2 == 0
    h.config.set("chat.long_reply", "split")  # hành vi cũ: nhiều tin "i/n"
    msgs = h.slack.manager.format_reply(md, agent=None, chat="D1")
    assert len(msgs) >= 2
    for m in msgs:
        body = render.message(m, html=True)
        text = "\n".join(b["text"]["text"] for b in body["blocks"] if b["type"] == "section")
        assert "buoc_" in text and text.count("```") % 2 == 0
        assert all(ln.startswith(">") for ln in text.split("\n")[1:])  # chữ agent luôn trong trích dẫn
    h.store.close()


# ============================================================================ cổng người
async def test_silent_when_not_configured(make, sk):
    d = await make(token=False)
    await asyncio.sleep(0.3)
    assert not d.hub.slack.info["polling"] and sk.calls == []


async def test_silent_when_interactive_off(make, sk):
    d = await make(interactive=False)  # có token nhưng chưa bật 2 chiều (chế độ webhook một chiều cũ)
    await asyncio.sleep(0.3)
    assert not d.hub.slack.info["polling"] and sk.calls_of("apps.connections.open") == []


async def test_slack_caller_gate(make):
    d = await make(users=(BOSS,), chats=(DM_BOSS, "C0TEAM001"), sl_cfg={"allow_channels": False})
    assert auth.slack_caller(d.hub, DM_BOSS, BOSS).human
    assert not auth.slack_caller(d.hub, DM_BOSS, STRANGER).human  # người lạ trong DM (không thể với DM thật) vẫn không phải người
    assert not auth.slack_caller(d.hub, DM_STRANGER, BOSS).human
    assert not auth.slack_caller(d.hub, "C0TEAM001", BOSS).human  # kênh chung chưa bật allow_channels
    assert not auth.slack_caller(d.hub, "C0OTHER01", BOSS).human
    resp = await d.call_as(auth.slack_caller(d.hub, DM_STRANGER, STRANGER), "estop.set", {"on": True})
    assert resp["error"]["code"] == BLOCKED


async def test_slack_defaults_channels_on_reaction(make):
    """Mặc định (v0.2.3): tag bot trong kênh chung bật — vẫn chỉ người ∈ allowed_user_ids; báo bận bằng reaction ⏳."""
    d = await make(users=(BOSS,), chats=(DM_BOSS,))
    assert d.hub.config.get("notify.slack.allow_channels") is True
    assert d.hub.config.get("notify.slack.busy_indicator") == "reaction"
    assert d.hub.config.get("notify.slack.channel_root_posts") is False
    # tệp gửi vào: mặc định = trần cứng 10 MB của manager.chat (PDF/Office thường > 1 MB)
    assert d.hub.config.get("notify.slack.document_max_bytes") == 10 * 1024 * 1024
    assert d.hub.config.get("notify.telegram.document_max_bytes") == 10 * 1024 * 1024
    assert d.hub.slack.media.doc_cap() == 10 * 1024 * 1024
    assert auth.slack_caller(d.hub, "C0TEAM001", BOSS).human
    assert not auth.slack_caller(d.hub, "C0TEAM001", STRANGER).human


async def test_stranger_ignored_and_audited(make, sk):
    d = await make()
    await deliver(sk, sk.user_message(DM_STRANGER, STRANGER, "chào"))
    await deliver(sk, sk.slash(STRANGER, "trangthai"))
    assert sk.sent(DM_STRANGER) == []
    kinds = [a["kind"] for a in d.hub.audit.query(limit=50)]
    assert "slack.ignored" in kinds


async def test_other_workspace_ignored(make, sk):
    await make()
    await deliver(sk, sk.user_message(DM_BOSS, BOSS, "/cfh trangthai", team="T0EVIL001"))
    await deliver(sk, sk.slash(BOSS, "trangthai", team="T0EVIL001"))
    assert sk.sent(DM_BOSS) == []


def test_agent_cannot_run_slack_cli(hub_home):
    from cfharness.guard.policy import PolicyStore

    ctx = GuardContext(hub_home.home, PolicyStore(hub_home.home).load(), hub_socket=str(hub_home.socket), git_probe=False)
    v = classify("Bash", {"command": "cfharness notify slack allow D0EVIL001 --user-id U0EVIL001"}, ctx)
    assert v.forbidden, v


# ============================================================================ lệnh
async def test_slash_status_goes_to_dm(make, sk):
    await make()
    eid = sk.slash(BOSS, "trangthai")
    await deliver(sk, eid)
    out = texts(sk, DM_BOSS)
    assert any("ESTOP" in t for t in out)
    await deliver(sk, sk.slash(BOSS, "khonglenh"))
    assert any("Không có lệnh /cfh khonglenh" in t for t in texts(sk, DM_BOSS))


async def test_estop_on_off_two_step(make, sk):
    d = await make()
    await deliver(sk, sk.slash(BOSS, "estop on bảo trì"))
    assert d.hub.runs.estop.get("on")
    audit = [a for a in d.hub.audit.query(kind="estop.set", limit=5)]
    assert audit and audit[0]["channel"] == f"slack:{DM_BOSS}"
    await deliver(sk, sk.slash(BOSS, "estop off"))
    m = sk.sent(DM_BOSS)[-1]
    btn = next(b for b in sk.buttons(m) if "TẮT" in b["text"]["text"])
    await deliver(sk, sk.press(DM_BOSS, BOSS, btn["value"], m["_ts"]))
    assert d.hub.runs.estop.get("on") is not True


async def test_schedules_pause_resume_buttons(make, sk):
    """/cfh lich: nút ở tin riêng (nhãn chỉ id); tạm dừng một chạm, bật lại 2 bước — audit kênh slack."""
    d = await make()
    d.hub.agents.create({"id": "coder", "name": "Coder"})
    s = d.hub.schedules.create({"kind": "agent", "target": "coder", "expr": "daily 08:00", "prompt": "x", "name": "Tóm tắt sáng"})
    await deliver(sk, sk.slash(BOSS, "lich"))
    m = sk.sent(DM_BOSS)[-1]
    btn = next(b for b in sk.buttons(m) if s["id"] in b["text"]["text"])
    assert "Tóm tắt sáng" not in sk.text_of(m)
    await deliver(sk, sk.press(DM_BOSS, BOSS, btn["value"], m["_ts"]))
    assert d.hub.schedules.get(s["id"])["status"] == "paused"
    assert d.hub.audit.query(kind="schedule.pause")[0]["channel"] == f"slack:{DM_BOSS}"
    await deliver(sk, sk.slash(BOSS, "lich"))
    m = sk.sent(DM_BOSS)[-1]
    btn = next(b for b in sk.buttons(m) if "Bật lại" in b["text"]["text"])
    await deliver(sk, sk.press(DM_BOSS, BOSS, btn["value"], m["_ts"]))
    assert d.hub.schedules.get(s["id"])["status"] == "paused"  # bước 1 chỉ hỏi
    upd = sk.calls_of("chat.update")[-1]
    ok = next(b for b in sk.buttons(upd) if b["text"]["text"] == "Xác nhận BẬT LẠI")
    await deliver(sk, sk.press(DM_BOSS, BOSS, ok["value"], m["_ts"]))
    assert d.hub.schedules.get(s["id"])["status"] == "active"


async def test_systems_job_buttons_two_steps(make, sk, tmp_path):
    """/cfh hethong: nút ở tin riêng (nhãn chỉ label job); thao tác job 2 bước — audit kênh slack."""
    from test_systems import attach_world, make_world

    d = await make()
    w = make_world(tmp_path)
    attach_world(d.hub, w)
    d.hub.systems.scan(apply=True)
    await deliver(sk, sk.slash(BOSS, "hethong"))
    m = sk.sent(DM_BOSS)[-1]
    btn = next(b for b in sk.buttons(m) if b["text"]["text"] == "🔄 Khởi động lại com.vn2.web")
    assert "Việc nhóm 2" not in sk.text_of(m)
    await deliver(sk, sk.press(DM_BOSS, BOSS, btn["value"], m["_ts"]))
    assert w["fake"].loaded["com.vn2.web"] == 811  # bước 1 chỉ hỏi
    upd = sk.calls_of("chat.update")[-1]
    ok = next(b for b in sk.buttons(upd) if b["text"]["text"] == "Xác nhận KHỞI ĐỘNG LẠI")
    await deliver(sk, sk.press(DM_BOSS, BOSS, ok["value"], m["_ts"]))
    assert w["fake"].loaded["com.vn2.web"] == 5151
    assert d.hub.audit.query(kind="system.job")[0]["channel"] == f"slack:{DM_BOSS}"


# ============================================================================ duyệt bằng nút
async def test_approval_buttons_two_step(make, sk):
    d = await make(runtime=FakeRuntime(hold=True))
    rid = await held_run(d)
    ap = open_approval(d, rid)
    await until(lambda: any(sk.buttons(m) for m in sk.sent(DM_BOSS)))
    msgs = sk.sent(DM_BOSS)
    content = next(m for m in msgs if not sk.buttons(m))
    assert "rm -rf dummy" in sk.text_of(content) and "```" in sk.text_of(content)
    sysmsg = approval_msg(sk, DM_BOSS, ap["id"])
    assert sysmsg.get("thread_ts")  # tin có nút nằm trong thread của tin nội dung (WT-8)
    assert "rm -rf dummy" not in sk.text_of(sysmsg)
    allow = next(b for b in sk.buttons(sysmsg) if b["text"]["text"] == "Cho phép")
    ts = sysmsg["_ts"]
    await deliver(sk, sk.press(DM_BOSS, BOSS, allow["value"], ts))
    upd = sk.calls_of("chat.update")[-1]
    assert upd["ts"] == ts and "Chắc chắn cho phép" in sk.text_of(upd)
    confirm = next(b for b in sk.buttons(upd) if b["text"]["text"] == "Xác nhận CHO PHÉP")
    await deliver(sk, sk.press(DM_BOSS, BOSS, confirm["value"], ts))
    row = d.hub.approvals.get(ap["id"])
    assert row["status"] == "allowed" and row.get("resolved_channel") == f"slack:{DM_BOSS}"


async def test_buttons_reject_forged_reused_and_stranger(make, sk):
    d = await make(users=(BOSS, OTHER), chats=(DM_BOSS, DM_OTHER), runtime=FakeRuntime(hold=True))
    rid = await held_run(d)
    ap = open_approval(d, rid)
    await until(lambda: any(sk.buttons(m) for m in sk.sent(DM_BOSS)))
    deny = next(b for b in sk.buttons(approval_msg(sk, DM_BOSS, ap["id"])) if b["text"]["text"] == "Từ chối")
    # bịa / sai chữ ký / nút của DM người khác
    await deliver(sk, sk.press(DM_BOSS, BOSS, "v1.bịa.0000000000000000", "1"))
    v1, nonce, sig = deny["value"].split(".")
    await deliver(sk, sk.press(DM_BOSS, BOSS, f"v1.{nonce}.{'0' * 16}", "1"))
    await deliver(sk, sk.press(DM_OTHER, OTHER, deny["value"], "1"))
    await deliver(sk, sk.press(DM_BOSS, STRANGER, deny["value"], "1"))  # người lạ bấm: không tiêu nút
    assert d.hub.approvals.get(ap["id"])["status"] in ("open", "waiting_human")
    reasons = [a["data"].get("reason") for a in d.hub.audit.query(kind="slack.callback_rejected", limit=20)]
    assert {"malformed", "unknown_or_used", "bad_signature", "wrong_chat"} & set(reasons)
    await deliver(sk, sk.press(DM_BOSS, BOSS, deny["value"], "1"))
    assert d.hub.approvals.get(ap["id"])["status"] == "denied"
    await deliver(sk, sk.press(DM_BOSS, BOSS, deny["value"], "1"))  # bấm lại
    assert any("đã dùng" in str(p.get("text")) for p in sk.calls_of("chat.postEphemeral"))


async def test_resolved_elsewhere_clears_buttons(make, sk):
    d = await make(runtime=FakeRuntime(hold=True))
    rid = await held_run(d)
    ap = open_approval(d, rid)
    await until(lambda: any(sk.buttons(m) for m in sk.sent(DM_BOSS)))
    await rpc(d, "approval.deny", {"id": ap["id"], "channel": "cli", "by": "user"})
    upd = await until(lambda: [u for u in sk.calls_of("chat.update") if "Đã từ chối" in sk.text_of(u)])
    assert not sk.buttons(upd[-1])


async def test_webhook_notifier_yields_to_bot(make, sk):
    d = await make()
    d.hub.secrets.set("SLACK_WEBHOOK_URL", f"{sk.url}/webhook")
    assert d.hub.slack.active() and d.hub.notifier.target() is None


# ============================================================================ giao việc + trả lời trong thread
async def test_run_result_and_thread_continue(make, sk):
    d = await make()
    d.hub.agents.create({"id": "coder", "name": "coder"})
    await deliver(sk, sk.slash(BOSS, "giaoviec coder viết hàm cộng"))
    res = await until(lambda: [m for m in sk.sent(DM_BOSS) if "— xong" in sk.text_of(m)])
    assert "Trả lời trong thread" in sk.text_of(res[-1])
    first = d.hub.store.list_runs(agent_id="coder")[0]
    n = len(res)
    await deliver(sk, sk.user_message(DM_BOSS, BOSS, "thêm test nữa", thread_ts=res[-1]["_ts"]))
    await until(lambda: len([m for m in sk.sent(DM_BOSS) if "— xong" in sk.text_of(m)]) > n)
    child = next(r for r in d.hub.store.list_runs(agent_id="coder") if r["id"] != first["id"])
    assert child["parent_run_id"] == first["id"] and child["prompt"] == "thêm test nữa"


# ============================================================================ Socket Mode
async def test_duplicate_envelope_processed_once(make, sk):
    await make()
    await deliver(sk, sk.slash(BOSS, "estop on một"))
    n = len(sk.sent(DM_BOSS))
    e1 = sk.user_message(DM_BOSS, BOSS, "trùng", event_id="EvSAME")
    e2 = sk.user_message(DM_BOSS, BOSS, "trùng", event_id="EvSAME")
    await deliver(sk, e1)
    await deliver(sk, e2)
    later = sk.sent(DM_BOSS)[n:]
    assert len([m for m in later if "điều phối viên" in sk.text_of(m).lower()]) <= 1


async def test_reconnects_after_disconnect(make, sk):
    await make()
    before = sk.connections
    sk.disconnect()
    await until(lambda: sk.connections > before)
    await deliver(sk, sk.slash(BOSS, "trangthai"))
    assert any("ESTOP" in t for t in texts(sk, DM_BOSS))


async def test_tokens_never_in_status_or_audit(make, sk):
    d = await make()
    st = await rpc(d, "slack.status")
    blob = str(st) + str(d.hub.audit.query(limit=200))
    assert BOT_TOKEN not in blob and APP_TOKEN not in blob


# ============================================================================ setup + ghép nối
async def test_setup_pairing_allow(make, sk):
    d = await make(users=(), chats=(), token=False, sl_cfg={"team_id": None}, connect=False)
    r = await rpc(d, "slack.setup", {"bot_token": BOT_TOKEN, "app_token": APP_TOKEN})
    assert r["team_id"] == TEAM and r["pair_code"]
    assert BOT_TOKEN not in str(r)
    await until(lambda: d.hub.slack.info.get("polling") and sk.connected())
    await deliver(sk, sk.user_message(DM_BOSS, BOSS, "ghepnoi SAIMA123"))
    assert (await rpc(d, "slack.pending", {"code": r["pair_code"]})) == []
    await deliver(sk, sk.user_message(DM_BOSS, BOSS, f"ghepnoi {r['pair_code']}"))
    pend = await rpc(d, "slack.pending", {"code": r["pair_code"]})
    assert pend and pend[0]["user_id"] == BOSS and pend[0]["chat_id"] == DM_BOSS
    out = await rpc(d, "slack.allow", {"chat_id": DM_BOSS})
    assert DM_BOSS in out["allowed_chat_ids"] and BOSS in out["allowed_user_ids"]
    await deliver(sk, sk.slash(BOSS, "trangthai"))
    assert any("ESTOP" in t for t in texts(sk, DM_BOSS))


async def test_revoke_dm_removes_its_user(make, sk):
    d = await make(users=(BOSS, OTHER), chats=(DM_BOSS, DM_OTHER))
    d.hub.slack.pairing = None
    await rpc(d, "slack.allow", {"chat_id": DM_BOSS, "user_id": BOSS})  # ghi DM ↔ người
    out = await rpc(d, "slack.revoke", {"chat_id": DM_BOSS})
    assert DM_BOSS not in out["allowed_chat_ids"] and BOSS not in out["allowed_user_ids"] and OTHER in out["allowed_user_ids"]
    assert not auth.slack_caller(d.hub, DM_BOSS, BOSS).human


def test_pair_code_tolerates_pasted_formatting():
    from cfharness.chat.slack.bot import pair_code_of

    for t in ("ghepnoi ab12cd34", "`ghepnoi AB12CD34`", "*ghepnoi* <AB12CD34>", "ghép nối AB12CD34", "ghép nối AB12CD34",
              "  ghepnoi​   AB12CD34 "):
        assert pair_code_of(t) == "AB12CD34", t
    assert pair_code_of("chào bot") is None and pair_code_of("ghepnoi") is None


async def test_pairing_with_backticks_from_web(make, sk):
    d = await make(users=(), chats=())
    code = d.hub.slack.start_pairing()["code"]
    await deliver(sk, sk.user_message(DM_BOSS, BOSS, f"`ghepnoi {code.lower()}`"))
    pend = d.hub.slack.pending(code)
    assert pend and pend[0]["user_id"] == BOSS


async def test_kick_does_not_leave_polling_false(make, sk):
    d = await make()
    before = sk.connections
    d.hub.slack.kick()  # như bấm lưu token lần 2: kết nối cũ đóng muộn không được ghi đè trạng thái kết nối mới
    await until(lambda: sk.connections > before)
    await asyncio.sleep(1.0)
    assert d.hub.slack.info["polling"] is True
    await deliver(sk, sk.slash(BOSS, "trangthai"))
    assert any("ESTOP" in t for t in texts(sk, DM_BOSS))


async def test_resolved_while_sending_still_clears_buttons(make, sk):
    """Chạy đua: approval được quyết ở kênh khác TRONG LÚC bot đang gửi tin có nút (trước khi bot nhớ ts của tin) →
    `approval.resolved` không thấy tin nào để gỡ. Bot phải đọc lại trạng thái sau khi gửi và tự gỡ nút."""
    d = await make(runtime=FakeRuntime(hold=True))
    rid = await held_run(d)
    bot = d.hub.slack
    orig = bot._send

    async def send_then_resolve(*a, **kw):
        res = await orig(*a, **kw)
        markup = a[3] if len(a) > 3 else kw.get("markup")
        if markup:  # tin HỆ THỐNG có nút vừa lên Slack, bot chưa kịp add_message → người từ chối qua CLI đúng lúc này
            for r in d.hub.store.conn.execute("SELECT id FROM approval_requests WHERE status IN ('open','waiting_human')").fetchall():
                d.hub.approvals.resolve(r[0], "deny", by="user", channel="cli")
            await asyncio.sleep(0.2)  # như ngoài đời: quyết xảy ra trong lúc chờ phản hồi HTTP → handler gỡ nút chạy TRƯỚC khi bot ghi tin
        return res

    bot._send = send_then_resolve
    open_approval(d, rid)
    upd = await until(lambda: [u for u in sk.calls_of("chat.update") if "Đã từ chối" in sk.text_of(u)])
    assert not sk.buttons(upd[-1])


async def test_slash_taikhoan_switches_account(make, sk):
    tok_a, tok_b = "sk-ant-oat01-" + "A" * 40, "sk-ant-oat01-" + "B" * 40
    d = await make()
    a = d.hub.accounts.add_token("Công việc", tok_a)["id"]
    b = d.hub.accounts.add_token("Cá nhân", tok_b)["id"]
    d.hub.accounts.use(a)
    await deliver(sk, sk.slash(BOSS, "taikhoan"))
    m = sk.sent(DM_BOSS)[-1]
    blob = str(m)
    assert "Cá nhân" in blob and tok_a not in blob and tok_b not in blob
    btn = next(x for x in sk.buttons(m) if x["text"]["text"] == "Dùng 2")
    await deliver(sk, sk.press(DM_BOSS, BOSS, btn["value"], m["_ts"]))
    assert d.hub.accounts.active_id() == b
    au = d.hub.audit.query(kind="account.use", limit=5)
    assert au and au[0]["channel"] == f"slack:{DM_BOSS}"


async def test_auth_blocked_relogin_url_and_switch_button(make, sk):
    """F1/Q1+Q3 (Slack): `auth.blocked` = chữ hub + nút URL «Đăng nhập lại» + «Đổi tài khoản» (→ danh sách tài khoản), kể cả khi `events`
    tự đặt không có auth.blocked. Bấm nút URL (Slack vẫn gửi block_actions) → bot bỏ qua: không audit từ chối, không tin mới."""
    from cfharness.events import make_event

    d = await make(sl_cfg={"events": ["approval.open"]}, cfg={"web": {"public_origin": "https://an.example.com"}})
    a = d.hub.accounts.add_token("Công việc", "sk-ant-oat01-" + "A" * 40)["id"]
    d.hub.accounts.add_token("Cá nhân", "sk-ant-oat01-" + "B" * 40)
    d.hub.accounts.use(a)  # có tài khoản KHÁC để đổi sang
    d.hub.publish(make_event("auth.blocked", None, {"message": "Failed to authenticate /Users/an/.claude/.credentials.json"}))
    m = await until(lambda: next((x for x in sk.sent(DM_BOSS) if "Mất đăng nhập Claude" in sk.text_of(x)), None))
    assert ".credentials" not in str(m)
    btns = sk.buttons(m)
    assert btns[0]["url"] == "https://an.example.com/settings/accounts" and "value" not in btns[0]
    assert btns[1]["text"]["text"] == "Đổi tài khoản"
    n = len(sk.sent(DM_BOSS))
    eid = sk._push("interactive", {"type": "block_actions", "user": {"id": BOSS, "team_id": TEAM}, "team": {"id": TEAM},
                                   "channel": {"id": DM_BOSS}, "message": {"ts": m["_ts"]},
                                   "actions": [{"action_id": btns[0]["action_id"], "type": "button", "url": btns[0]["url"]}]})
    await deliver(sk, eid)
    assert len(sk.sent(DM_BOSS)) == n and not d.hub.audit.query(kind="slack.callback_rejected")
    await deliver(sk, sk.press(DM_BOSS, BOSS, btns[1]["value"], m["_ts"]))
    lst = await until(lambda: next((x for x in sk.sent(DM_BOSS) if "Tài khoản Claude" in sk.text_of(x)
                                    and any(b["text"]["text"].startswith("Dùng") for b in sk.buttons(x))), None))
    assert lst


async def test_team_ok_fail_closed_when_workspace_not_pinned(make):
    """S7: chưa ghim `notify.slack.team_id` (token đặt tay, không qua `slack setup`) → không nhận envelope của MỌI workspace:
    dùng workspace của token (`auth.test`); chưa biết workspace nào → từ chối."""
    d = await make(sl_cfg={"team_id": None}, token=False, connect=False)
    bot = d.hub.slack
    bot.info["team_id"] = None
    assert not bot.team_ok("T_OTHER") and not bot.team_ok(None)
    bot.info["team_id"] = TEAM
    assert bot.team_ok(TEAM) and not bot.team_ok("T_OTHER")
    d.hub.config.set("notify.slack.team_id", TEAM)
    bot.info["team_id"] = None
    assert bot.team_ok(TEAM) and not bot.team_ok("T_OTHER")


# ============================================================================ lô xoá hàng loạt đang giữ (filehub lane) — Cho xoá / Không xoá
LANE_ROOT = "r0abc123def"


def _lane_stub(d: Daemon, n: int = 12):
    state = {"runs": [{"run_id": "r_lane", "agent_id": "coder", "folder": "Hồ sơ", "root_id": LANE_ROOT, "held": n,
                       "held_paths": [f"docs/<!channel>tep{i}.txt" for i in range(min(n, 50))]}], "orphans": []}
    calls: list[dict] = []

    def resume(root_id=None, *, discard=False):
        calls.append({"root_id": root_id, "discard": discard})
        k = state["runs"][0]["held"]
        state["runs"][0]["held"], state["runs"][0]["held_paths"] = 0, []
        return {"discarded": k} if discard else {"released": k}

    d.hub.filehub.lane.status = lambda: state  # type: ignore[method-assign]
    d.hub.filehub.resume = resume  # type: ignore[method-assign]
    return state, calls


def _lane_event(n: int = 12):
    from cfharness.events import make_event

    return make_event("filehub.blocked", "coder", {"run_id": "r_lane", "folder": "Hồ sơ", "root_id": LANE_ROOT, "reason": "mass_delete",
                                                   "count": n, "limit": 5, "lane": True,
                                                   "paths": [f"docs/<!channel>tep{i}.txt" for i in range(min(n, 50))]}, source="hub")


def _with_labels(sk: FakeSlack, ch: str, labels: list[str]) -> dict | None:
    return next((m for m in reversed(sk.sent(ch)) if [b["text"]["text"] for b in sk.buttons(m)] == labels), None)


async def test_lane_mass_delete_buttons_two_steps(make, sk):
    """Slack: tin báo + tin hệ thống riêng có Cho xoá / Không xoá; bước 1 không ghi; bước 2 → `filehub.resume` audit kênh slack;
    người lạ không tiêu nút; nonce dùng một lần; biến thể Không xoá (discard)."""
    d = await make(users=(BOSS,), chats=(DM_BOSS,))
    _, calls = _lane_stub(d)
    d.hub.publish(_lane_event())
    sysmsg = await until(lambda: _with_labels(sk, DM_BOSS, ["Cho xoá", "Không xoá"]))
    assert "tep" not in sk.text_of(sysmsg)
    assert any("muốn xoá 12 mục" in sk.text_of(m) and not sk.buttons(m) for m in sk.sent(DM_BOSS))
    assert not any("<!channel>" in sk.text_of(m) for m in sk.sent(DM_BOSS))
    cho = next(b for b in sk.buttons(sysmsg) if b["text"]["text"] == "Cho xoá")
    assert sk.ref_of(cho) == LANE_ROOT and LANE_ROOT not in cho["value"]
    await deliver(sk, sk.press(DM_BOSS, STRANGER, cho["value"], sysmsg["_ts"]))  # người lạ: bỏ qua, không tiêu
    await deliver(sk, sk.press(DM_BOSS, BOSS, cho["value"], sysmsg["_ts"]))
    assert calls == []
    confirm = await until(lambda: _with_labels(sk, DM_BOSS, ["Xác nhận XOÁ", "Huỷ"]))
    assert "Xoá 12 tệp trên Không gian số (vào thùng rác, khôi phục được)?" in sk.text_of(confirm) and "tep" not in sk.text_of(confirm)
    listing = next(m for m in sk.sent(DM_BOSS) if "danh sách hiện tại" in sk.text_of(m) and not sk.buttons(m))
    assert "và 2 mục nữa" in sk.text_of(listing) and "&lt;!channel&gt;tep9" in sk.text_of(listing)
    await deliver(sk, sk.press(DM_BOSS, BOSS, cho["value"], sysmsg["_ts"]))  # nonce bước 1 đã tiêu
    assert len([m for m in sk.sent(DM_BOSS) if [b["text"]["text"] for b in sk.buttons(m)] == ["Xác nhận XOÁ", "Huỷ"]]) == 1
    ok = sk.buttons(confirm)[0]
    await deliver(sk, sk.press(DM_BOSS, BOSS, ok["value"], confirm["_ts"]))
    assert calls == [{"root_id": LANE_ROOT, "discard": False}]
    assert "Đã xoá 12 mục" in sk.text_of(sk.calls_of("chat.update")[-1])
    assert d.hub.audit.query(kind="filehub.resume")[0]["channel"] == f"slack:{DM_BOSS}"
    await deliver(sk, sk.press(DM_BOSS, BOSS, ok["value"], confirm["_ts"]))  # dùng lại → từ chối
    assert len(calls) == 1
    # Không xoá
    _, calls2 = _lane_stub(d, n=3)
    n0 = len(sk.sent(DM_BOSS))
    d.hub.publish(_lane_event(3))
    await until(lambda: any(sk.buttons(m) for m in sk.sent(DM_BOSS)[n0:]))
    sysmsg = _with_labels(sk, DM_BOSS, ["Cho xoá", "Không xoá"])
    await deliver(sk, sk.press(DM_BOSS, BOSS, sk.buttons(sysmsg)[1]["value"], sysmsg["_ts"]))
    confirm = await until(lambda: _with_labels(sk, DM_BOSS, ["Xác nhận KHÔNG XOÁ", "Huỷ"]))
    assert calls2 == [] and "giữ 3 tệp" in sk.text_of(confirm)
    await deliver(sk, sk.press(DM_BOSS, BOSS, sk.buttons(confirm)[0]["value"], confirm["_ts"]))
    assert calls2 == [{"root_id": LANE_ROOT, "discard": True}]
    assert "Không xoá — giữ 3 tệp" in sk.text_of(sk.calls_of("chat.update")[-1])
    await stop(d)
