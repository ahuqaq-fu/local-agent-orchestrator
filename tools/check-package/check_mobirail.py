#!/usr/bin/env python3
"""mobirail v1.0.0 一键检查包（只读）。

检查内容：
1. 安装目录与源码仓库的 13 个文件 SHA-256 一致性；
2. 正式第一版 6 项核心特性的源码证据；
3. 本地引擎健康接口与运行进程。

仅读取文件与本机健康接口，不修改任何文件、不停止任何进程、不输出任何密钥。
用法见同目录 README.md。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_REPO = HERE.parents[1]


def load_config(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def pattern_spec(item: Any) -> tuple[str, int]:
    if isinstance(item, dict):
        return str(item.get("p", "")), int(item.get("min", 1))
    return str(item), 1


def check_evidence(repo: Path, checks: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    """返回 (是否全部通过, 人类可读的证据行列表)。"""
    all_ok = True
    lines: list[str] = []
    for check in checks:
        rel = str(check.get("file", ""))
        path = repo / rel
        if not path.is_file():
            all_ok = False
            lines.append(f"- ❌ 文件缺失：`{rel}`")
            continue
        text = read_text(path)
        for item in check.get("patterns", []):
            pattern, need = pattern_spec(item)
            hits = text.count(pattern)
            ok = hits >= need
            all_ok = all_ok and ok
            mark = "✅" if ok else "❌"
            lines.append(f"- {mark} `{rel}` 命中 `{pattern}`：{hits} 次（要求 ≥ {need}）")
        if not check.get("patterns"):
            lines.append(f"- ✅ 文件存在：`{rel}`")
    return all_ok, lines


def check_hash(install_dir: Path, repo: Path, files: list[str]) -> tuple[bool, list[list[str]]]:
    rows: list[list[str]] = []
    all_ok = True
    for rel in files:
        a, b = install_dir / rel, repo / rel
        if not a.is_file() or not b.is_file():
            status = "MISSING"
            all_ok = False
        elif sha256(a) == sha256(b):
            status = "MATCH"
        else:
            status = "DIFF"
            all_ok = False
        rows.append([rel, status])
    return all_ok, rows


def check_health(url: str, expected_version: str) -> tuple[bool, str]:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - 检查工具需把任何异常转为报告
        return False, f"不可用：{exc}"
    version = str(payload.get("version", ""))
    ok = bool(payload.get("ok")) and version == expected_version
    return ok, f"{json.dumps(payload, ensure_ascii=False)}（期望版本 {expected_version}）"


def check_process(name: str) -> tuple[bool, list[str]]:
    if sys.platform != "win32":
        return False, ["非 Windows 平台，跳过进程检查"]
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {name}"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=8,
        )
    except Exception as exc:  # noqa: BLE001
        return False, [f"进程查询失败：{exc}"]
    pids = re.findall(rf"(?i){re.escape(name)}\s+(\d+)", result.stdout)
    return bool(pids), [f"检测到进程 {name}，PID：{', '.join(pids)}"] if pids else [f"未检测到进程 {name}"]


def build_report(cfg: dict[str, Any], install_dir: Path, repo: Path) -> tuple[str, bool]:
    hash_ok, hash_rows = check_hash(install_dir, repo, cfg["hash_files"])
    health_ok, health_detail = check_health(cfg["health_url"], cfg["expected_health_version"])
    process_ok, process_lines = check_process(cfg["process_name"])

    feature_results: list[tuple[int, str, bool, list[str]]] = []
    for feature in cfg["features"]:
        ok, lines = check_evidence(repo, feature.get("checks", []))
        feature_results.append((int(feature["id"]), str(feature["title"]), ok, lines))

    all_ok = hash_ok and health_ok and process_ok and all(item[2] for item in feature_results)

    lines = [
        "# mobirail v1.0.0 自动核查报告",
        "",
        f"- 生成时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
        f"- 安装目录：`{install_dir}`",
        f"- 源码仓库：`{repo}`",
        f"- 总体结论：{'✅ 全部通过' if all_ok else '❌ 存在未通过项'}",
        "",
        "## 1. 安装版与源码一致性",
        "",
        "| 文件 | SHA-256 结果 |",
        "|------|--------------|",
    ]
    lines.extend(f"| `{path}` | {status} |" for path, status in hash_rows)

    lines.extend(["", "## 2. 核心特性源码证据", ""])
    for fid, title, ok, evidence in feature_results:
        lines.extend([f"### {fid}. {title}", "", f"结论：{'✅ 通过' if ok else '❌ 未通过'}", ""])
        lines.extend(evidence)
        lines.append("")

    lines.extend(
        [
            "## 3. 运行时状态",
            "",
            f"- 健康接口 `{cfg['health_url']}`：{'✅' if health_ok else '❌'} {health_detail}",
            f"- 进程检查：{'✅' if process_ok else '❌'} {' '.join(process_lines)}",
            "",
            "## 4. 说明",
            "",
            "- 本检查包只读：不修改文件、不停止进程、不输出任何密钥。",
            "- 退出码 0 表示全部通过，1 表示存在未通过项。",
        ]
    )
    return "\n".join(lines) + "\n", all_ok


def main() -> int:
    parser = argparse.ArgumentParser(description="mobirail v1.0.0 一键检查包（只读）")
    parser.add_argument("--config", type=Path, default=HERE / "check_config.json", help="检查配置 JSON")
    parser.add_argument("--repo-dir", type=Path, default=DEFAULT_REPO, help="源码仓库根目录")
    parser.add_argument("--install-dir", type=Path, default=None, help="安装目录，默认取配置中的 default_install_dir")
    parser.add_argument("--output", type=Path, default=None, help="报告输出路径；不填则只打印到标准输出")
    args = parser.parse_args()

    cfg = load_config(args.config.resolve())
    repo = args.repo_dir.resolve()
    install_dir = (args.install_dir or Path(cfg["default_install_dir"])).resolve()
    report, all_ok = build_report(cfg, install_dir, repo)

    if args.output is not None:
        output = args.output.resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(report, encoding="utf-8")
        print(f"报告已写入：{output}")
    print(report)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
