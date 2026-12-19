"""Proxy Streamable HTTP cục bộ. Mỗi run chỉ được gọi đúng URL đã cấu hình bằng khoá riêng của run."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hmac
import secrets
import socket
from dataclasses import dataclass, field
from typing import Any

from ..errors import HubError
from .oauth_http import request

HOST = "127.0.0.1"
HEADER = "x-cfh-mcp-key"
FORWARD = {"accept", "content-type", "mcp-session-id", "mcp-protocol-version", "last-event-id",
           "mcp-method", "mcp-name", "mcp-param", "mcp-request-id"}
RETURN = {"content-type", "mcp-session-id", "mcp-protocol-version", "retry-after", "allow"}


@dataclass
class Route:
    run: str
    name: str
    url: str
    static_headers: dict | None = field(default=None, repr=False)
    key: str = field(default_factory=lambda: "cfh_mcp_" + secrets.token_urlsafe(32), repr=False)
    tasks: set[asyncio.Task] = field(default_factory=set)


class OAuthProxy:
    def __init__(self, oauth: Any):
        self.oauth = oauth
        self.routes: dict[str, Route] = {}
        self.lock = asyncio.Lock()
        self.server = self.task = None
        self.base = ""

    async def start(self) -> None:
        async with self.lock:
            if self.base and self.task and not self.task.done():
                return
            import uvicorn

            class Server(uvicorn.Server):
                @contextlib.contextmanager
                def capture_signals(self):
                    yield  # tín hiệu thuộc daemon

            sock = socket.socket()
            try:
                sock.bind((HOST, 0))
                sock.setblocking(False)
                config = uvicorn.Config(self, access_log=False, log_config=None, lifespan="off", proxy_headers=False,
                                        ws="none", timeout_graceful_shutdown=1, server_header=False)
                self.server = Server(config)
                self.task = asyncio.create_task(self.server.serve(sockets=[sock]), name="mcp-oauth-proxy", context=contextvars.Context())
                async with asyncio.timeout(5):
                    while not self.server.started:
                        if self.task.done():
                            raise HubError("Không mở được proxy OAuth MCP.")
                        await asyncio.sleep(.01)
                self.base = f"http://{HOST}:{sock.getsockname()[1]}"
            except BaseException:
                sock.close()
                if self.task:
                    self.task.cancel()
                raise

    async def stop(self) -> None:
        self.revoke()
        if self.server:
            self.server.should_exit = True
            await self.task
        self.base = ""

    def register(self, run: str, row: dict) -> dict:
        if not self.base or self.task.done():
            raise HubError("Proxy OAuth chưa chạy.")
        path = "/mcp/" + secrets.token_urlsafe(18)
        route = Route(run, row["name"], row["url"])
        if row["mode"] == "run":  # kiểm tra HTTP không dùng OAuth
            route.static_headers = self.oauth.hub.secrets.resolve(row["headers"])
        self.routes[path] = route
        return {"type": "http", "url": self.base + path, "headers": {HEADER: route.key}}

    def revoke(self, *, run: str | None = None, name: str | None = None) -> None:
        for path, route in list(self.routes.items()):
            if (run is None or run == route.run) and (name is None or name == route.name):
                del self.routes[path]
                for task in route.tasks:
                    task.cancel()

    async def __call__(self, scope, receive, send):
        from starlette.requests import Request
        from starlette.responses import PlainTextResponse, StreamingResponse

        req = Request(scope, receive)
        headers = req.headers

        async def reply(status: int, text: str = ""):
            resp = PlainTextResponse(text, status, headers={"cache-control": "no-store", "referrer-policy": "no-referrer"})
            await resp(scope, receive, send)

        if headers.get("host") != self.base.removeprefix("http://") or "origin" in headers:
            return await reply(403)
        path = scope["path"]
        if path == "/callback" and req.method == "GET":
            try:
                await self.oauth.callback(self.base + "/callback?" + scope["query_string"].decode("ascii"))
                return await reply(200, "Đã kết nối MCP. Bạn có thể đóng thẻ này.")
            except Exception:  # fail-closed: từ chối callback, URL chứa mã một lần nên không ghi log
                return await reply(400, "Không kết nối được. Hãy quay lại trang MCP.")
        route = self.routes.get(path)
        if (not route or req.method not in ("GET", "POST", "DELETE") or scope["query_string"]
                or not hmac.compare_digest(route.key.encode(), headers.get(HEADER, "").encode("latin1"))):
            return await reply(403)
        task = asyncio.current_task()
        route.tasks.add(task)
        started = False
        try:
            body = bytearray()
            async for chunk in req.stream():
                body.extend(chunk)
                if len(body) > 8 * 1024 * 1024:
                    return await reply(413)
            out = {k: v for k, v in headers.items() if k in FORWARD}
            used = None
            for attempt in range(2):
                if route.static_headers is None:
                    used = await self.oauth.bearer(route.name, route.url, rejected=used)
                    out["authorization"] = "Bearer " + used
                else:
                    out.update({k.lower(): v for k, v in route.static_headers.items()})
                if path not in self.routes:
                    return await reply(403)
                async with request(route.url, req.method, route.url, content=bytes(body), headers=out, timeout=300) as r:
                    if r.status_code == 401 and not attempt and route.static_headers is None:
                        continue
                    if r.status_code in (401, 403):
                        self.oauth.mark(route.name, "needs-auth")
                        return await reply(403)
                    if 300 <= r.status_code < 400:
                        self.oauth.mark(route.name, "failed")
                        return await reply(502)
                    if req.method == "POST" and not route.run.startswith("probe_"):
                        self.oauth.mark(route.name, "connected" if r.is_success else "failed")
                    response = StreamingResponse(r.aiter_raw(), status_code=r.status_code,
                                                 headers={k: v for k, v in r.headers.items() if k in RETURN})
                    started = True
                    return await response(scope, receive, send)
        except asyncio.CancelledError:
            if path in self.routes:
                raise
            if not started:
                await reply(403)
        except Exception:  # fail-closed: không trả lỗi upstream có thể chứa token cho run
            if not started:
                if self.oauth.checks.get(route.name, {}).get("status") != "needs-auth":
                    self.oauth.mark(route.name, "failed")
                return await reply(502)
        finally:
            route.tasks.discard(task)
