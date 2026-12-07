"""全平台 ntfy 双模式手机扫码遥控、离线二维码生成与双向指令闭环服务。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import re
import secrets
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx

from app.database import Database

logger = logging.getLogger(__name__)

COMMAND_TTL_SECONDS = 15 * 60  # 15 分钟指令有效期
BACKOFF_STEPS = (2.0, 5.0, 15.0)
DEFAULT_REMOTE_PIN = "8848"

HttpSender = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def _mask_topic(topic: str) -> str:
    clean = str(topic or "").strip()
    if len(clean) <= 14:
        return clean
    return f"{clean[:10]}****{clean[-4:]}"


def _normalize_server_url(url: str) -> str:
    clean = str(url or "https://ntfy.sh").strip().rstrip("/")
    if not clean:
        clean = "https://ntfy.sh"
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("ntfy 服务器地址必须以 http:// 或 https:// 开头")
    return clean


def _pure_python_fallback_svg_qr(payload: str) -> str:
    """无 qrcode 库时的纯 Python 降级确定性 SVG 二维码占位矩阵（100% 离线，零外部依赖）。"""
    size = 21
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    cells: list[str] = []

    def add_finder(ox: int, oy: int) -> None:
        for dy in range(7):
            for dx in range(7):
                border = dx in (0, 6) or dy in (0, 6)
                center = 2 <= dx <= 4 and 2 <= dy <= 4
                if border or center:
                    cells.append(f'<rect x="{ox + dx + 2}" y="{oy + dy + 2}" width="1" height="1"/>')

    add_finder(0, 0)
    add_finder(size - 7, 0)
    add_finder(0, size - 7)

    bit_idx = 0
    for y in range(size):
        for x in range(size):
            in_finder = (x < 8 and y < 8) or (x >= size - 8 and y < 8) or (x < 8 and y >= size - 8)
            if in_finder:
                continue
            byte = digest[(bit_idx // 8) % len(digest)]
            if (byte >> (bit_idx % 8)) & 1:
                cells.append(f'<rect x="{x + 2}" y="{y + 2}" width="1" height="1"/>')
            bit_idx += 1

    vb = size + 4
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb} {vb}" shape-rendering="crispEdges">'
        f'<rect width="{vb}" height="{vb}" fill="#ffffff"/>'
        f'<g fill="#0f172a">{"".join(cells)}</g>'
        "</svg>"
    )


def generate_offline_qr_data_url(content: str) -> str:
    """在本地生成高清 SVG 二维码 Data URL（严禁调用任何外部二维码接口）。"""
    svg_bytes: bytes
    try:
        import qrcode
        import qrcode.image.svg

        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=2,
        )
        qr.add_data(content)
        qr.make(fit=True)
        img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
        buf = io.BytesIO()
        img.save(buf)
        raw_svg = buf.getvalue().decode("utf-8", errors="replace")
        # 在 <svg ...> 开始标签内部补上纯白背景，保证深色/浅色背景下手机相机都秒扫识别且 XML 合法
        if 'fill="#ffffff"' not in raw_svg.lower():
            raw_svg = re.sub(
                r"(<svg\b[^>]*>)",
                r'\1<rect width="100%" height="100%" fill="#ffffff"/>',
                raw_svg,
                count=1,
            )
        svg_bytes = raw_svg.encode("utf-8")
    except Exception as exc:
        logger.warning("qrcode 渲染不可用，已切换纯 Python 离线 SVG 降级方案: %s", exc)
        svg_bytes = _pure_python_fallback_svg_qr(content).encode("utf-8")

    b64 = base64.b64encode(svg_bytes).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


class NtfyService:
    """收发双频道隔离的 ntfy 手机遥控与 SSE 监听服务。"""

    def __init__(
        self,
        data_dir: Path,
        db: Database,
        *,
        on_approve: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
        on_stop: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
        on_dispatch: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        http_sender: HttpSender | None = None,
    ) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.config_path = self.data_dir / "ntfy_config.json"
        self.db = db
        self.on_approve = on_approve
        self.on_stop = on_stop
        self.on_dispatch = on_dispatch
        self.http_sender = http_sender

        self._config: dict[str, Any] = self._load_or_init_config()
        self._listener_task: asyncio.Task[Any] | None = None
        self._stop_event: asyncio.Event | None = None
        self._listener_connected: bool = False
        self._listener_error: str = ""
        self._last_command_feedback: dict[str, Any] | None = None
        self._intercepted_count: int = 0

    def _new_topics(self) -> tuple[str, str]:
        out_topic = f"dsh-out-{secrets.token_urlsafe(18)}"
        in_topic = f"dsh-in-{secrets.token_urlsafe(18)}"
        while in_topic == out_topic:
            in_topic = f"dsh-in-{secrets.token_urlsafe(18)}"
        return out_topic, in_topic

    def _load_or_init_config(self) -> dict[str, Any]:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.config_path.exists():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                out_t = str(raw.get("out_topic") or "").strip()
                in_t = str(raw.get("in_topic") or "").strip()
                if out_t and in_t and out_t != in_t:
                    return {
                        "server_url": _normalize_server_url(raw.get("server_url") or "https://ntfy.sh"),
                        "out_topic": out_t,
                        "in_topic": in_t,
                        "enabled": bool(raw.get("enabled", True)),
                        "updated_at": str(raw.get("updated_at") or datetime.now(timezone.utc).isoformat()),
                    }
            except Exception as exc:
                logger.warning("读取 ntfy_config.json 失败，将自动重新生成: %s", exc)

        out_t, in_t = self._new_topics()
        cfg = {
            "server_url": "https://ntfy.sh",
            "out_topic": out_t,
            "in_topic": in_t,
            "enabled": True,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self._save_config(cfg)
        return cfg

    def _save_config(self, cfg: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    @property
    def config(self) -> dict[str, Any]:
        return dict(self._config)

    def get_remote_pin(self) -> str:
        """从本地 SQLite settings 表读取远程安全 PIN（默认 8848）。"""
        pin = self.db.get_setting("remote_pin", DEFAULT_REMOTE_PIN)
        return (pin or DEFAULT_REMOTE_PIN).strip()

    def set_remote_pin(self, new_pin: str) -> str:
        """校验并持久化保存新的远程安全 PIN（至少 4 位）。"""
        clean = str(new_pin or "").strip()
        if len(clean) < 4:
            raise ValueError("为了防止误触发，远程安全 PIN 至少需要设置 4 位字符或数字")
        self.db.set_setting("remote_pin", clean)
        return clean

    def verify_and_clean_pin(self, raw_msg: str) -> tuple[bool, str]:
        """校验消息任意位置是否包含当前 PIN 码，通过后仅剔除一次 PIN 并清理多余空格。"""
        current_pin = self.get_remote_pin()
        text = str(raw_msg or "").strip()
        if not current_pin or not text:
            return False, ""
        if current_pin in text:
            cleaned = text.replace(current_pin, "", 1).strip()
            cleaned = " ".join(cleaned.split())
            return True, cleaned
        return False, ""

    def get_pairing_info(self) -> dict[str, Any]:
        """返回双模式配对链接、手机发指令频道链接、纯本地高清二维码、远程 PIN 及监听状态。"""
        server_url = self._config["server_url"].rstrip("/")
        out_topic = self._config["out_topic"]
        in_topic = self._config["in_topic"]
        parsed = urlparse(server_url)
        host_without_scheme = parsed.netloc or "ntfy.sh"
        if parsed.path and parsed.path != "/":
            host_without_scheme = f"{host_without_scheme}{parsed.path.rstrip('/')}"

        https_url = f"{server_url}/{out_topic}"
        deep_link = f"ntfy://{host_without_scheme}/{out_topic}?display=AI工作台"
        in_https_url = f"{server_url}/{in_topic}"
        in_deep_link = f"ntfy://{host_without_scheme}/{in_topic}?display=AI发令频道"

        return {
            "enabled": bool(self._config.get("enabled", True)),
            "server_url": server_url,
            "out_topic": out_topic,
            "out_topic_masked": _mask_topic(out_topic),
            "in_topic": in_topic,
            "in_topic_masked": _mask_topic(in_topic),
            "https_url": https_url,
            "deep_link": deep_link,
            "https_qr": generate_offline_qr_data_url(https_url),
            "deep_link_qr": generate_offline_qr_data_url(deep_link),
            "in_https_url": in_https_url,
            "in_deep_link": in_deep_link,
            "in_qr": generate_offline_qr_data_url(in_https_url),
            "remote_pin": self.get_remote_pin(),
            "listener_running": bool(self._listener_task and not self._listener_task.done()),
            "listener_connected": self._listener_connected,
            "listener_error": self._listener_error,
            "intercepted_count": self._intercepted_count,
            "last_command_feedback": self._last_command_feedback,
        }

    async def update_config(
        self,
        *,
        server_url: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        next_cfg = dict(self._config)
        if server_url is not None:
            next_cfg["server_url"] = _normalize_server_url(server_url)
        if enabled is not None:
            next_cfg["enabled"] = bool(enabled)
        next_cfg["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._config = next_cfg
        self._save_config(next_cfg)
        await self._restart_listener_if_running()
        return self.get_pairing_info()

    async def reset_topics(self) -> dict[str, Any]:
        """重新生成全新随机 out_topic 与 in_topic，立即作废旧频道。"""
        out_t, in_t = self._new_topics()
        self._config = {
            **self._config,
            "out_topic": out_t,
            "in_topic": in_t,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self._save_config(self._config)
        self._last_command_feedback = None
        await self._restart_listener_if_running()
        return self.get_pairing_info()

    def build_notification_payload(
        self,
        *,
        title: str,
        message: str,
        task_id: str = "",
        include_actions: bool = True,
        priority: int = 4,
    ) -> dict[str, Any]:
        """组装发送至 ntfy 的 JSON 通知体（摘要限 300 字，自动附带双原生 HTTP 按钮）。"""
        server_url = self._config["server_url"].rstrip("/")
        out_topic = self._config["out_topic"]
        in_topic = self._config["in_topic"]
        in_url = f"{server_url}/{in_topic}"

        clean_msg = str(message or "").strip()
        if len(clean_msg) > 300:
            clean_msg = clean_msg[:297] + "..."

        payload: dict[str, Any] = {
            "topic": out_topic,
            "title": str(title or "AI 工作台进度通知").strip()[:80],
            "message": clean_msg or "任务状态已更新",
            "priority": priority,
        }

        if include_actions:
            now_ts = int(time.time())
            approve_body = json.dumps(
                {
                    "cmd_id": str(uuid.uuid4()),
                    "action": "approve",
                    "task_id": task_id,
                    "ts": now_ts,
                },
                ensure_ascii=False,
            )
            stop_body = json.dumps(
                {
                    "cmd_id": str(uuid.uuid4()),
                    "action": "stop",
                    "task_id": task_id,
                    "ts": now_ts,
                },
                ensure_ascii=False,
            )
            payload["actions"] = [
                {
                    "action": "http",
                    "label": "放行下一步",
                    "url": in_url,
                    "method": "POST",
                    "headers": {"Content-Type": "application/json"},
                    "body": approve_body,
                    "clear": False,
                },
                {
                    "action": "http",
                    "label": "立即停止",
                    "url": in_url,
                    "method": "POST",
                    "headers": {"Content-Type": "application/json"},
                    "body": stop_body,
                    "clear": False,
                },
            ]
        return payload

    async def send_mobile_notification(
        self,
        *,
        title: str,
        message: str,
        task_id: str = "",
        include_actions: bool = True,
        priority: int = 4,
    ) -> dict[str, Any]:
        """电脑 -> 手机：推送带原生控制按钮的进度通知。"""
        if not self._config.get("enabled", True):
            return {"ok": False, "skipped": True, "message": "手机遥控推送当前已关闭"}

        server_url = self._config["server_url"].rstrip("/")
        payload = self.build_notification_payload(
            title=title,
            message=message,
            task_id=task_id,
            include_actions=include_actions,
            priority=priority,
        )

        if self.http_sender is not None:
            return await self.http_sender(server_url, payload)

        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(
                    server_url,
                    json=payload,
                    headers={"Content-Type": "application/json"},
                )
            if resp.status_code >= 400:
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "message": f"推送失败（HTTP {resp.status_code}），请检查网络或 ntfy 服务器地址",
                }
            return {
                "ok": True,
                "status_code": resp.status_code,
                "message": "已成功推送通知到手机",
                "topic": self._config["out_topic"],
            }
        except Exception as exc:
            logger.warning("发送 ntfy 通知失败: %s", exc)
            return {
                "ok": False,
                "message": f"无法连接到 ntfy 服务器（{exc.__class__.__name__}），请检查网络或自定义地址",
            }

    async def process_incoming_command(
        self,
        raw_payload: str | dict[str, Any],
        *,
        now_ts: float | None = None,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        """
        手机 -> 电脑指令核心处理：
        A. JSON 控制按钮指令（approve / stop）：校验 15 分钟有效期 + SQLite 幂等防重放；
        B. 纯文本远程派活指令（手机在 ntfy 发令频道输入含 PIN 文本，可选用 | 分隔补充要求）：
           校验消息任意位置包含当前 PIN -> 剔除 PIN -> 幂等防重放 -> 自动创建并启动多 Agent 流水线 -> 回推启动回执。
        """
        data: dict[str, Any] | None = None
        if isinstance(raw_payload, str):
            stripped = raw_payload.strip()
            if stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, dict):
                        data = parsed
                except json.JSONDecodeError:
                    data = None
            if data is None:
                return await self._process_text_dispatch(stripped, message_id=message_id)
        elif isinstance(raw_payload, dict):
            data = raw_payload
        else:
            return {"accepted": False, "reason": "invalid_type", "message": "指令类型无效"}

        cmd_id = str(data.get("cmd_id") or "").strip()
        action = str(data.get("action") or "").strip().lower()
        task_id = str(data.get("task_id") or "").strip()
        ts_raw = data.get("ts")

        if not cmd_id or action not in ("approve", "stop"):
            return {"accepted": False, "reason": "invalid_fields", "message": "缺少 cmd_id 或非法 action"}

        try:
            cmd_ts = float(ts_raw)
        except (TypeError, ValueError):
            return {"accepted": False, "reason": "invalid_ts", "message": "缺少合法时间戳"}

        current_ts = time.time() if now_ts is None else float(now_ts)
        age = current_ts - cmd_ts
        if age > COMMAND_TTL_SECONDS or age < -300:
            return {
                "accepted": False,
                "reason": "expired",
                "message": "指令已超过 15 分钟有效期，已安全丢弃",
            }

        # 原子写入 ntfy_cmd_history：若已存在（重放）直接丢弃
        is_new = self.db.record_ntfy_cmd_if_new(cmd_id, action)
        if not is_new:
            return {
                "accepted": False,
                "reason": "duplicate",
                "cmd_id": cmd_id,
                "message": "重复指令已自动拦截（幂等防重放）",
            }

        action_label = "放行下一步" if action == "approve" else "立即停止"
        exec_detail: dict[str, Any] = {}
        if action == "approve" and self.on_approve is not None:
            exec_detail = await self.on_approve(task_id)
        elif action == "stop" and self.on_stop is not None:
            exec_detail = await self.on_stop(task_id)

        self._last_command_feedback = {
            "cmd_id": cmd_id,
            "action": action,
            "action_label": action_label,
            "task_id": task_id,
            "received_at": datetime.now(timezone.utc).isoformat(),
            "result": exec_detail,
        }
        return {
            "accepted": True,
            "cmd_id": cmd_id,
            "action": action,
            "task_id": task_id,
            "result": exec_detail,
        }

    async def _process_text_dispatch(
        self,
        raw_msg: str,
        *,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        """
        处理手机 ntfy 发来的纯文本远程指令（任意位置携带安全 PIN）：
        1. 若剔除 PIN 后为「放行 / OK / 批准 / 同意 / 继续」-> 自动解锁当前卡点等待审批的任务；
        2. 若剔除 PIN 后为「停止 / STOP / 取消」-> 立即强停当前运行中任务；
        3. 其他非空文本 -> 支持用 | 分隔主需求与补充要求，自动创建并启动多 Agent 流水线。
        """
        ok_pin, clean_text = self.verify_and_clean_pin(raw_msg)
        if not ok_pin:
            self._intercepted_count += 1
            logger.info("[安全拦截] 收到无有效 PIN 码的远程消息，已丢弃（累计拦截 %d 次）", self._intercepted_count)
            return {
                "accepted": False,
                "reason": "invalid_pin",
                "message": "安全拦截：消息未包含有效的远程安全 PIN，已丢弃",
            }

        norm_cmd = clean_text.strip().lower().strip("！!。.，, ")
        approve_keywords = {"放行", "ok", "okay", "批准", "同意", "继续", "approve", "放行下一步", "拍板", "拍板放行"}
        stop_keywords = {"停止", "stop", "取消", "紧急停止", "立即停止", "中止"}

        cmd_id = (
            f"txt_{message_id}"
            if message_id
            else f"txt_{hashlib.sha256(f'{raw_msg}:{int(time.time() // 10)}'.encode('utf-8')).hexdigest()[:16]}"
        )

        # 卡点放行指令（PIN + 放行 / PIN + OK）
        if norm_cmd in approve_keywords:
            if not self.db.record_ntfy_cmd_if_new(cmd_id, "approve"):
                return {"accepted": False, "reason": "duplicate", "cmd_id": cmd_id, "message": "重复放行指令已拦截"}
            exec_detail = await self.on_approve("") if self.on_approve is not None else {"ok": True}
            self._last_command_feedback = {
                "cmd_id": cmd_id,
                "action": "approve",
                "action_label": "手机口令放行",
                "task_id": str(exec_detail.get("task_id") or ""),
                "received_at": datetime.now(timezone.utc).isoformat(),
                "result": exec_detail,
            }
            try:
                await self.send_mobile_notification(
                    title="✅ 已收到手机放行口令",
                    message=str(exec_detail.get("message") or "卡点已解锁，流水线继续执行下一步！"),
                    task_id=str(exec_detail.get("task_id") or ""),
                    include_actions=False,
                    priority=3,
                )
            except Exception:
                pass
            return {
                "accepted": True,
                "cmd_id": cmd_id,
                "action": "approve",
                "result": exec_detail,
            }

        # 紧急停止指令（PIN + 停止 / PIN + STOP）
        if norm_cmd in stop_keywords:
            if not self.db.record_ntfy_cmd_if_new(cmd_id, "stop"):
                return {"accepted": False, "reason": "duplicate", "cmd_id": cmd_id, "message": "重复停止指令已拦截"}
            exec_detail = await self.on_stop("") if self.on_stop is not None else {"ok": True}
            self._last_command_feedback = {
                "cmd_id": cmd_id,
                "action": "stop",
                "action_label": "手机口令急停",
                "task_id": "",
                "received_at": datetime.now(timezone.utc).isoformat(),
                "result": exec_detail,
            }
            return {
                "accepted": True,
                "cmd_id": cmd_id,
                "action": "stop",
                "result": exec_detail,
            }

        if "|" in clean_text:
            prompt, extra = [part.strip() for part in clean_text.split("|", 1)]
        else:
            prompt, extra = clean_text, ""

        if not prompt:
            return {
                "accepted": False,
                "reason": "empty_prompt",
                "message": "剔除安全 PIN 后任务内容为空，未启动任务",
            }

        is_new = self.db.record_ntfy_cmd_if_new(cmd_id, "dispatch")
        if not is_new:
            return {
                "accepted": False,
                "reason": "duplicate",
                "cmd_id": cmd_id,
                "message": "重复远程派活指令已拦截",
            }

        exec_detail: dict[str, Any] = {}
        task_id = ""
        if self.on_dispatch is not None:
            exec_detail = await self.on_dispatch(prompt, extra)
            task_id = str(exec_detail.get("task_id") or "")

        receipt = f"任务 {task_id or '已受理'} 已由手机远程启动\n主需求：{prompt}"
        if extra:
            receipt += f"\n补充要求：{extra}"
        try:
            await self.send_mobile_notification(
                title="🚀 流水线开始执行",
                message=receipt,
                task_id=task_id,
                include_actions=True,
                priority=4,
            )
        except Exception:
            pass

        self._last_command_feedback = {
            "cmd_id": cmd_id,
            "action": "dispatch",
            "action_label": "手机远程派活",
            "task_id": task_id,
            "prompt_preview": prompt[:60],
            "received_at": datetime.now(timezone.utc).isoformat(),
            "result": exec_detail,
        }
        return {
            "accepted": True,
            "cmd_id": cmd_id,
            "action": "dispatch",
            "task_id": task_id,
            "prompt": prompt,
            "extra_input": extra,
            "result": exec_detail,
        }

    # -------- 后台 SSE 长连接监听 --------
    def start_ntfy_listener(self) -> asyncio.Task[Any] | None:
        if not self._config.get("enabled", True):
            return None
        if self._listener_task and not self._listener_task.done():
            return self._listener_task
        self._stop_event = asyncio.Event()
        self._listener_task = asyncio.create_task(self._sse_loop())
        return self._listener_task

    async def stop_ntfy_listener(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        if self._listener_task and not self._listener_task.done():
            self._listener_task.cancel()
            try:
                await self._listener_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._listener_task = None
        self._listener_connected = False

    async def _restart_listener_if_running(self) -> None:
        was_running = bool(self._listener_task and not self._listener_task.done())
        if was_running:
            await self.stop_ntfy_listener()
            if self._config.get("enabled", True):
                self.start_ntfy_listener()

    async def _sse_loop(self) -> None:
        backoff_idx = 0
        stop_event = self._stop_event
        while stop_event is not None and not stop_event.is_set():
            if not self._config.get("enabled", True):
                self._listener_connected = False
                await asyncio.sleep(2.0)
                continue

            sse_url = f"{self._config['server_url'].rstrip('/')}/{self._config['in_topic']}/sse"
            try:
                async with httpx.AsyncClient(timeout=None) as client:
                    async with client.stream("GET", sse_url) as resp:
                        if resp.status_code != 200:
                            raise RuntimeError(f"SSE HTTP {resp.status_code}")
                        self._listener_connected = True
                        self._listener_error = ""
                        backoff_idx = 0

                        async for line in resp.aiter_lines():
                            if stop_event.is_set():
                                break
                            if not line or not line.startswith("data:"):
                                continue
                            raw_data = line[5:].strip()
                            if not raw_data:
                                continue
                            try:
                                evt = json.loads(raw_data)
                            except json.JSONDecodeError:
                                continue
                            if evt.get("event") != "message":
                                continue
                            msg_body = evt.get("message")
                            if msg_body:
                                await self.process_incoming_command(
                                    msg_body,
                                    message_id=str(evt.get("id") or "").strip() or None,
                                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._listener_connected = False
                self._listener_error = str(exc)[:160]
                wait_sec = BACKOFF_STEPS[min(backoff_idx, len(BACKOFF_STEPS) - 1)]
                backoff_idx = min(backoff_idx + 1, len(BACKOFF_STEPS) - 1)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=wait_sec)
                except asyncio.TimeoutError:
                    continue
        self._listener_connected = False
