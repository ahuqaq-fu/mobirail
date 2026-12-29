"""Phase 4 & Phase 5 自动化验收测试：
- Phase 4: McpHub 统一工具注册、环境变量脱敏、权限过滤、本机标准配置发现、零配置引擎视图（排除旧网页自动化）
- Phase 5: TimelineEventBus 毫秒级实时唤醒、跨线程发布、SSE Last-Event-ID 游标断线无损续传
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx

from app.database import Database
from app.main import create_app
from app.mcp_hub import McpHub, build_detected_engines_view, mask_env
from app.timeline import Activity, event_bus, page as event_page


class Phase4McpAndEnginesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = Database(self.root / "p4.db")
        self.db.init_db()
        self.hub = McpHub(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_mcp_hub_crud_masking_and_permission_filter(self) -> None:
        s1 = self.hub.upsert_server(
            name="fs-readonly",
            transport="stdio",
            command="npx",
            args=["-y", "@modelcontextprotocol/server-filesystem", "."],
            env={"API_KEY": "sk-1234567890abcdef", "LOG_LEVEL": "info"},
            access_level="readonly",
        )
        s2 = self.hub.upsert_server(
            name="git-writer",
            transport="streamable_http",
            url="http://127.0.0.1:9001/mcp",
            env={"AUTH_TOKEN": "tok-secret-999"},
            access_level="workspace_write",
        )
        # 敏感环境变量必须脱敏，普通变量保留
        self.assertNotIn("1234567890", s1["env"]["API_KEY"])
        self.assertEqual(s1["env"]["LOG_LEVEL"], "info")
        self.assertNotIn("secret", s2["env"]["AUTH_TOKEN"])

        # 只读任务仅导出 readonly 工具；写任务导出全部已启用工具
        ro_tools = self.hub.export_for_permission("readonly")
        rw_tools = self.hub.export_for_permission("workspace_write")
        self.assertEqual([t["name"] for t in ro_tools], ["fs-readonly"])
        self.assertEqual(sorted(t["name"] for t in rw_tools), ["fs-readonly", "git-writer"])

        # 禁用后不再导出
        self.hub.toggle_server(s1["server_id"], False)
        self.assertEqual(self.hub.export_for_permission("readonly"), [])
        self.assertTrue(self.hub.delete_server(s2["server_id"]))

    def test_mcp_discover_local_standard_configs(self) -> None:
        cfg_file = self.root / "claude.json"
        cfg_file.write_text(
            json.dumps({
                "mcpServers": {
                    "sqlite-ro": {
                        "command": "uvx",
                        "args": ["mcp-server-sqlite"],
                        "env": {"DB_SECRET_KEY": "very-secret-value"},
                    },
                    "remote-docs": {
                        "type": "streamable_http",
                        "url": "https://example.com/mcp",
                    },
                }
            }),
            encoding="utf-8",
        )
        found = McpHub.discover_local_mcp_configs([cfg_file])
        self.assertEqual(len(found), 2)
        by_name = {item["name"]: item for item in found}
        self.assertEqual(by_name["sqlite-ro"]["transport"], "stdio")
        self.assertNotIn("very-secret", by_name["sqlite-ro"]["env_preview"]["DB_SECRET_KEY"])
        self.assertEqual(by_name["remote-docs"]["transport"], "streamable_http")

    def test_zero_config_detected_engines_view_excludes_legacy_playwright(self) -> None:
        self.db.create_agent(
            agent_id="ag_codex",
            display_name="Codex CLI",
            adapter_type="cli_mcp",
            endpoint_config={"command": "codex", "cli_transport": "codex_native"},
            capabilities=["code", "text"],
            status="idle",
        )
        self.db.create_agent(
            agent_id="ag_web",
            display_name="Legacy Web",
            adapter_type="web_playwright",
            endpoint_config={"provider": "chatgpt"},
            capabilities=["text"],
            status="idle",
        )
        engines = build_detected_engines_view(self.db.list_agents())
        ids = [e["engine_id"] for e in engines]
        self.assertIn("ag_codex", ids)
        self.assertNotIn("ag_web", ids)
        codex_entry = next(e for e in engines if e["engine_id"] == "ag_codex")
        self.assertEqual(codex_entry["vendor"], "openai")
        self.assertTrue(codex_entry["ready"])

    async def test_mcp_and_engines_http_routes(self) -> None:
        app = create_app(data_dir=self.root / "app_data")
        headers = {"X-DSH-Token": app.state.security.token}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12450",
            headers=headers,
        ) as client:
            r = await client.post(
                "/api/mcp/servers",
                json={
                    "name": "local-ro",
                    "transport": "stdio",
                    "command": "python",
                    "args": ["-m", "mcp_demo"],
                    "env": {"MY_TOKEN": "supersecret123"},
                    "access_level": "readonly",
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            sid = r.json()["server"]["server_id"]
            self.assertNotIn("supersecret", r.json()["server"]["env"]["MY_TOKEN"])

            r_list = await client.get("/api/mcp/servers")
            self.assertEqual(r_list.status_code, 200)
            self.assertEqual(len(r_list.json()["servers"]), 1)

            r_eng = await client.get("/api/mcp/engines")
            self.assertEqual(r_eng.status_code, 200)
            self.assertIn("engines", r_eng.json())

            r_del = await client.delete(f"/api/mcp/servers/{sid}")
            self.assertEqual(r_del.status_code, 200)


class Phase5EventBusAndCursorResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_event_bus_cross_thread_wakeup_low_latency(self) -> None:
        task_id = "task_bus_fast"
        q, unsub = event_bus.subscribe(task_id)
        try:
            self.assertEqual(event_bus.subscriber_count(task_id), 1)
            t0 = time.monotonic()

            def _bg_publish() -> None:
                time.sleep(0.03)
                event_bus.publish(task_id, 42)

            th = threading.Thread(target=_bg_publish)
            th.start()
            val = await asyncio.wait_for(q.get(), timeout=1.0)
            elapsed_ms = (time.monotonic() - t0) * 1000
            th.join(timeout=1.0)
            self.assertEqual(val, 42)
            # 确认毫秒级事件唤醒，而非 400ms 轮询延迟
            self.assertLess(elapsed_ms, 250.0)
        finally:
            unsub()
        self.assertEqual(event_bus.subscriber_count(task_id), 0)

    async def test_sse_stream_realtime_wakeup_and_last_event_id_resume(self) -> None:
        app = create_app(data_dir=self.root / "sse_data")
        db = app.state.db
        orch = app.state.orchestrator
        task_id = orch.create_task(prompt="SSE 断点续传测试")["task_id"]
        slot = {"slot_id": "slot_1", "step_order": 1, "role_name": "测试"}
        agent = {"agent_id": "ag_1"}
        act = Activity(db, task_id, slot, agent, "lead")

        # 写入 2 条事件，记录第 1 条游标模拟客户端断网
        act.write("call.started", transport="cli")
        act.write("output.progress", fragment="hello ", characters=6)
        first_page = event_page(db, task_id, 0, 100)
        self.assertGreaterEqual(len(first_page["events"]), 2)
        disconnect_cursor = first_page["events"][0]["seq"]

        # 模拟断网期间又写入 1 条事件且任务到达终态
        act.write("call.finished", status="returned", duration_ms=12)
        await orch.update_envelope_cas(
            task_id,
            lambda cur: (
                {**cur["envelope"], "task_status": "completed"},
                cur["current_slot_id"],
                cur["author_agent"],
                "completed",
            ),
        )

        # 客户端携带 Last-Event-ID 重连，应无遗漏、无重复补齐后续事件并迅速收到 event: end
        headers = {
            "X-DSH-Token": app.state.security.token,
            "Last-Event-ID": str(disconnect_cursor),
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12450",
            headers=headers,
        ) as client:
            t0 = time.monotonic()
            resp = await client.get(f"/api/tasks/{task_id}/events/stream")
            elapsed = time.monotonic() - t0
            self.assertEqual(resp.status_code, 200)
            body = resp.text
            self.assertIn("event: progress", body)
            self.assertIn("event: end", body)
            # 断网前那条 seq 不得重复下发
            self.assertNotIn(f"id: {disconnect_cursor}\n", body)
            self.assertLess(elapsed, 2.0)


if __name__ == "__main__":
    unittest.main()
