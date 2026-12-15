"""`GeminiRuntime`: Gemini CLI (`gemini --acp`) — Agent Client Protocol qua stdio, như Grok (`AcpRuntime`).

Bằng chứng: đọc mã nguồn Gemini CLI v0.73.0 (docs/dev-notes/plan-gemini-runtime.md mục "Spike 2026-12-15") — CHƯA chạy với tài
khoản thật; danh sách việc chủ repo phải kiểm khi đăng nhập ở cùng mục đó.

Lớp chặn (fail-closed):
- `--admin-policy <toml>` (tầng 5, cao nhất) của hub: MỌI tool `ask_user` → ACP gửi `session/request_permission` → guard
  (`RpcRuntime.ask`). Hub chỉ trả `allow_once` (`proceed_once`) / `reject_once` (`cancel`) — không bao giờ `*_always`; không
  có câu trả lời = tool không chạy.
- KHÔNG dùng hook `BeforeTool` của Gemini làm guard: hết giờ / tiến trình hook bị giết / lỗi trong hook → Gemini CHO QUA (fail-open,
  `hookRunner.ts`). Hook tắt hẳn (`hooksConfig.enabled: false`) để hook của repo không chạy.
- Cài đặt hệ thống theo run (`GEMINI_CLI_SYSTEM_SETTINGS_PATH`, ưu tiên CAO NHẤT, ghi đè cài đặt user/workspace): tắt YOLO, tắt
  "luôn cho phép", tắt subagent, auto memory, skill, extension, telemetry, tự cập nhật; chọn kiểu đăng nhập.
- MCP: server của hub qua `session/new.mcpServers`; `--allowed-mcp-server-names` = đúng tên server của hub (MCP khai trong
  `.gemini/settings.json` của repo bị lọc bỏ). Không có server nào → tên giả `cfharness-none` (danh sách rỗng = cho mọi server).
Cô lập tài khoản: `GEMINI_CLI_HOME` = thư mục phiên của tài khoản Đang dùng (`runtime/accounts.py`); tài khoản `machine` = home riêng
của hub (`HUB_HOME/runtime-homes/gemini`) với `oauth_creds.json`/`google_accounts.json` trỏ symlink về `~/.gemini` (không nạp
settings/GEMINI.md/extension của người dùng). Tài khoản khoá API: secret `GEMINI_ACCT_<ID>` → `GEMINI_API_KEY` CHỈ trong env tiến
trình con (đã che theo giá trị ở mọi đầu ra — SecretStore đăng ký giá trị).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from .acp import AcpRuntime, _content_text, native_model
from .base import RunHandle, RunSpec, RuntimeError_
from .rpcbase import RpcError, StreamSynth, hub_mcp_servers, mcp_tool_name

log = logging.getLogger("cfharness.runtime.gemini")

NO_MCP_SENTINEL = "cfharness-none"
# biến môi trường chọn kiểu đăng nhập / nơi lưu phiên mà máy có thể đã đặt — không được lọt vào run (hub chọn thay)
STRIP_ENV = (
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_GCA", "GOOGLE_GEMINI_BASE_URL",
    "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_ACCESS_TOKEN", "CLOUD_SHELL", "GEMINI_CLI_USE_COMPUTE_ADC",
    "GEMINI_FORCE_ENCRYPTED_FILE_STORAGE",  # Keychain dùng CHUNG một khoá `main-account` cho mọi home → lẫn tài khoản
    "GEMINI_FORCE_FILE_STORAGE", "GEMINI_CLI_SYSTEM_SETTINGS_PATH", "GEMINI_CLI_SYSTEM_DEFAULTS_PATH",
    "GEMINI_SYSTEM_MD", "GEMINI_WRITE_SYSTEM_MD", "GEMINI_CLI_TRUST_WORKSPACE", "GEMINI_SANDBOX", "SEATBELT_PROFILE",
    "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_PROJECT_ID", "GOOGLE_CLOUD_LOCATION",
)
MACHINE_CRED_FILES = ("oauth_creds.json", "google_accounts.json")
RATE_LIMIT_CODES = (429, "429")
# cờ do hub đặt / nới quyền — `runtime.gemini.extra_args` không được ghi đè (kể cả người: dùng đúng khoá cấu hình thay vì cờ thô)
FORBIDDEN_EXTRA = ("--yolo", "-y", "--approval-mode", "--admin-policy", "--policy", "--allowed-tools", "--allowed-mcp-server-names",
                   "-e", "--extensions", "--acp", "--experimental-acp", "-p", "--prompt", "-i", "--prompt-interactive",
                   "--skip-trust", "--include-directories", "-r", "--resume", "--session-id")


def system_policies_dir() -> Path:
    """Thư mục chính sách HỆ THỐNG của Gemini CLI (`Storage.getSystemPoliciesDir`, cố định theo OS — env không đổi được)."""
    from ..oscompat import IS_WINDOWS

    if IS_WINDOWS:
        return Path("C:/ProgramData/gemini-cli/policies")
    import sys

    return Path("/Library/Application Support/GeminiCli/policies" if sys.platform == "darwin" else "/etc/gemini-cli/policies")


def system_policy_files() -> list[str]:
    """`.toml` trong thư mục chính sách hệ thống. Có file → Gemini BỎ QUA `--admin-policy` của hub (policy/config.ts: "Ignoring
    --admin-policy because system policies are already defined") → hub không còn bảo đảm mọi tool đi qua guard."""
    try:
        return sorted(str(p) for p in system_policies_dir().glob("*.toml"))
    except OSError:
        return []


def admin_policy_toml() -> str:
    """Chính sách tầng admin (cao nhất) của hub: MỌI tool hỏi → `session/request_permission` → guard."""
    return ("# do cfharness sinh cho mỗi run gemini — mọi tool hỏi hub (guard quyết). Không sửa file này.\n"
            "[[rule]]\ntoolName = \"*\"\ndecision = \"ask_user\"\npriority = 999\n")


def system_settings(*, auth_type: str, mcp_allowed: list[str]) -> dict[str, Any]:
    """Cài đặt hệ thống (ưu tiên cao nhất) của run gemini. Chỉ khoá đã kiểm có trong schema v0.73.0."""
    return {
        "security": {"auth": {"selectedType": auth_type}, "disableYoloMode": True, "disableAlwaysAllow": True,
                     "enablePermanentToolApproval": False, "folderTrust": {"enabled": False}},
        "hooksConfig": {"enabled": False},
        "experimental": {"enableAgents": False, "autoMemory": False},
        "skills": {"enabled": False},
        "mcp": {"allowed": mcp_allowed},
        "admin": {"extensions": {"enabled": False}},
        "general": {"enableAutoUpdate": False, "enableAutoUpdateNotification": False},
        "privacy": {"usageStatisticsEnabled": False},
        "telemetry": {"enabled": False},
    }


def prepare_machine_home(hub_home: Path | str, user_home: Path | None = None) -> Path:
    """Home riêng của hub cho tài khoản `machine`: `.gemini/` chỉ có symlink tới file đăng nhập của `~/.gemini` (không settings,
    GEMINI.md, extension, phiên của người dùng). Gemini ghi file phiên bằng rename nguyên tử → symlink có thể thành bản chép
    (vẫn trong vùng agent bị chặn đọc); bản ở `~/.gemini` mới hơn thì trỏ lại."""
    src = (user_home or Path.home()) / ".gemini"
    home = Path(hub_home) / "runtime-homes" / "gemini"
    cfg = home / ".gemini"
    cfg.mkdir(parents=True, exist_ok=True)
    for name in MACHINE_CRED_FILES:
        target, link = src / name, cfg / name
        try:
            if not target.exists():
                continue
            if link.is_symlink() and os.readlink(link) == str(target):
                continue
            if link.exists() and not link.is_symlink() and link.stat().st_mtime >= target.stat().st_mtime:
                continue  # bản Gemini vừa làm mới token (rename) — còn mới hơn bản của máy
            if link.exists() or link.is_symlink():
                link.unlink()
            link.symlink_to(target)
        except OSError as e:
            log.warning("không dựng được liên kết phiên gemini %s: %s", name, type(e).__name__)
    return home


def map_tool(tool_call: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """toolCall ACP của Gemini → (tên tool kiểu Claude, input) cho guard/classifier.

    Gemini KHÔNG gửi rawInput/tên tool (đọc mã `acpSession.ts`): chỉ `kind`, `title` (shell: đúng chuỗi lệnh — `getDisplayTitle`),
    `content` (sửa file: diff {path, oldText, newText}), `locations`, `_meta['gemini-cli'].mcp {server_name, tool_name}` cho MCP.
    Tool MCP không có input → guard thấy tên tool, không thấy tham số (rủi ro đã ghi ở plan)."""
    kind = str(tool_call.get("kind") or "other")
    title = str(tool_call.get("title") or "")
    meta = ((tool_call.get("_meta") or {}).get("gemini-cli") or {}) if isinstance(tool_call.get("_meta"), dict) else {}
    mcp = meta.get("mcp") if isinstance(meta, dict) else None
    if isinstance(mcp, dict) and mcp.get("tool_name"):
        return mcp_tool_name(str(mcp.get("server_name") or "generic_server"), str(mcp["tool_name"])), {}
    content = [c for c in tool_call.get("content") or [] if isinstance(c, dict)]
    locs = [loc for loc in tool_call.get("locations") or [] if isinstance(loc, dict)]
    path = str((locs[0].get("path") if locs else "") or "")
    if kind == "execute":
        return "Bash", {"command": title}
    if kind in ("edit", "delete", "move"):
        diff = next((c for c in content if c.get("type") == "diff"), None)
        if diff is not None:
            fp = str(diff.get("path") or path)
            old, new = diff.get("oldText"), str(diff.get("newText") or "")
            if kind == "delete" or (old and new == ""):
                return "Bash", {"command": f"rm -- {json.dumps(fp)}"}  # xoá file → guard thấy như rm (phân loại destructive)
            if not old:
                return "Write", {"file_path": fp, "content": new}
            return "Edit", {"file_path": fp, "old_string": str(old), "new_string": new}
        if kind == "delete":
            return "Bash", {"command": f"rm -- {json.dumps(path)}"}
        return "Edit", {"file_path": path}
    if kind == "read":
        return "Read", {"file_path": path}
    if kind == "search":
        return "Grep", {"pattern": title, **({"path": path} if path else {})}
    if kind == "fetch":
        return "WebFetch", {"url": title}
    return f"gemini:{title[:80] or kind}", {}


class GeminiRuntime(AcpRuntime):
    name = "gemini"
    kind = "gemini"

    def __init__(self, cfg: dict[str, Any] | None = None, secrets: Any = None) -> None:
        super().__init__(cfg)
        self.secrets = secrets

    def capabilities(self) -> dict[str, bool]:
        return {"steer": True, "approval": True, "fork": False, "resume": True, "json_schema": False, "budget": False}

    def _require_enabled(self) -> None:
        if not self.cfg.get("enabled"):
            raise RuntimeError_("runtime gemini chưa bật — người bật bằng `cfharness config set runtime.gemini.enabled true` "
                                "(Gemini CLI, tài khoản Google Business) rồi đăng nhập ở Cài đặt › Tài khoản AI")

    def _files_dir(self, spec: RunSpec) -> Path:
        # cạnh settings.json của run (`<agent home>/runtime/<run>/`, xoá sau run); không có → cạnh raw log
        d = spec.settings_path.parent if spec.settings_path else spec.raw_log_path.parent / "gemini-runtime" / spec.run_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _mcp_names(self, spec: RunSpec) -> list[str]:
        return sorted(hub_mcp_servers(spec))

    def _argv(self, spec: RunSpec) -> list[str]:
        self._require_enabled()
        if spec.agents_json or spec.plugin_dirs or spec.json_schema or spec.connectors:
            raise RuntimeError_("runtime gemini không hỗ trợ subagents / plugin Claude Code / result_schema / connector claude.ai")
        sysp = system_policy_files()
        if sysp:  # fail-closed: chính sách của admin máy thay chính sách "mọi tool hỏi hub" → không chạy
            raise RuntimeError_(f"máy có chính sách hệ thống của Gemini CLI ({', '.join(sysp)}) — Gemini sẽ bỏ qua chính sách của hub "
                                "(mọi tool hỏi guard), nên cfharness không chạy agent Gemini trên máy này")
        d = self._files_dir(spec)
        policy = d / "gemini-admin-policy.toml"
        _write_private(policy, admin_policy_toml())
        names = self._mcp_names(spec)
        argv = [self.binary(), "--acp", "--approval-mode", "default", "--admin-policy", str(policy),
                "--allowed-mcp-server-names", ",".join(names) if names else NO_MCP_SENTINEL, "-e", "none"]
        model = native_model(spec.model) or self.cfg.get("model")
        if model:
            argv += ["-m", str(model)]
        extra = [str(a) for a in self.cfg.get("extra_args") or []]
        bad = [a for a in extra if a.split("=", 1)[0] in FORBIDDEN_EXTRA]
        if bad:
            raise RuntimeError_(f"runtime.gemini.extra_args có cờ hub tự quản (không ghi đè được): {', '.join(bad)}")
        return [*argv, *extra]

    def _account(self) -> tuple[str, dict[str, Any]]:
        from .accounts import account_entry, active_account

        hub_home = self.cfg.get("hub_home")
        if not hub_home:
            return "machine", {}
        aid = active_account(hub_home, self.kind)
        return aid, account_entry(hub_home, self.kind, aid) or {}

    def _env(self, spec: RunSpec) -> dict[str, str]:
        env = super()._env(spec)  # os.environ + runtime.gemini.env + env_extra (+ GEMINI_CLI_HOME của tài khoản — account_env)
        own = {str(k) for k in (self.cfg.get("env") or {})}
        for k in STRIP_ENV:
            if k not in own:
                env.pop(k, None)
        aid, entry = self._account()
        hub_home = self.cfg.get("hub_home")
        if hub_home and "GEMINI_CLI_HOME" not in own:
            from .accounts import MACHINE, account_home

            home = account_home(hub_home, self.kind, aid) if aid != MACHINE else None
            if home is not None:
                home.mkdir(parents=True, exist_ok=True)
            env["GEMINI_CLI_HOME"] = str(home if home is not None else prepare_machine_home(hub_home))
        elif "GEMINI_CLI_HOME" not in own:
            env.pop("GEMINI_CLI_HOME", None)
        if entry.get("auth") == "api_key":
            from .accounts import api_key_secret

            key = self.secrets.get(api_key_secret(aid)) if self.secrets is not None else None
            if not key:
                raise RuntimeError_(f"thiếu khoá API của tài khoản Gemini '{aid}' — nhập lại ở Cài đặt › Tài khoản AI")
            env["GEMINI_API_KEY"] = key
            auth_type = "gemini-api-key"
        else:
            env["GOOGLE_GENAI_USE_GCA"] = "true"
            auth_type = "oauth-personal"
        project = entry.get("project") or self.cfg.get("project")
        if project:  # Workspace / Code Assist Standard: cần project Google Cloud (chuỗi ID, không phải số)
            env["GOOGLE_CLOUD_PROJECT"] = str(project)
        d = self._files_dir(spec)
        settings = d / "gemini-system-settings.json"
        names = self._mcp_names(spec)
        _write_private(settings, json.dumps(system_settings(auth_type=auth_type, mcp_allowed=names or [NO_MCP_SENTINEL]), indent=1))
        env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"] = str(settings)
        env["NO_BROWSER"] = "true"  # không bao giờ mở trình duyệt trên máy chạy hub
        env["GEMINI_CLI_TRUST_WORKSPACE"] = "true"  # thư mục làm việc do hub chọn (workspace/guard); không hỏi trust
        return env

    async def _prompt(self, h: RunHandle, text: str) -> dict[str, Any]:
        try:
            return await super()._prompt(h, text)
        except RpcError as e:
            if e.code in RATE_LIMIT_CODES or "rate limit" in str(e.message).lower():
                # hạn mức của tài khoản Gemini đang dùng → event ratelimit.update gắn run (dispatcher khoá cổng `gemini:<id>`);
                # lỗi vẫn ném lại → result lỗi "Rate limit…" → RunManager xếp `rate_limited`
                h.internal["synth"].feed({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "rateLimitType": "gemini"}})
            raise

    def _result(self, h: RunHandle, res: dict[str, Any]) -> None:
        synth: StreamSynth = h.internal["synth"]
        u = res.get("usage") if isinstance(res.get("usage"), dict) else {}
        cached = int(u.get("cachedReadTokens") or 0)
        usage = {"input_tokens": max(0, int(u.get("inputTokens") or 0) - cached), "cache_read_input_tokens": cached,
                 "cache_creation_input_tokens": 0, "output_tokens": int(u.get("outputTokens") or 0) + int(u.get("thoughtTokens") or 0)}
        quota = ((res.get("_meta") or {}).get("quota") or {}) if isinstance(res.get("_meta"), dict) else {}
        models = [m.get("model") for m in quota.get("model_usage") or [] if isinstance(m, dict) and m.get("model")]
        stop = str(res.get("stopReason") or "")
        if h.stop_requested:
            ok, subtype = False, "error_during_execution"
        elif stop in ("end_turn", ""):
            ok, subtype = True, "success"  # tool bị guard từ chối = lỗi tool trả cho model, lượt vẫn tiếp tục (không `cancelled`)
        elif stop == "max_turn_requests":
            ok, subtype = False, "error_max_turns"
        else:
            ok, subtype = False, "error_during_execution"
        # gói thuê bao Google (Code Assist) không tính tiền theo lượt → chi phí 0; số token vẫn ghi
        synth.result(ok=ok, subtype=subtype, usage=usage, cost_usd=0.0, num_turns=None, stop_reason=stop or None,
                     duration_ms=self._elapsed_ms(h), error=None if ok else f"gemini stopReason={stop or '?'}",
                     model=(models[-1] if models else None))

    def _on_notify(self, h: RunHandle, method: str, params: dict[str, Any]) -> None:
        if method != "session/update" or h.internal.get("replaying"):
            return
        synth: StreamSynth = h.internal["synth"]
        u = params.get("update") or {}
        kind = u.get("sessionUpdate")
        if kind == "agent_message_chunk":
            synth.text_delta(str((u.get("content") or {}).get("text") or ""))
        elif kind == "agent_thought_chunk":
            synth.thought_delta(str((u.get("content") or {}).get("text") or ""))
        elif kind == "tool_call":
            tid = str(u.get("toolCallId") or "")
            if tid and tid not in h.adapter.open_tools:
                name, inp = map_tool(u)
                synth.tool_start(tid, name, inp)
        elif kind == "tool_call_update" and u.get("status") in ("completed", "failed"):
            tid = str(u.get("toolCallId") or "")
            if tid and tid not in h.adapter.open_tools:
                name, inp = map_tool(u)
                synth.tool_start(tid, name, inp)
            synth.tool_end(tid, _content_text(u.get("content"), u.get("rawOutput")), u.get("status") == "failed")

    async def _on_request(self, h: RunHandle, method: str, params: dict[str, Any], rid: Any) -> Any:
        if method != "session/request_permission":
            raise RpcError(-32601, f"cfharness không hỗ trợ {method}")
        tc = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        options = params.get("options") or []
        name, inp = map_tool(tc)
        tid = str(tc.get("toolCallId") or "") or None
        if tid and tid not in h.adapter.open_tools:
            h.internal["synth"].tool_start(tid, name, inp)
        allow, _msg = await self.ask(h, name, inp, tid)
        want = "allow_once" if allow else "reject_once"
        for o in options:
            if isinstance(o, dict) and o.get("kind") == want and o.get("optionId"):
                return {"outcome": {"outcome": "selected", "optionId": o["optionId"]}}
        return {"outcome": {"outcome": "cancelled"}}  # không có lựa chọn "một lần" → huỷ (Gemini coi = Cancel, tool không chạy)


def _write_private(path: Path, text: str) -> None:
    """Ghi file runtime 0600 (AGENTS: file runtime 0600, xoá sau run cùng thư mục run)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        os.chmod(path, 0o600)
    except OSError:  # best-effort: Windows không có bit quyền POSIX
        pass
