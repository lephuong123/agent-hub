"""Vai trò Studio + bảng khả năng (plan-studio-portal §6.1; port `yourharness/cloud/contracts.py` — bỏ phần billing).

Hàm ở đây THUẦN (không IO) — portal (`portal/members.py`) và hub (`studio/permissions.py`, web) cùng import.

- Quyền kiểm theo KHẢ NĂNG (`Cap`), không theo thứ hạng vai trò. `can(role, cap)` fail-closed: vai trò/khả năng lạ → False.
- `Cap.MACHINE` = thao tác của QUẢN TRỊ MÁY (cập nhật hub, xuất/nhập, sao lưu, admin.*, sổ thành viên…) — không vai trò Studio nào có;
  người của Studio vào qua cổng không bao giờ gọi được (chỉ CLI của người trên máy / admind).
- Một Chủ Studio duy nhất (Q-chốt): đổi vai trò KHÔNG BAO GIỜ tạo hay gỡ owner — chỉ qua chuyển quyền sở hữu (`can_assign_role`).
"""

from __future__ import annotations

import enum
from typing import Iterable, Mapping

ROLES: tuple[str, ...] = ("owner", "admin", "member", "viewer")
ROLE_RANK: Mapping[str, int] = {"viewer": 0, "member": 1, "admin": 2, "owner": 3}
VIEWER = "viewer"
ROLE_VI: Mapping[str, str] = {"owner": "Chủ Studio", "admin": "Quản trị", "member": "Thành viên", "viewer": "Người xem"}


class Cap(str, enum.Enum):
    READ = "read"                                # xem agent/run/task/kết quả/hội thoại trong Studio
    CHAT = "chat"                                # nói chuyện với điều phối viên, steer run
    ANSWER_QUESTIONS = "answer_questions"        # trả lời câu hỏi agent hỏi người
    RUN_AGENTS = "run_agents"                    # giao việc/chạy run/task, dừng run của mình
    APPROVE_ROUTINE = "approve_routine"          # duyệt approval không phá huỷ (write/uncertain)
    APPROVE_DESTRUCTIVE = "approve_destructive"  # phá huỷ / tài nguyên bảo vệ / "luôn cho phép" / grant theo luật
    MANAGE_AGENTS = "manage_agents"              # agent, team, lịch, template, tri thức; dừng run của người khác
    MANAGE_POLICY = "manage_policy"              # guard, policy, trust, gates, config, golden
    MANAGE_SECRETS = "manage_secrets"            # secret store (đặt/xoá; không bao giờ đọc giá trị)
    MANAGE_AI_PROVIDER = "manage_ai_provider"    # tài khoản Claude, provider/model
    MANAGE_INTEGRATIONS = "manage_integrations"  # Telegram/Slack/MCP/hệ thống ngoài/filehub
    MANAGE_MEMBERS = "manage_members"            # mời/gỡ/đổi vai trò (trong giới hạn `can_assign_role`)
    VIEW_AUDIT = "view_audit"                    # audit, log, trace, gói chẩn đoán, hiệu năng
    ESTOP_ON = "estop_on"                        # bật dừng khẩn cấp
    ESTOP_OFF = "estop_off"                      # tắt dừng khẩn cấp
    DELETE_STUDIO = "delete_studio"              # xoá Studio, chuyển quyền sở hữu
    MACHINE = "machine"                          # chỉ quản trị máy — KHÔNG vai trò Studio nào có


_VIEWER = frozenset({Cap.READ})
_MEMBER = _VIEWER | {Cap.CHAT, Cap.ANSWER_QUESTIONS, Cap.RUN_AGENTS, Cap.APPROVE_ROUTINE, Cap.ESTOP_ON}
_ADMIN = _MEMBER | {Cap.APPROVE_DESTRUCTIVE, Cap.MANAGE_AGENTS, Cap.MANAGE_POLICY, Cap.MANAGE_SECRETS, Cap.MANAGE_AI_PROVIDER,
                    Cap.MANAGE_INTEGRATIONS, Cap.MANAGE_MEMBERS, Cap.VIEW_AUDIT, Cap.ESTOP_OFF}
_OWNER = _ADMIN | {Cap.DELETE_STUDIO}

ROLE_CAPS: Mapping[str, frozenset[Cap]] = {"viewer": _VIEWER, "member": _MEMBER, "admin": _ADMIN, "owner": _OWNER}

CAP_VI: Mapping[str, str] = {
    "read": "xem", "chat": "nói chuyện với điều phối viên", "answer_questions": "trả lời câu hỏi của agent",
    "run_agents": "giao việc / chạy agent", "approve_routine": "duyệt thao tác thường",
    "approve_destructive": "duyệt thao tác phá huỷ", "manage_agents": "quản lý agent, team, lịch",
    "manage_policy": "đổi chính sách, cấu hình", "manage_secrets": "quản lý khoá bí mật",
    "manage_ai_provider": "quản lý tài khoản AI", "manage_integrations": "quản lý tích hợp (Telegram, Slack, MCP…)",
    "manage_members": "quản lý thành viên", "view_audit": "xem nhật ký kiểm toán", "estop_on": "bật dừng khẩn cấp",
    "estop_off": "tắt dừng khẩn cấp", "delete_studio": "xoá / chuyển quyền Studio", "machine": "quản trị máy",
}


def as_cap(capability: str | Cap) -> Cap | None:
    if isinstance(capability, Cap):
        return capability
    try:
        return Cap(capability)
    except ValueError:
        return None


def can(role: str | None, capability: str | Cap) -> bool:
    """Vai trò `role` có khả năng `capability` không. Fail-closed: role None/lạ hoặc capability lạ → False."""
    caps = ROLE_CAPS.get(role or "")
    cap = as_cap(capability)
    return caps is not None and cap is not None and cap in caps


def can_assign_role(actor: str | None, current: str | None, new: str | None) -> bool:
    """`actor` được đổi vai trò một thành viên từ `current` (None = mời mới) sang `new` (None = gỡ khỏi Studio) không.

    Studio có MỘT chủ: không ai đổi/gỡ/tạo owner bằng thao tác này (chỉ chuyển quyền sở hữu). owner: mọi vai trò khác;
    admin: chỉ trong {admin, member, viewer}; còn lại: không."""
    if not can(actor, Cap.MANAGE_MEMBERS):
        return False
    for r in (current, new):
        if r is not None and r not in ROLES:
            return False
    if current is None and new is None:
        return False
    if current == "owner" or new == "owner":
        return False
    return actor in ("owner", "admin")


def min_role(a: str | None, b: str | None) -> str:
    """Vai trò thấp hơn (None/lạ = viewer)."""
    ra, rb = (a if a in ROLE_RANK else VIEWER), (b if b in ROLE_RANK else VIEWER)
    return ra if ROLE_RANK[ra] <= ROLE_RANK[rb] else rb


def weakest(roles: Iterable[str | None]) -> str:
    rs = [r if r in ROLE_RANK else VIEWER for r in roles] or [VIEWER]
    return min(rs, key=lambda r: ROLE_RANK[r])


def effective_ok(roles: Iterable[str | None], cap: Cap | str) -> bool:
    """GIAO quyền: rỗng → chỉ đọc; MỌI vai trò (None = viewer) phải có `cap`."""
    rs = [r or VIEWER for r in roles] or [VIEWER]
    return all(can(r, cap) for r in rs)


def lock_reason(cap: Cap | str, role: str | None) -> str | None:
    """Câu giải thích (tiếng Việt) khi `role` không có `cap` — web hiện cạnh nút bị khoá; None = được phép."""
    if can(role, cap):
        return None
    c = as_cap(cap)
    if c is Cap.MACHINE:
        return "Chỉ quản trị máy chạy hub làm được việc này."
    need = next((r for r in ("member", "admin", "owner") if c is not None and can(r, c)), "owner")
    what = CAP_VI.get(c.value if c else str(cap), str(cap))
    return f"Cần vai trò {ROLE_VI[need]} trở lên để {what}. Vai trò của bạn: {ROLE_VI.get(role or VIEWER, ROLE_VI[VIEWER])}."


# Lớp approval "thường": write/uncertain/safe — còn lại (destructive, lạ, thiếu) = phá huỷ.
ROUTINE_RISK = ("write", "uncertain", "safe")


def approval_capability(*, destructive: bool, always: bool = False, grant_rule: bool = False, protected: bool = False) -> Cap:
    return Cap.APPROVE_DESTRUCTIVE if (destructive or always or grant_rule or protected) else Cap.APPROVE_ROUTINE


def estop_capability(on: bool) -> Cap:
    return Cap.ESTOP_ON if on else Cap.ESTOP_OFF


__all__ = ["CAP_VI", "Cap", "ROLES", "ROLE_CAPS", "ROLE_RANK", "ROLE_VI", "ROUTINE_RISK", "VIEWER", "approval_capability", "as_cap", "can",
           "can_assign_role", "effective_ok", "estop_capability", "lock_reason", "min_role", "weakest"]
