"""task_report.py — khung báo cáo task "Đã làm / Còn mở / Cần bạn": tách phần, chọn tóm tắt, gộp task gốc, chữ gửi người."""

from __future__ import annotations

from cfharness import task_report as r

REPORT = """Đã sửa lỗi đăng nhập.

**Đã làm**
- Sửa `auth.py`
- Thêm test

```bash
pytest
```

**Còn mở:**
- Chưa test trên Windows

## Cần bạn
- Duyệt PR #12
"""


def test_parse_sections_vi_and_en():
    p = r.parse(REPORT)
    assert p["structured"] and p["outcome"] == "Đã sửa lỗi đăng nhập."
    assert "`auth.py`" in p["done"] and "```bash" in p["done"]
    assert p["open"] == "- Chưa test trên Windows" and p["need"] == "- Duyệt PR #12"
    en = r.parse("Fixed it.\n### Done\n- a\nStill open:\n- None\n**Needs you**\n- Nothing")
    assert en["done"] == "- a" and r.is_empty(en["open"]) and r.is_empty(en["need"])


def test_plain_text_is_not_structured():
    for s in ("done", "Xong rồi.\nĐã sửa file a.py", ""):
        assert not r.parse(s)["structured"]
    assert r.parse("Xong rồi.\nĐã sửa file a.py")["done"] == "Đã sửa file a.py"


def test_pick_summary_prefers_structured_then_task_complete_never_length():
    assert r.pick_summary("explicit summary", "done") == "explicit summary"  # không khung cả hai → bản task_complete
    assert r.pick_summary("short", REPORT) == REPORT.strip()  # chỉ tin cuối có khung → tin cuối
    assert r.pick_summary(REPORT, "a much longer plain text final message without any headings at all, really long") == REPORT.strip()
    longer = REPORT + "\n" + "- thêm chi tiết dài dòng\n" * 50
    assert r.pick_summary(REPORT, longer) == REPORT.strip()  # cả hai có khung → task_complete, KHÔNG chọn bản dài hơn
    assert r.pick_summary("x", "y" * 5000) == "x"
    assert r.pick_summary(None, "x") == "x" and r.pick_summary("y", None) == "y" and r.pick_summary(None, None) == ""


def test_cap_summary_keeps_outcome_open_need_and_pointer():
    big = "Đã làm xong phần lớn.\n\n**Đã làm**\n" + "".join(f"- bước {i} " + "x" * 80 + "\n" for i in range(200)) + \
        "```python\nprint(1)\n" + "y = 2\n" * 50 + "```\n\n**Còn mở**\n- Chưa test Windows\n\n**Cần bạn**\n- Duyệt PR #12\n"
    ptr = r.cap_pointer(len(big), "reports/20261212-101010-bao-cao.md", "r_1")
    out = r.cap_summary(big, 4000, ptr)
    assert len(out) <= 4000 + len(ptr) + 2 and out.endswith(ptr)
    p = r.parse(out)
    assert p["outcome"] == "Đã làm xong phần lớn." and p["open"] == "- Chưa test Windows" and p["need"] == "- Duyệt PR #12"
    assert "_(Đã rút gọn" not in p["need"]
    assert out.count("```") % 2 == 0
    # không khung: cắt theo dòng, đóng khối mã đang mở
    plain = "Kết quả.\n```\n" + "dòng mã\n" * 1000
    cut = r.cap_summary(plain, 500)
    assert len(cut) < 600 and cut.count("```") % 2 == 0 and cut.rstrip().endswith("ký tự.)_")
    assert r.cap_summary("ngắn", 4000) == "ngắn" and r.cap_summary("x" * 5000, 0) == "x" * 5000
    # trần nhỏ: không còn sàn 200 — thân ≤ trần, dòng trỏ nằm ngoài trần
    small = r.cap_summary("dòng\n" * 200, 100)
    note = small.rpartition("\n\n")[2]
    assert len(small) - len(note) - 2 <= 100 and note.startswith("_(Đã rút gọn")
    ptr = r.cap_pointer(5000, None, "r_1")
    within = r.cap_summary("dòng\n" * 1000, 400, ptr)
    assert len(within) <= 400 and within.endswith(ptr)


def test_cap_summary_cuts_once_at_paragraph_sentence_never_inside_emoji_or_table_row():
    """F2: cắt MỘT lần theo đoạn → dòng → câu → khoảng trắng; bảng Markdown giữ nguyên hàng, khối mã đóng lại, cụm emoji nguyên vẹn."""
    # đoạn: cắt ở ranh giới đoạn (không giữa đoạn) khi giữ được ≥ nửa trần
    paras = "\n\n".join(f"Đoạn {i}: " + "nội dung khá dài. " * 8 for i in range(30))
    out = r.cap_summary(paras, 900)
    body = out.rpartition("\n\n")[0]
    assert len(out) <= 900 and body.endswith("…") and body[:-1].rstrip().endswith("nội dung khá dài.")
    # một dòng rất dài không xuống dòng → cắt ở hết câu, không giữa chữ
    line = " ".join(f"Câu số {i} kết thúc ở đây." for i in range(200))
    out = r.cap_summary(line, 500)
    assert len(out) <= 500 and out.partition("\n…")[0].endswith("ở đây.")
    # bảng: mỗi hàng là một dòng → không cắt giữa hàng
    table = "Kết quả đo.\n\n| cột A | cột B |\n|---|---|\n" + "".join(f"| hàng {i} | giá trị {i} |\n" for i in range(300))
    out = r.cap_summary(table, 700)
    rows = [ln for ln in out.splitlines() if ln.startswith("|")]
    assert rows and all(ln.endswith("|") for ln in rows) and len(out) <= 700
    # khối mã có dòng trống bên trong: không coi là ranh giới đoạn, đóng khối khi cắt trong khối
    code = "Đã chạy.\n\n```python\n" + "x = 1\n\n" * 400 + "```\n"
    out = r.cap_summary(code, 600)
    assert out.count("```") % 2 == 0 and len(out) <= 600
    # emoji ghép (ZWJ, màu da, cờ) liền nhau không khoảng trắng: không bao giờ tách cụm
    for unit in ("👨\u200d👩\u200d👧\u200d👦", "👍🏽", "🇻🇳", "❤️"):
        out = r.cap_summary(unit * 400, 300)
        head = out.partition("\n…")[0]
        assert len(out) <= 300 and head and len(head) % len(unit) == 0 and head == unit * (len(head) // len(unit)), unit
    # có khung: phần "Đã làm" bị cắt một lần, câu kết quả + Còn mở + Cần bạn nguyên vẹn, tổng ≤ trần
    rep = "Xong.\n\n**Đã làm**\n" + "Một câu dài về việc đã làm. " * 200 + "\n\n**Còn mở**\n- A\n\n**Cần bạn**\n- Duyệt PR #7"
    out = r.cap_summary(rep, 800)
    p = r.parse(out)
    assert len(out) <= 800 and p["outcome"] == "Xong." and p["open"] == "- A" and p["need"] == "- Duyệt PR #7"
    assert p["done"].endswith("…") and p["done"][:-1].rstrip().endswith("việc đã làm.")


def test_hub_doc_only_from_hub_keys_never_agent_text():
    doc = "reports/20261212-101010-a.md"
    assert r.hub_doc({r.HUB_DOC_KEY: doc}) == doc
    assert r.hub_doc({r.HUB_DOC_KEY: "reports/../../etc/passwd.md"}) is None and r.hub_doc("x") is None and r.hub_doc(None) is None
    # agent tự ghi khoá của hub vào kết quả → bị gỡ; hub ghi lại đúng tài liệu của nó
    forged = {"ok": 1, r.HUB_DOC_KEY: "reports/20200101-000000-gia.md", r.HUB_COMPOSED_KEY: "giả"}
    assert r.strip_hub_keys(forged) == {"ok": 1}
    assert r.with_hub_doc(r.strip_hub_keys(forged), doc) == {"ok": 1, r.HUB_DOC_KEY: doc}
    assert r.with_hub_doc(None, doc) == {r.HUB_DOC_KEY: doc} and r.with_hub_doc([1], doc) == [1]
    assert r.with_hub_doc({"a": 1}, None) == {"a": 1} and r.strip_hub_keys([1]) == [1]


def test_fail_markers_vi_en_and_negations():
    bad = ["Mới tải 2/3 phần, chưa xong", "FAIL vì thiếu công cụ", "Tôi chưa xoá và chưa tải được gì", "Không thể truy cập thư mục chung",
           "Lỗi 404 khi tải lên", "Upload failed", "Could not reach the server", "Couldn't upload part 3", "Blocked by sandbox",
           "Missing credentials", "Partially done", "Unable to log in", "Thất bại khi build", "Chưa có quyền ghi thư mục"]
    good = ["Đã sửa lỗi đăng nhập.", "Không có lỗi.", "Tests pass with no errors", "Fixed the login error", "Added missing tests",
            "Đã bổ sung phần thiếu", "Done.", "Đã tải lên đủ 3 phần", "0 failed, 120 passed", "Đã khắc phục lỗi build",
            "Đã xong, chưa phát hiện vấn đề gì", "Fixed the failing test", "Chưa gặp lỗi nào", "Tests no longer fail"]
    assert [t for t in bad if not r.has_fail_marker(t)] == []
    assert [t for t in good if r.has_fail_marker(t)] == []
    assert all(isinstance(m, str) for m in r.FAIL_MARKERS) and len(r.FAIL_MARKERS) >= 10


def _sub(title, summary, status="done", **kw):
    return {"title": title, "status": status, "result_summary": summary, **kw}


OK_SUM = "Đã tải lên đủ.\n\n**Đã làm**\n- tải 3 phần\n\n**Còn mở**\n- Không có\n\n**Cần bạn**\n- Không cần gì"
PARTIAL_SUM = "Mới tải 2/3 phần.\n\n**Đã làm**\n- tải phần 1, 2\n\n**Còn mở**\n- phần 3 chưa tải (connector hết đăng nhập)\n\n**Cần bạn**\n- Không cần gì"
# ba báo cáo "thật" (ẩn danh, theo §0.2 plan-reply-ux): hub từng gắn ✅ cho cả ba
REAL_PARTIAL = ("Đã sửa G7/G8 và tải 2/3 phần lên thư mục chung.\n\n**Đã làm**\n- Sửa mục G7, G8\n- Tải phần 1, 2\n\n**Còn mở**\n"
                "- Phần 3 chưa tải lên (connector hết đăng nhập)\n\n**Cần bạn**\n- Đăng nhập lại connector thư mục chung")
REAL_FAIL = "VERDICT: FAIL — thiếu công cụ đọc tệp để rà bản cuối.\n\n**Đã làm**\n- Đọc mục lục\n\n**Còn mở**\n- Chưa rà nội dung"
REAL_NOTHING = "Tôi chưa xoá và chưa tải được gì.\n\n**Đã làm**\n- Không có\n\n**Còn mở**\n- Gom 3 phần về 1 tệp\n\n**Cần bạn**\n- Không cần gì"


def test_classify_ok_partial_failed():
    assert r.classify(_sub("A", OK_SUM)) == r.OK
    assert r.classify(_sub("A", PARTIAL_SUM)) == r.PARTIAL  # "Còn mở" không rỗng
    assert r.classify(_sub("A", "Chưa làm được vì thiếu quyền.")) == r.PARTIAL  # câu kết quả có dấu hiệu hỏng
    for st in ("failed", "blocked", "cancelled"):
        assert r.classify(_sub("A", OK_SUM, status=st)) == r.FAILED
    for real in (REAL_PARTIAL, REAL_FAIL, REAL_NOTHING):
        assert r.classify(_sub("X", real)) != r.OK


def test_root_outcome_sentences_and_levels():
    assert r.root_outcome([_sub("A", OK_SUM), _sub("B", OK_SUM)]) == (r.OK, "Đã xong cả 2 phần.")
    assert r.root_outcome([_sub("A", OK_SUM)]) == (r.OK, "Đã xong phần việc.")
    lv, s = r.root_outcome([_sub("A", OK_SUM), _sub("B", OK_SUM), _sub("Tải phần 3", OK_SUM, status="failed")])
    assert lv == r.PARTIAL and s == "Xong 2/3 phần, 1 phần chưa làm được: Tải phần 3."
    lv, s = r.root_outcome([_sub("A", OK_SUM), _sub("B", PARTIAL_SUM)])
    assert lv == r.PARTIAL and s == "Xong 2/2 phần, 1 phần còn việc dở: B."
    lv, s = r.root_outcome([_sub("A", "Hết đăng nhập connector.", status="blocked"), _sub("B", "", status="failed")])
    assert lv == r.FAILED and s == "Chưa làm được: Hết đăng nhập connector."
    lv, s = r.root_outcome([_sub("A", "", status="blocked", block_reason="thiếu quyền ghi")])
    assert lv == r.FAILED and s == "Chưa làm được: thiếu quyền ghi."


def test_compose_root_gathers_open_and_need_without_ids_or_detail():
    out = r.compose_root([{"id": "t_1", "title": "A", "assignee_agent_id": "w1", "status": "done", "result_summary": REPORT},
                          {"id": "t_2", "title": "B", "status": "done", "result_summary": "xong phần 0"}])
    assert "t_1" not in out and "t_2" not in out
    p = r.parse(out)
    assert p["outcome"] == "Xong 2/2 phần, 1 phần còn việc dở: A."  # A còn mở "Chưa test trên Windows" → không viết cứng "đã xong cả"
    assert "⚠️ **A** — w1: Đã sửa lỗi đăng nhập." in p["done"] and "**B**: xong phần 0" in p["done"]
    assert "auth.py" not in out and "pytest" not in out  # bỏ extra[:8]: chi tiết nằm ở báo cáo từng task con
    assert p["open"] == "- A: Chưa test trên Windows" and p["need"] == "- A: Duyệt PR #12"
    empty = r.parse(r.compose_root([{"title": "B", "status": "done", "result_summary": "xong"}]))
    assert empty["outcome"] == "Đã xong phần việc." and r.is_empty(empty["open"]) and r.is_empty(empty["need"])


def test_owner_report_card_and_full():
    t = {"title": "Sửa login", "result_summary": REPORT}
    card, full = r.owner_report(t)
    assert card.splitlines()[0] == "🙋 Xong, còn phần chưa xong — Sửa login"
    assert "Duyệt PR #12" in card and "Chưa test trên Windows" in card and r.needs_owner(t)
    assert "auth.py" not in card and "Đã làm" not in card  # bỏ "Đã làm" khỏi thẻ
    assert full and "auth.py" in full and full.startswith("🙋 Xong, còn phần chưa xong")
    ok_card, ok_full = r.owner_report({"title": "Tải", "result_summary": OK_SUM})
    assert ok_card.startswith("✅ Đã xong — Tải") and ok_full and "tải 3 phần" in ok_full
    short_card, short_full = r.owner_report({"title": "X", "result_summary": "Xong.\n\n**Còn mở**\n- Không có\n\n**Cần bạn**\n- Không cần gì"})
    assert short_card.startswith("✅ Đã xong — X") and short_full is None  # thẻ đã đủ → không tài liệu
    plain, _ = r.owner_report({"title": "X", "result_summary": "xong"})
    assert "không ghi rõ phần còn mở" in plain  # không bịa "không cần gì"
    none_card, none_full = r.owner_report({"title": "X"})
    assert "không để lại báo cáo" in none_card and none_full is None
    assert not r.needs_owner({"result_summary": "Xong.\n**Cần bạn**\n- Không cần gì"})


def test_owner_report_real_reports_never_green():
    for real, icon in ((REAL_PARTIAL, "🙋"), (REAL_FAIL, "⚠️"), (REAL_NOTHING, "⚠️")):
        card, _ = r.owner_report({"title": "BRD v4", "result_summary": real})
        assert card.startswith(icon) and not card.startswith("✅"), card


def test_owner_report_root_uses_hub_outcome_level():
    subs = [_sub("A", OK_SUM), _sub("B", OK_SUM), _sub("Tải phần 3", "Hết đăng nhập.", status="failed")]
    root = {"title": "BRD v4: sửa G7/G8 + tải lên", "result_summary": r.compose_root(subs), "decomposed": 1,
            "result_json": {"subtasks": [], "outcome_level": r.root_outcome(subs)[0]}}
    card, _ = r.owner_report(root)
    assert card.splitlines()[0] == "⚠️ Xong 2/3 phần, 1 phần chưa làm được: Tải phần 3 — BRD v4: sửa G7/G8 + tải lên"
    allfail = [_sub("A", "Lỗi.", status="failed")]
    c2, _ = r.owner_report({"title": "Y", "result_summary": r.compose_root(allfail), "decomposed": 1,
                            "result_json": {"outcome_level": r.root_outcome(allfail)[0]}})
    assert c2.startswith("❌ Chưa làm được: Lỗi")
    # task ĐƠN: `result_json` là của agent → `outcome_level` agent tự ghi không được tin
    forged, _ = r.owner_report({"title": "Z", "result_summary": REAL_FAIL, "result_json": {"outcome_level": "ok"}})
    assert not forged.startswith("✅")


def test_owner_report_root_full_text_has_subtask_detail():
    subs = [_sub("Phần A", REPORT), _sub("Phần B", OK_SUM)]
    doc = "reports/20261212-101010-phan-b.md"
    root = {"title": "Gốc", "decomposed": 1, "result_summary": r.compose_root(subs),
            "result_json": {"outcome_level": r.root_outcome(subs)[0], "subtasks": [
                {"title": "Phần A", "assignee": "w1", "summary": REPORT, "result": None},
                {"title": "Phần B", "assignee": "w2", "summary": "bản rút gọn", "result": {r.HUB_DOC_KEY: doc}}]}}
    reads: list[str] = []

    def read_doc(rel):
        reads.append(rel)
        return "# Báo cáo đầy đủ — Phần B\n\nNỘI DUNG ĐẦY ĐỦ CỦA B"

    card, full = r.owner_report(root, read_doc=read_doc)
    assert full and "## Chi tiết từng phần" in full and "### Phần A — w1" in full and "Sửa `auth.py`" in full
    assert "### Phần B — w2" in full and "NỘI DUNG ĐẦY ĐỦ CỦA B" in full and "bản rút gọn" not in full and reads == [doc]
    assert full.count(r.parse(root["result_summary"])["outcome"]) == 1  # câu kết quả không lặp
    no_reader, full2 = r.owner_report(root)
    assert "bản rút gọn" in full2  # không đọc được tài liệu → tóm tắt đã lưu
    composed_full = {**root, "result_summary": "rút gọn\n\n_(Đã rút gọn từ 9 ký tự.)_",
                     "result_json": {**root["result_json"], r.HUB_COMPOSED_KEY: "BẢN GỘP NGUYÊN VĂN"}}
    assert "BẢN GỘP NGUYÊN VĂN" in r.owner_report(composed_full)[1]


def test_owner_report_card_limits():
    many_need = "Kết quả.\n\n**Còn mở**\n" + "".join(f"- mở {i} " + "o" * 300 + "\n" for i in range(6)) + \
        "\n**Cần bạn**\n" + "".join(f"- cần {i} " + "n" * 300 + "\n" for i in range(8))
    card, full = r.owner_report({"title": "T" * 200, "result_summary": many_need}, card_max=900)
    assert len(card) <= 900 and full is not None
    assert len(card.splitlines()[0]) < 140  # tên việc ≤ 80
    unlimited, _ = r.owner_report({"title": "T", "result_summary": many_need}, card_max=0)
    assert unlimited.count("- cần ") == 5 and "+3 mục trong báo cáo" in unlimited
    assert unlimited.count("- mở ") == 3 and "+3 mục trong báo cáo" in unlimited
    assert max(len(line) for line in unlimited.splitlines() if line.startswith("- cần")) <= 202


def test_owner_report_need_kept_when_open_items_are_long():
    long_open = "".join(f"- mở {i} " + "o" * 215 + "\n" for i in range(3))
    need = "".join(f"- cần bạn việc {i} " + "n" * 150 + "\n" for i in range(3))
    summary = "Kết quả " + "k" * 190 + ".\n\n**Đã làm**\n- a\n\n**Còn mở**\n" + long_open + "\n**Cần bạn**\n" + need
    card, full = r.owner_report({"title": "T" * 80, "result_summary": summary}, card_max=900)
    assert card.startswith("🙋") and len(card) <= 900 and full
    for i in range(3):
        assert f"cần bạn việc {i}" in card  # MỌI việc cần người còn trong thẻ
    assert "Chưa xong:" in card and ("mục trong báo cáo" in card or "xem báo cáo đầy đủ" in card or card.count("- mở ") == 3)
    # 5 việc cần người dài + trần nhỏ → rút độ dài từng gạch, không bỏ gạch nào
    five = "".join(f"- cần {i} " + "n" * 200 + "\n" for i in range(5))
    c2, _ = r.owner_report({"title": "X", "result_summary": "Xong.\n\n**Còn mở**\n" + long_open + "\n**Cần bạn**\n" + five}, card_max=600)
    assert len(c2) <= 600 and all(f"- cần {i} " in c2 for i in range(5))


def test_digest_puts_open_and_need_first():
    d = r.digest(REPORT, 200)
    assert d.startswith("Đã sửa lỗi đăng nhập. | Still open: - Chưa test trên Windows | Needs owner: - Duyệt PR #12")
    assert len(r.digest("x" * 2000, 100)) == 100
