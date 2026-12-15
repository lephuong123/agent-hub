"""Đích GHI của một lượt gọi tool — cho khoá LƯỜI theo repo (B1 "khoá theo repo, lười" 2026-12, docs/dev-notes/workspace-parallel.md).

Workspace "đa repo" (thư mục không phải git chứa repo con, vd `~/Workspace`) và `extra_write_roots` không bị khoá lúc vào hàng;
`GuardService.lazy_lock_check` khoá repo (hoặc thư mục con không chứa repo) lúc run GHI lần đầu vào đó. Module này chỉ trả các ĐƯỜNG
DẪN tuyệt đối mà lượt gọi có thể ghi (không ghi gì; chỉ realpath/kiểm thư mục tồn tại — gọi trong thread) — tính khoá ở `WorkspaceLocks.lazy_key`.

Nguyên tắc: điều phối giữa agent hợp tác (không phải ranh giới an ninh — sandbox/guard lo phần đó), nghiêng về KHOÁ KHI KHÔNG CHẮC:
- Write/Edit/MultiEdit/NotebookEdit → đường dẫn file.
- Bash: mỗi lệnh đơn có thư mục làm việc riêng (theo `cd`/`pushd`, `git -C`). Lệnh CHỈ ĐỌC đã biết (`ls`, `cat`, `grep`, `git status|log|
  diff|show`…) không ghi; lệnh khác (kể cả lệnh lạ: `npm test`, `python x.py`, `make`) → thư mục làm việc của nó là đích + mọi đối số
  trông như đường dẫn (thư mục cha tồn tại). Chuyển hướng `>`/`>>` (trừ `/dev/null`) luôn là đích. `sh -c`/`bash -c`/`$(..)` phân tích đệ quy. Không phân
  tích được → thư mục làm việc là đích.
"""

from __future__ import annotations

import os

from . import shell
from .leases import FILE_WRITE_TOOLS, _abs, _base, _strip_wrappers

READ_ONLY_CMDS = frozenset({
    "ls", "ll", "la", "cat", "bat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "ag", "ack", "fd", "tree", "wc", "stat",
    "file", "du", "df", "pwd", "echo", "printf", "which", "whereis", "type", "true", "false", "test", "[", "date", "basename", "dirname",
    "realpath", "readlink", "diff", "cmp", "uniq", "jq", "yq", "cut", "tr", "sleep", "id", "whoami", "uname", "hostname", "ps", "pgrep",
    "history", "man", "help", "tput", "clear", "column", "nl", "od", "hexdump", "xxd", "strings", "md5", "md5sum", "shasum", "sha1sum",
    "sha256sum", "cksum", "env", "printenv", "locale", "nproc", "uptime", "free", "lsof", "exit", "wait", "set", "unset", "export",
    "alias", "command", "hash", "ulimit", "umask", "shopt", "popd", "dirs", "jobs", "sort",
})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_GIT_READ_ONLY = frozenset({"status", "log", "diff", "show", "rev-parse", "ls-files", "ls-tree", "blame", "grep", "describe", "shortlog",
                            "cat-file", "whatchanged", "help", "version", "rev-list", "merge-base", "name-rev", "for-each-ref",
                            "show-ref", "check-ignore", "count-objects", "var"})
_FIND_WRITE = frozenset({"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"})
_BRANCH_WRITE = frozenset({"-d", "-D", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy", "-f", "--force", "-u", "--set-upstream-to",
                           "--unset-upstream", "--edit-description", "--track", "-t"})
_NULL = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "nul"})
_WRITE_REDIRECTS = (">", ">>", ">|", "&>", "&>>", "<>")


def write_targets(tool_name: str, tool_input: dict, cwd: str) -> list[str]:
    """Đường dẫn tuyệt đối lượt gọi có thể ghi (thư mục hoặc file; có thể chưa tồn tại). [] = chỉ đọc / không liên quan."""
    if tool_name in FILE_WRITE_TOOLS:
        raw = (tool_input or {}).get(FILE_WRITE_TOOLS[tool_name])
        return [_abs(raw, cwd)] if isinstance(raw, str) and raw else []
    if tool_name != "Bash":
        return []
    cmd = (tool_input or {}).get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return []
    return list(dict.fromkeys(bash_targets(cmd, cwd)))


def _git_read_only(texts: list[str]) -> tuple[bool, list[str]]:
    """(chỉ đọc?, các `-C <dir>` đã gặp). Lệnh con: bảng chỉ đọc; `branch`/`tag`/`remote`/`stash`/`worktree`/`config` theo đối số."""
    i = 0
    cdirs: list[str] = []
    while i < len(texts) and texts[i].startswith("-"):
        if texts[i] == "-C" and i + 1 < len(texts):
            cdirs.append(texts[i + 1])
            i += 2
        elif texts[i] in ("-c", "--config-env", "--git-dir", "--work-tree", "--namespace", "--exec-path") and i + 1 < len(texts):
            i += 2
        else:
            i += 1
    if i >= len(texts):
        return True, cdirs
    sub, rest = texts[i], texts[i + 1:]
    if sub in _GIT_READ_ONLY:
        return True, cdirs
    if sub == "branch":
        return not any(t in _BRANCH_WRITE for t in rest) and all(t.startswith("-") for t in rest), cdirs
    if sub == "tag":
        return not rest or all(t in ("-l", "--list", "-n") or t.startswith("--sort") or t.startswith("--contains") for t in rest), cdirs
    if sub == "remote":
        return not rest or rest[0] in ("-v", "--verbose", "show", "get-url"), cdirs
    if sub == "stash":
        return rest[:1] in (["list"], ["show"]), cdirs
    if sub == "worktree":
        return rest[:1] == ["list"], cdirs
    if sub == "config":
        return any(t in ("--get", "--get-all", "--get-regexp", "--list", "-l") for t in rest), cdirs
    return False, cdirs


def _pathlike(text: str) -> bool:
    return bool(text) and not text.startswith("-") and ("/" in text or text in (".", "..") or text.startswith("~"))


def bash_targets(command: str, cwd: str, *, _depth: int = 0) -> list[str]:
    if _depth > 3:
        return [cwd]
    res = shell.parse(shell.normalize(command))
    if res.error:
        return [cwd]  # không phân tích được → coi như ghi vào thư mục làm việc (khoá khi không chắc)
    out: list[str] = []
    cur = cwd
    for c in res.commands:
        for op, w in c.redirects:
            if op in _WRITE_REDIRECTS and w.literal and w.literal.lower() not in _NULL and not w.literal.startswith("&"):
                out.append(_abs(w.literal, cur) if not w.dynamic else cur)
        words = _strip_wrappers(c.words)
        if not words:
            continue
        base = _base(words[0].literal)
        args = words[1:]
        texts = [a.literal for a in args]
        if base in ("cd", "pushd"):
            if texts and not texts[0].startswith("-") and not args[0].dynamic:
                cur = _abs(texts[0], cur)
            continue
        if base in _SHELLS and "-c" in texts:
            i = texts.index("-c")
            if i + 1 < len(texts):
                out += bash_targets(texts[i + 1], cur, _depth=_depth + 1)
            continue
        if base == "git":
            ro, cdirs = _git_read_only(texts)
            if not ro:
                out.append(_abs(cdirs[-1], cur) if cdirs else cur)
            continue
        if base == "find":
            if any(t in _FIND_WRITE for t in texts):
                out.append(cur)
                out += [_abs(t, cur) for t in texts if _pathlike(t)]
            continue
        if base == "sed" and not any(t == "-i" or t.startswith("-i") or t == "--in-place" or t.startswith("--in-place=") for t in texts):
            continue
        if base == "sort" and any(t == "-o" or t.startswith("-o") or t.startswith("--output") for t in texts):
            out.append(cur)
            continue
        if base in READ_ONLY_CMDS:
            continue
        out.append(cur)  # lệnh ghi đã biết hoặc lệnh lạ → thư mục làm việc + đối số dạng đường dẫn (có thư mục cha thật — bỏ `s/a/b` của sed…)
        for t, a in zip(texts, args):
            if _pathlike(t) and not a.dynamic:
                p = _abs(t, cur)
                if os.path.isdir(os.path.dirname(p)):
                    out.append(p)
    for sub in res.substitutions:
        out += bash_targets(sub, cur, _depth=_depth + 1)
    return [os.path.normpath(p) for p in out if p]
