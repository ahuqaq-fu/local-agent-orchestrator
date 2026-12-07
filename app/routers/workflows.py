"""动态工作流编排与 /skill 技能说明书扫描路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from app.database import Database
from app.schemas import (
    SkillItemResponse,
    WorkflowResponse,
    WorkflowSlotResponse,
    WorkflowSlotsUpdateRequest,
)
from app.security import verify_local_token
from app.skill_loader import list_available_skills

router = APIRouter(
    prefix="/api/workflows",
    tags=["workflows"],
    dependencies=[Depends(verify_local_token)],
)


def _get_db(request: Request) -> Database:
    return request.app.state.db


@router.get("/default", response_model=WorkflowResponse)
async def get_default_workflow(request: Request) -> WorkflowResponse:
    db = _get_db(request)
    slots = db.ensure_default_workflow_slots("default")
    return WorkflowResponse(
        flow_id="default",
        total_steps=len(slots),
        slots=[WorkflowSlotResponse(**s) for s in slots],
    )


@router.put("/slots", response_model=WorkflowResponse)
async def update_workflow_slots(
    payload: WorkflowSlotsUpdateRequest,
    request: Request,
) -> WorkflowResponse:
    db = _get_db(request)
    raw_slots = [item.model_dump() for item in payload.slots]
    updated = db.replace_workflow_slots(payload.flow_id, raw_slots)
    return WorkflowResponse(
        flow_id=payload.flow_id,
        total_steps=len(updated),
        slots=[WorkflowSlotResponse(**s) for s in updated],
    )


@router.get("/skills")
async def get_available_skills(request: Request) -> dict[str, Any]:
    extra_dirs = getattr(request.app.state, "extra_skill_dirs", None)
    skills = list_available_skills(extra_dirs=extra_dirs)
    return {
        "total": len(skills),
        "skills": [SkillItemResponse(**s).model_dump() for s in skills],
    }
