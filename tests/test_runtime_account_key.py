"""PR-D0 — tài khoản theo runtime (migration v44: `runs.runtime` + `runs.account_key`).

- run codex/grok: `account_key = <kind>:<tài khoản Đang dùng của runtime>`, `account_id` NULL (không bao giờ là tài khoản Claude);
- run Claude: `account_key = claude:<id>` (`_default` khi chưa cấu hình), `account_id` = id trần như trước;
- hạn mức của run codex không đóng/mở cổng Claude, không đổi trạng thái tài khoản Claude; cổng codex chỉ chặn agent codex;
- chi phí "hôm nay" của tài khoản Claude không cộng run codex/grok; `cost_breakdown(by=account|runtime)`;
- backfill v44 trên DB v43.
ScriptedRuntime (runtime tiêm vào mang runtime của agent) — không gọi model.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from m3_fake import ScriptedRuntime

from cfharness.events import make_event
from cfharness.hub import Hub
from cfharness.reports import cost_breakdown
from cfharness.runtime.accounts import claude_account_key, gate_key
from cfharness.store import MIGRATIONS, Store

CODEX_ACCT = "a_0c0dec01"


@pytest.fixture
def hub(hub_home):
    h = Hub(hub_home, runtime=ScriptedRuntime(lambda spec: {}))
    h.store.state_set("claude_account_active", "a_one")
    # codex: tài khoản Đang dùng ≠ machine (accounts.json của runtime/accounts.py)
    root = h.paths.home / "runtime-accounts"
    root.mkdir(parents=True, exist_ok=True)
    (root / "accounts.json").write_text(json.dumps({"codex": {"active": CODEX_ACCT, "accounts": [{"id": CODEX_ACCT, "label": "Công ty"}]}}),
                                        encoding="utf-8")
    h.start()
    h.agents.create({"id": "gpt", "name": "GPT", "runtime": "codex"})
    h.agents.create({"id": "gk", "name": "Grok", "runtime": "grok"})
    h.agents.create({"id": "cl", "name": "CL"})
    yield h
    h.runs.shutting_down = True
    h.store.close()


def test_key_helpers():
    assert claude_account_key("a_1234abcd") == "claude:a_1234abcd" and claude_account_key(None) == "claude:_default"
    assert gate_key("claude:a_1234abcd") == "a_1234abcd" and gate_key("claude:machine") == "machine"
    assert gate_key("codex:machine") == "codex:machine" and gate_key(None) is None and gate_key("") is None


@pytest.mark.asyncio
async def test_runs_record_runtime_and_account_key(hub):
    rc = await hub.runs.wait(hub.runs.submit("gpt", "hi")["id"], 30)
    rg = await hub.runs.wait(hub.runs.submit("gk", "hi")["id"], 30)
    rl = await hub.runs.wait(hub.runs.submit("cl", "hi")["id"], 30)
    assert (rc["runtime"], rc["account_key"], rc["account_id"]) == ("codex", f"codex:{CODEX_ACCT}", None)
    assert (rg["runtime"], rg["account_key"], rg["account_id"]) == ("grok", "grok:machine", None)
    assert (rl["runtime"], rl["account_key"], rl["account_id"]) == ("claude", "claude:a_one", "a_one")
    hub.store.state_set("claude_account_active", None)
    r0 = await hub.runs.wait(hub.runs.submit("cl", "hi")["id"], 30)
    assert (r0["account_key"], r0["account_id"]) == ("claude:_default", None)
    d = hub.dispatcher
    assert d.account_of_run(rc["id"]) == f"codex:{CODEX_ACCT}" and d.account_of_run(rl["id"]) == "a_one"
    assert d.account_of_run(r0["id"]) == "_default"


@pytest.mark.asyncio
async def test_codex_rate_limit_never_touches_claude_gate(hub):
    d = hub.dispatcher
    rl = await hub.runs.wait(hub.runs.submit("cl", "hi")["id"], 30)
    rc = await hub.runs.wait(hub.runs.submit("gpt", "hi")["id"], 30)
    # cổng Claude đang đóng (hạn mức thật của tài khoản Claude)
    claude_reset = int(time.time()) + 7200
    hub.publish(make_event("ratelimit.update", "cl", {"rate_limit_info": {"status": "rejected", "resetsAt": claude_reset}},
                           run_id=rl["id"], source="claude"))
    claude_gate = d.gate_until()
    assert claude_gate is not None
    claude_state = (hub.store.state_get("rate_limit"), (hub.store.state_get("rate_limit_by_account") or {}).get("a_one"),
                    hub.store.state_get("rate_limit_gate"))
    # codex báo "allowed" → KHÔNG mở cổng Claude, KHÔNG đè trạng thái Claude
    hub.publish(make_event("ratelimit.update", "gpt", {"rate_limit_info": {"status": "allowed", "utilization": 0.01}},
                           run_id=rc["id"], source="codex"))
    assert d.gate_until() == claude_gate
    assert (hub.store.state_get("rate_limit"), (hub.store.state_get("rate_limit_by_account") or {}).get("a_one"),
            hub.store.state_get("rate_limit_gate")) == claude_state
    # codex hết hạn mức → chỉ cổng codex đóng; chặn agent codex, không chặn agent Claude (khi cổng Claude mở)
    codex_reset = int(time.time()) + 3600
    hub.publish(make_event("ratelimit.update", "gpt", {"rate_limit_info": {"status": "rejected", "resetsAt": codex_reset}},
                           run_id=rc["id"], source="codex"))
    gates = hub.store.state_get("rate_limit_gates") or {}
    assert set(gates) == {"a_one", f"codex:{CODEX_ACCT}"}
    assert d.gate_until() == claude_gate  # cổng Claude giữ hạn của chính nó
    codex_gate = d.gate_until(f"codex:{CODEX_ACCT}")
    assert codex_gate is not None and abs((codex_gate - datetime.fromtimestamp(codex_reset, tz=timezone.utc)).total_seconds()) < 1
    assert d._runtime_gate("gpt", "cloud", None) == codex_gate
    assert d._runtime_gate("cl", "cloud", None) is None
    assert d._runtime_gate("gk", "cloud", None) is None  # tài khoản grok khác — cổng codex không chặn
    assert hub.store.state_get("rate_limit_gate")["account"] == "a_one"


@pytest.mark.asyncio
async def test_claude_rate_limit_still_gates_claude(hub):
    d = hub.dispatcher
    rl = await hub.runs.wait(hub.runs.submit("cl", "hi")["id"], 30)
    reset = int(time.time()) + 1800
    hub.publish(make_event("ratelimit.update", "cl", {"rate_limit_info": {"status": "rejected", "resetsAt": reset}},
                           run_id=rl["id"], source="claude"))
    g = d.gate_until()
    assert g is not None and g > datetime.now(timezone.utc) + timedelta(minutes=20)
    assert set(hub.store.state_get("rate_limit_gates")) == {"a_one"}
    assert hub.store.state_get("rate_limit")["status"] == "rejected"
    assert d._runtime_gate("gpt", "cloud", g) is None  # cổng Claude không chặn agent codex


@pytest.mark.asyncio
async def test_claude_usage_and_cost_breakdown(hub):
    rc = await hub.runs.wait(hub.runs.submit("gpt", "hi")["id"], 30)
    rl = await hub.runs.wait(hub.runs.submit("cl", "hi")["id"], 30)
    hub.store.update_run(rc["id"], {"cost_usd": 2.5})
    hub.store.update_run(rl["id"], {"cost_usd": 0.75})
    cost, _ = hub.accounts._usage("a_one")
    assert cost == pytest.approx(0.75)  # run codex không bao giờ cộng vào tài khoản Claude
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    by_acct = {r["account"]: r["cost_usd"] for r in cost_breakdown(hub.store.conn, since, "account")}
    assert by_acct[f"codex:{CODEX_ACCT}"] == pytest.approx(2.5) and by_acct["claude:a_one"] == pytest.approx(0.75)
    by_rt = {r["runtime"]: r["cost_usd"] for r in cost_breakdown(hub.store.conn, since, "runtime")}
    assert by_rt["codex"] == pytest.approx(2.5) and by_rt["claude"] == pytest.approx(0.75)


def test_migration_v44_backfill(tmp_path, monkeypatch):
    import cfharness.store as store_mod

    db = tmp_path / "hub.db"
    monkeypatch.setattr(store_mod, "MIGRATIONS", MIGRATIONS[:43])
    s = Store(db)
    assert s.schema_version == 43
    now = "2026-12-01T00:00:00Z"
    for aid, rt in (("cl", None), ("gpt", "codex"), ("swapped", "codex")):
        s.conn.execute("INSERT INTO agents (id, name, home_path, runtime, created_at, updated_at) VALUES (?,?,?,?,?,?)", (aid, aid, "/x", rt, now, now))

    def run(rid, agent, account_id, argv=None, provider=None, started=True):
        s.conn.execute("INSERT INTO runs (id, agent_id, kind, prompt, status, queued_at, started_at, ended_at, session_id, account_id, "
                       "argv_redacted, provider, cost_usd) VALUES (?,?,'adhoc','p','completed',?,?,?,?,?,?,?,1.0)",
                       (rid, agent, now, now if started else None, now if started else None, f"s_{rid}", account_id,
                        json.dumps(argv) if argv else None, provider))

    run("r_claude", "cl", "a_one", ["/usr/local/bin/claude", "-p"])
    run("r_claude_unset", "cl", None, ["/usr/local/bin/claude", "-p"])
    run("r_local", "cl", None, ["/usr/local/bin/claude", "-p"], provider="ollama")
    run("r_codex_new", "gpt", "codex:machine", ["/opt/homebrew/bin/codex", "app-server"])
    run("r_codex_old", "gpt", "a_one", ["/opt/homebrew/bin/codex", "app-server"])  # bản cũ: tài khoản Claude ghi nhầm
    run("r_swapped_claude", "swapped", "a_one", ["/usr/local/bin/claude", "-p"])  # agent nay là codex nhưng run này chạy claude
    run("r_queued", "gpt", None, started=False)
    s.close()

    monkeypatch.setattr(store_mod, "MIGRATIONS", MIGRATIONS)
    s2 = Store(db)
    assert s2.schema_version == len(MIGRATIONS) >= 44
    got = {r[0]: (r[1], r[2], r[3]) for r in s2.conn.execute("SELECT id, runtime, account_key, account_id FROM runs")}
    assert got["r_claude"] == ("claude", "claude:a_one", "a_one")
    assert got["r_claude_unset"] == ("claude", "claude:_default", None)
    assert got["r_local"] == ("claude", None, None)
    assert got["r_codex_new"] == ("codex", "codex:machine", None)
    assert got["r_codex_old"] == ("codex", None, None)  # tài khoản codex không biết → NULL; account_id nhầm bị gỡ
    assert got["r_swapped_claude"] == ("claude", "claude:a_one", "a_one")
    assert got["r_queued"] == (None, None, None)
    idx = {r[1] for r in s2.conn.execute("PRAGMA index_list(runs)")}
    assert "runs_account_key" in idx
    # chạy lại an toàn
    store_mod.migrate_v44_runs_account_key(s2.conn)
    s2.close()
