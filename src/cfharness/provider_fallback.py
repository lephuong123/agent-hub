"""Fallback tự động model local (Ollama) → cloud + cầu dao provider (`hub.fallback`) — plan-local-models §4.3, PR3.

Chủ repo chốt Q4: run KHÔNG `local_only` được tự chuyển sang cloud khi Ollama không dùng được (`runtime.ollama.fallback`, mặc định bật).
Bất biến (AGENTS.md "Model local (Ollama)"):
- Fallback LUÔN mở session MỚI (không bao giờ resume chéo backend — khối thinking có chữ ký Anthropic, session local không mang sang cloud).
- Không bao giờ với nhãn `local_only` (run, agent, session, run cha, task/task gốc có run local_only) → chờ (`provider_down`).
- Run fallback đi qua ĐỦ cổng cloud của `RunManager.submit` (ESTOP, `auth_block`, ngân sách ngày + `reserved_budget`, quản trị máy) và cổng
  rate limit của dispatcher, cộng trần riêng `runtime.ollama.fallback_usd_per_day`. Cloud đang bị chặn (rate limit / chưa đăng nhập /
  hết ngân sách) → CHỜ, không fallback (wait_reason `rate_limit_reset|auth|budget`).
- Mọi đường tạo run fallback đi qua `RunManager.submit(..., fallback={...})` (đánh dấu `run_opts.fallback_from="ollama"` +
  `fallback_code`); chuỗi retry của run đã fallback ở lại cloud (chống dao động — `sticky`).

Điểm fallback:
- (a) lúc giải provider trong `submit` (`at_submit`): session mới + Ollama down/thiếu model (health) hoặc cầu dao mở → cloud;
- (b) hỏng lúc spawn / trước tool_use đầu (`fail_code` provider_unavailable|model_not_found, chưa có `tool.start`) → run cloud mới với
  PROMPT GỐC (chưa có tác dụng phụ) — ad-hoc: `consider_adhoc` (gọi từ auto_resume), task: dispatcher;
- (c) hỏng giữa chừng (đã có tool_use) → auto_resume CÙNG provider, Ollama còn down thì hoãn (không tiêu suất); hết trần hoặc down quá
  `runtime.ollama.fallback_after_s` (tính từ lúc run hỏng) → session cloud MỚI với `HANDOFF_PROMPT`;
- (d) tràn khi bận: task run (P1) chờ `provider_busy|external_busy` quá `busy_overflow_s` → cloud (dispatcher). Run người giao (P0) và
  `local_only` không bao giờ tràn. Việc nền là PR4 (`overflow_allowed` là chỗ móc).
- run còn trong hàng đợi của `RunManager` khi Ollama down/cầu dao mở (`queue_wait=provider_down`) → `sweep_queued` chuyển run session mới
  không local_only sang cloud (run cũ `cancelled` + `continued_in_run_id`).

Cầu dao (`hub_state providers.breaker`): 3 lỗi `provider_unavailable` / 10 phút → mở; nguội 5 phút, mỗi lần mở lại ×2 tới 60 phút; hết nguội
→ nửa mở: MỘT probe (nếu probe bật) + MỘT run thử; đóng sau 2 lần thành công trong đó ít nhất một là run (probe định kỳ không tự đóng).
Event `provider.breaker{state}`; fallback → event `provider.fallback{run_id, new_run_id, from, to, fail_code}` + audit actor `hub`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .aiotasks import spawn
from .errors import Blocked, HubError
from .events import HubEvent, iso, make_event
from .providers import FAIL_MODEL_NOT_FOUND, FAIL_PROVIDER_UNAVAILABLE, LOCAL_ONLY, ollama_cfg, run_provider

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("cfharness.provider_fallback")

STATE_KEY = "providers.breaker"
PENDING_KEY = "providers.fallback_pending"
FALLBACK_CODES = (FAIL_PROVIDER_UNAVAILABLE, FAIL_MODEL_NOT_FOUND)  # lỗi của provider mà fallback xử lý (lỗi cấu hình khác: fail nhanh như PR2)
BUSY_CODES = ("provider_busy", "external_busy")
ROUTE_PAUSED = "route_paused"  # PR7 (provider_qualify.py): `fallback_code` của run chuyển sang cloud vì tuyến local đang tạm ngưng
FAIL_WINDOW_S = 600.0
FAIL_THRESHOLD = 3
COOLDOWN_S = 300.0
COOLDOWN_MAX_S = 3600.0
CLOSE_AFTER = 2
TICK_S = 5.0
DEFAULT_FALLBACK_MODEL = "sonnet"
RESUME_REASON = "provider_fallback"

HANDOFF_PROMPT = (
    "[cfharness] A previous attempt at this work ran on a local model and was interrupted because the model server became unavailable "
    "({code}). The hub moved the work to a NEW session on a different model, so you do not have the earlier conversation. Some steps may "
    "already have been done: re-check the current state of the workspace (files, git status, outputs) before repeating any action, then "
    "complete the original request below.\n\n--- original request ---\n{prompt}"
)


def _parse_iso(s: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


# ============================================================================ cầu dao
class Breaker:
    """Cầu dao của provider ollama. Trạng thái bền ở `hub_state providers.breaker`; đồng hồ thay được (`clock`) cho test."""

    def __init__(self, hub: "Hub", clock: Any = None) -> None:
        self.hub = hub
        self.clock = clock or time.time
        self._probing = False

    # -- trạng thái
    def _load(self) -> dict[str, Any]:
        v = self.hub.store.state_get(STATE_KEY) or {}
        st = v.get("ollama") if isinstance(v, dict) and isinstance(v.get("ollama"), dict) else {}
        st.setdefault("state", "closed")
        st.setdefault("failures", [])
        return st

    def _save(self, st: dict[str, Any]) -> None:
        self.hub.store.state_set(STATE_KEY, {"ollama": st})

    def _transition(self, st: dict[str, Any], state: str, **extra: Any) -> None:
        st["state"] = state
        st["changed_at"] = self.clock()
        self._save(st)
        payload = {"provider": "ollama", "state": state, **extra}
        self.hub.publish(make_event("provider.breaker", None, payload, source="hub"))
        log.info("cầu dao Ollama → %s %s", state, extra)
        self._wake()

    def _wake(self) -> None:
        """Đổi trạng thái → hàng đợi + dispatcher xét lại. Hoãn sang lượt sau của event loop: `state()` có thể được gọi TỪ TRONG
        `RunManager.tick` (spawn_hold) — tick lồng nhau sẽ làm rối hàng đợi đang duyệt."""
        def _go() -> None:
            try:
                self.hub.runs.tick()
                self.hub.dispatcher.kick()
            except Exception:  # best-effort: vòng tick định kỳ sẽ xét lại
                log.debug("không đánh thức hàng đợi sau đổi trạng thái cầu dao", exc_info=True)

        try:
            asyncio.get_running_loop().call_soon(_go)
        except RuntimeError:
            _go()

    def state(self) -> dict[str, Any]:
        """Trạng thái hiện tại (đã áp chuyển open → half_open khi hết nguội; nửa mở thì khởi một probe)."""
        st = self._load()
        if st["state"] == "open" and self.clock() >= float(st.get("until") or 0):
            st.update(successes=0, probe_ok=False, trial_run_id=None)
            self._transition(st, "half_open", cooldown_s=st.get("cooldown_s"))
            self._start_probe()
            st = self._load()
        if st["state"] == "half_open" and st.get("trial_run_id"):
            tid = str(st["trial_run_id"])
            routing = getattr(self.hub, "routing", None)
            if tid.startswith("os_"):  # PR4: lượt thử là lời gọi local của việc nền (P2) — còn chạy khi token còn trong hub.routing
                gone = routing is None or tid not in routing._active
            else:
                run = self.hub.store.get_run(tid)
                gone = run is None or run["status"] not in ("queued", "running")
            if gone:
                st["trial_run_id"] = None  # run thử đã kết thúc mà không ghi được kết quả (huỷ/xoá) → nhả lượt thử
                self._save(st)
        return st

    def blocks(self, priority: str | None = None) -> bool:
        """True = coi Ollama là KHÔNG dùng được cho một run mới (mở, hoặc nửa mở mà chưa qua probe / đã có run thử đang chạy).
        PR4: nửa mở mà có việc nền (P2) đang chờ slot local → lượt thử dành cho P2 (`priority != "p2"` bị giữ) — không đem việc người
        giao ra thử."""
        st = self.state()
        if st["state"] == "open":
            return True
        if st["state"] == "half_open":
            if not st.get("probe_ok") or bool(st.get("trial_run_id")):
                return True
            routing = getattr(self.hub, "routing", None)
            if priority != "p2" and routing is not None:
                try:
                    return routing.p2_waiting()
                except Exception:  # best-effort: không biết có P2 chờ → để run này thử (hành vi PR3)
                    log.debug("không đọc được hàng chờ P2", exc_info=True)
            return False
        return False

    def claim_trial(self, run_id: str) -> None:
        """Run ollama sắp spawn khi nửa mở → đó là run thử (một run duy nhất)."""
        st = self._load()
        if st["state"] == "half_open" and not st.get("trial_run_id"):
            st["trial_run_id"] = run_id
            self._save(st)

    # -- probe nửa mở
    def _start_probe(self) -> None:
        if self._probing:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # không có event loop → không probe được: coi như bỏ qua bước probe
            self._probe_result(None)
            return
        self._probing = True
        spawn(self._probe(), name="provider-breaker-probe")

    async def _probe(self) -> None:
        try:
            health = getattr(self.hub, "providers", None)
            status: str | None = None
            if health is not None and health.enabled():
                try:
                    status = (await health.probe()).get("status")
                except Exception:  # fail-closed: probe lỗi bất ngờ = Ollama chưa dùng được
                    log.warning("probe nửa mở lỗi", exc_info=True)
                    status = "down"
            self._probe_result(status)
        finally:
            self._probing = False

    def _probe_result(self, status: str | None) -> None:
        """status None = probe tắt (bộ test chung / người tắt) → bỏ qua bước probe (tính một lần thành công)."""
        st = self._load()
        if st["state"] != "half_open":
            return
        if status == "down":
            self._reopen(st)
            return
        if not st.get("probe_ok"):
            st["probe_ok"] = True
            st["successes"] = min(int(st.get("successes") or 0) + 1, CLOSE_AFTER - 1)  # probe một mình không bao giờ đóng cầu dao
            self._save(st)
            self._wake()

    # -- kết quả run
    def record(self, run: dict[str, Any]) -> None:
        """Run ollama vừa kết thúc: provider_unavailable = lỗi; có kết quả từ model (completed/failed không do provider) = thành công;
        còn lại (huỷ, chết không result) = trung tính (chỉ nhả lượt thử)."""
        st = self._load()
        rid = run.get("id")
        if st.get("trial_run_id") == rid:
            st["trial_run_id"] = None
        if run.get("fail_code") == FAIL_PROVIDER_UNAVAILABLE:
            now = self.clock()
            fails = [float(x) for x in st.get("failures") or [] if now - float(x) <= FAIL_WINDOW_S] + [now]
            st["failures"] = fails[-20:]
            if st["state"] == "half_open":
                self._reopen(st)
            elif st["state"] == "closed" and len(fails) >= FAIL_THRESHOLD:
                st.update(cooldown_s=COOLDOWN_S, until=now + COOLDOWN_S, opened_at=now, successes=0, probe_ok=False)
                self._transition(st, "open", cooldown_s=COOLDOWN_S, failures=len(fails))
            else:
                self._save(st)
            return
        ok = run.get("outcome") == "completed" or (run.get("outcome") == "failed" and not run.get("fail_code") and run.get("num_turns"))
        if ok and st["state"] == "half_open":
            st["successes"] = int(st.get("successes") or 0) + 1
            if st["successes"] >= CLOSE_AFTER:
                st.update(failures=[], cooldown_s=None, until=None, successes=0, probe_ok=False)
                self._transition(st, "closed")
                return
        self._save(st)

    def _reopen(self, st: dict[str, Any]) -> None:
        now = self.clock()
        cd = min(float(st.get("cooldown_s") or COOLDOWN_S) * 2, COOLDOWN_MAX_S)
        st.update(cooldown_s=cd, until=now + cd, opened_at=now, successes=0, probe_ok=False, trial_run_id=None)
        self._transition(st, "open", cooldown_s=cd, failures=len(st.get("failures") or []))


# ============================================================================ dịch vụ fallback
class ProviderFallback:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self.breaker = Breaker(hub)
        self._task: asyncio.Task | None = None
        self._sweep_armed = False
        self._seen_ended: OrderedDict[str, None] = OrderedDict()  # run đã ghi vào cầu dao (bus + dispatcher gọi chung, chỉ ghi một lần)
        hub.bus.add_listener(self._on_bus)

    # -- cấu hình
    def cfg(self) -> dict[str, Any]:
        return ollama_cfg(self.hub.config)

    def enabled(self) -> bool:
        c = self.cfg()
        return bool(c.get("enabled")) and bool(c.get("fallback", True))

    def fallback_after_s(self) -> float:
        try:
            return max(0.0, float(self.cfg().get("fallback_after_s", 600)))
        except (TypeError, ValueError):
            return 600.0

    def busy_overflow_s(self) -> float:
        try:
            return max(0.0, float(self.cfg().get("busy_overflow_s", 600)))
        except (TypeError, ValueError):
            return 600.0

    def cloud_model(self, agent: dict[str, Any]) -> str:
        """Model cloud cho run fallback: model Claude của agent (nếu là model Claude) → `runtime.ollama.fallback_model` → sonnet."""
        from .agents import is_claude_model

        m = agent.get("model")
        if is_claude_model(m) and m != "default":
            return str(m)
        fm = self.cfg().get("fallback_model")
        return str(fm) if is_claude_model(fm) else DEFAULT_FALLBACK_MODEL

    # -- Ollama dùng được không
    def ollama_unavailable(self, tag: str | None, priority: str | None = None) -> str | None:
        """fail_code khi Ollama/model chắc chắn không dùng được cho một run MỚI: cầu dao chặn → provider_unavailable; health còn mới
        báo down / thiếu model → mã đó. None = dùng được hoặc chưa biết (lỗi cấu hình khác vẫn fail nhanh như PR2)."""
        if self.breaker.blocks(priority):
            return FAIL_PROVIDER_UNAVAILABLE
        health = getattr(self.hub, "providers", None)
        if health is None:
            return None
        p = health.problem(tag)
        return p[0] if p and p[0] in FALLBACK_CODES else None

    def tag_for(self, agent: dict[str, Any] | None, model: Any = None) -> str | None:
        from .providers import ollama_model, split_model

        _, m = split_model(model)
        try:
            return ollama_model(m or (agent or {}).get("model"), self.hub.config)
        except HubError:
            return None

    # -- nhãn local_only
    def local_only(self, *, agent: dict[str, Any] | None = None, run_opts: dict[str, Any] | None = None, session_id: str | None = None,
                   parent_run_id: str | None = None, task_id: str | None = None) -> bool:
        """Chặt nhất trong: run_opts, agent, session, chuỗi run cha, task (task + task gốc + task cha có run local_only hoặc
        `overrides.data_policy`). Fallback KHÔNG BAO GIỜ khi True."""
        if (run_opts or {}).get("data_policy") == LOCAL_ONLY or (agent or {}).get("data_policy") == LOCAL_ONLY:
            return True
        store = self.hub.store
        if session_id:
            sess = store.get_session(session_id) or {}
            if sess.get("data_policy") == LOCAL_ONLY:
                return True
        seen: set[str] = set()
        pid = parent_run_id
        while pid and pid not in seen and len(seen) < 50:
            seen.add(pid)
            p = store.get_run(pid)
            if p is None:
                break
            if (p.get("run_opts") or {}).get("data_policy") == LOCAL_ONLY:
                return True
            if p.get("session_id") and (store.get_session(p["session_id"]) or {}).get("data_policy") == LOCAL_ONLY:
                return True
            task_id = task_id or p.get("task_id")
            pid = p.get("parent_run_id")
        return bool(task_id) and self._task_local_only(task_id)

    def _task_local_only(self, task_id: str) -> bool:
        conn = self.hub.store.conn
        todo, seen = [task_id], set()
        while todo and len(seen) < 30:
            tid = todo.pop()
            if not tid or tid in seen:
                continue
            seen.add(tid)
            row = conn.execute("SELECT overrides, origin_task_id FROM tasks WHERE id=?", (tid,)).fetchone()
            if row is None:
                continue
            ov = row[0]
            if isinstance(ov, str) and '"local_only"' in ov and '"data_policy"' in ov:
                return True
            todo.append(row[1])
            todo += [r[0] for r in conn.execute("SELECT parent_id FROM task_links WHERE child_id=?", (tid,))]
        if not seen:
            return False
        q = ",".join("?" * len(seen))
        hit = conn.execute(f"SELECT 1 FROM runs WHERE task_id IN ({q}) AND json_extract(run_opts, '$.data_policy') = ? LIMIT 1",
                           (*seen, LOCAL_ONLY)).fetchone()
        return hit is not None

    @staticmethod
    def sticky(store: Any, parent_run_id: str | None) -> bool:
        """Chuỗi retry của run đã fallback ở lại cloud (chống dao động): run cha (gần nhất có) mang `fallback_from`."""
        seen: set[str] = set()
        pid = parent_run_id
        while pid and pid not in seen and len(seen) < 50:
            seen.add(pid)
            p = store.get_run(pid)
            if p is None:
                return False
            if (p.get("run_opts") or {}).get("fallback_from"):
                return True
            pid = p.get("parent_run_id")
        return False

    # -- cổng cloud
    def cloud_block(self, agent_id: str, team_id: str | None) -> str | None:
        """Lý do cloud đang KHÔNG nhận run fallback: auth (chưa đăng nhập) | rate_limit (cổng hạn mức tài khoản đang dùng) | budget
        (ngân sách ngày hub/team/agent hoặc trần `fallback_usd_per_day`). None = cloud nhận được (submit vẫn kiểm đủ cổng lần nữa)."""
        rm = self.hub.runs
        if rm.auth_block:
            return "auth"
        disp = getattr(self.hub, "dispatcher", None)
        if disp is not None and disp.gate_peek() is not None:
            return "rate_limit"
        if disp is not None and disp.budget_block(agent_id, team_id):
            return "budget"
        left = self.fallback_left()
        if left is not None and left <= 0:
            return "budget"
        return None

    def fallback_spent_today(self) -> float:
        """Chi phí cloud do fallback hôm nay (giờ máy): Σ cost run có `fallback_from` + phần đang giữ chỗ của run fallback chưa xong."""
        r = self.hub.store.conn.execute(
            "SELECT COALESCE(SUM(COALESCE(cost_usd, 0)), 0), COALESCE(SUM(CASE WHEN status IN ('queued','running') AND max_budget_usd IS NOT NULL "
            "THEN MAX(max_budget_usd - COALESCE(cost_usd, 0), 0) ELSE 0 END), 0) FROM runs "
            "WHERE json_extract(run_opts, '$.fallback_from') IS NOT NULL AND queued_at >= ?", (iso(self.hub.store.today_start()),)).fetchone()
        return float(r[0] or 0) + float(r[1] or 0)

    def fallback_left(self) -> float | None:
        cap = self.cfg().get("fallback_usd_per_day")
        if cap is None:
            return None
        try:
            return round(float(cap) - self.fallback_spent_today(), 6)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def wait_reason(block: str) -> str:
        return {"rate_limit": "rate_limit_reset", "auth": "auth", "budget": "budget"}.get(block, "provider_down")

    # -- submit
    def at_submit(self, agent: dict[str, Any], prov: str, model: Any, run_opts: dict[str, Any] | None, *, resume_session_id: str | None,
                  parent_run_id: str | None, task_id: str | None, team_id: str | None,
                  fallback: dict[str, Any] | None, kind: str | None = None) -> tuple[str, Any, dict[str, Any] | None, dict[str, Any] | None]:
        """Gọi trong `RunManager.submit` ngay sau `resolve_for_submit`. Trả (provider, model, run_opts, info) — info khác None = run này
        là fallback MỚI (phát event + audit sau khi ghi run). `fallback` = yêu cầu tường minh của dispatcher/auto_resume/sweep."""
        opts = dict(run_opts or {})
        lo = lambda: self.local_only(agent=agent, run_opts=opts, session_id=resume_session_id, parent_run_id=parent_run_id,  # noqa: E731
                                     task_id=task_id)
        if fallback is not None:
            if resume_session_id:
                raise HubError("fallback provider luôn mở session MỚI — không resume session chéo backend")
            if lo():
                raise Blocked("dữ liệu local_only — không bao giờ chuyển sang cloud; chờ model local hoạt động lại",
                              data={"data_policy": LOCAL_ONLY, "wait_reason": "provider_down"})
            block = self.cloud_block(agent["id"], team_id)
            if block:
                raise Blocked(f"không chuyển sang cloud được lúc này ({block}) — chờ", data={"wait_reason": self.wait_reason(block),
                                                                                           "fallback_blocked": block})
            return self._to_cloud(agent, opts, str(fallback.get("code") or FAIL_PROVIDER_UNAVAILABLE),
                                  {"from_run_id": fallback.get("from_run_id"), "code": fallback.get("code")})
        if prov != "ollama" or resume_session_id or not self.enabled():
            return prov, model, run_opts, None
        if opts.get("no_fallback"):  # PR7 qualify: đo CHÍNH model local — không bao giờ chuyển sang cloud
            return prov, model, run_opts, None
        if self.sticky(self.hub.store, parent_run_id):
            if lo():
                return prov, model, run_opts, None
            block = self.cloud_block(agent["id"], team_id)
            if block:
                raise Blocked(f"chuỗi việc này đã chuyển sang cloud và ở lại cloud — cloud đang bị chặn ({block}), chờ",
                              data={"wait_reason": self.wait_reason(block), "fallback_blocked": block})
            parent_opts = (self.hub.store.get_run(parent_run_id) or {}).get("run_opts") or {} if parent_run_id else {}
            p, m, o, _ = self._to_cloud(agent, opts, str(parent_opts.get("fallback_code") or FAIL_PROVIDER_UNAVAILABLE), None)
            return p, m, o, None
        from .provider_qualify import route_of_kind, route_paused

        route = route_of_kind(kind)
        if route and route_paused(self.hub, route) and not lo() and not self.cloud_block(agent["id"], team_id):
            # PR7: tuyến local đang tạm ngưng (rollback tự động §4.6) — session mới sang cloud, không sửa cấu hình agent; không phát
            # event từng run (đã có `provider.route_paused`); local_only / cloud bị chặn → ở lại local
            p, m, o, _ = self._to_cloud(agent, opts, ROUTE_PAUSED, None)
            return p, m, o, None
        code = self.ollama_unavailable(self.tag_for(agent, model))
        if code is None or lo() or self.cloud_block(agent["id"], team_id):
            return prov, model, run_opts, None
        return self._to_cloud(agent, opts, code, {"from_run_id": parent_run_id, "code": code})

    def _to_cloud(self, agent: dict[str, Any], opts: dict[str, Any], code: str,
                  info: dict[str, Any] | None) -> tuple[str, Any, dict[str, Any], dict[str, Any] | None]:
        from .agents import is_claude_model

        opts.pop("provider", None)
        opts["fallback_from"] = "ollama"
        opts["fallback_code"] = code
        cm = opts.get("cloud_model") if opts.get("priority") == "p2" else None  # PR4: việc nền (P2) sang cloud bằng model nhỏ của việc đó
        return "cloud", (str(cm) if is_claude_model(cm) else self.cloud_model(agent)), opts, info

    def budget_cap(self, per_run: float | None) -> float | None:
        """Trần `--max-budget-usd` của run fallback: thêm phần còn lại của `fallback_usd_per_day`."""
        left = self.fallback_left()
        if left is None:
            return per_run
        if left <= 0:
            raise Blocked("trần chi phí fallback hôm nay (runtime.ollama.fallback_usd_per_day) đã hết — chờ",
                          data={"wait_reason": "budget", "fallback_blocked": "budget"})
        return round(min(float(per_run), left), 4) if per_run else round(left, 4)

    def emitted(self, new_run: dict[str, Any], info: dict[str, Any]) -> None:
        """Sau khi ghi run fallback: event `provider.fallback` + audit actor hub (chỉ metadata)."""
        from .approvals import audit_record

        payload = {"run_id": info.get("from_run_id"), "new_run_id": new_run["id"], "from": "ollama", "to": "cloud",
                   "fail_code": info.get("code") or FAIL_PROVIDER_UNAVAILABLE}
        ev = make_event("provider.fallback", new_run.get("agent_id"), payload, run_id=new_run["id"], session_id=new_run.get("session_id"),
                        source="hub")
        ev.task_id, ev.team_id = new_run.get("task_id"), new_run.get("team_id")
        self.hub.publish(ev)
        audit_record("provider.fallback", new_run.get("agent_id"), new_run["id"], {**payload, "actor": "hub", "channel": "hub"})

    # -- tool_use
    def had_tool_use(self, run_id: str) -> bool:
        """Run đã gọi tool (có thể có tác dụng phụ) — `tool.start` trong bảng events."""
        return self.hub.store.conn.execute("SELECT 1 FROM events WHERE run_id=? AND type='tool.start' LIMIT 1", (run_id,)).fetchone() is not None

    def handoff_due(self, run: dict[str, Any]) -> bool:
        """Đã chờ Ollama quá `fallback_after_s` kể từ lúc run hỏng."""
        ended = _parse_iso(run.get("ended_at") or run.get("queued_at"))
        if ended is None:
            return True
        return (datetime.now(timezone.utc) - ended).total_seconds() >= self.fallback_after_s()

    # -- bus: cầu dao + đánh dấu health
    def _on_bus(self, ev: HubEvent) -> None:
        if ev.source != "hub" or not ev.run_id or ev.type not in ("run.completed", "run.failed", "run.cancelled"):
            return
        try:
            asyncio.get_running_loop().call_soon(self._ended, ev.run_id)
        except RuntimeError:
            self._ended(ev.run_id)

    def note_ended(self, run_id: str) -> None:
        """Ghi kết thúc run vào cầu dao NGAY (idempotent theo run_id). Dispatcher gọi trước khi quyết định retry: event kết thúc đi tới cả
        hai listener qua `call_soon`, thứ tự không cố định — không có lời gọi này, dispatcher có thể retry trên Ollama khi cầu dao lẽ ra đã mở."""
        self._ended(run_id)

    def _ended(self, run_id: str) -> None:
        if run_id in self._seen_ended:
            return
        self._seen_ended[run_id] = None
        while len(self._seen_ended) > 512:
            self._seen_ended.popitem(last=False)
        try:
            run = self.hub.store.get_run(run_id)
            if run is None or run_provider(run) != "ollama":
                return
            self.breaker.record(run)
            if run.get("fail_code") == FAIL_PROVIDER_UNAVAILABLE:
                health = getattr(self.hub, "providers", None)
                if health is not None and health.enabled():
                    health.mark_down("run báo provider_unavailable")
        except Exception:  # best-effort: listener bus không được làm hỏng publish
            log.warning("xử lý kết thúc run %s cho cầu dao lỗi", run_id, exc_info=True)

    # -- giữ run trong hàng đợi (RunManager.tick)
    def spawn_hold(self, run: dict[str, Any]) -> str | None:
        """Run ollama sắp spawn: cầu dao chặn / health còn mới báo down|thiếu model → giữ (`provider_down`); run không local_only sẽ được
        `sweep_queued` chuyển sang cloud. Không bao giờ ném lỗi (tick)."""
        try:
            agent = self.hub.store.get_agent(run["agent_id"]) or {}
            code = self.ollama_unavailable(self.tag_for(agent, run.get("model")), priority=(run.get("run_opts") or {}).get("priority"))
        except Exception:  # fail-closed: không xác định được → không giữ (spawn gate + adapter vẫn chặn/ra fail_code)
            log.debug("spawn_hold lỗi", exc_info=True)
            return None
        if code is None:
            return None
        self._arm_sweep()
        return "provider_down"

    def claimed(self, run_id: str) -> None:
        self.breaker.claim_trial(run_id)

    def _arm_sweep(self) -> None:
        if self._sweep_armed:
            return
        try:
            asyncio.get_running_loop().call_soon(self._sweep_soon)
            self._sweep_armed = True
        except RuntimeError:
            pass

    def _sweep_soon(self) -> None:
        self._sweep_armed = False
        try:
            self.sweep_queued()
        except Exception:  # best-effort: vòng nền thử lại
            log.warning("chuyển run chờ Ollama sang cloud lỗi", exc_info=True)

    def sweep_queued(self) -> list[str]:
        """Run ollama đang chờ `provider_down` trong hàng đợi, session MỚI (chưa từng chạy), không local_only, cloud nhận được → run cloud
        mới (prompt gốc), run cũ `cancelled` + `continued_in_run_id`. Trả id run mới."""
        rm = self.hub.runs
        if not self.enabled() or rm.shutting_down or rm.quiesced or rm.estop.get("on") or rm.frozen:
            return []
        out: list[str] = []
        for rid in [r for r, why in list(rm.queue_wait.items()) if why == "provider_down"]:
            run = self.hub.store.get_run(rid)
            if run is None or run["status"] != "queued" or run_provider(run) != "ollama" or run.get("resumed_from_session") \
                    or run.get("continued_in_run_id") or (run.get("run_opts") or {}).get("no_fallback"):
                continue
            agent = self.hub.store.get_agent(run["agent_id"]) or {}
            code = self.ollama_unavailable(self.tag_for(agent, run.get("model")))
            if code is None:
                continue
            if self.local_only(agent=agent, run_opts=run.get("run_opts"), parent_run_id=run.get("parent_run_id"), task_id=run.get("task_id")):
                continue
            if self.cloud_block(run["agent_id"], run.get("team_id")):
                continue
            nr = self._resubmit(run, run.get("prompt") or "", code)
            if nr is None:
                continue
            try:
                rm.queue.remove(rid)
            except ValueError:
                pass
            rm.queue_wait.pop(rid, None)
            self.hub.store.update_run(rid, {"continued_in_run_id": nr["id"], "fail_code": code})
            rm._finish_without_start(rid, run["agent_id"], "cancelled", f"Ollama không dùng được ({code}) — chuyển sang cloud ở run {nr['id']}")
            out.append(nr["id"])
        return out

    def _resubmit(self, run: dict[str, Any], prompt: str, code: str) -> dict[str, Any] | None:
        """Run cloud MỚI cho việc của `run` (session mới, cùng cwd/kind/task — run_opts kế thừa qua `parent_run_id`)."""
        try:
            return self.hub.runs.submit(run["agent_id"], prompt, cwd=run.get("cwd"), kind=run.get("kind") or "adhoc", parent_run_id=run["id"],
                                        resume_reason=RESUME_REASON, fallback={"code": code, "from_run_id": run["id"]})
        except HubError as e:
            log.info("fallback cho run %s chưa được: %s", run["id"], e.message)
            return None

    # -- ad-hoc (gọi từ auto_resume: nguyên nhân provider_unavailable|model_not_found)
    def eligible(self, run: dict[str, Any]) -> bool:
        if not self.enabled() or (run.get("run_opts") or {}).get("no_fallback"):
            return False
        agent = self.hub.store.get_agent(run["agent_id"]) or {}
        return not self.local_only(agent=agent, run_opts=run.get("run_opts"), session_id=run.get("session_id"), parent_run_id=run.get("id"),
                                   task_id=run.get("task_id"))

    def consider_adhoc(self, run: dict[str, Any], code: str) -> str | None:
        """Run ad-hoc (không task) ollama vừa hỏng vì provider. Trả trạng thái: `fallback` (đã tạo run cloud) | `waiting` (chờ trong
        `providers.fallback_pending`) | `resume` (để auto_resume resume CÙNG provider, hoãn khi còn down) | None."""
        if run.get("continued_in_run_id"):
            return None
        tool_used = self.had_tool_use(run["id"])
        if tool_used and code == FAIL_PROVIDER_UNAVAILABLE:
            return "resume"  # (c): auto_resume cùng provider; hết trần / quá fallback_after_s → handoff()
        if tool_used:
            return None  # model biến mất giữa chừng: lỗi cấu hình, không resume/không fallback tự động
        return self._fresh_or_wait(run, code)

    def _fresh_or_wait(self, run: dict[str, Any], code: str) -> str | None:
        """(b) chưa có tác dụng phụ: run cloud mới với PROMPT GỐC khi được; còn lại chờ (cloud bị chặn / local_only → khi Ollama lại
        dùng được thì chạy lại trên Ollama)."""
        if self.eligible(run):
            block = self.cloud_block(run["agent_id"], run.get("team_id"))
            if block is None:
                nr = self._resubmit(run, run.get("prompt") or "", code)
                if nr is not None:
                    self.hub.store.update_run(run["id"], {"continued_in_run_id": nr["id"]})
                    self._pending_drop(run["id"])
                    return "fallback"
                block = "budget"
            self._pending_add(run["id"], "fresh", code, self.wait_reason(block))
            return "waiting"
        self._pending_add(run["id"], "fresh", code, "provider_down")
        return "waiting"

    def handoff(self, run: dict[str, Any], code: str = FAIL_PROVIDER_UNAVAILABLE) -> dict[str, Any] | None:
        """(c) Ollama vẫn hỏng sau khi đã có tác dụng phụ: session cloud MỚI với HANDOFF_PROMPT (không bao giờ resume chéo backend).
        Không được (local_only / cloud bị chặn) → None (người gọi tiếp tục hoãn)."""
        if run.get("continued_in_run_id") or not self.eligible(run) or self.cloud_block(run["agent_id"], run.get("team_id")):
            return None
        root = run
        seen = {run["id"]}
        while root.get("parent_run_id") and root["parent_run_id"] not in seen and len(seen) < 50:  # prompt gốc của chuỗi auto_resume
            p = self.hub.store.get_run(root["parent_run_id"])
            if p is None or not str(root.get("resume_reason") or "").startswith(("auto_resume:", "daemon_restart")):
                break
            seen.add(p["id"])
            root = p
        nr = self._resubmit(run, HANDOFF_PROMPT.format(code=code, prompt=root.get("prompt") or ""), code)
        if nr is not None:
            self.hub.store.update_run(run["id"], {"continued_in_run_id": nr["id"]})
            self._pending_drop(run["id"])
        return nr

    # -- chờ (cloud bị chặn / local_only)
    def _pending(self) -> dict[str, Any]:
        v = self.hub.store.state_get(PENDING_KEY) or {}
        return dict(v) if isinstance(v, dict) else {}

    def _pending_add(self, run_id: str, mode: str, code: str, reason: str) -> None:
        p = self._pending()
        prev = p.get(run_id) or {}
        p[run_id] = {"mode": mode, "code": code, "wait_reason": reason, "since": prev.get("since") or iso()}
        self.hub.store.state_set(PENDING_KEY, p)

    def _pending_drop(self, run_id: str) -> None:
        p = self._pending()
        if p.pop(run_id, None) is not None:
            self.hub.store.state_set(PENDING_KEY, p)

    def waiting(self) -> dict[str, Any]:
        """Run ad-hoc đang chờ vì không fallback được (run_id → {mode, code, wait_reason, since}) — cho RPC/doctor."""
        return self._pending()

    def sweep_pending(self) -> list[str]:
        """Xét lại run chờ: Ollama dùng được → chạy lại việc trên Ollama (prompt gốc, session mới); cloud nhận được (không local_only)
        → fallback. Trả id run mới."""
        rm = self.hub.runs
        if rm.shutting_down or rm.quiesced or rm.estop.get("on") or rm.frozen:
            return []
        out: list[str] = []
        for rid, ent in self._pending().items():
            run = self.hub.store.get_run(rid)
            if run is None or run.get("continued_in_run_id"):
                self._pending_drop(rid)
                continue
            agent = self.hub.store.get_agent(run["agent_id"])
            if agent is None or agent.get("archived_at") or agent.get("status") == "paused":
                continue
            code = self.ollama_unavailable(self.tag_for(agent, run.get("model")))
            if code is None:  # Ollama lại dùng được → chạy lại trên provider thường (submit tự giải, session mới)
                try:
                    nr = rm.submit(run["agent_id"], run.get("prompt") or "", cwd=run.get("cwd"), kind=run.get("kind") or "adhoc",
                                   parent_run_id=rid, resume_reason="provider_recovered")
                except HubError as e:
                    log.info("chạy lại run %s sau khi Ollama hồi phục chưa được: %s", rid, e.message)
                    continue
                self.hub.store.update_run(rid, {"continued_in_run_id": nr["id"]})
                self._pending_drop(rid)
                out.append(nr["id"])
                continue
            if self._fresh_or_wait(run, str(ent.get("code") or code)) == "fallback":
                out.append((self.hub.store.get_run(rid) or {}).get("continued_in_run_id") or "")
        return [x for x in out if x]

    # -- tràn khi bận (dispatcher)
    def overflow_allowed(self, kind: str, run_opts: dict[str, Any] | None = None) -> bool:
        """P1 = run của task (task/lead/review) tràn sau `busy_overflow_s`. Run người giao (P0) không tràn. Việc nền (P2, PR4 —
        `run_opts.priority="p2"`) tràn sau `runtime.ollama.p2_max_wait_s` (`hub.routing.sweep_p2`), trừ local_only."""
        if (run_opts or {}).get("priority") == "p2":
            return not (run_opts or {}).get("data_policy") == LOCAL_ONLY
        return kind in ("task", "lead", "review")

    def record_oneshot(self, d: dict[str, Any]) -> None:
        """PR4: lời gọi local một lượt (việc nền) vừa xong → cầu dao như một run (`{id, fail_code, outcome, num_turns}`)."""
        self.breaker.record(d)
        if d.get("fail_code") == FAIL_PROVIDER_UNAVAILABLE:
            health = getattr(self.hub, "providers", None)
            if health is not None and health.enabled():
                health.mark_down("lời gọi việc nền báo provider_unavailable")

    # -- vòng nền
    def tick(self) -> None:
        self.breaker.state()  # áp chuyển open → half_open theo thời gian
        if self.hub.runs.queue_wait:
            self.sweep_queued()
        if self._pending():
            self.sweep_pending()
        routing = getattr(self.hub, "routing", None)
        if routing is not None and self.hub.runs.queue:
            routing.sweep_p2()  # PR4: run việc nền chờ slot local quá `p2_max_wait_s` → cloud / bỏ lượt (local_only)

    def start(self) -> None:
        if self._task is not None:
            return
        try:
            self._task = asyncio.get_running_loop().create_task(self._loop(), name="provider-fallback")
        except RuntimeError:
            self._task = None

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(TICK_S)
            try:
                from .runs import export_quiesced

                if ollama_cfg(self.hub.config).get("enabled") and not export_quiesced(self.hub):
                    self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # best-effort: vòng nền không chết vì một lượt
                log.warning("vòng fallback provider lỗi", exc_info=True)


def attach(hub: "Hub") -> None:
    hub.fallback = ProviderFallback(hub)  # type: ignore[attr-defined]


__all__ = ["ProviderFallback", "Breaker", "attach", "HANDOFF_PROMPT", "FALLBACK_CODES", "STATE_KEY", "PENDING_KEY"]
