"""Phase 7 自动化验收测试：
1. 多标签页并发租约派发与零串线；
2. 增量 chunk 流式吐字直连 timeline + EventBus；
3. 页面改版 W3C ARIA 语义自愈与本地持久化缓存；
4. 可见人工接管闸门（绝不绕过，人工确认后无缝续跑）；
5. 已提交但结果未知（断连/超时）严格返回 not_submitted=False 阻断自动重放。
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from app.browser_link import BrowserLink
from app.database import Database
from app.timeline import Activity, _active, event_bus, page as event_page
from app.web_semantics import WebSemanticsCache


class Phase7WebCollabTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sem = WebSemanticsCache(data_dir=self.root)
        self.bl = BrowserLink(semantics_cache=self.sem)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_aria_semantics_self_healing_cache(self) -> None:
        # 模拟网站前端改版后扩展上报脱敏无障碍语义节点骨架
        nodes = [
            {"role": "textbox", "tag": "div", "name": "Ask anything", "contenteditable": True, "selector": "[data-new-input='v2']"},
            {"role": "button", "tag": "button", "name": "Send prompt", "type": "submit", "selector": "[data-new-send='v2']"},
            {"role": "button", "tag": "button", "name": "Stop generating", "selector": "[data-new-stop='v2']"},
            {"role": "article", "tag": "article", "name": "assistant", "selector": "[data-new-reply='v2']"},
        ]
        rules = self.sem.heal_from_a11y_snapshot("chatgpt", nodes)
        self.assertEqual(rules["input_selectors"][0], "[data-new-input='v2']")
        self.assertEqual(rules["send_selectors"][0], "[data-new-send='v2']")
        self.assertEqual(rules["stop_selectors"][0], "[data-new-stop='v2']")
        self.assertEqual(rules["response_selectors"][0], "[data-new-reply='v2']")

        # 重新加载持久化缓存仍生效，且保留 W3C ARIA 默认兜底
        reloaded = WebSemanticsCache(data_dir=self.root).get_rules("chatgpt")
        self.assertEqual(reloaded["input_selectors"][0], "[data-new-input='v2']")
        self.assertIn("[role='textbox'][contenteditable='true']", reloaded["input_selectors"])

    async def test_multi_tab_parallel_leases_without_crosstalk(self) -> None:
        tok_gpt = self.bl.connect(provider="chatgpt", origin="https://chatgpt.com")
        tok_ds = self.bl.connect(provider="deepseek", origin="https://chat.deepseek.com")

        t_gpt = asyncio.create_task(self.bl.execute("chatgpt", "问 GPT 的问题", timeout=5.0))
        t_ds = asyncio.create_task(self.bl.execute("deepseek", "问 DeepSeek 的问题", timeout=5.0))
        await asyncio.sleep(0.02)

        # 各自仅能领到与自己站点匹配的任务，绝不串线
        job_ds = self.bl.poll_for_lease(tok_ds)
        job_gpt = self.bl.poll_for_lease(tok_gpt)
        self.assertEqual(job_ds["provider"], "deepseek")
        self.assertEqual(job_gpt["provider"], "chatgpt")
        # 标签页忙碌时再次 poll 必须返回空（单标签页互斥）
        self.assertEqual(self.bl.poll_for_lease(tok_ds), {})

        self.bl.complete_job(tok_ds, job_ds["id"], text="DeepSeek 专属回复")
        self.bl.complete_job(tok_gpt, job_gpt["id"], text="GPT 专属回复")

        r_gpt, r_ds = await asyncio.gather(t_gpt, t_ds)
        self.assertTrue(r_gpt.ok)
        self.assertTrue(r_ds.ok)
        self.assertEqual(r_gpt.output, "GPT 专属回复")
        self.assertEqual(r_ds.output, "DeepSeek 专属回复")

    async def test_streaming_chunks_and_human_gate_resume(self) -> None:
        db = Database(self.root / "p7.db")
        db.init_db()
        task_id = "task_p7_stream"
        db.create_task_envelope(
            task_id=task_id,
            flow_id="default",
            current_slot_id="slot_1",
            author_agent="web_claude",
            lock_state="running",
            envelope_data={"task_id": task_id, "original_prompt": "网页流式与人工接管测试"},
        )
        act = Activity(db, task_id, {"slot_id": "slot_1"}, {"agent_id": "web_claude"}, "lead")
        tok_ctx = _active.set(act)
        q, unsub = event_bus.subscribe(task_id)
        try:
            lease = self.bl.connect(provider="claude", origin="https://claude.ai")
            exec_task = asyncio.create_task(self.bl.execute("claude", "请总结", timeout=5.0))
            await asyncio.sleep(0.02)

            job = self.bl.poll_for_lease(lease)
            self.assertEqual(job["provider"], "claude")

            # 1. 遇人机验证：进入人工接管挂起态，绝不绕过
            self.bl.enter_human_gate(lease, job["id"], reason="captcha")
            self.assertEqual(self.bl.leases[lease]["state"], "awaiting_human")
            # 2. 用户在可见浏览器完成确认后恢复
            self.bl.resume_from_human_gate(lease, job["id"])
            self.assertEqual(self.bl.leases[lease]["state"], "busy")
            # 3. 推送流式片段并完成
            self.bl.push_chunk(lease, job["id"], "第一段")
            self.bl.push_chunk(lease, job["id"], "第二段")
            act.flush()
            self.bl.complete_job(lease, job["id"], text="")

            res = await exec_task
            self.assertTrue(res.ok)
            self.assertEqual(res.output, "第一段第二段")
            # 验证事件总线已实时收到唤醒信号且时间线含 human_gate 记录
            self.assertFalse(q.empty())
            ev_kinds = [e["kind"] for e in event_page(db, task_id, 0, 50)["events"]]
            self.assertIn("tool.updated", ev_kinds)
            self.assertIn("output.progress", ev_kinds)
        finally:
            unsub()
            _active.reset(tok_ctx)

    async def test_submitted_disconnect_blocks_replay(self) -> None:
        lease = self.bl.connect(provider="kimi", origin="https://kimi.moonshot.cn")
        exec_task = asyncio.create_task(self.bl.execute("kimi", "发给 Kimi", timeout=5.0))
        await asyncio.sleep(0.02)

        job = self.bl.poll_for_lease(lease)
        self.assertTrue(job["id"])
        # 已投递到网页后标签页突然断开 -> 必须标记 not_submitted=False 严禁自动重发
        self.bl.disconnect(lease)
        res = await exec_task
        self.assertFalse(res.ok)
        self.assertFalse(res.not_submitted)
        self.assertIn("已停止自动重发", res.error_message)


if __name__ == "__main__":
    unittest.main()
