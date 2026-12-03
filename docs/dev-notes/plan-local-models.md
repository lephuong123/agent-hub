# Plan — chạy AI local (Ollama) song song với Claude cloud

Trạng thái: **kế hoạch v2** (2026-11-28) + Q5 máy chung (2026-11-29). PR1–PR7 + PR5 riêng tư đã làm (cuối file). Migration **v38** (PR1) + **v39** (PR5, nhãn dính).
Trạng thái: **kế hoạch v2** (2026-11-28) + Q5 máy chung (2026-11-29). PR1 + PR2 + PR3 + PR6 đã làm (cuối file). Migration dự kiến **v37** (hiện có 36).
Trạng thái: **kế hoạch v2** (2026-11-28) + Q5 máy chung (2026-11-29). PR1 + PR2 + PR3 + PR6 + PR7 đã làm (cuối file). Migration dự kiến **v37** (hiện có 36).
v2 = v1 + quyết định của chủ repo + rà soát của 5 chuyên gia (phần cứng/Ollama, spike CLI thật, kiến trúc runtime, bảo mật/riêng tư,
vận hành/chi phí trên số liệu hub thật). Số liệu thô spike: §9.

## 0. Quyết định đã chốt (chủ repo, 2026-11-28)

| # | Câu hỏi | Chốt |
|---|---|---|
| Q1 | Mục tiêu | **Cả hai**: giảm áp lực hạn mức/chi phí VÀ riêng tư (`local_only`) |
| Q2 | Server | **Chỉ Ollama** (bỏ thiết kế đa server `anthropic_compat`) |
| Q3 | Endpoint LAN | Có, nhưng là **công tắc, mặc định TẮT** |
| Q4 | Tự fallback local → cloud | **Có** (cho agent không `local_only`) |
| Q5 (2026-11-29) | Model trên máy chung | **KHÔNG tải model mới.** Mac mini 24 GB chạy hub của ~6 người dùng, RAM đã chật (swap nặng) → mọi hub dùng MỘT model đã nạp sẵn trên Ollama dùng chung (`qwen2.5:14b`, Q4_K_M, ~10 GB) qua một endpoint `http://127.0.0.1:11434`. Job launchd khác (num_ctx 16384) cũng dùng model này. Hệ quả: người vận hành đặt `OLLAMA_CONTEXT_LENGTH=16384` trên server (ngữ cảnh khác nhau giữa request = Ollama nạp lại model; `/v1/messages` không gửi được `num_ctx`); hub đặt `runtime.ollama.min_context_by_model: {"qwen2.5:14b": 16384}`; run Ollama dùng bộ tool gọn (`runtime.ollama.tools`); Ollama xếp hàng toàn máy (NUM_PARALLEL=1) → `max_concurrent` mặc định 1, timeout rộng; model của ta do hub khác nạp KHÔNG phải "bận". §2 "cấu hình đề xuất cho máy riêng" (qwen3.5:9b, ctx 64k) không áp cho máy chung này. |

## 1. Kết luận chính

1. **Cơ chế chạy được, giữ nguyên nguyên tắc gốc.** `claude` 2.1.332 + Ollama 0.30.11 (`/v1/messages`) chạy stream-json, tool use,
   hook PreToolUse, `--resume`, `--json-schema` (qua tool `StructuredOutput`); sandbox KHÔNG chặn lời gọi API của chính CLI tới
   127.0.0.1:11434 nhưng chặn `curl` của agent. Hub chỉ cần dựng env khác cho từng run.
2. **Ba bẫy bắt buộc xử lý trước khi dùng thật** (spike):
   - **Prompt bị cắt im lặng**: `/v1/messages` nạp model với ngữ cảnh mặc định 4096 → Ollama cắt prompt ~10,6k token của Claude Code
     còn 2050 mà CLI không biết, trả lời vô nghĩa. `num_ctx` KHÔNG truyền được qua Anthropic API → phải dùng model tạo từ Modelfile có
     `num_ctx` (hoặc `OLLAMA_CONTEXT_LENGTH` phía server).
   - **Rò token OAuth**: thiếu `ANTHROPIC_AUTH_TOKEN` → CLI gửi `CLAUDE_CODE_OAUTH_TOKEN`, hoặc nếu không có thì **token claude.ai thật
     trong Keychain**, tới `ANTHROPIC_BASE_URL`. Token provider là BẮT BUỘC; thiếu → không spawn.
   - **Chi phí giả**: CLI tính model lạ theo giá ~Opus (`costBasis:"unknown"`), `contextWindow=1000000` (auto-compact sai). Hub bỏ
     `total_cost_usd` của run local, tự canh ngữ cảnh.
3. **Số liệu hub thật (30 ngày, 4.974 run) đảo ưu tiên về chi phí**: ràng buộc là **hạn mức tuần của gói** (chạm 100% ngày 13, 14, 26, 28/11;
   131 run `rate_limited`), không phải tiền. Việc nền một lượt (graph_extract + judge) chỉ chiếm **0,2%**; task 53%, manager 22%, review 20%.
   Local trên máy này (1–2 slot, ~10–28 tok/s) chỉ đỡ được **~5–9%** hạn mức. Giá trị chi phí thật của local là **chạy tiếp khi cloud bị
   khoá hạn mức** (4–5 ngày/tháng) + việc ban đêm. Hai đòn bẩy lớn hơn, không cần local, tách thành PR riêng (§6 PR-Q).
4. **Riêng tư phải làm bằng NHÃN DÍNH, không vá từng chỗ**: có ~20 đường nội dung của session có thể rời máy (connector/MCP HTTP, Bash
   được ra `api.anthropic.com`, review/graph/judge dùng cloud, tri thức tầng team/global nạp vào agent cloud, điều phối viên cloud đọc kết
   quả, Telegram/Slack…). Mọi dữ liệu sinh từ session `local_only` mang nhãn, và mọi chỗ đẩy dữ liệu ra ngoài qua MỘT cổng `egress_ok`.
5. **Các cổng của cloud đang chặn luôn run local** (`auth_block` chặn mọi submit, throttle giảm đồng thời toàn hub, dispatcher kiểm cổng
   rate limit trước khi biết agent) — không sửa thì local vô dụng đúng lúc cần nhất.

## 2. Máy chạy hub (đo 2026-11-28)

| Hạng mục | Giá trị | Hệ quả |
|---|---|---|
| Máy | Mac mini M4 (4P+6E CPU, GPU 10 nhân), RAM 24 GB, macOS 26.2, đĩa trống 64 GB | Metal dùng được ~16 GB mặc định (`iogpu.wired_limit_mb=0`) |
| Ollama | 0.30.11, Homebrew launchd, `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0` | Đủ mới (có `/v1/messages`) |
| Model có sẵn | `qwen2.5:14b` (9 GB), `bge-m3`, `nomic-embed-text` | qwen2.5:14b **yếu** cho agent (spike: ghi sai nội dung, chữ lẫn tiếng Thái/Trung), ctx tối đa 32k |
| Người dùng chung | job `com.sangkien.md-ollama` (mỗi 900 s) gọi `qwen2.5:14b` với ctx 16384 | Ctx khác → **22 lần nạp lại model trong 27 phút** khi spike chạy song song |
| Tải khác | Docker VM ~2 GB, bge-m3 của hub (fastembed, trong tiến trình) ~1,5 GB, RAM trống ~20% | Không giữ được 2 model 9–14B cùng lúc |
| Tốc độ đo (qwen2.5:14b, bị tranh chấp) | đọc prompt ~100 tok/s, sinh ~10 tok/s, lượt 31 s – 3 phút 43 s | Prompt 11–20k token = 2–3 phút chỉ để đọc |

### Máy chung — cấu hình thực tế (chủ repo 2026-11-29, Q5)

```bash
# server Ollama dùng chung (người vận hành, ngoài hub) — MỘT ngữ cảnh cho mọi người dùng để không nạp lại model
launchctl setenv OLLAMA_CONTEXT_LENGTH 16384   # hoặc EnvironmentVariables trong plist của Ollama; rồi khởi động lại Ollama
# mỗi hub (người dùng tự đặt; nhánh runtime chỉ người)
cfharness config set runtime.ollama.enabled true
cfharness config set runtime.ollama.model qwen2.5:14b
cfharness config set runtime.ollama.min_context_by_model '{"qwen2.5:14b": 16384}'
cfharness hub doctor --probe   # mục Ollama: tới được, model + tools, ngữ cảnh đang nạp, model khác đang nạp, nghe trên LAN
```

- 16k ngữ cảnh chỉ đủ khi bộ tool gọn (`runtime.ollama.tools` mặc định Read/Grep/Glob/Edit/Write/Bash) và SOUL/skill ngắn; hub phát hiện Ollama cắt
  prompt (input ≈ ctx/2) → event `provider.context_truncated` + gợi ý.
- Ollama phục vụ tuần tự cả máy: xếp hàng trong Ollama sau hub khác là bình thường (`timeout_ms` mặc định 30 phút); hub chỉ giữ run khi Ollama đang nạp
  model KHÁC (`external_busy`, tối đa `external_busy_max_wait_s`).

### Cấu hình Ollama đề xuất cho máy RIÊNG (người áp, ngoài hub)

Model: **`qwen3.5:9b`** (6,6 GB, lai linear-attention → KV nhỏ: ~8,5 GB ở 64k; ~25 tok/s trên M4 24 GB theo đo cộng đồng; có báo cáo chạy
trọn Claude Code). Dự phòng `gpt-oss:20b` (13,8 GB — chỉ khi nâng wired limit và dừng model khác). Không vừa máy: `qwen3-coder:30b`,
`devstral-small-2` ở 64k. **Chốt sau khi qualify (PR0b)**, không chốt theo tài liệu.

```bash
ollama pull qwen3.5:9b
printf 'FROM qwen3.5:9b\nPARAMETER num_ctx 65536\n' > Modelfile && ollama create cc-qwen35 -f Modelfile
# server (plist riêng ~/Library/LaunchAgents/local.ollama.plist thay brew services — tránh bị brew ghi đè):
OLLAMA_FLASH_ATTENTION=1  OLLAMA_KV_CACHE_TYPE=q8_0
OLLAMA_NUM_PARALLEL=2  OLLAMA_MAX_LOADED_MODELS=1  OLLAMA_KEEP_ALIVE=30m   # KHÔNG đặt OLLAMA_CONTEXT_LENGTH toàn cục
# tuỳ chọn: sudo sysctl iogpu.wired_limit_mb=18432  (mất khi khởi động lại; >19 GB dễ swap)
```

- **Một model cho mọi việc** (agent + JSON nền + việc phụ của CLI): khác model hoặc khác `num_ctx` = Ollama nạp bản thứ hai / đổi qua lại.
- **Khuyến nghị cho job sang-kien**: đổi `OLLAMA_MODEL` sang `cc-qwen35` để dùng chung bản đã nạp (quyết định của repo kia — hub không sửa).
  Không đổi được → hub coi slot là `external_busy` khi `/api/ps` thấy model lạ (§4.4).
- Không bao giờ `OLLAMA_HOST=0.0.0.0` trừ khi bật LAN có chủ đích; `OLLAMA_ORIGINS` hẹp (doctor cảnh báo).

## 3. Kiến trúc

### 3.1 Cấu hình (chỉ người)

Không tạo nhánh mới: đặt dưới `runtime` (đã ∈ `integrity.SECURITY_KEYS`, `config.set` HUMAN_ONLY).

```yaml
runtime:
  default_provider: cloud           # cloud | ollama
  ollama:
    enabled: false
    base_url: http://127.0.0.1:11434   # IP literal; loopback, hoặc RFC1918 khi allow_lan
    allow_lan: false                   # Q3 — bật = bước 2 web: "prompt đi trên LAN dạng HTTP thường"
    model: cc-qwen35                   # model làm việc (phải có capability `tools`, ctx ≥ min_context)
    small_model: null                  # null = model (khuyên trên 24 GB) — ánh xạ ANTHROPIC_DEFAULT_HAIKU_MODEL
    max_concurrent: 2
    min_context: 32768
    timeout_ms: 600000                 # → API_TIMEOUT_MS
    max_retries: 2                     # → CLAUDE_CODE_MAX_RETRIES (mặc định CLI chờ ~3 phút khi server chết)
    keep_alive: 30m
    fallback: false                    # Q4 — chỉ cho run không local_only; mặc định TẮT từ 2026-12-03 (chủ repo: lỗi thì báo, không sang cloud)
    fallback_usd_per_day: null         # trần riêng tiền cloud do fallback (null = chỉ ngân sách thường)
    busy_overflow_s: 600               # P1 chờ slot quá ngưỡng → tràn sang cloud
```

- Khoá chọn provider cho việc nền (`learning.graph_extract_provider`, `learning.review_provider`, `evals.judge.provider`,
  `curation.provider`, `guard.second_opinion.provider`) và nhánh `data_policy` cũng vào `SECURITY_KEYS`.
- `base_url`: chỉ IP literal (không hostname → chống DNS rebinding); loopback mặc định; RFC1918 chỉ khi `allow_lan`; từ chối IP public,
  link-local. Không có "external"/gateway trả tiền ở đợt này.
- Endpoint có xác thực: bật `runtime.ollama.require_api_key` và lưu Bearer token bằng `cfharness secret set OLLAMA_API_KEY`. Hub chỉ giải tham chiếu khi dựng env hoặc gửi probe. Endpoint không yêu cầu xác thực dùng `ANTHROPIC_AUTH_TOKEN=ollama`.

### 3.2 Chọn provider và ghim

- Agent thêm trường `provider: cloud|ollama|null`. `model` hiểu trong provider: cloud = luật cũ; ollama = `runtime.ollama.model` hoặc
  tag an toàn `[A-Za-z0-9._:/-]{1,128}` có trong `/api/tags`. Cú pháp tắt `model: ollama/<tag>` chuẩn hoá khi lưu, rồi **kiểm quyền
  lại sau chuẩn hoá** (đường hạ riêng tư qua trường `model` của manager).
- Thứ tự giải: `run_opts.provider` (người) → task/team policy → agent → `runtime.default_provider`. Chính sách riêng tư (§5) được áp SAU và thắng.
- **Ghim một chỗ trong `RunManager.submit`**: có `resume_session_id` → provider + nhãn lấy từ `sessions.provider`/`sessions.data_policy`.
  Mọi chỗ gọi submit (recovery, approvals, continue, review, curation, eval gate, manager, schedules — 9 chỗ) tự kế thừa.
- Không bao giờ resume chéo backend (khối thinking có chữ ký Anthropic). Review muốn provider khác → đường DIGEST (đã có, `learning/review.py:333`).
- `tui/takeover.py` dựng env cùng provider.

### 3.3 Env của tiến trình `claude` (`runtime/claude_cli._run_env`, `oneshot`)

Provider `ollama`:
- GỠ: `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY` (đặt rỗng), `CLAUDE_CONFIG_DIR` của tài khoản.
- ĐẶT: `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN=ollama` (**không có → `ArgvError`, không spawn**), `ANTHROPIC_MODEL`,
  `ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU}_MODEL`, `CLAUDE_CODE_SUBAGENT_MODEL`, `API_TIMEOUT_MS`, `CLAUDE_CODE_MAX_RETRIES`,
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, `DISABLE_TELEMETRY=1`, `DISABLE_ERROR_REPORTING=1`, `DISABLE_AUTOUPDATER=1`.
- `auth_mode` luôn `token`; không connector; không `--fallback-model` cloud (`runs.py:777`); không `--max-budget-usd`.
- Biến provider = ngoại lệ thứ hai với `env_strip` (ghi docstring `child_env`). `env_extra` của người KHÔNG được chứa `ANTHROPIC_*`
  (kiểm ở `config.set`). `extra_args` của run provider ollama/`local_only` cấm `--settings`, `--setting-sources`, `--model`,
  `--fallback-model` **kể cả khi guard tắt** (hiện `_OVERRIDE_FLAGS` chỉ kiểm khi guard bật — `guard/runtime.py:626`).
- `OneShotRequest` thêm `provider`; bỏ việc `oneshot` tự lấy `self.env()`. Năm chỗ tạo runtime/oneshot (`evals/judge.py:100`,
  `curation/llm.py:57`, `learning/graph_extract.py:308`, `learning/graph_mirror.py:323`, `guard/second_opinion.py:183`) đi qua factory
  `runtime_for(hub, provider)`.

### 3.4 Kết quả run, lỗi, chi phí

- Adapter: `is_error=true` đi kèm `subtype=success` là LỖI (spike 8a). Phân loại: chuỗi `system/api_retry` + `error=server_error` /
  `ECONNREFUSED` → `fail_code=provider_unavailable`; `error=model_not_found` (404) → `failed` + hướng dẫn, không resume.
- Migration v37: `runs.provider`, `runs.fail_code` (hiện không có cột lý do — đừng dò regex chữ), `sessions.provider`, `sessions.data_policy`.
- Chi phí run ollama = 0, `cost_basis="local"`, bỏ qua `total_cost_usd`/`modelUsage` của CLI; vẫn ghi token. Sửa `claude_adapter.py:68`
  (model lạ đang tính theo giá sonnet cho ước lượng khi run chết; dùng ở `:174`, `:226`, `:421`, `cost_guard.py:48`).
- Run ollama không ghi `account_id` (`runs.py:1021` — tránh tính rate limit oan cho tài khoản Claude); lỗi Ollama không khớp
  `RATE_LIMIT_PATTERNS` (`runs.py:1211`, có `overloaded`).
- Phát hiện cắt prompt sau run: `usage.input_tokens` ≈ một nửa ctx đang nạp → event `provider.context_truncated` + đánh dấu health.
- `oneshot` ghi `usage` (hiện rỗng cho graph_extract/judge) — cần cho số đo §4.5.

### 3.5 Tách cổng cloud khỏi run local

| Chỗ | Hiện tại | Sửa |
|---|---|---|
| `runs.py:309-316` `auth_block` | chặn MỌI submit | chỉ chặn run provider cloud |
| `runs.py:1500` `_detect_auth` | `claude auth status` | chỉ cho cloud; ollama dùng health |
| `runs.py:153` `effective_limit` | throttle cloud giảm đồng thời toàn hub | trần riêng theo provider |
| `dispatcher.py:681,703,727` `gate_until()` | kiểm trước khi chọn agent | sắp lại: chọn agent → giải provider → kiểm cổng của provider đó |
| Cổng rate limit | theo tài khoản | cloud: như cũ; ollama: không có cổng, có trần đồng thời |

Rủi ro race cao (`dispatcher` + `RunManager.tick`) — không nới `settle` trong test để che race.

### 3.6 Sức khoẻ (`hub.providers.ollama`)

Probe HTTP chỉ đọc (không phải gọi model làm việc → không vi phạm "không gọi API trực tiếp"; ghi rõ ngoại lệ vào AGENTS.md):
`/api/version` (sống), `/api/tags` (model có), `/api/show` (`capabilities` phải có `tools`; `context_length`; **`remote_host` có → từ chối**
— model đuôi `-cloud` chạy trên ollama.com; ghim digest), `/api/ps` (ctx THỰC đang nạp, VRAM, model lạ → `external_busy`).
Ctx thực của đường `/v1/messages` chỉ biết sau request đầu → kiểm ở run đầu sau khi model nạp. `provider test` (CLI/web) chạy một
`claude -p` oneshot thật, không gọi thẳng `/v1/messages`. Preload: chỉ khi `keep_alive` cần, qua oneshot ngắn (không `/api/generate`).
Kết quả ở `hub_state providers.health`; event `provider.down|up|context_truncated|fallback` (∈ `EVENT_LEVELS`, sinh lại `event.v1.json`).

## 4. Vận hành

### 4.1 Định tuyến mặc định theo loại việc

| Việc | Mặc định | Không bao giờ local |
|---|---|---|
| graph_extract, graph_mirror, eval_judge, curator | local khi khoẻ; ban ngày giờ cao điểm → cloud haiku | — |
| review | cloud (digest sonnet); local theo từng agent đã qualify | review dạng fork/resume |
| task worker | cloud; local theo agent sau qualify | repo lớn / prompt dự kiến > 24k token |
| manager, lead, eval gate, guard second opinion | cloud (`manager_config_problem` từ chối ollama) | luôn |
| run/session `local_only` | local | — |
| **Khi cloud bị khoá hạn mức** | đảo chiều: P1/P2 đủ điều kiện → local | — |

### 4.2 Hàng đợi slot local

| Ưu tiên | Ví dụ | Slot bận |
|---|---|---|
| P0 | `local_only`, run người giao | chờ, không tràn |
| P1 | task local đã qualify | tràn sang cloud khi chờ dự kiến > `busy_overflow_s` hoặc ≥ 2 run xếp trước |
| P2 | việc nền | chờ ≤ 6 h rồi cloud haiku; `local_only` → bỏ lượt + ghi lý do |

Không ngắt run đang chạy. P2 có trần thời gian 10 phút. Trần đồng thời `max_concurrent` trong `RunManager.tick` (`wait_reason=provider_busy|external_busy`).

### 4.3 Fallback tự động (Q4)

| Điểm | Hành vi |
|---|---|
| **Lúc giải provider** (chính) | health down + session chưa ghim + không `local_only` → giải thẳng `cloud` |
| **Hỏng lúc spawn / trước tool_use đầu** | `fail_code=provider_unavailable`, health down, submit lại ngay trên cloud với prompt gốc (chưa có tác dụng phụ) |
| **Hỏng giữa chừng** | `auto_resume` cùng provider (health down → hoãn, không tiêu suất); hết trần hoặc down quá `fallback_after_s` → session cloud MỚI + prompt bàn giao kiểu `AUTO_RESUME_PROMPT`; dispatcher chỉ resume khi cùng provider (`dispatcher.py:753`) |
| Cầu dao | 3 lỗi / 10 phút → mở; cooldown 5 phút ×2 tới 60 phút; half-open = 1 probe + 1 job P2; đóng sau 2 lần ok; probe định kỳ không tự đóng |
| Chống dao động | run đã fallback và chuỗi retry ở lại cloud |
| Không bao giờ | nhãn `local_only` (run/session/task cha) → chờ `provider_down` + "N run riêng tư đang chờ"; cloud đang khoá hạn mức → chờ |
| Ngân sách | run fallback qua ĐỦ cổng cloud (`_budget_for`, `reserved_budget`, `auth_block`, rate limit) + `fallback_usd_per_day`; gắn `fallback_from=ollama`. `provider_unavailable` không tính circuit breaker/`attempts` (như `rate_limited`) |
| Người thấy | event `provider.fallback{run_id,new_run_id,fail_code}` + audit actor `hub`; huy hiệu "cloud (dự phòng)"; Telegram chỉ khi đổi trạng thái + số fallback trong digest |

Fallback luôn mở session MỚI chỉ với prompt gốc — không mang ngữ cảnh/digest của session local.

### 4.4 Chung Ollama với tiến trình khác

`/api/ps` thấy model không phải `runtime.ollama.model` → `external_busy` (không khởi run dài); cảnh báo trong doctor + thẻ web
"endpoint dùng chung, ctx khác → nạp lại liên tục" kèm gợi ý §2.

### 4.5 Số đo

Token vào/ra theo provider (`cost --by provider`, `report`); "% hạn mức tuần đã đỡ" (token local quy giá niêm yết — `report kpi`, Tổng
quan); TTFT, tok/s đọc/sinh, thời gian chờ slot, % slot bận (`perf`, khoá `provider.ollama.*`); số fallback theo `fail_code`, thời gian
cầu dao mở; tỉ lệ JSON hợp lệ theo job nền (`report`, doctor); kết quả run (failed/revert/correction) theo provider (`report kpi`).

### 4.6 Qualify model (PR0b, rồi mỗi lần đổi model)

1. Doctor: ctx ≥ 32k, đo tốc độ trên prompt 20k. 2. JSON: 50 mẫu job nền, hợp lệ ≥ 95%. 3. Golden M4-B: mỗi task 3 lần, điểm ≥ 90% cloud,
lỗi tool ≤ 5%, p50 ≤ 20 phút. 4. `selftest --live --provider ollama` không ca đỏ. 5. Canary 7 ngày / shadow 10% việc nền.
Rollback tự động (tạm ngưng tuyến local của loại việc, không sửa cấu hình agent, báo người): JSON < 90%/50 lượt; failed/revert cao hơn
cloud > 10 điểm; regression monitor báo; fallback > 30%/ngày; p95 chờ > 30 phút.

## 5. Riêng tư — nhãn `local_only`

### 5.1 Nguyên tắc

- **Nhãn dính**: mọi dữ liệu sinh từ session `local_only` mang nhãn — `session_messages`, `runs.summary`, `tasks.result_summary|result_json`,
  comment, mục memory, skill, fact graph, câu hỏi, preview approval. Nhãn không bao giờ tự mất; chưa rõ nhãn → coi là `local_only`.
- **Một cổng**: `policy.egress_ok(label, sink)` — mọi chỗ đẩy dữ liệu tới `claude` cloud, notifier, MCP server, tầng tri thức đều gọi.
- **Chính sách thực tế** = chặt nhất của agent, team, workspace, thư mục filehub, nhãn task cha, nhãn session; tính lại LÚC SPAWN;
  `RunManager.submit` + `tick` là điểm chặn duy nhất.
- Nâng mức (thêm `local_only`): manager được; session cloud cũ thôi dùng. Hạ mức: chỉ người (HUMAN_ONLY, ngoài `MANAGER_ALLOWED`,
  bước 2, audit, guard học `self_escalation`); **nhãn cũ giữ nguyên**; hộp thoại bắt chọn giải mật từng phần hoặc đặt lại tri thức agent
  (MEMORY/skill/graph của agent sẽ vào prompt cloud).

### 5.2 Đường rò và biện pháp

| Mức | Đường | Chỗ | Biện pháp |
|---|---|---|---|
| Nghiêm trọng | Run làm việc bỏ `--strict-mcp-config` → connector claude.ai + MCP HTTP | `runs.py:799,818` | `local_only` giữ strict, chỉ MCP stdio hub, `ENABLE_CLAUDEAI_MCP_SERVERS=false` |
| Nghiêm trọng | CLI tự gọi ra ngoài (telemetry, lỗi, update, Keychain) | `claude_cli.py:521` | biến tắt §3.3 + PR0c đo lưu lượng: 0 byte tới `*.anthropic.com`; ca trong `selftest --live` |
| Nghiêm trọng | Bash sandbox được ra `api.anthropic.com`/npm/pypi; WebFetch nhét dữ liệu vào URL; WebSearch là tool phía Anthropic | `guard/runtime.py:426`, `runs.py:50` | `allowedDomains=[]`, tắt WebFetch/WebSearch/Chrome; ngoại lệ theo agent qua bước 2 |
| Nghiêm trọng | Review fork/digest | `learning/review.py:248` | provider của session nguồn; không có → bỏ lượt |
| Nghiêm trọng | graph_extract, graph_mirror | `graph_extract.py:221,308`, `graph_mirror.py:323` | local hoặc bỏ lượt |
| Nghiêm trọng | Tri thức tầng team/global/USER nạp vào agent cloud | `learning/service.py:252`, `pipeline._continue_tier`, `curation/service.py`, `knowledge/graph/provider.py:131` | nhãn theo mục; tầng chung chỉ cho agent cloud thấy mục không nhãn |
| Nghiêm trọng | Luồng task (kết quả cha → worker/reviewer/tổng hợp, `task_show`, `session_search` cùng team) | `tasks.py:590,682`, `dispatcher.py:51,1182`, `session_search.py:513` | chặn ở dispatch; `Visibility` lọc session có nhãn khi người gọi là cloud |
| Nghiêm trọng | Điều phối viên cloud: `run_get`, `run_events`, `task_get`, tóm tắt tick, báo task, approval/câu hỏi giao manager | `manager/ops.py:227-259`, `manager/service.py:951,984,1069`, `approvals.py:262` | chỉ metadata; approval/câu hỏi có nhãn → thẳng người |
| Cao | Telegram/Slack (kết quả, preview, câu hỏi, digest) | `chat/base.py:835`, `notify/slack.py:41,134`, `digest.py:204` | metadata + link web; nội dung chỉ khi người bật `data_policy.notify: content` (bước 2) |
| Cao | Eval gate/judge/canary, `golden from-run` | `evals/judge.py:100`, `gate.py:382`, `golden.py:166` | judge local hoặc bỏ eval |
| Cao | Curator gộp + pha 2 | `curation/llm.py:57`, `service.py:438` | loại skill có nhãn; pha 2 local |
| Cao | Second opinion | `guard/second_opinion.py:183` | local hoặc `needs_human` |
| Cao | MCP `hub_*` từ phiên Claude Code ngoài | `mcp_server/surface_rpc.py:283` | metadata mặc định |
| Cao | Manager `task.reassign`/`team.member_set`/`task.create`/`run.start` vào workspace `local_only` | `manager/permissions.py:718,773` | luật `check_rpc` 2 lớp + chặn ở `submit` |
| TB | Giọng đọc web ưu tiên giọng online | `web/static/voice.js:174` | nội dung có nhãn → chỉ `localService` |
| TB | Filehub lane `flush_run` | `filehub/lane/` | `local_only` không ghi lane trừ thư mục đánh dấu |
| TB | Gói chẩn đoán `include_raw`, `hub export` phần `claude/`, `agent.clone/export` | `support_bundle.py:317`, `transfer_sessions.py` | loại session có nhãn mặc định; bản sao giữ nhãn |

Team: lead cloud + worker `local_only` → chặn ở `team.member_set`/`task.reassign`/dispatch, trừ khi cả team `local_only` (lead/reviewer local).

### 5.3 Agent không được nói chuyện thẳng với Ollama

`/api/create`/`/api/copy` ghi đè tag model bằng Modelfile có `SYSTEM` độc = **prompt injection bền cho mọi run local**; `/api/pull` đầy đĩa;
`/api/delete` DoS. Rule classifier mới `model_endpoint` (forbidden): CLI `ollama` (trừ `list|show`), mọi URL tới host:port provider —
thêm vào `TRUST_NEVER_RULES` + `STICKY_FORBIDDEN_RULES`. Sandbox: denyWrite `~/.ollama/models`, denyRead `~/.ollama/id_ed25519`.
`local_only` → `nested_claude` forbidden (hiện chỉ `write`, `classifier.py:1837`; `env -u ANTHROPIC_BASE_URL claude -p` chạy bằng Keychain).
Endpoint LAN vừa đọc toàn bộ prompt vừa điều khiển agent qua tool_use → guard KHÔNG nới vì "là local".

## 6. Lộ trình PR

| PR | Nội dung | Cỡ | Phụ thuộc |
|---|---|---|---|
| **PR-Q** (ngoài phạm vi local, làm ngay) | `review_model` opus → sonnet cho 580 review/tháng (~−13% hạn mức); bỏ tick điều phối viên khi không có event mới (321 tick < $0,05, ~−5–6%) | S | — |
| **PR0b** qualify model | Người áp §2; chạy §4.6 bước 1–3 bằng script spike (không code hub) trên `qwen3.5:9b` và `gpt-oss:20b`; chốt model; ghi `docs/spikes/local-models.md` + fixture `tests/fixtures/local/*.jsonl` (spike v1 đã có: §9) | S | — |
| **PR0c** lưu lượng ra | Proxy ghi host, chạy run `local_only` mẫu đủ biến tắt → chứng minh 0 byte ra Anthropic; ca vào `selftest` | S | — |
| **PR1** lõi | `runtime.ollama`, `ProviderSpec`, `_run_env`/`oneshot` env (token bắt buộc, gỡ OAuth/Keychain), cấm `ANTHROPIC_*` trong `env_extra` + cờ trong `extra_args`, v37, ghim trong `submit`, trường `provider` của agent, `_valid_model`, adapter `is_error`/`fail_code`, **chặn tối thiểu `local_only`** (không cloud, không fallback, strict MCP, `allowedDomains=[]`) + rule `model_endpoint` | M | PR0b |
| **PR2** vận hành | cost basis local + sửa giá adapter, bỏ `account_id`, tách `auth_block`/throttle/sắp lại cổng dispatcher, `max_concurrent`/`external_busy`, `ProviderHealth` + event, phát hiện cắt prompt, oneshot ghi usage | M–L (race) | PR1 |
| **PR3** fallback | §4.3 + cầu dao | M | PR2 |
| **PR4** việc nền | `runtime_for`, 5 chỗ oneshot + review digest, khoá `*_provider`, định tuyến theo giờ/hạn mức §4.1–4.2 | S–M | PR1 (song song PR2) |
| **PR5** riêng tư | Nhãn dính + `egress_ok` + mọi dòng §5.2 + hạ mức/giải mật | L, rủi ro cao nhất | PR1 (song song PR2–4); XONG trước khi gọi `local_only` là "không rời máy" |
| **PR6** bề mặt | CLI `provider status|test|qualify`, RPC `provider.*` (ghi HUMAN_ONLY), web thẻ "Model local" (bật LAN bước 2) + form agent + huy hiệu, doctor (§2 cảnh báo), hub_transfer (cấu hình đi theo gói; máy đích không có model → agent `paused`), admin `models.allow`/`providers.allow` (sửa so khớp tiền tố `admin_policy.py:212`), bước tuỳ chọn trong `scripts/setup-hub-user.sh` | M | PR2 |
| **PR7** qualify trong hub | `provider qualify` qua eval golden, bảng so sánh web, rollback tự động §4.6 | S | PR6 |

Tối thiểu dùng được: PR1 + PR2 (+ PR3 cho Q4). Mỗi PR có thay đổi người dùng thấy → một dòng "Chưa phát hành" ở `CHANGELOG.md`.
Nâng phiên bản CLI: chạy lại fixture local, thêm vào `tested_versions`.

## 7. Test đỏ → xanh bắt buộc

- `tests/test_providers.py` (fake_claude ghi env/argv): không bao giờ có token OAuth / thiếu `ANTHROPIC_AUTH_TOKEN` khi provider ollama;
  alias được ánh xạ; resume giữ provider; `extra_args`/`env_extra` đổi endpoint bị từ chối kể cả guard tắt; base_url hostname/IP public bị từ chối.
- `tests/test_provider_ops.py` (server giả `tests/fake_ollama.py`: `/api/{version,tags,show,ps}` + `/v1/messages`, bật/tắt, ctx nhỏ): cổng cloud
  không chặn run local; `is_error`+`success` → `provider_unavailable`; cắt prompt bị phát hiện; fallback + cầu dao + ngân sách; `external_busy`.
- `tests/test_local_only.py`: MỘT ca cho MỖI dòng §5.2; argv/env `local_only` (strict MCP, không OAuth, domain rỗng, không Web*); fallback
  không bao giờ khi có nhãn (resume, task giao lại, worker team); nhãn sống qua hạ mức.
- `tests/test_guard_classifier.py`: `ollama create|cp|pull|rm`, `curl 127.0.0.1:11434/api/*`, `nested_claude` khi `local_only` → forbidden.
- `tests/test_manager_security.py` + `test_sec_auth.py`: manager hạ mức (cả trường `model` tắt) bị từ chối lớp 1 + 2.

## 8. Bổ sung cho AGENTS.md (khi làm PR1/PR5)

- Nội dung nhãn `local_only` chỉ ra ngoài qua `policy.egress_ok`; chỗ mới đọc transcript/kết quả/memory/graph rồi gửi tới `claude` hay kênh ngoài
  → gọi hàm này + một ca trong `tests/test_local_only.py`.
- Nhãn dính theo session và mục; hạ mức chỉ người và không giải mật dữ liệu cũ.
- Fallback sang cloud luôn mở session mới, không bao giờ khi có nhãn.
- Run provider ollama luôn có `ANTHROPIC_AUTH_TOKEN` của hub và không bao giờ có token OAuth (spike: CLI gửi token Keychain tới base URL lạ).
- Agent không bao giờ nói chuyện thẳng với endpoint model (`model_endpoint` ∈ `TRUST_NEVER_RULES`). Probe HTTP `/api/*` của daemon là ngoại lệ
  có chủ đích với "không gọi API model trực tiếp" (chỉ đọc trạng thái, không làm việc).
- Mọi khoá chọn provider ∈ `SECURITY_KEYS`.

## 9. Spike v1 (2026-11-28, `claude` 2.1.332, Ollama 0.30.11, `qwen2.5:14b`, $0)

| # | Thử | Kết quả |
|---|---|---|
| 1 | `Reply OK` | xong, `apiKeySource=none`, `total_cost_usd=0.013625` (giá giả), input bị cắt 10.596 → 2.050 token, trả lời vô nghĩa |
| 2 | Read + Write (prompt rút gọn) | gọi đúng tool, 3 lượt, 167 s; nội dung ghi sai |
| 3 | Hook PreToolUse qua `--settings` | chạy, nhận đủ JSON |
| 4 | `--resume` | chạy; cost luỹ kế theo session |
| 5 | `--json-schema` + stream-json input | `structured_output` hợp lệ; chữ tự do lẫn ngôn ngữ |
| 6 | Việc phụ alias haiku | không thấy lời gọi haiku trong `-p` (system prompt ngắn) — vẫn ánh xạ phòng hờ |
| 7 | Thứ tự xác thực | `AUTH_TOKEN` thắng OAuth; chỉ OAuth → gửi OAuth tới base URL lạ; không gì → **gửi token Keychain thật** (chỉ tới proxy giả cục bộ; đã xoá log) |
| 8a | Server chết | 10 lần `api_retry`, 178 s, `subtype=success` + `is_error=true`, rc=1; `CLAUDE_CODE_MAX_RETRIES=1` → 0,6 s |
| 8b | Model sai | 0,7 s, `model_not_found`, 404 |
| 9 | Sandbox bật | API của CLI tới 11434 chạy; `curl` của Bash bị chặn |
| 10 | Hiệu năng | ~100 tok/s đọc, ~10 tok/s sinh; 22 lần nạp lại model/27 phút do job khác dùng ctx khác |

## Đã làm (PR1 — lõi, nhánh `feat/ollama-provider-core`)

Module mới `src/cfharness/providers.py` (`ProviderSpec`, `resolve_for_submit`, kiểm `base_url`/khoá `runtime.ollama.*`, `split_model`);
test `tests/test_providers.py` + `tests/fake_claude_provider.py`, ca `DESTRUCTIVE_MODEL_ENDPOINT` trong `tests/test_guard_classifier.py`.

Lệch so với kế hoạch:
- **Migration v38, không phải v37**: v37 đã dùng cho `agents.runtime` (multi-runtime #237). v38 là migration Python (idempotent) và thêm cả
  `agents.provider`, `agents.data_policy` (trường agent là cột của bảng `agents`).
- **Model "null"** của agent ollama được lưu là `"default"` (giống codex/grok) = `runtime.ollama.model` lúc chạy; alias Claude (`sonnet`…) trên agent/run
  provider ollama cũng hiểu là `default`. Tag chưa kiểm có trong `/api/tags` (cần probe — PR2).
- **Thứ tự giải** chưa có tầng task/team policy (chưa có khoá đó) — hiện: `--provider`/`model: ollama/<tag>` của run → agent → `runtime.default_provider`.
  Resume/continue/fork lấy `sessions.provider`; chưa có hàng session (run hỏng trước spawn) → provider của run cha. Đòi provider khác trên session đã ghim → `HubError`.
- **Run ollama không nạp MCP của tài khoản** (giữ `--strict-mcp-config`, chỉ MCP stdio của hub), không chỉ "không connector": MCP user-scope nằm trong
  `CLAUDE_CONFIG_DIR` của tài khoản Claude, mà run ollama gỡ biến này. Mở lại cần thiết kế riêng (MCP stdio thuần không cần OAuth).
- Làm sớm vài mục của PR2 vì là hiểm hoạ đúng đắn, rẻ: run ollama không ghi `account_id`, không bị đổi thành `rate_limited`, không kích `_detect_auth`
  (chữ "unauthorized" từ endpoint local có thể khoá "chưa đăng nhập" toàn hub); chi phí ước lượng khi run chết = 0 (`_estimated_cost`). Ước lượng giữa lượt
  của adapter (`usage.tick` estimated, `_price_for`) vẫn theo giá sonnet — PR2.
- `system/api_retry` giờ map sang `status.update{status:"api_retry"}` (trước là `raw.unknown`, làm tăng tỉ lệ `cli.unknown_rate_alert`). Không có loại event mới.
- `fail_code` do adapter tính (`classify_fail_code`) cho MỌI provider khi result lỗi và nhận ra dấu hiệu (không đoán); outcome vẫn là `failed`.
- `local_only` tối thiểu: thêm tắt Claude in Chrome (ngoài WebFetch/WebSearch). `nested_claude` forbidden khi `local_only` (§5.3) CHƯA làm — classifier chưa biết
  nhãn của run (PR5). Điều phối viên bị chặn đặt `provider`/`model: ollama/…` (agent + run.start); `data_policy` không thuộc `AGENT_FIELDS` (chỉ người).
- `OneShotRequest` có `provider`/`provider_env` và `oneshot` dùng chúng (không spawn khi thiếu token, chi phí 0), nhưng factory `runtime_for` + 5 chỗ gọi là PR4.

Việc dở cho PR2: `reserved_budget`/`_budget_for` vẫn giữ chỗ ngân sách ngày cho run ollama (chi phí 0 nhưng `max_budget_usd` vẫn tính); `auth_block` và throttle
cloud vẫn chặn run local; trần `max_concurrent`/`external_busy`; health probe + kiểm tag tồn tại; sửa `_price_for`/`cost_guard` cho model lạ; phát hiện cắt prompt;
`tui/takeover.py` dựng env cùng provider; `admin_policy` `models.allow` chưa biết tag Ollama (PR6).

## Đã làm (PR2 — vận hành, nhánh `feat/ollama-ops`, xếp chồng trên PR1)

Module mới `src/cfharness/provider_health.py` (`hub.providers`: probe chỉ đọc, vòng nền, `problem`/`external_busy`/`check_truncation`); test
`tests/test_provider_ops.py` + server giả `tests/fake_ollama.py`; `tests/fake_claude_provider.py` thêm prompt `trunc:N`/`hold:S`.

Đã làm:
- Tách cổng cloud (§3.5): `auth_block` chỉ chặn submit cloud; `effective_limit(provider)` — throttle chỉ áp cloud, ollama = `base_limit` ∩ `max_concurrent`;
  `capacity_left(provider)`; dispatcher (triage/review/ready) sắp lại: chọn lead/reviewer/worker → `planned_provider` (session ghim / `ollama/<tag>` /
  agent / mặc định) → cổng rate limit + ngân sách ngày CHỈ khi cloud → `_capacity_block(provider)` (`provider_busy|external_busy|rate_limit|concurrency`).
  Gán worker khi cổng đóng chỉ GHI khi task thực sự chạy (trước đây không chọn worker khi cổng đóng).
- Ngân sách: run ollama `max_budget_usd = NULL` (không trần, không `--max-budget-usd`), `reserved_budget` chỉ đếm run cloud, ngân sách ngày (kể cả scope
  `admin`) không chặn run ollama (chi phí 0). Adapter `local_cost=True` (từ `spec.provider`): ước lượng giữa lượt + `usage.tick` cuối + `run.completed` = 0,
  `cost_basis="local"` → `cost_guard.estimated_run_cost` cũng 0.
- Trần đồng thời trong `RunManager.tick` theo provider + `queue_wait` (RAM, run ad-hoc) / `tasks.wait_reason` (task) = `provider_busy|external_busy`.
- `ProviderHealth`: probe `/api/version|tags|show|ps` (thread, urllib không proxy, 4 s, ≤ 2 MB), vòng nền mỗi `probe_interval_s` khi bật, probe theo nhu cầu
  trước run ollama (`ensure_fresh`), `hub_state providers.health`, event `provider.down|up|context_truncated`, đổi trạng thái → `runs.tick()` + `dispatcher.kick()`.
- Fail nhanh: `submit` (health còn mới) → `Blocked{fail_code}`; spawn → `failed` + `fail_code`, không spawn.
- Phát hiện cắt prompt: adapter ghi input từng lượt (`call_inputs`, từ `message_start`; thiếu → `usage` của result); sau run (nền) so với ngữ cảnh THỰC ở `/api/ps`.
- `oneshot` trả `usage` (danh sách trắng số nguyên) + `provider`; dòng `runs` của judge/graph_extract/curator ghi `usage`, `provider`, `cost_basis`.
- `tui/takeover.py`: session ghim ollama → `--model <tag>` + env provider (`provider_child_env`, không token OAuth); `info.provider_env` không chứa bí mật.
- `hub doctor`: mục Ollama (đọc `providers.health`; `--probe` mới gọi HTTP): tới được + phiên bản, model có/tools/remote, ngữ cảnh đang nạp vs `min_context`
  + gợi ý `OLLAMA_CONTEXT_LENGTH`, model khác đang nạp, prompt bị cắt gần đây, Ollama nghe trên IP LAN (TCP tới IP LAN chính, chỉ khi `--probe`).

Lệch so với kế hoạch:
- Mặc định đổi theo Q5: `model` `qwen2.5:14b` (trước `cc-qwen35`), `max_concurrent` 1 (trước 2), `timeout_ms` 1.800.000 (trước 600.000). Khoá mới
  `min_context_by_model`, `tools`, `probe_interval_s`, `external_busy_max_wait_s`. `min_context` giữ 32768.
- `fail_code` thêm `model_unsupported` (không có capability `tools` / model cloud `remote_host`) và `context_too_small`; hai mã này chỉ do health tính (adapter
  vẫn chỉ nhận ra `provider_unavailable|model_not_found` từ stream).
- `external_busy` bỏ qua model embedding (family bert/nomic-bert/xlm-roberta hoặc tên có "embed") và có hạn chờ (`external_busy_max_wait_s`, mặc định 900 s)
  — không thì một model embedding nằm mãi trong RAM sẽ chặn run local vô hạn.
- Model chưa nạp → chưa biết ngữ cảnh thực → không chặn (chỉ chặn khi ngữ cảnh TỐI ĐA của model < tối thiểu); kiểm lại sau run đầu (cắt prompt) và ở lượt probe sau.
- Bộ tool gọn được ÁP (không chỉ ghi tài liệu): `--tools` của run ollama = giao `runtime.ollama.tools` với `tool_policy.tools` của agent (null = không áp).
- Không có RPC/CLI `provider status|test` (PR6); doctor + `hub_state providers.health` là bề mặt duy nhất. `queue_wait` của run ad-hoc chưa hiện ở web/TUI.
- Probe tắt bằng env (`CFHARNESS_PROVIDER_PROBE=off`) cho toàn bộ test chung — health "chưa biết" thì fail-open (adapter vẫn ra `fail_code`).

Việc dở cho PR3+: fallback sang cloud (§4.3) — `provider_unavailable` chưa được miễn circuit breaker/`attempts` của task (task ollama gặp Ollama chết vẫn tính
một lần thử; submit bị `Blocked` thì task chỉ chờ `blocked:…`); dispatcher retry/resume chưa kiểm cùng provider (nhánh RESUMABLE); cầu dao;
`busy_overflow_s` chưa dùng; perf `provider.ollama.*` (TTFT, tok/s, thời gian chờ slot) chưa đo; `usage.tick` ước lượng vẫn dùng `contextWindow` 1.000.000 giả
của CLI cho run ollama (nên lấy ngữ cảnh thực từ health); hiển thị `queue_wait`/huy hiệu provider trên web (PR6); `admin_policy models.allow` chưa hiểu tag Ollama (PR6).

## Đã làm (PR3 — fallback, nhánh `feat/ollama-fallback`, xếp chồng trên PR2)

Module mới `src/cfharness/provider_fallback.py` (`hub.fallback`: `Breaker` + `ProviderFallback`); test `tests/test_provider_fallback.py`
(ScriptedRuntime thêm `tool_use`). Không migration: đánh dấu ở `runs.run_opts.fallback_from|fallback_code` (đủ cho trần ngày qua `json_extract`, cho
chống dao động và huy hiệu PR6 — không cần cột). Cấu hình mới `runtime.ollama.fallback_after_s` (600), `runtime.ollama.fallback_model` (sonnet).

Đã làm theo §4.3:
- (a) `RunManager.submit` → `at_submit` ngay sau `resolve_for_submit`: session mới + không local_only + fallback bật + (cầu dao chặn | health còn mới
  báo `provider_unavailable|model_not_found`) + cloud nhận được → provider cloud, model = model Claude của agent hoặc `fallback_model`.
- (b) run ollama hỏng `provider_unavailable|model_not_found` mà chưa có `tool.start` (bảng events): ad-hoc → `consider_adhoc` (từ auto_resume) tạo run
  cloud MỚI với prompt gốc (`parent_run_id`, `resume_reason=provider_fallback`, run cũ `continued_in_run_id`); task → dispatcher chạy lại trên cloud.
- (c) đã có tool_use: auto_resume/dispatcher resume CÙNG provider khi Ollama dùng được; còn down → hoãn (auto_resume: không tạo run, event
  `run.auto_resume{status: deferred}` một lần; task: `wait_reason=provider_down`) — không tiêu suất; hết trần (`recovery.auto_resume_max_attempts` lần
  `provider_unavailable` liên tiếp) hoặc quá `fallback_after_s` kể từ lúc run hỏng → session cloud mới + `HANDOFF_PROMPT` (tiếng Anh, kèm prompt gốc).
- (d) task (task/lead/review) chờ `provider_busy|external_busy` quá `busy_overflow_s` → cloud (`fallback_code` = lý do bận). Run người giao không tràn.
- Run còn trong hàng đợi khi cầu dao mở / health down: `RunManager.tick` giữ `queue_wait=provider_down` (cả local_only); `sweep_queued` chuyển run session
  mới không local_only sang cloud (run cũ `cancelled` + `continued_in_run_id`, task theo run mới qua `on_run_submitted`).
- Cầu dao như §4.3; trạng thái `hub_state providers.breaker`; event `provider.breaker{state, cooldown_s, failures}`; đổi trạng thái → tick + kick (hoãn qua
  `call_soon` vì `state()` được gọi từ trong `tick`). Run lỗi `provider_unavailable` → `providers.mark_down` (khi probe bật) + `down_since`.
- Dispatcher: `provider_unavailable` (và `model_not_found` khi fallback được) không tính `consecutive_failures`/`attempts`; retry chỉ resume khi provider
  của session mới == provider ghim của session (`_same_provider`, cả lead); `Blocked{data.wait_reason}` từ submit → `tasks.wait_reason` thay `blocked:…`.
- auto_resume: `transient_cause` trả `provider_unavailable|model_not_found` TRƯỚC khi so `NETWORK_PATTERNS` (ECONNREFUSED không còn thành `network`).
- Telegram/Slack: `provider.down|up|breaker` thêm vào `notify.<kênh>.events` mặc định, chữ cố định (không đưa lỗi/URL trong payload); `provider.fallback`
  không báo từng run (để digest/PR6).

Lệch so với kế hoạch:
- Nửa mở = 1 probe + 1 run thử bất kỳ (kể cả run người giao/local_only) — chưa có job P2 (PR4); "đóng sau 2 lần ok" = probe ok (tối đa tính 1) + ≥ 1 run ok,
  nên probe lặp lại không bao giờ tự đóng. Probe tắt (bộ test chung) → bỏ qua bước probe, tính một lần ok. Cầu dao chỉ đếm `provider_unavailable` của RUN
  (cả lỗi lúc spawn), không đếm lượt probe định kỳ.
- `fallback_after_s` tính từ lúc run hỏng (không từ `down_since` của health — health không có khi probe tắt). `down_since` vẫn được ghi cho doctor/PR6.
- `model_not_found` cũng kích fallback (b) (§4.3 chỉ ghi "health down/thiếu model" cho (a)); lỗi cấu hình khác (`model_unsupported`, `context_too_small`)
  vẫn fail nhanh như PR2. `model_not_found` mà không fallback được (local_only/tắt) tính lỗi như thường (không lặp vô hạn).
- Ad-hoc không fallback được (cloud bị chặn / local_only) → `hub_state providers.fallback_pending` (`ProviderFallback.waiting()`), vòng nền 5 s xét lại:
  Ollama dùng được → chạy lại trên Ollama (session mới, `resume_reason=provider_recovered`), cloud mở → fallback. Chưa có bề mặt RPC/web (PR6).
- `_on_failure` giữ `retry_from_run_id` cho run đã fallback (kể cả `failed` không resume được) để lần chạy lại biết chuỗi đã ở cloud; lead (triage) giờ chỉ
  resume khi outcome ∈ RESUMABLE (trước dùng `retry_from_run_id` bất kể).
- Nhãn task: chưa có trường nhãn trên task (PR5) — "task cha local_only" = `overrides.data_policy` của task/task gốc/task cha hoặc có run local_only.

Việc dở cho PR4–PR6: P2 việc nền (định tuyến, half-open bằng job P2, `overflow_allowed`); huy hiệu "cloud (dự phòng)", số fallback trong digest/`report`,
hiển thị `queue_wait`/`fallback_pending`/trạng thái cầu dao trên web/TUI, RPC `provider.*` (PR6); nhãn dính `local_only` đầy đủ + `egress_ok` (PR5 — PR3
chỉ dùng các nguồn nhãn đang có); perf `provider.ollama.*`.

## Đã làm (PR4 — việc nền, nhánh `feat/ollama-background`, xếp chồng trên PR3)

Module mới `src/cfharness/provider_routing.py` (`hub.routing`: `route`, `oneshot`, hàng đợi slot P2, `sweep_p2`, số đo); test
`tests/test_provider_routing.py`. Không migration: cấu hình dưới `runtime.ollama` (đã ∈ `integrity.SECURITY_KEYS`), đánh dấu run ở `run_opts`
(`priority: "p2"`, `job_kind`, `cloud_model`, `quota_inverted`), số đo ở `hub_state providers.jobs`.

Đã làm theo §4.1–4.2:
- MỘT chỗ quyết định `ProviderRouting.route(kind, agent|agent_ids, source_run, session_id) → Route(cloud|ollama|skip, reason, model, local_only)` —
  chỗ PR5 móc `egress_ok`. Nguồn `local_only` (agent — một agent trong cụm curator là đủ —, session, run nguồn + chuỗi cha/task qua
  `ProviderFallback.local_only`) → local, hoặc `skip` khi Ollama tắt / không có slot trong hạn chờ — không bao giờ cloud, kể cả chế độ `cloud`.
- Năm chỗ gọi đi qua `routed_oneshot(hub, kind, runtime, req, …)`: `graph_extract`, `graph_mirror`, `eval_judge` (`evals/judge.runtime_for`),
  `curator` (`curation/llm.structured_call`, nhận `agent_ids` của cả cụm). Curator pha 2 + review digest là RUN: gọi `route` rồi `submit(provider=…)`
  với `run_opts.priority="p2"` và `max_runtime_s ≤ p2_max_runtime_s`. Review fork/resume không đổi (provider ghim theo session); `jobs.review`
  = auto|local → ép đường digest (session MỚI) khi session nguồn là cloud; không dựng được digest → cloud như cũ (nguồn local_only → chờ).
- Cấu hình (mặc định): `runtime.ollama.jobs` `{graph_extract: auto, graph_mirror: auto, eval_judge: auto, curator: auto, review: cloud}`,
  `peak_hours: []`, `quota_invert: true`, `quota_invert_agents: []`, `p2_max_wait_s: 21600`, `p2_max_runtime_s: 600`. `auto` = local khi
  Ollama dùng được (cầu dao/health) và ngoài giờ cao điểm; `local` = local kể cả giờ cao điểm (Ollama hỏng → chờ như P2 rồi cloud); `cloud`.
  `enabled=false` → mọi việc nền như trước PR4. Model local của việc nền = `small_model` hoặc `model`; lượt local không trần tiền.
- Hạn mức (§4.1 dòng cuối): "cloud bị khoá" = cổng rate limit của tài khoản đang dùng đang đóng (`dispatcher.gate_peek`, không bộ phát hiện mới)
  → việc nền `auto|local` chạy local (`quota_inverted`, thắng giờ cao điểm); task worker (P1) của agent trong `quota_invert_agents` chạy local
  (session MỚI, `run_opts.quota_inverted`) thay vì chờ `rate_limit_reset` — không bao giờ khi resume / chuỗi đã fallback sang cloud.
- Slot (§4.2): lời gọi local đang chạy được tính vào trần Ollama của `RunManager.tick`/`capacity_left` (một slot dùng chung, không ngắt run).
  P2 chỉ lấy slot khi không có P0/P1 chờ Ollama (run ollama không-P2 trong hàng đợi, task `wait_reason=provider_busy|external_busy`); run P2
  xếp hàng nhường run sau nó và không tính vào chỗ của task (dispatcher không thấy "hết chỗ" vì P2). Lời gọi P2 chờ (Condition, đánh thức khi run
  kết thúc / lời gọi local xong) tối đa `p2_max_wait_s` rồi cloud (model của việc, mặc định haiku); nguồn local_only → bỏ lượt + ghi lý do.
  Run P2 trong hàng đợi quá hạn → `sweep_p2` (vòng của `hub.fallback`): cloud qua `submit(fallback={code: "p2_wait"})` với model `cloud_model`,
  hoặc local_only → `cancelled` + số đo `local_only_wait`. `overflow_allowed(kind, run_opts)` nhận P2.
- Cầu dao nửa mở (dở của PR3): lượt thử ưu tiên việc P2 — khi có P2 chờ slot, `Breaker.blocks(priority≠p2)` giữ run P0/P1; lời gọi P2 nhận lượt
  thử bằng token `os_…` (sống trong `hub.routing._active`), kết quả ghi qua `ProviderFallback.record_oneshot` (cùng `Breaker.record`, `mark_down`).
- JSON của lượt local: kiểm là object + khớp schema (`jsonschema`); sai → `ok=False` (người gọi giữ ngữ nghĩa thử lại sẵn có: graph_extract không
  tiến con trỏ, judge trả điểm 0 + lỗi, curator rơi về gộp tất định). Đếm `json_ok|json_bad` theo loại việc cùng `local|cloud|skipped`,
  `last_skip{reason, at}` trong `hub_state providers.jobs` (cho PR6/PR7 hiển thị và rollback tự động §4.6).

Lệch so với kế hoạch:
- Một nhánh khoá `runtime.ollama.jobs.<kind>` thay cho 5 khoá rải rác `learning.graph_extract_provider`, `evals.judge.provider`… (§3.1) — một chỗ
  đọc, đã nằm trong `runtime` (toàn vẹn + HUMAN_ONLY). `guard.second_opinion.provider` không tạo: second opinion không bao giờ local.
- Không có factory chung `runtime_for(hub, provider)` cho mọi chỗ: runtime giữ nguyên (test gán được), định tuyến đổi `OneShotRequest`
  (`provider`, `provider_env`, `model`, `budget_usd=None`, `timeout_s=p2_max_runtime_s`) — `ClaudeCliRuntime.oneshot` đã dựng env theo `req.provider`
  từ PR1. Judge có `runtime_for(hub, binary)` (để test gán `hub.judge_runtime`); curator có `hub.curation_runtime` tương tự.
- `eval_judge` chờ slot tối đa `eval.judge.timeout_s` (không 6 h) — eval gate đang chờ judge.
- Lượt cloud do giờ cao điểm / quá hạn chờ dùng model ĐÃ cấu hình của việc đó (`graph_extract_model`, `eval.judge.model`, `curation.model`, đều mặc
  định haiku) — không có khoá `peak_model` riêng.
- Run cloud của curator pha 2 / review digest giữ `provider=None` (agent → mặc định) như trước PR4, không ép `cloud`.
- Đảo chiều P1 chỉ cho task worker (không lead/reviewer) và chỉ agent người liệt kê — chưa có cờ "đã qualify" (PR7).
- "Hỏng giữa chừng" của lượt local một lượt: lượt hỏng (người gọi thử lại ở trigger sau), không fallback ngay trong lượt — lượt sau `auto` thấy
  cầu dao/health và tự chọn cloud.

Việc dở cho PR5–PR7: PR5 thay `source_local_only` bằng nhãn dính + `egress_ok` (một chỗ: `ProviderRouting.route`); digest review/judge vẫn chỉ kiểm
nhãn theo nguồn hiện có. PR6: hiển thị `providers.jobs` (local/cloud/bỏ, JSON hợp lệ), run `quota_inverted`/`priority=p2` trên web/TUI, RPC
`provider.*`; `report`/doctor tỉ lệ JSON. PR7: rollback tự động khi JSON < 90%/50 lượt (đặt `jobs.<kind>=cloud` tạm thời), cờ qualify thay
`quota_invert_agents`. Chưa đo perf `provider.ollama.*` (thời gian chờ slot P2).
## Đã làm (PR6 — bề mặt, nhánh `feat/ollama-surfaces`, xếp chồng trên PR3)

Module mới `src/cfharness/provider_rpc.py` (RPC + CLI), `src/cfharness/web/provider_pages.py` (+ `templates/_provider.html`),
`src/cfharness/transfer_ollama.py` (nhập hub); test `tests/test_provider_surfaces.py` + ca trong `test_sec_auth.py`, `test_manager_security.py`,
`test_admin_policy.py`, `test_hub_transfer_move.py`. Không migration, không event mới.

Đã làm:
- RPC `provider.status|waits` (đọc) + `provider.test|enable|disable|set` (bọc audit, `MUTATING_PROVIDER`). MỌI method ∈ `HUMAN_ONLY` (kể cả
  status — lộ endpoint + id run chờ), không ∈ `MANAGER_ALLOWED`. `status` = cấu hình tóm tắt + `hub.providers.summary()` + vấn đề chặn run
  (`problem`) + cầu dao + `fallback_pending` (kèm cờ local_only) + `queue_wait` theo lý do + "N run riêng tư đang chờ" + fallback hôm nay theo
  `fallback_code` + agent dùng Ollama. `test` = probe chỉ đọc theo nhu cầu (`/api/*`, chạy cả khi chưa bật — `ProviderHealth.problem(force=True)`);
  probe tắt bằng env → `skipped`. `set` chỉ nhận `SET_KEYS` (→ `runtime.ollama.*` / `runtime.default_provider`) qua `daemon._config_set`
  (kiểm hợp lệ + toàn vẹn + event `hub.config_changed` như `config.set`); `allow_lan: true` cần `confirm_lan: true` (web bước 2, CLI `--confirm-lan`).
- CLI `cfharness provider status|test|enable|disable|set` (client mỏng); `provider` ∈ `HUB_HUMAN_ONLY_CLI` = None (mọi lệnh con chặn với agent).
- `run.get` trả `queue_wait` (RAM của `RunManager`) khi run còn `queued`; `present.display_state(..., queue_wait=)` → khoá hiển thị mới
  `provider_down|provider_busy|external_busy` (chỉ đè "queued"; chờ duyệt/câu hỏi vẫn thắng); danh sách run lấy `provider.waits` khi có run queued.
  `present.provider_badge` ("local" / "cloud (dự phòng)" từ `run_opts.fallback_from`) + `privacy_badge` ("riêng tư") → macro `provider_pill` ở
  /runs, đầu trang run, /agents. TUI `top`: nhãn `·local` / `·riêng tư` ở cột tên, chi tiết ghi `model ollama/<tag>` (snapshot thêm `provider`,
  `data_policy` cho dòng agent).
- Web: thẻ "Model local (Ollama)" ở Cài đặt → Tài khoản AI (`/partials/provider`, neo `#local-model`): trạng thái, endpoint, model, ngữ cảnh tối
  thiểu, model đang nạp, cầu dao, fallback hôm nay, run, banner "N run riêng tư đang chờ"; ACTIONS `provider_test`, `provider_enable|disable`
  (xác nhận), `provider_model`, `provider_lan_off`, `provider_lan_on` (xác nhận + `Action.step2` nêu hệ quả LAN). Form agent: ô `provider`
  (mặc định hub | cloud | ollama) + `data_policy` (không giới hạn | local_only); đổi provider = thay đổi quyền (xác nhận); nâng lên local_only =
  sửa thường; HẠ local_only = xác nhận + bước 2 (`DATA_POLICY_LOWER_TEXT`: run mới có thể lên cloud, tri thức agent vào prompt cloud, nhãn cũ giữ).
- Doctor (mở rộng, không lặp PR2): `ollama_ctx_churn` (model của ta đang nạp với ngữ cảnh ≠ `min_context_by_model` đã thống nhất → có client gọi
  ngữ cảnh khác, Ollama nạp lại liên tục), chữ `ollama_shared` nói rõ hai model lớn trên máy RAM chật; `_ollama_fallback` (chạy cả khi Ollama tắt):
  cầu dao mở/nửa mở, run chờ (`providers.fallback_pending`, đếm run local_only), agent bị tạm dừng khi nhập (`import_ollama`).
- Số đo (§4.5 tối thiểu): `reports.cost_breakdown(by="provider")` (khoá `ollama|cloud|cloud_fallback` + token vào/ra) → `cfharness cost --by provider`;
  `report` thêm `providers {by_provider, fallbacks{total, by_code}, outcomes theo provider, ollama_fail_codes}` + dòng trong `render_text`; digest học
  thêm dòng "Model local: N run chuyển sang cloud dự phòng (…)" khi kỳ có fallback (`collect()["fallbacks"]`).
- hub_transfer: `runtime.ollama` đi theo gói (config.yaml, như trước). `transfer_ollama.plan(stage)` (trong `_stage_work`, cả dry-run): agent
  provider ollama (hoặc theo `default_provider`) của gói + probe CHỈ ĐỌC endpoint trong cấu hình ở máy đích → Ollama tắt / không phản hồi / thiếu
  tag → `apply_pause` trên DB của stage (agent `paused`, mục `import_paused[id] = {reason: "[hub] model local (Ollama) chưa sẵn…", model, detail}`)
  + `hub_state import_ollama` (∈ `MACHINE_STATE`) cho doctor; cảnh báo riêng trong kế hoạch nhập. Probe tắt → "unknown" → không tạm dừng.
  `transfer_repos.unpause_present` (`--clone-repos`) giờ chỉ gỡ mục có lý do workspace (trước đây `Path("")` = "." → gỡ nhầm mọi mục không workspace).
- Chính sách quản trị máy: `models.allow` kiểu `modelref` (+ `ollama/<tag>`, `ollama/*`), `providers.allow` (cloud|ollama) gộp theo giao;
  `submit_gate(..., provider)` (RunManager truyền provider đã giải SAU fallback). So khớp: run Ollama so `ollama/<tag chuẩn hoá>` của model ĐÃ GIẢI
  (`default`/alias/trống = `runtime.ollama.model`) — trước đây model "default" của run Ollama → `_model_allowed` thấy model lạ/None và cho qua, và
  tag Ollama đặt tên `claude-sonnet-4-x` khớp tiền tố `claude-sonnet-4`. Mục Claude chỉ khớp model Claude (bằng nhau hoặc tiền tố + "-", giữ như cũ).
- `scripts/setup-hub-user.sh`: bước tuỳ chọn `OLLAMA=1` (mặc định tắt; `OLLAMA_MODEL`, `OLLAMA_CTX`, `OLLAMA_URL`, `ONLY_OLLAMA=1`) — in các lệnh sẽ
  đặt, rồi `config set runtime.ollama.{base_url,model,min_context_by_model}` + `provider enable` + `provider test`.
- Sửa kèm (lỗi có sẵn từ PR3): `provider.down|up|breaker` có trong `notify.<kênh>.events` mặc định nhưng thiếu trong danh mục `notify_events`
  → `notify_events.normalize` ném lỗi (test_digest đỏ). Đã thêm vào nhóm "Lỗi & ngân sách".

Lệch so với kế hoạch:
- `provider test` là probe chỉ đọc (theo yêu cầu PR6), không phải `claude -p` oneshot thật như §3.6 — không tốn lượt model; kiểm "trả lời đúng"
  để `provider qualify` (PR7).
- `provider.status` cũng HUMAN_ONLY (kế hoạch chỉ đòi method ghi) — lộ endpoint LAN + id run; agent/điều phối viên không cần.
- Không có `provider qualify` (PR7 thêm vào `provider_rpc.add_parsers`).
- Office 3D: không thêm (danh sách trắng `office.ALLOWED`/`/office/state` chỉ mang trạng thái agent; huy hiệu provider cần thêm trường vào hợp
  đồng 3D — để sau). Perf `provider.ollama.*` (TTFT, tok/s, thời gian chờ slot): chưa làm.
- Huy hiệu agent ở /agents chỉ theo `agents.provider` đặt rõ (không suy từ `runtime.default_provider` để khỏi thêm RPC đọc config mỗi trang).
- Hạ `data_policy` trên web chưa có hộp "giải mật từng phần / đặt lại tri thức" (§5.1) — PR5 (nhãn dính) làm; hiện chỉ cảnh báo bằng chữ ở bước 2.

Việc dở cho PR7: `provider qualify` (golden eval, bảng so sánh web, rollback tự động §4.6) — chỗ móc: `provider_rpc.add_parsers` (lệnh con),
`provider_rpc.register_rpc` (RPC mới ∈ `HUMAN_ONLY_PROVIDER`/`MUTATING_PROVIDER`), thẻ `_provider.html` (nút + bảng). Perf `provider.ollama.*`.

## Đã làm (PR7 — qualify trong hub + rollback tự động, nhánh `feat/ollama-qualify`, xếp chồng trên PR6)

Module mới `src/cfharness/provider_qualify.py` (`hub.qualify` = `Qualifier`; cờ tạm ngưng tuyến `route_paused`/`pause_route`/`resume_route`),
trang web `/provider/qualify` (`web/provider_pages.py` + `templates/provider_qualify.html`); test `tests/test_provider_qualify.py` + ca trong
`test_sec_auth.py`, `test_manager_security.py`, `test_hub_transfer_secrets.py` (vòng nền bỏ lượt khi xuất gói). Không migration.

Đã làm theo §4.6:
- **Qualify** = job nền trong daemon (một job một lúc), RPC `provider.qualify {model?, runs?, json_samples?, agent?, golden?}` (ghi, audit) +
  `provider.qualify_status|qualify_results` (đọc) + `provider.qualify_cancel`; CLI `cfharness provider qualify [--model] [--runs] [--json-samples]
  [--agent] [--no-golden] [--wait]`, `qualify-status`, `qualify-cancel`. Ba bước:
  1. doctor = probe chỉ đọc (`ProviderHealth.probe` + `problem(force=True)`): sống, model có, `tools`, không `remote_host`, ngữ cảnh ≥ tối thiểu.
     Hỏng → dừng. Probe tắt → `skipped` (kết luận tối đa `incomplete`).
  2. JSON = N lượt `oneshot` (mặc định 50) qua `hub.runs.runtime().oneshot` với `provider="ollama"` + `ProviderSpec.env()` (token `ollama`, không
     OAuth); 5 dạng job nền tiếng Anh (trích fact kiểu graph_extract, judge, curator gộp skill, review đề xuất memory, phân loại) × 5 đoạn văn;
     hợp lệ = `ok` + khớp schema (`jsonschema`). Ghi theo loại job + p50.
  3. golden = máy eval M4-B: `EvalGate._eval_variant` nhận thêm `run_extra {provider, model, run_opts}`, `timeout_s`, `deadline`; biến thể
     `qualify_local` (provider ollama, tag đang kiểm, `run_opts.no_fallback`) và `qualify_cloud` (provider cloud, model = `fallback.cloud_model`),
     K lần mỗi task (mặc định 3), không dùng/không ghi cache baseline của gate (biến thể khác). Một dòng `eval_runs` kind `qualify` /
     status `qualify_passed|qualify_failed` mỗi agent. Đo: điểm local/cloud theo task, tỉ lệ (trên các task có cả hai), lỗi tool (`tool.complete.
     is_error` của run local), p50 thời lượng run local (`ended_at − started_at`).
- Ngưỡng `runtime.ollama.qualify.*` (nhánh `runtime` ∈ `SECURITY_KEYS`; kiểm ở `providers._ollama_value_problem` → `qualify_problem`):
  `json_min_valid` 0.95, `golden_min_ratio` 0.90, `tool_error_max` 0.05, `p50_max_s` 1200, cùng `json_samples`, `golden_runs`, `json_timeout_s`,
  `run_timeout_s` (1800 — mỗi run golden local), `max_wall_s` (4 h cả job). Kết luận `pass` (mọi kiểm đạt) | `fail` (có kiểm hỏng) | `incomplete`.
- Kết quả ở `hub_state providers.qualify_results` (10 lần) + `providers.qualify_job`; daemon khởi động lại giữa job → `interrupted`. Event
  `provider.qualify{state, job_id, model, verdict}` + audit actor `hub` `provider.qualify_result`.
- **Rollback tự động**: vòng nền `monitor.interval_s` (600 s, chỉ khi Ollama bật, bỏ lượt khi `export_quiesced`) + listener `regression.detected`.
  Luật và tuyến: JSON việc nền (`graph_extract|graph_mirror|eval_judge|curator` provider ollama, bỏ `fail_code` lỗi provider) < 90 % trên 50 lượt
  (tối thiểu 20) → `background`; run làm việc (`adhoc|task|lead|schedule`) hỏng/`reverted_at` local − cloud > 10 điểm trong 7 ngày (mỗi bên ≥ 10)
  → `work`; `regression.detected` trên agent có provider hiệu lực ollama → `work`; fallback hôm nay (trừ mã `route_paused`) / (run local + fallback)
  > 30 % (≥ 10) → `all`; p95 (started_at − queued_at) của run ollama 24 h > 30 phút (≥ 5) → `background`. Ngưỡng ở `runtime.ollama.qualify.monitor.*`.
  Số đo lượt gần nhất ở `hub_state providers.qualify_monitor`.
- Cờ `hub_state providers.route_pause` = `{route: {paused, code, since, auto, detail, resumed_at}}`; event `provider.route_paused|route_resumed`
  (∈ `EVENT_LEVELS`, `event.v1.json` sinh lại; mặc định trong `notify.<kênh>.events`, nhãn ở nhóm "Model local" của `notify_events`, chữ Telegram/
  Slack cố định + từ vựng `ROUTE_VI`/`CODE_VI`) + audit actor `hub`. Không bao giờ sửa cấu hình agent. Người bật lại: RPC `provider.route_resume
  {route|"*"}` (CLI `provider route-resume`, nút "Bật lại" trên thẻ/trang web) hoặc `provider.enable` (bật lại mọi tuyến). Sau khi bật lại, luật chỉ
  xét số liệu SAU `resumed_at` của tuyến.
- Người đọc cờ: `ProviderFallback.at_submit(kind=)` — tuyến `work` đang ngưng → run session mới không local_only, cloud nhận được → cloud
  (`fallback_code=route_paused`, huy hiệu "cloud (dự phòng)", không phát `provider.fallback` từng run). local_only / cloud bị chặn → ở lại local.
- `run_opts.no_fallback` (chỉ qualify đặt): `at_submit`, `sweep_queued`, `eligible` không bao giờ chuyển run đó sang cloud.
- Bảo mật: mọi RPC mới ∈ `auth.HUMAN_ONLY` (`HUMAN_ONLY_PROVIDER`), ghi ∈ `MUTATING_PROVIDER` (audit), không ∈ `MANAGER_ALLOWED`; CLI đã chặn với
  agent (`HUB_HUMAN_ONLY_CLI["provider"] = None`). Trạng thái qualify/cờ/giám sát ∈ `hub_transfer.MACHINE_STATE` (đo trên Ollama của máy cũ).
- Web: thẻ "Model local" thêm banner mỗi tuyến đang ngưng (nút Bật lại, xác nhận), dòng kết luận qualify gần nhất + link; trang `/provider/qualify`
  (form "Chạy qualify" → ACTIONS `provider_qualify` có xác nhận nêu chi phí cloud; `provider_qualify_cancel`; bảng kiểm + bảng golden theo agent/task
  local vs cloud; autoescape).
- `selftest --live --provider ollama [--ollama-url] [--ollama-model]`: hub tạm bật `runtime.ollama` (fallback tắt, `min_context_by_model` lấy từ hub
  hiện tại), agent đỏ `provider: ollama`. Chỉ thêm tuỳ chọn + cấu hình (test dùng claude giả); chưa chạy thật.

Lệch so với kế hoạch:
- Doctor không "đo tốc độ trên prompt 20k" (cần gọi model) — tốc độ thể hiện qua p50 của bước JSON và p50 run golden local.
- Bước 5 (canary 7 ngày / shadow 10 %) không làm: thay bằng giám sát liên tục + tạm ngưng tự động.
- Qualify đòi `runtime.ollama.enabled` (bật chỉ cho phép, không tự định tuyến gì — agent vẫn theo provider của mình).
- Agent `local_only`: không có baseline cloud → so điểm local với `eval.min_score_abs` (0.5).
- "JSON hợp lệ" của luật giám sát = run job nền `completed` (job nền ghi `failed` khi không có structured output hợp lệ) — xấp xỉ; lỗi provider bị loại.
- Ngân sách: một `_Budget` theo agent cho cả hai biến thể (run local cộng 0; judge LLM của mẫu local vẫn tính); local chạy trước.
- Dispatcher vẫn chọn cổng theo `planned_provider` (ollama) cho task khi tuyến `work` ngưng; `at_submit` mới đổi sang cloud (task có thể chờ slot
  Ollama trước rồi chạy cloud). Tuyến `work` ngưng chỉ có tác dụng khi `runtime.ollama.fallback` bật.

**Đã nối (nhánh `feat/ollama-integration`)**: `ProviderRouting.route` gọi `route_paused(hub, kind)` (qua `ProviderRouting.paused`, lỗi đọc → coi như ngưng) — tuyến ngưng → `cloud` lý do `route_paused`, local_only → bỏ lượt; `invert_task` không đảo chiều khi tuyến `work` ngưng. Test `test_route_pause_*` trong `tests/test_provider_routing.py`. Ghi chú gốc: trước khi chọn provider ollama cho job nền, gọi `provider_qualify.route_paused(hub, kind)` với
`kind ∈ BACKGROUND_KINDS` (`graph_extract|graph_mirror|eval_judge|curator|review`) — trả mục `{route, code, since, auto, detail}` khi chính loại đó,
nhóm `background` hoặc `all` đang ngưng → dùng cloud (local_only → bỏ lượt). Run `kind=review` đi qua `RunManager.submit` nên `at_submit` hiện KHÔNG
áp tuyến review (chỉ `work`) — PR4 quyết định. Nếu PR4 thêm loại job nền mới → thêm vào `BACKGROUND_KINDS` (+ `JSON_KINDS` nếu là oneshot JSON).
AGENTS.md chưa thêm mục PR7 (ngoài phạm vi sửa tài liệu của nhánh) — nội dung trên là nguồn.

## Đã làm (PR5 — riêng tư: nhãn dính `local_only` + cổng `egress_ok`, nhánh `feat/ollama-privacy`, xếp chồng trên `feat/ollama-integration`)

Module mới `src/cfharness/privacy.py` (`hub.privacy` = `PrivacyService`; `egress_ok`, `effective_reasons`, `task_label`, `proposal_label`,
`on_ledger_commit`, `notify_event`, `mask_external`, `task_view`, `mask_run`, `filter_entries`, `viewer_cloud`) + `src/cfharness/privacy_rpc.py`
(RPC + CLI `cfharness privacy status|raise|lower|declassify|reset-knowledge`). Test `tests/test_local_only.py` (một ca mỗi dòng §5.2 + §5.3 + lõi),
ca mới trong `test_guard_classifier.py` (`nested_claude_local_only`), `test_manager_security.py` (nâng được / hạ, giải mật, trộn team bị chặn — lớp 1 + 2),
`test_sec_auth.py` (HUMAN_ONLY từ run agent, kể cả token người bị đọc trộm).

**Migration v39** (Python `store.migrate_v39_privacy`, idempotent — migration DUY NHẤT của chuỗi): cột `data_label TEXT` trên `runs, tasks,
task_comments, questions, approval_requests, skills, ledger_entries, mem_facts, mem_entities, mem_episodes`; bảng `knowledge_labels(scope, owner_id,
kind memory|user, entry_sha, label, ledger_entry_id, created_at)` (nhãn theo MỤC memory); index `runs_data_label`; điền nhãn cho run local_only cũ
(`run_opts.data_policy`) + task của chúng; 6 trigger: `privacy_runs_ins` (run_opts.data_policy → cột), `privacy_runs_task[_upd]` (run có nhãn → task),
`privacy_comments_ins`, `privacy_questions_ins`, `privacy_approvals_ins` (theo run/session/task có nhãn) — mọi writer, kể cả đường chưa biết, đều dán nhãn.

RPC mới: `privacy.status {agent?}`, `privacy.knowledge {agent}` (đọc, chỉ định danh), `privacy.raise {agent|team}` (người + điều phối viên),
`privacy.lower {agent|team, confirm=<id>}`, `privacy.declassify {kind, id | scope/owner/name | scope/owner/store/entry_sha}`, `privacy.reset_knowledge
{agent, confirm=<id>}` — tất cả ∈ `auth.HUMAN_ONLY`; ghi ∈ `MUTATING_PRIVACY` (bọc audit); chỉ `privacy.raise` ∈ `MANAGER_ALLOWED`; service còn `require_human`.
Tool hub-self điều phối viên `privacy_raise`. Event `privacy.raised|lowered|declassified|knowledge_reset` (summary, chỉ id). Cấu hình mới nhánh
`data_policy` (∈ `integrity.SECURITY_KEYS`, `privacy.validate_setting`): `notify`/`mcp` = `metadata|content`, `local_only_paths`, `local_only_filehub`,
`lane_write_folders`. CLI `privacy` ∈ `HUB_HUMAN_ONLY_CLI`.

**PR6 web phải gọi**: hạ mức = `privacy.lower {agent, confirm: <agent id>}` (đã nối: form sửa agent ở bước 2 gọi RPC này rồi mới `agent.update` phần còn
lại; `agent.update` tự nó TỪ CHỐI gỡ local_only); team = `privacy.lower {team, confirm}`; danh mục để hộp thoại chọn = `privacy.knowledge {agent}` +
`privacy.status {agent}`; giải mật từng mục = `privacy.declassify`; đặt lại = `privacy.reset_knowledge`. Hai thao tác sau CHƯA có nút web (chỉ CLI/RPC).

### §5.2 — trạng thái từng dòng

| # | Đường | Trạng thái | Cách đóng |
|---|---|---|---|
| 1 | Connector/MCP HTTP | Đóng | strict MCP (PR1) + `ENABLE_CLAUDEAI_MCP_SERVERS=false` trong env run ollama |
| 2 | CLI tự gọi ra ngoài | **Một phần** | biến tắt §3.3 (PR1) có test; PR0c (proxy đo 0 byte tới `*.anthropic.com`) + ca `selftest --live` CHƯA làm (cần chạy thật) |
| 3 | Sandbox egress / Web* | Đóng | PR1 (`allowedDomains=[]`, không WebFetch/WebSearch/Chrome); ngoại lệ theo agent qua bước 2 chưa có |
| 4 | Review fork/digest | Đóng | `ProviderRouting.source_local_only` → `effective_reasons` (task/team/workspace/chuỗi cha) + `egress_ok(cloud_model)` |
| 5 | graph_extract / graph_mirror | Đóng | định tuyến theo nhãn nguồn; mirror: mục memory có nhãn → `routed_oneshot(labelled=True)` (không routing → bỏ lượt); fact sinh ra mang nhãn (`_data_label` / run nguồn) |
| 6 | Tầng team/global/USER → agent cloud | Đóng | nhãn theo mục; `build_knowledge_blocks(hide_labelled)` cho run không phải ollama (MỌI tầng, kể cả tầng agent sau hạ mức), `skills_list|skill_view|memory_view|memory` tool, `memory.search`, graph `HIDE_LABELLED` qua `graph_hidden` (agent không local_only) |
| 7 | Luồng task + `task_show` + `session_search` | Đóng | task_label (tổ tiên + hậu duệ) ép run local_only ở submit/tick → worker/reviewer/lead cloud bị chặn; `task_show` của run cloud → metadata; `Visibility.hide_labelled` |
| 8 | Điều phối viên cloud | **Phần lớn** | `run_get|run_list|run_events|task_get|task_list|agent_get|approval_list|question_list` → metadata; `_push` tóm tắt tick → metadata; báo task xong → metadata; approval (`route_for`) + câu hỏi có nhãn → thẳng người; `manager_decide`/`question.answer` có nhãn bị từ chối. CHƯA lọc: `learn_feed`/`digest_get` (payload sự kiện học — thường là metadata nhưng `guard.blocked.detail` có thể mang đoạn chữ) |
| 9 | Telegram/Slack/digest | Đóng (digest: một phần) | `QueuedNotifier` → `notify_event`; `format_result`, thẻ câu hỏi, `send_approval` → `PRIVATE_TEXT` trừ `data_policy.notify: content`; gợi ý golden (đi vào digest) bỏ run có nhãn. Digest học vẫn có thể nêu tóm tắt ledger (metadata) |
| 10 | Eval/judge/canary/golden from-run | Đóng | gate: proposal có nhãn + agent cloud → `deferred_no_eval`; canary chỉ mẫu agent local_only; golden from-run có nhãn chỉ cho agent local_only; `_tasks_for`/qualify bỏ golden lấy từ run có nhãn khi agent không local_only; judge theo nhãn agent |
| 11 | Curator gộp + pha 2 | Đóng | `_agent_skills` loại skill có nhãn; pha 2 `route(labelled=)` khi agent còn skill có nhãn |
| 12 | Second opinion | Đóng | `ask(data_label=)` → `needs_human`, không gọi model |
| 13 | MCP `hub_*` | Đóng | `daemon._dispatch_inner`: caller token `mcp` + method ∈ `MCP_MASKED` → `mask_external`; `knowledge.show|skill|memory`, `memory.search|recall`, `session.search` lọc theo `viewer_cloud` |
| 14 | Điều phối viên ghi vào ngữ cảnh local_only | Đóng | `ManagerPermissions._privacy_rpc` (lớp 1 + 2): `team.member_set` trộn, `task.reassign` task có nhãn → cloud, `task.create`/`run.start` workspace/team/task cha có nhãn → agent cloud, `team.update` gỡ nhãn; + chặn ở `submit` |
| 15 | Giọng đọc web | Đóng (tĩnh) | `voice.js`: nội dung `private` → chỉ giọng `localService`, không có → không đọc; ô `data-private` (run/task/câu hỏi/agent có nhãn) không có nút micro (nhận dạng giọng chạy online). Island Điều phối chưa phát `data_label` (điều phối viên không thấy nội dung có nhãn) |
| 16 | Filehub lane flush | Đóng | `lane_private_ro`: cây lane của run có nhãn CHỈ ĐỌC (không đẩy) trừ `data_policy.lane_write_folders` |
| 17 | Gói chẩn đoán / hub export / agent export-clone | Đóng | support: bỏ raw của run có nhãn (`data_label` vào `RUN_COLUMNS`); hub export: `select_sessions` loại session có nhãn (`include_private` chưa có cờ CLI); agent export bỏ mục/skill/graph có nhãn (`excluded_local_only`); clone giữ nhãn (skill, mục memory, graph) |
| §5.3 | `nested_claude` | Đóng | `GuardContext.local_only` → `nested_claude_local_only` forbidden, trust full không gỡ |

### Lệch so với kế hoạch
- Nhãn của `session_messages` không có cột riêng: suy từ `runs.data_label`/`sessions.data_policy`/`tasks.data_label` (truy vấn `Visibility`).
- Hạ mức không bắt chọn giải mật/đặt lại trong cùng thao tác: an toàn nhờ LỌC (tri thức có nhãn không bao giờ vào prompt cloud), hai thao tác là RPC riêng.
- `privacy.raise` của người vẫn qua `agent.update` (revision mới, actor người/manager) — không qua ledger như cấu hình do học.
- Resume session cloud cũ sau khi nâng mức: `resolve_for_submit` ném `Blocked` (session cloud "thôi dùng") thay vì tự mở session mới.
- Task mang nhãn mà assignee/reviewer cloud: task chờ `blocked:` (không tự đổi người làm) — người/điều phối viên giao lại cho agent local_only.
- Proposal tầng team/global có nhãn vẫn áp dụng (mục ẩn với agent cloud); canary/eval chỉ trên agent local_only, không có thì `deferred_no_eval`.

### Việc còn lại
PR0c + ca `selftest --live` cho dòng 2; nút web giải mật/đặt lại tri thức + hộp thoại chọn khi hạ mức (PR6 nối RPC trên); cờ `hub export --include-private`;
lọc `learn_feed`/`digest_get` cho điều phối viên; island Điều phối gắn `data_label` cho sự kiện `mgr:reply` (hiện không cần: điều phối viên không nhận nội dung có nhãn).
