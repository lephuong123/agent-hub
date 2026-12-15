"""MCP tầng hub (mcp_client/hub_layer.py, plan-parallel-perf-mcp-accounts §C): server do cfharness quản lý, nạp vào mcp.json của run.

Kiểm: kiểm hợp lệ (secret dạng rõ bị từ chối, server trỏ về chính hub bị từ chối, lệnh thiếu = cảnh báo), mcp.json cho claude/codex/grok,
trùng tên server tài khoản (tầng hub thắng → `<tên>-cfh`, server tài khoản vào --disallowedTools), thiếu secret → bỏ server + event
`mcp.hub_unavailable`, run local_only chỉ stdio `local_ok`, đổi tài khoản vẫn giữ server, guard tắt → `mcp__<tên>` cho phép sẵn,
`require_approval` → `mcp_require_approval`, quyền (agent/điều phối viên không ghi được, điều phối viên đọc được), audit không có giá trị
secret, run kỹ thuật không nạp, phát tán sang tài khoản qua runner giả (không bao giờ chạy claude thật), doctor, web, CLI.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cfharness import auth
from cfharness.accounts import claude_config
from cfharness.config import DEFAULTS
from cfharness.errors import HubError
from cfharness.guard.classifier import GuardContext, HUB_HUMAN_ONLY_CLI, classify
from cfharness.guard.policy import PolicyStore
from cfharness.mcp_client.hub_layer import CLASH_SUFFIX
from cfharness.runtime import claude_cli
from cfharness.runtime.claude_cli import build_argv
from m7_fake import MgrScript, close, make_daemon, rpc, wait_status

TOK_A = "sk-ant-oat01-" + "Aa1_" * 20
TOK_B = "sk-ant-oat01-" + "Bb2_" * 20
TOOLS = ["Bash", "Read", "Write", "Edit", "Grep", "Glob"]
SECRET_VAL = "ghp_REALSECRETVALUE0123456789abcdef"
LITERAL_TOKEN = "ghp_" + "LITERALliteral0123456789abcdefXYZ"


class HoldScript(MgrScript):
    def __call__(self, spec):
        self.specs.append(spec)
        return {"text": "ok", "cost": 0.001, "hold": True}


@pytest.fixture(autouse=True)
def _os_sandbox(monkeypatch):
    monkeypatch.setattr("cfharness.manager.sandbox_gate.os_sandbox_available", lambda: True)


@pytest.fixture
async def d(hub_home, tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    uh = tmp_path / "userhome"
    (uh / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(uh))
    monkeypatch.setenv("CFHARNESS_TEST_CLAUDE_HOME", str(tmp_path / "claude-home"))
    (tmp_path / "claude-home").mkdir()
    dm = await make_daemon(hub_home, HoldScript())
    claude_cli._login_cache.clear()
    yield dm
    await close(dm)
    claude_cli._login_cache.clear()


def _cj(d: Path, servers: dict) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / ".claude.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


async def _run(d, agent="w1", wait=("running",), **extra):
    res = await rpc(d, "run.start", {"agent": agent, "prompt": "hi", **extra})
    run_id = res.get("run_id") or res.get("id")
    row = await wait_status(d, run_id, wait)
    specs = [s for s in d.script.specs if s.run_id == run_id]
    return run_id, (specs[-1] if specs else None), row


def _mcp(spec) -> dict:
    return json.loads(spec.mcp_config_path.read_text(encoding="utf-8"))["mcpServers"]


def _dis(argv: list[str]) -> list[str]:
    return argv[argv.index("--disallowedTools") + 1:] if "--disallowedTools" in argv else []


STDIO = {"name": "gh", "transport": "stdio", "command": "sh", "args": ["-c", "true"], "env": {"GITHUB_TOKEN": "${GH_TOKEN}", "MODE": "ro"}}
HTTP = {"name": "docs", "transport": "http", "url": "https://mcp.docs.example/mcp", "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}}


# ---------------------------------------------------------------- kiểm hợp lệ
async def test_add_validates_and_rejects_literal_secrets(d):
    r = await rpc(d, "mcp.hub_add", dict(STDIO))
    assert r["name"] == "gh" and r["server"]["missing_secrets"] == ["GH_TOKEN"] and r["warnings"] == []
    with pytest.raises(HubError, match="đã có"):
        await rpc(d, "mcp.hub_add", dict(STDIO))
    bad = [
        {"name": "x1", "command": "sh", "env": {"GITHUB_TOKEN": LITERAL_TOKEN}},  # env dạng rõ
        {"name": "x2", "transport": "http", "url": "https://h.example/mcp", "headers": {"Authorization": f"Bearer {LITERAL_TOKEN}"}},
        {"name": "x3", "command": "npx", "args": [f"--token={LITERAL_TOKEN}"]},
        {"name": "x4", "transport": "http", "url": f"https://h.example/mcp?api_key={LITERAL_TOKEN}"},
        {"name": "x5", "transport": "http", "url": "https://u:pw@h.example/mcp"},
    ]
    for spec in bad:
        with pytest.raises(HubError) as ei:
            await rpc(d, "mcp.hub_add", spec)
        assert LITERAL_TOKEN not in ei.value.message and "pw" not in ei.value.message.replace("pw@", "")
    for spec, why in (({"name": "hub-self", "command": "sh"}, "dành riêng"), ({"name": "cfharness", "command": "sh"}, "dành riêng"),
                      ({"name": "bad name", "command": "sh"}, "tên MCP"), ({"name": "x6", "transport": "http", "url": "ftp://x"}, "http"),
                      ({"name": "x7", "command": "sh", "local_ok": True, "transport": "http", "url": "https://a.example"}, "không có command"),
                      ({"name": "x8", "transport": "http", "url": "https://a.example/mcp", "local_ok": True}, "local_ok"),
                      ({"name": "x9", "command": "sh", "scope": "agents"}, "agents"),
                      ({"name": "x10", "command": "sh", "runtimes": ["claude", "vim"]}, "runtimes"),
                      ({"name": "x11", "command": "sh", "env": {"T": "${bad-ref}"}}, "tham chiếu")):
        with pytest.raises(HubError, match=why):
            await rpc(d, "mcp.hub_add", spec)
    # lệnh thiếu trên máy → cảnh báo, không lỗi
    r = await rpc(d, "mcp.hub_add", {"name": "ghost", "command": "/nonexistent/bin/mcp-ghost"})
    assert r["warnings"] and "không có trên máy" in r["warnings"][0] and r["server"]["command_found"] is False


async def test_rejects_servers_pointing_to_hub_itself(d):
    for spec in ({"name": "me", "command": "cfharness", "args": ["mcp", "serve"]},
                 {"name": "me2", "command": "python", "args": ["-m", "cfharness.mcp_server"]},
                 {"name": "me3", "transport": "http", "url": "http://127.0.0.1:8766/mcp"},  # cổng MCP HTTP mặc định của hub
                 {"name": "me4", "transport": "http", "url": "http://localhost:8765/mcp"}):  # cổng web / cổng MCP cũ
        with pytest.raises(HubError, match="CHÍNH hub"):
            await rpc(d, "mcp.hub_add", spec)


async def test_update_enable_rm_and_list(d):
    await rpc(d, "mcp.hub_add", dict(HTTP))
    r = await rpc(d, "mcp.hub_update", {"name": "docs", "require_approval": True, "description": "Tài liệu"})
    assert r["server"]["require_approval"] is True and r["server"]["url"] == HTTP["url"]
    r = await rpc(d, "mcp.hub_update", {"name": "docs", "transport": "stdio", "command": "sh"})  # đổi kiểu: bỏ url/headers cũ
    assert r["server"]["transport"] == "stdio" and r["server"]["url"] is None and r["server"]["headers"] == {}
    await rpc(d, "mcp.hub_enable", {"name": "docs", "enabled": False})
    lst = await rpc(d, "mcp.hub_list", {})
    assert [s["name"] for s in lst["servers"]] == ["docs"] and lst["servers"][0]["enabled"] is False
    assert set(lst["matrix"]) == {"accounts", "servers"}
    await rpc(d, "mcp.hub_rm", {"name": "docs"})
    assert (await rpc(d, "mcp.hub_list", {}))["servers"] == []
    with pytest.raises(HubError):
        await rpc(d, "mcp.hub_rm", {"name": "docs"})


# ---------------------------------------------------------------- nạp vào run
async def test_claude_run_gets_tier2_with_resolved_secret(d, tmp_path):
    d.hub.secrets.set("GH_TOKEN", SECRET_VAL)
    await rpc(d, "mcp.hub_add", dict(STDIO))
    await rpc(d, "mcp.hub_add", {"name": "off", "command": "sh", "enabled": False})
    await rpc(d, "mcp.hub_add", {"name": "only-w2", "command": "sh", "scope": "agents", "agents": ["w2"]})
    await rpc(d, "mcp.hub_add", {"name": "codex-only", "command": "sh", "runtimes": ["codex"]})
    d.hub.agents.create({"id": "w1", "name": "w1", "model": "haiku", "tool_policy": {"tools": TOOLS}})
    run_id, spec, _ = await _run(d)
    mcp = _mcp(spec)
    assert mcp["gh"] == {"type": "stdio", "command": "sh", "args": ["-c", "true"], "env": {"GITHUB_TOKEN": SECRET_VAL, "MODE": "ro"}}
    assert not {"off", "only-w2", "codex-only"} & set(mcp) and "hub-guard" in mcp
    assert oct(spec.mcp_config_path.stat().st_mode & 0o777) == "0o600"
    assert "ToolSearch" in spec.tool_policy["tools"]
    # DB/event/audit không bao giờ có giá trị secret
    blob = json.dumps([dict(r) for r in d.hub.store.conn.execute("SELECT * FROM hub_mcp")], default=str)
    blob += json.dumps([e.payload for e in d.hub.store.query_events(run_id=run_id)], default=str, ensure_ascii=False)
    assert SECRET_VAL not in blob


async def test_missing_secret_drops_server_and_emits_event(d):
    await rpc(d, "mcp.hub_add", dict(HTTP))  # DOCS_TOKEN chưa đặt
    await rpc(d, "mcp.hub_add", {"name": "plain", "command": "sh"})
    d.hub.agents.create({"id": "w1", "name": "w1", "model": "haiku", "tool_policy": {"tools": TOOLS}})
    run_id, spec, row = await _run(d)
    mcp = _mcp(spec)
    assert "docs" not in mcp and "plain" in mcp and row["status"] == "running"
    evs = [e for e in d.hub.store.query_events(run_id=run_id) if e.type == "mcp.hub_unavailable"]
    assert len(evs) == 1 and evs[0].payload == {"server": "docs", "reason": "secret_missing", "missing": ["DOCS_TOKEN"]}


async def test_name_clash_tier2_wins_and_account_server_disallowed(d, tmp_path):
    _cj(tmp_path / "claude-home", {"docs": {"type": "http", "url": "https://acct.example/mcp"}, "other": {"type": "http", "url": "https://o.example"}})
    d.hub.secrets.set("DOCS_TOKEN", SECRET_VAL)
    await rpc(d, "mcp.hub_add", dict(HTTP))
    d.hub.agents.create({"id": "w1", "name": "w1", "model": "haiku", "tool_policy": {"tools": TOOLS}})
    _, spec, _ = await _run(d)
    mcp = _mcp(spec)
    assert "docs" not in mcp and mcp[f"docs{CLASH_SUFFIX}"]["url"] == HTTP["url"]
    argv, _ = build_argv(spec, dict(DEFAULTS["runtime"]["claude"]))
    dis = _dis(argv)
    assert "mcp__docs__*" in dis and f"mcp__docs{CLASH_SUFFIX}__*" not in dis and "mcp__other__*" not in dis


async def test_guard_off_allows_tier2_tools(d, tmp_path):
    d.hub.config.set("guard.enabled", False)
    await rpc(d, "mcp.hub_add", {"name": "plain", "command": "sh"})
    d.hub.agents.create({"id": "w1", "name": "w1", "model": "haiku", "tool_policy": {"tools": TOOLS}})
    _, spec, _ = await _run(d)
    assert "mcp__plain" in spec.tool_policy["allowed_tools"] and "plain" in _mcp(spec)


async def test_local_only_run_gets_only_local_ok_stdio(d):
    await rpc(d, "mcp.hub_add", {"name": "loc", "command": "sh", "local_ok": True})
    await rpc(d, "mcp.hub_add", {"name": "stdio-cloud", "command": "sh"})
    await rpc(d, "mcp.hub_add", {"name": "web", "transport": "http", "url": "https://w.example/mcp"})
    d.hub.agents.create({"id": "w1", "name": "w1", "model": "haiku", "tool_policy": {"tools": TOOLS}})
    rid, spec, _ = await _run(d)
    assert {"loc", "stdio-cloud", "web"} <= set(_mcp(spec))
    tier = d.hub.runs._hub_mcp_for_run({"kind": "adhoc", "run_opts": {}}, d.hub.store.get_agent("w1"), local=True, account_names=set())
    assert set(tier.entries) == {"loc"}
    # run local_only thật (strict MCP): mcp.json chỉ còn server local_ok, vẫn trong allowed_mcp_servers (không isolation.violation)
    run = dict(d.hub.store.get_run(rid))
    run["run_opts"] = {**(run.get("run_opts") or {}), "data_policy": "local_only"}
    sp = d.hub.runs._prepare_spec(run, d.hub.store.get_agent("w1"))
    assert "loc" in _mcp(sp) and not {"stdio-cloud", "web"} & set(_mcp(sp))
    assert sp.allowed_mcp_servers is not None and "loc" in sp.allowed_mcp_servers


async def test_technical_runs_get_no_tier2(d):
    await rpc(d, "mcp.hub_add", {"name": "plain", "command": "sh"})
    ag = {"id": "w1", "runtime": "claude"}
    for run in ({"kind": "review"}, {"kind": "eval"}, {"kind": "curator"}, {"kind": "adhoc", "run_opts": {"learning_review": True}},
                {"kind": "adhoc", "run_opts": {"eval_overlay": {"x": 1}}}):
        assert d.hub.runs._hub_mcp_for_run(run, ag, local=False, account_names=set()).entries == {}, run
    assert "plain" in d.hub.runs._hub_mcp_for_run({"kind": "adhoc"}, ag, local=False, account_names=set()).entries


async def test_account_switch_keeps_tier2(d, tmp_path):
    a = d.hub.accounts.add_token("A", TOK_A)["id"]
    b = d.hub.accounts.add_token("B", TOK_B)["id"]
    _cj(claude_config.ensure(d.hub.paths.home, a), {"a-only": {"type": "http", "url": "https://a.example"}})
    _cj(claude_config.ensure(d.hub.paths.home, b), {})
    await rpc(d, "mcp.hub_add", {"name": "plain", "command": "sh"})
    d.hub.agents.create({"id": "w1", "name": "w1", "model": "haiku", "tool_policy": {"tools": TOOLS}})
    d.hub.accounts.use(a)
    _, s1, _ = await _run(d)
    d.hub.accounts.use(b)
    _, s2, _ = await _run(d)
    assert "plain" in _mcp(s1) and "plain" in _mcp(s2)


@pytest.mark.parametrize("runtime", ["codex", "grok"])
async def test_codex_grok_get_tier2(d, runtime):
    from cfharness.runtime.acp import acp_mcp_servers
    from cfharness.runtime.codex import codex_mcp_config

    d.hub.secrets.set("DOCS_TOKEN", SECRET_VAL)
    await rpc(d, "mcp.hub_add", dict(HTTP))
    await rpc(d, "mcp.hub_add", {"name": "plain", "command": "sh", "args": ["-c", "true"]})
    await rpc(d, "mcp.hub_add", {"name": "claude-only", "command": "sh", "runtimes": ["claude"]})
    d.hub.agents.create({"id": "w1", "name": "w1", "model": "haiku", "runtime": runtime, "tool_policy": {"tools": TOOLS}})
    _, spec, _ = await _run(d)
    if runtime == "codex":
        cfg = codex_mcp_config(spec)
        assert cfg["plain"]["command"] == "sh" and cfg["docs"]["url"] == HTTP["url"]
        assert cfg["docs"]["http_headers"] == {"Authorization": f"Bearer {SECRET_VAL}"} and "claude-only" not in cfg
    else:
        names = {x["name"]: x for x in acp_mcp_servers(spec)}
        assert {"plain", "docs"} <= set(names) and "claude-only" not in names
        assert names["docs"]["headers"] == [{"name": "Authorization", "value": f"Bearer {SECRET_VAL}"}]


# ---------------------------------------------------------------- guard
def test_require_approval_classifies_as_hold(tmp_path):
    ctx = GuardContext(cwd=tmp_path, policy=PolicyStore(tmp_path / "h").load(), git_probe=False,
                       hub_mcp_approval=frozenset({"docs", "docs-cfh"}))
    for tool in ("mcp__docs__search", f"mcp__docs{CLASH_SUFFIX}__search"):
        v = classify(tool, {}, ctx)
        assert v.rule == "mcp_require_approval" and v.hold and not v.forbidden, (tool, v)
    v = classify("mcp__plain__run", {}, ctx)
    assert v.verdict == "safe" and v.rule == "mcp_third_party"


async def test_guard_context_reads_require_approval(d):
    await rpc(d, "mcp.hub_add", {"name": "plain", "command": "sh"})
    assert d.hub.guard.context_for(None).hub_mcp_approval == frozenset()
    await rpc(d, "mcp.hub_update", {"name": "plain", "require_approval": True})
    assert d.hub.guard.context_for(None).hub_mcp_approval == frozenset({"plain", f"plain{CLASH_SUFFIX}"})
    await rpc(d, "mcp.hub_enable", {"name": "plain", "enabled": False})
    assert d.hub.guard.context_for(None).hub_mcp_approval == frozenset()


# ---------------------------------------------------------------- quyền + audit
def test_auth_tables():
    from cfharness.mcp_client.hub_rpc import MUTATING_HUB_MCP

    for m in MUTATING_HUB_MCP:
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED and m in auth.all_mutating(), m
    assert "mcp.hub_list" not in auth.HUMAN_ONLY
    assert {"add", "rm", "enable", "disable", "sync-accounts"} <= HUB_HUMAN_ONLY_CLI["mcp"]


async def test_agent_and_manager_cannot_write_but_manager_reads(d):
    agent = auth.Caller(via="socket", run_id="r_w", agent_id="w1", evidence=["env_run_id"])
    mgr = auth.manager_caller("boss", "r_boss")
    for caller in (agent, mgr):
        for m, p in (("mcp.hub_add", {"name": "evil", "command": "sh"}), ("mcp.hub_update", {"name": "evil", "enabled": True}),
                     ("mcp.hub_rm", {"name": "evil"}), ("mcp.hub_enable", {"name": "evil", "enabled": True}),
                     ("mcp.sync_accounts", {"name": "evil"})):
            with pytest.raises(HubError) as ei:
                await rpc(d, m, p, as_caller=caller)
            assert ei.value.code == -32003, (m, ei.value.message)
    assert d.hub.hub_mcp.list() == []
    await rpc(d, "mcp.hub_add", {"name": "plain", "command": "sh", "env": {"T": "${SOME_SECRET}"}})
    # điều phối viên ĐỌC qua tool hub-self `mcp_hub_list` (tool đọc; RPC thô ngoài MANAGER_ALLOWED vẫn bị daemon từ chối)
    from cfharness.manager.ops import ManagerOps
    from cfharness.mcp_server.hub_self import MANAGER_READ_TOOLS

    assert "mcp_hub_list" in MANAGER_READ_TOOLS
    rows = ManagerOps(d.hub.manager, {"id": "r_x", "agent_id": "boss"}).op_mcp_hub_list({})
    assert [r["name"] for r in rows] == ["plain"] and rows[0]["missing_secrets"] == ["SOME_SECRET"] and "env" not in rows[0]


async def test_audit_has_no_config_values(d):
    d.hub.secrets.set("GH_TOKEN", SECRET_VAL)
    await rpc(d, "mcp.hub_add", dict(STDIO))
    await rpc(d, "mcp.hub_update", {"name": "gh", "env": {"GITHUB_TOKEN": "${GH_TOKEN}", "MODE": "rw"}})
    with pytest.raises(HubError):
        await rpc(d, "mcp.hub_add", {"name": "x1", "command": "sh", "env": {"GITHUB_TOKEN": LITERAL_TOKEN}})
    rows = [dict(r) for r in d.hub.store.conn.execute("SELECT kind, outcome, data FROM audit_log WHERE kind LIKE 'mcp.hub_%'")]
    assert [(r["kind"], r["outcome"]) for r in rows] == [("mcp.hub_add", "ok"), ("mcp.hub_update", "ok"), ("mcp.hub_add", "error")]
    blob = json.dumps(rows, ensure_ascii=False)
    assert SECRET_VAL not in blob and LITERAL_TOKEN not in blob and "${GH_TOKEN}" not in blob and '"MODE": "rw"' not in blob
    assert json.loads(rows[0]["data"])["params"]["env"] == ["GITHUB_TOKEN", "MODE"]


# ---------------------------------------------------------------- phát tán sang tài khoản
async def test_sync_accounts_with_fake_runner_and_matrix(d, tmp_path):
    a = d.hub.accounts.add_token("A", TOK_A)["id"]
    adir = claude_config.ensure(d.hub.paths.home, a)
    _cj(adir, {"notion": {"type": "http", "url": "https://mcp.notion.com/mcp"}})
    _cj(tmp_path / "claude-home", {})
    with pytest.raises(HubError, match="mode=accounts"):
        await rpc(d, "mcp.hub_add", {"name": "nx", "transport": "http", "url": "https://x.example/mcp", "mode": "accounts",
                                     "headers": {"Authorization": "Bearer ${X}"}})
    r = await rpc(d, "mcp.hub_add", {"name": "notion", "transport": "http", "url": "https://mcp.notion.com/mcp", "mode": "accounts"})
    assert r["server"]["runtimes"] == ["claude"]
    await rpc(d, "mcp.hub_add", {"name": "plain", "command": "sh"})
    with pytest.raises(HubError, match="mode=accounts"):
        await rpc(d, "mcp.sync_accounts", {"name": "plain"})  # server mode=run: hub tự nạp, không phát tán
    mx = (await rpc(d, "mcp.hub_list", {}))["matrix"]
    assert mx["servers"] == [{"server": "notion", "enabled": True, "accounts": {"default": "missing", a: "present"}}]
    calls: list[tuple[list[str], dict]] = []

    def runner(argv, env):
        calls.append((argv, env))
        return 0, ""

    d.hub.hub_mcp_runner = runner
    res = await rpc(d, "mcp.sync_accounts", {"name": "notion"})
    assert {x["account"]: x["status"] for x in res["results"]} == {"default": "added", a: "present"}
    assert len(calls) == 1
    argv, env = calls[0]
    assert argv[1:] == ["mcp", "add", "--scope", "user", "--transport", "http", "notion", "https://mcp.notion.com/mcp"]
    assert "CLAUDE_CONFIG_DIR" not in env and "CLAUDE_CODE_OAUTH_TOKEN" not in env
    # mode=accounts không nạp vào run
    d.hub.agents.create({"id": "w1", "name": "w1", "model": "haiku", "tool_policy": {"tools": TOOLS}})
    _, spec, _ = await _run(d)
    assert "notion" not in _mcp(spec) and f"notion{CLASH_SUFFIX}" not in _mcp(spec)


# ---------------------------------------------------------------- doctor / CLI / web
def test_doctor_reports_missing_secret_and_command(hub_home):
    from cfharness import hub_doctor
    from cfharness.store import Store, now_iso

    s = Store(hub_home.db)
    now = now_iso()
    s.conn.execute("INSERT INTO hub_mcp(name, transport, command, args, env, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                   ("ghost", "stdio", "/nonexistent/mcp-ghost", "[]", json.dumps({"T": "${NOPE_SECRET_X}"}), now, now))
    s.close()
    rep = hub_doctor.run(hub_home)
    item = next(x for x in rep["checks"] if x["id"] == "hub_mcp")
    assert not item["ok"] and "NOPE_SECRET_X" in item["detail"] and "không có trên máy" in item["detail"]
    assert "cfharness secret set NOPE_SECRET_X" in item["fix"]


def test_cli_parser_and_text():
    from cfharness.cli import build_parser
    from cfharness.mcp_server.cli import _hub_list_text

    p = build_parser()
    a = p.parse_args(["mcp", "add", "gh", "--env", "T=${GH}", "--", "npx", "-y", "x"])
    assert a.mcp_action == "add" and a.cmd == ["npx", "-y", "x"] and a.env == ["T=${GH}"]
    a = p.parse_args(["mcp", "add", "j", "--url", "https://x/mcp", "--header", "Authorization: Bearer ${J}", "--require-approval"])
    assert a.url == "https://x/mcp" and a.cmd == [] and a.require_approval
    for verb in ("rm", "enable", "disable", "sync-accounts"):
        assert p.parse_args(["mcp", verb, "x"]).mcp_action == verb
    txt = _hub_list_text({"servers": [{"name": "gh", "transport": "stdio", "command": "npx", "args": ["-y"], "enabled": False, "scope": "all",
                                       "runtimes": ["claude"], "missing_secrets": ["GH"], "command_found": True}],
                          "matrix": {"servers": [{"server": "n", "accounts": {"default": "missing"}}]}})
    assert "gh" in txt and "TẮT" in txt and "thiếu secret: GH" in txt and "default=THIẾU" in txt


async def test_web_mcp_page_and_actions(hub_home, monkeypatch):
    from test_web import ISOLATED, _start, _stop
    from cfharness.runtime import FakeRuntime

    monkeypatch.setenv("CFHARNESS_TEST_CLAUDE_HOME", str(hub_home.home / "claude-home"))
    e = await _start(hub_home, FakeRuntime(ISOLATED))
    try:
        e.hub.secrets.set("DOCS_TOKEN", SECRET_VAL)
        await e.login()
        r = await e.client.get("/mcp")
        assert r.status_code == 200 and "MCP của cfharness" in r.text and "MCP theo tài khoản" in r.text
        assert "Bearer ${DOCS_TOKEN}" in r.text and SECRET_VAL not in r.text  # chọn secret theo TÊN
        form = {"name": "docs", "transport": "http", "url": "https://mcp.docs.example/mcp", "auth_secret": "DOCS_TOKEN",
                "runtimes": "claude", "mode": "run", "enabled": "on"}
        r = await e.post("/do/hub_mcp_add", form)  # chưa xác nhận → trang xác nhận, chưa ghi
        assert r.status_code == 200 and e.hub.hub_mcp.list() == []
        r = await e.post("/do/hub_mcp_add", {**form, "confirm": "yes"})
        assert r.status_code == 303
        row = e.hub.hub_mcp.get("docs")
        assert row["headers"] == {"Authorization": "Bearer ${DOCS_TOKEN}"} and row["runtimes"] == ["claude"]
        r = await e.client.get("/mcp?edit=docs")
        assert r.status_code == 200 and "/do/hub_mcp_update" in r.text and "mcp.docs.example" in r.text
        r = await e.post("/do/hub_mcp_disable", {"name": "docs", "confirm": "yes"})
        assert r.status_code == 303 and e.hub.hub_mcp.get("docs")["enabled"] is False
        r = await e.post("/do/hub_mcp_rm", {"name": "docs", "confirm": "yes"})
        assert r.status_code == 303 and e.hub.hub_mcp.list() == []
        aud = [dict(x) for x in e.hub.store.conn.execute("SELECT kind, channel FROM audit_log WHERE kind LIKE 'mcp.hub_%'")]
        assert aud and all(x["channel"] == "web" for x in aud)
    finally:
        await _stop(e)
