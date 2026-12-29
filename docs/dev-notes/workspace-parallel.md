# Workspace song song: khoá, worktree, tích hợp

Mục tiêu: agent làm song song trên cùng repo khi không ghi đè nhau; khi cần cô lập thì hub tự tách worktree rồi ghép lại.
Bối cảnh đo thật (25/10–22/11/2026, một hub): ~10% lượt khởi chạy task phải chờ khoá repo, ~38 giờ chờ; nóng nhất
commonweblib, workflowswebapp, các worktree `_wt` dùng chung, web-project-docs. 247/1.106 task chạy trong `_wt` (worktree do
agent/hub tạo, lưu kind `dir`), 0 task dùng kind `worktree`.

## Lỗi đã xác nhận (v0.2.29)
| # | Lỗi | Chỗ |
|---|---|---|
| B1 | kind `worktree` (cwd = repo, `claude --worktree`): dispatcher coi không khoá (`key_for(path,"worktree")` → None) nhưng `RunManager._lock_key` khoá GỐC repo chính → task "running" mà run nằm hàng đợi | `dispatch/dispatcher.py` `_lock_block`, `runs.py` `_lock_key` |
| B2 | kind `worktree`: không checkpoint/diff/revert; `bypassPermissions` được phép dù cwd là checkout chính | `runs.py` (checkpoint chỉ `dir`), `runtime/claude_cli.py` |
| B3 | Khoá không được nhả khi recovery không resume run (auto_resume tắt, hết trần, resume_conflicts, agent pause, ESTOP, freeze, task blocked); không có lệnh gỡ khoá; không có event khoá | `recovery.py`, `guard/locks.py`, `dispatch/rpc.py` |
| B4 | `extra_write_roots` ghi vào repo khác mà không lấy khoá repo đó | `runs.py` `_lock_key` |
| B5 | Thư mục không phải git: cha và con có khoá khác nhau → hai run ghi cùng file | `workspace.py` `WorkspaceLocks.key_for` |
| B6 | Không ai dọn worktree (`housekeeping` chỉ nhận kind `worktree`, chỉ báo); slug nhánh trùng (`a/b` = `a-b`, cắt 80 ký tự); không kiểm `core.longpaths`; metadata worktree bị bỏ khi tạo task | `workspace.py` `ensure_worktree`, `tasks.py`, `housekeeping.py` |
| B7 | diff/revert giả định một người ghi mỗi repo (gán mọi thay đổi trong run cho run) | `workspace.py` `compute_diff`/`revert` |
| B8 | Rule SOUL của agent mâu thuẫn template manager (nhiều agent "never create worktree"); SOUL là bản sao theo máy nên phải đưa rule chung vào CODE (prompt hub chèn) | `prompt.py`, `templates/*.yaml` |

## Thiết kế theo luồng (mỗi luồng một nhánh, ghép vào `feat/workspace-parallel`)

### A — Khoá đúng & gỡ được (`ws/locks`)
- Một hàm duy nhất tính khoá cho task/run, dùng ở CẢ `dispatcher._lock_block`, `RunManager._lock_key`, `RunManager.lock_pending`,
  `TaskService._same_lock_tasks` (B1). Kind `worktree` (đường cũ): khoá = thư mục worktree `<repo>/.claude/worktrees/<tên>`
  (realpath, có thể chưa tồn tại), KHÔNG khoá repo chính.
- B2: checkpoint/diff cho kind `worktree` trên thư mục worktree khi đã tồn tại; bỏ `bypassPermissions` khi kind `worktree` mà cwd là checkout chính.
- B3: `recovery.reconcile` + đường không resume → nhả khoá của session không còn run sống. `RepoLocks` có quét người giữ chết
  (`is_active(session_id)` = có run `queued|running|waiting_human` của session) ở `try_acquire`/`blocked_for`.
  `guard.lock_waiting_ttl_s` (mặc định 14400): run `waiting_human` quá TTL → khoá nhả (resume sau đó xin lại, kiểm `resume_conflicts`).
  RPC `workspace.unlock {path|key, force}` (HUMAN_ONLY, MUTATING, audit) + CLI `cfharness workspace unlock <path>`.
  Event `workspace.lock_acquired|lock_released|lock_blocked` (thêm `EVENT_LEVELS`), payload {key, session_id, run_id, reason}.
- B4: run giữ NHIỀU khoá: khoá cwd + khoá mỗi `extra_write_roots` (theo cùng hàm). Giao diện `RepoLocks` giữ nguyên; thêm
  `try_acquire_many(keys, session_id, run_id)` nguyên tử (tất cả hoặc không). `ActiveRun.lock_key` giữ khoá chính, thêm `lock_keys`.
- B5: khoá thư mục không phải git xung đột với khoá là cha/con của nó (so tiền tố đường dẫn đã chuẩn hoá, không phân biệt hoa thường trên Windows).

### B — Vòng đời worktree (`ws/worktree`)
- `ensure_worktree(...)` trả thêm metadata: `{"repo","branch","base","path","owned","created_at"}` (giữ hàm cũ trả tuple cho tương thích
  hoặc thêm `ensure_worktree_meta`). Slug: `<repo>-<nhánh đã làm sạch, ≤40>-<sha1(nhánh)[:6]>` → không trùng. Cảnh báo khi
  Windows + `core.longpaths` chưa bật (không tự đổi cấu hình người).
- `tasks.create`: lưu `workspace = {"kind":"dir","path":<wt>,"worktree":<metadata>}`. Kind `worktree` + `path=repo` (đường B cũ)
  → chuyển thành đường A: `ensure_worktree(repo, branch="cfh/<name hoặc task id>")` (task mới; task cũ vẫn chạy như A định nghĩa).
- Phụ thuộc: `link_deps(wt, repo, mode)`; `workspace.deps` ∈ `link|install|none` (mặc định `link`): `package.json` + lockfile
  giống hệt repo chính → junction (Windows `mklink /J`, POSIX symlink) `node_modules`; khác → ghi `deps.needs_install=true` vào metadata
  (prompt sẽ nói agent chạy `npm ci`). Ghi `deps` vào metadata.
- `remove_worktree(meta)` an toàn junction: gỡ junction/symlink `node_modules` TRƯỚC (không đi theo link), rồi `git worktree remove`
  (không `--force` khi còn link), rồi `git branch -d` nếu đã merge. `housekeeping`: nhận worktree qua metadata; `cleanable` khi task
  xong + worktree sạch + nhánh đã merge vào base (hoặc đã có trên remote). CLI `cfharness worktree list|clean [--dry-run]`.

### C — Rule chung trong prompt + template + plan (`ws/prompt`)
- `prompt.py`: khối "Workspace rules" (tiếng Anh) hub chèn cho MỌI run có workspace ghi, theo ngữ cảnh: đang ở worktree do hub cấp
  (nhánh, base, cần `npm ci` hay không) hay checkout chính (khoá repo; không `git worktree add` tự phát trên checkout chính — nhờ lead
  tạo task kèm `worktree`; không `git add -A`/`commit -a` gom việc người khác; không checkout/switch nhánh của checkout chính).
  Bật/tắt `prompt.workspace_rules` (mặc định true). Khối này đứng SAU quy ước hub, TRƯỚC SOUL, và được tính vào hash prompt.
- `templates/*.yaml` (manager/coder/reviewer): thống nhất với khối trên.
- `dispatch/plan.py` `PLAN_SCHEMA`: mỗi subtask thêm `isolate: bool` (tuỳ chọn) — lead yêu cầu worktree riêng cho subtask.
  Luồng D dùng trường này.

### D — Tự cô lập & tích hợp (`ws/integrate`, sau A+B+C)
- `workspace.isolate` ∈ `never|auto|always` (mặc định `auto`; ghi đè theo team `TeamPolicies` và theo task). `auto`: task ghi trên repo git
  mà repo đang có task mở khác cùng khoá, hoặc subtask có `isolate=true` → hub tạo worktree.
- Task gốc có nhánh tích hợp `cfh/<root8>` trong worktree tích hợp; subtask tách nhánh `cfh/<root8>/<task8>` từ nhánh tích hợp.
- Subtask `done` → bước integrate (dưới khoá worktree tích hợp): auto-commit thay đổi chưa commit của subtask, `merge --no-ff`
  (`rerere`). Xung đột tầm thường (chỉ lockfile/khoảng trắng) → tự xử; còn lại → `merge --abort`, tạo task `merge` cho assignee
  của subtask (workspace = worktree tích hợp, danh sách file xung đột); thất bại → approval người.
- Task gốc xong → để nhánh tích hợp + báo (không push/không đụng nhánh người trừ fast-forward khi checkout chính sạch và đang ở base
  và `workspace.integrate.fast_forward=true`, mặc định false) → dọn worktree con qua `remove_worktree`.

#### D — đã làm (`src/cfharness/dispatch/integrate.py`, test `tests/test_workspace_parallel_integrate.py`)
- **Quyết định lúc DISPATCH** (`TaskDispatcher._dispatch_ready` → `Integrator.maybe_isolate`), không lúc tạo task: phản ánh khoá
  thật ngay trước khi chạy; worktree tạo đồng bộ (git) trước `runs.submit`, prompt dựng SAU khi đổi workspace nên khối "Workspace
  rules" thấy nhánh. Chỉ task con (`origin_task_id` → task `kind=root`) — task đứng riêng không có chỗ ghép nên giữ hành vi cũ.
- **Chế độ**: `workspace.isolate` (never|auto|always, mặc định auto) ← `TeamPolicies.isolate` ghi đè. Task: `workspace.isolate=true`
  (kế hoạch lead / hub-self `task_create isolate`) cô lập khi chế độ ≠ never; `false` = không cô lập task đó. `never` của người/team
  là cứng (agent không vượt được). `auto` cô lập khi: task yêu cầu; `_lock_block` = workspace_locked; `_same_lock_tasks` thấy task mở
  KHÁC cùng khoá (trừ task gốc + hậu duệ của chính nó — chúng chạy sau); hoặc task gốc đã có nhánh tích hợp trên repo đó (giữ mọi
  phần việc về một chỗ). Không cô lập: task đã từng chạy (resume phải cùng chỗ), agent chỉ đọc, không phải git, đã có worktree,
  có tổ tiên đã chạy thẳng trên checkout chính của repo đó (để thấy thay đổi chưa commit của nó). Lỗi git khi tách → lý do `conflict`: comment +
  chạy như cũ; `requested|integration|always`: task bị chặn (xem "Sửa sau review"). Task con có tổ tiên cô lập chưa ghép xong → `wait_reason=integration_pending`.
- **Nhánh**: tích hợp `cfh/<root id>/integration` (worktree `_wt/<slug>`, tạo lười ở lần cô lập đầu từ nhánh hiện tại của repo = base),
  task con `cfh/<root id>/<task id>` tách từ nhánh tích hợp (`worktree.base` = nhánh tích hợp → `remove_worktree` xoá nhánh con khi
  đã ghép). Vướng ref: `workspace.ref_collision` kiểm tường minh (git không giữ cùng lúc `cfh/x` và `cfh/x/…`); `ensure_worktree_meta`
  báo lỗi rõ cho mọi đường tạo (kể cả đường B cũ `cfh/<task id>`), luồng D chọn tiền tố khác: `cfh/<root>-int`, `cfharness-int/<root>`.
- **Ghép** (`_after_done` → `Integrator.on_done`, TRƯỚC `_promote`/`_refresh_root`): giữ khoá cả worktree tích hợp lẫn worktree con
  (session `integrate:<root>`, nhả ngay trong cùng lượt; bận → `pending`, tick thử lại). Auto-commit thay đổi chưa commit của task con
  (`cfh: task <id> — <title>`), worktree tích hợp phải sạch, `merge --no-ff --no-verify` với `-c rerere.enabled=true -c
  rerere.autoUpdate=true` (hook đã tắt qua `GIT_SAFE_ARGS`; thiếu user.name/email → danh tính `cfharness`). Xung đột chỉ ở lockfile
  (`MERGE_LOCKFILES`: npm/yarn/pnpm/Cargo/poetry/uv/…) → lấy bản nhánh tích hợp + `needs_lockfile_refresh`; còn lại → abort, thử lại
  `-Xignore-space-change` (`how=whitespace`); vẫn xung đột → abort + task `Merge: <title>` (assignee của task con, team của task gốc,
  workspace = worktree tích hợp, body tiếng Anh liệt kê file + hai nhánh + các bước; `workspace.merge_for`). Trong lúc có task merge mở,
  task con khác xong được xếp `pending` (không đụng worktree tích hợp). Task merge xong → hub kiểm nhánh con đã nằm trong nhánh tích hợp
  (merge đã giải hết mà chưa commit → hub commit); không → task gốc `blocked` kèm việc người phải làm; task merge bị blocked → task gốc
  blocked với lý do riêng. Người ghép tay + commit + `task unblock` → tick (`Integrator.reconcile`) kiểm lại (`how=manual`; không commit hộ merge dở).
- **Task gốc xong** (`_refresh_root`: `Integrator.gate` — mọi task con cô lập phải đã ghép; rồi `finalize`): gỡ worktree con đã ghép qua
  `remove_worktree(locks=…)`; nhánh tích hợp + worktree của nó để nguyên (dọn bằng `cfharness worktree clean` khi đã merge vào base —
  `housekeeping.worktree_entries` đọc `workspace.integration.worktree`); fast-forward base ở checkout chính CHỈ khi
  `workspace.integrate.fast_forward=true` + checkout chính sạch + đang ở base (`merge --ff-only`). Kết quả: `result_json.integration
  {branch, path, base, merged, needs_lockfile_refresh, fast_forward, cleaned}` + dòng "Cần bạn"/"Còn mở" trong `result_summary`
  (`task_report.compose_root(open_extra, need_extra)`).
- **Trạng thái** ở task gốc `workspace.integration = {repo, branch, prefix, base, base_commit, path, worktree, children, merged[{task,
  branch, commit, how, merge_task?, lockfiles?}], conflicts[{task, branch, files, merge_task, status open|failed|resolved, reason}],
  pending, needs_lockfile_refresh, finalized, cleaned, fast_forward}`; task con `workspace.isolation = {root, reason
  requested|conflict|integration|always, origin_path, at}`; task merge `workspace.merge_for`. Ba khoá này chỉ hub ghi: `tasks.create`
  bỏ chúng khỏi workspace nhận từ ngoài (`integrate.strip_internal`), task con không kế thừa `integration` của task gốc.
- **Event** (EVENT_LEVELS + `docs/schema/event.v1.json`): `task.isolated {root_id, branch, path, base, reason}`, `task.integrated
  {root_id, branch, into, commit, how clean|lockfile|whitespace|whitespace+lockfile|merge_task|manual, needs_lockfile_refresh,
  merge_task_id?}`, `task.integration_conflict {root_id, branch, into, files, merge_task_id}`.
- **Sửa khi gộp A+B+C**: test A (B1/B2) dựng task kind `worktree` cũ thẳng trong DB (B đổi kind này lúc tạo); test C dùng worktree thật;
  `remove_worktree(locks=)` + `worktree.list|clean` không gỡ worktree còn người giữ khoá SỐNG (khoá chết được sweep trước); hub-self
  `task_create` của lead có `isolate` + `worktree {branch, base?, path?}` (chỉ repo của task gốc); khối Workspace rules nhận cwd là thư
  mục con của worktree (task cô lập giữ thư mục con tương đối của workspace gốc).
- **Giới hạn / chưa làm**: một repo mỗi task gốc; task con của task gốc đường B cũ (kind `worktree`, B đổi thành `cfh/<task id>` lúc tạo)
  và `worktree` do lead/người chỉ định KHÔNG được ghép tự động; task con chạy trên checkout chính trước khi có nhánh tích hợp thì việc của nó
  nằm ở checkout chính (không vào nhánh tích hợp); git chạy đồng bộ trong tick (như `tasks.create` của B); không sinh lại lockfile;
  không push. Chưa có thay đổi `CHANGELOG.md` (người tích hợp ghi).

### E — Khoá theo file (`ws/leases`, sau A; tuỳ chọn bật)
- `guard.repo_lock` ∈ `repo|files|off` (`true` = `repo`, giữ hành vi cũ). `files`: run giữ khoá repo kiểu CHIA SẺ; Edit/Write/MultiEdit/
  NotebookEdit lấy lease theo file (repo key + đường dẫn tương đối chuẩn hoá) trong `GuardService.check`, kèm sha256; khác session giữ → deny
  ngay kèm tên người giữ; file bị sửa ngoài lease → deny "đọc lại file".
- Bash đổi trạng thái chung (git checkout/switch/reset/rebase/merge/pull/stash, `add -A`/`add .`/`commit -a`, npm/yarn/pnpm/pip install,
  ghi lockfile) cần khoá repo ĐỘC QUYỀN; không lấy được → deny + gợi ý worktree.
- B7: diff/revert của run giới hạn theo các file run đã lease; không revert file đang bị session khác lease.

**Đã làm (nhánh `ws/leases`):**
- Cấu hình: `guard.repo_lock` ∈ `repo|files|off` (+ `true`/`false` cũ), đọc DUY NHẤT qua `guard/locks.repo_lock_mode` (RunManager,
  WorkspaceLocks, guard, `learning/runtime` cho prompt; dispatcher không đọc trực tiếp nữa vì `lock_keys` trả rỗng khi `off`). Kiểm ở
  `config.validate_setting`. Mặc định vẫn `repo` → hành vi cũ y nguyên. `guard.lease_exclusive_ttl_s` (600) cho dấu độc quyền của Bash.
- Khoá repo chia sẻ: `RepoLocks` thêm map `hub_state.repo_locks_shared` ({khoá: {session: người giữ}}) + tham số `mode` (`shared|exclusive`,
  None = `default_mode()`) ở `blockers`/`blocked_for`/`try_acquire*`. `WorkspaceLocks.default_mode()` = `shared` khi `files` → `tick`/
  `_run`/dispatcher `_lock_block` không cần sửa: chỉ người giữ ĐỘC QUYỀN chặn. `lock_pending` trả False ở chế độ `files`. `list()` (RPC
  `workspace.locks`) giữ nguyên = khoá độc quyền; thêm `list_shared()`/`shared_holders()`. `release_*`/`force_release`/`sweep` xử lý cả hai
  map; `unlock`/`_lost_locks` hiểu khoá chia sẻ. `repo_locks_shared` ∈ `hub_transfer.MACHINE_STATE`.
- Lease: bảng `file_leases` (migration **v33**; khoá chính (repo chuẩn hoá, đường dẫn tương đối chuẩn hoá — chữ thường trên Windows) → một
  người giữ, `INSERT OR IGNORE` nguyên tử trên writer duy nhất của daemon), cột sha256 + `pending`. Lớp `guard/leases.FileLeases`
  (`WorkspaceLocks.leases`). Lease nhả trong `WorkspaceLocks._on_session_released` — móc ở MỌI đường nhả khoá của A (hết run, stop,
  `_release_unstarted`, approval/recovery `release_session`, `force_release`, quét session chết); lease của session chết còn bị dọn lười khi
  có người khác xin.
- Kiểm trong `GuardService.check` (`lease_check`, sau ESTOP, TRƯỚC lối tắt trust — trust full vẫn chịu), chỉ khi `files`, deny NGAY (không
  approval), ghi `guard_decisions` (rule `file_lease_held|file_changed_externally|repo_exclusive_busy|repo_exclusive_needed`) + event
  `workspace.lease_denied` (summary). Lỗi → ném ra → hook deny (fail-closed).
  - Edit/Write/MultiEdit/NotebookEdit: file nằm trong repo đang được giữ chia sẻ → lease; session khác còn sống giữ → deny kèm agent/run +
    lời khuyên (file khác / nhờ lead tách worktree). Hash hiện tại ≠ hash đã ghi nhận và `pending=0` → deny "đọc lại file" (ghi nhận hash mới
    → lần sau qua). `pending=1` (đã cho ghi, PostToolUse chưa về) → khác hash coi là của chính session: hook quan sát fail-open, mất
    PostToolUse chỉ làm yếu phát hiện chứ không chặn nhầm.
  - PostToolUse: `observe_hook` gửi thêm `file_path` + `cwd` (chỉ đường dẫn) cho tool ghi file; `hook.observe` → `leases.observe` làm mới hash,
    bỏ `pending`; Bash → nhả dấu độc quyền của session.
  - Bash (`leases.repo_ops`, thuần, dùng lexer `guard/shell.py`, theo `cd`/`git -C`/wrapper/`sh -c`/`$(..)`): ĐỘC QUYỀN = git checkout
    (không `--`)/switch/reset (không `-- paths`)/rebase/merge/pull/stash (trừ list/show)/cherry-pick/revert/am/clean, `git add -A|.|-u|--all|<glob>`,
    `git commit -a|--all|--amend`, `git checkout .`/`restore .`, npm/yarn/pnpm/bun install|ci|add|remove|update… (không `-g`), `npm audit fix`,
    pip/`python -m pip`/`uv pip` install|uninstall, uv add|remove|sync|lock, poetry add|remove|install|lock|update, ghi lockfile (redirect,
    tee/cp/mv/sed…). Có session khác còn sống giữ khoá chia sẻ/lease/dấu độc quyền → deny + gợi ý commit theo đường dẫn hoặc worktree;
    không ai → đặt dấu độc quyền (hàng `path=''`, hết hạn TTL) — Edit của session khác bị "repo bận" tới PostToolUse của Bash/hết run.
    THEO ĐƯỜNG DẪN (`git add/commit/restore/rm/mv <paths>`, `checkout|reset -- <paths>`) → chỉ deny khi đường dẫn (hoặc file dưới thư mục) đang
    bị session KHÁC lease. `git commit` không đường dẫn (commit cả index chung) → deny khi index có file session khác lease (`git diff --cached`).
    Ca test ở `tests/test_guard_classifier.py` (`LEASE_EXCLUSIVE`/`LEASE_SAFE`/đường dẫn/index).
- B7: `compute_diff(..., paths=)` / `revert(..., paths=, leased_by_others=)`. Chế độ `files` + checkpoint git → `RunManager._lease_scope` =
  file session của run đã lease trong repo (đọc TRƯỚC khi nhả khoá trong `finally`) → diff có `scope: "leases"`, `scoped_paths`. `run.revert`
  với diff `scope=leases`: không chặn cả repo vì người giữ chia sẻ; file đang bị session khác lease → `Conflict` liệt kê. Chế độ repo: như cũ.
- Hiển thị: RPC `workspace.leases` (chỉ đọc: `{mode, shared, leases}`, quét người giữ chết trước) + `cfharness workspace locks` in chế độ, khoá
  chia sẻ và lease. Event `workspace.lease_denied` (summary), `lease_acquired|lease_released` (debug) — `EVENT_LEVELS` + `docs/schema/event.v1.json`.
- Prompt: chế độ `files` thêm một dòng vào khối "Workspace rules" (file được chia cho từng agent; bị từ chối thì làm file khác / nhờ lead
  tách worktree; commit `-- <your files>`); câu "holds the repo lock" chỉ ở chế độ `repo`.
- Test: `tests/test_workspace_parallel_leases.py`.

**Giới hạn đã biết:** điều phối giữa agent hợp tác, KHÔNG phải ranh giới an ninh — ghi file bằng Bash/script (`sed -i`, codegen, formatter)
không lấy lease, không vào diff/revert của run (B7 chỉ tính file đã lease) và có thể làm session đang giữ lease nhận "đọc lại file"; lệnh
độc quyền chạy qua script/alias không nhận ra. Dấu độc quyền giữ tới PostToolUse/TTL kể cả khi chính lệnh đó bị guard giữ chờ duyệt.
`tasks._same_lock_tasks` (cảnh báo "task CHỜ") vẫn dùng `conflicts` thuần → ở chế độ `files` cảnh báo sai (task thực ra chạy song song) —
thuộc vùng luồng D. `commits_made` của diff phản ánh mọi commit trên checkout (có thể của session khác).

### Sửa sau review (`ws/review-fixes`)
- **Sổ worktree do hub tạo** (`hub_state.worktrees.registry`, khoá = normcase(realpath)): CHỈ `ensure_worktree_meta` ghi khi hub vừa tạo
  thư mục (`register_worktree`; dựng lại cùng đường dẫn + cùng nhánh giữ `branch_created` cũ). `owned`/`branch_created`/`branch`/`base`
  dùng để dọn chỉ lấy từ sổ (`trusted_worktree_meta`), không bao giờ từ JSON của task (`task.create` cho agent gọi → metadata có thể giả):
  `tasks._check_worktree_meta` ghi đè hai cờ theo sổ; `housekeeping.worktree_entries` đọc sổ qua kết nối chỉ đọc, không gộp OR theo task;
  `Integrator.finalize` chỉ gỡ worktree con có trong sổ. Gỡ xong → `forget_worktree` (RPC `worktree.clean`, finalize). Sổ ∈ `MACHINE_STATE`.
- **Xoá nhánh lúc dọn** (`remove_worktree`): chỉ khi sổ nói hub tạo nhánh + nhánh = HEAD THẬT của worktree (đọc trước khi gỡ; thư mục
  không còn → giữ nhánh) + `base` không trỏ chính nhánh (`_base_is_branch`) + đã merge. `-d` bị từ chối (chỉ xét HEAD/upstream của checkout
  chính) → `-D` CHỈ khi kiểm lại `merge-base --is-ancestor <nhánh> <base>` qua (`_in_base`). `branch_merged` cũng bỏ trường hợp base =
  nhánh. Worktree đang ở nhánh khác nhánh trong sổ → không dọn. Kind `worktree` cũ: dọn được thư mục khi sạch nhưng KHÔNG BAO GIỜ xoá nhánh;
  tên có `/`, `\`, `..` bị bỏ qua.
- **Người giữ khoá chia sẻ chặn gỡ worktree**: `worktree_lock_holders` hỏi `blockers(mode="exclusive")`; RPC `worktree.list|clean` chụp cả
  `list()` lẫn `list_shared()` (`held_shared`).
- **Khoá độc quyền cho bước ghép và fast-forward**: `integrate_child` xin khoá worktree tích hợp + worktree con `mode="exclusive"` (kể cả
  chế độ `files`). `finalize` → `_fast_forward`: xin khoá ĐỘC QUYỀN của checkout chính cho session `integrate:<gốc>` (tất cả hoặc không);
  bận → `fast_forward = {done: false, reason: "checkout chính đang bị khoá bởi run …"}`; nhả trong `finally`.
- **Lỗi git khi ghép**: `integrate_child` bắt `HubError|OSError|TimeoutExpired` (`GIT_FAILURES`) → `merge --abort` nếu còn MERGE_HEAD,
  ghi xung đột `failed` kèm lý do, chặn task gốc (không ném lại mỗi tick). `_verify_merged` cũng trả (False, lý do) khi git lỗi.
  `_refresh_root` bọc `gate`/`finalize`: lỗi bất ngờ → task gốc `blocked` kèm lý do + log.
- **Ghép tay (quy tắc chọn)**: hub KHÔNG BAO GIỜ commit hộ merge dở của người (`_verify_merged(commit=False)`: còn MERGE_HEAD = chưa ghép).
  Xung đột `failed` chỉ được kiểm khi task gốc `running` — tức người đã tự ghép + commit rồi `task unblock`; kiểm không qua → chặn lại kèm
  lý do (vd "merge … còn dở"). Task merge của AGENT xong mà merge đã giải hết chưa commit → hub vẫn commit giúp (`commit=True`, như cũ).
- **Cô lập thất bại**: lý do `requested|integration|always` → task con bị `blocked` kèm lý do (không chạy trên checkout chính, nơi việc của
  nó không vào nhánh tích hợp); lý do `conflict` → như cũ (comment + chờ khoá). `ensure_integration` chạy `git worktree prune` trước khi
  dựng lại worktree tích hợp bị xoá tay.
- **Nhập hub**: `_adjust_db` xoá bảng `file_leases` (trạng thái tạm của máy cũ, như `repo_locks_shared`), báo `file_leases_cleared`.
- **Lease trên vòng lặp sự kiện**: `leases.HASH_MAX_BYTES` hạ 20 MB → 2 MB (file lớn hơn dùng chữ ký size+mtime). `GuardService.check`
  băm file (≤ 2 MB) và chạy `git diff --cached` trong thread (`leases.io_needed` → `run_io`, 2026-12 — `perf-monitor.md` "Dọn event loop");
  `hook.observe` → `after_write` vẫn băm đồng bộ.
- Test: `tests/test_workspace_parallel_worktree.py` (metadata giả, -D, nhánh legacy, khoá chia sẻ), `…_integrate.py` (khoá độc quyền,
  fast-forward bị khoá, git treo, ghép tay dở, cô lập thất bại, prune), `…_leases.py` (nhập hub, ngưỡng băm).

## Đo thời gian chờ — 2026-12
Mục tiêu: đo được task/run chờ khoá bao lâu và tách "guard chậm" / "chờ duyệt" / "tool chậm" (Edit p90 61 s, Write p90 24 s trên hub thật
không phân biệt được). Migration **v43** (`store.migrate_v43_task_waits`). Test: `tests/test_wait_metrics.py`.
- **`workspace.lock_acquired.wait_s`** (`guard/locks.py`): giây từ lần ĐẦU session bị khoá chặn (`try_acquire*` thất bại đầu tiên, nhớ trong RAM
  theo session) tới lúc lấy được; `0.0` = lấy ngay. Chọn mốc này (không phải `queued_at`) để chỉ đo phần chờ VÌ KHOÁ — chờ slot/provider/
  agent bận trước đó không bị gộp vào. Chỉ đo khoá do `RunManager.tick` xin; task chờ khoá TRƯỚC khi có run (dispatcher kiểm `blockers`)
  được đo qua `task_waits` bên dưới. Mốc bị bỏ khi `release_session`; bộ nhớ có trần (2.000 session, cắt mốc > 24 h).
- **`queue_wait = workspace_locked`** (`RunManager.tick`): run xếp hàng vì khoá → web (`/runs`, trang run: "Chờ thư mục (run khác đang giữ)",
  `present.QUEUE_WAIT_STATES`), `run.get.queue_wait` + `queue_wait_holder` (run đang giữ, lấy từ `RepoLocks.last_blockers` — không truy vấn
  thêm), `provider.waits`. Không vào `provider_rpc.WAIT_KEYS` (tóm tắt hàng đợi model local giữ nguyên).
- **`tasks.wait_since` + bảng `task_waits`** (một hàng = một quãng chờ: task, lý do, bắt đầu, kết thúc): duy trì bằng TRIGGER
  (`TASK_WAIT_TRIGGERS`) vì `wait_reason` có nhiều writer (TaskService, dispatcher, `hub_transfer` SQL thô) — một chỗ, không sót. Chọn bảng
  riêng thay vì trường JSON: báo cáo cần LỊCH SỬ quãng chờ, không chỉ lý do hiện tại. `wait_since` có trong `task.list|get|get_many`; web
  hiện "đã chờ 12m03" cạnh lý do (bảng task + trang task), CLI `task show` in "(từ …)". Nâng cấp: task đang chờ lấy `updated_at` làm mốc.
- **`tool.complete.guard_ms` / `approval_wait_ms` / `guard_checks`**: `GuardService.check` đo toàn bộ lời gọi (gồm cả lúc GIỮ chờ duyệt) và
  lưu theo `(run_id, tool_use_id)` trong RAM (hook gửi `tool_use_id` của Claude Code); `RunManager._on_event` lấy ra một lần và gắn vào
  `tool.complete` cùng `tool_id`. `duration_s` của `tool.complete` vẫn tính từ `tool_use` tới `tool_result` (GỒM guard) — thời gian tool thật
  ≈ `duration_s − guard_ms/1000`. `approval_wait_ms` chỉ là phần giữ TRONG lời gọi này (≤ `approval.timeout_s`); hết giờ → run dừng
  `waiting_human`, phần chờ người sau đó nằm ở approval (`created_at`→`resolved_at`), không ở tool. Hook + permission-prompt-tool cùng
  hỏi một tool → cộng dồn (`guard_checks` = 2). Không có `tool_use_id` (kênh `sandbox_network`) → không đo. Chỉ số/metadata, không input.
  Chưa đưa vào OTel/`trace_view` (cần thêm allowlist — việc sau nếu cần).
- **Báo cáo** (`reports.report` → `waits`, `cfharness report`): thời gian task không chạy theo lý do (quãng cắt theo cửa sổ, quãng mở tính
  tới bây giờ, `blocked:<chữ>` gom về `blocked`), thống kê chờ khoá (số lần, p50/p90/max), guard theo tool (p50/p90 ms, số lần + tổng chờ
  duyệt, p90 tổng thời gian tool). Hàm rời: `task_wait_breakdown`, `lock_wait_stats`.

## Khoá theo repo, lười — 2026-12
Kế hoạch: `plan-parallel-perf-mcp-accounts.md` §B1 + §B3 (chủ repo chốt Q3 = bỏ khoá cả cây cho thư mục không phải git). Không migration.
Test: `tests/test_parallel_locks.py`. Bench: `python -m cfharness.dispatch.bench_parallel`.

**Vấn đề đo được** (hub thật): ~10% lượt khởi chạy task chờ khoá (~38 h). Nguyên nhân: thư mục cha không phải git (vd `~/Workspace`) khoá
CẢ CÂY (khoá mọi repo bên dưới và ngược lại); `workspace_default` dùng chung; `extra_write_roots` tất cả-hoặc-không; `waiting_human` giữ khoá
tới 4 h; `max_in_progress` mặc định 1.

**Thiết kế**
- **Khi nào khoá lười** (`WorkspaceLocks.lazy_enabled(agent)`): guard bật (có hook PreToolUse → MỌI lần ghi qua `guard.check`), `guard.repo_lock`
  khác `off`, runtime agent là Claude. Còn lại (guard tắt, Codex/Grok) → khoá lúc vào hàng như cũ (cả cây, extra tất cả-hoặc-không).
- **Một họ hàm tính khoá** (`WorkspaceLocks`): `keys_for(..., lazy=)` (khoá lúc vào hàng — vẫn là hàm DUY NHẤT cho dispatcher/tick/
  `lock_pending`/`_same_lock_tasks`), `lazy_roots` (gốc khoá lười của run: cwd "đa repo" + mỗi `extra_write_roots`), `lazy_key(đích, gốc)`.
  `RunManager.lock_keys` / `lazy_roots` dùng chung `_lock_workspace` (cwd, kind, extra; `workspace_default` khi run không có cwd).
- **"Đa repo"** = thư mục không có `.git` mà chứa repo con (`workspace.contains_git_repo`: quét sâu ≤ 3, ≤ 1.500 thư mục, bỏ thư mục ẩn/
  `SKIP_DIRS`/symlink; hết trần → coi như đa repo — an toàn vì mọi lần ghi vẫn lấy khoá; cache 30 s như `lock_git_root`). Không khoá lúc vào
  hàng. Thư mục thường KHÔNG chứa repo → khoá lúc vào hàng như cũ (khoá cây — không có repo bên dưới để chặn nhầm). Repo git → không đổi.
- **Khoá của một đích ghi** (`lazy_key`): trong repo → gốc repo (`tree: False`, trùng khoá lúc vào hàng của run có workspace là repo đó →
  hai kiểu run chặn nhau đúng); ngoài repo → tổ tiên CAO NHẤT (từ gốc lười xuống) không chứa repo (khoá cây — trùng khoá lúc vào hàng của run
  có cwd là chính thư mục đó); mọi tổ tiên đều chứa repo (file nằm thẳng trong `~/Workspace`) → thư mục chứa nó với `tree: False` (`exact`
  — không chặn repo con). `RepoLocks.try_acquire_many(..., exact=, lazy=True)` lưu `tree`/`lazy` vào người giữ; `blockers(exact=)` dùng cùng
  cờ cho phía xin. `RepoLocks` (lớp gốc) và `is_tree_key` KHÔNG đổi nghĩa.
- **Lấy lúc ghi** (`GuardService.lazy_lock_check`, trong `_check` sau ESTOP, TRƯỚC lease và lối tắt trust — điều phối, không phải quyền):
  đích ghi (`guard/lazy_locks.write_targets`): Write/Edit/MultiEdit/NotebookEdit → file; Bash → mỗi lệnh đơn theo `cd`/`pushd`/`git -C`: lệnh
  chỉ đọc đã biết (`ls`, `cat`, `grep`, `git status|log|diff|show`, `sed` không `-i`, `find` không `-delete/-exec`…) bỏ qua; lệnh khác (kể cả
  lệnh lạ `npm test`, `make`, `python x.py`) → thư mục làm việc + đối số dạng đường dẫn có thư mục cha thật; chuyển hướng `>`/`>>` luôn là đích;
  `sh -c`/`$(..)` đệ quy; không phân tích được → thư mục làm việc (khoá khi không chắc). Tính đích + khoá (git, quét) trong thread; lấy khoá
  đồng bộ trên loop, nguyên tử cho mọi đích của lượt gọi. Session đã giữ khoá trùng / khoá cây chứa nó (`covers`) → bỏ qua. Session khác giữ
  → deny NGAY: `[cfharness] Repository <đường dẫn, one_line> is being modified by another session (agent X (run R)). Do not write there now
  and do not work around this with Bash: work on something else … or retry later.` + `guard_decisions` rule `repo_lock_busy` + event
  `workspace.lock_blocked{lazy: true}` (một lần mỗi cặp session/người giữ); lấy được → `workspace.lock_acquired{lazy: true, wait_s}`.
  Chế độ `files`: khoá lười lấy kiểu CHIA SẺ (`default_mode`) rồi lease file như cũ (lease chỉ thấy repo đã có người giữ chia sẻ).
- **Vòng đời**: khoá lười thuộc SESSION như khoá thường (sweep người giữ chết, `release_session`, gỡ tay). Run kết thúc (không
  `waiting_human`) → `RunManager._run` nhả cả khoá của run lẫn `lazy_held(session)`. `waiting_human` ≥ `guard.lock_release_waiting_s`
  (mặc định 900; null/0 = tắt) → `sweep` nhả RIÊNG khoá lười (lý do `waiting_release`, chỉ lease của các khoá đó — `PARTIAL_RELEASE_REASONS`);
  duyệt xong mà cần ghi lại → xin lại (hoặc nhận thông báo bận). Khoá lúc vào hàng của workspace git vẫn theo `guard.lock_waiting_ttl_s` (4 h).
- **B3**: run không workspace + agent không có `workspace_default` = scratch riêng (đã vậy từ trước — không khoá); có `workspace_default` đa repo →
  khoá lười như trên. `agent.get` thêm `workspace_warning` (chỉ khi có) — trang agent (banner) + `agent show`: thư mục cha nhiều repo, hoặc repo
  dùng chung với agent khác. `teams.default_max_in_progress` (mặc định 2, kiểm `validate_setting`, có trong Cài đặt web nhóm Task & team) cho
  thành viên mới không nêu số; thành viên cũ giữ số đã lưu. Hai task cùng khoá của MỘT agent không chạy cùng lúc: run thứ nhất giữ (hoặc đang
  xếp hàng — `lock_pending`) khoá → `_lock_block` = `workspace_locked` cho task thứ hai (test `test_default_max_in_progress_two_tasks_…`).
- **Prompt**: `learning/runtime.workspace_context` đặt `multi_repo` khi cwd là gốc lười → khối Workspace rules thêm dòng "repository is reserved
  for your session the first time you write … if denied, continue with another part or retry later" + quy tắc stage theo đường dẫn.

**Thay đổi hành vi**
- Workspace đa repo (guard bật, Claude): không còn checkpoint/diff/`run revert` cho cả thư mục cha (`ar.lock_key` None). Trước đây là
  checkpoint kiểu "files" (chỉ danh sách file, không hoàn tác được) và gán MỌI thay đổi trong cây cho run — sai khi nhiều run ghi song song.
- `extra_write_roots` không khoá lúc vào hàng (guard bật): task không còn chờ cả 3 repo cùng rảnh; ghi vào repo phụ đang bận → bị từ chối
  từng lần ghi. Test cũ `test_b4_run_holds_cwd_and_extra_write_roots` giờ chạy với `guard.enabled=false` (đường dự phòng giữ hành vi cũ).
- Thành viên team mới: `max_in_progress` 2 (trước 1). `tests/test_team_task.py::test_global_limit_and_member_limit` đặt lại 1.
- Run trong thư mục cha bị từ chối ghi vào repo đang bận phải tự làm phần khác — agent có thể lặp thử (bench: 46–167 lần từ chối cho 20 task,
  mỗi lần thử lại sau 50 ms trong bench; agent thật thử thưa hơn nhiều).

**Bench** (`python -m cfharness.dispatch.bench_parallel --work-s 1.5`, 20 task / 6 repo / 4 agent, máy dev macOS; `before` = mô phỏng hành vi
cũ bằng guard tắt + `max_in_progress` 1; song song lý thuyết = mô phỏng xếp lịch lý tưởng với cùng ràng buộc của từng chế độ):

| workspace | chế độ | tường (s) | lý tưởng (s) | song song thực / lý thuyết | tỉ lệ | `workspace_locked` (lần / s) | từ chối "bận" |
|---|---|---|---|---|---|---|---|
| thư mục cha | before | 31,2 | 7,5 | 0,96 / 4,0 | 0,24 | 55 / 232 | 0 |
| thư mục cha | after | 6,8 | 6,0 | 4,41 / 5,0 | 0,88 | 0 / 0 | 167 |
| nửa cha, nửa repo | before | 23,9 | 7,5 | 1,26 / 4,0 | 0,31 | 43 / 139 | 0 |
| nửa cha, nửa repo | after | 7,1 | 6,0 | 4,24 / 5,0 | 0,85 | 10 / 12,5 | 80 |
| repo | before | 9,1 | 7,5 | 3,31 / 4,0 | 0,83 | 0 / 0 | 0 |
| repo | after | 7,6 | 6,0 | 3,96 / 5,0 | 0,79 | 29 / 26 | 0 |

Với `--work-s 0.4` (mặc định) tỉ lệ thấp hơn (after/cha 0,68) vì chi phí cố định mỗi lượt (tick 50 ms, phát lại fixture) chiếm phần lớn.
`workspace_locked` còn lại ở chế độ after chỉ là chờ CÙNG repo (agent có 2 task cùng repo). Chưa đạt mục tiêu ≥ 0,9 ở mọi kịch bản: phần
còn thiếu là run cùng repo chiếm chỗ của agent trong lúc thử lại (PR-B2 worktree cho repo đang bận sẽ gỡ).

**Giới hạn / chưa làm**: phát hiện ghi của Bash là heuristic (script ghi vào repo khác qua biến/đường dẫn tính toán không thấy được — điều phối
giữa agent hợp tác, không phải an ninh); file nằm thẳng trong thư mục cha khoá đúng thư mục đó; khoá lười đã nhả lúc chờ duyệt không kiểm
`resume_conflicts` (workspace đa repo không có checkpoint); B2 (worktree tự động cho repo bận): xem §G.

## G — Worktree cho mọi việc ghi vào repo đang bận (PR-B2, 2026-12)
Module `busy_worktree.py` (git thuần, chạy trong thread) + `Integrator` (`dispatch/integrate.py`) + `RunManager.isolator`. Công tắc
`workspace.isolate_busy` (mặc định **true**; false = chờ khoá như cũ); `workspace.isolate: never` (hub hoặc `policies.isolate` của team) cũng tắt.
Không migration (trạng thái ở `tasks.workspace.isolation` / `runs.run_opts.isolation`).

- **Task đứng một mình** (không thuộc task gốc tách việc), chưa từng chạy, agent không chỉ đọc, workspace `dir` là repo git (không phải thư
  mục cha "đa repo"), task không `workspace.isolate=false`: lúc dispatch mà khoá repo đang bị session khác giữ / có run ghi cùng repo đang
  xếp hàng (`_lock_block` — cùng hàm khoá với run) → lý do `busy`: worktree `cfh/<task id>` tách từ nhánh hiện tại của repo
  (vướng ref → `cfh/<id>-wt`, `cfharness-wt/<id>`). `workspace.isolation = {root: null, standalone: true, reason: busy, repo, branch,
  base, origin_path, at}`, event `task.isolated{standalone: true}`. Task chỉ "có task mở khác cùng khoá" (chưa ai giữ khoá) KHÔNG tách —
  task đầu tiên chạy thẳng trên checkout chính, task sau mới tách (tránh N worktree + N task Merge khi chỉ xếp hàng).
- **Task đó `done`** → (thread) auto-commit thay đổi chưa commit TRONG worktree + đếm commit so với base → có việc: hub giao task
  `Merge: <tiêu đề>` (cùng assignee, workspace = checkout chính, `isolate=false`, `merge_for`) — agent merge `--no-ff`, không stash/reset;
  checkout bẩn / sai nhánh → `task_block`. Không có việc → gỡ worktree. Event `task.branch_ready{branch, base, path, ahead, merge_task_id}`.
  Task Merge xong + nhánh nằm trong base → gỡ worktree (nhánh hub tạo đã merge → xoá); chưa → ghi chú (không chặn gì).
- **Run ad-hoc / lịch** (`kind adhoc|schedule`, không task, không resume/run cha, cwd trong repo git, không `worktree`/filehub/chỉ đọc):
  `RunManager.tick` không lấy được khoá CHÍNH (khoá cwd) → `RunIsolator.maybe_start`: worktree `cfh/<run id>` trong thread, run chờ
  `queue_wait=isolating`; xong → `cwd` của run = thư mục tương ứng trong worktree, `extra_write_roots` nằm trong repo đổi sang worktree,
  `run_opts.isolation`, event `run.isolated`, rồi `tick` lại (khoá lấy ĐỒNG BỘ trong tick như mọi run — H-21 giữ nguyên). Run kết thúc
  (`completed|blocked`) → auto-commit trong worktree (thread), `run_opts.isolation.result {commit, ahead}`, payload `run.completed.isolation`
  + dòng `[cfharness] … nhánh cfh/<run>` nối vào tóm tắt run (web/Telegram/điều phối viên đều thấy). Run nối tiếp (continue/resume/khôi
  phục) chạy cùng cwd worktree, mang theo `isolation`, không tách lại. Hub KHÔNG BAO GIỜ commit/stash/merge trên checkout chính.
- **Git ngoài event loop**: `worktree add` + `link_deps` (+ nhánh tích hợp của task con luồng D, đổi cùng lúc) chạy trong
  `asyncio.to_thread`; kế hoạch (đọc DB, kiểm `validate_workspace`) và ghi kết quả (sổ worktree, task/run, event) trên loop. Task chờ lý do
  `isolating`, dispatcher `kick` khi xong. Task con của cùng task gốc: một lần tách mỗi repo cùng lúc (nhánh tích hợp dùng chung); task đứng
  riêng / run: ≤ 4 lần tách song song mỗi repo. Không có event loop (script) → làm đồng bộ như trước. Tách lỗi: lý do `busy|conflict` → ghi
  chú + `workspace.isolate=false` (không thử lại mỗi tick) + chờ khoá; `requested|integration|always` → task bị chặn như trước.
- **Khoá lười** (B1): run trên worktree có cwd = repo (worktree) → không có gốc lười từ cwd; khoá lúc vào hàng và khoá lười đều tính theo gốc
  WORKTREE (`git rev-parse --show-toplevel`), `extra_write_roots` trong repo đã đổi sang worktree → không bao giờ lấy khoá repo chính
  (`tests/test_auto_worktree.py::test_isolated_run_does_not_take_main_repo_lock`).
- **Task gốc nhiều repo** (2026-12, nhánh `feat/multi-repo-integration`): mỗi repo một nhánh tích hợp `cfh/<gốc>/integration` (trong repo
  đó, worktree riêng `_wt/<repo>-cfh-<gốc>-integration-…`). Không migration — đọc cả hai hình dạng: `workspace.integration` = repo ĐẦU TIÊN
  (hình dạng cũ, task gốc cũ đọc nguyên), repo thứ hai trở đi ở `workspace.integrations = {<gốc repo chuẩn hoá>: <cùng hình dạng>}`
  (`Integrator.states|state_for`, `_save` tự chọn chỗ theo `repo`). Task con ghi `isolation.repo`; task cũ không có → tra
  `integration.children`, rồi `worktree.repo`, rồi nhánh duy nhất (`_integ_for_child`). Bốn đường theo TỪNG repo: tách (`isolation_reason`
  không còn "repo khác → chờ khoá"; `requested|always|integration|conflict` áp như repo đầu), ghép + hàng đợi `pending` + task Merge
  (xung đột ở repo A chỉ xếp hàng việc ghép của A — `gate` không dừng ở xung đột đầu), `reconcile` sau khởi động lại (mọi nhánh, chặn một lần),
  `finalize`/fast-forward (khoá độc quyền checkout chính của từng repo; kết quả `result_json.integration` = repo đầu, thêm
  `result_json.integrations[]` khi > 1 repo, mỗi phần tử có `repo`). `wait_reason`: tổ tiên ghép vào repo KHÁC không bắt chờ. Lead chọn repo
  cho subtask bằng `repo` (PLAN_SCHEMA + hub-self `task_create`): đường dẫn tương đối với workspace `dir` của task gốc (thư mục cha chứa nhiều
  repo) hoặc trong `extra_write_roots` của nó, phải thuộc repo git, qua `validate_workspace`; ngoài phạm vi → kế hoạch `protocol_violation`
  (kiểm MỌI subtask trước khi tạo task nào). `cfharness worktree list` thấy worktree tích hợp của mọi repo. Test:
  `tests/test_multi_repo_integration.py` (2 repo song song, xung đột một repo, fast-forward theo repo, `repo` ngoài phạm vi, trạng thái cũ +
  khởi động lại).
- **Còn hoãn**: thư mục cha "đa repo" mà task KHÔNG chọn `repo`: repo con bận chỉ được báo qua khoá lười (agent làm việc khác), chưa tách
  worktree giữa run.

Bench (`python -m cfharness.dispatch.bench_parallel`, FakeRuntime, máy đang bận, 4 agent, `max_in_progress` 2):

| kịch bản | `--work-s` | knob tắt (tỉ lệ / tường) | knob bật (tỉ lệ / tường) | task tách |
|---|---|---|---|---|
| `--scenario same-repo` 12 task / 1 repo (lý thuyết không ràng buộc repo = 6,0) | 0,4 | 0,13 / 6,1 s | 0,27 / 3,0 s | 10 |
| như trên | 2 | 0,16 / 25,5 s | 0,66 / 6,1 s | 10 |
| `--workspace repo` 20 task / 6 repo (lý thuyết mỗi repo một người ghi = 5,0) | 0,4 | 0,49 / 3,3 s | 0,44 / 3,7 s | 10 |
| như trên | 2 | 0,83 / 9,7 s | 0,92 / 8,8 s | 10 |

Với lượt rất ngắn (0,4 s) chi phí tách worktree (~0,15–0,3 s mỗi lần trên máy bận) + task Merge (chạy lần lượt trên checkout chính, chiếm
chỗ của agent) ăn hết phần lợi ở kịch bản 6 repo; lượt dài hơn (việc thật: phút) thì lợi rõ. `workspace_locked` về 0 ở mọi kịch bản bật knob.

## H — Subtask song song trên worktree của ticket; task gốc chờ task cha (2026-12-29)
Số đo hub thật từ 27/12: 13,6 giờ chờ `workspace_locked` (17 quãng). Hai nguyên nhân trong hub:

1. **`isolate: true` bị bỏ qua khi task gốc đã có worktree** (`worktree {repo, branch}` của điều phối viên): task con kế thừa worktree đó,
   `isolation_reason` trả None ngay khi thấy `workspace.worktree` → mọi task con dùng chung một khoá. Prompt lead còn dặn bỏ `isolate`
   cho việc chỉ đọc, trong khi hub vẫn khoá độc quyền cho nó (LH-58033: ba việc audit chờ nhau 5,5 giờ).
   → Task con `isolate: true` cùng worktree với task gốc, worktree có trong sổ hub: tách worktree con từ nhánh ticket (lý do
   `ticket_worktree`), xong ghép về CHÍNH nhánh ticket (`integration.in_place`, `path` = worktree ticket). Task con không có `isolate`
   giữ như cũ (lần lượt trên worktree ticket, thấy việc đã ghép, push/mở PR từ nhánh ticket). Không tự tách khi trùng khoá: việc đó có thể
   cần đúng nhánh ticket. Worktree ticket bẩn / sai nhánh / lỗi git → không tách, chờ khoá như cũ.
   Vì nhánh ticket sẽ được push: hub KHÔNG `add -A` thay đổi chưa commit của task con, cũng không ghép khi worktree ticket còn thay đổi —
   cả hai thành task Merge (agent commit đúng file rồi ghép). Ghép vẫn giữ khoá độc quyền cả hai worktree.
2. **`parents` của task gốc không có tác dụng**: task gốc vào thẳng `triage`, lead lập kế hoạch và task con chạy trước khi việc nó cần xong
   (LH-57719: gate/review giành khoá với chính phần implement). → Cha chưa xong thì task gốc ở `todo`; `_promote` đưa lên `triage`; cha bị
   huỷ → `dep_gone`. `link`, `unblock`, `retry` và bản ghi `triage` cũ theo cùng luật. Prompt lead có kết quả của task cha.

Test: `tests/test_parallel_lanes.py`.

## Kiểm thử
`uv run pytest -q` (không gọi claude thật). Mỗi luồng thêm test riêng (`tests/test_workspace_parallel_*.py`). Thêm dòng vào
"Chưa phát hành" trong `CHANGELOG.md` khi có thay đổi người dùng thấy.
