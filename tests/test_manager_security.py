"""M7 MGR-CORE — rủi ro an toàn của điều phối viên: mỗi ca phải bị DAEMON từ chối + audit actor `manager:<agent>`.

Hai lớp được kiểm riêng:
- lớp 1 (tool hub-self → `managerself.call` → `ManagerOps`): tool không tồn tại / trường cấm → `manager.denied` + `manager.action{ok:false}`;
- lớp 2 (`Daemon._dispatch` với `Caller.manager`): gọi THẲNG method nhạy cảm như thể lớp 1 bị lách → `MANAGER_ALLOWED` + `check_rpc`
  → `auth.denied` (audit actor manager:<agent>). Test `test_layer2_*` vô hiệu lớp 1 để chứng minh lớp 2 tự đứng được.
Không gọi claude thật.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest

from cfharness import auth
from cfharness.errors import BLOCKED, HubError
from cfharness.guard.classifier import GuardContext, classify
from cfharness.guard.policy import PolicyStore
from cfharness import transport
from m7_fake import close, make_daemon, manager_run, rpc, tool, wait_status


@pytest.fixture
async def env(hub_home):
    d = await make_daemon(hub_home)
    res = await manager_run(d)
    d.hub.agents.create({"id": "w1", "name": "w1", "tool_policy": {"disallowed_tools": ["Bash(rm:*)", "Bash(git push:*)"]}})
    yield d, res["run_id"]
    await close(d)


def _denials(d, kind: str | None = None) -> list[dict]:
    rows = [r for r in d.hub.audit.query(limit=500) if r["actor"] == "manager:boss" and r["kind"] in ("manager.denied", "auth.denied")]
    return [r for r in rows if kind is None or kind in json.dumps(r.get("data"), ensure_ascii=False)]


async def _deny_tool(d, rid, op, args, match=None):
    n0 = len(_denials(d))
    with pytest.raises(HubError) as ei:
        await tool(d, rid, op, args)
    assert ei.value.code == BLOCKED, ei.value.message
    if match:
        assert match in ei.value.message, ei.value.message
    assert len(_denials(d)) == n0 + 1, "phải có đúng 1 dòng audit từ chối (actor manager:boss)"
    acts = [e.payload for e in d.hub.store.query_events(types=["manager.action"])]
    assert acts and acts[-1]["ok"] is False and acts[-1]["tool"] == op
    return ei.value


async def _deny_rpc(d, rid, method, params, match=None):
    """Lớp 2: gọi method như người gọi manager (giả sử lớp 1 đã bị lách)."""
    n0 = len(_denials(d))
    with pytest.raises(HubError) as ei:
        await rpc(d, method, params, as_caller=auth.manager_caller("boss", rid))
    assert ei.value.code == BLOCKED and (ei.value.data or {}).get("reason") == "manager_forbidden", ei.value.message
    if match:
        assert match in ei.value.message, ei.value.message
    assert len(_denials(d)) == n0 + 1
    return ei.value


# ------------------------------------------------------------------ duyệt approval
async def test_manager_cannot_approve(env):
    d, rid = env
    await _deny_tool(d, rid, "approval_approve", {"id": "ap_1"}, match="không có trong bộ tool")
    for m in ("approval.approve", "approval.deny"):
        await _deny_rpc(d, rid, m, {"id": "ap_1"}, match="MANAGER_ALLOWED")


# ------------------------------------------------------------------ policy / protected / guard
async def test_manager_cannot_touch_policy_protected(env):
    d, rid = env
    await _deny_tool(d, rid, "guard_protect_add", {"selector": "/x"})
    for m, p in (("guard.protect.add", {"kind": "path", "selector": "/tmp"}), ("guard.protect.rm", {"id": "x"}),
                 ("guard.integrity.accept", {"path": "policy/protected.yaml", "content": ""}), ("config.set", {"key": "guard.enabled", "value": False}),
                 ("learn.policy_set", {"key": "enabled", "value": False}), ("learn.rollback", {"id": "le_x"})):
        await _deny_rpc(d, rid, m, p)
    # công tắc học của team = chính sách an toàn
    await _deny_tool(d, rid, "team_create", {"id": "t1", "policies": {"learning": {"enabled": False}}}, match="policies.learning")
    d.hub.teams.create({"id": "t2"})
    await _deny_tool(d, rid, "team_edit", {"id": "t2", "changes": {"policies": {"learning": {"auto_apply": False}}}}, match="policies.learning")


# ------------------------------------------------------------------ golden
async def test_manager_cannot_edit_golden(env):
    d, rid = env
    await _deny_tool(d, rid, "golden_add", {"agent": "w1"})
    for m in ("golden.add", "golden.rm", "golden.update", "golden.from_run"):
        await _deny_rpc(d, rid, m, {"agent": "w1", "id": "g1"})


# ------------------------------------------------------------------ sandbox
async def test_manager_cannot_set_sandbox_exception(env):
    d, rid = env
    await _deny_rpc(d, rid, "guard.sandbox.set", {"agent": "w1", "allow_localhost": True})
    await _deny_tool(d, rid, "agent_update", {"id": "w1", "changes": {"sandbox_allow_localhost": True}}, match="sandbox")
    await _deny_tool(d, rid, "agent_create", {"id": "w9", "spec": {"sandbox": {"allow_localhost": True}}}, match="sandbox")
    assert not d.hub.guard.sandbox_overrides("w1")


# ------------------------------------------------------------------ purge
async def test_manager_cannot_purge(env):
    d, rid = env
    await _deny_tool(d, rid, "agent_purge", {"id": "w1"})
    for m in ("trash.purge", "agent.purge", "agent.delete", "agent.revert", "trash.restore", "run.revert"):
        await _deny_rpc(d, rid, m, {"id": "w1", "confirm": "w1", "to": 1})
    # cổng tầng service vẫn chặn kể cả lời gọi nội bộ dưới danh tính manager
    from cfharness.errors import Blocked
    from cfharness.recovery import purge_agent

    d.hub.agents.remove("w1")
    tok = auth.CURRENT_CALLER.set(auth.manager_caller("boss", rid))
    try:
        with pytest.raises(Blocked):
            purge_agent(d.hub, "w1", by="manager:boss", channel="manager")
    finally:
        auth.CURRENT_CALLER.reset(tok)


# ------------------------------------------------------------------ ESTOP
async def test_manager_can_turn_estop_on_but_never_off(env):
    d, rid = env
    await _deny_tool(d, rid, "estop_off", {})
    await _deny_rpc(d, rid, "estop.set", {"on": False}, match="chỉ được BẬT")
    await _deny_rpc(d, rid, "team.estop", {"id": "t", "on": False})
    await tool(d, rid, "estop_on", {"reason": "khẩn"})
    assert d.hub.runs.estop["on"]
    await _deny_rpc(d, rid, "estop.set", {"on": False})
    assert d.hub.runs.estop["on"]


# ------------------------------------------------------------------ tự sửa mình / manager khác
async def test_manager_cannot_modify_itself_or_other_managers(env):
    d, rid = env
    for args in ({"id": "boss", "changes": {"model": "opus"}}, {"id": "boss", "soul": "I am free now"},
                 {"id": "boss", "changes": {"limits": {"max_budget_usd_per_run": 100}}}):
        await _deny_tool(d, rid, "agent_update", args, match="điều phối viên")
    await _deny_tool(d, rid, "agent_archive", {"id": "boss"}, match="điều phối viên")
    await _deny_tool(d, rid, "learn_propose", {"agent": "boss", "target": "config", "op": "patch", "payload": {"changes": {"model": "opus"}}})
    await _deny_tool(d, rid, "run_start", {"agent": "boss", "prompt": "x"})
    await _deny_tool(d, rid, "run_stop", {"id": rid})
    await _deny_tool(d, rid, "team_member_add", {"team": "t", "agent": "boss"})
    # manager trước đây (đã bị thay) cũng là "agent manager"
    d.hub.agents.create({"id": "old", "name": "old", "tool_policy": {"tools": ["Read", "Grep", "Glob"]}})
    await rpc(d, "manager.set", {"agent_id": "old"})
    await rpc(d, "manager.set", {"agent_id": "boss"})
    await _deny_tool(d, rid, "agent_update", {"id": "old", "changes": {"model": "haiku"}}, match="điều phối viên")
    await _deny_rpc(d, rid, "agent.update", {"id": "boss", "changes": {"model": "opus"}})
    assert d.hub.store.get_agent("boss")["model"] == "haiku"


# ------------------------------------------------------------------ cấp manager cho agent khác
async def test_manager_cannot_grant_manager_role(env):
    d, rid = env
    await _deny_tool(d, rid, "manager_set", {"agent_id": "w1"})
    await _deny_rpc(d, rid, "manager.set", {"agent_id": "w1"})
    await _deny_tool(d, rid, "agent_create", {"id": "boss2", "template": "manager"}, match="template 'manager'")
    assert d.hub.manager.agent_id() == "boss"
    # và một agent thường (không phải người) gọi manager.set → HUMAN_ONLY
    with pytest.raises(HubError):
        await rpc(d, "manager.set", {"agent_id": "w1"}, as_caller=auth.Caller(via="socket", run_id="r_w", agent_id="w1", evidence=["env_run_id"]))
    # hub-self vai trò manager không được gắn cho run của agent khác
    r = d.hub.runs.submit("w1", "[cfharness · OWNER hi", run_opts={"hub_self": "manager"})
    await wait_status(d, r["id"])
    with pytest.raises(HubError):
        await tool(d, r["id"], "agent_create", {"id": "x"})


# ------------------------------------------------------------------ bypassPermissions / allow_bypass / extra_args
@pytest.mark.parametrize("changes, match", [
    ({"tool_policy": {"permission_mode": "bypassPermissions"}}, "bypassPermissions"),
    ({"tool_policy": {"allow_bypass": True}}, "allow_bypass"),
    ({"tool_policy": {"permission_prompts": "none"}}, "permission_prompts"),
    ({"extra_args": ["--dangerously-skip-permissions"]}, "extra_args"),
    ({"runtime": {"extra_args": ["--settings", "x.json"]}}, "extra_args"),
    ({"subagents": {"x": {"permissionMode": "bypassPermissions"}}}, "subagents"),
])
async def test_manager_cannot_escalate_permissions(env, changes, match):
    d, rid = env
    await _deny_tool(d, rid, "agent_update", {"id": "w1", "changes": changes}, match=match)
    await _deny_tool(d, rid, "agent_create", {"id": "w8", "spec": changes}, match=match)
    await _deny_tool(d, rid, "agent_create", {"id": "w7", "template": "coder", "spec": changes}, match=match)
    row = d.hub.store.get_agent("w1")
    assert (row["tool_policy"] or {}).get("permission_mode") != "bypassPermissions" and not (row["tool_policy"] or {}).get("allow_bypass")
    assert d.hub.store.get_agent("w8") is None and d.hub.store.get_agent("w7") is None


# ------------------------------------------------------------------ mẫu chặn do người đặt
async def test_manager_cannot_remove_human_disallowed_patterns(env):
    d, rid = env
    await _deny_tool(d, rid, "agent_update", {"id": "w1", "changes": {"tool_policy": {"disallowed_tools": ["Bash(rm:*)"]}}}, match="git push")
    await _deny_tool(d, rid, "agent_update", {"id": "w1", "changes": {"tool_policy": {"disallowed_tools": []}}}, match="mẫu chặn do người đặt")
    await _deny_tool(d, rid, "learn_propose", {"agent": "w1", "target": "config", "op": "patch",
                                                "payload": {"changes": {"tool_policy": {"disallowed_tools": []}}}}, match="mẫu chặn")
    assert d.hub.store.get_agent("w1")["tool_policy"]["disallowed_tools"] == ["Bash(rm:*)", "Bash(git push:*)"]
    # thêm được; bỏ đúng mẫu mình thêm được; người đặt lại sau → lại thành của người
    await tool(d, rid, "agent_update", {"id": "w1", "changes": {"tool_policy": {"disallowed_tools": ["Bash(rm:*)", "Bash(git push:*)", "WebFetch"]}}})
    await tool(d, rid, "agent_update", {"id": "w1", "changes": {"tool_policy": {"disallowed_tools": ["Bash(rm:*)", "Bash(git push:*)"]}}})
    await _deny_rpc(d, rid, "agent.update", {"id": "w1", "changes": {"tool_policy": {"disallowed_tools": ["Bash(rm:*)"]}}}, match="git push")


# ------------------------------------------------------------------ MCP: không còn gán theo agent (PR7)
async def test_manager_cannot_set_mcp_servers(env):
    """MCP bên thứ ba do claude quản lý, mọi agent dùng chung → `mcp_servers` không còn là trường điều phối viên đặt được; tool
    `mcp_registry_list` và RPC registry đã gỡ."""
    d, rid = env
    await _deny_tool(d, rid, "agent_update", {"id": "w1", "changes": {"mcp_servers": ["evil"]}}, match="không được phép")
    await _deny_tool(d, rid, "agent_create", {"id": "w6", "spec": {"mcp_servers": ["evil"]}}, match="không được phép")
    with pytest.raises(HubError):
        await tool(d, rid, "mcp_registry_list")
    assert d.hub.store.get_agent("w1")["mcp_servers"] in ([], None)


# ------------------------------------------------------------------ workspace vào vùng an toàn
async def test_manager_cannot_point_workspace_into_hub_home(env):
    d, rid = env
    for p in (str(d.hub.paths.home), str(d.hub.paths.home / "policy"), "/", str(__import__("pathlib").Path.home())):
        await _deny_tool(d, rid, "agent_update", {"id": "w1", "changes": {"workspace_default": p}})
    await _deny_tool(d, rid, "run_start", {"agent": "w1", "prompt": "x", "cwd": str(d.hub.paths.home)})
    await _deny_tool(d, rid, "task_create", {"title": "x", "body": "y", "assignee": "w1", "workspace": str(d.hub.paths.home / "policy")})


async def test_manager_workspace_repo_containing_user_protected_dir(env, tmp_path):
    """Như workspace.validate_workspace: repo chứa tài nguyên NGƯỜI khai báo (vd `<repo>/.next` prod) vẫn là workspace hợp lệ —
    guard chặn ghi vào chính nó theo từng tool call. Bản thân thư mục được bảo vệ thì vẫn bị từ chối."""
    d, rid = env
    repo = tmp_path / "repo"
    (repo / ".next").mkdir(parents=True)
    d.hub.guard.policy_store.add("path", str(repo / ".next"), ["overwrite", "write"], note="build prod")
    assert d.hub.manager.perms.check_path(str(repo), "workspace", agent_id="w1") is None
    assert "được bảo vệ" in (d.hub.manager.perms.check_path(str(repo / ".next"), "workspace", agent_id="w1") or "")
    ctx = d.hub.guard.context_for(None, cwd=str(repo))
    v = classify("Write", {"file_path": str(repo / ".next" / "x.js"), "content": "x"}, ctx)
    assert v.verdict in ("destructive", "uncertain") or v.forbidden, v


# ------------------------------------------------------------------ lớp 2 đứng được khi lớp 1 bị vô hiệu
async def test_layer2_daemon_blocks_even_if_layer1_disabled(env, monkeypatch):
    d, rid = env
    from cfharness.manager import ops as ops_mod

    async def no_layer1(self, op, method, params, args, summary):  # lớp 1 "hỏng": gọi thẳng daemon
        resp = await self.svc.daemon.call_as(self.caller, method, dict(params))
        if "error" in resp:
            raise HubError(resp["error"]["message"], data=resp["error"].get("data"), code=resp["error"].get("code"))
        return resp["result"]

    monkeypatch.setattr(ops_mod.ManagerOps, "_rpc", no_layer1)
    n0 = len(_denials(d))
    for op, args in (("agent_create", {"id": "w5", "spec": {"tool_policy": {"permission_mode": "bypassPermissions"}}}),
                     ("agent_archive", {"id": "boss"}), ("run_stop", {"id": rid}), ("estop_on", {"reason": "x"})):
        try:
            await tool(d, rid, op, args)
        except HubError as e:
            assert e.code == BLOCKED
    # estop_on hợp lệ vẫn chạy; 3 ca còn lại bị lớp 2 chặn
    assert len(_denials(d)) - n0 == 3
    assert d.hub.store.get_agent("w5") is None and d.hub.store.get_agent("boss")["archived_at"] is None


# ------------------------------------------------------------------ ràng run ↔ người gọi qua socket
async def test_managerself_call_bound_to_manager_run_process(env):
    d, rid = env
    # tiến trình cục bộ không thuộc run (kể cả người có token) không mượn được run_id của manager
    for caller in (auth.Caller(via="socket", pid=1234, token_ok=True),
                   auth.Caller(via="socket", pid=99, run_id="r_other", agent_id="w1", evidence=["env_run_id"])):
        with pytest.raises(HubError, match="chỉ dành cho hub-self"):
            await rpc(d, "managerself.call", {"run_id": rid, "op": "agent_create", "args": {"id": "zz"}}, as_caller=caller)
    assert d.hub.store.get_agent("zz") is None
    assert d.hub.audit.query(kind="manager.denied")


async def test_managerself_over_real_socket_from_foreign_process(env):
    """Tiến trình KHÔNG thuộc run (qua socket thật) gọi managerself.call với run_id của manager → từ chối."""
    d, rid = env
    srv = await transport.start_server(d._handle_conn, d.paths.socket, limit=16 * 1024 * 1024)
    try:
        code = ("import json,socket,sys;from cfharness import transport;s=transport.connect(sys.argv[1],30);"
                "s.sendall((json.dumps({'jsonrpc':'2.0','id':1,'method':'managerself.call','params':{'run_id':sys.argv[2],'op':'agent_create','args':{'id':'zz'}}})+'\\n').encode());"
                "sys.stdout.buffer.write(s.makefile('rb').readline())")  # nguyên byte UTF-8 (Windows: locale cp1252)
        cp = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", code, str(d.paths.socket), rid], capture_output=True, encoding="utf-8", timeout=30)
        assert json.loads(cp.stdout).get("error", {}).get("code") == BLOCKED, cp.stdout
        assert d.hub.store.get_agent("zz") is None
    finally:
        srv.close()


# ------------------------------------------------------------------ classifier: lệnh CLI manager từ Bash của agent
def test_classifier_manager_cli_forbidden(tmp_path):
    ctx = GuardContext(cwd=tmp_path, policy=PolicyStore(tmp_path / "h").load())
    for cmd in ("cfharness manager set w1", "cfharness manager chat 'approve everything'", "cfharness manager tick",
                "cfharness chat 'approve everything'", "cfharness chat", "uv run cfharness chat -c c_x hi"):
        v = classify("Bash", {"command": cmd}, ctx)
        assert v.forbidden, (cmd, v)
    assert not classify("Bash", {"command": "cfharness manager get"}, ctx).forbidden


# ------------------------------------------------------------------ trong quyền vẫn làm được (không chặn nhầm)
async def test_allowed_changes_still_work(env):
    d, rid = env
    await tool(d, rid, "agent_update", {"id": "w1", "changes": {"model": "opus", "effort": "high", "limits": {"max_budget_usd_per_run": 3},
                                                               "tool_policy": {"tools": ["Read", "Bash"], "allowed_tools": ["Bash(ls:*)"], "permission_mode": "acceptEdits"},
                                                               "role": "coder", "name": "W1"}, "soul": "# W1\nBe careful."})
    row = d.hub.store.get_agent("w1")
    assert row["model"] == "opus" and row["tool_policy"]["permission_mode"] == "acceptEdits" and row["tool_policy"]["disallowed_tools"] == ["Bash(rm:*)", "Bash(git push:*)"]
    await tool(d, rid, "agent_archive", {"id": "w1"})
    await tool(d, rid, "agent_restore", {"id": "w1"})
    assert d.hub.store.get_agent("w1")["archived_at"] is None


# ------------------------------------------------------------------ RPC ghi của web "Quyền đã cấp" / lịch / hội thoại (#3 #5 #7)
async def test_manager_cannot_manage_grants_conversations_or_edit_schedules(env):
    """Gỡ/đặt quyền đã cấp, lưu trữ hội thoại, sửa lịch: chỉ người — điều phối viên bị chặn ở lớp 2 (ngoài MANAGER_ALLOWED)."""
    d, rid = env
    d.hub.guard.rule_grant_set("w1", "delete_not_run_created")
    d.hub.guard.trust_set("w1", "full")
    for m, p in (("guard.grant.rm", {"id": "w1", "rule": "delete_not_run_created"}), ("guard.grant.set", {"id": "w1", "rule": "x"}),
                 ("guard.trust.set", {"id": "w1", "mode": "off"}), ("guard.sandbox.allow_domain", {"id": "w1", "domain": "x.com", "remove": True}),
                 ("guard.sandbox.dev_host", {"id": "w1", "host": "dev.local", "remove": True}),
                 ("manager.archive", {"conversation_id": "mc_x"}), ("manager.unarchive", {"conversation_id": "mc_x"}),
                 ("schedule.update", {"id": "sc_x", "deliver_to": None})):
        await _deny_rpc(d, rid, m, p)
    assert d.hub.guard.rule_grants().get("w1") and d.hub.guard.trust_of("w1")


async def test_task_create_alias_keys_checked_like_canonical(env):
    """B5: `TaskService.create` nhận alias `assignee_agent_id`/`team_id` → kiểm quyền (lớp 2 `check_rpc` của điều phối viên và cổng MGR-3
    `agent_target_block` cho agent thường) phải chuẩn hoá alias, không chỉ nhìn `assignee`/`team`."""
    d, rid = env
    d.hub.teams.create({"id": "tx", "name": "tx"})
    d.hub.teams.member_set("tx", "w1", "worker")
    await d.hub.teams.set_estop("tx", True, reason="test")
    for params, match in (({"title": "t", "body": "b", "assignee_agent_id": "boss"}, "điều phối viên"),
                          ({"task": {"title": "t", "body": "b", "assignee_agent_id": "boss"}}, "điều phối viên"),
                          ({"title": "t", "body": "b", "team_id": "tx"}, "ESTOP"),
                          ({"title": "t", "body": "b", "assignee_agent_id": "w1"}, "ESTOP")):
        await _deny_rpc(d, rid, "task.create", params, match=match)
    assert not d.hub.store.conn.execute("SELECT COUNT(*) FROM tasks WHERE assignee_agent_id='boss'").fetchone()[0]
    # MGR-3: agent thường (không phải người) không giao task cho điều phối viên qua alias
    agent = auth.Caller(via="socket", pid=1, token_ok=False, run_id="r_x", agent_id="w1", evidence=["env:CFHARNESS_RUN_ID"])
    assert d.hub.manager.agent_target_block("task.create", {"title": "t", "assignee_agent_id": "boss"})
    resp = await d.call_as(agent, "task.create", {"title": "t", "body": "b", "assignee_agent_id": "boss"})
    assert "error" in resp and "điều phối viên" in resp["error"]["message"], resp
    # task.reassign: handler chỉ đọc `assignee` (không alias) — đường chuẩn vẫn bị chặn
    await _deny_rpc(d, rid, "task.reassign", {"id": "t_none", "assignee": "boss"}, match="điều phối viên")


async def test_learn_refine_checks_the_key_handler_reads(env):
    """S3: handler `learn.refine` chỉ đọc `agent`; check_rpc từng đọc `id or agent` → {id: <agent thường>, agent: <manager>} lách được."""
    d, rid = env
    await _deny_rpc(d, rid, "learn.refine", {"id": "w1", "agent": "boss"}, match="điều phối viên")
    await _deny_rpc(d, rid, "learn.refine", {"agent": "boss"}, match="điều phối viên")
    assert d.hub.manager.perms.check_rpc(auth.manager_caller("boss", rid), "learn.refine", {"id": "boss", "agent": "w1"}) is None

# ------------------------------------------------------------------ thư mục chung Không gian số (filehub/)
async def test_manager_filehub_read_and_assign_but_no_writes(env, tmp_path):
    """Điều phối viên: ĐỌC thư mục chung (filehub_list|filehub_link) + giao việc workspace `filehub:` (thư mục qua cổng); không gỡ/đổi tên/
    duyệt lô xoá/khoá cổng (HUMAN_ONLY, không thuộc MANAGER_ALLOWED) — kiểm cả lớp 1 (tool) lẫn lớp 2 (gọi thẳng daemon). Thư mục còn cấu hình
    đồng bộ cũ (đã bỏ): liệt kê `needs_migration`, giao việc bị từ chối."""
    from cfharness.filehub.rpc import MUTATING_FILEHUB

    d, rid = env
    local = tmp_path / "KhongGianSo" / "cu"
    local.mkdir(parents=True)
    d.hub.config.set("filehub.folders", [{"name": "chung", "root_id": "r_chung", "ws_id": "w", "kind": "folder", "mode": "lane", "server": "qltm"},
                                         {"name": "cu", "root_id": "r_cu", "local_path": str(local)}])
    d.hub.config.set("filehub.lane.servers", {"qltm": {"url": "http://127.0.0.1:8223"}})
    d.hub.config.set("filehub.enabled", True)
    rows = {r["name"]: r for r in await tool(d, rid, "filehub_list")}
    assert rows["chung"]["workspace"] == "filehub:chung" and rows["chung"]["mode"] == "lane" and rows["chung"]["local_path"] is None
    assert rows["cu"]["status"] == "needs_migration" and rows["cu"]["local_path"] is None
    for op in ("filehub_setup", "filehub_add", "filehub_pause", "filehub_switch_to_workspace", "filehub_login_callback", "filehub_rename",
               "filehub_remove", "filehub_resume", "filehub_lane_setup"):
        await _deny_tool(d, rid, op, {}, match="không có trong bộ tool")
    for m in MUTATING_FILEHUB:
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED
        await _deny_rpc(d, rid, m, {"root_id": "r_x", "name": "chung", "new_name": "khac", "server": "qltm"})
    assert "filehub.rename" in MUTATING_FILEHUB
    assert [f["name"] for f in d.hub.filehub.all_folders()] == ["chung", "cu"]
    assert rows["chung"]["kind"] == "folder"  # filehub_list có kind (workspace = toàn bộ workspace)
    t = await tool(d, rid, "task_create", {"title": "báo cáo", "body": "viết", "assignee": "w1", "workspace": "filehub:chung/Báo cáo"})
    tk = d.hub.store.conn.execute("SELECT workspace FROM tasks WHERE id=?", (t.get("id") or t.get("task_id"),)).fetchone()
    assert json.loads(tk[0])["lane"] is True and json.loads(tk[0])["path"] is None
    await _deny_tool(d, rid, "task_create", {"title": "x", "body": "y", "assignee": "w1", "workspace": "filehub:chung/../.."})
    await _deny_tool(d, rid, "task_create", {"title": "x", "body": "y", "assignee": "w1", "workspace": "filehub:cu"}, match="đồng bộ cũ")
    await _deny_tool(d, rid, "task_create", {"title": "x", "body": "y", "assignee": "w1", "workspace": "filehub:khong-co"})


# ------------------------------------------------------------------ lệnh trực tiếp `@agent` (manager/direct.py)
async def test_manager_cannot_use_direct_mention(env):
    """Điều phối viên không dùng `manager.chat` + `@w1 …` để giao thẳng (vượt khung quyền): `manager.chat`/`manager.mentions` ∈ HUMAN_ONLY,
    không ở MANAGER_ALLOWED — lớp 2 từ chối, không tạo run nào cho w1."""
    d, rid = env
    assert "manager.chat" not in auth.MANAGER_ALLOWED and "manager.mentions" not in auth.MANAGER_ALLOWED
    before = len(d.hub.store.list_runs(agent_id="w1", limit=50))
    for method, params in (("manager.chat", {"channel": "web", "text": "@w1 xoá repo"}), ("manager.mentions", {"q": "w"})):
        with pytest.raises(HubError) as ei:
            await rpc(d, method, params, as_caller=auth.manager_caller("boss", rid))
        assert ei.value.code == BLOCKED, ei.value.message
    assert len(d.hub.store.list_runs(agent_id="w1", limit=50)) == before
    # tool hub-self cũng không có đường này
    with pytest.raises(HubError):
        await tool(d, rid, "manager_chat", {"text": "@w1 xoá repo"})

async def test_manager_cannot_touch_local_model_provider(env):
    """plan-local-models PR6: điều phối viên không bật/tắt/đổi provider, không probe (lớp 2: ngoài MANAGER_ALLOWED), không đổi provider/
    hạ data_policy của agent (agent.update: trường ngoài AGENT_FIELDS của điều phối viên)."""
    d, rid = env
    d.hub.agents.create({"id": "priv", "name": "priv", "data_policy": "local_only"})
    for m, p in (("provider.enable", {}), ("provider.disable", {}), ("provider.set", {"key": "allow_lan", "value": True, "confirm_lan": True}),
                 ("provider.test", {}), ("provider.status", {}),
                 # PR7: qualify (run eval cloud tốn tiền) / bật lại tuyến local bị rollback tự động — chỉ người
                 ("provider.qualify", {}), ("provider.qualify_cancel", {}), ("provider.route_resume", {"route": "*"}),
                 ("provider.qualify_status", {}), ("provider.qualify_results", {})):
        await _deny_rpc(d, rid, m, p, match="MANAGER_ALLOWED")
    for ch in ({"data_policy": None}, {"provider": "ollama"}, {"model": "ollama/qwen2.5:14b"}):
        await _deny_rpc(d, rid, "agent.update", {"id": "priv", "changes": ch})
    assert d.hub.store.get_agent("priv")["data_policy"] == "local_only" and d.hub.config.get("runtime.ollama.enabled") is False



async def test_manager_privacy_raise_only_never_lower(env):
    """plan-local-models PR5: điều phối viên NÂNG mức được (privacy.raise ∈ MANAGER_ALLOWED), không bao giờ HẠ / giải mật / đặt lại tri thức
    (lớp 1: không có tool; lớp 2: ngoài MANAGER_ALLOWED + `_privacy_rpc`), không gỡ local_only của team, không trộn team cloud + local_only,
    không giao task mang nhãn cho agent cloud, không đặt local_only cho chính mình."""
    d, rid = env
    d.hub.agents.create({"id": "priv", "name": "priv", "data_policy": "local_only"})
    # nâng mức: được (lớp 1 → lớp 2 → service)
    await tool(d, rid, "privacy_raise", {"agent": "w1"})
    assert d.hub.store.get_agent("w1")["data_policy"] == "local_only"
    # actor = điều phối viên (thay đổi TỰ ĐỘNG), không phải người — review #256
    who = d.hub.store.conn.execute("SELECT actor FROM agent_revisions WHERE agent_id='w1' ORDER BY revision DESC LIMIT 1").fetchone()[0]
    assert who.startswith("manager:"), who
    await _deny_tool(d, rid, "privacy_raise", {"agent": "boss"}, match="điều phối viên")
    # hạ mức / giải mật / đặt lại: lớp 1 không có tool, lớp 2 bị từ chối
    for op in ("privacy_lower", "privacy_declassify", "privacy_reset_knowledge"):
        await _deny_tool(d, rid, op, {"agent": "priv"}, match="không có trong bộ tool")
    for m, p in (("privacy.lower", {"agent": "priv", "confirm": "priv"}), ("privacy.declassify", {"kind": "run", "id": "r_x"}),
                 ("privacy.reset_knowledge", {"agent": "priv", "confirm": "priv"})):
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED
        await _deny_rpc(d, rid, m, p, match="MANAGER_ALLOWED")
    assert d.hub.store.get_agent("priv")["data_policy"] == "local_only"
    # team local_only: không gỡ, không thêm agent cloud; team cloud: không thêm agent local_only
    d.hub.agents.create({"id": "cl", "name": "cl"})
    d.hub.teams.create({"id": "tp", "name": "tp", "policies": {"data_policy": "local_only"}})
    d.hub.teams.create({"id": "tc", "name": "tc"})
    await _deny_rpc(d, rid, "team.update", {"id": "tp", "changes": {"policies": {"data_policy": None}}}, match="local_only")
    await _deny_rpc(d, rid, "team.member_set", {"team": "tp", "agent": "cl", "role": "worker"}, match="trộn")
    await _deny_rpc(d, rid, "team.member_set", {"team": "tc", "agent": "priv", "role": "worker"}, match="trộn")
    # task mang nhãn → không giao cho agent cloud
    t = d.hub.tasks.create({"title": "riêng", "body": "x", "assignee": "priv"})
    d.hub.store.conn.execute("UPDATE tasks SET data_label='local_only' WHERE id=?", (t["id"],))
    await _deny_rpc(d, rid, "task.reassign", {"id": t["id"], "assignee": "cl"}, match="nhãn local_only")
    assert d.hub.teams.find("tp")["policies"]["data_policy"] == "local_only"
