"""Cache `node_modules` dùng chung giữa các worktree theo lockfile — `cfharness deps ensure|detach|status|gc`.

Vì sao: đo thật (12/2026) mỗi task tạo worktree riêng rồi `npm ci` lại từ đầu (6–30 phút/lần trên Windows), lặp lại sau mỗi lần
retry; 147 lần `npm ci` nền trong các run dài = ~19 giờ. Liên kết `node_modules` của repo chính (`workspace.link_deps`) chỉ dùng
được khi lockfile GIỐNG HỆT repo chính — task đổi phụ thuộc (sửa lỗ hổng, nâng thư viện) không dùng được.

Cách làm: khoá = sha256(package.json, lockfile, .npmrc, patches/, phiên bản node, nền tảng). `ensure <dir>`:
- `node_modules` đã là liên kết tới đúng mục cache → xong;
- mục cache đã có → junction (Windows) / symlink `node_modules` → `<cache>/<khoá>/node_modules`;
- chưa có → (giữ khoá theo khoá-cache + một slot nặng) chạy `npm ci` NGAY TRONG worktree (postinstall/patch-package chạy đúng ngữ
  cảnh repo) rồi CHUYỂN `node_modules` vào cache (rename, cùng ổ đĩa) và liên kết ngược lại. Task sau cùng lockfile chỉ mất vài giây.
Không cache (cài tại chỗ, như cũ): lockfile có phụ thuộc `file:`/`link:` hoặc workspaces (junction tuyệt đối sẽ trỏ sai sau khi
chuyển), pnpm, cache khác ổ đĩa với worktree.

`--replace` (dự án có `node_modules` riêng): bản cũ KHÔNG bao giờ nằm lại trong cây repo (trước đây `node_modules.old-*` làm git thấy
hơn 20 nghìn file lạ, diff sau run mất hàng giờ). Nó được rename — cùng ổ, tức thì — vào thùng rác `<cache>/trash/<mục>/node_modules`;
cache khác ổ thì vào `<dự án>/.cfharness-trash/` đã ghi vào `info/exclude` (kiểm bằng `git check-ignore`, không được thì dừng, chưa đổi
gì). Mỗi mục có `owner.json`: `held` (đang cài — cài lỗi thì trả bản cũ về chỗ cũ) → `disposable` (cài xong) → tiến trình nền xoá.
`purge_trash` chỉ xoá mục có `owner.json` của hub, gỡ junction/symlink mà không đi theo, file đang bị giữ thì để lần sau.

Chờ: không bao giờ chờ slot nặng trong khi giữ khoá — lấy slot trước, rồi THỬ khoá; khoá bận thì trả slot và chờ. `node_modules` cũ chỉ bị
gỡ khi thật sự bắt đầu cài/liên kết. Bên đang chờ slot thấy cache đã có bản cài thì rời hàng chờ và liên kết luôn.

Bảo vệ: `node_modules` liên kết vào cache là của CHUNG — guard (`guard/heavy.py`) từ chối `npm install/ci/uninstall/…` trong thư mục
đó (trừ `--package-lock-only`). Đổi phụ thuộc = sửa lockfile (`npm install <pkg> --package-lock-only`) rồi `deps ensure` lại.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .oscompat import IS_WINDOWS, detached_kwargs, no_window_kwargs

LOCK_NAMES = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml")
META = "meta.json"
DEFAULT_DIR = "~/.cache/cfharness-deps"
TRASH = "trash"  # <cache>/trash/<mục>/{owner.json, node_modules}
LOCAL_TRASH = ".cfharness-trash"  # cache khác ổ đĩa: thùng rác trong dự án, git bỏ qua qua info/exclude
OWNER = "owner.json"
HELD_DAYS = 7.0  # mục `held` của tiến trình đã chết giữa chừng: giữ chừng này rồi mới dọn
POLL_S = 2.0
RENAME_WAIT_S = 1.5


def cache_dir(config: Any = None) -> Path:
    d = None
    if config is not None:
        with contextlib.suppress(KeyError):
            d = config.get("workspace.deps_cache.dir")
    return Path(os.path.expanduser(str(d or DEFAULT_DIR))).resolve()


def _is_link(p: str | Path) -> bool:
    return os.path.islink(p) or os.path.isjunction(p)


def _real(p: str | Path) -> str:
    return os.path.normcase(os.path.realpath(p))


def _under(p: str | Path, base: str | Path) -> bool:
    a, b = _real(p), _real(base)
    return a == b or a.startswith(b.rstrip("\\/") + os.sep)


def linked_into_cache(project: str | Path, cache: Path) -> bool:
    """`<project>/node_modules` là liên kết trỏ vào cache dùng chung (guard dùng — chỉ stat/realpath, không đọc nội dung)."""
    nm = Path(project) / "node_modules"
    try:
        return _is_link(nm) and _under(nm, cache)
    except OSError:
        return False


_NODE_VER: dict[str, str] = {}


def node_version() -> str:
    """`node --version` (nhớ trong tiến trình). Không có node → ''."""
    if "v" not in _NODE_VER:
        exe = shutil.which("node")
        v = ""
        if exe:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                v = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20, **no_window_kwargs()).stdout.strip()
        _NODE_VER["v"] = v
    return _NODE_VER["v"]


def lockfile_of(project: Path) -> str | None:
    return next((n for n in LOCK_NAMES if (project / n).is_file()), None)


def uncacheable(project: Path, lockfile: str) -> str | None:
    """Lý do KHÔNG được cache (cài tại chỗ) hoặc None."""
    if lockfile == "pnpm-lock.yaml":
        return "pnpm dùng liên kết vào kho riêng — không chuyển node_modules được"
    try:
        pkg = json.loads((project / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return f"không đọc được package.json: {e}"[:200]
    if isinstance(pkg, dict) and pkg.get("workspaces"):
        return "package.json có workspaces (node_modules chứa liên kết tới thư mục trong repo)"
    try:
        text = (project / lockfile).read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return f"không đọc được {lockfile}: {e}"[:200]
    if '"link": true' in text or '"resolved": "file:' in text or "@file:" in text or '"file:' in text or "@link:" in text:
        return f"{lockfile} có phụ thuộc file:/link: (liên kết tuyệt đối sẽ trỏ sai sau khi chuyển vào cache)"
    return None


def deps_key(project: Path, lockfile: str) -> str:
    h = hashlib.sha256()

    def add(tag: str, data: bytes) -> None:
        h.update(tag.encode() + b"\0" + str(len(data)).encode() + b"\0" + data)

    add("package.json", (project / "package.json").read_bytes())
    add(lockfile, (project / lockfile).read_bytes())
    if (project / ".npmrc").is_file():
        add(".npmrc", (project / ".npmrc").read_bytes())
    patches = project / "patches"
    if patches.is_dir():
        for p in sorted(patches.rglob("*")):
            if p.is_file():
                add("patches/" + p.relative_to(patches).as_posix(), p.read_bytes())
    add("node", node_version().encode())
    add("platform", f"{sys.platform}-{platform.machine()}".encode())
    return h.hexdigest()[:24]


def install_argv(lockfile: str) -> list[str]:
    if lockfile == "yarn.lock":
        return ["yarn", "install", "--frozen-lockfile", "--non-interactive"]
    return ["npm", "ci", "--no-audit", "--no-fund"]


def _same_volume(a: Path, b: Path) -> bool:
    while not b.exists() and b != b.parent:  # cache chưa tạo: xét thư mục cha sẽ chứa nó
        b = b.parent
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def _make_link(target: Path, link: Path) -> None:
    from .workspace import _make_dir_link

    _make_dir_link(target, link)


def _unlink(p: Path) -> None:
    from .workspace import _unlink_dir_link

    _unlink_dir_link(p)


def _ensure_ignored(project: Path) -> None:
    from .workspace import _ensure_ignored as ign

    with contextlib.suppress(Exception):
        if (project / ".git").exists():
            ign(project, "node_modules")


def _project_name(project: Path) -> str:
    """Tên khoá/dấu của một thư mục dự án (`locks/project-<băm>`)."""
    return "project-" + hashlib.sha256(os.path.normcase(str(project)).encode()).hexdigest()[:24]


@contextlib.contextmanager
def _try_locks(cache: Path, names: list[str]) -> Iterator[bool]:
    """Thử lấy MỌI khoá, không chờ (không được thì nhả hết → False). Khoá: dự án (một ensure mỗi thư mục) và khoá-cache (hai task
    cùng lockfile chỉ cài một lần). Khoá hệ điều hành: tiến trình chết là tự nhả."""
    from .slots import _try_lock, _unlock

    d = cache / "locks"
    d.mkdir(parents=True, exist_ok=True)
    held: list[Any] = []
    try:
        for n in names:
            h = _try_lock(d / f"{n}.lock")
            if h is None:
                break
            held.append(h)
        yield len(held) == len(names)
    finally:
        for h in reversed(held):
            _unlock(h)


def _busy(cache: Path, names: list[str]) -> bool:
    names = [n for n in names if (cache / "locks" / f"{n}.lock").exists()]
    if not names:
        return False
    with _try_locks(cache, names) as free:
        return not free


def _wait_free(cache: Path, names: list[str], log: Callable[[str], None], done: Callable[[], bool] = lambda: False) -> None:
    """Chờ các khoá rảnh hoặc `done()`. Người gọi KHÔNG được giữ slot tự xin (tránh khoá chéo với bên đang cài)."""
    noted = False
    while not done() and _busy(cache, names):
        if not noted:
            log("[cfharness deps] tiến trình khác đang cài cho thư mục/lockfile này — chờ rồi dùng lại")
            noted = True
        time.sleep(POLL_S)


def _entry(cache: Path, key: str) -> Path:
    return cache / key


def _ready(cache: Path, key: str) -> bool:
    e = _entry(cache, key)
    return (e / META).is_file() and (e / "node_modules").is_dir()


def _touch(cache: Path, key: str, project: Path) -> None:
    mp = _entry(cache, key) / META
    try:
        meta = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    meta["last_used"] = time.time()
    links = [p for p in meta.get("links", []) if p != str(project)]
    meta["links"] = ([str(project)] + links)[:50]
    with contextlib.suppress(OSError):
        mp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")


def _rename_retry(src: Path, dst: Path, tries: int = 6) -> None:
    """Windows: rename thư mục lớn hay vướng tiến trình đang mở file (antivirus quét, node còn sót) → thử lại."""
    for i in range(tries):
        try:
            os.rename(src, dst)
            return
        except OSError as e:
            if i == tries - 1 or e.errno == errno.EXDEV:
                raise
            time.sleep(RENAME_WAIT_S * (i + 1))


# ------------------------------------------------------------------------------------------------------------ thùng rác


def _ignore_local_trash(project: Path) -> None:
    """Để git bỏ qua `LOCAL_TRASH`. Trong worktree liên kết, `--git-path info/exclude` trỏ về `info/exclude` của repo CHÍNH (git không đọc
    bản riêng theo worktree) nên mẫu không neo `/` — đúng cho mọi worktree và dự án ở thư mục con. Không bỏ qua được → OSError."""

    def git(*a: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *a], cwd=project, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
                              **no_window_kwargs())

    def ignored() -> bool:
        return git("check-ignore", "-q", f"{LOCAL_TRASH}/x").returncode == 0

    try:
        r = git("rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
        if r.returncode != 0 or ignored():  # ngoài repo git, hoặc đã bỏ qua
            if r.returncode != 0 and any((d / ".git").exists() for d in (project, *project.parents)):
                raise OSError(f"git không đọc được repo: {r.stderr.strip()[:200]}")
            return
        ex = Path(r.stdout.strip())
        ex.parent.mkdir(parents=True, exist_ok=True)
        with ex.open("a+", encoding="utf-8") as f:
            f.seek(0)
            cur = f.read()
            f.write(("" if not cur or cur.endswith("\n") else "\n") + f"{LOCAL_TRASH}/\n")
        if not ignored():
            raise OSError(f"git vẫn không bỏ qua {LOCAL_TRASH}/ (.gitignore của repo ghi đè info/exclude)")
    except (FileNotFoundError, subprocess.SubprocessError) as e:
        raise OSError(f"không chạy được git để bỏ qua {LOCAL_TRASH}/: {e}") from e


def _write_owner(entry: Path, project: Path, state: str, created: float | None = None) -> None:
    (entry / OWNER).write_text(json.dumps({"by": "cfharness", "state": state, "project": str(project),
                                           "created": created or time.time()}, ensure_ascii=False), encoding="utf-8")


def _read_owner(entry: Path) -> dict[str, Any] | None:
    """`owner.json` hợp lệ của hub, hoặc None (mục lạ → không đụng)."""
    try:
        d = json.loads((entry / OWNER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("by") == "cfharness" else None


def _to_trash(nm: Path, project: Path, cache: Path, state: str) -> Path:
    """Rename `nm` vào một mục thùng rác mới; trả mục đó. Lỗi → OSError và `nm` còn nguyên chỗ cũ."""
    if _same_volume(project, cache):
        root = cache / TRASH
    else:
        _ignore_local_trash(project)
        root = project / LOCAL_TRASH
    entry = root / f"{time.time_ns()}-{os.getpid()}"
    entry.mkdir(parents=True)
    try:
        _write_owner(entry, project, state)  # ghi TRƯỚC khi rename: chết giữa chừng vẫn biết mục này của ai
        _rename_retry(nm, entry / "node_modules")
    except BaseException:
        _drop_entry(entry)
        raise
    return entry


def _drop_entry(entry: Path) -> None:
    """Bỏ một mục đã rỗng (không còn node_modules). Còn thứ khác → để nguyên."""
    try:
        if [e.name for e in os.scandir(entry)] == [OWNER]:
            os.unlink(entry / OWNER)
        os.rmdir(entry)
        if entry.parent.name == LOCAL_TRASH:
            os.rmdir(entry.parent)
    except OSError:
        pass


def _trash_roots(project: Path, cache: Path) -> list[Path]:
    return [r for r in (cache / TRASH, project / LOCAL_TRASH) if r.is_dir() and not _is_link(r)]


def _trash_entries(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    out = []
    if _is_link(root) or not root.is_dir():
        return out
    for e in sorted(root.iterdir()):
        if _is_link(e) or not e.is_dir():
            continue
        o = _read_owner(e)
        if o is not None:
            out.append((e, o))
    return out


def _release_trash(project: Path, cache: Path) -> None:
    """Cài/liên kết xong → mọi bản cũ của dự án này xoá được, rồi dọn ở nền. Gọi khi giữ khoá dự án."""
    roots = _trash_roots(project, cache)
    found = False
    for root in roots:
        for e, o in _trash_entries(root):
            found = True
            if o.get("state") == "held" and o.get("project") == str(project):
                with contextlib.suppress(OSError):
                    _write_owner(e, project, "disposable", o.get("created"))
    if found:
        _spawn_purge(cache, roots)


def _spawn_purge(cache: Path, roots: list[Path]) -> None:
    """Dọn ở tiến trình nền tách rời để `ensure` trả về ngay. cwd = cache: không giữ thư mục worktree (Windows không xoá được thư mục đang
    là cwd). Bị kill cùng run cũng không sao: lần ensure/gc sau dọn tiếp."""
    with contextlib.suppress(OSError):
        subprocess.Popen([sys.executable, "-I", "-m", "cfharness.deps_cache", *map(str, roots)], cwd=cache, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, **detached_kwargs())


def _is_reparse_link(st: os.stat_result) -> bool:
    """symlink, junction hay reparse point nào khác TRỎ ĐI NƠI KHÁC (bit name-surrogate)."""
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_reparse_tag", 0) & 0x20000000)


def _rm_tree(p: str, deadline: float) -> bool:
    """Xoá `p`; liên kết thì gỡ chính nó, KHÔNG đi theo. File đang bị giữ / hết giờ → bỏ qua, trả False."""
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    is_dir = stat.S_ISDIR(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x10)
    if not _is_reparse_link(st) and is_dir:
        ok = True
        try:
            with os.scandir(p) as it:
                names = [e.path for e in it]
        except OSError:
            return False
        for x in names:
            if time.monotonic() > deadline:
                return False
            ok = _rm_tree(x, deadline) and ok
        if not ok:
            return False
    remove = os.rmdir if is_dir and not stat.S_ISLNK(st.st_mode) or (IS_WINDOWS and is_dir) else os.unlink
    try:
        remove(p)
    except OSError:
        # Windows: cờ chỉ-đọc. Bỏ qua liên kết (chmod đi theo) và hardlink (pnpm: cờ dùng chung với file gốc trong kho)
        if not IS_WINDOWS or _is_reparse_link(st) or (not is_dir and st.st_nlink > 1):
            return False
        try:
            os.chmod(p, stat.S_IWRITE)
            remove(p)
        except OSError:
            return False
    return True


def purge_trash(roots: list[Path], *, max_s: float = 900.0) -> dict[str, int]:
    """Xoá mục thùng rác CỦA HUB đã `disposable` (hoặc `held` quá `HELD_DAYS`). Một tiến trình dọn mỗi thùng; làm dở thì lần sau tiếp."""
    from .slots import _try_lock, _unlock

    deadline = time.monotonic() + max_s
    removed = left = 0
    for root in map(Path, roots):
        if _is_link(root) or not root.is_dir():
            continue
        try:
            lock = _try_lock(root / ".lock")
        except OSError:
            lock = None
        if lock is None:
            left += len(_trash_entries(root))
            continue
        try:
            tried: set[Path] = set()
            while todo := [x for x in _trash_entries(root) if x[0] not in tried]:  # mục mới thêm trong lúc dọn cũng được dọn
                for e, o in todo:
                    tried.add(e)
                    created = o.get("created") if isinstance(o.get("created"), (int, float)) else time.time()
                    if o.get("state") != "disposable" and time.time() - created < HELD_DAYS * 86400:
                        left += 1
                        continue
                    nm = os.path.abspath(e / "node_modules")
                    if IS_WINDOWS and not nm.startswith("\\\\"):
                        nm = "\\\\?\\" + nm  # đường dẫn dài hơn 260 ký tự
                    if _rm_tree(nm, deadline):
                        _drop_entry(e)
                    if e.exists():
                        left += 1
                    else:
                        removed += 1
        finally:
            _unlock(lock)
        if root.name == LOCAL_TRASH and not left:
            with contextlib.suppress(OSError):
                os.unlink(root / ".lock")
                os.rmdir(root)
    return {"removed": removed, "left": left}


# ------------------------------------------------------------------------------------------------------------ bản cài dở / khớp lockfile


def _marker(cache: Path, project: Path) -> Path:
    """Dấu "hub đang/đã cài dở trong dự án này" — còn lại khi cài lỗi hoặc tiến trình bị kill."""
    return cache / "locks" / f"{_project_name(project)}.json"


def _install_finished(nm: Path) -> bool:
    """npm ≥ 7 / yarn / pnpm ghi file này ở bước cuối của một lần cài xong."""
    return any((nm / n).is_file() for n in (".package-lock.json", ".yarn-integrity", ".modules.yaml"))


def _read_marker(project: Path, cache: Path) -> dict[str, Any]:
    try:
        d = json.loads(_marker(cache, project).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _is_partial(project: Path, cache: Path) -> bool:
    return _marker(cache, project).is_file() and not _install_finished(project / "node_modules")


def matches_lockfile(project: Path, lockfile: str) -> bool | None:
    """`node_modules` riêng có đúng phiên bản trong lockfile không, theo `node_modules/.package-lock.json` (npm ≥ 7). None = không biết."""
    try:
        have = json.loads((project / "node_modules" / ".package-lock.json").read_text(encoding="utf-8"))["packages"]
        want = {k: v for k, v in json.loads((project / lockfile).read_text(encoding="utf-8"))["packages"].items() if k}
        if any(k not in want or want[k].get("version") != v.get("version") for k, v in have.items() if k):
            return False
        return all(k in have or v.get("optional") or v.get("devOptional") or v.get("peer") for k, v in want.items())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _own_result(project: Path, cache: Path, lockfile: str) -> dict[str, Any]:
    """Kết quả khi dự án có `node_modules` riêng và không có `--replace`."""
    if _is_partial(project, cache):
        old = _read_marker(project, cache).get("moved_aside")
        return {"action": "incomplete", "ok": False,
                "note": "node_modules là bản cài dở của lần `deps ensure` trước (lỗi hoặc bị ngắt) — chạy lại với --replace; "
                        "không tự đổi tên node_modules trong repo" + (f". Bản cũ hơn: {old}" if old else "")}
    with contextlib.suppress(OSError):
        _marker(cache, project).unlink()
    m = matches_lockfile(project, lockfile)
    note = "thư mục đã có node_modules riêng — giữ nguyên"
    note += (", đã khớp lockfile, không cần làm gì thêm" if m else ", KHÔNG khớp lockfile (--replace để thay bằng bản đúng)" if m is False
             else " (chỉ dùng --replace khi nó không khớp lockfile hoặc bị hỏng)")
    return {"action": "own", "matches_lockfile": m, "note": note}


def status(project: str | Path, config: Any = None) -> dict[str, Any]:
    project = Path(project).resolve()
    cache = cache_dir(config)
    out: dict[str, Any] = {"project": str(project), "cache": str(cache)}
    if not (project / "package.json").is_file():
        return {**out, "node": False}
    lf = lockfile_of(project)
    out.update(node=True, lockfile=lf)
    nm = project / "node_modules"
    out["node_modules"] = ("link" if _is_link(nm) else "dir" if nm.is_dir() else "none")
    if _is_link(nm):
        out["target"] = os.path.realpath(nm)
        out["shared"] = linked_into_cache(project, cache)
    if lf:
        why = uncacheable(project, lf)
        if why:
            out["uncacheable"] = why
        else:
            key = deps_key(project, lf)
            out.update(key=key, cached=_ready(cache, key),
                       current=bool(out.get("shared")) and _real(nm) == _real(_entry(cache, key) / "node_modules"))
    return out


def _state(nm: Path) -> str:
    return "link" if _is_link(nm) else "dir" if nm.exists() else "none"


def _spawn(argv: list[str], cwd: Path, env: dict[str, str] | None) -> int:
    from .slots import resolve_argv

    return subprocess.call(resolve_argv(argv), cwd=str(cwd), env=env, **no_window_kwargs())


def _store(nm: Path, cache: Path, key: str, meta: dict[str, Any]) -> None:
    """Chuyển bản vừa cài vào cache. Lỗi → OSError, `node_modules` ở lại (hoặc được đưa về) dự án."""
    stage = cache / f"{key}.tmp-{os.getpid()}"
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    try:
        _rename_retry(nm, stage / "node_modules")
        (stage / META).write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        _rename_retry(stage, _entry(cache, key))
    except OSError:
        if (stage / "node_modules").is_dir():
            _rename_retry(stage / "node_modules", nm)  # lỗi nữa → ném, KHÔNG xoá stage: bản cài còn ở đó
        shutil.rmtree(stage, ignore_errors=True)
        raise


class _Swap:
    """Gỡ `node_modules` hiện tại ra khỏi dự án và trả lại nếu việc thay thế không xong. Dùng khi giữ khoá dự án."""

    def __init__(self, project: Path, cache: Path, log: Callable[[str], None]) -> None:
        self.project, self.cache, self.log = project, cache, log
        self.nm = project / "node_modules"
        self.entry: Path | None = None

    def take_out(self) -> None:
        if _is_link(self.nm):
            self.log(f"[cfharness deps] gỡ liên kết node_modules cũ ({os.path.realpath(self.nm)}) — lockfile đã khác")
            _unlink(self.nm)
        elif self.nm.exists() and _is_partial(self.project, self.cache):  # bản dở của lần trước: bỏ hẳn, giữ bản cũ thật của lần đó
            _to_trash(self.nm, self.project, self.cache, "disposable")
            old = Path(str(_read_marker(self.project, self.cache).get("moved_aside") or ".")).parent
            if any((e, o.get("state")) == (old, "held") for r in _trash_roots(self.project, self.cache) for e, o in _trash_entries(r)):
                self.entry = old
        elif self.nm.exists():
            self.entry = _to_trash(self.nm, self.project, self.cache, "held")
            self.log(f"[cfharness deps] đã chuyển node_modules cũ ra {self.entry / 'node_modules'} (tự xoá sau khi thay xong)")

    def put_back(self) -> bool:
        """Đưa bản cũ về; bản cài dở vào thùng rác. False = không có gì để trả, hoặc không trả được (đã báo vị trí)."""
        if self.entry is None:
            return False
        try:
            if _is_link(self.nm):
                _unlink(self.nm)
            elif self.nm.exists():
                _to_trash(self.nm, self.project, self.cache, "disposable")
            _rename_retry(self.entry / "node_modules", self.nm)
        except OSError as e:
            self.log(f"[cfharness deps] không đưa được node_modules cũ về ({e}) — bản cũ ở {self.entry / 'node_modules'}, "
                     f"giữ {HELD_DAYS:.0f} ngày")
            return False
        _drop_entry(self.entry)
        self.entry = None
        self.log("[cfharness deps] đã đưa node_modules cũ về chỗ cũ")
        _spawn_purge(self.cache, _trash_roots(self.project, self.cache))
        return True

    def info(self) -> dict[str, Any]:
        return {"moved_aside": str(self.entry / "node_modules")} if self.entry else {}


def ensure(project: str | Path, *, config: Any = None, home: Path | None = None, replace: bool = False,
           log: Callable[[str], None] | None = None, run: Callable[[list[str], Path], int] | None = None) -> dict[str, Any]:
    """Đảm bảo `<project>/node_modules` khớp lockfile hiện tại, dùng cache khi được. Trả dict kết quả (`action`: linked | installed
    | already | own | local | install_failed | incomplete | busy). `run` = hàm cài thay cho slot + npm (test).

    Lỗi cài → `ok=False`: có bản cũ (`replace`) thì đưa bản cũ về (`restored`), không thì để bản cài dở lại và lần sau báo `incomplete`.
    `busy` = node_modules đang bị tiến trình khác giữ hoặc không có chỗ an toàn để chuyển — chưa thay đổi gì."""
    log = log or (lambda s: print(s, file=sys.stderr, flush=True))
    project = Path(project).resolve()
    cache = cache_dir(config)
    out: dict[str, Any] = {"project": str(project), "cache": str(cache), "ok": True}
    if not (project / "package.json").is_file():
        raise ValueError(f"{project}: không có package.json — không phải dự án node")
    lf = lockfile_of(project)
    if lf is None:
        raise ValueError(f"{project}: không có lockfile (package-lock.json / yarn.lock) — tạo lockfile trước "
                         "(`npm install --package-lock-only`)")
    nm = project / "node_modules"
    why = uncacheable(project, lf)
    key = None if why else deps_key(project, lf)
    out.update(lockfile=lf, key=key)
    if key and not _same_volume(project, cache):
        why, key = "cache khác ổ đĩa", None
    target = _entry(cache, key) / "node_modules" if key else None
    pname = _project_name(project)
    names = [pname, *([key] if key else [])]

    def ready() -> bool:
        return key is not None and _ready(cache, key)

    def busy(e: OSError) -> dict[str, Any]:
        note = f"không chuyển được node_modules cũ ra ngoài ({e}) — chưa thay đổi gì; dừng dev server/test đang dùng nó rồi chạy lại"
        return {**out, "action": "busy", "ok": False, "note": note[:600]}

    while True:
        st = _state(nm)
        if st == "link" and target is not None and ready() and _real(nm) == _real(target):
            _touch(cache, key, project)  # type: ignore[arg-type]
            return {**out, "action": "already", "target": str(target)}
        if _busy(cache, [pname]):  # một ensure khác đang làm trong chính thư mục này: node_modules có thể đang dở
            _wait_free(cache, [pname], log)
            continue
        if st == "dir" and not replace:
            return {**out, **_own_result(project, cache, lf)}

        if ready():
            with _try_locks(cache, [pname]) as got:
                if not got or _state(nm) != st:
                    continue
                swap = _Swap(project, cache, log)
                try:
                    swap.take_out()
                except OSError as e:
                    return busy(e)
                try:
                    linked = _link(project, cache, key, log)  # type: ignore[arg-type]
                except BaseException:
                    swap.put_back()
                    raise
                if not linked:  # mục cache vừa bị gc
                    swap.put_back()
                    continue
                _finish(project, cache)
                return {**out, "action": "linked", "target": str(target), **swap.info()}

        if _busy(cache, names):
            _wait_free(cache, names, log, ready)
            continue
        from .slots import SlotCancelled

        try:
            with contextlib.ExitStack() as slot:
                env = slot.enter_context(_slot(config, home, install_argv(lf), project, log, ready)) if run is None else None
                with _try_locks(cache, names) as got:
                    if not got or ready() or _state(nm) != st:
                        continue
                    if key is None:
                        log(f"[cfharness deps] không dùng cache ({why}) — cài tại chỗ")
                        if why == "cache khác ổ đĩa":
                            log(f"[cfharness deps] đặt workspace.deps_cache.dir cùng ổ với {project} để dùng cache")
                    swap = _Swap(project, cache, log)
                    try:
                        swap.take_out()
                    except OSError as e:
                        return busy(e)
                    try:
                        r = _install(project, cache, key, lf, swap, log, (lambda a, c: _spawn(a, c, env)) if run is None else run,
                                     slot.close)
                    except BaseException:
                        if swap.put_back():
                            _marker(cache, project).unlink(missing_ok=True)
                        raise
                    if key is None:
                        r.update(action="local", reason=why)
                    return {**out, **r, **swap.info()}
        except SlotCancelled:
            continue


def _link(project: Path, cache: Path, key: str, log: Callable[[str], None]) -> bool:
    """Liên kết `node_modules` tới mục cache (giữ khoá-cache quanh việc ghi meta). False = mục không còn."""
    while True:
        with _try_locks(cache, [key]) as got:
            if got:
                if not _ready(cache, key):
                    return False
                _make_link(_entry(cache, key) / "node_modules", project / "node_modules")
                _ensure_ignored(project)
                _touch(cache, key, project)
                return True
        _wait_free(cache, [key], log)


def _finish(project: Path, cache: Path) -> None:
    _marker(cache, project).unlink(missing_ok=True)
    _release_trash(project, cache)


def _install(project: Path, cache: Path, key: str | None, lf: str, swap: _Swap, log: Callable[[str], None],
             run: Callable[[list[str], Path], int], release_slot: Callable[[], None]) -> dict[str, Any]:
    """Cài trong dự án rồi đưa vào cache (`key` None = để tại chỗ). Gọi khi giữ khoá dự án + khoá-cache và một slot; slot trả ngay
    khi lệnh cài xong."""
    nm, argv = project / "node_modules", install_argv(lf)
    mark = _marker(cache, project)
    mark.write_text(json.dumps({"project": str(project), "key": key, "started": time.time(), **swap.info()}, ensure_ascii=False),
                    encoding="utf-8")
    t0 = time.monotonic()
    log(f"[cfharness deps] {f'chưa có bản cài cho lockfile này ({key}) — ' if key else ''}{' '.join(argv)} trong {project}")
    rc = run(argv, project)
    release_slot()
    if rc != 0:
        restored = swap.put_back()
        if restored or not nm.exists():
            mark.unlink(missing_ok=True)
        return {"action": "install_failed", "ok": False, "exit_code": rc, "restored": restored}
    if key is None:
        _finish(project, cache)
        return {"ok": True, "exit_code": rc}
    try:
        _store(nm, cache, key, {"key": key, "lockfile": lf, "node": node_version(), "created": time.time(), "last_used": time.time(),
                                "source": str(project), "install_s": round(time.monotonic() - t0, 1), "links": []})
    except OSError as e:
        if not nm.exists():
            raise
        log(f"[cfharness deps] không chuyển được node_modules vào cache ({e}) — giữ bản cài tại chỗ")
        _finish(project, cache)
        return {"action": "local", "reason": f"không chuyển vào cache: {e}"[:200], "ok": True}
    target = _entry(cache, key) / "node_modules"
    _make_link(target, nm)
    _ensure_ignored(project)
    _touch(cache, key, project)
    _finish(project, cache)
    return {"action": "installed", "installed": True, "target": str(target)}


def _slot(config: Any, home: Path | None, argv: list[str], project: Path, log: Callable[[str], None],
          cancel: Callable[[], bool]) -> contextlib.AbstractContextManager[dict[str, str]]:
    """Một slot nặng (dùng chung với `cfharness slot run`); rời hàng chờ khi cache đã có bản cài."""
    from . import slots
    from .paths import resolve_home

    n = slots.DEFAULT_SLOTS
    if config is not None:
        with contextlib.suppress(KeyError):
            n = config.get("workspace.heavy.slots") or n
    return slots.session(home or resolve_home(), n, label=" ".join(argv), cwd=str(project), log=log, cancel=cancel, poll_s=POLL_S)


def detach(project: str | Path) -> dict[str, Any]:
    """Gỡ liên kết `node_modules` (không đụng nội dung cache). Sau đó thư mục không có node_modules — tự cài nếu cần."""
    nm = Path(project).resolve() / "node_modules"
    if not _is_link(nm):
        return {"project": str(Path(project).resolve()), "detached": False, "note": "node_modules không phải liên kết"}
    target = os.path.realpath(nm)
    _unlink(nm)
    return {"project": str(Path(project).resolve()), "detached": True, "target": target}


def entries(config: Any = None) -> list[dict[str, Any]]:
    cache = cache_dir(config)
    out = []
    if not cache.is_dir():
        return out
    for e in sorted(cache.iterdir()):
        mp = e / META
        if not mp.is_file():
            continue
        try:
            meta = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        live = [p for p in meta.get("links", []) if _is_link(Path(p) / "node_modules")
                and _real(Path(p) / "node_modules") == _real(e / "node_modules")]
        out.append({"key": e.name, "path": str(e), "last_used": meta.get("last_used"), "source": meta.get("source"),
                    "node": meta.get("node"), "live_links": live})
    return out


def gc(config: Any = None, *, older_than_days: float = 14.0, dry_run: bool = False) -> dict[str, Any]:
    """Xoá mục cache không còn worktree nào liên kết tới VÀ lâu không dùng. Mục đang có liên kết không bao giờ bị xoá."""
    now = time.time()
    removed, kept = [], []
    for e in entries(config):
        old = (now - float(e.get("last_used") or 0)) > older_than_days * 86400
        if e["live_links"] or not old:
            kept.append(e["key"])
            continue
        removed.append(e["key"])
        if not dry_run:
            p = Path(e["path"])
            trash = p.with_name(p.name + f".del-{os.getpid()}")
            try:
                os.rename(p, trash)  # đổi tên trước: ensure đồng thời không thấy mục "nửa xoá"
            except OSError:
                continue
            shutil.rmtree(trash, ignore_errors=True)
    root = cache_dir(config) / TRASH
    trash_r = {"removed": 0, "left": len(_trash_entries(root))} if dry_run else purge_trash([root])
    return {"removed": removed, "kept": kept, "trash": trash_r, "dry_run": dry_run}


if __name__ == "__main__":  # tiến trình dọn nền (`_spawn_purge`)
    purge_trash([Path(a) for a in sys.argv[1:]])
