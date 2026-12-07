"""动态工作流编排与 /skill 技能说明书扫描路由。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.config import SKILLS_BUILTIN_DIR
from app.database import Database
from app.schemas import (
    SkillItemResponse,
    WorkflowResponse,
    WorkflowSlotResponse,
    WorkflowSlotsUpdateRequest,
)
from app.security import verify_local_token
from app.skill_loader import get_custom_skill_dirs, list_available_skills, resolve_skill_path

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



class SkillContentUpdateRequest(BaseModel):
    skill_path: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1)


def _ensure_safe_skill_file(skill_path: str, extra_dirs: list[Path] | None = None) -> Path:
    resolved = resolve_skill_path(skill_path)
    if resolved is None:
        raise HTTPException(status_code=404, detail="找不到对应的岗位提示词文件")
    allowed_roots = [SKILLS_BUILTIN_DIR.resolve(), *get_custom_skill_dirs(extra_dirs)]
    for root in allowed_roots:
        try:
            resolved.relative_to(root)
            return resolved
        except ValueError:
            continue
    raise HTTPException(status_code=403, detail="安全拦截：仅允许读写内置或用户技能目录中的岗位提示词")


@router.get("/skill-content")
async def get_skill_content(
    request: Request,
    skill_path: str = Query(..., description="岗位说明书路径"),
) -> dict[str, Any]:
    extra_dirs = getattr(request.app.state, "extra_skill_dirs", None)
    target = _ensure_safe_skill_file(skill_path, extra_dirs)
    return {
        "ok": True,
        "skill_path": skill_path,
        "file_name": target.name,
        "content": target.read_text(encoding="utf-8"),
    }


@router.put("/skill-content")
async def update_skill_content(
    payload: SkillContentUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    extra_dirs = getattr(request.app.state, "extra_skill_dirs", None)
    target = _ensure_safe_skill_file(payload.skill_path, extra_dirs)
    target.write_text(payload.content, encoding="utf-8")
    return {
        "ok": True,
        "skill_path": payload.skill_path,
        "file_name": target.name,
        "message": "岗位提示词已保存生效",
    }
