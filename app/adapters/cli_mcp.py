"""本地合法程序（.exe/.bat/.py）、Antigravity CLI 与标准 MCP 命令行适配器（严格禁用 shell=True）。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from app.adapters.base import BaseAdapter, ExecuteResult, TestResult, clean_output
from app.config import DATA_DIR
from app.error_translator import translate_exception

# 禁止直接将高危系统 Shell / LOLBins 注册为本地 AI 执行器
_BLOCKED_EXECUTABLES: frozenset[str] = frozenset(
    {
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "wscript.exe",
        "cscript.exe",
        "mshta.exe",
        "rundll32.exe",
        "regsvr32.exe",
        "certutil.exe",
        "bitsadmin.exe",
        "msiexec.exe",
    }
)
# Windows cmd.exe 批处理高危元字符拦截（防止 .cmd/.bat 静态参数命令注入）
_BATCH_DANGEROUS_CHARS: tuple[str, ...] = ("&", "|", ">", "<", "^", "%", "!", "\r", "\n", ";", "`")

# Windows GUI 进程派生控制台子进程时必须携带 CREATE_NO_WINDOW，彻底杜绝桌面弹出 cmd 黑框
_WIN_NO_WINDOW_FLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0


def _common_cli_search_dirs(extra_dirs: list[Path] | None = None) -> list[Path]:
    """返回 Windows 下常见的 CLI 安装目录（npm 全局、Antigravity、用户本地 bin 等）。"""
    dirs: list[Path] = []
    if extra_dirs:
        dirs.extend(extra_dirs)
    appdata = os.environ.get("APPDATA")
    localappdata = os.environ.get("LOCALAPPDATA")
    home = Path.home()
    candidates = [
        Path(appdata) / "npm" if appdata else None,
        Path(localappdata) / "agy" / "bin" if localappdata else None,
        Path(localappdata) / "Programs" / "Ollama" if localappdata else None,
        Path(localappdata) / "Programs" / "WorkBuddy" if localappdata else None,
        home / ".local" / "bin",
        home / ".npm-global",
    ]
    for item in candidates:
        if item and item.exists() and item.is_dir():
            dirs.append(item)
    return dirs


def resolve_cli_executable(raw: str, *, extra_dirs: list[Path] | None = None) -> Path | None:
    """
    智能解析本地命令行程序路径：
    1. 绝对/相对文件存在时直接返回；
    2. 在系统 PATH 与常见 npm/CLI 目录下通过 shutil.which() 优先解析 .exe / .cmd / .bat；
    3. 若命中无扩展名或 .ps1 的 npm shim，优先切换为同目录 .cmd / .exe，避免 Windows 下 WinError 193 / FileNotFoundError。
    """
    cleaned = str(raw or "").strip().strip('"').strip("'")
    if not cleaned:
        return None

    direct = Path(cleaned)
    if direct.exists() and direct.is_file():
        return direct.resolve()

    search_dirs = _common_cli_search_dirs(extra_dirs)
    path_parts = [str(d) for d in search_dirs]
    env_path = os.environ.get("PATH", "")
    if env_path:
        path_parts.append(env_path)
    combined_path = os.pathsep.join(path_parts)

    win_exts = (".exe", ".cmd", ".bat", ".com")
    has_ext = bool(Path(cleaned).suffix)

    # 先按优先可执行扩展名查找，避免 Windows 下 npm 命令误命中无扩展名 bash 脚本或 .ps1
    if sys.platform == "win32" and not has_ext:
        for ext in win_exts:
            hit = shutil.which(f"{cleaned}{ext}", path=combined_path)
            if hit:
                return Path(hit).resolve()

    found = shutil.which(cleaned, path=combined_path)
    if found:
        found_path = Path(found).resolve()
        if sys.platform == "win32" and found_path.suffix.lower() not in (*win_exts, ".py"):
            for ext in win_exts:
                sibling = found_path.with_suffix(ext)
                if sibling.exists() and sibling.is_file():
                    return sibling.resolve()
        return found_path

    # 兜底：在额外目录中直接匹配文件名
    for directory in search_dirs:
        if has_ext:
            candidate = directory / cleaned
            if candidate.exists() and candidate.is_file():
                return candidate.resolve()
        else:
            for ext in (*win_exts, ".py", ""):
                candidate = directory / f"{cleaned}{ext}"
                if candidate.exists() and candidate.is_file():
                    return candidate.resolve()
    if sys.platform == "win32" and cleaned.lower() in ("codex", "codex.exe"):
        # 桌面快捷方式启动时没有 Codex 会话临时添加的 PATH。
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        try:
            result = subprocess.run(
                [str(shell), "-NoProfile", "-NonInteractive", "-Command",
                 "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                 "(Get-AppxPackage -Name OpenAI.Codex | Where-Object PackageFamilyName "
                 "-eq 'OpenAI.Codex_2p2nqsd0c76g0').InstallLocation"],
                capture_output=True, encoding="utf-8-sig", errors="replace", timeout=8,
                creationflags=_WIN_NO_WINDOW_FLAGS,
            )
            for location in result.stdout.splitlines():
                root = Path(location.strip())
                candidate = root / "app/resources/codex.exe"
                if root.is_absolute() and candidate.is_file():
                    return candidate.resolve()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def _extract_cli_text(raw_stdout: str) -> str:
    """兼容纯文本输出与 CLI JSON 封装输出（如 Antigravity / Gemini / Claude CLI）。"""
    cleaned = clean_output(raw_stdout, max_len=None)
    if not cleaned:
        return ""
    # 若 CLI 返回顶层 JSON 包装（含 response/result/text），提取内部正文，否则原样返回
    if cleaned.startswith("{") and cleaned.endswith("}"):
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, dict):
                # 若本身已是电子面单 JSON（含 task_id + deliverable），保持原样供上层解析
                if "deliverable" in obj and ("summary" in obj or "next_action" in obj):
                    return cleaned
                for key in ("response", "result", "text", "output"):
                    if isinstance(obj.get(key), str) and obj[key].strip():
                        return clean_output(obj[key], max_len=None)
        except json.JSONDecodeError:
            pass
    return cleaned


def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """跨平台强杀子进程及其衍生进程树（Windows 使用静默无弹窗 taskkill /T /F）。"""
    pid = getattr(proc, "pid", None)
    if pid and sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
                creationflags=_WIN_NO_WINDOW_FLAGS,
            )
            return
        except Exception:
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


class CliMcpAdapter(BaseAdapter):
    adapter_type = "cli_mcp"

    def _resolve_command_path(self) -> Path:
        raw = str(self.endpoint_config.get("command_path") or "").strip().strip('"').strip("'")
        if not raw:
            raise FileNotFoundError("未填写本地程序路径")
        resolved = resolve_cli_executable(raw)
        if resolved is not None:
            if resolved.name.lower() in _BLOCKED_EXECUTABLES:
                raise PermissionError(f"安全拦截：禁止将系统高危解释器/工具（{resolved.name}）直接注册为执行器")
            return resolved
        raise FileNotFoundError(f"找不到指定的本地程序文件: {raw}")

    def _resolve_safe_cwd(self) -> Path:
        """强制将 CLI 子进程工作目录锁定在受控工作区内，避免继承敏感系统或用户根目录。"""
        custom_cwd = str(self.endpoint_config.get("working_dir") or "").strip()
        if custom_cwd:
            cand = Path(custom_cwd).resolve()
            if cand.exists() and cand.is_dir():
                return cand
        sandbox = (DATA_DIR / "workspace").resolve()
        sandbox.mkdir(parents=True, exist_ok=True)
        return sandbox

    def _build_exec_argv(self, resolved_path: Path, args: list[str]) -> list[str]:
        suffix = resolved_path.suffix.lower()
        if suffix == ".py":
            return [sys.executable, str(resolved_path), *args]
        if suffix in (".bat", ".cmd"):
            # 严格拦截 .cmd/.bat 静态参数中的批处理元字符，阻断 cmd.exe 二次展开注入
            for arg in args:
                if any(ch in str(arg) for ch in _BATCH_DANGEROUS_CHARS):
                    raise ValueError(f"安全拦截：批处理参数包含危险命令元字符（{str(arg)[:40]}）")
            # 通过 cmd.exe /d /c 参数数组启动（绝不使用 shell=True）
            cmd_exe = shutil.which("cmd.exe") or "cmd.exe"
            return [cmd_exe, "/d", "/c", str(resolved_path), *args]
        return [str(resolved_path), *args]

    async def _run_exec(
        self,
        argv: list[str],
        timeout_sec: float,
        *,
        stdin_text: str | None = None,
        max_out_len: int | None = 260,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> tuple[int, str, str]:
        safe_cwd = cwd or self._resolve_safe_cwd()
        spawn_kwargs: dict[str, object] = {
            "stdin": asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": str(safe_cwd),
        }
        if env is not None:
            spawn_kwargs["env"] = env
        if sys.platform == "win32":
            spawn_kwargs["creationflags"] = _WIN_NO_WINDOW_FLAGS

        proc = await asyncio.create_subprocess_exec(*argv, **spawn_kwargs)
        stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes),
                timeout=timeout_sec,
            )
        except (asyncio.TimeoutError, TimeoutError):
            _kill_process_tree(proc)
            try:
                await proc.wait()
            except Exception:
                pass
            raise asyncio.TimeoutError()
        except asyncio.CancelledError:
            _kill_process_tree(proc)
            try:
                await proc.wait()
            except Exception:
                pass
            raise
        return (
            int(proc.returncode or 0),
            clean_output(stdout_b, max_out_len),
            clean_output(stderr_b, max_out_len),
        )

    async def test_connection(self) -> TestResult:
        started = time.perf_counter()
        try:
            resolved = self._resolve_command_path()
            if resolved.is_dir():
                return TestResult(
                    ok=False,
                    latency_ms=1,
                    message="选择的路径是文件夹而非可执行程序，请重新选择有效的程序或脚本文件",
                )

            raw_args = [str(a).strip() for a in (self.endpoint_config.get("args") or []) if str(a).strip()]
            has_prompt_placeholder = any(("{prompt}" in a or "{system_prompt}" in a) for a in raw_args)
            args = [] if has_prompt_placeholder else raw_args
            suffix = resolved.suffix.lower()

            if suffix == ".py":
                code, out, err = await self._run_exec(
                    [sys.executable, "-m", "py_compile", str(resolved)],
                    min(self.timeout_sec, 15.0),
                )
                if code != 0:
                    latency_ms = max(1, int((time.perf_counter() - started) * 1000))
                    return TestResult(
                        ok=False,
                        latency_ms=latency_ms,
                        message="Python 脚本存在语法错误，请检查脚本文件后再接入",
                        raw_preview=err or out,
                    )

            if has_prompt_placeholder and suffix != ".py":
                # 含 {prompt} 运行参数的 CLI 工具（如 agy.exe / gemini），改用 --version 轻探测（零额度消耗）
                argv = self._build_exec_argv(resolved, ["--version"])
                code, out, err = await self._run_exec(argv, min(self.timeout_sec, 10.0))
                latency_ms = max(1, int((time.perf_counter() - started) * 1000))
                if code == 0:
                    ver = (out or err or "").splitlines()[0].strip() if (out or err) else ""
                    ver_note = f" {ver}" if ver else ""
                    return TestResult(
                        ok=True,
                        latency_ms=latency_ms,
                        message=f"本地 CLI 探测通过（{resolved.name}{ver_note}，耗时 {latency_ms}ms）",
                        raw_preview=out or err or resolved.name,
                    )

            if args:
                argv = self._build_exec_argv(resolved, args)
                code, out, err = await self._run_exec(argv, min(self.timeout_sec, 20.0))
                latency_ms = max(1, int((time.perf_counter() - started) * 1000))
                preview = out or err
                if code == 0:
                    return TestResult(
                        ok=True,
                        latency_ms=latency_ms,
                        message=f"本地程序探测通过（耗时 {latency_ms}ms）",
                        raw_preview=preview or resolved.name,
                    )
                return TestResult(
                    ok=False,
                    latency_ms=latency_ms,
                    message=f"本地程序执行返回非零退出码（{code}），请检查启动参数是否正确",
                    raw_preview=preview,
                )

            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            kind_note = "Python 脚本语法校验通过" if suffix == ".py" else "可执行文件路径有效"
            return TestResult(
                ok=True,
                latency_ms=latency_ms,
                message=f"{kind_note}（{resolved.name}，耗时 {latency_ms}ms）",
                raw_preview=str(resolved),
            )
        except (PermissionError, ValueError) as exc:
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            msg = str(exc) if "安全拦截" in str(exc) else translate_exception(exc)
            return TestResult(
                ok=False,
                latency_ms=latency_ms,
                message=msg,
            )
        except Exception as exc:
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            return TestResult(
                ok=False,
                latency_ms=latency_ms,
                message=translate_exception(exc),
            )

    async def execute(self, system_prompt: str, user_prompt: str) -> ExecuteResult:
        """支持通过参数占位符（{prompt}/{system_prompt}）或标准输入（stdin）安全传递提示词。"""
        started = time.perf_counter()
        try:
            resolved = self._resolve_command_path()
            combined_prompt = (
                f"{system_prompt.strip()}\n\n{user_prompt.strip()}"
                if system_prompt.strip()
                else user_prompt.strip()
            )
            raw_args = [str(a) for a in (self.endpoint_config.get("args") or []) if str(a).strip()]
            input_mode = str(self.endpoint_config.get("input_mode") or "auto").strip().lower()

            has_placeholder = any(("{prompt}" in a or "{system_prompt}" in a) for a in raw_args)
            is_win_batch = sys.platform == "win32" and resolved.suffix.lower() in (".cmd", ".bat")
            exec_args: list[str] = []
            stdin_payload: str | None = None

            if is_win_batch:
                # 安全铁律：Windows .cmd/.bat 经由 cmd.exe /d /c 启动，无论提示词长短或是否含换行，
                # 严禁将动态用户输入拼入命令行参数（防止 & | > < ^ %VAR% 命令注入与环境变量泄露），
                # 一律强制剥离占位符参数并走完整的 stdin 通道。
                skip_prev_flag = {"-p", "--prompt", "--print"}
                for a in raw_args:
                    if "{prompt}" in a or "{system_prompt}" in a:
                        if exec_args and exec_args[-1].lower() in skip_prev_flag:
                            exec_args.pop()
                        continue
                    exec_args.append(a)
                stdin_payload = combined_prompt
            elif has_placeholder:
                for a in raw_args:
                    replaced = a.replace("{system_prompt}", system_prompt).replace("{prompt}", combined_prompt)
                    exec_args.append(replaced)
            elif input_mode == "arg":
                exec_args = [*raw_args, combined_prompt]
            else:
                # 默认 stdin 模式（兼容 Antigravity CLI / Gemini CLI / 本地 Python 脚本，不受命令行长度限制）
                exec_args = list(raw_args)
                stdin_payload = combined_prompt

            exec_env: dict[str, str] | None = None
            # 安全收敛：默认不自动绕过 Gemini CLI 工作区信任确认，仅当用户在工具配置中显式勾选 trust_workspace=True 时开启
            if "gemini" in resolved.stem.lower() and self.endpoint_config.get("trust_workspace") is True:
                exec_env = os.environ.copy()
                exec_env.setdefault("GEMINI_CLI_TRUST_WORKSPACE", "true")

            argv = self._build_exec_argv(resolved, exec_args)
            code, out, err = await self._run_exec(
                argv,
                self.timeout_sec,
                stdin_text=stdin_payload,
                max_out_len=None,
                env=exec_env,
            )
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))

            if code != 0 and not out.strip():
                err_lower = err.lower()
                is_rl = ("429" in err_lower) or ("rate limit" in err_lower) or ("quota" in err_lower)
                return ExecuteResult(
                    ok=False,
                    output="",
                    latency_ms=latency_ms,
                    error_message=err[:300] or f"本地 CLI 退出码非零 ({code})",
                    retryable=True,
                    is_rate_limit=is_rl,
                    is_plain_text_tool=True,
                )

            cleaned = _extract_cli_text(out or err)
            return ExecuteResult(
                ok=True,
                output=cleaned,
                latency_ms=latency_ms,
                is_plain_text_tool=True,
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            return ExecuteResult(
                ok=False,
                output="",
                latency_ms=latency_ms,
                error_message=translate_exception(exc),
                retryable=True,
                is_timeout=True,
                is_plain_text_tool=True,
            )
        except (PermissionError, ValueError) as exc:
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            is_sec = "安全拦截" in str(exc)
            return ExecuteResult(
                ok=False,
                output="",
                latency_ms=latency_ms,
                error_message=str(exc) if is_sec else translate_exception(exc),
                retryable=not is_sec,
                is_plain_text_tool=True,
            )
        except Exception as exc:
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            return ExecuteResult(
                ok=False,
                output="",
                latency_ms=latency_ms,
                error_message=translate_exception(exc),
                retryable=True,
                is_plain_text_tool=True,
            )
