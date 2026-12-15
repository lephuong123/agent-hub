"""Dọn chỗ trống trong hub.db khi rảnh (plan-parallel-perf-mcp-accounts §A.3) — `hub.db_maintenance`.

Retention xoá event (recovery.purge_retention) chỉ trả trang về freelist của SQLite: file hub.db KHÔNG nhỏ đi. Dịch vụ này thu lại chỗ:
- DB ở chế độ `auto_vacuum=INCREMENTAL` → `PRAGMA incremental_vacuum(N)` theo lô nhỏ (mỗi lô giữ khoá ghi rất ngắn, nghỉ giữa các lô để
  writer của daemon chen vào), tới khi freelist dưới ngưỡng hoặc hết `incremental_max_s`.
- DB cũ (`auto_vacuum=NONE`, mặc định của SQLite) → MỘT lần `VACUUM` đầy đủ (kèm `PRAGMA auto_vacuum=INCREMENTAL` → từ đó về sau chỉ cần
  incremental), tối đa mỗi `full_interval_days`, chỉ khi chỗ trống ≥ `min_free_mb` VÀ ≥ `min_free_ratio`, trong `quiet_hours` (giờ máy),
  đĩa còn ≥ 2 × cỡ DB. VACUUM giữ khoá ghi suốt thời gian chạy → trong lúc đó `busy_timeout` của kết nối ghi daemon được nới (writer CHỜ
  thay vì lỗi "database is locked"), rồi trả lại.

Chỉ chạy khi RẢNH: không run `queued|running`, không hoạt động run trong `idle_s`, không đang sao lưu / xuất gói / nhập (khoá
`backup._LOCK`, `hub_transfer._LOCK` được GIỮ trong lúc dọn → sao lưu/xuất gói chờ, không chụp DB đang VACUUM), không đóng băng
(`runs.export_quiesced`), không trong `backup_margin_min` phút trước lượt sao lưu theo lịch (`backup.schedule`). Chạy ở luồng phụ, kết nối
riêng. Log CHỈ metadata (chế độ, cỡ trước/sau, số trang, thời gian). Trạng thái lần gần nhất: `hub_state db_maintenance.last`.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .events import HubEvent
    from .hub import Hub

log = logging.getLogger("cfharness.db_maintenance")

STATE = "db_maintenance.last"
FULL_BUSY_TIMEOUT_MS = 600_000  # trong lúc VACUUM đầy đủ: writer của daemon chờ khoá (tối đa 10 phút) thay vì lỗi ngay sau 5 s
NORMAL_BUSY_TIMEOUT_MS = 5000  # = Store.__init__


def db_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """Số trang/freelist/chế độ auto_vacuum (chỉ đọc)."""
    ps = int(conn.execute("PRAGMA page_size").fetchone()[0])
    pc = int(conn.execute("PRAGMA page_count").fetchone()[0])
    fl = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    av = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0])
    return {"page_size": ps, "page_count": pc, "freelist": fl, "auto_vacuum": av, "size_bytes": ps * pc, "free_bytes": ps * fl,
            "free_ratio": (fl / pc) if pc else 0.0}


def _in_hours(spec: Any, now: datetime) -> bool:
    """`"01:00-06:00"` (giờ máy, được phép qua nửa đêm). Rỗng/None = luôn được."""
    if not spec:
        return True
    try:
        a, b = str(spec).split("-", 1)
        ha, ma = (int(x) for x in a.strip().split(":"))
        hb, mb = (int(x) for x in b.strip().split(":"))
    except ValueError:
        return False  # cấu hình hỏng → không chạy VACUUM đầy đủ (chặt hơn)
    cur, lo, hi = now.hour * 60 + now.minute, ha * 60 + ma, hb * 60 + mb
    return lo <= cur < hi if lo <= hi else (cur >= lo or cur < hi)


class DbMaintenance:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self._task: asyncio.Task[Any] | None = None
        self.running = False
        self.clock: Callable[[], float] = time.time
        self.last_skip: str | None = None
        hub.bus.add_listener(self._on_event)

    # ------------------------------------------------------------------ cấu hình
    def cfg(self) -> dict[str, Any]:
        try:
            return dict(self.hub.config.get("db_maintenance") or {})
        except KeyError:
            return {}

    def _f(self, key: str, default: float) -> float:
        try:
            v = self.cfg().get(key)
            return default if v is None else float(v)
        except (TypeError, ValueError):
            return default

    # ------------------------------------------------------------------ điều kiện
    def _locks_busy(self) -> bool:
        from . import backup, hub_transfer

        return backup._LOCK.locked() or hub_transfer._LOCK.locked() or bool(getattr(getattr(self.hub, "backups", None), "running", False))

    def _near_backup(self) -> bool:
        b = getattr(self.hub, "backups", None)
        if b is None:
            return False
        try:
            nxt = b.next_due()
        except Exception:  # best-effort: lịch hỏng → không coi là gần giờ sao lưu
            log.debug("không đọc được lịch sao lưu", exc_info=True)
            return False
        if nxt is None:
            return False
        return nxt.timestamp() - self.clock() < self._f("backup_margin_min", 30) * 60

    def skip_reason(self) -> str | None:
        """Lý do KHÔNG dọn lúc này (None = được). Chỉ RAM + vài truy vấn có index — gọi trên event loop."""
        from .runs import export_quiesced

        if not self.cfg().get("enabled", True):
            return "disabled"
        if export_quiesced(self.hub):
            return "export_quiesced"
        if self._locks_busy():
            return "backup_or_transfer"
        if self._near_backup():
            return "backup_window"
        if getattr(getattr(self.hub, "runs", None), "active", None):
            return "runs_active"
        conn = self.hub.store.conn
        if conn.execute("SELECT 1 FROM runs WHERE status IN ('queued','running','waiting_human') LIMIT 1").fetchone():
            return "runs_active"
        last = self.hub.store.last_activity_at()
        if last:
            try:
                at = datetime.fromisoformat(last.replace("Z", "+00:00")).timestamp()
            except ValueError:
                at = 0.0
            if self.clock() - at < self._f("idle_s", 1800):
                return "not_idle"
        return None

    def plan(self, st: dict[str, Any], now: datetime | None = None) -> str | None:
        """`incremental` | `full` | None theo thống kê DB + cấu hình."""
        if st["free_bytes"] < self._f("min_free_mb", 64) * 1024 * 1024:
            return None
        if st["auto_vacuum"] == 2:
            return "incremental"
        if st["free_ratio"] < self._f("min_free_ratio", 0.1):
            return None
        now = now or datetime.fromtimestamp(self.clock()).astimezone()
        if not _in_hours(self.cfg().get("quiet_hours", "01:00-06:00"), now):
            return None
        last = self.last() or {}
        if last.get("mode") == "full" and last.get("at"):
            try:
                at = datetime.fromisoformat(str(last["at"]).replace("Z", "+00:00"))
            except ValueError:
                at = None
            if at is not None and datetime.now(timezone.utc) - at < timedelta(days=self._f("full_interval_days", 7)):
                return None
        try:
            free_disk = shutil.disk_usage(self.hub.paths.home).free
        except OSError:
            return None
        if free_disk < 2 * st["size_bytes"]:
            return "no_disk"
        return "full"

    def last(self) -> dict[str, Any] | None:
        try:
            v = self.hub.store.state_get(STATE)
        except Exception:  # best-effort: chỉ để xét chu kỳ/hiển thị
            log.debug("không đọc được trạng thái dọn DB", exc_info=True)
            return None
        return v if isinstance(v, dict) else None

    # ------------------------------------------------------------------ dọn (luồng phụ, kết nối riêng)
    def _connect(self, busy_ms: int) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.hub.store.path), isolation_level=None, check_same_thread=False, timeout=busy_ms / 1000)
        c.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
        return c

    def _incremental(self) -> dict[str, Any]:
        pages = max(64, int(self._f("incremental_pages", 2048)))
        budget = self._f("incremental_max_s", 30)
        floor = self._f("min_free_mb", 64) * 1024 * 1024 / 2  # dọn xuống dưới nửa ngưỡng để không chạy lại liền
        t0 = time.monotonic()
        c = self._connect(1000)
        freed = 0
        try:
            while time.monotonic() - t0 < budget:
                st = db_stats(c)
                if st["free_bytes"] <= floor or st["freelist"] == 0:
                    break
                before = st["freelist"]
                c.execute(f"PRAGMA incremental_vacuum({pages})").fetchall()
                after = int(c.execute("PRAGMA freelist_count").fetchone()[0])
                freed += max(0, before - after)
                if after >= before:
                    break
                time.sleep(0.2)  # nhường khoá ghi cho daemon
            c.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        finally:
            c.close()
        return {"pages_freed": freed}

    def _full(self) -> dict[str, Any]:
        c = self._connect(FULL_BUSY_TIMEOUT_MS)
        try:
            c.execute("PRAGMA auto_vacuum=INCREMENTAL")  # áp dụng bởi VACUUM ngay sau → từ nay chỉ cần incremental_vacuum
            c.execute("VACUUM")
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        finally:
            c.close()
        return {}

    def _run_sync(self, mode: str) -> dict[str, Any]:
        """Giữ khoá sao lưu + xuất gói (không chụp DB đang dọn) rồi dọn. Khoá bận → bỏ lượt."""
        from . import backup, hub_transfer

        if not backup._LOCK.acquire(blocking=False):
            return {"skipped": "backup_or_transfer"}
        try:
            if not hub_transfer._LOCK.acquire(blocking=False):
                return {"skipped": "backup_or_transfer"}
            try:
                return self._incremental() if mode == "incremental" else self._full()
            finally:
                hub_transfer._LOCK.release()
        finally:
            backup._LOCK.release()

    async def tick(self) -> dict[str, Any] | None:
        """Một nhịp: rảnh + có chỗ đáng thu → dọn ở luồng phụ, ghi `hub_state db_maintenance.last` + log metadata."""
        if self.running:
            return None
        why = self.skip_reason()
        self.last_skip = why
        if why is not None:
            return None
        st = db_stats(self.hub.store.conn)  # PRAGMA đọc header — rẻ
        mode = self.plan(st)
        if mode == "no_disk":
            self.last_skip = "no_disk"
            log.warning("bỏ VACUUM hub.db: đĩa còn ít hơn 2 lần cỡ DB (%d MB)", st["size_bytes"] // (1024 * 1024))
            return None
        if mode is None:
            return None
        self.running = True
        wconn = self.hub.store._wconn
        t0 = time.monotonic()
        try:
            if mode == "full":
                wconn.execute(f"PRAGMA busy_timeout={FULL_BUSY_TIMEOUT_MS}")
            extra = await asyncio.to_thread(self._run_sync, mode)
        except sqlite3.Error as e:
            log.warning("dọn hub.db (%s) lỗi: %s", mode, type(e).__name__, exc_info=True)
            return {"mode": mode, "error": type(e).__name__}
        finally:
            if mode == "full":
                wconn.execute(f"PRAGMA busy_timeout={NORMAL_BUSY_TIMEOUT_MS}")
            self.running = False
        if extra.get("skipped"):
            self.last_skip = str(extra["skipped"])
            return None
        after = db_stats(self.hub.store.conn)
        from .events import iso

        rec = {"at": iso(), "mode": mode, "before_mb": round(st["size_bytes"] / 1048576, 1), "after_mb": round(after["size_bytes"] / 1048576, 1),
               "free_before_mb": round(st["free_bytes"] / 1048576, 1), "free_after_mb": round(after["free_bytes"] / 1048576, 1),
               "duration_s": round(time.monotonic() - t0, 2), "auto_vacuum": after["auto_vacuum"], **extra}
        self.hub.store.state_set(STATE, rec)
        log.info("dọn hub.db (%s): %.1f → %.1f MB trong %.1f s", mode, rec["before_mb"], rec["after_mb"], rec["duration_s"],
                 extra={"event": "db.vacuum", "mode": mode, "duration_ms": round(rec["duration_s"] * 1000, 1)})
        return rec

    # ------------------------------------------------------------------ vòng đời
    def _on_event(self, ev: "HubEvent") -> None:
        if ev.type == "hub.started":
            self.start()
        elif ev.type == "hub.stopping":
            self.stop()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        try:
            self._task = asyncio.get_running_loop().create_task(self._loop(), name="db-maintenance")
        except RuntimeError:
            self._task = None

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        from .runs import export_quiesced

        while True:
            try:
                await asyncio.sleep(max(30.0, self._f("check_s", 900)))
                if export_quiesced(self.hub):  # đang xuất gói / đóng băng → bỏ lượt (skip_reason cũng kiểm)
                    continue
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover
                log.exception("vòng dọn hub.db lỗi")


def attach(hub: "Hub") -> DbMaintenance:
    hub.db_maintenance = DbMaintenance(hub)  # type: ignore[attr-defined]
    return hub.db_maintenance  # type: ignore[attr-defined]


__all__ = ["DbMaintenance", "attach", "db_stats"]
