# mobirail 检查包（供他人/AI 诊断软件问题）

用途：让别人在**自己的电脑**上运行一个只读脚本，生成脱敏诊断数据；把数据交给 AI，由 AI 按提示词定位软件问题。

包内文件：

- `collect_diagnostics.py`：**诊断采集器**（主入口），自动发现安装目录、生成脱敏 JSON + Markdown 摘要。
- `check_mobirail.py`：完整性核对器，核对安装版与源码哈希、6 项特性源码证据、健康接口；采集器会复用它的证据检查逻辑。
- `check_config.json`：安装目录、文件清单、特性证据与健康地址配置。
- `AI_ANALYSIS_PROMPT.md`：给 AI 的诊断提示词与常见现象对照表。
- `README.md`：本说明。

仅使用 Python 标准库，无需安装依赖；适用于 Python 3.9+。

## 被检查者怎么用

```powershell
# 1. 在 mobirail 所在电脑上运行（默认自动发现安装目录与数据目录）
python collect_diagnostics.py

# 2. 如需显式指定目录
python collect_diagnostics.py `
  --install-dir "E:\mobirail" `
  --data-dir "$env:LOCALAPPDATA\LocalAgentOrchestrator\data" `
  --repo-dir "E:\AntigravityWork\local-agent-orchestrator" `
  --out-dir "C:\Users\hu\Desktop\mobirail-diag"
```

输出两个文件：

- `mobirail-diagnostics.json`：结构化数据
- `mobirail-diagnostics.md`：人类可读摘要

把这两个文件 + `AI_ANALYSIS_PROMPT.md` 发给 AI 即可。**不要**发送 `pipeline.db`、`.dsh_security.json`、`.vault_fallback.json` 或原始日志。

## AI 怎么用

打开 `AI_ANALYSIS_PROMPT.md`，复制其中的提示词，连同上面两个诊断文件一起提交给 AI。

## 隐私与安全

采集器只读文件与本机健康接口，不修改文件、不停止进程。以下信息**不会**出现在输出中：

- PIN 值、令牌、API Key、密码（疑似敏感键值统一掩码为 `<redacted>` / `<redacted-token>`）
- 任务正文、历史提问内容
- 配置值（只列 `user_settings` 的键名与「PIN 是否已设置」这一状态）

## 开发者自检

```powershell
python check_mobirail.py --install-dir "E:\mobirail" --repo-dir "E:\AntigravityWork\local-agent-orchestrator"
python collect_diagnostics.py --repo-dir "E:\AntigravityWork\local-agent-orchestrator" --out-dir "C:\temp\mobirail-check"
```

两个脚本退出码 `0` 表示全部通过，`1` 表示存在未通过项。
