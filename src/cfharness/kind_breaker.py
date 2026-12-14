"""Ngắt mạch theo LOẠI run (plan-reply-ux D2) — chặn việc nền lỗi lặp đốt tiền/làm nhiễu hàng trăm lần.

Bằng chứng (hub thật 04–06/12): 464 run `eval` lỗi cùng một thông điệp đăng nhập trong 3 ngày mà không gì dừng chúng. Cầu dao ở đây:
≥ `threshold` run CÙNG `kind` (∈ `kinds`) lỗi với CÙNG chữ ký lỗi (`error_sig`: chữ thường, số/mã/hex → `#`) trong `window_s` →
tạm dừng kind đó `pause_s` giây + MỘT event `run.repeated_failure{kind, count, window_s, pause_s, paused_until, error}` (Telegram/Slack
đã nhận loại event này). Trong lúc dừng: `RunManager.submit` ném `Blocked{data.kind_paused}` cho kind đó, `routed_oneshot` bỏ lượt
(`Route("skip", "kind_paused")`). Hết hạn → tự mở; `auth.cleared` (đăng nhập lại / đổi tài khoản) → mở mọi kind ngay.

Mặc định chỉ việc NỀN (`DEFAULT_KINDS`) — run người giao (adhoc/task/manager) không bao giờ bị dừng ở đây (dispatcher có cầu dao riêng).
Lượt của LỊCH đích điều phối viên là run `kind=manager` + `run_opts.manager_kind=schedule` → tính là loại `schedule` (`breaker_kind`).
Trạng thái dừng ở `hub_state runs.kind_breaker` (sống qua restart); cửa sổ đếm lỗi chỉ ở RAM. Payload event chỉ metadata + lỗi đã cắt.
"""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .errors import Blocked
from .events import make_event

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("cfharness.kind_breaker")

STATE_KEY = "runs.kind_breaker"
DEFAULT_KINDS = ("eval", "eval_judge", "curator", "graph_extract", "graph_mirror", "review", "schedule")
FAIL_OUTCOMES = frozenset({"failed", "crashed", "timed_out", "protocol_violation"})
DEFAULTS: dict[str, Any] = {"enabled": True, "threshold": 5, "window_s": 600, "pause_s": 1800, "kinds": list(DEFAULT_KINDS)}
_ID = re.compile(r"\b(?:[rt]|ap|q|ses|sess)_[A-Za-z0-9]+\b|\b[0-9a-f]{8,}\b|\d+", re.I)


def error_sig(error: Any) -> str:
    """Chữ ký lỗi để so "cùng lỗi": bỏ id/mã/số (run id, request id, thời điểm, mã HTTP vẫn giữ chữ), chữ thường, gộp khoảng trắng."""
    s = _ID.sub("#", str(error or "").lower())
    return " ".join(s.split())[:160]


def breaker_kind(kind: str | None, run_opts: Any = None) -> str | None:
    """Loại mà cầu dao đếm/chặn cho một run: lượt lịch của điều phối viên (run `manager`, `manager_kind=schedule`) = `schedule`
    (cùng loại với lịch đích agent); lượt chat/nhịp của điều phối viên giữ `manager` (người giao — không bao giờ bị dừng ở đây)."""
    if kind == "manager" and isinstance(run_opts, dict) and run_opts.get("manager_kind") == "schedule":
        return "schedule"
    return kind


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _ts(v: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class KindBreaker:
    """`hub.kind_breaker`. Gọi `record(...)` khi một run/lượt một-lần của việc nền kết thúc; `check(kind)` trước khi khởi chạy."""

    def __init__(self, hub: "Hub", *, clock: Any = time.time) -> None:
        self.hub = hub
        self.clock = clock
        self._fails: dict[tuple[str, str], deque[float]] = {}
        hub.bus.add_listener(self._on_event)

    def cfg(self) -> dict[str, Any]:
        try:
            raw = self.hub.config.get("runs.kind_breaker") or {}
        except KeyError:
            raw = {}
        return {**DEFAULTS, **(raw if isinstance(raw, dict) else {})}

    def _state(self) -> dict[str, Any]:
        v = self.hub.store.state_get(STATE_KEY) or {}
        return v if isinstance(v, dict) else {}

    def paused(self, kind: str | None) -> dict[str, Any] | None:
        """Bản ghi dừng còn hiệu lực của `kind` (`{until, count, error, at}`) hoặc None. Hết hạn → xoá khỏi trạng thái."""
        if not kind:
            return None
        st = self._state()
        e = st.get(kind)
        if not isinstance(e, dict):
            return None
        until = _ts(e.get("until"))
        if until is not None and until > self.clock():
            return e
        st.pop(kind, None)
        self.hub.store.state_set(STATE_KEY, st or None)
        return None

    def check(self, kind: str | None) -> None:
        e = self.paused(kind)
        if e:
            raise Blocked(
                f"loại việc '{kind}' đang tạm dừng tới {e.get('until')} vì lỗi lặp lại {e.get('count')} lần "
                f"(ngắt mạch theo loại — runs.kind_breaker). Lỗi: {str(e.get('error') or '')[:160]}",
                data={"kind_paused": {"kind": kind, "until": e.get("until")}},
            )

    def record(self, kind: str | None, outcome: str | None, error: Any, *, run_id: str | None = None, agent_id: str | None = None) -> bool:
        """Ghi một lần kết thúc. → True nếu lần này làm cầu dao NHẢY (đã dừng kind + phát event)."""
        c = self.cfg()
        if not kind or not c.get("enabled") or kind not in (c.get("kinds") or ()) or outcome not in FAIL_OUTCOMES:
            return False
        now = self.clock()
        window = float(c.get("window_s") or 600)
        dq = self._fails.setdefault((kind, error_sig(error)), deque())
        dq.append(now)
        while dq and now - dq[0] > window:
            dq.popleft()
        if len(dq) < max(1, int(c.get("threshold") or 5)) or self.paused(kind):
            return False
        n = len(dq)
        dq.clear()
        pause = float(c.get("pause_s") or 1800)
        err = str(error or "")[:300]
        st = self._state()
        st[kind] = {"until": _iso(now + pause), "count": n, "error": err, "at": _iso(now), "run_id": run_id}
        self.hub.store.state_set(STATE_KEY, st)
        log.warning("ngắt mạch loại run %s: %d lần lỗi trong %ds — dừng %ds", kind, n, int(window), int(pause))
        self.hub.publish(make_event("run.repeated_failure", agent_id, {
            "kind": kind, "count": n, "window_s": int(window), "pause_s": int(pause), "paused_until": st[kind]["until"], "error": err,
        }, run_id=run_id))
        return True

    def clear(self, kind: str | None = None) -> None:
        st = self._state()
        if kind is None:
            st = {}
            self._fails.clear()
        else:
            st.pop(kind, None)
            for k in [k for k in self._fails if k[0] == kind]:
                self._fails.pop(k, None)
        self.hub.store.state_set(STATE_KEY, st or None)

    def _on_event(self, ev: Any) -> None:
        try:
            if ev.type == "auth.cleared" and self._state():  # lỗi lặp thường do mất đăng nhập — đăng nhập lại thì cho chạy lại ngay
                self.clear()
        except Exception:  # listener không được làm hỏng bus
            log.exception("kind_breaker listener lỗi với %s", getattr(ev, "type", "?"))


def attach(hub: "Hub") -> None:
    hub.kind_breaker = KindBreaker(hub)  # type: ignore[attr-defined]


def check(hub: Any, kind: str | None) -> None:
    kb = getattr(hub, "kind_breaker", None)
    if kb is not None:
        kb.check(kind)


def record(hub: Any, kind: str | None, outcome: str | None, error: Any, **kw: Any) -> bool:
    kb = getattr(hub, "kind_breaker", None)
    if kb is None:
        return False
    try:
        return kb.record(kind, outcome, error, **kw)
    except Exception:  # best-effort: đếm lỗi hỏng không được làm hỏng đường kết thúc run
        log.exception("kind_breaker: không ghi được lần kết thúc của %s", kind)
        return False
