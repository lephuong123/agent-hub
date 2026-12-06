/* Cổng đăng nhập của hệ — JS 'self' duy nhất (CSP không cho script inline). Mọi chữ đưa vào DOM qua textContent. */
(function () {
  "use strict";

  function onReady(fn) {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", fn);
    else fn();
  }

  // Hiện / ẩn mật khẩu
  function initPasswordToggles() {
    document.querySelectorAll(".p-password__toggle").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var input = document.getElementById(btn.getAttribute("aria-controls"));
        if (!input) return;
        var show = input.type === "password";
        input.type = show ? "text" : "password";
        btn.setAttribute("aria-pressed", show ? "true" : "false");
        btn.textContent = show ? "Ẩn" : "Hiện";
      });
    });
  }

  // Điều kiện mật khẩu (chỉ gợi ý — server kiểm lại)
  function initPwRules() {
    document.querySelectorAll("input[data-pwrules]").forEach(function (input) {
      var list = document.getElementById(input.getAttribute("data-pwrules"));
      if (!list) return;
      input.addEventListener("input", function () {
        var v = input.value || "";
        list.querySelectorAll("li[data-rule]").forEach(function (li) {
          var rule = li.getAttribute("data-rule");
          var ok = true;
          if (rule === "len") ok = v.length >= 12 && v.length <= 256;
          else if (rule === "not_common") ok = new Set(v).size > 3;
          li.setAttribute("data-ok", ok ? "true" : "false");
        });
      });
    });
  }

  // Trang vào Studio: tự gửi form POST mang token handoff (một lần)
  function initAutosubmit() {
    var form = document.querySelector("form[data-autosubmit]");
    if (!form) return;
    var sent = false;
    form.addEventListener("submit", function () { sent = true; });
    window.setTimeout(function () {
      if (!sent) { sent = true; form.submit(); }
    }, 300);
  }

  // Thăm dò tiến độ tạo Studio / đánh thức
  function initPoll() {
    var box = document.querySelector("[data-poll]");
    if (!box) return;
    var url = box.getAttribute("data-poll");
    var nextUrl = box.getAttribute("data-next");
    var delay = 2000;
    function tick() {
      fetch(url, { credentials: "same-origin", headers: { "Accept": "application/json" } })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          if (!d) return schedule();
          if (d.state === "ready") {
            window.location.assign(d.next || nextUrl || window.location.pathname);
            return;
          }
          if (d.state === "failed" || d.state === "locked") {
            window.location.reload();
            return;
          }
          if (Array.isArray(d.steps)) {
            var items = box.querySelectorAll("[data-steps] .p-step");
            d.steps.forEach(function (s, i) {
              var li = items[i];
              if (!li) return;
              li.classList.toggle("p-step--done", s === "done");
              li.classList.toggle("p-step--failed", s === "failed");
              if (s === "current") li.setAttribute("aria-current", "step");
              else li.removeAttribute("aria-current");
            });
            var bar = box.querySelector("[data-progress]");
            if (bar && typeof d.done === "number") bar.value = d.done;
            var n = box.querySelector("[data-done]");
            if (n && typeof d.done === "number") n.textContent = String(d.done);
          }
          schedule();
        })
        .catch(schedule);
    }
    function schedule() {
      delay = Math.min(delay * 1.2, 10000);
      window.setTimeout(tick, delay);
    }
    window.setTimeout(tick, delay);
  }

  // Tạo Studio: gợi ý địa chỉ từ tên + kiểm địa chỉ
  function slugify(s) {
    return (s || "").normalize("NFD").replace(/[̀-ͯ]/g, "").replace(/đ/g, "d").replace(/Đ/g, "d")
      .toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").replace(/-{2,}/g, "-").slice(0, 40).replace(/-+$/g, "");
  }

  function initCreate() {
    var form = document.querySelector("form[data-create]");
    if (!form) return;
    var name = form.querySelector("#name");
    var slug = form.querySelector("#slug");
    var st = form.querySelector("#slug-st");
    var touched = !!(slug && slug.value);
    var timer = null;
    function check() {
      if (!slug || !st) return;
      var v = slug.value.trim().toLowerCase();
      if (!v) { st.textContent = ""; return; }
      st.className = "p-status";
      st.setAttribute("aria-busy", "true");
      st.textContent = "Đang kiểm địa chỉ…";
      fetch(slug.getAttribute("data-check") + "?slug=" + encodeURIComponent(v), { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          st.removeAttribute("aria-busy");
          st.className = d.ok ? "p-status p-status--ok" : "p-error";
          st.textContent = d.message || "";
          slug.setAttribute("aria-invalid", d.ok ? "false" : "true");
          var old = form.querySelector(".p-suggest");
          if (old) old.remove();
          if (d.suggestions && d.suggestions.length) {
            var ul = document.createElement("ul");
            ul.className = "p-suggest";
            ul.setAttribute("aria-label", "Gợi ý địa chỉ còn trống");
            d.suggestions.forEach(function (x) {
              var li = document.createElement("li");
              var b = document.createElement("button");
              b.type = "button";
              b.textContent = x;
              b.setAttribute("data-suggest", x);
              li.appendChild(b);
              ul.appendChild(li);
            });
            st.insertAdjacentElement("afterend", ul);
          }
        })
        .catch(function () { st.removeAttribute("aria-busy"); st.textContent = ""; });
    }
    function later() { window.clearTimeout(timer); timer = window.setTimeout(check, 350); }
    if (name && slug) {
      name.addEventListener("input", function () {
        if (!touched) { slug.value = slugify(name.value); later(); }
      });
      slug.addEventListener("input", function () { touched = true; later(); });
    }
    form.addEventListener("click", function (e) {
      var t = e.target;
      if (t && t.getAttribute && t.getAttribute("data-suggest")) {
        slug.value = t.getAttribute("data-suggest");
        touched = true;
        check();
      }
    });
  }

  // Chép mật khẩu tạm (quản trị)
  function initCopy() {
    document.querySelectorAll("[data-copy]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var input = document.getElementById(btn.getAttribute("data-copy"));
        if (!input) return;
        input.select();
        if (navigator.clipboard) navigator.clipboard.writeText(input.value).catch(function () {});
        btn.textContent = "Đã chép";
      });
    });
  }

  onReady(function () {
    initPasswordToggles();
    initPwRules();
    initAutosubmit();
    initPoll();
    initCreate();
    initCopy();
  });
})();
