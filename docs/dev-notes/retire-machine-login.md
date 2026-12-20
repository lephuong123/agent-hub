# Bỏ "Đăng nhập của máy" khỏi Tài khoản AI (2026-12-20, nhánh `feat/retire-machine-login`)

Quyết định của chủ repo (2026-12-20): hub KHÔNG BAO GIỜ dùng đăng nhập sẵn của user OS (`claude auth login` ở `~/.claude`,
`~/.codex`, `~/.grok`, `~/.gemini`, hay khoá API/token xuất trong env của daemon). Mọi run cloud chạy bằng tài khoản người thêm
trong hub và bấm **Dùng**. Phạm vi: Claude + Codex + Grok + Gemini. Hub đang dùng đăng nhập của máy bị đăng xuất ngay khi lên
bản mới (run đang chạy bằng đăng nhập của máy bị dừng), việc đang chờ đứng chờ tới khi người thêm + chọn tài khoản.

Không đổi: không bao giờ chạy `claude auth logout`, không xoá `~/.claude`/`~/.codex`/`~/.grok`/`~/.gemini` (hub chỉ thôi dùng);
KHÔNG tự đổi tài khoản (thêm tài khoản ≠ dùng); hub Studio/portal không có "đăng nhập của máy" nên không ảnh hưởng.

## Cơ chế

| Lớp | Chỗ | Hành vi |
|---|---|---|
| Spawn `claude` | `runtime/claude_cli.py` `_run_env`, `auth_status`, `login_available`, `oneshot` | Không có token hub (`has_hub_credential`: CHỈ file secret, không env) → `AccountRequired` (`ArgvError`, `fail_code=account_required`), không spawn. `child_env`/`_run_env` gỡ `MACHINE_CRED_ENV` (`CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_USE_BEDROCK|VERTEX`…) kể cả từ `env_extra` |
| Spawn codex/grok/gemini | `runtime/accounts.py`, `rpcbase._env`, `acp.py`, `gemini.py` | Không có tài khoản đang dùng → `RuntimeAccountRequired`; env gỡ khoá theo loại (`OPENAI_API_KEY`, `XAI_API_KEY`, `GEMINI_API_KEY`…); bỏ dự phòng `~/.grok`, bỏ `prepare_machine_home` (gemini) |
| Hàng đợi | `runs.py` | `auth_block` TÍNH (không lưu): chưa có tài khoản Claude → `{account_required: True, …}` → mọi chỗ đọc `auth_block` sẵn có tự chặn (việc nền bỏ lượt). `submit` chỉ chặn agent claude (cloud, không runtime khác); run đã xếp hàng đứng `queue_wait=account_required`, có tài khoản là chạy |
| Dispatcher | `dispatch/dispatcher.py` | Task gặp `account_required` → `ready` + `wait_reason=account_required` (không `blocked`) |
| Tài khoản | `accounts/service.py`, `runtime/accounts.py` | `machine` bị từ chối ở use/rm/get/check/claudeai_* (`HubError -32602 data.account_required`); con trỏ cũ `machine` đọc là None; token trong env daemon không bao giờ thành tài khoản "Mặc định" (`drop_env_token` mỗi lần attach) |
| Dọn một lần | `accounts/retire.py` | `retire_state` (attach): xoá con trỏ machine (Claude + runtime), cache claude.ai/kiểm tra của machine, symlink credential máy trong `runtime-homes/gemini` (file gốc giữ nguyên) → `hub_state accounts.machine_retired`. `retire_notify` (`Hub.start`, một lần): nếu thiếu tài khoản cho agent đang có → dừng run cloud đang chạy, audit + event `account.machine_retired{claude, runtimes, stopped_runs}` + `auth.blocked{account_required}` (Telegram/Slack/web) |
| Bề mặt | web (`base.html` banner, `_accounts.html`, `_runtime_accounts.html`, popup), Telegram/Slack, `hub doctor`, `cfharness doctor`, takeover | Bỏ hàng "Đăng nhập của máy"; chữ cố định "Cần đăng nhập tài khoản Claude — hub không dùng đăng nhập sẵn của máy nữa"; connector claude.ai chỉ theo tài khoản đang dùng; takeover không có token → lỗi rõ |

## Test
`tests/test_retire_machine_login.py` (đỏ → xanh: không spawn, env bị gỡ, submit/hàng đợi/spawn gate, dùng tài khoản thì chạy
tiếp, ollama không cần tài khoản, runtime codex/grok/gemini, dọn + báo một lần, im lặng khi đã có token).
Bộ test chung đặt `CFHARNESS_TEST_MACHINE_LOGIN=1` (conftest; chỉ có hiệu lực khi `CFHARNESS_TESTING=1`) để các test cũ
không phải thêm tài khoản — test của tính năng này gỡ biến đó.
