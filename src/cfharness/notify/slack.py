"""Thông báo Slack (FR-SG-09, Q-16).

- Gửi khi: `approval.open`, `approval.waiting_human`, `approval.reminder`, `guard.blocked`, `run.repeated_failure`,
  `learning.rolled_back`, `learning.digest` (M4-B, digest 08:00), `golden.suggested` khi L3 hoãn vì thiếu golden task
  (M4-B, Q-23) (lọc theo `notify.slack.events`).
- Cấu hình `notify.slack`: `webhook_secret` (tên secret chứa Incoming Webhook URL, mặc định `SLACK_WEBHOOK_URL`) hoặc
  `bot_token_secret` (mặc định `SLACK_BOT_TOKEN`) + `channel`. `webhook_url` đặt thẳng trong config chỉ để thử.
  Chưa có URL/token → tắt êm (không lỗi, không event).
- Nội dung: agent, run, thao tác ĐÃ CHE (tool MCP chỉ tên — không đưa dữ liệu MCP nội bộ/secret), lý do phân loại,
  lệnh duyệt `cfharness approve <id>`.
- Gửi lỗi → log + event `notify.failed` + thử lại có backoff (`backoff_base_s` × 2^n, tối đa `max_attempts`);
  request vẫn chờ, không ảnh hưởng run.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.error
import urllib.request
from typing import Any

from ..events import HubEvent
from ..redact import redact_str
from .base import QueuedNotifier, clip as _clip

log = logging.getLogger("cfharness.notify")


def format_message(ev: HubEvent) -> str | None:
    """Tin ngắn cho người đọc nhanh: AI — CẦN GÌ — LÀM GÌ. Không id run/luật; lệnh CLI chỉ khi đó là cách duy nhất để xử lý
    (kênh một chiều: webhook Slack). Telegram dùng lại qua `to_plain` (bỏ `*`, `` ` ``)."""
    if ev.type.startswith("web."):  # vào/ra web + thiết bị tin cậy — chỉ metadata đã lọc (web_events.py)
        from ..web_events import format_text as _web_text

        return _web_text(ev)
    p = ev.payload or {}
    agent = ev.agent_id or "agent"
    rid = p.get("request_id")
    op = f"\nThao tác: `{_clip(p.get('preview'))}`" if p.get("preview") else ""
    why = f"\nVì sao hỏi: {_clip(p.get('reason'), 200)}" if p.get("reason") else ""
    act = f"\nDuyệt: `cfharness approve {rid}` · Từ chối: `cfharness deny {rid}`"
    if ev.type == "approval.open":
        return f"⏸ *{agent}* cần bạn duyệt một thao tác{op}{why}{act}"
    if ev.type == "approval.waiting_human":
        return f"⏸ *{agent}* đã tạm dừng, vẫn chờ bạn duyệt (hub không tự từ chối){op}{act}"
    if ev.type == "approval.escalated":
        note = f"\nGhi chú của điều phối viên: {_clip(p.get('note'), 200)}" if p.get("note") else ""
        return f"⬆️ Điều phối viên chuyển cho bạn: *{agent}* cần duyệt{op}{why}{note}{act}"
    if ev.type == "approval.reminder":
        mins = int(float(p.get("wait_s") or 0) // 60)
        return f"🔔 Nhắc lần {p.get('reminder_count')}: *{agent}* chờ bạn duyệt đã {mins} phút{op}{act}"
    if ev.type == "guard.blocked":
        return f"⛔ Đã chặn *{agent}*: {_clip(p.get('detail') or p.get('reason'), 200)}{op}"
    if ev.type == "guard.env_tamper":
        files = (p.get("added") or []) + (p.get("changed") or [])
        return (f"🚨 Có tệp chạy-khi-khởi-động lạ trong môi trường Python của hub: `{_clip(', '.join(files), 400)}`\n"
                "Nếu do bạn cài gói: `cfharness guard integrity accept`")
    if ev.type == "guard.tamper_detected":
        what = p.get("target")
        files = (p.get("changed") or []) + [m.get("path") for m in (p.get("moved") or []) if isinstance(m, dict)] + (p.get("keys") or [])
        done = "đã khôi phục bản chuẩn" if (p.get("restored") or p.get("moved")) else "cần bạn kiểm tra"
        return (f"🚨 `{what}` bị sửa ngoài hub — {done}: `{_clip(', '.join(str(f) for f in files if f) or str(p), 300)}`\n"
                "Nếu chính bạn sửa: `cfharness guard integrity accept`")
    if ev.type == "audit.tamper_detected":  # L4 (audit_chain.py): payload chỉ id + mã lý do — lọc lại kiểu trước khi in
        parts = []
        if isinstance(p.get("break_id"), int):
            parts.append(f"chuỗi băm gãy ở dòng #{p['break_id']} ({_clip(p.get('reason'), 20)})")
        for a in (p.get("anchors") or [])[:3]:
            if isinstance(a, dict) and isinstance(a.get("id"), int):
                parts.append(f"bản neo dòng #{a['id']} {'không còn' if a.get('reason') == 'anchor_missing' else 'không khớp'}")
        return ("🚨 Nhật ký kiểm toán bị sửa/xoá ngoài hub: " + ("; ".join(parts) or "chuỗi băm không hợp lệ")
                + "\nKiểm lại: `cfharness audit verify`")
    if ev.type == "audit.alert":  # L5 (audit_watch.py): payload chỉ id/enum — lọc lại kiểu trước khi in
        from ..audit_watch import RULE_VI, SUBJECTS, clean_principal

        rule = p.get("rule") if p.get("rule") in RULE_VI else None
        if rule is None or p.get("state") not in ("on", "resolved"):
            return None
        who = clean_principal(p.get("principal") or "?")
        n = p.get("count") if isinstance(p.get("count"), int) else 0
        win = p.get("window_s") if isinstance(p.get("window_s"), int) else 0
        subj = f" · `{p['subject']}`" if p.get("subject") in SUBJECTS else ""
        if p["state"] == "resolved":
            return f"✅ Hết cảnh báo kiểm toán «{RULE_VI[rule]}» — `{who}` (tổng {n} lượt){subj}"
        return (f"🛎 Cảnh báo kiểm toán: {RULE_VI[rule]} — `{who}` ({n} lượt / {max(1, win // 60)} phút){subj}\n"
                f"Xem: `cfharness audit list --principal {who} --since 1h`")
    if ev.type == "audit.anchored":  # L4: bản neo định kỳ (chỉ khi audit.anchor_notify bật) — giữ tin này làm bằng chứng ngoài máy
        if not isinstance(p.get("last_id"), int) or not isinstance(p.get("row_hash"), str):
            return None
        return f"🔗 Neo nhật ký kiểm toán: dòng #{p['last_id']} · băm `{_clip(p['row_hash'], 64)}`"
    if ev.type == "admin.alert":  # quản trị máy (admin_watch.py): payload chỉ id/enum — lọc lại trước khi in
        from ..admin_overview import USER_RE
        from ..admin_watch import ALERT_VI

        code = p.get("code") if p.get("code") in ALERT_VI else None
        user = p.get("user") if isinstance(p.get("user"), str) and USER_RE.match(p["user"]) else "?"
        if code is None:
            return None
        hub = f" (hub {str(p.get('hub_id'))[:16]})" if isinstance(p.get("hub_id"), str) and p["hub_id"].isalnum() else ""
        if p.get("state") == "resolved":
            return f"✅ Quản trị máy — *{user}*{hub}: đã hết cảnh báo «{ALERT_VI[code]}»"
        return f"🛎 Quản trị máy — *{user}*{hub}: {ALERT_VI[code]}\nXem: `cfharness admin users show {user}`"
    if ev.type == "team.inbox_new":  # Team user (team_inbox.py): chỉ báo có việc — nội dung việc xem trên web của hub
        return "📥 Có việc mới được giao từ team — mở hub → Việc được giao (/team-inbox) để Nhận hoặc Từ chối."
    if ev.type == "hub.admin_estop":  # VIS-04: thông báo trung tính — không mã lý do, không tên/đường dẫn quản trị
        if p.get("on"):
            return "🛑 Hub đang tạm dừng — liên hệ quản trị. Run mới bị chặn, run đang chạy đã dừng."
        return "▶️ Hub chạy lại bình thường."
    if ev.type.startswith("filehub."):  # thư mục chung Không gian số — dòng chữ CỐ ĐỊNH, link là chữ (không nút)
        return _filehub_text(ev.type, p, agent)
    if ev.type == "auth.denied":
        return f"⛔ Đã chặn *{agent}* dùng `{p.get('method')}` — thao tác này chỉ người được làm."
    if ev.type == "run.repeated_failure":
        if isinstance(p.get("kind"), str) and re.fullmatch(r"[a-z_]{1,32}", p["kind"]):  # plan-reply-ux D2: ngắt mạch theo loại việc nền
            mins = max(1, int(p.get("pause_s") or 0) // 60) if isinstance(p.get("pause_s"), int) else 30
            win = max(1, int(p.get("window_s") or 0) // 60) if isinstance(p.get("window_s"), int) else 10
            return (f"❌ Việc nền `{p['kind']}` lỗi {p.get('count')} lần trong {win} phút — tạm dừng loại việc này {mins} phút: "
                    f"{_clip(p.get('error'), 200)}")
        return f"❌ *{agent}* lỗi {p.get('count')} lần liên tiếp: {_clip(p.get('error'), 200)}"
    if ev.type == "auth.blocked":  # plan-reply-ux D2: chữ CỐ ĐỊNH — không đưa thông điệp lỗi/đường dẫn từ payload ra kênh ngoài
        if p.get("account_required") is True:  # chưa có tài khoản nào (đã bỏ "Đăng nhập của máy")
            return ("🔑 Cần đăng nhập tài khoản Claude — hub không dùng đăng nhập sẵn của máy nữa; run cloud và việc nền đang tạm dừng. "
                    "Thêm tài khoản: web → Cài đặt → Tài khoản AI, hoặc `cfharness account login <tên>` rồi `cfharness account use <id>`.")
        return ("🔑 Mất đăng nhập Claude — run cloud và việc nền đã tạm dừng. Đăng nhập lại: web → Cài đặt → Tài khoản Claude, "
                "hoặc `cfharness account login` trên máy chạy hub; đổi sang tài khoản khác cũng tự mở khoá (lệnh taikhoan).")
    # cost-guardrails: cảnh báo/vượt ngân sách ngày — phát một lần/ngày/scope (runs._budget_warn, cost_guard.flag_once)
    if ev.type in ("budget.warning", "budget.exceeded"):
        scope = {"hub": "toàn hub", "team": "team", "agent": "agent", "manager": "điều phối viên"}.get(str(p.get("scope")), str(p.get("scope")))
        owner = "" if p.get("scope") == "hub" else f" *{_clip(p.get('owner'), 60)}*"
        try:
            used, lim = float(p.get("used") or 0), float(p.get("limit") or 0)
        except (TypeError, ValueError):
            used, lim = 0.0, 0.0
        if ev.type == "budget.warning":
            return f"💰 {scope}{owner} đã dùng ${used:.2f}/${lim:.2f} ngân sách hôm nay ({p.get('pct')}%)."
        return f"💸 {scope}{owner} đã hết ngân sách hôm nay (${used:.2f}/${lim:.2f}) — run mới bị chặn tới ngày mai; việc đang chờ duyệt vẫn giữ."
    if ev.type == "run.resume_deferred":  # plan-reply-ux D7 / followups F3: chữ CỐ ĐỊNH, chỉ tên agent + phạm vi từ danh sách trắng
        scope = {"hub": "toàn hub", "team": "team", "agent": "agent", "manager": "điều phối viên"}.get(str(p.get("scope")), "")
        return (f"💰 Đã duyệt — lượt chạy tiếp của *{agent}* đang chờ ngân sách ngày{(' (' + scope + ')') if scope else ''}. "
                "Hub tự chạy tiếp khi có ngân sách (sang ngày mới hoặc nâng trần ngân sách).")
    # plan-local-models PR3: model local đổi trạng thái — chữ CỐ ĐỊNH, không đưa lỗi/đường dẫn/URL từ payload ra kênh ngoài
    if ev.type == "provider.down":
        return "🔌 Model local (Ollama) không phản hồi — việc không riêng tư tạm chạy trên Claude cloud (nếu bật fallback); việc local_only chờ."
    if ev.type == "provider.up":
        return "✅ Model local (Ollama) hoạt động lại."
    # PR7: rollback tự động / qualify — chữ cố định + tên tuyến/mã từ danh sách trắng (không chữ tự do từ payload)
    if ev.type in ("provider.route_paused", "provider.route_resumed", "provider.qualify"):
        from ..provider_qualify import CODE_VI, ROUTE_VI

        route = ROUTE_VI.get(str(p.get("route")), "model local")
        if ev.type == "provider.route_paused":
            why = CODE_VI.get(str(p.get("code")), "chất lượng tụt")
            return (f"⏸️ Tạm ngưng dùng model local cho {route}: {why}. Việc không riêng tư chạy trên Claude cloud; cấu hình agent "
                    "không đổi. Bật lại: `cfharness provider route-resume` hoặc trang Cài đặt → Model local.")
        if ev.type == "provider.route_resumed":
            return f"▶️ Đã bật lại model local cho {route}."
        st, verdict = str(p.get("state")), str(p.get("verdict") or "")
        if st == "started":
            return "🧪 Bắt đầu kiểm định (qualify) model local."
        vi = {"pass": "ĐẠT", "fail": "KHÔNG ĐẠT", "incomplete": "chưa đủ dữ liệu"}.get(verdict, "kết thúc")
        return f"🧪 Kiểm định model local: {vi}. Xem bảng so sánh ở Cài đặt → Model local."
    if ev.type == "provider.breaker":
        st = p.get("state")
        if st == "open":
            try:
                mins = max(1, int(float(p.get("cooldown_s") or 0) // 60))
            except (TypeError, ValueError):
                mins = 5
            return f"⛔ Model local lỗi liên tiếp — tạm ngừng gửi việc tới Ollama {mins} phút (việc không riêng tư chạy trên cloud)."
        if st == "half_open":
            return "🔁 Thử lại model local (Ollama) với một việc."
        if st == "closed":
            return "✅ Model local (Ollama) ổn định trở lại — việc chạy local như thường."
        return None
    if ev.type == "learning.rolled_back":
        return f"↩️ Đã hoàn tác một thay đổi tự học của *{agent}*: {_clip(p.get('reason'), 200)}"
    # M4-B: digest hằng ngày (FR-LN-13) — nội dung do learning_ops/digest.py dựng (đã tóm tắt, không chứa dữ liệu MCP)
    if ev.type == "learning.digest":
        if not p.get("send") or not p.get("text"):
            return None
        t = redact_str(str(p["text"]))
        return t if len(t) <= 3900 else t[:3900] + "\n…(xem đầy đủ: `cfharness digest show`)"
    # M4-B: hồi quy sau thay đổi của NGƯỜI — không tự rollback, chỉ cảnh báo
    if ev.type == "regression.detected":
        if not p.get("human_change"):
            return None
        return (f"⚠️ *{agent}* kém đi sau một thay đổi của bạn: {_clip(p.get('reason'), 300)}\n"
                f"Hub không tự hoàn tác thay đổi của người. Muốn hoàn tác: `{p.get('hint')}`")
    # M4-B: thay đổi L3 bị hoãn vì agent chưa có golden task (Q-23) → nhắc người chọn golden task
    if ev.type == "golden.suggested":
        if p.get("reason") != "deferred_no_eval":
            return None
        lines = [f"💡 *{agent}* có thay đổi tự học đang bị hoãn vì chưa có bài kiểm tra mẫu (golden task). Tạo một bài từ lượt chạy tốt:"]
        for c in (p.get("candidates") or [])[:3]:
            lines.append(f"• {_clip(c.get('prompt_preview'), 100)} → `cfharness golden from-run {c.get('run_id')} --judge \"<tiêu chí>\"`")
        if not p.get("candidates"):
            lines.append(f"• viết tay: `cfharness golden add {agent} --prompt \"…\" --regex \"…\"`")
        return "\n".join(lines)
    return None


def _filehub_text(etype: str, p: dict[str, Any], agent: str) -> str | None:
    from ..termsafe import one_line

    folder = one_line(p.get("folder") or "thư mục chung", 80)
    url = p.get("url") if isinstance(p.get("url"), str) and p["url"].startswith(("https://", "http://")) else None
    link = f"\nMở: {one_line(url, 300)}" if url else ""
    paths = [one_line(x, 120) for x in (p.get("paths") or [])[:5] if isinstance(x, str)]
    more = f" (+{int(p.get('count') or 0) - len(paths)})" if int(p.get("count") or 0) > len(paths) else ""
    lst = f"\n`{_clip(', '.join(paths), 400)}`{more}" if paths else ""
    if etype == "filehub.changed":
        return f"📁 {int(p.get('count') or 0)} tệp trong «{folder}» đã đổi (do *{agent}*){link}"
    if etype == "filehub.deleted":
        return (f"🗑 *{agent}* đã xoá {int(p.get('count') or 0)} tệp trong «{folder}»{lst}\n"
                f"Khôi phục được ở thùng rác Không gian số.{link}")
    if etype == "filehub.secret_warning":
        return f"🔐 Tệp trong «{folder}» có thể chứa bí mật — đã lên Không gian số, hãy kiểm tra:{lst}{link}"
    if etype == "filehub.conflict":
        return f"⚠️ Bản xung đột trong «{folder}»: `{_clip(one_line(p.get('path'), 200), 200)}` — người và agent cùng sửa một tệp, không mất bản nào."
    if etype == "filehub.blocked":
        root = one_line(p.get("root_id"), 64)
        if p.get("lane"):  # cổng cfharness: lô xoá đang GIỮ (chưa xoá gì) — liệt kê để người quyết
            shown = [one_line(x, 120) for x in (p.get("paths") or [])[:10] if isinstance(x, str)]
            n = int(p.get("count") or 0)
            rest = f"\n… và {n - len(shown)} mục nữa" if n > len(shown) else ""
            body = "\n".join(f"• `{_clip(x, 120)}`" for x in shown)
            return (f"⛔ *{agent}* muốn xoá {n} mục trong «{folder}» cùng lúc — hub đang GIỮ, chưa xoá gì:\n{body}{rest}\n"
                    f"Quyết ở web › Cài đặt › Cổng cfharness («Cho xoá» / «Không xoá») hoặc `cfharness filehub resume --root {root}` "
                    "(thêm `--discard` để không xoá).")
        return f"⛔ «{folder}»: thay đổi lên Không gian số đang bị giữ (xoá hàng loạt) — xem web › Cài đặt › Không gian số."
    if etype == "filehub.lane.roots":
        parts = []
        if p.get("added"):
            parts.append("đã thêm thư mục chung: " + ", ".join(f"`filehub:{one_line(x, 80)}`" for x in p["added"][:20]))
        if p.get("revoked"):
            parts.append("mất quyền (khoá không còn được cấp — tệp không bị xoá): " + ", ".join(f"«{one_line(x, 80)}»" for x in p["revoked"][:20]))
        if p.get("regranted"):
            parts.append("được cấp lại: " + ", ".join(f"«{one_line(x, 80)}»" for x in p["regranted"][:20]))
        if p.get("converted"):
            parts.append("đã chuyển từ đồng bộ cũ sang cổng (bản sao trên máy để nguyên): "
                         + ", ".join(f"`filehub:{one_line(x, 80)}`" for x in p["converted"][:20]))
        return ("📂 Cổng cfharness: " + "; ".join(parts)) if parts else None
    return None


class SlackNotifier(QueuedNotifier):
    """Kênh Slack: hàng đợi/backoff/`notify.sent|failed` ở `QueuedNotifier` (notify/base.py)."""

    channel = "slack"

    def target(self) -> dict[str, str] | None:
        c = self.cfg()
        if not c.get("enabled", True):
            return None
        bot = getattr(self.hub, "slack", None)
        if bot is not None and bot.active():  # Slack 2 chiều đang chạy → thông báo đi DM có nút (chat/slack/bot.py), không gửi trùng
            return None
        url = c.get("webhook_url") or self._secret(c.get("webhook_secret"))
        if url:
            return {"kind": "webhook", "url": str(url)}
        token = self._secret(c.get("bot_token_secret"))
        if token and c.get("channel"):
            return {"kind": "bot", "token": token, "channel": str(c["channel"]), "api": str(c.get("api_base") or "https://slack.com/api")}
        return None

    def render(self, ev: HubEvent) -> str | None:
        t = format_message(ev)
        # mrkdwn: Slack hiểu `<!channel>`, `<@U…>`, `<url|nhãn>` — giá trị động (thao tác/lý do do agent tạo) phải escape & < >
        return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") if t else t

    # ------------------------------------------------------------------ send
    def _post(self, target: dict[str, str], text: str) -> None:
        timeout = float(self.cfg().get("timeout_s") or 10)
        if target["kind"] == "webhook":
            req = urllib.request.Request(target["url"], data=json.dumps({"text": text}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", "replace").strip()
                if r.status != 200 or (body and body != "ok"):
                    raise RuntimeError(f"webhook trả {r.status}: {body[:200]}")
            return
        req = urllib.request.Request(
            target["api"].rstrip("/") + "/chat.postMessage",
            data=json.dumps({"channel": target["channel"], "text": text}).encode(),
            headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {target['token']}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read() or b"{}")
            if not data.get("ok"):
                raise RuntimeError(f"chat.postMessage lỗi: {data.get('error')}")

    async def _send(self, target: dict[str, Any], ev: HubEvent, msg: Any) -> dict[str, Any]:
        await asyncio.to_thread(self._post, target, msg)
        return {"kind": target["kind"]}

    async def send_now(self, text: str) -> dict[str, Any]:
        """Gửi một tin (cho `cfharness notify test`) — không thử lại."""
        t = self.target()
        if t is None:
            return {"sent": False, "reason": "Slack chưa cấu hình (notify.slack.webhook_secret / bot_token_secret+channel)"}
        try:
            await asyncio.to_thread(self._post, t, text)
            return {"sent": True, "kind": t["kind"]}
        except Exception as e:  # best-effort: lỗi trả về trong reason; không exc_info vì traceback có thể mang URL webhook
            return {"sent": False, "reason": _clip(e, 300)}
