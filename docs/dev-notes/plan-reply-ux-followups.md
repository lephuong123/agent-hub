# Kế hoạch xử lý nốt sau plan-reply-ux (v0.2.51)

Ngày: 2026-12-14. Nền: `docs/dev-notes/plan-reply-ux.md` (P1–P7 đã gộp ở #291, phát hành v0.2.51).
Nguồn việc: ghi chú của các agent kiểm tra từng PR + mục "chưa làm" trong plan gốc. Không có lỗi nặng; đây là lỗi nhỏ,
chỗ hở biên và vài tính năng bị hoãn vì cần chủ repo quyết.

## Tóm tắt

| PR | Tên | Người dùng thấy gì | Cỡ | Phụ thuộc |
|---|---|---|---|---|
| F1 | Nút "Đăng nhập lại / Đổi tài khoản" + `auth.blocked` luôn tới | Bấm một nút thay vì đọc hướng dẫn | M | Q1 |
| F2 | Cứng hoá đường báo cáo (thẻ kết quả + cổng notify) | Không còn thẻ/tin lạc trong ca biên | S | — |
| F3 | Thẻ việc và dải việc luôn đúng | Nhiều thẻ, nhiều việc vẫn cập nhật; bấm việc mở panel | M | — |
| F4 | Tài liệu báo cáo ở mọi bề mặt | 3D văn phòng hiện thẻ tài liệu; tin có mã không bị thu gọn sai | S | — |
| F5 | Lỗi, chờ, treo: hết ca biên | Câu hỏi tự trả lời lại vẫn giữ ảnh/tệp; ít báo "bị chặn" nhầm | M | — |
| F6 | Ngắt mạch phủ hết việc nền | Lịch của điều phối viên lỗi lặp cũng tự dừng | S | — |
| F7 | Kiểm thử trên Telegram/Slack/trình duyệt thật | — (chủ repo chạy) | S | F1–F5 |
| F0 | Test chập chờn trên CI | CI xanh ổn định | XS | — |

Thứ tự gộp đề xuất: F0 → F2 → F6 → F5 → F3 → F4 → F1 → F7. F2/F6 nhỏ, độc lập; F1 chờ câu trả lời Q1.

## Câu hỏi cho chủ repo

- **Q1 — Nút trên Telegram/Slack.** Quy tắc hiện tại: nút chỉ đi với chữ cố định của hub (không với nội dung agent) — tin
  `auth.blocked` là chữ cố định nên được phép. Nút mở URL cần `web.public_origin`; không có thì chỉ hiện lệnh
  `cfharness account login`. Đề xuất: nút URL khi có public_origin, ngược lại nút callback "Gửi link đăng nhập" (hub trả link
  một lần như `/dangnhap`). Đồng ý?
- **Q2 — Đăng nhập web bền qua khởi động lại.** Hiện phiên mất khi web khởi động lại (khoá ký ở RAM + `auth/web.json`).
  Đây là quyết định an ninh; plan này KHÔNG làm, chỉ ghi nhận. Muốn làm thì mở plan riêng (thiết bị tin cậy cho loopback?).
- **Q3 — `auth.blocked` với hub đã tự đặt `notify.<kênh>.events`.** Đề xuất coi `auth.blocked` như cảnh báo an ninh:
  luôn gửi, không qua bộ lọc events (tắt được bằng khoá riêng `notify.<kênh>.auth_alerts: false`). Đồng ý?

## F0 — Test chập chờn trên CI

- `tests/test_admin_console.py::test_secret_write_only_two_steps`: kiểm secret `abcd` không có trong nhật ký, nhưng chuỗi băm
  ngẫu nhiên đôi khi chứa `abcd` (đỏ 1 job CI của #291). Đổi giá trị secret thành chuỗi không phải hex (vd. `zz-secret-QX`).
- Rà các test khác kiểm "secret không xuất hiện" bằng chuỗi ngắn toàn ký tự hex.

## F1 — Nút "Đăng nhập lại / Đổi tài khoản" (+ Q1, Q3)

- Web: banner "Mất đăng nhập Claude" (`base.html`) và tin lỗi trong island Điều phối có nút → `/accounts` (đổi tài khoản)
  hoặc luồng `account.login` sẵn có. Nút island dùng `ACTIONS` có sẵn, không RPC mới.
- Telegram/Slack: theo Q1. Nút callback tiêu nonce trước khi gọi RPC (bất biến TG).
- `notify/base.py`: theo Q3, `auth.blocked` bỏ qua bộ lọc `events`; test cho hub có events tuỳ chỉnh.
- Island: nút "Thử lại ngay" cho tin `pending_retry` của P6 (gọi `turn_errors.fire` qua RPC người mới
  `manager.retry_now` — HUMAN_ONLY, MUTATING, audit) — phần bị hoãn của P6.
- Test: `tests/test_web_manager.py`, `tests/test_telegram.py`, `tests/test_slack.py`, `tests/test_sec_auth.py` (RPC mới).

## F2 — Cứng hoá đường báo cáo (P2/P3)

- `manager/service.py`: `_task_card` đưa vào trong `try` của `_report_task_done` — lỗi dựng thẻ rơi về báo cáo cũ thay vì mất tin.
- `task_report.cap_summary`: thôi tách lại chuỗi đã cắt; cắt một lần theo đoạn/câu, test với khối mã, bảng, emoji.
- `long_to_doc`: đọc DB qua `Store.read` (luồng đọc), không đọc `store.conn` từ thread pool.
- Ngoại lệ `run_id` của cổng notify: chỉ nhận run thuộc đúng hội thoại/task đang báo (hiện nhận mọi run đã xong).
- Khoá theo hội thoại quanh "kiểm trùng → ghi tin" để đóng cửa sổ TOCTOU (hai notify cùng lúc cho một việc).
- `rejected_counts` (số tin bị chặn trong `eval style`) tôn trọng bộ lọc `--since`/kênh.
- Test: `tests/test_task_report.py`, `tests/test_manager_notify_gate.py`.

## F3 — Thẻ việc và dải việc luôn đúng (P1/P5/P7)

- `static/coord/views.js`: tập "near" dùng `IntersectionObserver` (thẻ trong khung nhìn) thay vì `offsetParent`; > 12 thẻ sống
  vẫn xoay vòng làm mới.
- `tasks.get_many`: bỏ trần 50 ở phía web bằng cách chia lô (giữ trần mỗi lời gọi ở daemon).
- `manager.conv_work`: `work_ids` gồm cả run đứng sau thẻ việc; một task nằm ở nhiều hội thoại thì xuất hiện ở cả hai.
- Link việc trong dải/thẻ mở panel bên phải (như thẻ tài liệu P4) thay vì chuyển trang.
- "Chờ ngân sách" (P7) hiện cả trên trang Điều phối và Telegram/Slack, không chỉ /runs, run, agent.
- Telegram "đang gõ…": khởi động lại vòng gõ sau khi người duyệt giữa lượt.
- Dải việc: xem lại nhãn "đang chờ" thừa (gộp vào "cần bạn" hoặc ẩn khi 0).
- Test: `tests/coord_work_check.mjs`, `tests/test_manager_conv_work.py`, `tests/test_web_rpc_batch.py`.

## F4 — Tài liệu báo cáo ở mọi bề mặt (P4)

- 3D văn phòng (`static/office/chat.js`): dòng `[[file: …]]` thành "📄 tên — mở" (vẽ `fillText`, mở qua `/office/chat`
  JSON — không thêm HTML, không nới CSP; chữ vẫn là dữ liệu).
- Thu gọn "Xem đầy đủ": chỉ áp cho tin người đọc (trả lời/notify), không cho tin chứa một khối mã duy nhất; ngưỡng thành cấu hình.
- DocCard: thêm test hành vi bằng harness node như `tests/coord_work_check.mjs` (hiện chỉ có test đọc mã nguồn).
- Test: `tests/test_web_office.py`, harness mới `tests/coord_doccard_check.mjs`.

## F5 — Lỗi, chờ, treo: hết ca biên (P6/P7)

- `turn_errors.fire`: lượt chạy lại giữ ghi chú ảnh/tệp đính kèm của tin gốc (`images`, `files_note`).
- `dispatch/stuck.py`: task cha đã `done` rồi bị lưu trữ không tính là "mất" → không chặn con nhầm.
- Heuristic "lý do chặn có lệnh phải chạy tay": chặt hơn (cần khối mã hoặc dòng `$ …`), thêm ca dương/âm.
- Lỗi lớp auth trong `pending_retry`: có hẹn giờ dò `account.status` thay vì chỉ chờ event đổi tài khoản.
- Câu hỏi sinh từ lý do chặn: audit ghi actor là hub (`hub:stuck`), không phải agent.
- Cảnh báo an ninh không gửi được (chat chết): banner trên web (Cài đặt → Telegram đã có; thêm ở trang chủ).
- Duyệt muộn do điều phối viên quyết mà chạm trần ngân sách → cũng "chờ ngân sách" như người duyệt (hiện vẫn `resume_failed`).
- Event timeout: đánh số lần thử đúng (`attempt` bắt đầu từ 1, khớp `tasks.retry_timed_out`).
- Test: `tests/test_manager_retry.py`, `tests/test_task_stuck.py`, `tests/test_cost_guardrails.py`.

## F6 — Ngắt mạch phủ hết việc nền (P1)

- `kind_breaker`: thêm lịch đích điều phối viên (`schedule` → `manager`) — hiện chỉ phủ lịch đích agent/task.
- `evals/gate.py`: tôn trọng trạng thái tạm dừng của `eval_judge` (gate bỏ lượt, không chạy judge khi loại đó đang ngắt).
- Test: `tests/test_auth_kind_breaker.py`, `tests/test_eval_gate.py`.

## F7 — Kiểm thử trên nền tảng thật (thủ công, chủ repo chạy)

Danh sách kiểm (ghi vào `docs/dev-notes/plan-reply-ux.md` mục "Nghiệm thu thật" sau khi chạy):
1. Telegram: giao việc 3 phần → đúng 1 thẻ kết quả + 1 tệp `.md`; trả lời dài → 1 tin + tệp; chat chưa /start → không thử lại.
2. Slack: như trên trong DM và thread.
3. Web (Chrome + Safari): dải việc cập nhật không cần tải lại; thẻ tài liệu mở panel; "Xem đầy đủ"; /runs tự làm mới.
4. Mất đăng nhập: thu hồi token thử → banner + 1 tin; đổi tài khoản → việc chờ chạy tiếp, câu hỏi tự trả lời lại 1 lần.
5. `cfharness eval style --since 7d` trên hub thật: số tin chủ động / tin người giảm so với trước v0.2.51.

## Ngoài phạm vi

- Đăng nhập web bền (Q2) — chỉ làm khi chủ repo mở plan riêng.
- Đổi giao diện lớn của trang Điều phối.
