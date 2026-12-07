# mobirail（原流水线协同）

面向 Windows 用户的纯本地多 Agent 可视化编排桌面软件，内置原生无黑框桌面窗口、系统托盘后台挂活与 100% 离线 Bento Grid 工作台。

---

## ⬇️ 直接下载正式第一版（v1.0.0 · Windows 64 位）

- **正式第一版 Release 页面（含标准安装版 `.exe`）**：
  https://github.com/ahuqaq-fu/local-agent-orchestrator/releases/tag/v1.0.0
- **标准安装版直链（推荐，双击安装）**：
  https://github.com/ahuqaq-fu/local-agent-orchestrator/releases/download/v1.0.0/mobirail-Setup-v1.0.0.exe
- **历史研发归档（1.0.0 之前演进汇总）**：
  https://github.com/ahuqaq-fu/local-agent-orchestrator/releases/tag/v0.9.0-beta

> **数据保护**：所有历史问题、成果档案与用户配置默认保存在 `%LOCALAPPDATA%\LocalAgentOrchestrator\data\`，覆盖升级不会丢失数据。

---

## 核心特性

> 逐条核查报告（源码证据、安装版一致性核对与运行时验证）：[v1.0.0 特性核查报告](docs/v1.0.0-特性核查报告.md)

1. **后台托盘挂活 & 点击关闭不彻底退出**：点击右上角 `×` 自动隐藏至右下角系统托盘持续挂活（保留本地引擎与手机 `ntfy` 远程监听在线）；单击/双击托盘图标或再次点击任务栏固定图标快速唤回；右键托盘菜单或设置弹窗支持「彻底退出程序」。
2. **稳定固定任务栏**：配置专属 Windows `AppUserModelID (MobiRail.Desktop.App)` 与桌面/开始菜单快捷方式，右键固定到任务栏后图标与窗口 100% 合一不分裂。
3. **主界面「保留的历史问题与成果」专属档案区**：永久保存所有历史提问，支持关键词搜索、点击回看完整成果与步骤日志、一键「再次提问」复填、一键导出 `.md` 文档及单条删除。
4. **零硬编码动态 PIN + 防暴力破解**：首次未设 PIN 自动安全锁定；前端自主设定/修改个人 PIN（弱口令拦截 + 连续 5 次输错锁定 5 分钟），改 PIN 后旧码立即作废。
5. **手机 `ntfy` 场景化动态 3 按钮弹窗 + 非阻塞自动跳过 + 全量 16 指令路由**：支持按节点配置弹窗询问与超时自动跳过秒数（SQLite 原子并发锁），支持侦察、验收（AI 四段式体检简报 ≤1200 字）、干预及交付（`< 15 MB` 成果压缩包附件直传手机）。
6. **100% 离线桌面前端 + 全静默无黑框 CLI**：Bento × Neobrutalism × Neumorphism × FLIP 离线前端，双视图切换（`Ctrl + Shift + D`）；全局独立协调员支持下拉/拖拽切换，内置需求分析员 → 工作实干家 → 文案编辑员 → 审查员 4 大标准业务岗位，Windows 全静默无黑框 CLI 执行与 Playwright 网页端 AI 池。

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
