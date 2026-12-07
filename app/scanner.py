"""本机端口探测、全自动本地工具发现（CLI / dsh / WorkBuddy / Ollama / LM Studio）与云端模型列表拉取。"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

import httpx

from app.adapters.cli_mcp import resolve_cli_executable
from app.error_translator import translate_exception, translate_http_error

KNOWN_LOCAL_PORTS: list[dict[str, Any]] = [
    {
        "port": 11434,
        "guessed_name": "Ollama 本地大模型",
        "default_capabilities": ["text", "reasoning", "coding"],
    },
    {
        "port": 8787,
        "guessed_name": "dsh 本地路由桥接服务",
        "default_capabilities": ["text", "routing", "reporting"],
    },
    {
        "port": 8790,
        "guessed_name": "dsh 本地枢纽执行服务",
        "default_capabilities": ["text", "routing", "reporting"],
    },
    {
        "port": 1234,
        "guessed_name": "LM Studio 本地引擎",
        "default_capabilities": ["text", "reasoning", "coding"],
    },
    {
        "port": 8000,
        "guessed_name": "本地 Web / API 服务 (8000)",
        "default_capabilities": ["text"],
    },
    {
        "port": 8080,
        "guessed_name": "本地 HTTP 服务 (8080)",
        "default_capabilities": ["text"],
    },
    {
        "port": 3000,
        "guessed_name": "本地应用服务 (3000)",
        "default_capabilities": ["text"],
    },
    {
        "port": 5000,
        "guessed_name": "本地推理 / 工具服务 (5000)",
        "default_capabilities": ["text"],
    },
]

# 板块 A：免 API Key 官方 CLI 扫描清单
OFFICIAL_CLI_SPECS: list[dict[str, Any]] = [
    {
        "id": "cli_gemini",
        "command": "gemini",
        "display_name": "Google Gemini CLI（免 API Key）",
        "badge": "GM",
        "description": "使用已登录的 Google / Gemini Pro 账号额度，无需 API Key",
        "args": ["--skip-trust", "-y", "-o", "text", "-p", "{prompt}"],
        "capabilities": ["text", "reasoning", "coding"],
        "timeout_sec": 120,
    },
    {
        "id": "cli_agy",
        "command": "agy",
        "display_name": "Antigravity CLI（免 API Key）",
        "badge": "AG",
        "description": "复用本机 Antigravity 登录账号与内置工具能力，无需 API Key",
        "args": ["--output-format", "text", "-p", "{prompt}"],
        "capabilities": ["text", "reasoning", "coding"],
        "timeout_sec": 120,
    },
    {
        "id": "cli_claude",
        "command": "claude",
        "display_name": "Anthropic Claude Code（免 API Key）",
        "badge": "CL",
        "description": "复用本地 Claude Code 订阅或登录会话，无需手动填接口",
        "args": ["-p", "{prompt}"],
        "capabilities": ["text", "reasoning", "coding"],
        "timeout_sec": 120,
    },
    {
        "id": "cli_codex",
        "command": "codex",
        "display_name": "OpenAI Codex CLI（免 API Key）",
        "badge": "CX",
        "description": "复用本地 OpenAI Codex CLI 账号能力，支持代码与推理",
        "args": ["exec", "{prompt}"],
        "capabilities": ["text", "reasoning", "coding"],
        "timeout_sec": 120,
    },
    {
        "id": "cli_ollama",
        "command": "ollama",
        "display_name": "Ollama 命令行引擎",
        "badge": "OL",
        "description": "本机免费离线大模型 CLI（推荐使用下方模型清单按具体模型导入）",
        "args": ["run", "llama3", "{prompt}"],
        "capabilities": ["text", "reasoning", "coding"],
        "timeout_sec": 120,
    },
]

# 板块 B：专属本地工具 dsh 与 WorkBuddy 文件匹配规则
DEDICATED_FILE_SPECS: list[dict[str, Any]] = [
    {
        "id": "dedicated_dsh",
        "key": "dsh",
        "filenames": ("dsh.py", "dsh.exe", "dsh.cmd"),
        "display_name": "dsh（流程校验与状态汇报）",
        "badge": "DSH",
        "description": "专属流程校验与状态汇报工具（仅负责路由校验与状态汇报，不包含架构拆解权限）",
        "args": ["{prompt}"],
        "capabilities": ["text", "routing", "reporting"],
        "timeout_sec": 60,
    },
    {
        "id": "dedicated_workbuddy",
        "key": "workbuddy",
        "filenames": ("workbuddy.exe", "workbuddy.py", "workbuddy.cmd"),
        "display_name": "WorkBuddy（本地执行助手）",
        "badge": "WB",
        "description": "专属本地代码与桌面自动化执行助手",
        "args": ["{prompt}"],
        "capabilities": ["text", "coding", "desktop"],
        "timeout_sec": 120,
    },
]

DEDICATED_BRIDGE_PORTS: list[dict[str, Any]] = [
    {
        "id": "bridge_8787",
        "port": 8787,
        "display_name": "dsh（流程校验与状态汇报 · 8787）",
        "badge": "8787",
        "description": "本机 8787 路由桥接服务（仅负责流程校验与状态汇报，不含架构拆解权限）",
        "capabilities": ["text", "routing", "reporting"],
        "timeout_sec": 60,
    },
    {
        "id": "bridge_8790",
        "port": 8790,
        "display_name": "dsh（状态汇报枢纽 · 8790）",
        "badge": "8790",
        "description": "本机 8790 状态汇报与远控桥接服务（仅负责路由校验与状态汇报）",
        "capabilities": ["text", "routing", "reporting"],
        "timeout_sec": 60,
    },
]


async def _probe_tcp_port(
    item: dict[str, Any],
    registered_ports: set[int],
    timeout_sec: float = 0.5,
) -> dict[str, Any] | None:
    port = int(item["port"])
    started = time.perf_counter()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port),
            timeout=timeout_sec,
        )
        latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        _ = reader
        return {
            "port": port,
            "base_url": f"http://127.0.0.1:{port}",
            "guessed_name": item["guessed_name"],
            "default_capabilities": list(item["default_capabilities"]),
            "already_registered": port in registered_ports,
            "latency_ms": latency_ms,
        }
    except Exception:
        return None


async def scan_local_services(
    registered_ports: set[int] | None = None,
    timeout_sec: float = 0.5,
) -> dict[str, Any]:
    """并发探测本机 127.0.0.1 常见合法本地服务端口。"""
    reg = registered_ports or set()
    results = await asyncio.gather(
        *[_probe_tcp_port(item, reg, timeout_sec=timeout_sec) for item in KNOWN_LOCAL_PORTS]
    )
    alive = [r for r in results if r is not None]
    return {
        "scanned_ports": [int(i["port"]) for i in KNOWN_LOCAL_PORTS],
        "services": alive,
    }


def _collect_dedicated_search_dirs(extra_search_dirs: list[Path] | None = None) -> list[Path]:
    """收集专属工具（dsh / WorkBuddy）的定向检索目录（严禁全盘递归，毫秒级返回）。"""
    dirs: list[Path] = []
    if extra_search_dirs:
        for d in extra_search_dirs:
            if d and Path(d).exists():
                dirs.append(Path(d))

    home = Path.home()
    localappdata = os.environ.get("LOCALAPPDATA")
    candidates = [
        home / "Desktop",
        home / "OneDrive" / "Desktop",
        Path("E:/"),
        Path("E:/AntigravityWork"),
        Path("D:/AntigravityWork"),
        Path(localappdata) / "Programs" / "WorkBuddy" if localappdata else None,
        Path(localappdata) / "Programs" / "dsh" if localappdata else None,
    ]
    for path in candidates:
        if path and path.exists() and path.is_dir():
            dirs.append(path)

    # 展开一级与关键词相关的子目录（如 E:\AntigravityWork\dsh-*），避免深度扫描
    expanded: list[Path] = []
    seen: set[str] = set()
    for d in dirs:
        key = str(d.resolve()).lower()
        if key not in seen:
            seen.add(key)
            expanded.append(d)
        if d.name.lower() in ("antigravitywork", "desktop"):
            try:
                for child in d.iterdir():
                    if child.is_dir() and any(
                        kw in child.name.lower() for kw in ("dsh", "workbuddy", "harness")
                    ):
                        ck = str(child.resolve()).lower()
                        if ck not in seen:
                            seen.add(ck)
                            expanded.append(child)
            except OSError:
                pass
    return expanded


def _find_dedicated_file(
    filenames: tuple[str, ...],
    search_dirs: list[Path],
) -> Path | None:
    """在 PATH 与定向目录中按优先级查找专属工具可执行文件或脚本（大小写不敏感）。"""
    for fname in filenames:
        hit = resolve_cli_executable(fname, extra_dirs=search_dirs)
        if hit is not None:
            return hit

    lower_targets = {f.lower() for f in filenames}
    for directory in search_dirs:
        try:
            for entry in directory.iterdir():
                if entry.is_file() and entry.name.lower() in lower_targets:
                    return entry.resolve()
        except OSError:
            continue
    return None


async def _probe_ollama_models(
    client: httpx.AsyncClient,
    registered_keys: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    url = "http://127.0.0.1:11434/api/tags"
    try:
        resp = await client.get(url)
        if resp.status_code != 200:
            return []
        data = resp.json()
        raw_models = data.get("models") if isinstance(data, dict) else []
        items: list[dict[str, Any]] = []
        base_url = "http://127.0.0.1:11434/v1"
        for m in raw_models or []:
            name = str((m or {}).get("name") or (m or {}).get("model") or "").strip()
            if not name:
                continue
            items.append(
                {
                    "id": f"ollama_{name}",
                    "engine": "Ollama",
                    "badge": "OL",
                    "display_name": f"Ollama · {name}",
                    "description": "本机 Ollama 已下载模型，零费用完全离线运行",
                    "adapter_type": "official_api",
                    "endpoint_config": {
                        "base_url": base_url,
                        "model_name": name,
                        "timeout_sec": 120,
                        "vendor_preset": "ollama_local",
                    },
                    "requires_api_key": False,
                    "capabilities": ["text", "reasoning", "coding"],
                    "already_registered": (base_url.lower(), name.lower()) in registered_keys,
                }
            )
        return items
    except Exception:
        return []


async def _probe_lmstudio_models(
    client: httpx.AsyncClient,
    registered_keys: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    url = "http://127.0.0.1:1234/v1/models"
    try:
        resp = await client.get(url)
        if resp.status_code != 200:
            return []
        data = resp.json()
        raw_models = data.get("data") if isinstance(data, dict) else []
        items: list[dict[str, Any]] = []
        base_url = "http://127.0.0.1:1234/v1"
        for m in raw_models or []:
            mid = str((m or {}).get("id") or "").strip()
            if not mid:
                continue
            items.append(
                {
                    "id": f"lmstudio_{mid}",
                    "engine": "LM Studio",
                    "badge": "LM",
                    "display_name": f"LM Studio · {mid}",
                    "description": "本机 LM Studio 已加载模型，零费用离线调用",
                    "adapter_type": "official_api",
                    "endpoint_config": {
                        "base_url": base_url,
                        "model_name": mid,
                        "timeout_sec": 120,
                        "vendor_preset": "lmstudio_local",
                    },
                    "requires_api_key": False,
                    "capabilities": ["text", "reasoning", "coding"],
                    "already_registered": (base_url.lower(), mid.lower()) in registered_keys,
                }
            )
        return items
    except Exception:
        return []


async def discover_local_tools(
    existing_agents: list[dict[str, Any]] | None = None,
    *,
    extra_search_dirs: list[Path] | None = None,
    extra_cli_dirs: list[Path] | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    port_timeout_sec: float = 0.45,
) -> dict[str, Any]:
    """
    统一本地工具自动发现引擎：
    - 板块 A（official_clis）：免 API Key 官方 CLI（agy / gemini / claude / codex / ollama）
    - 板块 B（dedicated_tools）：专属本地工具 dsh 与 WorkBuddy（文件扫描 + 8787/8790 桥接端口）
    - 板块 C（local_models）：本机开源模型引擎（Ollama 11434 + LM Studio 1234）
    """
    agents = existing_agents or []
    reg_cmd_paths: set[str] = set()
    reg_base_urls: set[str] = set()
    reg_model_pairs: set[tuple[str, str]] = set()

    for ag in agents:
        cfg = ag.get("endpoint_config") or {}
        cmd = str(cfg.get("command_path") or "").strip()
        if cmd:
            reg_cmd_paths.add(cmd.lower())
            try:
                reg_cmd_paths.add(str(Path(cmd).resolve()).lower())
            except Exception:
                pass
        burl = str(cfg.get("base_url") or "").strip().rstrip("/").lower()
        mname = str(cfg.get("model_name") or "").strip().lower()
        if burl:
            reg_base_urls.add(burl)
            if mname:
                reg_model_pairs.add((burl, mname))

    # 板块 A：官方免密钥 CLI 扫描
    official_clis: list[dict[str, Any]] = []
    for spec in OFFICIAL_CLI_SPECS:
        resolved = resolve_cli_executable(spec["command"], extra_dirs=extra_cli_dirs)
        if resolved is None:
            continue
        resolved_str = str(resolved)
        already = (
            resolved_str.lower() in reg_cmd_paths
            or spec["command"].lower() in reg_cmd_paths
        )
        official_clis.append(
            {
                "id": spec["id"],
                "command": spec["command"],
                "badge": spec["badge"],
                "display_name": spec["display_name"],
                "description": spec["description"],
                "adapter_type": "cli_mcp",
                "endpoint_config": {
                    "command_path": resolved_str,
                    "args": list(spec["args"]),
                    "timeout_sec": spec["timeout_sec"],
                },
                "capabilities": list(spec["capabilities"]),
                "already_registered": already,
            }
        )

    # 板块 B：专属工具 dsh / WorkBuddy 文件扫描 + 8787/8790 桥接端口并发探测
    dedicated_tools: list[dict[str, Any]] = []
    search_dirs = _collect_dedicated_search_dirs(extra_search_dirs)
    for spec in DEDICATED_FILE_SPECS:
        found = _find_dedicated_file(spec["filenames"], search_dirs)
        if found is None:
            continue
        found_str = str(found)
        dedicated_tools.append(
            {
                "id": spec["id"],
                "badge": spec["badge"],
                "display_name": spec["display_name"],
                "description": spec["description"],
                "adapter_type": "cli_mcp",
                "endpoint_config": {
                    "command_path": found_str,
                    "args": list(spec["args"]),
                    "timeout_sec": spec["timeout_sec"],
                },
                "capabilities": list(spec["capabilities"]),
                "already_registered": found_str.lower() in reg_cmd_paths,
            }
        )

    async def _probe_bridge(spec: dict[str, Any]) -> dict[str, Any] | None:
        port = int(spec["port"])
        started = time.perf_counter()
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port),
                timeout=port_timeout_sec,
            )
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            base_url = f"http://127.0.0.1:{port}"
            return {
                "id": spec["id"],
                "badge": spec["badge"],
                "display_name": spec["display_name"],
                "description": f"{spec['description']}（响应 {latency_ms}ms）",
                "adapter_type": "local_http",
                "endpoint_config": {
                    "base_url": base_url,
                    "timeout_sec": spec["timeout_sec"],
                },
                "capabilities": list(spec["capabilities"]),
                "latency_ms": latency_ms,
                "already_registered": base_url.lower() in reg_base_urls,
            }
        except Exception:
            return None

    # 板块 C + 板块 B 端口探测并发执行
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(1.5),
        "trust_env": False,
    }
    if http_transport is not None:
        client_kwargs["transport"] = http_transport

    async with httpx.AsyncClient(**client_kwargs) as client:
        bridge_results, ollama_models, lmstudio_models = await asyncio.gather(
            asyncio.gather(*[_probe_bridge(s) for s in DEDICATED_BRIDGE_PORTS]),
            _probe_ollama_models(client, reg_model_pairs),
            _probe_lmstudio_models(client, reg_model_pairs),
        )

    for br in bridge_results:
        if br is not None:
            dedicated_tools.append(br)

    local_models = [*ollama_models, *lmstudio_models]
    return {
        "dedicated_tools": dedicated_tools,
        "official_clis": official_clis,
        "local_models": local_models,
        "summary": {
            "dedicated_count": len(dedicated_tools),
            "cli_count": len(official_clis),
            "local_model_count": len(local_models),
        },
    }


def _extract_model_ids(payload: Any) -> list[str]:
    """兼容标准 OpenAI /v1/models、Gemini /models 与数组格式的模型列表提取器。"""
    ids: list[str] = []
    if isinstance(payload, dict):
        # OpenAI / OpenRouter / DeepSeek / Qwen / SiliconFlow / LM Studio 格式
        if isinstance(payload.get("data"), list):
            for item in payload["data"]:
                if isinstance(item, dict):
                    mid = str(item.get("id") or item.get("name") or "").strip()
                    if mid:
                        ids.append(mid)
                elif isinstance(item, str) and item.strip():
                    ids.append(item.strip())
        # Google Gemini 原生格式 / Ollama tags 格式
        if isinstance(payload.get("models"), list):
            for item in payload["models"]:
                if isinstance(item, dict):
                    mid = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
                    if mid:
                        ids.append(mid)
                elif isinstance(item, str) and item.strip():
                    ids.append(item.strip())
    elif isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or "").strip()
                if mid:
                    ids.append(mid)
            elif isinstance(item, str) and item.strip():
                ids.append(item.strip())

    cleaned: set[str] = set()
    for mid in ids:
        if mid.startswith("models/"):
            mid = mid[len("models/") :]
        if mid:
            cleaned.add(mid)
    return sorted(cleaned, key=lambda x: x.lower())


async def fetch_cloud_models(
    base_url: str,
    api_key: str | None = None,
    timeout_sec: float = 15.0,
    *,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """自动向 {base_url}/models 拉取该账号可用的全部模型列表（兼容 OpenAI 与 Gemini 格式）。"""
    clean_base = str(base_url or "").strip().rstrip("/")
    if not clean_base or not (clean_base.startswith("http://") or clean_base.startswith("https://")):
        return {
            "ok": False,
            "models": [],
            "count": 0,
            "message": "请先填写有效的接口地址（需以 https:// 或 http:// 开头）",
        }

    target_url = clean_base if clean_base.endswith("/models") else f"{clean_base}/models"
    headers: dict[str, str] = {"Accept": "application/json"}
    clean_key = (api_key or "").strip()
    if clean_key:
        headers["Authorization"] = f"Bearer {clean_key}"
        if "generativelanguage.googleapis.com" in clean_base.lower():
            headers["x-goog-api-key"] = clean_key

    # 本地 127.0.0.1 请求显式绕过系统代理，云端地址允许使用系统代理
    is_local = any(h in clean_base.lower() for h in ("127.0.0.1", "localhost", "[::1]"))
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout_sec),
        "trust_env": not is_local,
    }
    if http_transport is not None:
        client_kwargs["transport"] = http_transport

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(target_url, headers=headers)
        if resp.status_code != 200:
            return {
                "ok": False,
                "models": [],
                "count": 0,
                "message": translate_http_error(resp.status_code, resp.text[:240]),
            }
        try:
            body = resp.json()
        except Exception:
            return {
                "ok": False,
                "models": [],
                "count": 0,
                "message": "接口返回内容不是标准的模型列表格式，请检查接口地址末尾是否需要加上 /v1",
            }
        models = _extract_model_ids(body)
        if not models:
            return {
                "ok": False,
                "models": [],
                "count": 0,
                "message": "连接成功，但接口未返回可用模型列表；你也可以直接在下方手动填写模型代号保存",
            }
        return {
            "ok": True,
            "models": models,
            "count": len(models),
            "message": f"已获取 {len(models)} 个可用模型，勾选后点击「一键批量接入」即可",
        }
    except Exception as exc:
        return {
            "ok": False,
            "models": [],
            "count": 0,
            "message": translate_exception(exc),
        }
