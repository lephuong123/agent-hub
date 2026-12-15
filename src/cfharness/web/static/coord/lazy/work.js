/* Island Điều phối — phần NẠP LƯỜI (`views.js` `Lz`, import động khi cần vẽ): không nằm trong ngân sách JS tải đầu trang
 * (tests/test_coord_verify_r1 chỉ tính `coord/*.js`; module này có ngân sách riêng). Gồm:
 * - khay "Cần bạn" ghim trên ô nhập (dữ liệu tới từ /api/manager/flow — luôn SAU khi module này nạp xong);
 * - "Đội đang làm gì" (panel phải — vốn vẽ ở khung hình sau) + "Vừa xong" (plan-reply-ux C5);
 * - danh sách "Việc của cuộc trò chuyện này" mở từ dải trên ô nhập (C2), nhóm Cần bạn → Đang chạy → Đang chờ → Xong (24 h) → Lỗi;
 * - thẻ việc sống dưới khối "Đã làm N việc" (Xem/Nhắn thêm/Dừng) + task con trong thẻ (C3), thu gọn mặc định.
 * - quản lý luồng việc ("⚙ Luồng này": thông tin, đổi tên, đóng/mở lại, xoá — `WsManage`, `WsForms`; ít dùng nên nạp lười).
 * - nút trên tin lỗi tạm thời của hub (plan-reply-ux-followups F1): "Thử lại ngay" (POST /manager/retry_now) + link trang Tài khoản Claude.
 * Link task/run mở trong panel trượt bên phải (`a[data-xpanel]` → `/tasks/<id>?panel=1` / `/runs/<id>?panel=1`); giữ phím → tab mới.
 * `near()`: id thẻ việc đang nằm trong khung nhìn (IntersectionObserver) — views.js ưu tiên làm mới các thẻ này (pickWork).
 * Chữ đều là dữ liệu: children của htm (textContent). Link chỉ từ `href` server dựng (/tasks/<id>, /runs/<id>) hoặc id đã qua regex server.
 */
import { html, ui, Icon, Time, Hidden, Act, Look, Approval, Question, flow, flowSoon, tray, trayOpen, workOpen } from "../views.js";
import { relText } from "../util.js";
import { postForm } from "../api.js";
import { groupWork, whenText } from "./group.js";

// thẻ việc trong khung nhìn; thẻ vừa cuộn tới mà chưa nạp / còn sống → hỏi lại sớm. Không có IntersectionObserver → mọi thẻ đang hiển thị.
const vis = new WeakSet(), io = typeof IntersectionObserver == "function" ? new IntersectionObserver((es) => {
  for (const e of es) {
    if (!e.isIntersecting) { vis.delete(e.target); continue; }
    vis.add(e.target);
    const w = ((flow.value || {}).work || {})[e.target.dataset.w];
    if (!w || w.live) flowSoon(300);
  }
}) : null;
export function near() {
  const s = new Set();
  prune();
  for (const e of document.querySelectorAll(".wcard[data-w]")) if (io ? vis.has(e) : e.offsetParent && !e.closest("[data-cv]")) s.add(e.dataset.w);
  return s;
}
// thẻ đã gỡ khỏi DOM → thôi theo dõi (trang sống lâu, không giữ tham chiếu thẻ cũ)
const obs = new Set(), prune = () => { for (const o of obs) if (!o.isConnected) { io.unobserve(o); obs.delete(o); } };
const seen = (el) => { if (!io) return; prune(); if (el) { obs.add(el); io.observe(el); } };

function Ava({ id }) { return html`<span class="avatar sm" aria-hidden="true">${(id || "?").slice(0, 1)}</span>`; }

// ------------------------------------------------------------------ khay "Cần bạn"
export function Tray() {
  const f = flow.value, n = f && f.need;
  if (!n || (!n.count && !n.with_manager)) return null;
  const p = ui.store.active.value;
  // mục đã hiện ngay trong hội thoại đang mở thì không lặp ở khay
  const inAp = new Set(p ? p.actions.value.map((x) => x.id) : []);
  const inQ = new Set(p ? p.items.value.filter((x) => x.kind === "question").map((x) => x.q.id) : []);
  const aps = tray.actions.value.filter((a) => !inAp.has(a.id)), qs = tray.items.value.filter((x) => !inQ.has(x.q.id));
  const shown = n.count - aps.length - qs.length;
  return html`<details class="ctray" open=${trayOpen.value} onToggle=${(e) => { trayOpen.value = e.currentTarget.open; }}>
    <summary><${Icon} n="inbox" c="sm" /><b>${n.count ? n.count + " việc cần bạn" : "Không có việc chờ bạn"}</b>
      ${n.approvals ? html`<span class="pill danger">${n.approvals} duyệt phá huỷ</span>` : null}${n.questions ? html`<span class="pill ask">${n.questions} câu hỏi</span>` : null}
      ${n.with_manager ? html`<span class="ctray-wm">${n.with_manager} đang chờ điều phối viên</span>` : null}<${Icon} n="chev-down" c="sm chev" /></summary>
    <div class="ctray-list">
      ${aps.map((a) => html`<${Approval} key=${a.id} a=${a} p=${tray} />`)}
      ${qs.map((x) => html`<${Question} key=${x.id} q=${x.q} p=${tray} back=${location.pathname + location.search} />`)}
      ${shown > 0 ? html`<p class="muted small">${shown} việc đang hiện ngay trong hội thoại này.</p>` : null}
      <a class="small" href="/inbox">Mở trang Cần bạn</a>
    </div></details>`;
}

// ------------------------------------------------------------------ "Đội đang làm gì" + "Vừa xong"
export function TeamSide() {
  const f = flow.value;
  if (!f) return html`<section class="mgr-side-sec"><p class="muted small">Đang tải tình hình đội…</p></section>`;
  const n = f.need || {}, rc = f.recent || [];
  return html`<section class="mgr-side-sec team-need">${n.count
      ? html`<button type="button" class="btn sm need-btn" onClick=${() => { trayOpen.value = true; document.documentElement.classList.remove("mgr-info-open"); }}>
          <${Icon} n="inbox" c="sm" /><span>${n.count} việc cần bạn</span></button>`
      : html`<span class="muted small"><${Icon} n="check" c="sm" /> Không có việc nào chờ bạn</span>`}
      ${n.with_manager ? html`<span class="muted small">${n.with_manager} câu hỏi đang chờ điều phối viên</span>` : null}</section>
    <section class="mgr-side-sec"><h3>Đang làm (${f.team.length})</h3>${f.team.length ? html`<ul class="team-list">${f.team.map((a) => html`<li key=${a.id}>
        <span class=${"avatar sm " + (a.avatar || "")} aria-hidden="true">${(a.name || "?").slice(0, 1)}</span>
        <div class="team-b"><div class="team-n"><a href=${"/agents/" + encodeURIComponent(a.id)} title=${a.name}>${a.name}</a><span class=${"pill " + a.tone}>${a.label}</span></div>
          ${a.task ? html`<div class="team-t" title=${a.task}>${a.task}</div>` : null}${a.tool ? html`<div class="team-s">Đang dùng ${a.tool}</div>` : null}</div>
        ${a.run_id ? html`<${Look} w=${{ run_id: a.run_id, title: a.name + " · " + (a.task || a.label) }} />` : null}</li>`)}</ul>`
      : html`<p class="muted small">Cả đội đang rảnh — nhắn điều phối viên để giao việc.</p>`}
      <p class="muted small team-foot">${f.idle} agent rảnh · hôm nay ${f.cost_today} · <a href="/agents">Đội ngũ</a></p></section>
    ${rc.length ? html`<section class="mgr-side-sec team-recent"><h3>Vừa xong (${rc.length})</h3><ul class="team-list">${rc.map((a) => html`<li key=${a.id}>
        <span class=${"avatar sm " + (a.avatar || "")} aria-hidden="true">${(a.name || "?").slice(0, 1)}</span>
        <div class="team-b"><div class="team-n"><a href=${"/agents/" + encodeURIComponent(a.id)} title=${a.name}>${a.name}</a><span class=${"pill " + a.tone}>${a.label}</span></div>
          <div class="team-s"><${Time} ts=${a.ended_at} /></div></div>
        ${a.run_id ? html`<${Look} w=${{ run_id: a.run_id, title: a.name + " · " + a.label }} label="Kết quả" />` : null}</li>`)}</ul></section>` : null}`;
}

// ------------------------------------------------------------------ thẻ việc sống (dưới khối "Đã làm N việc")
export function WorkCard({ t }) {
  const w = ((flow.value || {}).work || {})[t.id] || { title: t.label, label: "đang tải…", tone: "muted", href: t.href };
  if (w.skip) return null;
  return html`<article class=${"wcard" + (w.live ? " live" : "") + (w.end ? " end" : "")} data-tone=${w.tone} data-w=${t.id} ref=${seen}>
    <div class="wcard-head"><${Ava} id=${w.agent} /><div class="wcard-t"><a href=${w.href} data-xpanel="" data-ptitle=${w.title}>${w.title}</a>
      <div class="wcard-m">${w.agent ? html`<span>${w.agent}</span>` : null}<span class=${"pill " + (w.tone || "muted")}>${w.label}</span>${w.step ? html`<span class="wcard-step">${w.step}</span>` : null}<${Time} ts=${w.ended_at || w.started_at} /></div></div></div>
    ${w.subs && w.subs.length ? html`<${Subs} w=${w} />` : null}
    ${w.result ? html`<p class="wcard-res">${w.result}</p>` : null}
    <div class="wcard-acts"><${Look} w=${w} />
      ${w.live && w.run_id ? html`<details class="wcard-steer"><summary class="btn ghost sm"><${Icon} n="chat" c="sm" /><span>Nhắn thêm</span></summary>
        <form method="post" action="/do/steer"><${Hidden} name="csrf" value=${ui.csrf} /><${Hidden} name="id" value=${w.run_id} /><${Hidden} name="next" value=${location.pathname + location.search} />
          <textarea name="text" rows="2" maxlength="4000" required aria-label=${"Nhắn thêm cho " + (w.agent || "agent")}></textarea>
          <button class="btn sm primary" type="submit">Gửi</button></form></details>
        <${Act} name="stop" label="Dừng" fields=${{ id: w.run_id }} cls="btn ghost sm danger-t" ic="stop" confirm=${"Dừng việc “" + w.title + "”? Agent sẽ ngừng ngay."} />` : null}
    </div></article>`;
}

// ------------------------------------------------------------------ danh sách "Việc của cuộc trò chuyện này" (C2)
function Row({ it }) {
  return html`<li class="cwork-row" data-tone=${it.tone}><${Ava} id=${it.agent} />
    <div class="cwork-b"><a href=${it.href} data-xpanel="" data-ptitle=${it.title}>${it.title}</a>
      <div class="wcard-m">${it.agent ? html`<span>${it.agent}</span>` : null}<span class=${"pill " + (it.tone || "muted")}>${it.label}</span>
        ${it.parts ? html`<span>${it.parts.done}/${it.parts.total} phần xong</span>` : null}<span>${whenText(it, relText)}</span>
        ${it.step ? html`<span class="wcard-step">${it.step}</span>` : null}</div></div></li>`;
}

export function WorkList() {
  const f = flow.value || {}, gs = groupWork(f.conv_work);
  return html`<div class="cwork-panel" role="dialog" aria-label="Việc của cuộc trò chuyện này">
    <div class="cwork-head"><h3>Việc của cuộc trò chuyện này</h3>
      <button type="button" class="btn ghost sm icon" title="Đóng" aria-label="Đóng" onClick=${() => { workOpen.value = false; }}><${Icon} n="x" /></button></div>
    <div class="cwork-list">${gs.length ? gs.map((g) => html`<section key=${g.key}><h4>${g.label} (${g.items.length})</h4>
      <ul>${g.items.map((it) => html`<${Row} key=${it.id} it=${it} />`)}</ul></section>`) : html`<p class="muted small">Chưa có việc nào trong cuộc trò chuyện này.</p>`}</div>
  </div>`;
}

// ------------------------------------------------------------------ task con trong thẻ việc (C3)
export function Subs({ w }) {
  const s = w.subs || [], p = w.parts || { done: 0, total: s.length };
  return html`<details class="wcard-subs"><summary>${p.done}/${p.total} phần xong<${Icon} n="chev-down" c="sm chev" /></summary>
    <ul>${s.map((x) => html`<li key=${x.id}><${Ava} id=${x.agent} /><a href=${x.href} data-xpanel="" data-ptitle=${x.title}>${x.title}</a>
      <span class=${"pill " + (x.tone || "muted")}>${x.label}</span>${x.agent ? html`<span class="muted">${x.agent}</span>` : null}
      ${x.step ? html`<span class="wcard-step">${x.step}</span>` : null}</li>`)}</ul>
    ${p.total > s.length ? html`<p class="muted small">… và ${p.total - s.length} phần khác — <a href=${w.href} data-xpanel="" data-ptitle=${w.title}>mở việc</a></p>` : null}</details>`;
}


// ------------------------------------------------------------------ tin lỗi tạm thời (F1): "Thử lại ngay" + trang Tài khoản Claude
// `it.retry` = câu hỏi còn chờ tự trả lời lại (server gắn); còn phải chờ (mất đăng nhập / hạn mức) → giữ nút + báo lý do ở ô lỗi.
export function FailActs({ it, p }) {
  const set = (o) => { p.items.value = p.items.value.map((x) => (x.id === it.id ? { ...x, ...o } : x)); };
  async function go() {
    set({ busy: true });
    let j;
    try { j = await postForm("/manager/retry_now", { c: p.conv.value || "" }); } catch (_) { j = { error: "Không gửi được — kiểm tra kết nối rồi thử lại." }; }
    set({ busy: false, retry: !j.ok && /^(waiting|$)/.test(j.result || "") });
    if (!j.ok) p.sendErr.value = j.error || j.message || "";
  }
  return html`<p class="mm-fail">${it.retry ? html`<button type="button" class="btn sm primary" disabled=${it.busy} onClick=${go}><${Icon} n="refresh" c="sm" /><span>Thử lại ngay</span></button>` : null}
    ${it.fail !== "network" ? html`<a class="btn sm" href="/settings/accounts">Tài khoản Claude</a>` : null}</p>`;
}

// ------------------------------------------------------------------ quản lý luồng việc (nạp lười từ views.js `Lz`)
function wsWho(by) { return !by || by === "user" ? "bạn" : String(by).startsWith("manager") ? "điều phối viên" : by; }

export function WsForms({ ws }) {
  const back = "/manager?w=" + encodeURIComponent(ws.id);
  return html`
    <form method="post" action="/do/ws_edit" class="ws-inline"><${Hidden} name="csrf" value=${ui.csrf} /><${Hidden} name="id" value=${ws.id} /><${Hidden} name="next" value=${back} />
      <input name="title" maxlength="120" value=${ws.label} required aria-label="Tên luồng" title="Bắt đầu bằng mã Jira (LH-1 Tên) để đổi cả mã" />
      <button class="btn sm" type="submit">Đổi tên</button></form>
    <div class="btn-row">${ws.status === "active"
      ? html`<${Act} name="ws_close" label="Đóng luồng" fields=${{ id: ws.id, label: ws.label }} cls="btn sm ghost" confirm=${"Đóng luồng " + ws.label + "? Mở lại được bất cứ lúc nào."} next="/manager" />`
      : html`<${Act} name="ws_reopen" label="Mở lại luồng" fields=${{ id: ws.id }} cls="btn sm" next=${back} />`}
      <${Act} name="ws_delete" label="Xoá luồng…" fields=${{ id: ws.id, label: ws.label }} cls="btn sm danger"
        confirm=${"XOÁ HẲN luồng " + ws.label + "? Hội thoại về Sảnh, task bỏ gắn luồng (không bị xoá). Không hoàn tác được."} next="/manager" /></div>`;
}

export function WsManage({ ws }) {
  const tk = ws.tasks || {};
  return html`<details class="ws-pop-wrap" id="ws-manage"><summary class="ws-tab more" title=${"Thông tin, đổi tên, đóng, xoá luồng " + ws.label}>⚙ Luồng này</summary>
    <div class="ws-pop ws-info">
      <div class="ws-side-head"><h3>${ws.title}</h3>${ws.key ? html`<span class="pill muted">${ws.key}</span>` : null}</div>
      <dl class="ws-meta">
        <dt>Trạng thái</dt><dd>${ws.status === "active" ? "Đang mở" : "Đã đóng"}${ws.closed_at ? html` · <${Time} ts=${ws.closed_at} />` : null}</dd>
        <dt>Mã</dt><dd>${ws.key || "—"}</dd>
        ${ws.sprint ? html`<dt>Sprint</dt><dd>${ws.sprint}</dd>` : null}
        <dt>Task</dt><dd>${tk.done || 0}/${tk.total || 0} xong${tk.running ? " · " + tk.running + " đang chạy" : ""}${tk.blocked ? html` · <span class="danger-t">${tk.blocked} bị chặn</span>` : null}</dd>
        <dt>Cần bạn</dt><dd>${ws.needs_human || 0}</dd>
        <dt>Hội thoại</dt><dd>${ws.conversations || 0}</dd>
        <dt>Tạo</dt><dd><${Time} ts=${ws.created_at} /> · ${wsWho(ws.created_by)}</dd>
        <dt>Hoạt động cuối</dt><dd>${ws.last_activity ? html`<${Time} ts=${ws.last_activity} />` : "—"}</dd>
        <dt>Ghi chú luồng</dt><dd>${ws.state_updated_at ? html`sửa <${Time} ts=${ws.state_updated_at} />` : "chưa có"}</dd>
        <dt>ID</dt><dd><code>${ws.id}</code></dd>
      </dl>
      <${WsForms} ws=${ws} />
    </div></details>`;
}
