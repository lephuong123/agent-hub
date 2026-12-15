"""Runtime Gemini (`gemini --acp`) với CLI GIẢ `tests/fake_gemini.py` — dạng message tổng hợp từ mã nguồn Gemini CLI v0.73.0, chưa ghi
từ CLI thật (docs/dev-notes/plan-gemini-runtime.md mục "Spike 2026-12-15"). Không gọi model, không đăng nhập Google.

Kiểm: dựng argv/env (admin policy mọi tool hỏi hub, cài đặt hệ thống ưu tiên cao nhất, lọc MCP theo tên server của hub, bỏ biến đăng
nhập kế thừa), cô lập theo tài khoản (`GEMINI_CLI_HOME`), khoá API chỉ trong env tiến trình con + che theo giá trị + không vào audit,
guard FAIL-CLOSED (không bao giờ chọn "luôn cho phép"), hạn mức gắn khoá tài khoản `gemini:<id>` (không phải Claude), cổng tắt mặc định.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cfharness.config import DEFAULTS
from cfharness.errors import HubError
from cfharness.runtime import GeminiRuntime, RuntimeError_, make_runtime
from cfharness.runtime.gemini import NO_MCP_SENTINEL, map_tool, prepare_machine_home
from test_runtime_rpc import Guard, _log, _run, _spec, _types

HERE = Path(__file__).parent
FAKE = HERE / "fake_gemini.py"
KEY = "AIzaFAKEgeminiKEY0123456789abcdefXYZ"


@pytest.fixture
def ghome(tmp_path, monkeypatch):
    """HOME giả (không bao giờ chạm `~/.gemini` thật) + biến đăng nhập kế thừa phải bị bỏ."""
    home = tmp_path / "home"
    (home / ".gemini").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GEMINI_API_KEY", "inherited-key-must-not-leak")
    monkeypatch.setenv("GOOGLE_API_KEY", "inherited-google-key")
    monkeypatch.setenv("GEMINI_FORCE_ENCRYPTED_FILE_STORAGE", "true")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    return home


def _rt(tmp_path, monkeypatch, *, enabled: bool = True, secrets: Any = None, **cfg: Any) -> tuple[GeminiRuntime, Path]:
    log = tmp_path / "gemini.log"
    monkeypatch.setenv("FAKE_GEMINI_LOG", str(log))
    base = {**DEFAULTS["runtime"]["gemini"], "enabled": enabled, "binary": str(FAKE), "hub_home": str(tmp_path / "hub"), **cfg}
    return GeminiRuntime(base, secrets=secrets), log


def _accounts_json(hub: Path, accounts: list[dict], active: str) -> None:
    root = hub / "runtime-accounts"
    root.mkdir(parents=True, exist_ok=True)
    (root / "accounts.json").write_text(json.dumps({"gemini": {"active": active, "accounts": accounts}}), encoding="utf-8")


# ------------------------------------------------------------------ dựng argv / env
@pytest.mark.asyncio
async def test_argv_env_settings_and_allow_flow(tmp_path, monkeypatch, ghome):
    (ghome / ".gemini" / "oauth_creds.json").write_text('{"refresh_token": "x"}', encoding="utf-8")
    rt, log = _rt(tmp_path, monkeypatch)
    spec = _spec(tmp_path, prompt="please edit and mcp")
    g = Guard()
    spec.control_handler = g
    evs, h = await _run(rt, spec)
    t = _types(evs)
    assert t[0] == "run.started" and "run.completed" in t and "run.failed" not in t, t
    # guard hỏi MỌI tool, tên/input kiểu Claude (shell = đúng chuỗi lệnh; sửa file = Edit từ diff; MCP = mcp__server__tool)
    assert [c["tool_name"] for c in g.calls] == ["Bash", "Edit", "mcp__hub-self__task_list"]
    assert g.calls[0]["input"] == {"command": "echo hi"}
    assert g.calls[1]["input"]["file_path"].endswith("notes.txt") and g.calls[1]["input"]["new_string"] == "b"
    entries = _log(log)
    argv = next(e for e in entries if e["kind"] == "argv")
    a = argv["argv"]
    assert a[0] == "--acp" and a[a.index("--approval-mode") + 1] == "default"
    assert a[a.index("--allowed-mcp-server-names") + 1] == "hub-self"  # chỉ server của hub (hub-guard bị bỏ)
    assert a[a.index("-e") + 1] == "none" and "--yolo" not in a
    assert 'decision = "ask_user"' in argv["policy"] and 'toolName = "*"' in argv["policy"]
    st = json.loads(argv["settings"])
    assert st["security"]["disableYoloMode"] is True and st["security"]["disableAlwaysAllow"] is True
    assert st["security"]["enablePermanentToolApproval"] is False and st["security"]["auth"]["selectedType"] == "oauth-personal"
    assert st["hooksConfig"]["enabled"] is False and st["experimental"]["enableAgents"] is False
    assert st["mcp"]["allowed"] == ["hub-self"] and st["admin"]["extensions"]["enabled"] is False
    env = argv["env"]
    assert env["GOOGLE_GENAI_USE_GCA"] == "true" and env["NO_BROWSER"] == "true"
    for leaked in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_FORCE_ENCRYPTED_FILE_STORAGE", "GOOGLE_GENAI_USE_VERTEXAI"):
        assert leaked not in env, leaked
    # tài khoản machine: home RIÊNG của hub, phiên trỏ symlink về ~/.gemini (không settings/GEMINI.md của người dùng)
    mh = tmp_path / "hub" / "runtime-homes" / "gemini"
    assert Path(env["GEMINI_CLI_HOME"]) == mh
    link = mh / ".gemini" / "oauth_creds.json"
    assert link.is_symlink() and Path(link.resolve()) == (ghome / ".gemini" / "oauth_creds.json").resolve()
    new = next(e for e in entries if e["kind"] == "request" and e["method"] == "session/new")
    assert [m["name"] for m in new["params"]["mcpServers"]] == ["hub-self"]
    assert "<hub_instructions>" in next(e for e in entries if e["kind"] == "prompt")["text"]
    # chỉ chọn "một lần" — fake luôn gửi proceed_always, hub không bao giờ chọn
    assert [e["choice"] for e in entries if e["kind"] == "permission"] == ["proceed_once"] * 3
    usage = next(e for e in evs if e.type == "usage.tick" and e.payload.get("estimated") is False).payload
    assert usage["input_tokens"] == 60 and usage["cache_read_input_tokens"] == 40 and usage["output_tokens"] == 25
    assert usage["cost_usd"] == 0
    assert h.exit_code == 0


def test_settings_files_private_and_mcp_sentinel(tmp_path, monkeypatch, ghome):
    rt, _ = _rt(tmp_path, monkeypatch)
    spec = _spec(tmp_path)
    spec.mcp_config_path.write_text(json.dumps({"mcpServers": {"hub-guard": {"command": "x"}}}), encoding="utf-8")
    a = rt._argv(spec)
    assert a[a.index("--allowed-mcp-server-names") + 1] == NO_MCP_SENTINEL  # danh sách rỗng = cho mọi server → không bao giờ rỗng
    env = rt._env(spec)
    p = Path(env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"])
    assert json.loads(p.read_text())["mcp"]["allowed"] == [NO_MCP_SENTINEL]
    assert (p.stat().st_mode & 0o777) == 0o600
    policy = Path(a[a.index("--admin-policy") + 1])
    assert (policy.stat().st_mode & 0o777) == 0o600


def test_rejects_claude_only_features_and_override_flags(tmp_path, monkeypatch, ghome):
    rt, _ = _rt(tmp_path, monkeypatch)
    for field, val in (("json_schema", {"type": "object"}), ("agents_json", {"r": {}}), ("connectors", ["Slack"])):
        spec = _spec(tmp_path)
        setattr(spec, field, val)
        with pytest.raises(RuntimeError_):
            rt._argv(spec)
    for bad in (["--yolo"], ["--approval-mode=yolo"], ["--admin-policy", "/tmp/x.toml"], ["-e", "evil"]):
        rt2, _ = _rt(tmp_path, monkeypatch, extra_args=bad)
        with pytest.raises(RuntimeError_):
            rt2._argv(_spec(tmp_path))


def test_system_policies_present_refuses(tmp_path, monkeypatch, ghome):
    """Gemini bỏ qua `--admin-policy` khi thư mục chính sách hệ thống có .toml → hub không bảo đảm guard → từ chối chạy."""
    from cfharness.runtime import gemini as gm

    pol = tmp_path / "syspol"
    pol.mkdir()
    monkeypatch.setattr(gm, "system_policies_dir", lambda: pol)
    rt, _ = _rt(tmp_path, monkeypatch)
    rt._argv(_spec(tmp_path))
    (pol / "org.toml").write_text('[[rule]]\ntoolName = "*"\ndecision = "allow"\npriority = 1\n')
    with pytest.raises(RuntimeError_) as ei:
        rt._argv(_spec(tmp_path))
    assert "chính sách hệ thống" in str(ei.value)


def test_map_tool_shapes():
    assert map_tool({"kind": "execute", "title": "rm -rf build"}) == ("Bash", {"command": "rm -rf build"})
    assert map_tool({"kind": "edit", "content": [{"type": "diff", "path": "/w/a.py", "oldText": None, "newText": "x"}]}) == \
        ("Write", {"file_path": "/w/a.py", "content": "x"})
    name, inp = map_tool({"kind": "delete", "content": [{"type": "diff", "path": "/w/a.py", "oldText": "x", "newText": ""}]})
    assert name == "Bash" and inp["command"].startswith("rm -- ")  # xoá file → guard phân loại như rm
    assert map_tool({"kind": "read", "locations": [{"path": "/w/r.md"}]}) == ("Read", {"file_path": "/w/r.md"})
    assert map_tool({"kind": "fetch", "title": "https://example.com"}) == ("WebFetch", {"url": "https://example.com"})
    assert map_tool({"kind": "other", "_meta": {"gemini-cli": {"mcp": {"server_name": "crm", "tool_name": "delete"}}}}) == \
        ("mcp__crm__delete", {})
    assert map_tool({"kind": "think", "title": "Planning"})[0] == "gemini:Planning"


# ------------------------------------------------------------------ fail-closed
@pytest.mark.asyncio
@pytest.mark.parametrize("guard", [Guard(deny=("Bash",)), Guard(fail=True), None])
async def test_guard_deny_error_or_missing_is_fail_closed(tmp_path, monkeypatch, ghome, guard):
    rt, log = _rt(tmp_path, monkeypatch)
    spec = _spec(tmp_path)
    spec.control_handler = guard
    evs, _ = await _run(rt, spec)
    choices = [e["choice"] for e in _log(log) if e["kind"] == "permission"]
    assert choices == ["cancel"], choices  # từ chối/lỗi/không có bộ xử lý → cancel; không bao giờ proceed_*
    done = [e.payload for e in evs if e.type == "tool.complete"]
    assert done and done[0]["is_error"] is True
    assert "run.completed" in _types(evs)  # lỗi tool trả cho model, lượt vẫn kết thúc bình thường


@pytest.mark.asyncio
async def test_guard_timeout_is_fail_closed(tmp_path, monkeypatch, ghome):
    rt, log = _rt(tmp_path, monkeypatch, approval_timeout_s=0.3)
    spec = _spec(tmp_path)
    spec.control_handler = Guard(delay=5)
    await _run(rt, spec)
    assert [e["choice"] for e in _log(log) if e["kind"] == "permission"] == ["cancel"]


# ------------------------------------------------------------------ cổng tắt mặc định
def test_disabled_by_default_gate(tmp_path, monkeypatch, ghome):
    assert DEFAULTS["runtime"]["gemini"]["enabled"] is False
    rt = make_runtime({"runtime": DEFAULTS["runtime"]}, kind="gemini", hub_home=tmp_path / "hub")
    assert isinstance(rt, GeminiRuntime)
    with pytest.raises(RuntimeError_) as ei:
        rt._argv(_spec(tmp_path))
    assert "runtime.gemini.enabled" in str(ei.value)


@pytest.mark.asyncio
async def test_disabled_gate_in_hub_agent_create_and_spawn(hub_home, tmp_path, monkeypatch, ghome):
    from cfharness.hub import Hub

    h = Hub(hub_home)
    h.start()
    try:
        with pytest.raises(HubError) as ei:
            h.agents.create({"id": "g", "name": "G", "runtime": "gemini"})
        assert "chưa bật" in str(ei.value)
        h.agents.create({"id": "c", "name": "C"})
        with pytest.raises(HubError):
            h.agents.update("c", {"runtime": "gemini"})
        # agent đã có (vd nhập từ gói / bật rồi tắt): spawn bị từ chối rõ, không chạy CLI
        h.config.set("runtime.gemini.enabled", True)
        h.agents.create({"id": "g", "name": "G", "runtime": "gemini"})
        h.config.set("runtime.gemini.enabled", False)
        h.config.set("runtime.gemini.binary", str(FAKE))
        run = h.runs.submit("g", "say hi")
        final = await h.runs.wait(run["id"], 30)
        assert final["status"] == "failed" and "runtime.gemini.enabled" in (final.get("error") or ""), final
    finally:
        await h.stop() if asyncio.iscoroutinefunction(getattr(h, "stop", None)) else None
        h.store.close()


def test_manager_stays_on_claude(hub_home, ghome):
    import cfharness.web.app  # noqa: F401 — nạp app trước (web.manager nhập ngược app)
    from cfharness.hub import Hub
    from cfharness.web.manager import _mgr_create_params

    with pytest.raises(ValueError):
        _mgr_create_params({"runtime": "gemini", "agent_id": "boss"})
    h = Hub(hub_home)
    try:
        assert "Gemini" in (h.manager.perms.manager_config_problem({"id": "m", "runtime": "gemini"}) or "")
    finally:
        h.store.close()


# ------------------------------------------------------------------ tài khoản: cô lập + khoá API
@pytest.mark.asyncio
async def test_active_account_isolation_and_project(tmp_path, monkeypatch, ghome):
    hub = tmp_path / "hub"
    _accounts_json(hub, [{"id": "a_1234abcd", "label": "Công ty", "project": "acme-gemini-prj"}], "a_1234abcd")
    rt, log = _rt(tmp_path, monkeypatch)
    spec = _spec(tmp_path)
    spec.control_handler = Guard()
    await _run(rt, spec)
    env = next(e for e in _log(log) if e["kind"] == "argv")["env"]
    assert Path(env["GEMINI_CLI_HOME"]) == hub / "runtime-accounts" / "gemini" / "a_1234abcd"
    assert env["GOOGLE_CLOUD_PROJECT"] == "acme-gemini-prj" and env["GOOGLE_GENAI_USE_GCA"] == "true"


@pytest.mark.asyncio
async def test_api_key_account_env_only_and_redacted(tmp_path, monkeypatch, ghome):
    from cfharness.redact import mask_values
    from cfharness.secrets import SecretStore

    hub = tmp_path / "hub"
    sec = SecretStore(hub / "secrets")
    sec.set("GEMINI_ACCT_A_0000BEEF", KEY)
    _accounts_json(hub, [{"id": "a_0000beef", "label": "Khoá", "auth": "api_key"}], "a_0000beef")
    rt, log = _rt(tmp_path, monkeypatch, secrets=sec)
    spec = _spec(tmp_path, prompt=f"echo the key {KEY} please")
    spec.control_handler = Guard()
    evs, h = await _run(rt, spec)
    argv = next(e for e in _log(log) if e["kind"] == "argv")
    assert argv["env"]["GEMINI_API_KEY"] == "sha256:" + hashlib.sha256(KEY.encode()).hexdigest()  # đúng khoá, chỉ ở env con
    assert "GOOGLE_GENAI_USE_GCA" not in argv["env"]
    assert json.loads(argv["settings"])["security"]["auth"]["selectedType"] == "gemini-api-key"
    assert KEY not in json.dumps(argv["argv"]) and KEY not in json.dumps(h.argv_redacted)
    import gzip

    raw = gzip.open(h.raw_log_final, "rt", encoding="utf-8").read() if h.raw_log_final.suffix == ".gz" else h.raw_log_final.read_text()
    assert "echo the key" in raw  # lời agent lặp prompt có trong raw log…
    assert KEY not in raw  # raw stdout che theo GIÁ TRỊ (SecretStore đăng ký)
    assert KEY not in mask_values(f"x {KEY} y")
    from cfharness.redact import redact

    assert not any(KEY in json.dumps(redact(e.payload), ensure_ascii=False) for e in evs)  # lớp che của bus/DB (Hub.publish) bắt được
    # thiếu secret → không spawn (không rơi về đăng nhập khác)
    sec.delete("GEMINI_ACCT_A_0000BEEF")
    with pytest.raises(RuntimeError_):
        rt._env(_spec(tmp_path, run_id="run-2"))


@pytest.mark.asyncio
async def test_add_key_and_login_code_never_audited(tmp_path, ghome):
    from cfharness.runtime import accounts as acc_mod
    from cfharness.secrets import SecretStore

    hub_dir = tmp_path / "hub"
    records: list[dict] = []
    sec = SecretStore(hub_dir / "secrets")
    hub = SimpleNamespace(config=SimpleNamespace(get=lambda k, d=None: {"binary": "gemini"} if k == "runtime.gemini" else d),
                          paths=SimpleNamespace(home=hub_dir), secrets=sec,
                          audit=SimpleNamespace(record=lambda *a, **kw: records.append({"args": a, **kw})))
    daemon = SimpleNamespace(hub=hub, methods={})
    acc_mod.register_rpc(daemon)
    res = await daemon.methods["runtime_account.add_key"]({"kind": "gemini", "label": "Dự phòng", "api_key": KEY, "project": "acme-prj-01"})
    aid = next(a["id"] for a in res["gemini"]["accounts"] if not a["machine"])
    assert sec.get(acc_mod.api_key_secret(aid)) == KEY
    with pytest.raises(HubError):  # chưa có lượt đăng nhập
        await daemon.methods["runtime_account.login_code"]({"kind": "gemini", "code": "4/0ABCDEF-secret-code"})
    blob = json.dumps(records, ensure_ascii=False, default=str)
    assert records and KEY not in blob and "secret-code" not in blob
    # xoá tài khoản → xoá khoá
    await daemon.methods["runtime_account.rm"]({"kind": "gemini", "id": aid})
    assert sec.get(acc_mod.api_key_secret(aid)) is None
    with pytest.raises(HubError):
        await daemon.methods["runtime_account.add_key"]({"kind": "gemini", "label": "x", "api_key": KEY, "project": "123456"})


@pytest.mark.asyncio
async def test_gemini_status_reads_files_without_tokens(tmp_path, ghome):
    from cfharness.runtime.accounts import RuntimeAccounts

    hub_dir = tmp_path / "hub"
    hub = SimpleNamespace(config=SimpleNamespace(get=lambda k, d=None: {"binary": "gemini"} if k == "runtime.gemini" else d),
                          paths=SimpleNamespace(home=hub_dir), secrets=None)
    (ghome / ".gemini" / "oauth_creds.json").write_text(json.dumps({"refresh_token": "TOPSECRET", "access_token": "AT"}))
    (ghome / ".gemini" / "google_accounts.json").write_text(json.dumps({"active": "dev@acme.example", "old": []}))
    st = await RuntimeAccounts(hub)._gemini_status("machine")
    assert st["logged_in"] is True and st["email"] == "dev@acme.example"
    assert "TOPSECRET" not in json.dumps(st)
    st2 = await RuntimeAccounts(hub)._gemini_status("a_00000001")
    assert st2["logged_in"] is False


def test_machine_home_relinks_but_keeps_newer_refresh(tmp_path, ghome):
    src = ghome / ".gemini" / "oauth_creds.json"
    src.write_text("{}")
    home = prepare_machine_home(tmp_path / "hub")
    link = home / ".gemini" / "oauth_creds.json"
    assert link.is_symlink()
    link.unlink()
    link.write_text('{"refreshed": true}')  # Gemini làm mới token bằng rename → symlink thành file
    prepare_machine_home(tmp_path / "hub")
    assert not link.is_symlink() and "refreshed" in link.read_text()


# ------------------------------------------------------------------ hạn mức → khoá tài khoản gemini (không phải Claude)
@pytest.mark.asyncio
async def test_rate_limit_event_and_outcome_on_gemini_account_key(hub_home, tmp_path, monkeypatch, ghome):
    from conftest import fake_cli

    from cfharness.hub import Hub

    monkeypatch.setenv("FAKE_GEMINI_LOG", str(tmp_path / "g.log"))
    h = Hub(hub_home)
    h.config.set("runtime.gemini.enabled", True)
    h.config.set("runtime.gemini.binary", str(fake_cli(tmp_path, FAKE, "gemini")))
    h.start()
    try:
        h.agents.create({"id": "gm", "name": "Gemini worker", "runtime": "gemini"})
        ok = h.runs.submit("gm", "say hi")
        final_ok = await h.runs.wait(ok["id"], 60)
        assert final_ok["outcome"] == "completed", final_ok
        assert final_ok["runtime"] == "gemini" and final_ok["account_key"] == "gemini:machine"
        decided = [e.payload.get("action") for e in h.store.query_events(run_id=ok["id"]) if e.type == "guard.decision"]
        assert decided and set(decided) == {"allow"}
        assert "0.73.0" in str(final_ok["cli_version"])

        run = h.runs.submit("gm", "ratelimit please")
        final = await h.runs.wait(run["id"], 60)
        assert final["outcome"] == "rate_limited", final
        types = [e.type for e in h.store.query_events(run_id=run["id"])]
        assert "ratelimit.update" in types
        await asyncio.sleep(0.2)
        assert h.dispatcher.account_of_run(run["id"]) == "gemini:machine"
        by_acct = h.store.state_get("rate_limit_by_account") or {}
        assert "gemini:machine" in by_acct and by_acct["gemini:machine"]["throttled"] is True
        assert not any(k for k in by_acct if ":" not in k)  # không khoá nào của tài khoản Claude bị chạm
    finally:
        await h.stop() if asyncio.iscoroutinefunction(getattr(h, "stop", None)) else None
        h.store.close()


def test_team_schema_roles_and_owner_switch_refused(hub_home, ghome):
    from cfharness.hub import Hub

    h = Hub(hub_home)
    try:
        h.config.set("runtime.gemini.enabled", True)
        h.agents.create({"id": "gw", "name": "GW", "runtime": "gemini"})
        t = h.teams.create({"id": "t1", "name": "T1"}) if hasattr(h, "teams") else None
        if t is not None:
            with pytest.raises(HubError) as ei:
                h.teams.member_set("t1", "gw", "lead")
            assert "Gemini" in str(ei.value)
            h.teams.member_set("t1", "gw", "worker")
    finally:
        h.store.close()


def test_doctor_checks_only_when_enabled():
    from cfharness.runtime.doctor import runtime_checks

    rt = {k: dict(v) if isinstance(v, dict) else v for k, v in DEFAULTS["runtime"].items()}
    assert not any("Gemini" in c[0] for c in runtime_checks({"runtime": rt}))
    rt["gemini"] = {**rt["gemini"], "enabled": True, "binary": str(FAKE)}
    names = {c[0]: c for c in runtime_checks({"runtime": rt})}
    assert names["Gemini CLI"][1] is True and "0.73.0" in names["Gemini CLI"][2]
    assert "chính sách hệ thống của Gemini" in names
