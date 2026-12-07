#!/usr/bin/env python3
"""mobirail 诊断采集器（只读、脱敏），供他人运行后把结果交给 AI 分析软件问题。

采集：安装完整性、进程与健康接口、关键配置键名（不取值）、错误日志摘要、
6 项核心特性的源码证据（若提供源码）。
不采集：PIN、令牌、API Key、密码、任务正文；所有疑似敏感值均被掩码。

用法见同目录 README.md 与 AI_ANALYSIS_PROMPT.md。
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
SENSITIVE_KV = re.compile(
    r"(?i)(token|pin|api[_-]?key|secret|password|authorization)\s*[:=]\s*\S+"
)
LONG_TOKEN = re.compile(r"(?i)\b(?:[A-Za-z0-9_\-]{24,}|[0-9a-f]{32,})\b")


def redact(text: str) -> str:
    text = SENSITIVE_KV.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    return LONG_TOKEN.sub("<redacted-token>", text)


def sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def discover_install_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    candidates: list[Path] = []
    if sys.platform == "win32":
        try:
            ps = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_Process -Filter \"Name='mobirail.exe'\").ExecutablePath",
                ],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=8,
            )
            for line in ps.stdout.splitlines():
                if line.strip().lower().endswith("mobirail.exe"):
                    candidates.append(Path(line.strip()).parent)
        except Exception:
            pass
    candidates.extend(
        [
            Path.cwd(),
            Path("E:/mobirail"),
            Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "mobirail",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "mobirail",
        ]
    )
    for candidate in candidates:
        if (candidate / "mobirail.exe").is_file():
            return candidate.resolve()
    return candidates[0].resolve() if candidates else Path.cwd()


def discover_data_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("LOCALAPPDATA", "")) / "LocalAgentOrchestrator" / "data").resolve()


def collect_process(name: str) -> dict[str, Any]:
    result: dict[str, Any] = {"found": False, "pids": [], "note": ""}
    if sys.platform != "win32":
        result["note"] = "非 Windows 平台，跳过"
        return result
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {name}"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=8,
        ).stdout
        result["pids"] = re.findall(rf"(?i){re.escape(name)}\s+(\d+)", out)
        result["found"] = bool(result["pids"])
    except Exception as exc:
        result["note"] = redact(str(exc))
    return result


def collect_health(url: str) -> dict[str, Any]:
    started = time.monotonic()
    entry: dict[str, Any] = {"url": url, "ok": False, "elapsed_ms": 0, "payload": None, "note": ""}
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=4) as response:
            entry["payload"] = json.loads(response.read().decode("utf-8"))
        entry["ok"] = bool(entry["payload"].get("ok"))
    except Exception as exc:
        entry["note"] = redact(str(exc))
    entry["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return entry


def collect_install(install_dir: Path, hash_files: list[str]) -> dict[str, Any]:
    exe = install_dir / "mobirail.exe"
    entry: dict[str, Any] = {
        "path": str(install_dir),
        "exe_exists": exe.is_file(),
        "exe_size": exe.stat().st_size if exe.is_file() else 0,
        "exe_mtime": (
            datetime.fromtimestamp(exe.stat().st_mtime).astimezone().isoformat(timespec="seconds")
            if exe.is_file()
            else ""
        ),
        "top_level": [],
        "key_file_hashes": {},
    }
    try:
        entry["top_level"] = sorted(p.name for p in install_dir.iterdir())
    except Exception as exc:
        entry["top_level"] = [f"<读取失败: {redact(str(exc))}>"]
    for rel in hash_files:
        path = install_dir / rel
        entry["key_file_hashes"][rel] = sha256(path) if path.is_file() else "MISSING"
    return entry


def collect_settings(data_dir: Path) -> dict[str, Any]:
    entry: dict[str, Any] = {"data_dir": str(data_dir), "exists": data_dir.is_dir(), "files": []}
    if not data_dir.is_dir():
        return entry
    entry["files"] = sorted(p.name for p in data_dir.iterdir() if p.is_file())

    security = data_dir / ".dsh_security.json"
    if security.is_file():
        try:
            entry["security_json_keys"] = sorted(json.loads(security.read_text(encoding="utf-8")).keys())
        except Exception as exc:
            entry["security_json_keys"] = [f"<读取失败: {redact(str(exc))}>"]

    vault = data_dir / ".vault_fallback.json"
    if vault.is_file():
        try:
            raw = json.loads(vault.read_text(encoding="utf-8"))
            entry["vault_entry_keys"] = sorted((raw.get("entries") or {}).keys())
        except Exception as exc:
            entry["vault_entry_keys"] = [f"<读取失败: {redact(str(exc))}>"]

    db = data_dir / "pipeline.db"
    if db.is_file():
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            try:
                cols = [r[1] for r in conn.execute("PRAGMA table_info(user_settings)")]
                if "key" in cols:
                    keys = [str(r[0]) for r in conn.execute("SELECT key FROM user_settings")]
                    entry["user_settings_keys"] = keys
                    entry["remote_pin_configured"] = "remote_pin" in keys
            finally:
                conn.close()
        except Exception as exc:
            entry["db_note"] = redact(str(exc))
    return entry


def collect_logs(data_dir: Path, limit: int = 40) -> list[str]:
    log = data_dir / "engine.log"
    if not log.is_file():
        return ["<engine.log 不存在>"]
    keywords = ("error", "warn", "fail", "traceback", "exception", "异常", "失败", "超时")
    hits: list[str] = []
    try:
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            if any(k in line.lower() for k in keywords):
                hits.append(redact(line.strip())[:500])
    except Exception as exc:
        return [f"<读取失败: {redact(str(exc))}>"]
    return hits[-limit:] if hits else ["<未发现错误/警告行>"]


def collect_shortcuts() -> list[str]:
    found: list[str] = []
    if sys.platform != "win32":
        return found
    roots = [
        Path(os.environ.get("USERPROFILE", "")) / "Desktop",
        Path(os.environ.get("APPDATA", ""))
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs",
        Path(os.environ.get("PUBLIC", "C:/Users/Public")) / "Desktop",
    ]
    for root in roots:
        if root.is_dir():
            try:
                found.extend(str(p) for p in root.rglob("*.lnk") if "mobirail" in p.name.lower())
            except Exception:
                pass
    return sorted(found)


def collect_source_evidence(repo: Path | None, cfg: dict[str, Any]) -> Any:
    if repo is None:
        return {"skipped": "未提供源码目录，跳过源码证据检查"}
    from check_mobirail import check_evidence  # type: ignore

    result: dict[str, Any] = {}
    for feature in cfg.get("features", []):
        ok, lines = check_evidence(repo, feature.get("checks", []))
        result[str(feature["id"])] = {
            "title": feature["title"],
            "pass": ok,
            "evidence": lines,
        }
    return result


def build_diagnostics(
    install_dir: Path,
    data_dir: Path,
    repo: Path | None,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    health = collect_health(cfg["health_url"])
    return {
        "schema_version": "1.0",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "environment": {
            "platform": platform.platform(),
            "architecture": os.environ.get("PROCESSOR_ARCHITECTURE", ""),
            "python": sys.version.split()[0],
        },
        "install": collect_install(install_dir, cfg["hash_files"]),
        "process": collect_process(cfg["process_name"]),
        "health": health,
        "settings": collect_settings(data_dir),
        "shortcuts": collect_shortcuts(),
        "error_log_excerpt": collect_logs(data_dir),
        "source_evidence": collect_source_evidence(repo, cfg),
        "collection_errors": [],
    }


def to_markdown(data: dict[str, Any]) -> str:
    health = data["health"]
    install = data["install"]
    proc = data["process"]
    settings = data["settings"]
    lines = [
        "# mobirail 诊断摘要（脱敏）",
        "",
        f"- 采集时间：{data['generated_at']}",
        f"- 环境：{data['environment']['platform']} / {data['environment']['architecture']}",
        f"- 安装目录：`{install['path']}`（exe 存在：{install['exe_exists']}）",
        f"- 进程：{'运行中 PID ' + ', '.join(proc['pids']) if proc['found'] else '未检测到'}",
        f"- 健康接口：{'✅ 正常' if health['ok'] else '❌ 异常'}，耗时 {health['elapsed_ms']} ms，响应 `{health['payload']}`",
        f"- 数据目录：`{settings['data_dir']}`（存在：{settings['exists']}）",
        f"- 远程 PIN 是否已设置：{settings.get('remote_pin_configured', '未知')}（仅状态，不含值）",
        f"- 配置键名：{settings.get('user_settings_keys', [])}",
        f"- 快捷方式：{data['shortcuts']}",
        "",
        "## 关键文件哈希结果",
        "",
        "| 文件 | SHA-256 |",
        "|------|---------|",
    ]
    lines.extend(f"| `{k}` | `{v}` |" for k, v in install["key_file_hashes"].items())
    lines.extend(["", "## 错误日志摘要（已脱敏）", ""])
    lines.extend(f"- {line}" for line in data["error_log_excerpt"])
    lines.extend(["", "## 源码证据", ""])
    evidence = data["source_evidence"]
    if isinstance(evidence, dict) and "skipped" in evidence:
        lines.append(f"- {evidence['skipped']}")
    else:
        for fid, item in (evidence or {}).items():
            lines.append(f"- 特性 {fid} {item['title']}：{'✅ 通过' if item['pass'] else '❌ 未通过'}")
    lines.extend(
        [
            "",
            "> 结构化数据见同目录 `mobirail-diagnostics.json`。敏感值已掩码为 `<redacted>` / `<redacted-token>`。",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="mobirail 诊断采集器（只读、脱敏）")
    parser.add_argument("--config", type=Path, default=HERE / "check_config.json")
    parser.add_argument("--install-dir", default=None, help="安装目录；默认自动从运行进程/常见路径发现")
    parser.add_argument("--data-dir", default=None, help="数据目录；默认 LOCALAPPDATA 下的 LocalAgentOrchestrator/data")
    parser.add_argument("--repo-dir", default=None, help="源码仓库根目录；不提供则跳过源码证据检查")
    parser.add_argument("--out-dir", type=Path, default=Path.cwd(), help="诊断文件输出目录")
    args = parser.parse_args()

    cfg = json.loads(args.config.resolve().read_text(encoding="utf-8"))
    install_dir = discover_install_dir(args.install_dir)
    data_dir = discover_data_dir(args.data_dir)
    repo = Path(args.repo_dir).expanduser().resolve() if args.repo_dir else None
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    data = build_diagnostics(install_dir, data_dir, repo, cfg)
    json_path = out_dir / "mobirail-diagnostics.json"
    md_path = out_dir / "mobirail-diagnostics.md"
    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(to_markdown(data), encoding="utf-8")

    print(f"诊断 JSON：{json_path}")
    print(f"诊断摘要：{md_path}")
    print(f"健康接口：{'正常' if data['health']['ok'] else '异常'}；进程：{'运行中' if data['process']['found'] else '未检测到'}")
    print("请把这两个文件连同 AI_ANALYSIS_PROMPT.md 一起发给 AI 分析。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
