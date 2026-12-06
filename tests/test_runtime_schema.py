"""Kết quả theo schema cho runtime khác Claude (plan-runtime-codex-grok-connectors-audit PR-2, P0 ca 5):
- Codex: `turn/start.outputSchema` dạng STRICT của OpenAI (đo thật: thiếu additionalProperties:false → invalid_json_schema),
  câu trả lời cuối → `structured_output` (bỏ null của trường tuỳ chọn) → `result_json`/`schema_valid`.
- Grok: không có output schema → không làm lead/reviewer/verifier; task có schema bị `blocked` với lý do rõ (không đốt lượt).
Codex giả: tests/fake_codex_appserver.py. Không gọi model.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cfharness.dispatch.plan import PLAN_SCHEMA, REVIEW_SCHEMA
from cfharness.errors import HubError
from cfharness.runtime.codex import drop_optional_nulls, output_schema, parse_structured

HERE = Path(__file__).parent
FAKE_CODEX = HERE / "fake_codex_appserver.py"


def _objects(sc):
    if isinstance(sc, dict):
        if isinstance(sc.get("properties"), dict):
            yield sc
        for v in sc.values():
            yield from _objects(v)
    elif isinstance(sc, list):
        for v in sc:
            yield from _objects(v)


@pytest.mark.parametrize("schema", [PLAN_SCHEMA, REVIEW_SCHEMA])
def test_output_schema_is_strict(schema):
    strict = output_schema(schema)
    objs = list(_objects(strict))
    assert objs
    for o in objs:
        assert o["additionalProperties"] is False and set(o["required"]) == set(o["properties"])
    assert schema.get("additionalProperties") is None  # schema gốc không bị sửa tại chỗ


def test_optional_fields_become_nullable_and_are_dropped_back():
    strict = output_schema(PLAN_SCHEMA)
    item = strict["properties"]["subtasks"]["items"]["properties"]
    assert item["key"]["type"] == "string" and item["assignee"]["type"] == ["string", "null"]
    assert output_schema({"type": "object", "properties": {"v": {"type": "string", "enum": ["a"]}}})["properties"]["v"]["enum"] == ["a", None]
    raw = {"summary": None, "subtasks": [{"key": "a", "title": "A", "body": "b", "assignee": None, "parents": ["x"], "isolate": None}]}
    assert drop_optional_nulls(raw, PLAN_SCHEMA) == {"subtasks": [{"key": "a", "title": "A", "body": "b", "parents": ["x"]}]}


def test_parse_structured():
    assert parse_structured('{"a": 1}') == {"a": 1}
    assert parse_structured('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_structured("not json") is None and parse_structured("") is None and parse_structured(None) is None


@pytest.fixture
def hub(hub_home, tmp_path, monkeypatch):
    from conftest import fake_cli

    from cfharness.hub import Hub

    log = tmp_path / "codex.log"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    h = Hub(hub_home)
    h.config.set("runtime.codex.binary", str(fake_cli(tmp_path, FAKE_CODEX, "codex")))
    h.start()
    h.agents.create({"id": "gpt", "name": "GPT", "runtime": "codex"})
    h.agents.create({"id": "gk", "name": "GK", "runtime": "grok"})
    h.log_path = log  # type: ignore[attr-defined]
    yield h
    h.store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", [REVIEW_SCHEMA, PLAN_SCHEMA])
async def test_codex_run_with_schema_returns_result_json(hub, schema):
    run = hub.runs.submit("gpt", "review it", run_opts={"json_schema": schema})
    final = await hub.runs.wait(run["id"], 60)
    assert final["outcome"] == "completed", final
    assert final["schema_valid"] == 1
    res = final["result_json"] if isinstance(final["result_json"], dict) else json.loads(final["result_json"])
    if "verdict" in schema["properties"]:
        assert res == {"verdict": "approve", "comment": "looks good"}
    else:
        assert res == {"subtasks": [{"key": "a", "title": "A", "body": "do a"}]}  # null của trường tuỳ chọn đã gỡ
    sent = [json.loads(x) for x in hub.log_path.read_text().splitlines() if '"output_schema"' in x]
    assert sent and sent[-1]["schema"]["additionalProperties"] is False


def test_grok_cannot_take_schema_roles(hub):
    hub.teams.create({"id": "t1", "name": "T1"})
    for role in ("lead", "reviewer", "verifier"):
        with pytest.raises(HubError, match="Grok"):
            hub.teams.member_set("t1", "gk", role)
    hub.teams.member_set("t1", "gk", "worker")  # worker vẫn được
    hub.teams.member_set("t1", "gpt", "reviewer")  # codex làm reviewer được


def test_grok_task_with_schema_blocks_with_reason(hub):
    t = hub.tasks.create({"title": "x", "assignee_agent_id": "gk", "result_schema": REVIEW_SCHEMA})
    hub.dispatcher.tick() if hasattr(hub.dispatcher, "tick") else None
    row = hub.tasks.row(t["id"])
    assert row["status"] == "blocked" and "Grok" in (row["block_reason"] or "")
    assert not hub.store.conn.execute("SELECT 1 FROM runs WHERE agent_id='gk'").fetchone()  # không đốt run nào
