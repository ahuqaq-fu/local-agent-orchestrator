"""核心动态调度引擎与防撞车状态机（CAS 乐观锁 + 能力顶班 Fallback + 自动冷却 + 只读看板）。"""

from __future__ import annotations

import asyncio
import logging
import secrets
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
from app.security import SecurityManager
from app.skill_loader import build_step_system_prompt

logger = logging.getLogger(__name__)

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
        self._stop_requested: set[str] = set()
        # 确保默认 4 步标准业务岗位就绪
        self.db.ensure_default_workflow_slots("default")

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

    async def approve_task(self, task_id: str = "") -> dict[str, Any]:
        """放行处于 waiting_approval 挂起状态的任务（供手机按钮或前端放行按钮调用）。"""
        target_id = task_id.strip()
        if not target_id or target_id == "test_ping":
            if target_id == "test_ping":
                return {"ok": True, "action": "approve", "message": "已收到手机端【放行下一步】测试指令"}
            # 未指定 task_id 时自动寻找最近一个挂起等待审批的任务
            for item in self.list_tasks(limit=20):
                if item["status"] == "waiting_approval":
                    target_id = item["task_id"]
                    break
        if not target_id:
            return {"ok": False, "message": "当前没有等待手机确认放行的任务"}

        ev = self._approval_events.get(target_id)
        if ev is not None:
            self.db.add_execution_log(
                task_id=target_id,
                slot_id=None,
                agent_id="mobile_remote",
                status="approved",
                summary="已收到放行指令，继续执行下一步骤",
                duration_ms=0,
            )
            ev.set()
            return {"ok": True, "task_id": target_id, "message": f"任务 {target_id} 已放行"}
        return {"ok": False, "task_id": target_id, "message": "该任务当前未处于等待审批状态"}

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
        slots = self.db.ensure_default_workflow_slots(flow_id)
        env_state = row["envelope"]
        original_prompt = str(env_state.get("original_prompt") or "")
        extra_input = str(env_state.get("extra_input") or "")
        max_revisions = int(env_state.get("max_revisions", self.default_max_revisions))

        self._stop_requested.discard(task_id)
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
                last_error_msg = ""

                while True:
                    if task_id in self._stop_requested:
                        break
                    agent, is_fallback, fb_reason = self.resolve_agent_for_slot(
                        slot,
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

                needs_approval = bool(slot.get("require_approval")) and not will_revise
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

                if needs_approval:
                    ev = asyncio.Event()
                    self._approval_events[task_id] = ev
                    self.dsh.issue_directive(
                        task_id=task_id,
                        current_step=int(slot["step_order"]),
                        action="wait_human",
                        next_role="待验收放行" if will_finish else (slots[next_slot_idx]["role_name"] if 0 <= next_slot_idx < len(slots) else slot["role_name"]),
                        assigned_tool=used_agent["display_name"],
                        phone_notify=f"步骤「{slot['role_name']}」已完成，等待手机发送「PIN + 放行」或点击放行按钮",
                        total_steps=len(slots),
                    )
                    self.db.add_execution_log(
                        task_id=task_id,
                        slot_id=slot["slot_id"],
                        agent_id="system",
                        status="waiting_approval",
                        summary=f"步骤「{slot['role_name']}」已完成，已挂起并推送手机确认放行通知",
                        duration_ms=0,
                    )
                    if self.ntfy_service is not None:
                        await self.ntfy_service.send_mobile_notification(
                            title=f"等待放行 · {slot['role_name']}",
                            message=f"步骤已完成：{step_envelope.summary}",
                            task_id=task_id,
                            include_actions=True,
                            priority=4,
                        )
                    try:
                        await ev.wait()
                    finally:
                        self._approval_events.pop(task_id, None)

                    if task_id in self._stop_requested:
                        break

                    if will_finish:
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
                            title=f"任务已完成 · {slot['role_name']}",
                            message=step_envelope.summary,
                            task_id=task_id,
                            include_actions=False,
                            priority=3,
                        )
                    break
                    self.render_readonly_board()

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
            self.power_guard.release(task_id)

    def get_task_detail(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.get_task_envelope(task_id)
        if not row:
            return None
        env = row["envelope"]
        logs = self.db.list_execution_logs(task_id)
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
            "step_results": list(env.get("step_results") or []),
            "logs": logs,
            "envelope": env,
            "updated_at": row["updated_at"],
        }

    def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.list_task_envelopes(limit=limit)
        items: list[dict[str, Any]] = []
        for row in rows:
            env = row["envelope"]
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
                    "summary": str(env.get("summary") or ""),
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
