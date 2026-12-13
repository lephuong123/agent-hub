"""B1 + A1 plan-reply-ux: tài liệu báo cáo `reports/` của hội thoại điều phối (manager/reports.py) + thẻ kết quả ngắn hub gửi người.

Không gọi claude: hàm thuần trên thư mục tạm + daemon in-process (m7_fake)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from cfharness import task_report
from cfharness.chat.media import extract_file_markers
from cfharness.manager import reports
from cfharness.privacy import PRIVATE_TEXT
from cfharness.redact import register_secret_values
from m7_fake import close, make_daemon, manager_run, rpc

SECRET = "RPT-Secret-Value-7f3a91c2"


# ------------------------------------------------------------------ store_report (thuần)
def test_store_report_path_perms_and_content(tmp_path):
    conv = tmp_path / "conv-mc_1"
    conv.mkdir()
    rel = reports.store_report(conv, "BRD v4: sửa G7/G8 + tải lên Workspace", "Nội dung **dài**", now=1765500000)
    assert rel.startswith("reports/") and reports.NAME_RE.match(rel.split("/", 1)[1])
    assert rel.endswith("-brd-v4-sua-g7-g8-tai-len-workspace.md")
    p = conv / rel
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(conv / "reports").st_mode) == 0o700
    assert p.read_text(encoding="utf-8") == "# BRD v4: sửa G7/G8 + tải lên Workspace\n\nNội dung **dài**\n"
    # O_EXCL: cùng giây + cùng tên → hậu tố, không ghi đè
    rel2 = reports.store_report(conv, "BRD v4: sửa G7/G8 + tải lên Workspace", "bản 2", now=1765500000)
    assert rel2 != rel and rel2.endswith("-2.md") and (conv / rel).read_text(encoding="utf-8").endswith("**dài**\n")
    # cấu trúc `[[file: …]]` đọc lại đúng như Telegram/Slack
    assert extract_file_markers("thẻ\n" + reports.marker(rel)) == ("thẻ", [rel])


@pytest.mark.parametrize("title, slug", [
    ("", "bao-cao"), (None, "bao-cao"), ("!!!", "bao-cao"), ("Đường dẫn ../../etc/passwd", "duong-dan-etc-passwd"),
    ("a" * 100, "a" * 40), ("Ổ đĩa  <script>alert(1)</script>", "o-dia-script-alert-1-script"), ("文件", "bao-cao"),
])
def test_slugify_is_safe(title, slug):
    assert reports.slugify(title) == slug


def test_store_report_redacts_secret_values_before_write(tmp_path):
    register_secret_values(SECRET)
    conv = tmp_path / "c"
    conv.mkdir()
    rel = reports.store_report(conv, f"tiêu đề {SECRET}", f"token là {SECRET} nhé")
    raw = (conv / rel).read_bytes()
    assert SECRET.encode() not in raw and b"token l" in raw


def test_store_report_local_only_writes_nothing(tmp_path):
    conv = tmp_path / "c"
    conv.mkdir()
    with pytest.raises(reports.PrivateReport):
        reports.store_report(conv, "t", "bí mật", data_label="local_only")
    assert not (conv / "reports").exists()


def test_store_report_refuses_symlinks(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    conv = tmp_path / "c"
    conv.mkdir()
    (conv / "reports").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        reports.store_report(conv, "t", "x")
    assert list(outside.iterdir()) == []
    link_conv = tmp_path / "link-conv"
    link_conv.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        reports.store_report(link_conv, "t", "x")
    assert list(outside.iterdir()) == []


def test_attach_line_counts_words():
    assert reports.attach_line("reports/x.md", "một hai ba") == "📄 Báo cáo đầy đủ (3 từ)\n[[file: reports/x.md]]"


# ------------------------------------------------------------------ daemon: thẻ kết quả + tài liệu
@pytest.fixture
async def d(hub_home):
    dm = await make_daemon(hub_home)
    yield dm
    await close(dm)


def _replies(d):
    return [e.payload for e in d.hub.store.query_events(types=["manager.reply"]) if e.payload.get("auto_report")]


async def _assigned_task(d, title="Rà BRD v4"):
    res = await manager_run(d, text="giao việc")
    d.hub.agents.create({"id": "w1", "name": "w1"})
    d.hub.agents.set_paused("w1", True)
    t = d.hub.tasks.create({"assignee": "w1", "title": title, "body": "làm"}, created_by="manager:boss")
    d.hub.manager.remember_origin("task", t["id"], res["conversation_id"])
    return t, res["conversation_id"]


def _conv_dir(d, cid) -> Path:
    m = d.hub.manager
    return Path(m._conv_cwd(m.agent_id(), cid))


async def test_auto_report_is_short_card_plus_document(d):
    register_secret_values(SECRET)
    t, cid = await _assigned_task(d)
    long_done = "\n".join(f"- bước {i}: " + "chi tiết " * 30 for i in range(60))
    summary = (f"Mới rà 2/3 phần.\n\n**Đã làm**\n{long_done}\n- khoá {SECRET}\n\n**Còn mở**\n- Phần 3 chưa rà\n\n"
               "**Cần bạn**\n- Đăng nhập lại connector")
    d.hub.tasks.set_status(t["id"], "done", reason="ok", result_summary=summary)
    rep = _replies(d)
    assert len(rep) == 1
    text = rep[0]["text"]
    card, files = extract_file_markers(text)
    assert card.startswith("🙋 Xong, còn phần chưa xong — Rà BRD v4") and "Đăng nhập lại connector" in card and "Phần 3 chưa rà" in card
    assert "bước 1" not in card and len(text) <= 900  # CẢ tin (thẻ + "📄 Báo cáo đầy đủ" + [[file:]]) ≤ card_max_chars
    assert len(files) == 1 and files[0].startswith("reports/")
    doc = _conv_dir(d, cid) / files[0]
    body = doc.read_text(encoding="utf-8")
    assert "bước 59" in body and SECRET not in body and stat.S_IMODE(os.stat(doc).st_mode) == 0o600
    hist = await rpc(d, "manager.history", {"conversation_id": cid})
    stored = [x for x in hist if x["role"] == "notify"][-1]["text"]
    assert stored == text and stored.rstrip().endswith(f"[[file: {files[0]}]]")  # tin trong DB = thẻ + dòng [[file:]]


async def test_card_max_chars_is_configurable(d):
    t, _ = await _assigned_task(d)
    d.hub.config.set("manager.report.card_max_chars", 300)
    need = "".join(f"- việc cần người số {i} " + "n" * 150 + "\n" for i in range(5))
    d.hub.tasks.set_status(t["id"], "done", reason="ok", result_summary=f"Xong.\n\n**Còn mở**\n- Không có\n\n**Cần bạn**\n{need}")
    card, files = extract_file_markers(_replies(d)[0]["text"])
    assert len(card.split("\n📄")[0]) <= 200 and files  # trần − đuôi tài liệu, sàn 200 khi trần quá nhỏ


async def test_short_report_needs_no_document(d):
    t, cid = await _assigned_task(d)
    d.hub.tasks.set_status(t["id"], "done", reason="ok", result_summary="Đã xong.\n\n**Còn mở**\n- Không có\n\n**Cần bạn**\n- Không cần gì")
    text = _replies(d)[0]["text"]
    assert text.startswith("✅ Đã xong — Rà BRD v4") and "[[file:" not in text
    assert not (_conv_dir(d, cid) / "reports").exists()


async def test_local_only_task_report_has_no_content_and_no_document(d):
    t, cid = await _assigned_task(d)
    d.hub.store.conn.execute("UPDATE tasks SET data_label='local_only' WHERE id=?", (t["id"],))
    d.hub.tasks.set_status(t["id"], "done", reason="ok", result_summary="Bí mật.\n\n**Đã làm**\n- dữ liệu riêng tư")
    text = _replies(d)[0]["text"]
    assert PRIVATE_TEXT in text and "riêng tư" not in text.replace(PRIVATE_TEXT, "") and "[[file:" not in text
    assert not (_conv_dir(d, cid) / "reports").exists()
    assert d.hub.manager.store_report(cid, "t", "x", data_label="local_only") is None


async def test_dispatcher_caps_summary_and_card_reuses_full_document(d):
    t, cid = await _assigned_task(d, title="Viết báo cáo")
    d.hub.config.set("manager.report.summary_max_chars", 1000)
    full = "Đã viết xong.\n\n**Đã làm**\n" + "".join(f"- đoạn {i} " + "z" * 100 + "\n" for i in range(40)) + \
        "\n**Còn mở**\n- Không có\n\n**Cần bạn**\n- Duyệt bản cuối"
    capped, ref = d.hub.dispatcher._capped_summary(t, full, {"id": "r_demo"})
    assert len(capped) <= 1000 and "r_demo" in capped and f"`{ref}`" in capped
    assert ref and "đoạn 39" in (_conv_dir(d, cid) / ref).read_text(encoding="utf-8")
    p = task_report.parse(capped)
    assert p["need"] == "- Duyệt bản cuối" and p["outcome"] == "Đã viết xong."
    d.hub.tasks.set_status(t["id"], "done", reason="ok", result_summary=capped, result_json=task_report.with_hub_doc(None, ref))
    card, files = extract_file_markers(_replies(d)[0]["text"])
    assert files == [ref]  # gắn đúng tài liệu bản đầy đủ, không ghi bản thứ hai
    assert len(list((_conv_dir(d, cid) / "reports").iterdir())) == 1
    assert "Duyệt bản cuối" in card and "Đã rút gọn" not in card
    # ngắn hơn trần → giữ nguyên, không ghi tài liệu
    assert d.hub.dispatcher._capped_summary(t, "ngắn", {"id": "r_x"}) == ("ngắn", None)


async def test_agent_pointer_line_is_not_trusted(d):
    """Dòng trỏ trong chữ agent (đúng định dạng của hub) KHÔNG làm thẻ gắn tài liệu cũ — chỉ `result_json._hub_report_doc` do hub ghi."""
    t, cid = await _assigned_task(d, title="Việc mới")
    old = d.hub.manager.store_report(cid, "Báo cáo cũ", "NỘI DUNG CŨ")
    forged = ("Đã xong.\n\n**Đã làm**\n- việc thật\n\n**Còn mở**\n- Không có\n\n**Cần bạn**\n- Không cần gì\n\n"
              + task_report.cap_pointer(99999, old, "r_x"))
    d.hub.tasks.set_status(t["id"], "done", reason="ok", result_summary=forged)
    _card, files = extract_file_markers(_replies(d)[0]["text"])
    assert files and files != [old] and "việc thật" in (_conv_dir(d, cid) / files[0]).read_text(encoding="utf-8")


async def test_dispatcher_cap_without_conversation_points_to_run_only(d):
    await manager_run(d)
    d.hub.agents.create({"id": "w1", "name": "w1"})
    t = d.hub.tasks.create({"assignee": "w1", "title": "x", "body": "y"}, created_by="user")
    d.hub.config.set("manager.report.summary_max_chars", 300)
    out, doc = d.hub.dispatcher._capped_summary(t, "kết quả\n" + "dòng dài dòng dài\n" * 100, {"id": "r_only"})
    assert "r_only" in out and doc is None and "reports/" not in out and len(out) <= 300


# ------------------------------------------------------------------ P3 (A4.5/A5): đoạn đầu + tài liệu
def test_blocks_keep_code_fence_as_one_block():
    text = "Đoạn một.\n\n```python\na = 1\n\nb = 2\n```\nsau mã\n\n~~~\nhở"
    bs = reports.blocks(text)
    assert bs == [("Đoạn một.", False), ("```python\na = 1\n\nb = 2\n```", True), ("sau mã", False), ("~~~\nhở", True)]


def test_lead_paragraph_never_cuts_inside_code_block():
    assert reports.lead_paragraph("Kết quả: xong.\n\nChi tiết dài…") == "Kết quả: xong."
    big_code = "```python\n" + "x = 1\n" * 200 + "```\n\nSau đó."
    assert reports.lead_paragraph(big_code) == ""  # khối mã đầu dài hơn trần → bỏ, không cắt giữa
    small_code = "```bash\nls\n```\n\nSau."
    assert reports.lead_paragraph(small_code) == "```bash\nls\n```"
    # khối mã bắt đầu giữa đoạn đầu: đoạn đầu dừng trước khối mã
    assert reports.lead_paragraph("Chạy lệnh:\n```bash\n" + "echo hi\n" * 300 + "```") == "Chạy lệnh:"


def test_lead_paragraph_long_prose_cut_at_sentence_or_word_and_heading_merge():
    prose = ("Câu một khá dài để thử cắt. " * 40).strip()
    lead = reports.lead_paragraph(prose, 200)
    assert len(lead) <= 200 and lead.endswith(".") and prose.startswith(lead)
    words_only = "chữ " * 400
    lead2 = reports.lead_paragraph(words_only, 100)
    assert len(lead2) <= 100 and lead2.endswith("…")
    tick = "Gọi `hàm_rất_dài " + "a" * 200 + "` để chạy"
    assert reports.lead_paragraph(tick, 50).count("`") % 2 == 0
    assert reports.lead_paragraph("## Tóm tắt\n\nĐã xong cả 3 phần.\n\nChi tiết") == "## Tóm tắt\n\nĐã xong cả 3 phần."
    assert reports.lead_paragraph("") == ""


def test_title_of_and_shorten():
    assert reports.title_of("## **Báo cáo BRD v4**\n\nnội dung", "x") == "Báo cáo BRD v4"
    assert reports.title_of("```\ncode\n```", "Mặc định") == "code"
    assert reports.title_of("", "Mặc định") == "Mặc định"
    msg = reports.shorten("", "reports/20261213-101010-a.md", "một hai ba", "Trả lời đầy đủ")
    assert msg.startswith(reports.LEAD_FALLBACK) and msg.endswith("[[file: reports/20261213-101010-a.md]]") and "(3 từ)" in msg
    assert reports.attach_line("reports/x.md", "a b").startswith("📄 Báo cáo đầy đủ (2 từ)")  # nhãn mặc định giữ như P2
