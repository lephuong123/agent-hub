# plan-reply-ux P1 — D2 + D4 + C1 (đã làm)

Plan: `docs/dev-notes/plan-reply-ux.md` (nhánh kế hoạch). Không migration, không loại event mới.

## D2 — mất đăng nhập Claude + ngắt mạch theo loại việc nền
- `runs.AUTH_PATTERNS` thêm thông điệp thật: "Failed to authenticate", "OAuth session expired", "could not be refreshed", "token revoked".
  `_detect_auth` xét cả `error` của run (không chỉ `summary`). Logic chung tách thành `RunManager.note_auth_failure(blob, run_id, runtime)`.
- Đường một-lần (`provider_routing.routed_oneshot`): `_CloudGate` bọc runtime — lượt CLOUD khi `auth_block` → bỏ lượt
  `Route("skip","auth_block")` (không spawn); lỗi đăng nhập của lượt cloud → `note_auth_failure` (dựng `auth_block`). Lượt local đi thẳng.
- `kind_breaker.py` (`hub.kind_breaker`): ≥ `runs.kind_breaker.threshold` (5) run cùng loại ∈ `kinds` (việc nền: eval, eval_judge, curator,
  graph_extract, graph_mirror, review, schedule) lỗi cùng `error_sig` trong `window_s` (600) → dừng loại đó `pause_s` (1800) +
  MỘT `run.repeated_failure{kind, count, window_s, pause_s, paused_until, error}`. Chặn ở `RunManager.submit` (`Blocked{data.kind_paused}`)
  và `routed_oneshot` (`kind_paused`). Ghi ở `_finalize`/`_finalize_error` + lượt một-lần cloud hỏng. `auth.cleared` → mở hết.
  Trạng thái dừng ở `hub_state runs.kind_breaker`; cửa sổ đếm ở RAM.
- Review job bị `auth_block`/`kind_paused` giữ `queued` (trước: failed → mất review). Eval gate hoãn (`deferred_no_eval`) khi `auth_block`
  (agent chạy cloud) hoặc loại `eval` đang dừng — không còn điểm 0 hàng loạt; post_apply không ghi `eval_entry_log` để lô sau chấm lại.
- Lịch: submit bị `Blocked` → lượt `skipped` (đường có sẵn).
- Hiển thị: `estop.get` thêm `auth_block` (bool) → nav badge → banner `#auth-banner` trong `base.html` (trừ Tổng quan/Cài đặt đã có banner
  riêng). Telegram/Slack: `auth.blocked` vào danh sách event mặc định + nhóm "Lỗi & ngân sách", chữ CỐ ĐỊNH (không đưa thông điệp lỗi ra
  ngoài). Cài đặt cũ có `notify.<kênh>.events` ghi tay thì phải tự thêm `auth.blocked`.

## D4 — event loop
- `events.query` đã ở `OFFLOAD_READS` từ v0.2.30 (test chứng minh chạy trên luồng đọc). Thêm: `run.get{events:true}` (trang run) và
  long-poll `mcp.events` đọc event qua `Store.read`.
- `AdminExporter.export_once_async`: `hub.status()` (RAM) trên loop, `collect(... status=)` + ghi file trên luồng đọc.
- `scripts/check_async_blocking.py`: thêm `query_events|cost_since|cost_today|export_once` gọi đồng bộ trong `async def`.

## C1 — thẻ việc kẹt "đang tải…" (G1)
- `coord/util.js` `pickWork(ids, near, got, rot, max)`: thẻ gần khung nhìn (không `data-cv`, đang hiện) + thẻ chưa nạp, rồi thẻ còn sống
  xoay vòng; thẻ đã kết thúc không hỏi lại. `views.js` gộp `work` qua các lần hỏi (`got`). Test: `tests/coord_timeline_check.mjs`.
  Ngân sách island phục vụ: 47.8/48 KB.
