"""Slot cho lệnh NẶNG (cài phụ thuộc, build, test có coverage) — giới hạn số lệnh nặng chạy CÙNG LÚC trên máy, giữa mọi agent.

Đo thật (12/2026): 12 run cùng `npm ci`/build một lúc → mỗi lệnh chậm gấp nhiều lần (đĩa/CPU tranh nhau), run chạm giới hạn thời gian.
`cfharness slot run -- <lệnh>` lấy một trong N slot rồi mới chạy; hết slot thì CHỜ. Không cần daemon: mỗi slot là một file khoá
`<HUB_HOME>/slots/<kind>/slot-<i>.lock` giữ bằng khoá hệ điều hành (msvcrt / flock) → tiến trình chết (kể cả bị kill) là hệ điều hành
tự nhả, không có slot "kẹt". File `slot-<i>.json` cạnh đó ghi ai đang giữ (pid, lệnh, thư mục, giờ) cho `cfharness slot status`.

Số slot: `workspace.heavy.slots` (mặc định 2). Guard (`guard/heavy.py`) từ chối lệnh nặng KHÔNG đi qua `slot run`.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .oscompat import IS_WINDOWS, no_window_kwargs

DEFAULT_SLOTS = 2
MAX_SLOTS = 32
KINDS = ("heavy",)


def slots_dir(home: Path, kind: str = "heavy") -> Path:
    return Path(home) / "slots" / kind


def _try_lock(path: Path) -> Any:
    """Mở + khoá độc quyền KHÔNG chờ. Trả handle (giữ mở = giữ slot) hoặc None nếu tiến trình khác đang giữ."""
    f = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+b")
    try:
        if IS_WINDOWS:  # pragma: no cover — chỉ chạy trên Windows
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def _unlock(handle: Any) -> None:
    try:
        if IS_WINDOWS:  # pragma: no cover
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:  # pragma: no cover
        pass
    handle.close()


def _clamp(n: Any) -> int:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return DEFAULT_SLOTS
    return max(1, min(MAX_SLOTS, n))


def _holder_path(d: Path, i: int) -> Path:
    return d / f"slot-{i}.json"


def holders(home: Path, n: int, kind: str = "heavy") -> list[dict[str, Any]]:
    """Slot đang bị giữ (đọc file `slot-<i>.json` của slot ĐANG khoá). Dò khoá bằng cách thử lấy rồi nhả ngay."""
    d = slots_dir(home, kind)
    out: list[dict[str, Any]] = []
    if not d.is_dir():
        return out
    for i in range(_clamp(n)):
        lp = d / f"slot-{i}.lock"
        if not lp.exists():
            continue
        h = _try_lock(lp)
        if h is not None:  # tự lấy được → không ai giữ
            _unlock(h)
            continue
        info: dict[str, Any] = {"slot": i}
        try:
            info.update(json.loads(_holder_path(d, i).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        out.append(info)
    return out


@contextlib.contextmanager
def acquire(home: Path, n: int, *, kind: str = "heavy", label: str = "", cwd: str | None = None, poll_s: float = 2.0,
            timeout_s: float | None = None, on_wait: Callable[[list[dict[str, Any]]], None] | None = None) -> Iterator[int]:
    """Giữ một slot trong khối `with`. Hết slot → chờ (gọi `on_wait(holders)` một lần khi bắt đầu chờ và mỗi ~60 s).
    `timeout_s` hết mà chưa có slot → TimeoutError."""
    d = slots_dir(home, kind)
    d.mkdir(parents=True, exist_ok=True)
    n = _clamp(n)
    start = time.monotonic()
    last_note = None
    while True:
        for i in range(n):
            h = _try_lock(d / f"slot-{i}.lock")
            if h is None:
                continue
            try:
                info = {"pid": os.getpid(), "label": label[:300], "cwd": cwd or os.getcwd(),
                        "since": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "waited_s": round(time.monotonic() - start, 1)}
                with contextlib.suppress(OSError):
                    _holder_path(d, i).write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
                yield i
            finally:
                with contextlib.suppress(OSError):
                    _holder_path(d, i).unlink()
                _unlock(h)
            return
        now = time.monotonic()
        if timeout_s is not None and now - start >= timeout_s:
            raise TimeoutError(f"chờ slot {kind} quá {int(timeout_s)} s")
        if on_wait is not None and (last_note is None or now - last_note >= 60):
            last_note = now
            on_wait(holders(home, n, kind))
        time.sleep(poll_s)


def resolve_argv(argv: list[str]) -> list[str]:
    """Windows: `npm`/`npx`… là file .cmd — subprocess với list cần đường dẫn đầy đủ (shutil.which tìm theo PATHEXT)."""
    if not argv:
        return argv
    exe = shutil.which(argv[0])
    return [exe, *argv[1:]] if exe else argv


def run(home: Path, n: int, argv: list[str], *, kind: str = "heavy", cwd: str | None = None,
        log: Callable[[str], None] | None = None) -> int:
    """Chạy `argv` khi đã giữ slot; trả mã thoát của lệnh. stdin/stdout/stderr đi thẳng (không bắt)."""
    log = log or (lambda s: print(s, file=sys.stderr, flush=True))

    def waiting(hs: list[dict[str, Any]]) -> None:
        who = "; ".join(f"slot {h['slot']}: pid {h.get('pid', '?')} {str(h.get('label') or '')[:80]}" for h in hs) or "?"
        log(f"[cfharness slot] đang chờ slot {kind} ({len(hs)}/{_clamp(n)} đang bận: {who})")

    t0 = time.monotonic()
    with acquire(home, n, kind=kind, label=" ".join(argv), cwd=cwd, on_wait=waiting) as i:
        waited = time.monotonic() - t0
        if waited >= 1:
            log(f"[cfharness slot] có slot {kind} #{i} sau {waited:.0f} s chờ")
        return subprocess.call(resolve_argv(argv), cwd=cwd, **no_window_kwargs())
