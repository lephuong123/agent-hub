"""Chuyển đổi Office qua dịch vụ dùng chung (office/) — docs/dev-notes/office-convert.md.

Không gọi LibreOffice thật: `soffice` giả (script Python) ghi tệp kết quả / treo kèm tiến trình con (kiểm giết CẢ nhóm). Dịch vụ chạy
trên Unix socket tạm trong test (không sandbox-exec). Tool phía daemon (`officeself.call`) chạy với hub thật + run giả `running`.
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from cfharness import auth as _auth
from cfharness.errors import Blocked, Conflict, HubError
from cfharness.hub import Hub
from cfharness.office import client, protocol, server
from cfharness.office.tools import OfficeTools, resolve_source

FAKE_SOFFICE = r'''#!{py}
import os, sys, time, subprocess
a = sys.argv[1:]
mode = os.environ.get("FAKE_MODE") or open(os.path.join(os.path.dirname(__file__), "mode")).read().strip()
fmt = a[a.index("--convert-to") + 1].split(":")[0]
out = a[a.index("--outdir") + 1]
src = a[-1]
if mode == "hang":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    open(os.path.join(os.path.dirname(__file__), "child.pid"), "w").write(str(child.pid))
    time.sleep(60)
if mode == "fail":
    sys.exit(0)
data = open(src, "rb").read()
open(os.path.join(out, os.path.splitext(os.path.basename(src))[0] + "." + fmt), "wb").write(b"%CONV:" + fmt.encode() + b":" + data)
'''


@pytest.fixture
def fake_soffice(tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    exe = d / "soffice"
    exe.write_text(FAKE_SOFFICE.replace("{py}", sys.executable))
    exe.chmod(0o755)
    (d / "mode").write_text("ok")
    return exe


@pytest.fixture
def service(fake_soffice, tmp_path):
    sock = Path(tempfile.gettempdir()) / f"cfho-{os.getpid()}-{time.time_ns() % 10**8}.sock"
    conv = server.Converter(str(fake_soffice), tmp_path / "work", workers=2, timeout_s=2, sandbox=False)
    srv = server.bind(sock, conv, None)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield sock, fake_soffice.parent / "mode", srv
    srv.shutdown()
    srv.server_close()
    sock.unlink(missing_ok=True)


def test_protocol_formats_and_frames():
    assert protocol.check_formats("Báo cáo.DOCX", "PDF") == ("docx", "pdf")
    for name, to in (("a.docm", "pdf"), ("a.exe", "pdf"), ("a.docx", "exe"), ("a.pdf", "docx"), ("a.docx", "docx")):
        with pytest.raises(protocol.OfficeError):
            protocol.check_formats(name, to)
    a, b = socket.socketpair()
    with a, b:
        protocol.send_frame(a, {"op": "x"}, b"abc")
        h = protocol.recv_header(b)
        assert h == {"op": "x", "size": 3} and protocol.recv_body(b, h, 10) == b"abc"
        protocol.send_frame(a, {"op": "x"}, b"0123456789AB")
        with pytest.raises(protocol.OfficeError) as e:
            protocol.recv_body(b, protocol.recv_header(b), 10)
        assert e.value.code == "too_large"


def test_service_converts_and_cleans_up(service, tmp_path):
    sock, _mode, srv = service
    info = client.ping(sock)
    assert info["ok"] and info["workers"] == 2 and "pdf" in info["formats"]
    out, name = client.convert(sock, b"hello", "Báo cáo quý.docx", "pdf")
    assert out == b"%CONV:pdf:hello" and name == "Báo cáo quý.pdf"
    out, _ = client.convert(sock, b"a,b", "x.csv", "txt")
    assert out.startswith(b"%CONV:txt:")  # bộ lọc "txt:Text (encoded):UTF8" → đuôi txt
    assert list((tmp_path / "work" / "jobs").iterdir()) == []  # thư mục việc bị xoá
    with pytest.raises(protocol.OfficeError) as e:
        client.convert(sock, b"x", "a.docm", "pdf")
    assert e.value.code == "unsupported"


def test_service_no_output_is_failed(service):
    sock, mode, _ = service
    mode.write_text("fail")
    with pytest.raises(protocol.OfficeError) as e:
        client.convert(sock, b"x", "a.docx", "pdf")
    assert e.value.code == "failed"


def test_timeout_kills_whole_process_group(service, fake_soffice):
    """Bash hết giờ chỉ giết wrapper → soffice mồ côi treo mãi (lỗi gốc ở máy thật). Dịch vụ phải giết CẢ nhóm tiến trình."""
    sock, mode, _ = service
    mode.write_text("hang")
    t0 = time.monotonic()
    with pytest.raises(protocol.OfficeError) as e:
        client.convert(sock, b"x", "a.docx", "pdf")
    assert e.value.code == "timeout" and time.monotonic() - t0 < 20
    pid = int((fake_soffice.parent / "child.pid").read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("tiến trình con của soffice còn sống sau khi quá giờ")


def test_peer_uid_gate(service):
    sock, _mode, srv = service
    assert srv.uid_ok(os.getuid())
    srv.uids = {999999}
    assert srv.uid_ok(os.getuid())  # chính mình luôn được
    srv.uid_ok = lambda uid: False  # type: ignore[method-assign]
    with pytest.raises(protocol.OfficeError) as e:
        client.ping(sock)
    assert e.value.code == "denied"
    plain = server.OfficeServer.__new__(server.OfficeServer)
    plain.uids = None
    assert plain.uid_ok(501) and not plain.uid_ok(2)  # mặc định: tài khoản người (uid ≥ 500), không tài khoản hệ thống


def test_client_unavailable_has_hint(tmp_path):
    with pytest.raises(protocol.OfficeError) as e:
        client.ping(tmp_path / "none.sock")
    assert e.value.code == "unavailable" and "install-agent" in e.value.message


def test_seatbelt_profile_limits_writes_and_home(tmp_path):
    prof = server.seatbelt_profile(tmp_path / "job", tmp_path / "prof", str(tmp_path))
    assert "(deny file-write*)" in prof and "(deny network*)" in prof
    assert f'(deny file-read* (subpath "{os.path.realpath(tmp_path)}"))' in prof
    assert '(literal "/private/tmp")' in prof and "OSL_PIPE_" in prof
    with pytest.raises(protocol.OfficeError):
        server.seatbelt_profile(tmp_path / 'j"x', tmp_path / "prof", None)


# ------------------------------------------------------------------ tool phía daemon (officeself.call)
@pytest.fixture
def hub(hub_home):
    h = Hub(hub_home)
    h.agents.create({"id": "a1", "name": "A1", "model": "haiku"})
    yield h
    h.store.close()


def _running(hub, cwd: Path, rid="r1", **opts):
    hub.store.insert_run({"id": rid, "agent_id": "a1", "kind": "adhoc", "prompt": "x", "status": "queued",
                          "queued_at": "2026-12-01T00:00:00.000Z", "session_id": f"s_{rid}", "run_opts": opts})
    hub.store.update_run(rid, {"status": "running", "cwd": str(cwd)})
    return hub.store.get_run(rid)


def test_resolve_source_confined_to_cwd(hub, tmp_path):
    cwd = tmp_path / "ws"
    (cwd / "sub").mkdir(parents=True)
    (cwd / "sub" / "a.docx").write_bytes(b"x")
    (cwd / ".git").mkdir()
    (cwd / ".git" / "b.docx").write_bytes(b"x")
    outside = tmp_path / "secret.docx"
    outside.write_bytes(b"s")
    (cwd / "link.docx").symlink_to(outside)
    run = _running(hub, cwd)
    p, root = resolve_source(run, "sub/a.docx")
    assert p == Path(os.path.realpath(cwd)) / "sub" / "a.docx" and root == Path(os.path.realpath(cwd))
    assert resolve_source(run, str(Path(os.path.realpath(cwd)) / "sub" / "a.docx"))[0] == p
    for bad in ("../secret.docx", str(outside), "link.docx", ".git/b.docx", "nope.docx", ""):
        with pytest.raises((Blocked, HubError)):
            resolve_source(run, bad)


async def test_officeself_call_writes_next_to_source(hub, service, tmp_path):
    sock, _mode, _ = service
    hub.config.set("tools.office.socket", str(sock))
    cwd = tmp_path / "ws"
    cwd.mkdir()
    (cwd / "Tờ trình.docx").write_bytes(b"DOC")
    _running(hub, cwd)
    t = OfficeTools(hub)
    tok = _auth.CURRENT_CALLER.set(_auth.Caller(via="socket", pid=1, run_id="r1", agent_id="a1", evidence=["descendant_of_run_pid:1"]))
    try:
        r = await t.call({"run_id": "r1", "op": "office_convert", "args": {"path": "Tờ trình.docx"}})
        assert r["ok"] and r["output"] == "Tờ trình.pdf"
        assert (cwd / "Tờ trình.pdf").read_bytes() == b"%CONV:pdf:DOC"
        with pytest.raises(Conflict):
            await t.call({"run_id": "r1", "op": "office_convert", "args": {"path": "Tờ trình.docx"}})
        r = await t.call({"run_id": "r1", "op": "office_convert", "args": {"path": "Tờ trình.docx", "overwrite": True, "to": "pdf"}})
        assert r["ok"]
        assert not [x for x in os.listdir(cwd) if x.endswith(".part")]
    finally:
        _auth.CURRENT_CALLER.reset(tok)


async def test_officeself_call_refuses_other_run_and_read_only(hub, service, tmp_path):
    sock, _mode, _ = service
    hub.config.set("tools.office.socket", str(sock))
    cwd = tmp_path / "ws"
    cwd.mkdir()
    (cwd / "a.xlsx").write_bytes(b"X")
    _running(hub, cwd, "r1")
    _running(hub, cwd, "r2", read_only=True)
    t = OfficeTools(hub)
    tok = _auth.CURRENT_CALLER.set(_auth.Caller(via="socket", pid=1, run_id="r2", agent_id="a1", evidence=["x"]))
    try:
        with pytest.raises(Blocked):  # tiến trình của r2 gọi thay r1
            await t.call({"run_id": "r1", "op": "office_convert", "args": {"path": "a.xlsx"}})
        with pytest.raises(Blocked):  # run chỉ đọc
            await t.call({"run_id": "r2", "op": "office_convert", "args": {"path": "a.xlsx"}})
    finally:
        _auth.CURRENT_CALLER.reset(tok)
    hub.config.set("tools.office.socket", str(tmp_path / "none.sock"))
    with pytest.raises(HubError) as e:
        await t.call({"run_id": "r1", "op": "office_convert", "args": {"path": "a.xlsx"}})
    assert "unavailable" in str(e.value)
    hub.config.set("tools.office.enabled", False)
    with pytest.raises(Blocked):
        await t.call({"run_id": "r1", "op": "office_convert", "args": {"path": "a.xlsx"}})


def test_hub_self_tool_and_auth_wiring():
    from cfharness.mcp_server import hub_self
    from cfharness.mcp_server.rpc import MUTATING

    for role in ("worker", "lead"):
        assert "office_convert" in hub_self.ROLE_TOOLS[role]
    for role in ("reviewer", "knowledge", "learning", "manager"):
        assert "office_convert" not in hub_self.ROLE_TOOLS[role]
    assert "officeself.call" in MUTATING and "officeself.call" in _auth.AGENT_ALLOWED_MUTATING
    assert "officeself.call" not in _auth.HUMAN_ONLY


def test_guard_treats_office_convert_as_plain_write(tmp_path):
    from cfharness.guard.classifier import GuardContext, classify
    from cfharness.guard.policy import PolicyStore

    ps = PolicyStore(tmp_path / "hub", user_home=tmp_path / "home")
    ps.ensure()
    v = classify("mcp__hub-self__office_convert", {"path": "a.docx"}, GuardContext(tmp_path, ps.load()))
    assert v.verdict == "write" and not v.forbidden


def test_hub_self_routes_office_convert(monkeypatch):
    from cfharness.guard import hook
    from cfharness.mcp_server import hub_self

    seen = []
    monkeypatch.setattr(hook, "rpc_call", lambda sock, method, params, timeout: seen.append((method, params, timeout)) or {"ok": True})
    monkeypatch.setattr(hub_self, "_send", lambda msg: None)
    hub_self.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "office_convert", "arguments": {"path": "a.docx"}}},
                    "r1", "/x.sock", "worker")
    assert seen == [("officeself.call", {"run_id": "r1", "op": "office_convert", "args": {"path": "a.docx"}}, 240)]


def test_darwin_notes_and_static_block(monkeypatch):
    from cfharness import pdf_support
    from cfharness.guard.runtime import static_disallowed

    monkeypatch.setattr(sys, "platform", "darwin")
    assert "office_convert" in (pdf_support.tools_note({"tools": {"poppler_path": None}}) or "")
    pats = static_disallowed({"static_disallowed_tools": ["Bash(mkfs:*)"]})
    assert "Bash(soffice:*)" in pats and "Bash(mkfs:*)" in pats
    assert "Bash(soffice:*)" not in static_disallowed({"static_disallowed_tools": [], "block_soffice": False})
    monkeypatch.setattr(sys, "platform", "linux")
    assert protocol.system_note() is None and "Bash(soffice:*)" not in static_disallowed({})


def test_office_cli_is_human_only():
    from cfharness.guard.classifier import HUB_HUMAN_ONLY_CLI

    assert HUB_HUMAN_ONLY_CLI["office"] is None


def test_install_agent_plist_runs_in_gui_session():
    from cfharness.office.cli import plist_for

    p = plist_for("cchcadmin,hubadmin")
    assert p["LimitLoadToSessionType"] == "Aqua" and p["ProgramArguments"][-2:] == ["--allow-users", "cchcadmin,hubadmin"]
    assert p["ProgramArguments"][1:5] == ["-m", "cfharness", "office", "serve"]


_ = asyncio  # pytest-asyncio auto mode


def test_client_reads_denial_even_when_server_closed_before_request():
    """Server từ chối ngay khi kết nối rồi đóng TRƯỚC khi client gửi xong → gửi lỗi BrokenPipe; client vẫn phải báo `denied`
    (trước đây `ping` ném BrokenPipeError — test_peer_uid_gate chập chờn trên CI)."""
    import socket as _s
    import threading

    path = Path(tempfile.gettempdir()) / f"cfhd-{os.getpid()}-{time.time_ns() % 10**8}.sock"  # AF_UNIX: đường dẫn ngắn
    lst = _s.socket(_s.AF_UNIX, _s.SOCK_STREAM)
    lst.bind(str(path))
    lst.listen(1)
    closed = threading.Event()

    def serve():
        c, _ = lst.accept()
        protocol.send_frame(c, {"ok": False, "code": "denied", "message": "không được phép"})
        c.close()
        closed.set()

    threading.Thread(target=serve, daemon=True).start()
    s = client._connect(path, 5.0)
    with s:
        assert closed.wait(5)
        with pytest.raises(protocol.OfficeError) as e:
            client._exchange(s, {"v": 1, "op": "convert", "name": "a.docx", "to": "pdf"}, b"x" * (4 << 20), 0)
    assert e.value.code == "denied"
    lst.close()
    path.unlink(missing_ok=True)
