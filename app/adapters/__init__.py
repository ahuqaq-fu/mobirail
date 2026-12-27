"""适配器工厂与导出。"""

from __future__ import annotations

from typing import Any

from app.adapters.base import BaseAdapter, ExecuteResult, TestResult, clean_output
from app.adapters.cli_mcp import CliMcpAdapter
from app.adapters.acp import AcpAdapter
from app.adapters.local_http import LocalHttpAdapter, validate_local_http_url
from app.adapters.official_api import OfficialApiAdapter
from app.adapters.web_playwright import WEB_AI_PROVIDERS, WebPlaywrightAdapter

ADAPTER_MAP: dict[str, type[BaseAdapter]] = {
    "official_api": OfficialApiAdapter,
    "local_http": LocalHttpAdapter,
    "cli_mcp": CliMcpAdapter,
    "web_playwright": WebPlaywrightAdapter,
}


def build_adapter(
    adapter_type: str,
    endpoint_config: dict[str, Any],
    *,
    api_key: str | None = None,
) -> BaseAdapter:
    if adapter_type == "cli_mcp" and endpoint_config.get("cli_transport") == "acp":
        return AcpAdapter(endpoint_config, api_key=api_key)
    if adapter_type == "cli_mcp" and endpoint_config.get("cli_transport") == "codex_server":
        from app.adapters.codex_native import CodexAdapter
        return CodexAdapter(endpoint_config,api_key=api_key)
    cls = ADAPTER_MAP.get(adapter_type)
    if cls is None:
        raise ValueError(f"不支持的插座类型: {adapter_type}")
    return cls(endpoint_config, api_key=api_key)


__all__ = [
    "BaseAdapter",
    "CliMcpAdapter",
    "ExecuteResult",
    "LocalHttpAdapter",
    "OfficialApiAdapter",
    "TestResult",
    "WEB_AI_PROVIDERS",
    "WebPlaywrightAdapter",
    "build_adapter",
    "clean_output",
    "validate_local_http_url",
]
