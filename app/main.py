"""FastAPI 主入口（仅监听 127.0.0.1:12450，自动注入本地安全令牌，托管离线前端与 ntfy 后台监听）。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import APP_VERSION, FRONTEND_DIR, HOST, PORT, resolve_data_dir
from app.database import Database
from app.direct_connection_probe import DesktopProbe
from app.routers import direct_probe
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
            application.state.direct_probe.stop()
            application.state.orchestrator.stop_timeout_watcher()
            await application.state.ntfy.stop_ntfy_listener()
            application.state.power_guard.release_all()

    app = FastAPI(
        title="mobirail",
        version=APP_VERSION,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    # 本地回环 Host/Origin 安全护栏：拦截非本地回环域名的 DNS Rebinding 访问
    _ALLOWED_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}

    @app.middleware("http")
    async def _enforce_local_host_guard(request: Request, call_next):
        raw_host = (request.headers.get("host") or "").strip().lower()
        if raw_host:
            host_only = raw_host.split(":", 1)[0] if not raw_host.startswith("[") else raw_host.split("]", 1)[0] + "]"
            if host_only not in _ALLOWED_LOCAL_HOSTS:
                return JSONResponse(status_code=403, content={"detail": "安全拦截：仅允许本机回环地址访问"})
        origin = (request.headers.get("origin") or "").strip().lower()
        if origin:
            from urllib.parse import urlparse
            orig_host = (urlparse(origin).hostname or "").lower()
            if orig_host and orig_host not in ("127.0.0.1", "localhost", "::1"):
                return JSONResponse(status_code=403, content={"detail": "安全拦截：禁止跨站 Origin 访问本地引擎"})
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        return response

    app.state.data_dir = resolved_data
    app.state.direct_probe = DesktopProbe(resolved_data / "direct_probe.db")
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
    orchestrator.recover_stale_state_on_startup()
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
        on_remote_command=orchestrator.handle_remote_command,
        http_sender=ntfy_http_sender,
    )
    orchestrator.ntfy_service = ntfy_service

    app.state.orchestrator = orchestrator
    app.state.ntfy = ntfy_service
    app.state.show_window_cb = None
    app.state.quit_app_cb = None

    app.include_router(agents.router)
    app.include_router(direct_probe.router)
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
        return {"ok": True, "host": HOST, "port": PORT, "version": APP_VERSION}

    @app.post("/internal/show-window")
    async def internal_show_window() -> dict[str, object]:
        """仅供本机单实例重复点击任务栏/桌面快捷方式时唤回后台挂活的主窗口。"""
        cb = getattr(app.state, "show_window_cb", None)
        if callable(cb):
            try:
                cb()
                return {"ok": True, "shown": True}
            except Exception as exc:
                return {"ok": False, "shown": False, "message": str(exc)}
        return {"ok": True, "shown": False}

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
