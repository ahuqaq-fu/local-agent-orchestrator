"""本机 127.0.0.1 HTTP 服务适配器（严格限制仅访问本机回环地址）。"""

from __future__ import annotations

import asyncio
import time
from urllib.parse import urlparse

import httpx

from app.adapters.base import BaseAdapter, ExecuteResult, TestResult, clean_output
from app.error_translator import translate_exception, translate_http_error

ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_local_http_url(base_url: str) -> str:
    """严格校验目标 URL 仅允许指向本机回环地址。"""
    clean_url = str(base_url or "").strip().rstrip("/")
    if not clean_url:
        raise ValueError("请填写本机服务地址（例如 http://127.0.0.1:11434）")
    parsed = urlparse(clean_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("本机服务地址必须以 http:// 或 https:// 开头")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_LOCAL_HOSTS:
        raise ValueError("本地端口插座仅允许连接本机 127.0.0.1 服务")
    return clean_url


class LocalHttpAdapter(BaseAdapter):
    adapter_type = "local_http"

    async def test_connection(self) -> TestResult:
        started = time.perf_counter()
        try:
            base_url = validate_local_http_url(str(self.endpoint_config.get("base_url") or ""))
            health_path = str(self.endpoint_config.get("health_path") or "").strip()
            target_url = f"{base_url}/{health_path.lstrip('/')}" if health_path else f"{base_url}/"

            async with httpx.AsyncClient(
                timeout=min(self.timeout_sec, 15.0),
                trust_env=False,
                follow_redirects=True,
            ) as client:
                resp = await client.get(target_url)

            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            preview = clean_output(resp.text, 160)
            if resp.status_code < 500:
                return TestResult(
                    ok=True,
                    latency_ms=latency_ms,
                    message=f"本机服务在线（HTTP {resp.status_code}，耗时 {latency_ms}ms）",
                    raw_preview=preview or f"HTTP {resp.status_code}",
                )
            return TestResult(
                ok=False,
                latency_ms=latency_ms,
                message=f"本机服务返回异常状态（HTTP {resp.status_code}），请检查对应软件是否运行正常",
                raw_preview=preview,
            )
        except Exception as exc:
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            return TestResult(
                ok=False,
                latency_ms=latency_ms,
                message=translate_exception(exc),
            )

    async def execute(self, system_prompt: str, user_prompt: str) -> ExecuteResult:
        started = time.perf_counter()
        try:
            base_url = validate_local_http_url(str(self.endpoint_config.get("base_url") or ""))
            model_name = str(self.endpoint_config.get("model_name") or "auto").strip()
            execute_path = str(self.endpoint_config.get("execute_path") or "").strip()

            if execute_path:
                target_url = f"{base_url}/{execute_path.lstrip('/')}"
            elif base_url.endswith("/v1"):
                target_url = f"{base_url}/chat/completions"
            elif base_url.endswith("/chat/completions"):
                target_url = base_url
            else:
                target_url = f"{base_url}/v1/chat/completions"

            messages = []
            if system_prompt.strip():
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": user_prompt})
            payload = {
                "model": model_name,
                "messages": messages,
                "prompt": user_prompt,
                "system_prompt": system_prompt,
            }

            async with httpx.AsyncClient(timeout=self.timeout_sec, trust_env=False) as client:
                resp = await client.post(target_url, json=payload)

            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            if resp.status_code >= 400:
                return ExecuteResult(
                    ok=False,
                    output="",
                    latency_ms=latency_ms,
                    error_message=translate_http_error(resp.status_code, resp.text),
                    status_code=resp.status_code,
                    retryable=True,
                    is_rate_limit=(resp.status_code == 429),
                )

            text_out = ""
            try:
                data = resp.json()
                choices = data.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    text_out = str((choices[0].get("message") or {}).get("content") or "")
                elif isinstance(data.get("output"), str):
                    text_out = data["output"]
                elif isinstance(data.get("reply"), str):
                    text_out = data["reply"]
                elif isinstance(data.get("response"), str):
                    text_out = data["response"]
                else:
                    text_out = resp.text
            except Exception:
                text_out = resp.text

            return ExecuteResult(
                ok=True,
                output=clean_output(text_out, max_len=None),
                latency_ms=latency_ms,
                status_code=resp.status_code,
                is_plain_text_tool=True,
            )
        except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError) as exc:
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            return ExecuteResult(
                ok=False,
                output="",
                latency_ms=latency_ms,
                error_message=translate_exception(exc),
                retryable=True,
                is_timeout=True,
            )
        except Exception as exc:
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            return ExecuteResult(
                ok=False,
                output="",
                latency_ms=latency_ms,
                error_message=translate_exception(exc),
                retryable=True,
            )
