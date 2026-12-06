"""Hệ (realm) — đơn vị độc lập của Cổng đăng nhập + Studio (docs/dev-notes/plan-studio-portal.md §2.1, dev-note studio-s1.md).

Mỗi hệ (`tt` = trungtamdhs.com, `cc` = cchchn.com) có: cấu hình `/etc/cfharness/realms/<id>.yml` (root 0644), user dịch vụ riêng
(`_cfh_p<id>`), thư mục dữ liệu riêng `/var/db/cfharness-portal/<id>/` (0700: `portal.db`, `vault/` khoá ký handoff Ed25519), tunnel
Cloudflare riêng, dải cổng riêng, nhóm macOS riêng (`cfh-realm-<id>`). Hai hệ KHÔNG dùng chung CSDL/khoá/cookie/tunnel.

- `paths.py` — đường dẫn HẰNG SỐ (test đổi qua `CFHARNESS_TEST_REALM_ROOT`), `PROTECTED_ROOTS` cho guard/sandbox.
- `config.py` — nạp + kiểm cấu hình hệ (`RealmConfig`), kiểm chéo giữa các hệ (`load_all`).
- `ids.py` — Studio ID (`st_` + 10 base32 thường), user macOS sinh từ Studio ID (§5.5).
- `keys.py` — khoá ký handoff Ed25519 (sinh, xuất khoá công khai, kid).
- `store.py` — `portal.db` (SQLite WAL, migration chỉ THÊM, khoá writer `portal.lock`), danh mục addon, audit chuỗi băm.
- `install.py` — kế hoạch cài user dịch vụ + LaunchDaemon portal/tunnel của hệ (mặc định chỉ in; `--write` cần root).
- `cli.py` — `cfharness realm init|show|admin-create` (chỉ người: ∈ HUB_HUMAN_ONLY_CLI, agent bị cấm).
"""
