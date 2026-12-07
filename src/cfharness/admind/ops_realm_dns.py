"""Công cụ vận hành DNS của hệ (plan-studio-id-routing PR5) — CHỈ root trên máy (`cfharness realm dns-wildcard|decommission-hostnames`).

- `realmops.dns_wildcard_check{realm}` — CHỈ ĐỌC (chỉ lời gọi GET tới Cloudflare): zone đã có `*` chưa, bản ghi tường minh, không có
  `st-*`, `_dmarc`/SPF/MX tường minh. Kết luận `ok` (thêm wildcard được) | `present` (đã đặt đúng) | `stop` (KHÔNG thêm — dùng
  domain riêng làm `studio_suffix`). Không bao giờ ghi DNS; lệnh gợi ý không có `--overwrite-dns`.
- `realmops.decommission_plan{realm}` (đọc) / `realmops.decommission_apply{realm}` (ghi) — dọn hostname CŨ của hub thuộc hệ (hub nhập
  từ trước / Studio tạo trước PR2) sau khi hub đã chuyển sang `st-<id>`. Bất biến:
  * chỉ xoá CNAME theo `domains.dns_record_id` ĐÃ LƯU và chỉ khi bản ghi đó (đọc lại theo ID) đúng tên, là CNAME, đích ĐÚNG
    `<tunnel_id hệ>.cfargotunnel.com` — KHÔNG BAO GIỜ khớp theo tên; không có ID → bỏ qua (người gỡ tay);
  * không bao giờ đụng apex, host portal, luật wildcard;
  * hub còn dùng địa chỉ đó (`web.public_origin`) hoặc không đọc được cấu hình hub (hub chưa xoá) → bỏ qua (fail-closed); NGOẠI LỆ:
    bản ghi `st-<id>` tường minh (Studio tạo giữa PR1 và PR2) — dọn được khi hub dùng đúng địa chỉ đó NHƯNG chỉ khi wildcard DNS
    `*.<studio_suffix>` → tunnel hệ + luật ingress wildcard → router đều đã có (đường thay thế chạy rồi mới gỡ đường cũ);
  * ingress của hệ sửa MỘT lần (validate → thay → MỘT lần kickstart), TRƯỚC khi xoá DNS — lỗi ingress → dừng, không xoá gì;
  * `apply` tự tính lại kế hoạch (không nhận danh sách từ người gọi).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import Field

from ..realm.config import ID_RE
from ..realm.ids import host_label
from .ops import OpError, op
from .ptypes import Params

RealmId = Annotated[str, Field(pattern=ID_RE.pattern)]


class RealmP(Params):
    realm: RealmId


def _cfg(ctx, realm: str) -> Any:
    cfg = (ctx.state.extra.get("realms") or {}).get(realm)
    if cfg is None:
        raise OpError("not_found", f"admind chưa nạp cấu hình hệ {realm} (thêm /etc/cfharness/realms/{realm}.yml rồi khởi động lại admind)")
    return cfg


def _cf(ctx) -> Any:
    from .cloudflare import from_state

    return from_state(ctx.state)


def _target(cfg: Any) -> str:
    return f"{cfg.tunnel_id}.cfargotunnel.com"


def _name(rec: dict[str, Any]) -> str:
    return str(rec.get("name") or "").strip().lower().rstrip(".")


def _brief(rec: dict[str, Any], *, content: bool = False) -> dict[str, Any]:
    out = {"name": _name(rec), "type": str(rec.get("type") or "")}
    if content:
        out.update(content=str(rec.get("content") or "")[:255], proxied=bool(rec.get("proxied")), comment=str(rec.get("comment") or "")[:100])
    return out


def _zone_for(cf: Any, suffix: str) -> tuple[str, str]:
    """Zone Cloudflare chứa `suffix` (thử suffix rồi các tên cha) → (tên zone, zone id)."""
    parts = suffix.split(".")
    for i in range(len(parts) - 1):
        name = ".".join(parts[i:])
        zid = cf.zone_id(name)
        if zid:
            return name, zid
    raise OpError("not_found", f"tài khoản Cloudflare (token trong vault) không quản lý zone nào chứa {suffix}")


# ============================================================================ dns-wildcard --check (CHỈ ĐỌC)
@op("realmops.dns_wildcard_check", group="realm", risk="read", params=RealmP, root_only=True, target=lambda p: p.realm)
def dns_wildcard_check(ctx, p: RealmP) -> dict[str, Any]:
    """Kiểm zone trước khi đặt wildcard `*.<studio_suffix>` của hệ — chỉ đọc DNS, không ghi gì."""
    from .cloudflare import CloudflareError

    cfg = _cfg(ctx, p.realm)
    suffix = cfg.studio_suffix
    cf = _cf(ctx)
    try:
        zone, zid = _zone_for(cf, suffix)
        recs = cf.dns_list(zid)
    except CloudflareError as e:
        raise OpError("failed", str(e)[:300]) from None
    target = _target(cfg)
    wild_name = f"*.{suffix}"
    wildcard = [r for r in recs if _name(r) == wild_name]
    other_wild = [_brief(r) for r in recs if _name(r).startswith("*.") and _name(r) != wild_name]
    st_recs, explicit = [], []
    for r in recs:
        n = _name(r)
        if n == wild_name:
            continue
        if n.endswith("." + suffix) and n[: -len(suffix) - 1].startswith("st-"):
            st_recs.append(r)
        elif n == suffix or n.endswith("." + suffix):
            explicit.append(_brief(r))
    reasons: list[str] = []
    verdict = "ok"
    if wildcard:
        ours = all(r.get("type") == "CNAME" and str(r.get("content") or "").lower() == target for r in wildcard)
        if ours:
            verdict = "present"
            if not all(r.get("proxied") for r in wildcard):
                reasons.append(f"{wild_name} trỏ đúng tunnel nhưng CHƯA bật proxy (đám mây cam) — bật proxy trên dashboard")
        else:
            verdict = "stop"
            reasons.append(f"zone đã có {wild_name} KHÔNG trỏ tunnel của hệ — không ghi đè; dùng một domain riêng làm studio_suffix")
    foreign_st = [r for r in st_recs if not (r.get("type") == "CNAME" and str(r.get("content") or "").lower() == target)]
    if foreign_st:
        verdict = "stop"
        reasons.append("zone có bản ghi st-* không trỏ tunnel của hệ: " + ", ".join(_name(r) for r in foreign_st[:10]))
    elif st_recs:
        reasons.append("còn bản ghi st-* tường minh (trỏ tunnel của hệ) từ trước PR2 — dọn bằng decommission-hostnames sau khi wildcard chạy")
    names = {(_name(r), str(r.get("type") or "")) for r in recs}
    txt_apex = [str(r.get("content") or "") for r in recs if _name(r) == zone and r.get("type") == "TXT"]
    mail = {"mx": (zone, "MX") in names, "spf": any("v=spf1" in t.lower() for t in txt_apex),
            "dmarc": (f"_dmarc.{zone}", "TXT") in names}
    for k, label in (("mx", f"MX của {zone}"), ("spf", f"TXT SPF của {zone}"), ("dmarc", f"TXT _dmarc.{zone}")):
        if not mail[k]:
            reasons.append(f"chưa có {label} tường minh — kiểm lại thư của zone (tên lạ trong zone sẽ trả 404 của router thay vì NXDOMAIN)")
    if other_wild:
        reasons.append("zone có wildcard khác (không ảnh hưởng *." + suffix + "): " + ", ".join(w["name"] for w in other_wild[:10]))
    out: dict[str, Any] = {
        "realm": cfg.id, "zone": zone, "studio_suffix": suffix, "tunnel_target": target, "verdict": verdict, "reasons": reasons,
        "wildcard": [_brief(r, content=True) for r in wildcard], "st_records": [_brief(r, content=True) for r in st_recs],
        "other_wildcards": other_wild, "explicit": sorted(explicit, key=lambda x: (x["name"], x["type"])), "mail": mail,
        "records_total": len(recs), "command": None,
    }
    if verdict == "ok":
        out["command"] = f"cloudflared tunnel route dns {cfg.tunnel_id} '{wild_name}'"
    return out


# ============================================================================ decommission-hostnames
def _hub_origin(ctx, os_user: str) -> str | None:
    """`web.public_origin` hiện tại của hub (chạy `cfharness config get` dưới user hub — chỉ đọc); không đọc được → None."""
    r = ctx.state.runner.cfh(os_user, "config", "get", "web.public_origin", "--json", timeout=30)
    if not r.ok or not (r.out or "").strip():
        return None
    try:
        v = json.loads(r.out.strip())
    except ValueError:
        return None
    return v if isinstance(v, str) else ("" if v is None else None)


def _host_of(origin: str | None) -> str | None:
    if not origin:
        return None
    try:
        return (urlsplit(origin).hostname or "").lower() or None
    except ValueError:
        return None


def _plan(ctx, cfg: Any) -> dict[str, Any]:
    from .cloudflare import CloudflareError
    from .tunnel import Ingress, IngressError

    target = _target(cfg)
    try:
        ing = Ingress.parse(Path(cfg.ingress_path).read_text(encoding="utf-8"))
        realm_hosts: dict[str, str] | None = ing.hosts()
    except (OSError, IngressError):
        realm_hosts = None
    shared_hosts: dict[str, str] = {}
    sp = ctx.db.get_setting("cf.ingress_path")
    if sp:
        try:
            shared_hosts = Ingress.parse(Path(sp).read_text(encoding="utf-8")).hosts()
        except (OSError, IngressError):
            shared_hosts = {}
    rows = ctx.db.all("SELECT d.id, d.sub, d.kind, d.state, d.dns_record_id, d.access_app_id, z.name AS zone, z.cf_zone_id, "
                      "u.os_user, u.studio_id, u.state AS ustate FROM domains d JOIN zones z ON z.id=d.zone_id "
                      "JOIN hub_users u ON u.id=d.hub_user_id WHERE u.realm=? AND u.host_id=? AND d.state!='revoked' "
                      "ORDER BY z.name, d.sub", (cfg.id, ctx.db.host_id))
    cf = None
    wild: dict[str, Any] = {}

    def wildcard_ok() -> tuple[bool, str]:
        """Wildcard đã chạy: luật ingress `*.<suffix>` → router + CNAME `*.<suffix>` → tunnel hệ (đọc theo tên — chỉ để KIỂM, không xoá)."""
        if "v" not in wild:
            nonlocal cf
            name = f"*.{cfg.studio_suffix}"
            if not cfg.router_port or realm_hosts is None or realm_hosts.get(name) != f"http://127.0.0.1:{cfg.router_port}":
                wild["v"] = (False, f"ingress của hệ chưa có luật {name} → router")
            else:
                try:
                    cf = cf or _cf(ctx)
                    _zn, zid = _zone_for(cf, cfg.studio_suffix)
                    recs = cf.dns_find(zid, name)
                except (CloudflareError, OpError) as e:
                    recs, wild["v"] = [], (False, f"không đọc được wildcard DNS: {str(e)[:200]}")
                if "v" not in wild:
                    ok = bool(recs) and all(x.get("type") == "CNAME" and str(x.get("content") or "").lower() == target for x in recs)
                    wild["v"] = (ok, "" if ok else f"chưa có CNAME {name} → {target} (chạy dns-wildcard --check)")
        return wild["v"]

    items: list[dict[str, Any]] = []
    for r in rows:
        fqdn = r["zone"] if r["sub"] == "@" else f"{r['sub']}.{r['zone']}"
        it: dict[str, Any] = {"domain_id": r["id"], "fqdn": fqdn, "studio_id": r["studio_id"], "os_user": r["os_user"],
                              "hub_state": r["ustate"], "public_origin": None, "dns": {"action": "skip", "record_id": r["dns_record_id"]},
                              "ingress": {"action": "none"}, "in_shared_ingress": fqdn in shared_hosts, "eligible": False, "reason": "",
                              "notes": []}
        items.append(it)
        if r["sub"] == "@" or "*" in fqdn or fqdn in (cfg.zone, cfg.portal_host) or fqdn == cfg.studio_suffix:
            it["reason"] = "apex / host cổng / wildcard — không bao giờ đụng"
            continue
        if r["ustate"] != "deleted":
            origin = _hub_origin(ctx, r["os_user"])
            it["public_origin"] = origin
            if origin is None:
                it["reason"] = "không đọc được web.public_origin của hub — bỏ qua (kiểm hub rồi chạy lại)"
                continue
            if _host_of(origin) == fqdn:
                st_host = bool(r["studio_id"]) and fqdn == f"{host_label(r['studio_id'])}.{cfg.studio_suffix}"
                if not st_host:
                    it["reason"] = "hub VẪN dùng địa chỉ này — bật đăng nhập qua cổng (chuyển sang st-<ID>) trước"
                    continue
                ok, why = wildcard_ok()
                if not ok:
                    it["reason"] = f"bản ghi st-<ID> tường minh — chỉ dọn sau khi wildcard + router chạy: {why}"
                    continue
                it["notes"].append("bản ghi st-<ID> tường minh — sau khi dọn, Studio đi qua wildcard + router (cùng địa chỉ)")
        it["eligible"] = True
        if realm_hosts is not None and fqdn in realm_hosts:
            it["ingress"] = {"action": "remove", "service": realm_hosts[fqdn]}
        if it["in_shared_ingress"]:
            it["notes"].append(f"còn trong ingress của tunnel chung ({sp}) — gỡ tay ở đó")
        if r["access_app_id"]:
            it["notes"].append("còn ứng dụng Cloudflare Access — gỡ ở SAC (Tên miền)")
        rid = r["dns_record_id"]
        if not rid:
            it["dns"] = {"action": "skip", "record_id": None, "why": "không có dns_record_id đã lưu — không xoá theo tên; gỡ tay nếu cần"}
            continue
        if not r["cf_zone_id"]:
            it["dns"] = {"action": "skip", "record_id": rid, "why": f"zone {r['zone']} chưa xác minh với Cloudflare"}
            continue
        try:
            cf = cf or _cf(ctx)
            rec = cf.dns_get(r["cf_zone_id"], rid)
        except (CloudflareError, OpError) as e:
            it["dns"] = {"action": "skip", "record_id": rid, "why": f"không đọc được bản ghi: {str(e)[:200]}"}
            continue
        if rec is None:
            it["dns"] = {"action": "gone", "record_id": rid, "why": "bản ghi không còn trên Cloudflare"}
            continue
        content = str(rec.get("content") or "").lower()
        why = ""
        if str(rec.get("id") or "") != rid:
            why = "ID bản ghi trả về không khớp"
        elif _name(rec) != fqdn:
            why = f"bản ghi ID này giờ mang tên {_name(rec)} — không xoá"
        elif rec.get("type") != "CNAME":
            why = f"bản ghi là {rec.get('type')}, không phải CNAME"
        elif content != target:
            why = f"đích {content or '?'} không phải tunnel của hệ ({target}) — gỡ bằng SAC (Tên miền › Thu hồi)"
        it["dns"] = ({"action": "skip", "record_id": rid, "why": why} if why else
                     {"action": "delete", "record_id": rid, "zone_id": r["cf_zone_id"], "content": content})
    return {"realm": cfg.id, "tunnel_target": target, "ingress_path": cfg.ingress_path, "tunnel_label": cfg.tunnel_label,
            "ingress_ok": realm_hosts is not None, "items": items,
            "dns_deletes": sum(1 for i in items if i["dns"]["action"] == "delete"),
            "ingress_removes": sum(1 for i in items if i["ingress"]["action"] == "remove"),
            "kickstart": any(i["ingress"]["action"] == "remove" for i in items)}


@op("realmops.decommission_plan", group="realm", risk="read", params=RealmP, root_only=True, audit_read=True, target=lambda p: p.realm)
def decommission_plan(ctx, p: RealmP) -> dict[str, Any]:
    """Kế hoạch dọn hostname cũ của hub thuộc hệ (chạy thử — không ghi DNS/ingress/DB)."""
    return _plan(ctx, _cfg(ctx, p.realm))


@op("realmops.decommission_apply", group="realm", risk="high", params=RealmP, root_only=True, target=lambda p: p.realm)
def decommission_apply(ctx, p: RealmP) -> dict[str, Any]:
    """Dọn hostname cũ: MỘT lần sửa ingress (+ MỘT kickstart) rồi xoá CNAME theo record id đã lưu — tính lại kế hoạch ngay lúc chạy."""
    from .cloudflare import CloudflareError
    from .tunnel import IngressError, TunnelConfig

    cfg = _cfg(ctx, p.realm)
    plan = _plan(ctx, cfg)
    remove = [i["fqdn"] for i in plan["items"] if i["ingress"]["action"] == "remove"]
    plan["ingress_changed"] = False
    if remove:
        def mcp_ports() -> set[int]:
            return {int(r["mcp_port"]) for r in ctx.db.all("SELECT mcp_port FROM hubs WHERE mcp_port IS NOT NULL")}

        def mutate(ing: Any) -> bool:
            changed = False
            for h in remove:
                changed = ing.remove(h) or changed
            return changed

        try:
            res = TunnelConfig(cfg.ingress_path, ctx.state.runner, forbidden_ports=mcp_ports, label=cfg.tunnel_label).apply(mutate)
        except IngressError as e:
            raise OpError("failed", f"sửa ingress lỗi — chưa xoá DNS nào: {e}") from None
        plan["ingress_changed"] = bool(res.get("changed"))
    cf = None
    for it in plan["items"]:
        d = it["dns"]
        if d["action"] == "delete":
            try:
                cf = cf or _cf(ctx)
                cf.dns_delete(d["zone_id"], d["record_id"])
                d["done"] = True
            except (CloudflareError, OpError) as e:
                d["done"], d["error"] = False, str(e)[:200]
        dns_ok = d["action"] == "gone" or d.get("done") is True
        if it["eligible"] and dns_ok:
            ctx.db.exec("UPDATE domains SET state='revoked', dns_record_id=NULL, ingress_service=NULL WHERE id=?", (it["domain_id"],))
            it["revoked"] = True
    return plan


__all__ = ["decommission_apply", "decommission_plan", "dns_wildcard_check"]
