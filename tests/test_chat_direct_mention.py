"""Lệnh trực tiếp `@agent` / `@team` qua Telegram + Slack (docs/dev-notes/plan-mention-direct.md PR4).

Server Bot API / Slack GIẢ (tests/telegram_fake.py, tests/slack_fake.py), daemon thật IN-PROCESS + FakeRuntime — không gọi
Telegram/Slack/claude thật. Lõi `@` ở daemon (manager/direct.py); ở đây chỉ kiểm phần chat: gợi ý đích bằng nút số, trả lời vào tin kết
quả → nói tiếp với agent, tiền tố `>>` của Slack, `@tênbot` ở nhóm Telegram, WT-8 (chữ agent không cùng tin với nút), người lạ bị bỏ qua.
"""

from __future__ import annotations

import asyncio

from cfharness.chat.slack.bot import direct_prefixes, rewrite_direct
from cfharness.events import make_event

import test_slack as S
from test_slack import deliver, sk  # noqa: F401  (fixture)
from test_slack import make as smake  # noqa: F401  (fixture Slack — tên khác fixture Telegram)
from test_telegram import BOSS, STRANGER, make, rpc, say, tg, until  # noqa: F401  (fixture dùng lại)


def _user_texts(d, conv_id: str) -> list[str]:
    return [r[0] for r in d.hub.store.conn.execute(
        "SELECT text FROM manager_messages WHERE conversation_id=? AND role='user' ORDER BY id", (conv_id,))]


def _mid(tg, msg: dict) -> int:
    return tg.message_id_of(msg)


async def mk_tg(make, tg, **kw):
    d = await make(**kw)
    d.hub.agents.create({"id": "boss", "name": "Điều phối", "model": "haiku", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    d.hub.agents.create({"id": "nghien-cuu", "name": "Nghiên cứu", "description": "Tóm tắt tài liệu"})
    d.hub.agents.create({"id": "nghiep-vu", "name": "Nghiệp vụ"})
    await rpc(d, "manager.set", {"agent_id": "boss"})
    await until(lambda: tg.calls_of("getUpdates"))
    return d


def _done_msgs(tg, chat) -> list[dict]:
    return [m for m in tg.sent(chat) if "Lệnh trực tiếp → nghien-cuu" in (m.get("text") or "") and "đã xong" in (m.get("text") or "")]


# ============================================================================ Telegram
async def test_tg_unknown_target_buttons_resend_same_request(make, tg):
    d = await mk_tg(make, tg)
    await say(tg, BOSS, "@nghi tóm tắt 3 PR mới nhất")
    msg = await until(lambda: next((m for m in tg.sent(BOSS) if tg.buttons(m) and "Không giao được" in m["text"]), None))
    # chữ hub + danh sách id đánh số; nút chỉ mang SỐ (WT-8); không tạo run nào, không chuyển cho điều phối viên
    assert "1. @nghien-cuu" in msg["text"] and "2. @nghiep-vu" in msg["text"]
    labels = [b["text"] for b in tg.buttons(msg)]
    assert labels == ["1", "2"]
    assert not d.hub.store.list_runs(agent_id="nghien-cuu") and not d.hub.store.list_runs(agent_id="boss")
    # bấm "1" → gửi lại ĐÚNG yêu cầu cho nghien-cuu
    btn = tg.buttons(msg)[0]
    uid = tg.press(BOSS, btn["callback_data"], message_id=_mid(tg, msg))
    await until(lambda: tg.processed(uid))
    runs = await until(lambda: d.hub.store.list_runs(agent_id="nghien-cuu"))
    assert runs[0]["prompt"] == "tóm tắt 3 PR mới nhất"
    assert (runs[0]["run_opts"] or {}).get("direct")
    assert any("Gửi lại cho nghien-cuu" in e["text"] for e in tg.edits(BOSS))
    conv = d.hub.store.state_get("telegram.mgr_conv")[str(BOSS)]
    assert _user_texts(d, conv)[-1] == "@nghien-cuu tóm tắt 3 PR mới nhất"
    # nonce một lần: bấm lại (cả nút "2" cùng nhóm) → bị từ chối, không có run mới
    for b in tg.buttons(msg):
        u2 = tg.press(BOSS, b["callback_data"], message_id=_mid(tg, msg))
        await until(lambda: tg.processed(u2))
    await asyncio.sleep(0.2)
    assert len(d.hub.store.list_runs(agent_id="nghien-cuu")) == 1 and not d.hub.store.list_runs(agent_id="nghiep-vu")
    assert d.hub.store.state_get("telegram.mgr_directpick") == {}
    rej = d.hub.store.conn.execute("SELECT COUNT(*) FROM audit_log WHERE kind='telegram.callback_rejected'").fetchone()[0]
    assert rej >= 2


async def test_tg_no_candidates_only_error(make, tg):
    d = await mk_tg(make, tg)
    await say(tg, BOSS, "@zzzqqq làm gì đó")
    m = await until(lambda: next((m for m in tg.sent(BOSS) if "Không giao được" in m["text"]), None))
    assert not tg.buttons(m) and "zzzqqq" in m["text"]
    assert not d.hub.store.list_runs(agent_id="boss")


async def test_tg_reply_to_direct_result_continues_agent(make, tg):
    d = await mk_tg(make, tg)
    await say(tg, BOSS, "@nghien-cuu viết hàm cộng")
    done = await until(lambda: _done_msgs(tg, BOSS), timeout=15)
    first = d.hub.store.list_runs(agent_id="nghien-cuu")[0]
    # tin kết quả: dòng hub + tiền tố cố định trước chữ agent, KHÔNG nút (WT-8); không bị coi là lượt của điều phối viên
    m = done[0]
    assert not tg.buttons(m) and m["text"].startswith("<b>📣 Lệnh trực tiếp → nghien-cuu</b>")
    assert not d.hub.store.list_runs(agent_id="boss")
    conv = d.hub.store.state_get("telegram.mgr_conv")[str(BOSS)]
    await until(lambda: d.hub.store.get_run(first["id"])["status"] == "completed")
    await say(tg, BOSS, "thêm test cho hàm đó", reply_to=_mid(tg, m))
    runs = await until(lambda: [r for r in d.hub.store.list_runs(agent_id="nghien-cuu") if r["id"] != first["id"]])
    assert runs[0]["parent_run_id"] == first["id"] and runs[0]["prompt"] == "thêm test cho hàm đó"
    assert _user_texts(d, conv)[-1] == "@nghien-cuu thêm test cho hàm đó"
    assert not d.hub.store.list_runs(agent_id="boss")  # không qua điều phối viên


async def test_tg_reply_to_team_result_goes_to_manager(make, tg):
    d = await mk_tg(make, tg)
    await say(tg, BOSS, "chào")
    await until(lambda: d.hub.store.list_runs(agent_id="boss"))
    conv = d.hub.store.state_get("telegram.mgr_conv")[str(BOSS)]
    n0 = len(d.hub.store.list_runs(agent_id="boss"))
    d.hub.publish(make_event("manager.reply", "boss", {"conversation_id": conv, "run_id": None, "text": "✅ Team **web** đã xong",
                                                       "channel": f"telegram:{BOSS}", "kind": "notify", "notify_kind": "direct_done",
                                                       "direct": True, "target_kind": "team", "target": "web", "task_id": "t_x"}))
    m = await until(lambda: next((m for m in tg.sent(BOSS) if "Team" in m["text"] and "đã xong" in m["text"]), None))
    assert not d.hub.store.state_get("telegram.mgr_directmap")
    await say(tg, BOSS, "tóm tắt lại giúp", reply_to=_mid(tg, m))
    await until(lambda: len(d.hub.store.list_runs(agent_id="boss")) > n0)
    assert _user_texts(d, conv)[-1] == "tóm tắt lại giúp"


async def test_tg_group_leading_bot_mention_stripped(make, tg):
    d = await mk_tg(make, tg)
    await until(lambda: d.hub.telegram.info.get("bot_username"))
    assert d.hub.telegram.direct_text("@hub_test_bot @nghien-cuu làm X") == "@nghien-cuu làm X"
    assert d.hub.telegram.direct_text("@HUB_TEST_BOT chào") == "chào"
    assert d.hub.telegram.direct_text("@hub_test_botx chào") == "@hub_test_botx chào"
    await say(tg, BOSS, "@hub_test_bot @nghien-cuu tra cứu")
    runs = await until(lambda: d.hub.store.list_runs(agent_id="nghien-cuu"))
    assert runs[0]["prompt"] == "tra cứu"


async def test_tg_stranger_mention_ignored(make, tg):
    d = await mk_tg(make, tg)
    await say(tg, STRANGER, "@nghien-cuu xoá hết")
    await asyncio.sleep(0.3)
    assert tg.sent(STRANGER) == [] and not d.hub.store.list_runs(agent_id="nghien-cuu")


async def test_tg_help_mentions_direct(make, tg):
    await mk_tg(make, tg)
    await say(tg, BOSS, "/help")
    t = next(m["text"] for m in tg.sent(BOSS) if "@agent" in m["text"])
    assert "@team:" in t and "\\@" in t


# ============================================================================ Slack
def test_slack_rewrite_direct_prefixes():
    P = direct_prefixes([">>"])
    assert rewrite_direct(">>nghien-cuu làm X", "UBOT", P) == "@nghien-cuu làm X"
    assert rewrite_direct("&gt;&gt;team:web làm", "UBOT", P) == "@team:web làm"  # Slack gửi `>` dạng `&gt;`
    assert rewrite_direct("<@UBOT> >>a1 x", "UBOT", P) == "@a1 x"
    assert rewrite_direct("<@UBOT> @a1 x", "UBOT", P) == "@a1 x"
    assert rewrite_direct(">> có cách", "UBOT", P) == ">> có cách"
    assert rewrite_direct("xem >>a1", "UBOT", P) == "xem >>a1"
    assert rewrite_direct("@a1 x", None, P) == "@a1 x"
    assert direct_prefixes(["a", "@x", "/", " ", "\\\\", ">>", ">>", "!!!!!!!!!"]) == [">>"]
    assert direct_prefixes("không phải list") == [">>"] and direct_prefixes([]) == []


async def mk_sl(smake):
    d = await smake()
    d.hub.agents.create({"id": "boss", "name": "Điều phối", "model": "haiku", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    d.hub.agents.create({"id": "nghien-cuu", "name": "Nghiên cứu"})
    d.hub.agents.create({"id": "nghiep-vu", "name": "Nghiệp vụ"})
    await S.rpc(d, "manager.set", {"agent_id": "boss"})
    return d


async def test_slack_prefix_rewrite_runs_agent_and_thread_reply_continues(smake, sk):  # noqa: F811
    d = await mk_sl(smake)
    await deliver(sk, sk.user_message(S.DM_BOSS, S.BOSS, "&gt;&gt;nghien-cuu viết hàm cộng"))
    first = (await S.until(lambda: d.hub.store.list_runs(agent_id="nghien-cuu")))[0]
    assert first["prompt"] == "viết hàm cộng" and not d.hub.store.list_runs(agent_id="boss")
    done = await S.until(lambda: next((m for m in sk.sent(S.DM_BOSS) if "Lệnh trực tiếp" in sk.text_of(m)
                                       and "đã xong" in sk.text_of(m)), None), timeout=15)
    assert not sk.buttons(done)
    await S.until(lambda: d.hub.store.get_run(first["id"])["status"] == "completed")
    await deliver(sk, sk.user_message(S.DM_BOSS, S.BOSS, "thêm test", thread_ts=done["_ts"]))
    runs = await S.until(lambda: [r for r in d.hub.store.list_runs(agent_id="nghien-cuu") if r["id"] != first["id"]])
    assert runs[0]["parent_run_id"] == first["id"] and runs[0]["prompt"] == "thêm test"
    assert not d.hub.store.list_runs(agent_id="boss")
    # chữ `@agent` gõ thẳng vẫn chạy
    await deliver(sk, sk.user_message(S.DM_BOSS, S.BOSS, "@nghiep-vu kiểm tra"))
    assert (await S.until(lambda: d.hub.store.list_runs(agent_id="nghiep-vu")))[0]["prompt"] == "kiểm tra"


async def test_slack_unknown_target_buttons(smake, sk):  # noqa: F811
    d = await mk_sl(smake)
    await deliver(sk, sk.user_message(S.DM_BOSS, S.BOSS, ">>nghi làm X"))
    msg = await S.until(lambda: next((m for m in sk.sent(S.DM_BOSS) if sk.buttons(m)), None))
    assert "@nghien-cuu" in sk.text_of(msg) and [b["text"]["text"] for b in sk.buttons(msg)] == ["1", "2"]
    await deliver(sk, sk.press(S.DM_BOSS, S.BOSS, sk.buttons(msg)[1]["value"], msg["_ts"]))
    runs = await S.until(lambda: d.hub.store.list_runs(agent_id="nghiep-vu"))
    assert runs[0]["prompt"] == "làm X" and not d.hub.store.list_runs(agent_id="nghien-cuu")


async def test_slack_stranger_ignored(smake, sk):  # noqa: F811
    d = await mk_sl(smake)
    await deliver(sk, sk.user_message(S.DM_STRANGER, S.STRANGER, ">>nghien-cuu xoá hết"))
    assert sk.sent(S.DM_STRANGER) == [] and not d.hub.store.list_runs(agent_id="nghien-cuu")
