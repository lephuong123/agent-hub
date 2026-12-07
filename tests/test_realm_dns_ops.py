"""plan-studio-id-routing PR5: công cụ vận hành DNS của hệ — `realmops.dns_wildcard_check` (CHỈ ĐỌC) và
`realmops.decommission_plan|apply` (dọn hostname cũ: chỉ xoá theo `dns_record_id` ĐÃ LƯU + đích đúng tunnel hệ, không bao giờ theo tên;
ingress sửa MỘT lần + MỘT kickstart). Cloudflare/runner/máy GIẢ — không gọi cloudflared/launchctl/Cloudflare thật."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from cfharness.admind.client import AdmindClient
from cfharness.admind.dispatch import Peer
from cfharness.admind.runner import Result
from cfharness.admind.tunnel import Ingress

from test_realm_admind import CC_TUN, TT_TUN, env, realm_root, realm_yaml, write_realms  # noqa: F401 — fixture dùng chung

TARGET = f"{TT_TUN}.cfargotunnel.com"
SID_A, SID_B, SID_C, SID_D, SID_E = "st_aaaaaaaaaa", "st_bbbbbbbbbb", "st_cccccccccc", "st_dddddddddd", "st_eeeeeeeeee"


def root_ok(env, op, params=None):
    res = env.disp.handle({"op": op, "params": params or {}}, Peer(uid=0, root=True))
    assert res["ok"], res
    return res["result"]


def rec(rid, name, typ="CNAME", content=TARGET, proxied=True, **kw):
    return {"id": rid, "name": name, "type": typ, "content": content, "proxied": proxied, **kw}


# ============================================================================ dns-wildcard --check
def test_wildcard_check_ok_read_only(env):
    m, cf, r = env.fakes
    cf.records["zid1"] = [rec("r1", "tools.example.com", content="other.cfargotunnel.com"), rec("r2", "example.com", "A", "1.2.3.4"),
                          rec("r3", "example.com", "MX", "mx.example.com"), rec("r4", "example.com", "TXT", "v=spf1 -all"),
                          rec("r5", "_dmarc.example.com", "TXT", "v=DMARC1; p=none")]
    before = json.dumps(cf.records, sort_keys=True)
    n = len(r.calls)
    out = root_ok(env, "realmops.dns_wildcard_check", {"realm": "tt"})
    assert out["verdict"] == "ok" and out["zone"] == "example.com" and out["tunnel_target"] == TARGET
    assert out["mail"] == {"mx": True, "spf": True, "dmarc": True} and not out["reasons"]
    assert {(e["name"], e["type"]) for e in out["explicit"]} >= {("tools.example.com", "CNAME"), ("example.com", "A")}
    assert out["command"] == f"cloudflared tunnel route dns {TT_TUN} '*.example.com'" and "--overwrite-dns" not in json.dumps(out)
    # CHỈ ĐỌC: không ghi DNS, không chạy lệnh
    assert json.dumps(cf.records, sort_keys=True) == before and len(r.calls) == n
    assert {c for c, _ in cf.calls} <= {"dns_list"}


def test_wildcard_check_existing_foreign_wildcard_stops(env):
    m, cf, r = env.fakes
    cf.records["zid1"] = [rec("w", "*.example.com", content="somewhere-else.example.net")]
    out = root_ok(env, "realmops.dns_wildcard_check", {"realm": "tt"})
    assert out["verdict"] == "stop" and out["command"] is None
    assert any("không ghi đè" in x for x in out["reasons"])
    assert {c for c, _ in cf.calls} <= {"dns_list"}


def test_wildcard_check_present_and_st_records(env):
    m, cf, r = env.fakes
    cf.records["zid1"] = [rec("w", "*.example.com", proxied=False), rec("s1", "st-aaaaaaaaaa.example.com")]
    out = root_ok(env, "realmops.dns_wildcard_check", {"realm": "tt"})
    assert out["verdict"] == "present" and out["command"] is None
    assert any("CHƯA bật proxy" in x for x in out["reasons"]) and any("decommission-hostnames" in x for x in out["reasons"])
    assert any("MX" in x for x in out["reasons"])  # thiếu MX/SPF/_dmarc tường minh → nhắc
    # bản ghi st-* trỏ chỗ khác → DỪNG
    cf.records["zid1"].append(rec("s2", "st-bbbbbbbbbb.example.com", "A", "6.6.6.6"))
    out = root_ok(env, "realmops.dns_wildcard_check", {"realm": "tt"})
    assert out["verdict"] == "stop" and any("st-bbbbbbbbbb.example.com" in x for x in out["reasons"])


def test_wildcard_check_root_only(env):
    assert env.err("realmops.dns_wildcard_check", {"realm": "tt"}, as_="boss") == "forbidden"
    assert env.rerr("tt", "realmops.dns_wildcard_check", {"realm": "tt"}) == "forbidden"  # user dịch vụ hệ cũng không
    res = env.disp.handle({"op": "realmops.dns_wildcard_check", "params": {"realm": "zz"}}, Peer(uid=0, root=True))
    assert res["error"]["code"] == "not_found"


# ============================================================================ decommission-hostnames
def _hub(env, sid, os_user, sub, *, rid=None, state="active", kind="hub", sub_zone="example.com"):
    db = env.state.db
    uid = "u_" + sid[3:].ljust(16, "0")
    db.exec("INSERT INTO hub_users(id, host_id, os_user, realm, studio_id, state, created_at) VALUES (?, ?, ?, 'tt', ?, ?, 0)",
            (uid, db.host_id, os_user, sid, state))
    zid = db.one("SELECT id FROM zones WHERE name=?", (sub_zone,))["id"]
    db.exec("INSERT INTO domains(id, host_id, hub_user_id, zone_id, sub, kind, state, dns_record_id, created_at) VALUES "
            "(?, ?, ?, ?, ?, ?, 'healthy', ?, 0)", ("d_" + sid[3:].ljust(16, "0"), db.host_id, uid, zid, sub, kind, rid))
    return uid


def _origin(r, os_user, origin):
    r.on(lambda a, u=os_user: f"/Users/{u}/" in " ".join(a) and "config get web.public_origin" in " ".join(a),
         Result(0, json.dumps(origin) + "\n", ""))


def _ingress(env, *hosts):
    cfg = env.realms["tt"]
    ing = Ingress.parse(Path(cfg.ingress_path).read_text(encoding="utf-8"))
    for h, port in hosts:
        ing.set(h, f"http://127.0.0.1:{port}")
    Path(cfg.ingress_path).write_text(ing.dump(), encoding="utf-8")


@pytest.fixture
def scene(env):
    """5 hub nhập của hệ tt:
    a — đã chuyển sang st-<id>, record id đã lưu, đích đúng tunnel hệ → XOÁ;
    b — record id đã lưu nhưng bản ghi giờ trỏ tunnel KHÁC → bỏ qua;
    c — không có dns_record_id (dù Cloudflare có bản ghi cùng tên, đích đúng) → bỏ qua, không xoá theo tên;
    d — hub VẪN dùng hostname cũ → bỏ qua;
    e — không đọc được public_origin (lệnh lỗi) → bỏ qua (fail-closed)."""
    m, cf, r = env.fakes
    st = lambda sid: f"https://st-{sid[3:]}.example.com"
    _hub(env, SID_A, "hub_a", "cua", rid="ra")
    _hub(env, SID_B, "hub_b", "cub", rid="rb")
    _hub(env, SID_C, "hub_c", "cuc", rid=None)
    _hub(env, SID_D, "hub_d", "cud", rid="rd")
    _hub(env, SID_E, "hub_e", "cue", rid="re")
    cf.records["zid1"] = [rec("ra", "cua.example.com"), rec("rb", "cub.example.com", content=f"{CC_TUN}.cfargotunnel.com"),
                          rec("rc", "cuc.example.com"), rec("rd", "cud.example.com"), rec("re", "cue.example.com"),
                          rec("x1", "tools.example.com", content="other.cfargotunnel.com"), rec("x2", "example.com", "A", "1.2.3.4")]
    _origin(r, "hub_a", st(SID_A))
    _origin(r, "hub_b", st(SID_B))
    _origin(r, "hub_c", st(SID_C))
    _origin(r, "hub_d", "https://cud.example.com")
    r.on(lambda a: "/Users/hub_e/" in " ".join(a) and "config get" in " ".join(a), Result(1, "", "daemon dừng"))
    _ingress(env, ("cua.example.com", 8801), ("cub.example.com", 8802), ("cud.example.com", 8804))
    return m, cf, r


def _by(out):
    return {i["fqdn"]: i for i in out["items"]}


def test_decommission_plan_is_dry_run(env, scene):
    m, cf, r = scene
    cfg = env.realms["tt"]
    before_ing = Path(cfg.ingress_path).read_text()
    before = json.dumps(cf.records, sort_keys=True)
    out = root_ok(env, "realmops.decommission_plan", {"realm": "tt"})
    it = _by(out)
    assert it["cua.example.com"]["dns"]["action"] == "delete" and it["cua.example.com"]["ingress"]["action"] == "remove"
    assert it["cua.example.com"]["public_origin"] == "https://st-aaaaaaaaaa.example.com" and it["cua.example.com"]["studio_id"] == SID_A
    assert it["cub.example.com"]["dns"]["action"] == "skip" and "không phải tunnel của hệ" in it["cub.example.com"]["dns"]["why"]
    assert it["cuc.example.com"]["dns"]["action"] == "skip" and "không xoá theo tên" in it["cuc.example.com"]["dns"]["why"]
    assert not it["cud.example.com"]["eligible"] and "VẪN dùng" in it["cud.example.com"]["reason"]
    assert not it["cue.example.com"]["eligible"] and "không đọc được" in it["cue.example.com"]["reason"]
    assert out["dns_deletes"] == 1 and out["kickstart"] is True and out["ingress_removes"] == 2
    # chạy thử: không xoá DNS, không sửa ingress, không kickstart, không đổi DB
    assert json.dumps(cf.records, sort_keys=True) == before and Path(cfg.ingress_path).read_text() == before_ing
    assert not any(c == "dns_delete" for c, _ in cf.calls) and not r.ran("kickstart") and not r.ran("ingress validate")
    assert env.state.db.one("SELECT COUNT(*) n FROM domains WHERE state='revoked'")["n"] == 0


def test_decommission_apply_deletes_only_by_id_and_target(env, scene):
    m, cf, r = scene
    cfg = env.realms["tt"]
    out = root_ok(env, "realmops.decommission_apply", {"realm": "tt"})
    # CHỈ xoá record "ra" (id đã lưu + đích tunnel hệ); cùng tên khác đích / không id → còn nguyên; app khác + apex không đụng
    deletes = [a for c, a in cf.calls if c == "dns_delete"]
    assert deletes == [("zid1", "ra")]
    left = {x["id"] for x in cf.records["zid1"]}
    assert left == {"rb", "rc", "rd", "re", "x1", "x2"}
    assert not any(c == "dns_find" or c == "cname" for c, _ in cf.calls)
    # ingress: MỘT lần sửa (validate một lần) + MỘT kickstart tunnel hệ; luật portal + host hub còn dùng giữ nguyên
    assert sum(1 for a, _ in r.calls if "ingress" in a and "validate" in a) == 1
    kicks = [a for a, _ in r.calls if a[:2] == ["launchctl", "kickstart"]]
    assert kicks == [["launchctl", "kickstart", "-k", f"system/{cfg.tunnel_label}"]]
    hosts = Ingress.parse(Path(cfg.ingress_path).read_text()).hosts()
    assert "cua.example.com" not in hosts and "cub.example.com" not in hosts
    assert "cud.example.com" in hosts and cfg.portal_host in hosts
    it = _by(out)
    assert it["cua.example.com"]["revoked"] is True and it["cua.example.com"]["dns"]["done"] is True
    st = {r_["sub"]: r_["state"] for r_ in env.state.db.all("SELECT sub, state FROM domains")}
    assert st == {"cua": "revoked", "cub": "healthy", "cuc": "healthy", "cud": "healthy", "cue": "healthy"}
    # chạy lại: idempotent — không còn gì để xoá, không kickstart thêm
    n_kick = len(kicks)
    out2 = root_ok(env, "realmops.decommission_apply", {"realm": "tt"})
    assert out2["dns_deletes"] == 0 and len([a for a, _ in r.calls if a[:2] == ["launchctl", "kickstart"]]) == n_kick + 0
    assert "cua.example.com" not in _by(out2)


def test_decommission_record_renamed_not_deleted(env, scene):
    """Record id đã lưu nay mang tên KHÁC (người đổi trên dashboard) → không xoá."""
    m, cf, r = scene
    for x in cf.records["zid1"]:
        if x["id"] == "ra":
            x["name"] = "app-moi.example.com"
    out = root_ok(env, "realmops.decommission_apply", {"realm": "tt"})
    assert _by(out)["cua.example.com"]["dns"]["action"] == "skip"
    assert not any(c == "dns_delete" for c, _ in cf.calls)


def test_decommission_ingress_failure_deletes_nothing(env, scene):
    m, cf, r = scene
    r.on(lambda a: "ingress" in a and "validate" in a, Result(1, "", "bad"))
    res = env.disp.handle({"op": "realmops.decommission_apply", "params": {"realm": "tt"}}, Peer(uid=0, root=True))
    assert res["ok"] is False and "chưa xoá DNS" in res["error"]["message"]
    assert not any(c == "dns_delete" for c, _ in cf.calls) and not r.ran("kickstart")
    assert env.state.db.one("SELECT COUNT(*) n FROM domains WHERE state='revoked'")["n"] == 0


def test_decommission_never_touches_apex_or_portal(env):
    m, cf, r = env.fakes
    _hub(env, SID_A, "hub_a", "@", rid="ra")
    _hub(env, SID_B, "hub_b", "hub", rid="rb")  # = host cổng của hệ
    cf.records["zid1"] = [rec("ra", "example.com"), rec("rb", "hub.example.com")]
    out = root_ok(env, "realmops.decommission_apply", {"realm": "tt"})
    assert all(not i["eligible"] for i in out["items"]) and not any(c == "dns_delete" for c, _ in cf.calls)
    assert not r.ran("kickstart")


def test_decommission_explicit_st_record_needs_wildcard(env, realm_root):
    """Bản ghi `st-<id>` tường minh (Studio tạo giữa PR1 và PR2): hub dùng đúng địa chỉ đó — chỉ dọn khi wildcard DNS + ingress → router."""
    m, cf, r = env.fakes
    env.realms = write_realms(realm_root, tt=realm_yaml("tt", "example.com", TT_TUN, 8800, 8899, 8702, 413) + "router_port: 8705\n")
    env.state.extra["realms"] = env.realms
    cfg = env.realms["tt"]
    _hub(env, SID_A, "hub_a", "st-aaaaaaaaaa", rid="ra")
    _origin(r, "hub_a", "https://st-aaaaaaaaaa.example.com")
    cf.records["zid1"] = [rec("ra", "st-aaaaaaaaaa.example.com")]
    _ingress(env, ("st-aaaaaaaaaa.example.com", 8801))
    out = root_ok(env, "realmops.decommission_plan", {"realm": "tt"})
    it = out["items"][0]
    assert not it["eligible"] and "wildcard" in it["reason"]  # ingress có luật router nhưng chưa có CNAME *.example.com
    cf.records["zid1"].append(rec("w", "*.example.com"))
    out = root_ok(env, "realmops.decommission_apply", {"realm": "tt"})
    it = out["items"][0]
    assert it["eligible"] and it["dns"]["done"] is True and [a for c, a in cf.calls if c == "dns_delete"] == [("zid1", "ra")]
    hosts = Ingress.parse(Path(cfg.ingress_path).read_text()).hosts()
    assert "st-aaaaaaaaaa.example.com" not in hosts and hosts.get("*.example.com") == "http://127.0.0.1:8705"
    assert {x["id"] for x in cf.records["zid1"]} == {"w"}


def test_decommission_root_only(env):
    assert env.err("realmops.decommission_apply", {"realm": "tt"}, as_="boss") == "forbidden"
    assert env.rerr("tt", "realmops.decommission_apply", {"realm": "tt"}) == "forbidden"
    assert env.rerr("tt", "realmops.decommission_plan", {"realm": "tt"}) == "forbidden"


# ============================================================================ CLI
@pytest.fixture
def cli(env, monkeypatch):
    from cfharness.realm import cli as RCLI

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(RCLI, "_admind", lambda: AdmindClient(transport=lambda req: env.disp.handle(req, Peer(uid=0, root=True))))
    from cfharness.cli import main

    return main


def test_cli_dns_wildcard(env, cli, capsys):
    m, cf, r = env.fakes
    assert cli(["realm", "dns-wildcard", "tt", "--check"]) == 0
    o = capsys.readouterr().out
    assert "CÓ THỂ thêm wildcard" in o and f"cloudflared tunnel route dns {TT_TUN} '*.example.com'" in o and "--overwrite-dns" not in o
    cf.records["zid1"] = [rec("w", "*.example.com", content="x.example.net")]
    assert cli(["realm", "dns-wildcard", "tt", "--check"]) == 3
    assert "DỪNG" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli(["realm", "dns-wildcard", "tt"])  # thiếu --check


def test_cli_decommission_dry_run_then_write(env, scene, cli, capsys):
    m, cf, r = scene
    assert cli(["realm", "decommission-hostnames", "--realm", "tt"]) == 0
    o = capsys.readouterr().out
    assert "CHẠY THỬ" in o and "--write" in o and "XOÁ record ra" in o and "MỘT lần kickstart" in o
    assert not any(c == "dns_delete" for c, _ in cf.calls)
    assert cli(["realm", "decommission-hostnames", "--realm", "tt", "--write"]) == 0
    assert "ĐÃ GHI" in capsys.readouterr().out
    assert [a for c, a in cf.calls if c == "dns_delete"] == [("zid1", "ra")]


def test_cli_requires_root(env, cli, monkeypatch, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 501)
    assert cli(["realm", "decommission-hostnames", "--realm", "tt"]) == 2
    assert "root" in capsys.readouterr().err


def test_infra_no_overwrite_dns_hint(env):
    _hub(env, SID_A, "hub_a", "cua", rid="ra")
    out = env.rok("tt", "realm.infra")
    s = json.dumps(out, ensure_ascii=False)
    assert "--overwrite-dns" not in s and "decommission-hostnames --realm tt" in s
