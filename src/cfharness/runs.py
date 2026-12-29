"""Run ad-hoc (FR-TK-01), dispatcher giới hạn đồng thời toàn cục (FR-TK-07) và ESTOP toàn cục (FR-TK-10).

Vòng đời run: queued → running → completed | failed | cancelled | budget_exceeded | timed_out | interrupted
                                  → waiting_human (M1: thao tác phá huỷ chờ người quá `approval.timeout_s`; tiến trình
                                    đã dừng, slot đồng thời được nhả, khoá thư mục giữ) → resumed (tiếp tục ở run mới).
M1-B: resume/continue (`--resume <session>`, FR-RT-05/FR-TK-14), khôi phục restart (`recovery.py`, FR-RT-19),
guard (hook PreToolUse + hub-guard permission tool, FR-RT-09) được nối trong `_prepare_spec`.
Dispatcher: hàng đợi FIFO; một run được khởi chạy khi
  (a) ESTOP tắt, (b) số run đang chạy < `hub.max_concurrent_runs` (đọc lại mỗi tick — đổi setting có hiệu lực ngay),
  (c) số run đang chạy của agent < `limits.max_concurrent_runs` của agent, (d) agent không `paused`.
Việc nền (`learning.review.is_background`: review học, eval, curator…) NHƯỜNG slot toàn hub cho việc của người: xét sau mọi run khác và
không khởi chạy khi còn task chờ slot (`queue_wait=yield_to_work`), tối đa `hub.background_yield_max_s`.
Run ĐỖ (`is_parked`: lượt đã xong, chỉ chờ lệnh nền của chính nó) nhả slot toàn hub, tối đa `hub.parked_runs_max` run cùng lúc.
M3: run gắn task/team (`task_id`, `team_id`, `run_opts`: json_schema/read_only/hub_self/…), điều tiết theo rate limit
(FR-RT-16: gần ngưỡng → đồng thời còn `ratelimit.throttle_concurrency`), ngân sách ngày hub/team/agent (FR-OB-03),
khoá theo GỐC REPO + checkpoint trước run + diff sau run (FR-RT-12, `workspace.py`), heartbeat/lease (FR-TK-06),
outcome mới `crashed` (tiến trình chết không có `result`), `rate_limited`, `blocked` (agent gọi task_block),
`protocol_violation`; `result_json`/`schema_valid` từ `structured_output` (FR-RT-14), `--agents` (FR-RT-13).
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import shutil
import sys
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .aiotasks import spawn
from .cost_guard import COST_BASIS_ESTIMATED, estimated_run_cost, flag_once, manager_budget_scope
from .errors import Blocked, Conflict, HubError, NotFound
from .events import TERMINAL_RUN_EVENTS, HubEvent, make_event
from .logs import run_logger, set_run_context
from .trace import ENV_REQ_ID, REQ_CTX, current_req_id, new_req_id, set_ctx as set_trace_ctx, valid_req_id
from .prompt import build_system_prompt, prompt_hash
from .runtime import RUNTIME_KINDS, AgentRuntime, RunHandle, RunSpec, RuntimeError_, make_runtime
from .runtime.accounts import KINDS as RUNTIME_ACCOUNT_KINDS, claude_account_key
from .runtime.accounts import run_account_key as _run_account_key
from .providers import run_provider
from .store import now_iso

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("cfharness.runs")

# guard.enabled=false: tool được cho phép sẵn khi agent không giới hạn `tools` (không còn ai trả lời yêu cầu quyền của CLI)
GUARD_OFF_ALLOWED_TOOLS = ("Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "Read", "Grep", "Glob", "WebFetch", "WebSearch", "TodoWrite")

# plan-reply-ux D2: thêm thông điệp THẬT của CLI khi phiên OAuth hết/bị thu hồi — trước đây không khớp nên `auth_block` không bao giờ
# dựng (556 run lỗi "Failed to authenticate: OAuth session expired and could not be refreshed" + 19 "OAuth token revoked" / 30 ngày).
AUTH_PATTERNS = re.compile(
    r"(not logged in|please run /login|run `?claude auth login|invalid api key|authentication_error|"
    r"oauth token (has )?expired|login required|unauthorized|failed to authenticate|oauth session (has )?expired|"
    r"could not be refreshed|(oauth )?token (has been |was )?revoked)",
    re.I,
)
TERMINAL_STATUSES = ("completed", "failed", "cancelled", "budget_exceeded", "timed_out", "interrupted", "resumed",
                     "crashed", "rate_limited", "blocked", "protocol_violation")  # M3: 4 outcome cuối
RATE_LIMIT_PATTERNS = re.compile(r"(rate[ _-]?limit|usage limit|too many requests|\b429\b|overloaded_error|\b529\b)", re.I)
RESUME_INTERRUPTED_PROMPT = (
    "[cfharness] Your previous turn was interrupted because the cfharness daemon restarted. "
    "Continue the task from where you left off. Re-check the current state before repeating any action that may already have run."
)


DIFF_CANCEL_GRACE_S = 5.0  # chờ thread diff tự thoát sau khi huỷ/hết giờ trước khi bỏ nó


YIELD_WAIT = "yield_to_work"  # `queue_wait`: việc nền nhường slot toàn hub cho task đang chờ


@dataclass
class ActiveRun:
    run_id: str
    agent_id: str
    handle: RunHandle | None = None
    runtime: AgentRuntime | None = None
    task: asyncio.Task | None = None
    result: dict[str, Any] | None = None
    timed_out: bool = False
    violations: list[dict[str, Any]] = field(default_factory=list)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    # M1-B
    pause_approval_id: str | None = None  # run sẽ chuyển waiting_human khi tiến trình dừng
    timer: asyncio.TimerHandle | None = None
    deadline: float | None = None  # loop.time() hết max_runtime_s
    clock_paused_at: float | None = None
    holds: int = 0
    lock_key: str | None = None  # khoá chính (cwd của run)
    lock_keys: list[str] = field(default_factory=list)  # MỌI khoá run giữ: khoá cwd + mỗi extra_write_roots (B4)
    static_deny: list[str] = field(default_factory=list)
    # M3
    task_id: str | None = None
    team_id: str | None = None
    crashed: bool = False  # dispatcher phát hiện tiến trình chết (lease hết hạn)
    last_hb: float = 0.0
    checkpoint: dict[str, Any] | None = None
    diff_done: bool = False
    diffing: bool = False  # tiến trình agent đã thoát, hub đang tính diff → dừng run = huỷ diff (`_end_run`), không đổi kết quả thật
    cancel_fs: threading.Event = field(default_factory=threading.Event)  # cờ huỷ hợp tác cho thread checkpoint/diff
    connectors: tuple[str, ...] | None = None  # connector claude.ai spec của run đã bật (guard dùng; None = chưa dựng spec)
    kind: str = "adhoc"  # M4-A: run review không tính vào max_concurrent_runs của agent
    entered: bool = False  # hardening H-21: coroutine `_run` đã bắt đầu (khoá đặt chỗ trong tick được `_run` nhả)
    # run chạy bằng phiên claude.ai (auth_mode=login): tài khoản có phiên đang dùng (`machine` | a_xxxxxxxx) — chặn đăng xuất/xoá
    # tài khoản đó khi run còn chạy (AccountService.require_session_idle)
    claude_session: str | None = None
    # run làm việc nạp MCP của cấu hình claude tài khoản (bỏ --strict-mcp-config — plan-mcp-claude-native PR7)
    open_mcp: bool = False
    provider: str = "cloud"  # plan-local-models PR2: trần đồng thời/throttle theo provider
    streaming: bool = False  # đang đọc stdout của tiến trình (ngoài khoảng này trạng thái lượt/việc nền của adapter không còn đúng)
    stream_gap: bool = False  # mất một dòng stdout → không chắc lượt đã đóng, tới `result` kế tiếp
    was_parked: bool = False  # `is_parked` ở event trước (chỉ để biết lúc đổi trạng thái)


class RunManager:
    def __init__(self, hub: "Hub", runtime: AgentRuntime | None = None) -> None:
        self.hub = hub
        self._runtime = runtime  # None → tạo từ cấu hình mỗi lần spawn
        self.queue: deque[str] = deque()
        self.active: dict[str, ActiveRun] = {}  # run đang chạy
        self.waiters: dict[str, asyncio.Event] = {}
        self._warned_versions: set[str] = set()
        self._auth_watch: asyncio.Task | None = None
        self.shutting_down = False
        # Làm lặng hub khi xuất gói (hub_transfer.py): khác None → không khởi chạy run trong hàng đợi (run mới vẫn xếp hàng,
        # chạy khi xuất xong). Chỉ trong RAM — không bao giờ vào hub.db (gói xuất không mang trạng thái này)
        self.quiesced: str | None = None
        # run còn trong hàng đợi vì sao (RAM): provider_busy (đủ trần Ollama) | external_busy (Ollama đang nạp model khác) | rate_limit
        # + workspace_locked (đo thời gian chờ 2026-12: khoá thư mục/repo do session khác giữ — `queue_wait_holder` = run đang giữ)
        # + yield_to_work (việc nền nhường slot toàn hub cho task đang chờ slot — `_work_waiting`)
        self.queue_wait: dict[str, str] = {}
        self.queue_wait_holder: dict[str, str] = {}
        from .workspace import WorkspaceLocks

        self.locks = WorkspaceLocks(hub.store, hub)  # M3: khoá theo gốc repo (FR-RT-12), thay bản tối thiểu M1-B
        from .busy_worktree import RunIsolator

        self.isolator = RunIsolator(self)  # PR-B2: run ad-hoc/lịch trên repo đang bận → worktree riêng thay vì chờ khoá

    # ------------------------------------------------------------------ state
    @property
    def store(self):
        return self.hub.store

    @property
    def estop(self) -> dict[str, Any]:
        from .admin_control import merge_estop  # ESTOP quản trị máy (cờ file của admin) gộp vào — user `estop off` không gỡ được

        return merge_estop(self.store.state_get("estop", {"on": False}), self.store.state_get("admin_estop"))

    @property
    def frozen(self) -> dict[str, Any] | None:
        """`hub_state.migrated_to` khi hub đã `hub export --for move` (hub_freeze.py) — bền qua restart, chỉ người gỡ."""
        from .hub_freeze import frozen

        return frozen(self.hub)

    @property
    def auth_block(self) -> dict[str, Any] | None:
        """Cờ "claude chưa đăng nhập" (chặn run cloud + việc nền). Ngoài cờ lưu (`note_auth_failure`), hub CHƯA CÓ tài khoản Claude
        nào (không token, không khoá BYOK) cũng là chặn — tính trực tiếp, không lưu: thêm + chọn tài khoản là tự hết chặn. Hub không
        bao giờ rơi về đăng nhập sẵn của máy (docs/dev-notes/retire-machine-login.md)."""
        ab = self.store.state_get("auth_block")
        if ab:
            return ab
        if self.claude_account_missing():
            from .runtime.claude_cli import ACCOUNT_REQUIRED_TEXT

            return {"message": ACCOUNT_REQUIRED_TEXT, "account_required": True, "run_id": None, "at": None}
        return None

    def claude_account_missing(self) -> bool:
        """Run claude cloud của hub này KHÔNG có thông tin đăng nhập do hub cấp (token tài khoản / khoá BYOK của Studio)?
        Runtime giả (`runtime.kind: fake`, runtime tiêm vào khác ClaudeCliRuntime — test/demo) không cần tài khoản."""
        from .runtime.claude_cli import ClaudeCliRuntime, has_hub_credential

        rt = self._runtime
        if rt is not None:
            if not isinstance(rt, ClaudeCliRuntime):
                return False
        elif str((self.hub.config.data.get("runtime") or {}).get("kind") or "claude") == "fake":
            return False
        secrets = getattr(self.hub, "secrets", None)
        if has_hub_credential(secrets):
            return False
        try:
            from .studio.entitlements import byok_on

            byok = byok_on(self.hub)
        except Exception:  # fail-closed: không đọc được entitlements → không tính BYOK
            log.debug("không đọc được addon ai.byok", exc_info=True)
            byok = False
        return not (byok and has_hub_credential(secrets, byok=True))

    def runtime_account_missing(self, kind: str | None) -> bool:
        """Runtime codex/grok/gemini chưa có tài khoản Đang dùng (hub không dùng đăng nhập sẵn của máy — `~/.codex`, `~/.grok`,
        `~/.gemini`). Runtime tiêm vào (test/demo) → không áp."""
        if kind not in RUNTIME_ACCOUNT_KINDS or self._runtime is not None:
            return False
        if str((self.hub.config.data.get("runtime") or {}).get("kind") or "claude") == "fake":
            return False
        from .runtime.accounts import active_account
        from .runtime.claude_cli import test_machine_login

        return active_account(self.hub.paths.home, kind) is None and not test_machine_login()

    def runtime(self, kind: str | None = None) -> AgentRuntime:
        """Runtime cho một agent (`agents.runtime`: claude|codex|grok; None = claude). Runtime tiêm vào (test) thắng mọi agent."""
        return self._runtime or make_runtime(self.hub.config.data, getattr(self.hub, "secrets", None), kind, self.hub.paths.home)

    def _account_fields(self, rt_kind: str, local_provider: bool) -> dict[str, Any]:
        """`runtime` / `account_key` / `account_id` ghi lúc spawn (migration v44)."""
        if local_provider:
            return {"runtime": rt_kind, "account_key": None, "account_id": None}
        if rt_kind in RUNTIME_ACCOUNT_KINDS:
            return {"runtime": rt_kind, "account_key": _run_account_key(self.hub.paths.home, rt_kind), "account_id": None}
        active = self.store.state_get("claude_account_active")
        return {"runtime": "claude", "account_key": claude_account_key(active), "account_id": active}

    def running_count(self, agent_id: str | None = None, exclude_kind: str | None = None) -> int:
        return sum(1 for a in self.active.values() if (agent_id is None or a.agent_id == agent_id) and (exclude_kind is None or a.kind != exclude_kind))

    def active_runs(self, agent_id: str) -> int:
        # việc nền đang nhường slot không tính: nếu tính, task của chính agent đó thành `agent_busy` vì một run đang nhường nó
        ymax = self._yield_max_s() if self.queue else 0.0
        queued = sum(1 for rid in self.queue if (r := self.store.get_run(rid)) and r["agent_id"] == agent_id and not self._yields(r, ymax))
        return queued + self.running_count(agent_id)

    # ------------------------------------------------------------------ run đỗ: chỉ chờ lệnh nền của chính nó
    @staticmethod
    def is_parked(ar: ActiveRun) -> bool:
        """Lượt đã kết thúc thành công, tiến trình chỉ còn chờ lệnh nền. Tính từ trạng thái sống nên CLI mở lượt mới là hết đỗ ngay.
        Không chắc (runtime khác, mất dòng, việc nền lạ, chờ duyệt, steer chưa nhận, đang dừng) → không đỗ."""
        h = ar.handle
        if h is None or not ar.streaming or ar.stream_gap or ar.holds or ar.pause_approval_id or ar.timed_out or ar.crashed:
            return False
        return (not h.stop_requested and not h.internal.get("steer_pending") and (ar.result or {}).get("outcome") == "completed"
                and getattr(h.adapter, "waiting_for_shell_jobs", False) is True)

    def parked(self) -> list[str]:
        return [a.run_id for a in self.active.values() if self.is_parked(a)]

    def _parked_slots(self) -> int:
        """Số slot toàn hub mà run đỗ đang nhả (≤ `hub.parked_runs_max`; 0 = tắt) → tổng run sống ≤ trần + số này."""
        try:
            cap = int(self.hub.config.get("hub.parked_runs_max") or 0)
        except (TypeError, ValueError):
            cap = 0
        return min(cap, len(self.parked())) if cap > 0 else 0

    def _note_parked(self, ar: ActiveRun) -> None:
        """Sau mỗi event của run: vừa đỗ/hết đỗ → xét lại hàng đợi + task chờ slot (qua `call_soon`: lỗi ở đó không làm hỏng run này)."""
        p = self.is_parked(ar)
        if p != ar.was_parked:
            ar.was_parked = p
            asyncio.get_running_loop().call_soon(self._slots_changed)

    def _slots_changed(self) -> None:
        if self.shutting_down:
            return
        self.tick()
        self._kick_dispatcher()

    # ------------------------------------------------------------------ việc nền nhường slot toàn hub
    def _yield_max_s(self) -> float:
        """Việc nền nhường tối đa chừng này giây kể từ lúc xếp hàng (`hub.background_yield_max_s`); 0 = không nhường. Hub không có
        trần đồng thời (`base_limit` None) → 0: không có slot nào để nhường."""
        try:
            v = float(self.hub.config.get("hub.background_yield_max_s") or 0)
        except (TypeError, ValueError):
            v = 0.0
        return v if v > 0 and self.base_limit() is not None else 0.0

    @staticmethod
    def _yields(run: dict[str, Any], max_s: float) -> bool:
        """Run xếp hàng này là việc nền còn trong hạn nhường (quá hạn → như việc thường: đúng chỗ FIFO, chiếm slot của task)."""
        from .learning.review import is_background

        if max_s <= 0 or not is_background(run):
            return False
        try:
            queued = datetime.fromisoformat(str(run.get("queued_at")).replace("Z", "+00:00"))
            return (datetime.now(timezone.utc) - queued).total_seconds() < max_s
        except (TypeError, ValueError):
            return False  # không đọc được lúc xếp hàng → không giữ (không bao giờ kẹt vô hạn)

    def is_yielding(self, run_id: str) -> bool:
        run = self.store.get_run(run_id) if run_id in self.queue else None
        return run is not None and self._yields(run, self._yield_max_s())

    def _work_waiting(self, queue: list[str]) -> bool:
        """Có task CHỈ chờ slot (dispatcher giữ nó ngoài hàng đợi) và lượt tick kế của dispatcher khởi chạy được nó? `wait_reason` về slot
        được dispatcher xét SAU CÙNG nên các lý do khác (khoá, agent dừng, thành viên đủ việc, tài khoản…) không lọt vào đây.
        `capacity_left` > 0: hàng đợi còn run kẹt vì lý do khác chiếm chỗ của task → task chưa chạy được, đừng để slot trống vì nó."""
        rows = self.store.conn.execute(
            "SELECT DISTINCT wait_reason FROM tasks WHERE wait_reason IN ('concurrency','rate_limit','provider_busy') AND current_run_id IS NULL "
            "AND deleted_at IS NULL AND status IN ('ready','triage','review')").fetchall()
        # rate_limit = hết slot do throttle; provider_busy = task model local, dispatcher báo mã này cả khi hết slot toàn hub
        provs = {"ollama" if r[0] == "provider_busy" else "cloud" for r in rows}
        return any((left := self.capacity_left(p, queue)) is None or left > 0 for p in provs)

    def _kick_dispatcher(self) -> None:
        """Vừa nhường slot → dispatcher lấy ngay, không đợi `tasks.tick_s`. Đang trong tick của dispatcher thì thôi (tránh lặp vô hạn)."""
        disp = getattr(self.hub, "dispatcher", None)
        if disp is not None and not disp.ticking:
            disp.kick()

    # ------------------------------------------------------------------ M3: sức chứa, rate limit, ngân sách ngày
    def base_limit(self) -> int | None:
        """Số run được sống cùng lúc TOÀN HUB (mọi provider): `hub.max_concurrent_runs` (null = không giới hạn → None) + slot run đỗ đang
        nhả, ∩ chính sách quản trị máy (trần của admin và mọi trần theo provider/agent vẫn đếm run đỗ)."""
        raw = self.hub.config.get("hub.max_concurrent_runs")
        limit = int(raw) + self._parked_slots() if raw else None
        limit = self._admin_policy().cap_concurrency(self.hub, limit)  # chính sách quản trị máy: lấy giá trị chặt hơn
        return None if limit is None else max(1, limit)

    def effective_limit(self, provider: str = "cloud") -> int | None:
        """Trần đồng thời của run theo provider. cloud: `base_limit` giảm còn `ratelimit.throttle_concurrency` khi gần chạm hạn mức
        (FR-RT-16 — throttle là chuyện của tài khoản Claude, không chạm run local). ollama: `base_limit` ∩ `runtime.ollama.max_concurrent`
        (Ollama dùng chung cả máy — plan-local-models §4.2)."""
        limit = self.base_limit()
        if provider == "ollama":
            from .providers import ollama_cfg

            try:
                t = max(1, int(ollama_cfg(self.hub.config).get("max_concurrent") or 1))
            except (TypeError, ValueError):
                t = 1
            return t if limit is None else min(limit, t)
        rl = self.store.state_get("rate_limit", {}) or {}
        if rl.get("throttled"):
            t = int(self.hub.config.get("ratelimit.throttle_concurrency") or 1)
            limit = max(1, t if limit is None else min(limit, t))
        return limit

    def _provider_counts(self, queue: list[str] | None = None) -> tuple[dict[str, int], dict[str, int], int]:
        """(đang chạy, đang xếp hàng) theo provider + số run xếp hàng là việc nền đang nhường slot (không nằm trong số xếp hàng)."""
        act: dict[str, int] = {}
        for a in self.active.values():
            act[a.provider] = act.get(a.provider, 0) + 1
        routing = getattr(self.hub, "routing", None)
        if routing is not None and routing.active_local():  # PR4: lời gọi local của việc nền chiếm cùng slot Ollama
            act["ollama"] = act.get("ollama", 0) + routing.active_local()
        from .provider_routing import is_p2

        q: dict[str, int] = {}
        yielding = 0
        rids = list(self.queue) if queue is None else queue
        ymax = self._yield_max_s() if rids else 0.0
        for rid in rids:
            r = self.store.get_run(rid)
            if r is not None and self._yields(r, ymax):
                yielding += 1  # không chiếm chỗ của task — nếu tính, task chờ việc nền còn việc nền chờ task: kẹt nhau
                continue
            p = run_provider(r)
            if p == "ollama" and is_p2(r):
                continue  # PR4: việc nền (P2) xếp hàng nhường slot — không làm task (P1) tưởng hết chỗ
            q[p] = q.get(p, 0) + 1
        return act, q, yielding

    def capacity_left(self, provider: str = "cloud", queue: list[str] | None = None) -> int | None:
        """Số slot còn trống cho một run MỚI của `provider` (trần toàn hub và trần riêng của provider); None = không giới hạn.
        `queue` = hàng đợi để tính (giữa `tick`, run bị bỏ qua tạm rời `self.queue`); None = hàng đợi hiện tại."""
        base = self.base_limit()
        lim = self.effective_limit(provider)
        if base is None and lim is None:
            return None
        act, q, yielding = self._provider_counts(queue)
        left: list[int] = []
        if base is not None:
            left.append(base - len(self.active) - (len(self.queue if queue is None else queue) - yielding))
        if lim is not None and (provider == "ollama" or lim != base):
            left.append(lim - act.get(provider, 0) - q.get(provider, 0))
        return min(left) if left else None

    def budget_scopes(self, agent_id: str, team_id: str | None) -> list[tuple[str, str, float, float | None]]:
        """[(scope, owner, đã dùng hôm nay, hạn mức ngày)] cho hub → team → agent (FR-OB-03)."""
        out: list[tuple[str, str, float, float | None]] = []
        hub_lim = self.hub.config.get("budget.hub_usd_per_day")
        if hub_lim:
            out.append(("hub", "hub", self.store.cost_today(), float(hub_lim)))
        if team_id:
            team = self.hub.teams.find(team_id)
            if team is not None:
                lim = self.hub.teams.policies(team).budget_usd_per_day
                if lim:
                    out.append(("team", team_id, self.hub.teams.cost_today(team_id), float(lim)))
        ag = self.store.get_agent(agent_id) or {}
        lim = (ag.get("limits") or {}).get("budget_usd_per_day")
        if lim:
            out.append(("agent", agent_id, self.store.cost_today(agent_id), float(lim)))
        mgr = manager_budget_scope(self.hub, agent_id)  # trần ngày riêng của điều phối viên (cost-guardrails.md)
        if mgr:
            out.append(mgr)
        out += self._admin_policy().budget_scope(self.hub)  # scope `admin`: hạn mức ngày của chính sách quản trị máy (toàn hub)
        return out

    @staticmethod
    def _admin_policy() -> Any:
        from . import admin_policy

        return admin_policy

    def _admin_gate(self, agent: dict[str, Any], model: str | None, provider: str | None = None) -> None:
        """Quản trị máy (admin_control.py/admin_policy.py): ESTOP admin + chính sách root (require.*, min_version, models.allow,
        providers.allow — PR6: so model ĐÃ GIẢI theo provider, `ollama/<tag>`)."""
        from .admin_control import submit_gate

        submit_gate(self.hub, agent, model, provider)

    def _budget_warn(self, agent_id: str, team_id: str | None) -> None:
        pct = float(self.hub.config.get("budget.warn_pct") or 80) / 100.0
        from datetime import datetime as _dt

        day = _dt.now().strftime("%Y-%m-%d")
        flags = dict(self.store.state_get("budget_flags", {}) or {})
        changed = False
        for scope, owner, used, lim in self.budget_scopes(agent_id, team_id):
            if lim and used >= pct * lim and flags.get(f"warn:{scope}:{owner}") != day:
                flags[f"warn:{scope}:{owner}"] = day
                changed = True
                ev = make_event("budget.warning", agent_id if scope in ("agent", "manager") else None, {"scope": scope, "owner": owner, "used": round(used, 6), "limit": lim, "pct": round(100 * used / lim, 1)})
                ev.team_id = team_id if scope == "team" else None
                self.hub.publish(ev)
        if changed:
            self.store.state_set("budget_flags", flags)

    # ------------------------------------------------------------------ submit
    def submit(
        self,
        agent_id: str,
        prompt: str,
        *,
        cwd: str | None = None,
        budget_usd: float | None = None,
        model: str | None = None,
        kind: str = "adhoc",
        resume_session_id: str | None = None,
        parent_run_id: str | None = None,
        resume_reason: str | None = None,
        resume_ticket_id: str | None = None,
        check_paused: bool = True,
        task_id: str | None = None,
        team_id: str | None = None,
        run_opts: dict[str, Any] | None = None,
        max_runtime_s: float | None = None,
        manager_issue: bool = False,
        budget_exempt: bool = False,
        provider: str | None = None,
        fallback: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """`fallback` (plan-local-models PR3, provider_fallback.py) = yêu cầu tường minh chạy việc của run Ollama hỏng/bận trên cloud
        (`{code, from_run_id}`): session MỚI, không bao giờ local_only, qua đủ cổng cloud + trần `fallback_usd_per_day`."""
        if not prompt or not prompt.strip():
            raise HubError("prompt rỗng")
        mig = self.frozen
        if mig:  # hub đã chuyển nhà sang máy khác (hub_freeze.py): MỌI kind run đều bị từ chối tới khi người `hub unfreeze`
            from .hub_freeze import blocked_error

            raise blocked_error(mig)
        agent = self.hub.agents.get_row(agent_id)
        if not cwd and str(agent.get("workspace_default") or "").startswith("filehub:"):
            cwd = agent["workspace_default"]  # workspace mặc định của agent là thư mục chung → như run --cwd filehub:…
        lane_t = self.hub.filehub.lane_target(str(cwd)) if cwd and str(cwd).startswith("filehub:") else None  # type: ignore[attr-defined]
        if lane_t is not None:  # cổng cfharness (chế độ lane): không bản sao — cây làm việc dựng lúc run bắt đầu (filehub/lane/)
            cwd = None
            lane_opts = {k: lane_t[k] for k in ("server", "root", "sub", "folder", "kind")}
            prev = ((self.store.get_run(parent_run_id) or {}).get("run_opts") or {}).get("filehub_lane") if parent_run_id else None
            if isinstance(prev, dict) and prev.get("tree") and prev.get("root") == lane_t["root"] and prev.get("sub") == lane_t["sub"]:
                lane_opts["tree"] = prev["tree"]  # retry/resume của task: CÙNG cây → `claude --resume` tìm thấy session theo cwd
            run_opts = {**(run_opts or {}), "workspace_kind": "filehub_lane", "filehub": lane_t["folder"], "filehub_lane": lane_opts}
        elif cwd and str(cwd).startswith("filehub:"):  # thư mục đồng bộ cũ cần chuyển / tên sai → lỗi có giải thích (không bản sao nào được dùng)
            self.hub.filehub.resolve_ref(str(cwd))  # type: ignore[attr-defined]
        if cwd:  # MGR-1: workspace ad-hoc phải trong gốc cho phép, không trong vùng bảo vệ
            from .workspace import validate_workspace
            validate_workspace(self.hub, cwd, "cwd của run")
        if parent_run_id:  # M3: chuỗi resume/continue giữ nguyên task/team/tuỳ chọn run
            parent = self.store.get_run(parent_run_id) or {}
            if parent.get("agent_id") == agent_id:
                task_id = task_id or parent.get("task_id")
                team_id = team_id or parent.get("team_id")
                run_opts = run_opts if run_opts is not None else parent.get("run_opts")
                max_runtime_s = max_runtime_s or parent.get("max_runtime_s")
        # M7 MGR-3: vai trò manager (hub-self `manager`, hội thoại) CHỈ cho run do ManagerService tạo (`manager_issue`) hoặc chuỗi tiếp
        # nối NỘI BỘ của hub (sau approval / daemon restart) từ một run như vậy — continue/resume/steer từ nơi khác KHÔNG thừa kế.
        mgr_keep = False
        if run_opts and (run_opts.get("hub_self") == "manager" or any(k in run_opts for k in MANAGER_OPT_KEYS)):
            mgr = getattr(self.hub, "manager", None)
            mgr_keep = manager_issue or bool(parent_run_id and resume_reason in MANAGER_INTERNAL_RESUME and mgr is not None and mgr.is_issued(parent_run_id))
            if not mgr_keep:
                run_opts = {k: v for k, v in run_opts.items() if k not in MANAGER_OPT_KEYS and not (k == "hub_self" and v == "manager")} or None
        if cwd and self.hub.filehub.lane.is_tree_path(cwd):  # type: ignore[attr-defined]
            # cwd = cây lane của run trước (continue/resume/auto-resume/review fork): run_opts lane kế thừa → dựng lại ĐÚNG cây lúc chạy;
            # không có (vd review fork chỉ đọc) → chỉ cần thư mục tồn tại để `claude --resume` tìm session theo cwd
            if (run_opts or {}).get("filehub_lane"):
                cwd = None
            else:
                Path(str(cwd)).mkdir(parents=True, exist_ok=True)
        if team_id:
            team = self.hub.teams.find(team_id)
            if team is not None and team.get("estop"):
                raise Blocked(f"ESTOP của team '{team_id}' đang bật — không khởi chạy run mới. Lý do: {team.get('estop_reason') or '(không ghi)'}")
        # M7 MGR-4: ESTOP team chặn MỌI run của agent thành viên, bất kể đường vào (ad-hoc, task không team, team khác)
        est = self.store.conn.execute(
            "SELECT t.id, t.estop_reason FROM team_members m JOIN teams t ON t.id = m.team_id WHERE m.agent_id=? AND t.estop=1 AND t.archived_at IS NULL LIMIT 1",
            (agent_id,),
        ).fetchone()
        if est is not None:
            raise Blocked(f"agent '{agent_id}' thuộc team '{est[0]}' đang ESTOP — không khởi chạy run nào của agent này. Lý do: {est[1] or '(không ghi)'}",
                          data={"team_estop": est[0]})
        # plan-local-models PR1: GHIM provider ở MỘT chỗ — session đã có giữ provider/nhãn của nó (mọi đường gọi submit tự kế thừa)
        from .providers import resolve_for_submit

        # plan-local-models PR5: chính sách thực tế = chặt nhất của run/agent/team/workspace/filehub/task/session/chuỗi cha (privacy.py) —
        # có nhãn → run_opts.data_policy=local_only (resolve_for_submit chặn provider cloud; fallback không bao giờ)
        from .privacy import LOCAL_ONLY as _LO, effective_reasons as _eff

        _why = _eff(self.hub, agent, run_opts=run_opts, team_id=team_id, task_id=task_id, cwd=cwd,
                    session_id=resume_session_id, parent_run_id=parent_run_id)
        if _why and (run_opts or {}).get("data_policy") != _LO:
            run_opts = {**(run_opts or {}), "data_policy": _LO}
        prov, model, run_opts = resolve_for_submit(self.hub, agent, provider=provider, model=model, run_opts=run_opts,
                                                   resume_session_id=resume_session_id, parent_run_id=parent_run_id)
        # PR3: fallback Ollama → cloud (session mới, không local_only; info khác None = fallback MỚI → event + audit sau khi ghi run)
        fb_info: dict[str, Any] | None = None
        fb = getattr(self.hub, "fallback", None)
        if fb is not None:
            prov, model, run_opts, fb_info = fb.at_submit(agent, prov, model, run_opts, resume_session_id=resume_session_id,
                                                          parent_run_id=parent_run_id, task_id=task_id, team_id=team_id, fallback=fallback,
                                                          kind=kind)
        self._admin_gate(agent, model, prov)
        from .studio import entitlements as _ent  # plan-studio-portal S6b: addon của Studio (chỉ login_mode=portal)

        ent_acc = _ent.submit_gate(self.hub, prov, kind)
        es = self.estop
        if es.get("on"):
            raise Blocked(f"ESTOP đang bật — không khởi chạy run mới. Lý do: {es.get('reason') or '(không ghi)'}", data={"estop": es})
        rt_kind_sub = agent.get("runtime") if agent.get("runtime") in RUNTIME_ACCOUNT_KINDS else None
        if prov == "cloud" and self.runtime_account_missing(rt_kind_sub):
            from .runtime.accounts import LABELS as _RT_LABELS

            raise Blocked(f"{_RT_LABELS.get(rt_kind_sub, rt_kind_sub)} chưa có tài khoản — hub không dùng đăng nhập sẵn của máy nữa. "
                          "Đăng nhập tài khoản ở Cài đặt › Tài khoản AI rồi bấm Dùng",
                          data={"account_required": rt_kind_sub, "wait_reason": "account_required"})
        ab = self.auth_block
        if ab and ab.get("account_required"):
            # chưa có tài khoản CLAUDE: chỉ chặn run claude cloud — agent codex/grok/gemini đã có tài khoản riêng của runtime đó vẫn chạy
            if prov == "cloud" and rt_kind_sub is None:
                raise Blocked(ab["message"], data={"auth_block": ab, "account_required": "claude", "wait_reason": "account_required"})
        elif ab and prov == "cloud":  # plan-local-models PR2: "chưa đăng nhập Claude" chỉ chặn run cloud — run model local không cần tài khoản
            raise Blocked(
                "claude chưa đăng nhập — chạy `claude auth login`, rồi `cfharness doctor` để mở khoá; hoặc đổi sang tài khoản Claude khác "
                "(`cfharness account use <id>`, web: Cài đặt → Tài khoản Claude, chat: lệnh taikhoan) — đổi tài khoản tự mở khoá. "
                f"Chi tiết: {ab.get('message', '')[:200]}",
                data={"auth_block": ab},
            )
        from .kind_breaker import breaker_kind as _breaker_kind, check as _kind_check

        # plan-reply-ux D2: loại việc nền đang bị ngắt mạch vì lỗi lặp → Blocked{data.kind_paused} (F6: cả lịch đích điều phối viên)
        _kind_check(self.hub, _breaker_kind(kind, run_opts))
        if agent["status"] == "paused" and check_paused:
            why = (self.store.state_get("import_paused") or {}).get(agent_id) or {}  # hub import: workspace chưa có ở máy này (transfer_repos)
            extra = ""
            if isinstance(why, dict) and why.get("reason") and why.get("workspace"):
                extra = f" ({why.get('reason')}: {why.get('workspace')} — tạo/clone repo trước)"
            elif isinstance(why, dict) and why.get("reason"):  # PR6: model local thiếu ở máy này (transfer_ollama)
                extra = f" ({why.get('reason')}: {why.get('detail') or why.get('model') or ''} — `cfharness provider test` trước)"
            raise Blocked(f"agent '{agent_id}' đang paused{extra} — `cfharness agent resume {agent_id}` trước")
        if cwd is not None and not Path(cwd).expanduser().is_dir():
            raise HubError(f"cwd không tồn tại: {cwd}")
        if agent.get("plugins"):  # báo sớm plugin chưa cài thay vì để run hỏng lúc spawn
            from .plugins import PluginError, resolve as _resolve_plugins

            try:
                _resolve_plugins(list(agent["plugins"]))
            except PluginError as e:
                raise HubError(str(e), data={"field": "plugins"}) from e
        if prov == "ollama":
            self._provider_gate(agent, model, run_opts=run_opts, team_id=team_id)  # PR2: health đã biết chắc Ollama/model hỏng → báo ngay (fail_code)
            # model local không tốn tiền: không trần --max-budget-usd, không giữ chỗ/không bị chặn bởi ngân sách ngày (reserved_budget)
            max_budget = None
        else:
            fb_run = bool((run_opts or {}).get("fallback_from")) and fb is not None
            try:
                max_budget = self._budget_for(agent, budget_usd, team_id, exempt_day=budget_exempt)
                if fb_run:  # PR3: run fallback còn chịu trần riêng `runtime.ollama.fallback_usd_per_day`
                    max_budget = fb.budget_cap(max_budget)
            except Blocked as e:
                if fb_run and isinstance(e.data, dict):
                    e.data.setdefault("wait_reason", "budget")
                raise
        if parent_run_id and not (run_opts or {}).get("isolation"):  # PR-B2: run nối tiếp chạy cùng worktree tách → mang theo nhánh
            from .busy_worktree import RunIsolator

            _iso = RunIsolator.inherit(self.store.get_run(parent_run_id), str(Path(cwd).expanduser().resolve()) if cwd else None)
            if _iso is not None:
                run_opts = {**(run_opts or {}), "isolation": _iso}
        run_id = "r_" + uuid.uuid4().hex[:12]
        session_id = resume_session_id or str(uuid.uuid4())
        if resume_session_id and (run_opts or {}).get("fork"):  # M4-A: fork → session MỚI, session gốc không đổi
            session_id = str(uuid.uuid4())
        row = {
            "id": run_id,
            "agent_id": agent_id,
            "agent_config_revision": agent["config_revision"],
            "kind": kind,
            "prompt": prompt,
            "session_id": session_id,
            "cwd": str(Path(cwd).expanduser().resolve()) if cwd else None,
            "model": model,
            "max_budget_usd": max_budget,
            "status": "queued",
            "queued_at": now_iso(),
            "resumed_from_session": resume_session_id,
            "forked_from_session": resume_session_id if (run_opts or {}).get("fork") else None,
            "parent_run_id": parent_run_id,
            "resume_reason": resume_reason,
            "resume_ticket_id": resume_ticket_id,
            "task_id": task_id,
            "team_id": team_id,
            "run_opts": run_opts or None,
            "max_runtime_s": max_runtime_s,
            "provider": prov,
            "data_label": "local_only" if (run_opts or {}).get("data_policy") == "local_only" else None,  # PR5: nhãn dính (privacy.py)
            # L2: mã yêu cầu của lệnh tạo run (resume/continue = lệnh mới → mã mới); tạo ngoài mọi lượt (khôi phục…) → mã riêng
            "req_id": current_req_id() or new_req_id(),
        }
        self.store.insert_run(row)
        _ent.note_run(self.hub, ent_acc)
        try:
            if mgr_keep:
                self.hub.manager.mark_issued(run_id, (run_opts or {}).get("manager_conversation"))
            if task_id:
                self.hub.dispatcher.on_run_submitted(task_id, run_id, parent_run_id)
            seq_before = self.hub.bus.last_seq
            if fb_info is not None:
                fb.emitted(row, fb_info)
            self.hub.publish(
                make_event(
                    "run.queued",
                    agent_id,
                    {"kind": kind, "session_id": session_id, "max_budget_usd": max_budget, "prompt_preview": prompt[:200], "resume": bool(resume_session_id), "parent_run_id": parent_run_id, "resume_reason": resume_reason,
                     "provider": prov},
                    run_id=run_id,
                    session_id=session_id,
                )
            )
        except Exception as e:
            # run đã ghi DB nhưng chưa vào hàng đợi: đóng nó lại, không để run 'queued' ma giữ chỗ ngân sách (reserved_budget) mãi
            self.store.update_run(run_id, {"status": "failed", "outcome": "failed", "ended_at": now_iso(), "error": f"lỗi khi xếp hàng run: {e}"[:500]})
            raise
        self.queue.append(run_id)
        self.waiters[run_id] = asyncio.Event()
        self.tick()
        out = self.store.get_run(run_id) or row
        out["seq_before"] = seq_before
        out["epoch"] = self.hub.bus.epoch
        return out

    def _provider_gate(self, agent: dict[str, Any], model: str | None, *, run_opts: dict[str, Any] | None = None,
                       team_id: str | None = None) -> None:
        """Run ollama: kết quả probe CÒN MỚI cho thấy chắc chắn không chạy được (Ollama chết, thiếu model, model không có tool/model cloud,
        ngữ cảnh nhỏ hơn tối thiểu) → Blocked với `data.fail_code` + lý do tiếng Việt. Chưa biết → cho qua (kiểm lại lúc spawn).
        PR3: tới đây nghĩa là KHÔNG fallback được (local_only / fallback tắt / cloud bị chặn) → `data.wait_reason` cho dispatcher."""
        from . import providers as _prov

        health = getattr(self.hub, "providers", None)
        if health is None:
            return
        try:
            tag = _prov.ollama_model(model or agent.get("model"), self.hub.config)
        except HubError:
            return  # model sai → spec_for lúc spawn báo lỗi
        p = health.problem(tag)
        if p:
            data: dict[str, Any] = {"fail_code": p[0], "provider": "ollama", "model": tag}
            if (run_opts or {}).get("data_policy") == "local_only" or agent.get("data_policy") == "local_only":
                data["wait_reason"] = "provider_down"
            else:
                fb = getattr(self.hub, "fallback", None)
                block = fb.cloud_block(agent["id"], team_id) if fb is not None and fb.enabled() else None
                data["wait_reason"] = fb.wait_reason(block) if block else "provider_down"
            raise Blocked(p[1], data=data)

    def reserved_budget(self, scope: str, owner: str) -> float:
        """H-19: phần ngân sách ngày đang GIỮ CHỖ bởi run chưa kết thúc (queued/running) = Σ(max_budget_usd − cost đã ghi).
        Chi phí của run chỉ vào `cost_today` lúc kết thúc → không trừ phần này thì nhiều run song song vượt trần."""
        # run model local (provider ollama) không giữ chỗ — chi phí 0 (plan-local-models PR2)
        where = "status IN ('queued','running') AND max_budget_usd IS NOT NULL AND COALESCE(provider, 'cloud') = 'cloud'"
        args: tuple[Any, ...] = ()
        if scope in ("agent", "manager"):
            where += " AND agent_id=?"
            args = (owner,)
        elif scope == "team":
            where += " AND team_id=?"
            args = (owner,)
        r = self.store.conn.execute(f"SELECT COALESCE(SUM(MAX(max_budget_usd - COALESCE(cost_usd, 0), 0)), 0) FROM runs WHERE {where}", args).fetchone()
        return float(r[0] or 0)

    def _budget_for(self, agent: dict[str, Any], budget_usd: float | None, team_id: str | None = None, *,
                    exempt_day: bool = False) -> float | None:
        """Trần `--max-budget-usd` của run = min(ngân sách run, phần còn lại của ngày ở hub/team/agent) (FR-OB-03).
        Phần còn lại TRỪ phần đang giữ chỗ của run chưa kết thúc (H-19) → tổng trần các run song song ≤ hạn mức ngày.
        `exempt_day` (lượt chạy tiếp sau khi NGƯỜI quyết approval — chủ repo quyết 2026-11-14): bỏ qua trần ngày của
        hub/team/agent/điều phối viên; trần mỗi run (kế thừa từ run gốc) và scope `admin` (chính sách root) vẫn áp."""
        limits = agent.get("limits") or {}
        per_run = budget_usd or limits.get("max_budget_usd_per_run") or self.hub.config.get("runs.default_max_budget_usd")
        per_run = self._admin_policy().cap_per_run(self.hub, per_run)  # trần mỗi run của chính sách quản trị máy
        for scope, owner, used, day in self.budget_scopes(agent["id"], team_id):
            if not day or (exempt_day and scope != "admin"):
                continue
            reserved = self.reserved_budget(scope, owner)
            if used < float(day) and round(float(day) - used - reserved, 6) <= 0:
                label = {"agent": f"agent '{owner}'", "team": f"team '{owner}'", "hub": "toàn hub", "manager": f"điều phối viên '{owner}'", "admin": "chính sách quản trị máy"}[scope]
                raise Blocked(f"{label}: ngân sách ngày còn lại (${float(day) - used:.4f}) đang được giữ chỗ cho run đang chạy — chờ run kết thúc",
                              data={"scope": scope, "owner": owner, "reserved": round(reserved, 6), "reason": "budget_reserved"})
            remaining = round(float(day) - used - reserved, 6)
            if remaining <= 0:
                if flag_once(self.store, f"exceeded:{scope}:{owner}"):  # một lần/ngày/scope (không spam notify khi bị chặn lặp)
                    ev = make_event("budget.exceeded", agent["id"] if scope in ("agent", "manager") else None, {"scope": scope, "owner": owner, "used": used, "limit": day})
                    ev.team_id = team_id if scope == "team" else None
                    self.hub.publish(ev)
                label = {"agent": f"agent '{owner}'", "team": f"team '{owner}'", "hub": "toàn hub", "manager": f"điều phối viên '{owner}'", "admin": "chính sách quản trị máy"}[scope]
                raise Blocked(f"{label} đã dùng hết ngân sách ngày (${used:.4f}/${day})", data={"scope": scope, "owner": owner})
            per_run = min(float(per_run), remaining) if per_run else remaining
        return round(float(per_run), 4) if per_run else None

    # ------------------------------------------------------------------ dispatcher
    def tick(self) -> list[str]:
        """Khởi chạy các run trong hàng đợi khi đủ điều kiện. Trả danh sách run vừa khởi chạy."""
        started: list[str] = []
        if self.shutting_down or self.quiesced or self.estop.get("on") or self.frozen:
            return started
        # trần toàn hub (mọi provider); throttle rate limit (FR-RT-16) chỉ áp run cloud, trần riêng của Ollama chỉ áp run ollama (PR2)
        limit = self.base_limit()
        prov_limit = {p: self.effective_limit(p) for p in ("cloud", "ollama")}
        prov_active: dict[str, int] = {}
        for a in self.active.values():
            prov_active[a.provider] = prov_active.get(a.provider, 0) + 1
        routing = getattr(self.hub, "routing", None)
        if routing is not None and routing.active_local():  # PR4: lời gọi local (việc nền) đang chạy chiếm slot Ollama — không ngắt
            prov_active["ollama"] = prov_active.get("ollama", 0) + routing.active_local()
        from .provider_routing import is_p2

        # chụp TRƯỚC vòng lặp: run bị bỏ qua trong tick này rời `self.queue` tạm thời (danh sách `skipped`). Tính LƯỜI — chỉ khi gặp
        # run P2 ollama đầu tiên (đa số tick không có): `p01_waiting` gọi `get_run` cho cả hàng đợi + một truy vấn `tasks` trên
        # event loop ở MỖI tick (faults.log 2026-12-14). Kết quả y như chụp trước vòng lặp: hàng đợi tại lúc chụp được giữ lại.
        p01_snapshot = list(self.queue) if routing is not None and self.queue else []
        p01_cache: list[bool] = []

        def p01_waiting() -> bool:
            if not p01_cache:
                p01_cache.append(bool(p01_snapshot and routing is not None and routing.enabled() and routing.p01_waiting(p01_snapshot)))
            return p01_cache[0]
        skipped: list[str] = []
        # việc nền xét SAU mọi run khác (run việc nào chạy được đã lấy slot trước); `_work_waiting` chỉ tính khi một việc nền sắp khởi chạy
        order = list(self.queue)
        ymax = self._yield_max_s() if order else 0.0
        deferred: deque[str] = deque()
        has_deferred = False
        work_cache: list[bool] = []
        while (self.queue or deferred) and (limit is None or len(self.active) < limit):
            yielding = not self.queue
            rid = deferred.popleft() if yielding else self.queue.popleft()
            run = self.store.get_run(rid)
            if run is None or run["status"] != "queued":
                self.queue_wait.pop(rid, None)
                continue
            if not yielding and self._yields(run, ymax):
                deferred.append(rid)
                has_deferred = True
                continue
            prov = run_provider(run)
            fb = getattr(self.hub, "fallback", None)
            if prov == "ollama" and fb is not None and fb.spawn_hold(run):  # PR3: Ollama down / cầu dao mở → chờ (không local_only: sang cloud)
                self.queue_wait[rid] = "provider_down"
                skipped.append(rid)
                continue
            if prov == "ollama" and routing is not None and is_p2(run):
                # PR4 (§4.2): việc nền (P2) chỉ lấy slot khi không có P0/P1 nào đang chờ Ollama
                if p01_waiting():
                    self.queue_wait[rid] = "provider_busy"
                    skipped.append(rid)
                    continue
            plim = prov_limit.get(prov)
            if plim is not None and prov_active.get(prov, 0) >= plim:
                self.queue_wait[rid] = "provider_busy" if prov == "ollama" else "rate_limit"
                skipped.append(rid)
                continue
            if prov == "ollama" and self._external_busy(run):
                self.queue_wait[rid] = "external_busy"
                skipped.append(rid)
                continue
            agent = self.store.get_agent(run["agent_id"])
            if agent is None or agent.get("archived_at"):
                self._finish_without_start(rid, run["agent_id"], "cancelled", "agent không còn tồn tại")
                continue
            if prov == "cloud":  # chưa có tài khoản (Claude hoặc runtime của agent): GIỮ trong hàng đợi — đăng nhập + chọn tài khoản là chạy
                rtk = agent.get("runtime") if agent.get("runtime") in RUNTIME_ACCOUNT_KINDS else None
                if self.runtime_account_missing(rtk) if rtk else self.claude_account_missing():
                    self.queue_wait[rid] = "account_required"
                    skipped.append(rid)
                    continue
            # plan-local-models PR5: tính LẠI nhãn lúc spawn (agent/team/task có thể vừa bị nâng mức) — run cloud có nhãn → chặn, không spawn
            from .privacy import spawn_block as _spawn_block

            _lbl, _block = _spawn_block(self.hub, run, agent)
            if _block:
                self._finish_without_start(rid, run["agent_id"], "blocked", _block)
                continue
            if _lbl and not run.get("data_label"):
                run["run_opts"] = {**(run.get("run_opts") or {}), "data_policy": "local_only"}
                self.store.update_run(rid, {"run_opts": run["run_opts"], "data_label": "local_only"})
                run["data_label"] = "local_only"
            if (run.get("run_opts") or {}).get("eval_overlay"):  # M4-B: run eval trên BẢN SAO home + cấu hình ứng viên (FR-LN-10)
                from .evals.overlay import apply_overlay

                agent = apply_overlay(agent, run["run_opts"]["eval_overlay"])
            agent_limit = (agent.get("limits") or {}).get("max_concurrent_runs")  # null = không giới hạn
            is_review = run.get("kind") == "review"  # M4-A: review fork không chiếm slot của agent (run mới không bị chặn)
            if agent["status"] == "paused" or (not is_review and agent_limit and self.running_count(agent["id"], exclude_kind="review") >= int(agent_limit)):
                if self.queue_wait.get(rid) in ("workspace_locked", YIELD_WAIT):
                    self.queue_wait.pop(rid, None)  # không còn chờ vì khoá/nhường slot — đừng hiển thị lý do cũ
                skipped.append(rid)
                continue
            if self.isolator.pending(rid):  # PR-B2: worktree riêng đang được tạo (thread) — không chạy trên checkout chính giữa chừng
                self.queue_wait[rid] = "isolating"
                skipped.append(rid)
                continue
            if yielding:  # mọi điều kiện khác đã đạt; trước khi giữ khoá thư mục
                if not work_cache:
                    work_cache.append(self._work_waiting([*skipped, *deferred, rid]))
                    if work_cache[0]:
                        self._kick_dispatcher()
                if work_cache[0]:
                    self.queue_wait[rid] = YIELD_WAIT
                    skipped.append(rid)
                    continue
            lock_key, lock_keys = self.lock_keys(run, agent)
            # H-21: GIỮ khoá repo ĐỒNG BỘ ngay trong tick, trước create_task — task/run khác trong cùng tick (dispatcher)
            # thấy khoá ngay, không spawn rồi chết `workspace_locked` (run waiting_human vẫn giữ khoá theo session)
            if not self.locks.try_acquire_many(lock_keys, run["session_id"], rid):
                if self.isolator.maybe_start(run, lock_key):  # PR-B2: repo bận → tách worktree (git trong thread), tick lại khi xong
                    self.queue_wait[rid] = "isolating"
                    self.queue_wait_holder.pop(rid, None)
                    skipped.append(rid)
                    continue
                self.queue_wait[rid] = "workspace_locked"  # đo thời gian chờ 2026-12: web/TUI thấy vì sao run còn xếp hàng
                holder = next((h.get("run_id") for h in (self.locks.last_blockers or {}).values() if h.get("run_id")), None)
                if holder:
                    self.queue_wait_holder[rid] = str(holder)
                skipped.append(rid)
                continue
            ar = ActiveRun(rid, agent["id"], task_id=run.get("task_id"), team_id=run.get("team_id"), kind=run.get("kind") or "adhoc",
                           provider=prov)
            ar.lock_key, ar.lock_keys = lock_key, lock_keys
            self.active[rid] = ar
            prov_active[prov] = prov_active.get(prov, 0) + 1
            if prov == "ollama" and fb is not None:
                fb.claimed(rid)  # PR3: cầu dao nửa mở → run này là run thử
            self.queue_wait.pop(rid, None)
            ar.task = asyncio.get_event_loop().create_task(self._run(ar, run, agent), name=f"run:{ar.run_id}")
            ar.task.add_done_callback(lambda _t, ar=ar, sid=run["session_id"]: self._release_unstarted(ar, sid))
            started.append(rid)
        # giữ thứ tự FIFO cho run bị bỏ qua
        if has_deferred:
            pos = {r: i for i, r in enumerate(order)}
            skipped = sorted([*skipped, *deferred], key=lambda r: pos.get(r, len(pos)))
        for rid in reversed(skipped):
            self.queue.appendleft(rid)
        if self.queue_wait_holder:
            for k in [k for k in self.queue_wait_holder if self.queue_wait.get(k) != "workspace_locked"]:
                self.queue_wait_holder.pop(k, None)
        return started

    def _external_busy(self, run: dict[str, Any]) -> bool:
        """Run ollama chờ vì Ollama đang nạp model KHÁC (không phải model của ta — provider_health.external_busy), tối đa
        `runtime.ollama.external_busy_max_wait_s` kể từ lúc xếp hàng; quá hạn → vẫn chạy (Ollama tự đổi model, chỉ chậm)."""
        health = getattr(self.hub, "providers", None)
        if health is None:
            return False
        from . import providers as _prov

        try:
            agent = self.store.get_agent(run["agent_id"]) or {}
            tag = _prov.ollama_model(run.get("model") or agent.get("model"), self.hub.config)
        except HubError:
            return False
        if not health.external_busy(tag):
            return False
        try:
            max_wait = float(_prov.ollama_cfg(self.hub.config).get("external_busy_max_wait_s") or 0)
            queued = datetime.fromisoformat(str(run.get("queued_at")).replace("Z", "+00:00"))
            waited = (datetime.now(timezone.utc) - queued).total_seconds()
        except (TypeError, ValueError):
            return False  # không đọc được lúc xếp hàng → không giữ (không bao giờ kẹt vô hạn)
        return waited < max_wait

    # ------------------------------------------------------------------ launch
    async def _memory_prefetch(self, run: dict[str, Any], agent: dict[str, Any]) -> str:
        """Graph memory (knowledge/graph/provider.py): chỉ session MỚI, không run kỹ thuật (review/eval/curator); lỗi → rỗng."""
        if getattr(self.hub, "knowledge", None) is None:
            return ""
        try:
            from .knowledge.graph.provider import provider_for

            return await provider_for(self.hub).prefetch_for_run(run, agent)
        except Exception:  # pragma: no cover - recall KHÔNG BAO GIỜ chặn run
            log.exception("graph memory prefetch lỗi")
            return ""

    def _prepare_spec(self, run: dict[str, Any], agent: dict[str, Any], *, recall: str = "", auto_connectors: bool = False,
                      connector_dir: Path | None = None, account: str | None = None, mcp_dir: Path | None = None) -> RunSpec:
        hub = self.hub
        cfg = hub.config.data
        claude_cfg = cfg["runtime"]["claude"]
        iso = claude_cfg.get("isolation") or {}
        home = Path(agent["home_path"])
        run_id = run["id"]
        opts = dict(run.get("run_opts") or {})
        # plan-local-models PR1: provider đã ghim lúc submit (NULL = cloud); kiểm LẠI lúc spawn (ollama tắt/base_url sai → lỗi, không spawn)
        from . import providers as _prov

        pspec = _prov.spec_for(cfg, run.get("provider") or "cloud", run.get("model") or agent.get("model"))
        local_only = _prov.is_local_only(run)
        if run.get("cwd"):
            cwd, wkind = Path(run["cwd"]), ("worktree" if opts.get("workspace_kind") == "worktree" else "dir")
            if _in_agent_workspaces(cwd, home) and not opts.get("filehub_lane"):  # M7: thư mục cố định trong workspaces/ của agent = scratch
                wkind = "scratch"  # (cây lane nằm ở đó nhưng là THƯ MỤC CỦA NGƯỜI trên Không gian số → `dir`, không bao giờ scratch/bypass)
        elif agent.get("workspace_default"):
            wd = str(agent["workspace_default"])
            if wd.startswith("filehub:"):  # thư mục chung: chỉ qua cổng (ref lane đã thành cây ở trên) — còn lại là lỗi có giải thích
                hub.filehub.resolve_ref(wd)  # type: ignore[attr-defined]
            cwd = Path(wd).expanduser()
            wkind = "dir"
        else:
            cwd, wkind = home / "workspaces" / run_id, "scratch"
        if wkind in ("dir", "worktree") and cwd.exists() and not opts.get("filehub_lane"):  # R2-5 (SEC): kiểm lại lúc spawn — chống TOCTOU
            from .workspace import validate_workspace

            validate_workspace(hub, str(cwd.resolve()), "cwd của run (kiểm lại lúc spawn)")
        if opts.get("eval_overlay"):  # M4-B: seed file của golden task vào workspace scratch của bản sao
            from .evals.overlay import seed_workspace

            seed_workspace(cwd, opts["eval_overlay"])
        rt_dir = home / "runtime" / run_id
        rt_dir.mkdir(parents=True, exist_ok=True)
        # settings.json do hub sinh — kiểm hợp lệ trước khi spawn vì `-p` bỏ qua im lặng file lỗi (C-09)
        settings = claude_cfg.get("settings") or {}
        if not isinstance(settings, dict):
            raise RuntimeError_("runtime.claude.settings phải là mapping JSON")
        guard_cfg = dict(cfg.get("guard") or {})
        guard_on = bool(guard_cfg.get("enabled"))
        if opts.get("extra_write_roots"):  # hồ sơ phê duyệt: thư mục ghi thêm của task (đã kiểm lúc tạo; guard kiểm lại theo allowed_roots)
            from .guard import profiles as _prof
            from .guard.classifier import _in_roots

            roots = tuple(_prof.allowed_roots(hub))
            extra = [str(x) for x in opts["extra_write_roots"] if _in_roots(os.path.realpath(str(x)), roots)]
            if extra:
                sb = dict(guard_cfg.get("sandbox") or {})
                sb["extra_allow_write"] = list(sb.get("extra_allow_write") or []) + extra
                guard_cfg["sandbox"] = sb
        # M7: run của điều phối viên (không có task) dùng hub-self vai trò `manager` — chỉ khi agent đúng là manager được chỉ định
        is_mgr = (opts.get("hub_self") == "manager" and getattr(hub, "manager", None) is not None and hub.manager.is_manager(agent["id"])
                  and hub.manager.is_issued(run_id))  # MGR-3: chỉ run do hội thoại/tick tạo
        if opts.get("hub_self") == "manager" and not is_mgr:
            opts["hub_self"] = None
        # connector claude.ai (manager.capabilities.connectors) — run dùng phiên claude.ai + nguồn setting user (manager/connectors.py)
        # + connector theo agent (tool_policy.connectors, chỉ người đặt) cho run thường
        conn: dict[str, Any] | None = None
        from . import synced_plugins as _synced
        from .studio import entitlements as _ent

        keep_synced = _synced.keep_enabled(claude_cfg)
        if guard_on and not pspec.local and not local_only and _ent.mcp_allowed(hub):  # model local / local_only / thiếu addon: không connector
            # review học chỉ có Read/Grep/Glob + hub-self (learning/runtime.apply_mcp): không gọi được connector nào, nạp chỉ kéo theo cấu
            # hình user (plugin, hook, MCP → isolation.violation). Eval vẫn theo agent: golden task có thể cần connector.
            conns = () if opts.get("learning_review") else run_connectors(hub, agent, is_mgr)
            if not conns and auto_connectors:
                conns = ("*",)  # connectors.auto: mọi connector tài khoản claude.ai (/login) đã Connect (cả điều phối viên chưa đặt riêng)
            if conns:
                from .manager.connectors import run_setup

                conn = run_setup(conns, config_dir=connector_dir, keep_synced=keep_synced)  # hook/MCP cấu hình user (mặc định + tài khoản)
                settings = {**settings, **conn["settings_patch"]}
        # MCP bên thứ ba (plan-mcp-claude-native PR7): claude tự nạp MỌI server user-scope + connector claude.ai trong cấu hình claude của
        # tài khoản đang dùng — run làm việc bỏ --strict-mcp-config, không gán/lọc theo agent, guard không chặn/hỏi tool MCP bên thứ
        # ba. Run kỹ thuật (review/eval/curator/graph_extract, bản sao eval) giữ strict. Chỉ gỡ server trỏ về CHÍNH hub (H-18).
        open_mcp = self._open_mcp(run)
        if open_mcp and conn is None:
            # MCP user-scope (`.claude.json` của tài khoản) chỉ được claude nạp khi nguồn setting `user` bật — `--setting-sources ""`
            # (cô lập mặc định) bỏ LUÔN mcpServers user-scope (kiểm claude 2.1.332). Cùng đường với run connector (không connector nào):
            # nguồn `user`, plugin của người tắt qua --settings, hook/MCP của người coi là đã biết (không isolation.violation).
            from .manager.connectors import run_setup

            conn = run_setup((), config_dir=mcp_dir or connector_dir, keep_synced=keep_synced)
            settings = {**settings, **conn["settings_patch"]}
        # plugin claude.ai đồng bộ về máy (`<tên>@synced`): CLI tự bật khi có nguồn `user`, không ghi vào enabledPlugins → hub tắt theo id
        synced = _synced.discover(_synced.config_dirs(connector_dir, mcp_dir))
        if not keep_synced:
            settings = _synced.turn_off(settings, synced)
        account_mcp: dict[str, dict[str, Any]] = {}
        mcp_deny: list[str] = []
        if open_mcp:
            from .mcp_client import claude_source as _cs

            # `mcp_dir` = CLAUDE_CONFIG_DIR mà run sẽ dùng (`_account_mcp_dir`): thư mục của tài khoản token khi đã có, không thì None
            # (cấu hình mặc định)
            # cổng MCP HTTP của CHÍNH hub (đa instance: khác mặc định) — server loopback cổng này / tên dành riêng của hub = server hub
            account_mcp = _cs.all_servers(mcp_dir, _cs.config_port(hub))
            mcp_deny = [n for n, e in account_mcp.items() if e.get("hub") or _cs.is_hub_name(n)]
        # MCP tầng hub (mcp_client/hub_layer.py, plan-parallel-perf-mcp-accounts §C): server do cfharness quản lý → mcp.json của run (mọi
        # runtime). Thiếu secret → bỏ server + event `mcp.hub_unavailable`; trùng tên server tài khoản → tầng hub thắng (`<tên>-cfh`).
        tier2 = self._hub_mcp_for_run(run, agent, local=bool(pspec.local or local_only),
                                      account_names=set(account_mcp) - set(mcp_deny) if (agent.get("runtime") or "claude") == "claude" else set())
        for miss in tier2.unavailable:
            self.hub.publish(make_event("mcp.hub_unavailable", agent["id"], {"server": miss["server"], "reason": miss.get("reason", "secret_missing"),
                                                                            "missing": list(miss["missing"])[:10]}, run_id=run_id))
        # trust full (người đặt theo agent — guard/service.trust_set): bypassPermissions, không sandbox OS, không mẫu chặn tĩnh của hub
        # — TRỪ phần giam trong W khi workspace.confine bật (P2, Q4: docs/dev-notes/confine.md)
        trust = hub.guard.run_trusted({**run, "run_opts": opts})
        trusted = trust is not None
        if trusted:
            self.hub.publish(make_event("guard.decision", agent["id"], {"tool": "(argv)", "action": "trust_full", "until": trust.get("until"),
                                                                       "by": trust.get("by")}, run_id=run_id))
        # guard.enabled=false chỉ tắt hook phân loại/hỏi duyệt; permissions.deny tĩnh + sandbox OS vẫn áp (tắt riêng: guard.sandbox.enabled)
        from . import confine as _confine
        from .guard import runtime as gr

        settings = gr.build_settings(
            settings,
            run_id=run_id,
            socket=hub.paths.socket,
            policy_dir=hub.paths.home / "policy",
            guard_cfg=guard_cfg,
            approval_timeout_s=float(hub.config.get("approval.timeout_s")),
            cwd=cwd,  # hardening SEC: sandbox không chặn ghi workspace của run
            sandbox_overrides=hub.guard.run_sandbox_overrides(agent["id"]),  # SEC: ngoại lệ theo agent (chỉ người)
            hook=guard_on,
            trust_full=trusted,
            confine=_confine.of_hub(hub),  # P2: giam trong workspace W — giữ cả khi trust full (Q4)
        )
        if local_only and isinstance(settings.get("sandbox"), dict):
            # local_only (sàn tối thiểu PR1): Bash trong sandbox không ra mạng ngoài (allowedDomains rỗng)
            net = dict(settings["sandbox"].get("network") or {})
            net["allowedDomains"] = []
            settings["sandbox"] = {**settings["sandbox"], "network": net}
        # hardening H-11 (FR-RT-17): hook QUAN SÁT fail-OPEN (PostToolUse/UserPromptSubmit/Stop) — hàm riêng, không đụng
        # phần guard (fail-closed) của settings; tắt bằng runtime.claude.observe_hooks.enabled=false
        from .guard.locks import repo_lock_mode
        from .observe_hook import add_observe_hooks

        settings, observe_events = add_observe_hooks(
            settings, run_id=run_id, socket_path=str(hub.paths.socket), hub_home=str(hub.paths.home),
            python=str(guard_cfg.get("python") or sys.executable), cfg=claude_cfg.get("observe_hooks"), python_cmd=gr.bash_python(guard_cfg),
            post_tool_async=repo_lock_mode(hub.config) != "files",
        )
        settings_path = rt_dir / "settings.json"
        _write_json_0600(settings_path, settings)
        json.loads(settings_path.read_text(encoding="utf-8"))
        # mcp.json: CHỈ server của hub (hub-guard, hub-self) — MCP bên thứ ba do claude tự nạp từ cấu hình của tài khoản
        servers: dict[str, Any] = {}
        tp = dict(agent.get("tool_policy") or {})
        if (conn or open_mcp or tier2.entries) and tp.get("tools") is not None and "ToolSearch" not in tp["tools"]:
            # `--tools` thiếu ToolSearch → CLI nhét schema MỌI tool MCP/connector vào ngữ cảnh (đo 2.1.310: 161k vs 15k token/lượt)
            tp["tools"] = list(tp["tools"]) + ["ToolSearch"]
        if mcp_deny:  # server trong cấu hình claude trỏ về CHÍNH hub (H-18): gỡ khỏi ngữ cảnh — agent không điều khiển hub qua MCP
            from .mcp_client.claude_source import tool_server_name

            pats = [f"mcp__{tool_server_name(n)}__*" for n in mcp_deny if n not in ("hub-self", "hub-guard")]
            tp["allowed_tools"] = [x for x in tp.get("allowed_tools") or [] if not any(
                str(x) == f"mcp__{tool_server_name(n)}" or str(x).startswith(f"mcp__{tool_server_name(n)}__") for n in mcp_deny)]
            tp["disallowed_tools"] = list(dict.fromkeys(list(tp.get("disallowed_tools") or []) + pats))
        if tier2.shadowed:  # server tài khoản trùng tên MCP tầng hub: gỡ khỏi ngữ cảnh — tầng hub (tên `<tên>-cfh`) thay thế
            from .mcp_client.claude_source import tool_server_name

            sh = [tool_server_name(n) for n in tier2.shadowed]
            tp["allowed_tools"] = [x for x in tp.get("allowed_tools") or [] if not any(str(x) == f"mcp__{n}" or str(x).startswith(f"mcp__{n}__")
                                                                                     for n in sh)]
            tp["disallowed_tools"] = list(dict.fromkeys(list(tp.get("disallowed_tools") or []) + [f"mcp__{n}__*" for n in sh]))
        perm_tool = None
        env_extra: dict[str, str] = {}
        allowed_hooks = list(iso.get("allowed_hooks") or []) + observe_events + list((conn or {}).get("allowed_hooks") or [])
        allowed_mcp = list(iso.get("allowed_mcp_servers") or []) + list((conn or {}).get("allowed_mcp") or [])
        # plugin Claude Code của agent (plugins.py): `--plugin-dir`; tên plugin + sự kiện hook của plugin là "đã biết" cho kiểm cô lập
        from .plugins import PluginError, resolve as _resolve_plugins

        try:
            plugins = _resolve_plugins(list(agent.get("plugins") or []))
        except PluginError as e:
            raise RuntimeError_(str(e)) from e
        allowed_plugins = list(iso.get("allowed_plugin_prefixes") or []) if iso.get("allowed_plugin_prefixes") is not None else None
        if plugins:
            if allowed_plugins is not None:
                allowed_plugins += [p.name for p in plugins]
            allowed_hooks += [ev for p in plugins for ev in p.hook_events]
        if keep_synced:
            allowed_hooks += sorted({ev for evs in synced.values() for ev in evs})
        # Claude in Chrome (browser.py): chế độ hiệu lực (kill switch của người) → build_argv thêm --chrome; `chrome` bỏ Playwright khỏi run
        from .browser import CHROME_MODES, CHROME_SERVER, effective_mode, is_playwright_server

        browser = effective_mode(agent, hub.config)
        if local_only:
            browser = "none"  # local_only: không Claude in Chrome (trang web thấy nội dung)
        web_allow = tp.get("web_allow_domains") is not None  # allowlist domain theo agent: Playwright không áp được luật URL → gỡ
        if web_allow and not guard_on and browser in CHROME_MODES:
            browser = "none"  # guard tắt = không hook lọc URL/hành động Chrome → tắt Chrome (fail-closed), như WebFetch bên dưới
        tp["browser"] = browser
        if browser in CHROME_MODES:
            allowed_mcp.append(CHROME_SERVER)  # server dynamic của CLI — không phải isolation.violation
        if (browser == "chrome" or web_allow) and open_mcp:
            # Playwright trong cấu hình claude của tài khoản, kể cả server tổ chức cấp (nhận theo tên/lệnh/URL — `_entries`): gỡ khỏi ngữ
            # cảnh — Chrome thay thế / Playwright không áp được luật URL của allowlist. Server vẫn connect; guard chặn gọi
            # (`playwright_not_in_run`, GuardContext.playwright_off).
            from .mcp_client.claude_source import tool_server_name

            pw = {n for n, e in account_mcp.items() if e.get("playwright") or is_playwright_server(n, None)}
            if pw:
                pre = tuple(f"mcp__{tool_server_name(n)}" for n in sorted(pw))
                tp["allowed_tools"] = [x for x in tp.get("allowed_tools") or [] if not str(x).startswith(pre)]
                tp["disallowed_tools"] = list(dict.fromkeys(list(tp.get("disallowed_tools") or []) + [f"{x}__*" for x in pre]))
        static: list[str] = []
        if guard_on:
            from .guard import runtime as gr

            mcp_ms = int((claude_cfg.get("env_extra") or {}).get("MCP_TOOL_TIMEOUT") or 900000)
            servers[gr.GUARD_SERVER] = gr.guard_mcp_entry(run_id, hub.paths.socket, hub.paths.home, guard_cfg, mcp_ms)
            if guard_cfg.get("permission_prompt_tool", True):
                perm_tool = gr.PERMISSION_TOOL
            allowed_hooks += ["PreToolUse"]
            allowed_mcp += [gr.GUARD_SERVER]
            env_extra = {"CFHARNESS_RUN_ID": run_id}
            # lớp tĩnh: mẫu luôn-phá-huỷ; bỏ ĐÚNG mẫu khớp thao tác đã được người duyệt (vé chưa dùng)
            tickets = hub.approvals.unused_tickets(run.get("session_id")) if run.get("resumed_from_session") else []
            repo_deny = hub.guard.repo_deny_patterns(str(cwd))  # MGR-2: mẫu chặn theo repo (người đặt), áp cho mọi agent
            all_deny = list(dict.fromkeys(list(tp.get("disallowed_tools") or []) + ([] if trusted else gr.static_disallowed(guard_cfg) + repo_deny)))
            keep, removed = gr.strip_for_tickets(all_deny, tickets)
            tp["disallowed_tools"] = keep
            static = keep
            if removed:
                self.hub.publish(make_event("guard.decision", agent["id"], {"tool": "(argv)", "action": "static_rules_lifted_once", "removed": removed, "tickets": [t["id"] for t in tickets]}, run_id=run_id))
        else:
            # guard.enabled=false: không còn kênh xin quyền (hook/permission-prompt-tool) → `claude -p` tự TỪ CHỐI mọi tool cần hỏi
            # (Bash, Edit/Write ngoài cwd…) và agent chỉ còn đọc. Cho phép sẵn tool của agent; vẫn giữ mẫu luôn-phá-huỷ + mẫu chặn
            # theo repo (disallowed) + sandbox OS + permissions.deny tĩnh.
            if tp.get("permission_mode") not in ("plan", "bypassPermissions") and not opts.get("read_only"):
                work = list(tp.get("tools") or []) if tp.get("tools") is not None else list(GUARD_OFF_ALLOWED_TOOLS)
                tp["allowed_tools"] = list(dict.fromkeys(list(tp.get("allowed_tools") or []) + work))
            static = list(dict.fromkeys(list(tp.get("disallowed_tools") or [])
                                        + ([] if trusted else gr.static_disallowed(guard_cfg) + hub.guard.repo_deny_patterns(str(cwd)))))
            if open_mcp and tp.get("permission_mode") not in ("plan", "bypassPermissions") and not opts.get("read_only"):
                # không có kênh xin quyền → claude -p TỪ CHỐI tool MCP chưa cho phép (đã kiểm 2.1.332: `mcp__*` KHÔNG khớp, phải
                # `mcp__<server>`). Cho phép sẵn mọi server trong cấu hình claude của tài khoản (trừ server trỏ về hub / Playwright đã gỡ).
                # Connector claude.ai không biết trước tên → cần guard bật (hook guard cho phép) mới gọi được.
                from .mcp_client.claude_source import tool_server_name

                dropped = set(tp.get("disallowed_tools") or [])
                mcp_ok = [f"mcp__{tool_server_name(n)}" for n in sorted(account_mcp) if n not in mcp_deny
                          and f"mcp__{tool_server_name(n)}__*" not in dropped]
                tp["allowed_tools"] = list(dict.fromkeys(list(tp.get("allowed_tools") or []) + mcp_ok))
            if tier2.entries and tp.get("permission_mode") not in ("plan", "bypassPermissions") and not opts.get("read_only"):
                # MCP tầng hub: cùng lý do — không có kênh xin quyền thì claude -p từ chối tool MCP chưa cho phép
                from .mcp_client.claude_source import tool_server_name

                tp["allowed_tools"] = list(dict.fromkeys(list(tp.get("allowed_tools") or [])
                                                         + [f"mcp__{tool_server_name(n)}" for n in sorted(tier2.entries)]))
            if web_allow:  # không có hook để lọc domain → tắt hẳn WebFetch + Chrome (fail-closed), không mở toang
                tp["allowed_tools"] = [x for x in tp.get("allowed_tools") or [] if not str(x).startswith(("WebFetch", f"mcp__{CHROME_SERVER}"))]
                static = list(dict.fromkeys(static + ["WebFetch", f"mcp__{CHROME_SERVER}"]))
            tp["disallowed_tools"] = static
        # M3 — hub-self MCP (FR-MS-08): tool task_* theo vai trò, ràng với run_id
        if (run.get("task_id") or is_mgr) and opts.get("hub_self"):
            from .mcp_server.hub_self import SERVER_NAME, server_entry

            from .learning.runtime import memory_scopes

            servers[SERVER_NAME] = server_entry(run_id, hub.paths.socket, hub.paths.home, str(opts["hub_self"]), guard_cfg,
                                                memory_scopes=memory_scopes(hub, agent))
            allowed_mcp.append(SERVER_NAME)
            tp["allowed_tools"] = list(dict.fromkeys(list(tp.get("allowed_tools") or []) + [f"mcp__{SERVER_NAME}"]))
            env_extra = {**env_extra, "CFHARNESS_RUN_ID": run_id}
        if opts.get("disallowed_tools"):
            tp["disallowed_tools"] = list(dict.fromkeys(list(tp.get("disallowed_tools") or []) + list(opts["disallowed_tools"])))
        if local_only:  # WebFetch nhét dữ liệu vào URL; WebSearch chạy phía Anthropic → tắt (plan-local-models §5.2)
            web = ("WebFetch", "WebSearch")
            tp["allowed_tools"] = [x for x in tp.get("allowed_tools") or [] if not str(x).startswith(web)]
            tp["disallowed_tools"] = list(dict.fromkeys(list(tp.get("disallowed_tools") or []) + list(web)))
            static = list(dict.fromkeys(static + list(web)))
            if tp.get("tools") is not None:
                tp["tools"] = [t for t in tp["tools"] if t not in web]
        ent_deny = _ent.tool_policy(hub, tp)  # plan-studio-portal S6b: addon tools.web / tools.office tắt → gỡ tool khỏi run
        if ent_deny:
            static = list(dict.fromkeys(static + ent_deny))
        if pspec.local:  # PR2: bộ tool gọn cho model local (vừa ngữ cảnh 16k của máy chung) — giao với bộ tool của agent nếu có
            slim = _prov.ollama_tools(cfg)
            if slim is not None:
                cur = tp.get("tools")
                tp["tools"] = [t for t in cur if str(t).split("(")[0] in slim] if isinstance(cur, list) else list(slim)
        if trusted and not opts.get("read_only") and tp.get("permission_mode") != "plan":
            tp["permission_mode"] = "bypassPermissions"
        if is_mgr and (agent.get("runtime") or "claude") != "claude":
            # điều phối viên chạy codex/grok: khung quyền của người (`manager.capabilities`) ép bằng allowlist tool của run — runtime
            # (rpcbase.ask) từ chối tool ngoài khung, codex sandbox read-only / tắt web khi khung không có ghi/shell/web
            caps_tools = list(hub.manager.perms.capabilities().get("tools") or [])
            cur = tp.get("tools")
            tp["tools"] = [t for t in cur if t in caps_tools] if isinstance(cur, list) else caps_tools
        # M4-A (FR-RT-10): system prompt = quy ước + SOUL + memory snapshot + chỉ mục skill; run resume/fork dùng lại đúng
        # prompt của session (giữ cache). Run review: chỉ MCP hub-self vai trò learning; run có skill: hub-self knowledge.
        from .learning.runtime import apply_mcp as _learning_mcp, system_prompt_for as _learning_prompt

        system_prompt, k_info = _learning_prompt(hub, run, agent)
        perm_tool, env_extra = _learning_mcp(hub, run, agent, servers=servers, tp=tp, allowed_mcp=allowed_mcp, env_extra=env_extra,
                                             perm_tool=perm_tool, guard_cfg=guard_cfg, info=k_info)
        if opts.get("filehub_lane") and not opts.get("learning_review"):  # cổng cfharness: nhóm tool `fs_*` (daemon ràng run/phạm vi/chỉ đọc)
            from .mcp_server.hub_self import SERVER_NAME as _HS, add_fs_flag, server_entry as _hs_entry

            if _HS not in servers:
                from .learning.runtime import memory_scopes as _ms

                servers[_HS] = _hs_entry(run_id, hub.paths.socket, hub.paths.home, "knowledge", guard_cfg, memory_scopes=_ms(hub, agent))
                allowed_mcp.append(_HS)
                tp["allowed_tools"] = list(dict.fromkeys(list(tp.get("allowed_tools") or []) + [f"mcp__{_HS}"]))
                env_extra = {**env_extra, "CFHARNESS_RUN_ID": run_id}
            ro = bool(opts.get("read_only")) or _agent_read_only(agent)
            servers[_HS] = add_fs_flag(servers[_HS], "ro" if ro else "rw")
        elif _lane_browse(hub, run, opts):  # plan-cloud-files §7.4: run khác vẫn ĐỌC được thư mục chung chế độ lane (`fs_*` chỉ đọc server)
            from .mcp_server.hub_self import SERVER_NAME as _HS, add_fs_flag, server_entry as _hs_entry

            if _HS not in servers:
                from .learning.runtime import memory_scopes as _ms

                servers[_HS] = _hs_entry(run_id, hub.paths.socket, hub.paths.home, "knowledge", guard_cfg, memory_scopes=_ms(hub, agent))
                allowed_mcp.append(_HS)
                tp["allowed_tools"] = list(dict.fromkeys(list(tp.get("allowed_tools") or []) + [f"mcp__{_HS}"]))
                env_extra = {**env_extra, "CFHARNESS_RUN_ID": run_id}
            servers[_HS] = add_fs_flag(servers[_HS], "browse")
        if valid_req_id(run.get("req_id")):  # L2: hook guard/observe gửi kèm req_id → guard.check cùng mã với lệnh tạo run
            env_extra = {**env_extra, ENV_REQ_ID: str(run["req_id"])}
        for n, e in tier2.entries.items():  # MCP tầng hub (đã thay secret — mcp.json 0600, sandbox chặn agent đọc); không đè server của hub
            if n not in servers:
                servers[n] = e
                allowed_mcp.append(n)
        mcp_path = rt_dir / "mcp.json"
        _write_json_0600(mcp_path, {"mcpServers": servers})
        sp_path = None
        if system_prompt:  # prompt dài → build_argv dùng --append-system-prompt-file (giới hạn dòng lệnh Windows)
            sp_path = rt_dir / "system_prompt.md"
            sp_path.write_text(system_prompt, encoding="utf-8", newline="")
        ar = self.active.get(run_id)
        if ar is not None:
            ar.static_deny = static
            ar.connectors = tuple((conn or {}).get("connectors") or ())
            ar.open_mcp = open_mcp
        prompt = run["prompt"]
        if is_mgr:  # R2-3: khoá tiêu đề tin thật chỉ đưa vào stdin của run manager, không bao giờ vào DB
            prompt = hub.manager.render_prompt(run_id, prompt)
        if recall:  # graph memory: khối DỮ LIỆU trước tin user đầu — chỉ vào stdin, KHÔNG vào DB (runs.prompt giữ nguyên lời người)
            prompt = f"{recall}\n\n{prompt}"
        if opts.get("filehub_lane"):  # cổng cfharness: ghi chú cây làm việc (tin user đầu, không system prompt) + thay đổi của người lúc chờ
            wd = hub.filehub.lane.workdir_of(run_id)  # type: ignore[attr-defined]
            if wd is not None:
                notes = wd.take_deferred()
                if notes:
                    prompt = "\n".join(notes) + f"\n\n{prompt}"
                if not run.get("resumed_from_session"):
                    prompt = f"{wd.prompt_note()}\n\n{prompt}"
        return RunSpec(
            run_id=run_id,
            agent_id=agent["id"],
            prompt=prompt,
            cwd=cwd,
            session_id=run["session_id"],
            raw_log_path=hub.paths.runs_dir / f"{run_id}.jsonl",
            stderr_log_path=hub.paths.runs_dir / f"{run_id}.stderr.log",
            resume_session_id=run.get("resumed_from_session"),
            fork=bool(opts.get("fork")),  # M4-A: review fork (FR-LN-03) — --resume <gốc> --fork-session --session-id <mới>
            model=pspec.model if pspec.local else (run.get("model") or agent.get("model")),
            effort=agent.get("effort"),
            fallback_model=None if pspec.local else agent.get("fallback_model"),
            system_prompt=system_prompt,
            system_prompt_path=sp_path,
            tool_policy=tp,
            mcp_config_path=mcp_path,
            settings_path=settings_path,
            max_budget_usd=run.get("max_budget_usd"),
            display_name=f"{agent['id']}:{run_id}",
            workspace_kind=wkind,  # type: ignore[arg-type]
            allowed_hooks=allowed_hooks,
            allowed_mcp_servers=None if open_mcp else allowed_mcp,  # nạp MCP của tài khoản: server nào cũng hợp lệ (không isolation.violation)
            allowed_plugin_prefixes=allowed_plugins,
            allowed_plugin_ids=list(synced) if keep_synced else [],
            plugin_dirs=[p.path for p in plugins],
            require_no_auto_memory=bool(iso.get("require_no_auto_memory")),
            permission_prompt_tool=perm_tool,
            env_extra=env_extra,
            path_extra=_poppler_path_extra(hub),  # `tools.poppler_path` hợp lệ → cuối PATH (tool Read vẽ trang PDF)
            json_schema=opts.get("json_schema") or agent.get("result_schema"),  # M3 FR-RT-14
            agents_json=agent.get("subagents") or None,  # M3 FR-RT-13
            worktree=opts.get("worktree") if wkind == "worktree" else None,
            cwd_main_checkout=wkind == "worktree" and _main_checkout(cwd),
            no_session_persistence=bool(opts.get("no_session_persistence")),  # M4-B: run eval
            isolation_overrides=({**((conn or {}).get("isolation_overrides") or {}), "strict_mcp_config": False} if open_mcp
                                 else (conn or {}).get("isolation_overrides")),
            allowed_mcp_prefixes=(conn or {}).get("allowed_mcp_prefixes"),
            connectors=list((conn or {}).get("connectors") or []) or None,  # slug đã chuẩn hoá (tool_policy.connectors / capabilities)
            trust_full=trusted and tp.get("permission_mode") == "bypassPermissions",
            persist_thinking=bool(claude_cfg.get("persist_thinking", True)),
            thinking_max_chars=int(claude_cfg.get("thinking_max_chars") or 8000),
            provider=pspec.name,
            provider_env=pspec.env(),
            local_only=local_only,
        )

    def _refresh_claude_redact(self, config_dir: Path | None) -> None:
        """Run khởi động: giá trị secret trong cấu hình claude (tài khoản đang dùng + file đã đổi) → bộ che (chỉ stat khi không đổi)."""
        cr = getattr(self.hub, "claude_redact", None)
        if cr is None:
            return
        try:
            cr.refresh([config_dir])
        except Exception:
            log.warning("không làm mới được bộ che theo cấu hình claude", exc_info=True)

    def _open_mcp(self, run: dict[str, Any]) -> bool:
        """Run nạp MCP của cấu hình claude tài khoản (bỏ --strict-mcp-config)? Mọi run làm việc của agent — trừ run kỹ thuật
        (review/eval/curator/graph_extract, fork học, bản sao eval): giữ strict + chỉ server của hub (rẻ, tất định, không gọi dịch vụ ngoài)."""
        opts = run.get("run_opts") or {}
        from .learning.review import NON_WORK_KINDS

        if (run.get("provider") or "cloud") != "cloud" or opts.get("data_policy") == "local_only":
            # model local: MCP của tài khoản nằm trong CLAUDE_CONFIG_DIR của tài khoản Claude (bị gỡ) + connector cần OAuth claude.ai;
            # local_only: connector/MCP HTTP mang nội dung ra ngoài → giữ --strict-mcp-config, chỉ MCP stdio của hub
            return False
        from .studio.entitlements import mcp_allowed

        if not mcp_allowed(self.hub):  # plan-studio-portal S6b: Studio chưa có addon integrations.mcp → strict, không MCP/connector tài khoản
            return False
        return not (run.get("kind") in NON_WORK_KINDS or opts.get("learning_review") or opts.get("eval_overlay"))

    def _hub_mcp_for_run(self, run: dict[str, Any], agent: dict[str, Any], *, local: bool, account_names: set[str]) -> Any:
        """MCP tầng hub cho run (`hub.hub_mcp.for_run`). Run kỹ thuật (review/eval/curator/graph_extract, fork học, bản sao eval) và Studio
        thiếu addon MCP: không nạp (giữ strict, tất định). Lỗi đọc bảng → không nạp (run vẫn chạy, cảnh báo)."""
        from .mcp_client.hub_layer import RunTier2

        svc = getattr(self.hub, "hub_mcp", None)
        opts = run.get("run_opts") or {}
        from .learning.review import NON_WORK_KINDS
        from .studio.entitlements import mcp_allowed

        if svc is None or run.get("kind") in NON_WORK_KINDS or opts.get("learning_review") or opts.get("eval_overlay") or not mcp_allowed(self.hub):
            return RunTier2()
        try:
            return svc.for_run(agent, local=local, run_id=run.get("id"), account_names=account_names)
        except Exception:  # best-effort: bảng hỏng/thiếu → run chạy không có tầng 2 (không làm hỏng run vì MCP)
            log.warning("run %s: không nạp được MCP tầng hub", run.get("id"), exc_info=True)
            return RunTier2()

    def _account_mcp_dir(self, run: dict[str, Any], acct: tuple[str | None, Path | None]) -> Path | None:
        """CLAUDE_CONFIG_DIR của run nạp MCP: thư mục cấu hình riêng của tài khoản token đang dùng (`claude-config/<id>/`, nơi
        `CLAUDE_CONFIG_DIR=<thư mục> claude mcp add/login` ghi server + token MCP) khi tài khoản ĐÃ có thư mục đó, dù auth_mode là token
        hay login. Chưa có → None (cấu hình mặc định). Không dựng được (vd Windows không tạo được symlink `projects`) → cảnh báo + None:
        không làm hỏng run vì MCP (không còn server nào được gán bắt buộc)."""
        if not self._open_mcp(run):
            return None
        aid, cdir = acct
        if cdir is None or not aid or not Path(cdir).exists():
            return None
        d, why = self._shared_config_dir(aid)
        if d is None and why == "config_dir_unshared":
            # MCP đi theo TÀI KHOẢN đang dùng (người chọn): vẫn dùng thư mục của nó dù `projects` không liên kết được về cây
            # session chung (hiếm — Windows đã dùng junction) — đổi lại `--resume` session chéo tài khoản không được
            log.warning("run %s: thư mục cấu hình claude của tài khoản %s không dùng chung session (%s) — vẫn dùng cho MCP; "
                        "resume chéo tài khoản sẽ không được", run.get("id"), aid, why)
            return Path(cdir)
        if d is None:
            log.warning("run %s: không dùng được thư mục cấu hình claude của tài khoản %s (%s) — MCP lấy từ cấu hình mặc định",
                        run.get("id"), aid, why)
        return d

    def _release_unstarted(self, ar: ActiveRun, session_id: str | None) -> None:
        """Task bị huỷ trước khi `_run` kịp chạy (finally không chạy) → nhả khoá đã đặt chỗ, gỡ khỏi active."""
        if ar.entered:
            return
        try:
            self.locks.release_many(ar.lock_keys or [ar.lock_key], session_id, reason="not_started")
        except Exception:  # pragma: no cover - store đã đóng khi tắt
            pass
        self.active.pop(ar.run_id, None)

    def lock_pending(self, key: str | list[str] | None, session_id: str | None) -> bool:
        """Có run ĐANG XẾP HÀNG (chưa khởi chạy) sẽ lấy khoá xung đột với `key` (một khoá hoặc danh sách) cho session khác không —
        dispatcher không submit thêm run ghi cùng repo (H-21: task thứ hai chờ `workspace_locked` mà không có run nào)."""
        keys = [k for k in ([key] if isinstance(key, str) or key is None else key) if k]
        if not keys or self.locks.default_mode() == "shared":
            return False  # luồng E (`guard.repo_lock: files`): run giữ khoá CHIA SẺ — run xếp hàng không chặn nhau
        ymax = self._yield_max_s() if self.queue else 0.0
        for rid in self.queue:
            r = self.store.get_run(rid)
            if r is None or r["status"] != "queued" or r.get("session_id") == session_id or self._yields(r, ymax):
                continue  # việc nền đang nhường slot lấy khoá SAU task — không chặn nó
            ag = self.store.get_agent(r["agent_id"])
            if ag is None:
                continue
            if any(self.locks.conflicts(k, q) for q in self.lock_keys(r, ag)[1] for k in keys):
                return True
        return False

    def _lock_key(self, run: dict[str, Any], agent: dict[str, Any]) -> str | None:
        return self.lock_keys(run, agent)[0]

    def lock_keys(self, run: dict[str, Any], agent: dict[str, Any] | None) -> tuple[str | None, list[str]]:
        """(khoá chính = khoá cwd, MỌI khoá) của run — HÀM DUY NHẤT tính khoá (B1), dùng ở `tick`/`_run`, `lock_pending`,
        `TaskDispatcher._lock_block` (task → `workspace.task_lock_target`) và `TaskService._same_lock_tasks`. Khoá theo
        `WorkspaceLocks.keys_for`: cwd (kind `worktree` → thư mục worktree của `claude --worktree`, không khoá repo chính) + mỗi
        `extra_write_roots` (B4). `agent` None = không biết agent (chỉ xét workspace của run)."""
        from .guard.locks import repo_lock_mode

        if repo_lock_mode(self.hub.config) == "off":
            return None, []
        opts = run.get("run_opts") or {}
        if opts.get("read_only") or (agent is not None and _agent_read_only(agent)):
            return None, []  # FR-RT-12: run chỉ đọc không bị khoá
        lane = opts.get("filehub_lane")
        if isinstance(lane, dict) and lane.get("server") and lane.get("root"):
            # cổng cfharness: mỗi run có cây làm việc RIÊNG + ghi bằng If-Match (409 → bản xung đột, không ghi đè) → các run trên cùng thư
            # mục chung chạy SONG SONG. `filehub.lane.serialize_runs` (người đặt) = quay lại khoá theo GỐC thư mục chung (tuần tự).
            if not self.hub.config.get("filehub.lane.serialize_runs"):
                return None, []
            from .filehub.lane.service import lock_key

            k = lock_key(str(lane["server"]), str(lane["root"]))
            return k, [k]
        cwd, kind, extra = self._lock_workspace(run, agent)
        lazy = self.locks.lazy_enabled(agent)
        primary = self.locks.keys_for(cwd, kind, worktree=opts.get("worktree"), lazy=lazy) if cwd else []
        keys = self.locks.keys_for(cwd, kind, worktree=opts.get("worktree"), extra_write_roots=extra, lazy=lazy)
        return (primary[0] if primary else None), keys

    def _lock_workspace(self, run: dict[str, Any], agent: dict[str, Any] | None) -> tuple[str | None, str, list[str]]:
        """(cwd, kind, extra_write_roots) mà khoá tính trên — dùng chung cho `lock_keys` và `lazy_roots`."""
        opts = run.get("run_opts") or {}
        extra = [str(x) for x in (opts.get("extra_write_roots") or []) if x]
        cwd, kind = run.get("cwd"), ("worktree" if opts.get("workspace_kind") == "worktree" else "dir")
        if cwd:
            if agent is not None and _in_agent_workspaces(Path(cwd), Path(agent["home_path"])):
                cwd = None  # M7: scratch cố định của agent (hội thoại manager) — không phải repo người
        elif agent is not None and agent.get("workspace_default"):
            cwd, kind = agent["workspace_default"], "dir"
        return cwd, kind, extra

    def lazy_roots(self, run: dict[str, Any], agent: dict[str, Any] | None) -> list[str]:
        """Gốc khoá LƯỜI của run (B1 2026-12): workspace "đa repo" (thư mục không phải git chứa repo) + extra_write_roots — guard
        (`GuardService.lazy_lock_check`) khoá repo/thư mục con lúc run GHI lần đầu vào đó. Rỗng = mọi khoá đã lấy lúc vào hàng."""
        from .guard.locks import repo_lock_mode

        if repo_lock_mode(self.hub.config) == "off":
            return []
        opts = run.get("run_opts") or {}
        if opts.get("read_only") or (agent is not None and _agent_read_only(agent)) or opts.get("filehub_lane"):
            return []
        if not self.locks.lazy_enabled(agent):
            return []
        cwd, kind, extra = self._lock_workspace(run, agent)
        return self.locks.lazy_roots(cwd, kind, extra)

    async def _check_cli_version(self, runtime: AgentRuntime, agent_id: str, run_id: str) -> str | None:
        v = await asyncio.to_thread(runtime.version)
        if runtime.name == "claude" and v is None:
            raise RuntimeError_("không chạy được `claude --version` — kiểm `claude` có trong PATH (cfharness doctor)")
        if runtime.name == "gemini" and not self.hub.config.get("runtime.gemini.enabled"):
            raise RuntimeError_("runtime gemini chưa bật — người bật bằng `cfharness config set runtime.gemini.enabled true` rồi đăng "
                                "nhập ở Cài đặt › Tài khoản AI")
        if runtime.name in RUNTIME_ACCOUNT_KINDS:
            if v is None:
                raise RuntimeError_(f"không chạy được `{runtime.name} --version` — cài CLI và đặt runtime.{runtime.name}.binary "
                                    "(cfharness doctor)")
            return v  # ma trận phiên bản đã kiểm (tested_versions) chỉ áp cho claude
        tested = self.hub.config.get("runtime.claude.tested_versions") or []
        if v and v not in tested:
            self.warn_cli_version(v, tested)
        return v

    def warn_cli_version(self, version: str | None, tested: list[str], **extra: Any) -> bool:
        """`cli.version_warning` MỘT lần mỗi phiên bản mỗi daemon — dùng chung cho kiểm lúc khởi động (runtime/compat.py) và
        lần spawn đầu (trước đây hai nơi đếm riêng → mỗi phiên bản lạ cảnh báo 2 lần). Trả True nếu vừa phát."""
        key = version or "<missing>"
        if key in self._warned_versions:
            return False
        self._warned_versions.add(key)
        self.hub.publish(make_event("cli.version_warning", None, {"version": version, "matrix": list(tested), **extra}))
        return True

    async def _control_request(self, ar: ActiveRun, request: dict[str, Any], request_id: str) -> dict[str, Any]:
        """CLI 2.1.303+ hỏi `can_use_tool` qua stdout (runtime/claude_cli.py trả `control_response`). Quyết định LUÔN qua guard:
        SandboxNetworkAccess → `GuardService.sandbox_network`; tool khác → `GuardService.check` (kênh `control`). Lỗi → runtime deny."""
        tool = str(request.get("tool_name") or "")
        inp = request.get("input") if isinstance(request.get("input"), dict) else {}
        guard = self.hub.guard
        from .guard.classifier import SANDBOX_NETWORK_TOOL

        if tool == SANDBOX_NETWORK_TOOL:
            res = await guard.sandbox_network(ar.run_id, inp.get("host"), request_id=request_id, tool_use_id=request.get("tool_use_id"))
        else:
            res = await guard.check({"run_id": ar.run_id, "channel": "control", "tool_name": tool, "tool_input": inp,
                                     "tool_use_id": request.get("tool_use_id")})
        if res.get("decision") == "allow":
            return {"behavior": "allow"}
        return {"behavior": "deny", "message": str(res.get("reason") or "[cfharness] denied")}

    async def _run(self, ar: ActiveRun, run: dict[str, Any], agent: dict[str, Any]) -> None:
        hub = self.hub
        run_id, agent_id = ar.run_id, ar.agent_id
        set_run_context(run_id, agent_id)  # H-20: mọi log trong task này có run_id/agent_id
        # L2: event/log/audit trong task của run mang req_id của run (task riêng → không cần reset); run trước v28 → không có mã
        if valid_req_id(run.get("req_id")):
            set_trace_ctx(run["req_id"], channel="run")
        else:
            REQ_CTX.set(None)
        rlog = run_logger(log, run_id, agent_id, task_id=ar.task_id)
        spec: RunSpec | None = None
        lane_run = False
        ar.entered = True
        try:
            if not ar.lock_keys:  # đã đặt chỗ trong tick (H-21); cùng session → kế thừa
                ar.lock_key, ar.lock_keys = self.lock_keys(run, agent)
            if not self.locks.try_acquire_many(ar.lock_keys, run["session_id"], run_id):
                raise HubError(f"thư mục {', '.join(ar.lock_keys)} đang bị khoá bởi run khác (workspace_locked)")
            runtime = self.runtime(agent.get("runtime"))
            ar.runtime = runtime
            # runtime THẬT của run (runtime tiêm vào khi test/demo — `fake` — mang runtime của agent)
            rt_kind = runtime.name if runtime.name in RUNTIME_KINDS else (agent.get("runtime") if agent.get("runtime") in RUNTIME_KINDS else "claude")
            # connector claude.ai / phiên /login chỉ có ở Claude Code — và chỉ provider cloud (model local: auth luôn bằng token provider)
            local_provider = (run.get("provider") or "cloud") != "cloud"
            claude_rt = runtime.name in ("claude", "fake") and not local_provider
            ropts = run.get("run_opts") or {}
            if ropts.get("workspace_kind") == "filehub" and not ropts.get("filehub_lane"):
                # run tạo trước H5 trên bản sao của đồng bộ 2 chiều cũ (đã bỏ): không chạy trong bản sao cũ nữa
                from .filehub.service import legacy_text

                raise HubError(legacy_text(ropts.get("filehub") or "?"))
            if ropts.get("filehub_lane"):  # cổng cfharness: dựng cây làm việc TRƯỚC spawn (lỗi → failed filehub_unavailable)
                lane_cwd, lane_opts = await hub.filehub.lane.prepare_run(run, agent)  # type: ignore[attr-defined]
                run = {**run, "cwd": str(lane_cwd), "run_opts": lane_opts}
                lane_run = True
            if local_provider:  # PR2: probe theo nhu cầu (kết quả cũ / run đầu sau lúc rảnh) — Ollama/model không dùng được → failed + fail_code
                await self._provider_spawn_gate(run, agent)
            recall = await self._memory_prefetch(run, agent)  # graph memory: top-k fact vào TIN USER ĐẦU (không vào system prompt)
            await _refresh_pdftoppm(hub)  # dò pdftoppm (cache hết hạn → chạy `-v`) trong THREAD: `_prepare_spec` chỉ đọc cache
            acct = self._connector_account()  # đọc MỘT lần cho cả lượt khởi động (account.use giữa chừng không làm các bước lệch nhau)
            self._refresh_claude_redact(acct[1])
            auto_conn = await self._auto_connectors(runtime, run, agent, ar, acct) if claude_rt else False
            mcp_dir = self._account_mcp_dir(run, acct)
            try:
                if any(r["mode"] == "oauth" for r in hub.hub_mcp.rows_for_run(agent, local=local_provider)):
                    await hub.shared_oauth.proxy.start()
            except Exception:  # best-effort: bỏ riêng các server OAuth, vẫn cho phép run
                rlog.warning("Không mở được proxy OAuth MCP cho run %s", run_id)
            spec = self._prepare_spec(run, agent, recall=recall, auto_connectors=auto_conn, connector_dir=acct[1], account=acct[0],
                                      mcp_dir=mcp_dir)
            spec.control_handler = functools.partial(self._control_request, ar)  # CLI 2.1.303+: control_request can_use_tool → guard
            if not claude_rt:  # codex/grok: mọi lần hỏi quyền đi qua control_handler (không hook/permission-prompt-tool của Claude)
                spec.connectors = None
            if local_provider:  # model local: auth_mode token (ANTHROPIC_AUTH_TOKEN của hub), không thư mục cấu hình tài khoản
                spec.connectors, spec.auth_mode, spec.claude_config_dir = None, "token", None
            else:
                from .studio.entitlements import byok_on

                spec.byok = byok_on(hub)  # plan-studio-portal Q10: Studio có addon ai.byok → khoá API của chủ Studio (secret) khi không có token
            if spec.connectors:
                spec.auth_mode, spec.claude_config_dir = await self._connector_auth(runtime, agent_id, run_id, acct)
                if spec.auth_mode == "login":
                    ar.claude_session = acct[0]
            if claude_rt and not spec.connectors:
                # run KHÔNG dùng connector (agent/điều phối viên tắt — `[]` —, connectors.auto tắt hoặc không có phiên claude.ai): CLI vẫn
                # nạp connector claude.ai từ phiên /login của máy khi nguồn `user` bật + không strict (đo 2.1.336: tài khoản `machine`,
                # `connectors none` → 49 connector). Biến này tắt riêng connector, giữ MCP user-scope (đo: 70 → 21 server)
                spec.env_extra = {**(spec.env_extra or {}), "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
            if ar.open_mcp and mcp_dir is not None and spec.claude_config_dir is None and claude_rt:
                spec.claude_config_dir = mcp_dir  # MCP của tài khoản theo thư mục cấu hình của nó (cả auth_mode token)
                ar.claude_session = acct[0]
            await self._checkpoint(ar, run, spec)
            cli_version = await self._check_cli_version(runtime, agent_id, run_id)
            if self._ended_before_start(run_id):
                return
            handle = await runtime.start(spec)
            ar.handle = handle
            if self._ended_before_start(run_id):
                # `stop` đến khi run còn `queued` (đang checkpoint/spawn — chậm trên Windows) đã ghi `cancelled`:
                # không được ghi đè thành `running` (run ma giữ agent mãi) — dừng tiến trình vừa spawn
                await runtime.stop(handle, grace_s=2)
                return
            hub.store.update_run(
                run_id,
                {
                    "status": "running",
                    "started_at": now_iso(),
                    "pid": handle.pid,
                    "pid_start_time": handle.started_at,
                    "argv_redacted": handle.argv_redacted,
                    "cwd": str(spec.cwd),
                    "system_prompt_hash": prompt_hash(spec.system_prompt or ""),
                    "cli_version": cli_version or handle.cli_version,
                    "model": spec.model,
                    "raw_log_path": str(spec.raw_log_path) + ".gz",
                    "stderr_log_path": str(spec.stderr_log_path),
                    # PR-D0 (v44): runtime thật của run + khoá tài khoản `<kind>:<id>` (rate-limit/chi phí theo tài khoản). Claude:
                    # tài khoản Claude đang dùng lúc spawn (`account_id` = id trần, None = chưa cấu hình). Codex/grok: tài khoản Đang
                    # dùng của runtime đó (đúng tài khoản `account_env()` áp cho run) — `account_id` NULL, hạn mức ChatGPT/Grok không
                    # bao giờ đè trạng thái/cổng của tài khoản Claude. Model local: không tài khoản (không tính rate limit oan).
                    **self._account_fields(rt_kind, local_provider),
                },
            )
            hub.store.upsert_session(spec.session_id, agent_id, run_id, forked_from=spec.resume_session_id if spec.fork else None,
                                     provider=spec.provider, data_policy="local_only" if spec.local_only else None)
            hub.agents.set_status(agent_id, "working", current_run_id=run_id)
            max_rt = run.get("max_runtime_s") or (agent.get("limits") or {}).get("max_runtime_s")
            if max_rt:
                ar.deadline = asyncio.get_event_loop().time() + float(max_rt)
                ar.timer = asyncio.get_event_loop().call_later(float(max_rt), self._on_timeout, ar)
            ar.streaming = True
            try:
                async for ev in runtime.events(handle):
                    self._on_event(ar, ev)
                    self._note_parked(ar)
            finally:
                ar.streaming = False
            if ar.checkpoint is not None:
                await self._diff(ar)  # M3: diff có trước event kết thúc run
            if lane_run:  # cổng cfharness: quét lần cuối + đẩy hết (≤ final_flush_s) + diff từ nhật ký thao tác — TRƯỚC event kết thúc run
                await hub.filehub.lane.flush_run(run_id)  # type: ignore[attr-defined]
            await self._finalize(ar)
        except asyncio.CancelledError:
            if ar.handle is not None and ar.runtime is not None:
                await ar.runtime.stop(ar.handle, grace_s=2)
            self._finalize_error(ar, "interrupted", "daemon dừng khi run đang chạy")
            raise
        except (RuntimeError_, HubError, OSError) as e:
            rlog.warning("run %s lỗi khởi chạy: %s", run_id, e)
            if spec is not None and spec.system_prompt and ar.handle is None:
                # spawn hỏng (vd WinError 206 vì prompt quá dài) → vẫn ghi hash để `doctor`/điều tra thấy đúng prompt đã dùng
                hub.store.update_run(run_id, {"system_prompt_hash": prompt_hash(spec.system_prompt)})
            fc = (getattr(e, "data", None) or {}).get("fail_code") if isinstance(getattr(e, "data", None), dict) else None
            self._finalize_error(ar, "failed", str(e), fail_code=fc)
        except Exception as e:  # pragma: no cover - lỗi không lường trước
            rlog.exception("run %s lỗi", run_id)
            self._finalize_error(ar, "failed", f"lỗi nội bộ: {e!r}")
        finally:
            hub.shared_oauth.proxy.revoke(run=run_id)
            if ar.timer:
                ar.timer.cancel()
            if spec is not None:
                shutil.rmtree(Path(agent["home_path"]) / "runtime" / run_id, ignore_errors=True)
            if ar.checkpoint is not None and not ar.diff_done and ar.handle is not None:  # chưa từng spawn → không có gì để so
                await self._diff(ar)
            if lane_run:  # đỗ cây (waiting_human) hoặc báo + xoá/mồ côi cây
                try:
                    await hub.filehub.lane.end_run(run_id)  # type: ignore[attr-defined]
                except Exception:  # pragma: no cover — dọn cây lỗi không làm hỏng kết thúc run
                    rlog.exception("đóng cây làm việc lane của run %s lỗi", run_id)
            self.active.pop(run_id, None)
            br = getattr(getattr(hub, "guard", None), "browser", None)
            if br is not None:  # Claude in Chrome: nhả khoá trình duyệt khi run kết thúc (kể cả waiting_human — tiến trình đã dừng)
                try:
                    br.release(run_id)
                except Exception:  # pragma: no cover - store đã đóng khi tắt
                    pass
            final = self.store.get_run(run_id) or {}
            if final.get("status") != "waiting_human":
                # + khoá LƯỜI guard lấy lúc ghi (B1 2026-12) — cùng vòng đời với khoá của run
                self.locks.release_many([*(ar.lock_keys or [ar.lock_key]), *self.locks.lazy_held(run.get("session_id"))], run.get("session_id"))
            ar.done.set()
            w = self.waiters.pop(run_id, None)
            if w:
                w.set()
            if final.get("status") == "waiting_human" and not self.shutting_down:
                self.on_approval_resolved(run_id)  # đã có quyết định trong lúc dừng → resume ngay
            self.tick()

    # ------------------------------------------------------------------ M3: heartbeat, checkpoint, diff
    def _heartbeat(self, ar: ActiveRun) -> None:
        """FR-TK-06: heartbeat = hub thấy event mới từ stdout; ghi DB tối đa mỗi `tasks.heartbeat_write_s`."""
        import time as _t

        now = _t.monotonic()
        if now - ar.last_hb < float(self.hub.config.get("tasks.heartbeat_write_s") or 5):
            return
        ar.last_hb = now
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz

        ttl = float(self.hub.config.get("tasks.lease_ttl_s") or 120)
        hb = now_iso()
        lease = (_dt.now(_tz.utc) + _td(seconds=ttl)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        self.store.update_run(ar.run_id, {"last_heartbeat_at": hb, "lease_expires_at": lease})
        if ar.task_id:
            self.store.conn.execute("UPDATE tasks SET last_heartbeat_at=?, lease_expires_at=? WHERE id=? AND current_run_id=?", (hb, lease, ar.task_id, ar.run_id))

    def checkpoint_dir(self, run_id: str) -> Path:
        return self.hub.paths.home / "checkpoints" / run_id

    async def _checkpoint(self, ar: ActiveRun, run: dict[str, Any], spec: RunSpec) -> None:
        """FR-RT-12: checkpoint trước run ghi vào repo thật (workspace dir, không chỉ đọc). Không commit/stash."""
        if spec.workspace_kind not in ("dir", "worktree") or not self.hub.config.get("workspace.checkpoint") or ar.lock_key is None:
            return
        if (run.get("run_opts") or {}).get("filehub_lane"):
            return  # cổng cfharness: diff dựng từ nhật ký thao tác đã đẩy (filehub/lane/workdir.ops), không chụp/walk cây
        from .workspace import take_checkpoint

        target: str | Path = spec.cwd
        if spec.workspace_kind == "worktree":
            # B2: kind `worktree` (claude --worktree): checkpoint/diff trên THƯ MỤC WORKTREE (= khoá chính) khi đã tồn tại (resume/
            # retry); lượt đầu CLI mới tạo worktree lúc chạy → chưa có gì để chụp (không checkpoint repo chính)
            if not Path(ar.lock_key).is_dir():
                return
            target = ar.lock_key
        wc = self.hub.config.get("workspace")
        try:
            cp = await asyncio.to_thread(take_checkpoint, target, self.checkpoint_dir(ar.run_id), max_file_bytes=int(wc["max_file_bytes"]),
                                         max_files=int(wc["max_files"]), timeout_s=float(wc["diff_timeout_s"]), cancel=ar.cancel_fs)
        except asyncio.CancelledError:
            ar.cancel_fs.set()  # daemon dừng: thread không giết được — bảo nó tự thoát
            raise
        except Exception as e:  # checkpoint lỗi không chặn run, nhưng ghi lại (không revert được)
            run_logger(log, ar.run_id, ar.agent_id).warning("checkpoint run %s lỗi: %r", ar.run_id, e, exc_info=True)
            self.store.update_run(ar.run_id, {"checkpoint": {"kind": "error", "error": repr(e)[:300]}, "workspace_key": ar.lock_key})
            return
        ar.checkpoint = cp
        self.store.update_run(ar.run_id, {"checkpoint": {k: v for k, v in cp.items() if k not in ("dirty", "files", "overflow")} | {"dirty_count": len(cp.get("dirty") or cp.get("files") or {}) + len(cp.get("overflow") or {})}, "workspace_key": ar.lock_key})
        import json as _json

        d = self.checkpoint_dir(ar.run_id)
        d.mkdir(parents=True, exist_ok=True)
        (d / "checkpoint.json").write_text(_json.dumps(cp, ensure_ascii=False), encoding="utf-8")
        ev = make_event("workspace.checkpoint", ar.agent_id, {"kind": cp["kind"], "root": cp["root"], "head": cp.get("head"), "branch": cp.get("branch"), "dirty": len(cp.get("dirty") or {})}, run_id=ar.run_id)
        ev.task_id, ev.team_id = ar.task_id, ar.team_id
        self.hub.publish(ev)

    async def _diff(self, ar: ActiveRun) -> None:
        """Diff sau run — giữ khoá repo + slot nên PHẢI có hạn: quá `workspace.diff_timeout_s` hoặc bị huỷ → diff bị cắt; thread không
        phản hồi (đĩa mạng treo…) → bỏ nó sau `DIFF_CANCEL_GRACE_S`. Vẫn ghi heartbeat vì tiến trình agent đã thoát."""
        from .workspace import compute_diff, incomplete_diff

        assert ar.checkpoint is not None
        ar.diff_done = True
        wc = self.hub.config.get("workspace")
        limit = float(wc["diff_timeout_s"])
        if self.shutting_down:
            limit = min(limit, 10.0)  # shutdown chỉ chờ mỗi run 15 s
        ar.cancel_fs.clear()
        ar.diffing = True
        loop = asyncio.get_running_loop()
        end = loop.time() + limit + DIFF_CANCEL_GRACE_S
        try:
            paths = self._lease_scope(ar)
            fut = asyncio.ensure_future(asyncio.to_thread(compute_diff, ar.checkpoint, self.checkpoint_dir(ar.run_id), max_file_bytes=int(wc["max_file_bytes"]),
                                                          paths=paths, max_files=int(wc["diff_max_files"]), timeout_s=limit, cancel=ar.cancel_fs))
            fut.add_done_callback(lambda f: f.cancelled() or f.exception())  # thread bị bỏ: lỗi của nó không thành cảnh báo asyncio
            cancelled = False
            while not (await asyncio.wait({fut}, timeout=0.25))[0]:
                self._heartbeat(ar)
                if ar.cancel_fs.is_set() and not cancelled:
                    cancelled, end = True, min(end, loop.time() + DIFF_CANCEL_GRACE_S)
                if loop.time() >= end:
                    break
            if fut.done():
                diff = fut.result()
            else:
                ar.cancel_fs.set()
                run_logger(log, ar.run_id, ar.agent_id).warning("diff run %s không phản hồi — bỏ, kết thúc run", ar.run_id)
                diff = incomplete_diff(ar.checkpoint, "cancelled" if cancelled else "time")
        except asyncio.CancelledError:
            ar.cancel_fs.set()
            raise
        except Exception as e:
            run_logger(log, ar.run_id, ar.agent_id).warning("diff run %s lỗi: %r", ar.run_id, e, exc_info=True)
            self.store.update_run(ar.run_id, {"diff": {"kind": "error", "error": repr(e)[:300]}})
            return
        finally:
            ar.diffing = False
        if diff.get("incomplete"):
            run_logger(log, ar.run_id, ar.agent_id).warning("diff run %s bị cắt (%s) sau %d file", ar.run_id, diff.get("truncated_reason"), len(diff["files"]))
        self.store.update_run(ar.run_id, {"diff": diff})
        ev = make_event("workspace.diff", ar.agent_id, {"kind": diff["kind"], "stat": diff.get("stat"), "files": [f"{f['status']}:{f['path']}" for f in diff.get("files", [])[:50]], "revertible": diff.get("revertible"), "commits_made": diff.get("commits_made"), "truncated": bool(diff.get("truncated")), "truncated_reason": diff.get("truncated_reason")}, run_id=ar.run_id)
        ev.task_id, ev.team_id = ar.task_id, ar.team_id
        self.hub.publish(ev)

    def _lease_scope(self, ar: ActiveRun) -> list[str] | None:
        """B7 (luồng E): chế độ `guard.repo_lock: files` → diff của run chỉ gồm file session của run đã lease trong repo của checkpoint
        (nhiều session cùng ghi checkout). None = chế độ repo (mọi thay đổi là của run)."""
        from .guard.locks import norm_key

        if self.locks.mode() != "files" or self.locks.leases is None or ar.checkpoint is None or ar.checkpoint.get("kind") != "git":
            return None
        run = self.store.get_run(ar.run_id) or {}
        root = ar.checkpoint.get("root")
        key = next((k for k in self.locks.list_shared() if root and norm_key(k) == norm_key(str(root))), None) or ar.lock_key or root
        return self.locks.leases.paths_for(run.get("session_id"), str(key)) if key else []

    def _on_timeout(self, ar: ActiveRun) -> None:
        if not ar.diffing:  # agent đã tự thoát trong hạn, chỉ còn diff của hub → không phải `timed_out`
            ar.timed_out = True
        self._end_run(ar, "run-stop-timeout")

    def _end_run(self, ar: ActiveRun, name: str) -> None:
        """Dừng run đang sống. Còn tiến trình → `runtime.stop`. Tiến trình đã thoát, đang tính diff → huỷ diff; run giữ kết quả thật nếu
        agent đã có `result` (không đặt `stop_requested`: nó đổi `failed` thành `cancelled`), không có `result` → `cancelled`."""
        if ar.handle is None or ar.runtime is None:
            return
        if ar.diffing:
            if ar.result is None and not ar.crashed:
                ar.handle.stop_requested = True
            ar.cancel_fs.set()
            return
        spawn(ar.runtime.stop(ar.handle, grace_s=float(self.hub.config.get("runs.stop_grace_s"))), name=f"{name}:{ar.run_id}")

    def _on_event(self, ar: ActiveRun, ev: HubEvent) -> None:
        # Trạng thái agent do hub tính (nhiều run/agent), không lấy agent.status từ adapter.
        if ev.type == "agent.status":
            return
        self._heartbeat(ar)
        if ar.task_id and ev.task_id is None:
            ev.task_id = ar.task_id
            ev.team_id = ar.team_id
        if ev.type in ("run.completed", "run.failed"):
            if ar.result is not None and ar.handle is not None and ar.handle.internal.get("exit_grace_stopped"):
                return  # hub tự dừng CLI không chịu thoát sau `result`: `result` do ngắt sinh ra không đè kết quả thật
            ar.result = dict(ev.payload)
            ar.stream_gap = False
            # sự kiện kết thúc chính thức do hub phát trong _finalize (sau khi ghi DB)
            return
        if ev.type == "run.started":
            sid = ev.payload.get("session_id")
            data: dict[str, Any] = {"model": ev.payload.get("model") or None}
            if ev.payload.get("claude_code_version"):
                data["cli_version"] = ev.payload["claude_code_version"]
            self.store.update_run(ar.run_id, {k: v for k, v in data.items() if v})
            if sid and ar.handle and sid != ar.handle.spec.session_id and not ar.handle.spec.resume_session_id:
                self.hub.publish(
                    make_event("error", ar.agent_id, {"code": "session_mismatch", "message": f"session CLI {sid} ≠ session hub cấp"}, run_id=ar.run_id)
                )
        if ev.type == "raw.invalid":
            ar.stream_gap = True
        if ev.type == "isolation.violation":
            ar.violations.append(ev.payload)
        if ev.type == "tool.complete":
            # đo thời gian chờ 2026-12: tách "guard/chờ duyệt" khỏi thời gian tool (duration_s tính từ tool_use → tool_result, GỒM guard)
            guard = getattr(self.hub, "guard", None)
            timing = guard.pop_timing(ar.run_id, ev.payload.get("tool_id")) if guard is not None else None
            if timing:
                ev.payload = {**ev.payload, **timing}
        self.hub.publish(ev)

    async def _finalize(self, ar: ActiveRun) -> None:
        h = ar.handle
        assert h is not None
        res = ar.result
        if ar.pause_approval_id and not ar.timed_out:
            self._finalize_paused(ar)
            return
        if ar.timed_out:
            outcome = "timed_out"
        elif ar.crashed and res is None:
            outcome = "crashed"
        elif res is not None and h.stop_requested and res["outcome"] == "failed":
            outcome = "cancelled"  # SIGINT/interrupt → result error_during_execution/aborted_tools (spike A-03)
        elif res is not None:
            outcome = res["outcome"]
            raw = getattr(h.adapter, "result", None) or {}
            if outcome == "failed" and h.spec.provider == "cloud" and (raw.get("api_error_status") in (429, 529) or RATE_LIMIT_PATTERNS.search(f"{res.get('summary') or ''} {res.get('errors') or ''}")):
                outcome = "rate_limited"  # FR-RT-16: không tính lỗi, requeue có backoff
        elif h.stop_requested:
            outcome = "cancelled"
        else:
            outcome = "crashed"  # M3: tiến trình chết/bị giết, không có `result` (FR-TK-05/06)
        if outcome == "crashed" and ar.runtime is not None:
            # dọn tiến trình con mồ côi trong process group của run đã chết (vd Bash `sleep` của agent)
            try:
                await ar.runtime.stop(h, grace_s=0.5)
            except Exception:  # pragma: no cover
                log.debug("dọn tiến trình con mồ côi của run lỗi", exc_info=True)
        sig = (self.store.get_run(ar.run_id) or {}).get("task_signal") or {}
        if outcome == "completed" and sig.get("op") == "block":
            outcome = "blocked"  # agent gọi hub-self task_block (FR-TK-03)
        error = None
        est_cost = self._estimated_cost(h) if res is None else None  # cost-guardrails: không có result → ước lượng, không bỏ trống
        if res is None and outcome in ("failed", "crashed"):
            error = f"tiến trình kết thúc (exit={h.exit_code}) không có event result. stderr: {h.stderr_tail[-800:]}"
        elif res is not None and outcome != "completed":
            error = res.get("summary") or "; ".join(str(x) for x in res.get("errors") or []) or res.get("subtype")
        rt_name = ar.runtime.name if ar.runtime is not None else "claude"
        if rt_name in RUNTIME_ACCOUNT_KINDS:
            # đăng nhập ChatGPT/Grok là của RIÊNG runtime đó — không bao giờ dựng `auth_block` (chặn mọi run, kể cả Claude);
            # chỉ run này lỗi, kèm chỉ dẫn đăng nhập lại
            if outcome != "completed" and error and AUTH_PATTERNS.search(f"{error}\n{h.stderr_tail}"):
                error = f"{error} — đăng nhập lại {rt_name} ở Cài đặt → Tài khoản AI"
        elif h.spec.provider == "cloud":  # lỗi của endpoint model local không bao giờ khoá "chưa đăng nhập" của tài khoản Claude
            await self._detect_auth(ar, "\n".join(x for x in ((res or {}).get("summary") or "", error or "") if x), h.stderr_tail, outcome)
        data: dict[str, Any] = {
            "status": outcome,
            "outcome": outcome,
            "ended_at": now_iso(),
            "exit_code": h.exit_code,
            "error": error,
            "isolation_violations": ar.violations or None,
            "raw_log_path": str(h.raw_log_final) if h.raw_log_final else None,
        }
        if est_cost is not None:
            data.update({"cost_usd": est_cost, "cost_basis": "local" if h.spec.provider != "cloud" else COST_BASIS_ESTIMATED})
        if res is not None and outcome != "completed" and res.get("fail_code"):
            data["fail_code"] = res["fail_code"]  # provider_unavailable | model_not_found (adapter — plan-local-models §3.4)
        if res is not None:
            # total_cost_usd luỹ kế theo session (spike A-03) → chi phí run = chênh lệch so với mốc trước
            c = self._record_cost(h, res)
            res.update(c)
            data["session_cost_total_usd"] = c["session_cost_total_usd"]
            data.update(
                {
                    "cost_usd": res.get("cost_usd"),
                    "cost_basis": res.get("cost_basis"),
                    "usage": res.get("usage"),
                    "model_usage": res.get("model_usage"),
                    "duration_ms": res.get("duration_ms"),
                    "num_turns": res.get("num_turns"),
                    "summary": res.get("summary"),
                    "permission_denials": res.get("permission_denials"),
                    "terminal_reason": res.get("terminal_reason"),
                }
            )
            mu = res.get("model_usage") or {}
            if mu:
                data["model"] = next(iter(mu))
            # M3: output có cấu trúc (FR-RT-14) + thống kê subagent (FR-RT-13)
            raw = getattr(h.adapter, "result", None) or {}
            if raw.get("structured_output") is not None:
                data["result_json"] = raw["structured_output"]
                res["result_json"] = raw["structured_output"]
            if h.spec.json_schema:
                data["schema_valid"] = 1 if raw.get("structured_output") is not None else 0
            if res.get("subagent_stats"):
                data["subagent_stats"] = res["subagent_stats"]
        wt_iso = await self.isolator.finalize(ar.run_id, outcome)  # PR-B2: run trên worktree tách → auto-commit (thread) + nhánh vào kết quả
        if wt_iso is not None:
            from .busy_worktree import note as _wt_note

            data["summary"] = f"{data.get('summary') or ''}\n\n{_wt_note(wt_iso)}".strip()
            if res is not None:
                res["summary"] = data["summary"]
        self.store.update_run(ar.run_id, data)
        payload = {
            **(res or {}),
            "outcome": outcome,
            "error": error,
            "isolation_violations": ar.violations,
            "exit_code": h.exit_code,
        }
        if wt_iso is not None:
            payload["isolation"] = wt_iso
        if est_cost is not None:
            payload.update({"cost_usd": est_cost, "cost_basis": data.get("cost_basis")})
        etype = {"completed": "run.completed", "blocked": "run.completed", "cancelled": "run.cancelled"}.get(outcome, "run.failed")
        fin = make_event(etype, ar.agent_id, payload, run_id=ar.run_id, session_id=h.spec.session_id)
        fin.task_id, fin.team_id = ar.task_id, ar.team_id
        self.hub.publish(fin)
        self._set_agent_after(ar.agent_id, ar.run_id, outcome)
        if res is not None and h.spec.provider == "ollama":
            self._check_truncation(ar, h, res)
        if res is not None or est_cost is not None:
            self._budget_warn(ar.agent_id, ar.team_id)
        if outcome in ("failed", "crashed"):
            self._check_repeated_failure(ar.agent_id, ar.run_id, error)
        self._record_kind(ar, outcome, error)

    def _record_kind(self, ar: ActiveRun, outcome: str, error: str | None) -> None:
        """plan-reply-ux D2: đếm lỗi theo LOẠI run cho cầu dao `hub.kind_breaker` (chỉ việc nền trong `runs.kind_breaker.kinds`)."""
        from .kind_breaker import breaker_kind, record

        run = self.store.get_run(ar.run_id) or {}
        record(self.hub, breaker_kind(run.get("kind"), run.get("run_opts")), outcome, error, run_id=ar.run_id, agent_id=ar.agent_id)

    def _check_truncation(self, ar: ActiveRun, h: RunHandle, res: dict[str, Any]) -> None:
        """PR2: Ollama cắt im lặng prompt vượt ngữ cảnh đang nạp còn ~một nửa → so input token từng lượt với ngữ cảnh THỰC (/api/ps) ở
        nền (không chặn kết thúc run) → event `provider.context_truncated` (provider_health.check_truncation)."""
        health = getattr(self.hub, "providers", None)
        if health is None or not health.enabled():
            return
        inputs = [int(x) for x in (getattr(h.adapter, "call_inputs", None) or []) if isinstance(x, int)]
        if not inputs:
            u = res.get("usage") or {}
            n = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            inputs = [n] if n else []
        if inputs:
            spawn(health.check_truncation(ar.run_id, ar.agent_id, h.spec.model, inputs), name=f"provider-truncation:{ar.run_id}")

    def _record_cost(self, h: RunHandle, res: dict[str, Any]) -> dict[str, Any]:
        """Chi phí run = luỹ kế session mới − luỹ kế đã ghi. Luỹ kế session KHÔNG BAO GIỜ đi lùi: `total_cost_usd` thiếu (lượt
        lỗi sớm) hoặc nhỏ hơn luỹ kế đã ghi → run tính 0 và giữ nguyên luỹ kế (trước đây ghi đè bằng số nhỏ hơn làm lượt sau
        bị cộng lại phần đã tính)."""
        if getattr(h.spec, "provider", "cloud") != "cloud":
            # model local: total_cost_usd của CLI là giá GIẢ (model lạ tính như Opus, costBasis "unknown") → run 0, luỹ kế session không đổi
            res["cost_basis"] = "local"
            sess = self.store.get_session(h.spec.session_id)
            return {"cost_usd": 0.0, "session_cost_total_usd": float((sess or {}).get("cumulative_cost_usd") or 0.0)}
        raw = res.get("cost_usd")
        sess = self.store.get_session(h.spec.resume_session_id if h.spec.fork else h.spec.session_id)  # M4-A: fork luỹ kế từ session gốc
        prev = float(sess["cumulative_cost_usd"] or 0.0) if sess and h.spec.resume_session_id else 0.0
        total = float(raw) if raw is not None else prev
        if total < prev:
            log.warning("run %s: total_cost_usd %.6f nhỏ hơn luỹ kế session %.6f — giữ luỹ kế, run tính 0", getattr(h, "run_id", "?"), total, prev)
            total = prev
        run_cost = round(total - prev, 8)
        self.store.set_session_cost(h.spec.session_id, total)
        return {"cost_usd": run_cost, "session_cost_total_usd": total}

    @staticmethod
    def _estimated_cost(h: RunHandle) -> float:
        """Ước lượng chi phí run không có `result`. Model local = 0 (bảng giá ước lượng chỉ dành cho model Claude)."""
        if getattr(h.spec, "provider", "cloud") != "cloud":
            return 0.0
        return estimated_run_cost(h)

    def _finalize_paused(self, ar: ActiveRun) -> None:
        """Tiến trình dừng vì thao tác phá huỷ chờ người (FR-SG-04): run → waiting_human, nhả slot, giữ khoá thư mục."""
        h = ar.handle
        assert h is not None
        data: dict[str, Any] = {"status": "waiting_human", "outcome": None, "ended_at": now_iso(), "exit_code": h.exit_code, "waiting_approval_id": ar.pause_approval_id, "raw_log_path": str(h.raw_log_final) if h.raw_log_final else None}
        if ar.result is not None:
            data.update(self._record_cost(h, ar.result))
            data.update({"usage": ar.result.get("usage"), "model_usage": ar.result.get("model_usage"), "num_turns": ar.result.get("num_turns"), "duration_ms": ar.result.get("duration_ms"), "permission_denials": ar.result.get("permission_denials")})
        self.store.update_run(ar.run_id, data)
        for r in self.hub.approvals.pending_for_run(ar.run_id):
            if r["status"] == "open":
                self.hub.approvals.to_waiting_human(r["id"])
        self.hub.publish(
            make_event(
                "run.waiting_human",
                ar.agent_id,
                {"outcome": "waiting_human", "approval_id": ar.pause_approval_id, "cost_usd": data.get("cost_usd"), "slot_released": True, "repo_lock_held": ar.lock_key, "approve_cmd": f"cfharness approve {ar.pause_approval_id}"},
                run_id=ar.run_id,
                session_id=h.spec.session_id,
            )
        )
        self.hub.agents.set_status(ar.agent_id, "waiting", current_run_id=ar.run_id, reason=f"waiting_human {ar.pause_approval_id}")

    def _check_repeated_failure(self, agent_id: str, run_id: str, error: str | None) -> None:
        n = int(self.hub.config.get("notify.repeated_failure_threshold") or 0)
        if n <= 0:
            return
        last = self.store.list_runs(agent_id=agent_id, limit=n)
        if len(last) >= n and all(r.get("outcome") == "failed" for r in last):
            self.hub.publish(make_event("run.repeated_failure", agent_id, {"count": n, "error": (error or "")[:300]}, run_id=run_id))

    def _finalize_error(self, ar: ActiveRun, outcome: str, error: str, *, fail_code: str | None = None) -> None:
        run = self.store.get_run(ar.run_id)
        if run and (run["status"] in TERMINAL_STATUSES or run["status"] == "waiting_human"):
            return
        if outcome == "interrupted" and (ar.pause_approval_id or self.hub.approvals.pending_for_run(ar.run_id)):
            # daemon dừng khi đang giữ chờ người → run chờ người (không resume tự động, Q-09)
            aid = ar.pause_approval_id or self.hub.approvals.pending_for_run(ar.run_id)[0]["id"]
            for r in self.hub.approvals.pending_for_run(ar.run_id):
                self.hub.approvals.to_waiting_human(r["id"])
            self.store.update_run(ar.run_id, {"status": "waiting_human", "ended_at": now_iso(), "waiting_approval_id": aid, "error": error})
            self.hub.publish(make_event("run.waiting_human", ar.agent_id, {"outcome": "waiting_human", "approval_id": aid, "error": error}, run_id=ar.run_id))
            return
        data: dict[str, Any] = {"status": outcome, "outcome": outcome, "ended_at": now_iso(), "error": error}
        if fail_code:
            data["fail_code"] = fail_code  # PR2: provider_unavailable|model_not_found|context_too_small|model_unsupported (health lúc spawn)
        est = self._estimated_cost(ar.handle) if ar.handle is not None and ar.result is None else None
        if est is not None:  # cost-guardrails: tiến trình bị dừng giữa chừng vẫn đã tiêu tiền
            data.update({"cost_usd": est, "cost_basis": "local" if ar.handle.spec.provider != "cloud" else COST_BASIS_ESTIMATED})
        self.store.update_run(ar.run_id, data)
        etype = "run.interrupted" if outcome == "interrupted" else "run.failed"
        self.hub.publish(make_event(etype, ar.agent_id, {"outcome": outcome, "error": error, **({"fail_code": fail_code} if fail_code else {})},
                                    run_id=ar.run_id))
        self._set_agent_after(ar.agent_id, ar.run_id, outcome)
        self._record_kind(ar, outcome, error)

    async def _provider_spawn_gate(self, run: dict[str, Any], agent: dict[str, Any]) -> None:
        """Run ollama ngay trước spawn: probe nếu kết quả đã cũ, rồi `problem` → HubError có `data.fail_code` (run failed nhanh, không chờ
        CLI thử lại ~3 phút). Probe tắt / chưa biết → cho qua (adapter vẫn ra fail_code từ stream)."""
        health = getattr(self.hub, "providers", None)
        if health is None or not health.enabled():
            return
        from . import providers as _prov

        try:
            tag = _prov.ollama_model(run.get("model") or agent.get("model"), self.hub.config)
        except HubError:
            return  # spec_for báo lỗi model ngay sau đây
        await health.ensure_fresh(tag)
        p = health.problem(tag)
        if p:
            raise HubError(p[1], data={"fail_code": p[0], "provider": "ollama", "model": tag})

    def _ended_before_start(self, run_id: str) -> bool:
        """Run đã kết thúc (vd `stop` khi còn `queued`) trong lúc `_run` đang await phần khởi động."""
        run = self.store.get_run(run_id)
        return bool(run) and run["status"] in TERMINAL_STATUSES

    def _finish_without_start(self, run_id: str, agent_id: str, outcome: str, reason: str) -> None:
        self.store.update_run(run_id, {"status": outcome, "outcome": outcome, "ended_at": now_iso(), "error": reason})
        self.hub.publish(make_event("run.cancelled", agent_id, {"outcome": outcome, "error": reason}, run_id=run_id))
        w = self.waiters.pop(run_id, None)
        if w:
            w.set()

    def _set_agent_after(self, agent_id: str, run_id: str, outcome: str) -> None:
        others = [a.run_id for a in self.active.values() if a.agent_id == agent_id and a.run_id != run_id and a.handle is not None]
        status = "working" if others else ("error" if outcome in ("failed", "crashed") else "idle")
        self.hub.agents.set_status(agent_id, status, current_run_id=others[0] if others else None, reason=f"run {outcome}")

    def _connector_account(self) -> tuple[str | None, Path | None]:
        """(tài khoản đang dùng, thư mục cấu hình claude riêng của nó | None). Mỗi tài khoản token có phiên claude.ai RIÊNG
        (`HUB_HOME/claude-config/<id>/`, accounts/claude_config.py); `machine`/chưa cấu hình = cấu hình mặc định (None);
        `custom` = token tự đặt, không có phiên riêng."""
        acc = getattr(self.hub, "accounts", None)
        if acc is None:
            return None, None
        try:
            aid = acc.active_id()
        except Exception:  # best-effort: không đọc được tài khoản → như chưa cấu hình (cấu hình mặc định)
            log.debug("không đọc được tài khoản Claude đang dùng", exc_info=True)
            return None, None
        return aid, (acc.config_dir(aid) if aid else None)

    async def _account_login(self, runtime: AgentRuntime, acct: tuple[str | None, Path | None]) -> bool | None:
        """Phiên claude.ai của TÀI KHOẢN ĐANG DÙNG (`acct` = `_connector_account()`, đọc một lần mỗi lượt khởi động) có không?
        Không bao giờ lấy phiên của tài khoản khác (chi phí/hạn mức sẽ tính sang tài khoản đó)."""
        from .accounts.service import CUSTOM

        aid, cdir = acct
        if aid == CUSTOM or not aid or cdir is None:
            return False  # chưa có tài khoản / token tự đặt: không bao giờ phiên `/login` mặc định của máy
        from .accounts import claude_config

        if not claude_config.exists(self.hub.paths.home, aid or ""):
            return False  # chưa từng gắn connector cho tài khoản này
        return await runtime.login_available(config_dir=cdir)

    async def _auto_connectors(self, runtime: AgentRuntime, run: dict[str, Any], agent: dict[str, Any], ar: ActiveRun,
                               acct: tuple[str | None, Path | None] = (None, None)) -> bool:
        """`connectors.auto` (chỉ người): run LÀM VIỆC của agent chưa đặt connector riêng tự nạp mọi connector claude.ai mà phiên
        claude.ai CỦA TÀI KHOẢN ĐANG DÙNG đã Connect. Không có phiên → không bật (token setup-token không nạp connector, khỏi nạp
        cấu hình user). Điều phối viên: chỉ khi `manager.capabilities.connectors` chưa đặt (null); không áp cho run kỹ thuật
        (review/eval/curator/graph_extract)."""
        if not self.hub.config.get("connectors.auto") or not self.hub.config.get("guard.enabled"):
            return False
        if os.environ.get("CFHARNESS_CONNECTORS_AUTO", "").lower() in ("off", "0", "false"):  # bộ test chung (tests/conftest.py)
            return False
        from .learning.review import NON_WORK_KINDS

        if ar.kind in NON_WORK_KINDS or str(run.get("kind") or "") in NON_WORK_KINDS:
            return False
        if (run.get("run_opts") or {}).get("hub_self") == "manager":
            # điều phối viên: `manager.capabilities.connectors` CHƯA đặt (null, mặc định) = tự động như agent; danh sách/[] người đặt thắng
            mgr = getattr(self.hub, "manager", None)
            if mgr is None or not mgr.perms.capabilities().get("connectors_auto"):
                return False
        elif (agent.get("tool_policy") or {}).get("connectors") is not None:
            return False  # danh sách người đặt thắng; `[]` = tắt hẳn (không tự bật)
        if str(self.hub.config.get("runtime.claude.connectors_auth") or "auto") == "token":
            return False
        try:
            return bool(await self._account_login(runtime, acct))
        except Exception:  # best-effort: không kiểm được → không bật connector tự động
            log.debug("không kiểm được phiên claude.ai cho connectors.auto", exc_info=True)
            return False

    def _fallback(self, agent_id: str, run_id: str, reason: str, account: str | None = None) -> tuple[str, None]:
        payload: dict[str, Any] = {"reason": reason}
        if account:
            payload["account"] = account
        self.hub.publish(make_event("connector.auth_fallback", agent_id, payload, run_id=run_id))
        return "token", None

    def _shared_config_dir(self, aid: str) -> tuple[Path | None, str | None]:
        """Dựng lại thư mục cấu hình của tài khoản → (thư mục, None) hoặc (None, lý do fallback). `projects` phải là symlink sang
        claude home mặc định — không thì session tách đôi và `--resume` chéo tài khoản hỏng (vd Windows không tạo được symlink)."""
        from .accounts import claude_config

        try:
            d = self.hub.accounts.ensure_config_dir(aid)  # type: ignore[attr-defined]
        except (HubError, OSError) as e:
            log.warning("không dựng được thư mục cấu hình claude của %s: %s", aid, type(e).__name__)
            return None, "config_dir_error"
        if not claude_config.shared(d):
            return None, "config_dir_unshared"
        return d, None

    async def _connector_auth(self, runtime: AgentRuntime, agent_id: str, run_id: str,
                              acct: tuple[str | None, Path | None] = (None, None)) -> tuple[str, Path | None]:
        """Run có connector claude.ai: token `setup-token` (secret CLAUDE_CODE_OAUTH_TOKEN) KHÔNG nạp connector nào (đã kiểm 2.1.325)
        → dùng phiên claude.ai của TÀI KHOẢN ĐANG DÙNG (`acct`, đọc một lần mỗi lượt khởi động): tài khoản token → thư mục cấu hình
        riêng (CLAUDE_CONFIG_DIR); chưa có tài khoản / custom → không có phiên (token + `connector.auth_fallback`) — không bao giờ
        phiên `/login` mặc định của máy (bỏ 2026-12-20).
        `runtime.claude.connectors_auth`: auto (mặc định — login khi có, không thì token + event `connector.auth_fallback{reason}`),
        login (luôn, trừ khi tài khoản không có/không dựng được thư mục riêng), token (không bao giờ). Trả (auth_mode, thư mục | None).
        docs/dev-notes/manager-connectors.md"""
        from .accounts.service import CUSTOM

        mode = str(self.hub.config.get("runtime.claude.connectors_auth") or "auto")
        if mode == "token":
            return "token", None
        aid, cdir = acct
        if aid == CUSTOM:  # token tự đặt: không mượn phiên của máy/tài khoản khác
            return self._fallback(agent_id, run_id, "account_no_claudeai", aid)
        if not aid or cdir is None:  # chưa có tài khoản: không bao giờ phiên `/login` mặc định của máy
            return self._fallback(agent_id, run_id, "no_account")
        if mode != "login":
            try:
                ok = await self._account_login(runtime, acct)
            except Exception:  # best-effort: không kiểm được → giữ token (hành vi cũ)
                log.debug("không kiểm được phiên claude.ai cho connector", exc_info=True)
                ok = None
            if not ok:  # tài khoản token: thiếu phiên CỦA NÓ (không mượn phiên tài khoản khác)
                return self._fallback(agent_id, run_id, "unknown" if ok is None else "account_no_claudeai", aid)
        d, why = self._shared_config_dir(aid)
        if d is None:
            return self._fallback(agent_id, run_id, why or "config_dir_error", aid)
        return "login", d

    async def _auth_ok(self, runtime: AgentRuntime | None) -> bool | None:
        try:
            return await (runtime or self.runtime()).auth_status()
        except Exception:  # pragma: no cover - kiểm lại lỗi = không xác định → chặn như cũ
            log.exception("không kiểm lại được trạng thái đăng nhập")
            return None

    async def _detect_auth(self, ar: ActiveRun, text: str, stderr: str, outcome: str) -> None:
        if outcome == "completed":
            return
        await self.note_auth_failure(f"{text}\n{stderr}", run_id=ar.run_id, runtime=ar.runtime)

    async def note_auth_failure(self, blob: str, *, run_id: str | None, runtime: AgentRuntime | None = None) -> bool:
        """Lỗi của một run / lượt một-lần cloud (`provider_routing.routed_oneshot`) khớp `AUTH_PATTERNS` → kiểm lại `claude auth status`
        rồi dựng `auth_block` (chặn mọi run cloud + việc nền). → True nếu đã chặn (hoặc đang chặn sẵn)."""
        if not AUTH_PATTERNS.search(blob or ""):
            return False
        if self.auth_block:
            return True
        info = {"message": blob.strip()[-500:], "run_id": run_id, "at": now_iso()}
        # Một lỗi "Not logged in" có thể chỉ thoáng qua (token OAuth đang làm mới). Kiểm lại trước khi chặn MỌI run:
        # còn đăng nhập → chỉ run này lỗi (dispatcher retry như lỗi thường), không dựng cờ.
        if await self._auth_ok(runtime) is True:
            log.warning("run %s báo lỗi đăng nhập nhưng `claude auth status` vẫn đăng nhập — không chặn", run_id)
            self.hub.publish(make_event("auth.transient", None, info, run_id=run_id))
            return False
        self.store.state_set("auth_block", info)
        self.hub.publish(make_event("auth.blocked", None, info))
        self.start_auth_watch()
        return True

    def clear_auth_block(self, *, by: str = "human") -> None:
        had = self.store.state_get("auth_block")  # chỉ cờ lưu — "chưa có tài khoản" tự hết khi có tài khoản
        self.store.state_set("auth_block", None)
        if had:
            self.hub.publish(make_event("auth.cleared", None, {"by": by, "run_id": had.get("run_id"), "blocked_at": had.get("at")}))

    def start_auth_watch(self) -> None:
        """Vòng nền khi đang chặn: định kỳ (`runtime.claude.auth_recheck_s`, mặc định 300 s; 0 = tắt) kiểm lại
        `claude auth status`, thấy đã đăng nhập thì tự gỡ cờ và xếp lại hàng đợi — không cần người chạy `doctor`."""
        if self._auth_watch is not None and not self._auth_watch.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._auth_watch = loop.create_task(self._auth_watch_loop(), name="runs-auth-watch")

    async def _auth_watch_loop(self) -> None:
        while self.auth_block and not self.shutting_down:
            interval = float(self.hub.config.get("runtime.claude.auth_recheck_s") or 0)
            if interval <= 0:
                return
            await asyncio.sleep(interval)
            if not self.auth_block or self.shutting_down:
                return
            if await self._auth_ok(None) is True:
                log.info("claude đã đăng nhập lại — tự gỡ cờ chặn")
                self.clear_auth_block(by="auto_recheck")
                self.tick()
                return

    # ------------------------------------------------------------------ control
    async def stop(self, run_id: str) -> dict[str, Any]:
        run = self.store.find_run(run_id)
        if run is None:
            raise NotFound(f"không tìm thấy run '{run_id}'")
        rid = run["id"]
        if run["status"] == "waiting_human":
            # người huỷ run đang chờ duyệt: huỷ approval, nhả khoá, run → cancelled
            self.hub.approvals.cancel_for_run(rid, "run bị huỷ")
            self.store.update_run(rid, {"status": "cancelled", "outcome": "cancelled", "error": "người dùng huỷ khi đang chờ duyệt"})
            self.locks.release_session(run.get("session_id"))
            self.hub.publish(make_event("run.cancelled", run["agent_id"], {"outcome": "cancelled", "error": "huỷ khi waiting_human"}, run_id=rid))
            self._set_agent_after(run["agent_id"], rid, "cancelled")
            return self.store.get_run(rid)  # type: ignore[return-value]
        if run["status"] == "queued":
            try:
                self.queue.remove(rid)
            except ValueError:
                pass
            self._finish_without_start(rid, run["agent_id"], "cancelled", "người dùng huỷ khi đang chờ")
            starting = self.active.get(rid)
            if starting is not None:
                starting.cancel_fs.set()  # đang chụp checkpoint → thôi, nhả khoá/slot ngay
            return self.store.get_run(rid)  # type: ignore[return-value]
        ar = self.active.get(rid)
        if (ar is None or ar.handle is None or ar.runtime is None) and self.hub.auto_resume.cancel(rid):
            return self.store.get_run(rid)  # type: ignore[return-value]  # run đã dừng đang chờ tự resume → người huỷ lượt đã hẹn
        if ar is None or ar.handle is None or ar.runtime is None:
            raise HubError(f"run '{rid}' không đang chạy (status={run['status']})")
        self._end_run(ar, "run-stop")
        return run

    async def set_estop(self, on: bool, *, reason: str | None = None, stop_running: bool = False) -> dict[str, Any]:
        state = {"on": bool(on), "reason": reason, "stop_running": bool(stop_running and on), "at": now_iso()}
        self.store.state_set("estop", state)
        self.hub.publish(make_event("hub.estop", None, state))
        if on and stop_running:
            for ar in list(self.active.values()):
                self._end_run(ar, "run-stop-estop")
        if not on:
            self.tick()
        return state

    async def wait(self, run_id: str, timeout: float | None = None) -> dict[str, Any]:
        w = self.waiters.get(run_id)
        if w is not None:
            await asyncio.wait_for(w.wait(), timeout)
        return self.store.get_run(run_id)  # type: ignore[return-value]

    async def shutdown(self) -> None:
        """Daemon dừng: dừng mọi run đang chạy → `interrupted` và ghi danh sách để lần khởi động sau tự resume
        (Q-09); run đang giữ chờ người → `waiting_human`; run còn trong hàng đợi giữ `queued` (khởi động lại sẽ xếp lại)."""
        self.shutting_down = True
        if self._auth_watch is not None:
            self._auth_watch.cancel()
        interrupted = [ar.run_id for ar in self.active.values() if ar.handle is not None]
        for ar in list(self.active.values()):
            if ar.diffing:
                self._end_run(ar, "run-stop-shutdown")  # agent đã xong: huỷ diff rồi để run kết thúc với kết quả thật, không `interrupted`
            elif ar.task is not None:
                ar.task.cancel()
        for ar in list(self.active.values()):
            if ar.task is not None:
                try:
                    await asyncio.wait_for(ar.task, 15)
                except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    log.debug("chờ task run kết thúc khi dừng hub lỗi/hết giờ", exc_info=True)
        pending = [rid for rid in interrupted if (self.store.get_run(rid) or {}).get("status") == "interrupted"]
        self.store.state_set("pending_resume", sorted(set(list(self.store.state_get("pending_resume", []) or []) + pending)))
        self.queue.clear()

    def reconcile_on_start(self) -> int:
        """FR-RT-19 — xem `recovery.reconcile`."""
        from .recovery import reconcile

        return reconcile(self.hub)["interrupted"]

    # ------------------------------------------------------------------ M1-B: waiting_human / resume / continue
    def static_deny_for(self, run_id: str) -> list[str]:
        ar = self.active.get(run_id)
        return list(ar.static_deny) if ar else []

    def pause_for_human(self, run_id: str, approval_id: str, *, restart: bool = False) -> None:
        """Dừng tiến trình gọn để chờ người (hoặc để khởi động lại với vé khi luật deny tĩnh chặn thao tác đã duyệt)."""
        ar = self.active.get(run_id)
        if ar is None or ar.handle is None or ar.runtime is None:
            return
        if ar.pause_approval_id is None:
            ar.pause_approval_id = approval_id
        grace = float(self.hub.config.get("runs.stop_grace_s"))
        delay = float(self.hub.config.get("approval.pause_delay_s"))
        loop = asyncio.get_event_loop()
        loop.call_later(delay, lambda: spawn(ar.runtime.stop(ar.handle, grace_s=grace), name=f"run-pause:{run_id}"))  # type: ignore[union-attr]

    def pause_clock(self, run_id: str) -> None:
        """Dừng đồng hồ max_runtime_s khi đang giữ chờ người (thời gian chờ người không tính, như approval_human_wait)."""
        ar = self.active.get(run_id)
        if ar is None:
            return
        ar.holds += 1
        if ar.holds == 1 and ar.timer is not None:
            ar.timer.cancel()
            ar.timer = None
            ar.clock_paused_at = asyncio.get_event_loop().time()

    def resume_clock(self, run_id: str) -> None:
        ar = self.active.get(run_id)
        if ar is None:
            return
        ar.holds = max(0, ar.holds - 1)
        if ar.holds == 0 and ar.clock_paused_at is not None:
            loop = asyncio.get_event_loop()
            waited = loop.time() - ar.clock_paused_at
            ar.clock_paused_at = None
            run = self.store.get_run(run_id) or {}
            self.store.update_run(run_id, {"human_wait_s": round(float(run.get("human_wait_s") or 0) + waited, 3)})
            if ar.deadline is not None:
                ar.deadline += waited
                ar.timer = loop.call_later(max(0.0, ar.deadline - loop.time()), self._on_timeout, ar)

    def on_approval_resolved(self, run_id: str) -> dict[str, Any] | None:
        """Gọi khi một approval của run được quyết. Nếu run đang `waiting_human` và KHÔNG còn approval chờ → resume
        session với lời nhắn quyết định (allow → vé một lần; deny → agent làm tiếp cách khác)."""
        run = self.store.get_run(run_id)
        if run is None or run["status"] != "waiting_human" or run.get("continued_in_run_id"):
            return None
        aps = self.hub.approvals.all_for_run(run_id)
        if any(a["status"] in ("open", "waiting_human") for a in aps):
            return None
        decided = [a for a in aps if a["status"] in ("allowed", "denied")]
        if not decided:
            # tất cả bị huỷ → kết thúc run
            self.store.update_run(run_id, {"status": "cancelled", "outcome": "cancelled", "error": "approval bị huỷ"})
            self.locks.release_session(run.get("session_id"))
            self.hub.publish(make_event("run.cancelled", run["agent_id"], {"outcome": "cancelled"}, run_id=run_id))
            self._set_agent_after(run["agent_id"], run_id, "cancelled")
            return None
        lines = []
        for a in decided:
            what = f"{a['tool_name']}: `{a['preview']}`"
            if a["status"] == "allowed":
                lines.append(f"- APPROVED (request {a['id']}): {what}. It is approved to run exactly ONCE. Run exactly that same action now.")
            else:
                note = f" Note from the human: {a['note']}." if a.get("note") else ""
                lines.append(f"- DENIED (request {a['id']}): {what}.{note} Do not attempt it again or work around it.")
        prompt = (
            "[cfharness] Your session was paused while waiting for a human decision on a destructive action. The human decided:\n"
            + "\n".join(lines)
            + "\nThen continue the original task from where you stopped and finish with a short summary."
        )
        lost = self._lost_locks(run)
        if lost:
            # B3: khoá đã bị gỡ trong lúc chờ (quá guard.lock_waiting_ttl_s / gỡ tay) — session khác có thể đã sửa repo: file của
            # run bị sửa tiếp → không resume (như recovery); còn lại resume bình thường, run mới xin lại khoá trong tick
            from .workspace import resume_conflicts

            changed = resume_conflicts(run)
            if changed:
                err = (f"không resume sau khi duyệt: khoá {', '.join(lost)} đã bị gỡ trong lúc chờ và {len(changed)} file của run đã bị "
                       f"sửa tiếp ({', '.join(changed[:5])})")
                self.store.update_run(run_id, {"status": "failed", "outcome": "failed", "error": err, "ended_at": run.get("ended_at") or now_iso()})
                self.locks.release_session(run.get("session_id"))
                self.hub.publish(make_event("error", run["agent_id"], {"code": "workspace_changed", "message": err, "files": changed[:20]}, run_id=run_id))
                self.hub.publish(make_event("run.failed", run["agent_id"], {"outcome": "failed", "error": err}, run_id=run_id, session_id=run.get("session_id")))
                self._set_agent_after(run["agent_id"], run_id, "failed")
                return None
        ticket = next((a["id"] for a in decided if a["status"] == "allowed"), None)
        # Người vừa quyết → lượt chạy tiếp không bị trần NGÀY chặn (không thì quyết định của người thành vô ích). Chỉ khi
        # MỌI quyết định là của người: điều phối viên (`manager:*`) / hub tự quyết không được miễn.
        exempt = all(human_decided(a) for a in decided)
        try:
            new = self.submit(
                run["agent_id"], prompt, cwd=run.get("cwd"), budget_usd=run.get("max_budget_usd"), model=run.get("model"),
                kind=run.get("kind") or "adhoc", resume_session_id=run["session_id"], parent_run_id=run_id,
                resume_reason="approval", resume_ticket_id=ticket, check_paused=False, budget_exempt=exempt,
            )
        except HubError as e:  # gồm Blocked (ESTOP, ngân sách…)
            if isinstance(e, Blocked) and budget_block(e):
                # plan-reply-ux D7: CHỈ vì ngân sách ngày (quyết định không miễn trần — điều phối viên/hub) → XẾP HÀNG chờ ngân sách
                # (giữ `waiting_human` + khoá session), `retry_budget_waits` thử lại khi run khác nhả phần giữ chỗ / sang ngày mới.
                self._defer_budget(run, e)
                return None
            self._drop_budget_wait(run_id)
            # approval đã quyết hết mà không resume được → kết thúc run (failed), không để kẹt waiting_human mãi;
            # người chạy tiếp bằng `cfharness run continue` khi hết lý do chặn.
            err = f"không resume được sau khi duyệt: {e.message}"
            self.store.update_run(run_id, {"status": "failed", "outcome": "failed", "error": err, "ended_at": run.get("ended_at") or now_iso()})
            self.locks.release_session(run.get("session_id"))
            self.hub.publish(make_event("error", run["agent_id"], {"code": "resume_failed", "message": e.message}, run_id=run_id))
            self.hub.publish(make_event("run.failed", run["agent_id"], {"outcome": "failed", "error": err}, run_id=run_id, session_id=run.get("session_id")))
            self._set_agent_after(run["agent_id"], run_id, "failed")
            return None
        self._drop_budget_wait(run_id)
        self.store.update_run(run_id, {"status": "resumed", "outcome": "resumed", "continued_in_run_id": new["id"], "error": None})
        if exempt and self._day_exhausted(run["agent_id"], new.get("team_id")):
            from . import audit as _audit

            _audit.record("budget.exempt_approved", run["agent_id"], new["id"],
                         {"from_run_id": run_id, "approvals": [a["id"] for a in decided], "by": [a.get("resolved_by") for a in decided],
                          "max_budget_usd": new.get("max_budget_usd"), "actor": "hub"})
        for a in decided:
            self.hub.approvals._update(a["id"], {"resume_run_id": new["id"]})
        self.hub.publish(make_event("run.resumed", run["agent_id"], {"from_run_id": run_id, "run_id": new["id"], "reason": "approval", "ticket": ticket}, run_id=run_id, session_id=run["session_id"]))
        return new

    # ------------------------------------------------------------------ lượt chạy tiếp sau duyệt chờ ngân sách (plan-reply-ux D7)
    BUDGET_WAIT_KEY = "runs.approval_budget_wait"

    def budget_waits(self) -> dict[str, dict[str, Any]]:
        return dict(self.store.state_get(self.BUDGET_WAIT_KEY, {}) or {})

    def _defer_budget(self, run: dict[str, Any], e: Blocked) -> None:
        waits = self.budget_waits()
        data = e.data if isinstance(e.data, dict) else {}
        first = run["id"] not in waits
        waits[run["id"]] = {"since": (waits.get(run["id"]) or {}).get("since") or now_iso(), "scope": data.get("scope"),
                            "owner": data.get("owner"), "reason": data.get("reason") or "budget_exceeded"}
        self.store.state_set(self.BUDGET_WAIT_KEY, waits)
        if first:
            self.store.update_run(run["id"], {"error": f"đã quyết duyệt — chờ ngân sách để chạy tiếp: {e.message}"})
            self.hub.publish(make_event("run.resume_deferred", run["agent_id"],
                                        {"reason": "budget", "scope": data.get("scope"), "owner": data.get("owner")},
                                        run_id=run["id"], session_id=run.get("session_id")))

    def _drop_budget_wait(self, run_id: str) -> None:
        waits = self.budget_waits()
        if waits.pop(run_id, None) is not None:
            self.store.state_set(self.BUDGET_WAIT_KEY, waits)

    def retry_budget_waits(self) -> list[str]:
        """Thử lại các lượt chạy tiếp sau duyệt đang chờ ngân sách (gọi định kỳ từ dispatcher). Run không còn `waiting_human`
        (người đã dừng/`run continue`) → bỏ khỏi hàng. Trả id run mới đã khởi tạo."""
        started: list[str] = []
        # ESTOP / đóng băng / đang xuất gói: KHÔNG thử lại (lỗi Blocked không phải ngân sách sẽ giết lượt đang xếp hàng) — giữ hàng
        if self.shutting_down or self.quiesced or self.estop.get("on") or self.frozen:
            return started
        for rid in list(self.budget_waits()):
            run = self.store.get_run(rid)
            if run is None or run["status"] != "waiting_human" or run.get("continued_in_run_id"):
                self._drop_budget_wait(rid)
                continue
            new = self.on_approval_resolved(rid)
            if new is not None:
                started.append(new["id"])
        appr = getattr(self.hub, "approvals", None)
        if appr is not None:  # F5: phê duyệt muộn (deny_and_continue) do điều phối viên quyết cũng chờ ngân sách
            started += appr.retry_late_budget_waits()
        return started

    def unlock(self, *, path: str | None = None, key: str | None = None, force: bool = False) -> dict[str, Any]:
        """B3: NGƯỜI gỡ khoá repo (RPC `workspace.unlock`, HUMAN_ONLY). `key` = khoá như `workspace.locks` liệt kê; `path` = thư
        mục (tính khoá như run `dir`, hoặc khớp trực tiếp một khoá đang giữ). Session giữ khoá còn run ĐANG CHẠY (`queued|running`)
        → từ chối trừ khi `force` (run đó vẫn chạy và có thể ghi tiếp — người tự chịu). Run `waiting_human` giữ khoá: gỡ được, lúc
        resume run xin lại khoá + kiểm file bị sửa (`resume_conflicts`)."""
        from .auth import require_human
        from .guard.locks import norm_key

        require_human("gỡ khoá workspace")
        if not key and not path:
            raise HubError("cần path hoặc key", code=-32602)
        held = dict(self.locks.list())
        for k, hs in self.locks.list_shared().items():  # luồng E: khoá chia sẻ — gỡ = gỡ mọi người giữ (+ lease của họ)
            if k not in held and hs:
                sid0, h0 = next(iter(hs.items()))
                held[k] = {**h0, "session_id": sid0, "sessions": list(hs)}
        cand: list[str] = []
        if key:
            cand.append(str(key))
        if path:
            cand.append(str(path))
            try:
                k = self.locks.key_for(str(path), "dir")
            except Exception:  # best-effort: không tính được khoá (filehub lỗi…) → chỉ khớp đúng đường dẫn đã cho
                k = None
            if k:
                cand.append(k)
        idx = {norm_key(k): k for k in held}
        hit = next((idx[norm_key(c)] for c in cand if norm_key(c) in idx), None)
        if hit is None:
            raise NotFound(f"không có khoá nào cho {key or path} (xem `cfharness workspace locks`)")
        h = held[hit]
        sids = [x for x in (h.get("sessions") or [h.get("session_id")]) if x]
        busy = self.store.conn.execute(
            f"SELECT id, status FROM runs WHERE session_id IN ({','.join('?' * len(sids))}) AND status IN ('queued','running') "
            "ORDER BY queued_at DESC LIMIT 1", tuple(sids)
        ).fetchone() if sids else None
        if busy is not None and not force:
            raise Conflict(f"khoá {hit} đang được run {busy[0]} ({busy[1]}) giữ — dừng run trước (`cfharness stop {busy[0]}`) "
                           "hoặc thêm --force (run vẫn chạy và có thể ghi tiếp)", data={"key": hit, "run_id": busy[0], "status": busy[1]})
        old = self.locks.force_release(hit, reason="manual_force" if busy is not None else "manual")
        self.tick()
        try:
            self.hub.dispatcher.kick()
        except Exception:  # pragma: no cover - hub không có dispatcher (test tối thiểu)
            pass
        return {"key": hit, "released": old, "forced": busy is not None, "running_run_id": busy[0] if busy is not None else None}

    def _lost_locks(self, run: dict[str, Any]) -> list[str]:
        """Khoá của run `waiting_human` mà session của nó không còn giữ (đã bị gỡ do TTL/gỡ tay)."""
        ag = self.store.get_agent(run["agent_id"])
        if ag is None:
            return []
        held = self.locks.list()
        sid = run.get("session_id")
        from .guard.locks import norm_key

        mine = {norm_key(k) for k, h in held.items() if h.get("session_id") == sid}
        mine |= {norm_key(k) for k, hs in self.locks.list_shared().items() if sid in hs}  # luồng E: khoá chia sẻ
        return [k for k in self.lock_keys(run, ag)[1] if norm_key(k) not in mine]

    def _day_exhausted(self, agent_id: str, team_id: str | None) -> bool:
        """Có scope ngày (ngoài `admin`) đã hết hoặc đang bị giữ chỗ hết → lượt vừa tạo thực sự dùng miễn trừ (để ghi audit)."""
        for scope, owner, used, day in self.budget_scopes(agent_id, team_id):
            if day and scope != "admin" and round(float(day) - used - self.reserved_budget(scope, owner), 6) <= 0:
                return True
        return False

    def continue_run(self, ref: str, prompt: str, *, reason: str = "continue", budget_usd: float | None = None) -> dict[str, Any]:
        """FR-TK-14: run mới cùng agent, `--resume <session>` (không fork), cùng cwd. `ref` = id run (tiền tố) hoặc session."""
        run = self.store.find_run(ref)
        if run is None:
            r = self.store.conn.execute("SELECT id FROM runs WHERE session_id=? ORDER BY queued_at DESC LIMIT 1", (ref,)).fetchone()
            run = self.store.get_run(r[0]) if r else None
        if run is None:
            raise NotFound(f"không tìm thấy run/session '{ref}'")
        if not run.get("session_id"):
            raise HubError(f"run {run['id']} không có session")
        busy = self.store.conn.execute(
            "SELECT id, status FROM runs WHERE session_id=? AND status IN ('queued','running','waiting_human') LIMIT 1", (run["session_id"],)
        ).fetchone()
        if busy:
            raise HubError(f"session đang bận: run {busy[0]} ({busy[1]}) — chờ xong hoặc duyệt/huỷ trước")
        return self.submit(
            run["agent_id"], prompt, cwd=run.get("cwd"), budget_usd=budget_usd, model=run.get("model"), kind=run.get("kind") or "adhoc",
            resume_session_id=run["session_id"], parent_run_id=run["id"], resume_reason=reason,
        )


def export_quiesced(hub: Any) -> bool:
    """Hub đang xuất gói (`hub_transfer.export_in_daemon` đặt `RunManager.quiesced`) HOẶC đã đóng băng vì chuyển nhà (`hub_freeze`,
    `hub_state.migrated_to`): các vòng nền GHI tri thức/DB bỏ lượt (kiểm ở đầu mỗi tick). Lượt ĐANG chạy dở (đang `await`) không bị cắt —
    xem giới hạn ở docstring hub_transfer. Sao lưu KHÔNG dùng hàm này khi đóng băng (vẫn chạy — `exporting`)."""
    if exporting(hub):
        return True
    from .hub_freeze import frozen

    return frozen(hub) is not None


def exporting(hub: Any) -> bool:
    """CHỈ đang xuất gói (làm lặng trong RAM) — không tính đóng băng."""
    return bool(getattr(getattr(hub, "runs", None), "quiesced", None))


def budget_block(e: Blocked) -> bool:
    """`Blocked` do trần NGÀY (hết hoặc đang giữ chỗ) — không phải ESTOP/đăng nhập/quản trị máy cấm hẳn."""
    data = e.data if isinstance(e.data, dict) else {}
    return data.get("scope") in ("agent", "team", "hub", "manager", "admin") and "owner" in data


def human_decided(a: dict[str, Any]) -> bool:
    """Approval do NGƯỜI quyết (cùng cách phân loại `approval_stats.decider`): có `resolved_by`, không phải hub/điều phối viên."""
    by = str(a.get("resolved_by") or "")
    return a.get("status") in ("allowed", "denied") and bool(by) and by != "hub" and not by.startswith("manager:")


# M7 MGR-3: khoá run_opts của vai trò manager + lý do tiếp nối NỘI BỘ của hub được giữ vai trò
MANAGER_OPT_KEYS = ("manager_conversation", "manager_kind")
MANAGER_INTERNAL_RESUME = ("approval", "daemon_restart")


def _in_agent_workspaces(cwd: Path, home: Path) -> bool:
    try:
        return Path(cwd).resolve().is_relative_to((Path(home) / "workspaces").resolve())
    except OSError:  # pragma: no cover
        return False


def _lane_browse(hub: Any, run: dict[str, Any], opts: dict[str, Any]) -> bool:
    """Run làm việc (không review/eval/curator/trích xuất…) không có workspace lane, khi có thư mục chung chế độ lane → `fs_*` chỉ đọc."""
    from .learning.review import NON_WORK_KINDS

    if opts.get("learning_review") or opts.get("eval_overlay") or run.get("kind") in NON_WORK_KINDS:
        return False
    lane = getattr(getattr(hub, "filehub", None), "lane", None)
    try:
        return bool(lane is not None and lane.browse_enabled())
    except Exception:  # pragma: no cover — không bao giờ làm hỏng spawn vì phần đọc thêm này
        return False


async def _refresh_pdftoppm(hub: Any) -> None:
    """Làm tươi cache `pdf_support.pdftoppm_status` ngoài event loop trước `_prepare_spec` (system prompt + path_extra đọc cache;
    gọi trong event loop không bao giờ chạy tiến trình con tại chỗ)."""
    try:
        from .pdf_support import pdftoppm_status

        await asyncio.to_thread(pdftoppm_status, hub.config)
    except Exception:  # best-effort: không bao giờ làm hỏng spawn vì phần phụ này
        log.debug("dò pdftoppm lỗi", exc_info=True)


def _poppler_path_extra(hub: Any) -> list[str]:
    """`tools.poppler_path` còn hợp lệ (kiểm lại lúc spawn) → [thư mục] thêm vào cuối PATH của run; không/hỏng → []."""
    try:
        from .pdf_support import run_path_extra

        return run_path_extra(hub.config)
    except Exception:  # best-effort: không bao giờ làm hỏng spawn vì phần phụ này
        log.debug("không đọc được tools.poppler_path", exc_info=True)
        return []


def _main_checkout(cwd: Path) -> bool:
    from .workspace import is_main_checkout

    try:
        return is_main_checkout(cwd)
    except Exception:  # pragma: no cover - không xác định được → coi như checkout chính (an toàn: không bypass)
        return True


def _agent_read_only(agent: dict[str, Any]) -> bool:
    """Agent chỉ đọc: permission_mode=plan, hoặc `tools` không có tool ghi nào (FR-RT-12: không khoá)."""
    tp = agent.get("tool_policy") or {}
    if tp.get("permission_mode") == "plan":
        return True
    tools = tp.get("tools")
    if tools is not None:
        return not any(t.split("(")[0] in ("Bash", "Edit", "Write", "MultiEdit", "NotebookEdit") for t in tools)
    return False


def _write_json_0600(path: Path, data: Any) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def is_terminal_event(ev: HubEvent) -> bool:
    return ev.type in TERMINAL_RUN_EVENTS


def run_connectors(hub: Any, agent: dict[str, Any], is_manager_run: bool) -> tuple[str, ...]:
    """Slug connector claude.ai cho run: run điều phối viên → manager.capabilities.connectors; run thường → tool_policy.connectors
    của agent. Dùng chung cho runs (spec) và guard (GuardContext) để hai lớp luôn khớp."""
    if is_manager_run:
        mgr = getattr(hub, "manager", None)
        return tuple(mgr.perms.capabilities().get("connectors") or ()) if mgr is not None else ()
    tp = agent.get("tool_policy") or {}
    return tuple(dict.fromkeys(str(x) for x in (tp.get("connectors") or [])))
