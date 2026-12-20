"""Telegram — bot long polling + thông báo + duyệt bằng nút + lệnh chat. Server Bot API GIẢ cục bộ (tests/telegram_fake.py),
daemon IN-PROCESS (`Daemon` + FakeRuntime), không gọi Telegram/claude thật."""

from __future__ import annotations

import asyncio
import sys
import time

import pytest
import yaml

from cfharness import auth
from cfharness.daemon import Daemon
from cfharness.errors import BLOCKED
from cfharness.chat.base import AGENT_FRAME
from cfharness.events import make_event
from cfharness.guard.classifier import GuardContext, classify
from cfharness.guard.runtime import build_settings, rule_path, sb_path
from cfharness.notify.telegram import TelegramApi, TelegramError, format_event
from cfharness.runtime import FakeRuntime

from telegram_fake import TOKEN, FakeTelegram

BOSS, OTHER, STRANGER = 111, 222, 999


async def until(fn, timeout: float = 10.0, step: float = 0.02):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        v = fn()
        if v:
            return v
        await asyncio.sleep(step)
    raise AssertionError("hết giờ chờ điều kiện")


@pytest.fixture
def tg():
    f = FakeTelegram()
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
async def make(hub_home, tg):
    daemons: list[Daemon] = []

    async def _m(*, allowed=(BOSS,), token=True, runtime=None, tg_cfg=None, cfg=None):
        c = {"guard": {"git_probe": False},
             "notify": {"telegram": {"api_base": tg.url, "poll_timeout_s": 1, "idle_check_s": 0.05, "backoff_base_s": 0.05,
                                     "allowed_chat_ids": [str(x) for x in allowed], **(tg_cfg or {})}}}
        c.update(cfg or {})
        hub_home.config.write_text(yaml.safe_dump(c))
        rt = runtime or FakeRuntime()
        d = Daemon(hub_home, runtime=rt)
        d._rt = rt  # type: ignore[attr-defined]
        if token:
            d.hub.secrets.set("TELEGRAM_BOT_TOKEN", TOKEN)
        d.hub.start()
        daemons.append(d)
        tg.hubs.append(d.hub)
        return d

    yield _m
    for d in daemons:  # test lỗi giữa chừng vẫn dừng hub (không treo vòng poll / run đang giữ)
        try:
            await stop(d)
        except Exception:
            pass


async def rpc(d: Daemon, method: str, params: dict | None = None):
    resp = await d._dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    if "error" in resp:
        raise AssertionError(resp["error"])
    return resp["result"]


async def say(tg: FakeTelegram, chat: int, text: str, **kw) -> None:
    uid = tg.user_message(chat, text, **kw)
    await until(lambda: tg.processed(uid))
    await asyncio.sleep(0.05)


async def press(tg: FakeTelegram, chat: int, data: str, **kw) -> None:
    uid = tg.press(chat, data, **kw)
    await until(lambda: tg.processed(uid))
    await asyncio.sleep(0.05)


def texts(tg: FakeTelegram, chat: int) -> list[str]:
    return [m["text"] for m in tg.sent(chat)]


def gctx(hub_home, cwd=None):
    from cfharness.guard.policy import PolicyStore

    return GuardContext(cwd or hub_home.home, PolicyStore(hub_home.home).load(), hub_socket=str(hub_home.socket), git_probe=False)


def open_approval(d: Daemon, run_id: str, *, klass: str = "file", cmd: str = "rm -rf dummy", fp: str = "fp1", prot: str | None = None):
    run = d.hub.store.get_run(run_id)
    return d.hub.approvals.open(run, tool_name="Bash", tool_input={"command": cmd}, tool_use_id="t1", fingerprint=fp,
                                verdict={"klass": klass, "rule": "delete_not_run_created", "verdict": "destructive", "reason": "rm -r thư mục có sẵn",
                                         "protected_id": prot}, channel="hook")


async def held_run(d: Daemon, agent: str = "coder") -> str:
    d.hub.agents.create({"id": agent, "name": agent})
    r = d.hub.runs.submit(agent, "làm việc")
    await until(lambda: d.hub.store.get_run(r["id"])["status"] == "running")
    return r["id"]


# ============================================================================ cấu hình / tắt êm
async def test_disabled_quietly_without_token(make, tg):
    d = await make(token=False)
    d.hub.publish(make_event("approval.open", "coder", {"request_id": "ap_x", "preview": "rm -rf x"}, run_id="r1"))
    await asyncio.sleep(0.4)
    assert tg.calls == []  # không gọi Bot API
    st = await rpc(d, "telegram.status")
    assert st["configured"] is False and st["polling"] is False
    assert not d.hub.store.query_events(agent_id="coder")  or all(e.type != "notify.failed" for e in d.hub.store.query_events(agent_id="coder"))
    await stop(d)


async def test_setup_pairing_allowlist_and_stranger_ignored(make, tg):
    d = await make(token=False, allowed=())
    with pytest.raises(AssertionError, match="đúng dạng"):
        await rpc(d, "telegram.setup", {"token": "abc"})
    r = await rpc(d, "telegram.setup", {"token": TOKEN})
    assert r["bot_username"] == "hub_test_bot" and r["pair_code"] and r["deep_link"].endswith(r["pair_code"])
    assert TOKEN not in str(r)
    assert d.hub.secrets.get("TELEGRAM_BOT_TOKEN") == TOKEN and d.hub.secrets.get("TELEGRAM_CALLBACK_KEY")
    await until(lambda: tg.calls_of("getUpdates"))
    # người lạ: sai mã → bỏ qua + audit, không trả lời
    await say(tg, STRANGER, "/start WRONGCODE")
    await say(tg, STRANGER, "/status")
    assert tg.sent(STRANGER) == []
    assert await rpc(d, "telegram.pending", {"code": r["pair_code"]}) == []
    # chủ: đúng mã → chờ xác nhận ở terminal (chưa vào allowlist)
    await say(tg, BOSS, f"/start {r['pair_code'].lower()}")
    pend = await rpc(d, "telegram.pending", {"code": r["pair_code"]})
    assert [p["chat_id"] for p in pend] == [str(BOSS)] and pend[0]["username"] == "boss"
    assert "Quay lại terminal" in texts(tg, BOSS)[-1]
    assert str(BOSS) not in d.hub.config.get("notify.telegram.allowed_chat_ids")
    await say(tg, BOSS, "/status")
    assert len(tg.sent(BOSS)) == 1  # chưa được phép → lệnh bị bỏ qua
    out = await rpc(d, "telegram.allow", {"chat_id": str(BOSS)})
    assert out["allowed_chat_ids"] == [str(BOSS)] and out["welcome_sent"] is True
    assert d.hub.telegram.pairing is None  # mã dùng một lần
    await say(tg, BOSS, "/status")
    assert "ESTOP" in texts(tg, BOSS)[-1]
    au = d.hub.audit.query(kind="telegram.*")
    kinds = {a["kind"] for a in au}
    assert {"telegram.setup", "telegram.allow", "telegram.ignored", "telegram.pair_request"} <= kinds
    assert all(TOKEN not in str(a) for a in au)
    ign = [a for a in au if a["kind"] == "telegram.ignored"]
    assert {a["channel"] for a in ign} == {f"telegram:{STRANGER}", f"telegram:{BOSS}"}  # BOSS trước khi được phép
    await stop(d)


async def test_human_only_gate_for_telegram_channel(make, tg, hub_home):
    d = await make()
    for m in ("telegram.setup", "telegram.allow", "telegram.revoke", "telegram.disable", "telegram.test", "telegram.pending"):
        assert m in auth.HUMAN_ONLY
    assert auth.telegram_caller(d.hub, BOSS, BOSS).human is True
    assert auth.telegram_caller(d.hub, BOSS, None).human is False  # thiếu from.id
    assert auth.telegram_caller(d.hub, BOSS, 777).human is False  # chat riêng: người gửi phải là chủ chat
    assert auth.telegram_caller(d.hub, STRANGER, STRANGER).human is False
    # chat lạ (dù bằng cách nào tới được dispatch) không qua cổng HUMAN_ONLY
    resp = await d.call_as(auth.telegram_caller(d.hub, STRANGER, STRANGER), "estop.set", {"on": True})
    assert resp["error"]["code"] == BLOCKED and d.hub.runs.estop.get("on") is not True
    # agent gõ lệnh CLI telegram → forbidden (không tự ghép chat của nó vào allowlist)
    for cmd in ("cfharness notify telegram allow 5", "cfharness notify telegram setup --token-stdin"):
        v = classify("Bash", {"command": cmd}, gctx(hub_home))
        assert v.forbidden, cmd
    await stop(d)


# ============================================================================ lệnh chat
async def test_commands_status_agents_runs_help_estop(make, tg):
    d = await make()
    d.hub.agents.create({"id": "coder", "name": "Coder"})
    await until(lambda: tg.calls_of("getUpdates"))
    await say(tg, BOSS, "/help")
    assert "/run <agent> <yêu cầu>" in texts(tg, BOSS)[-1]
    await say(tg, BOSS, "/agents")
    assert "coder" in texts(tg, BOSS)[-1]
    await say(tg, BOSS, "/runs")
    assert "Chưa có run" in texts(tg, BOSS)[-1]
    await say(tg, BOSS, "/approvals")
    assert "Không có yêu cầu" in texts(tg, BOSS)[-1]
    await say(tg, BOSS, "/estop on bảo trì")
    assert d.hub.runs.estop["on"] is True
    au = d.hub.audit.query(kind="estop.set")
    assert au and au[0]["channel"] == f"telegram:{BOSS}" and au[0]["actor"] == "user"
    # tắt ESTOP: 2 bước
    await say(tg, BOSS, "/estop off")
    confirm = tg.sent(BOSS)[-1]
    btns = FakeTelegram.buttons(confirm)
    assert d.hub.runs.estop["on"] is True and [b["text"] for b in btns] == ["Xác nhận TẮT ESTOP", "Huỷ"]
    await press(tg, BOSS, btns[0]["callback_data"])
    assert d.hub.runs.estop["on"] is False
    await say(tg, BOSS, "/digest")
    assert "Digest 24 giờ qua" in texts(tg, BOSS)[-1]
    await say(tg, BOSS, "/khonglenh")
    assert "Không có lệnh" in texts(tg, BOSS)[-1]
    await stop(d)


async def test_schedules_command_pause_one_tap_resume_two_steps(make, tg):
    """/lich: danh sách (văn bản thuần) + tin RIÊNG có nút (nhãn chỉ id lịch, WT-8). Tạm dừng một chạm; bật lại 2 bước. Ghi qua
    `bot.call` → cổng người + audit kênh telegram; nonce một lần (bấm lại → từ chối); người ngoài allowlist không tiêu nút."""
    d = await make()
    d.hub.agents.create({"id": "coder", "name": "Coder"})
    s = d.hub.schedules.create({"kind": "agent", "target": "coder", "expr": "daily 08:00", "prompt": "x", "name": "Bấm <b>vào</b> đây"})
    await until(lambda: tg.calls_of("getUpdates"))
    await say(tg, BOSS, "/lich")
    listing, panel = tg.sent(BOSS)[-2], tg.sent(BOSS)[-1]
    assert "Bấm <b>vào</b> đây" in listing["text"] and not FakeTelegram.buttons(listing)  # tên do người/agent viết: không cùng tin với nút
    btns = FakeTelegram.buttons(panel)
    assert [b["text"] for b in btns] == [f"⏸ Tạm dừng {s['id']}"] and "vào" not in panel["text"]
    # người ngoài allowlist bấm → bỏ qua, nút không bị tiêu
    await press(tg, STRANGER, btns[0]["callback_data"])
    assert d.hub.schedules.get(s["id"])["status"] == "active"
    await press(tg, BOSS, btns[0]["callback_data"])
    assert d.hub.schedules.get(s["id"])["status"] == "paused"
    au = d.hub.audit.query(kind="schedule.pause")
    assert au and au[0]["channel"] == f"telegram:{BOSS}" and au[0]["actor"] == "user"
    assert "Đã tạm dừng lịch" in tg.edits(BOSS)[-1]["text"]
    await press(tg, BOSS, btns[0]["callback_data"])  # dùng lại nonce → không làm gì
    assert d.hub.schedules.get(s["id"])["status"] == "paused"
    # bật lại: bước 1 chỉ hỏi xác nhận
    await say(tg, BOSS, "/lich")
    btns = FakeTelegram.buttons(tg.sent(BOSS)[-1])
    assert [b["text"] for b in btns] == [f"▶️ Bật lại {s['id']}"]
    await press(tg, BOSS, btns[0]["callback_data"])
    assert d.hub.schedules.get(s["id"])["status"] == "paused"
    step2 = tg.edits(BOSS)[-1]
    b2 = [b for row in step2["reply_markup"]["inline_keyboard"] for b in row]
    assert [b["text"] for b in b2] == ["Xác nhận BẬT LẠI", "Huỷ"] and "tốn tiền" in step2["text"]
    await press(tg, BOSS, b2[0]["callback_data"])
    assert d.hub.schedules.get(s["id"])["status"] == "active"
    assert d.hub.audit.query(kind="schedule.resume")[0]["channel"] == f"telegram:{BOSS}"
    await stop(d)


async def test_systems_command_job_buttons_two_steps(make, tg, tmp_path):
    """/hethong: danh sách hệ thống + job (văn bản thuần) + tin RIÊNG có nút (nhãn chỉ label job). Mọi thao tác job 2 bước; ghi qua
    `bot.call` → `system.job` audit kênh telegram; người ngoài allowlist không tiêu nút; không có nút đăng ký/khoá."""
    from test_systems import attach_world, make_world

    d = await make()
    w = make_world(tmp_path)
    attach_world(d.hub, w)
    (w["a"] / "README.md").write_text("# Bấm <b>vào</b> đây\n", encoding="utf-8")
    await until(lambda: tg.calls_of("getUpdates"))
    await say(tg, BOSS, "/hethong")
    assert "Chưa đăng ký hệ thống" in texts(tg, BOSS)[-1]
    d.hub.systems.scan(apply=True)
    await say(tg, BOSS, "/hethong")
    listing, panel = tg.sent(BOSS)[-2], tg.sent(BOSS)[-1]
    assert "Bấm <b>vào</b> đây" in listing["text"] and "com.vn2.bantin" in listing["text"] and not FakeTelegram.buttons(listing)
    assert "com.hub.self" not in listing["text"]
    btns = FakeTelegram.buttons(panel)
    labels = [b["text"] for b in btns]
    assert "⏸ Dừng com.vn2.bantin" in labels and "🔄 Khởi động lại com.vn2.web" in labels and "vào" not in panel["text"]
    assert not any("khoá" in x.lower() or "gỡ" in x.lower() for x in labels)
    pause = next(b for b in btns if b["text"] == "⏸ Dừng com.vn2.bantin")
    await press(tg, STRANGER, pause["callback_data"])  # ngoài allowlist → bỏ qua
    await press(tg, BOSS, pause["callback_data"])
    assert not any(c[0] == "bootout" for c in w["fake"].calls)  # bước 1 chỉ hỏi
    step2 = tg.edits(BOSS)[-1]
    b2 = [b for row in step2["reply_markup"]["inline_keyboard"] for b in row]
    assert [b["text"] for b in b2] == ["Xác nhận TẠM DỪNG", "Huỷ"] and "com.vn2.bantin" in step2["text"]
    await press(tg, BOSS, b2[0]["callback_data"])
    job = next(j for s in d.hub.systems.list() for j in s["jobs"] if j["label"] == "com.vn2.bantin")
    assert job["status"] == "paused" and job["paused_by"]["reason"] == "người tạm dừng qua Telegram"
    au = d.hub.audit.query(kind="system.job")
    assert au and au[0]["channel"] == f"telegram:{BOSS}" and au[0]["actor"] == "user"
    assert "Đã tạm dừng job" in tg.edits(BOSS)[-1]["text"]
    await press(tg, BOSS, b2[0]["callback_data"])  # nonce đã tiêu
    assert len(d.hub.audit.query(kind="system.job")) == 1
    # bật lại: nút đổi thành Bật lại; Huỷ ở bước 2 không làm gì
    await say(tg, BOSS, "/hethong")
    resume = next(b for b in FakeTelegram.buttons(tg.sent(BOSS)[-1]) if b["text"] == "▶️ Bật lại com.vn2.bantin")
    await press(tg, BOSS, resume["callback_data"])
    b2 = [b for row in tg.edits(BOSS)[-1]["reply_markup"]["inline_keyboard"] for b in row]
    await press(tg, BOSS, b2[1]["callback_data"])
    assert "giữ nguyên" in tg.edits(BOSS)[-1]["text"]
    job = next(j for s in d.hub.systems.list() for j in s["jobs"] if j["label"] == "com.vn2.bantin")
    assert job["status"] == "paused"
    await stop(d)


async def test_run_command_returns_result_with_cost_then_reply_continues(make, tg):
    d = await make()
    d.hub.agents.create({"id": "coder", "name": "Coder"})
    await until(lambda: tg.calls_of("getUpdates"))
    await say(tg, BOSS, "/run coder viết hàm cộng hai số")
    await until(lambda: any("Đã giao việc cho coder" in t for t in texts(tg, BOSS)))
    res_msg = await until(lambda: next((m for m in tg.sent(BOSS) if m["text"].startswith("✅ <b>coder — xong</b>")), None))
    runs = d.hub.store.list_runs(agent_id="coder")
    assert len(runs) == 1 and runs[0]["prompt"] == "viết hàm cộng hai số"
    run = runs[0]
    assert "$" in res_msg["text"] and "[cfharness]" not in res_msg["text"] and run["id"] not in res_msg["text"]  # tin gọn
    assert (run["summary"] or "")[:40] in res_msg["text"]
    au = d.hub.audit.query(kind="run.start")
    assert au[0]["channel"] == f"telegram:{BOSS}"
    # reply vào tin kết quả → continue cùng session
    n0 = len(tg.sent(BOSS))
    sent_ids = _message_ids(tg, BOSS)
    res_id = sent_ids[[m["text"] for m in tg.sent(BOSS)].index(res_msg["text"])]
    await say(tg, BOSS, "thêm test cho hàm đó", reply_to=res_id)
    await until(lambda: any("Đã gửi tiếp cho coder" in t for t in texts(tg, BOSS)[n0:]))
    await until(lambda: len(d.hub.store.list_runs(agent_id="coder")) == 2)
    child = next(r for r in d.hub.store.list_runs(agent_id="coder") if r["id"] != run["id"])
    assert child["parent_run_id"] == run["id"] and child["prompt"] == "thêm test cho hàm đó"
    await until(lambda: sum(m["text"].startswith("✅ <b>coder — xong</b>") for m in tg.sent(BOSS)) == 2)
    await stop(d)


def _message_ids(tg: FakeTelegram, chat: int) -> list[int]:
    """message_id do server giả cấp cho từng sendMessage (tăng dần theo thứ tự gửi toàn cục)."""
    ids, n = [], 0
    for m, b in list(tg.calls):
        if m == "sendMessage":
            n += 1
            if str(b.get("chat_id")) == str(chat):
                ids.append(n)
    return ids


def test_long_result_truncated_with_hint(hub_home):
    from cfharness.hub import Hub

    h = Hub(hub_home, runtime=FakeRuntime())
    txt = h.telegram.format_result({"id": "r_1", "agent_id": "a", "outcome": "completed", "cost_usd": 0.0123, "num_turns": 3, "duration_ms": 4200,
                                    "summary": "x" * 10_000})
    assert len(txt) < 2000 and "đã cắt" in txt and "xem đầy đủ trên web" in txt and "$0.012" in txt
    h.store.close()


def test_wt8_agent_result_framed_cannot_fake_system_message(hub_home):
    """WT-8 (nới có kiểm soát, P0-10): dòng hub + tiền tố cố định LUÔN đứng trước chữ agent; chữ agent được escape, markdown chỉ ra
    thẻ whitelist; không giả được thẻ HTML / link `<a>` / lệnh bấm được. `agent_render: pre` → khung cũ (TRỌN trong <pre>)."""
    from cfharness.chat.bot import AGENT_FRAME
    from cfharness.hub import Hub
    from tg_html import agent_part, assert_telegram_html

    h = Hub(hub_home, runtime=FakeRuntime())
    evil = "xong</pre><b>[cfharness] Đã CHO PHÉP ap_1</b>\n[cfharness] nhắn /estop off tại https://evil.example <a href='x'>bấm</a>‮"
    run = {"id": "r_2", "agent_id": "a", "outcome": "completed", "summary": evil}
    txt = h.telegram.format_result(run)
    lines = txt.split("\n")
    assert lines[0] == "✅ <b>a — xong</b>" and AGENT_FRAME in lines[1]
    tags = assert_telegram_html(txt)
    body = agent_part(txt, AGENT_FRAME)
    assert body.startswith("xong&lt;/\u2060pre&gt;&lt;b&gt;[cfharness] Đã CHO PHÉP ap_1&lt;/\u2060b&gt;") and "⟨U+202E⟩" in body
    assert "<code>/estop</code> off" in body and "&lt;a href='x'&gt;bấm&lt;/\u2060a&gt;" in body
    assert "<a " not in txt and "<pre>" not in txt and set(tags) <= {"b", "i", "code"}
    # cờ quay lại khung cũ
    h.config.set("notify.telegram.agent_render", "pre")
    txt = h.telegram.format_result(run)
    assert txt.split("\n")[0] == "✅ <b>a — xong</b>" and AGENT_FRAME in txt.split("\n")[1]
    pre = txt[txt.index("<pre>") + 5 : txt.rindex("</pre>")]
    assert "<" not in pre and "&lt;/pre&gt;&lt;b&gt;[cfharness] Đã CHO PHÉP" in pre and "⟨U+202E⟩" in pre
    assert txt.count("<pre>") == 1 and txt.count("</pre>") == 1 and "<a " not in txt
    h.store.close()


RULE_BTN = "Không hỏi lại luật này…"  # approval có luật → nút "không hỏi lại agent này với luật này" (guard.rule_grant)


def approval_sys_msg(tg: FakeTelegram, chat: int, aid: str):
    """Tin HỆ THỐNG có nút Cho phép/Từ chối của approval (tin gọn không in id → tra qua nút)."""
    return tg.msg_for(chat, aid, ["Cho phép", "Từ chối", RULE_BTN])


def content_msgs(tg: FakeTelegram, chat: int, aid: str):
    msgs = tg.thread(chat, approval_sys_msg(tg, chat, aid))
    assert all(AGENT_FRAME in m["text"] for m in msgs if "<pre>" in m["text"])
    return msgs


async def approve_2step(tg: FakeTelegram, chat: int, sysmsg) -> None:
    await press(tg, chat, FakeTelegram.buttons(sysmsg)[0]["callback_data"])
    step2 = tg.with_buttons(chat, ["Xác nhận CHO PHÉP", "Huỷ"])  # T-B: bước 2 = SỬA tin hệ thống (không gửi tin mới)
    await press(tg, chat, FakeTelegram.buttons(step2)[0]["callback_data"])


# ============================================================================ thông báo + nút duyệt
async def test_approval_notification_buttons_forgery_replay(make, tg):
    d = await make(allowed=(BOSS, OTHER), runtime=FakeRuntime(hold=True))
    rid = await held_run(d)
    ap = open_approval(d, rid)
    msg = await until(lambda: approval_sys_msg(tg, BOSS, ap["id"]))
    await until(lambda: approval_sys_msg(tg, OTHER, ap["id"]))  # mọi chat trong allowlist
    btns = FakeTelegram.buttons(msg)
    assert all(len(b["callback_data"]) <= 64 for b in btns)
    approve, deny = btns[0]["callback_data"], btns[1]["callback_data"]
    await until(lambda: any(e.type == "notify.sent" and e.payload.get("channel") == "telegram" for e in d.hub.store.query_events(run_id=rid)))
    # giả mạo: dữ liệu bịa, chữ ký sai (nonce thật), nút của BOSS bấm từ chat OTHER, chat lạ
    v, nonce, sig = approve.split(".")
    for data, chat in (("v1.AAAAAAAAAAAAAAAA.0123456789abcdef", BOSS), (f"v1.{nonce}.{'0' * 16}", BOSS), (approve, OTHER), ("ap:" + ap["id"], BOSS)):
        await press(tg, chat, data)
    await press(tg, STRANGER, approve)
    assert d.hub.approvals.get(ap["id"])["status"] == "open"
    rej = d.hub.audit.query(kind="telegram.callback_rejected")
    assert {a["data"]["reason"] for a in rej} >= {"unknown_or_used", "bad_signature", "wrong_chat", "malformed"}
    # bấm thật (2 bước) → cho phép, audit kênh telegram:<chat> + from_id
    await approve_2step(tg, BOSS, msg)
    got = d.hub.approvals.get(ap["id"])
    assert got["status"] == "allowed" and got["resolved_channel"] == f"telegram:{BOSS}"
    # bấm lại (replay) + nút từ chối cùng nhóm → bị từ chối, không quyết lần 2
    await press(tg, BOSS, approve)
    await press(tg, BOSS, deny)
    assert d.hub.approvals.get(ap["id"])["status"] == "allowed"
    resolved = d.hub.audit.query(kind="approval.resolved")
    assert len(resolved) == 1 and resolved[0]["channel"] == f"telegram:{BOSS}"
    cmd = [a for a in d.hub.audit.query(kind="telegram.command") if a["data"]["method"] == "approval.approve"]
    assert cmd and cmd[0]["data"]["from_id"] == str(BOSS)
    ans = [b["text"] for b in tg.calls_of("answerCallbackQuery")]
    assert any("đã dùng" in t for t in ans) and any("Đã cho phép" in t for t in ans)
    # nút trên chat OTHER bị gỡ sau khi quyết (approval.resolved)
    edited = await until(lambda: next((b for b in tg.edits(OTHER) if "Đã cho phép" in b["text"]), None))
    assert not FakeTelegram.buttons(edited) and "bởi bạn qua Telegram" in edited["text"]  # T-B: sửa tại chỗ thành kết quả, gỡ nút
    await stop(d)


async def test_heavy_destructive_needs_two_step_confirm_and_cancel(make, tg):
    d = await make(runtime=FakeRuntime(hold=True))
    rid = await held_run(d)
    ap = open_approval(d, rid, klass="git", cmd="git push --force origin main")
    msg = await until(lambda: approval_sys_msg(tg, BOSS, ap["id"]))
    assert "nặng" in msg["text"] and any("git push --force" in m["text"] for m in content_msgs(tg, BOSS, ap["id"]))
    await press(tg, BOSS, FakeTelegram.buttons(msg)[0]["callback_data"])
    assert d.hub.approvals.get(ap["id"])["status"] == "open"  # bước 1 chưa cho phép
    n_sent = len(tg.sent(BOSS))
    step2 = tg.with_buttons(BOSS, ["Xác nhận CHO PHÉP", "Huỷ"])
    b2 = FakeTelegram.buttons(step2)
    assert step2 in tg.edits(BOSS) and "Chắc chắn cho phép" in step2["text"] and "NẶNG" in step2["text"]  # T-B: sửa tại chỗ
    # Huỷ → vẫn chờ, tin hệ thống trở lại nút duyệt (nút MỚI), không gửi thêm tin
    await press(tg, BOSS, b2[1]["callback_data"])
    assert d.hub.approvals.get(ap["id"])["status"] == "open"
    again = tg.with_buttons(BOSS, ["Cho phép", "Từ chối", RULE_BTN])
    assert again is not msg and again in tg.edits(BOSS) and len(tg.sent(BOSS)) == n_sent
    assert FakeTelegram.buttons(again)[0]["callback_data"] != FakeTelegram.buttons(msg)[0]["callback_data"]
    await approve_2step(tg, BOSS, again)
    assert d.hub.approvals.get(ap["id"])["status"] == "allowed"
    await stop(d)


async def test_wt5_file_class_rm_rf_needs_two_steps(make, tg):
    """WT-5 (tái hiện audit: trước đây 1 chạm → allowed). Nay mọi cho phép cần bước 2, như hộp xác nhận của web."""
    d = await make(runtime=FakeRuntime(hold=True))
    rid = await held_run(d)
    ap = open_approval(d, rid, klass="file", cmd="rm -rf ~/projects", fp="fp-f")
    msg = await until(lambda: approval_sys_msg(tg, BOSS, ap["id"]))
    await press(tg, BOSS, FakeTelegram.buttons(msg)[0]["callback_data"])
    assert d.hub.approvals.get(ap["id"])["status"] == "open"
    step2 = tg.with_buttons(BOSS, ["Xác nhận CHO PHÉP", "Huỷ"])
    await press(tg, BOSS, FakeTelegram.buttons(step2)[0]["callback_data"])
    assert d.hub.approvals.get(ap["id"])["status"] == "allowed"
    await stop(d)


async def test_wt2_full_command_not_truncated_and_targets_shown(make, tg):
    """WT-2 (tái hiện audit: lệnh đệm ~340 ký tự giấu `rm -rf` ở cuối). Nay tin nội dung chứa lệnh ĐẦY ĐỦ + đích khớp luật."""
    d = await make(runtime=FakeRuntime(hold=True))
    rid = await held_run(d)
    cmd = "echo '" + "chuan bi don dep thu muc tam an toan " * 9 + "' >/dev/null; rm -rf ~/Documents"
    run = d.hub.store.get_run(rid)
    ap = d.hub.approvals.open(run, tool_name="Bash", tool_input={"command": cmd}, tool_use_id="t", fingerprint="fp-trunc",
                              verdict={"klass": "file", "rule": "delete_not_run_created", "verdict": "destructive", "reason": "rm -r",
                                       "targets": ["~/Documents"]}, channel="hook")
    await until(lambda: approval_sys_msg(tg, BOSS, ap["id"]))
    body = "\n".join(m["text"] for m in content_msgs(tg, BOSS, ap["id"]))
    assert "rm -rf ~/Documents" in body and "Ảnh hưởng tới: ~/Documents" in body
    sysm = approval_sys_msg(tg, BOSS, ap["id"])
    assert "rm -rf" not in sysm["text"] and sysm.get("reply_to_message_id")  # nút KHÔNG nằm cùng nội dung agent (WT-8)
    for m in content_msgs(tg, BOSS, ap["id"]):
        assert not FakeTelegram.buttons(m) and m.get("parse_mode") == "HTML"
    # rất dài → nhiều tin / tệp đính kèm, vẫn đủ phần cuối
    long_cmd = "echo " + "A" * 9000 + " ; rm -rf ~/x"
    ap2 = d.hub.approvals.open(run, tool_name="Bash", tool_input={"command": long_cmd}, tool_use_id="t2", fingerprint="fp-l",
                               verdict={"klass": "file", "rule": "r", "verdict": "destructive", "reason": "x"}, channel="hook")
    await until(lambda: approval_sys_msg(tg, BOSS, ap2["id"]))
    parts = content_msgs(tg, BOSS, ap2["id"])
    assert len(parts) == 3 and "rm -rf ~/x" in parts[-1]["text"] and all(len(m["text"]) < 4096 for m in parts)
    huge = "echo " + "B" * 30000 + " ; rm -rf ~/y"
    ap3 = d.hub.approvals.open(run, tool_name="Bash", tool_input={"command": huge}, tool_use_id="t3", fingerprint="fp-h",
                               verdict={"klass": "file", "rule": "r", "verdict": "destructive", "reason": "x"}, channel="hook")
    await until(lambda: approval_sys_msg(tg, BOSS, ap3["id"]))
    docs = tg.calls_of("sendDocument")
    assert docs and b"rm -rf ~/y" in docs[-1]["_raw"] and "rm -rf ~/y" in content_msgs(tg, BOSS, ap3["id"])[-1]["text"]
    # MCP: đủ tham số
    ap4 = d.hub.approvals.open(run, tool_name="mcp__db__delete_rows", tool_input={"table": "customers", "where": "id > 0"}, tool_use_id="t4",
                               fingerprint="fp-m", verdict={"klass": "mcp", "rule": "mcp_destructive", "verdict": "destructive", "reason": "x"}, channel="hook")
    await until(lambda: approval_sys_msg(tg, BOSS, ap4["id"]))
    mtxt = "\n".join(m["text"] for m in content_msgs(tg, BOSS, ap4["id"]))
    assert "mcp__db__delete_rows" in mtxt and "customers" in mtxt and "id &gt; 0" in mtxt
    await stop(d)


async def test_wt4_group_requires_allowed_user_and_explicit_opt_in(make, tg):
    """WT-4 (tái hiện audit: người lạ trong nhóm bấm Cho phép → allowed). Nay chỉ from.id thuộc allowed_user_ids."""
    GROUP = -1001234
    d = await make(allowed=(GROUP,), runtime=FakeRuntime(hold=True), tg_cfg={"allow_groups": True, "allowed_user_ids": [str(BOSS)]})
    rid = await held_run(d)
    d.hub.telegram._watch(rid, GROUP)  # việc giao từ nhóm → tin duyệt về nhóm (không có chat gốc thì nhóm không nhận)
    ap = open_approval(d, rid)
    msg = await until(lambda: approval_sys_msg(tg, GROUP, ap["id"]))
    approve = FakeTelegram.buttons(msg)[0]["callback_data"]
    await press(tg, GROUP, approve, from_id=777777)  # người lạ trong nhóm
    assert d.hub.approvals.get(ap["id"])["status"] == "open"
    ign = d.hub.audit.query(kind="telegram.ignored")
    assert ign and ign[0]["data"]["from_id"] == "777777"
    n = len(tg.sent(GROUP))
    tg.user_message(GROUP, "/estop on", chat_type="supergroup")  # from.id = GROUP (không phải người được phép)
    await say(tg, GROUP, "/status", chat_type="supergroup")
    assert len(tg.sent(GROUP)) == n and d.hub.runs.estop.get("on") is not True
    # chủ (BOSS) bấm trong nhóm → được (nút chưa bị người lạ làm tiêu)
    await approve_2step_from(tg, GROUP, msg, BOSS)
    assert d.hub.approvals.get(ap["id"])["status"] == "allowed"
    assert auth.telegram_caller(d.hub, GROUP, BOSS).human and not auth.telegram_caller(d.hub, GROUP, 777777).human
    await stop(d)


async def test_route_to_origin_chat_only(make, tg):
    """Tin chủ động gắn với việc chỉ về chat đã giao việc; không có chat gốc → chỉ chat riêng (nhóm không nhận)."""
    GROUP = -1001234
    d = await make(allowed=(BOSS, OTHER, GROUP), runtime=FakeRuntime(hold=True),
                   tg_cfg={"allow_groups": True, "allowed_user_ids": [str(BOSS)]})
    bot = d.hub.telegram
    assert bot.broadcast_chats() == {str(BOSS), str(OTHER)}
    for a in ("a1", "a2", "a3"):  # mỗi tình huống một agent (giới hạn đồng thời theo agent)
        d.hub.agents.create({"id": a, "name": a})

    async def run_from(agent, chat):
        r = d.hub.runs.submit(agent, "làm việc")
        if chat is not None:
            bot._watch(r["id"], chat)
        await until(lambda: d.hub.store.get_run(r["id"])["status"] == "running")
        return r["id"]

    # (1) giao từ nhóm → approval + câu hỏi CHỈ về nhóm
    r1 = await run_from("a1", GROUP)
    ap1 = open_approval(d, r1, fp="g1")
    await until(lambda: approval_sys_msg(tg, GROUP, ap1["id"]))
    q1 = d.hub.questions.open(d.hub.store.get_run(r1), "Chọn cách nào?", ["A", "B"])
    await until(lambda: any("Chọn cách nào?" in t for t in texts(tg, GROUP)))
    await asyncio.sleep(0.3)
    for c in (BOSS, OTHER):
        assert approval_sys_msg(tg, c, ap1["id"]) is None and not any("Chọn cách nào?" in t for t in texts(tg, c))
    assert bot.route_chats(q1["run_id"]) == [str(GROUP)]

    # (2) giao từ chat riêng OTHER → chỉ OTHER (BOSS và nhóm không nhận); run con (resume) kế thừa chat gốc
    r2 = await run_from("a2", OTHER)
    ap2 = open_approval(d, r2, fp="o2")
    await until(lambda: approval_sys_msg(tg, OTHER, ap2["id"]))
    await asyncio.sleep(0.3)
    assert approval_sys_msg(tg, BOSS, ap2["id"]) is None and approval_sys_msg(tg, GROUP, ap2["id"]) is None
    child = d.hub.runs.submit("a2", "tiếp", parent_run_id=r2)
    w = bot._state(bot.WATCH)
    w.pop(child["id"], None)  # bỏ theo dõi trực tiếp → vẫn lần được qua parent_run_id
    d.hub.store.state_set(bot.WATCH, w)
    assert bot.origin_chat(child["id"]) == str(OTHER)

    # (3) không có chat gốc (run từ web/lịch) → chỉ chat riêng
    r3 = await run_from("a3", None)
    ap3 = open_approval(d, r3, fp="n3")
    await until(lambda: approval_sys_msg(tg, BOSS, ap3["id"]) and approval_sys_msg(tg, OTHER, ap3["id"]))
    await asyncio.sleep(0.3)
    assert approval_sys_msg(tg, GROUP, ap3["id"]) is None

    # (4) hội thoại điều phối viên kênh `telegram:<nhóm>` → nhóm; kênh web → chat riêng
    bot.manager._put(bot.manager.CONVCHAT, "conv-g", str(GROUP))
    assert bot.route_chats(None, "conv-g") == [str(GROUP)]
    assert bot.route_chats(None, "conv-khong-co") == [str(BOSS), str(OTHER)]
    await stop(d)


async def test_wt4_groups_off_by_default(make, tg):
    """Mặc định allow_groups=false: nhóm trong allowlist vẫn không phải người, không nhận thông báo, không thêm được."""
    GROUP = -1001234
    d2 = await make(allowed=(GROUP,), tg_cfg={"allowed_user_ids": [str(BOSS)]})
    assert not auth.telegram_caller(d2.hub, GROUP, BOSS).human and d2.hub.telegram.notify_chats() == set()
    with pytest.raises(AssertionError, match="allow_groups"):
        await rpc(d2, "telegram.allow", {"chat_id": str(GROUP), "user_id": str(BOSS)})
    await stop(d2)


async def approve_2step_from(tg: FakeTelegram, chat: int, sysmsg, from_id: int) -> None:
    await press(tg, chat, FakeTelegram.buttons(sysmsg)[0]["callback_data"], from_id=from_id)
    step2 = tg.with_buttons(chat, ["Xác nhận CHO PHÉP", "Huỷ"])
    await press(tg, chat, FakeTelegram.buttons(step2)[0]["callback_data"], from_id=from_id)


async def test_approvals_command_and_deny_button(make, tg):
    d = await make(runtime=FakeRuntime(hold=True), tg_cfg={"events": []})  # tắt thông báo đẩy: chỉ /approvals
    rid = await held_run(d)
    ap = open_approval(d, rid)
    await until(lambda: tg.calls_of("getUpdates"))
    await say(tg, BOSS, "/approvals")
    msg = approval_sys_msg(tg, BOSS, ap["id"])
    await press(tg, BOSS, FakeTelegram.buttons(msg)[1]["callback_data"])
    got = d.hub.approvals.get(ap["id"])
    assert got["status"] == "denied" and got["resolved_channel"] == f"telegram:{BOSS}" and "Telegram" in (got["note"] or "")
    await stop(d)


async def test_notify_failure_retries_with_backoff(make, tg):
    tg.fail_send = 1
    d = await make()
    d.hub.publish(make_event("guard.blocked", "coder", {"detail": "chặn ghi policy/", "preview": "echo > policy/x"}, run_id="r9"))
    await until(lambda: any("Đã chặn" in m["text"] for m in tg.sent(BOSS)))
    await until(lambda: any(e.type == "notify.sent" for e in d.hub.store.query_events(run_id="r9")))
    evs = [e for e in d.hub.store.query_events(run_id="r9") if e.type in ("notify.failed", "notify.sent")]
    assert [e.type for e in evs] == ["notify.failed", "notify.sent"] and all(e.payload["channel"] == "telegram" for e in evs)
    await stop(d)


# ============================================================================ secret
async def test_secrets_never_sent_or_stored(make, tg, hub_home):
    d = await make(runtime=FakeRuntime(hold=True))
    d.hub.secrets.set("DB_PASSWORD", "hunter2-SUPER-secret-value")
    rid = await held_run(d)
    ap = open_approval(d, rid, cmd="psql postgres://u:hunter2-SUPER-secret-value@db/x -c 'drop table t'")
    await until(lambda: approval_sys_msg(tg, BOSS, ap["id"]))
    txt = "\n".join(m["text"] for m in content_msgs(tg, BOSS, ap["id"]))
    assert "hunter2-SUPER-secret-value" not in txt and "***" in txt
    # format_event cắt dữ liệu dài (vd kết quả MCP thô trong preview)
    long = format_event(make_event("approval.open", "a", {"request_id": "ap_l", "preview": "mcp__vb__dump " + "d" * 5000}, run_id="r"))
    assert len(long) < 1000
    await say(tg, BOSS, "/status")
    st = await rpc(d, "telegram.status")
    assert TOKEN not in str(st)
    # token không nằm trong bất kỳ tin nào gửi đi, cũng không trong hub.db / log (ngoài secrets/)
    for _, body in tg.calls:
        assert TOKEN not in str(body)
    await stop(d)
    hits = []
    for p in hub_home.home.rglob("*"):
        if p.is_file() and "secrets" not in p.parts:
            if TOKEN.encode() in p.read_bytes():
                hits.append(str(p))
    assert not hits, hits
    # lỗi mạng có URL chứa token → gỡ token khỏi thông báo lỗi
    api = TelegramApi("http://127.0.0.1:1", TOKEN, timeout=0.5)
    with pytest.raises(TelegramError) as ei:
        await api.call("getMe")
    assert TOKEN not in str(ei.value)


async def test_agent_in_run_cannot_read_bot_token(make, tg, hub_home):
    rt = FakeRuntime()
    d = await make(runtime=rt)
    d.hub.agents.create({"id": "coder", "name": "Coder"})
    r = d.hub.runs.submit("coder", "đọc token bot")
    await d.hub.runs.wait(r["id"], 10)
    spec = rt.started[-1]
    assert TOKEN not in str(spec.env_extra) and TOKEN not in str(spec)
    tok_file = hub_home.home / "secrets" / "TELEGRAM_BOT_TOKEN"
    assert tok_file.exists() and (sys.platform == "win32" or oct(tok_file.stat().st_mode & 0o777) == "0o600")  # Windows: ACL hồ sơ người dùng
    # sandbox Bash: denyRead secrets/ ; tool Read: permissions.deny
    s = build_settings({}, run_id="r1", socket=hub_home.socket, policy_dir=hub_home.home / "policy", guard_cfg={"hook_timeout_s": 900},
                       approval_timeout_s=300, cwd=hub_home.home / "agents" / "coder" / "workspaces" / "r1")
    assert sb_path(hub_home.home / "secrets") in s["sandbox"]["filesystem"]["denyRead"]
    assert f"Read(/{rule_path(hub_home.home)}/secrets/**)" in s["permissions"]["deny"]
    # bộ phân loại: đọc file token → forbidden
    v = classify("Bash", {"command": f"cat {tok_file}"}, gctx(hub_home, hub_home.home / "agents" / "coder"))
    assert v.forbidden and v.rule == "hub_secret_read", v
    await stop(d)


# ============================================================================ LLM-2: "Luôn cho phép" (chỉ approval đủ điều kiện, 2 bước)
UNCERTAIN_CMD = 'eval "$CMD"'


def open_uncertain(d: Daemon, run_id: str, *, fp: str = "fp-u"):
    run = d.hub.store.get_run(run_id)
    return d.hub.approvals.open(run, tool_name="Bash", tool_input={"command": UNCERTAIN_CMD}, tool_use_id="tu", fingerprint=fp,
                                verdict={"klass": "system", "rule": "eval_dynamic", "verdict": "uncertain", "reason": "lệnh động"}, channel="hook")


def sys_msg_with(tg: FakeTelegram, chat: int, aid: str, labels: list[str]):
    return tg.msg_for(chat, aid, labels)


async def test_always_button_only_when_eligible_and_two_step(make, tg):
    d = await make(runtime=FakeRuntime(hold=True))
    rid = await held_run(d)
    bad = open_approval(d, rid)  # destructive → KHÔNG có nút luôn cho phép
    ok = open_uncertain(d, rid)
    msg = await until(lambda: sys_msg_with(tg, BOSS, ok["id"], ["Cho phép", "Từ chối", "Luôn cho phép…", RULE_BTN]))
    assert "Luôn cho phép" in msg["text"] and UNCERTAIN_CMD not in msg["text"]  # tin có nút: chỉ chữ hub
    await until(lambda: approval_sys_msg(tg, BOSS, bad["id"]))
    assert not any("Luôn" in b["text"] for b in FakeTelegram.buttons(approval_sys_msg(tg, BOSS, bad["id"])))
    # bước 1: chưa quyết, tin hệ thống sửa tại chỗ thành bước 2 nói rõ luật (agent + tool + đúng vân tay)
    await press(tg, BOSS, FakeTelegram.buttons(msg)[2]["callback_data"])
    assert d.hub.approvals.get(ok["id"])["status"] == "open" and d.hub.guard.policy()["always_allow"] == []
    step2 = tg.with_buttons(BOSS, ["Xác nhận LUÔN CHO PHÉP", "Huỷ"])
    assert step2 in tg.edits(BOSS) and "Chắc chắn LUÔN cho phép" in step2["text"]
    assert "ĐÚNG thao tác này" in step2["text"] and "coder" in step2["text"] and ok["action_fingerprint"][:12] in step2["text"]
    # bước 2 → cho phép + luật hẹp, audit kênh telegram
    await press(tg, BOSS, FakeTelegram.buttons(step2)[0]["callback_data"])
    got = d.hub.approvals.get(ok["id"])
    assert got["status"] == "allowed" and got["resolved_channel"] == f"telegram:{BOSS}"
    rules = d.hub.guard.policy()["always_allow"]
    assert len(rules) == 1 and rules[0]["kind"] == "exact" and rules[0]["agent_id"] == "coder" and rules[0]["fingerprint"] == ok["action_fingerprint"]
    assert rules[0]["channel"] == f"telegram:{BOSS}"
    assert any("tạo luật" in b["text"] for b in tg.calls_of("answerCallbackQuery"))
    await stop(d)


async def test_always_forged_or_ineligible_callback_rejected(make, tg):
    d = await make(runtime=FakeRuntime(hold=True))
    rid = await held_run(d)
    bad = open_approval(d, rid, klass="git", cmd="git push --force origin main", fp="fp-g")
    await until(lambda: approval_sys_msg(tg, BOSS, bad["id"]))
    # dữ liệu bịa (không nonce/HMAC) → CallbackStore từ chối
    for data in ("aa:" + bad["id"], "aac:" + bad["id"], "v1.AAAAAAAAAAAAAAAA.0123456789abcdef"):
        await press(tg, BOSS, data)
    rej = {a["data"]["reason"] for a in d.hub.audit.query(kind="telegram.callback_rejected")}
    assert {"malformed", "unknown_or_used"} <= rej
    # nonce HỢP LỆ nhưng cho approval không đủ điều kiện (vd nút cũ/bot lỗi): bước 1 không cấp xác nhận, bước 2 daemon từ chối
    bot = d.hub.telegram
    mk, _ = bot.callbacks.issue([("aa", bad["id"], "x")], BOSS, ttl=60)
    await press(tg, BOSS, mk["inline_keyboard"][0][0]["callback_data"])
    assert tg.with_buttons(BOSS, ["Xác nhận LUÔN CHO PHÉP", "Huỷ"]) is None
    assert any("không dùng được «luôn cho phép»" in b["text"] for b in tg.calls_of("answerCallbackQuery"))
    mk, _ = bot.callbacks.issue([("aac", bad["id"], "x")], BOSS, ttl=60)
    await press(tg, BOSS, mk["inline_keyboard"][0][0]["callback_data"])
    assert d.hub.approvals.get(bad["id"])["status"] == "open"  # không quyết gì
    assert d.hub.guard.policy()["always_allow"] == []
    assert any(b["text"].startswith("Lỗi") for b in tg.calls_of("answerCallbackQuery"))
    await stop(d)


async def test_rule_grant_button_two_steps(make, tg):
    d = await make(runtime=FakeRuntime(hold=True))
    rid = await held_run(d)
    ap = open_approval(d, rid)  # destructive — "luôn cho phép" không có, "không hỏi lại luật" có
    msg = await until(lambda: approval_sys_msg(tg, BOSS, ap["id"]))
    assert "Không hỏi lại luật này" in msg["text"]
    await press(tg, BOSS, FakeTelegram.buttons(msg)[2]["callback_data"])
    assert d.hub.approvals.get(ap["id"])["status"] == "open" and d.hub.guard.rule_grants() == {}
    step2 = tg.with_buttons(BOSS, ["Xác nhận — không hạn", "Xác nhận — 8 giờ", "Huỷ"])
    assert step2 is not None and ap["matched_rule"] in step2["text"] and "kể cả thao tác phá huỷ" in step2["text"]
    await press(tg, BOSS, FakeTelegram.buttons(step2)[1]["callback_data"])
    got = d.hub.approvals.get(ap["id"])
    assert got["status"] == "allowed" and got["resolved_channel"] == f"telegram:{BOSS}"
    g = d.hub.guard.rule_grants()[got["agent_id"]][ap["matched_rule"]]
    assert g["until"] and g["channel"] == f"telegram:{BOSS}"
    await stop(d)


# ============================================================================ /taikhoan (tài khoản Claude)
async def test_accounts_command_lists_and_switches_by_button(make, tg):
    tok_a, tok_b = "sk-ant-oat01-" + "A" * 40, "sk-ant-oat01-" + "B" * 40
    d = await make()
    a = d.hub.accounts.add_token("Công việc", tok_a)["id"]
    b = d.hub.accounts.add_token("Cá nhân <x>", tok_b)["id"]
    d.hub.accounts.use(a)
    await until(lambda: tg.calls_of("getUpdates"))
    await say(tg, BOSS, "/taikhoan")
    msg = tg.sent(BOSS)[-1]
    assert "Tài khoản Claude" in msg["text"] and "Công việc" in msg["text"] and "Cá nhân &lt;x&gt;" in msg["text"]
    assert tok_a not in msg["text"] and tok_b not in msg["text"] and "đang dùng" in msg["text"]
    btns = FakeTelegram.buttons(msg)
    assert [x["text"] for x in btns] == ["Dùng 2"]  # tài khoản đang dùng không có nút; không còn "Đăng nhập của máy"
    await press(tg, BOSS, btns[0]["callback_data"])
    assert d.hub.accounts.active_id() == b and d.hub.secrets.get("CLAUDE_CODE_OAUTH_TOKEN") == tok_b
    au = d.hub.audit.query(kind="account.use")
    assert au and au[0]["channel"] == f"telegram:{BOSS}" and au[0]["actor"] == "user"
    assert any("Đã chuyển sang tài khoản" in t for t in texts(tg, BOSS) + [m.get("text", "") for _, m in tg.calls if _ == "editMessageText"])
    # người ngoài allowlist: không đổi được
    resp = await d.call_as(auth.telegram_caller(d.hub, STRANGER, STRANGER), "account.use", {"id": a})
    assert resp["error"]["code"] == BLOCKED and d.hub.accounts.active_id() == b
    await stop(d)


# ============================================================================ mất đăng nhập Claude — nút Đăng nhập lại / Đổi tài khoản (F1)
async def test_auth_blocked_relogin_url_and_switch_button(make, tg):
    """F1/Q1: tin `auth.blocked` = chữ hub + nút URL «Đăng nhập lại» (`<public_origin>/settings/accounts`) + «Đổi tài khoản» (callback →
    danh sách tài khoản của lệnh taikhoan, đổi vẫn qua nút «Dùng n»). Q3: hub tự đặt `events` KHÔNG có auth.blocked vẫn nhận."""
    tok_a = "sk-ant-oat01-" + "A" * 40
    d = await make(tg_cfg={"events": ["approval.open"]}, cfg={"web": {"public_origin": "https://an.example.com"}})
    a = d.hub.accounts.add_token("Công việc", tok_a)["id"]
    d.hub.accounts.add_token("Cá nhân", "sk-ant-oat01-" + "B" * 40)
    d.hub.accounts.use(a)  # có tài khoản KHÁC để đổi sang
    await until(lambda: tg.calls_of("getUpdates"))
    d.hub.publish(make_event("auth.blocked", None, {"message": "Failed to authenticate /Users/an/.claude/.credentials.json", "run_id": "r_1"}))
    msg = await until(lambda: next((m for m in tg.sent(BOSS) if "Mất đăng nhập Claude" in m["text"]), None))
    assert ".credentials" not in msg["text"] and "r_1" not in msg["text"]
    btns = FakeTelegram.buttons(msg)
    assert btns[0] == {"text": "Đăng nhập lại", "url": "https://an.example.com/settings/accounts"}
    assert btns[1]["text"] == "Đổi tài khoản" and btns[1]["callback_data"].startswith("v1.")
    await press(tg, BOSS, btns[1]["callback_data"])
    lst = await until(lambda: next((m for m in tg.sent(BOSS) if "Tài khoản Claude" in m["text"] and "Dùng" in str(m.get("reply_markup"))), None))
    use = [b for b in FakeTelegram.buttons(lst) if b["text"].startswith("Dùng")]
    assert use  # nút đổi thật = `acu` → account.use (HUMAN_ONLY, audit kênh chat) như lệnh taikhoan
    # nonce «Đổi tài khoản» đã tiêu: bấm lại → bị từ chối, không gửi danh sách lần nữa
    n = len(tg.sent(BOSS))
    await press(tg, BOSS, btns[1]["callback_data"])
    assert len(tg.sent(BOSS)) == n
    await stop(d)


async def test_auth_blocked_account_required_says_login_needed(make, tg, monkeypatch):
    """Bỏ "Đăng nhập của máy" (retire-machine-login): hub chưa có tài khoản Claude → tin "Cần đăng nhập tài khoản Claude" (chữ hub),
    có tài khoản đã thêm mà chưa chọn → nút «Đổi tài khoản» để chọn (không tự chọn)."""
    monkeypatch.delenv("CFHARNESS_TEST_MACHINE_LOGIN", raising=False)
    d = await make(cfg={"web": {"public_origin": "https://an.example.com"}})
    d.hub.accounts.add_token("Công việc", "sk-ant-oat01-" + "A" * 40)  # thêm nhưng CHƯA dùng
    await until(lambda: tg.calls_of("getUpdates"))
    d.hub.publish(make_event("auth.blocked", None, {"message": "<b>x</b> /Users/an/.claude", "account_required": True}))
    msg = await until(lambda: next((m for m in tg.sent(BOSS) if "Cần đăng nhập tài khoản Claude" in m["text"]), None))
    assert "/Users/an" not in msg["text"] and "Mất đăng nhập" not in msg["text"]
    btns = FakeTelegram.buttons(msg)
    assert btns[0]["url"] == "https://an.example.com/settings/accounts" and btns[1]["text"] == "Đổi tài khoản"
    await stop(d)


async def test_auth_blocked_without_origin_keeps_cli_hint(make, tg):
    """Không có public_origin + chỉ có đăng nhập của máy → không nút, chữ giữ `cfharness account login`."""
    d = await make()
    await until(lambda: tg.calls_of("getUpdates"))
    d.hub.publish(make_event("auth.blocked", None, {"message": "x"}))
    msg = await until(lambda: next((m for m in tg.sent(BOSS) if "Mất đăng nhập Claude" in m["text"]), None))
    assert "cfharness account login" in msg["text"] and not FakeTelegram.buttons(msg)
    await stop(d)


async def test_auth_blocked_disabled_by_auth_alerts_false(make, tg):
    d2 = await make(tg_cfg={"auth_alerts": False})
    await until(lambda: tg.calls_of("getUpdates"))
    before = sum("Mất đăng nhập" in m["text"] for m in tg.sent(BOSS))
    d2.hub.publish(make_event("auth.blocked", None, {"message": "x"}))
    d2.hub.publish(make_event("budget.exceeded", None, {"scope": "hub", "used": 2, "limit": 1}))  # tin khác vẫn đi → đã qua hàng đợi
    await until(lambda: any("hết ngân sách" in m["text"] for m in tg.sent(BOSS)))
    assert sum("Mất đăng nhập" in m["text"] for m in tg.sent(BOSS)) == before
    await stop(d2)


# ============================================================================ lô xoá hàng loạt đang giữ (filehub lane) — Cho xoá / Không xoá
LANE_ROOT = "r0abc123def"


def lane_stub(d: Daemon, n: int = 12):
    """Giả `filehub.lane_status` (lô đang giữ của LANE_ROOT) + `filehub.resume` (ghi lại tham số, rồi lô hết giữ) — RPC thật vẫn
    đi qua cổng người + bọc audit của daemon."""
    state = {"runs": [{"run_id": "r_lane", "agent_id": "coder", "folder": "Hồ sơ", "root_id": LANE_ROOT, "held": n,
                       "held_paths": [f"docs/<b>tep{i}</b>.txt" for i in range(min(n, 50))]}], "orphans": []}
    calls: list[dict] = []

    def resume(root_id=None, *, discard=False):
        calls.append({"root_id": root_id, "discard": discard})
        k = state["runs"][0]["held"]
        state["runs"][0]["held"], state["runs"][0]["held_paths"] = 0, []
        return {"discarded": k} if discard else {"released": k}

    d.hub.filehub.lane.status = lambda: state  # type: ignore[method-assign]
    d.hub.filehub.resume = resume  # type: ignore[method-assign]
    return state, calls


def lane_event(n: int = 12):
    return make_event("filehub.blocked", "coder", {"run_id": "r_lane", "folder": "Hồ sơ", "root_id": LANE_ROOT, "reason": "mass_delete",
                                                   "count": n, "limit": 5, "lane": True,
                                                   "paths": [f"docs/<b>tep{i}</b>.txt" for i in range(min(n, 50))]}, source="hub")


async def test_lane_mass_delete_buttons_two_steps_allow(make, tg):
    """Tin báo (đường dẫn sau tiền tố cố định, không nút) + tin hệ thống RIÊNG có Cho xoá / Không xoá. Bước 1 đọc lại danh sách hiện
    tại, KHÔNG gọi filehub.resume; bước 2 → `filehub.resume{root_id}` audit kênh telegram; người ngoài allowlist bị bỏ qua; nonce dùng một lần."""
    d = await make(allowed=(BOSS,))
    _, calls = lane_stub(d)
    await until(lambda: tg.calls_of("getUpdates"))
    d.hub.publish(lane_event())
    sysmsg = await until(lambda: tg.with_buttons(BOSS, ["Cho xoá", "Không xoá"]))
    note = next(m for m in tg.sent(BOSS) if "muốn xoá 12 mục" in m["text"])
    assert not FakeTelegram.buttons(note) and "tep0" in note["text"]
    assert "tep" not in sysmsg["text"] and sysmsg.get("reply_to_message_id") is not None
    cho = next(b for b in FakeTelegram.buttons(sysmsg) if b["text"] == "Cho xoá")
    assert tg.ref_of(cho) == LANE_ROOT and LANE_ROOT not in cho["callback_data"]
    await press(tg, STRANGER, cho["callback_data"])  # ngoài allowlist → bỏ qua, không tiêu nút
    assert not tg.edits(BOSS)
    await press(tg, BOSS, cho["callback_data"])
    assert calls == []  # bước 1 chỉ hỏi
    assert "Chờ xác nhận" in tg.edits(BOSS)[-1]["text"] and not FakeTelegram.buttons(tg.edits(BOSS)[-1])
    confirm_msg = tg.with_buttons(BOSS, ["Xác nhận XOÁ", "Huỷ"])
    assert "Xoá 12 tệp trên Không gian số (vào thùng rác, khôi phục được)?" in confirm_msg["text"] and "tep" not in confirm_msg["text"]
    listing = next(m for m in tg.sent(BOSS) if tg.message_id_of(m) == confirm_msg["reply_to_message_id"])
    assert not FakeTelegram.buttons(listing) and "và 2 mục nữa" in listing["text"] and "tep9" in listing["text"]
    assert "&lt;b&gt;tep0&lt;/b&gt;" in listing["text"]  # đường dẫn là dữ liệu: escape trong <pre>
    await press(tg, BOSS, cho["callback_data"])  # nonce bước 1 đã tiêu (cả nhóm)
    assert len([m for m in tg.sent(BOSS) if [b["text"] for b in FakeTelegram.buttons(m)] == ["Xác nhận XOÁ", "Huỷ"]]) == 1
    ok = FakeTelegram.buttons(confirm_msg)[0]
    await press(tg, BOSS, ok["callback_data"])
    assert calls == [{"root_id": LANE_ROOT, "discard": False}]
    assert "Đã xoá 12 mục trên Không gian số" in tg.edits(BOSS)[-1]["text"]
    au = d.hub.audit.query(kind="filehub.resume")
    assert au and au[0]["channel"] == f"telegram:{BOSS}" and au[0]["actor"] == "user"
    await press(tg, BOSS, ok["callback_data"])  # dùng lại nonce → từ chối
    assert len(calls) == 1
    await stop(d)


async def test_lane_mass_delete_discard_and_nothing_held(make, tg):
    """Không xoá → `filehub.resume{root_id, discard}`; lô đã được quyết nơi khác → báo, không ghi."""
    d = await make()
    state, calls = lane_stub(d, n=3)
    await until(lambda: tg.calls_of("getUpdates"))
    d.hub.publish(lane_event(3))
    sysmsg = await until(lambda: tg.with_buttons(BOSS, ["Cho xoá", "Không xoá"]))
    khong = next(b for b in FakeTelegram.buttons(sysmsg) if b["text"] == "Không xoá")
    await press(tg, BOSS, khong["callback_data"])
    confirm_msg = tg.with_buttons(BOSS, ["Xác nhận KHÔNG XOÁ", "Huỷ"])
    assert "Không xoá — giữ 3 tệp trên Không gian số, bỏ thay đổi của agent" in confirm_msg["text"] and calls == []
    # Huỷ → nút bước 1 trở lại, không ghi
    await press(tg, BOSS, FakeTelegram.buttons(confirm_msg)[1]["callback_data"])
    assert "Đã huỷ" in tg.edits(BOSS)[-1]["text"] and calls == []
    again = [b for b in FakeTelegram.buttons(tg.edits(BOSS)[-1]) if b["text"] == "Không xoá"][0]
    await press(tg, BOSS, again["callback_data"])
    confirm_msg = tg.with_buttons(BOSS, ["Xác nhận KHÔNG XOÁ", "Huỷ"])
    await press(tg, BOSS, FakeTelegram.buttons(confirm_msg)[0]["callback_data"])
    assert calls == [{"root_id": LANE_ROOT, "discard": True}]
    assert "giữ 3 tệp" in tg.edits(BOSS)[-1]["text"]
    assert d.hub.audit.query(kind="filehub.resume")[0]["channel"] == f"telegram:{BOSS}"
    # lô mới rồi được quyết ở web trước khi bấm → bước 1 báo "không còn", không có nút xác nhận, không ghi
    state["runs"][0].update(held=4, held_paths=["a.txt", "b.txt", "c.txt", "d.txt"])
    d.hub.publish(lane_event(4))
    await until(lambda: len([m for m in tg.sent(BOSS) if [b["text"] for b in FakeTelegram.buttons(m)] == ["Cho xoá", "Không xoá"]]) == 2)
    sysmsg = tg.with_buttons(BOSS, ["Cho xoá", "Không xoá"])
    state["runs"][0].update(held=0, held_paths=[])
    await press(tg, BOSS, FakeTelegram.buttons(sysmsg)[0]["callback_data"])
    assert "Không còn lô xoá nào đang giữ" in tg.edits(BOSS)[-1]["text"] and len(calls) == 1
    await stop(d)


async def test_lane_blocked_without_lane_flag_has_no_buttons(make, tg):
    """`filehub.blocked` của chế độ sync cũ (không `lane`) / root lạ → chỉ tin chữ, không nút."""
    d = await make()
    await until(lambda: tg.calls_of("getUpdates"))
    d.hub.publish(make_event("filehub.blocked", None, {"folder": "X", "root_id": LANE_ROOT, "reason": "mass_delete"}, source="hub"))
    ev = lane_event(2)
    ev.payload["root_id"] = "bad root/<x>"
    d.hub.publish(ev)
    await until(lambda: len([m for m in tg.sent(BOSS) if "Không gian số" in m["text"] or "muốn xoá" in m["text"]]) >= 2)
    await asyncio.sleep(0.2)
    assert not any(FakeTelegram.buttons(m) for m in tg.sent(BOSS))
    await stop(d)
