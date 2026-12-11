"""v4.3.0 验收测试：独立协调员 dsh 权限锁定、4 大标准岗位与 6 个内置工具池、Playwright 网页端适配器、PIN+放行指令及 Bento/FLIP 前端。"""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import httpx

from app.adapters import build_adapter
from app.adapters.web_playwright import WEB_AI_PROVIDERS
from app.dsh_coordinator import (
    DSH_ALLOWED_ACTIONS,
    DSH_FORBIDDEN_ACTIONS,
    DshCoordinator,
    assert_dsh_action_allowed,
)
from app.main import create_app
from app.ntfy_service import NtfyService


class Step7BentoDshPlaywrightTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dsh_step7_")
        self.data_dir = Path(self._tmp.name) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def _get_token(self, client: httpx.AsyncClient) -> str:
        resp = await client.get("/")
        self.assertEqual(resp.status_code, 200)
        m = re.search(r'<meta name="dsh-token" content="([^"]+)"', resp.text)
        self.assertIsNotNone(m)
        assert m is not None
        return m.group(1)

    def test_1_dsh_coordinator_permission_lock_and_directive_schema(self) -> None:
        """验证流水线协调员 (dsh) 代码级权限锁与标准 JSON 调度指令格式。"""
        dsh = DshCoordinator()
        for allowed in (
            "route",
            "validate",
            "retry",
            "update_state",
            "notify_phone",
            "wait_human",
            "approve",
            "complete",
            "stop",
        ):
            self.assertEqual(assert_dsh_action_allowed(allowed), allowed)
            self.assertIn(allowed, DSH_ALLOWED_ACTIONS)

        for forbidden in ("decompose_task", "modify_architecture", "rewrite_core_plan", "edit_business_code", "hack_step"):
            with self.assertRaises(PermissionError):
                assert_dsh_action_allowed(forbidden)
            with self.assertRaises(PermissionError):
                dsh.issue_directive(
                    task_id="task_forbidden",
                    current_step=1,
                    action=forbidden,
                    next_role="需求分析员",
                    assigned_tool="网页端 - Gemini",
                    phone_notify="不应成功",
                )
        self.assertTrue({"decompose_task", "modify_architecture"}.issubset(DSH_FORBIDDEN_ACTIONS))

        directive = dsh.issue_directive(
            task_id="task_demo_001",
            current_step=4,
            action="wait_human",
            next_role="审查员",
            assigned_tool="Antigravity",
            phone_notify="审查员已交卷，请回复 PIN + 放行",
            total_steps=4,
        )
        self.assertEqual(
            set(directive.keys()),
            {"task_id", "current_step", "action", "next_role", "assigned_tool", "phone_notify"},
        )
        snap = dsh.get_snapshot(ntfy_info={"connected": True, "enabled": True})
        self.assertEqual(snap["state"], "waiting_approval")
        self.assertEqual(snap["current_step"], 4)
        self.assertEqual(snap["current_role"], "审查员")
        self.assertEqual(snap["assigned_tool"], "Antigravity")

    async def test_2_builtin_tools_4_roles_dsh_api_and_skill_editor(self) -> None:
        """验证内置 6 工具池、4 大标准业务岗位、dsh 状态接口及抽屉提示词安全读写。"""
        app = create_app(
            data_dir=self.data_dir,
            enable_ntfy_listener=False,
            seed_builtin_tools=True,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            # 1) 验证 6 个内置工具池已播种
            r_agents = await client.get("/api/agents", headers=headers)
            self.assertEqual(r_agents.status_code, 200)
            names = {a["display_name"] for a in r_agents.json()["agents"]}
            for expected in (
                "Antigravity",
                "网页端 - Gemini",
                "网页端 - DeepSeek",
                "网页端 - Claude",
                "网页端 - ChatGPT",
                "网页端 - Kimi",
            ):
                self.assertIn(expected, names)

            # 2) 验证默认 4 个标准岗位与默认绑定/审批卡点
            r_wf = await client.get("/api/workflows/default", headers=headers)
            self.assertEqual(r_wf.status_code, 200)
            slots = r_wf.json()["slots"]
            self.assertEqual(len(slots), 4)
            self.assertEqual([s["role_name"] for s in slots], ["需求分析员", "工作实干家", "文案编辑员", "审查员"])
            self.assertEqual(slots[0]["required_capabilities"], ["reasoning"])
            self.assertEqual(slots[1]["required_capabilities"], ["reasoning", "coding"])
            self.assertEqual(slots[2]["required_capabilities"], ["text"])
            self.assertEqual(slots[3]["required_capabilities"], ["reasoning", "coding"])
            self.assertTrue(slots[3]["require_approval"])
            self.assertEqual(slots[0]["bound_agent_id"], "builtin_web_gemini")
            self.assertEqual(slots[1]["bound_agent_id"], "builtin_antigravity")
            self.assertFalse(slots[2]["bound_agent_id"])
            self.assertEqual(slots[3]["bound_agent_id"], "builtin_antigravity")

            # 3) 验证 dsh 不出现在业务步骤技能下拉列表中，且独立监控接口可用
            r_skills = await client.get("/api/workflows/skills", headers=headers)
            self.assertEqual(r_skills.status_code, 200)
            skill_files = [s["file_name"] for s in r_skills.json()["skills"]]
            self.assertNotIn("00_dsh_coordinator.md", skill_files)
            self.assertEqual(
                skill_files[:4],
                [
                    "01_requirement_analyst.md",
                    "02_worker.md",
                    "03_copy_editor.md",
                    "04_reviewer_pro.md",
                ],
            )

            r_dsh = await client.get("/api/system/dsh-status", headers=headers)
            self.assertEqual(r_dsh.status_code, 200)
            dsh_data = r_dsh.json()
            self.assertEqual(dsh_data["coordinator_agent_id"], "builtin_dsh")
            self.assertEqual(dsh_data["coordinator_name"], "流水线协调员 (dsh)")
            self.assertIn("decompose_task", dsh_data["forbidden_actions"])
            self.assertIn("ntfy_connected", dsh_data)
            self.assertIn("ntfy_intercepted_count", dsh_data)

            # 3.1) 验证全局协调员可动态切换并持久化（切换为 Antigravity -> 切换不存在工具返回 404 -> 切回内置 dsh）
            r_sw = await client.put(
                "/api/system/dsh-coordinator",
                json={"agent_id": "builtin_antigravity"},
                headers=headers,
            )
            self.assertEqual(r_sw.status_code, 200)
            self.assertEqual(r_sw.json()["coordinator_agent_id"], "builtin_antigravity")
            self.assertEqual(r_sw.json()["coordinator_name"], "流水线协调员 (Antigravity)")
            self.assertEqual(app.state.db.get_setting("coordinator_agent_id"), "builtin_antigravity")

            r_sw_bad = await client.put(
                "/api/system/dsh-coordinator",
                json={"agent_id": "non_existent_agent"},
                headers=headers,
            )
            self.assertEqual(r_sw_bad.status_code, 404)

            r_sw_back = await client.put(
                "/api/system/dsh-coordinator",
                json={"agent_id": "builtin_dsh"},
                headers=headers,
            )
            self.assertEqual(r_sw_back.status_code, 200)
            self.assertEqual(r_sw_back.json()["coordinator_name"], "流水线协调员 (dsh)")

            # 4) 验证第三层抽屉岗位提示词读取与越权路径拦截
            r_read = await client.get(
                "/api/workflows/skill-content",
                params={"skill_path": "skills_builtin/01_requirement_analyst.md"},
                headers=headers,
            )
            self.assertEqual(r_read.status_code, 200)
            self.assertIn("需求分析员", r_read.json()["content"])

            r_escape = await client.get(
                "/api/workflows/skill-content",
                params={"skill_path": "../../Windows/win.ini"},
                headers=headers,
            )
            self.assertIn(r_escape.status_code, (403, 404))

    async def test_3_web_playwright_adapter_and_ntfy_pin_approve(self) -> None:
        """验证 Playwright 适配器注册、安全测试连通性与手机 PIN+放行/停止 文本指令。"""
        adapter = build_adapter("web_playwright", {"provider": "gemini"})
        self.assertEqual(adapter.adapter_type, "web_playwright")
        self.assertTrue({"gemini", "deepseek", "claude", "chatgpt", "kimi"}.issubset(WEB_AI_PROVIDERS.keys()))

        # 未安装或已安装 Playwright 时均应平稳返回中文诊断结果，绝不抛未捕获异常
        probe = await adapter.test_connection()
        self.assertIsInstance(probe.message, str)
        self.assertTrue(len(probe.message) > 0)

        # 验证手机 ntfy 文本指令：PIN + 放行 / OK 放行 / STOP 停止
        events: list[tuple[str, str]] = []

        async def _on_approve(task_id: str) -> dict[str, Any]:
            events.append(("approve", task_id))
            return {"ok": True, "message": "已放行测试任务"}

        async def _on_stop(task_id: str) -> dict[str, Any]:
            events.append(("stop", task_id))
            return {"ok": True, "message": "已紧急停止测试任务"}

        async def _on_dispatch(prompt: str, extra: str) -> dict[str, Any]:
            events.append(("dispatch", f"{prompt}||{extra}"))
            return {"ok": True, "task_id": "task_pin_ok", "message": "已启动"}

        async def _mock_sender(_url: str, _payload: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True}

        app = create_app(
            data_dir=self.data_dir,
            enable_ntfy_listener=False,
        )
        ntfy = NtfyService(
            data_dir=self.data_dir,
            db=app.state.db,
            on_approve=_on_approve,
            on_stop=_on_stop,
            on_dispatch=_on_dispatch,
            http_sender=_mock_sender,
        )
        ntfy.set_remote_pin("k7M2")

        # 无 PIN 消息必须拦截
        await ntfy._process_text_dispatch("放行", message_id="evt_no_pin")
        self.assertEqual(len(events), 0)
        self.assertEqual(ntfy.get_pairing_info()["intercepted_count"], 1)

        # PIN 在前：k7M2 放行
        await ntfy._process_text_dispatch("k7M2 放行", message_id="evt_approve_1")
        # PIN 在后：OK k7M2
        await ntfy._process_text_dispatch("OK k7M2", message_id="evt_approve_2")
        # PIN + 停止
        await ntfy._process_text_dispatch("k7M2 停止", message_id="evt_stop_1")
        # PIN 在中间 + 竖线分隔补充要求
        await ntfy._process_text_dispatch("写一份产品周报 k7M2 | 不超过 500 字", message_id="evt_task_1")

        self.assertEqual(events[0], ("approve", ""))
        self.assertEqual(events[1], ("approve", ""))
        self.assertEqual(events[2], ("stop", ""))
        self.assertEqual(events[3], ("dispatch", "写一份产品周报||不超过 500 字"))

    def test_4_bento_neobrutalism_flip_drawer_and_zero_cdn_frontend(self) -> None:
        """验证前端 Bento 12列网格、新粗野/新拟态材质、三层披露抽屉、FLIP 动画及零外网 CDN 红线。"""
        fe_dir = PROJECT_ROOT / "frontend"
        html = (fe_dir / "index.html").read_text(encoding="utf-8")
        css = (fe_dir / "style.css").read_text(encoding="utf-8")
        js = (fe_dir / "app.js").read_text(encoding="utf-8")
        flip_js = (fe_dir / "flip_animator.js").read_text(encoding="utf-8")

        # 1) 零外网 CDN 红线
        for name, text in (("index.html", html), ("style.css", css), ("app.js", js), ("flip_animator.js", flip_js)):
            self.assertNotRegex(text, r"(cdn\.|unpkg\.com|jsdelivr|googleapis\.com/css|cdnjs)", msg=f"{name} 含外网 CDN")

        # 2) Bento 模块化功能舱与第三层右滑抽屉
        for needle in (
            "bento-12-grid",
            "pod-task",
            "pod-gateway",
            "pod-toolbox",
            'id="detailDrawer"',
            'src="/static/flip_animator.js"',
        ):
            self.assertIn(needle, html)

        # 3) Neobrutalism 硬朗边框阴影 + Neumorphism 内凹/外凸 + 12列/6列/1列响应断点
        for needle in (
            "repeat(12, minmax(0, 1fr))",
            "repeat(6, minmax(0, 1fr))",
            "2.5px solid",
            "5px 5px 0px",
            "inset",
            "dropPulse",
            "nodeBreath",
            "drawerSlideIn",
        ):
            self.assertIn(needle, css)

        # 4) FLIP 动画引擎 + 6 个直白能力词 + 提示词抽屉接口
        self.assertIn("class FlipAnimator", flip_js)
        self.assertIn("cubic-bezier(0.22, 1, 0.36, 1)", flip_js)
        for cap_label in ("写文字", "想方案", "写代码", "看图片", "控电脑", "发汇报"):
            self.assertIn(cap_label, js)
        self.assertIn("/api/workflows/skill-content", js)
        for api_path in ("/api/system/dsh-status", "/api/system/dsh-coordinator"):
            self.assertNotIn(api_path, js)
        for panel_id in ('id="plPodDsh"', 'id="devPodDsh"'):
            self.assertNotIn(panel_id, html)
        for control_id in ('id="gatewayPinInput"', 'id="gatewayNtfyLed"', 'id="gatewayInterceptText"'):
            self.assertIn(control_id, html)
        self.assertIn("updateGatewayStatus(info)", js)

        # 5) 验证静默防弹窗标志与精准错误映射（超时不再误报额度已满）
        cli_src = (PROJECT_ROOT / "app" / "adapters" / "cli_mcp.py").read_text(encoding="utf-8")
        copy_js = (fe_dir / "copy_mapping.js").read_text(encoding="utf-8")
        self.assertIn("CREATE_NO_WINDOW", cli_src)
        self.assertIn("creationflags", cli_src)
        self.assertIn("GEMINI_CLI_TRUST_WORKSPACE", cli_src)
        self.assertIn("当前工具响应超时，已自动切换备用工具继续执行（非额度已满）", copy_js)

        # 6) 验证 P0 前端回归：零未定义 escapeHtml、存在 FLIP.pulse
        self.assertNotIn("escapeHtml(", js)
        self.assertIn("pulse(target", flip_js)

    async def test_5_win_cmd_multiline_uses_stdin_without_truncation(self) -> None:
        """验证 Windows .cmd 脚本遇到多行提示词时自动走 stdin 完整传递，不被 cmd.exe 按换行截断。"""
        if sys.platform != "win32":
            return
        py_echo = self.data_dir / "echo_stdin.py"
        py_echo.write_text("import sys\nprint(sys.stdin.read())\n", encoding="utf-8")
        cmd_script = self.data_dir / "mock_cli.cmd"
        cmd_script.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_echo}"\r\n',
            encoding="utf-8",
        )
        adapter = build_adapter(
            "cli_mcp",
            {
                "command_path": str(cmd_script),
                "args": ["--output-format", "text", "-p", "{prompt}"],
                "timeout_sec": 15,
            },
        )
        res = await adapter.execute("第一行系统设定", "第二行完整用户需求：南京溧水0857硕士")
        self.assertTrue(res.ok, res.error_message)
        self.assertIn("第一行系统设定", res.output)
        self.assertIn("南京溧水0857硕士", res.output)

    async def test_6_final_step_approval_gate_and_security_guards(self) -> None:
        """验证 P0 第4步（最后一步）审批卡点生效、重启僵尸自愈、Host 护栏、skill_path 沙箱及 settings 脱敏。"""
        import asyncio
        import json
        from app.adapters.base import BaseAdapter, ExecuteResult, TestResult

        class _OkAdapter(BaseAdapter):
            adapter_type = "official_api"

            async def test_connection(self) -> TestResult:
                return TestResult(ok=True, latency_ms=1, message="ok")

            async def execute(self, system_prompt: str, user_prompt: str) -> ExecuteResult:
                return ExecuteResult(
                    ok=True,
                    output=json.dumps(
                        {
                            "status": "success",
                            "summary": "审查已通过",
                            "deliverable": "最终成品",
                            "next_action": "finish",
                        },
                        ensure_ascii=False,
                    ),
                    latency_ms=2,
                )

        async def _mock_sender(_url: str, _payload: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True}

        app = create_app(
            data_dir=self.data_dir,
            enable_ntfy_listener=False,
            adapter_factory=lambda _a, _k: _OkAdapter({}),
            ntfy_http_sender=_mock_sender,
        )
        app.state.db.create_agent(
            agent_id="agent_mock_final",
            display_name="模拟终审",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "m"},
            capabilities=["text", "reasoning", "coding"],
        )
        app.state.db.replace_workflow_slots(
            "default",
            [
                {
                    "slot_id": "slot_only_final",
                    "step_order": 1,
                    "role_name": "审查员",
                    "bound_agent_id": "agent_mock_final",
                    "required_capabilities": ["coding"],
                    "skill_path": "skills_builtin/04_reviewer_pro.md",
                    "require_approval": True,
                }
            ],
        )

        # 1) 验证最后一步开启 require_approval=True 必先挂起 waiting_approval，放行后才 completed
        rec = app.state.orchestrator.create_task(prompt="验证终审卡点")
        tid = rec["task_id"]
        runner = asyncio.create_task(app.state.orchestrator.run_task(tid))
        for _ in range(50):
            await asyncio.sleep(0.05)
            cur = app.state.db.get_task_envelope(tid)
            if cur and cur["envelope"].get("task_status") == "waiting_approval":
                break
        cur = app.state.db.get_task_envelope(tid)
        self.assertEqual(cur["envelope"]["task_status"], "waiting_approval")
        self.assertEqual(app.state.dsh.state, "waiting_approval")

        await app.state.orchestrator.approve_task(tid)
        final_detail = await asyncio.wait_for(runner, timeout=5)
        self.assertEqual(final_detail["status"], "completed")
        self.assertEqual(app.state.dsh.state, "completed")

        # 2) 验证 Host 防 DNS Rebinding、skill_path 沙箱拦截与 /api/settings 不暴露 remote_pin
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            r_evil = await client.get("/", headers={"Host": "evil.attacker.com"})
            self.assertEqual(r_evil.status_code, 403)

            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            r_settings = await client.get("/api/settings", headers=headers)
            self.assertEqual(r_settings.status_code, 200)
            self.assertNotIn("remote_pin", r_settings.json().get("settings", {}))

            r_bad_slot = await client.put(
                "/api/workflows/slots",
                headers=headers,
                json={
                    "flow_id": "default",
                    "slots": [
                        {
                            "slot_id": "slot_evil",
                            "step_order": 1,
                            "role_name": "非法读取",
                            "required_capabilities": ["text"],
                            "skill_path": str(self.data_dir / ".dsh_security.json"),
                            "require_approval": False,
                        }
                    ],
                },
            )
            self.assertEqual(r_bad_slot.status_code, 403)

        # 3) 验证启动自愈：僵尸任务与残留 cooldown 工具自动收敛
        stale = app.state.orchestrator.create_task(prompt="模拟异常退出遗留任务")
        app.state.db.update_agent("agent_mock_final", status="cooldown")
        recov = app.state.orchestrator.recover_stale_state_on_startup()
        self.assertGreaterEqual(recov["recovered_tasks"], 1)
        self.assertGreaterEqual(recov["recovered_agents"], 1)
        self.assertEqual(app.state.db.get_task_envelope(stale["task_id"])["envelope"]["task_status"], "stopped")
        self.assertEqual(app.state.db.get_agent("agent_mock_final")["status"], "idle")


if __name__ == "__main__":
    unittest.main(verbosity=2)
