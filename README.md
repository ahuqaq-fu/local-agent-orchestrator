# mobirail（原流水线协同）

面向 Windows 用户的纯本地多 Agent 可视化编排桌面软件，内置原生无黑框桌面窗口、系统托盘后台挂活与 100% 离线 Bento Grid 工作台。

---

## ⬇️ 直接下载正式第一版（v1.0.0 · Windows 64 位）

- **正式第一版 Release 页面（含安装版 `.exe` 与绿色便携版 `.zip`）**：
  https://github.com/ahuqaq-fu/local-agent-orchestrator/releases/tag/v1.0.0
- **标准安装版直链（推荐，双击安装）**：
  https://github.com/ahuqaq-fu/local-agent-orchestrator/releases/download/v1.0.0/mobirail-Setup-v1.0.0.exe
- **绿色免安装便携版直链（解压即用）**：
  https://github.com/ahuqaq-fu/local-agent-orchestrator/releases/download/v1.0.0/mobirail-v1.0.0-win64-portable.zip
- **历史研发归档（1.0.0 之前演进汇总）**：
  https://github.com/ahuqaq-fu/local-agent-orchestrator/releases/tag/v0.9.0-beta

> **数据保护**：所有历史问题、成果档案与用户配置默认保存在 `%LOCALAPPDATA%\LocalAgentOrchestrator\data\`，覆盖升级不会丢失数据。

---

## 核心特性

1. **后台托盘挂活 & 点击关闭不彻底退出**：点击右上角 `×` 自动隐藏至右下角系统托盘保持引擎与手机遥控在线；单击/双击托盘或任务栏固定图标秒速唤回；右键托盘可「彻底退出程序」。
2. **稳定固定任务栏**：配置专属 Windows `AppUserModelID (MobiRail.Desktop.App)`，右键任务栏图标固定后窗口合一不分裂。
3. **主界面「保留的历史问题与成果」专属档案区**：永久保存所有历史提问，支持关键词搜索、点击回看完整成果、一键再次提问、一键导出 `.md` 文档与单条删除。
4. **独立全局协调员（可自由切换）+ 4 大标准业务岗位**：需求分析员 → 工作实干家 → 文案编辑员 → 审查员，协调员权限代码级锁定。
5. **零硬编码动态 PIN 安全体系**：首次未设 PIN 自动安全锁定；前端自主设定/修改个人 PIN（弱口令拦截 + 连续 5 次输错锁定 5 分钟），改 PIN 后旧码立刻作废。
6. **手机 `ntfy` 场景化动态 3 按钮弹窗 + 非阻塞自动跳过 + 全量 16 指令路由**：支持按节点配置弹窗询问与超时自动跳过秒数（SQLite 原子并发锁），支持侦察、验收（AI 四段式体检简报 ≤1200 字）、干预及交付（`< 15 MB` 成果压缩包附件直传手机）。
7. **100% 离线桌面体验**：Bento × Neobrutalism × Neumorphism × FLIP 离线前端、双视图切换（`Ctrl + Shift + D`）、Windows 全静默无黑框 CLI 执行与 Playwright 网页端 AI 池。

---

## 源码运行与本地打包

```powershell
# 安装基础依赖
pip install -r requirements.txt

# 如需启用网页端 AI（Playwright 自动化驱动），可选安装：
pip install playwright requests
playwright install chromium

# 启动原生桌面窗口（加 --headless 仅运行本地引擎）
python run.py

# 本地打包 Windows 安装版
python build/build_windows.py
```
