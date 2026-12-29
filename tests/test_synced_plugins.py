"""Plugin claude.ai đồng bộ về máy (`<cấu hình claude>/plugins/synced/`) — tắt trong run (cfharness/synced_plugins.py)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from cfharness import synced_plugins as sp
from cfharness.config import DEFAULTS
from cfharness.hub import Hub
from cfharness.manager.connectors import run_setup
from cfharness.runtime import FakeRuntime
from cfharness.runtime.base import make_adapter

UUID = "6ba53849-2ee0-4cf0-957e-31c122ea1dd1"


def _plugin(root: Path, name: str | None, hooks: tuple[str, ...] = ()) -> Path:
    (root / ".claude-plugin").mkdir(parents=True)
    if name:
        (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    if hooks:
        (root / "hooks").mkdir()
        (root / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {h: [] for h in hooks}}), encoding="utf-8")
    return root


def _bucket(config_dir: Path, name: str = "acct_org") -> Path:
    b = config_dir / "plugins" / "synced" / name
    b.mkdir(parents=True)
    (b.parent / f".bucket-{name}").write_text("", encoding="utf-8")
    return b


@pytest.fixture
def machine(tmp_path, monkeypatch) -> Path:
    """Cấu hình claude mặc định giả, đúng bố cục đã thấy trên máy thật."""
    cd = tmp_path / "dotclaude"
    monkeypatch.setenv("CFHARNESS_TEST_CLAUDE_HOME", str(cd))
    b = _bucket(cd)
    _plugin(b / UUID, "superpowers")
    _plugin(b / f"{UUID}~g3", "superpowers", ("SessionStart",))
    (b / f"{UUID}~g3.meta.json").write_text("{}", encoding="utf-8")
    _plugin(b / "web-1-tools~g2", "web-1-tools", ("SessionStart", "PostToolUse"))
    (b / "manifest.json").write_text(json.dumps({"plugins": [{"name": "web-1-tools"}, {"name": "not-downloaded-yet"}]}), encoding="utf-8")
    return cd


@pytest.fixture
def account(tmp_path) -> Path:
    cd = tmp_path / "acct"
    _plugin(_bucket(cd, "acct2_org2") / "garba", "garba")
    return cd


@pytest.fixture
def hub(hub_home):
    rt = FakeRuntime(hold=True)
    h = Hub(hub_home, runtime=rt)
    yield h
    rt.release()


def _spec(hub, agent_id: str, run_patch: dict | None = None, **kw):
    if hub.store.get_agent(agent_id) is None:
        hub.agents.create({"id": agent_id, "name": agent_id})
    run = {**hub.store.get_run(hub.runs.submit(agent_id, "hi")["id"]), **(run_patch or {})}
    return hub.runs._prepare_spec(run, hub.store.get_agent(agent_id), **kw)


def _enabled(spec) -> dict:
    return json.loads(spec.settings_path.read_text(encoding="utf-8")).get("enabledPlugins") or {}


def _violations(spec, *plugins: tuple[str, str], hook: str | None = None, mcp: tuple[str, ...] = ()) -> list[tuple[str, str]]:
    ad = make_adapter(spec)
    if hook:
        ad.feed(json.dumps({"type": "system", "subtype": "hook_started", "hook_name": f"{hook}:x", "hook_event": hook, "session_id": "s"}))
    ad.feed(json.dumps({"type": "system", "subtype": "init", "session_id": "s", "mcp_servers": [{"name": m} for m in mcp],
                        "plugins": [{"name": n, "source": f"{n}@{src}"} for n, src in plugins]}))
    return [(v["kind"], v["name"]) for v in ad.violations]


# ---------------------------------------------------------------- đọc file
def test_discover_names_from_plugin_json_and_manifest(machine, account):
    got = sp.discover([machine, account])
    assert got["superpowers@synced"] == ["SessionStart"]
    assert got["web-1-tools@synced"] == ["PostToolUse", "SessionStart"]
    assert {"not-downloaded-yet@synced", "garba@synced"} <= set(got)
    assert not [k for k in got if "~g" in k or UUID in k]


def test_discover_tolerates_broken_layout(tmp_path):
    assert sp.discover([tmp_path / "missing"]) == {}
    b = _bucket(tmp_path)
    (b / "manifest.json").write_text("[1, 2", encoding="utf-8")
    _plugin(b / "no-json~g4", None)
    bad = _plugin(b / "bad-json", "x")
    (bad / ".claude-plugin" / "plugin.json").write_bytes(b"\xff\xfe{")
    _plugin(b / "weird", "có dấu cách")
    (b / "loose-file").write_text("x", encoding="utf-8")
    _bucket(tmp_path, "list-manifest").joinpath("manifest.json").write_text('{"plugins": {"a": 1}}', encoding="utf-8")
    assert set(sp.discover([tmp_path])) == {"no-json@synced", "bad-json@synced"}  # không đọc được tên → tên thư mục; tên lạ bỏ


def test_discover_sees_changes(machine):
    b = machine / "plugins" / "synced" / "acct_org"
    assert "late@synced" not in sp.discover([machine])
    late = _plugin(b / "zz", None)  # thư mục có trước, plugin.json tới sau (đang tải dở)
    assert "zz@synced" in sp.discover([machine])
    (late / ".claude-plugin" / "plugin.json").write_text('{"name": "late"}', encoding="utf-8")
    assert "late@synced" in sp.discover([machine]) and "zz@synced" not in sp.discover([machine])


def test_turn_off_keeps_other_settings():
    s = {"autoMemoryEnabled": False, "enabledPlugins": {"mine@mk": True}}
    assert sp.turn_off(s, ["a@synced"]) == {"autoMemoryEnabled": False, "enabledPlugins": {"mine@mk": True, "a@synced": False}}
    assert s["enabledPlugins"] == {"mine@mk": True} and sp.turn_off(s, []) is s


# ---------------------------------------------------------------- run
@pytest.mark.parametrize("run_patch", [{}, {"kind": "task"}, {"kind": "lead"}, {"kind": "eval"}, {"kind": "review", "run_opts": {"learning_review": True}}])
async def test_run_turns_synced_plugins_off(hub, machine, account, run_patch):
    spec = _spec(hub, "sa", run_patch, connector_dir=account)
    off = _enabled(spec)
    assert {"superpowers@synced", "web-1-tools@synced", "garba@synced"} <= set(off) and not any(off.values())
    assert spec.allowed_plugin_ids == []
    # vẫn lọt vào run (vd đồng bộ lần đầu giữa run) → vẫn báo
    assert ("plugin", "superpowers") in _violations(spec, ("superpowers", "synced"))


async def test_connector_agent_eval_off_and_review_stays_isolated(hub, machine):
    hub.config.set("guard.enabled", True)
    hub.agents.create({"id": "ca", "name": "ca", "tool_policy": {"connectors": ["Atlassian"]}})
    ev = _spec(hub, "ca", {"kind": "eval"})
    assert ev.connectors == ["Atlassian"] and _enabled(ev)["superpowers@synced"] is False
    rv = _spec(hub, "ca", {"kind": "review", "run_opts": {"learning_review": True}})
    assert rv.connectors is None and not rv.isolation_overrides  # không nguồn `user`, giữ --strict-mcp-config


async def test_switch_keeps_them_and_only_them_known(hub, machine):
    assert DEFAULTS["runtime"]["claude"]["isolation"]["allow_synced_plugins"] is False
    hub.config.set("runtime.claude.isolation.allow_synced_plugins", True)
    spec = _spec(hub, "sb", {"kind": "eval"})
    assert not [k for k in _enabled(spec) if k.endswith("@synced")]
    assert _violations(spec, ("superpowers", "synced"), ("web-1-tools", "synced"), hook="SessionStart") == []
    got = _violations(spec, ("superpowers", "other-market"), ("evil", "synced"), ("evil2", "inline"), hook="Notification", mcp=("rogue",))
    assert got == [("hook", "Notification:x"), ("mcp_server", "rogue"), ("plugin", "superpowers"), ("plugin", "evil"), ("plugin", "evil2")]


def test_run_setup_user_entry_follows_switch(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"a@synced": True, "b@mk": True}}), encoding="utf-8")
    assert run_setup((), home=tmp_path)["settings_patch"]["enabledPlugins"] == {"a@synced": False, "b@mk": False}
    assert run_setup((), home=tmp_path, keep_synced=True)["settings_patch"]["enabledPlugins"] == {"b@mk": False}


async def test_agent_plugin_with_same_name_still_works(hub, machine, tmp_path):
    mine = _plugin(tmp_path / "mine", "superpowers", ("SessionStart",))
    hub.agents.create({"id": "pa", "name": "pa", "plugins": [str(mine)]})
    spec = _spec(hub, "pa")
    assert spec.plugin_dirs == [mine] and _enabled(spec)["superpowers@synced"] is False
    assert not [k for k in _enabled(spec) if k.endswith("@inline")]
    assert _violations(spec, ("superpowers", "inline"), hook="SessionStart") == []


def test_config_dirs_never_real_home_in_tests(machine):
    assert os.environ["CFHARNESS_TESTING"] == "1"
    assert sp.config_dirs(None, machine) == [machine]
