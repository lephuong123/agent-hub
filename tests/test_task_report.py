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
    assert "_(Đã rút gọn" not in p["need"] and r.full_doc_ref(out) == "reports/20261212-101010-bao-cao.md"
    assert out.count("```") % 2 == 0
    # không khung: cắt theo dòng, đóng khối mã đang mở
    plain = "Kết quả.\n```\n" + "dòng mã\n" * 1000
    cut = r.cap_summary(plain, 500)
    assert len(cut) < 600 and cut.count("```") % 2 == 0 and cut.rstrip().endswith("ký tự.)_")
    assert r.cap_summary("ngắn", 4000) == "ngắn" and r.cap_summary("x" * 5000, 0) == "x" * 5000


def test_full_doc_ref_only_trusts_hub_pointer_format():
    assert r.full_doc_ref("a\n" + r.cap_pointer(10, None, "r_1")) is None
    assert r.full_doc_ref("a\n_(Đã rút gọn từ 10 ký tự — bản đầy đủ: `reports/../../etc/passwd.md`)_") is None
    assert r.full_doc_ref("_(Đã rút gọn từ 10 ký tự — bản đầy đủ: `reports/20261212-101010-a.md`)_\nthêm dòng") is None


def test_fail_markers_vi_en_and_negations():
    bad = ["Mới tải 2/3 phần, chưa xong", "FAIL vì thiếu công cụ", "Tôi chưa xoá và chưa tải được gì", "Không thể truy cập thư mục chung",
           "Lỗi 404 khi tải lên", "Upload failed", "Could not reach the server", "Couldn't upload part 3", "Blocked by sandbox",
           "Missing credentials", "Partially done", "Unable to log in", "Thất bại khi build"]
    good = ["Đã sửa lỗi đăng nhập.", "Không có lỗi.", "Tests pass with no errors", "Fixed the login error", "Added missing tests",
            "Đã bổ sung phần thiếu", "Done.", "Đã tải lên đủ 3 phần", "0 failed, 120 passed", "Đã khắc phục lỗi build"]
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
    root = {"title": "BRD v4: sửa G7/G8 + tải lên", "result_summary": r.compose_root(subs),
            "result_json": {"subtasks": [], "outcome_level": r.root_outcome(subs)[0]}}
    card, _ = r.owner_report(root)
    assert card.splitlines()[0] == "⚠️ Xong 2/3 phần, 1 phần chưa làm được: Tải phần 3 — BRD v4: sửa G7/G8 + tải lên"
    allfail = [_sub("A", "Lỗi.", status="failed")]
    c2, _ = r.owner_report({"title": "Y", "result_summary": r.compose_root(allfail), "result_json": {"outcome_level": r.root_outcome(allfail)[0]}})
    assert c2.startswith("❌ Chưa làm được: Lỗi")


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


def test_digest_puts_open_and_need_first():
    d = r.digest(REPORT, 200)
    assert d.startswith("Đã sửa lỗi đăng nhập. | Still open: - Chưa test trên Windows | Needs owner: - Duyệt PR #12")
    assert len(r.digest("x" * 2000, 100)) == 100
