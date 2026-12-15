"""Khôi phục sau khi daemon khởi động lại (FR-RT-19, Q-09) + dọn thùng rác hết hạn (FR-SG-06).

`reconcile(hub)` chạy trong `Hub.start()` (epoch mới):
1. Run `running` còn trong DB (daemon chết/kill): đối soát tiến trình bằng `(pid, start_time)` — chỉ khi pid còn sống
   VÀ thời điểm khởi động của nó khớp `runs.pid_start_time` (±`recovery.pid_start_tolerance_s`) mới coi là tiến trình
   mồ côi của run → dừng cả process group (SIGINT → SIGTERM → SIGKILL). pid đã bị tái sử dụng → không đụng.
   Run → `interrupted`. Run có approval đang chờ → `waiting_human` (KHÔNG resume cho tới khi có người).
2. Run trong danh sách `pending_resume` (daemon dừng có kiểm soát khi run đang chạy) → như trên.
3. Tự resume (`recovery.auto_resume`, trừ ESTOP/agent paused/agent đã xoá, chuỗi đã hết `recovery.auto_resume_max_attempts`): run mới `--resume <session>` cùng cwd với
   lời nhắc tiếp tục chuẩn; run chưa kịp có session (chưa start) → chạy lại prompt gốc.
4. Run `queued` → xếp lại hàng đợi theo thứ tự cũ. Sau đó gỡ khoá repo của session không còn run sống (run không được
   resume — B3 `workspace-parallel`), event `workspace.lock_released` reason `no_live_run`.
5. `eval_runs` còn `running` (gate chạy trong daemon, đã chết theo) → `deferred_no_eval` + event `eval.completed`.

Retention (hardening H-09, NFR-28/Q-10/Q-17) — `purge_retention(hub, now)`, gọi từ `purge_expired` (vòng nền ~30 s của
approvals) tối đa 1 lần / `retention.interval_s`:
- `events` cũ hơn `retention.events_days` (30; 0/null = vĩnh viễn) — gồm transcript (event text/tool của run). Trigger
  append-only chỉ cho xoá hàng cũ hơn mốc `retention_cutoff('events')` do job này đặt (migration v12).
- §A.3 (migration v45): loại event debug/detail (`EVENT_LEVELS`) + loại ồn `retention.events_short_types` (vd `usage.tick`) chỉ giữ
  `retention.events_debug_days` (3), trừ `retention.events_keep_types` (loại báo cáo/transcript còn đọc lại lâu). Mốc riêng theo loại
  `retention_cutoff('events:<type>')` đặt TRƯỚC khi xoá — trigger chỉ cho xoá hàng cũ hơn mốc của chính loại đó.
- stdout thô `runs/<id>.jsonl(.gz)` + `runs/<id>.stderr.log` cũ hơn `retention.raw_days` (30), trừ run đang chạy.
- `checkpoints/<run>/` (bản sao file trước/sau run để diff/revert) cũ hơn `retention.checkpoints_days` (30) tính từ lúc run
  kết thúc. GIỮ checkpoint của run chưa kết thúc hẳn (`queued|running|waiting_human|interrupted` — còn resume/đối soát file).
  Xoá xong → `runs.diff.revertible=false` + `checkpoint_purged_at`: cửa sổ `run revert` = 30 ngày (danh sách file/stat vẫn giữ).
- Xoá mềm quá `purge_after` (Q-17, `retention.auto_purge`): thư mục `.archive` của skill (state → `deleted`; nội dung vẫn
  khôi phục được từ blob ledger) và thùng rác team. Agent: `purge_expired` như M1-B.
- GIỮ vĩnh viễn: `runs` (cost tổng hợp), `ledger_entries`/`snapshots`/blob, `audit_log`, `guard_decisions`, `signals`.
Mỗi lần có xoá → audit `retention.purged`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .errors import HubError
from .events import make_event
from .logs import run_logger
from .oscompat import IS_WINDOWS, kill_tree, pid_alive, win_start_time
from .store import now_iso

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("cfharness.recovery")


def pid_start_time(pid: int) -> float | None:
    """Thời điểm tiến trình bắt đầu (epoch giây, độ phân giải 1 s) theo `ps -o lstart=`; None nếu không còn.
    Windows: `GetProcessTimes`."""
    if IS_WINDOWS:
        return win_start_time(pid)
    if not pid_alive(pid):
        return None
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5, env={**os.environ, "LC_ALL": "C", "LANG": "C"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    s = out.stdout.strip()
    if out.returncode != 0 or not s:
        return None
    try:
        return time.mktime(time.strptime(" ".join(s.split()), "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return None


def process_matches(pid: int | None, recorded_start: float | None, tolerance_s: float = 5.0) -> bool:
    if not pid or recorded_start is None:
        return False
    st = pid_start_time(int(pid))
    return st is not None and abs(st - float(recorded_start)) <= tolerance_s


def kill_group(pid: int, grace_s: float = 3.0) -> bool:
    """Dừng cả process group của tiến trình mồ côi. Trả True nếu đã gửi tín hiệu.
    Windows: Job Object của run đã mất cùng daemon cũ → giết cả cây theo ppid. KHÔNG gửi CTRL_BREAK: với pid không
    chắc là gốc process group, GenerateConsoleCtrlEvent phát cho MỌI tiến trình chung console (kể cả chính hub)."""
    if IS_WINDOWS:
        if not pid_alive(pid):
            return False
        kill_tree(pid)
        return True
    sent = False
    for sig, wait in ((signal.SIGINT, grace_s), (signal.SIGTERM, grace_s), (signal.SIGKILL, 1.0)):
        try:
            os.killpg(pid, sig)
            sent = True
        except ProcessLookupError:
            return sent
        except PermissionError:
            try:
                os.kill(pid, sig)
                sent = True
            except OSError:
                return sent
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not pid_alive(pid):
                return sent
            time.sleep(0.05)
    return sent


def _loop_running() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def reconcile(hub: "Hub") -> dict[str, Any]:
    store, runs = hub.store, hub.runs
    tol = float(hub.config.get("recovery.pid_start_tolerance_s"))
    to_resume: list[dict[str, Any]] = []
    interrupted = killed = waiting = 0
    for run in store.list_runs(status="running", limit=10_000):
        rlog = run_logger(log, run["id"], run["agent_id"], task_id=run.get("task_id"))
        pid = run.get("pid")
        if pid and process_matches(pid, run.get("pid_start_time"), tol):
            if kill_group(int(pid)):
                killed += 1
                rlog.warning("khôi phục: đã dừng tiến trình mồ côi pid %s của run %s", pid, run["id"])
        if hub.approvals.pending_for_run(run["id"]):
            for a in hub.approvals.pending_for_run(run["id"]):
                hub.approvals.to_waiting_human(a["id"])
            store.update_run(run["id"], {"status": "waiting_human", "ended_at": now_iso(), "error": "daemon khởi động lại khi đang chờ duyệt"})
            waiting += 1
            rlog.info("khôi phục: run %s đang chờ duyệt → waiting_human", run["id"])
            continue
        store.update_run(run["id"], {"status": "interrupted", "outcome": "interrupted", "ended_at": now_iso(), "error": "daemon khởi động lại (tiến trình mồ côi đã dừng)" if pid else "daemon khởi động lại"})
        hub.publish(make_event("run.interrupted", run["agent_id"], {"outcome": "interrupted", "error": "daemon restart", "orphan_killed": bool(pid)}, run_id=run["id"]))
        interrupted += 1
        rlog.info("khôi phục: run %s → interrupted (daemon khởi động lại)", run["id"])
        to_resume.append(store.get_run(run["id"]))  # type: ignore[arg-type]
    seen = {r["id"] for r in to_resume}
    for rid in store.state_get("pending_resume", []) or []:
        r = store.get_run(rid)
        # run vừa chuyển running → interrupted ở trên cũng có thể nằm trong pending_resume: chỉ resume MỘT lần
        if r and rid not in seen and r["status"] == "interrupted" and not r.get("continued_in_run_id"):
            to_resume.append(r)
            seen.add(rid)
    # không có event loop (khởi động đồng bộ) thì chưa resume được: GIỮ danh sách cho lần khởi động có loop, không xoá mất
    store.state_set("pending_resume", [] if _loop_running() else sorted(seen))
    evals_closed = _close_stale_evals(hub)
    # agent 'working' cũ không còn đúng
    for a in store.list_agents(include_archived=True):
        if a["status"] == "working":
            store.update_agent(a["id"], {"status": "idle", "current_run_id": None})
    resumed: list[str] = []
    requeued: list[str] = []
    if _loop_running():
        queued = sorted(store.list_runs(status="queued", limit=10_000), key=lambda r: r["queued_at"])
        for r in queued:
            if r.get("kind") == "eval":  # M4-B: bản sao home tạm của eval đã mất khi daemon dừng → huỷ, gate chạy lại sau
                store.update_run(r["id"], {"status": "cancelled", "outcome": "cancelled", "ended_at": now_iso(), "error": "eval bị huỷ do daemon khởi động lại"})
                run_logger(log, r["id"], r["agent_id"], task_id=r.get("task_id")).info("khôi phục: huỷ run eval %s (home tạm đã mất)", r["id"])
                continue
            runs.queue.append(r["id"])
            runs.waiters[r["id"]] = asyncio.Event()
            requeued.append(r["id"])
        if hub.config.get("recovery.auto_resume"):
            for r in to_resume:
                nr = resume_interrupted(hub, r)
                if nr:
                    resumed.append(nr["id"])
        # B3: run không được resume (auto_resume tắt, hết trần, resume_conflicts, agent pause, ESTOP, freeze…) → session của nó
        # không còn run sống nhưng khoá repo vẫn nằm trong hub_state (sống qua restart) → gỡ, không thì repo bị khoá mãi.
        # Chỉ làm khi có loop (đã quyết resume xong); khởi động đồng bộ để lần có loop quyết.
        released_locks = runs.locks.sweep()
        runs.tick()
    else:
        released_locks = []
    out = {"interrupted": interrupted, "orphans_killed": killed, "waiting_human": waiting, "resumed": resumed, "requeued": requeued, "evals_closed": evals_closed}
    if released_locks:
        out["locks_released"] = released_locks
    if interrupted or resumed or requeued or waiting or evals_closed or released_locks:
        hub.publish(make_event("recovery.reconciled", None, out))
        log.info("khôi phục: %s", out)
    return out


def _close_stale_evals(hub: "Hub") -> list[str]:
    """Eval gate chạy trong tiến trình daemon: khởi động lại thì mọi `eval_runs` còn `running` đã chết theo (home tạm mất,
    run eval bị huỷ ở trên) — đóng như nhánh CancelledError của gate (`deferred_no_eval`), không chấm lại. Không làm thì
    hàng kẹt `running` mãi (ev_0dbd7d1cf4, 2026-11-04)."""
    import json

    from .evals.gate import GateVerdict

    conn = hub.store.conn
    closed: list[str] = []
    for row in conn.execute("SELECT id, agent_id FROM eval_runs WHERE status='running'").fetchall():
        eval_id, agent_id = row[0], row[1]
        v = GateVerdict("deferred_no_eval", reason="interrupted: daemon khởi động lại khi eval đang chạy")
        v.eval_id = eval_id
        conn.execute("UPDATE eval_runs SET status=?, reason=?, finished_at=?, verdict=? WHERE id=? AND status='running'",
                     (v.status, v.reason, now_iso(), json.dumps(v.to_dict(), ensure_ascii=False, default=str), eval_id))
        hub.publish(make_event("eval.completed", agent_id, {"eval_id": eval_id, "status": v.status, "before": None, "after": None, "drop": None,
                                                            "cost_usd": None, "reason": v.reason, "rolled_back": False}))
        log.info("khôi phục: eval %s → deferred_no_eval (daemon khởi động lại)", eval_id)
        closed.append(eval_id)
    return closed


def resume_interrupted(hub: "Hub", run: dict[str, Any]) -> dict[str, Any] | None:
    from .runs import RESUME_INTERRUPTED_PROMPT

    if hub.runs.estop.get("on") or hub.runs.frozen:  # đóng băng (chuyển nhà, hub_freeze): run dở chạy tiếp ở MÁY MỚI, không ở đây
        return None
    if run.get("kind") == "eval":  # M4-B: run eval --no-session-persistence, home tạm đã mất → không resume
        return None
    ag = hub.store.get_agent(run["agent_id"])
    if ag is None or ag.get("archived_at") or ag["status"] == "paused":
        return None
    cur = hub.store.get_run(run["id"])
    if cur is None or cur.get("continued_in_run_id"):  # đã được tiếp tục (gọi lặp / bản dict cũ) → không tạo run con trùng
        return None
    if hub.auto_resume.exhausted(run, "daemon_restart"):  # trần chung với auto_resume.py: daemon chết lặp lại không resume mãi
        return None
    from .workspace import resume_conflicts  # M3: người đã sửa file của run trong lúc gián đoạn → không resume

    rlog = run_logger(log, run["id"], run["agent_id"], task_id=run.get("task_id"))
    changed = resume_conflicts(run)
    if changed:
        rlog.warning("khôi phục: không tự resume run %s — %d file đã bị sửa sau khi gián đoạn", run["id"], len(changed))
        hub.publish(make_event("error", run["agent_id"], {"code": "workspace_changed", "message": f"không tự resume: {len(changed)} file của run đã bị sửa sau khi gián đoạn", "files": changed[:20]}, run_id=run["id"]))
        return None
    try:
        if run.get("started_at") and run.get("session_id"):
            nr = hub.runs.submit(
                run["agent_id"], RESUME_INTERRUPTED_PROMPT, cwd=run.get("cwd"), budget_usd=run.get("max_budget_usd"), model=run.get("model"),
                kind=run.get("kind") or "adhoc", resume_session_id=run["session_id"], parent_run_id=run["id"], resume_reason="daemon_restart",
            )
        else:
            nr = hub.runs.submit(run["agent_id"], run.get("prompt") or "", cwd=run.get("cwd"), budget_usd=run.get("max_budget_usd"), model=run.get("model"), kind=run.get("kind") or "adhoc", parent_run_id=run["id"], resume_reason="daemon_restart")
    except HubError as e:
        rlog.warning("khôi phục: tự resume run %s lỗi: %s", run["id"], e.message)
        hub.publish(make_event("error", run["agent_id"], {"code": "auto_resume_failed", "message": e.message}, run_id=run["id"]))
        return None
    hub.store.update_run(run["id"], {"continued_in_run_id": nr["id"]})
    rlog.info("khôi phục: run %s tiếp tục ở run %s", run["id"], nr["id"])
    hub.publish(make_event("run.resumed", run["agent_id"], {"from_run_id": run["id"], "run_id": nr["id"], "reason": "daemon_restart"}, run_id=run["id"], session_id=run.get("session_id")))
    return nr


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _due(ts: str | None, now: datetime) -> bool:
    if not ts:
        return False
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")) <= now
    except ValueError:
        return False


def _num_cfg(cfg: Any, key: str) -> float | None:
    try:
        v = cfg(key)
    except KeyError:
        return None
    try:
        return float(v) if v not in (None, "", False) and float(v) > 0 else None
    except (TypeError, ValueError):
        return None


def _list_cfg(cfg: Any, key: str) -> list[str]:
    try:
        v = cfg(key)
    except KeyError:
        return []
    return [str(x) for x in v if isinstance(x, str) and x] if isinstance(v, (list, tuple)) else []


def short_event_types(cfg: Any) -> list[str]:
    """Loại event giữ ngắn (`retention.events_debug_days`): mức debug/detail trong `EVENT_LEVELS` + `retention.events_short_types`,
    trừ `retention.events_keep_types`. Theo LOẠI (không theo cột `level`) để khớp mốc `retention_cutoff('events:<type>')` của trigger v45."""
    from .events import EVENT_LEVELS

    keep = set(_list_cfg(cfg, "retention.events_keep_types"))
    types = {t for t, lv in EVENT_LEVELS.items() if lv in ("debug", "detail")} | set(_list_cfg(cfg, "retention.events_short_types"))
    return sorted(t for t in types - keep if len(t) <= 64)


ROWID_BOUND_MARGIN = 10_000  # dòng ghi lệch thứ tự ts (epoch cũ, đồng hồ lùi) ngay sau mốc vẫn được xét


def _rowid_bound(conn: Any, ts: str) -> int:
    """Cận trên rowid cho "event có ts < `ts`": rowid đầu tiên có ts ≥ `ts` (tìm nhị phân — rowid tăng theo thời gian ghi) + biên an toàn.
    Không có dòng nào ≥ `ts` → mọi dòng."""
    from .trace_view import _rowid_at

    r = _rowid_at(conn, ts)
    if r is None:
        mx = conn.execute("SELECT MAX(rowid) FROM events").fetchone()[0]
        return int(mx or 0) + 1
    return int(r) + ROWID_BOUND_MARGIN


EVENT_DELETE_BATCH = 1000  # dòng event xoá mỗi lô (xoá theo rowid — PK, nhanh); giữa hai lô bản async nhường event loop


def _retention_plan(hub: "Hub", now: datetime, active: set[str]) -> dict[str, Any]:
    """CHỈ ĐỌC (DB + hệ tệp), chạy được ở luồng đọc của store: những gì retention sẽ xoá. Không ghi gì.

    Trước 2026-12-07 toàn bộ retention chạy ngay trên event loop: `DELETE FROM events WHERE ts < ?` (ts không có index → quét
    cả bảng 800k dòng trong MỘT giao dịch), `get_run` cho từng thư mục checkpoint, `iterdir`/`stat`/`rmtree` hàng nghìn tệp →
    daemon đứng hàng chục giây mỗi giờ (faults.log: ~100 lần). Giờ: quét ở đây, phần ghi/xoá đi theo lô (`_retention_steps`)."""
    cfg = hub.config.get
    conn = hub.store.conn
    plan: dict[str, Any] = {"events_cutoff": None, "event_rowids": [], "short_cutoff": None, "short_types": [], "short_rowids": [],
                            "raw_files": [], "checkpoints": [], "skills": [], "teams": []}
    days = cfg("retention.events_days")
    if days:
        cutoff = _iso(now - timedelta(days=float(days)))
        plan["events_cutoff"] = cutoff
        bound = _rowid_bound(conn, cutoff)  # rowid tăng theo thời gian ghi → khoảng rowid thay vì quét cả bảng (ts không có index)
        plan["event_rowids"] = [r[0] for r in conn.execute("SELECT rowid FROM events WHERE rowid < ? AND ts < ? ORDER BY rowid", (bound, cutoff))]
    short_days = _num_cfg(cfg, "retention.events_debug_days")
    types = short_event_types(cfg)
    if short_days and types and (not days or float(short_days) < float(days)):
        scut = _iso(now - timedelta(days=float(short_days)))
        plan["short_cutoff"], plan["short_types"] = scut, types
        q = ",".join("?" * len(types))  # index events_type_ts (type, ts)
        rows = conn.execute(f"SELECT rowid FROM events WHERE type IN ({q}) AND ts < ?", (*types, scut)).fetchall()
        done = set(plan["event_rowids"])
        plan["short_rowids"] = sorted(r[0] for r in rows if r[0] not in done)
    raw_days = cfg("retention.raw_days")
    runs_dir = hub.paths.runs_dir
    if raw_days and runs_dir.is_dir():
        limit = (now - timedelta(days=float(raw_days))).timestamp()
        for p in runs_dir.iterdir():
            if not p.is_file() or not p.name.endswith((".jsonl", ".jsonl.gz", ".stderr.log")):
                continue
            if p.name.split(".", 1)[0] in active:
                continue
            try:
                if p.stat().st_mtime < limit:
                    plan["raw_files"].append(p)
            except OSError:
                continue
    cp_days = cfg("retention.checkpoints_days")
    cp_dir = hub.paths.home / "checkpoints"
    if cp_days and cp_dir.is_dir():
        limit_dt = now - timedelta(days=float(cp_days))
        keep_status = ("queued", "running", "waiting_human", "interrupted")
        dirs = [d for d in cp_dir.iterdir() if d.is_dir() and d.name not in active]
        runs: dict[str, dict[str, Any]] = {}
        names = [d.name for d in dirs]
        for i in range(0, len(names), 500):  # một truy vấn cho mỗi 500 thư mục thay vì `get_run` từng cái
            chunk = names[i:i + 500]
            for r in conn.execute(f"SELECT id, status, ended_at, queued_at, diff FROM runs WHERE id IN ({','.join('?' * len(chunk))})", chunk):
                runs[r[0]] = {"id": r[0], "status": r[1], "ended_at": r[2], "queued_at": r[3], "diff": r[4]}
        for d in dirs:
            run = runs.get(d.name)
            if run is not None and run.get("status") in keep_status:
                continue  # run còn có thể resume — resume_conflicts cần checkpoint
            ended = (run or {}).get("ended_at") or (run or {}).get("queued_at")
            try:
                old = datetime.fromisoformat(ended.replace("Z", "+00:00")) < limit_dt if ended else d.stat().st_mtime < limit_dt.timestamp()
            except (ValueError, OSError):
                continue
            if old:
                plan["checkpoints"].append((d, run["id"] if run is not None and run.get("diff") else None))
    if cfg("retention.auto_purge"):
        for r in conn.execute("SELECT scope, owner_id, name, archived_path, purge_after FROM skills WHERE state='archived' AND pinned=0 "
                              "AND purge_after IS NOT NULL").fetchall():
            if _due(r["purge_after"], now):
                plan["skills"].append(dict(r))
        for r in conn.execute("SELECT id, trash_path, purge_after FROM teams WHERE deleted_at IS NOT NULL AND trash_path IS NOT NULL").fetchall():
            if _due(r["purge_after"], now):
                plan["teams"].append(dict(r))
    return plan


def _retention_steps(hub: "Hub", plan: dict[str, Any], now: datetime, out: dict[str, Any]):
    """Phần GHI/XOÁ theo kế hoạch, dạng generator: `yield None` = điểm nhường event loop; `yield fn` = việc chỉ đụng hệ tệp
    (unlink/rmtree) — bản async chạy nó ở luồng riêng, bản đồng bộ gọi tại chỗ. Mọi ghi DB nằm trong thân generator (luồng loop)."""
    import shutil

    conn = hub.store.conn
    if plan["events_cutoff"]:
        # mốc trước, rồi xoá theo lô: trigger `events_no_delete` chỉ cho xoá hàng cũ hơn mốc
        conn.execute("INSERT INTO retention_cutoff (name, cutoff, updated_at) VALUES ('events', ?, ?) "
                     "ON CONFLICT(name) DO UPDATE SET cutoff=excluded.cutoff, updated_at=excluded.updated_at", (plan["events_cutoff"], now_iso()))
        out["events_cutoff"] = plan["events_cutoff"]
        ids = plan["event_rowids"]
        for i in range(0, len(ids), EVENT_DELETE_BATCH):
            chunk = ids[i:i + EVENT_DELETE_BATCH]
            with hub.store.tx():
                out["events"] += conn.execute(f"DELETE FROM events WHERE rowid IN ({','.join('?' * len(chunk))}) AND ts < ?",
                                              (*chunk, plan["events_cutoff"])).rowcount
            yield None
    if plan.get("short_cutoff"):
        # §A.3: mốc theo loại (trigger v45) trước, rồi xoá theo lô; mốc của loại không còn trong danh sách ngắn bị gỡ (không xoá thêm gì)
        types = list(plan["short_types"])
        with hub.store.tx():
            conn.execute(f"DELETE FROM retention_cutoff WHERE name LIKE 'events:%' AND name NOT IN ({','.join('?' * len(types))})",
                         [f"events:{t}" for t in types])
            conn.executemany("INSERT INTO retention_cutoff (name, cutoff, updated_at) VALUES (?, ?, ?) "
                             "ON CONFLICT(name) DO UPDATE SET cutoff=excluded.cutoff, updated_at=excluded.updated_at",
                             [(f"events:{t}", plan["short_cutoff"], now_iso()) for t in types])
        out["events_short_cutoff"] = plan["short_cutoff"]
        ids = plan["short_rowids"]
        q = ",".join("?" * len(types))
        for i in range(0, len(ids), EVENT_DELETE_BATCH):
            chunk = ids[i:i + EVENT_DELETE_BATCH]
            with hub.store.tx():
                out["events_short"] += conn.execute(f"DELETE FROM events WHERE rowid IN ({','.join('?' * len(chunk))}) AND ts < ? AND type IN ({q})",
                                                    (*chunk, plan["short_cutoff"], *types)).rowcount
            yield None

    def unlink_all(paths: list[Path]) -> int:
        n = 0
        for p in paths:
            try:
                p.unlink()
                n += 1
            except OSError:
                continue
        return n

    if plan["raw_files"]:
        res: list[int] = []
        yield lambda: res.append(unlink_all(plan["raw_files"]))
        out["raw_files"] += res[0] if res else 0
    for d, run_id in plan["checkpoints"]:
        yield lambda d=d: shutil.rmtree(d, ignore_errors=True)
        out["checkpoints"] += 1
        run = hub.store.get_run(run_id) if run_id else None  # đọc lại trên loop: diff có thể vừa đổi
        if run is not None and isinstance(run.get("diff"), dict):
            hub.store.update_run(run["id"], {"diff": {**run["diff"], "revertible": False, "checkpoint_purged_at": now_iso()}})
    for r in plan["skills"]:
        if r["archived_path"]:
            yield lambda r=r: shutil.rmtree(r["archived_path"], ignore_errors=True)
        conn.execute("UPDATE skills SET state='deleted', archived_path=NULL, purge_after=NULL, updated_at=? WHERE scope=? AND owner_id=? AND name=?",
                     (now_iso(), r["scope"], r["owner_id"], r["name"]))
        out["skills"] += 1
    for r in plan["teams"]:
        yield lambda r=r: shutil.rmtree(r["trash_path"], ignore_errors=True)
        conn.execute("UPDATE teams SET trash_path=NULL, purge_after=NULL, updated_at=? WHERE id=?", (now_iso(), r["id"]))
        out["teams"] += 1


def _retention_out() -> dict[str, Any]:
    return {"events": 0, "events_short": 0, "raw_files": 0, "checkpoints": 0, "skills": 0, "teams": 0}


def _retention_done(out: dict[str, Any]) -> dict[str, Any]:
    from .approvals import audit_record

    if any(out[k] for k in ("events", "events_short", "raw_files", "checkpoints", "skills", "teams")):
        audit_record("retention.purged", None, None, {**out, "actor": "retention", "channel": "hub"})
        log.info("retention: %s", out)
    return out


def purge_retention(hub: "Hub", now: datetime | None = None) -> dict[str, Any]:
    """Retention 30 ngày (H-09): event/transcript, stdout thô, xoá mềm skill/team quá hạn. Trả số mục đã xoá.
    Đồng bộ (CLI/test); vòng nền daemon dùng `purge_retention_async` (không chặn event loop)."""
    now = now or datetime.now(timezone.utc)
    out = _retention_out()
    plan = _retention_plan(hub, now, set(getattr(hub.runs, "active", {}) or {}))
    for step in _retention_steps(hub, plan, now, out):
        if step is not None:
            step()
    return _retention_done(out)


async def purge_retention_async(hub: "Hub", now: datetime | None = None) -> dict[str, Any]:
    """Như `purge_retention`: quét ở luồng đọc của store, xoá tệp ở luồng riêng, xoá event theo lô và nhường event loop giữa các lô."""
    now = now or datetime.now(timezone.utc)
    out = _retention_out()
    active = set(getattr(hub.runs, "active", {}) or {})  # trạng thái RAM: chụp trên loop, không đọc từ luồng khác
    plan = await hub.store.read(_retention_plan, hub, now, active)
    for step in _retention_steps(hub, plan, now, out):
        if step is None:
            await asyncio.sleep(0)
        else:
            await asyncio.to_thread(step)
    return _retention_done(out)


def _retention_due(hub: "Hub") -> bool:
    last = float(hub.store.state_get("retention_last_run", 0) or 0)
    if time.time() - last >= float(hub.config.get("retention.interval_s") or 3600):
        hub.store.state_set("retention_last_run", time.time())
        return True
    return False


def purge_expired(hub: "Hub", now: datetime | None = None) -> list[str]:
    """Purge tự động agent đã xoá mềm quá `retention.soft_delete_days` (chính sách do NGƯỜI đặt; có audit).
    Kèm retention 30 ngày (H-09) tối đa 1 lần / `retention.interval_s`."""
    try:
        if _retention_due(hub):
            purge_retention(hub)
    except Exception:  # pragma: no cover - retention lỗi không chặn purge agent
        log.exception("retention lỗi")
    return _purge_expired_agents(hub, now)


async def purge_expired_async(hub: "Hub", now: datetime | None = None) -> list[str]:
    """Như `purge_expired` cho vòng nền daemon: retention chạy bằng `purge_retention_async`."""
    try:
        if _retention_due(hub):
            await purge_retention_async(hub)
    except Exception:  # pragma: no cover - retention lỗi không chặn purge agent
        log.exception("retention lỗi")
    return _purge_expired_agents(hub, now)


def _purge_expired_agents(hub: "Hub", now: datetime | None = None) -> list[str]:
    if not hub.config.get("retention.auto_purge"):
        return []
    now = now or datetime.now(timezone.utc)
    out = []
    for a in hub.store.list_agents(include_archived=True):
        pa = a.get("purge_after")
        if not a.get("deleted_at") or not pa or a.get("status") == "purged":
            continue
        try:
            due = datetime.fromisoformat(pa.replace("Z", "+00:00")) <= now
        except ValueError:
            continue
        if due:
            purge_agent(hub, a["id"], by="retention", channel="hub")
            out.append(a["id"])
    return out


def purge_agent(hub: "Hub", agent_id: str, *, by: str, channel: str) -> dict[str, Any]:
    """Xoá cứng thùng rác của agent đã xoá mềm (FR-SG-06). Là thao tác PHÁ HUỶ: chỉ người (CLI gõ lại id) hoặc
    chính sách retention; agent khởi xướng thì đi qua ApprovalRequest (guard)."""
    import shutil

    from .approvals import audit_record
    from .errors import NotFound

    from .auth import require_human

    require_human("purge agent")  # V2-N1 (SEC): cổng ở tầng service — lời gọi nội bộ (vd trash.purge) không lách được
    a = hub.store.get_agent(agent_id)
    if a is None:
        raise NotFound(f"không tìm thấy agent '{agent_id}'")
    if not a.get("deleted_at"):
        raise HubError(f"agent '{agent_id}' chưa xoá mềm — `cfharness agent rm {agent_id}` trước")
    tp = a.get("trash_path")
    if tp:
        shutil.rmtree(tp, ignore_errors=True)
    hub.store.update_agent(agent_id, {"status": "purged", "trash_path": None, "purge_after": None, "updated_at": now_iso()})
    try:  # v17: purge = quên hẳn — xoá cả văn bản hội thoại đã chỉ mục của agent (session_search.py)
        from .session_search import indexer_for

        indexer_for(hub.store).purge_agent(agent_id)
    except Exception:  # pragma: no cover
        run_logger(log, None, agent_id).exception("không xoá được chỉ mục hội thoại của %s", agent_id)
    graph = None
    try:  # v19: graph memory tầng agent cũng bị quên hẳn (fact tầng team/global agent đã ghi là tri thức chung — giữ)
        from .knowledge.graph import GraphStore

        graph = GraphStore(hub.store.conn).purge_owner("agent", agent_id)
    except Exception:  # pragma: no cover
        run_logger(log, None, agent_id).exception("không xoá được graph memory của %s", agent_id)
    hub.publish(make_event("agent.purged", agent_id, {"agent_id": agent_id, "by": by, "trash_path": tp}))
    audit_record("agent.purged", agent_id, None, {"trash_path": tp, "actor": by, "channel": channel, "graph_rows": graph})
    return hub.store.get_agent(agent_id)  # type: ignore[return-value]
