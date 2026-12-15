"""Cài đặt → Tài khoản AI dạng lưới thẻ + popup (web/accounts_popup.py, plan-parallel-perf-mcp-accounts §D.4 PR-D3) + RPC đọc
`account.usage` / `account.summary` (accounts/usage.py).

Daemon IN-PROCESS như tests/test_web_accounts.py; `account.*` (trừ usage/summary) và `runtime_account.*` là handler GIẢ. Không gọi claude.
Kiểm: một thẻ mỗi loại theo danh sách `runtime.accounts.KINDS` (+ Claude, Ollama — thêm loại = thêm thẻ); popup là partial htmx (HX-Request)
hoặc trang thường; ghi vẫn qua ACTIONS (CSRF bắt buộc, `_audit.channel=web`); token/code không bao giờ trong HTML; số liệu `account.usage`
trên run đã gieo (hôm nay / 7 / 30 ngày, token, cổng đóng, top agent); RPC chạy trên luồng đọc; gợi ý đổi tài khoản (không tự đổi).
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone

import pytest

from cfharness import auth
from cfharness.accounts import usage as U
from cfharness.daemon import OFFLOAD_READS
from cfharness.runtime import FakeRuntime
from cfharness.web import accounts_popup as AP
from test_web import ISOLATED, _start, _stop
from test_web_accounts import CODE, LOGIN_URL, TOKEN, FakeAccounts
from test_web_runtime_accounts import FakeRt

HX = {"HX-Request": "true"}


@pytest.fixture
def hub(hub_home):
    from cfharness.hub import Hub

    h = Hub(hub_home, runtime=FakeRuntime(ISOLATED))
    yield h
    h.store.close()


@pytest.fixture
async def env(hub_home):
    e = await _start(hub_home, FakeRuntime(ISOLATED))
    e.acc = FakeAccounts()
    e.acc.install(e.d)
    e.rt = FakeRt()
    e.rt.install(e.d)
    e.bodies = []
    await e.login()
    yield e
    await _stop(e)


async def get(env, path: str, **kw):
    r = await env.client.get(path, **kw)
    env.bodies.append(r.text)
    return r


def no_leak(env) -> None:
    for b in env.bodies:
        assert TOKEN not in b and CODE not in b


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def seed(hub, now: datetime) -> None:
    """Run của 2 tài khoản Claude + 1 codex + 1 ollama, ở hôm nay / 3 ngày trước / 40 ngày trước; event cổng đóng/mở."""
    for a in ("ag1", "ag2"):
        if a not in [x["id"] for x in hub.agents.list()]:
            hub.agents.create({"id": a, "name": a, "model": "haiku"})
    c = hub.store.conn
    rows = [  # (id, agent, account_key, provider, ended, cost, in, out, outcome)
        ("r1", "ag1", "claude:a_11111111", None, now - timedelta(minutes=5), 0.5, 1000, 200, "completed"),
        ("r2", "ag2", "claude:a_11111111", None, now - timedelta(minutes=10), 0.25, 500, 100, "rate_limited"),
        ("r3", "ag1", "claude:a_11111111", None, now - timedelta(days=3), 1.0, 4000, 800, "completed"),
        ("r4", "ag1", "claude:a_11111111", None, now - timedelta(days=40), 9.0, 1, 1, "completed"),
        ("r5", "ag1", "claude:a_22222222", None, now - timedelta(minutes=5), 2.0, 10, 10, "completed"),
        ("r6", "ag2", "codex:machine", None, now - timedelta(minutes=5), 0.0, 300, 30, "completed"),
        ("r7", "ag2", None, "ollama", now - timedelta(minutes=5), 0.0, 70, 7, "completed"),
    ]
    for rid, ag, key, prov, ended, cost, tin, tout, outcome in rows:
        c.execute("INSERT INTO runs(id, agent_id, status, outcome, queued_at, started_at, ended_at, cost_usd, usage, account_key, provider) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (rid, ag, "completed", outcome, _iso(ended), _iso(ended), _iso(ended), cost,
                   json.dumps({"input_tokens": tin, "output_tokens": tout}), key, prov))
    evs = [(now - timedelta(hours=3), {"open": False, "until": _iso(now - timedelta(hours=2)), "account": "a_11111111"}),
           (now - timedelta(hours=1), {"open": False, "until": _iso(now + timedelta(hours=2)), "account": "a_11111111"}),
           (now - timedelta(hours=1), {"open": False, "until": _iso(now + timedelta(hours=1)), "account": "a_22222222"})]
    for i, (ts, p) in enumerate(evs):
        c.execute("INSERT INTO events(epoch, seq, ts, type, level, source, payload) VALUES ('test', ?, ?, 'ratelimit.gate', 'summary', 'hub', ?)",
                  (900000 + i, _iso(ts), json.dumps(p)))
    hub.store.state_set("rate_limit_gates", {"a_11111111": {"until": _iso(now + timedelta(hours=2)), "set_at": _iso(now - timedelta(hours=1))}})
    hub.store.state_set("rate_limit_by_account", {"a_11111111": {"utilization": 1.0, "type": "five_hour", "windows": {
        "five_hour": {"utilization": 1.0, "resets_at": None}, "seven_day": {"utilization": 0.4, "resets_at": None}}}})


# ============================================================================ RPC usage / summary
def test_usage_numbers_on_seeded_runs(hub):
    now = datetime.now(timezone.utc)
    seed(hub, now)
    u = U.usage(hub.store.conn, "claude:a_11111111", 30, now=now)
    t = u["totals"]
    # "hôm nay" theo giờ máy: r1/r2 cách 5–10 phút — chỉ chắc chắn khi không vừa qua nửa đêm
    if (now - timedelta(minutes=10)).astimezone().date() == now.astimezone().date():
        assert t["today"] == {"runs": 2, "cost_usd": 0.75, "input_tokens": 1500, "output_tokens": 300}
    assert t["d7"]["runs"] == 3 and t["d7"]["cost_usd"] == 1.75 and t["d30"]["runs"] == 3  # r4 (40 ngày) ngoài 30 ngày
    assert len(u["daily"]) == 30 and sum(d["runs"] for d in u["daily"]) == 3
    assert u["top_agents"][0] == {"agent_id": "ag1", "runs": 2, "cost_usd": 1.5, "tokens": 6000}
    r = u["rate"]
    assert r["hits"] == 2 and r["rate_limited_runs"] == 1 and r["open_until"]
    assert 2 * 3600 - 120 <= r["closed_s"] <= 2 * 3600 + 120  # 1 giờ (đã mở) + 1 giờ tới bây giờ (còn đóng — chỉ tính tới hiện tại)
    assert not u["subscription"] and not u["local"]
    assert U.usage(hub.store.conn, "codex:machine", 7, now=now)["subscription"] is True  # có run, 0 USD → gói thuê bao
    o = U.usage(hub.store.conn, "ollama", 7, now=now)
    assert o["local"] and o["totals"]["d7"]["runs"] == 1 and o["rate"]["hits"] == 0
    s = U.summary(hub.store.conn, now=now)
    assert s["by_key"]["codex:machine"]["runs_today"] == 1 and s["by_key"]["ollama"]["runs_today"] == 1
    assert list(s["gates"]) == ["a_11111111"]
    assert {w["type"] for w in s["windows"]["a_11111111"]} == {"five_hour", "seven_day"}
    for bad in ("", "claude", "x:y z", "../etc", "ollama:1;drop"):
        with pytest.raises(Exception):
            U.usage(hub.store.conn, bad)
    with pytest.raises(Exception):
        U.usage(hub.store.conn, "claude:a_11111111", 0)


def test_closed_spans_merge_and_clip():
    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    h = timedelta(hours=1)
    evs = [(t0, False, t0 + 2 * h), (t0 + h, False, t0 + 3 * h), (t0 + 2.5 * h, True, None), (t0 + 5 * h, False, t0 + 9 * h)]
    spans = U.closed_spans(evs, t0, t0 + 6 * h)
    assert spans == [(t0, t0 + 2.5 * h), (t0 + 5 * h, t0 + 6 * h)]


async def test_usage_rpc_human_only_offloaded(env):
    assert {"account.usage", "account.summary"} <= OFFLOAD_READS
    for m in ("account.usage", "account.summary"):
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED and m not in auth.all_mutating()
        assert getattr(env.d.methods[m], "offloaded", False), m  # chạy trên luồng đọc, không chặn event loop


# ============================================================================ trang lưới thẻ
async def test_grid_one_card_per_kind_no_secret(env):
    r = await get(env, "/settings/accounts")
    assert r.status_code == 200
    s = r.text
    cards = re.findall(r'id="acct-card-([a-z]+)"', s)
    assert cards == [k["kind"] for k in AP.kinds()] == ["claude", "codex", "grok", "ollama"]
    claude = re.search(r'id="acct-card-claude".*?</section>', s, re.S).group(0)
    assert "Công ty" in claude and 'href="/settings/accounts/m/manage?kind=claude"' in claude and "data-modal" in claude
    codex = re.search(r'id="acct-card-codex".*?</section>', s, re.S).group(0)
    assert "<meter" in codex and "5 giờ" in codex and "7 ngày" in codex  # hạn mức từ cache runtime_account (used_percent)
    assert 'id="modal-dlg"' in s and 'id="acct-manage"' in s  # bảng đầy đủ vẫn trên trang (không JS)
    assert 'style="' not in claude and "<script" not in claude  # CSP: không inline
    no_leak(env)


async def test_new_runtime_kind_adds_card(env, monkeypatch):
    from cfharness.runtime import accounts as rta

    monkeypatch.setattr(rta, "KINDS", (*rta.KINDS, "gemini"))
    monkeypatch.setattr(rta, "LABELS", {**rta.LABELS, "gemini": "Gemini"})
    env.rt.data["gemini"] = {"kind": "gemini", "label": "Gemini", "active": "machine", "binary": "/x/gemini", "login": None, "candidates": [],
                             "accounts": [{"id": "machine", "label": "Đăng nhập của máy", "machine": True, "active": True, "logged_in": True}]}
    s = (await get(env, "/settings/accounts")).text
    assert re.findall(r'id="acct-card-([a-z]+)"', s) == ["claude", "codex", "grok", "gemini", "ollama"]
    assert "Gemini" in re.search(r'id="acct-card-gemini".*?</section>', s, re.S).group(0)


async def test_old_urls_redirect(env):
    for u in ("/accounts", "/settings/runtime-accounts"):
        r = await env.client.get(u)
        assert r.status_code == 301 and r.headers["location"] == "/settings/accounts"


# ============================================================================ popup
async def test_popups_render_partial_and_full_page(env):
    for path in ("/settings/accounts/m/add", "/settings/accounts/m/add?kind=claude", "/settings/accounts/m/add?kind=codex",
                 "/settings/accounts/m/add?kind=ollama", "/settings/accounts/m/manage?kind=claude", "/settings/accounts/m/manage?kind=codex",
                 "/settings/accounts/m/manage?kind=ollama", "/settings/accounts/m/rename?kind=claude&id=a_22222222",
                 "/settings/accounts/m/login?kind=claude", "/settings/accounts/m/usage?key=claude%3Aa_11111111"):
        r = await get(env, path, headers=HX)
        assert r.status_code == 200, path
        assert "<html" not in r.text and 'class="acct-modal"' in r.text, path  # partial: chỉ thân popup
        full = await get(env, path)
        assert full.status_code == 200 and "<html" in full.text and 'class="acct-modal"' in full.text, path  # không JS → trang thường
    add = (await get(env, "/settings/accounts/m/add?kind=claude", headers=HX)).text
    tag = re.search(r'<input name="token"[^>]*>', add).group(0)
    assert 'type="password"' in tag and "value=" not in tag
    assert 'action="/do/account_login_start"' in add and "m=login&amp;kind=claude" in add  # sau POST mở luôn popup đăng nhập
    wiz = (await get(env, "/settings/accounts/m/add", headers=HX)).text
    for k in AP.kinds():
        assert f"/settings/accounts/m/add?kind={k['kind']}" in wiz
    no_leak(env)


async def test_popup_rejects_bad_params(env):
    for path in ("/settings/accounts/m/nope", "/settings/accounts/m/use?kind=evil&id=a_22222222", "/settings/accounts/m/use?kind=claude&id=../x",
                 "/settings/accounts/m/usage?key=../../etc", "/settings/accounts/m/rm?kind=claude&id=a_99999999"):
        r = await env.client.get(path, headers=HX)
        assert r.status_code in (400, 404), path


async def test_use_popup_is_confirm_step_and_needs_csrf(env):
    p = (await get(env, "/settings/accounts/m/use?kind=claude&id=a_22222222", headers=HX)).text
    assert 'action="/do/account_use"' in p and 'name="confirm" value="yes"' in p and 'name="id" value="a_22222222"' in p
    r = await env.client.post("/do/account_use", data={"id": "a_22222222", "confirm": "yes", "k": env.key, "next": "/settings/accounts"})
    assert r.status_code == 403 and env.acc.active == "a_11111111"  # thiếu CSRF → từ chối, không gọi RPC
    r = await env.client.post("/do/account_use", data={"id": "a_22222222", "confirm": "yes", "csrf": env.csrf, "next": "/settings/accounts"})
    assert r.status_code == 403 and env.acc.active == "a_11111111"  # thiếu khoá phiên ngoài cookie → từ chối
    r = await env.post("/do/account_use", {"id": "a_22222222", "name": "Cá nhân", "confirm": "yes", "next": "/settings/accounts"})
    assert r.status_code == 303 and env.acc.active == "a_22222222"
    assert [c for n, c in env.acc.calls if n == "account.use"][-1]["_audit"]["channel"] == "web"
    # popup Xoá cũng là bước xác nhận; tài khoản đang dùng không có nút xoá
    rm = (await get(env, "/settings/accounts/m/rm?kind=claude&id=a_33333333", headers=HX)).text
    assert 'action="/do/account_rm"' in rm and 'name="confirm" value="yes"' in rm
    rm_active = (await get(env, "/settings/accounts/m/rm?kind=claude&id=a_22222222", headers=HX)).text
    assert 'action="/do/account_rm"' not in rm_active
    rt = (await get(env, "/settings/accounts/m/use?kind=codex&id=a_12345678", headers=HX)).text
    assert 'action="/do/rtacct_use"' in rt and 'name="kind" value="codex"' in rt


async def test_login_popup_pty_flow(env):
    r = await env.post("/do/account_login_start", {"label": "Dự phòng", "next": "/settings/accounts?m=login&kind=claude"})
    assert r.status_code == 303 and r.headers["location"] == "/settings/accounts?m=login&kind=claude"
    page = (await get(env, r.headers["location"])).text
    assert 'data-modal-autoopen="/settings/accounts/m/login?kind=claude"' in page
    p = (await get(env, "/settings/accounts/m/login?kind=claude", headers=HX)).text
    link = re.search(r'href="(https://claude\.ai/[^"]+)"', p)
    assert link and link.group(1).replace("&amp;", "&") == LOGIN_URL
    tag = re.search(r'<input name="code"[^>]*>', p).group(0)
    assert 'type="password"' in tag and "value=" not in tag
    r = await env.post("/do/account_login_finish", {"login_id": "L1", "code": CODE, "next": "/settings/accounts"})
    assert r.status_code == 303
    no_leak(env)
    # codex: lượt đang chờ → popup tự làm mới (htmx every 3s) và hiện link + mã
    env.rt.data["codex"]["login"] = {"state": "pending", "url": "https://auth.openai.com/codex/device", "code": "ABCD-EFGHI", "label": "Mới",
                                     "new": True}
    s = (await get(env, "/settings/accounts")).text
    assert 'data-modal-autoopen="/settings/accounts/m/login?kind=codex"' in s
    p = (await get(env, "/settings/accounts/m/login?kind=codex", headers=HX)).text
    assert "ABCD-EFGHI" in p and 'hx-trigger="every 3s"' in p and 'hx-target="#modal-body"' in p


async def test_usage_popup_numbers_and_svg(env):
    now = datetime.now(timezone.utc)
    seed(env.hub, now)
    p = (await get(env, "/settings/accounts/m/usage?key=claude%3Aa_11111111&label=C%C3%B4ng+ty&days=7", headers=HX)).text
    assert "Chi tiết sử dụng — Claude «Công ty»" in p
    assert "<svg" in p and p.count('class="bar') >= 1 and "<script" not in p and 'style="' not in p
    assert "2 lần đóng cổng" in p and "1 run dừng vì hạn mức" in p and 'href="/agents/ag1"' in p
    assert "1.75" in p  # chi phí 7 ngày
    sub = (await get(env, "/settings/accounts/m/usage?key=codex%3Amachine", headers=HX)).text
    assert "gói thuê bao" in sub
    loc = (await get(env, "/settings/accounts/m/usage?key=ollama", headers=HX)).text
    assert "0 USD (local)" in loc


# ============================================================================ gợi ý đổi tài khoản
def _card(gate, accounts):
    return {"kind": "claude", "label": "Claude", "gate": gate, "active": accounts[0], "accounts": accounts}


def test_suggestion_logic():
    now = time.time()
    iso = lambda t: datetime.fromtimestamp(t, tz=timezone.utc).isoformat()  # noqa: E731
    cur = {"id": "a_1", "label": "Công ty", "active": True, "usable": False, "can_use": False}
    ok = {"id": "a_2", "label": "Cá nhân", "active": False, "usable": True, "can_use": True}
    bad = {"id": "a_3", "label": "Hỏng", "active": False, "usable": False, "can_use": True}
    long_gate = {"until": iso(now + 2 * 3600), "set_at": iso(now - 60)}  # còn đóng > 1 giờ
    old_gate = {"until": iso(now + 600), "set_at": iso(now - 2 * 3600)}  # đã đóng > 1 giờ
    short_gate = {"until": iso(now + 600), "set_at": iso(now - 300)}  # vừa đóng, sắp mở
    s = AP.suggestions([_card(long_gate, [cur, bad, ok])], now)
    assert len(s) == 1 and s[0]["target"]["id"] == "a_2"
    assert AP.suggestions([_card(old_gate, [cur, ok])], now)[0]["target"]["id"] == "a_2"
    assert AP.suggestions([_card(short_gate, [cur, ok])], now) == []
    assert AP.suggestions([_card(long_gate, [cur, bad])], now) == []  # không còn tài khoản dùng được → không gợi ý
    assert AP.suggestions([_card({"until": iso(now - 5), "set_at": iso(now - 9000)}, [cur, ok])], now) == []  # cổng đã mở
    assert AP.suggestions([_card(None, [cur, ok])], now) == []


async def test_suggestion_banner_on_page_never_auto_switch(env):
    now = datetime.now(timezone.utc)
    seed(env.hub, now)  # cổng a_11111111 (đang dùng) đóng 1 giờ trước, còn 2 giờ; a_22222222 còn quota (cổng trong state đã hết)
    s = (await get(env, "/settings/accounts")).text
    b = re.search(r'id="acct-suggest-claude".*?</div>', s, re.S)
    assert b and "Cá nhân" in b.group(0) and 'href="/settings/accounts/m/use?kind=claude&amp;id=a_22222222"' in b.group(0)
    assert env.acc.active == "a_11111111" and not [n for n, _ in env.acc.calls if n == "account.use"]  # chỉ gợi ý, không tự đổi
    claude = re.search(r'id="acct-card-claude".*?</section>', s, re.S).group(0)
    assert "<meter" in claude and "5 giờ" in claude and "7 ngày" in claude  # cửa sổ Claude từ rate_limit_by_account.windows


def test_dispatcher_stores_claude_windows(hub):
    from cfharness.events import make_event

    hub.dispatcher._on_rate_limit(make_event("ratelimit.update", None, {"rate_limit_info": {
        "status": "allowed", "rateLimitType": "five_hour", "unifiedWindows": {"five_hour": {"utilization": 0.29, "resetsAt": 1792324800},
                                                                              "seven_day": {"utilization": 0.28, "resetsAt": 1792818000}}}}))
    st = next(iter((hub.store.state_get("rate_limit_by_account") or {}).values()))
    assert st["windows"] == {"five_hour": {"utilization": 0.29, "resets_at": 1792324800}, "seven_day": {"utilization": 0.28, "resets_at": 1792818000}}
