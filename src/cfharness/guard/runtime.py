"""Phần guard trong cấu hình MỖI run (FR-RT-09, FR-RT-17, FR-SG-03/05).

- `settings.json`: hook `PreToolUse` (matcher "*") gọi `python -I -m cfharness.guard.hook … || exit 2`
  → fail-CLOSED cả khi Python không chạy được (exit≠0 → `|| exit 2` → CLI chặn); `timeout` hook đủ lớn để giữ
  chờ người 300 s; `permissions.deny` cho Edit/Write/MultiEdit/NotebookEdit vào `HUB_HOME/policy/` (FR-SG-05).
- `mcp.json`: entry `hub-guard` (MCP stdio nội bộ) cho `--permission-prompt-tool mcp__hub-guard__approve`.
- Lớp tĩnh `--disallowedTools` cho mẫu luôn-phá-huỷ (CLI tự chặn nếu hook không chạy). Run resume có vé cho phép
  thì bỏ ĐÚNG các mẫu khớp thao tác đã duyệt (spike: hook allow không thắng deny tĩnh).
- **Sandbox OS cho Bash** (hardening SEC, spike thật với claude 2.1.302 — `docs/dev-notes/hardening-SEC.md`): khoá
  `sandbox` của settings (Seatbelt trên macOS, bubblewrap trên Linux; KẾ THỪA cho mọi tiến trình con kể cả `nohup`/
  double-fork/`setsid`; `launchctl submit` bị chặn). Chặn GHI vào `HUB_HOME` (trừ workspace của run), mã nguồn hub;
  chặn ĐỌC token người, secret, `mcp.json` đã resolve, token MCP HTTP; mọi Unix socket (gồm `hub.sock`) bị chặn trừ
  danh sách cho phép. Không phụ thuộc cách agent viết lệnh (python/node/symlink…).
- `check_extra_args` (H-18): chặn cờ bypass/ghi đè settings trong `runtime.claude.isolation.extra_args`.
- **Windows** (`docs/dev-notes/windows.md`, kiểm thật claude 2.1.303): luật quyền so khớp đường dẫn dạng POSIX (`C:\\Users\\x` →
  `//c/Users/x`, `rule_path`); hook chạy qua Git Bash (`MSYSTEM=MINGW64`) nên đường dẫn python dùng `/`; sandbox OS chưa có
  ("feature gate off") — `failIfUnavailable: true` làm CLI TỪ CHỐI chạy, nên trên Windows mặc định `false` (CLI cảnh báo và chạy
  không sandbox) — `sandbox_supported()` cho doctor/status cảnh báo. Hook/MCP của run chạy bằng `pythonw` GUI (`child_python`)
  → không cấp console, không bật cửa sổ Windows Terminal (windows.md §6).
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

from ..oscompat import IS_WINDOWS

GUARD_SERVER = "hub-guard"
PERMISSION_TOOL = f"mcp__{GUARD_SERVER}__approve"
FILE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def python_bin(cfg: dict[str, Any]) -> str:
    return str(cfg.get("python") or sys.executable)


def child_python(cfg: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """(trình thông dịch, env thêm) cho tiến trình con của `claude` chạy mã hub: hook guard/quan sát, MCP `hub-guard`/`hub-self`.

    Windows (docs/dev-notes/windows.md §6): `pythonw` GUI — không cấp console nên không bao giờ bật cửa sổ Windows Terminal,
    kể cả khi cha không có console; venv của uv (pythonw của venv là bản console) → pythonw GỐC + `__PYVENV_LAUNCHER__` = python
    của venv (spike: `-I` vẫn vào đúng venv, stdin/stdout qua pipe chạy, mã thoát giữ nguyên nên `|| exit 2` vẫn fail-closed).
    `guard.python` do người đặt → dùng nguyên; không tìm được pythonw GUI hoặc POSIX → `python_bin` như cũ, env rỗng."""
    if cfg.get("python") or not IS_WINDOWS:
        return python_bin(cfg), {}
    from ..systems.autostart import windows_gui_python

    g = windows_gui_python(sys.executable, getattr(sys, "_base_executable", None) or sys.executable)
    if not g:
        return sys.executable, {}
    return g[0], ({"__PYVENV_LAUNCHER__": g[1]} if g[1] else {})


def bash_python(cfg: dict[str, Any]) -> str:
    """Đầu lệnh hook (Claude Code chạy hook qua bash — Git Bash trên Windows): `[VAR=giá-trị ]'<python>'`, đã quote.
    Windows: đường dẫn dùng `/` (trong Git Bash `\\` là ký tự thoát)."""
    py, env = child_python(cfg)
    pre = "".join(f"{k}={shlex.quote(sb_path(v))} " for k, v in env.items())
    return pre + shlex.quote(sb_path(py))


def sandbox_supported() -> bool:
    """Sandbox OS của Claude Code (Seatbelt/bubblewrap) có trên nền tảng này? Windows: chưa (CLI báo "Windows sandbox is not
    active on this session (feature gate off)") — còn lại: hook guard + bộ phân loại, `permissions.deny` tĩnh, Job Object nhận
    diện hậu duệ run, token người."""
    return not IS_WINDOWS


SANDBOX_UNAVAILABLE_NOTE = ("Windows: Claude Code chưa có sandbox OS — Bash của agent chạy KHÔNG sandbox; lớp còn lại: hook guard + bộ phân loại, "
                            "permissions.deny tĩnh, Job Object nhận diện hậu duệ run, token người (docs/dev-notes/windows.md)")


def _posix_form(p: str | Path) -> str:
    """Đường dẫn → dạng POSIX mà Claude Code so khớp trong luật quyền. POSIX: giữ nguyên. Windows: `\\` → `/`, ổ `C:` → `/c`."""
    s = str(p)
    if not IS_WINDOWS:
        return s
    s = s.replace("\\", "/")
    m = re.match(r"^([A-Za-z]):(?=/|$)", s)
    return "/" + m.group(1).lower() + s[2:] if m else s


def rule_path(p: str | Path) -> str:
    """Đường dẫn tuyệt đối cho luật quyền, không `/` cuối; luật viết `"/" + rule_path(p)` (`//` = tuyệt đối)."""
    return _posix_form(p).rstrip("/")


def sb_path(p: str | Path) -> str:
    """Đường dẫn cho khoá `sandbox.filesystem` / lệnh hook. POSIX: giữ nguyên. Windows: chỉ đổi `\\` → `/`."""
    return str(p).replace("\\", "/") if IS_WINDOWS else str(p)


def hook_timeouts(cfg: dict[str, Any], approval_timeout_s: float) -> tuple[int, int]:
    """(timeout hook cho CLI, timeout RPC của hook). CLI hết giờ hook = fail-OPEN nên hook phải tự xong trước."""
    cli_t = int(max(float(cfg.get("hook_timeout_s") or 900), approval_timeout_s + 120))
    return cli_t, cli_t - 30


def hook_command(run_id: str, socket: Path, rpc_timeout: int, cfg: dict[str, Any]) -> str:
    # Windows: CLI chạy hook qua Git Bash — `\` trong đường dẫn thành ký tự thoát, nên đổi sang `/` (python/Windows đều hiểu);
    # pythonw GUI (child_python) → hook không cấp console. pythonw không chạy được → bash 127 → `|| exit 2` vẫn chặn
    py = bash_python(cfg)
    return f"{py} -I -m cfharness.guard.hook --run {shlex.quote(run_id)} --socket {shlex.quote(sb_path(socket))} --timeout {rpc_timeout} || exit 2"


def policy_deny_rules(policy_dir: Path) -> list[str]:
    # `//` = đường dẫn tuyệt đối trong luật quyền của Claude Code
    p = "/" + rule_path(policy_dir)
    real = "/" + rule_path(os.path.realpath(policy_dir))
    out = []
    for base in dict.fromkeys((p, real)):
        for t in FILE_TOOLS:
            out += [f"{t}({base}/**)", f"{t}({base})"]
    return out


def _abs_rule(p: str | Path) -> str:
    return "/" + rule_path(p)


def protected_write_paths(hub_home: Path) -> list[str]:
    """Tài nguyên `path` do NGƯỜI khai báo (policy/protected.yaml) bảo vệ ghi/ghi đè — đường dẫn tuyệt đối không glob."""
    try:
        from .policy import PolicyStore

        pol = PolicyStore(hub_home).load()
    except Exception:  # best-effort: policy hỏng → không thêm luật deny theo đường dẫn người đặt (guard vẫn kiểm qua classifier)  # pragma: no cover
        return []
    out = []
    for r in pol.resources:
        if r.kind == "path" and not r.builtin and r.guards("overwrite") and os.path.isabs(r.selector) and not any(c in r.selector for c in "*?["):
            out.append(os.path.realpath(r.selector))
    return list(dict.fromkeys(out))


def credential_deny_rules() -> list[str]:
    """R3-1 lớp tĩnh: lệnh đọc keychain/credential helper/token forge + đọc file xác thực (Read/Grep/Glob)."""
    uh = os.path.expanduser("~")
    bash = ["security find-generic-password", "security find-internet-password", "security dump-keychain", "security export",
            "security find-certificate", "security find-identity", "security unlock-keychain", "git credential", "git credential-osxkeychain",
            "git-credential-osxkeychain", "git config credential", "gh auth token", "gh auth status --show-token", "gh auth status -t"]
    files = [".config/gh", ".git-credentials", ".config/git/credentials", "Library/Keychains", ".netrc", ".ssh"]
    if IS_WINDOWS:  # gh lưu token ở %APPDATA%/GitHub CLI; Credential Manager đọc qua cmdkey / git-credential-manager
        bash += ["cmdkey", "git credential-manager", "git-credential-manager"]
        files += ["AppData/Roaming/GitHub CLI", "AppData/Roaming/gh"]
    out = [f"Bash({c}:*)" for c in bash]
    for x in files:
        r = rule_path(f"{uh}/{x}")
        for t in ("Read", "Grep", "Glob"):
            out += [f"{t}(/{r}/**)", f"{t}(/{r})"]
    return out


def exec_zone_deny_rules() -> list[str]:
    """R2-1 lớp tĩnh (Claude Code `permissions.deny`, không phụ thuộc hook): tool ghi file KHÔNG được vào vùng thực thi ngoài sandbox."""
    out: list[str] = []
    for z in executable_zones():
        for t in FILE_TOOLS:
            out += [f"{t}(/{rule_path(z)}/**)", f"{t}(/{rule_path(z)})"]
    return list(dict.fromkeys(out))


def admin_shared_deny_rules() -> list[str]:
    """Quản trị máy (plan-admin-users §4): tool Read/Grep/Glob/Edit/Write… của Claude KHÔNG qua sandbox Bash → luật tĩnh riêng cho
    thư mục chung (trạng thái/audit/chính sách/cờ ESTOP/admin-log của MỌI user). Áp cho mọi hub, kể cả agent trust_full."""
    if IS_WINDOWS:
        return []
    from .classifier import admin_roots

    out: list[str] = []
    roots = list(dict.fromkeys([x for r in admin_roots() for x in (r, os.path.realpath(r))]))
    for r in roots:
        for t in ("Read", "Grep", "Glob", *FILE_TOOLS):
            out += [f"{t}(/{rule_path(r)}/**)", f"{t}(/{rule_path(r)})"]
    return list(dict.fromkeys(out))


def app_data_deny_rules() -> list[str]:
    """App desktop (C6, desktop_app.py): Read/Grep/Glob/Edit/Write… KHÔNG vào thư mục dữ liệu của app (cookie phiên WebView + token directory
    của mọi hub). Áp cho mọi hub, kể cả agent trust_full — dữ liệu đăng nhập của app không phải quyền của hub để trao."""
    from ..desktop_app import app_data_dirs

    out: list[str] = []
    roots: list[str] = []
    for d in app_data_dirs():
        roots += [d, os.path.realpath(d)]
    for r in dict.fromkeys(roots):
        for t in ("Read", "Grep", "Glob", *FILE_TOOLS):
            out += [f"{t}(/{rule_path(r)}/**)", f"{t}(/{rule_path(r)})"]
    return list(dict.fromkeys(out))


def claude_files_deny_rules(hub_home: Path | None = None) -> list[str]:
    """PR1 plan-mcp-claude-native (`claude_files.py`): Read/Grep/Glob KHÔNG vào `~/.claude.json*`, `.credentials.json`, `backups/` của
    thư mục cấu hình Claude Code, `HUB_HOME/claude-config/` (secret MCP dạng rõ, token OAuth/đăng nhập). Áp cho mọi hub, kể cả agent
    trust_full. Tiến trình `claude` tự đọc vẫn được (luật quyền chỉ áp tool của agent)."""
    from ..claude_files import json_parents, secret_dirs, secret_files

    out: list[str] = []
    files = list(secret_files())
    parents = list(json_parents())
    dirs = list(secret_dirs(hub_home=hub_home))
    for group in (files, parents, dirs):
        group += [os.path.realpath(x) for x in group]
    for f in dict.fromkeys(files):
        out += [f"{t}(/{rule_path(f)})" for t in ("Read", "Grep", "Glob")]
    for p in dict.fromkeys(parents):  # bản chính + bản sao lưu cạnh nó (`.claude.json.bak-…`, `.claude.json.backup…`)
        out += [f"{t}(/{rule_path(p)}/.claude.json*)" for t in ("Read", "Grep", "Glob")]
    for d in dict.fromkeys(dirs):
        for t in ("Read", "Grep", "Glob"):
            out += [f"{t}(/{rule_path(d)}/**)", f"{t}(/{rule_path(d)})"]
    return list(dict.fromkeys(out))


def secret_read_deny_rules(hub_home: Path, socket: Path) -> list[str]:
    """`permissions.deny` cho tool Read/Grep/Glob: token người, secret, mcp.json đã resolve, token MCP HTTP."""
    from ..auth import all_token_paths

    out: list[str] = []
    # WEB: `auth/` giữ khoá ký link đăng nhập web (auth/web.json) — sandbox đã denyRead cả thư mục, đây là lớp Read/Grep/Glob
    # backups/: bản sao lưu chứa toàn bộ hub.db + tri thức mọi agent (backup.py); exports/ + imports/: gói xuất/nhập hub (hub_transfer.py)
    # filehub/: trạng thái cổng cfharness (cursor, cây mồ côi) + tàn dư đồng bộ cũ — như secrets/ (docs/dev-notes/filehub.md)
    targets = [*(str(t) for t in all_token_paths(socket)), f"{hub_home}/secrets/**", f"{hub_home}/agents/*/runtime/**", f"{hub_home}/mcp_server/tokens.json", f"{hub_home}/auth/**",
               f"{hub_home}/backups/**", f"{hub_home}/filehub/**", f"{hub_home}/exports/**", f"{hub_home}/imports/**", f"{hub_home}/logs/**",
               f"{hub_home}/audit-archive/**", f"{hub_home}/claude-config/**"]  # phiên claude.ai riêng của từng tài khoản (OAuth)
    real = os.path.realpath(hub_home)
    if real != str(hub_home):
        targets += [f"{real}/secrets/**", f"{real}/agents/*/runtime/**", f"{real}/mcp_server/tokens.json", f"{real}/auth/**", f"{real}/backups/**",
                    f"{real}/filehub/**", f"{real}/exports/**", f"{real}/imports/**", f"{real}/logs/**", f"{real}/audit-archive/**",
                    f"{real}/claude-config/**"]
    toks = [str(t) for t in all_token_paths(socket)]  # L3: token người + web + mcp
    if IS_WINDOWS:  # CLI báo file_path dạng tên dài — thêm biến thể realpath (vd `LEQUYP~1` → tên thật)
        toks += [os.path.realpath(t) for t in toks]
        targets += toks
    for t in dict.fromkeys(targets):
        for tool in ("Read", "Grep", "Glob"):
            out.append(f"{tool}({_abs_rule(t)})")
    for t in dict.fromkeys(toks):
        for tool in FILE_TOOLS:
            out.append(f"{tool}({_abs_rule(t)})")
    return out


AGENT_HOME_KEEP = ("workspaces",)
HUB_WRITE_DENY_NAMES = (
    "policy", "hub.db", "hub.db-wal", "hub.db-shm", "hub.db-journal", "config.yaml", "secrets", "mcp", "mcp_server", "ledger",
    "snapshots", "audit", "trash", "runs", "logs", "prompts", "checkpoints", "global", "teams", "hub.pid", "hub.sock", "auth",
    "backups", "update",  # bản sao lưu HUB_HOME (backup.py) + trạng thái/helper cập nhật (updater.py)
    "exports", "imports",  # gói xuất/nhập toàn bộ hub (hub_transfer.py)
    "filehub",  # trạng thái cổng cfharness + cây mồ côi + tàn dư đồng bộ cũ (filehub/)
    "audit-anchors.jsonl",  # L4: bản neo chuỗi băm audit (audit_chain.py) — agent không được sửa/xoá
    "audit-archive",  # L5: audit đã lưu trữ + MANIFEST (audit_archive.py)
    "claude-config",  # thư mục cấu hình Claude Code theo tài khoản (claude_files.py) — không đọc/ghi
    "runtime-accounts", "runtime-homes",  # phiên đăng nhập codex/grok/gemini + home riêng của runtime (runtime/accounts.py, gemini.py)
)
AGENT_WRITE_DENY_NAMES = ("config.yaml", "SOUL.md", "MEMORY.md", "USER.md", "skills", ".archive", "runtime", "home", ".tier_overlay")


def path_bin_dirs() -> list[str]:
    """Thư mục trong $PATH thuộc $HOME + bin quen thuộc — nơi người/daemon THỰC THI binary ngoài sandbox (MGR-1)."""
    uh = os.path.realpath(os.path.expanduser("~"))
    out: list[str] = []
    for d in (os.environ.get("PATH") or "").split(os.pathsep):
        if not d:
            continue
        rd = os.path.realpath(os.path.expanduser(d))
        if rd == uh or rd.startswith(uh + os.sep):
            out.append(rd)
    out += [f"{uh}/.local/bin", f"{uh}/bin", f"{uh}/.local/share/claude", f"{uh}/.hermes/node/bin", f"{uh}/.cargo/bin", f"{uh}/go/bin", f"{uh}/.npm-global/bin"]
    return list(dict.fromkeys(out))


EXEC_DOTFILES = (".npmrc", ".yarnrc", ".yarnrc.yml", ".pypirc", ".pythonrc", ".pythonrc.py", ".tmux.conf", ".inputrc", ".curlrc", ".wgetrc",
                 ".config/uv", ".config/pip", ".config/npm", ".config/yarn", ".config/gh", ".config/hub", ".netrc", ".docker", ".kube",
                 ".aws", ".gnupg", ".local/share/uv", ".bun", ".deno", ".nvm", ".pyenv", ".rbenv", ".vimrc", ".config/nvim", ".editorconfig")


def hub_repo_root() -> str | None:
    """Gốc repo chứa mã cfharness (cài editable) — `tests/conftest.py`, `pyproject.toml`… chạy ngoài sandbox khi người chạy pytest/uv."""
    from .policy import package_dir

    pkg = os.path.realpath(package_dir())
    d = pkg
    for _ in range(6):
        if os.path.isdir(os.path.join(d, ".git")) or os.path.isfile(os.path.join(d, "pyproject.toml")):
            return d
        nd = os.path.dirname(d)
        if nd == d:
            break
        d = nd
    return None


def executable_zones() -> list[str]:
    """R2-1: nơi mà thứ được ghi vào sẽ CHẠY ngoài sandbox như người (khi nạp/khởi động/gõ lệnh): mọi thư mục `$PATH`
    (tuyệt đối), site-packages/scripts của interpreter chạy hub (`sys.prefix`, `base_prefix`, venv `.venv` của repo hub,
    `~/.local/share/uv`), `/opt/homebrew`, `/usr/local`, toàn bộ repo mã cfharness, dotfile cấu hình công cụ. Giải realpath."""
    import sys
    import sysconfig

    uh = os.path.realpath(os.path.expanduser("~"))
    out: list[str] = []
    for d in (os.environ.get("PATH") or "").split(os.pathsep):
        if d and os.path.isabs(os.path.expanduser(d)):
            out.append(os.path.realpath(os.path.expanduser(d)))
    for pref in {sys.prefix, sys.base_prefix, getattr(sys, "exec_prefix", sys.prefix)}:
        out.append(os.path.realpath(pref))
    for k in ("purelib", "platlib", "scripts", "data"):
        try:
            out.append(os.path.realpath(sysconfig.get_paths()[k]))
        except KeyError:  # pragma: no cover
            pass
    root = hub_repo_root()
    if root:
        out += [root, os.path.join(root, ".venv")]
    out += ["/opt/homebrew", "/usr/local", f"{uh}/.local/share/uv", f"{uh}/.local/bin", f"{uh}/.local/lib"]
    out += [f"{uh}/{x}" for x in EXEC_DOTFILES]
    out += windows_autorun_dirs()
    # bỏ thư mục quá rộng/vô nghĩa (không bao giờ khoá cả $HOME hay / — Windows: cả gốc ổ)
    bad = {"/", uh, os.path.dirname(uh)}
    if IS_WINDOWS:
        bad.add(os.path.splitdrive(uh)[0] + os.sep)
    return [x for x in dict.fromkeys(out) if x and x not in bad]


def windows_autorun_dirs() -> list[str]:
    """Windows: nơi thứ được ghi vào sẽ tự CHẠY như người — thư mục Startup, profile PowerShell, `~/.local/bin`. POSIX: rỗng."""
    if not IS_WINDOWS:
        return []
    uh = os.path.realpath(os.path.expanduser("~"))
    appdata = os.environ.get("APPDATA") or os.path.join(uh, "AppData", "Roaming")
    out = [os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup"), os.path.join(uh, ".local", "bin")]
    for d in (os.path.join(uh, "Documents"), os.path.join(uh, "OneDrive", "Documents")):
        out += [os.path.join(d, "WindowsPowerShell"), os.path.join(d, "PowerShell")]
    return out


def home_persistence_dirs() -> list[str]:
    uh = os.path.expanduser("~")
    return [f"{uh}/{x}" for x in (".ssh", ".gitconfig", ".config/git", ".config/systemd", ".local/share/systemd", ".config/autostart", ".config/fish", ".git-templates",
                                  "Library/LaunchAgents", "Library/LaunchDaemons", ".bashrc", ".bash_profile", ".profile", ".zshrc",
                                  ".zprofile", ".zshenv", ".zlogin", ".claude", ".claude.json", ".local/bin")] + windows_autorun_dirs()


LANE_TREE_PREFIX = "lane-"  # cây làm việc lane: `<HUB_HOME>/agents/<agent>/workspaces/lane-<tree>` (filehub/lane/service.tree_path)


def lane_tree_dirs(hub_home: Path, *, cwd: Path | str | None = None) -> list[str]:
    """Cây làm việc lane của run KHÁC (mọi agent) đang có trên đĩa lúc dựng settings — run không đọc/ghi được cây của run khác
    (dữ liệu thư mục chung theo phạm vi/quyền của run kia). Bỏ cây của chính run (cwd). Cây tạo SAU lúc spawn: classifier
    `lane_other_tree` chặn (kiểm mỗi lần gọi tool). Đường dẫn cụ thể (không glob): denyRead cụ thể thắng allowRead rộng hơn (spike)."""
    own: set[str] = set()
    if cwd is not None:
        own = {str(cwd).rstrip("/"), os.path.realpath(str(cwd)).rstrip("/")}
    out: list[str] = []
    for h in dict.fromkeys([str(hub_home), os.path.realpath(hub_home)]):
        try:
            agents = [a for a in (Path(h) / "agents").iterdir() if a.is_dir()]
        except OSError:
            continue
        for a in agents:
            try:
                trees = [t for t in (a / "workspaces").iterdir() if t.name.startswith(LANE_TREE_PREFIX)]
            except OSError:
                continue
            for t in trees:
                p = str(t).rstrip("/")
                if p in own or os.path.realpath(p).rstrip("/") in own:
                    continue
                out.append(p)
    return list(dict.fromkeys(out))


def other_default_homes(hub_home: Path) -> list[str]:
    """Home mặc định dưới ~ (tên mới `.cfharness` + tên cũ `.cfharness`) + hub home đã đăng ký (registry) KHÔNG phải/không chứa/
    không nằm trong home đang dùng."""
    from ..paths import default_homes

    cur = {_posix_form(hub_home).rstrip("/"), _posix_form(os.path.realpath(hub_home)).rstrip("/")}
    out: list[str] = []
    for other in default_homes():
        o = _posix_form(other).rstrip("/")
        if o in cur or _posix_form(os.path.realpath(other)).rstrip("/") in cur or any(c.startswith(o + "/") or o.startswith(c + "/") for c in cur):
            continue
        out.append(str(other).rstrip("/"))
    try:  # P2.4: mọi hub home KHÁC đã đăng ký (~/.config/cfharness/hubs.json) — nhiều hub chung một user OS
        from ..confine import other_hub_homes

        out += [h for h in other_hub_homes(hub_home) if h not in out]
    except Exception:  # best-effort: registry hub khác hỏng → không thêm (sandbox vẫn chặn HUB_HOME)  # pragma: no cover
        pass
    return out


def fixed_protected_dirs(hub_home: Path, socket: Path, sb_cfg: dict[str, Any] | None = None) -> list[str]:
    """Vùng LUÔN cấm ghi (không bao giờ gỡ theo cwd; workspace không được trùng/chứa/nằm trong — MGR-1).
    Tách riêng với tên phát hiện động trong HUB_HOME (vd `evals/` bản sao eval vẫn ghi được)."""
    from ..auth import all_token_paths
    from .policy import package_dir

    sb_cfg = sb_cfg or {}
    out: list[str] = []
    for h in dict.fromkeys([str(hub_home), os.path.realpath(hub_home)]):
        hp = Path(h)
        out += [str(hp / n) for n in HUB_WRITE_DENY_NAMES]
        out += [f"{hp}/agents/*/{n}" for n in AGENT_WRITE_DENY_NAMES]
    out += [str(socket), *(str(t) for t in all_token_paths(socket))]
    from ..paths import socket_private_dirs

    out += socket_private_dirs(socket)  # đa instance P1: thư mục socket dự phòng /tmp/cfharness-<uid>/
    out += other_default_homes(hub_home)
    if sb_cfg.get("protect_hub_code", True):
        out.append(os.path.realpath(package_dir()))
    out += home_persistence_dirs() + path_bin_dirs() + executable_zones()
    from ..desktop_app import app_data_dirs

    out += app_data_dirs()  # C6: thư mục dữ liệu app desktop — workspace không được nằm trong
    out += [str(x) for x in sb_cfg.get("extra_deny_write") or []]
    return list(dict.fromkeys(out))


DEFAULT_ALLOWED_DOMAINS = ["registry.npmjs.org", "*.npmjs.org", "registry.yarnpkg.com", "pypi.org", "files.pythonhosted.org",
                           "*.pythonhosted.org", "api.anthropic.com", "*.anthropic.com"]


def network_domains(sb_cfg: dict[str, Any], overrides: dict[str, Any] | None) -> list[str]:
    """R3-1: domain Bash được ra mạng = cấu hình hub (mặc định hẹp) + domain người mở cho agent + host MCP gán cho agent
    (+ loopback nếu agent có ngoại lệ localhost)."""
    base = sb_cfg.get("allowed_domains")
    out = [str(x) for x in (base if base is not None else DEFAULT_ALLOWED_DOMAINS)]
    ov = overrides or {}
    out += [str(x) for x in ov.get("allow_domains") or []]
    out += [str(x) for x in ov.get("mcp_domains") or []]
    if ov.get("allow_localhost"):
        out += ["localhost", "127.0.0.1", "[::1]"]
    return list(dict.fromkeys(x for x in out if x))


def sandbox_settings(hub_home: Path, socket: Path, sb_cfg: dict[str, Any], *, cwd: Path | None = None,
                     overrides: dict[str, Any] | None = None, confine: Any = None) -> dict[str, Any]:
    """Khoá `sandbox` cho settings.json của run (Claude Code ≥ 2.1.302). Thuần ngoài việc liệt kê thư mục HUB_HOME."""
    from ..auth import all_token_paths
    from .policy import package_dir

    home = Path(hub_home)
    homes = list(dict.fromkeys([str(home), os.path.realpath(home)]))
    deny_w: list[str] = []
    for h in homes:
        hp = Path(h)
        names = set(HUB_WRITE_DENY_NAMES)
        try:
            names |= {e.name for e in hp.iterdir() if e.name != "agents"}
        except OSError:
            pass
        deny_w += [str(hp / n) for n in sorted(names)]
        deny_w += [f"{hp}/agents/*/{n}" for n in AGENT_WRITE_DENY_NAMES]
        try:
            for a in (hp / "agents").iterdir():
                if not a.is_dir():
                    continue
                for e in a.iterdir():
                    if e.name not in AGENT_HOME_KEEP:
                        deny_w.append(str(e))
                deny_w += [str(a / n) for n in AGENT_WRITE_DENY_NAMES]
        except OSError:
            pass
    toks = [str(t) for t in all_token_paths(socket)]  # L3: token người + web + mcp
    deny_w += [str(socket), *toks]
    from ..paths import socket_private_dirs

    deny_w += socket_private_dirs(socket)  # đa instance P1
    if sb_cfg.get("protect_hub_code", True):
        deny_w.append(os.path.realpath(package_dir()))
    # V2-N2: nơi đặt thứ chạy trễ/chạy khi NGƯỜI dùng shell/git/claude — ngoài run, ngoài sandbox
    uh = os.path.expanduser("~")
    deny_w += [f"{uh}/{x}" for x in (".ssh", ".gitconfig", ".config/git", ".config/systemd", ".local/share/systemd", ".config/autostart", ".config/fish", ".git-templates",
                                     "Library/LaunchAgents", "Library/LaunchDaemons", ".bashrc", ".bash_profile", ".profile", ".zshrc",
                                     ".zprofile", ".zshenv", ".zlogin", ".claude", ".claude.json", ".local/bin")]
    deny_w.append(f"{uh}/.ollama/models")  # plan-local-models §5.3: agent không ghi/ghi đè model Ollama (Modelfile SYSTEM độc = injection bền)
    deny_w += path_bin_dirs()  # MGR-1: mọi thư mục bin trên PATH thuộc $HOME (người/daemon thực thi ngoài sandbox)
    deny_w += executable_zones()  # R2-1: venv/site-packages của hub, mọi PATH, /opt/homebrew, repo hub, dotfile công cụ
    deny_w += [str(x) for x in sb_cfg.get("extra_deny_write") or []]
    deny_r: list[str] = list(toks)
    deny_r.append(os.path.expanduser("~/.ollama/id_ed25519"))  # khoá định danh Ollama (đăng nhập ollama.com)
    for h in homes:
        deny_r += [f"{h}/secrets", f"{h}/agents/*/runtime", f"{h}/mcp_server/tokens.json", f"{h}/auth", f"{h}/backups", f"{h}/filehub",
                   f"{h}/exports", f"{h}/imports", f"{h}/logs",  # L6: log hệ thống — agent không đọc log của hub
                   f"{h}/audit-archive",  # L5: audit đã lưu trữ (principal, ip, thao tác của người)
                   f"{h}/claude-config"]  # phiên claude.ai (OAuth) riêng của từng tài khoản (accounts/claude_config.py)
        try:
            for a in (Path(h) / "agents").iterdir():
                deny_r.append(str(a / "runtime"))
        except OSError:
            pass
    if sb_cfg.get("deny_git_credentials", True):  # R2-2: không cho đọc thông tin xác thực git/forge → không push được
        uh = os.path.expanduser("~")
        deny_r += [f"{uh}/{x}" for x in (".ssh", ".git-credentials", ".config/git/credentials", ".config/gh", ".config/hub", ".netrc",
                                         ".docker/config.json", ".config/glab-cli", ".npmrc", ".pypirc", "Library/Keychains")]
    # đổi tên cfharness: home mặc định KHÔNG phải home đang dùng (cũ hoặc mới) — chặn cả đọc lẫn ghi
    others = other_default_homes(home)
    deny_w += others
    deny_r += others
    if not IS_WINDOWS:  # tổng quan máy (admin_overview.py): thư mục trạng thái chung của mọi hub — agent không đọc/ghi (giả mạo/do thám)
        from .classifier import admin_roots  # + dữ liệu/cấu hình hệ cổng đăng nhập (portal.db, khoá ký handoff — realm/paths.py)

        deny_w += list(admin_roots())
        deny_r += list(admin_roots())
    from ..desktop_app import app_data_dirs  # C6: thư mục dữ liệu app desktop (cookie phiên WebView, token directory) — không đọc/ghi

    deny_w += app_data_dirs()
    deny_r += app_data_dirs()
    from ..claude_files import deny_read_paths  # PR1 plan-mcp-claude-native: ~/.claude.json*, .credentials.json, claude-config/ — không đọc

    deny_r += deny_read_paths(home)
    lanes = lane_tree_dirs(home, cwd=cwd)  # cây lane của run khác — không đọc/ghi
    deny_w += lanes
    deny_r += lanes
    deny_r += [str(x) for x in sb_cfg.get("extra_deny_read") or []]
    socks = [str(x) for x in sb_cfg.get("allow_unix_sockets") or []]
    if sb_cfg.get("allow_ssh_agent", False) and os.environ.get("SSH_AUTH_SOCK"):
        socks.append(os.environ["SSH_AUTH_SOCK"])
    bad = {str(socket), os.path.realpath(socket)}
    socks = [x for x in dict.fromkeys(socks) if x not in bad and os.path.realpath(x) not in bad]
    if IS_WINDOWS:  # Windows: thống nhất `/` trước khi so tiền tố với cwd (POSIX: không đổi gì)
        deny_w, deny_r, socks = [sb_path(x) for x in deny_w], [sb_path(x) for x in deny_r], [sb_path(x) for x in socks]
    if cwd is not None:  # gỡ chặn ghi workspace của chính run (vd bản sao home của eval) — NHƯNG không gỡ vùng bảo vệ cố định (MGR-1b)
        cw = {sb_path(cwd).rstrip("/"), sb_path(os.path.realpath(cwd)).rstrip("/")}
        fixed = {sb_path(p).rstrip("/") for p in fixed_protected_dirs(home, Path(socket), sb_cfg)}
        deny_w = [p for p in deny_w if p.rstrip("/") in fixed or not any(c == p.rstrip("/") or c.startswith(p.rstrip("/") + "/") for c in cw)]
    # Windows: sandbox chưa có (gate tắt) — `failIfUnavailable: true` làm CLI từ chối MỌI run; chỉ bật khi người đặt rõ
    # `guard.sandbox.fail_if_unavailable_windows: true` (khi Claude Code mở sandbox Windows)
    fail = bool(sb_cfg.get("fail_if_unavailable_windows", False)) if IS_WINDOWS else bool(sb_cfg.get("fail_if_unavailable", True))
    sb: dict[str, Any] = {
        "enabled": True,
        "failIfUnavailable": fail,
        "autoAllowBashIfSandboxed": False,  # giữ nguyên luồng quyền: hook guard vẫn quyết từng lệnh
        "allowUnsandboxedCommands": False,  # bỏ qua `dangerouslyDisableSandbox` của model
        "filesystem": {"denyWrite": list(dict.fromkeys(deny_w)), "denyRead": list(dict.fromkeys(deny_r))},
        "network": {"allowedDomains": network_domains(sb_cfg, overrides)},
    }
    aw = [str(x) for x in sb_cfg.get("extra_allow_write") or []]
    if aw:
        sb["filesystem"]["allowWrite"] = aw
    if socks:
        sb["network"]["allowUnixSockets"] = socks
    if (overrides or {}).get("allow_localhost"):
        # ngoại lệ THEO AGENT do người đặt (spike 2.1.302): `allowLocalBinding` cho bind/listen cổng local VÀ kết nối loopback
        # (127.0.0.1/::1, kể cả curl qua proxy). KHÔNG nới filesystem, KHÔNG mở Unix socket (hub.sock vẫn bị chặn — đã kiểm thật).
        sb["network"]["allowLocalBinding"] = True
    if confine is not None:  # P2: giam đọc trong W (denyRead $HOME + allowRead W/toolchain/workspace hub — spike 2.1.319)
        from ..confine import apply_sandbox

        sb = apply_sandbox(sb, confine, home, cwd=cwd, extra=aw)
    return sb


def build_settings(base: dict[str, Any], *, run_id: str, socket: Path, policy_dir: Path, guard_cfg: dict[str, Any], approval_timeout_s: float,
                   cwd: Path | None = None, sandbox_overrides: dict[str, Any] | None = None, hook: bool = True, trust_full: bool = False,
                   confine: Any = None) -> dict[str, Any]:
    """`hook=False` (guard.enabled=false): bỏ hook PreToolUse (không phân loại/hỏi duyệt) nhưng GIỮ `permissions.deny` tĩnh + sandbox OS.
    `trust_full` (agent người đặt trust full): GIỮ hook (guard cho phép mọi thứ nhưng vẫn ghi audit, ESTOP vẫn chặn), BỎ `permissions.deny`
    tĩnh của hub và sandbox OS (`sandbox.enabled=false` để Bash không bị bọc).
    `confine` (`confine.Confine`, workspace.confine.root đặt): phần GIAM trong W luôn giữ — kể cả trust_full (Q4) và
    guard.sandbox.enabled=false: sandbox chỉ-giam (đọc/ghi trong W, mạng mở) + `permissions.deny` anh em của W."""
    s = dict(base)
    if hook:
        cli_t, rpc_t = hook_timeouts(guard_cfg, approval_timeout_s)
        hooks = dict(s.get("hooks") or {})
        pre = list(hooks.get("PreToolUse") or [])
        pre.append({"matcher": "*", "hooks": [{"type": "command", "command": hook_command(run_id, socket, rpc_t, guard_cfg), "timeout": cli_t}]})
        hooks["PreToolUse"] = pre
        s["hooks"] = hooks
    hub_home = Path(policy_dir).parent
    sb_cfg0 = dict(guard_cfg.get("sandbox") or {})
    if confine is not None:
        from ..confine import permission_deny_rules, read_roots

        conf_deny = permission_deny_rules(confine, read_roots(confine, hub_home, cwd=cwd))
    if trust_full:
        perms = dict(s.get("permissions") or {})
        # dữ liệu của user KHÁC / phiên đăng nhập của app desktop: không phải quyền của người này để trao
        perms["deny"] = list(perms.get("deny") or []) + admin_shared_deny_rules() + app_data_deny_rules() + claude_files_deny_rules(hub_home)
        s["permissions"] = perms
        if confine is None:
            s["sandbox"] = {"enabled": False}
            return s
        from ..confine import confine_only_sandbox

        perms = dict(s.get("permissions") or {})
        perms["deny"] = list(perms.get("deny") or []) + conf_deny
        s["permissions"] = perms
        s["sandbox"] = confine_only_sandbox(confine, hub_home, Path(socket), sb_cfg0, cwd=cwd)
        return s
    perms = dict(s.get("permissions") or {})
    user_prot = protected_write_paths(hub_home)  # R2-2: tài nguyên NGƯỜI khai báo (vd `.next` prod) → chặn tĩnh tool ghi + sandbox
    perms["deny"] = (list(perms.get("deny") or []) + policy_deny_rules(policy_dir) + secret_read_deny_rules(hub_home, Path(socket))
                     + exec_zone_deny_rules() + [f"{t}(/{rule_path(p)}{suf})" for p in user_prot for t in FILE_TOOLS for suf in ("/**", "")]
                     + credential_deny_rules() + admin_shared_deny_rules() + app_data_deny_rules() + claude_files_deny_rules(hub_home)
                     + (conf_deny if confine is not None else []))
    s["permissions"] = perms
    sb_cfg = sb_cfg0
    if not sb_cfg.get("enabled", True) and confine is not None:
        from ..confine import confine_only_sandbox

        s["sandbox"] = confine_only_sandbox(confine, hub_home, Path(socket), sb_cfg, cwd=cwd)
    elif sb_cfg.get("enabled", True):
        user_sb = dict(s.get("sandbox") or {}) if isinstance(s.get("sandbox"), dict) else {}
        user_sb.pop("excludedCommands", None)  # lệnh loại khỏi sandbox = lỗ — không nhận từ cấu hình
        sb_cfg = {**sb_cfg, "extra_deny_write": list(sb_cfg.get("extra_deny_write") or []) + user_prot}
        ours = sandbox_settings(hub_home, Path(socket), sb_cfg, cwd=cwd, overrides=sandbox_overrides, confine=confine)
        fs = dict(user_sb.get("filesystem") or {})
        for k in ("denyWrite", "denyRead", "allowRead"):
            if k not in ours["filesystem"]:
                continue
            ours["filesystem"][k] = list(dict.fromkeys(list(fs.get(k) or []) + ours["filesystem"][k]))
        if fs.get("allowWrite"):
            ours["filesystem"]["allowWrite"] = list(dict.fromkeys(list(fs["allowWrite"]) + ours["filesystem"].get("allowWrite", [])))
        s["sandbox"] = {**user_sb, **ours, "filesystem": {**fs, **ours["filesystem"]}}
    return s


# ---------------------------------------------------------------------------- extra_args (H-18)
_BYPASS_RE = re.compile(r"^--(allow-)?dangerously-skip-permissions(=.*)?$")
_OVERRIDE_FLAGS = ("--settings", "--setting-sources", "--permission-prompt-tool", "--mcp-config", "--strict-mcp-config",
                   "--dangerously-load-development-channels", "--plugin-dir", "--add-dir", "--allowedTools", "--allowed-tools", "--disallowedTools",
                   "--disallowed-tools", "--tools", "--bare")


# plan-local-models PR1: run provider ollama / local_only — cờ đổi endpoint/model/cấu hình bị chặn KỂ CẢ khi guard tắt (settings có thể
# mang env ANTHROPIC_BASE_URL/apiKeyHelper; --model/--fallback-model đổi model ra ngoài provider đã ghim)
_PROVIDER_LOCKED_FLAGS = ("--settings", "--setting-sources", "--model", "--fallback-model")


def check_extra_args(extra: list[str], workspace_kind: str, *, guard_on: bool = True, provider_locked: bool = False) -> str | None:
    """Trả lý do từ chối nếu `extra_args` lách NFR-15 / ghi đè cấu hình an toàn của hub; None nếu hợp lệ.
    - Mọi biến thể `--dangerously-skip-permissions` / `--allow-dangerously-skip-permissions` → luôn chặn.
    - `--permission-mode bypassPermissions` (kể cả `=`) → chặn trên workspace `dir` (repo thật).
    - Cờ ghi đè settings/hook/MCP/quyền tool của hub → chặn khi guard bật (hub tự sinh các cờ này).
    - `provider_locked` (run provider ollama / local_only): `--settings`, `--setting-sources`, `--model`, `--fallback-model` → luôn chặn."""
    toks = [str(x) for x in extra]
    for i, t in enumerate(toks):
        tl = t.strip()
        if _BYPASS_RE.match(tl):
            return f"extra_args không được chứa {tl} (NFR-15)"
        if provider_locked and (tl in _PROVIDER_LOCKED_FLAGS or any(tl.startswith(f + "=") for f in _PROVIDER_LOCKED_FLAGS)):
            return f"extra_args không được chứa {tl.split('=', 1)[0]} với run provider ollama/local_only (đổi endpoint/model ngoài provider đã ghim)"
        if tl.startswith("--permission-mode"):
            val = tl.split("=", 1)[1] if "=" in tl else (toks[i + 1] if i + 1 < len(toks) else "")
            if val.strip().lower() == "bypasspermissions" and workspace_kind not in ("scratch", "worktree"):
                return "extra_args: --permission-mode bypassPermissions bị từ chối trên workspace dir (NFR-15)"
        if guard_on and (tl in _OVERRIDE_FLAGS or any(tl.startswith(f + "=") for f in _OVERRIDE_FLAGS)):
            return f"extra_args không được ghi đè cờ an toàn do hub sinh ({tl.split('=', 1)[0]})"
    return None


def guard_mcp_entry(run_id: str, socket: Path, hub_home: Path, guard_cfg: dict[str, Any], mcp_tool_timeout_ms: int) -> dict[str, Any]:
    rpc_t = max(30, int(mcp_tool_timeout_ms / 1000) - 30)
    py, py_env = child_python(guard_cfg)
    return {
        "type": "stdio",
        "command": py,
        "args": ["-I", "-m", "cfharness.guard.mcp_guard", "--run", run_id, "--socket", str(socket), "--timeout", str(rpc_t)],
        "env": {**py_env, "CFHARNESS_HOME": str(hub_home)},
    }


# ---------------------------------------------------------------------------- mẫu tĩnh kiểu CLI
_RULE = re.compile(r"^([A-Za-z0-9_\-*]+)(?:\((.*)\))?$", re.S)


def pattern_matches(pattern: str, tool_name: str, tool_input: dict[str, Any] | None) -> bool:
    """Luật quyền kiểu Claude Code: `Tool`, `Tool(prefix:*)`, `Tool(exact)` — đủ để biết luật nào chặn thao tác đã duyệt.
    Bash: so với từng lệnh con (CLI tách `&&`/`;`/`|`) và cả lệnh đầy đủ."""
    m = _RULE.match(pattern.strip())
    if not m:
        return False
    tool, spec = m.group(1), m.group(2)
    if tool != tool_name and not (tool.endswith("*") and tool_name.startswith(tool[:-1])):
        return False
    if spec is None or spec in ("", "*"):
        return True
    ti = tool_input or {}
    if tool_name == "Bash":
        cmd = re.sub(r"\s+", " ", str(ti.get("command") or "")).strip()
        parts = [cmd] + [p.strip() for p in re.split(r"&&|\|\||;|\||\n", cmd) if p.strip()]
        if spec.endswith(":*"):
            pre = spec[:-2]
            return any(p == pre or p.startswith(pre + " ") or p.startswith(pre) for p in parts)
        return any(p == spec for p in parts)
    target = _posix_form(str(ti.get("file_path") or ti.get("notebook_path") or ti.get("path") or ""))
    if spec.startswith("//"):
        spec = spec[1:]
    if spec.endswith("/**"):
        return target == spec[:-3] or target.startswith(spec[:-3] + "/")
    return target == spec


# macOS: LibreOffice treo vô hạn trong sandbox của run (cần WindowServer + socket IPC ở /tmp — office/__init__.py), và Bash hết giờ chỉ
# giết wrapper `/bin/sh` → `soffice` mồ côi treo mãi. Chặn thẳng để agent dùng tool hub-self `office_convert` (system prompt có nhắc).
OFFICE_DISALLOWED_DARWIN = ("Bash(soffice:*)", "Bash(libreoffice:*)", "Bash(/Applications/LibreOffice.app/Contents/MacOS/soffice:*)",
                            "Bash(/opt/homebrew/bin/soffice:*)", "Bash(unoconv:*)")


def static_disallowed(guard_cfg: dict[str, Any]) -> list[str]:
    out = [str(x) for x in guard_cfg.get("static_disallowed_tools") or []]
    if sys.platform == "darwin" and guard_cfg.get("block_soffice", True):
        out += [x for x in OFFICE_DISALLOWED_DARWIN if x not in out]
    return out


def strip_for_tickets(patterns: list[str], tickets: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Bỏ các mẫu deny khớp thao tác đã được người duyệt (vé chưa dùng). Trả (giữ lại, đã bỏ)."""
    keep, removed = [], []
    for p in patterns:
        if any(pattern_matches(p, t["tool_name"], t.get("tool_input") if isinstance(t.get("tool_input"), dict) else {}) for t in tickets):
            removed.append(p)
        else:
            keep.append(p)
    return keep, removed
