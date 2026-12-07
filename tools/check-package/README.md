# mobirail 环境与运行体检包

用途：一键只读排查 **mobirail** 的服务进程、端口占用、SQLite 数据库完整性、动态 PIN 与 `ntfy` 手机遥控连通性、本地 AI / CLI / Playwright 可用性，并自动导出**全脱敏**诊断报告（JSON + Markdown + 打包 ZIP）。

## 包内文件

- `一键体检.bat`：**双击直接运行**（推荐），自动生成报告并打开 `reports\` 文件夹。
- `collect_diagnostics.py`：核心体检与诊断采集器（仅用 Python 标准库，零外部依赖，支持 Python 3.9+）。
- `check_mobirail.py`：文件哈希与源码特性核对器。
- `check_config.json`：检查项清单与配置。
- `AI_ANALYSIS_PROMPT.md`：附带的 AI 诊断提示词，可连同报告一起发给 AI 定位故障。

## 使用方法

### 方式一：双击一键体检（最简单）
直接双击 **`一键体检.bat`**，等待几秒后：
- 黑框内会直接显示 8 项体检结果（`[PASS]` / `[WARN]` / `[FAIL]`）与修复建议；
- 自动在同目录 `reports\` 下生成 `mobirail-diagnostics.md`、`mobirail-diagnostics.json` 及打包好的 `mobirail-诊断报告-时间戳.zip`，并自动打开该文件夹。

### 方式二：命令行运行（可选参数）
```powershell
# 完整体检并打包脱敏报告 ZIP
python collect_diagnostics.py --out-dir ".\reports" --zip

# 纯离线体检（跳过外网 ntfy 连通性探测）
python collect_diagnostics.py --out-dir ".\reports" --skip-network --zip
```

## 隐私与安全承诺

只读检测，不修改任何数据、不停止运行中的 `mobirail.exe`：
- **绝不导出**个人 PIN、API Key、令牌、密码、完整私密 `ntfy` 频道名、任务正文或历史提问内容；
- 所有疑似敏感键值自动脱敏为 `<redacted>` / `<redacted-token>`。
