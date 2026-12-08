"""第 2 步全自动验收测试脚本（覆盖 6 大核心指标 + 防死循环与 CLI stdin 实测）。"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.adapters.base import BaseAdapter, ExecuteResult, TestResult
from app.adapters.cli_mcp import CliMcpAdapter
from app.envelope import parse_and_repair_envelope
from app.main import create_app


class MockAdapter(BaseAdapter):
    """不消耗真实付费 API 额度的模拟适配器。"""

    adapter_type = "official_api"

    def __init__(
        self,
        agent: dict[str, Any],
        handler: Callable[[dict[str, Any], str, str], ExecuteResult],
    ) -> None:
        super().__init__(agent.get("endpoint_config") or {}, api_key=None)
        self.agent = agent
        self.handler = handler

    async def test_connection(self) -> TestResult:
        return TestResult(ok=True, latency_ms=5, message="Mock OK", raw_preview="OK")

    async def execute(self, system_prompt: str, user_prompt: str) -> ExecuteResult:
        await asyncio.sleep(0.005)
        return self.handler(self.agent, system_prompt, user_prompt)


class Step2AcceptanceTests(unittest.IsolatedAsyncioTestCase):
    """第 2 步：全自动接力大脑与动态换位引擎验收测试。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lao_step2_")
        self.data_dir = Path(self._tmp.name) / "data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_app(
        self,
        handler: Callable[[dict[str, Any], str, str], ExecuteResult],
        *,
        cooldown_sec: float = 60.0,
    ):
        def factory(agent: dict[str, Any], _api_key: str | None) -> BaseAdapter:
            return MockAdapter(agent, handler)

        async def _noop_ntfy(_url: str, _payload: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "status_code": 200}

        return create_app(
            data_dir=self.data_dir,
            force_fallback_vault=True,
            adapter_factory=factory,
            cooldown_sec=cooldown_sec,
            ntfy_http_sender=_noop_ntfy,
        )

    async def _get_token(self, client: httpx.AsyncClient) -> str:
        resp = await client.get("/")
        self.assertEqual(resp.status_code, 200)
        m = re.search(r'<meta\s+name="dsh-token"\s+content="([^"]+)"', resp.text)
        self.assertIsNotNone(m)
        return m.group(1)

    async def _poll_task_done(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        task_id: str,
        timeout_sec: float = 5.0,
    ) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout_sec
        while asyncio.get_running_loop().time() < deadline:
            r = await client.get(f"/api/tasks/{task_id}", headers=headers)
            self.assertEqual(r.status_code, 200)
            data = r.json()
            if data["status"] in ("completed", "failed"):
                return data
            await asyncio.sleep(0.03)
        self.fail(f"任务 {task_id} 在 {timeout_sec}s 内未完成")

    # 1. 电子面单清洗、尾随逗号修复、纯文本包装与打回重写验证
    async def test_1_envelope_cleaning_repair_and_plain_text_wrap(self) -> None:
        dirty_output = (
            "好的，这是按照要求整理好的结果如下：\n"
            "```json\n"
            "{\n"
            '  "status": "success",\n'
            '  "summary": "已完成需求拆解，共分为3个模块。",\n'
            '  "deliverable": "1. 数据层\\n2. 调度层\\n3. 界面层",\n'
            '  "next_action": "continue",\n'
            "}\n"
            "```\n"
            "希望这对你有帮助！"
        )
        res = parse_and_repair_envelope(
            dirty_output,
            task_id="task_demo1",
            step_order=1,
            role_name="需求拆解与规划",
            author_agent="agent_001",
        )
        self.assertTrue(res.ok, res.error)
        self.assertTrue(res.repaired)
        assert res.envelope is not None
        self.assertEqual(res.envelope.task_id, "task_demo1")
        self.assertEqual(res.envelope.author_agent, "agent_001")
        self.assertEqual(res.envelope.summary, "已完成需求拆解，共分为3个模块。")
        self.assertEqual(res.envelope.next_action, "continue")

        # 纯文本自动包装（适用于本地 CLI/脚本工具）
        wrapped = parse_and_repair_envelope(
            "本地脚本直接产出的纯文本报告内容",
            task_id="task_demo1",
            step_order=2,
            role_name="核心执行",
            author_agent="agent_cli",
            allow_plain_text_wrap=True,
        )
        self.assertTrue(wrapped.ok)
        self.assertTrue(wrapped.wrapped_plain_text)
        assert wrapped.envelope is not None
        self.assertIn("纯文本报告内容", wrapped.envelope.deliverable)

        # 严格模式下纯文本返回打回重写提示词，并在调度器中触发 1 次原地纠错重生成
        strict_fail = parse_and_repair_envelope(
            "这是一段忘了写JSON的回复",
            task_id="task_demo1",
            step_order=1,
            role_name="需求拆解",
            author_agent="agent_001",
            allow_plain_text_wrap=False,
        )
        self.assertFalse(strict_fail.ok)
        self.assertIn("解析失败原因", strict_fail.repair_prompt)

        # 验证调度器在首次输出非 JSON 时自动触发 1 次原地重生成
        calls = {"count": 0}

        def repair_handler(agent: dict[str, Any], _sys: str, user_p: str) -> ExecuteResult:
            calls["count"] += 1
            if calls["count"] == 1:
                return ExecuteResult(ok=True, output="忘了写JSON格式的普通文本", latency_ms=4)
            self.assertIn("解析失败原因", user_p)
            return ExecuteResult(
                ok=True,
                output=json.dumps(
                    {
                        "status": "success",
                        "summary": "纠错重写后输出合法面单",
                        "deliverable": "完整合法交付内容",
                        "next_action": "finish",
                    },
                    ensure_ascii=False,
                ),
                latency_ms=5,
            )

        app = self._make_app(repair_handler)
        app.state.db.create_agent(
            agent_id="agent_repair",
            display_name="纠错测试模型",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "m1"},
            capabilities=["text", "reasoning"],
        )
        rec = app.state.orchestrator.create_task(prompt="验证原地纠错")
        detail = await app.state.orchestrator.run_task(rec["task_id"])
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(calls["count"], 2)
        self.assertEqual(detail["deliverable"], "完整合法交付内容")

    # 2. 乐观锁并发防撞车验证（两个协程携带相同 version=1 并发更新，零覆盖）
    async def test_2_optimistic_lock_cas_prevents_overwrite(self) -> None:
        app = self._make_app(lambda a, s, u: ExecuteResult(ok=True, output="{}", latency_ms=1))
        orch = app.state.orchestrator
        rec = orch.create_task(prompt="乐观锁并发压测")
        task_id = rec["task_id"]
        self.assertEqual(rec["version"], 1)

        barrier_ready = asyncio.Event()
        arrived = {"n": 0}

        async def worker(tag: str) -> tuple[dict[str, Any], int]:
            arrived["n"] += 1
            if arrived["n"] == 2:
                barrier_ready.set()
            await barrier_ready.wait()

            def mutate(cur: dict[str, Any]):
                marks = list(cur["envelope"].get("concurrent_marks") or [])
                marks.append(tag)
                return (
                    {**cur["envelope"], "concurrent_marks": marks},
                    cur["current_slot_id"],
                    tag,
                    cur["lock_state"],
                )

            return await orch.update_envelope_cas(task_id, mutate, expected_version=1, max_retries=3)

        (r_a, retries_a), (r_b, retries_b) = await asyncio.gather(worker("worker_A"), worker("worker_B"))
        # 一个应直接成功(0次重试)，另一个应触发乐观锁碰撞并安全重试(>=1次重试)
        self.assertEqual(sorted([retries_a, retries_b])[0], 0)
        self.assertGreaterEqual(sorted([retries_a, retries_b])[1], 1)

        final_row = app.state.db.get_task_envelope(task_id)
        assert final_row is not None
        self.assertEqual(final_row["version"], 3)
        self.assertEqual(set(final_row["envelope"]["concurrent_marks"]), {"worker_A", "worker_B"})

    # 3. 能力匹配自动顶班（Fallback）与 429 自动冷却验证
    async def test_3_rate_limit_cooldown_and_capability_fallback(self) -> None:
        def fallback_handler(agent: dict[str, Any], _sys: str, _user: str) -> ExecuteResult:
            if agent["agent_id"] == "agent_primary_a":
                return ExecuteResult(
                    ok=False,
                    output="",
                    latency_ms=12,
                    error_message="触发官方频率限制（请求太快或并发超限），请稍等几秒再试",
                    status_code=429,
                    retryable=True,
                    is_rate_limit=True,
                )
            return ExecuteResult(
                ok=True,
                output=json.dumps(
                    {
                        "status": "success",
                        "summary": f"由备用工具 {agent['display_name']} 顺利顶班完成",
                        "deliverable": "备用工具产出的高质量最终成果",
                        "next_action": "finish",
                    },
                    ensure_ascii=False,
                ),
                latency_ms=18,
            )

        app = self._make_app(fallback_handler, cooldown_sec=60.0)
        app.state.db.create_agent(
            agent_id="agent_primary_a",
            display_name="主工具 A",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.deepseek.com/v1", "model_name": "deepseek-chat"},
            capabilities=["text", "coding"],
        )
        app.state.db.create_agent(
            agent_id="agent_backup_b",
            display_name="备用工具 B",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.openai.com/v1", "model_name": "gpt-4o"},
            capabilities=["text", "coding"],
        )
        app.state.db.create_agent(
            agent_id="agent_no_coding",
            display_name="仅视觉工具 C",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "v1"},
            capabilities=["vision"],
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            # 将第 1 步绑定为主工具 A 且要求 ["text", "coding"]
            r_put = await client.put(
                "/api/workflows/slots",
                headers=headers,
                json={
                    "flow_id": "default",
                    "slots": [
                        {
                            "slot_id": "slot_code_1",
                            "step_order": 1,
                            "role_name": "代码编写主岗",
                            "bound_agent_id": "agent_primary_a",
                            "required_capabilities": ["text", "coding"],
                            "skill_path": "skills_builtin/02_executor.md",
                        }
                    ],
                },
            )
            self.assertEqual(r_put.status_code, 200)

            r_run = await client.post(
                "/api/tasks/run",
                headers=headers,
                json={"prompt": "写一个快速排序函数"},
            )
            self.assertEqual(r_run.status_code, 202)
            task_id = r_run.json()["task_id"]

            detail = await self._poll_task_done(client, headers, task_id)
            self.assertEqual(detail["status"], "completed")
            self.assertEqual(detail["author_agent"], "agent_backup_b")
            self.assertIn("备用工具产出", detail["deliverable"])

            # 验证主工具 A 已被标记为 cooldown
            agent_a = app.state.db.get_agent("agent_primary_a")
            assert agent_a is not None
            self.assertEqual(agent_a["status"], "cooldown")

            # 验证 execution_logs 明确记录了自动切换顶班
            log_texts = "\n".join(log["summary"] for log in detail["logs"])
            self.assertIn("已自动切换至备用工具", log_texts)
            self.assertIn("备用工具 B", log_texts)

    # 4. 按步动态注入 /skill 验证（绝不串台、绝不全量堆砌）+ 打回上限防死循环
    async def test_4_per_step_skill_injection_and_revise_cap(self) -> None:
        captured_prompts: list[tuple[int, str]] = []

        def skill_spy_handler(_agent: dict[str, Any], sys_prompt: str, _user: str) -> ExecuteResult:
            step_idx = len(captured_prompts) + 1
            captured_prompts.append((step_idx, sys_prompt))
            return ExecuteResult(
                ok=True,
                output=json.dumps(
                    {
                        "status": "success",
                        "summary": f"第 {step_idx} 步执行完毕",
                        "deliverable": f"步骤 {step_idx} 产物",
                        "next_action": "finish" if step_idx == 3 else "continue",
                    },
                    ensure_ascii=False,
                ),
                latency_ms=6,
            )

        app = self._make_app(skill_spy_handler)
        app.state.db.create_agent(
            agent_id="agent_uni",
            display_name="通用全能工具",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "m"},
            capabilities=["text", "reasoning", "coding"],
        )

        rec = app.state.orchestrator.create_task(prompt="制定年度学习计划")
        detail = await app.state.orchestrator.run_task(rec["task_id"])
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(len(captured_prompts), 3)

        p1, p2, p3 = captured_prompts[0][1], captured_prompts[1][1], captured_prompts[2][1]
        # 第 1 步仅注入 01_requirement_analyst.md
        self.assertIn("# 需求分析员", p1)
        self.assertNotIn("# 工作实干家", p1)
        self.assertNotIn("# 文案编辑员", p1)

        # 第 2 步仅注入 02_worker.md
        self.assertIn("# 工作实干家", p2)
        self.assertNotIn("# 需求分析员", p2)
        self.assertNotIn("# 文案编辑员", p2)

        # 第 3 步仅注入 03_copy_editor.md
        self.assertIn("# 文案编辑员", p3)
        self.assertNotIn("# 需求分析员", p3)
        self.assertNotIn("# 工作实干家", p3)

        # 额外验证：如果第 2 步不断返回 revise，受 max_revisions=2 保护绝不死循环
        revise_calls = {"n": 0}

        def infinite_revise_handler(_agent: dict[str, Any], sys_prompt: str, _user: str) -> ExecuteResult:
            revise_calls["n"] += 1
            is_step2 = "第 2 步岗位" in sys_prompt
            return ExecuteResult(
                ok=True,
                output=json.dumps(
                    {
                        "status": "success",
                        "summary": "反复打回测试",
                        "deliverable": "修改版交付物",
                        "next_action": "revise" if is_step2 else "continue",
                    },
                    ensure_ascii=False,
                ),
                latency_ms=3,
            )

        app2 = self._make_app(infinite_revise_handler)
        app2.state.db.create_agent(
            agent_id="agent_loop",
            display_name="回退防死循环测试",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "m"},
            capabilities=["text"],
        )
        rec2 = app2.state.orchestrator.create_task(prompt="防死循环测试", max_revisions=2)
        detail2 = await app2.state.orchestrator.run_task(rec2["task_id"])
        self.assertEqual(detail2["status"], "completed")
        self.assertEqual(detail2["revisions_used"], 2)

    # 5. 岗位自由换位验证（通过 PUT /api/workflows/slots 调换顺序与绑定 Agent）
    async def test_5_dynamic_slot_reordering_and_rebind(self) -> None:
        execution_trace: list[tuple[str, str]] = []

        def trace_handler(agent: dict[str, Any], sys_prompt: str, _user: str) -> ExecuteResult:
            m = re.search(r"岗位：【([^】]+)】", sys_prompt)
            role = m.group(1) if m else "unknown"
            execution_trace.append((role, agent["agent_id"]))
            return ExecuteResult(
                ok=True,
                output=json.dumps(
                    {
                        "status": "success",
                        "summary": f"{role} 由 {agent['display_name']} 完成",
                        "deliverable": f"交付-{role}-{agent['agent_id']}",
                        "next_action": "continue",
                    },
                    ensure_ascii=False,
                ),
                latency_ms=5,
            )

        app = self._make_app(trace_handler)
        app.state.db.create_agent(
            agent_id="agent_alpha",
            display_name="工具 Alpha",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "a"},
            capabilities=["text"],
        )
        app.state.db.create_agent(
            agent_id="agent_beta",
            display_name="工具 Beta",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "b"},
            capabilities=["text"],
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            # 首次查询默认工作流，确认自动初始化 4 步标准业务岗位模板
            r_def = await client.get("/api/workflows/default", headers=headers)
            self.assertEqual(r_def.status_code, 200)
            self.assertEqual(r_def.json()["total_steps"], 4)

            # 调换两个槽位的顺序与绑定 Agent（故意乱序传入，验证按 step_order 严格执行）
            r_put = await client.put(
                "/api/workflows/slots",
                headers=headers,
                json={
                    "flow_id": "default",
                    "slots": [
                        {
                            "slot_id": "slot_second",
                            "step_order": 2,
                            "role_name": "后置复核岗",
                            "bound_agent_id": "agent_alpha",
                            "required_capabilities": ["text"],
                            "skill_path": "skills_builtin/03_reviewer.md",
                        },
                        {
                            "slot_id": "slot_first",
                            "step_order": 1,
                            "role_name": "前置生成岗",
                            "bound_agent_id": "agent_beta",
                            "required_capabilities": ["text"],
                            "skill_path": "skills_builtin/02_executor.md",
                        },
                    ],
                },
            )
            self.assertEqual(r_put.status_code, 200)
            returned_slots = r_put.json()["slots"]
            self.assertEqual([s["role_name"] for s in returned_slots], ["前置生成岗", "后置复核岗"])

            r_run = await client.post(
                "/api/tasks/run",
                headers=headers,
                json={"prompt": "验证动态换位执行顺序"},
            )
            self.assertEqual(r_run.status_code, 202)
            detail = await self._poll_task_done(client, headers, r_run.json()["task_id"])
            self.assertEqual(detail["status"], "completed")
            self.assertEqual(
                execution_trace,
                [("前置生成岗", "agent_beta"), ("后置复核岗", "agent_alpha")],
            )

    # 6. 只读看板渲染 + 全球主流模型预设 + 内置技能扫描 + CLI stdin 实测验证
    async def test_6_readonly_board_global_presets_and_cli_stdin(self) -> None:
        def simple_handler(_agent: dict[str, Any], _sys: str, _user: str) -> ExecuteResult:
            return ExecuteResult(
                ok=True,
                output=json.dumps(
                    {
                        "status": "success",
                        "summary": "看板验证摘要：步骤已顺利完成",
                        "deliverable": "最终成品正文",
                        "next_action": "finish",
                    },
                    ensure_ascii=False,
                ),
                latency_ms=4,
            )

        app = self._make_app(simple_handler)
        app.state.db.create_agent(
            agent_id="agent_board",
            display_name="看板测试工具",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "m"},
            capabilities=["text", "reasoning"],
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            # 6.1 验证全球主流模型预设齐全
            r_pre = await client.get("/api/system/presets", headers=headers)
            self.assertEqual(r_pre.status_code, 200)
            presets_by_name = {p["name"]: p for p in r_pre.json()["presets"]}
            self.assertIn("Google Gemini 官方", presets_by_name)
            self.assertEqual(
                presets_by_name["Google Gemini 官方"]["base_url"],
                "https://generativelanguage.googleapis.com/v1beta/openai/",
            )
            self.assertEqual(presets_by_name["Google Gemini 官方"]["model_name"], "gemini-2.5-pro")
            self.assertIn("OpenAI 官方", presets_by_name)
            self.assertEqual(presets_by_name["OpenAI 官方"]["model_name"], "gpt-4o")
            self.assertIn("OpenRouter 全球聚合", presets_by_name)
            self.assertEqual(presets_by_name["OpenRouter 全球聚合"]["model_name"], "google/gemini-2.5-pro")
            self.assertIn("Ollama 本地免费模型", presets_by_name)
            self.assertEqual(presets_by_name["Ollama 本地免费模型"]["base_url"], "http://127.0.0.1:11434/v1")

            # 6.2 验证 /api/workflows/skills 仅暴露 4 套标准业务岗位说明书（隐藏已淘汰旧 3 步模板）
            r_skills = await client.get("/api/workflows/skills", headers=headers)
            self.assertEqual(r_skills.status_code, 200)
            skill_files = {s["file_name"] for s in r_skills.json()["skills"]}
            self.assertTrue(
                {"01_requirement_analyst.md", "02_worker.md", "03_copy_editor.md", "04_reviewer_pro.md"}.issubset(
                    skill_files
                )
            )
            self.assertTrue({"01_planner.md", "02_executor.md", "03_reviewer.md"}.isdisjoint(skill_files))

            # 6.3 派发任务并验证 data/任务进度看板.md 自动生成且含只读声明与摘要
            r_run = await client.post(
                "/api/tasks/run",
                headers=headers,
                json={"prompt": "生成只读看板测试任务"},
            )
            task_id = r_run.json()["task_id"]
            detail = await self._poll_task_done(client, headers, task_id)
            self.assertEqual(detail["status"], "completed")

            board_file = self.data_dir / "任务进度看板.md"
            self.assertTrue(board_file.exists(), "未生成 data/任务进度看板.md")
            board_text = board_file.read_text(encoding="utf-8")
            self.assertIn("本文件由调度引擎自动生成，仅供只读查看，请勿手动编辑", board_text)
            self.assertIn(task_id, board_text)
            self.assertIn("看板验证摘要：步骤已顺利完成", board_text)

            # 验证历史任务列表接口
            r_list = await client.get("/api/tasks", headers=headers)
            self.assertEqual(r_list.status_code, 200)
            self.assertGreaterEqual(r_list.json()["total"], 1)

        # 6.4 实测 CliMcpAdapter 通过 stdin 安全传递中文提示词并提取干净文本
        cli_script = Path(self._tmp.name) / "mock_agy_cli.py"
        cli_script.write_text(
            "import sys\n"
            "data = sys.stdin.read()\n"
            "print('\\x1b[32mCLI收到长度=' + str(len(data)) + ' 含任务=' + ('中文提示词' in data).__str__() + '\\x1b[0m')\n",
            encoding="utf-8",
        )
        cli_adapter = CliMcpAdapter({"command_path": str(cli_script), "timeout_sec": 15})
        cli_res = await cli_adapter.execute("系统指令", "请处理这段中文提示词")
        self.assertTrue(cli_res.ok, cli_res.error_message)
        self.assertNotIn("\x1b[", cli_res.output)
        self.assertIn("含任务=True", cli_res.output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
