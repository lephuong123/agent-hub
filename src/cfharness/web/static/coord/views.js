/* Island Điều phối — giao diện (Preact + htm, không bước build). Dùng lại class CSS của trang cũ (app.css) để cùng hình.
 *
 * An toàn: chữ của agent/người luôn là children của htm (Preact gán textContent — tự escape). HTML DUY NHẤT được chèn là `it.html` của mục
 * `manager` (present.md phía server đã cứng hoá: không raw HTML, link lọc, không style=). Link nội bộ chỉ từ `target.href` do server dựng.
 * Thao tác ghi khác (đổi tên, đóng luồng, chạy nhịp…) là <form method=post action=/do/…> như trang cũ: app.js gắn khoá phiên `k` + hộp xác nhận.
 */
import { h, Component } from "preact";
import { useRef, useLayoutEffect, useEffect } from "preact/hooks";
import htm from "htm";
import { LOBBY, fmtTs, relText, paneUrl, mergeTimeline } from "./util.js";
import { initScroll, onScroll, onUserUp, onGrow } from "./scroll.js";
import { liveMd } from "./md.js";
import { Composer } from "./composer.js";
import { signal } from "@preact/signals";
import { getJSON } from "./api.js";

export const html = htm.bind(h);

/** Cầu nối tới main.js (điều hướng, gửi, dừng…) — main gán các hàm vào đây trước khi vẽ. */
export const ui = { icons: "/static/icons.svg", csrf: "", store: null, late: null };  // late: signal — false lúc khởi động (Side vẽ sau)

export function Icon({ n, c }) {
  return html`<svg class=${"ic " + (c || "")} aria-hidden="true" focusable="false"><use href=${ui.icons + "#i-" + n}></use></svg>`;
}

export function Time({ ts }) {
  if (!ts) return null;
  return html`<time datetime=${ts} data-rel title=${fmtTs(ts)}>${relText(ts)}</time>`;
}

export function Hidden({ name, value }) { return html`<input type="hidden" name=${name} value=${value == null ? "" : value} />`; }

/** Nút thao tác /do/<name> (form POST thật — confirm + khoá phiên do app.js). */
export function Act({ name, label, fields, cls, confirm, next, ic, title }) {
  return html`<form method="post" action=${"/do/" + name} class="inline" data-confirm=${confirm || undefined}>
    <${Hidden} name="csrf" value=${ui.csrf} />
    ${Object.keys(fields || {}).map((k) => html`<${Hidden} key=${k} name=${k} value=${fields[k]} />`)}
    <${Hidden} name="next" value=${next || location.pathname + location.search} />
    <button type="submit" class=${cls || "btn"} title=${title || undefined}>${ic ? html`<${Icon} n=${ic} />` : null}<span>${label}</span></button>
  </form>`;
}

function onNav(e, url) {
  if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  ui.go(url, true);
}

// ------------------------------------------------------------------ danh sách hội thoại (thanh bên + menu trên màn hẹp)
export function ConvList({ limit }) {
  const s = ui.store, p = s.active.value, scope = p ? p.scope : LOBBY;
  const tabs = s.tabs.value, rows = (s.convs.value[scope] || []).slice(0, limit || 30);
  const wsTab = scope !== LOBBY ? [...tabs.active, ...tabs.closed].find((t) => t.ws === scope) : null;
  const cur = p && p.conv.value;
  const head = wsTab ? "Hội thoại · " + wsTab.title : tabs.enabled ? "Hội thoại ở Sảnh" : "Gần đây";
  const newUrl = paneUrl(null, scope);
  return html`
    <div class="nav-group ws-head"><span>${head}</span>
      <a class="ws-add" href=${newUrl} onClick=${(e) => onNav(e, newUrl)} title="Hội thoại mới" aria-label="Hội thoại mới">＋</a></div>
    <ul class="mgr-convs">${rows.length ? rows.map((c) => {
      const url = paneUrl(c.id, scope), title = c.title || "Cuộc trò chuyện " + fmtTs(c.updated_at);
      return html`<li key=${c.id}><a href=${url} class=${c.id === cur ? "on" : ""} title=${title} onClick=${(e) => onNav(e, url)}>
        <span class="ct"><span class="cdot">${c.running ? html`<span class="ws-dot run" title="Đang chạy" aria-hidden="true"></span><span class="sr-only">Đang chạy. </span>` : null}</span><span class="t">${title}</span>${
          c.unread && c.id !== cur ? html`<span class="ws-unread">${c.unread}</span>` : null}</span>
        <span class="cm"><${Time} ts=${c.updated_at} />${c.count ? " · " + c.count + " tin" : ""}</span></a></li>`;
    }) : html`<li class="muted small side-none">Chưa có hội thoại — gõ tin để bắt đầu.</li>`}</ul>`;
}

// ------------------------------------------------------------------ hàng tab luồng
function Dot({ cls, label }) {
  return html`<span class=${"ws-dot " + (cls || "none")} title=${label || ""} aria-hidden="true"></span><span class="sr-only">${label ? label + ". " : ""}</span>`;
}

function TabBar() {
  const s = ui.store, tabs = s.tabs.value, p = s.active.value;
  if (!tabs.enabled) return null;
  const scope = p ? p.scope : LOBBY, lobby = tabs.lobby || { ws: LOBBY, dot: "none", dot_label: "", unread: 0 };
  const lobbyUrl = "/manager";
  const closedCur = tabs.closed.find((t) => t.ws === scope);
  const ws = p && p.workstream.value;
  return html`<nav class="ws-bar" aria-label="Luồng việc">
    <div class="ws-tabs" id="ws-tabs">
      <a class=${"ws-tab" + (scope === LOBBY ? " on" : "")} href=${lobbyUrl} title=${"Sảnh — " + (lobby.dot_label || "")}
         aria-current=${scope === LOBBY ? "page" : undefined} onClick=${(e) => onNav(e, lobbyUrl)}>
        <${Dot} cls=${lobby.dot} label=${lobby.dot_label} />Sảnh${lobby.unread ? html`<span class="ws-unread">${lobby.unread}</span>` : null}</a>
      ${tabs.active.map((t) => {
        const url = "/manager?w=" + encodeURIComponent(t.ws), tk = t.tasks || {};
        return html`<a key=${t.ws} class=${"ws-tab" + (scope === t.ws ? " on" : "")} href=${url} data-ws=${t.ws}
          title=${t.label + " — " + (t.dot_label || "") + " · task " + (tk.done || 0) + "/" + (tk.total || 0)}
          aria-current=${scope === t.ws ? "page" : undefined} onClick=${(e) => onNav(e, url)}>
          <${Dot} cls=${t.dot} label=${t.dot_label} /><span class="ws-t">${t.title}</span>${t.unread ? html`<span class="ws-unread">${t.unread}</span>` : null}</a>`;
      })}
      ${closedCur ? html`<a class="ws-tab on closed" href=${"/manager?w=" + encodeURIComponent(closedCur.ws)}
          onClick=${(e) => onNav(e, "/manager?w=" + encodeURIComponent(closedCur.ws))}><${Dot} cls=${closedCur.dot} label=${closedCur.dot_label} />${closedCur.title} · đã đóng</a>` : null}
    </div>
    ${ws ? html`<${WsManage} ws=${ws} />` : null}
    <details class="ws-pop-wrap" id="ws-new"><summary class="ws-tab add" title="Mở luồng mới (mỗi epic một luồng)">＋ Luồng</summary>
      <form method="post" action="/do/ws_create" class="ws-pop ws-inline"><${Hidden} name="csrf" value=${ui.csrf} /><${Hidden} name="next" value="/manager" />
        <input name="title" maxlength="120" placeholder="Tên luồng (bỏ trống = tự đặt)" aria-label="Tên luồng" autocomplete="off" />
        <button class="btn sm primary" type="submit">Mở</button></form>
    </details>
    ${tabs.closed.length ? html`<details class="ws-pop-wrap"><summary class="ws-tab more" title="Luồng đã đóng">Đã đóng ${tabs.closed.length}</summary>
      <div class="ws-pop"><ul class="mgr-convs">${tabs.closed.map((t) => {
        const url = "/manager?w=" + encodeURIComponent(t.ws);
        return html`<li key=${t.ws}><a href=${url} onClick=${(e) => onNav(e, url)}><span class="ct">${t.label}</span></a></li>`;
      })}</ul></div></details>` : null}
  </nav>`;
}

function wsWho(by) { return !by || by === "user" ? "bạn" : String(by).startsWith("manager") ? "điều phối viên" : by; }

function WsForms({ ws }) {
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

function WsManage({ ws }) {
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

// ------------------------------------------------------------------ đầu khung chat
function LivePill() {
  const v = ui.store.live.value;
  const t = v === "live" ? "● trực tiếp" : v === "connecting" ? "đang kết nối…" : "↻ đang nối lại…";
  return html`<span class=${v === "live" ? "pill ok live-dot" : v === "connecting" ? "pill muted" : "pill warn"} id="mgr-live">${t}</span>`;
}

function ConvMenu({ p }) {
  const s = ui.store, conv = p.conv.value, tabs = s.tabs.value;
  if (!conv || !tabs.enabled) return null;
  const back = paneUrl(conv, p.scope);
  return html`<details class="menu conv-menu"><summary class="btn ghost sm icon" title="Đổi tên, chuyển luồng, lưu trữ" aria-label="Thao tác hội thoại">⋯</summary>
    <div class="menu-pop ws-pop">
      <form method="post" action="/do/conv_rename" class="ws-inline"><${Hidden} name="csrf" value=${ui.csrf} /><${Hidden} name="conversation_id" value=${conv} /><${Hidden} name="next" value=${back} />
        <input name="title" maxlength="80" value=${p.title.value || ""} required aria-label="Tên hội thoại" placeholder="Tên hội thoại" /><button class="btn sm" type="submit">Đổi tên</button></form>
      <form method="post" action="/do/conv_move" class="ws-inline"><${Hidden} name="csrf" value=${ui.csrf} /><${Hidden} name="conversation_id" value=${conv} /><${Hidden} name="next" value=${back} />
        <select name="workstream" aria-label="Chuyển sang luồng"><option value="">Sảnh</option>${tabs.active.map((w) =>
          html`<option key=${w.ws} value=${w.ws} selected=${p.scope === w.ws}>${w.label}</option>`)}</select><button class="btn sm" type="submit">Chuyển</button></form>
      <${Act} name="conv_archive" label="Lưu trữ hội thoại" fields=${{ conversation_id: conv, w: p.scope !== LOBBY ? p.scope : "" }} cls="btn sm ghost danger-t"
        confirm="Lưu trữ hội thoại này?" next="/manager" />
    </div></details>`;
}

/** ESTOP đang bật (hub hoặc quản trị) — thấy ngay trên đầu khung chat; trạng thái từ /api/manager/status (làm mới theo nhịp/sự kiện). */
function Estop() {
  const hub = ui.store.hub.value || {};
  if (!hub.estop && !hub.admin_estop) return null;
  return html`<div class="coord-estop" role="status"><${Icon} n="stop" c="sm" /><span>${hub.admin_estop
    ? "Hub đang tạm dừng bởi quản trị — không run mới nào được chạy."
    : "ESTOP đang bật — không run mới nào được chạy (điều phối viên cũng vậy)."}</span>${hub.admin_estop ? null : html`<a href="/settings/safety#estop">Cài đặt ESTOP</a>`}</div>`;
}

function Header({ p }) {
  const s = ui.store, m = s.manager.value || {}, tabs = s.tabs.value;
  const scope = p ? p.scope : LOBBY, wsTab = scope !== LOBBY ? [...tabs.active, ...tabs.closed].find((t) => t.ws === scope) : null;
  const conv = p && p.conv.value;
  const cur = conv ? (s.convs.value[scope] || []).find((c) => c.id === conv) : null;
  const title = (p && p.title.value) || (cur && cur.title) || (conv ? "Cuộc trò chuyện" : "Cuộc trò chuyện mới");
  const newUrl = paneUrl(null, scope);
  return html`<header class="chat-head">
    <details class="mgr-convs-m menu"><summary class="btn ghost sm icon" title="Hội thoại" aria-label="Hội thoại"><${Icon} n="menu" /></summary>
      <div class="menu-pop"><${ConvList} limit=${15} /></div></details>
    <div class="chat-title">
      <h1 class="sr-only">Trò chuyện với điều phối viên</h1>
      <span class="ct">${title}</span>
      <span class="chat-sub">${wsTab ? "trong luồng " + wsTab.title : tabs.enabled ? "ở Sảnh"
        : html`với điều phối viên <a href=${"/agents/" + encodeURIComponent(m.agent_id || "")}>${m.name || m.agent_id}</a>`}</span>
    </div>
    <div class="chat-tools">
      <${LivePill} />
      ${p ? html`<${ConvMenu} p=${p} />` : null}
      <a class="btn ghost sm icon" href=${newUrl} onClick=${(e) => onNav(e, newUrl)} title="Hội thoại mới" aria-label="Hội thoại mới"><${Icon} n="pen-new" /></a>
      <button type="button" class="btn ghost sm icon" id="mgr-info-toggle" aria-controls="mgr-side" title="Thông tin" aria-label="Thông tin"><${Icon} n="panel" /></button>
    </div>
  </header>`;
}

// ------------------------------------------------------------------ mục dòng thời gian
function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
  return new Promise((ok, fail) => {
    const t = document.createElement("textarea");
    t.value = text; t.setAttribute("readonly", ""); t.className = "sr-only";
    document.body.appendChild(t); t.select();
    try { document.execCommand("copy") ? ok() : fail(); } catch (e) { fail(e); } finally { t.remove(); }
  });
}
function CopyBtn({ text, label }) {
  return html`<button type="button" class="mm-btn" title="Sao chép" aria-label=${label || "Sao chép"} onClick=${(e) => {
    const b = e.currentTarget;
    copyText(text).then(() => { b.classList.add("done"); b.title = "Đã chép"; }, () => { b.title = "Không chép được"; })
      .then(() => setTimeout(() => { b.classList.remove("done"); b.title = "Sao chép"; }, 1500));
  }}><${Icon} n="copy" c="sm" /></button>`;
}

function FileChip({ f, agent }) {
  const q = "agent=" + encodeURIComponent(agent) + "&path=" + encodeURIComponent(f.path);
  return html`<span class="mm-file"><code>${f.name}</code><span class="fchip" data-path=${f.path} data-agent=${agent}>
    <a class="fchip-view" href=${"/files/view?" + q} target="_blank" rel="noopener" title=${"Xem " + f.path + " trong trình duyệt (chỉ đọc — dùng được cả qua link public)"}><${Icon} n="external" c="sm" /><span>Xem</span></a>
    <button type="button" class="fchip-act" data-fopen="open" title=${"Mở " + f.name + " bằng ứng dụng mặc định trên máy chạy hub (chỉ khi dùng web trên chính máy đó)"}><${Icon} n="clip" c="sm" /><span>Mở</span></button>
    <button type="button" class="fchip-act" data-fopen="reveal" title="Mở thư mục chứa file trong Explorer/Finder trên máy chạy hub"><${Icon} n="inbox" c="sm" /><span>Thư mục</span></button>
    ${f.fh ? html`<a class="fchip-view fchip-fh" href=${"/filehub/open?" + q} target="_blank" rel="noopener noreferrer" title=${"Mở " + f.path + " trên Không gian số (xem/sửa, phiên bản, thùng rác)"}><${Icon} n="external" c="sm" /><span>Không gian số</span></a>` : null}
  </span></span>`;
}

// Thẻ tài liệu (B2 plan-reply-ux): dòng `[[file: …]]` của tin → "📄 tên · N từ — Mở (panel /files/view) · Tải .md"; server dựng `path` an toàn.
function DocCard({ d, agent }) {
  const q = (d.run ? "run=" + encodeURIComponent(d.run) : "agent=" + encodeURIComponent(agent)) + "&path=" + encodeURIComponent(d.path);
  return html`<div class="mm-doc" data-path=${d.path}><${Icon} n="log" /><b>${d.name}</b>${d.words ? html`<span class="muted small">${d.words.toLocaleString("vi")} từ</span>` : null}
    <a class="fchip-view btn sm" href=${"/files/view?" + q} target="_blank" rel="noopener">Mở</a><a class="btn ghost sm" href=${"/files/raw?" + q + "&dl=1"}><${Icon} n="download" c="sm" />Tải ${/\.md$/i.test(d.name) ? ".md" : "về"}</a></div>`;
}

function ActionRow({ a }) {
  const t = a.target || {};
  return html`<div class=${"mm-act" + (a.ok === false ? " err" : "")}><span class="mm-act-ic"><${Icon} n=${a.ok === false ? "x" : "check"} c="sm" /></span>
    <div class="mm-act-body"><div class="mm-act-sum">${a.summary}</div><div class="mm-act-meta">
      ${t.href ? html`<a href=${t.href}>${t.label}</a>` : t.label ? html`<span>${t.label}</span>` : null}
      ${a.tool ? html`<code>${a.tool}</code>` : null}${a.ts ? html`<span>${fmtTs(a.ts)}</span>` : null}
      ${a.error ? html`<span class="danger-t">${a.error}</span>` : null}</div></div></div>`;
}

const Q_STATUS = { with_manager: ["Đang chờ điều phối viên", "info"], open: ["Chờ bạn trả lời", "ask"], answered: ["Đã trả lời", "ok"], cancelled: ["Đã huỷ", "muted"] };

export function Question({ q, back, p, cv }) {
  const [label, tone] = q.busy ? ["Đang gửi…", "muted"] : Q_STATUS[q.status] || [q.status || "", "muted"];
  const pending = q.status === "open" || q.status === "with_manager";
  const a = q.answer || {}, keys = a.keys || [], labels = a.labels || [];
  const by = String(q.answered_by || ""), who = by.startsWith("manager:") ? "Điều phối viên" : by === "hub" ? "Hub" : "Bạn";
  const opts = q.options || [], dr = q.draft || {};
  return html`<article class=${"xcard ask" + (cv ? " cvx" : "") + (pending ? "" : " done") + (q.busy ? " busy" : "")} id=${"q-" + q.id} aria-busy=${q.busy ? "true" : undefined}>
    <div class="xcard-head"><span class="xcard-ic"><${Icon} n=${pending ? "question" : "check"} /></span>
      <div class="xcard-title"><div class="t">${q.agent_id} hỏi ${q.status === "with_manager" ? "điều phối viên" : "bạn"} <span class=${"pill " + tone}>${label}</span></div>
        <div class="m"><a href=${"/agents/" + encodeURIComponent(q.agent_id || "")}>${q.agent_id}</a>${q.task_id ? html`<span>·</span><a href=${"/tasks/" + encodeURIComponent(q.task_id)}>task ${q.task_id}</a>` : null}${
          q.run_id ? html`<span>·</span><a href=${"/runs/" + encodeURIComponent(q.run_id)}>lượt chạy</a>` : null}<span>·</span><${Time} ts=${q.created_at} /></div></div></div>
    <div class="q-text">${q.text}</div>
    ${q.escalation_note && q.status === "open" ? html`<div class="q-note"><${Icon} n="chat" /><div class="pre"><b>Ghi chú:</b> ${q.escalation_note}</div></div>` : null}
    ${q.status === "answered" ? html`<div class="q-answer"><${Icon} n="check" /><div class="pre"><b>${who}</b> ${q.busy ? "đang gửi câu trả lời" : "đã trả lời"}: ${keys.map((k, i) => k + ". " + (labels[i] || "")).join("; ")}${
      a.text ? (keys.length ? " — " : "") + a.text : ""}</div></div>` : null}
    ${q.err ? html`<p class="flash error q-err" role="alert">${q.err}</p>` : null}
    ${q.status === "open" ? html`<form method="post" action="/do/question_answer" class="q-form" onSubmit=${(e) => { e.preventDefault(); ui.answer(p, q, e.currentTarget); }}>
      <${Hidden} name="csrf" value=${ui.csrf} /><${Hidden} name="id" value=${q.id} /><${Hidden} name="next" value=${back} />
      ${opts.length ? html`<fieldset class="q-opts"><legend class="sr-only">Chọn ${q.multi ? "một hoặc nhiều" : "một"} phương án</legend>${opts.map((o) =>
        html`<label class="q-opt" key=${o.key}><input type=${q.multi ? "checkbox" : "radio"} name="keys" value=${o.key} defaultChecked=${(dr.keys || []).includes(o.key)} /><span class="q-opt-k">${o.key}</span><span class="q-opt-body"><span class="q-opt-l">${o.label}</span>${
          o.description ? html`<span class="q-opt-d">${o.description}</span>` : null}</span></label>`)}</fieldset>` : null}
      ${q.allow_free_text ? html`<div class="q-free"><label>${opts.length ? "Câu trả lời khác hoặc ghi chú thêm (tuỳ chọn)" : "Câu trả lời của bạn"}<textarea id=${"q-text-" + q.id} name="text" rows="2" maxlength="4000" required=${!opts.length}
        placeholder=${opts.length ? "Câu trả lời khác…" : "Nhập câu trả lời…"} defaultValue=${dr.text || ""}></textarea></label>
        <span class="voice-row"><button type="button" class="btn ghost sm icon voice-mic" data-voice-for=${"q-text-" + q.id} hidden aria-pressed="false"
          aria-label="Trả lời bằng giọng nói" title="Nói để nhập (tiếng Việt)"><${Icon} n="mic" /></button></span></div>` : null}
      <div class="xcard-actions"><button class="btn primary" type="submit"><${Icon} n="send" /><span>${q.retryIdem ? "Gửi lại" : "Gửi câu trả lời"}</span></button></div>
    </form>
    <div class="xcard-actions q-cancel"><span class="spacer"></span><${Act} name="question_cancel" label="Huỷ câu hỏi" fields=${{ id: q.id }} cls="btn ghost sm" next=${back}
      confirm="Huỷ câu hỏi này? Agent sẽ không nhận được câu trả lời (task vẫn bị chặn tới khi bạn gỡ)." /></div>` : null}
  </article>`;
}

const AP_DONE = { allowed: ["Đã cho phép", "ok", "check"], approved: ["Đã cho phép", "ok", "check"], denied: ["Đã từ chối", "danger", "x"],
                  expired: ["Hết hạn", "muted", "clock"], cancelled: ["Đã huỷ", "muted", "x"] };

/** Thẻ thao tác phá huỷ chờ duyệt: Cho phép MỘT lần / Từ chối ngay tại đây (xác nhận nội tuyến → /api/manager/act + idem, lạc quan,
 *  hoàn tác khi lỗi). "Luôn cho phép" / theo luật / bước 2 của thao tác nặng → trang Duyệt (nêu rõ luật). */
export function Approval({ a, p, cv }) {
  const done = a.done ? AP_DONE[a.done] || [a.done, "muted", "check"] : null;
  const set = (patch) => ui.store.patchAp(p, a.id, (x) => ({ ...x, ...patch }));
  return html`<article class=${"xcard approval human" + (cv ? " cvx" : "") + (done ? " done" : "") + (a.busy ? " busy" : "")} id=${"ap-" + a.id} aria-busy=${a.busy ? "true" : undefined}>
    <div class="xcard-head"><span class="xcard-ic"><${Icon} n=${done ? done[2] : "shield"} /></span>
      <div class="xcard-title"><div class="t">${done ? "Thao tác phá huỷ" : "Chờ bạn duyệt"} <span class=${"pill " + (done ? done[1] : "danger")}>${a.busy ? (a.done === "denied" ? "đang từ chối…" : "đang cho phép…") : done ? done[0] : "phá huỷ"}</span></div>
        <div class="m"><code>${a.tool}</code>${a.agent_id ? html`<span>·</span><a href=${"/agents/" + encodeURIComponent(a.agent_id)}>${a.agent_id}</a>` : null}${
          a.run_id ? html`<span>·</span><a href=${"/runs/" + encodeURIComponent(a.run_id)}>lượt chạy</a>` : null}<span>·</span><${Time} ts=${a.created_at} /></div></div></div>
    ${done ? null : html`<pre class="cmd-full" tabindex="0">${a.text}</pre>${a.reason ? html`<p class="xcard-why">${a.reason}</p>` : null}`}
    ${a.err ? html`<p class="flash error q-err" role="alert">${a.err}${a.need2 ? html` <a href=${a.href || "/approvals"}>Mở trang Duyệt</a>` : null}</p>` : null}
    ${done ? null : a.ask === "approve" ? html`<div class="xcard-confirm"><p>Cho phép agent thực hiện thao tác phá huỷ này <b>MỘT lần</b>?</p>
        <div class="xcard-actions"><button type="button" class="btn primary" onClick=${() => ui.decide(p, a, "approve")}>Xác nhận cho phép</button>
          <button type="button" class="btn ghost" onClick=${() => set({ ask: "" })}>Thôi</button></div></div>`
      : a.ask === "deny" ? html`<form class="xcard-confirm" onSubmit=${(e) => { e.preventDefault(); ui.decide(p, a, "deny", e.currentTarget.elements.note.value); }}>
        <label>Ghi chú cho agent (tuỳ chọn)<input name="note" maxlength="500" autocomplete="off" /></label>
        <div class="xcard-actions"><button type="submit" class="btn danger">Xác nhận từ chối</button>
          <button type="button" class="btn ghost" onClick=${() => set({ ask: "" })}>Thôi</button></div></form>`
      : html`<div class="xcard-actions">
        <button type="button" class="btn primary" disabled=${a.busy} onClick=${() => set({ ask: "approve", err: "" })}><${Icon} n="check" /><span>${a.retryIdem ? "Gửi lại: cho phép" : "Cho phép một lần"}</span></button>
        <button type="button" class="btn danger ghost" disabled=${a.busy} onClick=${() => set({ ask: "deny", err: "" })}><${Icon} n="x" /><span>Từ chối</span></button>
        <span class="spacer"></span><a class="btn ghost sm" href=${a.href || "/approvals"} title="Luôn cho phép, cho phép theo luật, xem đầy đủ">Trang Duyệt</a></div>`}
  </article>`;
}

/** HTML DUY NHẤT của island: `it.html` = present.md() phía server (đã cứng hoá). */
function Md({ it, c }) { return html`<div class=${"md" + (c || "")} dangerouslySetInnerHTML=${{ __html: it.html || "" }}></div>`; }

// Lệnh trực tiếp `@agent`/`@team` (plan-mention-direct §4.1, §8b): chip đích ở đầu tin người + thẻ gọn cho tin hub direct_*.
const MENTION = /^\s*@(?:(agent|team):)?([a-z0-9][a-z0-9_-]{0,62})\s+(?=\S)/i;
const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$/;
const DIRECT = { direct_started: ["Đã giao", "info", "play"], direct_done: ["Xong", "ok", "check"], direct_failed: ["Không xong", "danger", "x"],
                 direct_waiting: ["Cần bạn duyệt", "ask", "shield"] };

function UserText({ text, agent }) {
  const m = MENTION.exec(text || "");
  if (!m || (!m[1] && m[2].toLowerCase() === agent)) return text;  // đích là điều phối viên → chat thường (daemon bỏ token)
  return html`<span class="mm-to" title="Giao trực tiếp — không qua điều phối viên">→ ${m[1] === "team" ? "team:" : ""}${m[2].toLowerCase()}</span>${text.slice(m[0].length)}`;
}

function DirectCard({ it, C }) {
  const d = it.direct || {}, [label, tone, ic] = DIRECT[d.notify_kind] || DIRECT.direct_started;
  const ok = (v) => typeof v === "string" && SAFE_ID.test(v);
  const team = ok(d.team_id) ? d.team_id : null, ag = !team && ok(d.agent_id) ? d.agent_id : null;
  const rid = ok(d.run_id) ? d.run_id : null, tid = ok(d.task_id) ? d.task_id : null;
  return html`<div class=${"mm direct " + tone + C} data-run=${rid || undefined} data-id=${it.id}>
    <div class="mm-direct-head"><span class="mm-direct-ic"><${Icon} n=${ic} c="sm" /></span><span>Giao trực tiếp →</span>
      ${ag ? html`<a href=${"/agents/" + encodeURIComponent(ag)}>${ag}</a>` : team ? html`<b>team:${team}</b>` : null}
      <span class=${"pill " + tone}>${label}</span><span class="spacer"></span>
      ${rid ? html`<a href=${"/runs/" + encodeURIComponent(rid)}>xem lượt chạy</a>` : null}${tid ? html`<a href=${"/tasks/" + encodeURIComponent(tid)}>xem task</a>` : null}
      <${Time} ts=${it.ts} /></div>
    ${it.html ? html`<${Md} it=${it} c=" mm-direct-body" />` : null}</div>`;
}

function Item({ it, p, run, last, cont }) {
  const agent = (ui.store.manager.value || {}).agent_id;
  // content-visibility CHỈ cho mục cũ của ảnh chụp đầu (store `p.cv`) — lớp `cvx` (nhớ cỡ) cố định theo mục; `data-cv` (bật bỏ qua vẽ) do
  // Flow gắn SAU khung hình đầu tiên mục được dựng đầy đủ → cỡ đã nhớ là cỡ thật, cuộn tới không nhảy (CLS). Đổi qua lại visible ↔ auto khi mục ở ngoài màn
  // hình làm nó mất cỡ đã nhớ → scrollHeight nhảy (CLS); mục mới tới sau luôn vẽ đầy đủ.
  const cv = !!(p.cv && it.id && p.cv.has(it.id)), C = cv ? " cvx" : "";
  switch (it.kind) {
    case "day": return html`<div class="mm-day" role="separator" data-day=${it.key}><span>${it.text}</span></div>`;
    case "user":
      return html`<div class=${"mm user" + C + (it.optimistic ? " sending" : "")} data-run=${it.run_id || undefined} data-id=${it.id}>
        <div class="mm-text"><${UserText} text=${it.text} agent=${agent} /></div>
        <div class="mm-foot">${it.optimistic ? html`<span class="muted small">đang gửi…</span>` : html`<${Time} ts=${it.ts} />`}
          <${CopyBtn} text=${it.text} label="Sao chép tin" />
          <button type="button" class="mm-btn" title="Sửa — đưa tin này vào ô nhập" aria-label="Sửa tin" onClick=${() => ui.fill(p, it.text, false)}><${Icon} n="edit" c="sm" /></button></div></div>`;
    case "manager": {
      if (it.direct) return html`<${DirectCard} it=${it} C=${C} />`;
      const files = it.files || [], fa = it.agent || agent;
      return html`<div class=${"mm mgr" + C + (it.notify ? " notify" : "") + (last ? " last" : "") + (cont ? " cont" : "")} data-run=${it.run_id || undefined} data-id=${it.id}>
        <div class="mm-who"><span class="mm-mark" aria-hidden="true"><${Icon} n="logo" /></span>${it.notify
          ? html`<${Icon} n="alert" c="sm" />Điều phối viên báo` : it.tick ? "Điều phối viên · kiểm tra định kỳ" : "Điều phối viên"}</div>
        <div class=${"ti msg tx-msg mm-md" + (it.full ? " mm-long" : "")}><${Md} it=${it} />
          ${it.full ? html`<a class="mm-more" href=${it.full} data-xpanel data-ptitle="Tin của điều phối viên">Xem đầy đủ</a>` : null}
          ${it.cut ? html`<p class="tx-cutnote"><${Icon} n="info" c="sm" /><span>${it.cut}${it.run_id ? html` <code>cfharness runs logs ${it.run_id}</code>` : null}</span></p>` : null}</div>
        ${(it.docs || []).map((d) => html`<${DocCard} key=${d.path} d=${d} agent=${fa} />`)}
        ${files.length && fa ? html`<div class="mm-files" aria-label="Tệp được nhắc tới">${files.map((f) => html`<${FileChip} key=${f.path} f=${f} agent=${fa} />`)}</div>` : null}
        <div class="mm-foot"><${CopyBtn} text=${it.text} label="Sao chép câu trả lời" />
          ${it.notify ? null : html`<button type="button" class="mm-btn mm-retry" title="Thử lại — gửi lại tin cuối của bạn" aria-label="Thử lại" onClick=${() => ui.retry(p)}><${Icon} n="refresh" c="sm" /></button>`}
          <${Time} ts=${it.ts} />${it.run_id ? html`<a href=${"/runs/" + encodeURIComponent(it.run_id)}>xem lượt chạy</a>` : null}</div></div>`;
    }
    case "actions": {
      const n = (it.items || []).length, last = n ? it.items[n - 1].summary || "" : "";
      return html`<details class=${"mm-acts" + C + (it.ok === false ? " err" : "") + (run && run === it.run_id ? " running" : "")} data-run=${it.run_id || undefined}>
        <summary><span class="mm-acts-ic"><${Icon} n=${it.ok === false ? "alert" : "check"} c="sm" /><span class="tx-spin" aria-hidden="true"></span></span>
          <span class="mm-acts-n">Đã làm <span class="n">${n}</span> việc</span><span class="mm-acts-last">${last.split("\n")[0].slice(0, 60)}</span><${Icon} n="chev-right" c="chev" /></summary>
        <div class="mm-acts-list">${(it.items || []).map((a, i) => html`<${ActionRow} key=${a.audit_id || i} a=${a} />`)}</div></details><${WorkCards} items=${it.items} />`;
    }
    case "action": return html`<${ActionRow} a=${it} />`;
    case "question": return html`<${Question} q=${it.q} p=${p} cv=${cv} back=${paneUrl(p.conv.value, p.scope)} />`;
    case "approval": return html`<${Approval} a=${it.a} p=${p} cv=${cv} />`;
    case "note":
      return html`<div class=${"mm-note " + (it.tone || "")} data-run=${it.run_id || undefined}>${it.text}${it.run_id
        ? html` · <a href=${"/runs/" + encodeURIComponent(it.run_id)}>xem lượt chạy</a>` : null}</div>`;
    default: return null;
  }
}

function Todo({ d }) {
  if (!d || !d.rows) return null;
  return html`<details class="ti tx-todo" open><summary class="tx-todo-sum"><span class="tx-todo-h">Việc cần làm</span> <span class="tx-meta">${d.done}/${d.n} xong</span>${
    d.current ? html` <span class="tx-todo-cur">· ${d.current}</span>` : null}<${Icon} n="chev-down" c="tx-chev" /></summary>
    <ul class="tx-todo-list">${d.rows.map((r, i) => html`<li key=${i} class=${"td " + r.status}><input type="checkbox" disabled checked=${r.status === "completed"} aria-label=${r.label || r.status} /><span>${r.text}</span>${
      r.status === "in_progress" ? html` <span class="tx-todo-now">đang làm</span>` : null}</li>`)}${d.more ? html`<li class="td more">… còn ${d.more} mục</li>` : null}</ul></details>`;
}

/** Chữ đang chạy: streaming-markdown nhận PHẦN MỚI mỗi lần store đổ bộ đệm (một lần mỗi khung hình). */
function LiveMd({ text }) {
  const ref = useRef(null), md = useRef(null);
  useLayoutEffect(() => { if (!md.current) md.current = liveMd(ref.current); md.current.write(text); }, [text]);
  return html`<div class="md" ref=${ref}></div>`;
}

function Pending({ pd }) {
  const more = (pd.tools || 0) > 1 ? " (+" + (pd.tools - 1) + ")" : "";
  return html`<div class=${"mm mgr pending" + (pd.text ? " has-text" : "")} aria-busy="true" data-pending=${pd.run || ""}>
    <div class="mm-who"><span class="mm-mark thinking" aria-hidden="true"><${Icon} n="logo" /></span>Điều phối viên<span class="mm-state"> · <span class="spin">${pd.stopping ? "đang dừng…" : pd.waiting ? "đang gửi…" : pd.text ? "đang trả lời…" : "đang nghĩ…"}</span></span>${
      pd.run ? html` · <a href=${"/runs/" + encodeURIComponent(pd.run)}>xem lượt chạy</a>` : null}</div>
    ${pd.think ? html`<details class="mm-think"><summary>Suy nghĩ…</summary><pre>${pd.think}</pre></details>` : null}
    <${Todo} d=${pd.todo} />
    <div class="ti msg tx-msg mm-md mm-live"><${LiveMd} key=${pd.run || "w"} text=${pd.text} /></div>
    <div class="mm-tool"><span class="tx-spin" aria-hidden="true" hidden=${!pd.tool}></span><span class="mm-tool-t">${pd.tool ? "Đang dùng " + pd.tool + more + "…" : ""}</span></div>
  </div>`;
}

/** Dính đáy → ghim NGAY sau khi Preact đổi DOM (trước khi vẽ). ResizeObserver chạy sau lượt layout đầu của khung hình → nếu chỉ dựa vào
 *  nó, Chrome đã tính mục bị đẩy khỏi màn hình là một lần dịch chuyển (CLS) dù ngay sau đó được ghim lại. */
function pinNow(p) {
  const el = p.el;
  if (el && p.scroll && p.scroll.stick && el.clientHeight) el.scrollTop = el.scrollHeight;
}

function PendingSlot({ p }) {
  const pd = p.pending.value;
  useLayoutEffect(() => pinNow(p));
  return pd ? html`<${Pending} pd=${pd} />` : null;
}

/** Một mục — chỉ vẽ lại khi CHÍNH nó đổi (chữ đang chạy không làm vẽ lại cả dòng thời gian 2000 mục). */
class Row extends Component {
  shouldComponentUpdate(n) { const o = this.props; return n.it !== o.it || n.run !== o.run || n.last !== o.last || n.cont !== o.cont; }
  render({ it, p, run, last, cont }) { return html`<${Item} it=${it} p=${p} run=${run} last=${last} cont=${cont} />`; }
}

const apItems = new WeakMap();  // approval → mục dòng thời gian (cùng object → Row không vẽ lại)
function apItem(a) {
  let it = apItems.get(a);
  if (!it) apItems.set(a, (it = { kind: "approval", id: "ap-" + a.id, ts: a.created_at, a }));
  return it;
}

const MORE_STEP = 40;  // ~20–35 ms dựng mỗi đợt (60 mục có khối code ~50 ms — verify r4; 100 mục ~55 ms, 200 mục 60–90 ms = long task khi cuộn nhanh)
const SPACER_MIN = 40;   // chỗ của nút "Hiện N mục trước"

/* Vẽ dần mục cũ KHÔNG làm dịch bố cục (CLS) khi cuộn nhanh lên:
 * - mốc `.coord-more` ở đầu dòng thời gian là KHOẢNG GIỮ CHỖ cao ≈ (số mục chưa vẽ × cỡ trung bình đã đo) → thanh cuộn đúng độ dài thật;
 * - chèn một đợt mục phía trên mục đầu đang có: khoảng giữ chỗ CO LẠI đúng bằng phần vừa chèn (đo trước khi vẽ) → mọi mục đã có giữ NGUYÊN
 *   toạ độ, không phải bù scrollTop. Bù scrollTop (cách cũ, và neo cuộn của trình duyệt) làm toạ độ của các mục đã vẽ đổi trong lúc chúng
 *   ở ngoài màn hình → Chrome tính là dịch bố cục khi cuộn tới (CLS 3–4 khi kéo thanh cuộn / vuốt mạnh lên 2000 mục, verify r2);
 * - giữ chỗ hết trước khi vẽ xong (ước lượng thấp) → phần còn lại mới bù scrollTop; vẽ xong mà còn dư → giữ khoảng dư làm "đầu cuộc trò
 *   chuyện" (không gỡ: gỡ là dịch toàn bộ). */
function flowOf(p) { const el = p.el; return el && el.querySelector(".coord-flow"); }
/** Lần đầu khung hiện (đo được): đặt cỡ khoảng giữ chỗ theo cỡ trung bình của các mục đang vẽ. */
function initSpacer(p) {
  const fl = flowOf(p), sp = fl && fl.firstElementChild;
  if (!sp || !sp.classList.contains("coord-more") || !p.el.clientHeight || p.spacer >= 0) return;
  const n = fl.children.length - 1, rest = fl.offsetHeight - sp.offsetHeight;
  const avg = n > 0 && rest > 0 ? rest / n : 120;
  p.spacer = Math.max(SPACER_MIN, Math.round(p.hide.value * avg));
  sp.style.height = p.spacer + "px";
}
/** Mốc neo — ghi TRƯỚC khi chèn: mục đầu tiên BẮT ĐẦU trong khung (đỉnh dưới mép trên; tìm nhị phân theo thứ tự DOM), hoặc mục cuối khi
 *  mọi mục ở trên. Neo mục đang thấy chứ không phải mục đầu: mục nào phía trên đổi cỡ trong lượt chèn cũng không kéo theo phần đang thấy.
 *  (Mục đầu cũ từng co 24 px mỗi lượt chèn — dòng "Điều phối viên" ẩn theo `.mm.mgr + .mm.mgr` khi có mục chèn trước nó; nay `cont` tính
 *  theo cả dòng thời gian, không theo mục đang vẽ → không đổi cỡ. Verify r4: CLS 0.08.) */
function grabAnchor(p) {
  const el = p.el, fl = flowOf(p), kids = fl && fl.children, n = kids ? kids.length : 0;
  if (n < 2 || !el.clientHeight) return null;
  const top = el.getBoundingClientRect().top;
  let lo = 1, hi = n - 1;
  while (lo < hi) { const m = (lo + hi) >> 1; if (kids[m].getBoundingClientRect().top < top) lo = m + 1; else hi = m; }
  const node = kids[lo];
  return { node, y: node.getBoundingClientRect().top - top + el.scrollTop };
}
/** Mốc ĐỌC của khung (mục đầu tiên bắt đầu trong khung + khoảng cách tới mép trên) — ghi sau mỗi lần cuộn; `keepRead` đưa mục đó về đúng
 *  chỗ khi bề ngang khung đổi (panel xem tệp mở/đóng làm dòng thời gian hẹp/rộng → chữ xuống dòng lại, scrollTop cũ trỏ sang mục khác). */
function noteRead(p) {
  const a = p.el && grabAnchor(p);
  p.read = a ? { node: a.node, off: a.y - p.el.scrollTop } : null;
}
function keepRead(p) {
  const r = p.read, el = p.el;
  if (!r || !el || !r.node.isConnected || !el.clientHeight) return;
  const d = r.node.getBoundingClientRect().top - el.getBoundingClientRect().top - r.off;
  if (Math.abs(d) >= 0.5) el.scrollTop += d;
}
/** Sau khi chèn (trước khi vẽ — useLayoutEffect, cùng khung hình): mốc neo dời `d` → khoảng giữ chỗ đổi đúng `-d` (co khi bị đẩy xuống, nở khi
 *  bị kéo lên) → mốc neo và mọi mục bên dưới GIỮ NGUYÊN toạ độ, không đụng scrollTop; phần khoảng giữ chỗ không gánh được mới bù scrollTop. */
function keepAnchor(p) {
  const a = p.anchor, el = p.el;
  if (!a) return;
  p.anchor = null;
  if (el && a.node.isConnected) {
    const fl = flowOf(p), sp = fl && fl.firstElementChild;
    let d = a.node.getBoundingClientRect().top - el.getBoundingClientRect().top + el.scrollTop - a.y;
    if (sp && sp.classList.contains("coord-more") && p.spacer >= SPACER_MIN && Math.abs(d) >= 0.5) {
      const cut = d > 0 ? Math.min(d, p.spacer - SPACER_MIN) : d;
      p.spacer -= cut;
      sp.style.height = p.spacer + "px";
      d -= cut;
    }
    if (Math.abs(d) >= 0.5) el.scrollTop += d;
  }
}

/** Vẽ hết mà khoảng giữ chỗ còn dư (ước lượng theo các mục MỚI nhất — thường là trả lời dài — nên hay dư so với mục cũ ngắn) → gỡ phần
 *  dư mà KHÔNG làm gì đang thấy dịch chuyển: (a) mốc nằm trọn trên màn hình → co + bù scrollTop (nội dung đứng yên); (b) màn hình đang ở
 *  trong khoảng trống → co không bù, chỉ tới mức nội dung bên dưới vẫn khuất. Còn đang vẽ dần thì KHÔNG co: co giữa lúc cuộn nhanh làm
 *  Chrome tính mục `cvx` là dịch bố cục (đo verify r3: 0.32) — phần dư lúc đó chỉ làm thanh cuộn dài hơn thật. */
function fitSpacer(p) {
  const el = p.el;
  if (!el || p.hide.value || !(p.spacer > SPACER_MIN) || !el.clientHeight || p.anchor) return;
  const fl = flowOf(p), sp = fl && fl.firstElementChild;
  if (!sp || !sp.classList.contains("coord-more")) return;
  const top0 = el.getBoundingClientRect().top, r = sp.getBoundingClientRect();
  const keep = -(r.top - top0) - SPACER_MIN;  // (a) đỉnh mốc dời xuống `cut` — phải vẫn khuất trên màn hình
  const free = r.bottom - top0 - el.clientHeight;  // (b) nội dung dời lên `cut` — phải vẫn khuất dưới màn hình
  const cut = Math.min(p.spacer - SPACER_MIN, Math.max(keep, free));
  if (cut < 1) return;
  p.spacer -= cut;
  sp.style.height = p.spacer + "px";
  if (keep >= free) el.scrollTop -= cut;
}
/** Mục `data-cv` (bỏ qua vẽ) trong khoảng ±1 màn hình quanh chỗ đang xem → vẽ thật NGAY trong sự kiện scroll (trước khi vẽ khung hình đó).
 *  IntersectionObserver báo trễ một khung: cuộn / nhảy rất nhanh (End rồi vuốt mạnh lên) làm mục bị bỏ qua hiện ra rồi mới được vẽ → Chrome
 *  tính phần bên trong là dịch bố cục (verify r3: 0.18). Tìm nhị phân theo thứ tự DOM; đọc hết rồi mới ghi (một lần layout). */
function cvNear(p) {
  const el = p.el, fl = flowOf(p);
  if (!el || !fl || !p.cvSet || !p.cvSet.size || !el.clientHeight) return;
  const kids = fl.children, n = kids.length, H = el.clientHeight, top = el.getBoundingClientRect().top;
  let lo = 1, hi = n - 1;
  while (lo < hi) { const m = (lo + hi) >> 1; if (kids[m].getBoundingClientRect().bottom < top - H) lo = m + 1; else hi = m; }
  const on = [];
  for (let i = lo; i < n; i++) {
    const x = kids[i];
    if (x.getBoundingClientRect().top > top + 2 * H) break;
    if (x.hasAttribute("data-cv")) on.push(x);
  }
  for (const x of on) x.removeAttribute("data-cv");
}

/** Mốc / khoảng giữ chỗ của mục cũ chưa vẽ (`p.hide`): tới gần (IntersectionObserver, cách 1500 px) thì vẽ thêm MORE_STEP mục. Nút cho bàn
 *  phím / trình đọc màn hình. Vẽ hết mà còn khoảng dư → "Đầu cuộc trò chuyện". */
function More({ p, n }) {
  const ref = useRef(null);
  const more = () => {
    if (p.anchor || !p.hide.value) return;  // đợt trước chưa dựng xong / hết
    const el = p.el;
    // đang ở đầu dòng thời gian (xa đáy) mà còn "dính đáy" (sự kiện scroll chưa kịp tới): bỏ dính — kẻo ghim đáy kéo về cuối sau khi chèn
    if (el && p.scroll && p.scroll.stick && el.scrollHeight - el.scrollTop - el.clientHeight > el.clientHeight) p.scroll = { ...p.scroll, stick: false };
    initSpacer(p);  // khoảng giữ chỗ phải có cỡ TRƯỚC khi chèn (đo phần bị đẩy xuống)
    p.anchor = grabAnchor(p);
    p.hide.value = Math.max(0, p.hide.value - MORE_STEP);
  };
  useEffect(() => {
    const el = ref.current, root = el && el.closest(".mgr-log");
    if (!n || !el || !root || typeof IntersectionObserver !== "function") return undefined;
    const io = new IntersectionObserver((es) => { if (es.some((e) => e.isIntersecting) && root.clientHeight) more(); }, { root, rootMargin: "1500px 0px 0px 0px" });
    io.observe(el);
    return () => io.disconnect();
  }, [n]);
  return html`<div class="coord-more" ref=${ref}>${n ? html`<button type="button" class="btn ghost sm" onClick=${more}>Hiện ${Math.min(n, MORE_STEP)} mục trước (còn ${n})</button>`
    : html`<span class="muted small">Đầu cuộc trò chuyện</span>`}</div>`;
}

function Flow({ p }) {
  const items = p.items.value, run = p.runId.value, hide = p.hide.value;
  useLayoutEffect(() => { initSpacer(p); keepAnchor(p); fitSpacer(p); pinNow(p); });
  useEffect(() => cvArm(p));
  const list = mergeTimeline(items, p.actions.value.filter((a) => a.kind === "approval").map(apItem));
  let last = -1;
  for (let i = list.length - 1; i >= 0; i--) if (list[i].kind === "manager" && !list[i].notify) { last = i; break; }
  const from = Math.min(hide, list.length);
  const rows = [];
  if (from > 0 || p.spacer >= SPACER_MIN) rows.push(html`<${More} key="more" p=${p} n=${from} />`);
  for (let i = from; i < list.length; i++) {
    const it = list[i];
    // `cont`: câu trả lời nối tiếp câu trả lời (ẩn dòng "Điều phối viên") — tính theo CẢ dòng thời gian, không theo anh em trong DOM: mục
    // đầu đang vẽ không đổi cỡ khi một đợt mục cũ được chèn trước nó (views/grabAnchor)
    const cont = it.kind === "manager" && !it.notify && i > 0 && list[i - 1].kind === "manager";
    rows.push(html`<${Row} key=${it.tmp || it.id || "i" + i} it=${it} p=${p} run=${it.kind === "actions" ? run : null} last=${i === last} cont=${cont} />`);
  }
  return rows;
}

/* content-visibility cho mục `cvx` (mục cũ của ảnh chụp) — CHỈ khi mục ở XA màn hình (> CV_FAR px, IntersectionObserver), gần thì vẽ thật:
 * - Chrome tính mục bị bỏ qua (content-visibility) hiện ra trong MỘT khung hình (kéo thanh cuộn, vuốt mạnh) là dịch bố cục — toạ độ cũ của
 *   phần bên trong đã cũ (CLS 3–4 khi cuộn nhanh 2000 mục, verify r2). Mục gần màn hình luôn được vẽ trước khi cuộn tới → không dịch;
 * - cỡ giữ chỗ = cỡ THẬT đo lúc tắt vẽ, ghi vào `contain-intrinsic-size` của mục (Chrome chỉ tự nhớ cỡ của mục đã được vẽ khi có
 *   content-visibility; mục vẽ dần ở ngoài màn hình thì chưa → nhận mặc định 400px, cuộn tới co lại = dịch);
 * - mục xa vẫn bỏ qua dựng/vẽ → chữ chạy ở cuối không phải vẽ lại cả 2000 mục.
 * Gắn bằng thuộc tính DOM (Preact không quản) → vẽ lại một dòng không làm mất. */
const CV_FAR = 4000;
const extra = new Map();  // lớp → padding + viền dọc (cùng lớp cùng giá trị; getComputedStyle một lần mỗi lớp)
function boxExtra(x) {
  const k = x.className;
  let v = extra.get(k);
  if (v === undefined) {
    const c = getComputedStyle(x);
    v = (parseFloat(c.paddingTop) || 0) + (parseFloat(c.paddingBottom) || 0) + (parseFloat(c.borderTopWidth) || 0) + (parseFloat(c.borderBottomWidth) || 0);
    extra.set(k, v);
  }
  return v;
}
function cvArm(p) {
  if (p.cvT) return;
  p.cvT = requestAnimationFrame(() => requestAnimationFrame(() => {
    p.cvT = 0;
    const el = p.el;  // khung ẩn (display:none) chưa dựng gì → chưa đo được: đợi lúc hiện (Pane gọi lại)
    if (!el || !el.clientHeight || typeof IntersectionObserver !== "function") return;
    if (!p.cvIO) {
      p.cvIO = new IntersectionObserver((es) => {
        if (!el.clientHeight) return;  // khung vừa ẩn: giữ nguyên
        const far = es.filter((e) => !e.isIntersecting).map((e) => e.target);
        // đọc hết rồi mới ghi (một lần layout). `contain-intrinsic-size` là cỡ HỘP NỘI DUNG (padding + viền cộng thêm) → trừ phần đó
        // (thẻ câu hỏi/duyệt có padding 16 px + viền): ghi nguyên offsetHeight thì mục bỏ qua vẽ cao hơn thật, vẽ lại là co → dịch bố cục
        const hs = far.map((x) => (x.hasAttribute("data-cv") ? 0 : x.offsetHeight - boxExtra(x)));
        far.forEach((x, k) => { if (hs[k] > 0) x.style.containIntrinsicSize = "auto " + hs[k] + "px"; x.setAttribute("data-cv", ""); });
        for (const e of es) if (e.isIntersecting) e.target.removeAttribute("data-cv");
      }, { root: el, rootMargin: CV_FAR + "px 0px" });
    }
    const seen = p.cvSet || (p.cvSet = new Set());
    for (const x of seen) if (!x.isConnected) { p.cvIO.unobserve(x); seen.delete(x); }  // mục đã bỏ (ảnh chụp mới)
    for (const x of el.querySelectorAll(".coord-flow > .cvx:not([data-cvo])")) { x.setAttribute("data-cvo", ""); seen.add(x); p.cvIO.observe(x); }
  }));
}

function Empty({ p }) {
  const tabs = ui.store.tabs.value, ws = p.scope !== LOBBY ? [...tabs.active, ...tabs.closed].find((t) => t.ws === p.scope) : null;
  const conv = p.conv.value;
  return html`<div class="empty mgr-hero coord-empty"><${Icon} n="logo" c="hero-mark" /><b>${ws && !conv ? ws.title : !conv ? "Hôm nay giao việc gì cho đội?" : "Chưa có tin nhắn"}</b>
    <span>${ws && !conv ? "Nhắn gì ở đây cũng thuộc luồng này. Điều phối viên nhớ luồng qua ghi chú ở panel bên phải."
      : "Nói mục tiêu bằng lời — điều phối viên tự tạo agent/team, giao việc, theo dõi và báo lại. Mỗi epic nên mở một luồng (＋ Luồng) để việc không lẫn vào nhau."}</span>${conv ? null : html`<${HeroLine} />`}</div>`;
}

/** Cuộn về đáy (bấm "Tin mới nhất" / vừa gửi): dính lại. */
export function jumpBottom(p, smooth) {
  p.scroll = { stick: true, top: p.scroll ? p.scroll.top : 0, unseen: false };
  p.jump.value = false;
  const el = p.el;
  if (!el) return;
  if (smooth && el.scrollTo) { el.scrollTo({ top: el.scrollHeight, behavior: "smooth" }); return; }
  el.scrollTop = el.scrollHeight;
}

/** Một khung = một vùng cuộn `.mgr-log`; khung ẩn vẫn ở trong DOM (giữ chỗ cuộn, nháp, đính kèm ở store). Cuộn dính đáy: `scroll.js`;
 *  ResizeObserver trên khối nội dung → chữ chạy / ảnh / mục mới làm khối lớn thêm thì ghim đáy (nếu đang dính) hoặc bật nút "Tin mới nhất". */
function Pane({ p, on }) {
  const ref = useRef(null), flow = useRef(null);
  // `p.el` gắn ngay khi Preact gắn DOM (ref callback, TRƯỚC mọi useLayoutEffect — Flow/initSpacer cần nó ở lần vẽ đầu)
  const setRef = useRef((el) => { ref.current = el; if (el) p.el = el; }).current;
  const loaded = p.loaded.value, err = p.error.value, empty = p.empty.value;
  if (!p.scroll) p.scroll = initScroll();
  useEffect(() => {
    const el = ref.current, fl = flow.current;
    if (!el || !fl) return undefined;
    p.el = el;
    const put = (s) => { p.scroll = s; const j = !!(s.unseen && !s.stick); if (p.jump.value !== j) p.jump.value = j; };
    // "người đang cuộn": lăn chuột / vuốt / phím cuộn trong 400 ms qua, hoặc đang giữ chuột trên khung (kéo thanh cuộn)
    let userAt = 0, down = false;
    const now = () => performance.now();
    const onSc = () => { cvNear(p); fitSpacer(p); sc(); noteSoon(); };
    let noteT = 0;  // mốc đọc (mục đầu đang thấy) ghi lại sau mỗi lần cuộn, gộp theo khung hình
    const noteSoon = () => { if (!noteT) noteT = requestAnimationFrame(() => { noteT = 0; noteRead(p); }); };
    const sc = () => put(onScroll(p.scroll, { top: el.scrollTop, height: el.scrollHeight, client: el.clientHeight }, down || now() - userAt < 400));
    const onWheel = (e) => { userAt = now(); if (e.deltaY < 0) put(onUserUp(p.scroll)); };
    let ty = 0;
    const onTs = (e) => { userAt = now(); ty = e.touches[0].clientY; };
    const onTm = (e) => { userAt = now(); if (e.touches[0].clientY > ty + 4) put(onUserUp(p.scroll)); };
    const onPd = () => { down = true; userAt = now(); };
    const onPu = () => { if (down) { down = false; userAt = now(); } };
    const onKey = (e) => {
      if (!/^(PageUp|PageDown|ArrowUp|ArrowDown|Home|End| )$/.test(e.key) || !el.clientHeight) return;
      const t = e.target;
      if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
      userAt = now();
    };
    let lastH = fl.offsetHeight, lastW = el.clientWidth;
    const ro = typeof ResizeObserver === "function" ? new ResizeObserver(() => {
      if (!el.clientHeight) return;  // khung ẩn
      // khung đổi BỀ NGANG (panel xem tệp mở/đóng, đổi cỡ cửa sổ): chữ xuống dòng lại → giữ mục đang đọc tại chỗ (đang dính đáy thì ghim đáy
      // như mọi lần đổi cỡ); nội dung cao thêm vì xuống dòng không phải "tin mới chưa thấy"
      const w = el.clientWidth, wide = w !== lastW;
      lastW = w;
      if (wide && !p.scroll.stick) keepRead(p);
      const hh = fl.offsetHeight, r = onGrow(p.scroll, !wide && hh > lastH + 1);
      lastH = hh;
      put(r.s);
      if (r.pin) el.scrollTop = el.scrollHeight;
    }) : null;
    if (ro) { ro.observe(fl); ro.observe(el); }
    const opt = { passive: true };
    el.addEventListener("scroll", onSc, opt);
    el.addEventListener("wheel", onWheel, opt);
    el.addEventListener("touchstart", onTs, opt);
    el.addEventListener("touchmove", onTm, opt);
    el.addEventListener("pointerdown", onPd, opt);
    window.addEventListener("pointerup", onPu, opt);
    document.addEventListener("keydown", onKey, true);
    return () => {
      if (ro) ro.disconnect();
      el.removeEventListener("scroll", onSc); el.removeEventListener("wheel", onWheel);
      el.removeEventListener("touchstart", onTs); el.removeEventListener("touchmove", onTm);
      el.removeEventListener("pointerdown", onPd); window.removeEventListener("pointerup", onPu);
      document.removeEventListener("keydown", onKey, true);
      if (p.cvIO) { p.cvIO.disconnect(); p.cvIO = null; p.cvSet = null; }
      if (noteT) cancelAnimationFrame(noteT);
      if (p.el === el) p.el = null;
    };
  }, []);
  // hiện lại khung (Chrome mất scrollTop khi display:none): dính → đáy, không → đúng chỗ cũ
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || !on) return;
    initSpacer(p);
    el.scrollTop = p.scroll.stick ? el.scrollHeight : p.scroll.top;
    if (!p.scroll.stick) keepRead(p);  // bề ngang đổi trong lúc khung ẩn (panel xem tệp, cửa sổ) → về đúng mục đang đọc, không chỉ đúng số px
    cvArm(p);
  }, [on, loaded]);
  return html`<div class=${"mgr-log" + (empty ? " is-empty" : "")} ref=${setRef} hidden=${!on} data-pane=${p.id} aria-label="Dòng trò chuyện">
    ${!loaded ? html`<div class="coord-loading" role="status">${err ? html`<span class="danger-t">${err}</span>` : html`<span class="tx-spin" aria-hidden="true"></span>Đang tải…`}</div>` : null}
    ${empty ? html`<${Empty} p=${p} />` : null}
    <div class="coord-body" ref=${flow}><div class="coord-flow"><${Flow} p=${p} /></div><${PendingSlot} p=${p} /></div>
  </div>`;
}

// ------------------------------------------------------------------ cột phải
function Status() {
  const m = ui.store.manager.value || {};
  return html`<div class="mgr-st" id="mgr-status">
    <div class="mgr-st-who"><span class=${"avatar " + (m.avatar || "c0")} aria-hidden="true">${(m.name || "?").slice(0, 1)}</span>
      <div class="acard-name"><a href=${"/agents/" + encodeURIComponent(m.agent_id || "")}>${m.name || m.agent_id}</a><div class="r">${m.agent_id}</div></div>
      <span class=${"pill " + (m.status_tone || "muted")}><${Icon} n=${m.status_icon || "circle"} c=${m.status_icon === "dot" && m.status_tone === "ok" ? "pulse" : ""} />${m.status_label || ""}</span></div>
    <dl class="kv">
      <div><dt>Kiểm tra định kỳ gần nhất</dt><dd>${m.last_tick ? html`${fmtTs(m.last_tick)} <span class="muted small">(${relText(m.last_tick)})</span>` : "chưa chạy"}</dd></div>
      <div><dt>Kiểm tra định kỳ kế tiếp</dt><dd>${m.next_tick ? fmtTs(m.next_tick) : "khi có sự kiện"}</dd></div>
      <div><dt>Hôm nay</dt><dd>${m.cost_today || "—"}</dd></div>
    </dl></div>`;
}

function WsSide({ ws }) {
  const tk = ws.tasks || {};
  const back = "/manager?w=" + encodeURIComponent(ws.id);
  return html`
    <section class="mgr-side-sec ws-side">
      <div class="ws-side-head"><h3>${ws.title}</h3>${ws.key ? html`<span class="pill muted">${ws.key}</span>` : null}</div>
      <progress class="ws-progress" max=${tk.total || 1} value=${tk.done || 0} aria-label="Tiến độ task"></progress>
      <p class="muted small">${tk.done || 0}/${tk.total || 0} task xong${tk.blocked ? html` · <span class="danger-t">${tk.blocked} bị chặn</span>` : null}${ws.needs_human ? " · " + ws.needs_human + " cần bạn" : ""}</p>
      <ul class="ws-tasks">${(ws.open_tasks || []).map((t) => html`<li key=${t.id}><span class=${"ws-dot " + (t.status === "blocked" ? "danger" : t.status === "running" ? "run" : "idle")} title=${t.status}></span><a href=${"/tasks/" + encodeURIComponent(t.id)}>${t.title}</a></li>`)}
        ${(ws.recent_done || []).slice().reverse().map((t) => html`<li key=${"d" + t.id} class="done"><span class="ws-dot done" title="done"></span><a href=${"/tasks/" + encodeURIComponent(t.id)}>${t.title}</a></li>`)}</ul>
    </section>
    <section class="mgr-side-sec ws-side">
      <details class="ws-state"><summary class="ws-side-head"><h3>Ghi chú luồng</h3><span class="btn sm ghost">Sửa</span></summary>
        <form method="post" action="/do/ws_state" class="ws-form"><${Hidden} name="csrf" value=${ui.csrf} /><${Hidden} name="id" value=${ws.id} /><${Hidden} name="next" value=${back} />
          <textarea name="state" rows="10" maxlength="12000" aria-label="Ghi chú luồng" value=${ws.state || ""}></textarea>
          <button class="btn sm primary" type="submit">Lưu</button></form></details>
      ${ws.state ? html`<pre class="ws-state-pre">${ws.state}</pre>` : html`<p class="muted small">Chưa có. Điều phối viên tự ghi quyết định, PR, việc tiếp theo vào đây và đọc lại mỗi khi bắt đầu session mới.</p>`}
    </section>
    <section class="mgr-side-sec ws-side"><${WsForms} ws=${ws} /></section>`;
}

/** Panel phải = "Đội đang làm gì" (TeamSide): việc cần bạn, agent đang làm (Xem → diễn biến trong panel trượt), ghi chú/task của luồng;
 *  "Hành động gần đây" và thao tác điều phối viên (kiểm tra ngay, huỷ chỉ định) thu gọn ở cuối. */
function Side({ p }) {
  // khởi động: khung đang hiện vẽ trước, panel phải vẽ ở khung hình sau (tách long task lúc mở trang)
  if (ui.late && !ui.late.value) return html`<aside class="mgr-side" id="mgr-side" aria-label="Đội đang làm gì"></aside>`;
  const s = ui.store, m = s.manager.value || {}, side = s.side.value, ws = p && p.workstream.value;
  const back = p ? paneUrl(p.conv.value, p.scope) : "/manager";
  return html`<aside class="mgr-side" id="mgr-side" aria-label="Đội đang làm gì">
    <div class="mgr-side-head"><h2>Đội đang làm gì</h2><button type="button" class="btn ghost sm icon" id="mgr-info-close" title="Đóng" aria-label="Đóng"><${Icon} n="x" /></button></div>
    <${TeamSide} />
    ${ws ? html`<${WsSide} ws=${ws} />` : null}
    <details class="mgr-side-sec side-fold"><summary><h3>Hành động gần đây của điều phối viên</h3><${Icon} n="chev-down" c="sm chev" /></summary>
      <ol class="feed" id="mgr-actions">${side.length ? side.map((a, i) => html`<li key=${i} class=${"fl " + (a.ok === false ? "danger" : "ok")} title=${a.summary}><span class="fl-dot" aria-hidden="true"></span>
        <span class="fl-main"><span class="fl-text">${a.summary}</span>${a.target && a.target.href ? html` · <a href=${a.target.href}>${a.target.label}</a>` : null}</span>
        <span class="fl-ts">${fmtTs(a.ts)}</span></li>`) : html`<li class="empty">Chưa có hành động nào.</li>`}</ol>
    </details>
    <details class="mgr-side-sec side-fold"><summary><h3>Điều phối viên</h3><span class=${"pill " + (m.status_tone || "muted")}>${m.status_label || ""}</span><${Icon} n="chev-down" c="sm chev" /></summary>
      <${Status} />
      <div class="btn-row mgr-ctl">
        <${Act} name="manager_tick" label="Kiểm tra ngay" cls="btn sm" ic="zap" next=${back} title="Gom sự kiện đang chờ và cho điều phối viên xử lý ngay"
          confirm="Cho điều phối viên kiểm tra định kỳ NGAY? Nó xem sự kiện đang chờ + việc còn mở và xử lý (một lượt chạy thật, tốn tiền)." />
        <${Act} name="manager_unset" label="Huỷ chỉ định" fields=${{ current: m.agent_id || "" }} cls="btn sm ghost danger-t" next="/manager"
          confirm=${"Huỷ chỉ định điều phối viên " + (m.agent_id || "") + "? Agent vẫn còn, chỉ mất vai trò."} />
      </div>
    </details>
  </aside>`;
}

// ------------------------------------------------------------------ gốc
export function App() {
  const s = ui.store, p = s.active.value, panes = s.panes.value;
  const empty = !!p && p.empty.value;
  return html`
    <section class=${"mgr-chat" + (empty ? " is-empty" : "")}>
      <${Header} p=${p} />
      <${Estop} />
      <${TabBar} />
      <div class="coord-panes">${panes.map((x) => html`<${Pane} key=${x.id} p=${x} on=${x === p} />`)}</div>
      <p class="sr-only" id="mgr-status-live" role="status"></p>
      <${Tray} />
      ${p ? html`<${Composer} p=${p} />` : null}
    </section>
    <${Side} p=${p} />`;
}

/* ------------------------------------------------------------------ luồng việc ngay trong chat (`web/flow.py`, `GET /api/manager/flow`):
 * - Khay "Cần bạn" ghim trên ô nhập (mọi agent, mọi hội thoại; số = huy hiệu menu). Thẻ duyệt/câu hỏi là CÙNG component của dòng thời gian,
 *   gắn vào một "khung giả" `tray` ({items, actions} như một khung) → duyệt/trả lời đi CÙNG đường `/api/manager/act/*` (plan_action, bước
 *   xác nhận, idem, bước 2 → trang Duyệt). Không có đường duyệt mới.
 * - Thẻ việc sống dưới khối "Đã làm N việc": đích task/run của thẻ hành động → trạng thái (present.display_state), agent, bước hiện tại;
 *   Xem = diễn biến trong panel trượt (files.js `a[data-xpanel]`), Nhắn thêm (/do/steer), Dừng (/do/stop, hộp xác nhận của app.js).
 * - "Đội đang làm gì" (panel phải) + dòng tình hình ở hội thoại mới.
 * Làm mới: hỏi lại sau sự kiện SSE (ws.status/tick — main gọi `flowSoon`), sau mỗi lần duyệt/trả lời, và theo nhịp (5 s khi có việc đang
 * chạy, 20 s khi rảnh; tab ẩn thì thôi). Chữ đều là dữ liệu: children của htm (textContent).
 */

export const flow = signal(null);
export const trayOpen = signal(false);
const tray = { items: signal([]), actions: signal([]) };
const want = new Set();
let T = 0;

export function flowSoon(ms) { clearTimeout(T); T = setTimeout(load, ms == null ? 400 : ms); }

/** Giữ bản đang thao tác dở (đang gửi / đang hỏi xác nhận / lỗi / nháp) khi ảnh chụp mới tới. */
function keep(old, nw, k) {
  const m = new Map(old.map((x) => [x.id, x]));
  return nw.map((x) => { const o = m.get(x.id), s = o && (k ? o[k] : o); return s && (s.busy || s.ask || s.err || s.draft) ? o : x; });
}

async function load() {
  clearTimeout(T);
  if (document.hidden) return;  // main gọi lại khi tab hiện (visibilitychange → status)
  let f = null;
  try { f = await getJSON("/api/manager/flow" + (want.size ? "?work=" + Array.from(want).slice(-12).join(",") : "")); } catch (_) {}
  if (f && f.need) {
    const it = f.need.items || [];
    tray.actions.value = keep(tray.actions.value, it.filter((x) => x.kind === "approval"));
    tray.items.value = keep(tray.items.value, it.filter((x) => x.kind === "question").map(({ kind, ...q }) => ({ kind, id: "q-" + q.id, q })), "q");
    flow.value = f;
  }
  const live = f && (f.team.length || Object.values(f.work || {}).some((w) => w.live));
  T = setTimeout(load, live ? 5000 : 20000);
}

export function startFlow() {
  for (const k of ["decide", "answer"]) { const fn = ui[k]; ui[k] = async (...a) => { await fn(...a); flowSoon(700); }; }
  load();
}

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

// ------------------------------------------------------------------ thẻ việc sống
function Ava({ id }) { return html`<span class="avatar sm" aria-hidden="true">${(id || "?").slice(0, 1)}</span>`; }

function Look({ w, label }) {
  return w.run_id ? html`<a class="btn ghost sm" href=${"/runs/" + encodeURIComponent(w.run_id)} data-xpanel="" data-ptitle=${w.title}><${Icon} n="panel" c="sm" /><span>${label || "Xem"}</span></a>` : null;
}

function WorkCard({ t }) {
  const w = ((flow.value || {}).work || {})[t.id] || { title: t.label, label: "đang tải…", tone: "muted", href: t.href };
  if (w.skip) return null;
  return html`<article class=${"wcard" + (w.live ? " live" : "") + (w.end ? " end" : "")} data-tone=${w.tone}>
    <div class="wcard-head"><${Ava} id=${w.agent} /><div class="wcard-t"><a href=${w.href}>${w.title}</a>
      <div class="wcard-m">${w.agent ? html`<span>${w.agent}</span>` : null}<span class=${"pill " + (w.tone || "muted")}>${w.label}</span>${w.step ? html`<span class="wcard-step">${w.step}</span>` : null}</div></div></div>
    ${w.result ? html`<p class="wcard-res">${w.result}</p>` : null}
    <div class="wcard-acts"><${Look} w=${w} />
      ${w.live && w.run_id ? html`<details class="wcard-steer"><summary class="btn ghost sm"><${Icon} n="chat" c="sm" /><span>Nhắn thêm</span></summary>
        <form method="post" action="/do/steer"><${Hidden} name="csrf" value=${ui.csrf} /><${Hidden} name="id" value=${w.run_id} /><${Hidden} name="next" value=${location.pathname + location.search} />
          <textarea name="text" rows="2" maxlength="4000" required aria-label=${"Nhắn thêm cho " + (w.agent || "agent")}></textarea>
          <button class="btn sm primary" type="submit">Gửi</button></form></details>
        <${Act} name="stop" label="Dừng" fields=${{ id: w.run_id }} cls="btn ghost sm danger-t" ic="stop" confirm=${"Dừng việc “" + w.title + "”? Agent sẽ ngừng ngay."} />` : null}
    </div></article>`;
}

export function WorkCards({ items }) {
  const seen = new Set(), ts = [];
  for (const a of items || []) {
    const t = a.target || {};
    if ((t.kind === "task" || t.kind === "run") && t.id && !seen.has(t.id)) { seen.add(t.id); ts.push(t); }
  }
  if (!ts.length) return null;
  let add = false;
  for (const t of ts) if (!want.has(t.id)) { want.add(t.id); add = true; }
  if (add) flowSoon(50);
  return html`<div class="wcards">${ts.map((t) => html`<${WorkCard} key=${t.id} t=${t} />`)}</div>`;
}

// ------------------------------------------------------------------ "Đội đang làm gì" + dòng tình hình
export function TeamSide() {
  const f = flow.value;
  if (!f) return html`<section class="mgr-side-sec"><p class="muted small">Đang tải tình hình đội…</p></section>`;
  const n = f.need || {};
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
      <p class="muted small team-foot">${f.idle} agent rảnh · hôm nay ${f.cost_today} · <a href="/agents">Đội ngũ</a></p></section>`;
}

export function HeroLine() {
  const f = flow.value;
  if (!f) return null;
  const n = (f.need || {}).count || 0, busy = f.team.length;
  return html`<p class="hero-line">${busy ? busy + " agent đang có việc" : "Cả đội đang rảnh"} · ${n ? html`<button type="button" class="linkish" onClick=${() => { trayOpen.value = true; }}>${n} việc cần bạn</button>` : "không có việc chờ bạn"}</p>`;
}
