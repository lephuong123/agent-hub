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
    initCopy();
  });
})();
