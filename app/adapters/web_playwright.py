"""Playwright 持久化浏览器上下文网页端 AI 适配器（支持 Gemini / DeepSeek / Claude / ChatGPT / Kimi）。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import time
import weakref
from pathlib import Path
from typing import Any

from app.adapters.base import BaseAdapter, ExecuteResult, TestResult, clean_output
from app.config import DATA_DIR

logger = logging.getLogger(__name__)

_SELECTOR_OVERRIDE_LIST_KEYS: tuple[str, ...] = (
    "input_selectors",
    "send_selectors",
    "stop_selectors",
    "response_selectors",
)


def load_selector_overrides(data_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """
    从受控数据目录读取可选的 web_selectors.json 热覆盖配置（严禁外部路径穿越）：
    - 未配置或文件损坏时静默降级返回空字典，使用内置默认选择器；
    - 仅允许白名单选择器字段覆盖，避免配置污染。
    """
    base = (Path(data_dir) if data_dir is not None else DATA_DIR).resolve()
    cfg_path = (base / "web_selectors.json").resolve()
    if cfg_path.parent != base or not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        clean: dict[str, dict[str, Any]] = {}
        for prov, entry in raw.items():
            if not isinstance(prov, str) or not isinstance(entry, dict):
                continue
            p_key = prov.strip().lower()
            merged_entry: dict[str, Any] = {}
            if isinstance(entry.get("url"), str) and entry["url"].strip().startswith(("https://", "http://")):
                merged_entry["url"] = entry["url"].strip()
            for lk in _SELECTOR_OVERRIDE_LIST_KEYS:
                vals = entry.get(lk)
                if isinstance(vals, list):
                    valid_sels = [str(s).strip() for s in vals if isinstance(s, str) and str(s).strip()]
                    if valid_sels:
                        merged_entry[lk] = valid_sels
            if merged_entry:
                clean[p_key] = merged_entry
        return clean
    except Exception as exc:
        logger.warning("读取 web_selectors.json 失败，已回退内置默认选择器: %s", exc)
        return {}

# 按事件循环隔离的持久化浏览器目录并发锁，防止同一 user_data_dir 并发冷启动引发 Chromium 目录锁冲突与资源耗尽
_LOOP_PROFILE_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def _get_profile_lock(profile_dir: Path) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _LOOP_PROFILE_LOCKS.get(loop)
    if locks is None:
        locks = {}
        _LOOP_PROFILE_LOCKS[loop] = locks
    key = str(profile_dir.resolve()).lower()
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock

WEB_AI_PROVIDERS: dict[str, dict[str, Any]] = {
    "gemini": {
        "name": "网页端 - Gemini",
        "url": "https://gemini.google.com/app",
        "input_selectors": [
            'div.ql-editor[contenteditable="true"]',
            'rich-textarea div[contenteditable="true"]',
            'div[role="textbox"][contenteditable="true"]',
            "textarea",
        ],
        "send_selectors": [
            'button[aria-label*="Send"]',
            'button[aria-label*="发送"]',
            "button.send-button",
        ],
        "stop_selectors": [
            'button[aria-label*="Stop"]',
            'button[aria-label*="停止"]',
        ],
        "response_selectors": [
            "model-response .markdown",
            "message-content .markdown",
            "model-response",
        ],
    },
    "deepseek": {
        "name": "网页端 - DeepSeek",
        "url": "https://chat.deepseek.com/",
        "input_selectors": [
            "textarea#chat-input",
            'textarea[placeholder*="DeepSeek"]',
            "textarea",
            'div[contenteditable="true"]',
        ],
        "send_selectors": [
            'div[role="button"][aria-disabled="false"]',
            'button[aria-label*="Send"]',
            'button[aria-label*="发送"]',
        ],
        "stop_selectors": [
            'button[aria-label*="Stop"]',
            'button[aria-label*="停止"]',
        ],
        "response_selectors": [
            ".ds-markdown",
            '[class*="markdown"]',
        ],
    },
    "claude": {
        "name": "网页端 - Claude",
        "url": "https://claude.ai/new",
        "input_selectors": [
            'div.ProseMirror[contenteditable="true"]',
            'div[contenteditable="true"]',
            "textarea",
        ],
        "send_selectors": [
            'button[aria-label*="Send"]',
            'button[aria-label*="发送"]',
            'button[type="submit"]',
        ],
        "stop_selectors": [
            'button[aria-label*="Stop"]',
            'button[aria-label*="停止"]',
        ],
        "response_selectors": [
            '[data-test-render-count] .font-claude-message',
            ".font-claude-response",
            ".prose",
        ],
    },
    "chatgpt": {
        "name": "网页端 - ChatGPT",
        "url": "https://chatgpt.com/",
        "input_selectors": [
            "div#prompt-textarea",
            'textarea[data-id="root"]',
            'div[contenteditable="true"]',
            "textarea",
        ],
        "send_selectors": [
            'button[data-testid="send-button"]',
            'button[aria-label*="Send"]',
        ],
        "stop_selectors": [
            'button[data-testid="stop-button"]',
            'button[aria-label*="Stop"]',
        ],
        "response_selectors": [
            '[data-message-author-role="assistant"] .markdown',
            '[data-message-author-role="assistant"]',
        ],
    },
    "kimi": {
        "name": "网页端 - Kimi",
        "url": "https://kimi.moonshot.cn/",
        "input_selectors": [
            'div[contenteditable="true"][role="textbox"]',
            'div[contenteditable="true"]',
            "textarea",
        ],
        "send_selectors": [
            'button[aria-label*="发送"]',
            'div[class*="sendButton"]',
            'button[type="submit"]',
        ],
        "stop_selectors": [
            'button[aria-label*="停止"]',
            'div[class*="stop"]',
        ],
        "response_selectors": [
            '[class*="markdown"]',
            ".segment-content-box",
        ],
    },
}

_VERIFICATION_MARKERS = (
    "verify you are human",
    "cf-turnstile",
    "recaptcha",
    "hcaptcha",
    "人机验证",
    "安全验证",
)


def is_playwright_available() -> bool:
    return importlib.util.find_spec("playwright") is not None


class WebPlaywrightAdapter(BaseAdapter):
    """基于本机 Playwright 持久化浏览器上下文驱动网页端 AI 对话框。"""

    adapter_type = "web_playwright"

    def _resolve_provider(self, data_dir: Path | None = None) -> tuple[str, dict[str, Any]]:
        raw = str(self.endpoint_config.get("provider") or "").strip().lower()
        chosen_key = "gemini"
        if raw in WEB_AI_PROVIDERS:
            chosen_key = raw
        else:
            url = str(self.endpoint_config.get("base_url") or "").strip().lower()
            for key, spec in WEB_AI_PROVIDERS.items():
                if key in url or spec["url"].split("//", 1)[-1].split("/", 1)[0] in url:
                    chosen_key = key
                    break
        base_spec = dict(WEB_AI_PROVIDERS[chosen_key])
        overrides = load_selector_overrides(data_dir=data_dir)
        if chosen_key in overrides:
            base_spec.update(overrides[chosen_key])
        return chosen_key, base_spec

    def _resolve_profile_dir(self, provider: str) -> Path:
        """严格将浏览器持久化配置目录锁定在 data/browser_profiles/ 隔离根目录下，禁止指向宿主机真实浏览器目录。"""
        sandbox_root = (DATA_DIR / "browser_profiles").resolve()
        sandbox_root.mkdir(parents=True, exist_ok=True)
        custom = str(self.endpoint_config.get("profile_dir") or "").strip()
        if custom:
            cand = Path(custom)
            resolved = cand.resolve() if cand.is_absolute() else (sandbox_root / cand).resolve()
            try:
                resolved.relative_to(sandbox_root)
            except ValueError as exc:
                raise PermissionError(
                    f"安全拦截：浏览器 profile_dir 必须位于隔离目录 {sandbox_root} 内，禁止访问宿主机真实浏览器目录"
                ) from exc
            p = resolved
        else:
            safe_prov = "".join(ch for ch in provider if ch.isalnum() or ch in ("_", "-")) or "default"
            p = (sandbox_root / safe_prov).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    async def test_connection(self) -> TestResult:
        started = time.perf_counter()
        provider, spec = self._resolve_provider()
        target_url = str(self.endpoint_config.get("base_url") or spec["url"]).strip()
        profile_dir = self._resolve_profile_dir(provider)

        if not is_playwright_available():
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            return TestResult(
                ok=False,
                latency_ms=latency_ms,
                message="尚未安装 Playwright 浏览器驱动，请先执行：pip install playwright && playwright install chromium",
                raw_preview=target_url,
            )

        latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        return TestResult(
            ok=True,
            latency_ms=latency_ms,
            message=f"网页端执行器就绪（{spec['name']} · 持久化目录：{profile_dir.name}）",
            raw_preview=target_url,
        )

    async def execute(self, system_prompt: str, user_prompt: str) -> ExecuteResult:
        started = time.perf_counter()
        provider, spec = self._resolve_provider()
        target_url = str(self.endpoint_config.get("base_url") or spec["url"]).strip()
        profile_dir = self._resolve_profile_dir(provider)

        if not is_playwright_available():
            return ExecuteResult(
                ok=False,
                output="",
                latency_ms=max(1, int((time.perf_counter() - started) * 1000)),
                error_message="未安装 Playwright，请先执行 pip install playwright && playwright install chromium",
                retryable=False,
            )

        combined_prompt = (
            f"{system_prompt.strip()}\n\n{user_prompt.strip()}"
            if system_prompt.strip()
            else user_prompt.strip()
        )

        from playwright.async_api import async_playwright

        profile_lock = _get_profile_lock(profile_dir)
        lock_wait_sec = max(15.0, min(self.timeout_sec, 60.0))
        try:
            await asyncio.wait_for(profile_lock.acquire(), timeout=lock_wait_sec)
        except (asyncio.TimeoutError, TimeoutError):
            return ExecuteResult(
                ok=False,
                output="",
                latency_ms=max(1, int((time.perf_counter() - started) * 1000)),
                error_message=f"{spec['name']} 浏览器目录正忙（等待并发锁超过 {int(lock_wait_sec)} 秒），请稍后重试",
                retryable=True,
            )

        context = None
        try:
            async with async_playwright() as pw:
                # 使用本机持久化浏览器上下文保留登录态与 Cookie；可见窗口便于用户首次手动登录
                context = await pw.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    headless=False,
                    viewport={"width": 1280, "height": 840},
                )
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(target_url, wait_until="domcontentloaded", timeout=35000)
                await asyncio.sleep(1.5)

                # 安全红线：严禁尝试绕过登录页或任何 CAPTCHA / 人机验证，发现后立刻友好提示用户手动处理
                page_text_lower = (await page.content()).lower()
                if any(marker in page_text_lower for marker in _VERIFICATION_MARKERS):
                    return ExecuteResult(
                        ok=False,
                        output="",
                        latency_ms=max(1, int((time.perf_counter() - started) * 1000)),
                        error_message=f"{spec['name']} 触发了登录或人工安全验证，请在弹出的浏览器窗口中手动完成后重试",
                        retryable=False,
                    )

                # 定位输入框
                input_loc = None
                for sel in spec["input_selectors"]:
                    loc = page.locator(sel).first
                    try:
                        if await loc.is_visible(timeout=2500):
                            input_loc = loc
                            break
                    except Exception:
                        continue

                if input_loc is None:
                    tried_sels = ", ".join(spec["input_selectors"][:4])
                    return ExecuteResult(
                        ok=False,
                        output="",
                        latency_ms=max(1, int((time.perf_counter() - started) * 1000)),
                        error_message=(
                            f"未在 {spec['name']} 页面匹配到输入框（已尝试 input_selectors: {tried_sels}）。"
                            f"若尚未登录请在弹出窗口完成登录；若网站前端改版，可在数据目录 web_selectors.json 中热更新选择器"
                        ),
                        retryable=False,
                    )

                # 记录发送前的历史回复条数，避免抓到旧消息
                prev_count = 0
                active_resp_sel = spec["response_selectors"][0]
                for sel in spec["response_selectors"]:
                    cnt = await page.locator(sel).count()
                    if cnt > 0:
                        prev_count = cnt
                        active_resp_sel = sel
                        break

                await input_loc.click()
                tag_name = await input_loc.evaluate("el => el.tagName.toLowerCase()")
                if tag_name in ("textarea", "input"):
                    await input_loc.fill(combined_prompt)
                else:
                    await page.keyboard.insert_text(combined_prompt)

                # 触发发送
                sent = False
                for sel in spec["send_selectors"]:
                    btn = page.locator(sel).last
                    try:
                        if await btn.is_visible(timeout=1200) and await btn.is_enabled():
                            await btn.click()
                            sent = True
                            break
                    except Exception:
                        continue
                if not sent:
                    await page.keyboard.press("Enter")

                # 监听回复流结束并提取完整结果
                deadline = time.monotonic() + max(30.0, float(self.timeout_sec))
                last_text = ""
                stable_ticks = 0

                while time.monotonic() < deadline:
                    await asyncio.sleep(1.0)

                    # 检查停止生成按钮是否仍在显示
                    still_streaming = False
                    for stop_sel in spec["stop_selectors"]:
                        try:
                            if await page.locator(stop_sel).first.is_visible(timeout=300):
                                still_streaming = True
                                break
                        except Exception:
                            continue

                    # 抓取最新一条回复文本
                    current_text = ""
                    for r_sel in spec["response_selectors"]:
                        locs = page.locator(r_sel)
                        cnt = await locs.count()
                        if cnt > prev_count or (cnt > 0 and r_sel == active_resp_sel):
                            try:
                                txt = (await locs.nth(cnt - 1).inner_text()).strip()
                                if txt:
                                    current_text = txt
                                    active_resp_sel = r_sel
                                    break
                            except Exception:
                                continue

                    if current_text and not still_streaming:
                        if current_text == last_text:
                            stable_ticks += 1
                            if stable_ticks >= 3:
                                break
                        else:
                            last_text = current_text
                            stable_ticks = 0
                    elif current_text:
                        last_text = current_text
                        stable_ticks = 0

                latency_ms = max(1, int((time.perf_counter() - started) * 1000))
                if not last_text.strip():
                    return ExecuteResult(
                        ok=False,
                        output="",
                        latency_ms=latency_ms,
                        error_message=f"{spec['name']} 在 {int(self.timeout_sec)} 秒内未返回有效回复，请检查网页登录与网络状态",
                        retryable=True,
                    )

                return ExecuteResult(
                    ok=True,
                    output=clean_output(last_text, max_len=None),
                    latency_ms=latency_ms,
                )
        except Exception as exc:
            return ExecuteResult(
                ok=False,
                output="",
                latency_ms=max(1, int((time.perf_counter() - started) * 1000)),
                error_message=f"网页端驱动执行异常：{str(exc)[:220]}",
                retryable=True,
            )
        finally:
            if context is not None:
                try:
                    await asyncio.wait_for(context.close(), timeout=8.0)
                except Exception:
                    pass
            if profile_lock.locked():
                profile_lock.release()
