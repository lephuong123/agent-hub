"""S7: `scripts/setup-hub-user.sh --realm` — chỉ kiểm cú pháp + nhánh lỗi trước bước root (không sudo, không chạy lệnh cài nào)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup-hub-user.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="không có bash")


def test_script_syntax_ok():
    assert subprocess.run([BASH, "-n", str(SCRIPT)], capture_output=True).returncode == 0


def test_realm_flag_requires_id():
    r = subprocess.run([BASH, str(SCRIPT), "--realm"], capture_output=True, text=True, timeout=20, env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 2 and "mã hệ" in (r.stdout + r.stderr)


def test_realm_mode_documented_and_single_script():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "realm_step" in text and "realm init" in text and "admin-create" in text
    assert 'WRITE:-}" != 1' in text  # mặc định chỉ in kế hoạch
    assert "studio-runbook.md" in text
