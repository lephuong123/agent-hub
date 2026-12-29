"""Envelope event của hub (BRD §9.1) và danh mục loại event (BRD §9.2).

Cải tiến so với demo:
- `seq` đơn điệu TOÀN HUB trong một `epoch` (một writer); `epoch` đổi mỗi lần daemon khởi động.
- Thêm `level` (summary/detail/debug), `source`, `team_id`, `task_id`, `subagent_id`.
- Loại event theo BRD (`run.started`, `run.completed`…), không còn `turn.complete` của demo.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

SCHEMA_VERSION = 1

Level = Literal["summary", "detail", "debug"]
Source = Literal["cli", "hub", "tui", "mcp", "hook"]

# Loại event → level mặc định. Loại không có trong bảng vẫn được chấp nhận (mở rộng), level "summary".
EVENT_LEVELS: dict[str, str] = {
    # Agent
    "agent.created": "summary",
    "agent.updated": "summary",
    "agent.archived": "summary",
    "agent.deleted": "summary",
    "agent.restored": "summary",
    "agent.status": "summary",
    # Run
    "run.queued": "summary",
    "run.started": "summary",
    "run.completed": "summary",
    "run.failed": "summary",
    "run.cancelled": "summary",
    "run.interrupted": "summary",
    "isolation.violation": "summary",
    "permission.denied": "summary",
    "task.background": "detail",
    "control.response": "debug",
    # CLI 2.1.303+: `control_request` CLI gửi trên stdout (vd can_use_tool SandboxNetworkAccess) — hub trả control_response qua stdin
    "control.request": "debug",
    # quyết định của hub cho yêu cầu mạng của Bash trong sandbox (host ngoài allowlist): host, decision allow|deny, decided_by,
    # reason, approval_id, request_id (guard/service.GuardService.sandbox_network)
    "sandbox.network_request": "summary",
    # Turn & message
    "turn.start": "detail",
    "status.update": "detail",
    "message.delta": "detail",
    "reasoning.delta": "detail",
    "reasoning.progress": "detail",
    # khối `thinking`/`redacted_thinking` trọn vẹn của assistant (P0-9): text (đã che, cắt theo `runtime.claude.thinking_max_chars`),
    # truncated, redacted (true = CLI chỉ gửi bản mã hoá → không có nội dung), message_id. Ghi DB để phát lại sau khi tải lại trang.
    "reasoning.complete": "detail",
    "message.complete": "summary",
    # Tool
    "tool.generating": "detail",
    "tool.start": "summary",
    "tool.complete": "summary",
    "tool.progress": "debug",  # CLI 2.1.311+: `tool_progress` heartbeat 30 s của tool chạy lâu (tool_id, name, elapsed_s) — không ghi DB
    "cli.keep_alive": "debug",  # CLI 2.1.358: `keep_alive` ~30 s/lần khi CLI chờ task nền sau `result` — không ghi DB
    # Usage
    "usage.tick": "summary",
    "ratelimit.update": "summary",
    "budget.warning": "summary",
    "budget.exceeded": "summary",
    # Subagent
    "subagent.spawn": "summary",
    # Hub
    "hub.estop": "summary",
    # quản trị máy (admin_control.py): cờ ESTOP admin bật/gỡ — {on, scope all|user, reason_code (enum), since}; user không gỡ được
    "hub.admin_estop": "summary",
    "team.inbox_new": "summary",
    # quản trị máy (admin_watch.py, chỉ hub của admin): cảnh báo theo user/hub — {user, hub_id, code (enum ALERT_CODES), state on|resolved}
    "admin.alert": "summary",
    "hub.started": "summary",
    "hub.stopping": "summary",
    "hub.config_changed": "summary",
    # chuyển nhà (hub_freeze.py, `hub export --for move`): hub nguồn đóng băng {at, export_id, profile} / người gỡ {export_id, frozen_at}
    "hub.frozen": "summary",
    "hub.unfrozen": "summary",
    "cli.version_warning": "summary",
    "auth.blocked": "summary",
    "auth.cleared": "summary",  # cờ chặn đăng nhập được gỡ (người: doctor/auth.reset; tự động: kiểm lại thấy đã đăng nhập)
    "account.claudeai_login": "summary",  # đăng nhập/đăng xuất phiên claude.ai (connector) của user OS chạy hub — chỉ {logged_in}
    "connector.unavailable": "summary",  # connector claude.ai người cho phép mà run không nạp / chưa kết nối (claude_adapter)
    "mcp.unavailable": "summary",  # (≤ v0.2.32) MCP gán cho agent mà run không nạp — không còn phát (PR7), giữ cho event cũ trong DB
    "connector.auth_fallback": "summary",  # run có connector nhưng user OS chưa `claude /login` → vẫn dùng token setup-token (runs)
    "auth.transient": "summary",  # run báo "Not logged in" nhưng kiểm lại `claude auth status` vẫn đăng nhập → KHÔNG chặn
    "hook.event": "debug",
    "hook.timeout": "summary",  # hardening H-11: hook quan sát quá 2 s → fail-OPEN, ghi lại (FR-RT-17)
    "hook.observed": "debug",  # hardening H-11: hook quan sát PostToolUse/UserPromptSubmit/Stop (chỉ metadata)
    "cli.unknown_rate_alert": "summary",  # hardening H-10: raw.unknown > ngưỡng trong 1 giờ → cảnh báo đỏ + gợi ý ESTOP
    "raw.unknown": "debug",
    "raw.invalid": "debug",
    "runtime.stderr": "debug",
    "error": "summary",
    # M1 luồng A — tích hợp
    "tool.write": "summary",  # (≤ v0.2.32) tool MCP không readOnlyHint — không còn phát (PR7), giữ cho event cũ trong DB
    "mcp.changed": "summary",  # (≤ v0.2.32) registry MCP — không còn phát (PR7), giữ cho event cũ trong DB
    "mcp.hub_unavailable": "summary",  # MCP tầng hub bị bỏ khỏi run vì thiếu secret hoặc OAuth chưa sẵn sàng — chỉ {server, reason, missing: [tên secret]}
    "learning.signal": "summary",  # hub_feedback ghi Signal (FR-LN-01)
    # M1 luồng B — an toàn & vòng đời
    "approval.open": "summary",
    "approval.resolved": "summary",
    "approval.waiting_human": "summary",
    "approval.reminder": "summary",
    # hồ sơ phê duyệt (docs/dev-notes/approval-profiles.md) — tên CỐ ĐỊNH (hợp đồng với web/chat): approval giao điều phối viên
    # (request_id, routed_to="manager", manager, tool, preview, destructive_class, matched_rule, timeout_s) / chuyển lên người
    # (request_id, routed_to="human", by, note, reason) — sau escalated người nhận thông báo như approval.open
    "approval.delegated": "summary",
    "approval.escalated": "summary",
    "guard.decision": "debug",
    "guard.blocked": "summary",
    "guard.tamper_detected": "summary",
    "audit.alert": "summary",  # L5 (audit_watch.py): cảnh báo theo mẫu audit {rule, principal, count, window_s, state on|resolved, subject?} — chỉ metadata
    "audit.tamper_detected": "summary",  # L4: chuỗi băm audit_log gãy / bản neo không khớp (payload chỉ id + mã lý do) — mức cao nhất của bảng
    "audit.anchored": "detail",  # L4: bản neo (last_id, row_hash) — CHỈ phát khi audit.anchor_notify bật
    "backup.created": "summary",  # bản sao lưu HUB_HOME mới (backup.py): {id, kind, size, pruned}
    "backup.failed": "summary",  # sao lưu tự động lỗi: {kind, error}  # hardening SEC: policy/config/hub.db bị ghi NGOÀI RPC (guard/integrity.py) → khôi phục + Slack
    "auth.denied": "summary",  # hardening SEC: method chỉ-người bị gọi từ tiến trình run/thiếu token (auth.py)
    # web: vào/ra + thiết bị tin cậy (web_events.py, RPC `web.notify` HUMAN_ONLY) — chỉ metadata (cách đăng nhập, nhãn trình duyệt, IP)
    "web.login": "summary",
    "web.logout": "summary",
    "web.login_locked": "summary",
    "web.device_trusted": "summary",
    "web.device_reuse_detected": "summary",
    "web.device_revoked": "summary",
    "web.devices_revoked_all": "summary",
    "guard.env_tamper": "summary",  # hardening SEC R2-1: .pth/sitecustomize trong venv của hub bị thêm/sửa (chạy ngoài sandbox)
    "guard.trust": "summary",  # người bật/tắt trust full cho agent (guard/service.trust_set)
    "guard.rule_grant": "summary",  # người luôn cho phép / gỡ cho phép agent theo luật (guard/service.rule_grant_set|rm)
    "guard.sandbox_override": "summary",  # hardening SEC: người đặt/gỡ ngoại lệ sandbox theo agent (vd loopback)
    "guard.sandbox_disabled": "summary",  # hardening SEC/WT-3: sandbox OS tắt bằng cấu hình (nhiều bất biến dựa vào sandbox)
    "policy.changed": "summary",
    "run.waiting_human": "summary",  # tiến trình đã dừng, chờ người duyệt (slot nhả, khoá giữ)
    "run.resumed": "summary",  # run được tiếp tục ở run mới (--resume)
    "run.resume_deferred": "summary",  # lượt chạy tiếp sau duyệt chờ ngân sách ngày (không fail): {reason: budget, scope, owner}
    "run.auto_resume": "summary",  # tự resume lỗi tạm thời: {status: scheduled|started|skipped|exhausted, cause, attempt} (auto_resume.py)
    "run.repeated_failure": "summary",
    "recovery.reconciled": "summary",
    "notify.sent": "debug",
    "notify.failed": "summary",
    "agent.purged": "summary",
    # M2 — htop / steer / takeover
    "user.message": "summary",  # steer: tin người gửi vào run đang chạy (FR-RT-06), payload {text, by, channel}
    "steer.ack": "summary",  # CLI phát lại tin steer (`isReplay`) đúng lúc đưa vào ngữ cảnh (spike A-02)
    "run.takeover": "summary",  # người tiếp quản session bằng `claude --resume` tương tác (FR-UI-10)
    # M3 — team & điều phối
    "team.created": "summary",
    "team.updated": "summary",
    "team.member": "summary",
    "team.archived": "summary",
    "team.restored": "summary",
    "team.estop": "summary",
    "task.created": "summary",
    "task.status": "summary",
    "task.comment": "summary",
    "task.linked": "summary",
    "task.signal": "summary",  # agent gọi hub-self task_complete/task_block/task_request_review
    "task.decomposed": "summary",
    "task.reassigned": "summary",  # đổi người làm task chưa chạy (giữ trong task gốc) — tasks.reassign
    "task.circuit_open": "summary",
    "task.requeue_exhausted": "summary",  # cost-guardrails: quá trần requeue run interrupted → task blocked
    # plan-reply-ux D3 (dispatch/stuck.py): task mở/blocked không đổi > tasks.stale_after_h, không run sống → điều phối viên quyết
    # (payload {task_id, status, idle_h, updated_at, stale_after_h, blocked}) — hub không bao giờ tự huỷ
    "task.stale": "summary",
    # workspace-parallel D: task con tách vào worktree riêng (payload {root_id, branch, path, base, reason}), ghép vào nhánh tích hợp
    # ({root_id, branch, into, commit, how, needs_lockfile_refresh, merge_task_id?}), xung đột → task merge ({root_id, branch, into, files, merge_task_id})
    "task.isolated": "summary",
    "task.integrated": "summary",
    "task.integration_conflict": "summary",
    # PR-B2 (busy_worktree.py): task đứng một mình đã chạy trên worktree riêng vì repo bận → nhánh sẵn sàng merge ({branch, base, path,
    # ahead, merge_task_id}); run ad-hoc/lịch tách worktree vì repo bận ({ok, repo, branch, base, path, origin_cwd} | {ok:false, repo, error})
    "task.branch_ready": "summary",
    "run.isolated": "summary",
    "run.protocol_violation": "summary",
    "run.reverted": "summary",
    "workspace.checkpoint": "debug",
    "workspace.diff": "summary",
    # workspace-parallel A: khoá repo — payload {key, session_id, run_id, reason}
    "workspace.lock_acquired": "debug",
    "workspace.lock_released": "summary",
    "workspace.lock_blocked": "summary",
    # workspace-parallel E (guard.repo_lock: files): lease theo file — payload {key (repo), path, reason, tool, session_id, holder_*}
    "workspace.lease_denied": "summary",
    "workspace.lease_acquired": "debug",
    "workspace.lease_released": "debug",
    "ratelimit.throttle": "summary",
    "ratelimit.gate": "summary",  # cổng dispatcher: open=false (hạn mức rejected tới `until`) / open=true (đã reset)
    "agent.cloned": "summary",
    "agent.imported": "summary",
    # M4-A — lõi học (FR-LN-01..07, 15, 18, 19; FR-OB-04)
    "review.started": "summary",  # review fork bắt đầu: review_id, run_id, trigger, signals
    "review.completed": "summary",  # review xong: outcome, proposals[], cost
    "learning.proposal": "summary",  # proposal mới: proposal_id, target, op, created_by
    "learning.applied": "summary",  # đã tự áp dụng: ledger_entry_id, snapshot_id, diff tóm tắt, lệnh rollback
    "learning.deferred": "summary",  # hoãn: rate_limited | no_eval
    "learning.eval_failed": "summary",  # L3 tụt eval → không áp dụng
    "learning.rolled_back": "summary",  # rollback entry: actor user/eval_gate/regression_monitor/canary
    "learning.ledger_recovery": "summary",  # S8-B: Hub.start đối chiếu ledger_pending sót do crash — outcome completed|discarded|flagged (flagged: warning=true, hint)
    "learning.canary": "summary",  # (M5)
    "learning.promoted": "summary",  # (M5)
    "cache.warning": "summary",  # FR-OB-04: hash system prompt đổi > N lần/ngày
    # M4-B — đánh giá & vận hành học
    "golden.added": "summary",  # người tạo golden task (FR-LN-10, Q-07)
    "golden.updated": "summary",
    "golden.removed": "summary",  # xoá mềm
    "golden.suggested": "summary",  # vòng học/gate CHỈ gợi ý run ứng viên (Q-23) — vào digest + Slack
    "golden.suggestion_opened": "summary",  # hub tự đề xuất golden từ task done không bị sửa/hoàn tác → nút một chạm
    "golden.suggestion_decided": "summary",  # NGƯỜI duyệt/từ chối đề xuất golden (Q-07) — gỡ nút ở mọi chat
    "eval.started": "summary",  # eval gate bắt đầu (check / post_apply / batch / manual)
    "eval.completed": "summary",  # kết quả gate: status, điểm trước/sau, chi phí
    "regression.detected": "summary",  # FR-LN-17: hồi quy → rollback (A phát learning.rolled_back)
    "learning.digest": "summary",  # FR-LN-13: digest đã dựng (Slack qua notify)
    "curator.report": "summary",  # FR-LN-08: curator pha 1
    # M5-B — curation liên agent (FR-LN-12) + pha 2 LLM (FR-LN-09)
    "curation.report": "summary",  # lượt liên agent xong: số cụm, proposal promote
    "curation.promotion": "summary",  # proposal promote lên team đã gửi vào pipeline (team_skill, members, status)
    "curation.members_archived": "summary",  # sau promoted: bản agent được archive (absorbed_into skill team)
    "curation.started": "summary",  # curator pha 2 bắt đầu (snapshot_id)
    "curation.completed": "summary",  # curator pha 2 xong: archived[], rollback_cmd, cost
    "curation.rolled_back": "summary",  # người hoàn tác cả lượt curation
    # M7 MGR-CORE — điều phối viên (manager/): hành động ghi, trả lời hội thoại, nhịp, chỉ định
    "manager.action": "summary",  # mọi thao tác ghi của manager (tool, target, summary, audit_id, ok, error?)
    "manager.reply": "summary",  # trả lời/ thông báo của manager tới kênh người (conversation_id, run_id, text, kind, message_id?)
    "manager.message": "summary",  # tin NGƯỜI vừa lưu vào hội thoại điều phối viên (conversation_id, run_id, message_id, role=user, text, channel)
    "manager.tick": "summary",  # nhịp heartbeat: started|skipped (reason, events)
    "manager.designated": "summary",  # người chỉ định/huỷ chỉ định manager (agent_id, previous)
    "workstream.updated": "summary",  # luồng việc (manager/workstreams.py): created|updated|state|closed|reopened|deleted|conversation (workstream_id, key, title, by)
    # UX — câu hỏi có lựa chọn (questions/): agent hỏi → điều phối viên (routed_to=manager) hoặc người (routed_to=human)
    "question.open": "summary",  # question_id, routed_to, text, options[{key,label,description}], multi, allow_free_text, source
    "question.escalated": "summary",  # điều phối viên không chốt được / quá hạn → người (question_id, by, note)
    "question.answered": "summary",  # question_id, keys, text, by, channel
    "question.cancelled": "summary",  # question_id, reason
    "question.action": "summary",  # xin phép: người cho phép → hub thực hiện (question_id, kind, target, ok, error?)
    "question.reminder": "summary",  # nhắc người: question_id, reminder_count, wait_s
    # Thư mục chung Không gian số (filehub/, docs/dev-notes/filehub.md) — payload chỉ tên thư mục/đường dẫn tương đối/id, không nội dung tệp
    "filehub.state": "summary",  # state needs_migration + folders[] (thư mục còn cấu hình đồng bộ cũ — đã bỏ); trước H5: trạng thái đồng bộ
    "filehub.conflict": "summary",  # folder, root_id, path — bản xung đột do sync-core tạo (không mất dữ liệu)
    "filehub.blocked": "summary",  # folder, root_id, reason (mass_delete) — chiều đẩy lên dừng chờ `filehub resume --root`; lane: + run_id, count, limit, paths≤50, lane
    "filehub.changed": "summary",  # run_id, folder, count, paths≤20, url — run đổi tệp trong thư mục chung
    "filehub.deleted": "summary",  # run_id, folder, count, paths≤20, url — run xoá tệp (không hỏi duyệt; khôi phục ở thùng rác Không gian số)
    "filehub.secret_warning": "summary",  # run_id, folder, count, paths≤20 — tệp mới/sửa chứa giá trị secret hub biết (đã lên cloud)
    # Cổng cfharness (filehub/lane/, plan-filehub-lane.md) — chỉ tên/đường dẫn tương đối đã làm sạch/id, không nội dung tệp, không tên người
    # server, added[tên thư mục vừa thêm], revoked[tên thư mục mất quyền], regranted[tên được cấp lại], converted[tên đồng bộ cũ tự chuyển sang cổng] —
    # đối soát gốc khoá được cấp mỗi `hello` mới (LaneService.reconcile); không xoá gì
    "filehub.lane.roots": "summary",
    "filehub.lane.state": "summary",  # server, state ok|offline|auth_failed|version_mismatch|disabled|not_configured|key_expiring, prev, code?, days_left?
    "filehub.human_changed": "summary",  # run_id, folder, path, op, latency_ms — người sửa/xoá/di chuyển tệp trong phạm vi run → đã kéo về + steer
    "filehub.push_failed": "summary",  # run_id, folder, count, paths≤20, code, tree — còn thay đổi chưa đẩy được (cây mồ côi)
    "filehub.secret_blocked": "summary",  # run_id, folder, path — tệp chứa giá trị secret hub biết: KHÔNG đẩy lên (giữ trong cây run)
    "filehub.infected": "summary",  # run_id, folder, path — Không gian số phát hiện mã độc (đã cách ly, không tạo phiên bản)
    # Hệ thống ngoài hub (systems/): thao tác job launchd/Task Scheduler (system, label, action pause|resume|restart, ok, by, reason, detail)
    "system.job": "summary",
    # Lịch chạy tự động (schedules/): schedule_id, name, kind, expr, status, next_run_at, created_by, by (+ action/reason/fire…)
    "schedule.created": "summary",
    "schedule.updated": "summary",  # action: edit|resume|rm
    "schedule.fired": "summary",  # fire_id, run_id|task_id, conversation_id, due_at, manual, catchup
    "schedule.skipped": "summary",  # reason: estop|overlap|missed|agent_paused|agent_archived|team_estop|no_manager|blocked: …
    "schedule.failed": "summary",  # reason, fail_count
    "schedule.paused": "summary",  # by (user|manager:<id>|hub — tự dừng sau lỗi liên tiếp), reason
    # Tài khoản Claude (accounts/, docs/dev-notes/plan-claude-accounts.md) — payload KHÔNG BAO GIỜ có token. Đổi tài khoản chỉ do NGƯỜI.
    "account.added": "summary",  # id, label
    "account.removed": "summary",  # id
    "account.renamed": "summary",  # id, label
    "account.machine_retired": "summary",  # bỏ "Đăng nhập của máy" (2026-12-20): {claude, runtimes, stopped_runs} — hub cần tài khoản riêng
    "account.switched": "summary",  # from, to, by — luồng rate-limit/dispatcher nghe để đưa việc đang chờ chạy lại
    # Model local (plan-local-models PR2, provider_health.py) — chỉ metadata (provider, model, số token), source=hub
    "provider.down": "summary",  # provider, error (lớp lỗi + lý do ngắn), base_url — Ollama không phản hồi probe /api/*
    "provider.up": "summary",  # provider, version — hồi phục sau provider.down
    "provider.context_truncated": "summary",  # provider, model, input_tokens, context, hint — Ollama đã cắt prompt (input ≈ ctx/2)
    # PR3 (provider_fallback.py): fallback Ollama → cloud (session mới) + cầu dao provider — chỉ metadata, source=hub
    "provider.fallback": "summary",  # run_id (run Ollama gốc|null), new_run_id, from, to, fail_code (provider_unavailable|model_not_found|provider_busy|external_busy)
    "provider.breaker": "summary",  # provider, state (open|half_open|closed), cooldown_s, failures
    # plan-local-models PR5 (privacy.py): nâng/hạ chính sách dữ liệu, giải mật một mục, đặt lại tri thức có nhãn — chỉ id/loại, không nội dung
    "privacy.raised": "summary",  # kind (agent|team), id, data_policy
    "privacy.lowered": "summary",  # kind, id — nhãn cũ giữ nguyên
    "privacy.declassified": "summary",  # kind, ref
    "privacy.knowledge_reset": "summary",  # agent, memory_entries, skills, graph_facts
    # PR7 (provider_qualify.py): qualify model local + rollback tự động (tạm ngưng tuyến) — chỉ metadata (số, mã), source=hub
    "provider.qualify": "summary",  # provider, state (started|completed|failed|cancelled), job_id, model, verdict (pass|fail|incomplete)
    "provider.route_paused": "summary",  # provider, route (all|work|background|<loại việc nền>), code, auto, số đo vượt ngưỡng (rate, samples, threshold…)
    "provider.route_resumed": "summary",  # provider, route — người bật lại tuyến local
}

# Không ghi vào bảng `events` (chỉ ring buffer + stdout thô) — FR-OB-01.
NOT_PERSISTED = frozenset({"message.delta", "reasoning.delta", "tool.progress", "cli.keep_alive"})
TERMINAL_RUN_EVENTS = frozenset({"run.completed", "run.failed", "run.cancelled", "run.interrupted", "run.waiting_human"})


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_epoch() -> str:
    return f"e-{utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')}-{secrets.token_hex(2)}"


class HubEvent(BaseModel):
    v: int = SCHEMA_VERSION
    epoch: str = ""  # do bus gán
    seq: int = 0  # do bus gán
    ts: datetime = Field(default_factory=utcnow)
    type: str
    level: str = "summary"
    source: str = "hub"
    agent_id: str | None = None
    team_id: str | None = None
    task_id: str | None = None
    run_id: str | None = None
    session_id: str | None = None
    subagent_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    req_id: str | None = None  # L2 (tuỳ chọn, v vẫn = 1): mã yêu cầu gây ra event — `Hub.publish` điền từ trace.REQ_CTX

    @property
    def persisted(self) -> bool:
        return self.type not in NOT_PERSISTED

    def to_wire(self) -> dict[str, Any]:
        d = self.model_dump(mode="json")
        d["ts"] = iso(self.ts)
        return d


def make_event(
    type: str,
    agent_id: str | None = None,
    payload: dict[str, Any] | None = None,
    *,
    run_id: str | None = None,
    session_id: str | None = None,
    subagent_id: str | None = None,
    source: str = "hub",
    level: str | None = None,
    ts: datetime | None = None,
) -> HubEvent:
    return HubEvent(
        type=type,
        level=level or EVENT_LEVELS.get(type, "summary"),
        source=source,
        agent_id=agent_id,
        run_id=run_id,
        session_id=session_id,
        subagent_id=subagent_id,
        payload=payload or {},
        ts=ts or utcnow(),
    )


def event_json_schema() -> dict[str, Any]:
    """NFR-23: schema envelope xuất từ Pydantic."""
    return HubEvent.model_json_schema()
