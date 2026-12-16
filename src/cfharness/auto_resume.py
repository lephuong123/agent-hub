"""Tự resume có giới hạn run ad-hoc kết thúc vì lỗi TẠM THỜI + thống kê run hay treo (docs/dev-notes/run-auto-resume.md).

Chính sách (`hub.auto_resume`, listener bus):
- Nguyên nhân tạm thời (`transient_cause`) — CHỈ theo danh sách cho phép, phần còn lại không bao giờ tự resume:
  `crashed` (tiến trình bị giết/chết) → `process_killed`, `timed_out` → `timeout`, `rate_limited` → `rate_limit`,
  `failed` có lỗi mạng/API 5xx (`NETWORK_PATTERNS`) → `network`. `interrupted` (daemon khởi động lại) do `recovery.py` lo
  (resume ngay khi khởi động, Q-09) nhưng dùng CHUNG trần số lần ở đây. Không bao giờ: `budget_exceeded`, `blocked`,
  `cancelled` (người dừng/ESTOP), `protocol_violation`, `failed` khác (guard chặn, chưa đăng nhập…).
- Lỗi provider model local (plan-local-models PR3, `runs.fail_code` provider_unavailable|model_not_found) là nguyên nhân RIÊNG (không
  gộp vào `network`): `provider_fallback.consider_adhoc` quyết — chưa có tool_use → run cloud mới với prompt gốc / chờ; đã có tool_use →
  resume CÙNG provider, Ollama còn down thì HOÃN (không tạo run → không tiêu suất); hết trần hoặc down quá `runtime.ollama.fallback_after_s`
  → session cloud MỚI (prompt bàn giao). local_only không bao giờ sang cloud.
- Phạm vi: run không gắn task, `kind ∈ recovery.auto_resume_kinds` (mặc định `adhoc`). Run của task đã có retry `--resume`
  của dispatcher (FR-TK-05, circuit breaker) — không chạy hai cơ chế chồng nhau.
- Trần: `recovery.auto_resume_max_attempts` lần liên tiếp theo chuỗi `parent_run_id` (đếm các run có `resume_reason`
  `auto_resume:*` hoặc `daemon_restart`). Hết lượt → event `run.auto_resume{status: exhausted}` + audit, dừng.
- Backoff: `auto_resume_backoff_s * 2^attempt` (trần `auto_resume_backoff_max_s`); rate limit thì chờ tới thời điểm reset
  đã biết (`dispatcher._run_reset`). Lịch hẹn lưu ở `hub_state.auto_resume_pending` → daemon khởi động lại vẫn chạy tiếp.
  NGƯỜI đổi tài khoản Claude (event `account.switched`) → lượt hẹn vì `rate_limit` chạy ngay (không bao giờ tự đổi tài khoản).
- Lúc tới hạn kiểm lại: ESTOP, agent tạm dừng/đã xoá, session đang bận hoặc đã có run mới hơn (người `run continue`), run đã
  được tiếp tục (`continued_in_run_id`), chuỗi hết ngân sách → bỏ (idempotent: daemon là luồng đơn, kiểm-tạo-ghi không có `await` xen giữa). Ngân sách/đồng thời: `RunManager.submit`
  (chặn ngân sách → `skipped`), run mới vào hàng đợi chung. Cả chuỗi chung MỘT ngân sách run gốc (`chain_budget_left`).
- Người `run.stop` run đã kết thúc đang chờ tự resume → `cancel`: bỏ lịch hẹn, `skipped` + audit (actor = người gọi).
- Mọi bước phát event `run.auto_resume{status: scheduled|started|skipped|exhausted}` trên run CŨ + audit `run.auto_resume`.

`hang_stats(conn, since)`: run `timed_out|interrupted|crashed` theo agent, kind, tool đang chạy dở (tool.start cuối không có
tool.complete), khoảng thời lượng — cho thẻ Sức khoẻ (RPC `report.hangs`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import Counter
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .trace import traced
from .errors import HubError
from .events import HubEvent, make_event

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("cfharness.auto_resume")

OUTCOME_CAUSE = {"crashed": "process_killed", "timed_out": "timeout", "rate_limited": "rate_limit"}
NETWORK_PATTERNS = re.compile(
    r"ECONNRESET|ETIMEDOUT|ECONNREFUSED|EAI_AGAIN|ENOTFOUND|socket hang up|fetch failed|network error|connection (?:error|reset|refused)"
    r"|overloaded|API Error: 5\d\d|\b50[234]\b.*(?:gateway|unavailable)",
    re.I,
)
AUTO_REASON = "auto_resume:"
# lỗi provider model local (runs.fail_code) — quyết định ở provider_fallback.consider_adhoc (fallback / chờ / resume cùng provider có hoãn)
PROVIDER_CAUSES = ("provider_unavailable", "model_not_found")
PROVIDER_DEFER_S = 30.0  # nhịp xét lại khi hoãn resume vì Ollama còn down (không tiêu suất tự resume)
HANG_OUTCOMES = ("timed_out", "interrupted", "crashed")

AUTO_RESUME_PROMPT = (
    "[cfharness] Your previous turn ended early because of a transient problem ({cause}); the hub resumed this session automatically. "
    "Continue the task from where you left off. Re-check the current state before repeating any action that may already have run."
)


def transient_cause(run: dict[str, Any]) -> str | None:
    """Nguyên nhân tạm thời của run đã kết thúc, None nếu KHÔNG được tự resume (danh sách cho phép, fail-closed)."""
    oc = run.get("outcome") or run.get("status")
    if oc == "interrupted":
        return "daemon_restart"
    if oc in OUTCOME_CAUSE:
        return OUTCOME_CAUSE[oc]
    # plan-local-models PR3: lỗi provider (fail_code có cấu trúc) TÁCH khỏi lỗi mạng chung — không resume mù khi Ollama còn down
    if oc == "failed" and run.get("fail_code") in PROVIDER_CAUSES:
        return str(run["fail_code"])
    # chỉ lỗi do hub/CLI ghi (`error`: summary của result lỗi hoặc stderr khi không có result), KHÔNG `summary` — có thể là chữ của agent
    if oc == "failed" and NETWORK_PATTERNS.search(run.get("error") or ""):
        return "network"
    return None


def chain_runs(store: Any, run: dict[str, Any], limit: int | None = None) -> list[dict[str, Any]]:
    """Chuỗi tự resume đi tới `run`: [run, cha, …, run gốc] (đi ngược `parent_run_id`, dừng ở run không do tự resume).
    Không cắt độ sâu cố định (trước đây 50 làm trần `auto_resume_max_attempts` > 50 không bao giờ chạm); chống vòng lặp bằng
    tập id đã thăm. Run cha không còn trong DB (đã purge) → dừng ở run cũ nhất còn lại, KHÔNG thêm bản ghi rỗng."""
    out, cur = [run], run
    seen = {run.get("id")}
    while limit is None or len(out) <= limit:
        reason = cur.get("resume_reason") or ""
        pid = cur.get("parent_run_id")
        if not (reason.startswith(AUTO_REASON) or reason == "daemon_restart") or not pid or pid in seen:
            break
        parent = store.get_run(pid)
        if parent is None:
            break
        seen.add(pid)
        out.append(parent)
        cur = parent
    return out


def chain_attempts(store: Any, run: dict[str, Any], limit: int | None = None) -> int:
    """Số lần tự resume liên tiếp đã làm để đi tới `run`."""
    return len(chain_runs(store, run, limit)) - 1


def timeout_attempts(store: Any, run: dict[str, Any]) -> int:
    """Số lượt tự resume VÌ QUÁ GIỜ (`resume_reason=auto_resume:timeout`) trong chuỗi đi tới `run`."""
    return sum(1 for r in chain_runs(store, run) if (r.get("resume_reason") or "") == f"{AUTO_REASON}timeout")


def attempt_no(store: Any, run: dict[str, Any], cause: str) -> int:
    """Số thứ tự (từ 1) của lượt tự resume SẮP chạy cho `run`, cùng thước đo với `max_attempts` của event: quá giờ đếm riêng các lượt
    vì timeout (trần `auto_resume_timeout_max_attempts`), nguyên nhân khác đếm cả chuỗi (trần `auto_resume_max_attempts`)."""
    return (timeout_attempts(store, run) if cause == "timeout" else chain_attempts(store, run)) + 1


def chain_budget_left(store: Any, run: dict[str, Any]) -> float | None:
    """Ngân sách còn lại của CẢ chuỗi = `max_budget_usd` của run gốc − chi phí mọi run trong chuỗi; None = không giới hạn.
    Cả chuỗi tiêu tối đa một ngân sách run (không phải (1+trần)× như khi mỗi lượt nhận lại ngân sách đầy)."""
    runs = chain_runs(store, run)
    # run gốc đã bị purge → run cũ nhất còn lại; trần của nó (= phần ngân sách còn lại lúc tạo) vẫn đúng cho phần chuỗi phía sau
    cap = runs[-1].get("max_budget_usd")
    if cap is None:
        return None
    return float(cap) - sum(float(r.get("cost_usd") or 0) for r in runs)


class AutoResumer:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self._handles: dict[str, asyncio.TimerHandle] = {}
        self._deferred: set[str] = set()  # run đã phát event `deferred` (chỉ một lần, không spam mỗi nhịp hoãn)
        hub.bus.add_listener(self._on_bus)

    def cfg(self, key: str) -> Any:
        return self.hub.config.get(f"recovery.{key}")

    def _event(self, run: dict[str, Any], status: str, *, _actor: str = "hub", _channel: str = "hub", **data: Any) -> None:
        from .approvals import audit_record

        payload = {"status": status, **data}
        self.hub.publish(make_event("run.auto_resume", run["agent_id"], payload, run_id=run["id"], session_id=run.get("session_id")))
        audit_record("run.auto_resume", run["agent_id"], run["id"], {**payload, "actor": _actor, "channel": _channel})

    def exhausted(self, run: dict[str, Any], cause: str) -> bool:
        """Đã hết lượt tự resume cho chuỗi của `run` → phát event + audit `exhausted`, trả True. Dùng chung với recovery.py."""
        mx = int(self.cfg("auto_resume_max_attempts") or 0)
        att = chain_attempts(self.hub.store, run)
        if cause == "timeout":
            # plan-reply-ux D7: quá giờ thường là việc QUÁ LỚN, không phải lỗi tạm thời → tự resume tối đa
            # `auto_resume_timeout_max_attempts` (1) lượt vì timeout trong chuỗi (không đốt cả trần chung 3 lượt)
            tmx = min(mx, int(self.cfg("auto_resume_timeout_max_attempts") or 0))
            tatt = timeout_attempts(self.hub.store, run)
            if tatt >= tmx:
                self._event(run, "exhausted", cause=cause, attempt=tatt, max_attempts=tmx)
                return True
        if att < mx:
            return False
        self._event(run, "exhausted", cause=cause, attempt=att, max_attempts=mx)
        return True

    # -- listener
    def _on_bus(self, ev: HubEvent) -> None:
        if ev.type == "account.switched":
            p = ev.payload or {}
            relogin = bool(p.get("relogin"))
            try:
                asyncio.get_running_loop().call_soon(lambda: self.on_account_switched(p.get("from"), p.get("to"), relogin=relogin))
            except RuntimeError:
                self.on_account_switched(p.get("from"), p.get("to"), relogin=relogin)
            return
        if ev.type == "ratelimit.gate" and (ev.payload or {}).get("early"):
            # cổng của tài khoản đang dùng vừa mở sớm (API trả `allowed`) → lượt hẹn vì rate_limit không cần chờ tới lúc reset cũ
            try:
                asyncio.get_running_loop().call_soon(self.pull_rate_limit_resumes, "cổng hạn mức mở sớm")
            except RuntimeError:
                self.pull_rate_limit_resumes("cổng hạn mức mở sớm")
            return
        if ev.type != "run.failed" or not ev.run_id or ev.source != "hub":
            return
        try:
            asyncio.get_running_loop().call_soon(self.consider, ev.run_id)
        except RuntimeError:
            pass

    def consider(self, run_id: str) -> str | None:
        """Quyết định cho run vừa kết thúc; trả trạng thái (`scheduled|exhausted|None`)."""
        run = self.hub.store.get_run(run_id)
        if run is None or not self.cfg("auto_resume_enabled") or run.get("task_id") or run.get("continued_in_run_id"):
            return None
        if (run.get("kind") or "adhoc") not in (self.cfg("auto_resume_kinds") or []):
            return None
        cause = transient_cause(run)
        if cause is None or cause == "daemon_restart":
            return None
        fb = getattr(self.hub, "fallback", None)
        if cause in PROVIDER_CAUSES:
            if fb is None or (run.get("provider") or "cloud") != "ollama":
                return None
            decision = fb.consider_adhoc(run, cause)
            if decision != "resume":
                return decision
            if self.exhausted(run, cause):  # (c) hết trần resume cùng provider → session cloud MỚI (handoff) nếu được
                return "fallback" if fb.handoff(run, cause) is not None else "exhausted"
        elif self.exhausted(run, cause):
            return "exhausted"
        att = chain_attempts(self.hub.store, run)
        delay = min(float(self.cfg("auto_resume_backoff_s") or 0) * (2 ** att), float(self.cfg("auto_resume_backoff_max_s") or 0))
        if cause == "rate_limit":
            reset, _ = self.hub.dispatcher.resume_reset(run)  # run của tài khoản cũ (người đã đổi) → không chờ reset của nó
            if reset is not None:
                delay = max(delay, (reset - datetime.now(timezone.utc)).total_seconds())
        self._persist(run_id, time.time() + delay)
        self._arm(run_id, delay)
        mx = int(self.cfg("auto_resume_max_attempts") or 0)
        if cause == "timeout":  # cùng trần với `exhausted` (trần riêng cho quá giờ)
            mx = min(mx, int(self.cfg("auto_resume_timeout_max_attempts") or 0))
        self._event(run, "scheduled", cause=cause, attempt=attempt_no(self.hub.store, run, cause), max_attempts=mx, delay_s=round(delay, 1))
        return "scheduled"

    # -- lịch hẹn (bền qua restart)
    def _pending(self) -> dict[str, float]:
        return dict(self.hub.store.state_get("auto_resume_pending", {}) or {})

    def _persist(self, run_id: str, due: float | None) -> None:
        p = self._pending()
        if due is None:
            p.pop(run_id, None)
        else:
            p[run_id] = due
        self.hub.store.state_set("auto_resume_pending", p)

    def _arm(self, run_id: str, delay: float) -> None:
        old = self._handles.pop(run_id, None)
        if old:
            old.cancel()
        try:
            self._handles[run_id] = asyncio.get_running_loop().call_later(max(0.0, delay), self.fire, run_id)
        except RuntimeError:
            pass

    def on_account_switched(self, from_: Any = None, to: Any = None, *, relogin: bool = False) -> list[str]:
        """NGƯỜI vừa đổi tài khoản Claude (event `account.switched`): lượt tự resume đang hẹn vì `rate_limit` chạy NGAY
        (tài khoản mới không bị hạn mức của tài khoản cũ). Các nguyên nhân khác giữ lịch cũ. KHÔNG tự đổi tài khoản.
        Không kéo sớm khi chọn lại đúng tài khoản đang dùng (from == to) hoặc cổng hạn mức của tài khoản mới còn đóng — chạy
        vào hạn mức đã biết chỉ đốt lượt tự resume. `relogin`: khoá như cũ (`machine`) nhưng người vừa đăng nhập lại CLI của
        máy bằng tài khoản khác → coi như đã đổi."""
        if to is not None and from_ == to and not relogin:
            return []
        return self.pull_rate_limit_resumes("đổi tài khoản Claude")

    def pull_rate_limit_resumes(self, why: str) -> list[str]:
        """Lượt tự resume đang hẹn vì `rate_limit` chạy NGAY — chỉ khi cổng hạn mức của tài khoản đang dùng đang mở."""
        if self.hub.dispatcher.gate_peek() is not None:
            return []
        now = time.time()
        moved: list[str] = []
        for rid, due in self._pending().items():
            if float(due) <= now:
                continue
            run = self.hub.store.get_run(rid)
            if run is None or transient_cause(run) != "rate_limit":
                continue
            self._persist(rid, now)
            self._arm(rid, 0)
            moved.append(rid)
        if moved:
            log.info("%s: %d lượt tự resume (rate_limit) chạy sớm", why, len(moved))
        return moved

    def start(self) -> None:
        """Hub.start: hẹn lại các lượt resume đã lên lịch trước khi daemon dừng."""
        now = time.time()
        for rid, due in self._pending().items():
            self._arm(rid, float(due) - now)

    def cancel(self, run_id: str) -> bool:
        """Người dừng/huỷ run đã kết thúc đang chờ tự resume (`run.stop`): bỏ lịch hẹn, event `skipped` + audit có người gọi.
        False nếu run không có lịch hẹn."""
        if run_id not in self._pending():
            return False
        h = self._handles.pop(run_id, None)
        if h:
            h.cancel()
        self._persist(run_id, None)
        run = self.hub.store.get_run(run_id)
        if run is not None:
            from .auth import current_caller

            c = current_caller()
            actor = f"agent:{c.agent_id}" if c is not None and c.is_agent else "human"
            self._event(run, "skipped", cause=transient_cause(run) or "unknown", reason="người huỷ lượt tự resume đã hẹn",
                        _actor=actor, _channel=c.via if c is not None else "internal")
        return True

    def stop(self) -> None:
        for h in self._handles.values():
            h.cancel()
        self._handles.clear()

    @traced("auto_resume")  # L2: điểm vào nội bộ → req_id mới (cha = mã đang bind)
    def fire(self, run_id: str) -> dict[str, Any] | None:
        self._handles.pop(run_id, None)
        self._persist(run_id, None)
        run = self.hub.store.get_run(run_id)
        if run is None:
            return None
        cause = transient_cause(run) or "unknown"
        reason = self._block_reason(run)
        if reason:
            self._event(run, "skipped", cause=cause, reason=reason)
            return None
        if cause in PROVIDER_CAUSES and self._provider_defer(run, cause):
            return None
        att = attempt_no(self.hub.store, run, cause)
        rr = f"{AUTO_REASON}{cause}"
        budget = chain_budget_left(self.hub.store, run)
        if budget is not None and budget <= 0:
            self._event(run, "skipped", cause=cause, reason="chuỗi tự resume đã tiêu hết ngân sách của run gốc")
            return None
        try:
            if run.get("started_at") and run.get("session_id"):
                nr = self.hub.runs.submit(run["agent_id"], AUTO_RESUME_PROMPT.format(cause=cause), cwd=run.get("cwd"), budget_usd=budget,
                                          model=run.get("model"), kind=run.get("kind") or "adhoc", resume_session_id=run["session_id"],
                                          parent_run_id=run["id"], resume_reason=rr)
            else:
                nr = self.hub.runs.submit(run["agent_id"], run.get("prompt") or "", cwd=run.get("cwd"), budget_usd=budget,
                                          model=run.get("model"), kind=run.get("kind") or "adhoc", parent_run_id=run["id"], resume_reason=rr)
        except HubError as e:  # ngân sách, ESTOP, chưa đăng nhập… → không resume
            self._event(run, "skipped", cause=cause, reason=e.message)
            return None
        self.hub.store.update_run(run["id"], {"continued_in_run_id": nr["id"]})
        self._event(run, "started", cause=cause, attempt=att, new_run_id=nr["id"])
        self.hub.publish(make_event("run.resumed", run["agent_id"], {"from_run_id": run["id"], "run_id": nr["id"], "reason": rr, "attempt": att},
                                    run_id=run["id"], session_id=run.get("session_id")))
        return nr

    def _provider_defer(self, run: dict[str, Any], cause: str) -> bool:
        """(PR3 §4.3 c) Resume CÙNG provider chỉ khi Ollama dùng được. Còn down → hoãn (KHÔNG tạo run → không tiêu suất); down quá
        `runtime.ollama.fallback_after_s` kể từ lúc run hỏng → session cloud MỚI (handoff) nếu không local_only và cloud nhận được.
        True = đã xử lý (hoãn hoặc handoff), không resume lúc này."""
        fb = getattr(self.hub, "fallback", None)
        if fb is None:
            return False
        agent = self.hub.store.get_agent(run["agent_id"]) or {}
        code = fb.ollama_unavailable(fb.tag_for(agent, run.get("model")))
        if code is None:
            return False
        if fb.handoff_due(run):
            nr = fb.handoff(run, cause)
            if nr is not None:
                self._event(run, "started", cause=cause, attempt=chain_attempts(self.hub.store, run) + 1, new_run_id=nr["id"], fallback=True)
                return True
        first = run["id"] not in self._deferred
        self._deferred.add(run["id"])
        delay = PROVIDER_DEFER_S
        self._persist(run["id"], time.time() + delay)
        self._arm(run["id"], delay)
        if first:
            self._event(run, "deferred", cause=cause, reason="model local chưa dùng được — hoãn, không tiêu lượt tự resume")
        return True

    def _block_reason(self, run: dict[str, Any]) -> str | None:
        if not self.cfg("auto_resume_enabled"):
            return "auto_resume tắt"
        if run.get("continued_in_run_id"):
            return f"đã tiếp tục ở run {run['continued_in_run_id']}"
        if self.hub.runs.estop.get("on"):
            return "ESTOP đang bật"
        ag = self.hub.store.get_agent(run["agent_id"])
        if ag is None or ag.get("archived_at") or ag.get("deleted_at") or ag["status"] == "paused":
            return "agent tạm dừng/đã xoá"
        if run.get("session_id"):
            busy = self.hub.store.conn.execute("SELECT id FROM runs WHERE session_id=? AND status IN ('queued','running','waiting_human') LIMIT 1",
                                               (run["session_id"],)).fetchone()
            if busy:
                return f"session đang bận (run {busy[0]})"
            # người đã `run continue` session này và run đó đã xong trước lúc tới hạn → resume nữa là làm lại việc
            newer = self.hub.store.conn.execute("SELECT id FROM runs WHERE session_id=? AND id<>? AND queued_at>? ORDER BY queued_at LIMIT 1",
                                                (run["session_id"], run["id"], run.get("ended_at") or run.get("queued_at") or "")).fetchone()
            if newer:
                return f"session đã được tiếp tục ở run {newer[0]}"
        from .workspace import resume_conflicts

        if resume_conflicts(run):
            return "file của run đã bị sửa sau khi dừng"
        return None


# ============================================================================ thống kê run treo / quá giờ
DURATION_BUCKETS = ((60, "<1 phút"), (600, "1–10 phút"), (1800, "10–30 phút"), (3600, "30–60 phút"), (float("inf"), "≥1 giờ"))


def _secs(a: str | None, b: str | None) -> float | None:
    try:
        return (datetime.fromisoformat(b.replace("Z", "+00:00")) - datetime.fromisoformat(a.replace("Z", "+00:00"))).total_seconds()  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        return None


def _open_tool(conn: Any, run_id: str) -> str | None:
    """Tool đang chạy dở lúc run dừng: tool.start cuối chưa có tool.complete cùng id."""
    done: set[str] = set()
    for typ, p in conn.execute("SELECT type, payload FROM events WHERE run_id=? AND type IN ('tool.start','tool.complete') ORDER BY epoch DESC, seq DESC",
                               (run_id,)):
        try:
            d = json.loads(p) or {}
        except (TypeError, ValueError):
            continue
        tid = d.get("tool_id")
        if typ == "tool.complete":
            done.add(tid)
        elif tid not in done:
            return d.get("name") or "?"
    return None


def hang_stats(conn: Any, since: str, *, top: int = 8) -> dict[str, Any]:
    """Run `timed_out|interrupted|crashed` từ `since`: tổng, theo outcome/agent/kind/tool đang dở/thời lượng + kết quả tự resume."""
    rows = conn.execute(f"SELECT id, agent_id, kind, outcome, started_at, ended_at FROM runs WHERE outcome IN ({','.join('?' * len(HANG_OUTCOMES))}) "
                        "AND queued_at >= ?", (*HANG_OUTCOMES, since)).fetchall()
    by: dict[str, Counter[str]] = {k: Counter() for k in ("outcome", "agent", "kind", "tool", "duration")}
    for r in rows:
        by["outcome"][r["outcome"]] += 1
        by["agent"][r["agent_id"]] += 1
        by["kind"][r["kind"] or "adhoc"] += 1
        by["tool"][_open_tool(conn, r["id"]) or "(không có tool dở)"] += 1
        s = _secs(r["started_at"], r["ended_at"])
        by["duration"][next(lbl for lim, lbl in DURATION_BUCKETS if s is not None and s < lim) if s is not None else "(chưa start)"] += 1
    total = conn.execute("SELECT COUNT(*) FROM runs WHERE queued_at >= ?", (since,)).fetchone()[0]
    auto = Counter(r[0] for r in conn.execute("SELECT resume_reason FROM runs WHERE queued_at >= ? AND (resume_reason LIKE 'auto_resume:%' "
                                              "OR resume_reason='daemon_restart')", (since,)))
    return {"since": since, "hung": len(rows), "runs_total": total,
            **{f"by_{k}": [{"key": kk, "count": v} for kk, v in c.most_common(top)] for k, c in by.items()},
            "auto_resumed": dict(auto)}
