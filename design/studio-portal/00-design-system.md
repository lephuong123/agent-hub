# Studio Portal — chuẩn thiết kế chung

Áp cho: **portal** của mỗi hệ (`hub.trungtamdhs.com`, `hub.cchchn.com`), **trang Thành viên/vai trò trong hub**, **trang quản trị hệ** (`/admin/*`).
Kế hoạch sản phẩm: `docs/dev-notes/plan-studio-portal.md` (§9). Bộ tệp:

| Tệp | Nội dung |
|---|---|
| `tokens.css` | Token `--p-*` (sáng mặc định, tối theo hệ điều hành hoặc `data-theme="dark"`) + nguyên liệu nhận diện `--realm-*` (`data-realm="tt"|"cc"`) |
| `components.css` | Thành phần `.p-*`, không cần JS |
| `components.html` | Bảng thành phần: ma trận 2 hệ × sáng/tối, toàn bộ trạng thái, khung điện thoại 360 px (`mobile-preview.html` trong iframe) |
| `sheet.css` | Chỉ để trình bày bảng thành phần — KHÔNG dùng trong sản phẩm |
| `assets/google-g.svg` | Logo "G" gốc của Google (không sửa) · `assets/realm-tt.svg`, `realm-cc.svg` = logo TẠM của hai hệ (thay bằng logo thật qua cấu hình hệ) |

Thứ tự nạp: `tokens.css` → `components.css` → CSS riêng của trang. Mở `components.html` trực tiếp từ ổ đĩa là xem được.

---

## 1. Nguyên tắc

1. **Một sản phẩm, hai nhà.** Portal dùng nguyên nền kem ấm, chữ nâu-xám, tiêu đề serif, nút viên thuốc của hub web — người dùng bước từ portal vào Studio không thấy "đổi app". Khác biệt giữa hai hệ CHỈ ở `--realm-*`, logo và tên hiển thị.
2. **Luôn biết mình đang ở đâu, là ai.** Mọi màn đã đăng nhập có thanh ngữ cảnh: hệ · Studio · vai trò của tôi · tài khoản đang đăng nhập. Không bao giờ ẩn vai trò, kể cả trên điện thoại.
3. **Điện thoại trước.** Thiết kế ở 360 px rồi mở rộng. Một cột, nút chính dễ với ngón cái, vùng chạm ≥ 44 px, ô nhập 16 px (iOS không tự phóng to).
4. **Nói như đồng nghiệp, không như máy.** Tiếng Việt ngắn, tự nhiên, không thuật ngữ (không "slug", "token", "OAuth", "realm" trên màn người dùng). Nói việc tiếp theo cần làm, không đổ lỗi.
5. **Quyền nhìn thấy được.** Việc vai trò không làm được thì hiện nút bị khoá KÈM LÝ DO, không giấu biến mất (trừ khi việc đó vô nghĩa với vai trò). Giao diện chỉ là UX — daemon/portal mới là nơi chặn.
6. **Phá huỷ thì chậm lại, an toàn thì nhanh.** Thao tác không lùi được = 2 bước + nói rõ hậu quả. Thao tác thường = 1 bấm + toast có thể hoàn tác nếu được.
7. **Bí mật chỉ hiện một lần.** Mật khẩu tạm, link mời: hiện một lần trong khung riêng, sau đó không xem lại được.

---

## 2. Token

### 2.1 Bảng ánh xạ sang biến của hub (`src/cfharness/web/static/app.css`)

Trung tính của portal **trùng giá trị** với hub. Khi đưa thành phần `.p-*` vào trong hub (trang Thành viên), có hai cách: nạp `tokens.css` (biến `--p-*` không đụng biến hub), hoặc bắc cầu `--p-x: var(--x)` theo bảng dưới.

| Token portal | Biến hub | Ghi chú |
|---|---|---|
| `--p-bg`, `--p-surface`, `--p-surface-2`, `--p-surface-3` | `--bg`, `--surface`, `--surface-2`, `--surface-3` | cùng giá trị |
| `--p-text`, `--p-text-2`, `--p-muted` | `--text`, `--text-2`, `--muted` | cùng |
| `--p-line`, `--p-line-2` | `--line`, `--line-2` | cùng |
| `--p-field-line` | — (hub dùng `--line-2` cho ô nhập) | MỚI: viền ô nhập đạt 3:1; đề xuất hub dùng theo |
| `--p-accent`, `--p-accent-hover`, `--p-accent-soft`, `--p-on-accent` | `--accent`, `--accent-hover`, `--accent-soft`, `--on-accent` | trong Studio thuộc hệ, hub đặt `--accent: var(--p-accent)` để mang màu hệ |
| `--p-accent-ink`, `--p-focus` | `--accent-text` | |
| `--p-ok/-soft/-line`, `--p-warn…`, `--p-info…` | `--ok…`, `--warn…`, `--info…` | portal hơi đậm hơn ở sáng (ok/warn/info/danger) để đạt ≥ 5:1 trên nền nhạt |
| `--p-danger…` | `--danger…` | |
| `--p-role-admin(-bg)` | `--ask(-soft)` | tím = Quản trị |
| `--p-r-sm/r/r-lg/r-xl` | `--r-sm/r/r-lg/r-xl` (8/12/16/22) | cùng |
| `--p-s1…s6` | `--s1…s6` | portal thêm `--p-s7` 48 px |
| `--p-sans`, `--p-serif`, `--p-mono` | `--sans`, `--serif`, `--mono` | serif bỏ "Iowan Old Style"/"Palatino" (chưa chắc đủ dấu) |
| `--p-shadow-sm/shadow/shadow-lg` | `--shadow-sm/shadow/shadow-lg` | cùng |

Cách đặt tên (học từ `yourharness/ui/static/tokens.css`): tiền tố riêng (`--p-`), cặp `x` / `x-soft` / `on-x`, bo góc theo thang, sáng/tối = cùng tên đổi giá trị, ép bằng `data-theme`.

### 2.2 Màu — sáng / tối

| Token | Sáng | Tối | Dùng cho |
|---|---|---|---|
| `--p-bg` | `#faf9f5` | `#262624` | nền trang |
| `--p-surface` | `#ffffff` | `#30302e` | thẻ, ô nhập, hộp thoại |
| `--p-surface-2` | `#f5f4ed` | `#2b2a28` | hover, nền phụ |
| `--p-surface-3` | `#efede4` | `#3a3936` | chip trung tính, thanh tiến độ trống |
| `--p-text` | `#1f1e1d` | `#f5f4ee` | chữ chính |
| `--p-text-2` | `#3d3929` | `#e3e1d8` | chữ phụ đậm |
| `--p-muted` | `#6b6a64` | `#a6a398` | gợi ý, nhãn bảng, lý do khoá |
| `--p-disabled` | `#8a887d` | `#7d7b72` | CHỈ chữ của điều khiển `:disabled` (được miễn tương phản) |
| `--p-line` / `--p-line-2` | `#e8e6dc` / `#dad7cb` | `#3d3c38` / `#4b4a45` | đường kẻ trang trí |
| `--p-field-line` | `#8c897e` | `#7d7b72` | viền ô nhập, nút secondary |
| `--p-ok` / `-soft` | `#3f6b37` / `#edf3e8` | `#8fbf7f` / `#273024` | thành công, Sẵn sàng |
| `--p-warn` / `-soft` | `#8a520e` / `#fbf1e1` | `#e0a85a` / `#352b1d` | cần chú ý, chờ |
| `--p-danger` / `-soft` | `#b03d2b` / `#fbece8` | `#e98b78` / `#3a2420` | lỗi, phá huỷ, khoá |
| `--p-info` / `-soft` | `#3a6684` / `#ebf2f6` | `#8db8d6` / `#222d35` | thông tin, Thành viên |
| `--p-accent*` | theo hệ (§7) | theo hệ | nút chính, link, focus, mục đang chọn |

Vai trò: `viewer` = trung tính (`--p-text-2` trên `--p-surface-3`), `member` = xanh thông tin, `admin` = tím (`#6d4f9a`/`#f2eef8`; tối `#bba3df`/`#2e2838`), `owner` = khối đặc đảo màu (chữ sáng trên nền `--p-text`). Vai trò **không dùng màu nhấn của hệ** và không trùng đỏ/cam/xanh lá ngữ nghĩa.

### 2.3 Chữ — font hệ thống, đủ dấu tiếng Việt, KHÔNG font CDN

```
--p-sans:  ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, "Noto Sans", sans-serif
--p-serif: ui-serif, "New York", "Noto Serif", Georgia, Cambria, "Times New Roman", serif     (chỉ tiêu đề trang h1)
--p-mono:  ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, "Liberation Mono", monospace
```
Mọi font trong chồng đều có bộ ký tự tiếng Việt (SF/New York trên Apple, Segoe UI/Cambria/Georgia trên Windows, Roboto/Noto trên Android/Linux).

| Token | px | Dùng |
|---|---|---|
| `--p-fs-2xl` | 28 | h1 trang (serif, weight 500) |
| `--p-fs-xl` | 22 | tiêu đề hộp thoại |
| `--p-fs-lg` | 18 | h2, tiêu đề thẻ |
| `--p-fs-md` | 16 | **ô nhập** (bắt buộc ≥ 16), nút Google |
| `--p-fs` | 15 | nội dung, nút |
| `--p-fs-sm` | 13.5 | gợi ý, lỗi dưới ô, phụ |
| `--p-fs-xs` | 12 | chip, nhãn cột — không dùng cho câu cần đọc |

Quy tắc dấu: `line-height` ≥ 1.3 cho tiêu đề (`--p-lh-tight`), 1.55 cho nội dung; **không `text-transform: uppercase`** (dấu chồng trên chữ hoa bị cắt, đọc khó), không letter-spacing âm quá −.015em, không cắt chữ theo chiều cao cố định (`height` + `overflow:hidden` trên dòng chữ) — dùng `min-height`.

### 2.4 Khoảng cách · bo góc · bóng · focus · chuyển động

- Khoảng cách lưới 4: `--p-s1` 4 · `s2` 8 · `s3` 12 · `s4` 16 · `s5` 24 · `s6` 32 · `s7` 48.
- Bo góc: `--p-r-sm` 8 (ô nhỏ) · `--p-r` 12 (ô nhập, alert) · `--p-r-lg` 16 (thẻ) · `--p-r-xl` 22 (hộp thoại) · `--p-r-pill` (nút, chip). Người = avatar tròn; Studio = avatar vuông bo.
- Bóng: `--p-shadow-sm` (thẻ), `--p-shadow` (hover), `--p-shadow-lg` (toast, hộp thoại, thẻ đăng nhập `--raised`).
- Focus: `outline: 2px solid var(--p-focus); outline-offset: 2px` cho MỌI phần tử tương tác (chỉ `:focus-visible`); ô nhập: viền `--p-focus` + quầng `--p-accent-soft`. Không bao giờ `outline: none` mà không thay thế.
- Chuyển động: `--p-dur-fast` 120 ms (hover), `--p-dur` 200 ms (toast, hộp thoại), `--p-dur-slow` 320 ms (thanh tiến độ); `--p-ease` cubic-bezier(.2,.8,.2,1). `prefers-reduced-motion: reduce` → các thời lượng = 0, spinner/pulse/indeterminate dừng (indeterminate thành sọc tĩnh).

---

## 3. Bố cục + điểm ngắt

| Điểm ngắt | Bề rộng | Hành vi |
|---|---|---|
| gốc | 360–599 | một cột; lề 16; nhóm nút xếp dọc, **nút chính ở trên**, rộng hết; bảng → thẻ; thanh ngữ cảnh 2 dòng (dòng 2 = Studio + vai trò), tài khoản chỉ còn avatar |
| `≥ 600` | tablet dọc | lề 24; nhóm nút ngang, nút chính bên phải; `.p-grid--2` |
| `≥ 761` + chuột | trùng điểm ngắt sidebar của hub (760) | nút/ô nhập cao 40 (mobile 44) |
| `≥ 1100` | desktop | `.p-grid--3` |

Khung: `.p-auth` (440 px, màn đăng nhập/tạo Studio), `.p-container` (960 px, trang danh sách/quản trị), đoạn văn ≤ 68ch. Tối thiểu 360 px: không được có cuộn ngang ở 360 (kiểm bằng `mobile-preview.html`).

---

## 4. Thành phần (hợp đồng class)

Quy ước: khối `p-x`, phần tử `p-x__y`, biến thể `p-x--z`. **Trạng thái = thuộc tính chuẩn**, không class `is-*`: `:disabled`, `aria-disabled="true"`, `aria-invalid="true"`, `aria-busy="true"`, `aria-current`, `aria-pressed`, `[open]`, `[hidden]`.

| Thành phần | Class | Biến thể / trạng thái |
|---|---|---|
| Trang | `.p-page` (trên `<body>`), `.p-h1/.p-h2/.p-h3`, `.p-lead`, `.p-muted`, `.p-small`, `.p-mono`, `.p-sr`, `.p-skip` | — |
| Bố cục | `.p-container`, `.p-auth`, `.p-stack(--sm)`, `.p-row(--end/--between)`, `.p-grid(--2/--3)`, `.p-actions` | `.p-actions` = hàng nút cuối form/hộp thoại; viết nút chính SAU CÙNG trong HTML |
| Thanh ngữ cảnh | `.p-ctx` › `__realm` (`__logo`, `__realm-name`), `__sep`, `__studio` (`__studio-name` + `.p-chip`), `__account` (`.p-avatar` + `__who` › `__name`, `__email`) | viền trên 3 px màu hệ |
| Nút | `.p-btn` + `--primary` · `--secondary` · `--ghost` · `--danger` · `--danger-solid`; cỡ `--sm` · `--block` · `--icon`; `__ic` | `:disabled`, `aria-disabled="true"` (khoá có lý do), `aria-busy="true"` (spinner) |
| Google | `.p-gbtn` (`__logo` = `<img src=google-g.svg alt="">`) · `--neutral` | `aria-busy`, `:disabled` |
| Phân cách | `.p-or` | — |
| Form | `.p-field` › `.p-label` (`__opt`), `.p-input` / `.p-select`, `.p-hint`, `.p-error`; `.p-input--mono`; `.p-password` › `.p-input` + `__toggle`; `.p-pwrules` (`li[data-ok]`); `.p-check` (+ `__sub`); `.p-errsum` (`__title`) | `aria-invalid`, `:disabled`, `[readonly]`, toggle `aria-pressed` |
| Thẻ | `.p-card` · `--flush` · `--raised` · `--danger` · `--link`; `__head`, `__title`, `__foot`, `__main`, `__meta`, `__chev` | `--link[aria-current="true"]` = Studio đang mở |
| Alert | `.p-alert` + `--info` · `--ok` · `--warn` · `--danger`; `__ic`, `__body`, `__title` | `role="status"` (info/ok/warn), `role="alert"` (danger) |
| Banner | `.p-banner` (mặc định warn) · `--danger` · `--info`; `__text` | dải toàn trang ngay dưới `.p-ctx` |
| Toast | `.p-toasts` (vùng `aria-live="polite"`) › `.p-toast` + `--ok` · `--warn` · `--danger`; `__text`, `__close` | chỉ `--ok` tự ẩn (6 s); lỗi ở lại đến khi đóng |
| Số | `.p-badge` · `--danger` | — |
| Trạng thái | `.p-tag` · `--ok` · `--warn` · `--danger` · `--info` · `--busy` | trạng thái Studio: Sẵn sàng/ok, Đang tạo/info+busy, Đang ngủ/mặc định, Chờ kết nối AI/warn, Đã khoá·Tạo lỗi/danger |
| Vai trò | `.p-chip` + **bắt buộc một**: `--viewer` (Người xem) · `--member` (Thành viên) · `--admin` (Quản trị) · `--owner` (Chủ Studio) · `--realm-admin` (Quản trị hệ, chỉ ở portal) | ký hiệu ◔ ● ◆ ★ ⚙ do CSS thêm |
| Avatar | `.p-avatar` · `--sm` · `--lg` · `--studio` | chữ cái đầu hoặc `<img>`; `aria-hidden` khi tên đã có cạnh bên |
| Bảng→thẻ | `table.p-table` › `td[data-label]`, `td.p-table__main`, `td.p-table__act`, `.p-table__person`; `tr[data-self="true"]` (chính tôi) | < 600 px mỗi hàng thành thẻ, `data-label` thành nhãn |
| Trống | `.p-empty` › `__art`, `__title`, `__text` + một nút | — |
| Tiến độ | `ol.p-steps` › `li.p-step` (`__title`, `__note`) · `--done` · `--failed` · `[aria-current="step"]`; `progress.p-progress` (có `value` = xác định, không `value` = không xác định), `.p-progress-meta` | — |
| Hộp thoại | `dialog.p-dialog` (showModal) hoặc `.p-dialog-stage > .p-dialog[role=dialog]` (không JS; `--page` = toàn màn); `--danger`; `__title`, `__body`; `.p-confirm__step`, `__list`, `__target` | — |
| Khoá có lý do | `.p-locked` (`--row`) › nút `aria-disabled="true" aria-describedby=<id>` + `.p-locked__reason#id` | — |
| Hiện một lần | `.p-reveal` › `__title`, `__note`, `__value` (input readonly + nút Chép); `.p-reveal__gone` | — |
| Khác | `dl.p-kv`, `nav.p-tabs` (`a[aria-current="page"]`), `.p-foot` | — |

### 4.1 Ghi chú hành vi từng thành phần

- **Nút.** Mỗi màn tối đa MỘT `--primary`. Nhãn là động từ + tân ngữ ("Mời thành viên", "Tạo Studio"), không "OK/Đồng ý/Submit". `--danger` (viền) cho bước mở xác nhận; `--danger-solid` CHỈ cho nút chốt cuối của xác nhận 2 bước. Gửi form → `aria-busy="true"` + đổi nhãn "Đang …", chặn gửi lặp.
- **Ô nhập.** Nhãn luôn ở trên, không dùng placeholder thay nhãn. Lỗi hiện dưới ô (`.p-error`, nối bằng `aria-describedby`, ô `aria-invalid="true"`); từ 2 lỗi trở lên thêm `.p-errsum` đầu form (`tabindex="-1"`, focus vào sau khi gửi, mỗi mục là link tới ô). Kiểm khi rời ô/khi gửi, không khi đang gõ. Đúng `type`/`autocomplete`/`inputmode` (`username`, `current-password`, `new-password`, `email`).
- **Mật khẩu.** Nút "Hiện/Ẩn" là `<button type="button" aria-controls aria-pressed>` nằm trong ô, có `hidden` trong template; `p-password.js` (tệp `'self'`) gỡ `hidden`, đổi `type`, `aria-pressed`, nhãn. Không JS → không có nút (vẫn dùng được). Mật khẩu mới: `.p-pwrules` liệt kê ĐIỀU KIỆN cụ thể, không thanh "mạnh/yếu".
- **Nút Google** (theo *Sign in with Google Branding Guidelines*): logo "G" 4 màu gốc, không đổi màu/không tách/không đặt trên nền màu; sáng = nền `#FFFFFF`, viền `#747775`, chữ `#1F1F1F`; tối = nền `#131314`, viền `#8E918F`, chữ `#E3E3E3`; neutral = nền `#F2F2F2` không viền. Chữ chỉ dùng câu Google cho phép: "Đăng nhập bằng Google" / "Tiếp tục với Google" (không "Login Google", không viết hoa toàn bộ). Font Roboto Medium nếu máy có, không thì font hệ thống. Cao 44 (≥ 40 Google yêu cầu), bo viên thuốc (Google cho phép "pill"). Nút Google KHÔNG mang màu hệ và đặt TRÊN phần tài khoản/mật khẩu (đa số người dùng có Gmail).
- **Thẻ link Studio.** Cả thẻ là MỘT `<a>` (không lồng nút). Thứ tự: avatar Studio · tên + chip vai trò của tôi · meta (địa chỉ, số thành viên, lần dùng cuối dd/mm/yyyy) · tag trạng thái · ›.
- **Bảng→thẻ.** Cột đầu `td.p-table__main` (người/Studio) làm tiêu đề thẻ; các ô khác bắt buộc có `data-label` = đúng chữ của `<th>`; thao tác ở `td.p-table__act`, trên mobile thành hàng nút cuối thẻ. Hàng của chính mình `data-self="true"` + "(bạn)" sau tên.
- **Tiến độ việc dài** (tạo Studio, xoá, chuyển quyền): danh sách bước có tên dễ hiểu + `progress` + thời gian ước lượng ("khoảng 1 phút nữa", không đếm giây giả); nói rõ "Bạn có thể đóng trang" nếu đúng. Bước lỗi: nói chuyện gì xảy ra, hệ đã làm gì (tự thử lại), người dùng làm gì tiếp, mã lỗi ngắn để báo quản trị. Cập nhật tiến độ bằng vùng `aria-live="polite"` cho câu trạng thái (không đọc từng % một).
- **Hộp thoại.** `<dialog>` + `showModal()` (bẫy focus, Esc đóng — trừ khi đang chạy thao tác), focus vào nút AN TOÀN ("Giữ lại …"/"Huỷ"), trả focus về nút mở khi đóng. Không JS: trang riêng `.p-dialog-stage--page` (POST/GET bình thường).
- **Xác nhận 2 bước** (xoá Studio, chuyển quyền sở hữu, gỡ Quản trị, khoá tài khoản, đặt lại mật khẩu người khác): Bước 1 = tiêu đề là câu hỏi có tên đối tượng + danh sách hậu quả cụ thể (ai mất gì, lùi được không, sau bao lâu) + nút an toàn & "Tiếp tục". Bước 2 = gõ lại tên đối tượng (`.p-confirm__target`, so khớp ở SERVER; JS chỉ bật/tắt nút) + nút `--danger-solid` có động từ cụ thể ("Xoá Studio"). Gỡ thành viên thường / thu hồi lời mời = 1 bước xác nhận (không gõ tên).
- **Khoá có lý do.** Dùng `aria-disabled="true"` (vẫn focus được, đọc được lý do), không `disabled`. Lý do nói vai trò cần có + ai làm được: "Bạn đang là Thành viên. Chỉ Quản trị hoặc Chủ Studio mới mời được người mới." Bấm vào → không làm gì (JS chặn) và server vẫn trả 403 nếu gửi lên. Ẩn hẳn chỉ khi việc đó không bao giờ dành cho người dùng thường (vd mục quản trị hệ).
- **Toast** cho kết quả thao tác vừa làm trên cùng trang; **alert** cho trạng thái của nội dung đang xem; **banner** cho trạng thái của cả Studio/tài khoản (đang ngủ, bị khoá, chưa kết nối AI, phải đổi mật khẩu).

---

## 5. Khả năng tiếp cận

### 5.1 Tương phản đã đo (WCAG 2.x, công thức độ sáng tương đối)

| Cặp | Sáng | Tối | Yêu cầu |
|---|---|---|---|
| `--p-text` / `--p-bg` | 15.80 | 13.76 | 4.5 |
| `--p-text` / `--p-surface` | 16.64 | 12.00 | 4.5 |
| `--p-muted` / `--p-surface` | 5.43 | 5.24 | 4.5 |
| `--p-muted` / `--p-surface-2` · `--p-surface-3` | 4.92 · 4.63 | — · 4.57 | 4.5 |
| `--p-field-line` / `--p-surface` (viền ô nhập) | 3.50 | 3.12 | 3.0 (1.4.11) |
| nút chính: `--p-on-accent` / `--p-accent` — mặc định (hub) | 4.60 | 5.33 | 4.5 |
| — Trung tâm DHS (`tt`) | 6.43 | 7.84 | 4.5 |
| — CCHC Hà Nội (`cc`) | 6.12 | 7.68 | 4.5 |
| `--p-accent-ink` / `--p-accent-soft` (mục chọn, chip hệ): hub · tt · cc | 4.98 · 7.03 · 6.54 | 6.20 · 8.38 · 8.06 | 4.5 |
| `--p-focus` / `--p-bg` (vòng focus): hub · tt | 5.53 · 6.11 | — · 8.77 | 3.0 |
| `--p-ok` / `--p-ok-soft` | 5.52 | 6.47 | 4.5 |
| `--p-warn` / `--p-warn-soft` | 5.70 | 6.55 | 4.5 |
| `--p-danger` / `--p-danger-soft` · / `--p-surface` | 5.15 · 5.92 | 5.80 · 5.31 | 4.5 |
| `--p-on-danger` / `--p-danger` (nút xoá đặc) | 5.92 | 6.68 | 4.5 |
| `--p-info` / `--p-info-soft` | 5.44 | 6.66 | 4.5 |
| chip viewer · member · admin · owner | 9.86 · 5.44 · 5.68 · 16.64 | 8.81 · 6.66 · 6.38 · 15.10 | 4.5 |
| Google: chữ / nền · viền / nền | 16.48 · 4.53 | 14.47 · — | 4.5 · 3.0 |

`--p-disabled` (3.23) chỉ cho điều khiển `:disabled` (WCAG miễn). Chữ lý do khoá dùng `--p-muted` (đạt).
Thêm màu mới → đo lại và thêm hàng vào bảng này; không chấp nhận < 4.5 cho chữ, < 3 cho viền/biểu tượng cần nhận biết.

### 5.2 Quy tắc

- **Không chỉ màu**: vai trò có ký hiệu + chữ; trạng thái có chấm + chữ; lỗi có biểu tượng "!" + chữ; hàng "của tôi" có chữ "(bạn)".
- **Bàn phím**: mọi thao tác làm được bằng Tab/Shift-Tab/Enter/Space/Esc; thứ tự Tab = thứ tự đọc; link "Bỏ qua tới nội dung" (`.p-skip`) đầu trang; focus luôn thấy được (§2.4).
- **Vùng chạm** ≥ 44×44 px (`--p-tap`); nút `--sm` chỉ dùng trong bảng desktop; hai vùng chạm cách nhau ≥ 8 px.
- **ARIA tối thiểu, HTML đúng trước**: `<button>` cho hành động, `<a>` cho điều hướng; `<label for>` cho mọi ô; `aria-describedby` nối gợi ý + lỗi; `role="alert"` chỉ cho lỗi chặn; `aria-current` cho Studio đang mở/tab/bước hiện tại; `<html lang="vi">`; avatar chữ cái `aria-hidden` khi tên đã hiện.
- **Tiêu đề trang** `<title>` = "<Màn> · <Studio nếu có> · <Tên hệ>" để người dùng nhiều tab và trình đọc màn hình biết đang ở đâu.
- **Thu phóng**: dùng được ở 200 % và ở 320 CSS px mà không mất nội dung; không khoá `user-scalable`.
- `prefers-reduced-motion` tôn trọng (§2.4); `forced-colors` có viền cho nút/ô/chip.

---

## 6. Chữ tiếng Việt (microcopy)

- **Giọng**: lịch sự, ngắn, ngôi "bạn". Không "Quý khách", không "Hệ thống xin thông báo". Một ý một câu.
- **Nút = động từ cụ thể**: "Đăng nhập", "Tạo Studio", "Mời thành viên", "Đổi vai trò", "Gỡ khỏi Studio", "Chép". Nút huỷ nói cái được giữ: "Giữ lại Studio" tốt hơn "Không".
- **Lỗi = chuyện gì + làm gì tiếp, không đổ lỗi**: "Email chưa đúng dạng. Ví dụ: ten@gmail.com" (không "Bạn nhập sai email"). "Tên đăng nhập hoặc mật khẩu chưa đúng. Còn 3 lần thử." Lỗi hệ thống: "Chưa gửi được thư mời. Thử lại, hoặc chép link để tự gửi." + mã lỗi ngắn. Không bao giờ hiện stack trace/mã HTTP trần.
- **Đăng nhập không lộ thông tin**: cùng một câu cho "không có tài khoản" và "sai mật khẩu"; "Quên mật khẩu" luôn trả lời "Nếu email có trong hệ, chúng tôi đã gửi link…".
- **Ngày giờ**: `dd/mm/yyyy` (06/12/2026), giờ 24h `14:05`; tương đối cho gần ("5 phút trước", "hôm qua") kèm ngày đầy đủ trong `title`/`<time datetime>`. Số: dấu chấm phân cách nghìn (1.250), thập phân phẩy.
- **Từ vựng thống nhất**: Studio (không dịch) · hệ (chỉ trong trang quản trị; người dùng thấy tên hệ, vd "CCHC Hà Nội") · Chủ Studio / Quản trị / Thành viên / Người xem · Quản trị hệ · lời mời · tài khoản · địa chỉ Studio (không "slug"/"subdomain") · đăng nhập / đăng xuất · "Đăng xuất mọi nơi".
- Không VIẾT HOA cả câu, không dấu chấm than trong lỗi, không emoji trong chữ giao diện.

---

## 7. Nhận diện theo hệ (chỉ qua token)

Hệ được nhận diện bằng đúng 3 thứ: **màu nhấn** (`--realm-*`), **logo** (`<img>` từ cấu hình hệ `/etc/cfharness/realms/<realm>.yml`), **tên hiển thị** (`display_name`, chữ trong template). Không sửa CSS thành phần theo hệ; không màu hệ trong nút Google, chip vai trò hay màu ngữ nghĩa.

```html
<html lang="vi" data-realm="tt">         <!-- data-theme="dark|light" tuỳ chọn; mặc định theo hệ điều hành -->
```
`data-realm` và `data-theme` phải nằm trên **cùng phần tử** (thường `<html>`), vì `--p-accent` được tính tại phần tử khai báo theme.

| | Trung tâm DHS (`tt`, hub.trungtamdhs.com) | CCHC Hà Nội (`cc`, hub.cchchn.com) | Mặc định (hub đơn lẻ) |
|---|---|---|---|
| Tinh thần | xanh dương sâu — tin cậy, kỹ thuật | xanh ngọc lục sẫm — dịch vụ công, cải cách (tránh đỏ vì trùng "nguy hiểm") | cam đất của hub |
| `--realm-accent` sáng / tối | `#2a5ea8` / `#86b0ec` | `#0c6e64` / `#56bfb1` | `#b85a3a` / `#d97757` |
| `--realm-accent-ink` | `#234f8e` / `#a9c7f3` | `#0a5f56` / `#84d3c7` | `#a24c2b` / `#e9a084` |
| `--realm-accent-soft` | `#e8eff9` / `#1f2a3a` | `#e3f2ef` / `#1a302d` | `#f7ebe4` / `#3d2c24` |
| `--realm-on-accent` | `#ffffff` / `#141a24` | `#ffffff` / `#0f1f1d` | `#ffffff` / `#1f1e1d` |
| `--realm-accent-hover` | `#234f8e` / `#9ec0f1` | `#0a5f56` / `#72cbbf` | `#a44f33` / `#e2876a` |
| Logo tạm | `assets/realm-tt.svg` | `assets/realm-cc.svg` | logo hub |

Thêm hệ mới: một khối `[data-realm="<id>"]` đủ 10 biến trên + đo lại 4 hàng tương phản có màu nhấn ở §5.1. Logo: SVG vuông, đọc được ở 28 px, có bản đứng được trên cả nền sáng và tối.
Trong hub của một Studio thuộc hệ: hub đặt `data-realm` lên `<html>` và bắc cầu `--accent: var(--p-accent)` để Studio mang màu hệ (logo hub giữ nguyên, tên hệ hiện ở thanh ngữ cảnh).

---

## 8. UX an toàn

1. **Luôn hiện tài khoản đang đăng nhập** (tên + email; mobile = avatar, bấm ra tên + email + "Đăng xuất") ở mọi màn đã đăng nhập, gồm cả trong hub (chân thanh bên). Màn handoff vào Studio nói "Đang vào <Studio> bằng tài khoản <email>".
2. **Luôn hiện đang ở hệ nào, Studio nào, vai trò gì** (`.p-ctx`). Đổi Studio = về portal (`/studios`), không có menu thả đổi Studio ngay trong hub (tránh tab cũ thao tác nhầm Studio).
3. **Bí mật chỉ hiện một lần** trong `.p-reveal` (mật khẩu tạm, link mời tự gửi): nói rõ "Chỉ hiện một lần", có nút Chép, không đặt vào URL, không gửi lại qua toast/email nếu người dùng không chọn; tải lại trang → `.p-reveal__gone`. Không bao giờ hiện lại khoá Google client, SMTP, khoá ký (trang quản trị chỉ hiện "Đã đặt · đổi lúc dd/mm/yyyy" + nút "Thay").
4. **Ô mật khẩu** không bao giờ điền sẵn giá trị từ server; "Hiện" chỉ đổi phía máy người dùng.
5. **Không dẫn người dùng gõ địa chỉ Studio**: luôn đi từ portal; link trong thư chỉ trỏ về đúng `hub.<zone>` của hệ (hiện tên miền ở chân thư/chân trang để người dùng tự kiểm).
6. **Thao tác ảnh hưởng người khác** (đổi vai trò, gỡ, khoá) nói tên người bị ảnh hưởng trong câu xác nhận và toast kết quả; thao tác lên CHÍNH MÌNH (tự hạ quyền, rời Studio) dùng xác nhận 2 bước.
7. **Phiên**: trang Tài khoản liệt kê phiên (thiết bị, ngày dd/mm/yyyy, nơi gần đúng), "Đăng xuất mọi nơi" là xác nhận 1 bước + toast.
8. Nội dung do agent/người khác viết (tên Studio, tên người, câu hỏi) luôn là chữ thuần (autoescape), cắt bằng CSS ellipsis, không bao giờ HTML.

---

## 9. Kiểm trước khi giao mockup/mã

- [ ] Chỉ dùng token `--p-*`/class `.p-*`; không màu hex trong CSS trang (trừ ảnh/logo).
- [ ] Xem ở 360 px: không cuộn ngang, thanh ngữ cảnh 2 dòng, nút chính trên cùng nhóm.
- [ ] Xem sáng + tối, cả `tt` và `cc`.
- [ ] Tab qua cả trang: thấy focus, thứ tự hợp lý, Esc đóng hộp thoại.
- [ ] Mọi nút khoá có lý do; mọi thao tác phá huỷ có 2 bước.
- [ ] Không `style=`, không `<script>` inline, không tài nguyên ngoài (CSP `'self'`).
- [ ] Chữ: động từ trên nút, lỗi không đổ lỗi, ngày dd/mm/yyyy, không viết hoa toàn câu.
