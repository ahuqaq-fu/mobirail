"""Phase 7: W3C 无障碍语义定位规则、本地自愈缓存与实测站点支持清单。

严格遵循公开 W3C ARIA 标准，放弃对易碎 CSS 混淆类名的硬依赖；
免插件系统浏览器路径与可选伴侣扩展路径共用同一套语义定位与自愈缓存。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from app.config import DATA_DIR

# 按实测维护的公开支持清单（不承诺全站可用）
SUPPORTED_WEB_PROVIDERS: dict[str, dict[str, Any]] = {
    "gemini": {"label": "Gemini", "origin": "https://gemini.google.com", "tier": "tested"},
    "deepseek": {"label": "DeepSeek", "origin": "https://chat.deepseek.com", "tier": "tested"},
    "claude": {"label": "Claude", "origin": "https://claude.ai", "tier": "tested"},
    "chatgpt": {"label": "ChatGPT", "origin": "https://chatgpt.com", "tier": "tested"},
    "kimi": {"label": "Kimi", "origin": "https://kimi.moonshot.cn", "tier": "tested"},
}

# 默认基于 W3C ARIA 角色与语义属性的抗改版定位规则
DEFAULT_ARIA_RULES: dict[str, list[str]] = {
    "input_selectors": [
        "[role='textbox'][contenteditable='true']",
        "textarea[aria-label]",
        "div[contenteditable='true'][aria-label]",
        "textarea",
    ],
    "send_selectors": [
        "button[type='submit']",
        "button[aria-label*='Send' i]",
        "button[aria-label*='发送']",
        "[role='button'][aria-label*='Send' i]",
        "[role='button'][aria-label*='发送']",
    ],
    "stop_selectors": [
        "button[aria-label*='Stop' i]",
        "button[aria-label*='停止']",
        "[role='button'][aria-label*='Stop' i]",
        "[role='button'][aria-label*='停止']",
    ],
    "response_selectors": [
        "[data-message-author-role='assistant']",
        "[role='article']",
        "article",
        "main [role='region']",
    ],
}

_SEND_NAME_RE = re.compile(r"(send|submit|发送|提交|提问)", re.I)
_STOP_NAME_RE = re.compile(r"(stop|cancel|abort|停止|中断)", re.I)
_INPUT_NAME_RE = re.compile(r"(prompt|message|ask|chat|input|输入|提问|对话)", re.I)


class WebSemanticsCache:
    """本地语义定位规则自愈缓存（免发版抗网站改版）。"""

    def __init__(self, data_dir: Path | None = None) -> None:
        base = (data_dir or DATA_DIR).resolve()
        self.cache_path = base / "web_semantics_cache.json"

    def _load_all(self) -> dict[str, dict[str, list[str]]]:
        try:
            if not self.cache_path.is_file():
                return {}
            raw = json.loads(self.cache_path.read_text(encoding="utf-8", errors="replace"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_all(self, data: dict[str, dict[str, list[str]]]) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def get_rules(self, provider: str) -> dict[str, list[str]]:
        key = str(provider or "").strip().lower()
        cached = self._load_all().get(key) or {}
        merged: dict[str, list[str]] = {}
        for field_name, defaults in DEFAULT_ARIA_RULES.items():
            healed = [str(s).strip() for s in (cached.get(field_name) or []) if str(s).strip()]
            # 自愈缓存优先，默认 W3C ARIA 规则作为兜底
            merged[field_name] = list(dict.fromkeys(healed + list(defaults)))
        return merged

    def heal_from_a11y_snapshot(
        self,
        provider: str,
        a11y_nodes: list[dict[str, Any]],
    ) -> dict[str, list[str]]:
        """根据扩展或浏览器上报的脱敏无障碍语义节点骨架，自动推导新定位规则并持久化。"""
        key = str(provider or "").strip().lower()
        if not key:
            raise ValueError("provider 不能为空")

        healed: dict[str, list[str]] = {
            "input_selectors": [],
            "send_selectors": [],
            "stop_selectors": [],
            "response_selectors": [],
        }

        for node in a11y_nodes:
            if not isinstance(node, dict):
                continue
            role = str(node.get("role") or "").strip().lower()
            tag = str(node.get("tag") or "").strip().lower()
            name = str(node.get("name") or "").strip()
            sel = str(node.get("selector") or "").strip()
            if not sel or len(sel) > 200:
                continue

            if role == "textbox" or tag == "textarea" or (node.get("contenteditable") is True):
                if _INPUT_NAME_RE.search(name) or role == "textbox" or tag == "textarea":
                    healed["input_selectors"].append(sel)
            elif role == "button" or tag == "button":
                if _STOP_NAME_RE.search(name):
                    healed["stop_selectors"].append(sel)
                elif _SEND_NAME_RE.search(name) or node.get("type") == "submit":
                    healed["send_selectors"].append(sel)
            elif role in ("article", "region", "log") or tag == "article":
                healed["response_selectors"].append(sel)

        all_data = self._load_all()
        prev = all_data.get(key) or {}
        updated: dict[str, list[str]] = {}
        for field_name in healed:
            if healed[field_name]:
                updated[field_name] = list(dict.fromkeys(healed[field_name]))
            elif prev.get(field_name):
                updated[field_name] = list(prev[field_name])
        all_data[key] = updated
        self._save_all(all_data)
        return self.get_rules(key)
