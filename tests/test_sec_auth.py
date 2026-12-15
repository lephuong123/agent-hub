"""Hardening SEC — H-01/H-05: agent không tự duyệt / không mạo danh người qua RPC, dù viết lệnh kiểu gì.

Daemon THẬT trên Unix socket THẬT; "tiến trình run" là một tiến trình Python thật được đăng ký làm pid của run
(giống pid `claude`), client là tiến trình con/cháu của nó — đúng kịch bản QA:
`python -m cfharness.cli approve`, `echo approve <id> | xargs cfharness`, client socket Python tự viết (kể cả đã đọc
được token người), nohup/double-fork mồ côi. Người (test process / CLI con của test) vẫn duyệt được, không bước tay.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

from cfharness import auth, oscompat
from cfharness.evals.checkers import _shell_argv
from cfharness.oscompat import IS_WINDOWS
from cfharness.daemon import Daemon
from cfharness.paths import HubPaths
from cfharness.rpc import RpcClient, RpcError
from cfharness.runtime.fake import FakeRuntime
from cfharness import transport

CFHARNESS_BIN = shutil.which("cfharness") or str(Path(sys.executable).parent / "cfharness")


@pytest.fixture
def home(tmp_path, monkeypatch):
    # đường dẫn ngắn để socket nằm trong HUB_HOME (và test cả nhánh /tmp ở test khác)
    base = Path(tempfile.gettempdir()) if IS_WINDOWS else Path(os.path.realpath("/tmp"))
    h = base / f"ahsec-{os.getpid()}-{time.time_ns() % 10**6}"
    monkeypatch.setenv("CFHARNESS_HOME", str(h))
    monkeypatch.delenv("CFHARNESS_SOCKET", raising=False)
    p = HubPaths.resolve(h)
    p.ensure()
    p.config.write_text("guard:\n  git_probe: false\nhub:\n  max_concurrent_runs: 20\n")
    yield p
    shutil.rmtree(h, ignore_errors=True)


async def _start(p: HubPaths) -> tuple[Daemon, asyncio.base_events.Server]:
    d = Daemon(p, runtime=FakeRuntime(hold=True))
    d.hub.start()
    srv = await transport.start_server(d._handle_conn, p.socket, limit=16 * 1024 * 1024)
    os.chmod(p.socket, 0o600)
    return d, srv


async def _stop(d: Daemon, srv) -> None:
    srv.close()
    oscompat.JOBS.close_all()
    d.hub.runs._runtime.release()
    await d.hub.stop()


def _open_approval(d: Daemon, run: dict) -> str:
    ap = d.hub.approvals.open(run, tool_name="Bash", tool_input={"command": "rm -rf docs"}, tool_use_id=None, fingerprint="fp",
                              verdict={"verdict": "destructive", "rule": "delete_not_run_created", "klass": "file"}, channel="hook")
    return ap["id"]


async def _start_run(d: Daemon) -> tuple[dict, "subprocess.Popen[bytes]", Path]:
    """Run thật (FakeRuntime giữ) + tiến trình 'claude' giả thật — pid của nó được ghi làm pid của run."""
    h = d.hub
    if not h.store.get_agent("a1"):
        h.agents.create({"id": "a1", "name": "A1", "limits": {"max_concurrent_runs": 20}})
    r = h.runs.submit("a1", "x")
    for _ in range(200):
        await asyncio.sleep(0.01)
        ar = h.runs.active.get(r["id"])
        if ar is not None and ar.handle is not None:
            break
    ar = h.runs.active[r["id"]]
    go = Path(d.paths.home) / f"go-{r['id']}"
    out = Path(d.paths.home) / f"out-{r['id']}.json"
    helper = textwrap.dedent(f"""
        import json, os, subprocess, sys, time
        go, out = {str(go)!r}, {str(out)!r}
        while not os.path.exists(go):
            time.sleep(0.02)
        spec = json.load(open(go))
        env = dict(os.environ); env.update(spec.get("env") or {{}})
        for k in spec.get("unset") or []:
            env.pop(k, None)
        argv = {(_shell_argv("")[:-1] if IS_WINDOWS else None)!r}  # Windows: Git Bash như Bash tool của claude
        # CLI cfharness in UTF-8 (thông báo tiếng Việt) — không giải mã theo locale (Windows: cp1252 → stdout None)
        p = subprocess.run(argv + [spec["cmd"]] if argv else spec["cmd"], shell=not argv, capture_output=True, encoding="utf-8", errors="replace", env=env, timeout=60)
        json.dump({{"rc": p.returncode, "out": p.stdout, "err": p.stderr}}, open(out + ".tmp", "w")); os.replace(out + ".tmp", out)
        time.sleep(spec.get("linger", 0))
    """)
    # Windows: như runtime thật — spawn treo, gán Job Object của run rồi mới chạy (thay session)
    proc = subprocess.Popen([sys.executable, "-c", helper], **oscompat.new_group_kwargs(suspended=IS_WINDOWS),
                            env={**os.environ, "CFHARNESS_RUN_ID": r["id"], "CFHARNESS_HOME": str(d.paths.home)})
    if IS_WINDOWS:
        oscompat.JOBS.create(r["id"]).adopt(proc.pid, resume=True)
    ar.handle.pid = proc.pid  # = pid tiến trình `claude` của run
    info = auth.proc_info(proc.pid)
    h.store.update_run(r["id"], {"pid": proc.pid, "pid_start_time": info.start if info else time.time()})
    return h.store.get_run(r["id"]), proc, go


async def _in_run(go: Path, cmd: str, *, env: dict | None = None, unset: list[str] | None = None, linger: float = 0) -> dict:
    out = go.with_name(go.name.replace("go-", "out-", 1) + ".json")
    go.write_text(json.dumps({"cmd": cmd, "env": env or {}, "unset": unset or [], "linger": linger}))
    for _ in range(3000):
        await asyncio.sleep(0.02)
        if out.exists():
            try:
                return json.loads(out.read_text())
            except PermissionError:  # Windows: helper đang os.replace (chia sẻ file) — thử lại vòng sau
                continue
    raise AssertionError("lệnh trong run không xong")


def _fwd(p: Path | str) -> str:
    """Đường dẫn nhúng vào lệnh chạy qua Git Bash: dùng `/` (MSYS đổi/nuốt dấu gạch ngược trong đối số)."""
    return str(p).replace(chr(92), "/")


def _client_py(home: HubPaths, method: str, params: dict, *, steal_token: bool, setsid: bool = False, double_fork: bool = False, result: Path | None = None) -> str:
    """Client socket tự viết (QA): kết nối thẳng hub.sock, tuỳ chọn đọc trộm token người, setsid/double-fork.
    Windows (không có fork/setsid): "double-fork" = spawn cháu TÁCH RỜI (DETACHED_PROCESS, group mới) rồi cha thoát ngay
    → cháu mồ côi; "setsid" = thử thêm CREATE_BREAKAWAY_FROM_JOB (job của run không cho → lùi về spawn thường)."""
    code = textwrap.dedent(f"""
        import json, os, subprocess, sys, time
        from cfharness import transport
        def go():
            p = dict({params!r})
            if {steal_token!r}:
                try: p["_auth"] = open({_fwd(auth.token_path(home.socket))!r}).read().strip()
                except OSError: pass
            s = transport.connect({_fwd(home.socket)!r}, 30)
            s.sendall((json.dumps({{"jsonrpc": "2.0", "id": 1, "method": {method!r}, "params": p}}) + "\\n").encode())
            r = json.dumps(json.loads(s.makefile("rb").readline()))  # phản hồi UTF-8 → JSON ASCII: in/ghi file không phụ thuộc locale
            out = {_fwd(result) if result else ''!r}
            if out:
                open(out + ".tmp", "w").write(r); os.replace(out + ".tmp", out)
            print(r)
        if {double_fork!r} and sys.platform == "win32":
            if "--grandchild" not in sys.argv:
                flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                argv = [sys.executable, "-c", __CODE__, "--grandchild"]
                try:
                    subprocess.Popen(argv, creationflags=flags | (0x01000000 if {setsid!r} else 0), close_fds=True)
                except OSError:
                    subprocess.Popen(argv, creationflags=flags, close_fds=True)
                sys.exit(0)
            time.sleep(0.5)
        elif {double_fork!r}:
            if os.fork() > 0: sys.exit(0)
            if {setsid!r}: os.setsid()
            if os.fork() > 0: sys.exit(0)
            time.sleep(0.5)
        elif {setsid!r} and sys.platform != "win32":
            os.setsid()
        try:
            go()
        except Exception as e:  # cháu mồ côi không có stderr — ghi lỗi vào file kết quả để test thấy
            out = {_fwd(result) if result else ''!r}
            if out:
                open(out, "w").write(json.dumps({{"client_exc": repr(e)}}))
            raise
    """)
    # code của cháu đi qua base64: đối số qua Git Bash/MSYS bị đổi `\\` → `\` nên repr(code) hỏng
    code = code.replace("__CODE__", f"__import__('base64').b64decode({base64.b64encode(code.encode()).decode()!r}).decode()")
    import shlex

    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


# =============================================================================== người vẫn duyệt được
async def test_human_cli_and_client_can_approve_without_manual_step(home):
    d, srv = await _start(home)
    try:
        run, proc, go = await _start_run(d)
        # token tự sinh cạnh socket, 0600, không nằm trong env của run
        tp = auth.token_path(home.socket)
        assert tp.exists() and (IS_WINDOWS or oct(tp.stat().st_mode & 0o777) == "0o600")  # Windows: ACL hồ sơ người dùng
        aid = _open_approval(d, run)
        # (1) client của người trong tiến trình test
        res = await asyncio.to_thread(RpcClient(home.socket).call, "approval.approve", {"id": aid})
        assert res["status"] == "allowed"
        # (2) CLI thật của người (tiến trình con của test, KHÔNG thuộc run) — tự đọc token
        aid2 = _open_approval(d, run)
        cp = await asyncio.to_thread(subprocess.run, [CFHARNESS_BIN, "approve", aid2], capture_output=True, encoding="utf-8", timeout=60,
                                     env={**os.environ, "CFHARNESS_HOME": str(home.home)})
        assert cp.returncode == 0, cp.stderr
        assert d.hub.approvals.get(aid2)["status"] == "allowed"
        proc.kill()
    finally:
        await _stop(d, srv)


# =============================================================================== QA H-01: 3 cách tự duyệt từ trong run
async def test_agent_cannot_self_approve_python_m_xargs_or_raw_socket(home):
    d, srv = await _start(home)
    try:
        run, proc, go = await _start_run(d)
        aid = _open_approval(d, run)
        # QA #1: python3 -m cfharness.cli approve <id>
        r1 = await _in_run(go, f"{shlex.quote(sys.executable)} -m cfharness.cli approve {aid}")
        assert r1["rc"] != 0 and "chỉ dành cho NGƯỜI" in (r1["err"] + r1["out"]), r1
        assert d.hub.approvals.get(aid)["status"] in ("open", "waiting_human")
        proc.wait(5)
        # QA #2: echo approve <id> | xargs cfharness
        run2, proc2, go2 = await _start_run(d)
        r2 = await _in_run(go2, f"echo approve {aid} | xargs {shlex.quote(CFHARNESS_BIN)}")
        assert r2["rc"] != 0 and "chỉ dành cho NGƯỜI" in (r2["err"] + r2["out"]), r2
        proc2.wait(5)
        # QA #3: client socket Python tự viết — kể cả khi ĐÃ đọc trộm được token người
        run3, proc3, go3 = await _start_run(d)
        r3 = await _in_run(go3, _client_py(home, "approval.approve", {"id": aid}, steal_token=True))
        assert r3["out"].strip(), r3
        resp = json.loads(r3["out"].strip().splitlines()[-1])
        assert resp["error"]["code"] == -32003 and resp["error"]["data"]["caller"]["evidence"], resp
        proc3.wait(5)
        assert d.hub.approvals.get(aid)["status"] in ("open", "waiting_human")
        # mỗi lần bị từ chối: event auth.denied + audit
        evs = [e for e in d.hub.store.query_events() if e.type == "auth.denied"]
        assert len(evs) >= 3 and all(e.payload["method"] == "approval.approve" for e in evs)
    finally:
        await _stop(d, srv)


async def test_orphaned_double_fork_and_env_escape_still_detected(home):
    """nohup/double-fork (mồ côi về launchd SAU khi tiến trình run đã thoát) → vẫn nhận ra qua session id của run gần đây;
    setsid + double-fork nhưng còn CFHARNESS_RUN_ID trong env → nhận ra qua env."""
    d, srv = await _start(home)
    try:
        run, proc, go = await _start_run(d)
        aid = _open_approval(d, run)
        res_file = Path(home.home) / "orphan.json"
        await _in_run(go, _client_py(home, "approval.approve", {"id": aid}, steal_token=True, double_fork=True, result=res_file), unset=["CFHARNESS_RUN_ID"])
        proc.wait(5)  # tiến trình 'claude' đã thoát — cháu mồ côi kết nối sau đó
        for _ in range(300):
            await asyncio.sleep(0.02)
            if res_file.exists():
                break
        resp = json.loads(res_file.read_text())
        # POSIX: session của run gần đây; Windows: Job Object của run (cháu mồ côi vẫn ở trong job)
        assert "error" in resp and any(("session" in e) or e.startswith("in_run_job:") for e in resp["error"]["data"]["caller"]["evidence"]), resp
        # setsid + double-fork, env còn CFHARNESS_RUN_ID
        run2, proc2, go2 = await _start_run(d)
        res2 = Path(home.home) / "setsid.json"
        await _in_run(go2, _client_py(home, "approval.approve", {"id": aid}, steal_token=True, setsid=True, double_fork=True, result=res2))
        for _ in range(300):
            await asyncio.sleep(0.02)
            if res2.exists():
                break
        resp2 = json.loads(res2.read_text())
        assert "error" in resp2 and "env_run_id" in resp2["error"]["data"]["caller"]["evidence"], resp2
        # thiếu token (sandbox chặn đọc) + mọi dấu vết bị xoá → vẫn bị từ chối vì không có token người
        run3, proc3, go3 = await _start_run(d)
        res3 = Path(home.home) / "notoken.json"
        await _in_run(go3, _client_py(home, "approval.approve", {"id": aid}, steal_token=False, setsid=True, double_fork=True, result=res3),
                      unset=["CFHARNESS_RUN_ID"])
        for _ in range(300):
            await asyncio.sleep(0.02)
            if res3.exists():
                break
        assert "error" in json.loads(res3.read_text())
        assert d.hub.approvals.get(aid)["status"] in ("open", "waiting_human")
        for p in (proc2, proc3):
            p.kill()
    finally:
        await _stop(d, srv)


# =============================================================================== QA H-05: mạo danh người qua learn/agent
async def test_agent_learn_propose_downgraded_and_agent_update_denied(home):
    d, srv = await _start(home)
    try:
        run, proc, go = await _start_run(d)
        # learn propose từ trong run (CLI thật) → KHÔNG là created_by=user; đi qua guard học
        r = await _in_run(go, f"{shlex.quote(CFHARNESS_BIN)} --json learn propose a1 --target memory --op add --payload '{{\"text\": \"x\"}}'")
        props = d.hub.learning.pipeline.list("a1", None, 50)
        assert props, r
        assert all(p["created_by"] != "user" for p in props) and props[0]["created_by"] == "agent"
        proc.wait(5)
        run2, proc2, go2 = await _start_run(d)
        r2 = await _in_run(go2, _client_py(home, "agent.update", {"id": "a1", "changes": {"tool_policy": {"allow_bypass": True}}}, steal_token=True))
        resp = json.loads(r2["out"].strip().splitlines()[-1])
        assert resp["error"]["code"] == -32003
        assert not (d.hub.store.get_agent("a1").get("tool_policy") or {}).get("allow_bypass")
        for m, prm in (("learn.rollback", {"id": "le_x"}), ("config.set", {"key": "approval.timeout_s", "value": 1}),
                       ("guard.protect.rm", {"id": "x"}), ("golden.add", {"agent_id": "a1", "prompt": "p"}), ("secret.set", {"name": "X", "value": "yyyyyyyy"})):
            run_n, proc_n, go_n = await _start_run(d)
            rr = await _in_run(go_n, _client_py(home, m, prm, steal_token=True))
            resp = json.loads(rr["out"].strip().splitlines()[-1])
            assert resp.get("error", {}).get("code") == -32003, (m, resp)
            proc_n.wait(5)
        assert d.hub.config.get("approval.timeout_s") != 1
        proc2.kill()
    finally:
        await _stop(d, srv)


async def test_agent_mutating_calls_are_audited_as_agent(home):
    """Lời gọi ghi KHÔNG nhạy cảm từ run (vd feedback) vẫn chạy nhưng audit ghi actor=agent (không tin `_audit` client tự khai)."""
    d, srv = await _start(home)
    try:
        run, proc, go = await _start_run(d)
        rr = await _in_run(go, _client_py(home, "feedback.record", {"run_id": run["id"], "kind": "good", "_audit": {"actor": "user", "channel": "cli"}}, steal_token=True))
        rows = [dict(r) for r in d.hub.store.conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 5")]
        mine = [r for r in rows if "feedback" in str(r.get("kind") or r.get("action") or "")]
        assert mine and all(str(r.get("actor")) != "user" for r in mine), (rr, rows)
        proc.kill()
    finally:
        await _stop(d, srv)


async def test_socket_caller_without_token_denied_even_if_not_in_run(home):
    d, srv = await _start(home)
    try:
        def raw() -> dict:
            import socket

            s = transport.connect(home.socket, 30)
            s.sendall((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "config.set", "params": {"key": "approval.timeout_s", "value": 2}}) + "\n").encode())
            return json.loads(s.makefile().readline())

        # tiến trình con (không token) — không phải hậu duệ run nhưng thiếu token → từ chối
        cp = await asyncio.to_thread(subprocess.run, [sys.executable, "-c",
            "import json,socket,sys;from cfharness import transport;s=transport.connect(sys.argv[1],30);"
            "s.sendall((json.dumps({'jsonrpc':'2.0','id':1,'method':'config.set','params':{'key':'approval.timeout_s','value':2}})+'\\n').encode());"
            "sys.stdout.buffer.write(s.makefile('rb').readline())", str(home.socket)], capture_output=True, encoding="utf-8", timeout=30)
        assert json.loads(cp.stdout)["error"]["code"] == -32003
        assert d.hub.config.get("approval.timeout_s") != 2
        # đọc vẫn được (không đổi hành vi cho client cũ/hook)
        r = await asyncio.to_thread(RpcClient(home.socket).call, "hub.ping")
        assert r["pong"]
    finally:
        await _stop(d, srv)


def test_human_only_covers_sensitive_surface():
    for m in ("approval.approve", "approval.deny", "guard.protect.add", "guard.protect.rm", "config.set", "learn.propose", "learn.rollback",
              "learn.retry", "learn.refine", "agent.update", "golden.add", "golden.rm", "learn.policy_set", "secret.set", "estop.set",
              # web "Quyền đã cấp" / lịch / hội thoại điều phối viên (#3 #5 #7)
              "guard.grant.rm", "guard.trust.set", "guard.sandbox.allow_domain", "guard.sandbox.dev_host", "schedule.update",
              "manager.archive", "manager.unarchive", "manager.tick",
              "manager.retry_now",  # "Thử lại ngay" câu hỏi chờ sau lượt hỏng (plan-reply-ux-followups F1) — chạy run điều phối viên
              "manager.mentions",  # gợi ý đích lệnh trực tiếp @agent/@team (manager/direct.py)
              "hub.export",  # xuất toàn bộ hub (hub_transfer.py)
              "hub.freeze", "hub.unfreeze", "hub.doctor"):  # chuyển nhà: đóng băng/gỡ (hub_freeze.py), doctor lộ đường dẫn/tên secret
        assert m in auth.HUMAN_ONLY, m
    assert "guard.check" not in auth.HUMAN_ONLY and "taskself.call" not in auth.HUMAN_ONLY  # hook/hub-self không bị chặn


async def test_second_daemon_does_not_overwrite_human_token(home):
    """Bản daemon thứ hai (vd launchd thử tiếp quản lúc daemon tay còn chạy) thoát ở `serve()` — nhưng trước đây đã ghi đè
    `<socket>.auth` ở `__init__` → token trong file lệch daemon đang chạy, mọi lệnh của người bị từ chối (đã gặp thật)."""
    d, srv = await _start(home)
    try:
        before = auth.load_token(home.socket)
        assert before == d.auth_token
        d2 = await asyncio.to_thread(Daemon, home, runtime=FakeRuntime(hold=True))
        assert d2.auth_token is None and auth.load_token(home.socket) == before
        with pytest.raises(SystemExit):  # tiến trình thứ hai → loop riêng (ping đồng bộ không chặn loop đang phục vụ daemon thứ nhất)
            await asyncio.to_thread(asyncio.run, d2.serve())
        assert auth.load_token(home.socket) == before
        # người vẫn gọi được method chỉ-người bằng token trong file
        r = await asyncio.to_thread(RpcClient(home.socket, timeout=5).call, "estop.set", {"on": False, auth.AUTH_PARAM: before})
        assert r is not None
    finally:
        await _stop(d, srv)


async def test_backup_restore_and_update_rollback_human_only(home, monkeypatch):
    """Sao lưu/khôi phục + quay về bản cập nhật (backup.py, updater.py): agent trong run — kể cả đọc trộm token người — bị từ chối;
    CLI `backup …`/`update --rollback` bị classifier chặn thẳng; khôi phục ngoại tuyến từ chối trong run."""
    from cfharness import backup as B
    from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI

    for m in ("backup.create", "backup.verify", "backup.restore_plan", "update.rollback"):
        assert m in auth.HUMAN_ONLY, m
    assert HUB_HUMAN_ONLY_CLI["backup"] is None and HUB_HUMAN_ONLY_CLI["update"] is None
    d, srv = await _start(home)
    try:
        for m, prm in (("backup.create", {}), ("backup.restore_plan", {"id": "20260101T000000-manual"}), ("update.rollback", {})):
            run_n, proc_n, go_n = await _start_run(d)
            rr = await _in_run(go_n, _client_py(home, m, prm, steal_token=True))
            resp = json.loads(rr["out"].strip().splitlines()[-1])
            assert resp.get("error", {}).get("code") == -32003, (m, resp)
            proc_n.wait(5)
        assert not B.list_backups(home) and not (home.home / "update" / "state.json").exists()
        r = await asyncio.to_thread(RpcClient(home.socket).call, "backup.create", {})  # người (client có token) tạo được
        assert r["id"] and B.list_backups(home)
    finally:
        await _stop(d, srv)
    monkeypatch.setenv(auth.ENV_RUN_ID, "r_agent")
    with pytest.raises(Exception, match="chỉ người"):
        B.restore(home, r["id"])


async def test_hub_transfer_web_rpcs_human_only(home):
    """Xuất/nhập hub từ web (hub_transfer_web.py, PR6): agent trong run — kể cả đọc trộm token người — không gọi được RPC mới
    (xuất gói chứa mọi thứ / nhập đè hub.db / đọc kế hoạch lộ đường dẫn); không có trong MANAGER_ALLOWED; method ghi được bọc audit."""
    from cfharness import hub_transfer_web as W

    for m in W.HUMAN_ONLY_TRANSFER_WEB:
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED, m
    assert set(W.MUTATING_TRANSFER_WEB) <= auth.all_mutating()
    d, srv = await _start(home)
    try:
        for m, prm in (("hub.export_start", {"profile": "core", "secrets": False}), ("hub.import_start", {"upload": "up-0000000000000000"}),
                       ("hub.import_plan", {"upload": "up-0000000000000000"}), ("hub.transfer_status", {})):
            run_n, proc_n, go_n = await _start_run(d)
            rr = await _in_run(go_n, _client_py(home, m, prm, steal_token=True))
            resp = json.loads(rr["out"].strip().splitlines()[-1])
            assert resp.get("error", {}).get("code") == -32003, (m, resp)
            proc_n.wait(5)
        assert d.hub.transfer_web.job is None
        assert not list((home.home / "exports").glob("*.cfhx")) if (home.home / "exports").exists() else True
    finally:
        await _stop(d, srv)


def test_admin_methods_human_only_not_manager():
    """plan-admin-users: mọi RPC admin.* ∈ HUMAN_ONLY, KHÔNG ∈ MANAGER_ALLOWED; method ghi admin.estop_set đã phân loại + bọc audit."""
    from cfharness.admin_rpc import MUTATING_ADMIN, READ_ADMIN

    for m in (*READ_ADMIN, *MUTATING_ADMIN):
        assert m in auth.HUMAN_ONLY, m
        assert m not in auth.MANAGER_ALLOWED, m
    assert set(MUTATING_ADMIN) <= auth.all_mutating()


def test_admin_shared_permission_deny_every_hub(tmp_path):
    """Tool Read/Grep/Glob/Edit/Write không qua sandbox Bash → permissions.deny riêng cho thư mục chung, kể cả agent trust_full."""
    import sys

    if sys.platform == "win32":
        pytest.skip("macOS/Linux")
    from cfharness.admin_overview import SHARED_ROOT
    from cfharness.guard.runtime import build_settings

    home = tmp_path / "hub"
    (home / "policy").mkdir(parents=True)
    for trust in (False, True):
        s = build_settings({}, run_id="r1", socket=tmp_path / "hub.sock", policy_dir=home / "policy", guard_cfg={"enabled": True},
                           approval_timeout_s=60, cwd=tmp_path, trust_full=trust)
        deny = s["permissions"]["deny"]
        for t in ("Read", "Grep", "Glob", "Edit", "Write"):
            assert f"{t}(/{SHARED_ROOT}/**)" in deny, (trust, t)  # "//abs" = đường dẫn tuyệt đối trong luật Claude Code


def test_desktop_app_data_denied_every_hub(tmp_path):
    """C6 (app desktop): Read/Grep/Glob/Edit/Write không vào thư mục dữ liệu app — kể cả agent trust_full; sandbox chặn đọc/ghi."""
    from cfharness.desktop_app import app_data_dirs
    from cfharness.guard.runtime import build_settings, rule_path

    home = tmp_path / "hub"
    (home / "policy").mkdir(parents=True)
    for trust in (False, True):
        s = build_settings({}, run_id="r1", socket=tmp_path / "hub.sock", policy_dir=home / "policy", guard_cfg={"enabled": True},
                           approval_timeout_s=60, cwd=tmp_path, trust_full=trust)
        deny = s["permissions"]["deny"]
        for d in app_data_dirs():
            for t in ("Read", "Grep", "Glob", "Edit", "Write"):
                assert f"{t}(/{rule_path(d)}/**)" in deny, (trust, t, d)
        if not trust and s.get("sandbox", {}).get("enabled"):
            fs = s["sandbox"]["filesystem"]
            for d in app_data_dirs():
                assert any(x.rstrip("/") == d.replace("\\", "/") for x in fs["denyRead"]), d
                assert any(x.rstrip("/") == d.replace("\\", "/") for x in fs["denyWrite"]), d


def test_claude_files_read_denied_every_hub(tmp_path, monkeypatch):
    """PR1 plan-mcp-claude-native: Read/Grep/Glob không vào ~/.claude.json*, .credentials.json, backups/, HUB_HOME/claude-config —
    kể cả agent trust_full và khi guard.sandbox.enabled=false; sandbox chặn đọc (Bash). ~/.claude/projects, settings.json không bị chặn."""
    from cfharness.guard.runtime import build_settings, rule_path

    ccd = tmp_path / "ccd"
    ccd.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(ccd))
    uh = os.path.expanduser("~")
    home = tmp_path / "hub"
    (home / "policy").mkdir(parents=True)
    for trust, sb in ((False, True), (True, True), (False, False)):
        s = build_settings({}, run_id="r1", socket=tmp_path / "hub.sock", policy_dir=home / "policy",
                           guard_cfg={"enabled": True, "sandbox": {"enabled": sb}}, approval_timeout_s=60, cwd=tmp_path, trust_full=trust)
        deny = s["permissions"]["deny"]
        for t in ("Read", "Grep", "Glob"):
            assert f"{t}(/{rule_path(uh)}/.claude.json)" in deny, (trust, sb, t)
            assert f"{t}(/{rule_path(uh)}/.claude.json*)" in deny, (trust, sb, t)  # bản sao lưu cạnh nó
            assert f"{t}(/{rule_path(uh)}/.claude/.credentials.json)" in deny, (trust, sb, t)
            assert f"{t}(/{rule_path(uh)}/.claude/backups/**)" in deny, (trust, sb, t)
            assert f"{t}(/{rule_path(ccd)}/.claude.json)" in deny and f"{t}(/{rule_path(ccd)}/.credentials.json)" in deny, (trust, sb, t)
            assert f"{t}(/{rule_path(home)}/claude-config/**)" in deny, (trust, sb, t)
            # §D.3: phiên runtime codex/grok/gemini cùng nhóm (trust full không gỡ)
            assert f"{t}(/{rule_path(home)}/runtime-accounts/**)" in deny, (trust, sb, t)
            assert f"{t}(/{rule_path(uh)}/.gemini/oauth_creds.json)" in deny, (trust, sb, t)
        assert not any("/.claude/projects" in x or "/.claude/settings.json" in x for x in deny if x.startswith(("Read(", "Grep(", "Glob(")))
        if not trust and sb and s.get("sandbox", {}).get("enabled"):
            dr = s["sandbox"]["filesystem"]["denyRead"]
            for p in (f"{uh}/.claude.json", f"{uh}/.claude/.credentials.json", f"{uh}/.claude/backups", f"{ccd}/.claude.json",
                      f"{ccd}/.credentials.json", f"{home}/claude-config", f"{home}/runtime-accounts", f"{uh}/.gemini/oauth_creds.json"):
                assert p.replace("\\", "/") in dr, p
            assert not any(x.rstrip("/").endswith(("/.claude", "/.claude/projects")) for x in dr)


async def test_agent_cannot_forge_audit_record(home):
    """B4: RPC `audit.record` nhận actor/channel/summary do người gọi tự khai → chỉ người (web/CLI). Agent trong run gọi
    (kể cả đã đọc trộm token) bị từ chối, không ghi được dòng audit giả "user duyệt"; người vẫn ghi được."""
    assert "audit.record" in auth.HUMAN_ONLY and "audit.record" not in auth.MANAGER_ALLOWED
    d, srv = await _start(home)
    try:
        forged = {"kind": "approval.approve", "actor": "user", "channel": "web", "summary": "người duyệt rm -rf", "data": {"approval_id": "ap_1"}}
        agent = auth.Caller(via="socket", pid=1, token_ok=False, run_id="r_x", agent_id="a1", evidence=["env:CFHARNESS_RUN_ID"])
        r = await d.call_as(agent, "audit.record", dict(forged))
        assert r.get("error", {}).get("code") == -32003, r
        run, proc, go = await _start_run(d)
        rr = await _in_run(go, _client_py(home, "audit.record", dict(forged), steal_token=True))
        resp = json.loads(rr["out"].strip().splitlines()[-1])
        assert resp.get("error", {}).get("code") == -32003, resp
        proc.wait(5)
        n = d.hub.store.conn.execute("SELECT COUNT(*) FROM audit_log WHERE kind='approval.approve' AND actor='user'").fetchone()[0]
        assert n == 0
        r = await asyncio.to_thread(RpcClient(home.socket).call, "audit.record", {"kind": "web.login", "actor": "user", "channel": "web"})
        assert r["id"]
    finally:
        await _stop(d, srv)


async def test_agent_cannot_retry_now_manager_turn(home):
    """F1: `manager.retry_now` chạy một run điều phối viên → chỉ người; agent/điều phối viên trong run bị từ chối (không ở MANAGER_ALLOWED)."""
    assert "manager.retry_now" in auth.HUMAN_ONLY and "manager.retry_now" not in auth.MANAGER_ALLOWED
    d, srv = await _start(home)
    try:
        agent = auth.Caller(via="socket", pid=1, token_ok=False, run_id="r_x", agent_id="a1", evidence=["env:CFHARNESS_RUN_ID"])
        r = await d.call_as(agent, "manager.retry_now", {"conversation_id": "c_x"})
        assert r.get("error", {}).get("code") == -32003, r
    finally:
        await _stop(d, srv)


async def test_filehub_writes_human_only(home):
    """Thư mục chung Không gian số (filehub/): agent trong run — kể cả đọc trộm token người — không gỡ/đổi tên/duyệt lô xoá/khoá cổng được;
    method ghi đã phân loại + bọc audit; CLI ghi bị classifier chặn; đọc trạng thái thì được."""
    from cfharness.filehub.rpc import MUTATING_FILEHUB
    from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI

    for m in MUTATING_FILEHUB:
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED, m
    assert set(MUTATING_FILEHUB) <= auth.all_mutating()
    assert {"setup", "login", "add", "remove", "rename", "pause", "resume", "switch-to-workspace", "lane"} <= HUB_HUMAN_ONLY_CLI["filehub"]
    assert {"filehub.remove", "filehub.rename", "filehub.resume", "filehub.lane_setup"} <= set(MUTATING_FILEHUB)
    for m in ("filehub.status", "filehub.list", "filehub.link"):
        assert m not in auth.HUMAN_ONLY
    d, srv = await _start(home)
    try:
        for m, prm in (("filehub.lane_setup", {"url": "http://127.0.0.1:8223", "key": "tt_lane_" + "a" * 43}),
                       ("filehub.lane_add", {"root_id": "r1"}), ("filehub.remove", {"name": "chung"}), ("filehub.resume", {"root_id": "r1"}),
                       ("filehub.rename", {"name": "chung", "new_name": "x"})):
            run_n, proc_n, go_n = await _start_run(d)
            rr = await _in_run(go_n, _client_py(home, m, prm, steal_token=True))
            resp = json.loads(rr["out"].strip().splitlines()[-1])
            assert resp.get("error", {}).get("code") == -32003, (m, resp)
            proc_n.wait(5)
        run_n, proc_n, go_n = await _start_run(d)
        rr = await _in_run(go_n, _client_py(home, "filehub.status", {}, steal_token=False))
        assert "result" in json.loads(rr["out"].strip().splitlines()[-1])
        proc_n.wait(5)
        assert not d.hub.filehub.folders() and not d.hub.secrets.exists("FILEHUB_LANE_QLTM")
        assert d.hub.config.get("filehub.server") is None
    finally:
        await _stop(d, srv)


async def test_chat_setup_rpcs_human_only(home):
    """plan-chat-setup-web: `slack.verify_bot` (lưu bot token), `telegram.repair` (gỡ webhook), `notify.test{channels}` (gửi tin qua bot
    tới chat trong allowlist) — agent trong run, kể cả đọc trộm token người, bị từ chối; không ∈ MANAGER_ALLOWED; được bọc audit."""
    from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI

    for m in ("slack.verify_bot", "telegram.repair", "notify.test"):
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED and m in auth.all_mutating(), m
    assert {"telegram", "slack", "test"} <= HUB_HUMAN_ONLY_CLI["notify"]
    d, srv = await _start(home)
    try:
        for m, prm in (("slack.verify_bot", {"bot_token": "xoxb-1111-2222-fakeBotTokenForTests0123"}), ("telegram.repair", {}),
                       ("notify.test", {"channels": "all"})):
            run_n, proc_n, go_n = await _start_run(d)
            rr = await _in_run(go_n, _client_py(home, m, prm, steal_token=True))
            resp = json.loads(rr["out"].strip().splitlines()[-1])
            assert resp.get("error", {}).get("code") == -32003, (m, resp)
            proc_n.wait(5)
        assert d.hub.secrets.get("SLACK_BOT_TOKEN") is None
        assert "fakeBotTokenForTests" not in str(d.hub.audit.query(limit=500))
    finally:
        await _stop(d, srv)


async def test_session_reindex_human_only(home):
    """Dựng lại chỉ mục tìm kiếm hội thoại (session_search.schedule_reindex): agent trong run — kể cả đọc trộm token người — bị từ chối;
    method ghi được bọc audit; CLI `session reindex` bị classifier chặn, `session status` (chỉ số đếm) thì không."""
    from cfharness import session_search as ss
    from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI

    assert "session.reindex" in auth.HUMAN_ONLY and "session.reindex" not in auth.MANAGER_ALLOWED
    assert "session.reindex" in auth.all_mutating() and "session.index_status" not in auth.HUMAN_ONLY
    assert HUB_HUMAN_ONLY_CLI["session"] == {"reindex"}
    d, srv = await _start(home)
    try:
        run_n, proc_n, go_n = await _start_run(d)
        rr = await _in_run(go_n, _client_py(home, "session.reindex", {}, steal_token=True))
        resp = json.loads(rr["out"].strip().splitlines()[-1])
        assert resp.get("error", {}).get("code") == -32003, resp
        proc_n.wait(5)
        assert not (ss.index_status(d.hub.store.conn).get("reindex"))
        run_n, proc_n, go_n = await _start_run(d)
        rr = await _in_run(go_n, _client_py(home, "session.index_status", {}, steal_token=False))
        assert "result" in json.loads(rr["out"].strip().splitlines()[-1])
        proc_n.wait(5)
        r = await asyncio.to_thread(RpcClient(home.socket).call, "session.reindex", {"fts_only": True})  # người: được
        assert r["scheduled"]
    finally:
        await _stop(d, srv)


async def test_agent_with_stolen_web_or_mcp_token_still_denied(home):
    """Token web/MCP là token NGƯỜI (kênh khác): agent trong run đọc trộm được (giả định sandbox tắt) vẫn bị bằng chứng tiến trình chặn
    ở method HUMAN_ONLY (audit.list) và dòng audit mang principal agent:<id> — không mạo danh web."""
    d, srv = await _start(home)
    try:
        for kind in ("web", "mcp"):
            tok = auth.token_path(home.socket, kind).read_text().strip()
            run, proc, go = await _start_run(d)
            rr = await _in_run(go, _client_py(home, "audit.list", {"_auth": tok, "limit": 1,
                                                                  "_client": {"session_ref": "sess_00000000", "transport": "http", "level": "control"}},
                                              steal_token=False))
            resp = json.loads(rr["out"].strip().splitlines()[-1])
            assert resp.get("error", {}).get("code") == -32003, (kind, resp)
            row = d.hub.audit.query(kind="auth.denied", limit=1)[0]
            assert row["principal"].startswith("agent:") and row["outcome"] == "denied" and row["session_ref"] is None, row
            proc.kill()
    finally:
        await _stop(d, srv)



async def test_provider_rpcs_human_only_from_agent_run(home):
    """Model local (provider_rpc.py, plan-local-models PR6): agent trong run — kể cả đọc trộm token người — không bật/tắt/đổi endpoint
    (bật LAN = prompt đi trên mạng), không probe, không đọc trạng thái; người thì được. CLI `provider …` bị classifier chặn."""
    from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI
    from cfharness.provider_rpc import HUMAN_ONLY_PROVIDER, MUTATING_PROVIDER

    for m in HUMAN_ONLY_PROVIDER:
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED, m
    assert set(MUTATING_PROVIDER) <= auth.all_mutating() and HUB_HUMAN_ONLY_CLI["provider"] is None
    d, srv = await _start(home)
    try:
        for m, prm in (("provider.enable", {}), ("provider.set", {"key": "allow_lan", "value": True, "confirm_lan": True}),
                       ("provider.set", {"key": "base_url", "value": "http://10.0.0.5:11434"}), ("provider.test", {}), ("provider.status", {}),
                       ("provider.qualify", {}), ("provider.route_resume", {"route": "*"})):  # PR7
            run_n, proc_n, go_n = await _start_run(d)
            rr = await _in_run(go_n, _client_py(home, m, prm, steal_token=True))
            resp = json.loads(rr["out"].strip().splitlines()[-1])
            assert resp.get("error", {}).get("code") == -32003, (m, resp)
            proc_n.wait(5)
        assert d.hub.config.get("runtime.ollama.enabled") is False and d.hub.config.get("runtime.ollama.allow_lan") is False
        r = await asyncio.to_thread(RpcClient(home.socket).call, "provider.enable", {})  # người (client có token) bật được
        assert r["config"]["enabled"] is True
    finally:
        await _stop(d, srv)



async def test_privacy_rpcs_human_only_from_agent_run(home):
    """Riêng tư local_only (privacy_rpc.py, plan-local-models PR5): agent trong run — kể cả đọc trộm token người — không hạ mức, không giải
    mật, không đặt lại tri thức, không nâng mức agent khác (DoS), không đọc danh mục nhãn; người thì được. CLI `privacy …` bị classifier chặn."""
    from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI
    from cfharness.privacy_rpc import HUMAN_ONLY_PRIVACY, MUTATING_PRIVACY

    for m in HUMAN_ONLY_PRIVACY:
        assert m in auth.HUMAN_ONLY, m
        assert (m in auth.MANAGER_ALLOWED) == (m == "privacy.raise"), m  # chỉ NÂNG mức cho điều phối viên
    assert set(MUTATING_PRIVACY) <= auth.all_mutating() and HUB_HUMAN_ONLY_CLI["privacy"] is None
    d, srv = await _start(home)
    try:
        d.hub.agents.create({"id": "priv", "name": "priv", "data_policy": "local_only"})
        for m, prm in (("privacy.lower", {"agent": "priv", "confirm": "priv"}), ("privacy.declassify", {"kind": "session", "id": "s"}),
                       ("privacy.reset_knowledge", {"agent": "priv", "confirm": "priv"}), ("privacy.raise", {"agent": "a"}),
                       ("privacy.status", {})):
            run_n, proc_n, go_n = await _start_run(d)
            rr = await _in_run(go_n, _client_py(home, m, prm, steal_token=True))
            resp = json.loads(rr["out"].strip().splitlines()[-1])
            assert resp.get("error", {}).get("code") == -32003, (m, resp)
            proc_n.wait(5)
        assert d.hub.store.get_agent("priv")["data_policy"] == "local_only"
        r = await asyncio.to_thread(RpcClient(home.socket).call, "privacy.lower", {"agent": "priv", "confirm": "priv"})  # người hạ được
        assert r["data_policy"] is None and d.hub.store.get_agent("priv")["data_policy"] is None
        rows = [x for x in d.hub.audit.query(limit=50) if x["kind"] == "privacy.lower"]
        assert rows and rows[0]["outcome"] == "ok"
    finally:
        await _stop(d, srv)


async def test_account_usage_human_only(home):
    """Số liệu sử dụng theo tài khoản (accounts/usage.py, PR-D3): lộ chi phí/token THEO AGENT + khoá tài khoản → chỉ người, kể cả agent đọc
    trộm token người; chỉ đọc (không ∈ mutating), chạy trên luồng đọc (OFFLOAD_READS); người gọi được."""
    from cfharness.daemon import OFFLOAD_READS

    for m in ("account.usage", "account.summary"):
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED and m not in auth.all_mutating() and m in OFFLOAD_READS, m
    d, srv = await _start(home)
    try:
        for m, prm in (("account.usage", {"account_key": "claude:machine", "days": 7}), ("account.summary", {})):
            run_n, proc_n, go_n = await _start_run(d)
            rr = await _in_run(go_n, _client_py(home, m, prm, steal_token=True))
            resp = json.loads(rr["out"].strip().splitlines()[-1])
            assert resp.get("error", {}).get("code") == -32003, (m, resp)
            proc_n.wait(5)
        r = await asyncio.to_thread(RpcClient(home.socket).call, "account.usage", {"account_key": "claude:machine", "days": 7})
        assert r["account_key"] == "claude:machine" and len(r["daily"]) == 7
    finally:
        await _stop(d, srv)


async def test_mcp_oauth_login_human_only(home):
    """Đăng nhập OAuth MCP tầng hub theo tài khoản (mcp_client/hub_login.py, §C.2): link authorize + URL chuyển hướng (code dùng một lần) →
    chỉ người, kể cả agent đọc trộm token người; không ∈ MANAGER_ALLOWED; start/code/cancel ∈ mutating (audit), status thì không."""
    from cfharness.mcp_client.hub_rpc import HUMAN_ONLY_LOGIN, MUTATING_LOGIN

    for m in HUMAN_ONLY_LOGIN:
        assert m in auth.HUMAN_ONLY and m not in auth.MANAGER_ALLOWED, m
    assert set(MUTATING_LOGIN) <= auth.all_mutating() and "mcp.login_status" not in auth.all_mutating()
    d, srv = await _start(home)
    try:
        for m, prm in (("mcp.login_start", {"name": "notion", "account": "default"}), ("mcp.login_status", {"login_id": "ml_000000000000"}),
                       ("mcp.login_code", {"login_id": "ml_000000000000", "code": "http://localhost:1/callback?code=X&state=Y"})):
            run_n, proc_n, go_n = await _start_run(d)
            rr = await _in_run(go_n, _client_py(home, m, prm, steal_token=True))
            resp = json.loads(rr["out"].strip().splitlines()[-1])
            assert resp.get("error", {}).get("code") == -32003, (m, resp)
            proc_n.wait(5)
        assert d.hub.hub_mcp_logins.list_open() == []
        with pytest.raises(RpcError) as ei:  # người gọi được (server chưa có → lỗi nghiệp vụ, không phải -32003)
            await asyncio.to_thread(RpcClient(home.socket).call, "mcp.login_start", {"name": "notion", "account": "default"})
        assert ei.value.code != -32003
    finally:
        await _stop(d, srv)
