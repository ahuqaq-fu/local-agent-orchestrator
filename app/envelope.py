"""严格 JSON 电子面单（TaskEnvelopePayload）与多级脏输出清洗/自动修补器。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

EnvelopeStatus = Literal["success", "need_retry", "failed"]
NextAction = Literal["continue", "revise", "finish"]

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


class TaskEnvelopePayload(BaseModel):
    """任务流转标准电子面单（严格字段校验，摘要限 500 字防上下文膨胀）。"""

    task_id: str = Field(..., min_length=1)
    step_order: int = Field(..., ge=0)
    role_name: str = Field(..., min_length=1)
    author_agent: str = Field(..., min_length=1)
    status: EnvelopeStatus = Field(default="success")
    summary: str = Field(..., max_length=500)
    deliverable: str = Field(default="")
    next_action: NextAction = Field(default="continue")

    @field_validator("summary", mode="before")
    @classmethod
    def _clamp_summary(cls, v: Any) -> str:
        text = str(v or "").strip()
        if not text:
            return "本步已完成处理"
        if len(text) > 500:
            return text[:497] + "..."
        return text

    @field_validator("deliverable", mode="before")
    @classmethod
    def _stringify_deliverable(cls, v: Any) -> str:
        if v is None:
            return ""
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False, indent=2)
        return str(v)

    @field_validator("status", mode="before")
    @classmethod
    def _normalize_status(cls, v: Any) -> str:
        s = str(v or "success").strip().lower()
        if s in ("ok", "done", "completed", "pass"):
            return "success"
        if s in ("retry", "need_retry", "revise"):
            return "need_retry"
        if s in ("error", "fail", "failed"):
            return "failed"
        return s

    @field_validator("next_action", mode="before")
    @classmethod
    def _normalize_next_action(cls, v: Any) -> str:
        a = str(v or "continue").strip().lower()
        if a in ("next", "proceed", "continue"):
            return "continue"
        if a in ("reject", "rollback", "revise", "rework"):
            return "revise"
        if a in ("done", "complete", "finish", "stop"):
            return "finish"
        return a


@dataclass(slots=True)
class EnvelopeParseResult:
    ok: bool
    envelope: TaskEnvelopePayload | None
    repaired: bool = False
    wrapped_plain_text: bool = False
    error: str = ""
    repair_prompt: str = ""


def _extract_outermost_braces(text: str) -> str | None:
    """提取最外层括号配平的 {...} JSON 对象片段（正确忽略字符串内部引号与花括号）。"""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    return None


def _try_parse_json_object(raw_text: str) -> tuple[dict[str, Any] | None, bool, str]:
    """两级 JSON 提取与修补：直接解析 -> 剥离围栏与前后废话并清理尾随逗号。"""
    text = (raw_text or "").strip()
    if not text:
        return None, False, "模型返回内容为空"

    # 第 1 级：直接 json.loads
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed, False, ""
    except json.JSONDecodeError as first_err:
        err_msg = str(first_err)
    else:
        err_msg = "JSON 顶层必须是对象 {...}"

    # 第 2 级：提取 ```json ... ``` 或最外层 {...}，并清理尾随逗号
    candidates: list[str] = []
    for match in _FENCED_JSON_RE.finditer(text):
        inner = match.group(1).strip()
        if inner:
            candidates.append(inner)
    outer = _extract_outermost_braces(text)
    if outer:
        candidates.append(outer)

    for cand in candidates:
        cleaned = _TRAILING_COMMA_RE.sub(r"\1", cand).strip()
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                return parsed, True, ""
        except json.JSONDecodeError as e:
            err_msg = str(e)
            # 再尝试从围栏内部提取最外层 {...}
            sub_outer = _extract_outermost_braces(cleaned)
            if sub_outer and sub_outer != cleaned:
                try:
                    parsed2 = json.loads(_TRAILING_COMMA_RE.sub(r"\1", sub_outer))
                    if isinstance(parsed2, dict):
                        return parsed2, True, ""
                except json.JSONDecodeError as e2:
                    err_msg = str(e2)

    return None, False, err_msg


def wrap_plain_text_as_envelope(
    plain_text: str,
    *,
    task_id: str,
    step_order: int,
    role_name: str,
    author_agent: str,
    status: EnvelopeStatus = "success",
    next_action: NextAction = "continue",
) -> TaskEnvelopePayload:
    """将纯文本输出自动包装为合法的标准 JSON 电子面单。"""
    body = (plain_text or "").strip()
    if not body:
        summary = f"「{role_name}」已完成处理（无额外文本输出）"
    else:
        first_chunk = body.replace("\n", " ").strip()
        summary = first_chunk[:497] + "..." if len(first_chunk) > 500 else first_chunk
    return TaskEnvelopePayload(
        task_id=task_id,
        step_order=step_order,
        role_name=role_name,
        author_agent=author_agent,
        status=status,
        summary=summary,
        deliverable=body,
        next_action=next_action,
    )


def build_envelope_instruction(
    *,
    task_id: str,
    step_order: int,
    role_name: str,
    author_agent: str,
) -> str:
    """生成给模型遵循的严格 JSON 电子面单输出规范说明。"""
    return (
        "【电子面单输出协议（必须严格遵守）】\n"
        "请你仅输出一个合法的 JSON 对象（不要在 JSON 外面添加寒暄或额外说明），必须包含以下字段：\n"
        "{\n"
        f'  "task_id": "{task_id}",\n'
        f'  "step_order": {step_order},\n'
        f'  "role_name": "{role_name}",\n'
        f'  "author_agent": "{author_agent}",\n'
        '  "status": "success" | "need_retry" | "failed",\n'
        '  "summary": "给下一岗位交接的核心摘要（不超过500字）",\n'
        '  "deliverable": "本步产出的完整详细正文、方案、代码或审查报告",\n'
        '  "next_action": "continue" | "revise" | "finish"\n'
        "}\n"
        "字段说明：正常推进下一步填 next_action=\"continue\"；仅当审查发现严重缺陷必须退回上一步修改时填 \"revise\"；已达成最终交付且无需后续步骤时填 \"finish\"。"
    )


def build_repair_prompt(
    *,
    raw_output: str,
    error_detail: str,
    task_id: str,
    step_order: int,
    role_name: str,
    author_agent: str,
) -> str:
    """生成附带具体格式错误原因的「打回重写提示词」，用于 1 次原地重生成。"""
    snippet = (raw_output or "").strip()[:600]
    return (
        f"你上一次的输出不符合严格 JSON 电子面单格式，解析失败原因：{error_detail}\n\n"
        f"你的原始输出节选：\n{snippet}\n\n"
        "请保持核心内容不变，严格重新输出一个合法 JSON 对象（不要包裹 markdown 代码块、不要添加任何前后解释文字）：\n"
        + build_envelope_instruction(
            task_id=task_id,
            step_order=step_order,
            role_name=role_name,
            author_agent=author_agent,
        )
    )


def parse_and_repair_envelope(
    raw_text: str,
    *,
    task_id: str,
    step_order: int,
    role_name: str,
    author_agent: str,
    allow_plain_text_wrap: bool = False,
) -> EnvelopeParseResult:
    """多级清洗解析电子面单；失败时按配置包装纯文本或返回打回重写提示词。"""
    obj, repaired, parse_err = _try_parse_json_object(raw_text)
    if obj is not None:
        # 强制使用调度器权威身份字段，防止模型误写导致权限/归属串台
        merged: dict[str, Any] = {
            **obj,
            "task_id": task_id,
            "step_order": step_order,
            "role_name": role_name,
            "author_agent": author_agent,
        }
        if not merged.get("deliverable") and merged.get("summary"):
            merged["deliverable"] = str(merged["summary"])
        if not merged.get("summary") and merged.get("deliverable"):
            merged["summary"] = str(merged["deliverable"])[:497]

        try:
            env = TaskEnvelopePayload.model_validate(merged)
            return EnvelopeParseResult(ok=True, envelope=env, repaired=repaired)
        except ValidationError as exc:
            parse_err = "; ".join(
                f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
                for err in exc.errors()
            )

    if allow_plain_text_wrap and (raw_text or "").strip():
        wrapped = wrap_plain_text_as_envelope(
            raw_text,
            task_id=task_id,
            step_order=step_order,
            role_name=role_name,
            author_agent=author_agent,
        )
        return EnvelopeParseResult(
            ok=True,
            envelope=wrapped,
            repaired=True,
            wrapped_plain_text=True,
        )

    repair_prompt = build_repair_prompt(
        raw_output=raw_text,
        error_detail=parse_err or "未找到合法 JSON 对象",
        task_id=task_id,
        step_order=step_order,
        role_name=role_name,
        author_agent=author_agent,
    )
    return EnvelopeParseResult(
        ok=False,
        envelope=None,
        repaired=False,
        error=parse_err or "未找到合法 JSON 对象",
        repair_prompt=repair_prompt,
    )
