import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from app.execution import Execution, State, classify, login, record
from app.adapters.base import ExecuteResult
from app.adapters.cli_mcp import CliMcpAdapter


class Store(dict):
    get_setting = dict.get
    set_setting = dict.__setitem__


class Cases(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Store()
        self.agent = dict(agent_id="test", adapter_type="cli_mcp", endpoint_config={"command_path":"agy"})
        self.adapter = CliMcpAdapter(self.agent["endpoint_config"])
        self.adapter.execute = AsyncMock()

    async def run_call(self):
        return await Execution(self.db, self.agent).run(self.adapter, "", "")

    async def test_unknown_and_auth_latch(self):
        self.agent["last_test_ok"] = True
        self.assertEqual((await self.run_call()).failure_kind, State.AUTH)
        self.adapter.execute.assert_not_called()
        record(self.db,self.agent,"verified")
        self.adapter.execute.return_value = ExecuteResult(False,"",1,error_message="Authentication required https://example.org/private",retryable=True)
        r = await self.run_call()
        self.assertFalse(r.retryable)
        self.assertNotIn("private",r.error_message)
        self.assertEqual(login(self.db,self.agent),"required")
        self.db = Store(self.db)
        await self.run_call()
        self.adapter.execute.assert_awaited_once()

    async def test_terminal(self):
        record(self.db,self.agent,"verified")
        for kwargs,state in [
            (dict(status_code=429,error_message="insufficient_quota"),State.QUOTA),
            (dict(status_code=402),State.QUOTA),
            (dict(status_code=403),State.FAILED),
            (dict(status_code=400,not_submitted=True),State.FAILED),
            (dict(failure_kind="crashed"),State.CRASH),
            (dict(is_timeout=True),State.TIMEOUT),
            (dict(status_code=503),State.NETWORK),
            (dict(status_code=401),State.AUTH)]:
            self.adapter.execute.reset_mock()
            self.adapter.execute.return_value=ExecuteResult(False,"",1,retryable=True,**kwargs)
            result=await self.run_call()
            self.assertEqual(result.failure_kind,state)
            self.assertFalse(result.retryable)
            self.adapter.execute.assert_awaited_once()

    async def test_retry_budget_and_backoff(self):
        record(self.db,self.agent,"verified")
        self.adapter.execute.return_value=ExecuteResult(False,"",0,is_timeout=True,not_submitted=True)
        with patch("app.execution.asyncio.sleep",new_callable=AsyncMock) as sleep:
            self.assertFalse((await self.run_call()).retryable)
            self.assertEqual([x.args[0] for x in sleep.await_args_list],[.5,1])
        self.assertEqual(self.adapter.execute.await_count,3)

    async def test_stop_during_wait(self):
        record(self.db,self.agent,"verified")
        self.adapter.execute.return_value=ExecuteResult(False,"",0,is_timeout=True,not_submitted=True)
        with patch("app.execution.asyncio.sleep",side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.run_call()
        self.adapter.execute.assert_awaited_once()

    async def test_no_print_mode(self):
        from pathlib import Path
        self.adapter=CliMcpAdapter({"command_path":"agy","args":["-p","{prompt}"]})
        record(self.db,self.agent,"verified")
        with patch.object(self.adapter,"_resolve_command_path",return_value=Path("agy.exe")), patch("app.adapters.acp.AcpAdapter.execute",return_value=ExecuteResult(True,"ok",1)) as peer:
            self.assertTrue((await self.run_call()).ok)
            peer.assert_awaited_once()
