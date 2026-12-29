"""Slot cho lệnh NẶNG (cài phụ thuộc, build, test có coverage) — giới hạn số lệnh nặng chạy CÙNG LÚC trên máy, giữa mọi agent.

Đo thật (12/2026): 12 run cùng `npm ci`/build một lúc → mỗi lệnh chậm gấp nhiều lần (đĩa/CPU tranh nhau), run chạm giới hạn thời gian.
`cfharness slot run -- <lệnh>` lấy một trong N slot rồi mới chạy; hết slot thì CHỜ. Không cần daemon: mỗi slot là một file khoá
`<HUB_HOME>/slots/<kind>/slot-<i>.lock` giữ bằng khoá hệ điều hành (msvcrt / flock) → tiến trình chết (kể cả bị kill) là hệ điều hành
tự nhả, không có slot "kẹt". File `slot-<i>.json` cạnh đó ghi ai đang giữ (pid, lệnh, thư mục, giờ) cho `cfharness slot status`.

Hàng chờ `queue/`: đến trước được trước, và mỗi run giữ tối đa một slot. Trước 29/12/2026 ai thử khoá trúng lúc thì được: một lệnh
`deps ensure` chờ 34 phút trong khi các lệnh gửi sau chạy trước, còn một run chạy hai luồng chiếm cả hai slot hàng giờ.
`slot run` lồng nhau dùng lại slot đang giữ (`held_by_parent`) nên không tự khoá chính mình.

Số slot: `workspace.heavy.slots` (mặc định 2). Guard (`guard/heavy.py`) từ chối lệnh nặng KHÔNG đi qua `slot run`.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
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
ENV_RUN_ID = "CFHARNESS_RUN_ID"
ENV_HELD = "CFHARNESS_SLOT_HELD"  # `<slot>:<pid>` cho tiến trình con của `slot run`


class SlotCancelled(Exception):
    """`acquire(cancel=…)`: lý do cần slot không còn (vd bản cài đã có trong cache) → rời hàng chờ."""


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


def _queue_dir(home: Path, kind: str) -> Path:
    return slots_dir(home, kind) / "queue"


@contextlib.contextmanager
def _mutex(d: Path, deadline: float | None = None) -> Iterator[None]:
    """Khoá ngắn quanh một bước đọc/sửa hàng chờ (vài ms) — nhờ nó việc dò vé và cấp slot không giẫm chân nhau."""
    while (h := _try_lock(d / "queue.lock")) is None:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("chờ khoá hàng chờ slot quá lâu")
        time.sleep(0.01)
    try:
        yield
    finally:
        _unlock(h)


def _ticket_info(p: Path) -> dict[str, Any]:
    """Tên vé `<số thứ tự>.<pid>.<run|->.lock` → thông tin."""
    seq, pid, run, *_ = [*p.name.split("."), "", "", ""]
    return {"seq": int(seq) if seq.isdigit() else 0, "pid": int(pid) if pid.isdigit() else None,
            "run": run if run not in ("", "-", "lock") else None}


def _live_tickets(q: Path, own: Path | None = None) -> list[Path]:
    """Vé còn sống theo thứ tự đến (gọi khi giữ `_mutex`). Vé lấy khoá được = tiến trình chờ đã chết → xoá."""
    out = []
    for p in sorted(q.glob("*.lock")):
        if p != own and (h := _try_lock(p)) is not None:
            _unlock(h)
            with contextlib.suppress(OSError):
                p.unlink()
            continue
        out.append(p)
    return out


def waiters(home: Path, kind: str = "heavy") -> list[dict[str, Any]]:
    """Lệnh đang chờ slot, người đến trước ở đầu."""
    q = _queue_dir(home, kind)
    if not q.is_dir():
        return []
    with _mutex(q.parent):
        return [_ticket_info(p) for p in _live_tickets(q)]


def _my_turn(tickets: list[Path], own: Path, busy_runs: set[str]) -> bool:
    """Vé `own` có phải vé ĐẦU TIÊN được phép chạy không. Vé của run đang giữ slot bị bỏ qua (mỗi run tối đa một slot)."""
    for p in tickets:
        if _ticket_info(p)["run"] not in busy_runs:
            return p == own
    return False


@contextlib.contextmanager
def acquire(home: Path, n: int, *, kind: str = "heavy", label: str = "", cwd: str | None = None, poll_s: float = 2.0,
            timeout_s: float | None = None, on_wait: Callable[[list[dict[str, Any]]], None] | None = None,
            run_id: str | None = None, cancel: Callable[[], bool] | None = None) -> Iterator[int]:
    """Giữ một slot trong khối `with`. Hết slot → chờ (gọi `on_wait(holders)` một lần khi bắt đầu chờ và mỗi ~60 s).
    `timeout_s` hết mà chưa có slot → TimeoutError. `cancel()` trả True trong lúc chờ → SlotCancelled.

    Đến trước được trước: mỗi người chờ giữ một vé có số thứ tự trong `queue/` (khoá hệ điều hành → chết là vé hết hiệu lực).
    `run_id` (mặc định env CFHARNESS_RUN_ID): mỗi run giữ tối đa MỘT slot; None (người gõ tay) → không giới hạn."""
    d, q = slots_dir(home, kind), _queue_dir(home, kind)
    q.mkdir(parents=True, exist_ok=True)
    n = _clamp(n)
    run_id = re.sub(r"[^\w-]", "_", run_id or os.environ.get(ENV_RUN_ID) or "") or None
    start = time.monotonic()
    deadline = None if timeout_s is None else start + timeout_s
    with _mutex(d, deadline):
        last = max((_ticket_info(p)["seq"] for p in _live_tickets(q)), default=0)
        ticket = q / f"{last + 1:08d}.{os.getpid()}.{run_id or '-'}.lock"
        th = _try_lock(ticket)
    if th is None:  # pragma: no cover — số thứ tự là duy nhất dưới mutex
        raise OSError(f"không khoá được vé chờ slot {ticket}")

    def drop_ticket() -> None:
        nonlocal th
        if th is not None:
            _unlock(th)
            th = None
            with contextlib.suppress(OSError):
                ticket.unlink()

    last_note = None
    slot, handle = -1, None
    try:
        while handle is None:
            with _mutex(d, deadline):
                busy = {str(h["run"]) for h in holders(home, n, kind) if h.get("run")}
                if _my_turn(_live_tickets(q, ticket), ticket, busy):
                    for i in range(n):
                        handle = _try_lock(d / f"slot-{i}.lock")
                        if handle is not None:
                            slot = i
                            info = {"pid": os.getpid(), "run": run_id, "label": label[:300], "cwd": cwd or os.getcwd(),
                                    "since": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "waited_s": round(time.monotonic() - start, 1)}
                            with contextlib.suppress(OSError):
                                _holder_path(d, i).write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
                            drop_ticket()
                            break
            if handle is not None:
                break
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise TimeoutError(f"chờ slot {kind} quá {int(timeout_s or 0)} s")
            if cancel is not None and cancel():
                raise SlotCancelled
            if on_wait is not None and (last_note is None or now - last_note >= 60):
                last_note = now
                on_wait(holders(home, n, kind))
            time.sleep(poll_s)
        yield slot
    finally:
        drop_ticket()
        if handle is not None:
            with contextlib.suppress(OSError):
                _holder_path(d, slot).unlink()
            _unlock(handle)


def held_by_parent(home: Path, kind: str = "heavy") -> bool:
    """Tiến trình này chạy BÊN TRONG một `slot run` còn giữ slot (env `ENV_HELD` = `<slot>:<pid>`, đối chiếu với file người giữ)."""
    i, _, pid = os.environ.get(ENV_HELD, "").partition(":")
    if not (i.isdigit() and pid.isdigit()):
        return False
    try:
        return json.loads(_holder_path(slots_dir(home, kind), int(i)).read_text(encoding="utf-8")).get("pid") == int(pid)
    except (OSError, ValueError, AttributeError):
        return False


def resolve_argv(argv: list[str]) -> list[str]:
    """Windows: `npm`/`npx`… là file .cmd — subprocess với list cần đường dẫn đầy đủ (shutil.which tìm theo PATHEXT)."""
    if not argv:
        return argv
    exe = shutil.which(argv[0])
    return [exe, *argv[1:]] if exe else argv


@contextlib.contextmanager
def session(home: Path, n: int, *, label: str, kind: str = "heavy", cwd: str | None = None, log: Callable[[str], None] | None = None,
            cancel: Callable[[], bool] | None = None, poll_s: float = 2.0) -> Iterator[dict[str, str]]:
    """Giữ slot (dùng lại slot của tiến trình cha nếu có), báo khi phải chờ; trả env cho tiến trình con chạy trong slot đó."""
    log = log or (lambda s: print(s, file=sys.stderr, flush=True))

    def waiting(hs: list[dict[str, Any]]) -> None:
        who = "; ".join(f"slot {h['slot']}: pid {h.get('pid', '?')} {str(h.get('label') or '')[:80]}" for h in hs) or "?"
        log(f"[cfharness slot] đang chờ slot {kind} ({len(hs)}/{_clamp(n)} đang bận: {who})")
        mine = os.environ.get(ENV_RUN_ID)
        if mine and any(h.get("run") == mine for h in hs):
            log("[cfharness slot] this run already holds a slot; each run gets one at a time, so this command starts when that one ends")

    if held_by_parent(home, kind):
        yield dict(os.environ)
        return
    t0 = time.monotonic()
    with acquire(home, n, kind=kind, label=label, cwd=cwd, on_wait=waiting, cancel=cancel, poll_s=poll_s) as i:
        waited = time.monotonic() - t0
        if waited >= 1:
            log(f"[cfharness slot] có slot {kind} #{i} sau {waited:.0f} s chờ")
        yield {**os.environ, ENV_HELD: f"{i}:{os.getpid()}"}


def run(home: Path, n: int, argv: list[str], *, kind: str = "heavy", cwd: str | None = None,
        log: Callable[[str], None] | None = None) -> int:
    """Chạy `argv` khi đã giữ slot; trả mã thoát của lệnh. stdin/stdout/stderr đi thẳng (không bắt)."""
    with session(home, n, label=" ".join(argv), kind=kind, cwd=cwd, log=log) as env:
        return subprocess.call(resolve_argv(argv), cwd=cwd, env=env, **no_window_kwargs())
