"""Chat với điều phối viên trên terminal — phần THUẦN dùng chung cho REPL (`cfharness chat`) và TUI (`top` → phím `m`).

- `ChatState`: theo dõi MỘT hội thoại (kênh `cli`): run của hội thoại (kể cả run tiếp nối sau approval, nhận qua
  `run.queued.parent_run_id`), chữ đang chạy (`message.delta`/`message.complete`), tool đang dùng, trạng thái bận/chờ duyệt.
  `apply(ev)` nhận event wire (`events.subscribe` agent = điều phối viên, level detail) → danh sách mục cần in.
- Mục (dict): `kind` ∈ user | manager | notify | action | approval | note | steer. `render(item)` → renderable `rich`.
- Mọi chữ của agent qua `termsafe.clean` + `rich.text.Text` (không markup): không chèn được ANSI/OSC, bidi, `[link=…]`.
- Lệnh trực tiếp `@agent …` / `@team:x …` (docs/dev-notes/plan-mention-direct.md §4.1, §8b): `mention_of` (đích ở đầu tin người,
  để tô), `mention_entries`/`filter_mentions` (gợi ý từ RPC `manager.mentions`, hoặc dự phòng từ ảnh chụp agent), tin hub
  `notify_kind=direct_*` và dòng phản hồi `manager.chat{direct}`. Mô tả/tên agent là DỮ LIỆU → `one_line`.
Không I/O, không Textual — test thuần được.
"""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any

from rich.console import Group
from rich.padding import Padding
from rich.text import Text

from ..session_search import fold
from ..termsafe import clean, one_line
from ..tui.model import short_tool
from ..ui import theme as th
from ..web.present import mgr_action_item, mgr_message

CHANNEL = "cli"
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
TERMINAL = ("run.completed", "run.failed", "run.cancelled", "run.interrupted")
FAIL_PREFIX = "(Điều phối viên không trả lời được:"  # tin `manager.service._finish_run` ghi khi run không xong → lịch sử biết là lỗi

# Style lấy từ bảng màu chung `ui/theme.py` (docs/dev-notes/cli-design.md §2) — chat, `top` và CLI là một sản phẩm
C_USER = th.USER
C_MGR = th.MGR
# Bảng agent + thẻ duyệt/câu hỏi của REPL (`agentsview.py`) — gom style ở đây để thay theme sau mà không sửa logic
C_DIM = th.MUTED
C_FAINT = th.MUTED
C_MID = th.MUTED
C_SOFT = th.MUTED
C_TOOL = th.INFO
C_BADGE = th.ALARM
C_CARD = f"bold {th.WARN}"
C_CARD_BAR = th.WARN
C_QUESTION = f"bold {th.INFO}"
C_OK = th.OK
C_WARN = th.WARN
C_ERR = th.ERR_STRONG
_AG = th.STATUS["agent"]
_QUEUED = th.STATUS["run"]["queued"]
# trạng thái một dòng agent: (biểu tượng, nhãn, style). Biểu tượng = `th.STATUS` (dùng chung với `top` và CLI)
AGENT_STATE: dict[str, tuple[str, str, str]] = {
    "running": (_AG["working"].icon, "đang chạy", _AG["working"].style),
    "queued": (_QUEUED.icon, "chờ slot", _QUEUED.style),
    "waiting_task": (_QUEUED.icon, "task đang chờ", _QUEUED.style),
    "approval": (_AG["waiting"].icon, "chờ duyệt", _AG["waiting"].style),
    "human": (_AG["waiting_human"].icon, "chờ bạn duyệt", _AG["waiting_human"].style),
    "manager": (_AG["waiting"].icon, "điều phối viên đang xử lý", th.MGR),
    "error": (_AG["error"].icon, "lỗi", _AG["error"].style),
}


def _unicode() -> bool:
    """Ký hiệu unicode hay ASCII (`th.detect`): conhost cũ / code page gốc không phải UTF → ASCII (cli-design.md §6)."""
    return th.detect().unicode


def hhmm(ts: Any) -> str:
    """ISO UTC → giờ máy `HH:MM`; rỗng nếu không đọc được."""
    if not ts:
        return datetime.now().strftime("%H:%M")
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d.astimezone().strftime("%H:%M")
    except ValueError:
        return ""


def _direct_fields(p: dict[str, Any]) -> dict[str, Any]:
    return {"notify_kind": str(p.get("notify_kind")), "target": direct_target(p), "task_id": p.get("task_id")}


def history_items(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`manager.history` (cũ → mới) → mục để in lại."""
    out: list[dict[str, Any]] = []
    for r in rows:
        m = mgr_message(r) if isinstance(r, dict) else None
        if not m or m.get("tick"):
            continue
        if m["kind"] == "user":
            out.append({"kind": "user", "text": m["text"], "ts": m.get("ts"), "run_id": m.get("run_id")})
        elif m["kind"] == "note":  # tin hệ thống của hub (vd lịch chạy bắn vào hội thoại — role `schedule`)
            out.append({"kind": "note", "text": m["text"], "ts": m.get("ts"), "run_id": m.get("run_id")})
        else:
            it = {"kind": "notify" if m.get("notify") else "manager", "text": m["text"], "ts": m.get("ts"),
                  "ok": not str(m["text"] or "").startswith(FAIL_PREFIX), "run_id": m.get("run_id")}
            if m.get("notify") and str(r.get("notify_kind") or "").startswith("direct_"):
                it.update(_direct_fields(r))
            out.append(it)
    return out


def timeline(rows: list[dict[str, Any]], action_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tin của hội thoại + thẻ `manager.action` của các run thuộc hội thoại, theo thời gian (thẻ đứng trước trả lời cùng run)."""
    items = history_items(rows)
    runs = {r.get("run_id") for r in rows if isinstance(r, dict) and r.get("run_id")}
    acts = [mgr_action_item(e) for e in action_events if e.get("type") == "manager.action" and e.get("run_id") in runs]
    order = {"user": 0, "note": 0, "action": 1, "approval": 1, "manager": 2, "notify": 2}
    return sorted(items + acts, key=lambda it: (str(it.get("ts") or ""), order.get(str(it.get("kind")), 3)))


LIVE = ("queued", "running", "waiting_human")


def pending_run(rows: list[dict[str, Any]]) -> str | None:
    """Run của tin người CUỐI chưa có trả lời (ứng viên "đang làm" khi mở lại hội thoại)."""
    last_user = next((r for r in reversed(rows) if r.get("role") == "user" and r.get("run_id")), None)
    if last_user is None:
        return None
    if any(r.get("role") == "manager" and int(r.get("id") or 0) > int(last_user.get("id") or 0) for r in rows):
        return None
    return str(last_user["run_id"])


# ---------------------------------------------------------------------- lệnh trực tiếp @agent / @team (plan-mention-direct §4.1, §8b)
# Cú pháp phân tích ở DAEMON; client chỉ dùng để tô đích trong tin người (chỉ ở ĐẦU tin, phải có nội dung sau token).
MENTION_RE = re.compile(r"^\s*@(?:(agent|team):)?([a-z0-9][a-z0-9_-]{0,62})\s+(.+)$", re.S | re.I)
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
MENTION_STATE = {"idle": "rảnh", "running": "đang chạy", "paused": "tạm dừng", "ok": "", "estop": "ESTOP"}
DIRECT_MODE = {"new": "lượt mới", "continue": "tiếp phiên trước", "steer": "chèn vào lượt đang chạy"}
# notify_kind → (biểu tượng, nhãn, tone)
DIRECT_KIND = {
    "direct_started": ("▶", "Giao trực tiếp →", "info"),
    "direct_done": ("✓", "Xong —", "ok"),
    "direct_failed": ("✗", "Không xong —", "err"),
    "direct_waiting": ("⏸", "Cần bạn duyệt —", "warn"),
}


def mention_of(text: Any) -> tuple[str, str | None, str] | None:
    """Tin người bắt đầu bằng lệnh trực tiếp → `(token, kind|None, id)` (token = đúng chữ người gõ, vd `@team:web-dev`)."""
    m = MENTION_RE.match(clean(text).rstrip())
    if m is None:
        return None
    kind, ident = m.group(1), m.group(2)
    token = "@" + (f"{kind}:" if kind else "") + ident
    return token, (kind.lower() if kind else None), ident.lower()


def direct_target(p: dict[str, Any]) -> str:
    """Nhãn đích của tin hub / phản hồi lệnh trực tiếp: `nghien-cuu` hoặc `team:web-dev` (id đã làm sạch)."""
    if p.get("team_id") or p.get("kind") == "team":
        tid = p.get("team_id") or p.get("target")
        return f"team:{one_line(tid, 64)}" if tid else "team"
    aid = p.get("agent_id") or p.get("target")
    return one_line(aid, 64) if aid else "agent"


def mention_entries(res: Any) -> list[dict[str, Any]]:
    """Kết quả `manager.mentions` → mục gợi ý chuẩn hoá (team trước, rồi agent). Mọi chữ là DỮ LIỆU: `one_line` + cắt;
    `insert` dựng lại từ id hợp lệ (không tin chuỗi chèn của phía kia) — id lạ bị bỏ; agent trùng id một team → `@agent:x `
    (daemon từ chối `@x` mơ hồ)."""
    out: list[dict[str, Any]] = []
    if not isinstance(res, dict):
        return out
    groups: dict[str, list[dict[str, Any]]] = {}
    for g in ("teams", "agents"):
        rows = res.get(g)
        groups[g] = [r for r in rows if isinstance(r, dict) and _ID_RE.match(str(r.get("id") or ""))] if isinstance(rows, list) else []
    team_ids = {str(r["id"]) for r in groups.get("teams", [])}
    for group, kind in (("teams", "team"), ("agents", "agent")):
        for r in groups.get(group, []):
            ident = str(r["id"])
            if kind == "team":
                ins = f"@team:{ident} "
            else:
                ins = f"@agent:{ident} " if ident in team_ids else f"@{ident} "
            running = r.get("running")
            out.append({"kind": kind, "id": ident, "insert": ins, "name": one_line(r.get("name"), 40), "desc": one_line(r.get("desc"), 60),
                        "state": one_line(r.get("state"), 16), "running": running if isinstance(running, int) and running > 0 else 0,
                        "disabled": bool(r.get("disabled")), "reason": one_line(r.get("reason"), 60) if r.get("disabled") else ""})
    return out


def snapshot_mentions(rows: Any, manager_id: str | None) -> list[dict[str, Any]]:
    """Dự phòng khi daemon chưa có `manager.mentions`: agent trong ảnh chụp `tui.snapshot` (bỏ điều phối viên; tạm dừng = mờ)."""
    agents = []
    for r in rows or []:
        d = getattr(r, "data", r)
        if not isinstance(d, dict) or d.get("id") == manager_id:
            continue
        paused = d.get("status") == "paused"
        agents.append({"id": d.get("id"), "name": d.get("name"), "desc": d.get("role") or d.get("description"),
                       "state": "paused" if paused else ("running" if d.get("status") in ("working", "waiting", "waiting_human") else "idle"),
                       "disabled": paused, "reason": "agent đang tạm dừng" if paused else None})
    return mention_entries({"agents": agents})


def filter_mentions(entries: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    """Lọc gợi ý theo chữ sau `@` (`ngh`, `team:web`): id/chữ chèn bắt đầu bằng → trước; tên/mô tả chứa (gấp dấu) → sau."""
    p = fold(str(prefix or "").lower())
    kind = None
    for k in ("team:", "agent:"):
        if p.startswith(k):
            kind, p = k[:-1], p[len(k):]
    first, rest = [], []
    for e in entries:
        if kind and e["kind"] != kind:
            continue
        if not p or e["id"].startswith(p):
            first.append(e)
        elif p in fold(f"{e['id']} {e['name']} {e['desc']}".lower()):
            rest.append(e)
    return first + rest


def mention_meta(e: dict[str, Any]) -> str:
    """Mô tả một dòng của mục gợi ý: `tên · trạng thái · mô tả` — mục không chọn được: `⊘ lý do`."""
    if e.get("disabled"):
        return f"⊘ {e.get('reason') or 'không giao được'}"
    st = MENTION_STATE.get(str(e.get("state") or ""), str(e.get("state") or ""))
    if e.get("state") == "running" and e.get("running"):
        st = f"đang chạy {e['running']}"
    parts = [x for x in ((f"team · {e['name']}" if e["kind"] == "team" else e.get("name")), st, e.get("desc")) if x]
    return one_line(" · ".join(parts), 90)


def direct_sent_text(d: dict[str, Any]) -> str:
    """Phản hồi `manager.chat{direct}` → dòng hub ngắn."""
    mode = DIRECT_MODE.get(str(d.get("mode") or ""), one_line(d.get("mode"), 20))
    ref = d.get("run_id") or d.get("task_id")
    return (f"đã giao trực tiếp cho {direct_target(d)}" + (f" · {mode}" if mode else "")
            + (f" · {'task' if d.get('task_id') and not d.get('run_id') else 'run'} {one_line(ref, 40)}" if ref else ""))


def candidates_text(message: str, data: Any) -> str | None:
    """Lỗi `Conflict` kèm `data.candidates` (không khớp / trùng agent-team) → ghi chú có gợi ý chữ cần gõ."""
    cands = data.get("candidates") if isinstance(data, dict) else None
    if not isinstance(cands, list):
        return None
    ins = []
    for c in cands[:5]:
        if not isinstance(c, dict) or not _ID_RE.match(str(c.get("id") or "")):
            continue
        ins.append(f"@team:{c['id']}" if c.get("kind") == "team" else f"@{c['id']}")
    tail = f" — ý bạn là: {', '.join(ins)}" if ins else ""
    return f"chưa giao: {one_line(message, 200)}{tail}"


class ChatState:
    def __init__(self, manager_id: str, conversation_id: str | None = None, *, name: str | None = None) -> None:
        self.manager_id = manager_id
        self.name = name or manager_id
        self.conversation_id = conversation_id
        self.runs: set[str] = set()
        self.active_run: str | None = None
        self.busy = False
        self.busy_since = 0.0
        self.draft = ""
        self.activity = ""  # tool đang dùng
        self._msg_done = False
        self.waiting_approval: str | None = None
        self.last_seq = 0
        self.epoch: str | None = None
        # False: không trả mục approval (REPL in thẻ duyệt cho MỌI agent từ firehose — tránh in hai lần); trạng thái vẫn cập nhật
        self.show_approvals = True
        self.direct_seen: set[str] = set()  # run/task của lệnh trực tiếp đã in dòng phản hồi → bỏ tin hub `direct_started` trùng

    # ------------------------------------------------------------------ hành động của người
    def resume(self, rows: list[dict[str, Any]], run: dict[str, Any] | None) -> None:
        """Mở lại hội thoại: nhận các run đã biết; `run` (từ `run.get` của `pending_run`) còn sống → trạng thái bận."""
        self.runs.update(str(r["run_id"]) for r in rows if isinstance(r, dict) and r.get("run_id"))
        if run and run.get("status") in LIVE:
            self.busy = True
            self.active_run = run["id"]
            self.busy_since = time.monotonic()
            self.runs.add(run["id"])

    def switch(self, conversation_id: str | None) -> None:
        self.conversation_id = conversation_id
        self.runs.clear()
        self._idle()

    def sent(self, res: dict[str, Any], text: str) -> list[dict[str, Any]]:
        """Kết quả `manager.chat` → mục (tin người đã in ở phía nhập; đây chỉ cập nhật trạng thái + dòng steer)."""
        self.conversation_id = res.get("conversation_id") or self.conversation_id
        d = res.get("direct")
        if isinstance(d, dict):  # lệnh trực tiếp: điều phối viên KHÔNG chạy → không bận, run của agent không thuộc hội thoại
            for ref in (d.get("run_id"), d.get("task_id")):
                if ref:
                    self.direct_seen.add(str(ref))
            return [{"kind": "direct", "text": direct_sent_text(d), "target": direct_target(d), "mode": d.get("mode")}]
        rid = res.get("run_id")
        if rid:
            self.runs.add(rid)
        if res.get("steered"):
            return [{"kind": "steer", "text": "đã chèn tin vào lượt điều phối viên đang làm"}]
        self.active_run = rid
        self.busy = True
        self.busy_since = time.monotonic()
        self.draft = ""
        self.activity = ""
        out: list[dict[str, Any]] = []
        if res.get("switched_from"):
            out.append({"kind": "note", "text": f"điều phối viên đã đổi — chuyển sang hội thoại {res['conversation_id']}"})
        return out

    def _idle(self) -> None:
        self.busy = False
        self.active_run = None
        self.draft = ""
        self._msg_done = False
        self.activity = ""
        self.waiting_approval = None

    # ------------------------------------------------------------------ event
    def apply(self, ev: dict[str, Any]) -> list[dict[str, Any]]:
        seq = ev.get("seq")
        if isinstance(seq, int) and (ev.get("epoch") in (None, self.epoch) or self.epoch is None):
            self.last_seq = max(self.last_seq, seq)
        t = str(ev.get("type") or "")
        p = ev.get("payload") or {}
        rid = ev.get("run_id")
        if t == "manager.reply":
            kind = p.get("kind") or "reply"
            if kind == "tick":
                return []
            cid = p.get("conversation_id")
            if kind == "notify" and cid is None:
                return [{"kind": "notify", "text": p.get("text"), "ts": ev.get("ts")}]
            if cid != self.conversation_id or self.conversation_id is None:
                return []
            item = {"kind": "notify" if kind == "notify" else "manager", "text": p.get("text"), "ts": ev.get("ts"),
                    "ok": p.get("ok", True) is not False, "outcome": p.get("outcome"), "run_id": p.get("run_id") or rid}
            if kind == "notify" and str(p.get("notify_kind") or "").startswith("direct_"):
                item.update(_direct_fields(p))
                ref = p.get("run_id") or p.get("task_id")
                if p.get("notify_kind") == "direct_started" and ref and str(ref) in self.direct_seen:
                    return []  # đã in dòng phản hồi của `manager.chat` cho chính lệnh này
            if kind != "notify":
                self._idle()
            return [item]
        if t == "run.queued" and p.get("parent_run_id") and p.get("parent_run_id") in self.runs and rid:
            self.runs.add(rid)
            self.active_run = rid
            return []
        if rid not in self.runs:
            return []
        if t == "message.delta":
            if not ev.get("subagent_id"):
                if self._msg_done:  # tin mới của cùng lượt (sau tool) → chữ chạy bắt đầu lại
                    self.draft, self._msg_done = "", False
                self.draft += str(p.get("text") or "")
            return []
        if t == "message.complete":
            if not ev.get("subagent_id"):
                self.draft, self._msg_done = str(p.get("text") or ""), True
            return []
        if t == "tool.start":
            self.activity = str(p.get("name") or "")
            return []
        if t == "tool.complete":
            self.activity = ""
            return []
        if t == "manager.action":
            return [mgr_action_item(ev)]
        if t == "approval.open":
            self.waiting_approval = str(p.get("request_id") or "")
            if not self.show_approvals:
                return []
            return [{"kind": "approval", "request_id": self.waiting_approval, "preview": p.get("preview"), "reason": p.get("reason"),
                     "tool": p.get("tool")}]
        if t == "approval.waiting_human":
            if not self.show_approvals:
                return []
            return [{"kind": "note", "text": f"lượt tạm dừng chờ bạn duyệt {p.get('request_id')} — duyệt/từ chối xong điều phối viên tự làm tiếp",
                     "tone": "warn"}]
        if t == "approval.resolved":
            self.waiting_approval = None
            if not self.show_approvals:
                return []
            dec = {"allowed": "đã cho phép", "denied": "đã từ chối", "cancelled": "đã huỷ"}.get(str(p.get("decision")), str(p.get("decision")))
            return [{"kind": "note", "text": f"yêu cầu {p.get('request_id')}: {dec}" + (f" (qua {p.get('channel')})" if p.get("channel") else "")}]
        return []

    # ------------------------------------------------------------------ trạng thái (thanh dưới / spinner)
    def status_text(self, width: int = 100, *, busy_hint: str = "Ctrl-C dừng", idle_hint: str = "/help lệnh · Ctrl-D thoát") -> Text:
        """Một dòng trạng thái: bận → spinner + thời gian + tool/chữ đang chạy; rảnh → gợi ý."""
        t = Text()
        if self.busy:
            el = time.monotonic() - self.busy_since
            t.append(f" {SPINNER[int(el * 8) % len(SPINNER)]} ", style=C_MGR)
            if self.waiting_approval:
                t.append(f"chờ bạn duyệt {self.waiting_approval}", style=f"bold {th.WARN}")
            else:
                t.append("đang nghĩ…", style="magenta")
            t.append(f" {int(el)}s", style=th.MUTED)
            if self.activity:
                t.append(f"  ⚙ {one_line(short_tool(self.activity), 32)}", style=th.MUTED)
            hint = f"  {busy_hint}"
            room = width - len(t.plain) - len(hint) - 3
            tail = one_line(self.draft.rsplit("\n", 1)[-1] if self.draft.strip() else "", room) if room >= 12 else ""
            if tail:
                t.append(f"  {tail}", style=f"italic {th.MUTED}")
            t.append(hint, style=th.MUTED)
        else:
            t.append(" ◆ ", style=C_MGR)
            t.append(self.name, style=th.HEAD)
            t.append(f"  · hội thoại {self.conversation_id or '(mới)'}", style=th.MUTED)
            t.append(f"   {idle_hint}", style=th.MUTED)
        return t


# ---------------------------------------------------------------------- vẽ mục
def _header(label: str, style: str, ts: Any, extra: str = "") -> Text:
    h = Text()
    h.append(label, style=style)
    if extra:
        h.append(f" {extra}", style=th.MUTED)
    tm = hhmm(ts)
    if tm:
        h.append(f"  {tm}", style=th.MUTED)
    return h


def _body(text: Any, style: str = "") -> Padding:
    """Thân tin: chữ đã làm sạch, thụt 2 cột (xuống dòng mềm vẫn thẳng hàng)."""
    return Padding(Text(clean(text).rstrip("\n") or "(trống)", style=style), (0, 0, 0, 2), expand=False)


C_MENTION = f"bold {th.INFO}"  # đích lệnh trực tiếp (`@nghien-cuu`)
_TONE = {"info": th.INFO, "ok": th.OK, "err": th.ERR, "warn": th.WARN}


def mention_body(text: Any, style: str = "") -> Text:
    """Chữ tin người; bắt đầu bằng lệnh trực tiếp → token đích tô màu, phần còn lại thường. Chữ đã `clean` trước khi khớp."""
    s = clean(text).rstrip("\n") or "(trống)"
    t = Text()
    m = MENTION_RE.match(s)
    if m is None:
        t.append(s, style=style)
        return t
    lead = s[: m.start(3)]
    tok = lead.strip()
    pre = lead[: lead.index(tok)] if tok else ""
    t.append(pre, style=style)
    t.append(tok, style=C_MENTION)
    t.append(lead[len(pre) + len(tok):] + s[m.start(3):], style=style)
    return t


def direct_head(item: dict[str, Any]) -> tuple[str, str, str]:
    """Tin hub `direct_*` → (biểu tượng, nhãn đầu dòng, style)."""
    icon, label, tone = DIRECT_KIND.get(str(item.get("notify_kind")), ("●", "Lệnh trực tiếp —", "info"))
    return icon, f"{label} {item.get('target') or ''}".rstrip(), _TONE[tone]


def render(item: dict[str, Any], *, manager_name: str = "Điều phối viên") -> Any:
    k = item.get("kind")
    if k == "user":
        head = _header("❯ Bạn", C_USER, item.get("ts"))
        mt = mention_of(item.get("text"))
        if mt is None:
            return Group(Text(""), head, _body(item.get("text")))
        head.append(f"  → giao trực tiếp {one_line(mt[0][1:], 70)}", style=C_MENTION)
        return Group(Text(""), head, Padding(mention_body(item.get("text")), (0, 0, 0, 2), expand=False))
    if k == "direct":
        t = Text(f"  {th.STATUS['run']['resumed'].icon} ", style=C_MENTION)
        t.append(clean(item.get("text")), style=th.MUTED)
        return t
    if k == "notify" and str(item.get("notify_kind") or "").startswith("direct_"):
        icon, label, style = direct_head(item)
        return Group(Text(""), _header(f"{icon} {label}", f"bold {style}", item.get("ts")), _body(item.get("text")))
    if k == "manager":
        ok = item.get("ok", True)
        if not ok:
            return Group(Text(""), _header("◆ " + manager_name, th.ERR_STRONG, item.get("ts"), "— không trả lời được"),
                         _body(item.get("text"), th.ERR))
        return Group(Text(""), _header("◆ " + manager_name, C_MGR, item.get("ts")), _body(item.get("text")))
    if k == "notify":
        return Group(Text(""), _header("✉ Thông báo từ " + manager_name, f"bold {th.WARN}", item.get("ts")), _body(item.get("text")))
    if k == "action":
        t = Text("  ")
        ok = item.get("ok", True)
        u = _unicode()
        t.append(f"{th.glyph('ok', u)} " if ok else f"{th.glyph('err', u)} ", style=th.OK if ok else th.ERR)
        t.append(one_line(item.get("summary") or item.get("tool") or "hành động", 140), style=th.MUTED if ok else th.ERR)
        tgt = item.get("target") or {}
        if tgt.get("label"):
            t.append(f"  → {one_line(tgt['label'], 60)}", style=th.MUTED)
        if not ok and item.get("error"):
            t.append(f"  ({one_line(item['error'], 120)})", style=th.MUTED)
        return t
    if k == "approval":
        rid = one_line(item.get("request_id"), 40)
        t = Text(f"  {th.STATUS['approval']['waiting_human'].icon} ", style=f"bold {th.WARN}")
        t.append("Điều phối viên cần bạn duyệt: ", style=th.WARN)
        t.append(one_line(item.get("preview") or item.get("tool") or "", 160))
        if item.get("reason"):
            t.append(f"\n     lý do: {one_line(item['reason'], 160)}", style=th.MUTED)
        t.append("\n     ")
        t.append(th.hint(f"duyệt: `cfharness approve {rid}` · từ chối: `cfharness deny {rid}`", th.detect()))
        return t
    if k == "steer":
        return Text(f"  {th.STATUS['run']['resumed'].icon} {item.get('text')}", style=th.MUTED)
    tone = {"warn": th.WARN, "err": th.ERR}.get(str(item.get("tone") or ""), th.MUTED)
    return Text(f"  {th.glyph('bullet', _unicode())} {clean(item.get('text'))}", style=f"italic {tone}")


REPL_KEYS = (("Enter", "gửi"), ("Ctrl-V", "dán ảnh"), ("/help", "lệnh"), ("Ctrl-C", "dừng lượt"), ("Ctrl-D", "thoát"))
TUI_KEYS = (("Enter", "gửi"), ("Ctrl-V", "dán ảnh"), ("Ctrl-T", "dừng lượt"), ("Ctrl-N", "hội thoại mới"), ("Esc", "về bảng"))
FULL_KEYS = (("Enter", "gửi"), ("Esc", "dừng lượt"), ("kéo chuột", "copy"), ("click", "mở tool/agent"), ("Ctrl-G", "bảng agent"),
             ("/help", "lệnh"), ("Ctrl-D", "thoát"))  # `cfharness chat` fullscreen (tui/chat.py)


def banner(manager_id: str, conversation_id: str | None, *, title: str | None = None, resumed: int = 0,
           keys: tuple[tuple[str, str], ...] = REPL_KEYS) -> Text:
    t = Text()
    t.append("◆ ", style=C_MGR)
    t.append("Chat với điều phối viên ", style=th.HEAD)
    t.append(manager_id, style=C_MGR)
    t.append("\n  ")
    if conversation_id:
        t.append(f"hội thoại {conversation_id}", style=th.MUTED)
        if title:
            t.append(f" · {one_line(title, 50)}", style=th.MUTED)
        if resumed:
            t.append(f" · {resumed} tin trước", style=th.MUTED)
    else:
        t.append("hội thoại mới", style=th.MUTED)
    t.append("\n  ")
    for i, (k, d) in enumerate(keys):
        if i:
            t.append(" · ", style=th.MUTED)
        t.append(k, style=th.HEAD)
        t.append(f" {d}", style=th.MUTED)
    return t


from .settings_cmds import HELP as _SETTINGS_HELP  # noqa: E402 — lệnh cài đặt quyền (/perm, /trust…)

HELP = [
    ("/new", "mở hội thoại mới"),
    ("/list", "các hội thoại (kênh cli — dùng chung với TUI)"),
    ("/open <id|số>", "chuyển sang hội thoại; số = mở kết quả của /search"),
    ("/search <từ khoá>", "tìm trong mọi hội thoại/session cũ (không dấu cũng khớp, \"cụm từ\"); /open <số> để mở"),
    ("/ws [mã]", "luồng việc (mỗi epic một luồng): không mã = danh sách; có mã = sang hội thoại của luồng"),
    ("/ws new <mã> <tên>", "mở luồng mới (vd /ws new LH-55166 Monitor) và chuyển sang"),
    ("/ws state | attach <mã> | close", "STATE.md của luồng hiện tại · gắn hội thoại này vào luồng · đóng luồng"),
    ("/ws rename <tên> | rm <mã> xoa", "đổi tên luồng hiện tại · xoá hẳn luồng (hội thoại về Sảnh, task bỏ gắn luồng)"),
    ("/history [n]", "in lại n tin gần nhất (mặc định 20)"),
    ("/stop [agent|run]", "dừng lượt điều phối viên; kèm agent/run = dừng run đó (y/N)"),
    ("/agents", "bảng mọi agent: trạng thái, task, tool, token, $ (= /ps)"),
    ("/attach <agent|run>", "xem trực tiếp run của agent (màn attach của top)"),
    ("/approvals", "yêu cầu duyệt + câu hỏi đang chờ"),
    ("/approve <id> [ghi chú]", "cho phép MỘT lần (hiện lại lệnh đầy đủ, hỏi y/N)"),
    ("/deny <id> [lý do]", "từ chối yêu cầu duyệt"),
    ("/always <id>", "luôn cho phép (chỉ khi hub cho phép; xác nhận 2 bước)"),
    ("/answer <id> 1,2 [chữ]", "trả lời câu hỏi của agent"),
    *[(c, d) for c, d in _SETTINGS_HELP],
    ("/clear", "xoá màn hình"),
    ("/help", "trợ giúp"),
    ("/quit", "thoát (hoặc Ctrl-D)"),
]
COMMANDS = [c.split()[0] for c, _ in HELP] + ["/exit", "/ps"]
# Lệnh trực tiếp (không phải lệnh `/` — daemon phân tích ở đầu tin; gõ `@` để xem gợi ý agent/team)
MENTION_HELP = [
    ("@agent <việc>", "giao THẲNG cho agent (không qua điều phối viên); lần sau trong hội thoại này = tiếp phiên của agent"),
    ("@team:<team> <việc>", "giao cho team (task gốc, lead tách việc); kết quả báo về hội thoại này"),
    ("\\@…", "gửi chữ bắt đầu bằng @ cho điều phối viên (không giao trực tiếp); /new = hội thoại + phiên agent mới"),
]


def help_text() -> Text:
    t = Text()
    for c, d in HELP:
        t.append(f"  {c:<24}" if len(c) <= 24 else f"  {c}\n  {'':<24}", style=th.HEAD)
        t.append(f"{d}\n", style=th.MUTED)
    for c, d in MENTION_HELP:
        t.append(f"  {c:<24}", style=th.HEAD)
        t.append(f"{d}\n", style=th.MUTED)
    t.append("  Gõ khi điều phối viên đang làm = chèn thêm ý vào lượt đó (steer).\n", style=th.MUTED)
    t.append("  Kéo thư mục/file vào = gửi đường dẫn; kéo file ảnh vào hoặc Ctrl-V (ảnh trong clipboard) = gửi kèm ảnh (≤ 4, ≤ 5 MB).\n", style=th.MUTED)
    t.append("  Muốn gửi chữ bắt đầu bằng `/` mà trùng tên lệnh: gõ `//…`.\n", style=th.MUTED)
    t.append("  ↓ (dòng nhập trống) mở/đóng bảng agent đang chạy; Esc đóng.\n", style=th.MUTED)
    t.append("  Agent cần bạn duyệt/hỏi bạn → thẻ hiện ngay (kèm chuông): lệnh ĐẦY ĐỦ + cách xử lý.\n", style=th.MUTED)
    return t


def conv_list_text(rows: list[dict[str, Any]], current: str | None) -> Text:
    t = Text()
    if not rows:
        t.append("  (chưa có hội thoại nào — gõ tin để bắt đầu)\n", style=th.MUTED)
        return t
    for c in rows:
        mark = "▸ " if c.get("id") == current else "  "
        t.append(mark, style=C_MGR)
        t.append(f"{c.get('id')}", style=th.HEAD if c.get("id") == current else "")
        t.append(f"  {c.get('messages', 0):>3} tin · {hhmm(c.get('updated_at'))} {str(c.get('updated_at') or '')[:10]}", style=th.MUTED)
        if c.get("title"):
            t.append(f"  {one_line(c['title'], 60)}", style=th.MUTED)
        t.append("\n")
    return t


# ---------------------------------------------------------------------- /search
THREAD_LABEL = {"conversation": "hội thoại", "session": "session", "run": "run"}
ROLE_LABEL = {"user": "người", "steer": "người (chèn)", "assistant": "agent", "manager": "điều phối viên", "tool_call": "tool",
              "tool_result": "kết quả tool", "notify": "báo", "tick": "nhịp", "schedule": "lịch"}


def search_head_text(query: str, res: dict[str, Any]) -> Text:
    """Dòng đầu kết quả `/search` (chữ người gõ + số luồng)."""
    t = Text()
    n = len(res.get("threads") or [])
    t.append("  Tìm ", style=th.MUTED)
    t.append(f"“{one_line(query, 60)}”", style=th.HEAD)
    t.append(f" — {n} luồng" if n else " — không có kết quả", style=th.MUTED)
    if res.get("next_offset") is not None:
        t.append(" (còn nữa — thu hẹp từ khoá)", style=th.MUTED)
    if res.get("backfill_pending"):
        t.append(" · chỉ mục đang dựng, kết quả có thể thiếu", style=C_WARN)
    return t


def search_hit_text(n: int, t: dict[str, Any], *, snippets: int = 2) -> Text:
    """Một luồng tìm được. Tiêu đề/đoạn trích là DỮ LIỆU agent/người → `one_line` (termsafe) + Text không markup."""
    th_ = t.get("thread") or {}
    out = Text()
    out.append(f"  {n:>2}. ", style=th.HEAD)
    out.append(THREAD_LABEL.get(str(th_.get("type")), str(th_.get("type"))), style=C_MGR)
    out.append(f" {one_line(th_.get('id'), 16)}", style=th.HEAD)
    if t.get("agent_id"):
        out.append(f" · {one_line(t['agent_id'], 24)}", style=th.MUTED)
    when = str(t.get("last_ts") or "")[:10]
    out.append(f" · {t.get('matches', 0)} khớp" + (f" · {when}" if when else ""), style=th.MUTED)
    if t.get("cli"):
        out.append(" · cli", style=C_OK)
    if t.get("title"):
        out.append(f"\n      {one_line(t['title'], 90)}")
    for h in (t.get("hits") or [])[:snippets]:
        out.append(f"\n      {ROLE_LABEL.get(str(h.get('role')), one_line(h.get('role'), 16))}: ", style=th.MUTED)
        out.append(one_line(h.get("snippet"), 110), style=C_DIM)
    return out


def search_foot_text(results: list[dict[str, Any]]) -> Text:
    t = Text()
    if results:
        t.append("  /open <số> — hội thoại cli: chuyển sang; luồng khác: xem đoạn quanh chỗ khớp (chỉ đọc)", style=th.MUTED)
    return t


def transcript_text(res: dict[str, Any], *, header: str) -> Text:
    """Đoạn transcript (`session.search` around/read) — chỉ xem. Mỗi tin MỘT dòng đã làm sạch, ▶ = tin khớp."""
    t = Text()
    t.append(f"  {header}", style=th.HEAD)
    for m in res.get("messages") or []:
        t.append("\n")
        t.append("  ▶ " if m.get("anchor") else "    ", style=C_MGR)
        who = ROLE_LABEL.get(str(m.get("role")), one_line(m.get("role"), 16))
        if m.get("tool") and m.get("role") in ("tool_call", "tool_result"):
            who += f"[{one_line(m['tool'], 30)}]"
        t.append(f"{hhmm(m.get('ts'))} {who}: ", style=th.MUTED)
        t.append(one_line(m.get("text"), 300), style="" if m.get("anchor") else C_DIM)
    return t


__all__ = ["MENTION_RE", "mention_of", "mention_entries", "snapshot_mentions", "filter_mentions", "mention_meta", "mention_body",
           "direct_sent_text", "direct_target", "direct_head", "candidates_text", "REPL_KEYS", "TUI_KEYS", "FULL_KEYS", "ChatState", "timeline", "pending_run", "render", "banner", "help_text", "conv_list_text", "history_items", "CHANNEL", "COMMANDS", "HELP", "MENTION_HELP", "hhmm",
           "search_head_text", "search_hit_text", "search_foot_text", "transcript_text"]
