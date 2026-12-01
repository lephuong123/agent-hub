"""Chuyển đổi tài liệu Office (Word/Excel/PowerPoint → PDF, …) cho agent — `docs/dev-notes/office-convert.md`.

Vì sao có gói này: LibreOffice bản macOS là app AppKit. Nó (1) phải kết nối được WindowServer của PHIÊN ĐĂNG NHẬP GUI và (2) phải
tạo socket IPC `OSL_PIPE_*` cố định trong `/tmp`. Sandbox Seatbelt của Claude Code chặn cả hai → `soffice --headless` treo vô hạn
trong `NSApplication run` (Bash hết giờ chỉ giết `/bin/sh` của wrapper Homebrew → `soffice` mồ côi treo mãi). Hub chạy dạng
LaunchDaemon (user không đăng nhập GUI) còn không có WindowServer → treo cả khi ngoài sandbox. Không có cờ nào của LibreOffice
đổi được hai điều đó (chỉ bản macOS có plugin VCL `osx`, không có `svp`).

Cách làm: MỘT dịch vụ chuyển đổi dùng chung chạy trong phiên GUI của người đăng nhập console (LaunchAgent), nghe Unix socket ở
`<thư mục chung>/office/convert.sock`; daemon của MỌI hub trên máy gọi nó thay agent (tool hub-self `office_convert` → RPC
`officeself.call`). Agent không bao giờ nói chuyện với dịch vụ (sandbox chặn Unix socket + denyRead thư mục chung).

| Module | Vai trò |
|---|---|
| `protocol.py` | Khung tin (độ dài + JSON + byte), định dạng cho phép, trần cỡ, đường dẫn socket mặc định — chỉ stdlib |
| `server.py` | `cfharness office serve`: kiểm uid ngang hàng, khe làm việc (profile LibreOffice riêng mỗi khe), chạy `soffice` dưới
  `sandbox-exec` (chỉ ghi thư mục việc, không mạng, không đọc `$HOME`), hạn giờ + giết CẢ nhóm tiến trình |
| `client.py` | `ping` / `convert` (đồng bộ, dùng trong thread) |
| `tools.py` | RPC `officeself.call` (daemon): ràng run, đường dẫn trong cwd của run, ghi kết quả cạnh tệp nguồn |
| `cli.py` | `cfharness office serve|status|install-agent` |
"""
