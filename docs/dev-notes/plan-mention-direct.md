# Plan — `@agent` / `@team`: ra lệnh trực tiếp từ ô chat điều phối

Trạng thái: **đã chốt** (2026-11-28) — PR1–PR4 đã làm.

## 1. Mục tiêu

Trong ô chat điều phối (web `/manager`, `cfharness chat`, Telegram, Slack), người gõ `@` → hiện danh sách agent/team để tìm và chọn →
gõ yêu cầu → hub **giao thẳng** cho agent/team đó, không qua điều phối viên. Kết quả quay về đúng hội thoại đang chat.

```
@nghien-cuu tóm tắt 3 PR mới nhất của repo X        → run ad-hoc của agent nghien-cuu
@team:web-dev thêm nút xuất CSV cho trang /runs     → task gốc của team web-dev (lead tách việc)
```

Không làm (v1): giao cho nhiều đích một lần (`@a @b …`), đính kèm tệp cho lệnh trực tiếp, cảnh 3D `/office`. Xem §9.

## 2. Hiện trạng (đã khảo sát)

| Có sẵn | Ở đâu | Dùng lại thế nào |
|---|---|---|
| Mọi kênh đưa tin của người vào **một** cửa `manager.chat` (HUMAN_ONLY) | `manager/service.py` `chat` → `_chat_turn`; web `web/manager.py` `manager_send`; Telegram/Slack `chat/manager_chat.py`; REPL/TUI `manager/repl.py`, `tui/chat.py` | Phân tích `@` ở **daemon**, trong `_chat_turn` → mọi kênh có tính năng cùng lúc, cùng luật |
| Phím tắt của người chạy trước khi gọi điều phối viên | `ManagerService._owner_shortcut` (duyệt/trả lời câu hỏi bằng chữ) | Cùng chỗ cắm: `@…` khớp → xử lý trực tiếp, KHÔNG submit run điều phối viên |
| Giao việc thẳng cho agent từ chat | Telegram `/giaoviec <agent> <việc>` (`chat/flows.py` `c_run` → RPC `run.start` + `_watch`) | Cùng ngữ nghĩa; `@` là cú pháp gọn hơn, và chạy được ở mọi kênh |
| Giao việc cho team | RPC `mcp.team_run` (`dispatch/rpc.py`) → `TaskService.create` + `dispatcher.tick()` | Gọi y nguyên với `team`, `title`, `body` |
| Báo kết quả task về hội thoại đã giao | `remember_origin("task", …)` + `_report_task_done` (`manager.auto_report_tasks`) | Team: chỉ cần `remember_origin` → báo cáo tự về, không tốn lượt điều phối viên |
| Tiếp tục session của run | `RunManager.continue_run` (RPC `run.continue`), steer `steer.steer` | Lệnh `@agent` tiếp theo trong cùng hội thoại → steer/continue (§4.3) |
| Tin hub trong hội thoại | `manager_messages` role `notify` + event `manager.reply{kind:notify}` | Web/Telegram/Slack/TUI đã vẽ sẵn → không cần role mới, không migration |
| Danh sách agent/team | RPC `agent.list`, `team.list`; `tui.snapshot` (trạng thái sống) | Nguồn cho gợi ý `@` |
| Gợi ý tham số trong REPL | `manager/repl.py` `SlashCompleter`, `_arg_choices` | Thêm nhánh `@` |

Bẫy phát hiện khi khảo sát:
- `ManagerService._on_event` coi **mọi** run có `run_opts.manager_conversation` là lượt trả lời của điều phối viên (`_finish_run`).
  Run trực tiếp **không được** mang khoá đó → dùng khoá riêng `run_opts.direct` (§5).
- `_collect` đẩy `run.completed`/`task.status` vào hàng chờ nhịp → run/task trực tiếp sẽ đánh thức điều phối viên (tốn tiền) nếu không lọc.
- Agent và team dùng chung `ID_RE` nhưng **khác bảng** → `@x` có thể trùng cả hai → cần cú pháp phân biệt `@agent:x` / `@team:x`.
- `continue_run` không nhận `run_opts` riêng — cần kiểm run con kế thừa `run_opts.direct` từ `parent_run_id` (AGENTS.md M3 nói chuỗi
  resume/continue kế thừa `run_opts`; viết test khẳng định).

## 3. Trải nghiệm người dùng

### 3.1 Web (`/manager`, island `static/coord/`)
1. Gõ `@` ở **đầu** ô nhập (hoặc sau khoảng trắng đầu dòng) → popup gợi ý ngay trên ô nhập (giống menu `/` của Claude Code).
2. Gõ tiếp `@ngh…` → lọc theo id, tên, mô tả, vai trò (gấp dấu tiếng Việt — `knowledge/graph/text.py`). Mỗi dòng:
   biểu tượng agent/team · id · tên · trạng thái (rảnh / đang chạy N / tạm dừng / ESTOP team) · mô tả một dòng ≤ 60 ký tự.
   Nhóm "Team" và "Agent", tối đa 8 mục mỗi nhóm.
3. ↑/↓ chọn, Enter/Tab chèn `@<id> ` (team → `@team:<id> `), Esc đóng. Chuột/chạm: bấm mục.
4. Sau khi chọn: đích hiện thành **chip** ở đầu ô nhập ("→ nghien-cuu ✕"); placeholder đổi thành "Giao trực tiếp cho nghien-cuu…".
   Gửi → tin hiện trong dòng thời gian như tin người, có chip đích; ngay sau đó tin hub: "▶ Đã giao trực tiếp cho **nghien-cuu**
   (lượt mới · xem tiến trình)". Khi xong: tin hub mang kết quả (tóm tắt, chi phí, link run / task).
5. Agent tạm dừng / team ESTOP: hiện mờ, không chọn được (tooltip lý do). Điều phối viên không có trong danh sách.

ARIA: `role=combobox` trên textarea, `aria-controls` → `role=listbox`, `aria-activedescendant`. Không `innerHTML` (CSP + quy ước
web): chữ mô tả agent qua `textContent`.

### 3.2 `cfharness chat` (TUI + REPL cổ điển)
- `SlashCompleter` thêm nhánh: từ đầu tiên bắt đầu bằng `@` → gợi ý từ `AgentMonitor` (đã có snapshot agent ~1 s) + `team.list`.
- Tin `@…` vẽ `> @nghien-cuu …` + dòng hub `● Giao trực tiếp → nghien-cuu`.

### 3.3 Telegram / Slack
- Không có popup → gõ id đầy đủ. Daemon phân tích như mọi kênh.
- `@` không khớp → hub trả "Không có agent/team `ngh` — ý bạn là: nghien-cuu, nghiep-vu?" (Telegram: kèm nút số → điền sẵn lệnh qua
  `ask_input`, nút chỉ mang số — WT-8).
- Slack: gõ `@` mở popup người dùng của Slack; chữ `@nghien-cuu` không khớp user nào vẫn tới bot dạng chữ thường. Chấp nhận thêm tiền tố
  thay thế `>>nghien-cuu …` cho Slack (`bot.mention_prefixes`) — quyết ở PR4 sau khi thử thật.
- Trả lời (reply/thread) vào tin kết quả trực tiếp → tiếp tục với **agent đó**, không về điều phối viên (§4.3).

## 4. Ngữ nghĩa

### 4.1 Cú pháp (phân tích ở daemon, hàm thuần `manager/direct.py::parse`)
```
^\s*@(?:(agent|team):)?([a-z0-9][a-z0-9_-]{0,62})\s+(.+)$     (DOTALL; chỉ ở ĐẦU tin)
```
- Chỉ token đầu tin. `@` giữa câu ("hỏi @nghien-cuu xem…") **không** kích hoạt — vẫn là chat với điều phối viên.
- Thoát: tin bắt đầu bằng `\@` → gửi điều phối viên nguyên văn (bỏ `\`).
- `@x` không có nội dung → lỗi "thiếu yêu cầu".
- Khớp: id chính xác (không phân biệt hoa/thường). Web luôn gửi id chính xác (từ popup), tên/hiển thị không dùng để khớp ở daemon
  (tránh nhầm đích khi có tên trùng).
- Trùng id agent và team, không có tiền tố → `Conflict` "…là cả agent và team — gõ `@agent:x` hoặc `@team:x`".
- Không khớp → `Conflict(data.candidates=[…≤5])`, **không** ghi gì, **không** chuyển cho điều phối viên (tránh điều phối viên tự làm
  việc người định giao cho agent khác).
- Đích là agent điều phối viên → coi như chat bình thường (bỏ token).
- Đích bị lưu trữ/xoá mềm → `NotFound`; agent tạm dừng → `Blocked` (giống `runs.submit`).

### 4.2 Agent vs team
| Đích | Thao tác | Kết quả về hội thoại |
|---|---|---|
| `@agent` | `run.start` (`kind=adhoc`, cwd = workspace mặc định của agent, budget mặc định của agent) với `run_opts.direct` | Hub báo khi run kết thúc (§5.3) |
| `@team` | `mcp.team_run{team, title=dòng đầu ≤ 80, body=toàn văn}` (`created_by` = người gọi, lead tách việc theo policy team) + `remember_origin("task", tid, conv)` | `_report_task_done` sẵn có |
| `@agent` là thành viên team | Vẫn là run ad-hoc của agent (không qua task/lead). Muốn quy trình team → `@team:` | — |

Workstream: hội thoại thuộc luồng → task team tạo với `workstream_id` của luồng (như `task_create(workstream)`).

### 4.3 Tiếp nối trong một hội thoại (luôn bật)
Với cặp (hội thoại, agent):
1. Có run trực tiếp **đang chạy** → `steer` vào run đó (như điều phối viên đang bận). Run đang `queued`/`waiting_human` → `Conflict`
   "agent đang chờ … — thử lại sau / duyệt trước".
2. Có run trực tiếp trước đó đã kết thúc, session còn → `continue_run` (giữ ngữ cảnh — nói chuyện với agent như một thread).
3. Không có → run mới.
Hội thoại mới = session mới. Popup web có tuỳ chọn "Phiên mới" (gửi `direct_new=1`). Team: mỗi `@team` = một task mới (v1).

### 4.4 Điều phối viên có biết không?
Có, nhưng không tốn lượt:
- `_collect` bỏ qua run/task có `run_opts.direct` / task `created_by_direct` → không đánh thức nhịp.
- Lượt chat **tiếp theo** của điều phối viên trong cùng hội thoại nhận khối ngắn do hub soạn (dữ liệu, tiếng Anh, ≤ 1.500 ký tự):
  `[hub] Since your last turn the owner directly instructed: nghien-cuu (run r_…, completed: "<summary ≤ 200>")…` — trong khung
  `<untrusted-data>` vì tóm tắt là chữ agent. Đánh dấu "đã báo" theo id tin (không lặp).

### 4.5 Giọng nói
`voice=conversation` (tự gửi khi im) **không** phân tích `@` — nhận dạng giọng nói có thể nghe nhầm, và chế độ này không cho người nhìn
lại chữ trước khi gửi (cùng tinh thần `_voice_shortcut`). `voice=dictation` (người thấy chữ, tự bấm gửi) được phân tích.

## 5. Thiết kế kỹ thuật

### 5.1 Daemon — module mới `manager/direct.py`
```python
@dataclass(frozen=True)
class Mention: kind: Literal["agent", "team"] | None; ref: str; text: str
def parse(text: str) -> Mention | None                       # thuần, có test bảng
class DirectService:                                         # hub.manager.direct
    def resolve(self, m: Mention) -> tuple[str, dict]        # → ("agent"|"team", row) | Conflict/NotFound/Blocked
    def candidates(self, q: str, limit=8) -> dict            # RPC manager.mentions (đọc)
    async def dispatch(self, channel, conv, m, *, new_session=False) -> dict   # gọi từ _chat_turn
    def on_event(self, ev) -> None                           # kết thúc run trực tiếp → tin notify
    def pending_note(self, conv_id) -> str                   # khối §4.4 cho lượt chat kế
```
Cắm vào `_chat_turn` **trước** `busy` check của điều phối viên (lệnh trực tiếp không phụ thuộc điều phối viên đang bận):
```python
m = None if voice == "conversation" or files else direct.parse(text)
if m:  return await self.direct.dispatch(channel, conv, m, new_session=...)
```
Tệp đính kèm + `@` (v1) → `HubError` "lệnh trực tiếp chưa nhận tệp — gửi tệp cho điều phối viên hoặc bỏ @".

Ghi thao tác qua `daemon.call_as(auth.Caller(via="internal"), "run.start"|"run.continue"|"mcp.team_run", {..., "_audit": {"channel":
channel, "actor": "user"}})` — giống `_decide_approval`: cùng đường audit/guard/ESTOP/ngân sách/đóng băng như CLI. Thêm một dòng audit
`manager.direct{target_kind, target, run_id|task_id, conversation_id}` (metadata, không prompt).

### 5.2 Đánh dấu run
`run_opts.direct = {"conversation_id", "channel", "by"}` — cần `runs.submit` nhận `run_opts` qua RPC `run.start` (hiện lambda ở
`daemon.py` chỉ truyền agent/prompt/cwd/budget/model → thêm tham số `run_opts` NHƯNG chỉ nhận khoá `direct` và chỉ khi caller là
internal; người/agent gọi `run.start` không tự gắn được `direct` để giả mạo hội thoại). Thay thế an toàn hơn: `DirectService` gọi
`hub.runs.submit` trực tiếp + tự `audit.record` — chọn khi viết PR1, ưu tiên phương án không mở rộng bề mặt RPC.
Tra run trước cho §4.3: `SELECT … FROM runs WHERE agent_id=? AND json_extract(run_opts,'$.direct.conversation_id')=? ORDER BY queued_at
DESC LIMIT 1` (chưa cần index; thêm migration index biểu thức nếu đo chậm).

### 5.3 Báo kết quả
`DirectService.on_event` (listener bus, `call_soon`, không làm hỏng `publish`): event kết thúc `source=="hub"` của run có
`run_opts.direct` → `_add_msg(conv, "notify", text, run_id)` + `manager.reply{kind:"notify", notify_kind:"direct_done"|"direct_failed",
run_id, agent_id, direct:true}`. Văn bản: tiền tố cố định của hub + tóm tắt run (chữ agent → web `present.md()`, Telegram sau tiền tố,
không kèm nút). `run.waiting_human` → tin notify "cần bạn duyệt" (approval vẫn đi đường cũ). Hội thoại đã lưu trữ → vẫn ghi tin (khôi
phục như `chat`), không mất kết quả.

### 5.4 RPC
| Method | Loại | Ghi chú |
|---|---|---|
| `manager.mentions{q, limit}` | đọc, HUMAN_ONLY (danh sách agent không phải bí mật nhưng giữ nhất quán với `manager.*`) | `{agents:[{id,name,desc,state,running}], teams:[{id,name,desc,members,estop}]}`; bỏ điều phối viên, đã lưu trữ |
| `manager.chat` | không đổi chữ ký | thêm `direct_new: bool`; phản hồi thêm `{direct: {kind, target, run_id|task_id, mode: new|continue|steer}}` |

Không thêm vào `MANAGER_ALLOWED` — điều phối viên vẫn giao việc bằng tool của nó; `manager.chat` vẫn chỉ người.

### 5.5 Cấu hình (`config.DEFAULTS`)
`manager.direct.enabled: true`, `manager.direct.note_to_manager: true`.
Không thuộc `SECURITY_KEYS` (không nới quyền: mọi run vẫn qua guard/ngân sách); thêm vào `SAFE_CONFIG` web.

## 6. An toàn — các bất biến

1. Chỉ **tin của người** được phân tích (`manager.chat` ∈ HUMAN_ONLY). Chữ của điều phối viên/agent (trả lời, tóm tắt, câu hỏi) chứa
   `@x` không bao giờ kích hoạt. Khối §4.4 ghi vào prompt điều phối viên, không qua `manager.chat`.
2. Điều phối viên không dùng được đường này để vượt quyền (không vào `MANAGER_ALLOWED`; `check_rpc` lớp 2 giữ nguyên). Test đỏ: caller
   `manager` gọi `manager.chat` với `@x` → bị từ chối.
3. Run trực tiếp chịu đủ: ESTOP (hub/team/admin), đóng băng chuyển nhà, ngân sách ngày + giữ chỗ, guard/approval/sandbox, khoá repo.
   Không bypass; không cấp `trust` mới.
4. Không gắn `manager_conversation` cho run trực tiếp (§2 bẫy 1). Test khẳng định `_finish_run` không chạy cho run trực tiếp.
5. Voice conversation không kích hoạt (§4.5). Telegram/Slack: cổng allowlist `telegram_caller`/`slack_caller` như mọi tin.
6. Audit: dòng `manager.chat` (sẵn) + `run.start`/`mcp.team_run` qua `call_as` + `manager.direct`. Không prompt trong audit.
7. Office 3D (`/office`) và `/sse/office` không đổi trong v1.

## 7. Chia PR

| PR | Nội dung | Test |
|---|---|---|
| **PR1 — lõi daemon** | `manager/direct.py` (parse/resolve/candidates/dispatch/on_event/pending_note), cắm `_chat_turn`, lọc `_collect`, khối §4.4 trong `chat_prompt`, RPC `manager.mentions`, config, audit, dòng CHANGELOG "Chưa phát hành" | `tests/test_manager_direct.py`: bảng parse (đầu tin, giữa câu, `\@`, trùng agent/team, không khớp, manager, paused, archived, voice), agent → run + notify khi xong (`m7_fake.ScriptedRuntime`), steer/continue/new, team → task + báo cáo `_report_task_done`, không đánh thức nhịp, ESTOP/đóng băng → lỗi, ca đỏ caller manager (`test_manager_security.py`), audit có dòng |
| **PR2 — web** | `/api/manager/mentions` (qua `manager_feed`, `GuardMiddleware.API`, GET không gia hạn phiên), popup + chip trong `coord/composer.js`, vẽ chip trong tin người + thẻ "đã giao trực tiếp" ở `views.js`, `direct_new` | `tests/test_web_manager.py`: endpoint (401 chưa đăng nhập, lọc dấu, bỏ manager), XSS mô tả agent; ảnh `docs/screenshots/web/` |
| **PR3 — terminal** | `SlashCompleter` nhánh `@`, `_arg_choices`, vẽ tin trong `cc_render`/`chatview` | `tests/test_manager_repl.py`, `tests/test_chat_app.py` |
| **PR4 — Telegram/Slack** | Gợi ý khi không khớp (nút số), reply vào tin kết quả trực tiếp → tiếp tục với agent (map tin → run trong `manager_chat`), tiền tố thay thế Slack nếu cần, `/help` | `tests/test_telegram_manager.py`, `tests/test_slack.py` |
| PR5 (sau) | §9 | — |

PR1 có giá trị ngay (Telegram/Slack/CLI dùng được bằng cách gõ id); PR2–PR4 độc lập nhau sau PR1.

## 8. Quyết định của chủ repo (2026-11-28)

1. `@` không khớp → **từ chối + gợi ý** (`Conflict`, `data.candidates`), không chuyển cho điều phối viên.
2. **Luôn chạy tiếp trên cùng phiên** của agent trong một hội thoại (§4.3); không có cờ tắt (`manager.direct.continue_session` bỏ).
   `direct_new` (web "Phiên mới") vẫn giữ để chủ động bắt đầu phiên mới.
3. `@agent` là thành viên team → **run ad-hoc riêng**.
4. **Không** hộp xác nhận trên web.
5. Điều phối viên **phải biết** kết quả lệnh trực tiếp (§4.4, `manager.direct.note_to_manager` mặc định bật).

## 8b. Hợp đồng giữa các PR (PR2/PR3 làm song song với PR1 dựa vào đây)

RPC đọc `manager.mentions{q: str = "", limit: int = 8}` (HUMAN_ONLY) →
```json
{"agents": [{"kind": "agent", "id": "nghien-cuu", "name": "Nghiên cứu", "desc": "≤60 ký tự một dòng", "state": "idle|running|paused",
             "running": 0, "disabled": false, "reason": null, "insert": "@nghien-cuu "}],
 "teams":  [{"kind": "team", "id": "web-dev", "name": "Web dev", "desc": "…", "members": 3, "state": "ok|estop", "disabled": false,
             "reason": null, "insert": "@team:web-dev "}]}
```
Bỏ agent điều phối viên + đã lưu trữ. `insert` = chữ client chèn vào ô nhập (`@team:` khi id trùng agent hoặc luôn cho team — luôn
`@team:` cho team để rõ ràng). `disabled=true` + `reason` (chữ tiếng Việt ngắn) cho agent tạm dừng / team ESTOP.

`manager.chat` nhận thêm `direct_new: bool`. Khi tin là lệnh trực tiếp, phản hồi:
```json
{"conversation_id": "…", "run_id": "r_…|null", "direct": {"kind": "agent|team", "target": "id", "run_id": "…|null",
 "task_id": "…|null", "mode": "new|continue|steer"}, "workstream_id": null}
```
Lỗi: `Conflict` (code JSON-RPC của Conflict) với `data.candidates: [{kind, id, insert}]` khi không khớp / trùng agent-team;
`HubError` khi thiếu yêu cầu / có tệp đính kèm.

Tin trong hội thoại (`manager.history` + event `manager.reply`): tin người giữ nguyên chữ (`@x …`, role `user`); tin hub role `notify`
với event `manager.reply{kind:"notify", notify_kind: "direct_started"|"direct_done"|"direct_failed"|"direct_waiting", direct: true,
agent_id|team_id, run_id|task_id}`. Client vẽ chip đích bằng regex §4.1 trên chữ tin người (chỉ ở đầu tin).

## 9. Để sau
- Nhiều đích `@a @b việc` (fan-out, một tin notify gộp).
- Đính kèm tệp cho lệnh trực tiếp (chép vào workspace của agent, kiểm sandbox đọc được).
- `@team` tiếp nối: bình luận vào task gốc đang mở thay vì task mới.
- `@` trong chat của cảnh 3D `/office` (`static/office/chat.js`) qua `OFFICE_ACTIONS`.
- `@run_id` / `@task_id` để steer/bình luận một việc cụ thể.

## 10. Đã làm

### PR1 — lõi daemon (nhánh `feat/manager-direct-mention`)
- `manager/direct.py`: `parse`/`unescape`/`is_escaped` (thuần), `DirectService` (`hub.manager.direct`): `resolve`, `candidates`, `dispatch`,
  `on_event`, `notify_task_blocked`, `pending_note`. Cắm ở `ManagerService.chat` (`_direct_target` — phân tích + xác định đích TRƯỚC mọi ghi,
  kể cả trước khi tạo hội thoại mới) → `_direct_turn` (dưới khoá hội thoại, trước kiểm điều phối viên bận). Giao lỗi (ESTOP, đóng băng…) với
  hội thoại vừa tạo cho tin này → bỏ hội thoại rỗng đó.
- Agent: `hub.runs.submit(kind=adhoc, run_opts.direct)` / `continue_run` / `steer` gọi THẲNG (không mở rộng RPC `run.start`) + audit
  `manager.direct` (metadata). Team: `hub.tasks.create(created_by="user", workstream_id của hội thoại)` + `remember_origin` + `dispatcher.tick()`;
  kiểm đóng băng/ESTOP hub trước khi tạo task (ESTOP team: `resolve` → Blocked).
- Kết thúc run (`source=hub`): `direct_done|direct_failed|direct_waiting` (tin `notify` + `manager.reply{direct:true}`); `run.interrupted` KHÔNG báo
  (recovery tự resume, run con kế thừa `run_opts.direct` rồi báo khi xong). Task gốc `@team` xong → `_report_task_done(direct=True)`
  (`notify_kind=direct_done`, kèm `need_human`; báo cả khi hội thoại đã lưu trữ và khi `auto_report_tasks` tắt); bị chặn → `direct_waiting`.
- `_collect`: bỏ run có `run_opts.direct` và mọi sự kiện của task thuộc cây task `@team` → không đánh thức nhịp.
- Khối §4.4: `pending_note` ghi vào tin của lượt chat (cả lượt steer) kế tiếp của điều phối viên trong cùng hội thoại; ghi nhớ lệnh ở
  `hub_state.manager_direct` (≤ 300 mục), đánh dấu theo TRẠNG THÁI đã báo — đang chạy báo một lần, kết quả báo thêm một lần khi đổi.
- RPC `manager.mentions` (HUMAN_ONLY), `manager.chat{direct_new}` → `direct{…}`; config `manager.direct.enabled|note_to_manager` (+ trang Cài
  đặt); stub `web/manager_stub.py` có `manager.mentions` + lệnh `@` (chỉ `mode: new`).
- Lệch nhỏ so với §8b: phản hồi lệnh `@team` có `run_id: null` (kể cả khi dispatcher đã nhận task) — theo dõi bằng `direct.task_id`. `desc` của
  team = dòng đầu `charter` (bảng `teams` không có cột mô tả). Tin `direct_*` có thêm `mode`, `outcome` (không bắt buộc với client).
- Tin `direct_*` (event `manager.reply`): envelope `agent_id` = điều phối viên; đích ở payload `target_kind` + `target` (giữ cả
  `agent_id`/`team_id`), kèm `run_id`/`task_id`. `manager.history`: tin `notify` của lệnh trực tiếp có thêm `notify_kind`, `direct: true`,
  `target_kind`, `target`, `run_id`/`task_id` — lấy từ dấu `hub_state.manager_direct_msgs` (≤ 2000 tin gần nhất, không migration).
- Test: `tests/test_manager_direct.py`, `tests/test_manager_security.py::test_manager_cannot_use_direct_mention`, `tests/test_sec_auth.py`.

### PR4 — Telegram / Slack (nhánh `feat/direct-mention-chat`)
- Lõi chung ở `chat/manager_chat.py` (không gọi API nền tảng): `handle_text` qua `bot.direct_text` (hook `ChatBot`, mặc định giữ nguyên) rồi
  `manager.chat`; phản hồi có `direct` → KHÔNG coi `run_id` là lượt điều phối viên (không "đang gõ", không tin tiến độ Slack, không báo "điều
  phối viên chưa trả lời").
- Đích sai / trùng: `ChatError` mang `data` của JSON-RPC (`chat/base.py`); `Conflict` + `data.candidates` → tin chữ hub (lỗi + danh sách id đánh
  số, id kiểm `agents.ID_RE`, chèn kiểm regex `@[agent:|team:]<id>`) + nút SỐ hành động `md` (`ChatBot.handle_action` → `ManagerChat.on_direct_pick`).
  Yêu cầu gốc giữ ở `hub_state <NAME>.mgr_directpick` (≤ 50 mục, hạn `min(callback_ttl, 1 h)`, thân ≤ 8.000 ký tự — dài hơn: chỉ danh sách, không
  nút); bấm = tiêu nonce cả nhóm + xoá mục → `manager.chat` với `<insert><yêu cầu>` cùng hội thoại (qua `bot.call`, cổng người + audit kênh).
  Không có gợi ý → chỉ chữ lỗi ("Không giao được: …").
- Trả lời vào tin kết quả: `manager.reply{direct: true, target_kind: agent, notify_kind ∈ NOTIFY_KINDS}` → tiêu đề hub "📣 Lệnh trực tiếp → <id>",
  đuôi "trả lời để nói tiếp với <id>", nhớ `<NAME>.mgr_directmap` (tin → {conv, target}, ≤ 500). `ManagerChat.route_reply` (Telegram
  `_handle_message`, Slack `_on_thread_reply`) đặt SAU câu hỏi / ô nhập / `run.continue` và thay chỗ tra hội thoại: tin có dấu direct → `@<id>
  <chữ>` (người tự gõ `@…` / `\@…` → giữ nguyên), còn lại → hội thoại như cũ. Team: không nhớ dấu → về điều phối viên.
- Slack: `notify.slack.direct_prefixes` (mặc định `[">>"]`, Cài đặt web kiểu danh sách; lọc: 1–8 ký tự, không chữ/số/khoảng trắng, không bắt đầu
  `/ @ \`) — `rewrite_direct` bỏ `<@BOT>` đầu tin rồi đổi `>>id` (cả dạng `&gt;&gt;` Slack gửi) thành `@id`. Lệnh `@` khi tag bot trong thread
  (có `thread_context`) → bỏ khối ngữ cảnh thread, chỉ chữ người. Nói tiếp KHÔNG tag trong kênh chung (`thread_followup`) không bao giờ thành lệnh
  cho agent (`direct_ok=False` → vẫn về điều phối viên kèm lời dặn im lặng). Tin chuyển tiếp (Forward) có `@…` → về điều phối viên kèm ngữ cảnh.
  Chưa thử với Slack thật (Slack có thể đổi `>` đầu tin thành trích dẫn khi có dấu cách sau — `>>id` liền không bị).
- Telegram nhóm: `TelegramBot.direct_text` bỏ `@<bot_username>` ở đầu tin (không phân biệt hoa/thường, đúng ranh giới từ).
- Lệch: §3.3 nói nút số "điền sẵn lệnh qua `ask_input`" — làm gọn hơn: bấm = gửi lại ngay (người đã gõ yêu cầu, chỉ sai đích).
- Test: `tests/test_chat_direct_mention.py` (Telegram + Slack giả, daemon thật + FakeRuntime).

