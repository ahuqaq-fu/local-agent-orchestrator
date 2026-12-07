"""任务派发、实时进度查询与历史任务记录路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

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
    if not orch.get_task_detail(task_id):
        raise HTTPException(status_code=404, detail="找不到对应的任务记录")
    return await orch.force_stop_task(task_id)
