import tempfile
import unittest
from unittest.mock import patch
from app.main import create_app


class TaskListTest(unittest.TestCase):
    def test_page_totals(self):
        with tempfile.TemporaryDirectory() as tmp:
            orch = create_app(tmp).state.orchestrator
            self.assertEqual(orch.list_tasks(), [])
            ids = [orch.create_task(prompt="sample")["task_id"] for _ in range(3)]
            for tid, values in zip(ids, ([12, -3, 8], [7])):
                for ms in values:
                    orch.db.add_execution_log(task_id=tid, slot_id=None, agent_id=None,
                                              status="completed", summary="", duration_ms=ms)
            with patch.object(orch.db, "list_execution_logs", side_effect=AssertionError), patch.object(
                orch.db, "execution_totals", wraps=orch.db.execution_totals
            ) as grouped:
                rows = orch.list_tasks()
                grouped.assert_called_once()
            self.assertEqual({r["task_id"]: r["total_duration_ms"] for r in rows},
                             dict(zip(ids, [20, 7, 0])))
            self.assertEqual(len(orch.list_tasks(1)), 1)
