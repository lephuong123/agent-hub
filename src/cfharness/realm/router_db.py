"""`router.db` — gợi ý của router cho portal (plan-studio-id-routing PR3). File RIÊNG cạnh `portal.db`.

- Router (`realm/router.py`) là writer DUY NHẤT; portal chỉ đọc (`mode=ro`). portal.db vẫn chỉ có portal ghi — router không bao giờ ghi vào đó.
- Bảng `router_hints(studio_id PK, stale_at)`: router ghi khi upstream của một Studio `ready` từ chối kết nối (hub chết / đã ngủ mà portal
  chưa biết) → vòng `tick` của portal đối chiếu lại Studio đó với admind (`PortalService.refresh_router_hints`). Router xoá gợi ý khi
  upstream trả lời lại.
- Chỉ ID + mốc thời gian — không có nội dung request/response.
- Migration theo `PRAGMA user_version`, danh sách `MIGRATIONS` chỉ THÊM phần tử mới.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable

from .ids import valid_studio_id

log = logging.getLogger("cfharness.realm.router_db")

MIGRATIONS: list[str] = [
    # v1
    """
    CREATE TABLE router_hints (
        studio_id TEXT PRIMARY KEY,
        stale_at REAL NOT NULL
    );
    """,
]

# Không ghi lại cùng một Studio dày hơn mức này (mỗi request bị từ chối không thành một lần ghi đĩa).
WRITE_EVERY_S = 30.0


class RouterHints:
    """Phía router: ghi/xoá gợi ý. Mọi lỗi ghi chỉ log — router vẫn phục vụ (gợi ý là tối ưu, không phải điều kiện đúng)."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self._lock = threading.Lock()
        self._known: dict[str, float] = {}  # studio_id → stale_at đã ghi (RAM) — để request thành công không phải đọc DB
        fresh = not self.path.exists()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None, timeout=5)
        if fresh:
            try:
                os.chmod(self.path, 0o600)
            except OSError:  # best-effort: Windows / FS không hỗ trợ chmod — thư mục dữ liệu hệ vẫn 0700
                pass
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._migrate()
        for sid, at in self.conn.execute("SELECT studio_id, stale_at FROM router_hints").fetchall():
            self._known[str(sid)] = float(at)

    def _migrate(self) -> None:
        ver = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        for i, sql in enumerate(MIGRATIONS[ver:], start=ver + 1):
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                for stmt in _split(sql):
                    self.conn.execute(stmt)
                self.conn.execute(f"PRAGMA user_version={i}")
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    def version(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    def mark_stale(self, studio_id: str) -> bool:
        """Upstream của Studio từ chối kết nối. Trả True khi đã ghi (không ghi lại trong `WRITE_EVERY_S`)."""
        if not valid_studio_id(studio_id):
            return False
        now = self.clock()
        with self._lock:
            prev = self._known.get(studio_id)
            if prev is not None and now - prev < WRITE_EVERY_S:
                return False
            try:
                self.conn.execute("INSERT INTO router_hints(studio_id, stale_at) VALUES (?,?) "
                                  "ON CONFLICT(studio_id) DO UPDATE SET stale_at=excluded.stale_at", (studio_id, now))
            except sqlite3.Error as e:
                log.warning("ghi router_hints lỗi: %s", e.__class__.__name__)
                return False
            self._known[studio_id] = now
            return True

    def clear(self, studio_id: str) -> None:
        """Upstream trả lời lại → bỏ gợi ý (chỉ chạm DB khi RAM biết có gợi ý)."""
        with self._lock:
            if studio_id not in self._known:
                return
            try:
                self.conn.execute("DELETE FROM router_hints WHERE studio_id=?", (studio_id,))
            except sqlite3.Error as e:
                log.warning("xoá router_hints lỗi: %s", e.__class__.__name__)
                return
            self._known.pop(studio_id, None)

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error as e:  # pragma: no cover — đóng kết nối không bao giờ cần xử lý thêm
            log.debug("đóng router.db lỗi: %s", e.__class__.__name__, exc_info=True)


def _split(sql: str) -> list[str]:
    out, buf = [], ""
    for line in sql.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def read_hints(path: Path, *, since: float = 0.0) -> list[tuple[str, float]]:
    """Phía portal: đọc gợi ý (`mode=ro`) mới hơn `since`. Chưa có file / bảng / lỗi đọc → []."""
    p = Path(path)
    if not p.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error as e:
        log.info("mở router.db (đọc) lỗi: %s", e.__class__.__name__)
        return []
    try:
        rows = conn.execute("SELECT studio_id, stale_at FROM router_hints WHERE stale_at > ? ORDER BY stale_at LIMIT 500",
                            (float(since),)).fetchall()
    except sqlite3.Error as e:
        log.info("đọc router_hints lỗi: %s", e.__class__.__name__)
        return []
    finally:
        conn.close()
    return [(str(s), float(t)) for s, t in rows if valid_studio_id(s)]
