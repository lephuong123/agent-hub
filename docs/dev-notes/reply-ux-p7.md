# plan-reply-ux P7 — C8 (/runs, Tổng quan) + D7 (đã làm)

Plan: `docs/dev-notes/plan-reply-ux.md` (nhánh kế hoạch). Không migration, không RPC mới. Một loại event mới: `run.resume_deferred`
(đã sinh lại `docs/schema/event.v1.json`). KHÔNG làm đăng nhập web bền qua khởi động lại (quyết định an ninh của chủ repo).

## C8 — /runs và Tổng quan
- `/runs`: bảng tách thành `_runs_table.html` (dùng chung trang + `GET /partials/runs`, giữ query lọc). Cột mới "Việc" (link
  `/tasks/<id>`, tiêu đề task autoescape, run không gắn task → "—") và "Kết thúc" (chỉ run đã kết thúc; run sống → "—").
  Cột đầu đổi tên "Lượt chạy". Dòng mang `data-id`/`data-status` (trạng thái hiển thị `present.run_state`).
- Tự làm mới: `GET /sse/runs[?agent=]` cùng mẫu `/sse/tasks` — chỉ gửi `{"t":"refresh"}` (không dữ liệu event), app.js dùng lại đúng
  khối `[data-sse-tasks]` (gom 400 ms, tải partial, nối lại có giãn, hỏi lại 15 s khi SSE chết). Bộ lọc thuần `app.runs_refresh`:
  `run.queued|started|resumed|resume_deferred`, event kết thúc run CHỈ `source=="hub"`, `approval.open|waiting_human|resolved`,
  `question.*` gắn run; `?agent=` → chỉ event của agent đó. Không thêm JS.
- Tổng quan: thẻ agent không có việc sống hiện dòng "Lượt gần nhất" = pill kết quả + giờ kết thúc. `tui.snapshot` thêm trường
  `last_run_ended_at` (cộng thêm, không đổi trường cũ).
- Test: `tests/test_web_runs_live.py`.

## D7 — tồn đọng đã chọn
- (a) Lượt chạy tiếp sau DUYỆT khi hết ngân sách ngày (`cost-guardrails.md`): người duyệt → miễn trần (đã có từ 2026-11-14), nay thêm
  đường "người cho phép MUỘN" của `deny_and_continue` (`ApprovalService._resume_late` truyền `budget_exempt=human_decided`; miễn trừ
  thực sự dùng → audit `budget.exempt_approved{late: true}` như `on_approval_resolved`). Quyết định muộn KHÔNG miễn mà chạm ngân sách vẫn
  là `resume_failed` (run gốc đã kết thúc — không còn `waiting_human` để xếp hàng; người `run continue`).
  Điều phối viên/hub quyết (không miễn) hoặc trần `admin` → KHÔNG còn `resume_failed`: run giữ `waiting_human` (+ khoá session),
  `runs.error` ghi "đã quyết duyệt — chờ ngân sách…", event `run.resume_deferred{reason: budget, scope, owner}` MỘT lần, hàng chờ ở
  `hub_state runs.approval_budget_wait`. `TaskDispatcher.tick` → `RunManager.retry_budget_waits()` (tối đa mỗi 30 s): còn chặn → chờ
  tiếp (không phát event lặp); hết chặn → resume như thường; run đã dừng/`run continue` → bỏ khỏi hàng. Chặn KHÔNG phải ngân sách
  (ESTOP, đăng nhập…) lúc quyết giữ hành vi cũ (failed + `resume_failed`); khi đã xếp hàng, `retry_budget_waits` bỏ lượt lúc
  ESTOP/đóng băng/đang xuất gói (như `RunManager.tick`) để ESTOP tạm thời không giết lượt đang chờ. Nhận diện chặn ngân sách: `runs.budget_block` (`Blocked.data` có
  `scope` + `owner`). Hiển thị: `provider.waits` + `run.get` gắn `queue_wait=budget_wait` → `present.display_state` "Chờ ngân sách" (chỉ khi không còn approval
  chờ; bề mặt không có dữ liệu này — TUI, 3D — vẫn hiện "Chờ duyệt").
- (b) `timed_out` không còn được coi như lỗi tạm thời 3 lần: run ad-hoc tự resume tối đa `recovery.auto_resume_timeout_max_attempts`
  (1; 0 = không) lượt VÌ TIMEOUT trong chuỗi (`auto_resume.timeout_attempts`; trần chung vẫn áp cho nguyên nhân khác). Event
  `run.auto_resume` `scheduled`/`exhausted` cùng báo `max_attempts` = trần timeout. Run làm việc của
  task chạm `max_runtime_s` → task `blocked` ngay (`tasks.retry_timed_out=false`, mặc định) với lý do hướng dẫn chia nhỏ/tăng giới hạn,
  giữ `retry_from_run_id` → `task unblock` chạy tiếp CÙNG session. `true` = hành vi cũ. Lead/review giữ nguyên.
- (c) Đổi tài khoản Claude đánh thức cả task chờ `backoff` VÌ HẠN MỨC (`rate_limit_hits > 0` VÀ run gần nhất của task `rate_limited` —
  `TaskDispatcher._last_run_rate_limited`; backoff vì crash sau một lần hạn mức không bị đánh thức) — không chỉ `rate_limit_reset`. Chọn lại
  đúng tài khoản đang dùng (`from == to`) thì backoff giữ nguyên. Backoff không do hạn mức không bị đụng.
- (d) Telegram "đang gõ…": vòng nhắc 4 s đã có (T-D) nhưng tắt sau 180 s và tắt hẳn ở lỗi gửi đầu tiên. Nay `TYPING_MAX_S` 1800 s,
  chỉ bỏ sau `TYPING_FAIL_MAX` (3) lỗi LIÊN TIẾP, và thôi nhắc khi lượt không còn `queued|running` (`ManagerChat._turn_live`: theo
  `continued_in_run_id` của run tiếp nối sau duyệt; dừng chờ duyệt → thôi). Slack dùng cùng vòng (nhịp 90 s riêng).
- Test: `tests/test_cost_guardrails.py` (mục 6), `tests/test_auto_resume.py` (timeout), `tests/test_team_task.py` (timeout task),
  `tests/test_accounts_ratelimit.py` (backoff), `tests/test_chat_typing.py`.
