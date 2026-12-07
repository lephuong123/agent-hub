# Kế hoạch refactor: Studio theo StudioId (không tên miền riêng)

## Tóm tắt quyết định

**Chọn phương án 3: "Opaque-wildcard".** Mỗi Studio vẫn có origin riêng, nhưng origin được **sinh ra từ StudioId**: `https://st-<10 base32>.<studio_suffix>`. Cả realm chỉ có **một** bản ghi DNS wildcard và **một** luật ingress wildcard, đặt **một lần** lúc cài realm. Cả hai trỏ vào một router nhỏ. Router tra `Host → studio_id → web_port` trong DB.

Lý do chọn phương án này:
1. **Đúng yêu cầu chủ repo.** Studio chỉ còn là một dòng DB có khoá `studio_id`. Tạo, ngủ, đánh thức hay xoá Studio đều không gọi Cloudflare API, không sửa ingress, không kickstart tunnel. Slug bị bỏ hoàn toàn.
2. **Không còn đường nào chạm vào domain khác.** `cname_upsert` (admind/cloudflare.py:68-78) và `DnsDelete` (admind/domain_steps.py:125-132) rời hẳn vòng đời Studio. Bản ghi tường minh (tools., viecnhom., bbvilla., vb., anh., lamlinh., tat., hub.) luôn thắng wildcard. Apex cchchn.com không bao giờ bị định tuyến tới hub.
3. **Giữ ranh giới cách ly duy nhất mà trình duyệt thật sự bảo đảm: origin.** Hai phương án dùng chung origin (path prefix, hoặc chọn Studio theo phiên) đều làm mất ranh giới này. Khi đó chỉ cần một XSS, hoặc một web server Studio bị chiếm (server này chạy cùng uid với agent của Studio), là kẻ tấn công chiếm được **mọi** Studio mà người dùng là thành viên.
4. **Ít sửa code nhất (~8 ngày).** UI web của hub giữ nguyên ~560 đường dẫn tuyệt đối, cookie, `ahub_k`, CSP. Không cần viết lại cơ chế cách ly trình duyệt.
5. **UX tốt nhất.** Mở nhiều Studio ở nhiều tab cùng lúc được. Bookmark và link sâu hoạt động. Mobile không có trường hợp đặc biệt.

## Bảng so sánh

Điểm 1–10, 10 là tốt nhất. Cột "Công sức" càng cao càng ít việc.

| Tiêu chí | 1. Path prefix `/s/<id>/` trên `hub.<zone>` | 2. Gateway chọn Studio theo phiên (`app.<zone>`) | **3. Wildcard origin theo StudioId** |
|---|---|---|---|
| Đơn giản (ưu tiên số 1) | 3 | 4 | **8** |
| Cách ly giữa các Studio không tin nhau | 3 | 3 | **8** |
| Không rủi ro cho domain/app khác | 10 | 9 | **9** |
| Gánh nặng vận hành | 6 | 6 | **8** |
| Công sức triển khai | 3 (~16 ngày) | 4 (~14 ngày) | **7 (~8 ngày)** |
| UX (nhiều tab, bookmark, mobile) | 7 | 3 | **9** |
| **Tổng** | 32 | 29 | **49** |

Nhận xét từng phương án:
- **Phương án 1:** không đụng DNS, nhưng gộp mọi Studio và cả portal vào một origin. Phải viết lại ~560 URL. Chỉ một lỗi DOM-XSS là lộ mọi Studio cùng tài khoản portal. **Loại.**
- **Phương án 2:** không phải viết lại URL, nhưng không mở được hai Studio ở hai tab. Tab cũ có thể ghi nhầm vào Studio khác (confused deputy). Cách ly giữa các Studio phải tự làm lại bằng gateway. **Loại.**
- **Phương án 3:** chỉ thêm đúng một thành phần (router) và một lần cấu hình DNS/ingress cho mỗi realm. Phần còn lại là xoá code. **Chọn.**

Phương án 3 chỉ được 9 điểm ở tiêu chí "không rủi ro cho domain khác" vì wildcard bắt mọi tên chưa có bản ghi trong zone. Nếu tên đó gõ sai, router trả 404 thay vì NXDOMAIN. Bản ghi tường minh hiện có không bị ảnh hưởng.

## Kiến trúc mới

### URL

| Thành phần | URL |
|---|---|
| Portal (giữ nguyên host) | `https://hub.<zone>/` |
| Thẻ Studio / cổng vào | `https://hub.<zone>/s/<studio_id>` (ví dụ `/s/st_k7m2q9x4ab`) |
| Quản lý Studio trên portal | `https://hub.<zone>/studios/<studio_id>/members\|invite\|role\|remove\|leave\|transfer\|progress` |
| Origin của Studio | `https://st-<10 base32>.<studio_suffix>` (ví dụ `https://st-k7m2q9x4ab.trungtamdhs.com`) |
| Handoff | `POST https://st-<id>.<suffix>/login/portal` (token nằm trong body, giữ như hiện nay) |
| Bên trong Studio | không đổi: `/manager`, `/sse/...`, `/do/...`, `/static/...` ở gốc origin, không prefix |
| Hết phiên hoặc Studio đang ngủ | 303 về `https://hub.<zone>/s/<studio_id>?next=<safe path>` |

Quy tắc nhãn host:
- `host_label(id) = "st-" + id[3:]`, vì `_` không hợp lệ trong hostname và chứng chỉ TLS.
- Regex khớp chính xác `^st-[a-z2-7]{10}$`, chỉ chữ thường.
- Ánh xạ hai chiều, không có trạng thái.

`studio_suffix` là cấu hình của realm. Mặc định bằng `zone`, dùng wildcard cấp 1 `*.<zone>` vì Universal SSL của Cloudflare phủ sẵn. Biến thể cứng hơn là một domain đăng ký riêng (xem Câu hỏi 1). Không dùng `*.s.<zone>`, vì wildcard cấp 2 cần mua Advanced Certificate.

### Thành phần

1. **DNS (một lần mỗi realm):** một CNAME proxied `*.<studio_suffix>` → `<tunnel_id>.cfargotunnel.com`. Ngoài bản ghi này không còn ghi DNS nào.
2. **Ingress tunnel của realm (file tĩnh, một lần):** ba luật theo thứ tự.
   - `portal_host → 127.0.0.1:<portal_port>`
   - `*.<studio_suffix> → 127.0.0.1:<router_port>`
   - `http_status:404`

   Hiện nay template chỉ có luật portal (realm/install.py:55-59).
3. **Router `cfharness realm router`** (mới, `src/cfharness/realm/router.py`, khoảng 300 dòng):
   - Chạy bằng LaunchDaemon `com.cfharness.router.<realm>` dưới user dịch vụ của realm, không bao giờ dưới user của Studio.
   - Listen loopback trên `router_port`, lấy trong `port_range` của realm.
   - Là tiến trình tách khỏi portal, để response của Studio (có thể độc hại) không bao giờ được xử lý trong tiến trình giữ khoá ký Ed25519.
   - Không giữ secret nào. Đọc `portal.db` với `mode=ro`. Chỉ ghi `router.db` (bảng `router_hints`).
4. **Portal:** sở hữu danh tính Studio, trạng thái, thành viên, đánh thức/hàng đợi và handoff.
5. **admind (root):** chỉ còn việc OS user, cổng và launchd, với khoá là `studio_id`. Không còn bước domain nào.
6. **Hub web của Studio:** giữ nguyên bố cục URL. `web.public_origin` được tính từ `studio_id`. Thêm khoá `web.portal.studio_id`.

### Luồng request

1. Người dùng đăng nhập portal (`__Host-cfh_<realm>`) rồi bấm vào một Studio, tới `/s/<studio_id>`.
2. `PortalService.enter(acct, studio_id)` kiểm membership/role, rồi kiểm trạng thái:
   - `sleeping`: chạy `_wake` và hiện trang chờ đánh thức. Logic giữ như portal/service.py:681-701, chỉ đổi khoá sang id.
   - `ready`: `mint_handoff` với `aud=hub_id` và claim mới `sid=studio_id`, rồi auto-POST tới `https://st-<id>.<suffix>/login/portal`. CSP `form-action` mở đúng cho origin đó.
3. Cloudflare khớp wildcard và đưa request qua tunnel tới router. Router lần lượt:
   - Parse Host. Sai định dạng thì trả 404.
   - Chạy `SELECT state, web_port FROM studios WHERE id=?`. Cache 2 s, chỉ áp cho Studio `ready`.
   - `ready`: proxy stream tới `127.0.0.1:<web_port>`, giữ nguyên Host.
   - `sleeping` hoặc `provisioning`: 303 về portal `/s/<id>?next=`. Router không tự đánh thức Studio, nên request ẩn danh không thể kích hoạt việc đánh thức.
   - `deleted`, `locked`, `failed` hoặc không tồn tại: trả cùng một trang 404.
   - Upstream từ chối kết nối: trả 502 kèm link về portal, và ghi `router_hints.stale_at` để tick của portal làm mới Studio đó.
4. Hub kiểm tra handoff: Host đúng `public_origin`, Origin là portal, chữ ký, `iss`, `aud=hub_id`, **`sid == web.portal.studio_id`**, `exp`, `jti`, roster/role. Sau đó set cookie `__Host-ahub_web_<hash>` và trả 303 tới `/manager#k=…`.
5. Từ đó mọi request đi theo đường trình duyệt → Cloudflare → tunnel → router → hub. SSE được stream không buffer.
6. Khi hết phiên, hub trả 303 về `https://hub.<zone>/s/<studio_id>?next=…`. `slug_of` được thay bằng giá trị cấu hình.

### Data model

Khoá duy nhất là `studio_id` (`st_` + 10 ký tự base32, realm/ids.py:13,23).
- **portal.db** là nguồn sự thật cho danh tính, tên, trạng thái và thành viên.
- **sac.db** là nguồn sự thật cho tài nguyên máy, cùng khoá `studio_id`.

**portal.db** (migration mới; không giữ tương thích ngược):

| Bảng / cột | Trạng thái |
|---|---|
| `studios.id` PK, `name` (chỉ để hiển thị, không unique), `owner_account_id`, `state`, `roster_seq`, `job_id`, `last_active_at`, `created_at`/`updated_at`/`deleted_at` | giữ |
| `studios.hub_id` (aud của handoff) | giữ |
| `studios.web_port` | **thêm**, chép một lần từ kết quả `realm.studio_create`, sau đó không đổi |
| `studios.slug` + UNIQUE (store.py:68) | **xoá** |
| `studios.hub_ref` + index `studios_hub` (store.py:75) | **xoá** |
| `memberships`, `invites`, add-ons, `sessions`, `accounts` | giữ (đã khoá theo studio_id) |
| `router.db: router_hints(studio_id PK, stale_at)` | **thêm**, file riêng; chỉ router ghi, portal đọc |

**sac.db** (admind/db.py):

| Bảng / cột | Trạng thái |
|---|---|
| `hub_users.studio_id` | thành **UNIQUE NOT NULL** với hub của realm, là khoá tra cứu của mọi op `realm.*` (thay cho `hub_ref` ở ops_realm.py:41-46) |
| `hub_users.id` | chỉ còn là PK nội bộ, không trả ra ngoài |
| `hubs.web_port`, `hubs.mcp_port` | giữ (cấp phát bởi `_free_ports`, ops_realm.py:69-78) |
| `hubs.hub_id` | bắt đầu ghi giá trị thật |
| `domains`, `zones` | không bao giờ ghi hay đọc cho Studio realm; chỉ còn cho hub standalone cũ |

**Cấu hình realm** (realm/config.py):
- Thêm `studio_suffix` (mặc định bằng `zone`).
- Thêm `router_port` (nằm trong `port_range`, không trùng `portal_port`; kiểm tra như :233-259).
- `reserved_labels()` không còn dùng cho Studio.

**Cấu hình hub của từng Studio:**
- `web.public_origin = https://st-<id>.<suffix>` (giá trị tính ra).
- `web.portal.studio_id` (mới).
- `web.portal.realm|origin|pubkey` giữ nguyên.
- `web.client_ip_header` giữ nguyên.

**Bỏ hẳn:** slug (SLUG_RE ở ids.py:16,43-45; security.py:180-195), `fqdn`, `slug_check`, `confirm_slug`, `dns_record_id` và ingress theo từng Studio.

## Đăng nhập & phân quyền (portal → Studio)

- **Giữ handoff Ed25519.** Đây là cách duy nhất đưa phiên sang một origin khác. Token gồm `iss=realm id`, `aud=hub_id`, **`sid=studio_id` (mới, bắt buộc)**, `sub`, `role`, `exp ≤ 60 s`, `jti`, với cache chống replay trong `hub_state studio.portal_jti`.
- **Ba lớp ràng buộc token vào đúng một Studio:** `aud=hub_id`, `sid`, và Host check (`is_public` + `bad_host`, studio/service.py:143-150). Studio A không thể dùng token của mình để vào B.
- **Origin của `/login/portal`** chỉ được là portal hoặc chính Studio đó (web/portal.py:184-186), giữ nguyên.
- **Cookie phiên hub** đổi tên thành `__Host-ahub_web_<hash>` (web/security.py:52-56, web/app.py:608, 890). Trình duyệt từ chối mọi cookie `__Host-` có thuộc tính Domain, nên chặn được cookie tossing từ Studio bên cạnh.
- **Cấu hình mặc định `*.<zone>`:** portal và Studio cùng site, nên cookie SameSite=Strict vẫn được gửi trên lượt 303 sau handoff, như hiện nay (chú thích ở web/portal.py:200-202).
- **Biến thể domain riêng:** lượt 303 là cross-site, nên cookie Strict sẽ không được gửi. `/login/portal` khi đó trả trang 200 kèm `static/handoff.js` để gọi `location.replace('/manager#k=…')`. Bật bằng cờ cấu hình.
- **Phân quyền giữ nguyên ba lớp:**
  1. Portal kiểm membership trước khi mint token.
  2. Hub lấy role từ token.
  3. Daemon tính `min(role phiên, role roster)` (studio/permissions.web_identity).

  Roster và entitlements vẫn được đẩy qua admind `realm.members_push|entitlements_push`, nay khoá theo `studio_id`. `realm.sessions_revoke` giữ nguyên đường CLI hiện có.
- **Router không kiểm quyền**, chỉ định tuyến. Quyết định quyền chỉ nằm ở portal và hub, để không có nơi thứ hai có thể lệch.

## An ninh

**Mô hình đe doạ:** coi web server của Studio A là thù địch. Nó do user của Studio cài (admind/lifecycle.py:104-121) và chạy cùng uid với agent, mà agent có thể được bật `trust_full` hoặc `gates.mode=off`.

| Mối đe doạ | Biện pháp |
|---|---|
| A đọc `ahub_k` hoặc localStorage của B, đăng ký service worker trên B, chạy script "self" trong B | Origin tách riêng, đã chặn sẵn. COOP/CORP same-origin (web/app.py:123-133) |
| A gửi request cùng site sang B (cookie SameSite vẫn đi kèm) | CSRF token + `k` (không đọc được cross-origin) + `origin_guard` chỉ cho `Sec-Fetch-Site ∈ {same-origin, none}` (app.py:395-405, 619-624). Giữ nguyên độ chặt. **Thêm test: không handler GET nào thay đổi trạng thái** |
| Cookie tossing / cookie bombing `Domain=<suffix>` | Cookie hub đổi sang `__Host-`. Router chỉ chuyển tiếp cookie tên `__Host-ahub_web_*`, giới hạn header Cookie 8 KB, và bỏ mọi `Set-Cookie` có `Domain=` trong response của Studio |
| Cookie admin portal `cfh_<realm>_admin` (Path=/admin, không `__Host-`, portal/app.py:~1137) bị che | Đổi sang `__Host-` trên host portal, kiểm path phía server |
| Studio bị chiếm cài service worker bền trên chính origin của nó | Router bỏ header `Service-Worker-Allowed` và từ chối request có `Service-Worker: script` |
| Studio bị chiếm bỏ header bảo mật | Router luôn ép HSTS, `X-Frame-Options: DENY`, COOP, `nosniff` |
| PDF inline không có sandbox (web/file_pages.py:148-149) | Thêm `RAW_CSP` sandbox cho PDF |
| Dò ID / trang giả trên host `st-` bên cạnh | ID có 50 bit ngẫu nhiên. 404 đồng nhất cho mọi ID không hợp lệ. Portal là lối vào duy nhất được quảng bá |
| Header giả mạo IP | Router bỏ `X-Forwarded-*`/`Forwarded` do client gửi, tự đặt `X-Forwarded-Proto` và chuyển `CF-Connecting-IP` |
| Agent gọi thẳng router hoặc Studio khác | Sandbox đã chặn TCP localhost. Thêm `router_port`, `router.db`, log router vào denyRead/denyWrite và `sensitive_regions`. `cfharness realm router` thành forbidden với agent |

**Mất đi so với subdomain theo slug:**
- URL không còn dễ đọc (`st-k7m2…` thay cho `ten-dep`).
- Router thành thành phần tin cậy mới, nằm trên đường đi của mọi Studio.

**Được thêm:**
- Studio không còn khả năng chiếm hay xoá CNAME của app khác.
- Mỗi lần tạo hoặc xoá Studio không còn khởi động lại tunnel.
- Cookie phiên thành `__Host-`.
- Token gắn với `sid`.
- Đóng lỗ PDF inline.

**Rủi ro vẫn còn với `*.<zone>`:** Studio vẫn cùng site với các app không liên quan trên cùng zone. Một Studio bị chiếm có thể đặt cookie `Domain=<zone>` lên các app này. Tình trạng này đã tồn tại với `<slug>.<zone>`; refactor không làm nặng thêm. Chỉ domain riêng mới đóng hẳn được (Câu hỏi 1).

## Vận hành

**Cài đặt một lần cho mỗi realm**, do người làm, admind không bao giờ làm việc này:
1. Chạy `cfharness realm dns-wildcard --check <realm>`. Lệnh chỉ đọc: báo zone đã có bản ghi `*` chưa, liệt kê các bản ghi tường minh hiện có, và xác nhận không có bản ghi `st-*`.
   - Nếu zone đã có `*`: **dừng**, chuyển sang phương án domain riêng.
2. Thêm CNAME proxied `*.<studio_suffix>` → `<tunnel_id>.cfargotunnel.com` bằng tay trên dashboard, hoặc bằng `cloudflared tunnel route dns <tunnel> '*.<suffix>'` **không có `--overwrite-dns`**. Gỡ gợi ý `--overwrite-dns` ở ops_realm_admin.py:225.
3. Thay file ingress của realm bằng ba luật (portal, wildcard → router, 404). Chạy `cloudflared ingress validate`, rồi kickstart tunnel **một lần**.
4. Cài LaunchDaemon của router.

**Bảo đảm cho domain không liên quan:**
- Không đường code nào của Studio còn import `admind/cloudflare.py` hay `domain_steps.py`. Một test quét mã nguồn sẽ chặn việc này.
- Bản ghi tường minh luôn thắng wildcard trong DNS, nên `tools.`, `viecnhom.`, `bbvilla.`, `vb.`, `anh.`, `lamlinh.`, `tat.`, `hub.` không đổi.
- Nhánh apex/landing bị xoá khỏi `HostRouter` của portal (portal/app.py:134-157, 190). Ingress không có luật apex. Vì vậy apex cchchn.com không bao giờ tới hub, kể cả khi cấu hình sai.
- Tunnel của các app khác không bị đụng tới.

**Thay đổi hành vi trên toàn zone:** tên không tồn tại trong zone sẽ resolve tới router và nhận 404, thay vì NXDOMAIN. Cần kiểm `_dmarc`, SPF và MX là bản ghi tường minh. App mới vẫn cần bản ghi tường minh như trước.

**Dọn Studio cũ (một lần):** lệnh `cfharness realm decommission-hostnames --realm <id>`.
- Mặc định chạy thử (dry-run). Chỉ ghi khi có `--write`.
- Chỉ xoá CNAME theo `dns_record_id` đã lưu, và chỉ khi target đúng `<tunnel_id>.cfargotunnel.com` của realm. **Không bao giờ khớp theo tên.**
- Gỡ host khỏi ingress trong một lần sửa, kèm một lần kickstart.
- Ghi lại `public_origin`/`studio_id` của từng hub.

**Giám sát:**
- Bỏ `hub_without_domain`, `orphan_ingress`, `check_domains` cho Studio realm (admind/health.py:49-126).
- Thêm các kiểm tra: router sống; wildcard resolve đúng; probe `st-<id đã biết>` trả 200 và id ngẫu nhiên trả 404; cổng của từng Studio `ready` có trả lời trên loopback.
- Log của router chỉ ghi metadata: `studio_id`, status, bytes, thời gian.
- Theo dõi số kết nối SSE đồng thời và nâng `NumberOfFiles` của LaunchDaemon router.

**Rollback:**
- Router lỗi: sửa ingress về luật portal và kickstart tunnel. Studio tạm không vào được, portal vẫn chạy.
- Rollback code: hub Studio chỉ đọc khoá cấu hình, nên có thể quay về bản trước nếu cần.
- Không có tương thích ngược với slug, đúng như chủ repo yêu cầu.
- Không có bước nào cần khôi phục DNS của app khác, vì không bước nào chạm tới chúng.

## Thay đổi code theo module

**Xoá**
- `admind/studio_jobs.py:109-111,156-159`: bỏ `DomainStep`, `HttpsCheck` khỏi `studio.create` và `RevokeDomains` khỏi `studio.delete`.
- `admind/lifecycle.py:228-256,270-285,412-424`: xoá các bước domain trên.
- `admind/ops_realm.py:88-140`: bỏ kiểm slug/`reserved_labels`, yêu cầu `zones.cf_zone_id` (:103-105), `check_sub`, `fqdn`, insert/delete `domains` (:125-133), params `fqdn|domain_id|slug`. Bỏ `confirm_slug` (:243-255).
- `admind/health.py:49-126`, `admind/ops_realm_admin.py:201-256`: bỏ các view và kiểm tra dựa trên `domains.sub` cho Studio realm.
- `portal/service.py`: `slug_check` (:460-477), `studio_by_slug` (:420-421).
- `portal/app.py`: `/studios/check` (:589-595), nhánh apex/landing (:134-157, 190).
- `realm/ids.py:16,43-45`: `SLUG_RE`, `valid_slug`.
- `realm/config.py:39-40,165-168`: dùng `RESERVED_LABELS` cho Studio.
- `web/portal.py:111-116`: `slug_of`.

**Sửa**
- `realm/store.py`: migration bỏ `slug`, `hub_ref` và index `studios_hub`; thêm `web_port`.
- `realm/config.py`: thêm `studio_suffix`, `router_port`.
- `realm/install.py:55-59`: template ingress gồm portal, wildcard và 404; sinh plist router.
- `admind/ops_realm.py`: mọi op `realm.*` tra theo `studio_id` (:41-46). `studio_create{studio_id, name, owner}` trả `{os_user, web_port, hub_id}`. `studio_list` trả `studio_id`/`state` (:148-154).
- `admind/lifecycle.py:151-153` (ConfigStep): `web.public_origin = studio_origin(studio_id, suffix)` và `web.portal.studio_id`.
- `admind/studio_jobs.py:91-102` (PortalConfigStep): thêm `studio_id`.
- DoctorStep: chỉ `local_probe` với Host đã tính.
- Allowlist cấu hình `ops_lifecycle.py:399`: thêm `web.portal.studio_id`.
- `portal/service.py`:
  - `create()` lưu `web_port`/`hub_id`, không còn slug.
  - `enter()` trả action `studio_origin(id)+"/login/portal"` (:679).
  - `mint_handoff` thêm `sid` (:703-712).
  - Lời gọi admind (:620-651, :681-701) truyền `studio_id`.
  - Tick đọc `router_hints`.
- `portal/app.py`, `portal/members.py:75-77,314-315`, `portal/mailer.py:112-114`, các template `_studio.html`, `notice.html`, `invite_open.html`, `create.html:26`:
  - Route `{slug}` → `{studio_id}`.
  - CSP `form-action` theo `studio_origin` (:675-678).
  - Form tạo Studio chỉ hỏi tên.
  - Xác nhận rời/xoá bằng cách gõ tên Studio.
  - Cookie admin đổi sang `__Host-` (:~1137).
- `portal/handoff.py`, `studio/handoff.py`, `studio/service.py:130-177`: kiểm `sid == web.portal.studio_id`.
- `studio/service.py:390-413` (`validate_setting`): nhãn đầu của `public_origin` phải bằng `host_label(web.portal.studio_id)`.
- `web/portal.py:128-135`: `portal_url` = `<portal>/s/<studio_id>`. Thêm biến thể `static/handoff.js` cho domain riêng.
- `web/security.py:52-56`, `web/app.py:608,890`: cookie `__Host-ahub_web_<hash>` trên host public.
- `web/file_pages.py:148-149`: `RAW_CSP` cho PDF inline.
- `guard/runtime.py` và classifier: thêm deny cho `router_port`, `router.db`, log router; `cfharness realm router` thành forbidden với agent.

**Thêm**
- `realm/ids.py`: `host_label`, `studio_id_of_label`, `studio_origin`.
- `realm/router.py` + CLI `cfharness realm router`:
  - Parse Host, đọc DB read-only.
  - Proxy stream bằng httpx: body không buffer (tới `transfer.max_upload_mb`); SSE không timeout đọc và không gzip; báo hiệu ngắt kết nối từ client sang upstream.
  - Lọc cookie và `Set-Cookie`, chặn service worker, ép header bảo mật, 303/404/502.
- `realm/router_db.py`: bảng `router_hints`.
- CLI `cfharness realm dns-wildcard --check`, `cfharness realm decommission-hostnames`.
- Docs: viết lại `docs/dev-notes/plan-studio-portal.md` (§URL, §domain) và `studio-runbook.md`; thêm dòng vào CHANGELOG mục "Chưa phát hành".

## Lộ trình PR

| # | PR | Phạm vi | Test | Ước tính |
|---|---|---|---|---|
| 1 | **Định danh StudioId** | `realm/ids.py` (host_label…), migration `portal.db` (bỏ slug/hub_ref, thêm web_port), `sac.db` (`studio_id` NOT NULL UNIQUE), mọi op `realm.*` khoá theo `studio_id`, route/template/mailer của portal đổi sang `studio_id`, form tạo chỉ hỏi tên | `test_realm_ids` (ánh xạ hai chiều, regex), test portal/admind cập nhật, test xác nhận xoá bằng tên | 2 |
| 2 | **Gỡ domain khỏi vòng đời Studio** | Xoá DomainStep/HttpsCheck/RevokeDomains, insert `domains`, yêu cầu zone, `check_sub`; ConfigStep tính `public_origin` từ id; sửa health | Test quét mã nguồn: job `studio.*` không import `cloudflare`/`domain_steps`/`tunnel`; test job create/delete không gọi CF giả | 1 |
| 3 | **Router** | `realm/router.py`, plist, cấu hình `router_port`/`studio_suffix`, `router_hints`, template ingress | `tests/test_realm_router.py` với upstream giả: SSE, upload lớn stream, ngắt kết nối, `Set-Cookie Domain=` hiểm, `Service-Worker`, header giả, Host sai/hoa/`st-x`/`%2e`, Studio ngủ → 303, id lạ → 404 đồng nhất, kết nối bị từ chối → 502 + hint | 2.5 |
| 4 | **Handoff `sid` + cứng hoá cookie** | Claim `sid`, kiểm ở hub, `portal_url` theo id, cookie `__Host-` (hub và admin portal), `RAW_CSP` cho PDF, biến thể `handoff.js`, deny của sandbox/classifier | Test sai `sid`/`aud`/Host → từ chối; test token của A dùng cho B; test không GET nào ghi trạng thái; test PDF có sandbox; ca classifier | 1.5 |
| 5 | **Công cụ vận hành + docs** | `dns-wildcard --check` (chỉ đọc), `decommission-hostnames` (dry-run, khớp theo record id + target), runbook, CHANGELOG | Test decommission với CF giả: bản ghi cùng tên nhưng target khác thì không bị xoá; không có `dns_record_id` thì bỏ qua | 1 |
| | **Tổng** | | | **~8 ngày** |

PR1 và PR3 làm song song được. PR2 cần PR1. PR4 cần PR1 và PR3. Nghiệm thu thật (mỗi realm một lần): đặt wildcard, chạy decommission ở chế độ thử, đọc kế hoạch bằng mắt, rồi mới `--write`.

## Đã làm — PR1 (Định danh StudioId, nhánh `feat/studio-id`)

- `realm/ids.py`: `HOST_LABEL_RE` `^st-[a-z2-7]{10}$`, `host_label(id)` ↔ `studio_id_of_label(label)` (song ánh), `studio_origin(id, suffix)`
  (suffix = `zone` cho tới PR3 có `studio_suffix`); bỏ `valid_slug`. `RealmConfig.studio_origin(id)`.
- `portal.db` migration **v6**: dựng lại `studios` (SQLite không `DROP COLUMN` được cột UNIQUE) — bỏ `slug`/`hub_ref` + index `studios_hub`,
  thêm `web_port`; drop/tạo lại trigger "ít nhất một chủ" + index ô chủ. `PortalStore.migrate` tắt `foreign_keys` trong lúc chạy rồi
  `PRAGMA foreign_key_check` (lỗi → `StoreError`).
- CSDL admind migration **v7**: trigger `hub_users_realm_sid_ins|upd` — hub có `realm` BẮT BUỘC có `studio_id` (index UNIQUE đã có từ v5).
  Lệch plan: không đặt `studio_id NOT NULL` cho cả bảng — hub SAC/standalone không có Studio ID. `admind/db._split` tách câu bằng
  `sqlite3.complete_statement` (khối `BEGIN…END;` của trigger).
- admind: mọi op `realm.*` nhận `studio_id` (`StudioP`, pattern `RI.STUDIO_ID_PATTERN`); `realm_hub` tra `hub_users.studio_id` (hàng đã xoá
  vẫn đọc được — cổng chờ xoá xong), hệ khác/ID lạ = cùng `forbidden`. `studio_create{studio_id, name}` (không slug, không kiểm tên dành
  riêng — `st-…` không đụng tên của hệ), nhãn DNS = `host_label(id)`, trả `{job_id, studio_id, os_user, web_port, hub_id}`;
  `studio_delete{studio_id}` (bỏ `confirm_slug` — xác nhận bằng tên ở cổng); `import_existing{os_user, studio_id}` (cổng sinh ID);
  `import_scan` trả `host`; `claude_list` trả `studio_ids`.
- Cổng: bộ chuyển URL `{sid:studio_id}` (ID sai dạng → 404 trước handler); `/s/<id>`, `/studios/<id>/…`, `/admin/studios/<id>/…`; form tạo
  chỉ hỏi tên (bỏ `/studios/check`, `slugify` trong `portal.js`); thư "Studio đã sẵn sàng" link `/s/<id>`; filter Jinja `studio_host`.
  Xác nhận rời / gỡ Quản trị / chuyển chủ / xoá (Admin) = `security.name_matches` (NFC, gộp khoảng trắng, casefold, so hằng thời gian;
  tên rỗng không bao giờ khớp).
- Hub: `web/portal.studio_id_of(public_origin)` thay `slug_of` — `portal_url` = `<cổng>/s/<id>` (host không `st-…` → trang chủ cổng).
- Test: `tests/test_realm_config.py` (song ánh + regex + migration v6), `test_realm_admind.py` (v7, ID sai dạng/khoá cũ `hub_ref` → invalid),
  `test_portal_studio.py`, `test_portal_members.py` (xác nhận bằng tên), `test_admin_console.py`, `test_web_portal_login.py`.
- Còn lại / lệch: bước domain vẫn trong job (PR2 gỡ) nhưng nhãn = `st-<id>`; hub nhập giữ host cũ trong khi cổng trỏ `st-<id>` (cần PR3/PR5,
  ghi ở `studio-runbook.md` §8); hub suy Studio ID từ nhãn `public_origin` tới khi PR4 thêm claim `sid`; landing/apex chưa đổi.

## Đã làm — PR2 (Gỡ domain khỏi vòng đời Studio, nhánh `feat/studio-no-domain`)

- `admind/studio_jobs.py`: `studio.create` = os_user → realm_group → shared_install → **`StudioConfigStep`** → portal_config → launchd →
  manager → shared_dirs → **`StudioDoctorStep`** → finish (bỏ `DomainStep`/`HttpsCheck`); `studio.delete` bỏ `RevokeDomains`; `on_cancel`
  riêng (`_on_studio_cancel`, không đụng `domains`). `StudioConfigStep` (lớp con `ConfigStep`, `lifecycle.ConfigStep.sets()` tách ra để
  ghi đè) đặt `web.public_origin = RealmConfig.studio_origin(studio_id)` (TÍNH từ ID, không nhận từ tham số) + `web.portal.studio_id`.
  `StudioDoctorStep` chỉ `doctor` + `local_probe(web_port, st-<id>.<zone>)` — không dò HTTPS từ ngoài.
- `admind/ops_realm.studio_create`: bỏ yêu cầu `zones.cf_zone_id`, `check_sub`, insert `domains`, params `fqdn|domain_id`. Xung đột chỉ còn
  theo Studio ID / user macOS. `import_existing` vẫn ĐỌC `domains` (hub cũ có hostname riêng).
- `web.portal.studio_id`: mặc định `None` trong `config.DEFAULTS`, kiểm dạng ở `studio/service.validate_setting`, có trong `portal_cfg`,
  thêm vào allowlist `admind/ops_lifecycle.ADMIN_KEYS` (pattern `RI.STUDIO_ID_PATTERN`). Kiểm "nhãn đầu `public_origin` = `host_label(sid)`"
  để PR4 (cần đọc khoá khác của config).
- Health: `reconcile` không báo `hub_without_domain` cho hub thuộc hệ (`u.realm IS NULL`); `check_domains` vốn chỉ duyệt hàng `domains`.
  `realm.infra` chỉ còn liệt kê hostname CŨ của hub nhập (trang Admin › Hạ tầng đổi chữ tương ứng). Portal: bước tiến độ "Mở địa chỉ trên
  Internet" → "Khởi động Studio" (launchd + shared_dirs).
- `admind/cloudflare.cname_upsert(…, record_id=)`: CNAME khác đích chỉ được sửa khi là bản ghi admind đã tạo (`record_id` = `domains.dns_record_id`
  đã lưu, hoặc comment `cfharness SAC`); CNAME của người/app khác hay loại khác → `CloudflareError`, không ghi. `DnsCreate` truyền
  `dns_record_id`. Module `cloudflare`/`domain_steps`/`tunnel` giữ cho hub standalone.
- Test `tests/test_studio_no_domain.py`: quét mã nguồn `studio_jobs.py`/`ops_realm.py` + mọi lớp (cả lớp cha) của bước trong job `studio.*`/
  `user.suspend|resume` (không import `cloudflare|domain_steps|tunnel|ops_domains`, không ghi bảng `domains`); chạy vòng đời tạo → ngủ →
  thức → khoá → mở → xoá + huỷ với Cloudflare giả nổ ở mọi lời gọi và import module tên miền bị chặn; `cname_upsert` với transport giả.
- Còn lại / lệch: Studio mới tạo chưa vào được từ Internet cho tới PR3 (wildcard + router); xoá Studio NHẬP để lại hostname cũ (dọn bằng
  `domain.revoke` của SAC hoặc PR5); gợi ý `--overwrite-dns` trong `realm.infra` (hub nhập) để PR5; `DnsDelete` (hub standalone) vẫn khớp
  theo tên + đích `*.cfargotunnel.com` — PR5 thêm khớp theo record id cho `decommission-hostnames`.

## Đã làm — PR3 (Router, nhánh `feat/studio-router`)

- `realm/config.py`: `studio_suffix` (mặc định = `zone`, cùng pattern zone; không được là host portal hay con của nó) + `router_port`
  (mặc định 0 = chưa cài router). `RealmConfig.studio_origin` dùng `studio_suffix` (StudioConfigStep/StudioDoctorStep/cổng/mail đi theo);
  `router_label` = `com.cfharness.router.<hệ>`. `check_disjoint`: `router_port`/`studio_suffix` không trùng, router không rơi vào dải
  cổng/cổng portal của hệ khác, suffix không lồng zone/suffix hệ khác. **Lệch plan:** `router_port` nằm NGOÀI `port_range` (như
  `portal_port`) — trong dải thì admind `_free_ports` có thể cấp trùng cho Studio; tuỳ chọn (0) để file cấu hình hệ cũ vẫn nạp được.
- `realm/router.py` (+ CLI `cfharness realm router <hệ> [--port --host --max-conns --max-body-mb]`, từ chối root/host không loopback/
  thiếu `router_port`/thiếu portal.db): ASGI thuần + `httpx2.AsyncClient` (fallback `httpx`). `PortalLookup` đọc `portal.db` `mode=ro`,
  cache 2 s chỉ cho `ready`. Host khớp chính xác `st-[a-z2-7]{10}.<suffix>` (chữ thường, không cổng), đường dẫn origin-form sạch (không
  `//`, `\`, ký tự điều khiển, đoạn `.`/`..` kể cả `%2e`) — sai/không có/`deleted|deleting|locked|failed` → CÙNG một 404 (từng byte);
  `sleeping|provisioning` → 303 `https://<portal>/s/<id>?next=` (next chỉ cho GET/HEAD + đường dẫn an toàn như `portal.security.safe_next`);
  `ready` mà `web_port` ngoài `port_range` → 502. Proxy: giữ Host, bỏ hop-by-hop (cả tên khai trong `Connection`), `X-Forwarded-*`,
  `Forwarded`, `X-Real-IP`/`True-Client-IP`/`Via`/`Expect`, header mặc định của httpx; đặt `X-Forwarded-Proto: https`; giữ `CF-Connecting-IP`;
  Cookie chỉ `__Host-ahub_web_*` (≤ 8 KB sau lọc, vượt → bỏ hết); `Service-Worker` → 403. Response: `aiter_raw` (không giải nén, không
  buffer), bỏ `Set-Cookie` có `Domain=`, `Service-Worker-Allowed`, `Server`/`X-Powered-By`; ép HSTS (`max-age=31536000`, không
  includeSubDomains), `X-Frame-Options: DENY`, COOP same-origin, `nosniff`; SSE thêm `X-Accel-Buffering: no`. SSE: `Accept-Encoding: identity`,
  không timeout đọc (request thường 300 s → 504). Thân request stream từ ASGI, trần `max_body_mb` (mặc định 4096 = `transfer.max_upload_mb`):
  Content-Length vượt → 413 trước khi đọc; chunked vượt → huỷ upstream + 413. Client ngắt → huỷ pump → `resp.aclose()` đóng kết nối upstream.
  Trần kết nối đồng thời theo Studio (64) → 503 + `Retry-After: 5`. Log chỉ `studio_id`/method/status/bytes/ms.
- `realm/router_db.py`: `router.db` (0600, `MIGRATIONS` v1 `router_hints(studio_id PK, stale_at)`), `RouterHints.mark_stale` (≤ 1 lần/30 s
  mỗi Studio) khi upstream từ chối kết nối, `clear` khi trả lời lại; `read_hints` (`mode=ro`) cho cổng. `PortalService.refresh_router_hints`
  (gọi trong `tick`) đối chiếu lại Studio `ready` có gợi ý mới với admind (`realm.studio_get`).
- `realm/install.py`: `router_plist` (user dịch vụ, `KeepAlive`, `NumberOfFiles` 8192, `Umask` 077), `ingress_template` = portal →
  `*.<studio_suffix>` → router → 404 (luật wildcard chỉ khi có `router_port`; không luật apex), `plan` thêm plist + lệnh nạp router,
  `apply(bootstrap_router=)` (CLI `realm init --bootstrap-router`); ingress đã có thiếu luật router → in "CẦN SỬA TAY", không ghi đè.
- Test `tests/test_realm_router.py`: router + upstream giả chạy thật trên loopback (uvicorn) — SSE không buffer/không timeout đọc/không gzip,
  ngắt kết nối lan sang upstream, upload lớn stream (upstream nhận mảnh đầu trước khi client gửi tiếp), 413, `Set-Cookie Domain=` hiểm,
  `Service-Worker`, header giả, Host sai/hoa/có cổng/`st-x`/`%2e`, đường dẫn `%2e%2e`, 404 đồng nhất, ngủ/đang tạo → 303, từ chối kết nối →
  502 + gợi ý, trần kết nối; `PortalLookup` chỉ đọc + cache; `router.db`; tick cổng đọc gợi ý; cấu hình/ingress/plist/CLI.
- Còn lại / lệch: router chỉ chuyển cookie `__Host-ahub_web_*` → hub phải đổi tên cookie phiên ở PR4 trước khi bật wildcard cho người dùng
  (ghi ở runbook §4b); WebSocket bị đóng (hub web dùng SSE); deny sandbox/classifier cho `router_port`/`router.db`/log router để PR4
  (`router.db`/log nằm trong `/var/db/cfharness-portal` — đã ∈ `realm.paths.PROTECTED_ROOTS`; `cfharness realm …` đã ∈ `HUB_HUMAN_ONLY_CLI`);
  kiểm sức khoẻ router/wildcard trong admind health + `dns-wildcard --check` để PR5.

## Đã làm — PR4 (Handoff `sid` + cứng hoá cookie, nhánh `feat/studio-handoff-sid`)

- Claim `sid` BẮT BUỘC: `portal/handoff.mint(…, sid=)` (Studio ID sai dạng → ValueError), `PortalService.mint_handoff` truyền `st["id"]`.
  Hub `studio/handoff.verify(…, studio_id=)` — sau `aud`: `sid` phải là chuỗi BẰNG HỆT `web.portal.studio_id` (thiếu `sid`, danh sách, khác
  hoa/thường, hub chưa có khoá → `bad_studio`, lý do mới trong `REASONS`); `HandoffClaims.sid`. `StudioService.portal_login`: thiếu
  `web.portal.studio_id` → `not_configured`. `realm.ids.valid_studio_id`/`studio_id_of_label` đổi sang `fullmatch` (`$` của `re` khớp trước `\n`).
- Kiểm chéo cấu hình: `studio.service.check_merged` gọi ở `Config.set` cho `web`/`web.public_origin`/`web.portal*` — có cả hai khoá thì nhãn
  đầu của host `public_origin` PHẢI là `host_label(studio_id)` (thứ tự `config set` tuỳ ý; sai → ValueError, không ghi).
  `PortalConfigStep` đặt thêm `web.portal.studio_id`; `realm.portal_enable` (hub NHẬP) đặt `web.public_origin = studio_origin(id)` TRƯỚC
  `web.portal.studio_id`, login_mode sau cùng, trả `origin` + `web_port` → `portal/admin.portal_switch` ghi `studios.web_port` (router định tuyến
  được hub nhập). Hệ quả: bật đăng nhập qua cổng cho hub nhập = chuyển hub sang `st-<ID>` (hostname cũ thôi được phục vụ — dọn ở PR5).
- `web/portal.py`: `PortalWeb.studio_id` (từ cấu hình) thay `studio_id_of(public_origin)` (đã xoá) — `portal_url` = `<cổng>/s/<studio_id>`.
- Cookie phiên hub: `WebState.session_cookie(host)` = `__Host-ahub_web_<hash>` trên host public (Secure, Path=/, không Domain), tên cũ trên
  `cfharness.localhost`; dùng ở middleware, `set_session_cookie` (`_login_ok`, trang handoff) và `/logout` (xoá kèm `Secure`). Cookie tên cũ
  trên host public không còn là phiên. Cổng: cookie quản trị `__Host-cfh_<hệ>_admin` (Path=/), `admin_path()` — chỉ đọc cookie này trên
  `/admin…` (`admin_cur`, `binding(admin=True)`).
- Biến thể tên miền riêng `web.portal.handoff_page` (mặc định false; `config.DEFAULTS`, `validate_setting` bool, `ADMIN_KEYS`): `/login/portal`
  → trang 200 `portal_handoff.html` (đặt cookie, `Referrer-Policy: no-referrer`, KHÔNG chứa khoá `k`) + `static/handoff.js` tự gửi form POST cùng
  origin tới `/login/portal/finish` → kiểm Origin = chính Studio + `Sec-Fetch-Site` same-origin + phiên portal + dấu chờ một lần ≤ 60 s
  (`Session.extra["portal_handoff"]`) → 303 `<đích>#k=…`. **Lệch plan:** plan viết `location.replace('/manager#k=…')` từ trang — làm vậy thì
  khoá `k` nằm trong HTML (trái WT-1); bước 2 POST cùng origin giữ khoá chỉ trong fragment của 303.
- `web/file_pages.py`: `RAW_PDF_CSP` = `sandbox allow-scripts allow-downloads; default-src 'none'; …; frame-ancestors 'none'` cho PDF inline —
  origin mờ, không `allow-same-origin`. **Lệch plan:** không dùng nguyên `RAW_CSP` (sandbox không script) vì trình xem PDF dựng sẵn của trình
  duyệt cần script; điều cần giữ là origin mờ. Chưa kiểm bằng trình duyệt thật — cần thử Chrome/Safari/Firefox trước khi phát hành.
- Guard: `realm.paths` thêm `log_file`/`is_realm_log`/`LOG_PATH_RE`/`protected_files()` (log launchd `/var/log/cfharness-{portal,tunnel,router}-<hệ>.log`
  của mọi hệ khai trên máy) → `classifier.admin_roots()` (sandbox denyRead/denyWrite + `permissions.deny` + quét Bash) và `admin_shared` (mẫu, cả hệ
  chưa khai). `realm.config.service_ports()` (cổng portal + router mọi hệ, cache 5 s) → `GuardContext.realm_ports`: Bash/WebFetch tới
  loopback:<cổng> = `admin_shared` (forbidden, ∈ `TRUST_NEVER_RULES`). `router.db` vốn trong `/var/db/cfharness-portal` (đã cấm);
  `cfharness realm router` = `HUB_HUMAN_ONLY_CLI["realm"]` (thêm ca vào `DESTRUCTIVE_BASH`).
- Test: `tests/test_web_portal_login.py` (sid sai/thiếu/hoa/`\n`, token của A ở B, hub chưa có studio_id, kiểm chéo `config set`, `portal_url`, tên
  cookie theo host, biến thể handoff_page), `tests/test_web_get_safe.py` (MỌI route GET của web hub, đã đăng nhập: không gọi method ∈
  `auth.all_mutating()`), `tests/test_web_files.py` (CSP PDF), `tests/test_guard_classifier.py` (router.db, log, cổng hệ, `realm router`),
  `tests/test_realm_config.py` (log vào sandbox/permissions.deny), `test_portal_studio.py` (claim `sid`, cookie quản trị), `test_realm_admin_ops.py`
  (`portal_enable` đặt origin + studio_id đúng thứ tự, trả web_port), `test_admin_console.py` (ghi `web_port`).
- Còn lại / lệch: GET của CỔNG vẫn có tác dụng phụ có chủ đích (`/s/<id>` đánh thức Studio đang ngủ + mint token, cần đăng nhập cổng) — test
  "không GET nào ghi" mới phủ web hub; nâng cấp phải đồng bộ cổng + hub (hub mới từ chối token thiếu `sid`); mọi phiên web public đăng nhập lại
  một lần (cookie đổi tên).

## Đã làm — PR5 (Công cụ vận hành + docs, nhánh `feat/studio-ops-tools`)

- `admind/ops_realm_dns.py` (thêm vào `OP_MODULES`), op `root_only` (chỉ root trên máy — token Cloudflare chỉ ở vault admind; user dịch vụ hệ,
  SAC đều `forbidden`):
  - `realmops.dns_wildcard_check{realm}` — CHỈ ĐỌC (`CloudflareAPI.dns_list`, GET phân trang, trần 5.000 bản ghi): `verdict` `ok` | `present` |
    `stop` (zone có `*.<suffix>` hoặc `st-*` không trỏ tunnel hệ → không ghi đè, dùng domain riêng), bản ghi tường minh dưới suffix, wildcard
    khác, MX/SPF/`_dmarc` tường minh, câu lệnh `cloudflared tunnel route dns <tunnel> '*.<suffix>'` (không cờ ghi đè) khi `ok`.
  - `realmops.decommission_plan{realm}` (đọc, audit) / `realmops.decommission_apply{realm}` (ghi, risk high — TỰ tính lại kế hoạch, không nhận
    danh sách từ người gọi). Hàng `domains` (chưa `revoked`) của hub thuộc hệ, mỗi mục ghi Studio ID, user macOS, `web.public_origin` (đọc bằng
    `cfharness config get` dưới user hub). Xoá DNS chỉ khi: có `dns_record_id` đã lưu, `CloudflareAPI.dns_get` theo ID trả đúng ID + đúng tên +
    CNAME + đích `<tunnel_id hệ>.cfargotunnel.com`. Không id → bỏ qua (không bao giờ tìm theo tên). Hub còn dùng hostname / không đọc được
    origin → bỏ qua. Apex/host cổng/wildcard → không bao giờ. Ingress: MỘT `TunnelConfig.apply` (validate → thay file + `.bak` → MỘT kickstart)
    TRƯỚC khi xoá DNS — lỗi ingress → dừng, không xoá gì; xoá xong → `domains.state='revoked'`.
  - Thêm (ngoài plan): bản ghi `st-<id>` tường minh (Studio tạo giữa PR1 và PR2, hub dùng đúng địa chỉ đó) dọn được, nhưng CHỈ khi luật ingress
    `*.<suffix>` → router và CNAME wildcard → tunnel hệ đều đã có (kiểm wildcard đọc theo tên — chỉ để kiểm, xoá vẫn theo ID).
- CLI `cfharness realm dns-wildcard <hệ> --check` (mã thoát 3 khi `stop`) và `cfharness realm decommission-hostnames --realm <hệ> [--write]` —
  chỉ root, gọi admind qua socket (CLI không tự gọi Cloudflare); `--json` in nguyên kết quả.
- `realm.infra` (Admin › Hạ tầng): bỏ gợi ý `cloudflared tunnel route dns --overwrite-dns …` cho hub nhập; thay bằng 3 bước (bật đăng nhập qua
  cổng → `decommission-hostnames` chạy thử → `--write`).
- Docs: `studio-runbook.md` viết lại §4 (hai bản ghi DNS một lần: `hub.` + `*.<suffix>`; không bao giờ apex; `dns-wildcard --check` trước),
  §8/§8b (nhập hub → chuyển sang `st-<ID>` → dọn hostname cũ), §10 (rollback không còn `--overwrite-dns`); ghi chú PR5 + sơ đồ trong
  `plan-studio-portal.md`; AGENTS.md mục S1.
- Test: `tests/test_realm_dns_ops.py` (CF + runner giả): kiểm chỉ đọc (không ghi DNS/lệnh), `*` lạ → `stop`, `present` + `st-*`; decommission chạy
  thử không ghi gì; `--write` chỉ xoá đúng record id + đích tunnel hệ (cùng tên khác đích / không id / record đổi tên → còn nguyên; app khác +
  apex không đụng), một validate + một kickstart, idempotent; ingress lỗi → không xoá DNS; apex/host cổng không bao giờ; `st-<id>` cần wildcard;
  root only; CLI chạy thử → `--write`, cần root; `realm.infra` không còn `--overwrite-dns`.
- Còn lại / lệch: kiểm sức khoẻ router/wildcard trong admind health (giám sát §Vận hành) chưa làm; nhánh trang giới thiệu apex trong
  `portal/app.HostRouter` vẫn còn trong code nhưng không tới được (ingress không có luật apex); `DnsDelete` của hub standalone vẫn khớp theo tên +
  đích `*.cfargotunnel.com` (ngoài phạm vi hệ).

## Sửa sau rà soát cả chồng (trên nhánh `feat/studio-ops-tools`)

Nhánh dưới không rebase được → mọi sửa nằm ở nhánh trên cùng:
- **Hub nhập trước chồng bị kẹt** (sac.db `realm` có mà `studio_id` NULL — trigger v7 không đụng hàng cũ, mọi op `realm.*` khoá theo studio_id
  → `forbidden`; `import_scan` cũ chỉ liệt kê `realm IS NULL`): `realm.import_scan` trả thêm hàng `relink: true` + `hub_id` cho hub cùng hệ
  thiếu studio_id; `realm.import_existing` nối lại không cần tên miền cũ trong sac.db; portal `import_hub` khớp Studio nhập sẵn có theo `hub_id`
  → dùng lại Studio ID (không tạo Studio mới, giữ chủ/thành viên), audit `admin.studio_relink`, tuỳ chọn bật lại đăng nhập qua cổng.
- `PortalService.refresh` bù `studios.web_port` từ `realm.studio_get`; `enter` từ chối handoff (`unavailable/no_web_port`) khi Studio `ready`
  vẫn thiếu cổng (router chắc chắn 502).
- Trang đánh thức giữ `next` (qua `safe_next`) cho `data-next` + nút thử lại — link sâu router gửi về cổng không bị mất.
- Chữ `admin/import.html`, `progress.html` không còn nói "địa chỉ = tên miền cũ" / "trả lại địa chỉ"; bỏ hằng chết `REALM_CLI_REASON`
  (`cfharness realm …` đã chặn qua `HUB_HUMAN_ONLY_CLI["realm"]`).
- Test: `tests/test_realm_admin_ops.py::test_realm_import_relink_stranded_hub`, `tests/test_admin_console.py::test_import_relink_stranded_hub_keeps_studio`,
  `tests/test_portal_studio.py::test_waking_keeps_deep_link_next|test_refresh_backfills_web_port_and_enter_refuses_without_it`.

## Rủi ro & câu hỏi cần chủ repo chốt

1. **`studio_suffix`: dùng `*.<zone>` hay một domain đăng ký riêng?**
   - Domain riêng đóng hẳn rủi ro cookie cùng site với app không liên quan và với portal, nhưng tốn một domain cho mỗi realm và cần thêm `handoff.js`.
   - **Mặc định đề xuất:** `*.<zone>` cho tt. Với cc, dùng domain riêng nếu zone cchchn.com đã có bản ghi `*`, hoặc nếu chủ repo muốn tách khỏi website apex.
2. **Zone đã có bản ghi wildcard chưa?** Nếu có thì không dùng được `*.<zone>`. **Mặc định:** chạy `dns-wildcard --check` trước. Gặp wildcard sẵn có thì tự động chuyển sang Câu hỏi 1 (domain riêng). Không bao giờ ghi đè.
3. **Router chạy tiến trình riêng hay chung tiến trình portal?** Chung tiến trình thì bớt một LaunchDaemon và một cổng, nhưng response của Studio (có thể độc hại) sẽ được xử lý trong tiến trình giữ khoá ký. **Mặc định:** tiến trình riêng.
4. **Studio đang ngủ khi bị truy cập trực tiếp:** trả 303 về portal (lộ rằng id tồn tại) hay 404? **Mặc định:** 303. ID có 50 bit ngẫu nhiên và portal đòi đăng nhập trước khi đánh thức.
5. **Tên không tồn tại trong zone trả 404 thay vì NXDOMAIN:** chấp nhận không? **Mặc định:** chấp nhận, sau khi kiểm `_dmarc`/SPF/MX là bản ghi tường minh.
6. **Studio realm đang chạy:** dọn bằng `decommission-hostnames` hay tạo lại từ đầu? **Mặc định:** dùng `decommission-hostnames`, chạy thử trước và duyệt từng bản ghi.
7. **Desktop app (C1/C5) và admin directory:** vẫn liệt kê Studio với origin `st-…`? **Mặc định:** có. `admin_directory` giữ quy tắc "có `public_origin`" (admin_directory.py:97-108), không cần sửa thêm.
8. **Router là điểm chịu lỗi chung (SPOF) cho mọi Studio của realm.** **Mặc định:** launchd `KeepAlive`, giới hạn kết nối theo Studio (ví dụ 64), và cảnh báo qua kênh admin khi router không có trong health check.
9. **Hub standalone cũ (user macOS riêng, subdomain riêng):** giữ nguyên hay xoá luôn `domain_steps.py`/`cloudflare.py`? **Mặc định:** giữ module cho hub standalone, chặn bằng test để code realm không gọi tới. Thêm kiểm tra trong `cname_upsert` để từ chối ghi đè CNAME mà nó không tạo.

## Đã chốt (chủ repo, 2026-12-07)

Mọi câu hỏi ở mục trên theo **mặc định đề xuất**: `*.<zone>` cho tt (cc: kiểm `dns-wildcard --check`, có `*` sẵn → domain riêng);
router là tiến trình riêng; Studio ngủ → 303 về portal; chấp nhận 404 thay NXDOMAIN; dọn bằng `decommission-hostnames` (dry-run trước);
desktop/directory giữ quy tắc `public_origin`; router `KeepAlive` + trần kết nối + cảnh báo; giữ `domain_steps`/`cloudflare` cho hub
standalone nhưng `cname_upsert` từ chối ghi đè CNAME nó không tạo.
