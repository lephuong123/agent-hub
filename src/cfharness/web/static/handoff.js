// plan-studio-id-routing PR4 — biến thể `web.portal.handoff_page`: tự gửi form cùng origin tới /login/portal/finish (templates/portal_handoff.html).
// Không đọc/ghi gì khác; khoá phiên chỉ tới qua fragment của phản hồi 303 bước 2 (app.js lưu như mọi đăng nhập).
(function () {
  "use strict";
  function go() {
    var f = document.getElementById("portal-handoff");
    if (f && !f.dataset.sent) {
      f.dataset.sent = "1";
      f.submit();
    }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", go);
  else go();
})();
