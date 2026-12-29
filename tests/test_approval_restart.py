"""Real process restart at an approval boundary. No external provider or device."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid


def fixture(root):
    from app.main import create_app
    from app.adapters.base import ExecuteResult

    class Provider:
        async def execute(self, system, prompt):
            role = "second" if "Stage2" in system else "first"
            with (root / "calls").open("a", encoding="utf8") as out:
                out.write(role + "\n")
            return ExecuteResult(True, json.dumps(dict(
                status="success", summary=role, deliverable="output-" + role,
                next_action="revise" if os.getenv("TEST_LIMIT") == "1" else "continue")), 1)

    app = create_app(data_dir=root, force_fallback_vault=True,
                     enable_ntfy_listener=False, adapter_factory=lambda *_: Provider())
    app.state.orchestrator.ntfy_service = None
    return app


async def exercise(root, phase):
    case = unittest.TestCase()
    app = fixture(root)
    orch = app.state.orchestrator
    marker = root / "gate.json"
    calls = root / "calls"
    final = os.environ["TEST_FINAL_GATE"] == "1"
    if phase == "wait":
        app.state.db.ensure_builtin_tool_pool()
        app.state.db.replace_workflow_slots("default", [
            dict(step_order=i, role_name=f"Stage{i}", bound_agent_id="builtin_antigravity",
                 require_approval=i == 1, ask_popup=i == 1, timeout_skip_sec=0)
            for i in ((1,) if final else (1, 2))])
        tid = orch.create_task(prompt="isolated approval", max_revisions=0)["task_id"]
        job = asyncio.create_task(orch.run_task(tid))
        async with asyncio.timeout(12):
            while tid not in orch._pending_gates:
                if job.done():
                    raise AssertionError(job.result())
                await asyncio.sleep(.02)
        detail = orch.get_task_detail(tid)
        case.assertEqual(detail["status"], "waiting_approval")
        marker.write_text(json.dumps(dict(task=tid, version=detail["version"],
                                          results=detail["step_results"])), encoding="utf8")
        if final:
            # Normal event-loop shutdown cancels the still-waiting coroutine.
            return
        # Simulate an abrupt exit in the dedicated worker.
        os._exit(0)

    gate = json.loads(marker.read_text(encoding="utf8"))
    tid = gate["task"]
    detail = orch.get_task_detail(tid)
    case.assertEqual(detail["status"], "waiting_approval")
    case.assertEqual(detail["version"], gate["version"])
    case.assertEqual(detail["step_results"], gate["results"])
    case.assertEqual(calls.read_text().splitlines(), ["first"])
    mobile = app.state.mobile
    mobile.devices = {"test-phone": 1}
    request = dict(op="approve", task=tid, version=detail["version"], id=str(uuid.uuid4()))
    reply = await mobile.command("test-phone", request)
    case.assertNotIn("error", reply)
    case.assertEqual(await mobile.command("test-phone", request), reply)
    async with asyncio.timeout(12):
        while orch.get_task_detail(tid)["status"] != "completed":
            await asyncio.sleep(.02)
    case.assertIn("error", await mobile.command("test-phone", dict(request, id=str(uuid.uuid4()))))
    expected = ["first"] if final or os.getenv("TEST_LIMIT") == "1" else ["first", "second"]
    case.assertEqual(calls.read_text().splitlines(), expected)
    case.assertEqual(len(orch.get_task_detail(tid)["step_results"]), len(expected))


class ApprovalRestart(unittest.TestCase):
    def test_mobile_approval_after_restart(self):
        self._restart(False)

    def test_final_approval_after_orderly_shutdown(self):
        self._restart(True)

    def test_revision_limit_does_not_dispatch_next_slot(self):
        self._restart(False, limit=True)

    def _restart(self, final, limit=False):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, LAO_DATA_DIR=tmp, TEST_FINAL_GATE=str(int(final)), TEST_LIMIT=str(int(limit)),
                       PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            for phase in ("wait", "approve"):
                subprocess.run([sys.executable, __file__, phase], env=env,
                               check=True, timeout=25)


if __name__ == "__main__":
    if sys.argv[1:] in (["wait"], ["approve"]):
        asyncio.run(exercise(Path(os.environ["LAO_DATA_DIR"]), sys.argv[1]))
    else:
        unittest.main()
