# 20-members — Thành viên & vai trò Studio

Mockup tĩnh cho §6 (Studio nhiều người dùng) và §6b.2 (`studio.members_max`) của `docs/dev-notes/plan-studio-portal.md`.
Theo đúng `../00-design-system.md`: chỉ token `--p-*` + class `.p-*`, nạp `../tokens.css` → `../components.css` → `screens.css`,
không style/script inline, không tài nguyên ngoài, 360 px trước, `.p-ctx` trên mọi màn đã đăng nhập.

| Tệp | Màn | Hệ · giao diện |
|---|---|---|
| `01-my-studios.html` | Studio của tôi: sở hữu (≤ 1), tham gia + chip vai trò, lời mời chờ, trống, lời mời hết hạn | tt · sáng |
| `02-members.html` | `/studios/<slug>/members` với Chủ Studio: bảng → thẻ, 5/5 cần thêm chỗ, đổi vai trò, gỡ (1 bước), gỡ Quản trị (2 bước), thu hồi, toast | tt · sáng |
| `03-members-as-admin.html` | Cùng trang với Quản trị: hàng Chủ Studio khoá có lý do, lựa chọn “Chủ Studio” khoá, tự hạ vai trò 2 bước, lỗi vai trò cũ | cc · sáng |
| `04-members-as-member.html` | Thành viên/Người xem: chỉ xem, không thấy email người được mời | cc · tối |
| `05-invite.html` | Hộp mời: email/tên đăng nhập, chọn vai trò bằng lời thường, lỗi, gửi thư / link hiện một lần | tt · tối |
| `06-invite-accept.html` | Nhận lời mời + chưa đăng nhập / hết hạn / thu hồi / đã là thành viên / từ chối | cc · sáng |
| `06b-invite-wrong-account.html` | Đăng nhập sai tài khoản (email che bớt), tài khoản cấp, khoá chống dò | cc · tối |
| `07-role-matrix.html` | Trợ giúp “Ai được làm gì”: việc × vai trò, ghi chú điều kiện, điều phối viên làm thay | tt · sáng |
| `08-transfer-ownership.html` | Chuyển quyền sở hữu: chọn người, 2 bước, chờ nhận, phía người nhận, kết quả | cc · sáng |
| `09-leave-studio.html` | Rời Studio 2 bước; Chủ Studio bị khoá + lối chuyển quyền | tt · tối |
| `10-in-hub-role-ux.html` | Trong hub: chip ở `.p-ctx` + chân thanh bên, nút khoá có lý do, duyệt thường vs nguy hiểm, “Ai giao việc này”, ESTOP, Người xem, Cài đặt › Thành viên → cổng | cc · sáng |
| `11-removed-notice.html` | Bị gỡ / bị hạ vai trò (phiên kết thúc), được nâng, Studio bị xoá/khoá | tt · tối |
| `index.html`, `screens.css`, `FLOW.md` | Mục lục, thành phần mới, tài liệu này | |

Dữ liệu mẫu: hệ Trung tâm DHS — Studio “Phòng Kế hoạch” (`phongkehoach`, chủ Nguyễn Văn An, giới hạn 5); hệ CCHC Hà Nội — Studio
“Tổ Một cửa” (`motcua`, chủ Đỗ Thị Hạnh, giới hạn 10 nhờ addon).

---

## 1. Luồng

### 1.1 Mời → nhận

```mermaid
flowchart TD
  A[Quản trị/Chủ bấm “Mời thành viên”] --> B{Còn chỗ?<br/>thành viên + lời mời chờ &lt; members_max của CHỦ}
  B -- không --> B1[Nút khoá có lý do + thẻ “5/5 — cần thêm chỗ”]
  B -- có --> C[Nhập email / tên đăng nhập + vai trò ≤ vai trò được trao]
  C --> D{Kiểm ở server}
  D -- sai dạng / đã là thành viên / đã có lời mời chờ --> C
  D -- ok --> E{Gửi thư?}
  E -- có --> F[Thư SMTP, link một lần, hạn 7 ngày · toast]
  E -- chỉ link --> G[.p-reveal hiện link MỘT lần]
  F & G --> H[Người được mời mở link ở hub.&lt;zone&gt;]
  H --> I{Đã đăng nhập?}
  I -- chưa --> J[Đăng nhập Google / tài khoản cấp] --> K
  I -- rồi --> K{Email/tên khớp ĐÚNG?}
  K -- không --> L[06b: sai tài khoản, không thay đổi gì;<br/>≥ 5 tài khoản khác nhau → khoá link 1 giờ]
  K -- có --> M{Còn hạn, chưa thu hồi, người mời còn quyền mời?}
  M -- không --> N[Hết hạn / không còn dùng được]
  M -- có --> O[Nhận → portal đẩy sổ thành viên → handoff vào Studio với vai trò mới]
  M -- có --> P[Từ chối → báo người mời, trả chỗ]
```

### 1.2 Đổi vai trò / gỡ / rời — lan truyền tới hub

```mermaid
sequenceDiagram
  participant U as Người thao tác (portal)
  participant P as Portal
  participant A as admind
  participant H as Hub (daemon)
  participant T as Người bị ảnh hưởng (trình duyệt)
  U->>P: đổi vai trò / gỡ (CSRF, kiểm can_assign_role)
  P->>P: ghi sổ, roster_seq+1, huỷ lời mời do T gửi nếu T mất manage_members
  P->>A: realm.members_push(roster_seq)
  A->>H: studio.members_sync (HUMAN_ONLY, chỉ phiên root/admind)
  A->>H: huỷ phiên hub của T (hạ quyền hoặc gỡ)
  H-->>T: (nếu kịp) banner “vừa bị gỡ/đổi vai trò”
  T->>H: yêu cầu kế tiếp → 401
  H-->>T: chuyển về cổng /notice?code=removed|demoted&studio=… (11)
  Note over H: approval/câu hỏi đang chờ T → chuyển người khác; run T giao chạy hết
```

Được NÂNG vai trò: không cắt phiên; banner info “tải lại để thấy nút mới” (vai trò trong sổ thắng phiên chỉ khi THẤP hơn — §6.3).

### 1.3 Chuyển quyền sở hữu

```mermaid
stateDiagram-v2
  [*] --> ChonNguoi: Chủ mở 08
  ChonNguoi --> Buoc1: người nhận chưa sở hữu Studio nào
  Buoc1 --> Buoc2: “Tiếp tục” (hậu quả tính theo gói NGƯỜI NHẬN)
  Buoc2 --> ChoNhan: gõ đúng địa chỉ Studio (so ở server)
  ChoNhan --> HoanTat: người nhận đồng ý VÀ lúc đó vẫn chưa sở hữu Studio
  ChoNhan --> [*]: người nhận từ chối / chủ huỷ / hết 7 ngày / người nhận bị gỡ
  ChoNhan --> LoiGioiHan: người nhận vừa tạo Studio riêng
  HoanTat --> [*]: chủ cũ = vai trò đã chọn (mặc định Quản trị) hoặc rời; đẩy entitlements theo chủ mới
```

### 1.4 Phê duyệt trong hub theo vai trò

```mermaid
flowchart LR
  R[Approval mở] --> K{Lớp}
  K -- write/uncertain --> M{Người xem là người giao run?}
  M -- có & có approve_routine --> OK[Cho phép / Từ chối bật]
  M -- không --> AD{admin+?}
  AD -- có --> OK
  AD -- không --> LK[Khoá: “Việc do X giao. X hoặc Quản trị duyệt.”]
  K -- phá huỷ / bảo vệ / luôn cho phép / grant --> D{approve_destructive?}
  D -- có --> OK
  D -- không --> LD[Cho phép khoá + “đã báo Quản trị”; Từ chối vẫn bật nếu là người giao]
```

---

## 2. Ca biên quyền

| # | Tình huống | Hành vi thiết kế | Màn |
|---|---|---|---|
| E1 | Quản trị đổi/gỡ Chủ Studio | Nút khoá có lý do “Chỉ Chủ Studio đổi hoặc gỡ được Chủ Studio”; server trả 403 | 03 |
| E2 | Quản trị chọn vai trò “Chủ Studio” | Lựa chọn `disabled` + lý do; muốn trao sở hữu → 08 (chỉ chủ) | 03 |
| E3 | Gỡ/hạ Chủ Studio cuối cùng | Không có nút trên hàng chính mình; “Rời Studio” khoá → lối “Chuyển quyền sở hữu” | 02, 09 |
| E4 | Người nhận chuyển quyền đã sở hữu Studio | Lựa chọn khoá, nêu tên Studio họ sở hữu; kiểm lại lúc nhận (OWN-LIMIT) | 08 |
| E5 | Đủ chỗ thành viên | Lời mời chờ giữ chỗ; nút mời khoá + thẻ “5/5 — cần thêm chỗ” + “Xin thêm chỗ” | 02, 05 |
| E6 | Chuyển quyền cho người có giới hạn thấp hơn số người hiện có | Không gỡ ai; chặn mời thêm tới khi dưới giới hạn; nêu rõ ở bước 1 | 08 |
| E7 | Addon cấp Studio (AI Claude…) đi theo chủ | Bước 1 nêu “AI Claude tắt, quay về AI chạy trên máy” | 08 |
| E8 | Người mời bị gỡ/hạ quyền | Lời mời của họ hết hiệu lực; người được mời thấy “không còn dùng được” (không nêu lý do) | 06 |
| E9 | Mở link bằng tài khoản khác | Không đổi gì; email che `q•••@cchchn.vn`; ≥ 5 tài khoản khác → khoá link 1 giờ | 06b |
| E10 | Mời bằng email: không tiết lộ email đã có tài khoản hay chưa | Luôn nhận lời mời. Tên đăng nhập (tài khoản cấp) thì báo “chưa thấy” vì người mời đã là thành viên đã đăng nhập | 05 |
| E11 | Vai trò đổi ở tab khác rồi bấm nút cũ | Server từ chối → alert “vai trò vừa thay đổi, tải lại” (ROLE-STALE) | 03 |
| E12 | Tự hạ vai trò / rời Studio | Thao tác lên chính mình = 2 bước (gõ địa chỉ Studio) | 03, 09 |
| E13 | Thành viên duyệt việc người khác giao | Khoá cả Cho phép/Từ chối, nêu người giao | 10 |
| E14 | Thành viên gặp thao tác phá huỷ trong việc mình giao | “Cho phép” khoá, “Từ chối” bật (từ chối luôn an toàn), Quản trị đã được báo | 10 |
| E15 | Thành viên bật ESTOP | Được; nút “Tắt” khoá có lý do (estop_off = admin+) | 10 |
| E16 | Việc do lịch/nhịp điều phối viên | Dòng “Ai giao việc này” ghi “quyền Người xem” (§6.3); approval của nó chỉ Quản trị duyệt | 10, 07 |
| E17 | Người rời/bị gỡ còn approval, câu hỏi, lịch, lời mời | Approval → Quản trị khác/chủ; câu hỏi → thành viên khác; lịch đứng tên chủ; lời mời huỷ — liệt kê ở bước 1 | 02, 09 |
| E18 | Người xem trong hub | Ô chat `disabled` + lý do; vẫn đọc mọi hội thoại | 10 |
| E19 | Thành viên/Người xem xem lời mời chờ | Chỉ thấy số lượng, không thấy địa chỉ người được mời | 04 |
| E20 | Chủ Studio muốn có Studio riêng thứ hai | Không làm được (≤ 1, trừ addon `studio.max_owned`); câu ở 01 | 01 |

---

## 3. Bảng chữ (microcopy)

| Chỗ | Chữ |
|---|---|
| Tên vai trò (chip) | Người xem · Thành viên · Quản trị · Chủ Studio |
| Mô tả ngắn | Người xem: “Theo dõi, không thao tác.” · Thành viên: “Làm việc cùng agent hằng ngày.” · Quản trị: “Cùng quản lý Studio.” · Chủ Studio: “Người chịu trách nhiệm cuối.” |
| Nút chính | Mời thành viên · Gửi lời mời · Đổi vai trò · Gỡ khỏi Studio · Thu hồi lời mời · Gửi lại · Nhận lời mời và vào Studio · Chuyển quyền sở hữu · Nhận quyền sở hữu · Rời Studio · Hạ vai trò của tôi |
| Nút an toàn | Giữ lại <tên> · Giữ lời mời · Giữ quyền sở hữu · Giữ vai trò Quản trị · Ở lại Studio |
| Khoá — mời | “Bạn đang là Thành viên. Chỉ Quản trị hoặc Chủ Studio mới mời được người mới.” |
| Khoá — hết chỗ | “Đã dùng hết 5/5 chỗ. Thu hồi một lời mời, gỡ một người, hoặc xin nâng giới hạn.” |
| Khoá — hàng chủ | “Chỉ Chủ Studio đổi hoặc gỡ được Chủ Studio.” |
| Khoá — duyệt nguy hiểm | “Thao tác nguy hiểm cần Quản trị hoặc Chủ Studio duyệt. Họ đã được báo.” |
| Khoá — việc người khác | “Việc này do <X> giao. <X> hoặc một Quản trị duyệt.” |
| Khoá — ESTOP | “Bật bởi <X> lúc 09:20. Chỉ Quản trị hoặc Chủ Studio tắt được.” |
| Khoá — chủ rời | “Bạn là Chủ Studio duy nhất. Chuyển quyền sở hữu cho một thành viên trước, rồi mới rời được. Hoặc xoá Studio.” |
| Khoá — người nhận đã có Studio | “<X> đang sở hữu Studio “<Y>”. <X> cần chuyển hoặc xoá Studio đó trước.” |
| Lỗi mời | “Email chưa đúng dạng. Ví dụ: ten@trungtamdhs.vn” · “<X> đã ở trong Studio (Thành viên). Muốn đổi quyền, dùng “Đổi vai trò”.” · “Đã có lời mời đang chờ cho địa chỉ này (hết hạn dd/mm/yyyy). Dùng “Gửi lại” trong danh sách.” |
| Lỗi gửi thư | “Chưa gửi được thư mời. Thử lại, hoặc chép link để tự gửi. Mã: MAIL-421” |
| Sai tài khoản | “Lời mời này dành cho tài khoản khác. Bạn chưa vào Studio — chưa có gì thay đổi.” |
| Hết hạn | “Lời mời này đã hết hạn. Nhờ <người mời> hoặc một Quản trị của Studio gửi lại.” |
| Bị gỡ | “Bạn không còn ở trong <Studio>. <X> (Chủ Studio) đã gỡ bạn khỏi Studio lúc HH:MM ngày dd/mm/yyyy.” |
| Bị hạ | “Vai trò của bạn ở <Studio> vừa thay đổi. Để áp quyền mới, phiên cũ đã kết thúc.” |
| Toast | “Đã đổi vai trò của <X> thành <vai trò>.” · “Đã gửi lời mời tới <email> làm <vai trò>. Hết hạn dd/mm/yyyy.” · “Đã gửi lại lời mời tới <email>. Hạn mới: dd/mm/yyyy.” |
| Ai giao việc này | “Giao bởi <X> (bạn)” · “Điều phối viên, theo lời <X> · <vai trò>” · “Lịch tự chạy HH:MM · tạo bởi <X> · quyền Người xem” · “<X> · qua Telegram” |

Không dùng: “slug”, “roster”, “capability”, “owner/admin” tiếng Anh, “Bạn không có quyền” trần (luôn nói ai làm được).

---

## 4. Khả năng tiếp cận

- Nút khoá dùng `aria-disabled="true"` + `aria-describedby` → `.p-locked__reason` (vẫn Tab tới để nghe lý do). Riêng lựa chọn radio không chọn
  được (vai trò Chủ Studio với Quản trị, người nhận đã sở hữu Studio) dùng `disabled` thật — lý do vẫn là chữ thấy được trong nhãn.
- Vai trò không chỉ bằng màu: chip có ký hiệu ◔ ● ◆ ★ + chữ; ô ma trận `.p-mark` có ✓ / – / ◐ + chữ “Được / Không / <điều kiện>”.
- Bảng ma trận: `th scope="col"` cho vai trò, `th scope="row"` cho việc, `scope="rowgroup"` cho nhóm; < 600 px mỗi việc thành thẻ, `data-label`
  = tên vai trò, nhóm thành tiêu đề.
- Nút lặp trong bảng có `aria-label` mang tên người (“Gỡ Phạm Minh Đức khỏi Studio”).
- `.p-rolepick`: một `fieldset` + `legend`, cả thẻ là `<label>` (vùng chạm ≥ 44 px), danh sách làm được/không làm được là `span role="list"` vì
  `<ul>` không hợp lệ trong `<label>`.
- Hộp thoại: focus mở vào nút an toàn; Esc đóng; bước 2 so khớp ở server, JS chỉ bật/tắt nút.
- Lời nhắn của người mời, tên người, tên Studio, lệnh agent là chữ thuần (`.p-code` pre-wrap, autoescape).
- `<title>` = “<Màn> · <Studio> · <Hệ>”. Mỗi trang có `.p-skip`.
- Thay đổi vai trò trực tiếp: banner `role="status"` (nâng) / `role="alert"` (gỡ); không tự chuyển trang trước khi trình đọc màn hình đọc xong
  (chờ thao tác kế tiếp hoặc ≥ 5 s).

---

## 5. Câu hỏi mở (cần chủ repo chốt)

1. **Lời mời chờ có giữ chỗ trong `studio.members_max`?** Mockup: CÓ (tránh mời vượt rồi người nhận bị từ chối lúc nhận).
2. **Đồng sở hữu?** Plan nói “Studio luôn ≥ 1 owner” nhưng mỗi tài khoản sở hữu ≤ 1 Studio. Mockup: chỉ MỘT chủ, trao sở hữu = chuyển quyền
   (không có lựa chọn “Chủ Studio” trong đổi vai trò). Nếu cho đồng sở hữu: cần luật “người được nâng chưa sở hữu Studio nào”.
3. **Chuyển quyền cần người nhận đồng ý?** Mockup: CÓ (sở hữu ăn suất ≤ 1 Studio và đổi gói của Studio). Hạn 7 ngày như lời mời.
4. **Gói Studio đi theo chủ** (§6b.2): chuyển quyền làm tắt AI Claude / giảm giới hạn. Có cho chủ cũ “giữ gói cho Studio” không? Mockup: không.
5. **Thành viên dừng run người khác giao?** Plan chưa nói. Mockup: chỉ người giao hoặc Quản trị; người khác dùng ESTOP khi gấp.
6. **Thành viên từ chối approval phá huỷ của việc mình giao?** Mockup: ĐƯỢC (từ chối luôn an toàn). Cần thêm vào `METHOD_CAPS` (deny ≠ approve).
7. **Thành viên/Người xem có thấy email của nhau?** Mockup: thấy email thành viên, KHÔNG thấy email người được mời.
8. **Trang “bị gỡ” có nêu tên người gỡ?** Mockup: có (minh bạch). Cân nhắc chỉ nêu vai trò nếu lo va chạm cá nhân.
9. **Lịch/nhịp do người rời tạo**: mockup chuyển sang tên Chủ Studio và vẫn chạy. Phương án khác: tạm dừng + báo Quản trị.
10. **Xin thêm chỗ thành viên**: nút “Xin thêm chỗ thành viên” gửi yêu cầu tới quản trị hệ (Admin Console › Addon) hay chỉ hiện hướng dẫn liên hệ?
11. **Gửi lại lời mời** có reset hạn 7 ngày và đổi link (mockup: có, link cũ chết) — có giới hạn số lần/ngày chống spam (đề xuất 3)?
12. **Đổi email tài khoản Google** sau khi được mời: lời mời gắn email lúc mời; khuyến nghị không hỗ trợ đổi, chỉ gửi lại.

---

## 6. Thành phần mới (`screens.css`)

| Class | Dùng | Ghi chú |
|---|---|---|
| `.p-rolepick` › `__opt`, `__head`, `__desc`, `__lists`, `__can`, `__cant` | Chọn vai trò (05), đổi vai trò (02/03), chọn người nhận (08) | radio dạng thẻ; chọn = `:has(input:checked)` viền nhấn; không chọn được = `:has(input:disabled)` viền đứt + `.p-locked__reason` |
| `.p-mark` `--yes` · `--no` · `--part` | Ô ma trận quyền (07) | ký hiệu + chữ; `--part` = được có điều kiện, điều kiện viết ngay trong ô |
| `.p-table__group`, `th[scope=row]` trong `.p-table` | Nhóm hàng + tiêu đề hàng của ma trận | mở rộng `.p-table` có sẵn, giữ hành vi bảng → thẻ |
| `.p-code` | Thao tác agent xin làm, lời nhắn của người mời | chữ thuần, `pre-wrap`, không cắt |
| `.p-attrib` | “Ai giao việc này” trên run/approval/nhật ký | avatar nhỏ + tên + vai trò/kênh |
| `.p-hub` › `__side`, `__brand`, `__nav`, `__group`, `__foot`, `__user`, `__main` | Khung hub mô phỏng (10) | CHỈ để mockup; sản phẩm dùng `base.html` + `app.css` của hub, chỉ thêm `.p-ctx`, chip vai trò ở `.side-user`, `.p-locked` |
| `.p-annot` | Nhãn “trạng thái khác” | CHỈ mockup, không đưa vào sản phẩm |

Đề xuất đưa `.p-rolepick`, `.p-mark`, `.p-attrib`, `.p-code` lên `components.css` khi làm code (dùng chung với trang Admin Console).

---

## 7. Gợi ý cho code (không phải thiết kế, ghi để khỏi lạc)

- Hub: chip vai trò lấy từ `_client.portal.role` sau khi daemon tra lại sổ; `can(cap)` trong template đọc CÙNG bảng `METHOD_CAPS`; lý do khoá sinh
  từ một hàm (`lock_reason(cap, role)`) để chữ thống nhất ở mọi trang.
- “Ai giao việc này” = principal `portal:<realm>:<account_id>` của run (+ kênh) — đã có trong audit L3; điều phối viên ghi “theo lời <người tạo hội thoại>”.
- Trang `/notice` của cổng chỉ nhận mã lý do (`removed|demoted|deleted|locked`) + mã Studio; tên người gỡ tra từ portal.db, không lấy từ URL.

## 8. Đã kiểm (§9 chuẩn chung)

- [x] Chỉ `--p-*` / `.p-*`; không hex trong `screens.css`.
- [x] Không `style=`, không `<script>`, không tài nguyên ngoài; đường dẫn `../tokens.css`, `../components.css`, `../assets/*`.
- [x] Sáng + tối, cả `tt` và `cc`.
- [x] Mọi nút khoá có lý do; gỡ Quản trị, tự hạ vai trò, rời Studio, chuyển quyền = 2 bước; gỡ thành viên / thu hồi = 1 bước.
- [x] Ngày dd/mm/yyyy, giờ 24h, nút là động từ.
- [ ] Kiểm 360 px bằng trình duyệt thật (chưa chụp ảnh màn).
