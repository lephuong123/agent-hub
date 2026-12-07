"""S6b/S7 plan-studio-portal: op `realm.*` cho trang Admin (admind/ops_realm_admin.py) — ESTOP của hệ (chỉ gỡ cờ mình bật), kho Claude
theo hệ, hạ tầng chỉ đọc, nhập hub cũ + bật/tắt đăng nhập qua cổng. Runner/máy GIẢ — không sudo/launchctl/cloudflared thật."""

from __future__ import annotations

import json

from cfharness import admin_control as AC
from cfharness.realm.ids import os_user_for
from cfharness.realm.keys import key_id

from test_realm_admind import SID, SID2, _studio, env, realm_root  # noqa: F401 — fixture dùng chung

TOKEN = "sk-ant-oat01-" + "a" * 60


def test_realm_estop_own_flags_only(env):
    _studio(env, "tt")
    _studio(env, "cc", SID2)
    tt_user, cc_user = os_user_for(SID), os_user_for(SID2)
    assert env.rok("tt", "realm.estop_on", {"scope": "realm", "reason_code": "maintenance"})["studios"] == 1
    users = {f["user"] for f in AC.list_flags()}
    assert tt_user in users and cc_user not in users
    # hệ cc không gỡ được cờ của tt
    assert env.rok("cc", "realm.estop_off", {"scope": "realm"})["studios"] == 0
    assert tt_user in {f["user"] for f in AC.list_flags()}
    st = env.rok("tt", "realm.estop_status")
    assert st["realm"]["own"] == 1 and st["machine"]["on"] is False
    assert env.rok("cc", "realm.estop_status")["realm"]["own"] == 0
    assert env.rok("tt", "realm.estop_off", {"scope": "realm"})["studios"] == 1
    assert not AC.list_flags()
    # ESTOP toàn máy do SAC bật → hệ không gỡ được
    AC.set_flag(True, None, reason_code="security", by="boss")
    assert env.rerr("tt", "realm.estop_off", {"scope": "machine"}) == "forbidden"
    AC.set_flag(False, None)
    # do hệ tt bật → tt gỡ được, cc thì không
    env.rok("tt", "realm.estop_on", {"scope": "machine", "reason_code": "incident"})
    m = env.rok("cc", "realm.estop_status")["machine"]
    assert m["on"] is True and m["mine"] is False and env.rok("tt", "realm.estop_status")["machine"]["mine"] is True
    assert env.rerr("cc", "realm.estop_off", {"scope": "machine"}) == "forbidden"
    env.rok("tt", "realm.estop_off", {"scope": "machine"})
    assert not AC.list_flags()
    assert env.rerr("tt", "realm.estop_on", {"scope": "realm", "reason_code": "bogus"}) == "invalid"


def test_realm_claude_store_isolated(env):
    m, cf, r = env.fakes
    _studio(env, "tt")
    _studio(env, "cc", SID2)
    ref_tt, ref_cc = SID, SID2
    a = env.rok("tt", "realm.claude_add", {"name": "acc-tt", "token": TOKEN})["id"]
    lst = env.rok("tt", "realm.claude_list")
    assert [x["id"] for x in lst] == [a] and TOKEN not in json.dumps(lst)
    assert env.rok("cc", "realm.claude_list") == []
    assert env.rerr("cc", "realm.claude_assign", {"studio_id": ref_cc, "account_id": a}) == "not_found"
    assert env.rerr("tt", "realm.claude_assign", {"studio_id": ref_cc, "account_id": a}) == "forbidden"
    assert env.rok("tt", "realm.claude_assign", {"studio_id": ref_tt, "account_id": a}) == {"studio_id": ref_tt, "account_id": a}
    assert all(TOKEN not in " ".join(a) for a, _ in r.calls)  # token không bao giờ ở argv (chỉ stdin)
    assert any(s and TOKEN in s for _, s in r.calls)
    assert env.rok("tt", "realm.claude_list")[0]["studio_ids"] == [ref_tt]
    assert env.rerr("cc", "realm.claude_unassign", {"studio_id": ref_tt}) == "forbidden"
    assert env.rok("tt", "realm.claude_unassign", {"studio_id": ref_tt})["studio_id"] == ref_tt
    assert r.ran("secret rm CLAUDE_CODE_OAUTH_TOKEN")
    assert env.rok("tt", "realm.claude_list")[0]["studio_ids"] == []
    assert env.rerr("tt", "realm.claude_add", {"name": "bad", "token": "short"}) == "invalid"


def test_realm_infra_read_only_plan(env):
    m, cf, r = env.fakes
    _studio(env, "tt")
    n = len(r.calls)
    out = env.rok("tt", "realm.infra")
    assert out["zone"] == "example.com" and out["ingress_ok"] is True
    # Studio mới không có tên miền riêng → không nằm trong danh sách hostname cần chuyển; phiên bản vẫn đếm
    assert out["hosts"] == [] and out["to_move"] == 0 and sum(out["versions"].values()) == 1
    assert len(r.calls) == n  # chỉ đọc — không chạy lệnh nào
    assert "cchc.vn" not in json.dumps(out)


def test_realm_import_scan_and_portal_enable(env, realm_root):  # noqa: F811
    m, cf, r = env.fakes
    db = env.state.db
    zid = db.one("SELECT id FROM zones WHERE name='example.com'")["id"]
    db.exec("INSERT INTO hub_users(id, host_id, os_user, full_name, email, state, created_at) VALUES "
            "('u_00000000000000b1', ?, 'cuhub', 'Cũ Hub', 'Old@Ex.com', 'active', 0)", (db.host_id,))
    db.exec("INSERT INTO hubs(id, host_id, user_id, web_port, mcp_port) VALUES ('hub_b', ?, 'u_00000000000000b1', 8731, 8732)", (db.host_id,))
    db.exec("INSERT INTO domains(id, host_id, hub_user_id, zone_id, sub, kind, state, created_at) VALUES "
            "('d_00000000000000b1', ?, 'u_00000000000000b1', ?, 'cuhub', 'hub', 'healthy', 0)", (db.host_id, zid))
    scan = env.rok("tt", "realm.import_scan")
    assert [s["os_user"] for s in scan] == ["cuhub"] and scan[0]["email"] == "old@ex.com"
    assert env.rok("cc", "realm.import_scan") == []
    assert scan[0]["host"] == "cuhub.example.com"
    assert env.rerr("tt", "realm.portal_enable", {"studio_id": SID}) == "forbidden"  # chưa nhập → chưa có Studio ID
    env.rok("tt", "realm.import_existing", {"os_user": "cuhub", "studio_id": SID})
    assert env.rok("tt", "realm.import_scan") == []
    out = env.rok("tt", "realm.portal_enable", {"studio_id": SID})
    pub = (realm_root / "data" / "tt" / "handoff.pub").read_text().strip()
    assert out["kid"] == key_id(pub)
    assert r.ran("config set web.login_mode portal") and r.ran(f"config set web.portal.pubkey {pub}")
    # PR4: hub nhập chuyển sang địa chỉ st-<id> (TÍNH từ ID) + web.portal.studio_id (claim `sid`); public_origin TRƯỚC studio_id
    # (hub kiểm chéo nhãn host), login_mode SAU CÙNG; trả web_port cho router
    origin = "https://st-" + SID[3:] + ".example.com"
    assert out["origin"] == origin and out["web_port"] == 8731
    calls = [" ".join(a) for a, _ in r.calls if " config set web." in " ".join(a)]
    idx = {k: next(i for i, c in enumerate(calls) if f"config set {k} " in c) for k in
           ("web.public_origin", "web.portal.studio_id", "web.portal.pubkey", "web.login_mode")}
    assert idx["web.public_origin"] < idx["web.portal.studio_id"] < idx["web.login_mode"] and idx["web.portal.pubkey"] < idx["web.login_mode"]
    assert r.ran(f"config set web.public_origin {origin}") and r.ran(f"config set web.portal.studio_id {SID}")
    assert env.rerr("cc", "realm.portal_disable", {"studio_id": SID}) == "forbidden"
    assert env.rok("tt", "realm.portal_disable", {"studio_id": SID})["login_mode"] == "local"
    assert r.ran("config set web.login_mode local")


def test_realm_import_relink_stranded_hub(env):  # noqa: F811
    """Hub nhập vào hệ TRƯỚC định tuyến theo ID (realm có, studio_id NULL — trigger v7 không đụng hàng cũ): `import_scan` liệt kê
    `relink: true` + hub_id; `import_existing` nối lại Studio ID sẵn có của portal (không cần tên miền cũ còn trong sac.db)."""
    db = env.state.db
    db.exec("DROP TRIGGER hub_users_realm_sid_ins")  # mô phỏng hàng cũ trước v7
    db.exec("INSERT INTO hub_users(id, host_id, os_user, full_name, email, state, realm, created_at) VALUES "
            "('u_00000000000000c1', ?, 'kethub', 'Hub Kẹt', 'Ket@Ex.com', 'active', 'tt', 0)", (db.host_id,))
    db.exec("INSERT INTO hubs(id, host_id, user_id, web_port, mcp_port, realm) VALUES ('hub_c', ?, 'u_00000000000000c1', 8741, 8742, 'tt')",
            (db.host_id,))
    assert env.rerr("tt", "realm.studio_get", {"studio_id": SID}) == "forbidden"  # kẹt: không op realm.* nào tới được
    scan = env.rok("tt", "realm.import_scan")
    assert [(s["os_user"], s.get("relink")) for s in scan] == [("kethub", True)]
    assert scan[0]["email"] == "ket@ex.com" and len(scan[0]["hub_id"]) == 16
    assert env.rok("cc", "realm.import_scan") == []  # hệ khác không thấy
    assert env.rerr("cc", "realm.import_existing", {"os_user": "kethub", "studio_id": SID}) == "forbidden"
    out = env.rok("tt", "realm.import_existing", {"os_user": "kethub", "studio_id": SID})
    assert out["studio_id"] == SID and out["host"] == ""
    assert db.one("SELECT studio_id FROM hub_users WHERE id='u_00000000000000c1'")["studio_id"] == SID
    assert env.rok("tt", "realm.import_scan") == []
    assert env.rok("tt", "realm.studio_get", {"studio_id": SID})["state"] == "active"
