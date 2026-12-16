"""Install Feishu send/reply scripts and dedicated Antigravity & Codex skills on Windows."""

import argparse
import os
import subprocess
import sys
from pathlib import Path
from shutil import copyfile


APP_FILES = ("send_file.py", "register_bot.py", "wait_reply.py", "requirements.txt", ".env.example", "README.md")
SKILL_NAME = "feishu-send-file"


def render_skill_md(app_dir: Path, profile: str, host_label: str) -> str:
    app_dir_ps = str(app_dir).replace("'", "''")
    env_file = f"{app_dir}\\.env.{profile}"
    readme_file = f"{app_dir}\\README.md"
    return f"""---
name: {SKILL_NAME}
description: 通过 AI 文件助手的飞书机器人给本人发送纯文字消息、操作提醒、进度通知、任务结果或本地文件及说明，并支持通过按需长连接在当前会话连续接收本人飞书回复指令。用户说「飞书通知我」「需要我操作时发飞书」「把文件发到我的飞书」「通过飞书和我沟通/等我回复」、要求测试检查配置，或挂起后台任务等待用户手动操作（如浏览器登录、OAuth 授权、扫码确认）且客户端可能无完成提示时使用。
---

# 通过飞书发送文字通知、文件与双向指令交互

从当前工作区用绝对路径调用 `{app_dir}` 中的共用脚本和虚拟环境，并固定使用 `--profile {profile}`（对应 {host_label} 独立机器人）。用户给出相对路径时，先按当前工作区解析。PowerShell 中用单引号包住文件路径和消息文本，保留其中的 `$`。如果值本身包含单引号，把它写成两个单引号 `''`。

```powershell
$feishuPython = '{app_dir_ps}\\.venv\\Scripts\\python.exe'
$feishuScript = '{app_dir_ps}\\send_file.py'
$feishuWaitScript = '{app_dir_ps}\\wait_reply.py'
& $feishuPython $feishuScript --profile {profile} send 'D:\\报告\\a.pdf' 'D:\\报告\\b.docx'
& $feishuPython $feishuScript --profile {profile} send 'D:\\报告\\a.pdf' --message '这是最终版报告'
& $feishuPython $feishuScript --profile {profile} text '报告已处理完成'
& $feishuPython $feishuScript --profile {profile} test
& $feishuPython $feishuScript --profile {profile} check --online
# 提问或汇报并通过按需长连接等待本人在手机飞书回复
& $feishuPython -u $feishuWaitScript --profile {profile} ask '遇到需要确认的问题：xxx，请回复下一步指令' --timeout 3600
```

## 单向发送与文件传输
- 纯文字通知使用 `text`，无需附件。已使用独立机器人身份，正文无需额外添加发送人前缀。需要本人操作的提醒应写清当前任务、操作步骤和完成后如何反馈。
- **后台等待人工操作时主动发飞书提醒**：当挂起后台任务等待用户手动操作（如浏览器登录、OAuth 授权、扫码确认等）且客户端可能保持「运行中」而无完成提示时，应主动调用 `send_file.py --profile {profile} text` 给本人发一条飞书提醒（写清操作链接、授权码或步骤）。
- 用户要求发送时，按明确指定的文件和文本执行。脚本通过飞书 REST API 发往项目中配置的本人账号。连接检查用 `check --online`，用户要求发送测试消息时用 `test`。
- 单文件必须可读取、非空且不超过 30 MB。扩展名不在预设映射中的文件按 `stream` 处理。
- `--message` 在批次结束后发送一条独立说明，至少一个文件发出时才会发送。
- 根据逐项结果汇报成功和失败。发送消息超时或网络中断时，先核对收件情况，再决定是否重发对应文件。

## 连续飞书双向沟通
- 当用户要求「遇到问题发飞书等我回复」或「接下来通过飞书沟通」时，使用 `wait_reply.py -u --profile {profile} ask '<内容>' --timeout 3600` 发送提问并通过按需长连接等待本人单聊回复。
- 收到本人回复后：
  - 若用户追问细节或要求补充说明，整理更详细内容（长日志/大段内容可先用 `send_file.py send` 发附件），再调用 `wait_reply.py ask` 继续等待确认。
  - 若用户在飞书中明确表示「不用飞书了」「暂停飞书交流」「结束飞书」，立即停止调用 `wait_reply.py`，可选用 `send_file.py text` 回一条简短暂停确认，然后回到桌面会话继续。
- 仅接收本人单聊消息（校验 `open_id`），收到回复后脚本会自动给该条回复贴上 `SaluteFace`（[致敬]）表情作为已读回执（不刷屏、0 模型消耗；可用 `--no-ack` 关闭）；单会话等待时手机直接回复即可，多会话同时等待时支持手机长按「引用回复」精确路由。等待超时退出码为 `124`。

## 安全约定
- 由脚本读取 `{env_file}`。不要把 `{app_dir}\\.env` 或任何 `.env.*` 文件当作附件，也不要读取或输出其中的值。遇到配置或依赖问题时，参考 `{readme_file}`。
"""


def install(
    source: Path,
    app_dir: Path,
    skill_targets: list[tuple[Path, str, str]],
    *,
    force: bool = False,
) -> Path:
    app_dir = app_dir.resolve()
    source = source.resolve()
    app_files = [(source / name, app_dir / name) for name in APP_FILES]

    for original, target in app_files:
        if not original.is_file():
            raise FileNotFoundError(f"Missing required file: {original.name}")
        if (
            not force
            and target.exists()
            and original.resolve() != target.resolve()
            and (not target.is_file() or original.read_bytes() != target.read_bytes())
        ):
            raise FileExistsError(f"Existing file differs (pass --force to overwrite): {target}")

    rendered_skills: list[tuple[Path, bytes]] = []
    for skill_path, profile, label in skill_targets:
        content = render_skill_md(app_dir, profile, label).encode("utf-8")
        if (
            not force
            and skill_path.exists()
            and (not skill_path.is_file() or skill_path.read_bytes() != content)
        ):
            raise FileExistsError(f"Existing skill differs (pass --force to overwrite): {skill_path}")
        rendered_skills.append((skill_path, content))

    app_dir.mkdir(parents=True, exist_ok=True)
    for original, target in app_files:
        if original.resolve() != target.resolve():
            copyfile(original, target)

    venv = app_dir / ".venv"
    python = venv / "Scripts" / "python.exe"
    if not python.is_file():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    subprocess.run(
        [str(python), "-m", "pip", "install", "--disable-pip-version-check", "-r", str(app_dir / "requirements.txt")],
        check=True,
    )

    for skill_path, content in rendered_skills:
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        if skill_path.is_symlink():
            skill_path.unlink()
        skill_path.write_bytes(content)

    return python


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Install feishu-send-file and Antigravity/Codex skills on Windows.")
    parser.add_argument(
        "--app-dir",
        type=Path,
        default=None,
        help="Target directory for scripts and .venv (default: %%LOCALAPPDATA%%\\AIFileAssistant).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite differing script and SKILL.md files (never touches .env or .env.*).",
    )
    return parser.parse_args()


def main() -> int:
    if os.name != "nt" or sys.version_info < (3, 11):
        print("Run install.py on Windows with Python 3.11 or newer.", file=sys.stderr)
        return 1

    args = parse_args()
    app_dir = args.app_dir
    if app_dir is None:
        local_appdata = os.environ.get("LOCALAPPDATA")
        if not local_appdata:
            print("Cannot find the Windows LOCALAPPDATA directory.", file=sys.stderr)
            return 1
        app_dir = Path(local_appdata) / "AIFileAssistant"

    source = Path(__file__).resolve().parent
    user_dir = Path.home()
    skill_targets = [
        (user_dir / ".gemini" / "config" / "skills" / SKILL_NAME / "SKILL.md", "antigravity", "Antigravity"),
        (user_dir / ".codex" / "skills" / SKILL_NAME / "SKILL.md", "codex", "Codex"),
    ]
    try:
        python = install(source, app_dir, skill_targets, force=args.force)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Installation stopped: {exc}", file=sys.stderr)
        return 1

    print(f"Installed feishu-send-file in: {app_dir}")
    for skill_path, profile, _ in skill_targets:
        print(f"Installed skill ({profile}): {skill_path}")
    print("\nNext steps (register dedicated bots on mobile Feishu):")
    print(f"  & '{python}' -u '{app_dir / 'register_bot.py'}' --profile antigravity --bot-name 'MyPC Antigravity'")
    print(f"  & '{python}' -u '{app_dir / 'register_bot.py'}' --profile codex --bot-name 'MyPC Codex'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
