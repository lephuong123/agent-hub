"""Một lời gọi LLM có cấu trúc cho curation (gộp skill liên agent): `claude -p --json-schema --no-session-persistence`.

Như LLM judge của M4-B: không phải agent — không tool (`--tools ""`), không MCP, không nạp cấu hình máy, system prompt thay
thế ngắn. Ghi một dòng `runs` kind=`curator` (chi phí vào báo cáo cost + ngân sách curation). Lỗi → trả None (curation
rơi về gộp tất định).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..store import now_iso

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..hub import Hub


def build_argv(binary: str, *, schema: dict[str, Any], system: str, model: str, budget_usd: float | None, mcp_path: Path, settings_path: Path) -> list[str]:
    argv = [
        binary, "-p", "--output-format", "json",
        "--json-schema", json.dumps(schema, separators=(",", ":")),
        "--no-session-persistence",
        "--model", model,
        "--system-prompt", system,
        "--setting-sources", "",
        "--settings", str(settings_path),
        "--strict-mcp-config", "--mcp-config", str(mcp_path),
    ]
    if budget_usd:
        argv += ["--max-budget-usd", f"{float(budget_usd):.4f}".rstrip("0").rstrip(".")]
    return argv + ["--tools", ""]


async def structured_call(hub: "Hub", *, agent_id: str, prompt: str, schema: dict[str, Any], system: str, label: str,
                          budget_usd: float | None, curation_id: str | None = None,
                          agent_ids: list[str] | None = None) -> tuple[dict[str, Any] | None, float, str]:
    """→ (structured_output | None, cost_usd, run_id). `agent_ids` = mọi agent có nội dung trong prompt (gộp liên agent) — một agent
    local_only là đủ để lượt này chỉ được chạy local (plan-local-models PR4)."""
    cc = hub.config.get("curation")
    claude_cfg = hub.config.get("runtime.claude")
    binary = str(cc.get("binary") or claude_cfg.get("binary") or "claude")
    model = str(cc.get("model") or "haiku")
    timeout = float(cc.get("timeout_s") or 600)
    run_id = "r_" + uuid.uuid4().hex[:12]
    started = now_iso()
    # hardening H-20 (NFR-22): gọi model qua AgentRuntime.oneshot (ClaudeCliRuntime, binary = curation.binary nếu đặt)
    from ..runtime import ClaudeCliRuntime, OneShotRequest

    from ..provider_routing import routed_oneshot

    rt = getattr(hub, "curation_runtime", None) or ClaudeCliRuntime({**claude_cfg, "binary": binary}, secrets=getattr(hub, "secrets", None))
    r, route = await routed_oneshot(hub, "curator", rt, OneShotRequest(prompt=prompt, schema=schema, system=system, model=model,
                                                                       budget_usd=budget_usd, timeout_s=timeout, label=label),
                                    agent_ids=list(dict.fromkeys([agent_id, *(agent_ids or [])])))
    if r is None:  # bỏ lượt (nguồn local_only, model local không dùng được) → curation rơi về gộp tất định, không ghi dòng run
        log.info("curation LLM bỏ lượt: %s", route.reason)
        return None, 0.0, run_id
    if route.local and route.model:
        model = route.model
    if not r.ok and not r.raw and r.error:
        _record(hub, run_id, agent_id, model, started, 0.0, "failed", f"curation LLM lỗi: {r.error}"[:300], label, curation_id,
                provider=getattr(r, "provider", "cloud") or "cloud")
        return None, 0.0, run_id
    ok, res, cost, err = r.ok, r.output, r.cost_usd, r.error
    _record(hub, run_id, agent_id, model, started, cost, "completed" if ok else "failed", (res or {}).get("reason", "")[:300] if ok else err,
            label, curation_id, duration_ms=r.duration_ms, usage=getattr(r, "usage", None), provider=getattr(r, "provider", "cloud") or "cloud")
    return (res if ok else None), cost, run_id


def _record(hub: "Hub", run_id: str, agent_id: str, model: str, started: str, cost: float, status: str, summary: str, label: str,
            curation_id: str | None, duration_ms: int | None = None, usage: dict[str, Any] | None = None, provider: str = "cloud") -> None:
    try:
        hub.store.insert_run({
            "id": run_id, "agent_id": agent_id, "kind": "curator", "prompt": f"[cfharness curation] {label}", "model": model, "status": status,
            "outcome": status, "queued_at": started, "started_at": started, "ended_at": now_iso(), "cost_usd": round(cost, 8),
            "summary": summary, "duration_ms": duration_ms, "usage": usage or None, "provider": provider,
            "cost_basis": "local" if provider != "cloud" else None, "run_opts": {"curation_id": curation_id, "curation_llm": label},
        })
    except Exception:  # pragma: no cover
        log.debug("không ghi được dòng run curator", exc_info=True)
