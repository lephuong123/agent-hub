"""Cấu hình hệ (realm) — `/etc/cfharness/realms/<id>.yml` (plan-studio-portal §2.1).

```yaml
id: tt                                  # 2–8 ký tự [a-z0-9], bắt đầu bằng chữ (khớp tên file)
zone: trungtamdhs.com
portal_host: hub.trungtamdhs.com        # phải thuộc zone (Q1)
display_name: Trung tâm DHS
branding: {short_name: DHS, accent: "#1f6feb", logo: logo-tt.svg}
tunnel_id: 0b6a…-uuid                   # tunnel Cloudflare RIÊNG của hệ
tunnel_ingress: /etc/cfharness/tunnels/tt.yml   # tuỳ chọn (mặc định theo id)
port_range: [8800, 8999]                # cổng web/MCP của Studio trong hệ
portal_port: 8702                       # web portal (loopback)
router_port: 8703                       # router Studio (loopback, tuỳ chọn — 0/không khai = chưa cài router)
studio_suffix: trungtamdhs.com          # tuỳ chọn, mặc định = zone: origin Studio `https://st-<id>.<studio_suffix>`
os_user_prefix: s                       # user macOS = <prefix> + 10 ký tự của Studio ID (§5.5)
service_uid: 413                        # uid user dịch vụ _cfh_p<id> (cài đặt)
limits: {max_studios: 200, max_active_studios: 40, signups_per_ip_day: 5, sleep_after_days: 7}
```
Bộ nạp KHÔNG tin file: pydantic `extra=forbid`, mọi chuỗi qua regex; ngoài test, file phải chủ root và không ghi được bởi nhóm/khác
(`O_NOFOLLOW`, ≤ 64 KB). `load_all` kiểm chéo: zone, hậu tố Studio, host portal, tunnel, dải cổng, cổng portal/router, uid dịch vụ KHÔNG trùng giữa các hệ.

`studio_suffix` + `router_port` (plan-studio-id-routing PR3): mọi Studio của hệ ở `st-<id>.<studio_suffix>` — MỘT bản ghi DNS wildcard
`*.<studio_suffix>` + MỘT luật ingress wildcard → router (`cfharness realm router`, `realm/router.py`) trên `127.0.0.1:<router_port>`.
`router_port` nằm NGOÀI `port_range` (như `portal_port`) để không bao giờ trùng cổng web/MCP admind cấp cho Studio.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator, model_validator

from . import paths as P

ID_RE = re.compile(r"^[a-z][a-z0-9]{1,7}$")
ZONE_PATTERN = r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){1,8}[a-z]{2,24}$"
HOST_PATTERN = ZONE_PATTERN
UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
MAX_BYTES = 64 * 1024
RESERVED_LABELS = ("hub", "www", "mail", "api", "admin", "superadmin", "smtp", "ftp", "ns1", "ns2", "status", "cdn", "static", "portal",
                   "auth", "login", "app", "s")

_CTRL = re.compile(r"[\x00-\x1f\x7f​-‏‪-‮⁦-⁩]")


class RealmConfigError(ValueError):
    pass


def check_id(realm: str) -> str:
    if not isinstance(realm, str) or not ID_RE.match(realm):
        raise RealmConfigError(f"mã hệ không hợp lệ: {realm!r} (2–8 ký tự a-z0-9, bắt đầu bằng chữ)")
    return realm


Zone = Annotated[str, StringConstraints(pattern=ZONE_PATTERN, to_lower=True, max_length=253)]


class Branding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    short_name: str = Field(default="", max_length=16)
    accent: str = Field(default="#1f6feb", pattern=r"^#[0-9a-fA-F]{6}$")
    logo: str = Field(default="", max_length=80, pattern=r"^$|^[a-z0-9][a-z0-9._-]{0,78}\.(svg|png|webp)$")

    @field_validator("short_name")
    @classmethod
    def _clean(cls, v: str) -> str:
        if _CTRL.search(v):
            raise ValueError("có ký tự điều khiển")
        return v.strip()


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    max_studios: int = Field(default=200, ge=1, le=10000)
    max_active_studios: int = Field(default=40, ge=1, le=10000)
    signups_per_ip_day: int = Field(default=5, ge=0, le=1000)
    sleep_after_days: int = Field(default=7, ge=1, le=365)


class RealmConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    zone: Zone
    portal_host: Annotated[str, StringConstraints(pattern=HOST_PATTERN, to_lower=True, max_length=253)] = ""
    display_name: str = Field(min_length=1, max_length=60)
    branding: Branding = Field(default_factory=Branding)
    tunnel_id: str = Field(pattern=UUID_PATTERN)
    tunnel_ingress: str = Field(default="", max_length=200, pattern=r"^$|^/[A-Za-z0-9_./-]+\.ya?ml$")
    port_range: tuple[int, int]
    portal_port: int = Field(ge=1024, le=65535)
    router_port: int = Field(default=0, ge=0, le=65535)  # 0 = chưa cài router (hệ cũ) — ingress/plist router chỉ sinh khi đã đặt
    studio_suffix: Annotated[str, StringConstraints(pattern=ZONE_PATTERN, to_lower=True, max_length=253)] = ""
    os_user_prefix: str = Field(default="s", pattern=r"^[a-z]{1,3}$")
    service_uid: int = Field(default=0, ge=0, le=499)  # 0 = chưa đặt (cài đặt sẽ hỏi); user dịch vụ ẩn: UID < 500
    limits: Limits = Field(default_factory=Limits)

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        return check_id(v)

    @field_validator("display_name")
    @classmethod
    def _name(cls, v: str) -> str:
        if _CTRL.search(v):
            raise ValueError("có ký tự điều khiển/vô hình")
        return v.strip()

    @model_validator(mode="before")
    @classmethod
    def _default_host(cls, data: Any) -> Any:
        if isinstance(data, dict) and not data.get("portal_host") and isinstance(data.get("zone"), str):
            data = {**data, "portal_host": "hub." + data["zone"].strip().lower()}
        if isinstance(data, dict) and not data.get("studio_suffix") and isinstance(data.get("zone"), str):
            data = {**data, "studio_suffix": data["zone"].strip().lower()}
        return data

    @model_validator(mode="after")
    def _cross(self) -> "RealmConfig":
        host = self.portal_host
        if host == self.zone or not host.endswith("." + self.zone):
            raise ValueError(f"portal_host ({host}) phải là tên miền con của zone {self.zone}")
        lo, hi = self.port_range
        if not (1024 <= lo < hi <= 65535) or hi - lo < 1:
            raise ValueError("port_range phải là [lo, hi] với 1024 ≤ lo < hi ≤ 65535")
        if lo <= self.portal_port <= hi:
            raise ValueError("portal_port không được nằm trong port_range của Studio")
        if self.router_port:
            if self.router_port < 1024:
                raise ValueError("router_port phải ≥ 1024")
            if self.router_port == self.portal_port:
                raise ValueError("router_port không được trùng portal_port")
            if lo <= self.router_port <= hi:
                raise ValueError("router_port không được nằm trong port_range của Studio")
        if self.studio_suffix == host or self.studio_suffix.endswith("." + host):
            raise ValueError("studio_suffix không được là host portal (hay tên miền con của nó)")
        return self

    # ------------------------------------------------------------------ suy ra
    @property
    def service_user(self) -> str:
        return f"_cfh_p{self.id}"

    @property
    def group(self) -> str:
        """Nhóm macOS của user Studio thuộc hệ."""
        return f"cfh-realm-{self.id}"

    @property
    def portal_label(self) -> str:
        return f"com.cfharness.portal.{self.id}"

    @property
    def tunnel_label(self) -> str:
        return f"com.cfharness.tunnel.{self.id}"

    @property
    def tunnel_name(self) -> str:
        return f"cfharness-{self.id}"

    @property
    def ingress_path(self) -> str:
        if self.tunnel_ingress:
            return self.tunnel_ingress
        t = P._test_root()
        return str((t / "etc" / "tunnels" / f"{self.id}.yml") if t is not None else Path("/etc/cfharness/tunnels") / f"{self.id}.yml")

    @property
    def issuer(self) -> str:
        """`iss` của token handoff (S2) — hệ, không phải host (Q4: token hệ A không mở Studio hệ B)."""
        return f"cfharness-realm:{self.id}"

    @property
    def portal_origin(self) -> str:
        return f"https://{self.portal_host}"

    def studio_origin(self, studio_id: str) -> str:
        """Origin của một Studio trong hệ: `https://st-<id>.<studio_suffix>` (plan-studio-id-routing; mặc định suffix = zone)."""
        from .ids import studio_origin

        return studio_origin(studio_id, self.studio_suffix)

    @property
    def router_label(self) -> str:
        return f"com.cfharness.router.{self.id}"

    def reserved_labels(self) -> set[str]:
        out = set(RESERVED_LABELS)
        out.add(self.portal_host[: -len(self.zone) - 1].split(".")[-1])
        return out

    def public(self) -> dict[str, Any]:
        """Bản hiển thị (không có gì bí mật)."""
        d = self.model_dump()
        d.update(service_user=self.service_user, group=self.group, ingress_path=self.ingress_path, portal_label=self.portal_label,
                 tunnel_label=self.tunnel_label, router_label=self.router_label, issuer=self.issuer)
        return d


# ============================================================================ đọc file
def _read(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise RealmConfigError(f"không có cấu hình hệ {path}") from None
    except OSError as e:
        raise RealmConfigError(f"không mở được {path}: {e.strerror}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RealmConfigError(f"{path} không phải file thường")
        if not P.testing() and hasattr(os, "geteuid"):
            if st.st_uid != 0 or st.st_mode & 0o022:
                raise RealmConfigError(f"{path} phải thuộc root và không ghi được bởi nhóm/khác (chmod 644)")
        data = os.read(fd, MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_BYTES:
        raise RealmConfigError(f"{path} lớn quá {MAX_BYTES} byte")
    return data.decode("utf-8")


def parse(text: str, *, expect_id: str | None = None) -> RealmConfig:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise RealmConfigError(f"YAML hỏng: {e}") from None
    if not isinstance(raw, dict):
        raise RealmConfigError("cấu hình hệ phải là object")
    try:
        cfg = RealmConfig.model_validate(raw)
    except ValidationError as e:
        errs = "; ".join(f"{'.'.join(str(x) for x in er['loc']) or '(gốc)'}: {er['msg']}" for er in e.errors()[:8])
        raise RealmConfigError(f"cấu hình hệ không hợp lệ — {errs}") from None
    if expect_id is not None and cfg.id != expect_id:
        raise RealmConfigError(f"id trong file ({cfg.id}) khác tên file ({expect_id})")
    return cfg


def load(realm: str) -> RealmConfig:
    check_id(realm)
    return parse(_read(P.realms_dir() / f"{realm}.yml"), expect_id=realm)


def realm_ids() -> list[str]:
    d = P.realms_dir()
    try:
        names = sorted(x.name for x in d.iterdir())
    except OSError:
        return []
    return [n[:-4] for n in names if n.endswith(".yml") and ID_RE.match(n[:-4])]


def check_disjoint(cfgs: list[RealmConfig]) -> None:
    """Hai hệ độc lập (Q4): không chung zone, host portal, tunnel, file ingress, cổng, uid dịch vụ."""
    seen: dict[str, str] = {}

    def claim(kind: str, val: Any, rid: str) -> None:
        key = f"{kind}:{val}"
        if key in seen and seen[key] != rid:
            raise RealmConfigError(f"hệ {rid} và {seen[key]} dùng chung {kind} ({val})")
        seen[key] = rid

    for c in cfgs:
        claim("zone", c.zone, c.id)
        claim("portal_host", c.portal_host, c.id)
        claim("tunnel_id", c.tunnel_id, c.id)
        claim("ingress", c.ingress_path, c.id)
        claim("portal_port", c.portal_port, c.id)
        claim("studio_suffix", c.studio_suffix, c.id)
        if c.router_port:
            claim("router_port", c.router_port, c.id)
        if c.service_uid:
            claim("service_uid", c.service_uid, c.id)
    for i, a in enumerate(cfgs):
        for b in cfgs[i + 1:]:
            if a.port_range[0] <= b.port_range[1] and b.port_range[0] <= a.port_range[1]:
                raise RealmConfigError(f"dải cổng của hệ {a.id} và {b.id} chồng nhau")
            for c, o in ((a, b), (b, a)):
                if o.port_range[0] <= c.portal_port <= o.port_range[1]:
                    raise RealmConfigError(f"cổng portal của hệ {c.id} nằm trong dải cổng của hệ {o.id}")
                if c.router_port and (o.port_range[0] <= c.router_port <= o.port_range[1] or c.router_port in (o.portal_port, o.router_port)):
                    raise RealmConfigError(f"cổng router của hệ {c.id} trùng cổng/dải cổng của hệ {o.id}")
            names = {("zone", a.zone), ("studio_suffix", a.studio_suffix)}
            for kb, vb in (("zone", b.zone), ("studio_suffix", b.studio_suffix)):
                for ka, va in names:
                    if va == vb or va.endswith("." + vb) or vb.endswith("." + va):
                        if (ka, kb) == ("zone", "zone"):
                            continue  # báo ở dưới (giữ thông điệp cũ)
                        raise RealmConfigError(f"{ka} của hệ {a.id} và {kb} của hệ {b.id} trùng hoặc lồng nhau")
            if a.zone.endswith("." + b.zone) or b.zone.endswith("." + a.zone):
                raise RealmConfigError(f"zone của hệ {a.id} và {b.id} lồng nhau")


def load_all(*, strict: bool = True) -> dict[str, RealmConfig]:
    """Mọi hệ khai trên máy. `strict=False`: bỏ qua file hỏng (admind vẫn chạy cho hệ còn lại) — lỗi trả trong `errors`."""
    out: dict[str, RealmConfig] = {}
    for rid in realm_ids():
        try:
            out[rid] = load(rid)
        except RealmConfigError:
            if strict:
                raise
    check_disjoint(list(out.values()))
    return out


_PORTS_CACHE: dict[str, Any] = {"dir": None, "at": 0.0, "ports": ()}
PORTS_TTL_S = 5.0


def service_ports() -> tuple[int, ...]:
    """Cổng loopback của dịch vụ MỌI hệ khai trên máy (portal + router) — guard cấm agent nhắm tới (Bash/WebFetch tới
    `127.0.0.1:<cổng>` → `admin_shared`; sandbox vốn đã chặn TCP localhost). Đọc file cấu hình (0644) theo từng hệ, bỏ qua file hỏng;
    cache `PORTS_TTL_S` giây (guard gọi mỗi lần kiểm)."""
    import time

    now, where = time.monotonic(), str(P.realms_dir())
    if _PORTS_CACHE.get("dir") == where and now - float(_PORTS_CACHE["at"]) < PORTS_TTL_S:
        return tuple(_PORTS_CACHE["ports"])
    ports: list[int] = []
    for rid in realm_ids():
        try:
            c = load(rid)
        except RealmConfigError:
            continue
        ports += [c.portal_port, *([c.router_port] if c.router_port else [])]
    out = tuple(dict.fromkeys(p for p in ports if isinstance(p, int) and p > 0))
    _PORTS_CACHE.update(dir=where, at=now, ports=out)
    return out


def template(realm: str, *, zone: str = "example.com") -> str:
    check_id(realm)
    return (f"# /etc/cfharness/realms/{realm}.yml — root:wheel 0644\n"
            f"id: {realm}\nzone: {zone}\nportal_host: hub.{zone}\ndisplay_name: \"{zone}\"\n"
            f"branding: {{short_name: \"{realm.upper()}\", accent: \"#1f6feb\", logo: \"\"}}\n"
            "tunnel_id: 00000000-0000-0000-0000-000000000000   # cloudflared tunnel create cfharness-" + realm + "\n"
            "port_range: [8800, 8999]\nportal_port: 8702\nrouter_port: 8703\nos_user_prefix: s\nservice_uid: 413\n"
            "limits: {max_studios: 200, max_active_studios: 40, signups_per_ip_day: 5, sleep_after_days: 7}\n")
