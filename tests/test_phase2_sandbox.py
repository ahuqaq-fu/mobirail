"""Phase 2 自动化验收测试：双模式物理沙箱、文件边界校验、冲突拦截与并行调度集成。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from app.adapters.base import BaseAdapter, ExecuteResult, TestResult
from app.adapters.codex_native import CodexAdapter
from app.database import Database
from app.orchestrator import WorkflowOrchestrator
from app.sandbox import WorkspaceSandboxManager
from app.security import SecurityManager


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init")
    _git(repo_dir, "config", "user.name", "Tester")
    _git(repo_dir, "config", "user.email", "tester@local")
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo_dir / "shared.txt").write_text("line1\nline2\n", encoding="utf-8")
    (repo_dir / ".gitignore").write_text(".env\n", encoding="utf-8")
    (repo_dir / ".env").write_text("API_MODE=sandbox_test\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md", "shared.txt", ".gitignore")
    _git(repo_dir, "commit", "-m", "initial")


def _seed_task(db: Database, task_id: str, workspace_dir: Path, permission_mode: str = "workspace_write") -> None:
    db.create_task_envelope(
        task_id=task_id,
        flow_id="default",
        current_slot_id="slot_1",
        author_agent="agent_test",
        lock_state="running",
        envelope_data={
            "task_id": task_id,
            "original_prompt": "Phase 2 test task",
            "workspace_dir": str(workspace_dir),
            "permission_mode": permission_mode,
        },
    )


class _RecordingAdapter(BaseAdapter):
    adapter_type = "cli_mcp"

    def __init__(self, endpoint_config: dict[str, Any], recorded: list[dict[str, Any]], label: str) -> None:
        super().__init__(endpoint_config)
        self.recorded = recorded
        self.label = label

    async def test_connection(self) -> TestResult:
        return TestResult(ok=True, latency_ms=1, message="ok")

    async def execute(self, system_prompt: str, user_prompt: str) -> ExecuteResult:
        wd = Path(str(self.endpoint_config.get("working_dir") or ""))
        self.recorded.append({
            "label": self.label,
            "working_dir": str(wd),
            "sandbox_isolated": self.endpoint_config.get("sandbox_isolated"),
            "sandbox_write": self.endpoint_config.get("sandbox_write"),
        })
        if wd.is_dir():
            (wd / f"{self.label}.txt").write_text(f"written by {self.label}\n", encoding="utf-8")
        if self.label == "lead":
            payload = {
                "task_id": "t_orch",
                "step_order": 1,
                "role_name": "规划",
                "author_agent": "a_lead",
                "status": "completed",
                "summary": "lead done",
                "deliverable": "lead deliverable",
                "next_action": "proceed",
            }
            return ExecuteResult(ok=True, output=json.dumps(payload, ensure_ascii=False), latency_ms=5)
        return ExecuteResult(ok=True, output=f"{self.label} report", latency_ms=5)


class Phase2SandboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = Database(self.root / "test.db")
        self.db.init_db()
        self.mgr = WorkspaceSandboxManager(self.db, sandbox_root=self.root / "wt")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_git_worktree_three_way_parallel_merge_and_cleanup(self) -> None:
        repo = self.root / "repo"
        _init_git_repo(repo)
        task_id = "task_p2_git"
        _seed_task(self.db, task_id, repo)

        h1 = self.mgr.provision(task_id=task_id, branch_key="w1", source_dir=repo, allowed_paths=["a.py"])
        h2 = self.mgr.provision(task_id=task_id, branch_key="w2", source_dir=repo, allowed_paths=["b.py"])
        h3 = self.mgr.provision(task_id=task_id, branch_key="w3", source_dir=repo, allowed_paths=["docs/"])

        self.assertEqual(h1.mode, "git_worktree")
        self.assertEqual(len({h1.sandbox_dir, h2.sandbox_dir, h3.sandbox_dir}), 3)
        # 验证 .env 自动安全透传到隔离沙箱
        self.assertTrue((h1.sandbox_dir / ".env").is_file())

        barrier = Barrier(3, timeout=10)
        def write_branch(path, body):
            start = perf_counter()
            barrier.wait()
            path.parent.mkdir(exist_ok=True)
            path.write_text(body, encoding="utf-8")
            return start, perf_counter()

        writes = [(h1.sandbox_dir / "a.py", "print('a')\n"),
                  (h2.sandbox_dir / "b.py", "print('b')\n"),
                  (h3.sandbox_dir / "docs/note.md", "# Note\n")]
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(write_branch, *pair) for pair in writes]
            spans = [future.result() for future in futures]
        self.assertLess(max(a for a, _ in spans), min(b for _, b in spans))

        pre = self.mgr.precheck_task(task_id)
        self.assertFalse(pre["has_conflicts"])
        self.assertTrue(pre["can_auto_merge"])
        self.assertEqual(pre["unique_changed_files"], ["a.py", "b.py", "docs/note.md"])

        res = self.mgr.merge_task(task_id)
        self.assertTrue(res["ok"], res)
        for handle, (path, body) in zip((h1, h2, h3), writes):
            self.assertEqual((repo / path.relative_to(handle.sandbox_dir)).read_text(encoding="utf-8"), body)
        self.assertTrue((repo / "a.py").is_file())
        self.assertTrue((repo / "b.py").is_file())
        self.assertTrue((repo / "docs" / "note.md").is_file())

        # 验证临时 worktree 目录和临时分支已 100% 清理
        self.assertFalse(h1.sandbox_dir.exists())
        self.assertFalse(h2.sandbox_dir.exists())
        self.assertFalse(h3.sandbox_dir.exists())
        branches = _git(repo, "branch", "--list", "mobirail/*").stdout.strip()
        self.assertEqual(branches, "")

    def test_overlap_conflict_and_out_of_bounds_blocked(self) -> None:
        repo = self.root / "repo_conflict"
        _init_git_repo(repo)
        task_id = "task_p2_conflict"
        _seed_task(self.db, task_id, repo)

        h1 = self.mgr.provision(task_id=task_id, branch_key="w1", source_dir=repo, allowed_paths=["shared.txt"])
        h2 = self.mgr.provision(task_id=task_id, branch_key="w2", source_dir=repo, allowed_paths=["other.txt"])

        (h1.sandbox_dir / "shared.txt").write_text("branch 1 edit\n", encoding="utf-8")
        # w2 既与 w1 冲突，又越过了 allowed_paths 边界
        (h2.sandbox_dir / "shared.txt").write_text("branch 2 edit\n", encoding="utf-8")

        pre = self.mgr.precheck_task(task_id)
        self.assertTrue(pre["has_conflicts"])
        self.assertIn("shared.txt", pre["overlap_files"])
        self.assertIn("w2", pre["out_of_bounds"])
        self.assertFalse(pre["can_auto_merge"])

        # 合并必须被拦截，原目录内容保持丝毫无损
        merged = self.mgr.merge_task(task_id)
        self.assertFalse(merged["ok"])
        self.assertEqual(merged["reason"], "file_overlap_conflict")
        self.assertEqual((repo / "shared.txt").read_text(encoding="utf-8"), "line1\nline2\n")

        # 放弃并清理全部临时分支
        disc = self.mgr.discard_task(task_id)
        self.assertTrue(disc["ok"])
        self.assertFalse(h1.sandbox_dir.exists())
        self.assertFalse(h2.sandbox_dir.exists())

    def test_non_git_chinese_path_fallback(self) -> None:
        folder = self.root / "中文工作目录"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "doc.md").write_text("原始内容\n", encoding="utf-8")

        task_id = "task_p2_nongit"
        _seed_task(self.db, task_id, folder)

        h1 = self.mgr.provision(task_id=task_id, branch_key="w1", source_dir=folder)
        h2 = self.mgr.provision(task_id=task_id, branch_key="w2", source_dir=folder)

        self.assertEqual(h1.mode, "isolated_copy")
        # 严禁向普通文件夹初始化 .git
        self.assertFalse((folder / ".git").exists())

        (h1.sandbox_dir / "doc.md").write_text("原始内容\n追加段落1\n", encoding="utf-8")
        (h2.sandbox_dir / "new_file.md").write_text("新文档\n", encoding="utf-8")

        pre = self.mgr.precheck_task(task_id)
        self.assertTrue(pre["can_auto_merge"])
        self.assertEqual(pre["unique_changed_files"], ["doc.md", "new_file.md"])

        res = self.mgr.merge_task(task_id)
        self.assertTrue(res["ok"])
        self.assertIn("追加段落1", (folder / "doc.md").read_text(encoding="utf-8"))
        self.assertTrue((folder / "new_file.md").is_file())
        self.assertFalse(h1.sandbox_dir.exists())
        self.assertFalse(h2.sandbox_dir.exists())

    def test_codex_dynamic_write_permission_guard(self) -> None:
        ad_default = CodexAdapter({"command": "codex"})
        ad_isolated = CodexAdapter({"command": "codex", "sandbox_isolated": True, "sandbox_write": True})
        self.assertFalse(
            ad_default.endpoint_config.get("sandbox_isolated") is True
            and ad_default.endpoint_config.get("sandbox_write") is True
        )
        self.assertTrue(
            ad_isolated.endpoint_config.get("sandbox_isolated") is True
            and ad_isolated.endpoint_config.get("sandbox_write") is True
        )

    async def test_orchestrator_parallel_branches_receive_isolated_dirs(self) -> None:
        repo = self.root / "repo_orch"
        _init_git_repo(repo)
        task_id = "t_orch"
        _seed_task(self.db, task_id, repo)

        self.db.create_agent(
            agent_id="a_lead",
            display_name="Lead",
            adapter_type="cli_mcp",
            endpoint_config={"command": "echo"},
            capabilities=["code"],
            status="idle",
        )
        self.db.create_agent(
            agent_id="a_w1",
            display_name="W1",
            adapter_type="cli_mcp",
            endpoint_config={"command": "echo"},
            capabilities=["code"],
            status="idle",
        )

        recorded: list[dict[str, Any]] = []
        call_seq = {"n": 0}

        def factory(agent_cfg: dict[str, Any], _key: str | None) -> BaseAdapter:
            sid = str((agent_cfg.get("endpoint_config") or {}).get("sandbox_id") or "")
            label = "lead" if "_lead_" in sid else f"worker{call_seq['n']}"
            call_seq["n"] += 1
            return _RecordingAdapter(agent_cfg.get("endpoint_config") or {}, recorded, label)

        orch = WorkflowOrchestrator(
            self.db,
            SecurityManager(self.root),
            self.root,
            adapter_factory=factory,
        )
        orch.sandbox = self.mgr

        slot = {
            "slot_id": "slot_1",
            "step_order": 1,
            "role_name": "执行",
            "skill_path": None,
            "bots": [
                {"mode": "custom", "duty": "写模块1", "agent_id": "a_w1", "allowed_paths": ["worker1.txt", "worker0.txt"]},
            ],
        }
        leader = self.db.get_agent("a_lead")

        async def primary() -> tuple[Any, ExecuteResult, bool]:
            return await orch._invoke_agent_with_envelope(
                agent=leader,
                slot=slot,
                task_id=task_id,
                system_prompt="sys",
                user_prompt="usr",
            )

        outcome, reports = await orch._parallel_reports(task_id, slot, leader, "usr", primary)
        self.assertTrue(outcome[1].ok)
        self.assertEqual(len(reports), 1)
        self.assertEqual(len(recorded), 2)
        dirs = {r["working_dir"] for r in recorded}
        # 主责和并行成员必须各自拿到不同的物理沙箱目录，且都不等于原目录
        self.assertEqual(len(dirs), 2)
        self.assertNotIn(str(repo.resolve()), dirs)
        self.assertTrue(all(r["sandbox_isolated"] is True and r["sandbox_write"] is True for r in recorded))

        # 验证可通过 orch 接口完成合并并清理
        merge_res = orch.merge_task_sandboxes(task_id, allow_out_of_bounds=True)
        self.assertTrue(merge_res["ok"], merge_res)


if __name__ == "__main__":
    unittest.main()
