"""系统辅助接口：本机端口扫描、Windows 原生文件选择框、厂商预设模板。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.config import CAPABILITY_LABELS, HOST, PORT, PRESET_CATEGORIES, VENDOR_PRESETS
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
        "host": HOST,
        "port": PORT,
        "journal_mode": db.get_journal_mode(),
        "tables": db.list_tables(),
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
    ntfy_info = request.app.state.ntfy.get_pairing_info() if hasattr(request.app.state, "ntfy") else {}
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
    ntfy_info = request.app.state.ntfy.get_pairing_info() if hasattr(request.app.state, "ntfy") else {}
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
    return {
        "categories": PRESET_CATEGORIES,
        "presets": VENDOR_PRESETS,
        "capability_labels": CAPABILITY_LABELS,
    }


@router.get("/scan-ports", response_model=ScanResponse)
@router.post("/scan-ports", response_model=ScanResponse)
async def scan_ports(request: Request) -> ScanResponse:
    db = request.app.state.db
    registered_ports = db.get_registered_local_ports()
    result = await scan_local_services(registered_ports=registered_ports)
    return ScanResponse(**result)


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
        file_name=p.name,
        message=f"已选择：{p.name}",
    )
