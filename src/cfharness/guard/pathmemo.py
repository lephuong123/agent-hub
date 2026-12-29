"""Nhớ `os.path.realpath` và danh sách vùng bảo vệ TRONG PHẠM VI MỘT lần phân loại.

Một lệnh Bash có thể hỏi realpath hàng nghìn lần (mỗi đối số × mỗi thư mục trong `$PATH`), trên event loop của daemon. Trong
`scope()` mỗi đường dẫn chỉ hỏi đĩa một lần; ra khỏi scope thì bỏ hết — KHÔNG giữ qua lần gọi tool khác, nên symlink đổi giữa hai
lệnh vẫn được thấy. Ngoài scope: gọi thẳng `os.path.realpath`. Theo thread. Lỗi không được nhớ.
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterator, TypeVar

T = TypeVar("T")
_local = threading.local()


@contextmanager
def scope() -> Iterator[None]:
    if getattr(_local, "memo", None) is not None:  # lồng nhau (lệnh trong lệnh) → dùng chung
        yield
        return
    _local.memo = {}
    try:
        yield
    finally:
        _local.memo = None


def memo(key: Any, fn: Callable[[], T]) -> T:
    m = getattr(_local, "memo", None)
    if m is None:
        return fn()
    if key not in m:
        m[key] = fn()
    return m[key]


def realpath(p: str) -> str:
    return memo(("realpath", p), lambda: os.path.realpath(p))
