"""Task treo mà người không biết (plan-reply-ux D3) — `hub.dispatcher.stuck`.

Bằng chứng hub thật: task `todo` đứng 11–12 ngày vì phụ thuộc task cha đã archived; task gốc `running` nhiều ngày với `block_reason`
là lệnh người phải chạy tay (sandbox chặn `git add`/`launchctl`) — chỉ nằm trong chữ, không thành "Cần bạn". Ở đây:

- `gone_parents(t)`: cha `archived` (chưa từng xong — `done` rồi mới lưu trữ thì vẫn tính là xong) / đã xoá (`deleted_at`) / không còn → dispatcher (`_promote`) chuyển task con `todo` sang
  `blocked` với lý do bắt đầu bằng `DEP_GONE` (event `task.status` → điều phối viên nhận `task_blocked`), không chờ mãi.
- `scan()` (gọi từ `TaskDispatcher.tick`, tối đa mỗi `tasks.stale_check_s`): task mở/blocked không đổi > `tasks.stale_after_h` và
  không có run sống (của chính nó hay task con) → event `task.stale` (một lần cho mỗi `updated_at`) để điều phối viên giao lại / huỷ /
  xin phép người. KHÔNG BAO GIỜ tự huỷ task.
- `block_reason` chứa LỆNH cho người (khối ```bash …```, khối không khai ngôn ngữ kèm từ gợi ý, dòng `$ …` — `human_commands`) → câu hỏi cho NGƯỜI (không qua
  điều phối viên) có khối lệnh copy được + phương án "Đã chạy xong" → trả lời = bình luận + gỡ blocked (questions/service.py nối tiếp)
  + `after_command` (gốc đã tách việc → `_refresh_root`; còn đứng yên → báo điều phối viên). Task chưa blocked, không run sống → chuyển
  `blocked` sau khi mở câu hỏi. Người huỷ câu hỏi → điều phối viên nhận `task_blocked`.
- `stuck_list()` (RPC `task.stuck`, CLI `cfharness task stuck`): danh sách CHỈ ĐỌC cho chủ hub quyết — kèm lệnh gợi ý, không tự làm gì.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .dispatcher import TaskDispatcher

log = logging.getLogger("cfharness.dispatch.stuck")

DEP_GONE = "dep_gone"
STALE_KEY = "tasks.stale_reported"  # {task_id: updated_at đã báo}
BLOCKQ_KEY = "tasks.block_questions"  # {task_id: băm block_reason đã mở câu hỏi}
OPEN_OR_BLOCKED = ("triage", "todo", "ready", "running", "review", "blocked")
LIVE_RUN = ("queued", "running", "waiting_human")
MAX_COMMANDS = 5
CMD_MAX = 500
DONE_LABEL = "Đã chạy xong"

_FENCE = re.compile(r"```([^\n`]*)\n?(.*?)```", re.S)
_DOLLAR = re.compile(r"^[ \t]*\$[ \t]+(\S.*)$", re.M)
_CMD_START = re.compile(r"^(?:sudo\s+)?(?:[a-z][\w.+-]*|\.{0,2}/\S+|~/\S+)(?:\s+\S+)+$")  # lệnh (chữ thường / đường dẫn) + ít nhất một đối số
_CMD_WORD = re.compile(r"^(?:sudo\s+)?[A-Za-z][\w.+/-]*(?:\s+.*)?$")  # khối shell khai rõ: cho cả lệnh một từ (`make`)
SHELL_LANGS = frozenset({"bash", "sh", "shell", "zsh", "fish", "console", "terminal", "powershell", "pwsh", "ps1", "cmd", "bat"})
# Dòng log/thông báo lỗi trông giống "lệnh + đối số" (`ERROR upstream timeout`, `Permission denied (publickey)`, `npm ERR! code E404`):
# từ đầu là mức log / từ của câu báo lỗi, hoặc dòng có dấu mức log, mốc thời gian, `Traceback`, khung stack `  at …`.
_LOG_FIRST = frozenset({"error", "errors", "err", "warning", "warn", "info", "debug", "trace", "fatal", "critical", "panic", "failed",
                        "failure", "fail", "exception", "traceback", "permission", "denied", "cannot", "can't", "could", "couldn't",
                        "unable", "no", "not", "note", "hint", "caused", "killed", "aborted", "segmentation", "timeout", "timed",
                        "connection", "refused", "unknown", "invalid", "missing", "the", "a", "an", "this", "it"})
_LOG_SECOND = frozenset({"failed", "error", "errors", "denied", "refused", "timeout", "timed", "killed", "aborted", "crashed",
                         "exited", "not", "is", "was", "has"})
_LOG_LINE = re.compile(r"\b(?:ERROR|WARN(?:ING)?|INFO|DEBUG|FATAL|CRITICAL|TRACE)\b|\bERR!|^\s*Traceback\b|^\s+at\s+\S+[.(]"
                       r"|\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}|^\s*\[\d{1,2}:\d{2}|^\s*\d{2}:\d{2}:\d{2}\b", re.M)


def _looks_like_log(first: str, body: str = "") -> bool:
    """Dòng đầu (hoặc cả khối) là log / thông báo lỗi chứ không phải lệnh cho người chạy."""
    words = first.lstrip("$ ").split()
    if words and words[0] == "sudo":
        words = words[1:]
    if not words:
        return True
    w0 = words[0].lower().rstrip(":!,.")
    if w0 in _LOG_FIRST or (words[0].isupper() and len(words[0]) > 1):
        return True
    if len(words) > 1 and words[1].lower().rstrip(":!,.") in _LOG_SECOND:  # "build failed …", "access denied …"
        return True
    return bool(_LOG_LINE.search(body or first))


_CUE = re.compile(r"chạy|chay|thực thi|thuc thi|gõ|lệnh|lenh|thủ công|bằng tay|terminal|\brun\b|execute|manually|command|sandbox", re.I)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(s: Any) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _first_line(chunk: str) -> str:
    return next((ln.strip() for ln in chunk.splitlines() if ln.strip()), "")


def human_commands(reason: Any) -> list[str]:
    """Lệnh người phải chạy tay trong `block_reason` (tối đa MAX_COMMANDS, mỗi lệnh ≤ CMD_MAX ký tự). Không có → [].

    Chặt (F5 — tránh mở câu hỏi "chạy lệnh" nhầm): chỉ nhận dòng `$ …`, khối mã khai ngôn ngữ shell (```bash …) có dòng đầu giống
    lệnh, hoặc khối mã KHÔNG khai ngôn ngữ có dòng đầu giống lệnh (lệnh + đối số, không kết thúc bằng `:`) VÀ lý do có từ gợi ý chạy
    lệnh. Không nhận `lệnh` trong backtick một dòng (tên tệp/khoá/lệnh trích dẫn), khối mã ngôn ngữ khác (python, json, log…), và
    khối/dòng trông như log hay thông báo lỗi (`_looks_like_log`: mức log, mốc thời gian, Traceback, từ đầu kiểu "Permission denied")."""
    text = str(reason or "")
    if not text.strip():
        return []
    cue = bool(_CUE.search(_FENCE.sub(" ", text)))
    out: list[str] = []
    for m in _FENCE.finditer(text):
        lang, body = m.group(1).strip().lower(), m.group(2).strip()
        first = _first_line(body)
        if first.endswith(":"):
            continue
        cmd = first.lstrip("$ ").strip()
        if lang in SHELL_LANGS and _CMD_WORD.match(cmd) and not _looks_like_log(first):
            out.append(body)
        elif not lang and cue and _CMD_START.match(cmd) and not _looks_like_log(first, body):
            out.append(body)
    out += [m.group(1).strip() for m in _DOLLAR.finditer(_FENCE.sub(" ", text)) if not _looks_like_log(m.group(1).strip())]
    seen: list[str] = []
    for c in out:
        c = c.replace("```", "'''")[:CMD_MAX].strip()
        if c and c not in seen:
            seen.append(c)
    return seen[:MAX_COMMANDS]


class StuckTasks:
    def __init__(self, disp: "TaskDispatcher") -> None:
        self.disp = disp
        self.hub = disp.hub
        self._last_scan = 0.0
        self.hub.bus.add_listener(self._on_bus)

    @property
    def conn(self):
        return self.hub.store.conn

    def stale_after_h(self) -> float:
        try:
            return float(self.hub.config.get("tasks.stale_after_h") or 0)
        except (KeyError, TypeError, ValueError):
            return 0.0

    # ------------------------------------------------------------------ phụ thuộc đã mất
    def gone_parents(self, t: dict[str, Any]) -> list[dict[str, Any]]:
        """Cha của `t` không bao giờ `done` nữa: archived khi chưa xong, đã xoá mềm, hoặc không còn trong DB. → [{id, status}]."""
        out = []
        for pid in self.hub.tasks.parents(t["id"]):
            p = self.hub.tasks.maybe(pid)
            if p is None:
                out.append({"id": pid, "status": "missing"})
            elif p.get("deleted_at"):
                out.append({"id": pid, "status": "deleted"})
            elif p["status"] == "archived" and not self.hub.tasks.finished(p):  # done rồi mới lưu trữ → kết quả vẫn dùng được
                out.append({"id": pid, "status": "archived"})
        return out

    @staticmethod
    def dep_gone_reason(gone: list[dict[str, Any]]) -> str:
        parts = ", ".join(f"{g['id']} ({ {'archived': 'đã huỷ/lưu trữ', 'deleted': 'đã xoá', 'missing': 'không còn'}.get(g['status'], g['status'])})"
                          for g in gone[:5])
        return (f"{DEP_GONE}: task cha {parts} sẽ không bao giờ xong — task này không tự chạy được. Gỡ phụ thuộc/giao lại "
                "(task mới) hoặc huỷ task này.")

    # ------------------------------------------------------------------ run sống
    def has_live_run(self, t: dict[str, Any]) -> bool:
        ids = [t["id"]] + [r[0] for r in self.conn.execute("SELECT id FROM tasks WHERE origin_task_id=? AND deleted_at IS NULL", (t["id"],))]
        q = ",".join("?" * len(ids))
        st = ",".join("?" * len(LIVE_RUN))
        return self.conn.execute(f"SELECT 1 FROM runs WHERE task_id IN ({q}) AND status IN ({st}) LIMIT 1", (*ids, *LIVE_RUN)).fetchone() is not None

    def _pending_question(self, task_id: str) -> str | None:
        qs = getattr(self.hub, "questions", None)
        if qs is None:
            return None
        p = qs.pending_for_task(task_id)
        return p[0]["id"] if p else None

    # ------------------------------------------------------------------ bộ dò "đứng yên"
    def _stale_rows(self, hours: float, now: datetime) -> list[dict[str, Any]]:
        cutoff = (now - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
        st = ",".join("?" * len(OPEN_OR_BLOCKED))
        rows = [self.hub.store._row("tasks", r) for r in self.conn.execute(  # type: ignore[misc]
            f"SELECT * FROM tasks WHERE deleted_at IS NULL AND status IN ({st}) AND updated_at < ? ORDER BY updated_at", (*OPEN_OR_BLOCKED, cutoff))]
        out = []
        for t in rows:
            nb = _parse(t.get("not_before"))
            if nb is not None and nb > now:
                continue  # đang chờ có hẹn (hạn mức reset / backoff) — không phải treo
            if self.has_live_run(t):
                continue
            out.append(t)
        return out

    def maybe_scan(self) -> list[str]:
        try:
            every = float(self.hub.config.get("tasks.stale_check_s") or 600)
        except (KeyError, TypeError, ValueError):
            every = 600.0
        if time.monotonic() - self._last_scan < every:
            return []
        self._last_scan = time.monotonic()
        try:
            return self.scan()
        except Exception:  # pragma: no cover — bộ dò không được làm hỏng tick dispatcher
            log.exception("quét task đứng yên lỗi")
            return []

    def scan(self, now: datetime | None = None) -> list[str]:
        """Phát `task.stale` cho task đứng yên chưa báo (theo `updated_at`); mở câu hỏi cho lệnh người trong `block_reason`. → id đã báo."""
        hours = self.stale_after_h()
        if hours <= 0:
            return []
        now = now or _now()
        stale = self._stale_rows(hours, now)
        ids = {t["id"] for t in stale}
        reported = dict(self.hub.store.state_get(STALE_KEY) or {})
        out: list[str] = []
        for t in stale:
            self.maybe_command_question(t)
            if reported.get(t["id"]) == t.get("updated_at"):
                continue
            if self._pending_question(t["id"]):
                continue  # đã là "Cần bạn" (câu hỏi đang chờ) — không làm phiền điều phối viên thêm
            if t["status"] == "todo" and any(p in ids for p in self.hub.tasks.parents(t["id"])):
                continue  # chờ một cha cũng đang đứng yên → chỉ báo gốc rễ (cha)
            idle_h = round((now - (_parse(t.get("updated_at")) or now)).total_seconds() / 3600, 1)
            reported[t["id"]] = t.get("updated_at")
            self.hub.tasks.publish("task.stale", t, {"status": t["status"], "idle_h": idle_h, "updated_at": t.get("updated_at"),
                                                     "stale_after_h": hours, "blocked": t["status"] == "blocked" or bool(t.get("block_reason"))})
            out.append(t["id"])
        # bỏ mục của task không còn đứng yên (đã đổi/đóng) — bản đồ không phình
        self.hub.store.state_set(STALE_KEY, {k: v for k, v in reported.items() if k in ids})
        if out:
            log.info("task đứng yên > %sh: %s", hours, ", ".join(out[:20]))
        return out

    # ------------------------------------------------------------------ lệnh cho người → câu hỏi
    def _on_bus(self, ev: Any) -> None:
        if ev.type == "question.cancelled" and ev.task_id:
            try:
                self._on_command_question_cancelled(ev)
            except Exception:  # pragma: no cover — listener không được làm hỏng bus
                log.exception("xử lý huỷ câu hỏi lệnh của task %s lỗi", ev.task_id)
            return
        if ev.type != "task.status" or not ev.task_id or (ev.payload or {}).get("to") != "blocked":
            return
        try:
            t = self.hub.tasks.maybe(ev.task_id)
            if t is not None:
                self.maybe_command_question(t)
        except Exception:  # pragma: no cover — listener không được làm hỏng bus
            log.exception("mở câu hỏi lệnh cho người của task %s lỗi", ev.task_id)

    def maybe_command_question(self, t: dict[str, Any]) -> str | None:
        """`block_reason` có lệnh người phải chạy → câu hỏi cho NGƯỜI (một lần cho mỗi nội dung lý do). → id câu hỏi hoặc None."""
        reason = t.get("block_reason")
        cmds = human_commands(reason)
        qs = getattr(self.hub, "questions", None)
        if not cmds or qs is None or t["status"] in ("done", "archived") or t.get("deleted_at"):
            return None
        if qs.pending_for_task(t["id"]):
            return None
        digest = hashlib.sha256(str(reason).encode("utf-8")).hexdigest()[:16]
        seen = dict(self.hub.store.state_get(BLOCKQ_KEY) or {})
        if seen.get(t["id"]) == digest:
            return None  # đã hỏi đúng lý do này (người có thể đã huỷ câu hỏi) — không hỏi lại
        if t["status"] != "blocked" and self.has_live_run(t):
            return None  # run của task còn sống — kết quả của nó sẽ đổi trạng thái; hỏi khi task thật sự đứng
        run = self._last_run(t)
        if run is None:
            return None
        body = "\n\n".join(f"```\n{c}\n```" for c in cmds)
        text = (f"Việc “{str(t.get('title') or '')[:120]}” ({t['id']}) đang chờ bạn chạy lệnh trên máy — agent không tự chạy được "
                f"(sandbox/quyền):\n\n{body}\n\nChạy xong thì chọn “{DONE_LABEL}” để việc chạy tiếp. Không muốn chạy: huỷ câu hỏi này và "
                "nhắn điều phối viên cách xử lý khác.")
        try:
            q = qs.open(run, text, [DONE_LABEL], allow_free_text=True, source="block_command", task_id=t["id"], human_only=True,
                         actor="hub:stuck")  # hub soạn câu hỏi từ lý do chặn — không phải agent hỏi
        except Exception:  # best-effort: không mở được câu hỏi → task vẫn blocked, điều phối viên vẫn nhận task_blocked/task.stale
            log.warning("không mở được câu hỏi lệnh cho người của task %s", t["id"], exc_info=True)
            return None
        if t["status"] != "blocked":
            # Ca thật t_93498ac03e: task gốc `running` mà lý do là lệnh người phải chạy. Chuyển sang `blocked` (giữ nguyên lý do) SAU khi mở
            # câu hỏi — điều phối viên không nhận `task_blocked` trùng (đã có câu hỏi), và trả lời "Đã chạy xong" gỡ blocked được (nối tiếp).
            try:
                self.hub.tasks.set_status(t["id"], "blocked", reason=reason)
            except Exception:  # best-effort: câu hỏi đã mở; nối tiếp vẫn có nhánh dự phòng `after_command`
                log.warning("không chuyển task %s sang blocked sau câu hỏi lệnh", t["id"], exc_info=True)
        seen[t["id"]] = digest
        live = {r[0] for r in self.conn.execute("SELECT id FROM tasks WHERE status NOT IN ('done','archived') AND deleted_at IS NULL")}
        self.hub.store.state_set(BLOCKQ_KEY, {k: v for k, v in seen.items() if k in live})
        log.info("task %s: block_reason có %d lệnh cho người → câu hỏi %s", t["id"], len(cmds), q["id"])
        return q["id"]

    def _forget_stale(self, task_id: str) -> None:
        rep = dict(self.hub.store.state_get(STALE_KEY) or {})
        if rep.pop(task_id, None) is not None:
            self.hub.store.state_set(STALE_KEY, rep)

    def _push_manager(self, t: dict[str, Any], kind: str, key: str, text: str) -> None:
        mgr = getattr(self.hub, "manager", None)
        if mgr is None or not mgr.agent_id():
            return
        mgr._push(kind, key, text, cap=600, task_id=t["id"], team_id=t.get("team_id"))

    def _on_command_question_cancelled(self, ev: Any) -> None:
        """Người huỷ câu hỏi lệnh → task vẫn `blocked` nhưng điều phối viên chưa từng nhận `task_blocked` (bị nén vì có câu hỏi) → báo ngay."""
        qs = getattr(self.hub, "questions", None)
        qid = (ev.payload or {}).get("question_id")
        if qs is None or not qid:
            return
        q = qs.get(qid)
        if q.get("source") != "block_command":
            return
        self._forget_stale(ev.task_id)
        t = self.hub.tasks.maybe(ev.task_id)
        if t is None or t["status"] != "blocked" or t.get("deleted_at") or qs.pending_for_task(t["id"]):
            return
        self._push_manager(t, "task_blocked", f"tb:{t['id']}:{t.get('updated_at')}:qc:{qid}",
                           f"task {t['id']} '{str(t.get('title') or '')[:80]}' BLOCKED: the owner declined to run the command(s) in its block "
                           f"reason (question {qid} cancelled). Reason: {str(t.get('block_reason') or '')[:200]}. Decide another way: reassign, "
                           "change the approach, or cancel it — never leave it silently.")

    def after_command(self, task_id: str, qid: str) -> None:
        """Người chọn "Đã chạy xong" (câu hỏi `block_command`, đã gỡ blocked hoặc task không còn blocked): đẩy task đi tiếp.

        Task gốc đã tách việc được gỡ về `running` nhưng không có sự kiện task con nào gọi `_refresh_root` → gọi lại ngay (ghép nhánh tích
        hợp / gộp kết quả nếu mọi task con đã xong). Còn đứng yên không run sống → báo điều phối viên (không chờ thêm `stale_after_h`)."""
        self._forget_stale(task_id)
        t = self.hub.tasks.maybe(task_id)
        if t is None or t["status"] in ("done", "archived") or t.get("deleted_at"):
            return
        if t.get("kind") == "root" and t.get("decomposed") and t["status"] == "running":
            try:
                self.disp._refresh_root({"origin_task_id": t["id"]})
            except Exception:  # best-effort: không gộp được ngay → điều phối viên vẫn nhận mục bên dưới
                log.warning("làm mới task gốc %s sau câu hỏi lệnh lỗi", t["id"], exc_info=True)
            t = self.hub.tasks.maybe(task_id) or t
        if t["status"] in ("done", "archived", "blocked") or self.has_live_run(t):
            return  # đã xong / lại blocked (task_blocked tự báo) / đang chạy
        if t["status"] in ("ready", "triage", "todo"):
            self.disp.kick()
            return  # dispatcher nhận lại task
        self._push_manager(t, "task_owner_done", f"tod:{t['id']}:{qid}",
                           f"task {t['id']} '{str(t.get('title') or '')[:80]}': the owner ran the command(s) from its block reason and answered "
                           f"question {qid} ('{DONE_LABEL}'), but the task is {t['status']} with no live run. Continue it now (task_retry, a new "
                           "subtask, or close it if the command finished the job).")

    def _last_run(self, t: dict[str, Any]) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT id FROM runs WHERE task_id=? ORDER BY queued_at DESC LIMIT 1", (t["id"],)).fetchone()
        run = self.hub.store.get_run(r[0]) if r else None
        if run is not None:
            return {**run, "task_id": t["id"]}
        aid = t.get("assignee_agent_id")
        return {"id": None, "agent_id": aid, "task_id": t["id"], "session_id": None, "run_opts": {}} if aid else None

    # ------------------------------------------------------------------ danh sách cho chủ hub (CHỈ ĐỌC)
    def stuck_list(self, hours: float | None = None, limit: int = 200) -> dict[str, Any]:
        """Task treo cho người quyết: phụ thuộc đã mất, blocked, đứng yên > `hours` (mặc định `tasks.stale_after_h`) không run sống,
        hoặc `todo` chờ một cha đang treo. Không đổi gì — kèm lệnh gợi ý (`cfharness task …`)."""
        from ..redact import redact_str

        h = float(hours) if hours is not None else (self.stale_after_h() or 24.0)
        now = _now()
        st = ",".join("?" * len(OPEN_OR_BLOCKED))
        rows = [self.hub.store._row("tasks", r) for r in self.conn.execute(  # type: ignore[misc]
            f"SELECT * FROM tasks WHERE deleted_at IS NULL AND status IN ({st}) ORDER BY updated_at", OPEN_OR_BLOCKED)]
        stale_ids = {t["id"] for t in self._stale_rows(h, now)}
        items: dict[str, dict[str, Any]] = {}
        for t in rows:
            reasons: list[str] = []
            gone = self.gone_parents(t) if t["status"] in ("todo", "ready", "blocked", "triage") else []
            if gone or str(t.get("block_reason") or "").startswith(DEP_GONE):
                reasons.append(DEP_GONE)
            if t["status"] == "blocked":
                reasons.append("blocked")
            if t["id"] in stale_ids:
                reasons.append("stale")
            cmds = human_commands(t.get("block_reason"))
            if cmds:
                reasons.append("needs_command")
            if not reasons:
                continue
            upd = _parse(t.get("updated_at")) or now
            items[t["id"]] = {
                "id": t["id"], "title": t.get("title"), "status": t["status"], "kind": t.get("kind"), "team_id": t.get("team_id"),
                "assignee": t.get("assignee_agent_id"), "origin_task_id": t.get("origin_task_id"), "updated_at": t.get("updated_at"),
                "idle_h": round((now - upd).total_seconds() / 3600, 1), "reasons": reasons, "gone_parents": gone,
                "block_reason": redact_str(str(t.get("block_reason") or ""))[:400] or None, "commands": [redact_str(c) for c in cmds],
                "question_id": self._pending_question(t["id"]), "live_run": self.has_live_run(t), "waiting_on": [],
            }
        for t in rows:  # todo chờ cha đang treo
            if t["status"] != "todo":
                continue
            waiting = [p for p in self.hub.tasks.parents(t["id"]) if p in items]
            if not waiting:
                continue
            it = items.get(t["id"])
            if it is None:
                upd = _parse(t.get("updated_at")) or now
                it = items[t["id"]] = {
                    "id": t["id"], "title": t.get("title"), "status": t["status"], "kind": t.get("kind"), "team_id": t.get("team_id"),
                    "assignee": t.get("assignee_agent_id"), "origin_task_id": t.get("origin_task_id"), "updated_at": t.get("updated_at"),
                    "idle_h": round((now - upd).total_seconds() / 3600, 1), "reasons": [], "gone_parents": [], "block_reason": None,
                    "commands": [], "question_id": self._pending_question(t["id"]), "live_run": False, "waiting_on": []}
            it["waiting_on"] = waiting
            it["reasons"].append("waiting_on_stuck")
        out = sorted(items.values(), key=lambda x: -float(x["idle_h"]))[: max(1, int(limit))]
        for it in out:
            it["suggest"] = self._suggest(it)
        return {"stale_after_h": h, "count": len(items), "tasks": out}

    @staticmethod
    def _suggest(it: dict[str, Any]) -> list[str]:
        tid = it["id"]
        s: list[str] = []
        if it.get("question_id"):
            s.append(f"cfharness answer {it['question_id']} 1")
        if it["status"] == "blocked" and DEP_GONE not in it["reasons"]:
            s.append(f"cfharness task unblock {tid}")
        elif it["status"] in ("ready", "triage", "todo") and "stale" in it["reasons"] and DEP_GONE not in it["reasons"]:
            s.append(f"cfharness task retry {tid}")
        s.append(f"cfharness task archive {tid}")
        return s
