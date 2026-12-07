"""底层异常与 HTTP 状态码 -> 普通用户大白话中文提示翻译器。"""

from __future__ import annotations

import asyncio
import httpx


def translate_http_error(status_code: int, body_text: str = "") -> str:
    """将 HTTP 状态码和响应体翻译为大白话中文提示。"""
    lower = (body_text or "").lower()

    if status_code == 402 or "insufficient_quota" in lower or "insufficient balance" in lower or "balance" in lower and ("not enough" in lower or "insufficient" in lower or "欠费" in lower or "余额" in lower):
        return "官方账户余额不足，请前往对应大模型官网充值后再试"

    if status_code in (401, 403):
        return "密钥无效或权限不足，请检查 API Key 是否复制完整（注意前后不要有多余空格）"

    if status_code == 404:
        return "接口地址或模型名称填写有误，请核对官方 Base URL 和模型代号"

    if status_code == 429:
        return "触发官方频率限制（请求太快或并发超限），请稍等几秒再试"

    if 500 <= status_code <= 599:
        return f"目标服务暂时异常（HTTP {status_code}），请稍后重试或检查目标程序状态"

    return f"请求未通过（HTTP {status_code}），请检查接口地址与参数配置"


def translate_exception(exc: BaseException, *, status_code: int | None = None, body_text: str = "") -> str:
    """将常见网络/系统/HTTP 异常翻译为大白话中文提示。"""
    if status_code is not None:
        return translate_http_error(status_code, body_text)

    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code if exc.response is not None else 0
        text = ""
        try:
            text = exc.response.text if exc.response is not None else ""
        except Exception:
            text = ""
        return translate_http_error(code, text)

    if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError)):
        return "连接超时，目标工具响应过慢或处于卡死状态（可在设置中调大超时秒数）"

    if isinstance(exc, httpx.ConnectError):
        return "无法连接到目标服务，请检查网络连接或确认本机对应软件已经启动"

    if isinstance(exc, (FileNotFoundError, PermissionError)):
        return "找不到指定的本地程序文件或无运行权限，请重新点击浏览选择有效程序"

    if isinstance(exc, ValueError):
        return str(exc) or "参数填写格式有误，请检查后重试"

    raw = str(exc or "").strip()
    lower = raw.lower()
    if "insufficient_quota" in lower or "balance" in lower:
        return "官方账户余额不足，请前往对应大模型官网充值后再试"
    if "timed out" in lower or "timeout" in lower:
        return "连接超时，目标工具响应过慢或处于卡死状态（可在设置中调大超时秒数）"
    if "connection refused" in lower or "connect" in lower:
        return "无法连接到目标服务，请检查网络连接或确认本机对应软件已经启动"

    return f"连接测试未通过：{raw[:160] if raw else exc.__class__.__name__}"
