"""Nhập hub sang máy khác — model local (Ollama) của máy đích (plan-local-models PR6, `hub_transfer.py`).

Cấu hình `runtime.ollama` đi theo gói (config.yaml). Máy đích có thể không có Ollama / không có model đó (máy chung: KHÔNG tải model mới)
→ agent dùng provider ollama sẽ hỏng mọi run. Lúc nhập (trên STAGE, daemon đích chưa chạy): đọc config + agent của gói, probe CHỈ ĐỌC
`/api/version|tags|show|ps` của endpoint trong cấu hình (như `hub doctor --probe`; không bao giờ gọi model), rồi agent provider ollama
(hoặc theo `runtime.default_provider`) mà Ollama tắt/không phản hồi/thiếu model → `paused` + lý do ở `hub_state import_paused` (cùng khoá với
workspace thiếu — `transfer_repos.PAUSED_KEY`; người `agent resume` gỡ lý do) + tóm tắt ở `hub_state import_ollama` (doctor nhắc).

Probe tắt (`CFHARNESS_PROVIDER_PROBE=off`) → "chưa biết" → không tạm dừng ai (chỉ Ollama TẮT trong cấu hình mới chắc chắn hỏng).
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("cfharness.transfer_ollama")

PAUSE_REASON = "[hub] model local (Ollama) chưa sẵn trên máy này"
STATE_KEY = "import_ollama"


def _cfg(stage: Path) -> dict[str, Any]:
    try:
        from .config import HubConfig

        return HubConfig(stage / "config.yaml").data
    except Exception:  # best-effort: config hỏng → coi như không bật Ollama
        log.debug("transfer_ollama: config.yaml của gói hỏng", exc_info=True)
        return {}


def _agents(db: Path) -> list[dict[str, Any]]:
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(agents)")}
        if "provider" not in cols:  # gói trước v38: chưa có provider theo agent
            return []
        rt = "runtime" if "runtime" in cols else "'claude'"
        return [{"id": r[0], "provider": r[1], "model": r[2], "status": r[3], "runtime": r[4] or "claude"} for r in c.execute(
            f"SELECT id, provider, model, status, {rt} FROM agents WHERE archived_at IS NULL")]
    except sqlite3.Error:
        log.debug("transfer_ollama: không đọc được agents của gói", exc_info=True)
        return []
    finally:
        c.close()


def plan(stage: Path, *, prober: Callable[[str, list[str]], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Agent của gói cần Ollama + kết quả probe máy đích → `{status, base_url, model, agents: {id: {reason, model, was}}}`.
    `status`: disabled (Ollama tắt trong cấu hình gói) | down | up | unknown (probe tắt) | unused (không agent nào dùng Ollama)."""
    from .providers import OLLAMA_TAG_RE, _CLAUDE_ALIASES, default_provider, normalize_tag, ollama_cfg

    cfg = _cfg(stage)
    oc = ollama_cfg(cfg) if cfg else {}
    dp = default_provider(cfg) if cfg else "cloud"
    default_tag = str(oc.get("model") or "")
    users: list[tuple[dict[str, Any], str]] = []
    for a in _agents(stage / "hub.db"):
        if a["runtime"] != "claude" or (a.get("provider") or dp) != "ollama":
            continue
        m = a.get("model")
        tag = m if isinstance(m, str) and m and m not in _CLAUDE_ALIASES and not m.startswith("claude-") and OLLAMA_TAG_RE.match(m) else default_tag
        users.append((a, tag))
    info: dict[str, Any] = {"status": "unused", "base_url": oc.get("base_url"), "model": default_tag, "agents": {}}
    if not users:
        return info
    missing: set[str] = set()
    if not oc.get("enabled"):
        info["status"] = "disabled"
        why = "runtime.ollama.enabled=false"
    else:
        from .provider_health import probe_disabled, probe_sync

        if probe_disabled() or oc.get("require_api_key"):  # khoá chỉ được khôi phục sau bước stage
            info["status"] = "unknown"
            return info
        tags = sorted({t for _, t in users if t})
        res = (prober or probe_sync)(str(oc.get("base_url") or ""), tags)
        info["status"] = "up" if res.get("status") == "up" else "down"
        if info["status"] == "down":
            why = f"Ollama ({oc.get('base_url')}) không phản hồi"
        else:
            models = res.get("models") or {}
            missing = {t for t in tags if not (models.get(t) or {}).get("present")}
            why = "model chưa có trong `ollama list`"
            info["missing_models"] = sorted(missing)
    for a, tag in users:
        if info["status"] in ("disabled", "down") or normalize_tag(tag) in {normalize_tag(t) for t in missing} or not tag:
            info["agents"][a["id"]] = {"reason": PAUSE_REASON, "model": tag or None, "detail": why, "was": a.get("status")}
    return info


def apply_pause(conn: sqlite3.Connection, info: dict[str, Any] | None, *, apply: bool, now: str, already: dict[str, Any]) -> dict[str, Any]:
    """Trên DB của STAGE: agent trong `info.agents` (chưa bị tạm dừng vì workspace) → `paused`. Trả các mục thêm vào `import_paused`."""
    out: dict[str, Any] = {}
    for aid, ent in ((info or {}).get("agents") or {}).items():
        if aid in already:
            continue
        out[aid] = dict(ent)
        if apply and ent.get("was") != "paused":
            conn.execute("UPDATE agents SET status='paused', current_run_id=NULL, updated_at=? WHERE id=?", (now, aid))
    return out


def state_value(info: dict[str, Any] | None, paused: dict[str, Any], now: str) -> dict[str, Any] | None:
    """Tóm tắt cho `hub_state import_ollama` (doctor) — None khi không có agent nào bị tạm dừng."""
    if not paused:
        return None
    first = next(iter(paused.values()))
    return {"agents": sorted(paused), "status": (info or {}).get("status"), "model": (info or {}).get("model"),
            "missing_models": (info or {}).get("missing_models") or [], "reason": first.get("detail"), "at": now}


__all__ = ["PAUSE_REASON", "STATE_KEY", "plan", "apply_pause", "state_value"]
