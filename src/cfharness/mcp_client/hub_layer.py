"""MCP tầng hub (tầng 2) — server MCP do cfharness quản lý, dùng chung cho mọi tài khoản và mọi runtime (plan-parallel-perf-mcp-accounts §C).

Đảo một phần quyết định PR7 (chủ repo chốt Q2 2026-12-14): tầng 1 (server/connector trong cấu hình claude của tài khoản đang dùng) GIỮ
NGUYÊN; tầng 2 là bảng `hub_mcp` (migration v46), hub thêm vào `mcp.json` của run (0600, agent bị sandbox chặn đọc) sau khi
`secrets.resolve`. Vì `mcp.json` dùng chung cho mọi runtime, codex/grok nhận qua `rpcbase.hub_mcp_servers` — tự có MCP.

Quy tắc:
- env/headers/args/url CHỈ chứa `${SECRET}` hoặc chữ thường không bí mật — giá trị trông như secret (heuristic `secret_values`) bị TỪ CHỐI.
  OAuth dùng chung (mode=oauth) qua proxy theo run. OAuth riêng dùng `mode=accounts` → phát tán `claude mcp add --scope user` sang cấu hình claude
  của từng tài khoản (`sync_accounts`), mỗi tài khoản đăng nhập một lần; server `mode=accounts` KHÔNG nạp vào mcp.json.
- Server trỏ về CHÍNH hub (H-18: `cfharness mcp serve`, loopback cổng MCP/web của hub, tên dành riêng) bị từ chối khi thêm/sửa.
- Thiếu secret lúc spawn → bỏ server đó + event `mcp.hub_unavailable` (chỉ tên server + tên secret), run vẫn chạy.
- Trùng tên với server của tài khoản (run claude): tầng hub thắng — server tầng hub được nạp dưới tên `<tên>-cfh`, server tài khoản cùng
  tên bị gỡ khỏi ngữ cảnh (`--disallowedTools mcp__<tên>__*`). Không dùng chung tên vì mẫu chặn `mcp__<tên>__*` khớp cả tool của tầng hub.
- Run model local / `local_only`: chỉ server stdio có `local_ok`. Run kỹ thuật (review/eval/curator/graph_extract…) không nạp tầng 2.
- Ghi (thêm/sửa/xoá/bật/tắt/phát tán) = CHỈ người (`auth.HUMAN_ONLY`, không MANAGER_ALLOWED), audit; đọc danh sách: mọi người gọi đã
  xác thực (điều phối viên đọc được).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ..errors import Conflict, HubError, NotFound

if TYPE_CHECKING:
    from ..hub import Hub

log = logging.getLogger("cfharness.mcp_client.hub_layer")

RUNTIMES = ("claude", "codex", "grok", "gemini")
TRANSPORTS = ("stdio", "http", "sse")
MODES = ("run", "accounts", "oauth")
SCOPES = ("all", "agents")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
HEADER_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
CLASH_SUFFIX = "-cfh"
MAX_ARGS = 64
MAX_TEXT = 2000
FIELDS = ("transport", "command", "args", "url", "env", "headers", "scope", "agents", "runtimes", "mode", "local_ok", "require_approval",
          "enabled", "description")
JSON_FIELDS = ("args", "env", "headers", "agents", "runtimes")
BOOL_FIELDS = ("local_ok", "require_approval", "enabled")
SYNC_TIMEOUT_S = 60.0

# Runner của `claude mcp add` (phát tán sang tài khoản): (argv, env) → (mã thoát, đuôi stderr). Test thay bằng runner giả — không bao giờ
# chạy `claude` thật trong test.
Runner = Callable[[list[str], dict[str, str]], tuple[int, str]]


def _now() -> str:
    from ..store import now_iso

    return now_iso()


def _reserved(name: str) -> bool:
    from ..browser import CHROME_SERVER
    from .claude_source import is_hub_name

    return name in ("hub-self", "hub-guard", CHROME_SERVER) or is_hub_name(name) or name.lower().endswith(CLASH_SUFFIX)


def _bool(v: Any, key: str) -> bool:
    if isinstance(v, bool):
        return v
    if v in (0, 1):
        return bool(v)
    if isinstance(v, str) and v.strip().lower() in ("true", "false", "1", "0", "yes", "no", "on", "off"):
        return v.strip().lower() in ("true", "1", "yes", "on")
    raise HubError(f"{key} phải là true/false", code=-32602)


def _str_map(v: Any, key: str, key_re: re.Pattern[str]) -> dict[str, str]:
    if v in (None, ""):
        return {}
    if not isinstance(v, dict):
        raise HubError(f"{key} phải là object {{khoá: giá trị}}", code=-32602)
    out: dict[str, str] = {}
    for k, x in v.items():
        if not isinstance(k, str) or not key_re.match(k):
            raise HubError(f"{key}: khoá không hợp lệ {str(k)[:40]!r}", code=-32602)
        if not isinstance(x, (str, int, float)) or isinstance(x, bool):
            raise HubError(f"{key}.{k}: giá trị phải là chuỗi", code=-32602)
        s = str(x)
        if len(s) > MAX_TEXT or any(ord(c) < 32 for c in s):
            raise HubError(f"{key}.{k}: giá trị quá dài hoặc có ký tự điều khiển", code=-32602)
        out[k] = s
    return out


def _str_list(v: Any, key: str, *, item_re: re.Pattern[str] | None = None, limit: int = MAX_ARGS) -> list[str]:
    if v in (None, ""):
        return []
    if isinstance(v, str):
        v = [x.strip() for x in v.split(",") if x.strip()] if item_re is not None else [v]
    if not isinstance(v, list) or len(v) > limit:
        raise HubError(f"{key} phải là danh sách (≤ {limit} phần tử)", code=-32602)
    out = []
    for x in v:
        if not isinstance(x, (str, int, float)) or isinstance(x, bool):
            raise HubError(f"{key}: phần tử phải là chuỗi", code=-32602)
        s = str(x)
        if len(s) > MAX_TEXT or any(ord(c) < 32 for c in s) or (item_re is not None and not item_re.match(s)):
            raise HubError(f"{key}: phần tử không hợp lệ {s[:40]!r}", code=-32602)
        out.append(s)
    return out


def entry_of(row: dict[str, Any]) -> dict[str, Any]:
    """Dòng `hub_mcp` → mục `mcpServers` kiểu Claude (CHƯA thay `${SECRET}`)."""
    if row["transport"] == "stdio":
        e: dict[str, Any] = {"type": "stdio", "command": row["command"], "args": list(row.get("args") or [])}
        if row.get("env"):
            e["env"] = dict(row["env"])
        return e
    e = {"type": row["transport"], "url": row["url"]}
    if row.get("headers"):
        e["headers"] = dict(row["headers"])
    return e


def command_found(cmd: str | None) -> bool:
    """Lệnh stdio có chạy được trên máy này không (đường dẫn tuyệt đối tồn tại / tìm thấy trong PATH) — chỉ để CẢNH BÁO."""
    if not cmd:
        return False
    if os.path.isabs(os.path.expanduser(cmd)):
        return os.path.isfile(os.path.expanduser(cmd))
    return shutil.which(cmd) is not None


@dataclass
class RunTier2:
    """Kết quả nạp tầng 2 cho một run."""

    entries: dict[str, dict[str, Any]] = field(default_factory=dict)  # tên hiệu lực (có thể `<tên>-cfh`) → mục đã thay secret
    unavailable: list[dict[str, Any]] = field(default_factory=list)  # [{server, missing: [tên secret]}]
    shadowed: list[str] = field(default_factory=list)  # server TÀI KHOẢN cùng tên → --disallowedTools
    names: dict[str, str] = field(default_factory=dict)  # tên đăng ký → tên hiệu lực


class HubMcpService:
    """`hub.hub_mcp` — CRUD + kiểm hợp lệ + nạp cho run + phát tán sang tài khoản."""

    def __init__(self, hub: "Hub") -> None:
        self.hub = hub
        self._approval_cache: frozenset[str] | None = None

    # ------------------------------------------------------------------ đọc
    @property
    def conn(self) -> Any:
        return self.hub.store.conn

    def _has_table(self) -> bool:
        return self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hub_mcp'").fetchone() is not None

    @staticmethod
    def _row(r: Any) -> dict[str, Any]:
        d = dict(r)
        for k in JSON_FIELDS:
            try:
                d[k] = json.loads(d.get(k) or ("{}" if k in ("env", "headers") else "[]"))
            except (TypeError, ValueError):
                d[k] = {} if k in ("env", "headers") else []
        for k in BOOL_FIELDS:
            d[k] = bool(d.get(k))
        d.pop("id", None)
        return d

    def list(self) -> list[dict[str, Any]]:
        if not self._has_table():
            return []
        return [self._row(r) for r in self.conn.execute("SELECT * FROM hub_mcp ORDER BY name")]

    def get(self, name: str) -> dict[str, Any]:
        r = self.conn.execute("SELECT * FROM hub_mcp WHERE name=?", (str(name),)).fetchone()
        if r is None:
            raise NotFound(f"không có MCP tầng hub '{name}'")
        return self._row(r)

    def view(self, row: dict[str, Any]) -> dict[str, Any]:
        """Dòng cho RPC/UI: cấu hình như đã lưu (chỉ `${SECRET}` + chữ thường) + secret thiếu + lệnh có trên máy không. Không bao giờ giá
        trị secret."""
        from ..secrets import refs_in

        refs = sorted(refs_in(entry_of(row)))
        secrets = getattr(self.hub, "secrets", None)
        missing = [n for n in refs if secrets is None or secrets.lookup(n) is None]
        return {**row, "connection": self.hub.shared_oauth.view(row), "secrets": refs, "missing_secrets": missing,
                "command_found": command_found(row.get("command")) if row["transport"] == "stdio" else None}

    # ------------------------------------------------------------------ kiểm hợp lệ
    def validate(self, spec: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """spec (đủ trường) → (dòng sạch, cảnh báo). Lỗi → HubError (mã -32602). Không bao giờ đưa giá trị vào thông báo lỗi."""
        from ..secrets import NAME_RE as SECRET_NAME_RE, refs_in
        from .secret_values import _Extractor

        warnings: list[str] = []
        name = str(spec.get("name") or "").strip()
        if not NAME_RE.match(name):
            raise HubError("tên MCP chỉ gồm chữ/số/'-'/'_' (≤ 64 ký tự, bắt đầu bằng chữ/số)", code=-32602)
        if _reserved(name):
            raise HubError(f"tên '{name}' dành riêng cho hub (hub-self/hub-guard/Chrome/tên của hub/đuôi {CLASH_SUFFIX})", code=-32602)
        tr = str(spec.get("transport") or ("http" if spec.get("url") and not spec.get("command") else "stdio")).lower()
        if tr == "streamable-http":
            tr = "http"
        if tr not in TRANSPORTS:
            raise HubError(f"transport phải là {'|'.join(TRANSPORTS)}", code=-32602)
        args = _str_list(spec.get("args"), "args")
        env = _str_map(spec.get("env"), "env", ENV_KEY_RE)
        headers = _str_map(spec.get("headers"), "headers", HEADER_KEY_RE)
        command = str(spec.get("command") or "").strip() or None
        url = str(spec.get("url") or "").strip() or None
        if tr == "stdio":
            if not command:
                raise HubError("server stdio cần `command`", code=-32602)
            if url or headers:
                raise HubError("server stdio không có url/headers", code=-32602)
            if "${" in command or len(command) > 1000 or any(ord(c) < 32 for c in command):
                raise HubError("command không hợp lệ (không chứa ${…}, không ký tự điều khiển)", code=-32602)
            if not command_found(command):
                warnings.append(f"lệnh '{command}' không có trên máy này (PATH của daemon) — server sẽ không khởi động được cho tới khi cài")
        else:
            if not url or not url.lower().startswith(("http://", "https://")):
                raise HubError("server http/sse cần `url` http(s)://", code=-32602)
            if command or args or env:
                raise HubError("server http/sse không có command/args/env", code=-32602)
            from urllib.parse import urlsplit

            try:
                parts = urlsplit(url)
                _ = parts.port
            except ValueError:
                raise HubError("url không hợp lệ", code=-32602) from None
            if parts.username or parts.password:
                raise HubError("url không được chứa user:mật khẩu — dùng header với ${SECRET}", code=-32602)
            if len(url) > MAX_TEXT or any(ord(c) < 33 for c in url):
                raise HubError("url quá dài hoặc có khoảng trắng/ký tự điều khiển", code=-32602)
        # H-18: server trỏ về CHÍNH hub (lệnh `cfharness mcp serve`, loopback cổng MCP HTTP của hub / cổng web)
        from ..guard.service import is_hub_mcp_config
        from .claude_source import config_port

        if is_hub_mcp_config(entry_of({"transport": tr, "command": command, "args": args, "url": url, "env": env, "headers": headers}),
                             config_port(self.hub)) or self._hub_web_url(url):
            raise HubError("server trỏ về CHÍNH hub — agent không được điều khiển hub qua MCP (dùng hub-self của run)", code=-32602)
        # giá trị trông như secret → TỪ CHỐI (chỉ nêu khoá, không bao giờ giá trị)
        ex = _Extractor("x")
        bad: list[str] = []
        for k, v in env.items():
            if ex.kv(k, v) != v:
                bad.append(f"env.{k}")
        for k, v in headers.items():
            if ex.kv(k, v) != v:
                bad.append(f"headers.{k}")
        if ex.args(args) != args:
            bad.append("args")
        if url and ex.url(url) != url:
            bad.append("url (query)")
        if bad:
            raise HubError("giá trị trông như secret ở " + ", ".join(bad) + " — lưu bằng `cfharness secret set <TÊN>` rồi dùng ${TÊN}; "
                           "hub không giữ secret dạng rõ trong cấu hình MCP", code=-32602, data={"fields": bad})
        draft = {"transport": tr, "command": command, "args": args, "url": url, "env": env, "headers": headers}
        for ref in sorted(refs_in(entry_of(draft))):
            if not SECRET_NAME_RE.match(ref):
                raise HubError(f"tham chiếu secret không hợp lệ ${{{ref[:40]}}} — tên secret chỉ gồm A-Z, 0-9, _", code=-32602)
        scope = str(spec.get("scope") or "all")
        if scope not in SCOPES:
            raise HubError("scope phải là all|agents", code=-32602)
        agents = _str_list(spec.get("agents"), "agents", item_re=AGENT_ID_RE, limit=200)
        if scope == "agents" and not agents:
            raise HubError("scope=agents cần danh sách agents", code=-32602)
        if scope == "all":
            agents = []
        runtimes = _str_list(spec.get("runtimes") if spec.get("runtimes") not in (None, "", []) else list(RUNTIMES), "runtimes",
                             item_re=re.compile(r"^[a-z]+$"), limit=8)
        if not runtimes or any(r not in RUNTIMES for r in runtimes):
            raise HubError(f"runtimes ⊂ {{{','.join(RUNTIMES)}}}", code=-32602)
        mode = str(spec.get("mode") or "run")
        if mode not in MODES:
            raise HubError("mode phải là run|accounts|oauth", code=-32602)
        if mode == "oauth":
            from .oauth_http import endpoint

            if tr != "http" or not url or headers or refs_in(url):
                raise HubError("OAuth dùng chung cần URL Streamable HTTP cố định, không kèm header hay secret.", code=-32602)
            endpoint(url, url)
        local_ok = _bool(spec.get("local_ok", False), "local_ok")
        if local_ok and tr != "stdio":
            raise HubError("local_ok chỉ dành cho server stdio chạy trên máy (run local_only không gửi dữ liệu ra ngoài)", code=-32602)
        if mode == "accounts":
            if refs_in(entry_of(draft)):
                raise HubError("mode=accounts không phát tán ${SECRET} sang cấu hình claude của tài khoản (secret sẽ nằm dạng rõ ở đó) — "
                               "dùng mode=run", code=-32602)
            if runtimes != ["claude"]:
                runtimes = ["claude"]  # chỉ claude đọc cấu hình tài khoản
        desc = str(spec.get("description") or "").strip()[:300] or None
        row = {"name": name, **draft, "scope": scope, "agents": agents, "runtimes": runtimes, "mode": mode, "local_ok": local_ok,
               "require_approval": _bool(spec.get("require_approval", False), "require_approval"),
               "enabled": _bool(spec.get("enabled", True), "enabled"), "description": desc}
        return row, warnings

    def _hub_web_url(self, url: str | None) -> bool:
        if not url:
            return False
        from urllib.parse import urlsplit

        try:
            u = urlsplit(url)
            host, port = (u.hostname or "").lower(), u.port or (443 if u.scheme == "https" else 80)
        except ValueError:
            return True
        if host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "cfharness.localhost"):
            return False
        try:
            web = int(self.hub.config.get("web.port") or 8765)
        except (KeyError, TypeError, ValueError):
            web = 8765
        return port == web

    # ------------------------------------------------------------------ ghi (CHỈ người — RPC HUMAN_ONLY + cổng service)
    def _write(self, row: dict[str, Any], *, insert: bool, created_by: str | None = None) -> None:
        vals = {k: (json.dumps(row[k], ensure_ascii=False) if k in JSON_FIELDS else int(row[k]) if k in BOOL_FIELDS else row[k]) for k in FIELDS}
        now = _now()
        if insert:
            cols = ["name", *FIELDS, "created_by", "created_at", "updated_at"]
            self.conn.execute(f"INSERT INTO hub_mcp ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                              (row["name"], *vals.values(), created_by, now, now))
        else:
            self.conn.execute(f"UPDATE hub_mcp SET {','.join(f'{k}=?' for k in FIELDS)}, updated_at=? WHERE name=?",
                              (*vals.values(), now, row["name"]))
        self._approval_cache = None

    def add(self, spec: dict[str, Any], *, created_by: str | None = None) -> dict[str, Any]:
        from ..auth import require_human

        require_human("thêm MCP tầng hub")
        row, warnings = self.validate(spec)
        if self.conn.execute("SELECT 1 FROM hub_mcp WHERE name=?", (row["name"],)).fetchone():
            raise Conflict(f"đã có MCP tầng hub '{row['name']}'")
        self._write(row, insert=True, created_by=created_by)
        return {"name": row["name"], "server": self.view(self.get(row["name"])), "warnings": warnings}

    def update(self, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        from ..auth import require_human

        require_human("sửa MCP tầng hub")
        cur = self.get(name)
        spec = {**{k: cur[k] for k in FIELDS}, **{k: v for k, v in patch.items() if k in FIELDS}, "name": name}
        if patch.get("transport") and patch["transport"] != cur["transport"]:  # đổi kiểu: bỏ trường của kiểu cũ người không gửi lại
            for k in (("url", "headers") if patch["transport"] == "stdio" else ("command", "args", "env")):
                if k not in patch:
                    spec[k] = None
        row, warnings = self.validate(spec)
        self.hub.shared_oauth.invalidate(name, forget=cur["mode"] != row["mode"] or cur["url"] != row["url"])
        self._write(row, insert=False)
        return {"name": name, "server": self.view(self.get(name)), "warnings": warnings}

    def remove(self, name: str) -> dict[str, Any]:
        from ..auth import require_human

        require_human("xoá MCP tầng hub")
        self.get(name)
        self.hub.shared_oauth.invalidate(name, forget=True)
        self.conn.execute("DELETE FROM hub_mcp WHERE name=?", (str(name),))
        self._approval_cache = None
        from .hub_login import forget

        forget(self.hub, str(name))
        return {"name": name, "removed": True}

    def set_enabled(self, name: str, on: bool) -> dict[str, Any]:
        from ..auth import require_human

        require_human("bật/tắt MCP tầng hub")
        self.get(name)
        self.hub.shared_oauth.invalidate(name, forget=False)
        self.conn.execute("UPDATE hub_mcp SET enabled=?, updated_at=? WHERE name=?", (int(bool(on)), _now(), str(name)))
        self._approval_cache = None
        return {"name": name, "enabled": bool(on)}

    # ------------------------------------------------------------------ nạp cho run
    def rows_for_run(self, agent: dict[str, Any], *, local: bool) -> list[dict[str, Any]]:
        """Server `mode=run|oauth` đang bật, áp cho agent (scope) + runtime của agent; run local → chỉ stdio `local_ok`."""
        rt = str(agent.get("runtime") or "claude")
        out = []
        for row in self.list():
            if not row["enabled"] or row["mode"] not in ("run", "oauth") or rt not in row["runtimes"]:
                continue
            if row["scope"] == "agents" and agent.get("id") not in row["agents"]:
                continue
            if local and not (row["transport"] == "stdio" and row["local_ok"]):
                continue
            out.append(row)
        return out

    def for_run(self, agent: dict[str, Any], *, local: bool, run_id: str | None = None, account_names: set[str] | frozenset[str] = frozenset()) -> RunTier2:
        """Mục tầng 2 cho mcp.json của run: thay `${SECRET}` (thiếu → bỏ server + ghi vào `unavailable`), trùng tên server tài khoản
        (`account_names`, chỉ run claude) → nạp dưới tên `<tên>-cfh` + server tài khoản vào `shadowed`."""
        from ..secrets import SecretMissing
        from .claude_source import tool_server_name

        res = RunTier2()
        secrets = getattr(self.hub, "secrets", None)
        acct = {tool_server_name(n) for n in account_names}
        for row in self.rows_for_run(agent, local=local):
            entry = entry_of(row)
            try:
                if row["mode"] == "oauth":
                    oauth = self.hub.shared_oauth
                    state = oauth.view(row)
                    if (not run_id or not oauth.proxy.base or not state["linked"]
                            or state["status"] == "expired" and not state.get("refreshable")):
                        res.unavailable.append({"server": row["name"], "reason": "oauth_unavailable", "missing": []})
                        continue
                    resolved = oauth.proxy.register(run_id, row)
                else:
                    resolved = secrets.resolve(entry) if secrets is not None else entry
            except SecretMissing:
                res.unavailable.append({"server": row["name"], "missing": secrets.missing(entry) if secrets is not None else []})
                continue
            eff = row["name"]
            if tool_server_name(eff) in acct:
                res.shadowed.append(next(n for n in account_names if tool_server_name(n) == tool_server_name(eff)))
                eff = f"{eff}{CLASH_SUFFIX}"
            res.entries[eff] = resolved
            res.names[row["name"]] = eff
        return res

    def approval_names(self) -> frozenset[str]:
        """Tên server (dạng trong tên tool, cả tên `<tên>-cfh`) người đánh dấu `require_approval` — guard giữ chờ người
        (`mcp_require_approval`). Nhớ tới lần ghi kế tiếp."""
        if self._approval_cache is None:
            from .claude_source import tool_server_name

            names: set[str] = set()
            try:
                for row in self.list():
                    if row["enabled"] and row["require_approval"]:
                        names |= {tool_server_name(row["name"]), tool_server_name(row["name"] + CLASH_SUFFIX)}
            except Exception:  # fail-closed: không đọc được bảng → không có luật thêm (tool MCP vẫn qua guard như thường)
                log.debug("không đọc được hub_mcp cho guard", exc_info=True)
                return frozenset()
            self._approval_cache = frozenset(names)
        return self._approval_cache

    # ------------------------------------------------------------------ phát tán sang tài khoản (server OAuth, `mode=accounts`)
    def _targets(self) -> list[dict[str, Any]]:
        """[{id|None, label, config_dir|None}] — cấu hình mặc định + mỗi tài khoản token ĐÃ có thư mục cấu hình riêng."""
        from . import claude_source as cs

        out = []
        for a in cs.list_accounts(self.hub).get("accounts") or []:
            if a.get("inherits_default"):
                continue
            cdir = None if a.get("id") is None else str(Path(str(a.get("config_path") or "")).parent)
            out.append({"id": a.get("id"), "label": a.get("label"), "config_dir": cdir,
                        "servers": {s.get("name") for s in a.get("servers") or []}, "error": a.get("error")})
        return out

    def matrix(self) -> dict[str, Any]:
        """Ma trận server × tài khoản: server tầng hub có trong cấu hình claude của tài khoản chưa (`present`/`missing`), `logged_in` khi
        đã đăng nhập OAuth qua popup của hub (mcp_client/hub_login.py — dấu, không chạy `claude` để kiểm)."""
        from .hub_login import recorded

        targets = self._targets()
        logged = recorded(self.hub)
        rows = []
        for row in self.list():
            if row["mode"] != "accounts":
                continue
            cells: dict[str, str] = {}
            for t in targets:
                aid = str(t["id"] or "default")
                if row["name"] not in t["servers"]:
                    cells[aid] = "missing"
                else:  # "logged_in" = đã đăng nhập qua popup của hub (dấu hub_state; đăng nhập ngoài hub vẫn hiện "present")
                    cells[aid] = "logged_in" if aid in (logged.get(row["name"]) or {}) else "present"
            rows.append({"server": row["name"], "enabled": row["enabled"], "accounts": cells})
        return {"accounts": [{"id": str(t["id"] or "default"), "label": t["label"]} for t in targets], "servers": rows}

    @staticmethod
    def add_argv(binary: str, row: dict[str, Any]) -> list[str]:
        """`claude mcp add --scope user …` cho một server (không có ${SECRET} — `mode=accounts` đã kiểm)."""
        argv = [binary, "mcp", "add", "--scope", "user"]
        if row["transport"] == "stdio":
            for k, v in (row.get("env") or {}).items():
                argv += ["-e", f"{k}={v}"]
            return argv + [row["name"], "--", row["command"], *(row.get("args") or [])]
        argv += ["--transport", row["transport"]]
        for k, v in (row.get("headers") or {}).items():
            argv += ["-H", f"{k}: {v}"]
        return argv + [row["name"], row["url"]]

    def _default_runner(self, argv: list[str], env: dict[str, str]) -> tuple[int, str]:  # pragma: no cover — chạy claude thật
        from ..oscompat import exec_argv, no_window_kwargs

        try:
            p = subprocess.run(exec_argv(argv), env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=SYNC_TIMEOUT_S,
                               **no_window_kwargs())
        except (OSError, subprocess.SubprocessError) as e:
            return 127, type(e).__name__
        return p.returncode, (p.stderr or b"").decode("utf-8", "replace").strip()[-300:]

    def sync_plan(self, name: str) -> dict[str, Any]:
        """Kế hoạch phát tán server `mode=accounts` (đọc DB/cấu hình — chạy trên luồng của daemon): mỗi tài khoản → `present` hoặc lệnh
        `claude mcp add --scope user` với CLAUDE_CONFIG_DIR của tài khoản (cấu hình mặc định = không đặt)."""
        from ..auth import require_human

        require_human("phát tán MCP sang tài khoản")
        row = self.get(name)
        if row["mode"] != "accounts":
            raise HubError("chỉ server mode=accounts mới phát tán sang tài khoản (server mode=run hub tự nạp vào mỗi run)", code=-32602)
        if not row["enabled"]:
            raise HubError(f"MCP '{name}' đang tắt — bật trước khi phát tán", code=-32602)
        from ..runtime.claude_cli import child_env

        claude_cfg = dict((self.hub.config.data.get("runtime") or {}).get("claude") or {})
        binary = str(claude_cfg.get("binary") or "claude")
        steps: list[dict[str, Any]] = []
        for t in self._targets():
            aid = str(t["id"] or "default")
            if name in t["servers"]:
                steps.append({"account": aid, "present": True})
                continue
            env = child_env(claude_cfg)
            env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
            if t["config_dir"]:
                env["CLAUDE_CONFIG_DIR"] = t["config_dir"]
            else:
                env.pop("CLAUDE_CONFIG_DIR", None)
            steps.append({"account": aid, "argv": self.add_argv(binary, row), "env": env})
        return {"name": name, "steps": steps}

    def sync_run(self, plan: dict[str, Any], *, runner: Runner | None = None) -> dict[str, Any]:
        """Chạy kế hoạch (`claude mcp add` từng tài khoản — chạy được trong thread, không đụng DB). Lỗi theo tài khoản, không ném."""
        from ..redact import redact

        run = runner or self._default_runner
        results = []
        for st in plan["steps"]:
            if st.get("present"):
                results.append({"account": st["account"], "status": "present"})
                continue
            rc, err = run(st["argv"], st["env"])
            results.append({"account": st["account"], "status": "added" if rc == 0 else "error",
                            **({} if rc == 0 else {"error": str(redact(err))[:300]})})
        return {"name": plan["name"], "results": results}

    def sync_accounts(self, name: str, *, runner: Runner | None = None) -> dict[str, Any]:
        return self.sync_run(self.sync_plan(name), runner=runner)


def attach(hub: "Hub") -> None:
    hub.hub_mcp = HubMcpService(hub)  # type: ignore[attr-defined]


__all__ = ["CLASH_SUFFIX", "HubMcpService", "RUNTIMES", "RunTier2", "attach", "command_found", "entry_of"]
