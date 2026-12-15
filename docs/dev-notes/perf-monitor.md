# Đo hiệu năng — phần nào chậm (FE / web / daemon)

Bối cảnh: người dùng báo chuyển tab menu, chuyển luồng ("Luồng" ở trang Điều phối) và trả lời chậm. Công cụ này cho biết chậm ở
trình duyệt, ở tiến trình web hay ở daemon — BẬT sẵn, chi phí gần bằng 0, dữ liệu chỉ ở RAM (tối đa 60 phút, mất khi khởi động lại).

Dùng lại cái đã có: access log `cfharness.rpc` của daemon (đã đo `duration_ms` mỗi RPC, `logs.slow_rpc_ms` → `rpc.slow`) giờ nạp thêm vào
tổng hợp cuộn; log web vẫn là `web.jsonl` (`logs.setup_logging`). Không có hệ thống song song, không bảng DB mới.

## Đo gì

| Phía | Metric | Ở đâu |
|---|---|---|
| Trình duyệt (`static/perf.js`) | `nav.ttfb`, `nav.dcl`, `nav.load` (Navigation Timing, tính từ đầu điều hướng) | mỗi lần tải trang |
| | `htmx` — `htmx:beforeRequest` → `htmx:afterSettle` (lỗi/204/286: `afterRequest`), khoá theo route của request | mỗi request htmx (kể cả polling) |
| | `switch.tab` / `switch.ws` — bấm link menu (`nav.nav`, `nav.tabbar`) / tab luồng (`.ws-tab`, form "Chuyển") → trang mới `load` xong (mốc lưu `sessionStorage`, bỏ nếu > 30 s hoặc trang đích khác) | chuyển tab/luồng |
| | `sse.first` — mở/nối lại EventSource → message đầu tiên | mọi luồng SSE (bọc `window.EventSource`) |
| | `sse.lag` — `ets` (ts của event trong daemon) → lúc trình duyệt nhận; tối đa 2 mẫu/giây/luồng. Hai máy lệch đồng hồ (qua tunnel) thì số này lệch theo | `/sse/run`, `/sse/firehose`, `/sse/tasks`, `/sse/manager` |
| | `longtask` — JS chặn luồng chính ≥ 50 ms (Chrome/Edge) | |
| Web (`web/perf_pages.py`) | thời gian mỗi request theo `METHOD route-template` (không tính `/sse/*`, `/static/*`, beacon) + phân rã: số lần/ms RPC theo method, ms render template | `PerfMiddleware` |
| | RPC theo method như web thấy (gồm mở socket + chờ) — cột "p95 web thấy" | |
| Daemon (`perf.py`) | thời gian xử lý mỗi RPC theo method (mọi client), trừ method chờ lâu theo thiết kế (`daemon.SLOW_EXEMPT`) | `Daemon._access_log` |
| | `loop.lag` — độ trễ event loop của daemon: mỗi giây ngủ 1 s rồi so giờ thức thật với giờ hẹn (trễ = loop bị code đồng bộ chặn). Nằm trong bảng RPC daemon như một khoá riêng; `perf.stats.loop` có thêm giá trị gần nhất + lớn nhất từ lúc khởi động. Trên Windows nền ~0–16 ms (độ phân giải đồng hồ) | `Daemon._loop_lag` |

Tổng hợp: thùng 1 phút × 60, mỗi thùng giữ count/sum/max + 32 mẫu ngẫu nhiên (`array('f')`) → p50/p95 có trọng số; tối đa 256 khoá mỗi
bảng (thừa → `(khác)`). Bộ nhớ trần ~2 MB mỗi bảng.

Khoá chỉ là metadata: route template (`/runs/{id}`, không bao giờ id thô), tên method, tên metric. Beacon gửi đường dẫn trang, server
ánh xạ về route template bằng chính router; không nội dung trang/tin nhắn.

## Xem ở đâu

- Web: **Hệ thống → Hiệu năng** (`/perf?w=15`) — 3 bảng sắp theo p95: Trình duyệt, Web (BE), RPC daemon. JSON: `/perf.json?w=15` (cần phiên web).
- Từng request: devtools → Network → chọn request → **Timing** — header `Server-Timing`: `app` (tới lúc gửi header), `rpc` (tổng, số lần),
  `tpl` (render), `rpc-<method>` (top 6). RPC chạy đồng thời (`gather_ordered`) → `rpc` là TỔNG thời gian từng RPC, có thể lớn hơn `app`.
- Request chậm: `/logs?logger=cfharness.web.perf` hoặc `cfharness logs --proc web --level warning` — dòng `http.slow` có `route`, `status`,
  `duration_ms`, `rpc_n`, `rpc_ms`, `render_ms`. RPC chậm phía daemon: `rpc.slow` trong `hub.log` (đã có từ L2).
- Terminal / agent của người: `cfharness perf [--window 15] [-n 15] [--json]` → RPC `perf.stats` (daemon RPC + ảnh chụp FE/BE mà web đẩy
  lên qua `perf.report` tối đa mỗi 30 s). Cả hai RPC HUMAN_ONLY; `perf` ∈ `HUB_HUMAN_ONLY_CLI` (agent trong run không gọi được).

Đọc nhanh: `switch.*` cao mà `nav.ttfb` cũng cao → chậm ở server: xem bảng Web, route đó có `rpc` lớn không, rồi bảng RPC daemon xem
method nào. `nav.ttfb` thấp mà `nav.load`/`longtask` cao → chậm ở trình duyệt (JS/CSS/ảnh). Mọi trang đầy đủ đều gọi `render()` →
`approval.list` + `estop.get` + `question.list` + `hub.frozen` + badge admin/inbox — chi phí nền của mỗi lần chuyển tab.

## Cấu hình (`config.yaml`, `cfharness config set …`)

| Khoá | Mặc định | Ý nghĩa |
|---|---|---|
| `perf.enabled` | `true` | `false`: web không đo, không thêm `Server-Timing`, bỏ beacon (daemon vẫn đo RPC — một lệnh cộng trong RAM) |
| `perf.slow_ms` | `1500` | request web chậm hơn → WARNING `http.slow` (0 = tắt) |
| `perf.window_min` | `15` | cửa sổ mặc định của bảng (1–60) |
| `perf.loop_lag_warn_ms` | `250` | event loop daemon bị chặn lâu hơn → WARNING `loop.lag` (`duration_ms` = thời gian bị chặn) trong `hub.log` (0 = tắt cảnh báo, vẫn đo) |

Web không đọc `config.yaml`: nhận `perf.*` trong phản hồi `perf.report` (≤ 30 s sau khi đổi). Ngưỡng `rpc.slow` vẫn là `logs.slow_rpc_ms`.

## RPC đọc chạy ngoài event loop

Daemon chạy mọi handler trên MỘT event loop; truy vấn SQLite đồng bộ chậm làm đứng mọi RPC khác và mọi luồng SSE. Các RPC chỉ đọc nặng
(`daemon.OFFLOAD_READS`: `run.list`, `events.query`, `task.list`, `learn.feed`, `learn.proposals`, `report.get|hangs|kpi|overhead|cost`,
`approval.stats`, `audit.list|activity`, `system.list`) chạy qua `Store.read` trên 2 luồng đọc, mỗi luồng một kết nối `mode=ro` (WAL cho
đọc song song với writer). Trên luồng đọc `store.conn` trả kết nối chỉ đọc, nên service đọc qua `store.conn` không phải sửa; lỡ ghi → lỗi
`readonly database` (vẫn một writer duy nhất). Kết nối ghi ở chế độ autocommit, `tx()` không giữ qua `await` → mọi lần ghi trước lượt đọc đã
commit, lượt đọc thấy ngay. Thêm method: handler đồng bộ, chỉ SELECT, không đụng trạng thái RAM dùng chung → thêm vào `OFFLOAD_READS` + ca
so kết quả trong `tests/test_daemon_offload.py`. Đo trên bản sao hub.db 1,5 GB: xem PR `perf/daemon-offload-reads`.

Còn trên loop (chưa chuyển): `memory.search` (0,8–1,4 s lần đầu — graph/vector giữ kết nối riêng, cần xem riêng), `learn.status`
(đọc policy), `tui.snapshot`/`tui.agent_state`/`hub.status` (trộn trạng thái RAM), backfill khi mở `events.subscribe`.

## Dọn event loop — 2026-12

Hub thật (hub.db 1,2 GB, máy load ~14, swap 4,6/6 GB, daemon RSS ~80 MB — bị đẩy ra swap): từ 30/11 có 62.724 `loop.lag` (p50 845 ms,
p90 2,4 s) và 622 `loop.stall` ≥ 15 s; sau v0.2.51 vẫn đứng tới 44 s. Đo trên bản sao DB: phần lớn truy vấn ở các stack trong
`faults.log` chỉ 0,1–30 ms khi chạy riêng — loop đứng vì MỌI việc trên loop đều trả giá phân trang, nên việc đọc nặng/lặp lại phải ra
khỏi loop. Đã chuyển (PR `perf/event-loop-offload`):

- `curation.tick` → `idle_minutes_async` (luồng đọc) + `Store.last_activity_at()`: `MAX(COALESCE(ended_at, queued_at))` quét cả `runs`
  (1,3 s trên bản sao) → hai câu theo index (< 1 ms); `learning_ops/curator.idle_for_min` dùng chung.
- `graph_quality`: `tick_async`/`settle_async` — đọc lượt dùng + `_bad_runs` ở luồng đọc, ghi trên loop (UPDATE kèm điều kiện `outcome` lúc
  đọc → lượt chốt chen giữa không cộng độ tin cậy hai lần); kế hoạch consolidation (`_plan_all`) dựng ở luồng đọc.
- `regression.check_agent/check_all`: danh sách theo dõi, run cửa sổ/mốc, signal correction đọc ở luồng đọc (`_watch_state`,
  `_window_metrics`, `_watching_agents`); ghi `regression_watch` vẫn trên loop.
- `manager.maybe_tick`: phần đọc (`_tick_reads`: run manager còn sống, việc mở, dấu vân tay) ở luồng đọc; kiểm lại `_active_runs` trên
  loop ngay trước `_tick` (không await xen giữa) nên không chồng run nhịp.
- `auth`: `_recent_run(pid)` tra một pid (index `runs_started_pid`) thay vì nạp mọi run 24 h ở mỗi RPC qua socket.
- `claude_source.account_config_dir` (mỗi `guard.check` qua `hub_mcp_servers`): chỉ kiểm tài khoản tồn tại (`_require_row`), không dựng
  Account kèm chi phí hôm nay (2 truy vấn `runs`).
- `RunManager.tick`: `p01_waiting` (get_run cả hàng đợi + truy vấn `tasks`) tính LƯỜI — chỉ khi gặp run P2 ollama, trên ảnh chụp hàng đợi
  trước vòng lặp.
- `GuardService.check`: mẫu chặn theo repo (`git rev-parse` + `git remote -v`) tính trong thread rồi truyền vào `context_for(repo_deny=…)`;
  lease chế độ `files`: `leases.io_needed` (trên loop, rẻ) → `run_io` (băm file, `git diff --cached` — thread) → `check(io=…)`; lấy lease
  vẫn đồng bộ, nguyên tử. Xử lý TODO ở `workspace-parallel.md`.
- Đã xác nhận từ trước: `signals.on_run_terminal` (v0.2.51), `admin_overview` (D4), golden `_human_touched`, retention (v0.2.50).

Cổng hồi quy: `tests/test_event_loop_blocking.py` — `LoopBlockDetector` (thread chụp stack thread loop khi loop im > 80 ms) + progress
handler làm chậm kết nối GHI theo khối lượng VM (mô phỏng DB lớn + phân trang; luồng đọc không bị làm chậm). Kịch bản nhiều agent, ~20k
run, run chạy xong, task, guard.check, vòng nền → không lần đứng ≥ 250 ms nào có frame `cfharness`. Trên origin/main trước PR: đỏ
(`idle_minutes` ~420 ms, `regression.check_agent` ~680 ms); sau PR: 0 lần đứng > 80 ms.

Còn lại (chưa chuyển, có lý do): `dispatcher.tick` (git của worktree cô lập trong `maybe_isolate`, `integrator.reconcile`) — tick đồng bộ
giữ claim nguyên tử, chuyển cần làm dispatcher async; `RunManager._prepare_spec` còn gọi `repo_deny_patterns` + `context_for` trên loop
lúc spawn; `hook.observe` → `leases.after_write` băm file ≤ 2 MB (RPC đồng bộ, test gọi trực tiếp); `provider_qualify.check_live` (chỉ hub
bật Ollama); `pipeline._supersede` (đã theo index `proposals_status`, 0,x ms — mẫu trong faults.log là trùng thời điểm phân trang).

## Bảo mật beacon

`POST /perf/beacon`: `navigator.sendBeacon` không đặt được header → thân `text/plain` chứa JSON `{csrf, k, s: [{m, r, d}]}`; server kiểm
phiên + `origin_guard` + CSRF + khoá phiên ngoài cookie (`k`) như `post_guard`, trần 32 KiB và 200 mẫu (413), `m` ∈ `FE_METRICS`, `d` trong
0..600 000 ms, `r` phải bắt đầu `/`; mẫu sai bị bỏ lẻ. Beacon không gia hạn phiên (như polling/SSE). Trả 204.

## Chưa làm

- Không lưu mẫu xuống đĩa (ngoài dòng `http.slow`/`rpc.slow` trong log) — khởi động lại là mất bảng.
- Không đo thời gian "trả lời" của điều phối viên/agent end-to-end (gửi tin → reply) — hiện chỉ thấy qua `sse.lag` + RPC `manager.chat`.
- `sse.lag` phụ thuộc đồng hồ hai phía (cùng máy thì chính xác).
- Test: `tests/test_perf_monitor.py`, `tests/test_daemon_offload.py` (đọc ngoài loop + `loop.lag`).

## RPC đắt + DB phình (plan-parallel-perf-mcp-accounts §A.2/§A.3, 2026-12-15)
- `audit.verify` (mcp_server/rpc.py → `AuditChain`): mặc định TĂNG DẦN từ `hub_state audit.verified_through` (dòng cuối đã kiểm liền mạch,
  vẫn đối chiếu bản neo mỗi lượt); `full=true`/`--full` = cả bảng; kết quả tăng dần nhớ `audit.verify_cache_s` khi bảng không có dòng mới;
  kiểm cả bảng ở nền mỗi `audit.full_verify_interval_s` (luồng phụ, bỏ lượt khi sao lưu/xuất gói). Lệch kế hoạch: mốc bắt đầu là dòng đã
  kiểm liền mạch chứ không phải bản neo mới nhất — bản neo ghi mỗi giờ kể cả khi dòng cũ đã bị sửa (chưa ai kiểm) nên bắt đầu từ neo sẽ
  bỏ sót; chuỗi gãy → xoá mốc (lần sau cả bảng). Không tìm thấy bề mặt web nào gọi `audit.verify` theo lượt xem trang trong repo hub —
  488 lần/14 ngày đến từ client ngoài (CLI/script); mỗi lần giờ chỉ đọc vài dòng.
- `perf.stats` nhớ 5 s (khoá gồm `web_at` → ảnh chụp mới làm mất hiệu lực); `perf.report` vốn rẻ (chỉ gán RAM, web đẩy tối đa 30 s/tiến
  trình) — 3.443 s/898 lần là do event loop bị chặn (§A.1), không nhớ thêm. perf.js không gửi lô theo nhịp khi tab ẩn.
- Chat lỗi vĩnh viễn: Telegram đã có từ D5 (v0.2.51, ngừng sau lần lỗi ĐẦU — số liệu 7.000 lần gửi hỏng là trước khi D5 lên hub thật;
  không thêm ngưỡng N). Mới: `diagnose` báo `chats_unreachable` (mọi chat chết → thẻ kênh "error") / `some_unreachable`; Slack cùng cơ chế
  (`channel_not_found`/`user_not_found` → chat_not_found, `not_in_channel`/`is_archived`/`cannot_dm_bot`/`user_disabled` → blocked), gỡ khi
  chat nhắn lại bot hoặc được cho phép lại; `slack.status.unreachable_chats`.
- Retention theo loại (migration v45, `recovery.short_event_types`): loại debug/detail + `retention.events_short_types` giữ
  `retention.events_debug_days` (3), trừ `retention.events_keep_types`; trigger `events_no_delete` thêm mốc `retention_cutoff('events:<type>')`.
  Quét retention theo khoảng rowid (`_rowid_bound`, biên 10.000 dòng) thay vì quét cả bảng. Index mới `signals(kind, created_at)`;
  `reports.lock_wait_stats` bỏ `+type` (trước: SCAN events). Test EXPLAIN: `tests/test_rpc_db_perf.py::test_hot_queries_use_indexes`.
- `db_maintenance.py` (`hub.db_maintenance`, cấu hình `db_maintenance.*`): incremental_vacuum theo lô khi DB ở INCREMENTAL; DB cũ → một lần
  VACUUM đầy đủ (đặt INCREMENTAL) trong `quiet_hours`, tối đa mỗi 7 ngày, khi rảnh, ngoài cửa sổ sao lưu, giữ `backup._LOCK` +
  `hub_transfer._LOCK` trong lúc chạy. Rủi ro: VACUUM giữ khoá ghi suốt thời gian chạy → writer của daemon CHỜ (busy_timeout nới 10 phút)
  — hub khựng trong lượt đó (chỉ một lần trên hub cũ).
