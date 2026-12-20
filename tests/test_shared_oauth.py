"""OAuth dùng chung qua daemon, proxy thật và nhà cung cấp giả trên loopback, không gọi dịch vụ ngoài."""

import asyncio
import json
import os
import time
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from cfharness.errors import HubError
from cfharness.mcp_client.shared_oauth import SharedOAuth, _key
from m7_fake import rpc
from oauth_fake import FakeOAuth
from test_hub_mcp import d, _run, _mcp, TOOLS


@pytest.fixture
def issuer():
    server = FakeOAuth(iss_param=True).start()
    yield server
    server.stop()


async def begin(d, issuer, **kwargs):
    await rpc(d, "mcp.hub_add", {"name": "docs", "url": issuer.mcp_url, "mode": "oauth", **kwargs})
    login = await rpc(d, "mcp.login_start", {"name": "docs", "account": "shared"})
    async with httpx2.AsyncClient(trust_env=False) as client:
        callback = (await client.get(login["url"])).headers["location"]
    return login["login_id"], callback


async def connect(d, issuer, **kwargs):
    lid, callback = await begin(d, issuer, **kwargs)
    async with httpx2.AsyncClient(trust_env=False) as client:
        assert (await client.get(callback)).status_code == 200
        assert (await client.get(callback)).status_code == 400
    assert (await rpc(d, "mcp.login_status", {"login_id": lid}))["state"] == "done"


async def test_login_probe(d, issuer):
    await connect(d, issuer)
    check = await rpc(d, "mcp.probe", {"name": "docs"})
    assert check["status"] == "connected" and check["tools"] == ["doc_ghi_chu"], check
    oauth = d.hub.shared_oauth
    assert not oauth.proxy.routes
    if os.name == "posix":
        assert (oauth.store.dir / _key("docs")).stat().st_mode & 0o777 == 0o600
    assert SharedOAuth(d.hub).record(oauth.row("docs"))["access_token"] == issuer.issued_access[0]
    assert _key("docs") not in str(d.hub.secrets.list())
    assert (await rpc(d, "mcp.disconnect", {"name": "docs"}))["revoked"]
    assert {issuer.issued_refresh[0], issuer.issued_access[0]} <= set(issuer.revoked)
    assert not oauth.record(oauth.row("docs"))


async def test_paste_and_no_leaks(d, issuer):
    lid, callback = await begin(d, issuer, scope="agents", agents=["w1"])
    code = parse_qs(urlsplit(callback).query)["code"][0]
    with pytest.raises(HubError):
        await rpc(d, "mcp.login_code", {"login_id": lid, "code": callback.replace("state=", "state=no")})
    await rpc(d, "mcp.login_code", {"login_id": lid, "code": callback})
    d.hub.agents.create({"id": "w1", "name": "w1", "model": "haiku", "tool_policy": {"tools": TOOLS}})
    rid, spec, _ = await _run(d)
    entry = _mcp(spec)["docs"]
    assert entry["url"].startswith("http://127.0.0.1:") and issuer.mcp_url != entry["url"]
    audit = str([tuple(r) for r in d.hub.store.conn.execute("SELECT kind, data FROM audit_log")])
    public = json.dumps(await rpc(d, "mcp.hub_list")) + audit + json.dumps(entry)
    for value in (code, issuer.issued_access[0], issuer.issued_refresh[0]):
        assert value not in public
    tier = d.hub.hub_mcp
    assert not tier.for_run({"id": "w2"}, local=False, run_id="no").entries
    assert not tier.for_run({"id": "w1"}, local=True, run_id="no").entries
    async with httpx2.AsyncClient(trust_env=False) as client:
        assert (await client.post(entry["url"])).status_code == 403
        assert (await client.post(entry["url"], headers={**entry["headers"], "Origin": "https://example.org"})).status_code == 403
        await rpc(d, "mcp.hub_update", {"name": "docs", "agents": ["w2"]})
        assert (await client.post(entry["url"], headers=entry["headers"])).status_code == 403
    assert not d.hub.shared_oauth.proxy.routes


async def test_refresh(d, issuer):
    await connect(d, issuer)
    oauth = d.hub.shared_oauth
    rec = oauth.record(oauth.row("docs"))
    rec["expires_at"] = time.time() - 1
    oauth.store.set(_key("docs"), json.dumps(rec))
    assert oauth.view(oauth.row("docs"))["status"] == "expired"
    tokens = await asyncio.gather(*(oauth.bearer("docs", issuer.mcp_url) for _ in range(5)))
    assert len(set(tokens)) == 1 and len(issuer.issued_access) == 2
    issuer.access.clear()
    assert (await rpc(d, "mcp.probe", {"name": "docs"}))["status"] == "connected"
    assert len(issuer.issued_access) == 3
    issuer.access.clear()
    issuer.refresh.clear()
    assert (await rpc(d, "mcp.probe", {"name": "docs"}))["status"] == "needs-auth"


async def test_missing_config_and_static(d, issuer):
    await rpc(d, "mcp.hub_add", {"name": "docs", "url": issuer.mcp_url})
    assert (await rpc(d, "mcp.probe", {"name": "docs"}))["status"] == "needs-auth"
    await rpc(d, "mcp.hub_update", {"name": "docs", "mode": "oauth"})
    assert not d.hub.hub_mcp.for_run({"id": "w1"}, local=False, run_id="no").entries
    for bad in ({"headers": {"Authorization": "Bearer ${TOKEN}"}}, {"url": "http://evil.example/mcp"}, {"transport": "sse"}):
        with pytest.raises(HubError):
            await rpc(d, "mcp.hub_update", {"name": "docs", **bad})


@pytest.mark.parametrize("runtime", ["claude", "codex", "grok", "gemini"])
async def test_runtime_uses_temporary_key(d, issuer, runtime):
    from cfharness.runtime.acp import acp_mcp_servers
    from cfharness.runtime.codex import codex_mcp_config
    from m7_fake import wait_status

    await connect(d, issuer, runtimes=[runtime])
    d.hub.config.set("runtime.gemini.enabled", True)
    d.hub.agents.create({"id": "w1", "name": "w1", "runtime": runtime, "tool_policy": {"tools": TOOLS}})
    rid, spec, _ = await _run(d)
    entry = _mcp(spec)["docs"]
    if runtime == "codex":
        assert codex_mcp_config(spec)["docs"]["http_headers"] == entry["headers"]
    elif runtime != "claude":
        item = next(r for r in acp_mcp_servers(spec) if r["name"] == "docs")
        assert {h["name"]: h["value"] for h in item["headers"]} == entry["headers"]
    assert issuer.issued_access[-1] not in spec.mcp_config_path.read_text()
    async with httpx2.AsyncClient(trust_env=False, headers=entry["headers"]) as client:
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        resp = await client.post(entry["url"], json=msg)
        assert resp.json()["result"]["tools"][0]["name"] == "doc_ghi_chu"
        assert issuer.mcp_auth_seen[-1] == "Bearer " + issuer.issued_access[0]
        await rpc(d, "run.stop", {"id": rid})
        await wait_status(d, rid, ("cancelled",))
        assert (await client.post(entry["url"], json=msg)).status_code == 403


async def test_web_connect_probe_disconnect(hub_home, issuer, monkeypatch):
    from test_web import ISOLATED, _start, _stop
    from cfharness.runtime import FakeRuntime

    monkeypatch.setenv("CFHARNESS_TEST_CLAUDE_HOME", str(hub_home.home / "claude-home"))
    e = await _start(hub_home, FakeRuntime(ISOLATED))
    try:
        await e.login()
        form = {"name": "docs", "transport": "http", "url": issuer.mcp_url, "mode": "oauth", "enabled": "on", "runtimes": "claude", "confirm": "yes"}
        assert (await e.post("/do/hub_mcp_add", form)).status_code == 303
        page = await e.client.get("/mcp")
        assert "Cần đăng nhập" in page.text and "/mcp/login?name=docs&amp;account=shared" in page.text
        page = await e.client.get("/mcp/login?name=docs&account=shared", headers={"HX-Request": "true"})
        assert "Đăng nhập một lần" in page.text and "claude mcp login" not in page.text
        resp = await e.post("/do/hub_mcp_login_start", {"name": "docs", "account": "shared", "next": "/mcp"})
        lid = resp.headers["location"].split("login=", 1)[1].split("#")[0]
        page = await e.client.get(f"/mcp/login/{lid}", headers={"HX-Request": "true"})
        assert "Mở trang đăng nhập · 127.0.0.1" in page.text
        url = e.hub.shared_oauth.status(lid)["url"]
        async with httpx2.AsyncClient(trust_env=False, follow_redirects=True) as client:
            assert (await client.get(url)).status_code == 200
        assert (await e.post("/do/hub_mcp_probe", {"name": "docs"})).status_code == 303
        page = await e.client.get("/mcp")
        assert "Đã kết nối" in page.text and "doc_ghi_chu" in page.text and "Ngắt kết nối" in page.text
        assert issuer.issued_access[0] not in page.text
        assert (await e.post("/do/hub_mcp_disconnect", {"name": "docs", "confirm": "yes"})).status_code == 303
        assert "Cần đăng nhập" in (await e.client.get("/mcp")).text
    finally:
        await _stop(e)


async def test_auth_and_invalidation(d, issuer):
    from cfharness import auth

    for m in ("mcp.disconnect", "mcp.probe"):
        assert m in auth.HUMAN_ONLY and m in auth.all_mutating()
        with pytest.raises(HubError) as error:
            await rpc(d, m, {"name": "docs"}, as_caller=auth.manager_caller("boss", "r_boss"))
        assert error.value.code == -32003
    lid, callback = await begin(d, issuer)
    await rpc(d, "mcp.hub_enable", {"name": "docs", "enabled": False})
    with pytest.raises(HubError):
        await rpc(d, "mcp.login_code", {"login_id": lid, "code": callback})
    assert not issuer.issued_access
    assert (await rpc(d, "mcp.login_status", {"login_id": lid}))["state"] == "cancelled"


def test_upgrade_v46(hub_home, monkeypatch):
    from cfharness import store

    with monkeypatch.context() as m:
        m.setattr(store, "MIGRATIONS", store.MIGRATIONS[:46])
        db = store.Store(hub_home.db)
        for mode in ("run", "accounts"):
            db.conn.execute("INSERT INTO hub_mcp(name,transport,url,mode,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                            (mode, "http", "https://example.org", mode, "A", "B"))
        before = list(db.conn.execute("SELECT * FROM hub_mcp ORDER BY id"))
        db.close()
    db = store.Store(hub_home.db)
    assert list(db.conn.execute("SELECT * FROM hub_mcp ORDER BY id")) == before
    db.close()


def test_cli():
    from cfharness.cli import build_parser

    parser = build_parser()
    assert parser.parse_args(["mcp", "add", "docs", "--url", "https://example.org", "--mode", "oauth"]).mode == "oauth"
    for name in ("probe", "disconnect"):
        assert parser.parse_args(["mcp", name, "docs"]).mcp_action == name


async def test_stream_and_url_change(d, issuer):
    await connect(d, issuer)
    oauth = d.hub.shared_oauth
    entry = oauth.proxy.register("r1", oauth.row("docs"))
    issuer.sse_mode = True
    async with httpx2.AsyncClient(headers=entry["headers"], trust_env=False) as client:
        async with client.stream("POST", entry["url"], json={"jsonrpc": "2.0", "method": "tools/list", "id": 1}) as r:
            chunks = r.aiter_bytes()
            try:
                assert b"progress" in await asyncio.wait_for(anext(chunks), timeout=3)
            finally:
                issuer.release.set()
            assert b"doc_ghi_chu" in await anext(chunks)
        await rpc(d, "mcp.hub_update", {"name": "docs", "url": "https://other.example.org/mcp"})
        assert not oauth.store.exists(_key("docs"))
        assert (await client.get(entry["url"])).status_code == 403


async def test_bad_issuer_and_missing_dcr(d, issuer):
    lid, callback = await begin(d, issuer)
    with pytest.raises(HubError):
        await rpc(d, "mcp.login_code", {"login_id": lid, "code": callback.replace("iss=", "iss=invalid")})
    assert issuer.token_calls == []
    issuer.dcr = False
    with pytest.raises(HubError, match="DCR"):
        await rpc(d, "mcp.login_start", {"name": "docs"})


async def test_server_down_message(d, issuer):
    """Server MCP sập (5xx) hoặc không kết nối được → báo đúng là server lỗi, không đổ cho cấu hình OAuth."""
    from oauth_fake import free_port
    from starlette.responses import Response
    from starlette.routing import Route

    async def down(request):
        return Response("error code: 502", status_code=502)

    issuer.app.router.routes[0] = Route("/mcp", down, methods=["POST", "GET", "DELETE"])
    await rpc(d, "mcp.hub_add", {"name": "docs", "url": issuer.mcp_url, "mode": "oauth"})
    with pytest.raises(HubError, match="HTTP 502"):
        await rpc(d, "mcp.login_start", {"name": "docs", "account": "shared"})
    await rpc(d, "mcp.hub_add", {"name": "gone", "url": f"http://127.0.0.1:{free_port()}/mcp", "mode": "oauth"})
    with pytest.raises(HubError, match="Không kết nối được"):
        await rpc(d, "mcp.login_start", {"name": "gone", "account": "shared"})


async def test_public_callback(hub_home, issuer, monkeypatch):
    """Vào web qua link public: nhà cung cấp quay về https://<public_origin>/mcp/oauth/callback (127.0.0.1 là máy của người dùng)."""
    from test_web import ISOLATED, _start, _stop
    from cfharness.runtime import FakeRuntime

    monkeypatch.setenv("CFHARNESS_TEST_CLAUDE_HOME", str(hub_home.home / "claude-home"))
    e = await _start(hub_home, FakeRuntime(ISOLATED))
    try:
        await _public_callback(e.d, issuer)
    finally:
        await _stop(e)


async def _public_callback(d, issuer):
    import httpx2 as httpx

    from cfharness.web.app import create_app
    from cfharness.web.mcp_pages import _login_start
    from cfharness.web.security import WebAuth

    origin = "https://an.example.com"
    await rpc(d, "mcp.hub_add", {"name": "docs", "url": issuer.mcp_url, "mode": "oauth"})
    with pytest.raises(HubError, match="web.public_origin"):
        await rpc(d, "mcp.login_start", {"name": "docs", "account": "shared", "public": True})
    d.hub.config.set("web.public_origin", origin)
    login = await rpc(d, "mcp.login_start", {"name": "docs", "account": "shared", "public": True})
    assert parse_qs(urlsplit(login["url"]).query)["redirect_uri"] == [origin + "/mcp/oauth/callback"]
    async with httpx2.AsyncClient(trust_env=False) as client:
        callback = (await client.get(login["url"])).headers["location"]
    assert callback.startswith(origin + "/mcp/oauth/callback?")
    # proxy 127.0.0.1 không nhận state của lượt public
    async with httpx2.AsyncClient(trust_env=False) as client:
        local = d.hub.shared_oauth.proxy.base + "/callback?" + urlsplit(callback).query
        assert (await client.get(local)).status_code == 400
    app = create_app(d.paths, auth=WebAuth(), port=8765, public_origin=origin)
    path = "/mcp/oauth/callback?" + urlsplit(callback).query
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cfharness.localhost:8765") as c:
        assert (await c.get(path)).status_code == 404  # chỉ host public
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as c:
        r = await c.get(path)  # không cookie phiên: cookie Strict không theo chuyển hướng khác site
        assert r.status_code == 200 and "Đã kết nối" in r.text and "code=" not in r.text
        assert r.headers["referrer-policy"] == "no-referrer"
        assert (await c.get(path)).status_code == 400  # state dùng một lần
        assert (await c.get("/mcp/oauth/callback?x=1")).status_code == 400
    assert (await rpc(d, "mcp.login_status", {"login_id": login["login_id"]}))["state"] == "done"
    assert (await rpc(d, "mcp.probe", {"name": "docs"}))["status"] == "connected"
    code = parse_qs(urlsplit(callback).query)["code"][0]
    assert code not in str([tuple(r) for r in d.hub.store.conn.execute("SELECT data FROM audit_log")])

    # web: bấm Kết nối qua host public → gửi public=True; trên chính máy → không
    seen = []

    async def fake_rpc(request, method, params, audit=False):
        seen.append(params)

    class Req:
        def __init__(self, host):
            self.headers = {"host": host}

    import cfharness.web.mcp_pages as pages

    class St:
        is_public = staticmethod(lambda h: h == "an.example.com")

    orig_rpc, orig_ws = pages.rpc, pages.ws
    pages.rpc, pages.ws = fake_rpc, lambda r: St
    try:
        await _login_start(Req("an.example.com"), {"name": "docs"})
        await _login_start(Req("cfharness.localhost:8765"), {"name": "docs"})
    finally:
        pages.rpc, pages.ws = orig_rpc, orig_ws
    assert seen == [{"name": "docs", "public": True}, {"name": "docs"}]


def test_runtime_skips_external_proxy(monkeypatch):
    from types import SimpleNamespace
    from cfharness.runtime import CodexRuntime
    from cfharness.redact import redact_str

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("NO_PROXY", "intranet.example")
    env = CodexRuntime()._env(SimpleNamespace(env_extra={}, path_extra=[]))
    assert "intranet.example" in env["NO_PROXY"]
    assert all("127.0.0.1" in env[k] for k in ("NO_PROXY", "no_proxy"))
    assert redact_str("cfh_mcp_" + "k" * 43) == "***"
