"""任务派发、实时进度查询与历史任务记录路由。"""

from __future__ import annotations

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
    record = orch.create_task(
        prompt=payload.prompt,
        extra_input=payload.extra_input,
        flow_id=payload.flow_id,
        max_revisions=payload.max_revisions,
    )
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
    if detail.get("status") in ("running", "queued", "waiting_approval"):
        raise HTTPException(status_code=409, detail="该任务正在运行或等待放行，请先停止后再删除")
    deleted = orch.db.delete_task_record(task_id)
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
        f"- **总耗时**：{total_sec_str}（顶班 {stats.get('fallback_count', 0)} 次 / 重试或打回 {stats.get('retry_count', 0)} 次 / 超时跳过 {stats.get('auto_skip_count', 0)} 次）",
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
