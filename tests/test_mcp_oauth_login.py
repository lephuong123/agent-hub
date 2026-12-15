"""Đăng nhập OAuth MCP tầng hub theo tài khoản — popup ở ma trận server × tài khoản (mcp_client/hub_login.py, plan §C.2).

Không gọi claude thật: `tests/fake_claude_mcp_login.py` chạy trong PTY THẬT của accounts/login.py (trạng thái theo CLAUDE_CONFIG_DIR).
Kiểm: start → link; URL chuyển hướng → nền → done → ma trận "đã đăng nhập"; claude tự xong qua callback localhost; URL sai → failed không
nhắc lại URL; huỷ / hết hạn giết tiến trình; lượt thứ hai cùng ô → Conflict; chỉ ô `present` của server mode=accounts http; env đúng tài
khoản (CLAUDE_CONFIG_DIR, không token/biến phiên Claude Code); agent/điều phối viên bị từ chối; audit không có code/link; web: CSRF bắt
buộc, popup có link (chỉ host làm chữ, rel=noopener noreferrer), không có code trong HTML, poll đổi trạng thái → HX-Retarget; CLI.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from cfharness import auth
from cfharness.accounts import claude_config
from cfharness.errors import HubError
from cfharness.mcp_client.hub_login import STATE_KEY, login_args
from cfharness.mcp_client.hub_rpc import HUMAN_ONLY_LOGIN, MUTATING_LOGIN
from m7_fake import MgrScript, close, make_daemon, rpc

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="claude giả là script shebang + PTY POSIX")

FAKE = str(Path(__file__).with_name("fake_claude_mcp_login.py"))
TOK_A = "sk-ant-oat01-" + "Aa1_" * 20
GOOD = "http://localhost:51814/callback?code=CODE-SECRET-123&state=FAKESTATE"
BAD = "http://localhost:51814/callback?code=BADCODE-SECRET-999&state=WRONG"
SECRETS = ("CODE-SECRET-123", "BADCODE-SECRET-999")
NOTION = {"name": "notion", "transport": "http", "url": "https://mcp.notion.com/mcp", "mode": "accounts"}


def _cj(d: Path, servers: dict) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / ".claude.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def _home() -> Path:
    return Path(os.environ["CFHARNESS_TEST_CLAUDE_HOME"])


@pytest.fixture
async def d(hub_home, tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("FAKE_MCP_LOGIN_MODE", raising=False)
    (tmp_path / "claude-default").mkdir()
    monkeypatch.setenv("CFHARNESS_TEST_CLAUDE_HOME", str(tmp_path / "claude-default"))
    monkeypatch.setenv("FAKE_MCP_LOG", str(tmp_path / "mcp.log"))
    # env daemon "bẩn" như khi chạy trong phiên Claude Code / có token — phải bị gỡ khỏi `claude mcp login`
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-DAEMONENV" + "x" * 40)
    dm = await make_daemon(hub_home, MgrScript())
    dm.hub.config.set("runtime.claude.binary", FAKE)
    _cj(_home(), {"notion": {"type": "http", "url": "https://mcp.notion.com/mcp"}})
    await rpc(dm, "mcp.hub_add", dict(NOTION))
    yield dm
    await dm.hub.hub_mcp_logins.close_all()
    await close(dm)


def _log(tmp_path: Path) -> list[dict]:
    p = tmp_path / "mcp.log"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


async def _wait_state(d, lid: str, states=("done", "failed", "cancelled", "expired"), timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        st = await rpc(d, "mcp.login_status", {"login_id": lid})
        if st["state"] in states or time.monotonic() > deadline:
            return st
        await asyncio.sleep(0.1)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # zombie chưa được thu = đã chết
        r = os.waitpid(pid, os.WNOHANG)
        return r == (0, 0)
    except ChildProcessError:
        return True


def _no_secret(*objs) -> None:
    s = json.dumps(objs, ensure_ascii=False, default=str)
    for sec in SECRETS:
        assert sec not in s, sec


def test_command_constant_and_auth_tables():
    assert login_args("notion") == ("mcp", "login", "notion", "--no-browser")
    for m in HUMAN_ONLY_LOGIN:
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED, m
    for m in MUTATING_LOGIN:
        assert m in auth.all_mutating(), m
    assert "mcp.login_status" not in auth.all_mutating()  # popup poll 3 s — không audit mỗi lần
    from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI
    from cfharness.studio.caps import METHOD_CAPS

    assert "login" in HUB_HUMAN_ONLY_CLI["mcp"]
    assert all(m in METHOD_CAPS for m in HUMAN_ONLY_LOGIN)


# ---------------------------------------------------------------- luồng chính
async def test_start_code_success_updates_matrix(d, tmp_path):
    mx = (await rpc(d, "mcp.hub_list", {}))["matrix"]
    assert mx["servers"][0]["accounts"] == {"default": "present"}
    r = await rpc(d, "mcp.login_start", {"name": "notion", "account": "default"})
    assert r["state"] == "pending" and r["url"].startswith("https://auth.example/v1/authorize?") and r["login_id"].startswith("ml_")
    lst = await rpc(d, "mcp.hub_list", {})
    assert lst["logins"] == [{"login_id": r["login_id"], "name": "notion", "account": "default", "state": "pending"}]  # không có link
    with pytest.raises(HubError) as ei:  # lượt thứ hai cùng ô
        await rpc(d, "mcp.login_start", {"name": "notion", "account": "default"})
    assert ei.value.code == -32004 or "đang có lượt" in ei.value.message
    v = await rpc(d, "mcp.login_code", {"login_id": r["login_id"], "code": GOOD})
    assert v["state"] in ("verifying", "done") and "url" not in v
    st = await _wait_state(d, r["login_id"])
    assert st["state"] == "done" and st["confirmed"] is True and "url" not in st
    assert json.loads((_home() / ".fake_mcp_auth.json").read_text()) == {"notion": True}
    mx = (await rpc(d, "mcp.hub_list", {}))["matrix"]
    assert mx["servers"][0]["accounts"] == {"default": "logged_in"}
    assert "default" in d.hub.store.state_get(STATE_KEY)["notion"]
    calls = _log(tmp_path)
    assert calls[-1]["argv"] == ["mcp", "login", "notion", "--no-browser"]
    assert calls[-1]["config_dir"] == str(_home()) and not calls[-1]["oauth_token"] and not calls[-1]["claudecode"]
    # audit: start/code ghi, status không; không code, không link
    rows = [dict(x) for x in d.hub.store.conn.execute("SELECT kind, outcome, data FROM audit_log WHERE kind LIKE 'mcp.login_%'")]
    assert [x["kind"] for x in rows] == ["mcp.login_start", "mcp.login_start", "mcp.login_code"]
    blob = json.dumps(rows, ensure_ascii=False)
    _no_secret(rows)
    assert "auth.example" not in blob and "FAKESTATE" not in blob
    # xoá server khỏi tầng hub → bỏ dấu đăng nhập
    await rpc(d, "mcp.hub_rm", {"name": "notion"})
    assert "notion" not in (d.hub.store.state_get(STATE_KEY) or {})


async def test_token_account_uses_its_config_dir(d, tmp_path):
    a = d.hub.accounts.add_token("A", TOK_A)["id"]
    adir = claude_config.ensure(d.hub.paths.home, a)
    _cj(adir, {"notion": {"type": "http", "url": "https://mcp.notion.com/mcp"}})
    r = await rpc(d, "mcp.login_start", {"name": "notion", "account": a})
    await rpc(d, "mcp.login_code", {"login_id": r["login_id"], "code": GOOD})
    assert (await _wait_state(d, r["login_id"]))["state"] == "done"
    assert _log(tmp_path)[-1]["config_dir"] == str(adir)
    assert json.loads((adir / ".fake_mcp_auth.json").read_text()) == {"notion": True}
    assert not (_home() / ".fake_mcp_auth.json").exists()  # tài khoản khác không đổi
    mx = (await rpc(d, "mcp.hub_list", {}))["matrix"]
    assert mx["servers"][0]["accounts"] == {"default": "present", a: "logged_in"}


async def test_bad_redirect_fails_without_echo(d):
    r = await rpc(d, "mcp.login_start", {"name": "notion", "account": "default"})
    await rpc(d, "mcp.login_code", {"login_id": r["login_id"], "code": BAD})
    st = await _wait_state(d, r["login_id"])
    assert st["state"] == "failed" and "không khớp" in st["error"]
    _no_secret(st)
    assert (await rpc(d, "mcp.hub_list", {}))["matrix"]["servers"][0]["accounts"] == {"default": "present"}
    # ô đã trống → mở lượt mới được
    r2 = await rpc(d, "mcp.login_start", {"name": "notion", "account": "default"})
    await rpc(d, "mcp.login_cancel", {"login_id": r2["login_id"]})


async def test_claude_completes_via_local_callback(d, monkeypatch):
    monkeypatch.setenv("FAKE_MCP_LOGIN_MODE", "self")
    r = await rpc(d, "mcp.login_start", {"name": "notion", "account": "default"})
    st = await _wait_state(d, r["login_id"])
    assert st["state"] == "done"
    assert (await rpc(d, "mcp.hub_list", {}))["matrix"]["servers"][0]["accounts"] == {"default": "logged_in"}


async def test_cancel_and_expiry_kill_process(d, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MCP_LOGIN_MODE", "hang")
    r = await rpc(d, "mcp.login_start", {"name": "notion", "account": "default"})
    pid = _log(tmp_path)[-1]["pid"]
    assert _alive(pid)
    c = await rpc(d, "mcp.login_cancel", {"login_id": r["login_id"]})
    assert c["state"] == "cancelled"
    for _ in range(50):
        if not _alive(pid):
            break
        await asyncio.sleep(0.1)
    assert not _alive(pid)
    with pytest.raises(HubError):
        await rpc(d, "mcp.login_code", {"login_id": r["login_id"], "code": GOOD})
    # hết hạn
    d.hub.hub_mcp_logins.ttl_s = 0.5
    r = await rpc(d, "mcp.login_start", {"name": "notion", "account": "default"})
    pid = _log(tmp_path)[-1]["pid"]
    st = await _wait_state(d, r["login_id"], timeout=10)
    assert st["state"] == "expired"
    for _ in range(50):
        if not _alive(pid):
            break
        await asyncio.sleep(0.1)
    assert not _alive(pid)


async def test_only_present_accounts_mode_http_cells(d):
    await rpc(d, "mcp.hub_add", {"name": "plain", "command": "sh"})
    with pytest.raises(HubError, match="mode=accounts"):
        await rpc(d, "mcp.login_start", {"name": "plain", "account": "default"})
    await rpc(d, "mcp.hub_add", {"name": "jira", "transport": "http", "url": "https://mcp.jira.example/mcp", "mode": "accounts"})
    with pytest.raises(HubError, match="Phát tán"):  # chưa có trong cấu hình claude của tài khoản
        await rpc(d, "mcp.login_start", {"name": "jira", "account": "default"})
    with pytest.raises(HubError):
        await rpc(d, "mcp.login_start", {"name": "notion", "account": "a_nope0000"})
    await rpc(d, "mcp.hub_enable", {"name": "notion", "enabled": False})
    with pytest.raises(HubError, match="đang tắt"):
        await rpc(d, "mcp.login_start", {"name": "notion", "account": "default"})


async def test_agent_and_manager_forbidden(d):
    agent = auth.Caller(via="socket", run_id="r_w", agent_id="w1", evidence=["env_run_id"])
    mgr = auth.manager_caller("boss", "r_boss")
    for caller in (agent, mgr):
        for m, p in (("mcp.login_start", {"name": "notion", "account": "default"}), ("mcp.login_code", {"login_id": "ml_000000000000", "code": GOOD}),
                     ("mcp.login_status", {"login_id": "ml_000000000000"}), ("mcp.login_cancel", {"login_id": "ml_000000000000"})):
            with pytest.raises(HubError) as ei:
                await rpc(d, m, p, as_caller=caller)
            assert ei.value.code == -32003, (m, ei.value.message)
    assert d.hub.hub_mcp_logins.list_open() == []
    rows = [dict(x) for x in d.hub.store.conn.execute("SELECT data FROM audit_log")]
    _no_secret(rows)


# ---------------------------------------------------------------- web
async def test_web_popup_csrf_and_no_code_in_html(hub_home, tmp_path, monkeypatch):
    from test_web import ISOLATED, _start, _stop
    from cfharness.runtime import FakeRuntime

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (tmp_path / "claude-default").mkdir()
    monkeypatch.setenv("CFHARNESS_TEST_CLAUDE_HOME", str(tmp_path / "claude-default"))
    _cj(_home(), {"notion": {"type": "http", "url": "https://mcp.notion.com/mcp"}})
    e = await _start(hub_home, FakeRuntime(ISOLATED))
    try:
        e.hub.config.set("runtime.claude.binary", FAKE)
        e.hub.hub_mcp.add(dict(NOTION))
        await e.login()
        r = await e.client.get("/mcp")
        assert r.status_code == 200 and "/mcp/login?name=notion&amp;account=default" in r.text and "data-modal" in r.text
        r = await e.client.get("/mcp/login?name=notion&account=default", headers={"HX-Request": "true"})
        assert r.status_code == 200 and "/do/hub_mcp_login_start" in r.text and "<html" not in r.text
        # thiếu CSRF / khoá phiên → từ chối, không mở lượt
        r = await e.client.post("/do/hub_mcp_login_start", data={"name": "notion", "account": "default"})
        assert r.status_code in (400, 403) and e.hub.hub_mcp_logins.list_open() == []
        r = await e.post("/do/hub_mcp_login_start", {"name": "notion", "account": "default", "next": "/mcp"})
        assert r.status_code == 303 and "/mcp?login=ml_" in r.headers["location"]
        lid = r.headers["location"].split("login=", 1)[1].split("#", 1)[0]
        r = await e.client.get(r.headers["location"])
        assert f'data-modal-autoopen="/mcp/login/{lid}"' in r.text and "Đang đăng nhập" in r.text
        r = await e.client.get(f"/mcp/login/{lid}", headers={"HX-Request": "true"})
        assert r.status_code == 200 and 'rel="noopener noreferrer"' in r.text and "Mở trang đăng nhập · auth.example" in r.text
        assert 'name="code" type="password"' in r.text and "hx-trigger=\"every 3s\"" in r.text
        assert ">https://auth.example" not in r.text  # link chỉ là chữ cố định + host
        # poll khi chưa đổi → chỉ ô nhỏ, không retarget
        r = await e.client.get(f"/mcp/login/{lid}?poll=1&s=pending", headers={"HX-Request": "true"})
        assert "HX-Retarget" not in r.headers and "/do/hub_mcp_login_code" not in r.text
        r = await e.client.post("/do/hub_mcp_login_code", data={"login_id": lid, "code": GOOD})  # thiếu CSRF
        assert r.status_code in (400, 403)
        r = await e.post("/do/hub_mcp_login_code", {"login_id": lid, "code": GOOD, "next": "/mcp"})
        assert r.status_code == 303
        _no_secret(r.headers.get("location"), r.text)
        for _ in range(100):
            if e.hub.hub_mcp_logins.status(lid)["state"] not in ("pending", "verifying"):
                break
            await asyncio.sleep(0.1)
        r = await e.client.get(f"/mcp/login/{lid}?poll=1&s=verifying", headers={"HX-Request": "true"})
        assert r.headers.get("HX-Retarget") == "#modal-body" and 'data-modal-done="/mcp#mcp-hub"' in r.text
        _no_secret(r.text)
        r = await e.client.get("/mcp")
        assert "đã đăng nhập" in r.text
        _no_secret(r.text)
        aud = [dict(x) for x in e.hub.store.conn.execute("SELECT kind, channel, data FROM audit_log WHERE kind LIKE 'mcp.login_%'")]
        assert {x["kind"] for x in aud} == {"mcp.login_start", "mcp.login_code"} and all(x["channel"] == "web" for x in aud)
        _no_secret(aud)
    finally:
        await e.hub.hub_mcp_logins.close_all()
        await _stop(e)


def test_cli_parser():
    from cfharness.cli import build_parser

    a = build_parser().parse_args(["mcp", "login", "notion", "--account", "a_12345678"])
    assert a.mcp_action == "login" and a.name == "notion" and a.account == "a_12345678"
    assert build_parser().parse_args(["mcp", "login", "notion"]).account == "default"
