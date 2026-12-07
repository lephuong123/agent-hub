# S5 + S6 — Thành viên Studio (cổng) + quyền theo vai trò trong hub

> **Cập nhật — plan-studio-id-routing PR1:** Studio không còn `slug`. Mọi chỗ `<slug>` dưới đây nay là Studio ID: link cổng `/s/<studio_id>`, `/studios/<studio_id>/…`; địa chỉ Studio `https://st-<10 ký tự của ID>.<zone>` (`realm.ids.host_label`/`studio_origin`); op `realm.*` khoá theo `studio_id` (bỏ `hub_ref`); xác nhận xoá/rời = gõ lại TÊN Studio. Chi tiết: `plan-studio-id-routing.md` § "Đã làm — PR1".

Kế hoạch: `docs/dev-notes/plan-studio-portal.md` §6 (Studio nhiều người dùng), §6b.2 (`studio.members_max`), quyết định Q1–Q13.
Thiết kế: `design/studio-portal/20-members/` (FLOW.md: luồng, ca biên E1–E20, microcopy). Nền: S1 (`studio-s1.md`), S2 (`studio-s2.md`),
S3+S4 (`studio-s34.md`). Port từ yourharness: `cloud/contracts.py` (Cap / ROLE_CAPS / `can_assign_role`), `cloud/cell/{roles,chat_links}.py`,
`manager/cloud_roles.py` — KHÔNG port phần cloud/Docker/billing.

## Quyết định chốt (S5)

| # | Quyết định | Ở đâu |
|---|---|---|
| 1 | MỘT Chủ Studio. Đổi vai trò không bao giờ tạo/gỡ owner; sở hữu chỉ đổi bằng chuyển quyền, người nhận đồng ý trong 7 ngày | `studio/roles.can_assign_role`, `portal/members.transfer_*` |
| 2 | Lời mời đang chờ giữ chỗ trong `studio.members_max` (addon của CHỦ) | `Members.capacity`, kiểm lại trong transaction của `invite` |
| 3 | Chỉ người giao hoặc Quản trị dừng được run | `studio/permissions.block` (`run.stop|steer|continue|resume`) |
| 4 | Lịch của người rời/bị gỡ chuyển sang Chủ Studio (vẫn chạy) | `StudioService._after_removal` (hub, khi nhận sổ) |

## S5 — phía cổng (`portal/members.py`, migration portal.db v3)

- **Trang Thành viên** `/studios/<slug>/members`: thanh chỗ (thành viên + lời mời chờ / giới hạn), bảng thành viên, lời mời chờ (chỉ Quản trị+ thấy
  địa chỉ — E19), thẻ Quyền sở hữu. Mọi nút khoá đều có lý do (`.p-locked`).
- **Mời** (`/members/invite`): email hoặc tên đăng nhập, vai trò bằng `.p-rolepick` (không có Chủ Studio), gửi thư (SMTP thật / `MemoryMailer`) và
  luôn hiện link MỘT lần (`.p-reveal`). Link `/invite/<token>` (DB chỉ sha256): hạn 7 ngày, chỉ nhận bằng tài khoản có ĐÚNG email/tên đăng nhập;
  tài khoản khác → không đổi gì, email che `q•••@…`, ≥ 5 tài khoản khác trong 1 giờ → khoá link 1 giờ (`invite_attempts`). Từ chối → trả chỗ.
  "Gửi lại" = link mới (link cũ chết), hạn mới 7 ngày, ≤ 3 lần/24 giờ. Thu hồi = 1 bước.
- **Người mời mất quyền quản lý thành viên** (hạ xuống Thành viên/Người xem, bị gỡ, rời, chủ cũ sau chuyển quyền không giữ Quản trị) → lời mời của họ
  bị thu hồi ngay; ngoài ra `check` coi lời mời của người mời không còn `manage_members` là "không còn dùng được" (E8).
- **Đổi vai trò / gỡ / rời**: `BEGIN IMMEDIATE` (khoá ghi của SQLite — đóng vai "row lock") → đọc LẠI vai trò người làm + người bị đổi trong
  transaction → `can_assign_role` → ghi → `roster_seq + 1` → COMMIT → `push_roster` (admind `realm.members_push` → hub `studio.members_sync`).
  Form mang `expect` (vai trò đang hiển thị): khác → `stale` ("vừa thay đổi ở nơi khác", E11). Tự hạ vai trò, gỡ một Quản trị, rời Studio,
  chuyển quyền = 2 bước (gõ đúng địa chỉ Studio, so ở server). TRIGGER v1 "ít nhất một chủ" vẫn là lưới cuối.
- **Bị gỡ / bị hạ** → `notices` + `realm.sessions_revoke` (best-effort; hub cũng tự thu hồi khi nhận sổ có vai trò thấp hơn). Phiên hub bị thu hồi →
  hub `/login` → cổng `/s/<slug>` → không còn là thành viên mà có thông báo `removed` → `/notice` (tên + vai trò người gỡ tra từ portal.db, KHÔNG
  lấy từ URL). Được nâng: thông báo `promoted`, không cắt phiên.
- **Chuyển quyền sở hữu** `/studios/<slug>/transfer` (chỉ chủ): bước 1 chọn người nhận (thành viên chưa sở hữu Studio — người đã sở hữu bị khoá có
  lý do, E4) + vai trò của chủ sau khi chuyển (Quản trị mặc định / Thành viên / Người xem / rời); bước 2 nêu hậu quả theo gói NGƯỜI NHẬN (E6, E7)
  + gõ địa chỉ. Người nhận thấy ở `/start` + thư → `/transfers/<id>` → Nhận (kiểm lại OWN-LIMIT lúc nhận) / Từ chối. Một Studio chỉ một đề nghị mở
  (chỉ mục duy nhất có điều kiện). Hết 7 ngày / chủ huỷ / người nhận bị gỡ → đóng. Nhận: người nhận → owner trước, chủ cũ → vai trò đã chọn (TRIGGER
  thấy 2 owner trong lúc đổi), `studios.owner_account_id/owner_slot` đổi, thu hồi phiên hub của chủ cũ.
- **Audit chuỗi băm** của hệ: `invite.create|revoke|resend|accept|decline|wrong_account`, `member.role|remove|leave`,
  `owner.transfer_start|transfer_accept|transfer_end` — không token, không email người được mời (chỉ loại `email|username`).
- portal.db **v3**: `invitations.declined_at|send_count|last_sent_at`, `invite_attempts`, `ownership_transfers` (+ chỉ mục đề nghị mở),
  `notices`.

## S6 — phía hub (`studio/roles.py`, `caps.py`, `permissions.py`, `chat_links.py`; migration hub.db v41)

- **Khả năng** (`roles.Cap`, 16 + `MACHINE` không vai trò nào có): viewer = read; member = + chat, answer_questions, run_agents, approve_routine,
  estop_on; admin = + approve_destructive, manage_agents|policy|secrets|ai_provider|integrations|members, view_audit, estop_off; owner = + delete_studio.
  Chỉ VAI TRÒ cấp khả năng (không có grant riêng theo người).
- **`caps.METHOD_CAPS`** liệt kê TƯỜNG MINH mọi method RPC của daemon (test quét `daemon.methods` — thiếu hoặc thừa đều đỏ). Method lạ →
  `manage_policy` (fail-closed). `config.set` theo khoá: nhánh máy (`MACHINE_CONFIG_ROOTS`: runtime, web, guard, admin_*, workspace, filehub…) → `MACHINE`.
- **Cổng daemon** `Daemon._studio_gate` (trước handler, sau xác thực): web có khối `_client.portal` LUÔN bị kiểm; Telegram/Slack chỉ khi
  `login_mode=portal` (vai trò theo ghép nối cá nhân, không ghép → viewer); `call_as` nội bộ chỉ cho method ∈ `permissions.DELEGATED` (làm thay
  người: duyệt, câu hỏi, sandbox, agent.update) theo vai trò người được phục vụ. Vai trò hiệu lực = THẤP hơn giữa phiên và sổ thành viên; không
  có trong sổ → từ chối (trừ phiên có `portal_seq` mới hơn sổ). Từ chối ghi → audit `auth.denied`; từ chối đọc chỉ log DEBUG.
- **Luật riêng**: approval thường (`write|uncertain|safe`) cần `approve_routine` VÀ là người giao run (trừ Quản trị+); phá huỷ / tài nguyên bảo vệ /
  "luôn cho phép" / grant theo luật cần `approve_destructive`; Từ chối theo luật người giao. Câu hỏi: người giao trả lời trước trong
  `studio.assigner_first_s` (900 s) trừ khi người giao đã rời; Quản trị+ không chờ. `run.stop|steer|continue|resume`: run của mình, không thì
  `manage_agents`. ESTOP bật = `estop_on`, tắt = `estop_off`. "Người giao" = principal `portal:%` trong audit theo `runs.req_id` +
  `run_opts.portal_actor` + người tạo hội thoại điều phối viên + `created_by` task + chuỗi run cha.
- **Điều phối viên làm thay người**: run kind=manager mang `run_opts.portal_actor` (chat: người tạo hội thoại + người steer; nhịp/lịch: quyền
  NGƯỜI XEM — E16). Tool ghi của điều phối viên kiểm 2 lớp (`op_block` ở `ManagerOps.call` + `manager_block` ở daemon) với GIAO vai trò của mọi
  người đang được phục vụ. Hội thoại gắn người tạo (`manager_conversations.created_by`, v41); người khác không nhắn/sửa/lưu trữ hội thoại đó.
- **Chat cá nhân**: `studio.chat_pair_me {platform}` → mã `U` + 10 hex (10 phút, khoá sau 5 lần sai/người gửi, 50/15 phút toàn cục) → gửi trong
  DM bot → liên kết `<platform>.portal_links` + allowlist; audit `studio.chat_paired` principal của người đó. Gỡ khỏi sổ → gỡ liên kết + allowlist.
- **Web**: `studio.me` (cache 2 s/phiên, lỗi → viewer) → `can(cap)`, `lock_reason(cap)`, `act_lock(action)` (ACTIONS → method → `cap_for`, CÙNG bảng
  với daemon) trong mọi template; macro `act` khoá nút + lý do; chip vai trò ở menu; "Thành viên Studio" → trang Thành viên của cổng.
- **Local không đổi**: `login_mode=local` → không nhánh nào ở trên chạy (`tests/test_local_unaffected.py` thay `permissions.block` bằng hàm ném lỗi).

## Lệch kế hoạch

- Hàng đợi "row lock" = `BEGIN IMMEDIATE` (SQLite không có khoá dòng; portal là writer duy nhất portal.db).
- Chuyển quyền sở hữu CHƯA đẩy entitlements theo chủ mới (portal chưa có đường `realm.entitlements_push` — S7 quản trị addon). Gói hiển thị ở bước 2
  là giới hạn thành viên của người nhận; addon cấp Studio khác chưa áp lại cho tới lần đẩy entitlements kế tiếp.
- "Xin thêm chỗ thành viên" (FLOW §5 câu 10) chưa có nút — chỉ có câu hướng dẫn.
- Thông báo `demoted`/`promoted` chỉ xem ở `/notice`; cổng chưa chen trang thông báo trước handoff khi người bị hạ vào lại.
- Lời nhắn của người mời (FLOW `.p-code`) chưa có — CSS đã chép.

## Việc dở / rủi ro

- Thông báo Telegram/Slack chưa lọc theo vai trò từng chat (`chats_with_cap` của yourharness chưa port): chat đã ghép nhận mọi thông báo như trước.
- Ô soạn tin của island Điều phối (JS) chưa khoá theo vai trò trên giao diện — daemon vẫn chặn (`manager.chat` cần `chat`).
- Chat thêm vào allowlist bằng tay (không ghép cá nhân) ở chế độ portal có quyền Người xem.
- Ghép nối cá nhân ghi allowlist (`notify.<kênh>.allowed_chat_ids`) trực tiếp từ daemon.
- Vai trò trong audit chỉ thể hiện qua principal (`portal:<realm>:<account>`), chưa có cột vai trò.

## Test

`tests/test_portal_members.py` (cổng, admind/thư GIẢ), `tests/test_studio_roles.py` (bảng khả năng, quét METHOD_CAPS, cổng daemon theo vai trò,
duyệt/câu hỏi/run/ESTOP, điều phối viên giao vai trò, ghép nối chat, lịch chuyển chủ), `tests/test_local_unaffected.py`.
