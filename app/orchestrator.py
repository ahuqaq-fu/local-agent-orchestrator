"""核心动态调度引擎与防撞车状态机（CAS 乐观锁 + 能力顶班 Fallback + 自动冷却 + 只读看板）。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.adapters import BaseAdapter, ExecuteResult, build_adapter
from app.database import Database
from app.dsh_coordinator import DshCoordinator
from app.envelope import (
    TaskEnvelopePayload,
    parse_and_repair_envelope,
)
from app.power_guard import PowerGuard
from app.remote_commands import (
    MAX_BRIEF_REPORT_CHARS,
    ParsedRemoteCommand,
    build_diff_report,
    build_offline_brief_report,
    extract_smart_context,
    package_task_artifacts_zip,
)
from app.security import SecurityManager
from app.skill_loader import build_step_system_prompt

logger = logging.getLogger(__name__)

MAX_REMOTE_NOTE_CHARS = 2000
MAX_ACCUMULATED_EXTRA_CHARS = 6000
_TASK_ID_HINT_RE = re.compile(r"(?:#|@)?(task_[A-Za-z0-9_-]{4,40})")

AdapterFactory = Callable[[dict[str, Any], str | None], BaseAdapter]


def _default_adapter_factory(agent: dict[str, Any], api_key: str | None) -> BaseAdapter:
    return build_adapter(
        agent["adapter_type"],
        agent["endpoint_config"],
        api_key=api_key,
    )


class CasConflictError(RuntimeError):
    """乐观锁版本号连续冲突达到重试上限。"""


class WorkflowOrchestrator:
    """全自动接力大脑与动态换位调度器。"""

    def __init__(
        self,
        db: Database,
        security: SecurityManager,
        data_dir: Path,
        *,
        adapter_factory: AdapterFactory | None = None,
        cooldown_sec: float = 60.0,
        default_max_revisions: int = 2,
        power_guard: PowerGuard | None = None,
        ntfy_service: Any | None = None,
        dsh: DshCoordinator | None = None,
    ) -> None:
        self.db = db
        self.security = security
        self.data_dir = Path(data_dir).resolve()
        self.board_path = self.data_dir / "任务进度看板.md"
        self.adapter_factory: AdapterFactory = adapter_factory or _default_adapter_factory
        self.cooldown_sec = float(cooldown_sec)
        self.default_max_revisions = int(default_max_revisions)
        self.power_guard = power_guard or PowerGuard()
        self.ntfy_service = ntfy_service
        self.dsh = dsh or DshCoordinator()
        self._cooldown_until: dict[str, float] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._running_tasks: dict[str, asyncio.Task[Any]] = {}
        self._approval_events: dict[str, asyncio.Event] = {}
        self._pending_gates: dict[str, dict[str, Any]] = {}
        self._pause_events: dict[str, asyncio.Event] = {}
        self._agent_override: dict[str, str] = {}
        self._gate_lock = threading.Lock()
        self._watcher_stop = threading.Event()
        self._watcher_thread: threading.Thread | None = None
        self._stop_requested: set[str] = set()
        self._rollback_requested: set[str] = set()
        # 确保默认 4 步标准业务岗位就绪
        self.db.ensure_default_workflow_slots("default")

    def start_timeout_watcher(self) -> None:
        """启动独立后台守护线程：每 0.5 秒巡检待审批卡点超时，离席时非阻塞自动跳过。"""
        if self._watcher_thread is not None and self._watcher_thread.is_alive():
            return
        self._watcher_stop.clear()
        self._watcher_thread = threading.Thread(
            target=self._gate_timeout_thread_loop,
            name="dsh-gate-timeout-watcher",
            daemon=True,
        )
        self._watcher_thread.start()

    def stop_timeout_watcher(self) -> None:
        self._watcher_stop.set()

    def _gate_timeout_thread_loop(self) -> None:
        while not self._watcher_stop.is_set():
            now = time.time()
            expired_list: list[dict[str, Any]] = []
            with self._gate_lock:
                for gate in list(self._pending_gates.values()):
                    dl = float(gate.get("deadline_ts") or 0.0)
                    if dl > 0.0 and now >= dl and not gate.get("resolved"):
                        expired_list.append(gate)

            for gate in expired_list:
                claimed = self.db.claim_gate_decision(
                    gate_id=gate["gate_id"],
                    task_id=gate["task_id"],
                    decision="skip",
                    source="timeout_auto_skip",
                )
                if not claimed:
                    continue
                with self._gate_lock:
                    gate["resolved"] = True
                    gate["decision"] = "skip"
                    gate["source"] = "timeout_auto_skip"
                ev: asyncio.Event | None = gate.get("event")
                loop: asyncio.AbstractEventLoop | None = gate.get("loop")
                if ev is not None and loop is not None and not loop.is_closed():
                    loop.call_soon_threadsafe(ev.set)
            self._watcher_stop.wait(0.5)

    def _resolve_pending_gate(
        self,
        task_id: str,
        *,
        decision: str,
        source: str,
        note: str = "",
    ) -> dict[str, Any]:
        """
        使用 SQLite 原子锁安全解决等待中的卡点：
        防止按钮点击与超时自动跳过在同一毫秒并发触发导致重复流转。
        """
        with self._gate_lock:
            gate = self._pending_gates.get(task_id)
        if gate is None:
            return {"ok": False, "reason": "no_pending_gate", "task_id": task_id, "message": "该任务当前未处于弹窗等待状态"}

        claimed = self.db.claim_gate_decision(
            gate_id=gate["gate_id"],
            task_id=task_id,
            decision=decision,
            source=source,
        )
        if not claimed:
            existing = self.db.get_gate_decision(gate["gate_id"])
            prev_src = existing.get("source") if existing else "other"
            return {
                "ok": False,
                "already_decided": True,
                "task_id": task_id,
                "message": f"该卡点已由 {prev_src} 率先完成流转，已自动防重拦截",
            }

        with self._gate_lock:
            gate["resolved"] = True
            gate["decision"] = decision
            gate["source"] = source
            gate["note"] = note
        ev: asyncio.Event | None = gate.get("event")
        if ev is not None:
            ev.set()
        return {"ok": True, "task_id": task_id, "decision": decision, "gate_id": gate["gate_id"]}

    # -------- 启动自愈：收敛重启残留僵尸任务与失效冷却态 --------
    def recover_stale_state_on_startup(self) -> dict[str, int]:
        """进程启动时自动清理异常退出/重启遗留的僵尸任务与永久冷却工具，防止阻塞手机放行与调度。"""
        recovered_tasks = 0
        recovered_agents = 0

        for agent in self.db.list_agents(status="cooldown"):
            self.db.update_agent(agent["agent_id"], status="idle")
            recovered_agents += 1

        for row in self.db.list_task_envelopes(limit=100):
            task_status = str(row.get("envelope", {}).get("task_status") or "")
            if task_status in ("queued", "running", "waiting_approval"):
                tid = row["task_id"]
                new_env = {
                    **row["envelope"],
                    "task_status": "stopped",
                    "summary": "软件已重启，上次未完成的任务已自动收口停止（可随时重新发起）",
                }
                self.db.update_envelope_cas_once(
                    task_id=tid,
                    expected_version=row["version"],
                    envelope_data=new_env,
                    current_slot_id=row.get("current_slot_id"),
                    author_agent=row.get("author_agent"),
                    lock_state="stopped",
                )
                self.db.add_execution_log(
                    task_id=tid,
                    slot_id=row.get("current_slot_id"),
                    agent_id="system",
                    status="stopped",
                    summary="软件启动自检：上次退出时遗留的未完成任务已自动收口为停止态",
                    duration_ms=0,
                )
                recovered_tasks += 1

        if recovered_tasks:
            try:
                self.render_readonly_board()
            except Exception:
                pass
        return {"recovered_tasks": recovered_tasks, "recovered_agents": recovered_agents}

    # -------- 冷却管理 --------
    def mark_agent_cooldown(
        self,
        agent_id: str,
        *,
        cooldown_sec: float | None = None,
    ) -> None:
        duration = self.cooldown_sec if cooldown_sec is None else float(cooldown_sec)
        self._cooldown_until[agent_id] = time.monotonic() + max(0.0, duration)
        self.db.update_agent(agent_id, status="cooldown")

    def recover_expired_cooldowns(self) -> list[str]:
        """自动将冷却期满的工具恢复为 idle 状态。"""
        now = time.monotonic()
        recovered: list[str] = []
        for aid, until in list(self._cooldown_until.items()):
            if now >= until:
                del self._cooldown_until[aid]
                agent = self.db.get_agent(aid)
                if agent and agent["status"] == "cooldown":
                    self.db.update_agent(aid, status="idle")
                    recovered.append(aid)
        return recovered

    # -------- 乐观锁并发更新（CAS 防覆盖） --------
    async def update_envelope_cas(
        self,
        task_id: str,
        mutate_fn: Callable[[dict[str, Any]], tuple[dict[str, Any], str | None, str | None, str | None]],
        *,
        expected_version: int | None = None,
        max_retries: int = 3,
    ) -> tuple[dict[str, Any], int]:
        """
        基于版本号的乐观锁更新（CAS）。
        若 rowcount == 0，重新读取最新记录并做最多 max_retries 次退避重试，杜绝并发覆盖。
        返回: (最新 task_envelopes 记录, 触发冲突重试次数)
        """
        retries = 0
        for attempt in range(max_retries + 1):
            latest = self.db.get_task_envelope(task_id)
            if not latest:
                raise KeyError(f"任务不存在: {task_id}")
            use_version = (
                int(expected_version)
                if (attempt == 0 and expected_version is not None)
                else int(latest["version"])
            )
            next_env, next_slot_id, next_author, next_lock = mutate_fn(latest)
            updated_ok = self.db.update_envelope_cas_once(
                task_id=task_id,
                expected_version=use_version,
                envelope_data=next_env,
                current_slot_id=next_slot_id,
                author_agent=next_author,
                lock_state=next_lock,
            )
            if updated_ok:
                refreshed = self.db.get_task_envelope(task_id)
                assert refreshed is not None
                return refreshed, retries

            retries += 1
            if attempt < max_retries:
                await asyncio.sleep(0.02 * (attempt + 1))

        raise CasConflictError(f"任务 {task_id} 乐观锁更新连续冲突 {max_retries} 次")

    # -------- 岗位解耦与能力标签自动顶班（Fallback） --------
    def _agent_matches_capabilities(
        self,
        agent: dict[str, Any],
        required_caps: list[str],
    ) -> bool:
        have = {str(c).lower() for c in (agent.get("capabilities") or [])}
        need = {str(c).lower() for c in (required_caps or []) if str(c).strip()}
        return need.issubset(have)

    def resolve_agent_for_slot(
        self,
        slot: dict[str, Any],
        *,
        exclude_agent_ids: set[str] | None = None,
    ) -> tuple[dict[str, Any] | None, bool, str]:
        """
        为岗位槽位解析最优执行体：
        1. 优先选用 bound_agent_id（需处于 idle 且能力标签全覆盖）；
        2. 否则自动在所有 idle 工具中按能力标签完全覆盖 + 健康度排序挑选备用工具顶班。
        返回: (选中的 agent 或 None, 是否触发顶班, 切换原因说明)
        """
        self.recover_expired_cooldowns()
        excluded = exclude_agent_ids or set()
        req_caps = list(slot.get("required_capabilities") or ["text"])
        bound_id = slot.get("bound_agent_id")
        fallback_reason = ""

        if bound_id:
            bound = self.db.get_agent(bound_id)
            if (
                bound
                and bound["agent_id"] not in excluded
                and bound["status"] == "idle"
                and self._agent_matches_capabilities(bound, req_caps)
            ):
                return bound, False, ""
            if not bound:
                fallback_reason = f"指定工具 {bound_id} 不存在"
            elif bound["agent_id"] in excluded:
                fallback_reason = f"原定工具「{bound['display_name']}」本步未能完成"
            elif bound["status"] != "idle":
                fallback_reason = f"原定工具「{bound['display_name']}」处于 {bound['status']} 状态"
            else:
                fallback_reason = f"原定工具「{bound['display_name']}」不具备所需能力标签 {req_caps}"

        candidates = [
            a
            for a in self.db.list_agents(status="idle")
            if a["agent_id"] not in excluded and self._agent_matches_capabilities(a, req_caps)
        ]
        if not candidates:
            return None, bool(bound_id), fallback_reason or f"没有具备能力 {req_caps} 的可用工具"

        # 按健康度排序：最近测通优先，其次按最近更新优先
        candidates.sort(
            key=lambda a: (1 if a.get("last_test_ok") else 0, str(a.get("updated_at") or "")),
            reverse=True,
        )
        chosen = candidates[0]
        is_fallback = bool(bound_id) or bool(excluded)
        return chosen, is_fallback, fallback_reason

    # -------- 创建与后台派发任务 --------
    def create_task(
        self,
        *,
        prompt: str,
        extra_input: str = "",
        flow_id: str = "default",
        max_revisions: int | None = None,
    ) -> dict[str, Any]:
        slots = self.db.ensure_default_workflow_slots(flow_id)
        if not slots:
            raise ValueError(f"工作流 {flow_id} 没有任何岗位槽位")

        task_id = f"task_{secrets.token_hex(5)}"
        initial_envelope: dict[str, Any] = {
            "task_id": task_id,
            "flow_id": flow_id,
            "task_status": "queued",
            "original_prompt": prompt.strip(),
            "extra_input": extra_input.strip(),
            "max_revisions": self.default_max_revisions if max_revisions is None else int(max_revisions),
            "revisions_used": 0,
            "summary": "任务已创建，等待流水线启动",
            "deliverable": "",
            "latest_envelope": None,
            "step_results": [],
        }
        record = self.db.create_task_envelope(
            task_id=task_id,
            flow_id=flow_id,
            current_slot_id=slots[0]["slot_id"],
            author_agent="system",
            envelope_data=initial_envelope,
            lock_state="queued",
        )
        self.db.add_execution_log(
            task_id=task_id,
            slot_id=None,
            agent_id="system",
            status="queued",
            summary=f"任务已创建（共 {len(slots)} 个岗位槽位）",
            duration_ms=0,
        )
        self.render_readonly_board()
        return record

    def launch_task_background(self, task_id: str) -> asyncio.Task[Any]:
        """在后台事件循环中异步启动任务调度，并保持强引用直至完成。"""
        t = asyncio.create_task(self.run_task(task_id))
        self._bg_tasks.add(t)
        self._running_tasks[task_id] = t

        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(done_task)
            if self._running_tasks.get(task_id) is done_task:
                self._running_tasks.pop(task_id, None)

        t.add_done_callback(_cleanup)
        return t

    async def approve_task(
        self,
        task_id: str = "",
        *,
        decision: str = "continue",
        source: str = "mobile_remote",
        note: str = "",
    ) -> dict[str, Any]:
        """放行/跳过/重做/回滚/归档处于 waiting_approval 挂起状态的任务（受 SQLite 原子并发卡点锁保护）。"""
        target_id = task_id.strip()
        if not target_id or target_id == "test_ping":
            if target_id == "test_ping":
                return {"ok": True, "action": decision, "message": f"已收到手机端【{decision}】测试指令"}
            for item in self.list_tasks(limit=20):
                if item["status"] == "waiting_approval":
                    target_id = item["task_id"]
                    break
        if not target_id:
            return {"ok": False, "message": "当前没有等待确认放行的任务"}

        if target_id in self._pending_gates:
            res = self._resolve_pending_gate(target_id, decision=decision, source=source, note=note)
            if not res.get("ok"):
                return res
            label_map = {
                "skip": "已跳过当前询问卡点，继续推进流水线",
                "continue": "已收到放行指令，继续执行",
                "redo": f"已收到重做指令，原地重跑本步{('（意见：' + note[:60] + '）') if note else ''}",
                "rollback": "已收到回滚指令，退回上一步重新执行",
                "archive": "已收到确认归档指令，正在完成最终验收归档",
            }
            self.db.add_execution_log(
                task_id=target_id,
                slot_id=None,
                agent_id=source,
                status="approved" if decision in ("continue", "skip", "archive") else decision,
                summary=label_map.get(decision, f"已执行卡点决策：{decision}"),
                duration_ms=0,
            )
            return {"ok": True, "task_id": target_id, "decision": decision, "message": label_map.get(decision, "已放行")}

        ev = self._approval_events.get(target_id)
        if ev is not None:
            self.db.add_execution_log(
                task_id=target_id,
                slot_id=None,
                agent_id=source,
                status="approved",
                summary="已收到放行指令，继续执行下一步骤",
                duration_ms=0,
            )
            ev.set()
            return {"ok": True, "task_id": target_id, "message": f"任务 {target_id} 已放行"}
        return {"ok": False, "task_id": target_id, "message": "该任务当前未处于等待审批状态"}

    def _find_target_task_id(self, prefer_waiting: bool = False, explicit_hint: str = "") -> str:
        """定位当前最相关的活跃或最近任务 ID（支持手机指令携带 #task_xxx 定向控制，避免多任务并发误命中）。"""
        if explicit_hint:
            m = _TASK_ID_HINT_RE.search(explicit_hint)
            if m:
                candidate = m.group(1)
                if self.db.get_task_envelope(candidate) is not None:
                    return candidate
                for item in self.list_tasks(limit=30):
                    if item["task_id"].startswith(candidate):
                        return item["task_id"]
        tasks = self.list_tasks(limit=20)
        if prefer_waiting:
            for item in tasks:
                if item["status"] == "waiting_approval":
                    return item["task_id"]
        for item in tasks:
            if item["status"] in ("waiting_approval", "running", "paused", "queued"):
                return item["task_id"]
        return tasks[0]["task_id"] if tasks else ""

    async def _run_ai_review_brief(self, detail: dict[str, Any], *, strict_mode: bool = False) -> str:
        """
        调用智能上下文提取器 + 可用验收 AI 生成 <=1200 字的四段式手机体检简报；
        若当前无可用外部 AI 或调用超时，自动降级为离线结构化体检简报，确保手机指令永不无响应。
        """
        # 严格工作区白名单：默认仅允许 data_dir/workspace，禁止从模型输出自动扫描宿主机任意目录
        allowed_roots = [self.data_dir / "workspace"]
        raw_ws = (self.db.get_user_setting("allowed_workspaces", "") or "").strip()
        if raw_ws:
            for item in raw_ws.splitlines():
                clean_p = item.strip()
                if clean_p:
                    allowed_roots.append(Path(clean_p))
        smart_ctx = extract_smart_context(
            original_prompt=str(detail.get("original_prompt") or ""),
            extra_input=str(detail.get("envelope", {}).get("extra_input") or ""),
            deliverable=str(detail.get("deliverable") or ""),
            step_results=list(detail.get("step_results") or []),
            allowed_workspaces=allowed_roots,
        )
        review_agents = [
            a for a in self.db.list_agents(status="idle")
            if a.get("adapter_type") != "web_playwright"
            and any(c in (a.get("capabilities") or []) for c in ("reasoning", "coding", "text"))
        ]
        review_agents.sort(key=lambda a: (1 if a.get("last_test_ok") else 0, str(a.get("updated_at") or "")), reverse=True)

        if review_agents:
            chosen = review_agents[0]
            sys_prompt = (
                "你是资深技术验收审查官，请基于给定上下文输出一份适合手机阅读的【严格缺陷审查报告】（总字数严格不超过 1200 字），"
                "逐条列出安全风险、逻辑漏洞、边界隐患与修改建议。"
                if strict_mode
                else "你是资深交付验收官，请基于原始需求与最新产物输出【严格 1200 字以内】的四段式手机体检简报，"
                "必须包含且仅包含以下四节：\n"
                "一、交付概览（进度、体量与整体完成度）\n"
                "二、核心提炼（关键产出要点）\n"
                "三、风险瑕疵（发现的缺陷、缺漏或待确认点）\n"
                "四、审批建议（明确建议确认归档、重做本步或具体修改方向）"
            )
            try:
                api_key = self.security.get_secret(chosen["key_ref"]) if chosen.get("key_ref") else None
                adapter = self.adapter_factory(chosen, api_key)
                res = await asyncio.wait_for(adapter.execute(sys_prompt, smart_ctx), timeout=45.0)
                if res.ok and res.output.strip():
                    return res.output.strip()[:MAX_BRIEF_REPORT_CHARS]
            except Exception:
                pass

        return build_offline_brief_report(
            task_id=str(detail.get("task_id") or ""),
            status=str(detail.get("status") or ""),
            original_prompt=str(detail.get("original_prompt") or ""),
            deliverable=str(detail.get("deliverable") or ""),
            step_results=list(detail.get("step_results") or []),
            logs=list(detail.get("logs") or []),
        )

    async def handle_remote_command(self, parsed: ParsedRemoteCommand, cmd_id: str) -> dict[str, Any]:
        """
        全量 4 大类 16 条手机远程指令路由器（严格遵循 dsh 仅做路由/汇报、不改任务架构的权责底线）：
        - 侦察类：status / view_artifact / view_logs
        - 验收类：brief_report / strict_review / diff_compare
        - 干预类：revise_with_note / append_extra / handover_antigravity / skip / pause / continue / redo_step / rollback / stop
        - 交付类：send_original / confirm_archive
        """
        action = parsed.action
        task_id = self._find_target_task_id(
            prefer_waiting=(action in ("skip", "continue", "redo_step", "rollback", "confirm_archive", "revise_with_note")),
            explicit_hint=parsed.target_task_id,
        )

        async def _push(title: str, msg: str, *, scene: str = "checkpoint_mid", actions: bool = False, priority: int = 3) -> None:
            if self.ntfy_service is not None:
                try:
                    tagged_title = f"{title} [#{task_id}]" if (task_id and task_id not in title) else title
                    await self.ntfy_service.send_mobile_notification(
                        title=tagged_title,
                        message=msg,
                        task_id=task_id,
                        include_actions=actions,
                        scene=scene,
                        priority=priority,
                    )
                except Exception:
                    pass

        # ---- 1. 侦察类 ----
        if action == "status":
            snap = self.dsh.get_snapshot()
            detail = self.get_task_detail(task_id) if task_id else None
            gate_info = self._pending_gates.get(task_id) if task_id else None
            countdown = ""
            if gate_info and float(gate_info.get("deadline_ts") or 0) > 0:
                rem = max(0, int(float(gate_info["deadline_ts"]) - time.time()))
                countdown = f"\n卡点倒计时：{rem} 秒后自动跳过"
            if detail:
                msg = (
                    f"任务：{detail['task_id']}\n"
                    f"状态：{detail['status']} | 协调员：{snap['coordinator_name']} ({snap['state_label']})\n"
                    f"当前节点：步骤 {snap['current_step']}/{snap['total_steps']} · {snap['current_role']}\n"
                    f"最新摘要：{detail.get('summary') or '等待中'}{countdown}"
                )
            else:
                msg = f"当前无活跃任务。协调员 {snap['coordinator_name']} 待命监听中。"
            await _push("📊 流水线实时状态", msg, actions=bool(gate_info), scene="checkpoint_mid")
            return {"ok": True, "action": action, "task_id": task_id, "message": msg}

        if action == "view_artifact":
            if not task_id:
                msg = "暂无可查看的产物记录。"
                await _push("📄 产物预览", msg)
                return {"ok": False, "action": action, "message": msg}
            detail = self.get_task_detail(task_id) or {}
            deliv = str(detail.get("deliverable") or "（当前尚未生成正文产物）").strip()
            msg = f"任务 {task_id} 最新产物（共 {len(deliv)} 字）：\n\n{deliv[:950]}"
            await _push("📄 最新产物预览", msg, actions=True, scene="brief_report")
            return {"ok": True, "action": action, "task_id": task_id, "message": msg}

        if action == "view_logs":
            if not task_id:
                msg = "暂无执行日志。"
                await _push("🧾 执行日志", msg)
                return {"ok": False, "action": action, "message": msg}
            logs = self.db.list_execution_logs(task_id)[-8:]
            lines = [f"• [{l['status']}] {str(l.get('summary') or '')[:110]}" for l in logs]
            msg = f"任务 {task_id} 最近 {len(lines)} 条日志：\n" + ("\n".join(lines) or "无记录")
            await _push("🧾 流水线执行日志", msg)
            return {"ok": True, "action": action, "task_id": task_id, "message": msg}

        # ---- 2. 验收类 ----
        if action in ("brief_report", "strict_review"):
            if not task_id:
                msg = "当前没有可验收的任务成果。"
                await _push("📋 成果验收汇报", msg)
                return {"ok": False, "action": action, "message": msg}
            detail = self.get_task_detail(task_id) or {}
            report = await self._run_ai_review_brief(detail, strict_mode=(action == "strict_review"))
            title = "🔍 严格审查风险清单" if action == "strict_review" else "📋 现有成果手机体检简报"
            await _push(title, report, actions=True, scene="brief_report", priority=4)
            return {"ok": True, "action": action, "task_id": task_id, "report": report, "message": report}

        if action == "diff_compare":
            if not task_id:
                msg = "暂无任务产物可供对比差异。"
                await _push("🔀 产物差异对比", msg)
                return {"ok": False, "action": action, "message": msg}
            detail = self.get_task_detail(task_id) or {}
            diff_text = build_diff_report(step_results=list(detail.get("step_results") or []))
            await _push("🔀 版本差异对比", diff_text, actions=True, scene="brief_report")
            return {"ok": True, "action": action, "task_id": task_id, "message": diff_text}

        # ---- 3. 干预类 ----
        if action == "skip":
            res = await self.approve_task(task_id, decision="skip", source="mobile_remote")
            await _push("⏭️ 已跳过当前询问卡点", str(res.get("message") or "流水线继续推进"), priority=3)
            return res

        if action == "continue":
            # 优先解除暂停，再尝试解锁审批卡点
            pe = self._pause_events.pop(task_id, None) if task_id else None
            if pe is not None:
                pe.set()
                await self.update_envelope_cas(
                    task_id,
                    lambda cur: ({**cur["envelope"], "task_status": "running"}, cur["current_slot_id"], cur["author_agent"], "running"),
                )
                msg = f"任务 {task_id} 已解除暂停，继续运行"
                await _push("▶️ 流水线已继续", msg)
                return {"ok": True, "action": "continue", "task_id": task_id, "message": msg}
            res = await self.approve_task(task_id, decision="continue", source="mobile_remote")
            await _push("✅ 已收到手机放行口令", str(res.get("message") or "卡点已解锁"), priority=3)
            return res

        if action == "pause":
            if not task_id or task_id not in self._running_tasks:
                msg = "当前没有正在运行中的任务可暂停"
                await _push("⏸️ 暂停提示", msg)
                return {"ok": False, "action": action, "message": msg}
            ev = asyncio.Event()
            self._pause_events[task_id] = ev
            await self.update_envelope_cas(
                task_id,
                lambda cur: ({**cur["envelope"], "task_status": "paused", "summary": "任务已由手机远程暂停，发送「PIN + 继续」恢复"}, cur["current_slot_id"], cur["author_agent"], "paused"),
            )
            msg = f"任务 {task_id} 将在当前步骤安全点暂停，发送「你的PIN 继续」即可恢复"
            await _push("⏸️ 流水线已暂停", msg)
            return {"ok": True, "action": action, "task_id": task_id, "message": msg}

        if action == "redo_step":
            res = await self.approve_task(task_id, decision="redo", source="mobile_remote")
            await _push("🔄 已触发重做本步", str(res.get("message") or "正在重跑当前步骤"), priority=4)
            return res

        if action == "rollback":
            res = await self.rollback_task(task_id, source="mobile_remote")
            await _push("⏪ 已触发回滚上一步", str(res.get("message") or "正在退回上一步"), priority=4)
            return res

        if action == "revise_with_note":
            note = parsed.argument.strip()[:MAX_REMOTE_NOTE_CHARS]
            if not task_id:
                msg = "暂无可修改的目标任务"
                await _push("✏️ 修改提示", msg)
                return {"ok": False, "action": action, "message": msg}
            if task_id in self._pending_gates:
                res = await self.approve_task(task_id, decision="redo", source="mobile_remote", note=note)
                await _push("✏️ 已注入修改意见并重做本步", f"修改意见：{note[:180]}", priority=4)
                return res
            # 若任务已完结，基于原产物自动发起定向修订任务（严格限制累计上下文长度防膨胀）
            detail = self.get_task_detail(task_id) or {}
            base_prompt = str(detail.get("original_prompt") or "").strip()
            if len(base_prompt) > MAX_ACCUMULATED_EXTRA_CHARS - len(note) - 80:
                keep = max(400, MAX_ACCUMULATED_EXTRA_CHARS - len(note) - 100)
                base_prompt = base_prompt[:keep] + "\n...（历史修订已截断）"
            new_rec = self.create_task(
                prompt=f"{base_prompt}\n\n【用户手机定向修改意见】\n{note}",
                extra_input=f"基于上一版成果修订：{str(detail.get('deliverable') or '')[:1500]}",
            )
            self.launch_task_background(new_rec["task_id"])
            msg = f"已基于原成果发起定向修订任务 {new_rec['task_id']}，意见：{note[:120]}"
            await _push("✏️ 已启动定向修订流水线", msg, actions=True, scene="checkpoint_mid", priority=4)
            return {"ok": True, "action": action, "task_id": new_rec["task_id"], "message": msg}

        if action == "append_extra":
            cond = parsed.argument.strip()[:MAX_REMOTE_NOTE_CHARS]
            if not task_id:
                msg = "当前没有活跃任务可追加要求"
                await _push("➕ 补充要求提示", msg)
                return {"ok": False, "action": action, "message": msg}

            def _append_bounded_extra(cur: dict[str, Any]) -> tuple[dict[str, Any], str, str, str | None]:
                prev = str(cur["envelope"].get("extra_input") or "").strip()
                merged = (f"{prev}\n[手机追加要求] {cond}").strip() if prev else f"[手机追加要求] {cond}"
                if len(merged) > MAX_ACCUMULATED_EXTRA_CHARS:
                    merged = "...（早期补充要求已截断）\n" + merged[-(MAX_ACCUMULATED_EXTRA_CHARS - 24):]
                return (
                    {**cur["envelope"], "extra_input": merged},
                    cur["current_slot_id"],
                    cur["author_agent"],
                    None,
                )

            await self.update_envelope_cas(task_id, _append_bounded_extra)
            msg = f"已向任务 {task_id} 追加补充要求：{cond[:150]}"
            await _push("➕ 补充要求已注入", msg)
            return {"ok": True, "action": action, "task_id": task_id, "message": msg}

        if action == "handover_antigravity":
            agy_agent = next(
                (a for a in self.db.list_agents(status="idle") if "antigravity" in a["display_name"].lower() or a["agent_id"] == "builtin_antigravity"),
                None,
            )
            if agy_agent is None:
                msg = "未找到可用的 Antigravity 执行器，请先在电脑端确认其状态为就绪"
                await _push("⚠️ 切换失败", msg)
                return {"ok": False, "action": action, "message": msg}
            if task_id:
                self._agent_override[task_id] = agy_agent["agent_id"]
                if task_id in self._pending_gates:
                    await self.approve_task(task_id, decision="redo", source="mobile_remote", note="已切交 Antigravity 接管重做本步")
            msg = f"已将任务 {task_id or '后续步骤'} 优先交由「{agy_agent['display_name']}」接管执行"
            await _push("🤖 已交由 Antigravity 接管", msg, priority=4)
            return {"ok": True, "action": action, "task_id": task_id, "agent_id": agy_agent["agent_id"], "message": msg}

        if action == "stop":
            res = await self.force_stop_task(task_id)
            await _push("🛑 流水线已紧急停止", str(res.get("message") or "任务已停止"), priority=4)
            return res

        # ---- 4. 交付类 ----
        if action in ("send_original", "confirm_archive"):
            if not task_id:
                msg = "暂无可打包发送的任务产物"
                await _push("📦 交付提示", msg)
                return {"ok": False, "action": action, "message": msg}

            if action == "confirm_archive" and task_id in self._pending_gates:
                await self.approve_task(task_id, decision="archive", source="mobile_remote")

            detail = self.get_task_detail(task_id) or {}
            zip_path, size_bytes = package_task_artifacts_zip(
                data_dir=self.data_dir,
                task_id=task_id,
                detail=detail,
                archive_mode=(action == "confirm_archive"),
            )
            attach_res: dict[str, Any] = {"ok": False, "message": "未配置 ntfy 附件服务"}
            if self.ntfy_service is not None:
                attach_res = await self.ntfy_service.send_file_attachment(
                    file_path=zip_path,
                    title="📦 成果归档成品原件" if action == "confirm_archive" else "📦 最新任务成果原件",
                    message=f"任务 {task_id} 成果压缩包（{size_bytes / 1024:.1f} KB）",
                )
            if not attach_res.get("ok"):
                await _push(
                    "📦 成果打包完成",
                    f"{attach_res.get('message')}\n本地归档路径：{zip_path}",
                    priority=4,
                )
            self.db.add_execution_log(
                task_id=task_id,
                slot_id=None,
                agent_id="mobile_remote",
                status="archived" if action == "confirm_archive" else "exported",
                summary=f"成果已打包至 {zip_path.name}（{size_bytes / 1024:.1f} KB），手机直传：{'成功' if attach_res.get('ok') else attach_res.get('message')}",
                duration_ms=0,
            )
            return {
                "ok": True,
                "action": action,
                "task_id": task_id,
                "zip_path": str(zip_path),
                "size_bytes": size_bytes,
                "attachment": attach_res,
                "message": str(attach_res.get("message") or f"已打包至 {zip_path}"),
            }

        return {"ok": False, "action": action, "message": f"未识别的远程指令：{action}"}

    async def rollback_task(self, task_id: str = "", *, source: str = "desktop_ui") -> dict[str, Any]:
        """定向回滚指定任务至上一环节（支持 waiting_approval / running / paused 且当前步骤 > 1）。"""
        target_id = str(task_id or "").lstrip("#").strip()
        if not target_id:
            return {"ok": False, "message": "未指定目标任务编号，无法执行返回上一环节"}

        detail = self.get_task_detail(target_id)
        if not detail:
            return {"ok": False, "task_id": target_id, "message": "找不到对应的任务记录"}

        status = str(detail.get("status") or "").lower()
        if status not in ("running", "waiting_approval", "paused"):
            return {"ok": False, "task_id": target_id, "message": "仅运行中、暂停中或等待放行的任务支持返回上一环节"}

        active_slots = [s for s in self.db.list_workflow_slots(detail["flow_id"]) if s.get("enabled", True)]
        cur_slot_id = detail.get("current_slot_id")
        cur_idx = next((i for i, s in enumerate(active_slots) if s["slot_id"] == cur_slot_id), -1)
        if cur_idx <= 0:
            # 兜底看已完成步骤数（若正在第 1 步且尚未推进到第 2 步，拒绝回滚）
            if len(detail.get("step_results") or []) <= 1 and cur_idx <= 0:
                return {"ok": False, "task_id": target_id, "message": "当前处于第 1 步，无法继续返回上一环节"}

        if target_id in self._pending_gates:
            return await self.approve_task(target_id, decision="rollback", source=source)

        self._rollback_requested.add(target_id)
        pause_ev = self._pause_events.pop(target_id, None)
        if pause_ev is not None:
            pause_ev.set()
        self.db.add_execution_log(
            task_id=target_id,
            slot_id=cur_slot_id,
            agent_id=source,
            status="rollback",
            summary="已收到返回上一环节指令，当前步骤收束后将立即退回上一步重新执行",
            duration_ms=0,
        )
        return {
            "ok": True,
            "task_id": target_id,
            "decision": "rollback",
            "message": f"任务 {target_id} 已触发返回上一环节",
        }

    async def force_stop_task(self, task_id: str = "") -> dict[str, Any]:
        """强制终止任务及正在执行的子进程树（支持手机【立即停止】按钮与前端急停）。"""
        target_id = task_id.strip()
        if target_id == "test_ping":
            return {"ok": True, "action": "stop", "message": "已收到手机端【立即停止】测试指令"}

        targets: list[str] = []
        if target_id:
            targets = [target_id]
        else:
            targets = list(set(self._running_tasks.keys()) | set(self._approval_events.keys()))

        stopped_ids: list[str] = []
        for tid in targets:
            self._stop_requested.add(tid)
            ev = self._approval_events.pop(tid, None)
            if ev is not None:
                ev.set()
            pe = self._pause_events.pop(tid, None)
            if pe is not None:
                pe.set()
            with self._gate_lock:
                self._pending_gates.pop(tid, None)
            self._agent_override.pop(tid, None)
            running = self._running_tasks.get(tid)
            if running and not running.done():
                running.cancel()
                try:
                    await running
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            row = self.db.get_task_envelope(tid)
            if row and row["envelope"].get("task_status") not in ("completed", "stopped"):
                await self.update_envelope_cas(
                    tid,
                    lambda cur: (
                        {
                            **cur["envelope"],
                            "task_status": "stopped",
                            "summary": "任务已被用户强制停止",
                        },
                        cur["current_slot_id"],
                        cur["author_agent"],
                        "stopped",
                    ),
                )
                self.db.add_execution_log(
                    task_id=tid,
                    slot_id=row["current_slot_id"],
                    agent_id="system",
                    status="stopped",
                    summary="已执行强制停止，终止任务及关联子进程",
                    duration_ms=0,
                )
                self.render_readonly_board()
            self.power_guard.release(tid)
            stopped_ids.append(tid)

        if stopped_ids:
            self.dsh.issue_directive(
                task_id=stopped_ids[-1],
                current_step=self.dsh.current_step,
                action="stop",
                next_role="已紧急停止",
                assigned_tool=self.dsh.assigned_tool,
                phone_notify=f"任务 {stopped_ids[-1]} 已被紧急停止",
                total_steps=self.dsh.total_steps,
            )

        return {
            "ok": True,
            "stopped_tasks": stopped_ids,
            "message": f"已强制停止 {len(stopped_ids)} 个任务" if stopped_ids else "当前没有运行中的任务",
        }

    def _build_step_user_prompt(
        self,
        *,
        original_prompt: str,
        extra_input: str,
        prev_envelope: dict[str, Any] | None,
        revision_feedback: str,
    ) -> str:
        sections: list[str] = [f"【用户原始任务】\n{original_prompt}"]
        if extra_input:
            sections.append(f"【附加参考材料】\n{extra_input}")
        if prev_envelope:
            sections.append(
                f"【上一岗位（{prev_envelope.get('role_name', '前置步骤')}）交接摘要】\n"
                f"{prev_envelope.get('summary', '')}"
            )
            if prev_envelope.get("deliverable"):
                sections.append(
                    f"【上一岗位交付正文】\n{prev_envelope.get('deliverable', '')}"
                )
        if revision_feedback:
            sections.append(
                f"【审查打回修改意见（请务必重点修正以下问题）】\n{revision_feedback}"
            )
        return "\n\n".join(sections)

    async def _parallel_reports(self, task_id, slot, leader, user_prompt):
        limit = asyncio.Semaphore(3)
        workers = []
        for bot in slot["bots"]:
            agent = self.db.get_agent(bot["agent_id"]) if bot.get("agent_id") else leader
            if not agent or agent["status"] != "idle":
                raise ValueError(f"分工「{bot['duty']}」指定的工具不可用")
            workers.append((bot, agent))

        async def run(bot, agent):
            async with limit:
                if task_id in self._stop_requested:
                    raise ValueError("任务已停止")
                key = self.security.get_secret(agent["key_ref"]) if agent.get("key_ref") else None
                adapter = self.adapter_factory(agent, key)
                result = await adapter.execute(
                    f"你负责岗位「{slot['role_name']}」中的分工：{bot['duty']}。只提交分析或修改建议，由负责人统一实施。",
                    user_prompt,
                )
                ok = result.ok and bool(result.output.strip())
                self.db.add_execution_log(task_id=task_id, slot_id=slot["slot_id"],
                    agent_id=agent["agent_id"], status="success" if ok else "failed",
                    summary=f"并行分工「{bot['duty']}」" + ("完成" if ok else "失败"),
                    duration_ms=result.latency_ms)
                if not ok:
                    raise ValueError(f"{bot['duty']}：{result.error_message or '无输出'}")
                return {"duty": bot["duty"], "agent_id": agent["agent_id"], "report": result.output[:12000]}

        results = await asyncio.gather(*(run(bot, agent) for bot, agent in workers), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return results

    async def _invoke_agent_with_envelope(
        self,
        *,
        agent: dict[str, Any],
        slot: dict[str, Any],
        task_id: str,
        system_prompt: str,
        user_prompt: str,
    ) -> tuple[TaskEnvelopePayload | None, ExecuteResult, bool]:
        """执行单次 Agent 调用，并完成电子面单清洗、1 次原地纠错重生成或纯文本包装。"""
        api_key = self.security.get_secret(agent["key_ref"]) if agent.get("key_ref") else None
        adapter = self.adapter_factory(agent, api_key)
        exec_res = await adapter.execute(system_prompt, user_prompt)
        if not exec_res.ok:
            return None, exec_res, False

        parsed = parse_and_repair_envelope(
            exec_res.output,
            task_id=task_id,
            step_order=int(slot["step_order"]),
            role_name=slot["role_name"],
            author_agent=agent["agent_id"],
            allow_plain_text_wrap=exec_res.is_plain_text_tool,
        )
        if parsed.ok and parsed.envelope is not None:
            return parsed.envelope, exec_res, parsed.repaired

        # 严格 JSON 解析失败：触发 1 次原地打回重写
        retry_res = await adapter.execute(system_prompt, parsed.repair_prompt)
        total_ms = exec_res.latency_ms + retry_res.latency_ms
        if retry_res.ok:
            parsed2 = parse_and_repair_envelope(
                retry_res.output,
                task_id=task_id,
                step_order=int(slot["step_order"]),
                role_name=slot["role_name"],
                author_agent=agent["agent_id"],
                allow_plain_text_wrap=True,
            )
            merged_res = ExecuteResult(
                ok=True,
                output=retry_res.output,
                latency_ms=total_ms,
                status_code=retry_res.status_code,
            )
            if parsed2.ok and parsed2.envelope is not None:
                return parsed2.envelope, merged_res, True

        # 兜底：若重写依然失败，将首次输出包装为信封保证不丢失用户内容
        fallback_parsed = parse_and_repair_envelope(
            exec_res.output,
            task_id=task_id,
            step_order=int(slot["step_order"]),
            role_name=slot["role_name"],
            author_agent=agent["agent_id"],
            allow_plain_text_wrap=True,
        )
        return fallback_parsed.envelope, exec_res, True

    async def run_task(self, task_id: str) -> dict[str, Any]:
        """执行完整动态接力流水线（含自动顶班、异常冷却、防死循环、手机审批挂起与防休眠）。"""
        row = self.db.get_task_envelope(task_id)
        if not row:
            raise KeyError(f"任务不存在: {task_id}")

        flow_id = row["flow_id"]
        all_slots = self.db.ensure_default_workflow_slots(flow_id)
        disabled_slots = [s for s in all_slots if not s.get("enabled", True)]
        slots = [s for s in all_slots if s.get("enabled", True)]
        if not slots:
            err_msg = "所有流水线步骤均已关闭，请至少启用一个步骤后再运行任务"
            await self.update_envelope_cas(
                task_id,
                lambda cur: (
                    {**cur["envelope"], "task_status": "failed", "summary": err_msg},
                    cur["current_slot_id"],
                    cur["author_agent"],
                    "failed",
                ),
            )
            self.db.add_execution_log(
                task_id=task_id,
                slot_id=None,
                agent_id="system",
                status="error",
                summary=err_msg,
                duration_ms=0,
            )
            self.render_readonly_board()
            return self.get_task_detail(task_id) or {}
        if disabled_slots:
            skipped_names = "、".join(f"步骤{s['step_order']}({s['role_name']})" for s in disabled_slots)
            self.db.add_execution_log(
                task_id=task_id,
                slot_id=None,
                agent_id="system",
                status="disabled_skipped",
                summary=f"已按用户配置自动跳过停用步骤：{skipped_names}",
                duration_ms=0,
            )
        env_state = row["envelope"]
        original_prompt = str(env_state.get("original_prompt") or "")
        extra_input = str(env_state.get("extra_input") or "")
        max_revisions = int(env_state.get("max_revisions", self.default_max_revisions))

        self._stop_requested.discard(task_id)
        self._rollback_requested.discard(task_id)
        self.power_guard.acquire(task_id)

        try:
            # 标记进入运行状态
            await self.update_envelope_cas(
                task_id,
                lambda cur: (
                    {**cur["envelope"], "task_status": "running"},
                    slots[0]["slot_id"],
                    cur["author_agent"],
                    "running",
                ),
            )

            slot_idx = 0
            revisions_used = int(env_state.get("revisions_used", 0))
            prev_envelope: dict[str, Any] | None = None
            revision_feedback = ""
            safety_guard = 0
            max_total_hops = max(12, len(slots) * (max_revisions + 3))

            while 0 <= slot_idx < len(slots) and safety_guard < max_total_hops:
                if task_id in self._stop_requested:
                    break
                safety_guard += 1
                slot = slots[slot_idx]
                tried_agents: set[str] = set()
                step_envelope: TaskEnvelopePayload | None = None
                used_agent: dict[str, Any] | None = None
                reports = None
                last_error_msg = ""

                while True:
                    if task_id in self._stop_requested:
                        break
                    override_aid = self._agent_override.get(task_id)
                    effective_slot = (
                        {**slot, "bound_agent_id": override_aid}
                        if override_aid and override_aid not in tried_agents
                        else slot
                    )
                    agent, is_fallback, fb_reason = self.resolve_agent_for_slot(
                        effective_slot,
                        exclude_agent_ids=tried_agents,
                    )
                    if agent is None:
                        last_error_msg = fb_reason or "无符合能力要求的空闲工具可用"
                        break

                    tried_agents.add(agent["agent_id"])
                    self.dsh.issue_directive(
                        task_id=task_id,
                        current_step=int(slot["step_order"]),
                        action="retry" if is_fallback else "route",
                        next_role=slot["role_name"],
                        assigned_tool=agent["display_name"],
                        phone_notify=f"步骤 {slot['step_order']}/{len(slots)}「{slot['role_name']}」由 {agent['display_name']} 接手执行",
                        total_steps=len(slots),
                    )
                    if is_fallback:
                        self.db.add_execution_log(
                            task_id=task_id,
                            slot_id=slot["slot_id"],
                            agent_id=agent["agent_id"],
                            status="fallback",
                            summary=(
                                f"岗位「{slot['role_name']}」{fb_reason or '原定工具不可用'}，"
                                f"已自动切换至备用工具「{agent['display_name']}」({agent['agent_id']}) 接力"
                            ),
                            duration_ms=0,
                        )

                    system_prompt = build_step_system_prompt(
                        role_name=slot["role_name"],
                        skill_path=slot.get("skill_path"),
                        task_id=task_id,
                        step_order=int(slot["step_order"]),
                        author_agent=agent["agent_id"],
                    )
                    user_prompt = self._build_step_user_prompt(
                        original_prompt=original_prompt,
                        extra_input=extra_input,
                        prev_envelope=prev_envelope,
                        revision_feedback=revision_feedback,
                    )

                    if slot.get("bots"):
                        if reports is None:
                            try:
                                reports = await self._parallel_reports(task_id, slot, agent, user_prompt)
                            except Exception as exc:
                                last_error_msg = f"并行分工失败：{exc}"
                                break
                        if task_id in self._stop_requested:
                            break
                        user_prompt += "\n请核对各分工报告并统一交付岗位结果。\n" + json.dumps(reports, ensure_ascii=False)

                    env_obj, exec_res, was_repaired = await self._invoke_agent_with_envelope(
                        agent=agent,
                        slot=slot,
                        task_id=task_id,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                    )

                    if exec_res.ok and env_obj is not None:
                        step_envelope = env_obj
                        used_agent = agent
                        self.db.add_execution_log(
                            task_id=task_id,
                            slot_id=slot["slot_id"],
                            agent_id=agent["agent_id"],
                            status="success",
                            summary=(
                                f"[{slot['role_name']}] {env_obj.summary}"
                                + ("（已自动清洗修复 JSON 格式）" if was_repaired else "")
                            ),
                            duration_ms=exec_res.latency_ms,
                        )
                        break

                    # 仅真正触发 429/额度限流时置入冷却；单次超时或普通报错仅在本步尝试备用工具顶班，不误伤后续步骤
                    last_error_msg = exec_res.error_message or "执行失败"
                    should_cooldown = bool(exec_res.is_rate_limit)
                    if should_cooldown:
                        self.mark_agent_cooldown(agent["agent_id"])
                    if should_cooldown:
                        fail_suffix = "（触发限流，已置入冷却并尝试备用工具顶班）"
                    elif exec_res.is_timeout:
                        fail_suffix = "（单次响应超时，正在尝试备用工具接力，未锁定额度冷却）"
                    else:
                        fail_suffix = "（正在尝试备用工具接力）"
                    self.db.add_execution_log(
                        task_id=task_id,
                        slot_id=slot["slot_id"],
                        agent_id=agent["agent_id"],
                        status="cooldown" if should_cooldown else "failed",
                        summary=f"[{slot['role_name']}] 工具「{agent['display_name']}」执行失败：{last_error_msg}{fail_suffix}",
                        duration_ms=exec_res.latency_ms,
                    )

                if task_id in self._stop_requested:
                    break

                if step_envelope is None or used_agent is None:
                    # 所有候选工具都失败 -> 任务置为 failed
                    await self.update_envelope_cas(
                        task_id,
                        lambda cur: (
                            {
                                **cur["envelope"],
                                "task_status": "failed",
                                "summary": f"岗位「{slot['role_name']}」执行失败：{last_error_msg}",
                                "revisions_used": revisions_used,
                            },
                            slot["slot_id"],
                            cur["author_agent"],
                            "failed",
                        ),
                    )
                    self.render_readonly_board()
                    return self.get_task_detail(task_id)  # type: ignore[return-value]

                step_dict = step_envelope.model_dump()
                step_record = {
                    **step_dict,
                    **({"bot_reports": reports} if reports else {}),
                    "slot_id": slot["slot_id"],
                    "agent_name": used_agent["display_name"],
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                }

                # 决定下一步流转方向
                next_action = step_envelope.next_action
                will_revise = (
                    next_action == "revise"
                    and slot_idx > 0
                    and revisions_used < max_revisions
                )
                will_finish = (
                    next_action == "finish"
                    or (not will_revise and slot_idx == len(slots) - 1)
                )

                if will_revise:
                    revisions_used += 1
                    revision_feedback = f"{step_envelope.summary}\n{step_envelope.deliverable}".strip()
                    next_slot_idx = slot_idx - 1
                    next_lock = "running"
                    next_task_status = "running"
                    self.db.add_execution_log(
                        task_id=task_id,
                        slot_id=slot["slot_id"],
                        agent_id=used_agent["agent_id"],
                        status="revise",
                        summary=f"审查打回至上一步「{slots[next_slot_idx]['role_name']}」（第 {revisions_used}/{max_revisions} 次回退）",
                        duration_ms=0,
                    )
                elif next_action == "revise" and revisions_used >= max_revisions:
                    will_finish = True
                    next_slot_idx = len(slots)
                    next_lock = "completed"
                    next_task_status = "completed"
                    self.db.add_execution_log(
                        task_id=task_id,
                        slot_id=slot["slot_id"],
                        agent_id=used_agent["agent_id"],
                        status="limit_reached",
                        summary=f"已达到最大打回次数上限（{max_revisions} 次），为防止死循环自动收口完成任务",
                        duration_ms=0,
                    )
                elif will_finish:
                    revision_feedback = ""
                    next_slot_idx = len(slots)
                    next_lock = "completed"
                    next_task_status = "completed"
                else:
                    revision_feedback = ""
                    next_slot_idx = slot_idx + 1
                    next_lock = "running"
                    next_task_status = "running"

                needs_approval = bool(slot.get("ask_popup") or slot.get("require_approval")) and not will_revise
                if needs_approval:
                    next_lock = "waiting_approval"
                    next_task_status = "waiting_approval"

                next_slot_id = (
                    slots[next_slot_idx]["slot_id"]
                    if 0 <= next_slot_idx < len(slots)
                    else slot["slot_id"]
                )

                def _apply_step(cur: dict[str, Any]) -> tuple[dict[str, Any], str | None, str | None, str | None]:
                    prev_steps = list(cur["envelope"].get("step_results") or [])
                    prev_steps.append(step_record)
                    next_env_payload = {
                        **cur["envelope"],
                        "task_status": next_task_status,
                        "revisions_used": revisions_used,
                        "summary": step_envelope.summary,
                        "deliverable": step_envelope.deliverable,
                        "latest_envelope": step_dict,
                        "step_results": prev_steps,
                    }
                    return next_env_payload, next_slot_id, used_agent["agent_id"], next_lock

                await self.update_envelope_cas(task_id, _apply_step)
                self.render_readonly_board()

                prev_envelope = step_dict
                gate_decision = "continue"

                if needs_approval:
                    self.start_timeout_watcher()
                    ev = asyncio.Event()
                    self._approval_events[task_id] = ev
                    timeout_skip_sec = max(0, int(slot.get("timeout_skip_sec", 180)))
                    gate_id = f"{task_id}:{slot['slot_id']}:{safety_guard}"
                    deadline_ts = (time.time() + timeout_skip_sec) if timeout_skip_sec > 0 else 0.0
                    gate_entry: dict[str, Any] = {
                        "gate_id": gate_id,
                        "task_id": task_id,
                        "slot_id": slot["slot_id"],
                        "role_name": slot["role_name"],
                        "deadline_ts": deadline_ts,
                        "event": ev,
                        "loop": asyncio.get_running_loop(),
                        "resolved": False,
                        "decision": "continue",
                        "source": "",
                        "note": "",
                    }
                    with self._gate_lock:
                        self._pending_gates[task_id] = gate_entry

                    scene_name = "checkpoint_final" if will_finish else "checkpoint_mid"
                    timeout_tip = (
                        f"（{timeout_skip_sec} 秒内未操作将自动跳过推进，离席零阻塞）"
                        if timeout_skip_sec > 0
                        else "（等待手动确认后推进）"
                    )
                    self.dsh.issue_directive(
                        task_id=task_id,
                        current_step=int(slot["step_order"]),
                        action="wait_human",
                        next_role="待验收放行" if will_finish else (slots[next_slot_idx]["role_name"] if 0 <= next_slot_idx < len(slots) else slot["role_name"]),
                        assigned_tool=used_agent["display_name"],
                        phone_notify=f"步骤「{slot['role_name']}」已完成{timeout_tip}",
                        total_steps=len(slots),
                    )
                    self.db.add_execution_log(
                        task_id=task_id,
                        slot_id=slot["slot_id"],
                        agent_id="system",
                        status="waiting_approval",
                        summary=f"步骤「{slot['role_name']}」已完成，已推送动态 3 按钮手机弹窗{timeout_tip}",
                        duration_ms=0,
                    )
                    if self.ntfy_service is not None:
                        await self.ntfy_service.send_mobile_notification(
                            title=f"等待确认 · {slot['role_name']}",
                            message=f"步骤已完成：{step_envelope.summary}\n{timeout_tip}",
                            task_id=task_id,
                            include_actions=True,
                            scene=scene_name,
                            priority=4,
                        )
                    try:
                        await ev.wait()
                    finally:
                        self._approval_events.pop(task_id, None)
                        with self._gate_lock:
                            self._pending_gates.pop(task_id, None)

                    if task_id in self._stop_requested:
                        break

                    gate_decision = str(gate_entry.get("decision") or "continue")
                    gate_source = str(gate_entry.get("source") or "")
                    gate_note = str(gate_entry.get("note") or "")

                    if gate_source == "timeout_auto_skip":
                        self.db.add_execution_log(
                            task_id=task_id,
                            slot_id=slot["slot_id"],
                            agent_id="system",
                            status="auto_skipped",
                            summary=f"步骤「{slot['role_name']}」超过 {timeout_skip_sec} 秒未人工操作，后台守护线程已自动跳过并推进流程",
                            duration_ms=0,
                        )
                        if self.ntfy_service is not None:
                            await self.ntfy_service.send_mobile_notification(
                                title=f"⏭️ 超时自动跳过 · {slot['role_name']}",
                                message=f"超过 {timeout_skip_sec} 秒未操作，已自动跳过询问并推进后续流程。",
                                task_id=task_id,
                                include_actions=False,
                                priority=3,
                            )

                    if gate_decision == "redo":
                        revision_feedback = gate_note or "用户要求重做当前步骤，请提升交付质量"
                        will_finish = False
                        next_slot_idx = slot_idx
                        await self.update_envelope_cas(
                            task_id,
                            lambda cur: ({**cur["envelope"], "task_status": "running"}, slot["slot_id"], cur["author_agent"], "running"),
                        )
                    elif gate_decision == "rollback" and slot_idx > 0:
                        revision_feedback = gate_note or "用户要求回滚至上一步重新调整"
                        will_finish = False
                        next_slot_idx = slot_idx - 1
                        await self.update_envelope_cas(
                            task_id,
                            lambda cur: ({**cur["envelope"], "task_status": "running"}, slots[next_slot_idx]["slot_id"], cur["author_agent"], "running"),
                        )
                    elif will_finish:
                        await self.update_envelope_cas(
                            task_id,
                            lambda cur: (
                                {**cur["envelope"], "task_status": "completed"},
                                slot["slot_id"],
                                used_agent["agent_id"],
                                "completed",
                            ),
                        )
                        self.render_readonly_board()
                    else:
                        await self.update_envelope_cas(
                            task_id,
                            lambda cur: (
                                {**cur["envelope"], "task_status": "running"},
                                next_slot_id,
                                cur["author_agent"],
                                "running",
                            ),
                        )

                # 支持手机远程暂停点等待
                pause_ev = self._pause_events.get(task_id)
                if pause_ev is not None and not will_finish:
                    await pause_ev.wait()
                    if task_id in self._stop_requested:
                        break

                # 支持桌面端/手机端对运行中或暂停中任务的定向回滚
                if task_id in self._rollback_requested:
                    self._rollback_requested.discard(task_id)
                    if slot_idx > 0:
                        revision_feedback = "用户要求返回上一环节重新调整"
                        will_finish = False
                        next_slot_idx = slot_idx - 1
                        await self.update_envelope_cas(
                            task_id,
                            lambda cur: (
                                {**cur["envelope"], "task_status": "running"},
                                slots[next_slot_idx]["slot_id"],
                                cur["author_agent"],
                                "running",
                            ),
                        )

                if will_finish:
                    self.dsh.issue_directive(
                        task_id=task_id,
                        current_step=int(slot["step_order"]),
                        action="complete",
                        next_role="done",
                        assigned_tool=used_agent["display_name"],
                        phone_notify=f"任务 {task_id} 已全部验收完成：{step_envelope.summary[:120]}",
                        total_steps=len(slots),
                    )
                    if self.ntfy_service is not None:
                        await self.ntfy_service.send_mobile_notification(
                            title=f"任务已完成 · {slot['role_name']} [#{task_id}]",
                            message=step_envelope.summary,
                            task_id=task_id,
                            include_actions=True,
                            scene="checkpoint_final",
                            priority=3,
                        )
                    self.render_readonly_board()
                    break

                slot_idx = next_slot_idx

            if task_id in self._stop_requested:
                cur_row = self.db.get_task_envelope(task_id)
                if cur_row and cur_row["envelope"].get("task_status") != "stopped":
                    await self.update_envelope_cas(
                        task_id,
                        lambda cur: (
                            {
                                **cur["envelope"],
                                "task_status": "stopped",
                                "summary": "任务已被用户强制停止",
                            },
                            cur["current_slot_id"],
                            cur["author_agent"],
                            "stopped",
                        ),
                    )
                    self.render_readonly_board()

            return self.get_task_detail(task_id)  # type: ignore[return-value]
        except asyncio.CancelledError:
            try:
                cur_row = self.db.get_task_envelope(task_id)
                if cur_row and cur_row["envelope"].get("task_status") not in ("completed", "stopped"):
                    await self.update_envelope_cas(
                        task_id,
                        lambda cur: (
                            {
                                **cur["envelope"],
                                "task_status": "stopped",
                                "summary": "任务已被用户强制停止",
                            },
                            cur["current_slot_id"],
                            cur["author_agent"],
                            "stopped",
                        ),
                    )
                    self.render_readonly_board()
            except Exception:
                pass
            raise
        finally:
            self._approval_events.pop(task_id, None)
            self._stop_requested.discard(task_id)
            self._rollback_requested.discard(task_id)
            self.power_guard.release(task_id)

    def _build_task_stats(
        self,
        step_results: list[dict[str, Any]],
        logs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """汇总单次任务总耗时、各步耗时/工具与顶班/重试/超时跳过统计（零副作用，兼容历史记录）。"""
        slot_dur: dict[str, int] = {}
        total_ms = 0
        fallback_cnt = 0
        retry_cnt = 0
        auto_skip_cnt = 0
        disabled_skip_cnt = 0

        for lg in logs:
            st = str(lg.get("status") or "").lower()
            dur = max(0, int(lg.get("duration_ms") or 0))
            total_ms += dur
            sid = str(lg.get("slot_id") or "")
            if sid and dur > 0:
                slot_dur[sid] = slot_dur.get(sid, 0) + dur
            if st == "fallback":
                fallback_cnt += 1
            elif st in ("retry", "error", "revising"):
                retry_cnt += 1
            elif st == "auto_skipped":
                auto_skip_cnt += 1
            elif st == "disabled_skipped":
                disabled_skip_cnt += 1

        step_timings: list[dict[str, Any]] = []
        for sr in step_results:
            sid = str(sr.get("slot_id") or "")
            step_timings.append(
                {
                    "step_order": int(sr.get("step_order") or 0),
                    "role_name": str(sr.get("role_name") or ""),
                    "agent_name": str(sr.get("agent_name") or sr.get("author_agent") or ""),
                    "duration_ms": slot_dur.get(sid, 0),
                }
            )

        return {
            "total_duration_ms": total_ms,
            "steps_executed": len(step_results),
            "fallback_count": fallback_cnt,
            "retry_count": retry_cnt,
            "auto_skip_count": auto_skip_cnt,
            "disabled_skip_count": disabled_skip_cnt,
            "step_timings": step_timings,
        }

    def get_task_detail(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.get_task_envelope(task_id)
        if not row:
            return None
        env = row["envelope"]
        logs = self.db.list_execution_logs(task_id)
        step_results = list(env.get("step_results") or [])
        return {
            "task_id": row["task_id"],
            "flow_id": row["flow_id"],
            "status": str(env.get("task_status") or row["lock_state"]),
            "lock_state": row["lock_state"],
            "version": row["version"],
            "current_slot_id": row["current_slot_id"],
            "author_agent": row["author_agent"],
            "original_prompt": str(env.get("original_prompt") or ""),
            "summary": str(env.get("summary") or ""),
            "deliverable": str(env.get("deliverable") or ""),
            "revisions_used": int(env.get("revisions_used") or 0),
            "step_results": step_results,
            "logs": logs,
            "stats": self._build_task_stats(step_results, logs),
            "envelope": env,
            "updated_at": row["updated_at"],
        }

    def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.list_task_envelopes(limit=limit)
        items: list[dict[str, Any]] = []
        for row in rows:
            env = row["envelope"]
            logs = self.db.list_execution_logs(row["task_id"])
            total_ms = sum(max(0, int(lg.get("duration_ms") or 0)) for lg in logs)
            items.append(
                {
                    "task_id": row["task_id"],
                    "flow_id": row["flow_id"],
                    "status": str(env.get("task_status") or row["lock_state"]),
                    "lock_state": row["lock_state"],
                    "version": row["version"],
                    "current_slot_id": row["current_slot_id"],
                    "author_agent": row["author_agent"],
                    "original_prompt": str(env.get("original_prompt") or ""),
                    "extra_input": str(env.get("extra_input") or ""),
                    "summary": str(env.get("summary") or ""),
                    "deliverable_preview": str(env.get("deliverable") or "")[:220],
                    "total_duration_ms": total_ms,
                    "updated_at": row["updated_at"],
                }
            )
        return items

    # -------- 只读任务看板单向渲染（绝不反向解析） --------
    def render_readonly_board(self) -> Path:
        """将当前任务与步骤执行进度单向覆盖渲染至 data/任务进度看板.md（UTF-8）。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tasks = self.db.list_task_envelopes(limit=20)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        lines: list[str] = [
            "# 多 Agent 编排任务进度看板",
            "",
            "> **本文件由调度引擎自动生成，仅供只读查看，请勿手动编辑。**",
            f"> 最近渲染时间：{now_str}",
            "",
        ]
        if not tasks:
            lines.append("当前暂无执行中的任务。")
        else:
            lines.extend(
                [
                    "## 任务总览",
                    "",
                    "| 任务编号 | 状态 | 版本号 | 原始需求 | 最新摘要 | 更新时间 |",
                    "| :--- | :--- | :---: | :--- | :--- | :--- |",
                ]
            )
            for row in tasks:
                env = row["envelope"]
                status = str(env.get("task_status") or row["lock_state"])
                orig = str(env.get("original_prompt") or "").replace("|", "｜").replace("\n", " ")[:40]
                summ = str(env.get("summary") or "").replace("|", "｜").replace("\n", " ")[:60]
                lines.append(
                    f"| `{row['task_id']}` | `{status}` | v{row['version']} | {orig} | {summ} | {row['updated_at']} |"
                )

            lines.append("")
            lines.append("## 各任务接力明细")
            lines.append("")
            for row in tasks[:8]:
                env = row["envelope"]
                steps = list(env.get("step_results") or [])
                lines.append(f"### 任务 `{row['task_id']}`（状态：`{env.get('task_status', row['lock_state'])}` · v{row['version']}）")
                if not steps:
                    lines.append("- 尚未产出步骤成果。")
                else:
                    for st in steps:
                        s_sum = str(st.get("summary") or "").replace("\n", " ")
                        lines.append(
                            f"- **第 {st.get('step_order')} 步 · {st.get('role_name')}** "
                            f"（执行工具：`{st.get('agent_name') or st.get('author_agent')}` / 动作：`{st.get('next_action')}`）：{s_sum}"
                        )
                lines.append("")

        self.board_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        return self.board_path
