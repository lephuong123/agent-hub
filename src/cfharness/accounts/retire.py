"""Bỏ "Đăng nhập của máy" (2026-12-20) — bước MỘT LẦN khi hub chạy bản mới (docs/dev-notes/retire-machine-login.md).

Trước đây hub có tài khoản ảo `machine` cho mọi runtime: không có token/tài khoản thì `claude` (Keychain `~/.claude`), `codex`
(`~/.codex`), `grok` (`~/.grok`), `gemini` (`~/.gemini`) chạy bằng đăng nhập sẵn của user OS. Từ bản này hub KHÔNG BAO GIỜ dùng
đăng nhập của máy — hub đang dùng nó bị "đăng xuất" ngay khi lên bản mới, phải tự đăng nhập tài khoản riêng mới chạy tiếp:

- `retire_state(hub)` (trong `accounts.attach`, đồng bộ, trước mọi run): gỡ con trỏ `machine` (Claude `claude_account_active`,
  codex/grok/gemini `runtime-accounts/accounts.json`), bỏ cache/kết quả kiểm của `machine`, email máy, liên kết phiên `~/.gemini`
  trong `HUB_HOME/runtime-homes/gemini/.gemini`. Đánh dấu `hub_state[RETIRED_KEY]` → không chạy lại.
- `retire_notify(hub)` (sau `hub.started`, notifier đã nghe bus): nếu hub đang thực sự phụ thuộc đăng nhập máy (Claude chưa có
  token/khoá BYOK, hoặc runtime có agent dùng mà chưa có tài khoản) → dừng run cloud còn chạy (phòng hờ — daemon vừa khởi động nên
  thường không còn run), audit `account.machine_retired`, event `account.machine_retired` + `auth.blocked{account_required}` (tin
  Telegram/Slack "Cần đăng nhập tài khoản Claude").

KHÔNG BAO GIỜ đăng xuất/xoá đăng nhập của user OS (`~/.claude`, `~/.codex`, `~/.grok`, `~/.gemini` là của người — họ vẫn dùng Claude
Code/Codex cá nhân); hub chỉ thôi dùng. Chặn run khi chưa có tài khoản là tính TRỰC TIẾP (`RunManager.auth_block`/`runtime_account_missing`
+ cổng lúc spawn ở runtime) — module này chỉ dọn trạng thái cũ và báo cho người.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..events import iso, make_event

if TYPE_CHECKING:
    from ..hub import Hub

log = logging.getLogger("cfharness.accounts.retire")

RETIRED_KEY = "accounts.machine_retired"


def _runtime_pointers(home: Path) -> list[str]:
    """Gỡ con trỏ `machine` (hoặc trống — mặc định cũ = machine) của codex/grok/gemini → None. Trả các runtime đã từng ở `machine`."""
    from ..runtime import accounts as ra

    was: list[str] = []
    st = ra._read_store(home)
    changed = False
    for kind in ra.KINDS:
        ent = st.get(kind) if isinstance(st.get(kind), dict) else None
        act = (ent or {}).get("active")
        known = {a.get("id") for a in (ent or {}).get("accounts") or [] if isinstance(a, dict)}
        if act in known and act != ra.MACHINE:
            continue
        was.append(kind)  # không có tài khoản Đang dùng hợp lệ → trước đây chạy bằng đăng nhập của máy
        if ent is not None and act is not None:
            ent["active"] = None
            changed = True
    if changed:
        root = ra._root(home)
        root.mkdir(parents=True, exist_ok=True)
        tmp = root / ".accounts.json.tmp"
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, root / "accounts.json")
    # cache trạng thái của `<kind>:machine` (email/gói của đăng nhập máy) — không hiện nữa
    cache_p = ra._root(home) / "status-cache.json"
    try:
        cache = json.loads(cache_p.read_text(encoding="utf-8"))
        if isinstance(cache, dict) and any(k.endswith(f":{ra.MACHINE}") for k in cache):
            cache = {k: v for k, v in cache.items() if not str(k).endswith(f":{ra.MACHINE}")}
            cache_p.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    except (OSError, ValueError):  # best-effort: chưa có cache / hỏng → không có gì để gỡ
        pass
    return was


def _gemini_machine_links(home: Path) -> int:
    """Gỡ liên kết/bản chép phiên `~/.gemini` trong home "machine" cũ của Gemini (chỉ file trong HUB_HOME — KHÔNG đụng `~/.gemini`)."""
    from ..runtime.gemini import MACHINE_CRED_FILES

    d = home / "runtime-homes" / "gemini" / ".gemini"
    n = 0
    for name in MACHINE_CRED_FILES:
        p = d / name
        try:
            if p.is_symlink() or p.is_file():
                p.unlink()  # symlink: chỉ gỡ liên kết, đích ở ~/.gemini giữ nguyên
                n += 1
        except OSError as e:
            log.warning("không gỡ được %s của home gemini cũ: %s", name, type(e).__name__)
    return n


def retire_state(hub: "Hub") -> dict[str, Any] | None:
    """Dọn trạng thái "Đăng nhập của máy" — một lần. → bản ghi (đã lưu ở `hub_state[RETIRED_KEY]`) hoặc None nếu đã chạy trước đó."""
    from .service import ACTIVE_KEY, CHECKS_KEY, CLAUDEAI_KEY, MACHINE, MACHINE_EMAIL_KEY

    store = hub.store
    if store.state_get(RETIRED_KEY):
        return None
    ptr = store.state_get(ACTIVE_KEY)
    if ptr == MACHINE:
        store.state_set(ACTIVE_KEY, None)
    for key in (CHECKS_KEY, CLAUDEAI_KEY):
        v = store.state_get(key)
        if isinstance(v, dict) and MACHINE in v:
            store.state_set(key, {k: x for k, x in v.items() if k != MACHINE})
    if store.state_get(MACHINE_EMAIL_KEY) is not None:
        store.state_set(MACHINE_EMAIL_KEY, None)
    home = Path(hub.paths.home)
    try:
        runtimes = _runtime_pointers(home)
    except OSError as e:  # best-effort: accounts.json không ghi được — active_account vẫn coi `machine` là chưa có tài khoản
        log.warning("không gỡ được con trỏ machine của tài khoản runtime: %s", type(e).__name__)
        runtimes = []
    links = _gemini_machine_links(home)
    rec = {"at": iso(), "claude_pointer": ptr, "runtimes": runtimes, "gemini_links_removed": links, "notified": False}
    store.state_set(RETIRED_KEY, rec)
    return rec


def _runtimes_in_use(hub: "Hub", kinds: list[str]) -> list[str]:
    """Runtime trong `kinds` mà có agent (chưa lưu trữ) dùng VÀ vẫn chưa có tài khoản Đang dùng."""
    from ..runtime.accounts import active_account

    out = []
    for kind in kinds:
        try:
            used = hub.store.conn.execute("SELECT 1 FROM agents WHERE runtime=? AND archived_at IS NULL LIMIT 1", (kind,)).fetchone()
        except Exception:  # best-effort: bảng/cột lạ (DB cũ) → coi như không dùng
            log.debug("không đọc được runtime của agent", exc_info=True)
            used = None
        if used and active_account(hub.paths.home, kind) is None:
            out.append(kind)
    return out


def retire_notify(hub: "Hub") -> dict[str, Any] | None:
    """Sau `hub.started`: báo người (audit + event + tin chat) nếu hub đang phụ thuộc đăng nhập của máy; dừng run cloud còn chạy.
    Một lần (cờ `notified` trong bản ghi). → payload event, hoặc None khi không có gì phải báo."""
    rec = hub.store.state_get(RETIRED_KEY)
    if not isinstance(rec, dict) or rec.get("notified"):
        return None
    rec = {**rec, "notified": True}
    hub.store.state_set(RETIRED_KEY, rec)
    claude = bool(hub.runs.claude_account_missing())
    runtimes = _runtimes_in_use(hub, [k for k in rec.get("runtimes") or [] if isinstance(k, str)])
    if not claude and not runtimes:
        return None
    stopped = _stop_machine_runs(hub, claude=claude, runtimes=runtimes)
    payload = {"claude": claude, "runtimes": runtimes, "stopped_runs": len(stopped)}
    audit = getattr(hub, "audit", None)
    if audit is not None:
        try:
            audit.record("account.machine_retired", None, None, {**payload, "actor": "hub", "channel": "hub"})
        except Exception:  # best-effort: audit lỗi không chặn hub khởi động (event vẫn phát)
            log.exception("không ghi được audit account.machine_retired")
    hub.publish(make_event("account.machine_retired", None, payload, source="hub"))
    if claude:  # tin hệ thống Telegram/Slack "Cần đăng nhập tài khoản Claude" (notify ALWAYS_EVENTS) — chữ cố định, không payload lỗi
        from ..runtime.claude_cli import ACCOUNT_REQUIRED_TEXT

        hub.publish(make_event("auth.blocked", None, {"message": ACCOUNT_REQUIRED_TEXT, "account_required": True, "run_id": None,
                                                      "at": iso()}, source="hub"))
    log.warning("đã bỏ đăng nhập của máy: hub cần đăng nhập tài khoản riêng (claude=%s, runtime=%s, dừng %d run)",
                claude, ",".join(runtimes) or "-", len(stopped))
    return payload


def _stop_machine_runs(hub: "Hub", *, claude: bool, runtimes: list[str]) -> list[str]:
    """Run cloud ĐANG CHẠY bằng đăng nhập của máy (Claude không token / runtime chưa có tài khoản) → dừng ngay (người chốt
    2026-12-20). Daemon vừa khởi động nên thường không còn run nào (run của daemon cũ đã `interrupted`, và không tự resume vì
    `submit` chặn khi chưa có tài khoản)."""
    from ..aiotasks import spawn

    out: list[str] = []
    for ar in list(getattr(hub.runs, "active", {}).values()):
        if getattr(ar, "provider", "cloud") != "cloud":
            continue
        rt = getattr(getattr(ar, "runtime", None), "name", None) or "claude"
        if (rt in runtimes) or (claude and rt not in ("codex", "grok", "gemini")):
            out.append(ar.run_id)
            try:
                spawn(hub.runs.stop(ar.run_id), name=f"retire-machine-stop:{ar.run_id}")
            except RuntimeError:  # pragma: no cover — ngoài event loop (test đồng bộ)
                log.warning("không dừng được run %s (ngoài event loop)", ar.run_id)
    return out


__all__ = ["RETIRED_KEY", "retire_notify", "retire_state"]
