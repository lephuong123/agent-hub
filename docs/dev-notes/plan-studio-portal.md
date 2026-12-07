# Kế hoạch: Cổng đăng nhập + Studio nhiều người dùng (thay đăng nhập TOTP theo từng subdomain)

> **Cập nhật — plan-studio-id-routing PR1:** Studio không còn `slug`. Mọi chỗ `<slug>` dưới đây nay là Studio ID: link cổng `/s/<studio_id>`, `/studios/<studio_id>/…`; địa chỉ Studio `https://st-<10 ký tự của ID>.<zone>` (`realm.ids.host_label`/`studio_origin`); op `realm.*` khoá theo `studio_id` (bỏ `hub_ref`); xác nhận xoá/rời = gõ lại TÊN Studio. Chi tiết: `plan-studio-id-routing.md` § "Đã làm — PR1".
>
> **Cập nhật — plan-studio-id-routing PR2:** Studio KHÔNG còn tên miền riêng: job `studio.create|delete` không có bước DNS/ingress/tunnel/HTTPS, không ghi bảng `domains`, không cần zone trong SAC; hub được đặt `web.public_origin = https://st-<ID>.<zone>` + `web.portal.studio_id`. Mọi chỗ "CNAME + ingress trên tunnel của hệ" / "thu hồi tên miền" của Studio dưới đây đã bỏ (chỉ còn cho hub standalone). Chi tiết: `plan-studio-id-routing.md` § "Đã làm — PR2".

> **Cập nhật — plan-studio-id-routing PR3:** mọi Studio của hệ ở `https://st-<ID>.<studio_suffix>` (cấu hình hệ `studio_suffix`, mặc định = zone), đi qua MỘT CNAME wildcard + MỘT luật ingress `*.<studio_suffix>` → router `cfharness realm router <hệ>` (LaunchDaemon `com.cfharness.router.<hệ>`, user dịch vụ, `router_port` loopback). Router đọc `portal.db` chỉ đọc, ghi `router.db` (`router_hints`). Ingress của hệ = cổng → wildcard → 404 (tĩnh, đặt một lần). Chi tiết: `plan-studio-id-routing.md` § "Đã làm — PR3", runbook §4b.

> **Cập nhật — plan-studio-id-routing PR4:** token handoff có claim `sid` (Studio ID) BẮT BUỘC, hub so với `web.portal.studio_id` (ba lớp ràng token vào một Studio: `aud`, `sid`, Host); nhãn host của `web.public_origin` phải là `st-<ID>`; cookie phiên hub trên host public `__Host-ahub_web_<hash>`, cookie quản trị cổng `__Host-cfh_<hệ>_admin` (Path=/, phạm vi `/admin` kiểm ở server); PDF inline có CSP `sandbox`; agent không gọi được cổng/router (`127.0.0.1:<portal_port|router_port>`) và không đọc `router.db`/log `/var/log/cfharness-{portal,tunnel,router}-<hệ>.log`. `realm.portal_enable` (hub nhập) chuyển hub sang `st-<ID>`. Chi tiết: `plan-studio-id-routing.md` § "Đã làm — PR4".

> **Cập nhật — plan-studio-id-routing PR5 (URL + tên miền hiện hành, thay mọi chỗ `<slug>.<zone>` / landing apex bên dưới):** cổng ở `https://hub.<zone>` (mọi trang người dùng + `/admin`); Studio ở `https://st-<ID>.<studio_suffix>` (mặc định suffix = zone; hệ `tt` dùng `*.trungtamdhs.com`); cổng vào Studio là `hub.<zone>/s/<studio_id>`. **Không trỏ apex** của zone vào hệ — ingress của hệ chỉ có ba luật (cổng → `*.<studio_suffix>` → router → 404), apex `cchchn.com` giữ nguyên website hiện có (Q1 "landing ở tên gốc" coi như bỏ). Mỗi hệ đúng hai bản ghi DNS do người đặt một lần: `hub.<zone>` và `*.<studio_suffix>` — kiểm trước bằng `cfharness realm dns-wildcard <hệ> --check` (chỉ đọc; zone có `*` sẵn → domain riêng làm `studio_suffix`). Hub nhập không chuyển hostname sang tunnel của hệ nữa: bật đăng nhập qua cổng chuyển hub sang `st-<ID>`, rồi hostname cũ dọn bằng `cfharness realm decommission-hostnames --realm <hệ>` (chạy thử mặc định; `--write` chỉ xoá CNAME theo record id đã lưu + đích đúng tunnel hệ, một lần sửa ingress + một kickstart). Không còn gợi ý `--overwrite-dns` ở đâu. Sổ tay: `studio-runbook.md` §4, §8, §8b.

Trạng thái: **v3 — đã chốt Q1–Q13 với chủ repo (2026-12-06)**. Chưa có code.

## 0. Quyết định đã chốt

| # | Chốt |
|---|---|
| Q1 | **`trungtamdhs.com` / `cchchn.com` (tên gốc) = landing page giới thiệu + nút Đăng nhập** (tĩnh, không phiên). Ứng dụng sau đăng nhập ở **`https://hub.trungtamdhs.com` / `https://hub.cchchn.com`** (cổng: đăng nhập, `/start`, Studio của tôi…); Studio mở ở `https://<slug>.<zone>`; trang quản trị ở **`hub.<zone>/admin`**. Lưu ý: tên gốc `cchchn.com` đang trỏ tới một trang khác — thay bằng landing là việc của chủ repo xác nhận lúc chuyển |
| Q2 | Đăng nhập: **Google OAuth** (tự đăng ký, không giới hạn số người) + **tài khoản/mật khẩu do quản trị cấp** (trang quản trị của hệ). SMTP miễn phí chỉ để gửi thông tin đăng nhập / đặt lại mật khẩu / lời mời |
| Q3 | **Mở cho mọi người.** Mỗi email Google / mỗi tài khoản **sở hữu tối đa 1 Studio** (vẫn có thể là thành viên Studio của người khác) |
| Q4 | **Hai hệ độc lập**: `trungtamdhs.com` và `cchchn.com` — riêng CSDL, riêng khoá, riêng tunnel, riêng tài khoản/Studio; chỉ dùng chung MÃ NGUỒN và phần hạ tầng máy (admind). Thiết kế để sau này tách một hệ sang máy khác |
| Q5 | **Studio nhiều người dùng** có phân quyền — làm trong kế hoạch này (§6) |
| UX | Có bộ thiết kế UI/UX theo chuẩn chung (`design/studio-portal/`, §9) |
| Q6 | AI mặc định của Studio mới = **model local (Ollama)**, không cần quản trị duyệt. Quản trị hệ vẫn có thể gán tài khoản Claude cho Studio cụ thể (tuỳ chọn) |
| Q7 | Người dùng/quản trị chỉ thấy **Studio ID**; user macOS vẫn giữ làm ranh giới bảo mật nhưng là chi tiết nội bộ, tên sinh từ Studio ID (§5.5) |
| Q8 | Studio không hoạt động 7 ngày → ngủ; không tự xoá |
| Q10 | Chủ Studio tự dán khoá API được — chỉ khi admin bật addon `ai.byok` cho tài khoản |
| Q11 | Trang Admin = **đường dẫn `/admin` trên host cổng của hệ** (không subdomain riêng). Cookie admin riêng (`__Host-` không dùng được Path → tên riêng + `Path=/admin`), đăng nhập lại + TOTP khi vào `/admin`, CSP/CSRF như portal |
| Q12 | Tài khoản mất Studio cuối cùng → về `/start` |
| Q13 | Admin đầu tiên mỗi hệ tạo bằng lệnh trên máy (`cfharness realm admin-create`, chỉ người, in link kích hoạt một lần); vào `/admin` bắt TOTP |
| UX | Câu hỏi mở trong `design/studio-portal/*/FLOW.md` theo phương án agent thiết kế đã chọn (đổi sau nếu cần) |
| A1–A4 | Admin hệ xem số liệu máy · admin duyệt/xoá Studio trực tiếp, là quyền cao nhất · bỏ tầng super admin (chưa làm) · **mọi tài khoản BẮT BUỘC thuộc ≥ 1 Studio** (sở hữu hoặc thành viên); addon chỉ cấp cho tài khoản đã thuộc Studio |

## 1. Luồng hiện tại (đã khảo sát)

| Thành phần | Hiện trạng | Nguồn |
|---|---|---|
| Hub = 1 user macOS | `setup-hub-user.sh` / job `user.create` (11 bước) của admind: user ẩn, cài đặt, LaunchDaemon, cổng web/mcp, tunnel, TOTP | `scripts/setup-hub-user.sh`, `admind/lifecycle.py` |
| Địa chỉ | MỖI hub một hostname trên MỘT tunnel `cfharness` chung cho 2 zone: `lamlinh, admin, phuonglq, bbvilla, tat .trungtamdhs.com` · `admin, vanha, tienhoang .cchchn.com` | `~/.cloudflared/cfharness-config.yml` |
| Đăng nhập hub | Mỗi hub tự lo: TOTP + thiết bị tin cậy + `LoginLimiter` (RAM) trên host public; link một lần HMAC cho máy cục bộ. Admin `web totp enroll` rồi gửi link tay | `web/security.py`, `web/totp.py`, `web/devices.py`, `web/public.py` |
| Danh tính người | Hub KHÔNG có danh tính người (user OS + 1 bí mật TOTP). Hub là mô hình MỘT người: mọi người gọi qua web là "người" (`HUMAN_ONLY`) | `auth.py` |
| Quản trị máy | SAC + admind (root, Unix socket, `sac.db`, vault, job, Cloudflare API) | `docs/dev-notes/superadmin.md` |

Tham khảo đã có sẵn ở `~/Workspace/yourharness` (SaaS): Google OIDC PKCE (`cloud/controlplane/oidc.py`), luật liên kết Google
(`service.py:510-560`), handoff một lần gắn state, `/start` tự tạo Studio (`onboarding.py`), mô hình quyền theo khả năng
(`cloud/contracts.py` `Cap`/`ROLE_CAPS`/`can_assign_role`), sổ vai trò trong hub (`cloud/cell/roles.py`), điều phối viên làm thay người
(`manager/cloud_roles.py`), ghép nối chat cá nhân (`cloud/cell/chat_links.py`), bộ nhận diện (`docs/dev-notes/brand.md`). **Port mã + test,
không lấy cell Docker/billing.**

## 2. Kiến trúc

```
                 ┌──────────────── HỆ "tt" (trungtamdhs.com) ────────────────┐   ┌──── HỆ "cc" (cchchn.com) — y hệt, tách rời ────┐
 trình duyệt ──► tunnel cfharness-tt                                          │   │ tunnel cfharness-cc                             │
                 ├─ hub.trungtamdhs.com  → Portal-tt (_cfh_ptt, 127.0.0.1:8702)│   │ ├─ hub.cchchn.com → Portal-cc (_cfh_pcc, :8703) │
                 │      portal.db (riêng) · khoá ký handoff (riêng) · Google   │   │ │    portal.db · khoá · Google client · SMTP    │
                 │      client · SMTP                                          │   │ │                                               │
                 └─ *.trungtamdhs.com → router → st-<ID> → hub web của Studio │   │ └─ *.<suffix cc> → router → hub web của Studio  │
                 └───────────────────────────────┬────────────────────────────┘   └──────────────────┬──────────────────────────────┘
                                                 │ Unix socket, op realm.* chỉ trên hub CỦA HỆ MÌNH    │
                                                 └──────────────► admind (root, dùng chung) ◄──────────┘
                                                      tạo user macOS, LaunchDaemon, cổng, cập nhật, ESTOP (không DNS/ingress cho Studio)
```

### 2.1 "Hệ" (realm) — đơn vị độc lập
- Cấu hình hệ: `/etc/cfharness/realms/<realm>.yml` (root 0644): `id` (`tt`/`cc`), `zone`, `portal_host`, `display_name`, nhận diện
  (logo/màu), `tunnel_id`, `port_range`, `os_user_prefix`, giới hạn (§5.4).
- Mỗi hệ có: user dịch vụ riêng (`_cfh_ptt`, `_cfh_pcc`), thư mục dữ liệu riêng `/var/db/cfharness-portal/<realm>/` (0700, chủ = user
  dịch vụ của hệ: `portal.db`, `vault/` gồm khoá ký handoff Ed25519, Google client secret, SMTP), LaunchDaemon riêng, **tunnel Cloudflare
  riêng** (`cfharness-tt`, `cfharness-cc` — tách khỏi tunnel `cfharness` chung hiện nay), dải cổng riêng, nhóm macOS riêng
  (`cfh-realm-tt`) cho user Studio.
- Không có bảng/khoá/cookie nào dùng chung giữa hai hệ. Token handoff của hệ A không mở được Studio hệ B (khoá công khai khác, `aud` khác).
- Phần dùng chung: mã nguồn (một repo, một bản cài `/opt/cfharness`), admind (người thực thi thao tác máy). admind ghi `hubs.realm` trong
  `sac.db` và CHỈ nhận op `realm.*` từ user dịch vụ của đúng hệ, trên hub của đúng hệ. Tách hệ sang máy khác = chép
  `/var/db/cfharness-portal/<realm>/` + HUB_HOME các Studio + cấu hình hệ; không phải gỡ gì ra khỏi CSDL hệ kia.

### 2.2 Portal (mỗi hệ một tiến trình)
- Web mỏng, loopback. **Portal là writer DUY NHẤT của `portal.db` của hệ mình**; thao tác máy (tạo user, LaunchDaemon, DNS, khởi động lại,
  huỷ phiên hub) gửi admind.
- Trang: `/` đăng nhập · `/start` sau đăng nhập · `/s/<studio_id>` vào Studio · `/studios` (Studio của tôi + Studio được mời) · `/invites/<id>` ·
  `/account` (hồ sơ, đổi mật khẩu, phiên, đăng xuất mọi nơi) · `/admin/*` (quản trị hệ: cấp tài khoản, danh sách Studio, khoá/mở, chặn email).
- Cookie `__Host-cfh_<realm>` Secure/HttpOnly/SameSite=Lax, CSRF HMAC + Origin + Sec-Fetch-Site, CSP `'self'` không inline, rate limit
  theo IP + theo tài khoản (lưu trong `portal.db` để sống qua khởi động lại).

## 3. Đăng nhập

### 3.1 Google OAuth (tự đăng ký)
- Mỗi hệ một OAuth client Google riêng (redirect `https://hub.<zone>/auth/google/callback`). Code flow + PKCE S256, `state` (DB + cookie),
  `nonce`, chỉ RS256, bắt buộc `email_verified` — port `oidc.py`. Ứng dụng OAuth của Google ở chế độ "External/In production" với scope
  `openid email profile` không phải thẩm định và không giới hạn người dùng.
- Liên kết: `sub` đã biết → đăng nhập; `sub` mới + email trùng tài khoản chưa có Google → liên kết; email trùng tài khoản đã gắn `sub` khác
  → từ chối (port `service.py:510-560`). Lần đầu: tạo tài khoản + đồng ý điều khoản sử dụng.
- Chống lạm dụng: Cloudflare Turnstile (miễn phí) trên nút tạo Studio; trần đăng ký/IP/ngày; danh sách chặn email/tên miền (quản trị hệ).

### 3.2 Tài khoản + mật khẩu (do quản trị cấp)
- Không có tự đăng ký bằng mật khẩu. Quản trị hệ tạo tài khoản (`/admin/accounts/new`: tên đăng nhập, họ tên, email tuỳ chọn, có tạo sẵn
  Studio không) → mật khẩu tạm sinh ngẫu nhiên, **hiện một lần** cho quản trị và/hoặc gửi email (nếu có SMTP) → lần đầu đăng nhập bắt buộc
  đổi mật khẩu.
- Băm scrypt (port `controlplane/security.py`), khoá tạm sau N lần sai (theo tài khoản + IP), đặt lại mật khẩu qua email (token một lần
  sha256, 30 phút) hoặc quản trị đặt lại. Tài khoản có email đã xác minh có thể liên kết Google về sau.
- TOTP tuỳ chọn cho tài khoản mật khẩu (giai đoạn sau; quản trị hệ có thể bắt buộc).

### 3.3 SMTP miễn phí
- Đề xuất **Gmail/Google Workspace SMTP + mật khẩu ứng dụng** (miễn phí; ~500 thư/ngày với gmail.com, ~2.000 với Workspace) — đủ cho
  thư thông tin đăng nhập/lời mời/đặt lại mật khẩu. Dự phòng: Brevo (300 thư/ngày miễn phí). Thông tin SMTP trong vault của hệ.
- Không có SMTP → hệ vẫn chạy: quản trị nhận mật khẩu tạm/lời mời dạng link để tự gửi; nút "Quên mật khẩu" ẩn.
- Thư chỉ mang chữ cố định + link về đúng `portal_host`; không bao giờ chứa nội dung agent.

## 4. Vào Studio — handoff

1. `/s/<slug>`: portal kiểm tài khoản là thành viên Studio (vai trò hiện tại), Studio `ready`, không bị khoá.
2. Portal ký token Ed25519 `{iss: realm, aud: hub_id, sub: account_id, name, email, role, roster_seq, jti, iat, exp ≤ 60 s}`.
3. Trình duyệt POST (form tự gửi — không để token trong URL/lịch sử/Referer) tới `https://st-<ID>.<studio_suffix>/login/portal` (PR5: địa chỉ tính từ Studio ID).
4. Hub kiểm chữ ký bằng `web.portal.pubkey` (do admind đặt lúc tạo Studio; nhánh `web` ∈ `SECURITY_KEYS`), `iss`, `aud`, hạn, `jti`
   (RAM + `hub_state` để sống qua khởi động lại) → phiên hub như `_login_ok` hiện tại (cookie + `k` + CSRF) + `account_id/role` trong phiên.
5. Hub ở `web.login_mode: portal`: host public không còn TOTP/`/enroll`/thiết bị tin cậy; chưa đăng nhập → về `https://hub.<zone>/s/<studio_id>?next=…`;
   `/logout` xoá phiên hub rồi về portal (portal có "Đăng xuất mọi nơi" = huỷ phiên portal + phiên hub của mình qua admind).
6. Giữ: `cfharness.localhost` + link một lần CLI (quản trị/khẩn cấp; phiên này = vai trò `owner` cục bộ).

Không gom mọi Studio vào một origin bằng reverse proxy: web hub dùng đường dẫn tuyệt đối khắp nơi (`/manager`, SSE, `fetch('/api/…')`);
chọn Studio theo cookie làm tab cũ gửi thao tác ghi sang Studio khác khi người dùng đổi Studio ở tab mới. Subdomain riêng giữ cách ly
origin (cookie, localStorage `k`, CSP). Người dùng chỉ nhớ địa chỉ cổng.

## 5. Studio

### 5.1 Tạo sau đăng nhập (`/start`)
- Tài khoản chưa sở hữu Studio và không có lời mời đang chờ → màn "Tạo Studio" (tên; slug gợi ý từ email, kiểm hợp lệ + trùng + tên dành
  riêng của zone) → Turnstile → `realm.studio_create` (admind job = `user.create` hiện có: bỏ bước TOTP, user OS `<prefix><slug>`
  (vd `stt_lamlinh`), nhóm của hệ, cổng trong dải của hệ, CNAME + ingress trên tunnel của hệ, đặt `web.login_mode=portal` +
  `web.portal.pubkey` + `web.public_origin`).
- Màn tiến độ (job check/apply/undo đã chạy lại được) → xong tự handoff vào Studio → wizard điều phối viên có sẵn.
- Có lời mời đang chờ → `/start` cho chọn "Vào Studio được mời" hoặc "Tạo Studio của tôi".
- Bất biến "1 tài khoản sở hữu ≤ 1 Studio": UNIQUE trên `studios.owner_account_id` (owner gốc) + kiểm khi chuyển quyền sở hữu.

- **Mọi tài khoản phải thuộc ≥ 1 Studio (A4):** Google đăng ký lần đầu → `/start` bắt buộc tạo Studio hoặc nhận lời mời, chưa xong thì chỉ thấy
  `/start` + `/account`. Admin cấp tài khoản mật khẩu → bắt buộc chọn "tạo Studio mới cho người này" hoặc "thêm vào Studio có sẵn + vai trò".
  Tài khoản bị gỡ khỏi Studio cuối cùng → về `/start` (Q12).

### 5.2 Vòng đời
Khoá (ESTOP + huỷ phiên), mở khoá, chuyển quyền sở hữu (người nhận chưa sở hữu Studio nào), xoá (sao lưu → xoá user OS — Studio không có tên miền riêng để thu hồi;
chờ 7 ngày, chủ Studio hoặc quản trị hệ) — dùng lại job `user.suspend|resume|revoke|delete` của admind.

### 5.3 Studio cũ
`realm.import_existing` (quản trị chạy một lần mỗi hệ): hub có tên miền thuộc zone của hệ → Studio (slug = sub hiện có, giữ user OS cũ),
chủ = tài khoản theo `hub_users.email` (thiếu → quản trị gán tay; chưa có tài khoản → tạo tài khoản mật khẩu do quản trị cấp hoặc chờ
người đó đăng nhập Google bằng đúng email). Hostname cũ KHÔNG chuyển sang tunnel của hệ (PR5): bật đăng nhập qua cổng chuyển hub sang `st-<ID>`, rồi `realm decommission-hostnames` dọn hostname cũ. **Không đổi zone** của Studio nào
(vanha/tienhoang/admin.cchchn.com ở lại hệ `cc`).

### 5.4 Giới hạn tài nguyên (vì mở cho mọi người trên một Mac mini)
`realm.max_studios` (trần toàn hệ), `machine.max_studios` (admind, tổng hai hệ theo RAM/CPU), Studio không hoạt động N ngày → ngủ (dừng
daemon/web, đánh thức khi handoff), trần run đồng thời theo Studio qua chính sách quản trị máy (`admin_policy`) đã có.

### 5.5 Studio ID và user macOS (Q7)
- Mọi nơi (portal, SAC, log, audit, URL quản trị) định danh bằng **Studio ID** (`st_` + 10 ký tự base32). User macOS = `s` + 10 ký tự
  thường của ID (vd `s7k2m9x4qa`), ẩn (`IsHidden`), không shell đăng nhập, không mật khẩu, home 0700 — người không bao giờ nhìn thấy.
- **Vì sao không bỏ user macOS:** đó là ranh giới bảo mật thật duy nhất giữa các Studio của người lạ trên cùng máy. Agent chạy Bash/ghi
  file; nếu mọi Studio chung một uid thì chỉ còn sandbox của `claude` ngăn Studio A đọc HUB_HOME/secret/token của Studio B, và daemon/web
  của mọi Studio chung một tiến trình-quyền — một lỗ hổng là lộ tất cả. Với đăng ký mở (Q3) thì không chấp nhận được.
- macOS chịu được hàng nghìn user cục bộ (UID 32-bit, `dscl`/`sysadminctl` tạo trong vài giây); điều cần sửa để lên số lớn:
  - **Một bản cài dùng chung** `/opt/cfharness` (root, chỉ đọc) cho mọi Studio — bỏ `uv tool install` theo từng user (~130 MB/user).
  - Tạo user **lười**: chỉ khi chủ Studio bấm tạo; thành viên không cần user macOS (1000 người dùng/ngày ≠ 1000 user macOS).
  - Studio ngủ (Q8) = bootout LaunchDaemon, không còn tiến trình; đánh thức khi handoff (màn "Đang mở Studio…" vài giây).
  - Hạn mức đĩa theo Studio (cảnh báo + chặn ghi workspace khi vượt) — máy hiện còn ~38 GB trống.

### 5.6 Sức chứa (đo trên Mac mini hiện tại: 24 GB RAM, 10 lõi, ~38 GB đĩa trống)
- Hub đang chạy: daemon + web ~150–300 MB khi hoạt động; mỗi run `claude` thêm ~200–400 MB. → khoảng **40–60 Studio hoạt động cùng
  lúc**; Studio ngủ không tốn RAM.
- **AI local là nút cổ chai:** một model 7–14B chiếm 6–14 GB RAM và Ollama phục vụ tuần tự (`runtime.ollama.max_concurrent=1`). Một
  Mac mini chỉ chạy được vài chục run/giờ cho TOÀN BỘ người dùng → hàng đợi dài khi đông. 1000 người dùng/ngày với AI local cần thêm
  máy chạy model (Ollama qua LAN — `runtime.ollama.allow_lan` đã có) hoặc chuyển sang kiến trúc nhiều máy (cell Linux như yourharness).
- Giai đoạn đầu: `realm.max_studios` + `machine.max_active_studios` + hàng đợi AI có hiển thị vị trí chờ; trang quản trị hiện tải để biết
  lúc nào cần thêm máy.

### 5.7 Việc học nền của Studio chỉ có AI local
Việc nền (`eval_judge`, `graph_extract`, `graph_mirror`, `curator`, review digest) mặc định `auto` → chạy local; khi cloud hết hạn mức
`quota_invert` còn đẩy hết sang local (nguyên nhân hub đứng sáng 06/12, `perf-audit-2026-12-06.md`). Studio không có `ai.claude`/`ai.byok`:
mặc định TẮT việc học nền (`learning.*` + `runtime.ollama.jobs.*` = skip) hoặc trần nhỏ theo Studio ngoài giờ cao điểm, `quota_invert` tắt;
bật đủ khi có addon AI cloud. Hàng đợi AI chung của máy model xếp việc người giao trước việc nền (gateway `ai-local`).

## 6. Studio nhiều người dùng + phân quyền

### 6.1 Vai trò (port `yourharness/cloud/contracts.py`)
Quyền kiểm theo **khả năng**, không theo thứ hạng: `read`, `chat`, `answer_questions`, `run_agents`, `approve_routine`,
`approve_destructive`, `manage_agents`, `manage_policy`, `manage_secrets`, `manage_ai_provider`, `manage_integrations`, `manage_members`,
`view_audit`, `estop_on`, `estop_off`, `delete_studio`.

| Vai trò | Khả năng |
|---|---|
| viewer | read |
| member | viewer + chat, answer_questions, run_agents, approve_routine, estop_on |
| admin | member + approve_destructive, manage_agents, manage_policy, manage_secrets, manage_ai_provider, manage_integrations, manage_members, view_audit, estop_off |
| owner | admin + delete_studio, chuyển quyền sở hữu |

`can_assign_role`: owner đổi mọi vai trò; admin chỉ trong {admin, member, viewer}, không chạm owner; Studio luôn ≥ 1 owner (khoá hàng).

### 6.2 Thành viên (portal)
- Mời bằng email (hoặc tên đăng nhập của tài khoản do quản trị cấp) + vai trò → thư mời (SMTP) hoặc link để tự gửi. Lời mời một lần,
  hạn 7 ngày, chỉ nhận được khi tài khoản đăng nhập có ĐÚNG email đó; người mời bị gỡ/hạ quyền → lời mời của họ hết hiệu lực.
- Trang Thành viên ở portal (`/studios/<slug>/members`) và lối tắt từ trong hub (Cài đặt → Thành viên → mở portal).

### 6.3 Áp quyền trong hub
- Nguồn vai trò: token handoff (mỗi lần vào) + **sổ thành viên** portal đẩy vào hub qua admind (`realm.members_push` → RPC hub
  `studio.members_sync`, HUMAN_ONLY, chỉ từ phiên root/admind, có `roster_seq` tăng dần). Gỡ/hạ vai trò → portal đẩy sổ mới + admind huỷ
  phiên hub của người đó NGAY (không chờ TTL như yourharness).
- Web → daemon: `_client.portal{account_id, role, roster_seq}` chỉ nhận theo token web (như `clean_client_meta`); daemon tra lại sổ
  (vai trò trong sổ thắng vai trò phiên nếu thấp hơn) rồi kiểm `METHOD_CAPS[method]` (bảng ánh xạ MỌI method RPC → khả năng; method không
  có trong bảng → `manage_policy`, fail-closed). Web ẩn/vô hiệu nút theo cùng bảng (`can()` trong template) — chỉ là UX, daemon mới chặn.
- Audit: `principal = portal:<realm>:<account_id>`, kèm vai trò; trang Audit lọc theo người.
- Điều phối viên làm thay người (port `manager/cloud_roles.py`): hội thoại gắn người tạo; run điều phối viên mang tập người + vai trò, quyền
  = GIAO các vai trò; nhịp/lịch không có người → `viewer`. Hai lớp kiểm (`ManagerOps` + `Daemon._dispatch`) giữ nguyên.
- Phê duyệt (approval): `approve_routine` cho lớp write/uncertain, `approve_destructive` cho phá huỷ/tài nguyên bảo vệ/"luôn cho phép"/grant.
  Approval của run do người A giao: người A (nếu đủ khả năng) hoặc admin+.
- Câu hỏi của agent: người giao việc trước, rồi người có `answer_questions`.
- Telegram/Slack: ghép nối CÁ NHÂN (mã gắn `account_id`, port `chat_links.py`); lệnh từ chat mang vai trò của người đó; chat do quản trị
  thêm tay = `viewer`.
- Dữ liệu riêng tư giữa thành viên: giai đoạn này mọi thành viên `read` thấy toàn Studio (agent, run, hội thoại điều phối viên). Hội thoại
  riêng tư theo người = việc sau (ghi rõ trong trang Thành viên).
- Chế độ `login_mode=local` (cài đơn lẻ không portal): giữ nguyên mô hình một người — mọi nhánh quyền chỉ chạy khi `login_mode=portal`
  (test `test_local_unaffected`).

### 6.4 Vai trò ở portal (khác vai trò Studio)
`realm_admin` (cấp tài khoản, khoá/mở tài khoản/Studio, chặn email, xem danh sách Studio — KHÔNG vào được nội dung Studio nếu không là
thành viên), `user`. Quản trị máy (SAC) độc lập với cả hai hệ.

## 6b. Trang Admin quản lý toàn hệ thống + Addon theo tài khoản

### 6b.1 Trang Admin (trang riêng của MỖI hệ — không dựa vào SAC)
- Chốt 2026-12-06: **admin là quyền cao nhất**, không có tầng super admin (SAC/four-eyes **chưa làm**, giữ nguyên code SAC hiện có, không mở rộng).
  Mỗi hệ một trang Admin riêng, tách khỏi phần người dùng, cùng tiến trình portal của hệ, ở đường dẫn `/admin` (Q11), cookie riêng,
  chỉ tài khoản `is_realm_admin` vào được. Thao tác máy (tạo/xoá user macOS, ngủ/đánh thức, ESTOP, tên miền) gửi admind (`realm.*`).
- Admin của hệ **xem được số liệu chung của máy** (RAM/swap/CPU/đĩa, hàng đợi AI) vì hai hệ dùng chung máy — chỉ số, không có dữ liệu của hệ kia.
- Admin **duyệt/xoá Studio trực tiếp** (2 bước, gõ lại tên), **tắt được ESTOP** của hệ mình. ESTOP toàn máy = admin của hệ nào cũng bật được,
  chỉ tắt được ESTOP do chính hệ mình bật (không gỡ được của hệ kia).
- Vai trò trong trang Admin: chỉ `admin` (đủ quyền). `auditor` chỉ đọc — để sau.
- Trang:

| Trang | Nội dung | Thao tác |
|---|---|---|
| Tổng quan | RAM/swap/CPU/đĩa, loop lag các hub, hàng đợi AI (đang chạy/chờ/từ chối), Studio hoạt động/ngủ/lỗi, đăng ký hôm nay, cảnh báo | ESTOP toàn máy/hệ |
| Tài khoản | Tìm theo email/tên/Studio; chi tiết: hệ, cách đăng nhập, Studio sở hữu, Studio tham gia + vai trò, addon, phiên, nhật ký | Cấp tài khoản mật khẩu, khoá/mở, đặt lại mật khẩu, huỷ phiên, gán addon, chặn email/tên miền |
| Studio | Trạng thái, chủ, số thành viên, AI đang dùng, dùng tài nguyên (run, đĩa, RAM), lần hoạt động cuối | Đánh thức/cho ngủ/khoá, chuyển chủ, xoá (2 bước), xem thành viên (không xem nội dung Studio) |
| Addon | Danh mục addon + số tài khoản đang có | Tạo/sửa addon, gán/gỡ hàng loạt, đặt hạn |
| AI | Máy model, model đã nạp, khe song song, hàng đợi theo Studio, khoá gateway | Gán tài khoản Claude, đổi model mặc định, đặt hạn mức |
| Hạ tầng | Tên miền/tunnel từng hệ, phiên bản hub, sao lưu | Cập nhật theo đợt, kiểm tên miền (op sẵn có) |
| Nhật ký & cảnh báo | Audit chuỗi băm của admind + audit từng portal, cảnh báo | Xác nhận/tắt tiếng cảnh báo |
| Cài đặt hệ | Google OAuth, SMTP, Turnstile, giới hạn, nhận diện từng hệ | 2 bước cho khoá bí mật, hiện một lần |

Bất biến: Admin không đọc nội dung Studio (hội thoại, run, file) — chỉ metadata; mọi thao tác ghi có audit chuỗi băm của hệ; thao tác nặng
(xoá Studio, gỡ addon AI cloud, đổi chủ, đặt lại mật khẩu chủ Studio) cần bước 2 — không four-eyes.

### 6b.2 Addon theo tài khoản
- Addon = quyền/hạn mức bật thêm cho MỘT tài khoản, do quản trị cấp (sau này có thể bán). Danh mục ban đầu:

| Addon | Kiểu | Mặc định | Tác dụng |
|---|---|---|---|
| `ai.claude` | gán tài khoản Claude từ kho | tắt | Studio của tài khoản dùng Claude cloud thay AI local |
| `ai.byok` | cờ | tắt | Chủ Studio tự dán khoá API của mình (Q10) |
| `ai.priority` | mức 0–3 | 0 | Ưu tiên trong hàng đợi AI local |
| `ai.runs_per_day` | số | 50 | Trần lượt AI/ngày (theo người, ở mọi Studio) |
| `studio.max_owned` | số | 1 | Được sở hữu thêm Studio (ngoại lệ của Q3) |
| `studio.members_max` | số | 5 | Số thành viên tối đa của Studio mình sở hữu |
| `studio.disk_gb` | số | 5 | Hạn mức đĩa Studio |
| `studio.no_sleep` | cờ | tắt | Studio không bị cho ngủ |
| `integrations.chat` | cờ | bật | Telegram/Slack |
| `integrations.mcp` | cờ | tắt | MCP bên thứ ba/connector |
| `tools.web` | cờ | bật | WebFetch/WebSearch cho agent |
| `tools.office` | cờ | bật | Chuyển đổi Office |

- Dữ liệu (trong `portal.db` của hệ): `addons(id, kind flag|number|level|ref, default, description)` (danh mục chung — đồng bộ từ mã, quản trị
  sửa mặc định theo hệ), `account_addons(account_id, addon_id, value, granted_by, granted_at, expires_at, note)`.
- Áp dụng: quyền hiệu lực = mặc định của hệ ⊕ cấp riêng (còn hạn). Addon **cấp Studio** (AI, hạn mức Studio, tích hợp, tool) lấy theo **chủ
  Studio**; addon **cấp người** (`ai.runs_per_day`, `ai.priority`) lấy theo người gây ra lượt chạy (thành viên). Portal đẩy vào hub qua admind
  (`realm.entitlements_push` → hub `studio.entitlements_sync`, ghi `HUB_HOME/policy/entitlements.json`, thuộc bản chuẩn toàn vẹn — agent/
  điều phối viên/chủ Studio không sửa được); hub chặn ở daemon (provider cloud bị `Blocked` khi không có `ai.claude`/`ai.byok`, tool bị loại khỏi
  `allowed_tools`, hạn mức trong `RunManager.submit`). Gỡ/hết hạn addon → đẩy lại ngay, run đang chạy chạy hết lượt.

## 7. Mô hình dữ liệu `portal.db` (mỗi hệ một file, migration chỉ THÊM)

```
accounts         id acc_…, username UNIQUE NULL, email UNIQUE NULL (chuẩn hoá), email_verified, name, kind google|password,
                 pw_hash NULL, must_change_pw, state active|locked|disabled, is_realm_admin, created_by, created_at, last_login_at
identities       account_id, kind google, subject (sub), UNIQUE(kind, subject)
sessions         sid_hash, account_id, created_at, last_seen, expires_at, ip, ua_hash, revoked_at
email_tokens     hash, account_id/email, purpose reset|invite|verify, exp, used_at
oidc_states      state_hash, verifier, nonce, next, exp
studios          id st_…, slug UNIQUE, name, owner_account_id UNIQUE, hub_ref (id hub bên admind), state provisioning|ready|sleeping|
                 locked|deleting|deleted|failed, roster_seq, created_at
memberships      studio_id, account_id, role, added_by, created_at, UNIQUE(studio_id, account_id)
invitations      id, studio_id, email|username, role, invited_by, token_hash, exp, accepted_at, revoked_at
login_attempts   key (ip|account), window, count, locked_until
blocklist        kind email|domain, value
audit            chuỗi băm như admind/audit.py (đăng nhập, cấp tài khoản, mời, đổi vai trò, tạo/xoá Studio, handoff)
```
`sac.db` (admind) chỉ thêm cột `hubs.realm` + `hub_users.realm`.

## 8. Gỡ bỏ / giữ

| Gỡ (khi `login_mode=portal`) | Thay bằng |
|---|---|
| TOTP người dùng trên host public, `/enroll`, bước TOTP trong `user.create`/`setup-hub-user.sh`, `user.totp_link` | Google / tài khoản cấp sẵn ở portal |
| Thiết bị tin cậy hub, `LoginLimiter` public của hub | Phiên portal + rate limit portal |
| Tunnel `cfharness` chung 2 zone | Tunnel riêng mỗi hệ |
| Gửi link enroll tay | Thư mời/thông tin đăng nhập qua SMTP hoặc link tự gửi |

Giữ: link một lần CLI + `cfharness.localhost`; SAC (TOTP quản trị máy); `web/totp.py` cho hub cài đơn lẻ; MCP HTTP KHÔNG BAO GIỜ public;
sandbox chặn TCP localhost (agent không tới portal/admind/hub web); `setup-hub-user.sh` làm đường dự phòng (thêm tham số `--realm`).

## 9. UI/UX

Bộ thiết kế ở `design/studio-portal/` (agent thiết kế lập, chưa phải code sản phẩm):
- `00-design-system.md` + `tokens.css` + `components.html` — chuẩn chung (token, thành phần, trạng thái, khả năng tiếp cận, quy tắc chữ tiếng
  Việt) dùng cho portal, trang Thành viên trong hub, quản trị hệ; nhận diện riêng mỗi hệ chỉ qua token (logo, màu nhấn, tên).
- `10-auth/` — màn đăng nhập, Google, mật khẩu, đổi mật khẩu lần đầu, quên mật khẩu, lỗi/khoá, `/start`, tạo Studio + tiến độ.
- `20-members/` — Studio của tôi/được mời, mời thành viên, đổi vai trò, nhận lời mời, chỉ báo vai trò + nút bị khoá trong hub, quản trị hệ cấp tài khoản.

## 10. Quy mô (Q9 — theo đề xuất)

Theo giai đoạn: (1) một Mac mini, trần Studio hoạt động + hàng đợi AI có ưu tiên (gateway `ai-local`), Studio ngủ; (2) thêm máy chạy model
qua LAN sau gateway (cân tải nhiều máy); (3) khi vượt sức một máy hub → kiến trúc nhiều máy (cell như yourharness) — lập kế hoạch riêng khi
số đo ở trang Admin cho thấy cần.

## 11. Lộ trình PR

| PR | Nội dung | Test chính |
|---|---|---|
| S1 | Realm: cấu hình hệ, user dịch vụ + LaunchDaemon portal, `portal.db` + migration, vault hệ, admind `hubs.realm` + op `realm.*` (chỉ nhận user dịch vụ đúng hệ, chỉ hub đúng hệ), tunnel riêng mỗi hệ | `test_realm_admind.py` (FakeRunner; ca đỏ: hệ A gọi op trên hub hệ B) |
| S2 | Hub: `web.login_mode=portal`, `/login/portal` (chữ ký, iss, aud, hạn, jti), chuyển hướng login/logout, tắt TOTP/thiết bị ở chế độ portal | `test_web_portal_login.py` (token giả/hết hạn/sai aud/sai hệ/dùng lại/Host lạ) |
| S3 | Landing tĩnh ở tên gốc (`trungtamdhs.com`, `cchchn.com`: giới thiệu + nút Đăng nhập → `hub.<zone>`) + Portal: Google OIDC, tài khoản mật khẩu + đổi mật khẩu lần đầu + đặt lại, SMTP (fake trong test), phiên, rate limit, audit | `test_portal_auth.py` |
| S4 | `/start` + tạo Studio (job: user macOS theo Studio ID, bản cài dùng chung `/opt/cfharness`, AI local mặc định) + tiến độ + handoff + Turnstile + trần/hàng đợi + ngủ/đánh thức + trang quản trị hệ (cấp tài khoản, khoá, chặn, tải máy) | `test_portal_studio.py` |
| S5 | Thành viên: mời/nhận/đổi vai trò/gỡ ở portal, `realm.members_push` + `studio.members_sync`, huỷ phiên ngay | `test_portal_members.py` |
| S6 | Quyền trong hub: `METHOD_CAPS` (mọi method), cổng daemon + web, điều phối viên làm thay người, approval/câu hỏi theo vai trò, chat cá nhân, audit theo người | `test_studio_roles.py` (test quét: mọi method RPC có trong `METHOD_CAPS`), `test_local_unaffected.py` |
| S0 (trước hết) | Sửa hiệu năng F1–F6 (`docs/dev-notes/perf-audit-2026-12-06.md`) — Studio mở cho nhiều người thì daemon không được đứng | test quét DB trên loop, bench |
| S6b | Admin Console (nâng SAC: bộ lọc hệ, API quản trị portal qua socket, các trang §6b.1) + Addon (danh mục, cấp/gỡ, đẩy vào hub, hub chặn ở daemon) | `test_admin_console.py`, `test_addons.py` (ca đỏ: thiếu `ai.claude` mà chạy cloud, hết hạn, chủ Studio sửa entitlements.json) |
| S7 | Chuyển hub cũ (`realm.import_existing`, chuyển tunnel), cập nhật `setup-hub-user.sh --realm`, tài liệu người dùng, CHANGELOG, AGENTS.md | nghiệm thu trên Mac mini |

Bất biến mới (đưa vào AGENTS.md khi làm): hai hệ không chia sẻ CSDL/khoá/cookie/tunnel; portal là writer duy nhất `portal.db` của hệ
mình; khoá ký handoff chỉ ở vault của hệ; token ≤ 60 s, một lần, `iss`+`aud` đúng; hub ở chế độ portal không còn đường đăng nhập public
nào khác; quyền kiểm ở DAEMON theo `METHOD_CAPS` (fail-closed); op `realm.*` của admind chỉ trên hub cùng hệ; `cfharness portal|realm|admind`
forbidden với agent (classifier) + sandbox denyRead `/var/db/cfharness-portal`, `/etc/cfharness/realms`.
