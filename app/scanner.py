"""本机合法端口服务并发探测器（仅扫描 127.0.0.1 常见端口，1 秒内返回）。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

KNOWN_LOCAL_PORTS: list[dict[str, Any]] = [
    {
        "port": 11434,
        "guessed_name": "Ollama 本地大模型",
        "default_capabilities": ["text", "reasoning", "coding"],
    },
    {
        "port": 8787,
        "guessed_name": "本地路由服务",
        "default_capabilities": ["desktop", "text"],
    },
    {
        "port": 8790,
        "guessed_name": "本地桌面执行服务",
        "default_capabilities": ["desktop", "text", "vision"],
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
        "alive_count": len(alive),
        "services": alive,
    }
