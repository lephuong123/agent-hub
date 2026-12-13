# plan-reply-ux P3 — cổng notify, trả lời cuối dài → tài liệu, đo tái phạm

Plan gốc: `docs/dev-notes/plan-reply-ux.md` (nhánh kế hoạch) — phần A4, A5, A7. Xếp trên P2 (`reply-ux-p2.md`). Không migration, không RPC mới,
không loại event mới (đo bằng audit `manager.notify_rejected`).

## Đã làm
- **A4 `_collect`**: `_report_task_done` trả CHÍNH chữ đã gửi (thẻ) thay cho bool; sự kiện `task_done` của tick mang `posted=True` +
  `posted_card` và tóm tắt cho tick = thẻ người đã thấy (không đưa lại `digest` của kết quả — tránh mời điều phối viên viết tin thứ hai).
- **A4 `tick_prompt`**: bỏ câu "only to add … a correction"; thay bằng "the owner already has the result card shown with it. Do NOT
  message … unless the card is factually wrong; then ONE message starting 'Đính chính:' of at most 2 sentences". Thêm `NOTIFY_BUDGET_NOTE`
  (≤ ~800 ký tự, phần dài thành tài liệu), câu cấm tường thuật tiến độ, ghi chú trình bày theo kênh (`format_note`) của các hội thoại có
  sự kiện trong lượt (mỗi loại kênh một lần; không có → câu chung "no headings or tables").
- **A4 cổng mã** `manager/notify_gate.py`, gọi đầu `ManagerOps.op_notify_owner` (giờ là `async`):
  1. `use_final_reply` — run `manager_kind` ≠ `tick` gửi vào chính `manager_conversation`.
  2. `already_reported` — audit `manager.notify` actor `hub` có `data.task_id` trong `manager.report.dedup_window_s` (1.800 s); chỉ nhận
     `Đính chính…`/`Correction…` ≤ 300 ký tự.
  3. `one_per_task` — audit `manager.notify` cùng `run_id` + `task_id` (audit notify của điều phối viên giờ ghi `task_id`).
  4. `progress_not_a_message` — không `kind=need_human` và không gắn việc đã kết thúc (task `done|archived`, hoặc `run_id` của run không
     phải điều phối viên đã ra khỏi `queued|running|waiting_human`).
  5. > `manager.report.notify_max_chars` (800) → `long_to_doc` (đoạn đầu + `reports/…md`, ghi trong `asyncio.to_thread`), kết quả tool có
     `stored_as_document` + ghi chú.
  Bị từ chối: `HubError(data={"reason":"notify_rejected","code":…})` — thông điệp tiếng Anh cho điều phối viên; `ManagerOps.call` không vẽ
  thẻ `manager.action` thất bại cho lý do này; audit `manager.notify_rejected{reason, task_id, kind, conversation_id, chars}` (không chữ),
  `error_code=<luật>`.
- **A5** `ManagerService._finish_run`: lượt không phải nhịp, trả lời > `reply_limit(channel)` (`reply_max_chars` 3.000 web/cli,
  `reply_max_chars_chat` 2.500 Telegram/Slack) → `reports.lead_paragraph` (đoạn đầu ≤ 600; khối mã là một khối nguyên — không bao giờ cắt
  giữa; khối mã đầu dài hơn trần → câu dự phòng) + "📄 Trả lời đầy đủ (N từ)" + `[[file: reports/…]]`. Không ghi được tài liệu (nhãn
  local_only của run, lỗi đĩa) → giữ nguyên chữ (không mất nội dung). `RESPONSE_STYLE`: dòng tóm tắt cuối chỉ cho trả lời cuối của lượt +
  "Proactive messages (notify) are one short paragraph…". `templates/manager.yaml`: "One message per finished task; never narrate progress",
  ngân sách độ dài trả lời. Mô tả tool `notify_owner` (hub_self) nêu cổng + thêm tham số `run_id`.
- **A7** `evals/style.py`: luật `notify_budget` (vai trò `notify` hoặc không vai trò + không yêu cầu → `notify_budget` 800; `card` → 900;
  `manager`/`tick` không áp). `style_report`: notify không run = `card`; chế độ khoảng thêm `notify_stats` (toàn khoảng, không theo `limit`):
  notify / tin người, số thẻ hub, p50/p90/max theo loại kênh (`telegram`, `telegram_group`, `slack`, `web`, `cli`; bỏ hội thoại nhịp), số cặp
  "✅ rồi lỗi" cùng `task_id` trong 600 s (audit `manager.notify`: tin sau bắt đầu ❌/⚠️, là "Đính chính", hoặc có `task_report.has_fail_marker`),
  số lần cổng từ chối theo luật. CLI `cfharness eval style` in khối này. `eval.style` vào `daemon.OFFLOAD_READS` (quét thêm audit).

## Lệch plan
- Luật 3 (`use_final_reply`) áp cả lượt **lịch** (`manager_kind=schedule`): trả lời cuối của lượt lịch cũng được giao người — notify vào cùng
  hội thoại là tin trùng.
- Luật 4 thêm đường hợp lệ `run_id` (run do điều phối viên khởi chạy đã kết thúc — sự kiện `run_done`), plan chỉ nêu task. `kind=done` không
  đủ (dễ thành "đã giao… xong").
- Luật 2 chặn cả `kind=need_human` cho task hub đã gửi thẻ (thẻ đã có "Cần bạn").
- Audit `manager.notify_rejected` KHÔNG đặt `outcome=denied` — luật hiển thị, không phải từ chối an ninh; `denied` sẽ làm nổ `audit_watch`
  `denied_burst` (≥ 5/10 phút) cho principal điều phối viên. Mã luật ở `error_code`.
- Ghi tài liệu trả lời cuối (A5) vẫn đồng bộ trong listener `_finish_run`: tin ≤ `MSG_MAX` (20.000 ký tự) — vài ms; chuyển sang thread sẽ
  đổi thứ tự `manager.reply` so với ghi DB mà các kênh dựa vào. Notify (A4.5) đi `asyncio.to_thread`.
- Ngân sách prompt tĩnh điều phối viên (`tests/test_prompt_budget.py`, 26.000 ký tự) chỉ còn ~65 ký tự trống ở nền P2 → luật mới viết RẤT gọn:
  `RESPONSE_STYLE` "close the final reply with a brief summary…" + "A notify is one short paragraph: the outcome and what the owner must do.";
  `manager.yaml` gộp vào dòng nhịp: "one message per finished task, never narrate progress" (bỏ phần ngân sách độ dài — đã có ở prompt nhịp,
  mô tả tool và cổng mã). Sau P3 prompt = đúng 26.000 — PR sau thêm chữ vào prompt tĩnh phải bớt chỗ khác hoặc nâng ngân sách có lý do.
- Plan ghi test ở `tests/test_eval_style.py`; tệp sẵn có là `tests/test_style_eval.py` — thêm vào đó.

## Test
`tests/test_manager_notify_gate.py` (5 luật — đường RPC `managerself.call` và lớp `ManagerOps.call`; A5 web/Telegram/tick/local_only; prompt,
template, schema tool), `tests/test_manager_reports.py` (`blocks`, `lead_paragraph`, `title_of`, `shorten`), `tests/test_style_eval.py`
(`notify_budget`, `notify_stats`, CLI), `tests/test_daemon_offload.py` (`eval.style`). Cập nhật `tests/test_manager.py`,
`test_manager_workstreams.py`, `test_manager_workstream_routing.py` (notify của lượt chat bị từ chối; notify routing dùng `kind=need_human`;
agent tạm dừng để task không tự xong → thẻ hub).
