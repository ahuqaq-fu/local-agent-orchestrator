@echo off
chcp 65001 >nul
setlocal
title mobirail 环境与运行一键体检

set "SCRIPT_DIR=%~dp0"
set "OUT_DIR=%SCRIPT_DIR%reports"
if not exist "%OUT_DIR%" mkdir "%OUT_DIR%"

echo ================================================================
echo   mobirail 环境与运行一键体检工具（只读、全自动脱敏）
echo ================================================================
echo.

where python >nul 2>nul
if %errorlevel%==0 (
    set "PY_CMD=python"
) else (
    where py >nul 2>nul
    if %errorlevel%==0 (
        set "PY_CMD=py -3"
    ) else (
        echo [错误] 本机未检测到 Python 3，请先安装 Python 3.9+ 后再运行。
        echo.
        pause
        exit /b 1
    )
)

%PY_CMD% "%SCRIPT_DIR%collect_diagnostics.py" --out-dir "%OUT_DIR%" --zip
set "EXIT_CODE=%errorlevel%"

echo.
if exist "%OUT_DIR%" (
    echo 正在为你打开体检报告目录：%OUT_DIR%
    explorer "%OUT_DIR%"
)

echo.
echo 按任意键关闭窗口...
pause >nul
exit /b %EXIT_CODE%
