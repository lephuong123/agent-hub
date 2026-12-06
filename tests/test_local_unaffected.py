"""plan-studio-portal S6: `web.login_mode=local` (cài đơn lẻ, không cổng) — mô hình MỘT người giữ nguyên, không nhánh quyền Studio nào chạy.

Cổng vai trò (`studio.permissions.block`) bị thay bằng hàm ném lỗi: mọi thao tác dưới đây phải KHÔNG gọi tới nó.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from cfharness import auth
from cfharness.daemon import Daemon
from cfharness.rpc import RpcClient
from cfharness.runtime import FakeRuntime
from cfharness.studio import permissions as SP

ISOLATED = Path(__file__).parent / "fixtures" / "claude-hub-isolated-run.jsonl"


@pytest.fixture
async def d(hub_home, monkeypatch):
    def boom(*a, **k):  # pragma: no cover — chạy tới đây = local bị ảnh hưởng
        raise AssertionError("cổng vai trò Studio chạy ở login_mode=local")

    monkeypatch.setattr(SP, "block", boom)
    monkeypatch.setattr(SP, "manager_block", boom)
    dm = Daemon(hub_home, runtime=FakeRuntime(ISOLATED))
    task = asyncio.create_task(dm.serve())
    for _ in range(200):
        if hub_home.socket.exists():
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.05)
    yield dm
    dm.stopping.set()
    try:
        await asyncio.wait_for(task, 20)
    except Exception:
        pass


async def _call(d, method, params=None, kind="human"):
    return await asyncio.to_thread(RpcClient(d.paths.socket, kind=kind).call, method, params or {})


async def test_local_unaffected(d):
    h = d.hub
    assert h.config.get("web.login_mode") in (None, "local") and not SP.active(h)
    # web (token web, không khối portal) và CLI: toàn quyền như trước
    await _call(d, "agent.create", {"config": {"id": "w1", "name": "W1", "model": "haiku"}}, kind="web")
    await _call(d, "config.set", {"key": "guard.enabled", "value": True}, kind="web")
    run = await _call(d, "run.start", {"agent": "w1", "prompt": "hi"}, kind="web")
    await _call(d, "estop.set", {"on": True, "reason": "t"}, kind="web")
    await _call(d, "estop.set", {"on": False}, kind="web")
    s = await _call(d, "schedule.create", {"name": "Lịch", "kind": "agent", "target": "w1", "prompt": "p", "expr": "daily 08:00"}, kind="web")
    assert h.store.conn.execute("SELECT created_by FROM schedules WHERE id=?", (s["id"],)).fetchone()[0] == "user"  # như trước
    # principal audit giữ dạng cũ (không portal:)
    rows = h.store.conn.execute("SELECT principal FROM audit_log WHERE principal LIKE 'portal:%'").fetchall()
    assert rows == []
    # Telegram/Slack: người trong allowlist = chủ máy (không tra ghép nối cá nhân)
    h.config.set("notify.telegram.allowed_chat_ids", ["555"])
    r = await d.call_as(auth.telegram_caller(h, "555", "555"), "estop.set", {"on": False})
    assert "result" in r, r
    # bot: mã cá nhân bị bỏ qua ở local (không gắn gì)
    assert h.telegram.portal_pair("888", "888", "U0123456789", private=True) is False
    # điều phối viên: hội thoại không có người tạo, run không mang khối portal_actor, không chặn tool
    conv = h.manager._new_conv("web", "w1", "x")
    assert conv.get("created_by") is None
    assert SP.actor_for_submit(h, conv, "chat", None) is None
    assert SP.op_block(h, {"id": run["id"]}, "agent_create", {}) is None
    SP.conv_block(h, dict(conv, created_by="portal:tt:someone"), "sửa")  # local: không chặn
    # web: không có vai trò Studio → template thấy mọi nút (can = True, không lý do khoá)
    me = await _call(d, "studio.me", {}, kind="web")
    assert me["caps"] is None and me["portal"] is False
    from cfharness.web.app import _role_helpers

    hlp = _role_helpers(None)
    assert hlp["can"]("manage_policy") and hlp["lock_reason"]("estop_off") is None and hlp["act_lock"]("approve") is None
