"""Phase 3 自动化验收测试：RouterPolicy 异构打散、单路自愈、部分成功降级、精准单路补跑与防重放守恒。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from app.adapters.base import BaseAdapter, ExecuteResult, TestResult
from app.branch_ledger import UncertainDelivery
from app.database import Database
from app.orchestrator import WorkflowOrchestrator
from app.router_policy import RouterPolicy, infer_vendor
from app.security import SecurityManager


class _ScriptedAdapter(BaseAdapter):
    adapter_type = "cli_mcp"

    def __init__(self, handler: Any, endpoint_config: dict[str, Any] | None = None) -> None:
        super().__init__(endpoint_config or {})
        self._handler = handler

    async def test_connection(self) -> TestResult:
        return TestResult(ok=True, latency_ms=1, message="ok")

    async def execute(self, system_prompt: str, user_prompt: str) -> ExecuteResult:
        return self._handler(system_prompt, user_prompt)


class Phase3EngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = Database(self.root / "p3.db")
        self.db.init_db()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _add_agent(
        self,
        agent_id: str,
        name: str,
        *,
        vendor: str = "",
        caps: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.db.create_agent(
            agent_id=agent_id,
            display_name=name,
            adapter_type="cli_mcp",
            endpoint_config={"command": "echo", **({"vendor": vendor} if vendor else {})},
            capabilities=caps or ["text", "code"],
            status="idle",
        )

    def _seed_task(self, task_id: str) -> None:
        self.db.create_task_envelope(
            task_id=task_id,
            flow_id="default",
            current_slot_id="slot_1",
            author_agent="a_lead",
            lock_state="running",
            envelope_data={"task_id": task_id, "original_prompt": "Phase 3 验收任务"},
        )

    def test_router_policy_vendor_spread_and_cooldown(self) -> None:
        self._add_agent("a_openai", "Codex-1", vendor="openai")
        self._add_agent("a_google", "Gemini-1", vendor="google")
        self._add_agent("a_anthropic", "Claude-1", vendor="anthropic")

        policy = RouterPolicy(self.db, cooldown_sec=60.0)
        slot = {"required_capabilities": ["text"], "bound_agent_id": None}

        # 避让 openai 时必须优先选中非 openai 厂商
        chosen, _, _ = policy.resolve_agent_for_slot(slot, prefer_avoid_vendors={"openai"})
        self.assertIsNotNone(chosen)
        self.assertNotEqual(infer_vendor(chosen), "openai")

        # 置入冷却后不可被选中；cooldown=0 后可自动恢复
        policy.mark_agent_cooldown("a_google", cooldown_sec=0.0)
        recovered = policy.recover_expired_cooldowns()
        self.assertIn("a_google", recovered)
        self.assertEqual(self.db.get_agent("a_google")["status"], "idle")

    async def test_single_branch_self_healing_without_retrying_others(self) -> None:
        self._add_agent("a_lead", "Lead-OpenAI", vendor="openai")
        self._add_agent("a_w1", "Worker1-Google", vendor="google")
        self._add_agent("a_w2_bad", "Worker2-RateLimited", vendor="deepseek")
        self._add_agent("a_backup", "Backup-Claude", vendor="anthropic")
        task_id = "task_p3_heal"
        self._seed_task(task_id)

        calls: dict[str, int] = {}

        def factory(agent_cfg: dict[str, Any], _key: str | None) -> BaseAdapter:
            aid = agent_cfg["agent_id"]

            def handle(_sys: str, _usr: str) -> ExecuteResult:
                calls[aid] = calls.get(aid, 0) + 1
                if aid == "a_lead":
                    return ExecuteResult(
                        ok=True,
                        output=json.dumps({
                            "task_id": task_id,
                            "step_order": 1,
                            "role_name": "执行",
                            "author_agent": aid,
                            "status": "completed",
                            "summary": "lead ok",
                            "deliverable": "lead output",
                            "next_action": "continue",
                        }, ensure_ascii=False),
                        latency_ms=5,
                    )
                if aid == "a_w2_bad":
                    return ExecuteResult(
                        ok=False,
                        output="",
                        latency_ms=5,
                        error_message="429 rate limited",
                        status_code=429,
                        is_rate_limit=True,
                        not_submitted=True,
                    )
                return ExecuteResult(ok=True, output=f"{aid} completed", latency_ms=5)

            return _ScriptedAdapter(handle, agent_cfg.get("endpoint_config"))

        orch = WorkflowOrchestrator(self.db, SecurityManager(self.root), self.root, adapter_factory=factory)
        slot = {
            "slot_id": "slot_1",
            "step_order": 1,
            "role_name": "执行",
            "skill_path": None,
            "required_capabilities": ["text"],
            "bots": [
                {"mode": "custom", "duty": "模块一", "agent_id": "a_w1"},
                {"mode": "custom", "duty": "模块二", "agent_id": "a_w2_bad"},
            ],
        }
        leader = self.db.get_agent("a_lead")

        async def primary() -> tuple[Any, ExecuteResult, bool]:
            return await orch._invoke_agent_with_envelope(
                agent=leader, slot=slot, task_id=task_id, system_prompt="sys", user_prompt="usr"
            )

        outcome, reports = await orch._parallel_reports(task_id, slot, leader, "usr", primary)
        self.assertTrue(outcome[1].ok)
        self.assertEqual(len(reports), 2)
        self.assertEqual(reports[0]["status"], "completed")
        self.assertEqual(reports[1]["status"], "completed")
        # worker-2 触发 429 后自动切到备用模型自愈，主责和 worker-1 各仅调用 1 次
        self.assertEqual(calls.get("a_lead"), 1)
        self.assertEqual(calls.get("a_w1"), 1)
        self.assertEqual(calls.get("a_w2_bad"), 1)
        self.assertNotEqual(reports[1]["agent_id"], "a_w2_bad")
        self.assertEqual(self.db.get_agent("a_w2_bad")["status"], "cooldown")

    async def test_partial_success_and_surgical_single_branch_retry(self) -> None:
        self._add_agent("a_lead", "Lead", vendor="openai")
        self._add_agent("a_w1", "Worker1", vendor="google")
        self._add_agent("a_w2", "Worker2", vendor="anthropic")
        task_id = "task_p3_partial"
        self._seed_task(task_id)

        calls: dict[str, int] = {}
        fail_w2 = {"flag": True}

        def factory(agent_cfg: dict[str, Any], _key: str | None) -> BaseAdapter:
            aid = agent_cfg["agent_id"]

            def handle(_sys: str, usr: str) -> ExecuteResult:
                calls[aid] = calls.get(aid, 0) + 1
                if aid == "a_lead":
                    return ExecuteResult(
                        ok=True,
                        output=json.dumps({
                            "task_id": task_id,
                            "step_order": 1,
                            "role_name": "执行",
                            "author_agent": aid,
                            "status": "completed",
                            "summary": "lead ok",
                            "deliverable": "主责交付",
                            "next_action": "continue",
                        }, ensure_ascii=False),
                        latency_ms=5,
                    )
                if aid == "a_w2" and fail_w2["flag"]:
                    return ExecuteResult(
                        ok=False,
                        output="",
                        latency_ms=5,
                        error_message="bad request",
                        status_code=400,
                        not_submitted=True,
                    )
                if "补上边界判空" in usr:
                    return ExecuteResult(ok=True, output="worker2 修正后交付（已补边界判空）", latency_ms=5)
                return ExecuteResult(ok=True, output=f"{aid} 正常交付", latency_ms=5)

            return _ScriptedAdapter(handle, agent_cfg.get("endpoint_config"))

        orch = WorkflowOrchestrator(self.db, SecurityManager(self.root), self.root, adapter_factory=factory)
        # 故意把所有备用置为不可用（只留 a_lead/a_w1/a_w2 且 a_w2 报错时无他路可顶）
        # 模拟 a_w2 连续失败：这里用 disable 掉 a_lead/a_w1 的备用资格通过 exclude 机制验证降级
        self.db.update_agent("a_w2", capabilities=["text", "special_only"])
        slot = {
            "slot_id": "slot_1",
            "step_order": 1,
            "role_name": "执行",
            "skill_path": None,
            "required_capabilities": ["text", "special_only"],
            "bots": [
                {"mode": "custom", "duty": "模块一", "agent_id": "a_w1"},
                {"mode": "custom", "duty": "模块二", "agent_id": "a_w2"},
            ],
        }
        leader = self.db.get_agent("a_lead")

        async def primary() -> tuple[Any, ExecuteResult, bool]:
            return await orch._invoke_agent_with_envelope(
                agent=leader, slot=slot, task_id=task_id, system_prompt="sys", user_prompt="usr"
            )

        outcome, reports = await orch._parallel_reports(task_id, slot, leader, "usr", primary)
        self.assertTrue(outcome[1].ok)
        self.assertEqual(reports[0]["status"], "completed")
        self.assertEqual(reports[1]["status"], "failed")

        joined = orch._join_reports(outcome[0], leader, reports)
        self.assertIn("主责交付", joined.deliverable)
        self.assertIn("a_w1 正常交付", joined.deliverable)
        self.assertIn("失败待补", joined.deliverable)

        # 将该步历史写入任务信封，随后验证精准单路补跑 worker-2
        await orch.update_envelope_cas(
            task_id,
            lambda cur: (
                {
                    **cur["envelope"],
                    "deliverable": joined.deliverable,
                    "bot_reports": reports,
                    "step_history": [{
                        "slot_id": "slot_1",
                        "step_order": 1,
                        "role_name": "执行",
                        "deliverable": joined.deliverable,
                        "bot_reports": reports,
                    }],
                },
                "slot_1",
                "a_lead",
                "completed",
            ),
        )
        lead_before = calls.get("a_lead", 0)
        w1_before = calls.get("a_w1", 0)

        fail_w2["flag"] = False
        retry_res = await orch.retry_parallel_branch(task_id, "worker-2", note="补上边界判空")
        self.assertTrue(retry_res["ok"])
        self.assertIn("已补边界判空", retry_res["report"])
        # 主责与 worker-1 绝不被重复调用
        self.assertEqual(calls.get("a_lead", 0), lead_before)
        self.assertEqual(calls.get("a_w1", 0), w1_before)
        refreshed = self.db.get_task_envelope(task_id)["envelope"]
        self.assertIn("已补边界判空", refreshed["deliverable"])
        self.assertEqual(refreshed["bot_reports"][1]["status"], "completed")

    async def test_uncertain_delivery_never_auto_replayed(self) -> None:
        self._add_agent("a_lead", "Lead", vendor="openai")
        self._add_agent("a_w1", "WorkerTimeout", vendor="google")
        self._add_agent("a_backup", "Backup", vendor="anthropic")
        task_id = "task_p3_uncertain"
        self._seed_task(task_id)

        calls: dict[str, int] = {}

        def factory(agent_cfg: dict[str, Any], _key: str | None) -> BaseAdapter:
            aid = agent_cfg["agent_id"]

            def handle(_sys: str, _usr: str) -> ExecuteResult:
                calls[aid] = calls.get(aid, 0) + 1
                if aid == "a_lead":
                    return ExecuteResult(
                        ok=True,
                        output=json.dumps({
                            "task_id": task_id,
                            "step_order": 1,
                            "role_name": "执行",
                            "author_agent": aid,
                            "status": "completed",
                            "summary": "lead ok",
                            "deliverable": "lead ok",
                            "next_action": "continue",
                        }, ensure_ascii=False),
                        latency_ms=5,
                    )
                # 超时且结果未知，触发 branch_ledger 的 UncertainDelivery
                return ExecuteResult(ok=False, output="", latency_ms=10, error_message="timeout", is_timeout=True)

            return _ScriptedAdapter(handle, agent_cfg.get("endpoint_config"))

        orch = WorkflowOrchestrator(self.db, SecurityManager(self.root), self.root, adapter_factory=factory)
        slot = {
            "slot_id": "slot_1",
            "step_order": 1,
            "role_name": "执行",
            "skill_path": None,
            "required_capabilities": ["text"],
            "_checkpoint": {"step": 1, "round": 0},
            "bots": [{"mode": "custom", "duty": "超时分支", "agent_id": "a_w1"}],
        }
        leader = self.db.get_agent("a_lead")

        async def primary() -> tuple[Any, ExecuteResult, bool]:
            return await orch._invoke_agent_with_envelope(
                agent=leader, slot=slot, task_id=task_id, system_prompt="sys", user_prompt="usr"
            )

        with self.assertRaises(UncertainDelivery):
            await orch._parallel_reports(task_id, slot, leader, "usr", primary)
        # 绝不切到备用模型重放
        self.assertEqual(calls.get("a_backup", 0), 0)

    async def test_plan_team_supports_structured_allowed_paths_and_legacy_strings(self) -> None:
        self._add_agent("a_lead", "Lead", vendor="openai")
        self._add_agent("a_w1", "Worker1", vendor="google")
        task_id = "task_p3_plan"
        self._seed_task(task_id)

        def factory(agent_cfg: dict[str, Any], _key: str | None) -> BaseAdapter:
            def handle(_sys: str, _usr: str) -> ExecuteResult:
                return ExecuteResult(
                    ok=True,
                    output=json.dumps([
                        {"duty": "写后端路由", "allowed_paths": ["app/routers/"]},
                        {"duty": "写前端交互", "allowed_paths": ["frontend/"]},
                    ], ensure_ascii=False),
                    latency_ms=5,
                )

            return _ScriptedAdapter(handle, agent_cfg.get("endpoint_config"))

        orch = WorkflowOrchestrator(self.db, SecurityManager(self.root), self.root, adapter_factory=factory)
        leader = self.db.get_agent("a_lead")
        w1 = self.db.get_agent("a_w1")
        slot = {
            "slot_id": "slot_1",
            "step_order": 1,
            "role_name": "开发",
            "skill_path": None,
            "bots": [{"mode": "auto", "duty": "", "agent_id": "a_w1"}],
        }
        await orch._plan_team(task_id, slot, leader, "实现功能", [(slot["bots"][0], w1)])
        self.assertEqual(slot["_main_duty"], "写后端路由")
        self.assertEqual(slot["_main_allowed_paths"], ["app/routers/"])
        self.assertEqual(slot["bots"][0]["duty"], "写前端交互")
        self.assertEqual(slot["bots"][0]["allowed_paths"], ["frontend/"])


if __name__ == "__main__":
    unittest.main()
