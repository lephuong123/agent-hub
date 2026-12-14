// Island Điều phối — F4 plan-reply-ux-followups: HÀNH VI của thẻ tài liệu `DocCard` (coord/views.js) bằng Node, không DOM: dựng cây
// vnode Preact (gọi thẳng component, mở rộng component con), kiểm link Mở/Tải, mã hoá tham số, số từ, chữ là DỮ LIỆU (không HTML).
// Chạy: node tests/coord_doccard_check.mjs <gốc repo>. In "ok <tên>" mỗi ca; lỗi → "FAIL …" + mã thoát 1. tests/test_coord_island.py gọi file này.
import { register } from "node:module";
import { pathToFileURL } from "node:url";
import path from "node:path";

const ROOT = process.argv[2] || process.cwd();
const ST = path.join(ROOT, "src", "cfharness", "web", "static");
// import map của trang (web/coord.py VENDOR) → hook resolve cho Node
const VENDOR = {
  "preact": "vendor/preact-11.1.1/preact.mjs", "preact/hooks": "vendor/preact-11.1.1/hooks.mjs",
  "@preact/signals-core": "vendor/preact-signals-core-1.14.5/signals-core.mjs", "@preact/signals": "vendor/preact-signals-2.11.4/signals.mjs",
  "htm": "vendor/htm-3.1.1/htm.module.js", "streaming-markdown": "vendor/streaming-markdown-0.2.15/smd.min.js",
  "dompurify": "vendor/dompurify-3.4.18/purify.es.mjs",
};
const map = Object.fromEntries(Object.entries(VENDOR).map(([k, v]) => [k, pathToFileURL(path.join(ST, v)).href]));
register("data:text/javascript," + encodeURIComponent(
  `const M=${JSON.stringify(map)};export async function resolve(s,c,n){return M[s]?{url:M[s],shortCircuit:true}:n(s,c);}`));
const V = await import(pathToFileURL(path.join(ST, "coord", "views.js")).href);

let fails = 0;
function ok(name, cond, extra) {
  if (cond) console.log("ok " + name);
  else { fails++; console.log("FAIL " + name + (extra !== undefined ? " " + JSON.stringify(extra) : "")); }
}

// cây vnode → danh sách nút phẳng {tag, props, text} (mở rộng component hàm); chữ = nối mọi chuỗi con
function expand(v) {
  if (v == null || v === false || v === true) return [];
  if (Array.isArray(v)) return v.flatMap(expand);
  if (typeof v === "string" || typeof v === "number") return [{ text: String(v) }];
  if (typeof v.type === "function") return expand(v.type(v.props || {}));
  const kids = expand(v.props && v.props.children);
  return [{ tag: v.type, props: v.props || {}, kids }];
}
const nodes = (v) => { const out = []; const walk = (ns) => ns.forEach((n) => { out.push(n); if (n.kids) walk(n.kids); }); walk(expand(v)); return out; };
const textOf = (n) => (n.text != null ? n.text : (n.kids || []).map(textOf).join(""));
const card = (d, agent) => nodes(V.DocCard({ d, agent }));
const links = (ns) => ns.filter((n) => n.tag === "a");

ok("DocCard được export", typeof V.DocCard === "function");

// ---------------------------------------------------------------- link theo agent (gốc workspace điều phối viên)
{
  const ns = card({ path: "conv-mc_abcd/reports/bao cao & kết quả?#.md", name: "bao cao & kết quả?#.md", words: 1234 }, "dp");
  const root = ns[0];
  ok("gốc là div.mm-doc mang data-path", root.tag === "div" && root.props.class === "mm-doc" && root.props["data-path"] === "conv-mc_abcd/reports/bao cao & kết quả?#.md");
  const [view, dl] = links(ns);
  const q = "agent=dp&path=" + encodeURIComponent("conv-mc_abcd/reports/bao cao & kết quả?#.md");
  ok("Mở → /files/view theo agent, mã hoá path", view && view.props.href === "/files/view?" + q, view && view.props.href);
  ok("nút Mở: tab mới, rel=noopener", view.props.target === "_blank" && view.props.rel === "noopener" && /fchip-view/.test(view.props.class));
  ok("Tải → /files/raw …&dl=1", dl && dl.props.href === "/files/raw?" + q + "&dl=1", dl && dl.props.href);
  ok("nhãn Tải .md cho tệp markdown", textOf(dl).includes("Tải .md"));
  ok("tên tài liệu hiện nguyên văn", ns.some((n) => n.tag === "b" && textOf(n) === "bao cao & kết quả?#.md"));
  ok("số từ định dạng vi", ns.some((n) => n.tag === "span" && textOf(n) === (1234).toLocaleString("vi") + " từ"), ns.filter((n) => n.tag === "span").map(textOf));
}

// ---------------------------------------------------------------- link theo run (không biết hội thoại)
{
  const ns = card({ path: "reports/x.txt", name: "x.txt", run: "r_01HZ" }, "dp");
  const [view, dl] = links(ns);
  ok("có run → tham số run thay agent", view.props.href === "/files/view?run=r_01HZ&path=reports%2Fx.txt" && !view.props.href.includes("agent="), view.props.href);
  ok("tệp không phải .md → Tải về", textOf(dl).includes("Tải về") && !textOf(dl).includes(".md"));
  ok("không có số từ → không có dòng từ", !ns.some((n) => n.tag === "span" && / từ$/.test(textOf(n))));
}

// ---------------------------------------------------------------- tên độc hại là DỮ LIỆU
{
  const evil = '<img src=x onerror=alert(1)>.md';
  const ns = card({ path: "conv-mc_abcd/a.md", name: evil, words: 0 }, 'dp"><script>');
  ok("tên có thẻ HTML vẫn là chuỗi con (Preact gán textContent)", ns.some((n) => n.tag === "b" && n.kids.length === 1 && n.kids[0].text === evil));
  ok("không chèn HTML thô ở đâu", !ns.some((n) => n.props && n.props.dangerouslySetInnerHTML));
  ok("agent lạ bị mã hoá trong URL", links(ns).every((a) => !/[<>"]/.test(a.props.href)), links(ns).map((a) => a.props.href));
  ok("words = 0 → không hiện 0 từ", !ns.some((n) => n.tag === "span" && / từ$/.test(textOf(n))));
}

if (fails) { console.log(fails + " FAIL"); process.exit(1); }
console.log("ALL OK");
