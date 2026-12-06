"""S3 plan-studio-portal: web cổng đăng nhập của hệ — định tuyến Host, header an toàn, cookie, CSRF/Origin/Sec-Fetch-Site, đăng nhập
mật khẩu (khoá sau 5 lần), đổi mật khẩu lần đầu, đặt lại mật khẩu qua thư (SMTP giả), Google OIDC (IdP giả) + luật liên kết, phiên,
đăng xuất mọi nơi. Không gọi Google/SMTP/admind/Cloudflare thật."""

from __future__ import annotations

import re

import pytest

from cfharness.portal import security as S
from cfharness.portal.oidc import OidcError
from cfharness.portal.service import PortalError

from portal_fakes import CLIENT_ID, ORIGIN, Portal


@pytest.fixture
def P(tmp_path, monkeypatch):
    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(tmp_path / "realm"))
    p = Portal(tmp_path / "realm")
    yield p
    p.close()


def audit_ops(P, op):
    return [r for r in P.store.all("SELECT * FROM audit WHERE op=? ORDER BY seq", (op,))]


# ============================================================================ định tuyến Host + header
def test_host_routing(P):
    r = P.client("https://example.com").get("/")
    assert r.status_code == 200 and "Đăng nhập" in r.text and "https://hub.example.com/login" in r.text
    assert 'name="csrf"' not in r.text and "set-cookie" not in r.headers  # trang giới thiệu tĩnh: không phiên, không form
    assert P.client("https://example.com").get("/login").status_code == 303
    assert P.client("https://evil.example.net").get("/login").status_code == 421
    assert P.client("https://lamlinh.example.com").get("/").status_code == 421
    assert P.client("http://127.0.0.1:8702").get("/healthz").text == "ok"
    assert P.client("http://127.0.0.1:8702").get("/login").status_code == 421
    assert P.c.get("/").headers["location"] == "/login"


def test_security_headers(P):
    r = P.c.get("/login")
    h = r.headers
    assert "default-src 'self'" in h["content-security-policy"] and "unsafe-inline" not in h["content-security-policy"]
    assert "frame-ancestors 'none'" in h["content-security-policy"]
    assert h["x-frame-options"] == "DENY" and h["x-content-type-options"] == "nosniff"
    assert h["referrer-policy"] == "strict-origin-when-cross-origin"
    assert h["cache-control"] == "no-store" and "max-age" in h["strict-transport-security"]
    assert "<script>" not in r.text and " style=" not in r.text  # không script/style inline
    pre = [c for c in r.headers.get_list("set-cookie") if c.startswith("__Host-cfh_tt_pre=")]
    assert pre and "Secure" in pre[0] and "HttpOnly" in pre[0] and "Path=/" in pre[0] and "samesite=lax" in pre[0].lower()


# ============================================================================ CSRF / Origin
def test_post_requires_origin_csrf_and_same_site(P):
    P.password_account()
    tok = P.csrf("/login")
    base = {"username": "lan.anh", "password": "mat-khau-rat-dai-123", "csrf": tok}
    assert P.c.post("/login", data=base).status_code == 403  # thiếu Origin
    assert P.c.post("/login", data=base, headers={"origin": "https://evil.test"}).status_code == 403
    assert P.c.post("/login", data=base, headers={"origin": ORIGIN, "sec-fetch-site": "cross-site"}).status_code == 403
    assert P.c.post("/login", data={**base, "csrf": "x" * 64}, headers={"origin": ORIGIN}).status_code == 403
    # CSRF gắn cookie tiền phiên: client khác (cookie khác) không dùng lại được
    other = P.client()
    other.get("/login")
    assert other.post("/login", data=base, headers={"origin": ORIGIN}).status_code == 403
    r = P.c.post("/login", data=base, headers={"origin": ORIGIN, "sec-fetch-site": "same-origin"})
    assert r.status_code == 303


# ============================================================================ đăng nhập mật khẩu
def test_password_login_session_cookie(P):
    P.password_account()
    r = P.login()
    assert r.status_code == 303 and r.headers["location"] == "/start"
    ck = [c for c in r.headers.get_list("set-cookie") if c.startswith("__Host-cfh_tt=")][0]
    assert "Secure" in ck and "HttpOnly" in ck and "Path=/" in ck and "samesite=lax" in ck.lower() and "Domain" not in ck
    raw = ck.split(";")[0].split("=", 1)[1]
    row = P.store.one("SELECT * FROM sessions")
    assert row["sid_hash"] == S.sha256_hex(raw) and raw not in str(P.store.all("SELECT * FROM sessions"))
    assert row["method"] == "password"
    assert P.c.get("/account").status_code == 200


def test_bad_login_same_message_and_lockout(P):
    P.password_account()
    r = P.login("khong-ton-tai", "abc")
    assert r.status_code == 401 and "Tên đăng nhập hoặc mật khẩu chưa đúng" in r.text
    r2 = P.login("lan.anh", "sai-mat-khau-0000")
    assert r2.status_code == 401 and "Tên đăng nhập hoặc mật khẩu chưa đúng" in r2.text
    for _ in range(3):
        r = P.login("lan.anh", "sai-mat-khau-0000")
    assert "Còn 1 lần thử" in r.text
    r = P.login("lan.anh", "sai-mat-khau-0000")
    assert r.status_code == 403 and "Tạm khoá đăng nhập" in r.text
    # đã khoá: mật khẩu đúng cũng không vào (cho tới khi hết 15 phút) — trạng thái lưu ở portal.db
    assert P.login().status_code == 403
    P.clock.t += 16 * 60
    assert P.login().status_code == 303
    assert any(a["error_code"] == "locked_now" for a in audit_ops(P, "login.password"))


def test_account_locked_by_admin_revealed_only_after_correct_password(P):
    a = P.password_account()
    P.store.exec("UPDATE accounts SET state='locked' WHERE id=?", (a["id"],))
    assert "Tên đăng nhập hoặc mật khẩu chưa đúng" in P.login("lan.anh", "sai-mat-khau-0000").text
    r = P.login()
    assert r.status_code == 403 and "tạm khoá tài khoản" in r.text


def test_forced_password_change_first_login(P):
    P.password_account(must_change=True)
    r = P.login()
    assert r.headers["location"] == "/password/new"
    assert P.c.get("/start").headers["location"] == "/password/new"
    assert P.c.get("/account").headers["location"] == "/password/new"
    r = P.post("/password/new", {"password": "ngan", "password2": "ngan"})
    assert r.status_code == 400 and "p-error" in r.text
    r = P.post("/password/new", {"password": "mat-khau-rat-dai-123", "password2": "mat-khau-rat-dai-123"})
    assert r.status_code == 400  # trùng mật khẩu tạm
    r = P.post("/password/new", {"password": "mot-mat-khau-moi-9x", "password2": "mot-mat-khau-moi-9x"})
    assert r.status_code == 303 and r.headers["location"] == "/start"
    assert P.store.one("SELECT must_change_pw FROM accounts")["must_change_pw"] == 0
    assert P.c.get("/account").status_code == 200


def test_password_new_only_for_forced_change(P):
    """Review S6b: /password/new (không hỏi mật khẩu hiện tại) chỉ dùng cho lần đổi BẮT BUỘC — phiên đã lấy được không đổi mật khẩu tuỳ ý."""
    a = P.password_account()
    P.login()
    other = P.client()
    assert P.login(c=other).status_code == 303
    before = P.store.one("SELECT pw_hash FROM accounts WHERE id=?", (a["id"],))["pw_hash"]
    assert P.c.get("/password/new").headers["location"] == "/account"
    r = P.post("/password/new", {"password": "mot-mat-khau-moi-9x", "password2": "mot-mat-khau-moi-9x"}, csrf_from="/account")
    assert r.status_code == 303 and r.headers["location"] == "/account"
    assert P.store.one("SELECT pw_hash FROM accounts WHERE id=?", (a["id"],))["pw_hash"] == before
    assert other.get("/account").status_code == 200  # phiên khác của chủ tài khoản còn nguyên


def test_logout_and_logged_out(P):
    P.password_account()
    P.login()
    r = P.post("/logout", {}, csrf_from="/account")
    assert r.headers["location"] == "/logged-out"
    assert P.store.one("SELECT revoked_at FROM sessions")["revoked_at"] is not None
    assert P.c.get("/account").status_code == 303


def test_next_is_local_only(P):
    P.password_account()
    tok = P.csrf("/login")
    r = P.c.post("/login", data={"username": "lan.anh", "password": "mat-khau-rat-dai-123", "csrf": tok, "next": "//evil.test/x"},
                 headers={"origin": ORIGIN})
    assert r.headers["location"] == "/start"
    assert S.safe_next("https://evil.test") is None or S.safe_next("https://evil.test") == "/start"
    assert S.safe_next("/\\evil.test") in (None, "/start")


# ============================================================================ đặt lại mật khẩu
def test_reset_password_via_mail(P):
    P.password_account()
    r = P.post("/password/forgot", {"email": "lan@example.org"})
    assert r.status_code == 200 and "Đã gửi yêu cầu" in r.text
    r2 = P.post("/password/forgot", {"email": "khong-co@example.org"})
    assert "Đã gửi yêu cầu" in r2.text  # cùng câu (không dò được email)
    assert len(P.mailer.sent) == 1 and P.mailer.sent[0]["to"] == "lan@example.org"
    url = re.search(r"https://\S+", P.mailer.sent[0]["body"]).group(0)
    token = url.split("t=", 1)[1]
    assert P.store.one("SELECT hash FROM email_tokens WHERE purpose='reset'")["hash"] == S.sha256_hex(token)
    P.login()  # một phiên khác đang mở → phải bị huỷ sau đặt lại
    c2 = P.client()
    r = c2.get("/password/reset", params={"t": token})
    assert r.status_code == 200
    tok = P.csrf_of(r.text)
    r = c2.post("/password/reset", data={"csrf": tok, "t": token, "password": "mat-khau-moi-dai-77", "password2": "mat-khau-moi-dai-77"},
                headers={"origin": ORIGIN})
    assert r.status_code == 200 and "Mật khẩu đã đổi" in r.text
    assert P.c.get("/account").status_code == 303  # phiên cũ đã huỷ
    assert c2.get("/password/reset", params={"t": token}).status_code == 410  # link một lần
    assert P.login("lan.anh", "mat-khau-moi-dai-77").status_code == 303


def test_reset_expired_and_no_smtp(tmp_path, monkeypatch):
    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(tmp_path / "r"))
    P = Portal(tmp_path / "r", mail=False)
    try:
        P.password_account()
        r = P.c.get("/password/forgot")
        assert "chưa bật gửi thư" in r.text
        assert "Quên mật khẩu?" not in P.c.get("/login").text
        assert P.svc.request_reset("lan@example.org") == "no_smtp"
    finally:
        P.close()


def test_reset_token_expires(P):
    P.password_account()
    P.post("/password/forgot", {"email": "lan@example.org"})
    token = P.mailer.sent[0]["body"].split("t=", 1)[1].split()[0]
    P.clock.t += 31 * 60
    assert P.c.get("/password/reset", params={"t": token}).status_code == 410


# ============================================================================ Google OIDC + luật liên kết
def test_google_new_account_created(P):
    r = P.google_login(sub="g-1", email="Moi.Nguoi@Gmail.com")
    assert r.status_code == 303 and r.headers["location"] == "/start"
    a = P.store.one("SELECT * FROM accounts")
    assert a["email"] == "moi.nguoi@gmail.com" and a["kind"] == "google" and a["email_verified"] == 1
    assert P.store.one("SELECT * FROM identities")["subject"] == "g-1"
    assert P.store.one("SELECT method FROM sessions")["method"] == "google"
    # token endpoint nhận code_verifier (PKCE), client secret không bao giờ vào audit
    post = [x for x in P.google.requests if x[0] == "POST"][0]
    assert post[2]["code_verifier"] and post[2]["client_secret"] == "gsecret"
    assert "gsecret" not in str(P.store.all("SELECT * FROM audit"))
    # lần sau cùng sub → cùng tài khoản
    P.c.cookies.clear()
    P.google_login(sub="g-1", email="moi.nguoi@gmail.com")
    assert P.store.one("SELECT COUNT(*) n FROM accounts")["n"] == 1


def test_google_links_existing_password_account(P):
    a = P.password_account(email="lan@example.org")
    r = P.google_login(sub="g-lan", email="lan@example.org")
    assert r.headers["location"] == "/start?linked=1"
    assert P.store.one("SELECT account_id FROM identities")["account_id"] == a["id"]
    assert [x for x in audit_ops(P, "login.google") if "linked" in (x["params"] or "")]


def test_google_sub_mismatch_rejected(P):
    a = P.password_account(email="lan@example.org")
    P.google_login(sub="g-lan", email="lan@example.org")
    c2 = P.client()
    r = P.google_login(sub="g-KHAC", email="lan@example.org", c=c2)
    assert r.status_code == 409 and "tài khoản Google khác" in r.text
    assert P.store.one("SELECT COUNT(*) n FROM identities")["n"] == 1
    assert P.store.one("SELECT account_id FROM identities")["account_id"] == a["id"]


def test_google_unverified_email_rejected(P):
    r = P.google_login(sub="g-2", email="x@gmail.com", verified="true")  # chuỗi "true" KHÔNG đủ — phải là True
    assert r.status_code == 400 and "chưa được xác minh" in r.text
    assert P.store.one("SELECT COUNT(*) n FROM accounts")["n"] == 0


def test_google_blocked_and_signup_limit(P):
    P.store.exec("INSERT INTO blocklist(kind, value, created_at) VALUES ('domain','spam.test',0)")
    r = P.google_login(sub="g-3", email="a@spam.test")
    assert r.status_code == 403 and "không nhận đăng ký mới" in r.text
    for i in range(5):
        assert P.google_login(sub=f"s{i}", email=f"u{i}@gmail.com", c=P.client()).status_code == 303
    r = P.google_login(sub="s9", email="u9@gmail.com", c=P.client())
    assert r.status_code == 403 and "Không tạo được tài khoản" in r.text


def test_google_state_must_match_cookie_and_is_single_use(P):
    r = P.c.get("/auth/google/start")
    state = re.search(r"state=([^&]+)", r.headers["location"]).group(1)
    # trình duyệt khác (không cookie state) → từ chối (login CSRF)
    r2 = P.client().get("/auth/google/callback", params={"state": state, "code": "abc"})
    assert r2.status_code == 400 and P.store.one("SELECT COUNT(*) n FROM accounts")["n"] == 0
    assert "Chưa đăng nhập bằng Google xong" in r2.text


def test_google_cancel(P):
    P.c.get("/auth/google/start")
    r = P.c.get("/auth/google/callback", params={"error": "access_denied", "state": "x"})
    assert r.status_code == 400 and "Chưa đăng nhập bằng Google xong" in r.text


def test_google_off_when_not_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(tmp_path / "r"))
    P = Portal(tmp_path / "r", google=False)
    try:
        assert "Đăng nhập bằng Google" not in P.c.get("/login").text
        assert P.c.get("/auth/google/start").status_code == 503
    finally:
        P.close()


@pytest.mark.asyncio
async def test_id_token_rejects_hs256_wrong_aud_nonce_and_bad_sig(P):
    from cryptography.hazmat.primitives.asymmetric import rsa

    o = P.web.oidc
    g = P.google
    good = g.claims(sub="s", email="a@gmail.com", nonce="n1")
    assert (await o.verify_id_token(g.id_token(good), nonce="n1"))["sub"] == "s"
    bad_cases = [
        g.id_token(good, alg="HS256"),
        g.id_token({**good, "aud": "khac"}),
        g.id_token({**good, "iss": "https://evil.test"}),
        g.id_token({**good, "azp": "khac"}),
        g.id_token({**good, "exp": int(P.clock()) - 3600}),
        g.id_token(good, key=rsa.generate_private_key(public_exponent=65537, key_size=2048)),
        "a.b",
    ]
    for t in bad_cases:
        with pytest.raises(OidcError):
            await o.verify_id_token(t, nonce="n1")
    with pytest.raises(OidcError):
        await o.verify_id_token(g.id_token(good), nonce="n2")
    with pytest.raises(OidcError) as e:
        await o.verify_id_token(g.id_token({**good, "email_verified": False}), nonce="n1")
    assert e.value.reason == "unverified"
    assert CLIENT_ID in o.client_id()


# ============================================================================ phiên + Tài khoản
def test_account_sessions_revoke_and_logout_everywhere(P):
    a = P.password_account()
    P.login()
    c2 = P.client()
    P.login(c=c2)
    page = P.c.get("/account").text
    assert "(thiết bị này)" in page
    other = [s for s in P.svc.sessions_of(a["id"])]
    assert len(other) == 2
    me = P.store.one("SELECT sid_hash FROM sessions WHERE sid_hash=?", (S.sha256_hex(P.c.cookies.get("__Host-cfh_tt")),))["sid_hash"]
    victim = [s["sid_hash"] for s in other if s["sid_hash"] != me][0]
    r = P.post("/account/sessions/revoke", {"sid": victim}, csrf_from="/account")
    assert r.headers["location"] == "/account?t=revoked"
    assert c2.get("/account").status_code == 303
    # không huỷ được phiên của người khác
    b = P.password_account("binh", email="binh@example.org", name="Bình")
    cb = P.client()
    P.login("binh", c=cb)
    bh = S.sha256_hex(cb.cookies.get("__Host-cfh_tt"))
    P.post("/account/sessions/revoke", {"sid": bh}, csrf_from="/account")
    assert cb.get("/account").status_code == 200
    # đăng xuất mọi nơi
    r = P.post("/account/logout-all", {}, csrf_from="/account")
    assert r.headers["location"].startswith("/logged-out?why=all")
    assert P.c.get("/account").status_code == 303
    assert b["id"]


def test_account_change_password_requires_current(P):
    P.password_account()
    P.login()
    r = P.post("/account/password", {"current": "sai-roi-0000000", "password": "mat-khau-moi-dai-77", "password2": "mat-khau-moi-dai-77"},
               csrf_from="/account")
    assert r.status_code == 400 and "Mật khẩu hiện tại chưa đúng" in r.text
    r = P.post("/account/password", {"current": "mat-khau-rat-dai-123", "password": "mat-khau-moi-dai-77",
                                     "password2": "mat-khau-moi-dai-77", "logout_others": "1"}, csrf_from="/account")
    assert r.headers["location"] == "/account?t=pw"
    assert any(m["subject"].startswith("Mật khẩu") for m in P.mailer.sent)


def test_session_idle_and_absolute_expiry(P):
    P.password_account()
    P.login()
    P.clock.t += 15 * 86400
    assert P.c.get("/account").status_code == 303


def test_terms_page_public(P):
    assert P.c.get("/terms").status_code == 200
    assert P.c.get("/privacy").status_code == 200


def test_service_google_login_rules_directly(P):
    """Port luật yourharness service.py:510-560 — gọi thẳng service."""
    acct, why = P.svc.google_login({"sub": "a", "email": "x@gmail.com", "name": "X"}, "1.1.1.1")
    assert why == "created"
    assert P.svc.google_login({"sub": "a", "email": "doi.email@gmail.com"}, "1.1.1.1")[0]["id"] == acct["id"]  # sub thắng email
    with pytest.raises(PortalError) as e:
        P.svc.google_login({"sub": "b", "email": "x@gmail.com"}, "1.1.1.1")
    assert e.value.code == "sub_mismatch"
    P.store.exec("UPDATE accounts SET state='locked' WHERE id=?", (acct["id"],))
    with pytest.raises(PortalError) as e:
        P.svc.google_login({"sub": "a", "email": "x@gmail.com"}, "1.1.1.1")
    assert e.value.code == "account_locked"


# ============================================================================ CLI `cfharness portal …`
def test_cli_portal_settings_and_secret(tmp_path, monkeypatch, capsys):
    import io

    from cfharness.admind.vault import Vault
    from cfharness.cli import main

    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(tmp_path / "realm"))
    P = Portal(tmp_path / "realm", google=False)
    P.close()  # portal.db rảnh (một writer)
    assert main(["portal", "settings", "set", "--realm", "tt", "google.client_id", "cid-x"]) == 0
    assert main(["portal", "settings", "set", "--realm", "tt", "smtp.tls", "plain"]) == 2
    assert main(["portal", "settings", "set", "--realm", "tt", "google.client_secret", "lo"]) == 2  # bí mật không qua argv
    monkeypatch.setattr("sys.stdin", io.StringIO("bi-mat-123\n"))
    assert main(["portal", "secret", "set", "--realm", "tt", "google.client_secret"]) == 0
    assert Vault(P.paths.vault).get("google.client_secret") == "bi-mat-123"
    capsys.readouterr()
    assert main(["portal", "settings", "show", "--realm", "tt"]) == 0
    out = capsys.readouterr().out
    assert "google.client_id: cid-x" in out and "google.client_secret: đã đặt" in out and "bi-mat-123" not in out
    assert main(["portal", "serve", "--realm", "tt", "--host", "0.0.0.0"]) == 2  # chỉ loopback
