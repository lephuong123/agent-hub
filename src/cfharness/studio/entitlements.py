"""Addon (entitlements) của Studio — áp ở DAEMON (plan-studio-portal §6b.2, S6b). CHỈ khi `web.login_mode=portal`.

Nguồn: `HUB_HOME/policy/entitlements.json` do `studio.entitlements_sync` ghi (portal → admind `realm.entitlements_push` → CLI của người
trên máy). File thuộc bản chuẩn toàn vẹn (`guard/integrity`): agent/điều phối viên/chủ Studio sửa tay → bị khôi phục về bản chuẩn. Thiếu
file / hỏng → MẶC ĐỊNH của mã (`realm.store.ADDON_CATALOG`) — fail-closed: không có `ai.claude`/`ai.byok` = không chạy cloud.

Áp dụng (mỗi chỗ MỘT hàm, đọc file theo mtime):
- `submit_gate` (RunManager.submit, sau khi đã ghim provider): provider cloud khi Studio không có `ai.claude` VÀ không có `ai.byok`
  → `Blocked{reason: no_cloud_ai}`; trần `ai.runs_per_day` theo NGƯỜI đang gọi (`PORTAL_ACTOR`) → `Blocked{reason: ai_runs_per_day}`.
  `note_run` đếm sau khi run đã ghi (hub_state `studio.ai_runs`, theo ngày giờ máy).
- `tool_policy` (`RunManager._prepare_spec`): `tools.web=false` → gỡ WebFetch/WebSearch; `tools.office=false` → gỡ tool hub-self
  `office_convert` (và `officeself.call` từ chối — `office_allowed`); `integrations.mcp=false` → run giữ `--strict-mcp-config`, không connector.
- `rpc_block` (`Daemon._studio_gate`, chỉ người của Studio qua web/chat): `integrations.chat=false` → không cài/ghép nối Telegram/Slack;
  `secret.set|rm ANTHROPIC_API_KEY` (BYOK, Q10) → chỉ Chủ Studio và chỉ khi Studio có `ai.byok`.
- `studio.members_max` áp ở portal (S5); `studio.disk_gb`, `studio.no_sleep`, `ai.priority` thuộc admind/portal/gateway AI — hub chỉ lưu.

`login_mode=local`: mọi hàm ở đây là no-op (`tests/test_local_unaffected.py`).
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import TYPE_CHECKING, Any

from ..errors import Blocked, HubError

if TYPE_CHECKING:
    from ..hub import Hub

log = logging.getLogger("cfharness.studio")

RUNS_KEY = "studio.ai_runs"
BYOK_SECRET = "ANTHROPIC_API_KEY"
WEB_TOOLS = ("WebFetch", "WebSearch")
OFFICE_TOOL = "mcp__hub-self__office_convert"
CHAT_PREFIXES = ("telegram.", "slack.")
CHAT_READ = ("telegram.status", "slack.status")
# run kỹ thuật (học/đánh giá/tổng hợp) không tính vào trần lượt AI của người — chỉ lượt người giao
TECH_KINDS = frozenset({"review", "eval", "eval_judge", "curator", "graph_extract", "graph_mirror", "learning", "selftest"})
REASON_TEXT = {
    "no_cloud_ai": "Studio chưa có AI cloud (addon ai.claude hoặc ai.byok) — dùng model local, hoặc nhờ quản trị hệ cấp addon",
    "ai_runs_per_day": "bạn đã dùng hết số lượt AI hôm nay (addon ai.runs_per_day) — thử lại ngày mai hoặc nhờ quản trị hệ nâng hạn mức",
    "no_chat": "Studio chưa được bật Telegram/Slack (addon integrations.chat)",
    "byok_off": "Studio chưa được bật tự dùng khoá API (addon ai.byok) — nhờ quản trị hệ",
    "byok_owner": "chỉ Chủ Studio đặt/gỡ khoá API của Studio",
}

_cache: dict[str, tuple[float, int, dict[str, Any]]] = {}


def catalog() -> dict[str, tuple[str, str, Any, str]]:
    from ..realm.store import ADDON_CATALOG

    return ADDON_CATALOG


def validate(ent: Any) -> dict[str, Any]:
    """`{studio: {...}, people: {account: {...}}}` theo danh mục + phạm vi + kiểu. Sai → HubError (không ghi gì)."""
    from ..realm.store import PortalStore, StoreError
    from . import handoff as H

    if not isinstance(ent, dict) or set(ent) - {"studio", "people"}:
        raise HubError("entitlements phải là {studio, people}")
    cat = catalog()

    def one(vals: Any, scope: str) -> dict[str, Any]:
        if not isinstance(vals, dict):
            raise HubError("entitlements: mỗi phần là mapping")
        out = {}
        for k, v in vals.items():
            meta = cat.get(k)
            if meta is None or meta[1] != scope:
                raise HubError(f"entitlements: addon không hợp lệ cho phạm vi {scope}: {str(k)[:40]}")
            try:
                out[k] = PortalStore.check_addon_value(meta[0], v)
            except StoreError as e:
                raise HubError(f"entitlements: {k}: {e}") from None
        return out

    people = ent.get("people") or {}
    if not isinstance(people, dict) or len(people) > 1000:
        raise HubError("entitlements.people phải là mapping ≤ 1000 người")
    for acc in people:
        if not isinstance(acc, str) or not H.ACCOUNT_RE.fullmatch(acc):
            raise HubError("entitlements.people: mã tài khoản không hợp lệ")
    return {"studio": one(ent.get("studio") or {}, "studio"), "people": {a: one(v, "person") for a, v in people.items()}}


def _active(hub: "Hub") -> bool:
    from .permissions import active

    return active(hub)


def load(hub: "Hub") -> dict[str, Any]:
    """Entitlements hiệu lực `{seq, studio, people}` — file của portal ⊕ mặc định của mã. Cache theo (mtime, size)."""
    path = hub.paths.home / "policy" / "entitlements.json"
    key = str(path)
    try:
        st = os.stat(path)
    except OSError:
        return _defaults(None)
    hit = _cache.get(key)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        ent = validate((raw or {}).get("entitlements"))
        seq = raw.get("seq")
    except (OSError, ValueError, HubError, AttributeError):  # fail-closed: file hỏng → mặc định của mã (không cloud, trần mặc định)
        log.warning("entitlements.json hỏng — dùng mặc định của mã", exc_info=True)
        ent, seq = {"studio": {}, "people": {}}, None
    out = _defaults(seq)
    out["studio"].update(ent["studio"])
    out["people"] = ent["people"]
    _cache[key] = (st.st_mtime, st.st_size, out)
    return out


def _defaults(seq: Any) -> dict[str, Any]:
    cat = catalog()
    return {"seq": seq, "studio": {k: m[2] for k, m in cat.items() if m[1] == "studio"},
            "person_default": {k: m[2] for k, m in cat.items() if m[1] == "person"}, "people": {}}


def studio_value(hub: "Hub", key: str) -> Any:
    return load(hub)["studio"].get(key)


def person_value(hub: "Hub", account: str | None, key: str) -> Any:
    e = load(hub)
    p = e["people"].get(account or "", {}) if account else {}
    return p.get(key, e["person_default"].get(key))


def allows(hub: "Hub", key: str) -> bool:
    """Cờ addon cấp Studio bật? Local → luôn True (không áp)."""
    if not _active(hub):
        return True
    return bool(studio_value(hub, key))


def cloud_allowed(hub: "Hub") -> bool:
    if not _active(hub):
        return True
    return bool(studio_value(hub, "ai.claude")) or bool(studio_value(hub, "ai.byok"))


def _block(reason: str, **data: Any) -> Blocked:
    return Blocked(REASON_TEXT[reason], data={"reason": reason, **data})


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _counts(hub: "Hub") -> dict[str, int]:
    d = hub.store.state_get(RUNS_KEY, None)
    if not isinstance(d, dict) or d.get("day") != _today():
        return {}
    n = d.get("n")
    return {k: int(v) for k, v in n.items() if isinstance(v, int)} if isinstance(n, dict) else {}


def _person(kind: str) -> str | None:
    from .permissions import current_actor

    if kind in TECH_KINDS:
        return None
    cur = current_actor()
    acc = (cur or {}).get("account")
    return str(acc) if acc else None


def submit_gate(hub: "Hub", provider: str | None, kind: str) -> str | None:
    """Gọi trong RunManager.submit. Trả account cần đếm lượt (hoặc None). Vi phạm → Blocked."""
    if not _active(hub):
        return None
    if (provider or "cloud") == "cloud" and not cloud_allowed(hub):
        raise _block("no_cloud_ai")
    acc = _person(kind)
    if acc:
        lim = person_value(hub, acc, "ai.runs_per_day")
        if isinstance(lim, int) and not isinstance(lim, bool) and _counts(hub).get(acc, 0) >= lim:
            raise _block("ai_runs_per_day", limit=lim)
    return acc


def note_run(hub: "Hub", account: str | None) -> None:
    if not account:
        return
    try:
        n = _counts(hub)
        n[account] = n.get(account, 0) + 1
        hub.store.state_set(RUNS_KEY, {"day": _today(), "n": n})
    except Exception:  # best-effort: run đã ghi; lỗi đếm chỉ làm trần lỏng một lượt
        log.warning("không ghi được bộ đếm lượt AI", exc_info=True)


def runs_today(hub: "Hub", account: str) -> int:
    return _counts(hub).get(account, 0)


def tool_policy(hub: "Hub", tp: dict[str, Any]) -> list[str]:
    """Gỡ tool theo addon khỏi `tool_policy` của run (sửa tại chỗ). Trả các mẫu đã thêm vào disallowed (cho static deny)."""
    if not _active(hub):
        return []
    deny: list[str] = []
    if not allows(hub, "tools.web"):
        deny += list(WEB_TOOLS)
    if not allows(hub, "tools.office"):
        deny.append(OFFICE_TOOL)
    if not deny:
        return []
    tp["allowed_tools"] = [x for x in tp.get("allowed_tools") or [] if not str(x).startswith(tuple(deny))]
    tp["disallowed_tools"] = list(dict.fromkeys(list(tp.get("disallowed_tools") or []) + deny))
    if tp.get("tools") is not None and "WebFetch" in deny:
        tp["tools"] = [t for t in tp["tools"] if str(t).split("(")[0] not in WEB_TOOLS]
    return deny


def mcp_allowed(hub: "Hub") -> bool:
    return allows(hub, "integrations.mcp")


def office_allowed(hub: "Hub") -> bool:
    return allows(hub, "tools.office")


def rpc_block(hub: "Hub", method: str, params: dict[str, Any], *, role: str | None) -> str | None:
    """Chặn theo addon cho người của Studio (web qua cổng / chat). None = cho qua."""
    if not _active(hub):
        return None
    if method.startswith(CHAT_PREFIXES) and method not in CHAT_READ and not allows(hub, "integrations.chat"):
        return REASON_TEXT["no_chat"]
    if method == "studio.chat_pair_me" and not allows(hub, "integrations.chat"):
        return REASON_TEXT["no_chat"]
    if method in ("secret.set", "secret.rm") and str(params.get("name") or "") == BYOK_SECRET:
        if not studio_value(hub, "ai.byok"):
            return REASON_TEXT["byok_off"]
        if role != "owner":
            return REASON_TEXT["byok_owner"]
    return None


def summary(hub: "Hub", account: str | None = None) -> dict[str, Any]:
    """Cho `studio.status`/`studio.me`: addon cấp Studio hiệu lực + lượt AI hôm nay của người (chỉ số, không bí mật)."""
    e = load(hub)
    out: dict[str, Any] = {"seq": e.get("seq"), "studio": dict(e["studio"]), "cloud_ai": cloud_allowed(hub)}
    if account:
        out["runs_today"] = runs_today(hub, account)
        out["runs_per_day"] = person_value(hub, account, "ai.runs_per_day")
    return out


__all__ = ["BYOK_SECRET", "allows", "cloud_allowed", "load", "mcp_allowed", "note_run", "office_allowed", "rpc_block", "submit_gate",
           "summary", "tool_policy", "validate"]


def byok_on(hub: "Hub") -> bool:
    """Run cloud của Studio dùng khoá API của chủ Studio (khi hub không có token OAuth)? Chỉ chế độ portal + addon ai.byok."""
    return _active(hub) and bool(studio_value(hub, "ai.byok"))
