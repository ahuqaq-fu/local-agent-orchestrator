"""Windows 免环境原生桌面版一键打包脚本（严格使用 PyInstaller --onedir + --noconsole 防误报、无黑框）。"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DIST_APP_DIR = PROJECT_ROOT / "dist" / "LocalAgentOrchestrator"
BUILD_WORK_DIR = PROJECT_ROOT / "build" / "pyinstaller_work"
SPEC_DIR = PROJECT_ROOT / "build"

REQUIRED_BUNDLE_FILES = (
    "LocalAgentOrchestrator.exe",
    "assets/app_icon.ico",
    "frontend/index.html",
    "frontend/style.css",
    "frontend/copy_mapping.js",
    "frontend/flip_animator.js",
    "frontend/app.js",
    "frontend/app_icon.png",
    "skills_builtin/00_dsh_coordinator.md",
    "skills_builtin/01_requirement_analyst.md",
    "skills_builtin/02_worker.md",
    "skills_builtin/03_copy_editor.md",
    "skills_builtin/04_reviewer_pro.md",
    "skills_builtin/01_planner.md",
    "skills_builtin/02_executor.md",
    "skills_builtin/03_reviewer.md",
)


def ensure_pyinstaller() -> None:
    try:
        import PyInstaller  # noqa: F401
        print("[OK] 已检测到 PyInstaller")
    except ImportError:
        print("[INFO] 正在自动安装 PyInstaller...")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade", "pyinstaller"],
            check=True,
        )


def build_onedir() -> Path:
    ensure_pyinstaller()

    if DIST_APP_DIR.exists():
        shutil.rmtree(DIST_APP_DIR, ignore_errors=True)
    if BUILD_WORK_DIR.exists():
        shutil.rmtree(BUILD_WORK_DIR, ignore_errors=True)

    sep = ";" if sys.platform == "win32" else ":"
    frontend_arg = f"{PROJECT_ROOT / 'frontend'}{sep}frontend"
    skills_arg = f"{PROJECT_ROOT / 'skills_builtin'}{sep}skills_builtin"
    assets_dir = PROJECT_ROOT / "assets"
    assets_arg = f"{assets_dir}{sep}assets"

    icon_file = PROJECT_ROOT / "assets" / "app_icon.ico"
    if not icon_file.exists():
        icon_file = PROJECT_ROOT / "build" / "app.ico"

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",  # 严禁 --onefile，彻底规避单文件自解压导致的 Windows Defender 误报
        "--windowed",
        "--noconsole",  # 彻底关闭黑色命令行窗口，使用原生桌面 GUI 窗口运行
        "--name",
        "LocalAgentOrchestrator",
        *(["--icon", str(icon_file)] if icon_file.exists() else []),
        "--distpath",
        str(PROJECT_ROOT / "dist"),
        "--workpath",
        str(BUILD_WORK_DIR),
        "--specpath",
        str(SPEC_DIR),
        "--add-data",
        frontend_arg,
        "--add-data",
        skills_arg,
        *(["--add-data", assets_arg] if assets_dir.exists() else []),
        "--hidden-import",
        "uvicorn.logging",
        "--hidden-import",
        "uvicorn.loops.auto",
        "--hidden-import",
        "uvicorn.protocols.http.auto",
        "--hidden-import",
        "uvicorn.protocols.websockets.auto",
        "--hidden-import",
        "uvicorn.lifespan.on",
        "--hidden-import",
        "keyring.backends.Windows",
        "--hidden-import",
        "qrcode.image.svg",
        "--hidden-import",
        "clr",
        "--hidden-import",
        "webview",
        "--collect-all",
        "webview",
        "--collect-all",
        "pythonnet",
        "--collect-all",
        "clr_loader",
        "--collect-submodules",
        "app",
        str(PROJECT_ROOT / "run.py"),
    ]

    print("[INFO] 开始执行 PyInstaller --onedir --noconsole 原生桌面版打包...")
    subprocess.run(cmd, cwd=str(PROJECT_ROOT), check=True)

    # PyInstaller 6+ 默认将附加数据放在 _internal 下；同时在根目录确保静态资源可读
    internal_dir = DIST_APP_DIR / "_internal"
    for folder_name in ("frontend", "skills_builtin", "assets"):
        root_copy = DIST_APP_DIR / folder_name
        internal_copy = internal_dir / folder_name
        if not root_copy.exists() and internal_copy.exists():
            shutil.copytree(internal_copy, root_copy)

    verify_bundle(DIST_APP_DIR)
    print(f"[DONE] 独立运行目录打包完成：{DIST_APP_DIR}")
    return DIST_APP_DIR


def verify_bundle(bundle_dir: Path) -> None:
    missing: list[str] = []
    for rel in REQUIRED_BUNDLE_FILES:
        p = bundle_dir / rel
        if not p.exists():
            missing.append(rel)
    if missing:
        raise FileNotFoundError(f"打包产物完整性校验失败，缺少文件：{missing}")
    print(f"[OK] 打包产物完整性校验通过（共校验 {len(REQUIRED_BUNDLE_FILES)} 项核心文件）")


if __name__ == "__main__":
    build_onedir()
