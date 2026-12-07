"""一键启动脚本：无黑框原生桌面窗口（pywebview）+ 后台纯本地引擎，支持 --no-browser / --headless。"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import TextIO

from app.config import BASE_DIR, DATA_DIR, DB_PATH, HOST, PORT, SECURITY_FILE_PATH

WINDOW_TITLE = "流水线协同"


def _ensure_safe_stdio() -> TextIO | None:
    """无控制台打包模式（--noconsole）下 sys.stdout/sys.stderr 为 None，自动重定向至本地日志防止 uvicorn 崩溃。"""
    if sys.stdout is not None and sys.stderr is not None:
        return None
    log_stream: TextIO | None = None
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        log_path = DATA_DIR / "engine.log"
        log_stream = log_path.open("a", encoding="utf-8", buffering=1)
    except Exception:
        try:
            log_stream = open(os.devnull, "w", encoding="utf-8")
        except Exception:
            log_stream = None
    if log_stream is not None:
        if sys.stdout is None:
            sys.stdout = log_stream
        if sys.stderr is None:
            sys.stderr = log_stream
    return log_stream


def _is_port_listening(host: str, port: int, timeout: float = 0.5) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def _wait_for_health(health_url: str, max_wait_sec: float = 15.0) -> bool:
    """轮询本机健康接口（显式绕过系统代理）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + max_wait_sec
    while time.monotonic() < deadline:
        try:
            with opener.open(health_url, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def _focus_existing_window(title: str) -> bool:
    """若已有同名可见桌面窗口在运行，直接将其置前唤醒。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if hwnd and user32.IsWindowVisible(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
    except Exception:
        pass
    return False


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "LocalAgentOrchestrator.PipelineCollab.Desktop"
        )
    except Exception:
        pass


def _resolve_window_icon() -> Path | None:
    candidates = [
        BASE_DIR / "assets" / "app_icon.ico",
        BASE_DIR / "frontend" / "favicon.ico",
        BASE_DIR / "build" / "app.ico",
    ]
    for path in candidates:
        if path.exists():
            return path
    return None


def _launch_native_window(url: str) -> bool:
    """启动原生 Windows WebView2 桌面窗口（独立临时缓存目录，彻底避免 0x800700AA 白屏锁冲突）。"""
    try:
        import webview

        icon_path = _resolve_window_icon()
        loaded_event = threading.Event()

        window = webview.create_window(
            WINDOW_TITLE,
            url,
            width=1380,
            height=880,
            min_size=(1100, 720),
            background_color="#F4F6FA",
            text_select=True,
        )

        def _on_loaded() -> None:
            loaded_event.set()
            print(f"[INFO] 桌面窗口已成功加载页面：{url}")

        if window is not None:
            window.events.loaded += _on_loaded

            def _load_watchdog() -> None:
                # 若 WebView2 内核异常导致 10 秒内仍未渲染，自动打开默认浏览器兜底并关闭白屏窗口
                if not loaded_event.wait(timeout=10.0):
                    print("[WARN] WebView2 渲染超时，自动降级至默认浏览器打开。")
                    webbrowser.open(url)
                    try:
                        window.destroy()
                    except Exception:
                        pass

            threading.Thread(target=_load_watchdog, daemon=True).start()

        # 关键：使用 private_mode=True 且不传固定 storage_path，使每次启动使用独立 WebView2 缓存目录，
        # 彻底杜绝多实例或残留句柄触发 HRESULT 0x800700AA 白屏。业务数据全部保存在本地 SQLite。
        start_kwargs: dict[str, object] = {
            "private_mode": True,
        }
        if icon_path is not None:
            start_kwargs["icon"] = str(icon_path)
        webview.start(**start_kwargs)
        return loaded_event.is_set()
    except Exception as exc:
        print(f"[WARN] 原生桌面窗口启动失败，自动降级为系统浏览器：{exc}")
        return False


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="流水线协同原生桌面启动器")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="静默运行后台引擎，不弹出桌面窗口或浏览器",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="无头静默模式（同 --no-browser，供自动化测试或后台服务使用）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    log_stream = _ensure_safe_stdio()
    args = parse_args(argv)
    headless = bool(args.no_browser or args.headless)
    url = f"http://{HOST}:{PORT}/"
    health_url = f"http://{HOST}:{PORT}/health"

    _set_windows_app_id()
    force_exit_after_gui = False

    try:
        # 端口已被已有实例占用：优先唤醒已有窗口，否则直接打开新原生窗口连接已有引擎
        if _is_port_listening(HOST, PORT):
            if headless:
                return
            if _focus_existing_window(WINDOW_TITLE):
                return
            if not _launch_native_window(url):
                webbrowser.open(url)
            force_exit_after_gui = True
            return

        import uvicorn
        from app.main import app

        print("=" * 60)
        print("  流水线协同 v1.0.0（正式第一版）")
        print("=" * 60)
        print(f"  访问地址 : {url}")
        print(f"  数据目录 : {DATA_DIR}")
        print(f"  数据账本 : {DB_PATH}")
        print(f"  安全令牌 : {SECURITY_FILE_PATH}")
        print("=" * 60)

        config = uvicorn.Config(
            app,
            host=HOST,
            port=PORT,
            log_config=None,
            access_log=False,
        )
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        server_thread = threading.Thread(
            target=server.run,
            name="uvicorn-local-engine",
            daemon=True,
        )
        server_thread.start()

        ready = _wait_for_health(health_url, max_wait_sec=15.0)
        if not ready:
            print("[ERROR] 本地引擎启动超时，请检查端口 12450 是否被其他程序占用。")
            server.should_exit = True
            server_thread.join(timeout=3.0)
            return

        if headless:
            try:
                while server_thread.is_alive():
                    server_thread.join(timeout=0.5)
            except KeyboardInterrupt:
                server.should_exit = True
                server_thread.join(timeout=3.0)
            return

        # 优先启动无黑框原生桌面窗口；若内核初始化失败自动降级至默认浏览器
        opened_native = _launch_native_window(url)
        if not opened_native:
            webbrowser.open(url)
            try:
                while server_thread.is_alive():
                    server_thread.join(timeout=0.5)
            except KeyboardInterrupt:
                pass

        # 窗口关闭后优雅停止后台服务并释放防休眠锁
        try:
            if hasattr(app.state, "power_guard"):
                app.state.power_guard.release_all()
        except Exception:
            pass
        server.should_exit = True
        server_thread.join(timeout=3.0)
        force_exit_after_gui = True
    finally:
        if log_stream is not None:
            try:
                log_stream.flush()
                log_stream.close()
            except Exception:
                pass
        # 防止 pythonnet/CLR 后台线程在窗口关闭后滞留进程占用 12450 端口
        if force_exit_after_gui:
            os._exit(0)


if __name__ == "__main__":
    main()
