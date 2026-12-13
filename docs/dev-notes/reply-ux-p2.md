# plan-reply-ux P2 — thẻ kết quả, kết quả tất định, pick_summary, `store_report`

Plan gốc: `docs/dev-notes/plan-reply-ux.md` (nhánh kế hoạch) — phần A1–A3 + B1. Không migration, không RPC/event mới.

## Đã làm
- **A1** `task_report.owner_report(task, card_max=900) -> (card, full|None)`: dòng 1 = biểu tượng + câu kết quả hub tính + tên việc (≤ 80);
  task đơn thêm câu kết quả của agent (≤ 200); "Chưa xong" ≤ 3 gạch, "Cần bạn" ≤ 5 gạch (mỗi gạch ≤ 200); bỏ "Đã làm". `full` = None khi
  thẻ đã chứa hết (báo cáo ngắn → không tạo tài liệu). `ManagerService._task_card` ghép thẻ + "📄 Báo cáo đầy đủ (N từ)" + `[[file: reports/…]]`.
- **A2** `classify` / `root_outcome` / `FAIL_MARKERS` (vi + en; cụm "sửa lỗi", "không có lỗi", "no errors", "added missing" được gỡ trước khi dò).
  `compose_root` mỗi task con MỘT dòng (bỏ `extra[:8]`); dispatcher ghi `result_json.outcome_level` cho task gốc → `owner_level`.
- **A3** `pick_summary`: bản có khung thắng, hoà → bản `task_complete`; `cap_summary` (rút "Đã làm" trước, giữ câu kết quả/Còn mở/Cần bạn, không để
  khối mã hở) + `cap_pointer` (dòng cuối, `parse` bỏ qua dòng này). Bản đầy đủ → `store_report` vào hội thoại giao việc (nếu có, không local_only);
  thẻ kết quả gắn lại CHÍNH tài liệu đó (`full_doc_ref`, chỉ tin đúng định dạng tên của hub ở dòng cuối).
- **B1** `manager/reports.py` `store_report(conv_dir, title, text)` + `ManagerService.store_report(conv_id, …)`: `reports/` 0700, tệp 0600,
  `O_EXCL|O_NOFOLLOW`, slug `[a-z0-9-]{1,40}`, che secret theo giá trị trước khi ghi, `data_label` → `PrivateReport` (không ghi gì).

## Lệch plan
- Biểu tượng ❌ chỉ khi KHÔNG phần nào xong (mọi task con failed/blocked/cancelled); task con "xong nhưng còn dở" (partial) tính là đã làm → ⚠️
  ("Xong n/n phần, m phần còn việc dở: …"). Plan viết "❌ không phần nào ok" — hiểu theo nghĩa đen thì một việc xong hết nhưng mỗi phần có ghi chú
  "Còn mở" sẽ thành ❌, sai với người đọc.
- 🙋 thắng ✅/⚠️/❌ khi có "Cần bạn" (câu kết quả vẫn nói rõ còn dở / chưa làm được).
- `summary_max_chars` nằm dưới `manager.report.*` (cùng nhánh với `card_max_chars`, như §3 của plan).
- Task gốc đã gộp cũng bị cắt theo trần (dòng trỏ mặc định, không tài liệu riêng — chi tiết ở từng task con).

## Test
`tests/test_task_report.py`, `tests/test_manager_reports.py`, `tests/test_task_report_dispatch.py`; cập nhật `tests/test_manager_direct.py`.
Web (thẻ tài liệu thay dòng `[[file:]]` thô) là P4 — đến lúc đó dòng `[[file: …]]` vẫn hiện thô trên web.
