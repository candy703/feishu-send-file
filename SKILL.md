---
name: feishu-send-file
description: 通过飞书机器人给本人发送纯文字消息、操作提醒、进度通知、任务结果或本地文件及说明，并支持通过按需 WebSocket 长连接在原会话内连续接收本人飞书回复指令。用户说「飞书通知我」「需要我操作时发飞书」「把文件发到我的飞书」「通过飞书和我沟通/等我回复」、要求测试检查配置，或挂起后台任务等待用户手动操作（如浏览器登录、OAuth 授权、扫码确认）且客户端可能无完成提示时使用。
---

# 通过飞书发送文字通知、文件与双向指令交互

调用已安装的 `AIFileAssistant` 共用脚本和虚拟环境（Windows 默认安装目录为 `%LOCALAPPDATA%\AIFileAssistant`，实际路径由 `install.py` 写入或按本机部署路径调整）。用户给出相对路径时，先按当前工作区解析。PowerShell 中用单引号包住文件路径和消息文本，保留其中的 `$`；若文本包含单引号，写成两个单引号 `''`。

```powershell
$feishuDir = Join-Path $env:LOCALAPPDATA 'AIFileAssistant'
$feishuPython = Join-Path $feishuDir '.venv\Scripts\python.exe'
$feishuScript = Join-Path $feishuDir 'send_file.py'
$feishuWaitScript = Join-Path $feishuDir 'wait_reply.py'
$feishuProfile = 'antigravity' # Antigravity 用 antigravity，Codex 用 codex

& $feishuPython $feishuScript --profile $feishuProfile send 'D:\报告\a.pdf' 'D:\报告\b.docx'
& $feishuPython $feishuScript --profile $feishuProfile send 'D:\报告\a.pdf' --message '这是最终版报告'
& $feishuPython $feishuScript --profile $feishuProfile text '报告已处理完成'
& $feishuPython $feishuScript --profile $feishuProfile test
& $feishuPython $feishuScript --profile $feishuProfile check --online
# 提问或汇报并通过按需长连接等待本人在手机飞书回复（后台等待 0 模型消耗，原会话自动唤醒继续）
& $feishuPython -u $feishuWaitScript --profile $feishuProfile ask '遇到需要确认的问题：xxx，请回复下一步指令' --timeout 3600
```

## 单向发送与文件传输
- 纯文字通知使用 `text`，无需附件。使用独立机器人身份时，正文无需额外添加发送人前缀。需要本人操作的提醒应写清当前任务、操作步骤和完成后如何反馈。
- **后台等待人工操作时主动发飞书提醒**：当挂起后台任务等待用户手动操作（如浏览器登录、OAuth 授权、扫码确认等）且客户端可能保持「运行中」而无完成提示时，应主动调用 `send_file.py text` 给本人发一条飞书提醒（写清操作链接、授权码或步骤）。
- 连接检查用 `check --online`，发送测试消息用 `test`。
- 单文件必须可读取、非空且不超过 30 MB。PDF/Word/Excel/PPT/MP4 按对应类型上传，其他扩展名按 `stream` 处理。
- `--message` 在批次结束后发送一条独立说明，至少一个文件发出时才会发送。
- 根据逐项结果汇报成功和失败。发送超时或网络中断时，先核对飞书收件情况再决定是否重发。

## 连续飞书双向沟通（原会话自动唤醒）
- 当用户要求「遇到问题发飞书等我回复」或「接下来通过飞书沟通」时，使用 `wait_reply.py -u --profile <profile> ask '<内容>' --timeout 3600` 在后台运行并等待回复（等待期间不消耗模型额度，收到回复后在原会话继续）。
- 收到本人回复后：
  - 若用户追问细节或要求补充说明，整理更详细内容（长日志或大段内容可先用 `send_file.py send` 发附件），再调用 `wait_reply.py ask` 继续等待确认。
  - 若用户在飞书中明确表示「不用飞书了」「暂停飞书交流」「结束飞书」，立即停止调用 `wait_reply.py`，可选用 `send_file.py text` 回一条简短暂停确认，然后回到桌面会话继续。
- 仅接收本人 `p2p` 单聊消息（校验 `open_id`），收到回复后脚本会自动给该条回复贴上 `SaluteFace`（[致敬]）表情作为已读回执（不刷屏、0 模型消耗；可用 `--no-ack` 关闭）；单会话等待时手机直接回复即可，多会话同时等待时支持手机长按「引用回复」精确路由。等待超时退出码为 `124`。

## 安全约定
- 凭证文件 `.env` 与 `.env.*` 仅由脚本内部读取。严禁把 `.env` 或任何 `.env.*` 文件当作附件上传，也严禁读取或输出其中的值。遇到配置或依赖问题时，参考项目根目录 `README.md`。
