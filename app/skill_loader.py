"""/skill 岗位说明书动态加载器（支持内置模板与本机中文路径按步动态注入）。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app.config import BASE_DIR, SKILLS_BUILTIN_DIR
from app.envelope import build_envelope_instruction

logger = logging.getLogger(__name__)

MAX_SKILL_CHARS = 12000


def get_custom_skill_dirs(extra_dirs: list[Path | str] | None = None) -> list[Path]:
    """返回可扫描的本地自定义技能目录（桌面 skills 及显式传入目录；不再自动混入无关的 .dsh/skills 外部技能）。"""
    home = Path.home()
    candidates: list[Path] = [
        home / "Desktop" / "skills",
        home / "桌面" / "skills",
    ]
    if extra_dirs:
        for d in extra_dirs:
            candidates.append(Path(d))

    seen: set[str] = set()
    existing: list[Path] = []
    for p in candidates:
        try:
            resolved = p.resolve()
        except Exception:
            continue
        key = str(resolved).lower()
        if key not in seen and resolved.exists() and resolved.is_dir():
            seen.add(key)
            existing.append(resolved)
    return existing


def _extract_md_title(md_path: Path) -> str:
    try:
        for line in md_path.read_text(encoding="utf-8").splitlines():
            clean = line.strip()
            if clean.startswith("#"):
                return clean.lstrip("#").strip()[:60]
    except Exception:
        pass
    return md_path.stem


STANDARD_ROLE_SKILL_ORDER: tuple[str, ...] = (
    "01_requirement_analyst.md",
    "02_worker.md",
    "03_copy_editor.md",
    "04_reviewer_pro.md",
)

# 隐藏独立协调员提示词与已淘汰的旧版 3 步模板，保持步骤指南下拉列表干净聚焦
HIDDEN_BUILTIN_SKILLS: frozenset[str] = frozenset(
    {
        "00_dsh_coordinator.md",
        "01_planner.md",
        "02_executor.md",
        "03_reviewer.md",
    }
)


def list_available_skills(
    *,
    builtin_dir: Path | None = None,
    extra_dirs: list[Path | str] | None = None,
) -> list[dict[str, Any]]:
    """扫描内置 skills_builtin/ 及本机自定义技能目录中的业务岗位 .md 技能说明书（过滤协调员与已淘汰旧模板）。"""
    items: list[dict[str, Any]] = []
    b_dir = (builtin_dir or SKILLS_BUILTIN_DIR).resolve()
    if b_dir.exists() and b_dir.is_dir():
        all_mds = [md for md in sorted(b_dir.glob("*.md")) if md.name not in HIDDEN_BUILTIN_SKILLS]
        priority_map = {name: i for i, name in enumerate(STANDARD_ROLE_SKILL_ORDER)}
        all_mds.sort(key=lambda p: (priority_map.get(p.name, 99), p.name))
        for md in all_mds:
            items.append(
                {
                    "name": _extract_md_title(md),
                    "file_name": md.name,
                    "skill_path": f"skills_builtin/{md.name}",
                    "absolute_path": str(md),
                    "source": "builtin",
                }
            )

    for custom_dir in get_custom_skill_dirs(extra_dirs):
        # 兼容目录直接放 *.md 或 skills/<name>/SKILL.md 结构
        for md in sorted(custom_dir.glob("*.md")):
            items.append(
                {
                    "name": _extract_md_title(md),
                    "file_name": md.name,
                    "skill_path": str(md),
                    "absolute_path": str(md),
                    "source": "local",
                }
            )
        for skill_md in sorted(custom_dir.glob("*/SKILL.md")):
            items.append(
                {
                    "name": f"{skill_md.parent.name} · {_extract_md_title(skill_md)}",
                    "file_name": f"{skill_md.parent.name}/SKILL.md",
                    "skill_path": str(skill_md),
                    "absolute_path": str(skill_md),
                    "source": "local",
                }
            )
    return items


def is_path_within_skill_roots(
    candidate: Path,
    *,
    builtin_dir: Path | None = None,
    extra_dirs: list[Path] | None = None,
) -> bool:
    """校验文件路径是否严格位于内置技能目录或合法用户技能目录内，且为 .md 文档。"""
    resolved = candidate.resolve()
    if resolved.suffix.lower() != ".md":
        return False
    allowed_roots = [(builtin_dir or SKILLS_BUILTIN_DIR).resolve(), *get_custom_skill_dirs(extra_dirs)]
    for root in allowed_roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def resolve_skill_path(
    skill_path: str | Path | None,
    *,
    builtin_dir: Path | None = None,
    extra_dirs: list[Path] | None = None,
) -> Path | None:
    """安全解析技能文件路径（强制限制在内置/用户技能目录且仅允许 .md 文件，阻断任意本地文件读取）。"""
    if not skill_path:
        return None
    raw = str(skill_path).strip().strip('"').strip("'")
    if not raw:
        return None

    b_dir = (builtin_dir or SKILLS_BUILTIN_DIR).resolve()
    # 支持 "skills_builtin/01_planner.md" 或 "01_planner.md"
    normalized = raw.replace("\\", "/")
    if normalized.startswith("skills_builtin/"):
        rel_name = normalized[len("skills_builtin/") :]
        cand = (b_dir / rel_name).resolve()
        if cand.exists() and cand.is_file() and is_path_within_skill_roots(cand, builtin_dir=b_dir, extra_dirs=extra_dirs):
            return cand

    direct = Path(raw)
    if direct.is_absolute():
        resolved = direct.resolve()
        if resolved.exists() and resolved.is_file() and is_path_within_skill_roots(resolved, builtin_dir=b_dir, extra_dirs=extra_dirs):
            return resolved
        return None

    for base in (b_dir, BASE_DIR):
        cand = (base / raw).resolve()
        if cand.exists() and cand.is_file() and is_path_within_skill_roots(cand, builtin_dir=b_dir, extra_dirs=extra_dirs):
            return cand
    return None


def load_skill_content(
    skill_path: str | Path | None,
    *,
    builtin_dir: Path | None = None,
) -> str:
    """安全读取单步岗位说明书（UTF-8），缺失时优雅降级返回空字符串。"""
    resolved = resolve_skill_path(skill_path, builtin_dir=builtin_dir)
    if not resolved:
        if skill_path:
            logger.warning("未找到指定的技能说明书文件，已降级为空: %s", skill_path)
        return ""
    try:
        text = resolved.read_text(encoding="utf-8").strip()
        if len(text) > MAX_SKILL_CHARS:
            return text[:MAX_SKILL_CHARS] + "\n...(技能说明书已截断)"
        return text
    except Exception as exc:
        logger.warning("读取技能说明书失败 (%s): %s", resolved, exc)
        return ""


def build_step_system_prompt(
    *,
    role_name: str,
    skill_path: str | Path | None,
    task_id: str,
    step_order: int,
    author_agent: str,
    builtin_dir: Path | None = None,
) -> str:
    """按步动态拼装系统指令：仅注入当前步骤对应的 SKILL.md 与电子面单协议。"""
    parts: list[str] = [
        f"你当前担任多 Agent 协作流水线中的第 {step_order} 步岗位：【{role_name}】。",
        "请只专注完成当前岗位职责，严格按标准 JSON 电子面单格式返回结果。",
    ]
    skill_md = load_skill_content(skill_path, builtin_dir=builtin_dir)
    if skill_md:
        parts.append(f"【当前岗位专属技能说明书】\n{skill_md}")
    parts.append(
        build_envelope_instruction(
            task_id=task_id,
            step_order=step_order,
            role_name=role_name,
            author_agent=author_agent,
        )
    )
    return "\n\n".join(parts)
