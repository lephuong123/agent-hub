"""plan-reply-ux C8 — /runs có cột "Việc" (link /tasks/<id>), giờ kết thúc, tự làm mới partial qua SSE `/sse/runs` (cùng mẫu
/sse/tasks); thẻ agent ở Tổng quan hiện kết quả + giờ của lượt gần nhất.

Daemon IN-PROCESS + FakeRuntime (hạ tầng của tests/test_web.py). Không gọi `claude`.
"""

from __future__ import annotations

import asyncio
import json

from starlette.requests import Request

from cfharness.web.app import runs_refresh, sse_runs

from test_web import env, until  # noqa: F401


def ev(t: str, agent: str | None = "ag0", **kw) -> dict:
    return {"type": t, "agent_id": agent, "source": "hub", "payload": {}, **kw}


# =========================================================================== bộ lọc event (hàm thuần)
def test_runs_refresh_converter():
    for t in ("run.queued", "run.started", "run.completed", "run.failed", "run.cancelled", "run.interrupted", "run.waiting_human",
              "run.resumed", "run.resume_deferred", "approval.open", "approval.waiting_human", "approval.resolved"):
        assert runs_refresh(ev(t)), t
    assert not runs_refresh(ev("run.completed", source="adapter"))  # event kết thúc của adapter bị nuốt — chỉ bản của hub
    assert not runs_refresh(ev("tool.start")) and not runs_refresh(ev("text.delta")) and not runs_refresh(ev("task.status"))
    assert runs_refresh(ev("question.open", run_id="r1")) and not runs_refresh(ev("question.open"))
    assert runs_refresh(ev("run.started"), "ag0") and not runs_refresh(ev("run.started", agent="other"), "ag0")


# =========================================================================== xác thực
async def test_runs_live_routes_need_login(env):  # noqa: F811
    for path in ("/partials/runs", "/sse/runs", "/sse/runs?agent=x"):
        assert (await env.client.get(path)).status_code == 401, path


# =========================================================================== trang + partial
async def _task_run(e) -> tuple[dict, dict]:
    e.hub.agents.create({"id": "ag0", "name": "ag0", "model": "haiku"})
    t = e.hub.tasks.create({"assignee": "ag0", "title": "Viết <b>tài liệu</b> hướng dẫn"})
    assert await until(lambda: any(r.get("task_id") == t["id"] and r["status"] not in ("queued", "running") for r in e.hub.store.list_runs()))
    run = next(r for r in e.hub.store.list_runs() if r.get("task_id") == t["id"])
    return t, run


async def test_runs_page_task_column_end_time_and_live_partial(env):  # noqa: F811
    await env.login()
    t, run = await _task_run(env)
    adhoc = env.hub.runs.submit("ag0", "việc lẻ")
    assert await until(lambda: env.hub.store.get_run(adhoc["id"])["status"] not in ("queued", "running"))
    page = (await env.client.get("/runs")).text
    assert '<th>Việc</th>' in page and '<th>Kết thúc</th>' in page
    assert 'id="runs-list" data-sse-tasks="/sse/runs" data-refresh="/partials/runs"' in page
    assert f'href="/tasks/{t["id"]}"' in page and "Viết &lt;b&gt;tài liệu&lt;/b&gt;" in page  # link việc + autoescape
    assert f'<tr data-id="{run["id"]}"' in page
    ended = env.hub.store.get_run(run["id"])["ended_at"]
    assert ended and f'<time datetime="' in page.split(f'data-id="{run["id"]}"', 1)[1].split("</tr>", 1)[0].split('data-label="Kết thúc"', 1)[1]
    # run không gắn task → "—" ở cột Việc
    row = page.split(f'data-id="{adhoc["id"]}"', 1)[1].split("</tr>", 1)[0]
    assert 'data-label="Việc"><span class="muted">—</span>' in row
    part = (await env.client.get("/partials/runs")).text
    assert part.lstrip().startswith("<section") and 'id="runs-list"' in part and "<html" not in part and "Lọc nhanh" not in part
    assert f'href="/tasks/{t["id"]}"' in part
    # bộ lọc agent đi theo cả SSE (chỉ event của agent đó) và partial
    flt = (await env.client.get("/runs?agent=ag0")).text
    assert 'data-sse-tasks="/sse/runs?agent=ag0"' in flt
    other = (await env.client.get("/partials/runs?agent=nobody")).text
    assert f'data-id="{run["id"]}"' not in other


async def test_running_run_has_no_end_time(env):  # noqa: F811
    await env.login()
    env.hub.agents.create({"id": "ag0", "name": "ag0", "model": "haiku"})
    env.hub.store.conn.execute("INSERT INTO runs (id, agent_id, status, prompt, queued_at, started_at) VALUES "
                               "('r_live1', 'ag0', 'running', 'x', '2026-12-13T00:00:00Z', '2026-12-13T00:00:01Z')")
    page = (await env.client.get("/runs")).text
    row = page.split('data-id="r_live1"', 1)[1].split("</tr>", 1)[0]
    assert 'data-label="Kết thúc"><span class="muted">—</span>' in row


# =========================================================================== SSE
async def test_sse_runs_emits_refresh_on_run_lifecycle(env):  # noqa: F811
    await env.login()
    env.hub.agents.create({"id": "ag0", "name": "ag0", "model": "haiku"})
    env.hub.agents.create({"id": "ag1", "name": "ag1", "model": "haiku"})

    async def collect(qs: bytes, out: list[dict]) -> None:
        scope = {"type": "http", "app": env.app, "path": "/sse/runs", "headers": [], "query_string": qs, "method": "GET"}
        resp = await sse_runs(Request(scope))
        assert resp.media_type == "text/event-stream"
        async for chunk in resp.body_iterator:
            chunk = chunk if isinstance(chunk, str) else chunk.decode()
            if chunk.startswith("data: "):
                out.append(json.loads(chunk[6:]))

    every: list[dict] = []
    only1: list[dict] = []
    tasks = [asyncio.create_task(collect(b"", every)), asyncio.create_task(collect(b"agent=ag1", only1))]
    try:
        assert await until(lambda: any(m["t"] == "hello" for m in every) and any(m["t"] == "hello" for m in only1))
        assert not any(m["t"] == "refresh" for m in every + only1)  # không phát lại lịch sử
        r = env.hub.runs.submit("ag0", "chạy thử")
        assert await until(lambda: any(m["t"] == "refresh" for m in every))
        assert await until(lambda: env.hub.store.get_run(r["id"])["status"] not in ("queued", "running"))
        await asyncio.sleep(0.2)
        assert not any(m["t"] == "refresh" for m in only1)  # trang lọc agent khác không bị làm phiền
        assert all(set(m) <= {"t", "ets"} for m in every if m["t"] == "refresh")  # khung chỉ báo vẽ lại, không mang dữ liệu
        env.hub.runs.submit("ag1", "của ag1")
        assert await until(lambda: any(m["t"] == "refresh" for m in only1))
    finally:
        for x in tasks:
            x.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# =========================================================================== Tổng quan: kết quả lượt gần nhất
async def test_overview_agent_card_shows_last_run_outcome(env):  # noqa: F811
    await env.login()
    env.hub.agents.create({"id": "ag0", "name": "ag0", "model": "haiku"})
    r = env.hub.runs.submit("ag0", "xong nhanh")
    assert await until(lambda: env.hub.store.get_run(r["id"])["status"] not in ("queued", "running"))
    from cfharness.tui.rpc import snapshot

    row = next(a for a in snapshot(env.hub, {})["agents"] if a["id"] == "ag0")
    assert row["last_run_status"] == env.hub.store.get_run(r["id"])["status"] and row["last_run_ended_at"]
    html = (await env.client.get("/partials/overview")).text
    card = html.split('href="/agents/ag0"', 1)[1].split("</article>", 1)[0]
    assert 'class="acard-last"' in card and "Lượt gần nhất" in card and "<time datetime=" in card
    # agent đang chạy: không hiện dòng "Lượt gần nhất" (đã có pill trạng thái sống)
    env.hub.store.conn.execute("INSERT INTO runs (id, agent_id, status, prompt, queued_at, started_at) VALUES "
                               "('r_live2', 'ag0', 'running', 'x', '2099-12-13T00:00:00Z', '2099-12-13T00:00:01Z')")
    env.hub.store.conn.execute("UPDATE agents SET current_run_id='r_live2', status='working' WHERE id='ag0'")
    html = (await env.client.get("/partials/overview")).text
    card = html.split('href="/agents/ag0"', 1)[1].split("</article>", 1)[0]
    assert 'class="acard-last"' not in card
