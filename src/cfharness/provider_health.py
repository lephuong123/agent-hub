"""Sức khoẻ provider model local (`hub.providers`) — plan-local-models §3.6, PR2 "vận hành".

Probe HTTP CHỈ ĐỌC tới Ollama (`runtime.ollama.base_url`, IP literal đã kiểm ở providers.py): `/api/version` (sống), `/api/tags` (model
có), `/api/show` (`capabilities` có `tools`; ngữ cảnh tối đa của model; `remote_host` có = model cloud của ollama.com → từ chối),
`/api/ps` (model ĐANG nạp + ngữ cảnh THỰC của nó). Đây là ngoại lệ CÓ CHỦ ĐÍCH với "không gọi API model trực tiếp": không bao giờ gọi
`/api/generate|chat|create|pull|delete|copy` hay `/v1/messages` — chỉ đọc trạng thái; việc của model luôn đi qua `claude` CLI.

Probe chạy trong THREAD (urllib, không proxy, trần cỡ phản hồi, hạn giờ ngắn) — không bao giờ chặn event loop. Vòng nền theo
`runtime.ollama.probe_interval_s` (chỉ khi `runtime.ollama.enabled`), probe theo nhu cầu trước run ollama khi kết quả đã cũ
(`ensure_fresh`). Kết quả ở `hub_state providers.health` + RAM; event `provider.down|up|context_truncated`.

Máy chung (chủ repo 2026-11-29): Ollama dùng chung cả máy, MỘT model đã nạp (`qwen2.5:14b`); xếp hàng trong Ollama sau hub khác là bình
thường. `external_busy` CHỈ khi `/api/ps` có model KHÁC đang nạp và model của ta KHÔNG nạp (cùng tên = của ta, dù hub nào nạp) — bỏ qua
model embedding (nhỏ, không đẩy model làm việc ra). Ngữ cảnh: `/v1/messages` không gửi được `num_ctx` → model nạp với
`OLLAMA_CONTEXT_LENGTH` của server; request khác ngữ cảnh làm Ollama NẠP LẠI model → người vận hành đặt `OLLAMA_CONTEXT_LENGTH` khớp người dùng
khác (vd 16384) và hub so `min_context` (theo model: `min_context_by_model`) với ngữ cảnh THỰC trong `/api/ps`.

Env `CFHARNESS_PROVIDER_PROBE=off` tắt hẳn probe (bộ test chung đặt — test không bao giờ chạm Ollama thật; `tests/test_provider_ops.py`
bật lại với server giả `tests/fake_ollama.py`). Tắt → health "unknown" → không chặn run (fail-open có chủ đích: lỗi thật vẫn ra
`fail_code` từ adapter).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import urllib.error
import urllib.request
from typing import TYPE_CHECKING, Any

from .events import make_event
from .providers import (
    FAIL_CONTEXT_TOO_SMALL,
    FAIL_MODEL_NOT_FOUND,
    FAIL_MODEL_UNSUPPORTED,
    FAIL_PROVIDER_UNAVAILABLE,
    OLLAMA_TAG_RE,
    min_context_for,
    normalize_tag,
    ollama_cfg,
)
from .store import now_iso

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger(__name__)

STATE_KEY = "providers.health"
PROBE_TIMEOUT_S = 4.0
MAX_BODY = 2 * 1024 * 1024
MAX_TAGS = 6  # số model theo dõi tối đa (model mặc định + model riêng của agent đã dùng gần đây)
EMBED_FAMILIES = ("bert", "nomic-bert", "xlm-roberta")
CONTEXT_HINT = ("Ollama cắt prompt khi vượt ngữ cảnh đang nạp (giữ ~một nửa) — trả lời sẽ vô nghĩa. Người vận hành: đặt "
                "OLLAMA_CONTEXT_LENGTH trên server khớp mọi người dùng (vd 16384) và `runtime.ollama.min_context_by_model`; giảm "
                "`runtime.ollama.tools`, rút gọn SOUL/skill của agent, hoặc chạy việc này trên cloud.")


def probe_disabled() -> bool:
    return os.environ.get("CFHARNESS_PROVIDER_PROBE", "").strip().lower() in ("off", "0", "false", "no")


# ---------------------------------------------------------------------------- probe đồng bộ (chạy trong thread)
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http(base: str, path: str, body: dict[str, Any] | None = None, timeout: float = PROBE_TIMEOUT_S,
          token: str | None = None) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method="POST" if data is not None else "GET",
                                 headers={"Content-Type": "application/json"} if data is not None else {})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())  # loopback/LAN: không bao giờ qua proxy
    with opener.open(req, timeout=timeout) as r:
        raw = r.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise ValueError("phản hồi quá lớn")
    return json.loads(raw.decode("utf-8", "replace") or "null")


def _max_context(show: dict[str, Any]) -> int | None:
    mi = show.get("model_info") if isinstance(show.get("model_info"), dict) else {}
    for k, v in mi.items():
        if str(k).endswith(".context_length") and isinstance(v, int) and not isinstance(v, bool):
            return int(v)
    return None


def _is_embed(m: dict[str, Any]) -> bool:
    d = m.get("details") if isinstance(m.get("details"), dict) else {}
    fam = str(d.get("family") or "").lower()
    return fam in EMBED_FAMILIES or "embed" in str(m.get("name") or "").lower()


def probe_sync(base_url: str, tags: list[str], timeout: float = PROBE_TIMEOUT_S, *,
               token: str | None = None) -> dict[str, Any]:
    """Một lượt probe chỉ đọc. Trả `{status up|down, error?, version, loaded[{name, context_length, embed}], models{tag: {...}}}`."""
    out: dict[str, Any] = {"status": "down", "base_url": base_url, "checked_at": now_iso(), "loaded": [], "models": {}}
    def safe_text(value: Any) -> str:
        text = str(value or "")
        return text.replace(token, "***") if token else text

    try:
        ver = _http(base_url, "/api/version", timeout=timeout, token=token)
        out["version"] = safe_text(ver.get("version"))[:40] if isinstance(ver, dict) else ""
        tag_list = _http(base_url, "/api/tags", timeout=timeout, token=token)
        names = set()
        available = set()
        for m in (tag_list or {}).get("models") or [] if isinstance(tag_list, dict) else []:
            if isinstance(m, dict):
                for k in ("name", "model"):
                    if isinstance(m.get(k), str):
                        names.add(normalize_tag(m[k]))
                tag = m.get("name") or m.get("model")
                if isinstance(tag, str) and OLLAMA_TAG_RE.fullmatch(tag) and safe_text(tag) == tag:
                    available.add(tag)
        out["available_models"] = sorted(available)
        ps = _http(base_url, "/api/ps", timeout=timeout, token=token)
        for m in ((ps or {}).get("models") or [])[:20] if isinstance(ps, dict) else []:
            if not isinstance(m, dict):
                continue
            ctx = m.get("context_length")
            out["loaded"].append({"name": normalize_tag(safe_text(m.get("name") or m.get("model")))[:128],
                                  "context_length": int(ctx) if isinstance(ctx, int) and not isinstance(ctx, bool) else None,
                                  "embed": _is_embed(m)})
        for tag in tags:
            nt = normalize_tag(tag)
            info: dict[str, Any] = {"present": nt in names}
            if info["present"]:
                try:
                    show = _http(base_url, "/api/show", {"model": tag}, timeout=timeout, token=token)
                except (urllib.error.URLError, OSError, ValueError) as e:
                    info["show_error"] = type(e).__name__
                    show = None
                if isinstance(show, dict):
                    caps = show.get("capabilities")
                    info["tools"] = "tools" in caps if isinstance(caps, list) else None
                    info["remote"] = bool(show.get("remote_host") or show.get("remote_model"))
                    info["max_context"] = _max_context(show)
            out["models"][tag] = info
        out["status"] = "up"
    except urllib.error.HTTPError as e:
        out["error"] = f"HTTP {e.code}"
    except (urllib.error.URLError, OSError, ValueError, TypeError) as e:
        out["error"] = safe_text(f"{type(e).__name__}: {getattr(e, 'reason', '') or e}")[:200]
    return out


def probe_configured(oc: dict[str, Any], tags: list[str], secrets: Any) -> dict[str, Any]:
    """Kiểm endpoint và đọc khoá ngay trước lượt probe."""
    from .errors import HubError
    from .providers import base_url_problem, ollama_api_key

    base = str(oc.get("base_url") or "")
    problem = base_url_problem(base, allow_lan=bool(oc.get("allow_lan")))
    token = None
    if not problem and oc.get("require_api_key"):
        try:
            token = ollama_api_key(secrets)
        except (HubError, OSError, UnicodeError):
            problem = "không đọc được OLLAMA_API_KEY — kiểm tra cfharness secret set OLLAMA_API_KEY"
    if problem:
        return {"status": "down", "error": problem, "checked_at": now_iso(), "base_url": base, "models": {}, "loaded": []}
    return probe_sync(base, tags, token=token)


# ---------------------------------------------------------------------------- dịch vụ
class ProviderHealth:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        st = hub.store.state_get(STATE_KEY) or {}
        self.data: dict[str, Any] = st.get("ollama") if isinstance(st, dict) and isinstance(st.get("ollama"), dict) else {}
        self.checked_mono: float | None = None  # lúc probe gần nhất (đồng hồ đơn điệu; không bền — sau restart coi như cũ)
        self._tags: dict[str, float] = {}
        self._task: asyncio.Task | None = None
        self._lock: asyncio.Lock | None = None
        self._last_sig: tuple[Any, ...] | None = None

    # -- cấu hình
    def cfg(self) -> dict[str, Any]:
        return ollama_cfg(self.hub.config)

    def enabled(self) -> bool:
        return bool(self.cfg().get("enabled")) and not probe_disabled()

    def interval(self) -> float:
        try:
            return max(5.0, float(self.cfg().get("probe_interval_s") or 60))
        except (TypeError, ValueError):
            return 60.0

    def default_model(self) -> str:
        return str(self.cfg().get("model") or "")

    def fresh(self, max_age_s: float | None = None) -> bool:
        age = self.interval() * 2 if max_age_s is None else max_age_s
        return self.checked_mono is not None and time.monotonic() - self.checked_mono <= age

    # -- probe
    def _want_tags(self, extra: str | None = None) -> list[str]:
        now = time.monotonic()
        if extra:
            self._tags[extra] = now
        for t, at in list(self._tags.items()):
            if now - at > 3600:
                self._tags.pop(t, None)
        tags = [self.default_model()] if self.default_model() else []
        tags += [t for t, _ in sorted(self._tags.items(), key=lambda x: -x[1]) if t not in tags]
        return tags[:MAX_TAGS]

    async def probe(self, model: str | None = None) -> dict[str, Any]:
        """Một lượt probe (thread) → cập nhật trạng thái + event chuyển trạng thái. Đồng thời chỉ một lượt (lượt sau chờ rồi dùng kết quả)."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        started = time.monotonic()
        async with self._lock:
            if self.checked_mono is not None and self.checked_mono >= started and (model is None or model in self.data.get("models", {})):
                return self.data  # lượt khác vừa probe xong trong lúc chờ
            res = await asyncio.to_thread(probe_configured, self.cfg(), self._want_tags(model), self.hub.secrets)
            self._apply(res)
            return self.data

    async def ensure_fresh(self, model: str | None = None, max_age_s: float | None = None) -> dict[str, Any]:
        """Probe khi kết quả đã cũ (mặc định > một chu kỳ) hoặc chưa biết `model` — gọi trước run ollama (run đầu sau lúc rảnh)."""
        if not self.enabled():
            return self.data
        if not self.fresh(self.interval() if max_age_s is None else max_age_s) or (model and model not in (self.data.get("models") or {})):
            try:
                await self.probe(model)
            except Exception:  # fail-closed: lỗi probe bất ngờ → coi như chưa biết (adapter vẫn ra fail_code nếu Ollama chết thật)
                log.warning("probe Ollama lỗi bất ngờ", exc_info=True)
        return self.data

    def mark_down(self, reason: str) -> None:
        """PR3: run vừa báo `provider_unavailable` → coi Ollama down NGAY (không chờ lượt probe sau). Lượt probe kế tiếp sửa lại nếu sai."""
        self._apply({**{k: v for k, v in self.data.items() if k not in ("status", "error", "checked_at")}, "status": "down",
                     "error": reason[:200], "checked_at": now_iso(), "base_url": self.data.get("base_url") or self.cfg().get("base_url")})

    def down_since(self) -> str | None:
        """Lúc Ollama chuyển sang down (ISO) khi hiện đang down; None = không down / chưa biết."""
        return self.data.get("down_since") if self.data.get("status") == "down" else None

    def _apply(self, res: dict[str, Any]) -> None:
        prev = self.data.get("status")
        keep = {k: self.data[k] for k in ("truncated",) if k in self.data}
        if res.get("status") == "down":
            keep["down_since"] = self.data.get("down_since") if prev == "down" and self.data.get("down_since") else now_iso()
        self.data = {**res, **keep}
        self.checked_mono = time.monotonic()
        status = res.get("status")
        if status == "down" and prev != "down":
            self.hub.publish(make_event("provider.down", None, {"provider": "ollama", "error": res.get("error"), "base_url": res.get("base_url")},
                                        source="hub"))
        elif status == "up" and prev == "down":
            self.hub.publish(make_event("provider.up", None, {"provider": "ollama", "version": res.get("version")}, source="hub"))
        sig = (status, self.external_busy(None), tuple(sorted((t, json.dumps(m, sort_keys=True)) for t, m in (res.get("models") or {}).items())),
               tuple((m.get("name"), m.get("context_length")) for m in res.get("loaded") or []))
        if sig != self._last_sig:
            self._last_sig = sig
            self._persist()
            self._wake()

    def _persist(self) -> None:
        try:
            self.hub.store.state_set(STATE_KEY, {"ollama": self.data})
        except Exception:  # best-effort: trạng thái RAM vẫn đúng, lần sau ghi lại
            log.debug("không ghi được providers.health", exc_info=True)

    def _wake(self) -> None:
        """Trạng thái đổi (lên/xuống, model khác thôi nạp) → hàng đợi run + dispatcher xét lại ngay."""
        try:
            self.hub.runs.tick()
            self.hub.dispatcher.kick()
        except Exception:  # best-effort: vòng tick định kỳ của dispatcher sẽ xét lại
            log.debug("không đánh thức được hàng đợi sau đổi trạng thái provider", exc_info=True)

    # -- đọc (đồng bộ, từ RAM)
    def loaded_context(self, model: str | None) -> int | None:
        nt = normalize_tag(model or self.default_model())
        for m in self.data.get("loaded") or []:
            if m.get("name") == nt:
                return m.get("context_length")
        return None

    def external_busy(self, model: str | None) -> bool:
        """Model KHÁC (không embedding) đang nạp và model của ta không nạp — chỉ khi kết quả còn mới."""
        if self.data.get("status") != "up" or not self.fresh():
            return False
        nt = normalize_tag(model or self.default_model())
        loaded = [m for m in self.data.get("loaded") or [] if not m.get("embed")]
        return bool(loaded) and all(m.get("name") != nt for m in loaded)

    def problem(self, model: str | None, *, require_fresh: bool = True, force: bool = False) -> tuple[str, str] | None:
        """(fail_code, lý do tiếng Việt) khi run ollama với `model` CHẮC CHẮN không chạy được theo kết quả probe; None = được/chưa biết.
        `force` = đánh giá cả khi provider chưa bật / probe tắt (PR6 `provider.test` — người bấm "Kiểm tra" trước khi bật)."""
        if (not force and not self.enabled()) or not self.data or (require_fresh and not self.fresh()):
            return None
        tag = model or self.default_model()
        base = self.data.get("base_url") or self.cfg().get("base_url")
        if self.data.get("status") == "down":
            return (FAIL_PROVIDER_UNAVAILABLE, f"Ollama ({base}) không phản hồi: {self.data.get('error') or 'không kết nối được'} — "
                                               "người vận hành kiểm `ollama serve`/launchd, hoặc chạy việc này trên cloud.")
        info = (self.data.get("models") or {}).get(tag)
        if info is None:
            return None
        if not info.get("present"):
            return (FAIL_MODEL_NOT_FOUND, f"Ollama không có model '{tag}' — máy chung dùng model đã nạp sẵn (`ollama list`); đặt "
                                          "`runtime.ollama.model` / model của agent đúng tag đó (không tải model mới).")
        if info.get("remote"):
            return (FAIL_MODEL_UNSUPPORTED, f"model '{tag}' là model cloud của ollama.com (remote_host) — nội dung sẽ rời máy; hub từ chối.")
        if info.get("tools") is False:
            return (FAIL_MODEL_UNSUPPORTED, f"model '{tag}' không hỗ trợ tool (capabilities thiếu 'tools') — agent không làm việc được.")
        need = min_context_for(self.hub.config, tag)
        mx = info.get("max_context")
        if isinstance(mx, int) and mx < need:
            return (FAIL_CONTEXT_TOO_SMALL, f"model '{tag}' chỉ có ngữ cảnh tối đa {mx} token < tối thiểu {need} "
                                            "(`runtime.ollama.min_context` / `min_context_by_model`).")
        loaded = self.loaded_context(tag)
        if isinstance(loaded, int) and loaded < need:
            return (FAIL_CONTEXT_TOO_SMALL, f"model '{tag}' đang nạp với ngữ cảnh {loaded} token < tối thiểu {need} — prompt của agent sẽ bị "
                                            "Ollama cắt im lặng. Đặt OLLAMA_CONTEXT_LENGTH trên server khớp mọi người dùng (vd 16384) rồi "
                                            f"`cfharness config set runtime.ollama.min_context_by_model '{{\"{tag}\": {loaded}}}'` nếu ngữ "
                                            "cảnh đó đủ cho bộ tool gọn (`runtime.ollama.tools`).")
        return None

    def summary(self) -> dict[str, Any]:
        """Bản tóm tắt cho RPC/doctor (chỉ metadata)."""
        d = dict(self.data)
        d["enabled"] = bool(self.cfg().get("enabled"))
        d["fresh"] = self.fresh()
        return d

    # -- phát hiện cắt prompt
    def truncated(self, inputs: list[int], ctx: int | None) -> int | None:
        """Lượt gọi có input ≈ ctx/2 (Ollama cắt prompt quá ngữ cảnh còn ~một nửa — spike §9 #1: 10.596 → 2.050 ở ctx 4096)."""
        if not isinstance(ctx, int) or ctx < 1024:
            return None
        half, tol = ctx / 2, max(64, ctx * 0.03)
        for n in inputs:
            if isinstance(n, int) and abs(n - half) <= tol:
                return n
        return None

    async def check_truncation(self, run_id: str, agent_id: str | None, model: str | None, inputs: list[int]) -> bool:
        """Sau run ollama: ngữ cảnh THỰC (`/api/ps`, probe lại nếu chưa biết) so với input token từng lượt → event
        `provider.context_truncated` + đánh dấu health. Chỉ cảnh báo (không đổi kết quả run)."""
        if not inputs or not self.enabled():
            return False
        ctx = self.loaded_context(model)
        if ctx is None:
            try:
                await self.probe(model)
            except Exception:  # best-effort: không biết ngữ cảnh → không kết luận
                log.debug("probe sau run lỗi", exc_info=True)
            ctx = self.loaded_context(model)
        hit = self.truncated(inputs, ctx)
        if hit is None:
            return False
        mark = {"at": now_iso(), "run_id": run_id, "model": model, "input_tokens": hit, "context": ctx}
        self.data["truncated"] = mark
        self._persist()
        self.hub.publish(make_event("provider.context_truncated", agent_id,
                                    {"provider": "ollama", "model": model, "input_tokens": hit, "context": ctx, "hint": CONTEXT_HINT},
                                    run_id=run_id, source="hub"))
        return True

    # -- vòng nền
    def start(self) -> None:
        if self._task is not None:
            return
        try:
            self._task = asyncio.get_running_loop().create_task(self._loop(), name="provider-health")
        except RuntimeError:
            self._task = None

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                if self.enabled():
                    await self.probe()
                    if self.hub.runs.queue_wait:  # run chờ external_busy có hạn chờ — xét lại mỗi chu kỳ dù trạng thái không đổi
                        self._wake()
            except asyncio.CancelledError:
                raise
            except Exception:  # best-effort: vòng nền không bao giờ chết vì một lượt probe
                log.warning("vòng probe Ollama lỗi", exc_info=True)
            await asyncio.sleep(self.interval())


def attach(hub: "Hub") -> None:
    hub.providers = ProviderHealth(hub)  # type: ignore[attr-defined]


__all__ = ["ProviderHealth", "attach", "probe_sync", "probe_disabled", "STATE_KEY", "CONTEXT_HINT"]
