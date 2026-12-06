# Kiểm tra hiệu năng BE/FE — 2026-12-06 (hub `~/.cfharness` trên Mac mini 24 GB / 10 lõi)

## Số đo (`cfharness perf --window 1440`, `cfharness logs --level WARNING`, `logs/faults.log`)

| Chỗ | Đo được |
|---|---|
| Trang web | `GET /settings` p50 **120 s**, `GET /agents/{id}/edit` **60 s** (= chạm hạn RPC); `/login` 3 ms |
| Event loop daemon | `loop.lag` p95 443 ms, **max 153 s**; watchdog ghi 406 lần "loop đứng" từ 28/11 (đứng 16–93 s mỗi lần) |
| RPC chậm | `provider.status` 4,2 s · `web.notify` 2,6 s · `perf.report` 3 s · `audit.verify` 2 s · `account.list` 0,9 s |
| FE | ~300 KB JS+CSS/trang, gzip + cache `immutable`, longtask lớn nhất 63 ms → **FE không phải nguyên nhân** |
| Máy | swap **14,9 / 16 GB**, 11 triệu pageout; `llama-server` (Ollama, qwen2.5:14b) **9,8 GB RSS** thường trú; VM Docker 1,7 GB; 9 hub |
| DB | `hub.db` 1,0 GB (events 267 MB — 504k dòng, `hook.event` 122k, `usage.tick` 55k; FTS session 138 MB; session_messages 135 MB) |

## Nguyên nhân

1. **Thiếu RAM do AI local chạy chung máy.** Model 14B chiếm ~10 GB trên máy 24 GB → mọi tiến trình (9 daemon/web, `claude`, SQLite)
   bị đẩy ra swap. Một truy vấn SQLite bình thường 20 ms thành hàng chục giây khi trang DB phải đọc lại từ swap/đĩa.
2. **Daemon gọi SQLite đồng bộ trên event loop** ở các vòng nền. Stack lúc loop đứng (faults.log, 406 lần) trỏ vào:
   `learning/signals.on_run_terminal` → `store.query_events` (192 lần — vòng `repeat_pattern` truy vấn từng run, `ORDER BY` bằng B-tree tạm),
   `manager/service._active_runs` (51), `admin_overview._collect_v2` + `cost_since` (≈ 60), `auth._recent_runs` trong `_caller_for` (15 —
   chặn MỌI RPC), `learning_ops/regression`, `graph_quality.settle`, `recovery.purge_retention`, `curation.idle_minutes`, `schedules._follow`,
   `provider_qualify.check_live`. Mỗi cái nhanh khi máy rảnh, nhưng khi máy swap thì một lần chậm làm đứng CẢ daemon (web chờ RPC → 60–120 s).
3. DB phình: event nhiễu (`hook.event`, `usage.tick`, `reasoning.progress`) lưu vĩnh viễn tới khi retention xoá; FTS + transcript ~270 MB.

## Có nên viết lại BE bằng Rust?

**Không — không giải quyết được nguyên nhân.** Lag đến từ (1) hết RAM và (2) thiết kế chặn event loop, không phải tốc độ Python: viết
bằng Rust vẫn đứng nếu gọi SQLite đồng bộ trên luồng async và máy đang swap. Phần tốn thời gian thật là tiến trình `claude` và model, không
phải mã hub. Codebase ~142.000 dòng Python + 313 file test + hàng trăm bất biến bảo mật → viết lại là nhiều tháng và rủi ro hồi quy an
toàn rất lớn. Nếu sau khi sửa vẫn có điểm nóng CPU đo được, tách đúng điểm đó (vd proxy/gateway, bộ lọc log) thành dịch vụ Rust nhỏ.

## Việc sửa (ưu tiên)

| # | Việc | Tác dụng |
|---|---|---|
| F1 | **Đưa AI local ra khỏi máy chạy hub** (máy riêng / GPU box, Ollama sau `ai-local` gateway qua LAN; hub dùng `runtime.ollama.base_url` + `allow_lan`) — hoặc tạm thời dùng model nhỏ hơn (qwen2.5:7b ~5 GB) + `OLLAMA_KEEP_ALIVE` ngắn | Hết swap → hết phần lớn lag |
| F2 | Mọi truy vấn DB trong vòng nền + `_caller_for` đi qua `Store.read` (thread đọc, kết nối `mode=ro`) hoặc `asyncio.to_thread`; test quét: hàm async trong vòng nền không gọi `store.conn` trực tiếp | Daemon không bao giờ đứng vì DB |
| F3 | `signals.on_run_terminal`: một truy vấn gộp thay vì N truy vấn; index `events(run_id, type)`; cache `_recent_runs` | Bỏ điểm nóng số 1 |
| F4 | Không lưu `hook.event`/`usage.tick`/`reasoning.progress` vào DB (chỉ ring buffer) hoặc retention riêng 2 ngày; `VACUUM` sau lần dọn lớn | DB nhỏ lại ~3–4 lần |
| F5 | Trang `/settings`, `/agents/{id}/edit`: RPC chậm (`provider.status`, `account.list`, `update.check`) chạy song song có hạn giờ 2 s, phần chậm tải sau bằng htmx | Trang mở < 300 ms kể cả khi một nguồn chậm |
| F6 | Watchdog đã có: thêm cảnh báo admin khi swap > 70 % hoặc loop đứng > 5 s | Biết sớm |

## AI local chạy riêng + song song (`~/Workspace/ai-local`)

Hiện trạng gateway: OpenAI/Anthropic/Ollama-native, key theo ứng dụng, **1 request suy luận một lúc, bận trả 429**, chạy chung máy hub,
hub cfharness gọi Ollama TRỰC TIẾP (`:11434`, không qua gateway).
- **Tách máy:** chuyển Ollama + gateway sang máy riêng; các hệ gọi qua URL gateway. Hub cần gateway có thêm `/api/version|ps|show`
  (probe chỉ đọc của `provider_health`) và cho `runtime.ollama.base_url` trỏ tới gateway có key (secret).
- **Song song:** `OLLAMA_NUM_PARALLEL=N` cho một model phục vụ N request cùng lúc (dùng chung trọng số, thêm KV cache mỗi khe); gateway đổi
  "429 khi bận" thành **hàng đợi có ưu tiên + chia công bằng theo key/Studio** (người đang chờ > việc nền), trả vị trí chờ; nhiều máy model
  → gateway cân tải. Hub đặt `runtime.ollama.max_concurrent` = N.
