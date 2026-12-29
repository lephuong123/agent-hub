"""Plugin claude.ai ĐỒNG BỘ về máy (`<thư mục cấu hình claude>/plugins/synced/`) — mặc định TẮT trong run của hub.

Claude Code tự tải plugin của tổ chức / tài khoản claude.ai về và bật chúng mà không ghi vào `enabledPlugins`. Đã kiểm với `claude`
2.1.358 (Windows): id là `<tên>@synced` (cả `claude plugin list --json` lẫn `plugins[].source` của system/init); chúng nạp khi nguồn
setting có `user` (run làm việc, run có connector), KHÔNG nạp với `--setting-sources ""` (lượt một lần, review/eval không connector);
`--settings {"enabledPlugins": {"<id>": false}}` gỡ được plugin cùng hook/skill của nó mà không đụng `<cùng tên>@inline` (`--plugin-dir`).

Bố cục đã thấy (chỉ ĐỌC, không bao giờ ghi):
    synced/<tài khoản>_<tổ chức>/manifest.json                      {"plugins": [{"name", "pluginId", "generation"…}]}
    synced/<tài khoản>_<tổ chức>/<thư mục>[~gN]/.claude-plugin/plugin.json   N = thế hệ; cũ và mới nằm cạnh nhau
Tên thật nằm trong plugin.json: tên thư mục (và tên trong manifest) có thể là UUID. Gom tên của MỌI tài khoản/tổ chức/thế hệ: không biết
chắc CLI sẽ chọn cái nào, còn tắt thừa một id không có mặt thì vô hại. File thiếu/hỏng/bố cục lạ → bỏ qua, không bao giờ làm hỏng run.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any

from .plugins import _hook_events, _manifest_name, _read_json

SUFFIX = "@synced"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_GENERATION_RE = re.compile(r"~g\d+$")


def config_dirs(*extra: Path | None) -> list[Path]:
    """Thư mục cấu hình claude mà run có thể dùng: mặc định của daemon, `~/.claude` (run model local gỡ CLAUDE_CONFIG_DIR) + `extra`
    (thư mục riêng của tài khoản)."""
    from .transfer_sessions import claude_home

    dirs = [claude_home()]
    if os.environ.get("CFHARNESS_TESTING") != "1":  # test không bao giờ đọc ~/.claude thật
        dirs.append(Path.home() / ".claude")
    return list(dict.fromkeys([*dirs, *(Path(d) for d in extra if d is not None)]))


def _stamp(p: Path) -> tuple[int, int] | None:
    try:
        st = p.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


@lru_cache(maxsize=512)
def _plugin_info(path: Path, _stamps: tuple[Any, ...]) -> tuple[str | None, tuple[str, ...]]:
    return _manifest_name(path), tuple(_hook_events(path))


@lru_cache(maxsize=64)
def _listed_names(manifest: Path, _stamp_: tuple[int, int] | None) -> tuple[str, ...]:
    """Tên trong manifest.json — gồm cả plugin đã liệt kê nhưng chưa tải xong (sẽ xuất hiện giữa run)."""
    items = _read_json(manifest).get("plugins")
    return tuple(str(x["name"]) for x in items if isinstance(x, dict) and x.get("name")) if isinstance(items, list) else ()


def _subdirs(p: Path) -> list[Path]:
    try:
        return sorted(d for d in p.iterdir() if not d.name.startswith(".") and d.is_dir())
    except OSError:
        return []


def discover(dirs: Iterable[Path]) -> dict[str, list[str]]:
    """`{<tên>@synced: [sự kiện hook]}` của mọi plugin đồng bộ trong các thư mục cấu hình (chỉ `stat` khi file không đổi)."""
    found: dict[str, set[str]] = {}

    def add(name: str | None, hooks: Iterable[str] = ()) -> None:
        if name and _NAME_RE.match(name):
            found.setdefault(name + SUFFIX, set()).update(hooks)

    for d in dirs:
        for bucket in _subdirs(Path(d) / "plugins" / "synced"):
            manifest = bucket / "manifest.json"
            for n in _listed_names(manifest, _stamp(manifest)):
                add(n)
            for p in _subdirs(bucket):
                pj = p / ".claude-plugin" / "plugin.json"
                name, hooks = _plugin_info(p, (_stamp(pj), _stamp(p / "hooks" / "hooks.json")))
                add(name or _GENERATION_RE.sub("", p.name), hooks)
    return {k: sorted(v) for k, v in sorted(found.items())}


def keep_enabled(claude_cfg: dict[str, Any]) -> bool:
    """`runtime.claude.isolation.allow_synced_plugins` (mặc định false = tắt trong run)."""
    return bool((claude_cfg.get("isolation") or {}).get("allow_synced_plugins"))


def turn_off(settings: dict[str, Any], ids: Iterable[str]) -> dict[str, Any]:
    """Bản sao `settings` có thêm `enabledPlugins[<id>] = false`; mục khác giữ nguyên."""
    off = {i: False for i in ids}
    if not off:
        return settings
    cur = settings.get("enabledPlugins")
    return {**settings, "enabledPlugins": {**(cur if isinstance(cur, dict) else {}), **off}}
