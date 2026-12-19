"""`METHOD_CAPS` — MỌI method RPC của daemon → khả năng (`roles.Cap`) mà người của Studio cần (plan-studio-portal §6.3, S6).

Bảng TƯỜNG MINH (không suy theo mẫu): thêm method RPC mới mà quên thêm dòng ở đây → `tests/test_studio_roles.py::test_every_method_has_cap`
đỏ. Lúc chạy, method không có trong bảng → `Cap.MANAGE_POLICY` (fail-closed; `cap_for`).

Nguyên tắc phân loại:
- ĐỌC thường → `read`; đọc nhạy cảm (audit/log/trace/chẩn đoán/hiệu năng) → `view_audit`.
- Ghi theo nhóm: agent/team/task-quản-lý/lịch/tri thức → `manage_agents`; guard/policy/config/golden → `manage_policy`; secret →
  `manage_secrets`; tài khoản Claude/provider → `manage_ai_provider`; Telegram/Slack/MCP/hệ thống ngoài/filehub → `manage_integrations`.
- Giao việc / điều khiển việc của mình → `run_agents`; điều phối viên + steer → `chat`; câu hỏi → `answer_questions`.
- `machine` = việc của quản trị máy (cập nhật, xuất/nhập, sao lưu, admin.*, sổ thành viên, chấp nhận thay đổi toàn vẹn) hoặc method chỉ
  agent/nội bộ dùng (`*self.call`, `guard.check`, hook) — không vai trò Studio nào có.
- Khả năng phụ thuộc THAM SỐ (approval theo lớp, ESTOP bật/tắt, dừng/steer run của người khác, câu hỏi người giao trước, config theo khoá)
  tính thêm ở `studio/permissions.py` — bảng này là mức SÀN.
"""

from __future__ import annotations

from typing import Mapping

from .roles import Cap as C

METHOD_CAPS: Mapping[str, C] = {
    # --- read
    "account.check": C.MANAGE_AI_PROVIDER, "account.list": C.READ, "agent.get": C.READ, "agent.list": C.READ, "agent.revisions": C.READ,
    "approval.get": C.READ, "approval.list": C.READ, "approval.profile": C.READ, "approval.stats": C.READ, "config.get": C.READ,
    "curation.detect": C.READ, "curation.list": C.READ, "curation.show": C.READ, "curation.status": C.READ, "curator.status": C.READ,
    "digest.list": C.READ, "digest.show": C.READ, "estop.get": C.READ, "eval.list": C.READ, "eval.show": C.READ, "eval.style": C.READ, "eval.health": C.READ,
    "events.query": C.READ, "feedback.list": C.READ, "file.read": C.READ, "filehub.lane_status": C.READ, "filehub.link": C.READ,
    "filehub.list": C.READ, "filehub.status": C.READ, "golden.candidates": C.READ, "golden.list": C.READ, "golden.show": C.READ,
    "golden.suggestion_show": C.READ, "golden.suggestions": C.READ, "guard.grant.list": C.READ, "guard.integrity.check": C.READ,
    "guard.integrity.status": C.READ, "guard.policy": C.READ, "guard.protect.list": C.READ, "guard.repo_deny.list": C.READ,
    "guard.sandbox.get": C.READ, "guard.sandbox.list": C.READ, "guard.test": C.READ, "guard.trust.list": C.READ, "hub.compat": C.READ,
    "hub.frozen": C.READ, "hub.ping": C.READ, "hub.status": C.READ, "inbox.list": C.READ, "knowledge.memory": C.READ,
    "knowledge.pins": C.READ, "knowledge.show": C.READ, "knowledge.skill_get": C.READ, "knowledge.skill_list": C.READ,
    "knowledge.skill_view": C.READ, "knowledge.skills": C.READ, "knowledge.tier": C.READ, "knowledge.user": C.READ,
    "knowledge.versions": C.READ, "learn.cache": C.READ, "learn.canaries": C.READ, "learn.canary_get": C.READ, "learn.feed": C.READ,
    "learn.graph_fact": C.READ, "learn.graph_stats": C.READ, "learn.graph_view": C.READ, "learn.journey": C.READ, "learn.ledger": C.READ,
    "learn.policy_get": C.READ, "learn.proposal_get": C.READ, "learn.proposals": C.READ, "learn.review_get": C.READ,
    "learn.reviews": C.READ, "learn.show": C.READ, "learn.signals": C.READ, "learn.status": C.READ, "manager.capabilities": C.READ,
    "manager.conv_work": C.READ, "manager.conversations": C.READ, "manager.get": C.READ, "manager.history": C.READ, "manager.message_get": C.READ, "manager.mentions": C.READ, "mcp.events": C.READ,
    "mcp.list": C.READ, "mcp.hub_list": C.READ, "mcp.open_requests": C.READ, "mcp.run_status": C.READ, "mcp.task_events": C.READ, "memory.recall": C.READ,
    "memory.search": C.READ, "office.status": C.READ, "perf.report": C.READ, "privacy.knowledge": C.READ, "privacy.status": C.READ,
    "provider.qualify_results": C.READ, "provider.qualify_status": C.READ, "provider.status": C.READ, "provider.waits": C.READ,
    "question.get": C.READ, "question.list": C.READ, "regression.list": C.READ, "report.cost": C.READ, "report.get": C.READ,
    "report.hangs": C.READ, "report.kpi": C.READ, "report.overhead": C.READ, "run.diff": C.READ, "run.get": C.READ, "run.list": C.READ,
    "run.logs": C.READ, "run.wait": C.READ, "runtime_account.list": C.READ, "schedule.get": C.READ, "schedule.list": C.READ,
    "schedule.preview": C.READ, "secret.list": C.READ, "session.index_status": C.READ, "session.search": C.READ, "slack.status": C.READ,
    "studio.me": C.READ, "studio.portal_login": C.READ, "studio.status": C.READ, "system.get": C.READ, "system.list": C.READ,
    "task.events": C.READ, "task.get": C.READ, "task.get_many": C.READ, "task.list": C.READ, "task.stuck": C.READ, "team.get": C.READ, "team.list": C.READ, "telegram.status": C.READ,
    "telemetry.status": C.READ, "template.get": C.READ, "template.list": C.READ, "trash.list": C.READ, "tui.agent_state": C.READ,
    "tui.snapshot": C.READ, "flow.snapshot": C.READ, "update.check": C.READ, "update.status": C.READ, "web.notify": C.READ, "workspace.leases": C.READ,
    "workspace.locks": C.READ, "workstream.get": C.READ, "workstream.list": C.READ, "worktree.list": C.READ,
    # --- chat
    "feedback.record": C.CHAT, "manager.chat": C.CHAT, "manager.retry_now": C.CHAT, "manager.conversation_read": C.CHAT, "manager.conversation_update": C.CHAT,
    "run.steer": C.CHAT, "studio.chat_pair_me": C.CHAT, "studio.chat_unpair": C.CHAT,
    # --- answer_questions (+ người giao việc trả lời trước — permissions.question_block)
    "question.answer": C.ANSWER_QUESTIONS, "question.cancel": C.ANSWER_QUESTIONS, "question.escalate": C.ANSWER_QUESTIONS,
    # --- run_agents (run.stop của người khác → manage_agents — permissions)
    "inbox.submit": C.RUN_AGENTS, "mcp.agent_run": C.RUN_AGENTS, "mcp.run": C.RUN_AGENTS, "mcp.team_run": C.RUN_AGENTS,
    "privacy.raise": C.RUN_AGENTS, "run.continue": C.RUN_AGENTS, "run.resume": C.RUN_AGENTS, "run.start": C.RUN_AGENTS,
    "run.stop": C.RUN_AGENTS, "schedule.run_now": C.RUN_AGENTS, "task.block": C.RUN_AGENTS, "task.comment": C.RUN_AGENTS,
    "task.create": C.RUN_AGENTS, "task.retry": C.RUN_AGENTS, "task.unblock": C.RUN_AGENTS,
    # --- approve_routine (nâng lên approve_destructive theo lớp approval — permissions)
    "approval.approve": C.APPROVE_ROUTINE, "approval.deny": C.APPROVE_ROUTINE,
    # --- estop_on (tắt → estop_off — permissions)
    "estop.set": C.ESTOP_ON, "team.estop": C.ESTOP_ON,
    # --- manage_agents
    "agent.archive": C.MANAGE_AGENTS, "agent.clone": C.MANAGE_AGENTS, "agent.create": C.MANAGE_AGENTS,
    "agent.create_from_template": C.MANAGE_AGENTS, "agent.delete": C.MANAGE_AGENTS, "agent.export": C.MANAGE_AGENTS,
    "agent.import": C.MANAGE_AGENTS, "agent.pause": C.MANAGE_AGENTS, "agent.restore": C.MANAGE_AGENTS, "agent.resume": C.MANAGE_AGENTS,
    "agent.revert": C.MANAGE_AGENTS, "agent.update": C.MANAGE_AGENTS, "curation.phase2": C.MANAGE_AGENTS,
    "curation.rollback": C.MANAGE_AGENTS, "curation.run": C.MANAGE_AGENTS, "curation.tick": C.MANAGE_AGENTS,
    "curator.run": C.MANAGE_AGENTS, "digest.run": C.MANAGE_AGENTS, "eval.batch": C.MANAGE_AGENTS, "eval.run": C.MANAGE_AGENTS,
    "inbox.accept": C.MANAGE_AGENTS, "inbox.reject": C.MANAGE_AGENTS, "knowledge.pin": C.MANAGE_AGENTS,
    "knowledge.skill_archive": C.MANAGE_AGENTS, "knowledge.skill_import": C.MANAGE_AGENTS, "knowledge.skill_promote": C.MANAGE_AGENTS,
    "knowledge.skill_restore": C.MANAGE_AGENTS, "knowledge.skill_save": C.MANAGE_AGENTS, "learn.canary_check": C.MANAGE_AGENTS,
    "learn.graph_consolidate": C.MANAGE_AGENTS, "learn.graph_settle": C.MANAGE_AGENTS, "learn.propose": C.MANAGE_AGENTS,
    "learn.refine": C.MANAGE_AGENTS, "learn.retry": C.MANAGE_AGENTS, "learn.review_cancel": C.MANAGE_AGENTS,
    "learn.rollback": C.MANAGE_AGENTS, "learn.signal_add": C.MANAGE_AGENTS, "learn.tick": C.MANAGE_AGENTS,
    "manager.archive": C.MANAGE_AGENTS, "manager.tick": C.MANAGE_AGENTS, "manager.unarchive": C.MANAGE_AGENTS,
    "mcp.agent_create": C.MANAGE_AGENTS, "mcp.cancel_task": C.MANAGE_AGENTS, "regression.check": C.MANAGE_AGENTS,
    "run.revert": C.MANAGE_AGENTS, "schedule.create": C.MANAGE_AGENTS, "schedule.pause": C.MANAGE_AGENTS,
    "schedule.resume": C.MANAGE_AGENTS, "schedule.rm": C.MANAGE_AGENTS, "schedule.update": C.MANAGE_AGENTS,
    "session.reindex": C.MANAGE_AGENTS, "task.archive": C.MANAGE_AGENTS, "task.link": C.MANAGE_AGENTS, "task.reassign": C.MANAGE_AGENTS,
    "team.archive": C.MANAGE_AGENTS, "team.create": C.MANAGE_AGENTS, "team.member_rm": C.MANAGE_AGENTS, "team.member_set": C.MANAGE_AGENTS,
    "team.restore": C.MANAGE_AGENTS, "team.update": C.MANAGE_AGENTS, "trash.restore": C.MANAGE_AGENTS, "workspace.unlock": C.MANAGE_AGENTS,
    "workstream.create": C.MANAGE_AGENTS, "workstream.delete": C.MANAGE_AGENTS, "workstream.update": C.MANAGE_AGENTS,
    "worktree.clean": C.MANAGE_AGENTS,
    # --- manage_policy (config.set theo khoá: nhánh máy → machine — `config_cap`)
    "agent.purge": C.MANAGE_POLICY, "config.set": C.MANAGE_POLICY, "golden.add": C.MANAGE_POLICY, "golden.dismiss": C.MANAGE_POLICY,
    "golden.from_run": C.MANAGE_POLICY, "golden.restore": C.MANAGE_POLICY, "golden.rm": C.MANAGE_POLICY,
    "golden.suggest_scan": C.MANAGE_POLICY, "golden.suggestion_approve": C.MANAGE_POLICY, "golden.suggestion_reject": C.MANAGE_POLICY,
    "golden.update": C.MANAGE_POLICY, "guard.grant.rm": C.MANAGE_POLICY, "guard.grant.set": C.MANAGE_POLICY,
    "guard.protect.add": C.MANAGE_POLICY, "guard.protect.rm": C.MANAGE_POLICY, "guard.repo_deny.add": C.MANAGE_POLICY,
    "guard.repo_deny.rm": C.MANAGE_POLICY, "guard.sandbox.allow_domain": C.MANAGE_POLICY, "guard.sandbox.dev_host": C.MANAGE_POLICY,
    "guard.sandbox.set": C.MANAGE_POLICY, "guard.trust.set": C.MANAGE_POLICY, "guard.trust.set_all": C.MANAGE_POLICY,
    "learn.policy_set": C.MANAGE_POLICY, "manager.set": C.MANAGE_POLICY, "privacy.declassify": C.MANAGE_POLICY,
    "privacy.lower": C.MANAGE_POLICY, "privacy.reset_knowledge": C.MANAGE_POLICY, "telemetry.flush": C.MANAGE_POLICY,
    "trash.purge": C.MANAGE_POLICY,
    # MCP tầng hub (mcp_client/hub_layer.py): server nạp vào mọi run — chính sách của hub
    "mcp.hub_add": C.MANAGE_POLICY, "mcp.hub_update": C.MANAGE_POLICY, "mcp.hub_rm": C.MANAGE_POLICY, "mcp.hub_enable": C.MANAGE_POLICY,
    "mcp.sync_accounts": C.MANAGE_POLICY,
    "mcp.login_start": C.MANAGE_POLICY, "mcp.login_code": C.MANAGE_POLICY, "mcp.login_status": C.MANAGE_POLICY,
    "mcp.login_cancel": C.MANAGE_POLICY, "mcp.probe": C.MANAGE_POLICY, "mcp.disconnect": C.MANAGE_POLICY,
    # --- manage_secrets
    "secret.rm": C.MANAGE_SECRETS, "secret.set": C.MANAGE_SECRETS,
    # --- manage_ai_provider
    "account.add_token": C.MANAGE_AI_PROVIDER, "account.claudeai_login_finish": C.MANAGE_AI_PROVIDER,
    "account.claudeai_login_start": C.MANAGE_AI_PROVIDER, "account.claudeai_logout": C.MANAGE_AI_PROVIDER,
    "account.claudeai_status": C.MANAGE_AI_PROVIDER, "account.login_cancel": C.MANAGE_AI_PROVIDER,
    # số liệu sử dụng theo tài khoản (PR-D3): chỉ đọc, cùng mức với report.cost (chi phí theo agent đã đọc được ở trang Chi phí)
    "account.usage": C.READ, "account.summary": C.READ,
    "account.login_finish": C.MANAGE_AI_PROVIDER, "account.login_start": C.MANAGE_AI_PROVIDER, "account.rename": C.MANAGE_AI_PROVIDER,
    "account.rm": C.MANAGE_AI_PROVIDER, "account.use": C.MANAGE_AI_PROVIDER, "provider.disable": C.MANAGE_AI_PROVIDER,
    "provider.enable": C.MANAGE_AI_PROVIDER, "provider.qualify": C.MANAGE_AI_PROVIDER, "provider.qualify_cancel": C.MANAGE_AI_PROVIDER,
    "provider.route_resume": C.MANAGE_AI_PROVIDER, "provider.set": C.MANAGE_AI_PROVIDER, "provider.test": C.MANAGE_AI_PROVIDER,
    "runtime_account.detect": C.MANAGE_AI_PROVIDER, "runtime_account.login_cancel": C.MANAGE_AI_PROVIDER,
    "runtime_account.login_start": C.MANAGE_AI_PROVIDER, "runtime_account.logout": C.MANAGE_AI_PROVIDER,
    "runtime_account.refresh": C.MANAGE_AI_PROVIDER, "runtime_account.rm": C.MANAGE_AI_PROVIDER,
    "runtime_account.use": C.MANAGE_AI_PROVIDER, "runtime_account.login_code": C.MANAGE_AI_PROVIDER,
    "runtime_account.add_key": C.MANAGE_AI_PROVIDER,
    # --- manage_integrations
    "filehub.lane_add": C.MANAGE_INTEGRATIONS, "filehub.lane_disable": C.MANAGE_INTEGRATIONS, "filehub.lane_orphan": C.MANAGE_INTEGRATIONS,
    "filehub.lane_setup": C.MANAGE_INTEGRATIONS, "filehub.lane_test": C.MANAGE_INTEGRATIONS, "filehub.remove": C.MANAGE_INTEGRATIONS,
    "filehub.rename": C.MANAGE_INTEGRATIONS, "filehub.resume": C.MANAGE_INTEGRATIONS, "notify.test": C.MANAGE_INTEGRATIONS,
    "slack.allow": C.MANAGE_INTEGRATIONS, "slack.disable": C.MANAGE_INTEGRATIONS, "slack.revoke": C.MANAGE_INTEGRATIONS,
    "slack.setup": C.MANAGE_INTEGRATIONS, "slack.test": C.MANAGE_INTEGRATIONS, "slack.verify_bot": C.MANAGE_INTEGRATIONS,
    "system.add": C.MANAGE_INTEGRATIONS, "system.job": C.MANAGE_INTEGRATIONS, "system.lock": C.MANAGE_INTEGRATIONS,
    "system.rm": C.MANAGE_INTEGRATIONS, "system.scan": C.MANAGE_INTEGRATIONS, "telegram.allow": C.MANAGE_INTEGRATIONS,
    "telegram.disable": C.MANAGE_INTEGRATIONS, "telegram.repair": C.MANAGE_INTEGRATIONS, "telegram.revoke": C.MANAGE_INTEGRATIONS,
    "telegram.setup": C.MANAGE_INTEGRATIONS, "telegram.test": C.MANAGE_INTEGRATIONS,
    # --- view_audit
    "audit.activity": C.VIEW_AUDIT, "audit.export": C.VIEW_AUDIT, "audit.list": C.VIEW_AUDIT, "audit.verify": C.VIEW_AUDIT,
    "backup.list": C.VIEW_AUDIT, "guard.decisions": C.VIEW_AUDIT, "hub.doctor": C.VIEW_AUDIT, "hub.export_status": C.VIEW_AUDIT,
    "hub.import_status": C.VIEW_AUDIT, "hub.transfer_status": C.VIEW_AUDIT, "logs.level": C.VIEW_AUDIT, "logs.levels": C.VIEW_AUDIT,
    "logs.query": C.VIEW_AUDIT, "perf.stats": C.VIEW_AUDIT, "slack.pending": C.VIEW_AUDIT, "support.create": C.VIEW_AUDIT,
    "support.list": C.VIEW_AUDIT, "support.plan": C.VIEW_AUDIT, "telegram.pending": C.VIEW_AUDIT, "trace.get": C.VIEW_AUDIT,
    # --- machine (quản trị máy / chỉ agent-nội bộ)
    "admin.alerts": C.MACHINE, "admin.audit": C.MACHINE, "admin.directory": C.MACHINE, "admin.directory_serve": C.MACHINE,
    "admin.directory_status": C.MACHINE, "admin.directory_token": C.MACHINE, "admin.estop_list": C.MACHINE, "admin.estop_set": C.MACHINE,
    "admin.nav": C.MACHINE, "admin.overview": C.MACHINE, "admin.policy": C.MACHINE, "admin.self": C.MACHINE,
    "admin.setup_check": C.MACHINE, "admin.user": C.MACHINE, "admin.users": C.MACHINE, "approval.manager_decide": C.MACHINE,
    "audit.record": C.MACHINE, "auth.reset": C.MACHINE, "backup.create": C.MACHINE, "backup.restore_plan": C.MACHINE,
    "backup.verify": C.MACHINE, "digest.tui_open": C.MACHINE, "dispatch.tick": C.MACHINE, "eval.check": C.MACHINE,
    "eval.post_apply": C.MACHINE, "file.open": C.MACHINE, "fsself.call": C.MACHINE, "guard.check": C.MACHINE,
    "guard.integrity.accept": C.MACHINE, "hook.observe": C.MACHINE, "hook.timeout": C.MACHINE, "hub.cleanup": C.MACHINE,
    "hub.export": C.MACHINE, "hub.export_start": C.MACHINE, "hub.freeze": C.MACHINE, "hub.housekeeping": C.MACHINE,
    "hub.import_plan": C.MACHINE, "hub.import_start": C.MACHINE, "hub.shutdown": C.MACHINE, "hub.unfreeze": C.MACHINE,
    "learnself.call": C.MACHINE, "managerself.call": C.MACHINE, "memory.recall_self": C.MACHINE, "memory.search_self": C.MACHINE,
    "officeself.call": C.MACHINE, "run.takeover": C.MACHINE, "run.takeover_record": C.MACHINE, "session.search_self": C.MACHINE,
    "studio.entitlements_sync": C.MACHINE, "studio.members_sync": C.MACHINE, "studio.sessions_revoke": C.MACHINE,
    "taskself.call": C.MACHINE, "update.rollback": C.MACHINE, "update.start": C.MACHINE,
}

# `config.set` của người trong Studio: nhánh gắn với MÁY (web/đăng nhập, runtime/provider, secret, quản trị máy, audit, giam workspace…) →
# `machine`; còn lại → `manage_policy`.
MACHINE_CONFIG_ROOTS = frozenset({
    "web", "runtime", "secrets", "admin_export", "admin_watch", "admin_directory", "workspace", "audit", "audit_watch", "files", "filehub",
    "telemetry", "tools", "logs", "update", "backup", "transfer", "studio", "retention", "systems", "data_policy", "perf",
})


def cap_for(method: str) -> C:
    """Khả năng sàn của `method`; không có trong bảng → `manage_policy` (fail-closed)."""
    return METHOD_CAPS.get(method, C.MANAGE_POLICY)


def config_cap(key: object) -> C:
    root = str(key or "").split(".", 1)[0]
    return C.MACHINE if (not root or root in MACHINE_CONFIG_ROOTS) else C.MANAGE_POLICY


__all__ = ["MACHINE_CONFIG_ROOTS", "METHOD_CAPS", "cap_for", "config_cap"]
