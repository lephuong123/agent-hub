"""STUB hợp đồng RPC `manager.*` (docs/plan/M7-manager.md) — CHỈ dùng cho test/demo của luồng MGR-UI khi daemon chưa có
bản thật của MGR-CORE. `install(daemon)` không làm gì nếu daemon đã có `manager.get` (trừ khi `force=True`).

Cùng chữ ký với hợp đồng:
- `manager.get()` → `{agent_id|null, conversations:[…], last_tick, next_tick}`; `manager.set({agent_id|null})`.
- `manager.chat({channel, conversation_id?, text})` → `{conversation_id, run_id}` (không có `conversation_id` → hội thoại MỚI);
  trả lời đến qua event `manager.reply{conversation_id, run_id, text}` khi run của manager kết thúc.
- `manager.conversations({channel?})`, `manager.history({conversation_id, limit})` → `[{role: user|manager, text, ts, run_id}]`.
- `manager.mentions({q, limit})` + lệnh trực tiếp `@agent`/`@team` trong `manager.chat` (`direct_new`, phản hồi `direct`, Conflict có
  `data.candidates`) — bản RÚT GỌN của hợp đồng plan-mention-direct §8b cho test web (không steer/continue, không báo kết quả).
- Event `manager.action{tool, target, summary, audit_id}` — stub KHÔNG tự phát (test/demo tự `hub.publish`).
Hội thoại giữ trong RAM (mất khi daemon tắt). Không kiểm quyền (bản thật: `manager.set` HUMAN_ONLY ở daemon).
"""

from __future__ import annotations

import re
import secrets
from typing import TYPE_CHECKING, Any

from ..errors import Conflict, HubError, NotFound
from ..events import TERMINAL_RUN_EVENTS, HubEvent, iso, make_event

if TYPE_CHECKING:
    from ..daemon import Daemon


_MENTION = re.compile(r"^\s*@(?:(agent|team):)?([a-z0-9][a-z0-9_-]{0,62})\s+(.+)$", re.S | re.I)


class ManagerStub:
    def __init__(self, daemon: "Daemon") -> None:
        self.d = daemon
        self.hub = daemon.hub
        self.agent_id: str | None = None
        self.convs: dict[str, dict[str, Any]] = {}
        self.run_conv: dict[str, str] = {}
        self.last_tick: str | None = None
        self.last_chat: dict[str, Any] = {}
        self.next_tick: str | None = None
        self.hub.bus.add_listener(self._on_event)

    # ------------------------------------------------------------------ RPC
    def get(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"agent_id": self.agent_id, "conversations": self.conversations({}), "last_tick": self.last_tick, "next_tick": self.next_tick}

    def set(self, p: dict[str, Any]) -> dict[str, Any]:
        aid = p.get("agent_id")
        if aid:
            self.hub.agents.show(aid)  # NotFound nếu không có
        self.agent_id = aid or None
        return self.get({})

    def chat(self, p: dict[str, Any]) -> dict[str, Any]:
        if not self.agent_id:
            raise Conflict("chưa có điều phối viên — chỉ định bằng `cfharness manager set <agent>`")
        text = str(p.get("text") or "").strip()
        channel = str(p.get("channel") or "cli")
        if not text:
            raise HubError("thiếu 'text'")
        cid = p.get("conversation_id")
        if cid and cid not in self.convs:
            raise NotFound(f"không có hội thoại '{cid}'")
        self.last_chat = dict(p)
        m = _MENTION.match(text)
        if m and m.group(2).lower() != self.agent_id:
            kind, ref = self._resolve(m.group(1), m.group(2).lower())  # trước khi tạo hội thoại: không khớp → không ghi gì
        if not cid:
            cid = "conv_" + secrets.token_hex(4)
            self.convs[cid] = {"id": cid, "channel": channel, "created_at": iso(), "updated_at": iso(), "messages": []}
        conv = self.convs[cid]
        if m and m.group(2).lower() != self.agent_id:
            return self._direct(cid, conv, kind, ref, m.group(3).strip(), text)
        run = self.hub.runs.submit(self.agent_id, text)
        self.run_conv[run["id"]] = cid
        conv["messages"].append({"role": "user", "text": text, "ts": iso(), "run_id": run["id"]})
        conv["updated_at"] = iso()
        return {"conversation_id": cid, "run_id": run["id"]}

    # ------------------------------------------------------------------ lệnh trực tiếp `@agent`/`@team` (plan-mention-direct §8b — bản rút gọn)
    def _resolve(self, kind: str | None, ref: str) -> tuple[str, str]:
        agents = {a["id"] for a in self.hub.agents.list() if a["id"] != self.agent_id}
        teams = {t["id"] for t in self.hub.teams.list()}
        if kind != "team" and ref in agents and (kind == "agent" or ref not in teams):
            return "agent", ref
        if kind != "agent" and ref in teams and (kind == "team" or ref not in agents):
            return "team", ref
        cands = [{"kind": "agent", "id": a, "insert": f"@{a} "} for a in sorted(agents) if ref[:3] in a]
        cands += [{"kind": "team", "id": t, "insert": f"@team:{t} "} for t in sorted(teams) if ref[:3] in t]
        msg = f"'{ref}' là cả agent và team — gõ @agent:{ref} hoặc @team:{ref}" if ref in agents and ref in teams else f"Không có agent/team '{ref}'"
        raise Conflict(msg, data={"candidates": cands[:5]})

    def _direct(self, cid: str, conv: dict[str, Any], kind: str, ref: str, body: str, text: str) -> dict[str, Any]:
        run_id = self.hub.runs.submit(ref, body)["id"] if kind == "agent" else None
        conv["messages"].append({"role": "user", "text": text, "ts": iso(), "run_id": None})
        note = f"▶ Đã giao trực tiếp cho **{ref}**"
        tgt = {("agent_id" if kind == "agent" else "team_id"): ref}
        conv["messages"].append({"role": "notify", "text": note, "ts": iso(), "run_id": run_id, "notify_kind": "direct_started", **tgt})
        conv["updated_at"] = iso()
        self.hub.publish(make_event("manager.reply", self.agent_id, {
            "conversation_id": cid, "run_id": run_id, "text": note, "kind": "notify", "notify_kind": "direct_started", "direct": True,
            **tgt}, run_id=run_id))
        return {"conversation_id": cid, "run_id": run_id, "workstream_id": None,
                "direct": {"kind": kind, "target": ref, "run_id": run_id, "task_id": None, "mode": "new"}}

    def mentions(self, p: dict[str, Any]) -> dict[str, Any]:
        q, lim = str(p.get("q") or "").lower(), int(p.get("limit") or 8)
        agents = [{"kind": "agent", "id": a["id"], "name": a.get("name") or a["id"], "desc": str(a.get("description") or "")[:60],
                   "state": "paused" if a.get("status") == "paused" else "idle", "running": 0, "disabled": bool(a.get("status") == "paused"),
                   "reason": "Agent đang tạm dừng" if a.get("status") == "paused" else None, "insert": f"@{a['id']} "}
                  for a in self.hub.agents.list() if a["id"] != self.agent_id and q in (a["id"] + " " + str(a.get("name") or "")).lower()]
        teams = [{"kind": "team", "id": t["id"], "name": t.get("name") or t["id"], "desc": str(t.get("description") or "")[:60],
                  "members": len(t.get("members") or []), "state": "ok", "disabled": False, "reason": None, "insert": f"@team:{t['id']} "}
                 for t in self.hub.teams.list() if q in t["id"]]
        return {"agents": agents[:lim], "teams": teams[:lim]}

    def conversations(self, p: dict[str, Any]) -> list[dict[str, Any]]:
        if p.get("archived"):  # stub không lưu trữ hội thoại
            return []
        ch = p.get("channel")
        rows = [{k: v for k, v in c.items() if k != "messages"} | {"messages": len(c["messages"])} for c in self.convs.values()
                if not ch or c["channel"] == ch]
        return sorted(rows, key=lambda c: c["updated_at"], reverse=True)

    def history(self, p: dict[str, Any]) -> list[dict[str, Any]]:
        cid = p.get("conversation_id")
        if cid not in self.convs:
            raise NotFound(f"không có hội thoại '{cid}'")
        return self.convs[cid]["messages"][-int(p.get("limit") or 100):]

    # ------------------------------------------------------------------ trả lời
    def _on_event(self, ev: HubEvent) -> None:
        if ev.type not in TERMINAL_RUN_EVENTS or ev.source != "hub" or ev.run_id not in self.run_conv:
            return
        cid = self.run_conv.pop(ev.run_id)
        run = self.hub.store.get_run(ev.run_id) or {}
        if (run.get("outcome") or run.get("status")) != "completed":
            return
        text = str(run.get("summary") or "")
        conv = self.convs.get(cid)
        if conv is not None:
            conv["messages"].append({"role": "manager", "text": text, "ts": iso(), "run_id": ev.run_id})
            conv["updated_at"] = iso()
        self.hub.publish(make_event("manager.reply", self.agent_id, {"conversation_id": cid, "run_id": ev.run_id, "text": text}, run_id=ev.run_id))


def install(daemon: "Daemon", *, force: bool = False) -> ManagerStub | None:
    if "manager.get" in daemon.methods and not force:
        return None
    s = ManagerStub(daemon)
    daemon.methods.update({
        "manager.get": s.get, "manager.set": s.set, "manager.chat": s.chat, "manager.conversations": s.conversations, "manager.history": s.history,
        "manager.mentions": s.mentions,
    })
    daemon._manager_stub = s  # type: ignore[attr-defined]
    return s
