"""全局路径与配置管理（兼容 Windows 中文/空格路径与 PyInstaller 打包）。"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any


def get_base_dir() -> Path:
    """识别源码运行或 PyInstaller 冻结运行时的根目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_frontend_dir(base_dir: Path | None = None) -> Path:
    """定位前端静态目录，兼容 PyInstaller 单文件打包的 _MEIPASS。"""
    root = base_dir or get_base_dir()
    direct = root / "frontend"
    if direct.exists():
        return direct
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass).resolve() / "frontend"
        if bundled.exists():
            return bundled
    return direct


def get_skills_builtin_dir(base_dir: Path | None = None) -> Path:
    """定位内置岗位说明书目录（skills_builtin/），兼容 PyInstaller 打包。"""
    root = base_dir or get_base_dir()
    direct = root / "skills_builtin"
    if direct.exists():
        return direct
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass).resolve() / "skills_builtin"
        if bundled.exists():
            return bundled
    return direct


def _is_dir_writable(target_dir: Path) -> bool:
    """探测目标目录是否可创建并写入文件（兼容 C:\\Program Files 只读安装目录检测）。"""
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        probe = target_dir / ".lao_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def get_user_local_data_dir(localappdata: Path | str | None = None) -> Path:
    """获取当前 Windows 用户的可写应用数据目录（%LOCALAPPDATA%/LocalAgentOrchestrator/data）。"""
    base = (
        Path(localappdata)
        if localappdata is not None
        else Path(os.environ.get("LOCALAPPDATA") or Path.home())
    )
    target = (base / "LocalAgentOrchestrator" / "data").resolve()
    target.mkdir(parents=True, exist_ok=True)
    return target


def resolve_data_dir(
    override: Path | str | None = None,
    *,
    base_dir: Path | None = None,
    is_frozen: bool | None = None,
    localappdata: Path | str | None = None,
) -> Path:
    """
    解析运行时可写数据目录（支持中文与空格路径）：
    1. 显式传入 override 或设置 LAO_DATA_DIR 时优先使用；
    2. 正式打包版（sys.frozen=True）或安装目录只读（如 C:\\Program Files）时，
       自动切换至 %LOCALAPPDATA%\\LocalAgentOrchestrator\\data，彻底避免权限报错；
    3. 源码开发运行时使用项目根目录下的 data/。
    """
    if override is not None:
        target = Path(override).resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target
    if os.environ.get("LAO_DATA_DIR"):
        target = Path(os.environ["LAO_DATA_DIR"]).resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target

    frozen = getattr(sys, "frozen", False) if is_frozen is None else bool(is_frozen)
    root = Path(base_dir).resolve() if base_dir is not None else get_base_dir()
    candidate = root / "data"

    if frozen:
        return get_user_local_data_dir(localappdata=localappdata)

    if _is_dir_writable(candidate):
        return candidate
    return get_user_local_data_dir(localappdata=localappdata)


BASE_DIR: Path = get_base_dir()
DATA_DIR: Path = resolve_data_dir()
DB_PATH: Path = DATA_DIR / "pipeline.db"
SECURITY_FILE_PATH: Path = DATA_DIR / ".dsh_security.json"
FALLBACK_VAULT_PATH: Path = DATA_DIR / ".vault_fallback.json"
FRONTEND_DIR: Path = get_frontend_dir(BASE_DIR)
SKILLS_BUILTIN_DIR: Path = get_skills_builtin_dir(BASE_DIR)

HOST: str = "127.0.0.1"
PORT: int = 12450
KEYRING_SERVICE_NAME: str = "LocalAgentOrchestrator"

VALID_ADAPTER_TYPES: tuple[str, ...] = ("official_api", "local_http", "cli_mcp")
VALID_CAPABILITIES: tuple[str, ...] = ("text", "reasoning", "coding", "vision", "desktop")
VALID_STATUSES: tuple[str, ...] = ("idle", "busy", "cooldown", "disabled")

CAPABILITY_LABELS: dict[str, str] = {
    "text": "文本处理",
    "reasoning": "深度推理",
    "coding": "代码编写",
    "vision": "图像理解",
    "desktop": "桌面控制",
}

VENDOR_PRESETS: list[dict[str, Any]] = [
    {
        "id": "deepseek",
        "name": "DeepSeek 官方接口",
        "display_name_default": "DeepSeek 推理助手",
        "base_url": "https://api.deepseek.com/v1",
        "model_name": "deepseek-chat",
        "default_capabilities": ["text", "reasoning", "coding"],
        "key_guide": "前往 platform.deepseek.com 登录后在「API Keys」页面创建密钥",
    },
    {
        "id": "doubao_ark",
        "name": "火山引擎豆包（Ark）",
        "display_name_default": "豆包全能助手",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model_name": "doubao-seed-1-6-250615",
        "default_capabilities": ["text", "reasoning", "vision"],
        "key_guide": "前往火山方舟控制台开通模型服务并创建 API Key（模型名可替换为你的接入点 ID）",
    },
    {
        "id": "qwen_bailian",
        "name": "阿里云百炼（通义千问）",
        "display_name_default": "通义千问助手",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model_name": "qwen-plus",
        "default_capabilities": ["text", "reasoning", "coding"],
        "key_guide": "前往阿里云百炼控制台右上角「API-KEY」管理页面创建密钥",
    },
    {
        "id": "google_gemini",
        "name": "Google Gemini 官方",
        "display_name_default": "Gemini 全能专家",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "model_name": "gemini-2.5-pro",
        "default_capabilities": ["text", "reasoning", "coding", "vision"],
        "key_guide": "前往 aistudio.google.com 登录后点击「Get API key」创建官方免费或付费密钥",
    },
    {
        "id": "openai_official",
        "name": "OpenAI 官方",
        "display_name_default": "OpenAI GPT-4o 助手",
        "base_url": "https://api.openai.com/v1",
        "model_name": "gpt-4o",
        "default_capabilities": ["text", "reasoning", "coding", "vision"],
        "key_guide": "前往 platform.openai.com 在「API keys」页面创建官方密钥",
    },
    {
        "id": "openrouter",
        "name": "OpenRouter 全球聚合",
        "display_name_default": "OpenRouter 多模型路由",
        "base_url": "https://openrouter.ai/api/v1",
        "model_name": "google/gemini-2.5-pro",
        "default_capabilities": ["text", "reasoning", "coding", "vision"],
        "key_guide": "前往 openrouter.ai 注册后在「Keys」页面生成单一密钥，即可合规调用全球主流模型",
    },
    {
        "id": "ollama_local",
        "name": "Ollama 本地免费模型",
        "display_name_default": "Ollama 本地模型",
        "base_url": "http://127.0.0.1:11434/v1",
        "model_name": "llama3",
        "default_capabilities": ["text", "reasoning", "coding"],
        "requires_api_key": False,
        "key_guide": "本机安装并运行 Ollama 后即可零费用离线调用（API 密钥留空或填 ollama 均可）",
    },
    {
        "id": "custom_openai",
        "name": "自定义 OpenAI 兼容接口",
        "display_name_default": "自定义云端模型",
        "base_url": "",
        "model_name": "",
        "default_capabilities": ["text"],
        "key_guide": "支持任意遵循标准 OpenAI Chat Completions 协议的官方合规平台，请填写官方 Base URL 与模型代号",
    },
]
