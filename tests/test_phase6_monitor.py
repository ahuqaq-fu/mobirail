"""Phase 6 自动化验收测试：
1. 2,000 个历史会话文件压测下两级 mtime 增量扫描低延迟（< 50ms）；
2. 半行损坏 JSON 容错 + 密钥/Token 强脱敏；
3. 脱敏确认门禁（未确认 400 拦截）+ 异构模型自动避开原厂商发起交叉复核。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app.external_monitor import (
    build_external_review_preview,
    clear_monitor_caches,
    scan_external_sessions,
)
from app.main import create_app


class Phase6MonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        clear_monitor_caches()

    def tearDown(self) -> None:
        clear_monitor_caches()
        self._tmp.cleanup()

    def test_2000_files_incremental_cache_speed(self) -> None:
        fake_home = self.root / "home_perf"
        cx_root = fake_home / ".codex" / "sessions"
        # 分散到 20 个归档子目录，每目录 100 个历史 .jsonl，共 2,000 个文件
        old_ts = time.time() - 7200
        for d_idx in range(20):
            sub = cx_root / f"2026-11-{d_idx + 1:02d}"
            sub.mkdir(parents=True, exist_ok=True)
            for f_idx in range(100):
                fp = sub / f"hist_{d_idx}_{f_idx}.jsonl"
                fp.write_text('{"type":"agent_message","payload":{"message":"old"}}\n', encoding="utf-8")
                os.utime(fp, (old_ts, old_ts))

        # 写入 2 个最近活跃文件
        active_dir = cx_root / "2026-12-28"
        active_dir.mkdir(parents=True, exist_ok=True)
        act_file = active_dir / "active_session_01.jsonl"
        act_file.write_text(
            '{"type":"session_meta","payload":{"cwd":"E:/demo_proj"}}\n'
            '{"type":"agent_message","payload":{"message":"重构完成"}}\n',
            encoding="utf-8",
        )

        # 冷扫描建立两级缓存
        cold = scan_external_sessions(limit=10, home_dir=fake_home)
        self.assertGreaterEqual(len(cold["sessions"]), 1)
        self.assertEqual(cold["sessions"][0]["session_id"], "ext_codex_active_session_01")

        # 热增量扫描（命中目录级 + 文件级缓存）
        t0 = time.monotonic()
        hot = scan_external_sessions(limit=10, home_dir=fake_home)
        elapsed_ms = (time.monotonic() - t0) * 1000
        self.assertEqual(hot["sessions"][0]["session_id"], "ext_codex_active_session_01")
        self.assertLess(elapsed_ms, 50.0, f"增量扫描耗时过高: {elapsed_ms:.2f}ms")

    def test_redaction_and_partial_json_tolerance(self) -> None:
        fake_home = self.root / "home_redact"
        cx_dir = fake_home / ".codex" / "sessions" / "2026-12-28"
        cx_dir.mkdir(parents=True, exist_ok=True)
        jf = cx_dir / "secret_sess.jsonl"
        jf.write_text(
            '{"type":"session_meta","payload":{"cwd":"E:/secret_app"}}\n'
            '{"type":"user_message","payload":{"message":"用 sk-proj-SecretKey1234567890 和 Bearer tok_abcdef12345678 调试"}}\n'
            '{"type":"agent_message","payload":{"message":"已修复接口"}}\n'
            '{"type":"incomplete_half_line_without_closing_brace\n',
            encoding="utf-8",
        )

        preview = build_external_review_preview("ext_codex_secret_sess", home_dir=fake_home)
        self.assertIsNotNone(preview)
        self.assertEqual(preview["source_vendor"], "openai")
        self.assertNotIn("SecretKey1234567890", preview["suggested_review_prompt"])
        self.assertNotIn("tok_abcdef12345678", preview["suggested_review_prompt"])
        self.assertIn("[已脱敏]", preview["suggested_review_prompt"])

    async def test_review_confirmation_gate_and_cross_vendor_selection(self) -> None:
        fake_home = self.root / "home_review"
        cx_dir = fake_home / ".codex" / "sessions" / "2026-12-28"
        cx_dir.mkdir(parents=True, exist_ok=True)
        (cx_dir / "rev_sess.jsonl").write_text(
            '{"type":"session_meta","payload":{"cwd":"D:/sample_project"}}\n'
            '{"type":"agent_message","payload":{"message":"实现新接口完成"}}\n',
            encoding="utf-8",
        )

        app = create_app(data_dir=self.root / "app_data")
        db = app.state.db
        # 注册 1 个同厂商 openai 和 1 个异构厂商 anthropic
        db.create_agent(
            agent_id="ag_openai",
            display_name="Codex",
            adapter_type="cli_mcp",
            endpoint_config={"command": "codex", "vendor": "openai"},
            capabilities=["text"],
            status="idle",
        )
        db.create_agent(
            agent_id="ag_claude",
            display_name="Claude",
            adapter_type="cli_mcp",
            endpoint_config={"command": "claude", "vendor": "anthropic"},
            capabilities=["text"],
            status="idle",
        )

        headers = {"X-DSH-Token": app.state.security.token}
        with patch("app.external_monitor.Path.home", return_value=fake_home):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:12450",
                headers=headers,
            ) as client:
                # 1. 拉取脱敏预览，验证推荐模型避开了原厂商 openai
                r_prev = await client.get("/api/system/external-sessions/ext_codex_rev_sess/review-preview")
                self.assertEqual(r_prev.status_code, 200, r_prev.text)
                rec = r_prev.json()["recommended_agent"]
                self.assertIsNotNone(rec)
                self.assertEqual(rec["agent_id"], "ag_claude")

                # 2. 未显式确认 confirmed=true 必须被 400 拦截
                r_deny = await client.post(
                    "/api/system/external-sessions/ext_codex_rev_sess/review",
                    json={"confirmed": False, "auto_run": False},
                )
                self.assertEqual(r_deny.status_code, 400)

                # 3. 显式确认后成功创建异构复核任务
                r_ok = await client.post(
                    "/api/system/external-sessions/ext_codex_rev_sess/review",
                    json={"confirmed": True, "auto_run": False},
                )
                self.assertEqual(r_ok.status_code, 202, r_ok.text)
                data = r_ok.json()
                self.assertTrue(data["ok"])
                self.assertEqual(data["source_vendor"], "openai")
                self.assertEqual(data["review_agent_id"], "ag_claude")


if __name__ == "__main__":
    unittest.main()
