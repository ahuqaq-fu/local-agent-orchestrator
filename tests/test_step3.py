"""第 3 步验收测试：积木工作台、步骤审批开关持久化与 force-stop 强杀子进程树验证。"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import FRONTEND_DIR
from app.main import create_app


class Step3WorkbenchAndForceStopTests(unittest.IsolatedAsyncioTestCase):
    """验证积木工作台配置持久化、纯离线前端与紧急强制停止子进程。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lao_step3_")
        self.data_dir = Path(self._tmp.name) / "data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def _get_token(self, client: httpx.AsyncClient) -> str:
        resp = await client.get("/")
        self.assertEqual(resp.status_code, 200)
        m = re.search(r'<meta\s+name="dsh-token"\s+content="([^"]+)"', resp.text)
        self.assertIsNotNone(m)
        return m.group(1)

    async def test_1_workbench_slots_and_require_approval_persistence(self) -> None:
        app = create_app(data_dir=self.data_dir, force_fallback_vault=True)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            r_put = await client.put(
                "/api/workflows/slots",
                headers=headers,
                json={
                    "flow_id": "default",
                    "slots": [
                        {
                            "slot_id": "s1",
                            "step_order": 1,
                            "role_name": "方案拆解",
                            "bound_agent_id": None,
                            "required_capabilities": ["text"],
                            "skill_path": "skills_builtin/01_planner.md",
                            "require_approval": True,
                        },
                        {
                            "slot_id": "s2",
                            "step_order": 2,
                            "role_name": "终审交付",
                            "bound_agent_id": None,
                            "required_capabilities": ["text"],
                            "skill_path": "skills_builtin/03_reviewer.md",
                            "require_approval": False,
                        },
                    ],
                },
            )
            self.assertEqual(r_put.status_code, 200)
            slots = r_put.json()["slots"]
            self.assertEqual(len(slots), 2)
            self.assertTrue(slots[0]["require_approval"])
            self.assertFalse(slots[1]["require_approval"])

            r_get = await client.get("/api/workflows/default", headers=headers)
            self.assertEqual(r_get.status_code, 200)
            self.assertTrue(r_get.json()["slots"][0]["require_approval"])

    async def test_2_force_stop_kills_running_cli_subprocess(self) -> None:
        """验证运行中的耗时本地脚本任务在收到 force-stop 后立即终止并置为 stopped。"""
        slow_script = Path(self._tmp.name) / "slow_worker.py"
        slow_script.write_text(
            "import time\ntime.sleep(30)\nprint('should_not_finish')\n",
            encoding="utf-8",
        )

        app = create_app(data_dir=self.data_dir, force_fallback_vault=True)
        app.state.db.create_agent(
            agent_id="agent_slow_cli",
            display_name="耗时本地脚本",
            adapter_type="cli_mcp",
            endpoint_config={"command_path": str(slow_script), "timeout_sec": 45},
            capabilities=["text"],
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            await client.put(
                "/api/workflows/slots",
                headers=headers,
                json={
                    "flow_id": "default",
                    "slots": [
                        {
                            "slot_id": "slow_slot",
                            "step_order": 1,
                            "role_name": "长耗时本地执行",
                            "bound_agent_id": "agent_slow_cli",
                            "required_capabilities": ["text"],
                            "require_approval": False,
                        }
                    ],
                },
            )

            r_run = await client.post(
                "/api/tasks/run",
                headers=headers,
                json={"prompt": "运行耗时脚本等待强制停止"},
            )
            self.assertEqual(r_run.status_code, 202)
            task_id = r_run.json()["task_id"]

            # 等待进入运行状态
            await asyncio.sleep(0.25)
            r_stop = await client.post(f"/api/tasks/{task_id}/force-stop", headers=headers)
            self.assertEqual(r_stop.status_code, 200)
            self.assertTrue(r_stop.json()["ok"])

            r_detail = await client.get(f"/api/tasks/{task_id}", headers=headers)
            self.assertEqual(r_detail.status_code, 200)
            self.assertEqual(r_detail.json()["status"], "stopped")
            self.assertFalse(app.state.power_guard.is_preventing_sleep)

    async def test_3_workbench_frontend_offline_and_controls(self) -> None:
        html = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
        js = (FRONTEND_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("积木工作台", html)
        self.assertIn('id="forceStopTaskBtn">紧急停止</button>', html)
        self.assertIn("完成后需手机确认放行", js)
        self.assertNotRegex(html, r'(?:src|href)\s*=\s*["\']https?://')


if __name__ == "__main__":
    unittest.main(verbosity=2)
