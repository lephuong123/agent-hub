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

Bảo vệ: `node_modules` liên kết vào cache là của CHUNG — guard (`guard/heavy.py`) từ chối `npm install/ci/uninstall/…` trong thư mục
đó (trừ `--package-lock-only`). Đổi phụ thuộc = sửa lockfile (`npm install <pkg> --package-lock-only`) rồi `deps ensure` lại.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .oscompat import no_window_kwargs

LOCK_NAMES = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml")
META = "meta.json"
DEFAULT_DIR = "~/.cache/cfharness-deps"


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


@contextlib.contextmanager
def _key_lock(cache: Path, key: str, log: Callable[[str], None]) -> Iterator[None]:
    """Khoá theo khoá-cache: hai task cùng lockfile → task sau CHỜ task trước cài xong rồi dùng lại."""
    from .slots import _try_lock, _unlock

    d = cache / "locks"
    d.mkdir(parents=True, exist_ok=True)
    noted = False
    while True:
        h = _try_lock(d / f"{key}.lock")
        if h is not None:
            break
        if not noted:
            log(f"[cfharness deps] tiến trình khác đang cài đúng bộ phụ thuộc này ({key}) — chờ rồi dùng lại")
            noted = True
        time.sleep(2)
    try:
        yield
    finally:
        _unlock(h)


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


def _rename_retry(src: Path, dst: Path, tries: int = 8) -> None:
    """Windows: rename thư mục lớn hay vướng tiến trình đang mở file (antivirus quét, node còn sót) → thử lại."""
    for i in range(tries):
        try:
            os.rename(src, dst)
            return
        except OSError:
            if i == tries - 1:
                raise
            time.sleep(1.5 * (i + 1))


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


def ensure(project: str | Path, *, config: Any = None, home: Path | None = None, replace: bool = False,
           log: Callable[[str], None] | None = None, run: Callable[[list[str], Path], int] | None = None) -> dict[str, Any]:
    """Đảm bảo `<project>/node_modules` khớp lockfile hiện tại, dùng cache khi được. Trả dict kết quả (`action`: linked | installed
    | already | own | local). Lỗi cài → `ok=False` (node_modules cài dở để nguyên cho agent xem log)."""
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
    target = _entry(cache, key) / "node_modules" if key else None

    if _is_link(nm):
        if target is not None and _real(nm) == _real(target) and _ready(cache, key):  # type: ignore[arg-type]
            _touch(cache, key, project)  # type: ignore[arg-type]
            return {**out, "action": "already", "target": str(target)}
        log(f"[cfharness deps] gỡ liên kết node_modules cũ ({os.path.realpath(nm)}) — lockfile đã khác")
        _unlink(nm)
    elif nm.exists():
        if not replace:
            return {**out, "action": "own", "note": "thư mục đã có node_modules riêng — giữ nguyên (thêm --replace để bỏ nó và dùng cache)"}
        aside = project / f"node_modules.old-{os.getpid()}-{int(time.time())}"
        _rename_retry(nm, aside)
        log(f"[cfharness deps] đã chuyển node_modules riêng sang {aside.name} (tự xoá được khi không cần)")
        out["moved_aside"] = str(aside)

    run = run or _default_run(config, home, log)
    if key is None or target is None:
        log(f"[cfharness deps] không dùng cache ({why}) — cài tại chỗ")
        rc = run(install_argv(lf), project)
        return {**out, "action": "local", "reason": why, "ok": rc == 0, "exit_code": rc}
    cache.mkdir(parents=True, exist_ok=True)
    if not _same_volume(project, cache):
        log(f"[cfharness deps] cache {cache} khác ổ đĩa với {project} — cài tại chỗ (đặt workspace.deps_cache.dir cùng ổ để dùng cache)")
        rc = run(install_argv(lf), project)
        return {**out, "action": "local", "reason": "cache khác ổ đĩa", "ok": rc == 0, "exit_code": rc}

    with _key_lock(cache, key, log):
        if not _ready(cache, key):
            t0 = time.monotonic()
            log(f"[cfharness deps] chưa có bản cài cho lockfile này ({key}) — {' '.join(install_argv(lf))} trong {project}")
            rc = run(install_argv(lf), project)
            if rc != 0:
                return {**out, "action": "install_failed", "ok": False, "exit_code": rc}
            stage = cache / f"{key}.tmp-{os.getpid()}"
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)
            stage.mkdir(parents=True)
            try:
                _rename_retry(nm, stage / "node_modules")
            except OSError as e:
                shutil.rmtree(stage, ignore_errors=True)
                log(f"[cfharness deps] không chuyển được node_modules vào cache ({e}) — giữ bản cài tại chỗ")
                return {**out, "action": "local", "reason": f"không chuyển vào cache: {e}"[:200], "ok": True}
            meta = {"key": key, "lockfile": lf, "node": node_version(), "created": time.time(), "last_used": time.time(),
                    "source": str(project), "install_s": round(time.monotonic() - t0, 1), "links": []}
            (stage / META).write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
            _rename_retry(stage, _entry(cache, key))
            out["installed"] = True
        _make_link(target, nm)
        _ensure_ignored(project)
        _touch(cache, key, project)
    return {**out, "action": "installed" if out.get("installed") else "linked", "target": str(target)}


def _default_run(config: Any, home: Path | None, log: Callable[[str], None]) -> Callable[[list[str], Path], int]:
    """Cài trong một slot nặng (dùng chung với `cfharness slot run`)."""
    from . import slots
    from .paths import resolve_home

    n = slots.DEFAULT_SLOTS
    if config is not None:
        with contextlib.suppress(KeyError):
            n = config.get("workspace.heavy.slots") or n

    def _run(argv: list[str], cwd: Path) -> int:
        return slots.run(home or resolve_home(), n, argv, cwd=str(cwd), log=log)

    return _run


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
    return {"removed": removed, "kept": kept, "dry_run": dry_run}
