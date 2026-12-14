// Island Điều phối — plan-reply-ux P5: logic THUẦN của dải "Việc của cuộc trò chuyện này" (lazy/group.js) + util.stripText/patchWork
// (khung SSE `work`). Chạy: node tests/coord_work_check.mjs <gốc repo>. In "ok <tên>" mỗi ca; lỗi → "FAIL …" + mã thoát 1.
import { pathToFileURL } from "node:url";
import path from "node:path";

const ROOT = process.argv[2] || process.cwd();
const ST = path.join(ROOT, "src", "cfharness", "web", "static");
const imp = (p) => import(pathToFileURL(path.join(ST, p)).href);
const G = await imp("coord/lazy/group.js");
const U = await imp("coord/util.js");

let fails = 0;
function ok(name, cond, extra) {
  if (cond) console.log("ok " + name);
  else { fails++; console.log("FAIL " + name + (extra !== undefined ? " " + JSON.stringify(extra) : "")); }
}

// ---------------------------------------------------------------- nhóm + thứ tự
{
  const items = [{ id: "a", bucket: "done" }, { id: "b", bucket: "running" }, { id: "c", bucket: "need" }, { id: "d", bucket: "failed" },
                 { id: "e", bucket: "running" }, { id: "f", bucket: "waiting" }];
  const gs = G.groupWork(items);
  ok("nhóm theo thứ tự Cần bạn → Đang chạy → Đang chờ → Xong → Lỗi", gs.map((g) => g.key).join() === "need,running,waiting,done,failed", gs);
  ok("giữ thứ tự server trong nhóm", gs[1].items.map((x) => x.id).join() === "b,e");
  ok("nhãn nhóm xong ghi rõ 24 h", gs[3].label === "Xong (24 h)");
  ok("nhóm rỗng bị bỏ", G.groupWork([{ bucket: "done" }]).length === 1 && G.groupWork([]).length === 0 && G.groupWork(null).length === 0);
}

// ---------------------------------------------------------------- thời gian
ok("durText", G.durText(45) === "45 giây" && G.durText(240) === "4 phút" && G.durText(3900) === "1 giờ 5 phút" && G.durText(7200) === "2 giờ" && G.durText(null) === "");
{
  const end = new Date(2026, 11, 13, 15, 23).toISOString();
  ok("whenText xong", G.whenText({ ended_at: end, duration_s: 240, bucket: "done" }, () => "") === "xong lúc 15:23 · 4 phút");
  ok("whenText lỗi", G.whenText({ ended_at: end, bucket: "failed" }, () => "").startsWith("dừng lúc 15:23"));
  ok("whenText đang chạy", G.whenText({ started_at: "x", bucket: "running" }, () => "12 phút trước") === "bắt đầu 12 phút trước");
  ok("whenText chưa bắt đầu", G.whenText({ bucket: "waiting" }, () => "x") === "");
}

// ---------------------------------------------------------------- dải
ok("stripText đủ phần", U.stripText({ running: 3, need: 1, done: 5, failed: 1 }) === "▶ 3 đang chạy · 🙋 1 cần bạn · ✓ 5 xong · ✕ 1 lỗi");
ok("stripText bỏ phần 0", U.stripText({ running: 0, need: 0, done: 2, failed: 0, waiting: 1 }) === "⏳ 1 đang chờ · ✓ 2 xong");
ok("stripText rỗng", U.stripText({}) === "");

// ---------------------------------------------------------------- khung `work` → đổi tại chỗ
{
  const f = { work: { t_1: { id: "t_1", label: "Đang làm", live: true, end: false, subs: [{ id: "t_s", label: "Cần làm" }] }, r_9: { id: "r_9", live: true } },
              conv_work: [{ id: "t_1", bucket: "running", label: "Đang làm" }, { id: "r_2", label: "Đang chạy" }], need: {} };
  const a = U.patchWork(f, { t: "work", id: "t_1", state: "done", label: "Xong", tone: "muted", ended_at: "2026-12-13T00:00:00Z" });
  ok("patchWork thẻ việc", a.work.t_1.label === "Xong" && a.work.t_1.live === false && a.work.t_1.end === true && a.work.t_1.ended_at);
  ok("patchWork mục của dải", a.conv_work[0].label === "Xong" && a.conv_work[1] === f.conv_work[1]);
  ok("patchWork không sửa bản cũ", f.work.t_1.label === "Đang làm" && a !== f && a.work.r_9 === f.work.r_9);
  const b = U.patchWork(f, { id: "t_s", state: "running", label: "Đang làm", tone: "ok", ended_at: null });
  ok("patchWork task con", b.work.t_1.subs[0].label === "Đang làm" && b.work.t_1.subs[0].end === false);
  const c = U.patchWork(f, { id: "r_9", state: "waiting_human", label: "Chờ duyệt", tone: "danger", ended_at: null });
  ok("patchWork run chờ duyệt vẫn sống", c.work.r_9.live === true && c.work.r_9.end === false);
  ok("patchWork id lạ → giữ nguyên", U.patchWork(f, { id: "t_zz", state: "done" }) === f && U.patchWork(null, { id: "x" }) === null);
  const d = U.patchWork(a, { id: "t_1", state: "running", label: "Đang làm", tone: "ok", ended_at: null });
  ok("patchWork chạy lại sau khi xong", d.work.t_1.end === false && d.work.t_1.ended_at === null);
}

// ---------------------------------------------------------------- run ĐỨNG SAU thẻ task (followups F3)
{
  const f = { work: { t_1: { id: "t_1", run_id: "r_5", label: "Đang chạy", live: true, end: false } },
              conv_work: [{ id: "t_1", run_id: "r_5", label: "Đang chạy", live: true }], need: {} };
  const a = U.patchWork(f, { id: "r_5", state: "waiting_human", label: "Chờ duyệt", tone: "danger", ended_at: null });
  ok("run sau thẻ task chờ duyệt → thẻ đổi", a.work.t_1.label === "Chờ duyệt" && a.work.t_1.live === true && a.conv_work[0].label === "Chờ duyệt");
  const b = U.patchWork(f, { id: "r_5", state: "budget_wait", label: "Chờ ngân sách", tone: "warn", ended_at: null });
  ok("run sau thẻ task chờ ngân sách → thẻ đổi, vẫn sống", b.work.t_1.label === "Chờ ngân sách" && b.work.t_1.live === true && b.work.t_1.end === false);
  ok("run sau thẻ task xong → thẻ task giữ nguyên (chờ trạng thái task)", U.patchWork(f, { id: "r_5", state: "completed", label: "Xong", tone: "ok", ended_at: "x" }) === f);
}

if (fails) { console.log(fails + " FAIL"); process.exit(1); }
console.log("ALL OK");
