# 10-auth — luồng đăng nhập, vào Studio, tạo Studio

Mockup tĩnh cho §3 (đăng nhập), §4 (handoff), §5.1/§5.4/§5.6 (tạo Studio, ngủ, sức chứa) của `docs/dev-notes/plan-studio-portal.md`.
Chuẩn: `../00-design-system.md`. Mở `index.html` từ ổ đĩa. Mỗi tệp = một màn; trạng thái phụ xếp dưới, ngăn bằng `.p-variant`
(chỉ để trình bày — trong sản phẩm mỗi trạng thái là một trang/một phần tử riêng, chỉ MỘT `h1`).

Hai hệ dùng xen kẽ: `tt` (Trung tâm DHS, hub.trungtamdhs.com) ở 01, 03, 05, 07, 08b, 10, 12; `cc` (CCHC Hà Nội, hub.cchchn.com) ở 02, 04,
06, 08, 09, 11. Tối: **03** (tt), **08b** (tt), **09** (cc); các màn còn lại theo hệ điều hành (sáng khi xem mặc định).

## 1. Sơ đồ luồng

```mermaid
flowchart TD
  A([Mở hub.zone]) --> L[01 Đăng nhập]
  L -->|Google| G{Google trả về}
  L -->|Tên đăng nhập + mật khẩu| P{Kiểm mật khẩu}
  L -->|Quên mật khẩu?| F[04 Quên mật khẩu]
  F --> FS[04 Đã gửi - câu chung]
  FS -.thư.-> R[05 Đặt lại mật khẩu]
  R -->|xong| L
  R -->|link hết hạn/đã dùng| F

  G -->|huỷ / lỗi| E1[02-E Chưa đăng nhập Google xong] --> L
  G -->|email bị chặn| E4[02-D Email chưa dùng được] --> L
  G -->|sub lệch: email đã gắn Google khác| E3[02-C Google chưa dùng được ở đây]
  G -->|sub đã biết / email khớp tài khoản chưa có Google → liên kết / tài khoản mới| S
  P -->|sai, còn lượt| E2[02-A Sai - còn N lần] --> L
  P -->|sai lần thứ N| LK[02-B Tạm khoá 15 phút] --> F
  P -->|đúng, tài khoản bị khoá| E5[02-F Tài khoản bị khoá]
  P -->|đúng, mật khẩu tạm| FP[03 Đặt mật khẩu mới] --> S
  P -->|đúng| S

  S{Sau đăng nhập: /start}
  S -->|có ?next= tới Studio| H
  S -->|sở hữu Studio| H[09-A Đang mở Studio]
  S -->|chỉ là thành viên 1 Studio| H
  S -->|có lời mời chờ| C[06 Chọn: Studio được mời / Tạo Studio]
  S -->|không Studio, không lời mời| CR[07 Tạo Studio]
  S -->|là thành viên nhiều Studio| ST[/studios - bộ 20-members/]
  ST --> H
  C -->|chọn lời mời| H
  C -->|lời mời hết hạn| C6B[06-B Lời mời không còn hiệu lực] --> C
  C -->|Tạo Studio của tôi| CR

  CR -->|hệ hết chỗ| FULL[10 Hệ đang đủ chỗ]
  FULL -->|Thử lại| CR
  FULL -->|Báo tôi khi có chỗ| FULLB[10-B Đã ghi nhận]
  CR -->|lỗi ô / chưa xác minh / chưa đồng ý| CR
  CR -->|Tạo Studio| Q[08-0 Đang chờ tới lượt]
  Q --> PV[08 Đang tạo - 6 bước]
  PV -->|xong| DONE[08 Studio đã sẵn sàng] --> H
  PV -->|lỗi bước| FAIL[08b Chưa tạo xong]
  FAIL -->|Thử lại - làm tiếp từ bước lỗi| PV
  FAIL -->|Huỷ tạo Studio - xác nhận 1 bước| CR
  FAIL -->|3 lượt vẫn lỗi| FAILC[08b-C Cần quản trị hệ]

  H -->|Studio đang ngủ| W[09-B Đang đánh thức]
  W -->|> 60 giây| WS[09-C Lâu hơn thường lệ]
  W -->|máy chủ đủ chỗ hoạt động| QW[10-C Hàng chờ mở Studio] --> W
  W --> IN
  H -->|bị khoá / bị gỡ| X[09-D Chưa vào được]
  H -->|POST token ≤ 60 s| IN([Trong Studio: slug.zone])
  IN -->|AI dùng chung bận| QA[09-E banner: thứ N trong hàng]

  IN -.Tài khoản.-> ACC[11 Tài khoản]
  ACC -->|Đăng xuất mọi nơi| OUT[12-B Đã đăng xuất 3 thiết bị]
  IN -->|Đăng xuất| OUT0[12 Đã đăng xuất]
  OUT0 --> L
```

## 2. Màn và trạng thái

| Màn | Trạng thái trong tệp | Ghi chú hành vi |
|---|---|---|
| 01 Đăng nhập | A mặc định · B đến từ link mời · C đang mở Google | Nút Google trên (đa số có Gmail), mật khẩu dưới. Không có tự đăng ký bằng mật khẩu. Hệ chưa cấu hình gửi thư → ẩn "Quên mật khẩu?". Có `?invite=` → alert nêu Studio + người mời + email phải dùng. Tên miền ở đầu thẻ và chân trang để người tự kiểm |
| 02 Lỗi | A sai, còn N lần · B tạm khoá · C Google lệch `sub` · D email/tên miền bị chặn · E huỷ Google · F tài khoản bị khoá | A: CÙNG một câu cho "không có tài khoản" và "sai mật khẩu"; focus vào alert, giữ tên đăng nhập, xoá mật khẩu. B: khoá theo tài khoản + IP, nêu GIỜ mở lại (không đếm ngược giây), chỉ đường khác (đặt lại, Google, quản trị). F chỉ hiện sau khi xác thực đúng (không lộ tồn tại). C nêu email vì đó là email Google của chính người dùng đã xác minh |
| 03 Đổi mật khẩu lần đầu | A lỗi (tóm tắt 2 lỗi) · B đạt hết, đang lưu | Không hỏi lại mật khẩu tạm (vừa xác thực). Banner trạng thái tài khoản. Mọi URL khác của cổng/Studio chuyển về đây cho đến khi đổi. Có ô `username` ẩn cho trình quản lý mật khẩu. Email khôi phục tuỳ chọn → thư xác minh |
| 04 Quên mật khẩu | A nhập email · B đã gửi (câu chung) · C hệ chưa gửi được thư · D email sai dạng | B không bao giờ xác nhận email có tồn tại. "Gửi lại" khoá 60 s, ≤ 5 thư/giờ |
| 05 Đặt lại | A nhập · B xong · C link hết hạn/đã dùng · D đang đăng nhập tài khoản khác | Token một lần 30 phút. Xong → huỷ mọi phiên khác (cổng + Studio qua admind) + thư báo. Link luôn về đúng `hub.<zone>` của hệ đã gửi |
| 06 Bắt đầu | A có 2 lời mời · B lời mời hết hạn khi bấm · C đã sở hữu Studio + lời mời mới | Bấm thẻ lời mời = nhận + vào (09). Lời mời Studio đang ngủ nói trước "mất khoảng nửa phút". Không có thẻ "Tạo" khi đã sở hữu Studio |
| 07 Tạo Studio | A hợp lệ · 6 trạng thái ô địa chỉ (đang kiểm, đã dùng + gợi ý, ký tự lạ, quá ngắn, tên dành riêng, gạch ngang sai) · gửi còn lỗi · đã sở hữu Studio | Địa chỉ tự sinh từ tên (bỏ dấu: "Phòng Kế hoạch" → `phong-ke-hoach`); người sửa tay thì thôi tự sinh. Kiểm khi rời ô + 400 ms sau khi ngừng gõ; server kiểm lại khi gửi. Kỳ vọng AI dùng chung nói TRƯỚC khi tạo. Turnstile chỉ ở nút này. "Để sau" → về /start |
| 08 Đang tạo | 0 xếp hàng · A bước 3/6 · cuối xong | Bước có tên người hiểu (không "LaunchDaemon", "CNAME"). Thời gian ước lượng làm tròn phút. Có thể đóng trang; thư báo tuỳ chọn. Xong → tự handoff sau 2 s, vẫn có nút |
| 08b Lỗi tạo | A lỗi bước 4, thử lại được · B xác nhận huỷ · C cần quản trị | Thử lại = chạy tiếp job (check/apply/undo của admind chạy lại được). Mã Studio + mã lỗi ngắn; "Báo quản trị" gửi kèm. Huỷ = 1 bước (chưa có dữ liệu), trả địa chỉ. Sau 3 lượt: nút Thử lại khoá có lý do |
| 09 Mở Studio | A handoff · B đánh thức · C > 60 s · D bị khoá/bị gỡ · E AI xếp hàng (trong Studio) | A: form POST tự gửi bằng tệp JS `'self'`, token không ở URL; luôn nêu Studio + vai trò + email đang dùng. B: nói rõ dữ liệu còn nguyên. E là banner trong hub, đặt ở đây để đủ bộ kỳ vọng AI |
| 10 Đủ chỗ | A không tạo được Studio · B đã ghi nhận · C hàng chờ mở Studio (đủ chỗ hoạt động) · D tài khoản không có email | A khi `realm.max_studios`/`machine.max_studios` đầy (Turnstile chưa tốn). C khi `machine.max_active_studios` đầy: vị trí trong hàng, đóng trang = rời hàng |
| 11 Tài khoản | mặc định + toast đăng xuất 1 phiên · Google: chỉ Google (khoá gỡ có lý do), chưa liên kết · xác nhận "Đăng xuất mọi nơi" | Phiên của thiết bị này không có nút Đăng xuất riêng (dùng "Đăng xuất"). Đổi mật khẩu có tuỳ chọn đăng xuất nơi khác (mặc định bật). Tài khoản Google-only không có thẻ Đổi mật khẩu |
| 12 Đã đăng xuất | A thường · B mọi nơi · C hết phiên · D bị đăng xuất vì đổi mật khẩu | C giữ `next` để quay về đúng trang. Nhắc máy dùng chung + phiên Google vẫn còn |

### Trường hợp biên không có màn riêng
- **Đã đăng nhập mà mở `/`** → /start (đi tiếp như sơ đồ), không hiện lại form.
- **Đăng nhập Google lần đầu, email trùng tài khoản mật khẩu CHƯA có Google** → tự liên kết (Google đã xác minh email) + toast ở màn kế "Đã liên kết Google với tài khoản tran.binh".
- **Google `email_verified=false`** → dùng câu 02-D biến thể: "Email Google này chưa được xác minh. Xác minh ở Google rồi thử lại."
- **Trần đăng ký/IP/ngày** → câu 10-A (không nói "IP của bạn bị giới hạn").
- **Mở link Studio cũ (`<slug>.<zone>`) khi chưa đăng nhập** → về `hub.<zone>/s/<slug>?next=…` → 01 → 09.
- **Handoff thất bại (token hết hạn > 60 s, `jti` đã dùng, đồng hồ lệch)** → hub trả về portal `/s/<slug>` để ký lại một lần; lần hai vẫn lỗi → 09-D với câu "Chưa vào được Studio. Thử lại; nếu vẫn lỗi, báo quản trị kèm mã HO-xxx".
- **Đang ở /start mà quản trị tạo sẵn Studio cho tài khoản** → coi như "sở hữu Studio" → 09.
- **Cookie bị chặn** → 01 hiện alert warn "Trình duyệt đang chặn cookie nên không giữ được đăng nhập. Cho phép cookie cho hub.<zone>."
- **Hai tab cùng tạo Studio** → tab thứ hai nhận 07 "đã sở hữu Studio" (UNIQUE ở DB).

## 3. Bảng chữ chính

| Khoá | Chữ |
|---|---|
| `login.title` | Đăng nhập {Tên hệ} |
| `login.google` | Đăng nhập bằng Google (từ thư mời: Tiếp tục với Google) |
| `login.google_hint` | Ai có Gmail cũng dùng được. Lần đầu sẽ tạo tài khoản mới cho bạn. |
| `login.or` | hoặc tài khoản do quản trị cấp |
| `login.forgot` | Quên mật khẩu? |
| `login.no_account` | Chưa có tài khoản và không dùng Gmail? Nhờ quản trị của đơn vị cấp tài khoản cho bạn. |
| `login.consent` | Khi đăng nhập, bạn đồng ý với Điều khoản sử dụng và Chính sách quyền riêng tư của {Tên hệ}. |
| `err.bad_credentials` | Tên đăng nhập hoặc mật khẩu chưa đúng. Còn {n} lần thử trước khi tạm khoá 15 phút. |
| `err.locked` | Thử lại sau 15 phút, lúc {HH:mm} |
| `err.google_sub` | Email {email} đã liên kết với một tài khoản Google khác trong {Tên hệ}. Để giữ an toàn, chúng tôi không tự đổi liên kết. |
| `err.blocked` | {Tên hệ} không nhận đăng ký mới bằng {email}. |
| `err.google_cancel` | Chưa đăng nhập bằng Google xong. Bạn có thể thử lại — chưa có gì thay đổi. |
| `err.account_locked` | Quản trị hệ đã tạm khoá tài khoản này. Liên hệ quản trị hệ để biết thêm. |
| `pw.first.title` | Đặt mật khẩu mới |
| `pw.rules` | Ít nhất 12 ký tự · Khác mật khẩu tạm/cũ · Không chứa tên đăng nhập · Không nằm trong danh sách mật khẩu hay bị đoán |
| `pw.mismatch` | Hai mật khẩu chưa khớp. Gõ lại ô này. |
| `forgot.sent` | Nếu {email} có trong {Tên hệ}, chúng tôi đã gửi link đặt lại mật khẩu. Link hết hạn sau 30 phút. |
| `forgot.no_smtp` | {Tên hệ} hiện chưa gửi được thư tự động. Quản trị hệ có thể đặt mật khẩu tạm cho bạn. |
| `reset.expired` | Link đặt lại mật khẩu chỉ dùng được một lần, trong 30 phút. Mật khẩu hiện tại của bạn chưa thay đổi. |
| `start.greet` | Chào {Tên}, bắt đầu từ đâu? |
| `start.create_card` | Tạo Studio của tôi |
| `create.addr_ok` | Dùng được: https://{slug}.{zone} |
| `create.addr_taken` | Địa chỉ này đã có Studio khác dùng. Chọn một gợi ý hoặc thêm chữ: |
| `create.addr_chars` | Chỉ dùng chữ thường không dấu, số và dấu gạch ngang. Gợi ý: {gợi ý} |
| `create.addr_reserved` | "{slug}" là tên dành riêng của {Tên hệ}. Chọn tên khác. |
| `create.ai_note` | Studio dùng sẵn AI chạy trên máy chủ chung của {Tên hệ} — không tốn phí, dữ liệu không ra khỏi máy chủ. Khi nhiều người cùng dùng, việc của bạn có thể chờ vài phút; Studio sẽ cho biết bạn đang ở vị trí nào. |
| `prov.steps` | Giữ địa chỉ Studio · Chuẩn bị không gian riêng · Cài Studio · Mở địa chỉ trên Internet · Kết nối AI dùng chung · Kiểm tra lần cuối |
| `prov.can_close` | Bạn có thể đóng trang này. Lần sau đăng nhập, Studio sẽ tự mở khi đã xong. |
| `prov.fail` | Hệ đã tự thử lại {n} lần nhưng chưa được. Phần đã làm được giữ nguyên — "Thử lại" sẽ làm tiếp từ bước này. |
| `open.title` / `open.who` | Đang mở Studio… / Bằng tài khoản {email} |
| `wake.title` / `wake.body` | Đang đánh thức Studio… / Studio tự ngủ sau 7 ngày không ai dùng để nhường tài nguyên. Mọi việc, tệp và cài đặt vẫn còn nguyên. |
| `ai.queue` | AI dùng chung đang bận: việc của bạn đứng thứ {n} trong hàng, khoảng {m} phút nữa tới lượt. |
| `full.title` / `full.body` | Hệ đang đủ chỗ / {Tên hệ} chạy trên một máy chủ chung và hiện đã đủ số Studio có thể phục vụ tốt. Tài khoản của bạn vẫn được giữ. |
| `full.notify` | Báo cho tôi khi có chỗ |
| `acct.signout_all` | Đăng xuất mọi nơi — Thoát tài khoản trên mọi thiết bị, kể cả các Studio đang mở và thiết bị này. Việc đang chạy trong Studio không bị dừng. |
| `out.title` | Bạn đã đăng xuất |

Ngày `dd/mm/yyyy`, giờ 24 h; tương đối ("hôm qua") luôn kèm `<time datetime>` + `title` ngày đầy đủ.

## 4. Khả năng tiếp cận

- Mọi trang: `lang="vi"`, `.p-skip` tới `#main`, `<title>` = "Màn · Studio · Tên hệ", MỘT `h1` trong sản phẩm.
- Lỗi đăng nhập chung (02-A) là `role="alert"` đặt trước ô, nối vào cả hai ô bằng `aria-describedby`; sau khi gửi lỗi, focus vào alert (`tabindex="-1"`).
- Form ≥ 2 lỗi: `.p-errsum` nhận focus, mỗi mục là link tới đúng ô; ô lỗi `aria-invalid="true"` + `.p-error` nối `aria-describedby`.
- Điều kiện mật khẩu (`.p-pwrules`) có `aria-label`; trạng thái đạt dùng ký hiệu ✓/○ + màu (không chỉ màu). Cập nhật khi rời ô, không đọc từng phím.
- Ô địa chỉ: hậu tố `.zone` là `aria-hidden` (đã đọc trong câu `p-status` "Dùng được: https://…"); `.p-status` có `role="status"` để trình đọc màn hình nghe kết quả kiểm mà không mất focus. Gợi ý là `<button>`.
- Turnstile: widget thật có nhãn của Cloudflare; khung giữ chỗ là `role="group"` có nhãn "Xác minh". Lỗi xác minh nói cách làm tiếp.
- Tiến độ dài (08, 09-B, 10-C): `progress` có nhãn + `.p-sr role="status" aria-live="polite"` đọc câu tóm tắt khi ĐỔI BƯỚC (không đọc %). Bước hiện tại `aria-current="step"`, bước lỗi có "!" + chữ.
- Handoff (09-A): form có nút gửi thật — chạy được không JS và bằng bàn phím; `aria-busy` trên form trong lúc tự gửi.
- Hộp thoại (08b-B, 11): focus mặc định vào nút an toàn ("Giữ lại và thử tiếp", "Ở lại"), Esc đóng, trả focus về nút mở; không JS = trang riêng.
- Nút khoá có lý do (08b-C, 11): `aria-disabled="true"` + `aria-describedby` tới `.p-locked__reason`.
- Bảng phiên (11) → thẻ ở < 600 px; nút "Đăng xuất" từng hàng có `aria-label` nêu thiết bị.
- Vùng chạm ≥ 44 px: `.p-linkrow a`, `.p-suggest button` đã đặt `min-height: var(--p-tap)`.
- Hoạt ảnh (`p-status[aria-busy]`, progress, spinner) dừng khi `prefers-reduced-motion`; `forced-colors` có viền cho thành phần mới.
- Màn tối (03, 08b, 09) dùng nguyên token tối đã đo ở §5.1 chuẩn chung; thành phần mới không thêm màu nào.

## 5. Câu hỏi UX còn mở

1. **Điều khoản cho người chỉ được mời** (không tạo Studio): chấp nhận ngầm bằng câu dưới nút đăng nhập (01) đủ chưa, hay cần một bước "Đồng ý" rõ ràng lần đầu như khi tạo Studio (07)?
2. **Email khôi phục cho tài khoản mật khẩu (03)**: để tuỳ chọn hay bắt buộc khi hệ có SMTP? Bắt buộc thì giảm việc quản trị đặt lại tay.
3. **Thời hạn phiên**: 14 ngày trượt cho cổng là giả định (12-C). Phiên hub của Studio có cùng hạn không, và "Ghi nhớ thiết bị này" có cần không?
4. **Ngưỡng tạm khoá**: 5 lần / 15 phút theo tài khoản + IP (02-B) — giữ, hay tăng dần (15 → 60 phút)?
5. **Vào thẳng Studio sau đăng nhập khi là thành viên nhiều Studio**: mở Studio dùng gần nhất (nhanh) hay luôn về /studios (an toàn khỏi nhầm Studio)? Mockup chọn: sở hữu → mở Studio của mình; nhiều Studio không sở hữu → /studios.
6. **Đổi địa chỉ Studio sau khi tạo**: mockup nói "giữ cố định". Có cần cho đổi (kèm chuyển hướng địa chỉ cũ) không?
7. **Thông tin hàng chờ AI** (09-E): hiện vị trí + phút ước lượng có thể sai nhiều với model local; chỉ hiện vị trí thì an toàn hơn?
8. **"Báo tôi khi có chỗ" (10)**: có giữ địa chỉ Studio đã chọn trong N giờ khi có chỗ không? Mockup: không giữ.
9. **Huỷ tạo Studio lỗi (08b-B)**: chủ Studio tự huỷ được, hay chỉ quản trị (vì có thể là lỗi máy cần điều tra)?
10. **Gỡ liên kết Google (11)**: cho tự gỡ hay chỉ quản trị hệ, vì gỡ rồi liên kết lại bằng Google khác cùng email sẽ đụng luật "sub lệch" (02-C)?
11. **Q10 của kế hoạch** (chủ Studio dán khoá API riêng để thoát hàng chờ AI): nếu có, 07/09-E cần thêm lối "Dùng AI của tôi".

## 6. Thành phần mới (chỉ ở `10-auth/screens.css`)

| Class | Vì sao không dùng thành phần có sẵn |
|---|---|
| `.p-auth__brand`, `__logo`, `__host` | Đầu thẻ đăng nhập (logo hệ 48 px + tên miền mono). Chuẩn chung chỉ có `sheet-auth-logo` của bảng thành phần (không dùng trong sản phẩm) |
| `.p-center` | Căn giữa khối chữ của thẻ đăng nhập/màn chờ |
| `.p-linkrow` (`--end`) | Link phụ ("Quên mật khẩu?") có vùng chạm 44 px |
| `.p-affix`, `__suffix` | Ô nhập + hậu tố tên miền cho địa chỉ Studio; có trạng thái focus/`aria-invalid` qua `:focus-within`/`:has()` |
| `.p-status` (`--ok`, `[aria-busy]`) | Kết quả kiểm một ô: đang kiểm / dùng được. Lỗi vẫn là `.p-error` |
| `.p-suggest` | Gợi ý địa chỉ còn trống, mỗi gợi ý là nút 44 px |
| `.p-turnstile`, `__box`, `[data-state="ok"]` | Khung giữ chỗ widget Cloudflare Turnstile (kích thước thật 300 × 65) |
| `.p-wait`, `__who` | Bố cục màn chờ ngắn (mở/đánh thức Studio) |
| `.p-choices` | Danh sách thẻ link xếp dọc (lời mời, danh mục màn) |
| `.p-provider-ic` | Logo "G" gốc đứng một mình ở trang Tài khoản (24 px) |
| `.p-variant`, `__label` | **Chỉ mockup** — ngăn các trạng thái trong một tệp; không đưa vào sản phẩm |

Đề xuất đưa vào chuẩn chung nếu bộ 20-members cũng cần: `.p-affix`, `.p-status`, `.p-center`.
