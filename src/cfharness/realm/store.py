"""`portal.db` — CSDL riêng của MỘT hệ (plan-studio-portal §7, §6b.2). Portal của hệ là writer DUY NHẤT.

- Migration theo `PRAGMA user_version` như `store.py`/`admind/db.py`: chỉ THÊM phần tử mới vào cuối `MIGRATIONS`, không sửa cái cũ.
- Writer duy nhất: `PortalStore.open(paths, writer=True)` giữ khoá `flock` độc quyền trên `portal.lock` suốt đời đối tượng — tiến trình
  thứ hai (portal thứ hai, `realm admin-create` khi portal đang chạy) nhận `PortalBusy`. Đọc (`writer=False`) mở `mode=ro`.
- `audit` chuỗi băm như `admind/audit.py` (`hash = sha256(prev ‖ canonical_json(CHAIN_FIELDS))`, dòng đầu `prev=genesis`), append-only
  bằng TRIGGER (không UPDATE/DELETE). Tham số che theo tên khoá (`admind.audit.scrub`) — không bao giờ ghi mật khẩu/token/secret.
- Bất biến dữ liệu bằng ràng buộc: CHECK trạng thái/vai trò, `identities(kind, subject)` UNIQUE, chủ Studio không trùng chỗ
  (`studios(owner_account_id, owner_slot)` UNIQUE khi chưa xoá — addon `studio.max_owned`), Studio còn sống luôn ≥ 1 owner (TRIGGER).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from . import ids
from .paths import RealmPaths

GENESIS = "genesis"
CHAIN_FIELDS = ("seq", "ts", "realm", "actor", "ip", "op", "target", "params", "outcome", "error_code")
OUTCOMES = ("ok", "denied", "error")
ACTIVATION_TTL_S = 24 * 3600
ROLES = ("owner", "admin", "member", "viewer")
STUDIO_STATES = ("provisioning", "ready", "sleeping", "locked", "deleting", "deleted", "failed")
ACCOUNT_STATES = ("pending", "active", "locked", "disabled")

MIGRATIONS: list[str] = [
    # v1 — tài khoản, danh tính, phiên, token thư, OIDC, Studio, thành viên, lời mời, giới hạn, chặn, addon, audit (§7 + §6b.2)
    """
    CREATE TABLE accounts (
        id TEXT PRIMARY KEY, username TEXT UNIQUE, email TEXT UNIQUE, email_verified INTEGER NOT NULL DEFAULT 0,
        name TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL CHECK (kind IN ('google','password')), pw_hash TEXT,
        must_change_pw INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('pending','active','locked','disabled')),
        is_realm_admin INTEGER NOT NULL DEFAULT 0, totp_on INTEGER NOT NULL DEFAULT 0, totp_step INTEGER NOT NULL DEFAULT -1,
        terms_at REAL, created_by TEXT, created_at REAL NOT NULL, last_login_at REAL,
        CHECK (username IS NOT NULL OR email IS NOT NULL)
    );
    CREATE TABLE identities (
        account_id TEXT NOT NULL REFERENCES accounts(id), kind TEXT NOT NULL CHECK (kind IN ('google')), subject TEXT NOT NULL,
        created_at REAL NOT NULL, UNIQUE (kind, subject), UNIQUE (account_id, kind)
    );
    CREATE TABLE sessions (
        sid_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id), kind TEXT NOT NULL DEFAULT 'portal'
            CHECK (kind IN ('portal','admin')),
        created_at REAL NOT NULL, last_seen REAL NOT NULL, expires_at REAL NOT NULL, ip TEXT, ua_hash TEXT, revoked_at REAL
    );
    CREATE INDEX sessions_account ON sessions(account_id);
    CREATE TABLE email_tokens (
        hash TEXT PRIMARY KEY, account_id TEXT REFERENCES accounts(id), email TEXT,
        purpose TEXT NOT NULL CHECK (purpose IN ('reset','invite','verify','activate')), exp REAL NOT NULL, used_at REAL,
        created_at REAL NOT NULL
    );
    CREATE TABLE oidc_states (
        state_hash TEXT PRIMARY KEY, verifier TEXT NOT NULL, nonce TEXT NOT NULL, next TEXT NOT NULL DEFAULT '/', exp REAL NOT NULL,
        created_at REAL NOT NULL
    );
    CREATE TABLE studios (
        id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL, owner_account_id TEXT NOT NULL REFERENCES accounts(id),
        owner_slot INTEGER NOT NULL DEFAULT 0, hub_ref TEXT,
        state TEXT NOT NULL DEFAULT 'provisioning'
            CHECK (state IN ('provisioning','ready','sleeping','locked','deleting','deleted','failed')),
        roster_seq INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL, last_active_at REAL, deleted_at REAL
    );
    CREATE UNIQUE INDEX studios_owner ON studios(owner_account_id, owner_slot) WHERE state != 'deleted';
    CREATE UNIQUE INDEX studios_hub ON studios(hub_ref) WHERE hub_ref IS NOT NULL AND state != 'deleted';
    CREATE TABLE memberships (
        studio_id TEXT NOT NULL REFERENCES studios(id), account_id TEXT NOT NULL REFERENCES accounts(id),
        role TEXT NOT NULL CHECK (role IN ('owner','admin','member','viewer')), added_by TEXT, created_at REAL NOT NULL,
        UNIQUE (studio_id, account_id)
    );
    CREATE INDEX memberships_account ON memberships(account_id);
    CREATE TABLE invitations (
        id TEXT PRIMARY KEY, studio_id TEXT NOT NULL REFERENCES studios(id), email TEXT, username TEXT,
        role TEXT NOT NULL CHECK (role IN ('admin','member','viewer')), invited_by TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
        exp REAL NOT NULL, accepted_at REAL, accepted_by TEXT, revoked_at REAL, created_at REAL NOT NULL,
        CHECK (email IS NOT NULL OR username IS NOT NULL)
    );
    CREATE TABLE login_attempts (
        key TEXT NOT NULL, window INTEGER NOT NULL, count INTEGER NOT NULL DEFAULT 0, locked_until REAL, PRIMARY KEY (key, window)
    );
    CREATE TABLE blocklist (
        kind TEXT NOT NULL CHECK (kind IN ('email','domain')), value TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', created_by TEXT,
        created_at REAL NOT NULL, PRIMARY KEY (kind, value)
    );
    CREATE TABLE addons (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('flag','number','level','ref')),
        scope TEXT NOT NULL CHECK (scope IN ('studio','person')), default_value TEXT NOT NULL, code_default TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL, updated_by TEXT
    );
    CREATE TABLE account_addons (
        account_id TEXT NOT NULL REFERENCES accounts(id), addon_id TEXT NOT NULL REFERENCES addons(id), value TEXT NOT NULL,
        granted_by TEXT, granted_at REAL NOT NULL, expires_at REAL, note TEXT NOT NULL DEFAULT '', PRIMARY KEY (account_id, addon_id)
    );
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL, updated_by TEXT);
    CREATE TABLE audit (
        seq INTEGER PRIMARY KEY, ts REAL NOT NULL, realm TEXT NOT NULL, actor TEXT, ip TEXT, op TEXT NOT NULL, target TEXT, params TEXT,
        outcome TEXT NOT NULL, error_code TEXT, prev_hash TEXT NOT NULL, hash TEXT NOT NULL
    );
    CREATE INDEX audit_ts ON audit(ts);
    CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT, 'audit append-only'); END;
    CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT, 'audit append-only'); END;
    CREATE TRIGGER memberships_last_owner_delete BEFORE DELETE ON memberships
        WHEN OLD.role = 'owner'
         AND (SELECT state FROM studios WHERE id = OLD.studio_id) NOT IN ('deleting','deleted','failed')
         AND (SELECT COUNT(*) FROM memberships WHERE studio_id = OLD.studio_id AND role = 'owner') <= 1
        BEGIN SELECT RAISE(ABORT, 'studio must keep at least one owner'); END;
    CREATE TRIGGER memberships_last_owner_update BEFORE UPDATE OF role ON memberships
        WHEN OLD.role = 'owner' AND NEW.role != 'owner'
         AND (SELECT state FROM studios WHERE id = OLD.studio_id) NOT IN ('deleting','deleted','failed')
         AND (SELECT COUNT(*) FROM memberships WHERE studio_id = OLD.studio_id AND role = 'owner') <= 1
        BEGIN SELECT RAISE(ABORT, 'studio must keep at least one owner'); END;
    """,
    # v2 (S3/S4 — portal web): hub_id (aud của token handoff), job tạo Studio + số lần thử lại, danh sách chờ khi hệ đủ chỗ,
    # phiên: cách đăng nhập + bước TOTP của phiên quản trị
    """
    ALTER TABLE studios ADD COLUMN hub_id TEXT;
    ALTER TABLE studios ADD COLUMN job_id TEXT;
    ALTER TABLE studios ADD COLUMN create_attempts INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE studios ADD COLUMN error_code TEXT;
    ALTER TABLE sessions ADD COLUMN method TEXT;
    ALTER TABLE sessions ADD COLUMN step_up_at REAL;
    CREATE TABLE capacity_waitlist (
        account_id TEXT PRIMARY KEY REFERENCES accounts(id), created_at REAL NOT NULL, notified_at REAL
    );
    CREATE INDEX invitations_email ON invitations(email);
    CREATE INDEX email_tokens_account ON email_tokens(account_id, purpose);
    """,
    # v3 (S5 — thành viên): từ chối/gửi lại lời mời, lần mở link bằng tài khoản khác (khoá chống dò), chuyển quyền sở hữu (7 ngày,
    # người nhận đồng ý), thông báo bị gỡ/đổi vai trò cho trang /notice
    """
    ALTER TABLE invitations ADD COLUMN declined_at REAL;
    ALTER TABLE invitations ADD COLUMN send_count INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE invitations ADD COLUMN last_sent_at REAL;
    CREATE INDEX invitations_studio ON invitations(studio_id);
    CREATE TABLE invite_attempts (
        invitation_id TEXT NOT NULL REFERENCES invitations(id), account_id TEXT NOT NULL REFERENCES accounts(id), at REAL NOT NULL,
        PRIMARY KEY (invitation_id, account_id)
    );
    CREATE TABLE ownership_transfers (
        id TEXT PRIMARY KEY, studio_id TEXT NOT NULL REFERENCES studios(id), from_account TEXT NOT NULL REFERENCES accounts(id),
        to_account TEXT NOT NULL REFERENCES accounts(id),
        keep_role TEXT NOT NULL CHECK (keep_role IN ('admin','member','viewer','leave')), exp REAL NOT NULL, created_at REAL NOT NULL,
        accepted_at REAL, declined_at REAL, cancelled_at REAL, end_code TEXT
    );
    CREATE UNIQUE INDEX ownership_transfers_open ON ownership_transfers(studio_id)
        WHERE accepted_at IS NULL AND declined_at IS NULL AND cancelled_at IS NULL;
    CREATE TABLE notices (
        id INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id), studio_id TEXT NOT NULL REFERENCES studios(id),
        code TEXT NOT NULL CHECK (code IN ('removed','demoted','promoted','transfer_offer','transfer_done')),
        by_account TEXT, role TEXT, created_at REAL NOT NULL, seen_at REAL
    );
    CREATE INDEX notices_account ON notices(account_id, created_at);
    """,
    # v4 (S6b/S7 — trang Admin): theo dõi bản addon đã đẩy vào hub (seq + băm), Studio nhập từ hub cũ, cảnh báo của hệ
    """
    ALTER TABLE studios ADD COLUMN ent_seq INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE studios ADD COLUMN ent_hash TEXT;
    ALTER TABLE studios ADD COLUMN ent_pushed_at REAL;
    ALTER TABLE studios ADD COLUMN imported INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE alerts (
        code TEXT PRIMARY KEY, level TEXT NOT NULL CHECK (level IN ('warn','danger')),
        state TEXT NOT NULL CHECK (state IN ('open','acked','resolved')), value REAL, opened_at REAL NOT NULL, updated_at REAL NOT NULL,
        acked_by TEXT, acked_at REAL, muted_until REAL, resolved_at REAL
    );
    CREATE INDEX account_addons_addon ON account_addons(addon_id);
    """,
    # v5 (review S6b): seq sổ thành viên đã đẩy THÀNH CÔNG vào hub — `tick` đẩy lại khi roster_seq > roster_pushed_seq (hub ngủ/lỗi lúc đổi)
    """
    ALTER TABLE studios ADD COLUMN roster_pushed_seq INTEGER NOT NULL DEFAULT 0;
    """,
    # v6 (plan-studio-id-routing PR1): Studio định danh DUY NHẤT bằng `id` (st_…) — bỏ `slug` (địa chỉ do người chọn) và `hub_ref`
    # (id hub_users của sac.db: op `realm.*` nay khoá theo studio_id); thêm `web_port` (chép một lần từ `realm.studio_create`).
    # `slug` là UNIQUE → không DROP COLUMN được: dựng lại bảng (migrate() tắt foreign_keys trong lúc chạy). Trigger của memberships đọc
    # `studios` → gỡ trước khi DROP, tạo lại y nguyên sau khi đổi tên. Không giữ tương thích ngược (chủ repo chốt 2026-12-07).
    """
    DROP TRIGGER memberships_last_owner_delete;
    DROP TRIGGER memberships_last_owner_update;
    DROP INDEX IF EXISTS studios_hub;
    CREATE TABLE studios_v6 (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, owner_account_id TEXT NOT NULL REFERENCES accounts(id),
        owner_slot INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'provisioning'
            CHECK (state IN ('provisioning','ready','sleeping','locked','deleting','deleted','failed')),
        roster_seq INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL, last_active_at REAL, deleted_at REAL,
        hub_id TEXT, job_id TEXT, create_attempts INTEGER NOT NULL DEFAULT 0, error_code TEXT,
        ent_seq INTEGER NOT NULL DEFAULT 0, ent_hash TEXT, ent_pushed_at REAL, imported INTEGER NOT NULL DEFAULT 0,
        roster_pushed_seq INTEGER NOT NULL DEFAULT 0, web_port INTEGER
    );
    INSERT INTO studios_v6(id, name, owner_account_id, owner_slot, state, roster_seq, created_at, updated_at, last_active_at, deleted_at,
                           hub_id, job_id, create_attempts, error_code, ent_seq, ent_hash, ent_pushed_at, imported, roster_pushed_seq)
        SELECT id, name, owner_account_id, owner_slot, state, roster_seq, created_at, updated_at, last_active_at, deleted_at,
               hub_id, job_id, create_attempts, error_code, ent_seq, ent_hash, ent_pushed_at, imported, roster_pushed_seq FROM studios;
    DROP TABLE studios;
    ALTER TABLE studios_v6 RENAME TO studios;
    CREATE UNIQUE INDEX studios_owner ON studios(owner_account_id, owner_slot) WHERE state != 'deleted';
    CREATE TRIGGER memberships_last_owner_delete BEFORE DELETE ON memberships
        WHEN OLD.role = 'owner'
         AND (SELECT state FROM studios WHERE id = OLD.studio_id) NOT IN ('deleting','deleted','failed')
         AND (SELECT COUNT(*) FROM memberships WHERE studio_id = OLD.studio_id AND role = 'owner') <= 1
        BEGIN SELECT RAISE(ABORT, 'studio must keep at least one owner'); END;
    CREATE TRIGGER memberships_last_owner_update BEFORE UPDATE OF role ON memberships
        WHEN OLD.role = 'owner' AND NEW.role != 'owner'
         AND (SELECT state FROM studios WHERE id = OLD.studio_id) NOT IN ('deleting','deleted','failed')
         AND (SELECT COUNT(*) FROM memberships WHERE studio_id = OLD.studio_id AND role = 'owner') <= 1
        BEGIN SELECT RAISE(ABORT, 'studio must keep at least one owner'); END;
    """,
]

# Danh mục addon (§6b.2) — đồng bộ từ mã vào bảng `addons`; quản trị hệ sửa `default_value` theo hệ (sync không ghi đè).
# (kind, scope, code_default, mô tả). scope=studio: lấy theo CHỦ Studio; person: theo người gây ra lượt chạy.
ADDON_CATALOG: dict[str, tuple[str, str, Any, str]] = {
    "ai.claude": ("ref", "studio", None, "Studio dùng Claude cloud (gán tài khoản Claude từ kho) thay AI local"),
    "ai.byok": ("flag", "studio", False, "Chủ Studio tự dán khoá API của mình"),
    "ai.priority": ("level", "person", 0, "Ưu tiên trong hàng đợi AI local (0–3)"),
    "ai.runs_per_day": ("number", "person", 50, "Trần lượt AI mỗi ngày (theo người, ở mọi Studio)"),
    "studio.max_owned": ("number", "person", 1, "Số Studio được sở hữu"),
    "studio.members_max": ("number", "studio", 5, "Số thành viên tối đa của Studio mình sở hữu"),
    "studio.disk_gb": ("number", "studio", 5, "Hạn mức đĩa của Studio (GB)"),
    "studio.no_sleep": ("flag", "studio", False, "Studio không bị cho ngủ"),
    "integrations.chat": ("flag", "studio", True, "Telegram/Slack"),
    "integrations.mcp": ("flag", "studio", False, "MCP bên thứ ba / connector"),
    "tools.web": ("flag", "studio", True, "WebFetch/WebSearch cho agent"),
    "tools.office": ("flag", "studio", True, "Chuyển đổi Office"),
}
LEVEL_MAX = 3


class PortalBusy(RuntimeError):
    """Một tiến trình khác đang giữ quyền ghi portal.db của hệ."""


class StoreError(ValueError):
    pass


def dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def loads(s: Any, default: Any = None) -> Any:
    if not isinstance(s, str) or not s:
        return default
    try:
        return json.loads(s)
    except ValueError:
        return default


def sha256_hex(v: str) -> str:
    return hashlib.sha256(v.encode("utf-8")).hexdigest()


def normalize_email(e: str | None) -> str | None:
    if e is None:
        return None
    e = e.strip().lower()
    return e or None


def _canon(row: dict[str, Any]) -> str:
    return json.dumps({k: row.get(k) for k in CHAIN_FIELDS}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def row_hash(prev: str, row: dict[str, Any]) -> str:
    return hashlib.sha256((prev + "\x1e" + _canon(row)).encode("utf-8")).hexdigest()


class _WriterLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:  # pragma: no cover — Windows: portal chỉ chạy trên macOS/Linux; test vẫn chạy được (không khoá)
            pass
        except OSError:
            os.close(fd)
            raise PortalBusy(f"portal.db đang được tiến trình khác ghi ({self.path}) — dừng portal của hệ trước") from None
        self.fd = fd

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)  # đóng fd = nhả flock
            self.fd = None


class PortalStore:
    """Một kết nối, khoá toàn cục trong tiến trình. Tạo bằng `PortalStore.open(paths)`."""

    def __init__(self, paths: RealmPaths, conn: sqlite3.Connection, *, writer: bool, lock: _WriterLock | None,
                 clock: Callable[[], float] = time.time) -> None:
        self.paths = paths
        self.realm = paths.realm
        self.conn = conn
        self.writer = writer
        self._lock_file = lock
        self.lock = threading.RLock()
        self.clock = clock

    @classmethod
    def open(cls, paths: RealmPaths, *, writer: bool = True, clock: Callable[[], float] = time.time) -> "PortalStore":
        if not writer:
            if not paths.db.exists():
                raise StoreError(f"chưa khởi tạo portal.db của hệ {paths.realm}")
            conn = sqlite3.connect(f"file:{paths.db}?mode=ro", uri=True, check_same_thread=False, isolation_level=None, timeout=10)
            conn.row_factory = sqlite3.Row
            return cls(paths, conn, writer=False, lock=None, clock=clock)
        paths.ensure()
        lock = _WriterLock(paths.lock)
        lock.acquire()
        try:
            fresh = not paths.db.exists()
            conn = sqlite3.connect(str(paths.db), check_same_thread=False, isolation_level=None, timeout=10)
            conn.row_factory = sqlite3.Row
            if fresh:
                try:
                    os.chmod(paths.db, 0o600)
                except OSError:  # pragma: no cover
                    pass
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            st = cls(paths, conn, writer=True, lock=lock, clock=clock)
            st.migrate()
            st.sync_addons()
        except BaseException:
            lock.release()
            raise
        return st

    def close(self) -> None:
        with self.lock:
            try:
                self.conn.close()
            finally:
                if self._lock_file is not None:
                    self._lock_file.release()

    def __enter__(self) -> "PortalStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ migration
    def version(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    def migrate(self) -> None:
        self._need_writer()
        with self.lock:
            cur = self.version()
            if cur >= len(MIGRATIONS):
                return
            # dựng lại bảng (v6) cần tắt foreign_keys — PRAGMA này không đổi được trong transaction; kiểm lại toàn bộ khoá ngoại sau cùng
            fk = int(self.conn.execute("PRAGMA foreign_keys").fetchone()[0])
            self.conn.execute("PRAGMA foreign_keys=OFF")
            try:
                for i, sql in enumerate(MIGRATIONS, start=1):
                    if i <= cur:
                        continue
                    # executescript: khối TRIGGER (BEGIN … END;) chạy nguyên vẹn; lỗi giữa chừng → transaction còn mở → ROLLBACK
                    try:
                        self.conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version={i};\nCOMMIT;")
                    except BaseException:
                        if self.conn.in_transaction:
                            self.conn.execute("ROLLBACK")
                        raise
                bad = self.conn.execute("PRAGMA foreign_key_check").fetchall()
                if bad:
                    raise StoreError(f"portal.db vi phạm khoá ngoại sau migration ({len(bad)} dòng)")
            finally:
                self.conn.execute(f"PRAGMA foreign_keys={'ON' if fk else 'OFF'}")

    # ------------------------------------------------------------------ truy vấn
    def _need_writer(self) -> None:
        if not self.writer:
            raise StoreError("kết nối chỉ đọc")

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self._need_writer()
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    def exec(self, sql: str, params: tuple | dict = ()) -> int:
        self._need_writer()
        with self.lock:
            return int(self.conn.execute(sql, params).rowcount)

    def all(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
        with self.lock:
            r = self.conn.execute(sql, params).fetchone()
            return dict(r) if r else None

    def get_setting(self, key: str, default: Any = None) -> Any:
        r = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return loads(r["value"], default) if r else default

    def set_setting(self, key: str, value: Any, by: str | None = None) -> None:
        self.exec("INSERT INTO settings(key, value, updated_at, updated_by) VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                  "value=excluded.value, updated_at=excluded.updated_at, updated_by=excluded.updated_by", (key, dumps(value), self.clock(), by))

    # ------------------------------------------------------------------ audit chuỗi băm
    def audit(self, *, op: str, outcome: str, actor: str | None = None, ip: str | None = None, target: str | None = None,
              params: Any = None, error_code: str | None = None, conn: sqlite3.Connection | None = None) -> int:
        """Ghi một dòng audit. `conn` = đang trong `tx()` (ghi cùng transaction với thay đổi nghiệp vụ)."""
        from ..admind.audit import scrub

        if outcome not in OUTCOMES:
            outcome = "error"
        row = {"ts": round(float(self.clock()), 3), "realm": self.realm, "actor": (actor or None) and str(actor)[:120],
               "ip": (ip or None) and str(ip)[:64], "op": op[:64], "target": (target or None) and str(target)[:200],
               "params": json.dumps(scrub(params), ensure_ascii=False, sort_keys=True, default=str) if params is not None else None,
               "outcome": outcome, "error_code": error_code}

        def _ins(c: sqlite3.Connection) -> int:
            last = c.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            seq = (int(last["seq"]) + 1) if last else 1
            prev = str(last["hash"]) if last else GENESIS
            r = {**row, "seq": seq}
            c.execute("INSERT INTO audit(seq, ts, realm, actor, ip, op, target, params, outcome, error_code, prev_hash, hash) VALUES "
                      "(:seq,:ts,:realm,:actor,:ip,:op,:target,:params,:outcome,:error_code,:prev_hash,:hash)",
                      {**r, "prev_hash": prev, "hash": row_hash(prev, r)})
            return seq

        if conn is not None:
            return _ins(conn)
        with self.tx() as c:
            return _ins(c)

    def audit_verify(self) -> dict[str, Any]:
        prev, expect, n = GENESIS, 1, 0
        for r in self.all("SELECT * FROM audit ORDER BY seq"):
            n += 1
            if int(r["seq"]) != expect:
                return {"ok": False, "reason": "seq_gap", "seq": expect, "rows": n}
            if r["prev_hash"] != prev:
                return {"ok": False, "reason": "prev_mismatch", "seq": r["seq"], "rows": n}
            if row_hash(prev, r) != r["hash"]:
                return {"ok": False, "reason": "hash_mismatch", "seq": r["seq"], "rows": n}
            prev, expect = r["hash"], expect + 1
        return {"ok": True, "rows": n}

    # ------------------------------------------------------------------ addon
    def sync_addons(self) -> int:
        """Đồng bộ danh mục từ mã: thêm addon mới, cập nhật kind/scope/mô tả/mặc định gốc; KHÔNG ghi đè mặc định quản trị đã sửa."""
        self._need_writer()
        n = 0
        now = self.clock()
        with self.tx() as c:
            for aid, (kind, scope, default, desc) in ADDON_CATALOG.items():
                cur = c.execute("SELECT id FROM addons WHERE id=?", (aid,)).fetchone()
                if cur is None:
                    c.execute("INSERT INTO addons(id, kind, scope, default_value, code_default, description, updated_at, updated_by) "
                              "VALUES (?,?,?,?,?,?,?, 'code')", (aid, kind, scope, dumps(default), dumps(default), desc, now))
                    n += 1
                else:
                    c.execute("UPDATE addons SET kind=?, scope=?, code_default=?, description=? WHERE id=?",
                              (kind, scope, dumps(default), desc, aid))
        return n

    @staticmethod
    def check_addon_value(kind: str, value: Any) -> Any:
        if kind == "flag":
            if not isinstance(value, bool):
                raise StoreError("addon kiểu cờ nhận true/false")
        elif kind in ("number", "level"):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0 or (kind == "level" and value > LEVEL_MAX):
                raise StoreError("addon kiểu số nhận số nguyên ≥ 0" + (f" (≤ {LEVEL_MAX})" if kind == "level" else ""))
        elif kind == "ref":
            if value is not None and (not isinstance(value, str) or not 1 <= len(value) <= 64):
                raise StoreError("addon kiểu tham chiếu nhận mã ≤ 64 ký tự hoặc null")
        return value

    def effective_addons(self, account_id: str, *, now: float | None = None) -> dict[str, Any]:
        """Quyền hiệu lực = mặc định của hệ ⊕ cấp riêng còn hạn (§6b.2)."""
        t = self.clock() if now is None else now
        out = {r["id"]: loads(r["default_value"]) for r in self.all("SELECT id, default_value FROM addons")}
        for r in self.all("SELECT addon_id, value FROM account_addons WHERE account_id=? AND (expires_at IS NULL OR expires_at > ?)",
                          (account_id, t)):
            out[r["addon_id"]] = loads(r["value"])
        return out

    # ------------------------------------------------------------------ tài khoản quản trị đầu tiên (Q13)
    def create_realm_admin(self, *, email: str | None, name: str, username: str | None = None, by: str = "cli",
                           ip: str | None = None) -> tuple[dict[str, Any], str]:
        """Tạo tài khoản quản trị hệ ở trạng thái `pending` + token kích hoạt MỘT lần (hạn 24 h; DB chỉ giữ sha256).
        Trả (tài khoản, token thô). Email/tên đăng nhập đã có → nếu tài khoản chưa kích hoạt: cấp token mới; đã kích hoạt → lỗi."""
        email = normalize_email(email)
        username = (username or "").strip().lower() or None
        if not email and not username:
            raise StoreError("cần email hoặc tên đăng nhập")
        name = " ".join((name or "").split())[:120]
        if not name:
            raise StoreError("cần họ tên")
        now = self.clock()
        token = secrets.token_urlsafe(32)
        with self.tx() as c:
            cur = None
            if email:
                cur = c.execute("SELECT * FROM accounts WHERE email=?", (email,)).fetchone()
            if cur is None and username:
                cur = c.execute("SELECT * FROM accounts WHERE username=?", (username,)).fetchone()
            if cur is not None:
                if cur["state"] != "pending" or not cur["is_realm_admin"]:
                    raise StoreError("tài khoản đã tồn tại (đã kích hoạt hoặc không phải quản trị hệ)")
                aid = cur["id"]
                c.execute("UPDATE email_tokens SET used_at=? WHERE account_id=? AND purpose='activate' AND used_at IS NULL", (now, aid))
            else:
                aid = ids.new_account_id()
                c.execute("INSERT INTO accounts(id, username, email, email_verified, name, kind, must_change_pw, state, is_realm_admin, "
                          "created_by, created_at) VALUES (?,?,?,0,?,'password',1,'pending',1,?,?)", (aid, username, email, name, by, now))
            c.execute("INSERT INTO email_tokens(hash, account_id, email, purpose, exp, created_at) VALUES (?,?,?,'activate',?,?)",
                      (sha256_hex(token), aid, email, now + ACTIVATION_TTL_S, now))
            self.audit(op="realm.admin_create", outcome="ok", actor=by, ip=ip, target=aid,
                       params={"email": email, "username": username, "reissue": cur is not None}, conn=c)
        acct = self.one("SELECT id, username, email, name, kind, state, is_realm_admin, created_at FROM accounts WHERE id=?", (aid,))
        return acct or {}, token

    def counts(self) -> dict[str, int]:
        q = {"accounts": "SELECT COUNT(*) n FROM accounts", "realm_admins": "SELECT COUNT(*) n FROM accounts WHERE is_realm_admin=1",
             "studios": "SELECT COUNT(*) n FROM studios WHERE state != 'deleted'", "audit": "SELECT COUNT(*) n FROM audit"}
        return {k: int((self.one(v) or {"n": 0})["n"]) for k, v in q.items()}
