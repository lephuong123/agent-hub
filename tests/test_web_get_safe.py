"""plan-studio-id-routing PR4 (An ninh): KHÔNG handler GET nào của web hub thay đổi trạng thái.

Lý do: Studio bên cạnh trên cùng tên miền (`st-<id>.<zone>`) là CÙNG SITE — cookie SameSite=Strict vẫn đi kèm request nó kích hoạt
(`<img src>`, điều hướng, link). POST đã có CSRF + khoá `k` + `origin_guard`; GET không có lớp nào → GET phải chỉ đọc.

Cách kiểm (khả thi, không cần trình duyệt): đăng nhập, gọi MỌI route GET của app (tham số đường dẫn giả), ghi lại các method RPC mà
tiến trình web gửi cho daemon; không method nào được thuộc `auth.all_mutating()` (danh sách method GHI — mọi method ghi đều bọc audit).
Ngoại lệ phải có lý do trong `ALLOWED`.
"""

from __future__ import annotations

import re

import pytest
from starlette.routing import Route

from cfharness import auth
from cfharness.tui.client import AsyncHubClient

from test_web import env  # noqa: F401 — fixture daemon in-process + web

# GET được phép gọi method ghi — kèm lý do. Thêm mục = phải chứng minh không có tác dụng phụ người khác kích hoạt được.
ALLOWED: dict[str, str] = {}
SKIP_PREFIXES = ("/sse/", "/static/")  # luồng SSE chạy mãi / tệp tĩnh (không gọi daemon)


def _fill(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


async def test_no_get_handler_calls_mutating_rpc(env, monkeypatch):  # noqa: F811
    await env.login()
    seen: list[tuple[str, str]] = []
    cur = {"path": ""}
    orig = AsyncHubClient.call

    async def spy(self, method, params=None, *a, **kw):
        seen.append((cur["path"], method))
        return await orig(self, method, params, *a, **kw)

    monkeypatch.setattr(AsyncHubClient, "call", spy)
    mutating = auth.all_mutating()
    paths = sorted({_fill(r.path) for r in env.app.routes if isinstance(r, Route) and "GET" in (r.methods or set())})
    assert len(paths) > 50  # thật sự quét cả app
    checked = 0
    for p in paths:
        if p.startswith(SKIP_PREFIXES):
            continue
        cur["path"] = p
        r = await env.client.get(p, headers={"sec-fetch-site": "same-site"})
        assert r.status_code < 500 or r.status_code in (502, 503), (p, r.status_code)
        checked += 1
    bad = sorted({(p, m) for p, m in seen if m in mutating and ALLOWED.get(m) is None})
    assert not bad, bad
    assert checked > 50
