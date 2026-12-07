"""S4 plan-studio-portal: /start (A4: mọi tài khoản phải thuộc ≥ 1 Studio), tạo Studio (chỉ hỏi tên — Studio ID là khoá, địa chỉ
`st-<id>.<zone>` suy từ ID; 1 Studio/tài khoản, Turnstile giả, điều khoản), trang tiến độ (admind giả), thử lại/huỷ, vào Studio = token handoff Ed25519 (aud = hub_id, iss = mã hệ, ≤ 60 s) trong
form POST tự gửi, đánh thức Studio ngủ, hết chỗ, lời mời, quản trị hệ (kích hoạt TOTP, cấp tài khoản, khoá, chặn, tải máy)."""

from __future__ import annotations

import base64
import json
import re

import pytest

from cfharness.admind.client import AdmindClient, AdmindError
from cfharness.admind.dispatch import Peer
from cfharness.portal import handoff
from cfharness.portal.admind import RealmAdmind
from cfharness.portal.service import PortalError, PortalService
from cfharness.realm.keys import load_public, read_public
from cfharness.web import totp

from portal_fakes import HUB_ID, ORIGIN, Portal
from test_realm_admind import env, realm_root  # noqa: F401  (fixture admind thật dùng lại)


@pytest.fixture
def P(tmp_path, monkeypatch):
    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(tmp_path / "realm"))
    p = Portal(tmp_path / "realm")
    yield p
    p.close()


def logged_in(P, username="lan.anh", email="lan@example.org", c=None):
    a = P.password_account(username, email=email)
    assert P.login(username, c=c).status_code == 303
    return a


def create(P, name="Phòng Kế hoạch", **extra):
    return P.post("/studios/new", {"name": name, "terms": "1", **extra}, csrf_from="/studios/new")


def host(st):
    return "st-" + st["id"][3:] + ".example.com"


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ============================================================================ /start
def test_start_without_studio_goes_to_create(P):
    logged_in(P)
    assert P.c.get("/start").headers["location"] == "/studios/new"
    r = P.c.get("/start?choose=1")
    assert r.status_code == 200 and "Tạo Studio của tôi" in r.text
    assert P.c.get("/studios/new").status_code == 200


def test_start_requires_login(P):
    r = P.c.get("/start")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


# ============================================================================ tạo Studio
def test_create_studio_flow_to_handoff(P):
    a = logged_in(P)
    r = create(P)
    assert r.status_code == 303, r.text
    st = P.store.one("SELECT * FROM studios")
    assert r.headers["location"] == f"/studios/{st['id']}/progress"
    assert st["state"] == "provisioning" and re.fullmatch(r"st_[a-z2-7]{10}", st["id"]) and st["name"] == "Phòng Kế hoạch"
    assert "slug" not in st and "hub_ref" not in st and st["web_port"] == 21002
    assert P.admind.ops("realm.studio_create") == [{"studio_id": st["id"], "name": "Phòng Kế hoạch"}]
    assert P.store.one("SELECT role FROM memberships WHERE account_id=?", (a["id"],))["role"] == "owner"
    assert P.store.one("SELECT terms_at FROM accounts WHERE id=?", (a["id"],))["terms_at"] is not None
    # trang tiến độ: 6 bước người hiểu (không còn bước tên miền)
    page = P.c.get(f"/studios/{st['id']}/progress").text
    assert "Đang tạo Studio" in page and page.count('<li class="p-step') == 6 and 'aria-current="step"' in page
    j = P.c.get(f"/studios/{st['id']}/progress.json").json()
    assert j["state"] == "provisioning" and j["steps"][0] == "done" and "current" in j["steps"]
    # /start đưa chủ về trang tiến độ khi chưa xong
    assert P.c.get("/start").headers["location"] == f"/studios/{st['id']}/progress"
    # admind xong → ready + hub_id, thư báo, đẩy sổ thành viên
    P.admind.finish("h1")
    j = P.c.get(f"/studios/{st['id']}/progress.json").json()
    assert j["state"] == "ready" and j["next"] == f"/s/{st['id']}"
    st = P.store.one("SELECT * FROM studios")
    assert st["state"] == "ready" and st["hub_id"] == HUB_ID
    assert any("sẵn sàng" in m["subject"] for m in P.mailer.sent)
    assert P.admind.ops("realm.members_push")[-1]["members"][0]["role"] == "owner"
    assert f"/s/{st['id']}" in P.mailer.sent[-1]["body"] or any(f"/s/{st['id']}" in m["body"] for m in P.mailer.sent)
    # vào Studio → trang tự gửi form POST tới https://st-<id>.<zone>/login/portal (token KHÔNG trong URL)
    assert P.c.get("/start").headers["location"] == f"/s/{st['id']}"
    r = P.c.get(f"/s/{st['id']}")
    assert r.status_code == 200
    assert f'action="https://{host(st)}/login/portal"' in r.text and 'method="post"' in r.text
    assert f"form-action 'self' https://{host(st)}" in r.headers["content-security-policy"]
    assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"  # hub kiểm Origin của POST
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    h64, p64, s64 = token.split(".")
    header, claims = json.loads(b64d(h64)), json.loads(b64d(p64))
    assert header == {"alg": "EdDSA", "typ": "cfh-handoff+jwt"}
    assert claims["iss"] == "tt" and claims["aud"] == HUB_ID and claims["sub"] == a["id"] and claims["role"] == "owner"
    assert claims["sid"] == st["id"]  # plan-studio-id-routing PR4: claim `sid` bắt buộc = Studio ID (hub so với web.portal.studio_id)
    assert claims["exp"] - claims["iat"] <= 60 and 16 <= len(claims["jti"]) <= 64 and claims["email"] == "lan@example.org"
    load_public(read_public(P.paths)).verify(b64d(s64), f"{h64}.{p64}".encode())  # chữ ký đúng khoá công khai của hệ
    assert token not in str(P.store.all("SELECT * FROM audit"))
    assert P.store.one("SELECT last_active_at FROM studios")["last_active_at"] is not None


def test_create_studio_validation(P):
    logged_in(P)
    r = create(P, name="   ")
    assert r.status_code == 400 and "Cần tên Studio" in r.text
    r = P.post("/studios/new", {"name": "X"}, csrf_from="/studios/new")
    assert r.status_code == 400 and "Điều khoản" in r.text
    assert P.store.one("SELECT COUNT(*) n FROM studios")["n"] == 0
    assert not P.admind.ops("realm.studio_create")
    # form tạo chỉ hỏi tên: không còn ô địa chỉ, không còn API kiểm địa chỉ
    page = P.c.get("/studios/new").text
    assert 'name="name"' in page and 'name="slug"' not in page and "/studios/check" not in page
    assert P.c.get("/studios/check?slug=abc").status_code == 404


def test_create_ignores_client_address_and_names_not_unique(P):
    """Người dùng không chọn được địa chỉ (trường `slug` gửi kèm bị bỏ qua); hai Studio trùng TÊN vẫn là hai Studio khác ID."""
    logged_in(P)
    assert create(P, slug="hub").status_code == 303
    c2 = P.client()
    logged_in(P, "binh", "binh@example.org", c=c2)
    r = P.post("/studios/new", {"name": "Phòng Kế hoạch", "terms": "1"}, csrf_from="/studios/new", c=c2)
    assert r.status_code == 303
    rows = P.store.all("SELECT id, name FROM studios ORDER BY created_at")
    assert len(rows) == 2 and rows[0]["name"] == rows[1]["name"] and rows[0]["id"] != rows[1]["id"]
    assert all(set(c) == {"studio_id", "name"} for c in P.admind.ops("realm.studio_create"))


def test_one_owned_studio_per_account(P):
    a = logged_in(P)
    create(P)
    r = P.post("/studios/new", {"name": "Thứ hai", "terms": "1"}, csrf_from="/account")
    assert r.status_code == 409 and "Bạn đã có Studio" in r.text
    assert P.store.one("SELECT COUNT(*) n FROM studios WHERE owner_account_id=?", (a["id"],))["n"] == 1
    with pytest.raises(PortalError) as e:
        P.svc.create_studio(a, name="Y")
    assert e.value.code == "owned"


def test_admind_error_drops_studio(P):
    logged_in(P)
    P.admind.fail["realm.studio_create"] = AdmindError("conflict", "đầy", {"reason": "machine_full"})
    r = create(P)
    assert r.status_code == 503 and "tạm hết chỗ" in r.text
    assert P.store.one("SELECT COUNT(*) n FROM studios")["n"] == 0
    del P.admind.fail["realm.studio_create"]
    assert create(P).status_code == 303


def test_realm_full_capacity_page_and_waitlist(P):
    for i in range(3):
        acct = P.password_account(f"user{i}", email=f"u{i}@example.org")
        P.svc.create_studio(acct, name=f"S{i}")
    logged_in(P)
    r = P.c.get("/studios/new")
    assert "tạm hết chỗ" in r.text
    r = P.post("/capacity/notify", {}, csrf_from="/studios/new")
    assert "Đã ghi nhận" in r.text
    assert P.store.one("SELECT COUNT(*) n FROM capacity_waitlist")["n"] == 1


def test_turnstile_required_when_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(tmp_path / "r"))
    P = Portal(tmp_path / "r", turnstile=True)
    try:
        logged_in(P)
        r = P.c.get("/studios/new")
        csp = r.headers["content-security-policy"]
        assert "https://challenges.cloudflare.com" in csp and 'data-sitekey="sitekey"' in r.text
        assert "challenges.cloudflare.com" not in P.c.get("/account").headers["content-security-policy"]  # chỉ trang tạo Studio
        r = create(P, **{"cf-turnstile-response": "fail"})
        assert r.status_code == 400 and "Chưa xác minh được" in r.text
        assert P.ts.seen[-1]["secret"] == "tsecret"
        assert create(P, **{"cf-turnstile-response": "pass"}).status_code == 303
    finally:
        P.close()


def test_create_ip_daily_limit(P):
    logged_in(P)
    for _ in range(P.cfg.limits.signups_per_ip_day):
        P.svc.rl_hit("create:ip:day:testclient", 86400)
    r = create(P)
    assert r.status_code == 429
    assert P.store.one("SELECT COUNT(*) n FROM studios")["n"] == 0


# ============================================================================ lỗi tạo → thử lại / huỷ
def test_failed_create_retry_and_cancel(P):
    logged_in(P)
    create(P)
    st = P.store.one("SELECT * FROM studios")
    P.admind.break_("h1")
    page = P.c.get(f"/studios/{st['id']}/progress").text
    assert "Chưa tạo xong Studio" in page and "Thử lại" in page and "p-step--failed" in page
    assert P.store.one("SELECT state FROM studios")["state"] == "failed"
    r = P.post(f"/studios/{st['id']}/retry", {}, csrf_from=f"/studios/{st['id']}/progress")
    assert r.status_code == 303 and P.admind.ops("realm.studio_retry") == [{"studio_id": st["id"]}]
    st2 = P.store.one("SELECT * FROM studios")
    assert st2["state"] == "provisioning" and st2["create_attempts"] == 2
    P.admind.break_("h1")
    P.c.get(f"/studios/{st['id']}/progress")
    r = P.post(f"/studios/{st['id']}/cancel", {}, csrf_from=f"/studios/{st['id']}/progress")
    assert r.headers["location"] == "/start"
    assert P.admind.ops("realm.studio_cancel") == [{"studio_id": st["id"]}]
    assert P.store.one("SELECT COUNT(*) n FROM studios")["n"] == 0


def test_progress_of_other_owner_hidden(P):
    logged_in(P)
    create(P)
    st = P.store.one("SELECT * FROM studios")
    c2 = P.client()
    logged_in(P, "binh", "binh@example.org", c=c2)
    assert c2.get(f"/studios/{st['id']}/progress").status_code == 404
    assert c2.get(f"/studios/{st['id']}/progress.json").status_code == 404
    r = c2.get(f"/s/{st['id']}")
    assert r.status_code == 403 and "không phải thành viên" in r.text
    # ID sai dạng → 404 ở bộ định tuyến (không tới handler); ID đúng dạng nhưng không có → cùng 403 với "không phải thành viên"
    assert c2.get("/s/phong-ke-hoach").status_code == 404 and c2.get("/s/ST_AAAAAAAAAA").status_code == 404
    assert c2.get("/s/st_aaaaaaaaaa").status_code == 403


# ============================================================================ vào Studio: ngủ / khoá / không phải thành viên
def _ready(P):
    logged_in(P)
    create(P)
    P.admind.finish("h1")
    st = P.store.one("SELECT * FROM studios")
    P.svc.refresh(st)
    return P.store.one("SELECT * FROM studios")


def test_sleeping_studio_wakes_then_handoff(P):
    st = _ready(P)
    P.clock.t += 8 * 86400
    assert P.svc.sleep_idle() == 1
    assert P.store.one("SELECT state FROM studios")["state"] == "sleeping"
    P.admind.hubs["h1"]["state"] = "sleeping"
    u = f"/s/{st['id']}"
    r = P.c.get(u)
    assert r.status_code == 202 and "Đang đánh thức Studio" in r.text and f'data-poll="{u}/status.json"' in r.text
    assert P.admind.ops("realm.studio_wake") == [{"studio_id": st["id"]}]
    # tab thứ hai không tạo job đánh thức mới
    P.c.get(u)
    assert len(P.admind.ops("realm.studio_wake")) == 1
    assert P.c.get(f"{u}/status.json").json()["state"] == "sleeping"
    P.admind.wake_done("h1")
    assert P.c.get(f"{u}/status.json").json()["state"] == "ready"
    r = P.c.get(u)
    assert r.status_code == 200 and 'name="token"' in r.text
    assert st["id"]


def test_wake_queue_when_active_full(P):
    st = _ready(P)
    P.store.exec("UPDATE studios SET state='sleeping'")
    P.admind.hubs["h1"]["state"] = "sleeping"
    P.admind.hubs["h1"]["job"] = {"id": "j1", "kind": "studio.create", "state": "succeeded", "steps": []}
    for i in range(2):
        acct = P.password_account(f"busy{i}", email=f"b{i}@example.org")
        P.svc.create_studio(acct, name=f"B{i}")
    P.store.exec("UPDATE studios SET state='ready' WHERE name LIKE 'B_'")
    r = P.c.get(f"/s/{st['id']}")
    assert r.status_code == 202 and "Đang chờ tới lượt" in r.text
    assert not P.admind.ops("realm.studio_wake")


def test_locked_studio_and_no_sleep_addon(P):
    st = _ready(P)
    P.store.exec("UPDATE studios SET state='locked'")
    r = P.c.get(f"/s/{st['id']}")
    assert r.status_code == 403 and "tạm khoá" in r.text
    P.store.exec("UPDATE studios SET state='ready'")
    P.store.exec("INSERT INTO account_addons(account_id, addon_id, value, granted_at) VALUES (?,?,?,?)",
                 (st["owner_account_id"], "studio.no_sleep", "true", 0))
    P.clock.t += 30 * 86400
    assert P.svc.sleep_idle() == 0


def test_handoff_mint_contract():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    k = Ed25519PrivateKey.generate()
    sid = "st_abcdefgh23"
    t = handoff.mint(k, iss="tt", aud=HUB_ID, sid=sid, sub="ac_x", role="member", ttl_s=500, now=100)
    h, p = handoff.decode_unverified(t)
    assert p["exp"] - p["iat"] == 60 and h["alg"] == "EdDSA" and p["sid"] == sid
    with pytest.raises(ValueError):
        handoff.mint(k, iss="tt", aud="khong-phai-hub-id", sid=sid, sub="x", role="member")
    with pytest.raises(ValueError):
        handoff.mint(k, iss="tt", aud=HUB_ID, sid=sid, sub="x", role="superuser")
    for bad in ("", "st-abcdefgh23", "st_ABCDEFGH23", "st_abcdefgh23\n", None):  # sid bắt buộc, đúng dạng Studio ID
        with pytest.raises(ValueError):
            handoff.mint(k, iss="tt", aud=HUB_ID, sid=bad, sub="x", role="member")  # type: ignore[arg-type]


# ============================================================================ lời mời (S4 chỉ nhận)
def test_accept_invite_from_start(P):
    st = _ready(P)
    owner = P.store.one("SELECT * FROM accounts WHERE username='lan.anh'")
    P.store.exec("INSERT INTO invitations(id, studio_id, email, role, invited_by, token_hash, exp, created_at) VALUES (?,?,?,?,?,?,?,?)",
                 ("iv_1", st["id"], "binh@example.org", "member", owner["id"], "h" * 64, P.clock() + 86400, P.clock()))
    c2 = P.client()
    b = logged_in(P, "binh", "binh@example.org", c=c2)
    r = c2.get("/start")
    assert r.status_code == 200 and "Nhận lời mời và vào" in r.text and "Phòng Kế hoạch" in r.text
    tok = P.csrf_of(r.text)
    r = c2.post("/invites/iv_1/accept", data={"csrf": tok, "terms": "1"}, headers={"origin": ORIGIN})
    assert r.headers["location"] == f"/s/{st['id']}"
    assert P.svc.role_in(b["id"], st["id"]) == "member"
    assert P.store.one("SELECT roster_seq FROM studios")["roster_seq"] == 2
    claims = handoff.decode_unverified(re.search(r'name="token" value="([^"]+)"', c2.get(f"/s/{st['id']}").text).group(1))[1]
    assert claims["role"] == "member" and claims["roster_seq"] == 2


def test_logout_everywhere_revokes_hub_sessions(P):
    st = _ready(P)
    r = P.post("/account/logout-all", {}, csrf_from="/account")
    assert "n=" in r.headers["location"]
    assert P.admind.ops("realm.sessions_revoke")[-1]["studio_id"] == st["id"]


# ============================================================================ quản trị hệ
def admin_setup(P):
    acct, token = P.store.create_realm_admin(email="boss@example.org", name="Quản trị", username="boss")
    c = P.client()
    r = c.get("/admin/activate", params={"t": token})
    assert r.status_code == 200 and "<svg" in r.text
    secret = re.search(r'p-mono">([A-Z2-7]+)<', r.text).group(1)
    tok = P.csrf_of(r.text)
    code = totp.totp(secret, P.clock())
    r = c.post("/admin/activate", data={"csrf": tok, "t": token, "password": "quan-tri-he-rat-dai-1", "password2": "quan-tri-he-rat-dai-1",
                                         "code": code}, headers={"origin": ORIGIN})
    assert r.headers["location"] == "/admin/login?activated=1", r.text
    assert c.get("/admin/activate", params={"t": token}).status_code == 410  # link một lần
    P.clock.t += 31
    tok = P.csrf_of(c.get("/admin/login").text)
    r = c.post("/admin/login", data={"csrf": tok, "username": "boss", "password": "quan-tri-he-rat-dai-1", "code": totp.totp(secret, P.clock())},
               headers={"origin": ORIGIN})
    assert r.headers["location"] == "/admin", r.text
    # plan-studio-id-routing PR4: cookie quản trị `__Host-` (Path=/, không Domain) — Studio cùng tên miền không ghi đè/che được
    ck = [x for x in r.headers.get_list("set-cookie") if x.startswith("__Host-cfh_tt_admin=")][0]
    assert "Path=/;" in ck + ";" and "domain" not in ck.lower() and "samesite=strict" in ck.lower() and "Secure" in ck and "HttpOnly" in ck
    return c, acct, secret


def admin_post(P, c, path, data, page):
    tok = P.csrf_of(c.get(page).text)
    return c.post(path, data={"csrf": tok, **data}, headers={"origin": ORIGIN})


def test_admin_requires_totp_and_cookie_scope(P):
    c, acct, secret = admin_setup(P)
    assert c.get("/admin").status_code == 200
    assert P.client().get("/admin").headers["location"] == "/admin/login"
    # cookie quản trị không phải phiên cổng
    assert c.get("/account").status_code == 303
    # sai mã TOTP
    c2 = P.client()
    tok = P.csrf_of(c2.get("/admin/login").text)
    r = c2.post("/admin/login", data={"csrf": tok, "username": "boss", "password": "quan-tri-he-rat-dai-1", "code": "000000"},
                headers={"origin": ORIGIN})
    assert r.status_code == 401
    # tài khoản thường không vào /admin dù mật khẩu đúng
    P.password_account()
    tok = P.csrf_of(c2.get("/admin/login").text)
    r = c2.post("/admin/login", data={"csrf": tok, "username": "lan.anh", "password": "mat-khau-rat-dai-123", "code": "123456"},
                headers={"origin": ORIGIN})
    assert r.status_code == 401
    # phiên quản trị hết sau 30 phút không dùng
    P.clock.t += 31 * 60
    assert c.get("/admin").status_code == 303


def test_admin_totp_wrong_code_locks_even_with_right_password(P):
    """Review S6b: mật khẩu đúng không được xoá bộ đếm sai TOTP — dò mã 6 số bị khoá sau LOCK_AFTER lần."""
    from cfharness.portal import service as PS

    c, acct, secret = admin_setup(P)
    good = totp.totp(secret, P.clock())
    bad = "000000" if good != "000000" else "111111"
    results = [P.svc.admin_login("boss", "quan-tri-he-rat-dai-1", bad, "203.0.113.9").status for _ in range(PS.LOCK_AFTER + 2)]
    assert results[-1] == "locked" and "locked" in results[:PS.LOCK_AFTER], results
    # đã khoá: cả mã đúng cũng không vào được (từ IP khác cũng không — khoá theo tài khoản)
    P.clock.t += 31
    assert P.svc.admin_login("boss", "quan-tri-he-rat-dai-1", totp.totp(secret, P.clock()), "198.51.100.7").status == "locked"
    # hết thời gian khoá → mã đúng vào được và bộ đếm được xoá
    P.clock.t += PS.LOCK_S + 1
    assert P.svc.admin_login("boss", "quan-tri-he-rat-dai-1", totp.totp(secret, P.clock()), "203.0.113.9").status == "ok"
    assert P.svc.rl_count(f"totp:acct:{acct['id']}", PS.LOCK_WINDOW_S) == 0


def test_admin_home_machine_stats(P):
    c, _, _ = admin_setup(P)
    r = c.get("/admin")
    assert "CPU (tải 1 phút)" in r.text and "tải 1.5" in r.text and "64.0" in r.text
    P.admind.fail["realm.machine_stats"] = AdmindError("unavailable", "x")
    assert "Chưa lấy được số liệu máy" in c.get("/admin").text


def test_admin_issue_account_new_studio_and_forced_change(P):
    c, admin, _ = admin_setup(P)
    r = admin_post(P, c, "/admin/accounts/new", {"name": "Trần Bình", "username": "tran.binh", "email": "binh@example.org",
                                                  "mode": "new", "studio_name": "Tổ Một cửa"},
                   "/admin/accounts/new")
    assert r.status_code == 200 and "chỉ hiện một lần" in r.text
    temp = re.search(r'id="tmp-pw" readonly value="([^"]+)"', r.text).group(1)
    acct = P.store.one("SELECT * FROM accounts WHERE username='tran.binh'")
    assert acct["must_change_pw"] == 1 and acct["created_by"] == admin["id"]
    st = P.store.one("SELECT * FROM studios WHERE name='Tổ Một cửa'")
    assert st["owner_account_id"] == acct["id"]
    assert temp not in str(P.store.all("SELECT * FROM audit"))
    assert any(temp in m["body"] for m in P.mailer.sent if m["to"] == "binh@example.org")
    # người dùng đăng nhập bằng mật khẩu tạm → bắt đổi
    u = P.client()
    assert P.login("tran.binh", temp, c=u).headers["location"] == "/password/new"


def test_admin_issue_requires_studio_choice_and_rolls_back(P):
    c, _, _ = admin_setup(P)
    r = admin_post(P, c, "/admin/accounts/new", {"name": "A", "username": "nguoi.a", "mode": ""}, "/admin/accounts/new")
    assert r.status_code == 400 and "Chọn tạo Studio mới" in r.text
    assert P.store.one("SELECT COUNT(*) n FROM accounts WHERE username='nguoi.a'")["n"] == 0
    P.admind.fail["realm.studio_create"] = AdmindError("failed", "x")
    r = admin_post(P, c, "/admin/accounts/new", {"name": "A", "username": "nguoi.a", "mode": "new", "studio_name": "S"},
                   "/admin/accounts/new")
    assert r.status_code == 400
    assert P.store.one("SELECT state FROM accounts WHERE username='nguoi.a'")["state"] == "disabled"


def test_admin_issue_existing_studio(P):
    st = _ready(P)
    c, _, _ = admin_setup(P)
    r = admin_post(P, c, "/admin/accounts/new", {"name": "Cường", "username": "cuong", "mode": "existing", "studio_id": st["id"],
                                                  "role": "viewer"}, "/admin/accounts/new")
    assert r.status_code == 200
    aid = P.store.one("SELECT id FROM accounts WHERE username='cuong'")["id"]
    assert P.svc.role_in(aid, st["id"]) == "viewer"
    r = admin_post(P, c, "/admin/accounts/new", {"name": "X", "username": "xx1", "mode": "existing", "studio_id": st["id"],
                                                  "role": "owner"}, "/admin/accounts/new")
    assert r.status_code == 400


def test_admin_lock_reset_and_block(P):
    st = _ready(P)
    lan = P.store.one("SELECT * FROM accounts WHERE username='lan.anh'")
    c, admin, _ = admin_setup(P)
    r = admin_post(P, c, f"/admin/accounts/{lan['id']}/state", {"state": "locked"}, "/admin/accounts")
    assert r.status_code == 303
    assert P.store.one("SELECT state FROM accounts WHERE id=?", (lan["id"],))["state"] == "locked"
    assert P.c.get("/account").status_code == 303  # phiên của người bị khoá chết ngay
    assert P.admind.ops("realm.sessions_revoke")[-1]["studio_id"] == st["id"]
    r = admin_post(P, c, f"/admin/accounts/{admin['id']}/state", {"state": "locked"}, "/admin/accounts")
    assert r.status_code == 400  # không tự khoá
    admin_post(P, c, f"/admin/accounts/{lan['id']}/state", {"state": "active"}, "/admin/accounts")
    r = admin_post(P, c, f"/admin/accounts/{lan['id']}/reset", {}, "/admin/accounts")
    assert "Đặt lại mật khẩu cho" in r.text
    r = admin_post(P, c, f"/admin/accounts/{lan['id']}/reset", {"confirm": "1"}, "/admin/accounts")
    assert "chỉ hiện một lần" in r.text
    assert P.store.one("SELECT must_change_pw FROM accounts WHERE id=?", (lan["id"],))["must_change_pw"] == 1
    r = admin_post(P, c, "/admin/blocklist", {"kind": "domain", "value": "spam.test", "note": "rác"}, "/admin/blocklist")
    assert r.status_code == 303 and P.svc.blocked("a@spam.test")
    r = admin_post(P, c, "/admin/blocklist", {"kind": "domain", "value": "spam.test", "remove": "1"}, "/admin/blocklist")
    assert not P.svc.blocked("a@spam.test")
    assert [x["op"] for x in P.store.all("SELECT op FROM audit WHERE op LIKE 'admin.%'")]
    assert P.store.audit_verify()["ok"]


def test_admin_post_needs_admin_csrf(P):
    c, _, _ = admin_setup(P)
    tok = P.csrf("/login")  # csrf của phiên cổng ≠ csrf quản trị
    r = c.post("/admin/blocklist", data={"csrf": tok, "kind": "email", "value": "a@b.test"}, headers={"origin": ORIGIN})
    assert r.status_code == 403 and not P.svc.blocked("a@b.test")


# ============================================================================ admind thật (Dispatcher) qua portal
def test_portal_with_real_admind_dispatcher(env, tmp_path):  # noqa: F811
    """Portal → op realm.* thật (Dispatcher, runner/Cloudflare giả): tạo, studio_get có hub_id, thử lại/huỷ khi lỗi."""
    from test_realm_admind import TT_UID

    from cfharness.realm.paths import RealmPaths
    from cfharness.realm.store import PortalStore

    client = AdmindClient(transport=lambda req: env.disp.handle(req, Peer(uid=TT_UID)))
    store = PortalStore.open(RealmPaths.of("tt"))
    try:
        svc = PortalService(env.realms["tt"], store, admind=RealmAdmind("tt", client=client))
        acct = store.one("SELECT * FROM accounts") or {}
        if not acct:
            store.exec("INSERT INTO accounts(id, username, name, kind, state, created_at) VALUES ('ac_t','chu','Chủ','password','active',0)")
            acct = store.one("SELECT * FROM accounts")
        st = svc.create_studio(acct, name="Lâm Linh")
        assert st["state"] == "provisioning" and st["web_port"] and re.fullmatch(r"[0-9a-f]{16}", st["hub_id"] or "")
        info = svc.refresh(st)
        assert info["state"] == "ready", info
        st = svc.studio(st["id"])
        assert st["hub_id"] and re.fullmatch(r"[0-9a-f]{16}", st["hub_id"])
        dec, data = svc.enter(acct, st["id"])
        assert dec == "handoff" and handoff.decode_unverified(data["token"])[1]["aud"] == st["hub_id"]
        assert data["action"] == f"https://st-{st['id'][3:]}.{env.realms['tt'].zone}/login/portal"
        # retry/cancel chỉ khi tạo lỗi
        with pytest.raises(AdmindError):
            client.call("realm.studio_retry", {"studio_id": st["id"]})
        with pytest.raises(AdmindError):
            client.call("realm.studio_cancel", {"studio_id": st["id"]})
    finally:
        store.close()



def test_waking_keeps_deep_link_next(P):
    """Router gửi Studio đang ngủ về `/s/<id>?next=<đường dẫn>` — trang đánh thức giữ `next` (đã lọc) cho lúc thức xong + nút thử lại."""
    st = _ready(P)
    P.store.exec("UPDATE studios SET state='sleeping'")
    P.admind.hubs["h1"]["state"] = "sleeping"
    u = f"/s/{st['id']}"
    r = P.c.get(u + "?next=/tasks/t_1")
    assert r.status_code == 202
    assert f'data-next="{u}?next=%2Ftasks%2Ft_1"' in r.text and f'href="{u}?next=%2Ftasks%2Ft_1"' in r.text
    r = P.c.get(u + "?next=//evil.example")  # next lạ bị bỏ
    assert f'data-next="{u}"' in r.text and "evil" not in r.text


def test_refresh_backfills_web_port_and_enter_refuses_without_it(P):
    """Studio `ready` thiếu `web_port` (trước v6 / portal chết giữa chừng / hub nhập chưa bật cổng): refresh bù từ `realm.studio_get`;
    vẫn thiếu → không handoff (router chắc chắn 502)."""
    st = _ready(P)
    acct = P.store.one("SELECT * FROM accounts WHERE id=?", (st["owner_account_id"],))
    P.store.exec("UPDATE studios SET web_port=NULL")
    P.admind.hubs["h1"]["web_port"] = None
    dec, data = P.svc.enter(acct, st["id"])
    assert dec == "unavailable" and data["reason"] == "no_web_port"
    P.admind.hubs["h1"]["web_port"] = 8755
    dec, _ = P.svc.enter(acct, st["id"])
    assert dec == "handoff" and P.store.one("SELECT web_port FROM studios")["web_port"] == 8755
