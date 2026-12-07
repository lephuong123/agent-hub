"""Cổng đăng nhập của MỘT hệ (plan-studio-portal §2.2, §3, §4, §5; dev-note `docs/dev-notes/studio-s34.md`).

- `service.py` — nghiệp vụ (đăng nhập mật khẩu/Google, phiên, đặt lại mật khẩu, tạo/đánh thức Studio, handoff, quản trị hệ), đồng bộ, trên `realm.store.PortalStore`.
- `app.py` — Starlette: định tuyến theo Host (tên gốc → trang giới thiệu tĩnh, `hub.<zone>` → cổng), cookie `__Host-cfh_<hệ>`, CSRF + Origin + Sec-Fetch-Site, CSP 'self'.
- `oidc.py` — Google OIDC code + PKCE + state + nonce, chỉ RS256, bắt buộc `email_verified`.
- `handoff.py` — token Ed25519 ≤ 60 s cho `https://st-<id>.<zone>/login/portal` (hợp đồng S2).
- `mailer.py` (SMTP / hộp thư giả), `turnstile.py`, `http.py` (HTTPS không proxy, không redirect), `admind.py` (op `realm.*`), `security.py`.
- `cli.py` — `cfharness portal serve|settings|secret` (chỉ người).
"""
