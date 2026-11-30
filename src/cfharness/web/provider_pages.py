"""Thẻ "Model local" (Ollama) ở Cài đặt → Tài khoản AI — plan-local-models PR6. `/partials/provider` (htmx `load`).

- Đọc: RPC `provider.status` (HUMAN_ONLY): bật/tắt, endpoint, model, ngữ cảnh, sức khoẻ, cầu dao, số fallback hôm nay, "N run riêng tư đang chờ".
  Daemon không trả lời → thẻ báo, không lỗi trang.
- Ghi: qua `ACTIONS` (CSRF + khoá phiên WT-1, audit kênh web): `provider_test` (probe chỉ đọc), `provider_enable` / `provider_disable`
  (xác nhận), `provider_model` (đổi `runtime.ollama.model`), `provider_lan_off`, `provider_lan_on` = NỚI (prompt đi trên LAN dạng HTTP
  thường) → bước 2 BẮT BUỘC (`Action.step2`) và RPC chỉ nhận khi có `confirm_lan`.
- Chữ trong thẻ là metadata (tên model, lỗi kết nối đã cắt) — template autoescape, không `|safe`.

PR7 (provider_qualify.py): trang `/provider/qualify` — job đang chạy + bảng so sánh local vs cloud của các lần qualify gần nhất (RPC đọc
`provider.qualify_status|qualify_results`); ACTIONS `provider_qualify` ("Chạy qualify", xác nhận nêu chi phí cloud), `provider_qualify_cancel`,
`provider_route_resume` (bật lại tuyến bị rollback tự động tạm ngưng — xác nhận).
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from ..provider_qualify import CODE_VI, ROUTE_VI, ROUTES
from ..provider_rpc import CHECK_VI, LAN_CONFIRM_TEXT, VERDICT_VI
from ..providers import OLLAMA_KEY_SECRET, OLLAMA_TAG_RE, base_url_problem
from ..rpc import DaemonUnavailable, RpcError
from .app import render, rpc, session_of, ws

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
                                                                              "next": NEXT, "route_vi": ROUTE_VI, "code_vi": CODE_VI,
                                                                              "verdict_vi": VERDICT_VI})


QNEXT = "/provider/qualify"


async def qualify_page(request: Request) -> Response:
    ctx: dict[str, Any] = {}
    try:
        ctx["st"] = await rpc(request, "provider.qualify_status")
        ctx["results"] = (await rpc(request, "provider.qualify_results", {"limit": 10})).get("results") or []
        ctx["cfg"] = (await rpc(request, "provider.status")).get("config") or {}
    except (DaemonUnavailable, OSError):
        ctx = {"down": True}
    except RpcError as e:
        ctx = {"error": e.message}
    return await render(request, "provider_qualify.html", {**ctx, "nav": "settings_accounts", "route_vi": ROUTE_VI, "code_vi": CODE_VI,
                                                           "verdict_vi": VERDICT_VI, "check_vi": CHECK_VI, "next": QNEXT})


def _qualify_params(form: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    tag = str(form.get("model") or "").strip()
    if tag:
        if not OLLAMA_TAG_RE.match(tag):
            raise ValueError("tag model Ollama (chữ, số, . _ : / -), vd qwen2.5:14b")
        out["model"] = tag
    for k in ("runs", "json_samples"):
        v = str(form.get(k) or "").strip()
        if v:
            if not v.isdigit():
                raise ValueError(f"{k} phải là số nguyên")
            out[k] = int(v)
    agent = str(form.get("agent") or "").strip()
    if agent:
        out["agent"] = agent
    if form.get("no_golden") == "1":
        out["golden"] = False
    return out


def _qualify_confirm(f: Any) -> str:
    golden = f.get("no_golden") != "1"
    return ("Chạy qualify model local" + (f" '{str(f.get('model')).strip()}'" if str(f.get("model") or "").strip() else "") + "?\n"
            "Bước 1: probe chỉ đọc. Bước 2: các lượt JSON trên model local (miễn phí, chiếm Ollama dùng chung). "
            + ("Bước 3: golden task chạy trên model local VÀ trên Claude cloud để so sánh — run cloud TỐN TIỀN theo ngân sách eval."
               if golden else "Bỏ bước golden (không tốn tiền cloud).")
            + "\nKhông đổi cấu hình agent nào.")


def _route(form: Any) -> dict[str, Any]:
    r = str(form.get("route") or "").strip()
    if r != "*" and r not in ROUTES:
        raise ValueError("tuyến không hợp lệ")
    return {"route": r}


def _model(form: Any) -> dict[str, Any]:
    tag = str(form.get("model") or "").strip()
    if not tag or not OLLAMA_TAG_RE.match(tag):
        raise ValueError("tag model Ollama (chữ, số, . _ : / -), vd qwen2.5:14b")
    return {"key": "model", "value": tag}


def _endpoint(form: Any) -> dict[str, Any]:
    url = str(form.get("base_url") or "").strip()
    if base_url_problem(url):
        raise ValueError("Endpoint cần là URL HTTP(S) dùng IP loopback hoặc IP LAN, không chứa thông tin đăng nhập.")
    return {"key": "base_url", "value": url}


def _api_key(form: Any) -> dict[str, Any]:
    key = str(form.get("api_key") or "")
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("Khoá API cần là chuỗi ASCII không chứa khoảng trắng.")
    return {"name": OLLAMA_KEY_SECRET, "value": key}


async def _save_key(request: Request, params: dict[str, Any]) -> Any:
    await rpc(request, "secret.set", params, audit=True)
    return await rpc(request, "provider.set", {"key": "require_api_key", "value": True}, audit=True)


def register_actions(actions: dict[str, Any], Action: Any, _req: Any) -> None:
    actions["provider_qualify"] = Action("provider.qualify", _qualify_params,
                                         lambda r, f: f"Đã bắt đầu qualify {(r or {}).get('model')} — trang này cập nhật tiến độ",
                                         confirm=_qualify_confirm, goto=lambda r, f: QNEXT)
    actions["provider_qualify_cancel"] = Action("provider.qualify_cancel", lambda f: {}, "Đã huỷ qualify",
                                                confirm="Huỷ job qualify đang chạy? Kết quả đo dở được lưu là 'chưa đủ'.", goto=lambda r, f: QNEXT)
    actions["provider_route_resume"] = Action(
        "provider.route_resume", _route, lambda r, f: "Đã bật lại: " + (", ".join((r or {}).get("resumed") or []) or "không có tuyến nào"),
        confirm=lambda f: (f"Bật lại model local cho {ROUTE_VI.get(str(f.get('route')), 'mọi tuyến đang tạm ngưng')}?\n"
                           "Hub tạm ngưng tuyến này vì số liệu thật tụt dưới ngưỡng (§4.6). Bật lại = việc lại chạy trên model local; "
                           "luật chỉ xét số liệu sau lúc bật lại."), goto=lambda r, f: NEXT)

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
    actions["provider_endpoint"] = Action(
        "provider.set", _endpoint, "Đã lưu endpoint model local",
        confirm=lambda f: f"Chuyển endpoint sang {f.get('base_url')}? Hub sẽ gửi yêu cầu và khoá API đang dùng tới địa chỉ này.",
        goto=lambda r, f: NEXT)
    actions["provider_key_save"] = Action("secret.set", _api_key, "Đã lưu khoá API và bật xác thực cho model local",
                                          call=_save_key, secret_fields=("api_key",), goto=lambda r, f: NEXT)
    actions["provider_key_off"] = Action("provider.set", lambda f: {"key": "require_api_key", "value": False},
                                         "Đã tắt xác thực bằng khoá API", goto=lambda r, f: NEXT)
    actions["provider_key_on"] = Action("provider.set", lambda f: {"key": "require_api_key", "value": True},
                                        "Đã bật xác thực bằng khoá API", goto=lambda r, f: NEXT)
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
        step2=LAN_CONFIRM_TEXT + "\nSau khi bật, nhập IP LAN vào ô Endpoint trên thẻ Model local.",
        danger=True, goto=lambda r, f: NEXT)


def routes() -> list[Any]:
    return [Route("/partials/provider", partial_provider), Route("/provider/qualify", qualify_page)]


__all__ = ["register_actions", "routes", "partial_provider"]
