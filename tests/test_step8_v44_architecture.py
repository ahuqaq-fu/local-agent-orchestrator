"""v4.4.0 架构终审验收测试：零硬编码动态 PIN + 防爆破、动态 3 按钮与非阻塞超时跳过并发锁、全量 16 指令路由、智能上下文提取、AI 四段式体检简报及 <=15MB 附件直传。"""

from __future__ import annotations

import asyncio
import json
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

from app.adapters.base import BaseAdapter, ExecuteResult, TestResult
from app.main import create_app
from app.remote_commands import (
    MAX_BRIEF_REPORT_CHARS,
    MAX_REVIEW_CONTEXT_CHARS,
    extract_smart_context,
    parse_remote_command,
)


class _DummyStepAdapter(BaseAdapter):
    adapter_type = "official_api"

    def __init__(self, endpoint_config: dict[str, Any], *, mode: str = "normal") -> None:
        super().__init__(endpoint_config)
        self.mode = mode
        self.calls = 0

    async def test_connection(self) -> TestResult:
        return TestResult(ok=True, latency_ms=1, message="ok")

    async def execute(self, system_prompt: str, user_prompt: str) -> ExecuteResult:
        self.calls += 1
        if "四段式手机体检简报" in system_prompt:
            return ExecuteResult(
                ok=True,
                output=(
                    "一、交付概览\n已完成核心需求分析与代码交付。\n\n"
                    "二、核心提炼\n新增零硬编码动态 PIN、3 按钮非阻塞跳过及全量指令路由。\n\n"
                    "三、风险瑕疵\n未发现阻断级缺陷，建议确认手机频道已绑定。\n\n"
                    "四、审批建议\n建议点击确认归档完成交付。"
                ),
                latency_ms=5,
            )
        return ExecuteResult(
            ok=True,
            output=json.dumps(
                {
                    "status": "success",
                    "summary": f"第 {self.calls} 次执行产出完成",
                    "deliverable": f"详细成果正文（第 {self.calls} 版）：包含完整方案与代码说明，确保字数充足且结构清晰。",
                    "next_action": "continue",
                },
                ensure_ascii=False,
            ),
            latency_ms=4,
        )


class Step8V44ArchitectureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dsh_v44_")
        self.data_dir = Path(self._tmp.name) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.pushed_notifications: list[tuple[str, dict[str, Any]]] = []
        self.pushed_attachments: list[tuple[str, int, dict[str, str]]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def _fake_sender(self, server_url: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.pushed_notifications.append((server_url, payload))
        return {"ok": True, "status_code": 200, "message": "模拟推送成功"}

    async def _fake_attach_sender(self, upload_url: str, raw_bytes: bytes, headers: dict[str, str]) -> dict[str, Any]:
        self.pushed_attachments.append((upload_url, len(raw_bytes), headers))
        return {"ok": True, "status_code": 200, "size_bytes": len(raw_bytes), "message": "模拟附件直传成功"}

    async def _get_token(self, client: httpx.AsyncClient) -> str:
        r = await client.get("/")
        self.assertEqual(r.status_code, 200)
        m = re.search(r'<meta name="dsh-token" content="([^"]+)"', r.text)
        self.assertIsNotNone(m)
        assert m is not None
        return m.group(1)

    async def test_1_zero_hardcoded_pin_bruteforce_lock_and_custom_topics(self) -> None:
        """验证零硬编码 PIN（首次安全锁定）、弱 PIN 拦截、改 PIN 旧码立刻作废、5 次错锁及自定义频道。"""
        app = create_app(
            data_dir=self.data_dir,
            enable_ntfy_listener=False,
            ntfy_http_sender=self._fake_sender,
        )
        ntfy = app.state.ntfy
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            # 1) 首次启动未设 PIN -> 安全锁定，且接口严禁返回明文 remote_pin
            info = (await client.get("/api/ntfy/pairing", headers=headers)).json()
            self.assertNotIn("remote_pin", info)
            self.assertEqual(info["remote_pin_masked"], "")
            self.assertFalse(info["pin_configured"])
            self.assertEqual(info["security_state"], "unconfigured")

            # 未设 PIN 时任何远程指令均被安全拒绝
            locked_res = await ntfy.process_incoming_command("8848 状态", message_id="m_unconf")
            self.assertFalse(locked_res["accepted"])
            self.assertEqual(locked_res["reason"], "pin_not_configured")

            # 2) 拒绝弱 PIN（如 8848 / 1234 / 1111）
            for weak in ("8848", "1234", "1111"):
                r_weak = await client.put("/api/ntfy/pin", headers=headers, json={"pin": weak})
                self.assertEqual(r_weak.status_code, 400)

            # 3) 设定个人 PIN 后立即解锁，且自定义收发频道禁止同名
            r_ok = await client.put("/api/ntfy/pin", headers=headers, json={"pin": "x7K9p"})
            self.assertEqual(r_ok.status_code, 200)
            self.assertTrue(r_ok.json()["pin_configured"])
            self.assertEqual(r_ok.json()["security_state"], "unlocked")

            r_same_topic = await client.put(
                "/api/ntfy/config",
                headers=headers,
                json={"out_topic": "my_same_chan", "in_topic": "my_same_chan"},
            )
            self.assertEqual(r_same_topic.status_code, 400)

            r_custom_topic = await client.put(
                "/api/ntfy/config",
                headers=headers,
                json={"out_topic": "my_log_chan_01", "in_topic": "my_cmd_chan_01"},
            )
            self.assertEqual(r_custom_topic.status_code, 200)
            self.assertEqual(r_custom_topic.json()["out_topic"], "my_log_chan_01")
            self.assertEqual(r_custom_topic.json()["in_topic"], "my_cmd_chan_01")

            # 4) 修改 PIN 后旧 PIN 立即作废
            await client.put("/api/ntfy/pin", headers=headers, json={"pin": "z4W8m"})
            old_pin_res = await ntfy.process_incoming_command("x7K9p 状态", message_id="m_old_pin")
            self.assertFalse(old_pin_res["accepted"])
            self.assertEqual(old_pin_res["reason"], "invalid_pin")

            # 5) 连续 5 次输错触发防暴力破解锁定（旧 PIN 已算第 1 次，再错 4 次即锁）
            for i in range(4):
                res = await ntfy.process_incoming_command(f"wrong_{i} 状态", message_id=f"m_bf_{i}")
                self.assertFalse(res["accepted"])
            self.assertEqual(ntfy.get_pin_lock_state()["security_state"], "bruteforce_locked")
            # 锁定期间即使输入正确 PIN 也会被拒绝
            blocked_good = await ntfy.process_incoming_command("z4W8m 状态", message_id="m_blocked_good")
            self.assertFalse(blocked_good["accepted"])
            self.assertEqual(blocked_good["reason"], "pin_locked")

            # 桌面端重设 PIN 立刻解除防爆破锁定
            await client.put("/api/ntfy/pin", headers=headers, json={"pin": "q9R3n"})
            self.assertEqual(ntfy.get_pin_lock_state()["security_state"], "unlocked")

    async def test_2_timeout_auto_skip_3_buttons_and_atomic_concurrency_lock(self) -> None:
        """验证动态 3 按钮弹窗（clear=True）、超时自动跳过（离席零阻塞）与 SQLite 原子并发防重锁。"""
        adapter = _DummyStepAdapter({})
        app = create_app(
            data_dir=self.data_dir,
            enable_ntfy_listener=False,
            adapter_factory=lambda _a, _k: adapter,
            ntfy_http_sender=self._fake_sender,
        )
        app.state.ntfy.set_remote_pin("v6T2k")
        app.state.db.create_agent(
            agent_id="agent_v44",
            display_name="V44测试工具",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "m"},
            capabilities=["text", "reasoning", "coding"],
        )
        # 配置 2 步：第 1 步开启弹窗询问且超时 1 秒自动跳过，第 2 步不弹窗直接完成
        app.state.db.replace_workflow_slots(
            "default",
            [
                {
                    "slot_id": "slot_p1",
                    "step_order": 1,
                    "role_name": "需求分析员",
                    "bound_agent_id": "agent_v44",
                    "required_capabilities": ["reasoning"],
                    "skill_path": "skills_builtin/01_requirement_analyst.md",
                    "require_approval": True,
                    "ask_popup": True,
                    "timeout_skip_sec": 1,
                },
                {
                    "slot_id": "slot_p2",
                    "step_order": 2,
                    "role_name": "审查员",
                    "bound_agent_id": "agent_v44",
                    "required_capabilities": ["coding"],
                    "skill_path": "skills_builtin/04_reviewer_pro.md",
                    "require_approval": False,
                    "ask_popup": False,
                    "timeout_skip_sec": 0,
                },
            ],
        )

        # 1) 验证 SQLite 原子并发卡点锁：同一 gate_id 并发抢占仅首次成功
        first_claim = app.state.db.claim_gate_decision(
            gate_id="gate_race_001", task_id="t1", decision="skip", source="mobile_remote"
        )
        second_claim = app.state.db.claim_gate_decision(
            gate_id="gate_race_001", task_id="t1", decision="skip", source="timeout_auto_skip"
        )
        self.assertTrue(first_claim)
        self.assertFalse(second_claim)

        # 2) 启动任务且不点任何按钮：1 秒后由后台独立守护线程自动跳过并推完第 2 步完成
        rec = app.state.orchestrator.create_task(prompt="验证超时自动跳过零阻塞")
        detail = await asyncio.wait_for(app.state.orchestrator.run_task(rec["task_id"]), timeout=8.0)
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(adapter.calls, 2)

        # 验证卡点弹窗推送了动态 3 按钮（前 2 个场景动作 + 第 3 个固定「跳过」，clear=True，使用一次性令牌不泄露永久 PIN）
        popup_msgs = [p for _u, p in self.pushed_notifications if "等待确认" in p.get("title", "")]
        self.assertGreaterEqual(len(popup_msgs), 1)
        actions = popup_msgs[0].get("actions") or []
        self.assertEqual(len(actions), 3)
        self.assertEqual(actions[2]["label"], "跳过")
        self.assertTrue(all(a.get("clear") is True for a in actions))
        self.assertTrue(all("v6T2k" not in a.get("body", "") for a in actions))
        self.assertTrue(all(a.get("body", "").startswith("act_") for a in actions))
        # 验证自动跳过日志已记录
        self.assertTrue(any(l["status"] == "auto_skipped" for l in detail["logs"]))

    async def test_3_full_16_remote_commands_ai_brief_smart_context_and_zip_attach(self) -> None:
        """验证全量 4 大类远程指令解析路由、智能多文件上下文压缩、AI 四段式简报（<=1200 字）及 <15MB 附件直传。"""
        # 1) 验证 4 大类全部指令解析准确
        cases = [
            ("状态", "recon", "status"),
            ("看产物", "recon", "view_artifact"),
            ("看日志", "recon", "view_logs"),
            ("汇报现有成果", "review", "brief_report"),
            ("严格审查", "review", "strict_review"),
            ("对比差异", "review", "diff_compare"),
            ("按这个改：把标题改精简", "intervene", "revise_with_note"),
            ("补充要求：控制在300字内", "intervene", "append_extra"),
            ("交给Antigravity", "intervene", "handover_antigravity"),
            ("跳过本步", "intervene", "skip"),
            ("暂停", "intervene", "pause"),
            ("继续", "intervene", "continue"),
            ("重做本步", "intervene", "redo_step"),
            ("回滚", "intervene", "rollback"),
            ("停止", "intervene", "stop"),
            ("发我原件", "deliver", "send_original"),
            ("确认归档", "deliver", "confirm_archive"),
        ]
        for text, exp_cat, exp_act in cases:
            p = parse_remote_command(text)
            self.assertEqual((p.category, p.action), (exp_cat, exp_act), msg=f"指令解析偏差: {text}")

        # 2) 验证复杂多文件目录智能上下文提取不撑爆 8000 字预算
        big_proj = self.data_dir / "mock_big_project"
        big_proj.mkdir(parents=True, exist_ok=True)
        for i in range(60):
            (big_proj / f"module_{i:02d}.py").write_text(f"# module {i}\ndef fn_{i}():\n    return {i}\n" * 40, encoding="utf-8")
        ctx = extract_smart_context(
            original_prompt="帮我审查这个大工程",
            extra_input="重点找安全漏洞",
            deliverable="A" * 20000,
            step_results=[{"step_order": 1, "role_name": "工作实干家", "agent_name": "agy", "summary": "已实现"}],
            workspace_hint=big_proj,
        )
        self.assertLessEqual(len(ctx), MAX_REVIEW_CONTEXT_CHARS)
        self.assertIn("工程目录结构骨架", ctx)
        self.assertIn("中间过长内容已智能压缩", ctx)

        # 3) 端到端测试「汇报现有成果」与「发我原件」附件直传
        adapter = _DummyStepAdapter({})
        app = create_app(
            data_dir=self.data_dir,
            enable_ntfy_listener=False,
            adapter_factory=lambda _a, _k: adapter,
            ntfy_http_sender=self._fake_sender,
        )
        app.state.ntfy.attachment_sender = self._fake_attach_sender
        app.state.ntfy.set_remote_pin("m5P8r")
        app.state.db.create_agent(
            agent_id="agent_reviewer_ai",
            display_name="验收AI",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "m"},
            capabilities=["text", "reasoning", "coding"],
        )
        app.state.db.replace_workflow_slots(
            "default",
            [
                {
                    "slot_id": "slot_one",
                    "step_order": 1,
                    "role_name": "工作实干家",
                    "bound_agent_id": "agent_reviewer_ai",
                    "required_capabilities": ["coding"],
                    "skill_path": "skills_builtin/02_worker.md",
                    "require_approval": False,
                    "ask_popup": False,
                    "timeout_skip_sec": 0,
                }
            ],
        )
        rec = app.state.orchestrator.create_task(prompt="写一个完整工具脚本")
        await app.state.orchestrator.run_task(rec["task_id"])

        # 触发「汇报现有成果」
        r_brief = await app.state.ntfy.process_incoming_command("m5P8r 汇报现有成果", message_id="cmd_brief_1")
        self.assertTrue(r_brief["accepted"])
        report = r_brief["result"]["report"]
        self.assertLessEqual(len(report), MAX_BRIEF_REPORT_CHARS)
        for sec in ("一、交付概览", "二、核心提炼", "三、风险瑕疵", "四、审批建议"):
            self.assertIn(sec, report)

        # 触发「发我原件」：公网 ntfy.sh 默认安全拦截直传压缩包；切为自建私有服务器后正常直传
        r_orig_blocked = await app.state.ntfy.process_incoming_command("发我原件 m5P8r", message_id="cmd_orig_pub")
        self.assertTrue(r_orig_blocked["accepted"])
        self.assertTrue(r_orig_blocked["result"]["attachment"].get("blocked_public_server"))
        self.assertEqual(len(self.pushed_attachments), 0)

        await app.state.ntfy.update_config(server_url="https://ntfy.private.local")
        r_orig = await app.state.ntfy.process_incoming_command("发我原件 m5P8r", message_id="cmd_orig_1")
        self.assertTrue(r_orig["accepted"])
        self.assertEqual(len(self.pushed_attachments), 1)
        self.assertGreater(self.pushed_attachments[0][1], 100)

    def test_4_frontend_zero_hardcoded_pin_and_v44_controls(self) -> None:
        """验证前端零硬编码 8848、节点弹窗/超时跳过控件、自定义频道与远程指令速查表全部就位。"""
        fe = PROJECT_ROOT / "frontend"
        html = (fe / "index.html").read_text(encoding="utf-8")
        js = (fe / "app.js").read_text(encoding="utf-8")
        css = (fe / "style.css").read_text(encoding="utf-8")

        self.assertNotIn("8848", html)
        self.assertNotIn("8848", js)
        for needle in (
            'id="gatewayPinStatusBadge"',
            'id="ntfyPinSecurityBanner"',
            'id="ntfyOutTopicInput"',
            'id="ntfyInTopicInput"',
            'id="remoteCmdCheatsheet"',
            'id="gatewayTestPushBtn"',
        ):
            self.assertIn(needle, html)
        for needle in ("timeout_skip_sec", "ask_popup", "/api/ntfy/commands", "renderPinSecurityStatus"):
            self.assertIn(needle, js)
        for needle in (".pin-security-badge", ".slot-timeout-box", ".cheatsheet-box", ".pod-history", ".history-item-card"):
            self.assertIn(needle, css)
        for needle in ('id="plHistoryPod"', 'id="devHistoryPod"', 'id="plHistorySearch"', 'id="quitAppBtn"'):
            self.assertIn(needle, html)
        for needle in ("loadHistoryTasks", "openHistoryTask", "exportHistoryMarkdown", "/api/system/quit"):
            self.assertIn(needle, js)
        run_src = (PROJECT_ROOT / "run.py").read_text(encoding="utf-8")
        self.assertIn("_NativeTrayController", run_src)
        self.assertIn("window.events.closing", run_src)
        self.assertIn("/internal/show-window", run_src)

    async def test_5_history_panel_export_delete_and_tray_hooks(self) -> None:
        """验证历史问题列表摘要字段、导出 Markdown、删除历史记录及后台托盘唤回/退出接口。"""
        adapter = _DummyStepAdapter({})
        app = create_app(
            data_dir=self.data_dir,
            enable_ntfy_listener=False,
            adapter_factory=lambda _a, _k: adapter,
            ntfy_http_sender=self._fake_sender,
        )
        shown = {"count": 0}
        app.state.show_window_cb = lambda: shown.__setitem__("count", shown["count"] + 1)
        app.state.db.create_agent(
            agent_id="agent_hist",
            display_name="历史测试AI",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "m"},
            capabilities=["text", "reasoning", "coding"],
        )
        app.state.db.replace_workflow_slots(
            "default",
            [
                {
                    "slot_id": "slot_h1",
                    "step_order": 1,
                    "role_name": "工作实干家",
                    "bound_agent_id": "agent_hist",
                    "required_capabilities": ["text"],
                    "skill_path": "skills_builtin/02_worker.md",
                    "require_approval": False,
                    "ask_popup": False,
                    "timeout_skip_sec": 0,
                }
            ],
        )
        rec = app.state.orchestrator.create_task(prompt="历史问题保留测试：整理年度计划", extra_input="分季度列出")
        tid = rec["task_id"]
        await app.state.orchestrator.run_task(tid)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            # 1) 历史列表带 extra_input 与 deliverable_preview
            r_list = await client.get("/api/tasks", headers=headers)
            self.assertEqual(r_list.status_code, 200)
            t_item = r_list.json()["tasks"][0]
            self.assertEqual(t_item["task_id"], tid)
            self.assertEqual(t_item["extra_input"], "分季度列出")
            self.assertTrue(len(t_item["deliverable_preview"]) > 0)

            # 2) 导出 Markdown
            r_exp = await client.get(f"/api/tasks/{tid}/export", headers=headers)
            self.assertEqual(r_exp.status_code, 200)
            self.assertIn("历史问题保留测试：整理年度计划", r_exp.text)

            # 3) 唤回托盘窗口接口
            r_show = await client.post("/internal/show-window")
            self.assertEqual(r_show.status_code, 200)
            self.assertEqual(shown["count"], 1)

            # 4) 删除已完成的历史记录
            r_del = await client.delete(f"/api/tasks/{tid}", headers=headers)
            self.assertEqual(r_del.status_code, 200)
            self.assertTrue(r_del.json()["ok"])
            r_after = await client.get(f"/api/tasks/{tid}", headers=headers)
            self.assertEqual(r_after.status_code, 404)

    async def test_5_security_hardening_cmd_injection_and_ntfy_auth(self) -> None:
        """安全回归测试：防 Windows .cmd 短参注入、防接口泄露明文 PIN、防弱子串绕过与按钮一次性令牌防重放。"""
        from app.adapters.cli_mcp import CliMcpAdapter

        # 1) Windows .cmd 短单行提示词含 & / %VAR% 元字符，严禁拼入 argv，一律走 stdin
        dummy_cmd = self.data_dir / "echo_stdin.cmd"
        dummy_cmd.write_text("@echo off\r\nmore\r\n", encoding="utf-8")
        captured: dict[str, Any] = {}

        class _CaptureCliAdapter(CliMcpAdapter):
            async def _run_exec(self, argv, timeout_sec, *, stdin_text=None, max_out_len=260, env=None):
                captured["argv"] = list(argv)
                captured["stdin"] = stdin_text
                return 0, "ok", ""

        cli = _CaptureCliAdapter(
            {
                "command_path": str(dummy_cmd),
                "args": ["-p", "{prompt}", "--output", "text"],
                "input_mode": "arg",
            }
        )
        res = await cli.execute("", "帮我查下 & calc.exe %APPDATA%")
        self.assertTrue(res.ok)
        if sys.platform == "win32":
            self.assertNotIn("calc.exe", " ".join(captured["argv"]))
            self.assertNotIn("%APPDATA%", " ".join(captured["argv"]))
            self.assertNotIn("-p", captured["argv"])
            self.assertIn("calc.exe", captured["stdin"] or "")

        # 2) ntfy 弱子串绕过拦截 + 独立词元放行 + 一次性按钮令牌防重放与防篡改
        app = create_app(
            data_dir=self.data_dir,
            enable_ntfy_listener=False,
            ntfy_http_sender=self._fake_sender,
        )
        ntfy = app.state.ntfy
        ntfy.set_remote_pin("k9Q4x")

        # 2a) 接口脱敏检查
        pairing = ntfy.get_pairing_info()
        self.assertNotIn("remote_pin", pairing)
        self.assertTrue(pairing["pin_configured"])
        pub = ntfy.get_public_status()
        self.assertNotIn("remote_pin", pub)
        self.assertNotIn("in_topic", pub)
        self.assertNotIn("in_https_url", pub)

        # 2b) 弱子串匹配（夹在长串内部）必须被拒绝
        ok_sub, _ = ntfy.verify_and_clean_pin("订单号2026k9Q4x99 状态")
        self.assertFalse(ok_sub)
        # 独立词元（任意位置，含中文标点）必须通过
        ok_tok, cleaned = ntfy.verify_and_clean_pin("按这个改：k9Q4x 把标题改短")
        self.assertTrue(ok_tok)
        self.assertNotIn("k9Q4x", cleaned)
        self.assertIn("把标题改短", cleaned)

        # 2c) 外发按钮不泄露永久 PIN，支持一次性消费，拒绝重放、拒绝篡改指令、改 PIN 后失效
        actions = ntfy.build_scene_actions(scene="checkpoint_mid", in_url="https://ntfy.sh/in_test")
        self.assertEqual(len(actions), 3)
        for act in actions:
            self.assertNotIn("k9Q4x", act["body"])
            self.assertTrue(act["body"].startswith("act_"))

        # 篡改绑定指令（把「跳过」令牌拿去发「停止」）必须拒绝
        skip_body = actions[2]["body"]
        skip_tok = skip_body.split()[0]
        ok_tamper, _ = ntfy.verify_and_consume_action_token(f"{skip_tok} 停止")
        self.assertFalse(ok_tamper)

        # 合法一次性点击通过
        ok_once, cmd_once = ntfy.verify_and_consume_action_token(skip_body)
        self.assertTrue(ok_once)
        self.assertEqual(cmd_once, "跳过")

        # 重放同一按钮或点击同组兄弟按钮均拒绝
        ok_replay, _ = ntfy.verify_and_consume_action_token(skip_body)
        self.assertFalse(ok_replay)
        ok_sibling, _ = ntfy.verify_and_consume_action_token(actions[0]["body"])
        self.assertFalse(ok_sibling)

        # 重新生成按钮后修改 PIN -> 旧按钮令牌全部失效
        actions2 = ntfy.build_scene_actions(scene="checkpoint_final", in_url="https://ntfy.sh/in_test")
        ntfy.set_remote_pin("p2M7w")
        ok_after_rotate, _ = ntfy.verify_and_consume_action_token(actions2[0]["body"])
        self.assertFalse(ok_after_rotate)

        # 3) JSON 分支严禁无 PIN 绕过；原子计数递增；DPAPI 降级密钥加密；定向 #task_id 与追加截断
        import json as _json
        import time as _time

        now_ts = int(_time.time())
        r_no_pin = await ntfy.process_incoming_command(
            {"cmd_id": "json_bypass_01", "action": "stop", "task_id": "t1", "ts": now_ts}
        )
        self.assertFalse(r_no_pin["accepted"])
        self.assertEqual(r_no_pin["reason"], "invalid_pin")

        r_with_pin = await ntfy.process_incoming_command(
            {"cmd_id": "json_ok_01", "action": "stop", "task_id": "t1", "ts": now_ts, "pin": "p2M7w"}
        )
        self.assertTrue(r_with_pin["accepted"])

        # 原子递增测试
        v1 = app.state.db.increment_user_setting("test_atomic_cnt", 1)
        v2 = app.state.db.increment_user_setting("test_atomic_cnt", 1)
        self.assertEqual((v1, v2), (1, 2))

        # DPAPI 降级存储测试（Windows 下应走 dpapi scheme 且能无损解密）
        from app.security import SecurityManager

        sec = SecurityManager(self.data_dir, force_fallback_vault=True)
        sec.set_secret("ref_dpapi_test", "sk-secret-value-12345")
        self.assertEqual(sec.get_secret("ref_dpapi_test"), "sk-secret-value-12345")
        if sys.platform == "win32":
            raw_vault = _json.loads((self.data_dir / ".vault_fallback.json").read_text(encoding="utf-8"))
            self.assertEqual(raw_vault["entries"]["ref_dpapi_test"]["scheme"], "dpapi")

        # 定向 #task_id 解析与超长 append_extra 截断
        parsed_tid = parse_remote_command("停止 #task_target99")
        self.assertEqual(parsed_tid.action, "stop")
        self.assertEqual(parsed_tid.target_task_id, "task_target99")

        t_a = app.state.orchestrator.create_task(prompt="任务A")
        t_b = app.state.orchestrator.create_task(prompt="任务B")
        self.assertEqual(
            app.state.orchestrator._find_target_task_id(explicit_hint=t_a["task_id"]),
            t_a["task_id"],
        )
        long_cond = "超长约束" * 1000
        await app.state.orchestrator.handle_remote_command(
            parse_remote_command(f"补充要求：{t_b['task_id']} {long_cond}"),
            cmd_id="cmd_long_extra",
        )
        b_detail = app.state.orchestrator.get_task_detail(t_b["task_id"])
        self.assertLessEqual(len(b_detail["envelope"]["extra_input"]), 2100)

    async def test_6_maturity_upgrades_selectors_stats_update_and_slot_toggle(self) -> None:
        """验证第一阶段 4 项成熟度升级：web_selectors.json 热覆盖、任务耗时统计导出、检查更新接口与步骤启用开关。"""
        import json as _json
        from app.adapters.web_playwright import WebPlaywrightAdapter

        # 1) web_selectors.json 热覆盖与失效回退
        (self.data_dir / "web_selectors.json").write_text(
            _json.dumps({"gemini": {"input_selectors": ["#custom-input", "textarea"]}}, ensure_ascii=False),
            encoding="utf-8",
        )
        wp = WebPlaywrightAdapter({"provider": "gemini"})
        prov, spec = wp._resolve_provider(data_dir=self.data_dir)
        self.assertEqual(prov, "gemini")
        self.assertEqual(spec["input_selectors"][0], "#custom-input")

        # 2) 步骤启用/跳过开关 + 任务耗时统计 + Markdown 导出统计简表 + 手动检查更新接口
        adapter = _DummyStepAdapter({})
        app = create_app(
            data_dir=self.data_dir,
            enable_ntfy_listener=False,
            adapter_factory=lambda _a, _k: adapter,
            ntfy_http_sender=self._fake_sender,
        )
        app.state.db.create_agent(
            agent_id="agent_m6",
            display_name="成熟度测试工具",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "m"},
            capabilities=["text", "reasoning", "coding"],
        )
        app.state.db.replace_workflow_slots(
            "default",
            [
                {
                    "slot_id": "slot_on_1",
                    "step_order": 1,
                    "role_name": "需求分析员",
                    "bound_agent_id": "agent_m6",
                    "required_capabilities": ["reasoning"],
                    "require_approval": False,
                    "enabled": True,
                },
                {
                    "slot_id": "slot_off_2",
                    "step_order": 2,
                    "role_name": "文案编辑员",
                    "bound_agent_id": "agent_m6",
                    "required_capabilities": ["text"],
                    "require_approval": False,
                    "enabled": False,
                },
            ],
        )
        rec = app.state.orchestrator.create_task(prompt="验证步骤跳过与统计简表")
        detail = await app.state.orchestrator.run_task(rec["task_id"])
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(adapter.calls, 1)  # 仅跑启用的第 1 步，自动跳过第 2 步
        self.assertEqual(detail["stats"]["steps_executed"], 1)
        self.assertEqual(detail["stats"]["disabled_skip_count"], 1)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}
            r_exp = await client.get(f"/api/tasks/{rec['task_id']}/export", headers=headers)
            self.assertEqual(r_exp.status_code, 200)
            self.assertIn("执行耗时简表", r_exp.text)
            self.assertIn("总耗时", r_exp.text)

            r_upd = await client.get("/api/system/check-update", headers=headers)
            self.assertEqual(r_upd.status_code, 200)
            from app.config import APP_VERSION
            self.assertEqual(r_upd.json()["current_version"], APP_VERSION)

    async def test_7_v101_version_ssot_controls_theme_and_drag_morph(self) -> None:
        """验收 v1.0.1 四项联动升级：单一版本真相源、定向回滚/中断接口、ui_theme 持久化及前端双风与拖拽形变动效。"""
        from app.config import APP_VERSION
        import app as app_pkg

        self.assertEqual(app_pkg.__version__, APP_VERSION)
        self.assertEqual(APP_VERSION, "1.0.1")

        adapter = _DummyStepAdapter({})
        app = create_app(
            data_dir=self.data_dir,
            enable_ntfy_listener=False,
            adapter_factory=lambda _a, _k: adapter,
            ntfy_http_sender=self._fake_sender,
        )
        app.state.db.create_agent(
            agent_id="agent_v101",
            display_name="V101测试工具",
            adapter_type="official_api",
            endpoint_config={"base_url": "https://api.example.com/v1", "model_name": "m"},
            capabilities=["text", "reasoning", "coding"],
        )
        app.state.db.replace_workflow_slots(
            "default",
            [
                {
                    "slot_id": "slot_r1",
                    "step_order": 1,
                    "role_name": "需求分析员",
                    "bound_agent_id": "agent_v101",
                    "required_capabilities": ["reasoning"],
                    "require_approval": False,
                    "enabled": True,
                },
                {
                    "slot_id": "slot_r2",
                    "step_order": 2,
                    "role_name": "工作实干家",
                    "bound_agent_id": "agent_v101",
                    "required_capabilities": ["coding"],
                    "require_approval": True,
                    "ask_popup": True,
                    "timeout_skip_sec": 0,
                    "enabled": True,
                },
            ],
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:12450") as client:
            token = await self._get_token(client)
            headers = {"X-DSH-Token": token}

            # 1) 全量版本号单一真相源校验
            r_health = await client.get("/health")
            self.assertEqual(r_health.json()["version"], APP_VERSION)
            r_info = await client.get("/api/system/info", headers=headers)
            self.assertEqual(r_info.json()["version"], APP_VERSION)
            r_upd = await client.get("/api/system/check-update", headers=headers)
            self.assertEqual(r_upd.json()["current_version"], APP_VERSION)

            # 2) ui_theme 持久化切换（comic <-> minimal，且不破坏 view_mode）
            r_get0 = await client.get("/api/settings", headers=headers)
            self.assertEqual(r_get0.status_code, 200)
            self.assertEqual(r_get0.json()["ui_theme"], "comic")

            r_set_min = await client.post("/api/settings", headers=headers, json={"ui_theme": "minimal"})
            self.assertEqual(r_set_min.status_code, 200)
            self.assertEqual(r_set_min.json()["ui_theme"], "minimal")
            self.assertEqual(r_set_min.json()["view_mode"], "pipeline")

            r_get1 = await client.get("/api/settings", headers=headers)
            self.assertEqual(r_get1.json()["ui_theme"], "minimal")

            # 3) 定向返回上一环节（步骤 >= 2）与定向中断，且不误伤并发的另一任务
            rec1 = app.state.orchestrator.create_task(prompt="多任务A")
            rec2 = app.state.orchestrator.create_task(prompt="多任务B")
            t1_bg = asyncio.create_task(app.state.orchestrator.run_task(rec1["task_id"]))
            t2_bg = asyncio.create_task(app.state.orchestrator.run_task(rec2["task_id"]))

            # 等待两个任务都走到第 2 步 waiting_approval
            for _ in range(40):
                d1 = app.state.orchestrator.get_task_detail(rec1["task_id"])
                d2 = app.state.orchestrator.get_task_detail(rec2["task_id"])
                if d1["status"] == "waiting_approval" and d2["status"] == "waiting_approval":
                    break
                await asyncio.sleep(0.05)

            # 仅对任务 A 调用回滚接口 -> 任务 A 回滚且不中断任务 B
            r_rb = await client.post(f"/api/tasks/{rec1['task_id']}/rollback", headers=headers)
            self.assertEqual(r_rb.status_code, 200)
            self.assertTrue(r_rb.json()["ok"])
            self.assertEqual(app.state.orchestrator.get_task_detail(rec2["task_id"])["status"], "waiting_approval")

            # 仅对任务 B 调用定向中断 -> 任务 B 停止
            r_stop_b = await client.post(f"/api/tasks/{rec2['task_id']}/force-stop", headers=headers)
            self.assertEqual(r_stop_b.status_code, 200)
            await asyncio.wait_for(t2_bg, timeout=5.0)
            self.assertEqual(app.state.orchestrator.get_task_detail(rec2["task_id"])["status"], "stopped")

            # 收尾停止任务 A
            await client.post(f"/api/tasks/{rec1['task_id']}/force-stop", headers=headers)
            await asyncio.wait_for(t1_bg, timeout=5.0)

            # 导出 Markdown 页脚动态带出 APP_VERSION
            r_exp = await client.get(f"/api/tasks/{rec2['task_id']}/export", headers=headers)
            self.assertIn(f"mobirail v{APP_VERSION}", r_exp.text)

        # 4) 前端关键元素、无硬编码 1.0.0、双视觉风格与拖拽形变动效静态验收
        html = (PROJECT_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        css = (PROJECT_ROOT / "frontend" / "style.css").read_text(encoding="utf-8")
        js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

        self.assertNotIn("v1.0.0", html)
        self.assertIn('id="plRollbackBtn"', html)
        self.assertIn('id="plAbortBtn"', html)
        self.assertIn('name="ui_theme"', html)
        self.assertIn(':root[data-theme="minimal"]', css)
        self.assertIn(".is-dragging-morph", css)
        self.assertIn("slotSpringSettle", css)
        self.assertIn("border-radius: 16px 6px 16px 6px", css)
        self.assertIn("loadSystemInfo", js)
        self.assertIn("persistUiTheme", js)
        self.assertIn("is-dragging-morph", js)
        self.assertIn("is-spring-settling", js)

    async def test_8_security_sandbox_workspace_cli_public_ntfy_dpapi_and_profile(self) -> None:
        """安全深度加固回归：工作区白名单+敏感文件屏蔽、CLI LOLBins/批处理元字符/cwd 沙箱、公网 ntfy 脱敏与拦截、DPAPI 本地令牌与浏览器目录沙箱。"""
        import json as _json
        from app.adapters.cli_mcp import CliMcpAdapter
        from app.adapters.web_playwright import WebPlaywrightAdapter
        from app.security import SecurityManager

        # 1) 工作区边界：模型输出里出现宿主机外部目录路径时，严禁自动读盘；白名单目录内亦严禁读取 .env / 私钥
        outside_dir = self.data_dir / "outside_secret_zone"
        outside_dir.mkdir(parents=True, exist_ok=True)
        (outside_dir / "secret_note.py").write_text("SECRET_OUTSIDE_DATA = 'SHOULD_NOT_LEAK'", encoding="utf-8")

        allowed_ws = self.data_dir / "workspace"
        allowed_ws.mkdir(parents=True, exist_ok=True)
        (allowed_ws / ".env").write_text("OPENAI_API_KEY=sk-proj-supersecret1234567890", encoding="utf-8")
        (allowed_ws / "id_rsa").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----", encoding="utf-8")
        (allowed_ws / "safe_app.py").write_text("API_TOKEN = 'sk-leaktest9876543210abcdef'\ndef ok(): return 1\n", encoding="utf-8")

        # 模型输出企图诱导读取 outside_dir -> 必须完全忽略
        ctx_outside = extract_smart_context(
            original_prompt="帮我审查这段代码",
            extra_input="",
            deliverable=f"请查看路径 {outside_dir}",
            step_results=[],
            allowed_workspaces=[allowed_ws],
        )
        self.assertNotIn("SHOULD_NOT_LEAK", ctx_outside)
        self.assertNotIn("工程目录结构骨架", ctx_outside)

        # 白名单目录内：.env / id_rsa 被屏蔽，且代码内疑似 sk- 密钥被自动脱敏
        ctx_inside = extract_smart_context(
            original_prompt=f"请审查 {allowed_ws}",
            extra_input="",
            deliverable="已完成",
            step_results=[],
            allowed_workspaces=[allowed_ws],
        )
        self.assertNotIn("OPENAI_API_KEY", ctx_inside)
        self.assertNotIn("sk-proj-supersecret", ctx_inside)
        self.assertNotIn("sk-leaktest9876543210abcdef", ctx_inside)
        self.assertNotIn("id_rsa", ctx_inside)
        self.assertIn("safe_app.py", ctx_inside)

        # 2) CLI 适配器：禁止高危系统 Shell（powershell.exe / cmd.exe）+ 禁止 .cmd 静态参数带元字符
        if sys.platform == "win32":
            cli_shell = CliMcpAdapter({"command_path": "powershell.exe", "args": ["-NoProfile"]})
            res_shell = await cli_shell.execute("", "hi")
            self.assertFalse(res_shell.ok)
            self.assertIn("安全拦截", res_shell.error_message)

            bad_cmd = self.data_dir / "safe_tool.cmd"
            bad_cmd.write_text("@echo off\r\nmore\r\n", encoding="utf-8")
            cli_bad_args = CliMcpAdapter({"command_path": str(bad_cmd), "args": ["--flag", "foo&calc.exe"]})
            res_bad_args = await cli_bad_args.execute("", "hi")
            self.assertFalse(res_bad_args.ok)
            self.assertIn("安全拦截", res_bad_args.error_message)

        # 3) Playwright profile_dir 严格锁定在 browser_profiles 隔离目录下，拒绝越界指向宿主机浏览器
        wp_bad = WebPlaywrightAdapter({"provider": "gemini", "profile_dir": str(self.data_dir)})
        with self.assertRaises(PermissionError):
            wp_bad._resolve_profile_dir("gemini")

        # 4) Windows 下 .dsh_security.json 本地令牌使用 DPAPI 加密存储，不落明文 token
        sec_dir = self.data_dir / "dpapi_token_check"
        sec_mgr = SecurityManager(sec_dir, force_fallback_vault=True)
        self.assertGreaterEqual(len(sec_mgr.token), 24)
        if sys.platform == "win32":
            raw_sec = _json.loads((sec_dir / ".dsh_security.json").read_text(encoding="utf-8"))
            self.assertEqual(raw_sec.get("scheme"), "dpapi")
            self.assertNotIn("token", raw_sec)
            # 再次实例化应无损解密还原出相同 token
            sec_mgr2 = SecurityManager(sec_dir, force_fallback_vault=True)
            self.assertEqual(sec_mgr2.token, sec_mgr.token)

        # 5) ntfy 外发通知自动脱敏密钥
        app = create_app(data_dir=self.data_dir, enable_ntfy_listener=False, ntfy_http_sender=self._fake_sender)
        payload = app.state.ntfy.build_notification_payload(
            title="结果",
            message="测试输出 sk-supersecretkey1234567890abc",
            include_actions=False,
        )
        self.assertNotIn("sk-supersecretkey1234567890abc", payload["message"])
        self.assertIn("<redacted-secret>", payload["message"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
