"""S5 plan-studio-portal: thành viên Studio trên cổng (20-members) — mời theo email/tên đăng nhập (7 ngày, đúng tài khoản, khoá chống dò),
lời mời chờ giữ chỗ `studio.members_max`, đổi vai trò (`can_assign_role`, MỘT chủ), gỡ/rời/chuyển quyền sở hữu (7 ngày, người nhận đồng ý),
"ít nhất một chủ", huỷ lời mời của người mất quyền, `realm.members_push` với `roster_seq` tăng dần, thu hồi phiên hub khi bị gỡ/hạ,
thông báo /notice. admind/thư GIẢ (`tests/portal_fakes.py`) — không mạng, không admind thật."""

from __future__ import annotations

import re
import sqlite3

import pytest

from cfharness.portal.service import PortalError

from portal_fakes import ORIGIN, Portal
from test_portal_studio import _ready, logged_in


@pytest.fixture
def P(tmp_path, monkeypatch):
    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(tmp_path / "realm"))
    p = Portal(tmp_path / "realm")
    yield p
    p.close()


NAME = "Phòng Kế hoạch"
SID = ""  # Studio ID của Studio mẫu — đặt trong fixture `S` (ID sinh ngẫu nhiên)


def acct(P, username):
    return P.store.one("SELECT * FROM accounts WHERE username=?", (username,))


def member(P, st, username, role, email=None):
    a = P.password_account(username, email=email or f"{username}@example.org", name=username.title())
    P.store.exec("INSERT INTO memberships(studio_id, account_id, role, added_by, created_at) VALUES (?,?,?,?,?)",
                 (st["id"], a["id"], role, "t", P.clock()))
    return a


def seq(P):
    return P.store.one("SELECT roster_seq FROM studios")["roster_seq"]


def pushes(P):
    return P.admind.ops("realm.members_push")


def link_token(link):
    return link.rsplit("/", 1)[1]


@pytest.fixture
def S(P):
    global SID
    st = _ready(P)
    SID = st["id"]
    return st, acct(P, "lan.anh")


# ============================================================================ trang Thành viên
def test_members_page_owner_and_member_views(P, S):
    st, owner = S
    m = member(P, st, "binh", "member")
    r = P.c.get(f"/studios/{SID}/members")
    assert r.status_code == 200 and "Mời thành viên" in r.text and "Binh" in r.text and "Chuyển quyền sở hữu" in r.text
    P.svc.members.invite(owner, SID, target="khach@example.org", role="viewer", send=False)
    assert "khach@example.org" in P.c.get(f"/studios/{SID}/members").text
    # Thành viên: chỉ xem, không thấy địa chỉ người được mời (E19), nút mời khoá có lý do
    c2 = P.client()
    assert P.login("binh", c=c2).status_code == 303
    t = c2.get(f"/studios/{SID}/members").text
    assert "khach@example.org" not in t and "Có 1 lời mời đang chờ" in t
    assert 'aria-disabled="true"' in t and "Chỉ Quản trị hoặc Chủ Studio mới mời được" in t
    assert f"/members/{owner['id']}/role" not in t
    # người ngoài Studio: không thấy gì
    c3 = P.client()
    logged_in(P, "nguoi.ngoai", "x@example.org", c=c3)
    assert c3.get(f"/studios/{SID}/members").status_code == 403
    assert m


# ============================================================================ mời
def test_invite_by_email_mail_link_accept_exact_account(P, S):
    st, owner = S
    s0 = seq(P)
    r = P.post(f"/studios/{SID}/members/invite", {"target": "Binh@Example.org", "role": "member", "send": "1"})
    assert r.status_code == 200 and "Link mời — chỉ hiện một lần" in r.text
    link = re.search(r'p-reveal__value p-mono">([^<]+)<', r.text).group(1)
    assert link.startswith(ORIGIN + "/invite/")
    mail = P.mailer.sent[-1]
    assert mail["to"] == "binh@example.org" and link in mail["body"] and "Thành viên" in mail["body"]
    inv = P.store.one("SELECT * FROM invitations WHERE email='binh@example.org'")
    assert inv["exp"] - inv["created_at"] == 7 * 86400 and link_token(link) not in str(inv)
    assert seq(P) == s0  # lời mời không đổi sổ
    # mở link chưa đăng nhập → đăng nhập rồi quay lại
    c2 = P.client()
    r = c2.get(link_token(link) and f"/invite/{link_token(link)}")
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=%2Finvite%2F")
    b = logged_in(P, "binh", "binh@example.org", c=c2)
    r = c2.get(f"/invite/{link_token(link)}")
    assert r.status_code == 200 and "Nhận lời mời và vào Studio" in r.text
    r = c2.post(f"/invite/{link_token(link)}/accept", data={"csrf": P.csrf_of(r.text), "terms": "1"}, headers={"origin": ORIGIN})
    assert r.headers["location"] == f"/s/{SID}"
    assert P.svc.role_in(b["id"], st["id"]) == "member"
    assert seq(P) == s0 + 1 and pushes(P)[-1]["roster_seq"] == s0 + 1
    assert {m["account_id"] for m in pushes(P)[-1]["members"]} == {owner["id"], b["id"]}
    # link đã dùng
    assert c2.get(f"/invite/{link_token(link)}").status_code == 200  # "đã ở trong Studio"


def test_invite_wrong_account_masked_and_lockout(P, S):
    st, owner = S
    r = P.svc.members.invite(owner, SID, target="quynh@cchchn.vn", role="member", send=False)
    tok = link_token(r["link"])
    for i in range(5):
        c = P.client()
        logged_in(P, f"khac{i}", f"khac{i}@example.org", c=c)
        page = c.get(f"/invite/{tok}")
        assert page.status_code == 403
        if i < 4:
            assert "dành cho tài khoản khác" in page.text and "q•••@cchchn.vn" in page.text and "quynh@cchchn.vn" not in page.text
    assert "tạm khoá" in page.text
    # đúng tài khoản cũng bị khoá 1 giờ, sau đó mở được
    c = P.client()
    q = logged_in(P, "quynh", "quynh@cchchn.vn", c=c)
    assert c.get(f"/invite/{tok}").status_code == 403
    P.clock.t += 3601
    assert c.get(f"/invite/{tok}").status_code == 200
    assert P.svc.role_in(q["id"], st["id"]) is None  # mở link không làm gì
    assert P.store.one("SELECT COUNT(*) n FROM audit WHERE op='invite.wrong_account'")["n"] == 5


def test_invite_by_username(P, S):
    st, owner = S
    with pytest.raises(PortalError) as e:
        P.svc.members.invite(owner, SID, target="chua.co", role="member")
    assert e.value.code == "target" and "Chưa thấy tài khoản" in e.value.message
    hoa = P.password_account("lehoa", email=None, name="Lê Hoà")
    r = P.svc.members.invite(owner, SID, target="lehoa", role="viewer", send=True)
    assert r["invite"]["username"] == "lehoa" and r["mailed"] is False  # tài khoản cấp không email → chép link
    inv = P.svc.members.by_token(link_token(r["link"]))
    assert P.svc.members.check(hoa, inv) == "ok"
    P.svc.members.accept(hoa, inv)
    assert P.svc.role_in(hoa["id"], st["id"]) == "viewer"


def test_invite_errors_and_capacity_counts_pending(P, S):
    st, owner = S
    member(P, st, "binh", "member")
    with pytest.raises(PortalError) as e:
        P.svc.members.invite(owner, SID, target="binh@example.org", role="member")
    assert e.value.code == "member"
    with pytest.raises(PortalError) as e:
        P.svc.members.invite(owner, SID, target="sai-dang@", role="member")
    assert e.value.code == "target"
    with pytest.raises(PortalError) as e:
        P.svc.members.invite(owner, SID, target="x@example.org", role="owner")  # không mời làm chủ
    assert e.value.code == "forbidden"
    P.svc.members.invite(owner, SID, target="a@example.org", role="member")
    with pytest.raises(PortalError) as e:
        P.svc.members.invite(owner, SID, target="a@example.org", role="member")
    assert e.value.code == "dup"
    # giới hạn mặc định 5: 2 thành viên + 3 lời mời chờ = 5 → hết chỗ
    P.svc.members.invite(owner, SID, target="b@example.org", role="member")
    P.svc.members.invite(owner, SID, target="c@example.org", role="member")
    cap = P.svc.members.capacity(st)
    assert cap == {"max": 5, "members": 2, "pending": 3, "used": 5, "free": 0}
    with pytest.raises(PortalError) as e:
        P.svc.members.invite(owner, SID, target="d@example.org", role="member")
    assert e.value.code == "full"
    page = P.c.get(f"/studios/{SID}/members").text
    assert "Đã dùng hết 5/5 chỗ" in page and 'aria-disabled="true"' in page
    # thu hồi một lời mời → trả chỗ
    iid = P.store.one("SELECT id FROM invitations WHERE email='c@example.org'")["id"]
    r = P.post(f"/studios/{SID}/invites/{iid}/revoke", {}, csrf_from=f"/studios/{SID}/members")
    assert r.headers["location"].endswith("t=revoked")
    assert P.svc.members.capacity(st)["free"] == 1
    # hết hạn cũng trả chỗ
    P.clock.t += 7 * 86400 + 1
    assert P.svc.members.capacity(st)["pending"] == 0


def test_member_cannot_invite(P, S):
    st, _ = S
    b = member(P, st, "binh", "member")
    with pytest.raises(PortalError) as e:
        P.svc.members.invite(b, SID, target="x@example.org", role="viewer")
    assert e.value.code == "forbidden"
    c = P.client()
    P.login("binh", c=c)
    r = P.post(f"/studios/{SID}/members/invite", {"target": "x@example.org", "role": "viewer"}, c=c, csrf_from="/account")
    assert r.status_code == 403 and "Chưa mời được" in r.text  # POST bị server từ chối, trang hiện lý do
    assert P.store.one("SELECT COUNT(*) n FROM invitations")["n"] == 0


def test_resend_new_link_old_dies_and_daily_limit(P, S):
    st, owner = S
    r = P.svc.members.invite(owner, SID, target="a@example.org", role="member", send=False)
    old = link_token(r["link"])
    P.clock.t += 3 * 86400
    r2 = P.svc.members.resend_invite(owner, SID, r["invite"]["id"])
    assert link_token(r2["link"]) != old and P.svc.members.by_token(old) is None
    assert r2["invite"]["exp"] == P.clock() + 7 * 86400 and r2["invite"]["send_count"] == 2
    P.svc.members.resend_invite(owner, SID, r["invite"]["id"])
    P.svc.members.resend_invite(owner, SID, r["invite"]["id"])
    with pytest.raises(PortalError) as e:
        P.svc.members.resend_invite(owner, SID, r["invite"]["id"])
    assert e.value.code == "resend_limit"


def test_invite_expired_and_decline(P, S):
    st, owner = S
    r = P.svc.members.invite(owner, SID, target="a@example.org", role="member", send=False)
    a = P.password_account("aa", email="a@example.org")
    inv = P.svc.members.by_token(link_token(r["link"]))
    P.svc.members.decline(a, inv)
    assert P.svc.members.check(a, P.svc.members.by_token(link_token(r["link"]))) == "gone"
    assert P.svc.members.capacity(st)["pending"] == 0
    r = P.svc.members.invite(owner, SID, target="a@example.org", role="member", send=False)
    P.clock.t += 7 * 86400 + 5
    c = P.client()
    P.login("aa", c=c)
    page = c.get(f"/invite/{link_token(r['link'])}")
    assert page.status_code == 410 and "đã hết hạn" in page.text


def test_inviter_losing_manage_members_voids_their_invites(P, S):
    st, owner = S
    ad = member(P, st, "ngoc", "admin")
    r = P.svc.members.invite(ad, SID, target="vu@example.org", role="member", send=False)
    vu = P.password_account("vu", email="vu@example.org")
    res = P.svc.members.change_role(owner, SID, ad["id"], "member", expect="admin")
    assert res["invites_revoked"] == 1
    assert P.svc.members.check(vu, P.svc.members.by_token(link_token(r["link"]))) == "gone"
    # gỡ người mời cũng huỷ lời mời của họ
    ad2 = member(P, st, "duc", "admin")
    r2 = P.svc.members.invite(ad2, SID, target="vu2@example.org", role="member", send=False)
    P.svc.members.remove(owner, SID, ad2["id"], confirm=NAME)
    assert P.store.one("SELECT revoked_at FROM invitations WHERE id=?", (r2["invite"]["id"],))["revoked_at"] is not None


# ============================================================================ vai trò
def test_change_role_rules_single_owner(P, S):
    st, owner = S
    ad = member(P, st, "ngoc", "admin")
    b = member(P, st, "binh", "member")
    # chủ: đổi member ↔ admin ↔ viewer; không ai trao/gỡ owner
    with pytest.raises(PortalError) as e:
        P.svc.members.change_role(owner, SID, b["id"], "owner")
    assert e.value.code == "role"
    with pytest.raises(PortalError) as e:
        P.svc.members.change_role(ad, SID, owner["id"], "admin")
    assert e.value.code == "forbidden" and "Chuyển quyền sở hữu" in e.value.message
    with pytest.raises(PortalError) as e:
        P.svc.members.remove(ad, SID, owner["id"])
    assert e.value.code == "forbidden"
    # thành viên không đổi được ai
    with pytest.raises(PortalError) as e:
        P.svc.members.change_role(b, SID, ad["id"], "viewer")
    assert e.value.code == "forbidden"
    # quản trị đổi được thành viên
    s0 = seq(P)
    r = P.svc.members.change_role(ad, SID, b["id"], "viewer", expect="member")
    assert r["down"] and P.svc.role_in(b["id"], st["id"]) == "viewer"
    assert seq(P) == s0 + 1 and pushes(P)[-1]["roster_seq"] == s0 + 1
    assert P.admind.ops("realm.sessions_revoke")[-1] == {"studio_id": st["id"], "account_id": b["id"]}
    # nâng: không thu hồi phiên
    n_rev = len(P.admind.ops("realm.sessions_revoke"))
    P.svc.members.change_role(owner, SID, b["id"], "member")
    assert len(P.admind.ops("realm.sessions_revoke")) == n_rev
    # vai trò cũ (tab khác) → stale
    with pytest.raises(PortalError) as e:
        P.svc.members.change_role(owner, SID, b["id"], "admin", expect="viewer")
    assert e.value.code == "stale"
    # tự hạ = 2 bước
    with pytest.raises(PortalError) as e:
        P.svc.members.change_role(ad, SID, ad["id"], "member")
    assert e.value.code == "confirm"
    P.svc.members.change_role(ad, SID, ad["id"], "member", confirm=NAME)
    assert P.svc.role_in(ad["id"], st["id"]) == "member"


def test_role_change_via_web_and_notice(P, S):
    st, owner = S
    b = member(P, st, "binh", "member")
    path = f"/studios/{SID}/members/{b['id']}/role"
    page = P.c.get(path)
    assert page.status_code == 200 and 'name="role" value="admin"' in page.text and 'value="owner"' not in page.text
    r = P.post(path, {"role": "viewer", "expect": "member"})
    assert r.headers["location"].endswith("t=role")
    c = P.client()
    P.login("binh", c=c)
    n = c.get(f"/notice?code=demoted&studio={SID}")
    assert "vừa thay đổi" in n.text and "Người xem" in n.text


def test_last_owner_trigger_holds(P, S):
    st, owner = S
    with pytest.raises(sqlite3.IntegrityError):
        P.store.exec("UPDATE memberships SET role='admin' WHERE account_id=?", (owner["id"],))
    with pytest.raises(PortalError) as e:
        P.svc.members.leave(owner, SID, confirm=NAME)
    assert e.value.code == "owner"
    page = P.c.get(f"/studios/{SID}/leave").text
    assert "Chủ Studio duy nhất" in page and 'aria-disabled="true"' in page


# ============================================================================ gỡ / rời
def test_remove_member_and_admin_two_step_notice(P, S):
    st, owner = S
    b = member(P, st, "binh", "member")
    ad = member(P, st, "ngoc", "admin")
    s0 = seq(P)
    r = P.post(f"/studios/{SID}/members/{b['id']}/remove", {"expect": "member"})
    assert r.headers["location"].endswith("t=removed")
    assert P.svc.role_in(b["id"], st["id"]) is None and seq(P) == s0 + 1
    assert b["id"] not in {m["account_id"] for m in pushes(P)[-1]["members"]}
    assert P.admind.ops("realm.sessions_revoke")[-1]["account_id"] == b["id"]
    # người bị gỡ: vào Studio → trang thông báo nêu người gỡ (tra từ DB)
    c = P.client()
    P.login("binh", c=c)
    r = c.get(f"/s/{SID}")
    assert r.status_code == 303 and r.headers["location"].startswith("/notice?")
    n = c.get(r.headers["location"]).text
    assert "Bạn không còn ở trong Phòng Kế hoạch" in n and "Lê Lan Anh" in n and "Chủ Studio" in n
    # URL giả không đổi được người gỡ
    assert "Kẻ Giả" not in c.get(f"/notice?code=removed&studio={SID}&by=Kẻ+Giả").text
    # gỡ Quản trị = 2 bước
    path = f"/studios/{SID}/members/{ad['id']}/remove"
    assert "Bước 2/2" in P.c.get(path).text
    r = P.post(path, {"expect": "admin", "confirm": "sai"})
    assert r.status_code == 400 and P.svc.role_in(ad["id"], st["id"]) == "admin"
    r = P.post(path, {"expect": "admin", "confirm": NAME})
    assert r.status_code == 303 and P.svc.role_in(ad["id"], st["id"]) is None


def test_leave_two_step(P, S):
    st, _ = S
    b = member(P, st, "binh", "member")
    c = P.client()
    P.login("binh", c=c)
    r = P.post(f"/studios/{SID}/leave", {"confirm": "nhầm"}, c=c)
    assert r.status_code == 400 and P.svc.role_in(b["id"], st["id"]) == "member"
    # xác nhận bằng TÊN Studio: địa chỉ/ID cũ không còn là chữ xác nhận
    for wrong in ("phong-ke-hoach", st["id"], ""):
        assert P.post(f"/studios/{SID}/leave", {"confirm": wrong}, c=c).status_code == 400
    assert P.svc.role_in(b["id"], st["id"]) == "member"
    # không phân biệt hoa/thường, khoảng trắng thừa
    r = P.post(f"/studios/{SID}/leave", {"confirm": "  phòng   KẾ hoạch "}, c=c)
    assert r.headers["location"] == "/start?choose=1&left=1" and P.svc.role_in(b["id"], st["id"]) is None
    assert P.admind.ops("realm.sessions_revoke")[-1]["account_id"] == b["id"]


def test_roster_push_failure_keeps_change_and_seq_increases(P, S):
    from cfharness.admind.client import AdmindUnavailable

    st, owner = S
    b = member(P, st, "binh", "member")
    P.admind.fail["realm.members_push"] = AdmindUnavailable("down")
    P.svc.members.change_role(owner, SID, b["id"], "admin")
    s1 = seq(P)
    del P.admind.fail["realm.members_push"]
    P.svc.members.change_role(owner, SID, b["id"], "member")
    assert seq(P) == s1 + 1 and pushes(P)[-1]["roster_seq"] == s1 + 1
    seqs = [p["roster_seq"] for p in pushes(P)]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)


# ============================================================================ chuyển quyền sở hữu
def test_transfer_ownership_flow(P, S):
    st, owner = S
    b = member(P, st, "binh", "admin")
    # bước 1 → bước 2 → gõ địa chỉ
    r = P.post(f"/studios/{SID}/transfer", {"step": "1", "to": b["id"], "keep": "member"})
    assert r.status_code == 200 and "Bước 2/2" in r.text
    r = P.post(f"/studios/{SID}/transfer", {"step": "2", "to": b["id"], "keep": "member", "confirm": "sai"})
    assert r.status_code == 400
    r = P.post(f"/studios/{SID}/transfer", {"step": "2", "to": b["id"], "keep": "member", "confirm": NAME})
    assert r.headers["location"].endswith("t=sent")
    t = P.store.one("SELECT * FROM ownership_transfers")
    assert t["exp"] - t["created_at"] == 7 * 86400
    assert P.svc.role_in(owner["id"], st["id"]) == "owner"  # chưa đổi tới khi người nhận đồng ý
    assert P.mailer.sent[-1]["to"] == "binh@example.org"
    # người nhận thấy ở /start + nhận
    c = P.client()
    P.login("binh", c=c)
    assert "Đề nghị nhận quyền sở hữu" in c.get("/start").text
    page = c.get(f"/transfers/{t['id']}")
    assert page.status_code == 200 and "Nhận quyền sở hữu" in page.text
    s0 = seq(P)
    r = c.post(f"/transfers/{t['id']}/accept", data={"csrf": P.csrf_of(page.text)}, headers={"origin": ORIGIN})
    assert r.headers["location"] == f"/studios/{SID}/members?t=owner"
    st2 = P.store.one("SELECT * FROM studios")
    assert st2["owner_account_id"] == b["id"] and P.svc.role_in(b["id"], st["id"]) == "owner"
    assert P.svc.role_in(owner["id"], st["id"]) == "member"
    assert P.store.one("SELECT COUNT(*) n FROM memberships WHERE role='owner'")["n"] == 1
    assert seq(P) == s0 + 1 and [m for m in pushes(P)[-1]["members"] if m["role"] == "owner"] == [
        {"account_id": b["id"], "role": "owner", "name": "Binh", "email": "binh@example.org"}]
    assert P.admind.ops("realm.sessions_revoke")[-1]["account_id"] == owner["id"]
    # chủ cũ giờ tạo được Studio riêng
    assert P.svc.can_own_more(owner["id"])


def test_transfer_blocked_when_recipient_owns_studio_and_rechecked(P, S):
    st, owner = S
    b = member(P, st, "binh", "member")
    P.store.exec("INSERT INTO studios(id, name, owner_account_id, owner_slot, state, created_at) VALUES "
                 "('st_khackhackh','Khác',?,0,'ready',?)", (b["id"], P.clock()))
    with pytest.raises(PortalError) as e:
        P.svc.members.transfer_start(owner, SID, b["id"], keep="admin", confirm=NAME)
    assert e.value.code == "own_limit" and "Khác" in e.value.message
    page = P.c.get(f"/studios/{SID}/transfer").text
    assert "đang sở hữu Studio “Khác”" in page and "disabled" in page
    # đề nghị trước, người nhận tạo Studio sau → nhận bị từ chối (OWN-LIMIT lúc nhận)
    P.store.exec("DELETE FROM studios WHERE id='st_khackhackh'")
    t = P.svc.members.transfer_start(owner, SID, b["id"], keep="admin", confirm=NAME)
    P.store.exec("INSERT INTO studios(id, name, owner_account_id, owner_slot, state, created_at) VALUES "
                 "('st_khackhackh','Khác',?,0,'ready',?)", (b["id"], P.clock()))
    with pytest.raises(PortalError) as e:
        P.svc.members.transfer_accept(b, t["id"])
    assert e.value.code == "own_limit"
    assert P.store.one("SELECT owner_account_id FROM studios WHERE id=?", (st["id"],))["owner_account_id"] == owner["id"]


def test_transfer_expiry_decline_cancel_and_recipient_removed(P, S):
    st, owner = S
    b = member(P, st, "binh", "member")
    t = P.svc.members.transfer_start(owner, SID, b["id"], keep="leave", confirm=NAME)
    with pytest.raises(PortalError) as e:
        P.svc.members.transfer_start(owner, SID, b["id"], keep="leave", confirm=NAME)
    assert e.value.code == "pending"
    P.svc.members.transfer_decline(b, t["id"])
    assert P.svc.members.open_transfer(st["id"]) is None
    t = P.svc.members.transfer_start(owner, SID, b["id"], keep="leave", confirm=NAME)
    P.svc.members.transfer_cancel(owner, SID)
    assert P.svc.members.transfer_for(b, t["id"]) is None
    t = P.svc.members.transfer_start(owner, SID, b["id"], keep="leave", confirm=NAME)
    P.clock.t += 7 * 86400 + 1
    assert P.svc.members.transfer_for(b, t["id"]) is None
    t = P.svc.members.transfer_start(owner, SID, b["id"], keep="leave", confirm=NAME)
    P.svc.members.remove(owner, SID, b["id"])
    assert P.store.one("SELECT end_code FROM ownership_transfers WHERE id=?", (t["id"],))["end_code"] == "recipient_gone"
    # chỉ chủ chuyển được
    ad = member(P, st, "ngoc", "admin")
    with pytest.raises(PortalError) as e:
        P.svc.members.transfer_start(ad, SID, owner["id"], keep="admin", confirm=NAME)
    assert e.value.code == "forbidden"


def test_transfer_keep_leave_removes_old_owner(P, S):
    st, owner = S
    b = member(P, st, "binh", "member")
    t = P.svc.members.transfer_start(owner, SID, b["id"], keep="leave", confirm=NAME)
    P.svc.members.transfer_accept(b, t["id"])
    assert P.svc.role_in(owner["id"], st["id"]) is None and P.svc.role_in(b["id"], st["id"]) == "owner"


def test_audit_chain_records_member_ops(P, S):
    st, owner = S
    b = member(P, st, "binh", "member")
    P.svc.members.invite(owner, SID, target="a@example.org", role="member", send=False)
    P.svc.members.change_role(owner, SID, b["id"], "viewer")
    P.svc.members.remove(owner, SID, b["id"])
    ops = {r["op"] for r in P.store.all("SELECT op FROM audit")}
    assert {"invite.create", "member.role", "member.remove"} <= ops
    assert P.store.audit_verify()["ok"]
    assert "token" not in str(P.store.all("SELECT params FROM audit WHERE op='invite.create'"))


def test_failed_or_asleep_roster_push_is_retried_by_tick(P, S):
    """Review S6b: gỡ/hạ thành viên lúc đẩy sổ lỗi hoặc Studio đang ngủ → `tick` đẩy lại bản mới nhất (không thì người bị gỡ giữ vai trò cũ
    trong hub qua Telegram/Slack)."""
    from cfharness.admind.client import AdmindUnavailable

    st, owner = S
    b = member(P, st, "binh", "admin")
    c = member(P, st, "chi", "member")
    P.svc.tick()  # đồng bộ sẵn
    P.admind.fail["realm.members_push"] = AdmindUnavailable("down")
    P.svc.members.remove(owner, SID, b["id"], confirm=NAME)
    del P.admind.fail["realm.members_push"]
    n0 = len(pushes(P))
    P.svc.tick()
    assert len(pushes(P)) == n0 + 1
    last = pushes(P)[-1]
    assert last["roster_seq"] == seq(P) and b["id"] not in {m["account_id"] for m in last["members"]}
    P.svc.tick()
    assert len(pushes(P)) == n0 + 1  # đã khớp → không đẩy lại
    # Studio đang ngủ lúc hạ vai trò → thức dậy (ready) → tick đẩy
    P.store.exec("UPDATE studios SET state='sleeping' WHERE id=?", (st["id"],))
    P.svc.members.change_role(owner, SID, c["id"], "viewer", confirm=NAME)
    n1 = len(pushes(P))
    P.store.exec("UPDATE studios SET state='ready' WHERE id=?", (st["id"],))
    P.svc.tick()
    assert len(pushes(P)) == n1 + 1 and pushes(P)[-1]["roster_seq"] == seq(P)
    assert {m["account_id"]: m["role"] for m in pushes(P)[-1]["members"]}[c["id"]] == "viewer"
