"""正规云端大模型与本机 OpenAI 兼容官方 API 适配器（BYOK 模式 + Ollama 本地免 Key 兼容）。"""

from __future__ import annotations

import asyncio
import time
from urllib.parse import urlparse

import httpx

from app.adapters.base import BaseAdapter, ExecuteResult, TestResult, clean_output
from app.error_translator import translate_exception, translate_http_error

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class OfficialApiAdapter(BaseAdapter):
    adapter_type = "official_api"

    def _build_chat_url(self) -> tuple[str, bool]:
        base_url = str(self.endpoint_config.get("base_url") or "").strip().rstrip("/")
        if not base_url:
            raise ValueError("请填写官方接口地址（Base URL）")
        parsed = urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("接口地址格式无效，请填写以 https:// 开头的官方 Base URL")
        is_loopback = (parsed.hostname or "").lower() in LOOPBACK_HOSTS
        url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        return url, is_loopback

    def _build_headers(self, is_loopback: bool) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        token = self.api_key or ("ollama" if is_loopback else "")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def test_connection(self) -> TestResult:
        started = time.perf_counter()
        try:
            url, is_loopback = self._build_chat_url()
            model_name = str(self.endpoint_config.get("model_name") or "").strip()
            if not model_name:
                return TestResult(ok=False, latency_ms=0, message="请填写模型代号（Model）")
            if not is_loopback and not self.api_key:
                return TestResult(
                    ok=False,
                    latency_ms=0,
                    message="未检测到 API Key，请先在编辑或新建表单中填入官方密钥",
                )

            payload = {
                "model": model_name,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 5,
            }
            async with httpx.AsyncClient(
                timeout=self.timeout_sec,
                trust_env=not is_loopback,
            ) as client:
                resp = await client.post(url, json=payload, headers=self._build_headers(is_loopback))

            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            if resp.status_code >= 400:
                msg = translate_http_error(resp.status_code, resp.text)
                return TestResult(
                    ok=False,
                    latency_ms=latency_ms,
                    message=msg,
                    raw_preview=clean_output(resp.text, 220),
                )

            preview = ""
            try:
                data = resp.json()
                choices = data.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    message_obj = choices[0].get("message") or {}
                    preview = clean_output(message_obj.get("content") or "", 120)
            except Exception:
                preview = clean_output(resp.text, 120)

            return TestResult(
                ok=True,
                latency_ms=latency_ms,
                message=f"连接成功（耗时 {latency_ms}ms）",
                raw_preview=preview or "OK",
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
            url, is_loopback = self._build_chat_url()
            model_name = str(self.endpoint_config.get("model_name") or "").strip()
            if not model_name:
                return ExecuteResult(
                    ok=False,
                    output="",
                    latency_ms=0,
                    error_message="模型代号（Model）未配置",
                    retryable=True,
                )
            if not is_loopback and not self.api_key:
                return ExecuteResult(
                    ok=False,
                    output="",
                    latency_ms=0,
                    error_message="缺少官方 API Key",
                    retryable=True,
                )

            messages = []
            if system_prompt.strip():
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": user_prompt})

            payload = {
                "model": model_name,
                "messages": messages,
                "temperature": 0.3,
            }
            async with httpx.AsyncClient(
                timeout=self.timeout_sec,
                trust_env=not is_loopback,
            ) as client:
                resp = await client.post(url, json=payload, headers=self._build_headers(is_loopback))

            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            if resp.status_code >= 400:
                is_rl = resp.status_code == 429
                retryable = resp.status_code in (402, 408, 429) or resp.status_code >= 500
                return ExecuteResult(
                    ok=False,
                    output="",
                    latency_ms=latency_ms,
                    error_message=translate_http_error(resp.status_code, resp.text),
                    status_code=resp.status_code,
                    retryable=retryable,
                    is_rate_limit=is_rl,
                )

            data = resp.json()
            choices = data.get("choices") or []
            content = ""
            if choices and isinstance(choices[0], dict):
                msg_obj = choices[0].get("message") or {}
                content = str(msg_obj.get("content") or "")
            return ExecuteResult(
                ok=True,
                output=clean_output(content, max_len=None),
                latency_ms=latency_ms,
                status_code=resp.status_code,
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
