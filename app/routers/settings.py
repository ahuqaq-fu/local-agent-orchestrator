"""本地应用设置持久化路由（view_mode 等前端视图偏好，严格存储于本地 SQLite settings 表）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.database import Database
from app.schemas import SettingsResponse, SettingsUpdateRequest, UiTheme, ViewMode
from app.security import verify_local_token

router = APIRouter(
    prefix="/api/settings",
    tags=["settings"],
    dependencies=[Depends(verify_local_token)],
)

VALID_VIEW_MODES: set[str] = {"pipeline", "developer"}
VALID_UI_THEMES: set[str] = {"comic", "minimal"}


def _get_db(request: Request) -> Database:
    return request.app.state.db


def _safe_view_mode(raw: str | None) -> ViewMode:
    if raw in VALID_VIEW_MODES:
        return raw  # type: ignore[return-value]
    return "pipeline"


def _safe_ui_theme(raw: str | None) -> UiTheme:
    if raw in VALID_UI_THEMES:
        return raw  # type: ignore[return-value]
    return "comic"


_SENSITIVE_SETTING_KEYS: frozenset[str] = frozenset({"remote_pin"})


def _public_settings(all_cfg: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in all_cfg.items() if k not in _SENSITIVE_SETTING_KEYS}


@router.get("", response_model=SettingsResponse)
async def get_settings(request: Request) -> SettingsResponse:
    db = _get_db(request)
    all_cfg = _public_settings(db.get_all_settings())
    mode = _safe_view_mode(all_cfg.get("view_mode"))
    theme = _safe_ui_theme(all_cfg.get("ui_theme"))
    all_cfg["view_mode"] = mode
    all_cfg["ui_theme"] = theme
    return SettingsResponse(ok=True, view_mode=mode, ui_theme=theme, settings=all_cfg)


@router.post("", response_model=SettingsResponse)
@router.put("", response_model=SettingsResponse)
async def update_settings(
    payload: SettingsUpdateRequest,
    request: Request,
) -> SettingsResponse:
    db = _get_db(request)
    if payload.view_mode is not None:
        db.set_setting("view_mode", payload.view_mode)
    if payload.ui_theme is not None:
        db.set_setting("ui_theme", payload.ui_theme)
    all_cfg = _public_settings(db.get_all_settings())
    mode = _safe_view_mode(all_cfg.get("view_mode"))
    theme = _safe_ui_theme(all_cfg.get("ui_theme"))
    all_cfg["view_mode"] = mode
    all_cfg["ui_theme"] = theme
    return SettingsResponse(ok=True, view_mode=mode, ui_theme=theme, settings=all_cfg)
