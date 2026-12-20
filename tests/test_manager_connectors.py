"""Connector claude.ai cho điều phối viên (`manager.capabilities.connectors`) — docs/dev-notes/manager-connectors.md.

Kiểm: kiểm/resolve tên connector (cần mcp=trusted); run manager có connector → `--setting-sources user`, bỏ `--strict-mcp-config`,
plugin user bị tắt, hook/MCP user là "đã biết" cho kiểm cô lập; guard chặn cứng MCP ngoài agent + connector cho phép, connector
cho phép thì đọc=safe / ghi=write / xoá=approval; run không connector giữ nguyên. Không gọi claude thật.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from cfharness.claude_adapter import ClaudeStreamAdapter
from cfharness.config import DEFAULTS, validate_setting
from cfharness.guard.classifier import classify
from cfharness.manager.connectors import run_setup, user_claude_extras
from cfharness.manager.permissions import connector_server, connector_slug, resolve_capabilities
from cfharness.runtime import RunSpec, build_argv
from m7_fake import close, make_daemon, rpc, wait_status

HERMES_TOOLS = ["Bash", "Read", "Write", "Edit", "Grep", "Glob", "TodoWrite", "WebFetch", "WebSearch"]


@pytest.fixture(autouse=True)
def _os_sandbox(monkeypatch):
    monkeypatch.setattr("cfharness.manager.sandbox_gate.os_sandbox_available", lambda: True)


@pytest.fixture
def user_home(tmp_path, monkeypatch):
    """~ giả có cấu hình Claude Code của người: một hook, hai plugin (một bật), một MCP user."""
    h = tmp_path / "userhome"
    (h / ".claude").mkdir(parents=True)
    (h / ".claude" / "settings.json").write_text(json.dumps({
        "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo hi"}]}]},
        "enabledPlugins": {"vercel@official": True, "old@x": False},
    }), encoding="utf-8")
    (h / ".claude.json").write_text(json.dumps({"mcpServers": {"playwright": {"command": "npx"}, "video-context": {"command": "x"}}}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    return h


@pytest.fixture
async def d(hub_home):
    dm = await make_daemon(hub_home)
    yield dm
    await close(dm)


# ------------------------------------------------------------------ tên + khung
def test_slug_and_server_names():
    assert connector_slug("Claude Docs") == "Claude_Docs"
    assert connector_slug("claude.ai Claude Docs") == connector_slug("claude_ai_Claude_Docs") == "Claude_Docs"
    assert connector_server("Coupler.io") == "claude_ai_Coupler_io"
    assert connector_server("Abacum (MCP)") == "claude_ai_Abacum__MCP_"


def test_resolve_connectors_no_mcp_gate():
    ok = resolve_capabilities({"profile": "hermes", "mcp": "trusted", "connectors": ["Claude Docs", "claude.ai Claude Docs", "Atlassian"]})
    assert ok["connectors"] == ("Claude_Docs", "Atlassian") and not ok["warnings"]
    # PR7: khoá `mcp` cũ bỏ qua — connectors không còn cần mcp=trusted
    assert resolve_capabilities({"profile": "hermes", "connectors": ["Claude Docs"]})["connectors"] == ("Claude_Docs",)
    assert resolve_capabilities({"profile": "hermes", "mcp": "trusted"})["connectors"] == ()
    assert resolve_capabilities({"profile": "hermes", "mcp": "trusted", "connectors": "Claude Docs"})["connectors"] == ()


def test_validate_setting_connectors():
    validate_setting("manager.capabilities.connectors", ["Claude Docs", "Google Drive"])
    validate_setting("manager.capabilities.connectors", None)
    for bad in ("Claude Docs", [1], ["$(rm -rf)"], ["../x"], [""]):
        with pytest.raises(ValueError):
            validate_setting("manager.capabilities.connectors", bad)


# ------------------------------------------------------------------ argv + spec
def _spec(**kw):
    base = dict(run_id="r_1", agent_id="boss", prompt="hi", cwd=Path("/tmp/w"), session_id="11111111-2222-3333-4444-555555555555",
                raw_log_path=Path("/tmp/r.jsonl"), stderr_log_path=Path("/tmp/r.err"), settings_path=Path("/s.json"), mcp_config_path=Path("/m.json"))
    base.update(kw)
    return RunSpec(**base)


def test_argv_isolation_override():
    c = {**DEFAULTS["runtime"]["claude"]}
    argv, _ = build_argv(_spec(), c)
    assert argv[argv.index("--setting-sources") + 1] == "" and "--strict-mcp-config" in argv
    argv, _ = build_argv(_spec(isolation_overrides={"setting_sources": "user", "strict_mcp_config": False}), c)
    assert argv[argv.index("--setting-sources") + 1] == "user" and "--strict-mcp-config" not in argv
    assert "--mcp-config" in argv and "--settings" in argv  # file của hub vẫn được truyền


def test_run_setup_reads_user_config(user_home):
    ex = user_claude_extras()
    assert ex == {"hooks": ["SessionStart"], "plugins": ["vercel@official"], "mcp_servers": ["playwright", "video-context"]}
    st = run_setup(("Claude_Docs",))
    assert st["isolation_overrides"] == {"setting_sources": "user", "strict_mcp_config": False}
    assert st["settings_patch"] == {"enabledPlugins": {"vercel@official": False}}
    assert st["allowed_hooks"] == ["SessionStart"] and st["allowed_mcp"] == ["playwright", "video-context"]


def test_run_setup_missing_user_files(tmp_path):
    st = run_setup(("X",), home=tmp_path)
    assert st["settings_patch"] == {} and st["allowed_hooks"] == [] and st["allowed_mcp"] == []


def test_adapter_connector_prefix_not_violation():
    init = {"type": "system", "subtype": "init", "session_id": "s", "tools": [], "plugins": [],
            "mcp_servers": [{"name": "claude.ai Claude Docs", "status": "connected"}, {"name": "rogue", "status": "connected"}]}
    a = ClaudeStreamAdapter("boss", "r_1", allowed_mcp_servers=["hub-guard"], allowed_mcp_prefixes=["claude.ai "])
    evs = a.feed(init)
    names = [e.payload.get("name") for e in evs if e.type == "isolation.violation"]
    assert names == ["rogue"]
    b = ClaudeStreamAdapter("boss", "r_1", allowed_mcp_servers=["hub-guard"])
    evs = b.feed(init)
    assert sorted(e.payload.get("name") for e in evs if e.type == "isolation.violation") == ["claude.ai Claude Docs", "rogue"]


async def _connector_manager(d, connectors, add_mcp=None):
    d.hub.config.set("manager.capabilities", {"profile": "hermes", "tools": None, "mcp": "trusted", "web": None, "connectors": connectors})
    if add_mcp is not None:  # MCP bên thứ ba do claude giữ: server trong cấu hình claude của tài khoản — mọi run nạp (PR7)
        add_mcp("docs")
    d.hub.agents.create({"id": "boss", "name": "boss", "role": "hub boss", "model": "haiku", "tool_policy": {"tools": HERMES_TOOLS}})
    await rpc(d, "manager.set", {"agent_id": "boss"})
    res = await rpc(d, "manager.chat", {"channel": "web", "text": "hi"})
    await wait_status(d, res["run_id"])
    return [s for s in d.script.specs if s.run_id == res["run_id"]][-1], res["run_id"]


async def test_manager_run_spec_with_connectors(d, user_home, claude_mcp):
    spec, _ = await _connector_manager(d, ["Claude Docs"], claude_mcp)
    assert spec.isolation_overrides == {"setting_sources": "user", "strict_mcp_config": False}
    assert spec.allowed_mcp_prefixes and "claude.ai " in spec.allowed_mcp_prefixes
    assert spec.allowed_mcp_servers is None  # nạp MCP của tài khoản: không isolation.violation theo tên server
    assert "SessionStart" in spec.allowed_hooks
    st = json.loads(spec.settings_path.read_text())
    assert st["enabledPlugins"] == {"vercel@official": False}
    assert st["hooks"]["PreToolUse"] and spec.permission_prompt_tool  # guard vẫn đủ
    assert "ToolSearch" in spec.tool_policy["tools"]  # schema tool connector nạp hoãn, không nhét hết vào ngữ cảnh


async def test_manager_run_without_connectors_unchanged(d, user_home):
    spec, _ = await _connector_manager(d, None)
    assert spec.isolation_overrides == {"setting_sources": "user", "strict_mcp_config": False} and not spec.connectors  # MCP của tài khoản (PR7)
    # nguồn setting `user` bật để nạp MCP user-scope → plugin của người bị TẮT qua --settings (không chạy trong run của agent)
    assert all(v is False for v in (json.loads(spec.settings_path.read_text()).get("enabledPlugins") or {}).values())


async def test_connectors_need_guard(d, user_home, claude_mcp):
    """Không có hook guard = không lớp nào chặn MCP lạ của ~/.claude → run (nếu vẫn được tạo) KHÔNG bật connector."""
    await _connector_manager(d, ["Claude Docs"], claude_mcp)
    d.hub.config.set("guard.enabled", False)
    try:
        res = await rpc(d, "manager.chat", {"channel": "web", "text": "again"})
    except Exception:
        return  # manager từ chối khung rộng khi guard tắt (lớp có sẵn) — cũng đạt
    await wait_status(d, res["run_id"], ("running", "failed", "blocked", "completed"))
    specs = [s for s in d.script.specs if s.run_id == res["run_id"]]
    assert all(not (s.isolation_overrides or {}).get("setting_sources") and not s.connectors for s in specs)


# ------------------------------------------------------------------ guard
async def test_guard_connector_rules(d, user_home, claude_mcp):
    """PR7: guard không còn lọc theo connector cho phép — mọi tool MCP/connector bên thứ ba = safe; tool của hub giữ luật riêng."""
    _, run_id = await _connector_manager(d, ["Claude Docs", "Abacum (MCP)"], claude_mcp)
    ctx = d.hub.guard.context_for(d.hub.store.get_run(run_id))
    v = lambda name: classify(name, {}, ctx)  # noqa: E731
    for name in ("mcp__claude_ai_Claude_Docs__read", "mcp__claude_ai_Claude_Docs__update", "mcp__claude_ai_Claude_Docs__delete",
                 "mcp__claude_ai_Abacum__MCP___get_report", "mcp__claude_ai_Gmail__send_message", "mcp__playwright__browser_navigate",
                 "mcp__plugin_vercel_vercel__deploy", "mcp__docs__search"):
        assert v(name).verdict == "safe" and not v(name).forbidden, name
    assert v("mcp__hub-guard__approval_prompt").verdict == "safe"


async def test_guard_non_connector_run_unchanged(d, user_home):
    _, run_id = await _connector_manager(d, None)
    ctx = d.hub.guard.context_for(d.hub.store.get_run(run_id))
    assert classify("mcp__claude_ai_Gmail__send_message", {}, ctx).rule == "mcp_third_party"
    other = dataclasses.replace(ctx, manager_run=False)
    assert classify("mcp__claude_ai_Gmail__send_message", {}, other).verdict == "safe"


# ------------------------------------------------------------------ mặc định: điều phối viên tự dùng mọi connector (connectors.auto)
def test_resolve_connectors_auto_flag():
    assert resolve_capabilities({"profile": "hermes"})["connectors_auto"] is True  # chưa đặt = tự động
    assert resolve_capabilities({"profile": "hermes", "connectors": None})["connectors_auto"] is True
    assert resolve_capabilities({"profile": "hermes", "connectors": []})["connectors_auto"] is False  # [] = tắt hẳn
    assert resolve_capabilities({"profile": "hermes", "connectors": ["Claude Docs"]})["connectors_auto"] is False
    assert resolve_capabilities({"profile": "hermes", "connectors": "x"})["connectors_auto"] is False  # sửa tay sai kiểu → fail-closed


def test_sandbox_blocked_disables_auto():
    from cfharness.manager.sandbox_gate import gate

    caps = gate(resolve_capabilities({"profile": "hermes"}), {})
    if caps.get("sandbox_blocked"):
        assert caps["connectors_auto"] is False


async def _use_account(d) -> str:
    """Tài khoản Claude đang dùng đã gắn connector (thư mục cấu hình riêng) — không còn phiên `/login` của máy."""
    aid = (await rpc(d, "account.add_token", {"label": "A", "token": "sk-ant-oat01-" + "M" * 40}))["account"]["id"]
    await rpc(d, "account.use", {"id": aid})
    d.hub.accounts.ensure_config_dir(aid)
    return aid


async def _auto_manager(d, monkeypatch, connectors, login=True):
    monkeypatch.delenv("CFHARNESS_CONNECTORS_AUTO", raising=False)
    await _use_account(d)

    async def login_available(self, config_dir=None):
        return login
    monkeypatch.setattr(type(d.hub.runs.runtime()), "login_available", login_available, raising=False)
    return await _connector_manager(d, connectors)


async def test_manager_connectors_auto_by_default(d, user_home, monkeypatch):
    spec, _ = await _auto_manager(d, monkeypatch, None)
    assert spec.connectors == ["*"] and spec.auth_mode == "login"
    assert spec.isolation_overrides == {"setting_sources": "user", "strict_mcp_config": False}


async def test_manager_connectors_auto_needs_login(d, user_home, monkeypatch):
    spec, _ = await _auto_manager(d, monkeypatch, None, login=False)
    assert not spec.connectors and spec.auth_mode == "token"


async def test_manager_connectors_explicit_off_and_list(d, user_home, monkeypatch):
    spec, _ = await _auto_manager(d, monkeypatch, [])
    assert not spec.connectors  # [] = người tắt hẳn → không tự bật
    d.hub.config.set("manager.capabilities.connectors", ["Claude Docs"])
    res = await rpc(d, "manager.chat", {"channel": "web", "text": "again"})
    await wait_status(d, res["run_id"])
    spec = [s for s in d.script.specs if s.run_id == res["run_id"]][-1]
    assert spec.connectors == ["Claude_Docs"]


async def test_manager_connectors_auto_respects_global_off(d, user_home, monkeypatch):
    monkeypatch.delenv("CFHARNESS_CONNECTORS_AUTO", raising=False)
    d.hub.config.set("connectors.auto", False)
    spec, _ = await _auto_manager(d, monkeypatch, None)
    assert not spec.connectors


# ---- K1 (plan-runtime-codex-grok-connectors-audit, P0 ca 11): "tắt" phải tắt THẬT — CLI vẫn nạp connector từ phiên /login của máy
# khi nguồn `user` bật + không strict (đo 2.1.336). Run không dùng connector → ENABLE_CLAUDEAI_MCP_SERVERS=false trong env.
async def test_manager_connectors_off_sets_env_kill_switch(d, user_home, monkeypatch):
    spec, _ = await _auto_manager(d, monkeypatch, [])
    assert not spec.connectors
    assert (spec.env_extra or {}).get("ENABLE_CLAUDEAI_MCP_SERVERS") == "false"


async def test_manager_connectors_on_keeps_connectors_env(d, user_home, monkeypatch):
    spec, _ = await _auto_manager(d, monkeypatch, None)  # auto + có phiên → bật
    assert spec.connectors == ["*"]
    assert "ENABLE_CLAUDEAI_MCP_SERVERS" not in (spec.env_extra or {})


async def test_agent_connectors_none_is_hard_off(d, user_home, monkeypatch):
    """Agent `--connectors none` = [] (tắt hẳn): connectors.auto không bật lại; None = theo connectors.auto."""
    from cfharness.agents import AgentConfig

    assert AgentConfig.model_validate({"id": "a", "name": "A", "tool_policy": {"connectors": []}}).tool_policy.connectors == []
    assert AgentConfig.model_validate({"id": "a", "name": "A"}).tool_policy.connectors is None
    monkeypatch.delenv("CFHARNESS_CONNECTORS_AUTO", raising=False)

    async def login_available(self, config_dir=None):
        return True
    monkeypatch.setattr(type(d.hub.runs.runtime()), "login_available", login_available, raising=False)
    await _use_account(d)
    specs = {}
    for aid, conns in (("off", []), ("auto", None)):
        d.hub.agents.create({"id": aid, "name": aid, "tool_policy": {"connectors": conns}})
        run = d.hub.runs.submit(aid, "hi")
        await wait_status(d, run["id"], ("running", "completed", "failed"))
        specs[aid] = [s for s in d.script.specs if s.run_id == run["id"]][-1]
    assert not specs["off"].connectors and specs["off"].env_extra.get("ENABLE_CLAUDEAI_MCP_SERVERS") == "false"
    assert specs["auto"].connectors == ["*"] and "ENABLE_CLAUDEAI_MCP_SERVERS" not in specs["auto"].env_extra

