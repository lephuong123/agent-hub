"""plan-studio-id-routing PR2 — Studio không còn tên miền riêng: vòng đời Studio (job `studio.*` + op `realm.*`) KHÔNG BAO GIỜ chạm
Cloudflare / DNS / ingress / tunnel; `cname_upsert` (còn cho hub standalone) từ chối ghi đè CNAME không do cfharness tạo.

Quét mã nguồn + chạy job thật với runner/Cloudflare GIẢ (Cloudflare giả nổ ở MỌI lời gọi, import module tên miền bị chặn) — không mạng."""

from __future__ import annotations

import importlib.abc
import inspect
import re
import sys
from pathlib import Path

import pytest

from cfharness.admind import cloudflare as CF
from cfharness.admind import ops_realm, studio_jobs
from cfharness.admind.jobs import KINDS, Step
from cfharness.admind.ops_lifecycle import ADMIN_KEYS
from cfharness.studio.service import validate_setting

from test_realm_admind import HOST, SID, _studio, env, realm_root  # noqa: F401 — fixture + helper của test S1

SRC = Path(ops_realm.__file__).resolve().parent
DOMAIN_MODULES = ("cloudflare", "domain_steps", "tunnel", "ops_domains")
IMPORT_RE = re.compile(r"^\s*(from\s+\S*\b(" + "|".join(DOMAIN_MODULES) + r")\b|import\s+\S*\b(" + "|".join(DOMAIN_MODULES) + r")\b)",
                       re.M)
DOMAIN_NAMES = re.compile(r"\b(check_sub|DnsCreate|DnsDelete|IngressAdd|IngressRemove|HttpsCheck|AccessRemove|TunnelConfig|"
                          r"cname_upsert|from_state)\b|\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+domains\b")
# mọi loại job mà op `realm.*` có thể gửi (ops_realm.TRANSITIONS + tạo Studio)
STUDIO_KINDS = sorted({"studio.create", *(k for _, k in ops_realm.TRANSITIONS.values())})
PARAMS = {"user_id": "u_x", "os_user": "sabcdefgh23", "realm": "tt", "studio_id": "st_abcdefgh23", "web_port": 8800, "mcp_port": 8801}


def _step_sources(kind_name: str) -> dict[str, str]:
    """Mã nguồn của mọi lớp (kể cả lớp cha trong cfharness) của các bước trong job."""
    out: dict[str, str] = {}
    for step in KINDS[kind_name](dict(PARAMS)):
        for cls in type(step).__mro__:
            if cls in (Step, object) or not cls.__module__.startswith("cfharness."):
                continue
            out[f"{cls.__module__}.{cls.__qualname__}"] = inspect.getsource(cls)
    return out


def test_studio_modules_never_import_domain_code():
    """Đỏ nếu ai đó thêm lại `from .domain_steps …` / `cloudflare` / `tunnel` / `ops_domains` vào code vòng đời Studio."""
    for f in ("studio_jobs.py", "ops_realm.py"):
        text = (SRC / f).read_text(encoding="utf-8")
        assert not IMPORT_RE.search(text), f
        assert not DOMAIN_NAMES.search(text), (f, DOMAIN_NAMES.search(text))


@pytest.mark.parametrize("kind_name", STUDIO_KINDS)
def test_studio_job_steps_have_no_domain_code(kind_name):
    srcs = _step_sources(kind_name)
    assert srcs
    for name, src in srcs.items():
        assert not IMPORT_RE.search(src), (kind_name, name)
        assert not DOMAIN_NAMES.search(src), (kind_name, name, DOMAIN_NAMES.search(src))
    names = [s.name for s in KINDS[kind_name](dict(PARAMS))]
    assert not {"domain", "dns", "ingress", "https_check", "revoke_domains"} & set(names), names


def test_studio_job_hooks_have_no_domain_code():
    for hook in ("on_failure", "on_cancel"):
        fn = getattr(studio_jobs.k_studio_create, hook)
        src = inspect.getsource(fn)
        assert "domain" not in src, hook


# ============================================================================ chạy thật: Cloudflare giả nổ + chặn import module tên miền
class _Boom:
    def __getattr__(self, name):
        raise AssertionError(f"Studio gọi Cloudflare: {name}")


class _BlockDomainImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname.rsplit(".", 1)[-1] in DOMAIN_MODULES and fullname.startswith("cfharness.admind."):
            raise AssertionError(f"vòng đời Studio import {fullname}")
        return None


@pytest.fixture
def blocked(env, monkeypatch):  # noqa: F811 — sau env: dispatcher đã nạp mọi op (kể cả op tên miền của SAC)
    for m in DOMAIN_MODULES:
        monkeypatch.delitem(sys.modules, f"cfharness.admind.{m}", raising=False)
    finder = _BlockDomainImports()
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])
    yield


def test_studio_lifecycle_runs_without_cloudflare(env, blocked):  # noqa: F811
    env.state.cloudflare = _Boom()
    env.state.extra["http_probe"] = lambda host: pytest.fail(f"Studio dò HTTPS {host}")
    seen: list[tuple[int, str]] = []
    env.state.extra["local_probe"] = lambda port, host: seen.append((port, host)) or True
    out = env.rok("tt", "realm.studio_create", {"studio_id": SID, "name": "Không tên miền"})
    j = env.state.jobs.get(out["job_id"])
    assert j["state"] == "succeeded", j
    # kiểm web cục bộ với Host = địa chỉ Studio tính từ ID
    assert seen == [(out["web_port"], f"{HOST}.example.com")]
    for action in ("sleep", "wake", "suspend", "resume", "delete"):
        res = env.rok("tt", f"realm.studio_{action}", {"studio_id": SID})
        assert env.state.jobs.get(res["job_id"])["state"] == "succeeded", action
    assert env.state.db.one("SELECT COUNT(*) n FROM domains")["n"] == 0


def test_studio_create_cancel_never_touches_domains(env):  # noqa: F811
    from cfharness.admind.runner import Result

    env.state.cloudflare = _Boom()
    env.fakes[2].on("config set web.portal.realm", Result(1, "", "boom"))
    env.rok("tt", "realm.studio_create", {"studio_id": SID, "name": "Huỷ"})
    env.rok("tt", "realm.studio_cancel", {"studio_id": SID})
    assert env.state.db.one("SELECT state FROM hub_users WHERE studio_id=?", (SID,))["state"] == "deleted"
    assert env.state.db.one("SELECT COUNT(*) n FROM domains")["n"] == 0


def test_reconcile_does_not_flag_studio_without_domain(env):  # noqa: F811
    from cfharness.admind.health import reconcile

    _studio(env)
    issues = reconcile(env.state, None)
    assert not any(i["kind"] == "hub_without_domain" for i in issues)
    # hub standalone (không thuộc hệ) thiếu tên miền vẫn bị báo
    db = env.state.db
    db.exec("INSERT INTO hub_users(id, host_id, os_user, state, created_at) VALUES ('u_00000000000000c1', ?, 'an', 'active', 0)",
            (db.host_id,))
    assert [i["user"] for i in reconcile(env.state, None) if i["kind"] == "hub_without_domain"] == ["an"]


# ============================================================================ cấu hình: web.portal.studio_id
def test_portal_studio_id_config_key():
    assert re.match(ADMIN_KEYS["web.portal.studio_id"], "st_abcdefgh23")
    for bad in ("st_ABCDEFGH23", "st-abcdefgh23", "st_abc", "x"):
        assert not re.match(ADMIN_KEYS["web.portal.studio_id"], bad), bad
    validate_setting("web.portal.studio_id", "st_abcdefgh23")
    validate_setting("web.portal.studio_id", None)
    validate_setting("web.portal", {"realm": "tt", "studio_id": "st_abcdefgh23"})
    for bad in ("st_abcdefgh01", "st-abcdefgh23", 5, ""):
        with pytest.raises(ValueError):
            validate_setting("web.portal.studio_id", bad)


# ============================================================================ cname_upsert: không ghi đè CNAME không do cfharness tạo
class _Transport:
    def __init__(self, records: list[dict]) -> None:
        self.records = records
        self.writes: list[tuple[str, str, dict | None]] = []

    def __call__(self, method: str, path: str, body: dict | None):
        if method == "GET":
            return 200, {"success": True, "result": [dict(r) for r in self.records]}
        self.writes.append((method, path, body))
        return 200, {"success": True, "result": {"id": "new", **(body or {})}}


FQDN, TARGET = "app.example.com", "tun-1.cfargotunnel.com"


def _api(records):
    t = _Transport(records)
    return CF.CloudflareAPI("tok", transport=t), t


def test_cname_upsert_refuses_foreign_cname():
    api, t = _api([{"id": "r1", "type": "CNAME", "name": FQDN, "content": "khac.example.net", "proxied": True}])
    with pytest.raises(CF.CloudflareError, match="không do cfharness tạo"):
        api.cname_upsert("z", FQDN, TARGET)
    with pytest.raises(CF.CloudflareError):
        api.cname_upsert("z", FQDN, TARGET, record_id="r-khac")  # record id đã lưu không khớp
    # comment lạ (không phải của cfharness) cũng không đủ
    api, t2 = _api([{"id": "r1", "type": "CNAME", "name": FQDN, "content": "khac.example.net", "comment": "website"}])
    with pytest.raises(CF.CloudflareError):
        api.cname_upsert("z", FQDN, TARGET)
    assert t.writes == [] and t2.writes == []


def test_cname_upsert_refuses_other_record_types():
    api, t = _api([{"id": "r1", "type": "A", "name": FQDN, "content": "1.2.3.4", "comment": CF.COMMENT}])
    with pytest.raises(CF.CloudflareError, match="không ghi đè"):
        api.cname_upsert("z", FQDN, TARGET, record_id="r1")
    assert t.writes == []


def test_cname_upsert_updates_own_record_and_creates_new():
    api, t = _api([{"id": "r1", "type": "CNAME", "name": FQDN, "content": "cu.cfargotunnel.com", "proxied": True}])
    api.cname_upsert("z", FQDN, TARGET, record_id="r1")
    assert [(m, p) for m, p, _ in t.writes] == [("PUT", "/zones/z/dns_records/r1")]
    api, t = _api([{"id": "r2", "type": "CNAME", "name": FQDN, "content": "cu.cfargotunnel.com", "comment": CF.COMMENT}])
    api.cname_upsert("z", FQDN, TARGET)
    assert [(m, p) for m, p, _ in t.writes] == [("PUT", "/zones/z/dns_records/r2")]
    # đã đúng đích → giữ, không ghi
    api, t = _api([{"id": "r3", "type": "CNAME", "name": FQDN, "content": TARGET, "proxied": True}])
    assert api.cname_upsert("z", FQDN, TARGET)["id"] == "r3" and t.writes == []
    # chưa có → tạo mới, gắn comment của cfharness
    api, t = _api([])
    api.cname_upsert("z", FQDN, TARGET)
    assert t.writes[0][0] == "POST" and t.writes[0][2]["comment"] == CF.COMMENT
