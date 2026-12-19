"""Lệnh CLI của luồng A: `cfharness mcp …`, `cfharness secret …`, `cfharness audit …`, `cfharness feedback …`.

Đăng ký từ `cli.build_parser` qua `add_parsers(sub, common)`. Mọi lệnh là client của daemon (RPC), trừ
`mcp serve` (tiến trình MCP mỏng), `mcp snippet`/`mcp token` (chỉ in cấu hình/đọc file token cục bộ).
KHÔNG sửa cấu hình Claude Code của người dùng — `mcp snippet` chỉ IN lệnh/JSON để người tự thêm.
MCP bên thứ ba do claude quản lý (plan-mcp-claude-native PR7): `mcp list` chỉ liệt kê; thêm/gỡ/đăng nhập bằng `claude mcp …`.
MCP tầng hub (§C, mcp_client/hub_layer.py): `mcp add|rm|enable|disable|hub-list|sync-accounts|login` (ghi = chỉ người). `mcp login <tên>
--account <id|default>` = popup đăng nhập OAuth của web trên terminal: in link, đọc URL chuyển hướng bằng getpass (không hiện, không vào argv).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Any

from ..config import MCP_HTTP_DEFAULT_PORT

EXIT_OK, EXIT_USER, EXIT_SYS = 0, 1, 2


def _eprint(*a: Any) -> None:
    print(*a, file=sys.stderr)


# ============================================================================ caller cho MCP server
class DaemonCaller:
    """Gọi RPC daemon; tự khởi động daemon nếu chưa chạy (FR-MS-01a). An toàn đa luồng (mỗi lần một socket)."""

    def __init__(self, paths: Any) -> None:
        from ..rpc import RpcClient

        self.paths = paths
        self.client = RpcClient(paths.socket, timeout=120, kind="mcp")
        self._lock = threading.Lock()
        self._started = False

    def __call__(self, method: str, params: dict[str, Any]) -> Any:
        from ..rpc import DaemonUnavailable, RpcClient
        from ..trace import outgoing

        params = outgoing(params)  # L2: một req_id cho lời gọi tool — lần thử lại sau khi tự khởi động daemon dùng CÙNG mã
        try:
            return RpcClient(self.paths.socket, timeout=120, kind="mcp").call(method, params)  # L3: token riêng của MCP server
        except DaemonUnavailable:
            with self._lock:
                if not self._started:
                    from ..daemon import spawn_background

                    spawn_background(self.paths)
                    self._started = True
            return RpcClient(self.paths.socket, timeout=120, kind="mcp").call(method, params)


# ============================================================================ mcp serve / snippet / token
def _cfharness_command() -> list[str]:
    exe = shutil.which("cfharness")
    if exe:
        return [str(Path(exe).resolve())]
    return [sys.executable, "-m", "cfharness"]


def _logs_settings(ctx: Any) -> dict[str, Any]:
    from ..logs import logs_settings

    return logs_settings(_config_get(ctx, "logs", {}))


def cmd_mcp_serve(ctx: Any) -> int:
    import logging

    a = ctx.args
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    for h in logging.getLogger().handlers:
        h.setLevel(logging.WARNING)  # stderr (claude hiển thị) giữ như cũ: chỉ WARNING trở lên
    from ..logs import setup_process_logging

    # L1: nhiều `mcp serve` chạy cùng lúc → một file chung `mcp.jsonl` (append, xoay lúc mở); không ghi được (sandbox…) → bỏ qua
    setup_process_logging(ctx.paths.logs_dir, "mcp", "mcp.jsonl", _logs_settings(ctx), shared=True)
    caller = DaemonCaller(ctx.paths)
    if a.http:
        from .http import serve_http

        port = int(a.port or _config_get(ctx, "mcp_server.http_port", MCP_HTTP_DEFAULT_PORT))
        from ..web.cli import _port_busy
        from ..web.security import is_loopback

        if is_loopback(a.host) and _port_busy(a.host, port):
            _eprint(f"lỗi: cổng {port} đang bận (web cfharness mặc định 8765, MCP mặc định {MCP_HTTP_DEFAULT_PORT}; hub khác trên máy?) — "
                    f"chọn cổng khác: cfharness mcp serve --http --port {port + 1} "
                    f"(hoặc cfharness config set mcp_server.http_port {port + 1})")
            return 1
        _eprint(f"cfharness MCP (Streamable HTTP) tại http://{a.host}:{port}/mcp — token: `cfharness mcp token`")
        serve_http(caller, ctx.paths, host=a.host, port=int(port))
        return EXIT_OK
    from .server import build_server

    build_server(caller, default_level="control", transport="stdio").run("stdio")
    return EXIT_OK


def _config_get(ctx: Any, key: str, default: Any) -> Any:
    from ..config import HubConfig

    try:
        return HubConfig(ctx.paths.config).get(key)
    except KeyError:
        return default


def cmd_mcp_snippet(ctx: Any) -> int:
    a = ctx.args
    name = a.name
    env = {}
    default_home = (Path.home() / ".cfharness").resolve()
    if ctx.paths.home != default_home:
        env["CFHARNESS_HOME"] = str(ctx.paths.home)
    if a.http:
        from .http import ensure_tokens

        port = a.port or _config_get(ctx, "mcp_server.http_port", MCP_HTTP_DEFAULT_PORT)
        tok = ensure_tokens(ctx.paths)["read" if a.read_only else "control"]
        url = f"http://127.0.0.1:{port}/mcp"
        entry: dict[str, Any] = {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {tok}"}}
        cli = f"claude mcp add --transport http --scope {a.scope} {name} {url} --header \"Authorization: Bearer {tok}\""
        note = f"Chạy server trước: cfharness mcp serve --http --port {port}"
    else:
        cmd = _cfharness_command()
        entry = {"type": "stdio", "command": cmd[0], "args": cmd[1:] + ["mcp", "serve"]}
        if env:
            entry["env"] = env
        env_flags = "".join(f" -e {k}={v}" for k, v in env.items())
        cli = f"claude mcp add --scope {a.scope}{env_flags} {name} -- {' '.join(cmd + ['mcp', 'serve'])}"
        note = "Claude Code tự spawn `cfharness mcp serve` (stdio); daemon tự khởi động nếu chưa chạy."
    js = {"mcpServers": {name: entry}}
    if ctx.json:
        print(json.dumps({"command": cli, "json": js, "note": note}, ensure_ascii=False, indent=2))
    else:
        print("# Thêm vào Claude Code bằng lệnh (cfharness KHÔNG tự sửa cấu hình của bạn):")
        print(cli)
        print("\n# Hoặc JSON (vd file cho --mcp-config, hoặc .mcp.json của project):")
        print(json.dumps(js, ensure_ascii=False, indent=2))
        print(f"\n# {note}")
    return EXIT_OK


def cmd_mcp_token(ctx: Any) -> int:
    from .http import ensure_tokens, tokens_path

    toks = ensure_tokens(ctx.paths, rotate=ctx.args.rotate)
    ctx.out({**toks, "path": str(tokens_path(ctx.paths))}, f"read:    {toks['read']}\ncontrol: {toks['control']}\n(file {tokens_path(ctx.paths)}, 0600)")
    return EXIT_OK


# ============================================================================ registry
def _annotate_chrome(ctx: Any) -> int:
    """Claude in Chrome không nằm trong registry (server dynamic của `claude --chrome`) → ghi đè vào
    `runtime.claude.chrome.annotations` qua `config.set` (chỉ người). Luật URL/SSRF của navigate không gỡ được."""
    from ..guard.chrome import ACTION_TOOLS, READ_TOOLS, SENSITIVE_TOOLS, URL_TOOLS

    a = ctx.args
    cur_all = ctx.call("config.get", {"key": "runtime.claude.chrome.annotations"})
    ann = {k: dict(v) for k, v in (cur_all if isinstance(cur_all, dict) else {}).items() if isinstance(v, dict)}
    cur = {} if a.clear else dict(ann.get(a.tool) or {})
    if a.not_destructive:
        cur["destructiveHint"] = False
    if a.destructive:
        cur["destructiveHint"] = True
    if a.read_only:
        cur["readOnlyHint"] = True
    if a.not_read_only:
        cur["readOnlyHint"] = False
    if not a.clear and not cur:
        _eprint("chọn ít nhất một: --not-destructive | --destructive | --read-only | --not-read-only | --clear")
        return EXIT_USER
    if cur:
        ann[a.tool] = cur
    else:
        ann.pop(a.tool, None)
    import fnmatch

    known = sorted(READ_TOOLS | URL_TOOLS | ACTION_TOOLS | SENSITIVE_TOOLS)
    hits = [t for t in known if fnmatch.fnmatchcase(t, a.tool)]
    res = ctx.call("config.set", {"key": "runtime.claude.chrome.annotations", "value": ann})
    ctx.out(res, f"Claude in Chrome: tool khớp '{a.tool}' → " + (json.dumps(cur, ensure_ascii=False) if cur else "bỏ ghi đè")
            + (f" ({', '.join(hits)})" if hits else " (chưa khớp tool nào trong bảng phân loại)")
            + " — lưu ở runtime.claude.chrome.annotations")
    return EXIT_OK


def _list_text(res: dict[str, Any]) -> str:
    """`mcp list`: server theo tài khoản + một dòng hướng dẫn thêm server bằng `claude mcp add`."""
    from pathlib import PurePath

    from ..mcp_client.claude_source import add_hint

    lines: list[str] = ["MCP trong cấu hình claude (chỉ đọc — mọi agent dùng mọi server + connector claude.ai của tài khoản đang dùng)"]
    for acc in res.get("accounts") or []:
        aid = acc.get("id")
        lines.append("")
        lines.append(f"{acc.get('label') or aid or '-'}" + (f"  [{aid}]" if aid else "") + f"  — {acc.get('config_path')}")
        if acc.get("error"):
            lines.append(f"  ! không đọc được: {acc['error']}")
        servers = acc.get("servers") or []
        if not servers and not acc.get("error"):
            lines.append("  (chưa có server nào)")
        for sv in servers:
            lines.append(f"  {sv.get('name', ''):<28} {sv.get('transport', ''):<6} {sv.get('target') or '-'}")
        if acc.get("inherits_default"):
            lines.append("  (chưa có cấu hình riêng — run của tài khoản này dùng cấu hình mặc định ở trên)")
        cdir = None if aid is None else str(PurePath(str(acc.get("own_config_path") or acc.get("config_path") or "")).parent)
        lines.append(f"  thêm: {add_hint(cdir)}")
    lines.append("")
    lines.append("Đăng nhập OAuth: claude mcp login <tên> (tài khoản khác mặc định: thêm CLAUDE_CONFIG_DIR như trên); "
                 "connector claude.ai: bật trên claude.ai.")
    return "\n".join(lines)


def cmd_mcp(ctx: Any) -> int:
    a = ctx.args
    act = a.mcp_action
    if act == "serve":
        return cmd_mcp_serve(ctx)
    if act == "snippet":
        return cmd_mcp_snippet(ctx)
    if act == "token":
        return cmd_mcp_token(ctx)
    if act == "list":
        res = ctx.call("mcp.list", {})
        ctx.out(res, _list_text(res))
        return EXIT_OK
    if act == "annotate":
        return _annotate_chrome(ctx)
    if act in ("add", "rm", "enable", "disable", "hub-list", "sync-accounts", "probe", "disconnect"):
        return _hub_mcp_cmd(ctx, act)
    if act == "login":
        return _hub_mcp_login(ctx)
    return EXIT_USER


def _kv_list(items: list[str] | None, sep: str, flag: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for it in items or []:
        if sep not in it:
            raise SystemExit(f"{flag}: cần dạng KHOÁ{sep}GIÁ_TRỊ (giá trị bí mật: ${{TÊN_SECRET}})")
        k, v = it.split(sep, 1)
        out[k.strip()] = v.strip()
    return out


def _hub_list_text(res: dict[str, Any]) -> str:
    from ..termsafe import one_line

    rows = res.get("servers") or []
    if not rows:
        return "(chưa có MCP tầng hub — thêm: cfharness mcp add <tên> --url <URL> | cfharness mcp add <tên> -- <lệnh> [đối số…])"
    lines = ["MCP tầng hub (cfharness nạp vào mọi run; tầng hub thắng khi trùng tên server của tài khoản)"]
    for r in rows:
        target = r.get("url") if r.get("transport") != "stdio" else " ".join([str(r.get("command") or "")] + [str(a) for a in r.get("args") or []])
        flags = [x for x, on in (("TẮT", not r.get("enabled")), ("cần duyệt", r.get("require_approval")), ("local_ok", r.get("local_ok")),
                                 ("phát tán tài khoản", r.get("mode") == "accounts")) if on]
        scope = "mọi agent" if r.get("scope") == "all" else "agents: " + ",".join(r.get("agents") or [])
        lines.append(f"  {one_line(str(r.get('name')))[:28]:<28} {r.get('transport', ''):<6} {one_line(str(target or '-'))[:70]}")
        lines.append(f"      {scope}; runtime: {','.join(r.get('runtimes') or [])}" + (f"; {', '.join(flags)}" if flags else ""))
        if r.get("transport") == "http" and r.get("mode") != "accounts":
            check = r.get("connection") or {}
            lines.append(f"      {r.get('mode')} · {check.get('status', 'unchecked')} · {len(check.get('tools', []))} tool")
        if r.get("missing_secrets"):
            lines.append(f"      ! thiếu secret: {', '.join(r['missing_secrets'])} (cfharness secret set <TÊN>) — run sẽ bỏ server này")
        if r.get("command_found") is False:
            lines.append("      ! lệnh không có trên máy này")
    mx = res.get("matrix") or {}
    if mx.get("servers"):
        lines.append("")
        lines.append("Phát tán sang tài khoản (server × tài khoản):")
        for sv in mx["servers"]:
            lbl = {"present": "có", "logged_in": "đã đăng nhập"}
            cells = ", ".join(f"{a}={lbl.get(st, 'THIẾU')}" for a, st in (sv.get("accounts") or {}).items())
            lines.append(f"  {sv.get('server')}: {cells or '-'}")
    return "\n".join(lines)


def _hub_mcp_cmd(ctx: Any, act: str) -> int:
    a = ctx.args
    if act == "hub-list":
        res = ctx.call("mcp.hub_list", {})
        ctx.out(res, _hub_list_text(res))
        return EXIT_OK
    if act == "probe":
        from ..termsafe import one_line
        res = ctx.call("mcp.probe", {"name": a.name})
        ctx.out(res, f"{a.name} · {res['status']}" + "".join("\n  " + one_line(t) for t in res.get("tools", [])))
        return EXIT_OK if res["status"] == "connected" else EXIT_USER
    if act == "disconnect":
        res = ctx.call("mcp.disconnect", {"name": a.name})
        ctx.out(res, "Đã ngắt tại hub." + ("" if res.get("revoked") else " Chưa xác nhận thu hồi phía nhà cung cấp."))
        return EXIT_OK
    if act == "rm":
        res = ctx.call("mcp.hub_rm", {"name": a.name})
        ctx.out(res, f"đã xoá MCP tầng hub {a.name}")
        return EXIT_OK
    if act in ("enable", "disable"):
        res = ctx.call("mcp.hub_enable", {"name": a.name, "enabled": act == "enable"})
        ctx.out(res, f"đã {'bật' if act == 'enable' else 'tắt'} MCP tầng hub {a.name}")
        return EXIT_OK
    if act == "sync-accounts":
        res = ctx.call("mcp.sync_accounts", {"name": a.name})
        st = {"present": "đã có", "added": "đã thêm", "error": "LỖI"}
        ctx.out(res, "\n".join(f"{r['account']:<14} {st.get(r['status'], r['status'])}" + (f" — {r['error']}" if r.get("error") else "")
                                for r in res.get("results") or []) + f"\nĐăng nhập OAuth mỗi tài khoản: cfharness mcp login {a.name} --account <id|default>")
        return EXIT_OK
    # add
    cmd = [x for x in (a.cmd or []) if x != "--"]
    if bool(a.url) == bool(cmd):
        _eprint("cần đúng một trong: --url <URL> (http/sse) hoặc -- <lệnh> [đối số…] (stdio)")
        return EXIT_USER
    p: dict[str, Any] = {"name": a.name, "transport": a.transport or ("http" if a.url else "stdio"),
                         "env": _kv_list(a.env, "=", "--env"), "headers": _kv_list(a.header, ":", "--header"),
                         "scope": "agents" if a.agents else "all", "agents": [x.strip() for x in (a.agents or "").split(",") if x.strip()],
                         "runtimes": [x.strip() for x in (a.runtimes or "").split(",") if x.strip()] or None, "mode": a.mode,
                         "local_ok": a.local_ok, "require_approval": a.require_approval, "enabled": not a.disabled,
                         "description": a.description}
    if a.url:
        p["url"] = a.url
    else:
        p["command"], p["args"] = cmd[0], cmd[1:]
    res = ctx.call("mcp.hub_add", p)
    ctx.out(res, f"đã thêm MCP tầng hub {res.get('name')}" + "".join(f"\n  ! {w}" for w in res.get("warnings") or [])
            + ("\n  phát tán sang tài khoản: cfharness mcp sync-accounts " + str(res.get("name")) if a.mode == "accounts" else
               f"\n  kết nối dùng chung: cfharness mcp login {a.name}" if a.mode == "oauth" else ""))
    return EXIT_OK


def _hub_mcp_login(ctx: Any) -> int:
    """Đăng nhập OAuth MCP tầng hub trên một tài khoản (RPC `mcp.login_*`): in link, đọc URL chuyển hướng (getpass), chờ kết quả."""
    import time

    from ..termsafe import one_line

    a = ctx.args
    res = ctx.call("mcp.login_start", {"name": a.name, "account": a.account})
    lid = str(res.get("login_id") or "")
    url = str(res.get("url") or "")
    shared = res.get("account") == "shared"
    if not url.startswith("https://") and not (shared and url.startswith("http://127.0.0.1:")):
        ctx.call("mcp.login_cancel", {"login_id": lid})
        _eprint("claude không đưa link https hợp lệ — thử lại")
        return EXIT_USER
    who = "dùng chung cho các agent đã chọn" if shared else "tài khoản " + one_line(str(res.get("account")))
    print(f"Mở link sau, đăng nhập và đồng ý cấp quyền ({who}):\n\n  {one_line(url)}\n")
    try:
        prompt = ("Nhấn Enter sau khi trình duyệt báo thành công, hoặc dán nguyên URL chuyển hướng: " if shared
                  else "Dán NGUYÊN URL chuyển hướng (http://localhost:…/callback?code=…; Enter trống = huỷ): ")
        code = getpass.getpass(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        code = ""
    if shared and ctx.call("mcp.login_status", {"login_id": lid}).get("state") == "done":
        ctx.out({"name": a.name, "state": "done"}, f"Đã kết nối MCP dùng chung {a.name}")
        return EXIT_OK
    if not code:
        ctx.call("mcp.login_cancel", {"login_id": lid})
        print("đã huỷ lượt đăng nhập")
        return EXIT_USER
    ctx.call("mcp.login_code", {"login_id": lid, "code": code})
    code = ""
    deadline = time.monotonic() + 120
    st: dict[str, Any] = {}
    while time.monotonic() < deadline:
        st = ctx.call("mcp.login_status", {"login_id": lid}) or {}
        if st.get("state") not in ("pending", "verifying"):
            break
        time.sleep(1)
    if st.get("state") == "done":
        ctx.out(st, f"đã đăng nhập MCP {a.name} trên tài khoản {st.get('account')}")
        return EXIT_OK
    _eprint(f"chưa đăng nhập được ({st.get('state') or 'không rõ'}){': ' + one_line(str(st['error'])) if st.get('error') else ''}")
    return EXIT_USER


# ============================================================================ secret / audit / feedback
def cmd_secret(ctx: Any) -> int:
    a = ctx.args
    if a.secret_action == "set":
        if a.value_stdin:
            value = sys.stdin.read().rstrip("\n")
        elif a.from_env:
            value = os.environ.get(a.from_env, "")
        else:
            value = getpass.getpass(f"giá trị cho {a.name}: ")
        r = ctx.call("secret.set", {"name": a.name, "value": value})
        ctx.out(r, f"đã lưu secret {r['name']} (file 0600; giá trị không bao giờ hiển thị)")
    elif a.secret_action == "list":
        rows = ctx.call("secret.list")
        ctx.out(rows, "\n".join(f"{r['name']:<40} {'THIẾU' if r.get('missing') else 'có'}  dùng bởi: {', '.join(r.get('used_by') or []) or '-'}" for r in rows) or "(chưa có secret)")
    elif a.secret_action == "rm":
        r = ctx.call("secret.rm", {"name": a.name})
        ctx.out(r, f"đã xoá secret {a.name}")
    return EXIT_OK


def _audit_time(v: str | None, flag: str) -> str | None:
    """`24h`/`30m`/`7d`/ISO → ISO UTC (đổi ở CLI để thông báo lỗi rõ trước khi gọi daemon)."""
    if not v:
        return None
    from ..log_query import parse_time

    try:
        return parse_time(v)
    except ValueError as e:
        raise SystemExit(f"{flag}: {e}") from None


def _audit_filter_params(a: Any) -> dict[str, Any]:
    p = {"kind": a.kind, "run_id": a.run, "agent_id": a.agent, "channel": a.channel, "principal": a.principal, "actor": a.actor,
         "outcome": a.outcome, "req_id": a.req, "q": a.q, "since": _audit_time(a.since, "--since"), "until": _audit_time(a.until, "--until")}
    return {k: v for k, v in p.items() if v not in (None, "")}


def _one_line(v: Any, n: int) -> str:
    from ..termsafe import one_line

    return one_line(str(v if v is not None else "-"))[:n]


def cmd_audit(ctx: Any) -> int:
    a = ctx.args
    if a.audit_action == "verify":
        return cmd_audit_verify(ctx)
    if a.audit_action == "export":
        return cmd_audit_export(ctx)
    params = _audit_filter_params(a)
    params["limit"] = a.limit
    if a.before_id is not None:
        params["before_id"] = a.before_id
    rows = ctx.call("audit.list", params)
    text = "\n".join(f"#{r['id']:<5} {r['ts']}  {_one_line(r['kind'], 30):<18} {_one_line(r['channel'], 20):<20} {_one_line(r['actor'], 16):<16} "
                     f"{r.get('outcome') or '-':<6} {_one_line(r.get('principal'), 24):<20} {_one_line(r.get('target'), 60)}  {r.get('run_id') or ''}"
                     f"{'  ' + r['req_id'] if r.get('req_id') else ''}" for r in rows) or "(audit trống)"
    if rows and len(rows) >= a.limit:
        text += f"\n… còn nữa: thêm --before-id {min(r['id'] for r in rows)}"
    ctx.out(rows, text)
    return EXIT_OK


def cmd_audit_export(ctx: Any) -> int:
    """L5: `cfharness audit export [--since 7d] [--until …] [--format jsonl|csv] [lọc như list]` → HUB_HOME/exports/audit-<ts>.<ext> (0600)."""
    a = ctx.args
    params = _audit_filter_params(a)
    params["format"] = a.format
    r = ctx.call("audit.export", params)
    ctx.out(r, f"đã xuất {r.get('rows', 0)} dòng audit (#{r.get('first_id') or '-'}…#{r.get('last_id') or '-'}, kèm cột băm) → {r.get('path')}\n"
               f"  {r.get('bytes', 0)} byte · sha256 {r.get('sha256')} · file 0600")
    return EXIT_OK


def cmd_audit_verify(ctx: Any) -> int:
    """L4: `cfharness audit verify [--full] [--since-id N] [--json]` — mã thoát 1 khi chuỗi gãy / bản neo lệch. Mặc định tăng dần (§A.2)."""
    a = ctx.args
    params: dict[str, Any] = {"since_id": a.since_id} if a.since_id is not None else {}
    if getattr(a, "full", False):
        params["full"] = True
    if getattr(a, "archive", False):
        params["archive"] = True
    r = ctx.call("audit.verify", params)
    lines = []
    if r.get("no_chain"):
        lines.append("DB chưa có chuỗi băm audit (schema < v30)")
    b = r.get("break")
    mode = {"incremental": "tăng dần từ dòng đã kiểm trước", "full": "cả bảng", "since": "từ --since-id"}.get(str(r.get("mode") or ""))
    if mode:
        lines.append(f"chế độ: {mode}" + (" (kết quả nhớ, bảng chưa có dòng mới)" if r.get("cached") else "")
                     + ("" if r.get("mode") == "full" else " — `--full` để kiểm cả bảng"))
    lf = r.get("last_full") or {}
    if lf.get("at") and r.get("mode") != "full":
        lines.append(f"lần kiểm cả bảng gần nhất: {lf['at']} — " + ("toàn vẹn" if lf.get("ok") else "CÓ LỖI") + f", {lf.get('checked', 0)} dòng")
    lines.append(f"đã kiểm {r.get('checked', 0)} dòng (#{r.get('first_id') or '-'}…#{r.get('last_id') or '-'}; chuỗi bắt đầu từ #{r.get('chain_start_id') or '-'}"
                 f"{'; ' + str(r['unchained']) + ' dòng trước v30 không kiểm' if r.get('unchained') else ''}) trong {r.get('duration_ms', 0)} ms")
    if b:
        lines.append(f"GÃY ở dòng #{b['id']}: {b['reason']}\n  mong đợi: {b.get('expected')}\n  thực tế:  {b.get('actual')}")
    anc = r.get("anchors") or {}
    if not anc.get("file"):
        lines.append("bản neo: chưa có file audit-anchors.jsonl")
    if r.get("archive_cutoff"):
        lines.append(f"lưu trữ: dòng ≤ #{r['archive_cutoff']} đã chuyển ra audit-archive/ ({r.get('archive_files', 0)} file)"
                     + (f"; dòng đầu DB nối với file lưu trữ #{r['archive_link_id']}" if r.get("archive_link_id") else ""))
    else:
        lt = anc.get("latest") or {}
        lines.append(f"bản neo: kiểm {anc.get('checked', 0)}/{anc.get('total', 0)}" + (f", mới nhất #{lt.get('last_id')} lúc {lt.get('ts')}" if lt else "")
                     + (f", {anc['bad_lines']} dòng hỏng" if anc.get("bad_lines") else ""))
        for x in anc.get("problems") or []:
            what = "không còn trong DB (bị xoá)" if x["reason"] == "anchor_missing" else "băm khác (bị sửa rồi tính lại chuỗi)"
            lines.append(f"  BẢN NEO #{x['id']}: {what}")
    arc = r.get("archive")
    if arc is not None:
        lines.append(f"file lưu trữ: kiểm {arc.get('files', 0)} file, {arc.get('rows', 0)} dòng" + ("" if arc.get("ok") else " — CÓ LỖI"))
        for x in arc.get("problems") or []:
            lines.append(f"  {x.get('file')}: {x.get('reason')}" + (f" (dòng #{x['id']})" if x.get("id") else ""))
    lines.append("KẾT QUẢ: " + ("toàn vẹn" if r.get("ok") else "PHÁT HIỆN SỬA/XOÁ — đã phát cảnh báo audit.tamper_detected"))
    ctx.out(r, "\n".join(lines))
    return EXIT_OK if r.get("ok") else 1


def cmd_feedback(ctx: Any) -> int:
    a = ctx.args
    r = ctx.call("feedback.record", {"run_id": a.run_id, "kind": a.kind, "note": a.note, "corrected_output": a.corrected_output, "source": "cli"})
    ctx.out(r, f"đã ghi signal {r['signal_id']} ({r['kind']}) cho agent {r['agent_id']}")
    return EXIT_OK


# ============================================================================ parser
def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    from ..browser import CHROME_SERVER as CHROME

    m = sub.add_parser("mcp", help="MCP: server của hub (serve/snippet/token), MCP tầng hub (add/rm/enable/disable/hub-list/sync-accounts) "
                       "+ liệt kê MCP của tài khoản Claude (list)", parents=[common])
    ms = m.add_subparsers(dest="mcp_action", required=True)

    sv = ms.add_parser("serve", help="chạy MCP server của hub (stdio; --http = Streamable HTTP chỉ 127.0.0.1)", parents=[common])
    sv.add_argument("--http", action="store_true")
    sv.add_argument("--host", default="127.0.0.1", help="chỉ chấp nhận loopback")
    sv.add_argument("--port", type=int, help=f"mặc định mcp_server.http_port ({MCP_HTTP_DEFAULT_PORT}, khác cổng web 8765)")

    sn = ms.add_parser("snippet", help="IN lệnh/JSON để thêm cfharness vào Claude Code (không tự sửa cấu hình)", parents=[common])
    sn.add_argument("--http", action="store_true")
    sn.add_argument("--port", type=int)
    sn.add_argument("--name", default="cfharness")
    sn.add_argument("--scope", default="user", choices=["user", "project", "local"])
    sn.add_argument("--read-only", action="store_true", help="(HTTP) dùng token mức read")

    tk = ms.add_parser("token", help="xem/đổi token cục bộ cho MCP HTTP", parents=[common])
    tk.add_argument("--rotate", action="store_true")

    ms.add_parser("list", help="liệt kê (chỉ đọc) server MCP trong cấu hình claude của từng tài khoản — thêm/gỡ/đăng nhập: "
                       "claude mcp add|remove|login (tài khoản khác mặc định: CLAUDE_CONFIG_DIR=<thư mục>)", parents=[common])
    # MCP tầng hub (mcp_client/hub_layer.py): server do cfharness quản lý — chỉ người (RPC HUMAN_ONLY)
    ad = ms.add_parser("add", help="thêm MCP tầng hub (cfharness nạp vào mọi run, mọi tài khoản/runtime): "
                       "mcp add <tên> --url <URL> | mcp add <tên> -- <lệnh> [đối số…]; giá trị bí mật dùng ${TÊN_SECRET}", parents=[common])
    ad.add_argument("name")
    ad.add_argument("--url", help="server http/sse")
    ad.add_argument("--transport", choices=["stdio", "http", "sse"])
    ad.add_argument("--env", action="append", metavar="KHOÁ=GIÁ_TRỊ", help="biến môi trường (stdio); bí mật: KHOÁ=${TÊN}")
    ad.add_argument("--header", action="append", metavar="KHOÁ:GIÁ_TRỊ", help="header (http); bí mật: 'Authorization: Bearer ${TÊN}'")
    ad.add_argument("--agents", help="chỉ cho các agent (phân cách bằng dấu phẩy); mặc định mọi agent")
    ad.add_argument("--runtimes", help="claude,codex,grok,gemini (mặc định tất cả)")
    ad.add_argument("--mode", choices=["run", "accounts", "oauth"], default="run",
                    help="oauth = dùng chung qua hub, run = hub nạp vào mỗi run (mặc định), accounts = phát tán sang cấu hình claude từng tài khoản (server OAuth)")
    ad.add_argument("--local-ok", action="store_true", help="(stdio) dùng được cho run model local / local_only")
    ad.add_argument("--require-approval", action="store_true", help="mọi lần gọi tool của server này chờ người duyệt")
    ad.add_argument("--disabled", action="store_true", help="thêm nhưng chưa bật")
    ad.add_argument("--description")
    ad.add_argument("cmd", nargs="*", help="-- <lệnh> [đối số…] cho server stdio")
    for verb, hlp in (("rm", "xoá MCP tầng hub"), ("enable", "bật MCP tầng hub"), ("disable", "tắt MCP tầng hub"),
                      ("probe", "kiểm tra kết nối HTTP và liệt kê tool"), ("disconnect", "ngắt OAuth dùng chung"),
                      ("sync-accounts", "phát tán server mode=accounts sang cấu hình claude của mọi tài khoản (claude mcp add --scope user)")):
        sp = ms.add_parser(verb, help=hlp, parents=[common])
        sp.add_argument("name")
    ms.add_parser("hub-list", help="liệt kê MCP tầng hub (+ ma trận phát tán server × tài khoản)", parents=[common])
    lg = ms.add_parser("login", help="đăng nhập OAuth dùng chung hoặc theo tài khoản Claude", parents=[common])
    lg.add_argument("name")
    lg.add_argument("--account", default="default", help="id tài khoản Claude trong ma trận (mặc định: default = cấu hình claude mặc định)")
    an = ms.add_parser("annotate", help=f"ghi đè annotations tool Claude in Chrome (người đặt), vd: mcp annotate {CHROME} 'read_*' --read-only",
                       parents=[common])
    an.add_argument("name", choices=[CHROME], help="chỉ Claude in Chrome (MCP bên thứ ba không còn phân loại/hỏi duyệt)")
    an.add_argument("tool", help="tên tool hoặc glob (vd read_*)")
    an.add_argument("--not-destructive", action="store_true", help="destructiveHint=false (không hỏi duyệt vì cờ của tool)")
    an.add_argument("--destructive", action="store_true", help="destructiveHint=true (luôn hỏi duyệt)")
    an.add_argument("--read-only", action="store_true", help="readOnlyHint=true (coi là chỉ đọc)")
    an.add_argument("--not-read-only", action="store_true", help="readOnlyHint=false")
    an.add_argument("--clear", action="store_true", help="bỏ ghi đè của glob này")
    m.set_defaults(fn=cmd_mcp)

    se = sub.add_parser("secret", help="secret store (file 0600 trong HUB_HOME/secrets)", parents=[common])
    ss = se.add_subparsers(dest="secret_action", required=True)
    st = ss.add_parser("set", parents=[common])
    st.add_argument("name")
    st.add_argument("--value-stdin", action="store_true", help="đọc giá trị từ stdin")
    st.add_argument("--from-env", metavar="VAR", help="lấy giá trị từ biến môi trường")
    ss.add_parser("list", parents=[common])
    sr = ss.add_parser("rm", parents=[common])
    sr.add_argument("name")
    se.set_defaults(fn=cmd_secret)

    au = sub.add_parser("audit", help="xem nhật ký kiểm toán", parents=[common])
    aus = au.add_subparsers(dest="audit_action", required=True)

    def _filters(sp: Any) -> None:
        sp.add_argument("--kind", help="vd tool.write, agent.* (dấu * cuối = tiền tố)")
        sp.add_argument("--run")
        sp.add_argument("--agent")
        sp.add_argument("--channel")
        sp.add_argument("--principal", help="vd os:phuong, web:dev_ab12cd34, telegram:123, agent:coder")
        sp.add_argument("--actor", help="vd user, hub, agent:coder")
        sp.add_argument("--outcome", choices=["ok", "error", "denied"])
        sp.add_argument("--req", help="mã yêu cầu r_…")
        sp.add_argument("--q", help="tìm chuỗi con trong tóm tắt/đích (không tìm trong data)")
        sp.add_argument("--since", help="vd 24h, 30m, 7d hoặc 2026-11-18T10:00")
        sp.add_argument("--until", help="như --since")

    al = aus.add_parser("list", parents=[common])
    _filters(al)
    al.add_argument("--before-id", type=int, default=None, help="phân trang: chỉ dòng có id nhỏ hơn số này")
    al.add_argument("--limit", type=int, default=50)
    ae = aus.add_parser("export", help="xuất audit ra HUB_HOME/exports/ (0600, kèm cột băm)", parents=[common])
    _filters(ae)
    ae.add_argument("--format", choices=["jsonl", "csv"], default="jsonl")
    av = aus.add_parser("verify", help="kiểm chuỗi băm nhật ký kiểm toán + bản neo (L4)", parents=[common])
    av.add_argument("--since-id", type=int, default=None, help="chỉ kiểm từ dòng id này (dòng trước được tin)")
    av.add_argument("--full", action="store_true", help="kiểm cả bảng (mặc định: tăng dần từ dòng cuối đã kiểm liền mạch)")
    av.add_argument("--archive", action="store_true", help="kiểm cả các file trong audit-archive/ (sha256 + chuỗi băm)")
    au.set_defaults(fn=cmd_audit)

    fb = sub.add_parser("feedback", help="ghi phản hồi về một run (Signal)", parents=[common])
    fb.add_argument("run_id")
    fb.add_argument("kind", choices=["good", "wrong", "partial"])
    fb.add_argument("--note")
    fb.add_argument("--corrected-output")
    fb.set_defaults(fn=cmd_feedback)
