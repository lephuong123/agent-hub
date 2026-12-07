"""plan-studio-portal S2 — hub nhận đăng nhập qua cổng (docs/dev-notes/studio-s2.md).

Daemon IN-PROCESS + FakeRuntime, web Starlette qua ASGITransport. Cổng đăng nhập GIẢ = khoá Ed25519 sinh trong test (`handoff.mint`).
Không mạng, không claude, không admind thật (admind = CLI của người → RpcClient token người).
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx2 as httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cfharness.daemon import Daemon
from cfharness.rpc import RpcClient, RpcError
from cfharness.runtime import FakeRuntime
from cfharness.studio import handoff as H
from cfharness.web.app import create_app
from cfharness.web.security import WebAuth

ISOLATED = Path(__file__).parent / "fixtures" / "claude-hub-isolated-run.jsonl"
PORT = 8765
STUDIO = "https://st-abcdefgh23.example.com"  # nhãn host = st-<10 ký tự của Studio ID>
SID = "st_abcdefgh23"
PORTAL = "https://hub.example.com"
LOCAL = f"http://cfharness.localhost:{PORT}"
REALM = "tt"
ACC = "acc_lamlinh01"


class Env:
    def __init__(self, d: Daemon, task: asyncio.Task, paths) -> None:
        self.d, self.task, self.paths, self.hub = d, task, paths, d.hub
        self.key = Ed25519PrivateKey.generate()
        self.clients: list[httpx.AsyncClient] = []

    def portal_mode(self, *, pubkey: str | None = None) -> None:
        cfg = self.hub.config
        cfg.set("web.public_origin", STUDIO)
        cfg.set("web.portal", {"pubkey": pubkey or H.public_key_b64(self.key), "origin": PORTAL, "realm": REALM, "studio_id": SID})
        cfg.set("web.login_mode", "portal")

    def app(self, *, web_cfg: dict | None | str = "live", public: str | None = STUDIO):
        wc = self.hub.config.get("web") if web_cfg == "live" else web_cfg
        return create_app(self.paths, auth=WebAuth(), port=PORT, public_origin=public, web_cfg=wc)

    def app_cookie(self) -> str:
        from cfharness.web.security import cookie_name

        return cookie_name(self.paths.home)

    def client(self, app, base: str = STUDIO) -> httpx.AsyncClient:
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base)
        self.clients.append(c)
        return c

    def token(self, **kw) -> str:
        args = {"iss": REALM, "aud": self.hub.studio.hub_id(), "sid": SID, "sub": ACC, "role": "admin", "name": "Lâm Linh", "email": "linh@example.com",
                "roster_seq": 0}
        args.update(kw)
        key = args.pop("key", self.key)
        return H.mint(key, **args)

    def audit(self, kind: str) -> list[dict]:
        rows = self.hub.store.conn.execute("SELECT kind, principal, outcome, data FROM audit_log WHERE kind=? ORDER BY id", (kind,)).fetchall()
        return [dict(r) for r in rows]

    async def human(self, method: str, params: dict | None = None):
        return await asyncio.to_thread(RpcClient(self.paths.socket).call, method, params or {})


@pytest.fixture
async def env(hub_home):
    d = Daemon(hub_home, runtime=FakeRuntime(ISOLATED))
    task = asyncio.create_task(d.serve())
    for _ in range(200):
        if hub_home.socket.exists():
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.05)
    e = Env(d, task, hub_home)
    yield e
    for c in e.clients:
        await c.aclose()
    d.stopping.set()
    try:
        await asyncio.wait_for(task, 20)
    except Exception:
        pass


PORTAL_HDR = {"origin": PORTAL, "sec-fetch-site": "same-site"}


async def _enter(env: Env, c: httpx.AsyncClient, token: str, **extra) -> httpx.Response:
    return await c.post("/login/portal", data={"token": token, **extra}, headers=PORTAL_HDR)


# ============================================================================ hàm thuần
def test_verify_pure_red_cases():
    k = Ed25519PrivateKey.generate()
    other = Ed25519PrivateKey.generate()
    aud = "0123456789abcdef"
    now = 1_800_000_000.0

    def v(tok, *, replay=None, t=now, iss="tt", a=aud, sid=SID):
        return H.verify(tok, public_key=k.public_key(), issuer=iss, audience=a, studio_id=sid, now=t, replay=replay)

    def reason(tok, **kw) -> str:
        with pytest.raises(H.HandoffInvalid) as ei:
            v(tok, **kw)
        return ei.value.reason

    def mk(**kw):
        a = {"iss": "tt", "aud": aud, "sid": SID, "sub": "acc_1234", "role": "member", "now": now}
        a.update(kw)
        key = a.pop("key", k)
        return H.mint(key, **a)

    good = mk()
    c = v(good)
    assert (c.sub, c.role, c.iss, c.aud) == ("acc_1234", "member", "tt", aud)
    assert reason(mk(key=other)) == "bad_signature"  # giả chữ ký (khoá khác)
    h, p, s = good.split(".")
    forged = json.loads(H.unb64u(p))
    forged["role"] = "owner"
    assert reason(f"{h}.{H.b64u(json.dumps(forged).encode())}.{s}") == "bad_signature"  # sửa payload
    assert reason(mk(header={"alg": "none", "typ": H.TYP})) == "bad_header"
    assert reason(mk(header={"alg": "EdDSA", "typ": H.TYP, "jku": "https://evil"})) == "bad_header"
    assert reason(mk(iss="cc")) == "bad_issuer"  # sai hệ
    assert reason(mk(aud="fedcba9876543210")) == "bad_audience"  # sai hub
    assert reason(mk(extra={"aud": [aud]})) == "bad_audience"
    # plan-studio-id-routing PR4: `sid` bắt buộc, bằng hệt Studio ID của hub
    assert c.sid == SID
    assert reason(mk(sid="st_zzzzzzzz22")) == "bad_studio"  # token của Studio khác
    assert reason(mk(extra={"sid": ...})) == "bad_studio"  # token thiếu sid (bản cũ)
    assert reason(mk(extra={"sid": [SID]})) == "bad_studio"
    assert reason(mk(sid=SID.upper())) == "bad_studio"
    assert reason(good, sid="") == "bad_studio" and reason(good, sid=None) == "bad_studio"  # hub chưa cấu hình → không token nào qua
    assert reason(good, sid=SID + "\n") == "bad_studio"
    assert reason(mk(ttl_s=61)) == "ttl_too_long"
    assert reason(mk(now=now - 100)) == "expired"
    v(mk(now=now - 60, ttl_s=60), t=now + 29)  # lệch đồng hồ ≤ 30 s được chấp nhận
    assert reason(mk(now=now - 60, ttl_s=60), t=now + 31) == "expired"
    assert reason(mk(now=now + 31)) == "not_yet_valid"
    v(mk(now=now + 29))
    assert reason(mk(jti="")) == "missing_jti"
    assert reason(mk(extra={"jti": ...})) == "missing_jti"
    assert reason(mk(jti="short")) == "bad_claims"
    assert reason(mk(role="root")) == "bad_claims"
    assert reason(mk(sub="../etc")) == "bad_claims"
    assert reason(mk(email="x‮y@a.b")) == "bad_claims"
    assert reason("a.b") == "malformed" and reason(None) == "malformed" and reason("x" * 5000) == "malformed"
    cache = H.JtiCache()
    v(good, replay=cache)
    assert reason(good, replay=cache) == "replayed"
    # cache sống qua "khởi động lại" bằng bản chụp
    c2 = H.JtiCache()
    c2.load(cache.snapshot(), now=now)
    assert reason(good, replay=c2) == "replayed"
    assert H.min_role("admin", "member") == "member" and H.min_role("viewer", "owner") == "viewer"


def test_config_validation_and_protection(hub_home):
    from cfharness import auth
    from cfharness.config import HubConfig
    from cfharness.guard.integrity import SECURITY_KEYS

    cfg = HubConfig(hub_home.config)
    assert cfg.get("web.login_mode") == "local"  # mặc định
    k = H.public_key_b64(Ed25519PrivateKey.generate())
    for key, bad in (("web.login_mode", "sso"), ("web.portal.pubkey", "abc"), ("web.portal.origin", "http://hub.example.com"),
                     ("web.portal.origin", "https://hub.example.com/x"), ("web.portal.realm", "TT"), ("web.portal.realm", "x" * 9),
                     ("web.portal.zzz", 1)):
        with pytest.raises(ValueError):
            cfg.set(key, bad)
    cfg.set("web.portal", {"pubkey": k, "origin": "https://hub.example.com", "realm": "tt"})
    cfg.set("web.login_mode", "portal")
    assert cfg.get("web.portal.realm") == "tt"
    # PR4: nhãn đầu của public_origin PHẢI là host_label(studio_id) — kiểm chéo, theo thứ tự nào cũng vậy
    cfg.set("web.public_origin", STUDIO)
    with pytest.raises(ValueError):
        cfg.set("web.portal.studio_id", "st_zzzzzzzz22")
    cfg.set("web.portal.studio_id", SID)
    for bad_origin in ("https://st-zzzzzzzz22.example.com", "https://lamlinh.example.com", "https://x.st-abcdefgh23.example.com"):
        with pytest.raises(ValueError):
            cfg.set("web.public_origin", bad_origin)
    with pytest.raises(ValueError):
        cfg.set("web", {**cfg.get("web"), "public_origin": "https://st-zzzzzzzz22.example.com"})
    assert cfg.get("web.public_origin") == STUDIO and cfg.get("web.portal.studio_id") == SID
    for bad in ("yes", 1, None):
        with pytest.raises(ValueError):
            cfg.set("web.portal.handoff_page", bad)
    cfg.set("web.portal.handoff_page", True)
    assert "web" in SECURITY_KEYS and "config.set" in auth.HUMAN_ONLY and "config.set" not in auth.MANAGER_ALLOWED
    for m in ("studio.status", "studio.portal_login", "studio.members_sync", "studio.entitlements_sync", "studio.sessions_revoke"):
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED
    for m in ("studio.portal_login", "studio.members_sync", "studio.entitlements_sync", "studio.sessions_revoke"):
        assert m in auth.all_mutating()


def test_classifier_forbids_studio_cli():
    # ca Bash đầy đủ ở tests/test_guard_classifier.py (DESTRUCTIVE_BASH: `cfharness studio …` → forbidden)
    from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI

    assert HUB_HUMAN_ONLY_CLI["studio"] is None


# ============================================================================ đăng nhập qua cổng
async def test_portal_login_ok_session_and_principal(env):
    env.portal_mode()
    c = env.client(env.app())
    r = await _enter(env, c, env.token(), next="/agents")
    assert r.status_code == 303, r.text
    loc = r.headers["location"]
    assert loc.startswith("/agents#k=")
    ck = r.headers["set-cookie"].lower()
    assert "httponly" in ck and "secure" in ck and "samesite=strict" in ck
    # PR4: cookie phiên trên host public = `__Host-ahub_web_<hash>` (Path=/, không Domain) — router của hệ chỉ chuyển tên này
    assert ck.startswith(f"__host-{env.app_cookie()}=".lower()) and "path=/" in ck and "domain" not in ck
    assert (await c.get("/agents")).status_code == 200
    rows = env.audit("studio.portal_login")
    assert rows[-1]["outcome"] == "ok" and rows[-1]["principal"] == f"portal:{REALM}:{ACC}"
    assert "eyJ" not in (rows[-1]["data"] or "")  # token không bao giờ vào audit
    # thao tác sau đó của phiên này mang principal portal:<realm>:<account>
    page = await c.get("/agents")
    import re

    csrf = re.search(r'name="csrf-token" content="([^"]+)"', page.text) or re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert csrf
    r2 = await c.post("/logout", data={"csrf": csrf.group(1)}, headers={"origin": STUDIO})
    assert r2.status_code == 303 and r2.headers["location"] == PORTAL + "/"  # đăng xuất → về cổng
    assert env.audit("web.logout")[-1]["principal"] == f"portal:{REALM}:{ACC}"
    assert (await c.get("/agents")).status_code == 303  # phiên hub đã xoá


@pytest.mark.parametrize("case", ["forged", "expired", "wrong_aud", "wrong_iss", "missing_jti", "bad_role", "wrong_sid", "no_sid"])
async def test_portal_login_red_tokens(env, case):
    env.portal_mode()
    c = env.client(env.app())
    tok = {"forged": lambda: env.token(key=Ed25519PrivateKey.generate()),
           "expired": lambda: env.token(now=time.time() - 200),
           "wrong_aud": lambda: env.token(aud="fedcba9876543210"),
           "wrong_iss": lambda: env.token(iss="cc"),
           "missing_jti": lambda: env.token(jti=""),
           "bad_role": lambda: env.token(role="root"),
           "wrong_sid": lambda: env.token(sid="st_zzzzzzzz22"),
           "no_sid": lambda: env.token(extra={"sid": ...})}[case]()
    r = await _enter(env, c, tok)
    assert r.status_code == 401 and "set-cookie" not in r.headers
    assert "Về cổng đăng nhập" in r.text and f"{PORTAL}/s/{SID}" in r.text
    assert env.audit("studio.portal_login")[-1]["outcome"] == "denied"
    assert (await c.get("/agents")).status_code == 303


async def test_portal_login_replay_survives_restart(env):
    env.portal_mode()
    c = env.client(env.app())
    tok = env.token()
    assert (await _enter(env, c, tok)).status_code == 303
    assert (await _enter(env, env.client(env.app()), tok)).status_code == 401  # dùng lại
    env.hub.studio._jti = None  # mô phỏng daemon khởi động lại: RAM trống → nạp từ hub_state
    assert (await _enter(env, env.client(env.app()), tok)).status_code == 401
    assert json.loads(env.audit("studio.portal_login")[-1]["data"] or "{}") is not None


async def test_portal_login_host_origin_query_method(env):
    env.portal_mode()
    app = env.app()
    # Host lạ (host cục bộ thay vì host public của Studio) → từ chối, token không bị tiêu
    tok = env.token()
    r = await env.client(app, LOCAL).post("/login/portal", data={"token": tok}, headers={"origin": PORTAL})
    assert r.status_code == 403
    # token trong URL (GET hoặc query của POST) → từ chối
    c = env.client(app)
    assert (await c.get(f"/login/portal?token={tok}")).status_code == 405
    assert (await c.post(f"/login/portal?token={tok}", data={"token": tok}, headers=PORTAL_HDR)).status_code == 400
    # Origin không phải cổng → từ chối
    assert (await c.post("/login/portal", data={"token": tok}, headers={"origin": "https://evil.example.net"})).status_code == 403
    assert (await c.post("/login/portal", data={"token": tok})).status_code == 403  # thiếu Origin
    # host không thuộc hub → 421 (chống DNS rebinding, như cũ)
    r = await env.client(app, "https://other.example.com").post("/login/portal", data={"token": tok}, headers=PORTAL_HDR)
    assert r.status_code == 421
    # token chưa bị tiêu bởi các lần bị chặn trước → vẫn vào được
    assert (await _enter(env, c, tok)).status_code == 303


async def test_daemon_rejects_bad_host_and_non_web_caller(env):
    env.portal_mode()
    with pytest.raises(RpcError) as ei:  # CLI người (không phải tiến trình web) → không gọi được portal_login
        await env.human("studio.portal_login", {"token": env.token(), "host": "st-abcdefgh23.example.com"})
    assert (ei.value.data or {}).get("reason") == "not_web"
    from cfharness.errors import Blocked

    with pytest.raises(Blocked) as eb:  # nội bộ: Host sai
        env.hub.studio.portal_login({"token": env.token(), "host": "cfharness.localhost:8765"})
    assert eb.value.data["reason"] == "bad_host"
    claims = env.hub.studio.portal_login({"token": env.token(), "host": "st-abcdefgh23.example.com"})
    assert claims["account_id"] == ACC and claims["role"] == "admin"


async def test_portal_mode_redirects_and_disables_totp_devices(env):
    env.portal_mode()
    app = env.app()
    c = env.client(app)
    r = await c.get("/runs?x=1")
    assert r.status_code == 303 and r.headers["location"] == f"{PORTAL}/s/{SID}?next=/runs%3Fx%3D1"
    r = await c.get("/login")
    assert r.status_code == 303 and r.headers["location"] == f"{PORTAL}/s/{SID}"
    r = await c.get("/login?t=whatever")  # link một lần KHÔNG dùng được trên host public ở chế độ portal
    assert r.status_code == 303 and r.headers["location"].startswith(PORTAL)
    for data in ({"code": "123456"}, {"device": "1"}, {"link": "x"}):
        assert (await c.post("/login", data=data, headers={"origin": STUDIO})).status_code == 403
    assert (await c.get("/enroll?t=x")).status_code == 404
    st = app.state.web
    assert st.devices_on("st-abcdefgh23.example.com") is False
    # máy chạy hub: cfharness.localhost + link một lần CLI vẫn chạy (chủ máy); không có ô mã TOTP
    lc = env.client(app, LOCAL)
    page = await lc.get("/login")
    assert page.status_code == 200 and 'name="code"' not in page.text
    r = await lc.post("/login", data={"code": "123456"}, headers={"origin": LOCAL})
    assert r.status_code == 403
    r = await lc.get(f"/login?t={st.auth.mint()}")
    assert r.status_code == 303 and r.headers["location"].startswith("/manager#k=")
    assert (await lc.get("/agents")).status_code == 200


async def test_portal_mode_requires_full_config(env):
    env.hub.config.set("web.public_origin", STUDIO)
    env.hub.config.set("web.login_mode", "portal")
    with pytest.raises(ValueError):
        env.app()  # thiếu origin/realm → web không chạy nửa vời
    env.hub.config.set("web.portal", {"origin": PORTAL, "realm": REALM})
    with pytest.raises(ValueError):
        env.app(public=None)  # thiếu public_origin
    c = env.client(env.app())
    assert (await _enter(env, c, env.token())).status_code == 401  # chưa có khoá công khai → không ai vào được
    assert env.audit("studio.portal_login")[-1]["outcome"] == "denied"


# ============================================================================ sổ thành viên / thu hồi / entitlements
async def test_members_sync_seq_roles_and_revocation(env):
    env.portal_mode()
    app = env.app()
    c = env.client(app)
    assert (await _enter(env, c, env.token(roster_seq=0))).status_code == 303
    assert (await c.get("/agents")).status_code == 200
    r = await env.human("studio.members_sync", {"seq": 2, "members": [{"account_id": "acc_owner01", "role": "owner"},
                                                                       {"account_id": ACC, "role": "member"}]})
    assert r == {"seq": 2, "members": 2, "revoked": [], "removed": [], "schedules_moved": 0}
    for bad_seq in (2, 1):
        with pytest.raises(RpcError):
            await env.human("studio.members_sync", {"seq": bad_seq, "members": [{"account_id": "acc_owner01", "role": "owner"}]})
    with pytest.raises(RpcError):  # không có owner
        await env.human("studio.members_sync", {"seq": 3, "members": [{"account_id": ACC, "role": "member"}]})
    # vai trò trong sổ thắng vai trò trong token khi thấp hơn
    claims = env.hub.studio.portal_login({"token": env.token(roster_seq=2), "host": "st-abcdefgh23.example.com"})
    assert claims["role"] == "member" and claims["token_role"] == "admin"
    # tài khoản không có trong sổ (token cũ hơn sổ) → từ chối; token MỚI hơn sổ → tin token
    c2 = env.client(app)
    assert (await _enter(env, c2, env.token(sub="acc_stranger", roster_seq=1))).status_code == 401
    assert (await _enter(env, c2, env.token(sub="acc_newbie01", roster_seq=3))).status_code == 303
    # gỡ khỏi sổ → phiên hub của người đó chết ngay
    r = await env.human("studio.members_sync", {"seq": 4, "members": [{"account_id": "acc_owner01", "role": "owner"},
                                                                       {"account_id": "acc_newbie01", "role": "admin"}]})
    assert r["revoked"] == [ACC] and r["removed"] == [ACC]
    assert (await c.get("/agents")).status_code == 303
    assert (await c2.get("/agents")).status_code == 200  # người khác không bị ảnh hưởng


async def test_sessions_revoke_kills_web_session_and_old_tokens(env):
    env.portal_mode()
    app = env.app()
    c = env.client(app)
    old = env.token(now=time.time() - 5)
    assert (await _enter(env, c, env.token())).status_code == 303
    assert (await c.get("/agents")).status_code == 200
    r = await env.human("studio.sessions_revoke", {"account_id": ACC})
    assert r["account_id"] == ACC
    revoked = json.loads((env.paths.home / "auth" / "portal-revoked.json").read_text())
    assert ACC in revoked["revoked"]
    assert oct((env.paths.home / "auth" / "portal-revoked.json").stat().st_mode & 0o777) == "0o600"
    assert (await c.get("/agents")).status_code == 303
    assert (await _enter(env, env.client(app), old)).status_code == 401  # token ký trước mốc thu hồi
    # file thu hồi hỏng → mọi phiên portal chết (fail-closed)
    await asyncio.sleep(1.1)
    c3 = env.client(app)
    assert (await _enter(env, c3, env.token(sub="acc_other001"))).status_code == 303
    (env.paths.home / "auth" / "portal-revoked.json").write_text("{not json")
    assert (await c3.get("/agents")).status_code == 303


async def test_sync_rpcs_only_machine_admin(env):
    """members_sync/entitlements_sync/sessions_revoke: chỉ CLI của người (admind) — tiến trình web (kể cả phiên chủ Studio) bị chặn."""
    from cfharness.tui.client import AsyncHubClient

    env.portal_mode()
    web = AsyncHubClient(env.paths.socket, channel="web", cred="web")
    for m, p in (("studio.members_sync", {"seq": 9, "members": [{"account_id": "acc_owner01", "role": "owner"}]}),
                 ("studio.entitlements_sync", {"seq": 9, "entitlements": {"studio": {"ai.claude": "x"}}}),
                 ("studio.sessions_revoke", {"account_id": ACC})):
        with pytest.raises(RpcError) as ei:
            await web.call(m, p)
        assert (ei.value.data or {}).get("reason") == "not_machine_admin", m
    web.close_idle()
    assert env.hub.studio.roster().get("seq", 0) == 0


async def test_entitlements_sync_under_integrity(env):
    r = await env.human("studio.entitlements_sync", {"seq": 1, "entitlements": {"studio": {"ai.claude": None, "studio.members_max": 5}}})
    assert r == {"seq": 1, "keys": 2, "byok_removed": False}
    p = env.paths.home / "policy" / "entitlements.json"
    d = json.loads(p.read_text())
    assert d["seq"] == 1 and d["entitlements"]["studio"]["studio.members_max"] == 5
    with pytest.raises(RpcError):  # S6b: khoá ngoài danh mục addon / sai phạm vi → không ghi gì
        await env.human("studio.entitlements_sync", {"seq": 2, "entitlements": {"studio": {"ai.priority": 1}}})
    with pytest.raises(RpcError):
        await env.human("studio.entitlements_sync", {"seq": 1, "entitlements": {}})
    # sửa tay (agent / chủ Studio) → integrity khôi phục bản chuẩn
    p.write_text(json.dumps({"v": 1, "seq": 1, "entitlements": {"studio": {"ai.claude": "x"}}}))
    env.hub.integrity.check()
    assert json.loads(p.read_text())["entitlements"]["studio"]["ai.claude"] is None
    st = await env.human("studio.status")
    assert st["entitlements_seq"] == 1 and st["login_mode"] == "local"


# ============================================================================ chế độ local không đổi
async def test_local_unaffected(env):
    """login_mode=local (mặc định) — kể cả khi đã đặt sẵn web.portal.* — phản hồi giống HỆT bản không có tính năng portal."""
    env.hub.config.set("web.public_origin", STUDIO)
    env.hub.config.set("web.portal", {"pubkey": H.public_key_b64(env.key), "origin": PORTAL, "realm": REALM})
    assert env.hub.config.get("web.login_mode") == "local"
    key = b"k" * 32
    base_app = create_app(env.paths, auth=WebAuth(key=key), port=PORT, public_origin=STUDIO)  # như trước S2 (không web_cfg)
    new_app = create_app(env.paths, auth=WebAuth(key=key), port=PORT, public_origin=STUDIO, web_cfg=env.hub.config.get("web"))
    assert new_app.state.web.portal is None
    reqs = [("GET", "/login", STUDIO, None), ("GET", "/login", LOCAL, None), ("POST", "/login", STUDIO, {"code": "000000"}),
            ("GET", "/enroll?t=x", STUDIO, None), ("GET", "/login/portal", STUDIO, None), ("POST", "/login/portal", STUDIO, {"token": "x"}),
            ("GET", "/agents", STUDIO, None), ("GET", "/agents", LOCAL, None), ("POST", "/logout", STUDIO, {})]
    for method, path, base, data in reqs:
        outs = []
        for app in (base_app, new_app):
            c = env.client(app, base)
            r = await c.request(method, path, data=data, headers={"origin": base})
            outs.append((r.status_code, r.headers.get("location"), sorted((k, v) for k, v in r.headers.items() if k not in ("date", "server-timing")),
                         r.content))
        assert outs[0] == outs[1], (method, path, base)


# ============================================================================ CLI (đường admind: `sudo -u <user> cfharness studio …`)
def test_cli_studio_admind_path(hub_home, capsys, tmp_path):
    import yaml

    from cfharness.cli import main
    from cfharness.daemon import spawn_background

    hub_home.config.write_text(yaml.safe_dump({"runtime": {"kind": "fake"}}))
    spawn_background(hub_home)
    try:
        f = tmp_path / "roster.json"
        f.write_text(json.dumps({"seq": 5, "members": [{"account_id": "acc_owner01", "role": "owner"}, {"account_id": ACC, "role": "viewer"}]}))
        assert main(["studio", "members-sync", "--file", str(f)]) == 0
        assert main(["studio", "members-sync", "--file", str(f)]) == 1  # seq cũ → Conflict (mã thoát 1)
        e = tmp_path / "ent.json"
        e.write_text(json.dumps({"seq": 1, "entitlements": {"studio": {"tools.web": True}}}))
        assert main(["studio", "entitlements-sync", "--file", str(e)]) == 0
        assert main(["studio", "sessions-revoke", ACC]) == 0
        capsys.readouterr()
        assert main(["studio", "status", "--json"]) == 0
        st = json.loads(capsys.readouterr().out)
        assert st["roster_seq"] == 5 and st["members"] == 2 and st["entitlements_seq"] == 1 and st["revoked"] == 1
        assert st["login_mode"] == "local" and len(st["hub_id"]) == 16
    finally:
        main(["daemon", "stop"])


async def test_token_of_studio_a_rejected_at_studio_b(env):
    """Ba lớp ràng token vào MỘT Studio (aud = hub_id, sid, Host): token đúng aud của hub này nhưng `sid` của Studio A → hub B từ chối;
    hub chưa có `web.portal.studio_id` → không ai vào được (not_configured)."""
    from cfharness.errors import Blocked

    sid_b, origin_b = "st_bbbbbbbbb2", "https://st-bbbbbbbbb2.example.com"
    env.hub.config.set("web.public_origin", origin_b)
    env.hub.config.set("web.portal", {"pubkey": H.public_key_b64(env.key), "origin": PORTAL, "realm": REALM, "studio_id": sid_b})
    env.hub.config.set("web.login_mode", "portal")
    host_b = "st-bbbbbbbbb2.example.com"
    with pytest.raises(Blocked) as eb:
        env.hub.studio.portal_login({"token": env.token(sid=SID), "host": host_b})  # token của A (sid A, aud đúng hub này)
    assert eb.value.data["reason"] == "bad_studio"
    with pytest.raises(Blocked) as eb:  # token của B nhưng gửi tới host của A → Host sai
        env.hub.studio.portal_login({"token": env.token(sid=sid_b), "host": "st-abcdefgh23.example.com"})
    assert eb.value.data["reason"] == "bad_host"
    assert env.hub.studio.portal_login({"token": env.token(sid=sid_b), "host": host_b})["studio_id"] == sid_b
    c = env.client(env.app(public=origin_b), origin_b)
    r = await c.post("/login/portal", data={"token": env.token(sid=SID)}, headers={"origin": PORTAL, "sec-fetch-site": "same-site"})
    assert r.status_code == 401 and "set-cookie" not in r.headers
    assert f"{PORTAL}/s/{sid_b}" in r.text  # link về cổng theo web.portal.studio_id
    # hub chưa có studio_id → mọi token bị từ chối
    env.hub.config.set("web.portal.studio_id", None)
    with pytest.raises(Blocked) as eb:
        env.hub.studio.portal_login({"token": env.token(sid=sid_b), "host": host_b})
    assert eb.value.data["reason"] == "not_configured"


def test_portal_url_from_config_studio_id(hub_home):
    """`portal_url` = `<cổng>/s/<web.portal.studio_id>` (không còn suy từ host); chưa cấu hình → trang chủ cổng."""
    from cfharness.web import portal as WP

    class St:
        public_origin = STUDIO
        portal = None

    st = St()
    st.portal = WP.PortalWeb.from_cfg({"login_mode": "portal", "portal": {"origin": PORTAL, "realm": REALM, "studio_id": SID}}, hub_home)
    assert WP.portal_url(st, "/runs?x=1") == f"{PORTAL}/s/{SID}?next=/runs%3Fx%3D1"
    for bad in (None, "st-abcdefgh23", "st_ABCDEFGH23", 7):
        st.portal = WP.PortalWeb.from_cfg({"login_mode": "portal", "portal": {"origin": PORTAL, "realm": REALM, "studio_id": bad}}, hub_home)
        assert WP.portal_url(st) == PORTAL + "/", bad
    assert not hasattr(WP, "studio_id_of")


async def test_session_cookie_names_by_host(env):
    """Host public → `__Host-ahub_web_<hash>` (Secure, Path=/, không Domain); host cục bộ http → `ahub_web_<hash>` như cũ. Cookie tên cũ
    trên host public không còn được nhận (router của hệ cũng không chuyển)."""
    env.portal_mode()
    app = env.app()
    c = env.client(app)
    assert (await _enter(env, c, env.token())).status_code == 303
    name = env.app_cookie()
    sid = c.cookies.get("__Host-" + name)
    assert sid and c.cookies.get(name) is None
    old = env.client(app)
    old.cookies.set(name, sid, domain="st-abcdefgh23.example.com", path="/")  # tên không __Host- trên host public → không phải phiên
    assert (await old.get("/agents")).status_code == 303
    lc = env.client(app, LOCAL)
    r = await lc.get(f"/login?t={app.state.web.auth.mint()}")
    sc = r.headers["set-cookie"]
    assert sc.startswith(name + "=") and "secure" not in sc.lower()


async def test_handoff_page_variant(env):
    """`web.portal.handoff_page` (Studio trên tên miền riêng): /login/portal → 200 + cookie + handoff.js, KHÔNG có khoá `k` trong HTML;
    bước 2 POST cùng origin /login/portal/finish → 303 `#k=` (một lần); cross-origin/thiếu phiên/hết hạn → từ chối."""
    from cfharness.web import portal as WP

    env.portal_mode()
    env.hub.config.set("web.portal.handoff_page", True)
    app = env.app()
    c = env.client(app)
    r = await _enter(env, c, env.token(), next="/runs")
    assert r.status_code == 200, r.text
    sess = next(iter(app.state.web.auth.sessions.values()))
    assert sess.key and sess.key not in r.text and "#k=" not in r.text and "handoff.js" in r.text
    assert 'action="/login/portal/finish"' in r.text and r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["set-cookie"].startswith("__Host-")
    js = await env.client(app).get("/static/handoff.js")
    assert js.status_code == 200 and "portal-handoff" in js.text
    same = {"origin": STUDIO, "sec-fetch-site": "same-origin"}
    assert (await c.post(WP.FINISH_PATH, headers={"origin": PORTAL, "sec-fetch-site": "cross-site"})).status_code == 403
    assert (await c.post(WP.FINISH_PATH, headers={"origin": STUDIO, "sec-fetch-site": "same-site"})).status_code == 403
    r2 = await c.post(WP.FINISH_PATH, headers=same)
    assert r2.status_code == 303 and r2.headers["location"] == f"/runs#k={sess.key}"
    assert (await c.post(WP.FINISH_PATH, headers=same)).status_code == 401  # dùng một lần
    assert (await c.get("/agents")).status_code == 200
    # trình duyệt khác (không có cookie phiên) → không lấy được khoá
    other = env.client(app)
    r3 = await other.post(WP.FINISH_PATH, headers=same)
    assert r3.status_code >= 400 and "#k=" not in (r3.headers.get("location") or "")
    # hết hạn
    c3 = env.client(app)
    assert (await _enter(env, c3, env.token(sub="acc_other001"))).status_code == 200
    s3 = [s for s in app.state.web.auth.sessions.values() if (s.portal or {}).get("account_id") == "acc_other001"][0]
    s3.extra[WP.HANDOFF_KEY] = ("/manager", time.time() - 1)
    assert (await c3.post(WP.FINISH_PATH, headers=same)).status_code == 401
    # biến thể tắt → đường bước 2 không tồn tại
    env.hub.config.set("web.portal.handoff_page", False)
    c4 = env.client(env.app())
    assert (await c4.post(WP.FINISH_PATH, headers=same)).status_code in (401, 403, 404)
    c5 = env.client(env.app())  # biến thể tắt + có phiên portal → 404 (không trao khoá ở đường này)
    assert (await _enter(env, c5, env.token(sub="acc_other002"))).status_code == 303
    assert (await c5.post(WP.FINISH_PATH, headers=same)).status_code == 404
