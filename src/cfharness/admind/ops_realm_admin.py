"""Thao tác `realm.*` cho trang Admin của MỘT hệ (plan-studio-portal §6b.1, S6b) + chuyển hub cũ (§5.3, S7).

Cùng bất biến với `ops_realm.py`: chỉ user dịch vụ của hệ gọi được (dispatch `_handle_realm`), mọi op chạm Studio đi qua `realm_hub`
(Studio hệ khác / hub ngoài hệ = `forbidden` cùng câu). Thêm:

- **ESTOP của hệ** (`realm.estop_on|off|status`): cờ admin_control (`control/estop[.<user>]`) — scope `realm` = cờ riêng của từng Studio
  trong hệ, scope `machine` = cờ toàn máy. Bảng `realm_estops` ghi HỆ NÀO bật cờ: hệ chỉ gỡ được cờ do chính mình bật (cờ do SAC/hệ kia
  bật → `forbidden`). Không bao giờ xoá cờ của Studio hệ khác.
- **Kho Claude theo hệ** (`realm.claude_list|claude_add|claude_assign|claude_unassign`): `claude_accounts.realm` — hệ chỉ thấy/gán tài
  khoản của kho mình, chỉ cho Studio của mình. Token chỉ vào vault admind + secret store của hub qua stdin (không argv/log/audit/kết quả).
- **Hạ tầng** (`realm.infra`) CHỈ ĐỌC: tên miền + tunnel của hệ, phiên bản hub, và KẾ HOẠCH chuyển hostname từ tunnel chung sang tunnel
  của hệ (danh sách lệnh để người trực máy chạy — admind không tự chạy).
- **Nhập hub cũ** (`realm.import_scan`): hub có tên miền thuộc zone của hệ, chưa thuộc hệ nào → ứng viên (email để portal tìm chủ).
  `realm.import_existing` (ops_realm.py) gắn hub vào hệ. `realm.portal_enable|portal_disable` bật/tắt đăng nhập qua cổng cho MỘT Studio
  (khoá công khai đọc từ dữ liệu của hệ — không nhận qua tham số) — đường quay lại (rollback) của S7.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from .db import new_id
from .ops import OpError, op
from .ops_realm import StudioP, _hub_id, realm_hub
from .ptypes import Name, ObjId, Params, clean_text

ESTOP_REASON = Literal["maintenance", "budget", "security", "policy", "incident", "other"]
MACHINE = "*"


# ============================================================================ ESTOP của hệ / toàn máy (§6b.1)
class EstopP(Params):
    scope: Literal["realm", "machine"]
    reason_code: ESTOP_REASON = "other"


def _realm_users(ctx) -> list[str]:
    return [r["os_user"] for r in ctx.db.all("SELECT os_user FROM hub_users WHERE realm=? AND host_id=? AND state NOT IN ('deleted')",
                                             (ctx.realm.id, ctx.db.host_id))]


def _flag(on: bool, user: str | None, reason: str) -> None:
    from .. import admin_control as AC
    from ..errors import HubError

    try:
        AC.set_flag(on, user, reason_code=reason, by="admind")
    except HubError as e:
        raise OpError("failed", str(e)) from None


@op("realm.estop_on", group="realm", risk="high", params=EstopP, target=lambda p: p.scope, realm=True)
def estop_on(ctx, p: EstopP) -> dict[str, Any]:
    """Bật ESTOP: `realm` = mọi Studio của hệ (cờ riêng từng Studio), `machine` = toàn máy (mọi hub, kể cả hệ kia)."""
    now = ctx.state.clock()
    targets = [MACHINE] if p.scope == "machine" else _realm_users(ctx)
    done = []
    for t in targets:
        _flag(True, None if t == MACHINE else t, p.reason_code)
        # cờ đã do nơi khác bật trước → không nhận về hệ mình (giữ người bật đầu tiên — hệ không "chiếm" quyền gỡ cờ của nơi khác)
        ctx.db.exec("INSERT OR IGNORE INTO realm_estops(target, realm, reason_code, set_at) VALUES (?,?,?,?)",
                    (t, ctx.realm.id, p.reason_code, now))
        done.append(t)
    return {"on": True, "scope": p.scope, "studios": len([t for t in done if t != MACHINE])}


@op("realm.estop_off", group="realm", risk="high", params=EstopP, target=lambda p: p.scope, realm=True)
def estop_off(ctx, p: EstopP) -> dict[str, Any]:
    """Gỡ ESTOP — CHỈ cờ do chính hệ này bật. Cờ toàn máy do SAC/hệ khác bật → forbidden."""
    from .. import admin_control as AC

    if p.scope == "machine":
        row = ctx.db.one("SELECT realm FROM realm_estops WHERE target=?", (MACHINE,))
        on = any(f["scope"] == "all" for f in AC.list_flags())
        if on and (row is None or row["realm"] != ctx.realm.id):
            raise OpError("forbidden", "ESTOP toàn máy không do hệ này bật — chỉ nơi đã bật mới gỡ được")
        _flag(False, None, "other")
        ctx.db.exec("DELETE FROM realm_estops WHERE target=?", (MACHINE,))
        return {"on": False, "scope": "machine", "studios": 0}
    users = set(_realm_users(ctx))
    mine = [r["target"] for r in ctx.db.all("SELECT target FROM realm_estops WHERE realm=? AND target!=?", (ctx.realm.id, MACHINE))]
    n = 0
    for t in mine:
        if t in users:
            _flag(False, t, "other")
            n += 1
        ctx.db.exec("DELETE FROM realm_estops WHERE target=? AND realm=?", (t, ctx.realm.id))
    return {"on": False, "scope": "realm", "studios": n}


@op("realm.estop_status", group="realm", risk="read", realm=True)
def estop_status(ctx, p) -> dict[str, Any]:
    """ESTOP đang có hiệu lực với hệ: toàn máy (ai bật: hệ mình / nơi khác) + số Studio của hệ đang bị chặn (do hệ mình / nơi khác)."""
    from .. import admin_control as AC

    flags = AC.list_flags()
    users = set(_realm_users(ctx))
    rows = {r["target"]: r["realm"] for r in ctx.db.all("SELECT target, realm FROM realm_estops")}
    machine = next((f for f in flags if f["scope"] == "all"), None)
    own = other = 0
    for f in flags:
        if f["user"] in users:
            if rows.get(f["user"]) == ctx.realm.id:
                own += 1
            else:
                other += 1
    return {"machine": {"on": machine is not None, "mine": rows.get(MACHINE) == ctx.realm.id,
                        "reason_code": machine["reason_code"] if machine else None, "since": machine["since"] if machine else None},
            "realm": {"own": own, "other": other, "studios": len(users)}}


# ============================================================================ kho Claude của hệ (addon ai.claude)
class ClaudeAddP(Params):
    name: Name
    token: str = Field(min_length=20, max_length=400)


class ClaudeAssignP(StudioP):
    account_id: ObjId


def _claude(ctx, aid: str) -> dict[str, Any]:
    a = ctx.db.one("SELECT * FROM claude_accounts WHERE id=?", (aid,))
    if not a or a.get("realm") != ctx.realm.id:
        raise OpError("not_found", "không có tài khoản Claude này trong kho của hệ")
    return a


@op("realm.claude_list", group="realm", risk="read", realm=True)
def claude_list(ctx, p) -> list[dict[str, Any]]:
    """Kho Claude CỦA HỆ: tên, trạng thái, tuổi token, Studio đang dùng (studio_id). Token không bao giờ trả về."""
    out = []
    for a in ctx.db.all("SELECT id, name, state, set_at, checked_at FROM claude_accounts WHERE realm=? ORDER BY name", (ctx.realm.id,)):
        age = ctx.state.vault.age_days(f"claude.{a['id']}", ctx.state.clock())
        a["age_days"] = round(age, 1) if age is not None else None
        a["studio_ids"] = [r["studio_id"] for r in ctx.db.all("SELECT u.studio_id FROM user_claude c JOIN hub_users u ON u.id=c.user_id "
                                                               "WHERE c.account_id=? AND u.realm=? AND u.studio_id IS NOT NULL",
                                                               (a["id"], ctx.realm.id))]
        out.append(a)
    return out


@op("realm.claude_add", group="realm", risk="high", params=ClaudeAddP, target=lambda p: p.name, realm=True)
def claude_add(ctx, p: ClaudeAddP) -> dict[str, Any]:
    """Thêm token `claude setup-token` vào kho của hệ (vault admind; không bao giờ đọc lại được)."""
    from .ops_claude import _check_token

    tok = _check_token(p.token)
    name = clean_text(p.name)
    if ctx.db.one("SELECT id FROM claude_accounts WHERE name=?", (name,)):
        raise OpError("conflict", "trùng tên")
    aid = new_id("ca")
    ctx.state.vault.set(f"claude.{aid}", tok)
    ctx.db.exec("INSERT INTO claude_accounts(id, name, state, set_at, quota_note, realm) VALUES (?,?,'unknown',?,'',?)",
                (aid, name, ctx.state.clock(), ctx.realm.id))
    return {"id": aid}


@op("realm.claude_assign", group="realm", risk="high", params=ClaudeAssignP, target=lambda p: p.studio_id, realm=True)
def claude_assign(ctx, p: ClaudeAssignP) -> dict[str, Any]:
    """Gán tài khoản Claude (kho của hệ) cho một Studio của hệ: token → secret store của hub qua stdin + khởi động lại daemon."""
    from .ops_claude import _push

    u = realm_hub(ctx, p.studio_id)
    a = _claude(ctx, p.account_id)
    if u["state"] not in ("active", "suspended", "sleeping"):
        raise OpError("conflict", "Studio không hoạt động")
    tok = ctx.state.vault.get(f"claude.{a['id']}")
    if not tok:
        raise OpError("not_found", "kho không còn token của tài khoản này")
    _push(ctx, u["os_user"], tok)
    ctx.db.exec("INSERT OR REPLACE INTO user_claude(user_id, account_id, assigned_at) VALUES (?,?,?)", (u["id"], a["id"], ctx.state.clock()))
    return {"studio_id": u["studio_id"], "account_id": a["id"]}


@op("realm.claude_unassign", group="realm", risk="high", params=StudioP, target=lambda p: p.studio_id, realm=True)
def claude_unassign(ctx, p: StudioP) -> dict[str, Any]:
    """Gỡ tài khoản Claude khỏi Studio (gỡ addon ai.claude): xoá token trong secret store của hub + khởi động lại daemon."""
    u = realm_hub(ctx, p.studio_id)
    r = ctx.state.runner.cfh(u["os_user"], "secret", "rm", "CLAUDE_CODE_OAUTH_TOKEN", timeout=60)
    ctx.db.exec("DELETE FROM user_claude WHERE user_id=?", (u["id"],))
    ctx.state.runner.run(["launchctl", "kickstart", "-k", f"system/com.cfharness.daemon.{u['os_user']}"], timeout=60)
    return {"studio_id": u["studio_id"], "removed": bool(r.ok)}


# ============================================================================ hạ tầng — CHỈ ĐỌC (+ kế hoạch chuyển tunnel, S7)
def _ingress_hosts(path: str | None) -> dict[str, str] | None:
    from .tunnel import Ingress, IngressError

    if not path:
        return None
    try:
        return Ingress.parse(Path(path).read_text(encoding="utf-8")).hosts()
    except (OSError, IngressError):
        return None


@op("realm.infra", group="realm", risk="read", realm=True)
def infra(ctx, p) -> dict[str, Any]:
    """Tên miền/tunnel của hệ + phiên bản hub + hostname CŨ của hub nhập cần dọn (lệnh để NGƯỜI chạy — trang không chạy gì).
    Studio tạo mới không có tên miền riêng (plan-studio-id-routing PR2); hub nhập chuyển sang `st-<id>` khi bật đăng nhập qua cổng
    rồi hostname cũ dọn bằng `cfharness realm decommission-hostnames` (PR5 — không bao giờ gợi ý `--overwrite-dns`)."""
    cfg = ctx.realm
    realm_hosts = _ingress_hosts(cfg.ingress_path)
    shared_path = ctx.db.get_setting("cf.ingress_path")
    shared_hosts = _ingress_hosts(shared_path) or {}
    rows = ctx.db.all("SELECT u.studio_id, u.state, h.web_port, h.version, h.last_seen, h.status, d.sub, d.state AS dstate, "
                      "d.checked_at FROM hub_users u LEFT JOIN hubs h ON h.user_id=u.id LEFT JOIN domains d ON d.hub_user_id=u.id "
                      "AND d.kind='hub' AND d.state!='revoked' WHERE u.realm=? AND u.host_id=? AND u.state!='deleted' ORDER BY d.sub",
                      (cfg.id, ctx.db.host_id))
    items, versions = [], {}
    for r in rows:
        versions[r["version"] or "?"] = versions.get(r["version"] or "?", 0) + 1
        if not r["sub"]:
            continue
        fqdn = f"{r['sub']}.{cfg.zone}"
        on_realm = realm_hosts is not None and fqdn in realm_hosts
        in_shared = fqdn in shared_hosts
        cmds = [f"# 1. Trang Studio › Đăng nhập qua cổng › Bật — hub chuyển sang {cfg.studio_origin(r['studio_id'])}",
                f"sudo cfharness realm decommission-hostnames --realm {cfg.id}   # 2. xem kế hoạch (chạy thử)",
                f"sudo cfharness realm decommission-hostnames --realm {cfg.id} --write   # 3. dọn {fqdn} (xoá theo record id đã lưu)"]
        if in_shared:
            cmds.append(f"# {fqdn} còn trong ingress tunnel chung ({shared_path}) — gỡ tay ở đó rồi kickstart tunnel chung")
        items.append({"studio_id": r["studio_id"], "fqdn": fqdn, "domain_state": r["dstate"],
                      "checked_at": r["checked_at"], "on_realm_tunnel": on_realm, "in_shared_tunnel": in_shared, "version": r["version"],
                      "last_seen": r["last_seen"], "commands": cmds})
    return {"zone": cfg.zone, "portal_host": cfg.portal_host, "tunnel_id": cfg.tunnel_id, "tunnel_label": cfg.tunnel_label,
            "ingress_path": cfg.ingress_path, "ingress_ok": realm_hosts is not None,
            "portal_on_tunnel": realm_hosts is not None and cfg.portal_host in realm_hosts, "hosts": items, "versions": versions,
            "to_move": len(items)}


# ============================================================================ nhập hub cũ (§5.3, S7)
@op("realm.import_scan", group="realm", risk="read", realm=True)
def import_scan(ctx, p) -> list[dict[str, Any]]:
    """Hub có sẵn (ngoài mọi hệ) có tên miền thuộc zone của hệ → ứng viên nhập: user OS, tên miền, email (portal tìm chủ theo email).
    Thêm hub ĐÃ thuộc hệ này nhưng thiếu `studio_id` (nhập trước plan-studio-id-routing, trigger v7 không đụng hàng cũ) → `relink: true`
    + `hub_id` để portal nối lại đúng Studio sẵn có (giữ Studio ID của portal.db) thay vì để hub kẹt: mọi op `realm.*` khoá theo studio_id."""
    rows = ctx.db.all("SELECT u.id AS uid, u.os_user, u.email, u.full_name, u.state, d.sub FROM hub_users u JOIN domains d "
                      "ON d.hub_user_id=u.id AND d.kind='hub' AND d.state!='revoked' JOIN zones z ON z.id=d.zone_id "
                      "WHERE u.host_id=? AND u.realm IS NULL AND u.state IN ('active','suspended') AND z.name=? ORDER BY d.sub",
                      (ctx.db.host_id, ctx.realm.zone))
    seen, out = set(), []
    for r in rows:
        if r["uid"] in seen:
            continue
        seen.add(r["uid"])
        out.append({"os_user": r["os_user"], "host": f"{r['sub']}.{ctx.realm.zone}", "email": (r["email"] or "").strip().lower(),
                    "full_name": clean_text(r["full_name"] or ""), "state": r["state"]})
    stranded = ctx.db.all("SELECT os_user, email, full_name, state FROM hub_users WHERE host_id=? AND realm=? AND studio_id IS NULL "
                          "AND state IN ('active','suspended') ORDER BY os_user", (ctx.db.host_id, ctx.realm.id))
    for r in stranded:
        out.append({"os_user": r["os_user"], "host": "", "email": (r["email"] or "").strip().lower(),
                    "full_name": clean_text(r["full_name"] or ""), "state": r["state"], "relink": True, "hub_id": _hub_id(r["os_user"])})
    return out


def _cfg_set(ctx, os_user: str, sets: list[tuple[str, str]]) -> None:
    for k, v in sets:
        r = ctx.state.runner.cfh(os_user, "config", "set", k, v, timeout=60)
        if not r.ok:
            raise OpError("failed", f"không đặt được {k} (hub cần bản có hỗ trợ đăng nhập qua cổng)")
    ctx.state.runner.run(["launchctl", "kickstart", "-k", f"system/com.cfharness.web.{os_user}"], timeout=30)


@op("realm.portal_enable", group="realm", risk="high", params=StudioP, target=lambda p: p.studio_id, realm=True)
def portal_enable(ctx, p: StudioP) -> dict[str, Any]:
    """Bật đăng nhập qua cổng cho Studio (hub nhập từ trước): địa chỉ `https://st-<id>.<suffix>` (TÍNH từ Studio ID — hostname cũ thôi
    được phục vụ, dọn bằng `decommission-hostnames`) + `web.portal.studio_id` (claim `sid` của token handoff phải khớp), rồi
    web.portal.{realm, origin, pubkey}, cuối cùng web.login_mode=portal. AI giữ nguyên. Trả cả `web_port` để cổng ghi cho router."""
    from ..realm.keys import key_id, read_public
    from ..realm.paths import RealmPaths

    u = realm_hub(ctx, p.studio_id)
    if u["state"] not in ("active", "suspended"):
        raise OpError("conflict", f"Studio đang ở trạng thái '{u['state']}'")
    pub = read_public(RealmPaths.of(ctx.realm.id))
    if not pub:
        raise OpError("conflict", "hệ chưa có khoá ký handoff")
    try:
        origin = ctx.realm.studio_origin(u["studio_id"])
    except ValueError as e:
        raise OpError("conflict", f"không tính được địa chỉ Studio: {e}") from None
    # public_origin TRƯỚC studio_id: hub kiểm chéo nhãn host = host_label(studio_id) (studio/service.check_merged)
    _cfg_set(ctx, u["os_user"], [("web.public_origin", origin), ("web.portal.studio_id", u["studio_id"]),
                                 ("web.portal.realm", ctx.realm.id), ("web.portal.origin", ctx.realm.portal_origin),
                                 ("web.portal.pubkey", pub), ("web.login_mode", "portal")])
    h = ctx.db.one("SELECT web_port FROM hubs WHERE user_id=?", (u["id"],)) or {}
    return {"studio_id": u["studio_id"], "kid": key_id(pub), "hub_id": _hub_id(u["os_user"]), "origin": origin, "web_port": h.get("web_port")}


@op("realm.portal_disable", group="realm", risk="high", params=StudioP, target=lambda p: p.studio_id, realm=True)
def portal_disable(ctx, p: StudioP) -> dict[str, Any]:
    """Quay lại đăng nhập riêng của hub (web.login_mode=local) — đường rollback khi chuyển hub cũ sang cổng gặp sự cố."""
    u = realm_hub(ctx, p.studio_id)
    _cfg_set(ctx, u["os_user"], [("web.login_mode", "local")])
    return {"studio_id": u["studio_id"], "login_mode": "local"}
