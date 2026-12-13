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


def attach_line(rel_path: str, text: str) -> str:
    """"📄 Báo cáo đầy đủ (N từ)" + dòng đánh dấu — đuôi của thẻ kết quả."""
    return f"📄 Báo cáo đầy đủ ({words(text):,} từ)".replace(",", ".") + "\n" + marker(rel_path)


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
