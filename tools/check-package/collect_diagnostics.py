#!/usr/bin/env python3
"""mobirail 环境与运行体检采集器（只读、脱敏，零外部依赖）。

一键排查：
1. 安装文件完整性（mobirail.exe 与关键文件哈希）
2. 进程挂活与 127.0.0.1:12450 端口占用归属 / 健康接口
3. SQLite 数据库完整性（PRAGMA quick_check / WAL / 核心表统计）
4. 动态 PIN 安全状态与防爆破锁状态（仅状态，绝不输出 PIN 值）
5. ntfy 手机遥控配置与网络连通性（自动检测直连与系统代理）
6. 本地 AI / CLI / local_http / Playwright 网页端可用性
7. 错误日志摘要（自动脱敏）与桌面/开始菜单快捷方式
8. 可选：源码 6 项特性证据核查与一键导出脱敏诊断报告 ZIP

隐私底线：绝不导出 PIN、令牌、API Key、密码、完整私密频道名、任务正文或历史提问内容。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

SENSITIVE_KV = re.compile(
    r"(?i)(token|pin|api[_-]?key|secret|password|authorization)\s*[:=]\s*\S+"
)
LONG_TOKEN = re.compile(r"(?i)\b(?:[A-Za-z0-9_\-]{24,}|[0-9a-f]{32,})\b")

REQUIRED_TABLES = (
    "agent_registry",
    "workflow_slots",
    "task_envelopes",
    "execution_logs",
    "user_settings",
    "settings",
    "gate_decisions",
)

COMMON_CLI_TOOLS = ("gemini", "claude", "codex", "node", "python", "git")
COMMON_LOCAL_AI_PORTS = (
    (11434, "Ollama"),
    (1234, "LM Studio"),
    (8000, "vLLM / OpenAI 兼容服务"),
    (8787, "dsh (8787)"),
    (8790, "dsh (8790)"),
)


def redact(text: str) -> str:
    text = SENSITIVE_KV.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    return LONG_TOKEN.sub("<redacted-token>", text)


def mask_topic(topic: str) -> str:
    clean = str(topic or "").strip()
    if not clean:
        return "<未配置>"
    if len(clean) <= 8:
        return clean[:2] + "****"
    return f"{clean[:4]}****{clean[-3:]}"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_silent(args: list[str], timeout: float = 8.0) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "errors": "replace",
        "timeout": timeout,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return subprocess.run(args, **kwargs)


def tcp_probe(host: str, port: int, timeout: float = 0.6) -> tuple[bool, int]:
    started = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, int((time.monotonic() - started) * 1000)
    except OSError:
        return False, int((time.monotonic() - started) * 1000)


def discover_install_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    candidates: list[Path] = []
    if sys.platform == "win32":
        try:
            ps = run_silent(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_Process -Filter \"Name='mobirail.exe'\").ExecutablePath",
                ],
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
        out = run_silent(["tasklist", "/FI", f"IMAGENAME eq {name}"], timeout=8).stdout
        result["pids"] = re.findall(rf"(?i){re.escape(name)}\s+(\d+)", out)
        result["found"] = bool(result["pids"])
    except Exception as exc:
        result["note"] = redact(str(exc))
    return result


def _resolve_pid_image(pid: str) -> str:
    if sys.platform != "win32" or not pid.isdigit():
        return ""
    try:
        out = run_silent(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], timeout=5).stdout.strip()
        if out and out.startswith('"'):
            return out.split('","', 1)[0].strip('"')
    except Exception:
        pass
    return ""


def collect_port_and_network(health_url: str, process_name: str) -> dict[str, Any]:
    parsed = urlparse(health_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 12450
    port_open, latency_ms = tcp_probe(host, port, timeout=1.5)

    listening_pids: list[dict[str, str]] = []
    port_conflict = False
    if sys.platform == "win32":
        try:
            out = run_silent(["netstat", "-ano", "-p", "TCP"], timeout=8).stdout
            seen: set[str] = set()
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[3].upper() == "LISTENING":
                    local_addr = parts[1]
                    if local_addr.endswith(f":{port}"):
                        pid = parts[4]
                        if pid not in seen:
                            seen.add(pid)
                            img = _resolve_pid_image(pid)
                            listening_pids.append({"pid": pid, "image": img or "unknown"})
            expected_names = {process_name.lower(), "python.exe", "pythonw.exe"}
            if listening_pids and not any(item["image"].lower() in expected_names for item in listening_pids):
                port_conflict = True
        except Exception:
            pass

    local_ai_ports: list[dict[str, Any]] = []
    for ai_port, label in COMMON_LOCAL_AI_PORTS:
        ok, ms = tcp_probe("127.0.0.1", ai_port, timeout=0.35)
        local_ai_ports.append({"port": ai_port, "label": label, "open": ok, "latency_ms": ms})

    return {
        "host": host,
        "port": port,
        "port_open": port_open,
        "tcp_latency_ms": latency_ms,
        "listening_processes": listening_pids,
        "port_conflict": port_conflict,
        "local_ai_ports": local_ai_ports,
    }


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
                    rows = conn.execute("SELECT key, value FROM user_settings").fetchall()
                    kv = {str(k): str(v or "") for k, v in rows}
                    entry["user_settings_keys"] = sorted(kv.keys())
                    entry["remote_pin_configured"] = bool(kv.get("remote_pin", "").strip())
                    try:
                        entry["pin_fail_count"] = int(kv.get("pin_fail_count") or 0)
                    except ValueError:
                        entry["pin_fail_count"] = 0
                    try:
                        locked_until = float(kv.get("pin_locked_until") or 0)
                        remain = max(0, int(locked_until - time.time()))
                        entry["pin_locked"] = remain > 0
                        entry["pin_locked_remaining_sec"] = remain
                    except ValueError:
                        entry["pin_locked"] = False
                        entry["pin_locked_remaining_sec"] = 0
            finally:
                conn.close()
        except Exception as exc:
            entry["db_note"] = redact(str(exc))
    return entry


def collect_database_health(data_dir: Path) -> dict[str, Any]:
    db = data_dir / "pipeline.db"
    result: dict[str, Any] = {
        "exists": db.is_file(),
        "size_bytes": db.stat().st_size if db.is_file() else 0,
        "wal_file_exists": (data_dir / "pipeline.db-wal").is_file(),
        "integrity_ok": False,
        "integrity_result": "",
        "journal_mode": "",
        "tables_present": [],
        "missing_tables": [],
        "row_counts": {},
        "task_status_counts": {},
        "coordinator_agent_id": "builtin_dsh",
        "note": "",
    }
    if not db.is_file():
        result["note"] = "pipeline.db 不存在"
        return result
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        try:
            qc = conn.execute("PRAGMA quick_check").fetchone()
            qc_val = str(qc[0]) if qc else ""
            result["integrity_result"] = qc_val
            result["integrity_ok"] = qc_val.lower() == "ok"

            jm = conn.execute("PRAGMA journal_mode").fetchone()
            result["journal_mode"] = str(jm[0]) if jm else ""

            tables = sorted(
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            )
            result["tables_present"] = tables
            result["missing_tables"] = [t for t in REQUIRED_TABLES if t not in tables]

            for t in REQUIRED_TABLES:
                if t in tables:
                    result["row_counts"][t] = int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])

            if "settings" in tables:
                row = conn.execute(
                    "SELECT value FROM settings WHERE key='coordinator_agent_id'"
                ).fetchone()
                if row and row[0]:
                    result["coordinator_agent_id"] = str(row[0])

            if "task_envelopes" in tables:
                counts: dict[str, int] = {}
                for (raw_json,) in conn.execute("SELECT envelope_json FROM task_envelopes"):
                    st = "unknown"
                    try:
                        obj = json.loads(raw_json) if raw_json else {}
                        st = str(obj.get("status") or "unknown")
                    except Exception:
                        st = "corrupted_json"
                    counts[st] = counts.get(st, 0) + 1
                result["task_status_counts"] = counts
        finally:
            conn.close()
    except Exception as exc:
        result["note"] = redact(str(exc))
    return result


def _probe_ntfy_server(server_url: str) -> dict[str, Any]:
    base = (server_url or "https://ntfy.sh").rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {"reachable": False, "via": "invalid_url", "http_status": 0, "elapsed_ms": 0, "note": "URL 格式无效"}

    probe_url = f"{base}/v1/health"
    attempts = [
        ("direct", urllib.request.build_opener(urllib.request.ProxyHandler({}))),
        ("system_proxy", urllib.request.build_opener()),
    ]
    last_err = ""
    for via, opener in attempts:
        started = time.monotonic()
        try:
            req = urllib.request.Request(probe_url, method="GET", headers={"User-Agent": "mobirail-doctor/1.0"})
            with opener.open(req, timeout=5) as resp:
                return {
                    "reachable": 200 <= resp.status < 400,
                    "via": via,
                    "http_status": resp.status,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "note": "",
                }
        except urllib.error.HTTPError as exc:
            # 自建 ntfy 若未暴露 /v1/health 可能返回 404/405，但服务器本身可达
            if exc.code in (401, 403, 404, 405):
                return {
                    "reachable": True,
                    "via": via,
                    "http_status": exc.code,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "note": f"服务器可达（/v1/health 返回 HTTP {exc.code}）",
                }
            last_err = f"{via}: HTTP {exc.code}"
        except Exception as exc:
            last_err = f"{via}: {redact(str(exc))}"

    return {
        "reachable": False,
        "via": "unreachable",
        "http_status": 0,
        "elapsed_ms": 0,
        "note": last_err,
    }


def collect_ntfy_diagnostics(data_dir: Path, settings_info: dict[str, Any], skip_network: bool = False) -> dict[str, Any]:
    cfg_path = data_dir / "ntfy_config.json"
    entry: dict[str, Any] = {
        "config_exists": cfg_path.is_file(),
        "enabled": False,
        "server_url": "https://ntfy.sh",
        "out_topic_configured": False,
        "out_topic_masked": "<未配置>",
        "in_topic_configured": False,
        "in_topic_masked": "<未配置>",
        "remote_pin_configured": bool(settings_info.get("remote_pin_configured", False)),
        "pin_fail_count": int(settings_info.get("pin_fail_count", 0)),
        "pin_locked": bool(settings_info.get("pin_locked", False)),
        "pin_locked_remaining_sec": int(settings_info.get("pin_locked_remaining_sec", 0)),
        "connectivity": {"reachable": None, "via": "skipped", "http_status": 0, "elapsed_ms": 0, "note": ""},
        "note": "",
    }
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            entry["enabled"] = bool(raw.get("enabled", False))
            server_url = str(raw.get("server_url") or "https://ntfy.sh").strip() or "https://ntfy.sh"
            # 只保留 scheme://host[:port]，避免泄露任何路径中的敏感信息
            parsed = urlparse(server_url)
            safe_server = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else server_url
            entry["server_url"] = safe_server
            out_t = str(raw.get("out_topic") or "").strip()
            in_t = str(raw.get("in_topic") or "").strip()
            entry["out_topic_configured"] = bool(out_t)
            entry["out_topic_masked"] = mask_topic(out_t)
            entry["in_topic_configured"] = bool(in_t)
            entry["in_topic_masked"] = mask_topic(in_t)
        except Exception as exc:
            entry["note"] = redact(str(exc))

    if not skip_network:
        entry["connectivity"] = _probe_ntfy_server(entry["server_url"])
    return entry


def _resolve_cli_binary(cmd: str) -> str | None:
    clean = str(cmd or "").strip().strip('"')
    if not clean:
        return None
    p = Path(clean)
    if p.is_file():
        return str(p)
    found = shutil.which(clean)
    if found:
        return found
    if sys.platform == "win32" and not clean.lower().endswith((".exe", ".cmd", ".bat")):
        for ext in (".exe", ".cmd", ".bat"):
            found = shutil.which(clean + ext)
            if found:
                return found
    return None


def collect_ai_and_cli_availability(data_dir: Path) -> dict[str, Any]:
    cli_tools: dict[str, dict[str, Any]] = {}
    for tool in COMMON_CLI_TOOLS:
        resolved = _resolve_cli_binary(tool)
        cli_tools[tool] = {
            "found": bool(resolved),
            "path": redact(resolved) if resolved else "",
        }

    playwright_pkg = importlib.util.find_spec("playwright") is not None
    pw_cache_root = Path(
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        or (Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright")
    )
    chromium_dirs: list[str] = []
    if pw_cache_root.is_dir():
        try:
            chromium_dirs = sorted(
                p.name for p in pw_cache_root.iterdir() if p.is_dir() and "chromium" in p.name.lower()
            )
        except Exception:
            pass

    profiles_dir = data_dir / "browser_profiles"
    profile_names: list[str] = []
    if profiles_dir.is_dir():
        try:
            profile_names = sorted(p.name for p in profiles_dir.iterdir() if p.is_dir())
        except Exception:
            pass

    agents_summary: list[dict[str, Any]] = []
    by_type: dict[str, int] = {}
    workflow_slots: list[dict[str, Any]] = []
    db = data_dir / "pipeline.db"
    if db.is_file():
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
            try:
                agent_ids: set[str] = set()
                rows = conn.execute(
                    "SELECT agent_id, display_name, adapter_type, status, last_test_ok, key_ref, endpoint_config "
                    "FROM agent_registry ORDER BY adapter_type, display_name"
                ).fetchall()
                for aid, name, atype, st, last_ok, key_ref, cfg_raw in rows:
                    agent_ids.add(str(aid))
                    by_type[str(atype)] = by_type.get(str(atype), 0) + 1
                    try:
                        cfg_obj = json.loads(cfg_raw) if cfg_raw else {}
                    except Exception:
                        cfg_obj = {}

                    target_ok: bool | None = None
                    target_note = ""
                    if atype == "cli_mcp":
                        cmd_path = str(cfg_obj.get("command_path") or "").strip()
                        resolved = _resolve_cli_binary(cmd_path)
                        target_ok = bool(resolved)
                        target_note = "可执行文件就绪" if resolved else (f"未找到命令: {Path(cmd_path).name}" if cmd_path else "未配置命令路径")
                    elif atype == "local_http":
                        base_url = str(cfg_obj.get("base_url") or "").strip()
                        parsed = urlparse(base_url)
                        if parsed.hostname in ("127.0.0.1", "localhost") and parsed.port:
                            ok, ms = tcp_probe(parsed.hostname, parsed.port, timeout=0.4)
                            target_ok = ok
                            target_note = f"端口 {parsed.port} 可达 ({ms}ms)" if ok else f"端口 {parsed.port} 未监听"
                        else:
                            target_note = "非本机端口，跳过探测"
                    elif atype == "web_playwright":
                        provider = str(cfg_obj.get("provider") or "").strip()
                        has_profile = provider in profile_names if provider else False
                        target_ok = bool(chromium_dirs)
                        target_note = (
                            f"Chromium 就绪，登录态目录：{'已存在' if has_profile else '未登录'}"
                            if chromium_dirs
                            else "未检测到 Playwright Chromium"
                        )
                    elif atype == "official_api":
                        has_key = bool(str(key_ref or "").strip())
                        target_ok = has_key
                        target_note = "已绑定密钥引用" if has_key else "未配置 API Key"

                    agents_summary.append(
                        {
                            "agent_id": str(aid),
                            "display_name": str(name),
                            "adapter_type": str(atype),
                            "status": str(st),
                            "last_test_ok": bool(last_ok),
                            "target_available": target_ok,
                            "target_note": target_note,
                        }
                    )

                slot_rows = conn.execute(
                    "SELECT step_order, role_name, bound_agent_id, require_approval, ask_popup, timeout_skip_sec "
                    "FROM workflow_slots ORDER BY step_order"
                ).fetchall()
                for step_order, role_name, bound_id, req_app, ask_pop, timeout_sec in slot_rows:
                    workflow_slots.append(
                        {
                            "step_order": int(step_order),
                            "role_name": str(role_name),
                            "bound_agent_id": str(bound_id or ""),
                            "bound_agent_exists": bool(bound_id and str(bound_id) in agent_ids),
                            "require_approval": bool(req_app),
                            "ask_popup": bool(ask_pop),
                            "timeout_skip_sec": int(timeout_sec or 0),
                        }
                    )
            finally:
                conn.close()
        except Exception:
            pass

    return {
        "cli_tools_in_path": cli_tools,
        "playwright": {
            "python_package_installed": playwright_pkg,
            "browsers_dir": str(pw_cache_root),
            "chromium_installed": bool(chromium_dirs),
            "chromium_versions": chromium_dirs,
            "browser_profiles": profile_names,
        },
        "agents_total": len(agents_summary),
        "agents_by_type": by_type,
        "agents": agents_summary,
        "workflow_slots": workflow_slots,
    }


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
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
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


def evaluate_health_checks(data: dict[str, Any]) -> dict[str, Any]:
    checks: list[dict[str, str]] = []

    def add(cid: str, name: str, status: str, detail: str, advice: str = "") -> None:
        checks.append({"id": cid, "name": name, "status": status, "detail": detail, "advice": advice})

    # 1. 安装完整性
    inst = data["install"]
    missing_files = [k for k, v in inst["key_file_hashes"].items() if v == "MISSING"]
    if inst["exe_exists"] and not missing_files:
        add("install", "安装文件完整性", "PASS", f"主程序与 {len(inst['key_file_hashes'])} 个关键文件均完整")
    elif inst["exe_exists"]:
        add(
            "install",
            "安装文件完整性",
            "WARN",
            f"主程序存在，但缺少 {len(missing_files)} 个附属文件：{', '.join(missing_files[:3])}",
            "建议重新运行 mobirail-Setup-v1.0.0.exe 覆盖安装（历史数据会自动保留）",
        )
    else:
        add(
            "install",
            "安装文件完整性",
            "FAIL",
            f"未在 {inst['path']} 找到 mobirail.exe",
            "请确认已安装 mobirail 或通过 --install-dir 指定安装路径",
        )

    # 2. 进程与托盘挂活
    proc = data["process"]
    if proc["found"]:
        add("process", "后台进程与托盘挂活", "PASS", f"mobirail.exe 运行中（PID: {', '.join(proc['pids'])}）")
    else:
        add(
            "process",
            "后台进程与托盘挂活",
            "WARN",
            "未检测到正在运行的 mobirail.exe",
            "双击桌面或任务栏上的 mobirail 图标启动程序",
        )

    # 3. 本地端口与健康接口
    net = data["network"]
    health = data["health"]
    if health["ok"] and not net["port_conflict"]:
        ver = (health.get("payload") or {}).get("version", "未知")
        add("service_port", "本地引擎端口与健康接口", "PASS", f"127.0.0.1:{net['port']} 正常响应 v{ver}（{health['elapsed_ms']}ms）")
    elif net["port_conflict"]:
        owners = ", ".join(f"{p['image']}(PID {p['pid']})" for p in net["listening_processes"])
        add(
            "service_port",
            "本地引擎端口与健康接口",
            "FAIL",
            f"端口 {net['port']} 被其他程序占用：{owners}",
            "请先关闭占用 12450 端口的程序后再重启 mobirail",
        )
    else:
        add(
            "service_port",
            "本地引擎端口与健康接口",
            "FAIL",
            f"127.0.0.1:{net['port']} 未响应（{health['note'] or '连接失败'}）",
            "请启动 mobirail 后重试；若已启动仍失败请查看下方错误日志摘要",
        )

    # 4. SQLite 数据库
    db = data["database"]
    if db["exists"] and db["integrity_ok"] and not db["missing_tables"]:
        tasks_cnt = db["row_counts"].get("task_envelopes", 0)
        agents_cnt = db["row_counts"].get("agent_registry", 0)
        add(
            "database",
            "SQLite 数据库健康度",
            "PASS",
            f"quick_check=ok，模式={db['journal_mode']}，已注册工具 {agents_cnt} 个，历史任务 {tasks_cnt} 条",
        )
    elif not db["exists"]:
        add("database", "SQLite 数据库健康度", "WARN", "pipeline.db 尚未创建", "首次启动 mobirail 后会自动初始化数据库")
    else:
        add(
            "database",
            "SQLite 数据库健康度",
            "FAIL",
            f"integrity={db['integrity_result']}，缺失表={db['missing_tables']}，备注={db['note']}",
            "先备份 %LOCALAPPDATA%\\LocalAgentOrchestrator\\data\\pipeline.db 再排查修复",
        )

    # 5. 动态 PIN 安全状态
    ntfy = data["ntfy"]
    if ntfy["pin_locked"]:
        add(
            "remote_pin",
            "动态 PIN 安全状态",
            "WARN",
            f"触发防爆破保护锁定中（剩余 {ntfy['pin_locked_remaining_sec']} 秒，错误 {ntfy['pin_fail_count']} 次）",
            "等待锁定自动解除，或在电脑端设置面板重新保存个人 PIN",
        )
    elif ntfy["remote_pin_configured"]:
        add("remote_pin", "动态 PIN 安全状态", "PASS", f"已设置个人安全 PIN（累计失败 {ntfy['pin_fail_count']} 次）")
    else:
        add(
            "remote_pin",
            "动态 PIN 安全状态",
            "WARN",
            "尚未设置个人 PIN（远程遥控当前处于安全锁定状态）",
            "如需手机遥控，请在 mobirail 设置面板自主设定 4 位以上个人 PIN",
        )

    # 6. ntfy 遥控配置与连通性
    conn = ntfy["connectivity"]
    if not ntfy["enabled"]:
        add(
            "ntfy",
            "ntfy 手机遥控状态",
            "WARN",
            f"未启用（频道：{ntfy['out_topic_masked']} / {ntfy['in_topic_masked']}，网络：{conn['via']}）",
            "若需手机接收进度与下达指令，请在设置页开启 ntfy 并扫码配对",
        )
    elif conn.get("reachable") is True and ntfy["out_topic_configured"] and ntfy["in_topic_configured"]:
        add(
            "ntfy",
            "ntfy 手机遥控状态",
            "PASS",
            f"已启用且 {ntfy['server_url']} 可达（{conn['via']}，{conn['elapsed_ms']}ms）",
        )
    elif conn.get("reachable") is None:
        add("ntfy", "ntfy 手机遥控状态", "PASS", f"已启用（离线模式已跳过网络连通性探测）")
    else:
        add(
            "ntfy",
            "ntfy 手机遥控状态",
            "FAIL",
            f"无法连接 {ntfy['server_url']}（{conn.get('note') or '超时/不可达'}）",
            "请检查本机网络或系统代理设置，或在设置中改用自建 ntfy 服务器",
        )

    # 7. 本地 AI / CLI / Playwright 可用性
    ai = data["ai_runtime"]
    ready_agents = [a for a in ai["agents"] if a["target_available"] is True]
    broken_slots = [s for s in ai["workflow_slots"] if not s["bound_agent_exists"]]
    if ready_agents and not broken_slots:
        add(
            "ai_runtime",
            "本地 AI / CLI / 网页端可用性",
            "PASS",
            f"{len(ready_agents)}/{ai['agents_total']} 个已登记工具就绪，4 个流水线岗位绑定有效",
        )
    elif ready_agents:
        add(
            "ai_runtime",
            "本地 AI / CLI / 网页端可用性",
            "WARN",
            f"{len(ready_agents)}/{ai['agents_total']} 个工具就绪，但有 {len(broken_slots)} 个流水线岗位未绑定有效工具",
            "请在 mobirail 主界面为各岗位重新拖入或选择可用工具",
        )
    else:
        add(
            "ai_runtime",
            "本地 AI / CLI / 网页端可用性",
            "WARN",
            f"暂未检测到可直接运行的本地 CLI/端口/API 工具（已登记 {ai['agents_total']} 个）",
            "请安装 Gemini/Claude CLI、启动本地 Ollama/LM Studio，或登录 Playwright 网页端 AI",
        )

    # 8. 快捷方式
    shortcuts = data["shortcuts"]
    if shortcuts:
        add("shortcuts", "桌面与开始菜单入口", "PASS", f"检测到 {len(shortcuts)} 个 mobirail 快捷方式")
    else:
        add(
            "shortcuts",
            "桌面与开始菜单入口",
            "WARN",
            "未在桌面或开始菜单发现 mobirail.lnk",
            "可通过安装包修复或手动为 mobirail.exe 创建快捷方式并固定任务栏",
        )

    counts = {"PASS": 0, "WARN": 0, "FAIL": 0}
    for item in checks:
        counts[item["status"]] = counts.get(item["status"], 0) + 1

    if counts["FAIL"] > 0:
        verdict = "存在故障，建议按下方建议优先修复"
    elif counts["WARN"] > 0:
        verdict = "运行基本正常，存在少量提醒项可按需优化"
    else:
        verdict = "全部体检项通过，运行状态健康"

    return {"verdict": verdict, "counts": counts, "checks": checks}


def build_diagnostics(
    install_dir: Path,
    data_dir: Path,
    repo: Path | None,
    cfg: dict[str, Any],
    *,
    skip_network: bool = False,
) -> dict[str, Any]:
    health = collect_health(cfg["health_url"])
    settings_info = collect_settings(data_dir)
    data: dict[str, Any] = {
        "schema_version": "2.0",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "environment": {
            "platform": platform.platform(),
            "architecture": os.environ.get("PROCESSOR_ARCHITECTURE", ""),
            "python": sys.version.split()[0],
        },
        "install": collect_install(install_dir, cfg["hash_files"]),
        "process": collect_process(cfg["process_name"]),
        "network": collect_port_and_network(cfg["health_url"], cfg["process_name"]),
        "health": health,
        "database": collect_database_health(data_dir),
        "settings": settings_info,
        "ntfy": collect_ntfy_diagnostics(data_dir, settings_info, skip_network=skip_network),
        "ai_runtime": collect_ai_and_cli_availability(data_dir),
        "shortcuts": collect_shortcuts(),
        "error_log_excerpt": collect_logs(data_dir),
        "source_evidence": collect_source_evidence(repo, cfg),
        "collection_errors": [],
    }
    data["summary"] = evaluate_health_checks(data)
    return data


def to_markdown(data: dict[str, Any]) -> str:
    summary = data["summary"]
    health = data["health"]
    install = data["install"]
    proc = data["process"]
    net = data["network"]
    db = data["database"]
    ntfy = data["ntfy"]
    ai = data["ai_runtime"]

    badge = {"PASS": "✅ 通过", "WARN": "⚠️ 提醒", "FAIL": "❌ 异常"}
    lines = [
        "# mobirail 环境与运行体检报告（脱敏）",
        "",
        f"- **体检结论**：{summary['verdict']}（通过 {summary['counts']['PASS']} / 提醒 {summary['counts']['WARN']} / 异常 {summary['counts']['FAIL']}）",
        f"- **采集时间**：{data['generated_at']}",
        f"- **系统环境**：{data['environment']['platform']} / {data['environment']['architecture']} / Python {data['environment']['python']}",
        "",
        "## 一、分项体检总览",
        "",
        "| 检查项 | 状态 | 详情 | 建议操作 |",
        "|--------|------|------|----------|",
    ]
    for item in summary["checks"]:
        lines.append(
            f"| {item['name']} | {badge.get(item['status'], item['status'])} | {item['detail']} | {item['advice'] or '—'} |"
        )

    lines.extend(
        [
            "",
            "## 二、服务、端口与数据库",
            "",
            f"- 安装目录：`{install['path']}`（`mobirail.exe` 存在：{install['exe_exists']}）",
            f"- 进程状态：{'运行中 PID ' + ', '.join(proc['pids']) if proc['found'] else '未检测到'}",
            f"- 本地端口：`{net['host']}:{net['port']}`（TCP 开放：{net['port_open']}，占用冲突：{net['port_conflict']}，监听进程：`{net['listening_processes']}`）",
            f"- 健康接口：{'✅ 正常' if health['ok'] else '❌ 异常'}，耗时 {health['elapsed_ms']} ms，响应 `{health['payload']}`",
            f"- 数据库：`{data['settings']['data_dir']}` / `pipeline.db`（完整性：`{db['integrity_result']}`，模式：`{db['journal_mode']}`，协调员：`{db['coordinator_agent_id']}`）",
            f"- 表记录统计：`{db['row_counts']}`",
            f"- 任务状态分布：`{db['task_status_counts']}`",
            "",
            "## 三、ntfy 手机遥控与安全状态（已脱敏）",
            "",
            f"- 远程开关：{'已开启' if ntfy['enabled'] else '未开启'}（服务器：`{ntfy['server_url']}`）",
            f"- 频道状态：推送频道 `{ntfy['out_topic_masked']}` / 指令频道 `{ntfy['in_topic_masked']}`",
            f"- 个人 PIN：{'已设置' if ntfy['remote_pin_configured'] else '未设置'}（锁定中：{ntfy['pin_locked']}，错误次数：{ntfy['pin_fail_count']}）",
            f"- 连通性探测：可达={ntfy['connectivity']['reachable']}，方式=`{ntfy['connectivity']['via']}`，HTTP={ntfy['connectivity']['http_status']}，耗时={ntfy['connectivity']['elapsed_ms']}ms（{ntfy['connectivity']['note'] or '正常'}）",
            "",
            "## 四、本地 AI / CLI / Playwright 可用性",
            "",
            f"- 系统 PATH 工具：{', '.join(f'{k}:' + ('✅' if v['found'] else '—') for k, v in ai['cli_tools_in_path'].items())}",
            f"- 本机常见 AI 端口：{', '.join(f'{p['label']}({p['port']}):' + ('✅' if p['open'] else '—') for p in net['local_ai_ports'])}",
            f"- Playwright：`python包={'✅' if ai['playwright']['python_package_installed'] else '—'}`，`Chromium={'✅' if ai['playwright']['chromium_installed'] else '—'}`，已保存登录态：`{ai['playwright']['browser_profiles']}`",
            "",
            "| 已登记 Agent | 类型 | 状态 | 目标探测 | 说明 |",
            "|--------------|------|------|----------|------|",
        ]
    )
    for ag in ai["agents"]:
        t_flag = "✅" if ag["target_available"] is True else ("❌" if ag["target_available"] is False else "—")
        lines.append(
            f"| {ag['display_name']} (`{ag['agent_id']}`) | `{ag['adapter_type']}` | `{ag['status']}` | {t_flag} | {ag['target_note']} |"
        )

    lines.extend(["", "## 五、关键文件哈希结果", "", "| 文件 | SHA-256 |", "|------|---------|"])
    lines.extend(f"| `{k}` | `{v}` |" for k, v in install["key_file_hashes"].items())

    lines.extend(["", "## 六、错误日志摘要（已脱敏）", ""])
    lines.extend(f"- {line}" for line in data["error_log_excerpt"])

    lines.extend(["", "## 七、源码证据", ""])
    evidence = data["source_evidence"]
    if isinstance(evidence, dict) and "skipped" in evidence:
        lines.append(f"- {evidence['skipped']}")
    else:
        for fid, item in (evidence or {}).items():
            lines.append(f"- 特性 {fid} {item['title']}：{'✅ 通过' if item['pass'] else '❌ 未通过'}")

    lines.extend(
        [
            "",
            "> 结构化数据见同目录 `mobirail-diagnostics.json`。所有 PIN、令牌、API Key 与完整频道名均已脱敏。",
        ]
    )
    return "\n".join(lines) + "\n"


def export_report_zip(out_dir: Path, json_path: Path, md_path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    zip_path = out_dir / f"mobirail-诊断报告-{stamp}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(json_path, arcname=json_path.name)
        zf.write(md_path, arcname=md_path.name)
        prompt_file = HERE / "AI_ANALYSIS_PROMPT.md"
        if prompt_file.is_file():
            zf.write(prompt_file, arcname=prompt_file.name)
    return zip_path


def print_console_summary(data: dict[str, Any], json_path: Path, md_path: Path, zip_path: Path | None) -> None:
    summary = data["summary"]
    icons = {"PASS": "[PASS]", "WARN": "[WARN]", "FAIL": "[FAIL]"}
    print("=" * 64)
    print(f" mobirail 环境与运行体检结果：{summary['verdict']}")
    print(
        f" 统计：通过 {summary['counts']['PASS']} | 提醒 {summary['counts']['WARN']} | 异常 {summary['counts']['FAIL']}"
    )
    print("=" * 64)
    for item in summary["checks"]:
        print(f" {icons.get(item['status'], '[INFO]')} {item['name']}：{item['detail']}")
        if item["advice"]:
            print(f"        -> 建议：{item['advice']}")
    print("-" * 64)
    print(f" 诊断 JSON：{json_path}")
    print(f" 诊断摘要：{md_path}")
    if zip_path:
        print(f" 打包报告：{zip_path}")
    print(" 提示：所有敏感信息已自动脱敏，可直接把报告压缩包发给 AI 或开发者分析。")
    print("=" * 64)


def main() -> int:
    parser = argparse.ArgumentParser(description="mobirail 环境与运行体检采集器（只读、脱敏）")
    parser.add_argument("--config", type=Path, default=HERE / "check_config.json")
    parser.add_argument("--install-dir", default=None, help="安装目录；默认自动发现")
    parser.add_argument("--data-dir", default=None, help="数据目录；默认 LOCALAPPDATA 下的 LocalAgentOrchestrator/data")
    parser.add_argument("--repo-dir", default=None, help="源码仓库根目录；不提供则跳过源码证据检查")
    parser.add_argument("--out-dir", type=Path, default=Path.cwd(), help="诊断文件输出目录")
    parser.add_argument("--skip-network", action="store_true", help="跳过外网 ntfy 连通性探测（纯离线体检）")
    parser.add_argument("--zip", action="store_true", help="同时导出可直接发送的脱敏诊断报告 ZIP")
    args = parser.parse_args()

    cfg = json.loads(args.config.resolve().read_text(encoding="utf-8"))
    install_dir = discover_install_dir(args.install_dir)
    data_dir = discover_data_dir(args.data_dir)
    repo = Path(args.repo_dir).expanduser().resolve() if args.repo_dir else None
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    data = build_diagnostics(install_dir, data_dir, repo, cfg, skip_network=args.skip_network)
    json_path = out_dir / "mobirail-diagnostics.json"
    md_path = out_dir / "mobirail-diagnostics.md"
    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(to_markdown(data), encoding="utf-8")

    zip_path = export_report_zip(out_dir, json_path, md_path) if args.zip else None
    print_console_summary(data, json_path, md_path, zip_path)
    return 1 if data["summary"]["counts"]["FAIL"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
