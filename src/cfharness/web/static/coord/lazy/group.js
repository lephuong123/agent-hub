/* Island Điều phối — logic THUẦN của dải "Việc của cuộc trò chuyện này" (plan-reply-ux C2): nhóm mục theo `bucket` (server tính từ
 * present.display_state), chữ thời gian/thời lượng. Không DOM, không import → test Node (tests/coord_work_check.mjs). Nạp lười cùng work.js. */

export const GROUPS = [["need", "Cần bạn"], ["running", "Đang chạy"], ["waiting", "Đang chờ"], ["done", "Xong (24 h)"], ["failed", "Lỗi"]];

/** Mục `conv_work` → [{key, label, items}] theo thứ tự Cần bạn → Đang chạy → Đang chờ → Xong → Lỗi; nhóm rỗng bị bỏ. Trong nhóm: giữ thứ tự server (mới trước). */
export function groupWork(items) {
  const by = {};
  for (const it of items || []) (by[it.bucket] || (by[it.bucket] = [])).push(it);
  return GROUPS.filter(([k]) => by[k] && by[k].length).map(([key, label]) => ({ key, label, items: by[key] }));
}

/** Thời lượng gọn: 45 giây · 4 phút · 1 giờ 5 phút. */
export function durText(s) {
  if (s == null || isNaN(s)) return "";
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + " giây";
  const m = Math.floor(s / 60);
  if (m < 60) return m + " phút";
  const h = Math.floor(m / 60), r = m % 60;
  return h + " giờ" + (r ? " " + r + " phút" : "");
}

function hm(iso) {
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
}

/** "bắt đầu 12 phút trước" (đang chạy) / "xong lúc 15:23 · 4 phút" (đã kết thúc) / "" (chưa bắt đầu). `rel` = relText của util. */
export function whenText(it, rel, now) {
  if (!it) return "";
  if (it.ended_at) {
    const d = durText(it.duration_s);
    return (it.bucket === "failed" ? "dừng lúc " : "xong lúc ") + hm(it.ended_at) + (d ? " · " + d : "");
  }
  return it.started_at ? "bắt đầu " + rel(it.started_at, now) : "";
}
