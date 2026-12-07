"""Job vòng đời Studio của một hệ (plan-studio-portal §5.1, §5.2, §5.5) — dùng lại bước của `user.create` (lifecycle.py), khác ở:

- KHÔNG có bước TOTP, token Claude, cài uv/claude/cfharness theo user: Studio chạy bản cài DÙNG CHUNG `/opt/cfharness` (root, chỉ đọc) —
  LaunchDaemon gọi thẳng `/opt/cfharness/bin/cfharness`; `~/.local/bin/{cfharness,claude}` chỉ là liên kết tới bản dùng chung.
- User macOS sinh từ Studio ID (`s` + 10 ký tự), vào nhóm của hệ `cfh-realm-<id>`; cổng trong dải của hệ; đặt `web.login_mode=portal` +
  khoá công khai handoff của hệ + AI local mặc định (Q6).
- KHÔNG có bước tên miền nào (plan-studio-id-routing PR2): Studio không bao giờ ghi DNS, sửa ingress hay kickstart tunnel. Origin
  `https://st-<id>.<studio_suffix>` suy từ Studio ID (`realm.ids.studio_origin`) và đi qua wildcard + router của hệ (đặt MỘT lần lúc cài hệ).
  Module `cloudflare`/`domain_steps`/`tunnel` chỉ còn cho hub standalone — `tests/test_studio_no_domain.py` quét mã nguồn để chặn.
"""

from __future__ import annotations

import os
from typing import Any

from .jobs import JobCtx, Step, StepError, kind
from .lifecycle import (BackupHome, ConfigStep, DeleteOsUser, FinishCreate, LaunchdStep, ManagerStep, OsUserStep, RevokeOs, SetUserState,
                        SharedDirsStep, _ok, _on_create_fail, _u, home)

SHARED_BIN = "/opt/cfharness/bin"
SHARED_PROGRAM = f"{SHARED_BIN}/cfharness"
CLAUDE_CANDIDATES = (f"{SHARED_BIN}/claude", "/usr/local/bin/claude", "/opt/homebrew/bin/claude")


def _realm(jc: JobCtx) -> Any:
    cfg = (jc.state.extra.get("realms") or {}).get(jc.params.get("realm"))
    if cfg is None:
        raise StepError(f"không có cấu hình hệ {jc.params.get('realm')}")
    return cfg


def _exists(jc: JobCtx, path: str) -> bool:
    fs = jc.state.extra.get("fake_fs")
    if isinstance(fs, set):
        return path in fs
    return bool(fs) or os.path.exists(path)


class RealmGroupStep(Step):
    name, title = "realm_group", "Vào nhóm macOS của hệ (cfh-realm-<id>)"

    def check(self, jc: JobCtx) -> bool:
        return jc.runner.run(["dseditgroup", "-o", "checkmember", "-m", _u(jc), _realm(jc).group], timeout=30).ok and \
            bool(jc.data.get("realm_group_ok"))

    def apply(self, jc: JobCtx) -> None:
        g = _realm(jc).group
        _ok(jc.runner.run(["dseditgroup", "-o", "edit", "-a", _u(jc), "-t", "user", g], timeout=60), f"thêm vào nhóm {g}")
        jc.data["realm_group_ok"] = True
        jc.log(f"đã vào nhóm {g}")


class SharedInstallStep(Step):
    name, title = "shared_install", "Dùng bản cài chung /opt/cfharness (không cài riêng theo user)"

    def check(self, jc: JobCtx) -> bool:
        return bool(jc.data.get("shared_ok")) and jc.runner.cfh(_u(jc), "--version", timeout=60).ok

    def apply(self, jc: JobCtx) -> None:
        u = _u(jc)
        if not _exists(jc, SHARED_PROGRAM):
            raise StepError(f"chưa có bản cài dùng chung {SHARED_PROGRAM} — cài theo docs/dev-notes/admin-users.md (--system-install)")
        claude = next((c for c in CLAUDE_CANDIDATES if _exists(jc, c)), None)
        lb = f"{home(u)}/.local/bin"
        _ok(jc.runner.as_user(u, ["/bin/mkdir", "-p", lb], timeout=30), "mkdir ~/.local/bin")
        _ok(jc.runner.as_user(u, ["/bin/ln", "-sfn", SHARED_PROGRAM, f"{lb}/cfharness"], timeout=30), "liên kết cfharness")
        if claude:
            _ok(jc.runner.as_user(u, ["/bin/ln", "-sfn", claude, f"{lb}/claude"], timeout=30), "liên kết claude")
        else:
            jc.log("cảnh báo: không thấy claude dùng chung (/opt/cfharness/bin/claude) — run AI sẽ lỗi tới khi cài")
        r = _ok(jc.runner.cfh(u, "--version", timeout=60), "cfharness --version")
        jc.data["shared_ok"] = True
        jc.log(f"bản cài chung: {(r.out or '').strip()[:80]}")


# AI mặc định của Studio mới = model local (Q6, plan §5.7): Ollama bật + provider ollama cho mọi agent chưa đặt riêng; việc học nền KHÔNG
# BAO GIỜ sang cloud (jobs=local — không có tài khoản Claude) và các vòng sinh việc nền tốn model tắt (graph_extract/mirror, curation LLM,
# eval gate); `quota_invert` tắt. Bật lại khi quản trị gán addon AI cloud (S6b). `runtime.ollama.jobs` không có giá trị "skip"
# (provider_routing.JOB_MODES) → dùng "local" + tắt nguồn sinh việc.
AI_LOCAL_DEFAULTS: tuple[tuple[str, str], ...] = (
    ("runtime.ollama.enabled", "true"),
    ("runtime.default_provider", "ollama"),
    ("runtime.ollama.quota_invert", "false"),
    ("runtime.ollama.jobs", '{"graph_extract": "local", "graph_mirror": "local", "eval_judge": "local", "curator": "local", '
                            '"review": "local"}'),
    ("learning.graph_extract", "false"),
    ("learning.graph_mirror_memory", "false"),
    ("curation.enabled", "false"),
    ("eval.enabled", "false"),
)


class PortalConfigStep(Step):
    name, title = "portal_config", "Đăng nhập qua cổng của hệ (web.login_mode=portal, khoá công khai handoff) + AI local mặc định"

    def apply(self, jc: JobCtx) -> None:
        cfg, p = _realm(jc), jc.params
        # hợp đồng S2 (studio/service.validate_setting): web.portal.{studio_id, pubkey, origin, realm}; `iss` của token = mã hệ
        # (= web.portal.realm), `sid` = Studio ID (= web.portal.studio_id, đã đặt cùng public_origin ở StudioConfigStep — đặt lại vô hại).
        # login_mode đặt SAU CÙNG (hub kiểm đủ origin + realm + public_origin khi bật chế độ portal).
        sets = [("web.portal.studio_id", p["studio_id"]), ("web.portal.realm", cfg.id), ("web.portal.origin", cfg.portal_origin), ("web.portal.pubkey", p["portal_pubkey"]),
                ("web.login_mode", "portal"), *AI_LOCAL_DEFAULTS]
        for k, v in sets:
            _ok(jc.runner.cfh(_u(jc), "config", "set", k, v, timeout=60), f"config set {k}")
        jc.log(f"đăng nhập qua {cfg.portal_origin} · khoá kid {p['portal_kid']} · AI mặc định: model local, việc học nền tắt")


def studio_origin(jc: JobCtx) -> str:
    """Origin công khai của Studio — TÍNH từ Studio ID + cấu hình hệ, không nhận từ tham số tự do."""
    try:
        return _realm(jc).studio_origin(jc.params["studio_id"])
    except (KeyError, ValueError) as e:
        raise StepError(f"không tính được địa chỉ Studio: {e}") from None


class StudioConfigStep(ConfigStep):
    name, title = "config", "Cấu hình hub: cổng MCP, giam workspace, địa chỉ https://st-<id>.<zone> + Studio ID, bật xuất trạng thái"

    def sets(self, jc: JobCtx) -> list[tuple[str, str]]:
        base = [kv for kv in super().sets(jc) if kv[0] != "web.public_origin"]
        return [*base, ("web.public_origin", studio_origin(jc)), ("web.portal.studio_id", jc.params["studio_id"])]


class StudioDoctorStep(Step):
    name, title = "doctor", "Chẩn đoán hub + kiểm web cục bộ (Host = địa chỉ Studio)"

    def apply(self, jc: JobCtx) -> None:
        from urllib.parse import urlsplit

        u = _u(jc)
        r = jc.runner.cfh(u, "doctor", timeout=180)
        jc.log((r.out or "").strip()[-1500:])
        if not r.ok:
            jc.log("doctor có mục chưa xanh (xem log trên) — không chặn")
        probe = jc.state.extra.get("local_probe")
        host = urlsplit(studio_origin(jc)).hostname or "localhost"
        if probe is not None and not probe(int(jc.params["web_port"]), host):
            raise StepError(f"web :{jc.params['web_port']} chưa lên — xem {home(u)}/.cfharness/logs/web.out")


class FinishStudio(FinishCreate):
    name, title = "finish", "Kích hoạt Studio trong SAC"


def k_studio_create(params: dict[str, Any]) -> list[Step]:
    return [OsUserStep(), RealmGroupStep(), SharedInstallStep(), StudioConfigStep(), PortalConfigStep(), LaunchdStep(), ManagerStep(),
            SharedDirsStep(), StudioDoctorStep(), FinishStudio()]


def _on_studio_cancel(jc: JobCtx) -> None:
    jc.state.db.exec("UPDATE hub_users SET state='deleted' WHERE id=? AND state IN ('creating','create_failed')", (jc.params["user_id"],))


k_studio_create.on_failure = _on_create_fail  # type: ignore[attr-defined]
k_studio_create.on_cancel = _on_studio_cancel  # type: ignore[attr-defined]
kind("studio.create")(k_studio_create)


# ============================================================================ ngủ / đánh thức (Q8, §5.4)
class SleepStep(Step):
    name, title = "sleep", "Cho Studio ngủ: dừng daemon + web (bootout, giữ plist)"

    def apply(self, jc: JobCtx) -> None:
        u = _u(jc)
        jc.runner.cfh(u, "daemon", "stop", timeout=60)
        for k in ("web", "daemon"):
            jc.runner.run(["launchctl", "bootout", f"system/com.cfharness.{k}.{u}"], timeout=30)
        jc.log("đã dừng daemon + web")


class WakeStep(Step):
    name, title = "wake", "Đánh thức Studio: nạp lại daemon + web"

    def apply(self, jc: JobCtx) -> None:
        from .lifecycle import _launchd_dir

        u = _u(jc)
        for k in ("daemon", "web"):
            label = f"com.cfharness.{k}.{u}"
            jc.runner.run(["launchctl", "enable", f"system/{label}"], timeout=30)
            jc.runner.run(["launchctl", "bootstrap", "system", str(_launchd_dir(jc) / f"{label}.plist")], timeout=30)
            _ok(jc.runner.run(["launchctl", "kickstart", f"system/{label}"], timeout=30), f"kickstart {k}")
        jc.log("đã chạy lại daemon + web")


@kind("studio.sleep")
def k_studio_sleep(params: dict[str, Any]) -> list[Step]:
    return [SleepStep(), SetUserState("sleeping")]


@kind("studio.wake")
def k_studio_wake(params: dict[str, Any]) -> list[Step]:
    return [WakeStep(), SetUserState("active")]


# ============================================================================ xoá Studio (§5.2): thu hồi → sao lưu → xoá user OS
# Không có bước tên miền: Studio không có bản ghi DNS/ingress riêng (wildcard của hệ). Hub NHẬP từ trước còn hostname cũ → dọn bằng
# `domain.revoke` của SAC hoặc `cfharness realm decommission-hostnames` (studio-runbook §8).
@kind("studio.delete")
def k_studio_delete(params: dict[str, Any]) -> list[Step]:
    return [SetUserState("deleting"), RevokeOs(), BackupHome(), _VerifyBackup(), DeleteOsUser(), SetUserState("deleted")]


class _VerifyBackup(Step):
    name, title = "verify_backup", "Xác minh bản sao lưu trước khi xoá"

    def apply(self, jc: JobCtx) -> None:
        p = jc.data.get("backup_path")
        if not p or not _exists(jc, p) and not os.path.exists(p):
            raise StepError("không có bản sao lưu — không xoá")
