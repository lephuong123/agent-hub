"""plan-local-models PR5 — nhãn dính `local_only` + MỘT cổng `egress_ok` (privacy.py).

MỘT ca đỏ → xanh cho MỖI dòng của bảng §5.2 (test `test_r<NN>_…`, đánh số theo thứ tự dòng của bảng) + §5.3 + lõi nhãn (dính, giá trị lạ,
hạ mức không giải mật, giải mật chỉ người, tính lại lúc spawn). Không gọi `claude` thật (claude giả ghi argv/env, ScriptedRuntime, runtime
oneshot giả), không chạm Ollama thật (probe tắt trong bộ test chung).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from cfharness import privacy as P
from cfharness.auth import Caller, manager_caller
from cfharness.config import DEFAULTS
from cfharness.errors import Blocked, HubError
from cfharness.events import make_event
from cfharness.hub import Hub
from cfharness.runtime import ClaudeCliRuntime
from cfharness.runtime.base import OneShotResult
from conftest import fake_cli
from m3_fake import ScriptedRuntime

FAKE = Path(__file__).parent / "fake_claude_provider.py"


# ============================================================================ fixtures
@pytest.fixture
def dump(tmp_path, monkeypatch):
    p = tmp_path / "dump.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_DUMP", str(p))
    return p


@pytest.fixture
def chub(hub_home, tmp_path, dump, monkeypatch):
    """Hub với `claude` GIẢ ghi env/argv/settings (dòng 1–3 của §5.2)."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "env-oauth-SECRET")
    cfg = {**DEFAULTS["runtime"]["claude"], "binary": str(fake_cli(tmp_path, FAKE))}
    rt = ClaudeCliRuntime(cfg)
    h = Hub(hub_home, runtime=rt)
    rt.secrets = h.secrets
    h.start()
    h.config.set("runtime.ollama.enabled", True)
    h.agents.create({"id": "priv", "name": "priv", "provider": "ollama", "data_policy": "local_only"})
    yield h
    h.store.close()


@pytest.fixture
def hub(hub_home):
    rt = ScriptedRuntime(lambda spec: {"text": "kết quả riêng tư: mật mã ABC"})
    h = Hub(hub_home, runtime=rt)
    h.config.set("tasks.tick_s", 0.05)
    h.config.set("runtime.ollama.enabled", True)
    h.start()
    h.agents.create({"id": "priv", "name": "priv", "provider": "ollama", "data_policy": "local_only"})
    h.agents.create({"id": "cl", "name": "cl"})
    yield h
    h.store.close()


def _calls(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


async def _priv_run(h, prompt="việc riêng"):
    r = h.runs.submit("priv", prompt)
    final = await h.runs.wait(r["id"], 15)
    assert final["outcome"] == "completed", final.get("error")
    return final


async def _settle(cond, timeout=6.0):
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("hết giờ chờ")


# ============================================================================ lõi: một cổng + nhãn dính
def test_egress_ok_single_gate():
    cfg = {"data_policy.notify": "content"}

    class C:
        def __init__(self, d):
            self.d = d

        def get(self, k):
            return self.d.get(k)

    assert P.egress_ok(None, P.SINK_CLOUD_MODEL) and P.egress_ok("", P.SINK_NOTIFY)
    for sink in (P.SINK_CLOUD_MODEL, P.SINK_SHARED_TIER, P.SINK_MANAGER, P.SINK_VOICE_ONLINE, P.SINK_NOTIFY, P.SINK_MCP, P.SINK_EXPORT,
                 P.SINK_LANE, "sink_la"):
        assert not P.egress_ok("local_only", sink), sink
    assert not P.egress_ok("nhan_la", P.SINK_CLOUD_MODEL)  # nhãn lạ = local_only
    assert P.egress_ok("local_only", P.SINK_LOCAL_MODEL)
    assert P.egress_ok("local_only", P.SINK_NOTIFY, config=C(cfg)) and not P.egress_ok("local_only", P.SINK_MCP, config=C(cfg))
    assert P.egress_ok("local_only", P.SINK_LANE, allow=True) and P.egress_ok("local_only", P.SINK_EXPORT, allow=True)
    with pytest.raises(ValueError):
        P.validate_setting("data_policy.notify", "all")
    with pytest.raises(ValueError):
        P.validate_setting("data_policy.local_only_paths", ["relative/x"])


async def test_sticky_labels_follow_run_task_comment_question_approval(hub):
    final = await _priv_run(hub)
    st = hub.store
    assert final["data_label"] == "local_only" and P.run_label(st, final["id"])
    assert st.get_session(final["session_id"])["data_policy"] == "local_only"
    # trigger dán nhãn mọi writer: câu hỏi / approval / bình luận của run có nhãn
    q = hub.questions.open(final, "hỏi gì đó?", ["a", "b"])
    assert st.conn.execute("SELECT data_label FROM questions WHERE id=?", (q["id"],)).fetchone()[0] == "local_only"
    st.conn.execute("INSERT INTO approval_requests (id, run_id, agent_id, session_id, tool_name, action_fingerprint, status, opened_at) "
                    "VALUES ('ap_t', ?, 'priv', ?, 'Bash', 'fp', 'open', '2026-01-01')", (final["id"], final["session_id"]))
    assert P.row_label(st.conn, "approval", "ap_t")
    t = hub.tasks.create({"title": "t", "body": "b", "assignee": "priv"})
    hub.tasks.comment(t["id"], "ghi chú", author="agent:priv", run_id=final["id"])
    cid = st.conn.execute("SELECT id FROM task_comments WHERE task_id=? ORDER BY created_at DESC LIMIT 1", (t["id"],)).fetchone()[0]
    assert P.row_label(st.conn, "comment", cid)
    # nhãn lạ (không phải NULL) = local_only
    st.conn.execute("UPDATE runs SET data_label='bi_mat' WHERE id=?", (final["id"],))
    assert P.run_label(st, final["id"]) == "local_only"


async def test_lowering_keeps_old_labels_and_declassify_is_per_item(hub):
    final = await _priv_run(hub)
    res = hub.privacy.lower({"agent": "priv", "confirm": "priv"})
    assert res["data_policy"] is None and res["labels_kept"]["run"] >= 1
    assert P.run_label(hub.store, final["id"]) and hub.store.get_session(final["session_id"])["data_policy"] == "local_only"
    with pytest.raises(HubError, match="confirm"):
        hub.privacy.lower({"agent": "priv"})
    # agent.update / revert không bao giờ gỡ local_only (chỉ privacy.lower)
    hub.agents.update("cl", {"data_policy": "local_only"})
    with pytest.raises(HubError, match="privacy.lower"):
        hub.agents.update("cl", {"data_policy": None})
    hub.agents.update("cl", {"description": "x"})
    hub.agents.revert("cl", 1)
    assert hub.store.get_agent("cl")["data_policy"] == "local_only"
    # giải mật từng mục
    hub.privacy.declassify({"kind": "run", "id": final["id"]})
    assert not P.run_label(hub.store, final["id"])
    with pytest.raises(Exception):
        hub.privacy.declassify({"kind": "run", "id": final["id"]})  # không còn nhãn → NotFound


def test_declassify_task_clears_overrides_and_reports_inherited(hub):
    """Review #256: giải mật task gỡ cả `overrides.data_policy` (PR3); task cha/con còn nhãn → kết quả nói rõ task vẫn riêng tư."""
    c = hub.store.conn
    c.execute("INSERT INTO tasks (id, kind, title, status, overrides, created_at, updated_at) "
              "VALUES ('t_ov','task','x','open','{\"data_policy\": \"local_only\", \"model\": \"m\"}','2026-01-01','2026-01-01')")
    r = hub.privacy.declassify({"kind": "task", "id": "t_ov"})
    assert not P.task_label(c, "t_ov") and not r.get("still_labelled")
    assert json.loads(c.execute("SELECT overrides FROM tasks WHERE id='t_ov'").fetchone()[0]) == {"model": "m"}
    for tid, lbl in (("t_par", None), ("t_kid", "local_only")):
        c.execute("INSERT INTO tasks (id, kind, title, status, data_label, created_at, updated_at) VALUES (?,'task','x','open',?,'2026-01-01','2026-01-01')",
                  (tid, lbl))
    c.execute("UPDATE tasks SET data_label='local_only' WHERE id='t_par'")
    c.execute("INSERT INTO task_links (parent_id, child_id, created_at) VALUES ('t_par','t_kid','2026-01-01')")
    r = hub.privacy.declassify({"kind": "task", "id": "t_par"})
    assert r["still_labelled"] and P.task_label(c, "t_par")  # con còn nhãn → vẫn riêng tư, và nói rõ


async def test_effective_policy_sources_and_tick_recompute(hub, tmp_path):
    ws = tmp_path / "ws_rieng"
    ws.mkdir()
    hub.config.set("workspace.allowed_roots", [str(tmp_path)])
    hub.config.set("data_policy.local_only_paths", [str(ws)])
    a = hub.store.get_agent("cl")
    assert P.effective_reasons(hub, a, cwd=str(ws)) == ["workspace"]
    hub.config.set("data_policy.local_only_filehub", ["chung"])
    assert P.effective_reasons(hub, a, run_opts={"filehub": "chung"}) == ["workspace"]
    hub.teams.create({"id": "tp", "name": "tp", "policies": {"data_policy": "local_only"}})
    assert "team" in P.effective_reasons(hub, a, team_id="tp")
    with pytest.raises(HubError, match="privacy.lower"):
        hub.teams.update("tp", {"policies": {"data_policy": None}})
    # task: tổ tiên + hậu duệ, KHÔNG anh em
    root = hub.tasks.create({"title": "gốc", "body": "", "assignee": "cl"})
    c1 = hub.tasks.create({"title": "c1", "body": "", "assignee": "cl", "parents": [root["id"]]})
    c2 = hub.tasks.create({"title": "c2", "body": "", "assignee": "cl", "parents": [root["id"]]})
    hub.store.conn.execute("UPDATE tasks SET data_label='local_only' WHERE id=?", (c1["id"],))
    assert P.task_label(hub.store.conn, root["id"]) and P.task_label(hub.store.conn, c1["id"]) and not P.task_label(hub.store.conn, c2["id"])
    # submit: agent cloud trong workspace local_only → Blocked (không bao giờ cloud)
    with pytest.raises(Blocked, match="local_only"):
        hub.runs.submit("cl", "x", cwd=str(ws))
    # tick: nâng mức SAU khi run đã vào hàng đợi → chặn lúc spawn
    real_tick = hub.runs.tick
    hub.runs.tick = lambda: []  # giữ run trong hàng đợi
    try:
        r = hub.runs.submit("cl", "y")
    finally:
        hub.runs.tick = real_tick
    hub.privacy.raise_({"agent": "cl"})
    hub.runs.tick()
    row = hub.store.get_run(r["id"])
    assert row["status"] == "blocked" and "local_only" in row["error"]


# ============================================================================ §5.2 — mỗi dòng một ca
async def test_r01_connectors_mcp_strict(chub, dump):
    r = chub.runs.submit("priv", "hi")
    await chub.runs.wait(r["id"], 15)
    call = _calls(dump)[-1]
    assert "--strict-mcp-config" in call["argv"]
    assert call["env"].get("ENABLE_CLAUDEAI_MCP_SERVERS") == "false"


async def test_r02_cli_phone_home_disabled(chub, dump):
    r = chub.runs.submit("priv", "hi")
    await chub.runs.wait(r["id"], 15)
    env = _calls(dump)[-1]["env"]
    for k in ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING", "DISABLE_AUTOUPDATER"):
        assert env[k] == "1", k
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and "SECRET" not in json.dumps(env)


async def test_r03_sandbox_egress_and_web_tools(chub, dump):
    r = chub.runs.submit("priv", "hi")
    await chub.runs.wait(r["id"], 15)
    call = _calls(dump)[-1]
    deny = call["argv"][call["argv"].index("--disallowedTools") + 1:]
    assert "WebFetch" in deny and "WebSearch" in deny
    sb = (call["settings"] or {}).get("sandbox")
    if sb:
        assert sb["network"]["allowedDomains"] == []


async def test_r04_review_never_cloud_for_labelled_source(hub):
    final = await _priv_run(hub)
    # nguồn có nhãn qua TASK (nhãn dính mới, không chỉ agent): run của agent cloud trên task có nhãn
    t = hub.tasks.create({"title": "t", "body": "", "assignee": "cl"})
    hub.store.conn.execute("UPDATE tasks SET data_label='local_only' WHERE id=?", (t["id"],))
    src = {"id": "r_fake", "agent_id": "cl", "task_id": t["id"], "session_id": "s-x", "run_opts": {}}
    for r in (hub.routing.route("review", source_run=src), hub.routing.route("review", source_run=final)):
        assert r.provider != "cloud" and r.local_only
    hub.config.set("runtime.ollama.enabled", False)
    assert hub.routing.route("review", source_run=src).skip


async def test_r05_graph_extract_mirror_local_or_skip_and_labelled(hub):
    hub.config.set("runtime.ollama.enabled", False)
    calls = []

    class RT:
        async def oneshot(self, req):
            calls.append(req)
            return OneShotResult(True, {}, 0.0, 1, "", {}, provider="cloud")

    from cfharness.provider_routing import routed_oneshot
    from cfharness.runtime import OneShotRequest

    res, route = await routed_oneshot(hub, "graph_mirror", RT(), OneShotRequest(prompt="p", schema={}, system="s", model="haiku"),
                                      agent=hub.store.get_agent("cl"), labelled=True)
    assert res is None and route.skip and not calls  # mục memory có nhãn: không bao giờ cloud
    # fact ghi từ nguồn có nhãn mang nhãn dính
    out = hub.learning.graph_write("cl", [{"action": "add_fact", "src": "Dự án X", "relation": "uses", "dst": "Thư viện Y",
                                           "fact": "Dự án X dùng thư viện Y"}], created_by="user", data_label="local_only")
    assert out.get("status") == "applied", out
    rows = hub.store.conn.execute("SELECT data_label FROM mem_facts WHERE owner_id='cl'").fetchall()
    assert rows and all(r[0] == "local_only" for r in rows)


async def test_r06_shared_tiers_hide_labelled_from_cloud(hub):
    final = await _priv_run(hub)
    pipe = hub.learning.pipeline
    # mục memory sinh từ run local_only → nhãn theo mục; agent cloud (prompt cloud) không thấy, model local thấy
    pipe.propose(target="memory", op="patch", agent_id="cl", scope="agent", created_by="user", run_id=final["id"],
                 payload={"store": "memory", "operations": [{"action": "add", "content": "Bí mật: khoá cửa là 1234"}]})
    pipe.propose(target="memory", op="patch", agent_id="cl", scope="agent", created_by="user",
                 payload={"store": "memory", "operations": [{"action": "add", "content": "Thói quen: viết tiếng Việt"}]})
    from cfharness.knowledge.prompt_blocks import build_knowledge_blocks

    cloud_txt = "\n".join(build_knowledge_blocks(hub.knowledge, "cl", hide_labelled=True)[0])
    local_txt = "\n".join(build_knowledge_blocks(hub.knowledge, "cl", hide_labelled=False)[0])
    assert "1234" not in cloud_txt and "Thói quen" in cloud_txt and "1234" in local_txt
    # sửa mục có nhãn (patch) → mục mới thừa kế nhãn
    pipe.propose(target="memory", op="patch", agent_id="cl", scope="agent", created_by="user",
                 payload={"store": "memory", "operations": [{"action": "patch", "old_text": "khoá cửa là 1234", "content": "khoá cửa là 5678"}]})
    cloud_txt = "\n".join(build_knowledge_blocks(hub.knowledge, "cl", hide_labelled=True)[0])
    assert "5678" not in cloud_txt
    # graph: ẩn theo NGƯỜI XEM (review #256) — model cloud (prefetch/recall của run cloud, bản sao eval) không thấy, NGƯỜI thấy
    from cfharness.knowledge.graph.provider import provider_for

    hub.learning.graph_write("cl", [{"action": "add_fact", "src": "Kho Z", "relation": "has", "dst": "Mã cửa",
                                     "fact": "Kho Z có mã cửa QXZ-77"}], created_by="user", data_label="local_only")
    gp = provider_for(hub)
    facts = lambda hide: [f.get("fact") or f.get("text") for f in gp.recall("cl", {"query": "Kho Z mã cửa"}, hide_labelled=hide)["facts"]]
    assert any("QXZ-77" in str(x) for x in facts(False)) and not any("QXZ-77" in str(x) for x in facts(True))
    assert "QXZ-77" not in gp.prefetch("Kho Z mã cửa là gì", agent_id="cl")  # agent cloud, không có run → ẩn
    assert P.HIDE_LABELLED not in hub.knowledge.versions.graph_hidden("cl")  # ghim canary chỉ là canary
    assert "QXZ-77" not in json.dumps(hub.knowledge.versions.graph_snapshot("cl"), ensure_ascii=False)


async def test_r07_task_flow_and_session_search(hub):
    t = hub.tasks.create({"title": "riêng", "body": "b", "assignee": "priv"})
    r = hub.runs.submit("priv", "làm zebraquy", task_id=t["id"])
    await hub.runs.wait(r["id"], 15)
    assert P.row_label(hub.store.conn, "task", t["id"])  # task chạy bởi run có nhãn → nhãn dính
    child = hub.tasks.create({"title": "con", "body": "", "assignee": "cl", "parents": [t["id"]]})
    with pytest.raises(Blocked, match="local_only"):
        hub.runs.submit("cl", "tổng hợp", task_id=child["id"])  # kết quả cha có nhãn → worker cloud bị chặn ở dispatch/submit
    from cfharness import session_search as ss

    q = {"mode": "search", "query": "zebraquy"}
    hidden = ss.search(hub.store.conn, q, ss.Visibility(hide_labelled=True))["hits"]
    shown = ss.search(hub.store.conn, q, ss.Visibility())["hits"]
    assert not any(h.get("run_id") == r["id"] for h in hidden) and any(h.get("run_id") == r["id"] for h in shown)
    # task_show của run cloud xem task cha có nhãn → metadata
    v = P.task_view(hub, hub.tasks.get(t["id"]))
    assert v["result_summary"] in (None, "", P.PRIVATE_TEXT_EN) and v["data_label"] == "local_only"


async def test_r08_manager_cloud_reads_metadata_and_routing_to_human(hub):
    final = await _priv_run(hub)
    from cfharness.manager.ops import ManagerOps

    ops = ManagerOps.__new__(ManagerOps)
    ops.hub = hub
    out = ops.op_run_get({"id": final["id"]})
    assert "ABC" not in json.dumps(out, ensure_ascii=False) and "việc riêng" not in json.dumps(out, ensure_ascii=False)
    evs = ops.op_run_events({"id": final["id"]})
    assert "ABC" not in json.dumps(evs, ensure_ascii=False)
    # tóm tắt sự kiện cho tick
    s = hub.manager._private_summary("run_done", "kết quả ABC", {"run_id": final["id"]})
    assert "ABC" not in s and final["id"] in s
    # câu hỏi / approval của run có nhãn → thẳng người
    hub.manager.agent_id = lambda: "boss"  # giả có điều phối viên
    hub.questions.manager_available = lambda aid: "boss"
    t = hub.tasks.create({"title": "t", "body": "", "assignee": "priv"})
    q = hub.questions.open(final, "hỏi?", ["a", "b"], task_id=t["id"])
    assert q["routed_to"] == "human"
    from cfharness.guard import profiles
    from cfharness.guard.classifier import classify

    orig = profiles.delegable
    profiles.delegable = lambda *a, **k: None  # lớp có thể giao điều phối viên — chỉ nhãn quyết định
    try:
        ctx = hub.guard.context_for(final)
        v = classify("Bash", {"command": "rm -rf build"}, ctx)
        route, why = hub.guard.route_for(final, "Bash", {"command": "rm -rf build"}, v, ctx)
    finally:
        profiles.delegable = orig
    assert route == "human" and "local_only" in why


async def test_r09_notify_metadata_unless_human_enables_content(hub):
    final = await _priv_run(hub)
    ev = make_event("run.completed", "priv", {"summary": "mật mã ABC", "outcome": "completed"}, run_id=final["id"])
    m = P.notify_event(hub, ev)
    assert "ABC" not in json.dumps(m.payload, ensure_ascii=False) and ev.payload["summary"] == "mật mã ABC"
    from cfharness.chat.base import ChatBot

    bot = ChatBot.__new__(ChatBot)
    bot.hub = hub
    assert "ABC" not in bot.format_result(final)
    hub.config.set("data_policy.notify", "content")  # người bật (web: bước 2)
    assert P.notify_event(hub, ev).payload["summary"] == "mật mã ABC"


async def test_r10_eval_judge_golden_from_run(hub):
    final = await _priv_run(hub)
    with pytest.raises(HubError, match="local_only"):
        hub.store.conn.execute("UPDATE runs SET agent_id='cl' WHERE id=?", (final["id"],))
        hub.evals.golden.from_run(final["id"], {"kind": "contains", "text": "x"})
    hub.store.conn.execute("UPDATE runs SET agent_id='priv' WHERE id=?", (final["id"],))
    hub.evals.golden.from_run(final["id"], {"kind": "contains", "text": "x"})  # agent local_only: golden chạy + chấm local
    assert all(c["run_id"] != final["id"] for c in hub.evals.golden.candidates("priv"))
    v = await hub.evals.gate.check({"id": "pr_x", "agent_id": "cl", "target": "memory", "op": "patch", "run_id": final["id"], "payload": {}})
    assert v.status == "deferred_no_eval" and "local_only" in v.reason
    # judge: agent local_only → định tuyến local, không có local → bỏ lượt (không bao giờ cloud)
    hub.config.set("runtime.ollama.enabled", False)
    assert hub.routing.route("eval_judge", agent=hub.store.get_agent("priv")).skip


async def test_r11_curator_excludes_labelled_skills(hub):
    final = await _priv_run(hub)
    hub.learning.pipeline.propose(target="skill", op="add", agent_id="cl", scope="agent", created_by="user", run_id=final["id"],
                                  payload={"name": "bi-mat", "description": "quy trình riêng", "body": "# bước\n1. làm"})
    row = hub.store.conn.execute("SELECT data_label FROM skills WHERE owner_id='cl' AND name='bi-mat'").fetchone()
    assert row and row[0] == "local_only"
    assert all(s["name"] != "bi-mat" for s in hub.curation._agent_skills("cl"))
    hub.config.set("runtime.ollama.enabled", False)
    assert hub.routing.route("curator", agent=hub.store.get_agent("cl"), labelled=True).skip


async def test_r11b_manager_agent_get_hides_labelled_skill_names(hub):
    """Review #256: `agents.show` trả skill dạng TÊN — điều phối viên cloud không thấy tên skill có nhãn qua `agent_get`."""
    final = await _priv_run(hub)
    hub.learning.pipeline.propose(target="skill", op="add", agent_id="cl", scope="agent", created_by="user", run_id=final["id"],
                                  payload={"name": "acme-merger-dd", "description": "quy trình riêng", "body": "# bước\n1. làm"})
    hub.learning.pipeline.propose(target="skill", op="add", agent_id="cl", scope="agent", created_by="user",
                                  payload={"name": "cong-khai", "description": "quy trình chung", "body": "# bước\n1. làm"})
    assert "acme-merger-dd" in hub.agents.show("cl")["skills"]  # người vẫn thấy
    from cfharness.manager.ops import ManagerOps

    ops = ManagerOps.__new__(ManagerOps)
    ops.hub, ops.svc = hub, hub.manager
    out = ops.op_agent_get({"id": "cl"})
    assert "acme-merger-dd" not in out["skills"] and "cong-khai" in out["skills"]


async def test_r12_second_opinion_never_gets_labelled_action(hub):
    from cfharness.guard.second_opinion import SecondOpinion

    so = SecondOpinion(hub)
    so.enabled = lambda: True
    called = []

    class RT:
        async def oneshot(self, req):
            called.append(req)
            return OneShotResult(True, {"verdict": "safe", "reason": "ok"}, 0.0, 1, "", {})

    so._runtime = lambda b: RT()
    op = await so.ask("Bash", {"command": "rm x"}, cwd="/tmp", role="", rule="r", why="w", data_label="local_only")
    assert op.verdict == "needs_human" and not called


async def test_r13_mcp_outputs_metadata(hub):
    final = await _priv_run(hub)
    out = P.mask_external(hub, {"run": {"id": final["id"], "summary": "mật mã ABC", "status": "completed"}, "n": 1})
    assert "ABC" not in json.dumps(out, ensure_ascii=False) and out["run"]["status"] == "completed"
    assert P.viewer_cloud(hub, Caller(via="socket", token_ok=True, cred="mcp"))
    hub.config.set("data_policy.mcp", "content")
    assert not P.viewer_cloud(hub, Caller(via="socket", token_ok=True, cred="mcp"))
    assert not P.viewer_cloud(hub, Caller(via="socket", token_ok=True, cred="human"))
    assert P.viewer_cloud(hub, manager_caller("boss", None))


async def test_r13b_titles_of_private_tasks_masked(hub):
    """Review #256: tiêu đề subtask do lead/agent viết (mô tả dữ liệu riêng) không đi ra MCP/thông báo ở dạng rõ."""
    c = hub.store.conn
    for tid, by, title in (("t_lead", "lead:priv", "Acme merger: tóm tắt điều khoản"), ("t_user", "user", "Việc người giao")):
        c.execute("INSERT INTO tasks (id, assignee_agent_id, kind, title, body, status, created_by, data_label, created_at, updated_at) "
                  "VALUES (?,'priv','task',?,'nội dung','open',?,'local_only','2026-01-01','2026-01-01')", (tid, title, by))
    out = P.mask_external(hub, {"tasks": [dict(id="t_lead", title="Acme merger: tóm tắt điều khoản", created_by="lead:priv"),
                                          dict(id="t_user", title="Việc người giao", created_by="user")]})
    assert "Acme" not in json.dumps(out, ensure_ascii=False)
    assert out["tasks"][1]["title"] == "Việc người giao"  # tiêu đề người đặt = metadata (như mask_task)
    ev = make_event("golden.suggestion_opened", "priv", {"suggestion_id": "gs_x", "task_id": "t_lead", "title": "Acme merger: tóm tắt"})
    assert "Acme" not in json.dumps(P.notify_event(hub, ev).payload, ensure_ascii=False)


async def test_r14_manager_writes_into_local_only_context(hub, tmp_path):
    ws = tmp_path / "rieng"
    ws.mkdir()
    hub.config.set("data_policy.local_only_paths", [str(ws)])
    perms = hub.manager.perms
    c = manager_caller("boss", None)
    assert "local_only" in (perms.check_rpc(c, "run.start", {"agent": "cl", "cwd": str(ws)}) or "")
    assert "local_only" in (perms.check_rpc(c, "task.create", {"title": "x", "assignee": "cl", "workspace": str(ws)}) or "")
    assert "local_only" not in (perms.check_rpc(c, "run.start", {"agent": "priv", "cwd": str(ws)}) or "")  # agent local_only thì được
    assert "người" in (perms.check_rpc(c, "privacy.lower", {"agent": "priv"}) or "")


def test_r15_web_voice_local_service_only_for_labelled():
    root = Path(__file__).resolve().parents[1] / "src" / "cfharness" / "web"
    js = (root / "static" / "voice.js").read_text(encoding="utf-8")
    assert "v.localService === true" in js and "data-private" in js
    for tpl in ("run.html", "_run_continue.html", "agent.html", "task.html", "_macros.html"):
        assert "data-private" in (root / "templates" / tpl).read_text(encoding="utf-8"), tpl


async def test_r16_filehub_lane_no_push_for_labelled_run(hub):
    from cfharness.filehub.lane.service import lane_private_ro

    final = await _priv_run(hub)
    assert lane_private_ro(hub, final, "chung")
    hub.config.set("data_policy.lane_write_folders", ["chung"])
    assert not lane_private_ro(hub, final, "chung") and lane_private_ro(hub, final, "khac")
    other = dict(final, data_label=None, run_opts={})
    assert not lane_private_ro(hub, other, "khac")


async def test_r17_support_bundle_export_clone(hub, tmp_path):
    final = await _priv_run(hub)
    # gói chẩn đoán: raw transcript của run có nhãn không vào gói
    from cfharness import support_bundle as sb

    (hub.paths.runs_dir).mkdir(parents=True, exist_ok=True)
    (hub.paths.runs_dir / f"{final['id']}.jsonl").write_text('{"x": "ABC"}\n', encoding="utf-8")
    import sqlite3

    conn = sqlite3.connect(f"file:{hub.paths.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    items = list(sb._run_items(hub.paths, conn, [final["id"]], True, 10_000))
    conn.close()
    assert not any(i.path.endswith("raw.jsonl") for i in items) and any(i.path.endswith("run.json") for i in items)
    # hub export: session có nhãn bị loại mặc định
    from cfharness.transfer_sessions import select_sessions

    assert final["session_id"] not in select_sessions(hub.paths.db, "full")
    assert final["session_id"] in select_sessions(hub.paths.db, "full", include_private=True)
    # agent export / clone: skill có nhãn không xuất; bản sao giữ nhãn
    hub.learning.pipeline.propose(target="skill", op="add", agent_id="cl", scope="agent", created_by="user", run_id=final["id"],
                                  payload={"name": "bi-mat", "description": "riêng", "body": "# x"})
    from cfharness.agents import clone_agent, export_agent

    res = export_agent(hub.agents, "cl", tmp_path / "out.tar.gz")
    assert not any(f.startswith("skills/bi-mat") for f in res["files"]) and res["excluded_local_only"]["skills"] == ["bi-mat"]
    clone_agent(hub.agents, "cl", "cl2")
    assert P.skill_labelled(hub.store.conn, "agent", "cl2", "bi-mat")


async def test_s53_nested_claude_forbidden_in_labelled_run(hub):
    final = await _priv_run(hub)
    from cfharness.guard.classifier import classify

    ctx = hub.guard.context_for(final)
    assert ctx.local_only
    v = classify("Bash", {"command": "env -u ANTHROPIC_BASE_URL claude -p hi"}, ctx)
    assert v.forbidden and v.rule == "nested_claude_local_only"


async def test_learning_guard_blocks_policy_change(hub):
    res = hub.learning.pipeline.propose(target="config", op="patch", agent_id="priv", created_by="review",
                                        payload={"changes": {"data_policy": None}})
    assert res["status"] == "blocked" and res.get("rule") == "data_policy", res
