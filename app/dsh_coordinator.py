"""全局独立「流水线协调员 (dsh)」模块：代码级权限锁定 + 标准 JSON 调度指令 + 实时监控状态。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

# 权限代码级白名单与黑名单：dsh 仅限流转、校验、重试、状态更新与手机汇报，严禁任务拆解或修改架构
DSH_ALLOWED_ACTIONS: frozenset[str] = frozenset(
    {
        "route",
        "validate",
        "retry",
        "update_state",
        "notify_phone",
        "wait_human",
        "approve",
        "complete",
        "stop",
    }
)

DSH_FORBIDDEN_ACTIONS: frozenset[str] = frozenset(
    {
        "decompose_task",
        "modify_architecture",
        "rewrite_core_plan",
        "edit_business_code",
    }
)


def assert_dsh_action_allowed(action: str) -> str:
    """代码级权限守卫：阻止任何通过 dsh 执行任务拆解或架构修改的越权调用。"""
    clean = str(action or "").strip().lower()
    if clean in DSH_FORBIDDEN_ACTIONS or clean not in DSH_ALLOWED_ACTIONS:
        raise PermissionError(
            f"权限拦截：流水线协调员 (dsh) 无权执行「{action}」，仅允许状态流转、校验、重试与汇报"
        )
    return clean


class DshCoordinator:
    """独立于业务步骤之外的全局流水线协调员状态与标准 JSON 调度指令器。"""

    def __init__(self) -> None:
        self.coordinator_agent_id: str = "builtin_dsh"
        self.coordinator_display_name: str = "dsh"
        self.state: str = "idle"  # idle | routing | waiting_approval | retrying | completed | stopped | error
        self.current_task_id: str = ""
        self.current_step: int = 0
        self.total_steps: int = 4
        self.current_role: str = "待命监听中"
        self.assigned_tool: str = ""
        self.last_directive: dict[str, Any] | None = None
        self.updated_at: str = datetime.now(timezone.utc).isoformat()

    def set_coordinator(self, agent_id: str, display_name: str) -> None:
        """动态切换担任全局协调员的执行体（切换后仍受代码级权限白名单锁定）。"""
        clean_id = str(agent_id or "builtin_dsh").strip() or "builtin_dsh"
        clean_name = str(display_name or "dsh").strip() or "dsh"
        self.coordinator_agent_id = clean_id
        self.coordinator_display_name = "dsh" if clean_id == "builtin_dsh" else clean_name
        self.updated_at = datetime.now(timezone.utc).isoformat()

    def issue_directive(
        self,
        *,
        task_id: str,
        current_step: int,
        action: str,
        next_role: str,
        assigned_tool: str,
        phone_notify: str,
        total_steps: int | None = None,
    ) -> dict[str, Any]:
        """生成标准 JSON 调度指令并更新协调员实时监控状态（严格执行权限白名单校验）。"""
        safe_action = assert_dsh_action_allowed(action)
        now = datetime.now(timezone.utc).isoformat()
        directive = {
            "task_id": str(task_id or ""),
            "current_step": int(current_step),
            "action": safe_action,
            "next_role": str(next_role or ""),
            "assigned_tool": str(assigned_tool or ""),
            "phone_notify": str(phone_notify or "")[:240],
        }
        self.current_task_id = directive["task_id"]
        self.current_step = directive["current_step"]
        if total_steps is not None and total_steps > 0:
            self.total_steps = int(total_steps)
        self.current_role = directive["next_role"] or "待命监听中"
        self.assigned_tool = directive["assigned_tool"]
        self.last_directive = directive
        self.updated_at = now

        if safe_action == "wait_human":
            self.state = "waiting_approval"
        elif safe_action == "retry":
            self.state = "retrying"
        elif safe_action == "complete":
            self.state = "completed"
        elif safe_action == "stop":
            self.state = "stopped"
        else:
            self.state = "routing"
        return directive

    def get_snapshot(self, *, ntfy_info: dict[str, Any] | None = None) -> dict[str, Any]:
        """返回供前端「流水线协调员 (dsh)」独立监控栏展示的实时状态快照。"""
        ntfy = ntfy_info or {}
        state_labels = {
            "idle": "待命监听",
            "routing": "正在流转调度",
            "waiting_approval": "卡点挂起 · 等待手机放行",
            "retrying": "容灾重试 / 切换备用工具",
            "completed": "已完成验收归档",
            "stopped": "已紧急停止",
            "error": "异常告警",
        }
        return {
            "coordinator_agent_id": self.coordinator_agent_id,
            "coordinator_display_name": self.coordinator_display_name,
            "coordinator_name": f"流水线协调员 ({self.coordinator_display_name})",
            "permission_scope": "仅限状态流转、输出校验、异常重试、SQLite 状态更新与手机汇报（禁止拆解与改架构）",
            "allowed_actions": sorted(DSH_ALLOWED_ACTIONS),
            "forbidden_actions": sorted(DSH_FORBIDDEN_ACTIONS),
            "state": self.state,
            "state_label": state_labels.get(self.state, self.state),
            "current_task_id": self.current_task_id,
            "current_step": self.current_step,
            "total_steps": self.total_steps,
            "current_role": self.current_role,
            "assigned_tool": self.assigned_tool,
            "last_directive": self.last_directive,
            "ntfy_connected": bool(ntfy.get("listener_connected")),
            "ntfy_running": bool(ntfy.get("listener_running")),
            "ntfy_intercepted_count": int(ntfy.get("intercepted_count", 0)),
            "remote_pin_enabled": bool(ntfy.get("pin_configured")),
            "updated_at": self.updated_at,
        }
