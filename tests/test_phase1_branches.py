"""Isolated provider fault injection with a real interpreter restart and SQLite."""
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import httpx
from app.main import create_app
from app.adapters.base import ExecuteResult


def fixture(root, uncertain=False):
    class Provider:
        async def execute(self, system, prompt):
            part = next((d for d in ("alpha", "beta") if "结果："+d+"。" in system), None)
            name = part or ("next" if "Stage2" in system else "lead")
            with (root/"calls").open("a", encoding="utf8") as f:
                f.write(name+"\n")
            if name=="beta" and (root/"crash").exists():
                await asyncio.sleep(.3)
                os._exit(37)  # dedicated child process only
            if name == "beta" and not (root/"retry").exists():
                if uncertain:
                    return ExecuteResult(False, "", 1, is_timeout=True)
                return ExecuteResult(False, "", 1, status_code=400, error_message="rejected")
            if name == "next":
                assert prompt.count("result-alpha")==prompt.count("result-beta")==1
                assert prompt.index("result-alpha") < prompt.index("result-beta")
            if not part:
                await asyncio.sleep(.02)
            output = "result-"+name
            if not part:
                output = json.dumps(dict(status="success",summary=name,deliverable=output,next_action="continue"))
            return ExecuteResult(True, output, 1)

    app = create_app(data_dir=root, force_fallback_vault=True, enable_ntfy_listener=False,
                      adapter_factory=lambda *_:Provider())
    app.state.orchestrator.ntfy_service = None  # 分支试验不向外部发送通知
    return app


async def first(root, uncertain=False):
    app = fixture(root, uncertain)
    db = app.state.db
    db.ensure_builtin_tool_pool()
    db.replace_workflow_slots("default", [
        dict(step_order=i, role_name=f"Stage{i}", bound_agent_id="builtin_antigravity",
             bots=[dict(duty=d,agent_id=None) for d in ("alpha","beta")] if i==1 else [])
        for i in (1,2)])
    orch = app.state.orchestrator
    tid = orch.create_task(prompt="isolated")["task_id"]
    detail = await orch.run_task(tid)
    assert detail["status"]=="failed", detail["summary"]
    (root/"tid").write_text(tid)
    return tid


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def test_restart_and_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ, LAO_DATA_DIR=tmp, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            await asyncio.to_thread(subprocess.run, [sys.executable, __file__, tmp], check=True,
                                    timeout=25, env=env)
            tid = (root/"tid").read_text()
            app = fixture(root)
            orch = app.state.orchestrator
            orch.recover_stale_state_on_startup()
            detail = orch.get_task_detail(tid)
            (root/"retry").touch()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1:12450") as client:
                url = f"/api/tasks/{tid}/resume"
                data = dict(expected_version=detail["version"],confirm=True)
                self.assertEqual((await client.post(url,json=data)).status_code,401)
                client.headers["X-DSH-Token"] = app.state.security.token
                self.assertEqual((await client.post(url,json=dict(data,confirm=False))).status_code,400)
                replies = await asyncio.gather(client.post(url,json=data),client.post(url,json=data))
                self.assertEqual(sorted(r.status_code for r in replies), [202,409])
                if tid in orch._running_tasks:
                    await asyncio.wait_for(orch._running_tasks[tid],10)
                self.assertEqual((await client.post(url,json=data)).status_code,409)
            final = orch.get_task_detail(tid)
            self.assertEqual(final["status"],"completed",final["summary"])
            self.assertEqual(len(final["step_results"]),2)
            calls = Counter((root/"calls").read_text().splitlines())
            print("restart",calls,flush=True)
            self.assertEqual(calls,dict(lead=1,alpha=1,beta=2,next=1))
            with app.state.db.connect() as c:
                self.assertEqual(c.execute("select sum(attempt) from branch_attempts").fetchone()[0],5)
            self.assertTrue(app.state.db.delete_task_record(tid))
            with app.state.db.connect() as c:
                self.assertEqual(c.execute("select count(*) from branch_attempts").fetchone()[0],0)

    async def test_process_loss_inflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"crash").touch()
            env = dict(os.environ, LAO_DATA_DIR=tmp, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            child = await asyncio.to_thread(subprocess.run, [sys.executable, __file__, tmp],
                                            timeout=25, env=env)
            self.assertEqual(child.returncode,37)
            app = fixture(root)
            orch = app.state.orchestrator
            orch.recover_stale_state_on_startup()
            record = app.state.db.list_task_envelopes()[0]
            self.assertEqual(record["envelope"]["task_status"],"stopped")
            with app.state.db.connect() as conn:
                states = dict(conn.execute("select member,state from branch_attempts"))
            self.assertEqual(states, {"lead":"success","worker-1":"success","worker-2":"inflight"})
            with self.assertRaises(ValueError):
                await orch.resume_task(record["task_id"],record["version"])

    async def test_stop_blocks_handoff(self):
        started = asyncio.Event()
        calls = []
        class Slow:
            async def execute(self, system, prompt):
                calls.append(system)
                started.set()
                await asyncio.sleep(30)
                return ExecuteResult(True,"late",1)
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(data_dir=Path(tmp),force_fallback_vault=True,
                             enable_ntfy_listener=False,adapter_factory=lambda *_:Slow())
            db = app.state.db
            db.ensure_builtin_tool_pool()
            db.replace_workflow_slots("default", [
                dict(step_order=i, role_name=f"Stage{i}", bound_agent_id="builtin_antigravity")
                for i in (1,2)])
            orch = app.state.orchestrator
            tid = orch.create_task(prompt="stop")["task_id"]
            job = orch.launch_task_background(tid)
            self.assertIs(job,orch.launch_task_background(tid))
            await asyncio.wait_for(started.wait(),5)
            await asyncio.wait_for(orch.force_stop_task(tid),5)
            self.assertTrue(job.done())
            result = orch.get_task_detail(tid)
            self.assertEqual(result["status"],"stopped")
            self.assertFalse(result["step_results"])
            self.assertEqual(len(calls),1)
            with self.assertRaises(ValueError):
                await orch.resume_task(tid,result["version"])

    async def test_timeout_not_replayed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tid = await first(root, True)
            orch = fixture(root).state.orchestrator
            with self.assertRaises(ValueError):
                await orch.resume_task(tid,orch.get_task_detail(tid)["version"])
            self.assertEqual(Counter((root/"calls").read_text().splitlines()),dict(lead=1,alpha=1,beta=1))


if __name__=="__main__":
    asyncio.run(first(Path(sys.argv[1])))
