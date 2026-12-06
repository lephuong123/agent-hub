"""plan-local-models PR1 — provider `ollama` cho run `claude` (providers.py). `claude` GIẢ (tests/fake_claude_provider.py) ghi lại env/argv/
settings nhận được; không gọi model, không mạng, không Ollama thật.

Đỏ → xanh bắt buộc (plan §7): không bao giờ có token OAuth / luôn có ANTHROPIC_AUTH_TOKEN khi provider ollama; thiếu token → không spawn;
alias được ánh xạ; resume giữ provider của session; env_extra/extra_args đổi endpoint bị từ chối kể cả guard tắt; base_url hostname/IP
public bị từ chối; is_error+success → failed + fail_code; chi phí 0; local_only + cloud → Blocked.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cfharness.claude_adapter import ClaudeStreamAdapter, classify_fail_code
from cfharness.config import DEFAULTS
from cfharness.errors import Blocked, HubError
from cfharness.hub import Hub
from cfharness.providers import ProviderSpec, base_url_problem, validate_setting
from cfharness.runtime import ArgvError, ClaudeCliRuntime, RunSpec, build_argv
from cfharness.runtime.claude_cli import provider_child_env
from conftest import fake_cli

FAKE = Path(__file__).parent / "fake_claude_provider.py"


@pytest.fixture
def dump(tmp_path, monkeypatch):
    p = tmp_path / "dump.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_DUMP", str(p))
    return p


def _calls(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


@pytest.fixture
def hub(hub_home, tmp_path, dump, monkeypatch):
    # env của daemon có token/endpoint của tài khoản Claude → run ollama phải gỡ hết
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "env-oauth-SECRET")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env-SECRET")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://evil.example")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "acct"))
    cfg = {**DEFAULTS["runtime"]["claude"], "binary": str(fake_cli(tmp_path, FAKE))}
    rt = ClaudeCliRuntime(cfg)
    h = Hub(hub_home, runtime=rt)
    rt.secrets = h.secrets
    h.secrets.set("CLAUDE_CODE_OAUTH_TOKEN", "hub-oauth-SECRET")
    h.start()
    h.config.set("runtime.ollama.enabled", True)
    h.config.set("runtime.ollama.small_model", "tiny:1b")
    yield h
    h.store.close()


# ---------------------------------------------------------------------------- env + argv của run ollama
async def test_ollama_run_env_has_provider_token_never_oauth(hub, dump):
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama", "fallback_model": "haiku", "limits": {"max_budget_usd_per_run": 2}})
    run = hub.runs.submit("loc", "xin chào")
    final = await hub.runs.wait(run["id"], 15)
    assert final["outcome"] == "completed", final["error"]
    (call,) = _calls(dump)
    env, argv = call["env"], call["argv"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and "CLAUDE_CONFIG_DIR" not in env
    assert "SECRET" not in json.dumps(env)  # không token OAuth/API key nào của tài khoản Claude
    assert env["ANTHROPIC_AUTH_TOKEN"] == "ollama" and env["ANTHROPIC_API_KEY"] == ""
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:11434"
    # alias: opus/sonnet/subagent = model làm việc, haiku = small_model
    assert env["ANTHROPIC_MODEL"] == env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "qwen2.5:14b"
    assert env["CLAUDE_CODE_SUBAGENT_MODEL"] == "qwen2.5:14b" and env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "tiny:1b"
    assert env["API_TIMEOUT_MS"] == "1800000" and env["CLAUDE_CODE_MAX_RETRIES"] == "2"
    for k in ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING", "DISABLE_AUTOUPDATER"):
        assert env[k] == "1", k
    assert argv[argv.index("--model") + 1] == "qwen2.5:14b"
    assert "--fallback-model" not in argv and "--max-budget-usd" not in argv  # không fallback cloud, không trần giá giả
    assert "--strict-mcp-config" in argv  # không MCP/connector của tài khoản Claude
    # chi phí: bỏ total_cost_usd giả của CLI
    assert final["provider"] == "ollama" and final["cost_usd"] == 0 and final["cost_basis"] == "local"
    assert final["account_id"] is None
    assert hub.store.get_session(final["session_id"])["provider"] == "ollama"


async def test_cloud_run_unchanged_keeps_hub_oauth(hub, dump):
    hub.agents.create({"id": "c", "name": "C", "model": "haiku"})
    final = await hub.runs.wait(hub.runs.submit("c", "hi")["id"], 15)
    assert final["outcome"] == "completed", final["error"]
    env = _calls(dump)[0]["env"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "hub-oauth-SECRET" and "ANTHROPIC_AUTH_TOKEN" not in env
    assert final["provider"] == "cloud" and final["cost_usd"] == 0.37


async def test_missing_auth_token_refuses_spawn(hub, dump, monkeypatch):
    orig = ProviderSpec.env

    def no_token(self):
        e = orig(self)
        e.pop("ANTHROPIC_AUTH_TOKEN", None)
        return e

    monkeypatch.setattr(ProviderSpec, "env", no_token)
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    final = await hub.runs.wait(hub.runs.submit("loc", "hi")["id"], 15)
    assert final["outcome"] == "failed" and "ANTHROPIC_AUTH_TOKEN" in final["error"]
    assert _calls(dump) == []  # không spawn


def test_provider_child_env_unit():
    cfg = DEFAULTS["runtime"]["claude"]
    good = ProviderSpec("ollama", "http://127.0.0.1:11434", "m1").env()
    env = provider_child_env(cfg, good, {"ANTHROPIC_BASE_URL": "https://x"}, base={"CLAUDE_CODE_OAUTH_TOKEN": "t", "ANTHROPIC_FOO": "1", "PATH": "/bin"})
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:11434" and "CLAUDE_CODE_OAUTH_TOKEN" not in env and "ANTHROPIC_FOO" not in env
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "m1"  # small_model null = model
    for drop in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        bad = {k: v for k, v in good.items() if k != drop}
        with pytest.raises(ArgvError):
            provider_child_env(cfg, bad, base={"CLAUDE_CODE_OAUTH_TOKEN": "t"})
    assert ProviderSpec("cloud").env() == {}


# ---------------------------------------------------------------------------- ghim provider theo session
async def test_resume_keeps_session_provider_after_agent_change(hub, dump):
    hub.agents.create({"id": "a", "name": "A", "provider": "ollama"})
    first = await hub.runs.wait(hub.runs.submit("a", "một")["id"], 15)
    hub.agents.update("a", {"provider": "cloud", "model": "sonnet"})
    cont = hub.runs.continue_run(first["id"], "hai")
    assert cont["provider"] == "ollama"
    final = await hub.runs.wait(cont["id"], 15)
    assert final["outcome"] == "completed", final["error"]
    env = _calls(dump)[-1]["env"]
    assert env["ANTHROPIC_AUTH_TOKEN"] == "ollama" and "CLAUDE_CODE_OAUTH_TOKEN" not in env
    # chiều ngược: session cloud giữ cloud dù agent đổi sang ollama
    third = await hub.runs.wait(hub.runs.submit("a", "ba")["id"], 15)
    assert third["provider"] == "cloud"
    hub.agents.update("a", {"provider": "ollama"})
    again = hub.runs.continue_run(third["id"], "bốn")
    assert again["provider"] == "cloud"
    await hub.runs.wait(again["id"], 15)
    assert _calls(dump)[-1]["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "hub-oauth-SECRET"
    # đòi provider khác trên session đã ghim → từ chối
    with pytest.raises(HubError, match="ghim provider"):
        hub.runs.submit("a", "năm", resume_session_id=third["session_id"], parent_run_id=third["id"], provider="ollama")


def test_ollama_disabled_explains(hub):
    hub.config.set("runtime.ollama.enabled", False)
    hub.agents.create({"id": "a", "name": "A", "provider": "ollama"})
    with pytest.raises(HubError, match="runtime.ollama.enabled"):
        hub.runs.submit("a", "hi")
    hub.agents.create({"id": "b", "name": "B"})
    with pytest.raises(HubError, match="chưa bật"):
        hub.runs.submit("b", "hi", provider="ollama")


async def test_run_provider_and_model_shorthand(hub, dump):
    hub.agents.create({"id": "b", "name": "B", "model": "haiku"})
    r = hub.runs.submit("b", "hi", model="ollama/qwen3.5:9b")
    assert r["provider"] == "ollama" and r["model"] == "qwen3.5:9b"
    await hub.runs.wait(r["id"], 15)
    assert _calls(dump)[-1]["env"]["ANTHROPIC_MODEL"] == "qwen3.5:9b"
    with pytest.raises(HubError):
        hub.runs.submit("b", "hi", provider="ollama", model="bad tag; rm -rf")
    with pytest.raises(HubError):
        hub.runs.submit("b", "hi", provider="gemini")


async def test_default_provider_config(hub, dump):
    hub.config.set("runtime.default_provider", "ollama")
    hub.agents.create({"id": "d", "name": "D"})
    r = hub.runs.submit("d", "hi")
    assert r["provider"] == "ollama"
    await hub.runs.wait(r["id"], 15)
    with pytest.raises(ValueError):
        hub.config.set("runtime.default_provider", "lmstudio")


# ---------------------------------------------------------------------------- agent model theo provider
def test_agent_model_provider_aware(hub):
    a = hub.agents.create({"id": "s", "name": "S", "model": "ollama/qwen3.5:9b"})
    assert a["provider"] == "ollama" and a["model"] == "qwen3.5:9b"
    b = hub.agents.create({"id": "t", "name": "T", "provider": "ollama"})
    assert b["model"] == "default"  # = runtime.ollama.model
    with pytest.raises(HubError):
        hub.agents.create({"id": "u", "name": "U", "provider": "ollama", "model": "bad tag!"})
    with pytest.raises(HubError):
        hub.agents.create({"id": "v", "name": "V", "model": "not-a-claude-model"})  # cloud: luật cũ
    with pytest.raises(HubError):
        hub.agents.create({"id": "w", "name": "W", "runtime": "codex", "provider": "ollama"})
    with pytest.raises(HubError):
        hub.agents.create({"id": "x", "name": "X", "provider": "cloud", "model": "ollama/q"})
    # revision + export mang provider
    snap = hub.store.list_revisions("s")[0]["config_snapshot"]
    assert snap["provider"] == "ollama"


def test_manager_cannot_switch_provider(hub):
    from cfharness.manager.permissions import ManagerPermissions

    perms = ManagerPermissions(hub)
    hub.agents.create({"id": "w1", "name": "W1"})
    assert "chỉ người" in (perms.check_agent_spec("w1", {"model": "ollama/q"}, creating=False) or "")


# ---------------------------------------------------------------------------- cấu hình
@pytest.mark.parametrize("url", ["http://localhost:11434", "http://ollama.lan:11434", "http://8.8.8.8:11434", "http://169.254.1.1:11434",
                                 "ftp://127.0.0.1:11434", "http://user:pw@127.0.0.1:11434", "http://0.0.0.0:11434", "http://[fe80::1]:11434"])
def test_base_url_rejected(hub, url):
    with pytest.raises(ValueError):
        hub.config.set("runtime.ollama.base_url", url)


def test_base_url_lan_needs_allow_lan(hub):
    with pytest.raises(ValueError, match="allow_lan"):
        hub.config.set("runtime.ollama.base_url", "http://192.168.1.5:11434")
    hub.config.set("runtime.ollama.allow_lan", True)
    hub.config.set("runtime.ollama.base_url", "http://192.168.1.5:11434")
    with pytest.raises(ValueError, match="allow_lan"):
        hub.config.set("runtime.ollama.allow_lan", False)  # tắt LAN khi base_url đang là LAN → từ chối
    hub.config.set("runtime.ollama.base_url", "http://127.0.0.1:11500")
    assert base_url_problem("http://[::1]:11434") is None


def test_env_extra_anthropic_rejected(hub):
    for key, val in (("runtime.claude.env_extra", {"ANTHROPIC_BASE_URL": "http://127.0.0.1:1"}),
                     ("runtime.claude.env_extra.ANTHROPIC_AUTH_TOKEN", "x"),
                     ("runtime.claude", {**DEFAULTS["runtime"]["claude"], "env_extra": {"anthropic_api_key": "k"}}),
                     ("runtime", {"claude": {"env_extra": {"ANTHROPIC_MODEL": "m"}}})):
        with pytest.raises(ValueError, match="(?i)anthropic_"):
            hub.config.set(key, val)
    hub.config.set("runtime.claude.env_extra", {"MCP_TOOL_TIMEOUT": "900000"})
    with pytest.raises(ValueError):
        validate_setting("runtime.ollama", {"enabled": True, "nope": 1})
    with pytest.raises(ValueError):
        validate_setting("runtime.ollama.max_concurrent", 0)


def _spec(tmp_path, **kw) -> RunSpec:
    return RunSpec(run_id="r1", agent_id="a", prompt="p", cwd=tmp_path, session_id="s", raw_log_path=tmp_path / "r.jsonl",
                   stderr_log_path=tmp_path / "r.err", **kw)


@pytest.mark.parametrize("extra", [["--settings", "/tmp/x.json"], ["--setting-sources=user"], ["--model", "claude-opus-5"], ["--fallback-model=opus"]])
def test_extra_args_endpoint_override_rejected_even_guard_off(tmp_path, extra):
    cfg = {**DEFAULTS["runtime"]["claude"], "isolation": {**DEFAULTS["runtime"]["claude"]["isolation"], "extra_args": extra}}
    for kw in ({"provider": "ollama", "model": "m"}, {"local_only": True}):
        with pytest.raises(ArgvError, match="ollama/local_only"):
            build_argv(_spec(tmp_path, **kw), cfg)  # không permission_prompt_tool/allowed_hooks = guard tắt
    if extra[0].startswith("--model") or extra[0].startswith("--fallback"):
        build_argv(_spec(tmp_path), cfg)  # run cloud, guard tắt: như cũ (cờ model được phép)


# ---------------------------------------------------------------------------- lỗi provider + chi phí
async def test_is_error_success_is_failed_with_fail_code(hub, dump):
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    down = await hub.runs.wait(hub.runs.submit("loc", "down")["id"], 15)
    assert down["outcome"] == "failed" and down["fail_code"] == "provider_unavailable"
    assert down["cost_usd"] == 0
    nom = await hub.runs.wait(hub.runs.submit("loc", "nomodel")["id"], 15)
    assert nom["outcome"] == "failed" and nom["fail_code"] == "model_not_found"
    assert not hub.runs.auth_block  # lỗi endpoint local không khoá "chưa đăng nhập"
    evs = [e.payload for e in hub.store.query_events(run_id=down["id"]) if e.type == "status.update"]
    assert sum(1 for p in evs if p.get("status") == "api_retry") == 2


def test_adapter_fail_code_unit():
    ad = ClaudeStreamAdapter("a", "r")
    ad.feed({"type": "system", "subtype": "api_retry", "attempt": 1})
    evs = ad.feed({"type": "result", "subtype": "success", "is_error": True, "result": "boom"})
    fin = [e for e in evs if e.type == "run.failed"][0]
    assert fin.payload["outcome"] == "failed" and fin.payload["fail_code"] == "provider_unavailable"
    assert classify_fail_code({"api_error_status": 404}, None, 0, "") == "model_not_found"
    assert classify_fail_code({}, None, 0, "Prompt is too long") is None  # không đoán
    ok = ClaudeStreamAdapter("a", "r").feed({"type": "result", "subtype": "success", "is_error": False})
    assert "fail_code" not in [e for e in ok if e.type == "run.completed"][0].payload


# ---------------------------------------------------------------------------- local_only (sàn tối thiểu)
async def test_local_only_never_cloud(hub, dump):
    hub.agents.create({"id": "p", "name": "P", "data_policy": "local_only", "model": "haiku"})
    with pytest.raises(Blocked, match="local_only"):
        hub.runs.submit("p", "hi")  # provider mặc định cloud
    with pytest.raises(Blocked):
        hub.runs.submit("p", "hi", provider="cloud")
    r = hub.runs.submit("p", "hi", provider="ollama")
    final = await hub.runs.wait(r["id"], 15)
    assert final["outcome"] == "completed", final["error"]
    call = _calls(dump)[-1]
    argv, settings = call["argv"], call["settings"]
    assert "--strict-mcp-config" in argv
    deny = argv[argv.index("--disallowedTools") + 1:]
    assert "WebFetch" in deny and "WebSearch" in deny
    if (settings or {}).get("sandbox"):
        assert settings["sandbox"]["network"]["allowedDomains"] == []
    sess = hub.store.get_session(final["session_id"])
    assert sess["data_policy"] == "local_only" and sess["provider"] == "ollama"
    # gỡ local_only khỏi agent: session cũ vẫn mang nhãn → resume không lên cloud được (provider ghim ollama)
    hub.privacy.lower({"agent": "p", "confirm": "p"})  # PR5: hạ mức chỉ qua privacy.lower
    cont = hub.runs.continue_run(final["id"], "tiếp")
    assert cont["provider"] == "ollama" and (cont["run_opts"] or {}).get("data_policy") == "local_only"
    await hub.runs.wait(cont["id"], 15)


def test_local_only_resume_onto_cloud_session_blocked(hub):
    """Session cloud cũ + agent vừa thành local_only → resume (ghim cloud) bị chặn: nội dung mới không lên cloud."""
    hub.agents.create({"id": "q", "name": "Q", "model": "haiku"})
    hub.store.upsert_session("sess-cloud", "q", "r_x", provider="cloud")
    hub.agents.update("q", {"data_policy": "local_only"})
    with pytest.raises(Blocked):
        hub.runs.submit("q", "hi", resume_session_id="sess-cloud")


async def test_keyed_run_and_takeover(hub, dump):
    from cfharness.tui.takeover import prepare, takeover_env

    hub.config.set("runtime.ollama.require_api_key", True)
    hub.agents.create({"id": "keyed", "name": "L", "provider": "ollama"})
    run = hub.runs.submit("keyed", "thiếu khoá")
    failed = await hub.runs.wait(run["id"], 15)
    assert "OLLAMA_API_KEY" in failed["error"] and not _calls(dump)

    key = "local-test-key-123"
    hub.secrets.set("OLLAMA_API_KEY", key)
    run = hub.runs.submit("keyed", "có khoá")
    final = await hub.runs.wait(run["id"], 15)
    assert final["outcome"] == "completed", final["error"]
    (call,) = _calls(dump)
    assert call["env"]["ANTHROPIC_AUTH_TOKEN"] == key
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in call["env"]
    info = prepare(hub, run["id"])
    assert key not in json.dumps([call["argv"], call["settings"], final, info])
    hub.secrets.set("OLLAMA_API_KEY", "rotated-test-key")
    assert takeover_env(info, hub.paths)["ANTHROPIC_AUTH_TOKEN"] == "rotated-test-key"


async def test_keyed_oneshot(hub, tmp_path):
    from cfharness.runtime import OneShotRequest

    script = tmp_path / "oneshot.py"
    script.write_text(
        "import json, os, sys\n"
        "sys.stdin.read()\n"
        "ok = os.environ['ANTHROPIC_AUTH_TOKEN'] == 'test-oneshot-key' and 'CLAUDE_CODE_OAUTH_TOKEN' not in os.environ\n"
        "print(json.dumps({'structured_output': {'authenticated': ok}}))\n",
        encoding="utf-8",
    )
    rt = ClaudeCliRuntime({"binary": str(fake_cli(tmp_path, script, "oneshot"))}, secrets=hub.secrets)
    spec = ProviderSpec("ollama", "http://127.0.0.1:11434", "local", require_api_key=True)
    req = OneShotRequest("test", {}, "", "local", provider="ollama", provider_env=spec.env())
    missing = await rt.oneshot(req)
    assert not missing.ok and "OLLAMA_API_KEY" in missing.error
    hub.secrets.set("OLLAMA_API_KEY", "test-oneshot-key")
    result = await rt.oneshot(req)
    assert result.ok and result.output == {"authenticated": True}


def test_gateway_requests_queue_wait():
    """Qua gateway ai-local (cần khoá) → `claude` gửi `Prefer: wait` để xếp hàng thay vì nhận 429; Ollama trần không thêm header."""
    gw = ProviderSpec("ollama", "http://127.0.0.1:17840", "m1", require_api_key=True).env()
    assert gw["ANTHROPIC_CUSTOM_HEADERS"] == "Prefer: wait"  # provider_child_env đặt env provider SAU khi gỡ ANTHROPIC_* kế thừa
    assert "ANTHROPIC_CUSTOM_HEADERS" not in ProviderSpec("ollama", "http://127.0.0.1:11434", "m1").env()
