"""全平台 ntfy 双模式手机扫码遥控、离线二维码生成与双向指令闭环服务。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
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
from app.remote_commands import (
    MAX_NTFY_ATTACHMENT_BYTES,
    ParsedRemoteCommand,
    _redact_text_secrets,
    parse_remote_command,
)

logger = logging.getLogger(__name__)

COMMAND_TTL_SECONDS = 15 * 60  # 15 分钟指令有效期
BACKOFF_STEPS = (2.0, 5.0, 15.0)
PIN_MAX_FAILURES = 5  # 连续输错 5 次触发防暴力破解锁定
PIN_LOCKOUT_SECONDS = 300  # 锁定时长 5 分钟
WEAK_PINS: frozenset[str] = frozenset(
    {"0000", "1111", "1234", "2222", "6666", "8848", "8888", "9999", "000000", "123456", "admin", "password"}
)

# 场景化动态 3 按钮映射表（前 2 个为当前最相关动作，第 3 个固定为「跳过」）
SCENE_BUTTON_MAP: dict[str, tuple[tuple[str, str], tuple[str, str], tuple[str, str]]] = {
    "checkpoint_mid": (
        ("汇报现有成果", "汇报现有成果"),
        ("严格审查", "严格审查"),
        ("跳过", "跳过"),
    ),
    "checkpoint_final": (
        ("确认归档", "确认归档"),
        ("发我原件", "发我原件"),
        ("跳过", "跳过"),
    ),
    "brief_report": (
        ("确认归档", "确认归档"),
        ("重做本步", "重做本步"),
        ("跳过", "跳过"),
    ),
    "error_alert": (
        ("重做本步", "重做本步"),
        ("交给Antigravity", "交给Antigravity"),
        ("跳过", "跳过"),
    ),
    "test_ping": (
        ("汇报现有成果", "汇报现有成果"),
        ("状态", "状态"),
        ("跳过", "跳过"),
    ),
}

HttpSender = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
AttachmentSender = Callable[[str, bytes, dict[str, str]], Awaitable[dict[str, Any]]]
RemoteCommandHandler = Callable[[ParsedRemoteCommand, str], Awaitable[dict[str, Any]]]


def _validate_topic_name(topic: str, label: str) -> str:
    clean = str(topic or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", clean):
        raise ValueError(f"{label}仅允许 4~64 位英文字母、数字、横线或下划线")
    return clean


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


def _is_public_ntfy_server(url: str) -> bool:
    """判断是否为公共托管的 ntfy.sh 服务（无端到端加密，默认禁止自动直传成果压缩包）。"""
    host = (urlparse(str(url or "")).hostname or "").strip().lower()
    return host == "ntfy.sh" or host.endswith(".ntfy.sh")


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
        on_remote_command: RemoteCommandHandler | None = None,
        http_sender: HttpSender | None = None,
        attachment_sender: AttachmentSender | None = None,
    ) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.config_path = self.data_dir / "ntfy_config.json"
        self.db = db
        self.on_approve = on_approve
        self.on_stop = on_stop
        self.on_dispatch = on_dispatch
        self.on_remote_command = on_remote_command
        self.http_sender = http_sender
        self.attachment_sender = attachment_sender

        self._config: dict[str, Any] = self._load_or_init_config()
        self._listener_task: asyncio.Task[Any] | None = None
        self._stop_event: asyncio.Event | None = None
        self._listener_connected: bool = False
        self._listener_error: str = ""
        self._last_sse_id: str = ""
        self._last_command_feedback: dict[str, Any] | None = None
        self._intercepted_count: int = 0
        self._action_tokens: dict[str, dict[str, Any]] = {}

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
        """从本地 SQLite user_settings 表读取使用者自主设定的远程安全 PIN（未设返回空串，严禁硬编码默认 PIN）。"""
        pin = self.db.get_user_setting("remote_pin", "")
        return (pin or "").strip()

    def is_pin_configured(self) -> bool:
        return bool(self.get_remote_pin())

    def get_pin_lock_state(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """查询防暴力破解锁定状态。"""
        now = time.time() if now_ts is None else float(now_ts)
        raw_until = self.db.get_user_setting("pin_locked_until", "0") or "0"
        raw_fails = self.db.get_user_setting("pin_fail_count", "0") or "0"
        try:
            locked_until = float(raw_until)
        except ValueError:
            locked_until = 0.0
        try:
            fail_count = int(raw_fails)
        except ValueError:
            fail_count = 0

        remaining = max(0, int(locked_until - now))
        locked = remaining > 0
        if not locked and locked_until > 0:
            self.db.set_user_setting("pin_locked_until", "0")
            self.db.set_user_setting("pin_fail_count", "0")
            fail_count = 0

        pin_set = self.is_pin_configured()
        if not pin_set:
            sec_state = "unconfigured"
            sec_label = "未设 PIN · 远程已安全锁定"
        elif locked:
            sec_state = "bruteforce_locked"
            sec_label = f"防爆破锁定中（剩余 {remaining}s）"
        else:
            sec_state = "unlocked"
            sec_label = "PIN 已就绪 · 远程保护中"

        return {
            "pin_configured": pin_set,
            "pin_locked": locked,
            "pin_lock_remaining_sec": remaining,
            "pin_fail_count": fail_count,
            "security_state": sec_state,
            "security_label": sec_label,
        }

    def set_remote_pin(self, new_pin: str) -> str:
        """校验并持久化保存新的远程安全 PIN（禁止弱口令与空格；保存即刻生效，旧 PIN 立刻作废）。"""
        clean = str(new_pin or "").strip()
        if len(clean) < 4 or len(clean) > 32:
            raise ValueError("远程安全 PIN 长度须为 4~32 位字符或数字")
        if any(ch.isspace() for ch in clean):
            raise ValueError("远程安全 PIN 不能包含空格或换行符")
        if clean.lower() in WEAK_PINS or len(set(clean)) == 1:
            raise ValueError("该 PIN 过于简单（如连续/重复数字或常见弱口令），请设定更具个人辨识度的 PIN")
        self.db.set_user_setting("remote_pin", clean)
        self.db.set_user_setting("pin_fail_count", "0")
        self.db.set_user_setting("pin_locked_until", "0")
        # 修改 PIN 后旧按钮一次性令牌立即作废
        self._action_tokens.clear()
        return clean

    def _record_pin_failure(self, *, now_ts: float | None = None) -> tuple[int, bool]:
        now = time.time() if now_ts is None else float(now_ts)
        fails = self.db.increment_user_setting("pin_fail_count", 1)
        triggered_lock = False
        if fails >= PIN_MAX_FAILURES:
            self.db.set_user_setting("pin_locked_until", str(now + PIN_LOCKOUT_SECONDS))
            triggered_lock = True
        return fails, triggered_lock

    def _reset_pin_failures(self) -> None:
        self.db.set_user_setting("pin_fail_count", "0")
        self.db.set_user_setting("pin_locked_until", "0")

    def _prune_action_tokens(self, now_ts: float | None = None) -> None:
        now = time.time() if now_ts is None else float(now_ts)
        expired = [tok for tok, meta in self._action_tokens.items() if float(meta.get("expires_at", 0)) <= now]
        for tok in expired:
            self._action_tokens.pop(tok, None)
        if len(self._action_tokens) > 300:
            oldest = sorted(self._action_tokens.items(), key=lambda item: float(item[1].get("expires_at", 0)))
            for tok, _ in oldest[: len(self._action_tokens) - 300]:
                self._action_tokens.pop(tok, None)

    def _issue_action_token(self, *, cmd_word: str, group_id: str, now_ts: float | None = None) -> str:
        now = time.time() if now_ts is None else float(now_ts)
        self._prune_action_tokens(now)
        token = f"act_{secrets.token_urlsafe(12)}"
        self._action_tokens[token] = {
            "cmd": str(cmd_word).strip(),
            "group_id": group_id,
            "expires_at": now + COMMAND_TTL_SECONDS,
        }
        return token

    def verify_and_consume_action_token(self, raw_msg: str, *, now_ts: float | None = None) -> tuple[bool, str]:
        """校验并一次性消费通知按钮颁发的一次性动作令牌（恒定时间比较、绑定指定指令、消费后同组失效）。"""
        now = time.time() if now_ts is None else float(now_ts)
        self._prune_action_tokens(now)
        text = str(raw_msg or "").strip()
        if not text or not self._action_tokens:
            return False, ""
        parts = text.split(None, 1)
        cand_tok = parts[0] if parts else ""
        if not cand_tok.startswith("act_"):
            return False, ""
        cand_bytes = cand_tok.encode("utf-8")
        matched_tok: str | None = None
        for stored_tok in list(self._action_tokens.keys()):
            if hmac.compare_digest(cand_bytes, stored_tok.encode("utf-8")) and matched_tok is None:
                matched_tok = stored_tok
        if matched_tok is None:
            return False, ""
        meta = self._action_tokens.get(matched_tok) or {}
        expected_cmd = str(meta.get("cmd") or "").strip()
        supplied_cmd = parts[1].strip() if len(parts) > 1 else ""
        if supplied_cmd and supplied_cmd != expected_cmd:
            return False, ""
        group_id = meta.get("group_id")
        if group_id:
            for tok in [t for t, m in self._action_tokens.items() if m.get("group_id") == group_id]:
                self._action_tokens.pop(tok, None)
        else:
            self._action_tokens.pop(matched_tok, None)
        return True, expected_cmd

    def verify_and_clean_pin(self, raw_msg: str) -> tuple[bool, str]:
        """
        校验消息任意位置是否包含作为独立词元出现的用户当前有效 PIN 码：
        - 按空白及中英文标点分词，拒绝数字/字母长串内部的弱子串误匹配（如订单号 2026739100）；
        - 全量扫描并使用 hmac.compare_digest 恒定时间比较；
        - 校验通过后仅剔除一次匹配词元并规范化空格。
        """
        lock_state = self.get_pin_lock_state()
        if not lock_state["pin_configured"] or lock_state["pin_locked"]:
            return False, ""
        current_pin = self.get_remote_pin()
        text = str(raw_msg or "").strip()
        if not current_pin or not text:
            return False, ""

        pin_bytes = current_pin.encode("utf-8")
        segments = re.split(r"([\s,，。；;：:！!？?()（）\[\]【】]+)", text)
        match_idx = -1
        for idx in range(0, len(segments), 2):
            token = segments[idx]
            if hmac.compare_digest(token.encode("utf-8"), pin_bytes) and match_idx < 0:
                match_idx = idx
        if match_idx < 0:
            return False, ""

        segments[match_idx] = ""
        cleaned = "".join(segments).strip()
        cleaned = " ".join(cleaned.split())
        return True, cleaned

    def get_public_status(self) -> dict[str, Any]:
        """仅返回脱敏后的运行状态与 PIN 安全状态（不含明文 PIN 与完整私有频道 URL）。"""
        pin_lock = self.get_pin_lock_state()
        return {
            "enabled": bool(self._config.get("enabled", True)),
            "out_topic_masked": _mask_topic(self._config["out_topic"]),
            "in_topic_masked": _mask_topic(self._config["in_topic"]),
            **pin_lock,
            "listener_running": bool(self._listener_task and not self._listener_task.done()),
            "listener_connected": self._listener_connected,
            "listener_error": self._listener_error,
            "intercepted_count": self._intercepted_count,
        }

    def get_pairing_info(self) -> dict[str, Any]:
        """返回双模式配对链接、纯本地高清二维码、脱敏 PIN 安全状态及监听状态（严禁返回明文 remote_pin）。"""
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
        pin_lock = self.get_pin_lock_state()
        pin_len = len(self.get_remote_pin())

        return {
            "enabled": bool(self._config.get("enabled", True)),
            "server_url": server_url,
            "is_public_server": _is_public_ntfy_server(server_url),
            "allow_public_attachments": bool(self._config.get("allow_public_attachments", False)),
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
            "remote_pin_masked": ("•" * pin_len) if pin_len else "",
            **pin_lock,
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
        out_topic: str | None = None,
        in_topic: str | None = None,
    ) -> dict[str, Any]:
        next_cfg = dict(self._config)
        if server_url is not None:
            next_cfg["server_url"] = _normalize_server_url(server_url)
        if enabled is not None:
            next_cfg["enabled"] = bool(enabled)
        if out_topic is not None and str(out_topic).strip():
            next_cfg["out_topic"] = _validate_topic_name(out_topic, "汇报推送频道名")
        if in_topic is not None and str(in_topic).strip():
            next_cfg["in_topic"] = _validate_topic_name(in_topic, "指令接收频道名")
        if next_cfg["out_topic"] == next_cfg["in_topic"]:
            raise ValueError("汇报频道与指令频道不能同名，否则会产生通知回环")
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

    def build_scene_actions(
        self,
        *,
        scene: str = "checkpoint_mid",
        in_url: str,
        custom_buttons: list[tuple[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        根据当前场景动态组装最多 3 个 http 动作按钮（前 2 个最相关 + 第 3 个固定为「跳过」）：
        - 未设定个人 PIN 时拒绝生成可执行按钮；
        - 为防止外发通知暴露用户永久 PIN，按钮请求体使用 15 分钟有效、绑定单条指令的一次性动作令牌（act_...）；
        - 统一开启 clear=True（点击即消）与 UTF-8 编码，兼容全平台 iOS/Android ntfy 客户端。
        """
        if not self.is_pin_configured():
            # 零硬编码安全锁定：未设定 PIN 时不生成可执行按钮，防止裸奔遥控
            return []

        raw_buttons: list[tuple[str, str]]
        if custom_buttons:
            trimmed = list(custom_buttons[:2])
            trimmed.append(("跳过", "跳过"))
            raw_buttons = trimmed[:3]
        else:
            raw_buttons = list(SCENE_BUTTON_MAP.get(scene, SCENE_BUTTON_MAP["checkpoint_mid"]))[:3]

        group_id = uuid.uuid4().hex[:12]
        actions: list[dict[str, Any]] = []
        for label, cmd_word in raw_buttons:
            act_token = self._issue_action_token(cmd_word=cmd_word, group_id=group_id)
            actions.append(
                {
                    "action": "http",
                    "label": str(label)[:24],
                    "url": in_url,
                    "method": "POST",
                    "headers": {"Content-Type": "text/plain; charset=utf-8"},
                    "body": f"{act_token} {cmd_word}",
                    "clear": True,
                }
            )
        return actions

    def build_notification_payload(
        self,
        *,
        title: str,
        message: str,
        task_id: str = "",
        include_actions: bool = True,
        scene: str = "checkpoint_mid",
        custom_buttons: list[tuple[str, str]] | None = None,
        priority: int = 4,
        max_len: int = 1200,
    ) -> dict[str, Any]:
        """组装发送至 ntfy 的 UTF-8 JSON 通知体（支持场景化动态 3 按钮弹窗与 <=1200 字简报正文）。"""
        server_url = self._config["server_url"].rstrip("/")
        out_topic = self._config["out_topic"]
        in_topic = self._config["in_topic"]
        in_url = f"{server_url}/{in_topic}"

        clean_msg = _redact_text_secrets(str(message or "").strip())
        if len(clean_msg) > max_len:
            clean_msg = clean_msg[: max_len - 3] + "..."

        payload: dict[str, Any] = {
            "topic": out_topic,
            "title": _redact_text_secrets(str(title or "AI 工作台进度通知").strip())[:80],
            "message": clean_msg or "任务状态已更新",
            "priority": priority,
        }

        if include_actions:
            actions = self.build_scene_actions(
                scene=scene,
                in_url=in_url,
                custom_buttons=custom_buttons,
            )
            if actions:
                payload["actions"] = actions
        return payload

    async def send_mobile_notification(
        self,
        *,
        title: str,
        message: str,
        task_id: str = "",
        include_actions: bool = True,
        scene: str = "checkpoint_mid",
        custom_buttons: list[tuple[str, str]] | None = None,
        priority: int = 4,
        max_len: int = 1200,
    ) -> dict[str, Any]:
        """电脑 -> 手机：推送 UTF-8 兼容的进度通知或场景化 3 按钮弹窗。"""
        if not self._config.get("enabled", True):
            return {"ok": False, "skipped": True, "message": "手机遥控推送当前已关闭"}

        server_url = self._config["server_url"].rstrip("/")
        payload = self.build_notification_payload(
            title=title,
            message=message,
            task_id=task_id,
            include_actions=include_actions,
            scene=scene,
            custom_buttons=custom_buttons,
            priority=priority,
            max_len=max_len,
        )

        if self.http_sender is not None:
            return await self.http_sender(server_url, payload)

        try:
            # 显式 ensure_ascii=False + UTF-8 bytes，确保带中文按钮的 JSON 在各平台 ntfy 服务端零乱码
            encoded_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(
                    server_url,
                    content=encoded_body,
                    headers={"Content-Type": "application/json; charset=utf-8"},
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
                "actions_count": len(payload.get("actions") or []),
            }
        except Exception as exc:
            logger.warning("发送 ntfy 通知失败: %s", exc)
            return {
                "ok": False,
                "message": f"无法连接到 ntfy 服务器（{exc.__class__.__name__}），请检查网络或自定义地址",
            }

    async def send_file_attachment(
        self,
        *,
        file_path: Path,
        title: str,
        message: str = "",
    ) -> dict[str, Any]:
        """电脑 -> 手机：当打包产物小于 15 MB 时通过 ntfy 原生附件直传手机。"""
        if not self._config.get("enabled", True):
            return {"ok": False, "skipped": True, "message": "手机推送当前已关闭"}
        target = Path(file_path)
        if not target.exists() or not target.is_file():
            return {"ok": False, "message": f"找不到待发送的产物文件：{target}"}

        size_bytes = target.stat().st_size
        if size_bytes >= MAX_NTFY_ATTACHMENT_BYTES:
            mb = size_bytes / (1024 * 1024)
            return {
                "ok": False,
                "oversize": True,
                "size_bytes": size_bytes,
                "message": f"成果压缩包体积 {mb:.2f} MB（已超过 15 MB 手机直传上限），请直接在电脑目录查看：{target}",
            }

        server_url = self._config["server_url"].rstrip("/")
        if _is_public_ntfy_server(server_url) and not bool(self._config.get("allow_public_attachments", False)):
            return {
                "ok": False,
                "blocked_public_server": True,
                "size_bytes": size_bytes,
                "message": (
                    f"安全拦截：当前连接公网 {server_url}（无端到端加密），默认禁止直接上传成果压缩包。"
                    f"请改用自建私有 ntfy 服务器，或在本地目录查看原件：{target}"
                ),
            }
        out_topic = self._config["out_topic"]
        upload_url = f"{server_url}/{out_topic}"
        safe_ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", target.name).strip("_") or "artifacts.zip"
        # HTTP 头按 RFC 2047/ASCII 安全编码，避免 httpx 因中文标题报 UnicodeEncodeError
        safe_title_hdr = f"=?utf-8?b?{base64.b64encode(title.encode('utf-8')).decode('ascii')}?="
        headers = {
            "Filename": safe_ascii_name,
            "Title": safe_title_hdr,
            "Priority": "4",
        }
        if message:
            headers["Message"] = f"=?utf-8?b?{base64.b64encode(message[:200].encode('utf-8')).decode('ascii')}?="

        raw_bytes = target.read_bytes()
        if self.attachment_sender is not None:
            return await self.attachment_sender(upload_url, raw_bytes, headers)

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.put(upload_url, content=raw_bytes, headers=headers)
            if resp.status_code >= 400:
                return {"ok": False, "status_code": resp.status_code, "message": f"附件直传失败（HTTP {resp.status_code}）"}
            return {
                "ok": True,
                "status_code": resp.status_code,
                "size_bytes": size_bytes,
                "filename": safe_ascii_name,
                "message": f"已将成果压缩包（{size_bytes / 1024:.1f} KB）直传至手机",
            }
        except Exception as exc:
            logger.warning("ntfy 附件直传失败: %s", exc)
            return {"ok": False, "message": f"附件直传失败（{exc.__class__.__name__}），原件已保存在：{target}"}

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

        # 安全铁律：JSON 控制分支与文本分支统一强校验 PIN / 一次性动作令牌，杜绝无 PIN 绕过
        lock_state = self.get_pin_lock_state(now_ts=current_ts)
        if not lock_state["pin_configured"]:
            self._intercepted_count += 1
            return {
                "accepted": False,
                "reason": "pin_not_configured",
                "message": "安全锁定：尚未在桌面端设定个人 PIN 码，已拒绝 JSON 远程控制指令",
            }
        if lock_state["pin_locked"]:
            self._intercepted_count += 1
            return {
                "accepted": False,
                "reason": "pin_locked",
                "remaining_sec": lock_state["pin_lock_remaining_sec"],
                "message": f"防爆破安全锁定中（剩余 {lock_state['pin_lock_remaining_sec']} 秒）",
            }
        if self.db.has_ntfy_cmd(cmd_id):
            return {
                "accepted": False,
                "reason": "duplicate",
                "cmd_id": cmd_id,
                "message": "重复指令已自动拦截（幂等防重放）",
            }

        supplied_pin = str(data.get("pin") or "").strip()
        supplied_token = str(data.get("action_token") or "").strip()
        auth_ok = False
        if supplied_token:
            ok_tok, _ = self.verify_and_consume_action_token(f"{supplied_token} {action}", now_ts=current_ts)
            auth_ok = ok_tok
        if not auth_ok and supplied_pin:
            auth_ok = hmac.compare_digest(supplied_pin.encode("utf-8"), self.get_remote_pin().encode("utf-8"))
        if not auth_ok:
            self._intercepted_count += 1
            fails, triggered_lock = self._record_pin_failure(now_ts=current_ts)
            return {
                "accepted": False,
                "reason": "pin_locked" if triggered_lock else "invalid_pin",
                "fail_count": fails,
                "message": "安全拦截：JSON 控制指令缺少有效 PIN 或动作令牌",
            }
        self._reset_pin_failures()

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
        处理手机 ntfy 发来的纯文本及动态 3 按钮远程指令（任意位置携带用户自主设定的安全 PIN）：
        - 未设定 PIN 时处于安全锁定态，一律拦截；
        - 连续 5 次输错 PIN 自动触发 5 分钟防爆破冷却锁定并告警；
        - 校验通过后剥离 PIN，交由全量 4 大类远程指令路由器执行。
        """
        lock_state = self.get_pin_lock_state()
        if not lock_state["pin_configured"]:
            self._intercepted_count += 1
            return {
                "accepted": False,
                "reason": "pin_not_configured",
                "message": "安全锁定：尚未在桌面端设定个人 PIN 码，已拒绝所有远程遥控指令",
            }
        if lock_state["pin_locked"]:
            self._intercepted_count += 1
            return {
                "accepted": False,
                "reason": "pin_locked",
                "remaining_sec": lock_state["pin_lock_remaining_sec"],
                "message": f"防爆破安全锁定中（剩余 {lock_state['pin_lock_remaining_sec']} 秒），请稍后再试或在桌面端重设 PIN",
            }

        if message_id:
            pre_cmd_id = f"txt_{message_id}"
            if self.db.has_ntfy_cmd(pre_cmd_id):
                return {"accepted": False, "reason": "duplicate", "cmd_id": pre_cmd_id, "message": "重复远程指令已拦截"}

        ok_pin, clean_text = self.verify_and_consume_action_token(raw_msg)
        if not ok_pin:
            ok_pin, clean_text = self.verify_and_clean_pin(raw_msg)
        if not ok_pin:
            self._intercepted_count += 1
            fails, triggered_lock = self._record_pin_failure()
            logger.info("[安全拦截] 收到无效 PIN 远程消息（连续失败 %d/%d 次）", fails, PIN_MAX_FAILURES)
            if triggered_lock:
                try:
                    await self.send_mobile_notification(
                        title="⚠️ 远程安全锁定告警",
                        message=f"检测到连续 {PIN_MAX_FAILURES} 次无效 PIN 尝试，远程遥控已自动锁定 {PIN_LOCKOUT_SECONDS // 60} 分钟。如需立即解除请在电脑端重新保存 PIN。",
                        include_actions=False,
                        priority=5,
                    )
                except Exception:
                    pass
                return {
                    "accepted": False,
                    "reason": "pin_locked",
                    "fail_count": fails,
                    "message": f"连续 {PIN_MAX_FAILURES} 次输错 PIN，远程遥控已安全锁定 {PIN_LOCKOUT_SECONDS // 60} 分钟",
                }
            return {
                "accepted": False,
                "reason": "invalid_pin",
                "fail_count": fails,
                "message": f"安全拦截：消息未包含有效的远程安全 PIN（已连续失败 {fails}/{PIN_MAX_FAILURES} 次）",
            }

        # PIN 校验通过 -> 清零防爆破计数
        self._reset_pin_failures()

        cmd_id = (
            f"txt_{message_id}"
            if message_id
            else f"txt_{hashlib.sha256(f'{raw_msg}:{int(time.time() // 10)}'.encode('utf-8')).hexdigest()[:16]}"
        )

        parsed = parse_remote_command(clean_text)

        # 1) 非派活控制类指令（侦察 / 验收 / 干预 / 交付）
        if parsed.category != "dispatch":
            if not self.db.record_ntfy_cmd_if_new(cmd_id, parsed.action):
                return {"accepted": False, "reason": "duplicate", "cmd_id": cmd_id, "message": "重复远程指令已拦截"}

            exec_detail: dict[str, Any] = {}
            if self.on_remote_command is not None:
                exec_detail = await self.on_remote_command(parsed, cmd_id)
            elif parsed.action in ("continue", "skip") and self.on_approve is not None:
                exec_detail = await self.on_approve("")
            elif parsed.action == "stop" and self.on_stop is not None:
                exec_detail = await self.on_stop("")
            else:
                exec_detail = {"ok": True, "message": f"已收到指令：{parsed.action}"}

            self._last_command_feedback = {
                "cmd_id": cmd_id,
                "category": parsed.category,
                "action": parsed.action,
                "action_label": f"手机指令 · {parsed.action}",
                "task_id": str(exec_detail.get("task_id") or ""),
                "received_at": datetime.now(timezone.utc).isoformat(),
                "result": exec_detail,
            }
            return {
                "accepted": True,
                "cmd_id": cmd_id,
                "category": parsed.category,
                "action": parsed.action,
                "argument": parsed.argument,
                "result": exec_detail,
            }

        # 2) 新任务派发（支持 | 分隔主需求与补充要求）
        prompt = parsed.argument
        extra = parsed.extra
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

        exec_detail = {}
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
                scene="checkpoint_mid",
                priority=4,
            )
        except Exception:
            pass

        self._last_command_feedback = {
            "cmd_id": cmd_id,
            "category": "dispatch",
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
            "category": "dispatch",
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

            base_sse = f"{self._config['server_url'].rstrip('/')}/{self._config['in_topic']}/sse"
            sse_url = f"{base_sse}?since={self._last_sse_id}" if self._last_sse_id else base_sse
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
                            evt_id = str(evt.get("id") or "").strip()
                            if evt_id:
                                self._last_sse_id = evt_id
                            if evt.get("event") != "message":
                                continue
                            msg_body = evt.get("message")
                            if msg_body:
                                try:
                                    await self.process_incoming_command(
                                        msg_body,
                                        message_id=evt_id or None,
                                    )
                                except Exception as cmd_exc:
                                    logger.warning("处理 ntfy 远程指令异常（已隔离，不影响长连接）: %s", cmd_exc)
                # 正常 EOF 断流也执行轻量退避，彻底避免热自旋重连风暴
                self._listener_connected = False
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    continue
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
