"""Áp quyền Studio trong hub (plan-studio-portal §6.3, S6) — CHỈ khi `web.login_mode=portal`.

Ai bị kiểm (cổng ở `Daemon._dispatch_inner`, `gate`):
- **Web, phiên qua cổng** (`_client.portal` theo token web — `auth.clean_client_meta`): vai trò = THẤP HƠN giữa vai trò trong phiên và vai
  trò trong sổ thành viên (`hub_state studio.roster`). Sổ đã có (seq > 0) mà không có tài khoản → từ chối MỌI method (đã bị gỡ).
  Áp kể cả khi cấu hình vừa đổi về `local` (khối `portal` chỉ có ở phiên tạo bằng token handoff — fail-closed).
- **Telegram/Slack** (`telegram_caller`/`slack_caller`) khi portal: vai trò của tài khoản đã ghép nối CÁ NHÂN (`chat_links`); chưa gắn →
  `viewer`.
- **Điều phối viên** (`caller.manager`) khi portal: GIAO vai trò của những người mà run đang làm thay (`run_opts.portal_actor` + người steer
  thêm + vai trò HIỆN TẠI trong sổ) — `manager_block`. Lớp 1 ở `ManagerOps.call` (`op_block`) dùng cùng hàm.
- **Hub làm thay người** (`call_as(internal)` trong lượt của một người — thao tác "Cho phép" của câu hỏi xin phép, lối tắt chat): method ∈
  `DELEGATED` được kiểm theo người đang được phục vụ (`PORTAL_ACTOR`).

Kiểm: `METHOD_CAPS[method]` (studio/caps.py — mọi method) rồi nâng theo tham số (`block`): approval theo lớp + người giao việc; ESTOP bật/
tắt; dừng/steer/tiếp tục run của người khác → `manage_agents`; câu hỏi: người giao việc trả lời trước (`studio.assigner_first_s`), sau đó
ai có `answer_questions`; `config.set` theo nhánh khoá.

`login_mode=local`: không hàm nào ở đây chặn gì (`active()` False, web không gửi khối `portal`) — `tests/test_local_unaffected.py`.
"""

from __future__ import annotations

import contextvars
import json
import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Iterable

from . import handoff as H
from .caps import cap_for, config_cap
from .roles import ROLE_VI, VIEWER, Cap, approval_capability, can, estop_capability, lock_reason, min_role, weakest

if TYPE_CHECKING:
    from ..hub import Hub

log = logging.getLogger("cfharness.studio")

# Người của Studio đang được phục vụ trong lượt RPC hiện tại: {"principal", "account", "role"} (daemon đặt sau khi qua cổng).
PORTAL_ACTOR: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("cfharness_portal_actor", default=None)

# Method mà hub chạy THAY người (call_as internal) — kiểm theo người trong `PORTAL_ACTOR` (owner_actions + lối tắt chat).
DELEGATED = frozenset({"approval.approve", "approval.deny", "guard.sandbox.set", "guard.sandbox.allow_domain", "agent.update",
                       "question.answer"})
RUN_OWN_METHODS = {"run.stop": Cap.RUN_AGENTS, "run.steer": Cap.CHAT, "run.continue": Cap.RUN_AGENTS, "run.resume": Cap.RUN_AGENTS}
DEFAULT_ASSIGNER_FIRST_S = 900


def active(hub: Any) -> bool:
    from .service import portal_cfg

    try:
        return portal_cfg(hub)["mode"] == "portal"
    except Exception:  # best-effort: lỗi đọc cấu hình → coi như local (khối portal của phiên web vẫn bị kiểm ở cổng)
        log.warning("không đọc được web.login_mode", exc_info=True)
        return False


def realm(hub: Any) -> str | None:
    from .service import portal_cfg

    r = portal_cfg(hub).get("realm")
    return str(r) if isinstance(r, str) and H.REALM_RE.fullmatch(r) else None


def principal_for(hub: Any, account: str) -> str:
    return f"portal:{realm(hub) or 'portal'}:{account}"


def account_of(principal: Any) -> str | None:
    if isinstance(principal, str) and principal.startswith("portal:"):
        acc = principal.rsplit(":", 1)[-1]
        return acc if H.ACCOUNT_RE.fullmatch(acc) else None
    return None


def roster(hub: Any) -> dict[str, Any]:
    st = getattr(hub, "studio", None)
    if st is None:
        return {"seq": 0, "members": []}
    try:
        return st.roster()
    except Exception:  # fail-closed: không đọc được sổ → sổ rỗng có seq (mọi người = không phải thành viên)
        log.warning("không đọc được sổ thành viên", exc_info=True)
        return {"seq": -1, "members": []}


def roster_role(hub: Any, account: str | None) -> str | None:
    """Vai trò của `account` trong sổ; không có → None."""
    if not account:
        return None
    for m in roster(hub).get("members") or []:
        if isinstance(m, dict) and m.get("account_id") == account:
            r = m.get("role")
            return str(r) if r in ROLE_VI else None
    return None


def roster_owner(hub: Any) -> str | None:
    for m in roster(hub).get("members") or []:
        if isinstance(m, dict) and m.get("role") == "owner":
            return str(m.get("account_id"))
    return None


def web_identity(hub: Any, client: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """(account, vai trò hiệu lực | None, lý do từ chối | None) của phiên web qua cổng."""
    ref = str(client.get("portal") or "")
    acc = ref.split(":", 1)[1] if ":" in ref else None
    if not acc or not H.ACCOUNT_RE.fullmatch(acc):
        return None, None, "phiên không hợp lệ"
    session_role = client.get("portal_role") if client.get("portal_role") in ROLE_VI else VIEWER
    r = roster(hub)
    if int(r.get("seq") or 0) != 0:
        rr = roster_role(hub, acc)
        if rr is None:
            try:
                sseq = int(client.get("portal_seq") or 0)
            except (TypeError, ValueError):
                sseq = 0
            if sseq > int(r.get("seq") or 0):  # token của phiên mới hơn sổ (sổ chưa kịp đẩy) → tin vai trò trong phiên, như lúc đăng nhập
                return acc, session_role, None
            return acc, None, "tài khoản không còn là thành viên Studio"
        return acc, min_role(session_role, rr), None
    return acc, session_role, None


# ------------------------------------------------------------------ ai đã giao việc
def _q(hub: Any, sql: str, args: tuple[Any, ...]) -> Any:
    return hub.store.conn.execute(sql, args)


def conv_creator(hub: Any, conv_id: Any) -> str | None:
    if not conv_id:
        return None
    try:
        r = _q(hub, "SELECT created_by FROM manager_conversations WHERE id=?", (str(conv_id),)).fetchone()
    except Exception:  # fail-closed: không đọc được → không biết người tạo
        log.debug("không đọc được người tạo hội thoại %s", conv_id, exc_info=True)
        return None
    return str(r[0]) if r and r[0] else None


def task_assigners(hub: Any, task_id: Any, *, depth: int = 0) -> set[str]:
    out: set[str] = set()
    tid, seen = (str(task_id) if task_id else None), set()
    while tid and tid not in seen and len(seen) < 8:
        seen.add(tid)
        try:
            r = _q(hub, "SELECT created_by, origin_task_id, manager_conversation_id FROM tasks WHERE id=?", (tid,)).fetchone()
        except Exception:  # fail-closed: task lạ → không biết người giao
            log.debug("không đọc được task %s", tid, exc_info=True)
            r = None
        if r is None:
            break
        if isinstance(r[0], str) and r[0].startswith("portal:"):
            out.add(r[0])
        c = conv_creator(hub, r[2])
        if c:
            out.add(c)
        tid = str(r[1]) if r[1] else None
    return out


def run_assigners(hub: Any, run_id: Any, *, depth: int = 0) -> set[str]:
    """Principal `portal:…` của người đã giao run: audit cùng req_id với run (lệnh tạo run), người mà run điều phối viên làm thay,
    hội thoại điều phối viên đã giao run, người tạo task, chuỗi run cha. Chỉ ĐỌC; không xác định → tập rỗng."""
    if not run_id or depth > 5:
        return set()
    try:
        run = hub.store.get_run(str(run_id))
    except Exception:  # fail-closed: không đọc được run → không biết người giao
        log.debug("không đọc được run %s", run_id, exc_info=True)
        run = None
    if not run:
        return set()
    out: set[str] = set()
    if run.get("req_id"):
        try:
            rows = _q(hub, "SELECT DISTINCT principal FROM audit_log WHERE req_id=? AND principal LIKE 'portal:%' "
                           "AND outcome IS NOT 'denied' LIMIT 20", (run["req_id"],)).fetchall()
            out |= {str(r[0]) for r in rows}
        except Exception:  # fail-closed: không đọc được run → chỉ đọc (viewer)
            log.debug("không đọc được audit của run %s", run_id, exc_info=True)
    opts = run.get("run_opts") or {}
    pa = opts.get("portal_actor") if isinstance(opts, dict) else None
    if isinstance(pa, dict):
        out |= {str(p) for p in pa.get("principals") or [] if isinstance(p, str) and p.startswith("portal:")}
    mgr = getattr(hub, "manager", None)
    if mgr is not None:
        try:
            c = conv_creator(hub, mgr.origin_conversation(run_id=run["id"], task_id=run.get("task_id")))
            if c:
                out.add(c)
        except Exception:  # fail-closed: không đọc được run → chỉ đọc (viewer)
            log.debug("không tra được hội thoại gốc của run %s", run_id, exc_info=True)
    if run.get("task_id"):
        out |= task_assigners(hub, run["task_id"])
    if run.get("parent_run_id"):
        out |= run_assigners(hub, run["parent_run_id"], depth=depth + 1)
    return out


def question_assigners(hub: Any, q: dict[str, Any]) -> set[str]:
    out = set()
    if q.get("run_id"):
        out |= run_assigners(hub, q["run_id"])
    if q.get("task_id"):
        out |= task_assigners(hub, q["task_id"])
    c = conv_creator(hub, q.get("conversation_id"))
    if c:
        out.add(c)
    return out


def _resolve_run_id(hub: Any, ref: Any) -> str | None:
    if not isinstance(ref, str) or not ref:
        return None
    try:
        from ..steer import resolve_run

        return str(resolve_run(hub, ref)["id"])
    except Exception:  # fail-closed: không tra được → coi như run của người khác
        return None


def _age_s(ts: Any) -> float | None:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return time.time() - dt.timestamp()
    except (TypeError, ValueError):
        return None


def assigner_first_s(hub: Any) -> float:
    try:
        v = hub.config.get("studio.assigner_first_s")
        return max(0.0, float(DEFAULT_ASSIGNER_FIRST_S if v is None else v))
    except (KeyError, TypeError, ValueError):
        return float(DEFAULT_ASSIGNER_FIRST_S)


# ------------------------------------------------------------------ cổng
def block(hub: Any, role: str | None, method: str, params: Any, *, principal: str | None) -> str | None:
    """Lý do từ chối (tiếng Việt) khi `role` (+ `principal`) gọi `method`, hoặc None. Tra DB lỗi → hướng chặt hơn (fail-closed)."""
    if role is None:
        return "tài khoản không còn là thành viên Studio"
    p = params if isinstance(params, dict) else {}
    cap = cap_for(method)
    assigner_rule = False
    if method == "config.set":
        cap = config_cap(p.get("key")) if cap is Cap.MANAGE_POLICY else cap
    elif method in ("approval.approve", "approval.deny", "approval.manager_decide"):
        ap: dict[str, Any] = {}
        try:
            ap = hub.approvals.get(str(p.get("id") or "")) if p.get("id") else {}
        except Exception:  # fail-closed: approval lạ → coi là phá huỷ
            ap = {}
        allow = method == "approval.approve" or (method == "approval.manager_decide" and p.get("decision") == "allow")
        if allow:
            cap = approval_capability(destructive=ap.get("risk_level") not in ("write", "uncertain", "safe"), always=bool(p.get("always")),
                                      grant_rule=bool(p.get("grant_rule")), protected=bool(ap.get("protected_resource_id")))
        else:
            cap = Cap.APPROVE_ROUTINE
        if cap is Cap.APPROVE_ROUTINE and ap.get("run_id") and not can(role, Cap.APPROVE_DESTRUCTIVE):
            owners = run_assigners(hub, ap["run_id"])
            if owners and principal not in owners:
                assigner_rule = True
    elif method in ("estop.set", "team.estop"):
        cap = estop_capability(bool(p.get("on")))
    elif method in RUN_OWN_METHODS:
        rid = _resolve_run_id(hub, p.get("id"))
        own = bool(principal and rid and principal in run_assigners(hub, rid))
        cap = RUN_OWN_METHODS[method] if own else Cap.MANAGE_AGENTS
    elif method in ("question.answer", "question.escalate", "question.cancel") and can(role, Cap.ANSWER_QUESTIONS) \
            and not can(role, Cap.MANAGE_AGENTS):
        try:
            q = hub.questions.get(str(p.get("id") or ""))
        except Exception:  # fail-closed: câu hỏi lạ → handler tự báo lỗi; không có người giao
            q = {}
        owners = question_assigners(hub, q) if q else set()
        live = {o for o in owners if can(roster_role(hub, account_of(o)), Cap.ANSWER_QUESTIONS)}
        age = _age_s(q.get("created_at")) if q else None
        if live and principal not in live and (age is None or age < assigner_first_s(hub)):
            mins = max(1, int(assigner_first_s(hub) // 60))
            return (f"người giao việc được trả lời câu hỏi này trước (trong {mins} phút đầu) — chờ họ, hoặc nhờ quản trị Studio")
    if not can(role, cap):
        return lock_reason(cap, role) or "không đủ quyền"
    if assigner_rule:
        return "approval của việc người khác giao — chỉ người giao việc hoặc quản trị Studio quyết được"
    return None


def deny(hub: Any, method: str, role: str | None, why: str, *, channel: str, audit: bool = True) -> Exception:
    """Lỗi BLOCKED tiếng Việt; `audit` (method GHI) → dòng `auth.denied`. Đọc bị từ chối (vd web hỏi số cho menu quản trị máy) chỉ log
    DEBUG — không làm ngập audit / cảnh báo `denied_burst` mỗi lần tải trang."""
    from ..errors import Blocked

    if not audit:
        log.debug("studio: vai trò %s bị từ chối đọc %s", role, method[:80])
        return Blocked(f"Bạn không có quyền xem mục này: {why}", data={"reason": "role_forbidden", "role": role, "method": method})
    try:
        hub.audit.record("auth.denied", None, None, {"method": method[:80], "role": role, "layer": "studio"}, actor="user",
                         channel=channel, target=method[:80], summary=f"vai trò {role or '—'} bị từ chối: {method[:80]}", outcome="denied")
    except Exception:  # best-effort: audit lỗi không mở cổng — vẫn từ chối
        log.exception("không ghi được auth.denied (vai trò Studio)")
    return Blocked(f"Bạn không có quyền thực hiện thao tác này: {why}", data={"reason": "role_forbidden", "role": role, "method": method})


# ------------------------------------------------------------------ điều phối viên làm thay người
def current_actor() -> dict[str, Any] | None:
    return PORTAL_ACTOR.get()


def actor_for_submit(hub: Any, conv: dict[str, Any], kind: str, extra_opts: dict[str, Any] | None) -> dict[str, Any] | None:
    """`run_opts.portal_actor` của run điều phối viên: những người mà lượt này làm THAY. Không xác định → chỉ đọc (viewer)."""
    if not active(hub):
        return None
    principals: list[str] = []
    roles: list[str] = []
    opts = extra_opts or {}

    def add(p: Any) -> None:
        acc = account_of(p)
        if acc:
            principals.append(str(p))
            roles.append(roster_role(hub, acc) or VIEWER)
        else:
            roles.append(VIEWER)

    cur = current_actor()
    if kind == "chat":
        if cur:
            principals.append(cur["principal"])
            roles.append(cur["role"])
        else:
            roles.append(_local_chat_role(hub))
    elif kind == "tick":
        convs = [c for c in (opts.get("tick_convs") or []) if c]
        for cid in convs:
            add(conv_creator(hub, cid))
        if not convs:
            roles.append(VIEWER)
    elif kind == "schedule":
        sid = opts.get("schedule_id")
        by = None
        if sid:
            try:
                r = _q(hub, "SELECT created_by FROM schedules WHERE id=?", (str(sid),)).fetchone()
                by = str(r[0]) if r and r[0] else None
            except Exception:  # fail-closed: lịch lạ → chỉ đọc
                log.debug("không đọc được lịch %s", sid, exc_info=True)
        add(by)
        if conv.get("created_by"):
            add(conv["created_by"])
        if cur:
            principals.append(cur["principal"])
            roles.append(cur["role"])
    else:
        if cur:
            principals.append(cur["principal"])
            roles.append(cur["role"])
        else:
            roles.append(VIEWER)
    return {"principals": sorted(set(principals)), "roles": sorted(set(roles)) or [VIEWER], "source": kind}


def _local_chat_role(hub: Any) -> str:
    """Lượt chat không có người của Studio trong ngữ cảnh (CLI của chủ máy, web không qua cổng) → chủ máy = không giới hạn vai trò.
    Lượt từ chat bot đã qua cổng thì `PORTAL_ACTOR` có mặt."""
    return "owner"


def note_steer(hub: Any, run_id: str) -> None:
    """Người steer/nhắn thêm vào run điều phối viên đang chạy → thêm họ vào tập người mà run làm thay (giao quyền thu hẹp)."""
    cur = current_actor()
    if not active(hub) or cur is None:
        return
    try:
        run = hub.store.get_run(run_id) or {}
        opts = dict(run.get("run_opts") or {})
        pa = dict(opts.get("portal_actor") or {"principals": [], "roles": [VIEWER], "source": "unknown"})
        pa["principals"] = sorted(set(pa.get("principals") or []) | {cur["principal"]})
        pa["roles"] = sorted(set(pa.get("roles") or []) | {cur["role"]})
        opts["portal_actor"] = pa
        hub.store.conn.execute("UPDATE runs SET run_opts=? WHERE id=?", (json.dumps(opts, ensure_ascii=False), run_id))
    except Exception:  # best-effort: không ghi được → lượt steer vẫn đã qua cổng chat của chính người đó
        log.warning("không ghi được người steer vào run %s", run_id, exc_info=True)


def actors(hub: Any, run_id: str | None) -> tuple[list[str], list[str]]:
    """(principals, roles) mà run điều phối viên `run_id` làm thay + vai trò HIỆN TẠI trong sổ. Không có khối → ([], [viewer])."""
    if not run_id:
        return [], [VIEWER]
    try:
        run = hub.store.get_run(run_id) or {}
    except Exception:  # fail-closed: không đọc được run → chỉ đọc (viewer)
        run = {}
    pa = (run.get("run_opts") or {}).get("portal_actor")
    if not isinstance(pa, dict):
        return [], [VIEWER]
    principals = sorted({str(p) for p in pa.get("principals") or [] if account_of(p)})
    roles = [str(r) for r in pa.get("roles") or [] if r in ROLE_VI] or [VIEWER]
    roles += [roster_role(hub, account_of(p)) or VIEWER for p in principals]  # bị hạ/gỡ giữa chừng → thu hẹp ngay
    return principals, sorted(set(roles))


def manager_block(hub: Any, run_id: str | None, method: str, params: Any) -> str | None:
    """Lớp 2 (daemon) + lớp 1: MỌI vai trò trong tập phải qua `block` (cùng cổng như web). Local → None."""
    if not active(hub):
        return None
    principals, roles = actors(hub, run_id)
    for r in roles:
        whys = [block(hub, r, method, params, principal=p) for p in (principals or [None])]
        if all(w is not None for w in whys):
            return (f"điều phối viên làm thay người đã nhắn — vai trò {ROLE_VI.get(weakest(roles), weakest(roles))}: {whys[0]}. "
                    "Nhờ quản trị Studio làm việc này.")
    return None


# Lớp 1: khả năng mỗi tool GHI của điều phối viên đòi (cùng khả năng web đòi cho thao tác tương ứng). Không có ở đây → manage_policy.
OP_CAPS: dict[str, Cap] = {
    **{op: Cap.MANAGE_AGENTS for op in (
        "agent_create", "agent_clone", "agent_update", "agent_archive", "agent_restore", "team_create", "team_edit", "team_member_add",
        "team_member_rm", "team_archive", "team_restore", "learn_propose", "learn_refine", "schedule_create", "schedule_pause",
        "schedule_resume", "schedule_rm", "workstream_create", "workstream_update", "task_cancel", "task_reassign")},
    "system_job": Cap.MANAGE_INTEGRATIONS,
    **{op: Cap.RUN_AGENTS for op in ("task_create", "task_comment", "task_retry", "run_start", "schedule_run_now", "workstream_state_set")},
    "run_steer": Cap.CHAT, "conversation_set_workstream": Cap.CHAT,
    "question_answer": Cap.ANSWER_QUESTIONS, "question_escalate": Cap.ANSWER_QUESTIONS,
    "estop_on": Cap.ESTOP_ON, "approval_escalate": Cap.APPROVE_ROUTINE, "privacy_raise": Cap.RUN_AGENTS,
    # giao tiếp với người — không đổi trạng thái hub (thao tác xin phép chỉ chạy khi NGƯỜI đủ vai trò chọn "Cho phép")
    "notify_owner": Cap.READ, "ask_owner": Cap.READ, "ask_owner_permission": Cap.READ,
}


def op_block(hub: Any, run: dict[str, Any], op: str, args: dict[str, Any]) -> str | None:
    if not active(hub):
        return None
    if op == "approval_decide":
        return manager_block(hub, run["id"], "approval.manager_decide", {"id": args.get("approval_id"), "decision": args.get("decision")})
    if op in ("run_stop", "run_steer"):
        return manager_block(hub, run["id"], "run.stop" if op == "run_stop" else "run.steer", {"id": args.get("id") or args.get("run_id")})
    _, roles = actors(hub, run["id"])
    cap = OP_CAPS.get(op, Cap.MANAGE_POLICY)
    if all(can(r, cap) for r in roles):
        return None
    w = weakest(roles)
    return (f"điều phối viên làm thay người đã nhắn — vai trò {ROLE_VI.get(w, w)} không đủ quyền cho tool {op} "
            f"({lock_reason(cap, w)}). Nhờ quản trị Studio làm việc này.")


def conv_block(hub: Any, conv: dict[str, Any], action: str, *, chat: bool = False) -> None:
    """Ném Blocked khi người hiện tại không được `action` hội thoại `conv` của người khác. Local / không có người Studio → cho qua.
    Hội thoại không có người tạo: nhắn tiếp chỉ admin+ (chữ của member vào ngữ cảnh lượt sau của admin — chèn lệnh qua LLM)."""
    if not active(hub):
        return
    cur = current_actor()
    if cur is None:
        return
    owner = conv.get("created_by")
    if owner and owner == cur["principal"]:
        return
    if can(cur["role"], Cap.MANAGE_AGENTS):
        return
    from ..errors import Blocked

    if chat and not owner:
        raise Blocked(f"Hội thoại {conv.get('id')} không thuộc riêng ai — chỉ quản trị Studio nhắn tiếp được. Hãy mở cuộc trò chuyện mới.",
                      data={"reason": "role_forbidden", "role": cur["role"], "conversation_id": conv.get("id")})
    raise Blocked(f"Hội thoại {conv.get('id')} là của người khác — chỉ người tạo hoặc quản trị Studio được {action}.",
                  data={"reason": "role_forbidden", "role": cur["role"], "conversation_id": conv.get("id")})


def creator_principal(hub: Any) -> str | None:
    cur = current_actor()
    return cur["principal"] if (cur and active(hub)) else None


def ui_caps(role: str | None) -> dict[str, bool]:
    """{tên khả năng: được?} cho template web (chỉ UX — daemon mới chặn)."""
    return {c.value: can(role, c) for c in Cap}


def roles_text(roles: Iterable[str]) -> str:
    return ", ".join(ROLE_VI.get(r, r) for r in roles)


__all__ = ["DELEGATED", "OP_CAPS", "PORTAL_ACTOR", "active", "actor_for_submit", "actors", "block", "conv_block", "creator_principal",
           "current_actor", "deny", "manager_block", "note_steer", "op_block", "principal_for", "question_assigners", "roster_owner",
           "roster_role", "run_assigners", "ui_caps", "web_identity"]
