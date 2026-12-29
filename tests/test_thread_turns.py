from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import create_app
from app.security import verify_local_token


class TaskTurnsEndToEndTests(unittest.TestCase):
    """多轮追加接口端到端测试：无真实网络、无执行器、无外部进程。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.app = self._build_app()
        self.client = TestClient(self.app, base_url="http://127.0.0.1")
        self.orch = self.app.state.orchestrator
        self.db = self.orch.db
        patcher = patch.object(self.orch, "launch_task_background")
        self.launch = patcher.start()
        self.addCleanup(patcher.stop)

    def _build_app(self):
        app = create_app(self.tmp, force_fallback_vault=True, enable_ntfy_listener=False)
        app.dependency_overrides[verify_local_token] = lambda: {"sub": "tester"}
        return app

    def _new_task(self, prompt):
        return self.orch.create_task(prompt=prompt)["task_id"]

    def _row(self, tid):
        return self.db.get_task_envelope(tid)

    def _complete(self, tid, answer):
        row = self._row(tid)
        self.db.update_envelope_cas_once(
            task_id=tid,
            expected_version=row["version"],
            envelope_data={**row["envelope"], "task_status": "completed", "deliverable": answer},
            current_slot_id=row["current_slot_id"],
            author_agent="system",
            lock_state="completed",
        )

    def _append(self, tid, prompt, version=None):
        if version is None:
            version = self._row(tid)["version"]
        return self.client.post(
            f"/api/tasks/{tid}/turns",
            json={"prompt": prompt, "expected_version": version},
        )

    def _tasks(self, client=None):
        data = (client or self.client).get("/api/tasks").json()
        return data["tasks"] if isinstance(data, dict) else data

    def _detail(self, tid, client=None):
        data = (client or self.client).get(f"/api/tasks/{tid}").json()
        return data.get("task", data) if isinstance(data, dict) else data

    def _turns(self, tid, client=None):
        rows = (client or self.client).get(f"/api/tasks/{tid}/turns").json()["turns"]
        return [{k: row[k] for k in ("prompt", "deliverable")} for row in rows]

    def _seed_three_turns(self):
        tid = self._new_task("第一问")
        self._complete(tid, "第一答")
        self.assertEqual(self._append(tid, "第二问").status_code, 202)
        self._complete(tid, "第二答")
        self.assertEqual(self._append(tid, "第三问").status_code, 202)
        return tid

    def test_two_turns_keep_single_task_and_history(self):
        tid = self._new_task("第一问")
        self._complete(tid, "第一答")
        self.launch.reset_mock()
        self.assertEqual(self._append(tid, "第二问").status_code, 202)
        self.launch.assert_called_once()
        tasks = self._tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_id"], tid)
        self.assertEqual(tasks[0]["original_prompt"], "第一问")
        self._complete(tid, "第二答")
        self.assertEqual(self._turns(tid), [{"prompt": "第一问", "deliverable": "第一答"}])
        self.assertEqual(self._detail(tid)["original_prompt"], "第二问")

    def test_three_turns_history_order_and_latest_prompt(self):
        tid = self._seed_three_turns()
        self.assertEqual(self._turns(tid), [
            {"prompt": "第一问", "deliverable": "第一答"},
            {"prompt": "第二问", "deliverable": "第二答"},
        ])
        self.assertEqual(self._detail(tid)["original_prompt"], "第三问")
        self.assertEqual(len(self._tasks()), 1)

    def test_export_contains_every_turn(self):
        tid = self._seed_three_turns()
        resp = self.client.get(f"/api/tasks/{tid}/export")
        self.assertEqual(resp.status_code, 200)
        for fragment in ("第一问", "第一答", "第二问", "第二答", "第三问"):
            self.assertIn(fragment, resp.text)

    def test_stale_version_rejected_without_launch(self):
        tid = self._new_task("第一问")
        self._complete(tid, "第一答")
        current = self._row(tid)["version"]
        self.launch.reset_mock()
        resp = self._append(tid, "第二问", version=current - 1)
        self.assertEqual(resp.status_code, 409)
        self.launch.assert_not_called()
        self.assertEqual(self._row(tid)["version"], current)

    def test_unfinished_task_rejected_without_launch(self):
        tid = self._new_task("第一问")  # 尚未 completed
        self.launch.reset_mock()
        resp = self._append(tid, "第二问")
        self.assertEqual(resp.status_code, 409)
        self.launch.assert_not_called()
        self.assertEqual(self._turns(tid), [])

    def test_concurrent_submissions_only_one_wins(self):
        tid = self._new_task("第一问")
        self._complete(tid, "第一答")
        version = self._row(tid)["version"]
        self.launch.reset_mock()
        barrier = Barrier(2, timeout=10)
        def compete(prompt):
            barrier.wait()
            return self._append(tid, prompt, version=version)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(compete, ["第二问", "竞争问"])
        self.assertEqual(sorted([first.status_code, second.status_code]), [202, 409])
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(len(self._tasks()), 1)

    def test_sessions_are_isolated(self):
        tid_a = self._new_task("会话甲第一问")
        tid_b = self._new_task("会话乙第一问")
        self._complete(tid_a, "甲答")
        self._complete(tid_b, "乙答")
        self.assertEqual(self._append(tid_a, "会话甲第二问").status_code, 202)
        self._complete(tid_a, "甲二答")
        self.assertEqual(self._turns(tid_b), [])
        self.assertEqual(self._detail(tid_b)["deliverable"], "乙答")
        self.assertEqual(self._detail(tid_b)["original_prompt"], "会话乙第一问")
        self.assertEqual(self._detail(tid_a)["original_prompt"], "会话甲第二问")
        self.assertEqual(len(self._tasks()), 2)

    def test_turns_persist_across_app_reopen(self):
        tid = self._seed_three_turns()
        reopened = TestClient(self._build_app(), base_url="http://127.0.0.1")  # 同一 tmp 目录重开应用
        self.assertEqual(self._turns(tid, reopened), [
            {"prompt": "第一问", "deliverable": "第一答"},
            {"prompt": "第二问", "deliverable": "第二答"},
        ])
        self.assertEqual(self._detail(tid, reopened)["original_prompt"], "第三问")
        self.assertEqual(self._tasks(reopened)[0]["original_prompt"], "第一问")

    def test_blank_prompt_rejected_without_side_effects(self):
        tid = self._new_task("第一问")
        self._complete(tid, "第一答")
        version = self._row(tid)["version"]
        self.launch.reset_mock()
        for blank in ("", "   ", "\n\t"):
            resp = self._append(tid, blank, version=version)
            self.assertIn(resp.status_code, (400, 422))
        self.launch.assert_not_called()
        self.assertEqual(self._row(tid)["version"], version)
        self.assertEqual(self._turns(tid), [])


if __name__ == "__main__":
    unittest.main()
