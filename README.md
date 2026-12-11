# mobirail

面向 Windows 的多智能体（Agent）流水线工作台。配置岗位和执行工具，提交任务后查看执行进度、审批卡点与最终成果。

**[下载当前正式版 v1.0.1](https://github.com/ahuqaq-fu/local-agent-orchestrator/releases/tag/v1.0.1)** · [试用 v1.0.2 预览版](https://github.com/ahuqaq-fu/local-agent-orchestrator/releases/tag/v1.0.2) · [反馈问题](https://github.com/ahuqaq-fu/local-agent-orchestrator/issues)

以下功能说明适用于 v1.0.2 Windows 桌面预览版。下一次正式发布将安排在手机端交付之后。

## 快速开始

1. 下载并运行安装程序，从桌面或开始菜单打开 mobirail。
2. 进入「开发者看板」，点击「接入新工具」，扫描本机模型或手动连接已有工具。按所选工具的要求完成登录或配置凭据。
3. 在工作台配置岗位和执行工具。需要并行协作时，展开岗位的「并行分工」，为每项职责指定工具。
4. 返回「流水线视图」发布任务、查看进度和审批，并在任务完成后复制或导出成果。

## 界面与执行

| 区域 | 主要用途 |
| --- | --- |
| 流水线视图 | 派活、审批、查看成果、搜索历史任务 |
| 开发者看板 | 工具矩阵、岗位编排、并行分工、运行诊断及远程网关 |
| 额度来源 | 点击顶部接入数量，查看当前工具配置对应的额度来源 |

任务和设置默认保存在 `%LOCALAPPDATA%\LocalAgentOrchestrator\data\`。升级前请等待任务结束，退出系统托盘中的 mobirail，然后运行新版安装包。应用在本机运行。云端模型、网页工具和远程通知按配置访问网络。

## 从源码运行

需要 Python。网页端适配器需要额外安装 Playwright 浏览器。

```powershell
python -m pip install -r requirements.txt
python run.py
```

## 构建 Windows 安装包

```powershell
python build/build_windows.py
ISCC.exe build/installer.iss
```

第一步生成桌面程序目录，第二步需要安装 Inno Setup。安装包输出到 `dist/installer/`。
