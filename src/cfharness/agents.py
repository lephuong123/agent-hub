"""Quản lý agent (FR-AG-01..05): tạo, liệt kê, xem, sửa (có revision), xoá mềm, khôi phục, pause.

Thư mục home: `HUB_HOME/agents/<id>/` gồm `config.yaml`, `SOUL.md` (tiếng Anh), `MEMORY.md`,
`USER.md`, `skills/`, `.archive/`, `runtime/`, `workspaces/`.
Xoá = xoá mềm (FR-SG-06): chuyển home vào `HUB_HOME/trash/agents/`, giữ `retention.soft_delete_days`.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, ValidationInfo, field_validator, model_validator

from . import names as _names
from .config import VALID_PERMISSION_MODES, HubConfig
from .errors import Blocked, Conflict, HubError, NotFound
from .events import HubEvent, make_event
from .paths import HubPaths
from .store import Store, now_iso, purge_after

log = logging.getLogger(__name__)

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
MODEL_ALIASES = ("opus", "sonnet", "haiku", "fable")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
STATUSES = ("idle", "working", "waiting", "paused", "error", "disabled")
# H-08: id agent KHÔNG được trùng từ khoá con của `cfharness run …`/`stop`/`steer` — nếu không, `run logs <x>` có thể
# bị hiểu thành "chạy agent `logs` với prompt <x>". Chỉ kiểm khi TẠO (agent cũ trùng tên vẫn đọc/sửa được).
RESERVED_IDS = frozenset({
    "list", "show", "logs", "stop", "follow", "continue", "resume", "revert", "diff", "steer", "status", "all",
    "help", "detach", "wait", "takeover", "attach",
    "multi",  # `cfharness doctor multi`
})
EDITABLE = (
    "name",
    "role",
    "description",
    "model",
    "effort",
    "fallback_model",
    "tool_policy",
    "limits",
    "workspace_default",
    # M3: subagent của Claude Code → `--agents` (FR-RT-13); schema output → `--json-schema` (FR-RT-14)
    "subagents",
    "result_schema",
    # plugin Claude Code nạp cho run qua `--plugin-dir` (plugins.py) — chỉ người đặt (không có trong manager AGENT_FIELDS)
    "plugins",
    # runtime chạy agent: claude (mặc định) | codex (gói ChatGPT) | grok (Grok Build) — plan-codex-grok-runtime; chỉ người đặt
    "runtime",
    # provider model của runtime claude (plan-local-models PR1, providers.py): null = runtime.default_provider | cloud | ollama — chỉ người
    "provider",
    # chính sách dữ liệu: null | local_only (không bao giờ chạy trên provider cloud; PR5 làm nhãn dính đầy đủ) — chỉ người
    "data_policy",
)
RUNTIMES = ("claude", "codex", "grok", "gemini")
NATIVE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")
# trường cũ được NHẬN rồi BỎ QUA (YAML agent / gói chuyển hub / client cũ): `mcp_servers` — MCP gán theo agent, bỏ từ
# plan-mcp-claude-native PR7 (mọi agent dùng chung MCP của tài khoản Claude; migration v35 làm rỗng cột)
IGNORED_FIELDS = ("mcp_servers",)

DEFAULT_SOUL = """# {name}

You are **{name}**, an agent managed by cfharness.
Role: {role}

## How you work
- Be concise and concrete. Prefer doing the task over describing it.
- Stay within the working directory you were given unless told otherwise.
- When you finish, end with a short summary of what you did and anything left open.
"""


def _valid_model(m: str, provider: str | None = None) -> bool:
    """Model hợp lệ theo provider: cloud (mặc định) = alias Claude hoặc `claude-…`; ollama = tag Ollama an toàn (providers.OLLAMA_TAG_RE)
    hoặc 'default' (= runtime.ollama.model)."""
    if provider == "ollama":
        from .providers import OLLAMA_TAG_RE

        return m == "default" or bool(OLLAMA_TAG_RE.match(m))
    return m in MODEL_ALIASES or m.startswith("claude-")


def is_claude_model(m: str | None) -> bool:
    return bool(m) and _valid_model(str(m))


class ToolPolicy(BaseModel):
    permission_mode: str | None = None
    allowed_tools: list[str] = Field(default_factory=list)
    disallowed_tools: list[str] = Field(default_factory=list)
    tools: list[str] | None = None
    # NFR-15: chỉ khi người khai báo rõ VÀ workspace là scratch/worktree
    allow_bypass: bool = False
    permission_prompts: str | None = None
    # Claude in Chrome (browser.py): None = theo runtime.claude.chrome.default_mode của hub (mặc định auto) | none | playwright |
    # chrome (bỏ Playwright khỏi run) | auto (Chrome trước)
    browser: Literal["none", "playwright", "chrome", "auto"] | None = None
    # allowlist domain WebFetch/Chrome theo agent (guard/service.agent_web_check): None = không giới hạn (hành vi cũ) | [] = chặn mọi WebFetch
    web_allow_domains: list[str] | None = None
    # connector claude.ai cho run của agent này (docs/dev-notes/manager-connectors.md): None = theo `connectors.auto` của hub, [] = tắt
    # hẳn (run đặt ENABLE_CLAUDEAI_MCP_SERVERS=false). Danh sách = run dùng phiên claude.ai
    # (/login) để connector được nạp + `--setting-sources user`. Cần guard bật. (MCP/connector KHÔNG bị lọc theo agent — mọi run làm
    # việc nạp mọi MCP của tài khoản, plan-mcp-claude-native PR7.)
    connectors: list[str] | None = None

    @field_validator("permission_mode")
    @classmethod
    def _pm(cls, v: str | None) -> str | None:
        if v is not None and v not in VALID_PERMISSION_MODES:
            raise ValueError(f"permission_mode phải là một trong {VALID_PERMISSION_MODES}")
        return v

    @field_validator("web_allow_domains", mode="before")
    @classmethod
    def _web_domains(cls, v: Any) -> list[str] | None:
        from .guard.url_safety import normalize_agent_domains

        return normalize_agent_domains(v)

    @field_validator("connectors", mode="before")
    @classmethod
    def _connectors(cls, v: Any) -> list[str] | None:
        from .manager.permissions import connector_slug, valid_connector

        if v is None:
            return None
        if isinstance(v, str):
            v = [x for x in v.split(",") if x.strip()]
        if not isinstance(v, list):
            raise ValueError("connectors phải là danh sách tên connector claude.ai (vd ['Atlassian', 'Slack']) hoặc null")
        bad = [x for x in v if not valid_connector(x)]
        if bad:
            raise ValueError(f"tên connector không hợp lệ: {bad}")
        return list(dict.fromkeys(connector_slug(x) for x in v))  # [] = tắt hẳn (khác None = theo connectors.auto)


class Limits(BaseModel):
    # null = không giới hạn (mặc định). Người muốn hãm thì đặt trong cấu hình agent
    max_concurrent_runs: int | None = Field(default=None, ge=1)
    max_budget_usd_per_run: float | None = Field(default=None, gt=0)
    budget_usd_per_day: float | None = Field(default=None, gt=0)
    max_runtime_s: int | None = Field(default=None, gt=0)


class AgentConfig(BaseModel):
    id: str
    name: str
    role: str = ""
    description: str = ""
    # khai báo TRƯỚC `model`: kiểm model theo runtime (Claude: alias/claude-…; codex/grok: id model của nhà cung cấp hoặc "default")
    runtime: Literal["claude", "codex", "grok", "gemini"] = "claude"
    # khai báo TRƯỚC `model`: model hiểu trong provider (ollama: tag Ollama; 'default' = runtime.ollama.model)
    provider: Literal["cloud", "ollama"] | None = None
    data_policy: Literal["local_only"] | None = None
    model: str = "sonnet"
    effort: str | None = None
    fallback_model: str | None = None
    tool_policy: ToolPolicy = Field(default_factory=ToolPolicy)
    limits: Limits = Field(default_factory=Limits)
    workspace_default: str | None = None
    subagents: dict[str, dict[str, Any]] | None = None
    result_schema: dict[str, Any] | None = None
    plugins: list[str] = Field(default_factory=list)

    @field_validator("plugins", mode="before")
    @classmethod
    def _plugins(cls, v: Any) -> list[str]:
        from .plugins import valid_spec

        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        out = list(dict.fromkeys(str(x).strip() for x in v if str(x).strip()))
        bad = [x for x in out if not valid_spec(x)]
        if bad:
            raise ValueError(f"plugin không hợp lệ: {', '.join(bad)} (dùng tên@marketplace, tên, hoặc đường dẫn tuyệt đối)")
        return out

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError("id phải là slug: chữ thường, số, '-' hoặc '_', bắt đầu bằng chữ/số, ≤ 63 ký tự")
        return v

    @model_validator(mode="before")
    @classmethod
    def _ollama_shorthand(cls, data: Any) -> Any:
        """Cú pháp tắt `model: ollama/<tag>` → provider=ollama + model=<tag> (chuẩn hoá khi lưu)."""
        if isinstance(data, dict) and isinstance(data.get("model"), str) and data["model"].startswith("ollama/"):
            if data.get("provider") not in (None, "", "ollama"):
                raise ValueError(f"model '{data['model']}' mâu thuẫn với provider '{data.get('provider')}'")
            data = {**data, "provider": "ollama", "model": data["model"][len("ollama/"):] or "default"}
        return data

    @field_validator("runtime", mode="before")
    @classmethod
    def _runtime(cls, v: Any) -> str:
        return "claude" if v in (None, "") else v

    @field_validator("provider", "data_policy", mode="before")
    @classmethod
    def _empty_none(cls, v: Any) -> Any:
        return None if v in ("", "none", "null") else v

    @field_validator("model")
    @classmethod
    def _model(cls, v: str, info: ValidationInfo) -> str:
        rt = info.data.get("runtime") or "claude"
        if rt != "claude":
            if _valid_model(v):  # model Claude (mặc định "sonnet") trên runtime khác = model mặc định của tài khoản
                return "default"
            if not NATIVE_MODEL_RE.match(v):
                raise ValueError(f"model không hợp lệ cho runtime {rt}: id model của nhà cung cấp (vd gpt-5.6-luna, grok-4.7) hoặc 'default'")
            return v
        if info.data.get("provider") == "ollama":
            if v in MODEL_ALIASES or v.startswith("claude-"):  # model Claude (mặc định "sonnet") = runtime.ollama.model
                return "default"
            if not _valid_model(v, "ollama"):
                raise ValueError("model không hợp lệ cho provider ollama: tag Ollama (chữ, số, . _ : / -, ≤ 128 ký tự) hoặc 'default'")
            return v
        if v == "default":  # đổi runtime codex/grok → claude: model mặc định của runtime cũ = sonnet
            return "sonnet"
        if not _valid_model(v):
            raise ValueError(f"model không hợp lệ: dùng {'/'.join(MODEL_ALIASES)} hoặc id đầy đủ 'claude-…'")
        return v

    @model_validator(mode="after")
    def _runtime_features(self) -> "AgentConfig":
        """Tính năng chỉ Claude Code có — từ chối rõ ràng thay vì lặng lẽ bỏ qua khi agent chạy trên runtime khác."""
        if self.runtime == "claude":
            if self.provider == "ollama" and _valid_model(self.model) and self.model != "default":
                self.model = "default"  # giá trị mặc định "sonnet" không đi qua field validator
            return self
        if self.provider == "ollama":
            raise ValueError(f"provider ollama chỉ dùng với runtime claude (agent đang runtime {self.runtime})")
        if _valid_model(self.model):  # giá trị mặc định "sonnet" không đi qua field validator
            self.model = "default"
        bad =[n for n, on in (("subagents", bool(self.subagents)), ("result_schema", bool(self.result_schema)),
                               ("plugins", bool(self.plugins)), ("fallback_model", bool(self.fallback_model)),
                               ("tool_policy.connectors", bool(self.tool_policy.connectors))) if on]
        if bad:
            raise ValueError(f"runtime {self.runtime} không hỗ trợ: {', '.join(bad)} (chỉ có ở runtime claude)")
        return self

    @field_validator("fallback_model")
    @classmethod
    def _fb(cls, v: str | None) -> str | None:
        if v is not None and not _valid_model(v):
            raise ValueError("fallback_model không hợp lệ")
        return v

    @field_validator("effort")
    @classmethod
    def _effort(cls, v: str | None) -> str | None:
        if v is not None and v not in EFFORTS:
            raise ValueError(f"effort phải là một trong {EFFORTS}")
        return v


def _validation_message(e: ValidationError) -> tuple[str, list[dict[str, str]]]:
    fields = [{"field": ".".join(str(x) for x in err["loc"]), "error": err["msg"]} for err in e.errors()]
    return "cấu hình agent không hợp lệ: " + "; ".join(f"{f['field']}: {f['error']}" for f in fields), fields


class AgentService:
    def __init__(
        self,
        store: Store,
        paths: HubPaths,
        config: HubConfig,
        publish: Callable[[HubEvent], Any],
        *,
        active_runs: Callable[[str], int] = lambda _a: 0,
    ) -> None:
        self.store = store
        self.paths = paths
        self.config = config
        self.publish = publish
        self.active_runs = active_runs
        self.hub: Any = None  # gắn sau trong Hub.__init__ (validate_workspace cần config/guard)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _to_row_fields(cfg: AgentConfig) -> dict[str, Any]:
        d = cfg.model_dump()
        return {k: d[k] for k in EDITABLE}

    def _write_config_file(self, home: Path, cfg: AgentConfig) -> None:
        (home / "config.yaml").write_text(
            yaml.safe_dump(cfg.model_dump(), allow_unicode=True, sort_keys=False), encoding="utf-8"
        )

    def _check_runtime_enabled(self, runtime: str) -> None:
        """Runtime gemini TẮT mặc định (`runtime.gemini.enabled`, chỉ người bật) — từ chối rõ ngay khi tạo/đổi agent."""
        if runtime == "gemini" and self.hub is not None and not self.hub.config.get("runtime.gemini.enabled"):
            raise HubError("runtime gemini chưa bật — người bật bằng `cfharness config set runtime.gemini.enabled true` "
                           "(Gemini CLI, tài khoản Google Business) rồi đăng nhập ở Cài đặt › Tài khoản AI",
                           data={"fields": [{"field": "runtime", "error": "gemini chưa bật"}]})

    def config_of(self, row: dict[str, Any]) -> AgentConfig:
        return AgentConfig(id=row["id"], **{k: row[k] for k in EDITABLE if row.get(k) is not None})

    def get_row(self, agent_id: str, *, allow_archived: bool = False) -> dict[str, Any]:
        row = self.store.get_agent(agent_id)
        if row is None or (row.get("archived_at") and not allow_archived):
            raise NotFound(f"không tìm thấy agent '{agent_id}'")
        return row

    # ------------------------------------------------------------------ CRUD
    def create(self, data: dict[str, Any], soul: str | None = None) -> dict[str, Any]:
        try:
            cfg = AgentConfig(**{k: v for k, v in data.items() if v is not None and k not in IGNORED_FIELDS})
        except ValidationError as e:
            msg, fields = _validation_message(e)
            raise HubError(msg, data={"fields": fields}) from None
        if cfg.id in RESERVED_IDS:
            raise HubError(
                f"id agent '{cfg.id}' trùng từ khoá lệnh CLI ({', '.join(sorted(RESERVED_IDS))}) — chọn tên khác",
                data={"fields": [{"field": "id", "error": "trùng từ khoá CLI"}]},
            )
        self._check_runtime_enabled(cfg.runtime)
        existing = self.store.get_agent(cfg.id)
        if existing is not None:
            extra = " (đang trong thùng rác — dùng `agent restore`)" if existing.get("deleted_at") else ""
            raise Conflict(f"agent đã tồn tại: {cfg.id}{extra}")
        if cfg.workspace_default:
            from .workspace import validate_workspace
            validate_workspace(self.hub, cfg.workspace_default, "workspace_default")
        home = self.paths.agent_home(cfg.id)
        if home.exists():
            raise Conflict(f"agent đã tồn tại: thư mục {home} đã có")
        for sub in ("skills", ".archive", "runtime", "workspaces"):
            (home / sub).mkdir(parents=True, exist_ok=True)
        self._write_config_file(home, cfg)
        soul_text = soul or DEFAULT_SOUL.format(name=cfg.name, role=cfg.role or "general assistant")
        (home / "SOUL.md").write_text(soul_text, encoding="utf-8")
        (home / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
        (home / "USER.md").write_text("# User profile\n", encoding="utf-8")
        now = now_iso()
        with self.store.tx():
            self.store.insert_agent(
                {
                    "id": cfg.id,
                    "home_path": str(home),
                    "status": "idle",
                    "config_revision": 1,
                    "created_at": now,
                    "updated_at": now,
                    **self._to_row_fields(cfg),
                }
            )
            self.store.add_revision(cfg.id, 1, {**cfg.model_dump(), "soul": soul_text}, "user")
        self.publish(make_event("agent.created", cfg.id, {"agent_id": cfg.id, "revision": 1, "model": cfg.model}))
        return self.show(cfg.id)

    def list(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        return self.store.list_agents(include_archived=include_archived)

    def show(self, agent_id: str, *, allow_archived: bool = True) -> dict[str, Any]:
        row = self.get_row(agent_id, allow_archived=allow_archived)
        home = Path(row["trash_path"] or row["home_path"]) if row.get("deleted_at") else Path(row["home_path"])
        soul_path = home / "SOUL.md"
        row["soul"] = soul_path.read_text(encoding="utf-8") if soul_path.exists() else None
        skills_dir = home / "skills"
        row["skills"] = sorted(p.name for p in skills_dir.iterdir() if p.is_dir()) if skills_dir.exists() else []
        mem = home / "MEMORY.md"
        row["memory_chars"] = len(mem.read_text(encoding="utf-8")) if mem.exists() else 0
        row["cost_today_usd"] = round(self.store.cost_today(agent_id), 8)
        try:
            from .workspace import workspace_default_warning

            warn = workspace_default_warning(self.store, row)
        except Exception:  # best-effort: cảnh báo hiển thị không được làm hỏng agent.get
            log.debug("tính cảnh báo workspace_default của %s lỗi", agent_id, exc_info=True)
            warn = None
        if warn:
            row["workspace_warning"] = warn
        row["recent_runs"] = [
            {k: r[k] for k in ("id", "status", "outcome", "cost_usd", "queued_at", "agent_config_revision")}
            for r in self.store.list_runs(agent_id=agent_id, limit=5)
        ]
        return row

    def soul(self, agent_id: str) -> str:
        row = self.get_row(agent_id)
        p = Path(row["home_path"]) / "SOUL.md"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def update(self, agent_id: str, changes: dict[str, Any], *, soul: str | None = None, actor: str = "user",
               allow_lower: bool = False) -> dict[str, Any]:
        """`allow_lower` (plan-local-models PR5): CHỈ `PrivacyService.lower` (RPC `privacy.lower`, người, audit) được gỡ `data_policy`
        local_only — mọi đường khác (agent.update, ledger, import, revert…) bị từ chối, nhãn không mất "tiện tay"."""
        row = self.get_row(agent_id)
        changes = {k: v for k, v in changes.items() if k not in IGNORED_FIELDS}
        if "id" in changes and changes["id"] != agent_id:
            raise HubError("không được đổi id của agent")
        unknown = [k for k in changes if k not in EDITABLE and k != "id"]
        if unknown:
            raise HubError(f"trường không sửa được/không tồn tại: {', '.join(unknown)}")
        current = self.config_of(row).model_dump()
        merged = dict(current)
        for k, v in changes.items():
            if k == "id":
                continue
            if isinstance(v, dict) and isinstance(current.get(k), dict):
                merged[k] = {**current[k], **v}
            else:
                merged[k] = v
        try:
            cfg = AgentConfig(**merged)
        except ValidationError as e:
            msg, fields = _validation_message(e)
            raise HubError(msg, data={"fields": fields}) from None
        if cfg.runtime != current.get("runtime"):
            self._check_runtime_enabled(cfg.runtime)
        if current.get("data_policy") and not cfg.data_policy and not allow_lower:
            raise HubError(f"gỡ chính sách dữ liệu local_only của '{agent_id}' chỉ qua `privacy.lower` (người, bước 2 — nhãn cũ giữ nguyên): "
                           f"`cfharness agent edit {agent_id} --data-policy none` hoặc web (sửa agent)", data={"field": "data_policy"})
        if cfg.workspace_default and cfg.workspace_default != current.get("workspace_default"):
            from .workspace import validate_workspace
            validate_workspace(self.hub, cfg.workspace_default, "workspace_default")
        home = Path(row["home_path"])
        changed = {k: v for k, v in cfg.model_dump().items() if current.get(k) != v}
        if not changed and soul is None:
            return self.show(agent_id)
        rev = int(row["config_revision"]) + 1
        if soul is not None:
            (home / "SOUL.md").write_text(soul, encoding="utf-8")
            changed["soul"] = "(updated)"
        self._write_config_file(home, cfg)
        with self.store.tx():
            self.store.update_agent(agent_id, {**self._to_row_fields(cfg), "config_revision": rev, "updated_at": now_iso()})
            cur_soul = (home / "SOUL.md").read_text(encoding="utf-8") if (home / "SOUL.md").exists() else None
            # H-07: snapshot giữ cả SOUL để `agent revert --to N` khôi phục đúng (revision cũ trước bản này không có khoá `soul`)
            self.store.add_revision(agent_id, rev, {**cfg.model_dump(), "soul_changed": soul is not None, "soul": cur_soul}, actor)
        self.publish(make_event("agent.updated", agent_id, {"agent_id": agent_id, "revision": rev, "changed": sorted(changed)}))
        return self.show(agent_id)

    def team_memberships(self, agent_id: str) -> list[dict[str, Any]]:
        """Team (chưa archive) mà agent là thành viên — FR-AG-04."""
        try:
            rows = self.store.conn.execute(
                "SELECT m.team_id, m.role FROM team_members m JOIN teams t ON t.id = m.team_id "
                "WHERE m.agent_id=? AND t.archived_at IS NULL ORDER BY m.team_id",
                (agent_id,),
            ).fetchall()
        except Exception:  # best-effort: bảng team chưa có (DB rất cũ) → không có thành viên
            return []
        return [{"team_id": r[0], "role": r[1]} for r in rows]

    def remove(self, agent_id: str, *, detach_teams: bool = False) -> dict[str, Any]:
        """Xoá mềm: archive + chuyển home vào trash (FR-AG-04, FR-SG-06).

        H-06: agent còn là thành viên team → `Blocked` kèm danh sách team (tránh team mồ côi lead/worker), trừ khi
        `detach_teams=True` thì gỡ khỏi mọi team trước (event `team.member{op=remove, reason=agent_removed}`)."""
        row = self.get_row(agent_id)
        n = self.active_runs(agent_id)
        if n:
            raise Blocked(f"agent '{agent_id}' đang có {n} run chạy/chờ — dừng trước (`cfharness stop {agent_id}` hoặc `cfharness run stop <run>`)")
        teams = self.team_memberships(agent_id)
        if teams and not detach_teams:
            desc = ", ".join(f"{t['team_id']} ({t['role']})" for t in teams)
            raise Blocked(
                f"agent '{agent_id}' đang là thành viên team: {desc} — gỡ khỏi team trước "
                f"(`cfharness team member rm <team> {agent_id}`) hoặc dùng `agent rm {agent_id} --detach-teams`",
                data={"teams": teams},
            )
        for t in teams:
            self.store.conn.execute("DELETE FROM team_members WHERE team_id=? AND agent_id=?", (t["team_id"], agent_id))
            ev = make_event("team.member", None, {"team_id": t["team_id"], "agent_id": agent_id, "op": "remove", "role": t["role"], "reason": "agent_removed"})
            ev.team_id = t["team_id"]
            self.publish(ev)
        home = Path(row["home_path"])
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = self.paths.trash_dir / "agents" / f"{agent_id}__{ts}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if home.exists():
            shutil.move(str(home), str(dest))
        days = int(self.config.get("retention.soft_delete_days"))
        now = now_iso()
        self.store.update_agent(
            agent_id,
            {"archived_at": now, "deleted_at": now, "purge_after": purge_after(days), "trash_path": str(dest), "updated_at": now},
        )
        self.publish(make_event("agent.archived", agent_id, {"agent_id": agent_id, "detached_teams": [t["team_id"] for t in teams]}))
        self.publish(make_event("agent.deleted", agent_id, {"agent_id": agent_id, "soft": True, "trash_path": str(dest), "purge_after_days": days}))
        out = self.show(agent_id)
        out["detached_teams"] = teams
        return out

    def revert(self, agent_id: str, to_revision: int, *, actor: str = "user") -> dict[str, Any]:
        """H-07 (FR-AG-03): tạo revision MỚI có nội dung bằng revision `to_revision` (không xoá lịch sử).

        Run đang chạy giữ `agent_config_revision` cũ (spec đã dựng lúc spawn); run kế tiếp dùng revision mới.
        SOUL được khôi phục nếu snapshot đích có lưu SOUL (revision tạo từ bản hardening trở đi)."""
        row = self.get_row(agent_id)
        revs = {int(r["revision"]): r for r in self.store.list_revisions(agent_id)}
        target = revs.get(int(to_revision))
        if target is None:
            raise NotFound(f"agent '{agent_id}' không có revision {to_revision} (có: {', '.join(str(k) for k in sorted(revs)) or '-'})")
        snap = dict(target["config_snapshot"] or {})
        changes = {k: snap.get(k) for k in EDITABLE if k in snap}
        soul = snap.get("soul") if isinstance(snap.get("soul"), str) else None
        if soul is not None and soul == self.soul(agent_id):
            soul = None
        if row.get("data_policy") and not changes.get("data_policy"):
            changes["data_policy"] = row["data_policy"]  # PR5: revert không bao giờ gỡ local_only (hạ mức chỉ qua privacy.lower)
        before = int(row["config_revision"])
        # nội dung đã bằng revision đích vẫn ghi revision mới — lịch sử thể hiện thao tác revert
        res = self._apply_revert(agent_id, changes, soul, actor=actor, to_revision=int(to_revision))
        res["reverted_from_revision"] = before
        res["reverted_to_revision"] = int(to_revision)
        res["soul_restored"] = soul is not None
        res["soul_in_snapshot"] = "soul" in snap
        return res

    def _apply_revert(self, agent_id: str, changes: dict[str, Any], soul: str | None, *, actor: str, to_revision: int) -> dict[str, Any]:
        row = self.get_row(agent_id)
        try:
            cfg = AgentConfig(id=agent_id, **{k: v for k, v in changes.items() if v is not None})
        except ValidationError as e:
            msg, fields = _validation_message(e)
            raise HubError(msg, data={"fields": fields}) from None
        home = Path(row["home_path"])
        rev = int(row["config_revision"]) + 1
        if soul is not None:
            (home / "SOUL.md").write_text(soul, encoding="utf-8")
        self._write_config_file(home, cfg)
        cur_soul = (home / "SOUL.md").read_text(encoding="utf-8") if (home / "SOUL.md").exists() else None
        with self.store.tx():
            self.store.update_agent(agent_id, {**self._to_row_fields(cfg), "config_revision": rev, "updated_at": now_iso()})
            self.store.add_revision(
                agent_id, rev, {**cfg.model_dump(), "soul_changed": soul is not None, "soul": cur_soul, "reverted_to": to_revision}, actor
            )
        self.publish(make_event("agent.updated", agent_id, {"agent_id": agent_id, "revision": rev, "reverted_to": to_revision, "changed": ["(revert)"]}))
        return self.show(agent_id)

    def restore(self, agent_id: str) -> dict[str, Any]:
        row = self.store.get_agent(agent_id)
        if row is None:
            raise NotFound(f"không tìm thấy agent '{agent_id}'")
        if not row.get("archived_at"):
            raise HubError(f"agent '{agent_id}' không ở trạng thái đã xoá/archive")
        home = Path(row["home_path"])
        trash = Path(row["trash_path"]) if row.get("trash_path") else None
        if trash is not None and trash.exists():
            if home.exists():
                raise Conflict(f"không khôi phục được: {home} đã tồn tại")
            home.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(trash), str(home))
        elif not home.exists():
            raise HubError(f"không tìm thấy dữ liệu agent trong thùng rác ({trash})")
        self.store.update_agent(
            agent_id,
            {"archived_at": None, "deleted_at": None, "purge_after": None, "trash_path": None, "status": "idle", "updated_at": now_iso()},
        )
        self.publish(make_event("agent.restored", agent_id, {"agent_id": agent_id}))
        return self.show(agent_id)

    def set_paused(self, agent_id: str, paused: bool) -> dict[str, Any]:
        row = self.get_row(agent_id)
        if paused:
            status = "paused"
        else:
            status = "working" if self.active_runs(agent_id) else "idle"
            self._clear_import_pause(agent_id)
            if row["status"] != "paused":
                return self.show(agent_id)
        self.set_status(agent_id, status, current_run_id=row.get("current_run_id"), force=True)
        return self.show(agent_id)

    def _clear_import_pause(self, agent_id: str) -> None:
        """Người `agent resume` → bỏ lý do "[hub] workspace chưa có trên máy này" do `hub import` đặt (transfer_repos.PAUSED_KEY)."""
        from .transfer_repos import PAUSED_KEY

        cur = self.store.state_get(PAUSED_KEY)
        if isinstance(cur, dict) and agent_id in cur:
            cur.pop(agent_id)
            self.store.state_set(PAUSED_KEY, cur)

    def set_status(
        self, agent_id: str, status: str, *, current_run_id: str | None = None, reason: str | None = None, force: bool = False
    ) -> None:
        row = self.store.get_agent(agent_id)
        if row is None:
            return
        if not force and row["status"] == "paused" and status in ("idle", "working", "error"):
            # paused là trạng thái do người đặt; vẫn ghi run hiện tại
            self.store.update_agent(agent_id, {"current_run_id": current_run_id})
            return
        if row["status"] == status and row.get("current_run_id") == current_run_id:
            return
        self.store.update_agent(agent_id, {"status": status, "current_run_id": current_run_id, "updated_at": now_iso()})
        self.publish(make_event("agent.status", agent_id, {"status": status, "current_run_id": current_run_id, "reason": reason}))


# ============================================================================ M3: clone / export / import (FR-AG-06)
EXPORT_FORMAT = "cfharness-agent/1"
GRAPH_EXPORT = "graph.json"  # graph memory tầng agent trong gói export (with_memory) — bảng → danh sách hàng (GraphStore.export_owner)


def _copy_tree(src: Path, dst: Path) -> None:
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=False, ignore=shutil.ignore_patterns("__pycache__"))


def _knowledge_files(root: Path, *, with_memory: bool) -> list[tuple[str, str]]:
    """(tên tương đối, nội dung) của mọi file tri thức sẽ được chép: SOUL.md, MEMORY.md/USER.md (khi `with_memory`), mọi file
    trong skills/ (SKILL.md và file hỗ trợ). File nhị phân đọc với `errors="replace"` để vẫn quét được phần text."""
    out: list[tuple[str, str]] = []
    for n in ["SOUL.md"] + (["MEMORY.md", "USER.md"] if with_memory else []):
        if (root / n).is_file():
            out.append((n, (root / n).read_text(encoding="utf-8", errors="replace")))
    skills = root / "skills"
    if skills.is_dir():
        for p in sorted(skills.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                out.append(((Path("skills") / p.relative_to(skills)).as_posix(), p.read_text(encoding="utf-8", errors="replace")))
    return out


def _graph_texts(data: dict[str, Any]) -> list[str]:
    """Mọi chuỗi trong hàng graph (fact/text/name/summary/aliases…) để quét threat."""
    out: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)

    walk(data)
    return out


def _threat_scan_or_raise(svc: AgentService, items: list[tuple[str, str]], *, source: str, target_id: str,
                          origin: str, agent_id: str | None) -> None:
    """Quét TOÀN BỘ nội dung sắp đưa vào agent bằng đúng scanner của vòng học (`learning.threats.scan`: cửa sổ trượt,
    `_has_raw_secret`, Unicode ẩn, mẫu chạm chính sách). Trúng → phát `guard.blocked` và raise `HubError` nêu tên file + loại
    threat (KHÔNG kèm giá trị khớp — tránh lộ secret). Gọi TRƯỚC mọi thao tác ghi: không agent dở, không file, không row."""
    from .learning.threats import scan

    hits: list[tuple[str, list[str]]] = []
    for label, text in items:
        found = scan(text)
        if found:
            hits.append((label, found))
    if not hits:
        return
    detail = "; ".join(f"{label}: {', '.join(found[:5])}" for label, found in hits[:10])
    verb = "import" if source == "agent_import" else "clone"
    msg = f"từ chối {verb} agent '{target_id}' từ {origin}: nội dung chứa mẫu nguy hiểm — {detail}"
    svc.publish(make_event("guard.blocked", agent_id, {
        "source": source, "reason": "threat_scan", "rule": "threat_scan", "detail": msg[:500], "target_id": target_id,
        "origin": origin, "file": hits[0][0], "files": [h[0] for h in hits][:20], "flags": sorted({f for h in hits for f in h[1]})[:20]}))
    raise HubError(msg)


def clone_agent(svc: AgentService, src: str, dst: str, *, with_memory: bool = False, name: str | None = None) -> dict[str, Any]:
    """Sao chép cấu hình + SOUL + skill (giữ nguyên nội dung/`created_by` trong SKILL.md); memory chỉ khi `with_memory` — gồm cả graph
    memory tầng agent (hàng chép sang agent mới với id mới, không qua ledger như MEMORY.md).

    Threat scan (S8-A): clone từ agent LOCAL cũng quét toàn bộ nội dung sẽ chép (SOUL, skills/*, + MEMORY/USER/graph khi
    `with_memory`) bằng cùng scanner với import/vòng học, TRƯỚC khi tạo agent đích. Lý do: chi phí nhỏ, và file trong home agent
    có thể bị sửa ngoài ledger (tay người/tiến trình khác) — clone không được thành đường rửa nội dung độc sang agent mới."""
    row = svc.get_row(src)
    cfg = svc.config_of(row).model_dump()
    cfg["id"] = dst
    cfg["name"] = name or dst
    src_home = Path(row["home_path"])
    items = _knowledge_files(src_home, with_memory=with_memory)
    graph: dict[str, Any] | None = None
    if with_memory:
        from .knowledge.graph import GraphStore

        graph = GraphStore(svc.store.conn).export_owner("agent", src)
        items += [("graph (memory tầng agent)", t) for t in _graph_texts(graph)]
    _threat_scan_or_raise(svc, items, source="agent_clone", target_id=dst, origin=f"agent '{src}'", agent_id=src)
    soul = (src_home / "SOUL.md").read_text(encoding="utf-8") if (src_home / "SOUL.md").exists() else None
    svc.create(cfg, soul)
    home = svc.paths.agent_home(dst)
    _copy_tree(src_home / "skills", home / "skills")
    if with_memory:
        for f in ("MEMORY.md", "USER.md"):
            if (src_home / f).exists():
                shutil.copy2(src_home / f, home / f)
        from .knowledge.graph import GraphStore

        GraphStore(svc.store.conn).import_rows(graph or {}, "agent", dst, agent_id=dst)  # cột data_label chép theo (nhãn dính)
        # PR5: nhãn từng mục memory đi theo bản sao
        svc.store.conn.execute("INSERT OR IGNORE INTO knowledge_labels (scope, owner_id, kind, entry_sha, label, ledger_entry_id, created_at) "
                               "SELECT scope, ?, kind, entry_sha, label, NULL, created_at FROM knowledge_labels WHERE scope='agent' AND owner_id=?",
                               (dst, src))
    # PR5: bản sao giữ nhãn — skill mang nhãn local_only của nguồn mang nhãn ở đích
    labelled = [r[0] for r in svc.store.conn.execute("SELECT name FROM skills WHERE scope='agent' AND owner_id=? AND data_label IS NOT NULL", (src,))]
    if labelled:
        ks = getattr(svc.hub, "knowledge", None)
        if ks is not None:
            ks.sync_index("agent", dst)
        for n in labelled:
            svc.store.conn.execute("UPDATE skills SET data_label='local_only' WHERE scope='agent' AND owner_id=? AND name=?", (dst, n))
    svc.store.update_agent(dst, {"cloned_from": src})
    svc.publish(make_event("agent.cloned", dst, {"agent_id": dst, "cloned_from": src, "with_memory": with_memory}))
    return svc.show(dst)


def export_agent(svc: AgentService, agent_id: str, dest: str | Path, *, with_memory: bool = False, scrub: Callable[[str], str] | None = None) -> dict[str, Any]:
    """`.tar.gz` gồm manifest, config.yaml, SOUL.md, skills/ (+ MEMORY/USER nếu `with_memory`). KHÔNG chứa secret:
    cấu hình chỉ có tham chiếu `${NAME}`; mọi file text được lọc qua `scrub` (che giá trị secret đã biết)."""
    import io
    import tarfile

    row = svc.get_row(agent_id)
    home = Path(row["home_path"])
    dest = Path(dest).expanduser()
    if dest.is_dir():
        dest = dest / f"{agent_id}.agent.tar.gz"
    cfg = svc.config_of(row).model_dump()
    manifest = {"format": EXPORT_FORMAT, "agent_id": agent_id, "exported_at": now_iso(), "with_memory": with_memory,
                "config_revision": row["config_revision"], "cloned_from": row.get("cloned_from")}
    files: list[tuple[str, bytes]] = [
        ("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode()),
        ("config.yaml", yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False).encode()),
    ]
    from . import privacy as _privacy

    if (home / "SOUL.md").exists():
        files.append(("SOUL.md", (home / "SOUL.md").read_bytes()))
    excluded = {"memory_entries": 0, "skills": [], "graph_rows": 0}  # PR5: dữ liệu mang nhãn local_only không vào file xuất
    for n in (["MEMORY.md", "USER.md"] if with_memory else []):
        if (home / n).exists():
            from .knowledge.store import ENTRY_DELIMITER, parse_memory

            ents = parse_memory((home / n).read_text(encoding="utf-8"))
            keep = _privacy.filter_entries(svc.store.conn, "agent", agent_id, _privacy.memory_kind(n), ents)
            excluded["memory_entries"] += len(ents) - len(keep)
            files.append((n, ENTRY_DELIMITER.join(keep).encode("utf-8") if len(keep) != len(ents) else (home / n).read_bytes()))
    if with_memory:  # graph memory tầng agent (hàng chưa bị gỡ, kể cả fact đã đóng hiệu lực) — qua `scrub` như mọi file text
        from .knowledge.graph import GraphStore

        g = GraphStore(svc.store.conn).export_owner("agent", agent_id)
        for t in list(g):
            before = len(g[t])
            g[t] = [r for r in g[t] if not _privacy.label_of(r.get("data_label"))]
            excluded["graph_rows"] += before - len(g[t])
        if any(g.values()):
            files.append((GRAPH_EXPORT, json.dumps(g, ensure_ascii=False, indent=1, default=str).encode("utf-8")))
    skills = home / "skills"
    priv_skills = {r[0] for r in svc.store.conn.execute("SELECT name FROM skills WHERE scope='agent' AND owner_id=? AND data_label IS NOT NULL",
                                                        (agent_id,))}
    excluded["skills"] = sorted(priv_skills)
    if skills.is_dir():
        for p in sorted(skills.rglob("*")):
            if p.relative_to(skills).parts and p.relative_to(skills).parts[0] in priv_skills:
                continue
            if p.is_file() and not p.is_symlink() and "__pycache__" not in p.parts:
                files.append(((Path("skills") / p.relative_to(skills)).as_posix(), p.read_bytes()))  # tên trong tar luôn `/` (export mở được trên OS khác)
    dest.parent.mkdir(parents=True, exist_ok=True)
    scrubbed = 0
    with tarfile.open(dest, "w:gz") as tar:
        for arc, data in files:
            if scrub is not None:
                try:
                    txt = data.decode("utf-8")
                    new = scrub(txt)
                    if new != txt:
                        scrubbed += 1
                    data = new.encode("utf-8")
                except UnicodeDecodeError:
                    pass
            ti = tarfile.TarInfo(name=f"agent/{arc}")
            ti.size = len(data)
            ti.mode = 0o600
            ti.mtime = int(datetime.now(timezone.utc).timestamp())
            tar.addfile(ti, io.BytesIO(data))
    return {"agent_id": agent_id, "path": str(dest), "files": [a for a, _ in files], "with_memory": with_memory, "scrubbed_files": scrubbed,
            "excluded_local_only": excluded}


def import_agent(svc: AgentService, path: str | Path, *, new_id: str | None = None, name: str | None = None) -> dict[str, Any]:
    """Nhập agent từ file export. Mọi nội dung (SOUL, MEMORY/USER, skills/* gồm file hỗ trợ, graph.json) được quét threat
    bằng `learning.threats.scan` TRƯỚC khi ghi: trúng → `HubError` (nêu file + loại threat, không lộ giá trị), không để lại dấu vết."""
    import json
    import tarfile
    import tempfile

    path = Path(path).expanduser()
    if not path.is_file():
        raise NotFound(f"không có file export: {path}")
    with tarfile.open(path, "r:gz") as tar, tempfile.TemporaryDirectory() as tmp:
        for m in tar.getmembers():
            if not m.isfile() and not m.isdir():
                raise HubError(f"file export chứa mục không hợp lệ (symlink/thiết bị): {m.name}")
            if m.name.startswith("/") or ".." in Path(m.name).parts or not m.name.startswith("agent/"):
                raise HubError(f"file export chứa đường dẫn không an toàn: {m.name}")
        tar.extractall(tmp, filter="data")
        root = Path(tmp) / "agent"
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("format") != EXPORT_FORMAT and manifest.get("format") not in _names.LEGACY_EXPORT_FORMATS:  # gói xuất từ bản tên cũ
            raise HubError(f"định dạng export không hỗ trợ: {manifest.get('format')}")
        cfg = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8")) or {}
        cfg["id"] = new_id or manifest["agent_id"]
        if name:
            cfg["name"] = name
        # S8-A: đọc + quét TOÀN BỘ nội dung (SOUL, MEMORY/USER, skills/*, graph.json) TRƯỚC mọi thao tác ghi
        graph: dict[str, Any] | None = None
        if (root / GRAPH_EXPORT).exists():
            try:
                graph = json.loads((root / GRAPH_EXPORT).read_text(encoding="utf-8"))
            except ValueError:
                graph = None
            if not isinstance(graph, dict):
                raise HubError(f"{GRAPH_EXPORT} không hợp lệ")
        items = _knowledge_files(root, with_memory=True)
        items += [(GRAPH_EXPORT, t) for t in _graph_texts(graph or {})]
        _threat_scan_or_raise(svc, items, source="agent_import", target_id=str(cfg["id"]), origin=f"file {path.name}", agent_id=None)
        soul = (root / "SOUL.md").read_text(encoding="utf-8") if (root / "SOUL.md").exists() else None
        svc.create(cfg, soul)
        home = svc.paths.agent_home(cfg["id"])
        _copy_tree(root / "skills", home / "skills")
        for f in ("MEMORY.md", "USER.md"):
            if (root / f).exists():
                shutil.copy2(root / f, home / f)
        if graph is not None:
            from .knowledge.graph import GraphStore

            GraphStore(svc.store.conn).import_rows(graph, "agent", cfg["id"], agent_id=cfg["id"])
    svc.store.update_agent(cfg["id"], {"cloned_from": f"import:{manifest['agent_id']}"})
    svc.publish(make_event("agent.imported", cfg["id"], {"agent_id": cfg["id"], "from": manifest["agent_id"], "path": str(path)}))
    return svc.show(cfg["id"])
