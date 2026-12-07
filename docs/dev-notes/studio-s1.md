# S1 — Hạ tầng hệ (realm) cho Cổng đăng nhập + Studio

> **Cập nhật — plan-studio-id-routing PR1:** Studio không còn `slug`. Mọi chỗ `<slug>` dưới đây nay là Studio ID: link cổng `/s/<studio_id>`, `/studios/<studio_id>/…`; địa chỉ Studio `https://st-<10 ký tự của ID>.<zone>` (`realm.ids.host_label`/`studio_origin`); op `realm.*` khoá theo `studio_id` (bỏ `hub_ref`); xác nhận xoá/rời = gõ lại TÊN Studio. Chi tiết: `plan-studio-id-routing.md` § "Đã làm — PR1".
>
> **Cập nhật — plan-studio-id-routing PR2:** Studio KHÔNG còn tên miền riêng: job `studio.create|delete` không có bước DNS/ingress/tunnel/HTTPS, không ghi bảng `domains`, không cần zone trong SAC; hub được đặt `web.public_origin = https://st-<ID>.<zone>` + `web.portal.studio_id`. Mọi chỗ "CNAME + ingress trên tunnel của hệ" / "thu hồi tên miền" của Studio dưới đây đã bỏ (chỉ còn cho hub standalone). Chi tiết: `plan-studio-id-routing.md` § "Đã làm — PR2".

Kế hoạch: `docs/dev-notes/plan-studio-portal.md` (v3, Q1–Q13 đã chốt). S1 chỉ làm hạ tầng: chưa có portal web (S3), handoff (S2),
thành viên/quyền trong hub (S5/S6b). Không có template web nào trong S1, nên chưa chép CSS từ `design/studio-portal/`.

## Đã làm

| Module | Vai trò |
|---|---|
| `realm/paths.py` | `/etc/cfharness/realms/<id>.yml`, `/var/db/cfharness-portal/<id>/` (`portal.db`, `portal.lock`, `vault/`, `handoff.pub`). `PROTECTED_ROOTS` (kèm `/private/…`) cho guard. Test: `CFHARNESS_TESTING=1` + `CFHARNESS_TEST_REALM_ROOT` (conftest đặt về thư mục tạm cho cả phiên test) |
| `realm/config.py` | `RealmConfig` (pydantic, `extra=forbid`): id `^[a-z][a-z0-9]{1,7}$`, zone, `portal_host` (mặc định `hub.<zone>`, phải thuộc zone), `display_name` (không ký tự điều khiển/bidi), branding, `tunnel_id` (UUID), `port_range`, `portal_port` (ngoài dải), `os_user_prefix`, `service_uid` (< 500), limits. Đọc file `O_NOFOLLOW`, ≤ 64 KB, phải thuộc root + không g/o ghi (ngoài test). `check_disjoint`: hai hệ không chung zone/host/tunnel/ingress/cổng portal/uid, dải cổng không chồng, zone không lồng nhau |
| `realm/ids.py` | Studio ID `st_` + 10 base32 thường; user macOS = `<prefix>` + 10 ký tự đó (`sabcdefgh23`); account `acc_` + 16; slug 3–40, không `--` |
| `realm/keys.py` | Khoá Ed25519 handoff: khoá riêng trong `vault/` (Vault của admind, 0600), `handoff.pub` 0644, `kid` = 16 hex sha256(khoá thô). `ensure_handoff_key` idempotent (không bao giờ thay khoá đã có) |
| `realm/store.py` | `portal.db` riêng: migration `PRAGMA user_version` (append-only), mọi bảng §7 + `addons`/`account_addons` (§6b.2, danh mục `ADDON_CATALOG` đồng bộ từ mã, không ghi đè mặc định quản trị đã sửa), audit chuỗi băm (trigger append-only, `audit_verify`), trigger "Studio luôn còn ít nhất một chủ". Writer duy nhất = `flock` độc quyền trên `portal.lock` (`PortalBusy`); đọc = `mode=ro`. `create_realm_admin` → tài khoản `pending` + token kích hoạt một lần (DB chỉ giữ sha256, hạn 24 h, cấp lại thì vô hiệu link cũ) |
| `realm/install.py` | Kế hoạch cài: user dịch vụ ẩn `_cfh_p<id>` (dscl, UID cố định từ cấu hình, shell `/usr/bin/false`), nhóm Studio `cfh-realm-<id>`, thư mục dữ liệu 0700, plist portal (`UserName` user dịch vụ, loopback, `Umask 077`) + plist tunnel riêng `com.cfharness.tunnel.<id>` (cloudflared, file ingress riêng). `apply` (root): không ghi đè ingress đã có, portal CHƯA bootstrap mặc định |
| `realm/cli.py` | `cfharness realm init <hệ> [--write] [--bootstrap-portal] [--keys-only]`, `realm show [hệ]`, `realm admin-create <hệ> --name … (--email|--username)`. Chỉ hiện với root/user `_cfh_p*` (VIS); ∈ `HUB_HUMAN_ONLY_CLI` (`realm`, `portal`) |
| `admind/db.py` v5 | `hubs.realm`, `hub_users.realm`, `hub_users.studio_id` (unique khi chưa xoá) |
| `admind/dispatch.py`, `server.py`, `paths.py` | Uid user dịch vụ → hệ (`load_realms`: uid thật phải khớp `service_uid`, không bao giờ 0). Socket riêng mỗi hệ `<run>/cfharness-realm-<id>/admind.sock` (0660 root:<nhóm user dịch vụ>). `_handle_realm`: op `realm.*` CHỈ từ uid của hệ; uid của hệ CHỈ gọi được op `realm.*`; mọi kết quả (ok/denied/error) vào audit với actor `realm:<id>` |
| `admind/ops_realm.py` | `realm.studio_create|studio_list|studio_get|studio_suspend|studio_resume|studio_sleep|studio_wake|studio_delete|sessions_revoke|members_push|entitlements_push|set_portal_pubkey|import_existing|machine_stats`. Mọi op có `hub_ref` qua `realm_hub` → hub không thuộc hệ gọi (hệ khác, hub SAC, id lạ) = cùng một lỗi `forbidden` "không phải Studio của hệ này" |
| `admind/studio_jobs.py` | Job `studio.create` = bước `user.create` bỏ TOTP/token Claude/cài theo user, thêm `realm_group`, `shared_install` (liên kết `~/.local/bin` tới `/opt/cfharness`), `portal_config` (`web.login_mode=portal`, khoá công khai + kid + issuer của hệ, `runtime.default_provider=ollama`). `studio.sleep|wake|delete` |
| `admind/domain_steps.py`, `tunnel.py`, `lifecycle.py` | Job có `params.realm` → CNAME tới tunnel của hệ, sửa ingress của hệ, kickstart nhãn của hệ; LaunchDaemon chạy `/opt/cfharness/bin/cfharness` |
| guard | `classifier.admin_roots()` = thư mục chung quản trị + `PROTECTED_ROOTS`; rule `admin_shared` (forbidden, sticky, trust_full không gỡ) phủ dữ liệu + cấu hình hệ; sandbox denyRead/denyWrite + `permissions.deny` Read/Grep/Glob/Edit/Write |

Test: `tests/test_realm_config.py`, `tests/test_realm_admind.py` (FakeRunner/FakeCF/FakeMachine — không sudo/launchctl/dscl/cloudflared),
ca `DESTRUCTIVE_ADMIN_SHARED` + CLI người trong `tests/test_guard_classifier.py`, `tests/test_vis_scan.py` (ẩn `realm`).

## Lệch kế hoạch

- `hub_users.studio_id` thêm vào migration v5 (ngoài hai cột `realm`) để tra Studio ↔ hub không phải nhét vào `note`.
- `studios` không có `UNIQUE(owner_account_id)` thuần: thay bằng `owner_slot` + chỉ mục duy nhất một phần (`state != 'deleted'`) để addon
  `studio.max_owned` > 1 vẫn làm được; mặc định một ô.
- Tài khoản có thêm trạng thái `pending` và token `activate` (cho `realm admin-create`).
- User macOS của Studio sinh từ Studio ID (theo đề bài S1), không từ slug như một câu trong §3 của plan — đổi slug không phải đổi user OS.
- User Studio KHÔNG đặt `UserShell=/usr/bin/false` (tool Bash của claude cần shell); ẩn + mật khẩu ngẫu nhiên như `user.create`.
- Op realm bị từ chối kể cả khi gọi từ root/SAC Super Admin (MATRIX `"realm": {}`) — chỉ user dịch vụ của hệ.
- Tạo lại Studio cùng slug sau khi xoá: dòng `domains` đã `revoked` (giữ `UNIQUE(zone_id, sub)`) bị gỡ trong cùng transaction; lịch sử còn ở audit.
- `studio.create` không tạo điều phối viên (`create_manager=False`) — wizard trong hub lo.

## Việc dở (cho PR sau)

- `realm admin-create` khi portal đang chạy → `PortalBusy` (writer duy nhất). S3 cần kênh quản trị cục bộ qua portal.
- Plist portal được ghi nhưng không bootstrap mặc định — `cfharness portal serve` thuộc S3 (`--bootstrap-portal` khi đã có).
- Lệnh phía hub chưa có: `studio members-sync --stdin` (S5), `studio entitlements-sync --stdin` (S6b), `web sessions revoke --account` (S2).
  Op tương thích tiến: members/entitlements trả `failed` khi hub chưa nhận; `sessions_revoke` rơi về khởi động lại web (huỷ MỌI phiên — chặt hơn).
- `web.login_mode=portal` + `web.portal.*` mới chỉ được ĐẶT bởi job; hub chưa đọc (S2). Nếu khoá chưa có trong `config` phía hub thì
  `config set` có thể từ chối — cần thêm khoá vào `SAFE`/`SECURITY_KEYS` ở S2 trước khi chạy job thật.
- `realm.import_existing` không chuyển hostname sang tunnel của hệ (S7).
- `max_active_studios`, `signups_per_ip_day`, `sleep_after_days` mới chỉ là cấu hình — portal (S3/S8) áp dụng.
- Bản cài chung `/opt/cfharness` + `claude` dùng chung phải có trước (`docs/dev-notes/admin-users.md`, `--system-install`).
