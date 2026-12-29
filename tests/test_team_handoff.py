"""No user data, live executors or task publication."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from app.main import create_app
from app.adapters.base import ExecuteResult


class Teams(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, counts, fail=None, redo=False, auto=False, invalid=False):
        calls = []
        live = set()
        peak = 0
        revised = False
        class Mock:
            async def execute(self, sys, prompt):
                nonlocal peak, revised
                step = next(i for i in range(len(counts)) if f"Stage{i}" in sys)
                if "你只做分工规划" in sys:
                    assert f"job{step}.0" in prompt
                    if step: assert f"part{step-1}.1" in prompt
                    parts=[f"lead{step}"]+[f"job{step}.{j}" for j in range(1,counts[step])]
                    return ExecuteResult(ok=True,output=json.dumps(parts if not invalid else ["x"]*len(parts)),latency_ms=2)
                if auto and counts[step] and "并行成员" not in sys: assert f"lead{step}" in sys
                part = next((j for j in range(counts[step]) if f"job{step}.{j}" in sys), None) if "并行成员" in sys else None
                name = f"part{step}.{part}" if part is not None else f"main{step}"
                assert not live or live=={(step,n) for _,n in live}
                live.add((step,name))
                peak=max(peak,len(live))
                calls.append((step,name,prompt))
                await asyncio.sleep(0.008 if part==0 else 0.001)
                live.remove((step,name))
                if name==fail:
                    return ExecuteResult(ok=False,output="",error_message="blocked",latency_ms=3)
                action="continue"
                if redo and step==1 and not revised and part is None:
                    action="revise"
                    revised=True
                output=name if part is not None else json.dumps(dict(status="success",summary="ok",deliverable=name,next_action=action))
                return ExecuteResult(ok=True,output=output,latency_ms=3)

        with tempfile.TemporaryDirectory() as tmp:
            app=create_app(data_dir=Path(tmp),force_fallback_vault=True,adapter_factory=lambda *_:Mock(),enable_ntfy_listener=False)
            app.state.orchestrator.ntfy_service = None  # 只测岗位交接，不请求通知服务
            db=app.state.db
            db.ensure_builtin_tool_pool()
            slots=[dict(step_order=i+1,role_name=f"Stage{i}",bound_agent_id="builtin_antigravity",
                        bots=[dict(mode="auto",agent_id=None) if auto and j else dict(duty=f"job{i}.{j}",agent_id=None) for j in range(n)])
                   for i,n in enumerate(counts)]
            db.replace_workflow_slots("default",slots)
            orch=app.state.orchestrator
            task=orch.create_task(prompt="original")
            result=await asyncio.wait_for(orch.run_task(task["task_id"]),10)
            return result,calls,peak

    async def test_transitions(self):
        sizes=[0,2,3,0,1]
        result,calls,peak=await self.exercise(sizes)
        self.assertEqual(result["status"],"completed",result["summary"])
        self.assertEqual(peak,3)
        self.assertEqual(len(result["step_results"]),len(sizes))
        for i,n in enumerate(sizes):
            inputs=[text for step,_,text in calls if step==i]
            self.assertEqual(len(inputs),n+1)
            self.assertEqual(len(set(inputs)),1)
            if i:
                self.assertIn(f"main{i-1}",inputs[0])
                for j in range(sizes[i-1]):
                    self.assertEqual(inputs[0].count(f"part{i-1}.{j}"),1)
            if i>=2:self.assertNotIn(f"main{i-2}",inputs[0])
        self.assertIn("part4.0",result["deliverable"])
        self.assertIn("main4",result["deliverable"])
        self.assertLess(result["step_results"][1]["deliverable"].index("part1.0"),result["step_results"][1]["deliverable"].index("part1.1"))

    async def test_failure_blocks_handoff(self):
        result,calls,_=await self.exercise([0,2,0],fail="part1.1")
        self.assertEqual(result["status"],"failed")
        self.assertFalse(any(i==2 for i,_,_ in calls))

    async def test_revise(self):
        result,calls,_=await self.exercise([1,2,0],redo=True)
        self.assertEqual(result["status"],"completed")
        self.assertEqual([i for i,n,_ in calls if n.startswith("main")],[0,1,0,1,2])
        self.assertIn("part1.1",[u for i,n,u in calls if n=="main0"][-1])
        self.assertNotIn("上一岗位交付正文",[u for i,n,u in calls if n=="main0"][-1])

    async def test_auto_mixed(self):
        result,calls,_=await self.exercise([2,3,0],auto=True)
        self.assertEqual(result["status"],"completed",result["summary"])
        for i in range(2):
            step=result["step_results"][i]
            self.assertEqual(step["main_duty"],f"lead{i}")
            self.assertEqual([b["duty"] for b in step["bot_reports"]],[f"job{i}.{j}" for j in range(2+i)])
        self.assertIn("part1.2",calls[-1][-1])

    async def test_duplicate_plan(self):
        result,calls,_=await self.exercise([2,0],auto=True,invalid=True)
        self.assertEqual(result["status"],"failed")
        self.assertFalse(calls)
