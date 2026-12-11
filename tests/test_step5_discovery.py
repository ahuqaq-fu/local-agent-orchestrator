"""第 5 步升级自动化验收测试：全模型一键发现、dsh/WorkBuddy 专属识别、云端模型拉取与 .cmd 解析。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.adapters.cli_mcp import CliMcpAdapter, resolve_cli_executable
from app.config import FRONTEND_DIR, VENDOR_PRESETS
from app.main import create_app
from app.scanner import discover_local_tools, fetch_cloud_models


class Step5DiscoveryAndBatchCenterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="lao_step5_"))
        self.data_dir = self.tmp_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    async def _get_token(self, client: httpx.AsyncClient) -> str:
        r = await client.get("/")
        self.assertEqual(r.status_code, 200)
        import re

        m = re.search(r'<meta\s+name="dsh-token"\s+content="([^"]+)"', r.text)
        self.assertIsNotNone(m)
        return m.group(1)

    async def test_1_cmd_short_command_resolution_and_execution(self) -> None:
        """验证 .cmd 短命令自动解析并通过 cmd.exe /d /c + 强制 stdin 安全执行（杜绝命令行元字符注入）。"""
        bin_dir = self.tmp_dir / "fake_npm"
        bin_dir.mkdir(parents=True, exist_ok=True)
        cmd_file = bin_dir / "mockcli.cmd"
        # 从 stdin 读取提示词并原样回显，同时校验 argv 中未拼入动态 prompt
        cmd_file.write_text("@echo off\r\necho MOCK_CMD_OK\r\nmore\r\n", encoding="utf-8")

        resolved = resolve_cli_executable("mockcli", extra_dirs=[bin_dir])
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.name.lower(), "mockcli.cmd")

        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{old_path}"
        try:
            adapter = CliMcpAdapter(
                {
                    "command_path": "mockcli",
                    "args": ["-p", "{prompt}"],
                    "timeout_sec": 15,
                }
            )
            res = await adapter.execute("", "HELLO_PIPELINE & echo SAFE_LITERAL")
            self.assertTrue(res.ok, res.error_message)
            self.assertIn("MOCK_CMD_OK", res.output)
            self.assertIn("HELLO_PIPELINE & echo SAFE_LITERAL", res.output)
        finally:
            os.environ["PATH"] = old_path

    async def test_2_discover_local_dsh_workbuddy_clis_and_ollama(self) -> None:
        """验证 discover_local_tools 同时识别 dsh、WorkBuddy、官方 CLI 与 Ollama/LM Studio 模型。"""
        fake_dir = self.tmp_dir / "tools_dir"
        fake_dir.mkdir(parents=True, exist_ok=True)
        (fake_dir / "dsh.py").write_text("print('dsh ok')\n", encoding="utf-8")
        (fake_dir / "workbuddy.cmd").write_text("@echo off\r\necho wb\r\n", encoding="utf-8")
        (fake_dir / "claude.cmd").write_text("@echo off\r\necho claude\r\n", encoding="utf-8")

        def mock_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/api/tags"):
                return httpx.Response(
                    200,
                    json={"models": [{"name": "qwen2.5:7b"}, {"name": "deepseek-r1:8b"}]},
                )
            if url.endswith("/v1/models"):
                return httpx.Response(
                    200,
                    json={"data": [{"id": "lmstudio-llama-3.2"}]},
                )
            return httpx.Response(404)

        transport = httpx.MockTransport(mock_handler)
        result = await discover_local_tools(
            existing_agents=[],
            extra_search_dirs=[fake_dir],
            extra_cli_dirs=[fake_dir],
            http_transport=transport,
            port_timeout_sec=0.1,
        )

        # 板块 B：dsh 与 WorkBuddy 专属识别及职责约束校验
        dedicated = result["dedicated_tools"]
        dsh_item = next((x for x in dedicated if x["id"] == "dedicated_dsh"), None)
        wb_item = next((x for x in dedicated if x["id"] == "dedicated_workbuddy"), None)
        self.assertIsNotNone(dsh_item)
        self.assertEqual(dsh_item["display_name"], "dsh（流程校验与状态汇报）")
        self.assertEqual(dsh_item["capabilities"], ["text", "routing", "reporting"])
        self.assertEqual(dsh_item["endpoint_config"]["timeout_sec"], 60)

        self.assertIsNotNone(wb_item)
        self.assertEqual(wb_item["display_name"], "WorkBuddy（本地执行助手）")
        self.assertEqual(wb_item["capabilities"], ["text", "coding", "desktop"])
        self.assertEqual(wb_item["endpoint_config"]["timeout_sec"], 120)

        # 板块 A：官方 CLI 识别
        clis = result["official_clis"]
        claude_item = next((x for x in clis if x["command"] == "claude"), None)
        self.assertIsNotNone(claude_item)
        self.assertEqual(claude_item["capabilities"], ["text", "reasoning", "coding"])
        self.assertEqual(claude_item["endpoint_config"]["timeout_sec"], 120)

        # 板块 C：Ollama 与 LM Studio 模型清单
        local_models = result["local_models"]
        model_names = {m["endpoint_config"]["model_name"] for m in local_models}
        self.assertIn("qwen2.5:7b", model_names)
        self.assertIn("deepseek-r1:8b", model_names)
        self.assertIn("lmstudio-llama-3.2", model_names)

    async def test_3_fetch_cloud_models_openai_gemini_and_error_translation(self) -> None:
        """验证云端模型拉取同时兼容 OpenAI 与 Gemini 格式，且 401 返回大白话中文提示。"""
        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("authorization", "")
            if "bad-key" in auth:
                return httpx.Response(401, json={"error": {"message": "Invalid API key"}})
            if "generativelanguage.googleapis.com" in str(request.url):
                return httpx.Response(
                    200,
                    json={
                        "models": [
                            {"name": "models/gemini-2.5-pro"},
                            {"name": "models/gemini-2.5-flash"},
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={"data": [{"id": "gpt-4o"}, {"id": "deepseek-chat"}, {"id": "claude-3-7-sonnet"}]},
            )

        transport = httpx.MockTransport(handler)

        res_openai = await fetch_cloud_models(
            "https://api.openai.com/v1", api_key="sk-good", http_transport=transport
        )
        self.assertTrue(res_openai["ok"])
        self.assertEqual(res_openai["models"], ["claude-3-7-sonnet", "deepseek-chat", "gpt-4o"])

        res_gemini = await fetch_cloud_models(
            "https://generativelanguage.googleapis.com/v1beta/openai/",
            api_key="AIza-good",
            http_transport=transport,
        )
        self.assertTrue(res_gemini["ok"])
        self.assertEqual(res_gemini["models"], ["gemini-2.5-flash", "gemini-2.5-pro"])

        res_err = await fetch_cloud_models(
            "https://api.openai.com/v1", api_key="bad-key", http_transport=transport
        )
        self.assertFalse(res_err["ok"])
        self.assertEqual(res_err["models"], [])
        self.assertIn("密钥", res_err["message"])

    async def test_4_api_routes_20plus_presets_and_dsh_agent_creation(self) -> None:
        """验证 20+ 全球分类预设、discover-local 接口及路由/汇报能力标签持久化。"""
        self.assertGreaterEqual(len(VENDOR_PRESETS), 20)
        cats = {p.get("category") for p in VENDOR_PRESETS}
        self.assertTrue({"global", "china", "aggregator"}.issubset(cats))

        app = create_app(data_dir=self.data_dir, force_fallback_vault=True)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            r_presets = await client.get("/api/system/presets", headers=headers)
            self.assertEqual(r_presets.status_code, 200)
            pdata = r_presets.json()
            self.assertGreaterEqual(len(pdata["presets"]), 20)
            self.assertIn("categories", pdata)

            r_disc = await client.get("/api/agents/discover-local", headers=headers)
            self.assertEqual(r_disc.status_code, 200)
            ddata = r_disc.json()
            self.assertIn("dedicated_tools", ddata)
            self.assertIn("official_clis", ddata)
            self.assertIn("local_models", ddata)

            # 创建带 routing / reporting 能力的 dsh 工具
            r_create = await client.post(
                "/api/agents",
                headers=headers,
                json={
                    "display_name": "dsh（流程校验与状态汇报）",
                    "adapter_type": "local_http",
                    "endpoint_config": {"base_url": "http://127.0.0.1:8787", "timeout_sec": 60},
                    "capabilities": ["text", "routing", "reporting"],
                },
            )
            self.assertEqual(r_create.status_code, 201, r_create.text)
            self.assertEqual(r_create.json()["capabilities"], ["text", "routing", "reporting"])

    async def test_5_frontend_batch_center_and_offline_redline(self) -> None:
        html = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
        js = (FRONTEND_DIR / "app.js").read_text(encoding="utf-8")
        css = (FRONTEND_DIR / "style.css").read_text(encoding="utf-8")
        self.assertIn("自动获取模型列表", html)
        self.assertIn("一键批量接入", html)
        # 默认打开本机一键发现标签页，保留云端独立标签页
        self.assertIn('class="tab-btn active" data-tab="local"', html)
        self.assertIn('class="tab-pane active" id="pane-local"', html)
        self.assertIn('id="discoverDownloadedList"', html)
        self.assertIn('id="discoverSourcesList"', html)
        self.assertIn('id="customModelDirInput"', html)
        self.assertIn('id="sumLocalModelCount"', html)
        self.assertIn('id="sumDownloadedCount"', html)
        self.assertIn('id="sumCliCount"', html)
        self.assertIn('id="sumDedicatedCount"', html)
        # 前端交互与安全文本节点渲染约束
        self.assertIn("/api/agents/discover-local", js)
        self.assertIn("/api/agents/fetch-models", js)
        self.assertIn("/api/system/pick-folder", js)
        self.assertIn('params.append("model_dir"', js)
        self.assertIn("renderDownloadedModels", js)
        self.assertIn("renderDiscoverSources", js)
        self.assertIn('open("local")', js)
        # 极简工业风双主题覆盖
        self.assertIn(':root[data-theme="minimal"] .discover-stat-card', css)
        self.assertNotRegex(html, r'(?:src|href)\s*=\s*["\']https?://')

    async def test_6_local_model_inventory_acceptance_matrix(self) -> None:
        """联调五项验收：在线模型接入与测通、仅磁盘候选与目录校验、单引擎故障降级、工具与模型独立计数、重复扫描。"""
        gguf_dir = self.tmp_dir / "custom_gguf"
        gguf_dir.mkdir(parents=True, exist_ok=True)
        (gguf_dir / "qwen3-demo.gguf").write_bytes(b"GGUF\x03\x00\x00\x00demo-weights")

        fake_tools_dir = self.tmp_dir / "tools_only"
        fake_tools_dir.mkdir(parents=True, exist_ok=True)
        (fake_tools_dir / "dsh.py").write_text("print('dsh')\n", encoding="utf-8")
        (fake_tools_dir / "codex.cmd").write_text("@echo off\r\necho codex\r\n", encoding="utf-8")

        # 场景 A：Ollama 正常返回 1 个在线模型，LM Studio 返回 HTTP 503 故障，同时提供磁盘 GGUF 目录与 CLI/专用工具
        def single_engine_fault_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/api/tags"):
                return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})
            if url.endswith("/v1/models"):
                return httpx.Response(503, text="service unavailable")
            return httpx.Response(404)

        res1 = await discover_local_tools(
            existing_agents=[],
            extra_search_dirs=[fake_tools_dir],
            extra_cli_dirs=[fake_tools_dir],
            model_dirs=[gguf_dir],
            http_transport=httpx.MockTransport(single_engine_fault_handler),
            port_timeout_sec=0.1,
        )
        # 1. 单引擎故障不影响另一引擎在线模型与磁盘候选
        self.assertEqual(len(res1["local_models"]), 1)
        self.assertEqual(res1["local_models"][0]["model_name"], "qwen2.5:7b")
        self.assertFalse(res1["local_models"][0]["already_registered"])
        # 2. 磁盘候选独立呈现，无 endpoint_config（不可伪装为已可调用端点）
        gguf_hits = [m for m in res1["downloaded_models"] if m["model_name"] == "qwen3-demo"]
        self.assertEqual(len(gguf_hits), 1)
        self.assertNotIn("endpoint_config", gguf_hits[0])
        self.assertTrue(gguf_hits[0]["next_step"])
        # 3. sources 准确报告 Ollama ok 与 LM Studio http_error(503)
        sources = res1["sources"]
        ollama_src = next((s for s in sources if s["engine"] == "Ollama" and "/api/tags" in s["location"]), None)
        lms_src = next((s for s in sources if s["engine"] == "LM Studio" and "/v1/models" in s["location"]), None)
        self.assertIsNotNone(ollama_src)
        self.assertEqual(ollama_src["status"], "ok")
        self.assertEqual(ollama_src["count"], 1)
        self.assertIsNotNone(lms_src)
        self.assertEqual(lms_src["status"], "http_error")
        self.assertEqual(lms_src["http_status"], 503)
        # 4. 工具与模型严格独立计数
        summary = res1["summary"]
        self.assertEqual(summary["local_model_count"], len(res1["local_models"]))
        self.assertEqual(summary["downloaded_count"], len(res1["downloaded_models"]))
        self.assertEqual(summary["cli_count"], len(res1["official_clis"]))
        self.assertEqual(summary["dedicated_count"], len(res1["dedicated_tools"]))
        self.assertGreaterEqual(summary["cli_count"], 1)
        self.assertGreaterEqual(summary["dedicated_count"], 1)

        # 5. 接入在线模型 -> 重复扫描自动标记 already_registered = True + API 目录参数校验（400）
        app = create_app(data_dir=self.data_dir, force_fallback_vault=True)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            model_item = res1["local_models"][0]
            r_create = await client.post(
                "/api/agents",
                headers=headers,
                json={
                    "display_name": model_item["display_name"],
                    "adapter_type": model_item["adapter_type"],
                    "endpoint_config": model_item["endpoint_config"],
                    "capabilities": model_item["capabilities"],
                },
            )
            self.assertEqual(r_create.status_code, 201, r_create.text)
            created_agent = r_create.json()

            # 接入后执行连通测试接口返回结构完整（无真实 Ollama 时返回 ok=False 与可读错误）
            r_test = await client.post(
                f"/api/agents/{created_agent['agent_id']}/test",
                headers=headers,
            )
            self.assertEqual(r_test.status_code, 200, r_test.text)
            self.assertIn("ok", r_test.json())
            self.assertIn("message", r_test.json())

            # 重复扫描：已接入的模型应标记 already_registered=True
            res2 = await discover_local_tools(
                existing_agents=[created_agent],
                extra_search_dirs=[fake_tools_dir],
                extra_cli_dirs=[fake_tools_dir],
                model_dirs=[gguf_dir],
                http_transport=httpx.MockTransport(single_engine_fault_handler),
                port_timeout_sec=0.1,
            )
            self.assertTrue(res2["local_models"][0]["already_registered"])

            # API 传入合法自定义 model_dir 应发现 GGUF 候选
            r_ok_dir = await client.get(
                "/api/agents/discover-local",
                params=[("model_dir", str(gguf_dir))],
                headers=headers,
            )
            self.assertEqual(r_ok_dir.status_code, 200, r_ok_dir.text)
            ok_payload = r_ok_dir.json()
            self.assertIn("downloaded_models", ok_payload)
            self.assertIn("sources", ok_payload)
            self.assertIn("downloaded_count", ok_payload["summary"])
            self.assertTrue(any(m["model_name"] == "qwen3-demo" for m in ok_payload["downloaded_models"]))

            # API 目录校验：拒绝磁盘根目录、UNC 路径与超过 8 项
            r_root = await client.get(
                "/api/agents/discover-local",
                params=[("model_dir", "C:\\")],
                headers=headers,
            )
            self.assertEqual(r_root.status_code, 400)

            r_unc = await client.get(
                "/api/agents/discover-local",
                params=[("model_dir", "\\\\fileserver\\models")],
                headers=headers,
            )
            self.assertEqual(r_unc.status_code, 400)

            too_many = [("model_dir", str(gguf_dir)) for _ in range(9)]
            r_many = await client.get(
                "/api/agents/discover-local",
                params=too_many,
                headers=headers,
            )
            self.assertEqual(r_many.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
