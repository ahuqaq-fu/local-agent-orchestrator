"""ntfy 双模式手机扫码配对、自定义配置、重置频道与测试推送路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from app.ntfy_service import NtfyService
from app.schemas import NtfyConfigUpdateRequest, NtfyPinUpdateRequest
from app.security import verify_local_token

router = APIRouter(
    prefix="/api/ntfy",
    tags=["ntfy"],
    dependencies=[Depends(verify_local_token)],
)


def _get_ntfy(request: Request) -> NtfyService:
    return request.app.state.ntfy


@router.get("/pairing")
async def get_ntfy_pairing(request: Request) -> dict[str, Any]:
    return _get_ntfy(request).get_pairing_info()


@router.put("/config")
async def update_ntfy_config(
    payload: NtfyConfigUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return await _get_ntfy(request).update_config(
            server_url=payload.server_url,
            enabled=payload.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/reset")
async def reset_ntfy_topics(request: Request) -> dict[str, Any]:
    return await _get_ntfy(request).reset_topics()


@router.put("/pin")
async def update_ntfy_pin(
    payload: NtfyPinUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    ntfy = _get_ntfy(request)
    try:
        ntfy.set_remote_pin(payload.pin)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ntfy.get_pairing_info()


@router.post("/test")
async def send_ntfy_test(request: Request) -> dict[str, Any]:
    ntfy = _get_ntfy(request)
    res = await ntfy.send_mobile_notification(
        title="AI 工作台连接测试",
        message="收到这条消息说明手机扫码绑定成功！你可以点击下方按钮测试双向遥控回传。",
        task_id="test_ping",
        include_actions=True,
        priority=4,
    )
    return {
        **res,
        "pairing": ntfy.get_pairing_info(),
    }
