"""Thông báo Telegram (FR-SG-09 mở rộng — docs/plan/web-telegram.md, luồng TG).

- `TelegramApi`: gọi Bot API (`<api_base>/bot<token>/<method>`) bằng `httpx2` (AsyncClient, huỷ được giữa chừng —
  long polling không giữ luồng khi daemon dừng; `httpx2` đã có sẵn qua phụ thuộc `mcp`, không thêm thư viện). Một client sống
  lâu cho mỗi đối tượng API (`PooledHttp`, giữ kết nối); bot giữ đối tượng tới khi token đổi (`ChatBot._cached_api`).
  Mọi thông báo lỗi được gỡ token trước khi ra log/event.
- `TelegramNotifier`: cùng luồng sự kiện với Slack (`QueuedNotifier`, lọc `notify.telegram.events`), gửi tới MỌI chat
  trong `notify.telegram.allowed_chat_ids`. Tin `approval.open|waiting_human|reminder` kèm nút inline Cho phép / Từ chối.
- `CallbackStore`: dữ liệu nút = `v1.<nonce>.<chữ ký>` — nonce ngẫu nhiên 96 bit lưu phía hub (`hub_state`), gắn với
  hành động + đối tượng + chat_id; chữ ký HMAC-SHA256 (khoá `TELEGRAM_CALLBACK_KEY` trong secret store). Dùng một lần:
  bấm là tiêu (kèm các nút cùng nhóm); bấm lại / dữ liệu lạ / sai chat / sai chữ ký / quá hạn → từ chối + audit.
- Nội dung: văn bản thuần (không parse_mode), đã che secret (`redact_str` + theo giá trị), cắt ngắn; tool MCP chỉ tên.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html as _html
import http.cookiejar
import json
import logging
import re
import secrets as _secrets
import time
from typing import TYPE_CHECKING, Any

from ..events import HubEvent
from ..redact import redact_str
from .base import QueuedNotifier, clip
from .slack import format_message as _slack_format

if TYPE_CHECKING:
    from ..hub import Hub

try:  # httpx2 (pydantic) là phụ thuộc của mcp; httpx gốc nếu có
    import httpx2 as _httpx
except ImportError:  # pragma: no cover
    import httpx as _httpx  # type: ignore[no-redef]

log = logging.getLogger("cfharness.notify.telegram")
for _n in ("httpx", "httpx2", "httpcore", "httpcore2"):  # log thư viện có URL chứa token → không để mức INFO
    logging.getLogger(_n).setLevel(logging.WARNING)

MAX_TEXT = 3900  # Telegram giới hạn 4096 ký tự/tin
APPROVAL_EVENTS = ("approval.open", "approval.waiting_human", "approval.reminder", "approval.escalated")
GOLDEN_SUGGESTION_EVENT = "golden.suggestion_opened"  # đề xuất golden → cặp tin có nút Duyệt / Bỏ qua (chat/base.send_golden_suggestion)


class PooledHttp:
    """Một `AsyncClient` sống lâu cho mỗi đối tượng API (Telegram, Slack): giữ kết nối keep-alive/TLS giữa các lời gọi thay vì
    bắt tay lại mỗi lần. Tạo lười trong event loop đang chạy (loop khác — vd test — → client mới); KHÔNG đặt header mặc định
    (token đi theo từng request), không theo redirect. Bên giữ đối tượng gọi `aclose()` khi bỏ nó (đổi token, bot dừng).
    `transport`: test thay bằng `MockTransport`."""

    timeout: float = 15.0
    transport: Any = None
    _client: Any = None
    _client_loop: Any = None

    def _http(self) -> Any:
        loop = asyncio.get_running_loop()
        c = self._client
        if c is None or c.is_closed or self._client_loop is not loop:
            # không giữ cookie giữa các lời gọi (client dùng chung lâu dài; Slack/Telegram không cần cookie)
            jar = http.cookiejar.CookieJar(policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
            kw: dict[str, Any] = {"timeout": self.timeout, "follow_redirects": False, "cookies": jar}
            if self.transport is not None:
                kw["transport"] = self.transport
            c = _httpx.AsyncClient(**kw)
            self._client, self._client_loop = c, loop
        return c

    async def aclose(self) -> None:
        c, loop = self._client, self._client_loop
        self._client = self._client_loop = None
        if c is None or c.is_closed:
            return
        try:
            same = asyncio.get_running_loop() is loop
        except RuntimeError:  # pragma: no cover
            same = False
        if same:  # client của loop đã chết: kết nối mất cùng loop, không đóng được từ loop này
            try:
                await c.aclose()
            except Exception:  # best-effort: đang dừng
                log.debug("đóng http client lỗi", exc_info=True)


class TelegramError(Exception):
    def __init__(self, message: str, *, code: int | None = None, retry_after: float | None = None, permanent: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after
        self.permanent = permanent  # QueuedNotifier không thử lại (plan-reply-ux D5)


_BLOCKED_HINTS = ("bot was blocked", "bot was kicked", "user is deactivated", "bot can't initiate conversation", "bot is not a member")


def permanent_chat_error(e: BaseException) -> str | None:
    """Lỗi gửi VĨNH VIỄN tới một chat (thử lại không bao giờ được): 400 "chat not found" (id chưa từng /start bot, nhóm đã xoá) →
    `chat_not_found`; 403 bot bị chặn / bị đá / người dùng đã xoá tài khoản → `blocked`. Lỗi khác (mạng, 429, 5xx) → None."""
    code = getattr(e, "code", None)
    msg = str(e).lower()
    if code == 400 and "chat not found" in msg:
        return "chat_not_found"
    if code == 403 and any(h in msg for h in _BLOCKED_HINTS):
        return "blocked"
    return None


class TelegramApi(PooledHttp):
    def __init__(self, base: str, token: str, *, timeout: float = 15.0, transport: Any = None) -> None:
        self.base = base.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.transport = transport

    def _scrub(self, s: Any) -> str:
        t = str(s)
        if self.token:
            t = t.replace(self.token, "***")
        return redact_str(t)

    async def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None,
                   files: dict[str, tuple[str, bytes, str]] | None = None) -> Any:
        """`files` (vd sendDocument) → multipart: các tham số khác gửi dạng form (reply_markup… phải là chuỗi JSON)."""
        url = f"{self.base}/bot{self.token}/{method}"
        try:
            c = self._http()
            if files:
                form = {k: (v if isinstance(v, str) else json.dumps(v)) for k, v in (params or {}).items()}
                r = await c.post(url, data=form, files=files, timeout=timeout or self.timeout)
            else:
                r = await c.post(url, json=params or {}, timeout=timeout or self.timeout)
            try:
                data = r.json()
            except ValueError:
                raise TelegramError(f"{method}: HTTP {r.status_code} (không phải JSON)", code=r.status_code) from None
        except TelegramError:
            raise
        except Exception as e:  # lỗi mạng: thông báo có thể chứa URL (token) → gỡ
            raise TelegramError(f"{method}: {type(e).__name__}: {self._scrub(e)}") from None
        if not isinstance(data, dict) or not data.get("ok"):
            d = data if isinstance(data, dict) else {}
            ra = (d.get("parameters") or {}).get("retry_after")
            raise TelegramError(f"{method}: {self._scrub(d.get('description') or d)}", code=d.get("error_code"), retry_after=ra)
        return data.get("result")

    async def download(self, file_id: str, max_bytes: int, *, timeout: float | None = None) -> bytes:
        """Tải tệp người gửi: `getFile` → GET `<base>/file/bot<token>/<file_path>` (stream, dừng ngay khi vượt `max_bytes`).
        Lỗi (gồm quá cỡ) → TelegramError đã gỡ token."""
        info = await self.call("getFile", {"file_id": str(file_id)}, timeout=timeout)
        fp = (info or {}).get("file_path") if isinstance(info, dict) else None
        size = (info or {}).get("file_size") if isinstance(info, dict) else None
        if not fp or not isinstance(fp, str) or ".." in fp.split("/") or fp.startswith("/"):
            raise TelegramError("getFile: không có file_path hợp lệ")
        if isinstance(size, int) and size > max_bytes:
            raise TelegramError(f"tệp quá lớn ({size // 1024} KB)", code=413)
        url = f"{self.base}/file/bot{self.token}/{fp}"
        try:
            async with self._http().stream("GET", url, timeout=timeout or max(self.timeout, 30.0)) as r:
                if r.status_code != 200:
                    raise TelegramError(f"tải tệp: HTTP {r.status_code}", code=r.status_code)
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise TelegramError(f"tệp quá lớn (> {max_bytes // 1024} KB)", code=413)
                return bytes(buf)
        except TelegramError:
            raise
        except Exception as e:  # lỗi mạng: URL chứa token → gỡ
            raise TelegramError(f"tải tệp: {type(e).__name__}: {self._scrub(e)}") from None


# ============================================================================ định dạng
_EMOJI = re.compile(r":[a-z0-9_+\-]+:\s*")
_BOLD = re.compile(r"\*([^*\n]+)\*")


def to_plain(text: str) -> str:
    """Tin kiểu Slack (mrkdwn) → văn bản thuần cho Telegram."""
    t = _EMOJI.sub("", text)
    t = _BOLD.sub(r"\1", t)
    return t.replace("`", "")


def fit(text: str, limit: int = MAX_TEXT, hint: str = "") -> str:
    t = redact_str(text)
    if len(t) <= limit:
        return t
    tail = f"\n…(đã cắt{' — ' + hint if hint else ''})"
    return t[: max(0, limit - len(tail))] + tail


def format_approval(p: dict[str, Any], agent: str | None, run: str | None, *, kind: str = "approval.open", heavy: bool = False) -> str:
    rid = p.get("request_id") or p.get("id")
    who = agent or "agent"
    head = {
        "approval.open": f"⏸ {who} cần bạn duyệt một thao tác",
        "approval.waiting_human": f"⏸ {who} đã tạm dừng, vẫn chờ bạn duyệt (hub không tự từ chối)",
        "approval.reminder": f"🔔 Nhắc lần {p.get('reminder_count')}: {who} chờ bạn duyệt đã {int(float(p.get('wait_s') or 0) // 60)} phút",
        "approvals.list": f"⏸ {who} đang chờ bạn duyệt",
        "approval.escalated": f"⬆️ Điều phối viên chuyển cho bạn: {who} cần duyệt",
    }.get(kind, f"⏸ {who} cần bạn duyệt")
    lines = [head, f"Thao tác: {clip(p.get('preview'), 300)}"]
    if p.get("reason"):
        lines.append(f"Vì sao hỏi: {clip(p.get('reason'), 200)}")
    if kind == "approval.escalated" and p.get("note"):
        lines.append(f"Ghi chú: {clip(p.get('note'), 200)}")
    if heavy:
        lines.append("⚠️ Thao tác nặng — đọc kỹ trước khi cho phép.")
    lines.append(f"Duyệt: cfharness approve {rid} · Từ chối: cfharness deny {rid}")
    return "\n".join(lines)


def is_heavy(row: dict[str, Any], confirm_classes: list[str] | tuple[str, ...]) -> bool:
    """Thao tác phá huỷ "nặng" (duyệt 2 bước): chạm tài nguyên được bảo vệ hoặc thuộc lớp trong `confirm_classes`."""
    klass = row.get("destructive_class")
    return bool(row.get("protected_resource_id")) or (klass is not None and klass in set(confirm_classes or ()))


# ---------------------------------------------------------------- WT-2 / WT-8: thao tác đầy đủ, khung nội dung agent
_INVISIBLE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
CHUNK = 3500  # ký tự nội dung/tin (Telegram ≤ 4096 sau khi bỏ thẻ HTML)
MAX_CHUNKS = 4  # dài hơn → gửi kèm tệp .txt (đầy đủ) + đầu/cuối trong tin


def visible(text: str) -> str:
    """Ký tự điều khiển / bidi / zero-width → ký hiệu nhìn thấy được (không giấu được phần lệnh)."""
    return _INVISIBLE.sub(lambda m: "\n" if m.group(0) == "\n" else f"⟨U+{ord(m.group(0)):04X}⟩", text)


def esc(v: Any) -> str:
    return _html.escape(str(v if v is not None else ""), quote=False)


def full_action(tool_name: str, tool_input: Any) -> str:
    """Thao tác ĐẦY ĐỦ (đã che secret) — không cắt: Bash = toàn bộ lệnh; MCP/tool khác = tên + MỌI tham số."""
    from ..redact import redact

    ti = tool_input if isinstance(tool_input, dict) else {"input": tool_input}
    ti = redact(ti)
    if tool_name == "Bash":
        body = str(ti.get("command") or "")
        extra = {k: v for k, v in ti.items() if k not in ("command", "description")}
        if extra:
            body += "\n# tham số khác: " + json.dumps(extra, ensure_ascii=False, default=str)
    else:
        body = f"{tool_name}\n" + json.dumps(ti, ensure_ascii=False, indent=2, default=str)
    return visible(redact_str(body))


def split_chunks(text: str, n: int = CHUNK) -> list[str]:
    return [text[i : i + n] for i in range(0, len(text), n)] or [""]


def format_event(ev: HubEvent, *, heavy: bool = False) -> str | None:
    p = ev.payload or {}
    if ev.type in APPROVAL_EVENTS:
        return format_approval(p, ev.agent_id, ev.run_id, kind=ev.type, heavy=heavy)
    if ev.type == "learning.digest":
        if not p.get("send") or not p.get("text"):
            return None
        return fit("📊 Tóm tắt hằng ngày\n" + to_plain(str(p["text"])), hint="xem đầy đủ trên web")
    t = _slack_format(ev)
    return fit(to_plain(t)) if t else None


# ============================================================================ nút inline
class CallbackStore:
    """Nonce dùng một lần cho nút inline. Lưu ở `hub_state` (sống qua restart daemon), chỉ daemon ghi."""

    STATE = "telegram.callbacks"
    MSGS = "telegram.approval_msgs"

    def __init__(self, hub: "Hub", key_fn: Any, prefix: str = "telegram") -> None:
        """`prefix` = tên kênh (`telegram`, `slack`): mỗi kênh một kho nút + khoá ký riêng trong `hub_state`."""
        self.hub = hub
        self.STATE = f"{prefix}.callbacks"
        self.MSGS = f"{prefix}.approval_msgs"
        self._key_fn = key_fn
        self._recs: dict[str, dict[str, Any]] | None = None

    def _all(self) -> dict[str, dict[str, Any]]:
        if self._recs is None:
            v = self.hub.store.state_get(self.STATE) or {}
            self._recs = v if isinstance(v, dict) else {}
        return self._recs

    def _save(self) -> None:
        self.hub.store.state_set(self.STATE, self._all())

    def _sig(self, nonce: str, rec: dict[str, Any]) -> str:
        key = self._key_fn()
        if not key:
            raise TelegramError("chưa có khoá ký callback")
        msg = f"{nonce}|{rec['a']}|{rec['r']}|{rec['c']}|{rec['g']}".encode()
        return hmac.new(key.encode() if isinstance(key, str) else key, msg, hashlib.sha256).hexdigest()[:16]

    def prune(self) -> None:
        now = time.time()
        recs = self._all()
        dead = [n for n, r in recs.items() if float(r.get("exp") or 0) < now]
        for n in dead:
            recs.pop(n, None)
        if dead:
            self._save()

    def issue(self, buttons: list[tuple[str, str, str]], chat_id: Any, *, ttl: float) -> tuple[dict[str, Any], str]:
        """buttons = [(action, ref, nhãn)] → (reply_markup, group). Các nút cùng nhóm: bấm một là tiêu cả nhóm."""
        return self.issue_rows([buttons], chat_id, ttl=ttl)

    def issue_rows(self, rows: list[list[tuple[str, str, str]]], chat_id: Any, *, ttl: float) -> tuple[dict[str, Any], str]:
        """Như `issue` nhưng nhiều hàng nút (bàn phím câu hỏi). Mọi nút của các hàng cùng MỘT nhóm."""
        self.prune()
        group = "g" + _secrets.token_hex(6)
        kb = []
        for buttons in rows:
            row = []
            for action, ref, label in buttons:
                nonce = _secrets.token_urlsafe(12)
                rec = {"a": action, "r": ref, "c": str(chat_id), "g": group, "exp": time.time() + ttl}
                self._all()[nonce] = rec
                row.append({"text": label, "callback_data": f"v1.{nonce}.{self._sig(nonce, rec)}"})
            if row:
                kb.append(row)
        self._save()
        return {"inline_keyboard": kb}, group

    def consume(self, data: Any, chat_id: Any) -> tuple[dict[str, Any] | None, str]:
        """Kiểm + TIÊU nonce. Trả (rec, "ok") hoặc (None, lý do). Sai chat/chữ ký KHÔNG tiêu (không cho kẻ lạ huỷ nút thật)."""
        if not isinstance(data, str):
            return None, "malformed"
        parts = data.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            return None, "malformed"
        _, nonce, sig = parts
        recs = self._all()
        rec = recs.get(nonce)
        if rec is None:
            return None, "unknown_or_used"
        if str(chat_id) != rec.get("c"):
            return None, "wrong_chat"
        try:
            good = hmac.compare_digest(sig, self._sig(nonce, rec))
        except TelegramError:
            good = False
        if not good:
            return None, "bad_signature"
        group = rec.get("g")
        for n in [n for n, r in recs.items() if r.get("g") == group]:
            recs.pop(n, None)
        self._save()
        if float(rec.get("exp") or 0) < time.time():
            return None, "expired"
        return rec, "ok"

    def invalidate_ref(self, ref: str) -> int:
        recs = self._all()
        dead = [n for n, r in recs.items() if r.get("r") == ref]
        for n in dead:
            recs.pop(n, None)
        if dead:
            self._save()
        return len(dead)

    # tin chứa nút của một approval → gỡ nút khi approval được quyết ở kênh khác
    def add_message(self, ref: str, chat_id: Any, message_id: Any) -> None:
        m = self.hub.store.state_get(self.MSGS) or {}
        lst = m.setdefault(ref, [])
        lst.append([str(chat_id), message_id])
        if len(m) > 500:
            for k in list(m)[: len(m) - 500]:
                m.pop(k, None)
        self.hub.store.state_set(self.MSGS, m)

    def pop_messages(self, ref: str) -> list[list[Any]]:
        m = self.hub.store.state_get(self.MSGS) or {}
        out = m.pop(ref, None) or []
        if out:
            self.hub.store.state_set(self.MSGS, m)
        return out

    def count(self) -> int:
        return len(self._all())


# ============================================================================ notifier
class TelegramNotifier(QueuedNotifier):
    """Kênh Telegram trên luồng sự kiện chung. `bot` (chat/bot.py) cấp API, allowlist và kho nút."""

    channel = "telegram"

    def __init__(self, hub: "Hub", bot: Any) -> None:
        super().__init__(hub)
        self.bot = bot

    def target(self) -> dict[str, Any] | None:
        api = self.bot.api()
        chats = self.bot.notify_chats()
        if api is None or not chats:
            return None
        return {"api": api, "chats": sorted(chats)}

    def render(self, ev: HubEvent) -> dict[str, Any] | None:
        p = ev.payload or {}
        if ev.type == GOLDEN_SUGGESTION_EVENT:
            return {"golden_id": p.get("suggestion_id"), "done": set()} if p.get("suggestion_id") else None
        aid = p.get("request_id") if ev.type in APPROVAL_EVENTS else None
        heavy = False
        if aid:
            try:
                row = self.hub.approvals.get(aid)
                if row.get("status") not in ("open", "waiting_human"):
                    return None  # đã quyết trước khi kịp gửi
                heavy = is_heavy(row, self.cfg().get("confirm_classes") or [])
            except Exception:
                log.debug("telegram: không đọc được approval — xét lớp nặng theo payload", exc_info=True)
                heavy = bool(p.get("protected_resource_id")) or p.get("destructive_class") in set(self.cfg().get("confirm_classes") or [])
        if aid:
            return {"approval_id": aid, "kind": ev.type, "payload": dict(p), "done": set()}
        if ev.type == "auth.blocked" and hasattr(self.bot, "send_auth_blocked"):  # F1: chữ hub + nút Đăng nhập lại / Đổi tài khoản
            return {"auth_blocked": True, "account_required": p.get("account_required") is True, "approval_id": None, "done": set()}
        text = format_event(ev, heavy=heavy)
        if not text:
            return None
        # lô xoá hàng loạt đang GIỮ (cổng lane) → tin chữ như cũ + tin hệ thống RIÊNG có nút Cho xoá / Không xoá (chat/base.py)
        lane = self.bot.lane_root(p) if ev.type == "filehub.blocked" and hasattr(self.bot, "lane_root") else None
        return {"text": text, "approval_id": None, "lane_root": lane, "done": set()}

    async def _send(self, target: dict[str, Any], ev: HubEvent, msg: Any) -> dict[str, Any]:
        api: TelegramApi = target["api"]
        n = 0
        p = ev.payload or {}
        chats = self.bot.security_chats() if ev.type.startswith(("web.", "audit.")) else self.bot.route_chats(ev.run_id or p.get("run_id"), p.get("conversation_id"))
        dead = self.bot.unreachable() if hasattr(self.bot, "unreachable") else {}
        lost: list[str] = []
        fresh = 0  # chat MỚI phát hiện không tới được trong lượt này (chat đã biết thì không báo lại)
        for chat in chats:
            if chat in msg["done"]:
                continue
            if chat in dead:  # D5: chat đã biết là không tới được → bỏ, vẫn gửi chat còn sống
                msg["done"].add(chat)
                lost.append(chat)
                continue
            try:
                await self._send_one(api, chat, msg)
            except TelegramError as e:
                why = permanent_chat_error(e)
                if why is None:
                    raise  # lỗi tạm thời → QueuedNotifier thử lại (chat đã gửi được nằm trong `done`)
                if hasattr(self.bot, "mark_unreachable"):
                    self.bot.mark_unreachable(chat, why, str(e))
                msg["done"].add(chat)
                lost.append(chat)
                fresh += 1
                continue
            except _Resolved as r:
                return {"chats": n, "skipped": str(r)}
            if hasattr(self.bot, "mark_reachable"):
                self.bot.mark_reachable(chat)
            msg["done"].add(chat)
            n += 1
        if lost and n == 0 and fresh:
            # chỉ báo `notify.failed` khi VỪA phát hiện chat chết; mọi chat đã được đánh dấu từ trước → im lặng (đã hiện ở Cài đặt + doctor),
            # không thêm một cảnh báo + một event cho mỗi thông báo
            raise TelegramError(f"không chat nào nhận được ({len(lost)} chat không tới được: chưa /start bot hoặc đã chặn bot)", permanent=True)
        return {"chats": n, **({"unreachable": len(lost)} if lost else {})}

    async def _send_one(self, api: TelegramApi, chat: str, msg: dict[str, Any]) -> None:
        aid = msg.get("approval_id")
        if msg.get("golden_id"):
            s = self.hub.evals.golden.suggestion(msg["golden_id"])
            if s.get("status") != "open":
                raise _Resolved("resolved")
            await self.bot.send_golden_suggestion(api, chat, s)
        elif aid:
            row = self.hub.approvals.get(aid)
            if row.get("status") not in ("open", "waiting_human"):
                raise _Resolved("resolved")
            await self.bot.send_approval(api, chat, row, kind=msg["kind"], payload=msg.get("payload"))
        elif msg.get("auth_blocked"):
            await self.bot.send_auth_blocked(api, chat, account_required=bool(msg.get("account_required")))
        else:
            res = await api.call("sendMessage", {"chat_id": chat, "text": msg["text"], "disable_web_page_preview": True})
            if msg.get("lane_root"):
                mid = res.get("message_id") if isinstance(res, dict) else None
                await self.bot.send_lane_delete_buttons(api, chat, msg["lane_root"], reply_to=mid)


class _Resolved(Exception):
    """Approval/đề xuất golden đã được quyết trước khi kịp gửi tới chat này — dừng gửi (không phải lỗi)."""
