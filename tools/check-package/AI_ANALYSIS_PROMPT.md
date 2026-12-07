# 给 AI 的诊断提示词（ mobirail ）

把 `mobirail-diagnostics.json`、`mobirail-diagnostics.md` 和本文件一起发给 AI，然后复制下面的提示词：

```text
你是 Windows 桌面软件诊断专家。我用 mobirail 诊断采集器生成了脱敏数据（JSON 与 Markdown 摘要）。请严格依据数据本身分析软件问题，不要臆测被掩码的内容。

分析步骤：
1. 基本健康：install.exe_exists、process.found、health.ok 与 health.payload.version 是否为 1.0.0；health.elapsed_ms 是否异常偏高。
2. 安装完整性：install.key_file_hashes 与源码仓库对应文件哈希是否一致（如数据中包含 source_evidence，则结合它判断）；出现 MISSING 说明安装缺文件。
3. 按 6 项核心特性逐条排查，并给出「正常 / 可疑 / 异常」结论：
   ① 托盘挂活：关闭窗口是否隐藏而非退出，进程是否仍存在；
   ② 任务栏固定：shortcuts 中是否存在指向 mobirail.exe 的 lnk，源码证据中 AppUserModelID 是否通过；
   ③ 历史档案：settings.data_dir 存在、pipeline.db 存在、文件哈希齐全；
   ④ 动态 PIN：settings.remote_pin_configured 仅为状态，不要推断 PIN 值；源码证据中 PIN 相关检查是否通过；
   ⑤ 手机 ntfy：health 正常、PIN 已设置、源码证据中 3 按钮/超时跳过/指令路由是否通过，错误日志是否出现 ntfy 相关失败；
   ⑥ 离线前端与无黑框 CLI：哈希齐全、源码证据中 Ctrl+Shift+D、--noconsole、CREATE_NO_WINDOW 是否通过。
4. 从 error_log_excerpt 提取错误模式：按出现频率与严重度排序，区分「已知无害告警」与「可能导致功能失效的错误」。
5. 输出格式：
   - 一句话总结；
   - 问题清单表格：严重度（高/中/低）｜现象｜证据字段与值｜可能根因｜建议验证步骤｜修复建议；
   - 若所有检查通过，明确写「未发现可定位的问题」，并说明数据局限（例如未提供源码则跳过源码证据）。

硬性限制：
- 不得要求用户提供 PIN、令牌、API Key、密码；遇到 <redacted> / <redacted-token> 不要推断原文。
- 不得把采集器未覆盖的项目说成已验证；只基于 JSON/Markdown 中实际存在的字段。
- 修复建议要区分「用户可自行操作」与「需要开发者改代码」。
```

## 常见现象对应检查点

| 用户现象 | 优先看的数据字段 |
|----------|------------------|
| 打不开窗口 / 一直转圈 | `process.found`、`health.ok`、`health.elapsed_ms`、`error_log_excerpt` |
| 关闭窗口后程序彻底退出 | `process.found`、`source_evidence["1"]` |
| 任务栏图标分裂 / 无法固定 | `shortcuts`、`source_evidence["2"]` |
| 历史提问或成果丢失 | `settings.data_dir`、`settings.exists`、`install.key_file_hashes` |
| 手机遥控无响应 | `health.ok`、`settings.remote_pin_configured`、`source_evidence["5"]`、`error_log_excerpt` |
| 弹出 cmd 黑框 | `source_evidence["6"]` |

## 给被检查者的提示

运行采集器后，只需把生成的 `mobirail-diagnostics.json` 和 `mobirail-diagnostics.md` 发给对方，不需要发送 `pipeline.db`、`.dsh_security.json` 或任何日志文件原件。
