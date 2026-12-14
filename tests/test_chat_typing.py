"""plan-reply-ux D7 — "đang gõ…" của điều phối viên trên Telegram được nhắc lại suốt lượt dài: không tắt sau 3 phút, một lỗi mạng lẻ
không tắt hẳn, thôi nhắc khi lượt đã xong / dừng chờ duyệt, theo sang run tiếp nối sau duyệt. Không gọi Telegram (bot giả)."""

from __future__ import annotations

import asyncio

import pytest

from cfharness.chat import manager_chat
from cfharness.chat.manager_chat import ManagerChat
from cfharness.hub import Hub


class FakeBot:
    NAME = "telegram"
    TYPING_EVERY_S = 0.01

    def __init__(self, hub: Hub, fail: set[int] | None = None) -> None:
        self.hub = hub
        self.calls = 0
        self.fail = fail or set()

    def _state(self, key: str) -> dict:
        v = self.hub.store.state_get(key) or {}
        return v if isinstance(v, dict) else {}

    async def typing(self, api, chat, *, reply_to=None) -> None:
        self.calls += 1
        if self.calls in self.fail:
            raise OSError("mạng chập chờn")


@pytest.fixture
def hub(hub_home):
    h = Hub(hub_home)
    yield h
    h.store.close()


def _run(hub: Hub, rid: str, status: str, **kw) -> None:
    if hub.store.get_agent("boss") is None:
        hub.agents.create({"id": "boss", "name": "boss"})
    cols = {"id": rid, "agent_id": "boss", "status": status, "prompt": "x", "queued_at": "2026-12-13T00:00:00Z", **kw}
    hub.store.conn.execute(f"INSERT INTO runs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", tuple(cols.values()))


def test_telegram_typing_window_covers_long_turns():
    assert manager_chat.TYPING_MAX_S >= 1800 and manager_chat.TYPING_FAIL_MAX >= 2


async def test_typing_survives_single_error_and_stops_when_turn_ends(hub):
    bot = FakeBot(hub, fail={2})
    mc = ManagerChat(bot)
    _run(hub, "r1", "running")
    mc._put(mc.RUNS, "r1", {"chat": "1"})
    task = asyncio.create_task(mc._typing("1", "r1", None))
    for _ in range(200):
        if bot.calls >= 5:
            break
        await asyncio.sleep(0.01)
    assert bot.calls >= 5  # lỗi lần 2 không làm tắt hẳn "đang gõ…"
    hub.store.update_run("r1", {"status": "completed"})
    await asyncio.wait_for(task, 2)  # lượt đã xong → thôi nhắc (dù RUNS chưa gỡ)
    n = bot.calls
    await asyncio.sleep(0.05)
    assert bot.calls == n


async def test_typing_gives_up_after_consecutive_errors(hub):
    bot = FakeBot(hub, fail={1, 2, 3, 4, 5})
    mc = ManagerChat(bot)
    _run(hub, "r1", "running")
    mc._put(mc.RUNS, "r1", {"chat": "1"})
    await asyncio.wait_for(mc._typing("1", "r1", None), 2)
    assert bot.calls == manager_chat.TYPING_FAIL_MAX


async def test_typing_follows_continuation_and_stops_on_waiting_human(hub):
    mc = ManagerChat(FakeBot(hub))
    _run(hub, "r2", "running")
    _run(hub, "r1", "resumed", continued_in_run_id="r2")
    assert mc._turn_live("r1")  # lượt tiếp nối sau duyệt đang chạy → vẫn "đang gõ…"
    hub.store.update_run("r2", {"status": "waiting_human"})
    assert not mc._turn_live("r1")  # dừng chờ người duyệt → không giả vờ đang trả lời
    assert mc._turn_live("r_unknown")  # chưa thấy run (bot test, DB chưa ghi) → coi như còn
    _run(hub, "r3", "queued")
    assert mc._turn_live("r3")


async def test_typing_restarts_after_human_approves_mid_turn(hub):
    """followups F3: vòng "đang gõ…" dừng khi lượt chờ duyệt; người duyệt → `run.resumed` → bật lại vòng cho lượt gốc (không chạy hai vòng)."""
    from cfharness.events import make_event

    bot = FakeBot(hub)
    tasks: list[asyncio.Task] = []
    bot.api = lambda: object()
    bot._spawn = lambda coro: tasks.append(asyncio.ensure_future(coro))
    mc = ManagerChat(bot)
    _run(hub, "r1", "waiting_human")
    mc._put(mc.RUNS, "r1", {"chat": "7", "reply_to": 3})
    await asyncio.wait_for(mc._typing("7", "r1", None), 2)  # chờ duyệt → không gõ
    assert bot.calls == 0
    _run(hub, "r2", "running", parent_run_id="r1")
    hub.store.update_run("r1", {"status": "resumed", "continued_in_run_id": "r2"})
    mc.on_event(make_event("run.resumed", "boss", {"from_run_id": "r1", "run_id": "r2", "reason": "approval"}, run_id="r1"))
    mc.on_event(make_event("run.resumed", "boss", {"from_run_id": "r1", "run_id": "r2", "reason": "approval"}, run_id="r1"))
    for _ in range(200):
        if bot.calls >= 3:
            break
        await asyncio.sleep(0.01)
    assert bot.calls >= 3 and mc._typing_on == {"r1"}
    # lượt tiếp nối của lượt tiếp nối (duyệt lần 2) vẫn tìm về lượt gốc; run lạ (không do chat khởi tạo) → không làm gì
    _run(hub, "r3", "queued", parent_run_id="r2")
    assert mc._tracked_root("r3") == "r1" and mc._tracked_root("r_khac") is None
    hub.store.update_run("r2", {"status": "completed"})
    await asyncio.wait_for(asyncio.gather(*tasks), 2)
    assert mc._typing_on == set()
