"""一键启动脚本：无黑框原生桌面窗口（pywebview）+ 系统托盘后台挂活 + 单实例唤回 + 固定任务栏支持。"""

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
from typing import Any, Callable, TextIO

from app.config import APP_VERSION, BASE_DIR, DATA_DIR, DB_PATH, HOST, PORT, SECURITY_FILE_PATH

WINDOW_TITLE = "mobirail"
APP_USER_MODEL_ID = "MobiRail.Desktop.App"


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


def _request_existing_instance_show(host: str, port: int) -> bool:
    """向已在后台托盘挂活的单实例发送唤回主窗口信号（绕过系统代理）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        f"http://{host}:{port}/internal/show-window",
        data=b"{}",
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with opener.open(req, timeout=2.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def _focus_existing_window(title: str, *, include_hidden: bool = True) -> bool:
    """将已有同名桌面窗口还原并置前唤醒（兼容最小化或隐藏至托盘的窗口）。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if hwnd and (include_hidden or user32.IsWindowVisible(hwnd)):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
    except Exception:
        pass
    return False


def _set_windows_app_id() -> None:
    """设置显式 Windows AppUserModelID，使任务栏固定图标与主窗口 100% 稳定合一。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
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


class _NativeTrayController:
    """零第三方依赖的原生 Windows 系统托盘控制器（复用 pywebview 自带 WinForms NotifyIcon）。"""

    def __init__(
        self,
        *,
        icon_path: Path | None,
        url: str,
        on_show: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self.icon_path = icon_path
        self.url = url
        self.on_show = on_show
        self.on_quit = on_quit
        self._notify_icon: Any = None
        self._app_context: Any = None
        self._thread: threading.Thread | None = None
        self._balloon_shown = False

    def start(self) -> None:
        if sys.platform != "win32":
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run_tray_loop, name="dsh-native-tray", daemon=True)
        self._thread.start()

    def _run_tray_loop(self) -> None:
        try:
            import clr  # type: ignore

            clr.AddReference("System.Windows.Forms")
            clr.AddReference("System.Drawing")
            import System.Drawing as Drawing  # type: ignore
            import System.Windows.Forms as WinForms  # type: ignore

            icon_obj = None
            if self.icon_path and self.icon_path.exists():
                try:
                    icon_obj = Drawing.Icon(str(self.icon_path))
                except Exception:
                    icon_obj = None
            if icon_obj is None:
                icon_obj = Drawing.SystemIcons.Application

            tray = WinForms.NotifyIcon()
            tray.Icon = icon_obj
            tray.Text = f"mobirail v{APP_VERSION}（后台挂活中）"
            tray.Visible = True

            menu = WinForms.ContextMenuStrip()

            item_show = WinForms.ToolStripMenuItem("打开主界面")
            item_show.Click += lambda _s, _e: self.on_show()
            menu.Items.Add(item_show)

            item_web = WinForms.ToolStripMenuItem("在浏览器中打开")
            item_web.Click += lambda _s, _e: webbrowser.open(self.url)
            menu.Items.Add(item_web)

            menu.Items.Add(WinForms.ToolStripSeparator())

            item_quit = WinForms.ToolStripMenuItem("彻底退出程序")
            item_quit.Click += lambda _s, _e: self.on_quit()
            menu.Items.Add(item_quit)

            tray.ContextMenuStrip = menu
            tray.DoubleClick += lambda _s, _e: self.on_show()

            def _on_mouse_up(_sender: Any, evt: Any) -> None:
                try:
                    if evt.Button == WinForms.MouseButtons.Left:
                        self.on_show()
                except Exception:
                    pass

            tray.MouseUp += _on_mouse_up

            self._notify_icon = tray
            self._app_context = WinForms.ApplicationContext()
            WinForms.Application.Run(self._app_context)
        except Exception as exc:
            print(f"[WARN] 原生系统托盘初始化跳过：{exc}")

    def show_hidden_tip(self) -> None:
        """首次点击关闭按钮转入后台时，弹出一次性轻提示告知用户仍在托盘挂活。"""
        if self._balloon_shown or self._notify_icon is None:
            return
        self._balloon_shown = True
        try:
            self._notify_icon.BalloonTipTitle = "mobirail · 后台挂活中"
            self._notify_icon.BalloonTipText = (
                "点击关闭已自动隐藏到系统托盘（手机遥控与任务引擎持续在线）。\n"
                "单击/双击托盘图标或点击任务栏图标可随时打开，右键托盘可彻底退出。"
            )
            self._notify_icon.ShowBalloonTip(3500)
        except Exception:
            pass

    def stop(self) -> None:
        try:
            if self._notify_icon is not None:
                self._notify_icon.Visible = False
                self._notify_icon.Dispose()
                self._notify_icon = None
        except Exception:
            pass
        try:
            if self._app_context is not None:
                self._app_context.ExitThread()
                self._app_context = None
        except Exception:
            pass


def _launch_native_window(url: str, *, app_ref: Any = None) -> bool:
    """
    启动原生 Windows WebView2 桌面窗口：
    - 点击右上角关闭（×）默认拦截并隐藏至系统托盘挂活（不退出后台引擎与 ntfy 监听）；
    - 双击/单击托盘图标或再次点击任务栏固定图标即时唤回；
    - 仅右键托盘「彻底退出程序」或调用 /api/system/quit 时才真正退出。
    """
    try:
        import webview

        icon_path = _resolve_window_icon()
        loaded_event = threading.Event()
        allow_real_exit = threading.Event()

        window = webview.create_window(
            WINDOW_TITLE,
            url,
            width=1380,
            height=880,
            min_size=(1100, 720),
            background_color="#F4F6FA",
            text_select=True,
        )

        tray_holder: dict[str, _NativeTrayController | None] = {"tray": None}

        def _show_window() -> None:
            if window is None:
                return
            try:
                window.show()
            except Exception:
                pass
            try:
                window.restore()
            except Exception:
                pass
            _focus_existing_window(WINDOW_TITLE, include_hidden=True)

        def _quit_app() -> None:
            allow_real_exit.set()
            tray = tray_holder.get("tray")
            if tray is not None:
                tray.stop()
            if window is not None:
                try:
                    window.destroy()
                except Exception:
                    pass

        tray = _NativeTrayController(
            icon_path=icon_path,
            url=url,
            on_show=_show_window,
            on_quit=_quit_app,
        )
        tray_holder["tray"] = tray

        if app_ref is not None and hasattr(app_ref, "state"):
            app_ref.state.show_window_cb = _show_window
            app_ref.state.quit_app_cb = _quit_app

        def _on_loaded() -> None:
            loaded_event.set()
            tray.start()
            print(f"[INFO] 桌面窗口已成功加载页面：{url}")

        def _on_closing() -> bool:
            # 点一次关闭不直接彻底退出：隐藏窗口转入系统托盘后台挂活
            if not allow_real_exit.is_set():
                try:
                    if window is not None:
                        window.hide()
                except Exception:
                    pass
                tray.show_hidden_tip()
                print("[INFO] 主窗口已隐藏至系统托盘，后台引擎与手机远程监听继续挂活。")
                return False
            tray.stop()
            return True

        if window is not None:
            window.events.loaded += _on_loaded
            window.events.closing += _on_closing

            def _load_watchdog() -> None:
                if not loaded_event.wait(timeout=12.0):
                    print("[WARN] WebView2 渲染超时，自动降级至默认浏览器打开。")
                    webbrowser.open(url)
                    allow_real_exit.set()
                    try:
                        window.destroy()
                    except Exception:
                        pass

            threading.Thread(target=_load_watchdog, daemon=True).start()

        start_kwargs: dict[str, object] = {
            "private_mode": True,
        }
        if icon_path is not None:
            start_kwargs["icon"] = str(icon_path)
        webview.start(**start_kwargs)
        tray.stop()
        return loaded_event.is_set()
    except Exception as exc:
        print(f"[WARN] 原生桌面窗口启动失败，自动降级为系统浏览器：{exc}")
        return False


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="mobirail 原生桌面启动器")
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
        # 单实例唤回：端口已在监听说明后台托盘挂活中 -> 直接唤回已隐藏的主窗口，不双开进程
        if _is_port_listening(HOST, PORT):
            if headless:
                return
            if _request_existing_instance_show(HOST, PORT):
                return
            if _focus_existing_window(WINDOW_TITLE, include_hidden=True):
                return
            if not _launch_native_window(url):
                webbrowser.open(url)
            force_exit_after_gui = True
            return

        import uvicorn
        from app.main import app

        print("=" * 60)
        print(f"  mobirail v{APP_VERSION}")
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

        # 启动带系统托盘挂活能力的原生桌面窗口；若内核失败自动降级浏览器并保持后台运行
        opened_native = _launch_native_window(url, app_ref=app)
        if not opened_native:
            webbrowser.open(url)
            try:
                while server_thread.is_alive():
                    server_thread.join(timeout=0.5)
            except KeyboardInterrupt:
                pass

        # 仅当用户选择「彻底退出程序」后才停止后台服务并释放防休眠锁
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
        if force_exit_after_gui:
            os._exit(0)


if __name__ == "__main__":
    main()
