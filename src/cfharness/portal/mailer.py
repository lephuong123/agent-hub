"""Gửi thư của cổng (plan §3.3) — SMTP miễn phí: Gmail/Google Workspace + MẬT KHẨU ỨNG DỤNG (đề xuất) hoặc Brevo.

Cấu hình (portal.db `settings`, quản trị đặt qua `cfharness portal settings set`): `smtp.host`, `smtp.port`, `smtp.user`, `smtp.from`,
`smtp.tls` (`starttls` mặc định | `ssl`). Mật khẩu ở vault của hệ (`smtp.password`, `cfharness portal secret set smtp.password`).
Gmail: host `smtp.gmail.com`, port 587 + starttls, user = địa chỉ Gmail, mật khẩu = mật khẩu ứng dụng 16 ký tự (Tài khoản Google → Bảo mật →
Xác minh 2 bước → Mật khẩu ứng dụng). Không có SMTP → `configured()` False: cổng ẩn "Quên mật khẩu?", quản trị nhận link/mật khẩu tạm để tự gửi.

Thư chỉ mang CHỮ CỐ ĐỊNH + link về đúng `portal_host` — không bao giờ có nội dung agent. Test dùng `MemoryMailer` (không mạng).
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from typing import Any, Callable, Protocol

log = logging.getLogger("cfharness.portal.mail")


class Mailer(Protocol):
    def configured(self) -> bool: ...

    def send(self, to: str, subject: str, body: str) -> bool: ...


@dataclass
class SmtpMailer:
    settings: Callable[[str, Any], Any]          # get_setting(key, default)
    password: Callable[[], str | None]           # vault smtp.password
    display_name: str = "cfharness"
    smtp_factory: Callable[..., Any] | None = None  # test: thay smtplib.SMTP

    def _cfg(self) -> dict[str, Any] | None:
        host, user, sender = self.settings("smtp.host", None), self.settings("smtp.user", None), self.settings("smtp.from", None)
        if not host or not (sender or user):
            return None
        return {"host": str(host), "port": int(self.settings("smtp.port", 587) or 587), "user": user, "from": str(sender or user),
                "tls": str(self.settings("smtp.tls", "starttls") or "starttls")}

    def configured(self) -> bool:
        c = self._cfg()
        return c is not None and (not c["user"] or bool(self.password()))

    def send(self, to: str, subject: str, body: str) -> bool:
        c = self._cfg()
        if c is None:
            return False
        msg = EmailMessage()
        msg["From"] = formataddr((self.display_name, c["from"]))
        msg["To"] = to
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain=c["from"].rsplit("@", 1)[-1] if "@" in c["from"] else None)
        msg.set_content(body)
        ctx = ssl.create_default_context()
        try:
            if c["tls"] == "ssl":
                s = (self.smtp_factory or smtplib.SMTP_SSL)(c["host"], c["port"], timeout=15, context=ctx)
            else:
                s = (self.smtp_factory or smtplib.SMTP)(c["host"], c["port"], timeout=15)
            with s:
                if c["tls"] != "ssl":
                    s.starttls(context=ctx)
                if c["user"]:
                    s.login(str(c["user"]), self.password() or "")
                s.send_message(msg)
            return True
        except (smtplib.SMTPException, OSError) as e:  # chỉ tên lớp lỗi — thông điệp SMTP có thể lặp lại địa chỉ/khoá
            log.warning("gửi thư lỗi: %s", e.__class__.__name__)
            return False


@dataclass
class MemoryMailer:
    """Hộp thư GIẢ cho test/demo: giữ thư trong RAM."""
    enabled: bool = True
    sent: list[dict[str, str]] = field(default_factory=list)

    def configured(self) -> bool:
        return self.enabled

    def send(self, to: str, subject: str, body: str) -> bool:
        if not self.enabled:
            return False
        self.sent.append({"to": to, "subject": subject, "body": body})
        return True


# ============================================================================ nội dung thư (chữ cố định)
def reset_mail(realm_name: str, url: str) -> tuple[str, str]:
    return (f"Đặt lại mật khẩu {realm_name}",
            f"Có người (hy vọng là bạn) vừa yêu cầu đặt lại mật khẩu tài khoản {realm_name}.\n\n"
            f"Mở link sau trong 30 phút để đặt mật khẩu mới (link chỉ dùng được một lần):\n{url}\n\n"
            "Nếu bạn không yêu cầu, hãy bỏ qua thư này — mật khẩu hiện tại chưa thay đổi.\n")


def credentials_mail(realm_name: str, origin: str, username: str, temp_pw: str) -> tuple[str, str]:
    return (f"Tài khoản {realm_name} của bạn",
            f"Quản trị {realm_name} vừa cấp tài khoản cho bạn.\n\nĐịa chỉ đăng nhập: {origin}/login\nTên đăng nhập: {username}\n"
            f"Mật khẩu tạm: {temp_pw}\n\nLần đầu đăng nhập bạn sẽ được yêu cầu đặt mật khẩu mới.\n")


def password_changed_mail(realm_name: str, origin: str) -> tuple[str, str]:
    return (f"Mật khẩu {realm_name} vừa được đổi",
            f"Mật khẩu tài khoản {realm_name} của bạn vừa được đổi và mọi phiên đăng nhập khác đã bị đăng xuất.\n\n"
            f"Nếu không phải bạn, hãy đặt lại mật khẩu ngay ở {origin}/password/forgot và báo quản trị hệ.\n")


def studio_ready_mail(realm_name: str, origin: str, studio_id: str, studio_name: str = "") -> tuple[str, str]:
    """Link vào Studio luôn qua cổng (`/s/<studio_id>`) — cổng kiểm thành viên rồi mới chuyển sang địa chỉ riêng của Studio."""
    what = f"Studio “{studio_name}”" if studio_name else "Studio của bạn"
    return (f"Studio của bạn trên {realm_name} đã sẵn sàng",
            f"{what} đã được tạo xong. Mở Studio: {origin}/s/{studio_id}\n")


def invite_mail(realm_name: str, studio_name: str, inviter: str, role_vi: str, url: str, exp_ddmmyyyy: str) -> tuple[str, str]:
    return (f"Lời mời vào Studio “{studio_name}” trên {realm_name}",
            f"{inviter} mời bạn vào Studio “{studio_name}” với vai trò {role_vi}.\n\n"
            f"Mở link sau và đăng nhập bằng đúng tài khoản có địa chỉ email này để nhận lời mời (hết hạn {exp_ddmmyyyy}):\n{url}\n\n"
            "Nếu bạn không quen người mời, hãy bỏ qua thư này.\n")


def transfer_mail(realm_name: str, studio_name: str, from_name: str, url: str, exp_ddmmyyyy: str) -> tuple[str, str]:
    return (f"Đề nghị nhận quyền sở hữu Studio “{studio_name}”",
            f"{from_name} đề nghị chuyển quyền sở hữu Studio “{studio_name}” trên {realm_name} cho bạn.\n\n"
            f"Xem chi tiết và quyết định trước {exp_ddmmyyyy}: {url}\n")
