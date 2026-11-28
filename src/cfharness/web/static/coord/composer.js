/* Island Điều phối — ô nhập. MỘT ô nhập cho cả trang, gắn với khung đang hiện: chữ nháp (`p.draft`, sessionStorage) và tệp đính kèm
 * (`p.files`, File trong bộ nhớ) nằm ở store theo khung → đổi tab/hội thoại rồi quay lại vẫn còn nguyên.
 *
 * Giữ đúng id của trang cũ (#mgr-form, #mgr-text, #mgr-mic, #mgr-voice, input[name=voice], #mgr-err) → static/voice.js chạy không đổi:
 * nó điền chữ vào #mgr-text + bắn `input`, đặt input[name=voice], rồi requestSubmit() form này.
 */
import { h } from "preact";
import { useRef, useLayoutEffect, useState } from "preact/hooks";
import htm from "htm";
import { LOBBY, addFiles, isImg, humanSize, MAX_TEXT } from "./util.js";
import { ui, Icon, jumpBottom, flow } from "./views.js";
import { getJSON } from "./api.js";

const html = htm.bind(h);
const coarse = typeof matchMedia === "function" ? matchMedia("(pointer: coarse)") : null;

function grow(t) {
  if (!t) return;
  const cap = parseFloat(getComputedStyle(t).maxHeight) || 240;
  t.style.height = "auto";
  t.style.height = Math.min(t.scrollHeight + 2, cap) + "px";
}

function Thumb({ f }) {
  const ref = useRef(null);
  useLayoutEffect(() => {
    if (!ref.current || !window.FileReader) return;
    const rd = new FileReader(), im = ref.current;
    rd.onload = () => { im.src = rd.result; };
    rd.readAsDataURL(f);
  }, [f]);
  return html`<img ref=${ref} alt="" />`;
}

function Files({ p }) {
  const files = p.files.value;
  return html`<ul class="mgr-files" id="mgr-files" hidden=${!files.length} aria-label="Tệp đính kèm">${files.map((f, i) => {
    const dot = f.name.lastIndexOf(".");
    return html`<li key=${f.name + ":" + f.size + ":" + i}>
      ${isImg(f) ? html`<${Thumb} f=${f} />` : html`<span class="fi-ic">${dot > 0 ? f.name.slice(dot + 1, dot + 5) : "txt"}</span>`}
      <span class="fi-name" title=${f.name}>${f.name}</span><span class="fi-size">${humanSize(f.size)}</span>
      <button type="button" title=${"Bỏ " + f.name} aria-label=${"Bỏ " + f.name} onClick=${() => { const n = files.slice(); n.splice(i, 1); p.files.value = n; }}>×</button></li>`;
  })}</ul>`;
}

const SUGGEST_LOBBY = [
  ["inbox", "Có gì cần tôi?", "Có việc gì đang kẹt cần tôi không?"],
  ["home", "Tình hình hôm nay", "Tóm tắt tình hình các agent và task hôm nay."],
  ["dollar", "Chi phí tuần này", "Chi phí tuần này của từng team là bao nhiêu?"],
  ["task", "Giao việc mới…", "Giao việc mới: "],
];
const SUGGEST_WS = [
  ["home", "Tình hình luồng", "Tình hình luồng này: task nào xong, đang chạy, bị chặn? PR/nhánh đến đâu?"],
  ["inbox", "Còn gì kẹt?", "Trong luồng này còn gì kẹt cần tôi quyết không?"],
  ["task", "Cập nhật STATE", "Cập nhật STATE.md của luồng này cho đúng hiện trạng (quyết định, PR, câu hỏi mở, bước tiếp)."],
  ["task", "Giao việc mới…", "Giao việc mới trong luồng này: "],
];

// ------------------------------------------------------------------ `@agent` / `@team`: giao thẳng, không qua điều phối viên (plan-mention-direct §3.1)
// Gõ `@` ở đầu tin → popup (combobox ARIA) từ GET /api/manager/mentions. Chọn → chip "→ id" (p.to); khi gửi, chip thành `insert` ở đầu tin
// (daemon phân tích — client không tự giao việc). Chữ agent (tên, mô tả, lý do) chỉ là children của htm → textContent.
const AT = /^\s*@((?:agent:|team:)?[\w-]{0,63})( ?)$/i;  // caret còn trong token đầu tin (nhóm 2: vừa gõ khoảng trắng → chọn nếu khớp đúng id)
const mcache = new Map();
const MSTATE = { idle: ["rảnh", "muted"], running: ["đang chạy", "ok"], paused: ["tạm dừng", "warn"], ok: ["", "muted"], estop: ["ESTOP", "danger"] };

function Mentions({ mm, pick, setI }) {
  const opt = (x, i) => {
    const st = MSTATE[x.state] || ["", "muted"];
    const lab = x.kind === "team" ? (x.state === "estop" ? st[0] : x.members + " thành viên") : x.running ? st[0] + " " + x.running : st[0];
    return html`<div key=${x.kind + x.id} id=${"mgr-mo-" + i} role="option" aria-selected=${i === mm.i ? "true" : "false"} aria-disabled=${x.disabled ? "true" : undefined}
      class=${"mention-opt" + (i === mm.i ? " on" : "") + (x.disabled ? " off" : "")} title=${x.disabled ? x.reason || "Không chọn được" : x.desc || undefined}
      onClick=${() => pick(x)} onMouseMove=${() => i !== mm.i && setI(i)}>
      <${Icon} n=${x.kind === "team" ? "team" : "bot"} c="sm" /><b>${x.id}</b>${x.name && x.name !== x.id ? html`<span class="mention-name">${x.name}</span>` : null}
      ${lab ? html`<span class=${"pill " + st[1]}>${lab}</span>` : null}<span class="mention-desc">${x.disabled ? x.reason || "" : x.desc}</span></div>`;
  };
  const grp = (k, label) => {
    const xs = mm.items.map((x, i) => [x, i]).filter(([x]) => x.kind === k);
    return xs.length ? html`<div role="group" aria-label=${label}><div class="mention-h" aria-hidden="true">${label}</div>${xs.map(([x, i]) => opt(x, i))}</div>` : null;
  };
  return html`<div class="mention-pop" id="mgr-mentions" role="listbox" aria-label="Giao trực tiếp cho agent hoặc team" onMouseDown=${(e) => e.preventDefault()}>
    ${mm.items.length ? [grp("team", "Team"), grp("agent", "Agent")] : html`<div class="mention-none">Không có agent/team khớp “${mm.q}”</div>`}</div>`;
}

export function Composer({ p }) {
  const ta = useRef(null), form = useRef(null), fin = useRef(null);
  const draft = p.draft.value, files = p.files.value, err = p.sendErr.value;
  const tabs = ui.store.tabs.value;
  const wsTab = p.scope !== LOBBY ? [...tabs.active, ...tabs.closed].find((t) => t.ws === p.scope) : null;
  const busy = p.busy.value;  // computed: KHÔNG vẽ lại ô nhập mỗi khung hình khi chữ đang chạy
  const canStop = busy && !draft.trim() && !files.length;
  const to = p.to.value, fresh = p.fresh.value, cands = p.cands.value;
  const [mm, setMm] = useState(null), tm = useRef({ t: 0, ab: null, q: null });
  useLayoutEffect(() => { grow(ta.current); }, [p, draft]);
  useLayoutEffect(() => { setMm(null); }, [p]);
  useLayoutEffect(() => { const el = mm && document.getElementById("mgr-mo-" + mm.i); if (el && el.scrollIntoView) el.scrollIntoView({ block: "nearest" }); }, [mm && mm.i]);

  function pick(x) {
    if (!x || x.disabled) return;
    const t = ta.current, v = t ? t.value : draft, m = /^\s*@\S*\s?/.exec(v);
    p.to.value = { kind: x.kind, id: x.id, insert: x.insert };
    ui.store.setDraft(p, m ? v.slice(m[0].length) : v);
    p.cands.value = []; p.sendErr.value = ""; setMm(null);
    if (t) t.focus();
  }
  function show(q, kf, j, sp) {
    const items = [...(j.teams || []), ...(j.agents || [])].filter((x) => !kf || x.kind === kf);
    if (sp) { const hit = items.find((x) => x.id === q.toLowerCase()); if (hit) return pick(hit); return setMm(null); }
    if (!j.supported && !items.length) return setMm(null);  // daemon cũ: không popup
    const i = Math.max(0, items.findIndex((x) => !x.disabled));
    setMm({ q, items, i: items.length ? i : 0 });
  }
  function scan(t) {
    const m = !p.to.value && t ? AT.exec(t.value.slice(0, t.selectionStart == null ? t.value.length : t.selectionStart)) : null;
    if (!m || (m[2] && !m[1])) { if (mm) setMm(null); return; }
    const kf = /^team:/i.test(m[1]) ? "team" : /^agent:/i.test(m[1]) ? "agent" : "", q = m[1].replace(/^(agent|team):/i, "");
    const c = tm.current;
    clearTimeout(c.t);
    if (mcache.has(q)) return show(q, kf, mcache.get(q), !!m[2]);
    c.t = setTimeout(async () => {
      if (c.ab) c.ab.abort();
      c.ab = typeof AbortController === "function" ? new AbortController() : null;
      try {
        const j = await getJSON("/api/manager/mentions?limit=8&q=" + encodeURIComponent(q), c.ab && c.ab.signal);
        if (mcache.size > 50) mcache.clear();
        mcache.set(q, j);
        if (ta.current === t) scan(t);  // ô nhập có thể đã đổi trong lúc chờ → quét lại (lần này trúng cache)
      } catch (_) {}
    }, 150);
  }
  function unTo() { p.to.value = null; p.fresh.value = false; }

  function setErr(m) { p.sendErr.value = m || ""; }
  function add(list) {
    const r = addFiles(p.files.value, Array.from(list || []));
    p.files.value = r.files;
    setErr(r.errors.join("; "));
  }
  function submit(e) {
    e.preventDefault();
    const tgt = p.to.value;
    let t = ta.current ? ta.current.value : draft;
    if (tgt && !t.trim()) { setErr("Nhập yêu cầu cho " + tgt.id); return; }
    if (!t.trim() && !p.files.value.length) { if (busy) ui.stop(p); return; }
    if (tgt) t = tgt.insert + t;
    if (t.length > MAX_TEXT) { setErr("Tin quá dài (" + t.length + " ký tự, tối đa " + MAX_TEXT + ")"); return; }
    const vi = form.current && form.current.querySelector('input[name="voice"]');
    setMm(null);
    ui.send(p, t, p.files.value, vi ? vi.value : "", !!(tgt && tgt.kind === "agent" && p.fresh.value));
  }
  function onKey(e) {
    if (mm) {  // popup mở: phím điều hướng thuộc popup; Enter/Tab CHỌN (không gửi), Esc đóng (không dừng lượt)
      const n = mm.items.length, k = e.key;
      if ((k === "ArrowDown" || k === "ArrowUp") && n) { e.preventDefault(); setMm({ ...mm, i: (mm.i + (k === "ArrowDown" ? 1 : n - 1)) % n }); return; }
      if ((k === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) || (k === "Tab" && n)) { e.preventDefault(); pick(mm.items[mm.i]); return; }
      if (k === "Escape") { e.preventDefault(); setMm(null); return; }
    }
    const t = e.currentTarget;
    if (e.key === "Backspace" && p.to.value && t.selectionStart === 0 && t.selectionEnd === 0) { e.preventDefault(); unTo(); return; }
    // Esc (ô trống): dừng lượt đang trả lời. Enter gửi; Shift+Enter xuống dòng; màn cảm ứng: Enter = xuống dòng; không gửi khi đang gõ dấu (IME)
    if (e.key === "Escape" && busy && !e.currentTarget.value.trim()) { e.preventDefault(); ui.stop(p); return; }
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229 && !(coarse && coarse.matches)) {
      e.preventDefault();
      if (form.current.requestSubmit) form.current.requestSubmit(); else submit(e);
    }
  }
  function onPaste(e) {
    const fs = e.clipboardData && e.clipboardData.files;
    if (!fs || !fs.length) return;  // dán chữ: để trình duyệt tự xử lý
    e.preventDefault();
    const out = [];
    for (let f of fs) {
      // ảnh chụp màn hình dán vào thường tên "image.png" → đặt tên dễ phân biệt
      if (isImg(f) && /^image\.\w+$/.test(f.name)) {
        try { f = new File([f], "anh-dan-" + (p.files.value.length + out.length + 1) + "." + f.name.split(".").pop(), { type: f.type }); } catch (_) {}
      }
      out.push(f);
    }
    add(out);
  }
  let dropT = 0;
  function onDrag(e) {
    if (!e.dataTransfer || Array.prototype.indexOf.call(e.dataTransfer.types || [], "Files") < 0) return;
    e.preventDefault();
    const f = e.currentTarget;
    f.classList.add("drop"); clearTimeout(dropT);
    dropT = setTimeout(() => f.classList.remove("drop"), 150);
  }
  function onDrop(e) {
    if (!e.dataTransfer || !e.dataTransfer.files || !e.dataTransfer.files.length) return;
    e.preventDefault(); e.currentTarget.classList.remove("drop"); add(e.dataTransfer.files);
  }
  // có việc chờ bạn → gợi ý "Có gì cần tôi?" lên đầu, tô nổi
  const need = ((flow.value || {}).need || {}).count || 0;
  const sugg = (wsTab ? SUGGEST_WS : SUGGEST_LOBBY).slice().sort((a, b) => need ? (b[0] === "inbox") - (a[0] === "inbox") : 0);
  return html`<div class="composer-wrap">
    <button type="button" class="mgr-jump" id="mgr-jump" hidden=${!p.jump.value} title="Về tin mới nhất" aria-label="Về tin mới nhất"
      onClick=${() => jumpBottom(p, true)}><${Icon} n="chev-down" c="sm" /><span>Tin mới nhất</span></button>
    <form method="post" action="/manager/send" class="mgr-form" id="mgr-form" enctype="multipart/form-data" ref=${form}
          onSubmit=${submit} onDragOver=${onDrag} onDrop=${onDrop}>
      <input type="hidden" name="voice" value="" />
      <label class="sr-only" for="mgr-text">Tin nhắn cho điều phối viên</label>
      <${Files} p=${p} />
      <input type="hidden" name="direct_new" value=${to && fresh ? "1" : ""} />
      ${mm ? html`<${Mentions} mm=${mm} pick=${pick} setI=${(i) => setMm({ ...mm, i })} />` : null}
      ${to ? html`<div class="mention-chip"><span class="mm-to" title="Giao trực tiếp — không qua điều phối viên">→ ${to.kind === "team" ? "team:" : ""}${to.id}</span>
        ${to.kind === "agent" ? html`<button type="button" class=${"mention-fresh" + (fresh ? " on" : "")} aria-pressed=${fresh ? "true" : "false"}
          title="Bắt đầu phiên mới với agent này (mặc định: tiếp nối phiên trước trong hội thoại)" onClick=${() => { p.fresh.value = !fresh; }}>Phiên mới</button>` : null}
        <button type="button" class="mention-x" aria-label=${"Bỏ đích " + to.id} title="Bỏ — gửi cho điều phối viên" onClick=${() => { unTo(); if (ta.current) ta.current.focus(); }}>✕</button></div>` : null}
      <textarea id="mgr-text" name="text" rows="1" maxlength=${MAX_TEXT} ref=${ta} value=${draft}
        role="combobox" aria-autocomplete="list" aria-haspopup="listbox" aria-expanded=${mm ? "true" : "false"} aria-controls="mgr-mentions"
        aria-activedescendant=${mm && mm.items.length ? "mgr-mo-" + mm.i : undefined}
        placeholder=${to ? "Giao trực tiếp cho " + to.id + "…" : wsTab ? "Nhắn trong " + (wsTab.key || wsTab.title) + "… (@ để giao thẳng cho agent/team)" : "Nhắn điều phối viên… (@ để giao thẳng cho agent/team)"}
        onInput=${(e) => { ui.store.setDraft(p, e.currentTarget.value); scan(e.currentTarget); }} onKeyDown=${onKey} onPaste=${onPaste}
        onBlur=${() => mm && setMm(null)}></textarea>
      <div class="composer-bar">
        <input type="file" id="mgr-file" multiple class="sr-only" tabindex="-1" ref=${fin} onChange=${(e) => { add(e.currentTarget.files); e.currentTarget.value = ""; }} />
        <label for="mgr-file" class="btn ghost sm icon attach" id="mgr-attach" tabindex="0" role="button"
          title="Đính kèm ảnh, tệp văn bản, PDF/Excel/Word/PowerPoint (hoặc kéo–thả, dán ảnh)"
          onKeyDown=${(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fin.current.click(); } }}><${Icon} n="clip" /><span class="sr-only">Đính kèm tệp</span></label>
        <button type="button" class="btn ghost sm icon voice-mic" id="mgr-mic" data-voice-for="mgr-text" hidden aria-pressed="false" aria-label="Nhập bằng giọng nói"
          title="Nói để nhập (tiếng Việt) — bấm để bật/tắt, giữ để nói-thả; hoặc giữ Space khi ô trống"><${Icon} n="mic" /></button>
        <span class="composer-hint" title="Enter để gửi · Shift+Enter xuống dòng · Esc dừng · giữ Space (ô trống) để nói · kéo–thả hoặc dán ảnh để đính kèm">Enter gửi · Shift+Enter xuống dòng · Esc dừng</span>
        <button type="button" class="btn ghost sm icon voice-wave" id="mgr-voice" hidden aria-pressed="false" aria-label="Trò chuyện bằng giọng nói"
          title="Trò chuyện bằng giọng nói — nói, điều phối viên trả lời và đọc to"><${Icon} n="wave" /></button>
        <button class=${"btn primary send" + (canStop ? " stop" : "")} type="submit" id="mgr-send" title=${canStop ? "Dừng trả lời (Esc)" : "Gửi"} aria-label=${canStop ? "Dừng trả lời" : "Gửi"}
          disabled=${!busy && !draft.trim() && !files.length}><${Icon} n="arrow-up" c="i-send" /><${Icon} n="stop" c="i-stop" /></button>
      </div>
    </form>
    <div class="mgr-suggest" id="mgr-suggest">${sugg.map(([ic, label, fill]) =>
      html`<button type="button" key=${label} class=${need && ic === "inbox" ? "hot" : undefined} onClick=${() => ui.fill(p, fill, false)}><${Icon} n=${ic} c="sm" />${label}</button>`)}</div>
    <p class="mgr-err flash error" id="mgr-err" role="alert" hidden=${!err}>${err}${cands.length ? html`<span class="mention-cands"> Ý bạn là: ${cands.map((c) =>
      html`<button type="button" key=${c.insert} class="btn ghost sm" onClick=${() => pick(c)}>${c.insert.trim()}</button>`)}</span>` : null}</p>
    <p class="chat-disclaimer">Điều phối viên có thể nhầm · thao tác phá huỷ luôn chờ bạn duyệt.</p>
  </div>`;
}
