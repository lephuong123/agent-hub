"""Kho SQLite (WAL) của hub. MỘT writer duy nhất là daemon (NFR-07).

Migration đơn giản: danh sách câu SQL theo phiên bản, áp dụng tuần tự, ghi `PRAGMA user_version`.
Bảng `events` là append-only: trigger chặn UPDATE/DELETE.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

from .events import HubEvent, iso

T = TypeVar("T")

MIGRATIONS: list[str] = [
    # v1 — M0
    """
    CREATE TABLE agents (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        home_path TEXT NOT NULL,
        model TEXT,
        effort TEXT,
        fallback_model TEXT,
        tool_policy TEXT NOT NULL DEFAULT '{}',
        mcp_servers TEXT NOT NULL DEFAULT '[]',
        limits TEXT NOT NULL DEFAULT '{}',
        workspace_default TEXT,
        status TEXT NOT NULL DEFAULT 'idle',
        current_run_id TEXT,
        config_revision INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        archived_at TEXT,
        deleted_at TEXT,
        purge_after TEXT,
        trash_path TEXT
    );
    CREATE TABLE agent_revisions (
        agent_id TEXT NOT NULL REFERENCES agents(id),
        revision INTEGER NOT NULL,
        config_snapshot TEXT NOT NULL,
        actor TEXT NOT NULL DEFAULT 'user',
        created_at TEXT NOT NULL,
        PRIMARY KEY (agent_id, revision)
    );
    CREATE TABLE sessions (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL REFERENCES agents(id),
        first_run_id TEXT,
        last_run_id TEXT,
        forked_from TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE runs (
        id TEXT PRIMARY KEY,
        task_id TEXT,
        agent_id TEXT NOT NULL REFERENCES agents(id),
        agent_config_revision INTEGER,
        kind TEXT NOT NULL DEFAULT 'adhoc',
        prompt TEXT,
        session_id TEXT,
        resumed_from_session TEXT,
        pid INTEGER,
        pid_start_time REAL,
        argv_redacted TEXT,
        cwd TEXT,
        system_prompt_hash TEXT,
        cli_version TEXT,
        model TEXT,
        max_budget_usd REAL,
        status TEXT NOT NULL,
        outcome TEXT,
        queued_at TEXT NOT NULL,
        started_at TEXT,
        ended_at TEXT,
        usage TEXT,
        model_usage TEXT,
        cost_usd REAL,
        cost_basis TEXT,
        duration_ms INTEGER,
        num_turns INTEGER,
        summary TEXT,
        error TEXT,
        permission_denials TEXT,
        terminal_reason TEXT,
        isolation_violations TEXT,
        raw_log_path TEXT,
        stderr_log_path TEXT,
        exit_code INTEGER
    );
    CREATE INDEX runs_agent ON runs(agent_id, queued_at);
    CREATE INDEX runs_status ON runs(status);
    CREATE TABLE events (
        epoch TEXT NOT NULL,
        seq INTEGER NOT NULL,
        ts TEXT NOT NULL,
        type TEXT NOT NULL,
        level TEXT NOT NULL,
        source TEXT NOT NULL,
        agent_id TEXT,
        team_id TEXT,
        task_id TEXT,
        run_id TEXT,
        session_id TEXT,
        subagent_id TEXT,
        payload TEXT NOT NULL,
        PRIMARY KEY (epoch, seq)
    );
    CREATE INDEX events_run ON events(run_id, epoch, seq);
    CREATE INDEX events_agent ON events(agent_id, ts);
    CREATE TRIGGER events_no_update BEFORE UPDATE ON events
        BEGIN SELECT RAISE(ABORT, 'events là append-only'); END;
    CREATE TRIGGER events_no_delete BEFORE DELETE ON events
        BEGIN SELECT RAISE(ABORT, 'events là append-only'); END;
    CREATE TABLE hub_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    # v2 — spike A-03: `total_cost_usd` sau --resume là LUỸ KẾ theo session → giữ mốc để tính chênh lệch
    """
    ALTER TABLE sessions ADD COLUMN cumulative_cost_usd REAL NOT NULL DEFAULT 0;
    ALTER TABLE runs ADD COLUMN session_cost_total_usd REAL;
    """,
    # v3 — M1 luồng A: registry MCP (FR-MC-01), audit append-only (FR-OB-08), signals (FR-LN-01 phần ghi),
    # idempotency cho MCP server (FR-MS-07)
    """
    CREATE TABLE mcp_servers (
        name TEXT PRIMARY KEY,
        transport TEXT NOT NULL,
        config TEXT NOT NULL,
        trust TEXT NOT NULL DEFAULT 'untrusted',
        tools_include TEXT NOT NULL DEFAULT '[]',
        tools_exclude TEXT NOT NULL DEFAULT '[]',
        annotations_cache TEXT,
        last_probe_at TEXT,
        probe_error TEXT,
        source TEXT NOT NULL DEFAULT 'manual',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        deleted_at TEXT,
        trash_path TEXT
    );
    CREATE TABLE audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        kind TEXT NOT NULL,
        actor TEXT NOT NULL,
        channel TEXT NOT NULL,
        agent_id TEXT,
        run_id TEXT,
        target TEXT,
        summary TEXT,
        data TEXT
    );
    CREATE INDEX audit_kind ON audit_log(kind, ts);
    CREATE INDEX audit_run ON audit_log(run_id);
    CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit_log
        BEGIN SELECT RAISE(ABORT, 'audit_log là append-only'); END;
    CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit_log
        BEGIN SELECT RAISE(ABORT, 'audit_log là append-only'); END;
    CREATE TABLE signals (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        team_id TEXT,
        run_id TEXT,
        task_id TEXT,
        kind TEXT NOT NULL,
        source TEXT NOT NULL,
        evidence TEXT NOT NULL DEFAULT '{}',
        processed_by_review_id TEXT,
        created_at TEXT NOT NULL
    );
    CREATE INDEX signals_agent ON signals(agent_id, created_at);
    CREATE TABLE idempotency_keys (
        key TEXT PRIMARY KEY,
        method TEXT NOT NULL,
        result TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    """,
    # v4 — M1 luồng B: phê duyệt thao tác phá huỷ (FR-RT-09, FR-SG-04), quyết định guard append-only (FR-SG-03/08),
    # resume/continue (FR-RT-05, FR-TK-14, FR-RT-19). Tài nguyên được bảo vệ nằm ở HUB_HOME/policy/ (FR-SG-05), không ở DB.
    """
    CREATE TABLE approval_requests (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        session_id TEXT,
        kind TEXT NOT NULL DEFAULT 'destructive',
        channel TEXT,
        tool_name TEXT NOT NULL,
        tool_input TEXT,
        tool_use_id TEXT,
        action_fingerprint TEXT NOT NULL,
        destructive_class TEXT,
        matched_rule TEXT,
        risk_level TEXT,
        reason TEXT,
        protected_resource_id TEXT,
        status TEXT NOT NULL,
        opened_at TEXT NOT NULL,
        waiting_human_at TEXT,
        reminder_count INTEGER NOT NULL DEFAULT 0,
        last_reminded_at TEXT,
        resolved_at TEXT,
        resolved_by TEXT,
        resolved_channel TEXT,
        wait_s REAL,
        note TEXT,
        false_positive INTEGER,
        ticket_used_at TEXT,
        ticket_run_id TEXT,
        resume_run_id TEXT
    );
    CREATE INDEX approvals_status ON approval_requests(status, opened_at);
    CREATE INDEX approvals_run ON approval_requests(run_id);
    CREATE INDEX approvals_session ON approval_requests(session_id, action_fingerprint);
    CREATE TABLE guard_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        run_id TEXT,
        agent_id TEXT,
        channel TEXT,
        tool_name TEXT NOT NULL,
        input_redacted TEXT,
        matched_rule TEXT,
        classifier TEXT NOT NULL DEFAULT 'static',
        verdict TEXT NOT NULL,
        action TEXT NOT NULL,
        reason TEXT,
        approval_request_id TEXT
    );
    CREATE INDEX guard_decisions_run ON guard_decisions(run_id, ts);
    CREATE TRIGGER guard_decisions_no_update BEFORE UPDATE ON guard_decisions
        BEGIN SELECT RAISE(ABORT, 'guard_decisions là append-only'); END;
    CREATE TRIGGER guard_decisions_no_delete BEFORE DELETE ON guard_decisions
        BEGIN SELECT RAISE(ABORT, 'guard_decisions là append-only'); END;
    ALTER TABLE runs ADD COLUMN parent_run_id TEXT;
    ALTER TABLE runs ADD COLUMN resume_reason TEXT;
    ALTER TABLE runs ADD COLUMN resume_ticket_id TEXT;
    ALTER TABLE runs ADD COLUMN waiting_approval_id TEXT;
    ALTER TABLE runs ADD COLUMN continued_in_run_id TEXT;
    ALTER TABLE runs ADD COLUMN human_wait_s REAL;
    CREATE INDEX runs_session ON runs(session_id, queued_at);
    """,
    # v5 — M2: steer (FR-RT-06) đếm theo run; takeover bằng Claude Code tương tác (FR-UI-10);
    # index cho firehose/ảnh chụp của TUI (`tui.snapshot`, FR-UI-01/09)
    """
    ALTER TABLE runs ADD COLUMN steer_count INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE runs ADD COLUMN takeover_of_run_id TEXT;
    CREATE INDEX events_type_ts ON events(type, ts);
    """,
    # v6 — M3: team (FR-TM-01..04), task + DAG + comment (FR-TK-02..13), run gắn task/team, lease/heartbeat (FR-TK-06),
    # workspace checkpoint/diff/revert (FR-RT-12), output có cấu trúc (FR-RT-14), subagent (FR-RT-13), clone (FR-AG-06)
    """
    CREATE TABLE teams (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        charter TEXT NOT NULL DEFAULT '',
        policies TEXT NOT NULL DEFAULT '{}',
        estop INTEGER NOT NULL DEFAULT 0,
        estop_reason TEXT,
        estop_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        archived_at TEXT,
        deleted_at TEXT,
        purge_after TEXT,
        trash_path TEXT
    );
    CREATE TABLE team_members (
        team_id TEXT NOT NULL REFERENCES teams(id),
        agent_id TEXT NOT NULL REFERENCES agents(id),
        role TEXT NOT NULL,
        max_in_progress INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        PRIMARY KEY (team_id, agent_id)
    );
    CREATE TABLE tasks (
        id TEXT PRIMARY KEY,
        team_id TEXT,
        assignee_agent_id TEXT,
        role TEXT,
        kind TEXT NOT NULL DEFAULT 'task',
        title TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        priority INTEGER NOT NULL DEFAULT 0,
        created_by TEXT NOT NULL DEFAULT 'human',
        workspace TEXT,
        overrides TEXT,
        result_schema TEXT,
        max_retries INTEGER,
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        rate_limit_hits INTEGER NOT NULL DEFAULT 0,
        review_rounds INTEGER NOT NULL DEFAULT 0,
        idempotency_key TEXT UNIQUE,
        block_reason TEXT,
        wait_reason TEXT,
        not_before TEXT,
        origin_task_id TEXT,
        decomposed INTEGER NOT NULL DEFAULT 0,
        plan_key TEXT,
        current_run_id TEXT,
        retry_from_run_id TEXT,
        claimed_at TEXT,
        lease_expires_at TEXT,
        last_heartbeat_at TEXT,
        result_summary TEXT,
        result_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        started_at TEXT,
        done_at TEXT,
        archived_at TEXT,
        deleted_at TEXT,
        purge_after TEXT
    );
    CREATE INDEX tasks_status ON tasks(status, priority, created_at);
    CREATE INDEX tasks_team ON tasks(team_id, status);
    CREATE INDEX tasks_origin ON tasks(origin_task_id);
    CREATE TABLE task_links (
        parent_id TEXT NOT NULL,
        child_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (parent_id, child_id)
    );
    CREATE INDEX task_links_child ON task_links(child_id);
    CREATE TABLE task_comments (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        author TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'comment',
        text TEXT NOT NULL,
        run_id TEXT,
        created_at TEXT NOT NULL
    );
    CREATE INDEX task_comments_task ON task_comments(task_id, created_at);
    ALTER TABLE runs ADD COLUMN team_id TEXT;
    ALTER TABLE runs ADD COLUMN run_opts TEXT;
    ALTER TABLE runs ADD COLUMN max_runtime_s REAL;
    ALTER TABLE runs ADD COLUMN lease_expires_at TEXT;
    ALTER TABLE runs ADD COLUMN last_heartbeat_at TEXT;
    ALTER TABLE runs ADD COLUMN workspace_key TEXT;
    ALTER TABLE runs ADD COLUMN checkpoint TEXT;
    ALTER TABLE runs ADD COLUMN diff TEXT;
    ALTER TABLE runs ADD COLUMN result_json TEXT;
    ALTER TABLE runs ADD COLUMN schema_valid INTEGER;
    ALTER TABLE runs ADD COLUMN subagent_stats TEXT;
    ALTER TABLE runs ADD COLUMN task_signal TEXT;
    ALTER TABLE runs ADD COLUMN reverted_at TEXT;
    CREATE INDEX runs_task ON runs(task_id, queued_at);
    CREATE INDEX runs_team ON runs(team_id, ended_at);
    CREATE INDEX events_task ON events(task_id, epoch, seq);
    ALTER TABLE agents ADD COLUMN subagents TEXT;
    ALTER TABLE agents ADD COLUMN result_schema TEXT;
    ALTER TABLE agents ADD COLUMN cloned_from TEXT;
    """,
    # v7 — M4-A lõi học: chỉ mục skill + pin (FR-LN-11, FR-SG-06), review job (FR-LN-02/03), proposal (FR-LN-04),
    # ledger append-only + snapshot content-addressed (FR-LN-06), dấu vân tay Signal (FR-LN-01), run fork (FR-RT-05)
    """
    CREATE TABLE skills (
        scope TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        path TEXT NOT NULL,
        created_by TEXT NOT NULL DEFAULT 'user',
        pinned INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'active',
        use_count INTEGER NOT NULL DEFAULT 0,
        last_used_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        deleted_at TEXT,
        purge_after TEXT,
        archived_path TEXT,
        PRIMARY KEY (scope, owner_id, name)
    );
    CREATE TABLE knowledge_pins (
        scope TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        target TEXT NOT NULL,
        ref TEXT NOT NULL,
        created_by TEXT NOT NULL DEFAULT 'user',
        created_at TEXT NOT NULL,
        PRIMARY KEY (scope, owner_id, target, ref)
    );
    CREATE TABLE review_jobs (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        trigger TEXT NOT NULL,
        signal_ids TEXT NOT NULL DEFAULT '[]',
        focus TEXT,
        status TEXT NOT NULL,
        source_run_id TEXT,
        source_session_id TEXT,
        run_id TEXT,
        not_before TEXT,
        reason TEXT,
        result TEXT,
        cost_usd REAL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        started_at TEXT,
        ended_at TEXT
    );
    CREATE INDEX review_jobs_agent ON review_jobs(agent_id, status);
    CREATE TABLE proposals (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        agent_id TEXT,
        team_id TEXT,
        target TEXT NOT NULL,
        op TEXT NOT NULL,
        target_ref TEXT,
        payload TEXT NOT NULL DEFAULT '{}',
        diff TEXT,
        size_chars INTEGER,
        rationale TEXT,
        evidence_signal_ids TEXT NOT NULL DEFAULT '[]',
        created_by TEXT NOT NULL,
        review_job_id TEXT,
        run_id TEXT,
        risk_class TEXT,
        status TEXT NOT NULL,
        block_reason TEXT,
        block_detail TEXT,
        absorbed_into TEXT,
        not_before TEXT,
        eval TEXT,
        ledger_entry_id TEXT,
        superseded_by TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX proposals_agent ON proposals(agent_id, created_at);
    CREATE INDEX proposals_status ON proposals(status, not_before);
    CREATE TABLE snapshots (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        scope TEXT NOT NULL,
        owner_id TEXT,
        target TEXT NOT NULL,
        target_ref TEXT,
        blob TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TRIGGER snapshots_no_delete BEFORE DELETE ON snapshots
        BEGIN SELECT RAISE(ABORT, 'snapshots là append-only'); END;
    CREATE TABLE ledger_entries (
        id TEXT PRIMARY KEY,
        proposal_id TEXT,
        scope TEXT NOT NULL,
        owner_id TEXT,
        agent_id TEXT,
        target TEXT NOT NULL,
        target_ref TEXT,
        op TEXT NOT NULL,
        risk_class TEXT,
        snapshot_id TEXT,
        before_blob TEXT,
        after_blob TEXT,
        blob_kind TEXT NOT NULL DEFAULT 'file',
        actor TEXT NOT NULL,
        reason TEXT,
        summary TEXT,
        applied_at TEXT NOT NULL,
        eval_before REAL,
        eval_after REAL,
        flags TEXT NOT NULL DEFAULT '[]',
        rolled_back_by TEXT,
        rollback_of TEXT,
        config_revision INTEGER
    );
    CREATE INDEX ledger_agent ON ledger_entries(agent_id, applied_at);
    CREATE INDEX ledger_target ON ledger_entries(scope, owner_id, target, target_ref, applied_at);
    CREATE TRIGGER ledger_no_delete BEFORE DELETE ON ledger_entries
        BEGIN SELECT RAISE(ABORT, 'ledger_entries là append-only'); END;
    CREATE TRIGGER ledger_core_immutable BEFORE UPDATE OF id, proposal_id, scope, owner_id, agent_id, target, target_ref, op, before_blob, after_blob, actor, applied_at, rollback_of ON ledger_entries
        BEGIN SELECT RAISE(ABORT, 'ledger_entries: trường lõi bất biến'); END;
    ALTER TABLE signals ADD COLUMN fingerprint TEXT;
    CREATE INDEX signals_fp ON signals(agent_id, kind, fingerprint);
    ALTER TABLE runs ADD COLUMN forked_from_session TEXT;
    """,
    # v8 — M4-B đánh giá & vận hành học: golden task do người quản lý (FR-LN-10, Q-07), eval gate + kết quả (FR-LN-10),
    # theo dõi hồi quy (FR-LN-17), digest (FR-LN-13), gợi ý golden task (Q-23)
    """
    CREATE TABLE IF NOT EXISTS golden_tasks (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        title TEXT,
        prompt TEXT NOT NULL,
        context TEXT,
        files TEXT,
        checker TEXT NOT NULL,
        output_schema TEXT,
        tags TEXT,
        source_run_id TEXT,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        archived_at TEXT,
        active INTEGER NOT NULL DEFAULT 1,
        version INTEGER NOT NULL DEFAULT 1
    );
    CREATE INDEX IF NOT EXISTS golden_agent ON golden_tasks(agent_id, active);
    CREATE TABLE IF NOT EXISTS golden_suggestions (
        run_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        reason TEXT,
        proposal_id TEXT,
        status TEXT NOT NULL DEFAULT 'open',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS eval_runs (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        proposal_id TEXT,
        ledger_entry_ids TEXT,
        status TEXT NOT NULL,
        samples INTEGER,
        before_score REAL,
        after_score REAL,
        drop_pct REAL,
        cost_usd REAL,
        reason TEXT,
        verdict TEXT,
        detail TEXT,
        created_at TEXT NOT NULL,
        finished_at TEXT
    );
    CREATE INDEX IF NOT EXISTS eval_runs_agent ON eval_runs(agent_id, created_at);
    CREATE TABLE IF NOT EXISTS eval_results (
        id TEXT PRIMARY KEY,
        eval_id TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        golden_task_id TEXT NOT NULL,
        golden_version INTEGER NOT NULL DEFAULT 1,
        variant TEXT NOT NULL,
        fingerprint TEXT,
        sample INTEGER NOT NULL DEFAULT 0,
        score REAL NOT NULL,
        passed INTEGER NOT NULL DEFAULT 0,
        outcome TEXT,
        run_id TEXT,
        judge_run_ids TEXT,
        cost_usd REAL,
        detail TEXT,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS eval_results_cache ON eval_results(agent_id, golden_task_id, fingerprint, created_at);
    CREATE INDEX IF NOT EXISTS eval_results_eval ON eval_results(eval_id);
    CREATE TABLE IF NOT EXISTS eval_entry_log (
        entry_id TEXT PRIMARY KEY,
        eval_id TEXT,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS regression_watch (
        entry_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        applied_at TEXT NOT NULL,
        target TEXT,
        target_ref TEXT,
        risk_class TEXT,
        unevaluated INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL,
        observed TEXT,
        baseline TEXT,
        reason TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS regression_agent ON regression_watch(agent_id, status);
    CREATE TABLE IF NOT EXISTS digests (
        id TEXT PRIMARY KEY,
        period_start TEXT NOT NULL,
        period_end TEXT NOT NULL,
        created_at TEXT NOT NULL,
        scheduled INTEGER NOT NULL DEFAULT 0,
        agent_id TEXT,
        counts TEXT,
        text TEXT NOT NULL,
        data TEXT,
        slack_status TEXT,
        tui_seen_at TEXT
    );
    """,
    # v9 — M4-B: actor của ledger entry trong theo dõi hồi quy (chỉ tự rollback thay đổi do vòng học/agent; của người → cảnh báo)
    """
    ALTER TABLE regression_watch ADD COLUMN actor TEXT;
    """,
    # v10 — M5-A: canary/shadow cho thay đổi tầng team/global/USER (FR-LN-16) + phiên bản tri thức gán theo agent (FR-RT-10)
    """
    CREATE TABLE IF NOT EXISTS tier_canaries (
        id TEXT PRIMARY KEY,
        proposal_id TEXT,
        ledger_entry_id TEXT,
        mode TEXT NOT NULL,
        scope TEXT NOT NULL,
        owner_id TEXT,
        target TEXT NOT NULL,
        target_ref TEXT,
        blob_kind TEXT,
        path TEXT,
        before_blob TEXT,
        after_blob TEXT,
        canary_agent_id TEXT,
        origin_agent_id TEXT,
        watch_agents TEXT,
        status TEXT NOT NULL,
        created_by TEXT,
        started_at TEXT NOT NULL,
        deadline TEXT,
        finished_at TEXT,
        reason TEXT,
        eval TEXT,
        observed TEXT,
        baseline TEXT
    );
    CREATE INDEX IF NOT EXISTS tier_canaries_status ON tier_canaries(status, path);
    """,
    # v11 — hardening SEC: bản chuẩn toàn vẹn policy/ + config.yaml (guard/integrity.py) — phát hiện/khôi phục ghi ngoài RPC
    """
    CREATE TABLE IF NOT EXISTS integrity_baseline (
        path TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        sha256 TEXT,
        content BLOB,
        updated_at TEXT NOT NULL
    );
    """,
    # v12 — hardening LRN (H-09, NFR-28/Q-10): retention 30 ngày cho events. `events` vẫn append-only, TRỪ hàng cũ hơn mốc
    # `retention_cutoff('events')` do job retention của daemon đặt (recovery.purge_retention). Không có mốc → không xoá được gì.
    """
    CREATE TABLE IF NOT EXISTS retention_cutoff (
        name TEXT PRIMARY KEY,
        cutoff TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    DROP TRIGGER IF EXISTS events_no_delete;
    CREATE TRIGGER events_no_delete BEFORE DELETE ON events
        WHEN OLD.ts >= COALESCE((SELECT cutoff FROM retention_cutoff WHERE name='events'), '')
        BEGIN SELECT RAISE(ABORT, 'events là append-only (chỉ job retention xoá được event quá hạn)'); END;
    """,
    # v13 — M7 MGR-CORE: hội thoại liên tục với điều phối viên (manager) theo kênh (session claude `--resume`) + tin nhắn.
    # Chỉ định manager nằm ở `hub_state.manager` (agent không ghi được hub.db) — không có bảng riêng.
    """
    CREATE TABLE IF NOT EXISTS manager_conversations (
        id TEXT PRIMARY KEY,
        channel TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        session_id TEXT,
        turns INTEGER NOT NULL DEFAULT 0,
        session_turns INTEGER NOT NULL DEFAULT 0,
        last_run_id TEXT,
        title TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        archived_at TEXT
    );
    CREATE INDEX IF NOT EXISTS manager_conv_channel ON manager_conversations(channel, updated_at);
    CREATE TABLE IF NOT EXISTS manager_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL REFERENCES manager_conversations(id),
        role TEXT NOT NULL,
        text TEXT NOT NULL,
        run_id TEXT,
        ts TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS manager_msg_conv ON manager_messages(conversation_id, id);
    """,
    # v14 — UX: câu hỏi có lựa chọn của agent (questions/). Agent trong task hỏi → điều phối viên (`with_manager`) → nếu không
    # chốt được thì người (`open`). Không có `expired` (không tự trả lời thay người). `resumed_at`: đã nối tiếp công việc sau khi trả lời.
    """
    CREATE TABLE IF NOT EXISTS questions (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        run_id TEXT,
        session_id TEXT,
        task_id TEXT,
        conversation_id TEXT,
        source TEXT NOT NULL,
        text TEXT NOT NULL,
        options TEXT NOT NULL DEFAULT '[]',
        multi INTEGER NOT NULL DEFAULT 0,
        allow_free_text INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL,
        routed_to TEXT NOT NULL,
        escalated_at TEXT,
        escalation_note TEXT,
        answer TEXT,
        answered_by TEXT,
        answered_channel TEXT,
        answered_at TEXT,
        resumed_at TEXT,
        resumed_run_id TEXT,
        reminder_count INTEGER NOT NULL DEFAULT 0,
        last_reminded_at TEXT,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS questions_status ON questions(status, created_at);
    CREATE INDEX IF NOT EXISTS questions_task ON questions(task_id);
    CREATE INDEX IF NOT EXISTS questions_run ON questions(run_id);
    """,
    # v15 — điều phối viên xin phép người (`ask_owner_permission`): thao tác CHỐT sẵn {kind, method, params, target}, hub thực hiện
    # với quyền người khi người chọn "Cho phép" (manager/owner_actions.py). NULL = câu hỏi thường.
    """
    ALTER TABLE questions ADD COLUMN action TEXT;
    """,
    # v16 — lịch chạy tự động (schedules/, docs/dev-notes/schedules.md). GỘP NHÁNH: phiên khác có thể cũng thêm migration sau v15 —
    # người gộp đánh số lại (giữ thứ tự, chỉ thêm cuối). `schedule_fires` = lịch sử từng lượt (fired/skipped/completed/failed).
    """
    CREATE TABLE IF NOT EXISTS schedules (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        target TEXT,
        prompt TEXT NOT NULL,
        expr TEXT NOT NULL,
        tz TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        paused_reason TEXT,
        paused_by TEXT,
        deliver_to TEXT NOT NULL DEFAULT '{}',
        budget_usd REAL,
        options TEXT NOT NULL DEFAULT '{}',
        created_by TEXT NOT NULL,
        last_run_at TEXT,
        last_run_id TEXT,
        last_task_id TEXT,
        last_status TEXT,
        next_run_at TEXT,
        anchor_at TEXT,
        fail_count INTEGER NOT NULL DEFAULT 0,
        run_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        deleted_at TEXT
    );
    CREATE INDEX IF NOT EXISTS schedules_due ON schedules(status, next_run_at);
    CREATE TABLE IF NOT EXISTS schedule_fires (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        schedule_id TEXT NOT NULL,
        due_at TEXT,
        fired_at TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT,
        manual INTEGER NOT NULL DEFAULT 0,
        run_id TEXT,
        task_id TEXT,
        cost_usd REAL,
        ended_at TEXT
    );
    CREATE INDEX IF NOT EXISTS schedule_fires_sched ON schedule_fires(schedule_id, id);
    CREATE INDEX IF NOT EXISTS schedule_fires_run ON schedule_fires(run_id);
    CREATE INDEX IF NOT EXISTS schedule_fires_task ON schedule_fires(task_id);
    """,
    # v17 — tìm kiếm hội thoại (session_search.py, docs/dev-notes/session-search.md): `session_messages` (tin đã che secret + bản gấp
    # dấu) + FTS5 `session_fts` (tokenizer chọn LÚC CHẠY: trigram nếu SQLite hỗ trợ, không thì unicode61 remove_diacritics 2) + trigger
    # đồng bộ, backfill từ runs/events/manager_messages hiện có. Là HÀM (không phải SQL tĩnh) vì cần dò tokenizer + che/gấp bằng Python.
    "session_search.migrate_v17",
    # v18 — hồ sơ phê duyệt (docs/dev-notes/approval-profiles.md): approval giao điều phối viên (`routed_to` manager|human|NULL = cũ,
    # hợp đồng với web/chat), lúc giao/chuyển người + ghi chú, đích của verdict (kiểm lại ranh giới khi điều phối viên quyết), hành vi
    # hết giờ giữ (`timeout_action`: NULL = wait/Q-04, `deny_and_continue` = agent đã nhận từ chối và chạy tiếp, approval vẫn mở).
    """
    ALTER TABLE approval_requests ADD COLUMN routed_to TEXT;
    ALTER TABLE approval_requests ADD COLUMN delegated_at TEXT;
    ALTER TABLE approval_requests ADD COLUMN escalated_at TEXT;
    ALTER TABLE approval_requests ADD COLUMN escalation_note TEXT;
    ALTER TABLE approval_requests ADD COLUMN verdict_targets TEXT;
    ALTER TABLE approval_requests ADD COLUMN timeout_action TEXT;
    CREATE INDEX IF NOT EXISTS approvals_routed ON approval_requests(routed_to, status);
    """,
    # v19 — graph memory (docs/dev-notes/plan-graph-memory.md): `mem_episodes`/`mem_entities`/`mem_facts` (scope + owner mọi hàng,
    # thời gian kép, `retracted_by` cho rollback theo hàng) + `mem_vectors` (tuỳ chọn, model+phiên bản mỗi vector) + FTS5 trên cột gấp
    # dấu (tokenizer chọn lúc chạy như v17). Là HÀM vì cần dò tokenizer. GỘP NHÁNH: nhánh khác thêm v19 → đánh số lại, không sửa cũ.
    "knowledge.graph.schema.migrate_v19",
    # v20 — graph memory PR quality (docs/dev-notes/graph-memory.md § PR quality): fact nào được ĐƯA cho run nào (prefetch vào tin user đầu /
    # tool memory_recall) → độ tin cậy cập nhật theo KẾT QUẢ run (run thành công → tăng; run có thay đổi bị tự rollback / nằm trong cửa sổ
    # hồi quy bị rollback / có correction → giảm). `outcome` NULL = chưa chốt; `delta` = mức đã cộng vào `mem_facts.confidence` (để đổi
    # up → down đúng một lần). Bảng dẫn xuất (ngoài ledger), như `hits`/`last_used`.
    """
    CREATE TABLE IF NOT EXISTS mem_fact_uses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fact_id TEXT NOT NULL,
        run_id TEXT,
        agent_id TEXT,
        channel TEXT NOT NULL,
        used_at TEXT NOT NULL,
        outcome TEXT,
        delta REAL NOT NULL DEFAULT 0,
        settled_at TEXT
    );
    CREATE INDEX IF NOT EXISTS mem_fact_uses_run ON mem_fact_uses(run_id);
    CREATE INDEX IF NOT EXISTS mem_fact_uses_open ON mem_fact_uses(outcome, used_at);
    CREATE INDEX IF NOT EXISTS mem_fact_uses_fact ON mem_fact_uses(fact_id);
    """,
    # v21 — tự đề xuất golden task (nhánh golden-suggestions đánh số lại sau v19/v20 của graph memory) từ task `done` (docs/dev-notes/golden-suggestions.md): `id` ngắn (nút/CLI/web), bản nháp
    # (task, tiêu đề, prompt, checker, hash prompt để chống trùng) và người/kênh/lúc quyết + golden task tạo ra.
    """
    ALTER TABLE golden_suggestions ADD COLUMN id TEXT;
    ALTER TABLE golden_suggestions ADD COLUMN task_id TEXT;
    ALTER TABLE golden_suggestions ADD COLUMN title TEXT;
    ALTER TABLE golden_suggestions ADD COLUMN prompt TEXT;
    ALTER TABLE golden_suggestions ADD COLUMN checker TEXT;
    ALTER TABLE golden_suggestions ADD COLUMN prompt_hash TEXT;
    ALTER TABLE golden_suggestions ADD COLUMN decided_by TEXT;
    ALTER TABLE golden_suggestions ADD COLUMN decided_channel TEXT;
    ALTER TABLE golden_suggestions ADD COLUMN decided_at TEXT;
    ALTER TABLE golden_suggestions ADD COLUMN golden_task_id TEXT;
    UPDATE golden_suggestions SET id='gs_' || lower(hex(randomblob(5))) WHERE id IS NULL;
    CREATE UNIQUE INDEX IF NOT EXISTS golden_suggestions_id ON golden_suggestions(id);
    CREATE INDEX IF NOT EXISTS golden_suggestions_hash ON golden_suggestions(prompt_hash);
    CREATE INDEX IF NOT EXISTS golden_suggestions_status ON golden_suggestions(status, agent_id);
    """,
    # v22 — hub đứng 3–14 s mỗi `manager.check_s` (docs/dev-notes/runs-live-index.md): câu "run đang sống của X" (`<cột>=? AND status IN
    # (queued,running,waiting_human)`) chưa có ANALYZE nên SQLite chọn `runs_agent`/`runs_session`/`runs_team` → duyệt TOÀN BỘ lịch sử run
    # của X, mỗi dòng đọc qua `prompt`+`argv_redacted` (> 1 trang 4 KB → trang tràn) để lấy `status`. Máy thiếu RAM → đọc đĩa ngẫu nhiên
    # vài MB trên luồng event loop. Index (<cột>, status) → chỉ chạm các run đang sống, chi phí không tăng theo lịch sử.
    """
    CREATE INDEX IF NOT EXISTS runs_agent_status ON runs(agent_id, status);
    CREATE INDEX IF NOT EXISTS runs_session_status ON runs(session_id, status);
    CREATE INDEX IF NOT EXISTS runs_team_status ON runs(team_id, status);
    """,
    # v23 — plugin Claude Code của agent (`--plugin-dir`, docs/dev-notes/agent-plugins.md)
    """
    ALTER TABLE agents ADD COLUMN plugins TEXT;
    """,
    # v24 — luồng việc (workstream, docs/dev-notes/workstreams.md): mỗi epic một luồng — hội thoại điều phối viên + task gắn luồng,
    # STATE.md của luồng (nạp lại khi session xoay), tick theo luồng. `tasks.manager_conversation_id` thay bản đồ `hub_state`
    # 200 mục (`manager_tracked.task_conv`) làm nguồn "hội thoại đã giao task". `read_upto` = id tin cuối người đã xem (web: chưa đọc).
    """
    CREATE TABLE workstreams (
        id TEXT PRIMARY KEY,
        key TEXT,
        title TEXT NOT NULL,
        sprint TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        state_md TEXT,
        state_updated_at TEXT,
        state_by TEXT,
        created_by TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        closed_at TEXT
    );
    CREATE INDEX workstreams_status ON workstreams(status, updated_at);
    ALTER TABLE manager_conversations ADD COLUMN workstream_id TEXT;
    ALTER TABLE manager_conversations ADD COLUMN read_upto INTEGER;
    CREATE INDEX manager_conversations_ws ON manager_conversations(workstream_id);
    ALTER TABLE tasks ADD COLUMN workstream_id TEXT;
    ALTER TABLE tasks ADD COLUMN manager_conversation_id TEXT;
    CREATE INDEX tasks_workstream ON tasks(workstream_id, status);
    """,
    # v25 — danh sách tài khoản Claude (accounts/, docs/dev-notes/plan-claude-accounts.md): token ở secret store `CLAUDE_ACCT_<ID>`, bảng
    # chỉ giữ nhãn + sha256 của token (nhận diện token đang dùng = tài khoản nào) + kết quả kiểm gần nhất. `runs.account_id` = tài khoản
    # đang dùng lúc spawn (`hub_state.claude_account_active`) — luồng rate-limit gắn hạn mức theo tài khoản.
    """
    CREATE TABLE claude_accounts (
        id TEXT PRIMARY KEY,
        label TEXT NOT NULL,
        token_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT,
        last_used_at TEXT,
        status TEXT NOT NULL DEFAULT 'unknown',
        last_error TEXT,
        checked_at TEXT
    );
    CREATE UNIQUE INDEX claude_accounts_hash ON claude_accounts(token_hash);
    ALTER TABLE runs ADD COLUMN account_id TEXT;
    CREATE INDEX runs_account ON runs(account_id, ended_at);
    """,
    # v26 — quản trị máy (admin_watch.py, docs/dev-notes/admin-users.md): lịch sử số liệu các hub trên máy cho hub ADMIN (biểu đồ
    # trang chi tiết user). CHỈ số/enum từ bản xuất đã lọc SPEC; giữ `admin_watch.history_days` (90) ngày — xoá bởi vòng nền của watcher.
    """
    CREATE TABLE IF NOT EXISTS admin_samples (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        ts_epoch REAL NOT NULL,
        user TEXT NOT NULL,
        hub_id TEXT,
        state TEXT NOT NULL,
        cost_today REAL,
        cost_month REAL,
        running INTEGER,
        queued INTEGER,
        failed_today INTEGER,
        approvals_open INTEGER,
        day_pct REAL
    );
    CREATE INDEX IF NOT EXISTS admin_samples_user_ts ON admin_samples(user, ts_epoch);
    CREATE INDEX IF NOT EXISTS admin_samples_ts ON admin_samples(ts_epoch);
    """,
    # v27 — ledger write-ahead (S8-B, docs/dev-notes/M4-A.md §"Ledger an toàn khi crash"): ý định ghi TRƯỚC khi đụng đích. `Ledger.apply`
    # ghi hàng này (cùng snapshot before) → ghi đích → commit entry + xoá hàng trong MỘT transaction. Hàng còn sót = daemon chết giữa chừng;
    # `Ledger.recover_pending` (Hub.start) đối chiếu: đích == after → hoàn tất entry; == before → bỏ; khác → `state='flagged'` + cảnh báo.
    # KHÔNG append-only (hàng bị xoá khi xong); `ledger_entries` vẫn append-only như cũ.
    """
    CREATE TABLE IF NOT EXISTS ledger_pending (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        path TEXT,
        agent_id TEXT,
        snapshot_id TEXT,
        before_blob TEXT,
        after_known INTEGER NOT NULL DEFAULT 1,
        after_sha TEXT,
        entry TEXT NOT NULL,
        change TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending',
        detail TEXT,
        created_at TEXT NOT NULL,
        flagged_at TEXT
    );
    CREATE INDEX IF NOT EXISTS ledger_pending_state ON ledger_pending(state, created_at);
    """,
    # v28 — mã yêu cầu `req_id` (L2, docs/dev-notes/plan-logging.md §3): nối lệnh của người/kênh → run → event → audit. Chỉ THÊM cột
    # nullable (dòng cũ = NULL). `events.req_id` không index (bảng lớn, ghi nóng — tra theo run_id); L3 thêm cột audit khác ở v29.
    """
    ALTER TABLE runs ADD COLUMN req_id TEXT;
    CREATE INDEX IF NOT EXISTS runs_req_id ON runs(req_id);
    ALTER TABLE audit_log ADD COLUMN req_id TEXT;
    CREATE INDEX IF NOT EXISTS audit_log_req_id ON audit_log(req_id);
    ALTER TABLE events ADD COLUMN req_id TEXT;
    """,
    # v29 — audit đầy đủ (L3, docs/dev-notes/plan-logging.md §4 A1–A5): kết quả (ok|error|denied) + mã lỗi + thời lượng, danh tính do
    # daemon chứng thực (`principal`) tách khỏi kênh client tự khai (`declared_channel`), phiên web đã băm (`session_ref`), ip (chỉ khi
    # qua public_origin), run của người gọi (agent/điều phối viên). Chỉ THÊM cột nullable; trigger append-only giữ nguyên. Chuỗi băm = L4.
    """
    ALTER TABLE audit_log ADD COLUMN outcome TEXT;
    ALTER TABLE audit_log ADD COLUMN error_code TEXT;
    ALTER TABLE audit_log ADD COLUMN duration_ms REAL;
    ALTER TABLE audit_log ADD COLUMN principal TEXT;
    ALTER TABLE audit_log ADD COLUMN declared_channel TEXT;
    ALTER TABLE audit_log ADD COLUMN session_ref TEXT;
    ALTER TABLE audit_log ADD COLUMN ip TEXT;
    ALTER TABLE audit_log ADD COLUMN caller_run_id TEXT;
    CREATE INDEX IF NOT EXISTS audit_log_principal_ts ON audit_log(principal, ts);
    CREATE INDEX IF NOT EXISTS audit_log_outcome_ts ON audit_log(outcome, ts);
    """,
    # v30 — chuỗi băm audit (L4, docs/dev-notes/plan-logging.md §4 A6; audit_chain.py): `row_hash = sha256(prev_hash ‖ canonical_json(các
    # cột cố định))`. Dòng trước v30 giữ NULL (không kiểm); dòng chuỗi đầu tiên nối `genesis:<sha256 dòng cuối trước v30>`. Trigger
    # `audit_no_update` (BEFORE UPDATE, mọi cột) đã chặn sửa cả hai cột mới — không cần trigger riêng.
    """
    ALTER TABLE audit_log ADD COLUMN prev_hash TEXT;
    ALTER TABLE audit_log ADD COLUMN row_hash TEXT;
    """,
    # v31 — lưu trữ audit (L5, docs/dev-notes/plan-logging.md §4 A9; audit_archive.py): `audit_log` vẫn append-only, TRỪ dòng có
    # id ≤ `hub_state['audit.archive_cutoff']` do job lưu trữ đặt NGAY TRƯỚC khi xoá (sau khi đã ghi file .jsonl.gz + manifest). Không có
    # mốc (mặc định — `audit.archive_after_days: 0`) → không xoá được dòng nào (giống v12 `retention_cutoff` của events).
    """
    DROP TRIGGER IF EXISTS audit_no_delete;
    CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit_log
        WHEN OLD.id > COALESCE((SELECT CAST(value AS INTEGER) FROM hub_state WHERE key='audit.archive_cutoff'), 0)
        BEGIN SELECT RAISE(ABORT, 'audit_log là append-only (chỉ job lưu trữ xoá được dòng id ≤ audit.archive_cutoff)'); END;
    """,
    # v32 — hiệu năng (đo trên bản sao hub.db thật 1,5 GB, 6.194 run): `list_runs` không lọc sắp theo queued_at và `cost_since`/`cost_today`
    # lọc ended_at đều quét cả bảng runs (~300 MB, phần lớn là cột diff) ngay trên event loop của daemon → mọi RPC/SSE khựng 0,2–3,7 s.
    # Chỉ THÊM index (không đổi dữ liệu): run.list 3,8 s → 5 ms, hub.status 55 → 3 ms.
    """
    CREATE INDEX IF NOT EXISTS runs_queued ON runs(queued_at);
    CREATE INDEX IF NOT EXISTS runs_ended ON runs(ended_at);
    CREATE INDEX IF NOT EXISTS runs_agent_ended ON runs(agent_id, ended_at);
    """,
    # v33 — lease theo file (workspace-parallel luồng E, `guard.repo_lock: files`, guard/leases.py): một hàng = một file (repo + đường dẫn
    # tương đối đã chuẩn hoá — `path` = '' là dấu ĐỘC QUYỀN cả repo cho lệnh Bash đổi trạng thái chung) do MỘT session giữ, kèm sha256 nội
    # dung đã biết. Ghi ở MỖI Edit/Write (guard.check + PostToolUse) nên dùng bảng (mỗi lần ghi một hàng, khoá chính = nguyên tử) thay
    # vì blob JSON trong hub_state. Trạng thái tạm của máy: gỡ theo vòng đời run, quét theo session còn sống.
    """
    CREATE TABLE IF NOT EXISTS file_leases (
        repo TEXT NOT NULL,
        path TEXT NOT NULL,
        rel TEXT NOT NULL,
        repo_key TEXT NOT NULL,
        session_id TEXT NOT NULL,
        run_id TEXT,
        agent_id TEXT,
        sha256 TEXT,
        pending INTEGER NOT NULL DEFAULT 0,
        acquired_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        expires_at REAL,
        PRIMARY KEY (repo, path)
    );
    CREATE INDEX IF NOT EXISTS file_leases_session ON file_leases(session_id);
    """,
    # v34: (v0.2.32) đổi dòng MCP nguồn hub sang nguồn claude tại chỗ (`mcp_client.schema.to_claude_source`). Từ v35 bảng registry bị
    # bỏ hẳn nên bước này thành no-op (module đã gỡ); DB cũ đi qua v34 rồi v35 như thường.
    """
    SELECT 1;
    """,
    # v35 — plan-mcp-claude-native PR7: hub bỏ lớp chính sách MCP (registry, gán theo agent, trust, include/exclude, annotations).
    # MCP bên thứ ba do claude quản lý theo tài khoản, MỌI agent dùng chung → xoá bảng registry + gỡ server gán theo agent (cột
    # `agents.mcp_servers` giữ lại cho tương thích đọc/ghi dòng cũ, luôn '[]'; gói chuyển hub / YAML cũ có trường này bị bỏ qua).
    """
    DROP TABLE IF EXISTS mcp_servers;
    UPDATE agents SET mcp_servers='[]' WHERE mcp_servers IS NULL OR mcp_servers <> '[]';
    """,
    # v36 — hiệu năng (plan-api-caching PR3; `scripts/explain_hot_queries.py` in EXPLAIN trước/sau). Chỉ THÊM index:
    # - `tasks(current_run_id)`: dispatcher dọn task kẹt `WHERE current_run_id = ?` mỗi vòng — trước là SCAN tasks.
    # - `runs(kind, queued_at)`: chi phí/đếm theo loại run trong ngày (curation, learning review, graph_extract) — trước đi `runs_queued`
    #   rồi lọc kind trên từng dòng của cả khoảng thời gian.
    # - `events(agent_id, epoch, seq)`: backfill của `events.subscribe` theo agent (`Hub.backfill` → `query_events(agent_id, epoch,
    #   since_seq)`) — trước đi khoá chính (epoch, seq) và đọc event của MỌI agent sau mốc. Bảng ghi nhiều nhất: chỉ thêm đúng index này.
    # `runs(ended_at)`, `runs(agent_id, ended_at)` đã có từ v32.
    """
    CREATE INDEX IF NOT EXISTS tasks_current_run ON tasks(current_run_id);
    CREATE INDEX IF NOT EXISTS runs_kind_queued ON runs(kind, queued_at);
    CREATE INDEX IF NOT EXISTS events_agent_epoch_seq ON events(agent_id, epoch, seq);
    """,
    # v37 — runtime theo agent (plan-codex-grok-runtime): NULL = claude (dòng cũ). Python để chạy lại an toàn (cột đã có → bỏ qua)
    "store.migrate_v37_agents_runtime",
    # v38 — provider model (plan-local-models PR1, providers.py): runs.provider (cloud|ollama; NULL = cloud), runs.fail_code (lý do lỗi có
    # cấu trúc: provider_unavailable|model_not_found — không dò regex chữ), sessions.provider + sessions.data_policy (GHIM: resume/fork
    # giữ provider/nhãn của session), agents.provider + agents.data_policy. Python để chạy lại an toàn (cột đã có → bỏ qua)
    "store.migrate_v38_providers",
    # v39 — riêng tư local_only (plan-local-models PR5, privacy.py): nhãn DÍNH `data_label` trên runs/tasks/task_comments/questions/
    # approval_requests/skills/ledger_entries/mem_facts|mem_entities|mem_episodes, bảng `knowledge_labels` (nhãn theo MỤC memory) + trigger
    # dán nhãn (mọi writer). Không writer nào đặt lại NULL ngoài `privacy.declassify` (người). Python để chạy lại an toàn.
    "store.migrate_v39_privacy",
    # v40 — hiệu năng (docs/dev-notes/perf-audit-2026-12-06.md): `auth._recent_runs` chạy trong `_caller_for` của MỌI RPC qua socket
    # (`WHERE pid IS NOT NULL AND started_at >= ?`) — trước là SCAN runs (~1,3 s khi trang DB nguội trên hub 7k run). Index một phần chỉ
    # chứa run có pid.
    """
    CREATE INDEX IF NOT EXISTS runs_started_pid ON runs(started_at) WHERE pid IS NOT NULL;
    """,
    # v41 — Studio nhiều người (plan-studio-portal S6, studio/permissions.py): `manager_conversations.created_by` = principal người tạo
    # hội thoại (`portal:<realm>:<account>`; NULL = hội thoại cũ/nhịp/lịch/local). Python để chạy lại an toàn.
    "store.migrate_v41_conv_creator",
    # v42 — hiệu năng: `learning_ops/regression.metrics` hỏi `signals WHERE run_id IN (…) AND kind IN (…)` cho MỖI entry đang theo dõi —
    # trước là SCAN signals (chạy trên event loop daemon; cùng watch tồn đọng làm daemon đứng hàng phút, 2026-12-07).
    """
    CREATE INDEX IF NOT EXISTS signals_run ON signals(run_id, kind);
    """,
    # v43 — đo thời gian chờ (docs/dev-notes/workspace-parallel.md "Đo thời gian chờ — 2026-12"): `tasks.wait_since` = lúc `wait_reason`
    # hiện tại bắt đầu + bảng `task_waits` (một hàng = một quãng chờ: task, lý do, bắt đầu, kết thúc) cho báo cáo "thời gian task không
    # chạy theo lý do". Duy trì bằng TRIGGER (mọi writer của `wait_reason`: TaskService, dispatcher, hub_transfer SQL thô). Python để chạy
    # lại an toàn (cột đã có → bỏ qua).
    "store.migrate_v43_task_waits",
    # v44 — tài khoản theo runtime (PR-D0): `runs.runtime` (claude|codex|grok) + `runs.account_key` (`<kind>:<id>`, vd `claude:a_1234abcd`,
    # `claude:_default`, `codex:machine`) + index (account_key, ended_at). `runs.account_id` từ nay CHỈ là tài khoản Claude (NULL cho run
    # codex/grok). Backfill: xem `migrate_v44_runs_account_key`. Python để chạy lại an toàn.
    "store.migrate_v44_runs_account_key",
    # v45 — DB phình (plan-parallel-perf-mcp-accounts §A.3): retention THEO LOẠI event. Trigger `events_no_delete` (v12) thêm mốc riêng
    # theo loại `retention_cutoff('events:<type>')` — job retention (recovery.purge_retention) đặt mốc ngắn (`retention.events_debug_days`)
    # cho loại debug/detail + loại ồn (`hook.event`, `usage.tick`…) rồi mới xoá; vẫn KHÔNG ai khác xoá được event (không có mốc → không
    # xoá). + index `signals(kind, created_at)` cho `report` (đếm signal theo kỳ) và golden `_touch_index` (trước: SCAN signals).
    """
    DROP TRIGGER IF EXISTS events_no_delete;
    CREATE TRIGGER events_no_delete BEFORE DELETE ON events
        WHEN OLD.ts >= COALESCE((SELECT cutoff FROM retention_cutoff WHERE name='events'), '')
         AND OLD.ts >= COALESCE((SELECT cutoff FROM retention_cutoff WHERE name='events:' || OLD.type), '')
        BEGIN SELECT RAISE(ABORT, 'events là append-only (chỉ job retention xoá được event quá hạn)'); END;
    CREATE INDEX IF NOT EXISTS signals_kind_created ON signals(kind, created_at);
    """,
    # v46 — MCP tầng hub (plan-parallel-perf-mcp-accounts §C, đảo một phần PR7): bảng `hub_mcp` = server MCP do cfharness quản lý, nạp vào
    # mcp.json của run (claude/codex/grok) sau `secrets.resolve`. env/headers CHỈ giữ `${SECRET}` hoặc chữ thường không bí mật — không bao
    # giờ token OAuth (server OAuth phát tán sang cấu hình claude của từng tài khoản, `mode=accounts`). Python để chạy lại an toàn.
    "store.migrate_v46_hub_mcp",
    "store.migrate_v47_shared_oauth",
]


_WAIT_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"  # cùng định dạng `events.iso()` (ms, Z)
TASK_WAIT_TRIGGERS = (
    f"""CREATE TRIGGER IF NOT EXISTS task_wait_upd AFTER UPDATE OF wait_reason ON tasks WHEN NEW.wait_reason IS NOT OLD.wait_reason
        BEGIN
          UPDATE task_waits SET ended_at={_WAIT_NOW} WHERE task_id=NEW.id AND ended_at IS NULL;
          INSERT INTO task_waits(task_id, reason, started_at) SELECT NEW.id, NEW.wait_reason, {_WAIT_NOW} WHERE NEW.wait_reason IS NOT NULL;
          UPDATE tasks SET wait_since=CASE WHEN NEW.wait_reason IS NULL THEN NULL ELSE {_WAIT_NOW} END WHERE id=NEW.id;
        END""",
    f"""CREATE TRIGGER IF NOT EXISTS task_wait_ins AFTER INSERT ON tasks WHEN NEW.wait_reason IS NOT NULL
        BEGIN
          INSERT INTO task_waits(task_id, reason, started_at) VALUES (NEW.id, NEW.wait_reason, {_WAIT_NOW});
          UPDATE tasks SET wait_since={_WAIT_NOW} WHERE id=NEW.id;
        END""",
)


def migrate_v43_task_waits(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "wait_since" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN wait_since TEXT")
    conn.execute("CREATE TABLE IF NOT EXISTS task_waits (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, reason TEXT NOT NULL, "
                 "started_at TEXT NOT NULL, ended_at TEXT)")
    conn.execute("CREATE INDEX IF NOT EXISTS task_waits_started ON task_waits(started_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS task_waits_open ON task_waits(task_id) WHERE ended_at IS NULL")
    for sql in TASK_WAIT_TRIGGERS:
        conn.execute(sql)
    # task đang chờ lúc nâng cấp: mốc bắt đầu = updated_at (lần ghi cuối — xấp xỉ tốt nhất có được)
    conn.execute("UPDATE tasks SET wait_since=COALESCE(updated_at, " + _WAIT_NOW + ") WHERE wait_reason IS NOT NULL AND wait_since IS NULL")
    conn.execute("INSERT INTO task_waits(task_id, reason, started_at) SELECT id, wait_reason, wait_since FROM tasks "
                 "WHERE wait_reason IS NOT NULL AND id NOT IN (SELECT task_id FROM task_waits WHERE ended_at IS NULL)")


def migrate_v41_conv_creator(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(manager_conversations)")}
    if "created_by" not in cols:
        conn.execute("ALTER TABLE manager_conversations ADD COLUMN created_by TEXT")


def migrate_v37_agents_runtime(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(agents)")}
    if "runtime" not in cols:
        conn.execute("ALTER TABLE agents ADD COLUMN runtime TEXT")


def migrate_v38_providers(conn: sqlite3.Connection) -> None:
    for table, cols in (("runs", ("provider", "fail_code")), ("sessions", ("provider", "data_policy")), ("agents", ("provider", "data_policy"))):
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for c in cols:
            if c not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {c} TEXT")

PRIVACY_LABEL_TABLES = ("runs", "tasks", "task_comments", "questions", "approval_requests", "skills", "ledger_entries",
                        "mem_facts", "mem_entities", "mem_episodes")
# CASE + json_valid: run_opts hỏng không bao giờ làm hỏng INSERT (json_extract ném lỗi trên JSON sai)
_RUN_LBL = "(NEW.data_label IS NOT NULL OR (CASE WHEN json_valid(NEW.run_opts) THEN json_extract(NEW.run_opts, '$.data_policy') END) IS NOT NULL)"
PRIVACY_TRIGGERS = (
    f"""CREATE TRIGGER IF NOT EXISTS privacy_runs_ins AFTER INSERT ON runs WHEN NEW.data_label IS NULL AND {_RUN_LBL}
        BEGIN UPDATE runs SET data_label='local_only' WHERE id=NEW.id; END""",
    f"""CREATE TRIGGER IF NOT EXISTS privacy_runs_task AFTER INSERT ON runs WHEN NEW.task_id IS NOT NULL AND {_RUN_LBL}
        BEGIN UPDATE tasks SET data_label='local_only' WHERE id=NEW.task_id AND data_label IS NULL; END""",
    """CREATE TRIGGER IF NOT EXISTS privacy_runs_task_upd AFTER UPDATE OF data_label ON runs WHEN NEW.task_id IS NOT NULL AND NEW.data_label IS NOT NULL
        BEGIN UPDATE tasks SET data_label='local_only' WHERE id=NEW.task_id AND data_label IS NULL; END""",
    """CREATE TRIGGER IF NOT EXISTS privacy_comments_ins AFTER INSERT ON task_comments WHEN NEW.data_label IS NULL AND (
            EXISTS (SELECT 1 FROM runs WHERE id=NEW.run_id AND data_label IS NOT NULL)
            OR EXISTS (SELECT 1 FROM tasks WHERE id=NEW.task_id AND data_label IS NOT NULL))
        BEGIN UPDATE task_comments SET data_label='local_only' WHERE id=NEW.id; END""",
    """CREATE TRIGGER IF NOT EXISTS privacy_questions_ins AFTER INSERT ON questions WHEN NEW.data_label IS NULL AND (
            EXISTS (SELECT 1 FROM runs WHERE id=NEW.run_id AND data_label IS NOT NULL)
            OR EXISTS (SELECT 1 FROM sessions WHERE id=NEW.session_id AND data_policy IS NOT NULL)
            OR EXISTS (SELECT 1 FROM tasks WHERE id=NEW.task_id AND data_label IS NOT NULL))
        BEGIN UPDATE questions SET data_label='local_only' WHERE id=NEW.id; END""",
    """CREATE TRIGGER IF NOT EXISTS privacy_approvals_ins AFTER INSERT ON approval_requests WHEN NEW.data_label IS NULL AND (
            EXISTS (SELECT 1 FROM runs WHERE id=NEW.run_id AND data_label IS NOT NULL)
            OR EXISTS (SELECT 1 FROM sessions WHERE id=NEW.session_id AND data_policy IS NOT NULL))
        BEGIN UPDATE approval_requests SET data_label='local_only' WHERE id=NEW.id; END""",
)


def migrate_v39_privacy(conn: sqlite3.Connection) -> None:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in PRIVACY_LABEL_TABLES:
        if table not in tables:
            continue
        if "data_label" not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN data_label TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS knowledge_labels (
        scope TEXT NOT NULL, owner_id TEXT NOT NULL, kind TEXT NOT NULL, entry_sha TEXT NOT NULL, label TEXT NOT NULL,
        ledger_entry_id TEXT, created_at TEXT NOT NULL, PRIMARY KEY (scope, owner_id, kind, entry_sha))""")
    # run local_only cũ (PR1–PR4: run_opts.data_policy) → nhãn cột; task của chúng cũng vậy
    conn.execute("UPDATE runs SET data_label='local_only' WHERE data_label IS NULL AND "
                 "(CASE WHEN json_valid(run_opts) THEN json_extract(run_opts, '$.data_policy') END) IS NOT NULL")
    conn.execute("UPDATE tasks SET data_label='local_only' WHERE data_label IS NULL AND id IN "
                 "(SELECT task_id FROM runs WHERE data_label IS NOT NULL AND task_id IS NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS runs_data_label ON runs(data_label) WHERE data_label IS NOT NULL")
    for t in PRIVACY_TRIGGERS:
        conn.execute(t)


def migrate_v44_runs_account_key(conn: sqlite3.Connection) -> None:
    """Backfill (chỉ run đã spawn — `started_at` có giá trị; run chưa spawn chưa có tài khoản):
    - `runtime`: `account_id` dạng `codex:…`/`grok:…` (từ v0.2.4x) → runtime đó; không thì tên binary `argv_redacted[0]` chứa
      `codex`/`grok` (binary khác → claude); không có argv thì `agents.runtime` hiện tại (NULL → claude).
    - `account_key`: `codex:…`/`grok:…` giữ nguyên; run claude provider cloud → `claude:<account_id | _default>` (NULL = spawn lúc chưa
      cấu hình tài khoản — đúng khoá cổng `_default` của dispatcher); run model local / codex·grok cũ không biết tài khoản → NULL.
    - `account_id` của run KHÔNG phải claude → NULL (bản cũ ghi nhầm tài khoản Claude đang dùng cho run codex/grok → chi phí "hôm nay"
      của tài khoản Claude bị cộng nhầm)."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
    for c in ("runtime", "account_key"):
        if c not in have:
            conn.execute(f"ALTER TABLE runs ADD COLUMN {c} TEXT")
    argv0 = "lower(CASE WHEN json_valid(r.argv_redacted) THEN COALESCE(json_extract(r.argv_redacted, '$[0]'), '') ELSE '' END)"
    conn.execute(f"""UPDATE runs AS r SET runtime = CASE
            WHEN r.account_id LIKE 'codex:%' THEN 'codex'
            WHEN r.account_id LIKE 'grok:%' THEN 'grok'
            WHEN {argv0} LIKE '%codex%' THEN 'codex'
            WHEN {argv0} LIKE '%grok%' THEN 'grok'
            WHEN {argv0} <> '' THEN 'claude'
            ELSE COALESCE((SELECT a.runtime FROM agents a WHERE a.id = r.agent_id AND a.runtime IN ('claude', 'codex', 'grok')), 'claude') END
        WHERE r.runtime IS NULL AND r.started_at IS NOT NULL""")
    conn.execute("""UPDATE runs SET account_key = CASE
            WHEN account_id LIKE 'codex:%' OR account_id LIKE 'grok:%' THEN account_id
            WHEN runtime = 'claude' AND COALESCE(provider, 'cloud') = 'cloud' THEN 'claude:' || COALESCE(account_id, '_default')
            END
        WHERE account_key IS NULL AND started_at IS NOT NULL""")
    conn.execute("UPDATE runs SET account_id = NULL WHERE account_id IS NOT NULL AND COALESCE(runtime, 'claude') <> 'claude'")
    conn.execute("CREATE INDEX IF NOT EXISTS runs_account_key ON runs(account_key, ended_at)")


def migrate_v46_hub_mcp(conn: sqlite3.Connection) -> None:
    """Bảng `hub_mcp` (mcp_client/hub_layer.py). `scope` = all|agents (`agents` = JSON danh sách id); `runtimes` = JSON danh sách
    claude|codex|grok|gemini; `mode` = run (nạp vào mcp.json của run) | accounts (phát tán `claude mcp add --scope user` sang cấu hình
    claude của từng tài khoản — server OAuth, hub không giữ token)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS hub_mcp (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, "
        "transport TEXT NOT NULL CHECK (transport IN ('stdio','http','sse')), command TEXT, args TEXT NOT NULL DEFAULT '[]', url TEXT, "
        "env TEXT NOT NULL DEFAULT '{}', headers TEXT NOT NULL DEFAULT '{}', scope TEXT NOT NULL DEFAULT 'all' CHECK (scope IN ('all','agents')), "
        "agents TEXT NOT NULL DEFAULT '[]', runtimes TEXT NOT NULL DEFAULT '[\"claude\",\"codex\",\"grok\",\"gemini\"]', "
        "mode TEXT NOT NULL DEFAULT 'run' CHECK (mode IN ('run','accounts')), local_ok INTEGER NOT NULL DEFAULT 0, "
        "require_approval INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1, description TEXT, created_by TEXT, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")


def migrate_v47_shared_oauth(conn: sqlite3.Connection) -> None:
    """Mở rộng CHECK của mode. Giữ nguyên cấu hình, id và thời điểm của từng server."""
    conn.execute(
        "CREATE TABLE hub_mcp_new (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, "
        "transport TEXT NOT NULL CHECK (transport IN ('stdio','http','sse')), command TEXT, args TEXT NOT NULL DEFAULT '[]', url TEXT, "
        "env TEXT NOT NULL DEFAULT '{}', headers TEXT NOT NULL DEFAULT '{}', scope TEXT NOT NULL DEFAULT 'all' CHECK (scope IN ('all','agents')), "
        "agents TEXT NOT NULL DEFAULT '[]', runtimes TEXT NOT NULL DEFAULT '[\"claude\",\"codex\",\"grok\",\"gemini\"]', "
        "mode TEXT NOT NULL DEFAULT 'run' CHECK (mode IN ('run','accounts','oauth')), local_ok INTEGER NOT NULL DEFAULT 0, "
        "require_approval INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1, description TEXT, created_by TEXT, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
    conn.execute("INSERT INTO hub_mcp_new SELECT * FROM hub_mcp")
    conn.execute("DROP TABLE hub_mcp")
    conn.execute("ALTER TABLE hub_mcp_new RENAME TO hub_mcp")


# Migration bằng Python: phần tử MIGRATIONS là "module.hàm" trong gói cfharness (không khoảng trắng) với một trong các tiền tố này.
PY_MIGRATION_PREFIXES = ("session_search.", "knowledge.graph.schema.", "store.")


def is_py_migration(sql: str) -> bool:
    return sql.startswith(PY_MIGRATION_PREFIXES) and not any(c.isspace() for c in sql)

JSON_COLS = {
    "agents": ("tool_policy", "mcp_servers", "limits", "subagents", "result_schema", "plugins"),
    "runs": ("argv_redacted", "usage", "model_usage", "permission_denials", "isolation_violations",
             "run_opts", "checkpoint", "diff", "result_json", "subagent_stats", "task_signal"),  # M3: 6 cột cuối
    # M3
    "teams": ("policies",),
    "tasks": ("workspace", "overrides", "result_schema", "result_json"),
    # M4-A
    "review_jobs": ("signal_ids", "result"),
    "proposals": ("payload", "evidence_signal_ids", "eval"),
    "ledger_entries": ("flags",),
    "ledger_pending": ("entry", "change"),
    # M5-A
    "tier_canaries": ("watch_agents", "eval", "observed", "baseline"),
    # UX — câu hỏi
    "questions": ("options", "answer", "action"),
}


def now_iso() -> str:
    return iso()


def _dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def _mask_secrets(v: Any) -> Any:
    """H-12 (SEC): che theo GIÁ TRỊ secret hub biết (redact.register_secret_values); không có secret → trả nguyên."""
    from .redact import mask_obj

    return mask_obj(v)


READ_WORKERS = 2  # số luồng đọc của `Store.read` (mỗi luồng một kết nối chỉ đọc riêng)


class Store:
    """Kho SQLite của hub.

    Kết nối GHI (`_wconn`) dùng trên luồng event loop của daemon như trước. `Store.read(fn, …)` chạy `fn` trên một luồng đọc riêng
    (`ThreadPoolExecutor` `READ_WORKERS` luồng, mỗi luồng giữ một kết nối `mode=ro`): trong luồng đó `store.conn` trả kết nối CHỈ ĐỌC,
    nên mọi code đọc qua `store.conn` (kể cả service gọi `self.hub.store.conn`) tự đọc qua kết nối ấy mà không phải sửa. Ghi nhầm
    từ luồng đọc → `sqlite3.OperationalError: attempt to write a readonly database` (không bao giờ có writer thứ hai).

    Đọc-thấy-ghi: kết nối ghi ở chế độ autocommit (`isolation_level=None`), mỗi câu lệnh ngoài `tx()` commit ngay; `tx()` là context
    manager đồng bộ, không giữ qua `await`. Vậy mọi lần ghi xảy ra TRƯỚC khi handler gọi `read()` (cùng luồng event loop) đã commit,
    và kết nối chỉ đọc (WAL, autocommit — mỗi câu lệnh mở snapshot mới) thấy chúng."""

    _tls = threading.local()  # dự phòng cho bản tạo bằng `__new__` (test) — KHÔNG bao giờ gán; mỗi bản thật có `_tls` riêng

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._wconn = sqlite3.connect(str(self.path), isolation_level=None, check_same_thread=False)
        self._wconn.row_factory = sqlite3.Row
        self._wconn.execute("PRAGMA journal_mode=WAL")
        self._wconn.execute("PRAGMA synchronous=NORMAL")
        self._wconn.execute("PRAGMA foreign_keys=ON")
        self._wconn.execute("PRAGMA busy_timeout=5000")
        self._tls = threading.local()  # luồng đọc: `_tls.ro` = kết nối chỉ đọc của luồng đó
        self._ro_lock = threading.Lock()
        self._ro_conns: list[sqlite3.Connection] = []
        self._read_pool: ThreadPoolExecutor | None = None
        self._closed = False
        self._event_changes = 0  # dòng do `insert_event` ghi (trừ khỏi `write_changes`)
        self.migrate()

    @property
    def conn(self) -> sqlite3.Connection:
        """Kết nối ghi — TRỪ khi đang ở luồng đọc của `read()` (khi đó là kết nối chỉ đọc của luồng)."""
        return getattr(self._tls, "ro", None) or self._wconn

    @conn.setter
    def conn(self, value: sqlite3.Connection) -> None:
        self._wconn = value

    def close(self) -> None:
        self.close_readers()
        self._wconn.close()

    @property
    def write_changes(self) -> int:
        """Số dòng TRẠNG THÁI kết nối GHI đã INSERT/UPDATE/DELETE từ lúc mở (`sqlite3_total_changes`) TRỪ dòng do `insert_event` ghi —
        bộ đếm rẻ để biết "trạng thái hub (runs/approvals/questions/tasks/agents/hub_state…) đã đổi chưa" (khoá cache `tui.snapshot`):
        stream event (message.delta…) không làm nó tăng. Daemon là writer duy nhất nên mọi ghi của hub đều qua kết nối này."""
        return int(self._wconn.total_changes) - getattr(self, "_event_changes", 0)

    def count_agents(self, *, include_archived: bool = False) -> int:
        """Số agent (`COUNT(*)`, không nạp dòng)."""
        sql = "SELECT COUNT(*) FROM agents" + ("" if include_archived else " WHERE archived_at IS NULL")
        return int(self.conn.execute(sql).fetchone()[0])

    # ------------------------------------------------------------------ đọc ngoài event loop
    @property
    def can_offload(self) -> bool:
        """Có chạy `read()` trên luồng riêng được không: cần file DB thật ở chế độ WAL (đọc song song với writer)."""
        ok = getattr(self, "_can_offload", None)
        if ok is None:
            ok = str(self.path) not in ("", ":memory:") and self.journal_mode.lower() == "wal"
            self._can_offload = ok
        return ok

    def _open_reader(self) -> None:
        """Initializer của luồng đọc: mở kết nối `mode=ro` riêng cho luồng (URI từ `as_uri()` — đường dẫn có ký tự đặc biệt vẫn đúng)."""
        c = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None, check_same_thread=False, timeout=5.0)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        with self._ro_lock:
            self._ro_conns.append(c)
        self._tls.ro = c

    def _reader_pool(self) -> ThreadPoolExecutor:
        with self._ro_lock:
            if self._closed:
                raise RuntimeError("store đã đóng")
            if self._read_pool is None:
                self._read_pool = ThreadPoolExecutor(max_workers=READ_WORKERS, thread_name_prefix="cfh-db-read", initializer=self._open_reader)
            return self._read_pool

    async def read(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Chạy `fn(*args, **kwargs)` trên luồng đọc (kết nối chỉ đọc) và chờ kết quả mà không chặn event loop.

        `fn` phải là hàm ĐỒNG BỘ chỉ đọc DB qua `store.conn` và không đụng trạng thái trong RAM dùng chung (bus, RunManager…).
        Contextvar (người gọi `auth.CURRENT_CALLER`, `trace.REQ_CTX`) được chép sang luồng. DB không đọc song song được
        (`can_offload` False) → chạy tại chỗ như trước."""
        if not self.can_offload:
            return fn(*args, **kwargs)
        loop = asyncio.get_running_loop()
        ctx = contextvars.copy_context()
        return await loop.run_in_executor(self._reader_pool(), functools.partial(ctx.run, fn, *args, **kwargs))

    def close_readers(self) -> None:
        """Dừng luồng đọc (chờ lượt đọc đang chạy xong, huỷ lượt chưa chạy) rồi đóng các kết nối chỉ đọc. Gọi lại nhiều lần vô hại."""
        if not hasattr(self, "_ro_lock"):  # bản tạo bằng `__new__` (test) — chưa từng có luồng đọc
            return
        with self._ro_lock:
            self._closed = True
            pool, self._read_pool = self._read_pool, None
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
        with self._ro_lock:
            conns, self._ro_conns = self._ro_conns, []
        for c in conns:
            try:
                c.close()
            except sqlite3.Error:  # pragma: no cover — best-effort khi tắt
                pass

    # ------------------------------------------------------------------ infra
    @property
    def schema_version(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    @property
    def journal_mode(self) -> str:
        return str(self.conn.execute("PRAGMA journal_mode").fetchone()[0])

    def migrate(self) -> int:
        """Chạy các migration còn thiếu. Phiên bản được đọc LẠI bên trong `BEGIN IMMEDIATE` của từng bước: nhiều tiến trình
        cùng mở một DB cũ thì tiến trình đến sau thấy `user_version` đã nâng và bỏ qua, không chạy lại migration."""
        while True:
            with self.tx():
                cur = self.schema_version
                if cur >= len(MIGRATIONS):
                    break
                i, sql = cur + 1, MIGRATIONS[cur]
                if is_py_migration(sql):  # migration bằng Python (v17, v19): "module.hàm" trong gói cfharness
                    import importlib

                    mod, fn = sql.rsplit(".", 1)
                    getattr(importlib.import_module(f"{__package__}.{mod}"), fn)(self.conn)
                else:
                    for stmt in _split_sql(sql):
                        self.conn.execute(stmt)
                self.conn.execute(f"PRAGMA user_version={i}")
        return self.schema_version

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def _row(self, table: str, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        for c in JSON_COLS.get(table, ()):
            if d.get(c) is not None:
                d[c] = json.loads(d[c])
        return d

    def _insert(self, table: str, data: dict[str, Any]) -> None:
        data = _mask_secrets(data)  # H-12: che theo giá trị secret trước khi vào DB
        data = {k: (_dumps(v) if k in JSON_COLS.get(table, ()) and v is not None else v) for k, v in data.items()}
        cols = ", ".join(data)
        qs = ", ".join("?" for _ in data)
        self.conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({qs})", tuple(data.values()))

    def _update(self, table: str, key: str, key_val: Any, data: dict[str, Any]) -> None:
        if not data:
            return
        data = _mask_secrets(data)  # H-12
        data = {k: (_dumps(v) if k in JSON_COLS.get(table, ()) and v is not None else v) for k, v in data.items()}
        sets = ", ".join(f"{k}=?" for k in data)
        self.conn.execute(f"UPDATE {table} SET {sets} WHERE {key}=?", (*data.values(), key_val))

    # ------------------------------------------------------------------ hub_state
    def state_get(self, key: str, default: Any = None) -> Any:
        r = self.conn.execute("SELECT value FROM hub_state WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def state_set(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, _dumps(value), now_iso()),
        )

    # ------------------------------------------------------------------ events
    def insert_event(self, ev: HubEvent) -> None:
        before = self._wconn.total_changes
        try:
            self._insert_event(ev)
        finally:  # dòng ghi của event (kể cả chỉ mục hội thoại) KHÔNG tính vào `write_changes`
            self._event_changes = getattr(self, "_event_changes", 0) + (self._wconn.total_changes - before)

    def _insert_event(self, ev: HubEvent) -> None:
        self.conn.execute(
            "INSERT INTO events (epoch, seq, ts, type, level, source, agent_id, team_id, task_id, run_id, "
            "session_id, subagent_id, payload, req_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                ev.epoch,
                ev.seq,
                iso(ev.ts),
                ev.type,
                ev.level,
                ev.source,
                ev.agent_id,
                ev.team_id,
                ev.task_id,
                ev.run_id,
                ev.session_id,
                ev.subagent_id,
                _dumps(_mask_secrets(ev.payload)),
                ev.req_id,
            ),
        )
        try:  # v17: chỉ mục hội thoại (prompt/steer/assistant/tool) — lỗi chỉ mục không được làm mất event
            from .session_search import indexer_for

            indexer_for(self).index_event(ev)
        except Exception:  # pragma: no cover
            import logging

            logging.getLogger(__name__).exception("không chỉ mục được event %s", ev.type)

    def query_events(
        self,
        *,
        run_id: str | None = None,
        agent_id: str | None = None,
        epoch: str | None = None,
        since_seq: int | None = None,
        types: list[str] | None = None,
        limit: int = 10_000,
        newest_first: bool = False,
        manager_workstream: str | None = None,
    ) -> list[HubEvent]:
        """Event đã lưu theo bộ lọc, cũ → mới (mặc định) hoặc mới → cũ (`newest_first` — lấy N event GẦN NHẤT).
        `manager_workstream`: chỉ event của run có `run_opts.manager_workstream` bằng giá trị này; chuỗi rỗng = run KHÔNG gắn luồng
        (Sảnh). None = không lọc."""
        where, args = [], []
        if run_id is not None:
            where.append("run_id=?")
            args.append(run_id)
        if agent_id is not None:
            where.append("agent_id=?")
            args.append(agent_id)
        if epoch is not None:
            where.append("epoch=?")
            args.append(epoch)
        if since_seq is not None:
            where.append("seq>?")
            args.append(since_seq)
        if types:
            where.append(f"type IN ({','.join('?' for _ in types)})")
            args.extend(types)
        if manager_workstream is not None:
            sub = "SELECT id FROM runs WHERE COALESCE(json_extract(run_opts, '$.manager_workstream'), '') = ?"
            sargs: list[Any] = [manager_workstream]
            if agent_id is not None:
                sub += " AND agent_id=?"
                sargs.append(agent_id)
            where.append(f"run_id IN ({sub})")
            args.extend(sargs)
        order = " ORDER BY ts DESC, epoch DESC, seq DESC" if newest_first else " ORDER BY ts, epoch, seq"
        sql = "SELECT * FROM events" + (" WHERE " + " AND ".join(where) if where else "") + order + " LIMIT ?"
        args.append(limit)
        out = []
        for r in self.conn.execute(sql, args):
            d = dict(r)
            d["payload"] = json.loads(d["payload"])
            out.append(HubEvent(**d))
        return out

    # ------------------------------------------------------------------ agents
    def insert_agent(self, row: dict[str, Any]) -> None:
        self._insert("agents", row)

    def update_agent(self, agent_id: str, data: dict[str, Any]) -> None:
        self._update("agents", "id", agent_id, data)

    def get_agent(self, agent_id: str) -> dict[str, Any] | None:
        return self._row("agents", self.conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone())

    def list_agents(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM agents" + ("" if include_archived else " WHERE archived_at IS NULL") + " ORDER BY id"
        return [self._row("agents", r) for r in self.conn.execute(sql)]  # type: ignore[misc]

    def add_revision(self, agent_id: str, revision: int, snapshot: dict[str, Any], actor: str = "user") -> None:
        self.conn.execute(
            "INSERT INTO agent_revisions(agent_id, revision, config_snapshot, actor, created_at) VALUES (?,?,?,?,?)",
            (agent_id, revision, _dumps(snapshot), actor, now_iso()),
        )

    def list_revisions(self, agent_id: str) -> list[dict[str, Any]]:
        out = []
        for r in self.conn.execute("SELECT * FROM agent_revisions WHERE agent_id=? ORDER BY revision", (agent_id,)):
            d = dict(r)
            d["config_snapshot"] = json.loads(d["config_snapshot"])
            out.append(d)
        return out

    # ------------------------------------------------------------------ runs
    def insert_run(self, row: dict[str, Any]) -> None:
        self._insert("runs", row)
        if row.get("prompt"):
            try:  # v17: prompt đầy đủ của run vào chỉ mục hội thoại (session_search.py)
                from .session_search import indexer_for

                idx = indexer_for(self)
                if idx.ready:
                    idx.index_run_prompt({"id": row["id"], "prompt": row["prompt"], "queued_at": row.get("queued_at") or now_iso()})
            except Exception:  # pragma: no cover
                import logging

                logging.getLogger(__name__).exception("không chỉ mục được prompt run %s", row.get("id"))

    def update_run(self, run_id: str, data: dict[str, Any]) -> None:
        self._update("runs", "id", run_id, data)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        return self._row("runs", self.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())

    def find_run(self, prefix: str) -> dict[str, Any] | None:
        r = self.get_run(prefix)
        if r:
            return r
        rows = self.conn.execute("SELECT * FROM runs WHERE id LIKE ? LIMIT 2", (prefix + "%",)).fetchall()
        return self._row("runs", rows[0]) if len(rows) == 1 else None

    def _runs_list_cols(self) -> str:
        """Danh sách cột của `runs` TRỪ `diff` (cột nặng nhất — patch đầy đủ, ~90% dung lượng bảng) cho các truy vấn danh sách.
        Tính một lần theo schema hiện tại (sau migration)."""
        cols = getattr(self, "_runs_cols_cache", None)
        if cols is None:
            names = [r[1] for r in self.conn.execute("PRAGMA table_info(runs)")]
            cols = ", ".join(f'"{n}"' for n in names if n != "diff")
            self._runs_cols_cache = cols
        return cols

    def list_runs(self, *, agent_id: str | None = None, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Danh sách run mới nhất trước. KHÔNG có cột `diff` (nặng) — cần diff thì lấy từng run (`get_run`/`find_run`, RPC `run.get`/`run.diff`)."""
        where, args = [], []
        if agent_id:
            where.append("agent_id=?")
            args.append(agent_id)
        if status:
            where.append("status=?")
            args.append(status)
        sql = f"SELECT {self._runs_list_cols()} FROM runs" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY queued_at DESC LIMIT ?"
        args.append(limit)
        return [self._row("runs", r) for r in self.conn.execute(sql, args)]  # type: ignore[misc]

    def last_activity_at(self) -> str | None:
        """Mốc hoạt động run gần nhất = `MAX(COALESCE(ended_at, queued_at))` trên `runs`, tính bằng hai câu dùng index (`runs_ended`):
        biểu thức COALESCE không có index nên câu gốc quét cả bảng `runs` (~1,3 s trên hub 100 MB) — đứng loop ở mỗi lượt curation."""
        ended = self.conn.execute("SELECT MAX(ended_at) FROM runs").fetchone()[0]
        queued = self.conn.execute("SELECT MAX(queued_at) FROM runs WHERE ended_at IS NULL").fetchone()[0]
        vals = [v for v in (ended, queued) if v is not None]
        return max(vals) if vals else None

    def cost_since(self, since: datetime, agent_id: str | None = None) -> float:
        """Tổng chi phí run kết thúc từ `since`. Dùng index `runs_ended` / `runs_agent_ended` (v32) — không quét bảng."""
        if agent_id:
            sql, args = "SELECT COALESCE(SUM(cost_usd), 0) FROM runs WHERE agent_id=? AND ended_at >= ?", [agent_id, iso(since)]
        else:
            sql, args = "SELECT COALESCE(SUM(cost_usd), 0) FROM runs WHERE ended_at >= ?", [iso(since)]
        return float(self.conn.execute(sql, args).fetchone()[0])

    def cost_since_by_agent(self, since: datetime) -> dict[str, float]:
        """Chi phí từ `since` theo từng agent trong MỘT truy vấn (`GROUP BY`, khoảng trên index `runs_ended`) — thay N lần `cost_since`
        (vd `agent.list`). Agent không có run kết thúc trong khoảng → không có khoá (coi là 0)."""
        # `+agent_id`: không cho planner chọn quét cả index (agent_id, ended_at) để khỏi sắp — khoảng ended_at trên `runs_ended` ít dòng hơn
        rows = self.conn.execute("SELECT agent_id, COALESCE(SUM(cost_usd), 0) FROM runs WHERE ended_at >= ? GROUP BY +agent_id", (iso(since),))
        return {r[0]: float(r[1]) for r in rows}

    @staticmethod
    def today_start() -> datetime:
        """Nửa đêm hôm nay theo giờ máy, quy về UTC (mốc của `cost_today`)."""
        return datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)

    def cost_today(self, agent_id: str | None = None) -> float:
        return self.cost_since(self.today_start(), agent_id)

    def cost_today_by_agent(self) -> dict[str, float]:
        return self.cost_since_by_agent(self.today_start())

    # ------------------------------------------------------------------ sessions
    def upsert_session(self, session_id: str, agent_id: str, run_id: str, forked_from: str | None = None, *,
                       provider: str | None = None, data_policy: str | None = None) -> None:
        """v38: provider/data_policy GHI MỘT LẦN (session cũ NULL = cloud được điền ở lượt resume đầu); nhãn local_only không bao giờ mất."""
        now = now_iso()
        self.conn.execute(
            "INSERT INTO sessions(id, agent_id, first_run_id, last_run_id, forked_from, created_at, updated_at, provider, data_policy) "
            "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET last_run_id=excluded.last_run_id, updated_at=excluded.updated_at, "
            "provider=COALESCE(sessions.provider, excluded.provider), data_policy=COALESCE(sessions.data_policy, excluded.data_policy)",
            (session_id, agent_id, run_id, run_id, forked_from, now, now, provider, data_policy),
        )

    def set_session_cost(self, session_id: str, cumulative: float) -> None:
        self.conn.execute("UPDATE sessions SET cumulative_cost_usd=?, updated_at=? WHERE id=?", (cumulative, now_iso(), session_id))

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        return dict(r) if r else None


def _split_sql(script: str) -> list[str]:
    """Tách script thành câu lệnh, giữ nguyên khối BEGIN…END của trigger."""
    out, buf, depth = [], [], 0
    for line in script.splitlines():
        s = line.strip()
        if not s:
            continue
        buf.append(line)
        up = s.upper()
        if up.startswith("BEGIN") or " BEGIN " in f" {up} ":
            depth += 1
        if up.startswith("END;") or up.endswith("END;"):
            depth -= 1
        if s.endswith(";") and depth == 0:
            out.append("\n".join(buf))
            buf = []
    if buf and "".join(buf).strip():
        out.append("\n".join(buf))
    return out


def purge_after(days: int) -> str:
    return iso(datetime.now(timezone.utc) + timedelta(days=days))
