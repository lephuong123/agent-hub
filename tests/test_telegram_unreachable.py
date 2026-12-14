"""plan-reply-ux D5 — Telegram 400 "chat not found" / 403 "bot was blocked" là lỗi VĨNH VIỄN: không thử lại, đánh dấu chat
`unreachable` (hub_state), hiện ở Cài đặt → Telegram + `hub doctor`, vẫn gửi tới chat còn sống. Server Bot API GIẢ, daemon in-process."""

from __future__ import annotations

import json
import sqlite3

from cfharness.events import make_event
from cfharness.notify.telegram import TelegramError, permanent_chat_error
from cfharness.web import present as P

from telegram_fake import FakeTelegram
from test_telegram import BOSS, OTHER, make, say, stop, tg, until  # noqa: F401 — fixture dùng chung

KEY = "telegram.unreachable"


def _sends(tg: FakeTelegram, chat: int) -> int:
    return len(tg.sent(chat))


def _notify(d, typ: str, run: str):
    return [e for e in d.hub.store.query_events(run_id=run) if e.type == typ]


def test_permanent_chat_error_classification():
    assert permanent_chat_error(TelegramError("sendMessage: Bad Request: chat not found", code=400)) == "chat_not_found"
    assert permanent_chat_error(TelegramError("sendMessage: Forbidden: bot was blocked by the user", code=403)) == "blocked"
    assert permanent_chat_error(TelegramError("Forbidden: bot was kicked from the group chat", code=403)) == "blocked"
    assert permanent_chat_error(TelegramError("Forbidden: user is deactivated", code=403)) == "blocked"
    assert permanent_chat_error(TelegramError("Too Many Requests: retry after 5", code=429, retry_after=5)) is None
    assert permanent_chat_error(TelegramError("Internal Server Error", code=500)) is None
    assert permanent_chat_error(TelegramError("Bad Request: message is too long", code=400)) is None
    assert permanent_chat_error(TelegramError("sendMessage: ConnectError: boom")) is None


async def test_dead_chat_marked_once_live_chat_still_receives(make, tg):
    tg.dead_chats[str(OTHER)] = "not_found"
    d = await make(allowed=(BOSS, OTHER))
    d.hub.publish(make_event("guard.blocked", "coder", {"detail": "chặn ghi policy/", "preview": "echo > policy/x"}, run_id="r1"))
    await until(lambda: _notify(d, "notify.sent", "r1"))
    assert any("Đã chặn" in m["text"] for m in tg.sent(BOSS))
    assert _sends(tg, OTHER) == 1  # một lần, không thử lại 5 lần
    sent = _notify(d, "notify.sent", "r1")[0].payload
    assert sent["chats"] == 1 and sent["unreachable"] == 1
    assert not _notify(d, "notify.failed", "r1")
    st = d.hub.store.state_get(KEY)
    assert st[str(OTHER)]["reason"] == "chat_not_found" and "chat not found" in st[str(OTHER)]["error"]
    # sự kiện sau: chat chết bị bỏ qua hẳn (không gọi API), chat sống vẫn nhận
    d.hub.publish(make_event("guard.blocked", "coder", {"detail": "lần 2", "preview": "x"}, run_id="r2"))
    await until(lambda: _notify(d, "notify.sent", "r2"))
    assert _sends(tg, OTHER) == 1 and sum("lần 2" in m["text"] for m in tg.sent(BOSS)) == 1
    # trạng thái kênh (Cài đặt → Telegram) liệt kê chat không tới được — chỉ id + mã lý do
    s = d.hub.telegram.status()
    assert s["unreachable_chats"] == [{"chat_id": str(OTHER), "reason": "chat_not_found", "at": st[str(OTHER)]["at"]}]
    rows = P.chat_peers([{"chat_id": str(BOSS)}, {"chat_id": str(OTHER)}], s["unreachable_chats"])
    by = {r["chat_id"]: r for r in rows}
    assert by[str(BOSS)]["unreachable"] is None and "chưa từng nhắn /start" in by[str(OTHER)]["unreachable"]
    await stop(d)


async def test_all_chats_dead_fails_permanently_without_retry(make, tg):
    tg.dead_chats[str(BOSS)] = "blocked"
    d = await make(allowed=(BOSS,))
    d.hub.publish(make_event("guard.blocked", "coder", {"detail": "x", "preview": "y"}, run_id="r3"))
    await until(lambda: _notify(d, "notify.failed", "r3"))
    await until(lambda: d.hub.telegram.notifier.queue is not None and d.hub.telegram.notifier.queue.empty())
    fails = _notify(d, "notify.failed", "r3")
    assert len(fails) == 1 and fails[0].payload["permanent"] is True and fails[0].payload["retry_in_s"] is None
    assert _sends(tg, BOSS) == 1
    assert d.hub.store.state_get(KEY)[str(BOSS)]["reason"] == "blocked"
    # Review P6: chat đã biết là chết → sự kiện sau KHÔNG thêm notify.failed/cảnh báo, không gọi API
    d.hub.publish(make_event("guard.blocked", "coder", {"detail": "x2", "preview": "y"}, run_id="r3b"))
    await until(lambda: _notify(d, "notify.sent", "r3b"))
    assert not _notify(d, "notify.failed", "r3b") and _sends(tg, BOSS) == 1
    assert _notify(d, "notify.sent", "r3b")[0].payload["unreachable"] == 1
    await stop(d)


async def test_chat_messaging_bot_clears_unreachable(make, tg):
    tg.dead_chats[str(OTHER)] = "not_found"
    d = await make(allowed=(BOSS, OTHER))
    d.hub.publish(make_event("guard.blocked", "coder", {"detail": "a", "preview": "b"}, run_id="r4"))
    await until(lambda: (d.hub.store.state_get(KEY) or {}).get(str(OTHER)))
    tg.dead_chats.clear()  # người đó vừa /start bot
    await until(lambda: tg.calls_of("getUpdates"))
    await say(tg, OTHER, "/trangthai")
    await until(lambda: str(OTHER) not in (d.hub.store.state_get(KEY) or {}))
    d.hub.publish(make_event("guard.blocked", "coder", {"detail": "sau start", "preview": "b"}, run_id="r5"))
    await until(lambda: any("sau start" in m["text"] for m in tg.sent(OTHER)))
    await stop(d)


async def test_transient_error_still_retried(make, tg):
    tg.fail_send = 1  # 500 → thử lại như cũ (không phải lỗi vĩnh viễn)
    d = await make()
    d.hub.publish(make_event("guard.blocked", "coder", {"detail": "x", "preview": "y"}, run_id="r6"))
    await until(lambda: _notify(d, "notify.sent", "r6"))
    assert [e.type for e in d.hub.store.query_events(run_id="r6") if e.type.startswith("notify.")] == ["notify.failed", "notify.sent"]
    assert not d.hub.store.state_get(KEY)
    await stop(d)


def test_hub_doctor_reports_unreachable_chats(hub_home):
    import yaml

    from cfharness.hub import Hub
    from cfharness.hub_doctor import run as doctor

    hub_home.config.write_text(yaml.safe_dump({"notify": {"telegram": {"allowed_chat_ids": [str(BOSS), str(OTHER)]}}}))
    h = Hub(hub_home)
    h.store.state_set(KEY, {str(OTHER): {"reason": "chat_not_found", "at": "2026-12-12T00:00:00Z"}})
    h.store.close()
    r = doctor(hub_home)
    it = [c for c in r["checks"] if c["id"] == "telegram_unreachable"]
    assert it and it[0]["level"] == "warning" and str(OTHER) in it[0]["detail"] and "/start" in it[0]["fix"]
    # mọi chat đều chết → lỗi (cảnh báo an ninh không tới ai)
    c = sqlite3.connect(hub_home.db)
    c.execute("UPDATE hub_state SET value=? WHERE key=?", (json.dumps({str(BOSS): {"reason": "blocked"}, str(OTHER): {"reason": "chat_not_found"}}), KEY))
    c.commit()
    c.close()
    it = [x for x in doctor(hub_home)["checks"] if x["id"] == "telegram_unreachable"][0]
    assert it["level"] == "error" and "KHÔNG chat nào nhận cảnh báo an ninh" in it["detail"]


def test_hub_doctor_unreachable_level_follows_security_chats(hub_home):
    """Review P6: mức lỗi tính trên tập chat nhận cảnh báo an ninh (nhóm riêng của hub khi `allow_groups`), không trên cả allowlist."""
    import yaml

    from cfharness.hub import Hub
    from cfharness.hub_doctor import run as doctor

    grp = "-100123"
    hub_home.config.write_text(yaml.safe_dump({"notify": {"telegram": {"allowed_chat_ids": [str(BOSS), str(OTHER), grp], "allow_groups": True}}}))
    h = Hub(hub_home)
    h.store.state_set(KEY, {grp: {"reason": "blocked"}})  # nhóm an ninh chết, chat riêng còn sống → vẫn là LỖI
    h.store.close()
    it = [x for x in doctor(hub_home)["checks"] if x["id"] == "telegram_unreachable"][0]
    assert it["level"] == "error" and "KHÔNG chat nào nhận cảnh báo an ninh" in it["detail"] and "2 chat khác" in it["detail"]
    c = sqlite3.connect(hub_home.db)  # chat riêng chết, nhóm an ninh còn sống → chỉ cảnh báo
    c.execute("UPDATE hub_state SET value=? WHERE key=?", (json.dumps({str(BOSS): {"reason": "blocked"}, str(OTHER): {"reason": "chat_not_found"}}), KEY))
    c.commit()
    c.close()
    it = [x for x in doctor(hub_home)["checks"] if x["id"] == "telegram_unreachable"][0]
    assert it["level"] == "warning" and "1 chat khác vẫn nhận" in it["detail"]


async def test_security_alerts_undeliverable_flag_for_web_banner(make, tg):
    """F5: mọi chat nhận cảnh báo an ninh đều chết → estop.get mang `alerts_undeliverable` (chỉ tên kênh) → banner ở mọi trang."""
    from test_telegram import rpc

    d = await make(allowed=(BOSS, OTHER))
    assert (await rpc(d, "estop.get"))["alerts_undeliverable"] == []
    d.hub.telegram.mark_unreachable(BOSS, "blocked", "Forbidden: bot was blocked by the user")
    assert d.hub.telegram.security_undeliverable() is False  # còn một chat sống
    d.hub.telegram.mark_unreachable(OTHER, "chat_not_found", "Bad Request: chat not found")
    r = await rpc(d, "estop.get")
    assert r["alerts_undeliverable"] == ["telegram"] and "Forbidden" not in json.dumps(r)
    d.hub.telegram.mark_reachable(OTHER)
    assert (await rpc(d, "estop.get"))["alerts_undeliverable"] == []
    await stop(d)


def test_base_template_has_alerts_lost_banner():
    from pathlib import Path

    t = (Path(__file__).resolve().parents[1] / "src" / "cfharness" / "web" / "templates" / "base.html").read_text(encoding="utf-8")
    assert "badge.alerts_lost" in t and 'id="alerts-lost-{{ ch }}"' in t and 'href="/settings/notifications/{{ ch }}"' in t
