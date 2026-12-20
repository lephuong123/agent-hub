"""Bỏ "Đăng nhập của máy" (docs/dev-notes/retire-machine-login.md, chốt 2026-12-20).

Hub KHÔNG BAO GIỜ dùng đăng nhập sẵn của user OS (`~/.claude` Keychain, `~/.codex`, `~/.grok`, `~/.gemini`) cho run/lượt một lần:
chưa có tài khoản → run cloud chờ trong hàng đợi / bị chặn, không spawn; con trỏ `machine` cũ bị gỡ một lần + báo người.
Mọi test ở đây GỠ cờ chỉ-cho-test `CFHARNESS_TEST_MACHINE_LOGIN` (conftest bật cho phần còn lại của bộ test). Không gọi `claude` thật:
`claude` giả ghi lại env nhận được (`tests/fake_claude_provider.py`).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from cfharness.accounts.retire import RETIRED_KEY, retire_notify, retire_state
from cfharness.accounts.service import ACTIVE_KEY, CHECKS_KEY, MACHINE_EMAIL_KEY
from cfharness.config import DEFAULTS
from cfharness.errors import Blocked, HubError
from cfharness.hub import Hub
from cfharness.runtime import RunSpec
from cfharness.runtime import accounts as ra
from cfharness.runtime.claude_cli import (OAUTH_TOKEN_SECRET, AccountRequired, ClaudeCliRuntime, child_env, has_hub_credential)
from conftest import fake_cli

FAKE = Path(__file__).parent / "fake_claude_provider.py"
TOK = "sk-ant-oat01-" + "R" * 40


@pytest.fixture(autouse=True)
def _real_gate(monkeypatch):
    """Cổng tài khoản như hub thật (không cờ chỉ-cho-test)."""
    monkeypatch.delenv("CFHARNESS_TEST_MACHINE_LOGIN", raising=False)


@pytest.fixture
def dump(tmp_path, monkeypatch):
    p = tmp_path / "dump.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_DUMP", str(p))
    return p


def _calls(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


def _spec(tmp_path: Path, **kw) -> RunSpec:
    base = dict(run_id="r_1", agent_id="a", prompt="hi", cwd=tmp_path, session_id="11111111-2222-3333-4444-555555555555",
                raw_log_path=tmp_path / "r.jsonl", stderr_log_path=tmp_path / "r.err")
    base.update(kw)
    return RunSpec(**base)


@pytest.fixture
def hub(hub_home, tmp_path, dump, monkeypatch):
    # shell khởi động daemon có thông tin đăng nhập của MÁY → không bao giờ tới tiến trình claude
    monkeypatch.setenv(OAUTH_TOKEN_SECRET, "env-machine-oauth-SECRET")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "env-machine-auth-SECRET")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    cfg = {**DEFAULTS["runtime"]["claude"], "binary": str(fake_cli(tmp_path, FAKE))}
    rt = ClaudeCliRuntime(cfg)
    h = Hub(hub_home, runtime=rt)
    rt.secrets = h.secrets
    h.start()
    h.agents.create({"id": "w", "name": "W"})
    yield h
    h.store.close()


# ---------------------------------------------------------------------------- runtime claude: cổng lúc spawn
def test_run_env_without_token_refuses_never_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv(OAUTH_TOKEN_SECRET, "env-machine-oauth")
    rt = ClaudeCliRuntime(dict(DEFAULTS["runtime"]["claude"]), secrets=None)
    with pytest.raises(AccountRequired) as e:
        rt._run_env(_spec(tmp_path))
    assert e.value.data == {"fail_code": "account_required"}
    # connector (auth_mode login) không có thư mục cấu hình riêng của tài khoản → cũng từ chối (không phiên /login của máy)
    with pytest.raises(AccountRequired):
        rt._run_env(_spec(tmp_path, auth_mode="login"))
    # có thư mục riêng → được, và không token nào lọt vào
    env = rt._run_env(_spec(tmp_path, auth_mode="login", claude_config_dir=str(tmp_path / "cfg")))
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "cfg") and OAUTH_TOKEN_SECRET not in env


def test_child_env_strips_inherited_machine_credentials(monkeypatch):
    for k in (OAUTH_TOKEN_SECRET, "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
        monkeypatch.setenv(k, "inherited")
    env = child_env(dict(DEFAULTS["runtime"]["claude"]))
    for k in (OAUTH_TOKEN_SECRET, "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
        assert k not in env, k
    # có token của hub → đúng token đó (thắng mọi giá trị kế thừa)
    assert child_env(dict(DEFAULTS["runtime"]["claude"]), oauth_token="hub-tok")[OAUTH_TOKEN_SECRET] == "hub-tok"


def test_run_env_extra_cannot_bring_cloud_credentials(tmp_path):
    from cfharness.secrets import SecretStore

    sec = SecretStore(tmp_path / "secrets", env_fallback=False)
    sec.set(OAUTH_TOKEN_SECRET, TOK)
    rt = ClaudeCliRuntime(dict(DEFAULTS["runtime"]["claude"]), secrets=sec)
    env = rt._run_env(_spec(tmp_path, env_extra={"CLAUDE_CODE_USE_BEDROCK": "1", OAUTH_TOKEN_SECRET: "from-run"}))
    assert env[OAUTH_TOKEN_SECRET] == TOK and "CLAUDE_CODE_USE_BEDROCK" not in env


async def test_auth_status_and_oneshot_never_use_machine_login(tmp_path, dump):
    rt = ClaudeCliRuntime({**DEFAULTS["runtime"]["claude"], "binary": str(fake_cli(tmp_path, FAKE))}, secrets=None)
    assert await rt.auth_status() is False
    assert await rt.login_available() is False
    from cfharness.runtime.base import OneShotRequest

    res = await rt.oneshot(OneShotRequest(prompt="hello", schema={"type": "object"}, system="s", model="haiku"))
    assert res.ok is False and "tài khoản Claude" in (res.error or "")
    assert _calls(dump) == []  # không spawn claude nào


def test_has_hub_credential_is_file_only(tmp_path, monkeypatch):
    from cfharness.secrets import SecretStore

    monkeypatch.setenv(OAUTH_TOKEN_SECRET, "env-only")
    sec = SecretStore(tmp_path / "secrets", env_fallback=True)
    assert has_hub_credential(sec) is False  # token chỉ trong env (của máy) không tính
    sec.set(OAUTH_TOKEN_SECRET, TOK)
    assert has_hub_credential(sec) is True


# ---------------------------------------------------------------------------- hub: chặn run, hàng đợi chờ, mở khoá khi dùng tài khoản
async def test_no_account_blocks_submit_and_status_says_account_required(hub, dump):
    ab = hub.runs.auth_block
    assert ab and ab["account_required"] is True
    assert hub.store.state_get("auth_block") is None  # tính trực tiếp, không lưu
    with pytest.raises(Blocked) as e:
        hub.runs.submit("w", "làm việc")
    assert e.value.data["wait_reason"] == "account_required" and e.value.data["account_required"] == "claude"
    assert _calls(dump) == []


async def test_queued_run_waits_then_runs_with_account_token(hub, dump):
    hub.secrets.set(OAUTH_TOKEN_SECRET, TOK)
    hub.config.set("hub.max_concurrent_runs", 1)
    first = hub.runs.submit("w", "hold:1.5")
    second = hub.runs.submit("w", "xong")  # xếp hàng sau run đầu (trần đồng thời 1)
    for _ in range(100):  # run đầu đã spawn (mang token) trước khi gỡ tài khoản
        if _calls(dump):
            break
        await asyncio.sleep(0.05)
    hub.secrets.delete(OAUTH_TOKEN_SECRET)  # người gỡ tài khoản trong lúc run thứ hai còn chờ
    await hub.runs.wait(first["id"], 30)
    await asyncio.sleep(0.3)
    hub.runs.tick()
    r = hub.store.get_run(second["id"])
    assert r["status"] == "queued" and hub.runs.queue_wait.get(second["id"]) == "account_required"
    assert len(_calls(dump)) == 1  # chỉ run đầu đã spawn
    hub.secrets.set(OAUTH_TOKEN_SECRET, TOK)  # đăng nhập lại → hàng đợi chạy tiếp
    hub.runs.tick()
    final = await hub.runs.wait(second["id"], 30)
    assert final["outcome"] == "completed", final
    env = _calls(dump)[-1]["env"]
    assert env[OAUTH_TOKEN_SECRET] == TOK
    assert "ANTHROPIC_AUTH_TOKEN" not in env and "CLAUDE_CODE_USE_BEDROCK" not in env


async def test_spawn_gate_fails_run_account_required_without_spawn(hub, dump):
    # lọt qua cổng submit/tick (vd tài khoản bị gỡ giữa hai bước): runtime vẫn chặn, run failed, không tiến trình claude nào
    hub.runs.claude_account_missing = lambda: False  # type: ignore[method-assign]
    run = hub.runs.submit("w", "làm việc")
    final = await hub.runs.wait(run["id"], 30)
    assert final["outcome"] == "failed" and final.get("fail_code") == "account_required", final
    assert _calls(dump) == []


async def test_using_an_account_unblocks(hub, dump):
    with pytest.raises(Blocked):
        hub.runs.submit("w", "x")
    acc = hub.accounts.add_token("Công việc", TOK)
    assert hub.runs.auth_block  # thêm chưa đủ — hub không tự chọn tài khoản (không tự đổi)
    hub.accounts.use(acc["id"])
    assert hub.runs.auth_block is None
    run = hub.runs.submit("w", "xong")
    final = await hub.runs.wait(run["id"], 30)
    assert final["outcome"] == "completed", final
    assert _calls(dump)[-1]["env"][OAUTH_TOKEN_SECRET] == TOK


async def test_local_model_runs_without_claude_account(hub, dump):
    hub.config.set("runtime.ollama.enabled", True)
    hub.config.set("runtime.ollama.small_model", "tiny:1b")
    hub.agents.create({"id": "loc", "name": "L", "provider": "ollama"})
    run = hub.runs.submit("loc", "xong")  # không Blocked
    final = await hub.runs.wait(run["id"], 30)
    assert final["outcome"] == "completed", final
    env = _calls(dump)[-1]["env"]
    assert OAUTH_TOKEN_SECRET not in env and env.get("ANTHROPIC_AUTH_TOKEN") != "env-machine-auth-SECRET"


async def test_studio_hub_token_set_by_admind_is_unaffected(hub, dump):
    """Hub Studio/portal: admind đặt thẳng secret `CLAUDE_CODE_OAUTH_TOKEN` (`cfharness secret set`, không qua danh sách tài
    khoản) — đó là token DO HUB CẤP, không phải đăng nhập của máy: không bị chặn, dọn một lần không dừng/không báo gì."""
    hub.secrets.set(OAUTH_TOKEN_SECRET, TOK)  # (cổng addon ai.claude của chế độ portal là chuyện riêng — tests/test_addons.py)
    assert hub.accounts.active_id() in (None, "custom") and hub.runs.auth_block is None
    hub.store.state_set(RETIRED_KEY, None)
    retire_state(hub)
    assert retire_notify(hub) is None and hub.secrets.get(OAUTH_TOKEN_SECRET) == TOK
    final = await hub.runs.wait(hub.runs.submit("w", "xong")["id"], 30)
    assert final["outcome"] == "completed", final
    assert _calls(dump)[-1]["env"][OAUTH_TOKEN_SECRET] == TOK


def test_machine_account_rejected_everywhere(hub):
    for fn in (hub.accounts.use, hub.accounts.remove, hub.accounts.get):
        with pytest.raises(HubError) as e:
            fn("machine")
        assert (e.value.data or {}).get("account_required")
    assert all(a["id"] != "machine" for a in hub.accounts.list()["accounts"])
    assert hub.accounts.active_id() is None


# ---------------------------------------------------------------------------- codex / grok / gemini
def test_runtime_accounts_have_no_machine_and_require_account(tmp_path):
    home = tmp_path / "hub"
    assert ra.active_account(home, "codex") is None
    with pytest.raises(ra.RuntimeAccountRequired) as e:
        ra.account_env(home, "codex")
    assert (getattr(e.value, "data", None) or {}).get("fail_code") == "account_required"
    assert ra.run_account_key(home, "codex") == f"codex:{ra.NO_ACCOUNT}"
    root = home / "runtime-accounts"
    root.mkdir(parents=True)
    (root / "accounts.json").write_text(json.dumps({"codex": {"active": "machine", "accounts": []}}), encoding="utf-8")
    assert ra.active_account(home, "codex") is None  # con trỏ cũ `machine` = chưa có tài khoản


async def test_codex_agent_blocked_without_account(hub):
    hub.config.set("runtime.codex.enabled", True)
    hub.agents.create({"id": "cx", "name": "CX", "runtime": "codex"})
    hub.runs._runtime = None  # runtime theo agent (không runtime tiêm vào) — cổng runtime_account_missing áp dụng
    with pytest.raises(Blocked) as e:
        hub.runs.submit("cx", "x")
    assert e.value.data["account_required"] == "codex" and e.value.data["wait_reason"] == "account_required"


def test_rpc_runtime_env_strips_inherited_api_keys(tmp_path, monkeypatch):
    from cfharness.runtime.rpcbase import RpcRuntime

    monkeypatch.setenv("OPENAI_API_KEY", "machine-openai")
    monkeypatch.setenv("CODEX_API_KEY", "machine-codex")
    home = tmp_path / "hub"
    root = home / "runtime-accounts"
    (root / "codex" / "a_00000001").mkdir(parents=True)
    (root / "accounts.json").write_text(json.dumps({"codex": {"active": "a_00000001", "accounts": [{"id": "a_00000001", "label": "A"}]}}),
                                        encoding="utf-8")
    from cfharness.runtime.codex import CodexRuntime

    rt = CodexRuntime({**DEFAULTS["runtime"]["codex"], "hub_home": str(home)})
    env = RpcRuntime._env(rt, _spec(tmp_path))
    assert "OPENAI_API_KEY" not in env and "CODEX_API_KEY" not in env


# ---------------------------------------------------------------------------- bước một lần: dọn con trỏ + báo người
def _seed_machine(h: Hub) -> None:
    h.store.state_set(RETIRED_KEY, None)
    h.store.state_set(ACTIVE_KEY, "machine")
    h.store.state_set(CHECKS_KEY, {"machine": {"status": "ok"}})
    h.store.state_set(MACHINE_EMAIL_KEY, "me@example.com")
    root = Path(h.paths.home) / "runtime-accounts"
    root.mkdir(parents=True, exist_ok=True)
    (root / "accounts.json").write_text(json.dumps({"codex": {"active": "machine", "accounts": []}}), encoding="utf-8")
    (root / "status-cache.json").write_text(json.dumps({"codex:machine": {"email": "me@example.com"}}), encoding="utf-8")
    gem = Path(h.paths.home) / "runtime-homes" / "gemini" / ".gemini"
    gem.mkdir(parents=True, exist_ok=True)
    target = Path(h.paths.home) / "fake-user-gemini-oauth.json"
    target.write_text("{}")
    (gem / "oauth_creds.json").symlink_to(target)


async def test_retire_clears_pointers_once_and_notifies(hub_home, tmp_path, dump):
    cfg = {**DEFAULTS["runtime"]["claude"], "binary": str(fake_cli(tmp_path, FAKE))}
    h = Hub(hub_home, runtime=ClaudeCliRuntime(cfg))
    try:
        _seed_machine(h)
        h.agents.create({"id": "cx", "name": "CX", "runtime": "codex"})
        rec = retire_state(h)
        assert rec and rec["claude_pointer"] == "machine" and "codex" in rec["runtimes"] and rec["gemini_links_removed"] == 1
        assert h.store.state_get(ACTIVE_KEY) is None and "machine" not in (h.store.state_get(CHECKS_KEY) or {})
        assert h.store.state_get(MACHINE_EMAIL_KEY) is None
        st = json.loads((Path(h.paths.home) / "runtime-accounts" / "accounts.json").read_text())
        assert st["codex"]["active"] is None
        assert "codex:machine" not in json.loads((Path(h.paths.home) / "runtime-accounts" / "status-cache.json").read_text())
        assert (Path(h.paths.home) / "fake-user-gemini-oauth.json").exists()  # chỉ gỡ liên kết, không đụng file của người
        assert retire_state(h) is None  # một lần
        payload = retire_notify(h)
        assert payload == {"claude": True, "runtimes": ["codex"], "stopped_runs": 0}
        assert retire_notify(h) is None  # báo một lần
        types = [r[0] for r in h.store.conn.execute("SELECT type FROM events WHERE type IN ('account.machine_retired','auth.blocked')")]
        assert types == ["account.machine_retired", "auth.blocked"]
        blocked = json.loads(h.store.conn.execute("SELECT payload FROM events WHERE type='auth.blocked'").fetchone()[0])
        assert blocked["account_required"] is True
        assert h.store.conn.execute("SELECT COUNT(*) FROM audit_log WHERE kind='account.machine_retired'").fetchone()[0] == 1
    finally:
        h.store.close()


async def test_retire_silent_when_hub_has_own_account(hub_home, tmp_path):
    cfg = {**DEFAULTS["runtime"]["claude"], "binary": str(fake_cli(tmp_path, FAKE))}
    h = Hub(hub_home, runtime=ClaudeCliRuntime(cfg))
    try:
        h.secrets.set(OAUTH_TOKEN_SECRET, TOK)
        h.store.state_set(RETIRED_KEY, None)
        assert retire_state(h) is not None
        assert retire_notify(h) is None  # có token, không agent runtime khác → không có gì phải báo
        assert h.store.conn.execute("SELECT COUNT(*) FROM events WHERE type='account.machine_retired'").fetchone()[0] == 0
    finally:
        h.store.close()


def test_slack_text_for_account_required_is_fixed():
    from cfharness.events import make_event
    from cfharness.notify.slack import format_message

    ev = make_event("auth.blocked", None, {"message": "<script>x</script>", "account_required": True})
    txt = format_message(ev) or ""
    assert "Cần đăng nhập tài khoản Claude" in txt and "<script>" not in txt
