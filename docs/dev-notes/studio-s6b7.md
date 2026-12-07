# S6b + S7 — Trang Admin của hệ, addon áp trong hub, nhập hub cũ, sổ tay vận hành

> **Cập nhật — plan-studio-id-routing PR1:** Studio không còn `slug`. Mọi chỗ `<slug>` dưới đây nay là Studio ID: link cổng `/s/<studio_id>`, `/studios/<studio_id>/…`; địa chỉ Studio `https://st-<10 ký tự của ID>.<zone>` (`realm.ids.host_label`/`studio_origin`); op `realm.*` khoá theo `studio_id` (bỏ `hub_ref`); xác nhận xoá/rời = gõ lại TÊN Studio. Chi tiết: `plan-studio-id-routing.md` § "Đã làm — PR1".

Kế hoạch: `docs/dev-notes/plan-studio-portal.md` (§6b, §5.3, §7; quyết định Q1–Q13, A1–A4). Màn hình: `design/studio-portal/30-admin/` + `FLOW.md`.
Nền: S1–S6 (`studio-s1.md` … `studio-s56.md`). Sổ tay người vận hành: `studio-runbook.md`.

## Đã làm

| Module | Vai trò |
|---|---|
| `portal/admin.py` | `AdminOps` (`svc.admin`) — nghiệp vụ trang Admin, đồng bộ trên `PortalStore`, mọi ghi → audit chuỗi băm của hệ. Tổng quan (đếm, `machine_gauges` luôn đủ khoá — None = chưa biết), cảnh báo `ALERT_DEF` (swap_high, disk_low, studio_failed, signup_burst, ai_queue_long, tamper, admind_down: bảng `alerts`, mở → đã xem → tự đóng khi hết; ẩn tạm), ESTOP (`realm.estop_*`), tài khoản (tìm cả theo Studio, chi tiết, huỷ phiên), Studio (đánh thức/ngủ/khoá/mở, chuyển chủ trực tiếp, xoá 2 bước gõ lại địa chỉ → `deleting` → `finish_deleting`), addon (`grant_preview` → `grant`, `revoke`, `set_default`; chỉ cấp cho tài khoản thuộc Studio), đẩy entitlements (`entitlements_for` → hash + `ent_seq`, không đổi thì không đẩy), cài đặt hệ (`SETTING_RULES`, secret ở bước 2), AI (tài khoản Claude của hệ), nhật ký (lọc, kiểm chuỗi), hạ tầng, nhập hub cũ. `tick()` = xoá dở + đẩy + cảnh báo |
| `portal/admin_web.py` | Route `/admin/*` (đăng nhập quản trị + TOTP, POST qua `form(admin=True)`: Origin + Sec-Fetch-Site + CSRF). Mọi thao tác nặng (ESTOP máy, xoá Studio, chuyển chủ, gỡ addon nặng, secret, Claude token) qua trang bước 2 chung `admin/confirm.html` |
| `portal/templates/admin/*` | Nav 4 nhóm (Giám sát / Người dùng / Máy / Cấu hình); `home`, `account`, `grant(_preview)`, `studio`, `addons`, `ai`, `infra`, `audit`, `settings`, `import`, `confirm` — lớp `.p-*`, không script/style inline |
| `realm/store.py` v4 | `studios.ent_seq|ent_hash|ent_pushed_at|imported`, bảng `alerts`, chỉ mục `account_addons(addon_id)` |
| `admind/ops_realm_admin.py` | Op `realm.*` cho trang Admin: `estop_on|off|status` (cờ `realm_estops` — chỉ hệ đã bật mới tắt; scope `machine` = `*`), `claude_list|add|assign|unassign` (kho Claude theo hệ, token chỉ qua stdin), `infra` (CHỈ ĐỌC + in lệnh chuyển hostname), `import_scan`, `portal_enable|disable` |
| `admind/db.py` v6 | Bảng `realm_estops`, `claude_accounts.realm` |
| `studio/entitlements.py` | Áp addon trong hub (chỉ khi `web.login_mode=portal`): `submit_gate` (AI cloud cần `ai.claude`/`ai.byok`; `ai.runs_per_day` theo người), `tool_policy` (gỡ WebFetch/WebSearch/office khỏi run), `mcp_allowed`, `office_allowed`, `rpc_block` (kênh chat khi `integrations.chat` tắt; BYOK chỉ chủ + chỉ khi có addon), `byok_on`. `policy/entitlements.json` nằm trong bản chuẩn toàn vẹn → sửa tay bị khôi phục. Thiếu/hỏng file trong chế độ portal → mặc định mã (fail-closed) |
| `runs.py`, `runtime/*`, `office/tools.py`, `daemon.py`, `studio/service.py` | Móc cổng: `submit` → `submit_gate` + `note_run`; `_prepare_spec` → `tool_policy`; `_open_mcp` → `mcp_allowed`; `RunSpec.byok` → `ANTHROPIC_API_KEY` chỉ khi không có token OAuth; `_studio_gate` → `rpc_block`; `entitlements_sync` thu hồi `ai.byok` → xoá khoá của chủ |
| `scripts/setup-hub-user.sh --realm <id>` | Vẫn MỘT script: kiểm `/etc/cfharness/realms/<id>.yml` + cfharness chung, in kế hoạch `realm init`; `WRITE=1` mới cài (`--write --bootstrap-portal`) + `realm admin-create` khi có `ADMIN_EMAIL`/`ADMIN_USERNAME`; in việc tay còn lại. Không tạo user hub |
| `docs/dev-notes/studio-runbook.md` | Sổ tay tiếng Việt: Google OAuth theo hệ, SMTP Gmail mật khẩu ứng dụng, DNS apex + `hub.`, tunnel riêng, realm init, admin-create, nhập hub cũ, chuyển hostname, `login_mode=portal`, quay lại |

Test: `tests/test_admin_console.py` (20 ca trang Admin qua Portal giả), `tests/test_addons.py` (10 ca hub in-process + FakeRuntime),
`tests/test_realm_admin_ops.py` (4 ca op admind qua FakeRunner), cập nhật `test_portal_studio.py`, `test_realm_admind.py`, `test_studio_roles.py`,
`test_web_portal_login.py`. Không gọi claude/sudo/launchctl/cloudflared/Google/SMTP thật.

## Lệch kế hoạch

- Chế độ portal fail-closed: thiếu `entitlements.json` → không AI cloud. Hub nhập từ trước giữ Claude bằng `ai.claude="hub"` (ô "Giữ AI Claude" khi nhập).
- `ai.runs_per_day` chỉ đếm run người giao trực tiếp (dispatcher/kỹ thuật không tính).
- `ai.priority`, `studio.disk_gb` chưa áp trong hub; `studio.no_sleep` chỉ áp ở `sleep_idle` của portal.
- BYOK chỉ dùng khi hub không có token OAuth.
- ESTOP phạm vi hệ chỉ gắn cờ các Studio có lúc bật (Studio tạo sau không thừa hưởng).
- Không có loop lag theo hub (bản xuất admin không có trường này) — trang Hạ tầng hiện phiên bản + last_seen.
- Cảnh báo chỉ hiện trên trang (chưa gửi Telegram/Slack/thư); "ẩn tạm" chỉ ảnh hưởng hiển thị.
- Giới hạn hệ + tên hiển thị chỉ đọc ở Cài đặt hệ (nằm trong yaml root-owned).
- Admin chuyển chủ trực tiếp, không cần người nhận đồng ý (Q: admin là quyền cao nhất).
- Xoá Studio không chờ 7 ngày: chuyển `deleting` ngay, admind sao lưu trước khi xoá.
- Hạ tầng chỉ đọc; chuyển hostname sang tunnel hệ = in lệnh cho người chạy (không tự sửa ingress/DNS).
- Không thêm RPC hub mới, không thêm loại event mới.

## Sửa theo review (S6b)

- `POST /support/download` gọi `support.list` (view_audit qua `_studio_gate`) và chỉ cấp link khi gói có trong danh sách — trước đó viewer cổng
  đoán tên gói theo dấu thời gian rồi tải được. Test `tests/test_support_bundle.py::test_web_download_viewer_portal_session_refused`.
- `/admin/login`: sai TOTP đếm khoá `totp:acct:<id>` (+ cặp tài khoản/IP, tài khoản, IP), `password_login(clear_pair=False)` — bộ đếm chỉ xoá khi cả
  mật khẩu lẫn TOTP đúng. Test `test_admin_totp_wrong_code_locks_even_with_right_password`.
- Sổ thành viên: migration portal.db v5 `studios.roster_pushed_seq`; `tick()` (`push_stale_rosters`) và lúc Studio chuyển về `ready` (không chỉ
  provisioning→ready) đẩy lại khi `roster_seq > roster_pushed_seq`. Test `test_failed_or_asleep_roster_push_is_retried_by_tick`.
  Lệch: phía hub KHÔNG tự từ chối lệnh chat khi sổ "cũ" — hub không biết seq ở cổng; khoảng hở còn lại = tới lượt `tick` kế tiếp (Studio thức).
- `/password/new` chỉ nhận khi `must_change_pw`; còn lại về `/account` (đổi ở `/account/password`, hỏi mật khẩu hiện tại). Test
  `test_password_new_only_for_forced_change`.
- `ProviderRouting.route` + `routed_oneshot`: không có addon AI cloud → như local_only (local hoặc bỏ lượt). Test
  `tests/test_addons.py::test_background_oneshot_never_cloud_without_ai_addon`.

## Việc dở

- Gửi cảnh báo admin ra Telegram/Slack/thư; ngưỡng cảnh báo cấu hình được.
- Áp `ai.priority` (hàng đợi AI theo hệ) và `studio.disk_gb` (quota APFS).
- Chạy thử đầu-cuối trên máy thật: realm init → cổng → nhập hub cũ → `login_mode=portal` → rollback.
- Gộp `portal/handoff.py` với `studio/handoff.py` (từ S3/S4).
