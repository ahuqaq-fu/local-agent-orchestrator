# 流水线协同 (Local Agent Orchestrator)

面向 Windows 用户的纯本地多 Agent 可视化编排桌面软件，内置原生无黑框桌面窗口与离线 Bento Grid 积木工作台。

## 核心特点

- **纯本地运行**：仅监听本机 `127.0.0.1:12450`，零外部中转服务器，前端 100% 离线可用（无任何外部 CDN）。
- **三种正规接入方式**：
  - **云端模型 API（BYOK）**：内置 DeepSeek、豆包、通义千问、Google Gemini、OpenAI、OpenRouter、Ollama 与自定义兼容接口；API Key 加密存入 Windows 系统凭据库，绝不明文写入数据库。
  - **本机服务扫描**：并发探测 `127.0.0.1` 常见本地端口（Ollama、ComfyUI、LM Studio 等），一键接入。
  - **本地软件 / 脚本**：支持接入本地 `.exe` / `.py` / `.bat` / `.cmd` 与 CLI 工具，支持含中文与空格路径。
- **积木排班与自动接力**：
  - 拖拽步骤调整顺序，将工具卡片拖入步骤槽位时实时校验能力标签。
  - 按步骤动态注入 `/skill` 岗位指南（`skills_builtin/`），支持遇到限流或超时自动冷却并切换备用工具顶班。
  - 运行期间自动锁定画布防误触，支持一键「紧急停止」立刻终止整个子进程树。
- **手机扫码遥控（iPhone / 安卓通用）**：基于 `ntfy` 收发双频道隔离，支持手机自带相机扫码查看进度，并远程点击「放行下一步」或「立即停止」。

## 使用前需要准备

1. **Windows 10 / 11（64 位）**（安装包免 Python 环境，直接安装即可运行）。
2. **至少 1 个执行工具**（三选一，可混搭）：
   - 任意主流云端大模型 API Key（如 DeepSeek、通义千问、Gemini、OpenAI 等）；
   - 本机运行的 Ollama / LM Studio / ComfyUI 等本地服务（免费离线）；
   - 本机已有的脚本或命令行工具。
3. **可选**：一部联网手机（用于接收进度通知与远程放行/紧急停止）。

## 下载与安装

前往本仓库 **Releases** 页面下载最新 Windows 安装包（如 `LocalAgentOrchestrator-Setup-v4.1.0.exe`），双击安装即可使用（历史版本均在 Releases 中保留）。

用户数据默认保存在 `%LOCALAPPDATA%\LocalAgentOrchestrator\data\`，覆盖升级不会丢失已有配置和记录。

## 源码运行与打包

```powershell
# 安装依赖
pip install -r requirements.txt

# 启动原生桌面窗口（或加 --headless 仅启动本地引擎）
python run.py

# 运行全量回归测试（第 1~4 步共 20 项）
python tests/test_step1.py
python tests/test_step2.py
python tests/test_step3.py
python tests/test_step4.py

# 打包为 Windows 免环境独立目录（--onedir --noconsole）
python build/build_windows.py
```

随后可使用 Inno Setup 编译 `build/installer.iss` 生成 `dist/installer/LocalAgentOrchestrator-Setup-v4.0.0.exe`。
