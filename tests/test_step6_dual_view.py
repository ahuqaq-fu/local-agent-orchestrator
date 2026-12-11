"""第 6 步自动化验收测试：双视图持久化设置、流水线视图结构与大白话文案映射字典。"""

from __future__ import annotations

import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import FRONTEND_DIR
from app.main import create_app


class Step6DualViewAndSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="lao_step6_"))
        self.data_dir = self.tmp_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    async def _get_token(self, client: httpx.AsyncClient) -> str:
        r = await client.get("/")
        self.assertEqual(r.status_code, 200)
        m = re.search(r'<meta\s+name="dsh-token"\s+content="([^"]+)"', r.text)
        self.assertIsNotNone(m)
        return m.group(1)

    async def test_1_settings_table_default_and_persistence(self) -> None:
        """验证 settings 表自动创建、默认 view_mode='pipeline'、合法性校验与重启持久化。"""
        app1 = create_app(data_dir=self.data_dir, force_fallback_vault=True)
        self.assertIn("settings", set(app1.state.db.list_tables()))

        transport1 = httpx.ASGITransport(app=app1)
        async with httpx.AsyncClient(transport=transport1, base_url="http://127.0.0.1:12450") as client:
            # 未携带令牌应被安全门禁拦截
            r_unauth = await client.get("/api/settings")
            self.assertEqual(r_unauth.status_code, 401)

            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            r_get = await client.get("/api/settings", headers=headers)
            self.assertEqual(r_get.status_code, 200)
            self.assertEqual(r_get.json()["view_mode"], "pipeline")

            # 非法值应拒绝
            r_bad = await client.post("/api/settings", headers=headers, json={"view_mode": "hacker"})
            self.assertEqual(r_bad.status_code, 422)

            # 切换为 developer 并持久化
            r_set = await client.post("/api/settings", headers=headers, json={"view_mode": "developer"})
            self.assertEqual(r_set.status_code, 200)
            self.assertEqual(r_set.json()["view_mode"], "developer")

        # 模拟重启：全新应用实例读取同一 SQLite 文件，应保持 developer
        app2 = create_app(data_dir=self.data_dir, force_fallback_vault=True)
        transport2 = httpx.ASGITransport(app=app2)
        async with httpx.AsyncClient(transport=transport2, base_url="http://127.0.0.1:12450") as client2:
            token2 = await self._get_token(client2)
            r_reload = await client2.get("/api/settings", headers={"X-DSH-Token": token2})
            self.assertEqual(r_reload.status_code, 200)
            self.assertEqual(r_reload.json()["view_mode"], "developer")

    async def test_2_copy_mapping_and_dual_view_frontend(self) -> None:
        """验证文案映射字典、双视图节点、折叠黑匣子抽屉、快捷键与零外网 CDN 红线。"""
        html = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
        cm = (FRONTEND_DIR / "copy_mapping.js").read_text(encoding="utf-8")
        js = (FRONTEND_DIR / "app.js").read_text(encoding="utf-8")

        # 必须同时保留流水线视图与开发者看板
        self.assertIn('id="pipelineView"', html)
        self.assertIn('id="developerView"', html)
        self.assertIn('id="settingsModal"', html)
        pipeline, developer = html.split('id="developerView"', 1)
        for control in ("plPromptInput", "plHistoryPod", "plDeliverableMarkdown"):
            self.assertIn(f'id="{control}"', pipeline)
            self.assertNotIn(f'id="{control}"', developer)
        for control in ("devRawLogs", "devRawEnvelope", "devOpenTaskBtn", "agentList"):
            self.assertIn(f'id="{control}"', developer)
            self.assertNotIn(f'id="{control}"', pipeline)
        for removed in ("blackboxDrawer", "devHistoryPod", "taskPromptInput"):
            self.assertNotIn(f'id="{removed}"', html)
        self.assertIn("流水线视图（推荐）", html)
        self.assertIn("开发者看板（完整调试）", html)
        self.assertIn("Ctrl+Shift+D", html)
        self.assertNotRegex(html, r'(?:src|href)\s*=\s*["\']https?://')

        # 核对全套中文业务状态翻译字典与文案映射
        required_phrases = [
            "任务总管",
            "方案规划师（agy · 拆解与终审）",
            "现场施工员（自动执行）",
            "质检监工（dsh · 仅核对标准，无修改权）",
            "等待拆解",
            "正在施工",
            "DSH 质检核验中",
            "DSH 质检拦截（已打回重写）",
            "等待你拍板",
            "已验收归档",
            "节点限额冷却中",
            "一键派活",
            "拍板放行",
            "打回返工",
            "重跑这一步",
            "完工存档",
            "工序交接单",
            "交接单格式不规范，质检已自动退回重填",
            "权限拦截：该工具无权修改核心方案，已自动阻止",
            "任务进度已更新，系统已自动同步最新状态",
            "当前主力工具额度已满，正在为您自动切换备用工具",
        ]
        for phrase in required_phrases:
            self.assertIn(phrase, cm, f"copy_mapping.js 缺少文案：{phrase}")

        self.assertIn("/api/settings", js)
        self.assertIn("/api/ntfy/pin", js)
        self.assertIn("等待上一棒交卷", js)
        self.assertIn("已交卷", js)

    async def test_3_ntfy_remote_pin_text_dispatch_and_cmd_qr(self) -> None:
        """验证 ntfy 远程安全 PIN 持久化、任意位置 PIN 校验剔除、| 分隔补充要求、去重与发令二维码合法性。"""
        import base64
        import xml.etree.ElementTree as ET

        sent_pushes: list[dict[str, object]] = []

        async def mock_sender(url: str, payload: dict[str, object]) -> dict[str, object]:
            sent_pushes.append({"url": url, "payload": payload})
            return {"ok": True, "status_code": 200}

        app = create_app(
            data_dir=self.data_dir,
            force_fallback_vault=True,
            ntfy_http_sender=mock_sender,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            # 1. 零硬编码与脱敏原则：首次启动未设 PIN（安全锁定态），接口绝不返回明文 remote_pin
            r_pair = await client.get("/api/ntfy/pairing", headers=headers)
            self.assertEqual(r_pair.status_code, 200)
            info = r_pair.json()
            self.assertNotIn("remote_pin", info)
            self.assertEqual(info["remote_pin_masked"], "")
            self.assertFalse(info["pin_configured"])
            for k in ("https_qr", "deep_link_qr", "in_qr"):
                raw = base64.b64decode(info[k].split(",", 1)[1])
                root = ET.fromstring(raw)
                self.assertTrue(root.tag.endswith("svg"))

            # 2. PIN 少于 4 位应被拒绝
            r_short = await client.put("/api/ntfy/pin", headers=headers, json={"pin": "123"})
            self.assertEqual(r_short.status_code, 422)

            # 3. 更新为自定义 PIN 9966，返回体仍严格脱敏不回传明文
            r_ok = await client.put("/api/ntfy/pin", headers=headers, json={"pin": "9966"})
            self.assertEqual(r_ok.status_code, 200)
            self.assertNotIn("remote_pin", r_ok.json())
            self.assertTrue(r_ok.json()["pin_configured"])
            self.assertEqual(r_ok.json()["remote_pin_masked"], "••••")

        ntfy = app.state.ntfy
        # 4. 无 PIN 消息应被安全拦截
        res_bad = await ntfy.process_incoming_command("陌生人乱发的一条消息", message_id="m001")
        self.assertFalse(res_bad["accepted"])
        self.assertEqual(res_bad["reason"], "invalid_pin")

        # 5. 消息任意位置含 PIN + | 分隔补充要求 -> 正常派活并剔除 PIN
        dispatched: list[tuple[str, str]] = []

        async def capture_dispatch(prompt: str, extra: str) -> dict[str, object]:
            dispatched.append((prompt, extra))
            return {"ok": True, "task_id": "task_remote_01"}

        ntfy.on_dispatch = capture_dispatch
        res_good = await ntfy.process_incoming_command(
            "帮我写一份杭州攻略 9966 | 预算2000以内，列清单",
            message_id="m002",
        )
        self.assertTrue(res_good["accepted"])
        self.assertEqual(res_good["action"], "dispatch")
        self.assertEqual(dispatched, [("帮我写一份杭州攻略", "预算2000以内，列清单")])
        self.assertTrue(len(sent_pushes) >= 1)

        # 6. 同一 message_id 重复推送应被幂等拦截
        res_dup = await ntfy.process_incoming_command(
            "帮我写一份杭州攻略 9966 | 预算2000以内，列清单",
            message_id="m002",
        )
        self.assertFalse(res_dup["accepted"])
        self.assertEqual(res_dup["reason"], "duplicate")


if __name__ == "__main__":
    unittest.main(verbosity=2)
