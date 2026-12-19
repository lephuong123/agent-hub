"""Xác thực NGƯỜI GỌI RPC của daemon (H-01, H-05) — lớp phòng thủ không phụ thuộc cách agent viết lệnh.

Vì sao cần: agent chạy CÙNG user OS với hub; quyền file socket (0600) không phân biệt được "người" với
"tiến trình con của run". Bộ phân loại lệnh chỉ là một lớp (lách được bằng cách viết khác). Ở đây daemon tự
xác định ai đang gọi, theo hai bằng chứng độc lập:

1. **Token người** — file 0600 cạnh socket (`<socket>.auth`, ví dụ `HUB_HOME/hub.sock.auth`), sinh lại mỗi lần
   daemon khởi động. CLI/TUI/MCP của người đọc TỰ ĐỘNG (không thêm bước tay) và gửi trong `params._auth`; daemon bỏ
   khoá này trước khi xử lý (không vào audit/log). Token KHÔNG nằm trong env của run; sandbox của run chặn đọc file
   (`guard/runtime.py`), bộ phân loại coi mọi chuỗi chứa đường dẫn socket là `forbidden`.
2. **Tiến trình ngang hàng** — pid của đầu kia socket do KERNEL báo (`LOCAL_PEERPID` trên macOS, `SO_PEERCRED`
   trên Linux), rồi:
   - đi ngược cây tiến trình (ppid): gặp pid tiến trình `claude` của một run đang chạy → là agent;
   - session id (`getsid`): run được spawn với `start_new_session` nên mọi hậu duệ (kể cả `nohup`, `&`, double-fork
     đã mồ côi về launchd/init) giữ session = pid của run, trừ khi tự gọi `setsid()`;
   - biến môi trường `CFHARNESS_RUN_ID` của tiến trình gọi (đọc qua `KERN_PROCARGS2` / `/proc/<pid>/environ`).
   Windows (`oscompat.py`, `transport.py`): pid ngang hàng từ bảng TCP của kernel (kênh là TCP loopback), daemon từ chối
   kết nối khác user; ppid qua Toolhelp32; thay session bằng **Job Object** của run (hậu duệ không thoát được trừ khi
   tiến trình được tạo NGOÀI cây, vd WMI/Task Scheduler — bộ phân loại coi là phá huỷ); env đọc qua PEB.

Phương thức NHẠY CẢM (`HUMAN_ONLY`) chỉ chạy khi: có token đúng VÀ không có dấu hiệu nào là agent. Agent gọi
`learn.propose` không bị từ chối mà bị hạ xuống `created_by="agent"` (đi qua guard học đầy đủ — H-05). Lời gọi
không qua socket (in-process: test, MCP in-process) là nội bộ → tin cậy.

Giới hạn (ghi ở `docs/dev-notes/hardening-SEC.md`): một tiến trình con của run gọi `setsid()` rồi double-fork, xoá
env, VÀ đọc được token thì qua được lớp 2 — vì vậy lớp sandbox OS (chặn đọc token + chặn kết nối Unix socket, kế thừa
cho mọi hậu duệ, không thoát được bằng setsid/launchctl — đã kiểm chứng) là lớp chính khi bật.
"""

from __future__ import annotations

import contextvars
import ctypes
import ctypes.util
import hmac
import os
import re
import secrets
import socket
import struct
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import names as _names
from .oscompat import IS_WINDOWS, JOBS, owned_by_me, win_environ, win_parent_pids, win_start_time

if TYPE_CHECKING:
    from .hub import Hub

AUTH_PARAM = "_auth"
ENV_RUN_ID = "CFHARNESS_RUN_ID"

# Phương thức chỉ NGƯỜI được gọi (token + không phải hậu duệ run). Thêm method nhạy cảm mới → thêm vào đây + test.
HUMAN_ONLY: frozenset[str] = frozenset(
    {
        # phê duyệt / chính sách an toàn. `approval.manager_decide`: agent thường không bao giờ; điều phối viên qua MANAGER_ALLOWED
        # (chỉ approval routed_to=manager — docs/dev-notes/approval-profiles.md); người dùng approval.approve|deny
        "approval.approve", "approval.deny", "approval.manager_decide",
        "guard.protect.add", "guard.protect.rm", "guard.integrity.accept", "guard.sandbox.set", "guard.sandbox.allow_domain", "guard.sandbox.dev_host", "guard.trust.set", "guard.trust.set_all", "guard.grant.set", "guard.grant.rm", "guard.repo_deny.add", "guard.repo_deny.rm",
        "config.set", "auth.reset", "hub.shutdown", "estop.set", "team.estop",
        # tài khoản runtime codex/grok (runtime/accounts.py): đăng nhập/đăng xuất CLI của người dùng — chỉ người
        "runtime_account.list", "runtime_account.refresh", "runtime_account.detect", "runtime_account.login_start",
        "runtime_account.login_cancel", "runtime_account.logout", "runtime_account.use", "runtime_account.rm",
        "runtime_account.login_code", "runtime_account.add_key",  # gemini: mã đăng nhập Google / khoá API (bí mật — gỡ trước audit)
        # vòng đời / cấu hình agent (tool_policy, permission_mode… là bề mặt nâng quyền)
        "agent.create", "agent.update", "agent.delete", "agent.restore", "agent.purge", "agent.clone", "agent.import",
        "agent.create_from_template", "mcp.agent_create",
        # MCP tầng hub (mcp_client/hub_layer.py, §C): server được nạp vào MỌI run (chạy ngoài sandbox OS) + phát tán sang cấu hình claude
        # của tài khoản — chỉ người (không MANAGER_ALLOWED: điều phối viên chỉ đọc `mcp.hub_list`)
        "mcp.hub_add", "mcp.hub_update", "mcp.hub_rm", "mcp.hub_enable", "mcp.sync_accounts", "mcp.probe", "mcp.disconnect",
        # đăng nhập OAuth của server đó trên từng tài khoản (PTY `claude mcp login`, mcp_client/hub_login.py): link authorize + URL chuyển hướng
        # (code dùng một lần) — chỉ người; status cũng chỉ người (trả link authorize)
        "mcp.login_start", "mcp.login_code", "mcp.login_status", "mcp.login_cancel",
        # học (H-05): propose bị HẠ xuống created_by=agent thay vì từ chối — xem `DOWNGRADE`
        "learn.propose", "learn.rollback", "learn.retry", "learn.refine", "learn.policy_set", "learn.review_cancel",
        "knowledge.pin", "curation.rollback", "eval.post_apply",
        # graph memory (learn graph …): xem graph MỌI agent + bảo trì (consolidation/chốt độ tin cậy). Agent tra graph của mình qua memory_recall
        "learn.graph_stats", "learn.graph_fact", "learn.graph_consolidate", "learn.graph_settle", "learn.graph_view",
        # skill manager của người (learning/skill_rpc.py): ghi skill với created_by=user — agent học qua learnself/review, không qua đây
        "knowledge.skill_save", "knowledge.skill_archive", "knowledge.skill_restore", "knowledge.skill_import", "knowledge.skill_promote",
        # golden task = chính sách an toàn (Q-07)
        "golden.add", "golden.rm", "golden.update", "golden.restore", "golden.dismiss", "golden.from_run",
        "golden.suggestion_approve", "golden.suggestion_reject", "golden.suggest_scan",  # đề xuất golden: hub đề xuất (vòng nền), người quyết
        # secret (MCP bên thứ ba do claude quản lý — hub chỉ còn `mcp.list` chỉ đọc, plan-mcp-claude-native PR7)
        "secret.set", "secret.rm",
        # thao tác phá huỷ workspace / tiếp quản / team
        "run.revert", "run.takeover", "run.takeover_record",
        "workspace.unlock",  # gỡ khoá repo của run khác = cho hai run ghi chồng (workspace-parallel B3)
        "team.create", "team.update", "team.archive", "team.restore", "team.member_set", "team.member_rm",
        # V2-N1: bề mặt quản trị luồng CLI thêm sau (revert về revision cũ = nâng quyền; purge = xoá vĩnh viễn; archive/pause = DoS)
        "agent.archive", "agent.revert", "agent.pause", "agent.resume", "trash.restore", "trash.purge", "task.archive", "task.reassign",
        # plan-reply-ux D3: danh sách task treo (đọc) của chủ hub — kèm block_reason/lệnh người phải chạy; agent dùng task_show/hub-self
        "task.stuck",
        # Telegram (chat/rpc.py): token bot, allowlist chat, gửi tin — agent không được tự ghép chat của nó vào allowlist
        "telegram.setup", "telegram.pending", "telegram.allow", "telegram.revoke", "telegram.disable", "telegram.test", "telegram.repair",
        # Slack 2 chiều (chat/slack/rpc.py): như Telegram — token bot/app, allowlist DM + người, gửi tin
        "slack.verify_bot", "slack.setup", "slack.pending", "slack.allow", "slack.revoke", "slack.disable", "slack.test",
        # gửi thử thông báo (guard/rpc.py): `channels` gửi qua bot Telegram/Slack tới chat trong allowlist — như telegram.test|slack.test
        "notify.test",
        # M7: chỉ định điều phối viên (cấp quyền manager), nhắn/tick manager (agent khác không được "ra lệnh" cho manager)
        "manager.set", "manager.chat", "manager.tick",
        # "Thử lại ngay" câu hỏi chờ sau lượt hỏng (plan-reply-ux-followups F1) — chạy một run điều phối viên, như manager.chat
        "manager.retry_now",
        # lệnh trực tiếp `@agent`/`@team` (manager/direct.py): gợi ý đích — đọc, nhưng nhất quán với manager.chat (chỉ người dùng ô chat)
        "manager.mentions",
        # dải "Việc của cuộc trò chuyện này" (plan-reply-ux C2): đọc việc theo hội thoại của NGƯỜI — cùng lớp với ô chat (web)
        "manager.conv_work",
        # B2 plan-reply-ux: đọc toàn văn MỘT tin của hội thoại điều phối viên ("Xem đầy đủ" trên web) — chỉ người, như trang Điều phối
        "manager.message_get",
        # lưu trữ/khôi phục hội thoại điều phối viên (xoá mềm `archived_at`) — dọn lịch sử của người, agent/điều phối viên không được
        "manager.archive", "manager.unarchive",
        # luồng việc + sửa hội thoại (đổi tên/gắn luồng/lưu trữ): người; điều phối viên dùng tool hub-self workstream_* (managerself.call)
        "manager.conversation_update", "manager.conversation_read", "workstream.create", "workstream.update", "workstream.delete",
        # UX: trả lời/chuyển/huỷ câu hỏi của agent — agent không tự trả lời câu hỏi (của mình hay agent khác). Điều phối viên trả lời/
        # chuyển lên người qua MANAGER_ALLOWED, chỉ khi câu hỏi đang `with_manager` (manager/permissions.check_rpc)
        "question.answer", "question.escalate", "question.cancel",
        # Hệ thống ngoài hub (systems/): launchctl/schtasks chạy NGOÀI sandbox trong daemon — đăng ký/khoá chỉ người; thao tác job: người hoặc
        # điều phối viên (MANAGER_ALLOWED, chỉ job đã đăng ký + không khoá)
        "system.scan", "system.add", "system.rm", "system.lock", "system.job",
        # Lịch chạy tự động (schedules/): lịch = việc chạy lặp NGOÀI phiên người (tốn tiền, gửi tin) — chỉ người; điều phối viên qua
        # MANAGER_ALLOWED (create/pause/resume/rm/run_now lịch CỦA MÌNH, trần số lịch/tần suất/ngân sách — schedules.manager_check)
        "schedule.create", "schedule.update", "schedule.pause", "schedule.resume", "schedule.rm", "schedule.run_now",
        # Cập nhật cfharness (updater.py): cài đè phần mềm + dừng/khởi động lại daemon NGOÀI sandbox — chỉ người
        "update.start", "update.rollback",
        # Sao lưu (backup.py): tạo = ghi file lớn vào HUB_HOME; kiểm/kế hoạch khôi phục = đọc bản sao chứa toàn bộ dữ liệu hub — chỉ người.
        # Khôi phục không có RPC (daemon phải dừng; CLI `backup restore` ∈ HUB_HUMAN_ONLY_CLI)
        "backup.create", "backup.verify", "backup.restore_plan",
        # Log hệ thống (logs_rpc.py, L1): xem/đổi level log của daemon — level DEBUG lộ thêm chi tiết vận hành, chỉ người
        "logs.levels", "logs.level",
        # L6 (công cụ debug): đọc log hệ thống + dòng thời gian của yêu cầu/run — lộ chi tiết vận hành, đường dẫn, id của mọi agent; chỉ người
        "logs.query", "trace.get",
        # Đo hiệu năng (perf.py): đọc tổng hợp (route/method + ms) + web đẩy ảnh chụp — agent không giả số liệu, không xem vận hành
        "perf.stats", "perf.report",
        # L7 (gói chẩn đoán, support_bundle.py): gói gom log + doctor + trạng thái + dòng thời gian run (+ raw transcript khi người chọn) —
        # đọc lộ chi tiết vận hành của mọi agent, ghi file vào exports/; chỉ người (kể cả kế hoạch/danh sách)
        "support.plan", "support.create", "support.list",
        # Xuất toàn bộ hub (hub_transfer.py): gói chứa hub.db + tri thức + transcript MỌI agent, dừng run đang chạy — chỉ người.
        # Nhập không có RPC (daemon đích phải dừng; CLI `hub import` ∈ HUB_HUMAN_ONLY_CLI)
        "hub.export",
        # Chuyển nhà (hub_freeze.py): gỡ đóng băng = cho máy cũ chạy lại run/lịch/bot song song máy mới (409 Telegram, chia sự kiện Slack,
        # OAuth xoay vòng) — chỉ người. hub.doctor (hub_doctor.py) chỉ đọc nhưng lộ đường dẫn/tên secret/repo của người — chỉ người.
        "hub.freeze", "hub.unfreeze", "hub.doctor",
        # Dung lượng + dọn thư mục làm việc (housekeeping.py): đọc lộ đường dẫn workspace của mọi agent; dọn = xoá thư mục trên đĩa — chỉ người
        "hub.housekeeping", "hub.cleanup",
        # Worktree của task (housekeeping.py, luồng B): danh sách lộ repo/nhánh của mọi task; dọn = `git worktree remove` + `git branch -d` — chỉ người
        "worktree.list", "worktree.clean",
        # Xuất/nhập hub từ web (hub_transfer_web.py, PR6): nhận passphrase, đọc gói tải lên, dừng daemon để nhập đè hub.db, lộ đường
        # dẫn/tên secret — chỉ người (kể cả các method chỉ đọc)
        "hub.transfer_status", "hub.export_start", "hub.export_status", "hub.import_plan", "hub.import_start", "hub.import_status",
        # Tài khoản Claude (accounts/): token = quyền dùng tài khoản Claude của người; đổi tài khoản CHỈ do người (không tự đổi, không
        # MANAGER_ALLOWED) — agent không được tự thêm/đổi/xoá/kiểm tài khoản hay mở phiên `claude setup-token`
        "account.login_start", "account.login_finish", "account.login_cancel", "account.add_token", "account.use", "account.rename",
        "account.rm", "account.check", "account.claudeai_status", "account.claudeai_login_start", "account.claudeai_login_finish",
        "account.claudeai_logout",
        # số liệu sử dụng theo tài khoản (accounts/usage.py, PR-D3): lộ chi phí/token theo agent + khoá tài khoản — chỉ người (chỉ đọc)
        "account.usage", "account.summary",
        # Model local (provider_rpc.py, plan-local-models PR6): bật/tắt/đổi endpoint + model (bật LAN = prompt đi trên LAN), probe theo nhu cầu,
        # trạng thái lộ endpoint/id run chờ — chỉ người (không MANAGER_ALLOWED: điều phối viên không bao giờ đặt provider)
        "provider.status", "provider.waits", "provider.test", "provider.enable", "provider.disable", "provider.set",
        # PR7 (provider_qualify.py): qualify chạy run eval cloud tốn tiền + đổi định tuyến (tạm ngưng/bật lại tuyến local) — chỉ người
        "provider.qualify", "provider.qualify_status", "provider.qualify_results", "provider.qualify_cancel", "provider.route_resume",
        # Riêng tư local_only (privacy_rpc.py, PR5): hạ mức / giải mật / đặt lại tri thức = đưa dữ liệu riêng tư về tầm của cloud — chỉ người
        # (không MANAGER_ALLOWED). Nâng mức `privacy.raise`: người + điều phối viên (MANAGER_ALLOWED). Đọc: chỉ người (lộ id dữ liệu riêng tư)
        "privacy.status", "privacy.knowledge", "privacy.raise", "privacy.lower", "privacy.declassify", "privacy.reset_knowledge",
        # Tổng quan máy (admin_overview.py): CHỈ ĐỌC nhưng lộ hoạt động của user OS khác trên máy (chi phí, số run) — chỉ người
        "admin.overview",
        # Hộp thư "Việc được giao" từ Team user của Super Admin Console (team_inbox.py): nhận/từ chối/nộp = quyết định của NGƯỜI (BR-SA-02)
        "inbox.list", "inbox.accept", "inbox.reject", "inbox.submit",
        # Vào/ra web + thiết bị tin cậy (web_events.py): ghi audit + phát event → Telegram — agent không được giả "đăng nhập"/"thu hồi"
        "web.notify",
        # Ghi audit tuỳ ý (mcp_server/rpc.py audit.record): actor/channel/summary do người gọi tự khai — chỉ web/CLI của người dùng;
        # agent/hook/hub-self không cần (audit của agent do daemon tự ghi khi bọc MUTATING, actor=agent) → agent không giả "user duyệt"
        "audit.record",
        # Đọc nhật ký kiểm toán (L3, plan-logging.md A5): lộ mọi thao tác, kênh, principal, ip của người — agent không đọc audit
        "audit.list",
        # Kiểm chuỗi băm audit (L4, audit_chain.py): chỉ đọc nhưng lộ id/băm + có thể phát cảnh báo tamper — chỉ người
        "audit.verify",
        # L5 (A7): xuất audit ra file (exports/, có cột băm) + thẻ "Hoạt động theo người" (đếm theo principal × ngày) — chỉ người
        "audit.export", "audit.activity",
        # Quản trị máy (admin_rpc.py, docs/dev-notes/admin-users.md): đọc trạng thái/audit/chính sách user khác (admin), bật/gỡ ESTOP admin,
        # trang minh bạch phía user — mọi method admin.* chỉ người; phía admin còn kiểm nhóm cfharness-admin (admin_control.require_admin)
        "admin.users", "admin.user", "admin.estop_list", "admin.estop_set", "admin.alerts", "admin.audit", "admin.policy",
        "admin.nav", "admin.self", "admin.setup_check",
        # Directory hub cho app desktop (admin_directory.py, C5 — docs/dev-notes/desktop-app.md): danh mục hub của MỌI user trên máy, token
        # directory (xoay = ghi), `admin.directory_serve` do web gọi sau khi nhận token từ route công khai — chỉ người + nhóm cfharness-admin
        "admin.directory", "admin.directory_status", "admin.directory_token", "admin.directory_serve",
        # Xem/mở file trong workspace của run/agent (fileview.py): đọc ngoài sandbox của agent gọi (workspace agent KHÁC) + mở app trên máy
        "file.read", "file.open",
        # Dựng lại chỉ mục tìm kiếm hội thoại (session_search.py): ghi lại FTS + quét lại MỌI transcript, tốn CPU/IO — bảo trì của người
        "session.reindex",
        # Thư mục chung Không gian số (filehub/): gỡ/đổi tên thư mục, duyệt lô xoá đang giữ — chỉ người (không MANAGER_ALLOWED)
        "filehub.remove", "filehub.rename", "filehub.resume",
        # Cổng cfharness (filehub/lane/, plan-filehub-lane.md): khoá hub của người (secret store) — nhập/thử/xoá/thêm thư mục/cây mồ côi
        "filehub.lane_setup", "filehub.lane_disable", "filehub.lane_test", "filehub.lane_orphan", "filehub.lane_add",
        # Studio qua cổng đăng nhập (studio/rpc.py, plan-studio-portal S2): đăng nhập bằng token handoff (chỉ tiến trình web), sổ thành
        # viên / entitlements / thu hồi phiên (chỉ CLI của người trên máy — admind) — không MANAGER_ALLOWED
        "studio.status", "studio.portal_login", "studio.members_sync", "studio.entitlements_sync", "studio.sessions_revoke",
        # S6: vai trò của người đang gọi (template web) + ghép nối Telegram/Slack CÁ NHÂN (studio/chat_links.py)
        "studio.me", "studio.chat_pair_me", "studio.chat_unpair",
    }
)
DOWNGRADE = frozenset({"learn.propose"})

# Method ĐỌC mà kết quả phụ thuộc người gọi (phạm vi nhìn) → daemon phải xác định ĐẦY ĐỦ người gọi (cây tiến trình/env như method
# ghi), không dùng đường nóng. Tìm kiếm hội thoại/memory: agent thường chỉ thấy của mình + team; điều phối viên/người thấy hết
# (session_search.py, mcp_server/surface_rpc.py).
SCOPED_READ: frozenset[str] = frozenset({"session.search", "session.search_self", "memory.search", "memory.search_self", "memory.recall", "memory.recall_self",
                                          # cổng cfharness: tool hub-self `fs_*` — ràng run_id với tiến trình gọi (cần xác định ĐẦY ĐỦ người gọi)
                                          "fsself.call"})

# Method GHI mà agent (trong run) ĐƯỢC gọi — mỗi method phải có lý do. Method ghi mới phải nằm ở HUMAN_ONLY hoặc ở đây
# (test `test_every_mutating_method_is_classified` fail nếu chưa phân loại — tránh lặp lỗi phối hợp kiểu V2-N1).
AGENT_ALLOWED_MUTATING: dict[str, str] = {
    "run.start": "lead/agent điều phối khởi chạy run khác — vẫn chịu guard/budget/ESTOP",
    "run.continue": "tiếp hội thoại — run mới vẫn chịu guard",
    "run.resume": "tiếp run gián đoạn — run mới vẫn chịu guard",
    "run.steer": "gửi tin vào run — không đổi quyền",
    "run.stop": "dừng run — an toàn (không phá dữ liệu)",
    "mcp.run": "tool MCP hub_run — như run.start",
    "mcp.team_run": "chạy task team — như task.create",
    "mcp.cancel_task": "huỷ task — trạng thái task, không phá dữ liệu",
    "task.create": "lead tạo task con",
    "task.comment": "bình luận task",
    "task.block": "worker báo bị chặn",
    "task.unblock": "gỡ chặn task",
    "task.link": "nối DAG (chống chu trình ở service)",
    "task.retry": "thử lại task — chịu circuit breaker/budget",
    "feedback.record": "Signal — audit ghi actor=agent",
    "learn.signal_add": "Signal — audit ghi actor=agent",
    "learn.canary_check": "chỉ đánh giá canary theo luật, không áp thay đổi của người",
    "regression.check": "chỉ rollback entry tự động (không bao giờ entry của người — H-04)",
    "eval.run": "chạy golden trên bản sao home (không đổi golden)",
    "eval.batch": "như eval.run",
    "eval.check": "eval gate trên bản sao",
    "digest.run": "tạo digest/Slack — không đổi chính sách",
    "curator.run": "curator pha 1 — qua Ledger, chịu eval gate",
    "curation.run": "curator liên agent — qua pipeline (created_by=curator)",
    "curation.phase2": "như curation.run",
    "curation.tick": "như curation.run",
    "agent.export": "xuất cấu hình (secret chỉ là tham chiếu ${NAME})",
    "officeself.call": "tool hub-self office_convert — daemon ràng run_id với người gọi; chỉ đọc/ghi tệp thường trong cwd của run (office/tools.py)",
    "managerself.call": "tool hub-self của run MANAGER — daemon ràng run_id với người gọi + kiểm MANAGER_ALLOWED/trường cấm (manager/permissions.py)",
}

# M7 — điều phối viên: method RPC mà người gọi `Caller.manager` (do ManagerService dựng TRONG daemon cho tool hub-self của run
# manager, không bao giờ từ socket) được gọi. Ngoài tập này → từ chối + audit. Method HUMAN_ONLY trong tập vẫn bị daemon kiểm
# trường cấm theo từng method (`manager.permissions.check_rpc`) — "toàn quyền trừ an toàn" (docs/plan/M7-manager.md).
# CỐ Ý KHÔNG có: approval.approve|deny (người), guard.*, golden.*, config.set, secret.*, mcp ghi, trash.purge/agent.purge, agent.revert, run.revert,
# estop tắt (estop.set chỉ on=true), manager.*, telegram.*, slack.*, learn.rollback/policy_set, run.takeover.
MANAGER_ALLOWED: dict[str, str] = {
    "agent.create": "tạo agent (MCP chỉ trong registry, không bypass/allow_bypass/extra_args/sandbox)",
    "agent.update": "sửa agent khác (trường cho phép; không bỏ mẫu chặn người đặt) — đi ledger",
    "agent.archive": "xoá mềm agent khác (khôi phục được)",
    "agent.restore": "khôi phục agent đã xoá mềm",
    "team.create": "tạo team (không chạm policies.learning)",
    "team.update": "sửa team (không chạm policies.learning)",
    "team.member_set": "thêm/sửa thành viên (không phải agent manager)",
    "team.member_rm": "gỡ thành viên",
    "team.archive": "xoá mềm team",
    "team.restore": "khôi phục team",
    "task.create": "giao việc (created_by=manager:<id>)",
    "task.comment": "bình luận task",
    "task.retry": "thử lại task",
    "task.reassign": "đổi người làm task chưa chạy (giữ task trong task gốc — thay cho huỷ rồi tạo lại)",
    "mcp.cancel_task": "huỷ task (dừng run + archive task và task con chưa xong)",
    "run.start": "run ad-hoc cho agent khác",
    "run.steer": "gửi tin vào run của agent khác",
    "run.stop": "dừng run của agent khác",
    "learn.refine": "yêu cầu review/tinh chỉnh tri thức của agent khác (qua pipeline)",
    "estop.set": "CHỈ bật ESTOP (on=true)",
    "question.answer": "trả lời câu hỏi của agent trong task khi câu hỏi đang chờ điều phối viên (with_manager) — không phải câu hỏi đã lên người",
    "question.escalate": "chuyển câu hỏi đang chờ điều phối viên lên người",
    # hồ sơ phê duyệt (approval-profiles.md): người GIAO lớp approval cho điều phối viên (approval.delegate_to_manager, chỉ người đặt)
    "approval.manager_decide": "cho phép/từ chối/chuyển người approval ĐANG giao cho điều phối viên (routed_to=manager): lớp người cho phép, ngoài "
                               "danh sách không-bao-giờ-tự-động, không phải approval của run điều phối viên, không bao giờ `always`, kèm lý do (audit manager:<agent>)",
    "system.job": "tạm dừng/bật lại/khởi động lại job launchd/Task Scheduler của hệ thống NGƯỜI đã đăng ký, job không bị khoá (đảo ngược được; trần/giờ)",
    # Lịch chạy tự động (schedules/service.manager_check, chạy ở cả 2 lớp): chỉ lịch do điều phối viên tạo; lịch của người = chỉ đọc
    "schedule.create": "tạo lịch theo yêu cầu người (≤ schedules.manager_max_active đang bật, khoảng ≥ schedules.min_interval_s, budget ≤ config_bounds, "
                       "ước tính $/ngày ≤ trần; đích agent/task theo luật run.start/task.create; không tạo từ chính lượt của lịch)",
    "schedule.pause": "tạm dừng lịch do điều phối viên tạo (đảo ngược được)",
    "schedule.resume": "bật lại lịch do điều phối viên tạo (kiểm lại trần)",
    "schedule.rm": "xoá mềm lịch do điều phối viên tạo (lịch sử lượt giữ nguyên)",
    "schedule.run_now": "chạy ngay một lượt lịch do điều phối viên tạo (trần schedules.manager_run_now_per_hour)",
    # plan-local-models PR5: nâng mức riêng tư = SIẾT (run sau chỉ chạy model local). Hạ mức/giải mật KHÔNG có ở đây (chỉ người)
    "privacy.raise": "đặt local_only cho agent/team (không phải agent điều phối viên) — chỉ siết, không bao giờ gỡ",
}


def all_mutating() -> frozenset[str]:
    """Hợp mọi danh sách method GHI của các luồng (bọc audit)."""
    out: set[str] = set()
    for mod, name in (("cfharness.mcp_server.rpc", "MUTATING"), ("cfharness.mcp_server.surface_rpc", "MUTATING_SURFACE"),
                      ("cfharness.learning.rpc", "MUTATING_M4A"), ("cfharness.learning_ops.rpc", "MUTATING_B"),
                      ("cfharness.curation.rpc", "MUTATING_CURATION"), ("cfharness.chat.rpc", "MUTATING_TELEGRAM"), ("cfharness.chat.slack.rpc", "MUTATING_SLACK"),
                      ("cfharness.manager.rpc", "MUTATING_MANAGER"),
                      ("cfharness.questions.rpc", "MUTATING_QUESTIONS"), ("cfharness.systems.rpc", "MUTATING_SYSTEMS"),
                      ("cfharness.schedules.rpc", "MUTATING_SCHEDULES"), ("cfharness.updater", "MUTATING_UPDATE"),
                      ("cfharness.web_events", "MUTATING_WEB"),
                      ("cfharness.backup", "MUTATING_BACKUP"), ("cfharness.logs_rpc", "MUTATING_LOGS"), ("cfharness.support_bundle", "MUTATING_SUPPORT"), ("cfharness.hub_transfer", "MUTATING_TRANSFER"),
                      ("cfharness.hub_freeze", "MUTATING_FREEZE"), ("cfharness.hub_transfer_web", "MUTATING_TRANSFER_WEB"),
                      ("cfharness.admin_rpc", "MUTATING_ADMIN"), ("cfharness.admin_directory", "MUTATING_DIRECTORY"),
                      ("cfharness.fileview", "MUTATING_FILES"), ("cfharness.filehub.rpc", "MUTATING_FILEHUB"), ("cfharness.accounts.rpc", "MUTATING_ACCOUNTS"),
                      ("cfharness.team_inbox", "MUTATING_INBOX"), ("cfharness.housekeeping", "MUTATING_WORKTREE"),
                      ("cfharness.provider_rpc", "MUTATING_PROVIDER"), ("cfharness.privacy_rpc", "MUTATING_PRIVACY"),
                      ("cfharness.studio.rpc", "MUTATING_STUDIO")):
        try:
            import importlib

            out |= set(getattr(importlib.import_module(mod), name))
        except (ImportError, AttributeError):  # pragma: no cover
            continue
    return frozenset(out)


def require_human(what: str, *, allow_manager: bool = False) -> None:
    """Cổng ở TẦNG SERVICE (V2-N1): gọi trong ngữ cảnh RPC của người gọi không phải người → Blocked + audit `auth.denied`
    (layer=service). Ngoài ngữ cảnh RPC (vòng nền của daemon, vd retention) thì cho qua. `allow_manager`: điều phối viên được
    (chỉ cho thao tác nằm trong MANAGER_ALLOWED — daemon đã kiểm trường cấm ở `manager.check_rpc`)."""
    c = CURRENT_CALLER.get()
    if c is None or c.human or (allow_manager and c.manager):
        return
    from .approvals import audit_record
    from .errors import Blocked

    who = f"manager:{c.manager}" if c.manager else "agent" if c.is_agent else "thiếu token"
    try:
        audit_record("auth.denied", c.agent_id, c.run_id, {"what": what, "layer": "service", **c.to_dict(),
                                                           "actor": f"manager:{c.manager}" if c.manager else "agent", "channel": c.via})
    except Exception:  # pragma: no cover — audit lỗi không được mở cổng
        pass
    raise Blocked(f"{what}: chỉ người được làm (người gọi: {who})", data={"caller": c.to_dict()})


# ============================================================================ token
# L3 (plan-logging.md A2): mỗi LOẠI client người có token riêng để daemon CHỨNG THỰC kênh thay vì tin `_audit.channel`:
# `human` = CLI/TUI (`<socket>.auth`), `web` = tiến trình `cfharness web` (`<socket>.web.auth`), `mcp` = `cfharness mcp serve`
# (`<socket>.mcp.auth`). Cả ba sinh lại cùng lúc khi daemon khởi tạo, 0600, cùng lớp bảo vệ (sandbox denyRead/denyWrite, classifier,
# fileview). Client web/mcp không đọc được token riêng (daemon cũ) → dùng token người (tương thích: ghi `os:<user>` + kênh khai).
TOKEN_KINDS = ("human", "web", "mcp")


def token_path(sock_path: str | os.PathLike[str], kind: str = "human") -> Path:
    p = Path(sock_path)
    if kind == "human":
        return p.with_name(p.name + ".auth")
    if kind not in TOKEN_KINDS:
        raise ValueError(f"loại token lạ: {kind!r}")
    return p.with_name(f"{p.name}.{kind}.auth")


def all_token_paths(sock_path: str | os.PathLike[str]) -> list[Path]:
    """Mọi file token của socket (người + web + mcp) — sandbox/classifier/fileview chặn đọc/ghi như nhau."""
    return [token_path(sock_path, k) for k in TOKEN_KINDS]


def issue_tokens(sock_path: str | os.PathLike[str]) -> dict[str, str]:
    """Sinh token mới cho mọi loại client (`TOKEN_KINDS`). Trả {loại: token}."""
    return {k: issue_token(sock_path, k) for k in TOKEN_KINDS}


def issue_token(sock_path: str | os.PathLike[str], kind: str = "human") -> str:
    """Sinh token mới (mỗi lần daemon khởi tạo), ghi 0600 không theo symlink. Trả token.

    Daemon KHÔNG gọi khi socket đang có daemon sống (`daemon._live_daemon`) — ghi đè sẽ làm token trong file lệch daemon đang chạy."""
    path = token_path(sock_path, kind)
    path.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(32)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(tok)
    os.replace(tmp, path)
    return tok


_TOKEN_CACHE: dict[str, tuple[tuple[int, int, int], str | None]] = {}


def load_token(sock_path: str | os.PathLike[str] | None, kind: str = "human") -> str | None:
    """Token của client (file 0600, của chính user, không symlink). Mỗi lần vẫn `lstat`; nội dung nhớ theo (mtime_ns, size, ino) —
    xoay token = ghi lại file → đổi dấu → đọc lại. Đọc file trên Windows ~0,3 ms (quét AV) ở MỌI RPC (plan-api-caching PR7)."""
    import stat as _stat

    if not sock_path:
        return None
    try:
        p = token_path(sock_path, kind)
        st = os.lstat(p)
        if not _stat.S_ISREG(st.st_mode) or not owned_by_me(st):  # lstat: symlink KHÔNG phải S_ISREG
            return None
        key, stamp = str(p), (st.st_mtime_ns, st.st_size, st.st_ino)
        hit = _TOKEN_CACHE.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
        tok = p.read_text(encoding="utf-8").strip() or None
        if len(_TOKEN_CACHE) > 64:
            _TOKEN_CACHE.clear()
        _TOKEN_CACHE[key] = (stamp, tok)
        return tok
    except OSError:
        return None


def token_ok(given: Any, expected: str | None) -> bool:
    return bool(expected) and isinstance(given, str) and hmac.compare_digest(given.encode(), expected.encode())  # type: ignore[union-attr]


# ============================================================================ tiến trình
def peer_pid(sock: Any) -> int | None:
    """pid của tiến trình đầu kia Unix socket (do kernel báo, không giả được từ payload)."""
    try:
        if sys.platform == "darwin":
            pid = sock.getsockopt(0, 0x002)  # SOL_LOCAL, LOCAL_PEERPID
            return int(pid) if pid else None
        if hasattr(socket, "SO_PEERCRED"):
            pid, _uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
            return int(pid) if pid else None
    except (OSError, AttributeError, struct.error):
        return None
    return None


_libc: Any = None


def _darwin_libc() -> Any:
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib", use_errno=True)
    return _libc


@dataclass
class ProcInfo:
    pid: int
    ppid: int
    start: float | None = None


def proc_info(pid: int) -> ProcInfo | None:
    if pid <= 0:
        return None
    if IS_WINDOWS:
        ppid = win_parent_pids().get(pid)
        return None if ppid is None else ProcInfo(pid=pid, ppid=ppid, start=win_start_time(pid))
    if sys.platform == "darwin":
        try:
            buf = ctypes.create_string_buffer(136)
            n = _darwin_libc().proc_pidinfo(ctypes.c_int(pid), ctypes.c_int(3), ctypes.c_uint64(0), buf, ctypes.c_int(136))  # PROC_PIDTBSDINFO
            if n < 136:
                return None
            f = struct.unpack_from("<12I16s32s5IiQQ", buf.raw)
            return ProcInfo(pid=f[3], ppid=f[4], start=float(f[20]) + f[21] / 1e6)
        except (OSError, AttributeError, struct.error):
            return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        rest = raw[raw.rindex(")") + 2 :].split()
        ppid = int(rest[1])
        try:
            ticks = os.sysconf("SC_CLK_TCK")
            boot = next(float(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime"))
            start = boot + int(rest[19]) / ticks
        except (OSError, ValueError, StopIteration):
            start = None
        return ProcInfo(pid=pid, ppid=ppid, start=start)
    except (OSError, ValueError, IndexError):
        return None


def ancestors(pid: int, limit: int = 128) -> list[int]:
    out: list[int] = []
    cur = pid
    seen: set[int] = set()
    # Windows: một snapshot cho cả chuỗi; ppid có thể trỏ tới pid đã chết rồi bị tái dùng → dừng khi cha "trẻ" hơn con
    parents = win_parent_pids() if IS_WINDOWS else None
    while cur > 1 and cur not in seen and len(out) < limit:
        seen.add(cur)
        out.append(cur)
        if parents is not None:
            nxt = parents.get(cur)
            if nxt is None:
                break
            child_start, parent_start = win_start_time(cur), win_start_time(nxt)
            if child_start is not None and parent_start is not None and parent_start > child_start:
                break
            cur = nxt
            continue
        info = proc_info(cur)
        if info is None:
            break
        cur = info.ppid
    return out


# ---------------------------------------------------------------------------- cache chuỗi tổ tiên (perf)
# `ancestors()` trên Windows = một snapshot Toolhelp32 + GetProcessTimes từng cấp (20–35 ms) — web gọi RPC HUMAN_ONLY (vd
# `manager.conversation_read`) mỗi lần chuyển trang. Cache ngắn hạn, khoá (pid, thời điểm khởi động) — VÌ SAO AN TOÀN:
# - Khoá gồm thời điểm khởi động đọc LẠI ở mỗi lần tra (không tin pid trần): pid bị tái dùng bởi tiến trình khác → thời điểm khởi động
#   khác → trượt cache. Không đọc được thời điểm khởi động (tiến trình đã thoát/không mở được) → không cache, tính lại.
# - Chỉ cache CHUỖI pid tổ tiên (sự thật bất biến của tiến trình đó: cha được ghi lúc tạo); mọi quyết định khác của `resolve`
#   (pid run đang sống, Job Object, session, env CFHARNESS_RUN_ID, token) vẫn tính MỚI mỗi lời gọi. Chuỗi cũ chỉ có thể THỪA pid
#   (cha đã chết, pid bị tái dùng) — thừa thì chỉ có thể nhận nhầm thành agent (chặt hơn), không bao giờ biến agent thành người.
# - TTL ngắn (ANCESTOR_TTL_S), số khoá bị chặn (ANCESTOR_MAX), chỉ RAM của daemon.
ANCESTOR_TTL_S = 5.0
ANCESTOR_MAX = 256
_ANCESTOR_CACHE: dict[tuple[int, float], tuple[float, tuple[int, ...]]] = {}


def proc_start_time(pid: int) -> float | None:
    if IS_WINDOWS:
        return win_start_time(pid)
    info = proc_info(pid)
    return info.start if info is not None else None


def cached_ancestors(pid: int, *, now: float | None = None, start_of: Any = None, compute: Any = None) -> list[int]:
    """`ancestors(pid)` có cache theo (pid, thời điểm khởi động) — xem chú thích trên. `start_of`/`compute`: tiêm cho test."""
    start_of = start_of or proc_start_time
    compute = compute or ancestors
    start = start_of(pid)
    if start is None:
        return list(compute(pid))
    key = (pid, start)
    now = time.monotonic() if now is None else now
    hit = _ANCESTOR_CACHE.get(key)
    if hit is not None and now - hit[0] < ANCESTOR_TTL_S:
        return list(hit[1])
    chain = list(compute(pid))
    if start_of(pid) != start:  # tiến trình đổi trong lúc tính (thoát + pid tái dùng) → không lưu
        return chain
    if len(_ANCESTOR_CACHE) >= ANCESTOR_MAX:
        for k in [k for k, v in _ANCESTOR_CACHE.items() if now - v[0] >= ANCESTOR_TTL_S]:
            del _ANCESTOR_CACHE[k]
        if len(_ANCESTOR_CACHE) >= ANCESTOR_MAX:
            _ANCESTOR_CACHE.clear()
    _ANCESTOR_CACHE[key] = (now, tuple(chain))
    return chain


def proc_environ(pid: int) -> dict[str, str] | None:
    """Biến môi trường của tiến trình cùng user (macOS: sysctl KERN_PROCARGS2; Linux: /proc/<pid>/environ).
    Windows: đọc khối env qua PEB (`oscompat.win_environ`, tiến trình 64-bit cùng user)."""
    if IS_WINDOWS:
        return win_environ(pid)
    try:
        if sys.platform == "darwin":
            libc = _darwin_libc()
            argmax = ctypes.c_int(0)
            sz = ctypes.c_size_t(ctypes.sizeof(argmax))
            mib_max = (ctypes.c_int * 2)(1, 8)  # CTL_KERN, KERN_ARGMAX
            if libc.sysctl(mib_max, 2, ctypes.byref(argmax), ctypes.byref(sz), None, 0) != 0 or argmax.value <= 0:
                return None
            size = ctypes.c_size_t(argmax.value)
            mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
            buf = ctypes.create_string_buffer(argmax.value)
            if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
                return None
            raw = buf.raw[: size.value]
            argc = struct.unpack_from("<i", raw)[0]
            parts = raw[4:].split(b"\0")
            i = 1  # bỏ exec path
            while i < len(parts) and parts[i] == b"":
                i += 1
            i += argc
            env_parts = parts[i:]
        else:
            env_parts = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        env: dict[str, str] = {}
        for item in env_parts:
            if b"=" in item:
                k, _, v = item.partition(b"=")
                env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
        return env
    except (OSError, ValueError, struct.error, AttributeError):
        return None


# ============================================================================ người gọi
@dataclass
class Caller:
    via: str = "internal"  # internal | socket
    pid: int | None = None
    token_ok: bool = False
    run_id: str | None = None
    agent_id: str | None = None
    evidence: list[str] = field(default_factory=list)
    # M7: id agent manager khi lời gọi do ManagerService thực hiện THAY run manager (chỉ dựng trong daemon, `manager_caller`)
    manager: str | None = None
    # L3: loại token đã khớp (human | web | mcp — `TOKEN_KINDS`) — daemon chứng thực kênh theo đây, không theo `_audit.channel`
    cred: str | None = None
    # L3: id người gửi/bấm của kênh chat (Telegram from.id, Slack user id) — `principal` = telegram:<user> / slack:<user>
    user: str | None = None

    @property
    def internal(self) -> bool:
        return self.via == "internal"

    @property
    def is_agent(self) -> bool:
        return bool(self.evidence)

    @property
    def human(self) -> bool:
        return self.internal or (self.token_ok and not self.is_agent)

    def to_dict(self) -> dict[str, Any]:
        out = {"via": self.via, "pid": self.pid, "token_ok": self.token_ok, "run_id": self.run_id, "agent_id": self.agent_id,
               "evidence": self.evidence[:5], "human": self.human}
        if self.manager:
            out["manager"] = self.manager
        if self.cred and self.cred != "human":
            out["cred"] = self.cred
        return out


def manager_caller(agent_id: str, run_id: str | None) -> Caller:
    """Người gọi = điều phối viên `agent_id` (qua tool hub-self của run `run_id`). KHÔNG phải người (`human=False`): cổng
    `require_human` ở tầng service (purge, sandbox…) vẫn chặn; daemon chỉ cho method trong `MANAGER_ALLOWED` sau khi kiểm trường cấm."""
    return Caller(via=f"manager:{agent_id}", token_ok=False, run_id=run_id, agent_id=agent_id, evidence=["manager"], manager=agent_id)


def telegram_caller(hub: "Hub", chat_id: Any, user_id: Any = None) -> Caller:
    """Người gọi qua bot Telegram (chat/bot.py, chạy TRONG daemon — không qua socket nên không có pid ngang hàng).

    Là NGƯỜI chỉ khi bot đang bật, `chat_id` nằm trong allowlist `notify.telegram.allowed_chat_ids` VÀ người gửi/bấm
    (`from.id` = `user_id`) được phép (WT-4):
    - chat riêng (chat_id dương): `user_id` == chat_id hoặc ∈ `allowed_user_ids`;
    - nhóm (chat_id âm): chỉ khi `allow_groups` bật rõ ràng VÀ `user_id` ∈ `allowed_user_ids` (thành viên khác của nhóm không phải người).
    Allowlist chỉ người sửa được (`telegram.allow` ∈ HUMAN_ONLY; config.yaml nhánh `notify` được kiểm toàn vẹn). Kênh audit: `telegram:<chat_id>`.
    """
    try:
        cfg = hub.config.get("notify.telegram") or {}
    except Exception:  # fail-closed: config hỏng → allowlist rỗng (không ai là người)  # pragma: no cover
        cfg = {}
    cid = str(chat_id)
    uid = str(user_id) if user_id is not None else None
    allowed = {str(x) for x in (cfg.get("allowed_chat_ids") or [])}
    users = {str(x) for x in (cfg.get("allowed_user_ids") or [])}
    ok = bool(cfg.get("enabled", True)) and cid in allowed and uid is not None
    if ok:
        if cid.startswith("-"):
            ok = bool(cfg.get("allow_groups")) and uid in users
        else:
            ok = uid == cid or uid in users
    return Caller(via=f"telegram:{chat_id}", token_ok=ok, user=uid)


def slack_caller(hub: "Hub", chat_id: Any, user_id: Any = None) -> Caller:
    """Người gọi qua bot Slack 2 chiều (chat/slack/bot.py, chạy TRONG daemon — không qua socket nên không có pid ngang hàng).

    Là NGƯỜI chỉ khi kênh 2 chiều bật (`notify.slack.enabled` + `interactive`), `chat_id` ∈ `notify.slack.allowed_chat_ids` VÀ người
    gửi/bấm (`user_id`, Slack đã xác thực qua kết nối Socket Mode) ∈ `allowed_user_ids`. Chat không phải DM (`D…`) chỉ khi
    `allow_channels` bật (mặc định bật từ v0.2.3) — khi đó MỌI kênh có bot (không cần nằm trong `allowed_chat_ids`); thành viên khác của kênh vẫn
    không phải người. Workspace (`team_id`) được bot kiểm trước khi gọi.
    Allowlist chỉ người sửa được (`slack.allow` ∈ HUMAN_ONLY; nhánh `notify` của config.yaml được kiểm toàn vẹn). Kênh audit: `slack:<chat_id>`.
    """
    try:
        cfg = hub.config.get("notify.slack") or {}
    except Exception:  # fail-closed: config hỏng → allowlist rỗng (không ai là người)  # pragma: no cover
        cfg = {}
    cid = str(chat_id)
    uid = str(user_id) if user_id is not None else None
    allowed = {str(x) for x in (cfg.get("allowed_chat_ids") or [])}
    users = {str(x) for x in (cfg.get("allowed_user_ids") or [])}
    ok = bool(cfg.get("enabled", True)) and bool(cfg.get("interactive")) and uid is not None and uid in users
    if ok and cid.startswith("D"):
        ok = cid in allowed
    elif ok:  # kênh chung: mọi kênh có bot khi `allow_channels` — cổng là NGƯỜI (allowed_user_ids) + workspace ghim, không cần ghép nối kênh
        ok = bool(cfg.get("allow_channels"))
    return Caller(via=f"slack:{chat_id}", token_ok=ok, user=uid)


# ============================================================================ danh tính do daemon chứng thực (L3, plan-logging.md A2)
_REF_RE = re.compile(r"(dev|sess)_[0-9a-f]{8}")
_PORTAL_RE = re.compile(r"[a-z][a-z0-9_-]{0,7}:[A-Za-z0-9_-]{3,40}")  # = studio.handoff REALM_RE ":" ACCOUNT_RE
_SAFE_RE = re.compile(r"[A-Za-z0-9_.@\-]{1,48}")
HUMAN_DECLARED = ("cli", "tui")  # kênh client token người (CLI/TUI) được tự khai — token không phân biệt được, cả hai đều là chủ máy
_OS_USER: str | None = None


def os_user() -> str:
    """Tên user OS của daemon. Socket 0600 (POSIX) / kiểm cùng user (Windows, `transport`) bảo đảm peer cùng uid với daemon."""
    global _OS_USER
    if _OS_USER is None:
        name = ""
        try:
            import pwd

            name = pwd.getpwuid(os.getuid()).pw_name
        except Exception:  # best-effort: Windows / uid không có trong passwd → getpass
            try:
                import getpass

                name = getpass.getuser()
            except Exception:  # best-effort: không xác định được tên → uid
                name = ""
        _OS_USER = name if _SAFE_RE.fullmatch(name or "") else (f"uid{os.getuid()}" if hasattr(os, "getuid") else "unknown")
    return _OS_USER


def clean_client_meta(caller: "Caller", raw: Any) -> dict[str, str]:
    """`params._client` (daemon pop trước handler) → chỉ trường hợp lệ VỚI loại token đã khớp:
    web → `session_ref` (`dev_|sess_` + 8 hex — băm, không bao giờ sid/khoá) + `ip` (web chỉ gửi khi qua public_origin);
    mcp → `transport` (stdio|http) + `level` (read|control|none). Token khác / sai định dạng → bỏ (không bao giờ ném lỗi)."""
    out: dict[str, str] = {}
    if not isinstance(raw, dict) or caller.via != "socket" or not caller.token_ok or caller.is_agent:
        return out
    if caller.cred == "web":
        ref = raw.get("session_ref")
        if isinstance(ref, str) and _REF_RE.fullmatch(ref):
            out["session_ref"] = ref
        ip = raw.get("ip")
        if isinstance(ip, str) and 0 < len(ip) <= 64:
            try:
                import ipaddress

                out["ip"] = str(ipaddress.ip_address(ip.strip().strip("[]")))
            except ValueError:
                pass
        # plan-studio-portal S2: phiên tạo bằng token handoff của cổng → `<realm>:<account_id>` + vai trò (web chỉ gửi ở login_mode=portal)
        ref = raw.get("portal")
        if isinstance(ref, str) and _PORTAL_RE.fullmatch(ref):
            out["portal"] = ref
            if raw.get("portal_role") in ("owner", "admin", "member", "viewer"):
                out["portal_role"] = str(raw["portal_role"])
            seq = raw.get("portal_seq")
            if isinstance(seq, str) and seq.isdigit() and len(seq) <= 16:
                out["portal_seq"] = seq
    elif caller.cred == "mcp":
        if raw.get("transport") in ("stdio", "http"):
            out["transport"] = str(raw["transport"])
        if raw.get("level") in ("read", "control", "none"):
            out["level"] = str(raw["level"])
    return out


def principal_of(caller: "Caller", client: dict[str, str] | None = None, *, internal_channel: str | None = None) -> str:
    """Nhãn danh tính ổn định do daemon xác định (không tin client tự khai):
    `os:<user>` (token người CLI/TUI), `web:dev_<8>`/`web:sess_<8>` (token web), `portal:<realm>:<account_id>` (token web, phiên qua cổng), `mcp:stdio`/`mcp:http:<level>` (token MCP),
    `telegram:<from_id>`, `slack:<user_id>`, `manager:<agent>`, `agent:<id>`, `hub:<service>` (nội bộ), `anon:socket` (thiếu token)."""
    client = client or {}
    if caller.manager:
        return f"manager:{caller.manager}"
    if caller.is_agent:
        return f"agent:{caller.agent_id or 'unknown'}"
    for pre in ("telegram:", "slack:"):
        if caller.via.startswith(pre):
            u = caller.user if caller.user and _SAFE_RE.fullmatch(caller.user) else None
            return f"{pre}{u}" if u else f"{pre}chat_{caller.via[len(pre):][:32]}"
    if caller.internal:
        ch = internal_channel if internal_channel and _SAFE_RE.fullmatch(internal_channel) else "internal"
        return f"hub:{ch}"
    if not caller.token_ok:
        return "anon:socket"
    if caller.cred == "web":
        if client.get("portal"):
            return f"portal:{client['portal']}"
        return f"web:{client['session_ref']}" if client.get("session_ref") else "web:anon"
    if caller.cred == "mcp":
        if client.get("transport") == "http":
            return f"mcp:http:{client.get('level') or 'unknown'}"
        return "mcp:stdio" if client.get("transport") == "stdio" else "mcp:unknown"
    return f"os:{os_user()}"


def attested_channel(caller: "Caller", declared: Any) -> str | None:
    """Kênh daemon ghi cho lời gọi của NGƯỜI qua socket theo loại token (None = giữ nguyên — nội bộ/call_as/agent đã ép).
    web → `web`; mcp → kênh khai nếu là `mcp:<tên client>`, không thì `mcp`; token người → `cli`/`tui` như khai, kênh khác (vd
    client cũ khai `web`) → `cli` (kênh khai vẫn lưu ở `declared_channel`)."""
    if caller.via != "socket" or not caller.human:
        return None
    if caller.cred == "web":
        return "web"
    if caller.cred == "mcp":
        return declared if isinstance(declared, str) and declared.startswith("mcp:") and len(declared) <= 64 else "mcp"
    return declared if declared in HUMAN_DECLARED else "cli"


CURRENT_CALLER: contextvars.ContextVar[Caller | None] = contextvars.ContextVar("cfharness_caller", default=None)


def current_caller() -> Caller | None:
    return CURRENT_CALLER.get()


class CallerResolver:
    """Xác định người gọi từ pid ngang hàng. Dùng trạng thái run của hub (pid + session) — xem docstring module."""

    RECENT_S = 24 * 3600

    def __init__(self, hub: "Hub") -> None:
        self.hub = hub

    def _run_pids(self) -> dict[int, tuple[str, str]]:
        out: dict[int, tuple[str, str]] = {}
        for ar in list(getattr(self.hub.runs, "active", {}).values()):
            h = getattr(ar, "handle", None)
            if h is not None and getattr(h, "pid", None):
                out[int(h.pid)] = (ar.run_id, ar.agent_id)
        return out

    def _recent_runs(self) -> dict[int, tuple[str, str, float | None]]:
        """pid (= session id, vì spawn start_new_session) của run trong 24 h qua — bắt hậu duệ mồ côi sau khi run kết thúc."""
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - self.RECENT_S))
        out: dict[int, tuple[str, str, float | None]] = {}
        try:
            rows = self.hub.store.conn.execute(
                "SELECT id, agent_id, pid, pid_start_time FROM runs WHERE pid IS NOT NULL AND started_at >= ?", (since,)
            ).fetchall()
        except Exception:  # best-effort: không đọc được run → không nhận diện pid là run; lớp chặn chính là token người (agent không đọc được file token)  # pragma: no cover
            return out
        for r in rows:
            try:
                out[int(r[2])] = (r[0], r[1], float(r[3]) if r[3] is not None else None)
            except (TypeError, ValueError):
                continue
        return out

    def _recent_run(self, pid: int) -> tuple[str, str, float | None] | None:
        """Run trong 24 h qua có pid (= session id) = `pid` — như `_recent_runs().get(pid)` nhưng tra MỘT pid (index `runs_started_pid`,
        lấy run mới nhất) thay vì nạp mọi run 24 h ở mỗi RPC qua socket (chạy trên event loop trong `_caller_for`)."""
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - self.RECENT_S))
        try:
            r = self.hub.store.conn.execute(
                "SELECT id, agent_id, pid, pid_start_time FROM runs WHERE pid IS NOT NULL AND started_at >= ? AND pid=? ORDER BY started_at DESC LIMIT 1",
                (since, int(pid))).fetchone()
        except Exception:  # best-effort: như `_recent_runs` — không đọc được run → không nhận diện pid là run (lớp chặn chính là token người)
            return None
        if r is None:
            return None
        try:
            return (r[0], r[1], float(r[3]) if r[3] is not None else None)
        except (TypeError, ValueError):
            return None

    def resolve(self, pid: int | None, token: Any, expected_token: str | None, *, cred: str | None = None) -> Caller:
        """`cred` (L3): loại token daemon đã khớp trước (human|web|mcp) — có thì token đã đúng."""
        c = Caller(via="socket", pid=pid, token_ok=cred is not None or token_ok(token, expected_token), cred=cred)
        if pid is None:
            if sys.platform in ("darwin", "linux", "win32"):  # nền tảng hỗ trợ mà không lấy được pid → không tin là người
                c.evidence.append("peer_pid_unknown")
            return c
        if pid == os.getpid():
            return c  # client trong chính tiến trình daemon (test in-process) — không phải hậu duệ run
        live = self._run_pids()
        chain = cached_ancestors(pid)  # chỉ chuỗi tổ tiên được cache (pid + thời điểm khởi động); phần dưới luôn tính mới
        for p in chain:
            if p in live:
                c.run_id, c.agent_id = live[p]
                c.evidence.append(f"descendant_of_run_pid:{p}")
                break
        if IS_WINDOWS:
            # Windows không có session: run nằm trong Job Object riêng (oscompat.JOBS) — hậu duệ không thoát được
            job_run = JOBS.run_of(pid)
            if job_run:
                c.run_id = c.run_id or job_run
                c.agent_id = c.agent_id or next((a for r, a in live.values() if r == job_run), None)
                c.evidence.append(f"in_run_job:{job_run}")
        try:
            sid = os.getsid(pid) if hasattr(os, "getsid") else None
        except OSError:
            sid = None
        if sid and sid not in chain:
            if sid in live:
                c.run_id, c.agent_id = c.run_id or live[sid][0], c.agent_id or live[sid][1]
                c.evidence.append(f"session_of_run:{sid}")
            else:
                recent = self._recent_run(sid)
                if recent is not None:
                    leader = proc_info(sid)
                    # leader còn sống nhưng khởi động khác lúc run → pid đã bị tái dùng (vd shell của người) → bỏ qua
                    if leader is None or recent[2] is None or leader.start is None or abs(leader.start - recent[2]) <= 5:
                        c.run_id, c.agent_id = c.run_id or recent[0], c.agent_id or recent[1]
                        c.evidence.append(f"session_of_recent_run:{sid}")
        env = proc_environ(pid)
        rid = next((env[n] for n in (ENV_RUN_ID, _names.LEGACY_ENV_RUN_ID) if env and env.get(n)), None)  # cả tên cũ
        if rid:
            c.run_id = c.run_id or rid
            c.evidence.append("env_run_id")
        if c.run_id and not c.agent_id:
            try:
                row = self.hub.store.get_run(c.run_id)
                c.agent_id = row["agent_id"] if row else None
            except Exception:  # best-effort: không đọc được run → agent_id để trống  # pragma: no cover
                pass
        return c
