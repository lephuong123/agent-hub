# M7 luồng MGR-UI — Điều phối viên trên web + Telegram

Nguồn: `docs/plan/M7-manager.md` (hợp đồng RPC `manager.*`, quyền sở hữu), `docs/dev-notes/M7-core.md` / docstring
`manager/rpc.py` (chữ ký cuối của MGR-CORE), `web.md` (WT-1, CSP), `telegram.md` (allowlist from.id, WT-8). Không migration, không RPC mới.

## 1. Kiến trúc
| File | Vai trò |
|---|---|
| `web/manager.py` | Trang `GET /manager` (chat theo conversation kênh `web`), `POST /manager/send` (`post_guard` → `manager.chat`, `_audit.channel=web`; header `X-Ahub-Fetch` → JSON, không → 303), `GET /sse/manager` (events.subscribe agent = điều phối viên, level detail), `GET /partials/manager` (khung trạng thái, htmx 10 s + sự kiện `mgr-tick`). Thao tác `manager_set`/`manager_unset` (RPC `manager.set`, HUMAN_ONLY ở daemon) thêm vào `ACTIONS` qua `register_actions` — luôn qua hộp xác nhận |
| `web/present.py` (cuối file) | Thuần: `mgr_target` (đích → link NỘI BỘ: chỉ loại đã biết agent/task/run/team/approval/learning/mcp + id khớp `^[A-Za-z0-9_.:\-]{1,128}$`, `quote`), `mgr_action_item`, `mgr_message` (role user/manager/notify/tick), `mgr_conv` |
| `web/templates/manager.html`, `_manager.html`, `_manager_status.html` | Trang; macro `item` (user/manager/action/note), `pending`, `side_action`; khung trạng thái (dùng cả ở Tổng quan, `compact`) |
| `web/static/app.js` (khối "Điều phối"), `app.css` (khối `.mm*`, `.mgr-*`) | Gửi bằng fetch (khoá phiên `k` đã gắn ở pha capture), khung "đang trả lời" theo `run_id`, chữ chạy (delta → `textContent`), thay bằng trả lời đã vẽ phía server; đệm tin SSE tới trước khi fetch trả `run_id`; tin `notify` chèn trước khung đang trả lời; Ctrl/⌘+Enter |
| `chat/manager_chat.py` | `ManagerChat` (`hub.telegram.manager`): tin thường → `manager.chat(channel=telegram:<chat>)`, reply → đúng conversation, `/moi`, nhận `manager.reply` → gửi khung WT-8, báo khi run kết thúc không có trả lời |
| `chat/bot.py` (chạm nhỏ) | Gắn `ManagerChat`, chuyển event `manager.*`/kết thúc run, nhánh tin thường + reply, lệnh `/moi` `/new`, HELP; `call()` dùng `daemon._mutating` (= `auth.all_mutating()`, gồm `MUTATING_MANAGER`) để `manager.chat` từ Telegram mang `_audit.channel=telegram:<id>` + audit `telegram.command` |
| `web/manager_stub.py` | STUB `manager.*` cùng chữ ký (chỉ test/demo; `install()` không làm gì khi daemon đã có `manager.get`). Test XSS/notify cài `force=True` để điều khiển nội dung |
| `web/demo.py` | `seed_manager`: chỉ định `dieu-phoi`, một cuộc trò chuyện web + 3 thẻ hành động (nội dung tiếng Việt; với MGR-CORE thật sửa `manager_messages` trong tiến trình demo) |

Chạm file dùng chung (chỉ thêm): `web/app.py` (route, `overview` lấy `mgr_state`, đăng ký `ACTIONS`), `web/templates/base.html` (menu
"Điều phối" ĐẦU), `overview.html` (khung "Điều phối viên"), `teams.html` (`id="team-<id>"` cho link thẻ hành động), `tests/telegram_fake.py`
(`sendChatAction`).

## 2. Hợp đồng dùng (MGR-CORE)
- `manager.get` → `agent_id`, `last_tick`, `next_tick`, `tick{…}`; `manager.conversations{channel:"web"}`; `manager.history` (cũ → mới).
- `manager.chat{channel, text, conversation_id?}` — KHÔNG gửi `conversation_id` = hội thoại mới. Web mặc định mở hội thoại web mới nhất
  (`?c=` chọn, `?new=1` mới); Telegram tự nhớ hội thoại hiện tại theo chat (`hub_state telegram.mgr_conv`), `/moi` xoá. Trả `steered=true`
  khi hội thoại đang có run → JS không tạo khung "đang trả lời" thứ hai.
- `manager.reply{conversation_id, run_id, text, channel, kind: reply|tick|notify, ok, outcome}`: web lọc phía client theo `run_id` của
  hội thoại hoặc `conversation_id`; Telegram định tuyến theo `channel` (`telegram:<id>`; `web`/`heartbeat` bỏ qua), `kind=notify` không có
  channel → mọi chat nhận thông báo; `ok=false` → tiêu đề "KHÔNG trả lời được" (vẫn trong khung agent vì có thể chứa lỗi do agent sinh).
- `manager.action{tool, target "kind:id", summary, audit_id, ok, error}` → thẻ trong dòng thời gian (của run thuộc hội thoại) + cột
  "Hành động gần đây" (run của luồng đang xem, kể cả nhịp; Sảnh = run không gắn luồng). Lấy lại từ DB bằng
  `events.query{agent_id, types:["manager.action"], order:"desc", workstream, limit 50}`.
- `manager.tick*` → htmx làm mới khung trạng thái.

## 3. An toàn — test chứng minh
`tests/test_web_manager.py` (9 test), `tests/test_telegram_manager.py` (9 test):
- **XSS** (`test_manager_content_is_escaped_never_raw_html`, `test_sse_streams_reply_action_and_escapes`): trả lời/tóm tắt/tin người chứa
  `<script>`, `<img onerror>`, link markdown `javascript:`, `<a href=http://evil>` → HTML chỉ có bản escape, không `href="javascript:`, đích
  `javascript:alert(3)` / `agent:../../logout` → không có link; SSE trả HTML đã escape, delta là chữ thuần (client gán `textContent`).
  Từ 2026-11-13 (Q1, `plan-chat-ui-claude.md`): trả lời/báo của điều phối viên vẽ bằng `present.md()` đã cứng hoá giống lời agent ở trang
  run (`test_manager_content_is_hardened_markdown_user_text_plain`, `test_sse_streams_reply_action_markdown_hardened_with_seq`): XSS vẫn ra
  bản escape, `![](…)` → link chữ (không `<img`), link ngoài có `rel` + tên miền, `javascript:` không là link, không `on*=`. Tin của NGƯỜI,
  tóm tắt/đích hành động, `think`/`tool` qua SSE vẫn là chữ thô (`pre-wrap`/`textContent`; `think`/`tool` không có khoá `html`). Văn bản gốc
  cho nút Sao chép nằm trong `<template class="mm-src">` (autoescape). CSP `script-src 'self'` giữ nguyên.
- **Nút Dừng** (`POST /manager/stop`, `test_stop_button_route_guards_scope_and_audit`): `post_guard` (thiếu khoá phiên/CSRF → 403),
  run của agent khác hoặc ngoài hội thoại điều phối → 403 không gọi `run.stop`; đúng lượt → `run.stop` audit kênh `web`, actor `user`.
- **WT-1**: `POST /manager/send` và `/do/manager_set` thiếu khoá phiên → 403; thiếu CSRF → 403; chưa đăng nhập → 401
  (`test_send_guards_and_errors`, `test_designate_needs_confirmation_session_key_and_is_human_only`). Chỉ định/huỷ luôn có xác nhận
  (JS dialog / trang xác nhận nêu rõ quyền); với MGR-CORE thật: audit `manager.set` kênh `web`, actor `user`.
- **Telegram WT-8** (`test_plain_text_goes_to_manager_reply_framed…`, `test_manager_text_cannot_fake_system_message_or_html`): trả lời
  `parse_mode=HTML`, dòng hệ thống do hub sinh + tiền tố cố định + nội dung TRỌN trong một `<pre>` (escape; `</pre><b>[cfharness]…`
  không thoát được khung), không bao giờ có `reply_markup`; dài → "phần i/n" ≤ 4 tin (`test_long_reply_split_into_parts`).
- **Allowlist/WT-4**: tin thường từ chat lạ → không trả lời, không `manager.chat` (`test_stranger_plain_text_ignored`); mọi lời gọi qua
  `bot.call` → `Daemon.call_as(telegram_caller)` (cổng HUMAN_ONLY `manager.chat`), audit `telegram.command{method: manager.chat}`.
- Chưa có điều phối viên → hướng dẫn, không tạo run; `/run` cũ không đi qua điều phối viên (`test_plain_text_without_manager…`).

## 4. Kiểm chứng
- `uv run pytest -q` xanh (gồm 18 test mới; chạy cả với stub — bản sao repo khi MGR-CORE chưa có — và với `manager.*` thật).
- `web.demo` (daemon thật + FakeRuntime + MGR-CORE thật) + Playwright Chromium: `docs/screenshots/web/16-dieu-phoi.png` (sáng),
  `16-dieu-phoi-toi.png` (tối), `16-dieu-phoi-mobile(-toi).png` (390 px, `scrollWidth == clientWidth`), `17-dieu-phoi-dang-tra-loi.png`
  (gửi bằng form thật → khung "đang trả lời" → trả lời qua SSE thay vào), `18-tong-quan-dieu-phoi-vien.png`. Console không lỗi CSP/JS.
  Đã xem lại từng ảnh.

## 5. Lệch / việc dở
- Hội thoại `heartbeat` (nhịp) không hiện ở danh sách web — bản "Nhịp tự động" của `web-permissions.md` #7 bị bỏ khi gộp trang luồng việc của main.
- Thẻ hành động chỉ gắn vào dòng thời gian khi `run_id` thuộc hội thoại đang xem; quét tối đa 3000 event gần nhất của điều phối viên.
- ~~Không có nút "chạy nhịp ngay" trên web~~ — nút "Chạy nhịp ngay" ở khung Điều phối viên (`manager_tick`, xác nhận).
- Telegram: không gửi lại phần đã chạy chữ (chỉ trả lời cuối); "đang gõ…" (`sendChatAction`) chỉ gửi một lần
  (đã sửa: T-D nhắc mỗi 4 s; plan-reply-ux P7 kéo tới 30 phút, chịu lỗi lẻ, thôi khi lượt xong/chờ duyệt — `reply-ux-p7.md`).

## 6. Terminal — `cfharness chat` + TUI `top` → `m` (2026-10-19)
Không migration, không RPC mới (dùng `manager.get|chat|conversations|history`, `run.get|stop`, `events.subscribe|query`, `hub.status`).
Thêm phụ thuộc `prompt-toolkit` (REPL: dòng nhập dính đáy + in tin phía trên, thanh trạng thái, gợi ý lệnh, lịch sử).

| File | Vai trò |
|---|---|
| `manager/chatview.py` | THUẦN, dùng chung REPL + TUI: `ChatState.apply(ev)` (run của hội thoại + run tiếp nối qua `run.queued.parent_run_id`, chữ chạy `message.delta`/`message.complete`, tool đang dùng, approval), `render(item)` → `rich`, `timeline`, `pending_run`, banner/help |
| `manager/repl.py` | `ChatSession` (mở hội thoại cli gần nhất / `-c` / `--new`, in lại 6 tin, phát hiện lượt còn đang chạy, giữ event tới trong lúc `manager.chat` chưa trả `run_id`, tự nối lại luồng), `run_tty` (prompt_toolkit), `run_plain` (stdin không TTY: gửi → CHỜ trả lời), `oneshot` (`manager chat "<tin>"`: đăng ký event TRƯỚC khi gửi, thay vòng hỏi `manager.history` mỗi giây) |
| `tui/manager.py` | `ManagerScreen`: hội thoại (`+ Hội thoại mới`), "Hành động" (Enter → `AttachScreen` cho run/agent, `TasksScreen(select=)` cho task; đích không hợp lệ chỉ thông báo), transcript `RichLog(markup=False)`, dòng trạng thái, ô nhập; Ctrl-N, Ctrl-T, Esc |
| `termsafe.py` | `clean()`: bỏ CSI/OSC (kể cả OSC 8 link, đổi tiêu đề)/DCS/C1, điều khiển trừ `\n\t`, `\r` lẻ, bidi, zero-width |

Quyết định: REPL và TUI dùng CHUNG kênh `cli` (mở lại terminal hay TUI đều tiếp đúng mạch); audit `manager.chat` kênh `cli` (REPL) / `tui` (TUI).
Duyệt thao tác phá huỷ KHÔNG làm trong chat (chỉ hiện gợi ý `cfharness approve|deny <id>`) — giữ nội dung agent tách khỏi nút/lệnh duyệt.
`cfharness chat` thêm vào `HUB_HUMAN_ONLY_CLI` (agent gọi từ Bash → forbidden, như `manager chat`). Ctrl-C: đang làm → `run.stop`; rảnh → lần 2 trong 2 s thoát;
Ctrl-D thoát; Alt-Enter xuống dòng; `//…` gửi chữ bắt đầu bằng `/`. `--json` chỉ cho dạng một lần.

Test: `tests/test_manager_repl.py` (11: termsafe, render không diễn giải markup/ANSI, `ChatState` tiếp nối sau approval + lọc hội thoại khác, không có
điều phối viên, chữ chạy + thẻ hành động + trả lời + audit `cli`, steer khi đang làm + `/stop`, `/new /list /open /history`, phiên mới nối hội thoại gần
nhất, chèn ANSI/OSC/bidi/markup ở chế độ màu, không TTY, vòng prompt_toolkit qua pipe input + lịch sử 0600, `manager chat --json` + `cfharness chat "<tin>"`),
`tests/test_tui_manager.py` (3: không điều phối viên, chat + chữ chạy + mở đích run/task + đích lạ không mở + dùng chung với REPL + audit `tui`,
steer + Ctrl-T + Ctrl-N + chèn markup + chọn lại hội thoại). Ảnh: `docs/screenshots/m2/10-dieu-phoi-dang-lam.svg`, `11-dieu-phoi.svg`.

Việc dở: REPL không có nút/lệnh duyệt trong phiên (cố ý); chữ chạy chỉ hiện đuôi ở thanh trạng thái (bản cuối in khi có `manager.reply`); hành động của
nhịp (heartbeat) không hiện trong chat terminal (xem web).

### 6.1 Kéo–thả đường dẫn + ảnh (2026-10-19)
- Dòng bắt đầu bằng `/` CHỈ là lệnh khi token đầu là tên lệnh đã biết (`repl.COMMANDS`); đường dẫn kéo vào terminal (`/Users/a/My\ Folder`,
  `'…'`, `file://…`) là chữ — đường dẫn có thật được bỏ escape (`manager/attachments.parse_input`). Gõ nhầm `/neww` vẫn báo "lệnh không rõ".
- Ảnh: kéo file ảnh vào (png/jpg/gif/webp) hoặc **Ctrl-V** (ảnh trong clipboard: macOS `osascript`, Linux `wl-paste`/`xclip`; Cmd-V của
  terminal không mang ảnh) → `[Ảnh #n]`; cả REPL lẫn TUI. `manager chat "<tin>" ảnh.png` cũng gửi kèm.
- RPC `manager.chat{images:[{name, data_b64}]}` (≤ 4 ảnh, ≤ 5 MB; định dạng theo magic bytes, sai → lỗi trước mọi ghi) → daemon lưu
  `<cwd hội thoại>/attachments/img-<ts>-<rand>-<i>.<ext>` (0600, tên do hub đặt) và thêm vào prompt: xem bằng tool Read. Tin lưu lịch sử
  ghi "📎 n ảnh". Audit KHÔNG chứa base64 (`wrap_with_audit` thay bằng `{name, b64_chars}`). Web/Telegram chưa dùng tham số này.

### 6.2 `cfharness chat` fullscreen kiểu Claude Code (2026-10-26)
Không migration, không RPC mới. `cfharness chat` trên terminal mở `tui/chat.py` (`ChatApp`, kế thừa `TopApp`, kênh `cli`); `--classic` hoặc
stdin/stdout không phải TTY → REPL như cũ (§6). Hội thoại vẫn dùng chung kênh `cli` với REPL và màn `m` của `top`; lịch sử ô nhập dùng chung tệp
`HUB_HOME/cli_history` (định dạng `FileHistory`, ghi nhị phân "\n" — text mode trên Windows ghi "\r\n" làm REPL đọc ra chữ có "\r").

| Phần | Cách làm |
|---|---|
| Lõi | `ChatSession` (repl.py) thêm điểm nối `state_cls`, `banner_keys`, `banner(...)`, `_emit(item)` (mọi ghi chú của phiên cũng đi qua đây), `Out.write(…, meta=)`; REPL không đổi hành vi (đầu ra từng byte như cũ). `TuiChatSession`: mục → widget, `banner` → hộp chào, y/N → `ConfirmScreen` (chữ escape markup Textual), `/attach` → `AttachScreen` ngay trong app, chuông → `app.bell` |
| Hình (kiểu Claude Code, 2026-10-26 lần 2) | Mọi mục vẽ bằng `tui/cc_render.py`. Không thanh tiêu đề, không Footer; nền `$background` (đặt ở `ChatApp.CSS` vì CSS app thắng `DEFAULT_CSS`). Mục đầu = hộp chào viền tròn cam (`✻ Chào mừng tới cfharness chat!`, điều phối viên, hội thoại). Tin người `> chữ`; trả lời/chữ giữa tool/chữ đang chạy `● chữ` (lỗi: chấm đỏ; thông báo `● ✉` vàng); tool `● Tên(args)` + `  ⎿  ` (chấm nhấp nháy 0,5 s khi chạy); thẻ hành động `● tóm tắt` + `  ⎿  → đích`; ghi chú `  ⎿  …` dính mục trên (`⚠`/`✗` cho warn/err). Thẻ duyệt/câu hỏi: nội dung `agentsview` trong hộp viền tròn tím (`cc_render.PERMISSION`). Spinner `✳ Đang nghĩ… (12s · ⚙ tool · esc để dừng)` / `Chờ bạn duyệt <id>` ngay trên ô nhập, ẩn khi rảnh. Ô nhập: hộp viền tròn xám, `> ` + `Input(compact)`. Dưới: một dòng mờ `? phím tắt` … `<điều phối viên> · hội thoại <id>`; gõ `/` → menu lệnh (dòng đầu xanh lơ) thay dòng đó; `?` ở ô TRỐNG → bảng phím tắt 2 cột (`ChatInput._on_key`). Bảng agent dưới cùng như cây tác vụ nền: `n agent đang chạy · ↓ để chọn · click để xem`, dòng `◐ tên  task  tool · thống kê`, dòng chọn `❯` xanh lơ |
| Một luồng dữ liệu | `ChatApp.on_mount` chặn `TopApp.on_mount` (`prevent_default` — Textual gọi handler của mọi lớp trong MRO): không firehose/snapshot thứ hai; `app.model` = `AgentMonitor.model`, `refresh_snapshot` → của phiên |
| Transcript | `VerticalScroll`, mỗi mục một `Static` (tối đa 1500); tự bám đáy khi đang ở đáy, thanh "↓ có tin mới" khi đã cuộn lên; PgUp/PgDn, Ctrl-End |
| Chữ chạy + tool | `LiveChatState`: `tool.start/complete` của run hội thoại → dòng `● Tool(args)` + `⎿` 3 dòng kết quả; click / Ctrl-O → input JSON + kết quả đầy đủ (`result_preview` đã che secret ở adapter). Chữ viết trước mỗi tool giữ lại thành mục `interim` (trả lời cuối = `summary` của run nên không trùng) |
| Click | Thẻ hành động → `tui.manager.open_target` (tách khỏi `ManagerScreen`, CHỈ loại đã biết + id an toàn). Thẻ duyệt/câu hỏi → ĐIỀN SẴN `/approve <id> ` / `/answer <id> `; không gọi RPC cho tới khi người Enter + y (giữ quy tắc §6: không nút duyệt từ nội dung agent) |
| Bảng agent | `AgentMonitor.active()` dưới ô nhập (≤ 6 dòng + "+k nữa"); click / ↓ (ô nhập trống) + Enter → `AttachScreen`; ↑ ở dòng đầu / Esc → về ô nhập; Ctrl-G → `BoardScreen` (htop đầy đủ; Esc/q/m → về chat) |
| Chọn chữ | Textual chỉ chọn được trên `Text`/`Content` → `flatten()` gộp `Group`/`Padding` của `chatview`/`agentsview` thành một `Text`. Thả chuột (`TextSelected`) → `copy_to_clipboard` (OSC 52) + `attachments.clipboard_set` (clip.exe UTF-16LE KHÔNG BOM / pbcopy / wl-copy / xclip). Kéo chọn không tính là click. Ctrl-C: có vùng chọn → copy; đang làm → dừng lượt; rảnh → lần 2 thoát |
| Kênh | `TopApp.CHANNEL` ("tui"; `ChatApp` = "cli") cho `approval.*`/`run.steer`/feedback gọi từ Attach mở trong chat |

Test `tests/test_chat_app.py` (Pilot + daemon in-process, không gọi `claude`, clipboard thật được thay bằng giả): `flatten`/`tool_text`/chèn ANSI,
lịch sử đọc-ghi chéo với `FileHistory`, `LiveChatState`, không có điều phối viên, chữ chạy → `interim` + tool click mở/đóng + Ctrl-O + thẻ hành động
(đích lạ không mở, task → Tasks) + trả lời, bảng agent ↓/↑/click → Attach + thẻ duyệt click chỉ điền lệnh → Enter + y → `allowed` kênh `cli`,
kéo chọn → copy + Ctrl-C hai lần thoát, ↑↓ lịch sử + gợi ý lệnh `/`; hình kiểu Claude Code (hộp chào, không Header/Footer, `> `/`● `, spinner hiện khi bận
và ẩn khi rảnh, thẻ duyệt trong hộp viền, dòng agent `❯` khi chọn, `?` bật/tắt bảng phím tắt ở ô trống). Ảnh (`CFHARNESS_SCREENSHOTS`):
`20-chat-dang-lam.svg`, `21-chat-xong.svg`, `22-chat-attach.svg`, `23-chat-duyet.svg`, `24-chat-phim-tat.svg`.

Việc dở: ô nhập một dòng (Textual `Input`; dán nhiều dòng vẫn gửi nguyên; Claude Code có ô nhiều dòng); chữ điều phối viên vẫn KHÔNG render markdown
(bất biến §3/§6 — là dữ liệu; `cc_render.markdown_text` đã có nhưng chat chưa dùng); spinner chưa hiện số token (`ChatState` chưa theo dõi
`usage.tick` của lượt); menu lệnh `/` chỉ hiển thị (chọn bằng → của gợi ý, chưa có ↑↓ trong menu); chưa thử trên terminal thật ngoài Pilot
(Windows Terminal/VS Code: OSC 52, chuột).

### 6.3 Màn xem agent kiểu Claude Code (`tui/agent_view.py`, 2026-10-26)
Không migration, không RPC mới. `AgentViewScreen(agent_id, run_id)` + `async open_agent_view(app, ref)` (ref = run id qua `run.get`, không thì
agent id → `current_run_id`/`waiting_human`/`last_run_id` của `app.model.rows`, như `TopApp._open_attach`). Chat nối vào khi click agent đang chạy.

| Phần | Cách làm |
|---|---|
| Dữ liệu | Chép logic `AttachScreen._stream` (không đổi AttachScreen): `run.get {events}` → `events.subscribe {run_id, since_seq, epoch, level: detail}`, khử trùng (epoch, seq), bị ngắt → đăng ký lại; epoch đổi → từ 0 |
| Đầu màn | Khung `round #D97757`: tên agent · run rút gọn + chữ trạng thái (đang chạy / chờ duyệt / xong / lỗi / đã dừng); `cc_render.stats_text` (tick 0.2 s); dòng đầu prompt; `[x dừng]` (chỉ khi chạy) `[esc quay lại]` click được. Spinner `cc_render.spinner_text` dưới transcript khi đang chạy |
| Transcript | Mỗi mục một `Static` = MỘT `Text` (kéo chọn → `copy_to_clipboard` + `attachments.clipboard_set`). Prompt/steer `user_text`; delta → cùng mục `assistant_text(live)`, `message.complete` thay; suy nghĩ `thinking_text` click mở; tool `tool_text` cập nhật tại chỗ, click / Ctrl-O mở input + kết quả; Task/Agent → `● Agent(mô tả)` + `⎿ Đang chạy… (n tool)` / `Xong (n tool · 3.2s)`, mục của subagent (`subagent_id`) chèn ngay dưới nhóm, thụt 4; delta/suy nghĩ của subagent bỏ; duyệt = hộp viền `#B1B9F9` (đổi viền khi đã quyết); kết thúc `note_text` |
| Phím | esc/← quay lại · x dừng (`ConfirmScreen` → `stop_run`) · a/d duyệt qua `app.decide` (d hỏi ghi chú); khi model chưa có approval → dùng `request_id` của hộp đang mở · s ô chỉ đạo · PgUp/PgDn/End |

Bẫy Textual: (1) `Screen.AUTO_FOCUS = None` nghĩa là DÙNG của app (`"*"`) → ô nhập ẩn vẫn bị focus và nuốt phím a/d/x/s; đặt `""`.
(2) Kiểu GỐC của `Text` (`Text("…", style="grey50")`) qua parser màu của Textual — `grey50` không hợp lệ → mất màu; dùng `append(…, style=)`.
`cc_render.thinking_text` đang dính bẫy (2) ở dòng `✻ Đang nghĩ…`. (3) `cc_render.tool_text(nested=True)` không thụt khi `status="running"` (trả sớm) → màn tự thụt.

Test `tests/test_agent_view.py` (8, Pilot + daemon in-process, FakeRuntime giữ run, event giả bằng `make_event`; clipboard thật bị thay): replay + live
(prompt, lời agent, tool `⎿`, không mất seq) + click/Ctrl-O mở rộng + esc; suy nghĩ click mở; tool đang chạy → cập nhật tại chỗ; subagent thụt dưới
`Agent(…)`; hộp duyệt + `a` → allowed, `d` + ghi chú → denied; `x` + y → cancelled; steer; chèn ANSI/OSC/bidi/markup (`EVIL`) không diễn giải + kéo chọn copy;
ref lạ; định dạng dòng kết thúc. Ảnh (`CFHARNESS_SCREENSHOTS`): `av-01-xong.svg`, `av-02-dang-chay.svg`, `av-03-duyet.svg`, `av-04-da-dung.svg`.
