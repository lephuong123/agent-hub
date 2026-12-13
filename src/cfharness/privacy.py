"""Riêng tư — nhãn dính `local_only` + MỘT cổng ra `egress_ok` (plan-local-models §5, PR5).

Nhãn dính
---------
Mọi dữ liệu sinh từ session/run `local_only` mang nhãn (cột `data_label`, migration v39): `runs`, `tasks` (kết quả), `task_comments`,
`questions`, `approval_requests`, `skills`, `ledger_entries`, `mem_facts|mem_entities|mem_episodes` (graph) + bảng `knowledge_labels`
cho từng MỤC memory (MEMORY.md/USER.md/memory.md của team — theo sha256 của mục). Phần lớn nhãn được gắn bởi TRIGGER SQLite
(`store.migrate_v39_privacy`) — mọi writer, kể cả đường chưa biết, đều dán nhãn. Tri thức (memory/skill/graph) được dán trong
`Ledger._commit` (hàm áp dụng duy nhất) theo `Change.data_label` (= `proposal_label`).

- Nhãn KHÔNG BAO GIỜ tự mất: không có writer nào đặt `data_label` về NULL ngoài `PrivacyService.declassify` (người, HUMAN_ONLY, audit).
- Giá trị lạ (không phải NULL) → coi là `local_only` (`label_of`).
- Mục memory bị sửa trong cùng thay đổi với một mục có nhãn bị gỡ → mục mới THỪA KẾ nhãn (patch / viết lại đường dẫn khi nhập hub).

Một cổng
--------
`egress_ok(label, sink)` — mọi chỗ đẩy nội dung tới `claude` cloud, notifier, MCP server, tầng tri thức chung, điều phối viên… gọi hàm
này. Không nhãn → luôn được. Có nhãn → chỉ `local_model`; `notify` / `mcp` khi NGƯỜI bật `data_policy.notify|mcp: content`; `lane` /
`export` khi người gọi đã kiểm điều kiện riêng (`allow=True`: thư mục lane được đánh dấu / người chọn kèm dữ liệu riêng tư).
Sink lạ → False (fail-closed).

Chính sách thực tế của một run (`effective_reasons`) = chặt nhất của: run_opts, agent, team, workspace (`data_policy.local_only_paths`),
thư mục filehub (`data_policy.local_only_filehub`), task (task + tổ tiên + hậu duệ), session resume, chuỗi run cha. Tính ở
`RunManager.submit` và tính LẠI ở `RunManager.tick` trước khi spawn (agent/team có thể vừa bị nâng mức).
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from .errors import Blocked, HubError, NotFound

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("cfharness.privacy")

LOCAL_ONLY = "local_only"
# chữ thay cho nội dung có nhãn trên kênh người đọc (Telegram/Slack/MCP): metadata + "xem trên web"
PRIVATE_TEXT = "[nội dung riêng tư (local_only) — xem trên web cfharness]"
# chữ thay cho nội dung có nhãn trong dữ liệu đưa vào prompt của model cloud (tiếng Anh — prompt gửi agent)
PRIVATE_TEXT_EN = "[withheld: local_only (private) content — not available to cloud models]"
# sentinel trong `hidden` của graph (GraphStore.visible): ẩn mọi hàng có nhãn — người xem là model cloud / kênh ngoài
HIDE_LABELLED = "@privacy:local_only"

SINK_CLOUD_MODEL = "cloud_model"  # prompt/ngữ cảnh của `claude` cloud (agent, điều phối viên, review/judge/curator/second opinion cloud)
SINK_LOCAL_MODEL = "local_model"  # model local (Ollama)
SINK_NOTIFY = "notify"  # Telegram / Slack / webhook
SINK_MCP = "mcp"  # output tool `hub_*` của MCP server (phiên Claude Code ngoài)
SINK_SHARED_TIER = "shared_tier"  # tầng tri thức team/global/USER nạp vào agent cloud
SINK_MANAGER = "manager"  # điều phối viên (luôn cloud)
SINK_EXPORT = "export"  # gói chẩn đoán / hub export / agent export
SINK_VOICE_ONLINE = "voice_online"  # giọng đọc trực tuyến của trình duyệt
SINK_LANE = "lane"  # cổng cfharness (thư mục chung Không gian số)
SINKS = (SINK_CLOUD_MODEL, SINK_LOCAL_MODEL, SINK_NOTIFY, SINK_MCP, SINK_SHARED_TIER, SINK_MANAGER, SINK_EXPORT, SINK_VOICE_ONLINE, SINK_LANE)

# cấu hình (nhánh `data_policy` ∈ integrity.SECURITY_KEYS, `config.set` HUMAN_ONLY; web: bước 2 — PR6)
CONFIG_KEYS: dict[str, Any] = {"notify": ("metadata", "content"), "mcp": ("metadata", "content"),
                               "local_only_paths": list, "local_only_filehub": list, "lane_write_folders": list}
# bảng có cột data_label (v39) — giải mật theo `kind`
LABEL_TABLES = {"run": ("runs", "id"), "task": ("tasks", "id"), "comment": ("task_comments", "id"), "question": ("questions", "id"),
                "approval": ("approval_requests", "id"), "ledger_entry": ("ledger_entries", "id"), "graph_fact": ("mem_facts", "id"),
                "graph_entity": ("mem_entities", "id"), "graph_episode": ("mem_episodes", "id")}
GRAPH_TABLES = ("mem_facts", "mem_entities", "mem_episodes")
TEXT_KEYS = ("text", "summary", "result", "result_summary", "result_json", "preview", "prompt", "prompt_preview", "args_preview",
             "result_preview", "reason", "detail", "question", "options", "note", "message", "body", "answer", "comment", "error",
             "draft", "delta", "input", "tool_input", "title_full")


# ============================================================================ nhãn + cổng
def label_of(v: Any) -> str | None:
    """NULL/rỗng = không nhãn; MỌI giá trị khác (kể cả lạ) = `local_only`."""
    return None if v in (None, "") else LOCAL_ONLY


def _cfg(config: Any, key: str, default: Any = None) -> Any:
    if config is None:
        return default
    try:
        v = config.get(f"data_policy.{key}")
    except Exception:  # fail-closed: cấu hình không đọc được → mặc định chặt
        log.debug("không đọc được data_policy.%s", key, exc_info=True)
        return default
    return default if v is None else v


def egress_ok(label: Any, sink: str, *, config: Any = None, allow: bool = False) -> bool:
    """MỘT cổng: nội dung mang `label` có được đi tới `sink` không. Không nhãn → luôn được."""
    if label_of(label) is None:
        return True
    if sink == SINK_LOCAL_MODEL:
        return True
    if sink == SINK_NOTIFY:
        return _cfg(config, "notify", "metadata") == "content"
    if sink == SINK_MCP:
        return _cfg(config, "mcp", "metadata") == "content"
    if sink in (SINK_LANE, SINK_EXPORT):
        return bool(allow)
    return False  # cloud_model, shared_tier, manager, voice_online, sink lạ


def validate_setting(key: str, value: Any) -> None:
    """`config.set data_policy[.<khoá>]` — chỉ khoá đã biết, kiểu đúng."""
    if key == "data_policy":
        if not isinstance(value, dict):
            raise ValueError("data_policy phải là object")
        for k, v in value.items():
            validate_setting(f"data_policy.{k}", v)
        return
    sub = key.split(".", 1)[1] if "." in key else ""
    if sub not in CONFIG_KEYS:
        raise ValueError(f"khoá không hợp lệ: {key} (được: {', '.join('data_policy.' + k for k in CONFIG_KEYS)})")
    spec = CONFIG_KEYS[sub]
    if isinstance(spec, tuple):
        if value not in spec:
            raise ValueError(f"{key} phải là {'|'.join(spec)}")
        return
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        raise ValueError(f"{key} phải là danh sách chuỗi")
    if sub == "local_only_paths" and not all(os.path.isabs(os.path.expanduser(x)) for x in value):
        raise ValueError(f"{key}: đường dẫn phải tuyệt đối")


# ============================================================================ đọc nhãn
def run_label(store: Any, run: Any) -> str | None:
    r = store.get_run(run) if isinstance(run, str) else run
    if not r:
        return None
    if label_of(r.get("data_label")) or label_of((r.get("run_opts") or {}).get("data_policy")):
        return LOCAL_ONLY
    return None


def session_label(store: Any, session_id: str | None) -> str | None:
    if not session_id:
        return None
    s = store.get_session(session_id) or {}
    return label_of(s.get("data_policy"))


def _one(conn: Any, sql: str, args: tuple[Any, ...]) -> Any:
    r = conn.execute(sql, args).fetchone()
    return r[0] if r else None


def row_label(conn: Any, kind: str, ident: str) -> str | None:
    t = LABEL_TABLES.get(kind)
    if t is None:
        raise HubError(f"loại không hợp lệ: {kind}")
    return label_of(_one(conn, f"SELECT data_label FROM {t[0]} WHERE {t[1]}=?", (ident,)))


def task_label(conn: Any, task_id: str | None) -> str | None:
    """Nhãn của task cho một run làm việc trên nó: task, TỔ TIÊN (việc giao từ ngữ cảnh riêng tư) và HẬU DUỆ (kết quả con chảy lên
    tổng hợp/review) — không đi ngang (task anh em không thừa kế nhau). Cả `overrides.data_policy` cũ (PR3)."""
    if not task_id:
        return None

    def own(tid: str) -> bool:
        r = conn.execute("SELECT data_label, overrides FROM tasks WHERE id=?", (tid,)).fetchone()
        if r is None:
            return False
        ov = r[1]
        return bool(label_of(r[0])) or (isinstance(ov, str) and '"data_policy"' in ov and '"local_only"' in ov)

    for direction in ("up", "down"):
        todo, seen = [task_id], set()
        while todo and len(seen) < 200:
            tid = todo.pop()
            if not tid or tid in seen:
                continue
            seen.add(tid)
            if own(tid):
                return LOCAL_ONLY
            if direction == "up":
                todo += [r[0] for r in conn.execute("SELECT origin_task_id FROM tasks WHERE id=?", (tid,))]
                todo += [r[0] for r in conn.execute("SELECT parent_id FROM task_links WHERE child_id=?", (tid,))]
            else:
                todo += [r[0] for r in conn.execute("SELECT child_id FROM task_links WHERE parent_id=?", (tid,))]
                todo += [r[0] for r in conn.execute("SELECT id FROM tasks WHERE origin_task_id=?", (tid,))]
    return None


def _under(path: str, roots: Iterable[str]) -> bool:
    try:
        p = os.path.normcase(os.path.realpath(os.path.expanduser(path)))
    except (OSError, ValueError):
        return False
    for r in roots:
        try:
            rr = os.path.normcase(os.path.realpath(os.path.expanduser(str(r))))
        except (OSError, ValueError):
            continue
        if p == rr or p.startswith(rr.rstrip(os.sep) + os.sep):
            return True
    return False


def workspace_label(config: Any, cwd: Any = None, filehub: Any = None) -> str | None:
    if cwd and not str(cwd).startswith("filehub:") and _under(str(cwd), _cfg(config, "local_only_paths", []) or []):
        return LOCAL_ONLY
    name = filehub
    if not name and cwd and str(cwd).startswith("filehub:"):
        name = str(cwd)[len("filehub:"):].split("/", 1)[0]
    if name and str(name) in [str(x) for x in (_cfg(config, "local_only_filehub", []) or [])]:
        return LOCAL_ONLY
    return None


def team_label(store: Any, team_id: str | None) -> str | None:
    if not team_id:
        return None
    r = store.conn.execute("SELECT policies FROM teams WHERE id=?", (team_id,)).fetchone()
    if r is None or not r[0]:
        return None
    pol = r[0]
    if isinstance(pol, str):
        import json

        try:
            pol = json.loads(pol)
        except ValueError:
            return LOCAL_ONLY  # chính sách hỏng → chặt (chưa rõ nhãn = local_only)
    return label_of((pol or {}).get("data_policy")) if isinstance(pol, dict) else None


def effective_reasons(hub: Any, agent: dict[str, Any] | None, *, run_opts: dict[str, Any] | None = None, team_id: str | None = None,
                      task_id: str | None = None, cwd: Any = None, session_id: str | None = None,
                      parent_run_id: str | None = None) -> list[str]:
    """Các nguồn đang ép run vào `local_only` (rỗng = không nhãn). Lỗi đọc nguồn → coi là có nhãn (fail-closed)."""
    store, out = hub.store, []
    opts = run_opts or {}
    try:
        if label_of(opts.get("data_policy")):
            out.append("run")
        if label_of((agent or {}).get("data_policy")):
            out.append("agent")
        if team_label(store, team_id):
            out.append("team")
        if workspace_label(hub.config, cwd, opts.get("filehub")):
            out.append("workspace")
        if task_label(store.conn, task_id):
            out.append("task")
        if session_label(store, session_id):
            out.append("session")
        seen: set[str] = set()
        pid = parent_run_id
        while pid and pid not in seen and len(seen) < 50:
            seen.add(pid)
            p = store.get_run(pid)
            if p is None:
                break
            if run_label(store, p) or session_label(store, p.get("session_id")):
                out.append("parent_run")
                break
            if not task_id and p.get("task_id") and task_label(store.conn, p["task_id"]):
                out.append("task")
                break
            pid = p.get("parent_run_id")
    except Exception:  # fail-closed: không đọc được nguồn nhãn → coi như local_only (không bao giờ đẩy nội dung ra cloud khi nghi ngờ)
        log.warning("không xác định được nhãn riêng tư — coi là local_only", exc_info=True)
        out.append("unknown")
    return out


def spawn_block(hub: Any, run: dict[str, Any], agent: dict[str, Any]) -> tuple[bool, str | None]:
    """Tính LẠI lúc spawn (`RunManager.tick`). → (có nhãn, lý do chặn khi run cloud có nhãn)."""
    from .providers import run_provider

    reasons = effective_reasons(hub, agent, run_opts=run.get("run_opts"), team_id=run.get("team_id"), task_id=run.get("task_id"),
                                cwd=run.get("cwd"), session_id=run.get("session_id") if run.get("resumed_from_session") else None,
                                parent_run_id=run.get("parent_run_id"))
    if not reasons:
        return False, None
    if run_provider(run) != "ollama":
        return True, (f"chính sách dữ liệu local_only ({', '.join(reasons)}) — run trên provider cloud bị chặn lúc khởi chạy "
                      "(nội dung không được rời máy). Chạy lại trên provider ollama.")
    return True, None


# ============================================================================ người xem
def viewer_cloud(hub: Any, caller: Any = None) -> bool:
    """Người gọi hiện tại là "model cloud / kênh ngoài" → chỉ được metadata của dữ liệu có nhãn.
    Điều phối viên: luôn (cloud). Agent: run của nó không có nhãn. MCP server (token `mcp`): trừ khi người bật `data_policy.mcp: content`.
    Người (CLI/TUI/web/chat của người) và nội bộ: không."""
    from .auth import current_caller

    c = caller if caller is not None else current_caller()
    if c is None:
        return False
    if getattr(c, "manager", None):
        return True
    if c.is_agent:
        if c.agent_id and getattr(hub, "manager", None) is not None and hub.manager.is_manager(c.agent_id):
            return True
        return not (c.run_id and run_label(hub.store, c.run_id))
    if getattr(c, "cred", None) == "mcp":
        return not egress_ok(LOCAL_ONLY, SINK_MCP, config=hub.config)
    return False


def _mask_value(v: Any, en: bool) -> Any:
    if v in (None, "", [], {}):
        return v
    return PRIVATE_TEXT_EN if en else PRIVATE_TEXT


def mask_fields(d: dict[str, Any], keys: Iterable[str] = TEXT_KEYS, *, en: bool = False) -> dict[str, Any]:
    out = dict(d)
    for k in keys:
        if k in out:
            out[k] = _mask_value(out[k], en)
    out["data_label"] = LOCAL_ONLY
    return out


def mask_run(run: dict[str, Any], *, en: bool = True) -> dict[str, Any]:
    """Bản metadata của run có nhãn (prompt/kết quả/lỗi/diff bị thay)."""
    out = mask_fields(run, ("prompt", "summary", "result", "result_json", "error", "prompt_preview"), en=en)
    if "diff" in out and out["diff"]:
        out["diff"] = None
    return out


def _title_private(d: dict[str, Any]) -> bool:
    """Tiêu đề có nhãn: do agent/lead viết (lead tách việc từ dữ liệu riêng tư) HOẶC không rõ ai viết (payload event, kết quả lạ —
    fail-closed). Tiêu đề do người/điều phối viên đặt là metadata, giữ nguyên (như `mask_task`)."""
    who = d.get("created_by")
    return who in (None, "") or str(who).startswith(("agent:", "lead:"))


def _mask_title(out: dict[str, Any], src: dict[str, Any], en: bool) -> dict[str, Any]:
    if isinstance(out.get("title"), str) and out["title"] and _title_private(src):
        out["title"] = PRIVATE_TEXT_EN if en else PRIVATE_TEXT
    return out


def mask_task(t: dict[str, Any], *, en: bool = True) -> dict[str, Any]:
    """Bản metadata của task có nhãn: body/kết quả/bình luận bị thay; tiêu đề giữ khi do người/điều phối viên đặt."""
    out = mask_fields(t, ("body", "result_summary", "result_json"), en=en)
    if str(t.get("created_by") or "").startswith(("agent:", "lead:")):
        out["title"] = PRIVATE_TEXT_EN if en else PRIVATE_TEXT
    if isinstance(out.get("comments"), list):
        out["comments"] = [dict(c, text=PRIVATE_TEXT_EN if en else PRIVATE_TEXT, data_label=LOCAL_ONLY) for c in out["comments"]]
    if isinstance(out.get("runs"), list):
        out["runs"] = [mask_run(r, en=en) if isinstance(r, dict) else r for r in out["runs"]]
    return out


def task_view(hub: Any, t: dict[str, Any], *, en: bool = True) -> dict[str, Any]:
    """Task như người xem cloud thấy: có nhãn (task / tổ tiên / hậu duệ) → metadata; bình luận có nhãn → thay chữ."""
    if task_label(hub.store.conn, t.get("id")) or label_of(t.get("data_label")):
        return mask_task(t, en=en)
    out = dict(t)
    if isinstance(out.get("comments"), list):
        out["comments"] = [dict(c, text=PRIVATE_TEXT_EN if en else PRIVATE_TEXT) if label_of(c.get("data_label")) else c for c in out["comments"]]
    if isinstance(out.get("runs"), list):
        out["runs"] = [mask_run(r, en=en) if isinstance(r, dict) and run_label(hub.store, r) else r for r in out["runs"]]
    return out


def event_label(hub: Any, ev: Any) -> str | None:
    """Nhãn của một HubEvent theo run / task / approval / câu hỏi mà nó nói tới."""
    store = hub.store
    try:
        if label_of((ev.payload or {}).get("data_label")):
            return LOCAL_ONLY
        if getattr(ev, "run_id", None) and run_label(store, ev.run_id):
            return LOCAL_ONLY
        if getattr(ev, "task_id", None) and task_label(store.conn, ev.task_id):
            return LOCAL_ONLY
        p = ev.payload or {}
        for key, kind in (("request_id", "approval"), ("question_id", "question"), ("run_id", "run"), ("task_id", "task")):
            v = p.get(key)
            if isinstance(v, str) and v and row_label(store.conn, kind, v):
                return LOCAL_ONLY
        sid = getattr(ev, "session_id", None)
        if sid and session_label(store, sid):
            return LOCAL_ONLY
    except Exception:  # fail-closed: không xác định được → coi là có nhãn
        log.debug("không xác định được nhãn của event %s", getattr(ev, "type", "?"), exc_info=True)
        return LOCAL_ONLY
    return None


def notify_event(hub: Any, ev: Any) -> Any:
    """Event cho notifier (Telegram/Slack/webhook): có nhãn + người chưa bật `data_policy.notify: content` → bản sao với payload chỉ
    metadata (chữ tự do thay bằng `PRIVATE_TEXT`). Không đổi event gốc trên bus."""
    if ev.type.startswith(("web.", "audit.", "provider.", "admin.", "hub.")):
        return ev
    lbl = event_label(hub, ev)
    if egress_ok(lbl, SINK_NOTIFY, config=hub.config):
        return ev
    import copy

    out = copy.copy(ev)
    pl = dict(ev.payload or {})
    out.payload = _mask_title(mask_fields(pl), pl, False)  # tiêu đề task trong payload (vd golden.suggestion_opened) — review #256
    return out


# method đọc mà MCP server (phiên Claude Code ngoài, token `mcp`) dùng — kết quả qua `mask_external` (daemon._dispatch_inner)
MCP_MASKED = frozenset({"mcp.events", "mcp.run_status", "mcp.task_events", "mcp.open_requests", "task.get", "task.get_many", "task.list", "team.get", "agent.get",
                        "knowledge.show", "learn.feed", "learn.ledger", "run.get", "run.list", "question.list", "approval.list"})
_REF_KIND = (("request_id", "approval"), ("question_id", "question"), ("run_id", "run"), ("task_id", "task"))


def _obj_label(hub: Any, d: dict[str, Any]) -> str | None:
    store = hub.store
    if label_of(d.get("data_label")):
        return LOCAL_ONLY
    ident = str(d.get("id") or "")
    try:
        if ident.startswith("r_") and run_label(store, ident):
            return LOCAL_ONLY
        if ident.startswith("t_") and task_label(store.conn, ident):
            return LOCAL_ONLY
        if ident.startswith("ap_") and row_label(store.conn, "approval", ident):
            return LOCAL_ONLY
        if ident.startswith("q_") and row_label(store.conn, "question", ident):
            return LOCAL_ONLY
        for key, kind in _REF_KIND:
            v = d.get(key)
            if isinstance(v, str) and v and (task_label(store.conn, v) if kind == "task" else row_label(store.conn, kind, v)):
                return LOCAL_ONLY
    except Exception:  # fail-closed
        log.debug("không xác định được nhãn của một mục kết quả", exc_info=True)
        return LOCAL_ONLY
    return None


def _mask_tree(v: Any) -> Any:
    if isinstance(v, dict):
        out = {k: (_mask_value(x, False) if k in TEXT_KEYS and isinstance(x, (str, list, dict)) else _mask_tree(x)) for k, x in v.items()}
        return _mask_title(out, v, False)
    if isinstance(v, list):
        return [_mask_tree(x) for x in v]
    return v


def mask_external(hub: Any, obj: Any, *, _depth: int = 0) -> Any:
    """Kết quả RPC cho người xem ngoài (MCP server): mọi object nói tới run/task/approval/câu hỏi mang nhãn → chữ tự do thay bằng
    `PRIVATE_TEXT` (cả cây con). Tri thức: mục memory/skill có nhãn bị bỏ ở nguồn (vis.hide_labelled / knowledge.show)."""
    if _depth > 12:
        return obj
    if isinstance(obj, list):
        return [mask_external(hub, x, _depth=_depth + 1) for x in obj]
    if isinstance(obj, dict):
        if _obj_label(hub, obj):
            out = _mask_tree(obj)
            out["data_label"] = LOCAL_ONLY
            return out
        return {k: mask_external(hub, x, _depth=_depth + 1) for k, x in obj.items()}
    return obj


# ============================================================================ tri thức (memory theo mục, skill, graph)
def entry_sha(text: str) -> str:
    return hashlib.sha256(" ".join(str(text or "").split()).encode("utf-8")).hexdigest()


def memory_kind(path: Any) -> str:
    return "user" if Path(str(path)).name == "USER.md" else "memory"


def labelled_shas(conn: Any, scope: str, owner: str | None, kind: str) -> set[str]:
    try:
        return {r[0] for r in conn.execute("SELECT entry_sha FROM knowledge_labels WHERE scope=? AND owner_id=? AND kind=?",
                                           (scope, owner or "", kind))}
    except Exception:  # bảng chưa có (DB cũ đang nâng cấp) → không có nhãn mục nào
        log.debug("không đọc được knowledge_labels", exc_info=True)
        return set()


def filter_entries(conn: Any, scope: str, owner: str | None, kind: str, entries: list[str]) -> list[str]:
    """Bỏ mục memory có nhãn (người xem là model cloud)."""
    shas = labelled_shas(conn, scope, owner, kind)
    return [e for e in entries if entry_sha(e) not in shas] if shas else list(entries)


def proposal_label(hub: Any, prop: dict[str, Any]) -> str | None:
    """Nhãn của một proposal tri thức: agent local_only, run nguồn (+ session), review job (session/run nguồn), episode graph,
    nhãn tường minh trong payload (`_data_label`: graph_mirror từ mục memory có nhãn)."""
    store = hub.store
    try:
        pl = prop.get("payload") or {}
        if label_of(pl.get("_data_label")):
            return LOCAL_ONLY
        ag = store.get_agent(prop["agent_id"]) if prop.get("agent_id") else None
        if label_of((ag or {}).get("data_policy")) and prop.get("created_by") != "user":
            return LOCAL_ONLY
        if prop.get("run_id"):
            r = store.get_run(prop["run_id"])
            if r and (run_label(store, r) or session_label(store, r.get("session_id"))):
                return LOCAL_ONLY
        ep = pl.get("episode") if isinstance(pl.get("episode"), dict) else {}
        if ep.get("session_id") and session_label(store, ep["session_id"]):
            return LOCAL_ONLY
        if ep.get("run_id") and run_label(store, ep["run_id"]):
            return LOCAL_ONLY
        if prop.get("review_job_id"):
            j = store.conn.execute("SELECT source_run_id, source_session_id FROM review_jobs WHERE id=?", (prop["review_job_id"],)).fetchone()
            if j and ((j[0] and run_label(store, j[0])) or session_label(store, j[1])):
                return LOCAL_ONLY
    except Exception:  # fail-closed
        log.warning("không xác định được nhãn của proposal — coi là local_only", exc_info=True)
        return LOCAL_ONLY
    return None


def on_ledger_commit(hub: Any, ch: Any, entry_id: str, before: bytes | None, after: bytes | None) -> None:
    """Trong transaction của `Ledger._commit`: dán nhãn đích theo `ch.data_label`; memory theo MỤC (thừa kế khi sửa mục có nhãn)."""
    conn = hub.store.conn
    lbl = label_of(getattr(ch, "data_label", None))
    if lbl:
        conn.execute("UPDATE ledger_entries SET data_label=? WHERE id=?", (lbl, entry_id))
    if ch.kind == "file" and ch.target in ("memory", "user_profile", "user") and ch.path is not None:
        from .knowledge.store import parse_memory

        def ents(b: bytes | None) -> list[str]:
            return parse_memory(b.decode("utf-8", "replace")) if b else []

        kind, owner = memory_kind(ch.path), ch.owner_id or ""
        bset = {entry_sha(e) for e in ents(before)}
        added = [e for e in ents(after) if entry_sha(e) not in bset]
        if not added:
            return
        if not lbl:
            aset = {entry_sha(e) for e in ents(after)}
            removed = bset - aset
            have = labelled_shas(conn, ch.scope, owner, kind)
            if not (removed & have):
                return
            lbl = LOCAL_ONLY  # mục có nhãn bị sửa/thay trong cùng thay đổi → mục mới thừa kế nhãn
        for e in added:
            conn.execute("INSERT OR IGNORE INTO knowledge_labels (scope, owner_id, kind, entry_sha, label, ledger_entry_id, created_at) "
                         "VALUES (?,?,?,?,?,?,datetime('now'))", (ch.scope, owner, kind, entry_sha(e), lbl, entry_id))
    elif ch.kind == "tree" and lbl and not getattr(ch, "archive", False):
        okey = ch.owner_id if ch.scope != "global" else "global"
        conn.execute("UPDATE skills SET data_label=? WHERE scope=? AND owner_id=? AND name=?", (lbl, ch.scope, okey, ch.target_ref))
    elif ch.kind == "graph" and lbl:
        for m in getattr(ch, "graph_rows", None) or []:
            if m.get("table") in GRAPH_TABLES and (m.get("row") or {}).get("id"):
                conn.execute(f"UPDATE {m['table']} SET data_label=? WHERE id=?", (lbl, m["row"]["id"]))


def skill_labelled(conn: Any, scope: str, owner: str | None, name: str) -> bool:
    okey = owner if scope != "global" else "global"
    return bool(label_of(_one(conn, "SELECT data_label FROM skills WHERE scope=? AND owner_id=? AND name=?", (scope, okey or "", name))))


# ============================================================================ dịch vụ: nâng / hạ / giải mật / đặt lại tri thức
class PrivacyService:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub

    def _pub(self, etype: str, agent_id: str | None, payload: dict[str, Any]) -> None:
        from .events import make_event

        self.hub.publish(make_event(etype, agent_id, payload))

    def status(self, p: dict[str, Any] | None = None) -> dict[str, Any]:
        """Chỉ số đếm (không nội dung): agent/team local_only, số mục có nhãn theo loại, cấu hình `data_policy`."""
        conn = self.hub.store.conn
        p = p or {}
        aid = p.get("agent")
        counts: dict[str, int] = {}
        for kind, (table, _k) in LABEL_TABLES.items():
            try:
                if aid and table in ("runs", "questions", "approval_requests", "ledger_entries"):
                    n = _one(conn, f"SELECT COUNT(*) FROM {table} WHERE data_label IS NOT NULL AND agent_id=?", (aid,))
                elif aid and table in GRAPH_TABLES:
                    n = _one(conn, f"SELECT COUNT(*) FROM {table} WHERE data_label IS NOT NULL AND owner_id=?", (aid,))
                else:
                    n = _one(conn, f"SELECT COUNT(*) FROM {table} WHERE data_label IS NOT NULL", ())
            except Exception:  # bảng tuỳ chọn (graph) chưa có
                log.debug("không đếm được nhãn ở %s", table, exc_info=True)
                n = 0
            counts[kind] = int(n or 0)
        counts["memory_entry"] = int(_one(conn, "SELECT COUNT(*) FROM knowledge_labels" + (" WHERE scope='agent' AND owner_id=?" if aid else ""),
                                          (aid,) if aid else ()) or 0)
        counts["skill"] = int(_one(conn, "SELECT COUNT(*) FROM skills WHERE data_label IS NOT NULL" + (" AND owner_id=?" if aid else ""),
                                   (aid,) if aid else ()) or 0)
        agents = [r[0] for r in conn.execute("SELECT id FROM agents WHERE data_policy IS NOT NULL AND deleted_at IS NULL ORDER BY id")]
        teams = [r[0] for r in conn.execute("SELECT id, policies FROM teams WHERE archived_at IS NULL") if team_label(self.hub.store, r[0])]
        cfg = {k: _cfg(self.hub.config, k) for k in CONFIG_KEYS}
        return {"agents": agents, "teams": teams, "labelled": counts, "config": cfg}

    def _target(self, p: dict[str, Any]) -> tuple[str, str]:
        if p.get("agent"):
            aid = str(p["agent"])
            self.hub.agents.get_row(aid)
            return "agent", aid
        if p.get("team"):
            tid = str(p["team"])
            if self.hub.teams.find(tid) is None:
                raise NotFound(f"không tìm thấy team '{tid}'")
            return "team", tid
        raise HubError("thiếu tham số 'agent' hoặc 'team'", code=-32602)

    def raise_(self, p: dict[str, Any]) -> dict[str, Any]:
        """Nâng mức (thêm local_only) cho agent/team — người hoặc điều phối viên. Session cloud cũ thôi dùng (resume/continue của nó bị
        chặn ở `resolve_for_submit`; việc mới mở session local)."""
        from .auth import require_human

        from .auth import current_caller

        require_human("nâng chính sách dữ liệu", allow_manager=True)
        kind, ident = self._target(p)
        c = current_caller()
        # actor lấy từ NGƯỜI GỌI (không tin tham số): điều phối viên → `manager:<id>` (AGENTS.md M7 MGR-CORE) — review #256
        actor = f"manager:{c.manager}" if c is not None and getattr(c, "manager", None) else str(p.get("actor") or "user")
        if kind == "agent":
            self.hub.agents.update(ident, {"data_policy": LOCAL_ONLY}, actor=actor)
        else:
            self.hub.teams.update(ident, {"policies": {"data_policy": LOCAL_ONLY}})
        self._pub("privacy.raised", ident if kind == "agent" else None, {"kind": kind, "id": ident, "data_policy": LOCAL_ONLY})
        return {"kind": kind, "id": ident, "data_policy": LOCAL_ONLY}

    def lower(self, p: dict[str, Any]) -> dict[str, Any]:
        """Hạ mức (gỡ local_only) — CHỈ NGƯỜI (HUMAN_ONLY, không ∈ MANAGER_ALLOWED, audit). Nhãn cũ GIỮ NGUYÊN: dữ liệu đã sinh vẫn chỉ
        đi local; tri thức có nhãn của agent không vào prompt cloud tới khi người giải mật từng mục (`privacy.declassify`) hoặc đặt lại
        (`privacy.reset_knowledge`). `confirm` phải là id đích (bước 2 của người)."""
        from .auth import require_human

        require_human("hạ chính sách dữ liệu (gỡ local_only)")
        kind, ident = self._target(p)
        if str(p.get("confirm") or "") != ident:
            raise HubError(f"cần xác nhận: confirm='{ident}' (hạ mức không giải mật dữ liệu cũ)", code=-32602)
        if kind == "agent":
            self.hub.agents.update(ident, {"data_policy": None}, actor="user", allow_lower=True)
        else:
            self.hub.teams.update(ident, {"policies": {"data_policy": None}}, allow_lower=True)
        st = self.status({"agent": ident} if kind == "agent" else {})
        self._pub("privacy.lowered", ident if kind == "agent" else None, {"kind": kind, "id": ident})
        return {"kind": kind, "id": ident, "data_policy": None, "labels_kept": st["labelled"],
                "note": "nhãn cũ giữ nguyên — giải mật từng mục (privacy.declassify) hoặc đặt lại tri thức agent (privacy.reset_knowledge)"}

    def declassify(self, p: dict[str, Any]) -> dict[str, Any]:
        """Giải mật MỘT mục (người): `{kind, id}` (kind ∈ LABEL_TABLES | session) hoặc `{kind: skill, scope, owner, name}` hoặc
        `{kind: memory_entry, scope, owner, store: memory|user, entry_sha}`. Ghi audit (wrap_with_audit) + event `privacy.declassified`."""
        from .auth import require_human

        require_human("giải mật dữ liệu local_only")
        kind = str(p.get("kind") or "")
        conn = self.hub.store.conn
        with self.hub.store.tx():
            if kind in LABEL_TABLES:
                ident = str(p.get("id") or "")
                table, key = LABEL_TABLES[kind]
                n = conn.execute(f"UPDATE {table} SET data_label=NULL WHERE {key}=? AND data_label IS NOT NULL", (ident,)).rowcount
                if kind == "run" and n:
                    r = self.hub.store.get_run(ident) or {}
                    opts = dict(r.get("run_opts") or {})
                    if opts.pop("data_policy", None) is not None:
                        self.hub.store.update_run(ident, {"run_opts": opts or None})
                if kind == "task":
                    # nhãn kiểu PR3 nằm trong `overrides.data_policy` — `task_label` đọc cả hai nên phải gỡ cả hai (review #256)
                    n += conn.execute("UPDATE tasks SET overrides=json_remove(overrides, '$.data_policy') WHERE id=? AND overrides IS NOT NULL "
                                      "AND json_valid(overrides) AND json_extract(overrides, '$.data_policy') IS NOT NULL", (ident,)).rowcount
                ref = ident
            elif kind == "session":
                ref = str(p.get("id") or "")
                n = conn.execute("UPDATE sessions SET data_policy=NULL WHERE id=? AND data_policy IS NOT NULL", (ref,)).rowcount
            elif kind == "skill":
                scope, owner, name = str(p.get("scope") or "agent"), str(p.get("owner") or ""), str(p.get("name") or "")
                okey = owner if scope != "global" else "global"
                n = conn.execute("UPDATE skills SET data_label=NULL WHERE scope=? AND owner_id=? AND name=? AND data_label IS NOT NULL",
                                 (scope, okey, name)).rowcount
                ref = f"{scope}/{okey}/{name}"
            elif kind == "memory_entry":
                scope, owner = str(p.get("scope") or "agent"), str(p.get("owner") or "")
                store_kind, sha = str(p.get("store") or "memory"), str(p.get("entry_sha") or "")
                n = conn.execute("DELETE FROM knowledge_labels WHERE scope=? AND owner_id=? AND kind=? AND entry_sha=?",
                                 (scope, owner, store_kind, sha)).rowcount
                ref = f"{scope}/{owner}/{store_kind}#{sha[:12]}"
            else:
                raise HubError(f"kind không hợp lệ: {kind} (được: {', '.join([*LABEL_TABLES, 'session', 'skill', 'memory_entry'])})", code=-32602)
        if not n:
            raise NotFound(f"không có mục có nhãn: {kind} {ref}")
        self._pub("privacy.declassified", None, {"kind": kind, "ref": ref})
        out: dict[str, Any] = {"kind": kind, "ref": ref, "declassified": int(n)}
        if kind == "task" and task_label(conn, ref):
            # task cha/con còn nhãn → task này VẪN riêng tư (thừa kế) — nói rõ thay vì báo "đã giải mật" suông
            out["still_labelled"] = True
            out["note"] = "task cha hoặc task con vẫn mang nhãn local_only — task này vẫn riêng tư cho tới khi giải mật cả chúng"
        return out

    def labelled_knowledge(self, agent_id: str) -> dict[str, Any]:
        """Danh mục (chỉ định danh, không nội dung) tri thức có nhãn của agent — cho hộp thoại hạ mức (PR6)."""
        conn = self.hub.store.conn
        mem = [{"store": r[0], "entry_sha": r[1]} for r in conn.execute(
            "SELECT kind, entry_sha FROM knowledge_labels WHERE scope='agent' AND owner_id=? ORDER BY created_at", (agent_id,))]
        skills = [r[0] for r in conn.execute("SELECT name FROM skills WHERE scope='agent' AND owner_id=? AND data_label IS NOT NULL", (agent_id,))]
        facts: list[str] = []
        try:
            facts = [r[0] for r in conn.execute("SELECT id FROM mem_facts WHERE scope='agent' AND owner_id=? AND data_label IS NOT NULL "
                                                 "AND retracted_by IS NULL", (agent_id,))]
        except Exception:  # graph chưa có
            log.debug("không đọc được mem_facts", exc_info=True)
        return {"memory_entries": mem, "skills": skills, "graph_facts": facts}

    def reset_knowledge(self, p: dict[str, Any]) -> dict[str, Any]:
        """Đặt lại tri thức CÓ NHÃN của agent (người): gỡ mục memory có nhãn, lưu trữ skill có nhãn, gỡ fact graph có nhãn — qua pipeline
        (`created_by=user` → ledger, rollback được). `confirm` = id agent."""
        from .auth import require_human

        require_human("đặt lại tri thức agent")
        aid = str(p.get("agent") or "")
        self.hub.agents.get_row(aid)
        if str(p.get("confirm") or "") != aid:
            raise HubError(f"cần xác nhận: confirm='{aid}'", code=-32602)
        lk = self.labelled_knowledge(aid)
        ks, pipe = self.hub.knowledge, self.hub.learning.pipeline
        done: dict[str, Any] = {"memory_entries": 0, "skills": [], "graph_facts": 0, "errors": []}
        for store_kind in ("memory", "user"):
            shas = {m["entry_sha"] for m in lk["memory_entries"] if m["store"] == store_kind}
            if not shas:
                continue
            from .knowledge.store import parse_memory

            path = ks.memory_path("agent", aid, store_kind)
            ents = parse_memory(path.read_text(encoding="utf-8")) if path.exists() else []
            ops = [{"action": "remove", "old_text": e} for e in ents if entry_sha(e) in shas]
            if not ops:
                continue
            try:
                pipe.propose(target="memory", op="patch", agent_id=aid, scope="agent", created_by="user",
                             payload={"store": store_kind, "operations": ops}, rationale="privacy: reset labelled knowledge")
                done["memory_entries"] += len(ops)
            except (Blocked, HubError) as e:
                done["errors"].append(f"memory/{store_kind}: {e.message[:200]}")
        for name in lk["skills"]:
            try:
                pipe.propose(target="skill", op="archive", agent_id=aid, scope="agent", target_ref=name, created_by="user",
                             payload={"name": name, "reason": "user: privacy reset"}, rationale="privacy: reset labelled knowledge")
                done["skills"].append(name)
            except (Blocked, HubError) as e:
                done["errors"].append(f"skill/{name}: {e.message[:200]}")
        if lk["graph_facts"]:
            try:
                self.hub.learning.graph_write(aid, [{"action": "invalidate_fact", "fact_id": f} for f in lk["graph_facts"]], scope="agent", created_by="user",
                                              rationale="privacy: reset labelled knowledge")
                done["graph_facts"] = len(lk["graph_facts"])
            except (Blocked, HubError) as e:
                done["errors"].append(f"graph: {e.message[:200]}")
        self._pub("privacy.knowledge_reset", aid, {"agent": aid, "memory_entries": done["memory_entries"], "skills": len(done["skills"]),
                                                   "graph_facts": done["graph_facts"]})
        return done


def attach(hub: "Hub") -> None:
    hub.privacy = PrivacyService(hub)  # type: ignore[attr-defined]
