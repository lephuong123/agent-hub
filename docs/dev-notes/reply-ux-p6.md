# plan-reply-ux P6 — lỗi điều phối viên, task treo, chat Telegram chết (D1 + D3 + D5)

Plan gốc: `plan-reply-ux.md` (nhánh kế hoạch), phần D1, D3, D5. Không migration (trạng thái ở `hub_state`).

## D1 — lượt chat hỏng vì hạn mức / đăng nhập / mạng (`manager/turn_errors.py`)
- `classify(run)` chỉ đọc `outcome` + `error` (chữ do hub/CLI ghi), không bao giờ `summary`. Mẫu riêng bổ sung cho `runs.AUTH_PATTERNS`
  (không sửa mẫu đó — P1 sửa song song): "failed to authenticate", "oauth session expired", "could not be refreshed", "token revoked";
  hạn mức: "hit your … limit"; mạng: "can't reach", "unable to connect"…
- `fail_text` giữ tiền tố `chatview.FAIL_PREFIX` + dạng "(…: <nhãn> — <giải thích>)" để TUI/eval đọc như cũ; không còn chữ lỗi tiếng Anh.
- `manager.reply` lỗi mang thêm `fail_class`, `will_retry`, `retry_at` (ISO). Telegram/Slack thêm dòng "đổi tài khoản: /taikhoan"
  (`ManagerChat._fail_hint`, theo `bot.cmd`).
- Giữ câu hỏi: `hub_state["manager.pending_retry"] = {conv_id: {message_id, run_id, class, due, failed_ts…}}`. Chỉ lượt `chat`
  (không nhịp/lịch, không lượt chạy lại). Kích hoạt: hẹn giờ (reset hạn mức đã biết / `turn_retry.fallback_s` / `network_delay_s`),
  `auth.cleared`, `account.switched` (from ≠ to), `ratelimit.gate{open}`, hoặc một run cloud khác chạy xong SAU lượt hỏng (auth/mạng).
  Lúc chạy: bỏ nếu có tin người mới hơn, hội thoại lưu trữ/đổi điều phối viên; đăng nhập còn bị chặn → chờ; cổng hạn mức còn đóng →
  hẹn lại tới lúc mở; hội thoại đang bận → thử lại sau 30 s. Đánh dấu bị xoá TRƯỚC khi submit (tối đa 1 lần/tin); run chạy lại mang
  `run_opts.manager_retry_of`. Audit `manager.turn_retry`. Cấu hình `manager.turn_retry.{enabled, network_delay_s, fallback_s}`.
- (Đã xong ở F1, plan-reply-ux-followups) Web: tin lỗi tạm thời có nút «Thử lại ngay» (`POST /manager/retry_now`, chỉ chủ hội thoại —
  `conv_block`) + link trang Tài khoản Claude (`lazy/work.js`, đọc `fail_class`); Telegram/Slack: nút URL «Đăng nhập lại» (khi có
  `web.public_origin`) + «Đổi tài khoản» (khi > 1 tài khoản).

## D3 — task treo (`dispatch/stuck.py`, `hub.dispatcher.stuck`)
- `_promote`: cha archived / `deleted_at` / không còn → task con `blocked`, `block_reason` bắt đầu bằng `dep_gone:` (event `task.status`
  → điều phối viên nhận `task_blocked`). Gỡ blocked mà cha vẫn mất → lại blocked.
- `scan()` (từ `tick`, mỗi `tasks.stale_check_s`=600): task mở/blocked có `updated_at` cũ hơn `tasks.stale_after_h`=24, không run sống
  (kể cả task con), không hẹn `not_before` tương lai, không có câu hỏi đang chờ → event mới `task.stale` (một lần mỗi `updated_at`,
  `hub_state tasks.stale_reported`); `todo` chờ một cha cũng đứng yên không báo (chỉ gốc rễ). Điều phối viên nhận `task_stale`. Không bao
  giờ tự huỷ.
- `block_reason` có lệnh cho người (khối ```, dòng `$ `, hoặc backtick giống lệnh khi có từ gợi ý "chạy/lệnh/run/manually…") → câu hỏi
  `source=block_command`, `human_only` (không qua điều phối viên), phương án "Đã chạy xong" → trả lời = bình luận + gỡ blocked. Một lần mỗi
  nội dung lý do (`hub_state tasks.block_questions`, băm) — người huỷ câu hỏi thì không hỏi lại.
- Task không `blocked` (ca thật: gốc `running` có lệnh trong `block_reason`), không run sống → mở câu hỏi rồi chuyển `blocked` (giữ lý do;
  điều phối viên không nhận `task_blocked` trùng vì đã có câu hỏi). Còn run sống → chưa hỏi. "Đã chạy xong" → gỡ blocked +
  `stuck.after_command`: gốc đã tách việc → `_refresh_root` ngay (gộp/ghép khi task con xong); task về hàng chờ → `kick`; còn đứng yên
  không run → mục `task_owner_done` cho điều phối viên. Nhánh dự phòng trong `_try_continue`: câu hỏi `block_command` của task không blocked,
  không run sống → `after_command` (không chờ một `task.status blocked` sẽ không bao giờ đến). Người HUỶ câu hỏi → điều phối viên nhận
  `task_blocked` ngay (trước đó bị nén). Trả lời/huỷ xoá mục `tasks.stale_reported` của task.
- RPC đọc `task.stuck{hours?, limit?}` (HUMAN_ONLY, OFFLOAD_READS) + CLI `cfharness task stuck [--hours] [--json]` (∈ HUB_HUMAN_ONLY_CLI):
  lý do `dep_gone|blocked|stale|needs_command|waiting_on_stuck`, lệnh cần chạy, câu hỏi đang chờ, lệnh gợi ý — không đổi gì.
- Lệch plan (còn mở): dải việc web (C2) chưa có nhóm "Đứng yên" — task treo hiện qua câu hỏi "Cần bạn" (lệnh), tin `task_stale` cho
  điều phối viên và `cfharness task stuck`.

## D5 — chat Telegram chết (`notify/telegram.py`, `chat/base.py`)
- `permanent_chat_error`: 400 "chat not found" → `chat_not_found`; 403 bot bị chặn/đá/người dùng xoá tài khoản → `blocked`.
- `TelegramNotifier._send` gửi TỪNG chat: lỗi vĩnh viễn → `bot.mark_unreachable` (`hub_state telegram.unreachable`), bỏ chat đó, gửi tiếp
  chat khác; chat đã đánh dấu bị bỏ qua hẳn. Không chat nào nhận được → `TelegramError(permanent=True)` → `QueuedNotifier` không thử lại
  (`notify.failed{permanent: true}`) — CHỈ khi lượt đó vừa phát hiện chat chết; mọi chat đã đánh dấu từ trước → trả `{chats: 0,
  unreachable: n}` im lặng (không một cảnh báo + một event cho mỗi thông báo). Lỗi tạm thời (5xx, 429, mạng) vẫn backoff như cũ.
- Gỡ dấu: chat nhắn bot (qua allowlist), `record_peer` (cho phép lại), hoặc gửi thành công.
- Hiển thị: `telegram.status.unreachable_chats` (id + mã lý do + giờ) → nhãn cạnh người được phép ở Cài đặt → Telegram; `hub doctor`
  mục `telegram_unreachable` (warning; error khi không chat nào trong tập nhận cảnh báo an ninh — cùng luật `security_chats()`: nhóm
  trong allowlist khi `allow_groups`, chưa có nhóm → chat riêng — còn tới được, hoặc không còn chat nào).
- (Đã xong ở F5) Banner web "Cảnh báo an ninh không gửi được" (`badge.alerts_lost`) khi mọi chat nhận cảnh báo an ninh đều chết.

Test: `tests/test_manager_retry.py`, `tests/test_task_stuck.py`, `tests/test_telegram_unreachable.py`.

## F5 (plan-reply-ux-followups) — hết ca biên
- Chạy lại lượt chat: `ATTACH_OPT` (`run_opts.manager_attach_note`) = ghi chú ảnh/tệp của tin gốc (`images_note` + `files_note`, chỉ
  đường dẫn trong cwd hội thoại) → `attach_note` của mục chờ (chỉ khi tin được giữ là tin ĐẦU của run; tin steer không mang ghi chú) →
  nối vào prompt lượt chạy lại. Tin STEER có ảnh/tệp (không phải tin đầu của run): ghi chú lưu theo id tin ở
  `hub_state manager.steer_attach` (50 mục mới nhất, `TurnRetry.note_steer_attach`) → `hold` lấy theo id tin được giữ.
- Lớp `auth`: hẹn dò `claude auth status` mỗi `manager.turn_retry.auth_probe_s` (300 s; 0 = chỉ chờ event). Tới hạn → `_probe_auth`
  (async, ngoài luồng gọi; `fire` trả `waiting:auth_probe`); đăng nhập được → gỡ `auth_block` nếu còn (`auto_recheck`) + `fire(cid,
  "auth_probe")`; không → hẹn lại. Chữ ký `fire(cid, why)` không đổi.
- `TaskService.finished(t)`: `done`, hoặc `archived` còn `done_at` (xong rồi mới lưu trữ) — dùng ở `_promote`, `gone_parents`,
  `unblock`, `create`, `link`. Mở lại task đã xong/lưu trữ (retry) xoá `done_at`.
- `human_commands`: chỉ dòng `$ …`, khối mã shell (```bash/sh/zsh/console/powershell…) có dòng đầu giống lệnh, hoặc khối không khai
  ngôn ngữ có dòng đầu "lệnh + đối số" (không kết thúc `:`) KÈM từ gợi ý. Bỏ `lệnh` trong backtick một dòng.
  Sau đó (leftovers): khối không ngôn ngữ cần từ đầu chữ thường/đường dẫn; bỏ khối/dòng trông như log (`_looks_like_log`: mức log,
  mốc thời gian, Traceback, khung stack, từ đầu/từ thứ hai kiểu "Permission denied", "build failed") — cả khối shell khai rõ và dòng `$ …`.
- `questions.open(actor=)`: câu hỏi từ lý do chặn ghi audit actor `hub:stuck`, kênh `hub`.
- Banner "Cảnh báo an ninh không gửi được": `ChatBot.security_undeliverable()` (kênh bật + mọi `security_chats` ∈ `unreachable`) →
  `estop.get.alerts_undeliverable` (chỉ tên kênh) → `badge.alerts_lost` → `base.html` (mọi trang trừ Cài đặt).
- Phê duyệt muộn (`deny_and_continue`) do điều phối viên/hub quyết chạm trần ngày → `hub_state approvals.late_budget_wait` + event
  `run.resume_deferred{late, approval_id}`; `RunManager.retry_budget_waits` gọi `ApprovalService.retry_late_budget_waits`.
- Tự resume vì quá giờ: `auto_resume.attempt_no` — `attempt` của `scheduled|started|run.resumed` đếm lượt resume vì timeout (cùng
  thước đo `max_attempts` của trần timeout), bắt đầu từ 1.
