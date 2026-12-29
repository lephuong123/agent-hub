"""Workspace ghi thẳng vào repo thật (FR-RT-12, Q-06): khoá theo repo, checkpoint trước run, diff sau run, `run revert`.

- **Khoá** (`WorkspaceLocks`, thay bản tối thiểu `guard/locks.py` của M1-B, giữ nguyên giao diện): khoá = GỐC REPO git
  (`git rev-parse --show-toplevel`) chứa cwd; thư mục không phải git → realpath của cwd. Gắn với SESSION nên run
  `waiting_human` giữ khoá qua lần dừng tiến trình, run resume kế thừa (Q-21). Run chỉ đọc không lấy khoá
  (`RunManager.lock_keys`). Luồng A workspace song song: một hàm tính khoá (`WorkspaceLocks.keys_for`) cho run lẫn task
  (`task_lock_target`); kind `worktree` → thư mục worktree của `claude --worktree`; run giữ thêm khoá mỗi `extra_write_roots`;
  khoá của session không còn run sống / `waiting_human` quá `guard.lock_waiting_ttl_s` tự gỡ; thư mục không phải git khoá cả cây con.
- **Checkpoint** (`take_checkpoint`): repo git → `HEAD`, nhánh, danh sách file chưa commit (kể cả untracked) + bản sao
  nội dung của chúng (để phân biệt thay đổi của người với của run). KHÔNG commit, KHÔNG stash, KHÔNG đổi gì trong repo.
  Thư mục thường → danh sách file (size, mtime).
- **Diff** (`compute_diff`): file có nội dung khác trạng thái trước run = file run đã sửa (thêm/sửa/xoá); lưu bản trước/sau
  (blob theo sha256 trong `HUB_HOME/checkpoints/<run_id>/blobs/`) + patch unified (`diff.patch`). Có trần: `workspace.diff_max_files`
  file, `workspace.diff_timeout_s` giây, huỷ được giữa chừng → `incomplete` (không hoàn tác được). File CHƯA track trong
  `node_modules`/`node_modules.*` bị bỏ qua ở cả checkpoint lẫn diff (file đã track luôn được tính).
- **Revert** (`revert`): chỉ khi MỌI file của run vẫn đúng như lúc run kết thúc; nếu có file bị sửa tiếp → `Conflict`
  liệt kê file, không ghi đè gì. Run đã tạo commit → chỉ khôi phục nội dung file, không đổi HEAD (cảnh báo).
  Thư mục không phải git → không hoàn tác được (chỉ có danh sách file).
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

from .errors import Conflict, HubError
from .guard.locks import RepoLocks, is_tree_key
from .oscompat import IS_WINDOWS, kill_tree, no_window_kwargs

log = logging.getLogger(__name__)

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", ".tox", "dist", "build"}
# thư mục phụ thuộc/rác: file CHƯA track bên trong không vào checkpoint/diff (`npm ci` dở để lại node_modules.old-*/.partial-* hàng chục nghìn
# file mà .gitignore `/node_modules` không che). Dấu `/` cuối: chỉ thư mục, file thường tên `node_modules.txt` vẫn tính.
JUNK_EXCLUDES = ("node_modules/", "node_modules.*/")
DIFF_TIMEOUT_S = 60.0  # mặc định của workspace.diff_timeout_s (config.DEFAULTS)
DIFF_MAX_FILES = 5_000  # mặc định của workspace.diff_max_files
PATCH_FILE_MAX_BYTES = 1_000_000  # file (bản trước hoặc sau) lớn hơn: không dựng patch — vẫn có trong danh sách và hoàn tác được
PATCH_FILE_MAX_S = 5.0  # trần thời gian difflib cho MỘT file
PATCH_TOTAL_MAX_CHARS = 20_000_000
AFTER_BLOB_MAX_FILES = 200  # chỉ `learning.signals` đọc bản SAU run, và nó bỏ qua diff quá 200 file (EDIT_DETECT_MAX_FILES) → khỏi ghi đĩa thừa
GIT_BATCH_FILES = 400  # số blob mỗi lần `git cat-file --batch`
GIT_BATCH_BYTES = 32_000_000  # …và trần tổng byte (đầu ra nằm trong RAM)
GIT_ENV = {"LC_ALL": "C", "LANG": "C", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
# R2-4 (SEC): daemon chạy git NGOÀI sandbox trên repo agent ghi được → vô hiệu khoá chạy lệnh trong .git/config
GIT_SAFE_ARGS = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.sshCommand=", "-c", "core.pager=cat",
                 "-c", "diff.external=", "-c", "core.untrackedCache=false")


FILEHUB_NO_REVERT = ("run trên thư mục chung (filehub) không hoàn tác ở hub — khôi phục bằng phiên bản/thùng rác trên Không gian số "
                     "(người thấy được mọi thay đổi ở đó)")

_EXTRA_ALLOWED_ROOTS: list[str] = []  # CHỈ test (conftest) đặt; sản phẩm luôn rỗng


def env_extra_roots() -> list[str]:
    """Gốc workspace phụ từ `CFHARNESS_EXTRA_WORKSPACE_ROOTS` — CHỈ khi `CFHARNESS_TESTING=1` (tests/conftest.py đặt; daemon
    tiến trình con của test kế thừa). Ngoài test biến này bị BỎ QUA: không ai nới được gốc workspace qua env (đa instance P1)."""
    if os.environ.get("CFHARNESS_TESTING") != "1":
        return []
    return [r for r in (os.environ.get("CFHARNESS_EXTRA_WORKSPACE_ROOTS") or "").split(os.pathsep) if r]


def validate_workspace(hub: Any, path: Any, what: str = "workspace") -> None:
    """MGR-1(a): workspace `dir` phải nằm TRONG một gốc người cho phép (`workspace.allowed_roots`, mặc định ~/Workspace +
    vùng scratch của hub) VÀ không trùng/chứa/nằm trong bất kỳ vùng bảo vệ cố định hoặc protected path nào. Cho CẢ người lẫn
    manager (người muốn ngoại lệ thì thêm root qua config). Chỉ áp cho workspace kiểu thư mục thật."""
    if path in (None, "", "scratch", "worktree"):
        return
    if isinstance(path, dict):
        if path.get("kind") in ("scratch", "worktree") and not path.get("path"):
            return
        path = path.get("path")
    if not path:
        return
    if str(path).startswith("filehub:"):  # thư mục chung Không gian số → kiểm đường dẫn cục bộ đã giải
        fh = getattr(hub, "filehub", None)
        if fh is None:
            raise HubError(f"{what}: thư mục chung (filehub) chưa bật")
        if fh.lane_target(str(path)) is not None:
            return  # cổng cfharness: không bản sao — cây dựng trong vùng làm việc của agent lúc run chạy (filehub/lane/)
        fh.resolve_ref(str(path))  # luôn ném lỗi có giải thích (thư mục đồng bộ cũ cần chuyển / tên sai)
        return
    from .guard.runtime import fixed_protected_dirs

    try:
        p = Path(str(path)).expanduser().resolve()
    except (OSError, RuntimeError):
        raise HubError(f"{what}: đường dẫn không hợp lệ: {path!r}")
    hh = hub.paths.home.resolve()
    uh = Path(os.path.expanduser("~")).resolve()
    from . import confine as _confine

    conf = _confine.of_hub(hub)
    if conf is not None:  # P2: giam trong W — chỉ W + vùng làm việc của hub (bỏ qua allowed_roots và gốc test)
        croots = _confine.allowed_workspace_roots(hub, conf)
        if not any(p == r or p.is_relative_to(r) for r in croots):
            raise HubError(f"{what} '{p}' nằm ngoài workspace được giam ({conf.root}) — workspace.confine.root (chỉ người đổi)", code=-32003)
    # gốc cho phép: cấu hình + vùng scratch/workspace của hub + worktree của hub
    roots: list[Path] = []
    try:
        for r in hub.config.get("workspace.allowed_roots") or []:
            roots.append(Path(str(r)).expanduser().resolve())
    except KeyError:
        pass
    if not roots:
        roots = [uh / "Workspace"]
    if conf is not None:
        roots.append(Path(conf.root))
    roots += [hh / "agents", hh / "worktrees", hh / "evals", hh / "checkpoints"]
    roots += [Path(r) for r in _EXTRA_ALLOWED_ROOTS]  # test-only (conftest, cùng tiến trình); rỗng trong sản phẩm
    roots += [Path(r).expanduser().resolve() for r in env_extra_roots()]  # test-only (CFHARNESS_TESTING=1)
    if not any(p == r or p.is_relative_to(r) for r in roots):
        raise HubError(f"{what} '{p}' không nằm trong gốc workspace cho phép ({', '.join(str(r) for r in roots)}). "
                       f"Người có thể thêm gốc: `cfharness config set workspace.allowed_roots '[...]'`", code=-32003)
    # không trùng/chứa/nằm trong vùng bảo vệ cố định
    socket = hub.paths.socket
    sb_cfg = {}
    try:
        sb_cfg = (hub.config.get("guard") or {}).get("sandbox") or {}
    except KeyError:
        pass
    for region in fixed_protected_dirs(hh, socket, sb_cfg):
        if "*" in region:
            import fnmatch

            if fnmatch.fnmatchcase(str(p), region) or fnmatch.fnmatchcase(str(p), region + "/*"):
                raise HubError(f"{what} '{p}' là/nằm trong vùng bảo vệ ({region})", code=-32003)
            continue
        rp = Path(region)
        if p == rp or p.is_relative_to(rp) or rp.is_relative_to(p):
            raise HubError(f"{what} '{p}' trùng/chứa/nằm trong vùng bảo vệ ({region})", code=-32003)
    # protected path do người khai báo (dotenv, ssh, repo nhánh…)
    try:
        from .guard.classifier import protected_path

        ctx = hub.guard.context_for(None, cwd=str(p) if p.is_dir() else None)
        under = ctx.policy.protected_under(str(p))
        # tài nguyên NGƯỜI khai báo nằm BÊN TRONG workspace (vd `<repo>/.next` prod) là hợp lệ — đã được chặn riêng
        r = protected_path(ctx, str(p), "write") or (under if under is not None and under.builtin else None)
        if r is not None:
            raise HubError(f"{what} '{p}' là/chứa tài nguyên được bảo vệ ({r.selector})", code=-32003)
    except HubError:
        raise
    except Exception:  # pragma: no cover
        log.warning("workspace: kiểm tài nguyên bảo vệ lỗi — bỏ qua kiểm này", exc_info=True)


# ============================================================================ git helpers
def _git(cwd: str | Path, *args: str, check: bool = False, binary: bool = False) -> subprocess.CompletedProcess:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(["git", *GIT_SAFE_ARGS, "-C", str(cwd), *args], capture_output=True, timeout=60, env=env, check=check,
                          encoding=None if binary else "utf-8", errors=None if binary else "replace", **no_window_kwargs())  # git xuất UTF-8; Windows mặc định cp1252


class BudgetExceeded(Exception):
    """Việc checkpoint/diff phải dừng sớm. `reason`: `time` (hết giờ) | `cancelled` (người huỷ/ESTOP) | `files` (chạm trần file)."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"dừng sớm: {reason}")
        self.reason = reason


class Budget:
    """Ngân sách thời gian + cờ huỷ hợp tác (thread không giết được): vòng lặp gọi `check()` ở mỗi bước."""

    def __init__(self, timeout_s: float | None = None, cancel: Any = None) -> None:
        self.deadline = None if timeout_s is None else time.monotonic() + float(timeout_s)
        self.cancel = cancel  # threading.Event | None

    def check(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise BudgetExceeded("cancelled")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise BudgetExceeded("time")


def _git_run(cwd: str | Path, *args: str, budget: Budget, stdin: bytes | None = None) -> bytes:
    """git (cùng cờ/env an toàn với `_git`) trả stdout thô; lỗi → HubError; hết ngân sách/huỷ → giết cây tiến trình, `BudgetExceeded`.
    stdin qua file tạm: trên Windows `communicate(input)` ghi pipe đồng bộ nên git treo là treo theo. Giết CẢ CÂY vì `git.exe` trên
    Windows có thể chỉ là vỏ — con của nó giữ pipe mở."""
    budget.check()
    group = {} if IS_WINDOWS else {"start_new_session": True}
    with tempfile.TemporaryFile() as f:
        if stdin is not None:
            f.write(stdin)
            f.seek(0)
        proc = subprocess.Popen(["git", *GIT_SAFE_ARGS, "-C", str(cwd), *args], stdin=f, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env={**os.environ, **GIT_ENV}, **group, **no_window_kwargs())
        while True:
            try:
                out, err = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                try:
                    budget.check()
                except BudgetExceeded:
                    kill_tree(proc.pid)
                    try:
                        proc.kill()
                        proc.communicate(timeout=1)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                    raise
    if proc.returncode != 0:
        raise HubError(f"git {' '.join(args[:2])} lỗi: {err.decode('utf-8', 'replace').strip()[:300]}")
    return out


def _split_z(out: bytes) -> list[str]:
    return [x for x in out.decode("utf-8", "replace").split("\0") if x]


LOCK_ROOT_TTL_S = 30.0
_lock_roots: dict[str, tuple[float, str | None]] = {}


def lock_git_root(path: str | Path) -> str | None:
    """`git_root` có cache ngắn (`LOCK_ROOT_TTL_S`) — CHỈ cho khoá workspace (`WorkspaceLocks.key_for`), không cho guard/chính sách.

    `key_for` chạy đồng bộ trên event loop ở mỗi lượt dispatch/khởi động run; mỗi lần là một tiến trình `git rev-parse` (Windows:
    ~0,1 s lúc rảnh, hàng giây lúc máy bận) → đứng loop (faults.log 2026-12-07: ~50 lần). Gốc repo của một thư mục gần như không đổi;
    thư mục đã biến mất không vào cache (`git_root` trả None trước khi gọi git)."""
    key = str(Path(path).expanduser())
    now = time.monotonic()
    hit = _lock_roots.get(key)
    if hit is not None and now - hit[0] < LOCK_ROOT_TTL_S and (hit[1] is None or os.path.isdir(hit[1])):
        return hit[1]
    if not os.path.isdir(key):
        _lock_roots.pop(key, None)
        return None
    r = git_root(key)
    if len(_lock_roots) > 4096:
        _lock_roots.clear()
    _lock_roots[key] = (now, r)
    return r


REPO_SCAN_DEPTH = 3
REPO_SCAN_MAX_DIRS = 1500
_repo_scan: dict[str, tuple[float, bool]] = {}


def _scan_for_repo(top: str) -> bool:
    """Quét có trần tìm thư mục con có `.git` (thư mục hoặc file). Bỏ thư mục ẩn, `SKIP_DIRS`, symlink. Hết trần → True."""
    seen = 0
    frontier = [top]
    for _depth in range(REPO_SCAN_DEPTH):
        nxt: list[str] = []
        for d in frontier:
            try:
                with os.scandir(d) as it:
                    entries = list(it)
            except OSError:
                continue
            for e in entries:
                if e.name.startswith(".") or e.name in SKIP_DIRS:
                    continue
                try:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                seen += 1
                if seen > REPO_SCAN_MAX_DIRS:
                    return True  # không biết chắc → coi như đa repo (khoá lười, mịn hơn — mọi lần ghi vẫn lấy khoá)
                if os.path.lexists(os.path.join(e.path, ".git")):
                    return True
                nxt.append(e.path)
        frontier = nxt
        if not frontier:
            break
    return False


def contains_git_repo(path: str | Path) -> bool:
    """Thư mục KHÔNG phải repo `path` có chứa repo git bên dưới không ("đa repo" — khoá lười theo repo con, B1 2026-12). Quét có trần
    (`REPO_SCAN_DEPTH`, `REPO_SCAN_MAX_DIRS`; hết trần → True), cache `LOCK_ROOT_TTL_S` như `lock_git_root` (gọi trên event loop)."""
    key = os.path.normcase(os.path.realpath(os.path.expanduser(str(path))))
    now = time.monotonic()
    hit = _repo_scan.get(key)
    if hit is not None and now - hit[0] < LOCK_ROOT_TTL_S:
        return hit[1]
    r = os.path.isdir(key) and not os.path.lexists(os.path.join(key, ".git")) and _scan_for_repo(key)
    if len(_repo_scan) > 4096:
        _repo_scan.clear()
    _repo_scan[key] = (now, r)
    return r


def workspace_default_warning(store: Any, agent: dict[str, Any]) -> str | None:
    """Cảnh báo ngắn cho trang agent / `agent show` khi `workspace_default` làm các run xếp hàng (B3 2026-12): thư mục cha chứa nhiều repo
    (khoá lười theo repo lúc ghi), hoặc repo dùng chung với agent khác (mọi run ghi chạy lần lượt). None = không có gì đáng báo."""
    wd = str(agent.get("workspace_default") or "")
    if not wd or wd.startswith("filehub:"):
        return None
    p = os.path.realpath(os.path.expanduser(wd))
    if not os.path.isdir(p):
        return None
    root = lock_git_root(p)
    if root is None:
        if contains_git_repo(p):
            return ("Thư mục làm việc mặc định là thư mục cha chứa nhiều repo: run khoá từng repo khi ghi vào, hai run ghi cùng một repo sẽ "
                    "có một run bị báo bận. Nên giao việc kèm thư mục repo cụ thể.")
        return None
    others = []
    for a in store.list_agents():
        if a.get("id") == agent.get("id") or not a.get("workspace_default") or str(a["workspace_default"]).startswith("filehub:"):
            continue
        q = os.path.realpath(os.path.expanduser(str(a["workspace_default"])))
        if os.path.isdir(q) and lock_git_root(q) == root:
            others.append(str(a["id"]))
    if others:
        return (f"Thư mục làm việc mặc định là repo dùng chung với agent {', '.join(others[:3])}"
                f"{' …' if len(others) > 3 else ''}: các run ghi vào repo này chạy lần lượt. Để trống (mỗi run một thư mục tạm riêng) "
                "hoặc giao việc kèm worktree.")
    return None


def git_root(path: str | Path) -> str | None:
    p = Path(path).expanduser()
    if not p.is_dir():
        return None
    try:
        r = _git(p, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return os.path.realpath(r.stdout.strip())


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


# ============================================================================ vòng đời worktree (luồng B — docs/dev-notes/workspace-parallel.md)
WORKTREE_SLUG_MAX = 40
DEPS_MODES = ("link", "install", "none")
LOCKFILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml")
LONGPATHS_WARNING = ("Windows: git chưa bật core.longpaths — file có đường dẫn dài hơn 260 ký tự trong worktree (checkout, node_modules) "
                     "sẽ lỗi. Người bật: `git config --global core.longpaths true` (hub không tự đổi cấu hình của người)")


def worktree_slug(repo_name: str, branch: str) -> str:
    """Tên thư mục worktree mặc định: `<repo>-<nhánh đã làm sạch, ≤40 ký tự>-<sha1(nhánh)[:6]>`. Hậu tố băm theo TÊN NHÁNH GỐC nên
    hai nhánh làm sạch ra cùng chuỗi (`a/b` và `a-b`, hay hai nhánh dài chung 40 ký tự đầu) vẫn ra hai thư mục khác nhau."""
    clean = "".join(c if (c.isascii() and c.isalnum()) or c in "-_." else "-" for c in branch)
    while "--" in clean:
        clean = clean.replace("--", "-")
    clean = clean.strip("-.")[:WORKTREE_SLUG_MAX].strip("-.") or "wt"
    return f"{repo_name}-{clean}-{hashlib.sha1(branch.encode('utf-8')).hexdigest()[:6]}"


def longpaths_warning(root: str | Path, *, windows: bool | None = None) -> str | None:
    """Cảnh báo (chuỗi) khi chạy trên Windows mà `core.longpaths` của repo chưa bật; None nếu không cần. CHỈ đọc cấu hình — không đổi.
    Đọc cả cấu hình system (Git for Windows hay đặt `core.longpaths` ở đó) nên bỏ `GIT_CONFIG_NOSYSTEM` cho riêng lệnh này."""
    if not (IS_WINDOWS if windows is None else windows):
        return None
    env = {**os.environ, **GIT_ENV}
    env.pop("GIT_CONFIG_NOSYSTEM", None)
    try:
        r = subprocess.run(["git", *GIT_SAFE_ARGS, "-C", str(root), "config", "--bool", "--get", "core.longpaths"], capture_output=True,
                           timeout=30, env=env, encoding="utf-8", errors="replace", **no_window_kwargs())
    except (OSError, subprocess.TimeoutExpired):
        return LONGPATHS_WARNING
    return None if r.stdout.strip() == "true" else LONGPATHS_WARNING


def _head_name(root: str) -> str | None:
    """Nhánh hiện tại của checkout `root` (HEAD tách rời → sha)."""
    head, branch = _head(root)
    return branch or head


def _is_link(p: str | Path) -> bool:
    return os.path.islink(p) or os.path.isjunction(p)


def _make_dir_link(target: Path, link: Path) -> None:
    """Liên kết thư mục `link` → `target`: Windows = junction (không cần quyền admin/Developer Mode), POSIX = symlink."""
    if IS_WINDOWS:
        try:
            import _winapi  # type: ignore[import-not-found]

            _winapi.CreateJunction(str(target), str(link))
            return
        except (ImportError, AttributeError):
            pass
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, timeout=30, encoding="utf-8",
                           errors="replace", **no_window_kwargs())
        if r.returncode != 0 or not _is_link(link):
            raise OSError(f"mklink /J thất bại: {(r.stderr or r.stdout).strip()[:200]}")
        return
    os.symlink(str(target), str(link), target_is_directory=True)


def _unlink_dir_link(p: str | Path) -> None:
    """Gỡ CHÍNH liên kết (junction/symlink), không bao giờ đi theo nó (thư mục đích giữ nguyên)."""
    p = str(p)
    if os.path.isjunction(p):
        os.rmdir(p)  # junction: rmdir gỡ điểm reparse, không đụng nội dung đích
    elif os.path.islink(p):
        try:
            os.unlink(p)
        except (IsADirectoryError, PermissionError):  # Windows: symlink thư mục gỡ bằng rmdir
            os.rmdir(p)
    if _is_link(p):
        raise OSError(f"không gỡ được liên kết {p}")


def _deps_mismatch(wt: Path, repo: Path) -> tuple[str | None, str | None]:
    """(lý do khác, lockfile) — lý do None = `package.json` và lockfile giống hệt từng byte với repo chính."""
    try:
        if (wt / "package.json").read_bytes() != (repo / "package.json").read_bytes():
            return "package.json khác repo chính", None
    except OSError:
        return "repo chính không có package.json", None
    found = None
    for name in LOCKFILES:
        a, b = wt / name, repo / name
        if a.is_file() != b.is_file():
            return f"{name} chỉ có ở một bên", None
        if a.is_file():
            try:
                if a.read_bytes() != b.read_bytes():
                    return f"{name} khác repo chính", None
            except OSError as e:
                return f"không đọc được {name}: {e}"[:200], None
            found = found or name
    if found is None:
        return "không có lockfile (package-lock.json / yarn.lock / pnpm-lock.yaml)", None
    return None, found


def _ensure_ignored(wt: Path, name: str) -> bool:
    """Liên kết `name` phải bị git bỏ qua (không thì agent `git add` nhầm nó và worktree luôn "bẩn"). Mẫu `node_modules/` không khớp
    symlink trên POSIX → thêm `/<name>` vào `info/exclude` của repo (file cục bộ, không commit). Trả True nếu đã phải thêm."""
    if _git(wt, "check-ignore", "-q", name).returncode == 0:
        return False
    common = _git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    if not common:
        return False
    ex = Path(common) / "info" / "exclude"
    line = f"/{name}"
    try:
        cur = ex.read_text(encoding="utf-8") if ex.is_file() else ""
        if line not in cur.splitlines():
            ex.parent.mkdir(parents=True, exist_ok=True)
            with ex.open("a", encoding="utf-8") as f:
                f.write(("" if not cur or cur.endswith("\n") else "\n") + line + "\n")
    except OSError:
        log.warning("worktree: không ghi được %s", ex, exc_info=True)
        return False
    return True


def link_deps(wt_path: str | Path, repo_path: str | Path, mode: str = "link", *, cache: Path | None = None) -> dict[str, Any]:
    """Phụ thuộc node của worktree mới (`workspace.deps`): `link` (mặc định) — `package.json` + lockfile giống hệt repo chính và repo
    chính đã có `node_modules` → liên kết `node_modules` sang đó (junction Windows / symlink POSIX); khác → `needs_install=true` (agent
    chạy `npm ci`). `install` → luôn `needs_install`. `none` → không làm gì. Không phải dự án node (không có package.json) → `node=false`.
    Trả dict `deps` ghi vào metadata worktree."""
    mode = mode if mode in DEPS_MODES else "link"
    wt, repo = Path(wt_path), Path(repo_path)
    out: dict[str, Any] = {"mode": mode, "node": (wt / "package.json").is_file(), "linked": False, "needs_install": False}
    if not out["node"] or mode == "none":
        return out
    if mode == "install":
        out.update(needs_install=True, reason="workspace.deps=install")
        return out
    nm, main_nm = wt / "node_modules", repo / "node_modules"
    if _is_link(nm):
        out.update(linked=True, target=os.path.realpath(nm))
        return out
    if nm.exists():
        out["reason"] = "worktree đã có node_modules riêng"
        return out
    why, lockfile = _deps_mismatch(wt, repo)
    if why is None and not main_nm.is_dir():
        why = "repo chính chưa có node_modules"
    if why is not None:
        hit = _cache_hit(wt, cache)
        if hit is not None:  # lockfile khác repo chính nhưng cache dùng chung đã có bản cài khớp (deps_cache.py) → liên kết, không cài
            try:
                _make_dir_link(hit, nm)
            except OSError as e:
                out.update(needs_install=True, reason=f"không tạo được liên kết node_modules: {e}"[:200])
                return out
            out.update(linked=True, target=str(hit), cache=True)
            if _ensure_ignored(wt, "node_modules"):
                out["excluded"] = True
            return out
        out.update(needs_install=True, reason=why)
        return out
    target = Path(os.path.realpath(main_nm))
    try:
        _make_dir_link(target, nm)
    except OSError as e:
        out.update(needs_install=True, reason=f"không tạo được liên kết node_modules: {e}"[:200])
        return out
    out.update(linked=True, target=str(target), lockfile=lockfile)
    if _ensure_ignored(wt, "node_modules"):
        out["excluded"] = True
    return out


def _cache_hit(wt: Path, cache: Path | None) -> Path | None:
    """`node_modules` trong cache dùng chung khớp lockfile của `wt` (deps_cache.py) hoặc None. Không bao giờ cài."""
    if cache is None:
        return None
    from . import deps_cache

    try:
        lf = deps_cache.lockfile_of(wt)
        if lf is None or deps_cache.uncacheable(wt, lf) or not deps_cache._same_volume(wt, cache):
            return None
        key = deps_cache.deps_key(wt, lf)
        return (cache / key / "node_modules") if deps_cache._ready(cache, key) else None
    except OSError:
        return None


def _deps_cache_dir(hub: Any) -> Path | None:
    from . import deps_cache

    cfg = getattr(hub, "config", None)
    try:
        return deps_cache.cache_dir(cfg) if cfg is not None else None
    except Exception:  # best-effort: cấu hình hỏng không được làm hỏng việc tạo worktree
        return None


def deps_status(wt_path: str | Path, repo_path: str | Path, mode: str = "link") -> dict[str, Any]:
    """`deps` của worktree DÙNG LẠI (hub không tạo): chỉ đọc trạng thái, không tạo/gỡ liên kết."""
    wt = Path(wt_path)
    out: dict[str, Any] = {"mode": mode if mode in DEPS_MODES else "link", "node": (wt / "package.json").is_file(), "linked": False,
                           "needs_install": False}
    if not out["node"]:
        return out
    nm = wt / "node_modules"
    if _is_link(nm):
        out.update(linked=True, target=os.path.realpath(nm))
    elif not nm.exists() and out["mode"] != "none":
        out.update(needs_install=True, reason="worktree chưa có node_modules")
    return out


def _deps_mode(hub: Any) -> str:
    try:
        m = hub.config.get("workspace.deps") if hub is not None else None
    except KeyError:
        m = None
    return m if m in DEPS_MODES else "link"


def ref_collision(root: str, branch: str) -> str | None:
    """Tên nhánh `branch` không tạo được vì vướng ref có sẵn (git lưu ref như đường dẫn: không thể có cùng lúc `cfh/x` và `cfh/x/…`).
    Trả ref đang chắn (`refs/heads/…`) hoặc None. Đường B cũ dùng `cfh/<task id>`, luồng D dùng `cfh/<root id>/…` → kiểm tường minh
    trước khi tạo để báo lỗi rõ ràng (và luồng D chọn tiền tố khác) thay vì lỗi `cannot lock ref` của git."""
    parts = [x for x in str(branch).split("/") if x]
    for i in range(1, len(parts)):
        ref = "refs/heads/" + "/".join(parts[:i])
        if _git(root, "rev-parse", "--verify", "-q", ref).returncode == 0:
            return ref
    r = _git(root, "for-each-ref", "--count=1", "--format=%(refname)", f"refs/heads/{branch}/")
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip().splitlines()[0]
    return None


# Sổ worktree do HUB tạo (hub_state, chỉ `ensure_worktree_meta` ghi): {normcase(realpath): {repo, branch, base, branch_created, created_at}}.
# `owned`/`branch_created`/`branch`/`base` dùng để DỌN chỉ tin sổ này — không bao giờ tin metadata trong JSON của task (task.create
# nhận workspace từ agent, nên metadata có thể bị giả để `worktree clean` xoá nhánh chưa merge).
WORKTREE_REGISTRY_KEY = "worktrees.registry"


def _wt_key(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(str(path))))


def worktree_registry(src: Any) -> dict[str, dict[str, Any]]:
    """Đọc sổ worktree từ `Store` (state_get) hoặc kết nối sqlite (luồng phụ, chỉ đọc). Lỗi/không có → {}."""
    import json
    import sqlite3

    if src is None:
        return {}
    if isinstance(src, dict):  # sổ đã đọc sẵn
        return src
    try:
        if hasattr(src, "state_get"):
            d = src.state_get(WORKTREE_REGISTRY_KEY, {})
        else:
            r = src.execute("SELECT value FROM hub_state WHERE key=?", (WORKTREE_REGISTRY_KEY,)).fetchone()
            d = json.loads(r[0]) if r and r[0] else {}
    except (sqlite3.Error, ValueError, TypeError):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}


def registered_worktree(src: Any, path: str | Path | None) -> dict[str, Any] | None:
    if not path:
        return None
    return worktree_registry(src).get(_wt_key(path))


def register_worktree(store: Any, meta: dict[str, Any]) -> None:
    """Ghi worktree hub vừa tạo vào sổ. Dựng lại thư mục trên nhánh có sẵn (cùng đường dẫn, cùng nhánh) giữ `branch_created` cũ."""
    if store is None or not hasattr(store, "state_set") or not meta.get("path"):
        return
    reg = worktree_registry(store)
    k = _wt_key(meta["path"])
    old = reg.get(k) or {}
    bc = bool(meta.get("branch_created")) or bool(old.get("branch") == meta.get("branch") and old.get("branch_created"))
    reg[k] = {"repo": meta.get("repo"), "path": meta.get("path"), "branch": meta.get("branch"), "base": meta.get("base"),
              "branch_created": bc, "created_at": old.get("created_at") or meta.get("created_at")}
    store.state_set(WORKTREE_REGISTRY_KEY, reg)


def forget_worktree(store: Any, path: str | Path | None) -> None:
    """Bỏ worktree đã gỡ khỏi sổ (đường dẫn có thể được dùng lại cho worktree khác)."""
    if store is None or not hasattr(store, "state_set") or not path:
        return
    reg = worktree_registry(store)
    if reg.pop(_wt_key(path), None) is not None:
        store.state_set(WORKTREE_REGISTRY_KEY, reg)


def trusted_worktree_meta(src: Any, meta: dict[str, Any] | None) -> dict[str, Any]:
    """Metadata worktree (từ JSON task) với `owned`/`branch_created`/`branch`/`base` lấy từ SỔ của hub. Không có trong sổ →
    `owned=False`, `branch_created=False` (không dọn, không xoá nhánh)."""
    m = dict(meta or {})
    ent = registered_worktree(src, m.get("path"))
    if ent is None:
        m.update(owned=False, branch_created=False)
        return m
    m.update(owned=True, branch_created=bool(ent.get("branch_created")), branch=ent.get("branch") or m.get("branch"),
             base=ent.get("base"))
    return m


def ensure_worktree_meta(hub: Any, repo: str, branch: str, base: str | None = None, path: str | None = None, *,
                         deps_mode: str | None = None, validate: bool = True) -> dict[str, Any]:
    """Git worktree riêng cho một task (để nhiều task cùng repo chạy SONG SONG: khoá repo tính theo gốc của worktree, không theo
    repo chính). Trả metadata lưu trong `workspace.worktree` của task:
    `{repo, branch, base, path, owned, created_at, branch_created, deps}` — `owned` = hub vừa tạo thư mục này (dọn được qua
    `cfharness worktree clean`), `branch_created` = hub tạo nhánh (chỉ khi đó mới `git branch -d` lúc dọn), `base` = nhánh/commit gốc
    để xét "đã merge" (mặc định nhánh hiện tại của repo chính).
    Mặc định `<thư mục cha của repo>/_wt/<worktree_slug(repo, nhánh)>`.
    Đã có thư mục: phải là worktree của CÙNG repo và đang ở `branch` thì dùng lại (`owned=false`, không đụng node_modules); khác → lỗi.
    Nhánh đã có → checkout nó (git từ chối nếu nhánh đang mở ở worktree khác); chưa có → tạo từ `base` (mặc định HEAD của repo).
    Tạo mới → `link_deps` theo `workspace.deps` (hoặc `deps_mode`).
    Gọi trong THREAD (busy_worktree.py): `validate=False` (bên gọi đã kiểm trên event loop) và `hub` không có `store` → không ghi sổ
    worktree (bên gọi `register_worktree` trên loop sau khi xong)."""
    from .store import now_iso

    rp = Path(str(repo)).expanduser()
    root = git_root(rp)
    if root is None:
        raise HubError(f"worktree: '{repo}' không phải repo git")
    if validate:
        validate_workspace(hub, {"kind": "dir", "path": root}, "repo của worktree")
    branch = str(branch or "").strip()
    if not branch or _git(root, "check-ref-format", "--branch", branch).returncode != 0:
        raise HubError(f"worktree: tên nhánh không hợp lệ: {branch!r}")
    if path:
        wp = Path(str(path)).expanduser()
        if not wp.is_absolute():
            raise HubError(f"worktree: path phải là đường dẫn tuyệt đối: {path!r}")
    else:
        wp = Path(root).parent / "_wt" / worktree_slug(Path(root).name, branch)
    wp = wp.resolve()
    if validate:
        validate_workspace(hub, {"kind": "dir", "path": str(wp)}, "thư mục worktree")
    mode = deps_mode if deps_mode in DEPS_MODES else _deps_mode(hub)
    base_name = str(base).strip() if base else None
    common = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    meta: dict[str, Any] = {"repo": root, "branch": branch, "base": base_name, "path": str(wp), "owned": False, "created_at": now_iso(),
                            "branch_created": False}
    if wp.exists():
        wroot = git_root(wp)
        wcommon = _git(wp, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip() if wroot else ""
        cur = _git(wp, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() if wroot else ""
        if wroot and _same(wroot, str(wp)) and _same(wcommon, common) and cur == branch:
            meta["base"] = base_name or _head_name(root)
            meta["deps"] = deps_status(wp, root, mode)
            return meta
        raise HubError(f"worktree: '{wp}' đã tồn tại nhưng không phải worktree của {root} trên nhánh {branch} — chọn path khác")
    if _git(root, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").returncode == 0:
        r = _git(root, "worktree", "add", str(wp), branch)
        meta["base"] = base_name or _head_name(root)
    else:
        b = base_name or "HEAD"
        if _git(root, "rev-parse", "--verify", "-q", f"{b}^{{commit}}").returncode != 0:
            raise HubError(f"worktree: base không tồn tại: {b!r}")
        clash = ref_collision(root, branch)
        if clash is not None:
            raise HubError(f"worktree: không tạo được nhánh {branch!r} — vướng ref có sẵn {clash} (git không giữ cùng lúc `a` và `a/…`); "
                           "chọn tên nhánh khác")
        meta["base"] = base_name or _head_name(root)
        r = _git(root, "worktree", "add", "-b", branch, str(wp), b)
        meta["branch_created"] = r.returncode == 0
    if r.returncode != 0:
        raise HubError(f"worktree: git worktree add thất bại: {(r.stderr or r.stdout).strip()[:300]}")
    meta["owned"] = True
    register_worktree(getattr(hub, "store", None), meta)
    try:
        meta["deps"] = link_deps(wp, root, mode, cache=_deps_cache_dir(hub))
    except OSError as e:  # không để lỗi liên kết làm hỏng việc tạo task — agent tự cài
        log.warning("worktree: link_deps lỗi cho %s", wp, exc_info=True)
        meta["deps"] = {"mode": mode, "node": True, "linked": False, "needs_install": True, "reason": str(e)[:200]}
    return meta


def ensure_worktree(hub: Any, repo: str, branch: str, base: str | None = None, path: str | None = None) -> tuple[str, bool]:
    """Bản cũ (tương thích): `(đường dẫn, có tạo mới không)` — xem `ensure_worktree_meta`."""
    m = ensure_worktree_meta(hub, repo, branch, base, path)
    return m["path"], bool(m["owned"])


def worktree_paths(root: str) -> list[str]:
    """Mọi worktree git biết của repo (kể cả checkout chính), theo `git worktree list --porcelain`."""
    r = _git(root, "worktree", "list", "--porcelain")
    if r.returncode != 0:
        return []
    return [ln[len("worktree "):].strip() for ln in r.stdout.splitlines() if ln.startswith("worktree ")]


def branch_merged(root: str, branch: str, base: str | None) -> str | None:
    """Nhánh đã an toàn để gỡ? `base` = đã merge vào base; `upstream` = có trên nhánh upstream; `remote` = có trên một nhánh remote nào đó.
    None = chưa (hoặc nhánh không còn)."""
    if _git(root, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").returncode != 0:
        return None
    if _in_base(root, branch, base):  # base = chính nhánh → không tính (luôn "đã merge")
        return "base"
    up = _git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", f"{branch}@{{upstream}}")
    if up.returncode == 0 and up.stdout.strip() \
            and _git(root, "merge-base", "--is-ancestor", f"refs/heads/{branch}", up.stdout.strip()).returncode == 0:
        return "upstream"
    rem = _git(root, "branch", "-r", "--contains", f"refs/heads/{branch}")
    if rem.returncode == 0 and rem.stdout.strip():
        return "remote"
    return None


def _base_is_branch(root: str, branch: str, base: str | None) -> bool:
    """`base` trỏ tới chính nhánh `branch` (tên trùng / ref đầy đủ trùng) → "đã merge vào base" luôn đúng, vô nghĩa."""
    if not base:
        return False
    b = str(base).strip()
    if b in (branch, f"refs/heads/{branch}", f"heads/{branch}"):
        return True
    r = _git(root, "rev-parse", "--symbolic-full-name", b)
    return r.returncode == 0 and r.stdout.strip() == f"refs/heads/{branch}"


def _in_base(root: str, branch: str, base: str | None) -> bool:
    """Kiểm lại trước `branch -D`: base hợp lệ, không phải chính nhánh, và nhánh là tổ tiên của base."""
    if not base or _base_is_branch(root, branch, base):
        return False
    if _git(root, "rev-parse", "--verify", "-q", f"{base}^{{commit}}").returncode != 0:
        return False
    return _git(root, "merge-base", "--is-ancestor", f"refs/heads/{branch}", f"{base}^{{commit}}").returncode == 0


def find_dir_links(top: str | Path) -> list[str]:
    """Mọi junction/symlink THƯ MỤC trong cây `top` (không đi vào liên kết, bỏ `.git`). `git worktree remove` xoá đệ quy và trên Windows
    coi junction là thư mục thường → sẽ xoá luôn nội dung ĐÍCH (vd node_modules của repo chính) nếu còn liên kết."""
    out: list[str] = []
    stack = [str(top)]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                if e.name == ".git" and d == str(top):
                    continue
                try:
                    if e.is_junction() or e.is_symlink():
                        if os.path.isdir(e.path) or e.is_junction():
                            out.append(e.path)
                        continue
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                except OSError:
                    continue
    return sorted(out)


def worktree_lock_holders(locks: Any, path: str | Path) -> list[dict[str, Any]]:
    """Người giữ khoá (`RepoLocks`) trùng/xung đột với thư mục worktree `path` — gốc worktree là khoá ghi của run trong đó.
    `locks.blockers` tự dọn khoá của session không còn run sống trước (B3), nên chỉ còn người giữ đang sống."""
    if locks is None:
        return []
    key = os.path.realpath(str(path))
    # mode="exclusive": người giữ CHIA SẺ (chế độ `files`) cũng tính — gỡ worktree cần không ai còn sống dùng nó
    return [{**h, "key": hk} for hk, h in (locks.blockers([key], None, mode="exclusive") or {}).items()]


def remove_worktree(meta: dict[str, Any], *, dry_run: bool = False, force: bool = False, locks: Any = None) -> dict[str, Any]:
    """Gỡ worktree theo metadata, an toàn với junction: (0) `locks` (khoá repo của hub) còn người giữ SỐNG trên worktree → `Conflict`
    kể cả `force` (khoá của session không còn run sống được dọn trước đó); (1) worktree còn thay đổi chưa commit → `Conflict` (trừ `force`); (2) gỡ mọi
    junction/symlink thư mục KHÔNG được git theo dõi (node_modules liên kết…) — gỡ chính liên kết, không đi theo; (3) `git worktree
    remove` (KHÔNG `--force` trừ khi người chọn `force` cho worktree bẩn — liên kết đã gỡ trước đó); (4) hub tạo nhánh (`branch_created`)
    và nhánh đã merge vào base / có trên upstream/remote → `git branch -d` (git từ chối vì base ≠ HEAD của checkout chính → `-D`, an toàn
    vì đã kiểm merge). `dry_run` → chỉ trả các bước sẽ làm."""
    repo = str(meta.get("repo") or "")
    wp = str(meta.get("path") or "")
    branch = str(meta.get("branch") or "")
    root = git_root(repo) if repo else None
    if root is None:
        raise HubError(f"worktree: repo không còn / không phải git: {repo!r}")
    if not wp or _same(wp, root):
        raise HubError("worktree: không gỡ checkout chính của repo")
    out: dict[str, Any] = {"path": wp, "repo": root, "branch": branch, "dry_run": dry_run, "links": [], "removed": False,
                           "branch_deleted": False, "actions": []}
    held = worktree_lock_holders(locks, wp)
    if held:
        h = held[0]
        raise Conflict(f"worktree {wp} đang bị khoá bởi run {h.get('run_id')} (session {h.get('session_id')}) — không gỡ khi run còn sống",
                       data={"path": wp, "holders": held[:5]})
    exists = os.path.isdir(wp)
    cur_branch = _head(wp)[1] if exists else None  # nhánh THẬT của worktree, đọc trước khi gỡ
    if exists:
        if not any(_same(wp, x) for x in worktree_paths(root)):
            raise HubError(f"worktree: '{wp}' không phải worktree của {root} — không đụng vào")
        links = find_dir_links(wp)
        tracked = set()
        if links:
            rels = [os.path.relpath(x, wp).replace(os.sep, "/") for x in links]
            tracked = set(_names_z(wp, "ls-files", "-z", "--", *rels))
            links = [x for x, rel in zip(links, rels) if rel not in tracked]
        link_rels = {os.path.relpath(x, wp).replace(os.sep, "/") for x in links}
        dirty = [p for p in _status_paths(wp) if p.rstrip("/") not in link_rels]
        out["dirty"] = dirty[:50]
        if dirty and not force:
            raise Conflict(f"worktree {wp} còn {len(dirty)} thay đổi chưa commit ({', '.join(dirty[:5])}) — commit/bỏ trước, "
                           "hoặc dọn với --force", data={"dirty": dirty[:50], "path": wp})
        out["links"] = links
        out["actions"] += [f"gỡ liên kết {x}" for x in links] + [f"git worktree remove{' --force' if dirty else ''} {wp}"]
        if not dry_run:
            for x in links:
                _unlink_dir_link(x)
            if find_dir_links(wp) and dirty:  # còn liên kết (được git theo dõi) → không bao giờ --force
                raise Conflict(f"worktree {wp} còn liên kết thư mục được git theo dõi — không gỡ bằng --force")
            r = _git(root, "worktree", "remove", *(["--force"] if dirty else []), wp)
            if r.returncode != 0:
                raise HubError(f"worktree: git worktree remove thất bại: {(r.stderr or r.stdout).strip()[:300]}")
            out["removed"] = True
    else:
        out["actions"].append("git worktree prune (thư mục không còn)")
        if not dry_run:
            _git(root, "worktree", "prune")
    if branch and meta.get("branch_created"):
        why_keep = None
        if cur_branch != branch:
            why_keep = (f"worktree đang ở nhánh {cur_branch}, không phải {branch} — giữ nhánh" if cur_branch else
                        "không xác nhận được nhánh hiện tại của worktree — giữ nhánh")
        elif _base_is_branch(root, branch, meta.get("base")):
            why_keep = f"base {meta.get('base')!r} chính là nhánh {branch} — không xét được đã merge, giữ nhánh"
        how = branch_merged(root, branch, meta.get("base")) if why_keep is None else None
        out["branch_merged"] = how
        if why_keep is not None:
            out["branch_kept"] = why_keep
        elif how is None:
            out["branch_kept"] = "nhánh chưa merge vào base / chưa có trên remote — giữ"
        else:
            out["actions"].append(f"git branch -d {branch} (đã merge: {how})")
            if not dry_run:
                r = _git(root, "branch", "-d", branch)
                # -d chỉ xét HEAD/upstream của checkout chính → -D CHỈ khi kiểm lại: nhánh nằm trong base (base ≠ nhánh)
                if r.returncode != 0 and _in_base(root, branch, meta.get("base")):
                    r = _git(root, "branch", "-D", branch)
                out["branch_deleted"] = r.returncode == 0
                if r.returncode != 0:
                    out["branch_kept"] = (r.stderr or r.stdout).strip()[:200] or "git branch -d từ chối — giữ nhánh"
    elif branch:
        out["branch_kept"] = "nhánh không do hub tạo — giữ"
    return out


def _head(root: str) -> tuple[str | None, str | None]:
    h = _git(root, "rev-parse", "--verify", "-q", "HEAD")
    head = h.stdout.strip() if h.returncode == 0 and h.stdout.strip() else None
    b = _git(root, "symbolic-ref", "-q", "--short", "HEAD")
    branch = b.stdout.strip() if b.returncode == 0 and b.stdout.strip() else None
    return head, branch


def _status_paths(root: str) -> list[str]:
    """Đường dẫn (tương đối gốc repo) có thay đổi chưa commit, kể cả untracked; rename → cả tên cũ và mới."""
    r = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
    if r.returncode != 0:
        raise HubError(f"git status lỗi: {r.stderr.strip()[:300]}")
    out: list[str] = []
    for ent in r.stdout.split("\0"):
        if len(ent) > 3:
            out.append(ent[3:])
    return out


def _names_z(root: str, *args: str) -> list[str]:
    r = _git(root, *args)
    if r.returncode != 0:
        return []
    return [x for x in r.stdout.split("\0") if x]


def _tracked_changes(root: str, budget: Budget) -> list[str]:
    """File đã track có thay đổi chưa commit (kể cả trong node_modules)."""
    return [e[3:] for e in _split_z(_git_run(root, "status", "--porcelain=v1", "-z", "--untracked-files=no", "--no-renames", budget=budget)) if len(e) > 3]


def _untracked(root: str, budget: Budget) -> list[str]:
    """File chưa track, trừ `.gitignore` và `JUNK_EXCLUDES`. Dùng `ls-files -x` chứ không phải pathspec `:(exclude)` của `git status`:
    `-x` cắt ngay ở thư mục (git không đi vào), còn pathspec lọc luôn cả file ĐÃ track."""
    ex = [a for pat in JUNK_EXCLUDES for a in ("-x", pat)]
    return _split_z(_git_run(root, "ls-files", "-z", "--others", "--exclude-standard", *ex, budget=budget))


def _in_junk(rel: str) -> bool:
    return any(_is_junk_dir(d) for d in rel.split("/")[:-1])


def _is_junk_dir(name: str) -> bool:
    return name == "node_modules" or name.startswith("node_modules.")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(path: Path) -> bytes | None:
    try:
        if path.is_symlink():
            return ("symlink:" + os.readlink(path)).encode()
        if not path.is_file():
            return None
        return path.read_bytes()
    except OSError:
        return None


def _read_hashed(path: Path, keep_max: int, budget: Budget) -> tuple[str | None, bytes | None, int]:
    """Như `_read` nhưng (sha256, nội dung, size): file lớn hơn `keep_max` chỉ băm theo khối (nội dung None), huỷ được giữa chừng."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size <= keep_max:
            data = _read(path)
            return (None, None, 0) if data is None else (_sha(data), data, len(data))
        h, size = hashlib.sha256(), 0
        with path.open("rb") as f:
            while chunk := f.read(4_000_000):
                budget.check()
                h.update(chunk)
                size += len(chunk)
        return h.hexdigest(), None, size
    except OSError:
        return None, None, 0


def _stat_sig(path: Path) -> list[int] | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def _head_blobs(root: str, head: str | None, rels: list[str], budget: Budget) -> Iterator[tuple[str, bool, bytes | None]]:
    """(rel, known, nội dung ở `head`) cho mọi `rels` — cùng byte với `_git_blob` nhưng số tiến trình git không tăng theo số file.
    File có ở `head` ra trước. Nội dung None + known = không có ở `head`; known False = có nhưng git không đọc được."""
    tree: dict[str, tuple[str, str]] = {}
    if head and rels:
        want = set(rels)
        # surrogateescape: tên không phải UTF-8 không khớp nhầm với tên đã `replace` trong `rels`
        for ent in _git_run(root, "ls-tree", "-r", "-z", "--full-tree", head, budget=budget).decode("utf-8", "surrogateescape").split("\0"):
            meta, _, rel = ent.partition("\t")
            if rel in want:
                mode, kind, oid = meta.split(" ")
                if kind == "blob":  # submodule (commit) không có nội dung ở đây
                    tree[rel] = (mode, oid)
    have = [r for r in rels if r in tree]
    if have:
        oids = sorted({tree[r][1] for r in have})
        sizes: dict[str, int] = {}
        for ln in _git_run(root, "cat-file", "--batch-check", budget=budget, stdin="".join(o + "\n" for o in oids).encode()).decode().splitlines():
            parts = ln.split(" ")
            if len(parts) == 3 and parts[2].isdigit():
                sizes[parts[0]] = int(parts[2])
        # Windows: `--filters` (eol/smudge — xem `_git_blob`) chỉ cho file thường, symlink lấy thô
        filtered = [r for r in have if IS_WINDOWS and tree[r][0] != "120000"]
        skip = set(filtered)
        for use_filters, group in ((True, filtered), (False, [r for r in have if r not in skip])):
            chunk: list[str] = []
            size = 0
            for rel in group:
                n = sizes.get(tree[rel][1], 0)
                if chunk and (len(chunk) >= GIT_BATCH_FILES or size + n > GIT_BATCH_BYTES):
                    yield from _cat_batch(root, head or "", chunk, tree, use_filters, budget)
                    chunk, size = [], 0
                chunk.append(rel)
                size += n
            if chunk:
                yield from _cat_batch(root, head or "", chunk, tree, use_filters, budget)
    for rel in rels:
        if rel not in tree:
            yield rel, True, None


def _cat_batch(root: str, head: str, rels: list[str], tree: dict[str, tuple[str, str]], filters: bool,
               budget: Budget) -> Iterator[tuple[str, bool, bytes | None]]:
    """Một lần `git cat-file --batch [--filters]`. Size trong header là size THÔ, sai khi filter đổi nội dung (LF→CRLF) → không cắt theo size
    mà theo mốc: sau mỗi blob hỏi một tên ngẫu nhiên không tồn tại, git in `<mốc> missing`."""
    mark = "cfh-end-" + secrets.token_hex(16)
    odd = [r for r in rels if filters and ("\n" in r or r[0] in " \t")]  # tên không đi được qua dòng `<oid> <path>`
    rels = [r for r in rels if r not in odd] if odd else rels
    for rel in odd:
        budget.check()
        data = _git_blob(root, head, rel)
        yield rel, data is not None, data
    if not rels:
        return
    req = "".join(f"{tree[r][1]}{' ' + r if filters else ''}\n{mark}\n" for r in rels)
    out = _git_run(root, "cat-file", "--batch", *(("--filters",) if filters else ()), budget=budget, stdin=req.encode("utf-8", "surrogateescape"))
    end = f"\n{mark} missing\n".encode()
    pos = 0
    for rel in rels:
        nl = out.find(b"\n", pos)
        header = out[pos:nl]
        stop = out.find(end, nl if header.endswith(b" missing") else nl + 1)
        if nl < 0 or stop < 0:
            raise HubError("git cat-file --batch trả dữ liệu không đủ")
        yield (rel, False, None) if header.endswith(b" missing") else (rel, True, out[nl + 1:stop])
        pos = stop + len(end)


def _git_blob(root: str, head: str | None, rel: str) -> bytes | None:
    if not head:
        return None
    r = _git(root, "cat-file", "-e", f"{head}:{rel}")
    if r.returncode != 0:
        return None
    if IS_WINDOWS:
        # Windows thường bật core.autocrlf: bản trong HEAD là LF nhưng file trong worktree là CRLF — lấy đúng byte mà
        # checkout ghi ra (`--filters` áp eol/smudge), không thì revert ghi LF và git báo file "M" dù nội dung y hệt
        b = _git(root, "cat-file", "--filters", f"{head}:{rel}", binary=True)
    else:
        b = _git(root, "show", f"{head}:{rel}", binary=True)
    return b.stdout if b.returncode == 0 else None


class BlobStore:
    def __init__(self, base: Path, max_bytes: int) -> None:
        self.base = base
        self.max_bytes = max_bytes

    def put(self, data: bytes | None, sha: str | None = None) -> str | None:
        if data is None or len(data) > self.max_bytes:
            return None
        sha = sha or _sha(data)
        p = self.base / "blobs" / sha
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        return sha

    def get(self, sha: str) -> bytes | None:
        p = self.base / "blobs" / sha
        return p.read_bytes() if p.exists() else None


# ============================================================================ khoá
LIVE_RUN_STATUSES = ("queued", "running", "waiting_human")


def claude_worktree_dir(repo: str, name: str) -> str:
    """Thư mục mà `claude --worktree <name>` tạo cho repo (đã kiểm trong bản CLI 2.1.3xx: `<gốc repo>/.claude/worktrees/<name>`).
    realpath — có thể chưa tồn tại (CLI tạo lúc run bắt đầu)."""
    root = git_root(repo) or os.path.realpath(os.path.expanduser(str(repo)))
    return os.path.realpath(os.path.join(root, ".claude", "worktrees", str(name)))


def is_main_checkout(path: str | Path) -> bool:
    """`path` nằm trong checkout CHÍNH của repo (`.git` ở gốc là thư mục), không phải worktree liên kết (`.git` là file)."""
    root = git_root(path)
    return root is not None and os.path.isdir(os.path.join(root, ".git"))


def task_lock_target(t: dict[str, Any]) -> dict[str, Any]:
    """Task → dạng "run" tối thiểu ({cwd, run_opts}) để tính khoá bằng CÙNG hàm với run (`RunManager.lock_keys`, B1). Ánh xạ
    như `TaskDispatcher._workspace` + `_submit_claimed`: filehub → ref (kind dir), dir/worktree → path, worktree → tên
    (`workspace.name` hoặc id task), `extra_write_roots` (≤ 5) cho dir/worktree/scratch."""
    ws = t.get("workspace") or {}
    kind = ws.get("kind") or "scratch"
    opts: dict[str, Any] = {"workspace_kind": kind}
    if kind == "filehub":
        cwd, opts["workspace_kind"] = (ws.get("ref") or ws.get("path")), "dir"
    else:
        cwd = ws.get("path") if kind in ("dir", "worktree") else None
    if kind == "worktree":
        opts["worktree"] = ws.get("name") or t.get("id")
    extra = ws.get("extra_write_roots") or []
    if extra and kind in ("dir", "worktree", "scratch"):
        opts["extra_write_roots"] = [str(x) for x in extra][:5]
    return {"cwd": cwd, "run_opts": opts, "task_id": t.get("id")}


class WorkspaceLocks(RepoLocks):
    """Khoá ghi theo repo (FR-RT-12). Giao diện của `RepoLocks` (M1-B) giữ nguyên; đổi cách tính khoá + biết run sống (B3):
    session không còn run `queued|running|waiting_human` → khoá bị gỡ; run `waiting_human` quá `guard.lock_waiting_ttl_s`
    (null = tắt) cũng mất khoá (resume sau đó xin lại khoá + kiểm `resume_conflicts`).
    Luồng E: `guard.repo_lock: files` → run xin khoá kiểu CHIA SẺ (`default_mode`), ghi từng file qua lease (`self.leases`,
    `guard/leases.py`); lease của session nhả cùng khoá repo của nó (mọi đường nhả khoá của luồng A)."""

    def __init__(self, store: Any, hub: Any = None) -> None:
        super().__init__(store)
        self.hub = hub
        self.leases: Any = None
        if hub is not None:  # thư mục chung (filehub, cổng): khoá = GỐC thư mục chung trên server, kể cả `filehub:<tên>/<con>`
            from .guard.leases import FileLeases

            self.key_for = self._key_for_hub  # type: ignore[method-assign]
            self.is_active = self._session_live
            self.on_event = self._publish
            self.leases = FileLeases(store, self)

    def mode(self) -> str:
        """`repo` | `files` | `off` theo `guard.repo_lock` (không có hub → `repo`)."""
        from .guard.locks import repo_lock_mode

        return repo_lock_mode(self.hub.config) if self.hub is not None else "repo"

    def default_mode(self) -> str:
        return "shared" if self.mode() == "files" else "exclusive"

    def _on_session_released(self, session_id: str | None, keys: list[str] | None, reason: str) -> None:
        if self.leases is None or not session_id:
            return
        try:
            self.leases.release_session(session_id, keys, reason)
        except Exception:  # best-effort: không để lỗi nhả lease làm hỏng việc nhả khoá repo (lease mồ côi bị quét theo session sống)
            log.warning("nhả lease file của session %s lỗi", session_id, exc_info=True)

    @staticmethod
    def key_for(cwd: str | None, workspace_kind: str) -> str | None:
        if not cwd or workspace_kind != "dir":
            return None
        return lock_git_root(cwd) or os.path.realpath(os.path.expanduser(cwd))

    @staticmethod
    def multi_repo(key: str | None) -> bool:
        """Khoá là thư mục KHÔNG phải git có chứa repo con ("đa repo") → không khoá lúc vào hàng, khoá lười theo repo khi ghi."""
        return bool(key) and os.path.isabs(str(key)) and is_tree_key(str(key)) and contains_git_repo(str(key))

    def keys_for(self, cwd: str | None, kind: str, *, worktree: str | None = None,
                 extra_write_roots: list[str] | tuple[str, ...] | None = None, lazy: bool = False) -> list[str]:
        """HÀM DUY NHẤT tính khoá của một workspace (B1/B4): [khoá cwd, khoá mỗi extra_write_roots] (bỏ trùng, khoá cwd đứng đầu
        nếu có). Kind `worktree` (đường cũ: cwd = repo, `claude --worktree <tên>`) → khoá = thư mục worktree của CLI, KHÔNG khoá
        repo chính; thiếu tên (CLI tự đặt tên ngẫu nhiên) → không khoá cwd. `scratch` → chỉ khoá extra_write_roots.
        `lazy` (B1 2026-12 — `lazy_enabled`): cwd "đa repo" và MỌI extra_write_roots KHÔNG khoá lúc vào hàng — guard khoá lười theo
        repo lúc ghi (`lazy_roots` + `lazy_key`, cùng họ hàm này)."""
        keys: list[str] = []
        if cwd:
            if kind == "worktree":
                if worktree:
                    keys.append(claude_worktree_dir(str(cwd), str(worktree)))
            elif kind in ("dir", "filehub"):
                k = self.key_for(str(cwd), "dir")
                if k and not (lazy and self.multi_repo(k)):
                    keys.append(k)
        if not lazy:
            for x in extra_write_roots or ():
                k = self.key_for(str(x), "dir") if x else None
                if k:
                    keys.append(k)
        return list(dict.fromkeys(keys))

    def lazy_enabled(self, agent: dict[str, Any] | None) -> bool:
        """Khoá lười chỉ khi MỌI lần ghi đi qua `guard.check` (hook PreToolUse của Claude Code): guard bật, khoá không `off`, runtime
        claude (agent không biết → mặc định claude). Còn lại → khoá lúc vào hàng như cũ (cả cây, extra_write_roots tất cả-hoặc-không)."""
        if self.hub is None or self.mode() == "off":
            return False
        try:
            if not self.hub.config.get("guard.enabled"):
                return False
        except KeyError:
            return False
        return (agent or {}).get("runtime") in (None, "", "claude")

    def lazy_roots(self, cwd: str | None, kind: str, extra_write_roots: list[str] | tuple[str, ...] | None = None) -> list[str]:
        """Gốc khoá lười của run (đã `lazy_enabled`): cwd "đa repo" (kind dir) + mỗi extra_write_roots (realpath)."""
        roots: list[str] = []
        if cwd and kind == "dir" and not str(cwd).startswith("filehub:"):
            k = self.key_for(str(cwd), "dir")
            if k and self.multi_repo(k):
                roots.append(k)
        for x in extra_write_roots or ():
            if x:
                roots.append(os.path.realpath(os.path.expanduser(str(x))))
        return list(dict.fromkeys(roots))

    @staticmethod
    def lazy_key(target: str, roots: list[str]) -> tuple[str, bool] | None:
        """Khoá lười cho một ĐÍCH ghi (đường dẫn tuyệt đối): (khoá, theo cây?) hoặc None khi đích nằm ngoài mọi gốc lười.
        - Trong repo git → gốc repo (như khoá lúc vào hàng của workspace repo).
        - Ngoài repo → thư mục tổ tiên CAO NHẤT (từ gốc lười xuống) không chứa repo nào (khoá cây — trùng khoá lúc vào hàng của run có
          cwd là chính thư mục đó); mọi tổ tiên đều chứa repo → thư mục chứa đích, `tree=False` (chỉ file nằm thẳng trong nó)."""
        t = os.path.realpath(os.path.expanduser(str(target)))
        nt = os.path.normcase(t)
        best: str | None = None
        for r in roots:
            nr = os.path.normcase(os.path.realpath(r))
            if (nt == nr or nt.startswith(nr.rstrip(os.sep) + os.sep)) and (best is None or len(nr) > len(os.path.normcase(best))):
                best = os.path.realpath(r)
        if best is None or not os.path.isdir(best):
            return None
        d = t
        while not os.path.isdir(d):
            up = os.path.dirname(d)
            if up == d:
                return None
            d = up
        g = lock_git_root(d)
        if g:
            return g, False
        chain: list[str] = []
        cur = d
        nb = os.path.normcase(best)
        while True:
            chain.append(cur)
            if os.path.normcase(cur) == nb:
                break
            up = os.path.dirname(cur)
            if up == cur:
                return None
            cur = up
        for a in reversed(chain):  # từ gốc lười xuống
            if not contains_git_repo(a):
                return a, True
        return d, False

    def try_acquire_lazy(self, key: str, tree: bool, session_id: str, run_id: str) -> bool:
        """Khoá lười cho session (chế độ theo `default_mode`: `files` → chia sẻ, lease file vẫn áp sau đó)."""
        return self.try_acquire_many([key], session_id, run_id, exact=() if tree else (key,), lazy=True)

    def _session_live(self, session_id: str) -> bool:
        return self._session_reason(session_id) is None

    def _release_reason(self, session_id: str | None, entry: dict[str, Any]) -> str | None:
        if self.is_active != self._session_live:  # is_active được tiêm thay (test/tuỳ biến) → theo nó
            return super()._release_reason(session_id, entry)
        return self._session_reason(session_id, lazy=bool(entry.get("lazy")))

    def _session_reason(self, session_id: str | None, *, lazy: bool = False) -> str | None:
        """None = session còn giữ khoá. `lazy` = xét cho khoá LƯỜI: thêm ngưỡng ngắn `guard.lock_release_waiting_s` (mặc định 900 s) khi
        session chỉ còn run `waiting_human` (lý do `waiting_release`: session vẫn sống, chỉ nhả khoá lười — duyệt xong ghi lại thì xin lại)."""
        if not session_id or self.hub is None:
            return None
        rows = self.store.conn.execute(
            f"SELECT status, ended_at, started_at, queued_at FROM runs WHERE session_id=? AND status IN ({','.join('?' * len(LIVE_RUN_STATUSES))})",
            (session_id, *LIVE_RUN_STATUSES)).fetchall()
        if not rows:
            return "no_live_run"
        if any(r[0] != "waiting_human" for r in rows):
            return None
        now = time.time()

        def over(key: str) -> bool:
            try:
                ttl = self.hub.config.get(key)
            except KeyError:
                ttl = None
            if ttl in (None, "", False) or isinstance(ttl, bool) or float(ttl) <= 0:
                return False
            for r in rows:
                ts = r[1] or r[2] or r[3]
                if not ts or now - _ts(ts) < float(ttl):
                    return False
            return True

        if over("guard.lock_waiting_ttl_s"):
            return "waiting_ttl"
        if lazy and over("guard.lock_release_waiting_s"):
            return "waiting_release"
        return None

    def _publish(self, etype: str, payload: dict[str, Any]) -> None:
        from .events import make_event

        rid = payload.get("run_id")
        run = self.store.get_run(rid) if rid else None
        ev = make_event(etype, (run or {}).get("agent_id"), payload, run_id=rid, session_id=payload.get("session_id"))
        if run:
            ev.task_id, ev.team_id = run.get("task_id"), run.get("team_id")
        self.hub.publish(ev)

    def _key_for_hub(self, cwd: str | None, workspace_kind: str) -> str | None:
        if cwd and str(cwd).startswith("filehub:"):  # workspace_default của agent dạng filehub:<tên>[/<con>]
            try:
                lt = self.hub.filehub.lane_target(str(cwd))
            except HubError:
                return None
            if lt is None or workspace_kind != "dir" or not self.hub.config.get("filehub.lane.serialize_runs"):
                return None  # cổng cfharness: run song song (cây riêng + If-Match); chỉ khoá theo gốc khi người bật serialize_runs
            return str(lt["key"])
        return WorkspaceLocks.key_for(cwd, workspace_kind)


def _ts(iso_ts: str) -> float:
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


# ============================================================================ checkpoint / diff
def take_checkpoint(cwd: str | Path, store_dir: Path, *, max_file_bytes: int = 5_000_000, max_files: int = 20_000,
                    force_walk: bool = False, timeout_s: float = DIFF_TIMEOUT_S, cancel: Any = None) -> dict[str, Any]:
    """`force_walk` (thư mục chung filehub): luôn chỉ danh sách file (size, mtime) — không revert ở hub, hoàn tác là việc của phiên bản/
    thùng rác trên Không gian số.

    Quá `max_files`/`timeout_s` → file còn lại chỉ ghi (size, mtime) vào `overflow`: diff vẫn biết chúng CÓ SẴN trước run (không báo là run
    thêm, không lấy bản HEAD làm bản trước), chỉ không hoàn tác được. `cancel` → `BudgetExceeded`."""
    root = None if force_walk else git_root(cwd)
    t = time.time()
    budget = Budget(timeout_s, cancel)
    if root is None:
        files, truncated = _walk(Path(cwd).resolve(), max_files, budget)
        return {"kind": "dir", "root": str(Path(cwd).resolve()), "files": files, "truncated": truncated, "max_files": max_files, "taken_at": t}
    head, branch = _head(root)
    blobs = BlobStore(store_dir, max_file_bytes)
    dirty: dict[str, dict[str, Any]] = {}
    overflow: dict[str, list[int] | None] = {}
    full = False
    for rel in [*_tracked_changes(root, budget), *_untracked(root, budget)]:
        p = Path(root) / rel
        if not full:
            try:
                budget.check()
                if len(dirty) >= max_files:
                    raise BudgetExceeded("files")
                sha, data, size = _read_hashed(p, max_file_bytes, budget)
                dirty[rel] = {"sha": sha, "blob": blobs.put(data, sha), "size": size if sha is not None else None}
                continue
            except BudgetExceeded as e:
                if e.reason == "cancelled":
                    raise
                full = True
                budget = Budget(None, cancel)  # phần còn lại chỉ lstat (vài chục µs/file) — phải đủ, không cắt theo giờ
        budget.check()
        overflow[rel] = _stat_sig(p)
    return {
        "kind": "git", "root": root, "head": head, "branch": branch, "dirty": dirty, "overflow": overflow,
        "truncated": bool(overflow), "taken_at": t,
    }


def _walk(root: Path, max_files: int, budget: Budget) -> tuple[dict[str, list[int]], bool]:
    """Danh sách file {rel: [size, mtime_ns]}, True nếu bị cắt (trần file / hết giờ). Huỷ → `BudgetExceeded`."""
    out: dict[str, list[int]] = {}
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS and not _is_junk_dir(d)]
        for fn in fns:
            try:
                budget.check()
            except BudgetExceeded as e:
                if e.reason == "time":
                    return out, True
                raise
            p = Path(dp) / fn
            sig = _stat_sig(p)
            if sig is None:
                continue
            if len(out) >= max_files:
                return out, True
            out[str(p.relative_to(root))] = sig
    return out, False


def _path_filter(paths: Any) -> Any:
    """`paths` (đường dẫn tương đối của các file run đã lease — luồng E/B7) → hàm lọc; None = không lọc (chế độ repo)."""
    if paths is None:
        return None
    from .guard.leases import norm_rel

    want = {norm_rel(str(p)) for p in paths}
    return lambda rel: norm_rel(str(rel)) in want


def incomplete_diff(cp: dict[str, Any], reason: str) -> dict[str, Any]:
    """Diff rỗng khi phải bỏ việc quét (thread không phản hồi lệnh huỷ/quá giờ)."""
    out = {"kind": cp.get("kind"), "root": cp.get("root"), "files": [], "revertible": False, "stat": {"files": 0},
           "truncated": True, "incomplete": True, "truncated_reason": reason}
    if cp.get("filehub"):
        out["filehub"] = cp["filehub"]
    if cp.get("kind") == "git":
        out |= {"head_before": cp.get("head"), "branch_before": cp.get("branch")}
    return out


def compute_diff(cp: dict[str, Any], store_dir: Path, *, max_file_bytes: int = 5_000_000, paths: Any = None,
                 max_files: int = DIFF_MAX_FILES, timeout_s: float = DIFF_TIMEOUT_S, cancel: Any = None) -> dict[str, Any]:
    """`paths` (chế độ `guard.repo_lock: files`, B7): chỉ tính các file này (file run đã lease) — nhiều session cùng ghi một checkout
    nên "mọi thay đổi trong lúc run chạy" không còn là của run. None = như cũ (mọi thay đổi).

    Dừng sớm khi quá `max_files` file thay đổi, quá `timeout_s` hoặc `cancel` (threading.Event) được đặt → trả phần đã quét với
    `incomplete` + `truncated_reason` (`files`|`time`|`cancelled`), `revertible` False. `truncated_reason` = `checkpoint`: danh sách đủ,
    chỉ là checkpoint không giữ nội dung mọi file (file đó `revertible` False)."""
    keep = _path_filter(paths)
    scope = {"scope": "leases", "scoped_paths": sorted(str(p) for p in paths)[:500]} if paths is not None else {}
    budget = Budget(timeout_s, cancel)
    if cp.get("kind") == "dir":
        return {**_diff_dir(cp, keep, max_files, budget), **scope}
    root = cp["root"]
    head_before = cp.get("head")
    blobs = BlobStore(store_dir, max_file_bytes)
    entries: dict[str, dict[str, Any]] = {}
    patches: dict[str, str] = {}
    totals = {"insertions": 0, "deletions": 0, "chars": 0}
    # dựng patch dùng tối đa nửa ngân sách: danh sách file + bản lưu (để hoàn tác) quan trọng hơn chữ hiển thị
    patch_deadline = time.monotonic() + timeout_s / 2

    def add(rel: str, b_sha: str | None, b_blob: str | None, b_data: bytes | None, known: bool, *, existed: bool | None = None) -> None:
        """So bản trước với file hiện tại, ghi entry + patch nếu khác. `existed`: bản trước có tồn tại (mặc định theo `b_sha`)."""
        budget.check()
        existed = b_sha is not None if existed is None else existed
        a_sha, a_data, a_size = _read_hashed(Path(root) / rel, max_file_bytes, budget)
        if a_sha == b_sha and (a_sha is not None or not existed):
            return
        if len(entries) >= max_files:
            raise BudgetExceeded("files")
        st = "added" if not existed else ("deleted" if a_sha is None else "modified")
        ent = {"path": rel, "status": st, "before_sha": b_sha, "after_sha": a_sha, "before_blob": b_blob,
               "after_blob": blobs.put(a_data, a_sha) if len(entries) < AFTER_BLOB_MAX_FILES else None,
               "revertible": known}
        entries[rel] = ent
        shown = (b_data is not None or b_sha is None) and (a_data is not None or a_sha is None) and (known or not existed)
        res = _patch_for(rel, b_data, a_data, patch_deadline, cancel) if shown and totals["chars"] < PATCH_TOTAL_MAX_CHARS else None
        if res is None:
            ent["patch_omitted"] = True
            return
        patches[rel] = res[0]
        totals["chars"] += len(res[0])
        totals["insertions"] += res[1]
        totals["deletions"] += res[2]

    dirty = cp.get("dirty") or {}
    overflow = cp.get("overflow") or {}
    reason = None
    try:
        cand = set(dirty) | set(overflow) | set(_tracked_changes(root, budget)) | set(_untracked(root, budget))
        ref = ("diff", "--name-only", "-z", "--no-renames", head_before) if head_before else ("ls-files", "-z")
        cand |= set(_split_z(_git_run(root, *ref, budget=budget)))
        if keep is not None:
            cand = {c for c in cand if keep(c)}
        # ngân sách có hạn → file gần như chắc chắn do run đổi trước, file dở của người (phần lớn không đổi) sau
        for rel, known, data in _head_blobs(root, head_before, sorted(c for c in cand if c not in dirty and c not in overflow), budget):
            if data is not None:
                sha = _sha(data)
                blob = blobs.put(data, sha)
                add(rel, sha, blob, data, blob is not None)
            elif not known:
                add(rel, None, None, None, False, existed=True)
            else:
                # file trong node_modules* mà giờ đã track: checkpoint bỏ qua nên có thể là file CÓ SẴN → không cho hoàn tác (= xoá)
                add(rel, None, None, None, not _in_junk(rel))
        for rel in sorted(c for c in cand if c in overflow):
            budget.check()
            sig = overflow[rel]
            if _stat_sig(Path(root) / rel) != sig:
                add(rel, None, None, None, sig is None, existed=sig is not None)
        for rel in sorted(c for c in cand if c in dirty):
            b_sha, b_blob = dirty[rel]["sha"], dirty[rel]["blob"]
            add(rel, b_sha, b_blob, blobs.get(b_blob) if b_blob else None, b_sha is None or b_blob is not None)
    except BudgetExceeded as e:
        reason = e.reason
    head_after, branch_after = _head(root)
    files = [entries[r] for r in sorted(entries)]
    patch_path = store_dir / "diff.patch"
    store_dir.mkdir(parents=True, exist_ok=True)
    patch_path.write_text("".join(patches[r] for r in sorted(patches)), encoding="utf-8", newline="")  # newline="": giữ nguyên CRLF của nội dung (Windows không đổi thành CR CR LF)
    truncated = reason or ("checkpoint" if cp.get("truncated") else None)
    return {
        "kind": "git", "root": root, "head_before": head_before, "head_after": head_after, "branch_before": cp.get("branch"),
        "branch_after": branch_after, "commits_made": head_before != head_after, "files": files,
        "revertible": reason is None and all(f["revertible"] for f in files), "patch_path": str(patch_path),
        "stat": {"files": len(files), "insertions": totals["insertions"], "deletions": totals["deletions"]},
        "truncated": truncated is not None, "truncated_reason": truncated, "incomplete": reason is not None,
        "patch_truncated": any(f.get("patch_omitted") for f in files), **scope,
    }


def _diff_dir(cp: dict[str, Any], keep: Any, max_files: int, budget: Budget) -> dict[str, Any]:
    """Thư mục không phải git: so danh sách (size, mtime). Danh sách nào bị cắt thì vắng mặt trong đó KHÔNG có nghĩa là không tồn tại."""
    from .guard.classifier import _birth

    root = Path(cp["root"])
    before = cp.get("files") or {}
    files: list[dict[str, Any]] = []
    cut = bool(cp.get("truncated"))
    taken = float(cp.get("taken_at") or 0)
    reason = None
    try:
        now, now_cut = _walk(root, int(cp.get("max_files") or 20_000), budget)
        for rel in sorted(set(before) | set(now)):
            budget.check()
            if keep is not None and not keep(Path(rel).as_posix()):
                continue
            b, a = before.get(rel), now.get(rel)
            if a is None and now_cut:
                a = _stat_sig(root / rel)
            if b == a:
                continue
            st = "added" if b is None else ("deleted" if a is None else "modified")
            if b is None and cut and a is not None:  # ngoài checkpoint: có sẵn hay run tạo? chỉ báo khi có bằng chứng là đổi sau checkpoint
                try:
                    born = _birth(str(root / rel), (root / rel).lstat())
                except OSError:
                    continue
                if born is None or born < taken:
                    if a[1] < taken * 1e9:
                        continue
                    st = "modified"
            if len(files) >= max_files:
                raise BudgetExceeded("files")
            files.append({"path": rel, "status": st, "revertible": False})
        if now_cut:
            reason = "walk"
    except BudgetExceeded as e:
        reason = e.reason
    truncated = reason or ("checkpoint" if cut else None)
    out = {"kind": "dir", "root": str(root), "files": files, "revertible": False, "truncated": truncated is not None,
           "truncated_reason": truncated, "incomplete": truncated is not None, "stat": {"files": len(files)}}
    if cp.get("filehub"):
        out["filehub"] = cp["filehub"]
    return out


def _patch_for(rel: str, before: bytes | None, after: bytes | None, deadline: float, cancel: Any) -> tuple[str, int, int] | None:
    """`_unified` có trần kích thước + thời gian; None = bỏ patch của file này. Bị huỷ → `BudgetExceeded`."""
    left = min(PATCH_FILE_MAX_S, deadline - time.monotonic())
    if left <= 0:
        return None
    if max(len(before or b""), len(after or b"")) > PATCH_FILE_MAX_BYTES:
        binary = b"\0" in (before or b"")[:8000] or b"\0" in (after or b"")[:8000]
        return (f"Binary file {rel} differs\n", 0, 0) if binary else None
    try:
        return _unified(rel, before, after, Budget(left, cancel))
    except BudgetExceeded as e:
        if e.reason == "cancelled":
            raise
        return None


class _Matcher(difflib.SequenceMatcher):
    """SequenceMatcher ngắt được: difflib có thể mất hàng phút với file nhiều dòng lặp lại."""

    budget: Budget | None = None

    def find_longest_match(self, *a: Any, **kw: Any) -> Any:
        if self.budget is not None:
            self.budget.check()
        return super().find_longest_match(*a, **kw)


def _unified(rel: str, before: bytes | None, after: bytes | None, budget: Budget | None = None) -> tuple[str, int, int]:
    """(patch, số dòng thêm, số dòng xoá) — đầu ra giống `difflib.unified_diff` (không dùng thẳng vì nó không ngắt được)."""
    def lines(b: bytes | None) -> list[str] | None:
        if b is None:
            return []
        try:
            return b.decode("utf-8").splitlines(keepends=True)
        except UnicodeDecodeError:
            return None

    bl, al = lines(before), lines(after)
    if bl is None or al is None:
        return f"Binary file {rel} differs\n", 0, 0
    out: list[str] = []
    ins = dels = 0

    def span(lo: int, hi: int) -> str:
        n = hi - lo
        return str(lo + 1) if n == 1 else f"{lo + 1 if n else lo},{n}"

    m = _Matcher(None, bl, al)
    m.budget = budget
    for group in m.get_grouped_opcodes(3):
        if not out:
            out += [f"--- {'a/' + rel if before is not None else '/dev/null'}\n", f"+++ {'b/' + rel if after is not None else '/dev/null'}\n"]
        out.append(f"@@ -{span(group[0][1], group[-1][2])} +{span(group[0][3], group[-1][4])} @@\n")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                out += [" " + x for x in bl[i1:i2]]
                continue
            out += ["-" + x for x in bl[i1:i2]]
            out += ["+" + x for x in al[j1:j2]]
            dels += i2 - i1
            ins += j2 - j1
    text = "".join(x if x.endswith("\n") else x + "\n\\ No newline at end of file\n" for x in out)
    return text, ins, dels


def modified_since(diff: dict[str, Any]) -> list[str]:
    """File của run đã bị sửa tiếp sau khi run kết thúc (nội dung hiện tại ≠ lúc run xong)."""
    if diff.get("kind") != "git":
        return []
    root = Path(diff["root"])
    out = []
    for f in diff.get("files") or []:
        cur = _read(root / f["path"])
        if (_sha(cur) if cur is not None else None) != f.get("after_sha"):
            out.append(f["path"])
    return out


def resume_conflicts(run: dict[str, Any]) -> list[str]:
    """FR-RT-19 + FR-RT-12: trước khi resume run bị gián đoạn, file của run đã bị NGƯỜI sửa tiếp → không resume."""
    diff = run.get("diff")
    if not isinstance(diff, dict) or diff.get("kind") != "git":
        return []
    try:
        return modified_since(diff)
    except OSError:
        return []


def revert_blocker(diff: dict[str, Any]) -> str | None:
    """Lý do CẢ diff git không được hoàn tác vì danh sách file không đáng tin; None = xét tiếp từng file."""
    if diff.get("incomplete"):
        why = {"time": "hết thời gian quét (`workspace.diff_timeout_s`)", "files": "quá nhiều file (`workspace.diff_max_files`)",
               "cancelled": "bị huỷ khi đang quét"}.get(str(diff.get("truncated_reason")), "dừng sớm")
        return f"danh sách thay đổi không đầy đủ — {why} — nên không hoàn tác tự động được; dùng git để xem và khôi phục"
    if diff.get("kind") == "git" and diff.get("truncated") and not diff.get("truncated_reason"):
        # bản ≤ 0.2.61: file có sẵn nằm ngoài checkpoint bị ghi nhầm là "run thêm" → hoàn tác sẽ XOÁ file của người
        return "danh sách thay đổi không đầy đủ (checkpoint của bản cũ bị cắt, có thể ghi nhầm file có sẵn là file mới) — không hoàn tác được"
    return None


def revert(diff: dict[str, Any], store_dir: Path, *, dry_run: bool = False, paths: Any = None,
           leased_by_others: Any = None) -> dict[str, Any]:
    """`paths` (B7): chỉ hoàn tác các file này (None = mọi file của diff). `leased_by_others` (chế độ `files`): đường dẫn tương đối
    đang bị session KHÁC còn sống giữ lease → `Conflict` liệt kê, không ghi gì."""
    if diff.get("filehub"):
        raise HubError(FILEHUB_NO_REVERT)
    if diff.get("kind") != "git":
        raise HubError("workspace không phải repo git — chỉ có danh sách file bị sửa, không hoàn tác được (FR-RT-12)")
    blocked = revert_blocker(diff)
    if blocked:
        raise HubError(blocked)
    files = diff.get("files") or []
    keep = _path_filter(paths)
    if keep is not None:
        files = [f for f in files if keep(f["path"])]
        diff = {**diff, "files": files}
    if not files:
        return {"reverted": [], "warnings": ["run không sửa file nào"]}
    busy_keep = _path_filter(leased_by_others or [])
    busy = [f["path"] for f in files if busy_keep is not None and leased_by_others and busy_keep(f["path"])]
    if busy:
        raise Conflict(f"xung đột: {len(busy)} file đang được session khác giữ lease (đang sửa) — không hoàn tác: {', '.join(busy[:20])}",
                       data={"conflicts": busy, "reason": "leased"})
    not_rev = [f["path"] for f in files if not f.get("revertible")]
    if not_rev:
        raise HubError(f"không đủ dữ liệu để hoàn tác (file quá lớn hoặc nằm ngoài checkpoint): {', '.join(not_rev[:20])}")
    conflicts = modified_since(diff)
    if conflicts:
        raise Conflict(
            f"xung đột: {len(conflicts)} file đã bị sửa tiếp sau run — không ghi đè: {', '.join(conflicts[:20])}",
            data={"conflicts": conflicts},
        )
    blobs = BlobStore(store_dir, 1 << 62)
    root = Path(diff["root"])
    done = []
    for f in files:
        p = root / f["path"]
        if dry_run:
            done.append(f["path"])
            continue
        if f.get("before_sha") is None:
            if p.is_symlink() or p.exists():
                p.unlink()
        else:
            data = blobs.get(f["before_blob"])
            if data is None:
                raise HubError(f"thiếu bản lưu trước run của {f['path']}")
            p.parent.mkdir(parents=True, exist_ok=True)
            if data.startswith(b"symlink:") and len(data) < 4096 and f.get("status") != "added":
                # bản trước là symlink — dựng lại symlink
                try:
                    if p.is_symlink() or p.exists():
                        p.unlink()
                    os.symlink(data[len(b"symlink:"):].decode(), p)
                    done.append(f["path"])
                    continue
                except OSError:
                    pass
            p.write_bytes(data)
        done.append(f["path"])
    warnings = []
    if diff.get("commits_made"):
        warnings.append(f"run đã đổi HEAD ({(diff.get('head_before') or '')[:10]} → {(diff.get('head_after') or '')[:10]}); revert chỉ khôi phục nội dung file, KHÔNG đổi HEAD/nhánh")
    return {"reverted": done, "warnings": warnings, "dry_run": dry_run}
