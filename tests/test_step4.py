"""第 4 步全自动验收测试脚本（覆盖双模式二维码、手机按钮双向闭环、幂等防重放、过期拦截与只读目录权限分离）。"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.adapters.base import BaseAdapter, ExecuteResult, TestResult
from app.config import FRONTEND_DIR, resolve_data_dir
from app.database import Database
from app.main import create_app
from app.ntfy_service import NtfyService
from app.security import SecurityManager


class _MockStepAdapter(BaseAdapter):
    adapter_type = "official_api"

    def __init__(self, agent: dict[str, Any]) -> None:
        super().__init__(agent.get("endpoint_config") or {})
        self.agent = agent

    async def test_connection(self) -> TestResult:
        return TestResult(ok=True, latency_ms=2, message="OK", raw_preview="OK")

    async def execute(self, system_prompt: str, user_prompt: str) -> ExecuteResult:
        await asyncio.sleep(0.01)
        m = re.search(r"第 (\d+) 步岗位：【([^】]+)】", system_prompt)
        step_num = int(m.group(1)) if m else 1
        role = m.group(2) if m else "执行岗"
        return ExecuteResult(
            ok=True,
            output=json.dumps(
                {
                    "status": "success",
                    "summary": f"第 {step_num} 步（{role}）已完成产出",
                    "deliverable": f"交付物-{role}-step{step_num}",
                    "next_action": "continue",
                },
                ensure_ascii=False,
            ),
            latency_ms=8,
        )


class Step4AcceptanceTests(unittest.IsolatedAsyncioTestCase):
    """第 4 步：全平台手机扫码遥控与 Windows 权限分离打包验收测试。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lao_step4_")
        self.data_dir = Path(self._tmp.name) / "data"
        self.sent_notifications: list[tuple[str, dict[str, Any]]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def _fake_ntfy_sender(self, server_url: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.sent_notifications.append((server_url, payload))
        return {"ok": True, "status_code": 200, "message": "模拟推送成功"}

    def _make_app(self):
        return create_app(
            data_dir=self.data_dir,
            force_fallback_vault=True,
            adapter_factory=lambda agent, _k: _MockStepAdapter(agent),
            enable_ntfy_listener=False,
            ntfy_http_sender=self._fake_ntfy_sender,
        )

    async def _get_token(self, client: httpx.AsyncClient) -> str:
        resp = await client.get("/")
        self.assertEqual(resp.status_code, 200)
        m = re.search(r'<meta\s+name="dsh-token"\s+content="([^"]+)"', resp.text)
        self.assertIsNotNone(m)
        return m.group(1)

    async def _wait_status(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        task_id: str,
        target_statuses: set[str],
        timeout_sec: float = 5.0,
    ) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout_sec
        while asyncio.get_running_loop().time() < deadline:
            r = await client.get(f"/api/tasks/{task_id}", headers=headers)
            self.assertEqual(r.status_code, 200)
            data = r.json()
            if data["status"] in target_statuses:
                return data
            await asyncio.sleep(0.025)
        self.fail(f"任务 {task_id} 未在 {timeout_sec}s 内进入状态 {target_statuses}")

    # 1. 双模式链接与纯本地二维码生成 + 收发频道严格分离验证
    async def test_1_dual_mode_links_offline_qr_and_topic_isolation(self) -> None:
        app = self._make_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            r_pair = await client.get("/api/ntfy/pairing", headers=headers)
            self.assertEqual(r_pair.status_code, 200)
            info = r_pair.json()

            # 收发双频道严格分离且带高强度随机串
            self.assertTrue(info["out_topic"].startswith("dsh-out-"))
            self.assertTrue(info["in_topic"].startswith("dsh-in-"))
            self.assertNotEqual(info["out_topic"], info["in_topic"])
            self.assertGreaterEqual(len(info["out_topic"]), 28)

            # 双模式链接格式准确
            self.assertEqual(info["https_url"], f"https://ntfy.sh/{info['out_topic']}")
            self.assertEqual(info["deep_link"], f"ntfy://ntfy.sh/{info['out_topic']}?display=AI工作台")

            # 本地生成有效 SVG 二维码（零外部接口）
            for qr_key in ("https_qr", "deep_link_qr"):
                data_url = info[qr_key]
                self.assertTrue(data_url.startswith("data:image/svg+xml;base64,"))
                decoded = base64.b64decode(data_url.split(",", 1)[1]).decode("utf-8")
                self.assertIn("<svg", decoded)

            # 设定个人 PIN 后，测试推送包含动态 3 按钮（第 3 个固定为「跳过」，开启 clear=True）且回传到 in_topic
            r_pin = await client.put("/api/ntfy/pin", headers=headers, json={"pin": "a7K9"})
            self.assertEqual(r_pin.status_code, 200)
            r_test = await client.post("/api/ntfy/test", headers=headers)
            self.assertEqual(r_test.status_code, 200)
            self.assertTrue(r_test.json()["ok"])
            self.assertEqual(len(self.sent_notifications), 1)
            _url, payload = self.sent_notifications[-1]
            self.assertEqual(payload["topic"], info["out_topic"])
            labels = [a["label"] for a in payload["actions"]]
            self.assertEqual(len(labels), 3)
            self.assertEqual(labels[-1], "跳过")
            for act in payload["actions"]:
                self.assertEqual(act["url"], f"https://ntfy.sh/{info['in_topic']}")
                self.assertTrue(act["clear"])
                self.assertNotIn("a7K9", act["body"])
                self.assertTrue(act["body"].startswith("act_"))

            # 重置频道立即作废旧频道
            r_reset = await client.post("/api/ntfy/reset", headers=headers)
            self.assertEqual(r_reset.status_code, 200)
            new_info = r_reset.json()
            self.assertNotEqual(new_info["out_topic"], info["out_topic"])
            self.assertNotEqual(new_info["in_topic"], info["in_topic"])

    # 2. 手机按钮双向闭环（审批放行 + 幂等防重放 + 立即停止强杀）
    async def test_2_mobile_approval_idempotency_and_stop_command(self) -> None:
        app = self._make_app()
        app.state.db.create_agent(
            agent_id="agent_m1",
            display_name="主力模型",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "m"},
            capabilities=["text"],
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            # 配置 2 步流程：第 1 步开启 require_approval
            await client.put(
                "/api/workflows/slots",
                headers=headers,
                json={
                    "flow_id": "default",
                    "slots": [
                        {
                            "slot_id": "slot_a1",
                            "step_order": 1,
                            "role_name": "初稿生成",
                            "bound_agent_id": "agent_m1",
                            "required_capabilities": ["text"],
                            "skill_path": "skills_builtin/01_planner.md",
                            "require_approval": True,
                        },
                        {
                            "slot_id": "slot_a2",
                            "step_order": 2,
                            "role_name": "终审输出",
                            "bound_agent_id": "agent_m1",
                            "required_capabilities": ["text"],
                            "skill_path": "skills_builtin/03_reviewer.md",
                            "require_approval": False,
                        },
                    ],
                },
            )

            # 先设定个人 PIN（零硬编码安全锁定）
            await client.put("/api/ntfy/pin", headers=headers, json={"pin": "p9X4"})

            # 2.1 启动任务 -> 挂起在 waiting_approval -> 检查防休眠已开启 & 已向手机发动态 3 按钮通知
            r_run = await client.post(
                "/api/tasks/run",
                headers=headers,
                json={"prompt": "需要手机确认放行的演示任务"},
            )
            task_id = r_run.json()["task_id"]
            waiting = await self._wait_status(client, headers, task_id, {"waiting_approval"})
            self.assertEqual(len(waiting["step_results"]), 1)
            self.assertTrue(app.state.power_guard.is_preventing_sleep)
            self.assertGreaterEqual(len(self.sent_notifications), 1)

            # 提取通知第 3 按钮（固定为「跳过」，使用一次性动作令牌且 clear=True，不泄露永久 PIN）
            last_actions = self.sent_notifications[-1][1]["actions"]
            self.assertEqual(len(last_actions), 3)
            self.assertEqual(last_actions[2]["label"], "跳过")
            self.assertTrue(last_actions[2]["clear"])
            skip_body = last_actions[2]["body"]
            self.assertNotIn("p9X4", skip_body)
            self.assertTrue(skip_body.startswith("act_"))

            # 2.2 模拟手机端连续发送两次完全相同的 message_id（模拟断网重传）
            res_first = await app.state.ntfy.process_incoming_command(skip_body, message_id="msg_skip_001")
            res_second = await app.state.ntfy.process_incoming_command(skip_body, message_id="msg_skip_001")
            self.assertTrue(res_first["accepted"], res_first)
            self.assertFalse(res_second["accepted"])
            self.assertEqual(res_second["reason"], "duplicate")

            # 验证数据库 ntfy_cmd_history 仅记录 1 次该 cmd_id
            history = app.state.db.list_ntfy_cmd_history()
            matching = [h for h in history if h["cmd_id"] == res_first["cmd_id"]]
            self.assertEqual(len(matching), 1)

            # 验证任务顺利跳过卡点完成，全部 2 步完成且防休眠已释放
            completed = await self._wait_status(client, headers, task_id, {"completed"})
            self.assertEqual(len(completed["step_results"]), 2)
            self.assertFalse(app.state.power_guard.is_preventing_sleep)

            # 2.3 启动第 2 个任务 -> 挂起后模拟手机发送「PIN + 停止」 -> 强制终止
            r_run2 = await client.post(
                "/api/tasks/run",
                headers=headers,
                json={"prompt": "测试手机立即停止任务"},
            )
            task_id2 = r_run2.json()["task_id"]
            await self._wait_status(client, headers, task_id2, {"waiting_approval"})
            stop_res = await app.state.ntfy.process_incoming_command("p9X4 停止", message_id="msg_stop_002")
            self.assertTrue(stop_res["accepted"], stop_res)

            stopped = await self._wait_status(client, headers, task_id2, {"stopped"})
            self.assertEqual(stopped["status"], "stopped")
            self.assertEqual(len(stopped["step_results"]), 1)
            self.assertFalse(app.state.power_guard.is_preventing_sleep)

    # 3. 超过 15 分钟的过期按钮指令拦截验证
    async def test_3_expired_command_rejected(self) -> None:
        app = self._make_app()
        stale_cmd = {
            "cmd_id": "cmd-expired-30min-ago",
            "action": "approve",
            "task_id": "task_dummy",
            "ts": int(time.time()) - 30 * 60,  # 30 分钟前
        }
        res = await app.state.ntfy.process_incoming_command(stale_cmd)
        self.assertFalse(res["accepted"])
        self.assertEqual(res["reason"], "expired")
        # 过期指令不得入库也不得执行
        ids = {h["cmd_id"] for h in app.state.db.list_ntfy_cmd_history()}
        self.assertNotIn("cmd-expired-30min-ago", ids)

    # 4. 只读安装目录（模拟 Program Files）与中文空格路径兼容性验证
    async def test_4_readonly_install_dir_and_chinese_path_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="程序 安装 只读_") as ro_root, tempfile.TemporaryDirectory(
            prefix="用户 中文 数据_"
        ) as user_local_root:
            ro_path = Path(ro_root) / "Program Files" / "本地 AI 编排引擎"
            ro_path.mkdir(parents=True, exist_ok=True)
            cn_localappdata = Path(user_local_root) / "张三 本地数据 目录"

            # 4.1 模拟正式冻结打包版（sys.frozen=True）自动落入 %LOCALAPPDATA%\LocalAgentOrchestrator\data
            frozen_data = resolve_data_dir(
                base_dir=ro_path,
                is_frozen=True,
                localappdata=cn_localappdata,
            )
            expected = (cn_localappdata / "LocalAgentOrchestrator" / "data").resolve()
            self.assertEqual(frozen_data, expected)
            self.assertTrue(frozen_data.exists())

            # 4.2 模拟非冻结但根目录只读时自动回落至用户可写目录
            with patch("app.config._is_dir_writable", return_value=False):
                ro_fallback = resolve_data_dir(
                    base_dir=ro_path,
                    is_frozen=False,
                    localappdata=cn_localappdata,
                )
            self.assertEqual(ro_fallback, expected)

            # 在含中文与空格的用户数据目录完整初始化 DB、安全令牌与 ntfy 配置零报错
            db = Database(frozen_data / "pipeline.db")
            sec = SecurityManager(frozen_data, force_fallback_vault=True)
            ntfy = NtfyService(frozen_data, db)
            self.assertEqual(db.get_journal_mode(), "wal")
            self.assertTrue((frozen_data / ".dsh_security.json").exists())
            self.assertTrue((frozen_data / "ntfy_config.json").exists())
            self.assertTrue(len(sec.token) >= 24)
            self.assertTrue(ntfy.get_pairing_info()["https_url"].startswith("https://"))

    # 5. 前端手机弹窗精准文案、零外部 CDN 与 Windows --onedir 打包规范校验
    async def test_5_frontend_copy_and_onedir_build_script(self) -> None:
        html = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn("手机扫码遥控", html)
        self.assertIn("通用扫码（推荐）", html)
        self.assertIn("客户端直达扫码", html)
        self.assertIn("适合：所有手机（iPhone / 安卓通用）及未安装 App 的用户", html)
        self.assertIn("适合：已安装 ntfy 客户端、希望跳过浏览器一步唤醒软件的用户", html)
        self.assertIn("请使用手机自带相机扫码（微信扫一扫会拦截链接）", html)
        self.assertIn("直接唤起 App", html)
        self.assertNotRegex(html, r'(?:src|href)\s*=\s*["\']https?://')

        build_py = (PROJECT_ROOT / "build" / "build_windows.py").read_text(encoding="utf-8")
        self.assertIn('"--onedir"', build_py)
        self.assertNotIn('"--onefile"', build_py)
        iss = (PROJECT_ROOT / "build" / "installer.iss").read_text(encoding="utf-8")
        self.assertIn("mobirail.exe", iss)


if __name__ == "__main__":
    unittest.main(verbosity=2)
