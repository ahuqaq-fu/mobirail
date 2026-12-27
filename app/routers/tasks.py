"""任务派发、实时进度查询与历史任务记录路由。"""

from __future__ import annotations

import asyncio
import json
from fastapi.responses import StreamingResponse
from app.timeline import page as event_page
from typing import Any

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from app.config import APP_VERSION
from app.orchestrator import WorkflowOrchestrator
from app.schemas import TaskDetailResponse, TaskRunRequest, TaskSummaryItem
from app.security import verify_local_token

router = APIRouter(
    prefix="/api/tasks",
    tags=["tasks"],
    dependencies=[Depends(verify_local_token)],
)


def _get_orchestrator(request: Request) -> WorkflowOrchestrator:
    return request.app.state.orchestrator


@router.post("/run", status_code=202)
async def run_task(
    payload: TaskRunRequest,
    request: Request,
) -> dict[str, Any]:
    orch = _get_orchestrator(request)
    try:
        record = orch.create_task(
            prompt=payload.prompt, attachments=payload.attachments,
            extra_input=payload.extra_input,
            flow_id=payload.flow_id,
            max_revisions=payload.max_revisions,
            agent_id=payload.agent_id,
            slots_override=payload.slots_override,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    orch.launch_task_background(record["task_id"])
    return {
        "ok": True,
        "task_id": record["task_id"],
        "flow_id": record["flow_id"],
        "status": "queued",
        "version": record["version"],
    }


@router.get("", response_model=dict[str, Any])
async def list_tasks(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    orch = _get_orchestrator(request)
    items = orch.list_tasks(limit=limit)
    return {
        "total": len(items),
        "tasks": [TaskSummaryItem(**i).model_dump() for i in items],
    }


@router.get("/{task_id}", response_model=TaskDetailResponse)
async def get_task_detail(task_id: str, request: Request) -> TaskDetailResponse:
    orch = _get_orchestrator(request)
    detail = orch.get_task_detail(task_id)
    if not detail:
        raise HTTPException(status_code=404, detail="找不到对应的任务记录")
    return TaskDetailResponse(**detail)


@router.post("/{task_id}/approve")
async def approve_task(task_id: str, request: Request) -> dict[str, Any]:
    orch = _get_orchestrator(request)
    if not orch.get_task_detail(task_id):
        raise HTTPException(status_code=404, detail="找不到对应的任务记录")
    return await orch.approve_task(task_id)


@router.post("/{task_id}/force-stop")
async def force_stop_task(task_id: str, request: Request) -> dict[str, Any]:
    orch = _get_orchestrator(request)
    clean_id = task_id.lstrip("#").strip()
    if not orch.get_task_detail(clean_id):
        raise HTTPException(status_code=404, detail="找不到对应的任务记录")
    return await orch.force_stop_task(clean_id)


@router.post("/{task_id}/rollback")
async def rollback_task(task_id: str, request: Request) -> dict[str, Any]:
    """定向回滚指定活跃任务至上一环节（支持 #task_id 前缀，严禁误操作其他并发任务）。"""
    orch = _get_orchestrator(request)
    clean_id = task_id.lstrip("#").strip()
    if not orch.get_task_detail(clean_id):
        raise HTTPException(status_code=404, detail="找不到对应的任务记录")
    return await orch.rollback_task(clean_id, source="desktop_ui")


@router.delete("/{task_id}")
async def delete_task(task_id: str, request: Request) -> dict[str, Any]:
    """删除单条历史问题记录（运行中或等待放行的活跃任务禁止直接删除）。"""
    orch = _get_orchestrator(request)
    detail = orch.get_task_detail(task_id)
    if not detail:
        raise HTTPException(status_code=404, detail="找不到对应的历史问题记录")
    if detail.get("status") in ("running", "queued", "waiting_approval", "paused"):
        raise HTTPException(status_code=409, detail="任务尚未结束，请先停止再删除")
    deleted = orch.db.delete_task_record(task_id,detail["version"])
    if not deleted:
        raise HTTPException(409,"任务已变化，请刷新后再删除")
    return {"ok": deleted, "task_id": task_id, "message": "历史记录已删除"}


@router.get("/{task_id}/export")
async def export_task_markdown(task_id: str, request: Request) -> PlainTextResponse:
    """将指定历史问题的完整成果导出为 UTF-8 Markdown 文档。"""
    orch = _get_orchestrator(request)
    detail = orch.get_task_detail(task_id)
    if not detail:
        raise HTTPException(status_code=404, detail="找不到对应的历史问题记录")
    stats = detail.get("stats") or {}
    total_ms = int(stats.get("total_duration_ms") or 0)
    total_sec_str = f"{total_ms / 1000:.2f} 秒" if total_ms > 0 else "—"
    lines = [
        f"# 历史问题与成果档案 · {task_id}",
        "",
        f"- **状态**：{detail.get('status', '')}",
        f"- **更新时间**：{detail.get('updated_at', '')}",
        f"- **原始问题**：{detail.get('original_prompt', '')}",
        f"- **核心摘要**：{detail.get('summary', '')}",
        f"- **总耗时**：{total_sec_str}（切换执行器 {stats.get('fallback_count', 0)} 次 / 重试或打回 {stats.get('retry_count', 0)} 次 / 审批超时自动继续 {stats.get('auto_skip_count', 0)} 次）",
        "",
    ]
    step_timings = stats.get("step_timings") or []
    if step_timings:
        lines.extend(
            [
                "## 执行耗时简表",
                "",
                "| 步骤 | 岗位角色 | 实际执行工具 | 耗时 |",
                "| :---: | :--- | :--- | :---: |",
            ]
        )
        for st_t in step_timings:
            d_ms = int(st_t.get("duration_ms") or 0)
            d_str = f"{d_ms / 1000:.2f}s" if d_ms > 0 else "—"
            lines.append(
                f"| 第 {st_t.get('step_order', '')} 步 | {st_t.get('role_name', '')} | {st_t.get('agent_name', '')} | {d_str} |"
            )
        lines.append("")
    lines.extend(
        [
            "---",
            "",
            "## 最终成果",
            "",
            str(detail.get("deliverable") or "（暂无正文成果）"),
            "",
        ]
    )
    steps = detail.get("step_results") or []
    if steps:
        lines.extend(["---", "", "## 各步骤交接记录", ""])
        for st in steps:
            lines.extend(
                [
                    f"### 步骤 {st.get('step_order', '')} · {st.get('role_name', '')}（{st.get('agent_name', '')}）",
                    "",
                    str(st.get("deliverable") or st.get("summary") or ""),
                    "",
                ]
            )
    lines.extend(["---", "", f"*由 mobirail v{APP_VERSION} 自动导出*", ""])
    md_text = "\n".join(lines)
    fname = quote(f"{task_id}_成果.md")
    return PlainTextResponse(
        content=md_text,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"},
    )



@router.get("/{task_id}/events")
async def task_events(task_id: str, request: Request, after: int = Query(0,ge=0,le=9223372036854775807),
                      limit: int = Query(100,ge=1,le=250)):
    result = await asyncio.to_thread(event_page,_get_orchestrator(request).db,task_id,after,limit)
    if result is None:
        raise HTTPException(404,"任务不存在")
    return result


@router.get("/{task_id}/events/stream")
async def task_stream(task_id: str, request: Request, include_text: bool = False, after: int = Query(0,ge=0,le=9223372036854775807)):
    raw = request.headers.get("last-event-id","")
    if raw:
        if not raw.isascii() or not raw.isdigit() or len(raw)>19 or int(raw)>9223372036854775807:
            raise HTTPException(400,"无效事件游标")
        after = max(after,int(raw))
    db = _get_orchestrator(request).db
    first = await asyncio.to_thread(event_page,db,task_id,after,100,include_text)
    if first is None:
        raise HTTPException(404,"任务不存在")

    async def stream():
        batch, idle = first, 0
        while batch is not None and not await request.is_disconnected():
            for item in batch["events"]:
                yield f"id: {item['seq']}\nevent: progress\ndata: {json.dumps(item,ensure_ascii=False)}\n\n"
            cursor = batch["cursor"]
            if not batch["more"]:
                if batch["status"] in {"completed","stopped","failed","cancelled","succeeded"} and not batch["events"]:
                    yield 'event: end\ndata: '+json.dumps({"status":batch["status"],"cursor":cursor})+'\n\n'
                    return
                idle = idle+1 if not batch["events"] else 0
                if idle % 25 == 1:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(.4)
            batch = await asyncio.to_thread(event_page,db,task_id,cursor,100,include_text)
    return StreamingResponse(stream(),media_type="text/event-stream",
                             headers={"Cache-Control":"no-store","X-Accel-Buffering":"no"})


@router.post("/{task_id}/open-deliverable")
async def open_task_deliverable_on_pc(task_id: str, request: Request) -> dict[str, Any]:
    """将任务成果保存为安全路径下的 .md 文件并用系统默认应用打开。"""
    import os
    import re
    from pathlib import Path
    from app.config import DATA_DIR

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id):
        raise HTTPException(status_code=400, detail="非法任务编号")
    orch = _get_orchestrator(request)
    detail = orch.get_task_detail(task_id)
    if not detail:
        raise HTTPException(status_code=404, detail="找不到对应的任务记录")
    content = str(detail.get("deliverable") or detail.get("summary") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="该任务暂无可打开的成果内容")

    out_dir = (Path(DATA_DIR) / "deliverables").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = (out_dir / f"{task_id}.md").resolve()
    if out_file.parent != out_dir:
        raise HTTPException(status_code=400, detail="非法输出路径")

    title = str(detail.get("original_prompt") or task_id).strip().splitlines()[0][:60]
    out_file.write_text(f"# {title}\n\n{content}\n", encoding="utf-8")
    if hasattr(os, "startfile"):
        os.startfile(str(out_file))
    return {"ok": True, "path": str(out_file), "name": out_file.name}


@router.post("/{task_id}/export-word")
async def export_task_word(
    task_id: str,
    request: Request,
    to_desktop: bool = Query(default=False),
    open_after: bool = Query(default=True),
) -> dict[str, Any]:
    """将任务成果导出为真正的 Word (.docx) 文件，支持直接存到桌面并用 Word/WPS 打开。"""
    import os
    import re
    from pathlib import Path
    from app.config import DATA_DIR
    from app.docx_export import markdown_to_docx_bytes, safe_filename

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id):
        raise HTTPException(status_code=400, detail="非法任务编号")
    orch = _get_orchestrator(request)
    detail = orch.get_task_detail(task_id)
    if not detail:
        raise HTTPException(status_code=404, detail="找不到对应的任务记录")
    content = str(detail.get("deliverable") or detail.get("summary") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="该任务暂无可导出的成果内容")

    title = str(detail.get("original_prompt") or task_id).strip().splitlines()[0][:60]
    fname = safe_filename(title, task_id) + ".docx"
    out_dir = (Path.home() / "Desktop" if to_desktop else Path(DATA_DIR) / "deliverables").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = (out_dir / fname).resolve()
    if out_file.parent != out_dir:
        raise HTTPException(status_code=400, detail="非法输出路径")

    out_file.write_bytes(markdown_to_docx_bytes(title, content))
    if open_after and hasattr(os, "startfile"):
        os.startfile(str(out_file))
    return {"ok": True, "path": str(out_file), "name": out_file.name}


@router.post("/{task_id}/save-desktop")
async def save_task_to_desktop(
    task_id: str,
    request: Request,
    fmt: str = Query(default="md"),
) -> dict[str, Any]:
    """一键把任务成果保存到用户桌面（支持 md 或 docx）。"""
    import re
    from pathlib import Path
    from app.docx_export import markdown_to_docx_bytes, safe_filename

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id):
        raise HTTPException(status_code=400, detail="非法任务编号")
    orch = _get_orchestrator(request)
    detail = orch.get_task_detail(task_id)
    if not detail:
        raise HTTPException(status_code=404, detail="找不到对应的任务记录")
    content = str(detail.get("deliverable") or detail.get("summary") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="该任务暂无可保存的成果内容")

    title = str(detail.get("original_prompt") or task_id).strip().splitlines()[0][:60]
    ext = "docx" if fmt.lower() == "docx" else "md"
    desktop = (Path.home() / "Desktop").resolve()
    desktop.mkdir(parents=True, exist_ok=True)
    out_file = (desktop / f"{safe_filename(title, task_id)}.{ext}").resolve()
    if out_file.parent != desktop:
        raise HTTPException(status_code=400, detail="非法输出路径")

    if ext == "docx":
        out_file.write_bytes(markdown_to_docx_bytes(title, content))
    else:
        out_file.write_text(f"# {title}\n\n{content}\n", encoding="utf-8")
    return {"ok": True, "path": str(out_file), "name": out_file.name}
