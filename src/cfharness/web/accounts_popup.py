"""Cài đặt → Tài khoản AI dạng LƯỚI THẺ + POPUP (plan-parallel-perf-mcp-accounts §D.4, PR-D3).

- Lưới thẻ đồng nhất, MỘT thẻ mỗi loại: Claude · các runtime của `runtime.accounts.KINDS` (ChatGPT/Codex, Grok, … — thêm loại ở đó là
  thêm thẻ, không viết cứng) · Model local (Ollama). Thẻ: trạng thái, tài khoản đang dùng, thanh hạn mức (5 giờ / 7 ngày khi biết),
  chi phí + số run hôm nay.
- Popup = `<dialog id="modal-dlg">` (base.html) + nội dung là partial htmx `GET /settings/accounts/m/<view>` (app.js: `a[data-modal]`).
  Không JS → link mở cùng nội dung thành trang thường (`settings/accounts_modal.html`). View: `manage`, `add` (wizard chọn loại →
  đăng nhập/dán key → kiểm tra), `login` (link + ô dán code; Codex/Grok tự làm mới khi đang chờ), `rename`, `rm`, `use`, `usage`.
- Mọi thao tác GHI vẫn là form POST `/do/<tên>` của `ACTIONS` (CSRF + Origin + khoá phiên WT-1, audit kênh `web`) — popup "Dùng"/"Xoá"
  CHÍNH LÀ bước xác nhận nên form mang `confirm=yes` (như hộp `#confirm-dlg`). Module chỉ GET + gọi RPC đọc.
- Popup "Chi tiết sử dụng": RPC đọc `account.usage` (HUMAN_ONLY, chạy trên luồng đọc của daemon) → bảng hôm nay · 7 · 30 ngày, biểu đồ
  cột SVG vẽ trong template (toạ độ tính ở đây — không thư viện JS, không `style=`), lần chạm hạn mức + thời gian cổng đóng, top agent.
- Gợi ý "tài khoản X còn hạn mức" khi cổng hạn mức của tài khoản ĐANG dùng đóng > 1 giờ (`suggestions`, thuần): người vẫn bấm — hub
  không bao giờ tự đổi.

Token/key/code không bao giờ vào HTML: chỉ ô `type=password` không `value`; link đăng nhập chỉ nhận `https://`.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from ..rpc import DaemonUnavailable, RpcError
from ..runtime import accounts as rt_accounts
from . import present as P
from .app import gather_ordered, render, rpc, session_of, ws

BASE = "/settings/accounts"
VIEWS = ("manage", "add", "login", "rename", "rm", "use", "usage")
CLAUDE, OLLAMA = "claude", "ollama"
ID_RE = re.compile(r"^(machine|custom|_default|_none|a_[0-9a-f]{8})$")
KEY_RE = re.compile(r"^[a-z][a-z0-9]{0,15}:[A-Za-z0-9_\-]{1,40}$")
SUGGEST_AFTER_S = 3600.0  # cổng của tài khoản đang dùng đóng (đã/còn) hơn 1 giờ → gợi ý tài khoản khác còn hạn mức
WINDOW_VI = {"five_hour": "5 giờ", "seven_day": "7 ngày", "seven_day_opus": "7 ngày · Opus", "seven_day_sonnet": "7 ngày · Sonnet"}
DAY_CHOICES = (7, 30)
CHART_W, CHART_H, CHART_PAD = 560, 120, 18


def kinds() -> list[dict[str, str]]:
    """Danh sách thẻ theo thứ tự: Claude → runtime CLI (`runtime.accounts.KINDS`) → Ollama. Gemini (PR-D2) = thêm vào `KINDS`/`LABELS`."""
    return [{"kind": CLAUDE, "label": "Claude"},
            *({"kind": k, "label": rt_accounts.LABELS.get(k, k)} for k in rt_accounts.KINDS),
            {"kind": OLLAMA, "label": "Model local (Ollama)"}]


def kind_label(kind: str) -> str:
    return next((k["label"] for k in kinds() if k["kind"] == kind), kind)


def murl(view: str, **q: Any) -> str:
    """URL popup (đường dẫn nội bộ, tham số đã mã hoá)."""
    qs = urlencode({k: v for k, v in q.items() if v not in (None, "")})
    return f"{BASE}/m/{view}" + (f"?{qs}" if qs else "")


# ============================================================================ trình bày (thuần)
def _ts(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    return P.parse_ts(v) if isinstance(v, str) and v else None


def _hhmm(v: Any) -> str:
    t = _ts(v)
    if t is None:
        return ""
    d = datetime.fromtimestamp(t)
    return d.strftime("%H:%M") if d.date() == datetime.now().date() else d.strftime("%d/%m %H:%M")


def window_view(label: str, pct: Any, resets: Any = None) -> dict[str, Any] | None:
    try:
        p = max(0.0, min(100.0, float(pct)))
    except (TypeError, ValueError):
        return None
    return {"label": label, "pct": round(p), "tone": "danger" if p >= 90 else "warn" if p >= 70 else "ok", "resets": _hhmm(resets)}


def claude_windows(ws_: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """`account.summary.windows[<gate>]` (utilization 0..1) → thanh 5 giờ / 7 ngày."""
    out = []
    for w in ws_ or []:
        t = str(w.get("type") or "")
        v = window_view(WINDOW_VI.get(t, t.replace("_", " ")), float(w.get("utilization") or 0) * 100, w.get("resets_at"))
        if v:
            out.append(v)
    return out


def codex_windows(rl: dict[str, Any] | None) -> list[dict[str, Any]]:
    """`runtime_account.list … rate_limits.primary|secondary` (used_percent 0..100, window_mins) → thanh."""
    out = []
    for name in ("primary", "secondary"):
        w = (rl or {}).get(name) if isinstance(rl, dict) else None
        if not isinstance(w, dict) or w.get("used_percent") is None:
            continue
        mins = int(w.get("window_mins") or 0)
        span = "5 giờ" if mins == 300 else "7 ngày" if mins == 10080 else f"{mins // 60} giờ" if mins >= 60 else f"{mins} phút" if mins else name
        resets = w.get("resets_at")
        if resets is None and isinstance(w.get("resets_in_seconds"), (int, float)):
            resets = time.time() + float(w["resets_in_seconds"])
        v = window_view(span, w.get("used_percent"), resets)
        if v:
            out.append(v)
    return out


def _gate_of(summary: dict[str, Any], gkey: str | None) -> dict[str, Any] | None:
    g = ((summary or {}).get("gates") or {}).get(gkey or "")
    return g if isinstance(g, dict) else None


def _kind_today(summary: dict[str, Any], kind: str) -> tuple[float, int]:
    by = (summary or {}).get("by_key") or {}
    if kind == OLLAMA:
        v = by.get(OLLAMA) or {}
        return float(v.get("cost_today_usd") or 0), int(v.get("runs_today") or 0)
    rows = [v for k, v in by.items() if str(k).startswith(kind + ":") and isinstance(v, dict)]
    return sum(float(v.get("cost_today_usd") or 0) for v in rows), sum(int(v.get("runs_today") or 0) for v in rows)


def claude_card(rows: list[dict[str, Any]] | None, status: dict[str, Any] | None, summary: dict[str, Any]) -> dict[str, Any]:
    """Thẻ Claude từ `account.list` (đã qua `account_pages._view`) + `hub.status` + `account.summary`."""
    accts = []
    for a in rows or []:
        aid = str(a.get("id") or "")
        gate = _gate_of(summary, aid)
        accts.append({"id": aid, "label": a.get("label") or aid, "active": bool(a.get("active")), "chip": a.get("chip"), "tone": a.get("tone"),
                      "key": f"claude:{aid}", "gate": gate, "can_use": bool(a.get("can_use")), "can_rm": bool(a.get("can_rm")),
                      "can_rename": bool(a.get("can_rename")), "usable": a.get("status") not in ("auth_error", "rate_limited") and gate is None})
    act = next((a for a in accts if a["active"]), None)
    cost, runs = _kind_today(summary, CLAUDE)
    gk = act["id"] if act else "_default"
    windows = claude_windows(((summary or {}).get("windows") or {}).get(gk))
    gate = _gate_of(summary, gk)
    ab = (status or {}).get("auth_block")
    if isinstance(ab, dict) and ab.get("account_required"):  # chưa có tài khoản đang dùng (không còn đăng nhập của máy)
        st, tone = "cần đăng nhập tài khoản", "danger"
    elif ab:
        st, tone = "lỗi đăng nhập", "danger"
    elif gate or (act and act.get("tone") == "warn" and str(act.get("chip") or "").startswith("hết hạn mức")):
        st, tone = "hết hạn mức" + (f" tới {_hhmm(gate['until'])}" if gate else ""), "warn"
    elif rows is None:
        st, tone = "chưa hỗ trợ", "muted"
    else:
        st, tone = (act["chip"], act["tone"]) if act else ("chưa có tài khoản", "warn")
    return {"kind": CLAUDE, "label": "Claude", "status": st, "tone": tone, "active": act, "accounts": accts, "windows": windows,
            "cost_today": cost, "runs_today": runs, "gate": gate, "active_key": act["key"] if act else "claude:_default", "can_add": rows is not None}


def runtime_card(kind: str, c: dict[str, Any] | None, summary: dict[str, Any]) -> dict[str, Any]:
    """Thẻ một runtime CLI (`runtime_account.list[kind]`, đã qua `runtime_account_pages._card`)."""
    c = c or {}
    accts = []
    for a in c.get("accounts") or []:
        aid = str(a.get("id") or "")
        key = f"{kind}:{aid}"
        gate = _gate_of(summary, key)
        accts.append({"id": aid, "label": a.get("label") or aid, "active": bool(a.get("active")), "chip": a.get("chip"), "tone": a.get("tone"),
                      "key": key, "gate": gate, "can_use": not a.get("active"), "can_rm": not a.get("machine"), "can_rename": False,
                      "logged_in": a.get("logged_in"), "machine": bool(a.get("machine")),
                      "windows": codex_windows(a.get("rate_limits")) or claude_windows(((summary or {}).get("windows") or {}).get(key)),
                      "usable": bool(a.get("logged_in")) and gate is None})
    act = next((a for a in accts if a["active"]), None)
    cost, runs = _kind_today(summary, kind)
    gate = act["gate"] if act else None
    lg = c.get("login") or {}
    if not c:
        st, tone = "chưa hỗ trợ", "muted"
    elif not c.get("binary"):
        st, tone = "chưa cài CLI", "warn"
    elif gate:
        st, tone = f"hết hạn mức tới {_hhmm(gate['until'])}", "warn"
    elif lg.get("state") == "pending":
        st, tone = "đang chờ đăng nhập", "warn"
    else:
        st, tone = (act["chip"], act["tone"]) if act else ("chưa có tài khoản", "muted")
    return {"kind": kind, "label": kind_label(kind), "status": st, "tone": tone, "active": act, "accounts": accts,
            "windows": (act or {}).get("windows") or [], "cost_today": cost, "runs_today": runs, "gate": gate,
            "active_key": act["key"] if act else f"{kind}:{rt_accounts.NO_ACCOUNT}", "can_add": bool(c.get("binary")), "login": lg}


def ollama_card(prov: dict[str, Any] | None, summary: dict[str, Any]) -> dict[str, Any]:
    cfg = (prov or {}).get("config") or {}
    h = (prov or {}).get("health") or {}
    cost, runs = _kind_today(summary, OLLAMA)
    if prov is None:
        st, tone = "không đọc được", "muted"
    elif not cfg.get("enabled"):
        st, tone = "tắt", "muted"
    elif h.get("status") == "up":
        st, tone = "hoạt động", "ok"
    elif h.get("status") == "down":
        st, tone = "không phản hồi", "danger"
    else:
        st, tone = "chưa kiểm", "muted"
    act = {"id": "local", "label": cfg.get("model") or "chưa chọn model", "key": OLLAMA} if prov is not None and cfg.get("enabled") else None
    return {"kind": OLLAMA, "label": kind_label(OLLAMA), "status": st, "tone": tone, "active": act, "accounts": [], "windows": [],
            "cost_today": cost, "runs_today": runs, "gate": None, "active_key": OLLAMA, "can_add": False, "local": True}


def suggestions(cards: list[dict[str, Any]], now: float | None = None) -> list[dict[str, Any]]:
    """Gợi ý đổi tài khoản (KHÔNG tự đổi): thẻ có cổng hạn mức của tài khoản ĐANG dùng đóng — đã đóng hơn 1 giờ hoặc còn đóng hơn
    1 giờ nữa — và có tài khoản CÙNG loại còn dùng được (đăng nhập được, cổng mở) → `{kind, label, current, target}`. THUẦN."""
    now = time.time() if now is None else now
    out = []
    for c in cards:
        g, act = c.get("gate"), c.get("active")
        if not g or not act:
            continue
        until, since = _ts(g.get("until")), _ts(g.get("set_at"))
        if until is None or until <= now:
            continue
        if until - now <= SUGGEST_AFTER_S and (since is None or now - since <= SUGGEST_AFTER_S):
            continue
        target = next((a for a in c.get("accounts") or [] if not a.get("active") and a.get("usable") and a.get("can_use")), None)
        if target:
            out.append({"kind": c["kind"], "label": c["label"], "current": act, "target": target, "until": _hhmm(until)})
    return out


def chart(daily: list[dict[str, Any]], metric: str = "cost_usd") -> dict[str, Any]:
    """Toạ độ biểu đồ cột theo ngày (SVG trong template). Không có chi phí (gói thuê bao/local) → cột theo số run. THUẦN."""
    vals = [float(d.get(metric) or 0) for d in daily]
    if not any(vals) and metric == "cost_usd":
        return chart(daily, "runs")
    n = max(1, len(daily))
    top = max(vals) if vals and max(vals) > 0 else 1.0
    slot = (CHART_W - 2) / n
    bw = max(2.0, slot * 0.7)
    bars = []
    for i, (d, v) in enumerate(zip(daily, vals)):
        h = round((CHART_H - CHART_PAD) * v / top, 1) if v else 0
        lbl = f"{d.get('date')}: {d.get('runs', 0)} run · {P.fmt_tokens(d.get('input_tokens') or 0)} vào / {P.fmt_tokens(d.get('output_tokens') or 0)} ra"
        if float(d.get("cost_usd") or 0):
            lbl += f" · {float(d['cost_usd']):.2f} USD"
        bars.append({"x": round(1 + i * slot + (slot - bw) / 2, 1), "y": round(CHART_H - h, 1), "w": round(bw, 1), "h": h, "title": lbl,
                     "rl": bool(d.get("rate_limited_runs"))})
    return {"w": CHART_W, "h": CHART_H, "bars": bars, "metric": metric, "max": top,
            "first": (daily[0].get("date") or "")[5:] if daily else "", "last": (daily[-1].get("date") or "")[5:] if daily else ""}


def dur_vi(s: Any) -> str:
    s = int(s or 0)
    if s <= 0:
        return "0"
    h, m = divmod(s // 60, 60)
    return f"{h} giờ {m} phút" if h else f"{max(1, m)} phút"


# ============================================================================ dữ liệu
async def _summary(request: Request) -> dict[str, Any]:
    try:
        return await rpc(request, "account.summary", {}) or {}
    except (RpcError, DaemonUnavailable, OSError):
        return {}  # daemon cũ chưa có → thẻ thiếu số hôm nay/hạn mức, vẫn dùng được


async def _provider(request: Request) -> dict[str, Any] | None:
    try:
        return await rpc(request, "provider.status") or {}
    except (RpcError, DaemonUnavailable, OSError):
        return None


def build_cards(acct: dict[str, Any], rt: dict[str, Any], status: dict[str, Any] | None, summary: dict[str, Any],
                prov: dict[str, Any] | None) -> list[dict[str, Any]]:
    rt_by = {c.get("kind"): c for c in rt.get("rt_cards") or []}
    out = []
    for k in kinds():
        if k["kind"] == CLAUDE:
            out.append(claude_card(acct.get("accounts"), status, summary))
        elif k["kind"] == OLLAMA:
            out.append(ollama_card(prov, summary))
        else:
            out.append(runtime_card(k["kind"], rt_by.get(k["kind"]), summary))
    return out


def _autoopen(request: Request, acct: dict[str, Any], rt: dict[str, Any]) -> str | None:
    """Popup mở sẵn khi tải trang: `?m=<view>&…` (sau POST của popup) hoặc lượt đăng nhập đang chờ (đăng nhập PTY)."""
    q = request.query_params
    v = q.get("m")
    if v in VIEWS:
        return murl(v, **{k: q.get(k) for k in ("kind", "id", "key", "days") if q.get(k)})
    if acct.get("acct_login"):
        return murl("login", kind=CLAUDE)
    if (acct.get("claudeai") or {}).get("login"):
        return murl("login", kind="claudeai")
    for c in rt.get("rt_cards") or []:
        if (c.get("login") or {}).get("state") == "pending":
            return murl("login", kind=c.get("kind"))
    return None


async def grid_ctx(request: Request, status: dict[str, Any] | None, acct: dict[str, Any], rt: dict[str, Any]) -> dict[str, Any]:
    summary, prov = await gather_ordered(_summary(request), _provider(request))
    cards = build_cards(acct, rt, status, summary, prov)
    return {"acct_cards": cards, "acct_suggest": suggestions(cards), "acct_autoopen": _autoopen(request, acct, rt), "murl": murl,
            "acct_manage_open": bool(acct.get("acct_login") or (acct.get("claudeai") or {}).get("login") or acct.get("acct_blocked") or rt.get("rt_busy"))}


async def _all_cards(request: Request) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    from . import account_pages, runtime_account_pages

    status = await rpc(request, "hub.status")
    acct, rt, summary, prov = await gather_ordered(account_pages.accounts_ctx(request, status), runtime_account_pages.ctx(request),
                                                   _summary(request), _provider(request))
    return build_cards(acct, rt, status, summary, prov), acct, rt


# ============================================================================ popup
def _kind_param(request: Request, *, allow: tuple[str, ...] = ()) -> str:
    k = str(request.query_params.get("kind") or "")
    if k not in {x["kind"] for x in kinds()} | set(allow):
        raise HTTPException(400, "Loại tài khoản không hợp lệ")
    return k


def _id_param(request: Request) -> str:
    v = str(request.query_params.get("id") or "")
    if not ID_RE.match(v):
        raise HTTPException(400, "Tài khoản không hợp lệ")
    return v


def _find(cards: list[dict[str, Any]], kind: str, aid: str) -> tuple[dict[str, Any], dict[str, Any]]:
    card = next((c for c in cards if c["kind"] == kind), None)
    acct = next((a for a in (card or {}).get("accounts") or [] if a["id"] == aid), None)
    if card is None or acct is None:
        raise HTTPException(404, "Không có tài khoản này")
    return card, acct


async def modal(request: Request) -> Response:
    view = request.path_params["view"]
    if view not in VIEWS:
        raise HTTPException(404, "Không có popup này")
    ctx: dict[str, Any] = {"view": view, "murl": murl, "next": BASE, "kinds": kinds()}
    if view == "add":
        k = request.query_params.get("kind")
        ctx["kind"] = _kind_param(request) if k else None
        if ctx["kind"] and ctx["kind"] not in (CLAUDE, OLLAMA):
            cards, _, _ = await _all_cards(request)
            ctx["card"] = next((c for c in cards if c["kind"] == ctx["kind"]), None)
    elif view == "manage":
        kind = _kind_param(request)
        cards, _, _ = await _all_cards(request)
        ctx.update(kind=kind, card=next(c for c in cards if c["kind"] == kind))
    elif view in ("use", "rm", "rename"):
        kind = _kind_param(request)
        if kind == OLLAMA:
            raise HTTPException(400, "Model local không có tài khoản")
        cards, _, _ = await _all_cards(request)
        card, a = _find(cards, kind, _id_param(request))
        ok = {"use": a["can_use"], "rm": a["can_rm"], "rename": a["can_rename"]}[view]
        ctx.update(kind=kind, card=card, a=a, allowed=ok)
    elif view == "login":
        kind = _kind_param(request, allow=("claudeai",))
        ctx["kind"] = kind
        if kind == CLAUDE:
            from .account_pages import _login

            ctx["lg"] = _login(request)
        elif kind == "claudeai":
            from .account_pages import claudeai_ctx

            ctx["lg"] = ((await claudeai_ctx(request)) or {}).get("login")
        elif kind == OLLAMA:
            raise HTTPException(400, "Model local không cần đăng nhập")
        else:
            cards, _, _ = await _all_cards(request)
            card = next(c for c in cards if c["kind"] == kind)
            ctx.update(card=card, lg=card.get("login") or {})
    elif view == "usage":
        key = str(request.query_params.get("key") or "")
        if key != OLLAMA and not KEY_RE.match(key):
            raise HTTPException(400, "Tài khoản không hợp lệ")
        try:
            days = int(request.query_params.get("days") or 30)
        except ValueError:
            days = 30
        days = days if days in DAY_CHOICES else 30
        try:
            u = await rpc(request, "account.usage", {"account_key": key, "days": days}) or {}
            ctx.update(u=u, ch=chart(u.get("daily") or []), closed=dur_vi((u.get("rate") or {}).get("closed_s")))
        except (RpcError, DaemonUnavailable, OSError) as e:
            ctx["error"] = f"Không đọc được số liệu sử dụng: {getattr(e, 'message', None) or type(e).__name__}"
        kind = key.split(":", 1)[0] if ":" in key else OLLAMA
        ctx.update(key=key, days=days, day_choices=DAY_CHOICES, kind_label=kind_label(kind), acct_label=request.query_params.get("label") or key)
    sess = session_of(request)
    ctx["csrf"] = sess.csrf if sess else ""
    if request.headers.get("hx-request"):
        return ws(request).templates.TemplateResponse(request, "_acct_modal.html", ctx)
    return await render(request, "settings/accounts_modal.html", {"nav": "settings_accounts", **ctx})


async def _old_url(request: Request) -> Response:
    return RedirectResponse(BASE, status_code=301)


def routes() -> list[Route]:
    # URL cũ của khối tài khoản → trang lưới thẻ (neo `#rt-codex`, `#local-model`, `#acct-add` vẫn có trên trang)
    return [Route(BASE + "/m/{view}", modal), Route("/accounts", _old_url), Route("/settings/runtime-accounts", _old_url),
            Route("/settings/accounts/runtime", _old_url)]
