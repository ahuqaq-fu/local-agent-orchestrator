"""第 1 步全自动验收测试脚本（覆盖 6 大核心验收指标 + 纯离线前端校验）。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.adapters.local_http import LocalHttpAdapter
from app.config import FRONTEND_DIR
from app.error_translator import translate_exception, translate_http_error
from app.main import create_app


class Step1AcceptanceTests(unittest.IsolatedAsyncioTestCase):
    """第 1 步：纯本地合规底座与【连接中心】全自动验收测试。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lao_step1_")
        self.data_dir = Path(self._tmp.name) / "data"
        self.app = create_app(data_dir=self.data_dir, force_fallback_vault=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _client(self) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.app)
        return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450")

    async def _fetch_injected_token(self, client: httpx.AsyncClient) -> str:
        resp = await client.get("/")
        self.assertEqual(resp.status_code, 200)
        m = re.search(r'<meta\s+name="dsh-token"\s+content="([^"]+)"', resp.text)
        self.assertIsNotNone(m, "GET / 返回的 HTML 中未找到自动注入的 dsh-token meta 标签")
        return m.group(1)

    # 1. 数据库 WAL 与 5 张核心表建表验证
    async def test_1_database_wal_and_five_tables(self) -> None:
        db = self.app.state.db
        self.assertEqual(db.get_journal_mode(), "wal", "SQLite 未启用 WAL 模式")
        tables = set(db.list_tables())
        expected = {
            "agent_registry",
            "workflow_slots",
            "task_envelopes",
            "execution_logs",
            "ntfy_cmd_history",
        }
        self.assertTrue(
            expected.issubset(tables),
            f"缺少核心表：{expected - tables}",
        )

    # 2. 安全门禁拦截与 GET / 自动注入令牌验证
    async def test_2_security_gate_and_token_injection(self) -> None:
        async with self._client() as client:
            # 不带令牌 -> 401
            r_missing = await client.get("/api/agents")
            self.assertEqual(r_missing.status_code, 401)
            self.assertIn("本地安全令牌无效", r_missing.json().get("detail", ""))

            # 错误令牌 -> 401
            r_wrong = await client.get("/api/agents", headers={"X-DSH-Token": "wrong-token-123"})
            self.assertEqual(r_wrong.status_code, 401)

            # 从 GET / 提取后端自动注入的合法令牌并验证可访问
            token = await self._fetch_injected_token(client)
            self.assertTrue(len(token) >= 24)
            self.assertEqual(token, self.app.state.security.token)

            r_ok = await client.get("/api/agents", headers={"X-DSH-Token": token})
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.json()["total"], 0)

    # 3. 无限扩展注册 3 种插座类型 + 能力标签筛选 + 启停 + 单点测试 + 删除
    async def test_3_multi_adapter_crud_filter_and_toggle(self) -> None:
        demo_py = Path(self._tmp.name) / "demo_tool.py"
        demo_py.write_text('import sys\nprint("demo-cli v1.0", " ".join(sys.argv[1:]))\n', encoding="utf-8")

        async with self._client() as client:
            token = await self._fetch_injected_token(client)
            headers = {"X-DSH-Token": token}

            # 3.1 注册 official_api
            r1 = await client.post(
                "/api/agents",
                headers=headers,
                json={
                    "display_name": "DeepSeek 推理助手",
                    "adapter_type": "official_api",
                    "endpoint_config": {
                        "base_url": "https://api.deepseek.com/v1",
                        "model_name": "deepseek-chat",
                        "timeout_sec": 45,
                    },
                    "api_key": "sk-test-official-0001",
                    "capabilities": ["text", "reasoning", "coding"],
                },
            )
            self.assertEqual(r1.status_code, 201, r1.text)
            a1 = r1.json()

            # 3.2 注册 local_http
            r2 = await client.post(
                "/api/agents",
                headers=headers,
                json={
                    "display_name": "Ollama 本地大模型",
                    "adapter_type": "local_http",
                    "endpoint_config": {
                        "base_url": "http://127.0.0.1:11434",
                        "timeout_sec": 15,
                    },
                    "capabilities": ["text", "vision"],
                },
            )
            self.assertEqual(r2.status_code, 201, r2.text)
            a2 = r2.json()

            # 3.3 注册 cli_mcp
            r3 = await client.post(
                "/api/agents",
                headers=headers,
                json={
                    "display_name": "本地演示脚本",
                    "adapter_type": "cli_mcp",
                    "endpoint_config": {
                        "command_path": str(demo_py),
                        "args": ["--version"],
                        "timeout_sec": 20,
                    },
                    "capabilities": ["desktop", "coding"],
                },
            )
            self.assertEqual(r3.status_code, 201, r3.text)
            a3 = r3.json()

            # 测试 cli_mcp 连通性（真实子进程无 shell=True 执行）
            r_test = await client.post(f"/api/agents/{a3['agent_id']}/test", headers=headers)
            self.assertEqual(r_test.status_code, 200)
            test_data = r_test.json()
            self.assertTrue(test_data["ok"], test_data)
            self.assertIn("demo-cli v1.0", test_data["raw_preview"])

            # 全量列表校验
            r_all = await client.get("/api/agents", headers=headers)
            self.assertEqual(r_all.json()["total"], 3)
            self.assertEqual(r_all.json()["tested_ok_count"], 1)

            # 按能力标签筛选
            r_coding = await client.get("/api/agents?capability=coding", headers=headers)
            coding_ids = {x["agent_id"] for x in r_coding.json()["agents"]}
            self.assertEqual(coding_ids, {a1["agent_id"], a3["agent_id"]})

            r_vision = await client.get("/api/agents?capability=vision", headers=headers)
            self.assertEqual([x["agent_id"] for x in r_vision.json()["agents"]], [a2["agent_id"]])

            # 启用 / 停用状态切换
            r_dis = await client.patch(
                f"/api/agents/{a2['agent_id']}/status",
                headers=headers,
                json={"status": "disabled"},
            )
            self.assertEqual(r_dis.status_code, 200)
            self.assertEqual(r_dis.json()["status"], "disabled")

            r_en = await client.patch(
                f"/api/agents/{a2['agent_id']}/status",
                headers=headers,
                json={"status": "idle"},
            )
            self.assertEqual(r_en.json()["status"], "idle")

            # 删除验证
            r_del = await client.delete(f"/api/agents/{a2['agent_id']}", headers=headers)
            self.assertEqual(r_del.status_code, 200)
            r_after = await client.get("/api/agents", headers=headers)
            self.assertEqual(r_after.json()["total"], 2)

    # 4. BYOK 密钥防泄露验证（SQLite 绝不存明文 + 安全模块可还原 + 删除清理）
    async def test_4_secret_never_stored_in_sqlite_and_roundtrips(self) -> None:
        secret_key = "sk-NEVER-APPEAR-IN-SQLITE-9876543210-XYZ"
        async with self._client() as client:
            token = await self._fetch_injected_token(client)
            headers = {"X-DSH-Token": token}

            resp = await client.post(
                "/api/agents",
                headers=headers,
                json={
                    "display_name": "千问测试模型",
                    "adapter_type": "official_api",
                    "endpoint_config": {
                        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                        "model_name": "qwen-plus",
                    },
                    "api_key": secret_key,
                    "capabilities": ["text"],
                },
            )
            self.assertEqual(resp.status_code, 201)
            created = resp.json()
            key_ref = created["key_ref"]
            self.assertTrue(key_ref)
            self.assertNotIn(secret_key, json.dumps(created))

            # 直接读取 SQLite 数据库文件与 WAL 文件原始字节，断言绝无明文密钥
            db_path = self.data_dir / "pipeline.db"
            for candidate in [db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")]:
                if candidate.exists():
                    raw_bytes = candidate.read_bytes()
                    self.assertNotIn(
                        secret_key.encode("utf-8"),
                        raw_bytes,
                        f"发现明文 API Key 泄露于 {candidate.name}",
                    )

            # 直接查表字段校验
            conn = sqlite3.connect(str(db_path))
            try:
                rows = conn.execute("SELECT * FROM agent_registry").fetchall()
                self.assertNotIn(secret_key, repr(rows))
            finally:
                conn.close()

            # 安全模块能正确解密还原原始密钥
            restored = self.app.state.security.get_secret(key_ref)
            self.assertEqual(restored, secret_key)

            # 删除 Agent 后密钥同步清理
            del_resp = await client.delete(f"/api/agents/{created['agent_id']}", headers=headers)
            self.assertEqual(del_resp.status_code, 200)
            self.assertIsNone(self.app.state.security.get_secret(key_ref))

    # 5. 合规边界（禁止外部 local_http）与大白话报错翻译验证
    async def test_5_compliance_boundary_and_error_translation(self) -> None:
        # 5.1 local_http 适配器直接拒绝外部地址
        adapter = LocalHttpAdapter({"base_url": "https://example.com:8080"})
        res = await adapter.test_connection()
        self.assertFalse(res.ok)
        self.assertIn("仅允许连接本机 127.0.0.1 服务", res.message)

        # 5.2 API 创建接口也拦截外部地址
        async with self._client() as client:
            token = await self._fetch_injected_token(client)
            r_bad = await client.post(
                "/api/agents",
                headers={"X-DSH-Token": token},
                json={
                    "display_name": "违规外部地址",
                    "adapter_type": "local_http",
                    "endpoint_config": {"base_url": "http://8.8.8.8:8080"},
                    "capabilities": ["text"],
                },
            )
            self.assertEqual(r_bad.status_code, 400)
            self.assertIn("127.0.0.1", r_bad.json()["detail"])

        # 5.3 报错翻译器全覆盖验证
        self.assertIn("密钥无效", translate_http_error(401))
        self.assertIn("密钥无效", translate_http_error(403))
        self.assertIn("余额不足", translate_http_error(402))
        self.assertIn("余额不足", translate_http_error(400, '{"error":"insufficient_quota"}'))
        self.assertIn("接口地址或模型名称", translate_http_error(404))
        self.assertIn("频率限制", translate_http_error(429))
        self.assertIn("无法连接到目标服务", translate_exception(httpx.ConnectError("refused")))
        self.assertIn("连接超时", translate_exception(httpx.ReadTimeout("timeout")))
        self.assertIn("连接超时", translate_exception(asyncio.TimeoutError()))
        self.assertIn("找不到指定的本地程序文件", translate_exception(FileNotFoundError("no file")))

    # 6. Windows 中文与空格路径兼容性 + 前端零外部 CDN 校验
    async def test_6_chinese_space_path_and_offline_frontend(self) -> None:
        with tempfile.TemporaryDirectory(prefix="中文 路径 测试_") as base_tmp:
            cn_data_dir = Path(base_tmp) / "张三 桌面" / "新文件夹 编排数据"
            cn_app = create_app(data_dir=cn_data_dir, force_fallback_vault=True)

            # 在含中文与空格路径下创建脚本并测试执行
            cn_script = cn_data_dir / "中文 测试脚本.py"
            cn_script.write_text('print("中文路径测试成功")\n', encoding="utf-8")

            transport = httpx.ASGITransport(app=cn_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
                r_home = await client.get("/")
                self.assertEqual(r_home.status_code, 200)
                m = re.search(r'<meta\s+name="dsh-token"\s+content="([^"]+)"', r_home.text)
                self.assertIsNotNone(m)
                headers = {"X-DSH-Token": m.group(1)}

                r_create = await client.post(
                    "/api/agents",
                    headers=headers,
                    json={
                        "display_name": "中文路径脚本工具",
                        "adapter_type": "cli_mcp",
                        "endpoint_config": {
                            "command_path": str(cn_script),
                            "args": ["--ok"],
                        },
                        "capabilities": ["desktop"],
                    },
                )
                self.assertEqual(r_create.status_code, 201)
                agent_id = r_create.json()["agent_id"]

                r_test = await client.post(f"/api/agents/{agent_id}/test", headers=headers)
                self.assertEqual(r_test.status_code, 200)
                self.assertTrue(r_test.json()["ok"], r_test.json())

            self.assertTrue((cn_data_dir / "pipeline.db").exists())
            self.assertTrue((cn_data_dir / ".dsh_security.json").exists())

        # 额外校验前端 100% 离线，不包含任何外部 CDN 引用
        for fname in ("index.html", "style.css", "app.js"):
            content = (FRONTEND_DIR / fname).read_text(encoding="utf-8")
            self.assertNotRegex(
                content,
                r'(?:src|href)\s*=\s*["\']https?://',
                f"前端文件 {fname} 禁止引用外部 CDN 链接",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
