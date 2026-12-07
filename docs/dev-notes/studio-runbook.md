# Sổ tay vận hành — dựng một HỆ cổng đăng nhập + Studio trên máy

Dành cho người quản trị máy (macOS, có sudo). Làm theo thứ tự. Mỗi bước có cách kiểm tra và cách quay lại. Kế hoạch gốc:
`docs/dev-notes/plan-studio-portal.md`. Phần đã làm: `studio-s1.md`, `studio-s2.md`, `studio-s34.md`, `studio-s56.md`, `studio-s6b7.md`.

Ví dụ trong sổ tay dùng hệ `tt`, tên miền `trungtamdhs.com`, cổng `hub.trungtamdhs.com`. Thay bằng giá trị của bạn.

> **Nguyên tắc**
>
> - Mọi lệnh cài đều **in kế hoạch trước** và chỉ ghi khi có `--write` hoặc `WRITE=1`.
> - Không lệnh nào trong sổ tay sửa hub đang chạy cho tới bước 9. Ở bước 9, mỗi hub được chuyển riêng và quay lại được.

---

## 0. Điều kiện

- Máy đã có admind (`cfharness admin …`) và cfharness dùng chung ở `/opt/cfharness/bin/cfharness`. Kiểm tra bằng `/opt/cfharness/bin/cfharness --version`.
- Có tài khoản Cloudflare quản lý zone `trungtamdhs.com` và đã cài `cloudflared`. Hệ phải có **tunnel riêng**, không dùng chung tunnel `cfharness` hiện có.
- Có một tài khoản Google Cloud để tạo OAuth client. Tuỳ chọn: một hộp Gmail để gửi thư.

## 1. Cài / cập nhật cfharness dùng chung

```bash
sudo bash scripts/setup-hub-user.sh --realm tt     # chỉ KIỂM: báo thiếu gì, in kế hoạch
```

Nếu script báo "chưa có cfharness chung", cài bản phát hành mới nhất vào `/opt/cfharness` theo `docs/dev-notes/update.md` rồi chạy lại.

## 2. Tạo tunnel riêng của hệ + file cấu hình hệ

```bash
cloudflared tunnel login                       # một lần, chọn zone trungtamdhs.com
cloudflared tunnel create cfh-tt               # in UUID + file credentials ~/.cloudflared/<UUID>.json
sudo install -d -m 0755 /etc/cfharness/tunnels /etc/cfharness/realms
sudo install -m 0600 -o root -g wheel ~/.cloudflared/<UUID>.json /etc/cfharness/tunnels/<UUID>.json
```

Tạo `/etc/cfharness/realms/tt.yml`. File phải thuộc root, quyền `0644`, không ghi được bởi nhóm hay người khác.

```yaml
id: tt
zone: trungtamdhs.com
portal_host: hub.trungtamdhs.com
display_name: Trung tâm DHS
branding: {short_name: DHS, accent: "#1f6feb"}
tunnel_id: <UUID>
port_range: [8800, 8999]          # không trùng hệ khác / hub khác
portal_port: 8702
router_port: 8703                 # router Studio (loopback, NGOÀI port_range, không trùng hệ khác)
# studio_suffix: trungtamdhs.com  # mặc định = zone → Studio ở https://st-<mã>.trungtamdhs.com
os_user_prefix: s
service_uid: 413                  # uid còn trống (dscl . -list /Users UniqueID)
limits: {max_studios: 200, max_active_studios: 40, signups_per_ip_day: 5, sleep_after_days: 7}
```

Kiểm tra bằng `sudo /opt/cfharness/bin/cfharness realm show tt`. Lệnh in cấu hình, không in secret. Nếu sai, lệnh báo đúng trường bị sai.

## 3. Cài hệ + tạo quản trị hệ đầu tiên

```bash
sudo WRITE=1 ADMIN_EMAIL=ban@gmail.com ADMIN_NAME="Họ Tên" bash scripts/setup-hub-user.sh --realm tt
```

Script chạy `realm init tt --write --bootstrap-portal`. Lệnh này:

- tạo user dịch vụ ẩn `_cfh_ptt`, nhóm `cfh-realm-tt`, thư mục dữ liệu `0700`, `portal.db` và khoá ký;
- tạo các LaunchDaemon: `com.cfharness.portal.tt` (cổng, chạy bằng user dịch vụ), `com.cfharness.tunnel.tt` (cloudflared) và — khi có
  `router_port` — `com.cfharness.router.tt` (router Studio, user dịch vụ, `KeepAlive`; nạp bằng `--bootstrap-router` hoặc
  `sudo launchctl bootstrap system /Library/LaunchDaemons/com.cfharness.router.tt.plist`);
- sau đó chạy `realm admin-create`, in **một link kích hoạt dùng một lần, hạn 24 giờ**.

Mở link, đặt mật khẩu và quét mã TOTP. Không có link nào khác thay thế được link này.

- Chạy lại script là an toàn: phần đã có được bỏ qua.
- Nếu chưa có `ADMIN_EMAIL`: thêm biến rồi chạy lại.
- Nếu admin-create báo portal đang chạy: `sudo launchctl bootout system/com.cfharness.portal.tt`, chạy lại, rồi `sudo launchctl bootstrap system /Library/LaunchDaemons/com.cfharness.portal.tt.plist`.

## 4. DNS + ingress của hệ: `hub.<zone>` + wildcard Studio + router (một lần mỗi hệ)

Cả hệ chỉ có **hai** bản ghi DNS do người đặt, mỗi bản ghi đặt **một lần**: `hub.<zone>` (cổng) và `*.<studio_suffix>` (mọi Studio).
Tạo/ngủ/đánh thức/xoá Studio KHÔNG BAO GIỜ ghi DNS, sửa ingress hay kickstart tunnel (plan-studio-id-routing PR2). admind không tự đặt
bản ghi nào ở bước này — người làm, có kiểm tra trước.

> **Không bao giờ trỏ apex (tên gốc) vào hệ.** `trungtamdhs.com` và `cchchn.com` (tên gốc) giữ nguyên bản ghi hiện có — đặc biệt
> **apex `cchchn.com` đang là website khác, không đụng tới**. Ingress của hệ không có luật apex, nên kể cả khi cấu hình DNS sai thì apex
> cũng không bao giờ tới cổng hay Studio. Không dùng `--overwrite-dns` ở bất kỳ lệnh nào trong sổ tay.

### 4.1 Cổng `hub.<zone>`

```bash
cloudflared tunnel route dns <UUID> hub.trungtamdhs.com    # cổng đăng nhập — KHÔNG có cờ ghi đè
```

Lệnh từ chối nếu tên đã có bản ghi: khi đó kiểm bản ghi trên dashboard (của ai, trỏ đâu) rồi mới quyết định — không ghi đè.

### 4.2 Kiểm zone trước khi đặt wildcard (chỉ đọc)

```bash
sudo /opt/cfharness/bin/cfharness realm dns-wildcard tt --check          # thêm --json để lấy bản máy đọc
```

Lệnh hỏi admind (token Cloudflare chỉ nằm trong vault của admind; lệnh chỉ đọc DNS, không ghi gì) và in:

- zone đã có bản ghi `*.<studio_suffix>` chưa, và nếu có thì trỏ đâu, đã bật proxy chưa;
- mọi bản ghi tường minh dưới `<studio_suffix>` (luôn thắng wildcard — `hub.`, `tools.`, `viecnhom.`, `bbvilla.`, `vb.`, `anh.`, `lamlinh.`, `tat.` …
  không đổi);
- bản ghi `st-*` còn sót (Studio tạo trước PR2) — phải trỏ đúng tunnel của hệ, ngược lại **dừng**;
- MX, SPF, `_dmarc` của zone có phải bản ghi tường minh không (sau khi có wildcard, tên lạ trong zone trả 404 của router thay vì NXDOMAIN).

Kết luận và mã thoát:

| Kết luận | Mã thoát | Làm gì |
|---|---|---|
| `CÓ THỂ thêm wildcard` | 0 | Sang 4.3. Lệnh in sẵn câu `cloudflared tunnel route dns <UUID> '*.<suffix>'` |
| `wildcard ĐÃ đặt đúng` | 0 | Bỏ qua 4.3 (nếu báo "chưa bật proxy": bật đám mây cam trên dashboard) |
| `DỪNG — không thêm wildcard` | 3 | Zone đã có `*` (hoặc `st-*`) trỏ chỗ khác. **Không ghi đè.** Dùng một domain đăng ký riêng làm `studio_suffix` (đặt trong `/etc/cfharness/realms/<hệ>.yml`, khởi động lại admind/cổng/router) rồi chạy lại 4.2 |

- Hệ `tt`: dùng `*.trungtamdhs.com` (`studio_suffix` mặc định = zone).
- Hệ `cc`: chạy 4.2 cho `cchchn.com` trước. Có `*` sẵn → domain riêng cho Studio của `cc`. Apex `cchchn.com` không đổi trong mọi trường hợp.

### 4.3 Thêm wildcard

Thêm CNAME **proxied** `*.<studio_suffix>` → `<UUID>.cfargotunnel.com` trên dashboard, hoặc chạy đúng câu lệnh 4.2 in ra:

```bash
cloudflared tunnel route dns <UUID> '*.trungtamdhs.com'    # nháy đơn để shell không mở rộng *; KHÔNG thêm cờ ghi đè
```

Chạy lại `realm dns-wildcard tt --check` → phải báo `wildcard ĐÃ đặt đúng`.

### 4.4 Ingress của hệ: ba luật

File `/etc/cfharness/tunnels/tt.yml` (bước 3 tạo khi chưa có) phải có đúng ba luật theo thứ tự. `realm init tt` in đúng nội dung; file
đã có thì `--write` KHÔNG ghi đè mà in "CẦN SỬA TAY":

```yaml
ingress:
  - hostname: hub.trungtamdhs.com
    service: http://127.0.0.1:8702      # portal_port
  - hostname: "*.trungtamdhs.com"
    service: http://127.0.0.1:8703      # router_port
  - service: http_status:404
```

Không thêm luật apex, không thêm luật riêng cho từng Studio. Sửa xong:

```bash
cloudflared tunnel --config /etc/cfharness/tunnels/tt.yml ingress validate
sudo launchctl kickstart -k system/com.cfharness.tunnel.tt          # MỘT lần
```

### 4.5 Router

```bash
sudo launchctl bootstrap system /Library/LaunchDaemons/com.cfharness.router.tt.plist   # hoặc realm init tt --write --bootstrap-router
```

Router (`cfharness realm router tt`, user dịch vụ, chỉ loopback, `KeepAlive`) đọc `portal.db` chỉ đọc, chuyển `st-<ID>.<suffix>` tới cổng
web của Studio đó, ghi gợi ý vào `router.db`, log metadata ở `/var/db/cfharness-portal/tt/logs/router.jsonl`.

### 4.6 Kiểm tra

- `curl -sI https://hub.trungtamdhs.com/` trả `200`, có header `content-security-policy`.
- `curl -sI https://st-aaaaaaaaaa.trungtamdhs.com/` (ID không có) trả `404`.
- Studio đang ngủ trả `303` về `https://hub.trungtamdhs.com/s/<ID>`; Studio `ready` trả trang của hub.
- `dig +short trungtamdhs.com` / `dig +short cchchn.com` không đổi so với trước khi làm bước 4.
- Trong `/admin` › **Hạ tầng**, mục "Cổng trên tunnel của hệ" hiện **có**.

> **Cần hub ≥ bản có PR4:** router chỉ chuyển cookie tên `__Host-ahub_web_*`; hub đặt cookie phiên tên đó trên địa chỉ công khai từ
> PR4 (plan-studio-id-routing). Cổng và hub của mọi Studio phải cùng lên bản PR4 trước khi mở wildcard cho người dùng: token vào Studio
> có claim `sid` bắt buộc — hub cũ không biết `sid` vẫn nhận, nhưng hub mới từ chối token của cổng cũ (thiếu `sid`).
>
> **Studio trên tên miền riêng** (`studio_suffix` khác site với `hub.<zone>`): đặt thêm `web.portal.handoff_page: true` cho hub của Studio
> (admind `hub.config_set`, hoặc `sudo -u <user> cfharness config set web.portal.handoff_page true`) — lượt 303 sau khi vào từ cổng là
> cross-site nên cookie SameSite=Strict không đi kèm; biến thể này trả trang trung gian + `handoff.js` gửi POST cùng origin.

## 5. Google OAuth client (mỗi hệ một client)

1. Vào Google Cloud Console › APIs & Services › OAuth consent screen. Chọn External, điền tên hệ và email hỗ trợ, scope `openid email profile`.
2. Vào Credentials › Create credentials › OAuth client ID › **Web application**.
   - Authorized JavaScript origins: `https://hub.trungtamdhs.com`
   - Authorized redirect URIs: `https://hub.trungtamdhs.com/auth/google/callback`
3. Đưa thông tin vào hệ. Chọn MỘT trong hai cách:
   - Web: `/admin` › **Cài đặt hệ** › `google.client_id`. Client secret điền ở bước 2 của form (ô mật khẩu).
   - CLI: `client_id` chỉ đặt được khi portal dừng; secret đặt được bất cứ lúc nào.
     ```bash
     sudo /opt/cfharness/bin/cfharness portal settings set --realm tt google.client_id <ID>.apps.googleusercontent.com
     printf %s '<client secret>' | sudo /opt/cfharness/bin/cfharness portal secret set --realm tt google.client_secret
     ```
4. Kiểm tra: mở `https://hub.trungtamdhs.com`, bấm "Đăng nhập bằng Google". Phải quay về cổng và đã đăng nhập.

Khi chưa có client, nút Google không hiện. Đăng nhập bằng tài khoản do quản trị cấp vẫn chạy.

## 6. SMTP Gmail (thư mời, quên mật khẩu, báo Studio xong)

1. Bật xác minh 2 bước cho hộp Gmail gửi thư. Vào Tài khoản Google › Bảo mật › **Mật khẩu ứng dụng**, tạo mật khẩu 16 ký tự.
2. Đặt cấu hình:
   - `smtp.host=smtp.gmail.com`
   - `smtp.port=587`
   - `smtp.tls=starttls`
   - `smtp.user=<gmail>`
   - `smtp.from=<gmail>`
   - secret `smtp.password` = mật khẩu ứng dụng (bỏ khoảng trắng)

   Đặt trên web (Cài đặt hệ) hoặc bằng `portal settings set` / `portal secret set` như bước 5.
3. Kiểm tra: ở cổng, "Quên mật khẩu" với một tài khoản mật khẩu, thư phải tới. Lỗi gửi chỉ ghi tên lớp lỗi vào log, không ghi mật khẩu.

Tuỳ chọn chống đăng ký tự động: Turnstile, đặt `turnstile.site_key` và secret `turnstile.secret`.

## 7. Kiểm tra trang Admin

Đăng nhập `https://hub.trungtamdhs.com/admin` bằng mật khẩu và mã TOTP, rồi xem:

- **Tổng quan**: số tài khoản/Studio, tải máy (CPU, RAM, swap, đĩa), cảnh báo đang mở, hàng đợi AI.
- **Addon**: đặt mặc định hệ. Studio mới dùng AI local; cấp `ai.claude` cho từng người cần AI cloud.
- **AI**: thêm tài khoản Claude của hệ. Token chỉ nhập ở bước 2 và đi qua stdin tới admind.
- **Hạ tầng**: tunnel, phiên bản hub, hostname CŨ của hub nhập còn cần dọn (mục 8b). Trang chỉ đọc, chỉ in lệnh.

## 8. Nhập hub đang chạy thành Studio

Một hub có tên miền thuộc zone của hệ (ví dụ `lanh.trungtamdhs.com`) được nhập thành Studio. Dữ liệu và user macOS giữ nguyên; Studio
được cấp Studio ID mới (`st_…`).

1. `/admin` › **Nhập hub cũ** liệt kê các hub chờ nhập (op `realm.import_scan`, chỉ đọc).
2. Chủ Studio được khớp theo email của hub. Nếu chưa khớp: cấp tài khoản cho người đó trước (Tài khoản › Cấp tài khoản), rồi nhập email hoặc tên đăng nhập vào ô "Chủ Studio".
3. Giữ ô "Giữ AI Claude sẵn có của hub". Ô này cấp `ai.claude = hub` cho chủ, nên hub vẫn dùng token Claude cũ. Nếu bỏ chọn, Studio chỉ còn AI local.
4. Bấm **Nhập thành Studio**. Hub chưa đổi cách đăng nhập (vẫn `login_mode=local`) và vẫn chạy ở địa chỉ cũ.
5. Hub nhập TRƯỚC định tuyến theo ID (sac.db có `realm` mà thiếu `studio_id` — mọi op `realm.*` báo `forbidden`): `import_scan` trả thêm hàng
   `relink: true` + `hub_id`; trang hiện thẻ **"cần nối lại"** khi portal.db còn Studio nhập có cùng `hub_id`. **Nối lại Studio** gọi
   `realm.import_existing{os_user, studio_id=<ID sẵn có>}` (không cần tên miền cũ còn trong sac.db) — giữ Studio ID, chủ, thành viên; ô
   "Bật lại đăng nhập qua cổng" chạy luôn `realm.portal_enable` (chuyển sang `st-<ID>`). Không còn Studio tương ứng → thẻ nhập như hub mới.

Nhập KHÔNG đổi đường đi mạng. Hub nhập rời địa chỉ cũ ở bước 9 (bật đăng nhập qua cổng → `https://st-<ID>.<studio_suffix>`, qua wildcard +
router của mục 4); hostname cũ dọn ở 8b. **Không** chuyển hostname cũ sang tunnel của hệ (cách làm trước PR5 với `route dns` ghi đè đã bỏ).

## 8b. Dọn hostname cũ (`decommission-hostnames`)

Sau khi hub nhập đã chuyển sang `st-<ID>` (bước 9), hoặc đã xoá Studio nhập, hostname cũ (`lanh.<zone>`) còn bản ghi DNS + luật ingress.
Dọn bằng:

```bash
sudo /opt/cfharness/bin/cfharness realm decommission-hostnames --realm tt            # CHẠY THỬ: chỉ in kế hoạch, không ghi gì
sudo /opt/cfharness/bin/cfharness realm decommission-hostnames --realm tt --write    # sau khi đọc kỹ kế hoạch
```

Kế hoạch liệt kê từng hostname cũ của hệ kèm Studio ID, user macOS, `web.public_origin` hiện tại của hub, và việc sẽ làm. Bất biến:

- **Chỉ xoá CNAME theo `dns_record_id` admind đã lưu**, và chỉ khi bản ghi đó (đọc lại theo ID) vẫn đúng tên, là CNAME và trỏ ĐÚNG
  `<UUID hệ>.cfargotunnel.com`. **Không bao giờ khớp theo tên.** Bản ghi đã đổi tên/đổi đích/trỏ tunnel khác → "bỏ qua"; không có ID đã lưu →
  "bỏ qua" (gỡ tay trên dashboard nếu chắc chắn).
- Hub VẪN dùng hostname đó (`web.public_origin`) → bỏ qua (bật đăng nhập qua cổng trước). Không đọc được cấu hình hub → bỏ qua.
- Không bao giờ đụng apex, `hub.<zone>`, wildcard, hay hostname của app khác.
- Bản ghi `st-<ID>` tường minh (Studio tạo giữa PR1 và PR2) chỉ được dọn khi wildcard DNS + luật ingress → router đã có — Studio vẫn
  cùng địa chỉ, chỉ đi qua router.
- `--write`: sửa ingress của hệ **một lần** (validate → thay file, giữ bản `.bak-…` → **một** lần kickstart tunnel của hệ), RỒI mới xoá DNS.
  Ingress lỗi → dừng, không xoá DNS nào. Hostname đã dọn được đánh dấu "thu hồi" trong SAC. Chạy lại an toàn (không còn gì để xoá).
- Hostname còn trong ingress của tunnel CHUNG (`cfharness`) hoặc còn ứng dụng Cloudflare Access → kế hoạch ghi "lưu ý": gỡ tay ở tunnel chung
  (rồi kickstart tunnel chung) / ở SAC › Tên miền.

Mã thoát: 0 = xong (hoặc chạy thử), 1 = có bản ghi xoá lỗi (xem dòng "LỖI"), 2 = không phải root / admind không trả lời.

## 9. Chuyển từng hub sang đăng nhập qua cổng (`login_mode=portal`)

Ở trang Studio (`/admin/studios/<id>/view`), mục "Đăng nhập qua cổng" › **Bật** (xác nhận). admind (op `realm.portal_enable`) đặt `web.public_origin = https://st-<ID>.<studio_suffix>` (tính từ Studio ID), `web.portal.studio_id`, `web.portal.realm`, `web.portal.origin`, `web.portal.pubkey`, rồi đặt `web.login_mode=portal` (PR4 — hub chỉ nhận token có `sid` = Studio ID của mình, và từ chối địa chỉ công khai không khớp `st-<ID>`).

- Từ đó người dùng vào Studio qua `https://hub.trungtamdhs.com` → "Vào Studio". Link đăng nhập riêng của hub không còn dùng được.
- Chỉ bật khi wildcard + router (mục 4) đã chạy. Với hub nhập, địa chỉ cũ thôi được phục vụ — dọn bằng mục 8b.
- Quyền trong Studio theo vai trò ở cổng (Chủ / Quản trị / Thành viên / Người xem).
- Addon được đẩy xuống hub (`policy/entitlements.json`). Thiếu `ai.claude` thì run cloud bị chặn kèm lý do. Hub đã nhập giữ `ai.claude = hub`.

Kiểm tra: đăng nhập cổng bằng tài khoản chủ, vào Studio, chạy thử một việc nhỏ.

## 10. Quay lại (rollback)

| Muốn quay lại | Làm |
|---|---|
| Một hub về đăng nhập riêng | Trang Studio › "Đăng nhập qua cổng" › **Tắt** (op `realm.portal_disable` → `web.login_mode=local`), rồi đăng nhập hub bằng `cfharness web --url` như trước. Dữ liệu không đổi |
| Hub nhập về địa chỉ cũ (trước khi chạy 8b `--write`) | Tắt đăng nhập qua cổng, rồi `sudo -u <user> cfharness config set web.public_origin https://<host cũ>` (bản ghi DNS + ingress cũ còn nguyên vì 8b chưa ghi). Sau 8b `--write`: tạo lại CNAME + luật ingress bằng tay (bản `.bak-…` của file ingress) |
| Bỏ wildcard | Xoá CNAME `*.<studio_suffix>` trên dashboard (chỉ bản ghi này). Studio tạm không vào được, cổng vẫn chạy |
| Bỏ addon đã cấp nhầm | `/admin` › Tài khoản › Addon › **Gỡ**. Hub nhận bản mới ở lần đẩy kế tiếp (≤ 1 nhịp) hoặc bấm "Đẩy lại vào Studio" ở trang Studio |
| Dừng khẩn cấp | `/admin` › **Dừng khẩn cấp** (cả hệ hoặc cả máy). Chỉ hệ đã bật mới tắt được |
| Router Studio lỗi | Sửa ingress về chỉ luật cổng (bỏ dòng `*.<studio_suffix>`), kickstart tunnel; `sudo launchctl bootout system/com.cfharness.router.tt`. Studio tạm không vào được, cổng vẫn chạy |
| Gỡ cả hệ | `sudo launchctl bootout system/com.cfharness.router.tt`, `sudo launchctl bootout system/com.cfharness.portal.tt`, `sudo launchctl bootout system/com.cfharness.tunnel.tt`, gỡ DNS `hub.` + `*.<studio_suffix>` (không có bản ghi apex nào của hệ để gỡ). Studio đã tạo vẫn là hub bình thường: Tắt đăng nhập qua cổng cho từng Studio TRƯỚC khi gỡ |

## Sự cố thường gặp

- **"Chưa vào được Studio"**: người dùng không phải thành viên, hoặc Studio đang khoá. Kiểm ở trang Studio của Admin.
- **Run báo "AI cloud chưa được cấp"**: chủ Studio thiếu `ai.claude`/`ai.byok`. Cấp ở Tài khoản › Addon. Nếu hub đã nhập, kiểm `ai.claude = hub`.
- **Vào Studio thấy "Studio chưa sẵn sàng" (502)**: router không kết nối được hub của Studio (hub dừng/đang khởi động lại). Router ghi
  gợi ý vào `router.db`; vòng nền của cổng đối chiếu lại Studio đó với admind. Kiểm `launchctl print system/com.cfharness.hub.<user>`.
- **503 "quá nhiều kết nối"**: một Studio vượt trần kết nối đồng thời của router (64, `--max-conns`). Thường do nhiều tab SSE mở cùng lúc.
- **`dns-wildcard --check` báo DỪNG**: zone đã có `*` hoặc `st-*` trỏ chỗ khác. Không ghi đè — dùng domain riêng làm `studio_suffix`.
- **`decommission-hostnames` "bỏ qua" một hostname**: đọc lý do trên dòng đó (hub còn dùng / không có record id / đích không phải tunnel của hệ).
  Không có lệnh "ép" — gỡ tay trên dashboard nếu chắc chắn bản ghi là của hub.
- **Cảnh báo `admind_down`**: admind không trả lời. Chạy `sudo launchctl kickstart -k system/com.cfharness.admind`.
- **Cảnh báo `tamper`**: chuỗi băm nhật ký của hệ bị gãy. Mở Nhật ký › "Kiểm chuỗi", rồi đối chiếu với bản sao lưu.
