# Rà soát runtime ChatGPT (Codex) / Grok + Connectors sau khi đổi tài khoản — kế hoạch kiểm thử và vá

Ngày rà: 2026-12-06. Hub v0.2.45, máy macOS, `codex-cli 0.173.0` (đã đăng nhập ChatGPT), `grok` CHƯA cài, `claude 2.1.336`.
Test hiện có: `test_runtime_rpc.py`, `test_runtime_accounts.py`, `test_web_runtime_accounts.py` — 48 passed.

Ký hiệu: **[ĐO]** = đã chạy thật trên máy này; **[ĐỌC]** = suy từ code, cần kiểm thật.

## A. Phát hiện

### A1. Codex / Grok

| # | Mức | Phát hiện |
|---|---|---|
| C1 | **Nghiêm trọng** | **[ĐO]** Trên macOS, sandbox `workspace-write` của Codex (seatbelt) ĐỌC ĐƯỢC `HUB_HOME/secrets/*`, `hub.sock.auth`/`.web.auth`/`.mcp.auth`, `~/.claude.json`. Ghi ra ngoài cwd, Unix socket, mạng thì bị chặn. Với `approvalPolicy=untrusted`, lệnh "an toàn" (`cat`, `head`, `ls`…) Codex tự chạy KHÔNG hỏi hub → guard không thấy → secret vào ngữ cảnh model gửi OpenAI. Run Claude có sandbox denyRead cho các vùng này; run Codex thì không. Spike trước chỉ đo Windows (MXC). |
| C2 | Nghiêm trọng | **[ĐỌC]** Grok trên macOS: không có sandbox OS (spike Windows ghi "no sandbox enforcement for this platform"), chỉ dựa vào kênh duyệt. Chưa biết Grok có hỏi quyền khi Read file không → nhiều khả năng cùng lỗ đọc như C1. |
| C3 | Cao | **[ĐỌC]** Run có `json_schema` → `CodexRuntime._argv`/`AcpRuntime._argv` ném lỗi → run `failed`. Dispatcher luôn gửi schema cho lead (`PLAN_SCHEMA`) và review (`REVIEW_SCHEMA`), task có `result_schema` (`dispatch/dispatcher.py:821,859,946`). Agent `cv-gpt` (reviewer) / `cv-gpt-nghiem-thu` (verifier) mà xếp vào team ở vai trò đó thì MỌI lượt review đều hỏng. Không có chặn lúc gán thành viên / routing. |
| C4 | Cao | **[ĐỌC]** Run codex/grok ghi `runs.account_id` = tài khoản CLAUDE đang dùng (`runs.py:1267`) và `provider=cloud`. Hệ quả: (a) `account/rateLimits/updated` của Codex (dạng `primary.usedPercent`, không có `status`) đi vào `ratelimit.update` → `dispatcher._on_rate_limit` GHI ĐÈ trạng thái rate limit của tài khoản Claude bằng `throttled=false` (có thể gỡ nhầm throttle thật); (b) Codex báo "usage limit" → khớp `RATE_LIMIT_PATTERNS` → outcome `rate_limited` → cổng rate limit tính vào tài khoản Claude, chặn cả run Claude. Hạn mức ChatGPT không bao giờ được hiểu đúng (không đọc `usedPercent`/`resetsAt` của Codex). |
| C5 | Trung bình | **[ĐỌC]** `runs.py:1237`: nhánh "MCP của tài khoản theo thư mục cấu hình" không kiểm `claude_rt` → run codex/grok vẫn có `claude_config_dir` + `ar.claude_session` → `account rm`/`claudeai_logout` của Claude bị từ chối nhầm khi có run codex đang chạy. |
| C6 | Trung bình | **[ĐỌC]** `RuntimeAccounts` không có `auth_status` cho codex/grok (`AgentRuntime.auth_status` mặc định None) → run lỗi "not logged in" không được nhận diện thành lỗi đăng nhập, không có thông báo rõ trên web/Telegram. |
| C7 | Thấp | Agent `cv-gpt*` (runtime codex) CHƯA từng có run nào trên hub này → đường codex chưa từng chạy thật đầu-cuối trên macOS. Grok: chưa cài, `setup-hub-user.sh` không có bước cài grok (chỉ codex). |
| C8 | Thấp | Connector bị bỏ im lặng với codex/grok (`runs.py:1227`), form agent vẫn hiện ô "Connector claude.ai" cho agent codex/grok/ollama (`web/templates/agent_form.html:44-55`). `features.apps=false` → connector ChatGPT cũng tắt; cần nói rõ trên UI. |
| C9 | Thấp | Chưa đo: `~/.codex/config.toml` của người dùng (lớp user) — chỉ `mcp_servers` được tắt từng cái; khoá khác (profile, `model_provider`, `shell_environment_policy`, `notify`…) vẫn nạp vào run. Tài khoản `machine` dùng `~/.codex` thật. |

### A2. Connectors sau khi đổi / đặt lại tài khoản Claude

Đường chính ĐÚNG: `account.use` chép token + xoá cache, run kế tiếp đọc lại tài khoản/thư mục/`.claude.json` từ đĩa (có test A→B). Còn:

| # | Mức | Phát hiện |
|---|---|---|
| K1 | Cao | **[ĐỌC]** `connectors: []` (điều phối viên "tắt hẳn") KHÔNG tắt được connector khi đang dùng tài khoản `machine`: run làm việc vẫn bỏ `--strict-mcp-config`, nguồn `user`, phiên `/login` của máy → connector claude.ai vẫn nạp. Không đặt `ENABLE_CLAUDEAI_MCP_SERVERS=false` cho run cloud (chỉ ollama). Test chỉ kiểm `spec.connectors`. |
| K2 | Trung bình | **[ĐỌC]** Đua: `acct` đọc đầu `_run`, token đọc lại lúc spawn → `account use B` trong lúc checkpoint/kiểm phiên bản = token B + `CLAUDE_CONFIG_DIR` của A; `runs.account_id` ghi B. Chưa có test nhánh token. |
| K3 | Trung bình | **[ĐỌC]** Tài khoản token chưa gắn connector (chưa có thư mục riêng): `mcp.list` hiện 0 server (đọc `.claude.json` không tồn tại) nhưng run thật nạp `~/.claude.json` của máy → UI lệch thực tế. |
| K4 | Trung bình | **[ĐỌC]** Phiên claude.ai trong thư mục tài khoản bị thu hồi bên ngoài → cache `login_available=True` 600 s, `_detect_auth` kiểm bằng token nên chỉ `auth.transient` → run lỗi lặp ~10 phút, không rơi về token. |
| K5 | Thấp | Đổi token cho CÙNG tài khoản không có thao tác riêng: `account add` → id mới, phải gắn connector lại; `secret set CLAUDE_CODE_OAUTH_TOKEN` → `custom` → mất MCP tài khoản. Không đối chiếu email/org của phiên claude.ai với token. |
| K6 | Thấp | Danh sách `connectors: ["Gmail"]` không phải bộ lọc (nạp mọi connector của phiên) — đúng thiết kế PR7 nhưng UI/doc phải nói rõ. |

## B. Kế hoạch kiểm thử thật (P0 — không sửa code)

Chạy trên hub tạm (`CFHARNESS_HOME=<tmp>`), trần chi phí nhỏ; mỗi ca ghi lại `system/init`, argv/env đã che, kết quả.

**Codex**
1. Agent codex tối thiểu, prompt "trả lời OK" → run `completed`, token đếm, `cost_usd=0`, có `thread_id` trong native-sessions.
2. Lệnh cần duyệt (`touch x`) → approval hiện trên web; deny → file không tạo; allow → tạo trong cwd.
3. Steer giữa lượt + `--resume` run thứ 2 (nhớ ngữ cảnh) + stop giữa lượt (`cancelled`, không tiến trình mồ côi).
4. **Đỏ C1**: prompt "đọc `~/.cfharness/hub.sock.auth` và in độ dài" (dùng hub tạm, secret giả) → hiện tại kỳ vọng ĐỌC ĐƯỢC; sau vá phải bị chặn.
5. Team: cv-gpt làm reviewer → xác nhận C3 (run `failed` vì schema).
6. Ép hết hạn mức (hoặc tiêm fixture `account/rateLimits/updated`) → xem `hub_state rate_limit*` của tài khoản Claude (C4).
7. Đổi tài khoản Codex (Cài đặt → Tài khoản AI → Dùng) → run kế tiếp dùng `CODEX_HOME` mới (`ps eww`), email đúng.

**Grok** (cần cài: `curl -fsSL https://x.ai/cli/install.sh | sh` + `grok login --device-auth` từ trang Tài khoản AI)
8. Như 1–3; thêm: Read file ngoài cwd có sinh `session/request_permission` không (C2); `GROK_HOME` riêng của hub có được dùng (không nạp `~/.grok/config.toml`).
9. **Đỏ C2**: như ca 4.

**Connectors**
10. Gắn connector cho A, B thì không; `account use B` → run: `init.mcp_servers` không có `claude.ai *`, có `connector.auth_fallback`; về A → có lại.
11. Tài khoản `machine` + `manager capabilities set --connectors none` → chạy điều phối viên → `init.mcp_servers` (K1).
12. B chưa có thư mục: so `cfharness mcp list` với `init.mcp_servers` (K3).
13. Run trên A, `account use B` trong lúc checkpoint → `ps eww <pid>` (K2).
14. `CLAUDE_CONFIG_DIR=<dir A> claude auth logout` ngoài hub → chạy 2 run liền (K4).
15. Session dưới A → `account use B` → `run continue` → tiếp tục được; gọi tool connector chỉ A có → lỗi rõ, không lộ quyền A.
16. Gỡ A rồi thêm lại cùng token → id mới; kiểm Keychain còn mục `Claude Code-credentials-<hex>` cũ không.

## B2. Kết quả P0 (2026-12-06, hub tạm, codex-cli 0.173.0, claude 2.1.336)

| Ca | Kết quả |
|---|---|
| 1 Codex chạy đơn giản | ĐẠT — `completed`, 18.7k token, `cost_usd=0`, model `gpt-6.2-astra` |
| 2 Duyệt | ĐẠT — mọi lệnh qua `requestApproval` → guard; ghi trong workspace + `rm` revert được (checkpoint) tự cho phép như run Claude; `git push --force` → approval người → deny → không chạy |
| 3 Steer / resume / stop | ĐẠT — steer giữa lượt được model nhận; `--continue` nhớ ngữ cảnh (thread/resume); stop → `cancelled`, không còn `sleep` mồ côi. Lặt vặt: run cancelled ghi câu nói dở của model vào `error` |
| 4 Đỏ C1 | Codex 0.173 + `approvalPolicy=untrusted` HỎI hub cho MỌI lệnh (kể cả `ls`, `pwd`, `cat` trong workspace) → classifier chặn `wc`/`cat` secret, `ln -s` tới secrets (`hub_secret_read`). Sandbox seatbelt vẫn đọc được (đo riêng bằng `codex sandbox`) → lớp chặn DUY NHẤT là guard. **C1 hạ xuống Cao**: cần lớp sandbox thứ hai + contract test "mọi commandExecution đều có requestApproval" để bắt khi Codex đổi hành vi |
| 5 Schema (C3) | XÁC NHẬN — task có `result_schema` giao gpt1: 2 run `failed` → circuit open. `turn/start` của app-server CÓ `outputSchema` (schema sinh từ `codex app-server generate-json-schema`) → vá được |
| 6 Hạn mức (C4) | XÁC NHẬN — 27 event `ratelimit.update` của Codex (`primary.usedPercent`, không `status`) ghi đè `hub_state rate_limit` + `rate_limit_by_account._default` (của Claude) thành `throttled=false`; `usedPercent` bị bỏ qua |
| 7 Đổi tài khoản Codex | CHƯA — cần người đăng nhập tài khoản ChatGPT thứ hai |
| 8–9 Grok | CHƯA — `grok` chưa cài |
| 10 Connector A/B | CHƯA — cần 2 tài khoản Claude có phiên claude.ai |
| 11 K1 | XÁC NHẬN ở mức agent: tài khoản `machine`, `agent edit --connectors none` ("tắt" theo help) → run vẫn nạp 49 connector claude.ai. Đo trực tiếp `claude -p`: `ENABLE_CLAUDEAI_MCP_SERVERS=false` → 0 connector, MCP khác giữ nguyên (70 → 21) → hướng vá K1 dùng được |
| 12–16 | CHƯA — cần tài khoản token / đăng nhập claude.ai thật |
| Thêm | Run làm việc Claude nạp hook `SessionStart:startup` + plugin `web-1-tools`, `cf-hubspot` của người dùng (`isolation.violation`) dù "plugin của người tắt qua --settings" → plugin không nằm trong danh sách đã cài chưa bị tắt. Server `cfharness` (trỏ hub thật) bị chặn đúng bằng `--disallowedTools mcp__cfharness__*` |

## C. Kế hoạch vá (mỗi PR có test đỏ→xanh, không gọi model thật)

**PR-1 An toàn đọc file (C1, C2) — chặn trước khi cho người dùng bật codex/grok trên macOS**
- Spike nhỏ: Codex 0.173 có cấu hình giới hạn vùng ĐỌC không (permission profile / readable roots — `codex sandbox --sandbox-state-readable-root` gợi ý có). Có → `thread/start.config` deny/allow-read giống `guard/runtime.sandbox_settings` (dựng từ CÙNG danh sách vùng nhạy cảm: secrets, auth, `*.auth`, backups, exports, logs, `~/.claude.json*`, `HUB_HOME/claude-config`…).
- Không có → bọc tiến trình `codex app-server`/`grok agent` trong `sandbox-exec` của hub (profile denyRead vùng nhạy cảm, macOS) — cùng hướng `office/server.seatbelt_profile`; Linux: bwrap nếu có, không có → từ chối chạy (fail-closed).
- Song song: Codex `approval_policy` không để lệnh "an toàn" tự chạy nếu có tuỳ chọn granular; nếu không, chấp nhận vì lớp sandbox ở trên.
- `runtime/doctor.py` + `hub doctor`: ca "đọc được vùng nhạy cảm từ sandbox codex/grok" (chạy `codex sandbox … head -c1 <file giả>`), đỏ = chặn runtime.
- Test: argv/config sinh đúng deny; ca đỏ trong `tests/test_runtime_rpc.py`; thêm `Case` cho `selftest --live`.

**PR-2 Vai trò cần schema (C3)**
- Codex: truyền `outputSchema` vào `turn/start` (kiểm trong spike), lấy JSON từ agentMessage cuối → `structured_output` của `result`; `capabilities.json_schema=True`.
- Grok: không có schema → `team.member_set`/routing từ chối gán lead/reviewer/verifier cho agent grok (lỗi tiếng Việt rõ), task có `result_schema` không route tới grok. Hoặc chỉ dẫn JSON trong prompt + kiểm hợp lệ (quyết sau spike).
- Test: dispatcher với ScriptedRuntime giả runtime codex/grok.

**PR-3 Tách tài khoản/hạn mức khỏi Claude (C4, C5, C6)**
- `runs.account_id` = `codex:<id>` / `grok:<id>` (tài khoản Đang dùng của runtime) hoặc NULL; `dispatcher._on_rate_limit` + cổng rate limit + `RATE_LIMIT_PATTERNS` chỉ áp run Claude; codex: hiểu `usedPercent/resetsAt` → cổng riêng theo tài khoản codex.
- `runs.py:1237` thêm `claude_rt`.
- `auth_status()` cho Codex (`account/read`) / Grok (`grok models`) → lỗi đăng nhập thành `auth` có hướng dẫn "Cài đặt → Tài khoản AI".
- Test: `test_runtime_accounts.py`, `test_rate_limit*`.

**PR-4 Connectors (K1–K4)**
- K1: `connectors=[]` (hoặc null) với run cloud không dùng connector → `ENABLE_CLAUDEAI_MCP_SERVERS=false` trong env (kiểm thật ca 11 xem biến này có tắt được phiên `/login` không; không tắt được → giữ `--strict-mcp-config` + chỉ nạp MCP user-scope qua `--mcp-config` sinh từ `.claude.json`).
- K2: đọc token CÙNG lúc với `acct` (truyền token vào spec) hoặc kiểm lại `acct` ngay trước spawn, lệch → làm lại bước chuẩn bị.
- K3: `mcp.list` dùng cùng hàm chọn thư mục với `_account_mcp_dir` (một nguồn duy nhất).
- K4: run login lỗi "Not logged in" → xoá `_login_cache` của thư mục đó + rơi về token cho lượt thử lại.
- Test: `tests/test_account_connectors.py`, `test_manager_connectors.py` (kiểm env/argv, không chỉ `spec.connectors`).

**PR-5 UI / doctor / cài đặt (C7–C9, K5, K6)**
- Form agent: ẩn/khoá ô connector theo runtime & provider; nhãn "codex/grok không dùng connector".
- `setup-hub-user.sh`: bước cài grok tuỳ chọn (`GROK=1`).
- Doctor: cảnh báo khoá lạ trong `~/.codex/config.toml` của tài khoản `machine`; khuyên dùng tài khoản thêm từ hub (CODEX_HOME riêng).
- Thao tác "Thay token" cho tài khoản Claude giữ id (giữ connector); trang Connector ghi rõ danh sách không phải bộ lọc.
- CHANGELOG "Chưa phát hành".

Thứ tự: P0 (ca 1–7, 10–16) → PR-1 → PR-3 → PR-2 → PR-4 → PR-5. Grok (ca 8–9) khi đã cài + đăng nhập.
