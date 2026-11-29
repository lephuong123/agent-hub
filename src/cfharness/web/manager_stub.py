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
- Lệnh trực tiếp (plan-mention-direct.md §8b): `manager.mentions({q, limit})` → `{agents, teams}` (dùng `DirectService.candidates`
  thật nếu daemon có `hub.manager`, không thì dựng từ danh sách agent/team); `manager.chat` với tin `@<id> …` / `@team:<id> …` → run
  ad-hoc / task KHÔNG qua manager, trả `direct: {kind, target, run_id, task_id, mode: "new"}` + tin `notify` (`direct_started`).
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
        from ..manager.direct import parse

        m = parse(text)
        cid = p.get("conversation_id")
        if cid and cid not in self.convs:
            raise NotFound(f"không có hội thoại '{cid}'")
        self.last_chat = dict(p)
        target = self._direct_target(m) if m is not None and m.ref != self.agent_id else None
        if m is not None and target is not None and not m.text:
            raise HubError(f"thiếu yêu cầu sau @{m.ref}")
        if not cid:
            cid = "conv_" + secrets.token_hex(4)
            self.convs[cid] = {"id": cid, "channel": channel, "created_at": iso(), "updated_at": iso(), "messages": []}
        conv = self.convs[cid]
        if m is not None and target is not None:
            return self._direct(conv, channel, text, target, m.text)
        run = self.hub.runs.submit(self.agent_id, m.text if m is not None and m.text and m.ref == self.agent_id else text)
        self.run_conv[run["id"]] = cid
        conv["messages"].append({"role": "user", "text": text, "ts": iso(), "run_id": run["id"]})
        conv["updated_at"] = iso()
        return {"conversation_id": cid, "run_id": run["id"]}

    def _direct_target(self, m: Any) -> tuple[str, str]:
        agent = self.hub.store.get_agent(m.ref) if m.kind in (None, "agent") else None
        team = self.hub.teams.find(m.ref) if m.kind in (None, "team") else None
        if agent is not None and team is not None and m.kind is None:
            raise Conflict(f"`{m.ref}` là cả agent và team", data={"candidates": [{"kind": "agent", "id": m.ref, "insert": f"@agent:{m.ref} "},
                                                                              {"kind": "team", "id": m.ref, "insert": f"@team:{m.ref} "}]})
        if agent is not None:
            return "agent", agent["id"]
        if team is not None:
            return "team", team["id"]
        cands = self.mentions({"q": m.ref, "limit": 5})
        flat = [{"kind": x["kind"], "id": x["id"], "insert": x["insert"]} for x in cands["agents"] + cands["teams"]][:5]
        raise Conflict(f"Không có agent/team `{m.ref}`", data={"candidates": flat, "ref": m.ref})

    def _direct(self, conv: dict[str, Any], channel: str, text: str, target: tuple[str, str], body: str) -> dict[str, Any]:
        kind, tid = target
        run_id = task_id = None
        if kind == "agent":
            run_id = self.hub.runs.submit(tid, body)["id"]
        else:
            task_id = self.hub.tasks.create({"team": tid, "title": body.splitlines()[0][:80], "body": body}, created_by="user")["id"]
        conv["messages"].append({"role": "user", "text": text, "ts": iso(), "run_id": run_id})
        note = f"▶ Đã giao trực tiếp cho {'team ' if kind == 'team' else ''}**{tid}** (lượt mới)."
        conv["messages"].append({"role": "notify", "text": note, "ts": iso(), "run_id": run_id, "notify_kind": "direct_started", "direct": True,
                                 "target_kind": kind, "target": tid, **({"agent_id": tid} if kind == "agent" else {"team_id": tid, "task_id": task_id})})
        conv["updated_at"] = iso()
        self.hub.publish(make_event("manager.reply", self.agent_id, {
            "conversation_id": conv["id"], "run_id": run_id, "text": note, "channel": channel, "kind": "notify", "notify_kind": "direct_started",
            "direct": True, "ok": True, **({"agent_id": tid} if kind == "agent" else {"team_id": tid, "task_id": task_id})}, run_id=run_id))
        direct = {"kind": kind, "target": tid, "run_id": run_id, "task_id": task_id, "mode": "new"}
        return {"conversation_id": conv["id"], "run_id": run_id, "direct": direct, "workstream_id": None}

    def mentions(self, p: dict[str, Any]) -> dict[str, Any]:
        mgr = getattr(self.hub, "manager", None)
        if mgr is not None and getattr(mgr, "direct", None) is not None:
            out = mgr.direct.candidates(p.get("q") or "", p.get("limit") or 8)
            out["agents"] = [a for a in out["agents"] if a["id"] != self.agent_id]
            return out
        q = str(p.get("q") or "").lstrip("@").lower()
        n = int(p.get("limit") or 8)
        agents = [{"kind": "agent", "id": a["id"], "name": a.get("name") or a["id"], "desc": str(a.get("description") or a.get("role") or "")[:60],
                   "state": "paused" if a.get("status") == "paused" else "idle", "running": 0, "disabled": a.get("status") == "paused",
                   "reason": "agent đang tạm dừng" if a.get("status") == "paused" else None, "insert": f"@{a['id']} "}
                  for a in self.hub.agents.list() if a["id"] != self.agent_id and (not q or q in a["id"])][:n]
        teams = [{"kind": "team", "id": t["id"], "name": t.get("name") or t["id"], "desc": str(t.get("description") or "")[:60],
                  "members": len(t.get("members") or []), "state": "estop" if t.get("estop") else "ok", "disabled": bool(t.get("estop")),
                  "reason": "team đang ESTOP" if t.get("estop") else None, "insert": f"@team:{t['id']} "}
                 for t in self.hub.teams.list() if not q or q in t["id"]][:n]
        return {"agents": agents, "teams": teams}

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
