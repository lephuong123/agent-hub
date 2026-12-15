"""Lệnh NẶNG và `node_modules` dùng chung — bước kiểm của `GuardService.check` (TRƯỚC lối tắt trust, như lease: đây là điều phối
tài nguyên chung của máy, không phải quyền; agent trust full cũng chịu).

Hai luật (bật/tắt bằng `workspace.heavy.enforce`):
- `deps_shared`: npm/yarn/pnpm đổi `node_modules` (install/ci/uninstall/update/…) trong thư mục mà `node_modules` là liên kết vào cache
  dùng chung (deps_cache.py) → deny: lệnh đó sẽ ghi đè bản cài của MỌI worktree khác cùng lockfile. Áp cả khi đã bọc `slot run`.
  `--package-lock-only` / `--dry-run` không đụng node_modules → cho qua.
- `heavy_unslotted`: cài phụ thuộc, build (npm/yarn/pnpm run build*, react-scripts/craco/vite/next build, webpack), test có coverage
  KHÔNG đi qua `cfharness slot run --` → deny kèm cách bọc. Đo thật (12/2026): 12 run cùng npm ci/build một lúc → mọi lệnh chậm gấp nhiều
  lần, run chạm giới hạn thời gian.

Phân tích THUẦN (`ops`, không đụng đĩa trừ realpath của `cd`); lỗi phân tích → [] (điều phối, không phải an ninh — guard/classifier
vẫn phân loại lệnh như thường). Dev server (`npm start`, `vite`, `webpack serve|--watch`) không tính là nặng: chạy lâu, giữ slot mãi.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .. import names as _names
from . import shell
from .leases import _NPM_MUT, _PNPM_MUT, _SHELLS, _WRAPPERS, _YARN_MUT, _abs, _base, _global, _strip_wrappers, _sub


@dataclass
class HeavyOp:
    kind: str  # heavy | pkg_mutate
    what: str  # mô tả ngắn, vd `npm ci`, `npm run build`
    cwd: str  # thư mục lệnh chạy (sau `cd` / `--prefix`), tuyệt đối


HEAVY_SCRIPT = re.compile(r"(?i)(^|[:_-])(build|coverage|test[:_-]?ci|ci[:_-]?test)([:_-]|$)|^build")
_NO_NODE_MODULES = ("--package-lock-only", "--dry-run", "--lockfile-only")
_NPM_RUN = frozenset({"run", "run-script", "rum", "urn"})
_NPM_TEST = frozenset({"test", "t", "tst"})
_BUILDERS = frozenset({"react-scripts", "craco", "vite", "next", "nuxt", "ng", "rsbuild", "parcel"})
_ENV_RUNNERS = frozenset({"env-cmd", "cross-env", "dotenv"})


def _script_heavy(name: str | None, args: list[str]) -> bool:
    return bool(name) and (bool(HEAVY_SCRIPT.search(name or "")) or "--coverage" in args)


def _npm(texts: list[str], cur: str, out: list[HeavyOp], in_slot: bool) -> str:
    """npm … → op; trả cwd hiệu lực (`--prefix X`)."""
    for i, t in enumerate(texts):
        if t in ("--prefix", "-C") and i + 1 < len(texts):
            cur = _abs(texts[i + 1], cur)
        elif t.startswith("--prefix="):
            cur = _abs(t.split("=", 1)[1], cur)
    rest = [t for i, t in enumerate(texts) if not (i > 0 and texts[i - 1] in ("--prefix", "-C"))]
    sub = _sub(rest)
    if sub in _NPM_MUT and not _global(rest) and not any(t in _NO_NODE_MODULES for t in rest):
        out.append(HeavyOp("pkg_mutate", f"npm {sub}", cur))
        if not in_slot:
            out.append(HeavyOp("heavy", f"npm {sub}", cur))
    elif not in_slot and sub in _NPM_RUN:
        after = rest[rest.index(sub) + 1:]
        script = _sub(after)
        if _script_heavy(script, after):
            out.append(HeavyOp("heavy", f"npm run {script}", cur))
    elif not in_slot and sub in _NPM_TEST and "--coverage" in rest:
        out.append(HeavyOp("heavy", "npm test --coverage", cur))
    return cur


def _yarn_pnpm(base: str, texts: list[str], cur: str, out: list[HeavyOp], in_slot: bool) -> None:
    sub = _sub(texts)
    mut = _YARN_MUT if base == "yarn" else _PNPM_MUT
    if (sub is None and base == "yarn") or (sub in mut and not _global(texts) and "global" not in texts
                                            and not any(t in _NO_NODE_MODULES for t in texts)):
        out.append(HeavyOp("pkg_mutate", f"{base} {sub or 'install'}", cur))
        if not in_slot:
            out.append(HeavyOp("heavy", f"{base} {sub or 'install'}", cur))
        return
    if in_slot or sub is None:
        return
    if sub == "run":
        after = texts[texts.index("run") + 1:]
        script = _sub(after)
    else:
        after, script = texts[texts.index(sub) + 1:], sub
    if _script_heavy(script, after) or (sub == "test" and "--coverage" in texts):
        out.append(HeavyOp("heavy", f"{base} {'run ' if sub == 'run' else ''}{script}", cur))


def _tool(base: str, texts: list[str], cur: str, out: list[HeavyOp]) -> None:
    """Công cụ gọi thẳng (qua npx hoặc .bin): builder, webpack, jest/vitest có coverage."""
    sub = _sub(texts)
    if base in _BUILDERS and sub == "build":
        out.append(HeavyOp("heavy", f"{base} build", cur))
    elif base in ("react-scripts", "craco") and sub == "test" and "--coverage" in texts:
        out.append(HeavyOp("heavy", f"{base} test --coverage", cur))
    elif base in ("webpack", "webpack-cli") and sub not in ("serve", "watch") and not ({"--watch", "-w", "serve"} & set(texts)):
        out.append(HeavyOp("heavy", "webpack", cur))
    elif base in ("jest", "vitest") and any(t == "--coverage" or t.startswith("--coverage=") for t in texts):
        out.append(HeavyOp("heavy", f"{base} --coverage", cur))


def _is_slot_run(base: str, texts: list[str]) -> int | None:
    """`cfharness [--json|--home X] slot run [--] <lệnh>` → chỉ số bắt đầu lệnh bên trong (trong `texts`); khác → None."""
    if base not in _names.HUB_CLI_NAMES:
        return None
    i = 0
    while i < len(texts) and texts[i].startswith("--") and texts[i] not in ("--",):
        i += 2 if texts[i] == "--home" else 1
    if texts[i:i + 2] != ["slot", "run"]:
        return None
    j = i + 2
    if j < len(texts) and texts[j] == "--":
        j += 1
    return j


def ops(command: str, cwd: str, *, in_slot: bool = False, _depth: int = 0) -> list[HeavyOp]:
    if not command or _depth > 3:
        return []
    res = shell.parse(shell.normalize(command))
    if res.error:
        return []
    out: list[HeavyOp] = []
    cur = cwd
    for c in res.commands:
        cwd_out = [cur]
        out += _words([w.literal for w in _strip_wrappers(c.words)], cur, in_slot, _depth, cwd_out)
        cur = cwd_out[0]
    for sub in res.substitutions:
        out += ops(sub, cur, in_slot=in_slot, _depth=_depth + 1)
    return out


def _words(words: list[str], cur: str, in_slot: bool, depth: int, cwd_out: list[str]) -> list[HeavyOp]:
    out: list[HeavyOp] = []
    while words and _base(words[0]) in _WRAPPERS:  # wrapper lồng sau env-runner/npx
        words = words[1:]
    if not words:
        return out
    base, texts = _base(words[0]), words[1:]
    if base in ("cd", "pushd"):
        if texts and not texts[0].startswith("-") and shell.DYN not in texts[0]:
            cwd_out[0] = _abs(texts[0], cur)
        return out
    if base in _SHELLS and "-c" in texts:
        i = texts.index("-c")
        if i + 1 < len(texts):
            out += ops(texts[i + 1], cur, in_slot=in_slot, _depth=depth + 1)
        return out
    j = _is_slot_run(base, texts)
    if j is not None:
        return _words(texts[j:], cur, True, depth + 1, [cur])
    if base in ("npx", "pnpx", "bunx") or (base in ("pnpm", "yarn") and texts[:1] == ["exec"]) or (base == "npm" and texts[:1] == ["exec"]):
        k = 1 if base in ("pnpm", "yarn", "npm") else 0
        while k < len(texts) and texts[k].startswith("-"):
            k += 2 if texts[k] in ("-p", "--package", "-c", "--call") else 1
        if texts[k:k + 1] == ["--"]:
            k += 1
        return _words(texts[k:], cur, in_slot, depth + 1, [cur])
    if base in _ENV_RUNNERS:
        k = 0
        while k < len(texts) and (texts[k].startswith("-") or "=" in texts[k]):
            k += 2 if texts[k] in ("-f", "--file", "-e", "--environments", "-r", "--rc-file", "-c", "--path") else 1
        return _words(texts[k:], cur, in_slot, depth + 1, [cur])
    if base == "npm":
        _npm(texts, cur, out, in_slot)
    elif base in ("yarn", "pnpm"):
        _yarn_pnpm(base, texts, cur, out, in_slot)
    elif not in_slot:
        _tool(base, texts, cur, out)
    return out


def _slot_hint(what: str) -> str:
    return f"`cfharness slot run -- {what} …`"


def check(hub: Any, run: dict[str, Any], tool_name: str, tool_input: dict[str, Any], cwd: str) -> dict[str, Any] | None:
    """None = cho đi tiếp luồng guard; dict {rule, reason, message, cwd} = deny NGAY (không mở approval)."""
    if tool_name != "Bash":
        return None
    try:
        if not hub.config.get("workspace.heavy.enforce"):
            return None
    except KeyError:
        return None
    cmd = (tool_input or {}).get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    found = ops(cmd, cwd)
    if not found:
        return None
    from .. import deps_cache

    cache = deps_cache.cache_dir(hub.config)
    for op in found:
        if op.kind == "pkg_mutate" and deps_cache.linked_into_cache(op.cwd, cache):
            return {"rule": "deps_shared", "cwd": op.cwd,
                    "reason": f"`{op.what}` trong {op.cwd}: node_modules là bản cài DÙNG CHUNG của cache (deps_cache)",
                    "message": f"[cfharness] `{op.what}` is blocked in {op.cwd}: its node_modules is a shared cached install used by other "
                               "worktrees with the same lockfile, and this command would overwrite it for all of them. "
                               "If you only need dependencies for the current lockfile, run `cfharness deps ensure .` (it is already "
                               "linked, so it returns at once). To change dependencies, update package.json and the lockfile without "
                               "touching node_modules (`npm install <pkg> --package-lock-only`, which is allowed here), then run "
                               "`cfharness deps ensure .` to link an install that matches the new lockfile (installed once if needed). "
                               "Use `cfharness deps detach .` only if you really need a private node_modules."}
    for op in found:
        if op.kind != "heavy":
            continue
        tool, _, sub = op.what.partition(" ")
        if tool in ("npm", "yarn", "pnpm") and sub in _NPM_MUT | _YARN_MUT | _PNPM_MUT:
            how = ("Install dependencies with `cfharness deps ensure .` instead: it links a cached install for the same lockfile in "
                   "seconds, and installs only once (inside a slot) when the lockfile is new. If you need a different install command "
                   f"(for example adding a package), wrap it: {_slot_hint(op.what)}.")
        else:
            how = ("Wrap it so it waits for a free slot: `cfharness slot run -- <your exact command>` "
                   f"(for example {_slot_hint(op.what)}).")
        return {"rule": "heavy_unslotted", "cwd": op.cwd,
                "reason": f"`{op.what}` là lệnh nặng nhưng không đi qua `cfharness slot run` (workspace.heavy.slots)",
                "message": f"[cfharness] `{op.what}` is a heavy command (dependency install, build or coverage run). Only a few may run "
                           f"at the same time on this machine, so it must go through a slot. {how} Run long commands with "
                           "run_in_background and wait for the completion notification; do not poll with sleep loops."}
    return None
