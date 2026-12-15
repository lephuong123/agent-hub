"""Lượt chat của điều phối viên hỏng vì lỗi TẠM THỜI — chữ tiếng Việt theo lớp lỗi + giữ câu hỏi chờ (plan-reply-ux D1).

Trước đây người thấy nguyên văn tiếng Anh của CLI ("You've hit your 5-hour limit…", "Failed to authenticate…", "API Error: Can't
reach…") và phải gõ lại câu hỏi. Giờ:

- `classify(run)` → `rate_limit` | `auth` | `network` | None — CHỈ đọc `outcome` + `error` (chữ do hub/CLI ghi), không bao giờ
  `summary` (có thể là chữ của agent).
- `fail_text(...)` → tin hub (giữ tiền tố `chatview.FAIL_PREFIX` + dạng "(…: <nhãn> — <giải thích>)" mà TUI/eval đọc được).
- `TurnRetry` (`hub.manager.retry`): lượt CHAT (không phải nhịp/lịch) hỏng vì một trong ba lớp → đánh dấu tin người
  `pending_retry` trong `hub_state["manager.pending_retry"]` theo hội thoại, rồi TỰ chạy lại ĐÚNG MỘT LẦN khi:
  hạn mức mở (giờ reset đã biết / cổng hạn mức mở / sau `fallback_s`), cờ chặn đăng nhập được gỡ (`auth.cleared`), người đổi
  tài khoản (`account.switched`), mạng (sau `network_delay_s`), hoặc một run cloud khác vừa chạy xong (Claude dùng được lại).
  Không chạy lại nếu người đã gửi tin MỚI hơn trong hội thoại, hội thoại đã lưu trữ/đổi điều phối viên, hoặc lượt chạy lại
  chính nó lại hỏng (trần 1 lần / tin). Lịch hẹn bền qua restart (`start()` hẹn lại).
- Lượt chạy lại giữ ghi chú ảnh/tệp đính kèm của tin gốc (`ATTACH_OPT` trong run_opts của lượt hỏng → `attach_note` của mục chờ);
  tin người lưu trong DB chỉ có tên tệp, không có đường dẫn/bản trích mà điều phối viên cần để đọc.
- Lớp `auth`: ngoài chờ event, hẹn dò `claude auth status` mỗi `auth_probe_s` (lỗi đăng nhập thoáng qua không dựng `auth_block`
  → không bao giờ có `auth.cleared`; trước đây câu hỏi chờ tới khi hết hạn 24 h). Dò thấy đã đăng nhập → gỡ cờ chặn (nếu có) + chạy lại.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from ..events import HubEvent
from ..store import now_iso

if TYPE_CHECKING:
    from .service import ManagerService

log = logging.getLogger("cfharness.manager.retry")

STATE_KEY = "manager.pending_retry"
CLASSES = ("rate_limit", "auth", "network")
STEER_ATTACH_KEY = "manager.steer_attach"  # {message_id: ghi chú đính kèm} của tin steer vào run đang chạy (tin không phải tin đầu của run)
STEER_ATTACH_MAX = 50
ATTACH_OPT = "manager_attach_note"  # run_opts của lượt chat có ảnh/tệp: ghi chú đính kèm (đường dẫn trong cwd hội thoại) cho lượt chạy lại
RETRY_OPT = "manager_retry_of"  # run_opts của lượt chạy lại: id tin người được chạy lại (không tạo lịch hẹn lần hai)
BUSY_DELAY_S = 30.0  # hội thoại đang có lượt chạy lúc tới hạn → xét lại sau
MAX_AGE_S = 24 * 3600  # câu hỏi chờ quá lâu (vd chờ đăng nhập lại cả ngày) → không tự trả lời nữa (người có thể đã quên ngữ cảnh)

# chữ lỗi thật của Claude Code CLI (hub thật, 30 ngày) — bổ sung cho runs.AUTH_PATTERNS / RATE_LIMIT_PATTERNS / auto_resume.NETWORK_PATTERNS
_AUTH_EXTRA = re.compile(r"failed to authenticate|oauth session expired|could not be refreshed|token (?:has been |was )?revoked|"
                         r"invalid (?:oauth|bearer) token|/login\b", re.I)
_RATE_EXTRA = re.compile(r"hit your [\w -]{0,30}limit|(?:usage|session|weekly|5-hour) limit|limit (?:will )?resets?\b|quota exceeded", re.I)
_NET_EXTRA = re.compile(r"can'?t reach|cannot reach|unable to connect|connection (?:timed out|closed)|ENETUNREACH|EHOSTUNREACH|"
                        r"getaddrinfo|network is unreachable|request timed out", re.I)

LABEL_VI = {"rate_limit": "hết hạn mức Claude", "auth": "phiên đăng nhập Claude hết hạn", "network": "không kết nối được Claude"}
ACCOUNTS_HINT = "Cài đặt → Tài khoản AI"
RETRY_NOW_VI = {
    "submitted": "Đang trả lời lại câu hỏi.",
    "waiting:auth": "Claude vẫn chưa đăng nhập lại — đăng nhập lại hoặc đổi tài khoản trước; câu hỏi vẫn được giữ.",
    "waiting:rate_limit": "Hạn mức Claude chưa mở lại — câu hỏi vẫn được giữ và tự trả lời khi mở.",
    "waiting:busy": "Điều phối viên đang trả lời một lượt khác — câu hỏi sẽ được trả lời lại ngay sau đó.",
    "dropped:newer_message": "Bạn đã gửi tin mới hơn — câu hỏi cũ không trả lời lại nữa.",
    "dropped:expired": "Câu hỏi đã chờ quá lâu — gửi lại nếu bạn vẫn cần.",
    "dropped": "Không trả lời lại được — gửi lại câu hỏi.",
}


def classify(run: dict[str, Any], *, auth_block: dict[str, Any] | None = None) -> str | None:
    """Lớp lỗi tạm thời của một run điều phối viên đã kết thúc không xong; None = lỗi khác (giữ chữ cũ, không tự chạy lại)."""
    from ..auto_resume import NETWORK_PATTERNS
    from ..runs import AUTH_PATTERNS, RATE_LIMIT_PATTERNS

    oc = str(run.get("outcome") or run.get("status") or "")
    if oc in ("completed", "cancelled", "budget_exceeded", "blocked", "waiting_human", "resumed", "interrupted"):
        return None
    err = str(run.get("error") or "")
    if oc == "rate_limited" or RATE_LIMIT_PATTERNS.search(err) or _RATE_EXTRA.search(err):
        return "rate_limit"
    if AUTH_PATTERNS.search(err) or _AUTH_EXTRA.search(err) or (auth_block and auth_block.get("run_id") == run.get("id")):
        return "auth"
    if NETWORK_PATTERNS.search(err) or _NET_EXTRA.search(err):
        return "network"
    return None


def _when_vi(dt: datetime) -> str:
    loc = dt.astimezone()
    return loc.strftime("%H:%M") if loc.date() == datetime.now().astimezone().date() else loc.strftime("%H:%M ngày %d/%m")


def fail_text(cls: str, *, retry_at: datetime | None = None, will_retry: bool = False, network_delay_s: float = 60) -> str:
    """Tin hub cho người (tiếng Việt) — không chứa chữ lỗi gốc tiếng Anh (đã ở bản ghi run)."""
    from .chatview import FAIL_PREFIX

    if cls == "rate_limit":
        body = "Tài khoản Claude đã hết hạn mức" + (f", mở lại lúc {_when_vi(retry_at)}" if retry_at else "") + "."
        body += (" Tôi sẽ tự trả lời câu hỏi này khi hạn mức mở lại." if will_retry
                 else " Gửi lại câu hỏi khi hạn mức mở lại.")
        body += f" Muốn trả lời ngay: đổi sang tài khoản khác ở {ACCOUNTS_HINT}."
    elif cls == "auth":
        body = f"Phiên đăng nhập Claude đã hết hạn. Đăng nhập lại ở {ACCOUNTS_HINT}"
        body += ("; tôi sẽ tự trả lời câu hỏi này ngay sau đó." if will_retry else ", rồi gửi lại câu hỏi.")
    else:
        mins = max(1, round(float(network_delay_s) / 60))
        body = "Không kết nối được tới Claude (mạng hoặc dịch vụ đang lỗi)."
        body += (f" Tôi sẽ tự thử lại sau {mins} phút." if will_retry else " Thử gửi lại sau ít phút.")
    return f"{FAIL_PREFIX} {LABEL_VI.get(cls, cls)} — {body})"


def fail_class_of(text: Any) -> str | None:
    """Lớp lỗi của tin hub do `fail_text` viết (đầu tin `FAIL_PREFIX <nhãn> —`); tin khác → None. Chỉ dùng để vẽ nút trên web (link
    trang Tài khoản / "Thử lại ngay" — RPC tự kiểm còn câu hỏi chờ hay không), không quyết quyền gì."""
    from .chatview import FAIL_PREFIX

    t = str(text or "")
    if not t.startswith(FAIL_PREFIX):
        return None
    head = t[len(FAIL_PREFIX):].lstrip()
    return next((c for c, lb in LABEL_VI.items() if head.startswith(lb + " —")), None)


class TurnRetry:
    def __init__(self, mgr: "ManagerService") -> None:
        self.mgr = mgr
        self.hub = mgr.hub
        self._handles: dict[str, asyncio.TimerHandle] = {}

    # ------------------------------------------------------------------ cấu hình / trạng thái
    def cfg(self, key: str, default: Any) -> Any:
        v = (self.mgr.cfg("turn_retry", {}) or {})
        v = v.get(key) if isinstance(v, dict) else None
        return default if v is None else v

    def enabled(self) -> bool:
        return bool(self.cfg("enabled", True))

    def pending(self) -> dict[str, dict[str, Any]]:
        return dict(self.hub.store.state_get(STATE_KEY) or {})

    def get(self, cid: str) -> dict[str, Any] | None:
        return self.pending().get(str(cid))

    def _save(self, cid: str, entry: dict[str, Any] | None) -> None:
        p = self.pending()
        if entry is None:
            p.pop(str(cid), None)
        else:
            p[str(cid)] = entry
        self.hub.store.state_set(STATE_KEY, p)

    # ------------------------------------------------------------------ ghi nhận lượt hỏng
    def retry_at(self, run: dict[str, Any], cls: str) -> datetime | None:
        """Giờ sẽ chạy lại (đã biết): hạn mức → giờ reset của tài khoản đang dùng; mạng → sau `network_delay_s`; đăng nhập → None
        (chờ `auth.cleared` / đổi tài khoản / run khác chạy được)."""
        if cls == "rate_limit":
            disp = getattr(self.hub, "dispatcher", None)
            try:
                reset, _src = disp.resume_reset(run) if disp is not None else (None, "")
            except Exception:  # best-effort: không tra được giờ reset → dùng hẹn dự phòng
                log.debug("không tra được giờ reset hạn mức của run %s", run.get("id"), exc_info=True)
                reset = None
            return reset
        if cls == "network":
            return datetime.fromtimestamp(time.time() + float(self.cfg("network_delay_s", 60)), timezone.utc)
        return None

    def should_hold(self, run: dict[str, Any], conv: dict[str, Any], cls: str | None) -> bool:
        opts = run.get("run_opts") or {}
        return bool(cls in CLASSES and self.enabled() and (opts.get("manager_kind") or "chat") == "chat" and not opts.get(RETRY_OPT)
                    and conv.get("channel") != "heartbeat")

    def hold(self, run: dict[str, Any], conv: dict[str, Any], cls: str, retry_at: datetime | None) -> dict[str, Any] | None:
        """Đánh dấu tin người gần nhất của lượt hỏng là `pending_retry` + hẹn giờ. Không tìm thấy tin người → None."""
        r = self.mgr.conn.execute("SELECT MAX(id), MIN(id) FROM manager_messages WHERE conversation_id=? AND role='user' AND run_id=?",
                                  (conv["id"], run["id"])).fetchone()
        if r is None or r[0] is None:
            return None
        if retry_at:
            due: float | None = retry_at.timestamp()
        elif cls == "rate_limit":
            due = time.time() + float(self.cfg("fallback_s", 900))
        elif cls == "auth" and float(self.cfg("auth_probe_s", 300)) > 0:
            due = time.time() + float(self.cfg("auth_probe_s", 300))  # hẹn dò đăng nhập (không chỉ chờ event)
        else:
            due = None
        entry = {"message_id": int(r[0]), "run_id": run["id"], "class": cls, "channel": conv["channel"], "at": now_iso(),
                 "failed_ts": time.time(), "due": due, **({"reset_ts": retry_at.timestamp()} if retry_at and cls == "rate_limit" else {})}
        if r[0] == r[1]:  # tin ĐẦU của run: ghi chú nằm trong run_opts
            note = (run.get("run_opts") or {}).get(ATTACH_OPT)
        else:  # tin steer thêm vào run: ghi chú lưu theo id tin (`note_steer_attach`)
            note = (self.hub.store.state_get(STEER_ATTACH_KEY) or {}).get(str(r[0]))
        if note:
            entry["attach_note"] = str(note)
        self._save(conv["id"], entry)
        if due is not None:
            self._arm(conv["id"], due - time.time())
        return entry

    def note_steer_attach(self, message_id: int, note: str) -> None:
        """Tin steer có ảnh/tệp: giữ ghi chú đính kèm theo id tin để lượt chạy lại (nếu run hỏng) vẫn thấy ảnh/tệp. Giữ STEER_ATTACH_MAX mục mới nhất."""
        if not note:
            return
        d = dict(self.hub.store.state_get(STEER_ATTACH_KEY) or {})
        d[str(int(message_id))] = str(note)
        if len(d) > STEER_ATTACH_MAX:
            d = dict(sorted(d.items(), key=lambda kv: int(kv[0]))[-STEER_ATTACH_MAX:])
        self.hub.store.state_set(STEER_ATTACH_KEY, d)

    def clear(self, cid: str, reason: str = "") -> None:
        if self.get(cid) is None:
            return
        h = self._handles.pop(str(cid), None)
        if h:
            h.cancel()
        self._save(cid, None)
        log.info("bỏ chạy lại lượt chat của hội thoại %s (%s)", cid, reason or "-")

    # ------------------------------------------------------------------ hẹn giờ
    def _arm(self, cid: str, delay: float) -> None:
        old = self._handles.pop(str(cid), None)
        if old:
            old.cancel()
        try:
            self._handles[str(cid)] = asyncio.get_running_loop().call_later(max(0.0, delay), self.fire, str(cid), "timer")
        except RuntimeError:
            pass

    def start(self) -> None:
        """Hub.start: hẹn lại các lượt chạy lại đã đánh dấu trước khi daemon dừng."""
        now = time.time()
        for cid, e in self.pending().items():
            if e.get("due") is not None:
                self._arm(cid, float(e["due"]) - now)

    # ------------------------------------------------------------------ tín hiệu "Claude dùng được lại"
    def on_event(self, ev: HubEvent) -> None:
        t = ev.type
        if t not in ("auth.cleared", "account.switched", "ratelimit.gate", "run.completed"):
            return
        pend = self.pending()
        if not pend:
            return
        p = ev.payload or {}
        if t == "account.switched":
            if p.get("from") is not None and p.get("from") == p.get("to"):
                return
            want: tuple[str, ...] = ("rate_limit", "auth")
        elif t == "auth.cleared":
            want = ("auth",)
        elif t == "ratelimit.gate":
            if not p.get("open"):
                return
            want = ("rate_limit",)
        else:  # run cloud khác (không phải điều phối viên) chạy xong SAU lượt hỏng → Claude dùng được lại
            if ev.source != "hub" or not ev.run_id or ev.agent_id == self.mgr.agent_id():
                return
            run = self.hub.store.get_run(ev.run_id) or {}
            if (run.get("provider") or "cloud") != "cloud":
                return
            want = ("auth", "network")
        for cid, e in pend.items():
            if e.get("class") not in want:
                continue
            if t == "run.completed" and float(e.get("failed_ts") or 0) >= self._started_ts(ev.run_id):
                continue  # run đã bắt đầu TRƯỚC lượt hỏng → chưa chứng minh gì
            self._later(cid, t)

    def _started_ts(self, run_id: str | None) -> float:
        run = self.hub.store.get_run(run_id) if run_id else None
        try:
            return datetime.fromisoformat(str((run or {}).get("started_at") or "").replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0

    def _later(self, cid: str, why: str) -> None:
        try:
            asyncio.get_running_loop().call_soon(self.fire, cid, why)
        except RuntimeError:
            self.fire(cid, why)

    # ------------------------------------------------------------------ chạy lại
    def fire(self, cid: str, why: str = "timer") -> str:
        """Chạy lại câu hỏi đang chờ của hội thoại `cid` (đúng một lần). Trả kết quả (`submitted|dropped:<lý do>|waiting:<lý do>`)."""
        e = self.get(cid)
        if e is None:
            return "dropped:none"
        self._handles.pop(str(cid), None)
        if time.time() - float(e.get("failed_ts") or 0) > MAX_AGE_S:
            self.clear(cid, "expired")
            return "dropped:expired"
        mgr = self.mgr
        aid = mgr.agent_id()
        try:
            conv = mgr._conv_row(cid)
        except Exception:  # hội thoại đã xoá — không còn gì để trả lời
            log.debug("chạy lại: không đọc được hội thoại %s", cid, exc_info=True)
            conv = None
        if conv is None or conv.get("archived_at") or not aid or conv.get("agent_id") != aid:
            self.clear(cid, "conversation_gone")
            return "dropped:conversation"
        last_user = mgr.conn.execute("SELECT MAX(id) FROM manager_messages WHERE conversation_id=? AND role='user'", (cid,)).fetchone()[0]
        if last_user is not None and int(last_user) > int(e["message_id"]):
            self.clear(cid, "newer_message")
            return "dropped:newer_message"
        row = mgr.conn.execute("SELECT text FROM manager_messages WHERE id=?", (int(e["message_id"]),)).fetchone()
        if row is None:
            self.clear(cid, "message_gone")
            return "dropped:message"
        cls = e.get("class")
        if cls == "auth" and why == "timer" and self._probe_auth(cid):
            return "waiting:auth_probe"
        if cls == "auth" and why != "account.switched" and getattr(self.hub.runs, "auth_block", None):
            return "waiting:auth"
        if cls == "rate_limit" and why != "account.switched":
            disp = getattr(self.hub, "dispatcher", None)
            gate = disp.gate_peek() if disp is not None else None
            due = gate.timestamp() if gate is not None else None
            reset = float(e.get("reset_ts") or 0)
            if due is None and why == "manual" and reset > time.time():  # người bấm sớm, cổng đã gỡ nhưng giờ mở lại thật còn trước mặt
                due = reset  # → chờ: chạy lại lúc này gần chắc lỗi lần nữa mà trần 1 lần/tin thì câu hỏi mất
            if due is not None:
                self._save(cid, {**e, "due": due})
                self._arm(cid, due - time.time())
                return "waiting:rate_limit"
        if mgr._active_runs(aid, cid):
            self._save(cid, {**e, "due": time.time() + BUSY_DELAY_S})
            self._arm(cid, BUSY_DELAY_S)
            return "waiting:busy"
        self._save(cid, None)  # trần 1 lần / tin: bỏ đánh dấu TRƯỚC khi submit (lỗi submit cũng không thử lại vòng nữa)
        from . import prompts

        note = ("[cfharness] AUTOMATIC RETRY: your previous attempt to answer the owner's message below failed "
                f"({cls}: Claude was unavailable) and the owner was told you would answer once Claude is available again. "
                "Answer the message now as you normally would. Do not apologise at length about the outage.")
        ch = conv["channel"]
        _w = mgr.ws.maybe(conv.get("workstream_id")) if conv.get("workstream_id") else None
        try:
            run = mgr._submit(conv, prompts.chat_prompt(ch, cid, f"{note}\n\n{row[0]}{e.get('attach_note') or ''}", result_only=prompts.result_only(ch, mgr._slack_reply_mode()),
                                                        workstream=mgr.ws.label(_w) if _w else None),
                              kind="chat", budget=mgr.cfg("chat_budget_usd"), extra_opts={RETRY_OPT: int(e["message_id"])})
        except Exception as ex:  # best-effort: ESTOP / đóng băng / ngân sách… → bỏ, người gửi lại tay (đã báo trong tin lỗi)
            log.warning("chạy lại lượt chat của hội thoại %s lỗi: %s", cid, type(ex).__name__)
            self._audit(cid, e, why, ok=False, error=type(ex).__name__)
            return "dropped:submit_failed"
        mgr.conn.execute("UPDATE manager_conversations SET turns=turns+1 WHERE id=?", (cid,))
        self._audit(cid, e, why, ok=True, run_id=run["id"])
        log.info("chạy lại câu hỏi của hội thoại %s (lớp %s, do %s) → run %s", cid, cls, why, run["id"])
        return "submitted"

    def _probe_auth(self, cid: str) -> bool:
        """Hẹn tới hạn của câu hỏi lớp `auth`: dò `claude auth status` NGOÀI luồng gọi (async). False = không có event loop → xử lý như cũ."""
        from ..aiotasks import spawn

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        spawn(self._probe_auth_async(cid), name=f"manager-retry-auth-probe:{cid}")
        return True

    async def _probe_auth_async(self, cid: str) -> None:
        runs = self.hub.runs
        ok = await runs._auth_ok(None)
        e = self.get(cid)
        if e is None:
            return
        if ok is True:
            if runs.auth_block:
                log.info("chạy lại lượt chat: claude đã đăng nhập lại — gỡ cờ chặn")
                runs.clear_auth_block(by="auto_recheck")
                runs.tick()
            self.fire(cid, "auth_probe")
            return
        delay = float(self.cfg("auth_probe_s", 300))
        if delay <= 0:
            self._save(cid, {**e, "due": None})
            return
        self._save(cid, {**e, "due": time.time() + delay})
        self._arm(cid, delay)

    def retry_now(self, cid: str) -> dict[str, Any]:
        """NGƯỜI bấm "Thử lại ngay" (RPC `manager.retry_now`, plan-reply-ux-followups F1): chạy lại câu hỏi đang chờ của hội thoại ngay,
        cùng mọi kiểm tra của `fire` (trần 1 lần/tin, tin mới hơn, lượt đang chạy; còn mất đăng nhập / cổng hạn mức đóng → vẫn chờ, giữ
        đánh dấu). → `{result, message}` (chữ hub tiếng Việt cho web)."""
        conv = self.mgr._conv_row(cid)  # hội thoại không có → NotFound
        from ..studio.permissions import conv_block

        conv_block(self.hub, conv, "thử lại", chat=True)  # Studio: như `manager.chat` — chỉ người tạo / quản trị chạy lại câu hỏi của hội thoại
        if self.get(cid) is None:
            return {"result": "none", "message": "Không có câu hỏi nào đang chờ trả lời lại."}
        h = self._handles.pop(str(cid), None)  # hẹn giờ cũ: `fire` tự hẹn lại khi còn phải chờ
        if h:
            h.cancel()
        res = self.fire(cid, "manual")
        return {"result": res, "message": RETRY_NOW_VI.get(res, RETRY_NOW_VI["dropped"] if res.startswith("dropped:") else res)}

    def _audit(self, cid: str, e: dict[str, Any], why: str, *, ok: bool, run_id: str | None = None, error: str | None = None) -> None:
        try:
            self.hub.audit.record("manager.turn_retry", self.mgr.agent_id(), run_id,
                                  {"conversation_id": cid, "message_id": e.get("message_id"), "class": e.get("class"), "trigger": why,
                                   "failed_run_id": e.get("run_id"), **({"error": error} if error else {})},
                                  actor="hub", channel="manager", target=cid, summary="manager.turn_retry",
                                  outcome="ok" if ok else "error")
        except Exception:  # best-effort: audit lỗi không chặn lượt chạy lại
            log.debug("không ghi được audit manager.turn_retry", exc_info=True)
