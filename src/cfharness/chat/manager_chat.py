"""Telegram ↔ điều phối viên (M7 — luồng MGR-UI). Gắn vào `TelegramBot` (`bot.manager`).

- Tin KHÔNG bắt đầu bằng `/` từ chat + người trong allowlist (WT-4, cổng `bot.call` → `Daemon.call_as`) →
  `manager.chat({channel: "telegram:<chat_id>", conversation_id?, text})`. Không có `conversation_id` = hội thoại MỚI
  (hợp đồng M7); bot nhớ hội thoại hiện tại của từng chat (`hub_state telegram.mgr_conv`).
- Reply vào một tin của điều phối viên → đúng hội thoại của tin đó (`telegram.mgr_msgmap`), kể cả hội thoại cũ.
  Reply vào tin kết quả `/run` vẫn là `run.continue` như trước (bot.py kiểm trước).
- `/moi` → quên hội thoại hiện tại; tin kế tiếp mở hội thoại mới.
- Chưa có điều phối viên (hoặc daemon chưa có `manager.*`) → trả hướng dẫn, không tạo gì.
- Trả lời (`manager.reply{kind: reply}`) và tin chủ động (`notify_owner` → `manager.reply{kind: notify}`) của hội thoại kênh
  `telegram:<chat_id>` (theo `payload.channel`) gửi trong
  KHUNG KẾT QUẢ AGENT (WT-8): dòng hệ thống in đậm do hub sinh, tiền tố cố định, rồi nội dung agent (markdown → HTML whitelist qua
  `chat/mdconv.py`, đã escape; `agent_render: pre` → TRỌN trong `<pre>` như cũ), KHÔNG BAO GIỜ kèm nút. Dài → chia theo khối
  markdown (`split_md`): `chat.long_reply: document` (mặc định, plan-reply-ux B4) → MỘT tin = khối đầu + gửi kèm bản đầy đủ thành tệp
  `.md`; `split` (cũ) → nhiều tin "i/n" (tối đa `MAX_CHUNKS`), quá nữa → cắt + tệp `.md`.
  Trước khi gửi: `sanitize_reply` gỡ dòng `[cfharness…`, dòng `NO_ACTION`, thẻ `<untrusted-data>` sót lại (P1-10).
- Tệp/ảnh người gửi (chat/media.py) → `manager.chat{images, files}`; dòng `[[file: <đường dẫn tương đối>]]` trong trả lời → gỡ khỏi
  chữ và gửi tệp thành document (chỉ tệp thường trong cwd hội thoại, không symlink, trong trần kích thước, không chứa secret).
- Run của điều phối viên kết thúc mà không có trả lời (lỗi, bị chặn, vượt ngân sách…) → báo ngắn (chữ của hub).
- P7: hook `bot.manager_run_started|finished` (mặc định rỗng — Telegram không đổi; Slack: tin tiến độ + nút Dừng, chat/slack/progress.py).
- Kênh không cho đăng gốc (`bot.root_post_ok`, Slack: kênh chung) → trả lời / tin chủ động của cuộc đi vào thread người đã nhắn
  gần nhất của cuộc đó (`mgr_convthread`; vd run tiếp tục sau khi daemon khởi động lại); không có thread → DM. `notify_owner` từ
  heartbeat (hội thoại chỉ đoán, `conversation_guessed`) → luôn DM, không chen vào thread của việc khác.
- Lệnh trực tiếp `@agent <việc>` / `@team:<team> <việc>` (docs/dev-notes/plan-mention-direct.md PR4): chữ người qua `bot.direct_text`
  (Telegram nhóm: bỏ `@tênbot` đầu tin; Slack: `>>agent` → `@agent`) rồi `manager.chat` như mọi tin — daemon phân tích. Đích không khớp
  (`Conflict` + `data.candidates`) → chữ lỗi của hub + danh sách id đánh số (id kiểm `agents.ID_RE`) + nút SỐ (WT-8); bấm = gửi lại ĐÚNG
  yêu cầu cũ cho đích đã chọn trong cùng hội thoại (yêu cầu giữ ở `hub_state <NAME>.mgr_directpick`, có hạn + trần cỡ; nonce một lần).
  Tin kết quả `manager.reply{direct: true}` của đích agent → nhớ `<NAME>.mgr_directmap` (tin → hội thoại + agent); trả lời vào tin đó
  → `@<agent> <chữ>` cùng hội thoại (lõi tiếp phiên agent). Đích team → như tin điều phối viên (về điều phối viên).
- Trả lời đúng `SILENT` (Slack: tin nói tiếp không tag — điều phối viên thấy tin không dành cho mình) → không đăng gì, hook nhận
  `outcome="silent"` (Slack xoá tin tiến độ).
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from typing import TYPE_CHECKING, Any

from ..events import TERMINAL_RUN_EVENTS, HubEvent
from ..notify.base import clip
from ..notify.telegram import CHUNK, MAX_CHUNKS, esc, split_chunks

if TYPE_CHECKING:
    from .base import ChatBot

log = logging.getLogger("cfharness.chat.telegram.manager")

_GUIDE = (
    "Chưa có điều phối viên — tin nhắn thường ({plain}) sẽ được chuyển cho điều phối viên khi người quản trị chỉ định một agent:\n"
    "• trên máy: cfharness manager set <agent>\n"
    "• hoặc trên web: trang Điều phối → Chỉ định\n"
    "Trong lúc chờ vẫn dùng được: {run} <agent> <yêu cầu>, {status}, {help}."
)
SILENT = "<<im-lang>>"
_UNAVAILABLE = "Hub này chưa có chức năng điều phối viên (cần cập nhật cfharness). Dùng {run} <agent> <yêu cầu> hoặc {help}."


def guide_text(bot: "ChatBot") -> str:
    """Hướng dẫn khi chưa có điều phối viên — lệnh/lời dẫn theo nền tảng của `bot` (Telegram: đúng bằng `GUIDE`)."""
    return _GUIDE.format(plain=bot.plain_hint(), run=bot.cmd("run"), status=bot.cmd("status"), help=bot.cmd("help"))


def unavailable_text(bot: "ChatBot") -> str:
    return _UNAVAILABLE.format(run=bot.cmd("run"), help=bot.cmd("help"))


GUIDE = _GUIDE.format(plain="không phải lệnh /", run="/run", status="/status", help="/help")  # chữ Telegram (test import)
UNAVAILABLE = _UNAVAILABLE.format(run="/run", help="/help")
NO_REPLY_WAIT_S = 3.0
DIRECT_PICK_MAX = 50  # yêu cầu `@` đang chờ người chọn đích (mỗi lần gợi ý một mục)
DIRECT_BODY_MAX = 8000  # yêu cầu dài hơn → không giữ để gửi lại (chỉ hiện gợi ý, người gõ lại)
DIRECT_PICK_TTL_S = 3600.0
DIRECT_MAP_CAP = 500
_INSERT_RE = re.compile(r"^@(?:(agent|team):)?([a-z0-9][a-z0-9_-]{0,62})\s?$")
TYPING_EVERY_S = 4.0  # Telegram tự tắt "đang gõ…" sau ~5 s
TYPING_MAX_S = 1800.0  # plan-reply-ux D7: lượt dài (đọc tệp, giao việc, chờ tool) vẫn thấy "đang gõ…" — trước đây tắt sau 3 phút
TYPING_FAIL_MAX = 3  # lỗi gửi LIÊN TIẾP (mạng chập chờn) trước khi bỏ nhắc — một lỗi lẻ không tắt hẳn "đang gõ…"


# P1-10: dấu vết nội bộ lọt vào trả lời (tiêu đề hub `[cfharness …]`, tín hiệu nhịp NO_ACTION, thẻ bọc dữ liệu không tin cậy) —
# không phải chữ cho người. Regex tối giản như `web/present._HUB_HEAD` nhưng gỡ cả dòng.
_HUB_LINE = re.compile(r"^[ \t]*\[cfharness[^\]\n]*\].*(?:\n|$)", re.M)
_NO_ACTION_LINE = re.compile(r"^[ \t]*`?NO_ACTION`?[ \t.]*(?:\n|$)", re.M)
_UNTRUSTED_TAG = re.compile(r"</?untrusted-data\b[^>\n]*>", re.I)


def sanitize_reply(text: str) -> str:
    """Gỡ dòng bắt đầu bằng `[cfharness`, dòng chỉ có `NO_ACTION`, thẻ `<untrusted-data…>`/`</untrusted-data>` còn sót."""
    s = _UNTRUSTED_TAG.sub("", str(text or ""))
    s = _HUB_LINE.sub("", s)
    s = _NO_ACTION_LINE.sub("", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


class ManagerChat:
    def __init__(self, bot: "ChatBot") -> None:
        self.bot = bot
        n = bot.NAME
        self.CONV = f"{n}.mgr_conv"          # chat_id → conversation_id hiện tại
        self.MSGMAP = f"{n}.mgr_msgmap"      # "chat:message_id" → conversation_id (tin của điều phối viên + tin người đã gửi)
        self.RUNS = f"{n}.mgr_runs"          # run_id → {chat, conv, reply_to}
        self.CONVCHAT = f"{n}.mgr_convchat"  # conversation_id → chat_id
        self.CONVTHREAD = f"{n}.mgr_convthread"  # conversation_id → tin người nhắn gần nhất (thread để trả lời khi run mất reply_to)
        self.DIRECT = f"{n}.mgr_directmap"   # "chat:message_id" (tin kết quả lệnh @agent) → {conv, target}
        self.PICK = f"{n}.mgr_directpick"    # id ngẫu nhiên → yêu cầu @ chờ chọn đích {chat, conv, body, cands, exp}
        self.hub = bot.hub
        self.sent_replies = 0
        self._typing_on: set[str] = set()  # lượt đang có vòng "đang gõ…" (không chạy hai vòng cho một lượt)

    # ------------------------------------------------------------------ trạng thái nhỏ (hub_state)
    def _st(self, key: str) -> dict[str, Any]:
        return self.bot._state(key)

    def _put(self, key: str, k: str, v: Any, cap: int = 500) -> None:
        m = self._st(key)
        if v is None:
            m.pop(k, None)
        else:
            m[k] = v
        if len(m) > cap:
            for old in list(m)[: len(m) - cap]:
                m.pop(old, None)
        self.hub.store.state_set(key, m)

    def conv_of_message(self, chat_id: Any, message_id: Any) -> str | None:
        return self._st(self.MSGMAP).get(f"{chat_id}:{message_id}")

    def current(self, chat_id: Any) -> str | None:
        return self._st(self.CONV).get(str(chat_id))

    # ------------------------------------------------------------------ lệnh trực tiếp @agent / @team (PR4)
    def is_direct(self, text: Any) -> bool:
        """Chữ người (sau `bot.direct_text`) là lệnh `@…` ở đầu tin."""
        from ..manager.direct import parse

        return parse(self.bot.direct_text(str(text or ""))) is not None

    def direct_of_message(self, chat_id: Any, message_id: Any) -> dict[str, Any] | None:
        d = self._st(self.DIRECT).get(f"{chat_id}:{message_id}")
        return d if isinstance(d, dict) and d.get("conv") and d.get("target") else None

    def route_reply(self, chat_id: Any, message_id: Any, text: str) -> tuple[str, str] | None:
        """Trả lời vào một tin của bot → (hội thoại, chữ gửi `manager.chat`) hoặc None (tin không thuộc điều phối viên). Tin kết quả lệnh
        `@agent` → `@<agent> <chữ>` (nói tiếp với agent đó); người tự gõ `@…`/`\\@…` → giữ nguyên. Tin khác của điều phối viên → chữ gốc."""
        d = self.direct_of_message(chat_id, message_id)
        if d is not None:
            from ..agents import ID_RE
            from ..manager.direct import is_escaped

            t = self.bot.direct_text(text)
            if self.is_direct(t) or is_escaped(t) or not ID_RE.match(str(d["target"])):
                return str(d["conv"]), t
            return str(d["conv"]), f"@{d['target']} {t.strip()}"
        conv = self.conv_of_message(chat_id, message_id)
        return (conv, text) if conv else None

    def _prune_picks(self) -> dict[str, Any]:
        m = self._st(self.PICK)
        now = time.time()
        for k in [k for k, v in m.items() if not isinstance(v, dict) or float(v.get("exp") or 0) < now]:
            m.pop(k, None)
        return m

    async def _direct_candidates(self, chat_id: str, text: str, conv: str | None, err: Exception, api: Any) -> bool:
        """`manager.chat` từ chối lệnh `@` vì đích không khớp / trùng (Conflict + `data.candidates`) → chữ lỗi của hub + danh sách id + nút
        số. Không có gợi ý hợp lệ → False (bên gọi chỉ báo lỗi)."""
        from ..agents import ID_RE
        from ..manager.direct import parse

        data = getattr(err, "data", None) or {}
        m = parse(text)
        cands: list[str] = []
        raw_cands = data.get("candidates") if isinstance(data, dict) else None
        for c in (raw_cands if isinstance(raw_cands, list) else [])[:10]:
            ins = str(c.get("insert") or "") if isinstance(c, dict) else ""
            mm = _INSERT_RE.match(ins)
            if mm and ID_RE.match(mm.group(2)) and ins.strip() not in cands:
                cands.append(ins.strip())
        if m is None or not cands:
            return False
        lines = [f"Không giao được: {clip(err, 400)}", "", "Chọn đích (bấm số để gửi lại đúng yêu cầu này):"]
        lines += [f"{i}. {c}" for i, c in enumerate(cands, 1)]
        markup = None
        if m.text and len(m.text) <= DIRECT_BODY_MAX:
            ttl = min(float(self.bot._ttl()), DIRECT_PICK_TTL_S)
            pid = secrets.token_hex(6)
            picks = self._prune_picks()
            picks[pid] = {"chat": str(chat_id), "conv": conv, "body": m.text, "cands": cands, "exp": time.time() + ttl}
            while len(picks) > DIRECT_PICK_MAX:
                picks.pop(next(iter(picks)), None)
            self.hub.store.state_set(self.PICK, picks)
            btns = [("md", f"{pid}:{i}", str(i)) for i in range(1, len(cands) + 1)]
            markup, _ = self.bot.callbacks.issue_rows([btns[i: i + 5] for i in range(0, len(btns), 5)], chat_id, ttl=ttl)
        else:
            lines[2] = "Gõ lại lệnh với một đích dưới đây:"
        await self.bot._send(api, chat_id, "\n".join(lines), markup)
        return True

    async def on_direct_pick(self, cid: str, ref: str, mid: Any, api: Any) -> str:
        """Nút số của danh sách gợi ý (nonce đã tiêu cả nhóm) → gửi lại yêu cầu cũ cho đích đã chọn, cùng hội thoại."""
        pid, _, idx = str(ref).partition(":")
        picks = self._prune_picks()
        rec = picks.pop(pid, None)
        self.hub.store.state_set(self.PICK, picks)
        if not isinstance(rec, dict) or str(rec.get("chat")) != str(cid):
            return "Gợi ý đã hết hạn — gõ lại lệnh."
        cands = list(rec.get("cands") or [])
        try:
            ins = str(cands[int(idx) - 1])
        except (ValueError, IndexError):
            return "Nút không hợp lệ."
        if not _INSERT_RE.match(ins):
            return "Nút không hợp lệ."
        label = ins.lstrip("@")
        await self.bot._edit(api, cid, mid, f"→ <b>Gửi lại cho {esc(label)}</b>", None)
        await self.handle_text(cid, f"{ins} {rec.get('body') or ''}", api, conv=rec.get("conv") or None, raw=True)
        return f"Đã gửi lại cho {label}."

    # ------------------------------------------------------------------ từ người → điều phối viên
    async def handle_text(self, chat_id: str, text: str, api: Any, *, message_id: Any = None, conv: str | None = None,
                          images: list[dict[str, str]] | None = None, files: list[dict[str, str]] | None = None,
                          raw: bool = False) -> None:
        """`images`/`files` = `[{name, data_b64}]` (chat/media.py đã tải + kiểm sơ bộ; daemon kiểm lại ở `manager.chat`).
        `raw`: chữ đã ở dạng hub (không qua `bot.direct_text` lần nữa)."""
        from ..manager.direct import parse
        from .base import ChatError

        if not raw:
            text = self.bot.direct_text(text)

        try:
            g = await self.bot.call(chat_id, "manager.get")
        except ChatError as e:
            msg = str(e)
            await self.bot._send(api, chat_id, unavailable_text(self.bot) if "không có method" in msg else f"Lỗi: {clip(msg, 300)}")
            return
        if not (g or {}).get("agent_id"):
            await self.bot._send(api, chat_id, guide_text(self.bot))
            return
        conv = conv or self.current(chat_id)
        params: dict[str, Any] = {"channel": self.bot.channel_of(chat_id), "text": text}
        if images:
            params["images"] = images
        if files:
            params["files"] = files
        if conv:
            params["conversation_id"] = conv
        try:
            r = await self.bot.call(chat_id, "manager.chat", params)
        except ChatError as e:
            direct = parse(text) is not None and not images and not files
            if direct and await self._direct_candidates(chat_id, text, conv, e, api):
                return
            await self.bot._send(api, chat_id, f"{'Không giao được' if direct else 'Không gửi được cho điều phối viên'}: {clip(e, 400)}")
            return
        new_conv = (r or {}).get("conversation_id") or conv
        # lệnh trực tiếp: `run_id` là run của AGENT đích (không phải lượt điều phối viên) — kết quả về qua `manager.reply{direct}`
        run_id = None if (r or {}).get("direct") else (r or {}).get("run_id")
        if new_conv:
            self._put(self.CONV, str(chat_id), new_conv)
            self._put(self.CONVCHAT, new_conv, str(chat_id))
            if message_id is not None:
                self._put(self.MSGMAP, f"{chat_id}:{message_id}", new_conv)
                self._put(self.CONVTHREAD, new_conv, message_id)
        if run_id:
            self._put(self.RUNS, run_id, {"chat": str(chat_id), "conv": new_conv, "reply_to": message_id}, cap=200)
            await self.bot.manager_run_started(api, chat_id, run_id, reply_to=message_id)  # P7 Slack: tin tiến độ (Telegram: không làm gì)
            self.bot._spawn(self._typing(chat_id, run_id, api, reply_to=message_id))

    async def _typing(self, chat_id: str, run_id: str, api: Any, *, reply_to: Any = None) -> None:
        """T-D: "đang gõ…" lặp mỗi `TYPING_EVERY_S` tới khi điều phối viên trả lời (RUNS bị gỡ) hoặc quá `TYPING_MAX_S`.
        Nền tảng tự đặt nhịp (`bot.TYPING_EVERY_S`/`TYPING_MAX_S`; Slack: trạng thái sống 2 phút → 90 s)."""
        if run_id in self._typing_on:
            return
        self._typing_on.add(run_id)
        every = float(getattr(self.bot, "TYPING_EVERY_S", None) or TYPING_EVERY_S)
        limit = float(getattr(self.bot, "TYPING_MAX_S", None) or TYPING_MAX_S)
        t0 = asyncio.get_running_loop().time()
        fails = 0
        try:
            while run_id in self._st(self.RUNS) and asyncio.get_running_loop().time() - t0 < limit and self._turn_live(run_id):
                try:  # không bắt buộc (không phải mọi Bot API giả/thật đều có)
                    await self.bot.typing(api, chat_id, reply_to=reply_to)
                    fails = 0
                except Exception:  # best-effort: typing không bắt buộc; lỗi lẻ (mạng) → thử lại nhịp sau, lỗi liên tiếp → bỏ
                    fails += 1
                    if fails >= TYPING_FAIL_MAX:
                        return
                await asyncio.sleep(every)
        finally:
            self._typing_on.discard(run_id)

    def _tracked_root(self, run_id: str) -> str | None:
        """Lượt điều phối viên do chat này khởi tạo (khoá RUNS) mà `run_id` là chính nó hoặc run tiếp nối của nó (theo `parent_run_id`)."""
        runs = self._st(self.RUNS)
        rid: str | None = run_id
        for _ in range(6):
            if not rid:
                return None
            if rid in runs:
                return rid
            rid = (self.hub.store.get_run(rid) or {}).get("parent_run_id")
        return None

    def _typing_resume(self, run_id: str) -> None:
        """followups F3: người duyệt giữa lượt → run tiếp nối chạy → bật lại "đang gõ…" (vòng cũ đã dừng khi lượt chờ duyệt)."""
        root = self._tracked_root(run_id)
        meta = self._st(self.RUNS).get(root) if root else None
        api = self.bot.api() if meta else None
        if root and meta and api is not None and meta.get("chat"):
            self.bot._spawn(self._typing(str(meta["chat"]), root, api, reply_to=meta.get("reply_to")))

    def _turn_live(self, run_id: str) -> bool:
        """Lượt điều phối viên còn đang làm (queued/running, kể cả run tiếp nối sau duyệt). Dừng chờ duyệt / đã kết thúc → thôi
        "đang gõ…" (không giả vờ đang trả lời). Không thấy run (bot test, DB chưa ghi) → coi như còn."""
        rid: str | None = run_id
        for _ in range(5):
            run = self.hub.store.get_run(rid) if rid else None
            if run is None:
                return True
            st = run.get("status")
            if st in ("queued", "running"):
                return True
            if st == "resumed" and run.get("continued_in_run_id"):
                rid = run["continued_in_run_id"]
                continue
            return False
        return False

    async def new_conversation(self, chat_id: str, api: Any) -> str:
        had = self.current(chat_id)
        self._put(self.CONV, str(chat_id), None)
        return ("Đã mở cuộc trò chuyện MỚI với điều phối viên — tin tiếp theo bắt đầu ngữ cảnh mới."
                + (f" (Cuộc cũ vẫn tiếp tục được nếu bạn {self.bot.reply_into('tin cũ của điều phối viên')}.)" if had else ""))

    # ------------------------------------------------------------------ từ điều phối viên → người
    def on_event(self, ev: HubEvent) -> None:
        t = ev.type
        if t == "manager.reply":
            p = ev.payload or {}
            run = p.get("run_id") or ev.run_id
            notify = p.get("kind") == "notify" or bool(p.get("notify"))
            meta = self._st(self.RUNS).get(run or "") or {}
            chat = self._chat_of(p) if p.get("channel") else (meta.get("chat") or self._chat_of(p))
            if chat is None:
                if notify and not p.get("channel"):  # notify_owner khi chưa có hội thoại nào của người → mọi chat nhận thông báo
                    for c in sorted(self.bot.broadcast_chats()):
                        self.bot._spawn(self._deliver(c, None, None, str(p.get("text") or ""), notify=True, agent=ev.agent_id,
                                                      truncated=bool(p.get("truncated"))))
                return  # hội thoại của kênh khác (web/cli/heartbeat)
            conv = p.get("conversation_id") or meta.get("conv")
            root_sched = self.bot.schedule_root_ok(chat, p)  # kết quả lịch → tin mới ở kênh (người bật channel_root_posts)
            reply_to = None if notify or root_sched else meta.get("reply_to")
            if reply_to is None and not root_sched and not self.bot.root_post_ok(chat):
                # run tiếp tục / notify_owner của chính cuộc → thread của cuộc. Hội thoại chỉ là ĐOÁN (notify_owner từ heartbeat
                # rơi vào "cuộc người hoạt động gần nhất") → không chen vào thread của việc khác, gửi DM.
                guessed = notify and bool(p.get("conversation_guessed"))
                reply_to = self._st(self.CONVTHREAD).get(conv) if conv and not guessed else None
                if reply_to is None:  # không biết thread nào → DM, KHÔNG đăng lên gốc kênh chung
                    if run and not notify:
                        self._put(self.RUNS, run, None, cap=200)
                    for c in sorted(self.bot.broadcast_chats()):
                        self.bot._spawn(self._deliver(c, None, None, str(p.get("text") or ""), notify=True, agent=ev.agent_id,
                                                      failed=p.get("ok") is False, truncated=bool(p.get("truncated"))))
                    return
            self.bot._spawn(self._deliver(chat, conv, None if notify else run, str(p.get("text") or "") + self._fail_hint(p), notify=notify,
                                          reply_to=reply_to, agent=ev.agent_id, failed=p.get("ok") is False, root_ok=root_sched,
                                          truncated=bool(p.get("truncated")), direct=self._direct_target(p)))
        elif t in TERMINAL_RUN_EVENTS and ev.source == "hub" and ev.run_id and ev.run_id in self._st(self.RUNS):
            self.bot._spawn(self._no_reply(ev.run_id, t))
        elif t == "run.resumed" and ev.run_id:
            self._typing_resume(ev.run_id)

    def _fail_hint(self, p: dict[str, Any]) -> str:
        """Lượt điều phối viên hỏng vì hạn mức / đăng nhập (manager/turn_errors.py) → thêm lối tắt của kênh: lệnh xem + đổi tài khoản."""
        cls = p.get("fail_class") if p.get("ok") is False else None
        if cls == "rate_limit":
            return f"\nĐổi tài khoản ngay trong chat: {self.bot.cmd('taikhoan')}."
        if cls == "auth":
            return f"\nXem tài khoản Claude: {self.bot.cmd('taikhoan')}."
        return ""

    @staticmethod
    def _direct_target(p: dict[str, Any]) -> str | None:
        """Tin hub của lệnh `@agent` (`manager.reply{direct: true, target_kind: agent}`) → id agent đích (đã kiểm), khác → None."""
        from ..agents import ID_RE
        from ..manager.direct import NOTIFY_KINDS

        if not p.get("direct") or p.get("target_kind") != "agent" or p.get("notify_kind") not in NOTIFY_KINDS:
            return None
        t = str(p.get("target") or "")
        return t if ID_RE.match(t) else None

    def _chat_of(self, p: dict[str, Any]) -> str | None:
        ch = str(p.get("channel") or "")
        if ch.startswith(f"{self.bot.NAME}:"):
            return ch.split(":", 1)[1] or None
        conv = p.get("conversation_id")
        return self._st(self.CONVCHAT).get(conv) if conv else None

    def format_reply(self, text: str, *, agent: str | None, notify: bool = False, failed: bool = False, chat: Any = None,
                     truncated: bool = False) -> list[str]:
        """Khung kết quả agent (WT-8): dòng hệ thống (chữ của hub) + nội dung agent trong khung của kênh (`bot.agent_frame`). Không nút."""
        return self.render_reply(text, agent=agent, notify=notify, failed=failed, chat=chat, truncated=truncated)[0]

    def long_reply_mode(self) -> str:
        """`chat.long_reply` (plan-reply-ux B4): `document` (mặc định) | `split` (hành vi cũ). Giá trị lạ / cấu hình hỏng → `document`."""
        try:
            v = self.hub.config.get("chat.long_reply")
        except Exception:  # best-effort: cấu hình hỏng/thiếu nhánh → mặc định (chỉ là hình thức hiển thị)
            v = None
        return "split" if v == "split" else "document"

    def render_reply(self, text: str, *, agent: str | None, notify: bool = False, failed: bool = False, chat: Any = None,
                     truncated: bool = False, direct: str | None = None) -> tuple[list[str], bool]:
        """→ (các tin, có bị cắt bớt không — bên gọi gửi kèm bản đầy đủ thành tệp `.md`). Markdown (mặc định): chia theo khối
        (`mdconv.split_md`, đo SAU khi render) — không cắt giữa từ/khối mã; `agent_render: pre` → cắt cứng `CHUNK` ký tự trong `<pre>` như cũ.
        `chat.long_reply: document` (mặc định, B4 plan-reply-ux) → chỉ khối đầu (MỘT tin) + tệp; `split` → tối đa `MAX_CHUNKS` tin "i/n"."""
        from ..notify.telegram import visible
        from ..redact import redact_str
        body = visible(redact_str(text or "")) or "(không có nội dung)"
        if self.bot.reply_markdown():
            from .mdconv import split_md

            chunks = split_md(body, CHUNK, self.bot.agent_measure)
        else:
            chunks = split_chunks(body, CHUNK)
        limit = 1 if self.long_reply_mode() == "document" else MAX_CHUNKS  # B4: document = MỘT tin + tệp .md đầy đủ
        cut = len(chunks) > limit
        chunks = chunks[:limit]
        title = "📣 Điều phối viên báo" if notify else ("⚠️ Điều phối viên chưa trả lời được (lỗi)" if failed else "💬 Điều phối viên")
        if direct:  # tin hub của lệnh @agent (id đã kiểm ID_RE)
            title = f"📣 Lệnh trực tiếp → {direct}"
        out = []
        for i, ch in enumerate(chunks):
            part = f" ({i + 1}/{len(chunks)})" if len(chunks) > 1 else ""
            tail: list[str] = []
            if i == len(chunks) - 1:
                if cut:
                    tail.append("…(đã cắt — đầy đủ ở tệp .md đính kèm, hoặc xem trên web, trang Điều phối)")
                elif truncated:
                    tail.append("…(trả lời quá dài, hub đã cắt bớt — xem đầy đủ trên web, trang Điều phối)")
                tail.append("↩ " + esc(self.bot.reply_hint(f"nói tiếp với {direct}") if direct else self.bot.continue_hint(chat)))
            out.append(self.bot.agent_frame(f"<b>{esc(title)}{part}</b>", ch, tail))
        return out, cut

    async def _deliver(self, chat: Any, conv: str | None, run_id: str | None, text: str, *, notify: bool = False, reply_to: Any = None,
                       agent: str | None = None, failed: bool = False, root_ok: bool = False, truncated: bool = False,
                       direct: str | None = None) -> None:
        """`root_ok`: được đăng lên gốc kênh dù `bot.root_post_ok` sai (chỉ kết quả lịch đã qua `bot.schedule_root_ok`). Kênh không
        cho đăng gốc (Slack kênh chung) → MỌI phần của trả lời + báo lỗi + tệp `[[file:]]` ở cùng thread `reply_to`."""
        from .base import _ROOT_POST, thread_scope

        thread_scope(chat, reply_to)  # chạy từ listener bus — không thừa hưởng thread của việc khác qua context đã chép
        _ROOT_POST.set(bool(root_ok))
        keep_thread = not self.bot.root_post_ok(chat)  # Telegram / Slack DM: chỉ phần đầu trả lời tin người (như cũ)
        silent = not notify and not failed and text.strip().strip("`").strip() == SILENT
        if not silent:
            text = sanitize_reply(text)
        first_reply_to = reply_to
        if run_id:
            self._put(self.RUNS, run_id, None, cap=200)
        outcome = "silent" if silent else ("failed" if failed else "completed")

        async def finish(sent: bool) -> None:
            # tin tiến độ / icon ✅ CHỈ sau khi trả lời đã tới người (gửi lỗi hết → ❌, không giả "xong")
            if run_id:
                await self.bot.manager_run_finished(run_id, chat=chat, reply_to=first_reply_to, outcome=outcome if sent else "failed")

        if silent:
            await finish(True)
            return
        api = self.bot.api()
        if api is None or str(chat) not in self.bot.notify_chats():
            await finish(True)
            return
        from .media import extract_file_markers

        text, wanted = extract_file_markers(text)  # "deliverable mode": dòng `[[file: …]]` → gửi tệp sau phần chữ
        if wanted and not text.strip():
            text = "(gửi tệp kèm theo bên dưới)"
        sent = False
        msgs, overflow = self.render_reply(text, agent=agent, notify=notify, failed=failed, chat=chat, truncated=truncated,
                                           direct=direct)
        for msg in msgs:
            try:
                res = await self.bot._send(api, chat, msg, html=True, reply_to=reply_to)
            except Exception as e:  # best-effort: đã log (lỗi đã gỡ token); không exc_info vì traceback có thể mang URL chứa token
                log.warning("không gửi được trả lời của điều phối viên: %s", clip(e))
                await finish(sent)
                return
            sent = True
            if not keep_thread:
                reply_to = None
            if conv and res.get("message_id") is not None:
                self._put(self.MSGMAP, f"{chat}:{res['message_id']}", conv)
                if direct:  # trả lời vào tin kết quả lệnh @agent → nói tiếp với agent đó (route_reply)
                    self._put(self.DIRECT, f"{chat}:{res['message_id']}", {"conv": conv, "target": direct}, cap=DIRECT_MAP_CAP)
        await finish(True)
        if conv:
            self._put(self.CONVCHAT, conv, str(chat))
        if overflow:  # dài hơn MỘT tin (document) / MAX_CHUNKS tin (split) → kèm bản đầy đủ thành tệp .md (đã che secret)
            from ..notify.telegram import visible
            from ..redact import redact_str

            try:
                await self.bot.send_document(api, chat, f"dieu-phoi-{run_id or conv or 'tra-loi'}.md",
                                             visible(redact_str(text)).encode("utf-8"),
                                             "Trả lời đầy đủ của điều phối viên (do agent viết)", mime="text/markdown")
            except Exception as e:  # best-effort: đã log (lỗi đã gỡ token); không exc_info vì traceback có thể mang URL chứa token
                log.warning("không gửi được tệp trả lời đầy đủ: %s", clip(e))
        if wanted:
            try:
                await self.bot.media.deliver_files(api, chat, conv, wanted)
            except Exception as e:  # best-effort: đã log (lỗi đã gỡ token); không exc_info vì traceback có thể mang URL chứa token
                log.warning("không gửi được tệp của điều phối viên: %s", clip(e))
        self.sent_replies += 1

    async def _no_reply(self, run_id: str, etype: str) -> None:
        await asyncio.sleep(NO_REPLY_WAIT_S)  # `manager.reply` có thể tới ngay sau event kết thúc run
        meta = self._st(self.RUNS).get(run_id)
        if not meta:
            return  # đã trả lời
        run = self.hub.store.get_run(run_id) or {}
        outcome = run.get("outcome") or run.get("status")
        if etype == "run.waiting_human" or outcome == "waiting_human":
            text = f"⏸ Điều phối viên đang chờ bạn duyệt một thao tác — gõ {self.bot.cmd('approvals')}."
        elif outcome in ("resumed", "interrupted"):
            return
        else:
            from .base import OUTCOME_VI

            self._put(self.RUNS, run_id, None, cap=200)
            await self.bot.manager_run_finished(run_id, chat=meta.get("chat"), reply_to=meta.get("reply_to"), outcome=str(outcome))
            if outcome == "completed":
                return  # xong mà không có trả lời: CORE không phát reply (vd chỉ làm việc nền) — không làm phiền
            text = f"⚠️ Điều phối viên chưa trả lời được ({OUTCOME_VI.get(str(outcome), str(outcome))}). Thử gửi lại, hoặc xem chi tiết trên web."
        api = self.bot.api()
        if api is not None and str(meta.get("chat")) in self.bot.notify_chats():
            from .base import thread_scope

            thread_scope(meta.get("chat"), meta.get("reply_to"))
            try:
                await self.bot._send(api, meta["chat"], text, reply_to=meta.get("reply_to"))
            except Exception as e:  # best-effort: đã log (lỗi đã gỡ token); không exc_info vì traceback có thể mang URL chứa token
                log.warning("không gửi được báo lỗi điều phối viên: %s", clip(e))
