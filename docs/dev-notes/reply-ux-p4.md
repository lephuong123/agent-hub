# plan-reply-ux P4 — thẻ tài liệu trên web, thu gọn tin dài, Telegram/Slack một tin + tệp

Plan gốc: `docs/dev-notes/plan-reply-ux.md` (nhánh kế hoạch) — phần B2–B4. Xếp chồng trên P2 (`store_report`, thẻ kết quả). Không migration,
không event mới. RPC mới: `manager.message_get` (đọc).

## Đã làm
- **B2 web** `web/manager_feed.py` `doc_cards` + `item_json(it, agent, conv)`: tách `[[file: …]]` bằng `chat.media.extract_file_markers` (chung với
  Telegram/Slack); dòng "📄 Báo cáo đầy đủ (N từ)" ngay trên dòng đánh dấu (P2 `reports.attach_line`) → `words`, cũng gỡ khỏi chữ. Item `manager`
  thêm `docs: [{path, name, words, run?}]`; `path` = `conv-<cid>/<rel>` mở bằng `/files/view?agent=<điều phối viên>` (gốc `<home>/workspaces` của
  `fileview.FileAccess.roots`), không biết hội thoại → `?run=<id>&path=<rel>`. Đường dẫn lạ (`/`, `~`, `..`, `\`, `:`, ký tự điều khiển) bị bỏ;
  daemon vẫn kiểm gốc/symlink/bí mật như mọi chip file. Tối đa 5 thẻ.
- `views.js` `DocCard`: "Mở" = `a.fchip-view` (files.js mở panel trượt `/files/view?…&panel=1`), "Tải .md" = `/files/raw?…&dl=1`.
- Tin `manager` > 4.000 ký tự có id đã lưu → `full: "/manager/message/<id>"`: CSS `.mm-long` (~18 dòng, mờ dần) + "Xem đầy đủ" (`a[data-xpanel]`).
  Route `GET /manager/message/{mid:int}[?panel=1]` (`web/manager.py`, `_mgr_message_body.html` có `.fview-card` cho files.js, `mgr_message.html`)
  đọc qua RPC `manager.message_get {message_id}` → `{id, conversation_id, role, text, run_id, ts}` — HUMAN_ONLY, ∈ `daemon.OFFLOAD_READS`, studio
  `Cap.READ`; chữ qua `present.md()` (tin người: `<pre>` autoescape); dòng `[[file:]]` thành nút xem tài liệu.
- Ngân sách JS island: 47.793/48.000 B gzip phục vụ, 65.284/66.000 B nguồn — không nâng ngân sách, không tách module (`dieu-phoi-island.md`).
- **B3** `manager/prompts.LONG_CONTENT_NOTE`: nội dung > ~30 dòng → `reports/*.md` + `[[file: reports/x.md]]`, chữ chat 2–5 dòng. Gắn vào ghi chú
  Telegram/Slack hiện có; web (`channel == "web"`) có `WEB_FILES_NOTE` (trước đây rỗng). Nằm trong tin user — không đổi system_prompt_hash.
- **B4** `chat.long_reply` (DEFAULTS mới, `document` | `split`, `config.validate_setting`): `ManagerChat.render_reply` ở chế độ `document` chỉ gửi
  khối đầu (MỘT tin, `split_md` theo khối nên không hở khối mã) + bản đầy đủ thành tệp `.md` (đường `send_document` có sẵn); `split` = cũ (≤ 4 tin
  "i/n", quá nữa mới kèm tệp). Thẻ kết quả của hub (≤ 900) luôn vừa một tin + tài liệu `[[file:]]`.

## Lệch plan
- Thu gọn áp cho MỌI tin `manager` > 4.000 ký tự (kể cả có tài liệu), không chỉ tin cũ không tệp — đơn giản hơn, vô hại.
- "Khối đầu" = khối đầu của `split_md` (≤ `CHUNK` 3.500 ký tự, ranh giới khối markdown), không phải "đoạn văn đầu ≤ 600" — phần rút gọn còn lại
  là việc của A5 (P3).
- Số từ chỉ có khi hub ghi dòng "📄 Báo cáo đầy đủ (N từ)"; tài liệu do điều phối viên tự viết hiện thẻ không có số từ (web không đọc tệp).
- Khoá `chat.long_reply` ở nhánh `chat` mới (top-level), như §3 plan; không thuộc `SECURITY_KEYS`.

## Test
`tests/test_reply_ux_p4.py` (doc_cards, item_json, XSS tên tệp, SSE `msg.done`, RPC + quyền + luồng đọc, panel/trang/404, mở tài liệu qua
`/files/view`, prompt B3, cấu hình B4, nguồn island); `tests/test_telegram_manager.py` (1 tin + tệp, thẻ hub, `split` giữ hành vi cũ);
`tests/test_slack.py`, `tests/test_slack_media.py` (1 tin + tệp files v2); ngân sách JS ở `tests/test_coord_island.py` + `test_coord_verify_r1.py`.
