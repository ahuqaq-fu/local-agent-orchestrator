"""FastAPI 主入口（仅监听 127.0.0.1:12450，自动注入本地安全令牌，托管离线前端与 ntfy 后台监听）。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from app.config import FRONTEND_DIR, HOST, PORT, resolve_data_dir
from app.database import Database
from app.dsh_coordinator import DshCoordinator
from app.ntfy_service import HttpSender, NtfyService
from app.orchestrator import AdapterFactory, WorkflowOrchestrator
from app.power_guard import PowerGuard
from app.routers import agents, ntfy, settings, system, tasks, workflows
from app.security import SecurityManager


def create_app(
    data_dir: Path | str | None = None,
    *,
    frontend_dir: Path | str | None = None,
    force_fallback_vault: bool = False,
    adapter_factory: AdapterFactory | None = None,
    cooldown_sec: float = 60.0,
    enable_ntfy_listener: bool = False,
    ntfy_http_sender: HttpSender | None = None,
    seed_builtin_tools: bool = False,
) -> FastAPI:
    """构建独立可测试的 FastAPI 应用实例。"""
    resolved_data = resolve_data_dir(data_dir)
    resolved_frontend = Path(frontend_dir).resolve() if frontend_dir is not None else FRONTEND_DIR

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        if enable_ntfy_listener:
            application.state.ntfy.start_ntfy_listener()
        try:
            yield
        finally:
            await application.state.ntfy.stop_ntfy_listener()
            application.state.power_guard.release_all()

    app = FastAPI(
        title="流水线协同",
        version="4.3.1",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    app.state.data_dir = resolved_data
    app.state.db = Database(resolved_data / "pipeline.db")
    if seed_builtin_tools:
        app.state.db.ensure_builtin_tool_pool()
        app.state.db.ensure_default_workflow_slots("default", upgrade_legacy=True)
    app.state.security = SecurityManager(
        resolved_data,
        force_fallback_vault=force_fallback_vault,
    )
    app.state.power_guard = PowerGuard()
    app.state.dsh = DshCoordinator()
    saved_coord_id = (app.state.db.get_setting("coordinator_agent_id", "builtin_dsh") or "builtin_dsh").strip() or "builtin_dsh"
    if saved_coord_id != "builtin_dsh":
        saved_coord_agent = app.state.db.get_agent(saved_coord_id)
        if saved_coord_agent is not None:
            app.state.dsh.set_coordinator(saved_coord_id, str(saved_coord_agent.get("display_name") or saved_coord_id))

    orchestrator = WorkflowOrchestrator(
        app.state.db,
        app.state.security,
        resolved_data,
        adapter_factory=adapter_factory,
        cooldown_sec=cooldown_sec,
        power_guard=app.state.power_guard,
        dsh=app.state.dsh,
    )
    async def _remote_dispatch(prompt: str, extra: str) -> dict[str, object]:
        record = orchestrator.create_task(
            prompt=prompt,
            extra_input=extra,
            flow_id="default",
        )
        orchestrator.launch_task_background(record["task_id"])
        return {
            "ok": True,
            "task_id": record["task_id"],
            "status": "queued",
            "message": f"已启动任务 {record['task_id']}",
        }

    ntfy_service = NtfyService(
        resolved_data,
        app.state.db,
        on_approve=orchestrator.approve_task,
        on_stop=orchestrator.force_stop_task,
        on_dispatch=_remote_dispatch,
        http_sender=ntfy_http_sender,
    )
    orchestrator.ntfy_service = ntfy_service

    app.state.orchestrator = orchestrator
    app.state.ntfy = ntfy_service

    app.include_router(agents.router)
    app.include_router(system.router)
    app.include_router(workflows.router)
    app.include_router(tasks.router)
    app.include_router(ntfy.router)
    app.include_router(settings.router)

    if resolved_frontend.exists():
        app.mount(
            "/static",
            StaticFiles(directory=str(resolved_frontend)),
            name="static",
        )

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"ok": True, "host": HOST, "port": PORT}

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        index_path = resolved_frontend / "index.html"
        if not index_path.exists():
            return HTMLResponse(
                content="<h1>前端文件缺失，请确认 frontend/index.html 存在</h1>",
                status_code=500,
            )
        raw_html = index_path.read_text(encoding="utf-8")
        injected = app.state.security.inject_token_into_html(raw_html)
        return HTMLResponse(
            content=injected,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "X-Content-Type-Options": "nosniff",
            },
        )

    return app


app = create_app(enable_ntfy_listener=True, seed_builtin_tools=True)
