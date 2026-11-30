"""Server Ollama GIẢ chạy cục bộ (127.0.0.1, cổng ngẫu nhiên) cho test — không bao giờ chạm Ollama thật của máy dev.

Chỉ các endpoint CHỈ ĐỌC mà hub probe (provider_health.py): `GET /api/version`, `GET /api/tags`, `POST /api/show`, `GET /api/ps`.
Trạng thái đổi được giữa chừng: `models` (tag → {tools, remote, max_context}), `loaded` (danh sách {name, context_length, family}),
`down = True` → đóng kết nối (như server chết). `calls` ghi lại đường dẫn đã gọi (test chứng minh hub không gọi /api/generate…).
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class FakeOllama:
    def __init__(self, *, model: str = "qwen2.5:14b", max_context: int = 32768, loaded_ctx: int | None = None) -> None:
        self.version = "0.30.11"
        self.models: dict[str, dict[str, Any]] = {model: {"tools": True, "remote": False, "max_context": max_context}}
        self.loaded: list[dict[str, Any]] = [] if loaded_ctx is None else [{"name": model, "context_length": loaded_ctx}]
        self.required_key: str | None = None
        self.down = False
        self.calls: list[str] = []
        self.lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            def _send(self, code: int, obj: Any) -> None:
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _down(self) -> bool:
                if outer.required_key and self.headers.get("Authorization") != f"Bearer {outer.required_key}":
                    self._send(401, {})
                    return True
                if outer.down:
                    self.close_connection = True
                    try:
                        self.connection.shutdown(2)
                    except OSError:
                        pass
                    return True
                return False

            def do_GET(self):  # noqa: N802
                with outer.lock:
                    outer.calls.append(f"GET {self.path}")
                if self._down():
                    return
                if self.path == "/api/version":
                    self._send(200, {"version": outer.version})
                elif self.path == "/api/tags":
                    self._send(200, {"models": [{"name": t, "model": t} for t in outer.models]})
                elif self.path == "/api/ps":
                    self._send(200, {"models": [{"name": m["name"], "model": m["name"], "context_length": m.get("context_length"),
                                                 "details": {"family": m.get("family", "qwen2")}} for m in outer.loaded]})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                with outer.lock:
                    outer.calls.append(f"POST {self.path}")
                if self._down():
                    return
                if self.path != "/api/show":
                    self._send(404, {"error": "not found"})
                    return
                m = outer.models.get(body.get("model") or "")
                if m is None:
                    self._send(404, {"error": f"model '{body.get('model')}' not found"})
                    return
                out: dict[str, Any] = {"capabilities": ["completion"] + (["tools"] if m.get("tools") else []),
                                       "model_info": {"qwen2.context_length": m.get("max_context")}, "details": {"family": "qwen2"}}
                if m.get("remote"):
                    out["remote_host"] = "https://ollama.com:443"
                self._send(200, out)

            def log_message(self, *a: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
