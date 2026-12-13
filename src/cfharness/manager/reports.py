"""Tài liệu báo cáo của hội thoại điều phối (B1 plan-reply-ux): báo cáo dài → tệp `.md`, tin chat chỉ còn thẻ ngắn + dòng
`[[file: reports/<tên>.md]]` (cùng quy ước Telegram/Slack `chat/media.extract_file_markers`).

- Thư mục: `<home agent điều phối>/workspaces/conv-<cid>/reports/` (0700) — vùng `file.read`/`/files/view` đã đọc được
  (cwd của run hội thoại), đi cùng sao lưu (`agents/`), dọn theo `retention.*` của workspace hội thoại.
- Tên: `<yyyymmdd-HHMMSS>-<slug>.md`, slug `[a-z0-9-]{1,40}` (bỏ dấu tiếng Việt). Mở bằng `O_CREAT|O_EXCL|O_NOFOLLOW`, 0600;
  trùng tên → hậu tố `-2`, `-3`…; thư mục `reports` là symlink / không phải thư mục → từ chối.
- Che secret theo GIÁ TRỊ + theo mẫu (`redact.redact_str`) TRƯỚC khi ghi — không byte secret nào chạm đĩa.
- Nhãn `local_only` (`data_label`) → KHÔNG ghi nội dung (`PrivateReport`): bên gọi giữ `privacy.PRIVATE_TEXT` như cũ.

`store_report(conv_dir, title, text)` là hàm ghi DUY NHẤT — dùng bởi báo cáo việc xong của hub (A1), task tóm tắt quá dài (A3),
và (P3) notify / trả lời cuối quá dài. `ManagerService.store_report(conv_id, …)` tự suy thư mục hội thoại.
"""

from __future__ import annotations

import os
import re
import stat
import time
import unicodedata
from pathlib import Path

from ..redact import redact_str

REPORTS_DIR = "reports"
SLUG_MAX = 40
_SLUG_RE = re.compile(r"^[a-z0-9-]{1,40}$")
NAME_RE = re.compile(r"^\d{8}-\d{6}-[a-z0-9-]{1,40}(?:-\d{1,3})?\.md$")
MAX_TRIES = 50


class PrivateReport(ValueError):
    """Nội dung mang nhãn local_only — không ghi ra tài liệu (hội thoại điều phối viên = ngữ cảnh cloud + kênh chat)."""


def slugify(title: str | None) -> str:
    """Tên việc → slug `[a-z0-9-]{1,40}` (bỏ dấu, `đ` → `d`); rỗng → `bao-cao`."""
    s = unicodedata.normalize("NFKD", str(title or "").replace("đ", "d").replace("Đ", "D"))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:SLUG_MAX].strip("-")
    return s if _SLUG_RE.match(s) else "bao-cao"


def words(text: str | None) -> int:
    return len(str(text or "").split())


def _reports_dir(conv_dir: Path) -> Path:
    base = Path(conv_dir)
    st = os.lstat(base)  # thư mục hội thoại phải có sẵn (hub tạo), không phải symlink
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(f"thư mục hội thoại không hợp lệ: {base.name}")
    d = base / REPORTS_DIR
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(d)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError("reports/ là liên kết hoặc không phải thư mục — từ chối ghi")
    if stat.S_IMODE(st.st_mode) & 0o077:
        os.chmod(d, 0o700)
    return d


def store_report(conv_dir: str | Path, title: str | None, text: str, *, data_label: str | None = None,
                 now: float | None = None) -> str:
    """Ghi tài liệu báo cáo vào `<conv_dir>/reports/` → đường dẫn TƯƠNG ĐỐI theo `conv_dir` (`reports/<tên>.md`).
    Ném `PrivateReport` khi có nhãn, `OSError` khi không ghi được (bên gọi rơi về thẻ không kèm tài liệu)."""
    if data_label:
        raise PrivateReport("local_only")
    d = _reports_dir(Path(conv_dir))
    head = str(title or "").strip()
    body = (f"# {head}\n\n" if head else "") + str(text or "").strip() + "\n"
    data = redact_str(body).encode("utf-8")
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() if now is None else now))
    slug = slugify(head)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    for i in range(1, MAX_TRIES + 1):
        name = f"{stamp}-{slug}.md" if i == 1 else f"{stamp}-{slug}-{i}.md"
        try:
            fd = os.open(d / name, flags, 0o600)
        except FileExistsError:
            continue
        try:
            os.fchmod(fd, 0o600)  # umask không nới được quyền, nhưng chặt cho chắc
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
        except BaseException:
            os.close(fd)
            try:
                os.unlink(d / name)
            except OSError:  # best-effort: tệp dở đã không còn
                pass
            raise
        os.close(fd)
        return f"{REPORTS_DIR}/{name}"
    raise FileExistsError("không tìm được tên tài liệu trống")


def marker(rel_path: str) -> str:
    """Dòng đánh dấu tệp gắn kèm — Telegram/Slack gửi tệp, web (P4) vẽ thẻ tài liệu."""
    return f"[[file: {rel_path}]]"


def attach_line(rel_path: str, text: str, label: str = "Báo cáo đầy đủ") -> str:
    """"📄 Báo cáo đầy đủ (N từ)" + dòng đánh dấu — đuôi của thẻ kết quả (`label` khác cho trả lời/tin quá dài, P3)."""
    return f"📄 {label} ({words(text):,} từ)".replace(",", ".") + "\n" + marker(rel_path)


READ_MAX = 2 * 1024 * 1024


def read_report(conv_dir: str | Path, rel_path: str) -> str | None:
    """Đọc lại tài liệu `reports/<tên>.md` của hội thoại (tên đúng `NAME_RE`, không theo symlink, ≤ `READ_MAX`). Không có / không
    hợp lệ → None."""
    head, _, name = str(rel_path or "").partition("/")
    if head != REPORTS_DIR or not NAME_RE.match(name):
        return None
    d = Path(conv_dir) / REPORTS_DIR
    try:
        st = os.lstat(d)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return None
        fd = os.open(d / name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, READ_MAX + 1)
    finally:
        os.close(fd)
    return None if len(data) > READ_MAX else data.decode("utf-8", errors="replace")


ATTACH_RESERVE = len(attach_line(f"{REPORTS_DIR}/20261231-235959-{'x' * SLUG_MAX}-{MAX_TRIES}.md", "w " * 999_999))
"""Độ dài tối đa của đuôi "📄 Báo cáo đầy đủ" + `[[file: …]]` — trừ khỏi trần thẻ để CẢ tin ≤ `manager.report.card_max_chars`."""


# ============================================================================ P3 (A4.5 / A5): chữ dài → đoạn đầu + tài liệu
LEAD_MAX = 600
"""Đoạn đầu giữ lại trong tin khi trả lời/tin chủ động quá dài (A5: "tới hết đoạn văn đầu tiên ≤ 600 ký tự")."""
LEAD_FALLBACK = "Nội dung dài — xem tài liệu đính kèm."
_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_SENT_END = re.compile(r"[.!?…](?=\s)")


def blocks(text: str | None) -> list[tuple[str, bool]]:
    """Tách markdown thành khối `(chữ, là_khối_mã)`: dòng trống NGOÀI khối mã ngăn đoạn; khối mã rào (``` / ~~~) là MỘT khối (kể
    cả dòng trống bên trong, khối hở tới hết văn bản)."""
    out: list[tuple[str, bool]] = []
    cur: list[str] = []
    fence: str | None = None

    def flush(code: bool) -> None:
        if cur and "\n".join(cur).strip():
            out.append(("\n".join(cur).strip("\n"), code))
        cur.clear()

    for line in str(text or "").split("\n"):
        m = _FENCE.match(line)
        if fence is None:
            if m:
                flush(False)
                fence = m.group(1)[0] * len(m.group(1))
                cur.append(line)
            elif not line.strip():
                flush(False)
            else:
                cur.append(line)
        else:
            cur.append(line)
            st = line.strip()
            if st.startswith(fence) and not st.strip(fence[0]):
                flush(True)
                fence = None
    flush(fence is not None)
    return out


def _cut_prose(block: str, limit: int) -> str:
    """Cắt một đoạn văn (không phải khối mã) ≤ `limit` ký tự: ở cuối câu nếu được, không thì ở khoảng trắng + "…"; không để
    `mã nội dòng` hở."""
    if len(block) <= limit:
        return block
    room = block[: max(1, limit - 1)]
    ends = [m.end() for m in _SENT_END.finditer(room) if m.end() >= limit // 3]
    if ends:
        cut = room[: ends[-1]]
    else:
        sp = room.rfind(" ")
        cut = (room[:sp] if sp >= limit // 3 else room).rstrip() + "…"
    if cut.count("`") % 2:
        cut = cut[: cut.rfind("`")].rstrip() + "…"
    return cut.strip()


def lead_paragraph(text: str | None, limit: int = LEAD_MAX) -> str:
    """Đoạn đầu của câu trả lời dài (A5) — tới hết đoạn văn ĐẦU TIÊN, ≤ `limit` ký tự. Đoạn đầu chỉ là một dòng tiêu đề (`#`) →
    ghép đoạn kế nếu vừa. KHÔNG BAO GIỜ cắt giữa khối mã: khối mã đứng đầu mà dài hơn `limit` → bỏ (chuỗi rỗng — bên gọi dùng
    `LEAD_FALLBACK`)."""
    bs = blocks(text)
    if not bs:
        return ""
    first, code = bs[0]
    if code:
        return first if len(first) <= limit else ""
    if first.lstrip().startswith("#") and "\n" not in first.strip() and len(bs) > 1 and not bs[1][1]:
        both = first.strip() + "\n\n" + bs[1][0]
        if len(both) <= limit:
            return both
        return first.strip() + "\n\n" + _cut_prose(bs[1][0], max(1, limit - len(first.strip()) - 2))
    return _cut_prose(first, limit)


def title_of(text: str | None, default: str) -> str:
    """Tên tài liệu từ dòng chữ đầu tiên (bỏ `#`, `*`, ≤ 60 ký tự); không có → `default`."""
    for line in str(text or "").split("\n"):
        t = re.sub(r"^[\s#>*_\-•]+|[*_`]+", "", line).strip()
        if t and not _FENCE.match(line):
            return t[:60]
    return default


def shorten(lead: str, rel_path: str, text: str, label: str) -> str:
    """Tin ngắn = đoạn đầu (hoặc câu dự phòng) + "📄 <label> (N từ)" + `[[file: …]]`."""
    return (lead.strip() or LEAD_FALLBACK) + "\n\n" + attach_line(rel_path, text, label)
