"""Bench song song nhiều repo (B4 nghiệm thu "khoá theo repo, lười" — docs/dev-notes/workspace-parallel.md).

    uv run python -m cfharness.dispatch.bench_parallel [--tasks 20 --repos 6 --agents 4 --work-s 0.4 --workspace parent|repo|mix]
    uv run python -m cfharness.dispatch.bench_parallel --scenario same-repo [--tasks 12 --agents 4]

Hub in-process trong thư mục tạm + FakeRuntime (không gọi `claude`, không tốn tiền) + repo git tạm. Mỗi task GHI vào đúng một repo
(lượt `Write` qua `GuardService.check` như hook thật; bị từ chối "repo bận" → thử lại sau 50 ms, như agent "làm việc khác rồi quay lại"),
rồi làm `--work-s` giây. Chạy hai chế độ:
- `before` = khoá lúc vào hàng như cũ (guard tắt → không khoá lười; thư mục cha khoá cả cây) + `max_in_progress` 1;
- `after`  = khoá lười theo repo + `teams.default_max_in_progress` 2.
In JSON: song song thực tế (tổng thời gian làm / thời gian tường), song song lý thuyết (mô phỏng xếp lịch lý tưởng: mỗi repo một người ghi,
mỗi agent ≤ max_in_progress task), tỉ lệ, tổng `workspace_locked` (số quãng chờ + giây) và số lần guard từ chối "repo bận".
`before` còn tắt `workspace.isolate_busy` (PR-B2), `after` dùng mặc định (bật).

`--scenario same-repo` (PR-B2): MỌI task ghi vào CÙNG một repo (workspace = repo). `before` = `workspace.isolate_busy: false` (task chờ khoá
lần lượt), `after` = bật (task thứ hai trở đi sang worktree riêng `cfh/<task>`). Cả hai: khoá lười + `max_in_progress` 2. Song song lý thuyết
tính KHÔNG có ràng buộc repo (mục tiêu của PR-B2: một repo không còn là nút thắt). Task Merge hub giao sau đó không tính vào thời gian làm.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_RE = re.compile(r"BENCH_REPO=([A-Za-z0-9_-]+)")


def _git(repo: Path, *args: str) -> None:
    from ..oscompat import no_window_kwargs

    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, **no_window_kwargs())


def _make_repos(ws: Path, n: int) -> list[str]:
    names = [f"repo{i}" for i in range(n)]
    for name in names:
        r = ws / name
        r.mkdir(parents=True)
        _git(r, "init", "-q", "-b", "main")
        (r / "README.md").write_text(name + "\n", encoding="utf-8")
        _git(r, "add", "-A")  # có commit đầu → worktree tách được (PR-B2)
        _git(r, "-c", "user.name=bench", "-c", "user.email=bench@localhost", "-c", "commit.gpgsign=false", "commit", "-qm", "init")
    return names


def ideal_makespan(plan: list[tuple[str, str]], work_s: float, mip: int, *, repo_exclusive: bool = True) -> float:
    """Xếp lịch tham lam theo thứ tự task (như dispatcher FIFO): task bắt đầu khi agent còn chỗ (< mip) và repo rảnh (`repo_exclusive`)."""
    t = 0.0
    running: list[tuple[float, str, str]] = []  # (kết thúc, agent, repo)
    pending = list(plan)
    while pending or running:
        started = True
        while started:
            started = False
            for i, (agent, repo) in enumerate(pending):
                busy_agent = sum(1 for _e, a, _r in running if a == agent)
                if busy_agent < mip and (not repo_exclusive or all(r != repo for _e, _a, r in running)):
                    running.append((t + work_s, agent, repo))
                    pending.pop(i)
                    started = True
                    break
        if not running:
            break
        running.sort()
        t = running[0][0]
        running = [x for x in running if x[0] > t]
    return t


def _wait_stats(hub: Any, ids: list[str]) -> tuple[Any, int]:
    waits = hub.store.conn.execute(
        f"SELECT COUNT(*), COALESCE(SUM((julianday(COALESCE(ended_at, strftime('%Y-%m-%dT%H:%M:%fZ','now'))) - julianday(started_at)) * 86400), 0) "
        f"FROM task_waits WHERE reason='workspace_locked' AND task_id IN ({','.join('?' * len(ids))})", ids).fetchone()
    run_waits = hub.store.conn.execute("SELECT COUNT(*) FROM events WHERE type='workspace.lock_blocked'").fetchone()[0]
    return waits, int(run_waits)


async def _run_mode(mode: str, *, tasks: int, repos: int, agents: int, work_s: float, workspace: str, scenario: str = "default",
                    isolate_busy: bool = True) -> dict[str, Any]:
    same = scenario == "same-repo"
    if same:
        repos, workspace = 1, "repo"
    base = Path(tempfile.mkdtemp(prefix=f"cfh-bench-{mode}-")).resolve()
    os.environ["CFHARNESS_HOME"] = str(base / "hub")
    for k, v in (("CFHARNESS_GRAPH_VECTOR", "off"), ("CFHARNESS_PROVIDER_PROBE", "off"), ("CFHARNESS_AUDIT_WATCH", "off"),
                 ("CFHARNESS_CONNECTORS_AUTO", "off"), ("CFHARNESS_HUBS_REGISTRY", str(base / "hubs.json"))):
        os.environ[k] = v
    from ..guard.locks import RepoLocks  # noqa: F401 — nạp sớm (đo không tính thời gian import)
    from ..hub import Hub
    from ..paths import HubPaths
    from ..runtime import FakeRuntime

    ws = base / "Workspace"
    names = _make_repos(ws, repos)
    paths = HubPaths.resolve()
    paths.ensure()
    denials = {"n": 0}
    work: dict[str, float] = {}

    class BenchRuntime(FakeRuntime):
        async def start(self, spec):  # type: ignore[no-untyped-def]
            h = await super().start(spec)
            m = REPO_RE.search(spec.prompt or "")
            asyncio.get_running_loop().create_task(self._work(spec.run_id, m.group(1) if m else None, spec.cwd))
            return h

        async def _work(self, run_id: str, repo: str | None, cwd: str | None) -> None:
            while (hub.store.get_run(run_id) or {}).get("status") != "running":
                await asyncio.sleep(0.01)
            if repo is None:  # task Merge hub giao (PR-B2) — không phải việc của bench: xong ngay, không tính thời gian làm
                while run_id not in self.gates:
                    await asyncio.sleep(0.01)
                self.gates[run_id].set()
                return
            # cwd trong repo (checkout chính hoặc worktree hub tách) → ghi ở đó; thư mục cha → ghi vào repo của task
            in_repo = bool(cwd) and os.path.exists(os.path.join(str(cwd), ".git"))
            target = (Path(str(cwd)) if in_repo else ws / repo) / f"out-{run_id}.txt"
            while True:
                res = await hub.guard.check({"run_id": run_id, "channel": "hook", "tool_name": "Write", "cwd": str(ws),
                                             "tool_input": {"file_path": str(target), "content": "x\n"}})
                if res.get("decision") == "allow":
                    break
                denials["n"] += 1
                await asyncio.sleep(0.05)
            t0 = time.monotonic()
            await asyncio.sleep(work_s)
            work[run_id] = time.monotonic() - t0
            while run_id not in self.gates:
                await asyncio.sleep(0.01)
            self.gates[run_id].set()

    rt = BenchRuntime(hold=True)
    hub = Hub(paths, runtime=rt)
    hub.config.set("workspace.allowed_roots", [str(base)])
    hub.config.set("tasks.tick_s", 0.05)
    hub.config.set("hub.max_concurrent_runs", 64)
    mip = 1 if mode == "before" and not same else 2
    hub.config.set("teams.default_max_in_progress", mip)
    if mode == "before" or not isolate_busy:
        hub.config.set("workspace.isolate_busy", False)  # PR-B2 tắt: repo bận → chờ khoá
    if mode == "before":
        if not same:
            hub.config.set("guard.enabled", False)  # không có hook → khoá lúc vào hàng như trước PR (thư mục cha = khoá cả cây)
    hub.start()
    agent_ids = [f"w{i}" for i in range(agents)]
    for a in agent_ids:
        hub.agents.create({"id": a, "name": a})
    hub.teams.create({"id": "bench", "name": "bench", "members": [{"agent_id": a, "role": "worker"} for a in agent_ids]})
    plan: list[tuple[str, str]] = []
    t_start = time.monotonic()
    ids = []
    for i in range(tasks):
        agent, repo = agent_ids[i % agents], names[i % repos]
        plan.append((agent, repo))
        kind = workspace if workspace != "mix" else ("parent" if i % 2 == 0 else "repo")
        path = str(ws) if kind == "parent" else str(ws / repo)
        t = hub.tasks.create({"team": "bench", "assignee": agent, "title": f"t{i} {repo}", "body": f"BENCH_REPO={repo}",
                              "workspace": {"kind": "dir", "path": path}})
        ids.append(t["id"])
    deadline = time.monotonic() + max(120.0, tasks * work_s * 4)
    while time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        rows = [hub.tasks.row(t) for t in ids]
        if all(r["status"] in ("done", "failed", "blocked", "cancelled") for r in rows):
            break
    wall = time.monotonic() - t_start
    rows = [hub.tasks.row(t) for t in ids]
    waits, run_waits = _wait_stats(hub, ids)  # đồng bộ: hub đã xong việc, chỉ đọc số đếm
    total_work = sum(work.values())
    ideal = ideal_makespan(plan, work_s, mip, repo_exclusive=not same)
    actual_par = total_work / wall if wall else 0.0
    theo_par = (tasks * work_s) / ideal if ideal else 0.0
    hub.runs.shutting_down = True
    hub.store.close()
    isolated = sum(1 for r in rows if isinstance((r.get("workspace") or {}).get("isolation"), dict))
    return {"mode": mode, "scenario": scenario, "isolate_busy": bool(isolate_busy and mode != "before"), "isolated_tasks": isolated,
            "workspace": workspace, "tasks": tasks, "repos": repos, "agents": agents, "max_in_progress": mip,
            "done": sum(1 for r in rows if r["status"] == "done"), "wall_s": round(wall, 2), "ideal_s": round(ideal, 2),
            "parallelism_actual": round(actual_par, 2), "parallelism_theoretical": round(theo_par, 2),
            "ratio": round(actual_par / theo_par, 2) if theo_par else None,
            "workspace_locked_waits": int(waits[0] or 0), "workspace_locked_s": round(float(waits[1] or 0), 1),
            "lock_blocked_events": int(run_waits), "guard_busy_denials": denials["n"]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m cfharness.dispatch.bench_parallel", description=__doc__.split("\n\n")[0])
    ap.add_argument("--tasks", type=int, default=20)
    ap.add_argument("--repos", type=int, default=6)
    ap.add_argument("--agents", type=int, default=4)
    ap.add_argument("--work-s", type=float, default=0.4)
    ap.add_argument("--workspace", choices=("parent", "repo", "mix"), default="parent")
    ap.add_argument("--mode", choices=("before", "after", "both"), default="both")
    ap.add_argument("--scenario", choices=("default", "same-repo"), default="default")
    ap.add_argument("--no-isolate-busy", action="store_true", help="`after` với workspace.isolate_busy=false (so riêng tác dụng của PR-B2)")
    a = ap.parse_args(argv)
    out = []
    for mode in (("before", "after") if a.mode == "both" else (a.mode,)):
        out.append(asyncio.run(_run_mode(mode, tasks=a.tasks, repos=a.repos, agents=a.agents, work_s=a.work_s, workspace=a.workspace,
                                         scenario=a.scenario, isolate_busy=not a.no_isolate_busy)))
    json.dump(out if len(out) > 1 else out[0], sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
