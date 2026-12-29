"""Agent 执行体增删改查、能力标签筛选、单点连通性测试与厂商预设路由。"""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.adapters import build_adapter, validate_local_http_url
from app.config import vendor_presets_payload
from app.database import Database
from app.scanner import discover_local_tools, fetch_cloud_models
from app.schemas import (
    AgentCreateRequest,
    AgentListResponse,
    AgentResponse,
    AgentStatusPatchRequest,
    AgentUpdateRequest,
    FetchModelsRequest,
    FetchModelsResponse,
    TestResultResponse,
)
from app.execution import State, classify, interactive, login, record
from app.security import SecurityManager, verify_local_token

router = APIRouter(
    prefix="/api/agents",
    tags=["agents"],
    dependencies=[Depends(verify_local_token)],
)


def _get_db(request: Request) -> Database:
    return request.app.state.db


def _get_security(request: Request) -> SecurityManager:
    return request.app.state.security


def _validate_adapter_payload(
    adapter_type: str,
    endpoint_config: dict[str, Any],
    *,
    api_key: str | None = None,
    require_api_key: bool = False,
) -> dict[str, Any]:
    cfg = dict(endpoint_config)
    if adapter_type == "official_api":
        from urllib.parse import urlparse

        base_url = str(cfg.get("base_url") or "").strip().rstrip("/")
        model_name = str(cfg.get("model_name") or "").strip()
        if not base_url or not (base_url.startswith("http://") or base_url.startswith("https://")):
            raise HTTPException(status_code=400, detail="请填写有效的官方接口地址（以 https:// 开头）")
        if not model_name:
            raise HTTPException(status_code=400, detail="请填写模型代号（Model）")
        host = (urlparse(base_url).hostname or "").lower()
        is_loopback = host in ("127.0.0.1", "localhost", "::1")
        if require_api_key and not is_loopback and not (api_key and api_key.strip()):
            raise HTTPException(status_code=400, detail="请填写官方 API 密钥（密钥会加密存储在系统凭据库中）")
        cfg["base_url"] = base_url
        cfg["model_name"] = model_name
    elif adapter_type == "local_http":
        try:
            cfg["base_url"] = validate_local_http_url(str(cfg.get("base_url") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif adapter_type == "cli_mcp":
        cmd_path = str(cfg.get("command_path") or "").strip().strip('"').strip("'")
        if not cmd_path:
            raise HTTPException(status_code=400, detail="请选择或填写本地可执行程序 / 脚本路径")
        if cfg.get("cli_transport") == "codex_server":
            from pathlib import Path
            if Path(cmd_path).stem.lower() != "codex" or cfg.get("args"):
                raise HTTPException(status_code=400, detail="原生通道请指定 codex，启动参数留空")
        cfg["command_path"] = cmd_path
    elif adapter_type == "web_playwright":
        provider = str(cfg.get("provider") or "gemini").strip().lower()
        cfg["provider"] = provider
        if not cfg.get("base_url"):
            from app.adapters.web_playwright import WEB_AI_PROVIDERS

            cfg["base_url"] = WEB_AI_PROVIDERS.get(provider, WEB_AI_PROVIDERS["gemini"])["url"]
    return cfg


@router.get("/presets")
async def list_vendor_presets() -> dict[str, Any]:
    return vendor_presets_payload()


@router.get("/discover-local")
async def discover_local(request: Request, model_dir: list[str] | None = Query(default=None)) -> dict[str, Any]:
    """一键发现本机专属工具（dsh / WorkBuddy）、免密钥官方 CLI 与本地 Ollama / LM Studio 模型。"""
    db = _get_db(request)
    existing = db.list_agents()
    roots = [Path(value).expanduser() for value in model_dir or []]
    if len(roots) > 8 or any(not p.is_absolute() or p == Path(p.anchor) or p.anchor.startswith("//") or p.anchor.startswith(chr(92) * 2) for p in roots):
        raise HTTPException(400, "最多选择八个本机模型目录，请填写完整目录路径并避开磁盘根目录")
    return await discover_local_tools(existing_agents=existing, model_dirs=roots)


@router.post("/fetch-models", response_model=FetchModelsResponse)
async def fetch_models(payload: FetchModelsRequest) -> FetchModelsResponse:
    """根据用户填写的接口地址与 API Key 自动拉取该账号可用的全部模型列表。"""
    result = await fetch_cloud_models(
        payload.base_url,
        api_key=payload.api_key,
        timeout_sec=float(payload.timeout_sec),
    )
    return FetchModelsResponse(**result)


@router.get("", response_model=AgentListResponse)
async def list_agents(
    request: Request,
    capability: str | None = Query(default=None, description="按能力标签筛选"),
    status: str | None = Query(default=None, description="按运行状态筛选"),
    adapter_type: str | None = Query(default=None, description="按插座类型筛选"),
) -> AgentListResponse:
    db = _get_db(request)
    all_agents = db.list_agents()
    filtered = db.list_agents(capability=capability, status=status, adapter_type=adapter_type)
    # Legacy count measures connection probes, not authenticated availability.
    tested_ok = sum(1 for a in all_agents if a["last_test_ok"])
    with db.connect() as connection:
        auth = dict(connection.execute("SELECT key,value FROM settings WHERE key LIKE 'runtime.auth.%'"))
    for a in filtered:
        a["login_state"] = auth.get("runtime.auth." + a["agent_id"], "unknown")
        a["requires_authorization"] = interactive(a) or a["login_state"] == "required"
    return AgentListResponse(
        total=len(all_agents),
        tested_ok_count=tested_ok,
        agents=[AgentResponse(**a) for a in filtered],
    )


@router.post("", response_model=AgentResponse, status_code=201)
async def create_agent(
    payload: AgentCreateRequest,
    request: Request,
) -> AgentResponse:
    db = _get_db(request)
    security = _get_security(request)

    cfg = _validate_adapter_payload(
        payload.adapter_type,
        payload.endpoint_config.model_dump(),
        api_key=payload.api_key,
        require_api_key=(payload.adapter_type == "official_api"),
    )

    agent_id = f"agent_{secrets.token_hex(4)}"
    key_ref: str | None = None
    if payload.api_key and payload.api_key.strip():
        key_ref = f"key_{agent_id}"
        security.set_secret(key_ref, payload.api_key.strip())

    created = db.create_agent(
        agent_id=agent_id,
        display_name=payload.display_name,
        adapter_type=payload.adapter_type,
        endpoint_config=cfg,
        capabilities=list(payload.capabilities),
        key_ref=key_ref,
        status=payload.status,
    )
    return AgentResponse(**created)


@router.get("/{agent_id}", response_model=AgentResponse)
async def get_agent(agent_id: str, request: Request) -> AgentResponse:
    agent = _get_db(request).get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="找不到对应的工具记录")
    return AgentResponse(**agent, login_state=login(_get_db(request), agent), requires_authorization=interactive(agent) or login(_get_db(request), agent) == "required")


@router.put("/{agent_id}", response_model=AgentResponse)
async def update_agent(
    agent_id: str,
    payload: AgentUpdateRequest,
    request: Request,
) -> AgentResponse:
    db = _get_db(request)
    security = _get_security(request)
    existing = db.get_agent(agent_id)
    if not existing:
        raise HTTPException(status_code=404, detail="找不到对应的工具记录")

    next_cfg = None
    if payload.endpoint_config is not None:
        next_cfg = _validate_adapter_payload(
            existing["adapter_type"],
            payload.endpoint_config.model_dump(),
            api_key=payload.api_key,
            require_api_key=False,
        )

    next_key_ref = existing["key_ref"]
    if payload.api_key and payload.api_key.strip():
        next_key_ref = next_key_ref or f"key_{agent_id}"
        security.set_secret(next_key_ref, payload.api_key.strip())

    updated = db.update_agent(
        agent_id,
        display_name=payload.display_name,
        endpoint_config=next_cfg,
        capabilities=list(payload.capabilities) if payload.capabilities is not None else None,
        key_ref=next_key_ref,
        status=payload.status,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="找不到对应的工具记录")
    if next_cfg != existing["endpoint_config"] or payload.api_key:
        record(db, updated, "unknown" if login(db, existing) != "required" else "required")
    return AgentResponse(**updated)


@router.patch("/{agent_id}/status", response_model=AgentResponse)
async def patch_agent_status(
    agent_id: str,
    payload: AgentStatusPatchRequest,
    request: Request,
) -> AgentResponse:
    updated = _get_db(request).update_agent(agent_id, status=payload.status)
    if not updated:
        raise HTTPException(status_code=404, detail="找不到对应的工具记录")
    return AgentResponse(**updated)


@router.post("/{agent_id}/test", response_model=TestResultResponse)
async def test_agent_connection(agent_id: str, request: Request) -> TestResultResponse:
    db = _get_db(request)
    security = _get_security(request)
    agent = db.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="找不到对应的工具记录")

    api_key = security.get_secret(agent["key_ref"]) if agent.get("key_ref") else None
    adapter = build_adapter(
        agent["adapter_type"],
        agent["endpoint_config"],
        api_key=api_key,
    )
    result = await adapter.test_connection()
    updated = db.update_test_result(agent_id, ok=result.ok, message=result.message)
    return TestResultResponse(
        agent_id=agent_id,
        ok=result.ok,
        latency_ms=result.latency_ms,
        message=result.message,
        raw_preview=result.raw_preview,
        agent=AgentResponse(**updated) if updated else None,
    )


@router.delete("/{agent_id}")
async def delete_agent(agent_id: str, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    security = _get_security(request)
    removed = db.delete_agent(agent_id)
    if not removed:
        raise HTTPException(status_code=404, detail="找不到对应的工具记录")
    if removed.get("key_ref"):
        security.delete_secret(removed["key_ref"])
    return {
        "ok": True,
        "deleted_agent_id": agent_id,
        "display_name": removed["display_name"],
    }



class FileRules(BaseModel):
    local_files: bool | None
    file_limit_bytes: int = Field(ge=0)
    file_types: list[str]

@router.put("/{agent_id}/files")
async def set_file_rules(agent_id: str, payload: FileRules, request: Request):
    db = _get_db(request)
    agent = db.get_agent(agent_id)
    if not agent or agent["adapter_type"] != "cli_mcp":
        raise HTTPException(400, "仅本地命令行执行器可配置附件读取")
    db.update_agent(agent_id, endpoint_config={**agent["endpoint_config"], **payload.model_dump()})
    return {"ok": True}


@router.get("/runtime/capabilities")
async def runtime_capabilities(request: Request):
    """Return protocol support without exporting executable paths, credentials or prompts."""
    result = []
    for row in _get_db(request).list_agents():
        cfg = row.get("endpoint_config") or {}
        transport = (cfg.get("cli_transport") or "cli") if row["adapter_type"]=="cli_mcp" else row["adapter_type"]
        native = transport in ("acp","codex_server")
        result.append(dict(agent_id=row["agent_id"], transport=transport, status=row["status"],
                           capabilities=row.get("capabilities",[]), configured_model=cfg.get("model_name"),
                           last_test_ok=row.get("last_test_ok"), test_scope="handshake" if native else "adapter",
                           events=["call"]+(["session","plan","tool","output"] if native else []),
                           resume=False, interactive_permissions=False))
    return {"version":1,"transports":["cli","acp","codex_server","official_api","local_http","web_playwright"],
            "agents":result}

_verifying = set()


@router.post("/{agent_id}/verify-reply")
async def verify_reply(agent_id: str, request: Request, authorize: bool = False):
    db = _get_db(request)
    agent = db.get_agent(agent_id)
    if not agent:
        raise HTTPException(404, "执行器不存在")
    if (interactive(agent) or login(db, agent) == "required") and not authorize:
        raise HTTPException(409, "请主动选择授权并验证")
    if agent_id in _verifying:
        raise HTTPException(409, "正在验证，请勿重复操作")
    _verifying.add(agent_id)
    try:
        return await _verify(agent_id, request, authorize)
    finally:
        _verifying.discard(agent_id)


async def _verify(agent_id: str, request: Request, authorize: bool):
    """Opt-in live verification, independent of the connection probe."""
    import asyncio,secrets,tempfile
    db=_get_db(request)
    agent=db.get_agent(agent_id)
    if not agent:
        raise HTTPException(404,"执行器不存在")
    secret=_get_security(request).get_secret(agent["key_ref"]) if agent.get("key_ref") else None
    code=secrets.token_hex(6).upper()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as wd:
        cfg=dict(agent["endpoint_config"],working_dir=wd,timeout_sec=60)
        adapter=build_adapter(agent["adapter_type"],cfg,api_key=secret)
        adapter.interactive_authorization = authorize
        if agent["adapter_type"] == "web_playwright":
            adapter.background_only = True
        try:
            result=await asyncio.wait_for(adapter.execute("","请只回复这个校验码，不要解释，不调用工具，不读取文件："+code),100)
            ok=bool(result.ok and result.output.strip()==code)
            if ok:
                message = "实测问答通过 · 校验码匹配"
            elif classify(result) == State.AUTH:
                record(db, agent, "required")
                message = "实测问答失败 · 请完成登录授权"
            else:
                message = "实测问答失败 · " + ("校验码不匹配" if result.ok else "未收到有效回答")
        except Exception as exc:
            ok=False
            message="实测问答失败 · "+type(exc).__name__
    latest = db.get_agent(agent_id)
    if not latest or latest["updated_at"] != agent["updated_at"]:
        raise HTTPException(409, "执行器已变更，请重新验证")
    if ok and (authorize or login(db, agent) != "required"):
        record(db, agent, "verified")
    elif login(db, agent) != "required":
        record(db, agent, "unknown")
    db.update_test_result(agent_id,ok=ok,message=message)
    return {"ok":ok,"message":message}

@router.post("/{agent_id}/web-account")
async def web_account(agent_id: str, request: Request, automatic: bool = False):
    db = _get_db(request)
    agent = db.get_agent(agent_id)
    if not agent or agent["adapter_type"] != "web_playwright":
        raise HTTPException(400, "请选择网页模型")
    adapter = build_adapter("web_playwright", agent["endpoint_config"])
    try:
        message = await adapter.account_action(automatic)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc
    record(db, agent, "unknown")
    db.update_test_result(agent_id, ok=False, message="账号已切换，待实测问答")
    return {"message": message, "verified": False}
