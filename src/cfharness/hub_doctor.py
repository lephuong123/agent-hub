"""`cfharness hub doctor` — kiểm hub SAU khi nhập từ máy khác (PR5 của docs/dev-notes/plan-hub-clone.md §7). CHỈ ĐỌC + gợi ý lệnh; chạy
được nhiều lần; chạy được khi daemon DỪNG (đọc hub.db ở chế độ chỉ đọc, config.yaml, TÊN secret — không bao giờ đọc giá trị secret).

Kiểm: `claude` trên PATH + phiên bản so `runtime.claude.tested_versions` + đăng nhập (secret `CLAUDE_CODE_OAUTH_TOKEN`/`CLAUDE_ACCT_*`, cờ
`auth_block`; `--probe` mới chạy `claude auth status` — không bao giờ gọi model), `${NAME}` trong config.yaml + cấu hình MCP có secret/env,
MCP (server gán thiếu trong cấu hình claude của tài khoản đang dùng / cần đăng nhập theo lần kiểm gần nhất), Telegram/Slack bật + có token,
thư mục chung Không gian số (filehub: cần dán khoá cổng sau nhập, thư mục đồng bộ cũ cần chuyển, cổng thiếu khoá), repo workspace (có chưa, HEAD khớp
`repos.json` của gói), agent bị tạm dừng vì thiếu workspace, lịch đang tạm dừng (clone), việc viết lại
tri thức còn dở (`import_followups`), `imported_from`/`cloned_from`/`migrated_to`, tự khởi động (gợi ý đúng OS), `cfharness[vector]`,
`pdftoppm` (poppler, cảnh báo — `tools.poppler_path`, pdf_support.py),
quyền file (POSIX), dung lượng HUB_HOME theo mục cấp 1 + thư mục làm việc dọn được (`housekeeping.py` — chỉ báo; dọn = `--cleanup`,
cần daemon, RPC `hub.cleanup`). Kết quả `{ok, home, checks[{id, check, ok, level ok|info|warning|error, detail, fix?}], summary}`.

RPC `hub.doctor {}` (HUMAN_ONLY: lộ đường dẫn/tên secret/repo của người; chỉ đọc, không audit) — cho web PR6; không probe mạng trong RPC.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

log = logging.getLogger("cfharness.hub_doctor")

if TYPE_CHECKING:
    from .daemon import Daemon
    from .paths import HubPaths

REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class _Checks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, cid: str, check: str, ok: bool, detail: str, level: str = "error", fix: str | None = None) -> None:
        self.items.append({"id": cid, "check": check, "ok": bool(ok), "level": "ok" if ok and level != "info" else level, "detail": detail,
                           "fix": None if ok else fix})


def _ro(db: Path) -> sqlite3.Connection | None:
    if not db.is_file():
        return None
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        c.row_factory = sqlite3.Row
        c.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return c
    except sqlite3.Error:
        return None


def _state(c: sqlite3.Connection | None, key: str) -> Any:
    if c is None:
        return None
    try:
        r = c.execute("SELECT value FROM hub_state WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else None
    except (sqlite3.Error, ValueError):
        return None


def _tables(c: sqlite3.Connection | None) -> set[str]:
    if c is None:
        return set()
    return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _secret_names(home: Path) -> set[str]:
    from .secrets import NAME_RE

    try:
        return {n for n in os.listdir(home / "secrets") if NAME_RE.match(n) and (home / "secrets" / n).is_file()}
    except OSError:
        return set()


def run(paths: "HubPaths", *, probe: bool = False, claude_binary: str | None = None) -> dict[str, Any]:
    """Chạy mọi kiểm tra. `probe` = chạy `claude auth status` / kiểm connector (không bao giờ gọi model)."""
    from .config import HubConfig

    ck = _Checks()
    home = paths.home
    try:
        cfg = HubConfig(paths.config).data
    except Exception as e:  # best-effort: lỗi được báo trong kết quả doctor
        cfg = {}
        ck.add("config", "config.yaml", False, f"không đọc được: {e}", fix=f"sửa {paths.config}")
    c = _ro(paths.db)
    try:
        if c is None:
            ck.add("hub_db", "hub.db", False, f"không có/không mở được {paths.db}", fix="cfharness hub import <gói> hoặc cfharness daemon start")
        secrets = _secret_names(home)
        _claude(ck, cfg, secrets, c, probe=probe, binary=claude_binary, home=home)
        _secret_refs(ck, paths, c, secrets)
        if c is not None:
            _import_mcp_claude(ck, c, home)
            _hub_mcp(ck, c, secrets)
        _channels(ck, cfg, secrets)
        _unreachable_chats(ck, cfg, c)
        _filehub(ck, cfg, c, home)
        _repos(ck, c)
        _schedules(ck, c)
        _followups(ck, c)
        _origin(ck, c)
        _daemon(ck, paths)
        _autostart(ck, paths)
        _vector(ck, cfg)
        _poppler(ck, cfg)
        _office(ck, cfg)
        _ollama(ck, cfg, c, probe=probe, home=home)
        _ollama_fallback(ck, c)
        _perms(ck, paths)
        hk = _housekeeping(ck, paths, c)
        recent = _recent_errors(ck, paths)
    finally:
        if c is not None:
            c.close()
    errs = sum(1 for x in ck.items if x["level"] == "error")
    warns = sum(1 for x in ck.items if x["level"] == "warning")
    return {"ok": errs == 0, "home": str(home), "checks": ck.items, "summary": {"errors": errs, "warnings": warns, "total": len(ck.items)},
            "housekeeping": hk, "recent_errors": recent}


# ============================================================================ từng nhóm
def _claude(ck: _Checks, cfg: dict[str, Any], secrets: set[str], c: sqlite3.Connection | None, *, probe: bool, binary: str | None,
            home: Path | None = None) -> None:
    ccfg = ((cfg.get("runtime") or {}).get("claude") or {}) if cfg else {}
    b = binary or ccfg.get("binary") or "claude"
    path = shutil.which(b)
    ck.add("claude_path", "claude trên PATH", bool(path), path or f"không tìm thấy `{b}`",
           fix="cài Claude Code CLI (https://docs.claude.com/claude-code) rồi `claude auth login`")
    if path:
        from .runtime.claude_cli import claude_version

        v = claude_version(path, 0)
        tested = [str(x) for x in ccfg.get("tested_versions") or []]
        ok = bool(v) and v in tested
        ck.add("claude_version", "phiên bản claude", ok, f"{v or '?'} (đã kiểm: {', '.join(tested) or '—'})" + ("" if ok else " — chưa kiểm với hub"),
               "warning", fix="dùng phiên bản trong runtime.claude.tested_versions, hoặc chạy thử một run rồi theo dõi `cfharness doctor`")
    tok = "CLAUDE_CODE_OAUTH_TOKEN" in secrets
    accts = sorted(n for n in secrets if n.startswith("CLAUDE_ACCT_"))
    blocked = _state(c, "auth_block")
    # hub KHÔNG BAO GIỜ dùng đăng nhập sẵn của máy (bỏ 2026-12-20, docs/dev-notes/retire-machine-login.md) → không chạy
    # `claude auth status` với cấu hình mặc định: chỉ token của tài khoản Đang dùng (secret CLAUDE_CODE_OAUTH_TOKEN) mới tính
    add_fix = "web hub › Cài đặt › Tài khoản AI › Thêm tài khoản (hoặc `cfharness account login <tên>`) rồi bấm Dùng"
    if blocked:
        ck.add("claude_login", "đăng nhập claude", False, "hub đang chặn spawn vì tài khoản Claude đang dùng mất đăng nhập",
               fix="cfharness account login <tên> / cfharness account use <id> rồi cfharness doctor")
    elif tok:
        ck.add("claude_login", "đăng nhập claude", True, "token của tài khoản đang dùng trong secret store" + (f" ({len(accts)} tài khoản)" if accts else ""))
    elif accts:
        ck.add("claude_login", "đăng nhập claude", False, f"có {len(accts)} tài khoản nhưng chưa tài khoản nào đang dùng — run cloud bị chặn",
               fix="cfharness account list rồi cfharness account use <id>")
    else:
        ck.add("claude_login", "đăng nhập claude", False, "chưa có tài khoản Claude — hub không dùng đăng nhập sẵn của máy, run cloud bị chặn",
               fix=add_fix)
    _connectors(ck, cfg, c, probe=probe, path=path, tok=bool(tok or accts), home=home)


def _connector_users(cfg: dict[str, Any], c: sqlite3.Connection | None) -> list[str]:
    """Agent (và điều phối viên) có connector claude.ai người cho phép."""
    out: list[str] = []
    if (((cfg.get("manager") or {}).get("capabilities") or {}).get("connectors")):
        out.append("(điều phối viên)")
    if (cfg.get("connectors") or {}).get("auto"):  # connectors.auto (mặc định bật): mọi run làm việc của agent dùng connector
        out.append("(connectors.auto)")
    if c is not None and "agents" in _tables(c):
        for r in c.execute("SELECT id, tool_policy FROM agents WHERE deleted_at IS NULL"):
            try:
                tp = json.loads(r["tool_policy"] or "{}")
            except ValueError:
                continue
            if isinstance(tp, dict) and tp.get("connectors"):
                out.append(str(r["id"]))
    return out


def _connector_account(c: sqlite3.Connection | None, home: Path | None) -> tuple[str, Path | None]:
    """(nhãn tài khoản đang dùng, thư mục cấu hình claude riêng | None) theo con trỏ `claude_account_active` (doctor không đọc giá
    trị secret nên không so token): tài khoản token → `HUB_HOME/claude-config/<id>/`; chưa có tài khoản → (nhãn "chưa có tài khoản",
    None) — hub không dùng phiên claude.ai của máy (bỏ "Đăng nhập của máy" 2026-12-20)."""
    from .accounts import claude_config

    aid = _state(c, "claude_account_active")
    d = claude_config.account_dir(home, str(aid)) if (home is not None and isinstance(aid, str)) else None
    return (str(aid) if d is not None else "chưa có tài khoản"), d


def _connectors(ck: _Checks, cfg: dict[str, Any], c: sqlite3.Connection | None, *, probe: bool, path: str | None, tok: bool,
                home: Path | None = None) -> None:
    """Token `setup-token` không nạp connector claude.ai → run có connector cần phiên claude.ai của TÀI KHOẢN ĐANG DÙNG (tài khoản
    token: thư mục cấu hình riêng; chưa có tài khoản → không có connector) — docs/dev-notes/manager-connectors.md,
    `runtime.claude.connectors_auth`. `connectors.auto` tính là "đang dùng connector"."""
    users = _connector_users(cfg, c)
    if not users:
        return
    who = ", ".join(users[:5]) + ("…" if len(users) > 5 else "")
    mode = str(((cfg.get("runtime") or {}).get("claude") or {}).get("connectors_auth") or "auto")
    acct, cdir = _connector_account(c, home)
    fix = ("web hub › Cài đặt › Tài khoản Claude › «Gắn connector» ở tài khoản đang dùng (hoặc `cfharness account connector "
           f"{acct if cdir is not None else '<id>'} login`), rồi kết nối connector trên claude.ai → Settings → Connectors")
    if mode == "token":
        ck.add("claude_connectors", "connector claude.ai", False, f"{who}: runtime.claude.connectors_auth=token — token setup-token không nạp connector",
               "warning", fix="cfharness config set runtime.claude.connectors_auth auto")
        return
    if cdir is None:  # chưa có tài khoản Đang dùng → không có phiên claude.ai nào (không dùng phiên của máy)
        ck.add("claude_connectors", "connector claude.ai", False, f"{who}: chưa có tài khoản Claude đang dùng — connector không nạp",
               "warning", fix=fix)
        return
    if not (probe and path):
        if tok:
            ck.add("claude_connectors", "connector claude.ai", True, f"{who}: cần phiên claude.ai của tài khoản {acct} — chạy --probe để kiểm", "warning")
        return
    if cdir is not None and not cdir.is_dir():
        ck.add("claude_connectors", "connector claude.ai", False, f"{who}: tài khoản {acct} CHƯA gắn connector — connector sẽ không nạp",
               "warning", fix=fix)
        return
    if cdir is not None:
        from .accounts import claude_config

        if not claude_config.shared(cdir):  # run dựng lại symlink trước khi dùng; vẫn không phải symlink → run rơi về token
            ck.add("claude_connectors", "connector claude.ai", False,
                   f"{who}: thư mục cấu hình của tài khoản {acct} không dùng chung session (projects không phải symlink) — run connector "
                   "chạy bằng token (connector.auth_fallback config_dir_unshared)", "warning",
                   fix=f"tạo symlink {cdir}/projects → {claude_config.default_home()}/projects (Windows: bật Developer Mode / quyền tạo symlink)")
            return
    try:
        from .oscompat import exec_argv, no_window_kwargs
        from .runtime.claude_cli import OAUTH_TOKEN_SECRET, child_env

        env = child_env((cfg.get("runtime") or {}).get("claude") or {})
        env.pop(OAUTH_TOKEN_SECRET, None)
        if cdir is not None:
            env["CLAUDE_CONFIG_DIR"] = str(cdir)
        r = subprocess.run(exec_argv([path, "auth", "status"]), capture_output=True, encoding="utf-8", errors="replace", timeout=30,
                           env=env, **no_window_kwargs())
        info = json.loads(r.stdout)
        ok = bool(info.get("loggedIn")) and info.get("authMethod") == "claude.ai"
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError) as e:
        ck.add("claude_connectors", "connector claude.ai", False, f"không kiểm được: {type(e).__name__}", "warning", fix=fix)
        return
    ck.add("claude_connectors", "connector claude.ai", ok,
           f"{who}: tài khoản {acct} " + ("có phiên claude.ai — run connector dùng phiên này" if ok else "CHƯA có phiên claude.ai — connector sẽ không nạp"),
           "warning", fix=None if ok else fix)


def _secret_refs(ck: _Checks, paths: "HubPaths", c: sqlite3.Connection | None, secrets: set[str]) -> None:
    refs: dict[str, set[str]] = {}
    try:
        for n in REF_RE.findall(paths.config.read_text(encoding="utf-8")):
            refs.setdefault(n, set()).add("config.yaml")
    except OSError:
        pass
    missing = sorted(n for n in refs if n not in secrets and n not in os.environ)
    imp = _state(c, "imported_from") or {}
    lost = sorted(set(imp.get("secrets_missing") or []) - secrets)
    if not refs and not lost:
        ck.add("secret_refs", "secret được tham chiếu", True, "không có ${TÊN} nào")
        return
    where = ["{} ({})".format(n, ", ".join(sorted(refs[n]))) for n in missing]
    ck.add("secret_refs", "secret được tham chiếu", not missing,
           f"{len(refs)} tên, thiếu: {', '.join(where)}" if missing else f"{len(refs)} tên đều có",
           fix="; ".join(f"cfharness secret set {n}" for n in missing[:6]))
    if lost:
        ck.add("secrets_missing", "secret không đi theo gói", False, ", ".join(lost[:12]), "warning",
               fix="; ".join(f"cfharness secret set {n}" for n in lost[:6]))


def _import_mcp_claude(ck: _Checks, c: sqlite3.Connection, home: Path) -> None:
    """Sau `hub import` từ hub cũ (≤ v0.2.32, còn registry MCP): server MCP phải thêm lại vào cấu hình claude của tài khoản ở máy này
    (`hub_state import_mcp_claude`, hub_transfer) — cấu hình + token nằm ở máy cũ. Mục đã có trong cấu hình claude của tài khoản đó
    thì thôi báo (doctor không chạy `claude mcp list` nên không biết đã đăng nhập chưa)."""
    from .accounts import claude_config
    from .hub_transfer import MCP_CLAUDE_STATE, mcp_claude_steps
    from .mcp_client import claude_source as cs

    items = _state(c, MCP_CLAUDE_STATE)
    if not isinstance(items, list) or not items:
        return
    todo: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict) or not it.get("server"):
            continue
        left = []
        for a in it.get("accounts") or ["machine"]:
            a = str(a)
            cdir = claude_config.account_dir(home, a) if a.startswith("a_") else None
            try:
                have = it["server"] in cs.read_servers(cdir)
            except Exception:  # best-effort: không đọc được thì vẫn nhắc  # noqa: BLE001
                have = False
            if not have:
                left.append(a)
        if left:
            todo.append({**it, "accounts": left})
    if not todo:
        ck.add("mcp_claude_import", "MCP của claude sau khi nhập", True, "đã thêm lại đủ trên các tài khoản")
        return
    steps = [s for it in todo for s in mcp_claude_steps(it)]
    ck.add("mcp_claude_import", "MCP của claude sau khi nhập", False,
           "thêm lại MCP " + "; ".join(f"{it['server']} trên tài khoản {', '.join(it['accounts'])}" for it in todo[:6])
           + " — cấu hình + token ở máy cũ (url đầy đủ không đi theo gói: dùng URL gốc của server)", "warning", fix="; ".join(steps[:4]))


def _hub_mcp(ck: _Checks, c: sqlite3.Connection, secrets: set[str]) -> None:
    """MCP tầng hub (mcp_client/hub_layer.py): server đang bật thiếu secret (run sẽ bỏ server) hoặc lệnh stdio không có trên máy này
    (thường gặp sau `hub import` từ máy khác). Chỉ đọc bảng + TÊN secret — không bao giờ giá trị."""
    if "hub_mcp" not in _tables(c):
        return
    from .mcp_client.hub_layer import command_found, entry_of

    probs: list[str] = []
    fixes: list[str] = []
    n = 0
    try:
        rows = c.execute("SELECT name, transport, command, args, url, env, headers FROM hub_mcp WHERE enabled=1 AND mode='run' ORDER BY name").fetchall()
    except sqlite3.Error:
        return
    for r in rows:
        n += 1
        row = dict(r)
        for k in ("args", "env", "headers"):
            try:
                row[k] = json.loads(row[k] or ("[]" if k == "args" else "{}"))
            except ValueError:
                row[k] = [] if k == "args" else {}
        missing = sorted(x for x in REF_RE.findall(json.dumps(entry_of(row))) if x not in secrets and x not in os.environ)
        if missing:
            probs.append(f"{row['name']}: thiếu secret {', '.join(missing)}")
            fixes += [f"cfharness secret set {x}" for x in missing]
        if row["transport"] == "stdio" and not command_found(row.get("command")):
            probs.append(f"{row['name']}: lệnh '{row.get('command')}' không có trên máy này")
            fixes.append(f"cài lệnh hoặc cfharness mcp disable {row['name']}")
    if not n:
        return
    ck.add("hub_mcp", "MCP tầng hub", not probs, "; ".join(probs[:8]) if probs else f"{n} server đang bật đều sẵn sàng", "warning",
           fix="; ".join(dict.fromkeys(fixes))[:500] or None)


def _channels(ck: _Checks, cfg: dict[str, Any], secrets: set[str]) -> None:
    n = (cfg.get("notify") or {}) if cfg else {}
    tg = n.get("telegram") or {}
    sl = n.get("slack") or {}
    tok = tg.get("bot_token_secret") or "TELEGRAM_BOT_TOKEN"
    if tg.get("enabled", True) and tok in secrets:
        ck.add("telegram", "Telegram", True, "bật, có token bot")
    elif tok in secrets:
        ck.add("telegram", "Telegram", True, "có token nhưng đang TẮT", "info")
    else:
        ck.add("telegram", "Telegram", True, "chưa cấu hình (máy nhân bản cần bot RIÊNG)", "info")
    btok = sl.get("bot_token_secret") or "SLACK_BOT_TOKEN"
    if sl.get("enabled", True) and sl.get("interactive") and btok in secrets:
        ck.add("slack", "Slack", True, "2 chiều bật, có token")
    elif btok in secrets or "SLACK_WEBHOOK_URL" in secrets:
        ck.add("slack", "Slack", True, "có token nhưng đang TẮT", "info")
    else:
        ck.add("slack", "Slack", True, "chưa cấu hình", "info")


def _unreachable_chats(ck: _Checks, cfg: dict[str, Any], c: sqlite3.Connection | None) -> None:
    """plan-reply-ux D5: chat trong allowlist Telegram mà Telegram báo lỗi vĩnh viễn (`hub_state telegram.unreachable`: chưa /start bot,
    đã chặn bot) — thông báo (kể cả cảnh báo an ninh) không tới chat đó. Chỉ id + mã lý do (không nội dung)."""
    if c is None:
        return
    st = _state(c, "telegram.unreachable")
    tcfg = ((cfg.get("notify") or {}).get("telegram") or {}) if cfg else {}
    allowed = {str(x) for x in (tcfg.get("allowed_chat_ids") or [])}
    dead = {k: v for k, v in (st or {}).items() if isinstance(v, dict) and k in allowed} if isinstance(st, dict) else {}
    if not dead:
        return
    why = {"chat_not_found": "chưa từng nhắn /start cho bot", "blocked": "đã chặn bot / rời nhóm"}
    # cùng luật với `chat/bot.py` `security_chats()`: nhóm trong allowlist (khi `allow_groups`), chưa có nhóm → chat riêng
    notify = {x for x in allowed if not x.startswith("-") or bool(tcfg.get("allow_groups"))}
    sec = {x for x in notify if x.startswith("-")} or {x for x in notify if not x.startswith("-")}
    sec_left = len(sec - set(dead))
    left = len(allowed - set(dead))
    if sec and sec_left == 0:
        tail = " — KHÔNG chat nào nhận cảnh báo an ninh" + ("" if left <= 0 else f" ({left} chat khác vẫn nhận thông báo thường)")
    else:
        tail = f" — {left} chat khác vẫn nhận" if left > 0 else " — không còn chat nào nhận thông báo"
    ck.add("telegram_unreachable", "Telegram — chat không tới được", False,
           "; ".join(f"chat {k}: {why.get(str(v.get('reason')), 'không gửi được')}" for k, v in sorted(dead.items())[:6]) + tail,
           "error" if (sec and sec_left == 0) or left <= 0 else "warning",
           fix="mở bot trên Telegram từ đúng tài khoản đó và nhắn /start (hoặc gỡ chat: cfharness notify telegram revoke <chat_id>)")


def _filehub(ck: _Checks, cfg: dict[str, Any], c: sqlite3.Connection | None, home: Path) -> None:
    """Thư mục chung Không gian số (qua cổng cfharness): lần nhập còn chờ khoá (`hub_state.import_filehub`), thư mục còn cấu hình đồng bộ
    2 chiều cũ (đã bỏ — cần chuyển), cổng đã cấu hình mà máy này chưa có khoá (`secrets/FILEHUB_LANE_*` — chỉ xét TÊN tệp, không đọc)."""
    from .filehub.service import legacy_text
    from .hub_transfer import FILEHUB_COMMAND

    fh = (cfg.get("filehub") or {}) if cfg else {}
    imp = _state(c, "import_filehub")
    folders = [f for f in fh.get("folders") or [] if isinstance(f, dict) and f.get("name")]
    servers = ((fh.get("lane") or {}).get("servers") or {}) if isinstance(fh.get("lane"), dict) else {}
    if not fh.get("enabled") and not folders and not imp and not servers:
        ck.add("filehub", "Không gian số", True, "chưa thiết lập", "info")
        return

    def _legacy(f: dict[str, Any]) -> bool:
        m = f.get("mode")
        return m == "sync" or (m not in ("sync", "lane") and fh.get("mode") != "lane" and bool(f.get("local_path")))

    legacy = [str(f["name"]) for f in folders if _legacy(f)]
    no_key = sorted(str(n) for n in servers if not (home / "secrets" / f"FILEHUB_LANE_{str(n).upper()}").is_file())
    if imp:
        ck.add("filehub", "Không gian số", False, "hub nhập từ máy khác — dán khoá cổng cfharness ở máy này", "warning", fix=FILEHUB_COMMAND)
    elif legacy:
        ck.add("filehub", "Không gian số", False, "; ".join(legacy_text(n) for n in legacy[:5]), "warning", fix=FILEHUB_COMMAND)
    elif no_key:
        ck.add("filehub", "Không gian số", False, f"cổng {', '.join(no_key)} chưa có khoá ở máy này", "warning", fix=FILEHUB_COMMAND)
    elif not servers:
        ck.add("filehub", "Không gian số", False, "có cấu hình nhưng chưa dán khoá cổng cfharness", "warning", fix=FILEHUB_COMMAND)
    else:
        ck.add("filehub", "Không gian số", True, ("bật" if fh.get("enabled") else "TẮT") + f", {len(folders)} thư mục chung qua cổng",
               "ok" if fh.get("enabled") else "info")


def _repos(ck: _Checks, c: sqlite3.Connection | None) -> None:
    from .transfer_repos import PAUSED_KEY, REPOS_KEY, clone_hint, git_info

    repos = _state(c, REPOS_KEY) or []
    for r in repos if isinstance(repos, list) else []:
        to = str(r.get("to") or "")
        p = Path(to).expanduser()
        if not p.exists():
            ck.add(f"repo:{to}", f"repo {to}", False, "chưa có ở máy này" + (" — nguồn có thay đổi chưa commit (không đi theo gói)" if r.get("dirty") else ""),
                   fix=clone_hint({**r, "to": to}) or "chép repo tay (không có remote)")
            continue
        if r.get("git"):
            cur = git_info(p)
            head_ok = not r.get("head") or cur.get("head") == r.get("head")
            ck.add(f"repo:{to}", f"repo {to}", head_ok, ("HEAD khớp máy nguồn" if head_ok else
                                                        f"HEAD {str(cur.get('head') or '?')[:12]} ≠ máy nguồn {str(r.get('head'))[:12]}"),
                   "warning", fix=f"git -C {to} fetch && git -C {to} checkout {r.get('branch') or r.get('head')}")
        else:
            ck.add(f"repo:{to}", f"thư mục {to}", True, "có")
    paused = _state(c, PAUSED_KEY) or {}
    if isinstance(paused, dict):
        for aid, info in sorted(paused.items()):
            ws = str((info or {}).get("workspace") or "")
            present = bool(ws) and Path(ws).expanduser().is_dir()
            ck.add(f"agent_paused:{aid}", f"agent {aid}", False,
                   f"paused — {(info or {}).get('reason')}: {ws}" + (" (thư mục NAY ĐÃ CÓ)" if present else ""), "warning",
                   fix=f"cfharness agent resume {aid}" if present else f"tạo/clone {ws} rồi cfharness agent resume {aid}")
    if c is not None and "agents" in _tables(c):  # agent khác (không do nhập tạm dừng) có workspace không tồn tại
        for r in c.execute("SELECT id, workspace_default FROM agents WHERE archived_at IS NULL AND workspace_default IS NOT NULL AND status != 'paused'"):
            ws = str(r["workspace_default"] or "")
            if ws and not Path(ws).expanduser().is_dir():
                ck.add(f"agent_ws:{r['id']}", f"workspace agent {r['id']}", False, f"không có {ws}", "warning",
                       fix=f"tạo {ws} hoặc cfharness agent edit {r['id']} --workspace <thư mục>")


def _schedules(ck: _Checks, c: sqlite3.Connection | None) -> None:
    if c is None or "schedules" not in _tables(c):
        return
    rows = c.execute("SELECT id, paused_by FROM schedules WHERE status='paused' AND deleted_at IS NULL").fetchall()
    by_import = [r["id"] for r in rows if r["paused_by"] == "import"]
    if by_import:
        ck.add("schedules", "lịch tạm dừng do nhân bản", False, f"{len(by_import)} lịch: {', '.join(by_import[:8])}", "info",
               fix="cfharness schedule list → cfharness schedule resume <id> cho lịch cần chạy ở máy này (tránh chạy 2 lần)")
    elif rows:
        ck.add("schedules", "lịch tạm dừng", True, f"{len(rows)} lịch đang tạm dừng", "info")


def _followups(ck: _Checks, c: sqlite3.Connection | None) -> None:
    fu = _state(c, "import_followups")
    if not isinstance(fu, dict):
        return
    st = fu.get("status")
    res = fu.get("results") or {}
    if st == "done":
        ck.add("followups", "viết lại đường dẫn trong tri thức", True,
               f"xong lúc {fu.get('processed_at')}: {res.get('rewritten', 0)} file, {len(res.get('graph') or [])} tầng graph"
               + (f", bỏ qua {len(res.get('skipped') or [])} (lịch sử/ngoài ledger)" if res.get("skipped") else ""))
    elif st == "partial":
        ck.add("followups", "viết lại đường dẫn trong tri thức", False,
               f"còn {len(fu.get('retry') or [])} file lỗi: " + "; ".join(f"{e.get('path')}: {e.get('error')}" for e in (res.get("errors") or [])[:3]),
               "warning", fix="khởi động lại daemon (tự thử lại) — hoặc sửa tay qua `cfharness learn …`")
    else:
        ck.add("followups", "viết lại đường dẫn trong tri thức", False,
               f"CHỜ daemon lên lần đầu: {len(fu.get('files') or [])} file, {fu.get('graph_rows') or 0} hàng graph", "info",
               fix="cfharness daemon start")
    if fu.get("renamed"):
        ck.add("renamed", "file tri thức bị đổi tên khi nhập", True, f"{len(fu['renamed'])} file — tham chiếu theo tên cũ cần người sửa", "info")


def _origin(ck: _Checks, c: sqlite3.Connection | None) -> None:
    from .hub_freeze import KEY as FROZEN, banner

    imp = _state(c, "imported_from")
    if isinstance(imp, dict):
        ck.add("imported_from", "nhập từ", True, f"gói {imp.get('export_id')} (máy {imp.get('source_host') or '?'}, cfharness "
               f"{imp.get('source_version') or '?'}) chế độ {imp.get('mode')} lúc {imp.get('at')}", "info")
    cl = _state(c, "cloned_from")
    if isinstance(cl, dict):
        ck.add("cloned_from", "bản nhân bản", True, f"từ hub {cl.get('hub_id')} — hai hub độc lập, mỗi hub cần bot Telegram/Slack + "
               "đăng nhập MCP OAuth riêng", "info")
    mig = _state(c, FROZEN)
    if isinstance(mig, dict) and mig:
        ck.add("migrated_to", "đóng băng (đã chuyển nhà)", False, banner(mig), "warning", fix="cfharness hub unfreeze (chỉ khi KHÔNG dùng máy mới)")


def _daemon(ck: _Checks, paths: "HubPaths") -> None:
    from .home_migrate import daemon_running

    pid = daemon_running(paths.home)
    ck.add("daemon", "daemon", pid is not None, f"đang chạy (pid {pid})" if pid else "không chạy", "info", fix="cfharness daemon start")


def _autostart(ck: _Checks, paths: "HubPaths") -> None:
    try:
        from .systems.autostart import Autostart, status_text

        st = Autostart(paths).status()
    except Exception as e:  # best-effort: lỗi được báo trong kết quả doctor  # pragma: no cover
        ck.add("autostart", "tự khởi động", False, str(e)[:200], "info")
        return
    if st.get("method") == "unsupported":
        ck.add("autostart", "tự khởi động", True, status_text(st), "info")
        return
    ck.add("autostart", "tự khởi động", bool(st.get("installed")), status_text(st), "info",
           fix="cfharness daemon install-service" + (" (hoặc sudo cfharness admin install-daemon --user <tên> cho máy chủ macOS)"
                                                   if sys.platform == "darwin" else ""))


def _vector(ck: _Checks, cfg: dict[str, Any]) -> None:
    have = importlib.util.find_spec("fastembed") is not None
    ck.add("vector", "graph memory vector (cfharness[vector])", have, "đã cài" if have else "chưa cài — recall chỉ dùng FTS5", "info",
           fix="uv tool install --force 'cfharness[vector]' (cùng nguồn cài hiện tại)")


def _poppler(ck: _Checks, cfg: dict[str, Any]) -> None:
    """`pdftoppm` (poppler) cho tool Read đọc PDF có `pages` — thiếu chỉ là cảnh báo: hub vẫn trích chữ + tách phần PDF và nhắc agent
    đọc PDF chỉ với `file_path` (docs/dev-notes/pdf-attachments.md)."""
    from .pdf_support import CONFIG_KEY, FIX_HINT, pdftoppm_status, validate_poppler_path

    configured = ((cfg.get("tools") or {}).get("poppler_path")) if cfg else None
    bad = ""
    if configured is not None:
        try:
            validate_poppler_path(configured)
        except ValueError as e:
            bad = str(e)
    st = pdftoppm_status(cfg, ttl_s=0, block=True)  # doctor cần kết quả thật (không lấy `pending`)
    if bad:
        ck.add("pdftoppm", "pdftoppm (poppler) cho đọc PDF", False, f"{bad}" + (f" — đang dùng {st['path']} trên PATH" if st["usable"] else ""),
               "warning", fix=f"sửa {CONFIG_KEY} (thư mục chứa pdftoppm) hoặc `cfharness config set {CONFIG_KEY} null`")
    elif st["usable"]:
        ck.add("pdftoppm", "pdftoppm (poppler) cho đọc PDF", True, f"{st['path']}" + (f" ({CONFIG_KEY})" if st["source"] == "config" else ""))
    elif st.get("broken"):
        ck.add("pdftoppm", "pdftoppm (poppler) cho đọc PDF", False,
               f"{st['broken']} có nhưng `pdftoppm -v` không chạy được — Read của agent vẫn lỗi khi đọc PDF theo trang", "warning",
               fix="cài lại poppler — " + FIX_HINT)
    else:
        ck.add("pdftoppm", "pdftoppm (poppler) cho đọc PDF", False,
               "không có — Read của agent không đọc PDF theo trang (`pages`); hub vẫn trích chữ + tách phần PDF đính kèm", "warning",
               fix=FIX_HINT)


def _office(ck: _Checks, cfg: dict[str, Any]) -> None:
    """Dịch vụ chuyển đổi Office dùng chung (office/) cho tool `office_convert` — chỉ macOS (LibreOffice không chạy trong sandbox run).
    Ping Unix socket cục bộ (không mạng). Thiếu chỉ là cảnh báo."""
    if sys.platform != "darwin" or (((cfg.get("tools") or {}).get("office") or {}).get("enabled") is False):
        return
    from .office.client import ping
    from .office.protocol import OfficeError, default_socket

    sock = (((cfg.get("tools") or {}).get("office") or {}).get("socket")) or str(default_socket())
    try:
        info = ping(Path(sock), timeout=3)
        ck.add("office", "chuyển đổi Word/Excel → PDF (office_convert)", True,
               f"{sock} · {info.get('workers')} khe" + ("" if info.get("sandbox") else " · KHÔNG sandbox"))
    except OfficeError as e:
        ck.add("office", "chuyển đổi Word/Excel → PDF (office_convert)", False,
               f"{e.code} — agent không đổi được tài liệu Office", "warning",
               fix="người đăng nhập console của máy chạy `cfharness office install-agent --write` (cần LibreOffice: brew install --cask libreoffice)")


def _lan_listening(base_url: str) -> bool | None:
    """Ollama có nghe trên địa chỉ LAN của máy (OLLAMA_HOST=0.0.0.0)? Thử TCP tới IP LAN chính cùng cổng (không gửi dữ liệu).
    None = không xác định được (không có IP LAN / base_url không phải loopback)."""
    import socket

    from .providers import endpoint_of

    ep = endpoint_of(base_url)
    if ep is None or ep[0] not in ("127.0.0.1", "::1", "localhost"):
        return None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # UDP connect không gửi gói — chỉ chọn giao diện ra
            lan = s.getsockname()[0]
    except OSError:
        return None
    if not lan or lan.startswith("127."):
        return None
    try:
        with socket.create_connection((lan, ep[1]), timeout=0.5):
            return True
    except OSError:
        return False


def _ollama(ck: _Checks, cfg: dict[str, Any], c: sqlite3.Connection | None, *, probe: bool, home: Path) -> None:
    """Model local (plan-local-models PR2): Ollama tới được, phiên bản, model có + capability `tools`, không phải model cloud, ngữ cảnh
    đang nạp so với `min_context`, gợi ý OLLAMA_CONTEXT_LENGTH, Ollama nghe trên LAN. Mặc định đọc kết quả probe gần nhất của daemon
    (`hub_state providers.health`); `--probe` mới gọi HTTP chỉ đọc /api/* (không bao giờ gọi model)."""
    from .providers import min_context_for, ollama_cfg

    oc = ollama_cfg(cfg) if cfg else {}
    if not oc.get("enabled"):
        ck.add("ollama", "model local (Ollama)", True, "chưa bật (runtime.ollama.enabled=false)", "info")
        return
    base = str(oc.get("base_url") or "")
    tag = str(oc.get("model") or "")
    h: dict[str, Any] | None = None
    src = "lần probe gần nhất của daemon"
    if probe:
        from .provider_health import probe_configured, probe_disabled
        from .secrets import SecretStore

        if not probe_disabled():
            h, src = probe_configured(oc, [tag] if tag else [], SecretStore(home / "secrets", env_fallback=False)), "probe vừa chạy"
    if h is None:
        st = _state(c, "providers.health")
        h = st.get("ollama") if isinstance(st, dict) and isinstance(st.get("ollama"), dict) else None
    if not h:
        ck.add("ollama", "Ollama tới được", False, f"chưa có kết quả probe ({base})", "warning",
               fix="cfharness hub doctor --probe (hoặc chờ daemon probe — runtime.ollama.probe_interval_s)")
        return
    at = f" — {src}" + (f" lúc {h.get('checked_at')}" if h.get("checked_at") else "")
    if h.get("status") != "up":
        ck.add("ollama", "Ollama tới được", False, f"{base} không phản hồi: {h.get('error') or '?'}{at}",
               fix="kiểm `ollama serve` / launchd của Ollama trên máy; base_url phải là IP (runtime.ollama.base_url)")
        return
    ck.add("ollama", "Ollama tới được", True, f"{base}, phiên bản {h.get('version') or '?'}{at}")
    info = (h.get("models") or {}).get(tag) or {}
    if not info.get("present"):
        ck.add("ollama_model", f"model {tag}", False, "không có trong `ollama list` (máy chung: dùng model đã nạp sẵn, không tải model mới)",
               fix="cfharness config set runtime.ollama.model <tag có trong ollama list>")
    elif info.get("remote"):
        ck.add("ollama_model", f"model {tag}", False, "là model cloud của ollama.com (remote_host) — nội dung rời máy, hub từ chối",
               fix="chọn model chạy trên máy (không đuôi -cloud)")
    elif info.get("tools") is False:
        ck.add("ollama_model", f"model {tag}", False, "không có capability `tools` — agent không gọi tool được",
               fix="chọn model hỗ trợ tool (vd qwen2.5, qwen3, gpt-oss)")
    else:
        ck.add("ollama_model", f"model {tag}", True, "có, hỗ trợ tool" + (f", ngữ cảnh tối đa {info['max_context']}" if info.get("max_context") else ""))
    need = min_context_for(cfg, tag)
    from .providers import normalize_tag

    loaded = [m for m in h.get("loaded") or [] if isinstance(m, dict)]
    ours = next((m for m in loaded if m.get("name") == normalize_tag(tag)), None)
    others = [str(m.get("name")) for m in loaded if m is not ours and not m.get("embed")]
    hint = ("người vận hành đặt OLLAMA_CONTEXT_LENGTH trên server Ollama khớp mọi người dùng chung (vd 16384 — "
            "`launchctl setenv OLLAMA_CONTEXT_LENGTH 16384` hoặc plist) rồi khởi động lại Ollama; ngữ cảnh khác nhau giữa các request = Ollama nạp lại model")
    if ours is None:
        ck.add("ollama_ctx", "ngữ cảnh model đang nạp", False, f"model {tag} chưa nạp — chưa biết ngữ cảnh thực (cần ≥ {need})", "info", fix=hint)
    elif isinstance(ours.get("context_length"), int) and ours["context_length"] < need:
        ck.add("ollama_ctx", "ngữ cảnh model đang nạp", False, f"{ours['context_length']} < tối thiểu {need} — run ollama bị từ chối (context_too_small)",
               fix=f"{hint}; hoặc `cfharness config set runtime.ollama.min_context_by_model '{{\"{tag}\": {ours['context_length']}}}'` "
                   "nếu ngữ cảnh đó đủ cho bộ tool gọn (runtime.ollama.tools)")
    else:
        ck.add("ollama_ctx", "ngữ cảnh model đang nạp", True, f"{ours.get('context_length') or '?'} (tối thiểu {need})")
    by_model = oc.get("min_context_by_model") if isinstance(oc.get("min_context_by_model"), dict) else {}
    agreed = next((v for k, v in by_model.items() if isinstance(v, int) and normalize_tag(str(k)) == normalize_tag(tag)), None)
    if ours is not None and isinstance(agreed, int) and isinstance(ours.get("context_length"), int) and ours["context_length"] != agreed:
        # PR6 (§2 máy chung): ngữ cảnh đang nạp khác ngữ cảnh chung đã thống nhất → có client gọi model với ngữ cảnh khác → Ollama nạp lại liên tục
        ck.add("ollama_ctx_churn", "ngữ cảnh chung của model", False,
               f"{tag} đang nạp với ngữ cảnh {ours['context_length']} ≠ ngữ cảnh chung {agreed} (runtime.ollama.min_context_by_model) — có "
               "người dùng/job khác gọi model với ngữ cảnh khác, Ollama sẽ nạp lại model mỗi lần đổi (chậm, tốn RAM)", "warning",
               fix=f"{hint}; job khác gọi model này phải dùng cùng num_ctx {agreed}")
    if others:
        ck.add("ollama_shared", "Ollama dùng chung", False, f"đang nạp model khác: {', '.join(others[:5])} — run local chờ (external_busy); "
               "hai model lớn cùng lúc trên máy RAM chật = Ollama đẩy model ra/nạp lại liên tục", "warning",
               fix="thống nhất MỘT model cho mọi người dùng trên máy (plan-local-models §2)")
    tr = h.get("truncated")
    if isinstance(tr, dict):
        ck.add("ollama_truncated", "prompt bị Ollama cắt", False,
               f"run {tr.get('run_id')} lúc {tr.get('at')}: input {tr.get('input_tokens')} ≈ nửa ngữ cảnh {tr.get('context')}", "warning", fix=hint)
    if probe:
        lan = _lan_listening(base)
        if lan:
            ck.add("ollama_bind", "Ollama chỉ nghe loopback", False, "Ollama nhận kết nối từ địa chỉ LAN của máy (OLLAMA_HOST=0.0.0.0?) — máy khác "
                   "trong mạng đọc/điều khiển được model", "warning", fix="đặt OLLAMA_HOST=127.0.0.1 cho server Ollama (trừ khi bật LAN có chủ đích)")
        elif lan is False:
            ck.add("ollama_bind", "Ollama chỉ nghe loopback", True, "không nhận kết nối từ địa chỉ LAN")


def _ollama_fallback(ck: _Checks, c: sqlite3.Connection | None) -> None:
    """PR6: cầu dao provider (`providers.breaker`), run chờ không fallback được (`providers.fallback_pending`, đếm run local_only)."""
    br = _state(c, "providers.breaker")
    st = (br.get("ollama") if isinstance(br, dict) and isinstance(br.get("ollama"), dict) else {}) or {}
    if st.get("state") == "open":
        ck.add("ollama_breaker", "cầu dao model local", False, "đang MỞ — run mới tạm chạy trên cloud (nếu được phép) sau nhiều lỗi Ollama liên tiếp",
               "warning", fix="kiểm Ollama (`cfharness provider test`); cầu dao tự thử lại sau thời gian nguội")
    elif st.get("state") == "half_open":
        ck.add("ollama_breaker", "cầu dao model local", False, "nửa mở — đang thử lại Ollama", "info")
    pend = _state(c, "providers.fallback_pending")
    if isinstance(pend, dict) and pend and c is not None:
        ids = [str(k) for k in pend][:500]
        private = 0
        try:
            q = f"SELECT COUNT(*) FROM runs WHERE id IN ({','.join('?' * len(ids))}) AND json_extract(run_opts, '$.data_policy') = 'local_only'"
            private = int(c.execute(q, ids).fetchone()[0])
        except sqlite3.Error:
            log.debug("doctor: không đếm được run local_only đang chờ", exc_info=True)
        ck.add("ollama_pending", "run chờ model local", False, f"{len(pend)} run đang chờ chạy lại" + (f", trong đó {private} run riêng tư "
               "(local_only — không bao giờ chuyển sang cloud)" if private else ""), "warning",
               fix="khôi phục Ollama — hub tự chạy lại; run không riêng tư tự chuyển sang cloud khi cloud nhận được")
    imp = _state(c, "import_ollama")
    if isinstance(imp, dict) and imp.get("agents"):
        ck.add("ollama_import", "agent dùng model local sau khi nhập hub", False,
               f"{len(imp['agents'])} agent provider ollama tạm dừng khi nhập ({imp.get('reason') or 'Ollama/model chưa có'}): "
               + ", ".join(sorted(imp["agents"])[:8]), "warning",
               fix="bật Ollama + có model trên máy này (`cfharness provider test`), rồi `cfharness agent resume <id>`")


def _perms(ck: _Checks, paths: "HubPaths") -> None:
    if os.name != "posix":
        ck.add("perms", "quyền file", True, "Windows: dùng ACL hồ sơ người dùng (oscompat)", "info")
        return
    bad: list[str] = []
    home = paths.home

    def chk(p: Path, want_max: int) -> None:
        try:
            m = stat.S_IMODE(os.lstat(p).st_mode)
        except OSError:
            return
        if m & ~want_max:
            bad.append(f"{p.name if p != home else 'HUB_HOME'} {oct(m)}")

    chk(home, 0o700)
    chk(paths.db, 0o600)
    for d in ("secrets", "auth"):
        dp = home / d
        chk(dp, 0o700)
        try:
            for f in os.listdir(dp):
                fp = dp / f
                if fp.is_dir() and not fp.is_symlink():  # vd secrets/filehub/ (token thiết bị Không gian số): thư mục 0700, file 0600
                    chk(fp, 0o700)
                    try:
                        for g in os.listdir(fp):
                            chk(fp / g, 0o600)
                    except OSError:
                        pass
                else:
                    chk(fp, 0o600)
        except OSError:
            pass
    ck.add("perms", "quyền file (secrets/auth/hub.db chỉ chủ)", not bad, "đúng" if not bad else "rộng hơn cần: " + ", ".join(bad[:8]),
           "warning", fix=f"chmod 700 {home} {home / 'secrets'} {home / 'auth'}; chmod 600 {paths.db} {home / 'secrets'}/*")


DISK_FREE_WARN = 2 * 1024 ** 3  # chỗ trống ổ chứa HUB_HOME dưới 2 GB → cảnh báo


def _housekeeping(ck: _Checks, paths: "HubPaths", c: sqlite3.Connection | None) -> dict[str, Any] | None:
    """Dung lượng HUB_HOME theo mục cấp 1 + thư mục làm việc dọn được (housekeeping.py). CHỈ BÁO — dọn = `hub doctor --cleanup`."""
    from .housekeeping import LABELS, human, report

    try:
        hk = report(paths.home, c)
    except Exception as e:  # noqa: BLE001 — quét đĩa lỗi không làm hỏng doctor
        ck.add("disk", "dung lượng HUB_HOME", False, f"không quét được: {e}"[:200], "info")
        return None
    du = hk["disk"]
    top = ", ".join(f"{x['name']} {human(x['bytes'])}" for x in du["entries"][:6] if x["bytes"])
    ws = du.get("agent_workspaces") or {}
    disk = du.get("disk") or {}
    low = bool(disk) and disk.get("free", 0) < DISK_FREE_WARN
    ck.add("disk", "dung lượng HUB_HOME", True, f"{human(du['total'])} — {top or 'trống'}"
           + (f" · workspaces của agent {human(ws.get('bytes'))}" if ws.get("bytes") else "")
           + (f" · ổ đĩa còn trống {human(disk.get('free'))}" if disk else ""), "info")
    if low:
        ck.add("disk_free", "chỗ trống ổ đĩa", False, f"chỉ còn {human(disk.get('free'))} trên ổ chứa HUB_HOME", "warning",
               fix="cfharness hub doctor --cleanup; giảm retention.checkpoints_days / backup.keep; xoá gói cũ trong exports/")
    cl = hk["cleanup"]
    kinds = "; ".join(f"{v['count']} {LABELS.get(k, k)} ({human(v['bytes'])})" for k, v in sorted(cl["by_kind"].items())
                      if k != "scratch_stale")
    n = cl["cleanable"]["count"]
    ck.add("cleanup", "thư mục làm việc dọn được", n == 0,
           (f"{n} thư mục, {human(cl['cleanable']['bytes'])}: {kinds}" if n else "không có")
           + (f" · {cl['busy']} thư mục đang có run/task dùng (giữ)" if cl["busy"] else ""),
           "warning", fix="cfharness hub doctor --cleanup (liệt kê rồi hỏi y/N; không xoá run/ledger/audit)")
    st = cl["stale"]
    if st["count"]:
        ck.add("cleanup_stale", f"workspace scratch của run đã xong > {st['days']:.0f} ngày", True,
               f"{st['count']} thư mục, {human(st['bytes'])} — giữ để `run continue` còn thấy file", "info")
        ck.items[-1]["fix"] = f"cfharness hub doctor --cleanup --older-than {st['days']:.0f}"
    for t in cl.get("task_worktrees") or []:
        ck.add(f"task_worktree:{t['path']}", "git worktree của task đã xong", True, f"{t['path']} (task {t['task']}) — hub không tự xoá", "info")
        ck.items[-1]["fix"] = t["fix"]
    return hk


def _recent_errors(ck: _Checks, paths: "HubPaths") -> dict[str, Any] | None:
    """L6 (B5): top 5 thông điệp ERROR 24 h trong log (mọi tiến trình, gom theo logger + mẫu thông điệp, có req_id mẫu). Trần byte quét."""
    from .log_query import recent_errors

    try:
        rep = recent_errors(paths.logs_dir)
    except Exception as e:  # best-effort: doctor không được hỏng vì log hỏng
        ck.add("recent_errors", "Lỗi gần đây (24 giờ)", False, f"không đọc được log: {type(e).__name__}", "info")
        return None
    n = int(rep.get("total") or 0)
    ck.add("recent_errors", "Lỗi gần đây (24 giờ)", n == 0, "không có" if n == 0 else
           f"{n} dòng ERROR, {rep.get('distinct', 0)} loại" + (" (chạm trần quét)" if rep.get("truncated") else ""), "warning",
           fix="cfharness logs --level error --since 24h  ·  cfharness trace <req_id>")
    return rep


def cleanup_text(plan: dict[str, Any]) -> str:
    """Danh sách thư mục sẽ dọn (cho bước xác nhận y/N của `hub doctor --cleanup`)."""
    from .housekeeping import LABELS, human

    items = [x for x in plan.get("items") or [] if x.get("cleanable")]
    out = [f"{len(items)} thư mục dọn được ({human(sum(x['bytes'] for x in items))}):"]
    for x in items:
        out.append(f"  - {x['rel']}  {human(x['bytes'])}  [{LABELS.get(x['kind'], x['kind'])}]")
    busy = [x for x in plan.get("items") or [] if x.get("busy")]
    if busy:
        out.append(f"giữ {len(busy)} thư mục đang có run/task dùng: " + ", ".join(x["rel"] for x in busy[:8]))
    return "\n".join(out)


def text(rep: dict[str, Any]) -> str:
    mark = {"ok": "✓", "info": "·", "warning": "!", "error": "✗"}
    out = [f"hub doctor — {rep.get('home')}"]
    for x in rep.get("checks") or []:
        out.append(f"{mark.get(x['level'], '?')} {x['check']}: {x['detail']}")
        if x.get("fix") and x["level"] != "ok":
            out.append(f"    → {x['fix']}")
    groups = (rep.get("recent_errors") or {}).get("groups") or []
    if groups:
        from .termsafe import one_line

        out.append("Lỗi gần đây (24 giờ, gom theo logger + mẫu thông điệp):")
        for g in groups:
            rid = f"  · mẫu {g['req_id']}" if g.get("req_id") else ""
            out.append(f"  {g.get('count', 0):>4}× {one_line(str(g.get('logger') or ''), 80)}: {one_line(str(g.get('template') or ''), 160)}{rid}")
    s = rep.get("summary") or {}
    out.append(f"{s.get('errors', 0)} lỗi, {s.get('warnings', 0)} cảnh báo" + (" — hub sẵn sàng" if rep.get("ok") else ""))
    return "\n".join(out)


def register_rpc(daemon: "Daemon") -> None:
    """`hub.doctor {}` (HUMAN_ONLY, chỉ đọc) — cùng kết quả `cfharness hub doctor --json` (không probe mạng)."""
    import asyncio

    hub = daemon.hub

    async def _doctor(p: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(run, hub.paths)

    daemon.methods["hub.doctor"] = _doctor
    # dung lượng + dọn thư mục làm việc: hub.housekeeping (đọc) + hub.cleanup (tự audit) — housekeeping.py
    from .housekeeping import register_rpc as _register_housekeeping

    _register_housekeeping(daemon)


__all__ = ["run", "text", "register_rpc"]
