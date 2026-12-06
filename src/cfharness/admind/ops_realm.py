"""Thao tác `realm.*` — portal của một hệ gọi admind (plan-studio-portal §2.1, §5, §6.3, §6b.2).

Bất biến (kiểm ở `dispatch._handle_realm` + `realm_hub` dưới đây):
- CHỈ người gọi có uid = user dịch vụ của hệ (kernel báo) gọi được; SAC/root/user khác → `forbidden` (audit `denied`).
- Hệ của người gọi lấy từ UID, không bao giờ từ tham số. Mọi op chạm Studio nhận `hub_ref` (id `hub_users` trong sac.db) và chỉ chạy khi
  `hub_users.realm` = hệ của người gọi — Studio hệ khác, hub ngoài hệ hay id lạ đều `forbidden` cùng một thông điệp (không dò được).
- Không op nào nhận chuỗi lệnh; dữ liệu đẩy vào hub (sổ thành viên, quyền addon) đi qua stdin dạng JSON đã kiểm cấu trúc.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Literal

from pydantic import Field

from ..realm import ids as RI
from . import studio_jobs  # noqa: F401 — đăng ký loại job studio.*
from .db import new_id
from .ops import OpError, op
from .ops_lifecycle import RESERVED_USERS
from .ptypes import ObjId, OsUserAny, Params, clean_text

HubRef = ObjId
StudioId = str
REASON = Literal["maintenance", "budget", "security", "policy", "incident", "abuse", "owner_request", "other"]
ROLE = Literal["owner", "admin", "member", "viewer"]
LIVE = ("creating", "create_failed", "active", "suspended", "sleeping", "deleting", "revoked")
NOT_HERE = "không phải Studio của hệ này"
TRANSITIONS: dict[str, tuple[set[str], str]] = {
    "suspend": ({"active", "sleeping"}, "user.suspend"),
    "resume": ({"suspended"}, "user.resume"),
    "sleep": ({"active"}, "studio.sleep"),
    "wake": ({"sleeping"}, "studio.wake"),
    "delete": ({"active", "suspended", "sleeping", "create_failed", "revoked"}, "studio.delete"),
}


def realm_hub(ctx, hub_ref: str) -> dict[str, Any]:
    """Hàng `hub_users` của Studio — CHỈ khi thuộc đúng hệ của người gọi (op realm.* trên hub hệ khác → forbidden)."""
    u = ctx.db.one("SELECT * FROM hub_users WHERE id=? AND host_id=?", (hub_ref, ctx.db.host_id))
    if not u or not ctx.realm or u.get("realm") != ctx.realm.id:
        raise OpError("forbidden", NOT_HERE)
    return u


def _submit(ctx, kind_name: str, u: dict[str, Any], **extra: Any) -> dict[str, Any]:
    if ctx.state.jobs.busy(u["os_user"]):
        raise OpError("conflict", "Studio đang có thao tác chạy — thử lại sau")
    params = {"user_id": u["id"], "os_user": u["os_user"], "realm": ctx.realm.id, **extra}
    h = ctx.db.one("SELECT web_port FROM hubs WHERE user_id=?", (u["id"],))
    if h and h.get("web_port"):
        params.setdefault("web_port", h["web_port"])
    params.setdefault("shared_install", True)
    jid = ctx.state.jobs.submit(kind_name, target=u["os_user"], params=params, created_by=ctx.actor_id)
    ctx.job_id = jid
    return {"job_id": jid, "hub_ref": u["id"]}


def _transition(ctx, u: dict[str, Any], action: str, **extra: Any) -> dict[str, Any]:
    allowed, kind_name = TRANSITIONS[action]
    if u["state"] not in allowed:
        raise OpError("conflict", f"Studio đang ở trạng thái '{u['state']}' — không {action} được")
    return _submit(ctx, kind_name, u, **extra)


def _free_ports(ctx, lo: int, hi: int) -> tuple[int, int]:
    used: set[int] = set()
    for h in ctx.db.all("SELECT web_port, mcp_port FROM hubs"):
        used |= {int(x) for x in (h["web_port"], h["mcp_port"]) if x}
    for c in (ctx.state.extra.get("realms") or {}).values():
        used.add(int(c.portal_port))
    for p in range(lo, hi):
        if p not in used and p + 1 not in used and p + 1 <= hi:
            return p, p + 1
    raise OpError("conflict", f"hết cổng trống trong dải {lo}..{hi} của hệ")


# ============================================================================ tạo Studio (§5.1, §5.5)
class StudioCreateP(Params):
    studio_id: str = Field(pattern=RI.STUDIO_ID_PATTERN)
    slug: str = Field(min_length=3, max_length=40)
    name: str = Field(min_length=1, max_length=80)


@op("realm.studio_create", group="realm", risk="high", params=StudioCreateP, target=lambda p: p.studio_id, realm=True)
def studio_create(ctx, p: StudioCreateP) -> dict[str, Any]:
    """Tạo Studio: user macOS theo Studio ID, nhóm của hệ, cổng trong dải của hệ, tên miền trên tunnel của hệ, đăng nhập qua cổng."""
    from ..realm.keys import key_id, read_public
    from ..realm.paths import RealmPaths
    from .machine import machine
    from .ops_domains import check_sub
    from .ops_system import setting

    cfg = ctx.realm
    if not RI.valid_slug(p.slug) or p.slug in cfg.reserved_labels():
        raise OpError("invalid", "tên miền Studio không hợp lệ hoặc là tên dành riêng")
    os_user = RI.os_user_for(p.studio_id, cfg.os_user_prefix)
    if os_user in RESERVED_USERS:
        raise OpError("invalid", "Studio ID trùng tên dành riêng")
    z = ctx.db.one("SELECT id, name, cf_zone_id FROM zones WHERE name=?", (cfg.zone,))
    if not z or not z["cf_zone_id"]:
        raise OpError("conflict", f"zone {cfg.zone} chưa khai/xác minh trong SAC (Tên miền → Zone)")
    check_sub(ctx.db, p.slug, z["id"])
    n_realm = ctx.db.one("SELECT COUNT(*) n FROM hub_users WHERE realm=? AND state!='deleted'", (cfg.id,))["n"]
    if n_realm >= cfg.limits.max_studios:
        raise OpError("conflict", "hệ đã đủ số Studio tối đa", {"reason": "realm_full"})
    n_all = ctx.db.one("SELECT COUNT(*) n FROM hub_users WHERE realm IS NOT NULL AND state!='deleted'")["n"]
    if n_all >= int(setting(ctx.db, "machine.max_studios")):
        raise OpError("conflict", "máy đã đủ số Studio tối đa", {"reason": "machine_full"})
    if ctx.db.one("SELECT id FROM hub_users WHERE (host_id=? AND os_user=? OR studio_id=?) AND state!='deleted'",
                  (ctx.db.host_id, os_user, p.studio_id)):
        raise OpError("conflict", "Studio ID đã dùng")
    if machine(ctx.state).os_user_exists(os_user):
        raise OpError("conflict", "Studio ID đã dùng")
    pub = read_public(RealmPaths.of(cfg.id))
    if not pub:
        raise OpError("conflict", "hệ chưa có khoá ký handoff — chạy `cfharness realm init <hệ> --write`")
    web, mcp = _free_ports(ctx, *cfg.port_range)
    now, uid, did = ctx.state.clock(), new_id("u"), new_id("d")
    name = clean_text(p.name)
    fqdn = f"{p.slug}.{cfg.zone}"
    with ctx.db.tx() as c:
        c.execute("INSERT INTO hub_users(id, host_id, os_user, full_name, email, state, created_at, created_by, realm, studio_id) "
                  "VALUES (?,?,?,?, '', 'creating', ?, ?, ?, ?)", (uid, ctx.db.host_id, os_user, name, now, ctx.actor_id, cfg.id, p.studio_id))
        c.execute("INSERT INTO hubs(id, host_id, user_id, web_port, mcp_port, version, install_kind, realm) VALUES (?,?,?,?,?,?,'system',?)",
                  (f"hub_{uid[-16:]}", ctx.db.host_id, uid, web, mcp, str(setting(ctx.db, "defaults.version")).lstrip("v"), cfg.id))
        # tên miền của Studio đã xoá (revoked) giữ UNIQUE(zone_id, sub) — gỡ dòng cũ để dùng lại slug (lịch sử còn ở audit)
        c.execute("DELETE FROM domains WHERE zone_id=? AND sub=? AND state='revoked'", (z["id"], p.slug))
        c.execute("INSERT INTO domains(id, host_id, hub_user_id, zone_id, sub, kind, ingress_service, state, created_at) "
                  "VALUES (?,?,?,?,?,'hub',?,'creating',?)", (did, ctx.db.host_id, uid, z["id"], p.slug, f"http://127.0.0.1:{web}", now))
    params = {"user_id": uid, "os_user": os_user, "full_name": f"cfharness Studio {p.studio_id}", "web_port": web, "mcp_port": mcp,
              "fqdn": fqdn, "domain_id": did, "realm": cfg.id, "studio_id": p.studio_id, "slug": p.slug, "shared_install": True,
              "create_manager": False, "workspace": setting(ctx.db, "defaults.workspace_root"), "portal_pubkey": pub,
              "portal_kid": key_id(pub), "teams": []}
    jid = ctx.state.jobs.submit("studio.create", target=os_user, params=params, created_by=ctx.actor_id)
    ctx.job_id = jid
    return {"job_id": jid, "hub_ref": uid, "fqdn": fqdn, "web_port": web}


# ============================================================================ trạng thái / danh sách
class HubRefP(Params):
    hub_ref: HubRef


@op("realm.studio_list", group="realm", risk="read", realm=True)
def studio_list(ctx, p) -> list[dict[str, Any]]:
    """Studio của hệ (đối chiếu với portal.db): hub_ref, trạng thái, cổng web, tên miền, lần thấy cuối."""
    rows = ctx.db.all("SELECT u.id AS hub_ref, u.state, u.studio_id, u.created_at, h.web_port, h.last_seen, h.status, "
                      "(SELECT d.sub FROM domains d WHERE d.hub_user_id=u.id AND d.kind='hub' AND d.state!='revoked' LIMIT 1) AS slug "
                      "FROM hub_users u LEFT JOIN hubs h ON h.user_id=u.id WHERE u.realm=? ORDER BY u.created_at", (ctx.realm.id,))
    return rows  # studio_id NULL = hub nhập từ trước (import_existing)


@op("realm.studio_get", group="realm", risk="read", params=HubRefP, target=lambda p: p.hub_ref, realm=True)
def studio_get(ctx, p: HubRefP) -> dict[str, Any]:
    """Trạng thái một Studio + job gần nhất (màn tiến độ tạo Studio)."""
    u = realm_hub(ctx, p.hub_ref)
    jobs = ctx.state.jobs.list(target=u["os_user"], limit=1)
    j = ctx.state.jobs.get(jobs[0]["id"]) if jobs else None
    steps = [{"name": s["name"], "title": s["title"], "state": s["state"]} for s in (j or {}).get("steps", [])]
    return {"hub_ref": u["id"], "state": u["state"], "hub_id": _hub_id(u["os_user"]),
            "job": {"id": j["id"], "kind": j["kind"], "state": j["state"], "error": j.get("error"), "steps": steps,
                    "created_at": j.get("created_at")} if j else None}


def _hub_id(os_user: str) -> str:
    """`aud` của token handoff = `admin_overview.hub_id(HUB_HOME)` của Studio (HUB_HOME mặc định `~/.cfharness`, S2)."""
    from pathlib import Path

    from ..admin_overview import hub_id
    from .lifecycle import home

    return hub_id(Path(home(os_user)) / ".cfharness")


def _create_job(ctx, u: dict[str, Any]) -> dict[str, Any] | None:
    for j in ctx.state.jobs.list(target=u["os_user"], limit=20):
        if j["kind"] == "studio.create":
            return j
    return None


@op("realm.studio_retry", group="realm", risk="normal", params=HubRefP, target=lambda p: p.hub_ref, realm=True)
def studio_retry(ctx, p: HubRefP) -> dict[str, Any]:
    """Thử lại job tạo Studio đang lỗi — làm tiếp từ bước lỗi (check/apply của job chạy lại được)."""
    u = realm_hub(ctx, p.hub_ref)
    j = _create_job(ctx, u)
    if u["state"] != "create_failed" or not j or j["state"] != "failed":
        raise OpError("conflict", "Studio không ở trạng thái tạo lỗi")
    ctx.db.exec("UPDATE hub_users SET state='creating' WHERE id=? AND state='create_failed'", (u["id"],))
    ctx.state.jobs.retry(j["id"])
    ctx.job_id = j["id"]
    return {"job_id": j["id"], "hub_ref": u["id"]}


@op("realm.studio_cancel", group="realm", risk="high", params=HubRefP, target=lambda p: p.hub_ref, realm=True)
def studio_cancel(ctx, p: HubRefP) -> dict[str, Any]:
    """Huỷ Studio tạo lỗi (chưa có dữ liệu người dùng): huỷ job + dọn các bước đã làm (undo) → trả lại địa chỉ."""
    u = realm_hub(ctx, p.hub_ref)
    j = _create_job(ctx, u)
    if u["state"] != "create_failed" or not j or j["state"] != "failed":
        raise OpError("conflict", "Chỉ huỷ được Studio tạo chưa xong")
    try:
        res = ctx.state.jobs.cancel(j["id"], cleanup=True)
    except ValueError as e:
        raise OpError("conflict", str(e)) from None
    return {"hub_ref": u["id"], "undone": res.get("undone", [])}


# ============================================================================ khoá / mở / ngủ / đánh thức / xoá (§5.2, Q8)
class SuspendP(HubRefP):
    reason_code: REASON = "other"


@op("realm.studio_suspend", group="realm", risk="high", params=SuspendP, target=lambda p: p.hub_ref, realm=True)
def studio_suspend(ctx, p: SuspendP) -> dict[str, Any]:
    """Khoá Studio: ESTOP + huỷ phiên + dừng web."""
    rc = p.reason_code if p.reason_code in ("maintenance", "budget", "security", "policy", "incident") else "other"
    return _transition(ctx, realm_hub(ctx, p.hub_ref), "suspend", reason_code=rc)


@op("realm.studio_resume", group="realm", risk="high", params=HubRefP, target=lambda p: p.hub_ref, realm=True)
def studio_resume(ctx, p: HubRefP) -> dict[str, Any]:
    """Mở khoá Studio."""
    return _transition(ctx, realm_hub(ctx, p.hub_ref), "resume")


@op("realm.studio_sleep", group="realm", risk="normal", params=HubRefP, target=lambda p: p.hub_ref, realm=True)
def studio_sleep(ctx, p: HubRefP) -> dict[str, Any]:
    """Cho Studio ngủ (dừng daemon/web, không còn tiến trình)."""
    return _transition(ctx, realm_hub(ctx, p.hub_ref), "sleep")


@op("realm.studio_wake", group="realm", risk="normal", params=HubRefP, target=lambda p: p.hub_ref, realm=True)
def studio_wake(ctx, p: HubRefP) -> dict[str, Any]:
    """Đánh thức Studio (khi handoff)."""
    return _transition(ctx, realm_hub(ctx, p.hub_ref), "wake")


class DeleteP(HubRefP):
    confirm_slug: str = Field(min_length=1, max_length=63)


@op("realm.studio_delete", group="realm", risk="high", params=DeleteP, target=lambda p: p.hub_ref, realm=True)
def studio_delete(ctx, p: DeleteP) -> dict[str, Any]:
    """Xoá Studio: thu hồi tên miền + bootout → sao lưu (mã hoá) → xoá user macOS. Portal giữ thời gian chờ 7 ngày trước khi gọi."""
    u = realm_hub(ctx, p.hub_ref)
    d = ctx.db.one("SELECT sub FROM domains WHERE hub_user_id=? AND kind='hub' AND state!='revoked' ORDER BY created_at DESC LIMIT 1",
                   (u["id"],))
    if d and d["sub"] != p.confirm_slug:
        raise OpError("invalid", "tên miền xác nhận không khớp")
    return _transition(ctx, u, "delete")


class SessionsRevokeP(HubRefP):
    account_id: str | None = Field(default=None, pattern=RI.ACCOUNT_ID_RE.pattern)


@op("realm.sessions_revoke", group="realm", risk="normal", params=SessionsRevokeP, target=lambda p: p.hub_ref, realm=True)
def sessions_revoke(ctx, p: SessionsRevokeP) -> dict[str, Any]:
    """Huỷ phiên hub: của một tài khoản (hub hỗ trợ) — không thì huỷ MỌI phiên (khởi động lại web, chặt hơn chứ không lỏng hơn)."""
    u = realm_hub(ctx, p.hub_ref)
    r = ctx.state.runner
    if p.account_id:
        res = r.cfh(u["os_user"], "studio", "sessions-revoke", p.account_id, timeout=60)  # hub: RPC studio.sessions_revoke (S2)
        if res.ok:
            return {"scope": "account"}
    r.run(["launchctl", "kickstart", "-k", f"system/com.cfharness.web.{u['os_user']}"], timeout=30)
    return {"scope": "all"}


# ============================================================================ đẩy sổ thành viên / quyền addon vào hub (§6.3, §6b.2)
class Member(Params):
    account_id: str = Field(pattern=RI.ACCOUNT_ID_RE.pattern)
    role: ROLE
    name: str = Field(default="", max_length=120)
    email: str = Field(default="", max_length=254)


class MembersPushP(HubRefP):
    roster_seq: int = Field(ge=1, le=2**53)
    members: list[Member] = Field(max_length=1000)


def _push(ctx, u: dict[str, Any], sub: str, payload: dict[str, Any]) -> dict[str, Any]:
    res = ctx.state.runner.cfh(u["os_user"], "studio", sub, "--stdin", stdin=json.dumps(payload, ensure_ascii=False), timeout=60)
    if not res.ok:
        raise OpError("failed", "hub chưa nhận được (hub cần bản có hỗ trợ Studio nhiều người dùng, hoặc đang ngủ)",
                      {"rc": res.rc})
    return {"ok": True}


@op("realm.members_push", group="realm", risk="normal", params=MembersPushP, target=lambda p: p.hub_ref, realm=True)
def members_push(ctx, p: MembersPushP) -> dict[str, Any]:
    """Đẩy sổ thành viên (roster_seq tăng dần) vào hub → RPC hub `studio.members_sync` (HUMAN_ONLY)."""
    u = realm_hub(ctx, p.hub_ref)
    if not any(m.role == "owner" for m in p.members):
        raise OpError("invalid", "Studio phải có ít nhất một chủ")
    if len({m.account_id for m in p.members}) != len(p.members):
        raise OpError("invalid", "tài khoản trùng trong sổ")
    members = [{"account_id": m.account_id, "role": m.role, "name": clean_text(m.name), "email": m.email.strip().lower()} for m in p.members]
    return _push(ctx, u, "members-sync", {"realm": ctx.realm.id, "roster_seq": p.roster_seq, "members": members})


class EntitlementsPushP(HubRefP):
    seq: int = Field(ge=1, le=2**53)
    studio: dict[str, Any] = Field(default_factory=dict)              # addon cấp Studio — theo CHỦ Studio
    people: dict[str, dict[str, Any]] = Field(default_factory=dict)   # account_id → addon cấp người


def _check_addons(values: dict[str, Any], scope: str) -> dict[str, Any]:
    from ..realm.store import ADDON_CATALOG, PortalStore, StoreError

    out: dict[str, Any] = {}
    for k, v in values.items():
        meta = ADDON_CATALOG.get(k)
        if meta is None or meta[1] != scope:
            raise OpError("invalid", f"addon không hợp lệ cho phạm vi {scope}: {k[:40]}")
        try:
            out[k] = PortalStore.check_addon_value(meta[0], v)
        except StoreError as e:
            raise OpError("invalid", f"{k}: {e}") from None
    return out


@op("realm.entitlements_push", group="realm", risk="normal", params=EntitlementsPushP, target=lambda p: p.hub_ref, realm=True)
def entitlements_push(ctx, p: EntitlementsPushP) -> dict[str, Any]:
    """Đẩy quyền addon hiệu lực vào hub → `studio.entitlements_sync` (ghi policy/entitlements.json, thuộc bản chuẩn toàn vẹn)."""
    u = realm_hub(ctx, p.hub_ref)
    if len(p.people) > 1000:
        raise OpError("invalid", "quá nhiều người")
    people = {}
    for aid, vals in p.people.items():
        if not RI.ACCOUNT_ID_RE.match(aid):
            raise OpError("invalid", "mã tài khoản không hợp lệ")
        people[aid] = _check_addons(vals, "person")
    return _push(ctx, u, "entitlements-sync", {"realm": ctx.realm.id, "seq": p.seq, "studio": _check_addons(p.studio, "studio"),
                                               "people": people})


@op("realm.set_portal_pubkey", group="realm", risk="high", params=HubRefP, target=lambda p: p.hub_ref, realm=True)
def set_portal_pubkey(ctx, p: HubRefP) -> dict[str, Any]:
    """Đặt lại khoá công khai handoff của hệ vào hub (sau xoay khoá). Khoá đọc từ dữ liệu của hệ trên máy — không nhận từ tham số."""
    from ..realm.keys import key_id, read_public
    from ..realm.paths import RealmPaths

    u = realm_hub(ctx, p.hub_ref)
    pub = read_public(RealmPaths.of(ctx.realm.id))
    if not pub:
        raise OpError("conflict", "hệ chưa có khoá ký handoff")
    res = ctx.state.runner.cfh(u["os_user"], "config", "set", "web.portal.pubkey", pub, timeout=60)
    if not res.ok:
        raise OpError("failed", "không đặt được web.portal.pubkey")
    ctx.state.runner.run(["launchctl", "kickstart", "-k", f"system/com.cfharness.web.{u['os_user']}"], timeout=30)
    return {"kid": key_id(pub)}


# ============================================================================ nhập hub cũ (§5.3)
class ImportP(Params):
    os_user: OsUserAny


@op("realm.import_existing", group="realm", risk="high", params=ImportP, target=lambda p: p.os_user, realm=True)
def import_existing(ctx, p: ImportP) -> dict[str, Any]:
    """Gắn hub có sẵn (tên miền thuộc zone của hệ, chưa thuộc hệ nào) vào hệ — giữ user macOS + tên miền cũ, không đổi zone.
    Chuyển hostname sang tunnel của hệ: `realm.infra` in kế hoạch lệnh (S7); bật đăng nhập qua cổng: `realm.portal_enable`."""
    u = ctx.db.one("SELECT * FROM hub_users WHERE host_id=? AND os_user=? AND state NOT IN ('deleted')", (ctx.db.host_id, p.os_user))
    if not u or (u.get("realm") and u["realm"] != ctx.realm.id):
        raise OpError("forbidden", NOT_HERE)
    d = ctx.db.one("SELECT d.sub FROM domains d JOIN zones z ON z.id=d.zone_id WHERE d.hub_user_id=? AND d.kind='hub' "
                   "AND d.state!='revoked' AND z.name=? ORDER BY d.created_at LIMIT 1", (u["id"], ctx.realm.zone))
    if not d:
        raise OpError("forbidden", NOT_HERE)
    if u["state"] not in ("active", "suspended"):
        raise OpError("conflict", f"hub đang ở trạng thái '{u['state']}'")
    with ctx.db.tx() as c:
        c.execute("UPDATE hub_users SET realm=? WHERE id=?", (ctx.realm.id, u["id"]))
        c.execute("UPDATE hubs SET realm=? WHERE user_id=?", (ctx.realm.id, u["id"]))
    return {"hub_ref": u["id"], "slug": d["sub"], "email": u.get("email") or "", "full_name": u.get("full_name") or "", "state": u["state"],
            "hub_id": _hub_id(u["os_user"])}


# ============================================================================ số liệu máy (§6b.1 — chỉ số, không dữ liệu hệ khác)
_NUM = re.compile(r"([\d.]+)M")


def _sysctl(ctx, key: str) -> str:
    r = ctx.state.runner.run(["sysctl", "-n", key], timeout=10) if ctx.state.runner else None
    return (r.out or "").strip() if r is not None and r.ok else ""


@op("realm.machine_stats", group="realm", risk="read", realm=True)
def machine_stats(ctx, p) -> dict[str, Any]:
    """RAM/swap/CPU/đĩa của máy + số Studio của hệ mình theo trạng thái + tổng Studio của máy (chỉ con số)."""
    from .machine import machine
    from .ops_system import setting

    out: dict[str, Any] = {}
    mem = _sysctl(ctx, "hw.memsize")
    out["ram_total_gb"] = round(int(mem) / 2**30, 1) if mem.isdigit() else None
    sw = [float(x) for x in _NUM.findall(_sysctl(ctx, "vm.swapusage"))[:3]]
    out["swap"] = {"total_mb": sw[0], "used_mb": sw[1]} if len(sw) >= 2 else None
    try:
        la = os.getloadavg()
        out["load"] = [round(x, 2) for x in la]
    except (OSError, AttributeError):
        out["load"] = None
    out["cpus"] = os.cpu_count()
    out["disk"] = machine(ctx.state).disk()
    by_state = {r["state"]: int(r["n"]) for r in ctx.db.all("SELECT state, COUNT(*) n FROM hub_users WHERE realm=? GROUP BY state",
                                                             (ctx.realm.id,))}
    total = ctx.db.one("SELECT COUNT(*) n FROM hub_users WHERE realm IS NOT NULL AND state!='deleted'")["n"]
    out["studios"] = {"by_state": by_state, "realm_max": ctx.realm.limits.max_studios}
    out["machine"] = {"studios": int(total), "max_studios": int(setting(ctx.db, "machine.max_studios"))}
    return out
