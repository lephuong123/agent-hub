"""`ClaudeCliRuntime`: chạy agent bằng `claude -p … --output-format stream-json --verbose` (FR-RT-02/03/07).

Bộ dựng argv (`build_argv`) là hàm thuần, test được. Các cờ cô lập/permission lấy từ cấu hình
`runtime.claude.isolation.*` — KHÔNG hard-code tổ hợp chưa kiểm (spike A-01..A-05).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
import signal
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator

from ..aiotasks import track
from ..events import HubEvent, make_event
from ..oscompat import IS_WINDOWS, JOBS, exec_argv, interrupt_group, kill_tree, new_group_kwargs, no_window_kwargs
from ..redact import redact_argv
from .base import AgentRuntime, OneShotRequest, OneShotResult, RawLog, RunHandle, RunSpec, RuntimeError_, make_adapter

log = logging.getLogger("cfharness.runtime.claude")

SIGKILL = getattr(signal, "SIGKILL", 9)  # Windows không có SIGKILL — chỉ dùng làm nhãn bước cuối của `stop`

STREAM_LIMIT = 64 * 1024 * 1024  # một dòng stream-json có thể rất dài (init, tool_result lớn)


# event chỉ báo CLI/tool còn sống, không phải tiến triển → không làm mới mốc im lặng của `_check_exit`
LIVENESS_EVENTS = frozenset({"cli.keep_alive", "tool.progress"})


class ArgvError(RuntimeError_):
    pass


class AccountRequired(ArgvError):
    """Run/lượt `claude` cloud KHÔNG có thông tin đăng nhập nào do hub cấp (token tài khoản, phiên claude.ai của tài khoản token,
    khoá BYOK của Studio) → không spawn. Hub không bao giờ để `claude` rơi về đăng nhập sẵn của máy (Keychain `~/.claude`,
    biến môi trường của daemon) — đã bỏ "Đăng nhập của máy" (docs/dev-notes/retire-machine-login.md)."""

    data = {"fail_code": "account_required"}


ACCOUNT_REQUIRED_TEXT = ("hub chưa có tài khoản Claude — hub không dùng đăng nhập sẵn của máy nữa. Thêm tài khoản ở Cài đặt › "
                         "Tài khoản AI (hoặc `cfharness account login <tên>`) rồi bấm Dùng")


# Cờ nhận MỘT giá trị (giá trị không bị coi là cờ khi kiểm ma trận). Cờ variadic (--tools/--allowedTools/--disallowedTools)
# luôn đứng cuối argv; giá trị của chúng không bắt đầu bằng '-'.
_FLAGS_WITH_VALUE = frozenset({
    "--input-format", "--output-format", "--resume", "--session-id", "--name", "--append-system-prompt", "--system-prompt",
    "--system-prompt-snapshot", "--model", "--effort", "--fallback-model", "--max-budget-usd", "--mcp-config", "--settings",
    "--setting-sources", "--permission-mode", "--permission-prompts", "--permission-prompt-tool", "--add-dir", "--json-schema",
    "--agents", "--worktree", "--plugin-dir", "--append-system-prompt-file", "--system-prompt-file",
})

# Prompt hệ thống dài hơn ngưỡng này (ký tự) đi qua file thay vì argv (runtime.claude.system_prompt_file_min_chars).
# Windows giới hạn cả dòng lệnh ở 32767 ký tự UTF-16 → prompt điều phối viên (~37k) làm spawn lỗi WinError 206.
SYSTEM_PROMPT_FILE_MIN_CHARS = 8000
WINDOWS_CMDLINE_MAX = 32767


def _system_prompt_args(spec: RunSpec, claude_cfg: dict[str, Any], cli_version: str | None, mode: str) -> list[str]:
    inline = "--append-system-prompt" if mode == "append" else "--system-prompt"
    min_chars = int(claude_cfg.get("system_prompt_file_min_chars", SYSTEM_PROMPT_FILE_MIN_CHARS))
    text = spec.system_prompt or ""
    if spec.system_prompt_path is not None and len(text) > min_chars:
        flag = inline + "-file"
        # phiên bản có trong flag_matrix mà thiếu cờ -file → giữ argv (spawn có thể lỗi trên Windows; start() báo rõ)
        if _matrix_has(claude_cfg, cli_version, flag) is not False:
            return [flag, str(spec.system_prompt_path)]
    return [inline, text]


def argv_flags(argv: list[str]) -> list[str]:
    """Tên các cờ trong argv (bỏ binary, bỏ giá trị của cờ một-giá-trị; `--x=y` → `--x`)."""
    out: list[str] = []
    skip = False
    for a in argv[1:]:
        if skip:
            skip = False
            continue
        if a.startswith("-") and len(a) > 1:
            name = a.split("=", 1)[0]
            out.append(name)
            if "=" not in a and name in _FLAGS_WITH_VALUE:
                skip = True
    return out


def check_flag_matrix(argv: list[str], claude_cfg: dict[str, Any], cli_version: str | None) -> None:
    """H-10 (FR-RT-02/15): từ chối spawn khi argv có cờ không thuộc ma trận của phiên bản CLI đang dùng.
    Phiên bản không có trong `runtime.claude.flag_matrix` → bỏ qua (FR-RT-15: phiên bản lạ chỉ cảnh báo vàng)."""
    matrix = claude_cfg.get("flag_matrix") or {}
    if not cli_version or not isinstance(matrix, dict) or cli_version not in matrix:
        return
    allowed = set(matrix.get(cli_version) or [])
    bad = sorted({f for f in argv_flags(argv) if f not in allowed})
    if bad:
        raise ArgvError(
            f"cờ không có trong ma trận tương thích của claude {cli_version}: {', '.join(bad)} "
            f"(runtime.claude.flag_matrix — thêm sau khi kiểm `claude --help` và contract test)"
        )


def _matrix_has(claude_cfg: dict[str, Any], cli_version: str | None, flag: str) -> bool | None:
    """True/False nếu phiên bản có trong flag_matrix; None = không biết (phiên bản lạ / không đọc được)."""
    matrix = claude_cfg.get("flag_matrix") or {}
    if not cli_version or not isinstance(matrix, dict) or cli_version not in matrix:
        return None
    return flag in set(matrix.get(cli_version) or [])


def chrome_argv(browser: Any, claude_cfg: dict[str, Any], cli_version: str | None) -> str | None:
    """Cờ Claude in Chrome cho run (docs/dev-notes/chrome.md; `tool_policy.browser` đã qua kill switch ở RunManager).
    - chrome|auto → `--chrome`; phiên bản CÓ trong flag_matrix mà thiếu `--chrome`: `chrome` → ArgvError, `auto` → bỏ cờ (còn Playwright);
      phiên bản lạ → vẫn truyền (FR-RT-15: chỉ cảnh báo vàng).
    - còn lại → `--no-chrome` khi `runtime.claude.chrome.pass_no_chrome` và phiên bản CHẮC CHẮN có cờ (flag_matrix)."""
    if browser in ("chrome", "auto"):
        has = _matrix_has(claude_cfg, cli_version, "--chrome")
        if has is False:
            if browser == "chrome":
                raise ArgvError(f"tool_policy.browser=chrome nhưng claude {cli_version} không có cờ --chrome trong flag_matrix "
                                "(nâng claude hoặc đổi --browser auto|playwright)")
            return None
        return "--chrome"
    cc = claude_cfg.get("chrome") if isinstance(claude_cfg.get("chrome"), dict) else {}
    if cc.get("pass_no_chrome", True) is not False and _matrix_has(claude_cfg, cli_version, "--no-chrome"):
        return "--no-chrome"
    return None


def build_argv(spec: RunSpec,claude_cfg: dict[str, Any], cli_version: str | None = None) -> tuple[list[str], bytes | None]:
    """Dựng argv cho `claude` từ RunSpec + cấu hình `runtime.claude`.

    Trả (argv, stdin_bytes).
    - `input_format: stream-json` (mặc định, theo spike A-02/A-03): `--input-format stream-json
      --replay-user-messages`; prompt gửi qua stdin dạng một dòng user message, stdin giữ mở tới khi có `result`.
    - `input_format: text`: prompt đi qua argv ngay sau `-p`; nếu prompt bắt đầu bằng '-' (dễ bị hiểu
      nhầm là cờ) thì đưa qua stdin.
    """
    iso = {**(claude_cfg.get("isolation") or {}), **(spec.isolation_overrides or {})}
    tp = spec.tool_policy or {}
    argv: list[str] = [str(claude_cfg.get("binary") or "claude"), "-p"]
    stdin: bytes | None = None
    input_format = claude_cfg.get("input_format", "text")
    if input_format == "stream-json":
        argv += ["--input-format", "stream-json"]
        stdin = user_message_line(spec.prompt)
    elif input_format == "text":
        if spec.prompt.startswith("-"):
            stdin = spec.prompt.encode("utf-8")
        else:
            argv.append(spec.prompt)
    else:
        raise ArgvError(f"runtime.claude.input_format không hợp lệ: {input_format}")
    argv += ["--output-format", "stream-json", "--verbose"]
    if input_format == "stream-json":
        argv.append("--replay-user-messages")
    if claude_cfg.get("include_partial_messages", True):
        argv.append("--include-partial-messages")
    if claude_cfg.get("include_hook_events"):
        argv.append("--include-hook-events")

    # Session (FR-RT-05)
    if spec.resume_session_id:
        argv += ["--resume", spec.resume_session_id]
        if spec.fork:
            argv.append("--fork-session")
            # M4-A: hub cấp id session MỚI cho bản fork (đã kiểm với CLI 2.1.302: --session-id đi cùng --fork-session)
            if spec.session_id and spec.session_id != spec.resume_session_id and claude_cfg.get("fork_session_id", True):
                argv += ["--session-id", spec.session_id]
    else:
        argv += ["--session-id", spec.session_id]

    if spec.display_name:
        argv += ["--name", spec.display_name]

    # Persona (FR-RT-10)
    if spec.system_prompt:
        mode = claude_cfg.get("system_prompt_mode", "append")
        if mode not in ("append", "replace"):
            raise ArgvError(f"runtime.claude.system_prompt_mode không hợp lệ: {mode}")
        argv += _system_prompt_args(spec, claude_cfg, cli_version, mode)
    snap = claude_cfg.get("system_prompt_snapshot")
    if snap is not None:
        if snap not in ("on", "off"):
            raise ArgvError("runtime.claude.system_prompt_snapshot phải là on|off|null")
        argv += ["--system-prompt-snapshot", snap]

    # Model (FR-RT-11)
    if spec.model:
        argv += ["--model", spec.model]
    if spec.effort:
        argv += ["--effort", spec.effort]
    local = spec.provider == "ollama"
    if spec.fallback_model and not local:  # provider ollama: không fallback sang model cloud (plan-local-models §3.3)
        argv += ["--fallback-model", spec.fallback_model]

    # Ngân sách (FR-RT-08) — run ollama: CLI tính giá model lạ như Opus (giá giả) → không --max-budget-usd
    if spec.max_budget_usd is not None and not local:
        if spec.max_budget_usd <= 0:
            raise ArgvError("max_budget_usd phải > 0")
        argv += ["--max-budget-usd", _fmt_usd(spec.max_budget_usd)]

    # Cô lập cấu hình (FR-RT-03) — mọi cờ đều cấu hình được
    if spec.mcp_config_path is not None:
        argv += ["--mcp-config", str(spec.mcp_config_path)]
    if iso.get("strict_mcp_config", True):
        argv.append("--strict-mcp-config")
    if iso.get("pass_settings_file", True) and spec.settings_path is not None:
        argv += ["--settings", str(spec.settings_path)]
    ss = iso.get("setting_sources")
    if ss is not None:
        if isinstance(ss, (list, tuple)):
            ss = ",".join(ss)
        argv += ["--setting-sources", str(ss)]

    # Quyền tool (FR-RT-02, FR-RT-09 lớp tĩnh, NFR-15)
    pm = tp.get("permission_mode") or claude_cfg.get("default_permission_mode")
    if pm == "bypassPermissions" and not spec.trust_full:
        if not tp.get("allow_bypass"):
            raise ArgvError("bypassPermissions bị từ chối: agent phải khai báo rõ tool_policy.allow_bypass=true (NFR-15)")
        if spec.workspace_kind not in ("scratch", "worktree"):
            raise ArgvError("bypassPermissions bị từ chối: chỉ cho phép trên workspace scratch/worktree, không trên repo thật (NFR-15)")
        if spec.workspace_kind == "worktree" and spec.cwd_main_checkout:
            raise ArgvError("bypassPermissions bị từ chối: workspace worktree nhưng cwd là checkout chính của repo "
                            "(claude --worktree vẫn ghi được repo chính) — dùng worktree do hub tạo (task `worktree`) (NFR-15)")
    if pm:
        argv += ["--permission-mode", pm]
    if tp.get("permission_prompts"):
        argv += ["--permission-prompts", str(tp["permission_prompts"])]
    if spec.permission_prompt_tool:
        argv += ["--permission-prompt-tool", spec.permission_prompt_tool]

    for d in spec.add_dirs:
        argv += ["--add-dir", str(d)]
    for d in spec.plugin_dirs:  # plugin của agent (plugins.py): nạp được cả khi --setting-sources "" (kiểm 2.1.322)
        argv += ["--plugin-dir", str(d)]

    # M3: output có cấu trúc (FR-RT-14), subagent động (FR-RT-13), worktree (FR-RT-12)
    if spec.json_schema:
        argv += ["--json-schema", json.dumps(spec.json_schema, ensure_ascii=False, separators=(",", ":"))]
    if spec.agents_json:
        argv += ["--agents", json.dumps(spec.agents_json, ensure_ascii=False, separators=(",", ":"))]
    if spec.worktree:
        argv += ["--worktree", spec.worktree]
    if spec.no_session_persistence:  # M4-B: run eval (FR-LN-10)
        argv.append("--no-session-persistence")
    chrome_flag = chrome_argv(tp.get("browser"), claude_cfg, cli_version)
    if chrome_flag:
        argv.append(chrome_flag)

    extra = iso.get("extra_args") or []
    if not isinstance(extra, list) or not all(isinstance(x, str) for x in extra):
        raise ArgvError("runtime.claude.isolation.extra_args phải là danh sách chuỗi")
    from ..guard.runtime import check_extra_args  # H-18 (SEC): mọi biến thể bypass + cờ ghi đè cấu hình an toàn

    why = check_extra_args(extra, spec.workspace_kind, guard_on=spec.permission_prompt_tool is not None or bool(spec.allowed_hooks),
                           provider_locked=local or spec.local_only)
    if why:
        raise ArgvError(why)
    argv += extra

    # Các cờ nhận nhiều giá trị (variadic) đặt CUỐI để không nuốt nhầm đối số khác.
    if tp.get("tools") is not None:
        tools = tp["tools"]
        argv += ["--tools", ",".join(tools) if tools else ""]
    if tp.get("allowed_tools"):
        argv += ["--allowedTools", *tp["allowed_tools"]]
    if tp.get("disallowed_tools"):
        argv += ["--disallowedTools", *tp["disallowed_tools"]]
    check_flag_matrix(argv, claude_cfg, cli_version)
    return argv, stdin


def oneshot_argv(req: "OneShotRequest", claude_cfg: dict[str, Any], *, mcp_path: str, settings_path: str, cli_version: str | None = None) -> list[str]:
    """argv cho một lượt `claude -p --output-format json --json-schema … --no-session-persistence --tools ""` (judge/curator)."""
    argv = [
        str(claude_cfg.get("binary") or "claude"), "-p", "--output-format", "json",
        "--json-schema", json.dumps(req.schema, separators=(",", ":")),
        "--no-session-persistence",
        "--model", req.model,
        "--system-prompt", req.system,
        "--setting-sources", "",
        "--settings", settings_path,
        "--strict-mcp-config", "--mcp-config", mcp_path,
    ]
    if req.budget_usd and getattr(req, "provider", "cloud") != "ollama":
        argv += ["--max-budget-usd", _fmt_usd(float(req.budget_usd))]
    argv += ["--tools", ""]
    check_flag_matrix(argv, claude_cfg, cli_version)
    return argv


def check_cmdline_length(argv: list[str], limit: int = WINDOWS_CMDLINE_MAX) -> None:
    """Windows: dòng lệnh > 32767 ký tự UTF-16 → CreateProcess lỗi WinError 206 không nói gì. Báo trước, chỉ ra đối số dài nhất."""
    n = len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2
    if n <= limit:
        return
    i = max(range(1, len(argv)), key=lambda k: len(argv[k]))
    owner = argv[i - 1] if argv[i - 1].startswith("-") else "(đối số)"
    raise ArgvError(f"dòng lệnh `claude` dài {n} ký tự, vượt giới hạn Windows {limit}; đối số dài nhất: {owner} ({len(argv[i])} ký tự)")


def parse_oneshot_output(stdout: bytes) -> dict[str, Any]:
    for line in reversed(stdout.decode("utf-8", "replace").strip().splitlines()):
        try:
            data = json.loads(line)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            continue
    return {}


def user_message_line(text: str) -> bytes:
    return (json.dumps({"type": "user", "message": {"role": "user", "content": text}}, ensure_ascii=False) + "\n").encode("utf-8")


def control_interrupt_line(request_id: str) -> bytes:
    return (json.dumps({"type": "control_request", "request_id": request_id, "request": {"subtype": "interrupt"}}) + "\n").encode("utf-8")


def control_response_line(request_id: str, response: dict[str, Any] | None, *, error: str | None = None) -> bytes:
    """Trả lời `control_request` của CLI qua stdin stream-json. Hình dạng đối chiếu mã CLI 2.1.312
    (`StructuredIO.injectControlResponse`): `success` → `response.response` được parse theo schema của yêu cầu — với
    `can_use_tool`: `{behavior:"allow", updatedInput?}` | `{behavior:"deny", message}`; `error` → yêu cầu bị reject."""
    if error is not None:
        body: dict[str, Any] = {"subtype": "error", "request_id": request_id, "error": error}
    else:
        body = {"subtype": "success", "request_id": request_id, "response": response or {}}
    return (json.dumps({"type": "control_response", "response": body}, ensure_ascii=False) + "\n").encode("utf-8")


def _deny(message: str) -> dict[str, Any]:
    return {"behavior": "deny", "message": message}


def _fmt_usd(v: float) -> str:
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return s or "0"


OAUTH_TOKEN_SECRET = "CLAUDE_CODE_OAUTH_TOKEN"  # token dài hạn của `claude setup-token` (tài khoản Claude dùng chung, không Keychain/GUI)


def oauth_token(secrets: Any) -> str | None:
    """Giá trị `CLAUDE_CODE_OAUTH_TOKEN` trong secret store của hub (KHÔNG theo env-fallback — env của daemon không phải nguồn)."""
    if secrets is None:
        return None
    try:
        v = secrets.get(OAUTH_TOKEN_SECRET)
    except Exception:  # noqa: BLE001 — secret store hỏng → như chưa đặt
        return None
    v = (v or "").strip()
    return v or None


BYOK_SECRET = "ANTHROPIC_API_KEY"  # plan-studio-portal Q10: khoá API chủ Studio tự đặt (chỉ dùng khi RunSpec.byok)
# Biến môi trường mang thông tin đăng nhập Claude của MÁY (shell khởi động daemon): `child_env` luôn gỡ khỏi env kế thừa — đăng nhập
# của run chỉ đến từ hub (secret store / thư mục cấu hình của tài khoản token). KHÔNG gỡ CLAUDE_CONFIG_DIR kế thừa: đó là claude home
# (projects/session) của người dùng, không phải nguồn đăng nhập khi đã có token.
MACHINE_CRED_ENV = (OAUTH_TOKEN_SECRET, BYOK_SECRET, "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                    "CLAUDE_CODE_USE_FOUNDRY")
TEST_MACHINE_LOGIN_ENV = "CFHARNESS_TEST_MACHINE_LOGIN"


def test_machine_login() -> bool:
    """CHỈ bộ test (`CFHARNESS_TESTING=1` + `CFHARNESS_TEST_MACHINE_LOGIN=1`, tests/conftest.py): claude GIẢ chạy không cần tài khoản.
    Hub thật không bao giờ bỏ qua cổng tài khoản."""
    return os.environ.get("CFHARNESS_TESTING") == "1" and os.environ.get(TEST_MACHINE_LOGIN_ENV) == "1"


def has_hub_credential(secrets: Any, *, byok: bool = False) -> bool:
    """Hub có thông tin đăng nhập Claude cho run cloud không: token `CLAUDE_CODE_OAUTH_TOKEN` trong secret store, hoặc (Studio có
    addon ai.byok) khoá `ANTHROPIC_API_KEY` của chủ Studio. Chỉ `stat` file (rẻ — gọi trên mỗi lượt đọc `auth_block`)."""
    if test_machine_login():
        return True
    if secrets is None:
        return False
    try:
        return bool(secrets.exists(OAUTH_TOKEN_SECRET) or (byok and secrets.exists(BYOK_SECRET)))
    except Exception:  # noqa: BLE001 — fail-closed: secret store hỏng → coi như chưa có tài khoản
        return False


def byok_key(secrets: Any) -> str | None:
    """Giá trị secret `ANTHROPIC_API_KEY` của hub (secret store, không env-fallback) — chỉ đọc khi run được đánh dấu byok."""
    if secrets is None:
        return None
    try:
        v = secrets.get(BYOK_SECRET)
    except Exception:  # noqa: BLE001 — secret store hỏng → như chưa đặt
        return None
    v = (v or "").strip()
    return v or None


PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
LOOPBACK_NO_PROXY = ("127.0.0.1", "localhost", "::1")


def with_loopback_no_proxy(env: dict[str, str]) -> dict[str, str]:
    """Có HTTP(S)_PROXY/ALL_PROXY trong env → thêm 127.0.0.1/localhost/::1 vào NO_PROXY + no_proxy (giữ giá trị sẵn có).
    Đã kiểm thật (claude 2.1.326, docs/dev-notes/mcp-oauth.md §8.1): không có NO_PROXY, client MCP của claude gửi request tới
    proxy OAuth loopback của hub QUA proxy ngoài (http thường → lộ route id + khoá trong rõ cho proxy, và MCP hỏng 502). Áp dụng cho
    cả OAuth dùng chung và server MCP HTTP cục bộ."""
    if not any(env.get(k) for k in PROXY_VARS):
        return env
    for var in ("NO_PROXY", "no_proxy"):
        cur = [x.strip() for x in (env.get(var) or env.get(var.swapcase()) or "").split(",") if x.strip()]
        if "*" in cur:
            continue
        env[var] = ",".join(cur + [h for h in LOOPBACK_NO_PROXY if h not in cur])
    return env


def child_env(claude_cfg: dict[str, Any], base: dict[str, str] | None = None, *, oauth_token: str | None = None) -> dict[str, str]:
    """Env của tiến trình `claude`: bỏ `env_strip` (biến phiên Claude Code bao ngoài), thêm `env_extra`; có `oauth_token` (secret
    store) → đặt `CLAUDE_CODE_OAUTH_TOKEN` — ngoại lệ thứ nhất với env_strip, và ghi đè giá trị cùng tên trong env daemon/env_extra.
    Token chỉ đi qua env (không argv/DB/log; giá trị bị che theo giá trị — redact.py, SecretStore.preload).
    Ngoại lệ thứ hai: biến PROVIDER của run ollama (`provider_child_env`, plan-local-models §3.3) — gỡ token OAuth/CLAUDE_CONFIG_DIR/
    ANTHROPIC_* kế thừa rồi đặt ANTHROPIC_BASE_URL + ANTHROPIC_AUTH_TOKEN (bắt buộc) + model + biến tắt lưu lượng phụ; thắng env_extra."""
    env = dict(os.environ if base is None else base)
    for k in claude_cfg.get("env_strip") or []:
        env.pop(k, None)
    for k in MACHINE_CRED_ENV:  # thông tin đăng nhập kế thừa từ shell của daemon = "đăng nhập của máy" — hub không dùng (chỉ secret store)
        env.pop(k, None)
    for k, v in (claude_cfg.get("env_extra") or {}).items():
        env[str(k)] = str(v)
    if oauth_token:
        env[OAUTH_TOKEN_SECRET] = oauth_token
    return with_loopback_no_proxy(env)


_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def oneshot_usage(data: dict[str, Any]) -> dict[str, int]:
    """Token của một lượt oneshot từ JSON `result` của CLI — chỉ số nguyên theo danh sách trắng (không nội dung)."""
    u = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(u, dict):
        return {}
    return {k: int(u[k]) for k in _USAGE_KEYS if isinstance(u.get(k), int) and not isinstance(u.get(k), bool)}


# plan-local-models PR1: biến BẮT BUỘC của env provider ollama — thiếu ANTHROPIC_AUTH_TOKEN thì CLI gửi token OAuth (kể cả token
# claude.ai trong Keychain) tới ANTHROPIC_BASE_URL (spike #7) → không spawn
PROVIDER_REQUIRED_ENV = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL")
# gỡ khỏi env của run provider ollama trước khi đặt env provider (nguồn token/cấu hình của tài khoản Claude)
PROVIDER_STRIP_ENV = (OAUTH_TOKEN_SECRET, "CLAUDE_CONFIG_DIR", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")


def provider_child_env(claude_cfg: dict[str, Any], provider_env: dict[str, str], extra: dict[str, str] | None = None,
                       base: dict[str, str] | None = None, *, secrets: Any = None) -> dict[str, str]:
    """Env của tiến trình `claude` cho provider ollama (ngoại lệ THỨ HAI với env_strip, sau token OAuth — xem `child_env`):
    gỡ token OAuth, CLAUDE_CONFIG_DIR và MỌI biến ANTHROPIC_* kế thừa (env daemon/env_extra), rồi đặt env provider (thắng mọi nguồn).
    Thiếu ANTHROPIC_AUTH_TOKEN/BASE_URL/MODEL → ArgvError (fail-closed: không bao giờ spawn để CLI tự tìm token Keychain)."""
    env = {**child_env(claude_cfg, base), **(extra or {})}
    for k in list(env):
        if k in PROVIDER_STRIP_ENV or k.upper().startswith("ANTHROPIC_"):
            env.pop(k, None)
    env.update({str(k): str(v) for k, v in (provider_env or {}).items()})
    from ..errors import HubError
    from ..providers import OLLAMA_KEY_REF, ollama_api_key

    if env.get("ANTHROPIC_AUTH_TOKEN") == OLLAMA_KEY_REF:
        try:
            env["ANTHROPIC_AUTH_TOKEN"] = ollama_api_key(secrets)
        except (HubError, OSError, UnicodeError) as exc:
            raise ArgvError("không đọc được OLLAMA_API_KEY — kiểm tra cfharness secret set OLLAMA_API_KEY") from exc
    missing = [k for k in PROVIDER_REQUIRED_ENV if not env.get(k)]
    if missing:
        raise ArgvError(f"run provider ollama thiếu biến môi trường {', '.join(missing)} — từ chối spawn (claude sẽ gửi token OAuth "
                        "của tài khoản Claude tới endpoint lạ)")
    if env.get(OAUTH_TOKEN_SECRET):  # phòng hờ: không bao giờ tới đây
        raise ArgvError("run provider ollama còn CLAUDE_CODE_OAUTH_TOKEN — từ chối spawn")
    return with_loopback_no_proxy(env)


# binary → (lúc đo, phiên bản, chữ ký binary (đường dẫn thật, mtime)) — chữ ký đổi (nâng cấp CLI) = hết hạn ngay
_version_cache: dict[str, tuple[float, str | None, Any]] = {}
_version_lock = threading.Lock()  # bảo vệ `_version_cache`/`_version_refreshing`
_version_compute_locks: dict[str, threading.Lock] = {}  # một tiến trình `--version` mỗi binary cùng lúc (thread khác chờ rồi dùng kết quả)
_version_refreshing: set[str] = set()
# ClaudeCliRuntime.login_available (runtime tạo mới mỗi run → cache theo binary + thư mục cấu hình; khoá = binary khi cấu hình mặc định).
# Giá trị = (lúc đo, kết quả); kết quả None (không chạy được/không đọc được) cũng cache nhưng chỉ `AUTH_NONE_CACHE_S`.
_login_cache: dict[str, tuple[float, bool | None]] = {}
# lượt `claude auth status` đang bay theo khoá — N run song song chờ chung MỘT tiến trình (singleflight)
_login_flight: dict[str, "asyncio.Future[bool | None]"] = {}
# auth_status (token hub): khoá = (binary, token có/không — không giữ token) → (lúc đo, kết quả); gộp lời gọi trong `AUTH_STATUS_COALESCE_S`
_auth_status_cache: dict[str, tuple[float, bool | None]] = {}
_auth_status_flight: dict[str, "asyncio.Future[bool | None]"] = {}
AUTH_NONE_CACHE_S = 45.0
AUTH_STATUS_COALESCE_S = 5.0
_auth_gen = [0]  # tăng ở `clear_auth_caches` — lượt đang bay từ TRƯỚC khi đăng nhập/đăng xuất không ghi kết quả cũ vào cache


def _login_key(binary: str, config_dir: Any) -> str:
    return binary if not config_dir else f"{binary}\0{config_dir}"


def clear_auth_caches() -> None:
    """Quên kết quả `claude auth status` đã cache (đăng nhập/đăng xuất/đổi token) — lượt sau kiểm lại ngay."""
    _auth_gen[0] += 1
    _login_cache.clear()
    _auth_status_cache.clear()
    _login_flight.clear()  # lời gọi sau không ghép vào lượt đang bay từ trước thay đổi
    _auth_status_flight.clear()


def _binary_sig(binary: str) -> Any:
    """(đường dẫn thật, mtime_ns) của binary — đổi khi nâng cấp CLI. Không tìm thấy → None."""
    try:
        path = binary if os.path.isabs(binary) else shutil.which(binary)
        if not path:
            return None
        return (path, os.stat(path).st_mtime_ns)
    except OSError:
        return None


def _in_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _compute_version(binary: str, sig: Any) -> str | None:
    """Chạy `binary --version` (CHẶN tới 20 s) rồi ghi cache. Một lượt mỗi binary cùng lúc: thread đến sau chờ và dùng kết quả vừa đo."""
    with _version_lock:
        clock = _version_compute_locks.setdefault(binary, threading.Lock())
        before = _version_cache.get(binary)
    with clock:
        with _version_lock:
            cur = _version_cache.get(binary)
        if cur is not None and cur is not before and cur[2] == sig:
            return cur[1]  # thread khác vừa đo xong trong lúc chờ
        try:
            out = subprocess.run(exec_argv([binary, "--version"]), capture_output=True, encoding="utf-8", errors="replace", timeout=20,
                                 **no_window_kwargs())
            v = out.stdout.strip().split()[0] if out.returncode == 0 and out.stdout.strip() else None
        except (OSError, subprocess.TimeoutExpired):
            v = None
        with _version_lock:
            _version_cache[binary] = (time.monotonic(), v, sig)
        return v


def _refresh_version_bg(binary: str, sig: Any) -> None:
    """Đo lại phiên bản trong thread nền (một lượt mỗi binary) — gọi từ event loop không bao giờ chờ `claude --version`."""
    with _version_lock:
        if binary in _version_refreshing:
            return
        _version_refreshing.add(binary)

    def run() -> None:
        try:
            _compute_version(binary, sig)
        except Exception:  # pragma: no cover - best-effort
            log.debug("đo phiên bản claude (nền) lỗi", exc_info=True)
        finally:
            with _version_lock:
                _version_refreshing.discard(binary)

    threading.Thread(target=run, name="claude-version-probe", daemon=True).start()


def claude_version(binary: str = "claude", cache_s: float = 600, *, block: bool | None = None) -> str | None:
    """`claude --version` → '2.1.302' (cache, FR-RT-15). None nếu không chạy được.

    Cache theo binary + chữ ký (đường dẫn thật, mtime) — nâng cấp CLI → đo lại. Stale-while-revalidate như `pdf_support`: `block`
    (mặc định True khi KHÔNG ở trong event loop) False → cache hết hạn/lệch chữ ký trả giá trị CŨ và đo lại trong thread nền; chỉ lần
    đầu tiên (chưa từng đo) mới đo tại chỗ. Code async muốn tránh cả lần đầu → `ClaudeCliRuntime.aversion()`."""
    now = time.monotonic()
    sig = _binary_sig(binary)
    with _version_lock:
        hit = _version_cache.get(binary)
    if hit and now - hit[0] < cache_s and hit[2] == sig:
        return hit[1]
    if block is None:
        block = not _in_event_loop()
    if not block and hit is not None:
        _refresh_version_bg(binary, sig)
        return hit[1]
    return _compute_version(binary, sig)


async def _singleflight(flights: dict[str, "asyncio.Future[Any]"], key: str, factory: Any) -> Any:
    """Chạy `factory()` (coroutine) một lần cho mỗi `key` cùng lúc; người gọi đến sau chờ chung kết quả (huỷ một người chờ không huỷ lượt)."""
    loop = asyncio.get_running_loop()
    fut = flights.get(key)
    if fut is None or fut.done() or fut.get_loop() is not loop:
        fut = asyncio.ensure_future(factory())
        flights[key] = fut

        def _done(f: "asyncio.Future[Any]", key: str = key) -> None:
            if flights.get(key) is f:
                flights.pop(key, None)
            if not f.cancelled():
                f.exception()

        fut.add_done_callback(_done)
    return await asyncio.shield(fut)


def _seconds(cfg: dict[str, Any], key: str) -> float:
    """Hạn (giây) trong cấu hình `runtime.claude`; 0/null/không đọc được → 0 (tắt)."""
    try:
        return max(0.0, float(cfg.get(key) or 0))
    except (TypeError, ValueError):
        return 0.0


def exit_wait_s(adapter: Any, cfg: dict[str, Any]) -> float | None:
    """Sau `result`, CLI được im lặng bao lâu trước khi hub dừng nó (hàm thuần). None = chưa có hạn (lượt đang chạy / không trần).

    - lượt mới đang mở (task nền xong → CLI chạy tiếp): không cắt, max_runtime_s lo;
    - agent đã báo kết quả task với hub, hoặc không còn task nền: `exit_grace_s`;
    - chỉ còn tiến trình có vẻ không bao giờ kết thúc (dev server…): `background_server_wait_s`;
    - còn việc nền khác: `background_wait_s` — khi xong CLI mở lượt mới và kết quả của run phụ thuộc lượt đó."""
    if adapter.turn_open:
        return None
    grace = _seconds(cfg, "exit_grace_s")
    if adapter.task_reported or not adapter.background:
        return grace
    wait = _seconds(cfg, "background_wait_s")
    server = _seconds(cfg, "background_server_wait_s")
    if server and adapter.background_never_ending:
        wait = min(wait, server) if wait else server
    return max(wait, grace) if wait else None


class ClaudeCliRuntime(AgentRuntime):
    name = "claude"

    def __init__(self, claude_cfg: dict[str, Any], *, secrets: Any = None) -> None:
        self.cfg = claude_cfg
        self.secrets = secrets  # SecretStore của hub → CLAUDE_CODE_OAUTH_TOKEN (child_env)

    def env(self) -> dict[str, str]:
        return child_env(self.cfg, oauth_token=oauth_token(self.secrets))

    def _run_env(self, spec: RunSpec) -> dict[str, str]:
        if getattr(spec, "provider", "cloud") == "ollama":
            # model local: auth luôn qua ANTHROPIC_AUTH_TOKEN của hub — không token OAuth, không phiên /login, không CLAUDE_CONFIG_DIR
            env = provider_child_env(self.cfg, spec.provider_env, spec.env_extra, secrets=self.secrets)
            if getattr(spec, "path_extra", None):
                from ..pdf_support import append_path

                append_path(env, list(spec.path_extra))
            return env
        env = {**child_env(self.cfg), **(spec.env_extra or {})}
        for k in MACHINE_CRED_ENV:  # env_extra của run cũng không đưa được thông tin đăng nhập ngoài hub (Bedrock/Vertex/token tay)
            env.pop(k, None)
        if getattr(spec, "auth_mode", "token") == "login":
            # run có connector claude.ai: token `setup-token` không nạp connector → dùng phiên `claude /login` của user OS;
            # gỡ MỌI nguồn token (env daemon, env_extra) để CLI không ưu tiên token
            env.pop(OAUTH_TOKEN_SECRET, None)
            env.pop(BYOK_SECRET, None)
            cdir = getattr(spec, "claude_config_dir", None)
            if cdir:  # tài khoản token đang dùng: phiên claude.ai RIÊNG của nó (accounts/claude_config.py) — thắng env_extra
                env["CLAUDE_CONFIG_DIR"] = str(cdir)
            elif not test_machine_login():  # không bao giờ phiên `/login` mặc định của máy (Keychain ~/.claude)
                raise AccountRequired(ACCOUNT_REQUIRED_TEXT)
            return with_loopback_no_proxy(env)
        tok = oauth_token(self.secrets)
        env.pop(BYOK_SECRET, None)  # khoá API chỉ khi run byok (dưới) — env_extra của run không đặt được
        if tok:  # token của hub thắng mọi giá trị cùng tên (env_extra của run không ghi đè được)
            env[OAUTH_TOKEN_SECRET] = tok
        else:
            env.pop(OAUTH_TOKEN_SECRET, None)
            key = byok_key(self.secrets) if getattr(spec, "byok", False) else None
            if key:  # Studio có addon ai.byok, chưa gán tài khoản Claude: khoá API của chủ Studio (secret store)
                env[BYOK_SECRET] = key
            elif not test_machine_login():
                # không token, không khoá: `claude` sẽ rơi về đăng nhập sẵn của máy (Keychain) — từ chối, run failed account_required
                raise AccountRequired(ACCOUNT_REQUIRED_TEXT)
        if getattr(spec, "path_extra", None):  # vd poppler (`tools.poppler_path`): thêm CUỐI PATH — không che lệnh sẵn có
            from ..pdf_support import append_path

            append_path(env, list(spec.path_extra))

        cdir = getattr(spec, "claude_config_dir", None)
        if cdir:  # MCP nguồn claude dưới token: mcpServers + token MCP nằm trong thư mục cấu hình của tài khoản (thắng env_extra)
            env["CLAUDE_CONFIG_DIR"] = str(cdir)
        return with_loopback_no_proxy(env)  # env_extra của run có thể đặt proxy → vẫn giữ loopback đi thẳng

    def capabilities(self) -> dict[str, bool]:
        return {
            "steer": self.cfg.get("input_format") == "stream-json",  # A-02 xác nhận; RPC run.steer (M2)
            "approval": False,  # M1, A-01
            "fork": True,
            "resume": True,
            "json_schema": True,
            "budget": True,
        }

    def version(self) -> str | None:
        """Phiên bản CLI (stale-while-revalidate — xem `claude_version`). Trong event loop không chờ đo lại, trừ lần đầu tiên."""
        return claude_version(self.cfg.get("binary") or "claude", float(self.cfg.get("version_cache_s", 600)))

    async def aversion(self) -> str | None:
        """Như `version()` nhưng chưa từng đo → đo trong thread (không chặn event loop cả lần đầu)."""
        binary = self.cfg.get("binary") or "claude"
        with _version_lock:
            known = binary in _version_cache
        if known:
            return self.version()
        return await asyncio.to_thread(claude_version, binary, float(self.cfg.get("version_cache_s", 600)), block=True)

    async def auth_status(self) -> bool | None:
        """`claude auth status` (JSON `loggedIn`) với cùng env của tiến trình con. None khi không chạy được/không đọc được.
        Gộp lời gọi: kết quả dùng lại trong `AUTH_STATUS_COALESCE_S` (5 s), lời gọi đồng thời chờ chung một tiến trình (singleflight)."""
        env = self.env()
        if not env.get(OAUTH_TOKEN_SECRET) and not test_machine_login():
            return False  # chưa có tài khoản: không hỏi `claude` (nó sẽ báo đăng nhập Keychain của máy — hub không dùng)
        key = f"{self.cfg.get('binary') or 'claude'}\0{'token' if env.get(OAUTH_TOKEN_SECRET) else 'login'}"
        hit = _auth_status_cache.get(key)
        if hit is not None and time.monotonic() - hit[0] < AUTH_STATUS_COALESCE_S:
            return hit[1]

        async def run() -> bool | None:
            gen = _auth_gen[0]
            res = await self._auth_status_uncached(env)
            if gen == _auth_gen[0]:
                _auth_status_cache[key] = (time.monotonic(), res)
            return res

        return await _singleflight(_auth_status_flight, key, run)

    async def _auth_status_uncached(self, env: dict[str, str]) -> bool | None:
        argv = exec_argv([self.cfg.get("binary") or "claude", "auth", "status"])
        try:
            proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE, env=env, **no_window_kwargs())
        except OSError:
            return None
        try:
            out_b, _ = await asyncio.wait_for(proc.communicate(), float(self.cfg.get("auth_check_timeout_s", 30)))
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:  # pragma: no cover
                pass
            return None
        try:
            info = json.loads(out_b.decode("utf-8", "replace"))
        except (json.JSONDecodeError, ValueError):
            return None
        if not isinstance(info, dict) or "loggedIn" not in info:
            return None
        return bool(info["loggedIn"])

    async def login_available(self, config_dir: Path | None = None) -> bool | None:
        """`claude auth status` KHÔNG có CLAUDE_CODE_OAUTH_TOKEN → True khi đã `/login` claude.ai (authMethod=claude.ai).
        `config_dir` (thư mục cấu hình riêng của tài khoản token) → kiểm phiên trong thư mục đó (CLAUDE_CONFIG_DIR).
        Cache `version_cache_s` (mặc định 600 s) theo (binary, thư mục); không chạy được/không đọc được → None, cache ngắn
        `AUTH_NONE_CACHE_S` (45 s) để N run song song không mỗi run spawn một lần. Lời gọi đồng thời cùng khoá chờ chung MỘT tiến trình
        (singleflight). Đăng nhập/đăng xuất → `clear_auth_caches()`."""
        if not config_dir and not test_machine_login():
            return False  # phiên claude.ai mặc định của máy (~/.claude) — hub không dùng; chỉ phiên của tài khoản token
        binary = self.cfg.get("binary") or "claude"
        key = _login_key(binary, config_dir)
        hit = _login_cache.get(key)
        if hit is not None:
            ttl = float(self.cfg.get("version_cache_s", 600)) if hit[1] is not None else AUTH_NONE_CACHE_S
            if time.monotonic() - hit[0] < ttl:
                return hit[1]

        async def run() -> bool | None:
            gen = _auth_gen[0]
            res = await self._login_available_uncached(binary, config_dir)
            if gen == _auth_gen[0]:
                _login_cache[key] = (time.monotonic(), res)
            return res

        return await _singleflight(_login_flight, key, run)

    async def _login_available_uncached(self, binary: str, config_dir: Path | None) -> bool | None:
        env = child_env(self.cfg)
        env.pop(OAUTH_TOKEN_SECRET, None)
        if config_dir:
            env["CLAUDE_CONFIG_DIR"] = str(config_dir)
        argv = exec_argv([binary, "auth", "status"])
        try:
            proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE, env=env, **no_window_kwargs())
        except OSError:
            return None
        try:
            out_b, _ = await asyncio.wait_for(proc.communicate(), float(self.cfg.get("auth_check_timeout_s", 30)))
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:  # pragma: no cover
                pass
            return None
        try:
            info = json.loads(out_b.decode("utf-8", "replace"))
        except (json.JSONDecodeError, ValueError):
            return None
        if not isinstance(info, dict) or "loggedIn" not in info:
            return None
        return bool(info.get("loggedIn")) and info.get("authMethod") == "claude.ai"

    async def oneshot(self, req: "OneShotRequest") -> "OneShotResult":
        import tempfile

        from .base import OneShotResult

        t0 = time.monotonic()
        out_b, err_b, rc = b"", b"", -1
        with tempfile.TemporaryDirectory(prefix="cfharness-oneshot-") as td:
            mcp_path, settings_path = os.path.join(td, "mcp.json"), os.path.join(td, "settings.json")
            with open(mcp_path, "w", encoding="utf-8") as f:
                f.write('{"mcpServers":{}}')
            with open(settings_path, "w", encoding="utf-8") as f:
                f.write(json.dumps(self.cfg.get("settings") or {"autoMemoryEnabled": False}))
            binary = str(self.cfg.get("binary") or "claude")
            # binary khác `claude` mặc định (judge/curator giả trong test) → không có phiên bản trong ma trận → không kiểm cờ
            version = await self.aversion() if binary == "claude" else None
            argv = exec_argv(oneshot_argv(req, self.cfg, mcp_path=mcp_path, settings_path=settings_path, cli_version=version))
            proc = None
            try:
                env = (provider_child_env(self.cfg, req.provider_env, secrets=self.secrets) if getattr(req, "provider", "cloud") == "ollama" else self.env())
                if getattr(req, "provider", "cloud") != "ollama" and not env.get(OAUTH_TOKEN_SECRET) and not test_machine_login():
                    raise AccountRequired(ACCOUNT_REQUIRED_TEXT)  # lượt một lần cloud không bao giờ dùng đăng nhập của máy
                proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                            stderr=asyncio.subprocess.PIPE, cwd=td, env=env, **no_window_kwargs())
                out_b, err_b = await asyncio.wait_for(proc.communicate(req.prompt.encode("utf-8")), req.timeout_s)
                rc = proc.returncode or 0
            except (asyncio.TimeoutError, OSError, ArgvError) as e:
                if proc is not None:
                    try:
                        proc.kill()
                    except Exception:  # best-effort: tiến trình đã thoát — lỗi gốc được trả trong OneShotResult
                        pass
                return OneShotResult(False, None, 0.0, int((time.monotonic() - t0) * 1000), f"lỗi gọi {binary}: {e!r}"[:300])
        data = parse_oneshot_output(out_b)
        # model local: total_cost_usd của CLI là giá giả (model lạ tính như Opus) → 0
        cost = 0.0 if getattr(req, "provider", "cloud") == "ollama" else float(data.get("total_cost_usd") or 0.0)
        res = data.get("structured_output")
        if not isinstance(res, dict) and isinstance(data.get("result"), str):
            try:
                res = json.loads(data["result"])
            except json.JSONDecodeError:
                res = None
        ok = rc == 0 and not data.get("is_error") and isinstance(res, dict)
        err = "" if ok else str(data.get("result") or err_b.decode("utf-8", "replace")[-300:] or f"exit {rc}")[:300]
        return OneShotResult(ok, res if ok else None, cost, int((time.monotonic() - t0) * 1000), err, data,
                             usage=oneshot_usage(data), provider=getattr(req, "provider", "cloud") or "cloud")

    async def start(self, spec: RunSpec) -> RunHandle:
        cli_version = await self.aversion()
        argv, stdin_bytes = build_argv(spec, self.cfg, cli_version)  # H-10: kiểm ma trận cờ theo phiên bản
        argv = exec_argv(argv)
        if IS_WINDOWS:
            check_cmdline_length(argv)
        env = self._run_env(spec)  # TRƯỚC khi mở file/spawn: env provider thiếu token → ArgvError, run failed, không spawn
        spec.cwd.mkdir(parents=True, exist_ok=True)
        spec.stderr_log_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_f = open(spec.stderr_log_path, "ab")
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(spec.cwd),
                stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr_f,
                env=env,
                # process group riêng → dừng cả tiến trình con (MCP stdio). Windows: spawn treo, gán Job Object rồi mới chạy
                **new_group_kwargs(suspended=IS_WINDOWS),
                limit=STREAM_LIMIT,
            )
        except OSError as e:
            stderr_f.close()
            raise RuntimeError_(f"không spawn được `{argv[0]}`: {e}") from e
        if IS_WINDOWS:
            try:
                JOBS.create(spec.run_id).adopt(proc.pid, resume=True)
            except OSError as e:  # không có job = không nhận ra hậu duệ của run → không cho chạy (fail-closed)
                proc.kill()
                stderr_f.close()
                raise RuntimeError_(f"không gán được Job Object cho `{argv[0]}`: {e}") from e
        stream_input = self.cfg.get("input_format", "text") == "stream-json"
        if stdin_bytes is not None and proc.stdin is not None:
            proc.stdin.write(stdin_bytes)
            await proc.stdin.drain()
            if not stream_input:
                proc.stdin.close()
        h = RunHandle(
            run_id=spec.run_id,
            spec=spec,
            adapter=make_adapter(spec),
            pid=proc.pid,
            argv_redacted=_redact_for_storage(argv, spec),
            cli_version=cli_version,
        )
        h.internal.update(proc=proc, stderr_f=stderr_f, stream_input=stream_input)
        return h

    def _stdin_open(self, handle: RunHandle) -> bool:
        proc = handle.internal.get("proc")
        return bool(handle.internal.get("stream_input")) and proc is not None and proc.stdin is not None and not proc.stdin.is_closing()

    def _close_stdin(self, handle: RunHandle) -> None:
        if self._stdin_open(handle):
            handle.internal["proc"].stdin.close()

    async def send(self, handle: RunHandle, user_message: str) -> None:
        """Gửi thêm tin user vào phiên đang chạy (steer, spike A-02). Chỉ khi input_format=stream-json."""
        if not self._stdin_open(handle):
            raise RuntimeError_("run không nhận thêm tin (stdin đã đóng hoặc input_format=text)")
        proc = handle.internal["proc"]
        # M2: tin chưa được CLI phát lại (steer.ack) → KHÔNG đóng stdin ở `result` kế tiếp, để CLI kịp chạy
        # tin đó (gửi sát/sau `result` thì CLI mở lượt mới, spike A-02 "twoturns"). Hết tin chờ → đóng như M0.
        handle.internal["steer_pending"] = int(handle.internal.get("steer_pending") or 0) + 1
        try:
            proc.stdin.write(user_message_line(user_message))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as e:
            handle.internal["steer_pending"] -= 1
            raise RuntimeError_(f"không gửi được tin vào stdin: {e}") from e

    def _close_if_no_ack(self, handle: RunHandle, replay_count: int) -> None:
        if handle.adapter.replay_count == replay_count and handle.internal.get("steer_pending"):
            handle.internal["steer_pending"] = 0
            self._close_stdin(handle)
            self._arm_exit_grace(handle)

    # ------------------------------------------------------------------ CLI không thoát sau `result`
    def _arm_exit_grace(self, handle: RunHandle) -> None:
        """Đã có `result` và stdin đã đóng: canh CLI thoát. CLI còn task nền thì không thoát → trước đây run giữ tới max_runtime_s rồi
        thành timed_out dù đã trả lời xong. Hạn chờ do `exit_wait_s` quyết ở MỖI nhịp canh (task nền mở/đóng, lượt mới)."""
        grace = _seconds(self.cfg, "exit_grace_s")
        if grace <= 0 or handle.internal.get("exit_grace_timer") is not None:
            return
        self._schedule_exit_check(handle, grace, grace)

    def _schedule_exit_check(self, handle: RunHandle, delay: float, grace: float) -> None:
        loop = asyncio.get_running_loop()
        handle.internal["exit_grace_timer"] = loop.call_later(delay, self._check_exit, handle, grace, loop.time() + delay)

    def _check_exit(self, handle: RunHandle, grace: float, due: float) -> None:
        handle.internal.pop("exit_grace_timer", None)
        proc = handle.internal.get("proc")
        if proc is None or proc.returncode is not None or handle.stop_requested:
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        last = float(handle.internal.get("last_line_at") or 0.0)
        if now - due > grace:  # máy ngủ (hoặc loop kẹt) giữa hai nhịp: khoảng đó không phải CLI im lặng, việc nền cũng đứng yên
            last = min(now, last + (now - due))
            handle.internal["last_line_at"] = last
        idle = now - last
        wait = exit_wait_s(handle.adapter, self.cfg)
        if wait is None or idle < wait:
            self._schedule_exit_check(handle, grace if wait is None else min(grace, wait - idle), grace)
            return
        why = "agent đã báo kết quả task" if handle.adapter.task_reported else "quá hạn chờ"
        log.warning("run %s: CLI không thoát %.0f s sau result (%d task nền, %s) — dừng tiến trình, giữ kết quả theo result",
                    handle.run_id, idle, len(handle.adapter.background), why)
        handle.internal["exit_grace_stopped"] = True
        # task nền riêng (KHÔNG trong control_tasks — events() huỷ chúng khi kết thúc, có thể cắt ngang bước dọn hậu duệ)
        track(loop.create_task(self.stop(handle, grace_s=5.0), name=f"run-exit-grace:{handle.run_id}"))

    async def events(self, handle: RunHandle) -> AsyncIterator[HubEvent]:
        proc: asyncio.subprocess.Process = handle.internal["proc"]
        raw = RawLog(handle.spec.raw_log_path)
        assert proc.stdout is not None
        loop = asyncio.get_running_loop()
        handle.internal["last_line_at"] = loop.time()
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:  # dòng vượt STREAM_LIMIT
                    yield make_event("raw.invalid", handle.spec.agent_id, {"line": "(dòng quá dài, bỏ qua)"}, run_id=handle.run_id)
                    continue
                if not line:
                    break
                raw.write(line)
                if b'"control_request"' in line:
                    self._on_control_request(handle, line)
                before = handle.adapter.result_count
                evs = handle.adapter.feed(line)
                if not evs or any(ev.type not in LIVENESS_EVENTS for ev in evs):
                    handle.internal["last_line_at"] = loop.time()
                for ev in evs:
                    if ev.type == "steer.ack" and handle.internal.get("steer_pending"):
                        handle.internal["steer_pending"] -= 1
                    yield ev
                if (
                    handle.adapter.result_count > before
                    and not handle.internal.get("keep_stdin_open")
                    and not handle.internal.get("steer_pending")
                ):
                    # M0: một lượt mỗi tiến trình — đóng stdin sau `result` để CLI thoát
                    # (M2: trừ khi còn tin steer chưa được phát lại — xem `send`)
                    self._close_stdin(handle)
                    self._arm_exit_grace(handle)
                elif handle.adapter.result_count > before and handle.internal.get("steer_pending"):
                    # phòng hờ: CLI không phát lại tin steer trong `steer_ack_grace_s` → đóng stdin như M0
                    asyncio.get_running_loop().call_later(
                        float(self.cfg.get("steer_ack_grace_s", 30)), self._close_if_no_ack, handle, handle.adapter.replay_count
                    )
            handle.exit_code = await proc.wait()
        finally:
            timer = handle.internal.pop("exit_grace_timer", None)
            if timer is not None:
                timer.cancel()
            for t in list(handle.internal.get("control_tasks") or ()):
                t.cancel()
            JOBS.finished(handle.run_id)
            handle.raw_log_final = raw.close()
            f = handle.internal.get("stderr_f")
            if f:
                f.close()
            handle.stderr_tail = _tail(handle.spec.stderr_log_path)

    # ------------------------------------------------------------------ control_request của CLI (2.1.303+)
    def _on_control_request(self, handle: RunHandle, line: bytes) -> None:
        """CLI hỏi qua stdout và CHỜ `control_response` trên stdin (không trả lời = lệnh treo, vd Bash ra mạng trong sandbox).
        Quyết định chạy nền (không chặn đọc stdout: heartbeat/tool khác vẫn chảy); mọi lỗi → deny (FAIL-CLOSED)."""
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(obj, dict) or obj.get("type") != "control_request" or not isinstance(obj.get("request_id"), str):
            return
        task = asyncio.get_running_loop().create_task(self._answer_control(handle, obj))
        tasks: set[asyncio.Task] = handle.internal.setdefault("control_tasks", set())
        track(task, tasks)  # L1: lỗi task → log

    async def _answer_control(self, handle: RunHandle, obj: dict[str, Any]) -> None:
        rid = obj["request_id"]
        req = obj.get("request") if isinstance(obj.get("request"), dict) else {}
        if req.get("subtype") != "can_use_tool":
            line = control_response_line(rid, None, error=f"cfharness: control_request '{req.get('subtype')}' không được hỗ trợ")
        else:
            decision: Any = None
            handler = handle.spec.control_handler
            timeout = float(self.cfg.get("control_request_timeout_s") or 1800)
            try:
                if handler is None:
                    raise RuntimeError_("run không có bộ xử lý control_request")
                decision = await asyncio.wait_for(handler(req, rid), timeout)
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                decision = _deny(f"[cfharness] No decision within {int(timeout)}s, so this was denied.")
            except Exception as e:  # noqa: BLE001 — fail-closed
                log.warning("control_request %s lỗi: %r", rid, e)
                decision = _deny("[cfharness] The hub could not evaluate this request, so it was denied (fail-closed).")
            if not isinstance(decision, dict) or decision.get("behavior") not in ("allow", "deny"):
                decision = _deny("[cfharness] Invalid decision, so this was denied (fail-closed).")
            if decision["behavior"] == "allow":
                inp = req.get("input") if isinstance(req.get("input"), dict) else {}
                upd = decision.get("updatedInput")
                decision = {"behavior": "allow", "updatedInput": upd if isinstance(upd, dict) else inp}
            else:
                decision = _deny(str(decision.get("message") or "[cfharness] denied"))
            line = control_response_line(rid, decision)
        if not self._stdin_open(handle):
            log.warning("không trả lời được control_request %s: stdin đã đóng", rid)
            return
        proc = handle.internal["proc"]
        try:
            proc.stdin.write(line)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as e:
            log.warning("không ghi được control_response %s: %r", rid, e)

    def _signal(self, handle: RunHandle, sig: int) -> bool:
        proc = handle.internal.get("proc")
        if proc is None or proc.returncode is not None:
            return False
        if IS_WINDOWS:
            # SIGINT/SIGTERM → CTRL_BREAK cho process group; SIGKILL → TerminateJobObject (cả hậu duệ, như killpg)
            if sig == SIGKILL:
                job = JOBS.get(handle.run_id)
                return job.terminate() if job is not None else kill_tree(proc.pid)
            return interrupt_group(proc.pid)
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return False
        except PermissionError:
            proc.send_signal(sig)
        return True

    async def interrupt(self, handle: RunHandle) -> None:
        """Ngắt lượt hiện tại. stream-json: `control_request interrupt` qua stdin (tiến trình sống, spike A-03);
        ngược lại SIGINT."""
        if self._stdin_open(handle):
            proc = handle.internal["proc"]
            try:
                proc.stdin.write(control_interrupt_line("int-" + uuid.uuid4().hex[:8]))
                await proc.stdin.drain()
                return
            except (BrokenPipeError, ConnectionResetError):
                pass
        self._signal(handle, signal.SIGINT)

    async def stop(self, handle: RunHandle, grace_s: float = 10.0) -> None:
        """Dừng run (FR-RT-07, theo spike A-03): stream-json → control interrupt + đóng stdin, chờ thoát;
        rồi SIGINT → chờ grace → SIGTERM → chờ 5 s → SIGKILL, cho cả process group."""
        handle.stop_requested = True
        proc: asyncio.subprocess.Process | None = handle.internal.get("proc")
        if proc is None:
            return
        if self._stdin_open(handle):
            await self.interrupt(handle)
            self._close_stdin(handle)
            try:
                await asyncio.wait_for(proc.wait(), timeout=min(grace_s, 5.0))
            except asyncio.TimeoutError:
                pass
        for sig, wait_s in ((signal.SIGINT, grace_s), (signal.SIGTERM, 5.0), (SIGKILL, 5.0)):
            if not self._signal(handle, sig):
                break
            try:
                await asyncio.wait_for(proc.wait(), timeout=wait_s)
                break
            except asyncio.TimeoutError:
                continue
        # dọn tiến trình con còn sót trong group (Windows: trong Job Object của run)
        if IS_WINDOWS:
            job = JOBS.get(handle.run_id)
            if job is not None:
                job.terminate()
            return
        try:
            os.killpg(proc.pid, SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass



def _redact_for_storage(argv: list[str], spec: RunSpec) -> list[str]:
    out = redact_argv(argv)
    # không lưu nguyên prompt/system prompt dài trong argv (đã có ở bảng runs / hash)
    for i, a in enumerate(out):
        if i > 0 and out[i - 1] in ("--append-system-prompt", "--system-prompt"):  # (-file: chỉ là đường dẫn, giữ nguyên)
            out[i] = f"<system-prompt {len(a)} chars>"
        elif a == spec.prompt and len(a) > 200:
            out[i] = a[:200] + "…"
    return out


def _tail(path, n: int = 4000) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
