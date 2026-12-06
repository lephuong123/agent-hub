"""S1 plan-studio-portal: op `realm.*` của admind — chỉ user dịch vụ đúng hệ, chỉ trên hub đúng hệ; job tạo Studio (bản cài chung,
user macOS theo Studio ID, nhóm hệ, cổng trong dải hệ, tunnel riêng hệ, không TOTP). Runner/Cloudflare/máy GIẢ — không sudo/launchctl thật."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from cfharness.admind.dispatch import Peer
from cfharness.admind.runner import Result
from cfharness.realm import config as RC
from cfharness.realm import install as RI
from cfharness.realm.ids import os_user_for
from cfharness.realm.keys import ensure_handoff_key, key_id
from cfharness.realm.paths import RealmPaths

from admind_fakes import INGRESS, install_fakes
from admind_helpers import SAC_UID, make_env

TT_UID, CC_UID = 601, 602
TT_TUN = "11111111-1111-4111-8111-111111111111"
CC_TUN = "22222222-2222-4222-8222-222222222222"
SID = "st_abcdefgh23"
SID2 = "st_zyxwvuts76"


def realm_yaml(rid: str, zone: str, tun: str, lo: int, hi: int, portal: int, uid: int, **extra: object) -> str:
    lim = extra.pop("limits", "{max_studios: 50}")
    return (f"id: {rid}\nzone: {zone}\ndisplay_name: Hệ {rid}\ntunnel_id: {tun}\nport_range: [{lo}, {hi}]\nportal_port: {portal}\n"
            f"service_uid: {uid}\nlimits: {lim}\n")


@pytest.fixture
def realm_root(tmp_path, monkeypatch):
    root = tmp_path / "realm"
    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(root))
    (root / "etc" / "realms").mkdir(parents=True)
    return root


def write_realms(root: Path, **over: str) -> dict[str, RC.RealmConfig]:
    (root / "etc" / "realms" / "tt.yml").write_text(over.get("tt") or realm_yaml("tt", "example.com", TT_TUN, 8800, 8899, 8702, 413),
                                                     encoding="utf-8")
    (root / "etc" / "realms" / "cc.yml").write_text(over.get("cc") or realm_yaml("cc", "cchc.vn", CC_TUN, 8900, 8999, 8703, 414),
                                                     encoding="utf-8")
    cfgs = RC.load_all()
    for c in cfgs.values():
        Path(c.ingress_path).parent.mkdir(parents=True, exist_ok=True)
        Path(c.ingress_path).write_text(RI.ingress_template(c), encoding="utf-8")
        ensure_handoff_key(RealmPaths.of(c.id))
    return cfgs


@pytest.fixture
def env(tmp_path, monkeypatch, realm_root):
    e = make_env(tmp_path, monkeypatch)
    for d in ("control", "admin-log", "status", "audit", "report"):
        (tmp_path / "shared" / d).mkdir(parents=True)
    e.fakes = install_fakes(e, tmp_path)
    m, cf, r = e.fakes
    e.state.extra["launchd_dir"] = str(tmp_path / "LaunchDaemons")
    (tmp_path / "LaunchDaemons").mkdir()
    e.state.extra["fake_fs"] = True

    def addu(argv):
        m.existing.add(argv[2])
        return Result(0, "", "")

    r.on(lambda a: a[:2] == ["sysadminctl", "-addUser"], addu)
    r.on("--version", Result(0, "cfharness 0.2.45\n", ""))
    r.on("dseditgroup -o checkmember", Result(1, "", "no"))
    e.realms = write_realms(realm_root)
    e.state.extra["realms"] = e.realms
    e.disp.realm_uids = {TT_UID: "tt", CC_UID: "cc"}
    e.make_admin("boss")
    e.ok("zone.add", {"name": "example.com"}, as_="boss")
    e.ok("zone.add", {"name": "cchc.vn"}, as_="boss")

    def rcall(realm: str, op: str, params: dict | None = None) -> dict:
        uid = {"tt": TT_UID, "cc": CC_UID}[realm]
        return e.disp.handle({"op": op, "params": params or {}}, Peer(uid=uid))

    def rok(realm: str, op: str, params: dict | None = None):
        res = rcall(realm, op, params)
        assert res["ok"], res
        return res["result"]

    def rerr(realm: str, op: str, params: dict | None = None) -> str:
        res = rcall(realm, op, params)
        assert not res["ok"], res
        return res["error"]["code"]

    e.rcall, e.rok, e.rerr = rcall, rok, rerr
    yield e
    e.state.db.close()


def _studio(env, realm="tt", sid=SID, slug="lamlinh"):
    out = env.rok(realm, "realm.studio_create", {"studio_id": sid, "slug": slug, "name": "Studio của Lâm Linh"})
    j = env.state.jobs.get(out["job_id"])
    assert j["state"] == "succeeded", json.dumps(j, ensure_ascii=False)[:3000]
    return out


# ============================================================================ nguồn gọi
def test_sac_db_migration_has_realm_columns(env):
    cols = {r["name"] for r in env.state.db.all("PRAGMA table_info(hubs)")}
    ucols = {r["name"] for r in env.state.db.all("PRAGMA table_info(hub_users)")}
    assert "realm" in cols and {"realm", "studio_id"} <= ucols
    assert env.state.db.version() >= 5


def test_realm_ops_only_from_realm_service_uid(env):
    p = {"studio_id": SID, "slug": "lamlinh", "name": "X"}
    # SAC có phiên Super Admin, root, uid lạ: đều bị từ chối — op realm.* KHÔNG dành cho họ
    assert env.err("realm.studio_create", p, as_="boss") == "forbidden"
    assert env.err("realm.machine_stats", {}, root=True) == "forbidden"
    assert env.disp.handle({"op": "realm.machine_stats"}, Peer(uid=999))["error"]["code"] == "forbidden"
    # user dịch vụ của hệ KHÔNG gọi được op khác (kể cả op công khai / đọc)
    for op in ("sys.ping", "user.list", "zone.list", "sys.bootstrap", "user.create"):
        assert env.rerr("tt", op, {}) == "forbidden", op
    assert not env.state.db.one("SELECT id FROM hub_users WHERE realm IS NOT NULL")
    rows = env.state.audit.search(op_prefix="realm.")
    assert any(r["outcome"] == "denied" for r in rows)
    rows = env.state.audit.search(op_prefix="user.list")
    assert any(r["actor_id"] == "realm:tt" and r["outcome"] == "denied" for r in rows)


def test_realm_without_config_rejected(env):
    env.disp.realm_uids[777] = "zz"
    r = env.disp.handle({"op": "realm.machine_stats"}, Peer(uid=777))
    assert r["error"]["code"] == "forbidden"


# ============================================================================ tạo Studio
def test_studio_create_full_job(env, realm_root):
    m, cf, r = env.fakes
    out = _studio(env)
    os_user = os_user_for(SID)
    assert os_user == "sabcdefgh23"
    u = env.state.db.one("SELECT * FROM hub_users WHERE id=?", (out["hub_ref"],))
    h = env.state.db.one("SELECT * FROM hubs WHERE user_id=?", (out["hub_ref"],))
    assert u["os_user"] == os_user and u["realm"] == "tt" and u["studio_id"] == SID and u["state"] == "active"
    assert h["realm"] == "tt" and 8800 <= h["web_port"] <= 8899 and 8800 <= h["mcp_port"] <= 8899
    assert out["fqdn"] == "lamlinh.example.com"
    j = env.state.jobs.get(out["job_id"])
    names = [s["name"] for s in j["steps"]]
    assert "totp" not in names and "claude_token" not in names and "install" not in names
    assert names[:3] == ["os_user", "realm_group", "shared_install"]
    calls = [" ".join(a) for a, _ in r.calls]
    # không cài theo user (uv/claude) — bản cài chung /opt/cfharness
    assert not any("uv tool install" in c or "claude.ai/install" in c or "astral.sh" in c for c in calls)
    assert any(f"/bin/ln -sfn /opt/cfharness/bin/cfharness /Users/{os_user}/.local/bin/cfharness" in c for c in calls)
    assert r.ran(f"dseditgroup -o edit -a {os_user} -t user cfh-realm-tt")
    assert not r.ran("web totp enroll")
    # đăng nhập qua cổng của hệ + khoá công khai của hệ + AI local
    pub = (realm_root / "data" / "tt" / "handoff.pub").read_text().strip()
    assert r.ran("config set web.login_mode portal") and r.ran(f"config set web.portal.pubkey {pub}")
    # hợp đồng S2: chỉ web.portal.{realm, origin, pubkey}; iss = mã hệ; login_mode đặt SAU khoá
    assert r.ran("config set web.portal.realm tt") and r.ran("config set web.portal.origin https://hub.example.com")
    assert not r.ran("config set web.portal.kid") and not r.ran("config set web.portal.issuer")
    order = [c for c in calls if " config set web." in c or "config set web." in c]
    assert [i for i, c in enumerate(order) if "web.login_mode" in c][0] > [i for i, c in enumerate(order) if "web.portal.pubkey" in c][0]
    # AI local mặc định (plan §5.7): Ollama + provider ollama, việc nền không bao giờ sang cloud, quota_invert tắt
    assert r.ran("config set runtime.default_provider ollama") and r.ran("config set runtime.ollama.enabled true")
    assert r.ran("config set runtime.ollama.quota_invert false") and r.ran("config set learning.graph_extract false")
    assert r.ran("config set curation.enabled false")
    assert r.ran("config set web.public_origin https://lamlinh.example.com")
    # tunnel RIÊNG của hệ: CNAME → tunnel tt, ingress của hệ tt, kickstart nhãn của hệ; tunnel chung không đổi
    assert ("cname", ("zid1", "lamlinh.example.com", f"{TT_TUN}.cfargotunnel.com")) in cf.calls
    tt_ing = Path(env.realms["tt"].ingress_path).read_text()
    assert "lamlinh.example.com" in tt_ing and f"http://127.0.0.1:{h['web_port']}" in tt_ing
    assert Path(env.state.db.get_setting("cf.ingress_path")).read_text() == INGRESS  # tunnel chung không bị đụng
    assert "lamlinh" not in Path(env.realms["cc"].ingress_path).read_text()
    assert r.ran("launchctl kickstart -k system/com.cfharness.tunnel.tt")
    # LaunchDaemon chạy bản cài chung
    ld = Path(env.state.extra["launchd_dir"])
    import plistlib

    pl = plistlib.loads((ld / f"com.cfharness.web.{os_user}.plist").read_bytes())
    assert pl["ProgramArguments"][0] == "/opt/cfharness/bin/cfharness" and pl["UserName"] == os_user
    # audit: actor = realm:tt, không có khoá riêng
    rows = env.state.audit.search(op_prefix="realm.studio_create")
    assert rows and rows[0]["actor_id"] == "realm:tt" and rows[0]["outcome"] == "ok"
    priv = (realm_root / "data" / "tt" / "vault" / "handoff.ed25519").read_text()
    dump = json.dumps(env.state.db.all("SELECT * FROM audit")) + json.dumps(env.state.db.all("SELECT * FROM jobs"))
    assert priv not in dump


def test_studio_create_validation(env):
    base = {"studio_id": SID, "name": "X"}
    assert env.rerr("tt", "realm.studio_create", {**base, "studio_id": "st_ABC", "slug": "abc"}) == "invalid"
    assert env.rerr("tt", "realm.studio_create", {**base, "slug": "hub"}) == "invalid"      # host cổng của hệ
    assert env.rerr("tt", "realm.studio_create", {**base, "slug": "www"}) == "invalid"
    assert env.rerr("tt", "realm.studio_create", {**base, "slug": "-ab"}) == "invalid"
    assert env.rerr("tt", "realm.studio_create", {**base, "slug": "xn--ab"}) == "invalid"
    assert env.rerr("tt", "realm.studio_create", {**base, "slug": "lamlinh", "extra": 1}) == "invalid"


def test_studio_create_conflicts(env, realm_root):
    _studio(env)
    assert env.rerr("tt", "realm.studio_create", {"studio_id": SID2, "slug": "lamlinh", "name": "X"}) == "conflict"  # slug trùng
    assert env.rerr("tt", "realm.studio_create", {"studio_id": SID, "slug": "khac", "name": "X"}) == "conflict"       # Studio ID trùng
    # zone của hệ chưa khai trong SAC
    env.state.db.exec("UPDATE zones SET cf_zone_id=NULL WHERE name='cchc.vn'")
    assert env.rerr("cc", "realm.studio_create", {"studio_id": SID2, "slug": "vanha", "name": "X"}) == "conflict"
    env.state.db.exec("UPDATE zones SET cf_zone_id='zid2' WHERE name='cchc.vn'")
    # hệ chưa có khoá ký
    (realm_root / "data" / "cc" / "handoff.pub").unlink()
    assert env.rerr("cc", "realm.studio_create", {"studio_id": SID2, "slug": "vanha", "name": "X"}) == "conflict"


def test_studio_limits(env, realm_root):
    write_realms(realm_root, tt=realm_yaml("tt", "example.com", TT_TUN, 8800, 8899, 8702, 413, limits="{max_studios: 1}"))
    env.state.extra["realms"] = env.realms = RC.load_all()
    _studio(env)
    r = env.rcall("tt", "realm.studio_create", {"studio_id": SID2, "slug": "khac", "name": "X"})
    assert r["error"]["code"] == "conflict" and r["error"]["data"]["reason"] == "realm_full"
    env.state.db.set_setting("machine.max_studios", 1)
    r = env.rcall("cc", "realm.studio_create", {"studio_id": SID2, "slug": "vanha", "name": "X"})
    assert r["error"]["code"] == "conflict" and r["error"]["data"]["reason"] == "machine_full"


def test_ports_stay_in_realm_range(env):
    a = _studio(env, "tt", SID, "lamlinh")
    b = _studio(env, "cc", SID2, "vanha")
    pa = env.state.db.one("SELECT web_port, mcp_port FROM hubs WHERE user_id=?", (a["hub_ref"],))
    pb = env.state.db.one("SELECT web_port, mcp_port FROM hubs WHERE user_id=?", (b["hub_ref"],))
    assert 8800 <= pa["web_port"] < 8900 and 8900 <= pb["web_port"] <= 8999
    assert ("cname", ("zid2", "vanha.cchc.vn", f"{CC_TUN}.cfargotunnel.com")) in env.fakes[1].calls
    assert "vanha.cchc.vn" in Path(env.realms["cc"].ingress_path).read_text()
    assert "vanha" not in Path(env.realms["tt"].ingress_path).read_text()


# ============================================================================ CA ĐỎ: hệ A gọi op trên hub của hệ B
CROSS_OPS = [
    ("realm.studio_get", {}), ("realm.studio_suspend", {}), ("realm.studio_resume", {}), ("realm.studio_sleep", {}),
    ("realm.studio_wake", {}), ("realm.studio_delete", {"confirm_slug": "lamlinh"}), ("realm.sessions_revoke", {}),
    ("realm.set_portal_pubkey", {}),
    ("realm.members_push", {"roster_seq": 1, "members": [{"account_id": "acc_" + "a" * 16, "role": "owner"}]}),
    ("realm.entitlements_push", {"seq": 1, "studio": {"tools.web": False}}),
]


def test_realm_a_cannot_touch_realm_b_hub(env):
    out = _studio(env, "tt")
    ref = out["hub_ref"]
    m, cf, r = env.fakes
    n_jobs = len(env.state.jobs.list())
    n_calls = len(r.calls)
    for op, extra in CROSS_OPS:
        assert env.rerr("cc", op, {"hub_ref": ref, **extra}) == "forbidden", op
    assert len(env.state.jobs.list()) == n_jobs and len(r.calls) == n_calls  # không chạy gì trên máy
    assert env.state.db.one("SELECT state FROM hub_users WHERE id=?", (ref,))["state"] == "active"
    # hệ cc cũng không thấy Studio của tt
    assert env.rok("cc", "realm.studio_list") == []
    assert [x["hub_ref"] for x in env.rok("tt", "realm.studio_list")] == [ref]
    # hub ngoài mọi hệ (do SAC tạo) và id lạ: cùng câu trả lời
    env.state.db.exec("INSERT INTO hub_users(id, host_id, os_user, state, created_at) VALUES ('u_00000000000000aa', ?, 'an', 'active', 0)",
                      (env.state.db.host_id,))
    for hub_ref in ("u_00000000000000aa", "u_00000000000000ff"):
        r1 = env.rcall("tt", "realm.studio_suspend", {"hub_ref": hub_ref})
        assert r1["error"]["code"] == "forbidden" and r1["error"]["message"] == "không phải Studio của hệ này"
    denied = [x for x in env.state.audit.search(op_prefix="realm.") if x["outcome"] == "denied"]
    assert any(x["actor_id"] == "realm:cc" and x["target"] == ref for x in denied)
    # xanh: hệ tt làm được trên Studio của mình
    assert env.rok("tt", "realm.studio_get", {"hub_ref": ref})["state"] == "active"


# ============================================================================ vòng đời
def test_sleep_wake_suspend_resume_delete(env):
    m, cf, r = env.fakes
    ref = _studio(env)["hub_ref"]
    u = os_user_for(SID)

    def state():
        return env.state.db.one("SELECT state FROM hub_users WHERE id=?", (ref,))["state"]

    env.rok("tt", "realm.studio_sleep", {"hub_ref": ref})
    assert state() == "sleeping" and r.ran(f"launchctl bootout system/com.cfharness.daemon.{u}")
    assert env.rerr("tt", "realm.studio_sleep", {"hub_ref": ref}) == "conflict"
    env.rok("tt", "realm.studio_wake", {"hub_ref": ref})
    assert state() == "active" and r.ran(f"launchctl kickstart system/com.cfharness.web.{u}")
    env.rok("tt", "realm.studio_suspend", {"hub_ref": ref, "reason_code": "abuse"})
    assert state() == "suspended"
    env.rok("tt", "realm.studio_resume", {"hub_ref": ref})
    assert state() == "active"
    assert env.rerr("tt", "realm.studio_delete", {"hub_ref": ref, "confirm_slug": "khac"}) == "invalid"
    out = env.rok("tt", "realm.studio_delete", {"hub_ref": ref, "confirm_slug": "lamlinh"})
    j = env.state.jobs.get(out["job_id"])
    assert j["state"] == "succeeded", j
    assert state() == "deleted"
    assert r.ran(f"sysadminctl -deleteUser {u}") and r.ran(f"tar -czf")
    assert "lamlinh" not in Path(env.realms["tt"].ingress_path).read_text()
    assert env.state.db.one("SELECT state FROM domains WHERE hub_user_id=?", (ref,))["state"] == "revoked"
    # Studio ID đã xoá → tạo lại được (slug cũ dùng lại được)
    _studio(env, sid=SID2, slug="lamlinh")


def test_sessions_revoke(env):
    m, cf, r = env.fakes
    ref = _studio(env)["hub_ref"]
    u = os_user_for(SID)
    acc = "acc_" + "b" * 16
    r.on("studio sessions-revoke", Result(2, "", "invalid choice"))  # hub cũ chưa có lệnh → huỷ MỌI phiên (chặt hơn)
    assert env.rok("tt", "realm.sessions_revoke", {"hub_ref": ref, "account_id": acc}) == {"scope": "all"}
    assert r.ran(f"launchctl kickstart -k system/com.cfharness.web.{u}")
    r.rules.pop(0)
    assert env.rok("tt", "realm.sessions_revoke", {"hub_ref": ref, "account_id": acc}) == {"scope": "account"}
    assert r.ran(f"studio sessions-revoke {acc}")
    assert env.rerr("tt", "realm.sessions_revoke", {"hub_ref": ref, "account_id": "../x"}) == "invalid"


def test_members_and_entitlements_push(env):
    m, cf, r = env.fakes
    ref = _studio(env)["hub_ref"]
    owner, mem = "acc_" + "a" * 16, "acc_" + "c" * 16
    env.rok("tt", "realm.members_push", {"hub_ref": ref, "roster_seq": 3, "members": [
        {"account_id": owner, "role": "owner", "name": "Chủ\x07", "email": "A@X.com"}, {"account_id": mem, "role": "viewer"}]})
    stdin = next(s for a, s in r.calls if "members-sync" in a)
    data = json.loads(stdin)
    assert data == {"realm": "tt", "roster_seq": 3, "members": [{"account_id": owner, "role": "owner", "name": "Chủ", "email": "a@x.com"},
                                                                {"account_id": mem, "role": "viewer", "name": "", "email": ""}]}
    assert all("members-sync" not in a or "--stdin" in a for a, _ in r.calls)
    assert env.rerr("tt", "realm.members_push", {"hub_ref": ref, "roster_seq": 4, "members": [{"account_id": mem, "role": "admin"}]}) == "invalid"
    assert env.rerr("tt", "realm.members_push", {"hub_ref": ref, "roster_seq": 4,
                                                 "members": [{"account_id": owner, "role": "owner"}, {"account_id": owner, "role": "admin"}]}) == "invalid"
    assert env.rerr("tt", "realm.members_push", {"hub_ref": ref, "roster_seq": 4,
                                                 "members": [{"account_id": owner, "role": "superuser"}]}) == "invalid"
    # quyền addon: kiểm theo danh mục + phạm vi
    env.rok("tt", "realm.entitlements_push", {"hub_ref": ref, "seq": 1, "studio": {"tools.web": False, "studio.disk_gb": 10},
                                              "people": {mem: {"ai.runs_per_day": 5, "ai.priority": 2}}})
    data = json.loads(next(s for a, s in r.calls if "entitlements-sync" in a))
    assert data["studio"] == {"tools.web": False, "studio.disk_gb": 10} and data["people"][mem]["ai.priority"] == 2
    bad = [{"studio": {"rm -rf": True}}, {"studio": {"ai.priority": 1}}, {"studio": {"tools.web": "yes"}},
           {"people": {mem: {"ai.priority": 9}}}, {"people": {"x": {"ai.priority": 1}}}, {"people": {mem: {"tools.web": True}}}]
    for b in bad:
        assert env.rerr("tt", "realm.entitlements_push", {"hub_ref": ref, "seq": 2, **b}) == "invalid", b
    # hub không nhận (bản cũ / đang ngủ)
    r.on("members-sync", Result(2, "", "invalid choice"))
    assert env.rerr("tt", "realm.members_push", {"hub_ref": ref, "roster_seq": 5, "members": [{"account_id": owner, "role": "owner"}]}) == "failed"


def test_set_portal_pubkey_reads_realm_key(env, realm_root):
    m, cf, r = env.fakes
    ref = _studio(env)["hub_ref"]
    pub = (realm_root / "data" / "tt" / "handoff.pub").read_text().strip()
    # tham số lạ (cố đẩy khoá khác) bị từ chối — khoá chỉ đọc từ dữ liệu của hệ
    assert env.rerr("tt", "realm.set_portal_pubkey", {"hub_ref": ref, "pubkey": "A" * 43}) == "invalid"
    out = env.rok("tt", "realm.set_portal_pubkey", {"hub_ref": ref})
    assert out["kid"] == key_id(pub) and r.ran(f"config set web.portal.pubkey {pub}")


def test_import_existing(env):
    m, cf, r = env.fakes
    db = env.state.db
    zid = db.one("SELECT id FROM zones WHERE name='example.com'")["id"]
    db.exec("INSERT INTO hub_users(id, host_id, os_user, full_name, email, state, created_at) VALUES "
            "('u_00000000000000a1', ?, 'lamlinh', 'Lâm Linh', 'll@ex.com', 'active', 0)", (db.host_id,))
    db.exec("INSERT INTO hubs(id, host_id, user_id, web_port, mcp_port) VALUES ('hub_1', ?, 'u_00000000000000a1', 8721, 8722)", (db.host_id,))
    db.exec("INSERT INTO domains(id, host_id, hub_user_id, zone_id, sub, kind, state, created_at) VALUES "
            "('d_00000000000000a1', ?, 'u_00000000000000a1', ?, 'lamlinh', 'hub', 'healthy', 0)", (db.host_id, zid))
    # hệ cc (zone khác) không nhận được hub thuộc zone của tt
    assert env.rerr("cc", "realm.import_existing", {"os_user": "lamlinh"}) == "forbidden"
    out = env.rok("tt", "realm.import_existing", {"os_user": "lamlinh"})
    hub_id = out.pop("hub_id")
    assert out == {"hub_ref": "u_00000000000000a1", "slug": "lamlinh", "email": "ll@ex.com", "full_name": "Lâm Linh", "state": "active"}
    assert len(hub_id) == 16
    assert db.one("SELECT realm FROM hub_users WHERE id='u_00000000000000a1'")["realm"] == "tt"
    assert db.one("SELECT realm FROM hubs WHERE user_id='u_00000000000000a1'")["realm"] == "tt"
    assert env.rerr("cc", "realm.import_existing", {"os_user": "lamlinh"}) == "forbidden"
    assert env.rerr("tt", "realm.import_existing", {"os_user": "khongco"}) == "forbidden"
    assert env.rok("tt", "realm.studio_get", {"hub_ref": "u_00000000000000a1"})["state"] == "active"


def test_machine_stats_only_numbers(env):
    m, cf, r = env.fakes
    r.on("hw.memsize", Result(0, "25769803776\n", ""))
    r.on("vm.swapusage", Result(0, "total = 2048.00M  used = 512.50M  free = 1535.50M  (encrypted)\n", ""))
    _studio(env, "tt")
    _studio(env, "cc", SID2, "vanha")
    s = env.rok("tt", "realm.machine_stats")
    assert s["ram_total_gb"] == 24.0 and s["swap"] == {"total_mb": 2048.0, "used_mb": 512.5}
    assert s["studios"]["by_state"] == {"active": 1} and s["machine"]["studios"] == 2
    flat = json.dumps(s)
    assert "vanha" not in flat and "cc" not in flat.replace("cpus", "")


def test_realm_sockets_are_separate(env):
    p = env.state.paths
    assert p.realm_socket("tt") != p.realm_socket("cc") != p.socket
    assert p.realm_dir("tt").name == "cfharness-realm-tt"
    with pytest.raises(ValueError):
        p.realm_dir("../x")


def test_server_loads_realm_uids(env, monkeypatch):
    import types

    from cfharness.admind import server

    fake = {"_cfh_ptt": types.SimpleNamespace(pw_uid=413, pw_gid=413), "_cfh_pcc": types.SimpleNamespace(pw_uid=999, pw_gid=999)}

    def getpwnam(n):
        if n not in fake:
            raise KeyError(n)
        return fake[n]

    import pwd

    monkeypatch.setattr(pwd, "getpwnam", getpwnam)
    uids = server.load_realms(env.state)
    assert uids == {413: "tt"}  # cc: uid thật khác service_uid trong cấu hình → bỏ hệ (không nhận nhầm user khác)
    assert set(env.state.extra["realms"]) == {"tt", "cc"}
    assert SAC_UID not in uids


# ============================================================================ S4: thử lại / huỷ Studio tạo lỗi + hub_id cho aud của handoff
def test_studio_create_failed_retry_then_cancel(env):
    m, cf, r = env.fakes
    r.on("config set web.portal.realm", Result(1, "", "boom"))
    out = env.rok("tt", "realm.studio_create", {"studio_id": SID, "slug": "lamlinh", "name": "Lâm Linh"})
    ref = out["hub_ref"]
    got = env.rok("tt", "realm.studio_get", {"hub_ref": ref})
    assert got["state"] == "create_failed" and got["job"]["state"] == "failed" and got["job"]["created_at"]
    assert any(s["state"] == "failed" for s in got["job"]["steps"])
    # thử lại khi vẫn lỗi → lại create_failed
    env.rok("tt", "realm.studio_retry", {"hub_ref": ref})
    assert env.rok("tt", "realm.studio_get", {"hub_ref": ref})["state"] == "create_failed"
    r.on("config set web.portal.realm", Result(0, "", ""))
    env.rok("tt", "realm.studio_retry", {"hub_ref": ref})
    got = env.rok("tt", "realm.studio_get", {"hub_ref": ref})
    assert got["state"] == "active" and re.fullmatch(r"[0-9a-f]{16}", got["hub_id"] or "")
    # đã xong: không thử lại / huỷ được
    assert env.rerr("tt", "realm.studio_retry", {"hub_ref": ref}) == "conflict"
    assert env.rerr("tt", "realm.studio_cancel", {"hub_ref": ref}) == "conflict"
    # hệ khác không đụng được
    assert env.rerr("cc", "realm.studio_retry", {"hub_ref": ref}) in ("forbidden", "not_found")


def test_studio_cancel_failed_create_frees_user(env):
    m, cf, r = env.fakes
    r.on("config set web.portal.realm", Result(1, "", "boom"))
    out = env.rok("tt", "realm.studio_create", {"studio_id": SID2, "slug": "huy-tao", "name": "Huỷ"})
    res = env.rok("tt", "realm.studio_cancel", {"hub_ref": out["hub_ref"]})
    assert res["hub_ref"] == out["hub_ref"]
    row = env.state.db.one("SELECT state FROM hub_users WHERE id=?", (out["hub_ref"],))
    assert row["state"] == "deleted"
