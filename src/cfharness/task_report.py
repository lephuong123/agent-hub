"""Báo cáo kết quả task cho người: khung 3 phần cố định "Đã làm / Còn mở / Cần bạn".

- `REPORT_FORMAT`: khối hướng dẫn chép vào prompt của agent làm task (tasks.py) và mô tả tool `task_complete` (hub_self.py) —
  mọi kết quả task kết thúc bằng cùng một khung để hub đọc lại được mà không cần LLM.
- `parse(text)`: tách câu kết quả (dòng đầu) và 3 phần theo tiêu đề (chấp nhận tiếng Việt và tiếng Anh). Không có tiêu đề nào →
  cả văn bản là phần "đã làm".
- `pick_summary(signal, final)`: chọn bản tóm tắt lưu vào task — bản CÓ KHUNG, hoà thì bản của `task_complete(summary)` (không chọn
  theo độ dài); `cap_summary` giữ `tasks.result_summary` ≤ `manager.report.summary_max_chars` + dòng trỏ bản đầy đủ.
- `classify`/`root_outcome`/`FAIL_MARKERS`: kết quả TẤT ĐỊNH ok / partial / failed (biểu tượng ✅ ⚠️ ❌; 🙋 khi cần người).
- `compose_root(subs)`: kết quả task gốc đã tách — gộp tất định các task con thành một báo cáo cùng khung (không id nội bộ).
- `owner_report(task)`: (thẻ kết quả ngắn, toàn văn) hub tự gửi về hội thoại người đã giao việc khi task gốc xong
  (manager/service.py) — thẻ vào tin, toàn văn vào tài liệu `reports/` (manager/reports.py); task gốc: toàn văn kèm chi tiết từng
  task con (`root_full_text`).
- `HUB_KEYS`: khoá hub tự ghi trong `tasks.result_json` (tài liệu bản đầy đủ, bản gộp nguyên văn) — gỡ khỏi kết quả agent
  (`strip_hub_keys`) nên agent không giả được.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable

DONE, OPEN, NEED = "done", "open", "need"
LABELS = {DONE: "Đã làm", OPEN: "Còn mở", NEED: "Cần bạn"}

REPORT_FORMAT = (
    "End your final message with the task report in Markdown (people read it, the coordinator forwards it as is). First line: the "
    "outcome in one sentence. Then exactly these three bold headings, each followed by short bullets, in the owner's language "
    "(Vietnamese headings: **Đã làm**, **Còn mở**, **Cần bạn**; English: **Done**, **Still open**, **Needs you**):\n"
    "  - Done: what changed or was found (file paths, PR/branch links, key findings, assumptions you made).\n"
    "  - Still open: what is not finished or not verified, known risks, follow-ups. Write 'Không có' / 'None' if nothing.\n"
    "  - Needs you: the concrete decisions or actions only the human can do (review a PR, give access, choose an option). "
    "Write 'Không cần gì' / 'Nothing' if nothing.\n"
    "  Code or commands in fenced blocks with a language tag. No narration of your process, no tool names, no internal ids."
)

_ALIASES = {
    DONE: ("đã làm", "đã làm được", "kết quả", "done", "what was done", "what i did", "changes"),
    OPEN: ("còn mở", "còn lại", "chưa xong", "still open", "open", "open issues", "remaining", "not done"),
    NEED: ("cần bạn", "cần người dùng", "cần anh", "cần chị", "cần bạn làm", "needs you", "need from you", "needs from you",
           "action needed", "what i need"),
}
_KEY_OF = {a: k for k, al in _ALIASES.items() for a in al}
# tiêu đề: `## Đã làm`, `**Đã làm**`, `**Đã làm:**`, `Đã làm:` (cả dòng), có thể có emoji/ký hiệu đầu dòng
_HEAD = re.compile(r"^[ \t]*(?:#{1,6}[ \t]*)?(?:[^\w\s*#]{1,3}[ \t]*)?(\*\*|__)?[ \t]*([^\n*_:]{2,40}?)[ \t]*:?[ \t]*(?:\1)?[ \t]*:?[ \t]*$",
                   re.M | re.U)
_EMPTY = re.compile(r"^[\s\-*•]*(không có( gì)?|không cần gì( thêm)?|không|chưa có|none|nothing|n/?a|—|-)?[\s.]*$", re.I | re.U)


def _key(m: re.Match[str]) -> str | None:
    line = m.group(0).strip()
    if not (line.startswith("#") or m.group(1) or line.endswith(":")):  # chữ trơn "done" không phải tiêu đề
        return None
    return _KEY_OF.get(re.sub(r"\s+", " ", m.group(2).strip().lower()))


def parse(text: str | None) -> dict[str, str]:
    """→ {"outcome", "done", "open", "need", "structured"}. Dòng trước tiêu đề đầu tiên = câu kết quả (+ phần đã làm nếu không có
    tiêu đề "Đã làm"). Nội dung từng phần giữ nguyên Markdown."""
    s = strip_pointer(text)
    out = {"outcome": "", DONE: "", OPEN: "", NEED: "", "structured": ""}
    heads = [(m.start(), m.end(), k) for m in _HEAD.finditer(s) if (k := _key(m))]
    pre = s[: heads[0][0]].strip() if heads else s
    first, _, rest = pre.partition("\n")
    out["outcome"] = first.strip()
    if rest.strip():
        out[DONE] = rest.strip()
    for i, (_, end, k) in enumerate(heads):
        body = s[end: heads[i + 1][0] if i + 1 < len(heads) else len(s)].strip()
        out[k] = (out[k] + "\n" + body).strip() if out[k] and body else (out[k] or body)
    out["structured"] = "1" if heads else ""
    return out


_POINTER = re.compile(r"\n*_\(Đã rút gọn từ \d+ ký tự[^\n]*\)_\s*$")


def strip_pointer(text: str | None) -> str:
    """Bỏ dòng trỏ bản đầy đủ (`cap_pointer`) ở cuối — nó không thuộc phần "Cần bạn"/"Còn mở" nào."""
    return _POINTER.sub("", (text or "").strip()).strip()


def is_empty(section: str | None) -> bool:
    return not section or bool(_EMPTY.match(section.strip()))


def pick_summary(signal: str | None, final: str | None) -> str:
    """Bản tóm tắt lưu vào task (A3 plan-reply-ux): bản CÓ KHUNG "Đã làm / Còn mở / Cần bạn" thắng; hai bản cùng có (hoặc cùng
    không có) khung → bản của `task_complete(summary)` (agent viết CHỦ Ý làm báo cáo). Không bao giờ chọn theo độ dài."""
    a, b = (signal or "").strip(), (final or "").strip()
    if not a or not b:
        return a or b
    if parse(b)["structured"] and not parse(a)["structured"]:
        return b
    return a


def _close_fence(text: str) -> str:
    return text + "\n```" if text.count("```") % 2 else text


_SENT_END = re.compile(r"[.!?…。！？](?:[\"'”’)\]]*)(?=\s)")
_JOINERS = {"\u200d", "\ufe0f", "\ufe0e", "\u20e3"}


def _glued(text: str, i: int) -> bool:
    """Cắt NGAY TRƯỚC `text[i]` có tách một cụm ký tự (emoji ZWJ, dấu kết hợp, bộ chọn biến thể, màu da, cờ) không."""
    if i <= 0 or i >= len(text):
        return False
    c, prev = text[i], text[i - 1]
    if c in _JOINERS or prev == "\u200d" or unicodedata.combining(c) or 0x1F3FB <= ord(c) <= 0x1F3FF or 0xE0020 <= ord(c) <= 0xE007F:
        return True
    if 0x1F1E6 <= ord(c) <= 0x1F1FF:  # cờ = cặp ký tự vùng: cắt giữa cặp khi số ký tự vùng liền trước là lẻ
        n, j = 0, i - 1
        while j >= 0 and 0x1F1E6 <= ord(text[j]) <= 0x1F1FF:
            n, j = n + 1, j - 1
        return n % 2 == 1
    return False


def _fence_open(prefix: str) -> bool:
    return sum(1 for ln in prefix.splitlines() if ln.strip().startswith("```")) % 2 == 1


def _cut_point(text: str, room: int) -> int:
    """Vị trí cắt ≤ `room`, MỘT lượt, theo thứ tự ưu tiên: hết đoạn (dòng trống, ngoài khối mã) → hết dòng → hết câu → khoảng trắng →
    giữa chữ (không tách cụm emoji/dấu). Mốc ưu tiên cao chỉ được chọn khi giữ được ≥ nửa `room` (không bỏ quá nhiều chữ)."""
    half = room // 2
    head = text[:room + 1]
    para = [m.start() for m in re.finditer(r"\n[ \t]*\n", head) if m.start() <= room and not _fence_open(text[:m.start()])]
    lines = [m.start() for m in re.finditer(r"\n", head) if m.start() <= room]
    sents = [m.end() for m in _SENT_END.finditer(head) if m.end() <= room]
    spaces = [m.start() for m in re.finditer(r"[ \t]", head) if m.start() <= room]
    for cands in (para, lines, sents, spaces):
        good = [c for c in cands if c >= half]
        if good:
            return max(good)
    best = max([c for cands in (para, lines, sents, spaces) for c in cands if c > 0] or [0])
    if best:
        return best
    i = min(room, len(text))
    while i > 1 and _glued(text, i):
        i -= 1
    return i


def _cut_text(text: str, limit: int) -> str:
    """Cắt MỘT lần ≤ `limit` ký tự (kể cả "\n…" và dòng đóng khối mã nếu cắt trong khối mã) — `_cut_point`; không để khối mã hở,
    không cắt giữa hàng bảng (bảng Markdown là từng dòng) hay giữa cụm emoji."""
    if len(text) <= limit:
        return text
    room = max(1, limit - 6)  # chỗ cho "\n…" + "\n```"
    body = text[:_cut_point(text, room)].rstrip()
    return _close_fence(body + "\n…")


def _block(k: str, items: list[str], none: str) -> str:
    body = "\n".join(f"- {i}" for i in items) if items else f"- {none}"
    return f"**{LABELS[k]}**\n{body}"


def cap_summary(text: str | None, limit: int, pointer: str = "") -> str:
    """`tasks.result_summary` ≤ `limit` ký tự (+ dòng trỏ bản đầy đủ). Có khung → rút phần "Đã làm" trước, giữ câu kết quả +
    "Còn mở" + "Cần bạn" (thẻ kết quả của hub đọc ba thứ này); không đủ chỗ → cắt cả văn bản. Mỗi đường cắt đúng MỘT lần, theo
    đoạn/dòng/câu (`_cut_text`) — không dựng chuỗi rồi tách lại. `limit` ≤ 0 = không cắt. Kết quả ≤ `limit` (kể cả dòng trỏ) trừ khi
    `limit` quá nhỏ để chứa dòng trỏ — khi đó ≤ `limit` + dòng trỏ."""
    s = (text or "").strip()
    if limit <= 0 or len(s) <= limit:
        return s
    note = pointer.strip() or f"_(Đã rút gọn từ {len(s)} ký tự.)_"
    # Phần thân ≤ limit − dòng trỏ; trần quá nhỏ (< 80 ký tự thân) → thân ≤ limit, dòng trỏ nằm NGOÀI trần (kết quả ≤ limit + dòng trỏ).
    budget = limit - len(note) - 2 if limit - len(note) - 2 >= 80 else limit
    p = parse(s)
    out = ""
    if p["structured"]:
        head = [p["outcome"].strip()] if p["outcome"].strip() else []
        tail = [_block(OPEN, _bullets(p[OPEN]), "Không có"), _block(NEED, _bullets(p[NEED]), "Không cần gì")]
        label = f"**{LABELS[DONE]}**\n"
        room = budget - len("\n\n".join([*head, label, *tail]))
        if room > 80:
            out = "\n\n".join([*head, label + _cut_text(p[DONE] or "—", room), *tail])
    if not out:
        out = _cut_text(s, budget)
    return out + "\n\n" + note


DOC_PATH_RE = re.compile(r"^reports/\d{8}-\d{6}-[a-z0-9-]{1,40}(?:-\d{1,3})?\.md$")
# Khoá DO HUB ghi vào `tasks.result_json` (dispatcher) — agent không đặt được: `strip_hub_keys` gỡ chúng khỏi kết quả agent trả.
HUB_DOC_KEY = "_hub_report_doc"  # tài liệu `reports/…` giữ bản đầy đủ khi `result_summary` bị rút gọn (A3)
HUB_COMPOSED_KEY = "_hub_composed"  # task gốc: bản gộp `compose_root` nguyên văn khi `result_summary` của nó bị rút gọn
HUB_KEYS = (HUB_DOC_KEY, HUB_COMPOSED_KEY)


def cap_pointer(n_chars: int, doc: str | None = None, run_id: str | None = None) -> str:
    """Dòng trỏ bản đầy đủ đặt cuối `result_summary` đã rút gọn: tài liệu `reports/…` của hội thoại giao việc (nếu ghi được) và/hoặc
    run giữ nguyên văn. Chỉ để NGƯỜI đọc — hub không tin dòng này (agent viết được), đường dẫn tài liệu lấy từ `hub_doc`."""
    where = [f"`{doc}`"] if doc else []
    if run_id:
        where.append(f"kết quả run {run_id}")
    return f"_(Đã rút gọn từ {int(n_chars)} ký tự — bản đầy đủ: {' · '.join(where) or 'không lưu'})_"


def strip_hub_keys(result: Any) -> Any:
    """Kết quả agent trả (`task_complete(result)` / `result_json` của run) → bỏ khoá của hub (`HUB_KEYS`) để agent không giả được
    tài liệu bản đầy đủ. Không phải dict → giữ nguyên."""
    if isinstance(result, dict) and any(k in result for k in HUB_KEYS):
        return {k: v for k, v in result.items() if k not in HUB_KEYS}
    return result


def with_hub_doc(result: Any, doc: str | None) -> Any:
    """Ghi `HUB_DOC_KEY` vào `result_json` (dict hoặc None). Kết quả agent kiểu khác (list/chuỗi) → giữ nguyên, không ghi khoá
    (thẻ kết quả khi đó ghi tài liệu mới từ bản đã rút gọn)."""
    if not doc or not DOC_PATH_RE.match(doc):
        return result
    if result is None:
        return {HUB_DOC_KEY: doc}
    if isinstance(result, dict):
        return {**result, HUB_DOC_KEY: doc}
    return result


def hub_doc(result_json: Any) -> str | None:
    """Tài liệu bản đầy đủ hub đã ghi cho task (None nếu không có / sai định dạng)."""
    v = result_json.get(HUB_DOC_KEY) if isinstance(result_json, dict) else None
    return v if isinstance(v, str) and DOC_PATH_RE.match(v) else None


# ---------------------------------------------------------------------------------------------- kết quả tất định (A2)
OK, PARTIAL, FAILED = "ok", "partial", "failed"
FAILED_STATUSES = frozenset({"failed", "blocked", "cancelled", "crashed", "protocol_violation", "timed_out"})
ICONS = {OK: "✅", PARTIAL: "⚠️", FAILED: "❌", NEED: "🙋"}
# Dấu hiệu "chưa xong / hỏng" trong CÂU KẾT QUẢ (vi + en, không phân biệt hoa thường, theo ranh giới từ). Cụm phủ định của lỗi
# ("không có lỗi", "no errors", "0 failed"…) bị gỡ trước khi dò — tránh báo nhầm việc thành công là dở.
FAIL_MARKERS: tuple[str, ...] = (
    r"chưa", r"không thể", r"không được", r"không làm được", r"không tải được", r"không xong", r"lỗi", r"thất bại", r"thiếu",
    r"bị chặn", r"bỏ dở", r"dang dở", r"hỏng",
    r"fail(?:ed|s|ure|ing)?", r"errors?", r"missing", r"could ?n[o'’]t", r"cannot", r"can[’']t", r"unable",
    r"not (?:done|finished|completed)", r"blocked", r"incomplete", r"partial(?:ly)?",
)
_NEGATED_OK = re.compile(
    r"(?<!\w)(?:không|chẳng|ko)\s+(?:có\s+|còn\s+|gặp\s+|phát sinh\s+|bị\s+)?(?:lỗi|vấn đề)(?!\w)|"
    r"(?<!\w)(?:no|zero|0|without)\s+(?:errors?|failures?|failed|issues?|problems?)(?!\w)|"
    r"(?<!\w)0\s+(?:lỗi|thất bại)(?!\w)|"
    r"(?<!\w)chưa\s+(?:hề\s+)?(?:phát hiện|thấy|gặp|có|ghi nhận)\s+(?:\w+\s+){0,1}?(?:lỗi|vấn đề|sự cố)(?!\w)|"
    r"(?<!\w)no longer\s+(?:fail(?:s|ing)?|errors?)(?!\w)|"
    # việc ĐÃ LÀM nói về lỗi/thiếu: "sửa lỗi", "khắc phục lỗi", "fixed the error", "bổ sung phần thiếu", "added missing tests"
    r"(?<!\w)(?:đã\s+)?(?:sửa|khắc phục|xử lý|hết|fix(?:ed|es)?|resolved?|handled?)\s+(?:\w+\s+){0,2}?(?:lỗi|errors?|failures?|failing|failed|bugs?)(?!\w)|"
    r"(?<!\w)(?:bổ sung|thêm|add(?:ed|s)?)\s+(?:\w+\s+){0,2}?(?:thiếu|missing)(?!\w)",
    re.I | re.U)
_FAIL_RX = re.compile(r"(?<!\w)(?:" + "|".join(FAIL_MARKERS) + r")(?!\w)", re.I | re.U)


def has_fail_marker(text: str | None) -> bool:
    return bool(_FAIL_RX.search(_NEGATED_OK.sub(" ", text or "")))


def classify(task: dict[str, Any]) -> str:
    """Một task → ok / partial / failed, tất định từ dữ liệu: trạng thái hỏng → failed; xong mà "Còn mở" không rỗng hoặc câu kết
    quả có dấu hiệu hỏng (`FAIL_MARKERS`) → partial; còn lại ok."""
    if str(task.get("status") or "") in FAILED_STATUSES:
        return FAILED
    p = parse(task.get("result_summary"))
    if not is_empty(p[OPEN]) or has_fail_marker(p["outcome"]):
        return PARTIAL
    return OK


def _short(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def root_outcome(subs: list[dict[str, Any]]) -> tuple[str, str]:
    """Task gốc → (mức, câu kết quả) tính từ trạng thái + báo cáo của từng task con, không theo chữ agent tự viết."""
    n = len(subs)
    if not n:
        return OK, "Đã xong."
    levels = [classify(s) for s in subs]
    failed = [s for s, lv in zip(subs, levels) if lv == FAILED]
    partial = [s for s, lv in zip(subs, levels) if lv == PARTIAL]

    def names(xs: list[dict[str, Any]]) -> str:
        ns = [_short(str(x.get("title") or "(không tên)"), 60) for x in xs[:3]]
        return ", ".join(ns) + (f" và {len(xs) - 3} phần khác" if len(xs) > 3 else "")

    if len(failed) == n:
        s0 = failed[0]
        why = parse(s0.get("result_summary"))["outcome"] or str(s0.get("block_reason") or "") or str(s0.get("title") or "")
        return FAILED, f"Chưa làm được: {_short(why, 200).rstrip('.') or 'không rõ lý do'}."
    if failed:
        return PARTIAL, f"Xong {n - len(failed)}/{n} phần, {len(failed)} phần chưa làm được: {names(failed)}."
    if partial:
        return PARTIAL, f"Xong {n}/{n} phần, {len(partial)} phần còn việc dở: {names(partial)}."
    return OK, (f"Đã xong cả {n} phần." if n != 1 else "Đã xong phần việc.")


def _bullets(text: str) -> list[str]:
    """Phần một báo cáo → các ý (giữ khối mã nguyên một ý)."""
    items: list[str] = []
    cur: list[str] = []
    fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            fence = not fence
            cur.append(line)
            continue
        m = re.match(r"^[ \t]{0,1}[-*•][ \t]+(.*)$", line) if not fence else None
        if m:
            if cur:
                items.append("\n".join(cur).strip())
            cur = [m.group(1)]
        elif line.strip() or fence:
            cur.append(line if fence or line.startswith("  ") else line.strip())
    if cur:
        items.append("\n".join(cur).strip())
    return [i for i in items if i and not is_empty(i)]


def render(outcome: str, done: list[str], open_: list[str], need: list[str]) -> str:
    parts = [outcome.strip()] if outcome.strip() else []
    parts += [_block(DONE, done, "—"), _block(OPEN, open_, "Không có"), _block(NEED, need, "Không cần gì")]
    return "\n\n".join(parts)


def compose_root(subs: list[dict[str, Any]], *, open_extra: list[str] | None = None, need_extra: list[str] | None = None) -> str:
    """Kết quả task gốc đã tách thành task con: câu kết quả TẤT ĐỊNH (`root_outcome`); mỗi task con MỘT dòng ở "Đã làm" (chỉ câu kết
    quả — chi tiết nằm ở báo cáo của từng task con); "Còn mở"/"Cần bạn" gom từ các task con (ghi tên phần việc phía trước) + dòng
    của hub (`open_extra`/`need_extra`, vd nhánh tích hợp của luồng D). Không gọi LLM, không id nội bộ."""
    done, open_, need = [], [], []
    for s in subs:
        p = parse(s.get("result_summary"))
        title = str(s.get("title") or "").strip() or "(không tên)"
        who = f" — {s['assignee_agent_id']}" if s.get("assignee_agent_id") else ""
        lv = classify(s)
        mark = "" if lv == OK else f"{ICONS[lv]} "
        said = p["outcome"] or ("xong" if lv != FAILED else str(s.get("block_reason") or "chưa làm được"))
        done.append(f"{mark}**{title}**{who}: {said}")
        open_ += [f"{title}: {x}" for x in _bullets(p[OPEN])]
        need += [f"{title}: {x}" for x in _bullets(p[NEED])]
    _, outcome = root_outcome(subs)
    return render(outcome, done, open_ + list(open_extra or []), list(need_extra or []) + need)


_SINGLE = {OK: "Đã xong", PARTIAL: "Xong, còn phần chưa xong", FAILED: "Chưa làm được"}


def _root_level(task: dict[str, Any]) -> str | None:
    if not task.get("decomposed"):  # chỉ task gốc đã tách — `result_json` của task đơn là chữ của agent, không tin `outcome_level`
        return None
    rj = task.get("result_json")
    if isinstance(rj, dict) and rj.get("outcome_level") in (OK, PARTIAL, FAILED):
        return str(rj["outcome_level"])
    return None


def owner_level(task: dict[str, Any]) -> str:
    """Mức kết quả của task người giao: task gốc đã tách → mức `root_outcome` hub ghi lúc gộp (`result_json.outcome_level`);
    task đơn → `classify` (cùng luật)."""
    return _root_level(task) or classify(task)


def _flat_len(s: str) -> int:
    return len(re.sub(r"\s+", " ", s).strip())


def _bullet_block(label: str, items: list[str], each: int, more: int) -> str:
    lines = [f"- {_short(i, each)}" for i in items]
    if more:
        lines.append(f"- … (+{more} mục trong báo cáo)")
    return f"{label}:\n" + "\n".join(lines)


def _fit_need(items: list[str], room: int) -> tuple[str, bool]:
    """"Cần bạn" ≤ 5 gạch — LUÔN đủ số gạch trong thẻ; thiếu chỗ thì rút độ dài từng gạch (200 → 40), không bỏ gạch nào."""
    shown, more = items[:5], max(0, len(items) - 5)
    each = 200
    block = _bullet_block("Cần bạn", shown, each, more)
    while len(block) > room and each > 40:
        each -= 20
        block = _bullet_block("Cần bạn", shown, each, more)
    return block, bool(more) or any(_flat_len(i) > each for i in shown)


def _fit_open(items: list[str], room: int) -> tuple[str, bool]:
    """"Chưa xong" ≤ 3 gạch trong chỗ CÒN LẠI sau "Cần bạn": nhiều gạch nhất vừa chỗ (mỗi gạch ≤ 200, rút tới 60 nếu chật); phần không
    vừa → "+n mục trong báo cáo". Không gạch nào vừa → một dòng đếm."""
    if not items:
        return "", False
    for each in (200, 120, 60):
        for k in range(min(3, len(items)), 0, -1):
            block = _bullet_block("Chưa xong", items[:k], each, len(items) - k)
            if len(block) <= room:
                return block, k < len(items) or any(_flat_len(i) > each for i in items[:k])
    line = f"Chưa xong: {len(items)} mục — xem báo cáo đầy đủ."
    return (line if len(line) <= room else ""), True


def owner_report(task: dict[str, Any], *, card_max: int = 900,
                 read_doc: Callable[[str], str | None] | None = None) -> tuple[str, str | None]:
    """Báo cáo hub gửi người khi task (gốc) xong → (thẻ kết quả ngắn, toàn văn cho tài liệu — None khi thẻ đã đủ).

    Thẻ: dòng 1 = biểu tượng theo kết quả THẬT (✅ ⚠️ ❌; 🙋 khi có "Cần bạn") + câu kết quả do hub tính + tên việc (≤ 80);
    task đơn thêm câu kết quả của agent (≤ 200); "Chưa xong" ≤ 3 gạch, "Cần bạn" ≤ 5 gạch (mỗi gạch ≤ 200); KHÔNG có "Đã làm".
    Trần `card_max` ký tự (≤ 0 = không trần). Chỗ trong thẻ chia theo thứ tự ưu tiên: dòng 1 → "Cần bạn" (đủ số gạch, rút độ dài
    nếu chật) → "Chưa xong" (phần không vừa thành "+n mục") → câu của agent. Thiếu phần nào thì nói rõ agent không ghi.

    Toàn văn: task gốc đã tách → bản gộp + chi tiết TỪNG task con (`root_full_text`; tài liệu bản đầy đủ của task con đọc qua
    `read_doc(rel)` nếu có); task đơn → câu kết quả của hub + báo cáo của agent."""
    title = _short(str(task.get("title") or ""), 80)
    summary = str(task.get("result_summary") or "").strip()
    root = _root_level(task)
    level = root or classify(task)
    p = parse(summary)
    need_items = [] if is_empty(p[NEED]) else _bullets(p[NEED])
    open_items = [] if is_empty(p[OPEN]) else _bullets(p[OPEN])
    icon = ICONS[NEED] if need_items else ICONS[level]
    sentence = _short(p["outcome"], 200) if root and p["outcome"] else _SINGLE[level]
    head = f"{icon} {sentence.rstrip('.')}" + (f" — {title}" if title else "")
    if not summary:
        return head + "\n(Agent không để lại báo cáo kết quả — mở task để xem chi tiết.)", None
    note = ""
    if not p["structured"]:
        note = "_(Agent không ghi rõ phần còn mở / cần bạn — hỏi lại nếu cần.)_"
    elif not p[OPEN] and not p[NEED]:
        note = "_(Agent không ghi phần còn mở / cần bạn.)_"
    cap = card_max if card_max > 0 else 10 ** 9
    left = cap - len(head) - (len(note) + 1 if note else 0)
    omitted = bool(p[DONE].strip()) or bool(root)  # task gốc: chi tiết từng task con không bao giờ nằm trong thẻ
    need_block = ""
    if need_items:
        need_block, cut = _fit_need(need_items, left - 1)
        omitted |= cut
        left -= len(need_block) + 1
    open_block, cut = _fit_open(open_items, left - 1)
    omitted |= cut
    if open_block:
        left -= len(open_block) + 1
    agent_line = ""
    if not root and p["outcome"]:
        n = min(200, left - 1)
        agent_line = _short(p["outcome"], n) if n >= 40 else ""
        omitted |= not agent_line or _flat_len(p["outcome"]) > n
    card = "\n".join(x for x in (head, agent_line, open_block, need_block, note) if x)
    if len(card) > cap:  # an toàn cuối: dòng 1 + phần cố định đã vượt trần
        card = _cut_text(card, cap)
        omitted = True
    if not omitted:
        return card, None
    if root:
        return card, root_full_text(task, icon, read_doc)
    return card, f"{icon} {sentence}\n\n{summary}"


def _doc_body(doc: str) -> str:
    """Tài liệu `reports/…` → bỏ dòng tiêu đề `# …` do `store_report` thêm."""
    d = doc.strip()
    return d.partition("\n")[2].strip() if d.startswith("# ") else d


def root_full_text(task: dict[str, Any], icon: str, read_doc: Callable[[str], str | None] | None = None) -> str:
    """Toàn văn báo cáo task gốc đã tách: bản gộp (`compose_root`, nguyên văn nếu đã bị rút gọn khi lưu) + mục "Chi tiết từng phần"
    với báo cáo của từng task con — bản đầy đủ từ tài liệu `reports/…` của task con khi có (đường dẫn do hub ghi), không thì
    `result_summary` đã lưu."""
    rj = task.get("result_json") if isinstance(task.get("result_json"), dict) else {}
    composed = rj.get(HUB_COMPOSED_KEY) if isinstance(rj.get(HUB_COMPOSED_KEY), str) else None
    parts = [f"{icon} {(composed or strip_pointer(task.get('result_summary'))).strip()}"]
    subs = [s for s in (rj.get("subtasks") or []) if isinstance(s, dict)]
    if subs:
        parts.append("---\n\n## Chi tiết từng phần")
    for s in subs:
        name = str(s.get("title") or "").strip() or "(không tên)"
        who = f" — {s['assignee']}" if s.get("assignee") else ""
        body = None
        ref = hub_doc(s.get("result"))
        if ref and read_doc is not None:
            try:
                doc = read_doc(ref)
            except OSError:
                doc = None
            body = _doc_body(doc) if doc else None
        if body is None:
            body = str(s.get("summary") or "").strip() or "_(Không có báo cáo.)_"
        parts.append(f"### {name}{who}\n\n{body}")
    return "\n\n".join(parts)


def digest(text: str | None, limit: int = 700) -> str:
    """Một dòng cho sự kiện tick của điều phối viên: câu kết quả + "Còn mở" + "Cần bạn" trước (thứ nó cần để quyết bước tiếp),
    rồi mới đến phần đã làm nếu còn chỗ."""
    p = parse(text)
    flat = lambda s: re.sub(r"\s+", " ", s).strip()  # noqa: E731
    parts = [flat(p["outcome"])] if p["outcome"] else []
    if p["structured"]:
        parts += [f"Still open: {flat(p[OPEN]) or '-'}", f"Needs owner: {flat(p[NEED]) or '-'}"]
        if p[DONE]:
            parts.append(f"Done: {flat(p[DONE])}")
    elif p[DONE]:
        parts.append(flat(p[DONE]))
    s = " | ".join(parts)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def needs_owner(task: dict[str, Any]) -> bool:
    """Báo cáo có ghi việc người phải làm không (để chọn `notify_kind` need_human thay vì done)."""
    return not is_empty(parse(task.get("result_summary"))[NEED])
