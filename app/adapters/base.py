"""适配器基类与公共工具（统一超时、输出去噪、连通性测试与任务执行结果模型）。"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

_ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def clean_output(text: str | bytes | None, max_len: int | None = 300) -> str:
    """剔除 ANSI 终端颜色转义符、控制字符及首尾多余空白。"""
    if text is None:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    cleaned = _ANSI_ESCAPE_RE.sub("", str(text))
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n").strip()
    if max_len is not None and len(cleaned) > max_len:
        return cleaned[:max_len] + "…"
    return cleaned


@dataclass(slots=True)
class TestResult:
    ok: bool
    latency_ms: int
    message: str
    raw_preview: str = ""


@dataclass(slots=True)
class ExecuteResult:
    """单次任务步骤执行结果。"""

    ok: bool
    output: str
    latency_ms: int
    error_message: str = ""
    status_code: int | None = None
    retryable: bool = False
    is_rate_limit: bool = False
    is_timeout: bool = False
    is_plain_text_tool: bool = False


class BaseAdapter(ABC):
    """合规能力插座基类。"""

    adapter_type: str = ""

    def __init__(self, endpoint_config: dict[str, Any], *, api_key: str | None = None) -> None:
        self.endpoint_config: dict[str, Any] = endpoint_config or {}
        self.api_key: str = (api_key or "").strip()
        raw_timeout = self.endpoint_config.get("timeout_sec", 60)
        try:
            self.timeout_sec: float = float(max(3, min(600, int(raw_timeout))))
        except (TypeError, ValueError):
            self.timeout_sec = 60.0

    @abstractmethod
    async def test_connection(self) -> TestResult:
        """执行单点连通性测试并返回统一结构。"""

    @abstractmethod
    async def execute(self, system_prompt: str, user_prompt: str) -> ExecuteResult:
        """执行一次编排步骤并返回纯净文本输出或可诊断错误。"""
