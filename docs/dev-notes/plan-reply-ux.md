# Plan: trả lời gọn, báo cáo dài thành tài liệu, thấy việc đang chạy, dọn tồn đọng

Ngày lập: 2026-12-12. Nền: `main` @ v0.2.50 (đúng bản đang cài trên máy chủ). Số liệu lấy từ hub thật
(`~/.cfharness/hub.db` mở CHỈ ĐỌC, `logs/hub.log`, `logs/web.jsonl`) — 30 ngày gần nhất trừ khi ghi khác.

Bốn yêu cầu của chủ repo:
1. Trả lời của agent tới người dùng quá nhiều tin và quá dài → chỉ trả kết quả cuối, ngắn gọn.
2. Trên web, trả lời dài → thành tệp/tài liệu, người dùng bấm để xem; không cắt thành nhiều tin.
3. Web không cho thấy agent nào đang chạy / đã xong → khó nắm công việc.
4. Tìm các tồn đọng ảnh hưởng người dùng, đề xuất sửa.

---

## 0. Hiện trạng đo được

### 0.1 Số tin và độ dài (bảng `manager_messages`, trừ hội thoại nhịp)

| Kênh | Tin người | Trả lời trong lượt (`manager`) | Tin báo thêm (`notify`) | Độ dài TB notify | Dài nhất |
|---|---|---|---|---|---|
| Telegram (chat riêng) | 83 | 197 | **362** | 2.750 | **20.000** (chạm trần `MSG_MAX`) |
| Web | 43 | 41 | 44 | 3.466 | **20.000** |
| Telegram (nhóm) | 9 | 9 | 30 | 1.607 | 14.511 |
| Slack (gộp) | 24 | 34 | 11 | ~2.000 | 7.307 |

→ Mỗi tin người gửi kéo theo trung bình **~4,4 tin notify** trên Telegram. Trong 453 notify: **283 do hub tự sinh**
(`✅ Xong việc …`, `run_id` NULL) và **169 do điều phối viên** tự gửi thêm. Trên Telegram, 1 notify 14k ký tự = 4 tin
(`CHUNK=3500`, `MAX_CHUNKS=4`) + tệp `.md`.

### 0.2 Ví dụ thật (hội thoại web, 12/12 15:11–15:24)

```text
15:11:50 notify(hub)   ✅ Xong việc "BRD v4: sửa G7/G8 + tải lên…"   2.323 ký tự  (thực tế: mới tải 2/3 phần)
15:12:38 notify(hub)   ✅ Xong việc "Rà cuối BRD v4 (VERDICT)"       1.453 ký tự  (thực tế: FAIL vì thiếu công cụ)
15:13:41 notify(mgr)   "Anh/chị không cần làm gì: tôi đã giao par-ba…"   ← tường thuật tiến độ
15:15:18 notify(mgr)   "BRD v4 đang dừng vì connector hết đăng nhập…"
15:16:33 notify(hub)   ✅ Xong việc "BRD v4: gom về 1 tệp…"  (thực tế: "Tôi chưa xoá và chưa tải được gì")
15:23:14 notify(hub)   ✅ Xong việc "Chép BRD v4 vào thư mục chung"  ← nói đã xong
15:23:22 notify(mgr)   "BRD v4 chưa vào được thư mục chung… 404…"   ← mâu thuẫn tin ngay trên
15:24:18 notify(mgr)   "BRD v4 đã có trong thư mục chung…"           ← lại đảo
```

Người dùng thấy ✅ cho việc thất bại, rồi ba tin đảo chiều trong 1 phút.

### 0.3 Gốc rễ (mã trên `main`)

| Triệu chứng | Gốc | Chỗ |
|---|---|---|
| Báo cáo hub dài 10–16k | `owner_report` chép NGUYÊN `result_summary`; `compose_root` gộp mọi task con, mỗi con ≤ 8 gạch đầu dòng không giới hạn ký tự | `task_report.py` `owner_report`, `compose_root` |
| ✅ cho việc hỏng | `owner_report` luôn ✅; `compose_root` viết cứng "Đã xong cả n phần việc." bất kể task con báo gì | `task_report.py` |
| Tóm tắt dài thêm | `pick_summary` chọn bản DÀI HƠN giữa `task_complete(summary)` và tin cuối | `task_report.py` `pick_summary`, `dispatch/dispatcher.py` |
| Hai tin cho một việc | Sau khi hub đã gửi, `_collect` vẫn đẩy sự kiện `task_done`; prompt nhịp cho phép notify "để bổ sung… một đính chính" → kẽ hở | `manager/service.py` `_collect`; `manager/prompts.py` `tick_prompt` |
| Tường thuật tiến độ | Không có luật/cổng chặn notify "đã giao X, bạn không cần làm gì"; `RESPONSE_STYLE` còn khuyến khích "close with what was done / open / need" cho MỌI lượt nhiều bước | `prompt.py` `RESPONSE_STYLE`; `manager/ops.py` `op_notify_owner` |
| Không giới hạn độ dài thật | Chỉ có trần cứng 20.000 (`MSG_MAX`); `TELEGRAM_FORMAT_NOTE` "~3000" chỉ có trong prompt lượt chat, KHÔNG có trong tick; `evals/style.py` không bao giờ chấm notify (không có `request`) | `manager/service.py`, `manager/prompts.py`, `evals/style.py` |
| Telegram/Slack cắt nhiều tin | `render_reply` chia 3.500 × tối đa 4 | `chat/manager_chat.py`, `notify/telegram.py` |
| Web hiện nguyên khối | Không thu gọn, không "xem đầy đủ"; `[[file: …]]` chỉ hiểu trên Telegram/Slack, ghi chú prompt cho web rỗng | `web/manager_feed.py` `item_json`, `static/coord/views.js` `Item`, `manager/prompts.py` `deliverables_note` |

---

## 1. Nguyên tắc chung (áp cho cả 4 phần)

- **Một việc = một tin kết quả.** Người nhận đúng một tin khi việc họ giao kết thúc (xong / hỏng / cần họ). Tiến độ giữa chừng
  KHÔNG thành tin — nó là trạng thái sống trên thẻ việc (phần C).
- **Tin ngắn, tài liệu dài.** Tin chat ≤ ~800 ký tự (Telegram/Slack ≤ 1 tin). Chi tiết vào một tài liệu `.md` gắn kèm, mở được
  bằng một cú bấm ở mọi kênh.
- **Biểu tượng theo kết quả thật**, tính tất định từ dữ liệu task, không theo chữ agent tự viết.
- **Ép bằng mã, không chỉ bằng prompt.** Prompt nói; cổng trong `op_notify_owner` / `_finish_run` / `owner_report` bắt buộc.
- Giữ bất biến hiện có: chữ agent là DỮ LIỆU (`present.md()` cứng hoá, Telegram sau tiền tố cố định), nhãn `local_only`
  (`privacy.egress_ok`), che secret, tệp 0600, không symlink.

---

## Phần A — Trả lời gọn, một tin kết quả (yêu cầu 1)

### A1. Báo cáo việc xong của hub thành "thẻ kết quả" ngắn
`task_report.owner_report(task)` → trả `(card_text, full_text)`:

```text
⚠️ Xong 2/3 phần — BRD v4: sửa G7/G8 + tải lên Workspace
Chưa xong: phần 3 chưa tải lên (connector hết đăng nhập).
Cần bạn: đăng nhập lại connector thu-muc-ai.
📄 Báo cáo đầy đủ (1.950 từ)
```

- Dòng 1: biểu tượng + câu kết quả **do hub tính** (A2) + tên việc (≤ 80 ký tự).
- "Cần bạn" đầy đủ nhưng ≤ 5 gạch, mỗi gạch ≤ 200 ký tự; "Chưa xong" ≤ 3 gạch; **bỏ "Đã làm"** khỏi thẻ.
- Trần thẻ: `manager.report.card_max_chars` (mặc định 900). Phần vượt → chỉ ở tài liệu.
- `full_text` (bản hiện nay) → tài liệu (Phần B), không vào tin.

### A2. Kết quả tất định cho task gốc
`compose_root(subs)`:
- Phân loại từng task con: `ok` (status done + câu kết quả không chứa dấu hiệu hỏng), `partial` (done nhưng "Còn mở" không rỗng
  hoặc câu kết quả có dấu hiệu "chưa/không/lỗi/FAIL/thiếu"), `failed` (failed/blocked/cancelled).
  Dấu hiệu = danh sách cố định trong `task_report.FAIL_MARKERS` (vi + en), có test.
- Câu kết quả: "Đã xong cả n phần." / "Xong k/n phần, m phần chưa làm được: <tên>." / "Chưa làm được: <lý do đầu tiên>."
- Biểu tượng: ✅ tất cả ok · ⚠️ có partial/failed nhưng có ít nhất một ok · ❌ không phần nào ok · 🙋 có "Cần bạn".
- Bỏ `extra[:8]` khỏi báo cáo gốc (chi tiết đã nằm trong tài liệu từng task con).
- Áp cùng phân loại cho task đơn (không tách): `owner_report` đọc `parse(summary)` để chọn biểu tượng.

### A3. `pick_summary` chọn bản có cấu trúc, không chọn bản dài
Ưu tiên bản có đủ khung "Đã làm / Còn mở / Cần bạn"; hai bản cùng có khung → bản của `task_complete`. Lưu bản đầy đủ vào
tài liệu task (B1); `tasks.result_summary` giữ ≤ `report.summary_max_chars` (mặc định 4.000) + dòng trỏ tài liệu.

### A4. Chặn tin trùng sau báo cáo tự động
- `ManagerService._collect`: khi `_report_task_done` đã gửi (`posted=True`) → sự kiện `task_done` mang `posted_card` (chính thẻ
  người đã thấy) và cờ `posted=True`.
- `tick_prompt`: thay câu "only to add … a correction" bằng: *"The owner already has the result card shown below. Do NOT message the
  owner about this task unless the card is factually wrong; then send ONE message starting 'Đính chính:' of at most 2 sentences."*
- **Cổng mã** trong `ManagerOps.op_notify_owner`:
  1. `task_id` đã có báo cáo tự động trong `report.dedup_window_s` (mặc định 1.800 s) → chỉ nhận khi text bắt đầu bằng
     "Đính chính" / "Correction" và ≤ 300 ký tự; ngược lại trả lỗi tool `already_reported` (điều phối viên tự bỏ).
  2. ≤ 1 notify cho mỗi `task_id` trong một run.
  3. Trong lượt CHAT (run `kind=manager`, không phải tick) gửi vào CHÍNH hội thoại đang chat → từ chối `use_final_reply`
     (trả lời cuối của lượt đã là tin).
  4. Tin tường thuật tiến độ ("đã giao…", "đang làm…", "không cần làm gì") không có `task_id` của việc đã KẾT THÚC → từ chối
     `progress_not_a_message` (hiển thị bằng thẻ việc, Phần C). Nhận diện: notify không gắn task đã kết thúc và không có
     `need_human=true` → từ chối. Ngoại lệ có chủ đích: lỗi chặn mà chỉ người gỡ được → phải đi `ask_owner_permission`/câu hỏi.
  5. Trần ký tự: > `report.notify_max_chars` (mặc định 800) → hub tự cắt thành thẻ + tài liệu (B1), báo lại cho tool
     `stored_as_document` để điều phối viên biết.
- Ghi chú hành vi vào audit (`manager.notify_rejected{reason}`) để đo.

### A5. Trả lời cuối của lượt chat
- `_finish_run`: nếu trả lời > `report.reply_max_chars` (web 3.000, Telegram/Slack 2.500) → giữ đoạn đầu (tới hết đoạn văn
  đầu tiên ≤ 600 ký tự) + toàn văn thành tài liệu (B1). Không bao giờ cắt giữa khối mã.
- `RESPONSE_STYLE`: đổi dòng "After multi-step work, close with a brief summary…" thành chỉ áp cho **trả lời cuối của lượt
  chat**, thêm: *"Proactive messages (notify) are one short paragraph: the outcome and what the owner must do, nothing else."*
- `tick_prompt` thêm `format_note(channel)` + câu ngân sách độ dài; `templates/manager.yaml` thêm luật "one message per finished
  task; never narrate progress".

### A6. Lỗi của điều phối viên (xem D1) — thuộc phần này về mặt "một tin, dễ hiểu".

### A7. Đo và chặn tái phạm
- `evals/style.py`: luật `notify_budget` (notify ≤ 800, thẻ hub ≤ 900) áp khi `request` rỗng hoặc vai trò `notify`.
- `cfharness eval style --since 7d` in thêm: số notify / tin người, p50/p90/max độ dài theo kênh, số cặp tin "✅ rồi lỗi"
  cùng `task_id` trong 10 phút.
- **Mục tiêu nghiệm thu** (đo trên hub thật 7 ngày sau khi cài): notify/tin người ≤ **1,5** (hiện 4,4); p90 notify ≤ 900
  (hiện ~6k); 0 tin > 3.000 trong chat; 0 cặp ✅→lỗi.

### A8. Test
`tests/test_task_report.py` (thẻ, A2 phân loại, biểu tượng — có fixture lấy từ 3 báo cáo thật đã ẩn danh),
`tests/test_manager_notify_gate.py` (5 luật của A4, lớp tool + đường RPC), cập nhật `test_manager*.py` chỗ đếm notify,
`tests/test_eval_style.py`.

---

## Phần B — Báo cáo dài thành tài liệu bấm để xem (yêu cầu 2)

### B1. Lưu tài liệu (không migration)
- Thư mục: `<agent manager home>/workspaces/conv-<cid>/reports/<yyyymmdd-HHMMSS>-<slug>.md`, 0600, thư mục 0700,
  `O_EXCL`, tên slug `[a-z0-9-]{1,40}`. Đây đã là vùng `file.read`/`/files/view` đọc được (`docs/dev-notes/file-open.md` §4).
- Hàm duy nhất `manager/reports.py` `store_report(conv_id, title, text) -> rel_path` — dùng bởi A1 (báo cáo hub), A4.5 (notify
  quá dài), A5 (trả lời quá dài). Che secret theo giá trị (`redact`) TRƯỚC khi ghi.
- Tin trong DB = thẻ ngắn + một dòng `[[file: reports/<tên>.md]]` (cùng quy ước Telegram/Slack đang dùng).
- Nhãn `local_only`: task có nhãn → không ghi nội dung (giữ `PRIVATE_TEXT` như hiện nay); test.
- Dọn: tài liệu theo `retention.*` hiện có cho workspace hội thoại; đi cùng sao lưu (đã nằm trong `agents/`).

### B2. Web: thẻ tài liệu thay vì khối chữ
- `manager_feed.item_json`: tách dòng `[[file: …]]` bằng `chat.media.extract_file_markers` (dùng chung, đã kiểm symlink/secret),
  bỏ dòng đánh dấu khỏi `html`, thêm `docs: [{path, name, words}]`.
- `views.js` `Item`: vẽ thẻ "📄 <tên> · N từ — **Mở** (panel trượt `/files/view?…&panel=1`) · **Tải .md**". Viewer Markdown đã có.
- Dự phòng cho tin cũ/không có tệp: tin `manager` > 4.000 ký tự → thu gọn (hiện ~12 dòng, mờ dần) + nút "Xem đầy đủ" mở cùng
  panel với nội dung tin (route mới `GET /manager/message/<id>?panel=1`, đọc qua RPC chỉ đọc `manager.message_get` — HUMAN_ONLY,
  ∈ `OFFLOAD_READS`; render `present.md()`).
- Ngân sách JS: island ~44,7/45 KB gzip. Thẻ tài liệu tái dùng `FileChip` + CSS; nếu vượt → tách `Item` tài liệu sang module
  nạp lười hoặc nâng ngân sách có ghi chú trong `dieu-phoi-island.md`.

### B3. Điều phối viên tự viết tài liệu khi cần
`deliverables_note("web")` không còn rỗng: *"For long content (reports, plans, tables > ~30 lines) write a Markdown file under
reports/ and add `[[file: reports/x.md]]`; keep the chat text to the outcome in 2–5 lines."* Áp cho cả web, Telegram, Slack.

### B4. Telegram / Slack: một tin + tệp, không chia 4
- `ManagerChat.render_reply`: chế độ `chat.long_reply: document` (mặc định) → tin vượt 1 khối = khối đầu (tới hết đoạn) + gửi
  tài liệu bằng `sendDocument` / Slack files v2 (đường `deliver_files` có sẵn). `split` = hành vi cũ.
- Notify `auto_report`: luôn = thẻ (A1) + tài liệu, không bao giờ > 1 tin.
- Tin web mở trên Telegram: dòng `[[file:]]` không bao giờ lộ thô (đã gỡ ở `extract_file_markers`).

### B5. Test
`tests/test_manager_reports.py` (đường dẫn, quyền 0600, redact, local_only, slug lạ), `tests/test_web_manager_v2.py`
(thẻ tài liệu, thu gọn > 4.000, XSS trong tên tệp), `tests/test_telegram_manager.py` + `tests/test_slack.py` (1 tin + tệp),
`tests/test_coord_island.py` (ngân sách JS).

---

## Phần C — Thấy rõ việc đang chạy / đã xong trên web (yêu cầu 3)

Hiện có (`web/flow.py`, `static/coord/views.js`): khay "Cần bạn", panel "Đội đang làm gì" (chỉ agent KHÔNG rảnh), thẻ việc
dưới khối hành động của mỗi lượt. Khoảng trống:

| # | Khoảng trống | Hậu quả |
|---|---|---|
| G1 | **Lỗi**: `views.js` gửi `want.slice(-12)`, server cắt `WORK_MAX=12`, `want` chỉ tăng → thẻ cũ kẹt "đang tải…" mãi | Hội thoại dài = thẻ trống |
| G2 | Không có tổng hợp theo hội thoại ("3 đang chạy, 5 xong, 1 lỗi") | Phải cuộn tìm từng thẻ |
| G3 | Xong là biến khỏi "Đội đang làm gì" (`team_json` bỏ agent idle) | Không biết ai vừa xong |
| G4 | Thẻ task gốc không bung task con (agent thật đang làm) — `task.get` đã trả `subtasks` nhưng không vẽ | Thấy "Đang chạy" mà không biết ai, bao nhiêu phần |
| G5 | Tin báo cáo tự động không có link/trạng thái task | Chữ trơn, không bấm được |
| G6 | Thẻ không có giờ bắt đầu/kết thúc/thời lượng | Không biết việc "kẹt" hay "đang chạy bình thường" |
| G7 | Chỉ poll 5 s/20 s; `/api/manager/flow` p50 **2,8 s**, max **60 s** (152 lần `http.slow`) | Trạng thái trễ, trang ì |
| G8 | `/runs`, `/agents`, Tổng quan không tự cập nhật; `/runs` không link task, không giờ kết thúc | Trang khác cũng mù |

### C1. Sửa G1 (PR nhỏ, làm ngay)
Client chỉ hỏi id của thẻ đang trong khung nhìn (IntersectionObserver đã có `cvIO`) + thẻ còn `live`; server giữ trần 12
nhưng client xoay vòng. Test JS harness.

### C2. Dải "Việc của cuộc trò chuyện này" (G2, G6)
- RPC đọc mới `manager.conv_work{conversation_id, limit=50}` (HUMAN_ONLY như `manager.history`, ∈ `daemon.OFFLOAD_READS`):
  task có `manager_conversation_id = cid` (+ hậu duệ) và run điều phối viên khởi chạy trong hội thoại (`manager.action` đích
  run). Mỗi mục: `{kind, id, title, agent, state, label, tone, started_at, ended_at, duration_s, parts: {done, total}, step}` —
  trạng thái qua `present.display_state` (MỘT nguồn).
- `GET /api/manager/flow?conv=<cid>` trả thêm `conv_work` + `conv_counts {running, need, done, failed}`.
- Island: dải ghim trên ô nhập "▶ 3 đang chạy · 🙋 1 cần bạn · ✓ 5 xong · ✕ 1 lỗi" — bấm → mở danh sách (panel phải trên
  desktop, sheet dưới trên mobile) gồm hàng: tên việc, agent (avatar), pill trạng thái, "bắt đầu 12 phút trước" / "xong lúc
  15:23 · 4 phút", bước hiện tại. Nhóm: Cần bạn → Đang chạy → Đang chờ → Xong (24 h) → Lỗi.
- Trên mỗi khối hành động của lượt: dòng tóm "2 đang chạy · 1 xong".

### C3. Bung task con (G4)
`flow.work_task` dùng `subtasks` sẵn có: "3/5 phần xong" + hàng con (agent, trạng thái, bước) — thu gọn mặc định, bấm để mở.
Không thêm RPC (một `task.get`).

### C4. Đẩy trạng thái qua SSE (G7)
- `manager_feed.Converter.convert`: TRƯỚC `if not mine: return []`, sự kiện `task.status`, `run.started`, run kết thúc
  (`source=="hub"`) có id thuộc `Feed.work_ids[conv]` → khung `{t:"work", id, state, label, tone, ended_at}` (chỉ id + từ khoá,
  không chữ tự do). `Feed.work_ids` nạp từ ảnh chụp + `act.item` đích + `conv_work`.
- Client cập nhật thẻ tại chỗ; poll lùi về 30 s làm dự phòng.
- Ghi hợp đồng khung mới vào bảng trong `docs/dev-notes/dieu-phoi-island.md`.

### C5. "Vừa xong" trong "Đội đang làm gì" (G3)
`team_json` thêm `recent: [...]` = agent có `last_run_status` kết thúc trong 2 h (`tui.snapshot` đã trả `last_run_id`,
`last_run_status`), pill kết quả + giờ. Tối đa 8.

### C6. Tin báo cáo có thẻ (G5)
`present.mgr_message` giữ `task_id`, `notify_kind` cho MỌI notify (không chỉ `direct_*`); `item_json` truyền qua; `Item` vẽ
đầu tin bằng pill trạng thái + "Mở việc" (`/tasks/<id>` panel) + thẻ tài liệu (B2).

### C7. Hiệu năng `/api/manager/flow` (G7)
- Đo bằng `Server-Timing` sẵn có: tách phần `tui.snapshot` vs `task.get`×N.
- RPC đọc gọn `flow.snapshot` (chỉ cột cần: agent, state, current_run, last_tool, last_run_status) ∈ `OFFLOAD_READS` thay
  `tui.snapshot` nặng; `task.get` gộp thành `task.get_many{ids}` (một truy vấn).
- Gốc của các lần 60 s là daemon đứng (D4) — làm D4 trước.
- Mục tiêu: p95 < 300 ms khi daemon khoẻ.

### C8. Trang khác (G8)
- `/runs`: cột "Việc" link `/tasks/<id>`, giờ kết thúc, tự làm mới partial bằng SSE (cùng mẫu `/sse/tasks`).
- Tổng quan: thẻ agent hiện kết quả lượt gần nhất (pill + giờ).
- `/agents`: pill sống (poll 10 s partial) — thấp.

### C9. Telegram / Slack (tuỳ chọn, sau)
Lệnh `/viec` (Slack `/cfh viec`): danh sách việc của hội thoại theo nhóm như C2 (chỉ đọc, dùng `manager.conv_work`).

### C10. Test
`tests/test_web_flow_in_chat.py` (conv_work, counts, subtasks, recent, G1), `tests/test_web_manager_v2.py` (khung `work` SSE —
chỉ id/từ khoá, không chữ tự do), `tests/test_sec_auth.py` (`manager.conv_work`, `manager.message_get` ∈ HUMAN_ONLY),
`tests/test_perf_monitor.py` hoặc bench nhỏ cho `flow.snapshot`.

---

## Phần D — Tồn đọng ảnh hưởng người dùng (yêu cầu 4)

Xếp theo mức ảnh hưởng đo được. "Bằng chứng" = số liệu hub thật.

### D1. Lỗi của điều phối viên hiện thô tiếng Anh + mất câu hỏi — **CAO**
Bằng chứng: 30 ngày có **~280 tin** "(Điều phối viên không trả lời được: …)": 127 hạn mức ("You've hit your 5-hour limit…"),
96 OAuth hết hạn, 33 "API Error: Can't reach…". Người dùng phải gõ lại ("có bản v4 chưa?" → lỗi → "xong chưa có v4 chưa >").
Sửa:
- `ManagerService` (chỗ ghi tin lỗi lượt chat): thông điệp tiếng Việt theo lớp lỗi (`runs.fail_code`/`outcome`):
  hạn mức → "Tài khoản Claude đã hết hạn mức, mở lại lúc 17:10. Tôi sẽ tự trả lời khi đó." + nút "Đổi tài khoản";
  OAuth → "Phiên đăng nhập Claude đã hết hạn." + nút "Đăng nhập lại" (trang Tài khoản AI); mạng → "Không kết nối được
  Claude, tôi sẽ thử lại sau 1 phút."
- **Giữ câu hỏi chờ**: lượt chat hỏng vì `rate_limited|auth|network` → đánh dấu tin người `pending_retry` (hub_state theo hội
  thoại), tự chạy lại khi hạn mức mở / auth gỡ (`auth.cleared`) / đổi tài khoản; tối đa 1 lần chạy lại tự động / tin; không
  chạy lại nếu người đã gửi tin mới.
- Test: `tests/test_manager_retry.py`.

### D2. Mất đăng nhập Claude không bị chặn → hàng trăm run lỗi — **CAO**
Bằng chứng: **556 run** lỗi "Failed to authenticate: OAuth session expired and could not be refreshed" (+19 "OAuth token
revoked"); riêng eval **464 run trong 3 ngày** 04–06/12. Nhưng sự kiện `auth.blocked` chỉ có **2 lần**.
Gốc: `runs.AUTH_PATTERNS` không khớp "failed to authenticate", "oauth session expired", "could not be refreshed",
"token revoked" → `_detect_auth` không dựng `auth_block` → dispatcher/eval/lịch tiếp tục spawn.
Sửa:
- Mở rộng `AUTH_PATTERNS` (+ ca test lấy nguyên văn 3 thông điệp thật).
- Khi đã có `auth_block`: vòng eval/curator/graph_extract/lịch bỏ lượt (đã có cổng `submit` — kiểm cả đường `oneshot`).
- Ngắt mạch cấp kind: ≥ 5 run cùng `kind` lỗi cùng `error` trong 10 phút → tạm dừng kind đó 30 phút + sự kiện
  `run.repeated_failure` (đã có loại event) tới người một lần.
- Hiển thị: banner trên web + một tin Telegram "Mất đăng nhập Claude — [Đăng nhập lại]".

### D3. Task treo vô hạn mà người không biết — **CAO**
Bằng chứng: 3 task `todo` đứng **11–12 ngày** (`t_14bd83fa7b`, `t_c1496f7f66`, `t_3322876b2d`): phụ thuộc vào task cha đã
**archived** hoặc vào task `todo` khác đang treo → không bao giờ chạy. Task gốc `t_93498ac03e` "running" từ 29/11 với
`block_reason` = lệnh người phải chạy tay (sandbox chặn `git add`/`launchctl`) — chỉ nằm trong chữ, không thành "Cần bạn".
Sửa:
- Dispatcher: phụ thuộc vào task `archived|cancelled|deleted` → task con chuyển `blocked{dep_gone}` + sự kiện cho điều phối viên
  (không chờ mãi).
- Bộ dò "việc đứng yên": task mở không đổi > `tasks.stale_after_h` (mặc định 24 h) và không có run sống → sự kiện
  `task.stale` → điều phối viên xử lý (giao lại / huỷ) hoặc `ask_owner_permission`; hiện ở dải C2 nhóm "Đứng yên".
- `block_reason` chứa lệnh cho người → tạo câu hỏi có nút (hoặc thẻ "Cần bạn" với khối lệnh copy được), không chỉ là chữ.
- Lệnh dọn một lần cho hub hiện tại: liệt kê task treo → chủ quyết (không tự huỷ).

### D4. Daemon còn đứng event loop 20–53 s — **CAO** (gốc của web chậm, SSE trễ, G7)
Bằng chứng (v0.2.50, daemon chạy từ 09/12): `loop.stall` 19,6 s và 31,6 s hôm 12/12; trước đó tới 53 s. Stack trong
`logs/faults.log`: `daemon._events_query` → `store.query_events` (RPC `events.query` chạy trên loop) và
`admin_overview._collect_v2` → `store.cost_since` (vòng `admin_overview._loop`). 17k cảnh báo `loop.lag`.
Sửa: đưa `events.query` vào `daemon.OFFLOAD_READS`; `admin_overview.export_once` đọc DB qua `Store.read` (luồng đọc);
mở rộng kiểm tra "chặn tái phạm lời gọi chặn loop trong async" (#289) để bao hai chỗ này. Mục tiêu: 0 `loop.stall` / 7 ngày.

### D5. Thông báo Telegram gửi vào chat chết, cảnh báo an ninh không tới ai — **TRUNG BÌNH**
Bằng chứng: ~1.900 lỗi "chat not found" (158 hôm nay): `admin.alert` 1.254, `guard.blocked` 204, `golden.suggested` 216,
`auth.denied` 93… — mỗi sự kiện thử 5 lần. Một id trong `allowed_chat_ids` chưa từng `/start` bot.
Sửa: `QueuedNotifier` coi 400 "chat not found"/403 "bot was blocked" là lỗi vĩnh viễn → không thử lại, đánh dấu chat
`unreachable` (hub_state), hiện trên trang Cài đặt → Telegram + `hub doctor`; vẫn gửi tới chat còn sống. Cảnh báo an ninh
(`admin.alert`, `auth.denied`) không có chat nào nhận → banner web.

### D6. Báo cáo mâu thuẫn — **CAO** → xử lý ở A2 + A4.

### D7. Tồn đọng trong ghi chú dev (đã lọc, còn ảnh hưởng người dùng)

| Mục | Nguồn | Mức |
|---|---|---|
| Hết ngân sách ngày → lượt tiếp sau khi người đã DUYỆT bị `resume_failed` | `cost-guardrails.md` | cao |
| Câu hỏi qua `AskUserQuestion` của Claude không được bắt → không tới người ở kênh nào | `ux-plan.md` | trung bình |
| `timed_out` bị coi là tạm thời → việc quá lớn bị chạy lại 3 lần (tốn tiền) | `run-auto-resume.md` | trung bình |
| Task chờ `backoff` hạn mức không được đánh thức khi người đổi tài khoản | `plan-claude-accounts.md` | trung bình |
| Đăng nhập web chỉ ở RAM → khởi động lại/cập nhật là văng hết | `web.md`, `update.md` | trung bình |
| Telegram chỉ gửi "đang gõ…" một lần → lượt dài trông như treo | `M7-ui.md` | trung bình (C2/C9 giảm bớt) |
| Câu hỏi/duyệt của agent khác trong luồng việc chỉ hiện chấm đỏ ở tab | `dieu-phoi-island.md` | trung bình (khay "Cần bạn" đã gom một phần — cần kiểm lại) |
| Slack/Telegram/lane/đăng nhập tài khoản chưa nghiệm thu trên nền tảng thật | `slack.md`, `telegram.md`, `plan-filehub-lane.md`, `plan-claude-accounts.md` | cao (rủi ro), làm checklist thủ công |

(Lỗi cũ đã thấy trong dữ liệu nhưng đã sửa trên `main`: `build_system_prompt(pdf_note)` 21/11, `max_budget_usd phải > 0`
30/11, `Permission denied settings.json` 17/11 — không làm lại, chỉ thêm vào bộ test hồi quy nếu chưa có.)

---

## 2. Thứ tự PR

| PR | Nội dung | Phụ thuộc | Cỡ |
|---|---|---|---|
| **P1** | D2 (AUTH_PATTERNS + ngắt mạch theo kind) + D4 (bỏ 2 chỗ chặn loop) + C1 (thẻ kẹt "đang tải") | — | S |
| **P2** | A1–A3 (thẻ kết quả, kết quả tất định, pick_summary) + B1 (`store_report`) | — | M |
| **P3** | A4–A5 (cổng notify, trả lời cuối dài → tài liệu, prompt) + A7 (đo) | P2 | M |
| **P4** | B2–B4 (thẻ tài liệu web, thu gọn, Telegram/Slack 1 tin + tệp) | P2 | M |
| **P5** | C2–C6 (dải việc theo hội thoại, task con, SSE `work`, "Vừa xong", tin có thẻ) + C7 | P1 | L |
| **P6** | D1 (lỗi tiếng Việt + tự chạy lại câu hỏi) + D3 (task treo) + D5 (chat chết) | — | M |
| **P7** | C8 (/runs, Tổng quan) + D7 mục cao/trung bình được chọn | P5 | M |

P1 và P6 không chạm phần chat → làm song song với P2. Mỗi PR thêm dòng vào "Chưa phát hành" của `CHANGELOG.md`.

## 3. Cấu hình mới (đều có mặc định, không bắt buộc sửa tay)

```yaml
manager:
  report:
    card_max_chars: 900       # thẻ kết quả của hub
    notify_max_chars: 800     # notify của điều phối viên; vượt → tài liệu
    reply_max_chars: 3000     # trả lời cuối web (Telegram/Slack 2500); vượt → đoạn đầu + tài liệu
    dedup_window_s: 1800      # sau báo cáo tự động, chỉ nhận "Đính chính" ngắn
    summary_max_chars: 4000   # tasks.result_summary; bản đầy đủ ở tài liệu
chat:
  long_reply: document        # document | split (hành vi cũ)
tasks:
  stale_after_h: 24
```

Không migration DB (tài liệu là tệp; trạng thái `pending_retry`, chat `unreachable` ở `hub_state`). Khoá mới không thuộc
`SECURITY_KEYS` (chỉ hình thức hiển thị), riêng `tasks.stale_after_h` chỉ sinh sự kiện.

## 4. Nghiệm thu trên hub thật (sau P5)

- 7 ngày: notify/tin người ≤ 1,5; p90 độ dài notify ≤ 900; 0 tin chat > 3.000; 0 cặp "✅ → lỗi" cùng task.
- Giao một việc team 5 thành viên trên web: dải hiện "5 đang chạy" ngay (< 2 s), từng phần chuyển "Xong" không cần tải lại;
  kết thúc nhận đúng 1 thẻ kết quả + 1 tài liệu mở được.
- Cùng việc qua Telegram: đúng 1 tin + 1 tệp `.md`.
- Tắt đăng nhập (token hết hạn giả lập ở test; trên máy thật: đổi sang tài khoản hết hạn): ≤ 1 run lỗi rồi chặn, 1 tin
  "Đăng nhập lại", câu hỏi đang chờ tự trả lời sau khi đăng nhập.
- 7 ngày: 0 `loop.stall`; `/api/manager/flow` p95 < 300 ms.
