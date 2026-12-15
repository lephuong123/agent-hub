"""Provider của model cho run `claude` (plan-local-models §3.1–3.3, PR1 "lõi").

Hub vẫn chỉ chạy `claude` CLI; provider chỉ đổi ENV của tiến trình con:
- `cloud` (mặc định): như cũ — token OAuth của hub (`CLAUDE_CODE_OAUTH_TOKEN`) / phiên `claude /login`.
- `ollama`: `ANTHROPIC_BASE_URL` trỏ Ollama (`/v1/messages`), `ANTHROPIC_AUTH_TOKEN` BẮT BUỘC (spike: thiếu biến này CLI gửi
  token OAuth — kể cả token claude.ai trong Keychain — tới base URL lạ), gỡ OAuth + `CLAUDE_CONFIG_DIR`, tắt lưu lượng phụ của CLI.

Thứ tự giải provider của run: `run_opts.provider` (người) → agent `provider` → `runtime.default_provider`. Session đã có → provider GHIM
theo `sessions.provider` (NULL = cloud) — chỉ một chỗ: `RunManager.submit` (`resolve_for_submit`). `local_only` (bản tối thiểu, PR5 làm
đủ): không bao giờ cloud.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .errors import Blocked, HubError

PROVIDERS = ("cloud", "ollama")
AI_LABELS = {"claude": "Claude", "codex": "ChatGPT (Codex)", "grok": "Grok", "gemini": "Gemini", "ollama": "Ollama (AI local)"}


def agent_ai(agent: dict[str, Any], *, inherited: str = "default") -> str:
    """Lựa chọn AI hiển thị cho cấu hình đã lưu, kể cả agent kế thừa provider của hub."""
    runtime = agent.get("runtime") or "claude"
    if runtime != "claude":
        return runtime
    provider = agent.get("provider")
    if not provider:
        return inherited
    return "ollama" if provider == "ollama" else "claude"


def ai_fields(ai: str) -> dict[str, Any]:
    """Đổi lựa chọn của người thành runtime và provider cho lượt chạy mới."""
    if ai == "default":
        return {"runtime": "claude", "provider": None}
    if ai not in AI_LABELS:
        raise ValueError(f"AI không hợp lệ: {ai}")
    if ai in ("claude", "ollama"):
        return {"runtime": "claude", "provider": "cloud" if ai == "claude" else "ollama"}
    return {"runtime": ai, "provider": None}


DATA_POLICIES = ("local_only",)
LOCAL_ONLY = "local_only"
OLLAMA_PREFIX = "ollama/"
# tag model Ollama an toàn (không khoảng trắng/ký tự shell): `qwen3.5:9b`, `cc-qwen35`, `hf.co/x/y:Q4_K_M`
OLLAMA_TAG_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
# token cố định cho Ollama (không xác thực) — CÓ MẶT là điều kiện spawn (spike #7)
OLLAMA_AUTH_TOKEN = "ollama"
OLLAMA_KEY_SECRET = "OLLAMA_API_KEY"
OLLAMA_KEY_REF = "${OLLAMA_API_KEY}"


def ollama_api_key(secrets: Any) -> str:
    """Đọc khoá ngay trước khi dùng, chỉ nhận giá trị hợp lệ cho header Bearer."""
    value = secrets.get(OLLAMA_KEY_SECRET) if secrets is not None else None
    if not value or not re.fullmatch(r"[!-~]+", value):
        raise HubError("thiếu hoặc sai định dạng OLLAMA_API_KEY — đặt lại bằng cfharness secret set OLLAMA_API_KEY")
    return value


DEFAULT_OLLAMA_PORT = 11434
# alias Claude trong model của agent/run không có nghĩa với Ollama → dùng `runtime.ollama.model`
_CLAUDE_ALIASES = ("opus", "sonnet", "haiku", "fable", "default")

OLLAMA_KEYS: dict[str, Any] = {
    "enabled": bool, "base_url": str, "allow_lan": bool, "require_api_key": bool, "model": str, "small_model": (str, type(None)), "max_concurrent": int,
    "min_context": int, "timeout_ms": int, "max_retries": int, "keep_alive": (str, type(None)), "fallback": bool,
    "fallback_usd_per_day": (int, float, type(None)), "busy_overflow_s": (int, float),
    # PR3 (fallback, provider_fallback.py): chờ Ollama tối đa trước khi bàn giao run đã có tác dụng phụ sang cloud; model cloud dự phòng
    "fallback_after_s": (int, float), "fallback_model": (str, type(None)),
    # PR2 (vận hành, provider_health.py): ngữ cảnh tối thiểu theo model, bộ tool gọn, chu kỳ probe, chờ tối đa khi model KHÁC đang nạp
    "min_context_by_model": dict, "tools": (list, type(None)), "probe_interval_s": (int, float), "external_busy_max_wait_s": (int, float),
    # PR4 (việc nền, provider_routing.py): chế độ theo loại việc, giờ cao điểm, đảo chiều khi cloud bị khoá hạn mức, hàng đợi P2
    "jobs": dict, "peak_hours": list, "quota_invert": bool, "quota_invert_agents": list, "p2_max_wait_s": (int, float),
    "p2_max_runtime_s": (int, float),
    # PR7 (provider_qualify.py): ngưỡng qualify + rollback tự động (object lồng — kiểm ở `provider_qualify.qualify_problem`)
    "qualify": dict,
}
# lý do run ollama không chạy được (`runs.fail_code`; adapter tính provider_unavailable|model_not_found từ stream, health tính cả 4)
FAIL_PROVIDER_UNAVAILABLE = "provider_unavailable"
FAIL_MODEL_NOT_FOUND = "model_not_found"
FAIL_CONTEXT_TOO_SMALL = "context_too_small"
FAIL_MODEL_UNSUPPORTED = "model_unsupported"  # model không có capability `tools`, hoặc model cloud (`remote_host`) của ollama.com
_TOOL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


# ---------------------------------------------------------------------------- base_url
def base_url_problem(url: Any, *, allow_lan: bool | None = None) -> str | None:
    """Lý do từ chối `runtime.ollama.base_url` (None = hợp lệ). Chỉ http(s) + host là IP LITERAL (không hostname — chống DNS
    rebinding); loopback luôn được; RFC1918/ULA chỉ khi `allow_lan` (None = chưa biết → chỉ kiểm phần còn lại); từ chối IP public,
    link-local, unspecified, multicast."""
    if not isinstance(url, str) or not url.strip():
        return "runtime.ollama.base_url phải là URL http(s)"
    try:
        u = urlsplit(url.strip())
        port = u.port
    except ValueError:
        return "runtime.ollama.base_url không phân tích được"
    if u.scheme not in ("http", "https"):
        return "runtime.ollama.base_url chỉ nhận http:// hoặc https://"
    if u.username or u.password or u.query or u.fragment:
        return "runtime.ollama.base_url không được chứa thông tin đăng nhập, query hay fragment"
    host = u.hostname or ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return (f"runtime.ollama.base_url phải dùng địa chỉ IP (vd http://127.0.0.1:11434), không dùng tên máy '{host}' "
                "(tên máy có thể bị đổi hướng DNS sang máy khác)")
    if port is not None and not 1 <= port <= 65535:
        return "runtime.ollama.base_url: cổng không hợp lệ"
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped  # type: ignore[assignment]
    if ip.is_loopback:
        return None
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return f"runtime.ollama.base_url: địa chỉ {ip} không dùng được (link-local/không xác định/multicast)"
    if ip.is_private:
        if allow_lan is False:
            return (f"runtime.ollama.base_url: {ip} là địa chỉ LAN — cần bật `runtime.ollama.allow_lan` "
                    "(prompt đi trên mạng LAN dạng HTTP thường)")
        return None
    return f"runtime.ollama.base_url: {ip} là địa chỉ public — chỉ nhận loopback hoặc LAN (RFC1918, khi bật allow_lan)"


def endpoint_of(url: str) -> tuple[str, int] | None:
    """(host, port) của base_url (cổng mặc định 11434 khi không ghi) — cho classifier `model_endpoint`."""
    try:
        u = urlsplit(url)
        host = u.hostname
        port = u.port or DEFAULT_OLLAMA_PORT
    except ValueError:
        return None
    return (host, port) if host else None


# ---------------------------------------------------------------------------- cấu hình
def ollama_cfg(config: Any) -> dict[str, Any]:
    """Nhánh `runtime.ollama` (đã gộp DEFAULTS). `config` = HubConfig hoặc dict cấu hình đầy đủ."""
    try:
        v = config.get("runtime.ollama") if hasattr(config, "explicit") else ((config.get("runtime") or {}).get("ollama"))
    except KeyError:
        v = None
    return dict(v or {})


def default_provider(config: Any) -> str:
    try:
        v = config.get("runtime.default_provider") if hasattr(config, "explicit") else (config.get("runtime") or {}).get("default_provider")
    except KeyError:
        v = None
    return v if v in PROVIDERS else "cloud"


def model_endpoints(config: Any) -> tuple[tuple[str, int], ...]:
    """Endpoint model mà agent không được gọi thẳng: loopback:11434 luôn (classifier tự kiểm) + base_url đã cấu hình."""
    ep = endpoint_of(str(ollama_cfg(config).get("base_url") or ""))
    return (ep,) if ep else ()


def _tag_problem(key: str, v: Any, *, nullable: bool) -> str | None:
    if v is None:
        return None if nullable else f"{key} không được để trống"
    if not isinstance(v, str) or not OLLAMA_TAG_RE.match(v):
        return f"{key} phải là tag model Ollama (chữ, số, . _ : / -, ≤ 128 ký tự)"
    return None


def _ollama_value_problem(k: str, v: Any) -> str | None:
    key = f"runtime.ollama.{k}"
    if k == "qualify" or k.startswith("qualify."):
        from .provider_qualify import qualify_problem

        return qualify_problem(k, v)
    if k not in OLLAMA_KEYS:
        return f"{key}: khoá không có (có: {', '.join(OLLAMA_KEYS)})"
    if k == "base_url":
        return base_url_problem(v)
    if k in ("model", "small_model"):
        return _tag_problem(key, v, nullable=k == "small_model")
    t = OLLAMA_KEYS[k]
    types = t if isinstance(t, tuple) else (t,)
    if (isinstance(v, bool) and bool not in types) or not isinstance(v, types):
        return f"{key} có kiểu không hợp lệ"
    if k == "max_concurrent" and v < 1:
        return f"{key} phải ≥ 1"
    if k == "min_context" and v < 1024:
        return f"{key} phải ≥ 1024"
    if k == "timeout_ms" and v < 1000:
        return f"{key} phải ≥ 1000"
    if k == "max_retries" and not 0 <= v <= 10:
        return f"{key} phải trong 0..10"
    if k == "fallback_usd_per_day" and v is not None and v <= 0:
        return f"{key} phải > 0 hoặc null"
    if k == "busy_overflow_s" and v < 0:
        return f"{key} phải ≥ 0"
    if k == "fallback_after_s" and v < 0:
        return f"{key} phải ≥ 0"
    if k == "fallback_model" and v is not None:
        from .agents import is_claude_model

        if not is_claude_model(v):
            return f"{key} phải là model Claude (opus|sonnet|haiku|… hoặc claude-…) hoặc null"
    if k == "min_context_by_model":
        for tag, n in v.items():
            if not isinstance(tag, str) or not OLLAMA_TAG_RE.match(tag):
                return f"{key}: khoá phải là tag model Ollama"
            if isinstance(n, bool) or not isinstance(n, int) or n < 1024:
                return f"{key}.{tag} phải là số nguyên ≥ 1024"
    if k == "tools" and v is not None:
        if not v or not all(isinstance(t, str) and _TOOL_NAME_RE.match(t) for t in v):
            return f"{key} phải là danh sách tên tool (vd Read, Grep, Bash) hoặc null"
    if k == "probe_interval_s" and v < 5:
        return f"{key} phải ≥ 5"
    if k == "external_busy_max_wait_s" and v < 0:
        return f"{key} phải ≥ 0"
    if k == "jobs":
        from .provider_routing import validate_jobs

        return validate_jobs(v)
    if k == "peak_hours":
        from .provider_routing import validate_peak

        return validate_peak(v)
    if k == "quota_invert_agents" and not all(isinstance(a, str) and re.match(r"^[a-z0-9][a-z0-9_-]{0,62}$", a) for a in v):
        return f"{key} phải là danh sách id agent"
    if k == "p2_max_wait_s" and v < 0:
        return f"{key} phải ≥ 0"
    if k == "p2_max_runtime_s" and v < 30:
        return f"{key} phải ≥ 30"
    return None


def env_extra_problem(env: Any) -> str | None:
    """`runtime.claude.env_extra` không được chứa `ANTHROPIC_*` (đổi endpoint/token model ngoài cấu hình provider của hub)."""
    if env is None:
        return None
    if not isinstance(env, dict):
        return "runtime.claude.env_extra phải là mapping"
    bad = sorted(str(k) for k in env if str(k).upper().startswith("ANTHROPIC_"))
    if bad:
        return (f"runtime.claude.env_extra không được đặt {', '.join(bad)} — endpoint/token model chỉ đặt qua runtime.ollama "
                "(plan-local-models §3.3)")
    return None


def validate_setting(key: str, value: Any) -> None:
    """Kiểm khoá provider khi `config.set` (gọi từ `config.validate_setting`). Kiểm chéo base_url × allow_lan ở `check_merged`."""
    problems: list[str | None] = []
    if key == "runtime":
        if not isinstance(value, dict):
            raise ValueError("runtime phải là object")
        if "default_provider" in value:
            validate_setting("runtime.default_provider", value["default_provider"])
        if "ollama" in value:
            validate_setting("runtime.ollama", value["ollama"])
        if isinstance(value.get("claude"), dict) and "env_extra" in value["claude"]:
            problems.append(env_extra_problem(value["claude"]["env_extra"]))
    elif key == "runtime.default_provider":
        if value not in PROVIDERS:
            problems.append(f"runtime.default_provider phải là {'|'.join(PROVIDERS)}")
    elif key == "runtime.ollama":
        if not isinstance(value, dict):
            raise ValueError("runtime.ollama phải là object")
        problems += [_ollama_value_problem(k, v) for k, v in value.items()]
    elif key.startswith("runtime.ollama."):
        problems.append(_ollama_value_problem(key.split(".", 2)[2], value))
    elif key == "runtime.claude":
        if isinstance(value, dict) and "env_extra" in value:
            problems.append(env_extra_problem(value["env_extra"]))
    elif key == "runtime.claude.env_extra":
        problems.append(env_extra_problem(value))
    elif key.startswith("runtime.claude.env_extra."):
        problems.append(env_extra_problem({key.split(".", 3)[3]: value}))
    bad = [p for p in problems if p]
    if bad:
        raise ValueError("; ".join(bad))


def check_merged(merged: dict[str, Any]) -> None:
    """Sau khi gộp thay đổi vào cấu hình đầy đủ: base_url LAN cần allow_lan."""
    oc = (merged.get("runtime") or {}).get("ollama") or {}
    why = base_url_problem(oc.get("base_url"), allow_lan=bool(oc.get("allow_lan")))
    if why:
        raise ValueError(why)


# ---------------------------------------------------------------------------- model
def split_model(model: Any) -> tuple[str | None, Any]:
    """Cú pháp tắt `ollama/<tag>` → ("ollama", "<tag>"); còn lại → (None, model)."""
    if isinstance(model, str) and model.startswith(OLLAMA_PREFIX):
        return "ollama", model[len(OLLAMA_PREFIX):]
    return None, model


def ollama_model(model: Any, config: Any) -> str:
    """Model thực của run ollama: tag của agent/run, hoặc `runtime.ollama.model` khi trống/alias Claude/'default'."""
    if isinstance(model, str) and model and model not in _CLAUDE_ALIASES and not model.startswith("claude-"):
        tag = model
    else:
        tag = str(ollama_cfg(config).get("model") or "")
    if not OLLAMA_TAG_RE.match(tag):
        raise HubError(f"model Ollama không hợp lệ: '{tag}' — đặt `runtime.ollama.model` hoặc model của agent là tag Ollama")
    return tag


# ---------------------------------------------------------------------------- env
@dataclass(frozen=True)
class ProviderSpec:
    """Provider đã giải của một run: tên + (ollama) endpoint, model, small model, timeout/retry."""

    name: str = "cloud"
    base_url: str | None = None
    model: str | None = None
    small_model: str | None = None
    timeout_ms: int = 600000
    max_retries: int = 2
    require_api_key: bool = False

    @property
    def local(self) -> bool:
        return self.name == "ollama"

    def env(self) -> dict[str, str]:
        """Biến môi trường provider cho tiến trình `claude` (rỗng với cloud). Hàm thuần."""
        if not self.local:
            return {}
        small = self.small_model or self.model or ""
        env = {
            "ANTHROPIC_BASE_URL": str(self.base_url or ""),
            "ANTHROPIC_AUTH_TOKEN": OLLAMA_KEY_REF if self.require_api_key else OLLAMA_AUTH_TOKEN,
            "ANTHROPIC_API_KEY": "",
            "ANTHROPIC_MODEL": str(self.model or ""),
            "ANTHROPIC_DEFAULT_OPUS_MODEL": str(self.model or ""),
            "ANTHROPIC_DEFAULT_SONNET_MODEL": str(self.model or ""),
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": small,
            "CLAUDE_CODE_SUBAGENT_MODEL": str(self.model or ""),
            "API_TIMEOUT_MS": str(int(self.timeout_ms)),
            "CLAUDE_CODE_MAX_RETRIES": str(int(self.max_retries)),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "DISABLE_AUTOUPDATER": "1",
            # plan-local-models §5.2 (PR5): không nạp connector claude.ai (nội dung run local_only không tới MCP HTTP/connector)
            "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        }
        if self.require_api_key:
            # Qua gateway ai-local (cần khoá): `claude` không tự gửi `Prefer: wait` → khi app khác giữ khe, gateway trả 429 và run hỏng
            # sau vài lần thử. Xin xếp hàng (gateway chờ ≤ 900 s, dưới `timeout_ms`). Ollama trần bỏ qua header lạ.
            env["ANTHROPIC_CUSTOM_HEADERS"] = "Prefer: wait"
        return env


def spec_for(config: Any, name: str, model: Any = None) -> ProviderSpec:
    """ProviderSpec cho run. Kiểm LẠI lúc spawn (config.yaml có thể bị sửa tay): ollama tắt / base_url sai → HubError (fail-closed)."""
    if name != "ollama":
        return ProviderSpec("cloud")
    oc = ollama_cfg(config)
    if not oc.get("enabled"):
        raise HubError(ollama_disabled_text())
    why = base_url_problem(oc.get("base_url"), allow_lan=bool(oc.get("allow_lan")))
    if why:
        raise HubError(why)
    tag = ollama_model(model, config)
    small = oc.get("small_model")
    if small is not None and not OLLAMA_TAG_RE.match(str(small)):
        raise HubError("runtime.ollama.small_model không hợp lệ")
    return ProviderSpec("ollama", str(oc["base_url"]).rstrip("/"), tag, str(small) if small else None,
                        int(oc.get("timeout_ms") or 600000), int(oc.get("max_retries") if oc.get("max_retries") is not None else 2),
                        require_api_key=bool(oc.get("require_api_key")))


def ollama_disabled_text() -> str:
    return ("provider 'ollama' chưa bật — người quản trị bật bằng `cfharness config set runtime.ollama.enabled true` "
            "(và kiểm `runtime.ollama.base_url`, `runtime.ollama.model`) hoặc chọn provider cloud")


# ---------------------------------------------------------------------------- giải provider khi submit
def resolve_for_submit(hub: Any, agent: dict[str, Any], *, provider: str | None, model: str | None, run_opts: dict[str, Any] | None,
                       resume_session_id: str | None, parent_run_id: str | None) -> tuple[str, str | None, dict[str, Any] | None]:
    """Giải (provider, model, run_opts) cho `RunManager.submit` — CHỖ GHIM DUY NHẤT.

    - Session đã có (resume/continue/fork) → provider + `data_policy` lấy từ `sessions` (NULL = cloud; chưa có hàng session → run cha),
      thắng cấu hình agent hiện tại (không bao giờ resume chéo backend).
    - Session mới → `provider` (người, run_opts.provider) → agent → `runtime.default_provider`.
    - `model: ollama/<tag>` = provider ollama + model <tag>.
    - `local_only` (run_opts / agent / session) + provider cloud → Blocked. Run local_only mang `run_opts.data_policy`.
    """
    opts = dict(run_opts or {})
    short, model = split_model(model)
    asked = provider or short or opts.get("provider")
    if asked is not None and asked not in PROVIDERS:
        raise HubError(f"provider không hợp lệ: {asked} (chọn {'|'.join(PROVIDERS)})")
    pinned: str | None = None
    policy = opts.get("data_policy") if opts.get("data_policy") in DATA_POLICIES else None
    if resume_session_id:
        sess = hub.store.get_session(resume_session_id) or {}
        if sess:
            pinned = sess.get("provider") or "cloud"
            policy = policy or (sess.get("data_policy") if sess.get("data_policy") in DATA_POLICIES else None)
        else:
            parent = (hub.store.get_run(parent_run_id) or {}) if parent_run_id else {}
            pinned = parent.get("provider") or "cloud"
            policy = policy or ((parent.get("run_opts") or {}).get("data_policy") if (parent.get("run_opts") or {}).get("data_policy") in DATA_POLICIES else None)
        if asked is not None and asked != pinned:
            raise HubError(f"session {resume_session_id[:8]}… đã ghim provider '{pinned}' — không resume/continue bằng provider '{asked}' "
                           "(mở session mới để đổi provider)")
        name = pinned
    else:
        name = asked or agent.get("provider") or default_provider(hub.config)
    if agent.get("data_policy") == LOCAL_ONLY:
        policy = LOCAL_ONLY
    if policy == LOCAL_ONLY and name != "ollama":
        raise Blocked(f"agent '{agent.get('id')}' / session có chính sách dữ liệu local_only — không chạy trên provider cloud "
                      "(nội dung không được rời máy). Chọn provider ollama (`--provider ollama`) hoặc người gỡ local_only.",
                      data={"data_policy": LOCAL_ONLY, "provider": name})
    if name == "ollama":
        if not ollama_cfg(hub.config).get("enabled"):
            raise HubError(ollama_disabled_text(), data={"provider": "ollama"})
        if model is not None and not (isinstance(model, str) and (OLLAMA_TAG_RE.match(model) or model in _CLAUDE_ALIASES)):
            raise HubError(f"model không hợp lệ cho provider ollama: {model!r} (tag Ollama, vd cc-qwen35)")
    opts.pop("provider", None)
    if policy == LOCAL_ONLY:
        opts["data_policy"] = LOCAL_ONLY
    return name, model, (opts or None)


def is_local_only(run: dict[str, Any]) -> bool:
    return (run.get("run_opts") or {}).get("data_policy") == LOCAL_ONLY


# ---------------------------------------------------------------------------- PR2: vận hành
def run_provider(run: dict[str, Any] | None) -> str:
    """Provider đã ghim của một dòng `runs` (NULL/thiếu = cloud)."""
    p = (run or {}).get("provider")
    return p if p in PROVIDERS else "cloud"


def planned_provider(hub: Any, agent: dict[str, Any] | None, *, model: Any = None, session_id: str | None = None,
                     parent_run_id: str | None = None) -> str:
    """Provider mà `resolve_for_submit` SẼ giải cho một run (không ném lỗi, không kiểm quyền) — để dispatcher chọn đúng cổng (cloud: rate
    limit/throttle; ollama: trần đồng thời) TRƯỚC khi claim task. Session đã có → provider ghim; `model: ollama/<tag>` → ollama;
    còn lại → agent → `runtime.default_provider`."""
    if session_id:
        sess = hub.store.get_session(session_id) or {}
        if sess:
            return sess.get("provider") or "cloud"
        if parent_run_id:
            return run_provider(hub.store.get_run(parent_run_id))
        return "cloud"
    short, _ = split_model(model)
    if short:
        return short
    p = (agent or {}).get("provider")
    return p if p in PROVIDERS else default_provider(hub.config)


def normalize_tag(tag: str) -> str:
    """Tên model như Ollama trả trong /api/tags, /api/ps (`qwen2.5:14b`; không có tag → `:latest`)."""
    t = str(tag or "").strip()
    return t if ":" in t.rsplit("/", 1)[-1] else f"{t}:latest"


def min_context_for(config: Any, model: str | None) -> int:
    """Ngữ cảnh tối thiểu cho model: `runtime.ollama.min_context_by_model[<tag>]` thắng `runtime.ollama.min_context`."""
    oc = ollama_cfg(config)
    by = oc.get("min_context_by_model") or {}
    if model and isinstance(by, dict):
        for k in (model, normalize_tag(model)):
            if isinstance(by.get(k), int):
                return int(by[k])
        for k, v in by.items():
            if isinstance(v, int) and normalize_tag(str(k)) == normalize_tag(model):
                return int(v)
    return int(oc.get("min_context") or 32768)


def ollama_tools(config: Any) -> list[str] | None:
    """Bộ tool gọn của run ollama (`runtime.ollama.tools`; None = bộ tool của agent)."""
    v = ollama_cfg(config).get("tools")
    return [str(t) for t in v] if isinstance(v, list) and v else None
