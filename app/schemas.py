"""Pydantic v2 请求与响应数据校验模型。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

AdapterType = Literal["official_api", "local_http", "cli_mcp", "web_playwright"]
CapabilityTag = Literal[
    "text",
    "reasoning",
    "coding",
    "vision",
    "desktop",
    "routing",
    "reporting",
]
AgentStatus = Literal["idle", "busy", "cooldown", "disabled"]


class EndpointConfigModel(BaseModel):
    """不同类型插座的端点配置（绝不存放明文密钥）。"""

    base_url: str | None = Field(default=None, description="云端官方接口或本机 127.0.0.1 服务地址")
    model_name: str | None = Field(default=None, description="云端大模型代号")
    health_path: str | None = Field(default="", description="本机服务健康检查路径（可选）")
    command_path: str | None = Field(default=None, description="本地可执行程序或脚本绝对路径")
    args: list[str] = Field(default_factory=list, description="命令行启动或探测参数列表")
    timeout_sec: int = Field(default=60, ge=3, le=600, description="调用超时秒数")
    vendor_preset: str | None = Field(default=None, description="厂商模板标识（可选）")
    provider: str | None = Field(default=None, description="网页端 AI 平台标识（gemini/deepseek/claude/chatgpt/kimi）")
    profile_dir: str | None = Field(default=None, description="Playwright 持久化浏览器配置目录（可选）")

    @field_validator("base_url", "model_name", "health_path", "command_path", mode="before")
    @classmethod
    def _strip_optional_str(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.strip()
        return v

    @field_validator("args", mode="before")
    @classmethod
    def _normalize_args(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()]
        if isinstance(v, str):
            import shlex

            try:
                return shlex.split(v, posix=False)
            except ValueError:
                return [x for x in v.split() if x]
        return []


class AgentCreateRequest(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=80, description="工具显示名称")
    adapter_type: AdapterType = Field(..., description="插座类型")
    endpoint_config: EndpointConfigModel = Field(..., description="连接配置")
    api_key: str | None = Field(default=None, description="云端模型 API Key（加密存入凭据库，不入库）")
    capabilities: list[CapabilityTag] = Field(
        default_factory=lambda: ["text"], min_length=1, description="能力标签列表"
    )
    status: AgentStatus = Field(default="idle")

    @field_validator("display_name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("显示名称不能为空")
        return clean

    @field_validator("capabilities")
    @classmethod
    def _dedupe_caps(cls, v: list[CapabilityTag]) -> list[CapabilityTag]:
        seen: list[CapabilityTag] = []
        for item in v:
            if item not in seen:
                seen.append(item)
        return seen


class AgentUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=80)
    endpoint_config: EndpointConfigModel | None = None
    api_key: str | None = Field(default=None, description="如需更新密钥请填写；留空则保持原有密钥")
    capabilities: list[CapabilityTag] | None = Field(default=None, min_length=1)
    status: AgentStatus | None = None


class AgentStatusPatchRequest(BaseModel):
    status: AgentStatus


class AgentResponse(BaseModel):
    agent_id: str
    display_name: str
    adapter_type: AdapterType
    endpoint_config: dict[str, Any]
    key_ref: str | None = None
    has_api_key: bool = False
    capabilities: list[str]
    status: AgentStatus
    last_test_ok: bool
    last_test_msg: str
    created_at: str
    updated_at: str


class AgentListResponse(BaseModel):
    total: int
    tested_ok_count: int
    agents: list[AgentResponse]


class TestResultResponse(BaseModel):
    agent_id: str
    ok: bool
    latency_ms: int
    message: str
    raw_preview: str = ""
    agent: AgentResponse | None = None


class ScannedPortItem(BaseModel):
    port: int
    base_url: str
    guessed_name: str
    default_capabilities: list[str]
    already_registered: bool
    latency_ms: int


class ScanResponse(BaseModel):
    scanned_ports: list[int]
    alive_count: int
    services: list[ScannedPortItem]


class PickFileResponse(BaseModel):
    selected: bool
    file_path: str = ""
    file_name: str = ""
    message: str = ""


# -------- 第 2 步：动态工作流与任务派发模型 --------
class ParallelBot(BaseModel):
    duty: str = Field(min_length=1, max_length=500, pattern=r"\S")
    agent_id: str | None = None


class WorkflowSlotItem(BaseModel):
    bots: list[ParallelBot] = Field(default_factory=list, max_length=8)
    slot_id: str | None = Field(default=None, description="槽位唯一标识（新建可留空自动生成）")
    step_order: int = Field(..., ge=1, le=50, description="步骤顺序号")
    role_name: str = Field(..., min_length=1, max_length=80, description="岗位名称")
    bound_agent_id: str | None = Field(default=None, description="指定工具 ID，留空则按能力自动匹配")
    required_capabilities: list[CapabilityTag] = Field(
        default_factory=lambda: ["text"], min_length=1, description="本岗位所需能力标签"
    )
    skill_path: str | None = Field(default=None, description="本步挂载的 /skill Markdown 说明书路径")
    require_approval: bool = Field(default=False, description="完成后是否弹窗询问并等待手机确认放行")
    ask_popup: bool | None = Field(default=None, description="节点到达卡点时是否向手机推送 3 按钮弹窗询问")
    timeout_skip_sec: int = Field(default=180, ge=0, le=3600, description="超时自动跳过秒数（0 表示仅手动不自动跳过）")
    enabled: bool = Field(default=True, description="是否启用本步骤（关闭后流水线自动跳过本步向后接力）")


class WorkflowSlotResponse(BaseModel):
    bots: list[ParallelBot] = Field(default_factory=list)
    slot_id: str
    flow_id: str
    step_order: int
    role_name: str
    bound_agent_id: str | None = None
    required_capabilities: list[str]
    skill_path: str | None = None
    require_approval: bool = False
    ask_popup: bool = False
    timeout_skip_sec: int = 180
    enabled: bool = True
    updated_at: str


class WorkflowSlotsUpdateRequest(BaseModel):
    flow_id: str = Field(default="default", min_length=1, max_length=60)
    slots: list[WorkflowSlotItem] = Field(..., min_length=1, description="最新岗位槽位列表")


class WorkflowResponse(BaseModel):
    flow_id: str
    total_steps: int
    slots: list[WorkflowSlotResponse]


class SkillItemResponse(BaseModel):
    name: str
    file_name: str
    skill_path: str
    absolute_path: str
    source: str


class TaskRunRequest(BaseModel):
    prompt: str = Field(..., min_length=1, description="用户的原始任务描述")
    extra_input: str = Field(default="", description="附加参考材料或背景信息（可选）")
    flow_id: str = Field(default="default", description="使用的工作流 ID")
    max_revisions: int = Field(default=2, ge=0, le=5, description="审查打回最大次数上限")


class ExecutionLogResponse(BaseModel):
    log_id: str
    task_id: str
    slot_id: str | None = None
    agent_id: str | None = None
    status: str
    summary: str
    duration_ms: int
    created_at: str


class TaskDetailResponse(BaseModel):
    task_id: str
    flow_id: str
    status: str
    lock_state: str
    version: int
    current_slot_id: str | None = None
    author_agent: str | None = None
    original_prompt: str = ""
    summary: str = ""
    deliverable: str = ""
    revisions_used: int = 0
    step_results: list[dict[str, Any]] = Field(default_factory=list)
    logs: list[ExecutionLogResponse] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)
    envelope: dict[str, Any] = Field(default_factory=dict)
    updated_at: str


class TaskSummaryItem(BaseModel):
    task_id: str
    flow_id: str
    status: str
    lock_state: str
    version: int
    current_slot_id: str | None = None
    author_agent: str | None = None
    original_prompt: str = ""
    extra_input: str = ""
    summary: str = ""
    deliverable_preview: str = ""
    total_duration_ms: int = 0
    updated_at: str


class NtfyConfigUpdateRequest(BaseModel):
    server_url: str | None = Field(default=None, description="ntfy 服务器地址（默认 https://ntfy.sh）")
    enabled: bool | None = Field(default=None, description="是否开启手机扫码遥控与推送")
    out_topic: str | None = Field(default=None, description="自定义汇报推送频道名（电脑 -> 手机）")
    in_topic: str | None = Field(default=None, description="自定义发令接收频道名（手机 -> 电脑）")


class FetchModelsRequest(BaseModel):
    base_url: str = Field(..., min_length=4, description="云端或本机兼容接口 Base URL")
    api_key: str | None = Field(default=None, description="可选 API 密钥")
    timeout_sec: int = Field(default=15, ge=3, le=60, description="拉取超时秒数")


class FetchModelsResponse(BaseModel):
    ok: bool
    models: list[str] = Field(default_factory=list)
    count: int = 0
    message: str = ""


ViewMode = Literal["pipeline", "developer"]
UiTheme = Literal["comic", "minimal"]


class SettingsUpdateRequest(BaseModel):
    view_mode: ViewMode | None = Field(
        default=None,
        description="界面视图模式：pipeline（流水线视图）或 developer（开发者看板）",
    )
    ui_theme: UiTheme | None = Field(
        default=None,
        description="界面视觉风格：comic（漫画手绘风）或 minimal（极简工业风）",
    )


class SettingsResponse(BaseModel):
    ok: bool = True
    view_mode: ViewMode = "pipeline"
    ui_theme: UiTheme = "comic"
    settings: dict[str, str] = Field(default_factory=dict)


class NtfyPinUpdateRequest(BaseModel):
    pin: str = Field(..., min_length=4, max_length=32, description="远程安全 PIN（至少 4 位字符或数字）")
