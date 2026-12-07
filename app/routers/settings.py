"""本地应用设置持久化路由（view_mode 等前端视图偏好，严格存储于本地 SQLite settings 表）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.database import Database
from app.schemas import SettingsResponse, SettingsUpdateRequest, ViewMode
from app.security import verify_local_token

router = APIRouter(
    prefix="/api/settings",
    tags=["settings"],
    dependencies=[Depends(verify_local_token)],
)

VALID_VIEW_MODES: set[str] = {"pipeline", "developer"}


def _get_db(request: Request) -> Database:
    return request.app.state.db


def _safe_view_mode(raw: str | None) -> ViewMode:
    if raw in VALID_VIEW_MODES:
        return raw  # type: ignore[return-value]
    return "pipeline"


_SENSITIVE_SETTING_KEYS: frozenset[str] = frozenset({"remote_pin"})


def _public_settings(all_cfg: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in all_cfg.items() if k not in _SENSITIVE_SETTING_KEYS}


@router.get("", response_model=SettingsResponse)
async def get_settings(request: Request) -> SettingsResponse:
    db = _get_db(request)
    all_cfg = _public_settings(db.get_all_settings())
    mode = _safe_view_mode(all_cfg.get("view_mode"))
    all_cfg["view_mode"] = mode
    return SettingsResponse(ok=True, view_mode=mode, settings=all_cfg)


@router.post("", response_model=SettingsResponse)
async def update_settings(
    payload: SettingsUpdateRequest,
    request: Request,
) -> SettingsResponse:
    db = _get_db(request)
    db.set_setting("view_mode", payload.view_mode)
    all_cfg = _public_settings(db.get_all_settings())
    all_cfg["view_mode"] = payload.view_mode
    return SettingsResponse(ok=True, view_mode=payload.view_mode, settings=all_cfg)
