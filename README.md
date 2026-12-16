# feishu-send-file

面向 **Google Antigravity** 与 **Codex** 的飞书双向助手（Windows + Python 3.11+）：

- **发送文本与本地文件**：把任务进度、操作提醒、报告/附件（单文件 ≤ 30 MB）直接发到自己的飞书账号；
- **双独立机器人 + 自动分流**：为 Antigravity 与 Codex 分别注册独立的飞书 `PersonalAgent` 机器人（`.env.antigravity` / `.env.codex`），支持 `--profile` 显式指定，也支持省略 `--profile` 时根据运行时环境变量与 Win32 父进程链自动路由；
- **飞书手机端一键注册**：内置 `register_bot.py`，调用飞书官方设备注册接口，手机点一下确认即可生成独立机器人并原子写入 `.env.<profile>`；
- **按需长连接双向回复**：内置 `wait_reply.py`，通过飞书 WebSocket 长连接原地等待本人在手机端回复指令（支持连续多轮沟通、多会话「引用回复」精确路由、自动适配 Windows 系统代理、无等待者后自动关闭不留常驻进程）。

## 快速安装（Windows）

```powershell
git clone https://github.com/candy703/feishu-send-file.git
Set-Location .\feishu-send-file
python install.py
```

`install.py` 会将脚本和独立虚拟环境安装到 `%LOCALAPPDATA%\AIFileAssistant`（可用 `--app-dir` 自定义，升级时加 `--force`；绝不覆盖已有的 `.env` / `.env.*`），并分别生成两份独立 Skill：
- Antigravity 全局 Skill：`%USERPROFILE%\.gemini\config\skills\feishu-send-file\SKILL.md`（固定 `--profile antigravity`）
- Codex 全局 Skill：`%USERPROFILE%\.codex\skills\feishu-send-file\SKILL.md`（固定 `--profile codex`）

## 一键注册独立机器人

无需手动去飞书开放平台填表，直接运行 `register_bot.py`，用手机飞书点击确认链接即可：

```powershell
$dir = Join-Path $env:LOCALAPPDATA 'AIFileAssistant'
$py = Join-Path $dir '.venv\Scripts\python.exe'

# 注册 Antigravity 专用机器人（写入 .env.antigravity）
& $py -u (Join-Path $dir 'register_bot.py') --profile antigravity --bot-name 'MyPC Antigravity'

# 注册 Codex 专用机器人（写入 .env.codex）
& $py -u (Join-Path $dir 'register_bot.py') --profile codex --bot-name 'MyPC Codex'
```

也可以手动参考 [.env.example](.env.example) 填写三个变量：`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_OPEN_ID`。

## 常用命令

```powershell
$dir = Join-Path $env:LOCALAPPDATA 'AIFileAssistant'
$py = Join-Path $dir '.venv\Scripts\python.exe'

# 检查配置与在线验证 OAuth 凭证
& $py (Join-Path $dir 'send_file.py') --profile antigravity check
& $py (Join-Path $dir 'send_file.py') --profile antigravity check --online

# 发送测试消息、纯文本或文件（可批量 + 附带说明）
& $py (Join-Path $dir 'send_file.py') --profile antigravity test
& $py (Join-Path $dir 'send_file.py') --profile antigravity text '任务已完成'
& $py (Join-Path $dir 'send_file.py') --profile antigravity send 'D:\报告\a.pdf' --message '最终版报告'

# 发送提问并通过按需长连接等待本人在手机回复（支持连续多轮）
& $py -u (Join-Path $dir 'wait_reply.py') --profile antigravity ask '遇到需要确认的问题，请回复下一步指令' --timeout 3600
```

## Profile 路由规则

- 显式传入 `--profile <name>`（子命令前后均可，仅允许 1–40 位 `[A-Za-z0-9_-]`）：读取 `.env.<name>`；传入 `--profile default`（不区分大小写）强制读取 `.env`。
- 未传 `--profile` 时：优先根据会话级运行时环境变量（`ANTIGRAVITY_*` / Codex 会话变量，不含全局 `CODEX_HOME`）识别；冲突或缺失时通过 Windows 原生 `CreateToolhelp32Snapshot` 沿父进程链识别 `Antigravity.exe` / `codex.exe`；若对应 `.env.<profile>` 不存在或在普通终端运行，则回退读取 `.env`。

## 安全与可靠性约定

- 项目目录下的 `.env` 及全部 `.env.*`（含符号链接/硬链接指向）均被禁止作为附件上传，且任何命令、日志均不打印密钥与 Token。
- `wait_reply.py` 仅接收本人 `p2p` 单聊消息（严格校验 `sender_id.open_id == FEISHU_OPEN_ID`），自动去重，并在收到回复时自动给该条消息贴上 `SaluteFace`（[致敬]）表情作为已读回执（可用 `--ack-emoji` 自定义或 `--no-ack` 关闭，不刷屏、0 模型消耗）；多会话同时等待时支持手机长按「引用回复」按 `parent_id` 精确路由；无等待者后自动关闭长连接并退出。
- 退出码：`0` 成功，`1` 配置/运行/发送失败，`2` 参数错误，`124` 等待回复超时。日志写入 `logs/send_file.log` 与 `logs/wait_reply.log`。
