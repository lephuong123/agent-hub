# S2 — Hub nhận đăng nhập qua cổng (plan-studio-portal §4, §8, §11 dòng S2)

> **Cập nhật — plan-studio-id-routing PR1:** Studio không còn `slug`. Mọi chỗ `<slug>` dưới đây nay là Studio ID: link cổng `/s/<studio_id>`, `/studios/<studio_id>/…`; địa chỉ Studio `https://st-<10 ký tự của ID>.<zone>` (`realm.ids.host_label`/`studio_origin`); op `realm.*` khoá theo `studio_id` (bỏ `hub_ref`); xác nhận xoá/rời = gõ lại TÊN Studio. Chi tiết: `plan-studio-id-routing.md` § "Đã làm — PR1".

> **Cập nhật — plan-studio-id-routing PR4:** payload thêm `sid` (Studio ID, BẮT BUỘC) — hub so với `web.portal.studio_id` (thiếu khoá → `not_configured`, khác/thiếu `sid` → `bad_studio`); nhãn đầu của `web.public_origin` phải là `st-<ID>` (`config set` kiểm chéo). Cookie phiên trên host public = `__Host-ahub_web_<hash>`. Biến thể Studio khác site với cổng: `web.portal.handoff_page: true` → `/login/portal` trả trang 200 + `static/handoff.js` POST cùng origin tới `/login/portal/finish` (khoá `k` vẫn chỉ qua fragment, không nằm trong HTML). Chi tiết: `plan-studio-id-routing.md` § "Đã làm — PR4".

Kế hoạch: `docs/dev-notes/plan-studio-portal.md` (v3, Q1–Q13 đã chốt). Phần này CHỈ phía hub. Test: `tests/test_web_portal_login.py`
(+ ca `cfharness studio …` trong `tests/test_guard_classifier.py`). Không migration (trạng thái ở `hub_state studio.*` + file).

## Đã làm

| Module | Vai trò |
|---|---|
| `studio/handoff.py` | THUẦN: JWS compact Ed25519 tự viết bằng `cryptography` (`alg=EdDSA`, `typ=cfh-handoff+jwt` ghim cứng; header lạ — `jku`, `x5u`… — bị từ chối), `mint` (cho portal S3 + test), `verify` → `HandoffClaims` hoặc `HandoffInvalid(reason)` (`REASONS` cố định), `JtiCache` (RAM + bản chụp), `min_role` |
| `studio/service.py` | `hub.studio` (`attach` trong `Hub.__init__`, TRƯỚC `integrity.attach`): `portal_login`, `members_sync`, `entitlements_sync` (+ writer `write_entitlements` được integrity bọc), `sessions_revoke`, `status`; `validate_setting` cho `web.login_mode` + `web.portal.*`; `require_machine_admin` |
| `studio/rpc.py` | RPC `studio.status` (đọc) + `studio.portal_login|members_sync|entitlements_sync|sessions_revoke` (`MUTATING_STUDIO`, tự bọc audit). Tất cả ∈ `auth.HUMAN_ONLY`, không ở `MANAGER_ALLOWED`. CLI `cfharness studio status|members-sync --file <json|->|entitlements-sync --file …|sessions-revoke <account_id>` (∈ `HUB_HUMAN_ONLY_CLI`, agent gõ đều bị chặn) |
| `web/portal.py` | `PortalWeb.from_cfg` (None = chế độ local), `POST /login/portal`, `portal_url` (`<cổng>/s/<slug>?next=…`, slug = nhãn đầu của host `web.public_origin`), `safe_next`, `PortalRevocations` (đọc `auth/portal-revoked.json` theo mtime), `client_meta` |
| `web/security.py` | `Session.portal` (`{account_id, role, email, name, realm, roster_seq}`), `WebAuth.portal_ok` (phiên portal tạo trước mốc thu hồi chết ngay) |
| `web/app.py` | `WebState.portal`; `create_app(web_cfg=…)` (nhánh `web` của config); Guard: chưa đăng nhập + host public + portal → về cổng; `/login` (`_portal_login_gate`), `/enroll` (404), `/logout` (về cổng), `devices_on` (tắt), ô TOTP (ẩn) |
| `auth.py` | `clean_client_meta` nhận `portal` (`<realm>:<account_id>`) + `portal_role` CHỈ với token web; `principal_of` → `portal:<realm>:<account_id>` |
| `templates/portal_error.html`, `static/portal/{tokens,components}.css` | Trang lỗi vào Studio theo bộ thiết kế `design/studio-portal/` (chép nguyên `tokens.css` + `components.css`, không script/style inline) |

Cấu hình (nhánh `web` ∈ `integrity.SECURITY_KEYS`, `config.set` HUMAN_ONLY; KHÔNG có trong danh mục Cài đặt web):
`web.login_mode` = `local` (mặc định) | `portal`; `web.portal.pubkey` (khoá CÔNG KHAI Ed25519, 32 byte base64url), `web.portal.origin`
(`https://hub.<zone>`, không path/cổng lạ), `web.portal.realm` (mã hệ `[a-z][a-z0-9_-]{0,7}` = `iss`). Chế độ portal cần đủ
`origin` + `realm` + `web.public_origin`, thiếu → `cfharness web` từ chối khởi động (không chạy nửa vời). Đổi `login_mode` → khởi động lại web
(admind làm khi tạo Studio). Khoá công khai đọc LẠI mỗi lần đăng nhập (daemon) → đổi khoá có hiệu lực ngay.

### Hợp đồng token (portal S3 phải tuân theo)
- Payload `{iss: realm, aud: hub_id, sub: account_id, name, email, role, roster_seq, jti, iat, exp}`; `hub_id` = `admin_overview.hub_id(HUB_HOME)`
  (16 hex — admind lấy qua `cfharness web --json` hoặc `cfharness studio status --json`); `exp - iat ≤ 60`; lệch đồng hồ chấp nhận ≤ 30 s;
  `jti` 16–64 ký tự `[A-Za-z0-9_-]`; `role ∈ owner|admin|member|viewer`; `sub` `[A-Za-z0-9_-]{3,40}`; `name` ≤ 120, `email` ≤ 254 một dòng.
- Trình duyệt POST form (`application/x-www-form-urlencoded`, trường `token`, tuỳ chọn `next` = đường dẫn nội bộ) tới
  `https://<slug>.<zone>/login/portal`. Token trong query (kể cả của POST) / GET → từ chối. Header `Origin` PHẢI là `web.portal.origin` →
  trang tự gửi của cổng KHÔNG được đặt `Referrer-Policy: no-referrer`/`same-origin` (trình duyệt gửi `Origin: null`) — dùng
  `strict-origin-when-cross-origin` (mặc định) hoặc `origin`.
- Cổng và Studio phải CÙNG site (`hub.<zone>` ↔ `<slug>.<zone>`): phiên hub dùng cookie `SameSite=Strict`, đăng nhập trả 303 về trang Studio —
  điều hướng tiếp theo cùng site nên cookie được gửi. (Không dùng trang trung gian vì khoá phiên `k` không bao giờ được nằm trong HTML.)
- Daemon kiểm: chế độ portal, đủ cấu hình, Host ∈ host của `web.public_origin`, chữ ký, `iss`, `aud`, hạn, `jti` một lần (RAM +
  `hub_state studio.portal_jti`), sổ thành viên (sổ có `seq ≥ roster_seq` của token → tài khoản phải có trong sổ, vai trò = THẤP HƠN của token và
  sổ; token mới hơn sổ → tin token), danh sách thu hồi (`iat ≤ mốc` → từ chối). Lỗi → 401 + trang "Về cổng đăng nhập" (không nêu lý do; lý do ở
  audit `studio.portal_login` outcome `denied` + log `reason`).

### Admind (S1/S5/S6b) gọi hub thế nào
`sudo -u <user> cfharness studio members-sync --file -` (stdin JSON `{seq, members:[{account_id, role}]}`), `… entitlements-sync --file -`
(`{seq, entitlements:{…}}`), `… sessions-revoke <account_id>`. Daemon chỉ nhận ba method này từ CLI token người hoặc nội bộ (`require_machine_admin`);
tiến trình web (kể cả phiên Chủ Studio), MCP, Telegram/Slack, điều phối viên, agent → `Blocked{reason: not_machine_admin}` + `auth.denied`.
`seq` phải tăng (trùng/cũ → `Conflict{reason: stale_seq}`, mã thoát 1). Sổ phải có ≥ 1 owner (rỗng = Studio chưa có sổ).

## Bất biến
- `login_mode=local` (mặc định): `WebState.portal is None`, route `/login/portal` KHÔNG đăng ký, mọi nhánh mới không chạy — test
  `test_local_unaffected` so từng byte phản hồi (status, header, thân) của app có/không có `web_cfg`.
- Chế độ portal, host public: không có đường đăng nhập nào ngoài `/login/portal` (GET `/login` → cổng; POST `/login` mã/link/thiết bị → 403;
  `/enroll` 404; thiết bị tin cậy tắt). `cfharness.localhost` + link một lần CLI giữ nguyên (chủ máy, phiên không có `portal`); ô mã TOTP ẩn và POST
  mã → 403. `cfharness web totp enroll` từ chối ở chế độ portal.
- Token không bao giờ vào audit/log/URL (handler `pop("token")` trước khi audit; `token` ∈ `FAILURE_DROP_KEYS`).
- Thu hồi: `hub_state studio.revoked` (nguồn) → file `HUB_HOME/auth/portal-revoked.json` 0600 (daemon dựng lại lúc khởi động). Web đọc theo mtime;
  file không phải của mình / symlink / hỏng → MỌI phiên portal chết (fail-closed). `auth/` đã nằm trong denyRead/denyWrite của sandbox + `permissions.deny`.
- `policy/entitlements.json` chỉ ghi qua `StudioService.write_entitlements` (bọc trong `guard/integrity.attach` → chụp lại bản chuẩn); sửa tay → bị khôi phục.
- Chuyển hub: `studio.portal_jti`, `studio.revoked` ∈ `hub_transfer.MACHINE_STATE` (gắn hub_id của máy cũ); `studio.roster` ∈ `CLONE_STATE`.

## Lệch kế hoạch / quyết định
- Kiểm token ở DAEMON (RPC `studio.portal_login`, chỉ token web) thay vì trong tiến trình web: cache jti + `hub_state` một chỗ (daemon là writer duy nhất
  của hub.db), khoá công khai đọc mới mỗi lần, audit principal `portal:<realm>:<account_id>` đặt đúng cho dòng đăng nhập.
- "Chỉ từ root/admin caller": hub không có danh tính root trên socket (admind chạy CLI dưới user của hub). Diễn giải = token NGƯỜI của CLI (`cred=human`)
  hoặc nội bộ; mọi kênh khác bị chặn. Khi có kênh admind riêng (S1), siết thêm ở `require_machine_admin`.
- `members_sync` tự thu hồi phiên của tài khoản bị gỡ / hạ vai trò (plan §6.3 "huỷ phiên NGAY"), không chờ admind gọi `sessions_revoke` riêng.
- Mốc thu hồi chính xác tới ms; token có `iat` (giây, làm tròn xuống) trong cùng giây với mốc thu hồi bị từ chối (fail-closed — cổng thử lại giây sau).
- `entitlements.json` mới chỉ LƯU (stub); áp ở daemon (`Blocked` provider cloud, loại tool, hạn mức) là S6b. Sổ thành viên chỉ dùng cho đăng nhập; vai
  trò chưa chặn RPC (S6 `METHOD_CAPS`).
- Không thêm loại event mới: đăng nhập dùng `web.notify` sẵn có với `method=portal` (Telegram "Đăng nhập web bằng cổng đăng nhập").

## Việc dở
- S6: daemon áp vai trò (`METHOD_CAPS`), web ẩn/khoá nút theo vai trò (`design/studio-portal/20-members/10-in-hub-role-ux.html`), thanh ngữ cảnh
  hệ/Studio/vai trò trong hub.
- S6b: áp `entitlements.json`.
- Đổi `login_mode` lúc web đang chạy chưa có hiệu lực tới khi khởi động lại web (như `web.trusted_devices`).
- `hub export --for clone` của Studio: bản sao giữ `web.login_mode/portal` (cấu hình) — admind của máy đích phải đặt lại khoá/`aud` (hub_id đổi theo HUB_HOME).
