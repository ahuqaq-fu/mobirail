"""系统辅助接口：本机端口扫描、Windows 原生文件选择框、厂商预设模板。"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.config import APP_VERSION, HOST, PORT, vendor_presets_payload
from app.scanner import scan_local_services
from app.schemas import PickFileResponse, ScanResponse
from app.security import verify_local_token

router = APIRouter(
    prefix="/api/system",
    tags=["system"],
    dependencies=[Depends(verify_local_token)],
)


def _open_native_file_dialog() -> str:
    """在独立线程中唤起 Windows 原生置顶文件选择对话框。"""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        selected = filedialog.askopenfilename(
            parent=root,
            title="选择本地可执行程序或脚本",
            filetypes=[
                ("可执行程序与脚本", "*.exe *.bat *.cmd *.py"),
                ("可执行文件 (*.exe)", "*.exe"),
                ("Python 脚本 (*.py)", "*.py"),
                ("批处理脚本 (*.bat;*.cmd)", "*.bat *.cmd"),
                ("所有文件 (*.*)", "*.*"),
            ],
        )
        return str(selected or "").strip()
    finally:
        try:
            root.destroy()
        except Exception:
            pass


@router.get("/info")
async def get_system_info(request: Request) -> dict[str, Any]:
    db = request.app.state.db
    return {
        "ok": True,
        "version": APP_VERSION,
        "host": HOST,
        "port": PORT,
        "journal_mode": db.get_journal_mode(),
        "tables": db.list_tables(),
    }


_update_repo = os.environ.get("MOBIRAIL_RELEASE_REPO", "").strip()
if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", _update_repo):
    _update_repo = ""
GITHUB_LATEST_RELEASE_API = f"https://api.github.com/repos/{_update_repo}/releases/latest"
GITHUB_RELEASES_PAGE = f"https://github.com/{_update_repo}/releases" if _update_repo else ""


def _parse_semver_tuple(ver: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", str(ver or ""))[:4]]
    return tuple(nums) if nums else (0,)


@router.get("/check-update")
async def check_for_updates() -> dict[str, Any]:
    """手动触发的版本更新检查（默认绝不自动联网；严格 5 秒超时；断网安全降级不阻塞）。"""
    if not _update_repo:
        return dict(ok=False, offline=True, current_version=APP_VERSION, latest_version=APP_VERSION,
                    has_update=False, release_url="", message="此分发包未设置更新来源，请从原下载渠道获取新版")
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
            resp = await client.get(
                GITHUB_LATEST_RELEASE_API,
                headers={"Accept": "application/vnd.github+json", "User-Agent": f"mobirail/{APP_VERSION}"},
            )
        if resp.status_code >= 400:
            return {
                "ok": False,
                "offline": True,
                "current_version": APP_VERSION,
                "latest_version": APP_VERSION,
                "has_update": False,
                "release_url": GITHUB_RELEASES_PAGE,
                "message": f"暂无法获取远端版本信息（HTTP {resp.status_code}），当前运行 v{APP_VERSION}",
            }
        data = resp.json()
        latest_tag = str(data.get("tag_name") or "").strip().lstrip("vV") or APP_VERSION
        html_url = str(data.get("html_url") or GITHUB_RELEASES_PAGE).strip()
        has_update = _parse_semver_tuple(latest_tag) > _parse_semver_tuple(APP_VERSION)
        return {
            "ok": True,
            "offline": False,
            "current_version": APP_VERSION,
            "latest_version": latest_tag,
            "has_update": has_update,
            "release_url": html_url,
            "message": (
                f"发现新版本 v{latest_tag}（当前 v{APP_VERSION}），可前往 Releases 下载更新"
                if has_update
                else f"当前为{'预览版' if '-' in APP_VERSION else '正式版'} v{APP_VERSION}。最新正式版为 v{latest_tag}。"
            ),
        }
    except Exception:
        return {
            "ok": False,
            "offline": True,
            "current_version": APP_VERSION,
            "latest_version": APP_VERSION,
            "has_update": False,
            "release_url": GITHUB_RELEASES_PAGE,
            "message": f"暂时无法检查更新，请稍后再试（当前版本 v{APP_VERSION}）",
        }


class DshCoordinatorSwitchRequest(BaseModel):
    agent_id: str = Field(default="builtin_dsh", description="目标协调员 ID，builtin_dsh 表示内置轻量协调员 dsh")


@router.get("/dsh-status")
async def get_dsh_coordinator_status(request: Request) -> dict[str, Any]:
    """返回全局独立「流水线协调员」实时调度状态、当前选定协调员与手机 ntfy 通信状态。"""
    db = request.app.state.db
    dsh = request.app.state.dsh
    saved_id = (db.get_setting("coordinator_agent_id", "builtin_dsh") or "builtin_dsh").strip() or "builtin_dsh"
    if saved_id == "builtin_dsh":
        if dsh.coordinator_agent_id != "builtin_dsh":
            dsh.set_coordinator("builtin_dsh", "dsh")
    else:
        agent = db.get_agent(saved_id)
        if agent is not None:
            dsh.set_coordinator(saved_id, str(agent.get("display_name") or saved_id))
        else:
            db.set_setting("coordinator_agent_id", "builtin_dsh")
            dsh.set_coordinator("builtin_dsh", "dsh")
    ntfy_info = request.app.state.ntfy.get_public_status() if hasattr(request.app.state, "ntfy") else {}
    return dsh.get_snapshot(ntfy_info=ntfy_info)


@router.put("/dsh-coordinator")
async def switch_dsh_coordinator(
    payload: DshCoordinatorSwitchRequest,
    request: Request,
) -> dict[str, Any]:
    """动态切换全局独立「流水线协调员」所使用的执行器并持久化到 SQLite settings。"""
    db = request.app.state.db
    dsh = request.app.state.dsh
    target_id = (payload.agent_id or "builtin_dsh").strip() or "builtin_dsh"
    if target_id == "builtin_dsh":
        display_name = "dsh"
    else:
        agent = db.get_agent(target_id)
        if agent is None:
            raise HTTPException(status_code=404, detail="找不到要切换的协调员工具，请先刷新工具列表")
        display_name = str(agent.get("display_name") or target_id)

    db.set_setting("coordinator_agent_id", target_id)
    dsh.set_coordinator(target_id, display_name)
    ntfy_info = request.app.state.ntfy.get_public_status() if hasattr(request.app.state, "ntfy") else {}
    snap = dsh.get_snapshot(ntfy_info=ntfy_info)
    snap["ok"] = True
    snap["message"] = f"已将全局流水线协调员切换为「{display_name}」（权限仍严格锁定为流转与汇报）"
    return snap


@router.post("/quit")
async def quit_desktop_app(request: Request) -> dict[str, Any]:
    """彻底退出后台挂活引擎与托盘程序（点击窗口右上角关闭仅隐藏至托盘，此处用于显式彻底退出）。"""
    cb = getattr(request.app.state, "quit_app_cb", None)
    if callable(cb):
        loop = asyncio.get_running_loop()
        loop.call_later(0.15, cb)
        return {"ok": True, "message": "正在彻底退出 mobirail..."}
    return {"ok": True, "message": "当前以非原生桌面窗口模式运行"}


@router.get("/presets")
async def get_presets() -> dict[str, Any]:
    return vendor_presets_payload()


@router.get("/scan-ports", response_model=ScanResponse)
@router.post("/scan-ports", response_model=ScanResponse)
async def scan_ports(request: Request) -> ScanResponse:
    db = request.app.state.db
    registered_ports = db.get_registered_local_ports()
    result = await scan_local_services(registered_ports=registered_ports)
    return ScanResponse(**result)


def _open_native_folder_dialog() -> str:
    """在独立线程中唤起 Windows 原生置顶文件夹选择对话框（用于补充扫描本地 GGUF 模型目录）。"""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        selected = filedialog.askdirectory(
            parent=root,
            title="选择本机 GGUF 模型所在文件夹",
            mustexist=True,
        )
        return str(selected or "").strip()
    finally:
        try:
            root.destroy()
        except Exception:
            pass


@router.post("/pick-folder", response_model=PickFileResponse)
async def pick_local_folder() -> PickFileResponse:
    try:
        chosen = await asyncio.to_thread(_open_native_folder_dialog)
    except Exception as exc:
        return PickFileResponse(
            selected=False,
            message=f"无法唤起系统文件夹选择框（可手动输入目录路径）：{exc}",
        )

    if not chosen:
        return PickFileResponse(selected=False, message="已取消选择")

    p = Path(chosen).resolve()
    return PickFileResponse(
        selected=True,
        file_path=str(p),
        file_name=p.name or str(p),
        message=f"已选择目录：{p}",
    )


@router.post("/pick-file", response_model=PickFileResponse)
async def pick_local_file() -> PickFileResponse:
    try:
        chosen = await asyncio.to_thread(_open_native_file_dialog)
    except Exception as exc:
        return PickFileResponse(
            selected=False,
            message=f"无法唤起系统文件选择框（可在当前无图形界面环境下手动输入路径）：{exc}",
        )

    if not chosen:
        return PickFileResponse(selected=False, message="已取消选择")

    p = Path(chosen).resolve()
    return PickFileResponse(
        selected=True,
        file_path=str(p),
        file_name=p.name or str(p),
        message=f"已选择：{p.name}",
    )


@router.get("/external-sessions")
async def get_external_sessions(limit: int = 12) -> dict[str, Any]:
    """只读监视本机官方 AI 客户端（Antigravity / Codex / Claude）活跃会话状态。"""
    from app.external_monitor import scan_external_sessions

    return await asyncio.to_thread(scan_external_sessions, max(1, min(limit, 30)))


@router.get("/external-sessions/{session_id}")
async def get_external_session_timeline(session_id: str, limit: int = 25) -> dict[str, Any]:
    """只读获取指定外部官方会话的实时步骤时间线。"""
    from fastapi import HTTPException
    from app.external_monitor import get_external_session_detail

    detail = await asyncio.to_thread(get_external_session_detail, session_id, max(1, min(limit, 50)))
    if not detail:
        raise HTTPException(status_code=404, detail="找不到对应的外部会话")
    return detail


@router.get("/external-sessions/{session_id}/review-preview")
async def get_external_review_preview(session_id: str, request: Request) -> dict[str, Any]:
    """只读返回外部会话脱敏复核草稿及自动推荐的异构复核模型（供用户先确认）。"""
    from fastapi import HTTPException
    from app.external_monitor import build_external_review_preview

    preview = await asyncio.to_thread(build_external_review_preview, session_id)
    if not preview:
        raise HTTPException(status_code=404, detail="找不到对应的外部会话")
    orch = request.app.state.orchestrator
    recommended, _, _ = orch.resolve_agent_for_slot(
        {"required_capabilities": ["text"], "bound_agent_id": None},
        prefer_avoid_vendors={preview["source_vendor"]},
    )
    return {
        "preview": preview,
        "recommended_agent": (
            {
                "agent_id": recommended["agent_id"],
                "display_name": recommended["display_name"],
            }
            if recommended
            else None
        ),
    }


@router.post("/external-sessions/{session_id}/review", status_code=202)
async def launch_external_cross_review(session_id: str, request: Request) -> dict[str, Any]:
    """经用户显式脱敏确认后，拉进 MobiRail 并选用异构模型启动独立交叉复核。"""
    from fastapi import HTTPException
    from app.external_monitor import build_external_review_preview

    body = await request.json()
    if not isinstance(body, dict) or body.get("confirmed") is not True:
        raise HTTPException(status_code=400, detail="请先审阅脱敏预览并显式确认（confirmed=true）后再发起复核")
    preview = await asyncio.to_thread(build_external_review_preview, session_id)
    if not preview:
        raise HTTPException(status_code=404, detail="找不到对应的外部会话")

    orch = request.app.state.orchestrator
    explicit_aid = str(body.get("agent_id") or "").strip() or None
    chosen = orch.db.get_agent(explicit_aid) if explicit_aid else None
    if chosen is None:
        chosen, _, _ = orch.resolve_agent_for_slot(
            {"required_capabilities": ["text"], "bound_agent_id": None},
            prefer_avoid_vendors={preview["source_vendor"]},
        )
    review_prompt = str(body.get("review_prompt") or "").strip() or preview["suggested_review_prompt"]
    created = orch.create_task(
        prompt=review_prompt,
        agent_id=chosen["agent_id"] if chosen else None,
        permission_mode="readonly",
    )
    if body.get("auto_run", True):
        orch.launch_task_background(created["task_id"])
    return {
        "ok": True,
        "task_id": created["task_id"],
        "source_vendor": preview["source_vendor"],
        "review_agent_id": chosen["agent_id"] if chosen else None,
        "review_agent_name": chosen["display_name"] if chosen else None,
    }
