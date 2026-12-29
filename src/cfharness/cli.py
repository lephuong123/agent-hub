"""CLI `cfharness` (FR-UI-08, bộ lệnh M0).

Mọi lệnh có `--json`. Mã thoát: 0 ok · 1 lỗi người dùng · 2 lỗi hệ thống · 3 bị chặn (ESTOP/ngân sách/auth).
CLI là client của daemon (writer duy nhất của DB); nếu daemon chưa chạy, CLI tự khởi động nó.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from rich.text import Text

from . import __version__
from .config import parse_value
from .errors import exit_code_for
from .oscompat import exec_argv, no_window_kwargs
from .paths import HubPaths
from .rpc import DaemonUnavailable, RpcClient, RpcError
from .termsafe import clean
from .ui import theme as th
from .ui import views as V

EXIT_OK, EXIT_USER, EXIT_SYS, EXIT_BLOCKED = 0, 1, 2, 3


# ============================================================================ helpers
class Ctx:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.paths = HubPaths.resolve(getattr(args, "home", None))
        self.json = bool(getattr(args, "json", False))
        self._client: RpcClient | None = None

    def client(self, autostart: bool = True) -> RpcClient:
        if self._client is None:
            c = RpcClient(self.paths.socket, timeout=120)
            try:
                c.call("hub.ping")
            except DaemonUnavailable:
                if not autostart:
                    raise
                from .daemon import spawn_background

                pid = spawn_background(self.paths)
                eprint(f"(đã khởi động daemon nền, pid {pid})")
            self._client = c
        return self._client

    def call(self, method: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        return self.client().call(method, params or {}, **kw)

    # ---------------------------------------------------------------- giao diện (ui/theme.py, docs/dev-notes/cli-design.md)
    @property
    def mode(self) -> Any:
        if not hasattr(self, "_mode"):
            from .ui.theme import detect

            self._mode = detect(sys.stdout)
        return self._mode

    @property
    def styled(self) -> bool:
        """TTY (hoặc FORCE_COLOR) và không --json → in bằng rich; còn lại in chuỗi văn bản cũ (ổn định cho pipe/test)."""
        return not self.json and self.mode.styled

    def console(self) -> Any:
        if not hasattr(self, "_console"):
            from .ui.theme import console

            self._console = console(sys.stdout, self.mode)
        return self._console

    @property
    def width(self) -> int:
        return int(self.console().width)

    def show(self, renderable: Any) -> None:
        self.console().print(renderable, overflow="fold")  # đường dẫn dài gập theo ký tự, không xuống dòng giữa "cwd" và giá trị

    def out(self, data: Any, text: str | None = None, view: Any = None) -> None:
        """`--json` → JSON (byte không đổi) · TTY + `view` → màn rich (`view` là renderable hoặc hàm không đối số) · còn lại → `text`."""
        if self.json:
            print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        elif view is not None and self.styled:
            self.show(view() if callable(view) else view)
        elif text is not None:
            print(text)


def eprint(*a: Any) -> None:
    print(*a, file=sys.stderr)


def _split_list(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    out: list[str] = []
    for v in values:
        out.extend(x.strip() for x in v.split(",") if x.strip())
    return out


def _fmt_usd(v: Any) -> str:
    return "-" if v is None else f"${float(v):.4f}"


def _table(rows: list[list[Any]], headers: list[str]) -> str:
    cols = [headers] + [[("" if c is None else str(c)) for c in r] for r in rows]
    widths = [max(len(r[i]) for r in cols) for i in range(len(headers))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in cols]
    lines.insert(1, "  ".join("-" * w for w in widths))
    return "\n".join(lines)


# ============================================================================ daemon
def cmd_daemon(ctx: Ctx) -> int:
    a = ctx.args
    if a.action == "run":
        from .daemon import run_foreground

        os.environ["CFHARNESS_HOME"] = str(ctx.paths.home)  # dịch vụ tự khởi động truyền --home; tiến trình con cần env như spawn_background
        run_foreground(ctx.paths)
        return EXIT_OK
    if a.action in ("install-service", "uninstall-service"):
        return _daemon_service(ctx)
    client = RpcClient(ctx.paths.socket, timeout=10)
    if a.action == "start":
        try:
            st = client.call("hub.ping")
            ctx.out({"running": True, "pid": st.get("pid")}, f"daemon đã chạy (pid {st.get('pid')})",
                    lambda: th.success(f"daemon đã chạy sẵn (pid {st.get('pid')}) — xem: `cfharness daemon status`", ctx.mode))
            return EXIT_OK
        except DaemonUnavailable:
            pass
        if getattr(a, "wait_supervisor", None):  # cập nhật dưới launchd: launchd tự chạy lại daemon — chờ, chỉ tự bật khi hết giờ
            from .daemon import wait_supervised

            pid = wait_supervised(ctx.paths, float(a.wait_supervisor))
            if pid is not None:
                ctx.out({"running": True, "pid": pid, "supervisor": "launchd"}, f"daemon đã chạy lại dưới launchd (pid {pid})")
                return EXIT_OK
            eprint(f"launchd chưa chạy lại daemon sau {a.wait_supervisor:g} s — tự khởi động")
        if a.foreground:
            from .daemon import run_foreground

            run_foreground(ctx.paths)
            return EXIT_OK
        from .daemon import spawn_background

        pid = spawn_background(ctx.paths)
        ctx.out({"running": True, "pid": pid, "socket": str(ctx.paths.socket)}, f"daemon đã khởi động (pid {pid}, socket {ctx.paths.socket})",
                lambda: V.daemon_started(pid, str(ctx.paths.socket), ctx.mode))
        return EXIT_OK
    if a.action == "stop":
        try:
            client.call("hub.shutdown")
        except DaemonUnavailable:
            ctx.out({"running": False}, "daemon không chạy", lambda: th.empty("daemon không chạy — không có gì để dừng"))
            return EXIT_OK
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and ctx.paths.socket.exists():
            time.sleep(0.1)
        if ctx.paths.socket.exists() and ctx.paths.pidfile.exists():
            try:
                os.kill(int(ctx.paths.pidfile.read_text()), signal.SIGTERM)  # Windows: SIGTERM = TerminateProcess
            except (OSError, ValueError):
                pass
        ctx.out({"running": False}, "daemon đã dừng", lambda: th.success("daemon đã dừng", ctx.mode))
        return EXIT_OK
    if a.action == "logs":
        return _daemon_logs(ctx)
    if a.action == "dump-stacks":
        return _daemon_dump_stacks(ctx)
    if a.action == "status":
        try:
            st = client.call("hub.status")
        except DaemonUnavailable:
            auto = _autostart_status(ctx)
            ctx.out({"daemon_running": False, "home": str(ctx.paths.home), "autostart": auto},
                    f"daemon không chạy (HUB_HOME={ctx.paths.home})" + (f"\n{auto['text']}" if auto else ""),
                    lambda: V.daemon_down(str(ctx.paths.home), auto, ctx.mode))
            return EXIT_USER
        es = st["estop"]
        parked = f" ({st['parked']} chờ lệnh nền)" if st.get("parked") else ""
        text = (
            f"daemon đang chạy · v{st['version']} · HUB_HOME={st['home']}\n"
            f"epoch {st['epoch']} · seq {st['last_seq']} · runtime={st['runtime']}\n"
            f"run: {st['running']} đang chạy{parked} / {st['queued']} chờ (giới hạn {st['max_concurrent_runs'] or 'không'}) · agent: {st['agents']}\n"
            f"chi phí hôm nay: {_fmt_usd(st['cost_today_usd'])}\n"
            f"ESTOP: {'BẬT — ' + str(es.get('reason') or '') if es.get('on') else 'tắt'}"
        )
        if st.get("migrated_to"):  # chuyển nhà (hub_freeze.py)
            from .hub_freeze import banner

            text += "\nĐÓNG BĂNG: " + banner(st["migrated_to"])
        if st.get("auth_block"):
            text += "\nCẢNH BÁO: claude chưa đăng nhập — spawn bị chặn (chạy `claude auth login` rồi `cfharness doctor`)"
        try:  # H-10: kiểm phiên bản lúc daemon khởi động + cảnh báo raw.unknown
            compat = client.call("hub.compat")
        except Exception:  # best-effort: daemon cũ có thể chưa có hub.compat
            compat = None
        if compat:
            st["compat"] = compat
            text += _compat_text(compat)
        auto = _autostart_status(ctx)
        if auto:
            st["autostart"] = auto
            text += f"\n{auto['text']}"
        ctx.out({**st, "daemon_running": True}, text, lambda: V.daemon_status(st, ctx.mode, width=ctx.width))
        return EXIT_OK
    return EXIT_USER


def _autostart_status(ctx: Ctx) -> dict[str, Any] | None:
    """Trạng thái dịch vụ tự khởi động cho `daemon status` — không bao giờ làm hỏng lệnh status."""
    try:
        from .systems.autostart import Autostart, status_text

        st = Autostart(ctx.paths).status()
        return {**st, "text": status_text(st)}
    except Exception:  # best-effort: trạng thái tự khởi động chỉ để hiển thị
        return None


def _daemon_service(ctx: Ctx) -> int:
    """`daemon install-service|uninstall-service [--dry-run]`: tự khởi động daemon khi đăng nhập (systems/autostart.py)."""
    from .systems.autostart import Autostart

    a = ctx.args
    au = Autostart(ctx.paths)
    r = au.install(dry_run=a.dry_run) if a.action == "install-service" else au.uninstall(dry_run=a.dry_run)
    if ctx.json:
        ctx.out(r)
        return EXIT_OK
    verb = "cài" if a.action == "install-service" else "gỡ"
    head = f"[thử — không thay đổi gì] sẽ {verb}" if a.dry_run else (f"đã {verb}" if r["changed"] else "không đổi")
    print(f"{head}: tự khởi động daemon ({r['method']}: {r['name']})")
    for x in r["actions"]:
        print(f"  - {x}")
    if a.action == "install-service":
        print(f"  lệnh: {' '.join(r['argv'])}")
    for n in r["notes"]:
        print(f"  ! {n}")
    return EXIT_OK


def _compat_text(compat: dict[str, Any]) -> str:
    out = ""
    cli = compat.get("cli") or {}
    if cli.get("status") == "untested":
        out += f"\nCẢNH BÁO (vàng): claude CLI {cli.get('version')} chưa có trong ma trận đã kiểm ({', '.join(cli.get('tested') or [])})"
    elif cli.get("status") == "missing":
        out += "\nCẢNH BÁO: không chạy được `claude --version` (cfharness doctor)"
    ur = compat.get("unknown_rate") or {}
    if ur.get("alert"):
        out += f"\nCẢNH BÁO (ĐỎ): {ur.get('unknown')}/{ur.get('total')} event không nhận dạng được trong 1 giờ ({ur.get('rate', 0) * 100:.1f}%) — cân nhắc `cfharness estop on`"
    return out


def _daemon_dump_stacks(ctx: Ctx) -> int:
    """L1: SIGUSR1 → faulthandler của daemon ghi stack mọi thread vào `logs/faults.log` (bắt daemon treo, không dừng daemon)."""
    sig = getattr(signal, "SIGUSR1", None)
    if sig is None:
        print("lỗi: dump-stacks chỉ có trên macOS/Linux", file=sys.stderr)
        return EXIT_USER
    try:
        pid = int(ctx.paths.pidfile.read_text().strip())
        os.kill(pid, sig)
    except (OSError, ValueError):
        print("lỗi: daemon không chạy", file=sys.stderr)
        return EXIT_USER
    f = ctx.paths.logs_dir / "faults.log"
    ctx.out({"pid": pid, "file": str(f)}, f"đã yêu cầu daemon (pid {pid}) ghi stack vào {f}")
    return EXIT_OK


def _daemon_logs(ctx: Ctx) -> int:
    """`daemon logs` (FR-UI-08): N dòng cuối của log có cấu trúc `logs/hub.log` (+ `daemon.out`); lọc --run/--agent."""
    a = ctx.args
    n = int(getattr(a, "lines", None) or 50)
    files = [ctx.paths.logs_dir / "hub.log", ctx.paths.logs_dir / "daemon.out"]
    lines: list[str] = []
    for f in files:
        if not f.exists():
            continue
        try:
            data = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for ln in data:
            if a.run and a.run not in ln:
                continue
            if a.agent and a.agent not in ln:
                continue
            lines.append(ln if f.name == "hub.log" else f"[daemon.out] {ln}")
    lines = lines[-n:]
    if ctx.json:
        out = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                out.append({"raw": ln})
        ctx.out(out)
    else:
        print("\n".join(lines) if lines else f"(chưa có log trong {ctx.paths.logs_dir})")
    return EXIT_OK


# ============================================================================ doctor
class _NoAccount(Exception):
    """`doctor`: hub chưa có tài khoản Claude đang dùng (không kiểm đăng nhập của máy)."""


def cmd_doctor(ctx: Ctx) -> int:
    if ctx.args.agent == "multi":  # `cfharness doctor multi` — kiểm đa instance (chỉ đọc, không cần daemon); "multi" ∈ RESERVED_IDS
        from .doctor_multi import cmd_doctor_multi

        return cmd_doctor_multi(ctx)
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, level: str = "error") -> None:
        checks.append({"check": name, "ok": ok, "detail": detail, "level": "ok" if ok else level})

    from .config import HubConfig

    cfg = HubConfig(ctx.paths.config).data
    ccfg = cfg["runtime"]["claude"]
    binary = ccfg.get("binary") or "claude"
    path = shutil.which(binary)
    add("claude trong PATH", bool(path), path or f"không tìm thấy `{binary}`")
    if path:
        from .runtime.claude_cli import claude_version

        v = claude_version(binary, 0)
        tested = ccfg.get("tested_versions") or []
        add("phiên bản claude", bool(v) and v in tested, f"{v} (đã kiểm: {', '.join(tested)})" + ("" if v in tested else " — phiên bản chưa kiểm"), "warning")
        try:
            from .runtime.claude_cli import child_env, oauth_token
            from .secrets import SecretStore

            # cùng env với tiến trình claude của daemon (env_strip + CLAUDE_CODE_OAUTH_TOKEN từ secret store nếu có)
            tok = oauth_token(SecretStore(ctx.paths.home / "secrets", env_fallback=False))
            if not tok:  # hub không dùng đăng nhập sẵn của máy (bỏ 2026-12-20) → không hỏi `claude auth status` của cấu hình mặc định
                raise _NoAccount
            r = subprocess.run(exec_argv([binary, "auth", "status"]), capture_output=True, encoding="utf-8", errors="replace", timeout=30,
                               env=child_env(ccfg, oauth_token=tok), **no_window_kwargs())
            try:
                info = json.loads(r.stdout)
                logged = bool(info.get("loggedIn", r.returncode == 0))
                detail = ", ".join(f"{k}={info[k]}" for k in ("loggedIn", "authMethod", "subscriptionType") if k in info)
            except (json.JSONDecodeError, AttributeError):
                logged = r.returncode == 0
                detail = (r.stdout or r.stderr).strip()[:200] or f"exit {r.returncode}"
            add("đăng nhập claude", logged, detail)
            auth_ok = logged
        except _NoAccount:
            add("đăng nhập claude", False, "chưa có tài khoản Claude đang dùng — hub không dùng đăng nhập sẵn của máy; thêm tài khoản: "
                "`cfharness account login <tên>` rồi `cfharness account use <id>`")
            auth_ok = False
        except (OSError, subprocess.TimeoutExpired) as e:
            add("đăng nhập claude", False, str(e))
            auth_ok = False
    else:
        auth_ok = False
    from .guard.runtime import SANDBOX_UNAVAILABLE_NOTE, sandbox_supported

    if not sandbox_supported():
        add("sandbox OS cho Bash", False, SANDBOX_UNAVAILABLE_NOTE, "warning")
    from .manager.sandbox_gate import doctor_note

    note = doctor_note(cfg)
    if note:
        add("khung điều phối viên (hermes) không sandbox", note[0], note[1], "warning")
    from .prompt import SYSTEM_PROMPT_WARN_CHARS, latest_prompts, size_summary

    sp_limit = int(ccfg.get("system_prompt_warn_chars") or SYSTEM_PROMPT_WARN_CHARS)
    sp_all = latest_prompts(ctx.paths.home)
    sp_big = [(aid, t) for aid, t in sp_all if len(t) > sp_limit]
    for aid, t in sp_big:
        add(f"system prompt {aid}", False, f"{size_summary(t)} (ngưỡng {sp_limit}: runtime.claude.system_prompt_warn_chars)", "warning")
    if sp_all and not sp_big:
        aid, t = max(sp_all, key=lambda x: len(x[1]))
        add("cỡ system prompt", True, f"lớn nhất {aid}: {len(t)}/{sp_limit} ký tự")
    add("HUB_HOME ghi được", os.access(ctx.paths.home, os.W_OK) if ctx.paths.home.exists() else os.access(ctx.paths.home.parent, os.W_OK), str(ctx.paths.home))
    client = RpcClient(ctx.paths.socket, timeout=10)
    daemon_up = True
    try:
        client.call("hub.ping")
        add("daemon", True, f"đang chạy ({ctx.paths.socket})")
    except DaemonUnavailable:
        daemon_up = False
        add("daemon", False, "không chạy (`cfharness daemon start`)", "warning")
    if daemon_up and auth_ok:
        try:
            client.call("auth.reset")
        except Exception:  # best-effort: reset token phụ trợ cho doctor
            pass
    if ctx.args.agent:
        if not daemon_up:
            add(f"agent {ctx.args.agent}", False, "cần daemon chạy để kiểm agent", "warning")
        else:
            try:
                ag = client.call("agent.get", {"id": ctx.args.agent})
                from .agents import AgentConfig

                AgentConfig(id=ag["id"], **{k: ag[k] for k in ("name", "role", "description", "model", "effort", "fallback_model", "tool_policy", "limits", "workspace_default") if ag.get(k) is not None})
                add(f"cấu hình agent {ag['id']}", True, f"model={ag['model']} rev={ag['config_revision']}")
                if ag.get("plugins"):
                    from .plugins import PluginError, resolve as _resolve_plugins

                    try:
                        found = _resolve_plugins(list(ag["plugins"]))
                        add("plugin", True, ", ".join(f"{x.name} ({x.path})" for x in found))
                    except PluginError as e:
                        add("plugin", False, str(e))
                json.dumps(cfg["runtime"]["claude"].get("settings") or {})
                add("settings.json hub sinh", isinstance(cfg["runtime"]["claude"].get("settings") or {}, dict), "hợp lệ")
            except RpcError as e:
                add(f"agent {ctx.args.agent}", False, e.message)
    if daemon_up:
        try:
            compat = client.call("hub.compat") or {}
            ur = compat.get("unknown_rate") or {}
            if ur:
                add("tỉ lệ event lạ (raw.unknown, 1 giờ)", not ur.get("alert"), f"{ur.get('unknown', 0)}/{ur.get('total', 0)} ({(ur.get('rate') or 0) * 100:.1f}%)", "error")
        except Exception:  # best-effort: kiểm compat trong doctor là phụ
            pass
    try:  # runtime codex/grok theo agent — chỉ kiểm khi CLI đã cài (runtime/doctor.py)
        from .runtime.doctor import runtime_checks

        for name, ok, detail, level in runtime_checks(cfg):
            add(name, ok, detail, level)
    except Exception as e:  # noqa: BLE001 — kiểm phụ không làm hỏng doctor
        add("runtime codex/grok", False, f"không kiểm được: {e}", "warning")
    bad = [c for c in checks if c["level"] == "error"]
    text = "\n".join(f"{'✓' if c['ok'] else ('!' if c['level'] == 'warning' else '✗')} {c['check']}: {c['detail']}" for c in checks)
    ctx.out({"ok": not bad, "checks": checks}, text, lambda: V.doctor(checks, ctx.mode, home=str(ctx.paths.home), width=ctx.width))
    return EXIT_OK if not bad else EXIT_SYS


# ============================================================================ agent
def _agent_payload(a: argparse.Namespace, *, creating: bool) -> dict[str, Any]:
    d: dict[str, Any] = {}
    for src, dst in (("name", "name"), ("role", "role"), ("description", "description"), ("model", "model"), ("effort", "effort"), ("fallback_model", "fallback_model"), ("workspace", "workspace_default")):
        v = getattr(a, src, None)
        if v is not None:
            d[dst] = v
    tp: dict[str, Any] = {}
    if a.permission_mode is not None:
        tp["permission_mode"] = a.permission_mode
    if getattr(a, "browser", None) is not None:
        tp["browser"] = None if a.browser == "default" else a.browser
    if getattr(a, "web_domains", None) is not None:  # "any" = bỏ giới hạn, "none" = chặn mọi WebFetch
        w = a.web_domains.strip()
        if not w.strip(", "):  # chuỗi rỗng dễ là gõ nhầm → không âm thầm chặn hết; chặn hết phải ghi rõ 'none'
            raise ValueError("--web-domains rỗng: dùng 'none' để chặn mọi WebFetch, 'any' để bỏ giới hạn")
        tp["web_allow_domains"] = None if w == "any" else [] if w == "none" else _split_list([w])
    if getattr(a, "connectors", None) is not None:  # "none" = tắt
        names = [x.strip() for x in a.connectors.split(",") if x.strip()]
        tp["connectors"] = [] if names in ([], ["none"]) else (None if names == ["auto"] else names)
    for src, dst in (("allowed_tools", "allowed_tools"), ("disallowed_tools", "disallowed_tools"), ("tools", "tools")):
        v = _split_list(getattr(a, src, None))
        if v is not None:
            tp[dst] = v
    if tp:
        d["tool_policy"] = tp
    if getattr(a, "mcp", None):
        eprint("lưu ý: --mcp đã bỏ — mọi agent dùng mọi MCP của tài khoản Claude (`cfharness mcp list`); bỏ qua cờ này")
    if getattr(a, "runtime", None) is not None:
        d["runtime"] = a.runtime
    if getattr(a, "provider", None) is not None:
        d["provider"] = None if a.provider == "default" else a.provider
    if getattr(a, "data_policy", None) is not None:
        d["data_policy"] = None if a.data_policy == "none" else a.data_policy
    if getattr(a, "plugin", None) is not None:  # "none" = bỏ hết plugin
        d["plugins"] = [] if [x.strip() for x in a.plugin] == ["none"] else _split_list(a.plugin)
    lim: dict[str, Any] = {}
    for src, dst in (("budget_per_run", "max_budget_usd_per_run"), ("budget_per_day", "budget_usd_per_day"), ("max_concurrent", "max_concurrent_runs"), ("max_runtime", "max_runtime_s")):
        v = getattr(a, src, None)
        if v is not None:
            lim[dst] = v
    if lim:
        d["limits"] = lim
    for kv in getattr(a, "set", None) or []:
        if "=" not in kv:
            raise ValueError(f"--set cần dạng khoá=giá_trị: {kv}")
        k, v = kv.split("=", 1)
        parts = k.split(".")
        cur = d
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = parse_value(v)
    return d


def _read_soul(a: argparse.Namespace) -> str | None:
    if getattr(a, "soul_file", None):
        return Path(a.soul_file).expanduser().read_text(encoding="utf-8")
    return None


def _web_domains_text(tp: dict[str, Any]) -> str:
    d = tp.get("web_allow_domains")
    return "(không giới hạn)" if d is None else ",".join(d) or "(rỗng — chặn mọi WebFetch)"


def _agent_text(ag: dict[str, Any]) -> str:
    tp = ag.get("tool_policy") or {}
    lim = ag.get("limits") or {}
    lines = [
        f"{ag['id']} — {ag['name']}" + (f"  [ĐÃ XOÁ MỀM, thùng rác: {ag.get('trash_path')}]" if ag.get("deleted_at") else ""),
        f"  role: {ag.get('role') or '-'}",
        f"  description: {ag.get('description') or '-'}",
        f"  status: {ag['status']}  current_run: {ag.get('current_run_id') or '-'}  revision: {ag['config_revision']}",
        f"  model: {ag.get('model')}  effort: {ag.get('effort') or '-'}  fallback: {ag.get('fallback_model') or '-'}",
        f"  permission_mode: {tp.get('permission_mode') or '(mặc định)'}  allowed: {','.join(tp.get('allowed_tools') or []) or '-'}  disallowed: {','.join(tp.get('disallowed_tools') or []) or '-'}",
        f"  browser: {tp.get('browser') or '(mặc định hub: runtime.claude.chrome.default_mode)'}  (Claude in Chrome: chrome|auto — docs/dev-notes/chrome.md)",
        f"  web_allow_domains: {_web_domains_text(tp)}",
        "  mcp: mọi MCP của tài khoản Claude đang dùng (cfharness mcp list)",
        f"  connector claude.ai: {','.join(tp.get('connectors') or []) or '-'}"
        + ("  (run dùng phiên claude.ai + cấu hình user ~/.claude; cần guard bật)" if tp.get("connectors") else ""),
        f"  plugins: {', '.join(ag.get('plugins') or []) or '-'}",
        f"  limits: {json.dumps(lim, ensure_ascii=False)}",
        f"  workspace: {ag.get('workspace_default') or '(scratch theo run)'}",
        *([f"  cảnh báo: {ag['workspace_warning']}"] if ag.get("workspace_warning") else []),
        f"  home: {ag['home_path']}",
        f"  skills: {', '.join(ag.get('skills') or []) or '-'}  memory: {ag.get('memory_chars', 0)} ký tự",
        f"  chi phí hôm nay: {_fmt_usd(ag.get('cost_today_usd'))}",
    ]
    if ag.get("recent_runs"):
        lines.append("  run gần nhất:")
        for r in ag["recent_runs"]:
            lines.append(f"    {r['id']}  {r['status']:<15} {_fmt_usd(r.get('cost_usd'))}  {r['queued_at']}  rev {r.get('agent_config_revision')}")
    return "\n".join(lines)


def cmd_agent(ctx: Ctx) -> int:
    a = ctx.args
    act = a.action
    if act == "create":
        payload = _agent_payload(a, creating=True)
        payload["id"] = a.id
        payload.setdefault("name", a.id)
        if getattr(a, "template", None):  # M2 (FR-AG-07): cờ của lệnh ghi đè giá trị template
            payload.pop("id")
            ag = ctx.call("agent.create_from_template", {"id": a.id, "template": a.template, "overrides": payload, "soul": _read_soul(a)})
            ctx.out(ag, f"đã tạo agent {ag['id']} từ template {a.template} (home {ag['home_path']})", lambda: V.agent_created(ag, ctx.mode, template=a.template))
            return EXIT_OK
        ag = ctx.call("agent.create", {"config": payload, "soul": _read_soul(a)})
        ctx.out(ag, f"đã tạo agent {ag['id']} (home {ag['home_path']})", lambda: V.agent_created(ag, ctx.mode))
    elif act == "list":
        rows = ctx.call("agent.list", {"archived": a.archived})
        if getattr(a, "status", None):  # FR-AG-02: lọc theo trạng thái
            rows = [r for r in rows if r["status"] == a.status or (a.status == "archived" and r.get("archived_at"))]
        if getattr(a, "team", None):  # FR-AG-02: lọc theo team
            members = {m["agent_id"] for m in (ctx.call("team.get", {"id": a.team}).get("members") or [])}
            rows = [r for r in rows if r["id"] in members]
        ctx.out(
            rows,
            _table(
                [[r["id"], r["name"], r.get("role"), r["status"] + (" (xoá)" if r.get("deleted_at") else ""), r.get("model"), r.get("current_run_id") or "-", r.get("last_tool") or "-", _fmt_usd(r.get("cost_today_usd")), r["config_revision"]] for r in rows],
                ["ID", "NAME", "ROLE", "STATUS", "MODEL", "RUN", "LAST TOOL", "$ HÔM NAY", "REV"],
            )
            if rows
            else "(chưa có agent)",
            lambda: V.agent_list(rows, ctx.mode, width=ctx.width),
        )
    elif act == "show":
        ag = ctx.call("agent.get", {"id": a.id})
        if a.soul:
            ctx.out(ag, ag.get("soul") or "", lambda: th.data(ag.get("soul") or ""))
        else:
            ctx.out(ag, _agent_text(ag), lambda: V.agent_show(ag, ctx.mode, width=ctx.width))
    elif act == "edit":
        changes = _agent_payload(a, creating=False)
        soul = _read_soul(a)
        if not changes and soul is None:
            eprint("không có thay đổi nào (dùng --model, --role, --set khoá=giá_trị, --soul-file …)")
            return EXIT_USER
        lower = False
        if "data_policy" in changes and changes["data_policy"] is None:
            # plan-local-models PR5: hạ mức riêng tư chỉ qua privacy.lower (người, xác nhận) — nhãn cũ giữ nguyên
            changes.pop("data_policy")
            cur = ctx.call("agent.get", {"id": a.id})
            if cur.get("data_policy"):  # agent không local_only → không có gì để gỡ (không phát privacy.lowered suông)
                if not sys.stdin.isatty():
                    eprint(f"gỡ local_only cần xác nhận trên terminal — chạy `cfharness privacy lower --agent {a.id}` (hoặc thêm --yes ở lệnh đó)")
                    return EXIT_USER
                try:
                    ok = input(f"Gỡ local_only của {a.id} (dữ liệu cũ vẫn giữ nhãn)? Gõ lại '{a.id}': ").strip() == a.id
                except EOFError:
                    ok = False
                if not ok:
                    eprint("đã huỷ gỡ local_only")
                    return EXIT_USER
                lower = True
            if not changes and soul is None:
                if lower:
                    ctx.call("privacy.lower", {"agent": a.id, "confirm": a.id})
                ag = ctx.call("agent.get", {"id": a.id})
                ctx.out(ag, f"đã gỡ local_only của agent {a.id} (nhãn cũ giữ nguyên)" if lower else f"agent {a.id} không mang local_only — không đổi gì")
                return 0
        # sửa cấu hình TRƯỚC, gỡ local_only SAU: sửa lỗi (kiểm hợp lệ, workspace…) thì agent vẫn giữ local_only (review #256)
        ag = ctx.call("agent.update", {"id": a.id, "changes": changes, "soul": soul})
        if lower:
            ctx.call("privacy.lower", {"agent": a.id, "confirm": a.id})
        ctx.out(ag, f"đã sửa agent {ag['id']} → revision {ag['config_revision']}" + (" · đã gỡ local_only" if lower else ""),
                lambda: th.success(f"đã sửa agent {ag['id']} → revision {ag['config_revision']} · lịch sử: `cfharness agent revisions {ag['id']}`", ctx.mode))
    elif act in ("rm", "archive"):
        ag = ctx.call("agent.delete" if act == "rm" else "agent.archive", {"id": a.id, "detach_teams": bool(a.detach_teams)})
        det = ag.get("detached_teams") or []
        extra = f"; đã gỡ khỏi team: {', '.join(t['team_id'] for t in det)}" if det else ""
        ctx.out(ag, f"đã xoá mềm agent {a.id} → {ag.get('trash_path')}{extra} (khôi phục: cfharness agent restore {a.id})",
                lambda: th.success(f"đã xoá mềm agent {a.id}{extra} · khôi phục: `cfharness agent restore {a.id}`", ctx.mode))
    elif act == "revert":
        ag = ctx.call("agent.revert", {"id": a.id, "to": a.to})
        note = " (revision đích không lưu SOUL — SOUL giữ nguyên)" if ag.get("soul_in_snapshot") is False else ""
        ctx.out(ag, f"agent {a.id}: revert về nội dung revision {a.to} → revision mới {ag['config_revision']}{note}")
    elif act == "restore":
        ag = ctx.call("agent.restore", {"id": a.id})
        ctx.out(ag, f"đã khôi phục agent {a.id}", lambda: th.success(f"đã khôi phục agent {a.id}", ctx.mode))
    elif act in ("pause", "resume"):
        ag = ctx.call(f"agent.{act}", {"id": a.id})
        ctx.out(ag, f"agent {a.id}: {ag['status']}", lambda: Text.assemble(Text(f"agent {a.id}: ", style=th.HEAD), th.badge("agent", ag["status"], ctx.mode)))
    elif act == "revisions":
        revs = ctx.call("agent.revisions", {"id": a.id})
        ctx.out(revs, "\n".join(f"rev {r['revision']}  {r['actor']}  {r['created_at']}  model={r['config_snapshot'].get('model')}" for r in revs))
    return EXIT_OK


# ============================================================================ run
def render_event(ev: dict[str, Any], state: dict[str, Any]) -> str | None:
    t = ev["type"]
    p = ev.get("payload") or {}
    indent = "    " if ev.get("subagent_id") else ""
    if t == "run.queued":
        return f"⧗ run {ev['run_id']} đã vào hàng đợi (agent {ev['agent_id']}, ngân sách {_fmt_usd(p.get('max_budget_usd'))})"
    if t == "run.started":
        mcp = ",".join(s["name"] for s in p.get("mcp_servers") or []) or "-"
        return f"▶ {ev['agent_id']} · {p.get('model')} · session {str(p.get('session_id'))[:8]} · cwd {p.get('cwd')} · mcp {mcp} · CLI {p.get('claude_code_version')}"
    if t == "message.complete":
        return indent + (p.get("text") or "").rstrip()
    if t == "tool.start":
        state[p.get("tool_id")] = p.get("name")
        return f"{indent}┊ {p.get('name')}({p.get('args_preview') or ''})"
    if t == "tool.complete":
        mark = "✗" if p.get("is_error") else "✓"
        prev = (p.get("result_preview") or "").splitlines()
        first = prev[0][:100] if prev else ""
        more = f" (+{len(prev) - 1} dòng)" if len(prev) > 1 else ""
        return f"{indent}  {mark} {p.get('name')} {p.get('duration_s')}s  {first}{more}"
    if t == "approval.open":  # M1-B
        return f"◐ GIỮ CHỜ DUYỆT {p.get('request_id')}: {p.get('preview')} — {p.get('reason')}\n  duyệt: cfharness approve {p.get('request_id')} · từ chối: cfharness deny {p.get('request_id')}"
    if t == "approval.resolved":
        return f"◑ {p.get('request_id')}: {p.get('decision')} bởi {p.get('by')} ({p.get('channel')}, chờ {p.get('wait_s')}s)"
    if t == "run.waiting_human":
        return f"⏸ waiting_human — chờ người duyệt {p.get('approval_id')} (tiến trình đã dừng, giữ khoá thư mục). Khi duyệt, hub tự resume ở run mới."
    if t == "guard.blocked":
        return f"⛔ guard chặn: {p.get('detail')}"
    if t == "isolation.violation":
        return f"⚠ vi phạm cô lập: {p.get('kind')} {p.get('name')}"
    if t in ("run.completed", "run.failed", "run.cancelled", "run.interrupted") and ev.get("source") == "hub":
        u = p.get("usage") or {}
        toks = sum(int(u.get(k, 0) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"))
        dur = f"{(p.get('duration_ms') or 0) / 1000:.1f}s" if p.get("duration_ms") else "-"
        line = f"■ {p.get('outcome')} · {_fmt_usd(p.get('cost_usd'))} · {dur} · {toks} token · turns {p.get('num_turns') or '-'}"
        if p.get("error") and p.get("outcome") != "completed":
            line += f"\n  lỗi: {str(p['error'])[:400]}"
        return line
    if t == "error":
        return f"! {p.get('message')}"
    if t == "cli.version_warning":
        return f"! claude CLI {p.get('version')} chưa có trong ma trận đã kiểm ({', '.join(p.get('matrix') or [])})"
    return None


def follow_run(ctx: Ctx, run_id: str, since_seq: int | None, epoch: str | None) -> dict[str, Any] | None:
    state: dict[str, Any] = {}
    last: dict[str, Any] | None = None
    params: dict[str, Any] = {"run_id": run_id, "until_run_end": True, "level": "summary"}
    if since_seq is not None:
        params["since_seq"] = since_seq
        params["epoch"] = epoch
    else:
        params["since_seq"] = 0
    for msg in ctx.client().subscribe(params):
        if "subscribed" in msg or "end" in msg:
            continue
        if ctx.json:
            print(json.dumps(msg, ensure_ascii=False), flush=True)
        elif ctx.styled:
            row = V.event_line(msg, state, ctx.mode)
            if row is not None:
                ctx.show(row)
        else:
            line = render_event(msg, state)
            if line:
                print(clean(line), flush=True)  # chữ của agent là DỮ LIỆU: bỏ ANSI/OSC/bidi kể cả khi pipe
        if msg["type"] in ("run.completed", "run.failed", "run.cancelled", "run.interrupted") and msg.get("source") == "hub":
            last = msg
    return last


def cmd_run(ctx: Ctx) -> int:
    a = ctx.args
    if getattr(a, "continue_from", None):
        # FR-UI-08: `run <agent> "<prompt>" --continue <run>` = `run continue <run> "<prompt>"` (tiếp tục session của run đó)
        prev = ctx.call("run.get", {"id": a.continue_from})
        if prev.get("agent_id") != a.agent:
            raise ValueError(f"run {a.continue_from} thuộc agent '{prev.get('agent_id')}', không phải '{a.agent}'")
        run = ctx.call("run.continue", {"id": a.continue_from, "prompt": a.prompt, "budget_usd": a.budget})
    else:
        run = None
    params: dict[str, Any] = {"agent": a.agent, "prompt": a.prompt}
    if a.cwd:
        params["cwd"] = a.cwd if a.cwd.startswith("filehub:") else str(Path(a.cwd).expanduser().resolve())  # filehub:<tên>[/<con>] — daemon giải
    if a.budget is not None:
        params["budget_usd"] = a.budget
    if a.model:
        params["model"] = a.model
    if getattr(a, "provider", None):
        params["provider"] = a.provider
    if run is None:
        run = ctx.call("run.start", params)
    if not a.follow:
        ctx.out(run, run["id"], lambda: V.run_queued(run, ctx.mode))
        return EXIT_OK
    if ctx.styled:
        ctx.show(V.run_started(run, ctx.mode))
    elif not ctx.json:
        eprint(f"run {run['id']} (session {run['session_id']})")
    follow_run(ctx, run["id"], run.get("seq_before"), run.get("epoch"))
    final = ctx.call("run.get", {"id": run["id"]})
    if ctx.json:
        print(json.dumps({"run": final}, ensure_ascii=False, default=str))
    elif ctx.styled:
        ctx.show(th.hint(f"chi tiết: `cfharness runs show {final.get('id')}`", ctx.mode))
    oc = final.get("outcome")
    return EXIT_OK if oc == "completed" else (EXIT_BLOCKED if oc == "budget_exceeded" else EXIT_USER)


def cmd_runs(ctx: Ctx) -> int:
    a = ctx.args
    if a.action == "list":
        rows = ctx.call("run.list", {"agent": a.agent, "status": a.status, "limit": a.limit})
        ctx.out(
            rows,
            _table(
                [[r["id"], r["agent_id"], r["status"], r.get("model") or "-", _fmt_usd(r.get("cost_usd")), f"{(r.get('duration_ms') or 0) / 1000:.1f}s" if r.get("duration_ms") else "-", r["queued_at"], (r.get("prompt") or "")[:40].replace("\n", " ")] for r in rows],
                ["RUN", "AGENT", "STATUS", "MODEL", "COST", "DUR", "QUEUED", "PROMPT"],
            )
            if rows
            else "(chưa có run)",
            lambda: V.runs_list(rows, ctx.mode, width=ctx.width),
        )
    elif a.action == "show":
        r = ctx.call("run.get", {"id": a.id, "events": a.events})
        if ctx.json:
            ctx.out(r)
        elif ctx.styled:
            ctx.show(V.run_show(r, ctx.mode, width=ctx.width))
        else:
            keys = ["id", "agent_id", "status", "outcome", "session_id", "model", "cli_version", "agent_config_revision", "cwd", "max_budget_usd", "cost_usd", "cost_basis", "duration_ms", "num_turns", "queued_at", "started_at", "ended_at", "pid", "system_prompt_hash", "raw_log_path", "stderr_log_path", "isolation_violations", "error", "summary"]
            print("\n".join(f"{k:>22}: {r.get(k)}" for k in keys))
            print(f"{'argv':>22}: {' '.join(r.get('argv_redacted') or [])}")
            if a.events:
                for e in r.get("events") or []:
                    print(f"  #{e['seq']:<5} {e['ts']}  {e['type']:<20} {json.dumps(e['payload'], ensure_ascii=False)[:120]}")
    elif a.action == "stop":
        r = ctx.call("run.stop", {"id": a.id})
        ctx.out(r, f"đã gửi lệnh dừng run {r['id']}", lambda: th.success(f"đã gửi lệnh dừng run {r['id']}", ctx.mode))
    elif a.action == "logs":
        r = ctx.call("run.logs", {"id": a.id})
        ctx.out(r, (r.get("stderr") or "(stderr rỗng)") + (f"\nlỗi: {r['error']}" if r.get("error") else "") + f"\nstdout thô: {r.get('raw_log_path')}")
    elif a.action == "follow":
        r = ctx.call("run.get", {"id": a.id})
        follow_run(ctx, r["id"], 0, None)
    return EXIT_OK


# ============================================================================ estop / config
def cmd_estop(ctx: Ctx) -> int:
    a = ctx.args
    if a.action == "status":
        st = ctx.call("estop.get")
    else:
        st = ctx.call("estop.set", {"on": a.action == "on", "reason": getattr(a, "reason", None), "stop_running": getattr(a, "stop_running", False), "team": getattr(a, "team", None)})
    ctx.out(st, f"ESTOP: {'BẬT' if st.get('on') else 'tắt'}" + (f" — {st.get('reason')}" if st.get("reason") else "") + (" (đã gửi dừng mọi run)" if st.get("stop_running") else ""),
            lambda: V.estop(st, ctx.mode, team=getattr(a, "team", None)))
    return EXIT_OK


def cmd_config(ctx: Ctx) -> int:
    a = ctx.args
    if a.action == "get":
        v = ctx.call("config.get", {"key": a.key})
        if ctx.json:
            print(json.dumps(v, ensure_ascii=False, indent=2))
        elif ctx.styled:
            ctx.show(V.config_value(a.key, v, ctx.mode, width=ctx.width))
        elif isinstance(v, (dict, list)):
            print(json.dumps(v, ensure_ascii=False, indent=2))
        else:
            print(v)
    else:
        r = ctx.call("config.set", {"key": a.key, "value": parse_value(a.value)})
        ctx.out(r, f"{a.key} = {json.dumps(r[a.key], ensure_ascii=False)}",
                lambda: V.config_set(a.key, r[a.key], ctx.mode))
    return EXIT_OK


# ============================================================================ parser
def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="xuất JSON")
    common.add_argument("--home", default=argparse.SUPPRESS, help="HUB_HOME (mặc định $CFHARNESS_HOME hoặc ~/.cfharness)")

    p = argparse.ArgumentParser(prog="cfharness", description="cfharness — điều phối đội agent chạy trên `claude` CLI", parents=[common])
    p.add_argument("--version", action="version", version=f"cfharness {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("daemon", help="quản lý daemon", parents=[common])
    d.add_argument("action", choices=["start", "stop", "status", "run", "logs", "dump-stacks", "install-service", "uninstall-service"],
                   help="install-service/uninstall-service: tự khởi động daemon khi đăng nhập (Windows Task Scheduler, macOS LaunchAgent, Linux systemd --user); "
                        "dump-stacks: ghi stack mọi thread của daemon vào logs/faults.log (macOS/Linux)")
    d.add_argument("--foreground", action="store_true", help="chạy daemon ở tiền cảnh")
    d.add_argument("--wait-supervisor", type=float, default=None, help=argparse.SUPPRESS)  # bộ cập nhật: chờ launchd chạy lại daemon
    d.add_argument("--dry-run", action="store_true", help="install-service/uninstall-service: chỉ in kế hoạch, không thay đổi gì")
    d.add_argument("--lines", "-n", type=int, default=50, help="logs: số dòng cuối")
    d.add_argument("--run", help="logs: chỉ dòng có run_id này")
    d.add_argument("--agent", help="logs: chỉ dòng có agent_id này")
    d.set_defaults(fn=cmd_daemon)

    doc = sub.add_parser("doctor", help="kiểm sức khoẻ (không gọi model)", parents=[common])
    doc.add_argument("agent", nargs="?", help="id agent cần kiểm, hoặc `multi` = kiểm sẵn sàng chạy nhiều hub trên một máy")
    doc.set_defaults(fn=cmd_doctor)

    ag = sub.add_parser("agent", help="quản lý agent", parents=[common])
    asub = ag.add_subparsers(dest="action", required=True)

    def agent_fields(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--name")
        sp.add_argument("--role")
        sp.add_argument("--description")
        sp.add_argument("--runtime", choices=["claude", "codex", "grok", "gemini"],
                        help="runtime chạy agent: claude (mặc định), codex (gói ChatGPT — `codex login`), grok (Grok Build — `grok login`), "
                             "gemini (Gemini CLI — tắt mặc định, người bật runtime.gemini.enabled)")
        sp.add_argument("--model", help="claude: opus|sonnet|haiku|fable hoặc id 'claude-…'; codex/grok: id model của nhà cung cấp hoặc 'default'")
        sp.add_argument("--provider", choices=["cloud", "ollama", "default"],
                        help="provider model (runtime claude): cloud = tài khoản Claude, ollama = model local (runtime.ollama), "
                             "default = theo runtime.default_provider. Cú pháp tắt: --model ollama/<tag>")
        sp.add_argument("--data-policy", choices=["local_only", "none"],
                        help="local_only = không bao giờ chạy trên provider cloud (nội dung không rời máy); none = gỡ")
        sp.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
        sp.add_argument("--fallback-model")
        sp.add_argument("--permission-mode", choices=["acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan", "default"])
        sp.add_argument("--allowed-tools", action="append", help="lặp lại hoặc phân tách bằng dấu phẩy")
        sp.add_argument("--disallowed-tools", action="append")
        sp.add_argument("--tools", action="append", help="danh sách tool built-in được dùng (--tools '' = không tool nào)")
        sp.add_argument("--web-domains", help="allowlist domain WebFetch, phân tách dấu phẩy (vd docs.python.org,*.github.io); "
                        "'any' = không giới hạn, 'none' = chặn mọi WebFetch")
        sp.add_argument("--mcp", action="append", help=argparse.SUPPRESS)  # đã bỏ (PR7): mọi agent dùng mọi MCP của tài khoản — cờ cũ bị bỏ qua
        sp.add_argument("--connectors", help="connector claude.ai cho agent, phân cách dấu phẩy (vd \"Atlassian,Slack\"); 'none' = tắt hẳn, 'auto' = theo "
                        "connectors.auto của hub. "
                        "Bật = run dùng phiên claude.ai + cấu hình user ~/.claude; cần guard bật")
        sp.add_argument("--plugin", action="append", help="plugin Claude Code nạp cho run (tên@marketplace đã `claude plugin install`, "
                        "hoặc đường dẫn tuyệt đối); lặp lại hoặc phân tách dấu phẩy; 'none' = bỏ hết")
        sp.add_argument("--browser", choices=["chrome", "playwright", "auto", "none", "default"],
                        help="trình duyệt: chrome = Claude in Chrome (Chrome THẬT của bạn, bỏ Playwright), auto = Chrome trước rồi Playwright, "
                             "playwright/none = không --chrome, default = theo runtime.claude.chrome.default_mode của hub (mặc định auto)")
        sp.add_argument("--budget-per-run", type=float)
        sp.add_argument("--budget-per-day", type=float)
        sp.add_argument("--max-concurrent", type=int)
        sp.add_argument("--max-runtime", type=int, help="giây")
        sp.add_argument("--workspace", help="thư mục làm việc mặc định (mặc định: scratch theo run)")
        sp.add_argument("--soul-file", help="file SOUL.md (persona, tiếng Anh)")
        sp.add_argument("--set", action="append", metavar="KHOÁ=GIÁ_TRỊ", help="đặt trường bất kỳ, vd limits.max_runtime_s=600")

    c = asub.add_parser("create", help="tạo agent", parents=[common])
    c.add_argument("id")
    c.add_argument("--template", "--from-template", dest="template", help="tạo từ template: researcher|coder|reviewer|ops (cfharness template list)")
    agent_fields(c)
    lst = asub.add_parser("list", help="liệt kê agent", parents=[common])
    lst.add_argument("--archived", action="store_true", help="kể cả agent đã xoá mềm")
    lst.add_argument("--team", help="chỉ agent là thành viên team này")
    lst.add_argument("--status", choices=["idle", "working", "waiting", "paused", "error", "disabled", "archived"], help="lọc theo trạng thái")
    sh = asub.add_parser("show", help="xem agent", parents=[common])
    sh.add_argument("id")
    sh.add_argument("--soul", action="store_true", help="chỉ in SOUL.md")
    e = asub.add_parser("edit", help="sửa agent (tăng revision)", parents=[common])
    e.add_argument("id")
    agent_fields(e)
    for name, hlp in (("rm", "xoá mềm (chuyển vào thùng rác)"), ("archive", "= rm: archive + chuyển vào thùng rác (khôi phục bằng restore)"),
                      ("restore", "khôi phục agent đã xoá mềm"), ("pause", "tạm dừng nhận việc mới"), ("resume", "tiếp tục nhận việc"), ("revisions", "lịch sử revision")):
        x = asub.add_parser(name, help=hlp, parents=[common])
        x.add_argument("id")
        if name in ("rm", "archive"):
            x.add_argument("--detach-teams", action="store_true", help="gỡ agent khỏi mọi team trước khi xoá (mặc định: từ chối nếu còn là thành viên)")
    rv = asub.add_parser("revert", help="tạo revision mới có nội dung bằng revision N (FR-AG-03)", parents=[common])
    rv.add_argument("id")
    rv.add_argument("--to", type=int, required=True, metavar="N", help="số revision đích (xem `agent revisions <id>`)")
    ag.set_defaults(fn=cmd_agent)

    r = sub.add_parser("run", help='chạy ad-hoc: cfharness run <agent> "<prompt>"', parents=[common])
    r.add_argument("agent")
    r.add_argument("prompt")
    rmode = r.add_mutually_exclusive_group()
    rmode.add_argument("--follow", "-f", "--wait", action="store_true", dest="follow", help="theo dõi stream tới khi xong")
    rmode.add_argument("--detach", "-d", action="store_false", dest="follow", help="trả run id ngay (mặc định)")
    r.add_argument("--continue", dest="continue_from", metavar="RUN", help="tiếp tục session của run này (= run continue <run> \"<prompt>\")")
    r.add_argument("--cwd", help="thư mục làm việc (mặc định: workspace của agent hoặc scratch)")
    r.add_argument("--budget", type=float, help="ngân sách USD cho run (--max-budget-usd)")
    r.add_argument("--model", help="ghi đè model cho run này (ollama/<tag> = model local)")
    r.add_argument("--provider", choices=["cloud", "ollama"], help="provider model cho run này (session đã có giữ provider của nó)")
    r.set_defaults(fn=cmd_run)

    rs = sub.add_parser("runs", help="xem/điều khiển run", parents=[common])
    rsub = rs.add_subparsers(dest="action", required=True)
    rl = rsub.add_parser("list", parents=[common])
    rl.add_argument("--agent")
    rl.add_argument("--status")
    rl.add_argument("--limit", type=int, default=20)
    rsh = rsub.add_parser("show", parents=[common])
    rsh.add_argument("id")
    rsh.add_argument("--events", action="store_true")
    for name in ("stop", "logs", "follow"):
        x = rsub.add_parser(name, parents=[common])
        x.add_argument("id")
    rs.set_defaults(fn=cmd_runs)

    es = sub.add_parser("estop", help="dừng khẩn cấp toàn hub", parents=[common])
    esub = es.add_subparsers(dest="action", required=True)
    on = esub.add_parser("on", parents=[common])
    on.add_argument("--reason")
    on.add_argument("--stop-running", action="store_true", help="gửi dừng mọi run đang chạy")
    on.add_argument("--team", help="M3: chỉ ESTOP team này (FR-TK-10)")
    off = esub.add_parser("off", parents=[common])
    off.add_argument("--team", help="M3: tắt ESTOP của team này")
    esub.add_parser("status", parents=[common])
    es.set_defaults(fn=cmd_estop)

    cf = sub.add_parser("config", help="đọc/ghi cấu hình hub", parents=[common])
    csub = cf.add_subparsers(dest="action", required=True)
    g = csub.add_parser("get", parents=[common])
    g.add_argument("key", nargs="?")
    s = csub.add_parser("set", parents=[common])
    s.add_argument("key")
    s.add_argument("value", help="giá trị đọc như YAML: 4, true, null, [a, b]")
    cf.set_defaults(fn=cmd_config)

    # M1 luồng A: mcp (serve/snippet/token/registry), secret, audit, feedback
    from .mcp_server.cli import add_parsers as _add_integration_parsers

    _add_integration_parsers(sub, common)

    # M1 luồng B: approvals/approve/deny, guard, notify, run continue, agent purge
    from .guard.cli import add_parsers as _add_safety_parsers

    _add_safety_parsers(sub, common)

    # M2: top, attach, steer/run steer, takeover, template
    from .tui.cli import add_parsers as _add_tui_parsers

    _add_tui_parsers(sub, common)

    # M3: team, task, run revert|diff, report, cost, agent clone|export|import
    from .dispatch.cli import add_parsers as _add_m3_parsers

    _add_m3_parsers(sub, common)

    # M4-B: golden, eval, digest (+ `learn digest`), curator, regression
    from .learning_ops.cli import add_parsers as _add_m4b_parsers

    _add_m4b_parsers(sub, common)

    # M4-A: learn (signal/review/proposal/ledger/rollback/policy/cache), knowledge (memory/skill/pin)
    from .learning.cli import add_parsers as _add_m4a_parsers

    _add_m4a_parsers(sub, common)

    # skill manager của người: cfharness skill ls|show|add|edit|import|rm|restore|pin|unpin|promote (learning/skill_cli.py)
    from .learning.skill_cli import add_parsers as _add_skill_parsers

    _add_skill_parsers(sub, common)

    # M5-B: curation, report kpi|overhead, telemetry
    from .curation.cli import add_parsers as _add_m5b_parsers

    _add_m5b_parsers(sub, common)

    # hardening CLI (H-08, H-11): stop, trash, hook + alias (`cli_surface.rewrite_argv`)
    from .cli_surface import add_parsers as _add_surface_parsers

    _add_surface_parsers(sub, common)

    # WEB: cfharness web (giao diện trình duyệt, chỉ localhost — web/cli.py)
    from .web.cli import add_parsers as _add_web_parsers

    _add_web_parsers(sub, common)

    # M7 MGR-CORE: cfharness manager set|get|chat|tick|conversations|history (manager/cli.py)
    from .manager.cli import add_parsers as _add_manager_parsers

    _add_manager_parsers(sub, common)

    # UX: cfharness questions [list|show|escalate|cancel], cfharness answer <id> (questions/cli.py)
    from .questions.cli import add_parsers as _add_question_parsers

    _add_question_parsers(sub, common)

    # Thư mục chung Không gian số: cfharness filehub setup|login|status|add|remove|pause|resume (filehub/cli.py)
    from .filehub.cli import add_parsers as _add_filehub_parsers

    _add_filehub_parsers(sub, common)

    # Hệ thống ngoài hub: cfharness system scan|list|show|add|rm|lock|unlock|pause|resume|restart (systems/cli.py)
    from .systems.cli import add_parsers as _add_system_parsers

    _add_system_parsers(sub, common)

    # Lịch chạy tự động: cfharness schedule add|list|show|pause|resume|rm|run-now|edit|preview (schedules/cli.py)
    from .schedules.cli import add_parsers as _add_schedule_parsers

    _add_schedule_parsers(sub, common)

    # Tài khoản Claude: cfharness account list|add|login|use|rename|rm|check (accounts/cli.py)
    from .accounts.cli import add_parsers as _add_account_parsers

    _add_account_parsers(sub, common)

    # đổi tên cfharness: home status|migrate (home_migrate.py)
    from .home_migrate import add_parsers as _add_home_parsers

    _add_home_parsers(sub, common)

    # v17: cfharness search "từ khoá" | --around ID | --read RUN | --browse (session_search.py, FTS5)
    from .session_search import add_parsers as _add_search_parsers

    _add_search_parsers(sub, common)

    # cập nhật cfharness lên bản phát hành mới nhất: cfharness update [--check] (update_cli.py, updater.py)
    from .update_cli import add_parsers as _add_update_parsers

    _add_update_parsers(sub, common)

    # sao lưu / khôi phục HUB_HOME: cfharness backup create|list|verify|restore (backup_cli.py, backup.py)
    from .backup_cli import add_parsers as _add_backup_parsers

    _add_backup_parsers(sub, common)

    # log hệ thống: cfharness logs level … (logs_rpc.py) — chỉ người
    from .logs_rpc import add_parsers as _add_logs_parsers

    _add_logs_parsers(sub, common)

    # model local (Ollama): cfharness provider status|test|enable|disable|set (provider_rpc.py, plan-local-models PR6) — chỉ người
    from .provider_rpc import add_parsers as _add_provider_parsers

    _add_provider_parsers(sub, common)

    # riêng tư local_only: cfharness privacy status|raise|lower|declassify|reset-knowledge (privacy_rpc.py, PR5) — chỉ người
    from .privacy_rpc import add_parsers as _add_privacy_parsers

    _add_privacy_parsers(sub, common)

    # Studio qua cổng đăng nhập: cfharness studio status|members-sync|entitlements-sync|sessions-revoke (studio/rpc.py, S2) — quản trị máy
    from .studio.rpc import add_parsers as _add_studio_parsers

    _add_studio_parsers(sub, common)

    # chuyển đổi Office dùng chung của máy: cfharness office serve|status|install-agent (office/) — chỉ người
    from .office.cli import add_parsers as _add_office_parsers

    _add_office_parsers(sub, common)

    # đo hiệu năng: cfharness perf (perf.py) — chỉ người
    from .perf import add_parsers as _add_perf_parsers

    _add_perf_parsers(sub, common)

    # gói chẩn đoán đã che secret: cfharness support bundle|list (support_cli.py, support_bundle.py, L7) — chỉ người
    from .support_cli import add_parsers as _add_support_parsers

    _add_support_parsers(sub, common)

    # xuất / nhập toàn bộ hub sang máy khác: cfharness hub export|import (hub_transfer_cli.py, hub_transfer.py)
    from .hub_transfer_cli import add_parsers as _add_hub_transfer_parsers

    _add_hub_transfer_parsers(sub, common)

    # node_modules dùng chung theo lockfile + slot lệnh nặng: cfharness deps …, cfharness slot … (deps_cli.py) — chạy cục bộ, không cần daemon
    from .deps_cli import add_parsers as _add_deps_parsers

    _add_deps_parsers(sub, common)

    # worktree của task do hub tạo: cfharness worktree list|clean [--dry-run] (worktree_cli.py, housekeeping.py) — chỉ người
    from .worktree_cli import add_parsers as _add_worktree_parsers

    _add_worktree_parsers(sub, common)

    # tổng quan máy nhiều người dùng: cfharness admin overview (admin_cli.py, admin_overview.py)
    from .admin_cli import add_parsers as _add_admin_parsers

    _add_admin_parsers(sub, common)

    # Super Admin Console: cfharness admind serve|status|install, cfharness superadmin init|recover|call|serve (admind/cli.py)
    from .admind.cli import add_parsers as _add_admind_parsers

    _add_admind_parsers(sub, common)

    # Hệ cổng đăng nhập + Studio: cfharness realm init|show|admin-create (realm/cli.py) — chỉ root / user dịch vụ của hệ thấy
    from .realm.cli import add_parsers as _add_realm_parsers

    _add_realm_parsers(sub, common)

    # Cổng đăng nhập của hệ: cfharness portal serve|settings|secret (portal/cli.py) — chỉ root / user dịch vụ của hệ thấy
    from .portal.cli import add_parsers as _add_portal_parsers

    _add_portal_parsers(sub, common)

    # tự kiểm bảo mật với claude thật trên hub tạm: cfharness selftest [--live|--dry-run] (selftest.py)
    from .selftest import add_parsers as _add_selftest_parsers

    _add_selftest_parsers(sub, common)
    return p


def _top_commands(parser: argparse.ArgumentParser) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for act in parser._actions:  # noqa: SLF001 - argparse không có API công khai
        if isinstance(act, argparse._SubParsersAction):  # noqa: SLF001
            out += [(ch.dest, ch.help or "") for ch in act._choices_actions if ch.help != argparse.SUPPRESS]  # noqa: SLF001
    return out


def report_error(message: str, *, code: int | None = None, data: Any = None, label: str = "lỗi", fix: str | None = None) -> None:
    """Lỗi ra stderr. stderr là TTY → khối có màu + `Cách sửa`; không thì giữ đúng dòng cũ `lỗi: …` (script/test grep)."""
    fields = (data or {}).get("fields") if isinstance(data, dict) else None
    mode = th.detect(sys.stderr)
    if not mode.styled:
        eprint(f"{label}: {message}")
        for f in fields or []:
            eprint(f"  - {f['field']}: {f['error']}")
        return
    hint = fix if fix is not None else th.fix_for(code, message, data)
    details = [(str(f.get("field")), str(f.get("error"))) for f in fields or [] if isinstance(f, dict)]
    th.console(sys.stderr, mode).print(th.error(message, mode, fix=hint, details=details, label=label[:1].upper() + label[1:]))


def main(argv: list[str] | None = None) -> int:
    th.remember_encodings()  # code page gốc (trước khi ép UTF-8) quyết định ký hiệu unicode hay ASCII
    for stream in (sys.stdout, sys.stderr):  # Windows: console mặc định cp1252 không in được tiếng Việt
        if (getattr(stream, "encoding", "") or "").lower().replace("-", "") != "utf8" and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    parser = build_parser()
    from .dispatch.cli import rewrite_argv as _rewrite_m3
    from .guard.cli import rewrite_argv

    from .learning_ops.cli import rewrite_argv as _rewrite_m4b

    from .curation.cli import rewrite_argv as _rewrite_m5b

    from .cli_surface import rewrite_argv as _rewrite_surface

    raw = _rewrite_surface(sys.argv[1:] if argv is None else list(argv), parser)
    if not raw or raw in (["-h"], ["--help"]):  # tổng quan thân thiện thay cho lỗi "thiếu lệnh" / danh sách argparse dài
        mode = th.detect(sys.stdout)
        if mode.styled:
            con = th.console(sys.stdout, mode)
            con.print(V.overview(__version__, mode, commands=_top_commands(parser) if raw else None, width=con.width))
        elif raw:
            parser.print_help()
        else:
            print(V.plain_overview(__version__))
        return EXIT_OK
    args = parser.parse_args(_rewrite_m5b(_rewrite_m4b(_rewrite_m3(rewrite_argv(raw)))))
    ctx = Ctx(args)
    if getattr(args, "cmd", None) != "home":
        from .home_migrate import legacy_notice

        notice = legacy_notice(ctx.paths.home)
        if notice:
            eprint(notice)
    try:
        return int(args.fn(ctx) or 0)
    except RpcError as e:
        rid = getattr(e, "req_id", None)
        if ctx.json:
            err = {"code": e.code, "message": e.message, "data": e.data, **({"req_id": rid} if rid else {})}
            print(json.dumps({"error": err}, ensure_ascii=False, default=str))
        else:
            # L2: mã yêu cầu để tra log/audit (`hub.log` trường req_id) — chỉ là mã đối chiếu
            report_error(e.message + (f" (mã yêu cầu {rid})" if rid else ""), code=e.code, data=e.data)
        return exit_code_for(e.code)
    except DaemonUnavailable as e:
        report_error(str(e), fix=th.DAEMON_FIX)
        return EXIT_SYS
    except (ValueError, FileNotFoundError) as e:
        report_error(str(e))
        return EXIT_USER
    except KeyboardInterrupt:
        return 130
    except RuntimeError as e:
        report_error(str(e), label="lỗi hệ thống", fix="xem log daemon: `cfharness daemon logs -n 50`")
        return EXIT_SYS


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
