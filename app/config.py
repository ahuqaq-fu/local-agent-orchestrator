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

# 全局单一版本真相源（Single Source of Truth）；打包脚本与前后端均动态读取此常量
APP_VERSION: str = "1.0.1"

HOST: str = "127.0.0.1"
PORT: int = 12450
KEYRING_SERVICE_NAME: str = "LocalAgentOrchestrator"

VALID_ADAPTER_TYPES: tuple[str, ...] = ("official_api", "local_http", "cli_mcp", "web_playwright")
VALID_CAPABILITIES: tuple[str, ...] = (
    "text",
    "reasoning",
    "coding",
    "vision",
    "desktop",
    "reporting",
    "routing",
)
VALID_STATUSES: tuple[str, ...] = ("idle", "busy", "cooldown", "disabled")

CAPABILITY_LABELS: dict[str, str] = {
    "text": "写文字",
    "reasoning": "想方案",
    "coding": "写代码",
    "vision": "看图片",
    "desktop": "控电脑",
    "reporting": "发汇报",
    "routing": "流转校验",
}

# 内置默认执行工具池（自动写入初始化工具箱，供拖拽与下拉选用）
BUILTIN_TOOL_POOL: list[dict[str, Any]] = [
    {
        "agent_id": "builtin_antigravity",
        "display_name": "Antigravity",
        "adapter_type": "cli_mcp",
        "endpoint_config": {
            "command_path": "agy",
            "args": ["--output-format", "text", "-p", "{prompt}"],
            "timeout_sec": 300,
        },
        "capabilities": ["text", "reasoning", "coding", "desktop"],
    },
    {
        "agent_id": "builtin_web_gemini",
        "display_name": "网页端 - Gemini",
        "adapter_type": "web_playwright",
        "endpoint_config": {
            "provider": "gemini",
            "base_url": "https://gemini.google.com/app",
            "timeout_sec": 150,
        },
        "capabilities": ["text", "reasoning", "coding", "vision"],
    },
    {
        "agent_id": "builtin_web_deepseek",
        "display_name": "网页端 - DeepSeek",
        "adapter_type": "web_playwright",
        "endpoint_config": {
            "provider": "deepseek",
            "base_url": "https://chat.deepseek.com/",
            "timeout_sec": 150,
        },
        "capabilities": ["text", "reasoning", "coding"],
    },
    {
        "agent_id": "builtin_web_claude",
        "display_name": "网页端 - Claude",
        "adapter_type": "web_playwright",
        "endpoint_config": {
            "provider": "claude",
            "base_url": "https://claude.ai/new",
            "timeout_sec": 150,
        },
        "capabilities": ["text", "reasoning", "coding", "vision"],
    },
    {
        "agent_id": "builtin_web_chatgpt",
        "display_name": "网页端 - ChatGPT",
        "adapter_type": "web_playwright",
        "endpoint_config": {
            "provider": "chatgpt",
            "base_url": "https://chatgpt.com/",
            "timeout_sec": 150,
        },
        "capabilities": ["text", "reasoning", "coding", "vision"],
    },
    {
        "agent_id": "builtin_web_kimi",
        "display_name": "网页端 - Kimi",
        "adapter_type": "web_playwright",
        "endpoint_config": {
            "provider": "kimi",
            "base_url": "https://kimi.moonshot.cn/",
            "timeout_sec": 150,
        },
        "capabilities": ["text", "reasoning", "reporting"],
    },
]

PRESET_CATEGORIES: list[dict[str, str]] = [
    {"id": "global", "label": "海外主流"},
    {"id": "china", "label": "国内主流"},
    {"id": "aggregator", "label": "聚合网关"},
    {"id": "local", "label": "本机引擎"},
]

VENDOR_PRESETS: list[dict[str, Any]] = [
    # ---- 海外主流 (global) ----
    {
        "id": "google_gemini",
        "category": "global",
        "badge": "GM",
        "name": "Google Gemini 官方",
        "display_name_default": "Gemini 全能专家",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "model_name": "gemini-2.5-pro",
        "default_capabilities": ["text", "reasoning", "coding", "vision"],
        "key_guide": "前往 aistudio.google.com 点击「Get API key」获取密钥。注意：Google AI Pro 会员订阅不含此 Key，如需免密钥直接使用 Gemini Pro 账号额度，请切到「本机与专属工具」一键接入 Google Gemini CLI。",
    },
    {
        "id": "openai_official",
        "category": "global",
        "badge": "OA",
        "name": "OpenAI 官方",
        "display_name_default": "OpenAI GPT-4o 助手",
        "base_url": "https://api.openai.com/v1",
        "model_name": "gpt-4o",
        "default_capabilities": ["text", "reasoning", "coding", "vision"],
        "key_guide": "前往 platform.openai.com 在「API keys」页面创建官方密钥",
    },
    {
        "id": "anthropic_claude",
        "category": "global",
        "badge": "CL",
        "name": "Anthropic Claude（兼容中转）",
        "display_name_default": "Claude 深度写作与代码",
        "base_url": "https://api.anthropic.com/v1",
        "model_name": "claude-sonnet-4-20250514",
        "default_capabilities": ["text", "reasoning", "coding", "vision"],
        "key_guide": "前往 console.anthropic.com 获取密钥，或将接口地址替换为你的 OpenAI 兼容合规中转地址（也支持在「本机与专属工具」免密钥接入 Claude Code CLI）",
    },
    {
        "id": "xai_grok",
        "category": "global",
        "badge": "XK",
        "name": "xAI (Grok)",
        "display_name_default": "Grok 助手",
        "base_url": "https://api.x.ai/v1",
        "model_name": "grok-3-mini",
        "default_capabilities": ["text", "reasoning", "coding"],
        "key_guide": "前往 console.x.ai 登录后在「API Keys」页面创建密钥",
    },
    {
        "id": "mistral_ai",
        "category": "global",
        "badge": "MS",
        "name": "Mistral AI",
        "display_name_default": "Mistral 助手",
        "base_url": "https://api.mistral.ai/v1",
        "model_name": "mistral-large-latest",
        "default_capabilities": ["text", "reasoning", "coding"],
        "key_guide": "前往 console.mistral.ai 在「API Keys」页面生成官方密钥",
    },
    {
        "id": "groq",
        "category": "global",
        "badge": "GQ",
        "name": "Groq 极速推理",
        "display_name_default": "Groq 极速模型",
        "base_url": "https://api.groq.com/openai/v1",
        "model_name": "llama-3.3-70b-versatile",
        "default_capabilities": ["text", "reasoning", "coding"],
        "key_guide": "前往 console.groq.com 免费注册并在「API Keys」页面创建密钥",
    },
    {
        "id": "perplexity",
        "category": "global",
        "badge": "PX",
        "name": "Perplexity 联网搜索",
        "display_name_default": "Perplexity 联网研究",
        "base_url": "https://api.perplexity.ai",
        "model_name": "sonar-pro",
        "default_capabilities": ["text", "reasoning"],
        "key_guide": "前往 perplexity.ai/settings/api 开通并生成官方 API Key",
    },
    {
        "id": "together_ai",
        "category": "global",
        "badge": "TG",
        "name": "Together AI",
        "display_name_default": "Together 开源模型",
        "base_url": "https://api.together.xyz/v1",
        "model_name": "meta-llama/Llama-3.3-70B-Instruct-Turbo",
        "default_capabilities": ["text", "reasoning", "coding"],
        "key_guide": "前往 api.together.xyz 登录后在「Settings -> API Keys」获取密钥",
    },
    # ---- 国内主流 (china) ----
    {
        "id": "deepseek",
        "category": "china",
        "badge": "DS",
        "name": "DeepSeek 官方接口",
        "display_name_default": "DeepSeek 推理助手",
        "base_url": "https://api.deepseek.com/v1",
        "model_name": "deepseek-chat",
        "default_capabilities": ["text", "reasoning", "coding"],
        "key_guide": "前往 platform.deepseek.com 登录后在「API Keys」页面创建密钥",
    },
    {
        "id": "qwen_bailian",
        "category": "china",
        "badge": "QW",
        "name": "阿里通义千问（百炼）",
        "display_name_default": "通义千问助手",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model_name": "qwen-plus",
        "default_capabilities": ["text", "reasoning", "coding"],
        "key_guide": "前往阿里云百炼控制台右上角「API-KEY」管理页面创建密钥",
    },
    {
        "id": "doubao_ark",
        "category": "china",
        "badge": "DB",
        "name": "字节豆包（火山方舟）",
        "display_name_default": "豆包全能助手",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model_name": "doubao-seed-1-6-250615",
        "default_capabilities": ["text", "reasoning", "vision"],
        "key_guide": "前往火山方舟控制台开通模型服务并创建 API Key（模型名可替换为你的接入点 ID）",
    },
    {
        "id": "moonshot_kimi",
        "category": "china",
        "badge": "KM",
        "name": "月之暗面 Kimi",
        "display_name_default": "Kimi 长文本助手",
        "base_url": "https://api.moonshot.cn/v1",
        "model_name": "moonshot-v1-8k",
        "default_capabilities": ["text", "reasoning", "coding"],
        "key_guide": "前往 platform.moonshot.cn 在「API Key 管理」页面创建密钥",
    },
    {
        "id": "zhipu_glm",
        "category": "china",
        "badge": "ZP",
        "name": "智谱 GLM",
        "display_name_default": "智谱 GLM 助手",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model_name": "glm-4-plus",
        "default_capabilities": ["text", "reasoning", "coding", "vision"],
        "key_guide": "前往 open.bigmodel.cn 登录后在「API 密钥」页面创建密钥",
    },
    {
        "id": "minimax",
        "category": "china",
        "badge": "MM",
        "name": "MiniMax",
        "display_name_default": "MiniMax 助手",
        "base_url": "https://api.minimax.chat/v1",
        "model_name": "MiniMax-Text-01",
        "default_capabilities": ["text", "reasoning"],
        "key_guide": "前往 platform.minimaxi.com 在「账户管理 -> 接口密钥」创建密钥",
    },
    {
        "id": "tencent_hunyuan",
        "category": "china",
        "badge": "HY",
        "name": "腾讯混元",
        "display_name_default": "腾讯混元助手",
        "base_url": "https://api.hunyuan.cloud.tencent.com/v1",
        "model_name": "hunyuan-turbo",
        "default_capabilities": ["text", "reasoning"],
        "key_guide": "前往腾讯云混元大模型控制台开通 OpenAI 兼容接口并创建 API Key",
    },
    {
        "id": "baidu_qianfan",
        "category": "china",
        "badge": "QF",
        "name": "百度千帆（文心）",
        "display_name_default": "百度千帆助手",
        "base_url": "https://qianfan.baidubce.com/v2",
        "model_name": "ernie-4.5-8k-preview",
        "default_capabilities": ["text", "reasoning"],
        "key_guide": "前往百度智能云千帆控制台在「API Key」页面创建安全认证密钥",
    },
    # ---- 聚合网关 (aggregator) ----
    {
        "id": "openrouter",
        "category": "aggregator",
        "badge": "OR",
        "name": "OpenRouter 全球聚合",
        "display_name_default": "OpenRouter 多模型路由",
        "base_url": "https://openrouter.ai/api/v1",
        "model_name": "google/gemini-2.5-pro",
        "default_capabilities": ["text", "reasoning", "coding", "vision"],
        "key_guide": "前往 openrouter.ai 在「Keys」页面生成单一密钥，点击「自动获取模型列表」即可一键勾选全球任意模型",
    },
    {
        "id": "siliconflow",
        "category": "aggregator",
        "badge": "SF",
        "name": "SiliconFlow 硅基流动",
        "display_name_default": "硅基流动模型",
        "base_url": "https://api.siliconflow.cn/v1",
        "model_name": "deepseek-ai/DeepSeek-V3",
        "default_capabilities": ["text", "reasoning", "coding"],
        "key_guide": "前往 cloud.siliconflow.cn 登录后在「API 密钥」页面创建密钥，国内直连无需代理",
    },
    {
        "id": "one_api_gateway",
        "category": "aggregator",
        "badge": "1A",
        "name": "One-API / New-API 网关",
        "display_name_default": "自建聚合网关",
        "base_url": "",
        "model_name": "",
        "default_capabilities": ["text", "reasoning", "coding"],
        "key_guide": "填写你的自建或团队 One-API / New-API 地址（通常以 /v1 结尾）与令牌，点击「自动获取模型列表」即可批量勾选",
    },
    {
        "id": "custom_openai",
        "category": "aggregator",
        "badge": "++",
        "name": "自定义 OpenAI 兼容接口",
        "display_name_default": "自定义云端模型",
        "base_url": "",
        "model_name": "",
        "default_capabilities": ["text"],
        "key_guide": "支持任意遵循标准 OpenAI 协议的官方或自建接口，请填写接口地址与密钥",
    },
    # ---- 本机引擎 (local) ----
    {
        "id": "ollama_local",
        "category": "local",
        "badge": "OL",
        "name": "Ollama 本地免费模型",
        "display_name_default": "Ollama 本地模型",
        "base_url": "http://127.0.0.1:11434/v1",
        "model_name": "llama3",
        "default_capabilities": ["text", "reasoning", "coding"],
        "requires_api_key": False,
        "key_guide": "本机运行 Ollama 后零费用离线调用（API 密钥留空即可；建议直接切到「本机与专属工具」自动扫出全部已下载模型）",
    },
    {
        "id": "lmstudio_local",
        "category": "local",
        "badge": "LM",
        "name": "LM Studio 本地引擎",
        "display_name_default": "LM Studio 本地模型",
        "base_url": "http://127.0.0.1:1234/v1",
        "model_name": "local-model",
        "default_capabilities": ["text", "reasoning", "coding"],
        "requires_api_key": False,
        "key_guide": "在 LM Studio 中开启 Local Server（默认 1234 端口）后即可免密离线调用",
    },
]
