"""Tài khoản runtime codex / grok / gemini — NHIỀU tài khoản mỗi runtime, giống "Tài khoản Claude" (Cài đặt → Tài khoản AI).

Hub KHÔNG giữ token: mỗi tài khoản là một THƯ MỤC PHIÊN của chính CLI.
- KHÔNG còn "Đăng nhập của máy" (`machine` = `~/.codex` / `~/.grok` / `~/.gemini`, bỏ 2026-12-20 — docs/dev-notes/retire-machine-login.md):
  chưa có tài khoản Đang dùng → run của runtime đó bị chặn (`RuntimeAccountRequired`), không bao giờ rơi về đăng nhập sẵn của CLI.
- Tài khoản thêm từ hub: `<HUB_HOME>/runtime-accounts/<kind>/<id>/` — Codex dùng làm `CODEX_HOME` (auth.json, phiên, thread của tài
  khoản đó; KHÔNG nạp `~/.codex/config.toml`/`AGENTS.md` của người dùng → còn cô lập hơn), Grok dùng làm `GROK_HOME` khi đăng nhập và
  `GROK_AUTH_PATH=<dir>/auth.json` khi chạy (GROK_HOME khi chạy vẫn là home riêng của hub — runtime/acp.py).
- Run dùng tài khoản **Đang dùng** của runtime (`account_env`); người bấm **Dùng** để đổi — hub không tự đổi.

Trạng thái (email, gói, workspace, hạn mức) đọc NGẦM và CACHE xuống đĩa (`status-cache.json`): trang Cài đặt hiện ngay bản đã lưu,
kiểm lại chạy nền khi cũ hơn `STATUS_TTL_S` hoặc khi người bấm "Kiểm tra".
- Codex: API chính thức của `codex app-server` — `account/read`, `account/rateLimits/read`, `account/login/start {chatgptDeviceCode |
  chatgpt}` + `account/login/completed`, `account/login/cancel`. Đăng xuất: `codex logout`.
- Grok: `grok models` (không gọi model), `grok login --device-auth`, `grok logout`.
- Gemini (Gemini CLI, tài khoản Google Business — plan-gemini-runtime): thư mục tài khoản = `GEMINI_CLI_HOME` (phiên ở
  `<dir>/.gemini/oauth_creds.json`). Đăng nhập = `gemini` TƯƠNG TÁC trong PTY với `NO_BROWSER=true` → in link Google → người dán mã
  (`runtime_account.login_code`) → chờ `oauth_creds.json` xuất hiện. Trạng thái đọc từ file (email ở `google_accounts.json`), KHÔNG
  gọi model. Tài khoản khoá API (`runtime_account.add_key`): khoá ở secret `GEMINI_ACCT_<ID>` → `GEMINI_API_KEY` chỉ trong env
  run. `project` (Google Cloud, cần cho Workspace/Code Assist Standard) → `GOOGLE_CLOUD_PROJECT`.

RPC (daemon.py; HUMAN_ONLY; ghi bọc audit): `runtime_account.list {kind?}`, `.refresh {kind, id?}`, `.detect {kind}`,
`.login_start {kind, method?: device|browser, id? | label?}` (label = thêm tài khoản mới), `.login_cancel {kind}`, `.logout {kind, id}`,
`.use {kind, id}`, `.rm {kind, id}`, `.login_code {kind, code}` (gemini: dán mã), `.add_key {kind, label, api_key, project?}` (gemini).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import HubError
from ..oscompat import IS_WINDOWS, exec_argv, no_window_kwargs
from .base import RuntimeError_
from .rpcbase import RpcError, RpcProc, STREAM_LIMIT, binary_version

if TYPE_CHECKING:
    from ..hub import Hub

log = logging.getLogger("cfharness.runtime.accounts")

KINDS = ("codex", "grok", "gemini")
LABELS = {"codex": "ChatGPT (Codex)", "grok": "Grok", "gemini": "Gemini"}
GEMINI_SECRET_PREFIX = "GEMINI_ACCT_"
GEMINI_CRED_FILES = ("oauth_creds.json", "google_accounts.json", "gemini-credentials.json")
_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")  # project ID Google Cloud (chuỗi, không phải số project)
MACHINE = "machine"  # id cũ của "Đăng nhập của máy" — đã bỏ; chỉ để nhận diện bản ghi cũ (accounts/retire.py) và từ chối
NO_ACCOUNT = "_none"  # phần id của `run_account_key` khi runtime chưa có tài khoản (run bị chặn trước khi spawn)
STATUS_TTL_S = 600.0  # bản cache cũ hơn → kiểm lại NGẦM lần mở trang kế tiếp (vẫn hiện bản cũ ngay)
LOGIN_TTL_S = 900.0
LABEL_MAX = 60
_CODE_RE = re.compile(r"\b[A-Z0-9]{4}-[A-Z0-9]{4,6}\b")
_URL_RE = re.compile(r"https://\S+")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ID_RE = re.compile(r"^a_[0-9a-f]{8}$")
# Thông tin đăng nhập của MÁY trong env kế thừa (shell khởi động daemon) — gỡ khỏi env của run (trừ khi người đặt rõ ở runtime.<kind>.env)
MACHINE_CRED_ENV = {"codex": ("OPENAI_API_KEY", "CODEX_API_KEY"), "grok": ("XAI_API_KEY", "GROK_API_KEY", "GROK_AUTH_PATH"), "gemini": ()}


class RuntimeAccountRequired(RuntimeError_):
    """Runtime codex/grok/gemini chưa có tài khoản Đang dùng → không spawn (run failed `account_required`)."""

    data = {"fail_code": "account_required"}


def account_required_text(kind: str) -> str:
    return (f"{LABELS.get(kind, kind)} chưa có tài khoản — hub không dùng đăng nhập sẵn của máy nữa. Đăng nhập tài khoản ở "
            "Cài đặt › Tài khoản AI rồi bấm Dùng")


def _kind(kind: Any) -> str:
    k = str(kind or "")
    if k not in KINDS:
        raise HubError(f"runtime phải là một trong {', '.join(KINDS)}", code=-32602)
    return k


def _root(hub_home: Path | str) -> Path:
    return Path(hub_home) / "runtime-accounts"


def account_home(hub_home: Path | str, kind: str, acct_id: str) -> Path | None:
    """Thư mục phiên của tài khoản (`a_xxxxxxxx`). Không còn tài khoản `machine` (thư mục mặc định của CLI)."""
    if not _ID_RE.match(str(acct_id or "")):
        raise HubError(f"id tài khoản không hợp lệ: {acct_id}", code=-32602)
    return _root(hub_home) / kind / acct_id


def _read_store(hub_home: Path | str) -> dict[str, Any]:
    try:
        d = json.loads((_root(hub_home) / "accounts.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def account_entry(hub_home: Path | str, kind: str, acct_id: str) -> dict[str, Any] | None:
    """Bản ghi tài khoản (nhãn, `auth`, `project`…) trong accounts.json; None = không có."""
    for a in (_read_store(hub_home).get(kind) or {}).get("accounts") or []:
        if isinstance(a, dict) and a.get("id") == acct_id:
            return a
    return None


def api_key_secret(acct_id: str) -> str:
    """Tên secret giữ khoá API của tài khoản Gemini loại khoá (`GEMINI_ACCT_A_1B2C3D4E`)."""
    return f"{GEMINI_SECRET_PREFIX}{acct_id.upper()}"


def valid_project(project: Any) -> str | None:
    p = str(project or "").strip()
    if not p:
        return None
    if not _PROJECT_RE.match(p):
        raise HubError("project Google Cloud phải là project ID (chữ thường, số, '-', 6–30 ký tự — không phải số project)", code=-32602)
    return p


def active_account(hub_home: Path | str, kind: str) -> str | None:
    """Tài khoản Đang dùng của runtime; None = chưa có (con trỏ cũ `machine` / trỏ vào tài khoản đã xoá cũng là None)."""
    ent = _read_store(hub_home).get(kind) or {}
    a = str(ent.get("active") or "")
    known = {x.get("id") for x in ent.get("accounts") or [] if isinstance(x, dict)}
    return a if a in known and _ID_RE.match(a) else None


def run_account_key(hub_home: Path | str, kind: str) -> str:
    """Khoá tài khoản của run codex/grok trong `runs.account_key` + cổng/trạng thái hạn mức của dispatcher: `<kind>:<id tài khoản
    Đang dùng>` (vd `codex:a_1b2c3d4e`; chưa có tài khoản → `codex:_none`). Có dấu `:` → không bao giờ trùng id tài khoản Claude."""
    return f"{kind}:{active_account(hub_home, kind) or NO_ACCOUNT}"


CLAUDE_KEY_PREFIX = "claude:"
CLAUDE_DEFAULT = "_default"  # khoá cổng của dispatcher khi chưa cấu hình tài khoản Claude (`claude_account_active` = None)


def claude_account_key(active: Any) -> str:
    """`runs.account_key` của run Claude: `claude:<tài khoản Claude đang dùng lúc spawn>` (`_default` = chưa cấu hình)."""
    return f"{CLAUDE_KEY_PREFIX}{active or CLAUDE_DEFAULT}"


def gate_key(account_key: Any) -> str | None:
    """Khoá cổng/trạng thái hạn mức (`hub_state.rate_limit_gates` / `rate_limit_by_account`) từ `runs.account_key`: tài khoản Claude giữ
    id trần như trước (`a_xxxxxxxx`, `machine`, `custom`, `_default` — thẻ Tài khoản, web, admin đọc khoá này); codex/grok giữ nguyên
    `<kind>:<id>`. None/rỗng → None."""
    k = str(account_key or "")
    if not k:
        return None
    if k.startswith(CLAUDE_KEY_PREFIX):
        return k[len(CLAUDE_KEY_PREFIX):] or CLAUDE_DEFAULT
    return k


def key_kind(key: Any) -> str | None:
    """Runtime của một khoá tài khoản (`codex:…` → `codex`); None = tài khoản Claude."""
    k = str(key or "")
    kind, sep, _ = k.partition(":")
    return kind if sep and kind in KINDS else None


def account_env(hub_home: Path | str | None, kind: str, acct_id: str | None = None, *, login: bool = False) -> dict[str, str]:
    """Biến môi trường để CLI dùng đúng tài khoản. Run: tài khoản Đang dùng — chưa có → `RuntimeAccountRequired` (không bao giờ để CLI
    rơi về đăng nhập sẵn của máy). `login=True` (Grok): GROK_HOME = thư mục tài khoản để `grok login` ghi auth.json vào đó."""
    if not hub_home:
        return {}
    aid = acct_id or active_account(hub_home, kind)
    if not aid:
        from .claude_cli import test_machine_login

        if test_machine_login():  # CHỈ bộ test: CLI GIẢ chạy không cần tài khoản (tests/conftest.py)
            return {}
        raise RuntimeAccountRequired(account_required_text(kind))
    home = account_home(hub_home, kind, aid)
    if home is None:  # pragma: no cover — account_home chỉ trả Path hoặc ném lỗi
        raise RuntimeAccountRequired(account_required_text(kind))
    home.mkdir(parents=True, exist_ok=True)  # CODEX_HOME phải tồn tại trước
    if kind == "codex":
        return {"CODEX_HOME": str(home)}
    if kind == "gemini":
        return {"GEMINI_CLI_HOME": str(home)}
    env = {"GROK_AUTH_PATH": str(home / "auth.json")}
    if login:
        env["GROK_HOME"] = str(home)
    return env


def candidates(kind: str) -> list[str]:
    """Chỗ CLI hay được cài (PATH, Volta, npm global, trình cài của Grok) — để gợi ý khi `binary` chưa trỏ đúng."""
    home = Path.home()
    la = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
    ad = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
    out: list[str] = []
    w = shutil.which(kind)
    if w:
        out.append(w)
    if kind == "codex":
        extra = [la / "Volta" / "bin" / "codex.cmd", ad / "npm" / "codex.cmd"] if IS_WINDOWS else \
                [home / ".local" / "bin" / "codex", home / ".volta" / "bin" / "codex", Path("/opt/homebrew/bin/codex"), Path("/usr/local/bin/codex"), home / ".npm-global" / "bin" / "codex"]
    elif kind == "gemini":
        extra = [la / "Volta" / "bin" / "gemini.cmd", ad / "npm" / "gemini.cmd"] if IS_WINDOWS else \
                [home / ".local" / "bin" / "gemini", home / ".volta" / "bin" / "gemini", Path("/opt/homebrew/bin/gemini"), Path("/usr/local/bin/gemini"), home / ".npm-global" / "bin" / "gemini"]
    else:
        extra = [home / ".grok" / "bin" / ("grok.exe" if IS_WINDOWS else "grok")]
    out += [str(p) for p in extra if p.exists()]
    return list(dict.fromkeys(out))


def _resolve(binary: str) -> str | None:
    if not binary:
        return None
    p = Path(binary).expanduser()
    if p.is_absolute() or os.sep in binary or "/" in binary:
        return str(p) if p.exists() else None
    return shutil.which(binary)


class RuntimeAccounts:
    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self.home = Path(hub.paths.home)
        self.root = _root(self.home)
        self._cache: dict[str, dict[str, Any]] = self._read_json("status-cache.json")
        self._checking: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self.logins: dict[str, dict[str, Any]] = {}  # kind → lượt đăng nhập đang mở (một lượt mỗi runtime)

    # ------------------------------------------------------------------ lưu trữ
    def _read_json(self, name: str) -> dict[str, Any]:
        try:
            d = json.loads((self.root / name).read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_json(self, name: str, data: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / f".{name}.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.root / name)

    def _store(self) -> dict[str, Any]:
        return self._read_json("accounts.json")

    def _entry(self, kind: str) -> dict[str, Any]:
        e = self._store().get(kind) or {}
        accts = [a for a in e.get("accounts") or [] if isinstance(a, dict)]
        act = e.get("active")
        return {"active": act if act in {a.get("id") for a in accts} else None, "accounts": accts}

    def _save_entry(self, kind: str, entry: dict[str, Any]) -> None:
        st = self._store()
        st[kind] = entry
        self._write_json("accounts.json", st)

    def _accounts(self, kind: str) -> list[dict[str, Any]]:
        e = self._entry(kind)
        return [
            {"id": a["id"], "label": a.get("label") or a["id"], "machine": False, "created_at": a.get("created_at"),
             **({"auth": a["auth"]} if a.get("auth") else {}), **({"project": a["project"]} if a.get("project") else {})}
            for a in e["accounts"]]

    def _find(self, kind: str, acct_id: str) -> dict[str, Any]:
        if acct_id == MACHINE:
            raise HubError(f"hub không dùng \"Đăng nhập của máy\" của {LABELS[kind]} nữa — đăng nhập tài khoản riêng ở Cài đặt › "
                           "Tài khoản AI", code=-32602, data={"account_required": kind})
        for a in self._accounts(kind):
            if a["id"] == acct_id:
                return a
        raise HubError(f"không có tài khoản {LABELS[kind]} '{acct_id}'", code=-32602)

    # ------------------------------------------------------------------ cấu hình CLI
    def _cfg(self, kind: str) -> dict[str, Any]:
        v = self.hub.config.get(f"runtime.{kind}")
        return dict(v) if isinstance(v, dict) else {}

    def binary(self, kind: str) -> str | None:
        b = str(self._cfg(kind).get("binary") or kind)
        hit = _resolve(b)
        if hit is None and b == kind:  # mặc định (tên lệnh) không có trong PATH → chỗ cài quen thuộc, như RpcRuntime.binary
            found = candidates(kind)
            hit = found[0] if found else None
        return hit

    def detect(self, kind: Any) -> dict[str, Any]:
        k = _kind(kind)
        return {"kind": k, "configured": self._cfg(k).get("binary") or k, "resolved": self.binary(k),
                "candidates": [{"path": c, "version": binary_version(c)} for c in candidates(k)]}

    def _env(self, kind: str, acct_id: str, *, login: bool = False) -> dict[str, str]:
        env = {**os.environ, "GROK_DISABLE_AUTOUPDATER": "1", **account_env(self.home, kind, acct_id, login=login)}
        if kind == "gemini":
            from .gemini import STRIP_ENV

            for k in STRIP_ENV:
                env.pop(k, None)
            env.update(NO_BROWSER="true", GOOGLE_GENAI_USE_GCA="true")
        return env

    def _gemini_home(self, acct_id: str) -> Path:
        """`GEMINI_CLI_HOME` của tài khoản: thư mục riêng (không còn home thật của người dùng `~/.gemini`)."""
        h = account_home(self.home, "gemini", acct_id)
        assert h is not None
        return h

    # ------------------------------------------------------------------ danh sách + kiểm ngầm
    def list(self, kind: Any = None) -> dict[str, Any]:
        kinds = [_kind(kind)] if kind else list(KINDS)
        out: dict[str, Any] = {}
        for k in kinds:
            self._gc(k)
            active = active_account(self.home, k)
            b = self.binary(k)
            accts = []
            for a in self._accounts(k):
                key = f"{k}:{a['id']}"
                st = self._cache.get(key) or {}
                stale = not st or time.time() - float(st.get("checked_at") or 0) > STATUS_TTL_S
                if stale and b:
                    self._kick(k, a["id"])
                accts.append({**a, "active": a["id"] == active, "checking": key in self._checking, **{x: st.get(x) for x in (
                    "logged_in", "email", "plan", "workspace", "rate_limits", "models", "error", "checked_at")}})
            cfg = self._cfg(k)
            ver = next((x.get("cli_version") for x in (self._cache.get(f"{k}:{a['id']}") or {} for a in self._accounts(k))
                        if x.get("cli_version")), None)
            out[k] = {"kind": k, "label": LABELS[k], "active": active, "accounts": accts, "binary": b, "version": ver, "configured": cfg.get("binary") or k, "model": cfg.get("model"),
                      "effort": cfg.get("effort"), "login": self._login_view(k), "candidates": [] if b else candidates(k),
                      "enabled": bool(cfg.get("enabled")) if k == "gemini" else True}
        return out

    def refresh(self, kind: Any, acct_id: Any = None) -> dict[str, Any]:
        k = _kind(kind)
        for a in self._accounts(k):
            if acct_id in (None, "", a["id"]):
                self._kick(k, a["id"], force=True)
        return self.list(k)

    def _kick(self, kind: str, acct_id: str, force: bool = False) -> None:
        key = f"{kind}:{acct_id}"
        if key in self._checking:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._checking.add(key)
        t = loop.create_task(self._check(kind, acct_id))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _check(self, kind: str, acct_id: str) -> None:
        key = f"{kind}:{acct_id}"
        try:
            st = await (self._codex_status(acct_id) if kind == "codex" else self._grok_status(acct_id) if kind == "grok"
                        else self._gemini_status(acct_id))
            b = self.binary(kind)
            st["cli_version"] = await asyncio.to_thread(binary_version, b, 0) if b else None
            st["checked_at"] = time.time()
            self._cache[key] = st
            self._write_json("status-cache.json", self._cache)
        except Exception:  # noqa: BLE001 — best-effort: lỗi kiểm ngầm không làm hỏng daemon; trang giữ bản cũ
            log.exception("kiểm tài khoản %s lỗi", key)
        finally:
            self._checking.discard(key)

    async def wait_idle(self, timeout: float = 60.0) -> None:
        """Chờ mọi lượt kiểm ngầm xong (test / CLI)."""
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=timeout)

    async def _codex_status(self, acct_id: str) -> dict[str, Any]:
        st: dict[str, Any] = {"logged_in": None, "email": None, "plan": None, "workspace": None, "rate_limits": None, "error": None}
        b = self.binary("codex")
        if not b:
            st["error"] = "không tìm thấy CLI `codex` — cài: npm i -g @openai/codex, rồi đặt đường dẫn ở Cấu hình"
            return st
        try:
            sess = await _AppServer.open(b, env=self._env("codex", acct_id))
        except (OSError, RpcError, asyncio.TimeoutError) as e:
            st["error"] = f"không mở được `codex app-server`: {e}"
            return st
        try:
            acc = ((await sess.rpc.request("account/read", {}, timeout=30)) or {}).get("account")
            st["logged_in"] = bool(acc)
            if isinstance(acc, dict):
                st.update(email=acc.get("email"), plan=acc.get("planType"), workspace=acc.get("workspaceName"))
            if acc:
                try:
                    rl = (await sess.rpc.request("account/rateLimits/read", {}, timeout=30)) or {}
                    st["rate_limits"] = _rate_view(rl.get("rateLimits") or rl)
                except RpcError:
                    pass
                try:
                    catalog = await sess.rpc.request("model/list", {"limit": 100}, timeout=10)
                    st["models"] = [item["model"] for item in (catalog or {}).get("data", [])
                                    if isinstance(item, dict) and isinstance(item.get("model"), str)]
                except (RpcError, asyncio.TimeoutError):
                    pass
        except (RpcError, asyncio.TimeoutError) as e:
            st["error"] = f"đọc tài khoản lỗi: {getattr(e, 'message', e)}"
        finally:
            await sess.close()
        return st

    async def _grok_status(self, acct_id: str) -> dict[str, Any]:
        st: dict[str, Any] = {"logged_in": None, "email": None, "plan": None, "models": [], "error": None}
        b = self.binary("grok")
        if not b:
            st["error"] = "không tìm thấy CLI `grok` — cài theo https://x.ai/cli, rồi đặt đường dẫn ở Cấu hình"
            return st
        code, out = await asyncio.to_thread(_run, [b, "models"], 40, self._env("grok", acct_id, login=True))
        low = out.lower()
        st["logged_in"] = code == 0 and "logged in" in low and "not logged in" not in low
        m = re.search(r"logged in with (\S+?)\.?\s*$", out, re.I | re.M)
        st["plan"] = m.group(1) if m else None
        st["models"] = re.findall(r"^\s*\*?\s*([a-z0-9][\w.-]+)(?: \(default\))?\s*$", out, re.M)[:12] if st["logged_in"] else []
        if code != 0 and not st["logged_in"]:
            st["error"] = (out.strip().splitlines() or [f"exit {code}"])[-1][:300]
        return st

    async def _gemini_status(self, acct_id: str) -> dict[str, Any]:
        """Đọc file phiên (không chạy CLI, không gọi model): có `oauth_creds.json` mang refresh token = đã đăng nhập; email = tài
        khoản `active` trong `google_accounts.json`. KHÔNG BAO GIỜ trả token. Tài khoản khoá API: có secret = sẵn sàng."""
        st: dict[str, Any] = {"logged_in": None, "email": None, "plan": None, "workspace": None, "models": [], "error": None}
        ent = account_entry(self.home, "gemini", acct_id) or {}
        st["workspace"] = ent.get("project") or None
        if ent.get("auth") == "api_key":
            sec = getattr(self.hub, "secrets", None)
            st["logged_in"] = bool(sec is not None and sec.exists(api_key_secret(acct_id)))
            st["plan"] = "API key"
            if not st["logged_in"]:
                st["error"] = "thiếu khoá API — nhập lại khoá"
            return st
        cfg = self._gemini_home(acct_id) / ".gemini"

        def read() -> None:
            try:
                creds = json.loads((cfg / "oauth_creds.json").read_text(encoding="utf-8"))
                st["logged_in"] = isinstance(creds, dict) and bool(creds.get("refresh_token") or creds.get("access_token"))
            except FileNotFoundError:
                st["logged_in"] = (cfg / "gemini-credentials.json").exists() or False
            except (OSError, json.JSONDecodeError) as e:
                st["logged_in"], st["error"] = False, f"không đọc được phiên: {type(e).__name__}"
            try:
                acc = json.loads((cfg / "google_accounts.json").read_text(encoding="utf-8"))
                email = acc.get("active") if isinstance(acc, dict) else None
                st["email"] = str(email)[:120] if isinstance(email, str) else None
            except (OSError, json.JSONDecodeError):
                pass

        await asyncio.to_thread(read)
        if st["logged_in"] is False and not st["error"]:
            st["error"] = "chưa đăng nhập Google"
        return st

    # ------------------------------------------------------------------ chọn / xoá
    def use(self, kind: Any, acct_id: Any) -> dict[str, Any]:
        k = _kind(kind)
        a = self._find(k, str(acct_id or ""))
        e = self._entry(k)
        e["active"] = a["id"]
        self._save_entry(k, e)
        return self.list(k)

    def rm(self, kind: Any, acct_id: Any) -> dict[str, Any]:
        k = _kind(kind)
        a = self._find(k, str(acct_id or ""))
        if k == "gemini" and a.get("auth") == "api_key":
            sec = getattr(self.hub, "secrets", None)
            if sec is not None:
                sec.delete(api_key_secret(a["id"]))
        e = self._entry(k)
        e["accounts"] = [x for x in e["accounts"] if x.get("id") != a["id"]]
        if e["active"] == a["id"]:
            e["active"] = None
        self._save_entry(k, e)
        home = account_home(self.home, k, a["id"])
        if home is not None and home.exists():
            _rm_later(home)
        if self._cache.pop(f"{k}:{a['id']}", None) is not None:
            self._write_json("status-cache.json", self._cache)
        return self.list(k)

    # ------------------------------------------------------------------ đăng nhập
    def _login_view(self, kind: str) -> dict[str, Any] | None:
        lg = self.logins.get(kind)
        if not lg:
            return None
        if lg["state"] == "pending" and time.monotonic() - lg["t0"] > LOGIN_TTL_S:
            asyncio.ensure_future(self.login_cancel(kind, why="hết hạn 15 phút"))
        view = {k: lg.get(k) for k in ("id", "state", "method", "url", "code", "error", "started_at", "account_id", "label", "new")}
        view["needs_code"] = bool(lg.get("needs_code")) and lg["state"] == "pending"  # gemini: người dán mã trang Google hiện
        return view

    async def login_start(self, kind: Any, method: str = "device", acct_id: Any = None, label: Any = None,
                          project: Any = None) -> dict[str, Any]:
        k = _kind(kind)
        method = "browser" if method == "browser" else "device"
        if k in ("grok", "gemini") and method == "browser":
            raise HubError(f"{LABELS[k]} chỉ hỗ trợ đăng nhập bằng link + mã từ hub", code=-32602)
        b = self.binary(k)
        if not b:
            raise HubError(f"chưa tìm thấy CLI `{k}` — đặt đường dẫn trước", code=-32602)
        new = bool(label)
        if new:
            lab = " ".join(str(label).split())[:LABEL_MAX]
            if not lab:
                raise HubError("cần tên tài khoản", code=-32602)
            aid = f"a_{uuid.uuid4().hex[:8]}"
        else:
            if not acct_id:
                raise HubError("cần id tài khoản (đăng nhập lại) hoặc tên (thêm tài khoản mới)", code=-32602)
            a = self._find(k, str(acct_id))
            aid, lab = a["id"], a["label"]
            if a.get("auth") == "api_key":
                raise HubError("tài khoản dùng khoá API — không đăng nhập Google; xoá rồi thêm lại nếu cần đổi", code=-32602)
        proj = valid_project(project) if k == "gemini" else None
        await self.login_cancel(k, why="mở lượt mới")
        lg: dict[str, Any] = {"id": uuid.uuid4().hex[:12], "kind": k, "state": "pending", "method": method, "url": None, "code": None,
                              "error": None, "t0": time.monotonic(), "started_at": time.time(), "account_id": aid, "label": lab, "new": new,
                              "project": proj}
        self.logins[k] = lg
        try:
            if k == "codex":
                await self._codex_login(lg, b)
            elif k == "gemini":
                await self._gemini_login(lg, b)
            else:
                await self._grok_login(lg, b)
        except Exception as e:  # noqa: BLE001 — best-effort: lỗi hiện trên trang, không làm hỏng daemon
            await self._close_login(lg)
            self._drop_new(lg)
            lg.update(state="failed", error=str(getattr(e, "message", e))[:500])
        return self._login_view(k) or {}

    def _finish(self, lg: dict[str, Any], ok: bool, error: str | None) -> None:
        if lg["state"] != "pending":
            return
        lg.update(state="done" if ok else "failed", error=error)
        k = lg["kind"]
        if ok and lg["new"]:
            e = self._entry(k)
            e["accounts"].append({"id": lg["account_id"], "label": lg["label"], "created_at": time.time(),
                                  **({"project": lg["project"]} if lg.get("project") else {})})
            self._save_entry(k, e)
        elif ok and lg.get("project"):
            self._set_project(k, lg["account_id"], lg["project"])
        elif not ok:
            self._drop_new(lg)
        self._kick(k, lg["account_id"], force=True)

    def _drop_new(self, lg: dict[str, Any]) -> None:
        """Tài khoản mới chưa đăng nhập xong → xoá thư mục phiên dở dang (không để rác). Windows: tiến trình con của CLI có thể còn giữ
        file vài giây sau khi đóng → thử lại nền; sót nữa thì `_gc` (mỗi lần `list`) dọn."""
        if lg.get("new"):
            home = account_home(self.home, lg["kind"], lg["account_id"])
            if home is not None and home.exists():
                _rm_later(home)

    def _gc(self, kind: str) -> None:
        """Dọn thư mục tài khoản mồ côi: không có trong danh sách và không phải lượt đăng nhập đang mở (huỷ/hỏng mà xoá chưa được)."""
        d = self.root / kind
        if not d.is_dir():
            return
        keep = {a["id"] for a in self._accounts(kind)}
        lg = self.logins.get(kind)
        if lg and lg.get("state") == "pending":
            keep.add(lg["account_id"])
        for p in d.iterdir():
            if p.is_dir() and _ID_RE.match(p.name) and p.name not in keep:
                _rmtree(p)

    async def _codex_login(self, lg: dict[str, Any], b: str) -> None:
        def on_notify(m: str, p: dict[str, Any]) -> None:
            # phiên app-server này chỉ có MỘT lượt đăng nhập; notification có thể tới trước khi đọc xong loginId của phản hồi
            if m == "account/login/completed" and (p.get("loginId") is None or lg.get("native_id") in (None, p.get("loginId"))):
                self._finish(lg, bool(p.get("success")), p.get("error"))
                asyncio.ensure_future(self._close_login(lg))

        sess = await _AppServer.open(b, env=self._env("codex", lg["account_id"]), on_notify=on_notify)
        lg["sess"] = sess
        res = await sess.rpc.request("account/login/start", {"type": "chatgptDeviceCode" if lg["method"] == "device" else "chatgpt"},
                                     timeout=60) or {}
        lg["native_id"] = res.get("loginId")
        lg["url"] = res.get("verificationUrl") or res.get("authUrl")
        lg["code"] = res.get("userCode")
        if not lg["url"] and lg["state"] == "pending":
            raise HubError("codex không trả link đăng nhập")

    async def _grok_login(self, lg: dict[str, Any], b: str) -> None:
        proc = await asyncio.create_subprocess_exec(*exec_argv([b, "login", "--device-auth"]), stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                    env=self._env("grok", lg["account_id"], login=True), **no_window_kwargs())
        lg["proc"] = proc
        out: list[str] = []
        assert proc.stdout is not None

        async def read_until_code() -> None:
            while not (lg["url"] and lg["code"]):
                line = await proc.stdout.readline()
                if not line:
                    break
                text = _ANSI_RE.sub("", line.decode("utf-8", "replace"))
                out.append(text)
                if not lg["url"] and (u := _URL_RE.search(text)):
                    lg["url"] = u.group(0)
                if not lg["code"] and (c := _CODE_RE.search(text)):
                    lg["code"] = c.group(0)

        await asyncio.wait_for(read_until_code(), 60)
        if not lg["url"]:
            raise HubError("grok không in link đăng nhập: " + "".join(out)[-300:])

        async def wait_exit() -> None:
            rest = await proc.stdout.read()
            text = "".join(out) + _ANSI_RE.sub("", rest.decode("utf-8", "replace"))
            rc = await proc.wait()
            ok = rc == 0 and "signed in" in text.lower()
            self._finish(lg, ok, None if ok else text.strip()[-300:])

        lg["waiter"] = asyncio.ensure_future(wait_exit())

    async def _gemini_login(self, lg: dict[str, Any], b: str) -> None:
        """`gemini` tương tác trong PTY (`NO_BROWSER=true`, kiểu đăng nhập oauth-personal trong settings của home tài khoản): CLI in
        link Google (redirect codeassist.google.com, PKCE) rồi hỏi "Enter the authorization code". Người dán mã ở trang Cài đặt →
        `login_code` gõ vào PTY; xong khi `oauth_creds.json` xuất hiện (không đọc nội dung)."""
        from ..accounts.login import find_any_url, start_login

        from .gemini import NO_MCP_SENTINEL, _write_private, system_settings

        home = self._gemini_home(lg["account_id"])
        cfg = home / ".gemini"
        cfg.mkdir(parents=True, exist_ok=True)
        creds = cfg / "oauth_creds.json"
        # kiểu đăng nhập qua cài đặt HỆ THỐNG riêng của lượt (không ghi settings.json của người dùng/tài khoản); tắt hook/MCP/extension
        login_settings = self.root / "gemini-login-settings.json"
        self.root.mkdir(parents=True, exist_ok=True)
        _write_private(login_settings, json.dumps(system_settings(auth_type="oauth-personal", mcp_allowed=[NO_MCP_SENTINEL])))
        env = self._env("gemini", lg["account_id"])
        env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"] = str(login_settings)
        if lg.get("project"):
            env["GOOGLE_CLOUD_PROJECT"] = lg["project"]
        before = creds.stat().st_mtime if creds.exists() else None
        handle = await start_login(b, env, timeout=60, args=(), url_finder=find_any_url, what="gemini (đăng nhập Google)",
                                   cwd=str(home))
        lg.update(handle=handle, url=handle.url, needs_code=True)

        async def wait_creds() -> None:
            try:
                while lg["state"] == "pending":
                    if creds.exists() and (before is None or creds.stat().st_mtime > before):
                        self._finish(lg, True, None)
                        break
                    if handle._eof:
                        self._finish(lg, False, "gemini đã thoát trước khi lưu đăng nhập — bấm đăng nhập lại để lấy link mới")
                        break
                    await asyncio.sleep(0.5)
            finally:
                await self._close_login(lg)

        lg["waiter"] = asyncio.ensure_future(wait_creds())

    async def login_code(self, kind: Any, code: Any) -> dict[str, Any]:
        """Gemini: gõ mã người dán (từ trang Google sau khi đồng ý) vào `gemini` đang chờ. Mã KHÔNG vào audit (`code` bị gỡ)."""
        k = _kind(kind)
        lg = self.logins.get(k)
        if lg is None or lg["state"] != "pending" or lg.get("handle") is None:
            raise HubError("không có lượt đăng nhập đang chờ mã — bấm Đăng nhập để lấy link mới", code=-32602)
        c = str(code or "").strip()
        if not c or any(ch.isspace() for ch in c) or len(c) > 2048:
            raise HubError("mã không hợp lệ — chép nguyên mã trang Google hiện", code=-32602)
        if lg.get("code_sent"):
            raise HubError("đã gửi mã cho lượt này — chờ kết quả hoặc bấm đăng nhập lại", code=-32602)
        handle = lg["handle"]
        handle._type_code(c)
        await asyncio.sleep(0.3)
        handle._type_code("\r")
        lg["code_sent"] = True
        lg["needs_code"] = False
        return self._login_view(k) or {}

    def add_key(self, kind: Any, label: Any, api_key: Any, project: Any = None) -> dict[str, Any]:
        """Gemini: thêm tài khoản dùng khoá API (dự phòng khi không đăng nhập Google được). Khoá chỉ vào secret store."""
        k = _kind(kind)
        if k != "gemini":
            raise HubError("chỉ Gemini có tài khoản khoá API", code=-32602)
        lab = " ".join(str(label or "").split())[:LABEL_MAX]
        if not lab:
            raise HubError("cần tên tài khoản", code=-32602)
        key = str(api_key or "").strip()
        if not key or not re.fullmatch(r"[!-~]{20,256}", key):
            raise HubError("khoá API không hợp lệ", code=-32602)
        sec = getattr(self.hub, "secrets", None)
        if sec is None:
            raise HubError("hub chưa có kho secret", code=-32603)
        proj = valid_project(project)
        aid = f"a_{uuid.uuid4().hex[:8]}"
        sec.set(api_key_secret(aid), key)
        e = self._entry(k)
        e["accounts"].append({"id": aid, "label": lab, "auth": "api_key", "created_at": time.time(), **({"project": proj} if proj else {})})
        self._save_entry(k, e)
        self._kick(k, aid, force=True)
        return self.list(k)

    def _set_project(self, kind: str, acct_id: str, project: str | None) -> None:
        e = self._entry(kind)
        for a in e["accounts"]:
            if a.get("id") == acct_id:
                if project:
                    a["project"] = project
                else:
                    a.pop("project", None)
        self._save_entry(kind, e)

    async def _close_login(self, lg: dict[str, Any]) -> None:
        handle = lg.pop("handle", None)
        if handle is not None:
            await handle.close()
        sess = lg.pop("sess", None)
        if sess is not None:
            await sess.close()
        proc = lg.pop("proc", None)
        if proc is not None and proc.returncode is None:
            proc.kill()

    async def login_cancel(self, kind: Any, why: str = "người huỷ") -> dict[str, Any]:
        k = _kind(kind)
        lg = self.logins.pop(k, None)
        if lg is None:
            return {"ok": True}
        pending = lg["state"] == "pending"
        lg["state"] = "cancelled" if pending else lg["state"]
        if pending and lg.get("sess") is not None and lg.get("native_id"):
            try:
                await lg["sess"].rpc.request("account/login/cancel", {"loginId": lg["native_id"]}, timeout=10)
            except (RpcError, asyncio.TimeoutError):
                pass
        await self._close_login(lg)
        if pending:
            self._drop_new(lg)
        return {"ok": True, "cancelled": pending, "why": why}

    async def logout(self, kind: Any, acct_id: Any = None) -> dict[str, Any]:
        k = _kind(kind)
        if not acct_id:
            raise HubError("cần id tài khoản để đăng xuất", code=-32602)
        a = self._find(k, str(acct_id))
        if k == "gemini":
            return await self._gemini_logout(a)
        b = self.binary(k)
        if not b:
            raise HubError(f"chưa tìm thấy CLI `{k}`", code=-32602)
        code, out = await asyncio.to_thread(_run, [b, "logout"], 30, self._env(k, a["id"], login=True))
        if code != 0:
            raise HubError(f"{k} logout lỗi: {out.strip()[-300:]}")
        self._kick(k, a["id"], force=True)
        return self.list(k)

    async def _gemini_logout(self, a: dict[str, Any]) -> dict[str, Any]:
        """Xoá file phiên trong thư mục của tài khoản (Gemini không có lệnh logout headless); tài khoản khoá API — xoá khoá."""
        if a.get("auth") == "api_key":
            sec = getattr(self.hub, "secrets", None)
            if sec is not None:
                sec.delete(api_key_secret(a["id"]))
        else:
            cfg = self._gemini_home(a["id"]) / ".gemini"
            for name in GEMINI_CRED_FILES:
                try:
                    (cfg / name).unlink()
                except FileNotFoundError:
                    pass
        self._kick("gemini", a["id"], force=True)
        return self.list("gemini")


def _rmtree(path: Path) -> None:
    """rmtree chịu được file chỉ đọc (Windows: pack của git mà Codex clone vào CODEX_HOME mới) — bỏ cờ read-only rồi thử lại;
    lỗi còn lại bỏ qua (file đang bị giữ → `_rm_later`/`_gc` thử lần sau)."""
    import stat

    def onexc(func: Any, p: str, _exc: Any) -> None:
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    try:
        shutil.rmtree(path, onexc=onexc)  # Python ≥ 3.12
    except TypeError:  # pragma: no cover — Python cũ
        shutil.rmtree(path, onerror=lambda f, p, e: onexc(f, p, e))
    except OSError:
        pass


def _rm_later(path: Path, tries: int = 10, delay_s: float = 1.0) -> None:
    _rmtree(path)
    if not path.exists():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def retry() -> None:
        for _ in range(tries):
            await asyncio.sleep(delay_s)
            await asyncio.to_thread(_rmtree, path)
            if not path.exists():
                return

    loop.create_task(retry())


def _rate_view(rl: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(rl, dict):
        return None
    out: dict[str, Any] = {"plan": rl.get("planType"), "reached": rl.get("rateLimitReachedType")}
    for key in ("primary", "secondary"):
        w = rl.get(key)
        if isinstance(w, dict):
            out[key] = {"used_percent": w.get("usedPercent"), "window_mins": w.get("windowDurationMins"), "resets_at": w.get("resetsAt")}
    return out


def _run(argv: list[str], timeout: float, env: dict[str, str] | None = None) -> tuple[int, str]:
    try:
        r = subprocess.run(exec_argv(argv), capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL, env=env or {**os.environ, "GROK_DISABLE_AUTOUPDATER": "1"}, **no_window_kwargs())
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, str(e)
    return r.returncode, _ANSI_RE.sub("", (r.stdout or "") + (r.stderr or ""))


class _AppServer:
    """Phiên `codex app-server` ngắn (không thuộc run nào): initialize xong là dùng được `rpc`."""

    def __init__(self, proc: asyncio.subprocess.Process, rpc: RpcProc, pump: asyncio.Task) -> None:
        self.proc, self.rpc, self.pump = proc, rpc, pump

    @classmethod
    async def open(cls, binary: str, env: dict[str, str] | None = None, on_notify: Any = None) -> "_AppServer":
        proc = await asyncio.create_subprocess_exec(*exec_argv([binary, "app-server"]), stdin=asyncio.subprocess.PIPE,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                                                    limit=STREAM_LIMIT, env=env, **no_window_kwargs())

        async def no_requests(method: str, params: dict[str, Any], rid: Any) -> Any:
            raise RpcError(-32601, f"cfharness không xử lý {method} ở phiên tài khoản")

        rpc = RpcProc(proc, None, no_requests, on_notify or (lambda m, p: None))
        pump = asyncio.ensure_future(rpc.pump())
        self = cls(proc, rpc, pump)
        try:
            await rpc.request("initialize", {"clientInfo": {"name": "cfharness", "version": "1"}}, timeout=60)
            await rpc.notify("initialized", {})
        except BaseException:
            await self.close()
            raise
        return self

    async def close(self) -> None:
        self.rpc.close_stdin()
        try:
            await asyncio.wait_for(self.proc.wait(), 5)
        except asyncio.TimeoutError:
            from ..oscompat import kill_tree

            kill_tree(self.proc.pid) if IS_WINDOWS else self.proc.kill()
        self.pump.cancel()


MUTATING = ("runtime_account.login_start", "runtime_account.login_cancel", "runtime_account.logout", "runtime_account.use",
            "runtime_account.rm", "runtime_account.login_code", "runtime_account.add_key")


def _pop(p: dict[str, Any], key: str) -> Any:
    """Gỡ tham số bí mật khỏi params TRƯỚC khi `wrap_with_audit` ghi params (mã đăng nhập, khoá API không bao giờ vào audit)."""
    return p.pop(key, None) if isinstance(p, dict) else None


def register_rpc(daemon: Any) -> None:
    """RPC `runtime_account.*` (HUMAN_ONLY — auth.py). Ghi bọc audit; không tham số bí mật (hub không nhận token của CLI)."""
    from ..mcp_server.rpc import wrap_with_audit

    s = RuntimeAccounts(daemon.hub)
    daemon.hub.runtime_accounts = s  # type: ignore[attr-defined]
    methods = {
        "runtime_account.list": lambda p: s.list(p.get("kind")),
        "runtime_account.refresh": lambda p: s.refresh(p.get("kind"), p.get("id")),
        "runtime_account.detect": lambda p: s.detect(p.get("kind")),
        "runtime_account.login_start": lambda p: s.login_start(p.get("kind"), str(p.get("method") or "device"), p.get("id"),
                                                               p.get("label"), p.get("project")),
        "runtime_account.login_code": lambda p: s.login_code(p.get("kind"), _pop(p, "code")),
        "runtime_account.add_key": lambda p: s.add_key(p.get("kind"), p.get("label"), _pop(p, "api_key"), p.get("project")),
        "runtime_account.login_cancel": lambda p: s.login_cancel(p.get("kind")),
        "runtime_account.logout": lambda p: s.logout(p.get("kind"), p.get("id")),
        "runtime_account.use": lambda p: s.use(p.get("kind"), p.get("id")),
        "runtime_account.rm": lambda p: s.rm(p.get("kind"), p.get("id")),
    }
    for name in MUTATING:
        methods[name] = wrap_with_audit(daemon.hub, name, methods[name])
    daemon.methods.update(methods)
