#!/usr/bin/env python3
"""Đo `take_checkpoint` + `compute_diff` (src/cfharness/workspace.py) trên một repo git tạm — không đụng hub.

    uv run python scripts/bench_workspace_diff.py [--untracked 3000] [--modified 300] [--junk 3000]

Repo tạm: `modified` file track bị sửa, `untracked` file mới bình thường, `junk` file trong `node_modules.old-1/` (không gitignore) — đều
tạo SAU checkpoint, như một run vừa ghi ra. In thời gian từng bước; chạy cùng script ở hai commit để so trước/sau.
"""

from __future__ import annotations

import argparse
import subprocess
import tempfile
import time
from pathlib import Path

from cfharness.workspace import compute_diff, take_checkpoint


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True, capture_output=True)


def fill(base: Path, n: int, text: str) -> None:
    for i in range(n):
        p = base / f"d{i // 100}" / f"f{i}.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{text} {i}\n" * 20, encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--untracked", type=int, default=3000)
    ap.add_argument("--modified", type=int, default=300)
    ap.add_argument("--junk", type=int, default=3000)
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="cfh-bench-", ignore_cleanup_errors=True) as tmp:
        repo, store = Path(tmp) / "repo", Path(tmp) / "store"
        repo.mkdir()
        git(repo, "init", "-q")
        fill(repo / "src", max(a.modified, 1), "gốc")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        t = time.perf_counter()
        cp = take_checkpoint(repo, store)
        print(f"checkpoint: {time.perf_counter() - t:.2f}s")
        fill(repo / "src", a.modified, "sửa")
        fill(repo / "new", a.untracked, "mới")
        fill(repo / "node_modules.old-1", a.junk, "rác")
        t = time.perf_counter()
        d = compute_diff(cp, store)
        print(f"diff: {time.perf_counter() - t:.2f}s  file={d['stat']['files']} truncated={d['truncated']} revertible={d['revertible']}")


if __name__ == "__main__":
    main()
