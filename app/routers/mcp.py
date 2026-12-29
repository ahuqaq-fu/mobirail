"""Phase 4 路由：统一 MCP 工具中心与零配置执行引擎探测视图。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.mcp_hub import McpHub, build_detected_engines_view
from app.scanner import discover_local_tools

router = APIRouter(prefix="/api/mcp", tags=["mcp"])


class McpServerPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    transport: str = Field("stdio")
    command: str = Field("")
    args: list[str] = Field(default_factory=list)
    url: str = Field("")
    env: dict[str, str] = Field(default_factory=dict)
    access_level: str = Field("readonly")
    enabled: bool = Field(True)
    source: str = Field("manual")


def _get_hub(request: Request) -> McpHub:
    db = request.app.state.db
    return McpHub(db)


@router.get("/servers")
async def list_mcp_servers(request: Request, enabled_only: bool = Query(False)) -> dict[str, Any]:
    hub = _get_hub(request)
    return {"servers": hub.list_servers(enabled_only=enabled_only)}


@router.post("/servers")
async def upsert_mcp_server(payload: McpServerPayload, request: Request) -> dict[str, Any]:
    hub = _get_hub(request)
    try:
        server = hub.upsert_server(**payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True, "server": server}


@router.patch("/servers/{server_id}/toggle")
async def toggle_mcp_server(server_id: str, request: Request, enabled: bool = Query(...)) -> dict[str, Any]:
    hub = _get_hub(request)
    server = hub.toggle_server(server_id, enabled)
    if not server:
        raise HTTPException(status_code=404, detail="找不到对应的 MCP 工具")
    return {"ok": True, "server": server}


@router.delete("/servers/{server_id}")
async def delete_mcp_server(server_id: str, request: Request) -> dict[str, Any]:
    hub = _get_hub(request)
    if not hub.delete_server(server_id):
        raise HTTPException(status_code=404, detail="找不到对应的 MCP 工具")
    return {"ok": True}


@router.get("/discover")
async def discover_mcp_configs() -> dict[str, Any]:
    return {"candidates": McpHub.discover_local_mcp_configs()}


@router.get("/engines")
async def list_detected_engines(request: Request, scan: bool = Query(False)) -> dict[str, Any]:
    """零配置执行引擎探测视图（与岗位配置解耦，默认排除旧版网页自动化）。"""
    db = request.app.state.db
    agents = db.list_agents()
    discovered = await discover_local_tools() if scan else None
    engines = build_detected_engines_view(agents, discovered)
    return {"engines": engines, "ready_count": sum(1 for e in engines if e["ready"])}
