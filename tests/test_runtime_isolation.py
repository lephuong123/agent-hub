"""Run codex/grok KHÔNG đụng trạng thái của tài khoản Claude (plan-runtime-codex-grok-connectors-audit §C PR-3, P0 ca 6):
- `runs.account_id` = `<kind>:<tài khoản Đang dùng của runtime>`;
- hạn mức Codex (`account/rateLimits/updated`) dịch sang `rate_limit_info` chung, ghi vào cổng/trạng thái của khoá codex — không đè
  `rate_limit` / `rate_limit_by_account` của Claude; cổng codex chỉ chặn agent codex;
- lỗi "not logged in" của codex không dựng `auth_block` (chặn mọi run).
Codex giả: tests/fake_codex_appserver.py. Không gọi model.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cfharness.runtime.accounts import key_kind, run_account_key
from cfharness.runtime.codex import rate_limit_info

HERE = Path(__file__).parent
FAKE_CODEX = HERE / "fake_codex_appserver.py"


def test_rate_limit_info_translation():
    ok = rate_limit_info({"primary": {"usedPercent": 5, "resetsAt": 100}, "secondary": {"usedPercent": 1, "resetsAt": 200}})
    assert ok["status"] == "allowed" and ok["utilization"] == 0.05 and ok["rateLimitType"] == "codex_primary"
    warn = rate_limit_info({"primary": {"usedPercent": 85, "resetsAt": 100}})
    assert warn["status"] == "allowed_warning"
    full = rate_limit_info({"rateLimitReachedType": "secondary", "primary": {"usedPercent": 60, "resetsAt": 100},
                            "secondary": {"usedPercent": 100, "resetsAt": 900}})
    assert full["status"] == "rejected" and full["resetsAt"] == 900 and full["rateLimitType"] == "codex_secondary"
    assert full["codex"]["secondary"]["usedPercent"] == 100  # giữ bản gốc
    assert rate_limit_info({})["status"] == "allowed"


def test_account_keys(tmp_path):
    assert run_account_key(tmp_path, "codex") == "codex:_none"  # chưa có tài khoản (không còn "machine")
    assert key_kind("codex:machine") == "codex" and key_kind("grok:a_12345678") == "grok"
    assert key_kind("machine") is None and key_kind("a_12345678") is None and key_kind(None) is None and key_kind("x:y") is None


@pytest.fixture
def codex_hub(hub_home, tmp_path, monkeypatch):
    from conftest import fake_cli

    from cfharness.hub import Hub

    monkeypatch.setenv("FAKE_CODEX_LOG", str(tmp_path / "codex.log"))
    h = Hub(hub_home)
    h.config.set("runtime.codex.binary", str(fake_cli(tmp_path, FAKE_CODEX, "codex")))
    h.start()
    h.agents.create({"id": "gpt", "name": "GPT", "runtime": "codex"})
    h.agents.create({"id": "cl", "name": "CL"})
    yield h
    h.store.close()


@pytest.mark.asyncio
async def test_codex_usage_limit_gates_only_codex_account(codex_hub):
    h = codex_hub
    before = (h.store.state_get("rate_limit"), h.store.state_get("rate_limit_by_account"), h.store.state_get("rate_limit_gate"))
    run = h.runs.submit("gpt", "please limit")
    final = await h.runs.wait(run["id"], 60)
    assert final["outcome"] == "rate_limited", final
    assert final["account_id"] is None and final["account_key"] == "codex:_none" and final["runtime"] == "codex"
    # trạng thái/cổng Claude KHÔNG đổi (trước đây event của codex ghi `throttled=false` đè lên tài khoản Claude)
    by_acct = h.store.state_get("rate_limit_by_account") or {}
    assert set(by_acct) <= {"codex:_none"} | set((before[1] or {}))
    assert by_acct["codex:_none"]["status"] == "rejected" and by_acct["codex:_none"]["throttled"] is True
    assert h.store.state_get("rate_limit") == before[0] and h.store.state_get("rate_limit_gate") == before[2]
    d = h.dispatcher
    assert d.gate_until() is None  # cổng tài khoản Claude mở
    g = d.gate_until("codex:_none")
    assert g is not None and g > datetime.now(timezone.utc) + timedelta(minutes=50)
    # cổng codex chặn agent codex, không chặn agent Claude; model local không bị cổng nào
    assert d._runtime_gate("gpt", "cloud", None) == g
    assert d._runtime_gate("cl", "cloud", None) is None
    assert d._runtime_gate("gpt", "ollama", None) is None
    assert h.runs.auth_block is None


@pytest.mark.asyncio
async def test_codex_not_logged_in_does_not_block_hub(codex_hub):
    h = codex_hub
    run = h.runs.submit("gpt", "nologin please")
    final = await h.runs.wait(run["id"], 60)
    assert final["outcome"] == "failed", final
    assert h.runs.auth_block is None  # trước đây: cờ chặn MỌI run (kể cả Claude) tới khi `claude auth status` ổn
    assert "Tài khoản AI" in (final["error"] or "")


@pytest.mark.asyncio
async def test_codex_run_has_no_claude_config_dir(codex_hub, monkeypatch):
    """Run codex không giữ phiên/thư mục cấu hình Claude → `account rm`/đăng xuất claude.ai không bị từ chối nhầm (P0 C5)."""
    h = codex_hub
    seen = {}
    orig = type(h.runs).runtime

    def spy(self, kind=None):
        rt = orig(self, kind)
        if kind == "codex":
            start = rt.start

            async def wrapped(spec):
                seen["dir"] = spec.claude_config_dir
                return await start(spec)
            rt.start = wrapped
        return rt
    monkeypatch.setattr(type(h.runs), "runtime", spy)
    run = h.runs.submit("gpt", "say hi")
    final = await h.runs.wait(run["id"], 60)
    assert final["outcome"] == "completed", final
    assert seen.get("dir") is None


def test_codex_account_switch_keys_follow_runtime(codex_hub):
    """`active_account_for` so cùng runtime: run codex không bị coi là "người đã đổi tài khoản Claude"."""
    d = codex_hub.dispatcher
    assert d.active_account_for("codex:_none") == "codex:_none"
    assert d.active_account_for("machine") == d.active_account()
    _ = time  # noqa
