"""Cấu hình cấp hub: `HUB_HOME/config.yaml`.

Mọi giới hạn là SETTING (Q-02), không trần cứng trong code. Hạn mức dùng (chi phí, số run đồng thời, tần suất,
số lượng) mặc định là null = KHÔNG giới hạn; người muốn đặt trần thì vào Cài đặt (web) hoặc `cfharness config set`. Daemon đọc lại cấu hình
mỗi lần cần (dispatcher, spawn) nên `config set` có hiệu lực ngay, không cần restart.

Các cờ cô lập/permission của `claude` nằm dưới `runtime.claude.*` — CẤU HÌNH ĐƯỢC vì
tổ hợp cờ đúng phụ thuộc kết quả spike A-01..A-05 (docs/spikes/M0-spike-report.md).
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

# Cờ `claude` được phép (runtime.claude.flag_matrix) — lấy từ `claude --help` 2.1.302, kiểm lại trên 2.1.303 và 2.1.310.
_FLAGS_2_1_302: list[str] = [
    "-p", "--print", "--add-dir", "--agent", "--agents", "--allowed-tools", "--allowedTools", "--append-system-prompt",
    "--autocompact", "--bare", "--betas", "--brief", "--continue", "--debug", "--debug-file", "--disable-slash-commands",
    "--disallowed-tools", "--disallowedTools", "--effort", "--exclude-dynamic-system-prompt-sections", "--fallback-model",
    "--file", "--fork-session", "--forward-subagent-text", "--include-hook-events", "--include-partial-messages",
    "--input-format", "--json-schema", "--max-budget-usd", "--mcp-config", "--model", "--name", "--no-session-persistence",
    "--output-format", "--permission-mode", "--permission-prompt-tool", "--permission-prompts", "--plugin-dir",
    "--replay-user-messages", "--restricted", "--resume", "--safe-mode", "--session-id", "--setting-sources", "--settings",
    "--strict-mcp-config", "--system-prompt", "--system-prompt-snapshot", "--tools", "--verbose", "--worktree",
]

# Đa instance P1: MCP HTTP mặc định KHÁC cổng web (8765) để hai dịch vụ của cùng hub không va nhau.
MCP_HTTP_DEFAULT_PORT = 8766
LEGACY_MCP_HTTP_PORT = 8765  # mặc định cũ — guard vẫn coi URL loopback cổng này là MCP của hub (cài đặt cũ đã đăng ký)

DEFAULTS: dict[str, Any] = {
    "hub": {
        # FR-TK-07: giới hạn số run đồng thời toàn hub. Mặc định KHÔNG giới hạn (null); người muốn trần thì đặt trong Cài đặt
        "max_concurrent_runs": None,
        # việc nền của hub (review học, eval, curator) nhường slot cho việc của người đang chờ slot, tối đa chừng này giây kể từ lúc
        # xếp hàng rồi được xử lý như việc thường; 0 = không nhường. Chỉ có tác dụng khi hub có trần đồng thời
        "background_yield_max_s": 3600,
        # run đã xong lượt, chỉ còn chờ lệnh nền của chính nó (build, test…) không tính vào max_concurrent_runs — tối đa chừng này run
        # cùng lúc (tổng run sống ≤ max_concurrent_runs + số này); 0 = luôn tính
        "parked_runs_max": 2,
    },
    "runs": {
        # ngân sách mặc định cho một run khi agent không khai báo (null = không truyền --max-budget-usd)
        "default_max_budget_usd": None,
        # grace (giây) khi dừng: SIGINT → chờ → SIGTERM → SIGKILL (FR-RT-07)
        "stop_grace_s": 10,
        # plan-reply-ux D2: ≥ threshold run CÙNG loại việc nền lỗi CÙNG lỗi trong window_s → dừng loại đó pause_s + một event
        # run.repeated_failure (kind_breaker.py). Chỉ việc nền — run người giao không bao giờ bị dừng ở đây.
        "kind_breaker": {"enabled": True, "threshold": 5, "window_s": 600, "pause_s": 1800,
                         "kinds": ["eval", "eval_judge", "curator", "graph_extract", "graph_mirror", "review", "schedule"]},
    },
    "retention": {
        "soft_delete_days": 30,  # Q-17
        # M1-B: purge tự động agent đã xoá mềm quá hạn (chính sách do người đặt; có audit, FR-SG-06)
        "auto_purge": True,
        # hardening H-09 (NFR-28, Q-10): event/transcript và stdout thô giữ 30 ngày (0/null = vĩnh viễn); cost tổng hợp,
        # ledger, snapshot, audit, guard_decisions giữ vĩnh viễn. Job retention chạy tối đa 1 lần / interval_s.
        "events_days": 30,
        # §A.3 (plan-parallel-perf-mcp-accounts): event debug/detail (hook.event, guard.decision, status.update…) + loại ồn dưới đây chỉ
        # giữ chừng này ngày (0/null = theo events_days); trừ events_keep_types (báo cáo/transcript còn đọc lại lâu hơn)
        "events_debug_days": 3,
        "events_short_types": ["usage.tick", "notify.failed"],
        "events_keep_types": ["workspace.lock_acquired", "workspace.checkpoint", "audit.anchored", "reasoning.complete"],
        "raw_days": 30,
        "checkpoints_days": 30,  # checkpoints/<run>/ — cửa sổ `run revert` (giữ run chưa kết thúc hẳn)
        "interval_s": 3600,
    },
    # M1 luồng B — bảo vệ thao tác phá huỷ (FR-SG-*, FR-RT-09)
    "guard": {
        "enabled": True,
        # hook PreToolUse: timeout CLI (giây) — phải > approval.timeout_s; CLI hết giờ hook = fail-OPEN
        "hook_timeout_s": 900,
        # kênh thứ hai: --permission-prompt-tool mcp__hub-guard__approve
        "permission_prompt_tool": True,
        # `uncertain` (lệnh không phân tích chắc được: script động, python -c ghi file biến…) có giữ chờ người duyệt không.
        # false = chỉ `destructive` mới hỏi người (uncertain → cho chạy + audit); vẫn giữ uncertain vùng hub/policy và tool MCP
        # người đặt `require_approval`. Sandbox OS + permissions.deny vẫn áp. Người ít phải chạm nhất: false.
        # null = theo `approval.profile` (strict → true; balanced/autonomous → false). Giá trị người đặt rõ trong config.yaml luôn thắng.
        "hold_uncertain": None,
        # `git reset --hard <ref>` trong worktree/scratch: hạ về `write` khi probe git chứng minh không mất gì (cây sạch, HEAD còn trên
        # nhánh remote). null = theo profile (strict → tắt).
        "safe_reset_probe": None,
        # Edit/Write vào git worktree (cùng repo với cwd của run) do CHÍNH chuỗi run tạo, nằm trong workspace.allowed_roots → `write`.
        # null = theo profile (strict → tắt; vẫn hỏi người như cũ).
        "own_worktree_writes": None,
        # `node|python <script>` mà script được git track, chưa sửa so với HEAD và commit TRƯỚC khi task bắt đầu (tooling của repo,
        # không phải mã agent vừa viết) → API xoá trong mã không làm lệnh thành `destructive`. null = theo profile (strict → tắt).
        "trusted_repo_scripts": None,
        # Agent MỚI tạo (người, điều phối viên, clone, import) tự nhận trust như `cfharness guard trust <agent> <mode>`: "full" = không rào
        # chắn (xem docs/dev-notes/trust-and-chat-settings.md), "off" = như cũ. Chỉ áp lúc tạo; agent có sẵn giữ nguyên. Chỉ người đặt.
        "trust_new_agents": "off",
        # Xoá file/thư mục do CHUỖI RUN CỦA TASK tạo (không chỉ session hiện tại) → `write`; thư mục trong thư mục tạm của hệ thống
        # (%TEMP%, $TMPDIR) mà chính nó được tạo sau khi task bắt đầu → `write` không cần duyệt từng file con. null = theo profile.
        "task_created_deletes": None,
        # WEB-1: WebFetch/curl — SSRF (loopback/RFC1918/link-local/CGNAT/metadata/IPv6, scheme, user:pass@) luôn chặn; DNS phân giải
        # trong daemon, mọi IP phải công khai (không phân giải được → giữ chờ người). Glob domain: deny → chặn thẳng;
        # allow (rỗng = mọi domain công khai) → ngoài danh sách giữ chờ người (WebFetch; Bash đã có sandbox.allowed_domains).
        "web": {"allow_domains": [], "deny_domains": [], "resolve_dns": True, "dns_timeout_s": 3},
        # LLM thứ hai cho `uncertain` (guard/second_opinion.py): CHỈ người bật; chỉ hạ uncertain → safe/write, mọi lỗi/hết giờ/hết ngân
        # sách/trả lời khác → giữ chờ người. Không bao giờ áp cho destructive/forbidden/tài nguyên bảo vệ/vùng hub.
        "second_opinion": {"enabled": False, "model": "haiku", "binary": None, "timeout_s": 45, "call_budget_usd": 0.02,
                           "daily_budget_usd": 0.5, "max_calls_per_day": 200, "cache_ttl_s": 3600},
        # python chạy hook/hub-guard (null = python của daemon)
        "python": None,
        # gọi `git` để biết thay đổi chưa commit / nhánh đã push (FR-SG-01 nhóm Git)
        "git_probe": True,
        # khoá ghi theo repo (FR-RT-12): `repo` (true, mặc định) = một session ghi mỗi repo; `files` = nhiều session cùng repo, khoá
        # theo FILE (lease trong guard.check, Bash đổi trạng thái chung cần độc quyền — guard/leases.py); `off` (false) = không khoá
        "repo_lock": True,
        # chế độ files: dấu độc quyền cả repo của một lệnh Bash (git checkout/pull, npm install…) tự hết hạn sau ngần này giây nếu
        # PostToolUse không về (hook quan sát fail-open)
        "lease_exclusive_ttl_s": 600,
        # run `waiting_human` giữ khoá repo tối đa ngần này giây (4 giờ) rồi nhả; resume sau đó xin lại khoá + kiểm file bị sửa
        # (`resume_conflicts`). null = giữ tới khi có người quyết (như cũ)
        "lock_waiting_ttl_s": 14400,
        # khoá LƯỜI (guard lấy lúc ghi vào repo dưới workspace "đa repo" / extra_write_roots): run `waiting_human` quá ngần này giây nhả các
        # khoá đó (duyệt xong mà cần ghi lại → xin lại, hoặc nhận thông báo "repo đang bận"). null/0 = như khoá thường (lock_waiting_ttl_s)
        "lock_release_waiting_s": 900,
        # lớp tĩnh --disallowedTools cho mẫu luôn-phá-huỷ (CLI tự chặn nếu hook không chạy)
        "static_disallowed_tools": [
            "Bash(git push --force:*)",
            "Bash(git push -f:*)",
            "Bash(git push --force-with-lease:*)",
            "Bash(git filter-branch:*)",
            "Bash(mkfs:*)",
        ],
        # macOS: chặn thêm `soffice`/`libreoffice` (treo vô hạn trong sandbox run, để lại tiến trình mồ côi) → agent dùng tool hub-self
        # `office_convert` (office/, guard/runtime.OFFICE_DISALLOWED_DARWIN). false = không chặn
        "block_soffice": True,
        # hardening SEC: sandbox OS của Claude Code cho Bash (đã kiểm chứng 2.1.302) — chặn ghi HUB_HOME/đọc token+secret/Unix socket hub
        "sandbox": {
            "enabled": True,
            "fail_if_unavailable": True,  # không khởi động được sandbox → run lỗi (fail-closed), KHÔNG chạy không sandbox
            # R3-1: mạng của Bash mặc định HẸP (sandbox không chặn được keychain qua Mach IPC → chặn ĐƯỜNG RA của token):
            # registry gói + Anthropic; KHÔNG gồm github/gitlab/bitbucket. Host của MCP server gán cho agent tự thêm. Người mở thêm theo agent:
            # `cfharness guard sandbox allow-domain <agent> <domain>`; đặt ["*"] để quay về như cũ.
            "allowed_domains": ["registry.npmjs.org", "*.npmjs.org", "registry.yarnpkg.com", "pypi.org", "files.pythonhosted.org",
                                "*.pythonhosted.org", "api.anthropic.com", "*.anthropic.com"],
            "allow_unix_sockets": [],  # macOS: socket được phép (KHÔNG bao giờ gồm hub.sock)
            # R2-2: mặc định TẮT — agent không có thông tin xác thực git (ssh-agent, ~/.ssh, gh token, keychain helper) nên không
            # `git push` được bất kể viết lệnh kiểu gì; người push. Bật lại (chỉ người) nếu agent cần push repo riêng.
            "allow_ssh_agent": False,
            "deny_git_credentials": True,
            "protect_hub_code": True,  # chặn ghi mã nguồn gói cfharness (hook/guard chạy từ đó)
            "extra_deny_write": [],
            "extra_deny_read": [],
            "extra_allow_write": [],
        },
        # hardening SEC: toàn vẹn policy/ + config.yaml (nhánh an toàn) + hub.db — phát hiện ghi ngoài RPC
        "integrity": {"enabled": True, "tick_s": 2.0, "restore": True},
    },
    # công tắc CHUNG mọi cổng chờ người (guard/profiles.gates_mode — chỉ người đặt): human = như cũ; manager = điều phối viên quyết
    # mọi approval/task bị chặn/câu hỏi/xin phép (trừ approval của chính nó); off = hub tự cho phép mọi approval, phần còn lại như manager
    "gates": {"mode": "human"},
    "approval": {
        "timeout_s": 300,  # Q-04: giữ chờ trong hook; quá → waiting_human (KHÔNG tự từ chối)
        "reminder_check_s": 30,  # chu kỳ kiểm nhắc lại
        "pause_delay_s": 0.5,  # chờ hook trả deny tới CLI rồi mới dừng tiến trình
        # Hồ sơ phê duyệt (docs/dev-notes/approval-profiles.md) — CHỈ người đặt (config.set ∈ HUMAN_ONLY, nhánh `approval` kiểm toàn vẹn).
        # strict = như trước; balanced = uncertain cho chạy + audit, thao tác phá huỷ trong workspace có checkpoint revert được tự cho
        # phép, giao điều phối viên duyệt một số lớp; autonomous = balanced + tự cho phép phá huỷ trong scratch/worktree của agent có
        # tool_policy.allow_bypass (người đặt). Khoá đặt rõ trong config.yaml thắng profile.
        "profile": "balanced",
        # null = theo profile. true: thao tác phá huỷ mà MỌI đích nằm trong repo có checkpoint của run và revert được → cho phép + audit
        "checkpoint_auto_allow": None,
        # null = theo profile (chỉ autonomous). Run scratch/worktree của agent có allow_bypass: phá huỷ trong cwd của run → cho phép
        "scratch_auto_allow": None,
        # Giao điều phối viên duyệt approval của agent KHÁC thuộc các lớp này (không bao giờ: danh sách "không bao giờ tự động").
        # enabled null = theo profile (balanced/autonomous bật). Quá timeout_s chưa quyết → chuyển người (approval.escalated).
        "delegate_to_manager": {"enabled": None, "classes": ["file", "git", "mcp"], "timeout_s": 600},
        # Hết `timeout_s` giữ chờ: wait (Q-04: run tạm dừng chờ người) | deny_and_continue (agent nhận từ chối kèm hướng dẫn, run chạy
        # tiếp, approval VẪN mở; người duyệt sau → resume như luồng waiting_human). Theo agent: on_timeout_by_agent {agent_id: …}.
        "on_timeout": "wait",
        "on_timeout_by_agent": {},
    },
    # UX — câu hỏi có lựa chọn của agent (questions/). Nhắc lại dùng notify.reminder_interval_s (giãn dần), KHÔNG tự trả lời.
    "questions": {
        "via_manager": True,  # agent trong task hỏi điều phối viên trước; không chốt được → người
        "manager_timeout_s": 900,  # điều phối viên không xử lý trong N giây → tự chuyển lên người
        "max_open_per_run": None,  # null = không giới hạn
        "check_s": 30,  # chu kỳ vòng nền (chuyển lên người khi quá hạn, nhắc lại)
    },
    "notify": {
        "reminder_interval_s": 900,  # FR-SG-09: nhắc lại mỗi 15 phút…
        "reminder_max_interval_s": 7200,  # …giãn dần tới 2 giờ
        "reminder_max_count": None,  # số lần nhắc tối đa cho mỗi yêu cầu duyệt (null = không giới hạn, 0 = không nhắc)
        "repeated_failure_threshold": 3,  # run lỗi liên tiếp → thông báo
        "slack": {
            "enabled": True,  # tắt êm nếu chưa có URL/token
            "webhook_secret": "SLACK_WEBHOOK_URL",  # tên secret chứa Incoming Webhook URL
            "webhook_url": None,  # chỉ để thử; nên dùng secret
            "bot_token_secret": "SLACK_BOT_TOKEN",
            "channel": None,
            "api_base": "https://slack.com/api",
            # Slack 2 chiều (docs/plan/slack-2way.md): Socket Mode trong daemon — duyệt bằng nút, lệnh, hội thoại. Bật bằng
            # `cfharness notify slack setup` (bot token + app token → secret store, ghép nối DM, allowlist người). Khi bot hoạt động,
            # thông báo đi DM có nút thay cho webhook/kênh ở trên (không gửi trùng).
            "interactive": False,
            "app_token_secret": "SLACK_APP_TOKEN",  # App-Level Token (xapp-, scope connections:write)
            "callback_key_secret": "SLACK_CALLBACK_KEY",  # khoá HMAC ký giá trị nút (tự sinh)
            "team_id": None,  # workspace ghim lúc setup — envelope từ workspace khác bị bỏ qua
            "allowed_chat_ids": [],  # DM (D…) được nhận thông báo + điều khiển hub
            "allowed_user_ids": [],  # người (U…) được phép — Slack xác thực qua kết nối Socket Mode
            "allow_channels": True,  # tag bot trong kênh chung có bot (vẫn chỉ người ∈ allowed_user_ids + workspace ghim); tắt = chỉ DM
            "thread_followup": False,  # nói tiếp trong thread có bot KHÔNG cần tag (chỉ người đã tag; điều phối viên được im lặng)
            "channel_root_posts": False,  # kết quả LỊCH có deliver_to.channel = kênh chung này → đăng thành tin mới ở kênh (không vào thread)
            "thread_context": True,  # P8: tag bot giữa thread (chưa có bot, hoặc bot đã tham gia → tin người khác sau tin cuối bot) → đọc tin trước đó (conversations.replies) làm ngữ cảnh DỮ LIỆU
            "direct_prefixes": [">>"],  # lệnh trực tiếp: `>>agent việc` = `@agent việc` (gõ @ trong Slack mở danh sách người dùng)
            "mention_reply": "full",  # tag bot trong kênh: "full" (như cũ) | "result" (chỉ kết quả, ngắn gọn, không kể cách xử lý — manager/prompts.py)
            "slash_command": "/cfh",  # lệnh đăng ký trong manifest app (mỗi người một app → nên đặt riêng, vd /cfh-ten)
            "confirm_classes": ["db", "git", "system", "hub", "policy", "mcp", "file"],
            "callback_ttl_s": 604800,
            "pair_ttl_s": 600,
            "idle_check_s": 15,
            "progress_after_s": 30,
            "progress_edit_s": 10,
            "result_max_chars": 1500,
            "deliver_files": True,
            "deliver_max_bytes": 20971520,
            "deliver_max_files": 5,
            "document_max_bytes": 10485760,  # tệp văn bản/tài liệu người gửi tối đa (= trần cứng 10 MB ở manager.chat)
            "files_base": None,  # CHỈ cho test: gốc URL tải tệp thay https://files.slack.com/ (không bao giờ theo URL tuỳ ý)
            "modal_ttl_s": 3600,  # P2: hộp nhập (modal) còn hiệu lực — nonce phía hub `slack.modals`
            "busy_indicator": "reaction",  # "status" ("đang xử lý…" trong thread, lỗi → ⏳) | "reaction" (chỉ icon ⏳ trên tin người)
            "manager_progress": True,  # P7: tin tiến độ + nút Dừng khi điều phối viên làm việc cho tin Slack (chat/slack/progress.py)
            "manager_progress_edit_s": 3,  # P7: sửa tin tiến độ tối đa 1 lần / khoảng này (gộp event)
            "auth_alerts": True,  # F1/Q3: `auth.blocked` (mất đăng nhập Claude) luôn gửi, KHÔNG qua `events`; false = không bao giờ gửi
            "events": ["approval.open", "approval.waiting_human", "approval.reminder", "approval.escalated", "guard.blocked", "run.repeated_failure", "auth.blocked", "learning.rolled_back", "admin.alert", "hub.admin_estop", "team.inbox_new",
                       "learning.digest", "golden.suggested", "golden.suggestion_opened", "regression.detected", "guard.tamper_detected", "auth.denied", "guard.env_tamper", "audit.tamper_detected", "audit.anchored", "audit.alert",
                       "budget.warning", "budget.exceeded", "run.resume_deferred",
                       "provider.down", "provider.up", "provider.breaker",  # model local: chỉ đổi trạng thái (metadata)
                       "provider.route_paused", "provider.route_resumed",  # PR7: rollback tự động tạm ngưng / người bật lại tuyến local
                       "filehub.changed", "filehub.deleted", "filehub.conflict", "filehub.secret_warning", "filehub.blocked", "filehub.lane.roots"],  # M4-B: digest + nhắc chọn golden task (Q-23)
            "max_attempts": 5,
            "backoff_base_s": 2,
            "timeout_s": 10,
        },
        # Telegram (docs/dev-notes/telegram.md): bot long polling trong daemon; tắt êm khi chưa có token.
        # `cfharness notify telegram setup` ghi token vào secret store + allowlist chat_id (chỉ người).
        "telegram": {
            "enabled": True,
            "bot_token_secret": "TELEGRAM_BOT_TOKEN",
            "callback_key_secret": "TELEGRAM_CALLBACK_KEY",  # khoá HMAC ký callback nút inline (tự sinh)
            "api_base": "https://api.telegram.org",
            "progress_after_s": 30,  # run do chat giao chạy quá N giây → một tin tiến độ (sửa tại chỗ)
            "progress_edit_s": 10,  # sửa tin tiến độ tối đa mỗi N giây (tránh 429)
            "allowed_chat_ids": [],  # CHỈ các chat này được nhận thông báo + điều khiển hub
            "allowed_user_ids": [],  # WT-4: from.id được phép (ghi lúc ghép nối); nhóm CHỈ nhận người trong danh sách này
            "allow_groups": False,  # nhóm phải bật rõ ràng; mặc định chỉ chat riêng
            "auth_alerts": True,  # F1/Q3: `auth.blocked` (mất đăng nhập Claude) luôn gửi, KHÔNG qua `events`; false = không bao giờ gửi
            "events": ["approval.open", "approval.waiting_human", "approval.reminder", "approval.escalated", "guard.blocked", "run.repeated_failure", "auth.blocked", "learning.rolled_back", "admin.alert", "hub.admin_estop", "team.inbox_new",
                       "learning.digest", "golden.suggested", "golden.suggestion_opened", "regression.detected", "guard.tamper_detected", "auth.denied", "guard.env_tamper", "audit.tamper_detected", "audit.anchored", "audit.alert",
                       "budget.warning", "budget.exceeded", "run.resume_deferred",
                       "provider.down", "provider.up", "provider.breaker",  # model local: chỉ đổi trạng thái (metadata)
                       "provider.route_paused", "provider.route_resumed",  # PR7: rollback tự động tạm ngưng / người bật lại tuyến local
                       # thư mục chung Không gian số (filehub/): run đổi/xoá tệp, bản xung đột, tệp có thể chứa bí mật, chiều đẩy lên bị chặn
                       "filehub.changed", "filehub.deleted", "filehub.conflict", "filehub.secret_warning", "filehub.blocked", "filehub.lane.roots",
                       # vào/ra web + thiết bị tin cậy (web_events.py) — chỉ metadata, gửi vào nhóm chat riêng của hub nếu có
                       "web.login", "web.logout", "web.login_locked", "web.device_trusted", "web.device_reuse_detected", "web.device_revoked",
                       "web.devices_revoked_all"],
            "confirm_classes": ["db", "git", "system", "hub", "policy", "mcp", "file"],  # nhãn "THAO TÁC NẶNG" (mọi cho phép đều 2 bước — WT-5)
            "callback_ttl_s": 604800,  # nút duyệt còn hiệu lực 7 ngày (waiting_human có thể chờ lâu)
            "pair_ttl_s": 600,
            "poll_timeout_s": 25,
            "idle_check_s": 15,  # chưa cấu hình → kiểm lại sau mỗi chừng này giây
            "result_max_chars": 1500,
            # Chữ agent (trả lời điều phối viên, kết quả /run, câu hỏi): "markdown" = markdown → HTML Telegram (đậm/nghiêng/code/khối mã,
            # link thành chữ "nhãn (URL)", không <a>) — P0-10; "pre" = khung cũ (TRỌN trong <pre>, cắt cứng) để quay lại nhanh.
            "agent_render": "markdown",
            # Chữ agent dài (agent_render=markdown): đoạn văn/danh sách sau màn đầu (~500 ký tự) gập trong <blockquote expandable>.
            # Mặc định TẮT — chưa kiểm trên bot Telegram thật (docs/dev-notes/telegram.md).
            "expandable_details": False,
            # Tệp/ảnh với điều phối viên: ảnh (PNG/JPEG/GIF/WebP ≤ 5 MB, ≤ 4/tin — cùng giới hạn TUI) + tệp VĂN BẢN người gửi;
            # tệp điều phối viên đánh dấu `[[file: …]]` trong trả lời → gửi thành document (chỉ trong cwd hội thoại)
            "document_max_bytes": 10485760,  # tệp văn bản/tài liệu người gửi tối đa (= trần cứng 10 MB ở manager.chat)
            "media_group_wait_s": 1.5,  # album (nhiều ảnh một lần) → gom thành MỘT tin cho điều phối viên
            "deliver_files": True,
            "deliver_max_bytes": 20971520,  # tệp gửi ra tối đa (Bot API cho tới 50 MB)
            "deliver_max_files": 5,
            "max_attempts": 5,
            "backoff_base_s": 2,
            "timeout_s": 15,
        },
    },
    # Log `logs/` (NFR-21): hub.log (daemon) / web.jsonl / mcp.jsonl xoay vòng theo dung lượng (an toàn trên Windows), daemon.out,
    # web.log, update.out, import-job.out xoay lúc tiến trình được bật; bản cũ (`*.log.N`, `*.out.N`, `*.jsonl.N`) quá max_age_days bị
    # xoá (0/null = chỉ giới hạn theo số bản). Kích thước/số bản có hiệu lực khi tiến trình khởi động lại; `level` + `levels`
    # ({logger: level}, chỉ `cfharness.*` + logs.LIB_LOGGERS) áp NGAY lúc chạy (L1, docs/dev-notes/plan-logging.md). Level tạm:
    # `cfharness logs level <logger> debug --for 30m`.
    "logs": {
        "max_bytes": 10 * 1024 * 1024,
        "backup_count": 5,
        "max_age_days": 30,
        "level": "info",
        "levels": {},
        "slow_rpc_ms": 2000,  # L2: lời gọi RPC chậm hơn → WARNING `rpc.slow` trong hub.log (0 = tắt)
    },
    # Đo hiệu năng (perf.py, docs/dev-notes/perf-monitor.md): web đo từng request (route, RPC, render) + header Server-Timing, trình duyệt
    # gửi beacon (tải trang, htmx, chuyển tab/luồng, SSE, long task); tổng hợp cuộn trong RAM → trang /perf, `cfharness perf`.
    "perf": {
        "enabled": True,  # tắt = web không đo/không nhận beacon (daemon vẫn đo RPC — gần như miễn phí)
        "slow_ms": 1500,  # request web chậm hơn → WARNING `http.slow` trong web.jsonl (0 = tắt)
        "window_min": 15,  # cửa sổ mặc định của bảng "chậm nhất" (tối đa 60 phút — dữ liệu chỉ ở RAM)
        "loop_lag_warn_ms": 250,  # event loop daemon bị chặn lâu hơn → WARNING `loop.lag` trong hub.log (0 = tắt; số đo vẫn lên /perf)
        # event loop daemon đứng LÂU hơn (giây) → thread watchdog dump stack mọi thread vào logs/faults.log NGAY LÚC đang đứng
        # (loop_watchdog.py; Windows không có SIGUSR1/`daemon dump-stacks`). 0 = tắt
        "loop_stall_dump_s": 15,
    },
    "recovery": {
        "auto_resume": True,  # Q-09: daemon restart → dừng-và-resume tự động (trừ waiting_human)
        "pid_start_tolerance_s": 5,
        # tự resume run ad-hoc kết thúc vì lỗi tạm thời (crashed/timed_out/rate_limited/mạng) — auto_resume.py.
        # Trần số lần dùng CHUNG với resume sau daemon restart (interrupted)
        "auto_resume_enabled": True,
        "auto_resume_kinds": ["adhoc"],
        "auto_resume_max_attempts": 3,
        # quá giờ (timed_out) thường do việc quá lớn → tự resume tối đa N lượt vì timeout trong chuỗi (≤ trần chung), 0 = không bao giờ
        "auto_resume_timeout_max_attempts": 1,
        "auto_resume_backoff_s": 30,
        "auto_resume_backoff_max_s": 900,
    },
    # M1 luồng A — MCP bên thứ ba: do claude quản lý theo tài khoản, hub chỉ liệt kê (plan-mcp-claude-native PR7). Khoá cũ
    # `mcp.oauth_proxy.*` + `mcp_client.oauth_callback_port` (gỡ v0.2.28), `mcp.probe_timeout_s` (gỡ v0.2.32), `mcp.audit_ignore_servers`
    # (gỡ PR7 — hết audit `tool.write` theo annotations): config.yaml cũ còn các khoá này vẫn đọc bình thường (khoá lạ được bỏ qua).
    "mcp": {},
    "secrets": {
        # `${VAR}` không có trong secret store thì lấy biến môi trường của daemon (tương thích ~/.claude.json)
        "env_fallback": True,
    },
    # Web public qua tunnel TLS (docs/dev-notes/web-public.md). Nhánh `web` ∈ integrity.SECURITY_KEYS; `config.set` chỉ người;
    # KHÔNG có trong danh mục Cài đặt của web (settings_schema). Bind vẫn loopback — tunnel (cloudflared/tailscale) proxy về 127.0.0.1.
    # Studio nhiều người qua cổng (plan-studio-portal S6, studio/permissions.py) — chỉ có tác dụng khi `web.login_mode=portal`.
    # assigner_first_s: câu hỏi của agent — người giao việc được trả lời trước trong khoảng này, sau đó ai có `answer_questions`.
    "studio": {"assigner_first_s": 900},
    "web": {
        "public_origin": None,  # vd "https://an.example.com" — chỉ https, không path; null = chỉ dùng trên máy này
        # cổng cố định của web hub này (`cfharness web --json --ensure`, app desktop); null = 8765 cho home mặc định, hub khác
        # cổng riêng tất định theo hub (web/desktop.py — tránh hai hub cùng cổng)
        "port": None,
        "display_name": None,  # tên hiển thị của hub (app desktop, ≤ 60 ký tự một dòng); null = tên thư mục HUB_HOME
        "session_max_age_s": 12 * 3600,  # tuổi tối đa của phiên web (giây)
        "session_idle_s": 3600,  # phiên không thao tác quá N giây → đăng nhập lại (polling/SSE không gia hạn)
        # header IP thật của client — CHỈ đọc khi có public_origin VÀ request tới từ loopback (tunnel chạy trên máy này)
        "client_ip_header": "x-forwarded-for",  # x-forwarded-for (phần tử CUỐI) | cf-connecting-ip | none
        # chống dò mã TOTP: theo IP + toàn cục (mọi IP) + trần theo ngày
        "login": {"ip_max_failures": 5, "global_max_failures": 10, "window_s": 900, "lockout_s": 900,
                  "day_max_failures": 50, "day_lockout_s": 86400},
        # "Tin cậy thiết bị này" khi đăng nhập TOTP (web/devices.py): CHỈ trên host public https; hạn TUYỆT ĐỐI (1..90 ngày);
        # tối đa N thiết bị (1..20); token xoay mỗi lần dùng, token cũ còn hợp lệ rotate_grace_s (0..300). `allow_port`: bật cả khi
        # public_origin có cổng ≠ 443 (Funnel nhiều hub cùng host — cookie không tách cổng nên mặc định tắt). Đổi → khởi động lại web.
        "trusted_devices": {"enabled": True, "ttl_days": 30, "max_devices": 5, "rotate_grace_s": 60, "allow_port": False},
        # plan-studio-portal S2 (docs/dev-notes/studio-s2.md): `portal` = host public chỉ vào bằng token handoff của cổng đăng nhập
        # (`POST /login/portal`); TOTP/`/enroll`/thiết bị tin cậy tắt; `cfharness.localhost` + link một lần CLI giữ nguyên. Admind đặt
        # lúc tạo Studio; đổi chế độ → khởi động lại web. `pubkey` = khoá CÔNG KHAI Ed25519 (32 byte base64url) của hệ, `origin` =
        # https://hub.<zone>, `realm` = mã hệ (iss của token).
        "login_mode": "local",
        "portal": {"pubkey": None, "origin": None, "realm": None},
    },
    # M1 luồng A — MCP server của hub (FR-MS-*)
    "mcp_server": {
        "http_port": MCP_HTTP_DEFAULT_PORT,  # Streamable HTTP chỉ bind 127.0.0.1 (Q-11, NFR-14); khác cổng web 8765
        "max_wait_s": 25,  # FR-MS-03: không giữ kết nối quá 25 s
        "max_events_per_call": 200,
    },
    # M7 MGR-CORE — điều phối viên (manager/): hội thoại liên tục + nhịp heartbeat
    "manager": {
        "heartbeat": True,  # tắt = chỉ chạy khi người nhắn / `manager tick`
        "tick_interval_s": 1800,  # tick định kỳ dự phòng (chỉ chạy khi có việc đáng xử lý)
        "check_s": 10,  # chu kỳ vòng nền kiểm sự kiện gom được
        "event_debounce_s": 45,  # gom sự kiện trong cửa sổ này rồi mới tick (một tick cho nhiều sự kiện)
        # tick định kỳ (không sự kiện, không ép) bỏ qua `no_change` khi việc mở y hệt lần tick gần nhất đã chạy (dấu vân tay id+trạng thái+updated_at)
        "skip_unchanged_ticks": True,
        "periodic_max_unchanged_s": 14400,  # van an toàn: lần tick đã chạy cũ hơn N giây → vẫn tick dù không đổi (0 = không bao giờ bỏ vì không đổi)
        # task người giao xong → hub TỰ gửi báo cáo (Đã làm / Còn mở / Cần bạn) về hội thoại đã giao việc, không chờ điều phối viên
        # quyết có notify_owner hay không (task_report.py). Tắt = như cũ: chỉ điều phối viên báo.
        "auto_report_tasks": True,
        # plan-reply-ux P2: báo cáo việc xong = thẻ kết quả ngắn + tài liệu `reports/` trong workspace hội thoại (manager/reports.py)
        "report": {
            "card_max_chars": 900,  # trần thẻ kết quả hub gửi người (task_report.owner_report); phần vượt chỉ ở tài liệu
            "summary_max_chars": 4000,  # trần `tasks.result_summary` (A3); bản đầy đủ ở tài liệu / kết quả run (0 = không cắt)
            # P3 (A4/A5): cổng notify_owner của điều phối viên + trả lời cuối quá dài (manager/notify_gate.py, ManagerService)
            "notify_max_chars": 800,  # notify_owner dài hơn → đoạn đầu + tài liệu reports/ (tool nhận `stored_as_document`; 0 = tắt)
            "reply_max_chars": 3000,  # trả lời cuối lượt chat web/cli dài hơn → đoạn đầu + tài liệu (0 = tắt)
            "reply_max_chars_chat": 2500,  # như trên cho Telegram/Slack
            "dedup_window_s": 1800,  # hub đã gửi thẻ kết quả của task trong ngần này giây → chỉ nhận "Đính chính:" ngắn
            "collapse_chars": 4000,  # web: trả lời/notify dài hơn → thu gọn + "Xem đầy đủ" (không áp cho tin chỉ là một khối mã; 0 = tắt)
        },
        "approval_wait_min": 2,  # approval chờ người lâu hơn N phút → sự kiện cho tick (điều phối viên xin phép người bằng nút)
        "crash_repeat": 2,  # run crashed/failed lặp ≥ N lần/giờ cùng agent → sự kiện
        "max_pending_events": 40,  # trần sự kiện đưa vào một prompt tick (cũ hơn bị gộp đếm)
        "tick_budget_usd": None,  # trần chi phí mỗi run tick (null = không giới hạn)
        "chat_budget_usd": None,  # trần mỗi run hội thoại (null = theo limits của agent)
        # cost-guardrails: trần NGÀY riêng của điều phối viên (mọi run của agent manager: chat/tick/lịch…), áp CÙNG limits của agent.
        # CHỈ người (config.set ∈ HUMAN_ONLY, nhánh `manager` kiểm toàn vẹn). null = không trần riêng.
        "budget_usd_per_day": None,
        "rotate_after_turns": 80,  # sau N lượt cùng session → session mới (mang theo tóm tắt), ngoài autocompact của CLI
        # xoay session sớm (ManagerService.rotate_reason): resume nạp lại cả lịch sử, cache nguội = trả giá ghi cache cho cả khối
        "rotate_session_cost_usd": 3.0,  # chi phí luỹ kế session ≥ N $ → session mới (0 = tắt)
        "rotate_context_tokens": 40000,  # ngữ cảnh ước lượng ≥ N token = session "lớn": tick/lịch luôn xoay; chat xoay khi đã nghỉ lâu
        "rotate_idle_s": 3600,  # nghỉ ≥ N giây (cache prompt nguội) + session lớn → session mới (0 = tắt)
        # MGR-6: trần tần suất thao tác của manager (nhánh config được kiểm toàn vẹn; ngân sách/model/effort kẹp theo learn policy config_bounds)
        # null = không giới hạn (mặc định); người đặt số trong Cài đặt nếu muốn hãm điều phối viên
        "max_agents_created_per_day": None,
        "max_tasks_per_hour": None,
        "max_runs_per_hour": None,
        "max_system_ops_per_hour": None,  # tạm dừng/bật lại/khởi động lại job launchd/Task Scheduler của hệ thống đã đăng ký
        # §9 M7-core.md: khung quyền của điều phối viên (CHỈ người: config.set ∈ HUMAN_ONLY, nhánh `manager` kiểm toàn vẹn).
        # profile strict = Read/Grep/Glob (như MGR-8); hermes = Bash/Read/Write/Edit/Grep/Glob/TodoWrite + Web + MCP trusted (chỉ đọc),
        # VẪN dưới hook guard + sandbox OS + approval. null = theo profile. `cfharness manager capabilities show|set`.
        # connectors: connector claude.ai cho phép (cần guard bật) — manager/connectors.py. Khoá `mcp` cũ bỏ (PR7: mọi MCP của tài khoản)
        "capabilities": {"profile": "strict", "tools": None, "web": None, "connectors": None},
        # WEB-1: WebFetch của điều phối viên — `any` = mọi domain công khai (vẫn chặn SSRF + guard.web.deny_domains);
        # `allowlist` = chỉ guard.web.allow_domains (+ host người đã "luôn cho phép"), ngoài danh sách → giữ chờ người duyệt
        "web_domains": "any",
        # Windows (không sandbox OS): khung rộng (hermes) bị từ chối/hạ về strict trừ khi NGƯỜI đặt true — manager/sandbox_gate.py
        "allow_hermes_without_sandbox": False,
        # lệnh trực tiếp `@agent` / `@team` trong ô chat điều phối (manager/direct.py): enabled = phân tích token `@` ở đầu tin của người;
        # note_to_manager = lượt chat kế của điều phối viên nhận khối tóm tắt lệnh trực tiếp + kết quả (không tốn lượt riêng)
        "direct": {"enabled": True, "note_to_manager": True},
        # plan-reply-ux D1 (manager/turn_errors.py): lượt chat hỏng vì hạn mức / đăng nhập / mạng → tin tiếng Việt + tự chạy lại câu hỏi
        # MỘT lần khi Claude dùng được lại (không chạy nếu người đã gửi tin mới). network_delay_s = chờ trước khi thử lại lỗi mạng;
        # fallback_s = hẹn dự phòng cho hạn mức khi không biết giờ reset
        "turn_retry": {"enabled": True, "network_delay_s": 60, "fallback_s": 900, "auth_probe_s": 300},
    },
    # M3 — team & điều phối (FR-TK-*, FR-RT-12/16, FR-OB-03)
    # team: số task chạy cùng lúc mặc định của thành viên mới (khi không nêu max_in_progress). Hai task cùng khoá repo vẫn không chạy cùng lúc
    "teams": {"default_max_in_progress": 2},
    "tasks": {
        "tick_s": 5,  # FR-TK-06: chu kỳ tick dispatcher (ngoài tick theo sự kiện)
        "lease_ttl_s": 120,  # không heartbeat quá TTL + tiến trình chết → crashed
        "heartbeat_write_s": 5,  # ghi heartbeat vào DB tối đa mỗi N giây
        "failure_limit": 2,  # task không thuộc team (team dùng policies.failure_limit)
        "require_completion_call": False,  # True: kết thúc mà không gọi task_complete/task_block → protocol_violation
        "hub_self_mcp": True,  # FR-MS-08: thêm MCP hub-self vào run của task
        "rate_limit_backoff_s": 30,  # FR-RT-16: 30 s nhân đôi…
        "rate_limit_backoff_max_s": 600,  # …tới 10 phút (chỉ khi KHÔNG biết thời điểm reset)
        "rate_limit_reset_jitter_s": 30,  # biết resetsAt → thử lại lúc reset + ngẫu nhiên 5..N giây (tránh dồn cục)
        "rate_limit_reset_max_s": 691200,  # resetsAt xa hơn 8 ngày → không tin, dùng backoff
        "max_subtasks": None,  # null = không giới hạn
        "review_budget_usd": None,  # trần chi phí run review (null = như run thường)
        # cost-guardrails: run task `interrupted` (daemon dừng) được requeue không tính lỗi; quá N lần LIÊN TIẾP → task blocked
        # + event task.requeue_exhausted (0 = không giới hạn, như trước)
        "max_interrupted_requeues": 5,
        # run làm việc của task chạm giới hạn thời gian (timed_out) → false: task `blocked` ngay (việc có thể quá lớn — chia nhỏ /
        # tăng giới hạn rồi unblock), không retry như lỗi tạm thời; true: hành vi cũ (retry --resume, tính circuit breaker)
        "retry_timed_out": False,
        # plan-reply-ux D3 (dispatch/stuck.py): task mở/blocked không đổi quá N giờ và không có run sống → event `task.stale` cho điều
        # phối viên (KHÔNG tự huỷ); quét mỗi stale_check_s giây. 0 = tắt bộ dò
        "stale_after_h": 24,
        "stale_check_s": 600,
    },
    "ratelimit": {
        "throttle_utilization": 0.9,  # FR-RT-16: ≥ 90% → giảm đồng thời
        "throttle_concurrency": 1,
    },
    "budget": {
        "hub_usd_per_day": None,  # FR-OB-03: ngân sách ngày toàn hub (null = không giới hạn)
        "warn_pct": 80,  # cảnh báo budget.warning
    },
    # M4-A — lõi học (FR-LN-*). Công tắc học, config_bounds, rate là CHÍNH SÁCH AN TOÀN → `policy/learning.yaml`
    # (cfharness learn policy …), KHÔNG ở đây.
    "learning": {
        "review_budget_usd": None,  # FR-LN-03 phần khám phá của --max-budget-usd review fork (null = không trần riêng, như run thường)
        # fork nạp lại TOÀN BỘ ngữ cảnh session gốc ở lượt API đầu (ghi cache): trần thật = review_budget_usd + token ngữ cảnh lần
        # cuối của session × giá dưới đây, chặn trên ở review_budget_max_usd (null = không chặn trên)
        "review_reload_usd_per_mtok": 10.0,  # giá ghi cache ước tính ($/1M token; Opus ghi cache 1 giờ = $10)
        "review_budget_max_usd": None,
        "review_rate_limit_retries": 5,  # review kết thúc rate_limited → xếp lại (Signal giữ nguyên), tối đa N lần
        "review_retry_backoff_s": 300,  # backoff lần đầu sau rate_limited, nhân đôi mỗi lần (≤ 1 giờ)
        "review_budget_retries": 1,  # budget_exceeded khi CHƯA có proposal → thử lại N lần với trần review_budget_max_usd
        "review_model": "sonnet",  # null = cùng model với run gốc (giữ cache, A-12); model khác → review chạy trên DIGEST (không fork). Mặc định sonnet (2026-11-29): review của run opus là ~17% hạn mức tuần — digest sonnet rẻ hơn ~4 lần
        # digest (như auxiliary.background_review của Hermes): session nguồn có ngữ cảnh > N token → review KHÔNG fork (nạp lại cả
        # session rất đắt) mà chạy session mới với digest các tin gần nhất của session từ chỉ mục session_search (null = luôn fork)
        "review_digest_over_tokens": 150_000,
        "review_digest_chars": 40_000,  # cỡ digest (ký tự, tin mới nhất trước — mỗi tin ≤ 1.500 ký tự)
        # combined | skill | memory (prompt Hermes tương ứng) | graph (review job = MỘT lần trích xuất graph trên session nguồn, không fork —
        # learning/graph_extract.py; MEMORY.md/skill khi đó chỉ do tool `memory` của agent cập nhật)
        "review_scope": "combined",
        # graph memory PR write (docs/dev-notes/graph-memory.md): MỘT lần trích xuất LLM có cấu trúc / kết thúc session, PreCompact, xoay session
        # điều phối viên. Chỉ đọc lượt người + câu trả lời agent (không output tool/web). Ghi qua pipeline (graph_write, created_by=review).
        "graph_extract": True,
        "graph_extract_model": "haiku",
        "graph_extract_budget_usd": None,  # --max-budget-usd mỗi lần (null = không trần)
        "graph_extract_max_per_agent_per_day": None,  # null/0 = không giới hạn
        "graph_extract_daily_usd_per_agent": None,  # tổng chi phí trích xuất / agent / ngày (null/0 = không trần)
        "graph_extract_debounce_s": 30,  # run kết thúc → chờ N giây (resume ngay thì gộp vào lần sau); PreCompact/xoay session: ngay
        "graph_extract_min_chars": 200,  # hội thoại mới ngắn hơn → chưa trích (để dồn)
        "graph_extract_max_chars": 30_000,  # cửa sổ tin mới nhất đưa vào một lần (phần cũ hơn bị bỏ)
        "graph_extract_max_facts": 30,
        "graph_extract_timeout_s": 180,
        "graph_extract_binary": None,  # null = runtime của hub (runtime.claude.binary)
        # on_memory_write (learning/graph_mirror.py): mục MEMORY.md/USER.md/team memory.md mới → fact graph cùng tầng (một lần gọi LLM,
        # chung trần graph_extract_*); mục mất → đóng hiệu lực fact của nó (không LLM). Vòng nền bắt rollback/sửa tay/file có từ trước.
        "graph_mirror_memory": True,
        "graph_mirror_debounce_s": 20,
        "graph_mirror_interval_s": 300,
        "review_debounce_s": 10,  # gom tín hiệu: review chạy ≥ N giây sau Signal cuối (newest-wins)
        "review_max_per_agent_per_day": None,  # null/0 = không giới hạn
        "review_timeout_s": 600,
        "trigger_turns": 10,  # FR-LN-02: số turn người kể từ lần review gần nhất
        "trigger_tool_rounds": 10,  # FR-LN-02: số vòng tool
        "high_signals": ["correction", "reject", "edit_output"],
        "auto_apply_max_chars": 800,  # Q-03 ngưỡng đường nhanh L1
        "auto_apply_max_items": 1,
        "limits": {"memory_chars": 2200, "user_chars": 1375, "team_memory_chars": 2200, "skill_chars": 100_000, "skill_desc_chars": 60,
                   "memory_entry_chars": 600, "graph_fact_chars": 500},  # graph_fact_chars: trần MỘT fact graph (không có trần tổng)  # memory_entry_chars: trần một mục memory do học ghi (một fact, không phải cả đoạn)
        "repeat_pattern_n": 3,  # FR-LN-01: n-gram tool + số run tối thiểu
        "repeat_pattern_window_runs": 20,
        "failure_min_runs": 2,
        "knowledge_tools": True,  # thêm hub-self (skill_view) vào run khi agent có skill (FR-RT-10)
        # tool `memory` (kiểu Hermes): agent ghi MEMORY.md/USER.md tầng agent ngay trong session, qua pipeline (guard, ledger);
        # bật → mọi run (khi knowledge_tools bật) có hub-self kể cả agent chưa có skill
        "agent_memory_tool": True,
        "tick_s": 15,  # vòng nền: review đến hạn, proposal hoãn đến hạn
        "snapshot_keep": 20,
        "cache_warn_hash_changes_per_day": 3,  # FR-OB-04
        # M5-A — tầng team/global/USER (FR-LN-11/14/16, Q-22)
        "canary_runs": 5,  # cửa sổ canary: N run làm việc của agent canary…
        "canary_hours": 24,  # …hoặc N giờ, cái nào tới trước (Q-22)
        "canary_regression": {"threshold_pct": 100, "min_events": 2, "cost_threshold_pct": 100, "min_runs_cost": 3, "baseline_days": 7},
        "tier_eval_sample": 3,  # eval trước áp dụng: golden task của mọi agent bị ảnh hưởng; nhiều hơn N → mẫu N agent (≥ 3, gồm agent khởi nguồn)
        "user_profile_mode": "shadow",  # USER dùng chung không canary theo agent được: eval (shadow) → áp dụng cho mọi agent + theo dõi
        "steer_correction_regex": r"(?i)(\bđừng\b|\bsai\s+rồi\b|\bkhông\s+phải\b|\bkhông\s+đúng\b|\bsửa\s+lại\b|\bdon'?t\b|\bdo\s+not\b|\bstop\s+doing\b|\bwrong\b|\bthat'?s\s+not\b|\bnot\s+what\s+i\b|\binstead\b)",
    },
    # Graph memory — đọc (knowledge/graph/retrieval.py, provider.py; docs/dev-notes/graph-memory.md)
    "graph_memory": {
        "recall": {
            "enabled": True,  # tắt → không chèn recall, tool memory_recall trả lỗi
            "prefetch": True,  # top-k fact vào TIN USER ĐẦU của session mới (không bao giờ system prompt; không run review/eval/curator)
            "top_k": 8,
            "max_chars": 2000,  # trần khối recall (ký tự)
            "hops": 1,  # mở rộng 1–2 bước quanh thực thể của hit đầu
            "half_life_days": 90,  # suy giảm theo tuổi fact (giảm hạng, sàn 0.3 — không xoá)
            "min_score": 0.05,
            "prefetch_mirrored": False,  # fact mirror từ file memory (đã có trong system prompt) không chèn lại vào tin đầu; memory_recall vẫn thấy
            "weights": None,  # null = mặc định retrieval.WEIGHTS {fts 1.0, vector 1.5, entity 0.8, expand 0.5}; dict → ghi đè từng kênh
        },
        "vector": {
            "enabled": "auto",  # auto = dùng khi cài extra cfharness[vector] (fastembed + sqlite-vec); false = chỉ FTS5
            "model": "BAAI/bge-m3",  # dense 1024-d; đổi model/phiên bản → chỉ mục lại
            "batch": 32,  # số fact mỗi lô embed nền
            "interval_s": 60,  # nhịp quét fact mới chưa có vector
            "query_timeout_s": 3.0,  # trần thời gian embed câu hỏi lúc prefetch (quá → chỉ FTS5)
            "max_scan": 5000,  # không có sqlite-vec: cosine Python trên ≤ N vector mới nhất
            "min_sim": 0.4,  # kênh vector chỉ giữ hit cosine ≥ ngưỡng (đo trên bge-m3 — đổi model thì đo lại)
            "sim_margin": 0.15,  # … và ≥ cosine tốt nhất − margin
            "threads": None,
            "entity_match": 0.92,  # cosine tên thực thể ≥ ngưỡng → coi là cùng thực thể khi ghi (resolve.set_embed_matcher); chỉ khi model đã nạp
        },
        # PR quality (learning/graph_quality.py): độ tin cậy theo KẾT QUẢ run (không theo độ phổ biến) — chốt ở vòng nền learning_ops
        "quality": {
            "confidence_up": 0.03,  # fact được đưa cho run completed (không correction / không bị tự rollback) sau settle_h giờ
            "confidence_down": 0.1,  # run có thay đổi bị tự rollback / trong cửa sổ hồi quy bị rollback / có correction
            "confidence_min": 0.05,
            "confidence_max": 0.95,
            "settle_h": 6,  # chờ N giờ sau khi run kết thúc mới tính "thành công" (để correction/rollback kịp đến)
            "lookback_days": 14,  # lượt dùng cũ hơn không còn được chốt/lật
            "settle_interval_s": 300,
        },
        # consolidation (vòng nền): gộp thực thể trùng + fact gần trùng (đóng hiệu lực + liên kết thay thế), qua pipeline created_by=curator
        "consolidate": {"enabled": True, "interval_h": 24, "fact_jaccard": 0.8, "fact_cosine": 0.95, "max_ops": 150},
    },
    # M4-B — đánh giá & vận hành học (FR-LN-08/10/13/17)
    "eval": {
        "enabled": True,  # tắt → gate trả deferred_no_eval (L3 hoãn), post-apply gắn unevaluated
        "samples": 2,  # FR-LN-10: mỗi golden task chạy N lần, lấy trung bình
        "drop_threshold": 0.10,  # tụt > 10% điểm trung bình → eval_failed / rollback
        "budget_usd": None,  # eval_budget_usd (null = không trần): trần chi phí MỘT lần gate (mọi run eval + judge); agent ghi đè bằng agents.learning.eval_budget_usd
        "run_budget_usd": None,  # --max-budget-usd mỗi run eval (null = không trần)
        "run_timeout_s": 600,
        "baseline_cache_h": 24,  # dùng lại điểm baseline cùng dấu vân tay cấu hình+tri thức trong N giờ
        "min_score_abs": 0.5,  # post-apply không dựng được mốc trước: đạt nếu điểm ≥ ngưỡng này
        "batch_enabled": True,  # L1: eval theo lô hằng ngày
        "batch_time": "03:00",  # giờ máy
        "batch_lookback_days": 2,
        "suggest_every_h": 24,  # gợi ý golden task cho agent chưa có (không lặp quá dày)
        # tự đề xuất golden từ task done mà người không sửa/hoàn tác (docs/dev-notes/golden-suggestions.md) — người duyệt một chạm
        "golden_suggest": {"enabled": True, "every_min": 60, "min_age_h": 6, "lookback_days": 14, "max_open_per_agent": 3, "max_per_scan": 10,
                           "min_prompt_chars": 20, "min_result_chars": 20},
        "keep_tmp": False,  # giữ bản sao home tạm (gỡ lỗi)
        "ops_tick_s": 30,  # chu kỳ vòng nền M4-B (digest/curator/eval lô/hồi quy)
        "judge": {"model": "haiku", "budget_usd": None, "timeout_s": 180, "binary": None},  # LLM judge (null binary = runtime.claude.binary)
        "regression": {  # FR-LN-17
            "watch_runs": 10,
            "baseline_days": 7,
            "threshold_pct": 50,  # +50% so với mốc …
            "min_events": 2,  # … và tối thiểu 2 sự kiện trong cửa sổ
            "cost_threshold_pct": 50,  # so trung vị chi phí/run (bỏ run huỷ)
            "min_runs_cost": 5,
            "unevaluated_factor": 0.5,  # entry không có golden task: ngưỡng correction/failure chặt hơn (không áp cho chi phí)
            "track_days": 14,
            "full_check_min": 30,
        },
    },
    "curator": {  # FR-LN-08 pha 1 (tất định)
        "enabled": True,
        "interval_days": 7,
        "min_idle_min": 30,
        "stale_after_days": 14,
        "archive_after_days": 30,
    },
    "digest": {  # FR-LN-13, Q-18
        "enabled": True,
        "schedule": "08:00",  # giờ máy
        "default_period_h": 24,
        "send_empty": False,  # kỳ không có gì → lưu nhưng không gửi Slack
    },
    # M5-B — curator liên agent (FR-LN-12) + curator pha 2 LLM (FR-LN-09); chạy nền khi hub rảnh, có ngân sách riêng
    "curation": {
        "enabled": True,  # vòng nền (pha liên agent tất định mặc định bật; pha 2 LLM bật riêng)
        "tick_s": 300,
        "min_idle_min": 30,  # chỉ chạy khi không run nào đang chạy ≥ N phút
        "daily_budget_usd": None,  # trần chi phí LLM của curation mỗi ngày (giờ máy; null = không trần)
        "run_budget_usd": None,  # --max-budget-usd mỗi run curator (null = không trần)
        "model": "haiku",
        "timeout_s": 600,
        "binary": None,  # null = runtime.claude.binary (gộp LLM liên agent gọi `claude -p --json-schema`)
        "cross_agent": {
            "enabled": True,
            "interval_h": 24,
            "threshold": 0.5,  # điểm tương tự tối thiểu (0..1) giữa skill của 2 agent khác nhau
            "min_agents": 2,
            "llm_merge": False,  # True: gộp nội dung bằng LLM (tuỳ chọn) thay vì gộp tất định
            "max_promotions_per_run": 3,
        },
        "phase2": {
            "enabled": False,  # FR-LN-09: "bật bằng setting"
            "interval_days": 7,
            "min_skills": 2,
            "max_candidates": 80,
        },
    },
    # Connector claude.ai tự động (docs/dev-notes/manager-connectors.md): run làm việc của agent CHƯA đặt connector riêng tự nạp
    # MỌI connector tài khoản `claude /login` của user OS đã Connect (Google Drive, Gmail…) — agent ghi bằng tài khoản thật. BẬT mặc
    # định từ v0.2.26 (chủ repo chốt 2026-11-20); chỉ có tác dụng khi user OS có phiên /login. Tắt: `config set connectors.auto false`
    "connectors": {"auto": True},
    # Khối system prompt do hub chèn (prompt.py). `workspace_rules`: rule chung về workspace/git (worktree hub cấp vs checkout chính) cho
    # MỌI run có workspace ghi — SOUL là bản sao theo máy nên rule chung phải nằm trong code (docs/dev-notes/workspace-parallel.md §C)
    "prompt": {"workspace_rules": True},
    # M5-B — FR-OB-07: OpenTelemetry (opt-in, tắt mặc định). Chỉ metadata; không input/output tool MCP, không secret.
    "telemetry": {
        "otel": {
            "enabled": False,
            "exporter": "otlp_http",  # otlp_http | file
            "endpoint": "http://127.0.0.1:4318",  # OTLP/HTTP JSON → <endpoint>/v1/traces
            "headers": {},  # giá trị có thể là ${SECRET_NAME}
            "file": None,  # exporter=file: đường dẫn JSONL (mặc định HUB_HOME/logs/otel.jsonl)
            "service_name": "cfharness",
            "include_payloads": False,  # True: kèm input đã che của tool BUILT-IN (không bao giờ tool mcp__*)
            "batch_size": 64,
            "flush_s": 2.0,
            "timeout_s": 5.0,
            "circuit_s": 60.0,  # endpoint lỗi → bỏ qua gửi trong N giây (span bị bỏ, đếm dropped) rồi mới thử lại; 0 = tắt
        },
    },
    # Lịch chạy tự động (schedules/, docs/dev-notes/schedules.md). Nhánh được kiểm toàn vẹn (trần của điều phối viên).
    "schedules": {
        "enabled": True,  # tắt = vòng nền không bắn lịch nào (lịch vẫn giữ)
        "tick_s": 15,  # chu kỳ vòng nền
        "catchup_grace_s": 3600,  # daemon tắt/máy ngủ: chạy bù MỘT lần nếu mốc gần nhất trễ ≤ N giây, còn lại bỏ (`skipped: missed`)
        "max_failures": 3,  # lỗi liên tiếp ≥ N → tự tạm dừng + báo người
        "default_budget_usd": None,  # trần mỗi lượt khi lịch không đặt budget_usd (null = không trần)
        "prompt_max_chars": None,  # null = không giới hạn
        # trần của ĐIỀU PHỐI VIÊN (chỉ người đổi): số lịch đang bật, khoảng tối thiểu giữa 2 lượt, chạy-ngay/giờ, $/ngày ước tính
        # (null = learn policy config_bounds.budget_usd_per_day)
        # null = không giới hạn (mặc định)
        "manager_max_active": None,
        "min_interval_s": None,
        "manager_run_now_per_hour": None,
        "manager_daily_budget_usd": None,
        # ước tính $/ngày của lịch = số lượt/ngày × chi phí THẬT trung bình ≤ N lượt gần nhất (cần ≥ estimate_min_fires lượt có
        # cost_usd); chưa đủ lịch sử → dùng budget_usd (trần) như trước
        "estimate_recent_fires": 10,
        "estimate_min_fires": 3,
    },
    # Sao lưu HUB_HOME (backup.py, docs/dev-notes/backup.md). Bật mặc định hằng ngày: ledger/audit/tri thức nằm trên MỘT file SQLite
    # giữ vĩnh viễn — một bản/ngày (nén, bỏ runs/checkpoints/logs/secrets) rẻ hơn nhiều so với mất dữ liệu. "off" = tắt lịch.
    # L4 (docs/dev-notes/plan-logging.md §4 A6, audit_chain.py): chuỗi băm audit_log. Nhánh ∈ integrity.SECURITY_KEYS.
    "audit": {
        "anchor_interval_s": 3600,  # neo (last_id, row_hash) vào HUB_HOME/audit-anchors.jsonl (+ metadata admin) mỗi chừng này giây + khi dừng
        "anchor_notify": False,  # Q4: gửi bản neo vào Telegram/Slack (event audit.anchored) — tắt mặc định
        "verify_on_start_rows": 1000,  # daemon khởi động kiểm chừng này dòng audit cuối + bản neo (0 = không kiểm)
        # §A.2 (plan-parallel-perf-mcp-accounts): `audit verify` mặc định tăng dần; kiểm CẢ bảng ở nền mỗi chừng này giây (0 = tắt)
        "full_verify_interval_s": 86400,
        "full_verify_check_s": 600,  # nhịp xét "đến hạn chưa" của vòng kiểm cả bảng
        "verify_cache_s": 60,  # kết quả kiểm tăng dần được nhớ chừng này giây khi audit_log không có dòng mới (0 = không nhớ)
        # L5 (A9, Q3): 0 = giữ audit vĩnh viễn trong DB (mặc định). N > 0 = dồn dòng của các THÁNG đã trọn trước (bây giờ − N ngày) ra
        # HUB_HOME/audit-archive/<yyyy-mm>.jsonl.gz (0600, giữ chuỗi băm, có MANIFEST.json) rồi mới xoá khỏi DB (audit_archive.py)
        "archive_after_days": 0,
        "archive_tick_s": 3600,
    },
    # L5 (A8, audit_watch.py): cảnh báo theo mẫu audit → event audit.alert (Telegram nhóm bảo mật / Slack). Nhánh ∈ integrity.SECURITY_KEYS.
    "audit_watch": {
        "enabled": True,
        "denied_burst": {"enabled": True, "threshold": 5, "window_s": 600},
        "login_fail_burst": {"enabled": True, "threshold": 5, "window_s": 900},
        "security_change": {"enabled": True, "window_s": 600},
        "secret_access": {"enabled": True, "hours": None, "window_s": 600},  # vd "08:00-19:00" (giờ máy); null = tắt luật này
        "new_principal": {"enabled": True, "window_s": 600, "max_seen": 1000,
                          "ignore_prefixes": ["hub:", "agent:", "manager:", "anon:", "web:sess_", "web:anon"]},
        "mass_read": {"enabled": True, "threshold": 30, "window_s": 600},
        "tamper": {"enabled": True, "window_s": 3600},
    },
    "backup": {
        "schedule": "daily 03:30",  # cú pháp schedules/cron.py; máy ngủ lúc đó → chạy bù một lần ở nhịp kế tiếp
        "keep": 7,  # số bản manual+auto giữ lại
        "keep_safety": 3,  # số bản pre-update+pre-restore giữ lại (bản update --rollback cần luôn được giữ)
        "before_update": True,  # update.start tạo bản pre-update trước khi cài (để tự quay về DB khi migration đã tăng)
        "compresslevel": 5,
        "tick_s": 60,
    },
    # §A.3 (plan-parallel-perf-mcp-accounts, db_maintenance.py): thu lại chỗ trống của hub.db khi RẢNH — incremental_vacuum theo lô;
    # DB cũ (auto_vacuum=NONE) → một lần VACUUM đầy đủ (chuyển sang INCREMENTAL) trong quiet_hours, tối đa mỗi full_interval_days.
    # Không chạy khi có run, đang sao lưu/xuất gói, hay trong backup_margin_min phút trước lượt sao lưu theo lịch.
    "db_maintenance": {
        "enabled": True,
        "check_s": 900,
        "idle_s": 1800,  # không có hoạt động run trong chừng này giây
        "min_free_mb": 64,
        "min_free_ratio": 0.1,  # chỉ cho VACUUM đầy đủ
        "full_interval_days": 7,
        "quiet_hours": "01:00-06:00",  # giờ máy, chỉ cho VACUUM đầy đủ; "" = mọi lúc
        "backup_margin_min": 30,
        "incremental_pages": 2048,
        "incremental_max_s": 30,
    },
    # Xuất/nhập hub (hub_transfer_web.py, web /hub-transfer): trần cỡ gói tải lên qua web (MB) — kiểm Content-Length trước khi nhận
    "transfer": {
        "max_upload_mb": 4096,
    },
    # Gói chẩn đoán (support_bundle.py, L7): trần tổng (MB, nội dung chưa nén) + trần mỗi file trong gói
    "support": {
        "max_mb": 200,
        "max_file_mb": 50,
    },
    # Tổng quan máy (admin_overview.py, docs/dev-notes/admin-overview.md): mỗi hub xuất bản tóm tắt CHỈ SỐ LIỆU ra thư mục chung để
    # người quản trị xem mọi hub trên máy. Chỉ người đặt (`config.set` ∈ HUMAN_ONLY; nhánh ∈ integrity.SECURITY_KEYS).
    "admin_export": {
        "enabled": False,
        "interval_s": 60,  # 10..3600
        "dir": "/Users/Shared/cfharness/status",  # admin tạo sẵn (nhóm cfharness-admin); hub admin cũng ĐỌC thư mục này
        "group": "cfharness-admin",  # nhóm của file 0640; không có → giữ nhóm hiện có + cảnh báo
    },
    # Directory hub cho app desktop (admin_directory.py, C5 — docs/dev-notes/desktop-app.md): hub của ADMIN phát danh mục hub có origin công
    # khai ở `/.well-known/cfharness-directory?t=<token>`. Chỉ người đặt; nhánh ∈ integrity.SECURITY_KEYS.
    "admin_directory": {
        "name": None,  # tên danh mục (một dòng ≤ 60); null = "cfharness"
    },
    # Quản trị máy — cảnh báo + lịch sử ở hub của ADMIN (admin_watch.py, docs/dev-notes/admin-users.md). Chỉ có tác dụng khi daemon thuộc
    # nhóm cfharness-admin. Chỉ người đặt; nhánh ∈ integrity.SECURITY_KEYS.
    "admin_watch": {
        "enabled": True,
        "interval_s": 60,  # 15..3600 — nhịp đánh giá cảnh báo
        "approval_wait_s": 1800,  # approval chờ lâu hơn → cảnh báo approval_waiting_long (0 = tắt)
        "budget_warn_pct": 80,  # ≥ % ngân sách ngày → budget_80
        "sample_interval_s": 300,  # 60..86400 — mẫu lịch sử (bảng admin_samples)
        "history_days": 90,  # 1..365 — giữ lịch sử
    },
    # Hệ thống ngoài hub (systems/): app trong thư mục gốc + job launchd (macOS) / task Task Scheduler (Windows) của chúng — người đăng ký, điều phối viên tạm dừng/bật lại/khởi động lại
    "systems": {
        "roots": None,  # null = theo workspace.allowed_roots
        "launch_agents_dir": "~/Library/LaunchAgents",
        "launchctl": "/bin/launchctl",  # macOS
        "schtasks": "schtasks",  # Windows: ghi (/End, /Change /DISABLE|/ENABLE, /Run)
        "powershell": "powershell",  # Windows: đọc task (Get-ScheduledTask → JSON; mất gấp đôi timeout_s)
        "timeout_s": 15,  # mỗi lệnh launchctl / schtasks
        "log_tail_bytes": 6000,  # system_get: đuôi log stdout/stderr mỗi job (đã che secret)
    },
    # Xem / mở file agent đã thao tác qua web (docs/dev-notes/file-open.md). Nhánh `files` ∈ integrity.SECURITY_KEYS; `config.set` chỉ người.
    # Đổi qua web: NỚI LỎNG (thêm đuôi được mở, bớt mẫu bí mật, bật tải qua cloud, tăng trần) chỉ khi dùng web trên CHÍNH máy chạy hub.
    "files": {
        # đuôi được mở bằng app mặc định (danh sách CHO PHÉP); đuôi chương trình/script/HTML/Office có macro luôn bị từ chối
        "open_extensions": [
            ".txt", ".md", ".markdown", ".rst", ".log", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
            ".xml", ".diff", ".patch",
            ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".avif",
            ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".rtf", ".pages", ".numbers", ".key",
            ".mp3", ".wav", ".m4a", ".ogg", ".flac", ".mp4", ".mov", ".webm", ".mkv", ".avi",
            ".zip",
        ],
        # tên file (glob, không phân biệt hoa thường) coi là chứa bí mật → không xem/mở/tải qua web
        "secret_patterns": [
            ".env", ".env.*", ".netrc", "_netrc", ".npmrc", ".pypirc", ".git-credentials", ".pgpass",
            "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_*_sk",
            "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.kdbx", "*.ppk",
            "credentials", "credentials.json", "*secret.json", "*secrets.json", "*secret.yaml", "*secrets.yaml", "*secret.yml",
            "*secrets.yml", "*secret.toml", "*secrets.toml", "*secret.env", "*secrets.env",
        ],
        # ngoại lệ của secret_patterns (mẫu .env, khoá CÔNG KHAI)
        "secret_allow": [".env.example", ".env.sample", ".env.template", ".env.dist", ".env.default", ".env.defaults", "*.pub"],
        "cloud_download": True,  # cho tải file về khi dùng web qua link public (xem trong trình duyệt luôn được)
        "max_download_mb": 10,  # trần tải về / ảnh / PDF (1–50 MB)
    },
    # Trả lời dài của điều phối viên trên Telegram/Slack (plan-reply-ux B4, chat/manager_chat.py): `document` = MỘT tin (khối đầu) + bản đầy đủ
    # thành tệp `.md`; `split` = hành vi cũ (tới `MAX_CHUNKS` tin "i/n", quá nữa mới kèm tệp). Chỉ hình thức hiển thị (không thuộc SECURITY_KEYS).
    "chat": {
        "long_reply": "document",
    },
    # Tệp đính kèm gửi điều phối viên (web/Telegram/Slack) — docs/dev-notes/pdf-attachments.md. Hub luôn trích bản chữ `.txt` của PDF
    # (pypdf, tiến trình con có hạn giờ); PDF dài hơn `split_pages` trang còn được tách thành các phần `<tên>.p001-050.pdf`.
    "attachments": {
        "pdf": {
            "split": True,  # tắt = không tách phần (vẫn có bản chữ)
            "split_pages": 50,  # số trang mỗi phần; PDF nhiều hơn N trang mới tách (1..100 — Read đọc cả phần một lần)
            "max_parts": 20,  # số phần tối đa mỗi PDF (1..200); tự nới trang/phần (≤ 100) để phủ hết PDF; tổng các phần ≤ 48 MB
            # hạn giờ cứng trích PDF của MỘT tin (5..50 giây; các PDF trích song song) — dưới hạn 60 s của RPC web. Quá → giữ các
            # trang/phần đã trích xong, phần còn lại agent đọc từ bản gốc
            "timeout_s": 40,
        },
    },
    # Công cụ ngoài cho run `claude`. `poppler_path` = thư mục chứa `pdftoppm(.exe)` (poppler) — tool Read cần nó khi đọc PDF có
    # `pages`; đặt → thêm vào CUỐI PATH của mọi run + hub thôi nhắc agent "không truyền pages" (pdf_support.py). null = chỉ dò PATH.
    # Nhánh `tools` ∈ integrity.SECURITY_KEYS (đổi PATH của mọi run) — chỉ người đặt bằng `cfharness config set`.
    "tools": {
        "poppler_path": None,
        # Chuyển đổi Word/Excel/PowerPoint cho agent (tool hub-self `office_convert`, docs/dev-notes/office-convert.md): daemon gọi dịch vụ
        # dùng chung của máy (`cfharness office serve` trong phiên GUI). socket null = `<thư mục chung>/office/convert.sock`
        "office": {"enabled": True, "socket": None, "timeout_s": 180, "max_mb": 64},
    },
    # Thư mục dùng chung với "Không gian số" (docs/dev-notes/filehub.md) qua CỔNG CFHARNESS (filehub/lane/) — chế độ duy nhất từ H5 (đồng bộ
    # 2 chiều `tang-thu-sync-headless` đã bỏ; khoá cũ của nó trong config.yaml — sync_binary, local_parent, device_name, mode… — được bỏ qua).
    # Nhánh `filehub` ∈ integrity.SECURITY_KEYS — chỉ người đổi (CLI `cfharness filehub …`, thẻ Cài đặt).
    "filehub": {
        "enabled": False,  # `filehub lane setup` bật
        "server": None,  # URL web của Không gian số (vd https://thumucai.trungtamdhs.com) — chỉ để dựng link "Mở trên Không gian số"
        # [{name, root_id, ws_id, kind folder|workspace, mode: lane, server, aliases?}] — do `filehub lane setup|add` (đối soát) ghi.
        # Thư mục còn `mode: sync` / `local_path` (đồng bộ cũ) = CẦN CHUYỂN: khoá cổng cấp đúng gốc → tự chuyển; bản sao trên máy để nguyên.
        "folders": [],
        "extra_ignore": [],  # mẫu bỏ qua thêm (kiểu .gitignore) cho chiều đẩy lên — cộng vào mẫu sinh từ files.secret_patterns
        "lane": {
            # {<tên>: {url, hub_label, user, key_prefix, scope, expires_at, set_at}} — do `filehub lane setup` ghi; KHOÁ ở secret store
            # (`FILEHUB_LANE_<TÊN>`), không bao giờ ở đây
            "servers": {},
            "tree_max_bytes": 2147483648,  # phạm vi lớn hơn → chế độ tools (không dựng cây, agent dùng fs_* + fs_pull)
            "tree_max_files": 20000,
            "fetch_lazy_bytes": 52428800,  # tệp > 50 MB: tệp trống + ghi chú, agent gọi fs_pull khi cần
            "fetch_parallel": 8,
            # run trên CÙNG thư mục chung: mặc định chạy song song (mỗi run một cây làm việc, ghi bằng If-Match → 409 thành bản xung đột,
            # thay đổi của run khác về qua luồng sự kiện). true = khoá theo GỐC thư mục chung như trước (run sau chờ run trước xong)
            "serialize_runs": False,
            "push_quiet_s": 2.0,  # gộp: đẩy khi tệp yên ≥ 2 s
            "push_min_interval_s": 30,  # ≤ 1 phiên bản / 30 s / tệp (flush cuối run bỏ qua trần này)
            "final_flush_s": 60,
            "scan_interval_s": 0.5,  # nhịp quét mtime của cây (Bash/script); tool Write/Edit kích quét ngay
            "presence_ttl_s": 300,
            "orphan_keep_days": 7,
            "read_max_bytes": 262144,  # fs_read trả văn bản ≤ 256 KB; lớn hơn → fs_pull
            "request_timeout_s": 60,
            # PUT nội dung: server quét virus ĐỒNG BỘ (chờ máy quét tới 300 s) → timeout ghi phải dài hơn, không thì hub bỏ cuộc rồi gửi lại
            # (cùng Idempotency-Key nên vẫn an toàn, nhưng chậm). Lệnh ghi khác dùng request_timeout_s.
            "write_timeout_s": 360,  # §C.6: client ≥ 360 s
            # chặn xoá hàng loạt: một run xoá nhiều hơn số tệp này (cộng dồn từ lần duyệt gần nhất) → GIỮ mọi lệnh xoá, event filehub.blocked
            # {reason: mass_delete}, chờ NGƯỜI `cfharness filehub resume --root <id>` (đẩy tiếp) hoặc `--discard` (không xoá, kéo tệp về lại)
            "max_delete_batch": 20,
            "reconnect_s": [0.5, 10],  # nối lại luồng sự kiện: lùi 0,5 → 10 s
            "key_max_days": 180,  # khoá không có expires_at từ server → coi như hết hạn sau 180 ngày kể từ lúc đặt
            "key_warn_days": 14,  # cảnh báo trước khi khoá hết hạn
            "maintenance_s": 60,
            # bỏ trống địa chỉ khi thiết lập → thử lần lượt (qltm 8223, cchc 8233); chỉ nhận cổng trả `hello` hợp lệ với khoá vừa dán
            "default_urls": ["http://127.0.0.1:8223", "http://127.0.0.1:8233"],
            # kiểm tra sức khoẻ nền (`hello`): đang ok → mỗi health_ok_s (đối soát gốc mới cấp / mất quyền); không ok → thử lại lùi dần
            "health_ok_s": 60,  # một GET /hello mỗi phút: khoá bị thu hồi / Không gian số tắt thấy trong ≤ 1 phút
            "health_retry_s": [5, 300],
            # plan-cloud-files §7.4 "mọi run được đọc": run KHÔNG có workspace lane vẫn ĐỌC được thư mục chung chế độ lane qua tool fs_*
            # chỉ đọc (`--fs browse`: fs_list/fs_stat/fs_read/fs_versions/fs_link, đường dẫn "<tên thư mục>/<…>"); false = chỉ run có workspace lane
            "read_all_runs": True,
        },
    },
    "workspace": {
        # MGR-1: gốc người cho phép đặt workspace `dir`. Ngoài ra luôn cho vùng scratch/worktree/eval của hub. Người thêm gốc tại đây (chỉ người).
        "allowed_roots": ["~/Workspace"],
        # P2 đa instance (docs/dev-notes/confine.md): giam agent trong MỘT workspace W — CHỈ người (config.set ∈ HUMAN_ONLY,
        # `workspace.confine` ∈ integrity.SECURITY_KEYS). root null = tắt. read_allow = toolchain ngoài W được đọc.
        "confine": {
            "root": None,
            "read_allow": ["~/.npm", "~/.cache", "~/.local/share/uv", "~/.cargo", "~/.rustup", "~/.nvm", "~/Library/Caches",
                           "~/.pyenv", "~/.bun", "~/.gitconfig", "~/.config/git/config", "~/.config/git/ignore"],
        },
        "checkpoint": True,  # FR-RT-12: checkpoint + diff cho run ghi vào workspace dir
        "max_file_bytes": 5_000_000,  # file lớn hơn: chỉ lưu hash (không revert được)
        "max_files": 20_000,
        # diff sau run giữ khoá repo + slot của run: quá thời gian (cũng là trần thời gian chép nội dung lúc checkpoint) hoặc quá số file
        # thay đổi → danh sách bị cắt (`truncated`, không hoàn tác tự động được) thay vì chạy hàng giờ
        "diff_timeout_s": 60,
        "diff_max_files": 5_000,
        # Luồng B (docs/dev-notes/workspace-parallel.md): phụ thuộc node của worktree hub tạo — link (package.json + lockfile giống hệt repo
        # chính → liên kết node_modules của repo chính), install (agent tự `npm ci`), none (không làm gì)
        "deps": "link",
        # node_modules dùng chung theo lockfile (deps_cache.py, `cfharness deps ensure`): null = ~/.cache/cfharness-deps.
        # PHẢI cùng ổ đĩa với worktree (chuyển node_modules vào cache bằng rename); khác ổ → cài tại chỗ.
        "deps_cache": {"dir": None},
        # lệnh nặng (cài phụ thuộc, build, test có coverage — slots.py, guard/heavy.py): tối đa `slots` lệnh chạy cùng lúc trên máy;
        # enforce = guard từ chối lệnh nặng không đi qua `cfharness slot run --` và npm đổi node_modules dùng chung của cache.
        "heavy": {"slots": 2, "enforce": True},
        # Luồng D (docs/dev-notes/workspace-parallel.md §D): tự cô lập task con của task gốc tách việc vào worktree riêng (nhánh
        # `cfh/<gốc>/<task>` tách từ nhánh tích hợp `cfh/<gốc>/integration`) rồi ghép lại khi xong. never = như cũ (task cùng repo
        # chờ khoá); auto = khi lead yêu cầu (`isolate`) hoặc repo đang có task mở khác cùng khoá; always = mọi task con ghi trên repo git.
        # Team ghi đè bằng `policies.isolate`, task bằng `workspace.isolate` (false = không cô lập task đó).
        "isolate": "auto",
        # PR-B2 (docs/dev-notes/workspace-parallel.md §G): task ĐỨNG MỘT MÌNH và run ad-hoc/lịch ghi vào repo git đang bị session khác
        # khoá → hub tách worktree `cfh/<task|run>` (git trong thread) thay vì chờ; xong → nhánh để merge (task: hub giao task Merge;
        # run: nhánh ghi trong kết quả + event). false = như cũ (chờ khoá). `isolate: never` (hub/team) cũng tắt.
        "isolate_busy": True,
        # fast_forward: task gốc xong → fast-forward nhánh base ở checkout chính tới nhánh tích hợp, CHỈ khi checkout chính sạch và
        # đang ở base. Mặc định false: hub để nguyên nhánh tích hợp (không push, không đụng nhánh của người) và báo trong kết quả.
        "integrate": {"fast_forward": False},
    },
    "bus": {
        "ring_events": 2000,  # FR-OB-01 [ĐỀ XUẤT]
        "ring_bytes": 4_000_000,
        "subscriber_queue": 10_000,
    },
    # plan-local-models PR5 (privacy.py): nhãn local_only — nhánh ∈ integrity.SECURITY_KEYS, chỉ người (`config.set`)
    "data_policy": {
        "notify": "metadata",  # metadata | content — Telegram/Slack nhận nội dung có nhãn (mặc định chỉ metadata + "xem trên web")
        "mcp": "metadata",  # metadata | content — output tool hub_* của MCP server (phiên Claude Code ngoài) với dữ liệu có nhãn
        "local_only_paths": [],  # workspace (đường dẫn tuyệt đối): run trong đây luôn local_only
        "local_only_filehub": [],  # tên thư mục chung (filehub:<tên>): run trong đây luôn local_only
        "lane_write_folders": [],  # thư mục chung được phép nhận ghi (flush lane) từ run local_only
    },
    "runtime": {
        # "claude" (thật) hoặc "fake" (phát lại fixture JSONL, cho test/demo không tốn tiền)
        "kind": "claude",
        # provider model của run `claude` (plan-local-models §3.1, providers.py): cloud (tài khoản Claude) | ollama (model local).
        # Thứ tự giải: run (--provider) → agent `provider` → khoá này; session đã có giữ provider của nó (sessions.provider).
        "default_provider": "cloud",
        # Ollama qua `/v1/messages` (Anthropic API) — CHỈ người bật (nhánh runtime ∈ integrity.SECURITY_KEYS)
        "ollama": {
            "enabled": False,
            "require_api_key": False,  # endpoint xác thực bằng secret OLLAMA_API_KEY
            "base_url": "http://127.0.0.1:11434",  # IP literal; loopback, hoặc RFC1918 khi allow_lan (không hostname — DNS rebinding)
            "allow_lan": False,  # bật = prompt đi trên LAN dạng HTTP thường
            # model làm việc. Máy chung (chủ repo 2026-11-29): MỘT model đã nạp sẵn trên Ollama dùng chung cho mọi hub — không tải model mới.
            # /v1/messages không truyền được num_ctx → ngữ cảnh = mặc định của server (`OLLAMA_CONTEXT_LENGTH`, người vận hành đặt)
            "model": "qwen2.5:14b",
            "small_model": None,  # null = model — ánh xạ ANTHROPIC_DEFAULT_HAIKU_MODEL
            "max_concurrent": 1,  # Ollama dùng chung cả máy (NUM_PARALLEL=1) → mỗi hub 1 run; xếp hàng TRONG Ollama là bình thường
            "min_context": 32768,  # ngữ cảnh tối thiểu, so với ngữ cảnh THỰC model đang nạp (/api/ps); theo model: min_context_by_model
            "min_context_by_model": {},  # {tag: số} — vd {"qwen2.5:14b": 16384} khi server đặt OLLAMA_CONTEXT_LENGTH=16384
            "timeout_ms": 1800000,  # → API_TIMEOUT_MS (rộng: có thể phải chờ lượt của hub khác trong Ollama)
            "max_retries": 2,  # → CLAUDE_CODE_MAX_RETRIES (mặc định CLI chờ ~3 phút khi server chết)
            "keep_alive": "30m",
            "fallback": False,  # PR3 (provider_fallback.py): bật = tự fallback sang cloud (session MỚI, không bao giờ với local_only). Mặc định TẮT (chủ repo 2026-12-03): Ollama lỗi → báo lỗi / chờ `provider_down`, không sang cloud
            "fallback_usd_per_day": None,  # trần riêng tiền cloud do fallback mỗi ngày (null = chỉ ngân sách thường)
            "fallback_after_s": 600,  # run đã có tác dụng phụ: Ollama down quá chừng này (kể từ lúc hỏng) → session cloud mới + prompt bàn giao
            "fallback_model": "sonnet",  # model cloud của run fallback khi model của agent không phải model Claude
            "busy_overflow_s": 600,  # run của task chờ slot Ollama quá chừng này → chạy trên cloud (run người giao không tràn)
            # bộ tool gọn cho run ollama (vừa ngữ cảnh 16k — mô tả tool của Claude Code chiếm nhiều token); null = bộ tool của agent
            "tools": ["Read", "Grep", "Glob", "Edit", "Write", "Bash"],
            "probe_interval_s": 60,  # chu kỳ probe sức khoẻ (/api/version|tags|show|ps — provider_health.py)
            "external_busy_max_wait_s": 900,  # model KHÁC đang nạp (không phải model của ta): giữ run tối đa chừng này rồi vẫn chạy
            # PR4 (provider_routing.py): việc nền → local. auto = local khi Ollama khoẻ + ngoài giờ cao điểm; local = luôn local (chờ như P2
            # rồi cloud); cloud = như trước. Chỉ có hiệu lực khi enabled. review fork/resume, điều phối viên, lead, eval gate, second opinion: không bao giờ
            "jobs": {"graph_extract": "auto", "graph_mirror": "auto", "eval_judge": "auto", "curator": "auto", "review": "cloud"},
            "peak_hours": [],  # ["09:00-18:00"] giờ máy: việc `auto` chạy cloud (model nhỏ của việc đó, mặc định haiku)
            "quota_invert": True,  # cloud bị khoá hạn mức (cổng rate limit) → việc nền auto|local chạy local; task của quota_invert_agents cũng vậy
            "quota_invert_agents": [],  # agent người đã qualify cho local: task (P1) chạy local khi cloud bị khoá thay vì chờ
            "p2_max_wait_s": 21600,  # việc nền chờ slot local tối đa (6 h) rồi chạy cloud; nguồn local_only → bỏ lượt + ghi lý do
            "p2_max_runtime_s": 600,  # trần thời gian của việc nền trên local (10 phút)
        },
        # runtime theo agent (`agent.runtime`: claude|codex|grok — plan-codex-grok-runtime, docs/spikes/codex-grok-spike-report.md).
        # Mỗi người dùng đăng nhập TÀI KHOẢN CỦA CHÍNH HỌ (`codex login` / `grok login`); hub không giữ token của hai CLI này.
        "codex": {
            "binary": "codex",
            "model": None,  # null = model mặc định của tài khoản ChatGPT
            "effort": "medium",
            "approval_policy": "untrusted",  # mọi lệnh/patch/tool MCP hỏi hub → guard quyết (KHÔNG đặt "never")
            "sandbox": "workspace-write",  # agent permission_mode=plan → read-only
            # macOS/Linux: sandbox của hub (guard.sandbox) → profile quyền Codex chặn đọc secret/token như run Claude (đo 0.173: workspace-write
            # đọc được mọi file). false = quay lại `sandbox` thuần (KHÔNG khuyên)
            "permission_profile": True,
            "windows_sandbox": "mxc",  # Windows 11 24H2+; "unelevated" (javis-os) treo + ghi được ra ngoài cwd (spike X-02)
            "mcp_approval_mode": "prompt",
            "config": {},  # ghi đè thêm cho thread/start.config (vd {"features": {"apps": false}} đã mặc định)
            "env": {},
            "extra_args": [],
            "approval_timeout_s": 1800,
        },
        "grok": {
            "binary": "grok",
            "model": None,  # null = model mặc định của tài khoản (grok-4.7)
            "effort": "low",  # ACP mặc định "high" — tốn quota (spike K-07)
            "isolate": True,  # env tắt nạp cấu hình Claude Code/Cursor + bộ nhớ + tự cập nhật (GROK_ISOLATION_ENV)
            "env": {},  # vd {"GROK_HOME": "<thư mục riêng>"} (rồi `GROK_HOME=… grok login`) để cô lập hẳn khỏi ~/.grok
            "extra_args": [],
            "approval_timeout_s": 1800,
        },
        # Gemini CLI (`gemini --acp`, tài khoản Google Business / Code Assist — docs/dev-notes/plan-gemini-runtime.md). TẮT mặc định:
        # chỉ người bật (nhánh `runtime` ∈ integrity.SECURITY_KEYS). Guard = ACP request_permission + admin policy mọi tool hỏi hub.
        "gemini": {
            "enabled": False,
            "binary": "gemini",
            "model": None,  # null = model mặc định của tài khoản
            "project": None,  # project ID Google Cloud mặc định (Workspace / Code Assist Standard cần) — tài khoản đặt riêng thì thắng
            "env": {},
            "extra_args": [],
            "approval_timeout_s": 1800,
        },
        "fake": {
            "fixture": None,  # null = fixture mẫu đóng gói kèm package
            "line_delay_s": 0.0,
        },
        "claude": {
            "binary": "claude",
            # Phiên bản đã kiểm (FR-RT-15). Phiên bản lạ → cảnh báo, vẫn chạy.
            # 2.1.302: fixture + contract test M0. 2.1.303: CHỈ `claude --help` + spike sandbox Windows (không fixture riêng).
            # 2.1.310: `claude --help` + fixture stream-json thật tests/fixtures/claude-2.1.310/ + tests/test_claude_contract_2_1_310.py.
            # 2.1.311/2.1.312: `claude --help` + fixture stream-json thật (raw log run production, đã che) tests/fixtures/claude-2.1.31{1,2}/
            #   + tests/test_adapter_cli_312.py (tool_progress, vcs_state_changed, control_request SandboxNetworkAccess, init thứ 2).
            "tested_versions": ["2.1.302", "2.1.303", "2.1.310", "2.1.311", "2.1.312"],
            # Đang chặn vì "chưa đăng nhập": cứ mỗi N giây kiểm lại `claude auth status`, thấy đăng nhập thì tự gỡ chặn (0 = tắt)
            "auth_recheck_s": 300,
            "include_partial_messages": True,
            # P0-9 (docs/dev-notes/plan-chat-ui-claude.md Q4): ghi khối thinking của assistant thành `reasoning.complete` (DB) để
            # trang run phát lại "Suy nghĩ" sau khi tải lại. Text đã che (redact) và cắt ở `thinking_max_chars` (cờ truncated);
            # `redacted_thinking` chỉ ghi dấu "bị ẩn". false = không phát/không ghi (vẫn có reasoning.delta trực tiếp).
            "persist_thinking": True,
            "thinking_max_chars": 8000,
            # Spike A-04: bật để kiểm hậu nghiệm không có hook lạ (hook Serena…) trong stream
            "include_hook_events": True,
            # "stream-json": prompt gửi qua stdin dạng dòng user message (+ --replay-user-messages),
            #   mở đường cho steer/interrupt mềm (spike A-02/A-03). "text": prompt qua argv `-p "<prompt>"`.
            "input_format": "stream-json",
            # "on" | "off" | null (không truyền cờ). Hardening H-15 (FR-RT-10): mặc định "on" — CLI ghi system prompt một lần
            # mỗi conversation và dùng lại nguyên văn khi resume/fork (cùng cơ chế frozen của hub → giữ prompt cache)
            "system_prompt_snapshot": "on",
            # "append" (--append-system-prompt) | "replace" (--system-prompt)
            "system_prompt_mode": "append",
            # Biến môi trường KHÔNG truyền cho tiến trình con (tránh lẫn với phiên Claude Code bao ngoài).
            "env_strip": [
                "CLAUDECODE",
                "CLAUDE_CODE_ENTRYPOINT",
                "CLAUDE_CODE_SESSION_ID",
                "CLAUDE_CODE_CHILD_SESSION",
                "CLAUDE_CODE_SESSION_ATTENDED",
                "CLAUDE_CODE_MESSAGING_SOCKET",
                "CLAUDE_CODE_MESSAGING_TOKEN",
                "CLAUDE_CODE_EXECPATH",
                "CLAUDE_PID",
                "CLAUDE_EFFORT",
            ],
            # MCP_TOOL_TIMEOUT (ms): permission tool chờ người (spike A-13) — có tác dụng từ M1
            "env_extra": {"MCP_TOOL_TIMEOUT": "900000"},
            # Nội dung `settings.json` hub sinh cho mỗi run (truyền qua --settings). Hooks của hub vào đây từ M1.
            # Spike A-05: tắt auto-memory của Claude Code (memory do hub quản lý)
            "settings": {"autoMemoryEnabled": False},
            "isolation": {
                # Tổ hợp cờ cô lập — mặc định theo khuyến nghị spike A-04/A-05 (docs/spikes/M0-spike-report.md):
                # --setting-sources "" + --settings <file hub sinh> + --strict-mcp-config --mcp-config <file>.
                # setting_sources: null = không truyền; "" = danh sách rỗng (KHÔNG nạp user/project/local,
                # kể cả CLAUDE.md thư mục cha; OAuth vẫn chạy). "project" vẫn nạp CLAUDE.md cha → tránh.
                "setting_sources": "",
                # truyền --settings <agents/<id>/runtime/settings.json> (file do hub sinh, đã kiểm hợp lệ)
                "pass_settings_file": True,
                # --mcp-config <runtime/mcp.json> + --strict-mcp-config (đã kiểm trong BRIEF)
                "strict_mcp_config": True,
                # các cờ tuỳ chọn khác từ spike, vd. ["--safe-mode"] hoặc ["--restricted"]
                "extra_args": [],
                # Tên hook được phép xuất hiện trong stream (hook của hub). Hook khác → isolation.violation.
                "allowed_hooks": [],
                # MCP server luôn được phép ngoài server agent khai báo (vd "hub-self" từ M1)
                "allowed_mcp_servers": [],
                # Plugin builtin của CLI được chấp nhận (tiền tố); plugin khác trong system/init → vi phạm
                "allowed_plugin_prefixes": ["cc-plugin-"],
                # Plugin claude.ai đồng bộ về máy (`<tên>@synced`, synced_plugins.py) — CLI tự bật khi run nạp nguồn `user`. false =
                # hub tắt chúng trong mọi run; true = giữ bật, plugin + sự kiện hook của chúng là "đã biết" (không isolation.violation)
                "allow_synced_plugins": False,
                # memory_paths trong system/init phải null (auto-memory tắt)
                "require_no_auto_memory": True,
            },
            # Permission mặc định khi agent không khai báo (null = để mặc định của CLI)
            "default_permission_mode": None,
            # cache `claude --version` (giây)
            "version_cache_s": 600,
            # Run có connector claude.ai: token `setup-token` (secret CLAUDE_CODE_OAUTH_TOKEN) KHÔNG nạp connector → auto = dùng
            # phiên `claude /login` của user OS khi có (không thì token + event connector.auth_fallback), login = luôn, token = không
            "connectors_auth": "auto",
            # prompt hệ thống dài hơn ngưỡng (ký tự) → `--append-system-prompt-file <runtime/run/system_prompt.md>` thay vì argv.
            # Windows giới hạn dòng lệnh 32767 ký tự: prompt điều phối viên ~37k đưa thẳng vào argv → WinError 206 (kiểm CLI 2.1.325).
            "system_prompt_file_min_chars": 8000,
            # cỡ system prompt (ký tự) mà vượt → log cảnh báo khi dựng prompt + `cfharness doctor` báo vàng (prompt.py)
            "system_prompt_warn_chars": 30000,
            # trần (giây) chờ quyết định cho một `control_request can_use_tool` của CLI (vd SandboxNetworkAccess) — quá → deny.
            # Guard tự giữ ≤ approval.timeout_s; đây chỉ là chốt an toàn để CLI không bao giờ treo vô hạn.
            "control_request_timeout_s": 1800,
            # sau `result` (stdin đã đóng) mà CLI vẫn không thoát và im lặng quá ngần này giây → hub dừng tiến trình, giữ kết quả
            # theo `result` (không ghi timed_out). Gặp thật: lệnh Bash bị CLI chuyển sang chạy nền (git fetch treo vì mất mạng)
            # giữ CLI sống tới hạn max_runtime_s dù đã trả lời xong. 0/null = tắt (chờ như cũ).
            # Chỉ áp khi KHÔNG còn gì để chờ: không task nền nào mở, hoặc agent đã báo kết quả task (task_complete/task_block/
            # task_request_review). `keep_alive` của CLI không tính là hoạt động.
            "exit_grace_s": 60,
            # còn task nền mà agent CHƯA báo kết quả: chờ nó xong (CLI sẽ mở lượt mới), im lặng tối đa ngần này giây. Mặc định dài hơn
            # hạn 2 giờ mà CLI đặt cho một lệnh Bash nền (đã gặp việc thật chạy đủ 2 giờ). 0/null = không trần riêng (max_runtime_s vẫn áp).
            "background_wait_s": 7500,
            # mọi task nền còn lại đều có vẻ không bao giờ tự kết thúc (dev server, watcher, `tail -f`, Monitor persistent —
            # claude_adapter.never_ending_tool): chờ ngắn hơn. 0/null = dùng background_wait_s.
            "background_server_wait_s": 600,
            # hardening H-10 (FR-RT-02/15): cờ được phép theo phiên bản CLI. Phiên bản CÓ trong bảng → build_argv ném ArgvError
            # với cờ không có trong danh sách (gồm extra_args). Phiên bản lạ → không kiểm (cảnh báo vàng `cli.version_warning`).
            # Danh sách 2.1.302 lấy từ `claude --help` (bỏ cố ý --dangerously-skip-permissions / --allow-dangerously-skip-permissions).
            # 2.1.303 (spike Windows): `claude --help` vẫn có đủ mọi cờ của 2.1.302 → cùng danh sách (cờ mới chưa dùng thì không thêm).
            "flag_matrix": {
                "2.1.302": _FLAGS_2_1_302,
                "2.1.303": list(_FLAGS_2_1_302),
                # 2.1.310: `claude --help` còn đủ mọi cờ trong danh sách (không cờ nào bị bỏ/đổi tên) → cùng danh sách.
                # + `--chrome`/`--no-chrome` (Claude in Chrome, có trong `claude --help` 2.1.310; spike docs/dev-notes/chrome.md).
                "2.1.310": list(_FLAGS_2_1_302) + ["--chrome", "--no-chrome"],
                # 2.1.311/2.1.312: `claude --help` có đúng các cờ của 2.1.310 (không cờ nào bị bỏ/đổi tên; cờ mới chưa dùng thì không thêm).
                "2.1.311": list(_FLAGS_2_1_302) + ["--chrome", "--no-chrome"],
                "2.1.312": list(_FLAGS_2_1_302) + ["--chrome", "--no-chrome"],
            },
            # Claude in Chrome (cfharness/browser.py, docs/dev-notes/chrome.md). `enabled` = kill switch CHỈ NGƯỜI đặt (nhánh runtime
            # ∈ integrity.SECURITY_KEYS); tắt → agent `chrome`/`auto` chạy như `playwright`, tool chrome bị guard chặn.
            "chrome": {
                "enabled": True,
                "default_mode": "auto",  # agent KHÔNG đặt tool_policy.browser dùng chế độ này (none|playwright|chrome|auto)
                "max_concurrent_runs": None,  # Chrome THẬT của người dùng chung → số run dùng tool chrome cùng lúc (null = không giới hạn)
                "pass_no_chrome": True,  # run không dùng Chrome nhận --no-chrome (khi phiên bản CLI có cờ)
                "annotations": {},  # ghi đè của người: {glob: {destructiveHint?, readOnlyHint?}} (`mcp annotate claude-in-chrome …`)
            },
            # hardening H-11 (FR-RT-17): hook QUAN SÁT fail-OPEN (cfharness/observe_hook.py) — luôn exit 0, quá timeout_s → hook.timeout
            "observe_hooks": {"enabled": True, "events": ["PostToolUse", "UserPromptSubmit", "Stop", "PreCompact"], "timeout_s": 2.0, "cli_timeout_s": 5},
            # hardening H-10: tỉ lệ raw.unknown trong cửa sổ trượt → `cli.unknown_rate_alert` (đỏ, gợi ý ESTOP)
            "unknown_alert": {"threshold": 0.05, "window_s": 3600, "min_events": 50},
        },
    },
}

VALID_PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan", "default")


def deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def get_path(d: dict[str, Any], key: str) -> Any:
    cur: Any = d
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise KeyError(key)
        cur = cur[part]
    return cur


def set_path(d: dict[str, Any], key: str, value: Any) -> None:
    parts = key.split(".")
    cur = d
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def parse_value(raw: str) -> Any:
    """Giá trị từ dòng lệnh được đọc như YAML: `4` → int, `true` → bool, `null`, `[a, b]`…"""
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw


class HubConfig:
    """Đọc/ghi `config.yaml`. Chỉ daemon ghi (một writer)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._overrides: dict[str, Any] = {}
        self._mtime: tuple[int, int] | None = None
        self._merged: dict[str, Any] = {}
        self.reload()

    def _stamp(self) -> tuple[int, int] | None:
        """(mtime_ns, size) của config.yaml — một lần stat; None = chưa có file."""
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def reload(self) -> None:
        stamp = self._stamp()
        if stamp is not None:
            data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                raise ValueError(f"{self.path}: cấu hình phải là một mapping YAML")
            self._overrides = data
        else:
            self._overrides = {}
        self._mtime = stamp
        self._rev = getattr(self, "_rev", 0) + 1
        # plan-api-caching PR1: gộp DEFAULTS + overrides MỘT lần mỗi lần nạp (trước đây deep-merge ~1,6 ms ở MỌI lần get)
        self._merged = deep_merge(DEFAULTS, self._overrides)

    def _maybe_reload(self) -> None:
        if self._stamp() != self._mtime:
            self.reload()

    @property
    def revision(self) -> int:
        """Tăng mỗi lần config được nạp lại. Dùng để nhớ giá trị suy ra từ config trên đường nóng (mỗi event):
        `if rev != self._rev: self._cfg = ...`.
        Chỉ stat file tối đa mỗi 100 ms (sửa tay config.yaml có hiệu lực trễ ≤ 0,1 s ở đường này; `set()` nạp lại ngay)."""
        import time as _t

        now = _t.monotonic()
        if now - getattr(self, "_rev_checked", 0.0) >= 0.1:
            self._rev_checked = now
            self._maybe_reload()
        return self._rev

    @property
    def data(self) -> dict[str, Any]:
        """Bản sao đầy đủ (người gọi được sửa thoải mái)."""
        self._maybe_reload()
        return copy.deepcopy(self._merged)

    def get(self, key: str | None = None) -> Any:
        """Giá trị theo khoá chấm. dict/list trả BẢN SAO của riêng nhánh đó → người gọi sửa không làm hỏng cache."""
        self._maybe_reload()
        if not key:
            return copy.deepcopy(self._merged)
        v = get_path(self._merged, key)
        return copy.deepcopy(v) if isinstance(v, (dict, list)) else v

    def explicit(self, key: str) -> tuple[bool, Any]:
        """(có, giá trị) nếu NGƯỜI đặt rõ `key` trong config.yaml (không tính DEFAULTS; null = coi như không đặt).
        Dùng cho hồ sơ phê duyệt: khoá đặt rõ thắng `approval.profile` (cài đặt cũ có `guard.hold_uncertain` vẫn giữ nguyên)."""
        self._maybe_reload()
        try:
            v = get_path(self._overrides, key)
        except KeyError:
            return False, None
        return (v is not None), v

    def set(self, key: str, value: Any) -> Any:
        validate_setting(key, value)
        if key == "workspace" or key.startswith("workspace.confine"):  # P2: root không được chứa/nằm trong HUB_HOME
            from .confine import validate_setting as _validate_confine

            _validate_confine(key, value, self.path.parent)
        self._maybe_reload()
        over = copy.deepcopy(self._overrides)
        set_path(over, key, value)
        if key == "manager" or key.startswith("manager.capabilities"):  # Windows không sandbox OS: khung rộng cần người opt-in
            from .manager.sandbox_gate import check_set

            check_set(key, deep_merge(DEFAULTS, over))
        if key == "runtime" or key.startswith("runtime.ollama"):  # base_url LAN cần allow_lan (kiểm trên cấu hình đã gộp)
            from .providers import check_merged

            check_merged(deep_merge(DEFAULTS, over))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".yaml.tmp")
        tmp.write_text(yaml.safe_dump(over, allow_unicode=True, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)
        self.reload()
        return self.get(key)


RUNTIME_CHOICES: dict[str, tuple[Any, ...]] = {
    "runtime.codex.sandbox": ("workspace-write", "read-only"),
    "runtime.codex.approval_policy": ("untrusted", "on-request"),  # KHÔNG "never": lệnh/patch không còn hỏi guard
    "runtime.codex.windows_sandbox": ("mxc", "elevated"),  # KHÔNG "unelevated": treo + ghi được ra ngoài cwd (spike X-02)
    "runtime.codex.mcp_approval_mode": ("prompt", "writes"),
    "runtime.grok.isolate": (True, False),
    "runtime.gemini.enabled": (True, False),
}


LONG_REPLY_MODES = ("document", "split")


def validate_setting(key: str, value: Any) -> None:
    """Kiểm tối thiểu các khoá quan trọng; khoá lạ vẫn cho ghi (mở rộng sau)."""
    if key in ("chat", "chat.long_reply"):  # plan-reply-ux B4
        v = value.get("long_reply", "document") if key == "chat" and isinstance(value, dict) else value
        if key == "chat" and not isinstance(value, dict):
            raise ValueError("chat phải là một nhánh cấu hình (dict)")
        if v not in LONG_REPLY_MODES:
            raise ValueError("chat.long_reply phải là " + " hoặc ".join(LONG_REPLY_MODES))
    if key in ("perf.slow_ms", "perf.window_min", "perf.loop_lag_warn_ms", "perf.loop_stall_dump_s"):  # đo hiệu năng (perf.py)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"{key} phải là số ≥ 0")
        if key == "perf.window_min" and not 1 <= value <= 60:
            raise ValueError("perf.window_min phải từ 1 tới 60 (dữ liệu chỉ giữ 60 phút trong RAM)")
    if key.startswith("runs.kind_breaker"):  # plan-reply-ux D2 (kind_breaker.py)
        sub = key[len("runs.kind_breaker"):].lstrip(".")
        vals = value if not sub and isinstance(value, dict) else {sub: value} if sub else None
        if vals is None:
            raise ValueError("runs.kind_breaker phải là mapping {enabled, threshold, window_s, pause_s, kinds}")
        for k, v in vals.items():
            if k == "enabled" and not isinstance(v, bool):
                raise ValueError("runs.kind_breaker.enabled phải là true/false")
            if k in ("threshold", "window_s", "pause_s") and (isinstance(v, bool) or not isinstance(v, int) or v < 1):
                raise ValueError(f"runs.kind_breaker.{k} phải là số nguyên ≥ 1")
            if k == "kinds" and not (isinstance(v, list) and all(isinstance(x, str) and x for x in v)):
                raise ValueError("runs.kind_breaker.kinds phải là danh sách tên loại run")
    if key in ("notify", "notify.slack", "notify.telegram", "notify.slack.events", "notify.telegram.events"):
        from . import notify_events  # PR4 plan-chat-setup-web: chỉ nhận loại event kênh gửi được (có nhãn)

        if key.endswith(".events"):
            notify_events.validate(value)
        elif isinstance(value, dict):
            chans = {key.split(".", 1)[1]: value} if key != "notify" else value
            for ch in notify_events.CHANNELS:
                sub = chans.get(ch)
                if isinstance(sub, dict) and "events" in sub:
                    notify_events.validate(sub["events"])
    if key == "manager" or key.startswith("manager.capabilities"):
        from .manager.permissions import validate_capabilities

        if key == "manager":
            if isinstance(value, dict) and "capabilities" in value:
                validate_capabilities("manager.capabilities", value["capabilities"])
        else:
            validate_capabilities(key, value)
    if key in ("manager", "manager.budget_usd_per_day"):  # cost-guardrails: trần ngày riêng của điều phối viên
        v = value.get("budget_usd_per_day") if key == "manager" and isinstance(value, dict) else (None if key == "manager" else value)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0):
            raise ValueError("manager.budget_usd_per_day phải > 0 hoặc null (null = không trần riêng)")
    if key in ("guard", "manager", "manager.web_domains") or key.startswith(("guard.web", "guard.second_opinion")):
        from .guard.url_safety import validate_setting as _validate_web

        _validate_web(key, value)
    if key == "approval" or key.startswith("approval.") or key in ("guard", "guard.hold_uncertain", "guard.safe_reset_probe", "guard.own_worktree_writes",
                                                                     "guard.trusted_repo_scripts", "guard.task_created_deletes"):
        from .guard.profiles import validate_setting as _validate_profile

        _validate_profile(key, value)
    if key == "filehub" or key.startswith("filehub.mode") or key.startswith("filehub.lane") or key.startswith("filehub.folders"):
        from .filehub.lane.service import validate_setting as _validate_lane  # cổng cfharness: folders[].mode, URL chỉ loopback

        _validate_lane(key, value)
    if key == "web" or key.startswith("web."):
        from .web.public import validate_setting as _validate_web_public

        _validate_web_public(key, value)
    if key in ("runtime", "runtime.default_provider", "runtime.ollama", "runtime.claude", "runtime.claude.env_extra") or key.startswith(
            ("runtime.ollama.", "runtime.claude.env_extra.")):  # plan-local-models PR1: provider + cấm ANTHROPIC_* trong env_extra
        from .providers import validate_setting as _validate_provider

        _validate_provider(key, value)
    if key == "data_policy" or key.startswith("data_policy."):  # plan-local-models PR5: chính sách dữ liệu local_only (privacy.py)
        from .privacy import validate_setting as _validate_privacy

        _validate_privacy(key, value)
    if key == "runtime.claude.chrome" or key.startswith("runtime.claude.chrome."):
        from .browser import validate_setting as _validate_chrome

        _validate_chrome(key, value)
    if key == "admin_export" or key.startswith("admin_export."):
        _validate_admin_export(key, value)
    if key == "backup" or key.startswith("backup."):
        from .backup import validate_setting as _validate_backup

        _validate_backup(key, value)
    if key == "admin_directory" or key.startswith("admin_directory."):
        from .admin_directory import validate_setting as _validate_directory

        _validate_directory(key, value)
    if key == "admin_watch" or key.startswith("admin_watch."):
        _validate_admin_watch(key, value)
    if key == "audit_watch" or key.startswith("audit_watch."):  # L5
        from .audit_watch import validate_setting as _validate_audit_watch

        _validate_audit_watch(key, value)
    if key in ("audit.archive_after_days", "audit.archive_tick_s"):  # L5
        if isinstance(value, bool) or not isinstance(value, int) or value < (0 if key.endswith("days") else 60):
            raise ValueError(f"{key} phải là số nguyên ≥ {0 if key.endswith('days') else 60}")
    if key == "tools" or key.startswith("tools."):
        from .pdf_support import validate_setting as _validate_tools

        _validate_tools(key, value)
    if key == "attachments" or key.startswith("attachments."):
        _validate_attachments(key, value)
    if key == "files" or key.startswith("files."):
        from .fileview import validate_setting as _validate_files

        _validate_files(key, value)
    if key in ("guard", "guard.repo_lock"):  # workspace-parallel E: repo | files | off (true/false cũ vẫn nhận)
        from .guard.locks import validate_repo_lock

        if key == "guard.repo_lock":
            validate_repo_lock(value)
        elif isinstance(value, dict) and "repo_lock" in value:
            validate_repo_lock(value["repo_lock"])
    if key == "teams.default_max_in_progress" and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
        raise ValueError("teams.default_max_in_progress phải là số nguyên ≥ 1")
    if key == "guard.lock_release_waiting_s" and value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0):
        raise ValueError("guard.lock_release_waiting_s phải là số giây ≥ 0 (null/0 = tắt)")
    if key == "guard.lease_exclusive_ttl_s" and (isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0):
        raise ValueError("guard.lease_exclusive_ttl_s phải là số giây > 0")
    if key in ("approval.timeout_s", "notify.reminder_interval_s", "guard.hook_timeout_s"):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"{key} phải là số > 0")
    if key == "mcp_server.http_port":
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 65535:
            raise ValueError(f"{key} phải là số nguyên 1–65535")
    if key in ("gates", "gates.mode"):
        from .guard.profiles import GATES_MODES

        mode = value.get("mode", "human") if key == "gates" and isinstance(value, dict) else value
        if mode not in GATES_MODES:
            raise ValueError(f"gates.mode phải là {'|'.join(GATES_MODES)}")
    if key == "workspace" or key.startswith("workspace.confine"):
        from .confine import validate_setting as _validate_confine

        _validate_confine(key, value)
    for name, lo, hi in (("diff_timeout_s", 1, 3600), ("diff_max_files", 1, 1_000_000)):
        v = value.get(name, lo) if key == "workspace" and isinstance(value, dict) else value if key == f"workspace.{name}" else lo
        ok = isinstance(v, int) or (name == "diff_timeout_s" and isinstance(v, float))
        if not ok or isinstance(v, bool) or not lo <= v <= hi:
            raise ValueError(f"workspace.{name} phải là {'số giây' if name == 'diff_timeout_s' else 'số nguyên'} trong {lo}..{hi}")
    if key == "workspace.deps" and value not in ("link", "install", "none"):
        raise ValueError("workspace.deps chỉ nhận 'link', 'install' hoặc 'none'")
    if key == "workspace.isolate_busy" and not isinstance(value, bool):
        raise ValueError("workspace.isolate_busy phải là true/false")
    if key == "workspace.isolate" and value not in ("never", "auto", "always"):
        raise ValueError("workspace.isolate chỉ nhận 'never', 'auto' hoặc 'always'")
    if key == "workspace.integrate.fast_forward" and not isinstance(value, bool):
        raise ValueError("workspace.integrate.fast_forward phải là true/false")
    if key == "guard.trust_new_agents" and value not in ("off", "full"):
        raise ValueError("guard.trust_new_agents chỉ nhận 'off' hoặc 'full'")
    if key == "notify.reminder_max_count":
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
            raise ValueError("notify.reminder_max_count phải là số nguyên ≥ 0 hoặc null")
    if key == "hub.max_concurrent_runs":
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
            raise ValueError("hub.max_concurrent_runs phải là số nguyên ≥ 1 hoặc null (không giới hạn)")
    elif key == "hub.background_yield_max_s":
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError("hub.background_yield_max_s phải là số nguyên ≥ 0 (giây; 0 = việc nền không nhường slot)")
    elif key == "hub.parked_runs_max":
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError("hub.parked_runs_max phải là số nguyên ≥ 0 (0 = run chỉ chờ lệnh nền vẫn chiếm slot)")
    elif key == "runtime.kind":
        if value not in ("claude", "fake"):
            raise ValueError("runtime.kind chỉ nhận 'claude' hoặc 'fake'")
    elif key == "tasks.max_interrupted_requeues":
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 1000:
            raise ValueError("tasks.max_interrupted_requeues phải là số nguyên 0..1000 (0 = không giới hạn)")
    elif key in ("schedules.estimate_recent_fires", "schedules.estimate_min_fires"):
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 1000:
            raise ValueError(f"{key} phải là số nguyên 0..1000")
    elif key == "runs.default_max_budget_usd":
        if value is not None and (not isinstance(value, (int, float)) or value <= 0):
            raise ValueError("runs.default_max_budget_usd phải > 0 hoặc null")
    elif key == "learning.review_budget_usd":
        if value is not None and (not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0):
            raise ValueError("learning.review_budget_usd phải > 0 hoặc null (null = review không có trần riêng)")
    elif key == "learning.review_budget_max_usd":
        if value is not None and (not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0):
            raise ValueError("learning.review_budget_max_usd phải > 0 hoặc null (null = không chặn trên)")
    elif key in ("learning.review_reload_usd_per_mtok", "learning.review_retry_backoff_s"):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            raise ValueError(f"{key} phải là số ≥ 0")
    elif key in ("learning.review_digest_over_tokens", "learning.review_digest_chars"):
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
            raise ValueError(f"{key} phải là số nguyên ≥ 1 hoặc null")
    elif key in ("learning.review_rate_limit_retries", "learning.review_budget_retries"):
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 20:
            raise ValueError(f"{key} phải là số nguyên 0..20")
    elif key in RUNTIME_CHOICES:
        if value not in RUNTIME_CHOICES[key]:
            raise ValueError(f"{key} phải là {'|'.join(str(x) for x in RUNTIME_CHOICES[key])}")
    elif key in ("runtime.codex.approval_timeout_s", "runtime.grok.approval_timeout_s", "runtime.gemini.approval_timeout_s"):
        if isinstance(value, bool) or not isinstance(value, int) or value < 10:
            raise ValueError(f"{key} phải là số nguyên ≥ 10")
    elif key in ("runtime.codex.effort", "runtime.grok.effort"):
        if value not in (None, "low", "medium", "high", "xhigh", "max"):
            raise ValueError(f"{key} phải là low|medium|high|xhigh|max hoặc null")
    elif key in ("runtime.codex.model", "runtime.grok.model", "runtime.gemini.model"):
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 80 or any(c.isspace() for c in value)):
            raise ValueError(f"{key} phải là id model (không khoảng trắng) hoặc null")
    elif key == "runtime.gemini.project":
        if value is not None:
            from .errors import HubError
            from .runtime.accounts import valid_project

            try:
                valid_project(value)
            except HubError as e:
                raise ValueError(str(e)) from None
    elif key in ("runtime.codex.binary", "runtime.grok.binary", "runtime.gemini.binary"):
        if not isinstance(value, str) or not value.strip() or "\n" in value:
            raise ValueError(f"{key} phải là tên lệnh hoặc đường dẫn")
    elif key == "runtime.claude.default_permission_mode":
        if value is not None and value not in VALID_PERMISSION_MODES:
            raise ValueError(f"permission mode không hợp lệ; chọn một trong {VALID_PERMISSION_MODES}")
    elif key == "connectors.auto":
        if not isinstance(value, bool):
            raise ValueError("connectors.auto phải là true/false")
    elif key == "runtime.claude.connectors_auth":
        if value not in ("auto", "login", "token"):
            raise ValueError("runtime.claude.connectors_auth phải là auto|login|token")


def _pdf_limits() -> dict[str, tuple[int, int]]:
    from .manager.doc_extract import PDF_LIMITS

    return PDF_LIMITS


def _validate_attachments(key: str, value: Any) -> None:
    """`attachments.pdf.*`: split (bool), split_pages/max_parts (số nguyên), timeout_s (số) trong khoảng `_PDF_NUM`."""
    if key == "attachments":
        if not isinstance(value, dict):
            raise ValueError("attachments phải là object")
        for k, v in value.items():
            if k != "pdf":
                raise ValueError(f"attachments.{k}: khoá không có")
            _validate_attachments("attachments.pdf", v)
        return
    if key == "attachments.pdf":
        if not isinstance(value, dict):
            raise ValueError("attachments.pdf phải là object")
        vals = dict(value)
    elif key.startswith("attachments.pdf.") and key.count(".") == 2:
        vals = {key.rsplit(".", 1)[1]: value}
    else:
        raise ValueError(f"{key}: khoá không có")
    for k, v in vals.items():
        if k == "split":
            if not isinstance(v, bool):
                raise ValueError("attachments.pdf.split phải là true/false")
        elif k in _pdf_limits():
            lo, hi = _pdf_limits()[k]
            ok_type = isinstance(v, (int, float)) if k == "timeout_s" else isinstance(v, int)
            if isinstance(v, bool) or not ok_type or not lo <= v <= hi:
                raise ValueError(f"attachments.pdf.{k} phải là {'số' if k == 'timeout_s' else 'số nguyên'} trong {lo}..{hi}")
        else:
            raise ValueError(f"attachments.pdf.{k}: khoá không có")


_ADMIN_WATCH_NUM = {"interval_s": (15, 3600), "approval_wait_s": (0, 7 * 86400), "budget_warn_pct": (1, 100),
                    "sample_interval_s": (60, 86400), "history_days": (1, 365)}


def _validate_admin_watch(key: str, value: Any) -> None:
    if key == "admin_watch" and not isinstance(value, dict):
        raise ValueError("admin_watch phải là object")
    vals = dict(value) if key == "admin_watch" else {key.split(".", 1)[1]: value}
    for k, v in vals.items():
        if k == "enabled":
            if not isinstance(v, bool):
                raise ValueError("admin_watch.enabled phải là true/false")
        elif k in _ADMIN_WATCH_NUM:
            lo, hi = _ADMIN_WATCH_NUM[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise ValueError(f"admin_watch.{k} phải trong {lo}..{hi}")
        else:
            raise ValueError(f"admin_watch.{k}: khoá không có")


def _validate_admin_export(key: str, value: Any) -> None:
    import re as _re

    vals = dict(value) if key == "admin_export" and isinstance(value, dict) else {key.split(".", 1)[1]: value} if "." in key else {}
    if key == "admin_export" and not isinstance(value, dict):
        raise ValueError("admin_export phải là object")
    for k, v in vals.items():
        if k == "enabled" and not isinstance(v, bool):
            raise ValueError("admin_export.enabled phải là true/false")
        if k == "interval_s" and (isinstance(v, bool) or not isinstance(v, (int, float)) or not 10 <= v <= 3600):
            raise ValueError("admin_export.interval_s phải trong 10..3600")
        if k == "dir" and (not isinstance(v, str) or not v.startswith(("/", "~")) or "\x00" in v):
            raise ValueError("admin_export.dir phải là đường dẫn tuyệt đối")
        if k == "group" and v is not None and (not isinstance(v, str) or not _re.match(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$", v)):
            raise ValueError("admin_export.group không hợp lệ")
