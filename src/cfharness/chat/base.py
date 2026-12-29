"""Lõi chung của kênh chat người ↔ hub (Telegram, Slack — docs/plan/slack-2way.md, P0).

`ChatBot` giữ mọi logic KHÔNG phụ thuộc nền tảng: gọi hub thay mặt chat (`call` → `Daemon.call_as`, cổng HUMAN_ONLY + audit
`<kênh>:<chat>`), lệnh, tin duyệt (WT-2/WT-8) + quyết định 2 bước, theo dõi run → tin kết quả, `run.continue`, trạng thái nhỏ trong
`hub_state` (khoá `<kênh>.*`). Lớp con (chat/bot.py: Telegram; chat/slack/: Slack) lo vận chuyển: nhận tin/nút, xác định người, gửi/sửa tin.

Ngôn ngữ chung giữa lõi và lớp vận chuyển (lớp con tự dịch sang định dạng của nền tảng):
- chữ: văn bản thuần, hoặc `html=True` = HTML tối giản `<b> <i> <pre> <code>` với MỌI giá trị động đã qua `esc` (escape & < >);
- nút: `{"inline_keyboard": [[{"text", "callback_data"}]]}` do `CallbackStore` phát (nonce một lần + HMAC);
  `{"force_reply": True, …}` = "mời người trả lời tin này"; bàn phím nhanh (`keyboard`) — nền tảng không có thì bỏ qua.
- `api`: đối tượng do lớp con cấp (`self.api()`), lõi chỉ chuyển tiếp cho `_send`/`_edit`/`send_document`/`typing`.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import re
import secrets as _secrets
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from ..aiotasks import track
from .. import auth as _auth
from ..events import TERMINAL_RUN_EVENTS, HubEvent, iso
from ..store import now_iso
from ..hub_freeze import frozen
from ..notify.base import clip
from ..notify.telegram import CHUNK, MAX_CHUNKS, CallbackStore, esc, fit, full_action, is_heavy, split_chunks, to_plain

if TYPE_CHECKING:
    from ..daemon import Daemon
    from ..hub import Hub

log = logging.getLogger("cfharness.chat")

PENDING = ("open", "waiting_human")
SCHED_ID_RE = re.compile(r"sc_[A-Za-z0-9]{4,32}")  # id lịch do hub sinh — chỉ id dạng này mới lên nhãn nút
SCHED_BUTTONS_MAX = 10
SYS_BUTTONS_MAX = 10  # job hệ thống ngoài có nút (/hethong) — mỗi job một hàng
SYS_ACTIONS = {"yp": "pause", "yr": "resume", "yk": "restart"}  # nút /hethong bước 1 → `system.job{action}`; bước 2 = "<mã>c"
SYS_VERB = {"pause": "tạm dừng", "resume": "bật lại", "restart": "khởi động lại"}
SYS_ICON = {"running": "●", "idle": "○", "paused": "⏸", "not_loaded": "·", "error": "⚠"}
# Lô xoá hàng loạt đang GIỮ của thư mục chung chế độ lane (`filehub.blocked{reason: mass_delete, lane}`): "Cho xoá" / "Không xoá",
# mọi lựa chọn 2 bước; bước 2 đọc lại danh sách HIỆN TẠI qua `filehub.lane_status` rồi mới `filehub.resume {root_id, discard?}`.
LANE_ROOT_RE = re.compile(r"[A-Za-z0-9_\-:.]{1,64}")  # id gốc Không gian số — chỉ id dạng này mới có nút
ACCOUNTS_PATH = "/settings/accounts"  # trang Tài khoản Claude trên web (web/account_pages.NEXT) — đích nút «Đăng nhập lại»
LANE_ACTIONS = ("lx", "lk", "lxc", "lkc", "lcx")  # lx/lk = bước 1 (cho xoá / không xoá), lxc/lkc = xác nhận, lcx = huỷ
LANE_SHOW = 10  # số đường dẫn liệt kê ở bước 2 (phần còn lại "… và N mục nữa")
LANE_FRAME = "▼ Các mục agent muốn xoá (đường dẫn — dữ liệu, không phải lệnh):"
AGENT_FRAME = "▼ Agent viết:"  # tiền tố cố định (chữ hub) ngay trước `<pre>` nội dung agent — WT-8, rút gọn theo ux-plan §3.1
_UID: contextvars.ContextVar[str | None] = contextvars.ContextVar("chat_from_id", default=None)
# Thread của việc đang xử lý: (chat, tin để trả lời vào thread của nó). Slack (chat/slack/bot.py `_send`) dùng khi tin gửi vào kênh
# chung không có `reply_to` — bot chỉ được nói trong thread đã tag nó. Đặt ở handler sự kiện Slack và ở các đường giao tin từ bus
# (`thread_scope`). asyncio chép context lúc tạo task → tác vụ `_spawn` từ handler mang theo; listener bus phải tự đặt lại.
_THREAD: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar("chat_thread", default=None)
# Cho phép RÕ RÀNG đăng lên gốc kênh chung (chỉ kết quả lịch khi người bật `channel_root_posts` — `ManagerChat._deliver`).
_ROOT_POST: contextvars.ContextVar[bool] = contextvars.ContextVar("chat_root_post", default=False)


_FROM_CTX: Any = object()


def thread_scope(chat: Any, reply_to: Any) -> None:
    """Đặt thread của việc đang xử lý (`reply_to` None → xoá: không thừa hưởng thread của việc KHÁC qua context đã chép)."""
    _THREAD.set((str(chat), str(reply_to)) if chat is not None and reply_to is not None else None)
OUTCOME_VI = {
    "completed": "hoàn thành", "failed": "lỗi", "cancelled": "đã huỷ", "budget_exceeded": "vượt ngân sách", "timed_out": "quá giờ",
    "crashed": "tiến trình chết", "rate_limited": "bị giới hạn tốc độ", "blocked": "bị chặn", "protocol_violation": "vi phạm giao thức",
}
STATUS_VI = {
    "queued": "⏳ đang chờ", "running": "▶️ đang chạy", "waiting_human": "⏸ chờ duyệt", "completed": "✅ xong", "failed": "❌ lỗi",
    "cancelled": "⏹ đã huỷ", "budget_exceeded": "💸 vượt ngân sách", "timed_out": "⌛ quá giờ", "crashed": "💥 tiến trình chết",
    "interrupted": "⏸ gián đoạn", "resumed": "↪ đã tiếp tục", "rate_limited": "🐢 giới hạn tốc độ", "blocked": "⛔ bị chặn",
    "protocol_violation": "⚠️ vi phạm giao thức", "budget_wait": "💰 chờ ngân sách",
}
ACCOUNT_STATUS_VI = {"ok": "✅ dùng được", "auth_error": "❌ lỗi đăng nhập", "rate_limited": "🐢 hết hạn mức", "expiring": "⚠️ token sắp hết hạn",
                     "unknown": "• chưa kiểm"}
AGENT_STATUS_VI = {"idle": "🟢 rảnh", "working": "▶️ đang làm", "waiting": "⏸ chờ duyệt", "paused": "⏸ tạm dừng", "error": "❌ lỗi"}
DECISION_VI = {"allowed": ("✅", "cho phép"), "denied": ("⛔", "từ chối"), "cancelled": ("⏹", "huỷ")}
CHANNEL_LABELS = {"telegram": "Telegram", "slack": "Slack"}


def channel_label(ch: Any) -> str:
    c = str(ch or "")
    head = c.split(":", 1)[0]
    if ":" in c and head in CHANNEL_LABELS:
        return CHANNEL_LABELS[head]
    return {"web": "web", "cli": "máy (CLI)", "tui": "TUI", "runtime": "hub", "mcp": "MCP"}.get(c, c or "?")


def who_label(by: Any) -> str:
    b = str(by or "")
    return "bạn" if b in ("user", "") or b.isdigit() else ("hub" if b == "hub" else b)


def _dur_vi(secs: float) -> str:
    s = int(round(secs))
    return f"{s} giây" if s < 60 else f"{s // 60} phút {s % 60} giây" if s < 3600 else f"{s // 3600} giờ {s % 3600 // 60} phút"


def decided_text(approval_id: str, p: dict[str, Any]) -> str:
    """Dòng kết quả của approval (chữ hub, đã escape) — sửa tại chỗ tin có nút ở MỌI chat."""
    icon, word = DECISION_VI.get(str(p.get("decision")), ("•", str(p.get("decision"))))
    return f"{icon} <b>Đã {esc(word)}</b> — bởi {esc(who_label(p.get('by')))} qua {esc(channel_label(p.get('channel')))}."


class ChatError(Exception):
    """Lỗi từ hub khi gọi thay mặt chat. `data` = `error.data` của JSON-RPC (vd `candidates` của lệnh `@` không khớp) — dữ liệu của hub."""

    def __init__(self, *args: Any, data: Any = None) -> None:
        super().__init__(*args)
        self.data = data if isinstance(data, dict) else None


class ChatBot:
    """Lõi chung. Lớp con đặt `NAME` (tiền tố kênh/khoá trạng thái), `LABEL`, `CFG_KEY` và cài các hàm vận chuyển ở cuối lớp."""

    NAME = "chat"
    LABEL = "chat"
    CFG_KEY = "notify.chat"

    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self.daemon: "Daemon | None" = None
        self.WATCH = f"{self.NAME}.watch"
        self.WATCH_THREAD = f"{self.NAME}.watch_thread"  # run_id → tin để trả lời (thread của việc đã giao run)
        self.MSGMAP = f"{self.NAME}.msgmap"
        self.callbacks = CallbackStore(hub, self._callback_key, prefix=self.NAME)
        self.notifier = self._make_notifier()
        hub.bus.add_listener(self.notifier)
        from .manager_chat import ManagerChat

        self.manager = ManagerChat(self)  # M7 MGR-UI: tin thường ↔ điều phối viên
        self.media = self._make_media()  # ảnh/tệp người gửi → điều phối viên; tệp `[[file: …]]` điều phối viên đánh dấu → document
        from .questions_tg import QuestionChat

        self.questions = QuestionChat(self)  # UX v2: câu hỏi có lựa chọn của agent (nút số + trả lời bằng chữ)
        from .flows import ChatFlows

        self.flows = ChatFlows(self)  # T-C/T-D: lệnh tương tác (chọn agent/run bằng nút), tiến độ run sửa tại chỗ
        hub.bus.add_listener(self._on_event)
        self._task: asyncio.Task | None = None
        self._wake: asyncio.Event | None = None
        self._bg: set[asyncio.Task] = set()
        self._chat_tails: dict[str, asyncio.Task] = {}  # tin của một chat đang xử lý NGOÀI vòng nhận (`_chain_chat`)
        self._ready_for: str | None = None
        self._ignored_at: dict[str, float] = {}
        self.pairing: dict[str, Any] | None = None
        self._api_cache: tuple[str, Any] | None = None  # (dấu vân tay cấu hình+token, đối tượng API giữ client http sống lâu)
        self.info: dict[str, Any] = {"polling": False, "last_error": None, "last_poll_at": None, "updates": 0}

    # ------------------------------------------------------------------ cấu hình
    def cfg(self) -> dict[str, Any]:
        return dict(self.hub.config.get(self.CFG_KEY) or {})

    def is_allowed(self, chat_id: Any, user_id: Any = None) -> bool:
        """Chat + người gửi/bấm được phép (WT-4) — cùng quy tắc với cổng người của kênh (`caller`)."""
        return self.caller(chat_id, user_id).human

    def channel_of(self, chat_id: Any) -> str:
        return f"{self.NAME}:{chat_id}"

    def cmd(self, name: str) -> str:
        """Cách người gõ lệnh `name` trên kênh này (Telegram `/name`, Slack `/cfh name`)."""
        return f"/{name}"

    def _callback_key(self) -> str:
        name = self.cfg().get("callback_key_secret") or f"{self.NAME.upper()}_CALLBACK_KEY"
        v = self.notifier._secret(name)
        if not v:
            v = _secrets.token_urlsafe(32)
            self.hub.secrets.set(name, v)  # type: ignore[attr-defined]
        return v

    def approval_markup(self, approval_id: str, chat_id: Any, row: dict[str, Any] | None = None) -> dict[str, Any]:
        """Nút Cho phép / Từ chối; thêm "Luôn cho phép" CHỈ khi daemon báo đủ điều kiện (`GuardService.always_offer`)."""
        rows = [[("ap", approval_id, "Cho phép"), ("dn", approval_id, "Từ chối")]]
        extra = []
        if row is not None and self.always_offer(row):
            extra.append(("aa", approval_id, "Luôn cho phép…"))
        if row is not None and row.get("matched_rule"):
            extra.append(("ar", approval_id, "Không hỏi lại luật này…"))
        if extra:
            rows.append(extra)
        markup, _ = self.callbacks.issue_rows(rows, chat_id, ttl=self._ttl())
        return markup

    def always_offer(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """Cùng kiểm tra với `approval.approve{always}` (`always_prepare`) — không tự suy ở bot."""
        guard = getattr(self.hub, "guard", None)
        return guard.always_offer(row) if guard is not None and hasattr(guard, "always_offer") else None

    @staticmethod
    def always_rule_text(offer: dict[str, Any]) -> str:
        """Mô tả luật sẽ tạo (HTML đã escape). Host đã bị daemon giới hạn ở dạng DNS/IPv4 thuần; vân tay là hex do hub tính."""
        if offer.get("kind") == "web_domain":
            return (f"từ nay {esc(offer.get('agent_id'))} được mở trang trên <code>{esc(offer.get('domain'))}</code> mà không hỏi lại"
                    " (không gồm tên miền con)")
        if offer.get("kind") == "mcp_tool":
            return f"từ nay {esc(offer.get('agent_id'))} được gọi tool <code>{esc(offer.get('tool'))}</code> mà không hỏi lại"
        return (f"từ nay {esc(offer.get('agent_id'))} được chạy lại ĐÚNG thao tác này mà không hỏi lại"
                f" (khác một ký tự vẫn hỏi; mã <code>{esc(str(offer.get('fingerprint') or '')[:12])}</code>)")

    def _ttl(self) -> float:
        return float(self.cfg().get("callback_ttl_s") or 604800)

    # ------------------------------------------------------------------ đề xuất golden (docs/dev-notes/golden-suggestions.md)
    async def send_golden_suggestion(self, api: Any, chat: Any, s: dict[str, Any]) -> None:
        """(1) Tin NỘI DUNG: đề bài + kết quả tham chiếu (do agent viết) trong `<pre>` sau tiền tố cố định. (2) Tin HỆ THỐNG
        một chạm Duyệt / Bỏ qua (nonce một lần + HMAC, như approval) — chữ hub. Quyết ở kênh khác → gỡ nút mọi chat."""
        rubric = str(((s.get("checker") or {}).get("rubric")) or "")
        ref = rubric.split("Reference result:\n", 1)[1] if "Reference result:\n" in rubric else ""
        body = clip(s.get("prompt") or s.get("title") or "", 1200) + ("\n\n— kết quả được giữ —\n" + clip(ref, 1200) if ref else "")
        head = f"💡 <b>Đề xuất golden task cho {esc(s.get('agent_id'))}</b> (task {esc(s.get('task_id') or '-')})\n<i>{esc(AGENT_FRAME)}</i>"
        res = await self._send(api, chat, f"{head}\n<pre>{esc(body)}</pre>", html=True)
        first = (res or {}).get("message_id") if isinstance(res, dict) else None
        sid = s["id"]
        markup, _ = self.callbacks.issue([("gsa", sid, "Duyệt làm golden"), ("gsr", sid, "Bỏ qua")], chat, ttl=self._ttl())
        text = (f"❓ <b>Lấy task này làm bài kiểm tra chuẩn (golden) cho {esc(s.get('agent_id'))}?</b>\n"
                f"Task xong mà bạn không sửa/hoàn tác. Duyệt = mọi thay đổi tự học sau này phải không làm tụt điểm trên bài này "
                f"(LLM judge so với kết quả ở tin trên). Mã <code>{esc(sid)}</code>.")
        res = await self._send(api, chat, text, markup, html=True, reply_to=first)
        self.callbacks.add_message(sid, chat, (res or {}).get("message_id") if isinstance(res, dict) else None)

    async def _golden_decide(self, cid: str, action: str, sid: str) -> tuple[str, str | None]:
        """Nút một chạm → RPC HUMAN_ONLY qua `call` (cổng người + audit `<kênh>:<chat>`). Agent không có đường nào tới đây."""
        method = "golden.suggestion_approve" if action == "gsa" else "golden.suggestion_reject"
        s = await self.call(cid, method, {"id": sid})
        if action == "gsa":
            return f"Đã tạo golden task {s.get('golden_task_id')}.", None
        return "Đã bỏ đề xuất.", None

    @staticmethod
    def golden_decided_text(p: dict[str, Any]) -> str:
        word = f"duyệt → golden {p.get('golden_task_id')}" if p.get("decision") == "approve" else "bỏ qua"
        return f"{'✅' if p.get('decision') == 'approve' else '⏹'} <b>Đề xuất golden {esc(p.get('suggestion_id'))}: đã {esc(word)}</b> — bởi " \
               f"{esc(who_label(str(p.get('by') or '').split(':', 1)[0]))} qua {esc(channel_label(p.get('channel')))}."

    # ------------------------------------------------------------------ lô xoá hàng loạt đang giữ (filehub lane)
    @staticmethod
    def lane_root(p: dict[str, Any]) -> str | None:
        """`filehub.blocked` của cổng lane (lô xoá đang GIỮ) → id gốc hợp lệ để gắn nút; khác → None (chỉ tin chữ, như cũ)."""
        root = p.get("root_id")
        if p.get("reason") != "mass_delete" or not p.get("lane") or not isinstance(root, str) or not LANE_ROOT_RE.fullmatch(root):
            return None
        return root

    def lane_step1(self, cid: Any, root: str) -> tuple[str, dict[str, Any]]:
        """Tin HỆ THỐNG có nút "Cho xoá" / "Không xoá" — chỉ chữ hub (không đường dẫn: danh sách do agent tạo nằm ở tin trên)."""
        markup, _ = self.callbacks.issue([("lx", root, "Cho xoá"), ("lk", root, "Không xoá")], cid, ttl=self._ttl())
        text = ("❓ <b>Xoá các mục ở tin trên trên Không gian số?</b>\n"
                "«Cho xoá» = các mục vào thùng rác Không gian số (khôi phục được). «Không xoá» = giữ tệp, bỏ lệnh xoá của agent.\n"
                "Bấm nút nào cũng hỏi xác nhận bước 2 kèm danh sách hiện tại.")
        return text, markup

    # ------------------------------------------------------------------ mất đăng nhập Claude (`auth.blocked`, plan-reply-ux-followups F1)
    def public_origin(self) -> str | None:
        """`web.public_origin` đã chuẩn hoá (chỉ https, do người đặt — nhánh `web` ∈ SECURITY_KEYS); sai dạng/không có → None."""
        from ..web.public import parse_public_origin

        try:
            return parse_public_origin(self.hub.config.get("web.public_origin"))
        except ValueError:
            return None

    def _switchable_accounts(self) -> int:
        """Số tài khoản chọn được (như danh sách của lệnh taikhoan: bỏ token tự đặt không đang dùng). Đọc trực tiếp — chỉ đọc."""
        svc = getattr(self.hub, "accounts", None)
        if svc is None:
            return 0
        try:
            accs = (svc.list() or {}).get("accounts") or []
        except Exception:  # best-effort: không đọc được danh sách → không hiện nút đổi tài khoản (vẫn còn chữ hướng dẫn)
            log.debug("không đọc được danh sách tài khoản cho tin auth.blocked", exc_info=True)
            return 0
        return sum(1 for a in accs if isinstance(a, dict) and (a.get("kind") != "custom" or a.get("active")))

    def auth_blocked_message(self, cid: Any, *, account_required: bool = False) -> tuple[str, dict[str, Any] | None]:
        """Tin HỆ THỐNG khi mất đăng nhập Claude — CHỈ chữ hub (không lỗi/đường dẫn từ payload) nên được kèm nút: «Đăng nhập lại» (URL
        `<public_origin>/settings/accounts`, chỉ khi có public_origin) + «Đổi tài khoản» (callback → danh sách tài khoản của lệnh taikhoan,
        đổi vẫn qua nút `Dùng n` → `account.use`) khi có hơn một tài khoản. Không có public_origin → chữ giữ lệnh `cfharness account login`."""
        origin = self.public_origin()
        runs = getattr(self.hub, "runs", None)
        # chưa có tài khoản Claude đang dùng (đã bỏ đăng nhập của máy): theo event (`auth.blocked{account_required}`) hoặc tính lại
        missing = account_required or bool(runs is not None and runs.claude_account_missing())
        many = self._switchable_accounts() > (0 if missing else 1)
        if missing:
            lines = ["🔑 <b>Cần đăng nhập tài khoản Claude</b> — hub không dùng đăng nhập sẵn của máy nữa; run cloud và việc nền đang "
                     "tạm dừng tới khi thêm + chọn tài khoản. Việc đang chờ tự chạy tiếp sau đó."]
        else:
            lines = ["🔑 <b>Mất đăng nhập Claude</b> — run cloud và việc nền đã tạm dừng; việc đang chờ tự chạy tiếp khi đăng nhập lại."]
        if origin:
            lines.append("Bấm «Đăng nhập lại» để mở trang Tài khoản Claude trên web" + (", hoặc «Đổi tài khoản» để dùng tài khoản khác." if many else "."))
        else:
            lines.append("Đăng nhập lại: web → Cài đặt → Tài khoản Claude, hoặc <code>cfharness account login</code> trên máy chạy hub"
                         + ("; hoặc bấm «Đổi tài khoản» để dùng tài khoản khác." if many else "."))
        rows: list[list[dict[str, Any]]] = []
        if origin:
            rows.append([{"text": "Đăng nhập lại", "url": origin + ACCOUNTS_PATH}])
        if many:
            markup, _ = self.callbacks.issue([("acl", "accounts", "Đổi tài khoản")], cid, ttl=min(self._ttl(), 86400))
            rows += markup.get("inline_keyboard") or []
        return "\n".join(lines), ({"inline_keyboard": rows} if rows else None)

    async def send_auth_blocked(self, api: Any, chat: Any, *, account_required: bool = False) -> None:
        text, markup = self.auth_blocked_message(chat, account_required=account_required)
        await self._send(api, chat, text, markup, html=True)

    async def send_lane_delete_buttons(self, api: Any, chat: Any, root: str, *, reply_to: Any = None) -> None:
        if not LANE_ROOT_RE.fullmatch(str(root)):
            return
        text, markup = self.lane_step1(chat, root)
        await self._send(api, chat, text, markup, html=True, reply_to=reply_to)

    async def _lane_held(self, cid: str, root: str) -> tuple[list[str], int, str | None]:
        """Lô xoá đang giữ HIỆN TẠI của gốc `root` (run đang chạy + cây mồ côi) — đọc qua `filehub.lane_status` (cổng người).
        → (≤ 50 đường dẫn, tổng số mục, tên thư mục chung)."""
        st = await self.call(cid, "filehub.lane_status") or {}
        paths: list[str] = []
        total, folder = 0, None
        for w in [*((st.get("runs") or []) if isinstance(st, dict) else []), *((st.get("orphans") or []) if isinstance(st, dict) else [])]:
            if not isinstance(w, dict) or not w.get("held") or str(w.get("root_id")) != root:
                continue
            try:
                total += int(w.get("held") or 0)
            except (TypeError, ValueError):
                continue
            paths += [str(x) for x in (w.get("held_paths") or [])[:50] if isinstance(x, str)]
            folder = folder or (str(w["folder"]) if w.get("folder") else None)
        return paths, max(total, len(paths)), folder

    async def _lane_action(self, cid: str, a: str, root: str, api: Any) -> tuple[str, str | None, dict[str, Any] | None]:
        """Nút lô xoá → bước 2 (tin nội dung = danh sách hiện tại sau tiền tố cố định; tin hệ thống RIÊNG có nút xác nhận) →
        `filehub.resume` qua `call` (cổng người + allowlist + audit `<kênh>:<chat>`). Không còn gì đang giữ → báo, không ghi."""
        from ..notify.telegram import visible
        from ..redact import redact_str
        from ..termsafe import one_line

        if not LANE_ROOT_RE.fullmatch(root):
            return "Nút không hợp lệ.", "<b>Nút không hợp lệ.</b>", None
        if a == "lcx":
            text, markup = self.lane_step1(cid, root)
            return "Đã huỷ — lô xoá vẫn đang giữ, chưa xoá gì.", "<b>Đã huỷ</b> — lô xoá vẫn đang giữ, chưa xoá gì.\n" + text, markup
        paths, n, folder = await self._lane_held(cid, root)
        if n <= 0:
            return ("Không còn lô xoá nào đang giữ.",
                    "ℹ️ <b>Không còn lô xoá nào đang giữ</b> ở thư mục chung này — đã được quyết ở nơi khác hoặc run đã kết thúc. Không làm gì thêm.",
                    None)
        discard = a in ("lk", "lkc")
        who = f"bởi {esc(who_label(_UID.get()))} qua {esc(self.LABEL)}"
        if a in ("lx", "lk"):
            shown = [visible(redact_str(one_line(x, 120))) for x in paths[:LANE_SHOW]]
            rest = f"\n… và {n - len(shown)} mục nữa" if n > len(shown) else ""
            where = f" trong «{esc(one_line(folder, 80))}»" if folder else ""
            content = (f"🗑 <b>Lô xoá đang giữ{where}: {n} mục</b> (danh sách hiện tại)\n<i>{esc(LANE_FRAME)}</i>\n"
                       f"<pre>{esc(chr(10).join('• ' + x for x in shown))}</pre>{esc(rest)}")
            res = await self._send(api, cid, content, html=True)
            first = (res or {}).get("message_id") if isinstance(res, dict) else None
            if discard:
                q = f"⚠️ <b>Không xoá — giữ {n} tệp trên Không gian số, bỏ thay đổi của agent (lệnh xoá hàng loạt)?</b>"
                btn = ("lkc", root, "Xác nhận KHÔNG XOÁ")
            else:
                q = f"⚠️ <b>Xoá {n} tệp trên Không gian số (vào thùng rác, khôi phục được)?</b>"
                btn = ("lxc", root, "Xác nhận XOÁ")
            markup, _ = self.callbacks.issue([btn, ("lcx", root, "Huỷ")], cid, ttl=min(self._ttl(), 3600))
            await self._send(api, cid, q + "\nDanh sách hiện tại ở tin trên — đọc lại trước khi xác nhận.", markup, html=True, reply_to=first)
            return "Cần xác nhận bước 2 — xem tin bên dưới.", "⏳ <b>Chờ xác nhận bước 2 ở tin bên dưới</b> (kèm danh sách hiện tại).", None
        r = await self.call(cid, "filehub.resume", {"root_id": root, **({"discard": True} if discard else {})})
        if isinstance(r, dict):
            k = int(r.get("discarded" if discard else "released") or 0)
        else:
            k = int(r or 0) if isinstance(r, int) else 0
        if discard:
            return (f"Không xoá — giữ {k} tệp trên Không gian số.",
                    f"↩️ <b>Không xoá — giữ {k} tệp trên Không gian số</b>, đã bỏ lệnh xoá của agent — {who}.", None)
        return (f"Đã xoá {k} mục trên Không gian số.",
                f"🗑 <b>Đã xoá {k} mục trên Không gian số</b> (vào thùng rác, khôi phục được) — {who}.", None)

    # ------------------------------------------------------------------ trạng thái nhỏ (hub_state)
    def _state(self, key: str) -> dict[str, Any]:
        v = self.hub.store.state_get(key) or {}
        return v if isinstance(v, dict) else {}

    # ------------------------------------------------------------------ người được phép có tên (plan-chat-setup-web 3.4)
    PEER_NAME_MAX = 60

    def peers_key(self) -> str:
        return f"{self.NAME}.peers"

    def record_peer(self, chat_id: Any, user_id: Any = None, name: Any = None, username: Any = None) -> dict[str, Any]:
        """Ghi `{chat_id, user_id, name, username, at}` vào `hub_state <kênh>.peers` (theo chat_id) lúc `allow`. Tên/username là DỮ LIỆU
        người ngoài: một dòng đã làm sạch (`termsafe.one_line`), ≤ 60 ký tự; giữ tên cũ khi lần này không có."""
        from ..termsafe import one_line

        def _clean(v: Any) -> str | None:
            t = one_line(v, self.PEER_NAME_MAX) if v not in (None, "") else ""
            return t or None

        peers = self._state(self.peers_key())
        old = peers.get(str(chat_id)) if isinstance(peers.get(str(chat_id)), dict) else {}
        rec = {"chat_id": str(chat_id), "user_id": str(user_id) if user_id not in (None, "") else old.get("user_id"),
               "name": _clean(name) or old.get("name"), "username": _clean(str(username).lstrip("@") if username else None) or old.get("username"),
               "at": old.get("at") or time.time()}
        peers[str(chat_id)] = rec
        self.hub.store.state_set(self.peers_key(), peers)
        self.mark_reachable(chat_id)  # cho phép (lại) chat → bỏ dấu "không tới được" cũ (D5)
        return rec

    def forget_peer(self, chat_id: Any) -> None:
        peers = self._state(self.peers_key())
        if peers.pop(str(chat_id), None) is not None:
            self.hub.store.state_set(self.peers_key(), peers)

    def forget_peers(self) -> None:
        if self.hub.store.state_get(self.peers_key()) is not None:
            self.hub.store.state_set(self.peers_key(), {})

    def peers(self) -> list[dict[str, Any]]:
        """Mỗi chat trong allowlist một mục (chat thêm tay/trước khi có tính năng này: name/username None), mới nhất trước."""
        rec = self._state(self.peers_key())
        out = []
        for cid in self.allowed():
            r = rec.get(cid) if isinstance(rec.get(cid), dict) else {}
            out.append({"chat_id": cid, "user_id": r.get("user_id"), "name": r.get("name"), "username": r.get("username"), "at": r.get("at")})
        return sorted(out, key=lambda x: (-(x["at"] or 0), x["chat_id"]))

    # ------------------------------------------------------------------ chat không tới được (plan-reply-ux D5)
    UNREACHABLE_REASONS = ("chat_not_found", "blocked")

    def unreachable_key(self) -> str:
        return f"{self.NAME}.unreachable"

    def unreachable(self) -> dict[str, dict[str, Any]]:
        """`{chat_id: {reason, at, error}}` — chat mà nền tảng báo lỗi VĨNH VIỄN (chưa từng /start, chặn bot, bị đá khỏi nhóm): thông báo
        bỏ qua chat đó (không thử lại 5 lần mỗi sự kiện) tới khi chat nhắn lại bot / được cho phép lại / gửi tay thành công."""
        return {k: v for k, v in self._state(self.unreachable_key()).items() if isinstance(v, dict) and k in self.allowed()}

    def mark_unreachable(self, chat_id: Any, reason: str, error: str = "") -> bool:
        """Đánh dấu chat không tới được. True nếu MỚI đánh dấu (lần đầu → log/event một lần)."""
        from ..termsafe import one_line

        st = self._state(self.unreachable_key())
        new = str(chat_id) not in st
        st[str(chat_id)] = {"reason": reason if reason in self.UNREACHABLE_REASONS else "chat_not_found", "at": now_iso(),
                            "error": one_line(error, 160), "count": int((st.get(str(chat_id)) or {}).get("count") or 0) + 1}
        self.hub.store.state_set(self.unreachable_key(), st)
        if new:
            log.warning("%s: chat %s không tới được (%s) — ngừng gửi thông báo tới chat này", self.NAME, chat_id, reason)
        return new

    def security_undeliverable(self) -> bool:
        """Kênh đang bật mà MỌI chat nhận cảnh báo an ninh (`security_chats`) đều không tới được → cảnh báo an ninh không đến ai.
        Banner trên web (estop.get `alerts_undeliverable` → base.html). Chỉ đọc hub_state — rẻ, gọi mỗi lần làm mới số trên menu."""
        try:
            if not self.token():
                return False
            chats = self.security_chats()
            dead = self.unreachable()
        except Exception:  # best-effort: banner phụ, lỗi đọc trạng thái kênh không được làm hỏng estop.get
            log.debug("%s: không đọc được trạng thái chat cảnh báo an ninh", self.NAME, exc_info=True)
            return False
        return bool(chats) and all(c in dead for c in chats)

    def mark_reachable(self, chat_id: Any) -> None:
        st = self._state(self.unreachable_key())
        if st.pop(str(chat_id), None) is not None:
            self.hub.store.state_set(self.unreachable_key(), st)
            log.info("%s: chat %s tới được lại", self.NAME, chat_id)

    def _watch(self, run_id: str, chat_id: Any, thread: Any = _FROM_CTX) -> None:
        """Theo dõi run để báo kết quả vào `chat_id`. `thread`: tin để trả lời (Slack kênh chung: kết quả vào đúng thread) — không
        truyền → thread của việc đang xử lý (`_THREAD`) nếu cùng chat."""
        w = self._state(self.WATCH)
        w[run_id] = str(chat_id)
        self.hub.store.state_set(self.WATCH, w)
        if thread is _FROM_CTX:
            ctx = _THREAD.get()
            thread = ctx[1] if ctx and ctx[0] == str(chat_id) else None
        if thread is not None:
            th = self._state(self.WATCH_THREAD)
            th[run_id] = str(thread)
            for k in list(th)[: max(0, len(th) - 500)]:
                th.pop(k, None)
            self.hub.store.state_set(self.WATCH_THREAD, th)

    def watch_thread(self, run_id: str) -> str | None:
        return self._state(self.WATCH_THREAD).get(run_id)

    def _map_message(self, chat_id: Any, message_id: Any, run_id: str) -> None:
        m = self._state(self.MSGMAP)
        m[f"{chat_id}:{message_id}"] = run_id
        if len(m) > 500:
            for k in list(m)[: len(m) - 500]:
                m.pop(k, None)
        self.hub.store.state_set(self.MSGMAP, m)

    # ------------------------------------------------------------------ vòng đời
    def _on_event(self, ev: HubEvent) -> None:
        t = ev.type
        if t.startswith("manager.") or t == "run.resumed" or (t in TERMINAL_RUN_EVENTS and ev.source == "hub"):
            self.manager.on_event(ev)
        if t.startswith("question."):
            self.questions.on_event(ev)
        elif t == "tool.start":
            self.flows.on_event(ev)
        if t == "hub.started":
            self.start()
        elif t == "hub.stopping":
            self.stop()
        elif t == "run.queued":
            parent = (ev.payload or {}).get("parent_run_id")
            if parent and ev.run_id:
                w = self._state(self.WATCH)
                if parent in w:  # resume/continue sau duyệt hoặc gián đoạn → theo dõi tiếp run con
                    self._watch(ev.run_id, w[parent], self.watch_thread(parent))
        elif t in TERMINAL_RUN_EVENTS and ev.source == "hub" and ev.run_id and ev.run_id in self._state(self.WATCH):
            self._spawn(self._report_run(ev.run_id, t))
        elif t == "approval.resolved":
            rid = (ev.payload or {}).get("request_id")
            if rid:
                self.callbacks.invalidate_ref(rid)
                msgs = self.callbacks.pop_messages(rid)
                if msgs:
                    self._spawn(self._clear_buttons(msgs, decided_text(rid, ev.payload or {})))
        elif t == "golden.suggestion_decided":
            sid = (ev.payload or {}).get("suggestion_id")
            if sid:
                self.callbacks.invalidate_ref(sid)
                msgs = self.callbacks.pop_messages(sid)
                if msgs:
                    self._spawn(self._clear_buttons(msgs, self.golden_decided_text(ev.payload or {})))

    def _spawn(self, coro: Any) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            return
        track(task, self._bg)  # L1: lỗi task → log

    def _chat_busy(self, cid: str) -> bool:
        """Chat còn tin đang xử lý ngoài vòng nhận (`_chain_chat`) → tin sau của chat đó (gửi điều phối viên) phải xếp hàng sau nó."""
        t = self._chat_tails.get(str(cid))
        return t is not None and not t.done()

    def _chain_chat(self, cid: str, coro: Any) -> None:
        """Xử lý một tin của chat `cid` trong task riêng, SAU tin trước của cùng chat (giữ thứ tự tin của người), để vòng nhận
        (Telegram getUpdates / worker Slack) không chờ: tin có tệp chờ tải + trích PDF tới `attachments.pdf.timeout_s` — trong lúc đó
        chat khác, nút duyệt/E-stop, lệnh `/` vẫn được xử lý ngay. Task chép contextvars lúc tạo (uid, thread Slack…)."""
        key = str(cid)
        prev = self._chat_tails.get(key)

        async def run() -> None:
            try:
                if prev is not None and not prev.done():
                    await asyncio.wait({prev})  # chờ tin trước xong (lỗi/huỷ của nó không lan sang tin này)
            except asyncio.CancelledError:
                coro.close()
                raise
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("lỗi xử lý tin chat %s", self.NAME)

        try:
            task = asyncio.get_running_loop().create_task(run())
        except RuntimeError:
            coro.close()
            return
        track(task, self._bg)
        self._chat_tails[key] = task

        def _done(t: asyncio.Task, key: str = key) -> None:
            if self._chat_tails.get(key) is t:
                del self._chat_tails[key]

        task.add_done_callback(_done)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._wake = asyncio.Event()
        self._task = loop.create_task(self._loop(), name="chat-loop")

    def stop(self) -> None:
        for t in [self._task, self.notifier._task, *self._bg]:
            if t is not None and not t.done():
                t.cancel()
        self._task = None
        self.info["polling"] = False
        cur, self._api_cache = self._api_cache, None
        if cur is not None:
            self._close_api(cur[1])

    def _cached_api(self, parts: tuple[Any, ...], make: Any) -> Any:
        """Giữ một đối tượng API (một `AsyncClient` sống lâu, `notify.telegram.PooledHttp`) cho tới khi cấu hình/token đổi —
        theo mẫu `filehub/lane/service.py`. Khoá là sha256 của các phần (không giữ token dạng rõ ngoài chính đối tượng API);
        đổi → tạo mới và đóng client cũ ở nền."""
        fp = hashlib.sha256("\x00".join(str(x) for x in parts).encode("utf-8")).hexdigest()
        cur = self._api_cache
        if cur is not None and cur[0] == fp:
            return cur[1]
        api = make()
        self._api_cache = (fp, api)
        if cur is not None:
            self._close_api(cur[1])
        return api

    def _close_api(self, api: Any) -> None:
        if getattr(api, "_client", None) is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # không có loop: client gắn loop cũ đã dừng — kết nối đóng theo loop
            return
        track(loop.create_task(api.aclose(), name=f"{self.NAME}-api-close"))

    def kick(self) -> None:
        """Cấu hình đổi (setup/disable/allow) → khởi động lại vòng nhận ngay (huỷ kết nối/long poll đang treo)."""
        self._ready_for = None
        if self._task is not None and not self._task.done():
            self._task.cancel()
            self._task = None
            self.start()
        elif self._wake is not None:
            self._wake.set()

    async def _sleep_or_wake(self, seconds: float) -> None:
        if self._wake is None:
            self._wake = asyncio.Event()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=max(0.05, seconds))
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

    # ------------------------------------------------------------------ gửi
    async def _clear_buttons(self, msgs: list[list[Any]], note: str) -> None:
        """T-B: tin hệ thống có nút của approval → SỬA TẠI CHỖ thành dòng kết quả (chữ hub, HTML đã escape) và gỡ nút."""
        api = self.api()
        if api is None:
            return
        for chat, mid in msgs:
            await self._edit(api, chat, mid, note, None)

    async def send_test(self, text: str) -> dict[str, Any]:
        api = self.api()
        if api is None:
            return {"sent": False, "chats": 0, "reason": f"{self.LABEL} chưa cấu hình (cfharness notify {self.NAME} setup) hoặc đang tắt"}
        chats = sorted(self.notify_chats())
        if not chats:
            return {"sent": False, "chats": 0, "reason": self.empty_allowlist_hint()}
        n, errs = 0, []
        tok = _ROOT_POST.set(True)  # tin thử do NGƯỜI bấm/gõ → được đăng ở gốc kênh chung (Slack), như trước khi chặn rò ra gốc kênh
        try:
            for c in chats:
                try:
                    await self._send(api, c, text)
                    n += 1
                except Exception as e:  # best-effort: lỗi trả về trong reason; không exc_info vì traceback có thể mang URL chứa token
                    errs.append(f"{c}: {clip(e, 200)}")
        finally:
            _ROOT_POST.reset(tok)
        return {"sent": n > 0 and not errs, "chats": n, "reason": "; ".join(errs) or None}

    # ------------------------------------------------------------------ gọi hub thay mặt chat (cổng HUMAN_ONLY)
    async def call(self, chat_id: Any, method: str, params: dict[str, Any] | None = None) -> Any:
        if self.daemon is None:
            raise ChatError("bot chưa gắn daemon")
        uid = _UID.get()
        caller = self.caller(chat_id, uid)
        if not caller.human:
            raise ChatError("chat/người dùng này không có quyền")
        p = dict(params or {})
        MUTATING = self.daemon._mutating or _auth.all_mutating()  # mọi luồng (gồm manager.* của M7) — audit đúng kênh

        if method in MUTATING:
            p["_audit"] = {"channel": self.channel_of(chat_id), "actor": "user"}
        resp = await self.daemon.call_as(caller, method, p)
        if "error" in resp:
            raise ChatError(str(resp["error"].get("message")), data=resp["error"].get("data"))
        if method in MUTATING or method.startswith("approval.") and method != "approval.get" and method != "approval.list":
            audit = getattr(self.hub, "audit", None)
            if audit is not None:  # WT-4: ai (from.id) bấm/gõ trong chat nào
                audit.record(f"{self.NAME}.command", None, None, {"method": method, "chat_id": str(chat_id), "from_id": uid,
                                                                  "id": p.get("id") or p.get("agent")},
                             actor="user", channel=self.channel_of(chat_id), summary=method)
        return resp.get("result")

    def _audit_ignored(self, chat_id: str, chat_type: Any, kind: str, from_id: Any = None) -> None:
        now = time.monotonic()
        key = f"{chat_id}/{from_id}"
        if now - self._ignored_at.get(key, -1e9) < 60:
            return
        self._ignored_at[key] = now
        if len(self._ignored_at) > 1000:
            self._ignored_at.clear()
        log.info("%s: bỏ qua %s từ chat ngoài allowlist %s", self.LABEL, kind, chat_id)
        audit = getattr(self.hub, "audit", None)
        if audit is not None:
            audit.record(f"{self.NAME}.ignored", None, None, {"chat_id": chat_id, "chat_type": chat_type, "kind": kind, "from_id": from_id},
                         actor="unknown", channel=self.channel_of(chat_id), summary="tin từ chat ngoài allowlist — bỏ qua")

    # ------------------------------------------------------------------ ghép nối CÁ NHÂN (Studio qua cổng — studio/chat_links.py, S6)
    PORTAL_PAIR_OK = ("Đã ghép nối chat này với tài khoản Studio của bạn. Lệnh và nút từ đây mang đúng vai trò của bạn trong Studio.")

    def portal_pair(self, cid: str, uid: str | None, code: str | None, *, private: bool) -> bool:
        """Mã cá nhân (`U` + 10 hex, tạo ở web bằng `studio.chat_pair_me`) gửi trong chat RIÊNG → gắn người gửi với tài khoản Studio +
        đưa chat vào allowlist. Chỉ khi `web.login_mode=portal`. Sai/hết hạn → False (tin bị bỏ qua như người lạ)."""
        from ..studio import chat_links
        from ..studio import permissions as SP

        if not code or not uid or not private or not chat_links.looks_personal(code) or not SP.active(self.hub):
            return False
        pr = chat_links.pairing(self.hub, self.NAME)
        rec = pr.take(code, by=uid)
        if rec is None:
            return False
        pr.link(str(uid), str(rec["account"]), str(cid))
        key = f"notify.{self.NAME}"
        cur = [str(x) for x in (self.cfg().get("allowed_chat_ids") or [])]
        if str(cid) not in cur:
            self.hub.config.set(f"{key}.allowed_chat_ids", cur + [str(cid)])
        if self.NAME == "slack":
            users = [str(x) for x in (self.cfg().get("allowed_user_ids") or [])]
            if str(uid) not in users:
                self.hub.config.set(f"{key}.allowed_user_ids", users + [str(uid)])
        audit = getattr(self.hub, "audit", None)
        if audit is not None:
            audit.record("studio.chat_paired", None, None, {"platform": self.NAME, "chat_id": str(cid)}, actor="user",
                         channel=self.channel_of(cid), principal=SP.principal_for(self.hub, str(rec["account"])),
                         summary=f"ghép nối {self.NAME} cá nhân")
        return True

    # ------------------------------------------------------------------ ghép nối (setup)
    def start_pairing(self) -> dict[str, Any]:
        code = _secrets.token_hex(4).upper()
        self.pairing = {"code": code, "exp": time.time() + float(self.cfg().get("pair_ttl_s") or 600), "pending": {}}
        return {"code": code, "ttl_s": float(self.cfg().get("pair_ttl_s") or 600)}

    def pending(self, code: str | None) -> list[dict[str, Any]]:
        pr = self.pairing
        if not pr or (code and not _secrets.compare_digest(str(code).upper(), pr["code"])):
            return []
        return list(pr["pending"].values())

    # ------------------------------------------------------------------ lệnh
    def command_handlers(self) -> dict[str, Any]:
        """Tên lệnh (không có `/`) → handler(cid, rest, api) → chữ trả lời | None. Alias tiếng Anh cũ vẫn chạy."""
        return {
            "start": self._c_help, "help": self._c_help, "status": self._c_status, "trangthai": self._c_status,
            "agents": self.flows.c_agents, "agent": self.flows.c_agents, "runs": self.flows.c_runs, "luotchay": self.flows.c_runs,
            "approvals": self._c_approvals, "run": self.flows.c_run, "giaoviec": self.flows.c_run, "stop": self.flows.c_stop,
            "estop": self._c_estop, "digest": self._c_digest, "moi": self._c_new, "new": self._c_new,
            "hoi": self._c_questions, "questions": self._c_questions, "canban": self._c_inbox,
            "lich": self._c_schedules, "schedules": self._c_schedules,
            "hethong": self._c_systems, "systems": self._c_systems,
            "taikhoan": self._c_accounts, "account": self._c_accounts, "accounts": self._c_accounts,
        }

    async def run_command(self, cid: str, name: str, rest: str, api: Any) -> None:
        fn = self.command_handlers().get(name)
        if fn is None:
            await self._send(api, cid, f"Không có lệnh {self.cmd(name)}. Gõ {self.cmd('help')}.")
            return
        try:
            out = await fn(cid, rest, api)
        except ChatError as e:
            out = f"Lỗi: {clip(e, 500)}"
        if out:
            await self._send(api, cid, out)

    async def _c_schedules(self, cid: str, rest: str, api: Any) -> str | None:
        """Lịch chạy tự động (đọc qua `self.call` → cổng người + allowlist). Tin danh sách là văn bản thuần (tên/lịch có thể do điều phối
        viên viết → bỏ ký tự điều khiển/vô hình). Nút Tạm dừng / Bật lại nằm ở tin RIÊNG (WT-8: chữ agent không bao giờ cùng tin với nút),
        nhãn nút chỉ mang id lịch do hub sinh. Tạm dừng = một chạm (an toàn, đảo ngược được); bật lại = 2 bước (mỗi lượt tốn tiền)."""
        from ..notify.telegram import visible

        rows = await self.call(cid, "schedule.list", {"limit": 30})
        if not rows:
            return "⏰ Chưa có lịch nào. Nhắn điều phối viên (vd \"8h sáng mỗi ngày tóm tắt góp ý mới gửi t\") hoặc dùng `cfharness schedule add`."
        icon = {"active": "●", "paused": "⏸", "done": "✓"}
        lines = [f"⏰ Lịch chạy tự động ({len(rows)}):"]
        for r in rows:
            nxt = str(r.get("next_run_at") or "")
            try:
                nxt = datetime.fromisoformat(nxt.replace("Z", "+00:00")).astimezone().strftime("%d/%m %H:%M") if nxt else "—"
            except ValueError:
                pass
            who = "điều phối viên" if str(r.get("created_by") or "").startswith("manager:") else "bạn"
            lines.append(f"{icon.get(r.get('status'), '?')} {r['id']} · {visible(str(r.get('name') or ''))[:50]}\n"
                         f"   {visible(str(r.get('describe') or r.get('expr') or ''))[:60]} · lượt tới {nxt} · tạo bởi {who}"
                         + (f" · lỗi {r['fail_count']}" if r.get("fail_count") else ""))
        lines.append("Tắt/bật: nút bên dưới, nhắn điều phối viên, trang web Lịch chạy, hoặc `cfharness schedule pause|resume <id>`.")
        await self._send(api, cid, fit("\n".join(lines)))
        btns = [("sp", r["id"], f"⏸ Tạm dừng {r['id']}") if r.get("status") == "active" else ("sr", r["id"], f"▶️ Bật lại {r['id']}")
                for r in rows if r.get("status") in ("active", "paused") and SCHED_ID_RE.fullmatch(str(r.get("id") or ""))][:SCHED_BUTTONS_MAX]
        if btns:
            markup, _ = self.callbacks.issue_rows([[b] for b in btns], cid, ttl=min(self._ttl(), 86400))
            await self._send(api, cid, "⏰ Tạm dừng / bật lại lịch:", markup)
        return None

    async def _schedule_action(self, cid: str, action: str, sid: str) -> tuple[str, str | None, dict[str, Any] | None]:
        """Nút lịch → RPC HUMAN_ONLY qua `call` (cổng người + allowlist from.id + audit `<kênh>:<chat>`). Bật lại: bước 2 sửa tại chỗ."""
        if action == "sp":
            r = await self.call(cid, "schedule.pause", {"id": sid, "reason": f"người tạm dừng qua {self.LABEL}"})
            return f"Đã tạm dừng {sid}.", f"⏸ <b>Đã tạm dừng lịch</b> <code>{esc(sid)}</code> — bởi {esc(who_label(_UID.get()))} qua {esc(self.LABEL)}. " \
                                          f"Bật lại: {esc(self.cmd('lich'))}.", None
        if action == "sr":
            markup, _ = self.callbacks.issue([("src", sid, "Xác nhận BẬT LẠI"), ("scx", sid, "Huỷ")], cid, ttl=min(self._ttl(), 3600))
            return "Cần xác nhận bước 2 — xem tin này.", (f"⚠️ <b>Bật lại lịch</b> <code>{esc(sid)}</code>? Mỗi lượt là một run thật (tốn tiền), "
                                                         "chạy theo lịch cho tới khi tạm dừng lại."), markup
        if action == "src":
            r = await self.call(cid, "schedule.resume", {"id": sid})
            nxt = str((r or {}).get("next_run_local") or "—")
            return f"Đã bật lại {sid}.", f"▶️ <b>Đã bật lại lịch</b> <code>{esc(sid)}</code> — lượt tới {esc(nxt)}.", None
        return "Đã huỷ — lịch vẫn tạm dừng.", f"⏸ <b>Đã huỷ</b> — lịch <code>{esc(sid)}</code> vẫn tạm dừng.", None

    async def _c_systems(self, cid: str, rest: str, api: Any) -> str | None:
        """Hệ thống ngoài hub (app + job launchd, systems/) — đọc qua `self.call` (cổng người + allowlist). Tin danh sách là văn bản thuần
        (tên app lấy từ README, label/lịch từ plist → bỏ ký tự điều khiển/vô hình). Nút ở tin RIÊNG, nhãn chỉ mang label job. Mọi thao tác
        job = 2 bước (đụng app đang chạy thật). Đăng ký / gỡ / khoá: chỉ CLI + web (không có nút ở chat)."""
        from ..notify.telegram import visible

        rows = await self.call(cid, "system.list")
        if not rows:
            return ("🖥 Chưa đăng ký hệ thống ngoài nào. Quét và đăng ký ở trang web Hệ thống ngoài hoặc `cfharness system scan --apply`.")
        lines = [f"🖥 Hệ thống ngoài hub ({len(rows)}):"]
        jobs: list[dict[str, Any]] = []
        for s in rows:
            lines.append(f"• {visible(str(s.get('id') or ''))[:60]} · {visible(str(s.get('title') or ''))[:60]}")
            for j in s.get("jobs") or []:
                jobs.append(j)
                extra = f" · pid {j['pid']}" if j.get("pid") else (f" · mã thoát {j['last_exit']}" if j.get("last_exit") not in (None, 0) else "")
                lines.append(f"   {SYS_ICON.get(j.get('status'), '?')} {visible(str(j.get('label') or ''))[:80]} — {j.get('status_vi') or j.get('status')}"
                             f"{extra}" + (f" · {visible(str(j['schedule']))[:40]}" if j.get("schedule") else "") + (" · 🔒 khoá" if j.get("locked") else ""))
            if not s.get("jobs"):
                lines.append("   (không có job)")
        lines.append("Tạm dừng / bật lại / khởi động lại: nút bên dưới (2 bước), trang web Hệ thống ngoài, hoặc `cfharness system pause|resume|restart <label>`.")
        await self._send(api, cid, fit("\n".join(lines)))
        btns: list[list[tuple[str, str, str]]] = []
        for j in jobs:
            label = str(j.get("label") or "")
            if not label or len(label) > 200 or visible(label) != label:
                continue
            short = label if len(label) <= 40 else label[:39] + "…"
            if j.get("status") == "paused":
                btns.append([("yr", label, f"▶️ Bật lại {short}")])
            else:
                btns.append([("yp", label, f"⏸ Dừng {short}"), ("yk", label, f"🔄 Khởi động lại {short}")])
        if btns:
            markup, _ = self.callbacks.issue_rows(btns[:SYS_BUTTONS_MAX], cid, ttl=min(self._ttl(), 86400))
            await self._send(api, cid, "🖥 Thao tác job hệ thống ngoài:", markup)
        return None

    async def _system_action(self, cid: str, a: str, label: str) -> tuple[str, str | None, dict[str, Any] | None]:
        """Nút /hethong → bước 2 (sửa tại chỗ) → `system.job` qua `call` (cổng người + allowlist from.id + audit `<kênh>:<chat>`)."""
        lb = f"<code>{esc(label)}</code>"
        if a in SYS_ACTIONS:
            act = SYS_ACTIONS[a]
            markup, _ = self.callbacks.issue([(a + "c", label, f"Xác nhận {SYS_VERB[act].upper()}"), ("ycx", label, "Huỷ")], cid,
                                             ttl=min(self._ttl(), 3600))
            why = {"pause": "Job bị gỡ khỏi launchd và tắt tự nạp — không chạy theo lịch, không tự bật lại khi khởi động máy, tới khi bật lại.",
                   "resume": "Job được nạp lại và chạy theo cấu hình của nó (lịch / luôn chạy).",
                   "restart": "Tiến trình đang chạy (nếu có) bị dừng và chạy lại ngay."}[act]
            return "Cần xác nhận bước 2 — xem tin này.", f"⚠️ <b>{esc(SYS_VERB[act].capitalize())} job</b> {lb}?\n{esc(why)}", markup
        if a in ("ypc", "yrc", "ykc"):
            act = SYS_ACTIONS[a[:2]]
            r = await self.call(cid, "system.job", {"label": label, "action": act, "reason": f"người {SYS_VERB[act]} qua {self.LABEL}"}) or {}
            icon = {"pause": "⏸", "resume": "▶️", "restart": "🔄"}[act]
            return (f"Đã {SYS_VERB[act]} {label}.",
                    f"{icon} <b>Đã {esc(SYS_VERB[act])} job</b> {lb} — bởi {esc(who_label(_UID.get()))} qua {esc(self.LABEL)}. "
                    f"Trạng thái: {esc(r.get('status_vi') or r.get('status') or '?')}. Xem lại: {esc(self.cmd('hethong'))}.", None)
        return "Đã huỷ — job giữ nguyên.", f"<b>Đã huỷ</b> — job {lb} giữ nguyên.", None

    async def _c_help(self, cid: str, rest: str, api: Any) -> str | None:
        return self.help_text()

    async def _c_questions(self, cid: str, rest: str, api: Any) -> str | None:
        return await self.questions.command(cid, api)

    async def _c_inbox(self, cid: str, rest: str, api: Any) -> str | None:
        """"Cần bạn": yêu cầu duyệt + câu hỏi đang chờ người (mỗi mục gửi lại cặp tin có nút)."""
        aps = await self.call(cid, "approval.list", {"status": "pending", "limit": 10})
        qs = await self.call(cid, "question.list", {"status": "open", "limit": 10})
        if not aps and not qs:
            return "✅ Không có gì đang chờ bạn."
        await self._send(api, cid, f"📋 Đang chờ bạn: {len(aps or [])} yêu cầu duyệt · {len(qs or [])} câu hỏi.")
        for r in aps or []:
            await self.send_approval(api, cid, r, kind="approvals.list")
        for q in reversed(qs or []):
            await self.questions.send(api, cid, q)
        return None

    async def _c_status(self, cid: str, rest: str, api: Any) -> str:
        s = await self.call(cid, "hub.status")
        pend = await self.call(cid, "approval.list", {"status": "pending"})
        est = s.get("estop") or {}
        return "\n".join([
            f"cfharness {s.get('version')} — ESTOP: {'BẬT' + (' (' + str(est.get('reason')) + ')' if est.get('reason') else '') if est.get('on') else 'tắt'}",
            f"Run đang chạy: {s.get('running')}{' (' + str(s['parked']) + ' chờ lệnh nền)' if s.get('parked') else ''} · đang chờ: {s.get('queued')} (tối đa {s.get('max_concurrent_runs') or 'không giới hạn'})",
            f"Agent: {s.get('agents')} · chi phí hôm nay: ${float(s.get('cost_today_usd') or 0):.4f}",
            f"Yêu cầu chờ duyệt: {len(pend or [])}" + (f" — gõ {self.cmd('approvals')}" if pend else ""),
        ])

    async def _c_approvals(self, cid: str, rest: str, api: Any) -> str | None:
        rows = await self.call(cid, "approval.list", {"status": "pending", "limit": 10})
        if not rows:
            return "Không có yêu cầu nào đang chờ duyệt."
        for r in rows:
            await self.send_approval(api, cid, r, kind="approvals.list")
        return None

    async def _c_estop(self, cid: str, rest: str, api: Any) -> str | None:
        arg, _, reason = rest.partition(" ")
        arg = arg.lower()
        if arg == "on":
            await self.call(cid, "estop.set", {"on": True, "reason": reason.strip() or f"{self.LABEL} {cid}"})
            return f"ESTOP: BẬT — không khởi chạy run mới (run đang chạy vẫn tiếp; dừng từng run bằng {self.cmd('stop')})."
        if arg == "off":
            markup, _ = self.callbacks.issue([("eo", "estop", "Xác nhận TẮT ESTOP"), ("cx0", "estop", "Huỷ")], cid, ttl=600)
            await self._send(api, cid, "Tắt ESTOP cho phép hub chạy run trở lại. Xác nhận?", markup)
            return None
        st = await self.call(cid, "estop.get")
        e = self.cmd("estop")
        return f"ESTOP: {'BẬT' if (st or {}).get('on') else 'tắt'}. Cú pháp: {e} on [lý do] | {e} off"

    async def _c_accounts(self, cid: str, rest: str, api: Any) -> str | None:
        """Tài khoản Claude (plan-claude-accounts.md): danh sách (chữ hub, KHÔNG token) + nút `Dùng n` đổi tài khoản — đổi do NGƯỜI bấm
        (`account.use` ∈ HUMAN_ONLY, audit kênh chat). Thêm/xoá/đăng nhập: CLI hoặc web (cần dán token/code — không qua chat)."""
        res = await self.call(cid, "account.list") or {}
        accs = [a for a in (res.get("accounts") or []) if a.get("kind") != "custom" or a.get("active")]
        lines = ["🔑 <b>Tài khoản Claude</b>"]
        btns: list[tuple[str, str, str]] = []
        for i, a in enumerate(accs[:20], 1):
            st = ACCOUNT_STATUS_VI.get(str(a.get("status")), str(a.get("status") or ""))
            rl = a.get("rate_limit") or {}
            if rl.get("until"):
                try:
                    st += " tới " + datetime.fromisoformat(str(rl["until"]).replace("Z", "+00:00")).astimezone().strftime("%d/%m %H:%M")
                except ValueError:
                    pass
            name = str(a.get("label") or a.get("id"))
            lines.append(f"{i}. {'▶️ ' if a.get('active') else ''}<b>{esc(name)}</b> — {esc(st)}"
                         + (f" · hôm nay ${float(a.get('cost_today_usd') or 0):.4f}" if a.get("cost_today_usd") else "")
                         + (" · <i>đang dùng</i>" if a.get("active") else ""))
            if not a.get("active") and a.get("kind") != "custom":
                btns.append(("acu", str(a["id"]), f"Dùng {i}"))
        if res.get("active") is None:
            lines.append("Chưa có tài khoản đang dùng — run cloud đang tạm dừng (hub không dùng đăng nhập sẵn của máy).")
        if btns:
            lines.append("Dùng n = chuyển sang tài khoản số n; việc đang chờ hạn mức chạy tiếp ngay (lượt đang chạy giữ tài khoản cũ).")
        lines.append("Thêm/xoá tài khoản: web (Cài đặt → Tài khoản Claude) hoặc `cfharness account`.")
        markup = None
        if btns:
            markup, _ = self.callbacks.issue_rows([btns[i : i + 5] for i in range(0, len(btns), 5)], cid, ttl=min(self._ttl(), 3600))
        await self._send(api, cid, "\n".join(lines), markup, html=True)
        return None

    async def _c_new(self, cid: str, rest: str, api: Any) -> str | None:
        msg = await self.manager.new_conversation(cid, api)
        if not rest:
            return msg
        await self._send(api, cid, msg)  # `/moi <nội dung>` = mở cuộc mới rồi gửi luôn nội dung
        await self.manager.handle_text(cid, rest, api)
        return None

    async def _c_digest(self, cid: str, rest: str, api: Any) -> str:
        ops = getattr(self.hub, "learning_ops", None)
        if ops is None:
            d = await self.call(cid, "digest.show", {})
            return fit(to_plain(str((d or {}).get("text") or "Chưa có digest.")))
        end = datetime.now(timezone.utc)
        data = ops.digest.collect(iso(end - timedelta(hours=24)), iso(end))  # chỉ đọc — không dời mốc digest 08:00
        return fit("Digest 24 giờ qua\n" + to_plain(ops.digest.render(data)), hint="xem đầy đủ: cfharness digest, TUI hoặc web")

    async def _continue(self, cid: str, run_id: str, text: str, api: Any) -> None:
        try:
            r = await self.call(cid, "run.continue", {"id": run_id, "prompt": text})
        except ChatError as e:
            await self._send(api, cid, f"Không tiếp tục được run {run_id}: {clip(e, 400)}")
            return
        self._watch(r["id"], cid)
        await self._send(api, cid, f"▶️ Đã gửi tiếp cho {r.get('agent_id')}. Bot sẽ báo kết quả khi xong.")

    # ------------------------------------------------------------------ kết quả run
    def format_result(self, run: dict[str, Any]) -> str:
        """Tin kết quả (HTML). Phần do agent viết đứng SAU dòng hệ thống + tiền tố cố định (agent không đứng trước chữ hub) và chỉ
        qua `agent_body` (escape; markdown → thẻ whitelist, không link/lệnh bấm được — WT-8). Không bao giờ kèm nút.
        `agent_render: pre` → khung cũ (nội dung agent TRỌN trong `<pre>`)."""
        from ..redact import redact_str
        from ..notify.telegram import visible

        outcome = run.get("outcome") or run.get("status")
        dur = float(run.get("duration_ms") or 0) / 1000
        icon = "✅" if outcome == "completed" else "⏹" if outcome == "cancelled" else "❌"
        word = "xong" if outcome == "completed" else OUTCOME_VI.get(str(outcome), str(outcome))
        meta = [_dur_vi(dur)] if dur else []
        if run.get("cost_usd"):
            meta.append(f"${float(run['cost_usd']):.3f}")
        head = f"{icon} <b>{esc(run.get('agent_id'))} — {esc(word)}</b>" + (f" · {esc(' · '.join(meta))}" if meta else "")
        from .. import privacy as _privacy

        if not _privacy.egress_ok(_privacy.run_label(self.hub.store, run), _privacy.SINK_NOTIFY, config=self.hub.config):
            # plan-local-models PR5: kết quả run local_only không lên Telegram/Slack (trừ data_policy.notify=content) — metadata + web
            return "\n".join([head, esc(_privacy.PRIVATE_TEXT)])
        body = visible(redact_str(str(run.get("summary") or run.get("error") or "(không có nội dung kết quả)")))
        n = min(int(self.cfg().get("result_max_chars") or 1500), CHUNK)
        if self.agent_render() == "pre":
            cut = len(body) > n
            if cut:
                body = body[:n]
            lines = [head, f"<i>{esc(AGENT_FRAME)}</i>", f"<pre>{esc(body)}</pre>"]
            if cut:
                lines.append("…(đã cắt — xem đầy đủ trên web)")
            lines.append("↩ " + self.reply_hint("giao thêm cho agent này"))
            return "\n".join(lines)
        from .mdconv import split_md

        parts = split_md(body, n, self.agent_measure)
        tail = (["…(đã cắt — xem đầy đủ trên web)"] if len(parts) > 1 else []) + ["↩ " + self.reply_hint("giao thêm cho agent này")]
        return self.agent_frame(head, parts[0], tail)

    def reply_hint(self, what: str) -> str:
        """Chỉ dẫn "trả lời tin này để …" theo cách của nền tảng (Telegram: reply; Slack: trả lời trong thread)."""
        return f"Trả lời (reply) tin này để {what}."

    # ------------------------------------------------------------------ mời người nhập chữ (giao việc, trả lời câu hỏi bằng chữ)
    async def ask_input(self, api: Any, cid: str, kind: str, ref: str, text: str, placeholder: str, *,
                        reply_to: Any = None) -> dict[str, Any]:
        """Mời người nhập chữ cho `kind` ("run": ref = agent; "question": ref = id câu hỏi). Mặc định (Telegram) = tin `force_reply`
        → `{"message_id": …}`, NGƯỜI GỌI map tin đó (reply vào tin = câu trả lời). Lớp con có ô nhập riêng (Slack: modal) trả
        `{"message_id": None, "modal": True}` và tự lo phần nhận (vẫn qua `self.call` → cổng người)."""
        return await self._send(api, cid, text, {"force_reply": True, "input_field_placeholder": placeholder, "selective": True}, reply_to=reply_to)

    def input_where(self) -> str:
        """Nơi người sẽ nhập sau `ask_input` (chữ hướng dẫn của hub) — Telegram: tin force_reply bên dưới."""
        return "ở tin bên dưới"

    # Lời dẫn theo nền tảng (P3): mặc định = chữ Telegram (giữ nguyên từng byte); Slack ghi đè (chat/slack/bot.py).
    def reply_here(self) -> str:
        """"trả lời tin này" (chữ thường, giữa câu) — Telegram: reply; Slack: trả lời trong thread."""
        return "trả lời (reply) tin này"

    def agent_render(self) -> str:
        """Cách hiện chữ agent ở kênh này: `markdown` (mặc định, P0-10 — markdown → HTML whitelist) | `pre` (khung cũ: TRỌN trong
        `<pre>`, cờ `notify.<kênh>.agent_render` để quay lại nhanh). Slack ghi đè (kết quả `/run`, câu hỏi giữ khối mã)."""
        return "pre" if str(self.cfg().get("agent_render") or "markdown").strip().lower() == "pre" else "markdown"

    def reply_markdown(self) -> bool:
        """Trả lời của điều phối viên: chia theo khối markdown (`mdconv.split_md`) thay vì cắt cứng (khung `pre`)."""
        return self.agent_render() != "pre"

    def agent_measure(self, md: str) -> int:
        """Độ dài kênh tính cho một phần markdown của agent SAU khi render (để `split_md` không vượt trần tin)."""
        from .mdconv import telegram_len

        return telegram_len(md)

    def agent_body(self, body: str) -> str:
        """Chữ agent THÔ → HTML của kênh: `markdown` → `mdconv.to_telegram_html` (escape mọi chữ; chỉ thẻ b/i/s/code/pre; link thành
        chữ `nhãn (URL)`); `pre` → `<pre>` (escape) như cũ. Cờ `notify.<kênh>.expandable_details` (mặc định tắt, chưa kiểm trên
        Telegram thật): chi tiết dài sau màn đầu gập trong `<blockquote expandable>` (mdconv)."""
        if self.agent_render() == "pre":
            return f"<pre>{esc(body)}</pre>"
        from .mdconv import to_telegram_html

        return to_telegram_html(body, expandable=bool(self.cfg().get("expandable_details"))) or esc(body)

    def agent_frame(self, title: str, body: str, tail: list[str]) -> str:
        """Khung kết quả agent (WT-8): `title`/`tail` = chữ hub đã escape; `body` = chữ agent THÔ (hàm này escape).
        Dòng hub (tiêu đề + tiền tố cố định) LUÔN đứng trước nội dung agent; nội dung agent qua `agent_body` (không trong blockquote);
        đuôi của hub cách một dòng trống, in nghiêng. `agent_render: pre` → khung cũ y nguyên (tiền tố + `<pre>` + đuôi).
        Slack ghi đè (trích dẫn + link)."""
        if self.agent_render() == "pre":
            return "\n".join([title, f"<i>{esc(AGENT_FRAME)}</i>", f"<pre>{esc(body)}</pre>", *tail])
        out = "\n".join([title, f"<i>{esc(AGENT_FRAME)}</i>", self.agent_body(body)])
        return out + ("\n\n<i>" + "\n".join(tail) + "</i>" if tail else "")

    def continue_hint(self, chat: Any = None) -> str:
        """Dòng cuối trả lời của điều phối viên: cách nói tiếp / mở chủ đề mới ở `chat`."""
        return f"{self.reply_hint('nói tiếp').rstrip('.')} · {self.cmd('moi')} để bắt đầu chủ đề mới."

    def reply_into(self, target: str) -> str:
        """"reply vào <tin nào đó>" (giữa câu)."""
        return f"reply vào {target}"

    def direct_text(self, text: str) -> str:
        """Chữ người → chữ gửi `manager.chat` cho lệnh trực tiếp `@agent`: bỏ tag chính bot ở đầu tin (Telegram nhóm: `@tênbot …`) và
        đổi tiền tố thay thế của nền tảng thành `@` (Slack: `>>agent …`). Mặc định giữ nguyên."""
        return text

    def plain_hint(self) -> str:
        """Tin nào là "tin nhắn thường" (→ điều phối viên)."""
        return "không phải lệnh /"

    def answer_box_hint(self) -> str:
        """Toast sau khi bấm "Trả lời bằng chữ"."""
        return "Nhập câu trả lời ở ô bên dưới."

    async def _report_run(self, run_id: str, etype: str) -> None:
        run = self.hub.store.get_run(run_id)
        if run is None:
            return
        w = self._state(self.WATCH)
        chat = w.get(run_id)
        if chat is None:
            return
        outcome = run.get("outcome") or run.get("status")
        api = self.api()
        thread_scope(chat, self.watch_thread(run_id))  # listener bus: không thừa hưởng thread của việc khác
        if etype == "run.waiting_human" or outcome == "waiting_human":
            if api is not None:
                await self._send(api, chat, f"⏸ {run.get('agent_id')} đang chờ bạn duyệt — xem tin duyệt hoặc gõ {self.cmd('approvals')}.")
            return
        if outcome in ("resumed", "interrupted"):
            return  # run con (resume) kế thừa theo dõi qua parent_run_id
        w.pop(run_id, None)
        self.hub.store.state_set(self.WATCH, w)
        if api is None or str(chat) not in self.notify_chats():
            return
        await self.flows.finish(run_id, run.get("agent_id"))  # T-D: tin tiến độ → "đã kết thúc"
        try:
            res = await self._send(api, chat, self.format_result(run), html=True)
            if res.get("message_id") is not None:
                self._map_message(chat, res["message_id"], run_id)
        except Exception as e:  # best-effort: đã log (lỗi đã gỡ token); không exc_info vì traceback có thể mang URL chứa token
            log.warning("không gửi được kết quả run %s: %s", run_id, clip(e))

    # ------------------------------------------------------------------ tin duyệt (WT-2, WT-8)
    def _targets(self, row: dict[str, Any], payload: dict[str, Any] | None) -> list[str]:
        t = (payload or {}).get("targets") or row.get("targets")
        if isinstance(t, str):
            try:
                import json as _json

                t = _json.loads(t)
            except ValueError:
                t = [t]
        if t:
            return [str(x) for x in t][:20]
        audit = getattr(self.hub, "audit", None)  # verdict lúc mở approval (audit `approval.open`) có `targets`
        if audit is not None:
            for a in audit.query(kind="approval.open", run_id=row.get("run_id"), limit=50):
                d = a.get("data") or {}
                if d.get("approval_id") == row.get("id"):
                    return [str(x) for x in ((d.get("verdict") or {}).get("targets") or [])][:20]
        return []

    async def send_approval(self, api: Any, chat: Any, row: dict[str, Any], *, kind: str = "approval.open",
                            payload: dict[str, Any] | None = None) -> None:
        """(1) Tin NỘI DUNG: thao tác đầy đủ + lý do + đích khớp luật, trong `<pre>` sau tiền tố cố định — không nút.
        Dài → nhiều tin; quá `MAX_CHUNKS` tin → tệp .txt đầy đủ + đầu/cuối. (2) Tin HỆ THỐNG có nút, chỉ chữ do hub sinh,
        trả lời vào tin nội dung đầu tiên."""
        from ..redact import redact_str
        from ..notify.telegram import visible

        aid = row["id"]
        from .. import privacy as _privacy

        try:
            lbl = row.get("data_label") or _privacy.row_label(self.hub.store.conn, "approval", aid)
        except Exception:  # fail-closed: không đọc được nhãn → coi là có nhãn
            log.debug("không đọc được nhãn của approval", exc_info=True)
            lbl = _privacy.LOCAL_ONLY
        private = not _privacy.egress_ok(lbl, _privacy.SINK_NOTIFY, config=self.hub.config)
        # plan-local-models PR5: approval của run local_only → không gửi lệnh/đích/lý do ra kênh chat (xem đầy đủ + duyệt trên web)
        action = _privacy.PRIVATE_TEXT if private else full_action(str(row.get("tool_name") or ""), row.get("tool_input"))
        targets = [] if private else self._targets(row, payload)
        if private:
            row = {**row, "reason": None}
        detail = []
        if row.get("reason"):
            detail.append("Vì sao hỏi: " + visible(redact_str(str(row["reason"]))))
        if targets:
            detail.append("Ảnh hưởng tới: " + ", ".join(visible(redact_str(x)) for x in targets))
        tail = ("\n\n" + "\n".join(detail)) if detail else ""
        chunks = split_chunks(action)
        head = f"⏸ <b>{esc(row.get('agent_id'))} muốn chạy:</b>\n<i>{esc(AGENT_FRAME)}</i>"
        first_mid = None
        if len(chunks) <= MAX_CHUNKS:
            for i, ch in enumerate(chunks):
                part = f" (phần {i + 1}/{len(chunks)})" if len(chunks) > 1 else ""
                last = i == len(chunks) - 1
                text = f"{head}{part}\n<pre>{esc(ch)}</pre>" + (f"\n<pre>{esc(tail.strip())}</pre>" if last and tail else "")
                res = await self._send(api, chat, text, html=True, reply_to=first_mid)
                first_mid = first_mid or res.get("message_id")
        else:
            doc = (action + tail).encode("utf-8")
            res = await self.send_document(api, chat, f"{aid}.txt", doc,
                                           f"Thao tác đầy đủ ({len(action)} ký tự) — do agent viết", mime="text/plain")
            first_mid = (res or {}).get("message_id") if isinstance(res, dict) else None
            text = (f"{head} (quá dài — đầy đủ ở tệp đính kèm; dưới đây là phần đầu và CUỐI)\n<pre>{esc(action[:1500])}</pre>\n…\n"
                    f"<pre>{esc(action[-1500:])}</pre>" + (f"\n<pre>{esc(tail.strip()[:600])}</pre>" if tail else ""))
            await self._send(api, chat, text, html=True, reply_to=first_mid)
        res = await self._send(api, chat, self.approval_sys_text(row, kind=kind, payload=payload, action_len=len(action)),
                               self.approval_markup(aid, chat, row), html=True, reply_to=first_mid)
        self.callbacks.add_message(aid, chat, res.get("message_id"))
        self._clear_if_resolved_meanwhile(aid)

    def _clear_if_resolved_meanwhile(self, aid: str) -> None:
        """Approval được quyết ở kênh khác TRONG LÚC đang gửi tin có nút (trước `add_message`) thì `approval.resolved` không
        thấy tin nào để gỡ → nút ở lại mãi. Đọc lại trạng thái sau khi ghi tin; đã quyết → gỡ ngay."""
        try:
            row = self.hub.approvals.get(aid)
        except Exception:  # pragma: no cover - approval đã bị dọn
            return
        if row.get("status") in PENDING:
            return
        self.callbacks.invalidate_ref(aid)
        msgs = self.callbacks.pop_messages(aid)
        if msgs:
            p = {"decision": row.get("status"), "by": row.get("resolved_by"), "channel": row.get("resolved_channel")}
            self._spawn(self._clear_buttons(msgs, decided_text(aid, p)))

    def approval_sys_text(self, row: dict[str, Any], *, kind: str = "approval.open", payload: dict[str, Any] | None = None,
                          action_len: int | None = None) -> str:
        """Tin HỆ THỐNG có nút của approval — CHỈ chữ do hub sinh (id, agent, run, luật, lớp, độ dài)."""
        agent = esc(row.get("agent_id"))
        heavy = is_heavy(row, self.cfg().get("confirm_classes") or [])
        lead = {"approval.waiting_human": f"⏸ <b>{agent} đã tạm dừng, chờ bạn duyệt thao tác ở tin trên.</b>\nHub không tự từ chối — bấm khi bạn sẵn sàng.",
                "approval.reminder": f"🔔 <b>Nhắc lần {esc((payload or {}).get('reminder_count'))}: {agent} vẫn chờ bạn duyệt thao tác ở tin trên.</b>",
                "approval.escalated": f"⬆️ <b>Điều phối viên chuyển cho bạn: cho phép {agent} chạy thao tác ở tin trên?</b>",
                }.get(kind, f"❓ <b>Cho phép {agent} chạy thao tác ở tin trên?</b>")
        lines = [lead]
        if row.get("protected_resource_id"):
            lines.append("⚠️ Thao tác chạm tài nguyên được bảo vệ.")
        elif heavy:
            lines.append("⚠️ Thao tác nặng — đọc kỹ trước khi cho phép.")
        if self.always_offer(row):
            lines.append("«Luôn cho phép» = cho phép lần này và không hỏi lại đúng loại thao tác này.")
        if row.get("matched_rule"):
            lines.append(f"«Không hỏi lại luật này» = cho phép lần này và từ nay không hỏi {agent} với luật {esc(row.get('matched_rule'))}.")
        return "\n".join(lines)

    # ------------------------------------------------------------------ nút (sau khi lớp con đã kiểm người + TIÊU nonce)
    async def handle_action(self, cid: str, rec: dict[str, Any], mid: Any, api: Any) -> tuple[str, str | None, dict[str, Any] | None]:
        """→ (toast, chữ sửa tại chỗ tin có nút | None, bàn phím mới | None). Lớp con báo toast TRƯỚC rồi mới sửa tin.
        Câu hỏi (`q*`) và luồng tương tác (`f*`) tự sửa tin của mình → trả `None` cho phần sửa."""
        a, ref = rec["a"], rec["r"]
        if a.startswith("q"):  # UX v2: câu hỏi (nonce đã tiêu; questions_tg tự sửa/cấp lại bàn phím)
            return await self.questions.on_callback(cid, a, ref, mid, api), None, None
        if a.startswith("f"):  # T-C: luồng tương tác (giao việc, chọn run…)
            return await self.flows.on_callback(cid, a, ref, mid, api), None, None
        if a == "md":  # lệnh `@` không khớp → người chọn đích gợi ý (manager_chat tự sửa tin có nút)
            return await self.manager.on_direct_pick(cid, ref, mid, api), None, None
        # T-B: mọi kết quả SỬA TẠI CHỖ tin có nút (chữ hub) + toast; không gửi thêm tin mới
        edit: str | None = None
        markup: dict[str, Any] | None = None
        try:
            if a in ("ap", "apc", "dn", "aa", "aac", "ar", "arc", "arh"):
                text, edit, markup = await self._decide(cid, a, ref, api)
            elif a in ("gsa", "gsr"):  # đề xuất golden: một chạm; `golden.suggestion_decided` sửa tin ở MỌI chat
                text, edit = await self._golden_decide(cid, a, ref)
            elif a in ("sp", "sr", "src", "scx"):  # lịch chạy (/lich): tạm dừng một chạm, bật lại 2 bước
                text, edit, markup = await self._schedule_action(cid, a, ref)
            elif a in ("yp", "yr", "yk", "ypc", "yrc", "ykc", "ycx"):  # hệ thống ngoài (/hethong): mọi thao tác job 2 bước
                text, edit, markup = await self._system_action(cid, a, ref)
            elif a in LANE_ACTIONS:  # lô xoá hàng loạt đang giữ (filehub lane): Cho xoá / Không xoá, 2 bước
                text, edit, markup = await self._lane_action(cid, a, ref, api)
            elif a == "eo":
                await self.call(cid, "estop.set", {"on": False, "reason": f"{self.LABEL} {cid}"})
                text = "Đã TẮT ESTOP — hub chạy run trở lại."
                edit = f"▶️ <b>Đã tắt dừng khẩn cấp</b> — bởi {esc(who_label(_UID.get()))} qua {esc(self.LABEL)}. Agent chạy lại bình thường."
            elif a == "cx":
                text = "Đã huỷ bước xác nhận — yêu cầu vẫn chờ duyệt."
                ap = await self.call(cid, "approval.get", {"id": ref})
                if ap.get("status") in PENDING:
                    edit, markup = self.approval_sys_text(ap, kind="approvals.list"), self.approval_markup(ref, cid, ap)
                    self.callbacks.add_message(ref, cid, mid)
            elif a == "acu":
                r = await self.call(cid, "account.use", {"id": ref}) or {}
                lst = await self.call(cid, "account.list") or {}
                acc = next((x for x in lst.get("accounts") or [] if x.get("id") == r.get("active")), {})
                name = str(acc.get("label") or ref)
                text = f"Đã chuyển sang tài khoản {clip(name, 60)}."
                edit = (f"🔑 <b>Đã chuyển sang tài khoản {esc(name)}</b> — bởi {esc(who_label(_UID.get()))} qua {esc(self.LABEL)}. "
                        "Việc đang chờ chạy tiếp bằng tài khoản này.")
                if r.get("saved_custom"):
                    edit += f"\nToken tự đặt trước đó đã được lưu thành tài khoản «{esc(r['saved_custom'].get('label'))}»."
            elif a == "acl":  # «Đổi tài khoản» trên tin mất đăng nhập → danh sách tài khoản (tin mới, nút `Dùng n`); tin gốc giữ nút mới
                await self._c_accounts(cid, "", api)
                text = "Danh sách tài khoản ở tin dưới — bấm «Dùng n» để đổi."
                edit, markup = self.auth_blocked_message(cid)
            elif a == "cx0":
                text = "Đã huỷ — ESTOP vẫn BẬT."
                edit = "🛑 <b>Đã huỷ</b> — dừng khẩn cấp vẫn BẬT."
            else:
                text = "Đã huỷ."
                edit = "<b>Đã huỷ.</b>"
        except ChatError as e:
            text = f"Lỗi: {clip(e, 300)}"
            edit = f"❌ <b>Lỗi:</b> {esc(clip(e, 300))}"
        return text, edit, markup

    def audit_rejected(self, cid: str, why: str, from_id: Any) -> None:
        audit = getattr(self.hub, "audit", None)
        if audit is not None:
            audit.record(f"{self.NAME}.callback_rejected", None, None, {"chat_id": cid, "reason": why, "from_id": from_id},
                         actor="user", channel=self.channel_of(cid), summary=f"nút bị từ chối: {why}")

    @staticmethod
    def rejected_text(why: str, approvals_cmd: str) -> str:
        return {"unknown_or_used": "Nút này đã dùng hoặc không còn hiệu lực.", "expired": f"Nút đã hết hạn — gõ {approvals_cmd}.",
                }.get(why, "Nút không hợp lệ.")

    async def _decide(self, cid: str, action: str, approval_id: str, api: Any) -> tuple[str, str | None, dict[str, Any] | None]:
        """→ (toast, chữ sửa tại chỗ | None, bàn phím | None). Quyết xong: `approval.resolved` sửa MỌI tin của approval (mọi chat)."""
        ap = await self.call(cid, "approval.get", {"id": approval_id})
        if ap.get("status") not in PENDING:
            t = "Yêu cầu này đã được xử lý trước đó."
            return t, decided_text(approval_id, {"decision": ap.get("status"), "by": ap.get("resolved_by"), "channel": ap.get("resolved_channel")}), None
        uid = _UID.get()
        ch = self.channel_of(cid)
        if action == "ap":  # WT-5: mọi cho phép đều 2 bước; bước 2 SỬA tin hệ thống (chữ hub) thay vì gửi tin mới (T-B)
            heavy = is_heavy(ap, self.cfg().get("confirm_classes") or [])
            markup, _ = self.callbacks.issue([("apc", approval_id, "Xác nhận CHO PHÉP"), ("cx", approval_id, "Huỷ")], cid, ttl=min(self._ttl(), 3600))
            text = (f"⚠️ <b>Chắc chắn cho phép?</b> {esc(ap.get('agent_id'))} sẽ chạy thao tác ở tin trên (một lần)"
                    f"{' — thao tác NẶNG' if heavy else ''}.\nĐọc lại thao tác trước khi xác nhận.")
            return "Cần xác nhận bước 2 — xem tin này.", text, markup
        if action == "aa":  # LLM-2: "luôn cho phép" nặng ít nhất như cho phép → 2 bước; bước 2 nói rõ luật sẽ tạo
            offer = ap.get("always_offer") or self.always_offer(ap)
            if not offer:
                return "Thao tác này không dùng được «luôn cho phép» — chỉ cho phép một lần.", None, None
            markup, _ = self.callbacks.issue([("aac", approval_id, "Xác nhận LUÔN CHO PHÉP"), ("cx", approval_id, "Huỷ")], cid,
                                             ttl=min(self._ttl(), 3600))
            text = (f"⚠️ <b>Chắc chắn LUÔN cho phép?</b> Cho phép lần này, và {self.always_rule_text(offer)}.\n"
                    "Đọc lại thao tác ở tin trên trước khi xác nhận. Gỡ sau: trang web «Quyền đã cấp» (/permissions) hoặc "
                    "cfharness guard always rm &lt;id luật&gt;.")
            return "Cần xác nhận bước 2 — xem tin này.", text, markup
        if action == "aac":  # daemon kiểm lại (`always_prepare`): không đủ điều kiện → lỗi, approval giữ nguyên
            res = await self.call(cid, "approval.approve", {"id": approval_id, "channel": ch, "by": "user", "always": True,
                                                            "note": f"luôn cho phép qua {self.LABEL} (user {uid})"})
            rid = ((res or {}).get("always_rule") or {}).get("id") if isinstance(res, dict) else None
            return f"Đã cho phép và tạo luật {rid or '?'}.", None, None
        if action == "ar":  # luôn cho phép agent + luật (kể cả phá huỷ) → 2 bước; bước 2 chọn không hạn / 8 giờ
            if not ap.get("matched_rule"):
                return "Yêu cầu này không có luật — chỉ cho phép một lần.", None, None
            markup, _ = self.callbacks.issue([("arc", approval_id, "Xác nhận — không hạn"), ("arh", approval_id, "Xác nhận — 8 giờ"),
                                              ("cx", approval_id, "Huỷ")], cid, ttl=min(self._ttl(), 3600))
            text = (f"⚠️ <b>Chắc chắn không hỏi lại?</b> Cho phép lần này, và từ nay {esc(ap.get('agent_id'))} không bị hỏi lại với luật "
                    f"<code>{esc(ap.get('matched_rule'))}</code> — kể cả thao tác phá huỷ khác cùng luật. Yêu cầu đang chờ cùng luật cũng được cho phép.\n"
                    f"Gỡ sau: trang web «Quyền đã cấp» (/permissions) hoặc cfharness guard grant rm {esc(ap.get('agent_id'))} {esc(ap.get('matched_rule'))}.")
            return "Cần xác nhận bước 2 — xem tin này.", text, markup
        if action in ("arc", "arh"):
            res = await self.call(cid, "approval.approve", {"id": approval_id, "channel": ch, "by": "user", "grant_rule": True,
                                                            "grant_for_s": 8 * 3600 if action == "arh" else None,
                                                            "note": f"không hỏi lại luật qua {self.LABEL} (user {uid})"})
            g = (res or {}).get("rule_grant") or {} if isinstance(res, dict) else {}
            n = len(g.get("released") or [])
            return f"Đã cho phép — không hỏi lại luật {g.get('rule') or '?'}" + (f" (+{n} yêu cầu đang chờ)" if n else "") + ".", None, None
        if action == "dn":
            await self.call(cid, "approval.deny", {"id": approval_id, "channel": ch, "by": "user", "note": f"từ chối qua {self.LABEL} (user {uid})"})
            return "Đã từ chối.", None, None
        await self.call(cid, "approval.approve", {"id": approval_id, "channel": ch, "by": "user", "note": f"cho phép qua {self.LABEL} (user {uid})"})
        return "Đã cho phép — agent chạy tiếp.", None, None

    # ------------------------------------------------------------------ trạng thái
    def status(self) -> dict[str, Any]:
        c = self.cfg()
        pr = self.pairing
        return {
            "enabled": bool(c.get("enabled", True)),
            "configured": self.token(ignore_enabled=True) is not None,
            "polling": bool(self.info.get("polling")),
            "last_error": self.info.get("last_error"),
            "last_poll_at": self.info.get("last_poll_at"),
            "updates": self.info.get("updates"),
            "sent": self.notifier.sent,
            "failed": self.notifier.failed,
            "pairing_active": bool(pr and time.time() <= pr["exp"]),
            "active_buttons": self.callbacks.count(),
            "watching_runs": len(self._state(self.WATCH)),
            "frozen": bool(frozen(self.hub)),
            "peers": self.peers(),
        }

    def with_diagnosis(self, out: dict[str, Any]) -> dict[str, Any]:
        """Gắn `diagnosis` (chat/diagnose.py — hàm thuần trên chính dict trạng thái) — lớp con gọi SAU khi điền đủ trường."""
        from .diagnose import diagnose

        out["diagnosis"] = diagnose(self.NAME, out)
        return out

    # ================================================================== lớp con cài (vận chuyển)
    def _make_notifier(self) -> Any:  # pragma: no cover - lớp con
        raise NotImplementedError

    def _make_media(self) -> Any:
        """Ảnh/tệp: mặc định bản Telegram (chat/media.py); Slack thay bằng chat/slack/media.py."""
        from .media import MediaChat

        return MediaChat(self)

    def token(self, *, ignore_enabled: bool = False) -> str | None:  # pragma: no cover - lớp con
        raise NotImplementedError

    def api(self, *, ignore_enabled: bool = False) -> Any | None:  # pragma: no cover - lớp con
        raise NotImplementedError

    def caller(self, chat_id: Any, user_id: Any = None) -> "_auth.Caller":  # pragma: no cover - lớp con
        raise NotImplementedError

    def allowed(self) -> set[str]:  # pragma: no cover - lớp con
        raise NotImplementedError

    def notify_chats(self) -> set[str]:  # pragma: no cover - lớp con
        raise NotImplementedError

    def broadcast_chats(self) -> set[str]:
        """Chat nhận tin chủ động KHÔNG có chat gốc (approval, câu hỏi, thông báo của run từ web/lịch/nền) — mặc định = `notify_chats()`."""
        return self.notify_chats()

    def security_chats(self) -> list[str]:
        """Nơi gửi tin vào/ra web + thiết bị tin cậy (`web.*`, web_events.py) — mặc định = `broadcast_chats()`; Telegram: nhóm riêng của hub."""
        return sorted(self.broadcast_chats())

    ORIGIN_DEPTH = 8  # số bậc `parent_run_id` tối đa khi lần chat gốc

    def origin_chat(self, run_id: str | None = None, conversation_id: str | None = None) -> str | None:
        """Chat đã giao việc gốc của `run_id` / hội thoại điều phối viên `conversation_id` (None = không xuất phát từ kênh này).
        Lần: run được theo dõi (`watch`) → run điều phối viên gửi từ chat (`mgr_runs`) → run cha (`parent_run_id`, resume/continue)
        → hội thoại điều phối viên (`mgr_convchat`, hoặc kênh `<NAME>:<chat>` của hội thoại)."""
        w = self._state(self.WATCH)
        mruns = self.manager._st(self.manager.RUNS)
        issued = self.hub.store.state_get("manager_issued_runs") or {}
        rid, seen = run_id, set()
        for _ in range(self.ORIGIN_DEPTH):
            if not rid or rid in seen:
                break
            seen.add(rid)
            if w.get(rid):
                return str(w[rid])
            meta = mruns.get(rid)
            if isinstance(meta, dict) and meta.get("chat"):
                return str(meta["chat"])
            if not conversation_id and isinstance(issued, dict) and issued.get(rid):
                conversation_id = str(issued[rid])
            rid = (self.hub.store.get_run(rid) or {}).get("parent_run_id")
        if conversation_id:
            c = self.manager._st(self.manager.CONVCHAT).get(conversation_id)
            if c:
                return str(c)
            mgr = getattr(self.hub, "manager", None)
            try:
                ch = str((mgr._conv_row(conversation_id) if mgr is not None else {}).get("channel") or "")
            except Exception:
                log.debug("không đọc được kênh của hội thoại điều phối viên", exc_info=True)
                ch = ""
            if ch.startswith(f"{self.NAME}:"):
                return ch.split(":", 1)[1] or None
        return None

    def route_chats(self, run_id: str | None = None, conversation_id: str | None = None) -> list[str]:
        """Nơi gửi tin chủ động gắn với một run/hội thoại (approval, câu hỏi, thông báo): CHỈ chat gốc nếu biết và còn được phép
        (và đăng gốc được); không có chat gốc → `broadcast_chats()` (Telegram: chỉ chat riêng; Slack: chỉ DM)."""
        o = self.origin_chat(run_id, conversation_id)
        if o and o in self.notify_chats() and self.root_post_ok(o):
            return [o]
        return sorted(self.broadcast_chats())

    def root_post_ok(self, chat: Any) -> bool:
        """Được đăng tin KHÔNG trả lời tin nào vào `chat` (Slack: chỉ DM — kênh chung chỉ nhận trả lời trong thread)."""
        return True

    def schedule_root_ok(self, chat: Any, payload: dict[str, Any]) -> bool:
        """Kết quả lịch (`manager.reply` mang `schedule_id`) được đăng thành tin MỚI ở `chat` dù `root_post_ok` sai (Slack: kênh chung
        khi người bật `notify.slack.channel_root_posts`). Mặc định: không."""
        return False

    def help_text(self) -> str:  # pragma: no cover - lớp con
        raise NotImplementedError

    def empty_allowlist_hint(self) -> str:  # pragma: no cover - lớp con
        raise NotImplementedError

    async def _loop(self) -> None:  # pragma: no cover - lớp con
        raise NotImplementedError

    async def _send(self, api: Any, chat_id: Any, text: str, markup: dict[str, Any] | None = None, *, html: bool = False,
                    reply_to: Any = None) -> dict[str, Any]:  # pragma: no cover - lớp con
        """Gửi tin → `{"message_id": …}`. `html=True`: `text` đã escape từng giá trị động (và đã che secret) — không cắt."""
        raise NotImplementedError

    async def _edit(self, api: Any, chat: Any, mid: Any, html_text: str, markup: dict[str, Any] | None, *,
                    fallback: bool = True) -> bool:  # pragma: no cover - lớp con
        """Sửa tin (chữ HTML do hub sinh) + nút (None = gỡ nút). Lỗi: `fallback=True` → cố gỡ nút, trả False; `False` → ném lỗi."""
        raise NotImplementedError

    async def send_document(self, api: Any, chat: Any, name: str, data: bytes, caption: str, *, mime: str = "application/octet-stream",
                            timeout: float | None = None) -> dict[str, Any]:  # pragma: no cover - lớp con
        raise NotImplementedError

    async def typing(self, api: Any, chat: Any, *, reply_to: Any = None) -> None:  # pragma: no cover - lớp con
        """"Đang gõ…" (không bắt buộc — nền tảng không có thì lớp con bỏ qua/ném lỗi để dừng vòng nhắc). `reply_to` = tin của người
        mà trả lời sẽ bám vào (Slack: thread để đặt trạng thái); Telegram bỏ qua. Nhịp nhắc: `TYPING_EVERY_S` của lớp con nếu có."""
        raise NotImplementedError

    # Hook của luồng điều phối viên (P7, chat/manager_chat.py) — mặc định không làm gì (Telegram không đổi); Slack: tin tiến độ + nút Dừng.
    async def manager_run_started(self, api: Any, chat: Any, run_id: str, *, reply_to: Any = None) -> None:
        """`manager.chat` vừa trả `run_id` cho tin `reply_to` của người (gọi TRƯỚC vòng "đang gõ")."""

    async def manager_run_finished(self, run_id: str, *, chat: Any = None, reply_to: Any = None, outcome: str = "completed") -> None:
        """Đã có trả lời (`outcome` completed|failed) hoặc run kết thúc không trả lời (outcome của run). Không được chặn việc gửi trả lời."""
