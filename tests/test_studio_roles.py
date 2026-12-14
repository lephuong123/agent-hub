"""plan-studio-portal S6 — quyền theo vai trò trong hub (docs/dev-notes/studio-s56.md).

Daemon IN-PROCESS + FakeRuntime. "Web qua cổng" = RpcClient token web + `_client.portal` (như web/portal.client_meta). Không mạng/claude.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from cfharness import auth
from cfharness.daemon import Daemon
from cfharness.rpc import RpcClient, RpcError
from cfharness.runtime import FakeRuntime
from cfharness.studio import chat_links
from cfharness.studio import permissions as SP
from cfharness.studio.caps import METHOD_CAPS, cap_for, config_cap
from cfharness.studio.roles import ROLE_CAPS, Cap, can, can_assign_role, effective_ok, lock_reason, min_role, weakest

ISOLATED = Path(__file__).parent / "fixtures" / "claude-hub-isolated-run.jsonl"
REALM = "tt"
OWNER, ADMIN, MEM, MEM2, VIEW = "acc_owner001", "acc_admin001", "acc_member01", "acc_member02", "acc_viewer01"


def P(acc: str) -> str:
    return f"portal:{REALM}:{acc}"


# ============================================================================ thuần
def test_role_caps_table():
    assert ROLE_CAPS["viewer"] == {Cap.READ}
    assert can("member", "chat") and can("member", Cap.ESTOP_ON) and not can("member", Cap.ESTOP_OFF)
    assert not can("member", Cap.APPROVE_DESTRUCTIVE) and can("admin", Cap.APPROVE_DESTRUCTIVE)
    assert can("owner", Cap.DELETE_STUDIO) and not can("admin", Cap.DELETE_STUDIO)
    for r in ROLE_CAPS:
        assert not can(r, Cap.MACHINE)  # không vai trò Studio nào làm việc của quản trị máy
    assert not can(None, "read") and not can("root", "read") and not can("owner", "fly")


def test_can_assign_role_single_owner():
    assert can_assign_role("owner", "member", "admin") and can_assign_role("owner", None, "viewer")
    assert can_assign_role("admin", "member", "viewer") and can_assign_role("admin", "admin", "member")
    assert can_assign_role("owner", "admin", None)  # gỡ
    # một chủ duy nhất: đổi vai trò không bao giờ tạo/gỡ owner (chỉ chuyển quyền sở hữu)
    assert not can_assign_role("owner", "admin", "owner") and not can_assign_role("owner", "owner", "admin")
    assert not can_assign_role("admin", "owner", None)
    assert not can_assign_role("member", "viewer", "member") and not can_assign_role("viewer", None, "viewer")
    assert not can_assign_role("owner", None, None) and not can_assign_role("owner", "member", "god")


def test_helpers_and_lock_reason():
    assert min_role("admin", "member") == "member" and min_role(None, "owner") == "viewer"
    assert weakest(["owner", "member", "admin"]) == "member" and weakest([]) == "viewer"
    assert effective_ok(["admin", "member"], Cap.CHAT) and not effective_ok(["admin", "member"], Cap.MANAGE_AGENTS)
    assert not effective_ok([], Cap.CHAT)
    assert lock_reason(Cap.READ, "viewer") is None
    msg = lock_reason(Cap.MANAGE_AGENTS, "member")
    assert "Quản trị" in msg and "Thành viên" in msg
    assert "quản trị máy" in lock_reason(Cap.MACHINE, "owner")
    assert config_cap("web.login_mode") is Cap.MACHINE and config_cap("runtime.claude.binary") is Cap.MACHINE
    assert config_cap("guard.enabled") is Cap.MANAGE_POLICY and config_cap("") is Cap.MACHINE
    assert cap_for("khong.co.method") is Cap.MANAGE_POLICY  # fail-closed


# ============================================================================ daemon
class Env:
    def __init__(self, d: Daemon, paths) -> None:
        self.d, self.paths, self.hub = d, paths, d.hub

    def portal(self, members: list[tuple[str, str]] | None = None, seq: int = 1) -> None:
        self.hub.config.set("web.portal", {"realm": REALM})
        self.hub.config.set("web.login_mode", "portal")
        # S6b: chế độ portal áp addon — Studio thử có AI cloud (ai.claude) để run cloud của FakeRuntime chạy được
        self.hub.studio.write_entitlements(json.dumps({"v": 1, "seq": 1, "entitlements": {"studio": {"ai.claude": "test"}, "people": {}}}))
        if members is not None:
            self.hub.store.state_set("studio.roster", {"seq": seq, "members": [{"account_id": a, "role": r} for a, r in members]})

    async def human(self, method: str, params: dict | None = None):
        return await asyncio.to_thread(RpcClient(self.paths.socket).call, method, params or {})

    async def web(self, acc: str | None, role: str, method: str, params: dict | None = None):
        p = dict(params or {})
        if acc:
            p["_client"] = {"portal": f"{REALM}:{acc}", "portal_role": role}
        return await asyncio.to_thread(RpcClient(self.paths.socket, kind="web").call, method, p)

    async def web_err(self, acc: str, role: str, method: str, params: dict | None = None) -> RpcError:
        with pytest.raises(RpcError) as ei:
            await self.web(acc, role, method, params)
        return ei.value

    def denied(self) -> list[dict]:
        return [dict(r) for r in self.hub.store.conn.execute(
            "SELECT kind, principal, data, outcome FROM audit_log WHERE kind='auth.denied' ORDER BY id").fetchall()]


@pytest.fixture
async def env(hub_home):
    d = Daemon(hub_home, runtime=FakeRuntime(ISOLATED))
    task = asyncio.create_task(d.serve())
    for _ in range(200):
        if hub_home.socket.exists():
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.05)
    yield Env(d, hub_home)
    d.stopping.set()
    try:
        await asyncio.wait_for(task, 20)
    except Exception:
        pass


ROSTER = [(OWNER, "owner"), (ADMIN, "admin"), (MEM, "member"), (MEM2, "member"), (VIEW, "viewer")]


async def test_every_method_has_cap(env):
    """Quét: MỌI method RPC đăng ký trong daemon có dòng tường minh trong METHOD_CAPS (thêm method mới → phải quyết khả năng)."""
    missing = sorted(m for m in env.d.methods if m not in METHOD_CAPS)
    assert not missing, f"method chưa có trong studio/caps.py METHOD_CAPS: {missing}"
    stale = sorted(m for m in METHOD_CAPS if m not in env.d.methods)
    assert not stale, f"METHOD_CAPS có method không còn đăng ký: {stale}"
    # method GHI không bao giờ được xếp `read`
    bad = [m for m in env.d._mutating if m in env.d.methods and METHOD_CAPS[m] is Cap.READ
           and m not in ("studio.portal_login", "web.notify", "perf.report")]
    assert not bad, bad


async def test_web_gate_by_role(env):
    env.portal(ROSTER)
    await env.human("agent.create", {"config": {"id": "w1", "name": "W1", "model": "haiku"}})
    # đọc: mọi vai trò
    assert isinstance(await env.web(VIEW, "viewer", "agent.list"), list)
    # viewer không giao việc; member giao được
    e = await env.web_err(VIEW, "viewer", "run.start", {"agent": "w1", "prompt": "hi"})
    assert e.data["reason"] == "role_forbidden" and "Thành viên" in e.message
    run = await env.web(MEM, "member", "run.start", {"agent": "w1", "prompt": "hi"})
    assert run["id"]
    # member không sửa agent / chính sách / secret; admin được agent nhưng KHÔNG việc quản trị máy
    for m, p in (("agent.create", {"config": {"id": "w2", "name": "W2", "model": "haiku"}}), ("config.set", {"key": "guard.enabled", "value": True}),
                 ("secret.set", {"name": "X_TOKEN", "value": "v"}), ("telegram.disable", {})):
        assert (await env.web_err(MEM, "member", m, p)).data["reason"] == "role_forbidden", m
    await env.web(ADMIN, "admin", "agent.create", {"config": {"id": "w2", "name": "W2", "model": "haiku"}})
    for m, p in (("update.start", {}), ("config.set", {"key": "web.login_mode", "value": "local"}), ("hub.shutdown", {}),
                 ("studio.members_sync", {"seq": 9, "members": []}), ("backup.create", {})):
        e = await env.web_err(OWNER, "owner", m, p)
        assert e.data["reason"] == "role_forbidden" and "quản trị máy" in e.message, m
    # audit: denied ghi principal theo NGƯỜI
    rows = env.denied()
    assert any(r["principal"] == P(VIEW) for r in rows) and any(r["principal"] == P(MEM) for r in rows)
    # lượt thành công cũng ghi principal của người (audit theo người)
    ok = env.hub.store.conn.execute("SELECT principal FROM audit_log WHERE kind LIKE 'agent.create%' AND outcome='ok' ORDER BY id DESC").fetchone()
    assert ok["principal"] == P(ADMIN)


async def test_roster_role_wins_when_lower_and_removed_member_denied(env):
    env.portal(ROSTER)
    # phiên nói admin, sổ nói member → member
    e = await env.web_err(MEM, "admin", "agent.create", {"config": {"id": "x1", "name": "X", "model": "haiku"}})
    assert e.data["role"] == "member"
    # không có trong sổ → từ chối cả đọc
    e = await env.web_err("acc_stranger1", "admin", "agent.list")
    assert "không còn là thành viên" in e.message
    # phiên mang roster_seq mới hơn sổ → tin vai trò trong phiên (sổ chưa kịp đẩy)
    p = {"_client": {"portal": f"{REALM}:acc_newbie001", "portal_role": "member", "portal_seq": "5"}}
    assert isinstance(await asyncio.to_thread(RpcClient(env.paths.socket, kind="web").call, "agent.list", p), list)
    # sổ hạ vai trò → hiệu lực ngay ở lượt sau
    env.portal([(OWNER, "owner"), (ADMIN, "viewer")], seq=2)
    assert (await env.web_err(ADMIN, "admin", "agent.create", {"config": {"id": "x2", "name": "X", "model": "haiku"}})).data["role"] == "viewer"


async def test_estop_on_off_by_role(env):
    env.portal(ROSTER)
    await env.web(MEM, "member", "estop.set", {"on": True, "reason": "web"})
    e = await env.web_err(MEM, "member", "estop.set", {"on": False})
    assert "tắt dừng khẩn cấp" in e.message
    await env.web(ADMIN, "admin", "estop.set", {"on": False})
    assert (await env.web_err(VIEW, "viewer", "estop.set", {"on": True})).data["reason"] == "role_forbidden"


async def test_run_stop_own_or_admin(env):
    env.portal(ROSTER)
    await env.human("agent.create", {"config": {"id": "w1", "name": "W1", "model": "haiku"}})
    run = await env.web(MEM, "member", "run.start", {"agent": "w1", "prompt": "hi"})
    assert SP.run_assigners(env.hub, run["id"]) == {P(MEM)}
    e = await env.web_err(MEM2, "member", "run.stop", {"id": run["id"]})
    assert e.data["reason"] == "role_forbidden"
    e = await env.web_err(MEM2, "member", "run.steer", {"id": run["id"], "text": "x"})
    assert e.data["reason"] == "role_forbidden"
    # chính người giao / quản trị: qua cổng (handler có thể báo run đã xong — không phải lỗi quyền)
    for acc, role in ((MEM, "member"), (ADMIN, "admin")):
        try:
            await env.web(acc, role, "run.stop", {"id": run["id"]})
        except RpcError as err:
            assert (err.data or {}).get("reason") != "role_forbidden"


def _approval(hub, aid: str, run_id: str, risk: str, protected: str | None = None) -> None:
    hub.store.conn.execute(
        "INSERT INTO approval_requests (id, run_id, agent_id, tool_name, action_fingerprint, risk_level, protected_resource_id, status, opened_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)", (aid, run_id, "w1", "Bash", "fp_" + aid, risk, protected, "waiting_human", "2026-12-06T00:00:00Z"))


async def test_approvals_routine_vs_destructive_and_assigner(env):
    env.portal(ROSTER)
    await env.human("agent.create", {"config": {"id": "w1", "name": "W1", "model": "haiku"}})
    run = await env.web(MEM, "member", "run.start", {"agent": "w1", "prompt": "hi"})
    _approval(env.hub, "ap_w", run["id"], "write")
    _approval(env.hub, "ap_d", run["id"], "destructive")
    _approval(env.hub, "ap_p", run["id"], "write", protected="pr_1")
    h = env.hub
    assert SP.block(h, "member", "approval.approve", {"id": "ap_w"}, principal=P(MEM)) is None  # người giao, thao tác thường
    assert "người giao việc" in SP.block(h, "member", "approval.approve", {"id": "ap_w"}, principal=P(MEM2))
    assert "người giao việc" in SP.block(h, "member", "approval.deny", {"id": "ap_w"}, principal=P(MEM2))
    assert SP.block(h, "admin", "approval.approve", {"id": "ap_w"}, principal=P(ADMIN)) is None
    for ap in ("ap_d", "ap_p"):  # phá huỷ / tài nguyên bảo vệ: chỉ admin+
        assert SP.block(h, "member", "approval.approve", {"id": ap}, principal=P(MEM)) is not None
        assert SP.block(h, "admin", "approval.approve", {"id": ap}, principal=P(ADMIN)) is None
    # "luôn cho phép" / grant theo luật = phá huỷ
    assert SP.block(h, "member", "approval.approve", {"id": "ap_w", "always": True}, principal=P(MEM)) is not None
    assert SP.block(h, "member", "approval.approve", {"id": "ap_w", "grant_rule": True}, principal=P(MEM)) is not None
    assert SP.block(h, "member", "approval.approve", {"id": "ap_lạ"}, principal=P(MEM)) is not None  # lạ → phá huỷ (fail-closed)
    # qua daemon: viewer bị chặn, có dòng audit
    e = await env.web_err(VIEW, "viewer", "approval.approve", {"id": "ap_w"})
    assert e.data["reason"] == "role_forbidden"


async def test_questions_assigner_first_then_anyone(env):
    env.portal(ROSTER)
    await env.human("agent.create", {"config": {"id": "w1", "name": "W1", "model": "haiku"}})
    run = await env.web(MEM, "member", "run.start", {"agent": "w1", "prompt": "hi"})
    q = env.hub.questions.open(env.hub.store.get_run(run["id"]), "Chọn A hay B?", ["A", "B"])
    h = env.hub
    assert SP.block(h, "member", "question.answer", {"id": q["id"]}, principal=P(MEM)) is None
    why = SP.block(h, "member", "question.answer", {"id": q["id"]}, principal=P(MEM2))
    assert why and "người giao việc" in why
    assert SP.block(h, "admin", "question.answer", {"id": q["id"]}, principal=P(ADMIN)) is None
    assert SP.block(h, "viewer", "question.answer", {"id": q["id"]}, principal=P(VIEW)) is not None
    h.config.set("studio.assigner_first_s", 0)  # hết cửa sổ → ai có answer_questions
    assert SP.block(h, "member", "question.answer", {"id": q["id"]}, principal=P(MEM2)) is None
    h.config.set("studio.assigner_first_s", 900)
    env.portal([(OWNER, "owner"), (MEM2, "member")], seq=3)  # người giao đã rời Studio → không phải chờ
    assert SP.block(h, "member", "question.answer", {"id": q["id"]}, principal=P(MEM2)) is None


async def test_manager_acts_on_behalf_intersection(env):
    env.portal(ROSTER)
    await env.human("agent.create", {"config": {"id": "mgr", "name": "Mgr", "model": "haiku"}})
    h = env.hub

    def mrun(roles, principals=()):
        rid = "r_mgr" + str(len(roles)) + "".join(r[0] for r in roles)
        h.store.insert_run({"id": rid, "agent_id": "mgr", "kind": "manager", "status": "running", "queued_at": "2026-12-06T00:00:00.000Z",
                            "run_opts": {"hub_self": "manager", "portal_actor": {"principals": list(principals), "roles": list(roles)}}})
        return h.store.get_run(rid)

    r_mem = mrun(["member"], [P(MEM)])
    assert SP.op_block(h, r_mem, "task_create", {}) is None
    assert "agent_create" in SP.op_block(h, r_mem, "agent_create", {})
    assert SP.op_block(h, r_mem, "brand_new_write_tool", {}) is not None  # tool lạ → manage_policy
    r_mix = mrun(["admin", "member"], [P(ADMIN), P(MEM)])  # người thứ hai steer → GIAO quyền
    assert SP.op_block(h, r_mix, "agent_update", {}) is not None
    r_adm = mrun(["admin"], [P(ADMIN)])
    assert SP.op_block(h, r_adm, "agent_update", {}) is None
    assert SP.manager_block(h, r_adm["id"], "config.set", {"key": "web.login_mode", "value": "local"}) is not None  # máy: không ai
    # admin bị hạ trong sổ → thu hẹp ngay
    env.portal([(OWNER, "owner"), (ADMIN, "viewer")], seq=2)
    assert SP.op_block(h, r_adm, "agent_update", {}) is not None
    # run không có khối portal_actor (nhịp/lịch không người) → viewer
    rid = "r_noact"
    h.store.insert_run({"id": rid, "agent_id": "mgr", "kind": "manager", "status": "running", "queued_at": "2026-12-06T00:00:00.000Z",
                        "run_opts": {"hub_self": "manager"}})
    assert SP.op_block(h, h.store.get_run(rid), "task_create", {}) is not None
    assert SP.op_block(h, h.store.get_run(rid), "notify_owner", {}) is None
    # lớp 2 (daemon) cho caller.manager
    d = env.d
    why = d._studio_manager_block(auth.manager_caller("mgr", r_mem["id"]), "agent.create", {"config": {}})
    assert why is not None


async def test_manager_conversation_owner_and_actor(env):
    env.portal(ROSTER)
    h = env.hub
    tok = SP.PORTAL_ACTOR.set({"principal": P(MEM), "account": MEM, "role": "member"})
    try:
        conv = h.manager._new_conv("web", "mgr", "Xin chào")
        assert conv["created_by"] == P(MEM)
        SP.conv_block(h, conv, "nhắn tiếp", chat=True)  # của mình
        pa = SP.actor_for_submit(h, conv, "chat", None)
        assert pa == {"principals": [P(MEM)], "roles": ["member"], "source": "chat"}
    finally:
        SP.PORTAL_ACTOR.reset(tok)
    tok = SP.PORTAL_ACTOR.set({"principal": P(MEM2), "account": MEM2, "role": "member"})
    try:
        with pytest.raises(Exception) as ei:
            SP.conv_block(h, conv, "nhắn tiếp", chat=True)
        assert "người khác" in str(ei.value)
        # "Thử lại ngay" (manager.retry_now) cùng cổng: member khác không chạy lại câu hỏi của hội thoại người khác
        with pytest.raises(Exception) as ei:
            h.manager.retry.retry_now(conv["id"])
        assert "người khác" in str(ei.value)
        legacy = dict(conv, created_by=None)
        with pytest.raises(Exception):
            SP.conv_block(h, legacy, "nhắn tiếp", chat=True)
    finally:
        SP.PORTAL_ACTOR.reset(tok)
    tok = SP.PORTAL_ACTOR.set({"principal": P(ADMIN), "account": ADMIN, "role": "admin"})
    try:
        SP.conv_block(h, conv, "sửa")  # admin+ được
    finally:
        SP.PORTAL_ACTOR.reset(tok)
    # nhịp: người tạo hội thoại gốc; không có → viewer
    assert SP.actor_for_submit(h, {}, "tick", {"tick_convs": [conv["id"]]})["roles"] == ["member"]
    assert SP.actor_for_submit(h, {}, "tick", None)["roles"] == ["viewer"]


# ============================================================================ chat cá nhân
def test_personal_pairing_codes_and_lockout(hub_home):
    from cfharness.hub import Hub

    hub = Hub(hub_home)
    pr = chat_links.PersonalPairing(hub, "telegram")
    c = pr.new_code(MEM, now=1000.0)
    assert chat_links.looks_personal(c["code"]) and c["code"].startswith("U")
    assert pr.take("U0000000000", by="u1", now=1001.0) is None
    assert pr.take(c["code"], by="u2", now=1001.0)["account"] == MEM
    assert pr.take(c["code"], by="u2", now=1002.0) is None  # một lần
    c2 = pr.new_code(MEM, now=1000.0)
    assert pr.take(c2["code"], now=1000.0 + chat_links.PAIR_TTL_S + 1) is None  # hết hạn
    c3 = pr.new_code(MEM2, now=2000.0)
    for _ in range(chat_links.MAX_FAILS_PER_SENDER):
        pr.take("UFFFFFFFFFF", by="evil", now=2001.0)
    assert pr.take(c3["code"], by="evil", now=2002.0) is None  # khoá người đoán sai
    assert pr.take(c3["code"], by="good", now=2002.0)["account"] == MEM2
    pr.link("777", MEM, "777")
    assert pr.account_of("777") == MEM and pr.accounts_in_chat("777") == {MEM}
    assert pr.unlink_account(MEM)[0]["platform_user"] == "777" and pr.account_of("777") is None


async def test_chat_caller_role_from_personal_link(env):
    env.portal(ROSTER)
    h = env.hub
    await env.human("agent.create", {"config": {"id": "w1", "name": "W1", "model": "haiku"}})
    h.config.set("notify.telegram.allowed_chat_ids", ["555", "777"])
    # chat không gắn (quản trị thêm tay) → viewer
    r = await env.d.call_as(auth.telegram_caller(h, "555", "555"), "run.start", {"agent": "w1", "prompt": "x"})
    assert r.get("error", {}).get("data", {}).get("reason") == "role_forbidden"
    # mã cá nhân tạo từ web (khả năng chat) rồi gắn
    code = (await env.web(MEM, "member", "studio.chat_pair_me", {"platform": "telegram"}))["code"]
    assert chat_links.looks_personal(code)
    assert (await env.web_err(VIEW, "viewer", "studio.chat_pair_me", {"platform": "telegram"})).data["reason"] == "role_forbidden"
    bot = h.telegram
    assert bot.portal_pair("777", "777", code, private=True)
    assert chat_links.identity(h, "telegram", "777") == (MEM, "member")
    r = await env.d.call_as(auth.telegram_caller(h, "777", "777"), "run.start", {"agent": "w1", "prompt": "x"})
    assert "result" in r, r
    row = h.store.conn.execute("SELECT principal FROM audit_log WHERE kind='studio.chat_paired'").fetchone()
    assert row["principal"] == P(MEM)
    # người bị gỡ khỏi Studio → liên kết + allowlist gỡ
    await env.human("studio.members_sync", {"seq": 7, "members": [{"account_id": OWNER, "role": "owner"}]})
    assert chat_links.identity(h, "telegram", "777") == (None, "viewer")
    assert "777" not in [str(x) for x in h.config.get("notify.telegram.allowed_chat_ids")]


async def test_web_delegated_owner_action_checked(env):
    """Hub làm thay người (call_as internal, vd "Cho phép" của câu hỏi xin phép) — kiểm theo người đang được phục vụ."""
    env.portal(ROSTER)
    tok = SP.PORTAL_ACTOR.set({"principal": P(MEM), "account": MEM, "role": "member"})
    try:
        r = await env.d.call_as(auth.Caller(via="internal"), "agent.update", {"id": "w1", "changes": {"model": "opus"}})
        assert r["error"]["data"]["reason"] == "role_forbidden"
    finally:
        SP.PORTAL_ACTOR.reset(tok)


async def test_members_sync_moves_schedules_to_owner(env):
    env.portal(ROSTER)
    await env.human("agent.create", {"config": {"id": "w1", "name": "W1", "model": "haiku"}})
    s = await env.web(ADMIN, "admin", "schedule.create", {"name": "Báo cáo", "kind": "agent", "target": "w1", "prompt": "p", "expr": "daily 08:00"})
    assert env.hub.store.conn.execute("SELECT created_by FROM schedules WHERE id=?", (s["id"],)).fetchone()[0] == P(ADMIN)
    r = await env.human("studio.members_sync", {"roster_seq": 5, "members": [{"account_id": OWNER, "role": "owner"}, {"account_id": MEM, "role": "member"}]})
    assert ADMIN in r["removed"] and r["schedules_moved"] == 1
    assert env.hub.store.conn.execute("SELECT created_by FROM schedules WHERE id=?", (s["id"],)).fetchone()[0] == P(OWNER)


async def test_studio_me_for_templates(env):
    env.portal(ROSTER)
    me = await env.web(MEM, "member", "studio.me")
    assert me["role"] == "member" and me["caps"]["chat"] and not me["caps"]["manage_agents"] and me["role_vi"] == "Thành viên"
    assert (await env.web(None, "", "studio.me"))["caps"] is None  # phiên thường
