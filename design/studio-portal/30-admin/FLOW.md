# Admin Console (Quản trị hệ thống) — luồng, quyền, chữ

Mockup tĩnh cho `plan-studio-portal.md` §6b (nâng cấp SAC thành một nơi quản trị cả máy + hai hệ). Theo chuẩn `../00-design-system.md`;
thành phần riêng của quản trị ở `admin.css` (§7). Mở `index.html` từ ổ đĩa.

Nguồn số liệu: `docs/dev-notes/perf-audit-2026-12-06.md` (swap 14,9/16 GB, loop lag, model 14B trên máy hub), `docs/dev-notes/superadmin.md`
(vai trò, step-up 5 phút, four-eyes, VIS, danh mục mã thao tác), `plan-studio-portal.md` §2 (hai hệ độc lập), §5.4–5.6 (sức chứa, hàng đợi AI), §6b.2 (addon).

## 1. Sơ đồ trang (IA)

```
Quản trị hệ thống (superadmin.trungtamdhs.com — sau Cloudflare Access + mật khẩu + TOTP)
├─ Thanh trên (mọi trang): thương hiệu · BỘ LỌC HỆ [Tất cả hệ | Trung tâm DHS | CCHC Hà Nội] · chỉ báo xác thực lại · Dừng khẩn cấp · tài khoản + vai trò
├─ Giám sát
│  ├─ 01 Tổng quan ───────────── máy · hub chậm · hàng đợi AI · Studio · đăng ký · cảnh báo · ESTOP ──► 13D (ESTOP bước 2)
│  └─ 11 Nhật ký & cảnh báo ──── tab Cảnh báo | Nhật ký | Luật cảnh báo
├─ Người dùng
│  ├─ 02 Tài khoản ──► 03 Chi tiết tài khoản ──► 08 Gán addon · 13A (khoá = xác thực lại)
│  │       └─ (biến thể) 02b góc nhìn Quản trị hệ một hệ
│  ├─ 04 Cấp tài khoản ──► (cùng trang) mật khẩu tạm hiện một lần + gửi email + tiến độ tạo Studio
│  ├─ 05 Studio ──► 06 Chi tiết Studio ──► 13B/13C (xoá: Tới hạn, four-eyes)
│  └─ 07 Addon ──► 08 Gán addon (xem trước trước → sau)
├─ Máy (chỉ Super Admin / Vận hành)
│  ├─ 09 AI ─────────────────── máy model · khe · hàng đợi theo Studio · ưu tiên · kho Claude
│  └─ 10 Hạ tầng ────────────── tên miền/tunnel mỗi hệ · phiên bản · đợt cập nhật · sao lưu
└─ Cấu hình
   ├─ 12 Cài đặt hệ (luôn theo MỘT hệ) ── khoá bí mật chỉ ghi → bước 2 ngay trong trang
   └─ 13 Yêu cầu chờ duyệt / xác thực lại
```

Bộ lọc hệ: link GET `?realm=all|tt|cc` (không JS), giữ trong phiên. Khi chọn một hệ, `<html data-realm>` đổi theo → màu nhấn của trang
mang màu hệ (DHS xanh dương, CCHC xanh ngọc); "Tất cả hệ" dùng màu cam đất mặc định của hub — nhìn màu viền trên là biết đang lọc hệ nào.
Trong bảng, mỗi hàng có chip hệ `.p-realm` (chữ "DHS"/"CCHC" + ô màu) để không nhầm khi xem "Tất cả hệ".

## 2. Vai trò quản trị

| Vai trò | Chip | Phạm vi |
|---|---|---|
| `super` — Super Admin | `.p-arole--super` ⬢ | Mọi hệ + máy. Duyệt four-eyes của Super Admin khác |
| `realm_admin` — Quản trị hệ | `.p-chip--realm-admin` ⚙ | CHỈ một hệ (thay trang `/admin` riêng trong portal). Bộ lọc hệ bị khoá |
| `operator` — Vận hành | `.p-arole--operator` ▸ | Máy + Studio (ngủ/đánh thức/khởi động lại, cập nhật, cảnh báo); không cấp tài khoản/addon |
| `auditor` — Kiểm toán | `.p-arole--auditor` ◎ | Chỉ đọc mọi trang + kiểm chuỗi băm; không thao tác |
| `team_lead` — Trưởng nhóm (SAC cũ) | `.p-arole--lead` ▣ | Không vào Admin Console mới — giữ ở bảng việc team của SAC (Q-A3) |

Mức rủi ro (giữ của SAC): **Thường** (1 bấm), **Cao** (`.p-risk--high` ◈: nhập lại TOTP, hiệu lực 5 phút — chỉ báo "Đã xác thực lại — còn 4 phút" trên
thanh trên), **Tới hạn** (`.p-risk--critical` ◉: Cao + một Super Admin khác duyệt; người tạo không tự duyệt; xoá Studio thêm chờ 24 giờ sau duyệt).

## 3. Ma trận quyền theo trang

X = xem · G = thao tác · — = không thấy (mục menu ẩn, URL trả 404 như route lạ) · (h) = mức Cao · (c) = Tới hạn

| Trang / thao tác | super | realm_admin | operator | auditor |
|---|---|---|---|---|
| 01 Tổng quan | X | X (số của hệ mình; khối "Máy" chỉ RAM/swap tổng, không chi tiết) | X | X |
| ESTOP toàn máy | G | — | G | — |
| ESTOP một hệ | G | G (hệ mình) | G | — |
| Gỡ ESTOP | G (h) | G (h, hệ mình, chỉ cờ do hệ bật) | G (h) | — |
| 02 / 03 Tài khoản — xem | X | X (hệ mình) | X | X |
| Huỷ phiên | G | G | G | — |
| Khoá / mở tài khoản, chặn email/tên miền | G (h) | G (h) | — | — |
| Đặt lại mật khẩu (tài khoản mật khẩu) | G (h) | G (h) | — | — |
| 04 Cấp tài khoản (+ Studio) | G | G (hệ mình) | — | — |
| 05 / 06 Studio — xem metadata | X | X (hệ mình) | X | X |
| Đánh thức / cho ngủ | G | G | G | — |
| Khoá Studio | G (h) | G (h) | G (h) | — |
| Chuyển chủ | G (h, 2 bước) | G (h, 2 bước) | — | — |
| Xoá Studio | G (c) | Tạo yêu cầu (c) — Super duyệt | — | — |
| Xem NỘI DUNG Studio | không ai (VIS) | không ai | không ai | không ai |
| 07 Addon — danh mục | X | X | X | X |
| Sửa mặc định theo hệ | G (h) | G (h, hệ mình) | — | — |
| 08 Gán / gỡ addon thường | G | G | — | — |
| Gán `ai.claude` / `ai.byok`, sửa `studio.max_owned` | G (h) | G (h) | — | — |
| Gỡ `ai.claude` khi Studio đang dùng | G (h, 2 bước) | G (h, 2 bước) | — | — |
| 09 AI — máy model, khe | X G | X hàng đợi hệ mình (mục "Hàng đợi AI") | X G | X |
| Kho Claude: thêm/xoay/gỡ/gán | G (h) | Gán từ kho hệ mình (h) | — | — |
| 10 Hạ tầng | X G | — | X G | X |
| Cập nhật theo đợt, ghim phiên bản | G (h) | — | G (h) | — |
| Thu hồi tên miền | G (h) | — | G (h) | — |
| 11 Cảnh báo: nhận, tắt tiếng, đóng | G | G (cảnh báo của hệ mình) | G | — |
| 11 Nhật ký — xem / xuất CSV | X G | X (dòng của hệ mình) | X (chỉ dòng của chính mình) | X G + kiểm chuỗi băm |
| 12 Cài đặt hệ — xem | X | X (hệ mình) | — | X (không bao giờ có giá trị bí mật) |
| Sửa thường (tên, giới hạn) | G (h) | G (h) | — | — |
| Thay khoá bí mật (Google secret, SMTP, Turnstile) | G (h, 2 bước) | G (h, 2 bước) | — | — |
| 13 Duyệt four-eyes | G (h, không duyệt yêu cầu của mình) | — | — | — |

Nút không đủ quyền: hiện khoá kèm lý do (`aria-disabled` + `.p-locked__reason`) khi việc đó có ý nghĩa với vai trò (vd Kiểm toán thấy "Gán addon"
khoá: "Vai trò Kiểm toán chỉ xem."); ẩn hẳn khi không bao giờ dành cho vai trò (nhóm "Máy" với Quản trị hệ). Chặn thật ở admind/API quản trị portal.

## 4. Luật cảnh báo (hiện ở 11 › Luật cảnh báo)

| Mã | Điều kiện | Mức | Gửi tới |
|---|---|---|---|
| `swap_high` | Swap > 70 % liên tục 5 phút (F6 perf-audit) | Nghiêm trọng | Super, Vận hành |
| `ram_high` | RAM > 92 % liên tục 5 phút | Chú ý | Super, Vận hành |
| `loop_stall` | Daemon một Studio đứng > 5 s (watchdog) | Chú ý | Super, Vận hành, Quản trị hệ đó |
| `ai_queue_long` | Lượt P0 chờ > 5 phút, hoặc > 10 lượt bị từ chối/giờ | Chú ý | Super, Vận hành |
| `disk_low` | Đĩa trống < 40 GB (chú ý) / < 15 GB (nghiêm trọng) | Chú ý/Nghiêm trọng | Super, Vận hành |
| `studio_failed` | Việc tạo/đánh thức Studio lỗi | Chú ý | Quản trị hệ đó |
| `tunnel_down` | Tunnel của hệ < 1 kết nối hoặc cổng HTTPS lỗi | Nghiêm trọng | Super, Vận hành, Quản trị hệ đó |
| `signup_burst` | > 30 đăng ký/giờ ở một hệ | Chú ý | Quản trị hệ đó |
| `claude_token_expired` | Token trong kho hết hạn / bị từ chối | Chú ý | Super |
| `tamper` | Chuỗi băm nhật ký không khớp | Nghiêm trọng | Super, Kiểm toán |

Trạng thái cảnh báo: Mở → Đã nhận (ghi người nhận) → Đóng; Tắt tiếng N giờ = vẫn hiện, không gửi tin. Hồi phục tự đóng + gửi "đã hồi phục".
Ngưỡng màu ở Tổng quan: swap ≥ 70 % đỏ (kèm vạch ngưỡng trên thanh + dải cảnh báo đầu trang), RAM ≥ 85 % cam, đĩa < 40 GB cam; loop p95
< 200 ms Tốt · 200 ms–1 s Chú ý · > 1 s Chậm.

## 5. Chữ (copy)

| Chỗ | Chữ |
|---|---|
| Bộ lọc hệ | "Tất cả hệ" · "Trung tâm DHS" · "CCHC Hà Nội"; khoá: "Bạn quản trị riêng hệ này" |
| Xác thực lại | "Đã xác thực lại — còn 4 phút" · "Đã xác thực lại — còn 40 giây" (cam) · "Chưa xác thực lại" |
| Hộp TOTP | "Nhập mã xác thực" · "Thao tác <b>Khoá tài khoản Bùi Thanh Mai</b> (CCHC Hà Nội) cần mã 6 số…" · nút "Xác thực và khoá" |
| TOTP sai | "Mã chưa đúng hoặc đã hết hạn. Còn 4 lần thử, sau đó phiên bị khoá 15 phút." |
| Four-eyes (người tạo) | "Bạn là người tạo yêu cầu — cần một Super Admin khác duyệt." |
| Four-eyes (trạng thái) | "Đang chờ người thứ hai duyệt: Xoá Studio" · "Sau khi được duyệt, hệ chờ 24 giờ rồi mới xoá." |
| VIS | "Bạn chỉ thấy thông tin quản trị của Studio. Hội thoại, run, tệp, memory và cấu hình agent không hiển thị ở đây — với mọi vai trò quản trị, kể cả Super Admin." |
| Swap | "Máy đang dùng swap 76 % (12,1 / 16 GB) — vượt ngưỡng 70 %" + nguyên nhân + việc nên làm |
| Mật khẩu tạm | "Mật khẩu tạm — chỉ hiện một lần" · "Rời trang hoặc tải lại là không xem lại được." · sau đó: "Mật khẩu tạm đã ẩn và không xem lại được. Cần cấp lại? Dùng Đặt lại mật khẩu…" |
| SMTP tắt | "CCHC Hà Nội chưa cấu hình SMTP. Chép mật khẩu để tự gửi, hoặc bật SMTP ở Cài đặt hệ." |
| Khoá bí mật | "Đã đặt · đổi lúc 02/12/2026 bởi Lê Quý Phương" · "Chưa đặt — tạo Studio đang KHÔNG có kiểm tra bot" · nút "Thay…", "Giữ khoá cũ", "Thay khoá" |
| Addon khác hệ | "“Trịnh Lan Anh” thuộc CCHC Hà Nội — kho Claude của hai hệ tách riêng. Bỏ tài khoản này rồi gán ở lượt riêng…" |
| Addon không tác dụng | "Không có tác dụng — chưa sở hữu Studio, chỉ có hiệu lực khi tạo Studio" |
| Xoá Studio (bước 1) | "Xoá Studio “Tổ AI Thực tập”?" + hậu quả (ai mất gì, giữ sao lưu 30 ngày, tên miền, cần người thứ hai) · "Giữ lại Studio" / "Tiếp tục" |
| Xoá Studio (bước 2) | "Gửi yêu cầu xoá để người thứ hai duyệt" · "Gõ tat để xác nhận" · "Gửi yêu cầu xoá" |
| ESTOP bước 2 | "Dừng khẩn cấp TOÀN MÁY?" · "Không dừng" / "Dừng toàn máy" |
| Tên vai trò | Super Admin · Quản trị hệ · Vận hành · Kiểm toán |

Không dùng "realm", "slug", "token" trên nút/tiêu đề (trang quản trị được dùng "hệ", "khoá bí mật", "Studio ID"); mã kỹ thuật (`swap_high`,
`ai.claude`) chỉ hiện dạng `p-mono` cạnh chữ tiếng Việt.

## 6. Khả năng tiếp cận

- Bố cục: `.p-skip` → thanh trên → `nav.p-snav` (aria-label "Mục quản trị", nhóm `role=group`) → `main#main`. Mục hiện tại `aria-current="page"`;
  bộ lọc hệ là `nav` với `aria-current="true"` + dấu ✓ (không chỉ màu).
- Vai trò luôn hiện: ≥ 600 px trong tài khoản; < 600 px chip `.p-admin__rolechip` nhắc lại trên thanh công cụ (vì `.p-ctx__who` ẩn).
- Biểu đồ SVG `aria-hidden` + số thật ở chữ ngay cạnh; xu hướng có câu `.p-sr` ("24 giờ qua: từ 41 % lên 78 %…"). Ngưỡng có vạch đứt +
  chữ "ngưỡng 70 %". Khe model: ● bận / ○ trống + "2/2 khe bận".
- Trạng thái = chấm + chữ (`.p-tag`), mức rủi ro = ký hiệu ◈/◉ + chữ, chip hệ = chữ DHS/CCHC.
- Bảng: `caption.p-sr`, `th scope`, ô chọn có `aria-label="Chọn <tên>"`, hàng chọn `aria-selected`; < 600 px thành thẻ (`data-label`).
  Thanh hàng loạt là `role=region` với số đã chọn trong `aria-live="polite"`.
- Hộp thoại: focus vào nút an toàn; TOTP `inputmode=numeric autocomplete=one-time-code`; lỗi `aria-invalid` + `aria-describedby`.
- Đã kiểm 360 px: không cuộn ngang trên mọi trang (thanh bên → dải ngang cuộn được, bảng → thẻ, bộ lọc hệ xuống dòng).
- Lưu ý kỹ thuật: phần tử `.p-sr`/`thead` ẩn là `position:absolute` — trong vùng cuộn ngang phải có tổ tiên `position:relative` (admin.css đặt
  cho `.p-shell__*`, `.p-snav a`, `.p-tablewrap`), nếu không trang bị tràn ngang ở 360 px. Đề xuất đưa vào `components.css` (`.p-table` cha).

## 7. Thành phần mới (`admin.css`, tiền tố `p-`)

`.p-shell` (`__side`, `__main`), `.p-snav` (`__group`, `__label`, `__count`), `.p-ctx__brand(-mark)`, `.p-ctx__tools`, `.p-realmfilter` (`__lock`),
`.p-stepup` (`--soon`, `--off`), `.p-arole` (`--super`, `--operator`, `--auditor`, `--lead`), `.p-admin__rolechip`, `.p-realm`, `.p-crumbs`,
`.p-phead` (`__main`, `__actions`), `.p-section` (`__head`, `__title`, `__meta`), `.p-kpis`/`.p-kpi` (`--warn`, `--danger`; `__label`, `__value`,
`__unit`, `__sub`, `__viz`), `svg.p-bar` (`__track`, `__fill--ok|warn|danger`, `__mark`), `.p-barline` (`__val`), `svg.p-spark` (`__area(--warn|danger)`,
`__line(--warn|danger)`, `__th`), `.p-spark-cap`, `.p-hbars` (`__row`, `__name`, `__viz`, `__val`), `.p-slots`/`.p-slot` (`--busy`, `--idle`),
`.p-filterbar` (`__fields`, `__actions`; `.p-field--wide`), `.p-fchips`/`.p-fchip`, `.p-bulk` (`__count`, `__actions`), `.p-tablewrap`,
`.p-table__sel|__num|__sub`, `.p-pager`, `.p-risk` (`--high`, `--critical`), `.p-btnrisk`, `.p-tl` (`__item`, `__time`, `__who`, `__what`), `.p-vis`
(`__ic`, `__body`), `.p-delta` (`__from(--same)`, `__arrow`, `__to(--down|--same)`), `.p-secret` (`--unset`; `__name`, `__state`, `__act`), `.p-estop`
(`__body`, `__title`), `.p-dz` (`__row`, `__text`), `.p-otp`, `.p-split`, `.p-legend`, `.p-sep`, `.p-variant` (chỉ mockup).

Biểu đồ: SVG thuần, kích thước bằng THUỘC TÍNH (`width="76"`, `points`), màu bằng class → không `style=`, hợp CSP. `.p-realm` đọc `--realm-*` của
chính phần tử mang `data-realm` (đúng §7 chuẩn chung: nhận diện hệ chỉ qua token); không thêm màu hex nào. Màu trên nền mới đều là cặp đã đo
ở §5.1 (`--p-x` / `--p-x-soft`, `--realm-accent-ink` / `-soft`); chưa đo: `--p-warn` trên `--p-surface` (chữ số KPI cảnh báo) — cần thêm hàng vào §5.1.

## 8. Câu hỏi mở

1. **Q-A1 Quản trị hệ thấy gì ở khối "Máy"?** Mockup: chỉ RAM/swap tổng (để hiểu vì sao Studio chậm), không chi tiết máy/model/kho Claude của hệ kia.
2. **Q-A2 Quản trị hệ có được xoá Studio không?** Mockup: chỉ TẠO yêu cầu (Tới hạn), Super Admin duyệt. Hay cho hai Quản trị hệ cùng hệ duyệt nhau?
3. **Q-A3 `team_lead` của SAC** — giữ bảng việc team trong SAC cũ hay đưa vào console mới? Mockup không có trang team.
4. **Q-A4 Gỡ ESTOP do Super Admin bật** — Quản trị hệ có gỡ được ESTOP một hệ do Super bật không? Mockup: không (chỉ cờ do hệ bật).
5. **Q-A5 Đặt lại mật khẩu có cần Tới hạn khi tài khoản là Chủ Studio có thành viên?** Mockup: Cao.
6. **Q-A6 Gán `ai.claude` hàng loạt** cho tài khoản chưa sở hữu Studio: cho phép (có hiệu lực khi tạo) hay chặn? Mockup: cho + cảnh báo "Không có tác dụng".
7. **Q-A7 Bộ lọc hệ đổi màu nhấn** của cả trang (cam = tất cả, xanh = một hệ) — chấp nhận, hay giữ một màu quản trị cố định để không lẫn với portal?
8. **Q-A8 Lưu bộ lọc hệ** theo phiên (mockup) hay theo URL mỗi trang để chia sẻ link?
9. **Q-A9 Hàng đợi AI theo Studio** có hiện tên người đang chờ không? Mockup: chỉ Studio + số lượt (tránh lộ ai dùng gì; VIS).
10. Q9/Q10 của kế hoạch (nhiều máy model, BYOK) ảnh hưởng trang AI: `ai.byok` đã có trong danh mục, đánh dấu "chờ chốt Q10".
