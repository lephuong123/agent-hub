"""Eval gate (FR-LN-10) — hợp đồng với M4-A (docs/plan/M4.md mục "Hợp đồng" 1–2).

API (async, chạy trong event loop của daemon; `hub.evals` = `EvalService`, `hub.evals.gate` = `EvalGate`):
- `await gate.check(proposal) -> GateVerdict` — TRƯỚC khi áp dụng L3 (cấu hình agent…). Chạy golden task của agent với
  trạng thái HIỆN TẠI (baseline, có cache) và trạng thái ỨNG VIÊN (bản sao tạm của agent home + proposal), N lần/task,
  so điểm trung bình: tụt > `eval.drop_threshold` → `eval_failed` (+ Signal `failure` cho review). Không có golden task →
  `deferred_no_eval` + `golden.suggested` kèm run ứng viên (Q-23, vào digest + Slack). Không bao giờ đụng home thật.
- `await gate.post_apply(entry, auto_rollback=True) -> GateVerdict` — SAU khi áp dụng L2 (ngay) / L1 (theo lô hằng ngày,
  `run_batch_l1`). Trước = dựng lại trạng thái trước entry trên bản sao (hoặc điểm cache gần nhất); sau = trạng thái thật
  hiện tại (chép sang bản sao). Tụt → B TỰ rollback entry qua `learning.ledger.rollback(id, actor="eval_gate", …)`
  (A KHÔNG rollback lại lần nữa) — CHỈ entry do vòng học/agent tạo; entry của NGƯỜI chỉ cảnh báo (`regression.detected`
  `human_change`, cờ `human_change`). Không golden → `deferred_no_eval` (A gắn cờ `unevaluated`).
- `GateVerdict{status: passed|eval_failed|deferred_no_eval, scores, eval_id, reason, cost_usd, flags, rolled_back}`.

Ngân sách: `eval.budget_usd` cho cả lần gate (mọi run eval + judge), `eval.run_budget_usd` mỗi run; hết ngân sách giữa chừng
→ chấm trên các mẫu đã có, thiếu cặp trước/sau → `deferred_no_eval` (reason `eval_incomplete`).
Run eval là run `kind=eval` của chính agent (vào ngân sách ngày), `--no-session-persistence`, workspace scratch trong bản sao.

Golden MEMORY (`checker.kind = memory_recall`, `memory_golden.py`): không chạy run, chấm truy hồi trên bản chụp graph của bản sao
(recall@k × (1 − stale-fact-rate), thăm dò đầu độc → 0) — miễn phí, tất định. Chọn task theo đích (`_tasks_for`): lô entry TOÀN
`graph` → chỉ task memory (nếu có; không có thì task thường); đích khác → chỉ task thường (task memory không đổi điểm khi graph không
đổi, chỉ làm loãng mức tụt). `scores.memory` = recall@k / stale-rate trung bình của các mẫu memory vừa chạy.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import Blocked, HubError
from ..events import make_event
from ..store import now_iso
from . import overlay as ov
from .checkers import EvalOutput, Grade, grade_deterministic
from .judge import judge
from .memory_golden import grade_memory, is_memory_task, summarize

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..hub import Hub

VARIANTS_CURRENT = ("baseline", "after", "manual")

# Eval hỏng 74 % (2026-12, docs/dev-notes/M4-B.md): mẫu kết thúc vì lý do MÔI TRƯỜNG không nói gì về chất lượng cấu hình —
# không tính điểm 0 (trước đây kéo điểm ứng viên xuống → eval_failed/rollback giả), dừng lấy mẫu tiếp của lần gate (mẫu sau cũng
# sẽ hỏng y hệt) và trả `deferred_no_eval` + cờ `inconclusive`. `failed`/`crashed`/`timed_out` thường vẫn là điểm 0 (có thể do ứng viên).
INCONCLUSIVE_OUTCOMES = ("rate_limited", "not_started", "waiting_human", "cancelled", "interrupted")
INCONCLUSIVE_FAIL_CODES = ("provider_unavailable",)


def inconclusive_reason(outcome: str, res: dict[str, Any] | None = None) -> str | None:
    """Lý do mẫu eval "không kết luận được" (môi trường), None = mẫu chấm điểm bình thường."""
    if outcome in INCONCLUSIVE_OUTCOMES:
        return outcome
    if outcome in ("failed", "crashed") and res:
        if res.get("fail_code") in INCONCLUSIVE_FAIL_CODES:
            return str(res["fail_code"])
        from ..runs import AUTH_PATTERNS

        if AUTH_PATTERNS.search(str(res.get("error") or "")):
            return "auth"
    return None


def _aborted(res: dict[str, dict[str, Any]]) -> str | None:
    return next((s["aborted"] for s in res.values() if s.get("aborted")), None)


def _no_completed_run(res: dict[str, dict[str, Any]], tasks: list[dict[str, Any]]) -> bool:
    """Mọi mẫu CÓ RUN (bỏ task memory) đều không hoàn tất và không có điểm cache → kiểm hạ tầng, không chạy biến thể kia."""
    slots = [res[t["id"]] for t in tasks if not is_memory_task(t) and t["id"] in res]
    return bool(slots) and all((s.get("completed") or 0) == 0 and (s.get("cached") or 0) == 0 for s in slots)


INCONCLUSIVE_VI = {"rate_limited": "chạm giới hạn lượt dùng Claude", "not_started": "run eval không khởi chạy được (ESTOP/ngân sách/agent tạm dừng)",
                   "waiting_human": "run eval dừng chờ duyệt", "cancelled": "run eval bị huỷ", "interrupted": "run eval bị ngắt (daemon khởi động lại)",
                   "auth": "claude mất đăng nhập", "provider_unavailable": "model local không phản hồi"}


def _inconclusive_verdict(why: str, before: dict[str, Any], after: dict[str, Any], budget: "_Budget", flags: list[str] | None = None) -> "GateVerdict":
    return GateVerdict("deferred_no_eval", {"per_task": EvalGate._per_task(before, after)},
                       reason=f"inconclusive: {why} — {INCONCLUSIVE_VI.get(why, why)}; không tính là hồi quy, thử lại sau",
                       cost_usd=round(budget.spent, 6), flags=[*(flags or []), "inconclusive"])


def _uses_judge(spec: Any) -> bool:
    """Checker (kể cả lồng trong `all`) có chấm bằng LLM judge (`llm_judge` → lượt một-lần `eval_judge`)."""
    if not isinstance(spec, dict):
        return False
    return spec.get("kind") == "llm_judge" or any(_uses_judge(s) for s in spec.get("checks") or ())


@dataclass
class GateVerdict:
    status: str  # passed | eval_failed | deferred_no_eval
    scores: dict[str, Any] = field(default_factory=dict)
    eval_id: str | None = None
    reason: str = ""
    cost_usd: float = 0.0
    flags: list[str] = field(default_factory=list)
    rolled_back: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    # tiện cho bên gọi dùng như dict
    def get(self, k: str, default: Any = None) -> Any:
        return getattr(self, k, default)

    def __getitem__(self, k: str) -> Any:
        return getattr(self, k)


def _mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


class _Budget:
    def __init__(self, total: float | None) -> None:
        self.total = total
        self.spent = 0.0

    def left(self) -> float | None:
        return None if self.total is None else round(self.total - self.spent, 6)

    def exhausted(self) -> bool:
        return self.total is not None and self.spent >= self.total - 1e-9


class EvalGate:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------ settings
    def cfg(self) -> dict[str, Any]:
        return dict(self.hub.config.get("eval") or {})

    def _lock(self, agent_id: str) -> asyncio.Lock:
        if agent_id not in self._locks:
            self._locks[agent_id] = asyncio.Lock()
        return self._locks[agent_id]

    @property
    def golden(self):
        return self.hub.evals.golden

    def _tasks_for(self, agent_id: str, targets: list[str] | None) -> list[dict[str, Any]]:
        """Golden task cho một lần gate theo đích thay đổi (None = mọi task — `eval run` thủ công)."""
        tasks = self.golden.active_for(agent_id)
        from ..privacy import label_of, run_label

        if not label_of((self.hub.store.get_agent(agent_id) or {}).get("data_policy")):
            # plan-local-models PR5: golden lấy từ run mang nhãn local_only không chạy/chấm trên cloud (agent đã hạ mức)
            tasks = [t for t in tasks if not (t.get("source_run_id") and run_label(self.hub.store, t["source_run_id"]))]
        if targets is None:
            return tasks
        mem = [t for t in tasks if is_memory_task(t)]
        other = [t for t in tasks if not is_memory_task(t)]
        if targets and all(t == "graph" for t in targets):
            # run eval KHÔNG thấy graph (không prefetch trong eval_overlay; memory_recall chỉ khi có skill) → task thường không đo
            # được thay đổi graph. Không có task memory → [] (deferred_no_eval + cờ `unevaluated`, ngưỡng hồi quy chặt H-17),
            # không đốt ngân sách eval vào run nhìn không thấy graph.
            return mem
        if "graph" in targets:  # lô trộn (MEMORY.md + graph cùng ngày): task memory (miễn phí, tất định) chấm phần graph
            return other + mem
        return other

    def _agent_budget(self, agent: dict[str, Any]) -> float | None:
        c = self.cfg()
        learning = agent.get("learning")
        if isinstance(learning, str):
            try:
                learning = json.loads(learning)
            except json.JSONDecodeError:
                learning = None
        v = (learning or {}).get("eval_budget_usd") if isinstance(learning, dict) else None
        return float(v if v is not None else c.get("budget_usd")) if (v is not None or c.get("budget_usd") is not None) else None

    def _paused(self, agent: dict[str, Any], tasks: list[dict[str, Any]] | None = None) -> str | None:
        """plan-reply-ux D2: không chạy eval khi chắc chắn mọi run eval sẽ bị chặn — `claude` chưa đăng nhập (agent chạy cloud) hoặc loại
        "eval" đang ngắt mạch. Trước đây mỗi mẫu bị Blocked → điểm 0 hàng loạt (464 run eval lỗi đăng nhập trong 3 ngày).
        F6: golden task chấm bằng LLM judge + loại `eval_judge` đang ngắt → judge bị bỏ lượt (điểm 0 giả) → cũng hoãn cả lần gate."""
        kb = getattr(self.hub, "kind_breaker", None)
        if kb is not None and kb.paused("eval"):
            return "kind_paused: loại việc eval đang tạm dừng vì lỗi lặp lại (runs.kind_breaker)"
        if kb is not None and any(_uses_judge(t.get("checker")) for t in tasks or ()) and kb.paused("eval_judge"):
            return "kind_paused: loại việc eval_judge đang tạm dừng vì lỗi lặp lại (runs.kind_breaker)"
        if getattr(self.hub.runs, "auth_block", None):
            from ..providers import planned_provider

            if planned_provider(self.hub, agent) == "cloud":
                return "auth_block: claude chưa đăng nhập — hoãn eval tới khi đăng nhập lại"
        return None

    # ------------------------------------------------------------------ public API
    async def check(self, proposal: dict[str, Any]) -> GateVerdict:
        p = dict(proposal.model_dump() if hasattr(proposal, "model_dump") else proposal)
        agent_id = p.get("agent_id") or (p.get("owner_id") if p.get("scope", "agent") == "agent" else None)
        if not agent_id:
            return GateVerdict("deferred_no_eval", reason="scope_not_supported: eval trước áp dụng cho team/global/USER thuộc M5")
        if not self.cfg().get("enabled", True):
            return GateVerdict("deferred_no_eval", reason="eval_disabled (eval.enabled=false)")
        agent = self.hub.agents.get_row(agent_id)
        from ..privacy import label_of, proposal_label

        if not label_of(agent.get("data_policy")) and proposal_label(self.hub, p):
            # plan-local-models PR5: ứng viên mang nhãn local_only không được dựng vào run eval của agent chạy cloud (golden + judge cloud)
            return GateVerdict("deferred_no_eval", reason="local_only: thay đổi mang nhãn riêng tư — không eval trên agent chạy cloud")
        tasks = self._tasks_for(agent_id, [str(p.get("target") or "")])
        why = self._paused(agent, tasks) if tasks and not all(is_memory_task(t) for t in tasks) else None
        if why:
            return GateVerdict("deferred_no_eval", reason=why)
        if not tasks:
            self.golden.suggest(agent_id, reason="deferred_no_eval", proposal_id=p.get("id"))
            return GateVerdict("deferred_no_eval", reason="no_golden_tasks: agent chưa có golden task (Q-23) — đã gợi ý run ứng viên")
        async with self._lock(agent_id):
            eval_id = self._open("check", agent_id, proposal_id=p.get("id"), entries=None, detail={"target": p.get("target"), "target_ref": p.get("target_ref"), "op": p.get("op")})
            tmp = self._tmp(eval_id)
            budget = _Budget(self._agent_budget(agent))
            try:
                src = Path(agent["home_path"])
                base_home = ov.make_home(src, tmp / "baseline", hub=self.hub, agent_id=agent_id)
                base_cfg = ov.base_config(agent)
                cand_home = ov.make_home(src, tmp / "candidate", hub=self.hub, agent_id=agent_id)
                cand_cfg = ov.base_config(agent)
                try:
                    ov.materialize(self.hub, cand_home, cand_cfg, p)
                except (HubError, OSError) as e:
                    return self._close(eval_id, GateVerdict("eval_failed", reason=f"không dựng được cấu hình ứng viên: {e}"[:300]), agent_id)
                before = await self._eval_variant(eval_id, agent, tasks, base_home, base_cfg, "baseline", budget)
                why = _aborted(before)
                if why:  # môi trường hỏng: không chạy ứng viên (trước đây chạy đủ cả hai biến thể → gấp đôi số run lỗi)
                    return self._close(eval_id, _inconclusive_verdict(why, before, {}, budget), agent_id)
                if _no_completed_run(before, tasks):
                    return self._close(eval_id, GateVerdict("deferred_no_eval", {"per_task": self._per_task(before, {})},
                                                            reason="baseline_runs_failed: mọi run baseline lỗi — kiểm hạ tầng (không chạy ứng viên)",
                                                            cost_usd=round(budget.spent, 6)), agent_id)
                after = await self._eval_variant(eval_id, agent, tasks, cand_home, cand_cfg, "candidate", budget)
                why = _aborted(after)
                if why:
                    return self._close(eval_id, _inconclusive_verdict(why, before, after, budget), agent_id)
                v = self._compare(before, after, budget)
                self._memory_scores(v, before, after)
                if v.status == "eval_failed":
                    from ..learning_ops.ports import record_signal

                    record_signal(self.hub, agent_id, "failure", {"source": "eval_gate", "proposal_id": p.get("id"), "eval_id": eval_id,
                                                                  "before": v.scores.get("before"), "after": v.scores.get("after"), "target": p.get("target"), "target_ref": p.get("target_ref")})
                return self._close(eval_id, v, agent_id)
            except asyncio.CancelledError:
                self._close(eval_id, GateVerdict("deferred_no_eval", reason="cancelled"), agent_id)
                raise
            except Exception as e:  # lỗi hạ tầng: không chặn vĩnh viễn, hoãn
                log.warning("eval gate lỗi hạ tầng — hoãn (deferred_no_eval)", exc_info=True)
                return self._close(eval_id, GateVerdict("deferred_no_eval", reason=f"eval_error: {e!r}"[:300]), agent_id)
            finally:
                self._cleanup(tmp)

    async def post_apply(self, entry: dict[str, Any], *, auto_rollback: bool = True) -> GateVerdict:
        return await self.post_apply_batch([entry], auto_rollback=auto_rollback, kind="post_apply")

    async def post_apply_batch(self, entries: list[dict[str, Any]], *, auto_rollback: bool = True, kind: str = "batch") -> GateVerdict:
        from ..learning_ops.ports import ledger_rollback, normalize_entry

        ents = sorted((normalize_entry(e) for e in entries), key=lambda e: e.get("applied_at") or "")
        if not ents:
            return GateVerdict("passed", reason="không có entry")
        agent_id = ents[0].get("agent_id")
        if not agent_id or any(e.get("agent_id") != agent_id for e in ents):
            return GateVerdict("deferred_no_eval", reason="post_apply theo lô chỉ cho entry của một agent")
        ids = [str(e.get("id")) for e in ents]
        if not self.cfg().get("enabled", True):
            return GateVerdict("deferred_no_eval", reason="eval_disabled", flags=["unevaluated"])
        agent = self.hub.agents.get_row(agent_id)
        tasks = self._tasks_for(agent_id, [str(e.get("target") or "") for e in ents])
        why = self._paused(agent, tasks) if tasks and not all(is_memory_task(t) for t in tasks) else None
        if why:  # không ghi eval_entry_log: entry vẫn được lô sau chấm khi hết chặn
            return GateVerdict("deferred_no_eval", reason=why, flags=["unevaluated"])
        if not tasks:
            self._log_entries(ids, None, "deferred_no_eval")
            self._maybe_suggest(agent_id, ents)
            return GateVerdict("deferred_no_eval", reason="no_golden_tasks", flags=["unevaluated"])
        async with self._lock(agent_id):
            eval_id = self._open(kind, agent_id, proposal_id=ents[-1].get("proposal_id"), entries=ids, detail={"targets": [f"{e.get('target')}:{e.get('target_ref')}" for e in ents]})
            tmp = self._tmp(eval_id)
            budget = _Budget(self._agent_budget(agent))
            try:
                src = Path(agent["home_path"])
                after_home = ov.make_home(src, tmp / "after", hub=self.hub, agent_id=agent_id)
                after_cfg = ov.base_config(agent)
                before_home = ov.make_home(src, tmp / "before", hub=self.hub, agent_id=agent_id)
                before_cfg = ov.base_config(agent)
                rebuilt = all(ov.materialize_before(self.hub, before_home, before_cfg, e) for e in reversed(ents))
                after = await self._eval_variant(eval_id, agent, tasks, after_home, after_cfg, "after", budget)
                why = _aborted(after)
                if why:  # không ghi eval_entry_log: lô sau chấm lại khi môi trường ổn (không bao giờ rollback vì lỗi môi trường)
                    return self._close(eval_id, _inconclusive_verdict(why, {}, after, budget, ["unevaluated"]), agent_id)
                if rebuilt:
                    before = await self._eval_variant(eval_id, agent, tasks, before_home, before_cfg, "before", budget)
                    why = _aborted(before)
                    if why:
                        return self._close(eval_id, _inconclusive_verdict(why, before, after, budget, ["unevaluated"]), agent_id)
                else:
                    before = self._cached_before(agent_id, tasks, ents[0].get("applied_at"))
                if before:
                    v = self._compare(before, after, budget)
                else:  # không có mốc trước: dùng ngưỡng tuyệt đối
                    a = _mean([t["mean"] for t in after.values() if t["mean"] is not None])
                    floor = float(self.cfg().get("min_score_abs", 0.5))
                    if a is None:
                        v = GateVerdict("deferred_no_eval", reason="eval_incomplete", flags=["unevaluated"])
                    else:
                        v = GateVerdict("passed" if a >= floor else "eval_failed", {"before": None, "after": round(a, 4), "drop": None, "per_task": self._per_task({}, after)},
                                        reason=f"no_baseline: so với ngưỡng tuyệt đối {floor}")
                self._memory_scores(v, before or {}, after)
                v.cost_usd = round(budget.spent, 6)
                if v.status == "eval_failed" and auto_rollback:
                    from ..learning_ops.ports import is_auto_change

                    reason = f"eval tụt {_fmt(v.scores.get('before'))} → {_fmt(v.scores.get('after'))} (eval {eval_id})"
                    human = [e for e in ents if not is_auto_change(e)]
                    if human:  # thay đổi của NGƯỜI: không bao giờ tự rollback — chỉ cảnh báo (digest/Slack)
                        v.flags.append("human_change")
                        v.reason = (v.reason + f"; {len(human)} thay đổi của người không tự rollback").strip("; ")
                        self.hub.publish(make_event("regression.detected", agent_id, {
                            "ledger_entry_id": str(human[-1].get("id")), "rolled_back": False, "human_change": True, "actor": human[-1].get("actor"),
                            "source": "eval_gate", "reason": f"{reason} — thay đổi do người tạo, KHÔNG tự rollback",
                            "hint": f"cfharness learn rollback {human[-1].get('id')}"}))
                    for e in reversed(ents):
                        if e.get("rolled_back") or not is_auto_change(e):
                            continue
                        r = await ledger_rollback(self.hub, str(e["id"]), actor="eval_gate", reason=reason)
                        if r.get("ok", True) and not r.get("error"):
                            v.rolled_back.append(str(e["id"]))
                        elif r.get("human_change"):  # H-04: người đã sửa đích sau entry → Ledger không ghi, đã cảnh báo
                            if "human_change" not in v.flags:
                                v.flags.append("human_change")
                            v.reason = (v.reason + f"; không tự rollback {e['id']}: người đã sửa đích sau entry").strip("; ")
                        else:
                            v.reason = (v.reason + f"; rollback {e['id']} lỗi: {r.get('error')}").strip("; ")
                self._log_entries(ids, eval_id, v.status)
                return self._close(eval_id, v, agent_id)
            except asyncio.CancelledError:
                self._close(eval_id, GateVerdict("deferred_no_eval", reason="cancelled"), agent_id)
                raise
            except Exception as e:
                log.warning("eval sau áp dụng lỗi hạ tầng — hoãn (deferred_no_eval)", exc_info=True)
                return self._close(eval_id, GateVerdict("deferred_no_eval", reason=f"eval_error: {e!r}"[:300], flags=["unevaluated"]), agent_id)
            finally:
                self._cleanup(tmp)

    async def run_batch_l1(self, *, since: str | None = None) -> list[dict[str, Any]]:
        """Eval theo lô hằng ngày cho entry L1 chưa chấm (FR-LN-10). Tụt → rollback cả lô của agent đó."""
        from ..learning_ops.ports import ledger_list

        since = since or (datetime.now(timezone.utc) - timedelta(days=int(self.cfg().get("batch_lookback_days", 2)))).isoformat()
        rows = await ledger_list(self.hub, risk_class="L1", since=since)
        done = {r[0] for r in self.hub.store.conn.execute("SELECT entry_id FROM eval_entry_log")}
        groups: dict[tuple[str, bool], list[dict[str, Any]]] = {}
        for e in rows:
            if e.get("rolled_back") or e.get("is_rollback") or str(e.get("id")) in done or not e.get("agent_id"):
                continue
            # graph tách lô riêng: chấm bằng task memory (run eval không thấy graph); eval_failed của lô này không kéo theo
            # rollback MEMORY.md/skill và ngược lại
            groups.setdefault((e["agent_id"], e.get("target") == "graph"), []).append(e)
        out = []
        for (agent_id, _graph), ents in groups.items():
            v = await self.post_apply_batch(ents, kind="batch")
            if v.status == "deferred_no_eval" or "unevaluated" in (v.flags or []):
                self._mark_unevaluated([str(e["id"]) for e in ents])  # H-17: L1 không chấm được → ngưỡng hồi quy chặt hơn
            out.append({"agent_id": agent_id, "entries": [e["id"] for e in ents], **v.to_dict()})
        self.hub.store.state_set("eval.last_batch", {"at": now_iso(), "agents": len(out)})
        return out

    def _mark_unevaluated(self, ids: list[str]) -> None:
        """Gắn cờ `unevaluated` vào `ledger_entries.flags` (trường được phép cập nhật) và `regression_watch.unevaluated`
        (watch đã có hoặc tạo sau đều thấy cờ) — FR-LN-10/17."""
        conn = self.hub.store.conn
        for eid in ids:
            r = conn.execute("SELECT flags FROM ledger_entries WHERE id=?", (eid,)).fetchone()
            if r is None:
                continue
            try:
                flags = json.loads(r[0] or "[]")
            except (TypeError, ValueError):
                flags = []
            if "unevaluated" not in flags:
                conn.execute("UPDATE ledger_entries SET flags=? WHERE id=?", (json.dumps([*flags, "unevaluated"]), eid))
            conn.execute("UPDATE regression_watch SET unevaluated=1 WHERE entry_id=?", (eid,))

    async def run_manual(self, agent_id: str, *, n: int | None = None, task_ids: list[str] | None = None) -> dict[str, Any]:
        """`cfharness eval run <agent>`: chấm trạng thái hiện tại (không so sánh, không áp dụng gì). Loại `eval`/`eval_judge` đang ngắt mạch
        hoặc `claude` chưa đăng nhập (`_paused`) → `Blocked` ngay, không mở lượt eval chấm 0 giả."""
        agent = self.hub.agents.get_row(agent_id)
        tasks = [t for t in self.golden.active_for(agent_id) if not task_ids or t["id"] in task_ids]
        if not tasks:
            raise HubError(f"agent '{agent_id}' chưa có golden task — `cfharness golden add {agent_id} …`")
        why = self._paused(agent, tasks)  # cùng điều kiện với gate: chạy lúc này chỉ ra điểm 0 giả (run eval/judge bị chặn)
        if why:
            code, _, text = why.partition(": ")
            raise Blocked(f"chưa chấm được lúc này — {text}", data={"eval_paused": code})
        async with self._lock(agent_id):
            eval_id = self._open("manual", agent_id, proposal_id=None, entries=None, detail={"tasks": [t["id"] for t in tasks]})
            tmp = self._tmp(eval_id)
            budget = _Budget(self._agent_budget(agent))
            try:
                home = ov.make_home(Path(agent["home_path"]), tmp / "current", hub=self.hub, agent_id=agent["id"])
                res = await self._eval_variant(eval_id, agent, tasks, home, ov.base_config(agent), "manual", budget, n=n, use_cache=False)
                m = _mean([t["mean"] for t in res.values() if t["mean"] is not None])
                why = _aborted(res)
                if why:
                    v = _inconclusive_verdict(why, {}, res, budget)
                    v.scores["after"] = None if m is None else round(m, 4)
                else:
                    v = GateVerdict("passed", {"after": None if m is None else round(m, 4), "per_task": self._per_task({}, res)}, cost_usd=round(budget.spent, 6), reason="manual")
                self._memory_scores(v, {}, res)
                self._close(eval_id, v, agent_id)
                return {"eval_id": eval_id, "score": v.scores["after"], "per_task": v.scores["per_task"], "cost_usd": v.cost_usd,
                        **({"memory": v.scores["memory"]} if v.scores.get("memory") else {}),
                        **({"inconclusive": v.reason} if why else {})}
            finally:
                self._cleanup(tmp)

    # ------------------------------------------------------------------ core
    async def _eval_variant(self, eval_id: str, agent: dict[str, Any], tasks: list[dict[str, Any]], home: Path, cfg: dict[str, Any],
                            variant: str, budget: _Budget, *, n: int | None = None, use_cache: bool = True,
                            run_extra: dict[str, Any] | None = None, timeout_s: float | None = None,
                            deadline: float | None = None) -> dict[str, dict[str, Any]]:
        """`run_extra` / `timeout_s` / `deadline` (plan-local-models PR7, provider_qualify.py): provider + model của run eval
        (`{"provider", "model", "run_opts"}`), hạn mỗi run, hạn chót (giờ event loop) của cả lượt — mẫu sau hạn chót bị bỏ (`deadline_exceeded`)."""
        c = self.cfg()
        n = int(n or c.get("samples", 2))
        fp = ov.fingerprint(home, cfg, hub=self.hub, agent_id=agent["id"])  # gồm prompt thật + phiên bản tri thức team/global/USER
        cache_h = float(c.get("baseline_cache_h", 24))
        out: dict[str, dict[str, Any]] = {}
        for t in tasks:
            scores: list[float] = []
            completed = 0
            cached = self._cached(agent["id"], t, fp, cache_h) if (use_cache and variant in ("baseline", "after", "before")) else []
            for r in cached[:n]:
                scores.append(float(r["score"]))
                completed += 1 if r.get("outcome") == "completed" else 0
            out[t["id"]] = {"scores": scores, "cached": len(scores), "completed": completed, "fingerprint": fp}
        abort: str | None = None
        for i in range(n):
            for t in tasks:
                slot = out[t["id"]]
                if len(slot["scores"]) > i:
                    continue
                if abort is not None:  # môi trường hỏng: mẫu sau cũng hỏng y hệt — không đốt thêm run (không thử lại mù)
                    continue
                if budget.exhausted():
                    slot["budget_exhausted"] = True
                    continue
                if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                    slot["deadline_exceeded"] = True
                    continue
                g, outcome = await self._sample(eval_id, agent, t, home, cfg, variant, i, budget, fp, run_extra=run_extra, timeout_s=timeout_s)
                if is_memory_task(t):
                    slot.setdefault("memory", []).append(g.detail)
                why = (g.detail or {}).get("inconclusive")
                if why:  # không tính điểm 0 cho mẫu hỏng vì môi trường
                    slot["inconclusive"] = slot.get("inconclusive", 0) + 1
                    abort = str(why)
                    continue
                slot["scores"].append(g.score)
                slot["completed"] += 1 if outcome == "completed" else 0
        for slot in out.values():
            slot["mean"] = _mean(slot["scores"])
            if abort is not None:
                slot["aborted"] = abort
        return out

    async def _sample(self, eval_id: str, agent: dict[str, Any], t: dict[str, Any], home: Path, cfg: dict[str, Any], variant: str,
                      i: int, budget: _Budget, fp: str, *, run_extra: dict[str, Any] | None = None,
                      timeout_s: float | None = None) -> tuple[Grade, str]:
        if is_memory_task(t):  # golden memory: chấm truy hồi trên bản chụp graph của bản sao — không run, không model, không tốn tiền
            try:
                g = await asyncio.to_thread(grade_memory, t["checker"], t["prompt"], home)
            except HubError as e:
                g = Grade(0.0, False, {"kind": "memory_recall", "error": str(e)[:300]})
            self._record(eval_id, agent["id"], t, variant, i, fp, g, None, "completed", 0.0)
            return g, "completed"
        c = self.cfg()
        per_run = c.get("run_budget_usd")
        left = budget.left()
        if left is not None:
            per_run = min(float(per_run), left) if per_run else left
        prompt = (t["context"].strip() + "\n\n" + t["prompt"]) if t.get("context") else t["prompt"]
        overlay = {"home": str(home), "config": cfg, "files": t.get("files") or {}}
        opts: dict[str, Any] = {"eval_overlay": overlay, "no_session_persistence": True, "eval_id": eval_id, "golden_task_id": t["id"], "variant": variant}
        if t.get("output_schema"):
            opts["json_schema"] = t["output_schema"]
        extra = run_extra or {}
        opts.update(extra.get("run_opts") or {})
        run_id = None
        outcome = "failed"
        run_cost = 0.0
        why: str | None = None
        try:
            run = self.hub.runs.submit(agent["id"], prompt, budget_usd=max(per_run, 0.01) if per_run else None, kind="eval", run_opts=opts,
                                       provider=extra.get("provider"), model=extra.get("model"))
            run_id = run["id"]
            timeout = float(timeout_s or c.get("run_timeout_s", 600))
            gate_timeout = False
            try:
                res = await self._wait_run(run_id, timeout)
            except asyncio.TimeoutError:
                gate_timeout = True
                await self.hub.runs.stop(run_id)
                res = await self.hub.runs.wait(run_id, 30)
            outcome = res.get("status") or "failed"
            if outcome == "waiting_human":
                # run eval không bao giờ được treo chờ duyệt: bản sao home bị dọn ngay sau lần gate → duyệt muộn chỉ còn
                # "không resume được" (7 run hub thật). Huỷ run (approval đang mở bị huỷ theo).
                await self.hub.runs.stop(run_id)
                res = self.hub.store.get_run(run_id) or res
            elif gate_timeout and outcome == "cancelled" and res.get("started_at"):  # chưa từng chạy (kẹt hàng đợi) → "inconclusive"
                outcome = "timed_out"  # hết run_timeout_s của gate: có thể do ứng viên (lặp vô hạn) → vẫn là điểm 0, không "inconclusive"
            run_cost = float(res.get("cost_usd") or 0.0)
            budget.spent += run_cost
            out = EvalOutput(text=res.get("summary") or "", structured=res.get("result_json"), outcome=outcome, run_id=run_id,
                             cwd=home / "workspaces" / run_id, prompt=prompt)
            why = inconclusive_reason(outcome, res)
            if outcome != "completed":
                g = Grade(0.0, False, {"kind": t["checker"]["kind"], "error": f"run eval {outcome}: {(res.get('error') or '')[:200]}",
                                       **({"inconclusive": why} if why else {})})
            else:
                g = await self.grade(t["checker"], out, agent_id=agent["id"], budget=budget, eval_id=eval_id, golden_task_id=t["id"])
        except HubError as e:  # Blocked (ESTOP, ngân sách ngày, agent paused…)
            g = Grade(0.0, False, {"error": f"không chạy được run eval: {e}"[:300], "inconclusive": "not_started"})
            outcome = "not_started"
        self._record(eval_id, agent["id"], t, variant, i, fp, g, run_id, outcome, run_cost)
        return g, outcome

    async def _wait_run(self, run_id: str, timeout: float) -> dict[str, Any]:
        """Chờ run eval kết thúc, `timeout` tính từ lúc run BẮT ĐẦU. Lúc nó còn xếp hàng để nhường slot cho việc của người
        (`hub.background_yield_max_s`) không tính vào hạn — nếu tính, hub bận là mẫu bị huỷ. Quá hạn → `asyncio.TimeoutError`."""
        step = timeout
        while True:
            yielded = self.hub.runs.is_yielding(run_id)  # lúc MỞ nhịp chờ: hết hạn nhường giữa nhịp → còn đúng một nhịp như việc thường
            try:
                return await self.hub.runs.wait(run_id, step)
            except asyncio.TimeoutError:
                started = (self.hub.store.get_run(run_id) or {}).get("started_at")
                if started:
                    step = timeout - (datetime.now(timezone.utc) - datetime.fromisoformat(str(started).replace("Z", "+00:00"))).total_seconds()
                    if step <= 0:
                        raise
                elif not yielded:
                    raise

    async def grade(self, spec: dict[str, Any], out: EvalOutput, *, agent_id: str, budget: _Budget | None = None,
                    eval_id: str | None = None, golden_task_id: str | None = None) -> Grade:
        kind = spec["kind"]
        if kind == "all":
            parts = [await self.grade(s, out, agent_id=agent_id, budget=budget, eval_id=eval_id, golden_task_id=golden_task_id) for s in spec["checks"]]
            return Grade(sum(p.score for p in parts) / len(parts), all(p.passed for p in parts), {"kind": "all", "parts": [p.detail for p in parts]},
                         sum(p.cost_usd for p in parts), [r for p in parts for r in p.judge_run_ids])
        if kind == "llm_judge":
            jb = (self.cfg().get("judge") or {}).get("budget_usd")
            if budget is not None and budget.left() is not None:
                jb = min(float(jb), budget.left()) if jb else budget.left()  # type: ignore[arg-type]
                if jb is not None and jb <= 0:
                    return Grade(0.0, False, {"kind": "llm_judge", "error": "hết ngân sách eval trước khi chấm"})
            g = await judge(self.hub, agent_id=agent_id, spec=spec, prompt=out.prompt, output_text=out.text, budget_usd=jb, eval_id=eval_id, golden_task_id=golden_task_id)
            if budget is not None:
                budget.spent += g.cost_usd
            return g
        return await asyncio.to_thread(grade_deterministic, spec, out)

    def _compare(self, before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]], budget: _Budget) -> GateVerdict:
        thr = float(self.cfg().get("drop_threshold", 0.10))
        both = [k for k in after if (before.get(k) or {}).get("mean") is not None and after[k].get("mean") is not None]
        per_task = self._per_task(before, after)
        if not both:
            return GateVerdict("deferred_no_eval", {"per_task": per_task}, reason="eval_incomplete: thiếu cặp điểm trước/sau (ngân sách/lỗi)", cost_usd=round(budget.spent, 6))
        if all((before[k].get("completed") or 0) == 0 for k in both) and all(before[k].get("cached", 0) == 0 for k in both):
            return GateVerdict("deferred_no_eval", {"per_task": per_task}, reason="baseline_runs_failed: mọi run baseline lỗi — kiểm hạ tầng", cost_usd=round(budget.spent, 6))
        b = sum(before[k]["mean"] for k in both) / len(both)
        a = sum(after[k]["mean"] for k in both) / len(both)
        drop = (b - a) / b if b > 0 else (0.0 if a >= b else 1.0)
        status = "eval_failed" if drop > thr + 1e-9 else "passed"
        scores = {"before": round(b, 4), "after": round(a, 4), "drop": round(drop, 4), "threshold": thr, "per_task": per_task,
                  "partial": len(both) < len(after) or any(after[k].get("budget_exhausted") or before[k].get("budget_exhausted") for k in both)}
        reason = f"điểm {b:.2f} → {a:.2f} (tụt {drop * 100:.0f}%, ngưỡng {thr * 100:.0f}%)" if drop > 0 else f"điểm {b:.2f} → {a:.2f}"
        return GateVerdict(status, scores, reason=reason, cost_usd=round(budget.spent, 6))

    @staticmethod
    def _memory_scores(v: GateVerdict, before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]) -> None:
        """`scores.memory` = {after: {recall_at_k, stale_rate, poisoned}, before: …} từ các mẫu memory chạy trong lần gate (mẫu lấy từ cache
        không có chi tiết → không tính)."""
        a = summarize([d for s in after.values() for d in s.get("memory") or []])
        b = summarize([d for s in before.values() for d in s.get("memory") or []])
        if a or b:
            v.scores["memory"] = {"after": a, "before": b}

    @staticmethod
    def _per_task(before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]) -> dict[str, Any]:
        keys = list(dict.fromkeys(list(before) + list(after)))
        out = {}
        for k in keys:
            b, a = before.get(k) or {}, after.get(k) or {}
            out[k] = {"before": None if b.get("mean") is None else round(b["mean"], 4), "after": None if a.get("mean") is None else round(a["mean"], 4),
                      "n_before": len(b.get("scores") or []), "n_after": len(a.get("scores") or [])}
        return out

    # ------------------------------------------------------------------ DB
    def _open(self, kind: str, agent_id: str, *, proposal_id: Any, entries: list[str] | None, detail: dict[str, Any]) -> str:
        eval_id = "ev_" + uuid.uuid4().hex[:10]
        c = self.cfg()
        self.hub.store.conn.execute(
            "INSERT INTO eval_runs (id, kind, agent_id, proposal_id, ledger_entry_ids, status, samples, created_at, detail) VALUES (?,?,?,?,?,?,?,?,?)",
            (eval_id, kind, agent_id, None if proposal_id is None else str(proposal_id), json.dumps(entries) if entries else None, "running",
             int(c.get("samples", 2)), now_iso(), json.dumps(detail, ensure_ascii=False, default=str)),
        )
        self.hub.publish(make_event("eval.started", agent_id, {"eval_id": eval_id, "kind": kind, "proposal_id": proposal_id, "ledger_entry_ids": entries,
                                                               "golden_tasks": len(self.golden.active_for(agent_id)), "samples": int(c.get("samples", 2))}))
        return eval_id

    def _close(self, eval_id: str, v: GateVerdict, agent_id: str) -> GateVerdict:
        v.eval_id = eval_id
        s = v.scores or {}
        self.hub.store.conn.execute(
            "UPDATE eval_runs SET status=?, before_score=?, after_score=?, drop_pct=?, cost_usd=?, reason=?, finished_at=?, verdict=? WHERE id=?",
            (v.status, s.get("before"), s.get("after"), s.get("drop"), v.cost_usd, v.reason[:500], now_iso(), json.dumps(v.to_dict(), ensure_ascii=False, default=str), eval_id),
        )
        self.hub.publish(make_event("eval.completed", agent_id, {"eval_id": eval_id, "status": v.status, "before": s.get("before"), "after": s.get("after"),
                                                                 "drop": s.get("drop"), "cost_usd": v.cost_usd, "reason": v.reason[:300], "rolled_back": v.rolled_back}))
        return v

    def _record(self, eval_id: str, agent_id: str, t: dict[str, Any], variant: str, sample: int, fp: str, g: Grade, run_id: str | None, outcome: str,
                run_cost: float = 0.0) -> None:
        self.hub.store.conn.execute(
            "INSERT INTO eval_results (id, eval_id, agent_id, golden_task_id, golden_version, variant, fingerprint, sample, score, passed, outcome, run_id, "
            "judge_run_ids, cost_usd, detail, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("er_" + uuid.uuid4().hex[:10], eval_id, agent_id, t["id"], int(t.get("version") or 1), variant, fp, sample, round(g.score, 4), 1 if g.passed else 0, outcome, run_id,
             json.dumps(g.judge_run_ids) if g.judge_run_ids else None, round(g.cost_usd + run_cost, 8), json.dumps(g.detail, ensure_ascii=False, default=str)[:4000], now_iso()),
        )

    def _cached(self, agent_id: str, t: dict[str, Any], fp: str, cache_h: float) -> list[dict[str, Any]]:
        if cache_h <= 0:
            return []
        since = (datetime.now(timezone.utc) - timedelta(hours=cache_h)).isoformat()
        rows = self.hub.store.conn.execute(
            "SELECT score, outcome FROM eval_results WHERE agent_id=? AND golden_task_id=? AND golden_version=? AND fingerprint=? "
            "AND variant IN ('baseline','after','before','manual') AND outcome='completed' AND created_at>=? ORDER BY created_at DESC",
            (agent_id, t["id"], int(t.get("version") or 1), fp, since.replace("+00:00", "Z")),
        ).fetchall()
        return [dict(r) for r in rows]

    def _cached_before(self, agent_id: str, tasks: list[dict[str, Any]], applied_at: str | None) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for t in tasks:
            rows = self.hub.store.conn.execute(
                "SELECT score FROM eval_results WHERE agent_id=? AND golden_task_id=? AND golden_version=? AND variant IN ('baseline','after','manual') "
                "AND outcome='completed' AND created_at<=? ORDER BY created_at DESC LIMIT ?",
                (agent_id, t["id"], int(t.get("version") or 1), applied_at or now_iso(), int(self.cfg().get("samples", 2))),
            ).fetchall()
            if rows:
                xs = [float(r[0]) for r in rows]
                out[t["id"]] = {"scores": xs, "mean": _mean(xs), "cached": len(xs), "completed": len(xs)}
        return out

    def _log_entries(self, ids: list[str], eval_id: str | None, status: str) -> None:
        for i in ids:
            self.hub.store.conn.execute(
                "INSERT INTO eval_entry_log (entry_id, eval_id, status, created_at) VALUES (?,?,?,?) "
                "ON CONFLICT(entry_id) DO UPDATE SET eval_id=excluded.eval_id, status=excluded.status, created_at=excluded.created_at",
                (i, eval_id, status, now_iso()),
            )

    def _maybe_suggest(self, agent_id: str, ents: list[dict[str, Any]]) -> None:
        last = self.hub.store.state_get(f"golden.suggested_at:{agent_id}")
        now = datetime.now(timezone.utc)
        if last and now - datetime.fromisoformat(last) < timedelta(hours=float(self.cfg().get("suggest_every_h", 24))):
            return
        self.hub.store.state_set(f"golden.suggested_at:{agent_id}", now.isoformat())
        self.golden.suggest(agent_id, reason="unevaluated", proposal_id=ents[-1].get("proposal_id"))

    def _tmp(self, eval_id: str) -> Path:
        d = self.hub.paths.home / "evals" / "tmp" / eval_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _cleanup(self, tmp: Path) -> None:
        if not self.cfg().get("keep_tmp"):
            shutil.rmtree(tmp, ignore_errors=True)


def _fmt(x: Any) -> str:
    return "-" if x is None else f"{float(x):.2f}"
