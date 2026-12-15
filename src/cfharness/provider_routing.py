"""Định tuyến việc nền sang model local (Ollama) — plan-local-models §4.1–4.2, PR4 (`hub.routing`).

Việc nền "kỹ thuật" là lời gọi model một lượt (`AgentRuntime.oneshot`) hoặc run kỹ thuật của hub — không phải việc người giao:
`graph_extract`, `graph_mirror`, `eval_judge`, `curator` (gộp liên agent `curation/llm.py` + pha 2), `review` (chỉ đường DIGEST).

MỘT chỗ quyết định: `route(kind, agent, source_run…)` → `Route(provider cloud|ollama|skip, reason)`. PR5 (nhãn dính + `egress_ok`) móc vào
đây: mọi nội dung của nguồn `local_only` chỉ đi local hoặc bị bỏ lượt — không bao giờ cloud.

Cấu hình (dưới `runtime.ollama`, ∈ `integrity.SECURITY_KEYS`, `config.set` HUMAN_ONLY):
- `jobs.<kind>`: `auto` (local khi Ollama khoẻ + ngoài giờ cao điểm; còn lại cloud) | `local` (local kể cả giờ cao điểm; Ollama không dùng
  được → chờ như P2 rồi cloud) | `cloud` (như trước PR4). Mặc định: graph_extract/graph_mirror/eval_judge/curator `auto`, review `cloud`.
  Chỉ có hiệu lực khi `runtime.ollama.enabled` — tắt thì mọi việc nền như cũ (cloud), trừ nguồn `local_only` (bỏ lượt).
- `peak_hours`: ["HH:MM-HH:MM", …] giờ máy (qua nửa đêm được) — việc `auto` chạy cloud (model nhỏ của việc đó, mặc định haiku).
- `quota_invert` (mặc định bật): cloud bị khoá hạn mức (cổng rate limit của tài khoản đang dùng — `dispatcher.gate_peek`, không có bộ
  phát hiện mới) → đảo chiều: việc nền `auto|local` chạy local; task (P1) của agent trong `quota_invert_agents` (người chọn — agent đã
  qualify) chạy local thay vì chờ cổng mở.
- `p2_max_wait_s` (21600 = 6 h): việc nền chờ slot local tối đa chừng này rồi chạy cloud; nguồn `local_only` → bỏ lượt + ghi lý do.
- `p2_max_runtime_s` (600): trần thời gian của việc nền trên local.

Không bao giờ local: điều phối viên, lead, eval gate (run golden), guard second opinion, review dạng fork/resume (session đã ghim
provider — không resume chéo backend). Những việc đó không gọi `route`.

Hàng đợi slot local (§4.2): P0 = run `local_only`/run người giao (chờ, không tràn), P1 = run của task (tràn — PR3 `busy_overflow_s`),
P2 = việc nền (đây). P2 chỉ lấy slot khi KHÔNG có P0/P1 nào đang chờ Ollama (run ollama không-P2 trong hàng đợi `RunManager`, hoặc task
`wait_reason=provider_busy|external_busy`) và tổng run ollama đang chạy + lời gọi local đang chạy < `max_concurrent`. Không ngắt run đang
chạy. Lời gọi local đang chạy được tính vào trần của `RunManager.tick`/`capacity_left` (một slot Ollama dùng chung).

Cầu dao nửa mở (PR3): việc P2 đang chờ được ưu tiên làm "lượt thử" (run P0/P1 tạm giữ khi có P2 chờ) — không đem việc người giao ra thử.

Số đo (`hub_state providers.jobs`): theo loại việc — số lượt local/cloud/bỏ, JSON hợp lệ/không hợp lệ (lượt local), lý do bỏ gần nhất.
JSON local không hợp lệ (không phải object / sai schema) = lượt hỏng (người gọi giữ ngữ nghĩa thử lại sẵn có), không làm sập.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .aiotasks import spawn
from .events import iso
from .providers import FAIL_PROVIDER_UNAVAILABLE, LOCAL_ONLY, ollama_cfg, run_provider

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("cfharness.provider_routing")

JOB_KINDS = ("graph_extract", "graph_mirror", "eval_judge", "curator", "review")
JOB_MODES = ("auto", "local", "cloud")
DEFAULT_JOBS = {"graph_extract": "auto", "graph_mirror": "auto", "eval_judge": "auto", "curator": "auto", "review": "cloud"}
# không bao giờ đi qua route() (luôn cloud / provider ghim) — chỉ để tài liệu + test
NEVER_LOCAL = ("manager", "lead", "eval_gate", "guard_second_opinion", "review_fork")
P2 = "p2"
STATS_KEY = "providers.jobs"
DEFAULT_P2_MAX_WAIT_S = 21600.0
DEFAULT_P2_MAX_RUNTIME_S = 600.0
POLL_S = 1.0
P2_WAIT_CODE = "p2_wait"


@dataclass(frozen=True)
class Route:
    """Quyết định định tuyến của một việc nền. `provider` = cloud | ollama | skip. `model` = tag Ollama khi local (None = model của việc)."""

    provider: str
    reason: str
    model: str | None = None
    local_only: bool = False

    @property
    def local(self) -> bool:
        return self.provider == "ollama"

    @property
    def skip(self) -> bool:
        return self.provider == "skip"


# ---------------------------------------------------------------------------- cấu hình (hàm thuần)
def parse_window(s: Any) -> tuple[int, int] | None:
    """"HH:MM-HH:MM" → (phút bắt đầu, phút kết thúc) trong ngày; sai → None."""
    try:
        a, b = str(s).split("-", 1)
        ha, ma = (int(x) for x in a.strip().split(":", 1))
        hb, mb = (int(x) for x in b.strip().split(":", 1))
    except (ValueError, TypeError):
        return None
    if not (0 <= ha <= 23 and 0 <= ma <= 59 and 0 <= hb <= 24 and 0 <= mb <= 59) or (hb == 24 and mb):
        return None
    return ha * 60 + ma, hb * 60 + mb


def in_windows(windows: Any, now: datetime) -> bool:
    """Giờ máy `now` có nằm trong một khung "HH:MM-HH:MM" nào không (khung qua nửa đêm: 22:00-06:00)."""
    m = now.hour * 60 + now.minute
    for w in windows or []:
        p = parse_window(w)
        if p is None:
            continue
        a, b = p
        if a == b:
            continue
        if (a < b and a <= m < b) or (a > b and (m >= a or m < b)):
            return True
    return False


def validate_jobs(v: Any) -> str | None:
    if not isinstance(v, dict):
        return "runtime.ollama.jobs phải là mapping {loại việc: auto|local|cloud}"
    for k, m in v.items():
        if k not in JOB_KINDS:
            return f"runtime.ollama.jobs: loại việc '{k}' không có (có: {', '.join(JOB_KINDS)})"
        if m not in JOB_MODES:
            return f"runtime.ollama.jobs.{k} phải là {'|'.join(JOB_MODES)}"
    return None


def validate_peak(v: Any) -> str | None:
    if not isinstance(v, list) or not all(isinstance(x, str) and parse_window(x) for x in v):
        return 'runtime.ollama.peak_hours phải là danh sách khung giờ "HH:MM-HH:MM" (giờ máy), vd ["09:00-18:00"]'
    return None


# ---------------------------------------------------------------------------- dịch vụ
class ProviderRouting:
    """`hub.routing`. `clock` (datetime giờ máy) thay được cho test giờ cao điểm."""

    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self.clock: Any = lambda: datetime.now().astimezone()
        self.poll_s = POLL_S
        self._active: dict[str, str] = {}  # token lời gọi local đang chạy → loại việc
        self._waiters = 0  # lời gọi P2 đang chờ slot
        self._cond: asyncio.Condition | None = None
        self._cond_loop: Any = None
        hub.bus.add_listener(self._on_bus)

    def _on_bus(self, ev: Any) -> None:
        """Run kết thúc (event chính thức của hub) → slot Ollama có thể vừa trống: đánh thức lời gọi P2 đang chờ."""
        if self._waiters and getattr(ev, "source", None) == "hub" and getattr(ev, "type", "") in ("run.completed", "run.failed", "run.cancelled"):
            self.wake()

    # -- cấu hình
    def cfg(self) -> dict[str, Any]:
        return ollama_cfg(self.hub.config)

    def enabled(self) -> bool:
        return bool(self.cfg().get("enabled"))

    def mode(self, kind: str) -> str:
        jobs = self.cfg().get("jobs")
        m = (jobs or {}).get(kind) if isinstance(jobs, dict) else None
        return m if m in JOB_MODES else DEFAULT_JOBS.get(kind, "cloud")

    def _num(self, key: str, default: float) -> float:
        try:
            v = self.cfg().get(key)
            return max(0.0, float(default if v is None else v))
        except (TypeError, ValueError):
            return default

    def p2_max_wait_s(self) -> float:
        return self._num("p2_max_wait_s", DEFAULT_P2_MAX_WAIT_S)

    def p2_max_runtime_s(self) -> float:
        return self._num("p2_max_runtime_s", DEFAULT_P2_MAX_RUNTIME_S) or DEFAULT_P2_MAX_RUNTIME_S

    def in_peak(self) -> bool:
        return in_windows(self.cfg().get("peak_hours") or [], self.clock())

    def quota_locked(self) -> bool:
        """Cloud bị khoá hạn mức: cổng rate limit của tài khoản Claude đang dùng đang đóng (trạng thái dispatcher đã theo dõi)."""
        disp = getattr(self.hub, "dispatcher", None)
        try:
            return disp is not None and disp.gate_peek() is not None
        except Exception:  # fail-closed: không đọc được cổng → coi như cloud mở (giữ hành vi cũ)
            log.debug("không đọc được cổng rate limit", exc_info=True)
            return False

    def local_tag(self) -> str | None:
        """Model của việc nền trên local: `small_model` (nếu đặt) hay `model`."""
        from .errors import HubError
        from .providers import ollama_model

        c = self.cfg()
        try:
            return ollama_model(c.get("small_model") or c.get("model"), self.hub.config)
        except HubError:
            return None

    def unusable(self, priority: str | None = P2) -> str | None:
        """fail_code khi Ollama chắc chắn không dùng được lúc này (cầu dao / health còn mới); None = dùng được hoặc chưa biết."""
        fb = getattr(self.hub, "fallback", None)
        if fb is None:
            return None
        try:
            return fb.ollama_unavailable(self.local_tag(), priority=priority)
        except Exception:  # fail-closed: coi như không dùng được → việc nền ở cloud / bỏ lượt (local_only)
            log.debug("không xác định được trạng thái Ollama", exc_info=True)
            return FAIL_PROVIDER_UNAVAILABLE

    # -- nhãn local_only của nguồn
    def source_local_only(self, *, agent: dict[str, Any] | None = None, agent_ids: list[str] | None = None,
                          source_run: dict[str, Any] | None = None, session_id: str | None = None) -> bool:
        """Nguồn của việc có nhãn dính local_only (PR5): agent (một trong cụm curator là đủ), run nguồn + chuỗi cha + task + team +
        workspace, session — qua `privacy.effective_reasons` + cổng `egress_ok(nhãn, cloud_model)`. Chỗ duy nhất việc nền hỏi."""
        from .privacy import LOCAL_ONLY, SINK_CLOUD_MODEL, effective_reasons, egress_ok, run_label

        store = self.hub.store
        agents = [agent] if agent else []
        for aid in agent_ids or []:
            a = store.get_agent(aid)
            if a:
                agents.append(a)
        lbl = None
        if any(a.get("data_policy") for a in agents if a):
            lbl = LOCAL_ONLY
        elif source_run is not None and run_label(store, source_run):
            lbl = LOCAL_ONLY
        else:
            src = source_run or {}
            if effective_reasons(self.hub, None, run_opts=src.get("run_opts"), team_id=src.get("team_id"), task_id=src.get("task_id"),
                                 cwd=src.get("cwd"), session_id=session_id or src.get("session_id"), parent_run_id=src.get("parent_run_id")):
                lbl = LOCAL_ONLY
        return not egress_ok(lbl, SINK_CLOUD_MODEL)

    # -- MỘT chỗ quyết định
    def route(self, kind: str, *, agent: dict[str, Any] | None = None, agent_ids: list[str] | None = None,
              source_run: dict[str, Any] | None = None, session_id: str | None = None, labelled: bool = False) -> Route:
        """Provider cho một việc nền. Nguồn local_only → local hoặc bỏ lượt, KHÔNG BAO GIỜ cloud."""
        # `labelled` (PR5): người gọi đã biết nội dung mang nhãn (mục memory/skill có nhãn) — như nguồn local_only
        lo = labelled or self.source_local_only(agent=agent, agent_ids=agent_ids, source_run=source_run, session_id=session_id)
        # Studio (portal) không có addon AI cloud (ai.claude / ai.byok) → việc nền cũng như local_only: local hoặc bỏ lượt, không cloud
        # (review S6b: `submit_gate` chỉ chặn run; việc một lượt đi thẳng `runtime.oneshot`)
        lo = lo or not cloud_ok(self.hub)
        if kind not in JOB_KINDS:
            return Route("skip", "not_routable", local_only=True) if lo else Route("cloud", "not_routable")
        on = self.enabled()
        tag = self.local_tag() if on else None
        # PR7: tuyến local của loại việc này đang bị tạm ngưng (qualify / giám sát tự động) → cloud; local_only → bỏ lượt
        paused = self.paused(kind) if on and tag is not None else None
        if lo:
            if not on or tag is None:
                return Route("skip", "local_only_no_local", local_only=True)
            if paused is not None:
                return Route("skip", "route_paused", local_only=True)
            return Route("ollama", "local_only", tag, local_only=True)
        if not on or tag is None:
            return Route("cloud", "local_off")
        if paused is not None:
            return Route("cloud", "route_paused")
        mode = self.mode(kind)
        if mode == "cloud":
            return Route("cloud", "job_cloud")
        if self.cfg().get("quota_invert", True) and self.quota_locked():
            return Route("ollama", "quota_inverted", tag)
        if mode == "auto":
            if self.unusable() is not None:
                return Route("cloud", "provider_down")
            if self.in_peak():
                return Route("cloud", "peak")
            return Route("ollama", "auto", tag)
        return Route("ollama", "local", tag)

    def paused(self, kind: str) -> dict[str, Any] | None:
        """Cờ tạm ngưng tuyến local của PR7 (`provider_qualify.route_paused`) cho `kind`; lỗi đọc → coi như đang ngưng (an toàn: về cloud)."""
        try:
            from .provider_qualify import route_paused

            return route_paused(self.hub, kind)
        except Exception:  # fail-closed: không đọc được cờ → không chọn local cho lượt này
            log.warning("không đọc được cờ tạm ngưng tuyến local (%s)", kind, exc_info=True)
            return {"route": kind, "code": "unreadable"}

    # -- P1: đảo chiều khi cloud bị khoá hạn mức
    def invert_task(self, agent_id: str) -> bool:
        """Task (P1) của agent người đã chọn (`quota_invert_agents`) chạy local khi cổng hạn mức cloud đang đóng và Ollama dùng được."""
        c = self.cfg()
        if not c.get("enabled") or not c.get("quota_invert", True):
            return False
        allow = c.get("quota_invert_agents") or []
        if not isinstance(allow, list) or agent_id not in allow:
            return False
        if not self.quota_locked():
            return False
        if self.paused("work") is not None:  # PR7: tuyến `work` đang ngưng → không đảo chiều task sang local
            return False
        return self.unusable(priority="p1") is None

    # -- hàng đợi slot (P2)
    def active_local(self) -> int:
        """Số lời gọi local (P2) đang chạy — `RunManager` cộng vào số run ollama đang chạy khi so `max_concurrent`."""
        return len(self._active)

    def p2_waiting(self) -> bool:
        """Có việc P2 đang chờ slot local (lời gọi hoặc run P2 trong hàng đợi) — cầu dao nửa mở dành lượt thử cho P2."""
        if self._waiters:
            return True
        rm = self.hub.runs
        for rid in list(rm.queue):
            r = self.hub.store.get_run(rid)
            if r is not None and r["status"] == "queued" and run_provider(r) == "ollama" and is_p2(r):
                return True
        return False

    def p01_waiting(self, queue: list[str] | None = None) -> bool:
        """P0/P1 đang chờ Ollama: run ollama không-P2 trong hàng đợi, hoặc task chờ slot (`provider_busy|external_busy`).
        `queue` = ảnh chụp hàng đợi (RunManager.tick chụp trước vòng lặp, tính lười); None = hàng đợi hiện tại."""
        rm = self.hub.runs
        for rid in list(rm.queue if queue is None else queue):
            r = self.hub.store.get_run(rid)
            if r is not None and r["status"] == "queued" and run_provider(r) == "ollama" and not is_p2(r):
                return True
        row = self.hub.store.conn.execute(
            "SELECT 1 FROM tasks WHERE wait_reason IN ('provider_busy','external_busy') AND current_run_id IS NULL AND deleted_at IS NULL "
            "AND status IN ('ready','triage','review') LIMIT 1").fetchone()
        return row is not None

    def _limit(self) -> int:
        try:
            return max(1, int(self.cfg().get("max_concurrent") or 1))
        except (TypeError, ValueError):
            return 1

    def slot_free(self) -> bool:
        rm = self.hub.runs
        running = sum(1 for a in rm.active.values() if a.provider == "ollama")
        if running + len(self._active) >= self._limit():
            return False
        return not self.p01_waiting()

    def _condition(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._cond is None or self._cond_loop is not loop:  # Condition gắn với event loop đầu tiên dùng nó
            self._cond, self._cond_loop = asyncio.Condition(), loop
        return self._cond

    def wake(self) -> None:
        """Slot có thể vừa trống (run kết thúc / lời gọi local xong) → đánh thức lời gọi P2 đang chờ."""
        cond = self._cond
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if cond is None or self._cond_loop is not loop:
            return

        async def _n() -> None:
            async with cond:
                cond.notify_all()

        spawn(_n(), name="routing-wake")

    async def _acquire(self, max_wait_s: float) -> tuple[str | None, str]:
        """Chờ slot local cho một lời gọi P2. → (token, lý do) — token None = không có slot trong hạn chờ (lý do: busy|provider_down)."""
        deadline = time.monotonic() + max_wait_s
        reason = "busy"
        self._waiters += 1
        try:
            cond = self._condition()
            while True:
                down = self.unusable(priority=P2)
                if down is None and self.slot_free():
                    token = "os_" + uuid.uuid4().hex[:12]
                    self._active[token] = "p2"
                    fb = getattr(self.hub, "fallback", None)
                    if fb is not None:
                        fb.claimed(token)  # cầu dao nửa mở → lời gọi này là lượt thử
                    return token, "ok"
                reason = "provider_down" if down else "busy"
                left = deadline - time.monotonic()
                if left <= 0:
                    return None, reason
                async with cond:
                    try:
                        await asyncio.wait_for(cond.wait(), min(self.poll_s, left))
                    except asyncio.TimeoutError:
                        pass
        finally:
            self._waiters -= 1

    def _release(self, token: str) -> None:
        if self._active.pop(token, None) is None:
            return
        self.wake()
        try:
            asyncio.get_running_loop().call_soon(self._tick_runs)
        except RuntimeError:
            self._tick_runs()

    def _tick_runs(self) -> None:
        try:
            self.hub.runs.tick()
            disp = getattr(self.hub, "dispatcher", None)
            if disp is not None:
                disp.kick()
        except Exception:  # best-effort: vòng tick định kỳ sẽ xét lại
            log.debug("không đánh thức hàng đợi sau lời gọi local", exc_info=True)

    # -- lời gọi một lượt đã định tuyến
    async def oneshot(self, kind: str, runtime: Any, req: Any, *, agent: dict[str, Any] | None = None, agent_ids: list[str] | None = None,
                      source_run: dict[str, Any] | None = None, session_id: str | None = None,
                      max_wait_s: float | None = None, labelled: bool = False) -> tuple[Any, Route]:
        """Gọi `runtime.oneshot(req)` theo định tuyến. → (OneShotResult | None, Route). None = bỏ lượt (Route.skip, lý do trong
        `reason`) — người gọi coi như lượt không chạy (không tiến con trỏ). Lượt local: env provider, model local, không trần tiền,
        trần thời gian `p2_max_runtime_s`, kiểm JSON theo schema (không hợp lệ → `ok=False`)."""
        r = self.route(kind, agent=agent, agent_ids=agent_ids, source_run=source_run, session_id=session_id, labelled=labelled)
        if r.skip:
            self._stat(kind, "skipped", reason=r.reason)
            return None, r
        if not r.local:
            if r.reason != "local_off":  # model local tắt: như trước PR4, không ghi số đo
                self._stat(kind, "cloud", reason=r.reason)
            return await runtime.oneshot(req), r
        wait = self.p2_max_wait_s() if max_wait_s is None else max(0.0, float(max_wait_s))
        token, why = await self._acquire(wait)
        if token is None:
            if r.local_only:
                reason = f"local_only_{why}"
                self._stat(kind, "skipped", reason=reason)
                return None, Route("skip", reason, local_only=True)
            self._stat(kind, "cloud", reason=f"{P2_WAIT_CODE}:{why}")
            return await runtime.oneshot(req), Route("cloud", f"{P2_WAIT_CODE}:{why}")
        try:
            lreq = self.local_request(req, r)
            res = await runtime.oneshot(lreq)
        finally:
            self._release(token)
        if getattr(res, "provider", "ollama") != "ollama":
            res = replace(res, provider="ollama")  # runtime giả/cũ không điền provider — dòng `runs` phải ghi đúng backend
        res = self.check_local(kind, res, getattr(req, "schema", None))
        self._record_breaker(token, res)
        return res, r

    def local_request(self, req: Any, r: Route) -> Any:
        from .providers import spec_for

        spec = spec_for(self.hub.config, "ollama", r.model)
        return replace(req, provider="ollama", provider_env=spec.env(), model=spec.model or r.model, budget_usd=None,
                       timeout_s=self.p2_max_runtime_s())

    def check_local(self, kind: str, res: Any, schema: dict[str, Any] | None) -> Any:
        """Đếm JSON hợp lệ của lượt local; output không phải object / sai schema → lượt hỏng (ok=False), không ném lỗi."""
        raw = getattr(res, "raw", None) or {}
        answered = bool(raw) and not raw.get("is_error")
        if not answered:
            self._stat(kind, "local", reason="no_answer")
            return res
        out = getattr(res, "output", None)
        problem = None
        if not getattr(res, "ok", False) or not isinstance(out, dict):
            problem = "không phải JSON object"
        elif schema:
            problem = schema_problem(out, schema)
        if problem is None:
            self._stat(kind, "local", json_ok=True)
            return res
        self._stat(kind, "local", json_ok=False)
        log.info("việc nền %s trên local trả JSON không hợp lệ: %s", kind, problem[:120])
        return replace(res, ok=False, output=None, error=f"model local trả JSON không hợp lệ: {problem}"[:300])

    def _record_breaker(self, token: str, res: Any) -> None:
        fb = getattr(self.hub, "fallback", None)
        if fb is None:
            return
        try:
            from .claude_adapter import classify_fail_code

            raw = getattr(res, "raw", None) or {}
            # tiến trình không chạy được / hết giờ (không có result) chỉ tính lỗi provider khi chữ lỗi nhận ra được; còn lại trung tính
            code = classify_fail_code(raw, None, 0, getattr(res, "error", "")) if (raw.get("is_error") or not raw) else None
            outcome = "completed" if raw and not raw.get("is_error") else "failed"
            fb.record_oneshot({"id": token, "fail_code": code, "outcome": outcome, "num_turns": 1 if raw else 0})
        except Exception:  # best-effort: cầu dao chỉ là tối ưu, lỗi ghi không làm hỏng việc nền
            log.debug("không ghi được lượt local vào cầu dao", exc_info=True)

    # -- số đo
    def _stat(self, kind: str, what: str, *, json_ok: bool | None = None, reason: str | None = None) -> None:
        try:
            st = self.hub.store.state_get(STATS_KEY) or {}
            if not isinstance(st, dict):
                st = {}
            k = dict(st.get(kind) or {})
            k[what] = int(k.get(what) or 0) + 1
            if json_ok is True:
                k["json_ok"] = int(k.get("json_ok") or 0) + 1
            elif json_ok is False:
                k["json_bad"] = int(k.get("json_bad") or 0) + 1
            if what == "skipped" and reason:
                k["last_skip"] = {"reason": reason[:60], "at": iso()}
            elif reason:
                k["last_reason"] = reason[:60]
            k["updated_at"] = iso()
            st[kind] = k
            st.setdefault("since", iso())
            self.hub.store.state_set(STATS_KEY, st)
        except Exception:  # best-effort: số đo không làm hỏng việc nền
            log.debug("không ghi được số đo việc nền", exc_info=True)

    def stats(self) -> dict[str, Any]:
        st = self.hub.store.state_get(STATS_KEY) or {}
        return dict(st) if isinstance(st, dict) else {}

    def record_skip(self, kind: str, reason: str) -> None:
        self._stat(kind, "skipped", reason=reason)

    def record_route(self, kind: str, r: Route) -> None:
        """Số đo cho việc nền chạy bằng RUN (review digest, curator pha 2): lượt cloud/local/bỏ theo quyết định."""
        if r.reason == "local_off":
            return
        self._stat(kind, "skipped" if r.skip else ("local" if r.local else "cloud"), reason=r.reason)

    # -- run P2 trong hàng đợi (curator pha 2, review digest local): chờ quá hạn → cloud / bỏ lượt
    def sweep_p2(self) -> list[str]:
        rm = self.hub.runs
        fb = getattr(self.hub, "fallback", None)
        if rm.shutting_down or rm.quiesced or rm.estop.get("on") or rm.frozen or fb is None:
            return []
        out: list[str] = []
        max_wait = self.p2_max_wait_s()
        now = datetime.now().astimezone()
        for rid in list(rm.queue):
            run = self.hub.store.get_run(rid)
            if run is None or run["status"] != "queued" or run_provider(run) != "ollama" or not is_p2(run) or run.get("continued_in_run_id"):
                continue
            try:
                queued = datetime.fromisoformat(str(run.get("queued_at")).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                continue
            if (now - queued).total_seconds() < max_wait:
                continue
            agent = self.hub.store.get_agent(run["agent_id"]) or {}
            kind = str((run.get("run_opts") or {}).get("job_kind") or run.get("kind") or "")
            if fb.local_only(agent=agent, run_opts=run.get("run_opts"), parent_run_id=run.get("parent_run_id"), task_id=run.get("task_id")):
                self._drop_queued(rid)
                rm._finish_without_start(rid, run["agent_id"], "cancelled", "việc nền local_only chờ slot model local quá hạn — bỏ lượt")
                self.record_skip(kind, "local_only_wait")
                continue
            if run.get("resumed_from_session") or fb.cloud_block(run["agent_id"], run.get("team_id")):
                continue
            nr = fb._resubmit(run, run.get("prompt") or "", P2_WAIT_CODE)
            if nr is None:
                continue
            self._drop_queued(rid)
            self.hub.store.update_run(rid, {"continued_in_run_id": nr["id"]})
            rm._finish_without_start(rid, run["agent_id"], "cancelled", f"việc nền chờ slot model local quá hạn — chuyển sang cloud ở run {nr['id']}")
            self._stat(kind, "cloud", reason=P2_WAIT_CODE)
            out.append(nr["id"])
        return out

    def _drop_queued(self, rid: str) -> None:
        rm = self.hub.runs
        try:
            rm.queue.remove(rid)
        except ValueError:
            pass
        rm.queue_wait.pop(rid, None)


def cloud_ok(hub: Any) -> bool:
    """Hub được gọi model cloud không (addon Studio `ai.claude`/`ai.byok` — `studio.entitlements.cloud_allowed`; ngoài chế độ portal luôn
    True). Lỗi đọc → False (fail-closed: không cloud)."""
    try:
        from .studio.entitlements import cloud_allowed

        return bool(cloud_allowed(hub))
    except Exception:  # fail-closed: không đọc được addon → không gọi cloud
        log.debug("không đọc được addon AI cloud", exc_info=True)
        return False


class _CloudAuthBlocked(Exception):
    """Lượt cloud của việc nền khi `auth_block` đang bật — `routed_oneshot` bắt và bỏ lượt (không spawn `claude`)."""


class _CloudGate:
    """Bọc runtime của việc nền: lượt CLOUD (req.provider == "cloud") không chạy khi `claude` chưa đăng nhập (`RunManager.auth_block`)
    — cùng cổng với `RunManager.submit` cho run (plan-reply-ux D2). Lượt local (Ollama) không cần tài khoản → đi thẳng."""

    def __init__(self, hub: Any, runtime: Any) -> None:
        self.hub, self.runtime = hub, runtime

    def __getattr__(self, name: str) -> Any:
        return getattr(self.runtime, name)

    async def oneshot(self, req: Any) -> Any:
        cloud = (getattr(req, "provider", None) or "cloud") == "cloud"
        runs = getattr(self.hub, "runs", None)
        if cloud and runs is not None and getattr(runs, "auth_block", None):
            raise _CloudAuthBlocked()
        res = await self.runtime.oneshot(req)
        if cloud and runs is not None and res is not None and not getattr(res, "ok", True):
            note = getattr(runs, "note_auth_failure", None)  # lỗi đăng nhập của lượt một-lần cũng dựng auth_block như run
            if note is not None:
                await note(str(getattr(res, "error", "") or ""), run_id=None)  # kiểm lại bằng runtime chính của hub (`claude auth status`)
        return res


async def routed_oneshot(hub: Any, kind: str, runtime: Any, req: Any, **kw: Any) -> tuple[Any, Route]:
    """Điểm gọi DUY NHẤT của việc nền một lượt (graph_extract, graph_mirror, eval_judge, curator): định tuyến qua `hub.routing`
    (không có — hub tối giản trong test — thì gọi thẳng như trước PR4).

    plan-reply-ux D2: loại việc đang bị ngắt mạch (`hub.kind_breaker`) → bỏ lượt `kind_paused`; lượt cloud khi `claude` chưa đăng nhập
    → bỏ lượt `auth_block`; lượt hỏng được đếm cho cầu dao theo loại; lỗi đăng nhập dựng `auth_block`."""
    from .kind_breaker import record as _kind_record

    kb = getattr(hub, "kind_breaker", None)
    if kb is not None and kb.paused(kind):
        return None, Route("skip", "kind_paused")
    gated = _CloudGate(hub, runtime)
    try:
        routing = getattr(hub, "routing", None)
        if routing is None:
            if kw.get("labelled"):  # PR5: nội dung có nhãn không bao giờ cloud — không có bộ định tuyến thì bỏ lượt
                return None, Route("skip", "local_only_no_routing", local_only=True)
            if not cloud_ok(hub):
                return None, Route("skip", "no_cloud_ai", local_only=True)
            res, route = await gated.oneshot(req), Route("cloud", "no_routing")
        else:
            res, route = await routing.oneshot(kind, gated, req, **kw)
    except _CloudAuthBlocked:
        return None, Route("skip", "auth_block")
    if res is not None and not getattr(res, "ok", True) and (getattr(res, "provider", None) or "cloud") == "cloud":
        _kind_record(hub, kind, "failed", getattr(res, "error", "") or "")  # lượt local hỏng: cầu dao Ollama riêng (provider_fallback)
    return res, route


def is_p2(run: dict[str, Any] | None) -> bool:
    return ((run or {}).get("run_opts") or {}).get("priority") == P2


def schema_problem(data: Any, schema: dict[str, Any]) -> str | None:
    """Lỗi đầu tiên khi `data` không khớp JSON schema; None = khớp (thiếu thư viện jsonschema → chỉ kiểm là object)."""
    try:
        import jsonschema
    except ImportError:  # pragma: no cover — jsonschema là phụ thuộc gián tiếp; thiếu thì chỉ kiểm kiểu object
        return None if isinstance(data, dict) else "không phải object"
    try:
        err = next(iter(jsonschema.validators.validator_for(schema)(schema).iter_errors(data)), None)
    except Exception as e:  # fail-closed: schema hỏng → coi output là không hợp lệ (lượt hỏng, không làm sập)
        return f"schema lỗi: {type(e).__name__}"
    return None if err is None else str(err.message)[:200]


def attach(hub: "Hub") -> None:
    hub.routing = ProviderRouting(hub)  # type: ignore[attr-defined]


__all__ = ["ProviderRouting", "Route", "attach", "JOB_KINDS", "JOB_MODES", "DEFAULT_JOBS", "STATS_KEY", "is_p2", "schema_problem",
           "in_windows", "parse_window", "routed_oneshot", "validate_jobs", "validate_peak"]
