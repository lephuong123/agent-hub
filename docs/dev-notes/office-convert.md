# Chuyển đổi Office cho agent: dịch vụ dùng chung của máy + tool `office_convert`

## Sự cố (2026-12-01)

Điều phối viên trả lời người dùng: "Đổi Word/Excel sang PDF: **Không được** — LibreOffice bị môi trường chạy của Claude chặn và
treo". Cùng lúc máy có hàng chục tiến trình `soffice` của `cchcadmin` treo 8–14 ngày (`-env:UserInstallation=file:///tmp/claude-504/…`).

## Nguyên nhân gốc (đã tái hiện trên máy, LibreOffice 26.2.4, Claude Code 2.1.333)

1. **Sandbox Seatbelt của Claude Code chặn WindowServer.** LibreOffice bản macOS chỉ có plugin VCL `osx` (không có `svp`), nên
   `--headless` vẫn chạy `NSApplicationMain` → chờ "đã khởi động xong" mà không bao giờ tới vì lookup mach
   `com.apple.windowserver.active` bị từ chối (log: `Connection Invalid error for service com.apple.hiservices-xpcservice`).
   Lấy mẫu stack (`sample`): luồng chính đứng ở `-[NSApplication run]` → `mach_msg2_trap`. `SAL_USE_VCLPLUGIN=svp` không giúp.
2. **Socket IPC cố định ở `/tmp`.** LibreOffice kiểm `access("/tmp", W_OK)` rồi bind `/tmp/OSL_PIPE_<uid>_SingleOfficeIPC_<băm>`
   (không đổi chỗ được; không theo `TMPDIR`). Sandbox chỉ cho ghi `/tmp/claude-<uid>` → không có pipe → thoát mã 0 mà không chuyển.
   Mở riêng WindowServer mà thiếu điểm này: "thành công" giả, không có tệp.
3. **Hub chạy dạng LaunchDaemon (miền system, user không đăng nhập GUI)** — mọi hub trừ hub của người đăng nhập console. Mô phỏng
   bằng `sandbox-exec` chỉ chặn `com.apple.windowserver.active`, NGOÀI sandbox Claude: soffice vẫn treo. Tức là mở sandbox cũng
   không cứu được các hub này.
4. **Tiến trình mồ côi.** `/opt/homebrew/bin/soffice` là `/bin/sh` gọi binary thật (không `exec`). Bash tool hết giờ giết nhóm
   tiến trình của lệnh, nhưng `sh` + `soffice` còn lại treo mãi (ppid 1).

Thử nghiệm sandbox (claude -p, haiku, `sandbox.enabled`): cần ĐỦ cả `network.allowMachLookup: ["com.apple.windowserver.active"]` +
`filesystem.allowWrite: ["/tmp"]` + `network.allowUnixSockets: ["/tmp"]` mới ra PDF — bỏ hướng này vì mở Unix socket trong `/tmp`
cho agent = thoát sandbox (vd socket tmux `/private/tmp/tmux-<uid>/default`), và vẫn không chạy được ở hub LaunchDaemon.

## Cách sửa (chủ repo chọn 2026-12-01: "bộ chuyển đổi dùng chung")

```
agent ──tool hub-self office_convert──▶ daemon hub (officeself.call, NGOÀI sandbox run)
        ──Unix socket <thư mục chung>/office/convert.sock──▶ cfharness office serve (LaunchAgent, phiên GUI console)
        ──sandbox-exec──▶ soffice (khe + profile riêng, hạn giờ, giết cả nhóm)
```

- `office/server.py`: kiểm uid ngang hàng (mặc định tài khoản người uid ≥ 500, hoặc `--allow-users`); mỗi việc một thư mục 0700
  trong thư mục tạm riêng của user (ngoài `$HOME`), xoá ngay sau; `soffice` thật (không qua wrapper) với `start_new_session` →
  quá hạn `SIGKILL` cả nhóm + xoá profile khe. Profile Seatbelt (`seatbelt_profile`): không mạng trừ Unix socket, chỉ ghi thư mục
  việc + profile khe + nút `/private/tmp` + `OSL_PIPE_*`, không đọc `$HOME` (trừ `Library/Fonts`). Không nhận tệp macro
  (.docm/.xlsm/.pptm). Log chỉ metadata.
- `office/tools.py` (daemon): run phải `running`, tiến trình gọi phải thuộc chính run đó, run/agent chỉ đọc → từ chối; nguồn là
  tệp thường trong `runs.cwd` (cwd thật lúc spawn) hoặc `extra_write_roots`, không đi qua symlink, không thành phần ẩn (`.git`…);
  kết quả `<tên>.<định dạng>` cạnh nguồn, có sẵn thì cần `overwrite=true`, ghi tạm rồi `rename`, không ghi qua symlink.
- `guard/runtime.OFFICE_DISALLOWED_DARWIN`: trên macOS thêm `Bash(soffice:*)`… vào `--disallowedTools` (tắt:
  `guard.block_soffice false`) — agent bị từ chối ngay thay vì treo + để lại tiến trình.
- System prompt (macOS): khối "Office documents" qua `pdf_support.tools_note` (cùng chỗ khối PDF → ổn định theo máy).
- `cfharness hub doctor`: mục `office` (ping socket, cảnh báo khi không có).
- Tool chỉ có ở vai trò worker/lead (không reviewer/knowledge/learning/manager — điều phối viên giao việc cho agent).

## Cài đặt (một lần mỗi máy)

Người đăng nhập console (ở máy này: phuonglq):

```bash
brew install --cask libreoffice          # nếu chưa có
cfharness office install-agent           # xem plist
cfharness office install-agent --write   # ghi ~/Library/LaunchAgents/com.cfharness.office.plist + launchctl bootstrap gui/<uid>
cfharness office status                  # từ bất kỳ hub nào trên máy
```

Socket mặc định `/Users/Shared/cfharness/office/convert.sock` (thư mục 0755, socket 0666 — quyền thật là kiểm uid). Thư mục chung
không ghi được → `install-agent` in lệnh `sudo mkdir/chown`. Dịch vụ phụ thuộc phiên GUI còn đăng nhập: người đăng xuất → mọi hub
báo "converter unavailable" (agent báo lại người, không thử lại).

## Giới hạn / việc dở

- Tiến trình `soffice` mồ côi cũ của user khác (vd `cchcadmin`) phải dọn bằng tay (`sudo pkill -u cchcadmin -f LibreOffice.app`).
- Test (`tests/test_office_convert.py`) dùng `soffice` giả; đã kiểm bằng LibreOffice thật (docx→pdf/txt, csv→xlsx/pdf) có seatbelt.
- Chưa có tool đọc PDF/ảnh tách từ trang; chỉ chuyển định dạng.
