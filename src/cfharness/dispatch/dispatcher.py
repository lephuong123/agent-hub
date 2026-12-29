"""`TaskDispatcher` — chạy trong daemon (FR-TK-06): tick định kỳ (`tasks.tick_s`, mặc định 5 s) VÀ khi có sự kiện (`kick`).

Mỗi tick:
1. Đối soát task `running`/`review` đang giữ run (lease/heartbeat): run đã kết thúc mà chưa xử lý → xử lý; tiến trình
   `claude` chết theo `(pid, start_time)` quá `tasks.lease_ttl_s` không heartbeat → dừng → `crashed`.
2. `todo → ready` khi mọi cha `done` (FR-TK-04).
3. `triage` → run của lead (`kind=lead`, `--json-schema` kế hoạch) — FR-TK-08a.
4. `review` chưa có run → run của reviewer (`kind=review`, `--json-schema` phán quyết) — FR-TK-12.
5. Claim NGUYÊN TỬ task `ready` (UPDATE … WHERE status='ready' AND current_run_id IS NULL trong transaction) theo
   `priority DESC, created_at`, sau khi kiểm: ESTOP toàn hub/team, ngân sách ngày hub/team/agent (FR-OB-03), agent
   paused/bận, `max_in_progress` của thành viên, sức chứa đồng thời (kể cả điều tiết rate limit FR-RT-16), khoá repo
   (FR-RT-12). Không claim được → task ở `ready` với `wait_reason`.

Kết quả run (listener bus → `call_soon`, idempotent vì chỉ xử lý khi `task.current_run_id == run.id`):
- `completed` (hoặc agent gọi `task_complete`) → `done`, hoặc `review` nếu `review_required`; agent gọi `task_block`
  → `blocked` (run `outcome=blocked`).
- `crashed|timed_out|failed|protocol_violation` → `consecutive_failures+1`; ≥ `failure_limit` → `blocked` +
  `task.circuit_open` (FR-TK-09); còn lượt → `ready`, retry tạo Run mới (`parent_run_id`), `--resume <session cũ>`
  khi outcome là `crashed|timed_out|rate_limited` (FR-TK-05). Run LÀM VIỆC `timed_out` (chạm `max_runtime_s`) mặc định KHÔNG retry
  (`tasks.retry_timed_out=false`, plan-reply-ux D7): task `blocked` ngay, `unblock` chạy tiếp từ session cũ.
- `rate_limited` (run task, lead VÀ review) → requeue, KHÔNG tính lỗi (không circuit breaker, không tăng `attempts`). Biết thời điểm
  reset (`resetsAt` của `ratelimit.update` `rejected` trong run, trạng thái `rejected` toàn hub, hoặc chữ lỗi "resets 6am" /
  "limit reached|<epoch>") → hẹn thử lại đúng lúc reset (+ jitter) và đóng CỔNG toàn hub (`hub_state.rate_limit_gate`,
  event `ratelimit.gate`): tới lúc reset dispatcher không claim task nào (`wait_reason=rate_limit_reset`). Không biết → backoff
  30 s nhân đôi tới 10 phút như cũ.
- Nhiều tài khoản Claude (`docs/dev-notes/plan-claude-accounts.md`): cổng và trạng thái hạn mức tính THEO TÀI KHOẢN
  (`hub_state.rate_limit_gates` / `rate_limit_by_account`, khoá = `runs.account_key` của run (`claude:<id>` → id trần; `codex:<id>`) hoặc tài khoản đang dùng,
  `"_default"` khi chưa cấu hình). Dispatcher chỉ xét cổng của tài khoản ĐANG dùng; khoá cũ `rate_limit` / `rate_limit_gate`
  luôn là bản của tài khoản đang dùng. KHÔNG tự đổi tài khoản: chỉ phản ứng khi NGƯỜI đổi (event `account.switched`) —
  task chờ hạn mức reset chạy lại ngay, task `blocked` vì "claude chưa đăng nhập" về `ready`.
  Cổng mở SỚM (`open_gate_early`, event `ratelimit.gate{early}`) khi API trả `allowed` cho run của chính khoá đó, hoặc khi
  người đăng nhập lại CLI của máy bằng tài khoản khác (email đổi — AccountService phát `account.switched{relogin}`).
- `budget_exceeded` / lỗi auth → `blocked` ngay.
- Model local (plan-local-models PR3, provider_fallback.py): run Ollama hỏng vì provider (`fail_code` provider_unavailable, hoặc
  model_not_found khi fallback được) → KHÔNG tính lỗi/`attempts`, task chờ `provider_down`; lượt sau: chưa có tool_use → session cloud MỚI
  (prompt gốc); đã có tool_use → resume CÙNG provider khi Ollama dùng được, hết trần / quá `fallback_after_s` → session cloud mới + prompt
  bàn giao. Retry chỉ resume khi run mới dùng CÙNG provider với session (`_same_provider`). Task chờ slot Ollama quá `busy_overflow_s` → cloud.
  local_only (agent/session/run cha/task) → chờ, không bao giờ cloud; cloud đang bị chặn → chờ (`rate_limit_reset|auth|budget`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from ..aiotasks import spawn
from ..trace import traced
from ..errors import Blocked, HubError
from ..events import HubEvent, make_event
from ..logs import RunLogger, run_logger
from ..oscompat import pid_alive
from ..store import now_iso
from ..task_report import HUB_COMPOSED_KEY, cap_pointer, cap_summary, compose_root, pick_summary, root_outcome, strip_hub_keys, with_hub_doc
from . import routing
from .plan import PLAN_SCHEMA, REVIEW_SCHEMA, PlanError, validate_plan, validate_review

if TYPE_CHECKING:
    from ..hub import Hub

log = logging.getLogger("cfharness.dispatch")

CLAIMING = "__claiming__"
RESUMABLE = ("crashed", "timed_out", "rate_limited")
FAILURES = ("crashed", "timed_out", "failed", "protocol_violation")
LIVE_RUN = ("queued", "running", "waiting_human")
WRITE_TOOLS = ["Edit", "Write", "MultiEdit", "NotebookEdit"]
BUDGET_WAIT_EVERY_S = 30.0  # nhịp thử lại lượt chạy tiếp sau duyệt đang chờ ngân sách (RunManager.retry_budget_waits)
RL_GATE_KEY = "rate_limit_gate"  # bản của tài khoản đang dùng (tương thích hub.status/admin/web)
RL_STATE_KEY = "rate_limit"  # như trên
RL_GATES_KEY = "rate_limit_gates"  # {account_key: {until, source, run_id, set_at}}
RL_BY_ACCOUNT_KEY = "rate_limit_by_account"  # {account_key: state rate_limit}
ACTIVE_ACCOUNT_KEY = "claude_account_active"
DEFAULT_ACCOUNT = "_default"
AUTH_BLOCK_REASON = "claude chưa đăng nhập"
# "… limit reached|1792324800" (CLI cũ) và "… resets 6am" / "resets 6:30pm (Asia/Saigon)" (CLI mới)
_RESET_EPOCH = re.compile(r"limit reached\|(\d{10})", re.I)
_RESET_CLOCK = re.compile(r"resets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([^)]+)\))?", re.I)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _strip_account(g: dict[str, Any] | None) -> dict[str, Any] | None:
    return {k: v for k, v in g.items() if k != "account"} if g else g


def reset_from_text(text: str | None, now: datetime | None = None) -> datetime | None:
    """Thời điểm reset hạn mức đọc từ chữ lỗi của `claude` (None nếu không thấy). Giờ không kèm múi → giờ máy; lần tới sau `now`."""
    if not text:
        return None
    now = now or _now()
    m = _RESET_EPOCH.search(text)
    if m:
        return datetime.fromtimestamp(int(m.group(1)), tz=timezone.utc)
    m = _RESET_CLOCK.search(text)
    if not m:
        return None
    hour, minute, ampm, zone = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower(), m.group(4)
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    elif not m.group(2):
        return None  # "resets 6" không có am/pm hay phút → không đủ chắc
    if hour > 23 or minute > 59:
        return None
    tz = None
    if zone:
        try:
            from zoneinfo import ZoneInfo

            tz = ZoneInfo(zone.strip())
        except Exception:  # best-effort: tên múi giờ lạ → giờ máy
            tz = None
    local_now = now.astimezone(tz) if tz else now.astimezone()
    cand = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cand <= local_now:
        cand += timedelta(days=1)
    return cand.astimezone(timezone.utc)


def _epoch_dt(v: Any) -> datetime | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and v > 0:
        return datetime.fromtimestamp(float(v) / (1000 if v > 1e12 else 1), tz=timezone.utc)
    if isinstance(v, str):
        return _parse(v)
    return None


def reset_from_info(info: dict[str, Any] | None) -> datetime | None:
    """`resetsAt` của `rate_limit_info` khi status `rejected` (ưu tiên khoá cấp trên, rồi cửa sổ đã chạm 100%)."""
    if not isinstance(info, dict) or info.get("status") != "rejected":
        return None
    dt = _epoch_dt(info.get("resetsAt"))
    if dt is not None:
        return dt
    best = None
    for w in (info.get("unifiedWindows") or {}).values():
        if isinstance(w, dict) and float(w.get("utilization") or 0) >= 1:
            d = _epoch_dt(w.get("resetsAt"))
            if d is not None and (best is None or d > best):
                best = d
    return best


class TaskDispatcher:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self._kick_scheduled = False
        self._ticking = False
        self._loop_task: asyncio.Task | None = None
        from .integrate import Integrator

        self.integrator = Integrator(hub)  # luồng D: tự cô lập task con vào worktree + ghép về nhánh tích hợp
        # plan-local-models PR3 (§4.3 d): task chờ slot Ollama (provider_busy|external_busy) từ lúc nào (RAM, đồng hồ đơn điệu)
        self._busy_since: dict[str, float] = {}
        hub.bus.add_listener(self._on_bus)
        from .stuck import StuckTasks

        self.stuck = StuckTasks(self)  # plan-reply-ux D3: phụ thuộc đã mất, task đứng yên, lệnh cho người trong block_reason

    # ------------------------------------------------------------------ infra
    @property
    def store(self):
        return self.hub.store

    @property
    def conn(self):
        return self.hub.store.conn

    @property
    def tasks(self):
        return self.hub.tasks

    @property
    def teams(self):
        return self.hub.teams

    def cfg(self, key: str) -> Any:
        return self.hub.config.get(f"tasks.{key}")

    def start(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._loop_task = loop.create_task(self._loop(), name="task-dispatcher")
        self.kick()

    async def stop(self) -> None:
        if self._loop_task:
            self._loop_task.cancel()

    async def _loop(self) -> None:
        from ..runs import export_quiesced

        while True:
            try:
                await asyncio.sleep(float(self.cfg("tick_s") or 5))
                if export_quiesced(self.hub):  # đang xuất gói hub → bỏ lượt (hub_transfer)
                    continue
                self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover
                log.exception("dispatcher tick lỗi")

    def kick(self) -> None:
        """Yêu cầu tick sớm (gộp nhiều lần gọi trong cùng vòng lặp)."""
        if self._kick_scheduled:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._kick_scheduled = True

        def _go() -> None:
            self._kick_scheduled = False
            try:
                self.tick()
            except Exception:  # pragma: no cover
                log.exception("dispatcher tick lỗi")

        loop.call_soon(_go)

    def _on_bus(self, ev: HubEvent) -> None:
        if ev.type == "account.switched":
            try:
                asyncio.get_running_loop().call_soon(self._safe_switched, ev)
            except RuntimeError:
                self._safe_switched(ev)
            return
        if ev.source != "hub" or not ev.run_id:
            if ev.type == "ratelimit.update":
                self._on_rate_limit(ev)
            return
        if ev.type in ("run.completed", "run.failed", "run.cancelled", "run.interrupted"):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            loop.call_soon(self._safe_terminal, ev.run_id)
        elif ev.type == "run.waiting_human":
            self.kick()

    def _safe_terminal(self, run_id: str) -> None:
        try:
            self.on_run_terminal(run_id)
        except Exception:  # pragma: no cover
            self._rlog(run_id).exception("xử lý kết quả run %s lỗi", run_id)
        self.kick()

    def _rlog(self, run_id: str) -> RunLogger:
        """Log gắn run_id/agent_id/task_id (NFR-21): dispatcher chạy NGOÀI task asyncio của run nên contextvar không có."""
        try:
            run = self.store.get_run(run_id) or {}
        except Exception:  # pragma: no cover - log không được làm hỏng đường lỗi
            run = {}
        return run_logger(log, run_id, run.get("agent_id"), task_id=run.get("task_id"))

    # ------------------------------------------------------------------ tài khoản Claude
    def active_account(self) -> str:
        """Khoá tài khoản đang dùng (`claude_account_active`, `"_default"` khi chưa cấu hình)."""
        return self.store.state_get(ACTIVE_ACCOUNT_KEY) or DEFAULT_ACCOUNT

    def account_of_run(self, run_id: str | None) -> str:
        """Tài khoản của một run: `runs.account_key` (ghi lúc spawn, migration v44; trước đó `runs.account_id`, v25). NULL = spawn lúc CHƯA cấu hình tài khoản
        (con trỏ None) → `"_default"`, KHÔNG phải tài khoản đang dùng bây giờ (người có thể đã đổi sau khi run spawn). Chỉ khi
        không có run (event không gắn run / run không tồn tại) mới coi là tài khoản đang dùng."""
        if run_id:
            row = self.conn.execute("SELECT account_key, account_id FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is not None:
                from ..runtime.accounts import gate_key, key_kind

                # v44: run codex/grok → `account_key` (`codex:<id>`); run Claude → `account_id` (id trần, như trước v44) rồi tới
                # `account_key` (`claude:<id>` → id trần); không có gì → `_default`
                if key_kind(row[0]):
                    return str(row[0])
                return str(row[1]) if row[1] else (gate_key(row[0]) or DEFAULT_ACCOUNT)
        return self.active_account()

    def active_account_for(self, key: str | None) -> str:
        """Tài khoản ĐANG dùng cùng loại với khoá `key`: khoá codex/grok (`codex:<id>`) → `codex:<tài khoản Đang dùng của codex>`;
        khoá Claude → tài khoản Claude đang dùng. So "run thuộc tài khoản khác" phải cùng runtime (run codex không bao giờ là
        "người đã đổi tài khoản Claude")."""
        from ..runtime.accounts import key_kind, run_account_key

        kind = key_kind(key)
        return run_account_key(self.hub.paths.home, kind) if kind else self.active_account()

    def _runtime_gate(self, agent_id: str | None, prov: str, claude_gate: datetime | None) -> datetime | None:
        """Cổng hạn mức áp cho việc sắp giao agent `agent_id` chạy trên `prov`: model local → không cổng; agent codex/grok → cổng
        của tài khoản Đang dùng của runtime đó (`codex:<id>`); agent Claude → cổng của tài khoản Claude đang dùng."""
        if prov != "cloud":
            return None
        kind = (self.store.get_agent(agent_id) or {}).get("runtime") if agent_id else None
        from ..runtime.accounts import KINDS as ACCOUNT_KINDS

        if kind in ACCOUNT_KINDS:  # codex / grok / gemini: cổng của tài khoản Đang dùng của runtime đó
            from ..runtime.accounts import run_account_key

            return self.gate_until(run_account_key(self.hub.paths.home, kind))
        return claude_gate

    def resume_reset(self, run: dict[str, Any]) -> tuple[datetime | None, str]:
        """Thời điểm nên chạy lại việc của một run kết thúc `rate_limited`. Lượt chạy lại dùng tài khoản ĐANG dùng: run thuộc
        tài khoản khác (người đã đổi sau khi spawn) → chỉ chờ cổng của tài khoản đang dùng (None nếu cổng mở), không chờ
        hạn mức reset của tài khoản cũ."""
        key = self.account_of_run(run["id"])
        if key != self.active_account_for(key):
            g = self.gate_until(self.active_account_for(key))
            return (g, "hub") if g is not None else (None, "")
        return self._run_reset(run)

    def _gates(self) -> dict[str, Any]:
        g = self.store.state_get(RL_GATES_KEY)
        if g is None:  # DB trước khi có nhiều tài khoản: cổng cũ là của tài khoản đang dùng
            legacy = self.store.state_get(RL_GATE_KEY)
            return {self.active_account(): _strip_account(legacy)} if legacy else {}
        return dict(g)

    def _by_account(self) -> dict[str, Any]:
        b = self.store.state_get(RL_BY_ACCOUNT_KEY)
        if b is None:
            legacy = self.store.state_get(RL_STATE_KEY)
            return {self.active_account(): legacy} if legacy else {}
        return dict(b)

    def _sync_legacy(self) -> None:
        """Khoá cũ `rate_limit_gate` / `rate_limit` = bản của tài khoản ĐANG dùng."""
        key = self.active_account()
        gates, by_account = self._gates(), self._by_account()
        self.store.state_set(RL_GATES_KEY, gates)
        self.store.state_set(RL_BY_ACCOUNT_KEY, by_account)
        g = gates.get(key)
        self.store.state_set(RL_GATE_KEY, {**g, "account": key} if g else None)
        self.store.state_set(RL_STATE_KEY, by_account.get(key))

    # ------------------------------------------------------------------ rate limit (FR-RT-16)
    def _on_rate_limit(self, ev: HubEvent) -> None:
        info = (ev.payload or {}).get("rate_limit_info") or {}
        util = 0.0
        for w in (info.get("unifiedWindows") or {}).values():
            if isinstance(w, dict) and isinstance(w.get("utilization"), (int, float)):
                util = max(util, float(w["utilization"]))
        if isinstance(info.get("utilization"), (int, float)):
            util = max(util, float(info["utilization"]))
        thr = float(self.hub.config.get("ratelimit.throttle_utilization") or 0.9)
        throttled = info.get("status") not in (None, "allowed", "allowed_warning") or util >= thr
        key = self.account_of_run(ev.run_id)
        by_account = self._by_account()
        prev = by_account.get(key) or {}
        state = {"status": info.get("status"), "utilization": round(util, 4), "resets_at": info.get("resetsAt"), "type": info.get("rateLimitType"),
                 "throttled": throttled, "at": now_iso()}
        # cửa sổ 5 giờ / 7 ngày (`unifiedWindows` của Claude) cho thanh hạn mức ở Cài đặt → Tài khoản AI (accounts/usage.summary)
        wins = {str(n)[:40]: {"utilization": round(float(w["utilization"]), 4), "resets_at": w.get("resetsAt")}
                for n, w in (info.get("unifiedWindows") or {}).items() if isinstance(w, dict) and isinstance(w.get("utilization"), (int, float))}
        if wins:
            state["windows"] = wins
        by_account[key] = state
        self.store.state_set(RL_BY_ACCOUNT_KEY, by_account)
        if key == self.active_account():
            self.store.state_set(RL_STATE_KEY, state)
        if bool(prev.get("throttled")) != throttled:
            self.hub.publish(make_event("ratelimit.throttle", None, {**state, "account": key}))
        reset = reset_from_info(info)
        if reset is not None:
            self._close_gate(reset, source="event", run_id=ev.run_id, account=key)
        elif info.get("status") in ("allowed", "allowed_warning") and self.gate_peek(key) is not None:
            # API vừa cho qua một lượt của chính tài khoản này → cổng đóng là cũ (vd người đăng nhập lại CLI của máy bằng
            # tài khoản khác: khoá vẫn là `machine`, hub không thấy `account.switched`) → mở ngay thay vì chờ tới lúc reset
            self.open_gate_early(key, source="allowed", run_id=ev.run_id)

    # ------------------------------------------------------------------ cổng rate limit theo tài khoản
    def _adopt_legacy_gate(self, gates: dict[str, Any], key: str) -> dict[str, Any]:
        """Khoá cũ `rate_limit_gate` bị ghi từ ngoài (bản cũ, sửa tay) cho tài khoản đang dùng → nhận vào `rate_limit_gates`.
        Bản mang `account` khác tài khoản đang dùng (vừa đổi, chưa làm mới) thì bỏ qua."""
        legacy = self.store.state_get(RL_GATE_KEY)
        if not legacy or (legacy.get("account") or key) != key:
            return gates
        g = _strip_account(legacy)
        if gates.get(key) != g:
            gates[key] = g
            self.store.state_set(RL_GATES_KEY, gates)
        return gates

    def gate_until(self, account: str | None = None) -> datetime | None:
        """Thời điểm hạn mức reset nếu cổng của tài khoản (mặc định: đang dùng) đang đóng (dispatcher không claim gì tới lúc
        đó); hết hạn → tự mở + event. Cổng của tài khoản KHÁC không chặn dispatcher."""
        active = self.active_account()
        key = account or active
        gates = self._gates()
        if key == active:
            gates = self._adopt_legacy_gate(gates, key)
        g = gates.get(key) or {}
        until = _parse(g.get("until")) if g else None
        if until is None:
            return None
        if until > _now():
            return until
        gates.pop(key, None)
        self.store.state_set(RL_GATES_KEY, gates)
        if key == active:
            self.store.state_set(RL_GATE_KEY, None)
        self.hub.publish(make_event("ratelimit.gate", None, {"open": True, "until": g.get("until"), "source": g.get("source"), "account": key}))
        return None

    def gate_peek(self, account: str | None = None) -> datetime | None:
        """Như `gate_until` nhưng CHỈ ĐỌC (không mở cổng hết hạn, không nhận khoá cũ, không phát event) — an toàn để gọi từ
        listener khác ngay sau `account.switched`, trước khi dispatcher chuyển khoá cũ. DB chưa có `rate_limit_gates`: khoá
        cũ thuộc tài khoản trước khi đổi → coi như cổng của tài khoản mới đang mở."""
        key = account or self.active_account()
        gates = self.store.state_get(RL_GATES_KEY) or {}
        g = gates.get(key) if isinstance(gates, dict) else None
        until = _parse(g.get("until")) if isinstance(g, dict) else None
        return until if until is not None and until > _now() else None

    def _close_gate(self, reset: datetime, *, source: str, run_id: str | None = None, account: str | None = None) -> None:
        now = _now()
        if reset <= now or (reset - now).total_seconds() > float(self.cfg("rate_limit_reset_max_s") or 8 * 86400):
            return  # đã qua hoặc xa vô lý → không tin
        key = account or self.account_of_run(run_id)
        gates = self._gates()
        g = gates.get(key) or {}
        cur = _parse(g.get("until")) if g else None
        if cur is not None and cur >= reset:
            return
        state = {"until": _iso(reset), "source": source, "run_id": run_id, "set_at": now_iso()}
        gates[key] = state
        self.store.state_set(RL_GATES_KEY, gates)
        if key == self.active_account():
            self.store.state_set(RL_GATE_KEY, {**state, "account": key})
        self.hub.publish(make_event("ratelimit.gate", None, {"open": False, **state, "account": key}, run_id=run_id))

    def open_gate_early(self, key: str, *, source: str, run_id: str | None = None) -> bool:
        """Mở cổng của tài khoản `key` TRƯỚC lúc reset đã biết khi có bằng chứng hạn mức không còn chặn: API trả `allowed` cho
        run của tài khoản đó (`source="allowed"`) hoặc người đăng nhập lại CLI của máy bằng tài khoản khác (`source="relogin"`,
        AccountService gọi). Việc đang chờ hạn mức của tài khoản đang dùng chạy lại ngay. Không có cổng còn đóng → False."""
        if self.gate_peek(key) is None:
            return False
        gates = self._gates()
        g = gates.pop(key, None) or {}
        self.store.state_set(RL_GATES_KEY, gates)
        woke = 0
        if key == self.active_account():
            self.store.state_set(RL_GATE_KEY, None)
            woke = self._wake_rate_limit_waiters(include_backoff=True)
        log.info("mở sớm cổng hạn mức của %s (%s, đáng lẽ tới %s): %d task chạy lại", key, source, g.get("until"), woke)
        self.hub.publish(make_event("ratelimit.gate", None, {"open": True, "early": True, "until": g.get("until"), "source": source,
                                                             "account": key}, run_id=run_id))
        self.kick()
        return True

    def _wake_rate_limit_waiters(self, *, include_backoff: bool) -> int:
        """Task chờ hạn mức reset → chạy lại ngay (giữ `rate_limit_hits`). `include_backoff`: cả task chờ `backoff` vì hạn mức
        (không rõ giờ reset — `rate_limit_hits` > 0, run gần nhất `rate_limited`)."""
        now = _iso(_now())
        woke = 0
        backoff = " OR (wait_reason='backoff' AND COALESCE(rate_limit_hits, 0) > 0)" if include_backoff else ""
        for t in self._rows("SELECT * FROM tasks WHERE (wait_reason='rate_limit_reset'" + backoff + ") AND status IN ('ready','triage','review') "
                            "AND current_run_id IS NULL AND deleted_at IS NULL"):
            if t.get("wait_reason") == "backoff" and not self._last_run_rate_limited(t["id"]):
                continue  # backoff vì crash/lỗi (dù từng gặp hạn mức trước đó) — đổi tài khoản không liên quan, giữ lịch
            self.tasks.update(t["id"], {"not_before": now})
            woke += 1
        return woke

    # ------------------------------------------------------------------ người đổi tài khoản
    def _safe_switched(self, ev: HubEvent) -> None:
        try:
            self.on_account_switched(ev.payload or {})
        except Exception:  # pragma: no cover
            log.exception("xử lý account.switched lỗi")
        self.kick()

    def on_account_switched(self, payload: dict[str, Any]) -> dict[str, int]:
        """NGƯỜI vừa đổi tài khoản Claude (event `account.switched {from, to, by}`): việc đang chờ hạn mức reset chạy lại ngay
        (giữ `rate_limit_hits`), task `blocked` vì chưa đăng nhập về `ready`, khoá cũ theo tài khoản mới. KHÔNG tự đổi."""
        prev = payload.get("from") or DEFAULT_ACCOUNT
        # DB chưa có bản theo tài khoản: khoá cũ thuộc tài khoản TRƯỚC khi đổi, không phải tài khoản mới
        if self.store.state_get(RL_GATES_KEY) is None:
            legacy = self.store.state_get(RL_GATE_KEY)
            self.store.state_set(RL_GATES_KEY, {(legacy.get("account") or prev): _strip_account(legacy)} if legacy else {})
        if self.store.state_get(RL_BY_ACCOUNT_KEY) is None:
            legacy = self.store.state_get(RL_STATE_KEY)
            self.store.state_set(RL_BY_ACCOUNT_KEY, {prev: legacy} if legacy else {})
        self._sync_legacy()
        # plan-reply-ux D7: cả task chờ `backoff` vì hạn mức (không rõ giờ reset — `rate_limit_hits` > 0) cũng chạy lại ngay; chọn lại ĐÚNG
        # tài khoản đang dùng (from == to) thì backoff giữ nguyên (hạn mức vẫn là của tài khoản đó) — trừ khi người vừa đăng nhập
        # lại CLI của máy bằng tài khoản khác (`relogin`: khoá vẫn `machine` nhưng tài khoản thật đã đổi)
        switched = payload.get("to") is None or payload.get("from") != payload.get("to") or bool(payload.get("relogin"))
        woke = self._wake_rate_limit_waiters(include_backoff=switched)
        unblocked = 0
        for t in self._rows("SELECT * FROM tasks WHERE status='blocked' AND block_reason LIKE ? AND current_run_id IS NULL AND deleted_at IS NULL",
                            (f"%{AUTH_BLOCK_REASON}%",)):
            self.tasks.set_status(t["id"], "ready", reason=f"đổi tài khoản Claude ({payload.get('from')} → {payload.get('to')}) — chạy lại",
                                  block_reason=None, not_before=None)
            unblocked += 1
        if woke or unblocked:
            log.info("đổi tài khoản Claude %s → %s: %d task chạy lại sớm, %d task hết blocked", payload.get("from"), payload.get("to"), woke, unblocked)
        return {"woken": woke, "unblocked": unblocked}

    def _last_run_rate_limited(self, task_id: str) -> bool:
        """Run gần nhất của task kết thúc `rate_limited` (backoff hiện tại là vì hạn mức, không phải crash/lỗi)."""
        row = self.conn.execute("SELECT outcome FROM runs WHERE task_id=? ORDER BY queued_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
        return bool(row is not None and row[0] == "rate_limited")

    def _run_reset(self, run: dict[str, Any]) -> tuple[datetime | None, str]:
        """Thời điểm reset cho một run kết thúc `rate_limited`: event `ratelimit.update` cuối của run → cổng/trạng thái toàn hub → chữ lỗi."""
        now = _now()
        row = self.conn.execute("SELECT payload FROM events WHERE run_id=? AND type='ratelimit.update' ORDER BY epoch DESC, seq DESC LIMIT 1",
                                (run["id"],)).fetchone()
        if row is not None:
            try:
                dt = reset_from_info((json.loads(row[0]) or {}).get("rate_limit_info"))
            except (ValueError, TypeError, AttributeError):
                dt = None
            if dt is not None and dt > now:
                return dt, "run_event"
        key = self.account_of_run(run["id"])
        g = self.gate_until(key)
        if g is not None:
            return g, "hub"
        rl = self._by_account().get(key) or {}
        if rl.get("status") == "rejected":
            dt = _epoch_dt(rl.get("resets_at"))
            if dt is not None and dt > now:
                return dt, "hub"
        dt = reset_from_text(f"{run.get('error') or ''} {run.get('summary') or ''}", now)
        if dt is not None and dt > now:
            return dt, "error_text"
        return None, ""

    def _on_rate_limited(self, t: dict[str, Any], run: dict[str, Any], to_status: str, **extra: Any) -> None:
        """Run bị giới hạn tốc độ (task/lead/review): KHÔNG tính lỗi. Biết lúc reset → hẹn đúng lúc đó (+ jitter) + đóng cổng
        toàn hub; không biết → backoff nhân đôi (`rate_limit_backoff_s` … `rate_limit_backoff_max_s`)."""
        hits = int(t.get("rate_limit_hits") or 0) + 1
        run_acct = self.account_of_run(run["id"])
        reset, src = self._run_reset(run)
        if reset is not None:
            self._close_gate(reset, source=src, run_id=run["id"], account=run_acct)  # ghi hạn mức cho đúng tài khoản của run
        if run_acct != self.active_account_for(run_acct):  # người đã đổi tài khoản sau khi run spawn → chạy lại theo tài khoản đang dùng
            reset, src = self.resume_reset(run)
        if reset is not None:
            jitter = float(self.cfg("rate_limit_reset_jitter_s") or 0)
            when = reset + timedelta(seconds=random.uniform(min(5.0, jitter), jitter) if jitter > 0 else 0)
            reason = f"rate_limited — chờ hạn mức reset lúc {when.astimezone().strftime('%Y-%m-%d %H:%M')}"
        else:
            base = float(self.cfg("rate_limit_backoff_s") or 30)
            delay = min(base * (2 ** (hits - 1)), float(self.cfg("rate_limit_backoff_max_s") or 600))
            when = _now() + timedelta(seconds=delay)
            reason = f"rate_limited — thử lại sau {int(delay)}s"
        self.tasks.set_status(t["id"], to_status, reason=reason, current_run_id=None, rate_limit_hits=hits, not_before=_iso(when),
                              wait_reason="rate_limit_reset" if reset is not None else "backoff", **extra)

    # ------------------------------------------------------------------ helpers
    def _failure_limit(self, t: dict[str, Any]) -> int:
        if t.get("max_retries") is not None:
            return max(1, int(t["max_retries"]))
        if t.get("team_id"):
            return self.teams.policies(t["team_id"]).failure_limit
        return int(self.cfg("failure_limit") or 2)

    def _load(self, agent_id: str) -> int:
        n = self.hub.runs.active_runs(agent_id)
        r = self.conn.execute("SELECT COUNT(*) FROM tasks WHERE assignee_agent_id=? AND status IN ('ready','running')", (agent_id,)).fetchone()
        return n + int(r[0])

    def _set_wait(self, t: dict[str, Any], reason: str | None) -> None:
        if t.get("wait_reason") != reason:
            self.tasks.update(t["id"], {"wait_reason": reason})
            t["wait_reason"] = reason

    def _flag_once(self, key: str) -> bool:
        day = datetime.now().strftime("%Y-%m-%d")
        flags = dict(self.store.state_get("budget_flags", {}) or {})
        if flags.get(key) == day:
            return False
        flags[key] = day
        self.store.state_set("budget_flags", flags)
        return True

    def budget_block(self, agent_id: str, team_id: str | None) -> str | None:
        """Ngân sách ngày (FR-OB-03): trả lý do nếu hub/team/agent đã tiêu ≥ 100% hôm nay."""
        rm = self.hub.runs
        for scope, owner, used, limit in rm.budget_scopes(agent_id, team_id):
            if limit is not None and used >= float(limit):
                if self._flag_once(f"exceeded:{scope}:{owner}"):
                    ev = make_event("budget.exceeded", agent_id if scope in ("agent", "manager") else None, {"scope": scope, "owner": owner, "used": round(used, 6), "limit": limit})
                    ev.team_id = team_id if scope == "team" else None
                    self.hub.publish(ev)
                return f"budget:{scope}"
        return None

    def _estop_block(self, t: dict[str, Any]) -> str | None:
        if self.hub.runs.estop.get("on"):
            return "estop"
        if t.get("team_id"):
            team = self.teams.find(t["team_id"])
            if team is None or team.get("archived_at"):
                return "team_archived"
            if team.get("estop"):
                return "team_estop"
        return None

    def _agent_block(self, agent_id: str) -> str | None:
        ag = self.store.get_agent(agent_id)
        if ag is None or ag.get("archived_at"):
            return "agent_missing"
        if ag["status"] == "paused":
            return "agent_paused"
        limit = (ag.get("limits") or {}).get("max_concurrent_runs")  # null = không giới hạn
        if limit and self.hub.runs.active_runs(agent_id) >= int(limit):
            return "agent_busy"
        return None

    def _workspace(self, t: dict[str, Any]) -> tuple[str | None, str]:
        """(cwd, kind). `worktree` + path (repo) → cwd = repo, run `--worktree <tên>` (CLI tạo worktree trong repo, ghi không cần duyệt).
        Trước đây path của `worktree` bị bỏ → run chạy ở scratch, worktree không bao giờ được tạo."""
        ws = t.get("workspace") or {}
        kind = ws.get("kind") or "scratch"
        if kind == "filehub":  # thư mục chung: khoá/checkpoint như `dir` (gốc khoá = gốc thư mục chung — WorkspaceLocks)
            # giải lại từ ref lúc chạy (RunManager.submit + WorkspaceLocks hiểu `filehub:`; thư mục đồng bộ cũ chưa chuyển → lỗi có giải thích)
            return (ws.get("ref") or ws.get("path")), "dir"
        return (ws.get("path") if kind in ("dir", "worktree") else None), kind

    def _lock_block(self, t: dict[str, Any], agent_id: str, session_id: str | None, read_only: bool) -> str | None:
        if read_only or not self.hub.config.get("guard.repo_lock"):
            return None
        from ..workspace import task_lock_target

        ag = self.store.get_agent(agent_id)
        # B1: CÙNG hàm tính khoá với run (RunManager.lock_keys) — agent chỉ đọc, kind worktree, extra_write_roots, workspace_default
        keys = self.hub.runs.lock_keys(task_lock_target(t), ag)[1]
        if keys and (self.hub.runs.locks.blockers(keys, session_id) or self.hub.runs.lock_pending(keys, session_id)):
            return "workspace_locked"
        return None

    # ------------------------------------------------------------------ tick
    def tick(self) -> None:
        if self._ticking or self.hub.runs.shutting_down:
            return
        self._ticking = True
        try:
            self._reconcile_claims()
            self._reconcile_running()
            self._reconcile_integration()
            self._retry_budget_waits()
            self._promote()
            self._dispatch_triage()
            self._dispatch_review()
            self._dispatch_ready()
            self._release_yielding()
            self.stuck.maybe_scan()
        finally:
            self._ticking = False

    @property
    def ticking(self) -> bool:
        return self._ticking

    def _release_yielding(self) -> None:
        """Việc nền đang nhường slot (`queue_wait=yield_to_work`): lý do chờ của task vừa được tính lại → cho `RunManager` xét lại ngay
        (task đã chạy/hết chờ slot, hoặc việc nền quá hạn nhường). Không có việc nào nhường → không tốn gì."""
        from ..runs import YIELD_WAIT

        if YIELD_WAIT in self.hub.runs.queue_wait.values():
            self.hub.runs.tick()

    def _retry_budget_waits(self) -> None:
        """plan-reply-ux D7: lượt chạy tiếp sau duyệt đang chờ ngân sách → thử lại (tối đa mỗi `BUDGET_WAIT_EVERY_S`)."""
        runs = self.hub.runs
        if not runs.budget_waits():
            return
        now = time.monotonic()
        if now - getattr(self, "_budget_wait_at", -1e9) < BUDGET_WAIT_EVERY_S:
            return
        self._budget_wait_at = now
        try:
            runs.retry_budget_waits()
        except Exception:  # pragma: no cover - không làm hỏng cả tick
            log.exception("thử lại lượt chạy tiếp chờ ngân sách lỗi")

    def _reconcile_integration(self) -> None:
        try:
            self.integrator.reconcile()
        except Exception:  # pragma: no cover - lỗi ghép không được làm hỏng cả tick
            log.exception("đối soát nhánh tích hợp lỗi")

    def _rows(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        return [self.store._row("tasks", r) for r in self.conn.execute(sql, args)]  # type: ignore[misc]

    def _reconcile_claims(self) -> None:
        """Gỡ claim '__claiming__' đã cũ. `_start` chạy đồng bộ và chỉ được gọi trong `tick` (không tái nhập), nên lúc bắt đầu
        tick mọi task còn mang CLAIMING là claim bỏ dở (daemon chết giữa claim và submit, lỗi bất ngờ...). Nếu đã có run sống
        của task thì gắn lại run đó; nếu không thì trả task về trạng thái chờ (root → triage, còn lại → ready; review giữ review)."""
        for t in self._rows("SELECT * FROM tasks WHERE current_run_id = ?", (CLAIMING,)):
            if t["status"] == "review":
                back = "review"
            elif t["status"] == "running":
                back = "triage" if t.get("kind") == "root" and not t.get("decomposed") else "ready"
            else:
                back = t["status"]
            log.warning("gỡ claim bỏ dở của task %s (%s → %s)", t["id"], t["status"], back)
            self._release_claim(t["id"], back)

    def _release_claim(self, task_id: str, back: str) -> None:
        """Trả claim CLAIMING: nếu run của task đã được tạo (lỗi xảy ra SAU submit) thì gắn run đó, không tạo run trùng."""
        live = self.conn.execute(
            "SELECT id FROM runs WHERE task_id=? AND status IN ('queued','running','waiting_human') ORDER BY queued_at DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if live is not None:
            self.tasks.update(task_id, {"current_run_id": live[0]})
        else:
            self.tasks.update(task_id, {"status": back, "current_run_id": None})

    def _reconcile_running(self) -> None:
        ttl = float(self.cfg("lease_ttl_s") or 120)
        now = _now()
        for t in self._rows("SELECT * FROM tasks WHERE status IN ('running','review') AND current_run_id IS NOT NULL AND current_run_id != ?", (CLAIMING,)):
            run = self.store.get_run(t["current_run_id"])
            if run is None:
                self.tasks.update(t["id"], {"current_run_id": None})
                if t["status"] == "running" and not t["decomposed"]:
                    self.tasks.set_status(t["id"], "ready", reason="run không còn tồn tại")
                continue
            if run["status"] not in LIVE_RUN:
                self.on_run_terminal(run["id"])
                continue
            if run["status"] != "running":
                continue
            ar = self.hub.runs.active.get(run["id"])
            if ar is None or ar.handle is None:
                continue
            hb = _parse(run.get("last_heartbeat_at") or run.get("started_at"))
            stale = hb is not None and (now - hb).total_seconds() > ttl
            if stale and not self._alive(ar):
                run_logger(log, run["id"], run["agent_id"], task_id=t["id"]).warning(
                    "run %s: tiến trình chết, không heartbeat > %ss → dừng (crashed)", run["id"], ttl)
                ar.crashed = True  # type: ignore[attr-defined]
                if ar.runtime is not None:
                    spawn(ar.runtime.stop(ar.handle, grace_s=1), name=f"run-stop-crashed:{run['id']}")

    @staticmethod
    def _alive(ar: Any) -> bool:
        """Tiến trình `claude` của run còn sống? (tiến trình con trực tiếp của daemon nên pid chưa thể bị tái sử dụng
        trước khi được reap; runtime giả không có tiến trình → coi là sống)."""
        proc = (ar.handle.internal or {}).get("proc") if ar.handle else None
        if proc is None:
            return True
        if proc.returncode is not None:
            return False
        try:
            return pid_alive(int(ar.handle.pid))
        except (TypeError, ValueError):
            return True

    def _promote(self) -> None:
        for t in self._rows("SELECT * FROM tasks WHERE status='todo' AND deleted_at IS NULL"):
            ps = self.tasks.parents(t["id"])
            if all(self.tasks.finished(self.tasks.maybe(p)) for p in ps):  # cha done rồi lưu trữ vẫn tính là xong (F5)
                planning = t.get("kind") == "root" and not t.get("decomposed")  # task gốc → lead lập kế hoạch, không chạy thẳng
                self.tasks.set_status(t["id"], "triage" if planning else "ready", reason="mọi task cha đã done")
                continue
            gone = self.stuck.gone_parents(t)  # D3: cha đã huỷ/xoá → không bao giờ chạy được → blocked{dep_gone}, không chờ mãi
            if gone:
                self.tasks.set_status(t["id"], "blocked", reason=self.stuck.dep_gone_reason(gone))

    def _due(self, t: dict[str, Any]) -> bool:
        nb = _parse(t.get("not_before"))
        if nb is not None and nb > _now():
            self._set_wait(t, "rate_limit_reset" if t.get("wait_reason") == "rate_limit_reset" else "backoff")
            return False
        return True

    def _capacity_left(self, provider: str = "cloud") -> float:
        left = self.hub.runs.capacity_left(provider)
        return float("inf") if left is None else left

    def _provider_for(self, t: dict[str, Any], agent_id: str, retry: dict[str, Any] | None = None, *,
                      parent: dict[str, Any] | None = None) -> str:
        """Provider mà run của task SẼ dùng (plan-local-models PR2): retry resume → provider ghim của session; còn lại model override
        (`ollama/<tag>`) → agent → `runtime.default_provider`. Cổng của cloud (rate limit, throttle, ngân sách) chỉ áp khi = cloud.
        PR3: session MỚI mà chuỗi retry (`parent`) đã fallback sang cloud → ở lại cloud (chống dao động)."""
        from ..providers import planned_provider

        ag = self.store.get_agent(agent_id) or {}
        ov = t.get("overrides") or {}
        fb = getattr(self.hub, "fallback", None)
        if retry is None and parent is not None and fb is not None and fb.sticky(self.store, parent["id"]):
            return "cloud"
        return planned_provider(self.hub, ag, model=ov.get("model"), session_id=(retry or {}).get("session_id"),
                                parent_run_id=(retry or {}).get("id"))

    # ------------------------------------------------------------------ PR3: fallback Ollama → cloud (provider_fallback.py)
    def _same_provider(self, t: dict[str, Any], agent_id: str, retry: dict[str, Any]) -> bool:
        """Retry chỉ RESUME session cũ khi run mới sẽ dùng CÙNG provider với session (không bao giờ resume chéo backend): provider của
        session mới (agent/override, hoặc cloud khi chuỗi đã fallback) == provider ghim của session."""
        return self._provider_for(t, agent_id, None, parent=retry) == self._provider_for(t, agent_id, retry)

    def _provider_streak(self, run: dict[str, Any]) -> int:
        """Số run `provider_unavailable` liên tiếp trong chuỗi retry kết thúc ở `run`."""
        n, cur, seen = 0, run, set()
        while cur is not None and cur.get("fail_code") == "provider_unavailable" and cur["id"] not in seen and n < 50:
            seen.add(cur["id"])
            n += 1
            cur = self.store.get_run(cur["parent_run_id"]) if cur.get("parent_run_id") else None
        return n

    def _provider_route(self, t: dict[str, Any], agent_id: str, prov: str, retry: dict[str, Any] | None,
                        resume: bool) -> tuple[str, dict[str, Any] | None, bool, str | None]:
        """Ollama không dùng được (cầu dao / health / model_not_found của lần trước) → (provider, yêu cầu fallback, resume, wait_reason).
        local_only / fallback tắt → chờ `provider_down`. Retry resume (đã có tool_use) → chờ cùng provider tới khi hết trần
        (`recovery.auto_resume_max_attempts` lần provider_unavailable liên tiếp) hoặc quá `fallback_after_s` → session cloud MỚI (handoff).
        Cloud bị chặn (rate limit / chưa đăng nhập / ngân sách) → chờ, không fallback."""
        fb = getattr(self.hub, "fallback", None)
        if fb is None or prov != "ollama":
            return prov, None, resume, None
        ag = self.store.get_agent(agent_id) or {}
        live = fb.ollama_unavailable(fb.tag_for(ag, (t.get("overrides") or {}).get("model")))  # trạng thái HIỆN TẠI (cầu dao/health)
        hist = None  # (§4.3 b) lần trước hỏng vì provider TRƯỚC tool_use đầu → chạy lại việc trên cloud ngay (chưa có tác dụng phụ)
        if retry is not None and not resume and retry.get("provider") == "ollama" and retry.get("fail_code") in ("provider_unavailable", "model_not_found") \
                and (retry.get("fail_code") == "model_not_found" or not fb.had_tool_use(retry["id"])):
            hist = retry["fail_code"]
        cap = int(self.hub.config.get("recovery.auto_resume_max_attempts") or 3)
        if resume and retry is not None and self._provider_streak(retry) >= cap:
            hist = "provider_unavailable"  # (§4.3 c) hết trần resume cùng provider → session cloud MỚI (handoff)
        code = live or hist
        if code is None:
            return prov, None, resume, None
        if not fb.enabled() or fb.local_only(agent=ag, session_id=retry.get("session_id") if (retry and resume) else None,
                                             parent_run_id=(retry or {}).get("id"), task_id=t["id"], team_id=t.get("team_id")):
            return prov, None, resume, ("provider_down" if live else None)  # không bao giờ cloud; Ollama có thể đã ổn → thử lại trên Ollama
        if resume and retry is not None and not fb.handoff_due(retry) and self._provider_streak(retry) < cap:
            return prov, None, resume, "provider_down"
        block = fb.cloud_block(agent_id, t.get("team_id"))
        if block:
            return prov, None, resume, (fb.wait_reason(block) if live else None)
        return "cloud", {"code": code, "from_run_id": (retry or {}).get("id"), "handoff": bool(resume)}, False, None

    def _overflow(self, t: dict[str, Any], agent_id: str, kind: str, reason: str | None, resume: bool,
                  parent: dict[str, Any] | None) -> dict[str, Any] | None:
        """(§4.3 d) Task chờ slot Ollama quá `busy_overflow_s` → chạy trên cloud (session mới). Không bao giờ: resume (session ghim
        ollama), local_only, run người giao (P0), cloud bị chặn/hết chỗ."""
        from ..provider_fallback import BUSY_CODES

        if reason not in BUSY_CODES:
            self._busy_since.pop(t["id"], None)
            return None
        import time as _time

        now = _time.monotonic()
        since = self._busy_since.setdefault(t["id"], now)
        fb = getattr(self.hub, "fallback", None)
        if fb is None or resume or not fb.enabled() or not fb.overflow_allowed(kind) or now - since < fb.busy_overflow_s():
            return None
        ag = self.store.get_agent(agent_id) or {}
        if fb.local_only(agent=ag, parent_run_id=(parent or {}).get("id"), task_id=t["id"], team_id=t.get("team_id")) or fb.cloud_block(agent_id, t.get("team_id")):
            return None
        if self._capacity_block("cloud", agent_id, t):
            return None
        return {"code": reason, "from_run_id": None}

    def _capacity_block(self, provider: str, agent_id: str, t: dict[str, Any]) -> str | None:
        """Hết slot cho run của `provider`: ollama → provider_busy (đủ `runtime.ollama.max_concurrent`) / external_busy (Ollama đang nạp
        model khác); cloud → rate_limit (đang throttle) / concurrency."""
        if self._capacity_left(provider) <= 0:
            if provider == "ollama":
                return "provider_busy"
            return "rate_limit" if (self.store.state_get("rate_limit", {}) or {}).get("throttled") else "concurrency"
        if provider == "ollama":
            from ..providers import ollama_model

            health = getattr(self.hub, "providers", None)
            try:
                tag = ollama_model((t.get("overrides") or {}).get("model") or (self.store.get_agent(agent_id) or {}).get("model"), self.hub.config)
            except HubError:
                return None
            if health is not None and health.external_busy(tag):
                return "external_busy"
        return None

    def _dispatch_triage(self) -> None:
        gate = self.gate_until()
        for t in self._rows("SELECT * FROM tasks WHERE status='triage' AND current_run_id IS NULL AND deleted_at IS NULL ORDER BY priority DESC, created_at"):
            if not all(self.tasks.finished(self.tasks.maybe(p)) for p in self.tasks.parents(t["id"])):
                # cha chưa xong (retry, bản ghi cũ): lập kế hoạch lúc này = lead đoán, task con chạy trước việc nó cần
                self.tasks.set_status(t["id"], "todo", reason="chờ task cha")
                continue
            if not self._due(t):
                continue
            lead = self.teams.lead(t["team_id"]) if t.get("team_id") else None
            if not lead:
                self._set_wait(t, "rate_limit_reset" if gate is not None else "no_lead")
                continue
            retry = self.store.get_run(t["retry_from_run_id"]) if t.get("retry_from_run_id") else None
            resume = bool(retry is not None and retry.get("outcome") in RESUMABLE and retry.get("session_id"))
            if resume and not self._same_provider(t, lead, retry):  # PR3: không resume chéo backend
                resume = False
            prov = self._provider_for(t, lead, retry if resume else None, parent=retry)
            prov, fbk, resume, wait = self._provider_route(t, lead, prov, retry, resume)
            if wait:
                self._set_wait(t, wait)
                continue
            if self._runtime_gate(lead, prov, gate) is not None:  # cổng của tài khoản theo runtime; model local không bị chặn (PR2)
                self._set_wait(t, "rate_limit_reset")
                continue
            reason = self._estop_block(t) or self._agent_block(lead) or (self.budget_block(lead, t.get("team_id")) if prov == "cloud" else None)
            if reason is None:
                reason = self._capacity_block(prov, lead, t)
                ov = self._overflow(t, lead, "lead", reason, resume, retry) if prov == "ollama" else None
                if ov is not None:
                    prov, fbk, reason = "cloud", ov, None
            if reason:
                self._set_wait(t, reason)
                continue
            self._busy_since.pop(t["id"], None)
            self._start(t, lead, kind="lead", from_status="triage", to_status="running", json_schema=PLAN_SCHEMA, read_only=True,
                        retry=retry if resume else None, parent_run=None if resume else retry,
                        prompt=self.tasks.lead_prompt(t, lead), hub_self="lead", fallback=fbk)

    def _dispatch_review(self) -> None:
        gate = self.gate_until()
        for t in self._rows("SELECT * FROM tasks WHERE status='review' AND current_run_id IS NULL AND deleted_at IS NULL ORDER BY priority DESC, created_at"):
            if not self._due(t):
                continue
            members = self.teams.members(t["team_id"]) if t.get("team_id") else []
            reviewer = routing.choose_reviewer(members, self._load, exclude=t.get("assignee_agent_id"))
            if reviewer is None:
                if gate is not None:  # giữ hành vi cũ: khi cổng đóng không kết luận gì về task
                    self._set_wait(t, "rate_limit_reset")
                    continue
                self.tasks.set_status(t["id"], "done", reason="không có reviewer — bỏ qua bước review")
                self._after_done(t)
                continue
            prev = self.store.get_run(t["retry_from_run_id"]) if t.get("retry_from_run_id") else None
            prev = prev if prev is not None and prev.get("kind") == "review" else None  # PR3: lần review trước hỏng vì provider
            prov = self._provider_for(t, reviewer, parent=prev)
            prov, fbk, _, wait = self._provider_route(t, reviewer, prov, prev, False)
            if wait:
                self._set_wait(t, wait)
                continue
            if self._runtime_gate(reviewer, prov, gate) is not None:  # PR2: reviewer chạy model local không bị cổng cloud chặn
                self._set_wait(t, "rate_limit_reset")
                continue
            reason = self._estop_block(t) or self._agent_block(reviewer) or (self.budget_block(reviewer, t.get("team_id")) if prov == "cloud" else None)
            if reason is None:
                reason = self._capacity_block(prov, reviewer, t)
                ov = self._overflow(t, reviewer, "review", reason, False, prev) if prov == "ollama" else None
                if ov is not None:
                    prov, fbk, reason = "cloud", ov, None
            if reason:
                self._set_wait(t, reason)
                continue
            self._busy_since.pop(t["id"], None)
            self._start(t, reviewer, kind="review", from_status="review", to_status="review", json_schema=REVIEW_SCHEMA, read_only=True,
                        prompt=self.tasks.review_prompt(t, reviewer), hub_self="reviewer", parent_run=prev, fallback=fbk)

    def _dispatch_ready(self) -> None:
        rows = self._rows("SELECT * FROM tasks WHERE status='ready' AND current_run_id IS NULL AND deleted_at IS NULL ORDER BY priority DESC, created_at")
        gate = self.gate_until()
        for t in rows:
            if not self._due(t):
                continue
            reason = self._estop_block(t)
            if reason:
                self._set_wait(t, reason)
                continue
            agent_id = t.get("assignee_agent_id")
            chosen = False
            if not agent_id and t.get("team_id"):
                team = self.teams.row(t["team_id"], allow_archived=True)
                agent_id = routing.choose_worker(t, self.teams.members(team["id"]), self._load, default=self.teams.policies(team).default_assignee)
                chosen = bool(agent_id)
            if not agent_id:
                self._set_wait(t, "rate_limit_reset" if gate is not None else "no_assignee")
                continue
            retry = self.store.get_run(t["retry_from_run_id"]) if t.get("retry_from_run_id") else None
            resume = bool(retry is not None and retry.get("outcome") in RESUMABLE and retry.get("started_at") and retry.get("agent_id") == agent_id)
            fb = getattr(self.hub, "fallback", None)
            if retry is not None and not resume and fb is not None and retry.get("fail_code") == "provider_unavailable" \
                    and retry.get("provider") == "ollama" and retry.get("started_at") and retry.get("agent_id") == agent_id \
                    and fb.had_tool_use(retry["id"]):
                resume = True  # PR3 (§4.3 c): đã có tác dụng phụ → resume CÙNG provider (hoãn khi còn down)
            if resume and not self._same_provider(t, agent_id, retry):  # PR3: không bao giờ resume chéo backend
                resume = False
            prov = self._provider_for(t, agent_id, retry if resume else None, parent=retry)
            prov, fbk, resume, wait = self._provider_route(t, agent_id, prov, retry, resume)
            if wait:
                self._set_wait(t, wait)
                continue
            # PR2: cổng rate limit của tài khoản Claude chỉ chặn task chạy trên cloud — sắp lại: chọn agent → giải provider → cổng của provider
            inverted = False
            if self._runtime_gate(agent_id, prov, gate) is not None:
                # PR4 (§4.1): cloud bị khoá hạn mức → task (P1) của agent người đã qualify (`quota_invert_agents`) chạy local, session MỚI
                routing_svc = getattr(self.hub, "routing", None)
                if not resume and fbk is None and routing_svc is not None and routing_svc.invert_task(agent_id) \
                        and not (retry is not None and fb is not None and fb.sticky(self.store, retry["id"])):
                    prov, inverted = "ollama", True
                else:
                    self._set_wait(t, "rate_limit_reset")
                    continue
            if chosen:
                self.tasks.update(t["id"], {"assignee_agent_id": agent_id})
                t["assignee_agent_id"] = agent_id
            reason = self._agent_block(agent_id)
            if reason is None and t.get("team_id"):
                m = self.teams.member(t["team_id"], agent_id)
                if m and self.teams.in_progress(t["team_id"], agent_id) >= int(m["max_in_progress"]):
                    reason = "member_limit"
            if reason is None and prov == "cloud":  # model local không tốn tiền: ngân sách ngày không chặn (PR2)
                reason = self.budget_block(agent_id, t.get("team_id"))
            if reason is None and not resume:
                # luồng D: tách task con vào worktree riêng ngay trước khi chạy (theo khoá THẬT lúc này); tổ tiên cô lập chưa ghép → chờ
                reason = self.integrator.wait_reason(t)
                if reason is None:
                    cur = t
                    iso = self.integrator.maybe_isolate(t, agent_id, lock_blocked=lambda: self._lock_block(cur, agent_id, None, False) is not None)
                    if iso == "isolating":  # PR-B2: worktree đang được tạo trong thread → tick sau (kick khi xong) chạy trên worktree
                        reason = "isolating"
                    elif isinstance(iso, dict) and iso.get("status") == "blocked":  # cô lập bắt buộc mà thất bại → task bị chặn, không chạy
                        self._refresh_root(iso)
                        continue
                    elif isinstance(iso, dict):
                        t = iso
            if reason is None:
                reason = self._lock_block(t, agent_id, retry["session_id"] if resume else None, read_only=False)
            if reason is None:
                reason = self._capacity_block(prov, agent_id, t)
                ov = self._overflow(t, agent_id, "task", reason, bool(resume), retry) if prov == "ollama" else None
                if ov is not None:
                    prov, fbk, reason = "cloud", ov, None
            if reason:
                self._set_wait(t, reason)
                continue
            self._busy_since.pop(t["id"], None)
            if resume:
                prompt = self.tasks.resume_prompt(t, retry["outcome"])
            else:
                prompt = self.tasks.worker_prompt(t, agent_id, hub_self=bool(self.cfg("hub_self_mcp")))
                if fbk and fbk.get("handoff"):  # session cloud MỚI sau khi run Ollama đã có tác dụng phụ: báo kiểm lại workspace
                    from ..provider_fallback import HANDOFF_PROMPT

                    prompt = HANDOFF_PROMPT.format(code=fbk.get("code"), prompt=prompt)
            self._start(t, agent_id, kind="task", from_status="ready", to_status="running", json_schema=t.get("result_schema"), read_only=False,
                        prompt=prompt, retry=retry if resume else None, parent_run=retry, hub_self="lead" if self._is_lead(t, agent_id) else "worker",
                        fallback=fbk, provider="ollama" if inverted else None)

    def _is_lead(self, t: dict[str, Any], agent_id: str) -> bool:
        return bool(t.get("team_id")) and self.teams.lead(t["team_id"]) == agent_id

    def _start(
        self, t: dict[str, Any], agent_id: str, *, kind: str, from_status: str, to_status: str, prompt: str, json_schema: dict | None,
        read_only: bool, retry: dict[str, Any] | None = None, parent_run: dict[str, Any] | None = None, hub_self: str = "worker",
        fallback: dict[str, Any] | None = None, provider: str | None = None,
    ) -> dict[str, Any] | None:
        """Claim nguyên tử rồi submit run. Trả run hoặc None (đã bị tick khác claim / submit bị chặn). `provider` = ép provider của
        session MỚI (PR4: đảo chiều sang local khi cloud bị khoá hạn mức)."""
        from ..runtime import NO_SCHEMA_RUNTIMES

        rt = (self.store.get_agent(agent_id) or {}).get("runtime")
        if json_schema and rt in NO_SCHEMA_RUNTIMES:
            # Grok/Gemini (ACP) không có output schema → run chắc chắn hỏng; chặn với lý do rõ thay vì đốt 2 lượt rồi circuit open
            label = "Grok" if rt == "grok" else "Gemini"
            self.tasks.set_status(t["id"], "blocked", reason=f"agent '{agent_id}' chạy {label} không trả được kết quả theo schema ({kind}) — "
                                  "giao cho agent Claude hoặc ChatGPT (Codex)")
            return None
        now = now_iso()
        with self.store.tx():
            cur = self.conn.execute(
                "UPDATE tasks SET status=?, current_run_id=?, claimed_at=?, updated_at=? WHERE id=? AND status=? AND current_run_id IS NULL",
                (to_status, CLAIMING, now, now, t["id"], from_status),
            )
            if cur.rowcount != 1:
                return None
        try:
            return self._submit_claimed(t, agent_id, kind=kind, from_status=from_status, to_status=to_status, prompt=prompt,
                                        json_schema=json_schema, read_only=read_only, retry=retry, parent_run=parent_run,
                                        hub_self=hub_self, now=now, fallback=fallback, provider=provider)
        except Exception:
            # lỗi bất ngờ (OS/sqlite/bug) sau khi claim: trả claim lại, không để task kẹt '__claiming__' vĩnh viễn
            cur_row = self.tasks.maybe(t["id"])
            if cur_row is not None and cur_row.get("current_run_id") == CLAIMING:
                try:
                    self._release_claim(t["id"], from_status)
                except Exception:  # pragma: no cover - tick sau sẽ gỡ qua _reconcile_claims
                    log.exception("không trả được claim của task %s", t["id"])
            raise

    @traced("dispatcher")  # L2: điểm vào nội bộ → req_id mới (cha = mã đang bind)
    def _submit_claimed(
        self, t: dict[str, Any], agent_id: str, *, kind: str, from_status: str, to_status: str, prompt: str, json_schema: dict | None,
        read_only: bool, retry: dict[str, Any] | None, parent_run: dict[str, Any] | None, hub_self: str, now: str,
        fallback: dict[str, Any] | None = None, provider: str | None = None,
    ) -> dict[str, Any] | None:
        """Phần sau claim của `_start`: dựng tuỳ chọn, submit run, ghi run vào task."""
        path, wkind = self._workspace(t)
        ov = t.get("overrides") or {}
        opts = {"json_schema": json_schema, "read_only": read_only, "hub_self": hub_self if self.cfg("hub_self_mcp") else None, "workspace_kind": wkind}
        if wkind == "worktree":
            opts["worktree"] = (t.get("workspace") or {}).get("name") or t["id"]
        if (t.get("workspace") or {}).get("kind") == "filehub":
            opts["workspace_kind"] = "filehub"
            opts["filehub"] = (t.get("workspace") or {}).get("folder")
        extra = (t.get("workspace") or {}).get("extra_write_roots") or []
        if extra and wkind in ("dir", "worktree", "scratch"):
            opts["extra_write_roots"] = [str(x) for x in extra][:5]  # đã kiểm lúc tạo task; guard kiểm lại theo workspace.allowed_roots
        if read_only:
            opts["disallowed_tools"] = WRITE_TOOLS
        budget = ov.get("budget_usd")
        if kind == "review" and self.cfg("review_budget_usd"):
            budget = float(self.cfg("review_budget_usd"))
        fb_req = {k: v for k, v in fallback.items() if k in ("code", "from_run_id")} if fallback else None
        if fb_req is not None:
            retry = None  # PR3: fallback luôn mở session MỚI
        if provider == "ollama" and not retry:
            opts["quota_inverted"] = True  # PR4: đánh dấu (huy hiệu/báo cáo PR6); chuỗi resume sau đó ở lại local (session ghim)
        rr = "provider_fallback" if fb_req else (f"task_retry:{retry['outcome']}" if retry else ("task_retry" if parent_run else None))
        try:
            run = self.hub.runs.submit(
                agent_id, prompt, cwd=path, budget_usd=budget, model=None if fb_req else ov.get("model"), kind=kind,
                resume_session_id=retry["session_id"] if retry else None, parent_run_id=(parent_run or {}).get("id"),
                resume_reason=rr, task_id=t["id"], team_id=t.get("team_id"), run_opts=opts, max_runtime_s=ov.get("max_runtime_s"),
                fallback=fb_req, provider=provider if (provider and not retry and not fb_req) else None,
            )
        except Blocked as e:
            wr = (e.data or {}).get("wait_reason") if isinstance(e.data, dict) else None  # PR3: provider_down|budget|rate_limit_reset|auth
            self.tasks.update(t["id"], {"status": from_status, "current_run_id": None, "wait_reason": wr or "blocked:" + e.message[:80]})
            return None
        except HubError as e:
            self.tasks.update(t["id"], {"status": from_status, "current_run_id": None})
            self.tasks.set_status(t["id"], "blocked", reason=f"không khởi chạy được run: {e.message}")
            return None
        # lần chạy lại sau rate limit không phải một "lần thử" mới (không tính vào attempts)
        # PR3: lần chạy lại sau lỗi provider model local (provider_unavailable|model_not_found) cũng không phải một "lần thử" mới
        counts = kind == "task" and (parent_run or {}).get("outcome") != "rate_limited" \
            and (parent_run or {}).get("fail_code") not in ("provider_unavailable", "model_not_found")
        data: dict[str, Any] = {"current_run_id": run["id"], "attempts": int(t.get("attempts") or 0) + (1 if counts else 0), "wait_reason": None,
                                "retry_from_run_id": None, "lease_expires_at": _iso(_now() + timedelta(seconds=float(self.cfg("lease_ttl_s") or 120)))}
        if kind == "task":
            data["assignee_agent_id"] = agent_id
        if to_status == "running" and not t.get("started_at"):
            data["started_at"] = now
        self.tasks.update(t["id"], data)
        if from_status != to_status:
            t2 = self.tasks.row(t["id"])
            self.tasks.publish("task.status", t2, {"from": from_status, "to": to_status, "reason": f"claimed by {agent_id} (run {run['id']}, {kind})", "run_id": run["id"]}, agent_id=agent_id)
        return run

    def on_run_submitted(self, task_id: str, run_id: str, parent_run_id: str | None) -> None:
        """RunManager gọi khi một run của task được tạo NGOÀI dispatcher (resume sau approval/restart, continue)."""
        t = self.tasks.maybe(task_id)
        if t and parent_run_id and t.get("current_run_id") == parent_run_id:
            self.tasks.update(task_id, {"current_run_id": run_id})

    # ------------------------------------------------------------------ kết quả run
    def on_run_terminal(self, run_id: str) -> None:
        if self.hub.runs.shutting_down:
            return  # daemon đang dừng: run → interrupted, lần khởi động sau recovery tự resume (Q-09)
        run = self.store.get_run(run_id)
        if run is None or not run.get("task_id") or run["status"] in LIVE_RUN:
            return
        fb = getattr(self.hub, "fallback", None)
        if fb is not None:  # PR3: cầu dao ghi nhận run này TRƯỚC khi quyết định retry — mọi đường (listener bus, _reconcile_running của tick)
            try:
                fb.note_ended(run_id)
            except Exception:  # best-effort: listener của fallback vẫn ghi sau qua bus
                self._rlog(run_id).debug("note_ended lỗi", exc_info=True)
        t = self.tasks.maybe(run["task_id"])
        if t is None or t.get("current_run_id") != run_id:
            return
        if t["status"] == "archived":
            self.tasks.update(t["id"], {"current_run_id": None})
            return
        if run.get("continued_in_run_id"):
            # run được tiếp tục ở run mới (resume sau approval / sau restart) → task theo run mới
            self.tasks.update(t["id"], {"current_run_id": run["continued_in_run_id"]})
            return
        kind = run.get("kind")
        if kind == "lead":
            self._on_lead(t, run)
        elif kind == "review":
            self._on_review(t, run)
        else:
            self._on_work(t, run)

    def _outcome(self, run: dict[str, Any]) -> str:
        return run.get("outcome") or run.get("status") or "failed"

    def _on_work(self, t: dict[str, Any], run: dict[str, Any]) -> None:
        oc = self._outcome(run)
        sig = run.get("task_signal") or {}
        op = sig.get("op")
        if op == "block" or oc == "blocked":
            self.tasks.set_status(t["id"], "blocked", reason=sig.get("reason") or "agent báo blocked", current_run_id=None)
            self._refresh_root(t)
            return
        if op in ("complete", "request_review") or oc == "completed":
            if oc == "completed" and not op and self.cfg("require_completion_call"):
                self.store.update_run(run["id"], {"status": "protocol_violation", "outcome": "protocol_violation", "error": "kết thúc mà không gọi task_complete/task_block"})
                return self._on_failure(t, run, "protocol_violation")
            summary, doc = self._capped_summary(t, pick_summary(sig.get("summary"), run.get("summary")), run)  # bản có khung, ≤ trần (A3)
            result = sig.get("result") if sig.get("result") is not None else run.get("result_json")
            result = with_hub_doc(strip_hub_keys(result), doc)  # khoá của hub chỉ do hub ghi (agent không giả được tài liệu bản đầy đủ)
            data = {"result_summary": summary, "result_json": result, "consecutive_failures": 0, "current_run_id": None, "rate_limit_hits": 0}
            needs_review = op == "request_review" or (t.get("team_id") and self.teams.policies(t["team_id"]).review_required) or (t.get("overrides") or {}).get("review")
            if needs_review and t.get("kind") != "root":
                self.tasks.set_status(t["id"], "review", reason="chờ reviewer", **data)
            else:
                self.tasks.set_status(t["id"], "done", reason=f"run {run['id']} hoàn tất", **data)
                self._after_done(t)
            return
        if oc == "rate_limited":
            self._on_rate_limited(t, run, "ready", retry_from_run_id=run["id"])
            return
        if self._on_provider_failure(t, run, "ready"):
            return
        if oc == "budget_exceeded":
            self.tasks.set_status(t["id"], "blocked", reason=f"run {run['id']} chạm trần chi phí (--max-budget-usd)", current_run_id=None)
            self._refresh_root(t)
            return
        if oc in ("cancelled", "interrupted"):
            from ..workspace import resume_conflicts

            changed = resume_conflicts(run) if oc == "interrupted" else []
            if changed:
                self.tasks.set_status(t["id"], "blocked", reason=f"run {run['id']} gián đoạn và {len(changed)} file của nó đã bị sửa tiếp ({', '.join(changed[:5])}) — không tự chạy lại", current_run_id=None)
                self._refresh_root(t)
                return
            if oc == "interrupted" and self._interrupted_exhausted(t, run):
                return
            if oc == "interrupted" or self._estop_block(t):
                # dừng do ESTOP/daemon: chờ chạy lại (resume), không tính lỗi
                self.tasks.set_status(t["id"], "ready", reason=f"run {oc} — sẽ chạy lại", current_run_id=None, retry_from_run_id=run["id"])
            else:
                self.tasks.set_status(t["id"], "blocked", reason=f"run {run['id']} bị huỷ", current_run_id=None)
                self._refresh_root(t)
            return
        ab = self.hub.runs.auth_block
        if run.get("fail_code") == "account_required" or (isinstance(ab, dict) and ab.get("account_required")):
            # chưa có tài khoản AI đang dùng (hub không dùng đăng nhập của máy — bỏ 2026-12-20): không phải lỗi của việc → CHỜ, không
            # tính lỗi; người thêm + bấm Dùng tài khoản thì dispatcher chạy lại (submit hết bị chặn)
            self.tasks.set_status(t["id"], "ready", reason="chờ đăng nhập tài khoản AI — sẽ chạy lại", current_run_id=None,
                                  wait_reason="account_required")
            return
        if ab:
            self.tasks.set_status(t["id"], "blocked", reason="lỗi không thể retry: claude chưa đăng nhập", current_run_id=None)
            self._refresh_root(t)
            return
        if oc == "timed_out" and not self.cfg("retry_timed_out"):
            # plan-reply-ux D7: chạm giới hạn thời gian ≠ lỗi tạm thời — chạy lại cùng việc thường quá giờ tiếp (tốn tiền). Dừng, nhờ
            # người/điều phối viên chia nhỏ hoặc tăng giới hạn; `task unblock` chạy tiếp từ session cũ (retry_from_run_id).
            self.tasks.set_status(t["id"], "blocked", current_run_id=None, retry_from_run_id=run["id"],
                                  reason=f"run {run['id']} chạm giới hạn thời gian chạy — việc có thể quá lớn: chia nhỏ hoặc tăng "
                                         "limits.max_runtime_s của agent rồi `cfharness task unblock` (không tự chạy lại)")
            self._refresh_root(t)
            return
        self._on_failure(t, run, oc)

    def _on_provider_failure(self, t: dict[str, Any], run: dict[str, Any], to_status: str) -> bool:
        """PR3: run Ollama hỏng vì provider (`fail_code` provider_unavailable | model_not_found) → KHÔNG tính lỗi (không circuit breaker,
        không tăng `attempts` — như rate_limited), chờ `provider_down`; lượt sau dispatcher quyết: resume cùng provider / fallback cloud /
        chờ. model_not_found mà không fallback được (local_only, tắt) = lỗi cấu hình → tính lỗi như thường (không lặp vô hạn)."""
        fc = run.get("fail_code")
        if self._outcome(run) != "failed" or run.get("provider") != "ollama" or fc not in ("provider_unavailable", "model_not_found"):
            return False
        fb = getattr(self.hub, "fallback", None)
        if fb is None or (fc == "model_not_found" and not fb.eligible(run)):
            return False
        self.tasks.set_status(t["id"], to_status, reason=f"model local không dùng được ({fc}) — chờ hoặc chuyển sang cloud", current_run_id=None,
                              retry_from_run_id=run["id"], wait_reason="provider_down")
        return True

    def _interrupted_exhausted(self, t: dict[str, Any], run: dict[str, Any]) -> bool:
        """cost-guardrails: run `interrupted` (daemon dừng) không tính lỗi nên trước đây được requeue MÃI. Quá
        `tasks.max_interrupted_requeues` lần LIÊN TIẾP (chuỗi `parent_run_id`) → task `blocked` + `task.requeue_exhausted`."""
        from ..cost_guard import interrupted_streak

        cap = int(self.cfg("max_interrupted_requeues") or 0)
        if cap <= 0:
            return False
        n = interrupted_streak(self.store, run)
        if n <= cap:
            return False
        self.tasks.set_status(t["id"], "blocked", current_run_id=None,
                              reason=f"run bị gián đoạn {n} lần liên tiếp (trần tasks.max_interrupted_requeues={cap}) — không tự chạy lại")
        self.tasks.publish("task.requeue_exhausted", self.tasks.row(t["id"]), {"run_id": run["id"], "interrupted": n, "limit": cap},
                           agent_id=run.get("agent_id"))
        self._refresh_root(t)
        return True

    def _on_failure(self, t: dict[str, Any], run: dict[str, Any], oc: str, *, back_to: str | None = None) -> None:
        n = int(t.get("consecutive_failures") or 0) + 1
        limit = self._failure_limit(t)
        err = (run.get("error") or "")[:300]
        if n >= limit:
            self.tasks.set_status(t["id"], "blocked", reason=f"circuit open: {n} lỗi liên tiếp (lần cuối {oc}: {err})", current_run_id=None, consecutive_failures=n)
            self.tasks.publish("task.circuit_open", self.tasks.row(t["id"]), {"failures": n, "limit": limit, "last_outcome": oc, "run_id": run["id"], "error": err})
            self._refresh_root(t)
            return
        to = back_to or ("triage" if run.get("kind") == "lead" else ("review" if run.get("kind") == "review" else "ready"))
        # PR3: run đã fallback sang cloud giữ liên kết cha cho lần chạy lại (session mới) → chuỗi ở lại cloud (chống dao động)
        keep_parent = oc in RESUMABLE or bool((run.get("run_opts") or {}).get("fallback_from"))
        self.tasks.set_status(t["id"], to, reason=f"{oc} — thử lại ({n}/{limit})", current_run_id=None, consecutive_failures=n,
                              retry_from_run_id=run["id"] if keep_parent else None)

    def _summary_max(self) -> int:
        try:
            return int(self.hub.config.get("manager.report.summary_max_chars") or 0)
        except (KeyError, TypeError, ValueError):
            return 4000

    def _capped_summary(self, t: dict[str, Any], summary: str, run: dict[str, Any]) -> tuple[str, str | None]:
        """A3 plan-reply-ux: `tasks.result_summary` ≤ `manager.report.summary_max_chars` (+ dòng trỏ). Bản đầy đủ → tài liệu `reports/`
        của hội thoại đã giao việc (nếu có điều phối viên + hội thoại gốc, task KHÔNG mang nhãn local_only); luôn trỏ thêm run (giữ
        nguyên văn tin cuối / `task_complete`). → (tóm tắt, tài liệu `reports/…` | None) — tài liệu ghi vào `result_json` (`HUB_DOC_KEY`).
        Ghi tệp đồng bộ trên event loop: tệp nhỏ (≤ một báo cáo), chấp nhận được — tài liệu lớn hơn (P3) phải chuyển sang thread."""
        limit = self._summary_max()
        if limit <= 0 or len(summary) <= limit:
            return summary, None
        doc = None
        mgr = getattr(self.hub, "manager", None)
        try:
            from ..privacy import task_label

            if mgr is not None and not task_label(self.store.conn, t["id"]):
                cid = mgr.origin_conversation(task_id=t["id"])
                if cid:
                    doc = mgr.store_report(cid, f"Báo cáo đầy đủ — {t.get('title') or t['id']}", summary)
        except Exception:  # best-effort: thiếu tài liệu vẫn rút gọn, dòng trỏ chỉ về run
            log.warning("không ghi được tài liệu bản đầy đủ của task %s", t.get("id"), exc_info=True)
        return cap_summary(summary, limit, cap_pointer(len(summary), doc, run.get("id"))), doc

    def _after_done(self, t: dict[str, Any]) -> None:
        try:
            self.integrator.on_done(t)  # luồng D: ghép task con cô lập / task merge TRƯỚC khi thăng task con và xét task gốc
        except Exception:  # pragma: no cover - lỗi ghép bất ngờ: task gốc không xong được (gate) thay vì làm hỏng xử lý kết quả run
            log.exception("ghép task %s vào nhánh tích hợp lỗi", t.get("id"))
        self._promote()
        self._refresh_root(t)

    def _refresh_root(self, t: dict[str, Any]) -> None:
        rid = t.get("origin_task_id")
        if not rid:
            return
        root = self.tasks.maybe(rid)
        if root is None or not root.get("decomposed") or root["status"] in ("done", "archived"):
            return
        every = self.tasks.subtasks(rid)
        subs = [s for s in every if s["status"] != "archived"]
        if every and not subs:  # mọi task con đã bị huỷ → không còn gì để chờ: báo người thay vì treo `running` im lặng
            if root["status"] != "blocked":
                self.tasks.set_status(rid, "blocked", reason=f"mọi task con ({len(every)}) đã bị huỷ — giao lại, đóng hoặc archive task gốc")
            return
        if subs and all(s["status"] == "done" for s in subs):
            try:
                gate = self.integrator.gate(root, subs)  # luồng D: mọi task con cô lập phải được ghép vào nhánh tích hợp trước
            except Exception as e:  # lỗi bất ngờ khi ghép: chặn task gốc kèm lý do thay vì ném lại ở mỗi tick
                log.exception("xét ghép nhánh tích hợp của task gốc %s lỗi", rid)
                self.integrator._block_root(rid, f"ghép nhánh tích hợp lỗi ({type(e).__name__}: {str(e)[:200]}) — xem log hub, xử lý rồi "
                                                 f"`cfharness task unblock {rid}`")
                return
            if gate is not None:
                if gate[0] == "blocked":
                    self.integrator._block_root(rid, gate[1])
                elif root["status"] == "blocked":
                    self.tasks.set_status(rid, "running", reason=gate[1])
                return
            try:
                fin = self.integrator.finalize(root)
            except Exception as e:
                log.exception("hoàn tất nhánh tích hợp của task gốc %s lỗi", rid)
                self.integrator._block_root(rid, f"hoàn tất nhánh tích hợp lỗi ({type(e).__name__}: {str(e)[:200]}) — xem log hub, xử lý rồi "
                                                 f"`cfharness task unblock {rid}`")
                return
            res = []
            for s in subs:
                res.append({"task_id": s["id"], "key": s.get("plan_key"), "title": s["title"], "assignee": s.get("assignee_agent_id"),
                            "summary": s.get("result_summary"), "result": s.get("result_json")})
            leaves = [s for s in subs if not self.tasks.children(s["id"])]
            final = "\n\n".join((s.get("result_summary") or "") for s in leaves).strip()
            rj: dict[str, Any] = {"subtasks": res, "final": final}
            if fin is not None:
                rj["integration"] = fin["result"]
                if len(fin.get("results") or []) > 1:  # task gốc nhiều repo: mỗi repo một nhánh tích hợp (§G)
                    rj["integrations"] = fin["results"]
            rj["outcome_level"] = root_outcome(subs)[0]  # A2: mức kết quả tất định → biểu tượng thẻ kết quả (task_report.owner_level)
            composed = compose_root(subs, open_extra=(fin or {}).get("open_extra"), need_extra=(fin or {}).get("need_extra"))
            capped = cap_summary(composed, self._summary_max())
            if capped != composed:  # bản gộp nguyên văn cho tài liệu báo cáo đầy đủ (task_report.root_full_text)
                rj[HUB_COMPOSED_KEY] = composed
            self.tasks.set_status(rid, "done", reason="mọi task con đã done",  # gộp Đã làm/Còn mở/Cần bạn của task con (+ nhánh tích hợp)
                                  result_summary=capped, result_json=rj)
            return
        blocked = [s for s in subs if s["status"] == "blocked"]
        if blocked and root["status"] != "blocked":
            mf = (blocked[0].get("workspace") or {}).get("merge_for") if isinstance(blocked[0].get("workspace"), dict) else None
            if mf:  # task merge (luồng D) bị chặn → nói rõ việc người phải làm
                ws = blocked[0]["workspace"]
                self.tasks.set_status(rid, "blocked", reason=f"task merge {blocked[0]['id']} (ghép việc của {mf} vào nhánh tích hợp) blocked: "
                                      f"{blocked[0].get('block_reason')} — ghép tay trong {ws.get('path')} rồi `cfharness task unblock {rid}`")
                return
            self.tasks.set_status(rid, "blocked", reason=f"task con {blocked[0]['id']} blocked: {blocked[0].get('block_reason')}")
        elif not blocked and root["status"] == "blocked":
            self.tasks.set_status(rid, "running", reason="task con hết blocked")

    def _on_lead(self, t: dict[str, Any], run: dict[str, Any]) -> None:
        oc = self._outcome(run)
        sig = run.get("task_signal") or {}
        if sig.get("op") == "block":
            self.tasks.set_status(t["id"], "blocked", reason=sig.get("reason") or "lead báo blocked", current_run_id=None)
            return
        if oc != "completed":
            if oc == "rate_limited":
                self._on_rate_limited(t, run, "triage")
                return
            if self._on_provider_failure(t, run, "triage"):
                return
            if oc in ("budget_exceeded", "cancelled"):
                self.tasks.set_status(t["id"], "blocked", reason=f"run lead {oc}", current_run_id=None)
                return
            return self._on_failure(t, run, oc, back_to="triage")
        members = self.teams.members(t["team_id"])
        lead = self.teams.lead(t["team_id"])
        # lead có thể đã tạo task con qua hub-self (task_create) thay vì trả kế hoạch
        existing = self.tasks.subtasks(t["id"])
        try:
            if existing and run.get("result_json") is None:
                subs = []
            else:
                subs = validate_plan(run.get("result_json"), members, lead=lead, max_subtasks=int(self.cfg("max_subtasks") or 0) or None)
        except PlanError as e:
            self.store.update_run(run["id"], {"status": "protocol_violation", "outcome": "protocol_violation", "error": f"kế hoạch không hợp lệ: {e}", "schema_valid": 0})
            self.hub.publish(make_event("run.protocol_violation", run["agent_id"], {"error": str(e)}, run_id=run["id"]))
            self.tasks.set_status(t["id"], "blocked", reason=f"lead trả kế hoạch không hợp lệ: {e}", current_run_id=None)
            return
        try:  # kiểm `repo` của MỌI subtask trước khi tạo task nào (không để kế hoạch tạo dở)
            wss = [self._subtask_workspace(t, s) for s in subs]
        except HubError as e:
            self.store.update_run(run["id"], {"status": "protocol_violation", "outcome": "protocol_violation", "error": f"kế hoạch không hợp lệ: {e.message}", "schema_valid": 0})
            self.hub.publish(make_event("run.protocol_violation", run["agent_id"], {"error": e.message}, run_id=run["id"]))
            self.tasks.set_status(t["id"], "blocked", reason=f"lead trả kế hoạch không hợp lệ: {e.message}", current_run_id=None)
            return
        ids: dict[str, str] = {}
        for s, sws in zip(subs, wss):
            child = self.tasks.create(
                {"team": t["team_id"], "title": s["title"], "body": s["body"], "assignee": s["assignee"], "role": s["role"],
                 "parents": [ids[p] for p in s["parents"]], "workspace": sws, "overrides": t.get("overrides"),
                 "priority": t.get("priority"), "origin_task_id": t["id"], "plan_key": s["key"], "decompose": False},
                created_by=f"agent:{run['agent_id']}",
            )
            ids[s["key"]] = child["id"]
        plan = run.get("result_json") or {}
        self.tasks.set_status(t["id"], "running", reason=f"lead tách thành {len(ids) or len(existing)} task con", current_run_id=None, decomposed=1,
                              consecutive_failures=0, rate_limit_hits=0, result_summary=(plan.get("summary") if isinstance(plan, dict) else None))
        self.tasks.publish("task.decomposed", self.tasks.row(t["id"]), {"subtasks": list(ids.values()) or [s["id"] for s in existing], "plan_summary": plan.get("summary") if isinstance(plan, dict) else None, "run_id": run["id"]},
                           agent_id=run["agent_id"])
        if not ids and not existing:
            self.tasks.set_status(t["id"], "blocked", reason="lead không tạo task con nào")
            return
        self._refresh_root({"origin_task_id": t["id"]})  # task con tạo qua hub-self có thể đã xong trước khi lead kết thúc

    def _subtask_workspace(self, t: dict[str, Any], s: dict[str, Any]) -> Any:
        """Workspace của task con theo kế hoạch lead = workspace task gốc (hoặc mặc định của team). Subtask `isolate: true`
        (PLAN_SCHEMA, §C docs/dev-notes/workspace-parallel.md) → ghi cờ `workspace.isolate = true` để luồng D tạo worktree riêng;
        bản thân cờ này không đổi cách chạy. Workspace không phải mapping có `kind` → bỏ qua cờ (không có repo để tách)."""
        from .integrate import strip_internal

        ws = strip_internal(t.get("workspace"))  # trạng thái tích hợp của task gốc không đi theo task con
        if s.get("repo"):
            base = ws if ws is not None else self.teams.policies(t.get("team_id")).workspace
            ws = self._subtask_repo_ws(base, str(s["repo"]))
        if not s.get("isolate"):
            return ws
        base = ws if ws is not None else self.teams.policies(t.get("team_id")).workspace
        if not isinstance(base, dict) or not base.get("kind"):
            return ws
        return {**base, "isolate": True}

    def _subtask_repo_ws(self, base: Any, repo: str) -> dict[str, Any]:
        """`repo` của subtask (§G đa repo): repo git NẰM TRONG workspace `dir` của task gốc (thư mục cha chứa nhiều repo) hoặc trong một
        `extra_write_roots` của nó — đường dẫn tương đối tính từ workspace. Lead không mở việc ở repo ngoài phạm vi task gốc."""
        from ..workspace import lock_git_root, validate_workspace

        if not isinstance(base, dict) or base.get("kind") != "dir" or not base.get("path") or base.get("worktree"):
            raise HubError(f"repo '{repo}': workspace của task gốc không phải thư mục — không chọn repo cho subtask được")
        root = os.path.realpath(os.path.expanduser(str(base["path"])))
        cand = os.path.realpath(os.path.join(root, os.path.expanduser(repo)))
        scopes = [root] + [os.path.realpath(os.path.expanduser(str(x))) for x in base.get("extra_write_roots") or []]
        if not any(cand == sc or cand.startswith(sc.rstrip(os.sep) + os.sep) for sc in scopes):
            raise HubError(f"repo '{repo}' nằm ngoài workspace của task gốc ({base['path']})")
        if not os.path.isdir(cand) or lock_git_root(cand) is None:
            raise HubError(f"repo '{repo}' không phải thư mục trong một repo git")
        validate_workspace(self.hub, {"kind": "dir", "path": cand}, f"repo '{repo}' của subtask")
        if cand == root:
            return dict(base)
        return {**{k: v for k, v in base.items() if k not in ("name", "isolate")}, "path": cand}

    def _lead_worktree(self, t: dict[str, Any], wt: Any) -> dict[str, Any]:
        """`worktree` của hub-self `task_create` (lead): chỉ trên repo của task gốc — `repo` bỏ trống = repo đó, khác repo → từ chối
        (lead không mở worktree ở repo ngoài phạm vi việc của mình). Đường dẫn/nhánh do `ensure_worktree_meta` kiểm như mọi worktree."""
        from ..workspace import git_root

        if not isinstance(wt, dict) or not str(wt.get("branch") or "").strip():
            raise HubError("worktree cần {branch, base?, path?}")
        ws = t.get("workspace") if isinstance(t.get("workspace"), dict) else None
        base = ws if ws is not None else self.teams.policies(t.get("team_id")).workspace if t.get("team_id") else None
        meta = (base or {}).get("worktree") if isinstance(base, dict) else None
        src = (meta or {}).get("repo") or (base or {}).get("path") if isinstance(base, dict) else None
        root = git_root(str(src)) if src else None
        if root is None:
            raise HubError("worktree: workspace của task gốc không phải repo git — không tạo worktree được")
        if wt.get("repo") and git_root(str(wt["repo"])) != root:
            raise HubError(f"worktree: repo phải là repo của task gốc ({root})")
        return {k: wt[k] for k in ("branch", "base", "path") if wt.get(k)} | {"repo": root}

    def _on_review(self, t: dict[str, Any], run: dict[str, Any]) -> None:
        oc = self._outcome(run)
        if oc != "completed":
            if oc == "rate_limited":  # trước đây rơi vào _on_failure → 2 lần là circuit open → task blocked oan
                self._on_rate_limited(t, run, "review")
                return
            if self._on_provider_failure(t, run, "review"):
                return
            if oc in ("budget_exceeded", "cancelled"):
                self.tasks.set_status(t["id"], "blocked", reason=f"run review {oc}", current_run_id=None)
                self._refresh_root(t)
                return
            return self._on_failure(t, run, oc, back_to="review")
        try:
            verdict, comment = validate_review(run.get("result_json"))
        except PlanError as e:
            self.store.update_run(run["id"], {"status": "protocol_violation", "outcome": "protocol_violation", "error": str(e), "schema_valid": 0})
            return self._on_failure(t, run, "protocol_violation", back_to="review")
        self.tasks.comment(t["id"], comment or verdict, author=f"agent:{run['agent_id']}", kind=f"review:{verdict}", run_id=run["id"])
        if verdict == "approve":
            self.tasks.set_status(t["id"], "done", reason=f"reviewer {run['agent_id']} approve", current_run_id=None, consecutive_failures=0, rate_limit_hits=0)
            self._after_done(t)
            return
        rounds = int(t.get("review_rounds") or 0) + 1
        worker_run = self.tasks.last_work_run(t["id"])
        if worker_run:
            self._signal_reject(worker_run, t, comment, run)
        maxr = self.teams.policies(t["team_id"]).max_review_rounds if t.get("team_id") else 3
        if rounds >= maxr:
            self.tasks.set_status(t["id"], "blocked", reason=f"reviewer yêu cầu sửa {rounds} lần (tối đa {maxr})", current_run_id=None, review_rounds=rounds)
            self._refresh_root(t)
            return
        self.tasks.set_status(t["id"], "ready", reason="reviewer yêu cầu sửa", current_run_id=None, review_rounds=rounds, consecutive_failures=0, rate_limit_hits=0)

    def _signal_reject(self, worker_run: dict[str, Any], t: dict[str, Any], comment: str, review_run: dict[str, Any]) -> None:
        """FR-TK-12: Signal `reject` cho worker (nguồn học)."""
        import json
        import uuid

        sid = "sg_" + uuid.uuid4().hex[:12]
        self.conn.execute(
            "INSERT INTO signals (id, agent_id, team_id, run_id, task_id, kind, source, evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, worker_run["agent_id"], t.get("team_id"), worker_run["id"], t["id"], "reject", "review",
             json.dumps({"comment": comment, "review_run_id": review_run["id"], "reviewer": review_run["agent_id"]}, ensure_ascii=False), now_iso()),
        )
        self.hub.publish(make_event("learning.signal", worker_run["agent_id"], {"signal_id": sid, "kind": "reject", "source": "review", "task_id": t["id"]}, run_id=worker_run["id"]))

    # ------------------------------------------------------------------ hub-self (FR-MS-08)
    def self_call(self, run_id: str, op: str, args: dict[str, Any]) -> dict[str, Any]:
        """Lời gọi tool hub-self của agent — ràng với `run_id` (biến môi trường do hub cấp). Chỉ thao tác task của chính run."""
        run = self.store.get_run(run_id)
        if run is None or run["status"] not in ("running", "queued"):
            raise HubError("run không đang chạy — tool hub-self chỉ dùng trong run đang chạy")
        tid = run.get("task_id")
        if not tid:
            raise HubError("run này không gắn task")
        t = self.tasks.row(tid)
        target = args.get("task_id")
        if target and target != tid and op not in ("task_show",):
            raise HubError(f"run {run_id} chỉ được thao tác task của mình ({tid}), không phải {target}")
        is_lead = bool(t.get("team_id")) and self.teams.lead(t["team_id"]) == run["agent_id"]
        author = f"agent:{run['agent_id']}"
        if op == "task_show":
            show_id = target or tid
            if show_id != tid:
                other = self.tasks.row(show_id)
                if other["id"] not in self.tasks.parents(tid) and other.get("origin_task_id") != tid and not is_lead:
                    raise HubError("chỉ xem được task của mình, task cha của nó, hoặc (lead) task con")
            g = self.tasks.get(show_id)
            from ..privacy import run_label, task_view

            if (run.get("provider") or "cloud") != "ollama" and not run_label(self.store, run):
                g = task_view(self.hub, g)  # PR5: run model cloud xem task mang nhãn local_only (task cha/con) → chỉ metadata
            keep = ("id", "title", "body", "status", "team_id", "assignee_agent_id", "parents", "children", "subtasks", "comments", "result_summary", "result_json")
            return {k: g.get(k) for k in keep}
        if op == "task_comment":
            return self.tasks.comment(tid, str(args.get("text") or ""), author=author, run_id=run_id)
        if op == "ask_human":
            # UX: câu hỏi có lựa chọn → điều phối viên (nếu có) → người. Task bị chặn khi run kết thúc; trả lời → bình luận + gỡ chặn
            if run.get("kind") not in ("task", "lead"):
                raise HubError(f"ask_human không dùng được trong run {run.get('kind')}")
            q = self.hub.questions.open(run, args.get("question"), args.get("options"), multi=bool(args.get("multi")),  # type: ignore[attr-defined]
                                        allow_free_text=args.get("allow_free_text") is not False, source="ask_tool", task_id=tid)
            self.store.update_run(run_id, {"task_signal": {"op": "block", "reason": f"waiting for an answer to question {q['id']}: {q['text'][:200]}",
                                                           "question_id": q["id"]}})
            who = "the coordinator (it may pass it to the human owner)" if q["routed_to"] == "manager" else "the human owner"
            return {"ok": True, "question_id": q["id"], "asked": who,
                    "note": "Question sent. End your turn now with a short summary of what you did so far; you will be resumed with the answer."}
        if op in ("task_complete", "task_request_review", "task_block"):
            if run.get("kind") not in ("task", "lead"):
                raise HubError(f"{op} không dùng được trong run {run.get('kind')}")
            if op == "task_block":
                reason = str(args.get("reason") or "").strip()
                if not reason:
                    raise HubError("task_block cần reason")
                sig = {"op": "block", "reason": reason}
            else:
                sig = {"op": "complete" if op == "task_complete" else "request_review", "summary": str(args.get("summary") or ""), "result": args.get("result")}
            self.store.update_run(run_id, {"task_signal": sig})
            self.tasks.publish("task.signal", t, {"op": sig["op"], "run_id": run_id, "summary": (sig.get("summary") or sig.get("reason") or "")[:300]}, agent_id=run["agent_id"])
            return {"ok": True, "task_id": tid, "recorded": sig["op"], "note": "Recorded. Now end your turn: your final message is the task report "
                    "(outcome line, then Đã làm / Còn mở / Cần bạn) — the owner reads it."}
        if op in ("task_create", "task_link", "team_roster"):
            if not is_lead:
                raise HubError(f"{op} chỉ dành cho lead của team")
            if op == "team_roster":
                return {"team": t["team_id"], "members": [{"agent_id": m["agent_id"], "role": m["role"], "agent_role": m.get("agent_role"), "description": m.get("agent_description")} for m in self.teams.members(t["team_id"])]}
            if op == "task_link":
                return self.tasks.link(str(args.get("parent_id")), str(args.get("child_id")))
            parents = list(args.get("parents") or [])
            for p in parents:
                pt = self.tasks.row(p)
                if pt.get("origin_task_id") != tid:
                    raise HubError(f"parent {p} không phải task con của {tid}")
            isolate = args.get("isolate")
            if isolate is not None and not isinstance(isolate, bool):
                raise HubError("isolate phải là true/false")
            repo = args.get("repo")
            if repo is not None and not isinstance(repo, str):
                raise HubError("repo phải là chuỗi đường dẫn")
            data = {"team": t["team_id"], "title": args.get("title"), "body": args.get("body") or "", "assignee": args.get("assignee"),
                    "role": args.get("role"), "parents": parents,
                    "workspace": self._subtask_workspace(t, {"isolate": bool(isolate), "repo": (repo or "").strip() or None}),
                    "overrides": t.get("overrides"), "origin_task_id": tid, "decompose": False}
            if args.get("worktree") is not None:
                data["worktree"] = self._lead_worktree(t, args["worktree"])
            child = self.tasks.create(data, created_by=author)
            return {"task_id": child["id"], "status": child["status"], "warnings": child.get("warnings") or []}
        raise HubError(f"tool hub-self không hỗ trợ: {op}")
