"""只使用临时数据库和模拟执行器验证手机写请求回放。"""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fastapi import HTTPException
from app.mobile import Mobile


class ReceiptTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.orch = Mock()
        self.orch.get_task_detail.return_value = None
        self.orch.create_task.return_value = {"task_id": "one"}
        self.mobile = Mobile(Path(folder.name), self.orch)
        self.mobile.devices = {"phone": 2}

    async def test_rejections_replayed(self):
        for params in [
            dict(op="run", prompt=" "),
            dict(op="run", prompt="yes", extra="x" * 5001),
            dict(op="delete", task="gone", version=1),
            dict(op="approve", task="gone", version=1),
        ]:
            request = dict(id=str(uuid4()), **params)
            reply = await self.mobile.command("phone", request)
            self.assertIn("error", reply)
            self.assertNotIn("已受理", reply["error"])
            self.assertEqual(reply, await self.mobile.command("phone", request))
        self.orch.create_task.assert_not_called()

    async def test_concurrent_approval_and_restart(self):
        self.orch.get_task_detail.return_value = dict(task_id="one", version=1, status="waiting_approval")
        async def approve(*args, **kwargs):
            await asyncio.sleep(0)
            return {"ok": True, "message": "批准成功"}
        self.orch.approve_task = AsyncMock(side_effect=approve)
        req = dict(id=str(uuid4()), op="approve", task="one", version=1)
        replies = await asyncio.gather(*(self.mobile.command("phone", req) for _ in range(3)))
        self.assertEqual(replies, [{"message": "批准成功"}] * 3)
        restarted = Mobile(self.mobile.path.parent, self.orch)
        restarted.devices = {"phone": 1}
        self.assertEqual(replies[0], await restarted.command("phone", req))
        restarted.devices["phone"] = 0
        self.assertIn("error", await restarted.command("phone", req))
        self.orch.approve_task.assert_awaited_once()

    async def test_admin_rejection(self):
        self.mobile.admin = Mock(write=AsyncMock(side_effect=HTTPException(400, "参数有误")))
        req = dict(id=str(uuid4()), op="manage_write")
        for _ in range(2):
            self.assertEqual({"error": "参数有误"}, await self.mobile.command("phone", req))
        self.mobile.admin.write.assert_awaited_once()

    async def test_uncertain_delivery_not_replayed(self):
        req = dict(id=str(uuid4()), op="run", prompt="test")
        self.mobile.write("INSERT INTO requests VALUES(?, NULL)", ("phone" + req["id"],))
        self.assertIn("无法确认", (await self.mobile.command("phone", req))["error"])
        self.orch.create_task.assert_not_called()
        self.orch.launch_task_background.side_effect = RuntimeError("private")
        req["id"] = str(uuid4())
        for _ in range(2):
            self.assertIn("无法确认", (await self.mobile.command("phone", req))["error"])
        self.orch.create_task.assert_called_once()
