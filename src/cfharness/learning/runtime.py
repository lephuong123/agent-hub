"""Nối vòng học vào `RunManager._prepare_spec` (FR-RT-10, FR-LN-03).

- `system_prompt_for(hub, run, agent)`: run MỚI → quy ước hub + SOUL + charter team (run có `team_id`, H-15) + memory
  snapshot + chỉ mục skill (FR-RT-10, đúng thứ tự (1)…(6));
  run RESUME/FORK → dùng lại ĐÚNG system prompt của session gốc (frozen snapshot như Hermes: thay đổi memory/skill chỉ
  có hiệu lực từ session mới; hash giống → giữ prompt cache, FR-OB-04). Văn bản lưu content-addressed ở
  `HUB_HOME/prompts/<hash>.md` (0600).
- `apply_mcp(...)`: run review (`run_opts.learning_review`) → CHỈ MCP `hub-self` vai trò `learning`, `--tools Read,Grep,Glob`,
  `--permission-prompts none`, không hub-guard/permission tool, không MCP của agent (FR-LN-03). Run thường có skill →
  thêm `hub-self` vai trò `knowledge` (skills_list/skill_view) nếu run chưa có hub-self.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..prompt import build_system_prompt, prompt_hash

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..hub import Hub

REVIEW_TOOLS = ["Read", "Grep", "Glob"]


def _prompts_dir(hub: "Hub") -> Path:
    d = hub.paths.home / "prompts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_prompt(hub: "Hub", text: str) -> str:
    h = prompt_hash(text)
    p = _prompts_dir(hub) / f"{h}.md"
    if not p.exists():
        tmp = p.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(p)
    return h


def load_prompt(hub: "Hub", h: str | None) -> str | None:
    if not h:
        return None
    p = _prompts_dir(hub) / f"{h}.md"
    return p.read_text(encoding="utf-8") if p.exists() else None


def system_prompt_for(hub: "Hub", run: dict[str, Any], agent: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    sess = run.get("resumed_from_session")
    if sess:
        r = hub.store.conn.execute("SELECT system_prompt_hash FROM runs WHERE session_id=? AND system_prompt_hash IS NOT NULL ORDER BY queued_at LIMIT 1", (sess,)).fetchone()
        text = load_prompt(hub, r[0] if r else None)
        if text is not None:
            return text, {"reused_session_prompt": True, "skills": None}
    home = Path(agent["home_path"])
    soul_path = home / "SOUL.md"
    soul = soul_path.read_text(encoding="utf-8") if soul_path.exists() else ""
    blocks: list[str] = []
    info: dict[str, Any] = {"skills": 0}
    ks = getattr(hub, "knowledge", None)
    if ks is not None:
        try:
            from ..knowledge.prompt_blocks import build_knowledge_blocks

            # PR5: run không phải model local → bỏ tri thức mang nhãn local_only (mọi tầng)
            blocks, info = build_knowledge_blocks(ks, agent["id"], home=home, hide_labelled=(run.get("provider") or "cloud") != "ollama")
        except Exception:  # pragma: no cover - tri thức hỏng không chặn run
            import logging

            logging.getLogger("cfharness.learning").exception("không dựng được khối tri thức cho %s", agent["id"])
    from ..browser import effective_mode

    text = build_system_prompt(agent["id"], soul, blocks, charter=team_charter(hub, run.get("team_id")), browser=effective_mode(agent, hub.config),
                               cli_ref=_manager_cli_ref(hub, agent["id"]), shared_folders=_shared_folders(hub), pdf_note=_pdf_note(hub),
                               workspace_rules=_workspace_rules(hub, run, agent), long_commands=_heavy_enforced(hub))
    _warn_if_large(hub, agent["id"], text)
    save_prompt(hub, text)
    return text, info


def _heavy_enforced(hub: "Hub") -> bool:
    try:
        return bool(hub.config.get("workspace.heavy.enforce"))
    except KeyError:
        return False


def _warn_if_large(hub: "Hub", agent_id: str, text: str) -> None:
    """Prompt vượt `runtime.claude.system_prompt_warn_chars` → log cảnh báo kèm các khối lớn nhất (không chặn run)."""
    from ..prompt import SYSTEM_PROMPT_WARN_CHARS, size_summary

    try:
        limit = int(hub.config.get("runtime.claude.system_prompt_warn_chars") or SYSTEM_PROMPT_WARN_CHARS)
    except Exception:  # best-effort: cấu hình lạ → ngưỡng mặc định  # pragma: no cover
        limit = SYSTEM_PROMPT_WARN_CHARS
    if len(text) > limit:
        import logging

        logging.getLogger("cfharness.learning").warning("system prompt của %s vượt ngưỡng %d: %s", agent_id, limit, size_summary(text))


def _workspace_rules(hub: "Hub", run: dict[str, Any], agent: dict[str, Any]) -> str | None:
    """Khối "Workspace rules" (prompt.workspace_rules_block) — lỗi không chặn run."""
    try:
        from ..prompt import workspace_rules_block

        return workspace_rules_block(workspace_context(hub, run, agent)) or None
    except Exception:  # pragma: no cover - khối phụ hỏng không chặn run
        import logging

        logging.getLogger("cfharness.learning").exception("không dựng được khối workspace rules cho %s", agent.get("id"))
        return None


def _in_git(path: Path) -> bool:
    """Thư mục (hoặc tổ tiên) có `.git` (thư mục ở checkout chính, file ở worktree) — không gọi git (rẻ, dựng prompt mỗi run)."""
    try:
        p = path.expanduser().resolve()
    except OSError:  # pragma: no cover
        return False
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return True
    return False


def _inside(child: str, parent: str) -> bool:
    """`child` là thư mục con của `parent` (task cô lập của luồng D chạy ở thư mục con tương ứng trong worktree)."""
    try:
        c, p = os.path.normcase(os.path.realpath(child)), os.path.normcase(os.path.realpath(parent))
    except (OSError, ValueError):  # pragma: no cover
        return False
    return c.startswith(p.rstrip(os.sep) + os.sep)


def _same_path(a: str, b: str) -> bool:
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except (OSError, ValueError):  # pragma: no cover
        return False


def workspace_context(hub: "Hub", run: dict[str, Any], agent: dict[str, Any]) -> dict[str, Any] | None:
    """Ngữ cảnh workspace cho khối "Workspace rules" (docs/dev-notes/workspace-parallel.md §C). None = không chèn khối:
    `prompt.workspace_rules` tắt; run chỉ đọc (run_opts.read_only / agent chỉ đọc / review học); thư mục chung Không gian số;
    scratch thuần (không `extra_write_roots`); cwd không phải repo git.

    Worktree hub cấp: `tasks.workspace.worktree` (metadata luồng B: branch/base/repo/path/deps) khi cwd của run đúng là worktree đó;
    kind `worktree` cũ (`claude --worktree`) → worktree không metadata. Task cũ không có metadata → coi như checkout (an toàn)."""
    if not hub.config.get("prompt.workspace_rules"):
        return None
    from ..runs import _agent_read_only, _in_agent_workspaces

    opts = run.get("run_opts") or {}
    if opts.get("read_only") or opts.get("learning_review") or _agent_read_only(agent):
        return None
    if opts.get("workspace_kind") == "filehub" or opts.get("filehub_lane"):
        return None
    home = Path(agent["home_path"])
    cwd: Path | None = None
    if run.get("cwd"):
        cwd = Path(str(run["cwd"]))
        if _in_agent_workspaces(cwd, home):
            cwd = None  # scratch cố định của agent (M7)
    elif agent.get("workspace_default") and not str(agent["workspace_default"]).startswith("filehub:"):
        cwd = Path(str(agent["workspace_default"]))
    from ..guard.locks import repo_lock_mode

    mode = repo_lock_mode(hub.config)
    ctx: dict[str, Any] = {"locked": mode == "repo"}
    if mode == "files":
        ctx["file_leases"] = True
    if cwd is not None:
        ws: Any = None
        if run.get("task_id"):
            try:
                r = hub.store.conn.execute("SELECT workspace FROM tasks WHERE id=?", (run["task_id"],)).fetchone()
                ws = json.loads(r[0]) if r and r[0] else None
            except Exception:  # pragma: no cover - task lạ/JSON hỏng → coi như không có metadata
                ws = None
        meta = ws.get("worktree") if isinstance(ws, dict) else None
        if isinstance(meta, dict) and (not meta.get("path") or _same_path(str(meta["path"]), str(cwd)) or _inside(str(cwd), str(meta["path"]))):
            ctx["worktree"] = meta
        elif opts.get("workspace_kind") == "worktree":
            ctx["worktree"] = {}
        elif _in_git(cwd):
            ctx["checkout"] = "cwd"
        else:
            try:  # B1 2026-12: thư mục cha chứa nhiều repo → khoá lười theo repo lúc ghi (chỉ khi có hook guard)
                runs = getattr(hub, "runs", None)
                if runs is not None and str(cwd) in [str(Path(r)) for r in runs.lazy_roots(run, agent)]:
                    ctx["multi_repo"] = True
            except Exception:  # best-effort: thiếu dòng hướng dẫn không chặn run
                log.debug("không xác định được workspace đa repo của run %s", run.get("id"), exc_info=True)
    if opts.get("extra_write_roots") and "checkout" not in ctx:
        ctx["checkout"] = "extra"
    return ctx if ("worktree" in ctx or "checkout" in ctx or "multi_repo" in ctx) else None


def _pdf_note(hub: "Hub") -> str | None:
    """Máy hub không có pdftoppm → nhắc mọi run đọc PDF chỉ với `file_path` (pdf_support.py; dò có cache)."""
    try:
        from ..pdf_support import tools_note

        return tools_note(hub.config)
    except Exception:  # pragma: no cover - khối phụ hỏng không chặn run
        return None


def _shared_folders(hub: "Hub") -> list[dict[str, str]]:
    """Thư mục chung Không gian số đã bật (filehub/) — mọi run được đọc (plan-cloud-files §7.4); kind + tên sống trên web."""
    try:
        from ..filehub.service import shared_folders

        return shared_folders(hub)
    except Exception:  # pragma: no cover - khối phụ hỏng không chặn run
        return []


def _manager_cli_ref(hub: "Hub", agent_id: str) -> str | None:
    """Điều phối viên nhận khối danh sách lệnh CLI thật (không bịa lệnh khi đưa lệnh cho người). Agent khác: không."""
    mgr = getattr(hub, "manager", None)
    try:
        if mgr is None or not mgr.is_manager(agent_id):
            return None
        from ..manager.cli_ref import cli_reference

        return cli_reference()
    except Exception:  # pragma: no cover - khối phụ hỏng không chặn run
        import logging

        logging.getLogger("cfharness.learning").exception("không dựng được khối CLI cho điều phối viên")
        return None


def team_charter(hub: "Hub", team_id: str | None) -> str:
    """Khối charter (3) của team mà run thuộc về (FR-RT-10). Run không có team → rỗng."""
    if not team_id:
        return ""
    from ..prompt import charter_block

    teams = getattr(hub, "teams", None)
    team = teams.find(team_id) if teams is not None else None
    if not team:
        return ""
    return charter_block(team["id"], team.get("name") or team["id"], team.get("charter") or "")


def memory_scopes(hub: "Hub", agent: dict[str, Any]) -> list[str] | None:
    """Tầng tool `memory` được ghi (schema hub-self hiện `scope` khi có tầng chung) — None khi không có vòng học."""
    lr = getattr(hub, "learning", None)
    return lr.memory_scopes(agent["id"]) if lr is not None else None


def apply_mcp(hub: "Hub", run: dict[str, Any], agent: dict[str, Any], *, servers: dict[str, Any], tp: dict[str, Any], allowed_mcp: list[str],
              env_extra: dict[str, str], perm_tool: str | None, guard_cfg: dict[str, Any], info: dict[str, Any]) -> tuple[str | None, dict[str, str]]:
    from ..mcp_server.hub_self import SERVER_NAME, server_entry

    opts = run.get("run_opts") or {}
    run_id = run["id"]
    if opts.get("learning_review"):
        servers.clear()
        servers[SERVER_NAME] = server_entry(run_id, hub.paths.socket, hub.paths.home, "learning", guard_cfg)
        allowed_mcp[:] = [SERVER_NAME]
        tp["tools"] = list(REVIEW_TOOLS)
        tp["allowed_tools"] = list(REVIEW_TOOLS) + [f"mcp__{SERVER_NAME}"]
        tp["permission_prompts"] = "none"
        # review chỉ Read/Grep/Glob + hub-self: KHÔNG trình duyệt. RunManager đã thêm `--chrome` theo agent; bỏ ở đây, nếu
        # không CLI vẫn nạp server claude-in-chrome (ngoài allowed_mcp vừa đặt lại) → isolation.violation giả
        tp["browser"] = "none"
        if tp.get("permission_mode") in ("bypassPermissions", "acceptEdits", "auto", "dontAsk"):
            tp["permission_mode"] = None
        return None, {**env_extra, "CFHARNESS_RUN_ID": run_id}
    if SERVER_NAME in servers or not hub.config.get("learning.knowledge_tools"):
        return perm_tool, env_extra
    has_skills = info.get("skills")
    if has_skills is None:  # prompt dùng lại của session: có hub-self nếu session gốc có skill
        has_skills = bool(hub.knowledge.effective_skills(agent["id"], home=Path(agent["home_path"]))) if getattr(hub, "knowledge", None) else False
    if has_skills or (hub.config.get("learning.agent_memory_tool") and run.get("kind") not in ("eval", "eval_judge", "curator") and not opts.get("eval_overlay")):
        servers[SERVER_NAME] = server_entry(run_id, hub.paths.socket, hub.paths.home, "knowledge", guard_cfg, memory_scopes=memory_scopes(hub, agent))
        allowed_mcp.append(SERVER_NAME)
        tp["allowed_tools"] = list(dict.fromkeys(list(tp.get("allowed_tools") or []) + [f"mcp__{SERVER_NAME}"]))
        env_extra = {**env_extra, "CFHARNESS_RUN_ID": run_id}
    return perm_tool, env_extra
