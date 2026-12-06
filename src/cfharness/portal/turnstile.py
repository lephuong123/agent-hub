"""Cloudflare Turnstile (miễn phí) trên nút tạo Studio (plan §3.1). Chỉ bật khi đặt `turnstile.site_key` (settings) + `turnstile.secret`
(vault). Kiểm phía server qua `siteverify` (HTTP thay được — test dùng bản GIẢ, không gọi Cloudflare). Không cấu hình → không đòi."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

from .http import HttpError, HttpFn, urllib_http

SITEVERIFY = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
SCRIPT_ORIGIN = "https://challenges.cloudflare.com"
SCRIPT_URL = f"{SCRIPT_ORIGIN}/turnstile/v0/api.js"


class Turnstile:
    def __init__(self, *, site_key: Callable[[], str | None], secret: Callable[[], str | None], http: HttpFn | None = None,
                 endpoint: str = SITEVERIFY) -> None:
        self.site_key = site_key
        self.secret = secret
        self.http = http or urllib_http
        self.endpoint = endpoint

    def enabled(self) -> bool:
        return bool(self.site_key()) and bool(self.secret())

    async def verify(self, response: Any, *, ip: str | None = None, hostname: str | None = None) -> bool:
        if not self.enabled():
            return True
        if not isinstance(response, str) or not 1 <= len(response) <= 2048:
            return False
        data = {"secret": self.secret() or "", "response": response}
        if ip:
            data["remoteip"] = ip
        try:
            status, body = await asyncio.to_thread(self.http, "POST", self.endpoint, data, {"Accept": "application/json"})
            r = json.loads(body) if status == 200 else {}
        except (HttpError, ValueError):
            return False
        if not isinstance(r, dict) or r.get("success") is not True:
            return False
        return not (hostname and r.get("hostname") not in (None, hostname))
