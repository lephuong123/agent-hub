"""Điều phối viên (M7 MGR-CORE) — `hub.manager`: chỉ định, hội thoại liên tục theo kênh, nhịp heartbeat, tool hub-self.

- **Chỉ định**: `hub_state.manager = {agent_id, set_at, by, channel, history:[…]}` — chỉ người (`manager.set` ∈ HUMAN_ONLY +
  `auth.require_human` ở tầng service). Lưu trong hub.db (agent không ghi được) chứ không ở config.yaml.
- **Hội thoại** (`manager_conversations`, `manager_messages`, migration v13): mỗi tin người → một run `kind=manager` của agent
  manager, `--resume` cùng session của conversation (claude tự autocompact khi ngữ cảnh gần đầy); sau `manager.rotate_after_turns`
  lượt, run lỗi, session quá đắt/lớn (`rotate_reason`: chi phí luỹ kế, tick/lịch trên session lớn, session lớn nghỉ lâu) → session
  mới, mang theo vài tin gần nhất. Tick chạy trong hội thoại riêng kênh `heartbeat`, lịch trong hội thoại đích — cùng luật xoay. cwd cố định `agents/<id>/workspaces/conv-<id>` (resume cần cùng cwd).
- **Nhịp**: listener bus gom sự kiện đáng xử lý (task blocked/done, circuit open, run lỗi lặp, run do manager khởi chạy xong,
  digest) + vòng nền (`manager.check_s`) thêm approval chờ người > N phút; tick khi có sự kiện đã chờ `event_debounce_s`, hoặc
  định kỳ `tick_interval_s` CHỈ khi có việc (task do manager giao chưa xong, approval chờ, sự kiện). Không tick khi ESTOP, agent
  pause/archive, hoặc đang có run manager (khoá chống chồng — sự kiện giữ lại cho tick sau).
- **Tool hub-self `manager`** → `self_call` (RPC `managerself.call`): ràng run_id ↔ người gọi, op ∈ MANAGER_TOOLS, kiểm quyền
  (`permissions.py`), thực hiện qua `Daemon.call_as(manager_caller)` (daemon kiểm lại MANAGER_ALLOWED + trường cấm, bọc audit
  actor `manager:<agent>`), sửa cấu hình agent qua `Ledger.apply` (actor `manager:<agent>` = thay đổi tự động, rollback được).
  Mọi thao tác ghi → event `manager.action{tool, target, summary, audit_id, ok, error?}`.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..trace import traced
from .. import auth as _auth
from ..errors import Blocked, Conflict, HubError, NotFound
from ..events import TERMINAL_RUN_EVENTS, HubEvent, iso, make_event
from ..store import now_iso
from .. import task_report
from . import prompts
from .permissions import ManagerPermissions, task_spec
from .turn_errors import fail_class_of

if TYPE_CHECKING:
    from ..daemon import Daemon
    from ..hub import Hub

log = logging.getLogger("cfharness.manager")

HEARTBEAT_CHANNEL = "heartbeat"
IMAGE_MAX_BYTES = 5 * 1024 * 1024
IMAGE_MAX_COUNT = 4
# Phím tắt của NGƯỜI trong hội thoại (tin `manager.chat` = HUMAN_ONLY): trả lời câu hỏi đang mở / duyệt approval mà không cần lệnh CLI
_APPROVE_RE = re.compile(r"^\s*[!/]?\s*(?:cfharness\s+|agent-hub\s+)?(approve|allow|duyệt|duyet|cho\s*phép|deny|reject|từ\s*chối|tu\s*choi)"  # rename:keep
                         r"\s+(ap_[0-9a-f]{6,})\b\s*(.*)$", re.I | re.S)
_ANSWER_RE = re.compile(r"^\s*[!/]?\s*(?:cfharness\s+)?(?:answer|trả\s*lời)\s+(q_[0-9a-f]{6,})\s+([\d,\s]+)\s*$", re.I)
_KEYS_RE = re.compile(r"^\s*\d(\s*[, ]\s*\d)*\s*\.?\s*$")
_YES = {"ok", "oke", "okay", "okee", "yes", "y", "có", "co", "đồng ý", "dong y", "duyệt", "duyet", "duyệt đi", "approve", "cho phép", "cho phep",
        "được", "duoc", "ừ", "uh", "làm đi", "ok làm đi", "approve tiếp đi", "duyệt tiếp đi", "đồng ý đi", "cho phép đi"}
_NO = {"không", "khong", "no", "n", "deny", "từ chối", "tu choi", "thôi", "thoi", "đừng", "dung", "không cho", "khong cho"}
# duyệt KHÔNG kèm mã: chỉ khi CẢ tin là một câu duyệt ngắn (không bắt "duyệt giúp t kế hoạch này")
VOICE_MODES = ("dictation", "conversation")  # tin đến từ giọng nói (web): đọc chép rồi người tự gửi / chế độ hội thoại giọng nói
_APPROVE_ONLY = {"duyệt", "duyet", "duyệt đi", "duyet di", "duyệt tiếp", "duyệt tiếp đi", "duyệt luôn", "ok duyệt", "ok duyệt đi", "approve",
                 "approve đi", "approve tiếp", "approve tiếp đi", "approve it", "cho phép", "cho phep", "cho phép đi", "cho phép tiếp đi"}
_IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"))


def _image_ext(data: bytes) -> str | None:
    for magic, ext in _IMAGE_MAGIC:
        if data.startswith(magic):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def decode_images(images: Any) -> list[tuple[str, bytes]]:
    """`[{name, data_b64}]` → `[(ext, bytes)]`. Định dạng theo magic bytes (không tin tên/đuôi người gửi); sai → HubError, không ghi gì."""
    if not images:
        return []
    if not isinstance(images, list):
        raise HubError("'images' phải là danh sách")
    if len(images) > IMAGE_MAX_COUNT:
        raise HubError(f"tối đa {IMAGE_MAX_COUNT} ảnh mỗi tin")
    out = []
    for i, im in enumerate(images, 1):
        raw = im.get("data_b64") if isinstance(im, dict) else None
        if not isinstance(raw, str) or len(raw) > IMAGE_MAX_BYTES * 4 // 3 + 8:
            raise HubError(f"ảnh #{i}: thiếu dữ liệu hoặc quá {IMAGE_MAX_BYTES // 1024 // 1024} MB")
        try:
            data = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError):
            raise HubError(f"ảnh #{i}: base64 không hợp lệ") from None
        ext = _image_ext(data)
        if ext is None or len(data) > IMAGE_MAX_BYTES:
            raise HubError(f"ảnh #{i}: chỉ nhận PNG/JPEG/GIF/WebP ≤ {IMAGE_MAX_BYTES // 1024 // 1024} MB")
        out.append((ext, data))
    return out
FILE_MAX_BYTES = 10 * 1024 * 1024  # trần CỨNG tệp đính kèm (văn bản/tài liệu) (kênh có thể đặt trần nhỏ hơn, vd notify.telegram.document_max_bytes)
FILE_MAX_COUNT = 4
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def safe_file_name(name: Any, default: str = "file.txt") -> str:
    """Tên tệp do người/kênh gửi → tên an toàn (không thư mục, không `..`, ASCII, ≤ 60 ký tự)."""
    import unicodedata

    base = re.split(r"[\\/]", str(name or ""))[-1].replace("đ", "d").replace("Đ", "D")
    base = "".join(c for c in unicodedata.normalize("NFKD", base) if not unicodedata.combining(c))  # "ghi chú" → "ghi chu"
    s = _SAFE_NAME.sub("_", base).strip("._-")[:60].strip("._-")
    return s or default


def decode_files(files: Any, max_bytes: int = FILE_MAX_BYTES) -> list[tuple[str, bytes]]:
    """`[{name, data_b64}]` → `[(tên an toàn, bytes)]`. Nhận tệp VĂN BẢN (UTF-8, không byte NUL) hoặc TÀI LIỆU PDF/Office nhận diện
    theo nội dung (`doc_extract.doc_ext`; tên an toàn giữ đúng đuôi chuẩn). Sai → HubError, không ghi gì."""
    from .doc_extract import doc_ext

    if not files:
        return []
    if not isinstance(files, list):
        raise HubError("'files' phải là danh sách")
    if len(files) > FILE_MAX_COUNT:
        raise HubError(f"tối đa {FILE_MAX_COUNT} tệp mỗi tin")
    cap = min(int(max_bytes), FILE_MAX_BYTES)
    out = []
    for i, fl in enumerate(files, 1):
        raw = fl.get("data_b64") if isinstance(fl, dict) else None
        if not isinstance(raw, str) or len(raw) > cap * 4 // 3 + 8:
            raise HubError(f"tệp #{i}: thiếu dữ liệu hoặc quá {cap // 1024} KB")
        try:
            data = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError):
            raise HubError(f"tệp #{i}: base64 không hợp lệ") from None
        if len(data) > cap:
            raise HubError(f"tệp #{i}: quá {cap // 1024} KB")
        ext = doc_ext(str(fl.get("name") or ""), data)
        if ext:
            safe = safe_file_name(fl.get("name"), "file" + ext)
            if not safe.lower().endswith(ext):
                safe += ext
            out.append((safe, data))
            continue
        if not is_text_bytes(data):
            raise HubError(f"tệp #{i}: chỉ nhận tệp văn bản (UTF-8) hoặc PDF/Excel/Word/PowerPoint")
        out.append((safe_file_name(fl.get("name")), data))
    return out


QUEUED_WAIT_S = 5.0  # `chat` vừa chờ khoá hội thoại: chờ run của tin trước rời `queued` tối đa ngần này giây rồi steer


def write_attachment_files(d: Path, docs: list[tuple[str, bytes]], *, pdf_opts: dict[str, Any] | None = None
                           ) -> tuple[list[str], dict[str, list[str]], dict[str, dict[str, Any]]]:
    """Tệp người gửi → `d/doc-<thời điểm>-<ngẫu nhiên>-<tên an toàn>` (0600, O_EXCL). Tài liệu trích được → thêm bản đọc được
    cạnh bản gốc: Office (xlsx/docx/pptx) `<tên>.<n>-<sheet>.csv` / `<tên>.txt`; PDF `<tên>.txt` (chữ theo trang) + phần
    `<tên>.p001-050.pdf`… khi dài (tiến trình con có hạn giờ — `doc_extract.extract_isolated`). Không đụng DB (chạy được trong thread).
    Các PDF của MỘT tin trích SONG SONG, mỗi cái cùng hạn giờ cứng `pdf_opts.timeout_s` → cả tin tốn tối đa ~`timeout_s` (≤ 50 s,
    dưới hạn 60 s của RPC web), không phải 4 × hạn giờ như khi trích lần lượt.
    Trả (đường dẫn bản gốc tương đối theo cwd, {bản gốc tài liệu: [bản trích]} — PDF/Office luôn có khoá, danh sách rỗng = không trích
    được, {bản gốc PDF: info} — tổng trang + phạm vi bản chữ/phần đã phủ, `doc_extract.pdf_assemble`)."""
    import shutil
    import tempfile
    from concurrent.futures import ThreadPoolExecutor

    from .doc_extract import PDF_PARTS_MAX_BYTES, doc_ext, extract, extract_isolated

    d.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out: list[str] = []
    extracted: dict[str, list[str]] = {}
    pdf_info: dict[str, dict[str, Any]] = {}
    pdfs: list[tuple[str, str, bytes]] = []

    def write(name: str, data: bytes | Path) -> str:
        fd = os.open(d / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        if isinstance(data, Path):  # phần PDF tiến trình con đã ghi vào thư mục tạm (cùng ổ đĩa) → chuyển chỗ, không nạp vào bộ nhớ
            os.close(fd)
            os.replace(data, d / name)
            os.chmod(d / name, 0o600)
            return f"attachments/{name}"
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return f"attachments/{name}"

    for safe, data in docs:
        name = f"doc-{stamp}-{secrets.token_hex(3)}-{safe}"
        rel = write(name, data)
        out.append(rel)
        ext = doc_ext(safe, data)
        if ext == ".pdf":
            pdfs.append((rel, name, data))
        elif ext:
            extracted[rel] = [write(name + suffix, body) for suffix, body in extract(ext, data)]
    if pdfs:
        # trần dung lượng các phần tách là của CẢ TIN, chia đều cho các PDF (4 PDF → mỗi cái ≤ 12 MB phần)
        opts = dict(pdf_opts or {}, parts_max_bytes=PDF_PARTS_MAX_BYTES // len(pdfs))
        works: list[Path] = []
        try:
            for _ in pdfs:  # mỗi PDF một thư mục tạm riêng cạnh bản gốc (cùng ổ đĩa → chuyển phần bằng os.replace)
                works.append(Path(tempfile.mkdtemp(prefix=".pdf-work-", dir=d)))
            with ThreadPoolExecutor(max_workers=len(pdfs), thread_name_prefix="pdf-extract") as pool:
                results = list(pool.map(lambda job: extract_isolated(job[0][2], opts, work_dir=job[1]), zip(pdfs, works)))
            for (rel, name, _), (copies, info) in zip(pdfs, results):
                saved: list[str] = []
                for suffix, body in copies:
                    try:
                        saved.append(write(name + suffix, body))
                    except OSError:
                        log.warning("không lưu được bản trích PDF %s", suffix, exc_info=True)
                extracted[rel] = saved
                pdf_info[rel] = info
        finally:
            for w in works:
                shutil.rmtree(w, ignore_errors=True)
    return out, extracted, pdf_info


def is_text_bytes(data: bytes) -> bool:
    """Tệp văn bản = UTF-8 hợp lệ, không byte NUL."""
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


LIVE = ("queued", "running", "waiting_human")
MSG_MAX = 20000  # tin hội thoại lưu DB (manager_messages)
TEXT_MAX = MSG_MAX  # chữ trả lời trong event `manager.reply` (kênh chia tin/gửi tệp .md); cắt → payload `truncated: true` để kênh báo


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def _trunc(v: Any, n: int = 600) -> Any:
    if isinstance(v, str):
        return v if len(v) <= n else v[:n] + f"… (+{len(v) - n} chars)"
    if isinstance(v, dict):
        return {k: _trunc(x, n) for k, x in v.items()}
    if isinstance(v, list):
        return [_trunc(x, n) for x in v[:60]]
    return v


class ManagerService:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self.perms = ManagerPermissions(hub)
        self.daemon: "Daemon | None" = None  # gắn ở manager/rpc.register_rpc (call_as)
        self.pending: list[dict[str, Any]] = []
        self._pending_keys: set[str] = set()
        self._first_pending: float | None = None
        self._reported_approvals: set[str] = set()
        self._fail_times: dict[str, list[float]] = {}
        self._tick_lock = asyncio.Lock()
        # khoá mỗi hội thoại cho `chat` (giữ thứ tự tin khi trích PDF lâu): [khoá, số lượt đang giữ/chờ] — hết lượt thì xoá
        self._conv_locks: dict[str, list[Any]] = {}
        self._task: asyncio.Task | None = None
        self._run_keys: dict[str, str] = {}
        from .workstreams import Workstreams

        self.ws = Workstreams(self)
        hub.bus.add_listener(self._on_event)
        from .direct import DirectService

        self.direct = DirectService(self)  # lệnh trực tiếp `@agent` / `@team` (manager/direct.py)
        from .turn_errors import TurnRetry

        self.retry = TurnRetry(self)  # lượt chat hỏng vì hạn mức/đăng nhập/mạng → tự chạy lại một lần (plan-reply-ux D1)

    # ------------------------------------------------------------------ cấu hình
    def _slack_reply_mode(self) -> str:
        """`notify.slack.mention_reply`: "full" (mặc định) | "result" (tag trong kênh → chỉ kết quả, ngắn). Lỗi đọc → "full"."""
        try:
            return str(self.hub.config.get("notify.slack.mention_reply") or "full")
        except Exception:  # best-effort: lỗi đọc → "full"
            return "full"

    def cfg(self, key: str, default: Any = None) -> Any:
        try:
            v = self.hub.config.get(f"manager.{key}")
        except KeyError:
            return default
        return default if v is None else v

    @property
    def conn(self):
        return self.hub.store.conn

    # ------------------------------------------------------------------ chỉ định (HUMAN_ONLY)
    def state(self) -> dict[str, Any]:
        return dict(self.hub.store.state_get("manager") or {})

    def agent_id(self) -> str | None:
        return self.state().get("agent_id") or None

    def is_manager(self, agent_id: str | None) -> bool:
        return bool(agent_id) and agent_id == self.agent_id()

    # ---- MGR-3: run nào được vai trò manager (do hội thoại/tick tạo, hoặc tiếp nối nội bộ của chúng)
    ISSUED_KEY = "manager_issued_runs"

    def mark_issued(self, run_id: str, conversation_id: str | None) -> None:
        st = dict(self.hub.store.state_get(self.ISSUED_KEY) or {})
        st[run_id] = conversation_id
        if len(st) > 2000:
            st = dict(list(st.items())[-2000:])
        self.hub.store.state_set(self.ISSUED_KEY, st)

    NOTIFY_KEY = "manager_notify_msgs"  # id tin notify → {notify_kind, task_id} (plan-reply-ux C6) — không cần cột mới
    NOTIFY_MARKS_MAX = 2000

    def mark_notify(self, mid: Any, notify_kind: str, task_id: Any = None) -> None:
        """Nhớ loại + task của MỘT tin `notify` (báo cáo hub tự gửi, notify_owner của điều phối viên) → `manager.history` trả kèm
        `notify_kind`/`task_id` → web vẽ pill trạng thái + "Mở việc" ở đầu tin (`hub_state.manager_notify_msgs`, ≤ NOTIFY_MARKS_MAX tin
        gần nhất; tin cũ hơn chỉ còn chữ). Chỉ id task dạng `t_…` (khác → bỏ)."""
        if not mid:
            return
        tid = str(task_id) if isinstance(task_id, str) and task_id.startswith("t_") and len(task_id) <= 66 else None
        st = dict(self.hub.store.state_get(self.NOTIFY_KEY) or {})
        st[str(int(mid))] = {"notify_kind": str(notify_kind or "info")[:32], **({"task_id": tid} if tid else {})}
        if len(st) > self.NOTIFY_MARKS_MAX:
            st = dict(list(st.items())[-self.NOTIFY_MARKS_MAX:])
        self.hub.store.state_set(self.NOTIFY_KEY, st)

    def is_issued(self, run_id: str | None) -> bool:
        return bool(run_id) and run_id in (self.hub.store.state_get(self.ISSUED_KEY) or {})

    def run_key(self, run_id: str, *, create: bool = True) -> str | None:
        """R2-3: khoá của tiêu đề tin thật cho MỘT run manager — ngẫu nhiên 128 bit, chỉ ở RAM, đăng ký che theo giá trị (DB/event/
        raw log/RPC/web/MCP chỉ thấy `***`). Prompt lưu DB chỉ có `prompts.KEY_PLACEHOLDER`; `_prepare_spec` thay lúc spawn."""
        k = self._run_keys.get(run_id)
        if k is None and create:
            from ..redact import register_secret_values

            k = secrets.token_hex(16)
            register_secret_values(k)
            self._run_keys[run_id] = k
            if len(self._run_keys) > 500:
                self._run_keys.pop(next(iter(self._run_keys)))
        return k

    def render_prompt(self, run_id: str, prompt: str) -> str:
        return prompt.replace(prompts.KEY_PLACEHOLDER, self.run_key(run_id) or "") if prompts.KEY_PLACEHOLDER in prompt else prompt

    def agent_target_block(self, method: str, p: dict[str, Any]) -> str | None:
        """MGR-3: người gọi KHÔNG phải người (agent/thiếu token) không được điều khiển run/agent điều phối viên (continue/resume/steer/
        stop/start, giao task cho manager). Chỉ người hoặc chính cơ chế hội thoại/tick của hub."""
        mids = self.perms.manager_ids()
        if not mids:
            return None
        if method in ("run.continue", "run.resume", "run.steer", "run.stop", "run.takeover", "mcp.cancel_task"):
            ref = p.get("id") or p.get("run_id") or p.get("ref")
            run = self.hub.store.find_run(str(ref)) if ref else None
            if run is None and ref:
                r = self.conn.execute("SELECT agent_id FROM runs WHERE session_id=? LIMIT 1", (str(ref),)).fetchone()
                aid = r[0] if r else (str(ref) if str(ref) in mids else None)
            else:
                aid = (run or {}).get("agent_id")
            if aid in mids:
                return "run của điều phối viên chỉ người (hoặc hội thoại/nhịp của hub) được tiếp tục/điều khiển"
        if method in ("run.start", "mcp.run", "mcp.agent_run") and str(p.get("agent") or p.get("agent_id") or "") in mids:
            return "chỉ người được khởi chạy run cho điều phối viên (dùng manager.chat)"
        if method in ("task.create", "mcp.team_run"):
            t = task_spec(p)
            if str(t.get("assignee") or "") in mids:
                return "không giao task cho điều phối viên"
        return None

    def set(self, agent_id: str | None, *, by: str = "user", channel: str = "cli") -> dict[str, Any]:
        _auth.require_human("chỉ định điều phối viên")  # cổng tầng service (ngoài HUMAN_ONLY ở RPC)
        st = self.state()
        prev = st.get("agent_id")
        if agent_id:
            row = self.hub.agents.get_row(agent_id)  # NotFound nếu không có / đã archive
            if row.get("archived_at"):
                raise HubError(f"agent '{agent_id}' đã bị xoá mềm")
            why = self.perms.manager_config_problem(row)  # MGR-8: chỉ agent có tool/quyền trong khung điều phối viên
            if why:
                raise Blocked(f"không chỉ định được '{agent_id}' làm điều phối viên: {why}", data={"reason": "manager_config"})
        hist = [x for x in (st.get("history") or []) if x]
        if agent_id and agent_id not in hist:
            hist.append(agent_id)
        st.pop("key", None)
        st.update({"agent_id": agent_id or None, "set_at": now_iso(), "by": by, "channel": channel, "history": hist[-20:]})
        self.hub.store.state_set("manager", st)
        self.hub.publish(make_event("manager.designated", agent_id or prev, {"agent_id": agent_id or None, "previous": prev, "by": by, "channel": channel}))
        return self.get()

    def capabilities_info(self) -> dict[str, Any]:
        """§9: khung quyền hiện hành + cấu hình agent manager có vừa khung không (cho `cfharness manager capabilities show`)."""
        from .permissions import CAP_PROFILES, fmt_tools

        caps = self.perms.capabilities()
        try:
            raw = self.hub.config.get("manager.capabilities")
        except KeyError:
            raw = None
        aid = self.agent_id()
        row = self.hub.store.get_agent(aid) if aid else None
        return {"config": raw, "effective": {**caps, "tools": fmt_tools(caps["tools"]).split("/") if caps["tools"] else []},
                "profiles": CAP_PROFILES, "manager": aid,
                "manager_tools": ((row or {}).get("tool_policy") or {}).get("tools") if row else None,
                "problem": self.perms.manager_config_problem(row) if row else None}

    def get(self) -> dict[str, Any]:
        tk = self.hub.store.state_get("manager_tick") or {}
        aid = self.agent_id()
        active = self._active_runs(aid) if aid else []
        return {
            "agent_id": aid,
            "conversations": self.conversations(None, limit=50),
            "last_tick": tk.get("last_tick"),
            "next_tick": self._next_tick(tk) if aid and self.cfg("heartbeat", True) else None,
            "tick": {"heartbeat": bool(self.cfg("heartbeat", True)), "interval_s": float(self.cfg("tick_interval_s", 1800)),
                     "pending_events": len(self.pending), "last_tick_run_id": tk.get("last_run_id"), "last_reason": tk.get("last_reason"),
                     "last_skip": tk.get("last_skip"), "running": any((r.get("run_opts") or {}).get("manager_kind") == "tick" for r in active)},
            "designated_at": self.state().get("set_at"),
        }

    # ------------------------------------------------------------------ hội thoại
    def _conv_row(self, cid: str) -> dict[str, Any]:
        r = self.conn.execute("SELECT * FROM manager_conversations WHERE id=?", (cid,)).fetchone()
        if r is None:
            raise NotFound(f"không có hội thoại '{cid}'")
        return dict(r)

    def _live_by_conv(self) -> dict[str, dict[str, Any]]:
        """Hội thoại → run điều phối viên còn sống (queued/running/waiting_human) — để web biết tab nào "đang chạy"."""
        out: dict[str, dict[str, Any]] = {}
        for r in self._active_runs(self.agent_id()):
            cid = (r.get("run_opts") or {}).get("manager_conversation")
            if cid and cid not in out:
                out[cid] = {"id": r.get("id"), "status": r.get("status")}
        return out

    def _conv_out(self, c: dict[str, Any], live: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        if live is None:
            live = self._live_by_conv()
        n = self.conn.execute("SELECT COUNT(*) FROM manager_messages WHERE conversation_id=?", (c["id"],)).fetchone()[0]
        unread = 0
        upto = int(c.get("read_upto") or 0)
        if c["channel"] != HEARTBEAT_CHANNEL:
            unread = int(self.conn.execute("SELECT COUNT(*) FROM manager_messages WHERE conversation_id=? AND id>? AND role IN ('manager','notify')",
                                           (c["id"], upto)).fetchone()[0])
        return {"id": c["id"], "channel": c["channel"], "agent_id": c["agent_id"], "session_id": c.get("session_id"), "turns": c.get("turns"),
                "title": c.get("title"), "messages": int(n), "last_run_id": c.get("last_run_id"), "created_at": c["created_at"], "updated_at": c["updated_at"],
                "workstream_id": c.get("workstream_id"), "unread": unread, "archived_at": c.get("archived_at"),
                "running": live.get(c["id"])}

    def conversations(self, channel: str | None = None, *, limit: int = 100, all_managers: bool = False, workstream: str | None = None,
                      lobby: bool = False, archived: bool = False) -> list[dict[str, Any]]:
        """Hội thoại (mới → cũ). `workstream` = chỉ hội thoại của luồng đó (id/mã); `lobby` = chỉ hội thoại SẢNH (không gắn luồng,
        không tính nhịp); `archived` = hội thoại đã lưu trữ thay vì đang mở."""
        sql = "SELECT * FROM manager_conversations WHERE " + ("archived_at IS NOT NULL" if archived else "archived_at IS NULL")
        args: list[Any] = []
        if not all_managers:  # MGR-11: mặc định chỉ hội thoại của điều phối viên HIỆN TẠI (web/Telegram không mở nhầm hội thoại cũ)
            sql += " AND agent_id=?"
            args.append(self.agent_id() or "")
        if channel:
            sql += " AND channel=?"
            args.append(channel)
        if workstream:
            sql += " AND workstream_id=?"
            args.append(self.ws.row(workstream)["id"])
        elif lobby:
            sql += " AND workstream_id IS NULL AND channel != ?"
            args.append(HEARTBEAT_CHANNEL)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        args.append(int(limit))
        live = self._live_by_conv()
        return [self._conv_out(dict(r), live) for r in self.conn.execute(sql, args)]

    def archive(self, cid: str, *, on: bool = True) -> dict[str, Any]:
        """Lưu trữ (xoá mềm) / khôi phục một hội thoại: chỉ đặt/xoá `archived_at`. Tin nhắn, run, audit giữ nguyên; hội thoại đã lưu trữ
        biến khỏi danh sách và không được "dùng lại gần nhất" (Telegram/CLI mở cuộc mới). Hội thoại đang có run chạy → Conflict.
        Nhắn thẳng vào hội thoại đã lưu trữ (`manager.chat{conversation_id}`) tự khôi phục nó. Chỉ người (HUMAN_ONLY + cổng service)."""
        _auth.require_human("lưu trữ hội thoại điều phối viên")
        c = self._conv_row(str(cid))
        from ..studio.permissions import conv_block

        conv_block(self.hub, c, "lưu trữ")
        if on:
            if c.get("archived_at"):
                return self._conv_out(c)
            busy = self._active_runs(c["agent_id"], c["id"])
            if busy:
                raise Conflict(f"hội thoại {c['id']} đang có run chạy ({busy[0]['id']}) — chờ xong hoặc dừng run rồi lưu trữ")
            self.conn.execute("UPDATE manager_conversations SET archived_at=? WHERE id=?", (now_iso(), c["id"]))
        elif c.get("archived_at"):
            self.conn.execute("UPDATE manager_conversations SET archived_at=NULL WHERE id=?", (c["id"],))
        return self._conv_out(self._conv_row(c["id"]))

    def history(self, cid: str, limit: int = 100) -> list[dict[str, Any]]:
        self._conv_row(cid)
        rows = self.conn.execute("SELECT * FROM (SELECT * FROM manager_messages WHERE conversation_id=? ORDER BY id DESC LIMIT ?) ORDER BY id",
                                 (cid, int(limit))).fetchall()
        has_notify = any(r["role"] == "notify" for r in rows)
        marks = self.direct.message_marks() if has_notify else {}
        nmarks = (self.hub.store.state_get(self.NOTIFY_KEY) or {}) if has_notify else {}
        pend = self.retry.get(cid) or {}
        out = []
        for r in rows:
            row = {"id": r["id"], "role": r["role"], "text": r["text"], "run_id": r["run_id"], "ts": r["ts"]}
            if r["role"] == "manager":  # F1: tin lỗi tạm thời (chữ hub `fail_text`) → web vẽ nút Tài khoản / Thử lại ngay
                fc = fail_class_of(r["text"])
                if fc:
                    row["fail_class"] = fc
                    if pend.get("run_id") and pend.get("run_id") == r["run_id"]:
                        row["retry"] = True
            mk = (marks.get(str(r["id"])) or nmarks.get(str(r["id"]))) if r["role"] == "notify" else None
            if mk:  # lệnh trực tiếp @agent/@team (manager/direct.py) hoặc notify gắn task (mark_notify): notify_kind + đích, không cần cột mới
                row.update({k: v for k, v in mk.items() if v is not None})
            out.append(row)
        return out

    def message_get(self, mid: Any) -> dict[str, Any]:
        """MỘT tin của hội thoại (B2 plan-reply-ux: "Xem đầy đủ" tin dài trên web) → `{id, conversation_id, role, text, run_id, ts}`.
        Chỉ đọc — chạy trên luồng đọc (`daemon.OFFLOAD_READS`). Id không phải số nguyên dương / không có → NotFound."""
        try:
            n = int(str(mid).removeprefix("m"))
        except (TypeError, ValueError):
            raise NotFound(f"không có tin '{mid}'") from None
        if n <= 0:
            raise NotFound(f"không có tin '{mid}'")
        r = self.conn.execute("SELECT id, conversation_id, role, text, run_id, ts FROM manager_messages WHERE id=?", (n,)).fetchone()
        if r is None:
            raise NotFound(f"không có tin '{mid}'")
        self._conv_row(r["conversation_id"])  # cùng kiểm như manager.history
        return dict(r)

    def _new_conv(self, channel: str, agent_id: str, title: str | None, *, workstream_id: str | None = None) -> dict[str, Any]:
        cid = "mc_" + secrets.token_hex(5)
        now = now_iso()
        from ..studio.permissions import creator_principal

        self.conn.execute("INSERT INTO manager_conversations (id, channel, agent_id, title, created_at, updated_at, workstream_id, created_by) "
                          "VALUES (?,?,?,?,?,?,?,?)",
                          (cid, channel, agent_id, (title or "")[:80] or None, now, now, workstream_id, creator_principal(self.hub)))
        self.ws.touch(workstream_id)
        return self._conv_row(cid)

    def update_conversation(self, cid: str, *, title: Any = None, workstream: Any = None, archived: bool | None = None,
                            read: bool = False, by: str = "user") -> dict[str, Any]:
        """Người sửa hội thoại: đổi tên, gắn/bỏ luồng (`workstream` = id/mã, "" = về sảnh), lưu trữ/mở lại, đánh dấu đã đọc."""
        c = self._conv_row(cid)
        if title is not None or workstream is not None or archived is not None:
            from ..studio.permissions import conv_block

            conv_block(self.hub, c, "sửa")
        if title is not None:
            t = " ".join(str(title).split())[:80]
            if not t:
                raise HubError("tên hội thoại không được rỗng")
            self.conn.execute("UPDATE manager_conversations SET title=? WHERE id=?", (t, cid))
        if workstream is not None:
            self.ws.attach_conversation(cid, workstream or None, by=by)
        if archived is not None:
            if archived and c["channel"] == HEARTBEAT_CHANNEL:
                raise HubError("không lưu trữ hội thoại nhịp tự động")
            if archived and self._active_runs(c["agent_id"], cid):
                raise Conflict("hội thoại đang có lượt chạy — đợi xong rồi lưu trữ")
            self.conn.execute("UPDATE manager_conversations SET archived_at=? WHERE id=?", (now_iso() if archived else None, cid))
        if read:
            self.mark_read(cid)
        return self._conv_out(self._conv_row(cid))

    def mark_read(self, cid: str) -> None:
        last = self.conn.execute("SELECT MAX(id) FROM manager_messages WHERE conversation_id=?", (cid,)).fetchone()[0]
        if last:
            self.conn.execute("UPDATE manager_conversations SET read_upto=? WHERE id=? AND COALESCE(read_upto, 0) < ?", (int(last), cid, int(last)))

    def _add_msg(self, cid: str, role: str, text: str, run_id: str | None) -> int:
        """Ghi một tin vào hội thoại; trả id hàng (`message_id` trong `manager.reply` / `manager.message` — web dùng làm id mục dòng thời
        gian: bản tới qua SSE và bản đọc lại sau khi tải lại trang là MỘT mục, cùng chữ)."""
        cur = self.conn.execute("INSERT INTO manager_messages (conversation_id, role, text, run_id, ts) VALUES (?,?,?,?,?)",
                                (cid, role, text[:MSG_MAX], run_id, now_iso()))
        self.conn.execute("UPDATE manager_conversations SET updated_at=? WHERE id=?", (now_iso(), cid))
        try:  # v17: chỉ mục hội thoại (session_search.py) — đã che secret trước khi vào FTS
            from ..session_search import indexer_for

            indexer_for(self.hub.store).index_manager_row(int(cur.lastrowid))
        except Exception:  # pragma: no cover - lỗi chỉ mục không chặn hội thoại
            log.exception("không chỉ mục được tin điều phối viên")
        return int(cur.lastrowid or 0)

    def _user_msg(self, conv: dict[str, Any], text: str, run_id: str, aid: str) -> int:
        """Tin người: lưu + `manager.message` (web: tab/khung khác đang mở hội thoại thấy tin ngay, không phải tải lại ảnh chụp). Trả id tin."""
        mid = self._add_msg(conv["id"], "user", text, run_id)
        self.hub.publish(make_event("manager.message", aid, {"conversation_id": conv["id"], "run_id": run_id, "message_id": mid, "role": "user",
                                                             "text": text[:MSG_MAX], "channel": conv.get("channel")}, run_id=run_id))
        return mid

    def _save_images(self, agent_id: str, cid: str, imgs: list[tuple[str, bytes]]) -> list[str]:
        """Ảnh người gửi → `<cwd hội thoại>/attachments/` (0600, tên do hub đặt). Trả đường dẫn tương đối theo cwd."""
        d = Path(self._conv_cwd(agent_id, cid)) / "attachments"
        d.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        out = []
        for i, (ext, data) in enumerate(imgs, 1):
            name = f"img-{stamp}-{secrets.token_hex(3)}-{i}.{ext}"
            fd = os.open(d / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            out.append(f"attachments/{name}")
        return out

    async def _save_files_async(self, agent_id: str, cid: str, docs: list[tuple[str, bytes]]
                                ) -> tuple[list[str], dict[str, list[str]], dict[str, dict[str, Any]]]:
        """Ghi tệp + trích bản đọc được trong THREAD: trích PDF (tiến trình con song song, tới `attachments.pdf.timeout_s`) có thể mất vài giây —
        không được chặn event loop của daemon. Thư mục + cấu hình lấy trên loop (DB chỉ dùng ở loop)."""
        from .doc_extract import pdf_options

        d = Path(self._conv_cwd(agent_id, cid)) / "attachments"
        return await asyncio.to_thread(write_attachment_files, d, docs, pdf_opts=pdf_options(self.hub.config))

    def _conv_cwd(self, agent_id: str, cid: str) -> str:
        home = Path(self.hub.agents.get_row(agent_id)["home_path"])
        d = home / "workspaces" / f"conv-{cid}"
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    def _active_runs(self, agent_id: str | None, cid: str | None = None) -> list[dict[str, Any]]:
        if not agent_id:
            return []
        # `+kind`: không cho SQLite chọn `runs_kind_queued` (v36) — index đó duyệt MỌI run manager cũ; phải đi `runs_agent_status`.
        rows = self.conn.execute(f"SELECT id FROM runs WHERE agent_id=? AND +kind='manager' AND status IN ({','.join('?' * len(LIVE))})",
                                 (agent_id, *LIVE)).fetchall()
        out = [self.hub.store.get_run(r[0]) or {} for r in rows]
        if cid:
            out = [r for r in out if (r.get("run_opts") or {}).get("manager_conversation") == cid]
        return out

    def session_stats(self, session_id: str) -> dict[str, Any]:
        """Độ lớn session để quyết xoay: chi phí luỹ kế (`sessions.cumulative_cost_usd`), ngữ cảnh ƯỚC LƯỢNG (token vào trung bình
        mỗi lượt API của run gần nhất = (input + cache_read + cache_creation) / num_turns — `usage` của `result` là tổng các lượt),
        số giây từ lúc run gần nhất của session kết thúc (cache prompt còn nóng hay không)."""
        s = self.hub.store.get_session(session_id) or {}
        out: dict[str, Any] = {"cost": float(s.get("cumulative_cost_usd") or 0), "ctx_tokens": None, "idle_s": None}
        r = self.conn.execute("SELECT usage, num_turns, ended_at FROM runs WHERE session_id=? AND ended_at IS NOT NULL ORDER BY ended_at DESC LIMIT 1",
                              (session_id,)).fetchone()
        if r is None:
            return out
        try:
            u = json.loads(r[0]) if isinstance(r[0], str) else (r[0] or {})
            tok = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            out["ctx_tokens"] = tok // max(1, int(r[1] or 1)) if tok else None
        except (ValueError, TypeError, AttributeError):
            pass
        ended = _parse(r[2])
        if ended:
            if ended.tzinfo is None:
                ended = ended.replace(tzinfo=timezone.utc)
            out["idle_s"] = max(0.0, (datetime.now(timezone.utc) - ended).total_seconds())
        return out

    def rotate_reason(self, conv: dict[str, Any], kind: str) -> str | None:
        """Lý do bỏ `--resume` session hiện tại của hội thoại (→ session mới mang theo `carry_over`), None = resume tiếp.

        Mỗi resume nạp lại TOÀN BỘ lịch sử session; hết cache prompt thì trả giá ghi cache cho cả khối → tick NO_ACTION tốn $0.25–0.65,
        lịch chết `budget_exceeded` trong 1 lượt. Luật (theo thứ tự):
        1. `turns`: session đã ≥ `manager.rotate_after_turns` lượt.
        2. `cost`: chi phí luỹ kế session ≥ `manager.rotate_session_cost_usd` (session dài = mỗi lượt đắt).
        3. `background_large`: lượt nền (tick / lịch) mà ngữ cảnh ước lượng ≥ `manager.rotate_context_tokens` — lượt nền có trần
           ngân sách nhỏ, không bao giờ để nó trả tiền nạp lại session lớn.
        4. `idle_large`: nghỉ ≥ `manager.rotate_idle_s` (cache prompt đã nguội) VÀ ngữ cảnh ≥ `manager.rotate_context_tokens`.
        Giá trị 0/null của một ngưỡng = tắt luật đó."""
        sid = conv.get("session_id")
        if not sid:
            return None
        n = int(self.cfg("rotate_after_turns", 80) or 0)
        if n and int(conv.get("session_turns") or 0) >= n:
            return "turns"
        st = self.session_stats(str(sid))
        cap = float(self.cfg("rotate_session_cost_usd", 3.0) or 0)
        if cap and st["cost"] >= cap:
            return "cost"
        big_tok = int(self.cfg("rotate_context_tokens", 40000) or 0)
        large = bool(big_tok) and st["ctx_tokens"] is not None and st["ctx_tokens"] >= big_tok
        if large and kind in ("tick", "schedule"):
            return "background_large"
        idle = float(self.cfg("rotate_idle_s", 3600) or 0)
        if large and idle and st["idle_s"] is not None and st["idle_s"] >= idle:
            return "idle_large"
        return None

    def _submit(self, conv: dict[str, Any], prompt: str, *, kind: str, budget: float | None,
                extra_opts: dict[str, Any] | None = None) -> dict[str, Any]:
        aid = conv["agent_id"]
        why = self.perms.manager_config_problem(self.hub.agents.get_row(aid))  # MGR-8: cấu hình bị nới sau khi chỉ định → không chạy
        if why:
            raise Blocked(f"điều phối viên '{aid}' có cấu hình vượt khung (`cfharness manager capabilities show`): {why}", data={"reason": "manager_config"})
        resume = conv.get("session_id")
        carry = ""
        rotated = self.rotate_reason(conv, kind) if resume else None
        if rotated:
            log.info("điều phối viên: hội thoại %s sang session mới (%s, lượt %s)", conv["id"], rotated, kind)
            try:  # graph memory (PR write): trích MỘT lần phần hội thoại chưa trích trước khi bỏ session cũ
                self.hub.learning.graph_extract.on_session_rotated(aid, resume, conv.get("last_run_id"), conv["id"])
            except Exception:  # pragma: no cover - không chặn lượt điều phối viên
                log.exception("xếp trích xuất graph khi xoay session lỗi")
            resume = None
        if resume and not self.hub.store.get_session(resume):
            resume = None
        if not resume and int(conv.get("turns") or 0) > 0:
            carry = prompts.carry_over(self.history(conv["id"], limit=6))
        if not resume:  # session mới: luồng → STATE.md + task mở; sảnh (hội thoại người) → danh sách luồng đang mở
            wid = conv.get("workstream_id")
            try:
                if wid:
                    carry = self.ws.context_block(str(wid), prompts.KEY_PLACEHOLDER) + carry
                elif conv["channel"] != HEARTBEAT_CHANNEL:
                    carry = self.ws.lobby_block(prompts.KEY_PLACEHOLDER) + carry
            except Exception:  # pragma: no cover - ngữ cảnh luồng không được chặn lượt điều phối viên
                log.exception("không dựng được ngữ cảnh luồng cho hội thoại %s", conv["id"])
        opts = {"hub_self": "manager", "manager_conversation": conv["id"], "manager_kind": kind, **(extra_opts or {})}
        from ..studio.permissions import actor_for_submit

        pa = actor_for_submit(self.hub, conv, kind, extra_opts)  # Studio (portal): người mà lượt này làm THAY — quyền = giao vai trò
        if pa is not None:
            opts["portal_actor"] = pa
        if conv.get("workstream_id"):
            opts["manager_workstream"] = conv["workstream_id"]
        if rotated:
            opts["manager_rotated"] = rotated
        run = self.hub.runs.submit(aid, carry + prompt, cwd=self._conv_cwd(aid, conv["id"]), budget_usd=budget, kind="manager",
                                   resume_session_id=resume, resume_reason="manager_conversation" if resume else None, run_opts=opts,
                                   manager_issue=True)
        st = 0 if not resume else int(conv.get("session_turns") or 0)
        self.conn.execute("UPDATE manager_conversations SET session_id=?, last_run_id=?, session_turns=?, updated_at=? WHERE id=?",
                          (run["session_id"], run["id"], st, now_iso(), conv["id"]))
        return run

    async def chat(self, channel: str, text: str, *, conversation_id: str | None = None, reuse_latest: bool = False,
                   images: list[dict[str, Any]] | None = None, files: list[dict[str, Any]] | None = None,
                   workstream: str | None = None, voice: str | None = None, direct_new: bool = False) -> dict[str, Any]:
        aid = self.agent_id()
        voice = voice if voice in VOICE_MODES else None
        if not aid:
            raise Conflict("chưa có điều phối viên — chỉ định bằng `cfharness manager set <agent>`")
        text = str(text or "").strip()
        channel = str(channel or "cli")
        imgs = decode_images(images)  # kiểm TRƯỚC mọi ghi (định dạng theo magic bytes, kích thước, số lượng)
        docs = decode_files(files)  # tệp văn bản UTF-8 hoặc PDF/Office (nhận theo nội dung), ≤ FILE_MAX_BYTES, tên do hub làm sạch
        if not text and (imgs or docs):
            text = "(xem ảnh đính kèm)" if imgs and not docs else "(xem tệp đính kèm)"
        if not text:
            raise HubError("thiếu 'text'")
        if channel == HEARTBEAT_CHANNEL:
            raise HubError("kênh 'heartbeat' dành cho nhịp tự động")
        text, mention, target = self._direct_target(text, voice, bool(imgs or docs))  # lỗi đích → TRƯỚC mọi ghi
        conv = None
        switched_from = None
        ws_id = self.ws.row(workstream)["id"] if workstream else None  # hội thoại MỚI tạo trong luồng này (web: "＋" trong luồng)
        from ..studio.permissions import conv_block, creator_principal

        if conversation_id:
            conv = self._conv_row(conversation_id)
            conv_block(self.hub, conv, "nhắn tiếp", chat=True)  # Studio: hội thoại của người khác → chỉ người tạo / quản trị
            if conv["channel"] != channel:
                raise Conflict(f"hội thoại {conversation_id} thuộc kênh '{conv['channel']}', không phải '{channel}'")
            if conv["agent_id"] != aid:
                # MGR-11: đã đổi điều phối viên → chuyển sang hội thoại của manager mới trên cùng kênh (UI dùng conversation_id trả về)
                switched_from, conv, reuse_latest = conversation_id, None, True
            elif conv.get("archived_at"):  # người nhắn tiếp vào hội thoại đã lưu trữ → khôi phục (không mất tin của người)
                self.conn.execute("UPDATE manager_conversations SET archived_at=NULL WHERE id=?", (conv["id"],))
                conv["archived_at"] = None
        if conv is None and reuse_latest:
            sql = "SELECT id FROM manager_conversations WHERE channel=? AND agent_id=? AND archived_at IS NULL"
            args: list[Any] = [channel, aid]
            if ws_id:
                sql += " AND workstream_id=?"
                args.append(ws_id)
            me = creator_principal(self.hub)
            if me:  # Studio: mỗi người "dùng lại gần nhất" hội thoại của CHÍNH mình (kênh web dùng chung)
                sql += " AND created_by=?"
                args.append(me)
            r = self.conn.execute(sql + " ORDER BY updated_at DESC LIMIT 1", args).fetchone()
            conv = self._conv_row(r[0]) if r else None
        created = conv is None
        if conv is None:
            conv = self._new_conv(channel, aid, text.splitlines()[0], workstream_id=ws_id)
        self.ws.touch(conv.get("workstream_id"))
        # Khoá theo hội thoại từ lúc lưu tệp tới lúc ghi tin + submit/steer: tin có PDF chờ trích (tới `attachments.pdf.timeout_s`) mà
        # tin sau của CÙNG hội thoại chạy trước thì tin PDF bị steer vào run của tin sau → thứ tự tin của người bị đảo.
        cid = conv["id"]
        ent = self._conv_locks.get(cid)
        if ent is None:
            ent = self._conv_locks[cid] = [asyncio.Lock(), 0]
        ent[1] += 1  # số lượt đang giữ/chờ khoá: về 0 → bỏ khoá khỏi dict (không phình theo số hội thoại suốt đời daemon)
        lock: asyncio.Lock = ent[0]
        waited = lock.locked()
        try:
            async with lock:
                if target is not None and mention is not None:
                    return await self._direct_turn(channel, text, conv, target, mention, direct_new=direct_new, created=created,
                                                   switched_from=switched_from)
                return await self._chat_turn(channel, text, aid, conv, imgs, docs, voice=voice, switched_from=switched_from, waited=waited)
        finally:
            ent[1] -= 1
            if ent[1] <= 0 and self._conv_locks.get(cid) is ent:
                del self._conv_locks[cid]

    def _direct_target(self, text: str, voice: str | None, has_files: bool) -> tuple[str, Any, Any]:
        """Tin bắt đầu bằng `@agent`/`@team` (manager/direct.py) → (chữ, Mention, (loại, hàng)) — hoặc (chữ, None, None) = chat thường.
        Không phân tích khi tắt (`manager.direct.enabled`) hay giọng nói chế độ hội thoại (nhận dạng có thể nghe nhầm, người không xem lại
        chữ trước khi gửi). `\\@…` = gửi nguyên văn cho điều phối viên (bỏ `\\`). Đích là điều phối viên → bỏ token, chat thường."""
        from .direct import is_escaped, parse, unescape

        if voice == "conversation" or not self.direct.enabled():
            return text, None, None
        if is_escaped(text):
            return unescape(text), None, None
        m = parse(text)
        if m is None:
            return text, None, None
        if has_files:
            raise HubError("lệnh trực tiếp chưa nhận tệp đính kèm — gửi tệp cho điều phối viên (bỏ @) hoặc gửi lệnh @ không kèm tệp")
        kind, row = self.direct.resolve(m)
        if kind == "manager":
            if not m.text:
                raise HubError("thiếu 'text'")
            return m.text, None, None
        return text, m, (kind, row)

    async def _direct_turn(self, channel: str, text: str, conv: dict[str, Any], target: tuple[str, dict[str, Any]], mention: Any, *,
                           direct_new: bool, created: bool, switched_from: str | None) -> dict[str, Any]:
        """Lệnh trực tiếp: KHÔNG submit run điều phối viên, không phụ thuộc điều phối viên đang bận. Lỗi khi giao (ESTOP, đóng băng, agent
        bận…) với hội thoại vừa tạo cho tin này → bỏ hội thoại rỗng đó."""
        try:
            res = await self.direct.dispatch(channel, conv, target[0], target[1], mention, raw=text, new_session=direct_new)
        except Exception:
            if created:
                try:
                    self.conn.execute("DELETE FROM manager_conversations WHERE id=? AND NOT EXISTS "
                                      "(SELECT 1 FROM manager_messages WHERE conversation_id=?)", (conv["id"], conv["id"]))
                except Exception:  # best-effort: hội thoại rỗng còn lại chỉ là một dòng trống trong danh sách
                    log.debug("không bỏ được hội thoại rỗng %s", conv["id"], exc_info=True)
            raise
        self.ws.touch(conv.get("workstream_id"))
        self.mark_read(conv["id"])
        out = {"conversation_id": conv["id"], "run_id": res.get("run_id"), "direct": res, "workstream_id": conv.get("workstream_id")}
        if switched_from:
            out["switched_from"] = switched_from
        return out

    async def _chat_turn(self, channel: str, text: str, aid: str, conv: dict[str, Any], imgs: list[tuple[str, bytes]],
                         docs: list[tuple[str, bytes]], *, voice: str | None, switched_from: str | None,
                         waited: bool = False) -> dict[str, Any]:
        """Phần sau khi đã chọn hội thoại của `chat` (chạy dưới khoá hội thoại). Đọc lại hàng hội thoại: chờ khoá thì tin trước có thể
        đã đổi session_id/turns."""
        conv = self._conv_row(conv["id"])
        saved_imgs = self._save_images(aid, conv["id"], imgs) if imgs else []
        saved_docs, extracted, pdf_info = await self._save_files_async(aid, conv["id"], docs) if docs else ([], {}, {})
        files = saved_imgs + saved_docs
        pdf_render = True
        if any(f.lower().endswith(".pdf") for f in saved_docs):
            from ..pdf_support import pdf_render_available

            pdf_render = await asyncio.to_thread(pdf_render_available, self.hub.config)  # dò pdftoppm (cache; hết hạn → chạy `-v`) ngoài event loop
        attach = ((prompts.images_note(saved_imgs) if saved_imgs else "")  # ghi chú đính kèm — giữ cho lượt chạy lại (turn_errors.ATTACH_OPT)
                  + (prompts.files_note(saved_docs, extracted, pdf_render=pdf_render, pdf_info=pdf_info) if saved_docs else ""))
        prompt_text = text + attach
        if saved_imgs:
            text = f"{text}\n📎 {len(saved_imgs)} ảnh: " + ", ".join(f.rsplit("/", 1)[-1] for f in saved_imgs)
        if saved_docs:
            text = f"{text}\n📎 {len(saved_docs)} tệp: " + ", ".join(f.rsplit("/", 1)[-1] for f in saved_docs)
        ro = prompts.result_only(channel, self._slack_reply_mode())
        _w = self.ws.maybe(conv.get("workstream_id")) if conv.get("workstream_id") else None
        wsl = self.ws.label(_w) if _w else None
        busy = self._active_runs(aid, conv["id"])
        if waited:  # vừa chờ tin trước (vd trích PDF) submit run → run đó còn `queued` một chút: chờ nó chạy để steer, không báo bận
            for _ in range(int(QUEUED_WAIT_S / 0.05)):
                if not busy or busy[0]["status"] != "queued":
                    break
                await asyncio.sleep(0.05)
                busy = self._active_runs(aid, conv["id"])
        if busy and busy[0]["status"] != "running":
            r = busy[0]
            raise Conflict(f"điều phối viên đang xử lý tin trước của hội thoại này (run {r['id']}, {r['status']}) — thử lại sau")
        note = await self._owner_shortcut(channel, conv, text, voice=bool(voice)) if not files else None
        if note:
            prompt_text = f"{prompt_text}\n\n{note}"
        try:  # lệnh trực tiếp người đã giao trong hội thoại này kể từ lượt trước (manager/direct.py §4.4)
            dnote = self.direct.pending_note(conv["id"])
        except Exception:  # best-effort: khối báo không được chặn lượt chat
            log.exception("không dựng được khối lệnh trực tiếp cho hội thoại %s", conv["id"])
            dnote = ""
        if dnote:
            prompt_text = f"{prompt_text}\n\n{dnote}"
        if voice:
            prompt_text = f"{prompt_text}\n\n{prompts.voice_note(voice)}"
        if busy:
            # run của hội thoại đang chạy → gửi tin vào run đó (steer) thay vì chồng run thứ hai cùng session
            from ..steer import steer

            r = busy[0]
            from ..studio.permissions import note_steer

            note_steer(self.hub, r["id"])  # Studio: người nhắn thêm vào run đang chạy → thêm vào tập người mà run làm thay
            try:
                res = await steer(self.hub, r["id"], self.render_prompt(r["id"], prompts.chat_prompt(channel, conv["id"], prompt_text, result_only=ro, workstream=wsl)), by="user", channel=channel)
            except Conflict:
                raise Conflict(f"điều phối viên đang kết thúc lượt trả lời trước (run {r['id']}) — gửi lại sau giây lát") from None
            mid = self._user_msg(conv, text, r["id"], aid)
            if attach:
                self.retry.note_steer_attach(mid, attach)  # run hỏng sau đó → lượt chạy lại vẫn thấy ảnh/tệp của tin này
            self.mark_read(conv["id"])
            return {"conversation_id": conv["id"], "run_id": r["id"], "steered": True, "seq": (res or {}).get("seq"),
                    "workstream_id": conv.get("workstream_id")}
        from .turn_errors import ATTACH_OPT

        run = self._submit(conv, prompts.chat_prompt(channel, conv["id"], prompt_text, result_only=ro, workstream=wsl), kind="chat",
                           budget=self.cfg("chat_budget_usd"), extra_opts={ATTACH_OPT: attach} if attach else None)
        self.retry.clear(conv["id"], "newer_message")  # người gửi tin mới → không chạy lại câu hỏi cũ đang chờ (D1)
        self._user_msg(conv, text, run["id"], aid)
        self.mark_read(conv["id"])
        self.conn.execute("UPDATE manager_conversations SET turns=turns+1 WHERE id=?", (conv["id"],))
        out = {"conversation_id": conv["id"], "run_id": run["id"], "session_id": run["session_id"], "resumed": bool(run.get("resumed_from_session")),
               "workstream_id": conv.get("workstream_id")}
        if switched_from:
            out["switched_from"] = switched_from
        return out

    # ------------------------------------------------------------------ phím tắt của người trong chat
    async def _owner_shortcut(self, channel: str, conv: dict[str, Any], text: str, *, voice: bool = False) -> str | None:
        """Tin NGƯỜI là câu trả lời ngắn cho câu hỏi đang mở của hội thoại ("1", "ok", "không", nhãn phương án) hoặc lệnh duyệt
        (`approve ap_…`, `duyệt`) → hub làm NGAY với quyền người, trả ghi chú (chữ của HUB) gắn vào lượt chat. Không khớp → None.

        `voice` (tin đọc bằng giọng nói, web): nhận dạng giọng nói có thể nghe nhầm ("ok", "duyệt" lọt vào câu khác) → KHÔNG BAO GIỜ
        duyệt approval hay chốt câu hỏi xin phép (`action`) bằng phím tắt; chỉ trả câu hỏi thường. Tin giống lệnh duyệt → ghi chú
        bảo điều phối viên hỏi lại bằng nút (`docs/dev-notes/voice.md`)."""
        low = " ".join(text.lower().split()).rstrip(".!")
        try:
            if voice:
                return await self._voice_shortcut(channel, conv, text, low)
            m = _APPROVE_RE.match(text)
            if m:
                return await self._decide_approval(m.group(2), m.group(1).lower(), m.group(3).strip(), channel)
            m = _ANSWER_RE.match(text)
            if m:
                keys = [k for k in re.split(r"[,\s]+", m.group(2)) if k]
                return await self.hub.questions.answer_in_chat(m.group(1), keys, channel=channel)
            if len(low) > 40:
                return None
            qs = [q for q in self.hub.questions.list("open", limit=50) if q.get("conversation_id") == conv["id"]]
            if len(qs) == 1:
                keys = self._keys_for(qs[0], low)
                if keys:
                    return await self.hub.questions.answer_in_chat(qs[0]["id"], keys, channel=channel)
            if not qs and low in _APPROVE_ONLY:
                pend = self.hub.approvals.list("pending", limit=10)
                if len(pend) == 1:
                    return await self._decide_approval(pend[0]["id"], "approve", "", channel)
                if len(pend) > 1:
                    return ("[hub] Người muốn duyệt nhưng có " + str(len(pend)) + " yêu cầu đang chờ: " + ", ".join(a["id"] for a in pend)
                            + ". Hỏi người cái nào bằng ask_owner_permission (kind approve_action) cho từng yêu cầu.")
        except HubError as e:
            return f"[hub] Không xử lý được lệnh của người: {e.message}"
        return None

    async def _voice_shortcut(self, channel: str, conv: dict[str, Any], text: str, low: str) -> str | None:
        approve_like = bool(_APPROVE_RE.match(text) or _ANSWER_RE.match(text)) or low in _APPROVE_ONLY
        if len(low) <= 40 and not approve_like:
            qs = [q for q in self.hub.questions.list("open", limit=50) if q.get("conversation_id") == conv["id"]]
            if len(qs) == 1 and not qs[0].get("action"):
                keys = self._keys_for(qs[0], low)
                if keys:
                    return await self.hub.questions.answer_in_chat(qs[0]["id"], keys, channel=channel)
            if len(qs) == 1 and qs[0].get("action") and (low in _YES or low in _NO or _KEYS_RE.match(low)):
                approve_like = True
        if approve_like:
            return ("[hub] The owner said this BY VOICE and it looks like an approval/permission answer. The hub never approves or answers "
                    "permission requests from speech (it may be misheard). Do not treat it as approval: if the owner really wants to allow "
                    "something, use ask_owner_permission (or point to the pending approval) so they confirm with a button.")
        return None

    @staticmethod
    def _keys_for(q: dict[str, Any], low: str) -> list[str]:
        opts = q.get("options") or []
        if _KEYS_RE.match(low):
            keys = [k for k in re.split(r"[,\s.]+", low) if k]
            return keys if all(any(o["key"] == k for o in opts) for k in keys) else []
        for o in opts:
            if low == o["label"].lower():
                return [o["key"]]
        if q.get("action") or len(opts) == 2:  # câu hỏi có/không (xin phép: 1 = Cho phép, 2 = Từ chối)
            if low in _YES:
                return [opts[0]["key"]] if opts else []
            if low in _NO and len(opts) >= 2:
                return [opts[1]["key"]]
        return []

    async def _decide_approval(self, approval_id: str, verb: str, note: str, channel: str) -> str:
        ap = self.hub.approvals.get(approval_id)
        allow = not any(verb.startswith(w) for w in ("deny", "reject", "từ", "tu"))
        if ap["status"] not in ("open", "waiting_human"):
            return f"[hub] Approval {ap['id']} đã {ap['status']} trước đó — không đổi."
        if self.daemon is None:
            raise HubError("cần daemon để duyệt")
        params = {"id": ap["id"], "by": "user", "channel": channel, "_audit": {"channel": channel, "actor": "user"}}
        if note:
            params["note"] = note[:300]
        resp = await self.daemon.call_as(_auth.Caller(via="internal"), "approval.approve" if allow else "approval.deny", params)
        if "error" in resp:
            return f"[hub] Duyệt {ap['id']} lỗi: {resp['error'].get('message')}"
        return (f"[hub] Người đã {'CHO PHÉP' if allow else 'TỪ CHỐI'} approval {ap['id']} ({ap['agent_id']}: {ap['tool_name']}). "
                + ("Run của agent tự chạy tiếp; theo dõi tới khi xong." if allow else "Không thử lại thao tác đó."))

    # ------------------------------------------------------------------ hội thoại gốc của việc đã giao
    def remember_origin(self, kind: str, item_id: Any, conv_id: Any) -> None:
        """Task/run điều phối viên giao trong hội thoại của NGƯỜI `conv_id` → nhớ (`manager_tracked.task_conv|run_conv`, trần 200) để
        kết quả báo về đúng hội thoại đó (Slack: đúng thread người đã tag), không phải "cuộc hoạt động gần nhất"."""
        if not item_id or not conv_id:
            return
        if kind == "task":  # v24: cột trên task là nguồn chính (không trần); bản đồ hub_state giữ cho run + tương thích
            self.conn.execute("UPDATE tasks SET manager_conversation_id=? WHERE id=?", (str(conv_id), str(item_id)))
        key = "task_conv" if kind == "task" else "run_conv"
        tr = dict(self.hub.store.state_get("manager_tracked") or {})
        m = {k: v for k, v in dict(tr.get(key) or {}).items() if k != str(item_id)}
        m[str(item_id)] = str(conv_id)
        tr[key] = dict(list(m.items())[-200:])
        self.hub.store.state_set("manager_tracked", tr)

    def origin_conversation(self, *, task_id: Any = None, run_id: Any = None) -> str | None:
        """Hội thoại người đã giao task (đi ngược `origin_task_id` — task con do lead tách) hoặc run. Không biết → None."""
        tr = self.hub.store.state_get("manager_tracked") or {}
        if run_id:
            c = (tr.get("run_conv") or {}).get(str(run_id))
            if c:
                return str(c)
        tc = tr.get("task_conv") or {}
        tid, seen = (str(task_id) if task_id else None), set()
        while tid and tid not in seen and len(seen) < 8:
            r = self.conn.execute("SELECT manager_conversation_id, origin_task_id FROM tasks WHERE id=?", (tid,)).fetchone()
            if r and r[0]:
                return str(r[0])
            if tc.get(tid):
                return str(tc[tid])
            seen.add(tid)
            tid = str(r[1]) if r and r[1] else None
        return None

    def fallback_conversation(self, wid: Any = None, *, channel: str | None = None) -> dict[str, Any] | None:
        """Đích DỰ PHÒNG khi không biết chắc hội thoại nhận tin (notify_owner/câu hỏi của lượt nhịp, trả lời câu hỏi mà hội thoại gốc đã
        mất, lịch không còn hội thoại chỉ định) — KHÔNG BAO GIỜ đoán chéo luồng: `wid` là luồng còn tồn tại → hội thoại người cập nhật gần
        nhất TRONG luồng đó; không luồng (hoặc luồng đã xoá) → hội thoại người gần nhất ở Sảnh (`workstream_id IS NULL`). Có `channel` →
        ưu tiên kênh đó trong cùng phạm vi. Không có → None (không tạo mới)."""
        aid = self.agent_id()
        if not aid:
            return None
        w = str(wid) if wid and self.ws.maybe(wid) else None
        scope = "workstream_id=?" if w else "workstream_id IS NULL"
        base = (f"SELECT id FROM manager_conversations WHERE agent_id=? AND channel != ? AND archived_at IS NULL AND {scope}")
        args: list[Any] = [aid, HEARTBEAT_CHANNEL] + ([w] if w else [])
        for extra, xargs in (((" AND channel=?", [channel]),) if channel else ()) + (("", []),):
            r = self.conn.execute(base + extra + " ORDER BY updated_at DESC LIMIT 1", (*args, *xargs)).fetchone()
            if r:
                return self._conv_row(r[0])
        return None

    # ------------------------------------------------------------------ kết thúc run → manager.reply
    def _on_event(self, ev: HubEvent) -> None:
        try:
            if ev.type in TERMINAL_RUN_EVENTS and ev.source == "hub" and ev.run_id:
                run = self.hub.store.get_run(ev.run_id) or {}
                if (run.get("run_opts") or {}).get("manager_conversation") and ev.type != "run.waiting_human" and self.is_issued(run["id"]):
                    self._finish_run(run)
                    return
            if ev.type == "agent.purged" and ev.agent_id:  # MGR-12: dọn trạng thái manager gắn theo id
                self.perms.forget_agent(ev.agent_id)
            self.retry.on_event(ev)
            self._collect(ev)
        except Exception:  # pragma: no cover — listener không được làm hỏng bus
            log.exception("manager listener lỗi với %s", ev.type)

    def _finish_run(self, run: dict[str, Any]) -> None:
        opts = run.get("run_opts") or {}
        cid = opts["manager_conversation"]
        try:
            conv = self._conv_row(cid)
        except NotFound:
            return
        outcome = run.get("outcome") or run.get("status")
        ok = outcome == "completed"
        kind = opts.get("manager_kind") or "chat"
        fail: dict[str, Any] = {}
        if ok:
            text = str(run.get("summary") or "").strip() or "(không có nội dung)"
            if kind != "tick":  # A5: trả lời cuối quá dài → đoạn đầu + toàn văn thành tài liệu reports/ (không cắt giữa khối mã)
                short = self.long_to_doc(cid, text, limit=self.reply_limit(conv["channel"]), label="Trả lời đầy đủ",
                                         title_default="Trả lời của điều phối viên", data_label=run.get("data_label"))
                text = short[0] if short else text
        else:
            from ..chat.base import OUTCOME_VI
            from .turn_errors import classify, fail_text

            cls = classify(run, auth_block=getattr(self.hub.runs, "auth_block", None))
            if cls:  # D1: lỗi tạm thời (hạn mức/đăng nhập/mạng) → chữ tiếng Việt + giữ câu hỏi chờ để tự chạy lại một lần
                retry_at = self.retry.retry_at(run, cls)
                held = self.retry.hold(run, conv, cls, retry_at) if self.retry.should_hold(run, conv, cls) else None
                text = fail_text(cls, retry_at=retry_at, will_retry=held is not None,
                                 network_delay_s=float(self.retry.cfg("network_delay_s", 60)))
                fail = {"fail_class": cls, "will_retry": held is not None,
                        **({"retry_at": retry_at.astimezone(timezone.utc).isoformat()} if retry_at else {})}
            else:
                # chữ hub cho người (P1-10): không ghép run id (đã có ở payload `run_id`); giữ tiền tố `chatview.FAIL_PREFIX`
                text = (f"(Điều phối viên không trả lời được: {OUTCOME_VI.get(str(outcome), str(outcome))}"
                        + (f" — {str(run.get('error'))[:300]}" if run.get("error") else "") + ")")
        mid = self._add_msg(cid, "manager", text, run["id"])
        sess = run.get("session_id") if ok or outcome == "cancelled" else None  # lỗi → session mới lần sau (mang theo tóm tắt)
        self.conn.execute("UPDATE manager_conversations SET session_id=?, session_turns=session_turns+1, last_run_id=?, updated_at=? WHERE id=?",
                          (sess, run["id"], now_iso(), cid))
        if ok:
            # manager đã nhìn trạng thái khi soạn câu trả lời → bỏ sự kiện "xong" xảy ra trước đó (không tốn một tick chỉ để NO_ACTION)
            end = str(run.get("ended_at") or now_iso())
            keep = [e for e in self.pending if not (e["kind"] in ("task_done", "run_done") and str(e["ts"]) <= end)]
            if len(keep) != len(self.pending):
                self.pending = keep
                if not keep:
                    self._first_pending = None
        self.hub.publish(make_event("manager.reply", run["agent_id"], {"conversation_id": cid, "run_id": run["id"], "text": text[:TEXT_MAX],
                                                                       "message_id": mid,
                                                                       **({"truncated": True} if len(text) > TEXT_MAX else {}),
                                                                       "channel": conv["channel"], "kind": "tick" if kind == "tick" else "reply", "ok": ok,
                                                                       "outcome": outcome, **fail,
                                                                       **({"schedule_id": opts["schedule_id"]} if kind == "schedule" and opts.get("schedule_id") else {})},
                                   run_id=run["id"]))
        if kind == "tick":
            tk = dict(self.hub.store.state_get("manager_tick") or {})
            tk.update({"last_result": text[:300], "last_outcome": outcome})
            self.hub.store.state_set("manager_tick", tk)

    # ------------------------------------------------------------------ nhịp: gom sự kiện
    def _report_task_done(self, t: dict[str, Any], *, direct: bool = False) -> str | None:
        """Task người giao xong → hub TỰ gửi báo cáo (Đã làm / Còn mở / Cần bạn) về hội thoại đã giao việc — không phụ thuộc điều
        phối viên có gọi notify_owner trong tick hay không (trước đây tick hay kết thúc NO_ACTION → người không nghe gì). Không biết
        hội thoại gốc (task tạo từ CLI/web không qua hội thoại) → None: điều phối viên lo như cũ. Đã gửi → CHÍNH chữ người đã thấy
        (A4: sự kiện `task_done` của tick mang thẻ này — `posted_card`)."""
        if not direct and not self.cfg("auto_report_tasks", True):
            return None  # lệnh `@team`: luôn báo (điều phối viên không được đánh thức để báo thay)
        try:
            cid = self.origin_conversation(task_id=t["id"])
            conv = self._conv_row(cid) if cid else None
        except Exception:  # hội thoại đã xoá / lỗi tra — không chặn luồng sự kiện
            log.debug("manager: không tra được hội thoại gốc của task", exc_info=True)
            conv = None
        if not conv or conv.get("channel") == HEARTBEAT_CHANNEL or (conv.get("archived_at") and not direct):
            return None  # lệnh `@team` (direct): hội thoại đã lưu trữ vẫn nhận kết quả (không mất)
        from ..privacy import PRIVATE_TEXT, task_label

        try:  # F2: lỗi dựng thẻ (đọc/ghi tài liệu, báo cáo lạ) → None = điều phối viên báo như cũ, không mất tin
            if task_label(self.hub.store.conn, t["id"]):  # PR5: hội thoại điều phối viên = ngữ cảnh cloud + kênh chat → chỉ metadata
                text = f"Task {t['id']} đã xong. {PRIVATE_TEXT}"
            else:
                text = self._task_card(t, conv["id"])
            mid = self._add_msg(conv["id"], "notify", text, None)
            if direct:
                self.direct.mark_message(mid, "direct_done", "team", t.get("team_id"), task_id=t["id"])
            else:
                self.mark_notify(mid, "need_human" if task_report.needs_owner(t) else "done", t["id"])
            self.hub.audit.record("manager.notify", self.agent_id(), None, {"text": text[:1000], "kind": "task_report", "task_id": t["id"],
                                                                             "conversation_id": conv["id"]},
                                  actor="hub", channel="manager", target=conv["id"], summary="hub.task_report")
            self.hub.publish(make_event("manager.reply", self.agent_id(), {
                "conversation_id": conv["id"], "run_id": None, "text": text[:TEXT_MAX], "message_id": mid, **({"truncated": True} if len(text) > TEXT_MAX else {}),
                "channel": conv["channel"], "kind": "notify",
                **({"notify_kind": "direct_done", "direct": True, "team_id": t.get("team_id"), "target_kind": "team", "target": t.get("team_id"),
                    "need_human": task_report.needs_owner(t)} if direct else
                   {"notify_kind": "need_human" if task_report.needs_owner(t) else "done"}),
                "ok": True, "conversation_guessed": False, "task_id": t["id"], "auto_report": True}))
        except Exception:  # dựng thẻ / gửi lỗi → để điều phối viên báo như cũ
            log.exception("không gửi được báo cáo task %s", t.get("id"))
            return None
        return text

    def report_cfg(self, key: str, default: int) -> int:
        try:
            return int(self.cfg(f"report.{key}", default))
        except (TypeError, ValueError):
            return default

    def report_dir(self, conv_id: str) -> str | None:
        """Thư mục hội thoại (cwd của điều phối viên) CHỈ tính từ DB, không tạo — để bên gọi đọc DB trên luồng đọc
        (`Store.read`) rồi ghi tệp ở thread khác (`long_to_doc(cwd=…)`). Không có điều phối viên → None."""
        aid = self.agent_id()
        if not aid:
            return None
        return str(Path(self.hub.agents.get_row(aid)["home_path"]) / "workspaces" / f"conv-{conv_id}")

    def store_report(self, conv_id: str, title: str | None, text: str, *, data_label: str | None = None,
                     cwd: str | None = None) -> str | None:
        """B1 plan-reply-ux: tài liệu báo cáo vào `workspaces/conv-<cid>/reports/` của agent điều phối → `reports/<tên>.md`
        (tương đối theo cwd hội thoại — đúng gốc mà `[[file: …]]` của Telegram/Slack và `/files/view` đọc). Không có điều phối viên /
        ghi lỗi → None (bên gọi gửi thẻ không kèm tài liệu); nhãn local_only → None, không ghi nội dung."""
        from . import reports

        if data_label:
            return None
        try:
            if cwd is None:  # không truyền `cwd` → tra DB tại chỗ (chỉ gọi trên event loop)
                aid = self.agent_id()
                if not aid:
                    return None
                cwd = self._conv_cwd(aid, conv_id)
            else:
                Path(cwd).mkdir(parents=True, exist_ok=True)
            return reports.store_report(cwd, title, text, data_label=data_label)
        except Exception:  # best-effort: thẻ vẫn gửi, chỉ thiếu tài liệu
            log.warning("manager: không ghi được tài liệu báo cáo cho hội thoại %s", conv_id, exc_info=True)
            return None

    @staticmethod
    def drop_report(cwd: str | None, rel: str | None) -> None:
        """Gỡ tài liệu `reports/…` vừa ghi cho một tin không được gửi (cổng notify từ chối sau khi đã ghi) — không để tệp mồ côi."""
        from . import reports

        head, _, name = str(rel or "").partition("/")
        if not cwd or head != reports.REPORTS_DIR or not reports.NAME_RE.match(name):
            return
        try:
            os.unlink(Path(cwd) / reports.REPORTS_DIR / name)
        except OSError:  # best-effort: tệp đã không còn
            pass

    def reply_limit(self, channel: Any) -> int:
        """A5: trần trả lời cuối của lượt — Telegram/Slack `reply_max_chars_chat` (2.500), kênh khác `reply_max_chars` (3.000)."""
        ch = str(channel or "")
        if ch.startswith(("telegram:", "slack:")):
            return self.report_cfg("reply_max_chars_chat", 2500)
        return self.report_cfg("reply_max_chars", 3000)

    def long_to_doc(self, conv_id: str, text: str, *, limit: int, label: str, title_default: str,
                    data_label: str | None = None, cwd: str | None = None) -> tuple[str, str] | None:
        """Chữ > `limit` ký tự → `(tin ngắn, reports/<tên>.md)`: tin ngắn (đoạn đầu ≤ 600, không cắt giữa khối mã — `reports.lead_paragraph`) + toàn văn thành
        tài liệu `reports/` (một dòng `[[file: …]]`). Không vượt / `limit` ≤ 0 / không ghi được tài liệu (nhãn local_only, lỗi
        đĩa) → None: bên gọi giữ nguyên chữ (không bao giờ làm mất nội dung). Ghi đồng bộ: tin ≤ `MSG_MAX` (20.000 ký tự).
        Gọi từ thread pool → PHẢI truyền `cwd` (`report_dir` qua `Store.read`): khi đó hàm không đụng DB."""
        from . import reports

        if limit <= 0 or len(text) <= limit:
            return None
        rel = self.store_report(conv_id, reports.title_of(text, title_default), text, data_label=data_label, cwd=cwd)
        if not rel:
            return None
        return reports.shorten(reports.lead_paragraph(text), rel, text, label), rel

    def _task_card(self, t: dict[str, Any], conv_id: str) -> str:
        """A1: thẻ kết quả ngắn + toàn văn thành tài liệu `reports/` (một dòng `[[file: …]]`); CẢ tin (thẻ + đuôi tài liệu) ≤
        `manager.report.card_max_chars`. Task có tài liệu bản đầy đủ hub đã ghi lúc rút gọn (A3, `result_json._hub_report_doc` —
        không bao giờ tin dòng trỏ trong chữ agent) → gắn chính tài liệu đó. Task gốc → toàn văn kèm chi tiết từng task con.
        Ghi/đọc tệp đồng bộ trên event loop: tệp nhỏ, chấp nhận được (tài liệu lớn hơn ở P3 → thread)."""
        from . import reports

        card_max = self.report_cfg("card_max_chars", 900)
        aid = self.agent_id()
        cwd = self._conv_cwd(aid, conv_id) if aid else None

        def read_doc(rel: str) -> str | None:
            return reports.read_report(cwd, rel) if cwd else None

        card, full = task_report.owner_report(t, card_max=max(200, card_max - reports.ATTACH_RESERVE) if card_max > 0 else 0,
                                              read_doc=read_doc)
        if full is None:
            return card
        ref = task_report.hub_doc(t.get("result_json")) if not t.get("decomposed") else None
        doc = read_doc(ref) if ref else None
        if ref and doc is not None:
            return card + "\n" + reports.attach_line(ref, doc)
        rel = self.store_report(conv_id, str(t.get("title") or "") or "Báo cáo việc", full)
        return card + ("\n" + reports.attach_line(rel, full) if rel else "")

    def _push(self, kind: str, key: str, summary: str, *, cap: int = 300, **data: Any) -> None:
        if key in self._pending_keys:
            return
        self._pending_keys.add(key)
        try:
            conv = self.origin_conversation(task_id=data.get("task_id"), run_id=data.get("run_id"))
        except Exception:  # pragma: no cover — chỉ là gợi ý định tuyến
            conv = None
        if conv:
            data["conversation_id"] = conv
        try:  # luồng của sự kiện: luồng của task, không thì luồng của hội thoại gốc → tick riêng theo luồng
            wid = self.ws.of_task(data.get("task_id")) or self.ws.of_conversation(conv)
        except Exception:  # pragma: no cover
            log.debug("manager: không tra được luồng việc của sự kiện", exc_info=True)
            wid = None
        if wid:
            data["workstream_id"] = wid
        if self._first_pending is None:
            self._first_pending = time.monotonic()
        summary = self._private_summary(kind, summary, data)
        self.pending.append({"kind": kind, "summary": summary[:cap], "ts": now_iso(), "_key": key, **data})

    def _private_summary(self, kind: str, summary: str, data: dict[str, Any]) -> str:
        """plan-local-models PR5: sự kiện của task/run/approval/câu hỏi mang nhãn local_only → tóm tắt cho điều phối viên (cloud) chỉ còn
        metadata (loại + id), không tiêu đề/kết quả/lý do — cổng `privacy.egress_ok(nhãn, manager)`."""
        from .. import privacy as _p

        try:
            st = self.hub.store
            lbl = ((data.get("task_id") and _p.task_label(st.conn, data["task_id"])) or (data.get("run_id") and _p.run_label(st, data["run_id"]))
                   or (data.get("approval_id") and _p.row_label(st.conn, "approval", data["approval_id"]))
                   or (data.get("question_id") and _p.row_label(st.conn, "question", data["question_id"])))
        except Exception:  # fail-closed: không xác định được nhãn → coi như có nhãn
            log.debug("manager: không xác định được nhãn riêng tư của sự kiện", exc_info=True)
            lbl = _p.LOCAL_ONLY
        if _p.egress_ok(lbl, _p.SINK_MANAGER):
            return summary
        ids = " ".join(f"{k}={data[k]}" for k in ("task_id", "run_id", "approval_id", "question_id", "agent_id") if data.get(k))
        return f"{kind} ({ids}) — {_p.PRIVATE_TEXT_EN}"

    def wake_soon(self) -> None:
        """Sự kiện cần điều phối viên xử lý sớm (approval giao cho nó): bỏ thời gian gom `event_debounce_s` — vòng nền (`check_s`)
        tick ở lần kiểm kế tiếp (vẫn khoá chống chồng, không chạy khi ESTOP/tạm dừng)."""
        if self.pending:
            self._first_pending = time.monotonic() - float(self.cfg("event_debounce_s", 45)) - 1.0

    _COLLECT_TYPES = frozenset({"task.status", "task.circuit_open", "task.stale", "run.failed", "run.completed", "learning.digest"})

    def _collect(self, ev: HubEvent) -> None:
        if ev.type not in self._COLLECT_TYPES:  # plan-api-caching PR1: delta/progress không chạm DB (state_get) ở mỗi event
            return
        aid = self.agent_id()
        if not aid or ev.agent_id == aid:
            return
        p = ev.payload or {}
        if ev.task_id and ev.type in ("task.status", "task.circuit_open", "run.failed") and self.direct.is_direct_task(ev.task_id):
            # lệnh `@team` của người: không đánh thức nhịp điều phối viên — hub tự báo kết quả về hội thoại đã giao
            if ev.type == "task.status" and p.get("to") in ("done", "blocked"):
                t = self.hub.tasks.maybe(ev.task_id)
                if t is not None and not t.get("origin_task_id"):
                    if p.get("to") == "done":
                        self._report_task_done(t, direct=True)
                    else:
                        self.direct.notify_task_blocked(t)
            return
        if ev.type in ("run.failed", "run.completed") and ev.run_id and self.direct.is_direct_run(self.hub.store.get_run(ev.run_id)):
            return  # run của lệnh `@agent`: DirectService.on_event báo người; điều phối viên biết ở lượt chat kế (pending_note)
        if ev.type == "task.status":
            to = p.get("to")
            t = self.hub.tasks.maybe(ev.task_id) if ev.task_id else None
            if t is None:
                return
            if to == "blocked":
                qs = getattr(self.hub, "questions", None)
                if qs is not None and qs.pending_for_task(t["id"]):
                    return  # UX: task chờ câu trả lời — đã có sự kiện `question` (với manager) hoặc đã hỏi người
                self._push("task_blocked", f"tb:{t['id']}:{t.get('updated_at')}", f"task {t['id']} '{t['title'][:80]}' BLOCKED: {p.get('reason') or t.get('block_reason') or ''}",
                           task_id=t["id"], team_id=t.get("team_id"))
                from ..guard.profiles import gates_mode

                if gates_mode(self.hub.config) != "human":
                    self.wake_soon()  # người giao hết cổng cho điều phối viên → quyết ngay, không đợi gom sự kiện
            elif to == "done" and str(t.get("created_by") or "").startswith("schedule:"):
                return  # task do lịch tạo: kết quả đã gửi về kênh của lịch (schedules/) — không tốn một nhịp chỉ để báo xong
            elif to == "done" and (not t.get("origin_task_id") or str(t.get("created_by") or "").startswith("manager:")):
                card = self._report_task_done(t)
                if card:  # A4: người ĐÃ thấy thẻ này — đưa chính thẻ cho tick, không đưa lại tóm tắt (tránh tin thứ hai cho một việc)
                    self._push("task_done", f"td:{t['id']}", f"task {t['id']} '{t['title'][:80]}' DONE — cfharness ALREADY POSTED "
                               f"this result card to the owner's conversation: {' / '.join(x for x in card.splitlines() if x.strip())}",
                               cap=1400, task_id=t["id"], team_id=t.get("team_id"), reported=True, posted=True, posted_card=card[:1200])
                else:
                    self._push("task_done", f"td:{t['id']}", f"task {t['id']} '{t['title'][:80]}' DONE"
                               f": {task_report.digest(t.get('result_summary'), 700)}",
                               cap=1000, task_id=t["id"], team_id=t.get("team_id"), reported=False, posted=False)
        elif ev.type == "task.stale" and ev.task_id:  # D3 (dispatch/stuck.py): việc đứng yên không run sống — điều phối viên quyết, hub không tự huỷ
            t = self.hub.tasks.maybe(ev.task_id)
            if t is None:
                return
            self._push("task_stale", f"ts:{t['id']}:{p.get('updated_at')}",
                       f"task {t['id']} '{t['title'][:80]}' STALE: {p.get('status')} with no change for {p.get('idle_h')}h and no live run"
                       + (f" (block reason: {str(t.get('block_reason') or '')[:200]})" if t.get("block_reason") else "")
                       + ". Decide: task_retry / reassign to another agent / cancel it, or ask_owner_permission if only the owner can unblock it."
                       " Never leave it silently.", cap=600, task_id=t["id"], team_id=t.get("team_id"))
        elif ev.type == "task.circuit_open":
            self._push("task_circuit_open", f"tc:{ev.task_id}:{ev.seq}", f"task {ev.task_id}: circuit breaker opened (repeated failures)", task_id=ev.task_id)
        elif ev.type in ("run.failed",) and ev.source == "hub":
            oc = p.get("outcome")
            if oc in ("crashed", "failed", "timed_out", "protocol_violation") and ev.agent_id:
                now = time.monotonic()
                ts = [x for x in self._fail_times.get(ev.agent_id, []) if now - x < 3600] + [now]
                self._fail_times[ev.agent_id] = ts
                if len(ts) >= int(self.cfg("crash_repeat", 2)):
                    self._push("run_failing", f"rf:{ev.agent_id}:{len(ts) // int(self.cfg('crash_repeat', 2))}",
                               f"agent {ev.agent_id}: {len(ts)} failed runs in the last hour (last {ev.run_id}: {oc})", agent_id=ev.agent_id, run_id=ev.run_id)
        elif ev.type == "run.completed" and ev.source == "hub" and ev.run_id:
            tracked = set((self.hub.store.state_get("manager_tracked") or {}).get("runs") or [])
            if ev.run_id in tracked:
                self._push("run_done", f"rd:{ev.run_id}", f"run {ev.run_id} of {ev.agent_id} finished: {str(p.get('summary') or '')[:200]}", run_id=ev.run_id)
        elif ev.type == "learning.digest":
            self._push("digest", f"dg:{p.get('id') or ev.seq}", "a new learning digest is available (digest_get)")

    def _scan_approvals(self) -> None:
        mins = float(self.cfg("approval_wait_min", 15))
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=mins)
        for a in self.hub.approvals.list("pending", limit=50):
            if a["id"] in self._reported_approvals or a.get("routed_to") == "manager":
                continue  # giao cho điều phối viên: đã có sự kiện approval_delegated
            t = _parse(a.get("opened_at"))
            if t is not None and t <= cutoff:
                self._reported_approvals.add(a["id"])
                self._push("approval_waiting", f"ap:{a['id']}", f"approval {a['id']} ({a.get('agent_id')}: {a.get('tool_name')} `{str(a.get('preview') or '')[:120]}`) "
                           f"waiting for the human > {int(mins)} min", approval_id=a["id"])

    # ------------------------------------------------------------------ nhịp: vòng nền + tick
    def start(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._loop(), name="manager-heartbeat")
            self.retry.start()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # best-effort: chờ vòng nhịp đã huỷ kết thúc
                pass

    async def _loop(self) -> None:
        from ..runs import export_quiesced

        while True:
            await asyncio.sleep(max(1.0, float(self.cfg("check_s", 10))))
            if export_quiesced(self.hub):  # đang xuất gói hub → bỏ lượt (hub_transfer)
                continue
            try:
                await self.maybe_tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover
                log.exception("manager tick lỗi")

    def _next_tick_at(self, tk: dict[str, Any], now: datetime) -> datetime:
        """Mốc nhịp định kỳ kế tiếp. Chưa từng kiểm → tới hạn NGAY = `now` của người gọi (không đọc đồng hồ lần nữa:
        trước đây `iso()` lấy giờ SAU `now` → lệch qua ranh giới mili-giây thì `now < nxt` → `not_due` ngẫu nhiên)."""
        last = _parse(tk.get("last_check") or tk.get("last_tick"))
        if last is None:
            return now
        return last + timedelta(seconds=float(self.cfg("tick_interval_s", 1800)))

    def _next_tick(self, tk: dict[str, Any]) -> str | None:
        return iso(self._next_tick_at(tk, datetime.now(timezone.utc)))

    def _open_work(self) -> int:
        """Việc manager đang theo dõi: task do manager giao chưa xong (không tính blocked — đã báo bằng sự kiện)."""
        r = self.conn.execute("SELECT COUNT(*) FROM tasks WHERE created_by LIKE 'manager:%' AND status NOT IN ('done','archived','blocked') AND deleted_at IS NULL").fetchone()
        return int(r[0])

    def _open_work_fp(self) -> str:
        """Dấu vân tay ổn định của đúng tập việc `_open_work` đếm: id + trạng thái + updated_at (không chữ tự do). Heartbeat/lease
        của task không đổi `updated_at` → run đang chạy không làm đổi dấu."""
        rows = self.conn.execute("SELECT id, status, updated_at FROM tasks WHERE created_by LIKE 'manager:%' AND status NOT IN ('done','archived','blocked') "
                                 "AND deleted_at IS NULL ORDER BY id").fetchall()
        h = hashlib.sha256()
        for r in rows:
            h.update(f"{r[0]}\x1f{r[1]}\x1f{r[2]}\x1e".encode())
        return h.hexdigest()[:32]

    def _unchanged_skip(self, tk: dict[str, Any], now: datetime, fp: str) -> bool:
        """Tick thuần định kỳ có bỏ được vì việc mở y hệt lần tick gần nhất đã chạy không (van an toàn `periodic_max_unchanged_s`)."""
        if not self.cfg("skip_unchanged_ticks", True) or not tk.get("open_fp") or tk.get("open_fp") != fp:
            return False
        max_s = float(self.cfg("periodic_max_unchanged_s", 14400) or 0)
        last = _parse(tk.get("open_fp_at") or tk.get("last_tick"))
        if max_s <= 0 or last is None:
            return False
        return (now - last).total_seconds() < max_s

    def _skip(self, reason: str) -> dict[str, Any]:
        tk = dict(self.hub.store.state_get("manager_tick") or {})
        if tk.get("last_skip") != reason:
            tk["last_skip"] = reason
            self.hub.store.state_set("manager_tick", tk)
        return {"run_id": None, "skipped": reason, "pending_events": len(self.pending)}

    async def maybe_tick(self, *, force: bool = False) -> dict[str, Any]:
        aid = self.agent_id()
        if not aid:
            return {"run_id": None, "skipped": "no_manager"}
        if not force and not self.cfg("heartbeat", True):
            return self._skip("heartbeat_off")
        self._scan_approvals()
        if self.hub.runs.estop.get("on"):
            return self._skip("estop")
        row = self.hub.store.get_agent(aid)
        if row is None or row.get("archived_at"):
            return self._skip("manager_missing")
        if row.get("status") == "paused":
            return self._skip("manager_paused")
        async with self._tick_lock:
            # phần ĐỌC (run manager còn sống, việc mở + dấu vân tay) chạy trên luồng đọc: vòng nhịp gọi mỗi `check_s` (10 s) — trước đây
            # 3–4 truy vấn trên event loop mỗi lượt (faults.log: `_active_runs` trong `maybe_tick`). Run manager có thể vừa được tạo giữa
            # lượt đọc và lúc tạo run nhịp → kiểm LẠI `_active_runs` trên loop ngay trước `_tick` (đồng bộ, không await xen giữa).
            busy, work, fp = await self.hub.store.read(self._tick_reads, aid)
            if busy:
                return self._skip("manager_busy")  # khoá chống chồng: sự kiện giữ lại cho tick sau
            tk = dict(self.hub.store.state_get("manager_tick") or {})
            now = datetime.now(timezone.utc)
            due_events = bool(self.pending) and (force or (time.monotonic() - (self._first_pending or 0)) >= float(self.cfg("event_debounce_s", 45)))
            periodic = now >= self._next_tick_at(tk, now)
            if not (due_events or periodic or force):
                return {"run_id": None, "skipped": "not_due", "pending_events": len(self.pending)}
            if not self.pending and not work and not force:
                tk.update({"last_check": iso(now), "last_skip": "nothing_to_do"})
                self.hub.store.state_set("manager_tick", tk)
                self.hub.publish(make_event("manager.tick", aid, {"status": "skipped", "reason": "nothing_to_do"}))
                return {"run_id": None, "skipped": "nothing_to_do"}
            if not self.pending and not force and self._unchanged_skip(tk, now, fp):
                tk.update({"last_check": iso(now), "last_skip": "no_change"})
                self.hub.store.state_set("manager_tick", tk)
                self.hub.publish(make_event("manager.tick", aid, {"status": "skipped", "reason": "no_change"}))
                return {"run_id": None, "skipped": "no_change"}
            if self._active_runs(aid):  # kiểm lại trên loop (xem trên) — run manager vừa bắt đầu sau lượt đọc
                return self._skip("manager_busy")
            tk.update({"open_fp": fp, "open_fp_at": iso(now)})
            return self._tick(aid, tk, reason="events" if self.pending else ("forced" if force else "periodic"), open_work=work)

    def _tick_reads(self, aid: str) -> tuple[bool, int, str]:
        """Phần chỉ đọc của `maybe_tick` (chạy được trên luồng đọc): (có run manager còn sống, số việc mở, dấu vân tay việc mở)."""
        return bool(self._active_runs(aid)), self._open_work(), self._open_work_fp()

    def _heartbeat_conv(self, aid: str, wid: str | None) -> dict[str, Any]:
        """Hội thoại nhịp: một cuộc chung (sự kiện không thuộc luồng nào) + một cuộc mỗi luồng (session riêng, ngữ cảnh = STATE luồng)."""
        if wid:
            r = self.conn.execute("SELECT id FROM manager_conversations WHERE channel=? AND agent_id=? AND workstream_id=? AND archived_at IS NULL "
                                  "ORDER BY updated_at DESC LIMIT 1", (HEARTBEAT_CHANNEL, aid, wid)).fetchone()
        else:
            r = self.conn.execute("SELECT id FROM manager_conversations WHERE channel=? AND agent_id=? AND workstream_id IS NULL AND archived_at IS NULL "
                                  "ORDER BY updated_at DESC LIMIT 1", (HEARTBEAT_CHANNEL, aid)).fetchone()
        if r:
            return self._conv_row(r[0])
        w = self.ws.maybe(wid) if wid else None
        return self._new_conv(HEARTBEAT_CHANNEL, aid, f"heartbeat · {self.ws.label(w)}" if w else "heartbeat", workstream_id=wid if w else None)

    @traced("manager.tick")  # L2: điểm vào nội bộ → req_id mới (cha = mã đang bind)
    def _tick(self, aid: str, tk: dict[str, Any], *, reason: str, open_work: int) -> dict[str, Any]:
        cap = int(self.cfg("max_pending_events", 40))
        # MỘT luồng mỗi lượt (luồng của sự kiện cũ nhất): sự kiện luồng khác chờ lượt sau (khoá chống chồng giữ một run nhịp mỗi lúc)
        wid = self.pending[0].get("workstream_id") if self.pending else None
        if wid and self.ws.maybe(wid) is None:
            wid = None
        if wid:
            group = [e for e in self.pending if e.get("workstream_id") == wid]
        else:  # nhóm chung: sự kiện không thuộc luồng nào (hoặc luồng đã mất)
            group = [e for e in self.pending if not e.get("workstream_id") or self.ws.maybe(e["workstream_id"]) is None]
        events, dropped = group[:cap], max(0, len(group) - cap)
        conv = self._heartbeat_conv(aid, wid)
        from ..guard.profiles import gates_mode

        # hội thoại gốc (của người) của các sự kiện — notify_owner/câu hỏi trong lượt này về đúng cuộc đó thay vì đoán
        tick_convs = sorted({str(e["conversation_id"]) for e in events if e.get("conversation_id")})
        conv_channels: dict[str, str] = {}
        for cid in tick_convs:  # kênh của từng hội thoại → prompt nói rõ tin sẽ vào thread chung (không viết như báo riêng người)
            try:
                conv_channels[cid] = str(self._conv_row(cid)["channel"])
            except NotFound:
                pass
        prompt = prompts.tick_prompt(events, dropped=dropped, reason=reason, open_work=open_work, gates=gates_mode(self.hub.config),
                                     conv_channels=conv_channels, result_mode=self._slack_reply_mode(),
                                     workstream=self.ws.label(self.ws.row(wid)) if wid else None)
        try:
            run = self._submit(conv, prompt, kind="tick", budget=self.cfg("tick_budget_usd"),
                               extra_opts={"tick_convs": tick_convs} if tick_convs else None)
        except HubError as e:
            self.hub.publish(make_event("manager.tick", aid, {"status": "failed", "reason": e.message[:200]}))
            return self._skip("submit_failed: " + e.message[:80])
        done = {id(e) for e in group}
        self.pending = [e for e in self.pending if id(e) not in done]
        self._pending_keys = {str(e.get("_key")) for e in self.pending if e.get("_key")}
        if not self.pending:
            self._first_pending = None
        self._add_msg(conv["id"], "tick", prompts.tick_digest(events, dropped, reason), run["id"])
        self.conn.execute("UPDATE manager_conversations SET turns=turns+1 WHERE id=?", (conv["id"],))
        now = iso()
        tk.update({"last_tick": now, "last_check": now, "last_run_id": run["id"], "last_reason": reason, "last_skip": None, "events": len(events)})
        self.hub.store.state_set("manager_tick", tk)
        self.hub.publish(make_event("manager.tick", aid, {"status": "started", "reason": reason, "events": len(events), "dropped": dropped,
                                                         "conversation_id": conv["id"], "workstream_id": wid}, run_id=run["id"]))
        return {"run_id": run["id"], "conversation_id": conv["id"], "reason": reason, "events": len(events), "workstream_id": wid,
                "pending_events": len(self.pending)}

    def run_socket_block(self, caller: "_auth.Caller", method: str) -> str | None:
        """§9: tiến trình con của run điều phối viên (Bash, script… — khung hermes) gọi THẲNG socket hub (khi sandbox không chặn) →
        chỉ `managerself.call` (cùng luật lớp 1+2 như tool hub-self). Method ghi khác bị từ chối: không dùng quyền "agent thường"
        (run.start/task.create… không trần) để lách trần/luật của manager. Daemon gọi cho mọi method ghi/HUMAN_ONLY từ socket."""
        if not caller.is_agent or not caller.run_id or method == "managerself.call" or method in _auth.SCOPED_READ:
            # SCOPED_READ: đọc thuần (tìm hội thoại/memory) — tự giới hạn phạm vi theo người gọi, không phải thao tác ghi
            return None
        if self.is_issued(caller.run_id):
            return ("tiến trình trong run điều phối viên chỉ thao tác hub qua tool hub-self (managerself.call) — "
                    "không gọi thẳng socket/CLI")
        return None

    # ------------------------------------------------------------------ kiểm quyền (daemon, lớp 2)
    def check_rpc(self, caller: "_auth.Caller", method: str, params: dict[str, Any]) -> str | None:
        if not self.is_manager(caller.manager):
            return f"'{caller.manager}' không còn là điều phối viên được chỉ định"
        return self.perms.check_rpc(caller, method, params)

    # ------------------------------------------------------------------ tool hub-self (RPC managerself.call)
    async def self_call(self, run_id: str, op: str, args: dict[str, Any]) -> Any:
        from .ops import ManagerOps

        run = self.hub.store.get_run(str(run_id or ""))
        if run is None or run["status"] not in ("running", "queued"):
            raise HubError("run không đang chạy — tool điều phối viên chỉ dùng trong run đang chạy")
        if (run.get("run_opts") or {}).get("hub_self") != "manager" or not self.is_issued(run["id"]):
            raise Blocked("run này không phải run điều phối viên (chỉ run do hội thoại/nhịp của hub tạo)")
        mid = run["agent_id"]
        caller = _auth.current_caller()
        if caller is not None and caller.via == "socket" and caller.run_id != run["id"]:
            # chỉ tiến trình hub-self con của CHÍNH run manager được gọi (pid ngang hàng → cây tiến trình/env)
            info = {"op": op, "claimed_run": run["id"], **caller.to_dict()}
            self.hub.audit.record("manager.denied", caller.agent_id, caller.run_id, info, actor=f"agent:{caller.agent_id}" if caller.agent_id else "unknown",
                                  channel="socket", target=f"run:{run['id']}", summary="managerself.call từ tiến trình không thuộc run manager")
            self.hub.publish(make_event("auth.denied", caller.agent_id, {"method": "managerself.call", **info}, run_id=caller.run_id, source="hub"))
            raise Blocked("managerself.call chỉ dành cho hub-self của chính run điều phối viên")
        if not self.is_manager(mid):
            raise Blocked(f"agent '{mid}' không còn là điều phối viên được chỉ định")
        return await ManagerOps(self, run).call(op, dict(args or {}))
