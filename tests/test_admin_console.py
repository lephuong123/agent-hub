"""S6b/S7 plan-studio-portal: trang Admin của hệ (`hub.<zone>/admin`) — tổng quan (số liệu máy, cảnh báo swap > 70 %), tài khoản
(chi tiết, huỷ phiên), Studio (ngủ/thức/khoá, đổi chủ 2 bước, xoá 2 bước gõ lại địa chỉ), addon (chỉ cho người thuộc Studio, xem trước,
hết hạn → đẩy lại), ESTOP (toàn máy 2 bước, chỉ gỡ cờ hệ mình bật), cài đặt (khoá bí mật chỉ ghi, 2 bước), AI/hạ tầng/nhật ký, nhập hub
cũ (chủ theo email, không khớp → chọn tay). admind/IdP/SMTP GIẢ — không mạng, không sudo/launchctl/cloudflared."""

from __future__ import annotations

import json

import pytest

from cfharness.portal.admin import AdminError, loopback_url, validate_setting

from portal_fakes import ORIGIN, Portal
from test_portal_studio import _ready, admin_post, admin_setup


@pytest.fixture
def P(tmp_path, monkeypatch):
    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(tmp_path / "realm"))
    p = Portal(tmp_path / "realm")
    yield p
    p.close()


def studio(P):
    return P.store.one("SELECT * FROM studios WHERE state!='deleted'")


def pushes(P):
    return P.admind.ops("realm.entitlements_push")


# ============================================================================ cổng vào + tổng quan
def test_admin_pages_require_admin_session(P):
    c = P.client()
    for path in ("/admin", "/admin/addons", "/admin/ai", "/admin/infra", "/admin/audit", "/admin/settings", "/admin/import",
                 "/admin/studios"):
        assert c.get(path).headers["location"] == "/admin/login", path
    # phiên cổng thường (không phải phiên quản trị) cũng không vào được
    P.password_account()
    assert P.login().status_code == 303
    assert P.c.get("/admin/addons").headers["location"] == "/admin/login"


def test_overview_swap_alert_and_disk(P):
    c, _a, _ = admin_setup(P)
    P.admind.swap = (16384.0, 12390.0)   # 75,6 %
    P.admind.disk_free = 12.0
    r = c.get("/admin")
    assert r.status_code == 200 and "vượt ngưỡng 70 %" in r.text and "75.6" in r.text
    P.svc.admin.tick()
    al = {a["code"]: a for a in P.svc.admin.alerts(active=True)}
    assert al["swap_high"]["level"] == "danger" and al["disk_low"]["level"] == "danger"
    # hồi phục → tự đóng
    P.admind.swap = (16384.0, 100.0)
    P.admind.disk_free = 200.0
    P.svc.admin.tick()
    assert not P.svc.admin.alerts(active=True)
    ops = [r["op"] for r in P.store.all("SELECT op FROM audit")]
    assert "alert.open" in ops and "alert.resolve" in ops


def test_alert_ack_and_mute(P):
    c, _a, _ = admin_setup(P)
    P.admind.swap = (1000.0, 900.0)
    P.svc.admin.tick()
    r = admin_post(P, c, "/admin/alerts/swap_high/ack", {"mute": "4", "back": "/admin/audit"}, "/admin/audit")
    assert r.status_code == 303 and r.headers["location"] == "/admin/audit"
    a = P.store.one("SELECT * FROM alerts WHERE code='swap_high'")
    assert a["state"] == "acked" and a["muted_until"] > P.clock()
    assert admin_post(P, c, "/admin/alerts/bogus/ack", {}, "/admin/audit").status_code == 400


def test_post_without_csrf_or_origin_rejected(P):
    c, _a, _ = admin_setup(P)
    tok = P.csrf_of(c.get("/admin").text)
    assert c.post("/admin/estop", data={"csrf": tok, "on": "1", "scope": "realm"}, headers={"origin": "https://evil.example"}).status_code == 403
    assert c.post("/admin/estop", data={"csrf": "x", "on": "1", "scope": "realm"}, headers={"origin": ORIGIN}).status_code == 403
    assert not P.admind.ops("realm.estop_on")


# ============================================================================ ESTOP
def test_estop_realm_one_step_machine_two_steps(P):
    c, _a, _ = admin_setup(P)
    r = admin_post(P, c, "/admin/estop", {"on": "1", "scope": "realm", "reason": "maintenance"}, "/admin")
    assert r.status_code == 303 and P.admind.ops("realm.estop_on")[-1] == {"scope": "realm", "reason_code": "maintenance"}
    # toàn máy: bước 1 chỉ hiện xác nhận
    r = admin_post(P, c, "/admin/estop", {"on": "1", "scope": "machine"}, "/admin")
    assert r.status_code == 200 and "TOÀN MÁY" in r.text and len(P.admind.ops("realm.estop_on")) == 1
    r = admin_post(P, c, "/admin/estop", {"on": "1", "scope": "machine", "confirm": "1"}, "/admin")
    assert r.status_code == 303 and P.admind.ops("realm.estop_on")[-1]["scope"] == "machine"
    assert "Do hệ này bật" in c.get("/admin").text
    # cờ do nơi khác bật → admind từ chối, trang báo
    P.admind.estop_flags = {"machine": "other"}
    r = admin_post(P, c, "/admin/estop", {"on": "0", "scope": "machine"}, "/admin")
    assert r.status_code == 400 and "không thuộc quyền của hệ" in r.text
    assert "Do nơi khác bật" in c.get("/admin").text


# ============================================================================ tài khoản
def test_account_detail_and_revoke_sessions(P):
    st = _ready(P)
    c, admin, _ = admin_setup(P)
    owner = P.store.one("SELECT * FROM accounts WHERE username='lan.anh'")
    r = c.get(f"/admin/accounts/{owner['id']}/view")
    assert r.status_code == 200 and "Phòng Kế hoạch" in r.text and "ai.claude" in r.text
    assert "Hội thoại, run, tệp" in r.text  # VIS
    # tìm theo Studio
    assert "lan.anh" in c.get("/admin/accounts?q=kế hoạch").text and "lan.anh" in c.get(f"/admin/accounts?q={st['id']}").text
    assert "lan.anh" not in c.get("/admin/accounts?q=phong-ke-hoach").text  # không còn địa chỉ kiểu slug
    r = admin_post(P, c, f"/admin/accounts/{owner['id']}/sessions/revoke", {}, f"/admin/accounts/{owner['id']}/view")
    assert r.status_code == 303
    assert P.store.one("SELECT COUNT(*) n FROM sessions WHERE account_id=? AND revoked_at IS NULL AND kind='portal'", (owner["id"],))["n"] == 0
    assert P.admind.ops("realm.sessions_revoke")[-1] == {"studio_id": st["id"], "account_id": owner["id"]}
    # không tự huỷ phiên quản trị đang dùng
    r = admin_post(P, c, f"/admin/accounts/{admin['id']}/sessions/revoke", {}, "/admin")
    assert r.status_code == 400


# ============================================================================ addon
def test_grant_requires_studio_membership(P):
    _c, admin, _ = admin_setup(P)
    lone = P.password_account("mot.minh", email="mm@example.org")
    with pytest.raises(AdminError) as e:
        P.svc.admin.grant(admin, lone["id"], "tools.web", "false")
    assert e.value.code == "no_studio"


def test_grant_preview_then_save_and_push(P):
    st = _ready(P)
    c, admin, _ = admin_setup(P)
    owner = P.store.one("SELECT * FROM accounts WHERE username='lan.anh'")
    n0 = len(pushes(P))
    r = admin_post(P, c, f"/admin/accounts/{owner['id']}/addons", {"addon": "studio.members_max", "value": "12", "days": "30"},
                   f"/admin/accounts/{owner['id']}/addons")
    assert r.status_code == 200 and "Xem trước" in r.text and "Phòng Kế hoạch" in r.text
    assert P.store.one("SELECT * FROM account_addons WHERE account_id=?", (owner["id"],)) is None  # chưa lưu ở bước xem trước
    r = admin_post(P, c, f"/admin/accounts/{owner['id']}/addons", {"addon": "studio.members_max", "value": "12", "days": "30", "confirm": "1"},
                   f"/admin/accounts/{owner['id']}/addons")
    assert r.status_code == 303
    g = P.store.one("SELECT * FROM account_addons WHERE account_id=?", (owner["id"],))
    assert json.loads(g["value"]) == 12 and g["expires_at"] == pytest.approx(P.clock() + 30 * 86400)
    p = pushes(P)[-1]
    assert len(pushes(P)) == n0 + 1 and p["studio_id"] == st["id"] and p["studio"]["studio.members_max"] == 12
    assert set(p["people"]) == {owner["id"]} and set(p["people"][owner["id"]]) == {"ai.priority", "ai.runs_per_day", "studio.max_owned"}
    seq1 = p["seq"]
    # không đổi gì → tick không đẩy lại
    P.svc.admin.tick()
    assert len(pushes(P)) == n0 + 1
    # hết hạn → tick đẩy lại với seq lớn hơn, về mặc định
    P.clock.t += 31 * 86400
    P.svc.admin.tick()
    p2 = pushes(P)[-1]
    assert p2["seq"] > seq1 and p2["studio"]["studio.members_max"] == 5
    # giá trị sai kiểu
    with pytest.raises(AdminError):
        P.svc.admin.grant(admin, owner["id"], "ai.priority", "9")
    with pytest.raises(AdminError):
        P.svc.admin.grant(admin, owner["id"], "tools.web", "maybe")


def test_person_addon_follows_member_and_studio_addon_follows_owner(P):
    st = _ready(P)
    _c, admin, _ = admin_setup(P)
    m = P.password_account("thanh.vien", email="tv@example.org", name="Thành Viên")
    P.store.exec("INSERT INTO memberships(studio_id, account_id, role, added_by, created_at) VALUES (?,?, 'member', 't', ?)",
                 (st["id"], m["id"], P.clock()))
    pv = P.svc.admin.grant_preview(m["id"], "tools.web", "false")
    assert pv["warn"] and "chưa sở hữu" in pv["warn"]  # addon cấp Studio cho người không làm chủ: không tác dụng
    P.svc.admin.grant(admin, m["id"], "ai.runs_per_day", "7")
    P.svc.admin.grant(admin, m["id"], "tools.web", "false")
    p = pushes(P)[-1]
    assert p["people"][m["id"]]["ai.runs_per_day"] == 7 and p["studio"]["tools.web"] is True


def test_revoke_heavy_addon_two_steps_and_claude_assign(P):
    st = _ready(P)
    c, admin, _ = admin_setup(P)
    owner = P.store.one("SELECT * FROM accounts WHERE username='lan.anh'")
    aid = P.svc.admin.claude_add(admin, "acc chung", "sk-ant-oat01-" + "x" * 40)
    with pytest.raises(AdminError):
        P.svc.admin.grant(admin, owner["id"], "ai.claude", "khong-phai-ma")
    P.svc.admin.grant(admin, owner["id"], "ai.claude", aid)
    assert P.admind.ops("realm.claude_assign")[-1] == {"studio_id": st["id"], "account_id": aid}
    assert pushes(P)[-1]["studio"]["ai.claude"] == aid
    path = f"/admin/accounts/{owner['id']}/addons/ai.claude/revoke"
    r = admin_post(P, c, path, {}, f"/admin/accounts/{owner['id']}/view")
    assert r.status_code == 200 and "Bước 2" in r.text
    assert P.store.one("SELECT 1 FROM account_addons WHERE account_id=? AND addon_id='ai.claude'", (owner["id"],))
    r = admin_post(P, c, path, {"confirm": "1"}, f"/admin/accounts/{owner['id']}/view")
    assert r.status_code == 303
    assert P.store.one("SELECT 1 FROM account_addons WHERE account_id=? AND addon_id='ai.claude'", (owner["id"],)) is None
    assert P.admind.ops("realm.claude_unassign")[-1] == {"studio_id": st["id"]}
    assert pushes(P)[-1]["studio"]["ai.claude"] is None
    # token không bao giờ vào audit
    assert "x" * 40 not in json.dumps(P.store.all("SELECT * FROM audit"))


def test_realm_default_change_pushes_all(P):
    _ready(P)
    c, _admin, _ = admin_setup(P)
    r = admin_post(P, c, "/admin/addons/integrations.mcp/default", {"value": "true"}, "/admin/addons")
    assert r.status_code == 303
    assert pushes(P)[-1]["studio"]["integrations.mcp"] is True
    assert admin_post(P, c, "/admin/addons/ai.claude/default", {"value": "ca_1"}, "/admin/addons").status_code == 400
    assert admin_post(P, c, "/admin/addons/ai.priority/default", {"value": "7"}, "/admin/addons").status_code == 400


# ============================================================================ Studio
def test_studio_sleep_wake_lock_unlock(P):
    st = _ready(P)
    c, _a, _ = admin_setup(P)
    page = f"/admin/studios/{st['id']}/view"
    assert admin_post(P, c, f"/admin/studios/{st['id']}/action", {"action": "sleep"}, page).status_code == 303
    assert studio(P)["state"] == "sleeping"
    assert admin_post(P, c, f"/admin/studios/{st['id']}/action", {"action": "sleep"}, page).status_code == 400
    admin_post(P, c, f"/admin/studios/{st['id']}/action", {"action": "wake"}, page)
    assert P.admind.ops("realm.studio_wake")
    P.store.exec("UPDATE studios SET state='ready'")
    admin_post(P, c, f"/admin/studios/{st['id']}/action", {"action": "lock"}, page)
    assert studio(P)["state"] == "locked" and P.admind.ops("realm.studio_suspend")[-1]["reason_code"] == "policy"
    # khoá của quản trị thắng trạng thái admind lúc đối chiếu
    P.svc.refresh(studio(P))
    assert studio(P)["state"] == "locked"
    admin_post(P, c, f"/admin/studios/{st['id']}/action", {"action": "unlock"}, page)
    assert studio(P)["state"] == "ready"


def test_studio_transfer_two_steps(P):
    st = _ready(P)
    c, _a, _ = admin_setup(P)
    owner = P.store.one("SELECT * FROM accounts WHERE username='lan.anh'")
    m = P.password_account("chu.moi", email="cm@example.org", name="Chủ Mới")
    P.store.exec("INSERT INTO memberships(studio_id, account_id, role, added_by, created_at) VALUES (?,?, 'admin', 't', ?)",
                 (st["id"], m["id"], P.clock()))
    page = f"/admin/studios/{st['id']}/view"
    r = admin_post(P, c, f"/admin/studios/{st['id']}/transfer", {"to": m["id"], "keep": "member"}, page)
    assert r.status_code == 200 and "Chủ Mới" in r.text and studio(P)["owner_account_id"] == owner["id"]
    r = admin_post(P, c, f"/admin/studios/{st['id']}/transfer", {"to": m["id"], "keep": "member", "confirm": "1"}, page)
    assert r.status_code == 303
    s = studio(P)
    assert s["owner_account_id"] == m["id"] and s["roster_seq"] > st["roster_seq"]
    roles = {r["account_id"]: r["role"] for r in P.store.all("SELECT * FROM memberships")}
    assert roles == {m["id"]: "owner", owner["id"]: "member"}
    assert P.admind.ops("realm.members_push") and P.admind.ops("realm.sessions_revoke")[-1]["account_id"] == owner["id"]
    # người ngoài Studio không nhận được
    x = P.password_account("nguoi.ngoai", email="nn@example.org")
    with pytest.raises(AdminError):
        P.svc.admin.studio_transfer({"id": "a"}, st["id"], x["id"])


def test_studio_delete_two_steps_typed_name(P):
    st = _ready(P)
    c, _a, _ = admin_setup(P)
    path, page = f"/admin/studios/{st['id']}/delete", f"/admin/studios/{st['id']}/view"
    r = admin_post(P, c, path, {}, page)
    assert r.status_code == 200 and "Gõ tên Studio “Phòng Kế hoạch”" in r.text and studio(P)["state"] == "ready"
    assert f"st-{st['id'][3:]}.example.com" in r.text
    for wrong in ("sai-ten", "phong-ke-hoach", st["id"], ""):
        r = admin_post(P, c, path, {"confirm": "1", "confirm_name": wrong}, page)
        assert r.status_code == 400 and studio(P)["state"] == "ready" and not P.admind.ops("realm.studio_delete"), wrong
    r = admin_post(P, c, path, {"confirm": "1", "confirm_name": " phòng kế HOẠCH "}, page)
    assert r.status_code == 303 and studio(P)["state"] == "deleting"
    assert P.admind.ops("realm.studio_delete")[-1] == {"studio_id": st["id"]}
    # admind xoá xong → tick chuyển deleted, trả chỗ sở hữu
    P.admind.hubs[st["id"]]["state"] = "deleted"
    P.svc.admin.tick()
    assert P.store.one("SELECT state FROM studios WHERE id=?", (st["id"],))["state"] == "deleted"
    assert not P.store.all("SELECT * FROM memberships WHERE studio_id=?", (st["id"],))


# ============================================================================ cài đặt hệ
def test_settings_safe_values_validated(P):
    c, _a, _ = admin_setup(P)
    assert admin_post(P, c, "/admin/settings", {"key": "smtp.port", "value": "587"}, "/admin/settings").status_code == 303
    assert P.svc.setting("smtp.port") == 587
    assert admin_post(P, c, "/admin/settings", {"key": "smtp.port", "value": "abc"}, "/admin/settings").status_code == 400
    assert admin_post(P, c, "/admin/settings", {"key": "terms.url", "value": "http://x"}, "/admin/settings").status_code == 400
    assert admin_post(P, c, "/admin/settings", {"key": "web.login_mode", "value": "x"}, "/admin/settings").status_code == 400
    assert admin_post(P, c, "/admin/settings", {"key": "ai.queue_url", "value": "http://10.0.0.5:9000/queue"},
                      "/admin/settings").status_code == 400
    assert admin_post(P, c, "/admin/settings", {"key": "ai.queue_url", "value": "http://127.0.0.1:9000/queue"},
                      "/admin/settings").status_code == 303
    assert loopback_url("http://[::1]:1/q") and not loopback_url("http://user@127.0.0.1/") and not loopback_url("file:///etc/passwd")
    with pytest.raises(AdminError):
        validate_setting("smtp.tls", "none")


def test_secret_write_only_two_steps(P):
    c, _a, _ = admin_setup(P)
    r = admin_post(P, c, "/admin/settings/secret", {"name": "smtp.password"}, "/admin/settings")
    assert r.status_code == 200 and 'type="password"' in r.text and P.svc.secret("smtp.password") is None
    r = admin_post(P, c, "/admin/settings/secret", {"name": "smtp.password", "value": "abcd efgh ijkl mnop", "confirm": "1"}, "/admin/settings")
    assert r.status_code == 303 and P.svc.secret("smtp.password") == "abcd efgh ijkl mnop"
    page = c.get("/admin/settings").text
    assert "abcd efgh" not in page and "Đã đặt" in page
    assert "abcd" not in json.dumps(P.store.all("SELECT * FROM audit"))
    assert admin_post(P, c, "/admin/settings/secret", {"name": "portal.secret", "value": "x", "confirm": "1"}, "/admin/settings").status_code == 400
    r = admin_post(P, c, "/admin/settings/secret", {"name": "smtp.password", "remove": "1", "confirm": "1"}, "/admin/settings")
    assert r.status_code == 303 and P.svc.secret("smtp.password") is None


# ============================================================================ AI / hạ tầng / nhật ký
def test_ai_page_queue_and_claude_store(P):
    c, _a, _ = admin_setup(P)
    P.store.set_setting("ai.queue_url", "http://127.0.0.1:9000/queue")
    seen = []

    def http(method, url, data, headers):
        seen.append(url)
        return 200, json.dumps({"running": 2, "waiting": 5, "max_wait_s": 420, "slots": 2, "secret": "ignored"}).encode()

    P.svc.admin.http = http
    r = c.get("/admin/ai")
    assert r.status_code == 200 and "waiting" in r.text and "ignored" not in r.text and seen == ["http://127.0.0.1:9000/queue"]
    P.svc.admin.tick()
    assert any(a["code"] == "ai_queue_long" for a in P.svc.admin.alerts(active=True))
    # thêm token: bước 1 không có ô token đã điền; bước 2 gửi vào admind, không hiện lại
    r = admin_post(P, c, "/admin/ai/claude", {}, "/admin/ai")
    assert r.status_code == 200 and 'type="password"' in r.text
    r = admin_post(P, c, "/admin/ai/claude", {"confirm": "1", "name": "acc-1", "token": "sk-ant-oat01-" + "z" * 40}, "/admin/ai")
    assert r.status_code == 303
    page = c.get("/admin/ai").text
    assert "acc-1" in page and "z" * 40 not in page


def test_infra_and_audit_pages(P):
    c, _a, _ = admin_setup(P)
    r = c.get("/admin/infra")
    assert r.status_code == 200 and "decommission-hostnames" in r.text and "cu.example.com" in r.text
    assert "--overwrite-dns" not in r.text
    r = c.get("/admin/audit?verify=1")
    assert r.status_code == 200 and "Chuỗi băm nhật ký khớp" in r.text and "admin.login" in r.text
    assert "admin.login" in c.get("/admin/audit?q=login").text


# ============================================================================ nhập hub cũ (S7)
def test_import_existing_hub_owner_by_email_and_manual(P):
    c, _a, _ = admin_setup(P)
    owner = P.password_account("chu.cu", email="old@example.org", name="Chủ Cũ")
    P.admind.scan = [
        {"os_user": "cuhub", "host": "cuhub.example.com", "email": "old@example.org", "full_name": "Hub Cũ", "state": "active"},
        {"os_user": "lahub", "host": "lahub.example.com", "email": "khong-ai@example.org", "full_name": "Hub Lạ", "state": "active"},
    ]
    r = c.get("/admin/import")
    assert r.status_code == 200 and "Khớp chủ: Chủ Cũ" in r.text and "Chưa khớp chủ" in r.text
    r = admin_post(P, c, "/admin/import", {"os_user": "cuhub", "keep_claude": "1", "portal": "1"}, "/admin/import")
    assert r.status_code == 303
    st = P.store.one("SELECT * FROM studios WHERE name='Hub Cũ'")
    sid = st["id"]
    assert P.admind.ops("realm.import_existing")[-1] == {"os_user": "cuhub", "studio_id": sid}
    assert st["owner_account_id"] == owner["id"] and st["imported"] == 1 and st["state"] == "ready" and st["hub_id"] == "fedcba9876543210"
    assert P.store.one("SELECT value FROM account_addons WHERE account_id=? AND addon_id='ai.claude'", (owner["id"],))["value"] == '"hub"'
    assert P.admind.ops("realm.portal_enable")[-1] == {"studio_id": sid}
    assert st["web_port"] == 8731  # PR4: cổng web của hub nhập ghi vào portal.db để router định tuyến st-<id>
    assert pushes(P)[-1]["studio"]["ai.claude"] == "hub" and P.admind.ops("realm.members_push")
    # không khớp email → bắt chọn chủ
    r = admin_post(P, c, "/admin/import", {"os_user": "lahub"}, "/admin/import")
    assert r.status_code == 400 and "Chưa khớp chủ" in r.text
    other = P.password_account("nguoi.nhan", email="nn@example.org", name="Người Nhận")
    r = admin_post(P, c, "/admin/import", {"os_user": "lahub", "owner": "nguoi.nhan"}, "/admin/import")
    assert r.status_code == 303 and P.store.one("SELECT owner_account_id FROM studios WHERE name='Hub Lạ'")["owner_account_id"] == other["id"]
    assert not P.admind.ops("realm.import_scan") or P.admind.scan == []
    # tắt đăng nhập qua cổng (rollback) = bước 2
    r = admin_post(P, c, f"/admin/studios/{sid}/portal", {"on": "0"}, f"/admin/studios/{sid}/view")
    assert r.status_code == 200 and not P.admind.ops("realm.portal_disable")
    r = admin_post(P, c, f"/admin/studios/{sid}/portal", {"on": "0", "confirm": "1"}, f"/admin/studios/{sid}/view")
    assert r.status_code == 303 and P.admind.ops("realm.portal_disable")[-1] == {"studio_id": sid}


def test_admin_actions_audited_hash_chain(P):
    st = _ready(P)
    _c, admin, _ = admin_setup(P)
    P.svc.admin.studio_action(admin, st["id"], "sleep")
    P.svc.admin.set_setting(admin, "landing.tagline", "Xin chào")
    ops = {r["op"] for r in P.store.all("SELECT op FROM audit")}
    assert {"admin.studio_sleep", "admin.setting"} <= ops
    assert P.store.audit_verify()["ok"]


def test_import_relink_stranded_hub_keeps_studio(P):
    """Hub nhập trước định tuyến theo ID (sac.db thiếu studio_id): nối lại ĐÚNG Studio sẵn có (khớp hub_id) — không tạo Studio mới."""
    c, _a, _ = admin_setup(P)
    P.admind.scan = [{"os_user": "cuhub", "host": "cuhub.example.com", "email": "old@example.org", "full_name": "Hub Cũ", "state": "active"}]
    P.password_account("chu.cu", email="old@example.org", name="Chủ Cũ")
    assert admin_post(P, c, "/admin/import", {"os_user": "cuhub"}, "/admin/import").status_code == 303
    st = P.store.one("SELECT * FROM studios WHERE name='Hub Cũ'")
    n = P.store.one("SELECT COUNT(*) AS n FROM studios")["n"]
    P.admind.scan = [{"os_user": "cuhub", "host": "", "email": "old@example.org", "full_name": "Hub Cũ", "state": "active",
                      "relink": True, "hub_id": st["hub_id"]}]
    r = c.get("/admin/import")
    assert r.status_code == 200 and "Nối lại Studio" in r.text and st["id"] in r.text
    r = admin_post(P, c, "/admin/import", {"os_user": "cuhub", "portal": "1"}, "/admin/import")
    assert r.status_code == 303 and st["id"] in r.headers["location"]
    assert P.admind.ops("realm.import_existing")[-1] == {"os_user": "cuhub", "studio_id": st["id"]}
    assert P.admind.ops("realm.portal_enable")[-1] == {"studio_id": st["id"]}
    assert P.store.one("SELECT COUNT(*) AS n FROM studios")["n"] == n
    assert P.store.one("SELECT web_port FROM studios WHERE id=?", (st["id"],))["web_port"] == 8731
