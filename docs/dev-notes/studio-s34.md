# S3 + S4 — Web cổng đăng nhập của hệ + tạo Studio

> **Cập nhật — plan-studio-id-routing PR1:** Studio không còn `slug`. Mọi chỗ `<slug>` dưới đây nay là Studio ID: link cổng `/s/<studio_id>`, `/studios/<studio_id>/…`; địa chỉ Studio `https://st-<10 ký tự của ID>.<zone>` (`realm.ids.host_label`/`studio_origin`); op `realm.*` khoá theo `studio_id` (bỏ `hub_ref`); xác nhận xoá/rời = gõ lại TÊN Studio. Chi tiết: `plan-studio-id-routing.md` § "Đã làm — PR1".

Kế hoạch: `docs/dev-notes/plan-studio-portal.md` (§2.2, §3, §4, §5.1–5.4, §5.7, Q1, Q8, Q11, Q13). Nền: S1 (`studio-s1.md`).
Hợp đồng handoff phía hub: S2 (`studio-s2.md`, nhánh riêng). Màn hình theo `design/studio-portal/10-auth/` (+ `30-admin/` bản tối thiểu).

## Đã làm

| Module | Vai trò |
|---|---|
| `portal/app.py` | Starlette MỘT hệ, chỉ loopback. `HostRouter`: `<zone>` → trang giới thiệu tĩnh + "Đăng nhập" (không phiên, không form); `hub.<zone>` → cổng; host loopback chỉ `/healthz`; host khác → 421. `SecurityHeaders` (ASGI thuần): CSP `'self'`, `Referrer-Policy: strict-origin-when-cross-origin`, HSTS, nosniff, `X-Frame-Options: DENY`, `no-store`. Cookie phiên `__Host-cfh_<hệ>` (Secure, HttpOnly, Lax), cookie tiền phiên `__Host-cfh_<hệ>_pre` (gắn CSRF trước đăng nhập), `__Host-cfh_<hệ>_oidc` (state), quản trị `cfh_<hệ>_admin` (Path=/admin, Strict). POST: `Origin` == origin cổng + `Sec-Fetch-Site` (nếu có) == same-origin + CSRF HMAC gắn phiên. IP người dùng = `CF-Connecting-IP` chỉ khi peer loopback. Vòng nền `svc.tick` (đối chiếu Studio đang tạo/đánh thức, cho ngủ Studio rảnh, dọn bảng) |
| `portal/service.py` | Nghiệp vụ đồng bộ trên `PortalStore`: đăng nhập mật khẩu (scrypt, cùng câu cho "không có tài khoản"/"sai mật khẩu", khoá 15 phút sau 5 lần theo tài khoản+IP, 20 lần theo tài khoản, 50 lần theo IP — bộ đếm trong `login_attempts` của portal.db), Google (luật liên kết port từ yourharness `service.py:510-560`), phiên (DB chỉ giữ sha256, 30 ngày tuyệt đối / 14 ngày không dùng; quản trị 8 giờ / 30 phút), đổi mật khẩu bắt buộc lần đầu, đặt lại qua thư (token 30 phút, một lần, cùng câu trả lời dù email có hay không), điều khoản, tạo Studio, tiến độ, thử lại/huỷ, lời mời (chỉ nhận), vào Studio, ngủ/đánh thức, hàng chờ hết chỗ, quản trị hệ. Mọi thay đổi → audit chuỗi băm của hệ (không mật khẩu/token/secret) |
| `portal/oidc.py` | Google code + PKCE S256 + state (cookie == query, dòng DB dùng một lần) + nonce. `id_token` chỉ RS256 (kiểm bằng `cryptography`, khoá ≥ 2048 bit, JWKS cache), `iss`/`aud`/`azp`/`exp`/`iat`/`nonce`, `email_verified is True` |
| `portal/handoff.py` | Token `cfh-handoff+jwt` EdDSA theo hợp đồng S2: `iss` = mã hệ, `aud` = hub_id (16 hex), `sub`, `name`, `email`, `role`, `roster_seq`, `jti`, `exp - iat` ≤ 60 (mặc định 45). Chỉ trong thân form POST tự gửi (`opening.html`), không URL/log/audit |
| `portal/mailer.py` | `SmtpMailer` (STARTTLS/SSL, chỉ ghi tên lớp lỗi) + `MemoryMailer` (test). Gmail: `smtp.host=smtp.gmail.com`, `smtp.port=587`, `smtp.tls=starttls`, `smtp.user=<gmail>`, `smtp.password` = mật khẩu ứng dụng |
| `portal/turnstile.py`, `portal/http.py` | Turnstile siteverify (tắt khi chưa cấu hình); HTTP chỉ https, không proxy, không redirect |
| `portal/admind.py` | `RealmAdmind`: chỉ op `realm.*` qua socket riêng của hệ |
| `portal/cli.py` | `cfharness portal serve --realm X [--port] [--host loopback]`, `portal settings show|set`, `portal secret set|rm|status` (đọc stdin vào vault). Chỉ hiện với root/user dịch vụ; `portal` ∈ `HUB_HUMAN_ONLY_CLI` |
| `portal/templates/`, `portal/static/` | Template theo mockup 10-auth (lớp `.p-*`), CSS chép từ `design/studio-portal/` (tokens, components, screens — bỏ quy tắc chỉ cho mockup; admin), `portal.js` (hiện/ẩn mật khẩu, tự gửi form handoff, thăm dò tiến độ/đánh thức, gợi ý + kiểm địa chỉ, chép mật khẩu tạm). Chữ agent/người dùng chỉ qua autoescape/`textContent` |
| `realm/store.py` v2 | `studios.hub_id|job_id|create_attempts|error_code`, `sessions.method|step_up_at`, bảng `capacity_waitlist`, chỉ mục lời mời/token |
| `admind/ops_realm.py` | `realm.studio_get` trả `hub_id` (`admin_overview.hub_id(~/.cfharness)` của user Studio — `aud` của token) + `created_at` job; op mới `realm.studio_retry` (job tạo lỗi → chạy tiếp từ bước lỗi) và `realm.studio_cancel` (huỷ + dọn bước đã làm). `set_portal_pubkey` chỉ đặt `web.portal.pubkey` |
| `admind/studio_jobs.py` | `PortalConfigStep` đặt ĐÚNG khoá S2 nhận (`web.portal.realm|origin|pubkey`, rồi `web.login_mode=portal`) + `AI_LOCAL_DEFAULTS` (§5.7: Ollama bật, provider mặc định ollama, việc nền `local`, tắt graph_extract/mirror, curation, eval) |

Luồng: đăng nhập → `/start` (A4: chưa có Studio → tạo hoặc nhận lời mời; một Studio → vào thẳng; nhiều → chọn) → tạo Studio (tên, địa chỉ
3–40 ký tự không dấu + tên dành riêng của hệ, điều khoản, Turnstile nếu bật, trần tạo/IP/ngày) → `realm.studio_create` → trang tiến độ 6 bước
(thăm dò `progress.json`, nhóm bước job admind thành bước người hiểu) → xong: thư báo + đẩy sổ thành viên → `/s/<slug>` = trang "Đang mở Studio"
tự POST token tới `https://<slug>.<zone>/login/portal` (CSP `form-action` thêm đúng origin Studio). Studio ngủ → `realm.studio_wake` + trang chờ
thăm dò; quá `max_active_studios` → hàng chờ. Studio tạm khoá / không phải thành viên → trang "Chưa vào được" (không phân biệt "không có" với
"không phải thành viên"). "Đăng xuất mọi nơi" huỷ phiên cổng + `realm.sessions_revoke` ở mọi Studio.

Quản trị hệ (`/admin`, tối thiểu của S4): kích hoạt bằng link một lần (`realm admin-create`) → đặt mật khẩu + TOTP bắt buộc; đăng nhập mật
khẩu + TOTP (chống dùng lại bước); Tổng quan (đếm + tải máy qua `realm.machine_stats`), Tài khoản (tìm, khoá/mở — khoá huỷ mọi phiên, đặt lại
mật khẩu 2 bước → mật khẩu tạm hiện một lần), Cấp tài khoản (A4: bắt buộc tạo Studio mới hoặc thêm vào Studio có sẵn; lỗi tạo Studio → tài khoản
`disabled`), Studio, Chặn đăng ký (email/tên miền).

Test: `tests/test_portal_auth.py`, `tests/test_portal_studio.py` (helper `tests/portal_fakes.py`: IdP Google giả ký RS256, admind giả, Turnstile
giả, hộp thư giả, đồng hồ giả; một ca chạy qua Dispatcher admind thật với runner giả), ca retry/cancel trong `tests/test_realm_admind.py`, CLI
người trong `tests/test_guard_classifier.py`. Không gọi Google/SMTP/Cloudflare/admind/launchctl thật.

## Lệch kế hoạch

- **Token handoff tự ký ở `portal/handoff.py`** (cùng hợp đồng với `studio/handoff.py` của S2) để nhánh S3/S4 không phụ thuộc nhánh S2 chưa gộp.
  Sau khi gộp S2: dùng chung một module (việc dở).
- **Turnstile cần ngoại lệ CSP** (`script-src`/`connect-src`/`frame-src https://challenges.cloudflare.com`) — CHỈ trên trang tạo Studio và chỉ khi
  bật. Trang vào Studio thêm `form-action https://<slug>.<zone>`.
- **Cấu hình cổng chỉ sửa ngoại tuyến bằng CLI** (`portal settings set` khi portal dừng — portal.db một writer; secret vào vault đọc lại mỗi lần
  dùng nên đặt được khi đang chạy). Trang cài đặt hệ trên web là S6b.
- **AI local mặc định**: `runtime.ollama.jobs` không có giá trị "bỏ qua" → đặt `local` + tắt nguồn sinh việc nền tốn model. Vòng học (review)
  bật/tắt ở `policy/learning.yaml` (chỉ người) — S4 không đổi.
- **Không có trang "Sửa họ tên", "Gỡ liên kết Google", lời mời gửi đi, addon, cài đặt hệ** (S5/S6b). Lời mời chỉ NHẬN được ở `/start`.
- **Nơi đăng nhập** chỉ hiện thời điểm + cách đăng nhập (không vị trí địa lý — không tra GeoIP).
- Đăng xuất mọi nơi và khoá tài khoản huỷ phiên hub qua `realm.sessions_revoke` (best-effort: Studio ngủ/admind vắng → phiên hub hết theo hạn).

## Việc dở

- Gộp `portal/handoff.py` với `studio/handoff.py` (S2) sau khi S2 vào main; chạy thử đầu-cuối cổng → hub thật.
- Lệch S1↔S2 về đồng bộ thành viên: admind `realm.members_push` gọi `studio members-sync --stdin` với `{realm, roster_seq, members}`, S2 nhận
  `studio members-sync --file -` với `{seq, members}` — cần thống nhất một phía (portal đã gọi `members_push` best-effort).
- S2: `web.login_mode` cần khởi động lại web hub — job tạo Studio chưa khởi động lại web sau khi đặt `portal`.
- Thư "báo khi có chỗ" cho `capacity_waitlist` (đã ghi danh sách, chưa gửi).
- Trang cài đặt hệ trên web (Google/SMTP/Turnstile), audit + cảnh báo cho quản trị hệ (S6b).
