"""S1 plan-studio-portal: cấu hình hệ, mã Studio, khoá ký handoff, portal.db (bảng §7, trigger, audit chuỗi băm, addon, writer duy nhất),
kế hoạch cài user dịch vụ + LaunchDaemon, CLI `realm`, chặn agent đọc/ghi dữ liệu hệ. Mọi đường dẫn trỏ thư mục tạm — không đụng /etc, /var/db."""

from __future__ import annotations

import json
import os
import plistlib
import sqlite3
import stat
import sys

import pytest

from cfharness.realm import config as RC
from cfharness.realm import ids, install, keys
from cfharness.realm.paths import PROTECTED_ROOTS, RealmPaths, data_root, realms_dir
from cfharness.realm.store import ADDON_CATALOG, PortalBusy, PortalStore, StoreError, sha256_hex

TUN = "11111111-1111-4111-8111-111111111111"
GOOD = f"""id: tt
zone: trungtamdhs.com
display_name: Trung tâm DHS
branding: {{short_name: DHS, accent: "#1f6feb", logo: logo-tt.svg}}
tunnel_id: {TUN}
port_range: [8800, 8899]
portal_port: 8702
service_uid: 413
"""


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "realm"
    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(r))
    (r / "etc" / "realms").mkdir(parents=True)
    return r


def put(root, rid, text):
    (root / "etc" / "realms" / f"{rid}.yml").write_text(text, encoding="utf-8")


# ============================================================================ cấu hình
def test_paths_follow_test_root(root):
    assert realms_dir() == root / "etc" / "realms" and data_root() == root / "data"
    assert RealmPaths.of("tt").db == root / "data" / "tt" / "portal.db"
    assert "/var/db/cfharness-portal" in PROTECTED_ROOTS and "/private/etc/cfharness/realms" in PROTECTED_ROOTS


def test_parse_good_config_defaults(root):
    put(root, "tt", GOOD)
    c = RC.load("tt")
    assert c.portal_host == "hub.trungtamdhs.com" and c.portal_origin == "https://hub.trungtamdhs.com"
    assert c.service_user == "_cfh_ptt" and c.group == "cfh-realm-tt" and c.tunnel_label == "com.cfharness.tunnel.tt"
    assert c.issuer == "cfharness-realm:tt" and c.os_user_prefix == "s" and c.limits.max_studios == 200
    assert "hub" in c.reserved_labels() and "www" in c.reserved_labels()
    assert c.ingress_path.endswith("tunnels/tt.yml") and str(root) in c.ingress_path
    pub = c.public()
    assert pub["service_user"] == "_cfh_ptt" and "tunnel_id" in pub


@pytest.mark.parametrize("bad", [
    "id: TT\n", "id: t\n", "id: tt-1\n", "id: abcdefghi\n",
    "zone: Trung Tam.com\n", "zone: com\n", "portal_host: hub.other.com\n",
    "display_name: \"x\\u202ey\"\n", "branding: {accent: red}\n", "branding: {logo: ../x.svg}\n",
    "tunnel_id: not-a-uuid\n", "port_range: [8900, 8800]\n", "port_range: [80, 8800]\n", "portal_port: 8850\n",
    "os_user_prefix: abcd\n", "os_user_prefix: S\n", "service_uid: 501\n", "limits: {max_studios: -1}\n", "extra_key: 1\n",
])
def test_bad_config_rejected(root, bad):
    key = bad.split(":", 1)[0]
    lines = [ln for ln in GOOD.splitlines() if not ln.startswith(key + ":")]
    text = "\n".join(lines) + "\n" + bad
    with pytest.raises(RC.RealmConfigError):
        RC.parse(text)


def test_id_must_match_filename_and_files_are_checked(root):
    put(root, "cc", GOOD)
    with pytest.raises(RC.RealmConfigError, match="khác tên file"):
        RC.load("cc")
    with pytest.raises(RC.RealmConfigError):
        RC.load("../etc")
    with pytest.raises(RC.RealmConfigError, match="không có cấu hình"):
        RC.load("zz")
    put(root, "tt", "x" * (RC.MAX_BYTES + 10))
    with pytest.raises(RC.RealmConfigError, match="lớn quá"):
        RC.load("tt")
    with pytest.raises(RC.RealmConfigError):
        RC.parse("- a\n- b\n")
    with pytest.raises(RC.RealmConfigError):
        RC.parse("id: [unclosed\n")


@pytest.mark.skipif(sys.platform == "win32", reason="symlink/quyền POSIX")
def test_symlink_and_ownership(root, monkeypatch, tmp_path):
    other = tmp_path / "other.yml"
    other.write_text(GOOD, encoding="utf-8")
    (root / "etc" / "realms" / "tt.yml").symlink_to(other)
    with pytest.raises(RC.RealmConfigError):
        RC.load("tt")
    (root / "etc" / "realms" / "tt.yml").unlink()
    put(root, "tt", GOOD)
    # ngoài chế độ test: file phải thuộc root + không ghi được bởi nhóm/khác
    monkeypatch.setattr(RC.P, "testing", lambda: False)
    with pytest.raises(RC.RealmConfigError, match="thuộc root"):
        RC.load("tt")


def test_two_realms_must_be_disjoint(root):
    put(root, "tt", GOOD)
    cc = GOOD.replace("id: tt", "id: cc").replace("trungtamdhs.com", "cchchn.com").replace(TUN, "22222222-2222-4222-8222-222222222222")
    cc = cc.replace("[8800, 8899]", "[8900, 8999]").replace("8702", "8703").replace("413", "414")
    put(root, "cc", cc)
    assert set(RC.load_all()) == {"tt", "cc"}
    for a, b, msg in [("8703", "8702", "portal_port"), ("[8900, 8999]", "[8850, 8999]", "chồng nhau"), ("cchchn.com", "trungtamdhs.com", "zone"),
                      ("22222222-2222-4222-8222-222222222222", TUN, "tunnel_id"), ("414", "413", "service_uid"),
                      ("cchchn.com", "x.trungtamdhs.com", "lồng nhau"), ("8703", "8850", "dải cổng")]:
        put(root, "cc", cc.replace(a, b))
        with pytest.raises(RC.RealmConfigError, match=msg):
            RC.load_all()
    # strict=False: file hỏng bị bỏ qua, hệ còn lại vẫn nạp
    put(root, "cc", "id: cc\n")
    assert set(RC.load_all(strict=False)) == {"tt"}
    with pytest.raises(RC.RealmConfigError):
        RC.load_all()


def test_template_is_valid(root):
    t = RC.template("cc", zone="cchchn.com")
    c = RC.parse(t.replace("00000000-0000-0000-0000-000000000000", TUN), expect_id="cc")
    assert c.portal_host == "hub.cchchn.com"


# ============================================================================ mã
def test_ids():
    s = ids.new_studio_id()
    assert ids.STUDIO_ID_RE.match(s) and len({ids.new_studio_id() for _ in range(50)}) == 50
    assert ids.ACCOUNT_ID_RE.match(ids.new_account_id())
    assert ids.os_user_for("st_abcdefgh23") == "sabcdefgh23" and ids.os_user_for("st_abcdefgh23", "t") == "tabcdefgh23"
    with pytest.raises(ValueError):
        ids.os_user_for("st_ABC")
    # Studio ID ↔ nhãn host: song ánh, chỉ chữ thường + base32
    for sid in (s, "st_abcdefgh23", "st_2222222222"):
        lab = ids.host_label(sid)
        assert ids.HOST_LABEL_RE.match(lab) and lab == "st-" + sid[3:] and ids.studio_id_of_label(lab) == sid
    for bad in ("st_ABCDEFGH23", "st_abc", "st-abcdefgh23", "sabcdefgh23", "st_abcdefgh01", "", None, 5):
        assert not ids.valid_studio_id(bad), bad
        with pytest.raises(ValueError):
            ids.host_label(bad)  # type: ignore[arg-type]
    for bad in ("st-x", "st-ABCDEFGH23", "st_abcdefgh23", "lamlinh", "st-abcdefgh234", "xst-abcdefgh23", "st-abcdefgh01", "", None):
        assert ids.studio_id_of_label(bad) is None, bad  # type: ignore[arg-type]
    assert ids.studio_origin("st_abcdefgh23", "studio.example.com") == "https://st-abcdefgh23.studio.example.com"
    assert ids.studio_origin("st_abcdefgh23", "Example.COM.") == "https://st-abcdefgh23.example.com"
    for bad in ("com", "", "a..b", "-a.b", "a b.c", "https://x.y", "x.y/z", None):
        with pytest.raises(ValueError):
            ids.studio_origin("st_abcdefgh23", bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ids.studio_origin("lamlinh", "example.com")
    assert not hasattr(ids, "valid_slug")


# ============================================================================ khoá ký
def test_handoff_key_idempotent_and_private_hidden(root):
    p = RealmPaths.of("tt")
    p.ensure()
    a = keys.ensure_handoff_key(p)
    b = keys.ensure_handoff_key(p)
    assert a["created"] == "yes" and b["created"] == "no" and a["public_key"] == b["public_key"] and a["kid"] == b["kid"]
    assert len(a["kid"]) == 16 and keys.key_id(a["public_key"]) == a["kid"]
    assert keys.read_public(p) == a["public_key"]
    assert stat.S_IMODE(os.stat(p.root).st_mode) == 0o700 and stat.S_IMODE(os.stat(p.vault).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(p.pubkey).st_mode) == 0o644
    priv = keys.signing_key(p)
    assert keys.public_key_b64(priv) == a["public_key"]
    # file công khai bị sửa tay → ghi lại từ khoá riêng; khoá hỏng → None
    p.pubkey.write_text("garbage\n")
    assert keys.read_public(p) is None
    assert keys.ensure_handoff_key(p)["public_key"] == a["public_key"]
    # chữ ký xác minh bằng khoá công khai đã xuất
    sig = priv.sign(b"msg")
    keys.load_public(keys.read_public(p)).verify(sig, b"msg")
    assert keys.private_b64(priv) not in p.pubkey.read_text()


# ============================================================================ portal.db
@pytest.fixture
def store(root):
    p = RealmPaths.of("tt")
    p.ensure()
    t = [1000.0]
    st = PortalStore.open(p, clock=lambda: t[0])
    st.t = t  # type: ignore[attr-defined]
    yield st
    st.close()


def test_store_tables_and_migration(store):
    names = {r["name"] for r in store.all("SELECT name FROM sqlite_master WHERE type='table'")}
    want = {"accounts", "identities", "sessions", "email_tokens", "oidc_states", "studios", "memberships", "invitations", "login_attempts",
            "blocklist", "addons", "account_addons", "settings", "audit"}
    assert want <= names and store.version() >= 1
    assert {r["id"] for r in store.all("SELECT id FROM addons")} == set(ADDON_CATALOG)


def test_writer_lock_and_readonly(store):
    p = RealmPaths.of("tt")
    with pytest.raises(PortalBusy):
        PortalStore.open(p)
    ro = PortalStore.open(p, writer=False)
    try:
        assert ro.version() == store.version()
        with pytest.raises((StoreError, sqlite3.OperationalError)):
            ro.set_setting("x", 1)
    finally:
        ro.close()


def _acct(store, aid, email):
    store.exec("INSERT INTO accounts(id, email, name, kind, state, created_at) VALUES (?,?,?,'password','active',0)", (aid, email, aid))


def test_audit_chain_append_only_and_tamper(store):
    store.audit(op="x.a", outcome="ok", actor="acc_1", target="t", params={"password": "hunter2", "n": 1})
    store.audit(op="x.b", outcome="denied", actor="acc_1")
    store.audit(op="x.c", outcome="weird")
    v = store.audit_verify()
    assert v == {"ok": True, "rows": 3}
    rows = store.all("SELECT * FROM audit ORDER BY seq")
    assert "hunter2" not in json.dumps(rows) and rows[2]["outcome"] == "error"
    with pytest.raises(sqlite3.IntegrityError):
        store.exec("UPDATE audit SET op='z' WHERE seq=1")
    with pytest.raises(sqlite3.IntegrityError):
        store.exec("DELETE FROM audit WHERE seq=1")
    # sửa ngoài (bỏ trigger) → verify phát hiện
    store.conn.executescript("DROP TRIGGER audit_no_update; UPDATE audit SET target='khac' WHERE seq=2;")
    assert store.audit_verify()["ok"] is False and store.audit_verify()["reason"] == "hash_mismatch"


def test_last_owner_trigger_and_owner_slot(store):
    _acct(store, "acc_a", "a@x.com")
    _acct(store, "acc_b", "b@x.com")
    store.exec("INSERT INTO studios(id, name, owner_account_id, state, created_at) VALUES ('st_1','S','acc_a','ready',0)")
    store.exec("INSERT INTO memberships(studio_id, account_id, role, created_at) VALUES ('st_1','acc_a','owner',0)")
    store.exec("INSERT INTO memberships(studio_id, account_id, role, created_at) VALUES ('st_1','acc_b','member',0)")
    with pytest.raises(sqlite3.IntegrityError, match="owner"):
        store.exec("DELETE FROM memberships WHERE account_id='acc_a'")
    with pytest.raises(sqlite3.IntegrityError, match="owner"):
        store.exec("UPDATE memberships SET role='admin' WHERE account_id='acc_a'")
    store.exec("UPDATE memberships SET role='owner' WHERE account_id='acc_b'")
    store.exec("UPDATE memberships SET role='admin' WHERE account_id='acc_a'")  # còn chủ khác → được
    store.exec("UPDATE studios SET state='deleting' WHERE id='st_1'")
    store.exec("DELETE FROM memberships WHERE studio_id='st_1'")  # Studio đang xoá → gỡ được hết
    # mỗi tài khoản một Studio ở mỗi ô (owner_slot); Studio đã xoá không giữ ô
    with pytest.raises(sqlite3.IntegrityError):
        store.exec("INSERT INTO studios(id, name, owner_account_id, created_at) VALUES ('st_2','S','acc_a',0)")
    store.exec("INSERT INTO studios(id, name, owner_account_id, owner_slot, created_at) VALUES ('st_2','S','acc_a',1,0)")
    store.exec("UPDATE studios SET state='deleted' WHERE id='st_1'")
    store.exec("INSERT INTO studios(id, name, owner_account_id, created_at) VALUES ('st_3','S','acc_a',0)")
    with pytest.raises(sqlite3.IntegrityError):  # trùng ID
        store.exec("INSERT INTO studios(id, name, owner_account_id, owner_slot, created_at) VALUES ('st_2','S','acc_b',0,0)")
    # trùng TÊN thì được (tên không phải khoá)
    store.exec("INSERT INTO studios(id, name, owner_account_id, owner_slot, created_at) VALUES ('st_4','S','acc_b',0,0)")


def test_v6_drops_slug_hub_ref_keeps_rows_and_triggers(root, monkeypatch):
    """Migration v6 dựng lại bảng `studios`: bỏ `slug`/`hub_ref`, thêm `web_port`; giữ dữ liệu, khoá ngoại, ô chủ và trigger "ít nhất một chủ"."""
    from cfharness.realm import store as RS

    p = RealmPaths.of("tt")
    p.ensure()
    full = list(RS.MIGRATIONS)
    monkeypatch.setattr(RS, "MIGRATIONS", full[:5])
    st = PortalStore.open(p, clock=lambda: 1.0)
    assert st.version() == 5
    _acct(st, "acc_a", "a@x.com")
    st.exec("INSERT INTO studios(id, slug, name, owner_account_id, state, hub_ref, hub_id, created_at) "
            "VALUES ('st_abcdefgh23','lamlinh','Lâm Linh','acc_a','ready','h1','hubid',5)")
    st.exec("INSERT INTO memberships(studio_id, account_id, role, created_at) VALUES ('st_abcdefgh23','acc_a','owner',0)")
    st.close()
    monkeypatch.setattr(RS, "MIGRATIONS", full)
    st = PortalStore.open(p, clock=lambda: 1.0)
    try:
        assert st.version() == len(full)
        cols = {r["name"] for r in st.all("PRAGMA table_info(studios)")}
        assert "slug" not in cols and "hub_ref" not in cols and "web_port" in cols
        row = st.one("SELECT * FROM studios")
        assert row["id"] == "st_abcdefgh23" and row["name"] == "Lâm Linh" and row["hub_id"] == "hubid" and row["web_port"] is None
        assert st.one("SELECT COUNT(*) n FROM memberships")["n"] == 1
        with pytest.raises(sqlite3.IntegrityError, match="owner"):
            st.exec("DELETE FROM memberships WHERE account_id='acc_a'")
        with pytest.raises(sqlite3.IntegrityError):  # ô chủ vẫn duy nhất
            st.exec("INSERT INTO studios(id, name, owner_account_id, created_at) VALUES ('st_2222222222','X','acc_a',0)")
        with pytest.raises(sqlite3.IntegrityError):  # khoá ngoại vẫn bật
            st.exec("INSERT INTO memberships(studio_id, account_id, role, created_at) VALUES ('st_none','acc_a','member',0)")
        idx = {r["name"] for r in st.all("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "studios_hub" not in idx
    finally:
        st.close()


def test_addons_sync_and_effective(store):
    _acct(store, "acc_a", "a@x.com")
    eff = store.effective_addons("acc_a")
    assert eff["ai.runs_per_day"] == 50 and eff["tools.web"] is True and eff["ai.claude"] is None
    store.exec("UPDATE addons SET default_value='20' WHERE id='ai.runs_per_day'")
    store.sync_addons()
    assert store.effective_addons("acc_a")["ai.runs_per_day"] == 20  # sync không ghi đè mặc định quản trị đã sửa
    store.exec("INSERT INTO account_addons(account_id, addon_id, value, granted_at, expires_at) VALUES ('acc_a','ai.priority','2',0,2000)")
    assert store.effective_addons("acc_a")["ai.priority"] == 2
    assert store.effective_addons("acc_a", now=3000)["ai.priority"] == 0  # hết hạn → mặc định
    for kind, val in [("flag", "yes"), ("number", -1), ("number", True), ("level", 4), ("ref", "x" * 65)]:
        with pytest.raises(StoreError):
            PortalStore.check_addon_value(kind, val)
    assert PortalStore.check_addon_value("level", 3) == 3 and PortalStore.check_addon_value("ref", None) is None


def test_create_realm_admin_token_hashed_and_reissue(store):
    acct, tok = store.create_realm_admin(email="Boss@X.com", name="  Quản   trị ", by="cli:root", ip="local")
    assert acct["state"] == "pending" and acct["is_realm_admin"] == 1 and acct["email"] == "boss@x.com" and acct["name"] == "Quản trị"
    rows = store.all("SELECT * FROM email_tokens")
    assert rows[0]["hash"] == sha256_hex(tok) and tok not in json.dumps(rows) + json.dumps(store.all("SELECT * FROM audit"))
    assert rows[0]["exp"] == 1000.0 + 24 * 3600 and rows[0]["purpose"] == "activate"
    acct2, tok2 = store.create_realm_admin(email="boss@x.com", name="Q")
    assert acct2["id"] == acct["id"] and tok2 != tok
    live = store.all("SELECT hash FROM email_tokens WHERE used_at IS NULL")
    assert [r["hash"] for r in live] == [sha256_hex(tok2)]  # link cũ hết hiệu lực
    store.exec("UPDATE accounts SET state='active' WHERE id=?", (acct["id"],))
    with pytest.raises(StoreError):
        store.create_realm_admin(email="boss@x.com", name="Q")
    with pytest.raises(StoreError):
        store.create_realm_admin(email=None, name="Q")
    with pytest.raises(StoreError):
        store.create_realm_admin(email="a@b.c", name="  ")
    assert [r["op"] for r in store.all("SELECT op FROM audit")] == ["realm.admin_create", "realm.admin_create"]
    assert store.audit_verify()["ok"]


# ============================================================================ cài đặt
def test_install_plan_and_apply(root, tmp_path):
    put(root, "tt", GOOD)
    c = RC.load("tt")
    p = install.plan(c, directory=tmp_path / "LD")
    portal = plistlib.loads(p["portal"])
    assert portal["UserName"] == "_cfh_ptt" and portal["ProgramArguments"][:2] == ["/opt/cfharness/bin/cfharness", "portal"]
    assert "127.0.0.1" in portal["ProgramArguments"] and portal["Umask"] == 0o077
    tun = plistlib.loads(p["tunnel"])
    assert tun["Label"] == "com.cfharness.tunnel.tt" and TUN in tun["ProgramArguments"] and c.ingress_path in tun["ProgramArguments"]
    assert "hub.trungtamdhs.com" in p["ingress"] and "http://127.0.0.1:8702" in p["ingress"]
    flat = [" ".join(x) for x in p["commands"]]
    assert any("UniqueID 413" in x for x in flat) and any("dseditgroup -o create" in x and "cfh-realm-tt" in x for x in flat)
    assert any(x.endswith("realm init tt --keys-only") for x in flat)
    calls = []
    (tmp_path / "LD").mkdir()

    def runner(argv):
        calls.append(argv)
        return 0, "", ""

    out = install.apply(c, runner, directory=tmp_path / "LD")
    assert (tmp_path / "LD" / "com.cfharness.portal.tt.plist").exists() and (tmp_path / "LD" / "com.cfharness.tunnel.tt.plist").exists()
    boots = [a for a in calls if a[:2] == ["launchctl", "bootstrap"]]
    assert len(boots) == 1 and boots[0][-1].endswith("com.cfharness.tunnel.tt.plist")  # portal chưa nạp (S3)
    assert any("chưa nạp" in x for x in out)
    # ingress đã có → không ghi đè
    from pathlib import Path

    Path(c.ingress_path).write_text("tunnel: giu-nguyen\n")
    install.apply(c, runner, directory=tmp_path / "LD", bootstrap_portal=True)
    assert Path(c.ingress_path).read_text() == "tunnel: giu-nguyen\n"
    assert sum(1 for a in calls if a[:2] == ["launchctl", "bootstrap"]) == 3
    with pytest.raises(ValueError):
        install.service_user_cmds(RC.parse(GOOD.replace("service_uid: 413\n", "")))


# ============================================================================ CLI
def test_cli_realm_init_show_admin_create(root, capsys, monkeypatch):
    from cfharness.cli import main

    monkeypatch.setattr(os, "geteuid", lambda: 501)
    assert main(["realm", "init", "tt"]) == 1  # chưa có cấu hình → in mẫu
    assert "id: tt" in capsys.readouterr().err
    put(root, "tt", GOOD)
    assert main(["realm", "init", "tt"]) == 0  # chỉ in kế hoạch
    out = capsys.readouterr().out
    assert "com.cfharness.portal.tt" in out and "dscl" in out
    assert not RealmPaths.of("tt").db.exists()
    assert main(["realm", "init", "tt", "--write"]) == 2  # cần root
    capsys.readouterr()
    assert main(["realm", "init", "tt", "--keys-only"]) == 0
    assert RealmPaths.of("tt").db.exists() and keys.read_public(RealmPaths.of("tt"))
    capsys.readouterr()
    assert main(["realm", "admin-create", "tt", "--name", "Quản trị", "--email", "boss@x.com"]) == 0
    out = capsys.readouterr().out
    assert "https://hub.trungtamdhs.com/admin/activate?t=" in out
    tok = out.split("?t=", 1)[1].split()[0]
    with PortalStore.open(RealmPaths.of("tt"), writer=False) as st:
        assert st.one("SELECT hash FROM email_tokens")["hash"] == sha256_hex(tok)
    assert main(["realm", "admin-create", "tt", "--name", "X"]) == 2  # thiếu email/username
    capsys.readouterr()
    assert main(["realm", "show", "tt", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["db"]["realm_admins"] == 1 and info["db"]["audit"]["ok"] and info["kid"]
    assert tok not in json.dumps(info) and "vault" not in json.dumps(info.get("config", {}))
    assert main(["realm", "show"]) == 0 and "tt:" in capsys.readouterr().out
    # portal đang chạy (giữ quyền ghi) → admin-create báo bận, không hỏng DB
    with PortalStore.open(RealmPaths.of("tt")):
        assert main(["realm", "admin-create", "tt", "--name", "Y", "--email", "y@x.com"]) == 1
    put(root, "tt", "id: tt\n")
    assert main(["realm", "show", "tt"]) == 2


def test_cli_hidden_for_normal_users(monkeypatch):
    from cfharness.realm import cli as rcli

    monkeypatch.setenv("CFHARNESS_TEST_SHOW_ADMIN_CLI", "0")
    monkeypatch.setattr(rcli, "_is_root", lambda: False)
    monkeypatch.setattr(rcli, "_me", lambda: "lamlinh")
    assert not rcli.cli_visible()
    monkeypatch.setattr(rcli, "_me", lambda: "_cfh_ptt")
    assert rcli.cli_visible()


# ============================================================================ chặn agent
@pytest.mark.skipif(sys.platform == "win32", reason="macOS/Linux")
def test_sandbox_and_permission_deny_realm_roots(tmp_path):
    from cfharness.guard.runtime import admin_shared_deny_rules, sandbox_settings

    s = sandbox_settings(tmp_path / "hub", tmp_path / "hub.sock", {})
    for r in ("/var/db/cfharness-portal", "/etc/cfharness/realms", "/private/var/db/cfharness-portal"):
        assert r in s["filesystem"]["denyRead"] and r in s["filesystem"]["denyWrite"], r
    rules = admin_shared_deny_rules()
    for tool in ("Read", "Grep", "Glob", "Edit", "Write"):
        assert any(x.startswith(f"{tool}(") and "cfharness-portal" in x for x in rules), tool
        assert any(x.startswith(f"{tool}(") and "/etc/cfharness/realms" in x for x in rules), tool


@pytest.mark.skipif(sys.platform == "win32", reason="macOS/Linux")
def test_sandbox_and_permission_deny_realm_logs(tmp_path, monkeypatch):
    """plan-studio-id-routing PR4: log launchd của portal/tunnel/router của mọi hệ khai trên máy vào denyRead/denyWrite + permissions.deny."""
    from cfharness.guard.runtime import admin_shared_deny_rules, sandbox_settings
    from cfharness.realm import config as RC

    root = tmp_path / "rr"
    (root / "etc" / "realms").mkdir(parents=True)
    monkeypatch.setenv("CFHARNESS_TEST_REALM_ROOT", str(root))
    (root / "etc" / "realms" / "tt.yml").write_text(RC.template("tt", zone="example.com"), encoding="utf-8")
    s = sandbox_settings(tmp_path / "hub", tmp_path / "hub.sock", {})
    for f in ("/var/log/cfharness-router-tt.log", "/var/log/cfharness-portal-tt.log", "/private/var/log/cfharness-tunnel-tt.log"):
        assert f in s["filesystem"]["denyRead"] and f in s["filesystem"]["denyWrite"], f
    rules = admin_shared_deny_rules()
    assert any(x.startswith("Read(") and "cfharness-router-tt.log" in x for x in rules)
