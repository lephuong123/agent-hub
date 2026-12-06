"""S6b plan-studio-portal §6b.2: addon áp trong hub (daemon IN-PROCESS + FakeRuntime, không claude/mạng).

Ca đỏ: chế độ portal không có `ai.claude`/`ai.byok` mà chạy cloud → Blocked; hết hạn (portal đẩy bản không còn addon) → Blocked lại;
chủ Studio/agent sửa tay `policy/entitlements.json` → integrity khôi phục; `tools.web`/`tools.office` tắt → gỡ khỏi run; trần
`ai.runs_per_day` theo người; BYOK chỉ chủ Studio và chỉ khi có addon; kênh chat bị chặn khi `integrations.chat` tắt; hub local không đổi gì.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from cfharness.rpc import RpcError
from cfharness.studio import entitlements as E

from test_studio_roles import ADMIN, MEM, OWNER, env  # noqa: F401 — fixture daemon in-process dùng chung

ROSTER = [(OWNER, "owner"), (ADMIN, "admin"), (MEM, "member")]
AGENT = {"config": {"id": "w1", "name": "W1", "model": "haiku"}}


def ent(env, studio: dict | None = None, people: dict | None = None, seq: int = 1) -> None:
    env.hub.studio.write_entitlements(json.dumps({"v": 1, "seq": seq, "entitlements": {"studio": studio or {}, "people": people or {}}}))


async def portal(env, studio: dict | None = None, people: dict | None = None) -> None:
    env.portal(ROSTER)
    ent(env, studio, people)
    await env.human("agent.create", AGENT)


# ============================================================================ hình dạng + cổng AI cloud
def test_validate_shape_strict():
    ok = E.validate({"studio": {"ai.claude": "ca_1", "tools.web": False}, "people": {"acc_member01": {"ai.runs_per_day": 3}}})
    assert ok["studio"]["tools.web"] is False
    for bad in ({"studio": {"khong.co": 1}}, {"studio": {"ai.runs_per_day": 3}}, {"people": {"acc_x": {"tools.web": True}}},
                {"studio": {"tools.web": "yes"}}, {"studio": {"ai.priority": 9}}, {"studio": {}, "khac": {}}, ["x"]):
        with pytest.raises(Exception):
            E.validate(bad)


async def test_cloud_blocked_without_ai_claude_then_allowed(env):
    await portal(env, {"ai.claude": None})
    e = await env.web_err(MEM, "member", "run.start", {"agent": "w1", "prompt": "hi"})
    assert e.data.get("reason") == "no_cloud_ai" and "AI cloud" in e.message
    # người của máy (CLI) cũng không vượt được cổng AI cloud của Studio
    with pytest.raises(RpcError):
        await env.human("run.start", {"agent": "w1", "prompt": "hi"})
    ent(env, {"ai.claude": "ca_abc"}, seq=2)
    run = await env.web(MEM, "member", "run.start", {"agent": "w1", "prompt": "hi"})
    assert run["id"]
    # hết hạn: portal đẩy bản không còn ai.claude → chặn lại ngay
    ent(env, {"ai.claude": None}, seq=3)
    assert (await env.web_err(MEM, "member", "run.start", {"agent": "w1", "prompt": "x"})).data["reason"] == "no_cloud_ai"
    # ai.byok cũng mở AI cloud
    ent(env, {"ai.byok": True}, seq=4)
    assert (await env.web(MEM, "member", "run.start", {"agent": "w1", "prompt": "y"}))["id"]


async def test_missing_or_corrupt_entitlements_fail_closed(env):
    await portal(env, {"ai.claude": "ca_1"})
    p = env.paths.home / "policy" / "entitlements.json"
    p.write_text("{hỏng")
    env.hub.integrity.check()  # bản chuẩn khôi phục lại file hợp lệ
    assert E.cloud_allowed(env.hub)
    p.unlink()
    assert not E.cloud_allowed(env.hub)  # thiếu file trong chế độ portal → mặc định mã (không AI cloud)


async def test_background_oneshot_never_cloud_without_ai_addon(env):
    """Review S6b: việc nền một lượt (graph_extract, eval_judge, curator…) đi `ProviderRouting.oneshot` → `runtime.oneshot` — không qua
    `submit_gate`; Studio không có ai.claude/ai.byok thì phải local hoặc bỏ lượt, KHÔNG BAO GIỜ cloud."""
    from cfharness import provider_routing as PR

    calls: list = []

    class _RT:
        async def oneshot(self, req):
            calls.append(req)
            return object()

    await portal(env, {"ai.claude": None})
    routing = env.hub.routing
    for kind in ("graph_extract", "eval_judge", "curator", "review"):
        r = routing.route(kind)
        assert r.provider != "cloud", (kind, r)
    res, r = await routing.oneshot("graph_extract", _RT(), object())
    assert res is None and r.skip and not calls
    # không có bộ định tuyến (hub tối giản) cũng không cloud
    class _H:
        routing = None
        config, paths, store, studio = env.hub.config, env.hub.paths, env.hub.store, env.hub.studio

    res, r = await PR.routed_oneshot(_H(), "graph_extract", _RT(), object())
    assert res is None and r.skip and not calls
    # có addon → cloud như trước
    ent(env, {"ai.claude": "ca_1"}, seq=2)
    res, r = await routing.oneshot("graph_extract", _RT(), object())
    assert r.provider == "cloud" and len(calls) == 1


async def test_owner_hand_edit_restored_by_integrity(env):
    await portal(env, {"ai.claude": None, "tools.web": False})
    p = env.paths.home / "policy" / "entitlements.json"
    d = json.loads(p.read_text())
    d["entitlements"]["studio"]["ai.claude"] = "tu-cap"
    d["entitlements"]["studio"]["tools.web"] = True
    p.write_text(json.dumps(d))
    env.hub.integrity.check()
    back = json.loads(p.read_text())["entitlements"]["studio"]
    assert back["ai.claude"] is None and back["tools.web"] is False
    assert not E.cloud_allowed(env.hub)


# ============================================================================ tool + hạn mức
async def test_tools_removed_from_run(env):
    await portal(env, {"ai.claude": "ca_1", "tools.web": False, "tools.office": False})
    tp = {"allowed_tools": ["Read", "WebFetch", "WebSearch(*)", "mcp__hub-self__office_convert"], "disallowed_tools": []}
    deny = E.tool_policy(env.hub, tp)
    assert set(deny) == {"WebFetch", "WebSearch", "mcp__hub-self__office_convert"}
    assert tp["allowed_tools"] == ["Read"] and set(tp["disallowed_tools"]) == set(deny)
    run = await env.web(MEM, "member", "run.start", {"agent": "w1", "prompt": "hi"})
    rt = env.hub.runs.runtime()
    for _ in range(200):
        if any(s.run_id == run["id"] for s in rt.started):
            break
        await asyncio.sleep(0.02)
    spec = next(s for s in rt.started if s.run_id == run["id"])
    dis = spec.tool_policy.get("disallowed_tools") or []
    assert "WebFetch" in dis and "WebSearch" in dis and "mcp__hub-self__office_convert" in dis
    assert not any(str(t).startswith("WebFetch") for t in spec.tool_policy.get("allowed_tools") or [])
    assert not E.mcp_allowed(env.hub) and not E.office_allowed(env.hub)


async def test_runs_per_day_quota_per_person(env):
    await portal(env, {"ai.claude": "ca_1"}, {MEM: {"ai.runs_per_day": 2}})
    for i in range(2):
        await env.web(MEM, "member", "run.start", {"agent": "w1", "prompt": f"lượt {i}"})
    e = await env.web_err(MEM, "member", "run.start", {"agent": "w1", "prompt": "lượt 3"})
    assert e.data["reason"] == "ai_runs_per_day" and e.data["limit"] == 2
    # người khác trong Studio vẫn chạy (theo người, mặc định 50)
    assert (await env.web(ADMIN, "admin", "run.start", {"agent": "w1", "prompt": "x"}))["id"]
    assert E.runs_today(env.hub, MEM) == 2


# ============================================================================ BYOK + kênh chat
async def test_byok_owner_only_and_requires_addon(env):
    await portal(env, {"ai.claude": None, "ai.byok": False})
    e = await env.web_err(OWNER, "owner", "secret.set", {"name": "ANTHROPIC_API_KEY", "value": "sk-ant-api03-" + "k" * 40})
    assert "khoá API" in e.message
    ent(env, {"ai.byok": True}, seq=2)
    e = await env.web_err(ADMIN, "admin", "secret.set", {"name": "ANTHROPIC_API_KEY", "value": "sk-ant-api03-" + "k" * 40})
    assert "Chủ Studio" in e.message
    await env.web(OWNER, "owner", "secret.set", {"name": "ANTHROPIC_API_KEY", "value": "sk-ant-api03-" + "k" * 40})
    assert E.byok_on(env.hub) and env.hub.secrets.get("ANTHROPIC_API_KEY")
    # thu hồi ai.byok qua đồng bộ của portal → khoá của chủ bị gỡ
    r = await env.human("studio.entitlements_sync", {"seq": 5, "entitlements": {"studio": {"ai.byok": False}}})
    assert r["byok_removed"] is True and not env.hub.secrets.get("ANTHROPIC_API_KEY")


def test_byok_env_only_without_oauth(tmp_path):
    from cfharness.runtime.claude_cli import byok_key

    class S:
        def __init__(self, d):
            self.d = d

        def get(self, n):
            return self.d.get(n)

    assert byok_key(S({"ANTHROPIC_API_KEY": " sk-x "})) == "sk-x"
    assert byok_key(S({})) is None and byok_key(None) is None


async def test_chat_blocked_without_integrations_chat(env):
    await portal(env, {"ai.claude": "ca_1", "integrations.chat": False})
    e = await env.web_err(OWNER, "owner", "telegram.disable", {})
    assert "Telegram" in e.message or "chat" in e.message.lower()
    # đọc trạng thái vẫn được
    assert isinstance(await env.web(OWNER, "owner", "telegram.status", {}), dict)


# ============================================================================ hub local: không áp gì
async def test_local_hub_unaffected(env):
    await env.human("agent.create", AGENT)
    assert E.cloud_allowed(env.hub) and E.tool_policy(env.hub, {"allowed_tools": ["WebFetch"]}) == []
    assert E.rpc_block(env.hub, "telegram.disable", {}, role="viewer") is None and not E.byok_on(env.hub)
    assert (await env.human("run.start", {"agent": "w1", "prompt": "hi"}))["id"]
    assert E.submit_gate(env.hub, "cloud", "adhoc") is None
