"""PR3 plan-studio-id-routing: router Studio (`realm/router.py`) + `router.db` + cấu hình `studio_suffix`/`router_port` + ingress/plist.

Router chạy THẬT (uvicorn trên 127.0.0.1, cổng tạm) trước upstream GIẢ (Starlette, cũng loopback) — kiểm stream thật (SSE không buffer,
upload stream, ngắt kết nối lan sang upstream). Không mạng ngoài, không claude, không launchctl; đường dẫn hệ trỏ thư mục tạm."""

from __future__ import annotations

import asyncio
import json
import plistlib
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from cfharness.realm import config as RC
from cfharness.realm import install
from cfharness.realm import router as R
from cfharness.realm.paths import RealmPaths
from cfharness.realm.router_db import WRITE_EVERY_S, RouterHints, read_hints

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx  # type: ignore[no-redef]

TUN = "11111111-1111-4111-8111-111111111111"
CFG_YAML = (f"id: tt\nzone: example.com\ndisplay_name: Hệ Thử\ntunnel_id: {TUN}\nport_range: [1025, 65535]\nportal_port: 1024\n"
            "service_uid: 413\n")
SID = "st_abcdefghij"
SID2 = "st_bbbbbbbbbb"
HOST = "st-abcdefghij.example.com"
HOST2 = "st-bbbbbbbbbb.example.com"


# ============================================================================ hạ tầng test: server thật trên loopback
class Server:
    def __init__(self, app) -> None:
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "Server":
        self.thread.start()
        t = time.time()
        while not self.server.started:
            assert time.time() - t < 10, "server không lên"
            time.sleep(0.01)
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        return self

    def __exit__(self, *a) -> None:
        self.server.should_exit = True
        self.thread.join(10)


class Upstream:
    """Hub giả. Ghi lại header/thân nhận được; điều khiển SSE/upload bằng threading.Event."""

    def __init__(self) -> None:
        self.seen: list[dict] = []
        self.sse_release = threading.Event()
        self.sse_closed = threading.Event()
        self.first_chunk = threading.Event()
        self.upload_total = 0

        async def echo(request: Request) -> Response:
            body = await request.body()
            self.seen.append({"headers": [(k, v) for k, v in request.headers.items()], "path": request.url.path,
                              "query": request.url.query, "len": len(body), "method": request.method})
            return JSONResponse({"ok": True, "len": len(body)})

        async def cookies(request: Request) -> Response:
            r = PlainTextResponse("ok")
            r.raw_headers.extend([
                (b"set-cookie", b"__Host-ahub_web_abc123=s1; Path=/; Secure; HttpOnly; SameSite=Strict"),
                (b"set-cookie", b"evil=1; Domain=example.com; Path=/"),
                (b"set-cookie", b"evil2=1; path=/; DOMAIN=.example.com"),
                (b"service-worker-allowed", b"/"),
                (b"x-frame-options", b"ALLOWALL"),
                (b"strict-transport-security", b"max-age=0"),
                (b"server", b"evil-server"),
            ])
            return r

        async def sse(request: Request) -> Response:
            async def gen():
                try:
                    yield b"data: one\n\n"
                    for _ in range(400):  # chờ test cho phép (≤ 20 s)
                        if self.sse_release.is_set():
                            break
                        await asyncio.sleep(0.05)
                    yield b"data: two\n\n"
                    for _ in range(400):
                        await asyncio.sleep(0.05)
                        yield b": ping\n\n"
                finally:
                    self.sse_closed.set()

            self.seen.append({"headers": [(k, v) for k, v in request.headers.items()], "path": "/sse"})
            return StreamingResponse(gen(), media_type="text/event-stream")

        async def upload(request: Request) -> Response:
            n = 0
            async for chunk in request.stream():
                if chunk:
                    n += len(chunk)
                    self.first_chunk.set()
            self.upload_total = n
            return JSONResponse({"n": n})

        async def slow(request: Request) -> Response:
            await asyncio.sleep(1.5)
            return PlainTextResponse("late")

        async def gz(request: Request) -> Response:
            import gzip

            data = gzip.compress(b"hello " * 50)
            return Response(data, headers={"content-encoding": "gzip", "content-type": "text/plain"})

        self.app = Starlette(routes=[Route("/echo", echo, methods=["GET", "POST", "HEAD"]), Route("/cookies", cookies),
                                     Route("/sse", sse), Route("/upload", upload, methods=["POST"]), Route("/slow", slow),
                                     Route("/gz", gz)])


@pytest.fixture
def realm_cfg(tmp_path, monkeypatch):
    root = tmp_path / "realm"
    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(root))
    (root / "etc" / "realms").mkdir(parents=True)
    (root / "etc" / "realms" / "tt.yml").write_text(CFG_YAML, encoding="utf-8")
    return RC.load("tt")


class Env:
    def __init__(self, cfg, tmp_path, **kw) -> None:
        self.up = Upstream()
        self.up_srv = Server(self.up.app).__enter__()
        self.studios: dict[str, tuple[str, int | None]] = {SID: ("ready", self.up_srv.port), SID2: ("ready", self.up_srv.port)}
        self.lookups: list[str] = []
        self.hints = RouterHints(tmp_path / "router.db")

        def lookup(sid):
            self.lookups.append(sid)
            return self.studios.get(sid)

        self.router = R.Router(cfg, lookup, hints=self.hints, **kw)
        self.r_srv = Server(self.router).__enter__()
        self.base = f"http://127.0.0.1:{self.r_srv.port}"
        self.c = httpx.Client(base_url=self.base, timeout=20, trust_env=False)

    def get(self, path, host=HOST, **kw):
        return self.c.get(path, headers={"host": host, **kw.pop("headers", {})}, **kw)

    def close(self) -> None:
        self.c.close()
        self.r_srv.__exit__()
        self.up_srv.__exit__()
        self.hints.close()


@pytest.fixture
def env(realm_cfg, tmp_path):
    e = Env(realm_cfg, tmp_path)
    yield e
    e.close()


def _hdrs(r):
    return {k: v for k, v in r.headers.items() if k != "date"}


# ============================================================================ hàm thuần
def test_studio_of_host_exact():
    sfx = "example.com"
    assert R.studio_of_host(HOST, sfx) == SID
    for bad in ("ST-abcdefghij.example.com", "st-ABCDEFGHIJ.example.com", HOST + ":443", "st-x.example.com", "st-abcdefghi.example.com",
                "st-abcdefghij1.example.com", "st-abcdefghi8.example.com", "a.st-abcdefghij.example.com", "st_abcdefghij.example.com",
                "st-abcdefghij%2eexample.com", "st-abcdefghij.example.com.", "st-abcdefghij.example.org", "hub.example.com", "example.com",
                "st-abcdefghij.evil-example.com", "", None):
        assert R.studio_of_host(bad, sfx) is None, bad


@pytest.mark.parametrize("p,ok", [(b"/", True), (b"/manager?x=1", True), (b"/static/a..b.js", True), (b"/sse/manager/v2", True),
                                  (b"//evil", False), (b"/a/../b", False), (b"/a/%2e%2e/b", False), (b"/a/%2E%2e", False),
                                  (b"/./x", False), (b"/a\\b", False), (b"/a%00b", False), (b"/a b", False), (b"x", False),
                                  (b"http://evil/", False), (b"/a/%2e/", False)])
def test_path_ok(p, ok):
    assert R.path_ok(p) is ok


def test_filter_cookies():
    assert R.filter_cookies(["a=1; __Host-ahub_web_abc=s; ahub_web_abc=old; __Host-ahub_web_abc_dev=d",
                             "__host-ahub_web_x=1; __Host-other=1"]) == "__Host-ahub_web_abc=s; __Host-ahub_web_abc_dev=d"
    assert R.filter_cookies(["a=1"]) is None
    assert R.filter_cookies(["__Host-ahub_web_a=" + "x" * (8 * 1024)]) is None  # vượt 8 KB → bỏ hết


def test_set_cookie_domain_detect():
    assert R.set_cookie_has_domain("a=1; Domain=example.com")
    assert R.set_cookie_has_domain("a=1; path=/;  domain = .x")
    assert not R.set_cookie_has_domain("a=1; Path=/; Secure")
    assert not R.set_cookie_has_domain("domain=1; Path=/")  # tên cookie là "domain" — không phải thuộc tính


# ============================================================================ định tuyến
def test_uniform_404(env):
    env.studios.update({"st_cccccccccc": ("deleted", 1), "st_dddddddddd": ("locked", env.up_srv.port),
                        "st_eeeeeeeeee": ("failed", None), "st_ffffffffff": ("deleting", env.up_srv.port)})
    cases = [("/", "hub.example.com"), ("/", "ST-abcdefghij.example.com"), ("/", "st-x.example.com"), ("/", "st-zzzzzzzzzz.example.com"),
             ("/", "st-cccccccccc.example.com"), ("/", "st-dddddddddd.example.com"), ("/", "st-eeeeeeeeee.example.com"),
             ("/", "st-ffffffffff.example.com"), ("/", HOST + ":443"), ("/", "st-abcdefghij.example.org")]
    rs = [env.get(p, host=h) for p, h in cases]
    base = rs[0]
    assert base.status_code == 404 and b"Kh\xc3\xb4ng t\xc3\xacm th\xe1\xba\xa5y" in base.content
    for r in rs:
        assert (r.status_code, r.content, _hdrs(r)) == (base.status_code, base.content, _hdrs(base))
    # đường dẫn chứa đoạn `..` mã hoá → cũng 404 (đi thẳng qua socket để client không chuẩn hoá)
    raw = _raw(env, b"GET /a/%2e%2e/echo HTTP/1.1\r\nHost: " + HOST.encode() + b"\r\nConnection: close\r\n\r\n")
    assert raw.startswith(b"HTTP/1.1 404") and NOT_FOUND_TAIL(raw)
    assert env.up.seen == []  # không request nào tới upstream


def NOT_FOUND_TAIL(raw: bytes) -> bool:
    return raw.endswith(R.NOT_FOUND_BODY)


def _raw(env, data: bytes) -> bytes:
    import socket

    s = socket.create_connection(("127.0.0.1", env.r_srv.port), timeout=10)
    s.sendall(data)
    out = b""
    while True:
        b = s.recv(65536)
        if not b:
            break
        out += b
    s.close()
    return out


def test_sleeping_and_provisioning_redirect_to_portal(env):
    env.studios[SID] = ("sleeping", env.up_srv.port)
    r = env.get("/manager?x=1&y=2")
    assert r.status_code == 303 and r.headers["location"] == f"https://hub.example.com/s/{SID}?next=/manager%3Fx%3D1%26y%3D2"
    assert r.headers["x-frame-options"] == "DENY"
    env.studios[SID] = ("provisioning", None)
    assert env.get("/").headers["location"] == f"https://hub.example.com/s/{SID}?next=/"
    # POST / đường dẫn không an toàn → không có next
    r = env.c.post("/do/x", headers={"host": HOST}, content=b"a=1")
    assert r.status_code == 303 and r.headers["location"] == f"https://hub.example.com/s/{SID}"
    assert env.get("/a'b(x)").headers["location"] == f"https://hub.example.com/s/{SID}"
    assert env.up.seen == []  # router không tự đánh thức, không chạm upstream


def test_ready_proxies_with_clean_headers(env):
    r = env.get("/echo?q=1", headers={
        "x-forwarded-for": "6.6.6.6", "x-forwarded-proto": "http", "x-forwarded-host": "evil", "forwarded": "for=6.6.6.6",
        "x-real-ip": "6.6.6.6", "cf-connecting-ip": "203.0.113.9", "user-agent": "Trinh-duyet/1.0",
        "cookie": "__Host-ahub_web_abc=sess; tossed=1; ahub_web_abc=x; __Host-ahub_web_abc_dev=dev",
        "connection": "keep-alive, x-secret-hop", "x-secret-hop": "1"})
    assert r.status_code == 200 and r.json() == {"ok": True, "len": 0}
    h = dict(env.up.seen[-1]["headers"])
    assert h["host"] == HOST and env.up.seen[-1]["query"] == "q=1"
    assert h["x-forwarded-proto"] == "https" and h["cf-connecting-ip"] == "203.0.113.9"
    for k in ("x-forwarded-for", "x-forwarded-host", "forwarded", "x-real-ip", "x-secret-hop"):
        assert k not in h, k
    assert h["cookie"] == "__Host-ahub_web_abc=sess; __Host-ahub_web_abc_dev=dev"
    assert h["user-agent"] == "Trinh-duyet/1.0" and "python-httpx" not in json.dumps(env.up.seen[-1])
    # header bảo mật bị ép
    assert r.headers["strict-transport-security"] == "max-age=31536000" and r.headers["x-frame-options"] == "DENY"
    assert r.headers["cross-origin-opener-policy"] == "same-origin" and r.headers["x-content-type-options"] == "nosniff"


def test_cookie_bomb_dropped(env):
    big = "; ".join(f"__Host-ahub_web_{i:04d}={'x' * 200}" for i in range(50))
    env.get("/echo", headers={"cookie": big})
    assert "cookie" not in dict(env.up.seen[-1]["headers"])


def test_response_filters(env):
    r = env.get("/cookies")
    sc = r.headers.get_list("set-cookie")
    assert sc == ["__Host-ahub_web_abc123=s1; Path=/; Secure; HttpOnly; SameSite=Strict"]
    assert "service-worker-allowed" not in r.headers and r.headers.get("server", "") != "evil-server"
    assert r.headers.get_list("x-frame-options") == ["DENY"] and r.headers.get_list("strict-transport-security") == ["max-age=31536000"]


def test_service_worker_blocked(env):
    r = env.get("/sw.js", headers={"service-worker": "script"})
    assert r.status_code == 403 and env.up.seen == []


def test_gzip_passthrough_raw(env):
    r = env.get("/gz", headers={"accept-encoding": "gzip"})
    assert r.status_code == 200 and r.headers["content-encoding"] == "gzip" and r.text == "hello " * 50


# ============================================================================ stream
def test_sse_streams_without_buffering_or_read_timeout(realm_cfg, tmp_path):
    e = Env(realm_cfg, tmp_path, read_timeout_s=0.5)
    try:
        with e.c.stream("GET", "/sse", headers={"host": HOST, "accept": "text/event-stream", "accept-encoding": "gzip, br"}) as r:
            assert r.status_code == 200 and r.headers["x-accel-buffering"] == "no"
            it = r.iter_raw()
            first = next(it)
            assert b"data: one" in first  # nhận sự kiện 1 khi upstream còn đang chờ → không buffer
            time.sleep(1.0)  # > read_timeout_s: SSE không có timeout đọc
            e.up.sse_release.set()
            buf = b""
            while b"data: two" not in buf:
                buf += next(it)
        assert dict(e.up.seen[-1]["headers"])["accept-encoding"] == "identity"  # SSE không gzip
        # request thường vẫn có timeout đọc → 504
        r = e.get("/slow")
        assert r.status_code == 504
    finally:
        e.close()


def test_client_disconnect_closes_upstream(env):
    with env.c.stream("GET", "/sse", headers={"host": HOST, "accept": "text/event-stream"}) as r:
        it = r.iter_raw()
        assert b"data: one" in next(it)
        time.sleep(0.3)
        assert not env.up.sse_closed.is_set() and env.router.inflight == {SID: 1}
    # client đóng → router huỷ stream → upstream thấy ngắt (dù upstream chưa bao giờ tự kết thúc)
    assert env.up.sse_closed.wait(10)
    t = time.time()
    while env.router.inflight and time.time() - t < 5:
        time.sleep(0.05)
    assert env.router.inflight == {}


def test_upload_streams(env):
    def gen():
        yield b"a" * 65536
        assert env.up.first_chunk.wait(10), "router buffer cả thân trước khi gửi upstream"
        for _ in range(20):
            yield b"b" * 65536

    r = env.c.post("/upload", headers={"host": HOST}, content=gen())
    assert r.status_code == 200 and r.json() == {"n": 21 * 65536}


def test_upload_too_large(realm_cfg, tmp_path):
    e = Env(realm_cfg, tmp_path, max_body_mb=1)
    try:
        r = e.c.post("/upload", headers={"host": HOST}, content=b"x" * (1024 * 1024 + 1))
        assert r.status_code == 413 and e.up.upload_total == 0

        def gen():  # chunked, không Content-Length → cắt giữa chừng
            for _ in range(40):
                yield b"y" * 65536

        r = e.c.post("/upload", headers={"host": HOST}, content=gen())
        assert r.status_code == 413 and e.up.upload_total < 40 * 65536
    finally:
        e.close()


# ============================================================================ lỗi upstream + gợi ý + trần kết nối
def test_refused_upstream_502_and_hint(env, tmp_path):
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    dead = s.getsockname()[1]
    s.close()
    env.studios[SID] = ("ready", dead)
    r = env.get("/manager")
    assert r.status_code == 502 and f"https://hub.example.com/s/{SID}" in r.text and r.headers["x-frame-options"] == "DENY"
    hints = read_hints(tmp_path / "router.db")
    assert [h[0] for h in hints] == [SID]
    # upstream sống lại → gợi ý bị xoá
    env.studios[SID] = ("ready", env.up_srv.port)
    assert env.get("/echo").status_code == 200
    assert read_hints(tmp_path / "router.db") == []


def test_port_outside_range_is_502(env):
    env.studios[SID] = ("ready", 80)
    assert env.get("/").status_code == 502 and env.up.seen == []


def test_per_studio_connection_cap(realm_cfg, tmp_path):
    e = Env(realm_cfg, tmp_path, max_conns_per_studio=1)
    try:
        with e.c.stream("GET", "/sse", headers={"host": HOST, "accept": "text/event-stream"}) as r:
            it = r.iter_raw()  # giữ tham chiếu: generator bị thu gom = đóng stream
            next(it)
            c2 = httpx.Client(base_url=e.base, timeout=10, trust_env=False)
            r2 = c2.get("/echo", headers={"host": HOST})
            assert r2.status_code == 503 and r2.headers["retry-after"] == "5"
            assert c2.get("/echo", headers={"host": HOST2}).status_code == 200  # Studio khác không bị ảnh hưởng
            c2.close()
        e.up.sse_closed.wait(10)
        t = time.time()
        while e.router.inflight and time.time() - t < 5:
            time.sleep(0.05)
        assert e.get("/echo").status_code == 200
    finally:
        e.close()


# ============================================================================ tra portal.db (chỉ đọc) + router.db
def test_portal_lookup_readonly_and_cache(realm_cfg):
    from cfharness.realm.store import PortalStore

    paths = RealmPaths.of("tt")
    st = PortalStore.open(paths)
    try:
        st.exec("INSERT INTO accounts(id, email, name, kind, state, created_at) VALUES ('acc_aaaaaaaaaaaaaaaa','a@x.org','A','password',"
                "'active',0)")
        st.exec("INSERT INTO studios(id, name, owner_account_id, state, created_at, web_port) VALUES (?,?,?,?,?,?)",
                (SID, "S", "acc_aaaaaaaaaaaaaaaa", "ready", 0, 8801))
        st.exec("INSERT INTO studios(id, name, owner_account_id, owner_slot, state, created_at) VALUES (?,?,?,?,?,?)",
                (SID2, "S2", "acc_aaaaaaaaaaaaaaaa", 1, "sleeping", 0))
        t = [0.0]
        lk = R.PortalLookup(paths.db, clock=lambda: t[0])
        assert lk.get(SID) == ("ready", 8801) and lk.get(SID2) == ("sleeping", None) and lk.get("st_zzzzzzzzzz") is None
        st.exec("UPDATE studios SET state='sleeping' WHERE id=?", (SID,))
        st.exec("UPDATE studios SET state='ready', web_port=8802 WHERE id=?", (SID2,))
        assert lk.get(SID) == ("ready", 8801)  # ready: cache 2 s
        assert lk.get(SID2) == ("ready", 8802)  # không ready → không cache
        t[0] = 2.5
        assert lk.get(SID) == ("sleeping", 8801)
        with pytest.raises(Exception):
            lk._connect().execute("UPDATE studios SET name='x'")  # kết nối chỉ đọc
        lk.close()
    finally:
        st.close()


def test_router_hints_db(tmp_path):
    t = [1000.0]
    h = RouterHints(tmp_path / "router.db", clock=lambda: t[0])
    assert h.version() == 1 and oct((tmp_path / "router.db").stat().st_mode & 0o777) == "0o600"
    assert h.mark_stale(SID) and not h.mark_stale(SID)  # không ghi dày
    assert not h.mark_stale("st_BAD") and not h.mark_stale("x")
    t[0] += WRITE_EVERY_S + 1
    assert h.mark_stale(SID)
    assert read_hints(tmp_path / "router.db") == [(SID, t[0])]
    assert read_hints(tmp_path / "router.db", since=t[0]) == []
    h.clear(SID)
    assert read_hints(tmp_path / "router.db") == []
    h.close()
    h2 = RouterHints(tmp_path / "router.db")  # mở lại: migration không chạy lại
    assert h2.version() == 1
    h2.close()
    assert read_hints(tmp_path / "khong-co.db") == []


def test_portal_tick_reads_router_hints(tmp_path, monkeypatch):
    from portal_fakes import Portal

    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(tmp_path / "realm"))
    P = Portal(tmp_path / "realm")
    try:
        a = P.password_account("lan.anh", email="lan@example.org")
        sid = P.svc.create_studio(a, name="Phòng A")["id"]
        st = P.store.one("SELECT * FROM studios WHERE id=?", (sid,))
        P.admind.finish("h1")
        P.svc.refresh(st)
        assert P.store.one("SELECT state FROM studios WHERE id=?", (sid,))["state"] == "ready"
        P.admind.hubs["h1"]["state"] = "sleeping"  # hub đã ngủ mà cổng chưa biết
        assert P.svc.refresh_router_hints() == 0
        h = RouterHints(P.paths.router_db)
        h.mark_stale(sid)
        h.close()
        n_get = len(P.admind.ops("realm.studio_get"))
        assert P.svc.refresh_router_hints() == 1
        assert len(P.admind.ops("realm.studio_get")) == n_get + 1
        assert P.store.one("SELECT state FROM studios WHERE id=?", (sid,))["state"] == "sleeping"
        assert P.svc.refresh_router_hints() == 0  # gợi ý đã xử lý không chạy lại
    finally:
        P.close()


# ============================================================================ cấu hình hệ + cài đặt
def test_config_suffix_and_router_port(realm_cfg):
    assert realm_cfg.studio_suffix == "example.com" and realm_cfg.router_port == 0
    assert realm_cfg.studio_origin(SID) == "https://st-abcdefghij.example.com"
    c = RC.parse(CFG_YAML.replace("port_range: [1025, 65535]", "port_range: [8800, 8899]") + "studio_suffix: studio-box.net\n"
                 "router_port: 8703\n")
    assert c.studio_suffix == "studio-box.net" and c.studio_origin(SID) == "https://st-abcdefghij.studio-box.net"
    assert c.router_label == "com.cfharness.router.tt" and c.public()["router_label"] == "com.cfharness.router.tt"
    base = CFG_YAML.replace("port_range: [1025, 65535]", "port_range: [8800, 8899]")
    for bad in ("router_port: 1024\n", "router_port: 8850\n", "router_port: 80\n", "studio_suffix: hub.example.com\n",
                "studio_suffix: x.hub.example.com\n", "studio_suffix: \"*.example.com\"\n"):
        with pytest.raises(RC.RealmConfigError):
            RC.parse(base + bad)


def test_config_disjoint_router(realm_cfg):
    base = ("display_name: X\ntunnel_id: {t}\nport_range: [{lo}, {hi}]\nportal_port: {pp}\n")
    a = RC.parse("id: aa\nzone: a.org\n" + base.format(t=TUN, lo=8800, hi=8899, pp=8702) + "router_port: 8703\n")
    b = RC.parse("id: bb\nzone: b.org\n" + base.format(t=TUN.replace("1", "2"), lo=8900, hi=8999, pp=8704) + "router_port: 8703\n")
    with pytest.raises(RC.RealmConfigError, match="router"):
        RC.check_disjoint([a, b])
    b2 = RC.parse("id: bb\nzone: b.org\n" + base.format(t=TUN.replace("1", "2"), lo=8900, hi=8999, pp=8704) + "router_port: 8702\n")
    with pytest.raises(RC.RealmConfigError):
        RC.check_disjoint([a, b2])
    b3 = RC.parse("id: bb\nzone: b.org\n" + base.format(t=TUN.replace("1", "2"), lo=8900, hi=8999, pp=8704) + "router_port: 8705\n"
                  "studio_suffix: a.org\n")
    with pytest.raises(RC.RealmConfigError):
        RC.check_disjoint([a, b3])
    ok = RC.parse("id: bb\nzone: b.org\n" + base.format(t=TUN.replace("1", "2"), lo=8900, hi=8999, pp=8704) + "router_port: 8705\n")
    RC.check_disjoint([a, ok])


def test_ingress_and_router_plist(realm_cfg, tmp_path):
    no_router = install.plan(realm_cfg, directory=tmp_path / "LD")
    assert no_router["router_plist"] is None and "*." not in no_router["ingress"]
    with pytest.raises(ValueError):
        install.router_plist(realm_cfg)
    c = RC.parse(CFG_YAML.replace("port_range: [1025, 65535]", "port_range: [8800, 8899]").replace("portal_port: 1024", "portal_port: 8702")
                 + "router_port: 8703\n")
    p = install.plan(c, directory=tmp_path / "LD")
    ing = p["ingress"]
    import yaml

    rules = yaml.safe_load(ing)["ingress"]
    assert rules == [{"hostname": "hub.example.com", "service": "http://127.0.0.1:8702"},
                     {"hostname": "*.example.com", "service": "http://127.0.0.1:8703"},
                     {"service": "http_status:404"}]
    rp = plistlib.loads(p["router"])
    assert rp["Label"] == "com.cfharness.router.tt" and rp["UserName"] == "_cfh_ptt" and rp["KeepAlive"] is True
    assert rp["ProgramArguments"][1:] == ["realm", "router", "tt", "--port", "8703", "--host", "127.0.0.1"]
    assert rp["SoftResourceLimits"]["NumberOfFiles"] >= 4096 and rp["Umask"] == 0o077
    flat = [" ".join(x) for x in p["commands"]]
    assert any(x.endswith("com.cfharness.router.tt.plist") and x.startswith("launchctl bootstrap") for x in flat)
    # apply: ghi plist router, không nạp khi chưa yêu cầu; ingress cũ thiếu wildcard → nhắc sửa tay, KHÔNG ghi đè
    calls = []

    def runner(argv):
        calls.append(argv)
        return 0, "", ""

    (tmp_path / "LD").mkdir()
    Path(c.ingress_path).parent.mkdir(parents=True, exist_ok=True)
    Path(c.ingress_path).write_text("tunnel: cu\ningress:\n  - service: http_status:404\n")
    out = install.apply(c, runner, directory=tmp_path / "LD")
    assert (tmp_path / "LD" / "com.cfharness.router.tt.plist").exists()
    assert not any(a[-1].endswith("router.tt.plist") for a in calls if a[:2] == ["launchctl", "bootstrap"])
    assert any("CẦN SỬA TAY" in x for x in out) and Path(c.ingress_path).read_text().startswith("tunnel: cu")
    out = install.apply(c, runner, directory=tmp_path / "LD", bootstrap_router=True)
    assert any(a[-1].endswith("router.tt.plist") for a in calls if a[:2] == ["launchctl", "bootstrap"])
    Path(c.ingress_path).write_text(ing)
    assert not any("CẦN SỬA TAY" in x for x in install.apply(c, runner, directory=tmp_path / "LD"))


def test_cli_router_guards(realm_cfg, capsys, monkeypatch):
    import os

    from cfharness.cli import main

    monkeypatch.setattr(os, "geteuid", lambda: 501)
    assert main(["realm", "router", "tt", "--host", "0.0.0.0"]) == 2
    assert "loopback" in capsys.readouterr().err
    assert main(["realm", "router", "tt"]) == 2  # chưa đặt router_port
    assert "router_port" in capsys.readouterr().err
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert main(["realm", "router", "tt", "--port", "8703"]) == 2
    assert "root" in capsys.readouterr().err
    monkeypatch.setattr(os, "geteuid", lambda: 501)
    assert main(["realm", "router", "tt", "--port", "8703"]) == 1  # chưa có portal.db
    assert "portal.db" in capsys.readouterr().err


def test_router_cli_is_human_only():
    from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI

    assert "realm" in HUB_HUMAN_ONLY_CLI and HUB_HUMAN_ONLY_CLI["realm"] is None  # mọi lệnh con, kể cả `realm router`
