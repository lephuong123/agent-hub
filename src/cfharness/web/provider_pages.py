"""Thẻ "Model local" (Ollama) ở Cài đặt → Tài khoản AI — plan-local-models PR6. `/partials/provider` (htmx `load`).

- Đọc: RPC `provider.status` (HUMAN_ONLY): bật/tắt, endpoint, model, ngữ cảnh, sức khoẻ, cầu dao, số fallback hôm nay, "N run riêng tư đang chờ".
  Daemon không trả lời → thẻ báo, không lỗi trang.
- Ghi: qua `ACTIONS` (CSRF + khoá phiên WT-1, audit kênh web): `provider_test` (probe chỉ đọc), `provider_enable` / `provider_disable`
  (xác nhận), `provider_model` (đổi `runtime.ollama.model`), `provider_lan_off`, `provider_lan_on` = NỚI (prompt đi trên LAN dạng HTTP
  thường) → bước 2 BẮT BUỘC (`Action.step2`) và RPC chỉ nhận khi có `confirm_lan`.
- Chữ trong thẻ là metadata (tên model, lỗi kết nối đã cắt) — template autoescape, không `|safe`.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from ..provider_rpc import LAN_CONFIRM_TEXT
from ..providers import OLLAMA_TAG_RE
from ..rpc import DaemonUnavailable, RpcError
from .app import rpc, session_of, ws

BREAKER_VI = {"closed": ("đóng", "ok"), "open": ("MỞ — tạm dùng cloud", "danger"), "half_open": ("nửa mở — đang thử lại", "warn")}
NEXT = "/settings/accounts#local-model"


async def partial_provider(request: Request) -> Response:
    ctx: dict[str, Any]
    try:
        ctx = {"s": await rpc(request, "provider.status")}
    except (DaemonUnavailable, OSError):
        ctx = {"down": True}
    except RpcError as e:
        ctx = {"error": e.message}
    sess = session_of(request)
    return ws(request).templates.TemplateResponse(request, "_provider.html", {**ctx, "csrf": sess.csrf if sess else "", "breaker_vi": BREAKER_VI,
                                                                              "next": NEXT})


def _model(form: Any) -> dict[str, Any]:
    tag = str(form.get("model") or "").strip()
    if not tag or not OLLAMA_TAG_RE.match(tag):
        raise ValueError("tag model Ollama (chữ, số, . _ : / -), vd qwen2.5:14b")
    return {"key": "model", "value": tag}


def register_actions(actions: dict[str, Any], Action: Any, _req: Any) -> None:
    def _test_ok(r: Any, f: Any) -> str:
        r = r or {}
        if r.get("skipped"):
            return f"Bỏ qua kiểm tra: {r['skipped']}"
        if r.get("ok"):
            return f"Model local dùng được — Ollama {(r.get('health') or {}).get('version') or '?'}, model {r.get('model')}"
        why = (r.get("problem") or {}).get("reason") or (r.get("health") or {}).get("error") or "model không có trên Ollama"
        return f"Model local CHƯA dùng được: {why}"

    actions["provider_test"] = Action("provider.test", lambda f: {}, _test_ok, goto=lambda r, f: NEXT)
    actions["provider_enable"] = Action(
        "provider.enable", lambda f: {}, "Đã bật model local",
        confirm="Bật model local (Ollama)?\nAgent đặt provider ollama sẽ chạy trên máy này; việc nặng có thể chậm hơn cloud nhiều lần. "
                "Hub chỉ đọc trạng thái Ollama (không tải model mới).", goto=lambda r, f: NEXT)
    actions["provider_disable"] = Action(
        "provider.disable", lambda f: {}, "Đã tắt model local",
        confirm="Tắt model local?\nRun mới của agent provider ollama sẽ bị từ chối; run riêng tư (local_only) không bao giờ chuyển sang cloud.",
        goto=lambda r, f: NEXT)
    actions["provider_model"] = Action(
        "provider.set", _model, lambda r, f: f"Đã đặt model local: {(r or {}).get('value')}",
        confirm=lambda f: f"Đổi model local thành '{str(f.get('model') or '').strip()}'?\nMáy chung: chỉ dùng model ĐÃ có trong `ollama list` "
                          "(không tải model mới) — model khác người dùng khác làm Ollama nạp lại liên tục.", goto=lambda r, f: NEXT)
    actions["provider_lan_off"] = Action("provider.set", lambda f: {"key": "allow_lan", "value": False}, "Đã tắt endpoint LAN",
                                         confirm="Tắt endpoint LAN? base_url phải là loopback (127.0.0.1) để run local chạy tiếp.",
                                         goto=lambda r, f: NEXT)
    actions["provider_lan_on"] = Action(
        "provider.set", lambda f: {"key": "allow_lan", "value": True, "confirm_lan": True}, "Đã cho phép endpoint LAN",
        confirm="Cho phép model local ở máy khác trong mạng LAN (runtime.ollama.allow_lan)?",
        step2=LAN_CONFIRM_TEXT + "\nĐặt base_url (IP LAN) bằng `cfharness provider set base_url http://<IP>:11434` sau khi bật.",
        danger=True, goto=lambda r, f: NEXT)


def routes() -> list[Any]:
    return [Route("/partials/provider", partial_provider)]


__all__ = ["register_actions", "routes", "partial_provider"]
