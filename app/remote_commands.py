"""全量手机远程指令解析路由、多文件智能上下文压缩器、AI 4段式成果体检简报及 <=15MB 附件打包器。"""

from __future__ import annotations

import difflib
import os
import re
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# <= 15 MB 附件直传红线
MAX_NTFY_ATTACHMENT_BYTES: int = 15 * 1024 * 1024
# 喂给验收 AI 的最大安全上下文预算（字符）
MAX_REVIEW_CONTEXT_CHARS: int = 8000
# 手机体检简报最大字数约束
MAX_BRIEF_REPORT_CHARS: int = 1200

_WIN_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
_IGNORE_DIRS = {".git", "node_modules", "__pycache__", "dist", "build", ".venv", "venv", ".pytest_cache"}
_PRIORITY_EXTS = {".py", ".ts", ".tsx", ".js", ".jsx", ".md", ".json", ".sql", ".html", ".css", ".yml", ".yaml"}

REMOTE_COMMAND_CHEATSHEET: list[dict[str, Any]] = [
    {
        "category": "侦察类",
        "badge": "sky",
        "commands": [
            {"cmd": "状态", "desc": "汇报当前任务进度、节点、协调员状态及卡点倒计时"},
            {"cmd": "看产物", "desc": "查看最新步骤产物的结构化摘要预览"},
            {"cmd": "看日志", "desc": "查看最近 8 条流水线执行日志与耗时"},
        ],
    },
    {
        "category": "验收类",
        "badge": "mint",
        "commands": [
            {"cmd": "汇报现有成果", "desc": "AI 生成 ≤1200 字四段式手机体检简报并附快捷审批按钮"},
            {"cmd": "严格审查", "desc": "以高标准缺陷清单视角对当前成果执行风险排查"},
            {"cmd": "对比差异", "desc": "对比上一阶段与当前产物差异（或工作区 git diff 摘要）"},
        ],
    },
    {
        "category": "干预类",
        "badge": "sun",
        "commands": [
            {"cmd": "按这个改：[修改意见]", "desc": "注入修改意见并驱动本步定向返工"},
            {"cmd": "补充要求：[附加条件]", "desc": "向当前任务动态追加约束条件"},
            {"cmd": "交给Antigravity", "desc": "将当前/后续关键步骤优先切由 Antigravity 接管"},
            {"cmd": "跳过 / 跳过本步", "desc": "立即非阻塞跳过当前询问卡点并推进流程"},
            {"cmd": "暂停 / 继续", "desc": "暂停或恢复当前流水线流转（继续/放行/OK 均解锁）"},
            {"cmd": "重做本步 / 回滚 / 停止", "desc": "原地重跑当前步、回退上一步或紧急强停"},
        ],
    },
    {
        "category": "交付类",
        "badge": "coral",
        "commands": [
            {"cmd": "发我原件", "desc": "将完整成果打包 ZIP，体积 < 15 MB 时直接附件传至手机"},
            {"cmd": "确认归档", "desc": "确认验收归档落地，并在 < 15 MB 时同步推送成品附件"},
        ],
    },
]


@dataclass
class ParsedRemoteCommand:
    """结构化远程指令解析结果。"""

    category: str  # recon | review | intervene | deliver | dispatch
    action: str
    argument: str = ""
    extra: str = ""
    target_task_id: str = ""


_TARGET_TASK_RE = re.compile(r"(?:^|\s)[#@]?(task_[A-Za-z0-9_-]{4,40})(?=\s|$|[：:])")


def parse_remote_command(clean_text: str) -> ParsedRemoteCommand:
    """
    将已通过 PIN 校验并剔除 PIN 的纯净中文/英文远程指令路由到全量 4 大类指令集；
    支持携带 #task_xxxx 定向指定多任务中的目标任务；
    若不命中内置控制词，则作为新任务派发（支持 | 分隔主需求与补充要求）。
    """
    raw = str(clean_text or "").strip()
    target_task_id = ""
    m_tid = _TARGET_TASK_RE.search(raw)
    stripped_for_cmd = raw
    if m_tid:
        target_task_id = m_tid.group(1)
        stripped_for_cmd = (raw[: m_tid.start()] + " " + raw[m_tid.end() :]).strip()
        stripped_for_cmd = " ".join(stripped_for_cmd.split())
    norm = stripped_for_cmd.strip("！!。.，, ").lower()

    # 1) 侦察类
    if norm in ("状态", "status", "进度", "查状态", "当前状态"):
        return ParsedRemoteCommand(category="recon", action="status", target_task_id=target_task_id)
    if norm in ("看产物", "产物", "成果", "看成果", "deliverable"):
        return ParsedRemoteCommand(category="recon", action="view_artifact", target_task_id=target_task_id)
    if norm in ("看日志", "日志", "logs", "log"):
        return ParsedRemoteCommand(category="recon", action="view_logs", target_task_id=target_task_id)

    # 2) 验收类
    if norm in ("汇报现有成果", "汇报成果", "成果汇报", "验收简报", "体检简报", "brief"):
        return ParsedRemoteCommand(category="review", action="brief_report", target_task_id=target_task_id)
    if norm in ("严格审查", "深度审查", "审查", "strict_review"):
        return ParsedRemoteCommand(category="review", action="strict_review", target_task_id=target_task_id)
    if norm in ("对比差异", "差异", "diff", "比对差异"):
        return ParsedRemoteCommand(category="review", action="diff_compare", target_task_id=target_task_id)

    # 3) 干预类（带参数优先匹配）
    m_revise = re.match(r"^(?:按这个改|这样改|修改意见)\s*[：:]\s*(.+)$", stripped_for_cmd, flags=re.S)
    if m_revise:
        return ParsedRemoteCommand(
            category="intervene",
            action="revise_with_note",
            argument=m_revise.group(1).strip(),
            target_task_id=target_task_id,
        )

    m_extra = re.match(r"^(?:补充要求|补充条件|追加要求)\s*[：:]\s*(.+)$", stripped_for_cmd, flags=re.S)
    if m_extra:
        return ParsedRemoteCommand(
            category="intervene",
            action="append_extra",
            argument=m_extra.group(1).strip(),
            target_task_id=target_task_id,
        )

    if norm in ("交给antigravity", "交给 antigravity", "切给antigravity", "换antigravity", "交给agy"):
        return ParsedRemoteCommand(category="intervene", action="handover_antigravity", target_task_id=target_task_id)
    if norm in ("跳过", "跳过本步", "skip"):
        return ParsedRemoteCommand(category="intervene", action="skip", target_task_id=target_task_id)
    if norm in ("暂停", "pause"):
        return ParsedRemoteCommand(category="intervene", action="pause", target_task_id=target_task_id)
    if norm in ("继续", "放行", "ok", "okay", "批准", "同意", "approve", "放行下一步", "拍板", "拍板放行", "resume"):
        return ParsedRemoteCommand(category="intervene", action="continue", target_task_id=target_task_id)
    if norm in ("重做本步", "重做", "重跑本步", "redo"):
        return ParsedRemoteCommand(category="intervene", action="redo_step", target_task_id=target_task_id)
    if norm in ("回滚", "退回上一步", "rollback"):
        return ParsedRemoteCommand(category="intervene", action="rollback", target_task_id=target_task_id)
    if norm in ("停止", "stop", "取消", "紧急停止", "立即停止", "中止"):
        return ParsedRemoteCommand(category="intervene", action="stop", target_task_id=target_task_id)

    # 4) 交付类
    if norm in ("发我原件", "发原件", "原件", "send_files", "下载原件"):
        return ParsedRemoteCommand(category="deliver", action="send_original", target_task_id=target_task_id)
    if norm in ("确认归档", "归档", "完工归档", "archive"):
        return ParsedRemoteCommand(category="deliver", action="confirm_archive", target_task_id=target_task_id)

    # 5) 其余文本：远程派发新任务（支持 | 分隔主需求与补充要求）
    if "|" in raw:
        prompt, extra = [part.strip() for part in raw.split("|", 1)]
    else:
        prompt, extra = raw, ""
    return ParsedRemoteCommand(category="dispatch", action="dispatch_task", argument=prompt, extra=extra)


def _extract_git_diff_summary(directory: Path, max_chars: int = 2200) -> str:
    """若目录为 git 仓库，无弹窗安全提取 git diff --stat 与核心变更片段。"""
    if not (directory / ".git").exists():
        return ""
    try:
        stat = subprocess.run(
            ["git", "-C", str(directory), "diff", "--stat"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            creationflags=_WIN_NO_WINDOW,
        )
        patch = subprocess.run(
            ["git", "-C", str(directory), "diff", "--unified=2"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            creationflags=_WIN_NO_WINDOW,
        )
        parts: list[str] = []
        if stat.stdout.strip():
            parts.append("[git diff --stat]\n" + stat.stdout.strip()[:700])
        if patch.stdout.strip():
            parts.append("[git diff 片段]\n" + patch.stdout.strip()[: max_chars - 800])
        return "\n".join(parts)[:max_chars]
    except Exception:
        return ""


_SENSITIVE_FILENAMES: frozenset[str] = frozenset(
    {
        ".env",
        ".dsh_security.json",
        ".vault_fallback.json",
        "ntfy_config.json",
        "pipeline.db",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "credentials.json",
        "secrets.json",
    }
)
_SENSITIVE_EXTS: frozenset[str] = frozenset(
    {".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx", ".db", ".sqlite", ".sqlite3", ".env"}
)
_SENSITIVE_NAME_KEYWORDS: tuple[str, ...] = (
    "secret",
    "credential",
    "password",
    "private_key",
    "id_rsa",
    "id_ed25519",
    "token",
    ".env.",
)
_SENSITIVE_DIR_NAMES: frozenset[str] = frozenset(
    {".git", ".ssh", ".aws", ".gnupg", ".kube", ".azure", "browser_profiles"}
)
_OUTBOUND_SECRET_RE = re.compile(
    r"(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|\bsk-[A-Za-z0-9_-]{16,}\b"
    r"|\bgh[pousr]_[A-Za-z0-9_]{20,}\b"
    r"|\bAIza[0-9A-Za-z_-]{20,}\b"
    r"|(?i:\b(?:api[_-]?key|secret|password|access[_-]?token|authorization)\s*[:=]\s*['\"]?[^\s'\",;]{6,}['\"]?))"
)


def _is_sensitive_path(path: Path) -> bool:
    name_low = path.name.lower()
    if name_low in _SENSITIVE_FILENAMES or path.suffix.lower() in _SENSITIVE_EXTS:
        return True
    if name_low.startswith(".env"):
        return True
    return any(kw in name_low for kw in _SENSITIVE_NAME_KEYWORDS)


def _redact_text_secrets(text: str) -> str:
    return _OUTBOUND_SECRET_RE.sub("<redacted-secret>", str(text or ""))


def _is_within_allowed_workspaces(candidate: Path, allowed_workspaces: list[Path]) -> bool:
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    for root in allowed_workspaces:
        try:
            resolved.relative_to(root.resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


def _extract_directory_skeleton(directory: Path, max_files: int = 45) -> tuple[str, list[Path]]:
    """提取多文件工程的目录骨架并按重要度挑出核心代码文件（严格跳过敏感目录、私钥与凭证文件）。"""
    rel_paths: list[str] = []
    priority_files: list[Path] = []
    for root, dirs, files in os.walk(directory):
        dirs[:] = sorted(
            d for d in dirs if d not in _IGNORE_DIRS and d.lower() not in _SENSITIVE_DIR_NAMES and not d.startswith(".")
        )
        for fname in sorted(files):
            full = Path(root) / fname
            if _is_sensitive_path(full):
                continue
            try:
                rel = full.relative_to(directory).as_posix()
            except ValueError:
                continue
            rel_paths.append(rel)
            if full.suffix.lower() in _PRIORITY_EXTS and full.stat().st_size <= 120_000:
                priority_files.append(full)
            if len(rel_paths) >= max_files:
                break
        if len(rel_paths) >= max_files:
            break
    skeleton = "\n".join(f"- {p}" for p in rel_paths)
    if len(rel_paths) >= max_files:
        skeleton += "\n- ...（其余文件已自动折叠）"
    # 按最近修改时间倒序，优先把刚改过的核心代码排在前面
    priority_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return skeleton, priority_files[:6]


def extract_smart_context(
    *,
    original_prompt: str,
    extra_input: str,
    deliverable: str,
    step_results: list[dict[str, Any]],
    workspace_hint: Path | None = None,
    allowed_workspaces: list[Path] | None = None,
    budget_chars: int = MAX_REVIEW_CONTEXT_CHARS,
) -> str:
    """
    智能多文件上下文提取与压缩器（严格工作区白名单沙箱 + 敏感文件屏蔽 + 密钥脱敏）：
    1. 严禁从模型输出（deliverable）中盲目解析任意硬盘路径触发自动读盘；
    2. 仅当显式传入 workspace_hint 或用户原始需求中的路径位于 allowed_workspaces 白名单内时才扫描目录；
    3. 自动屏蔽 .env / 私钥 / 凭证 / 数据库文件，并对所有提取片段执行密钥脱敏。
    """
    sections: list[str] = []
    sections.append(f"【原始需求】\n{_redact_text_secrets(original_prompt.strip()[:1000])}")
    if extra_input.strip():
        sections.append(f"【补充约束】\n{_redact_text_secrets(extra_input.strip()[:500])}")

    # 若存在多步骤交付，提取各步一句话交接脉络
    if step_results:
        chain_lines = [
            f"- 第{s.get('step_order', idx)}步 {s.get('role_name', '')} ({s.get('agent_name', '')}): {_redact_text_secrets(str(s.get('summary') or '')[:140])}"
            for idx, s in enumerate(step_results[-6:], start=1)
        ]
        sections.append("【流水线步骤交接链】\n" + "\n".join(chain_lines))

    # 安全边界：仅允许显式 workspace_hint 或位于 allowed_workspaces 白名单内的用户指定目录（绝不信任模型输出中的路径）
    detected_dir: Path | None = None
    if workspace_hint is not None:
        if allowed_workspaces is None or _is_within_allowed_workspaces(workspace_hint, allowed_workspaces):
            detected_dir = workspace_hint
    elif allowed_workspaces:
        for m in re.finditer(r"([A-Za-z]:\\[^\s\"'<>|*?\n]+)", original_prompt):
            cand = Path(m.group(1).rstrip(".,;:)）]"))
            if cand.exists() and cand.is_dir() and _is_within_allowed_workspaces(cand, allowed_workspaces):
                detected_dir = cand
                break

    # 主产物：过长时采用「头部 65% + 尾部 35%」保留架构概览与收尾结论
    clean_deliv = _redact_text_secrets(str(deliverable or "").strip())
    deliv_budget = 3400 if detected_dir else 5200
    if len(clean_deliv) > deliv_budget:
        head_len = int(deliv_budget * 0.65)
        tail_len = deliv_budget - head_len - 40
        clean_deliv = clean_deliv[:head_len] + "\n\n... [中间过长内容已智能压缩] ...\n\n" + clean_deliv[-tail_len:]
    sections.append(f"【最新产物主体】\n{clean_deliv or '（尚无正文产物）'}")

    if detected_dir and detected_dir.exists() and detected_dir.is_dir():
        skeleton, top_files = _extract_directory_skeleton(detected_dir)
        if skeleton:
            sections.append(f"【工程目录结构骨架 ({detected_dir.name})】\n{skeleton[:1200]}")
        git_summary = _redact_text_secrets(_extract_git_diff_summary(detected_dir, max_chars=1600))
        if git_summary:
            sections.append(f"【Git 变更摘要】\n{git_summary}")
        else:
            snippets: list[str] = []
            for fpath in top_files[:4]:
                if _is_sensitive_path(fpath):
                    continue
                try:
                    txt = _redact_text_secrets(fpath.read_text(encoding="utf-8", errors="replace"))
                    rel = fpath.relative_to(detected_dir).as_posix()
                    snippets.append(f"--- {rel} ---\n{txt[:380]}")
                except Exception:
                    continue
            if snippets:
                sections.append("【核心变更文件摘要】\n" + "\n".join(snippets)[:1600])

    merged = "\n\n".join(sections)
    if len(merged) > budget_chars:
        merged = merged[: budget_chars - 24] + "\n...[已按上下文上限智能截断]"
    return merged


def build_offline_brief_report(
    *,
    task_id: str,
    status: str,
    original_prompt: str,
    deliverable: str,
    step_results: list[dict[str, Any]],
    logs: list[dict[str, Any]],
) -> str:
    """当无可用外部验收 AI 时，自动降级为结构化 4 段式离线体检简报（<=1200 字，确保手机指令必有高价值回执）。"""
    done_steps = len(step_results)
    fail_logs = [l for l in logs if l.get("status") in ("failed", "cooldown", "fallback")]
    deliv_len = len(deliverable or "")
    preview = (deliverable or "（当前步骤尚未产出正文）").strip().replace("\r\n", "\n")
    if len(preview) > 360:
        preview = preview[:357] + "..."

    risk_lines: list[str] = []
    if deliv_len < 60:
        risk_lines.append("- 当前产物正文偏短（不足 60 字），建议核对是否执行完整。")
    if fail_logs:
        risk_lines.append(f"- 执行期发生 {len(fail_logs)} 次工具失败/顶班记录，最近一条：{str(fail_logs[-1].get('summary') or '')[:100]}")
    if any(k in (deliverable or "") for k in ("TODO", "FIXME", "待补充", "占位")):
        risk_lines.append("- 产物中检测到 TODO/待补充 占位标记，交付前建议补齐。")
    if not risk_lines:
        risk_lines.append("- 自动规则初检未发现明显异常，结构与长度正常。")

    advice = (
        "建议点击【确认归档】完成交付，或点【发我原件】查看完整附件。"
        if status in ("waiting_approval", "completed") and not fail_logs and deliv_len >= 60
        else "建议先查看风险项，必要时点击【重做本步】或发送「按这个改：具体意见」。"
    )

    report = (
        f"一、交付概览\n"
        f"任务 {task_id} 当前状态：{status}，已完成 {done_steps} 个步骤，产物总长 {deliv_len} 字。\n"
        f"原始需求：{original_prompt[:120]}\n\n"
        f"二、核心提炼\n"
        f"{preview}\n\n"
        f"三、风险瑕疵\n"
        + "\n".join(risk_lines)
        + f"\n\n四、审批建议\n{advice}"
    )
    return report[:MAX_BRIEF_REPORT_CHARS]


def build_diff_report(
    *,
    step_results: list[dict[str, Any]],
    workspace_hint: Path | None = None,
) -> str:
    """对比上一阶段产物与最新步骤产物（或工作区 git diff），生成手机易读的差异简报。"""
    if workspace_hint and workspace_hint.exists():
        git_diff = _extract_git_diff_summary(workspace_hint, max_chars=1000)
        if git_diff:
            return f"【工作区代码差异】\n{git_diff}"[:MAX_BRIEF_REPORT_CHARS]

    if len(step_results) < 2:
        return "当前任务仅有 1 个步骤产出，暂无前序版本可供对比；可在下一步产出后再发「对比差异」。"

    prev_step = step_results[-2]
    curr_step = step_results[-1]
    prev_lines = str(prev_step.get("deliverable") or "").splitlines()
    curr_lines = str(curr_step.get("deliverable") or "").splitlines()
    diff_lines = list(
        difflib.unified_diff(
            prev_lines[:120],
            curr_lines[:120],
            fromfile=f"步骤{prev_step.get('step_order')}({prev_step.get('role_name')})",
            tofile=f"步骤{curr_step.get('step_order')}({curr_step.get('role_name')})",
            lineterm="",
            n=1,
        )
    )
    added = sum(1 for l in diff_lines if l.startswith("+") and not l.startswith("+++"))
    removed = sum(1 for l in diff_lines if l.startswith("-") and not l.startswith("---"))
    header = (
        f"【版本差异对比】\n"
        f"对比：步骤 {prev_step.get('step_order')}({prev_step.get('role_name')}) → "
        f"步骤 {curr_step.get('step_order')}({curr_step.get('role_name')})\n"
        f"字数变化：{len(str(prev_step.get('deliverable') or ''))} → {len(str(curr_step.get('deliverable') or ''))} 字"
        f"（新增 {added} 行 / 删除 {removed} 行）\n\n"
    )
    body = "\n".join(diff_lines[:35]) if diff_lines else "两阶段正文内容完全一致，无行级差异。"
    return (header + body)[:MAX_BRIEF_REPORT_CHARS]


def package_task_artifacts_zip(
    *,
    data_dir: Path,
    task_id: str,
    detail: dict[str, Any],
    archive_mode: bool = False,
) -> tuple[Path, int]:
    """将当前任务的完整成果、各步骤交付物及执行日志打包为 ZIP（返回路径与字节大小）。"""
    export_dir = Path(data_dir).resolve() / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    suffix = "archive" if archive_mode else "original"
    zip_path = export_dir / f"{task_id}_{suffix}_{ts_tag}.zip"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 1) 最终成品总览
        final_md = (
            f"# 任务成果交付包 · {task_id}\n\n"
            f"- **任务状态**：{detail.get('status', '')}\n"
            f"- **原始需求**：{detail.get('original_prompt', '')}\n"
            f"- **核心摘要**：{detail.get('summary', '')}\n\n"
            f"---\n\n"
            f"## 最终交付物\n\n"
            f"{detail.get('deliverable') or '（暂无正文）'}\n"
        )
        zf.writestr("00_最终成果交付.md", final_md.encode("utf-8"))

        # 2) 各步骤产出分文件保存
        for idx, step in enumerate(detail.get("step_results") or [], start=1):
            role_safe = re.sub(r'[\\/:*?"<>|]+', "_", str(step.get("role_name") or f"step_{idx}"))
            content = (
                f"# 步骤 {step.get('step_order', idx)} · {step.get('role_name', '')}\n\n"
                f"- 执行工具：{step.get('agent_name', '')}\n"
                f"- 耗时：{step.get('latency_ms', 0)} ms\n"
                f"- 摘要：{step.get('summary', '')}\n\n"
                f"---\n\n"
                f"{step.get('deliverable') or ''}\n"
            )
            zf.writestr(f"steps/{idx:02d}_{role_safe}.md", content.encode("utf-8"))

        # 3) 执行日志明细
        log_lines = [
            f"[{l.get('created_at', '')}] ({l.get('status', '')}) {l.get('summary', '')}"
            for l in (detail.get("logs") or [])
        ]
        zf.writestr("execution_logs.txt", ("\n".join(log_lines) or "无执行日志").encode("utf-8"))

    return zip_path, zip_path.stat().st_size
