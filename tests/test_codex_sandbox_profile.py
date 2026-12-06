"""Lớp sandbox thứ hai cho run Codex (plan-runtime-codex-grok-connectors-audit PR-1, P0 ca 4).

Đo thật codex-cli 0.173 macOS: sandbox `workspace-write` đọc được secret/token socket của hub; profile quyền
(`config.default_permissions` + `config.permissions.<tên>.filesystem`, `deny`) chặn đọc ngay trong `codex app-server` — chỉ khi
`thread/start` KHÔNG kèm `sandbox` (ghi đè profile). Glob không có tác dụng trong profile → tự liệt kê.
Codex giả: tests/fake_codex_appserver.py. Không gọi model.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cfharness.oscompat import IS_WINDOWS
from cfharness.runtime import CodexRuntime, RunSpec
from cfharness.runtime.codex import PROFILE, permission_profile

pytestmark = pytest.mark.skipif(IS_WINDOWS, reason="profile chỉ bật ngoài Windows (MXC chưa đo)")
HERE = Path(__file__).parent
FAKE_CODEX = HERE / "fake_codex_appserver.py"


def _spec(tmp: Path, sandbox: dict | None, **kw) -> RunSpec:
    rt = tmp / "rt"
    rt.mkdir(parents=True, exist_ok=True)
    settings = rt / "settings.json"
    settings.write_text(json.dumps({"sandbox": sandbox} if sandbox is not None else {}), encoding="utf-8")
    return RunSpec(run_id="r1", agent_id="a", prompt="x", cwd=tmp / "ws", session_id="s1", raw_log_path=tmp / "r1.jsonl",
                   stderr_log_path=tmp / "r1.err", settings_path=settings, **kw)


def _sb(tmp: Path) -> dict:
    (tmp / "hub" / "agents" / "x" / "runtime").mkdir(parents=True)
    return {"enabled": True, "filesystem": {
        "denyRead": [str(tmp / "hub" / "secrets"), str(tmp / "hub" / "hub.sock.auth"), str(tmp / "hub" / "agents" / "*" / "runtime")],
        "denyWrite": [str(tmp / "hub" / "policy"), str(tmp / "hub" / "secrets")],
        "allowWrite": [str(tmp / "extra")]}}


def test_profile_from_hub_sandbox(tmp_path):
    prof = permission_profile(_spec(tmp_path, _sb(tmp_path), add_dirs=[tmp_path / "add"]), "workspace-write")
    fs = prof[PROFILE]["filesystem"]
    assert fs[":root"] == "read" and fs[":project_roots"] == "write"
    assert fs[str(tmp_path / "hub" / "secrets")] == "deny"  # denyRead thắng denyWrite
    assert fs[str(tmp_path / "hub" / "hub.sock.auth")] == "deny"
    assert fs[str(tmp_path / "hub" / "agents" / "x" / "runtime")] == "deny"  # glob đã tự liệt kê
    assert not any("*" in k for k in fs)
    assert fs[str(tmp_path / "hub" / "policy")] == "read"
    assert fs[str(tmp_path / "extra")] == "write" and fs[str(tmp_path / "add")] == "write"


def test_profile_read_only_has_no_write_roots(tmp_path):
    fs = permission_profile(_spec(tmp_path, _sb(tmp_path), add_dirs=[tmp_path / "add"]), "read-only")[PROFILE]["filesystem"]
    assert ":project_roots" not in fs and str(tmp_path / "add") not in fs and str(tmp_path / "extra") not in fs


def test_no_hub_sandbox_keeps_old_behavior(tmp_path):
    assert permission_profile(_spec(tmp_path, None), "workspace-write") is None
    assert permission_profile(_spec(tmp_path, {"enabled": False}), "workspace-write") is None


def test_thread_params_profile_drops_sandbox_param(tmp_path):
    rt = CodexRuntime({})
    p = rt._thread_params(_spec(tmp_path, _sb(tmp_path)))
    assert "sandbox" not in p  # `sandbox` ghi đè profile (đo thật) → không bao giờ gửi kèm
    assert p["config"]["default_permissions"] == PROFILE and p["config"]["permissions"][PROFILE]["filesystem"][":root"] == "read"
    old = rt._thread_params(_spec(tmp_path / "o", None))
    assert old["sandbox"] == "workspace-write" and "default_permissions" not in old["config"]
    off = CodexRuntime({"permission_profile": False})._thread_params(_spec(tmp_path / "f", _sb(tmp_path / "f")))
    assert off["sandbox"] == "workspace-write"


@pytest.mark.asyncio
async def test_hub_codex_run_sends_profile_with_hub_deny_list(hub_home, tmp_path, monkeypatch):
    """Run thật qua RunManager (guard + sandbox của hub bật): thread/start mang profile chặn secrets/token của CHÍNH hub này."""
    from conftest import fake_cli

    from cfharness.hub import Hub

    log = tmp_path / "codex.log"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    h = Hub(hub_home)
    h.config.set("runtime.codex.binary", str(fake_cli(tmp_path, FAKE_CODEX, "codex")))
    h.config.set("guard.sandbox.enabled", True)
    h.start()
    try:
        h.agents.create({"id": "gpt", "name": "GPT", "runtime": "codex"})
        run = h.runs.submit("gpt", "say hi")
        final = await h.runs.wait(run["id"], 60)
        assert final["outcome"] == "completed", final
        start = next(json.loads(x)["params"] for x in log.read_text().splitlines()
                     if '"thread/start"' in x and json.loads(x).get("method") == "thread/start")
        assert "sandbox" not in start
        fs = start["config"]["permissions"][PROFILE]["filesystem"]
        home = Path(h.paths.home)
        assert fs.get(str(home / "secrets")) == "deny" or fs.get(str(Path(home).resolve() / "secrets")) == "deny"
        assert any(k.endswith(".auth") and v == "deny" for k, v in fs.items())
        assert not final.get("isolation_violations")  # mọi lệnh của codex giả đều hỏi hub
    finally:
        h.store.close()


@pytest.mark.asyncio
async def test_unapproved_exec_is_flagged(hub_home, tmp_path, monkeypatch):
    from conftest import fake_cli

    from cfharness.hub import Hub

    monkeypatch.setenv("FAKE_CODEX_LOG", str(tmp_path / "codex.log"))
    h = Hub(hub_home)
    h.config.set("runtime.codex.binary", str(fake_cli(tmp_path, FAKE_CODEX, "codex")))
    h.start()
    try:
        h.agents.create({"id": "gpt", "name": "GPT", "runtime": "codex"})
        run = h.runs.submit("gpt", "unasked please")
        final = await h.runs.wait(run["id"], 60)
        types = [e.type for e in h.store.query_events(run_id=run["id"])]
        assert "isolation.violation" in types
        viol = final["isolation_violations"]
        viol = json.loads(viol) if isinstance(viol, str) else viol
        assert any(v.get("kind") == "unapproved_exec" for v in viol), viol
    finally:
        h.store.close()
