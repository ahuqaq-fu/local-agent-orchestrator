"""系统辅助接口：本机端口扫描、Windows 原生文件选择框、厂商预设模板。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request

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


@router.get("/dsh-status")
async def get_dsh_coordinator_status(request: Request) -> dict[str, Any]:
    """返回全局独立「流水线协调员 (dsh)」实时调度状态与手机 ntfy 通信状态。"""
    ntfy_info = request.app.state.ntfy.get_pairing_info() if hasattr(request.app.state, "ntfy") else {}
    return request.app.state.dsh.get_snapshot(ntfy_info=ntfy_info)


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
