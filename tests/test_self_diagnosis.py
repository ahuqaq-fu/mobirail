"""失败诊断与定点规则自愈闭环（Diagnose -> Patch -> Verify <= 3 -> Approve/Revert）验收测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import httpx

from app.database import Database
from app.main import create_app
from app.self_diagnosis import (
    SelfDiagnosisController,
    apply_patch_to_inputs,
    is_diagnosable_failure,
)


class SelfDiagnosisTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = Database(self.root / "diag.db")
        self.db.init_db()
        self.ctrl = SelfDiagnosisController(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_task(self, task_id: str) -> None:
        self.db.create_task_envelope(
            task_id=task_id,
            flow_id="default",
            current_slot_id="slot_eye",
            author_agent="ag_1",
            lock_state="running",
            envelope_data={"task_id": task_id, "original_prompt": "角色建模"},
        )

    def test_env_and_uncertain_failures_never_trigger_diagnosis(self) -> None:
        self.assertFalse(is_diagnosable_failure(error_message="429 rate limit", is_rate_limit=True))
        self.assertFalse(is_diagnosable_failure(error_message="request timeout", is_timeout=True))
        self.assertFalse(is_diagnosable_failure(error_message="unknown", uncertain=True))
        self.assertFalse(is_diagnosable_failure(error_message="401 please sign in"))
        self.assertTrue(is_diagnosable_failure(review_feedback="Blender 角色眼部穿模，眼球与眼睑交错"))

    def test_targeted_module_diagnosis_3_attempt_cap_and_revert(self) -> None:
        task_id = "task_diag_cap"
        self._seed_task(task_id)

        # 第 1 次：Blender 眼部穿模 -> 靶向 tool_call
        p1 = self.ctrl.diagnose_and_create_trial(
            task_id=task_id,
            slot_id="slot_eye",
            role_name="眼部建模",
            review_feedback="Blender 角色眼部穿模，眼球坐标超出眼眶边界",
        )
        self.assertIsNotNone(p1)
        self.assertEqual(p1["target_module"], "tool_call")
        self.assertEqual(p1["attempt"], 1)
        self.assertEqual(p1["status"], "trial")

        # 验证注入补丁只作用于运行期副本输入
        sys_p, usr_p = apply_patch_to_inputs("原系统提示词", "原用户提示词", p1)
        self.assertIn("仅本次副本生效", sys_p)
        self.assertEqual(usr_p, "原用户提示词")

        # 第 2 次、第 3 次允许；第 4 次必须被上限 3 拦截
        p2 = self.ctrl.diagnose_and_create_trial(
            task_id=task_id, slot_id="slot_eye", role_name="眼部建模", review_feedback="上下文过长导致尾部截断"
        )
        self.assertEqual(p2["target_module"], "context")
        self.assertEqual(p2["attempt"], 2)

        p3 = self.ctrl.diagnose_and_create_trial(
            task_id=task_id, slot_id="slot_eye", role_name="眼部建模", review_feedback="步骤拆解遗漏眼睑厚度校验"
        )
        self.assertEqual(p3["target_module"], "plan")
        self.assertEqual(p3["attempt"], 3)

        p4 = self.ctrl.diagnose_and_create_trial(
            task_id=task_id, slot_id="slot_eye", role_name="眼部建模", review_feedback="第 4 次不应再创建"
        )
        self.assertIsNone(p4)

        # 3 次仍未通过：自动全部回退，零批准残留
        reverted = self.ctrl.revert_slot_trials(task_id, "slot_eye")
        self.assertEqual(reverted, 3)
        self.assertEqual(self.ctrl.list_approved_for_slot("slot_eye"), [])

    async def test_verify_approve_http_routes_and_slot_isolation(self) -> None:
        app = create_app(data_dir=self.root / "app_data")
        orch = app.state.orchestrator
        tid = orch.create_task(prompt="Blender 眼部建模")["task_id"]

        p = orch.diagnosis.diagnose_and_create_trial(
            task_id=tid,
            slot_id="slot_eye",
            role_name="眼部建模",
            review_feedback="Blender 眼部穿模，需先锁眼眶碰撞边界再渲染验收",
        )
        self.assertIsNotNone(p)
        orch.diagnosis.mark_verified(p["patch_id"])
        # 未批准前不生效于岗位
        self.assertEqual(orch.diagnosis.list_approved_for_slot("slot_eye"), [])

        headers = {"X-DSH-Token": app.state.security.token}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12450",
            headers=headers,
        ) as client:
            r_list = await client.get(f"/api/tasks/{tid}/rule-patches")
            self.assertEqual(r_list.status_code, 200)
            self.assertEqual(r_list.json()["patches"][0]["status"], "verified_pending_approval")

            r_ok = await client.post(f"/api/tasks/{tid}/rule-patches/{p['patch_id']}/approve")
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.json()["patch"]["status"], "approved")

        # 批准后仅对该岗位生效，绝不污染其他岗位
        self.assertEqual(len(orch.diagnosis.list_approved_for_slot("slot_eye")), 1)
        self.assertEqual(orch.diagnosis.list_approved_for_slot("slot_other"), [])


if __name__ == "__main__":
    unittest.main()
