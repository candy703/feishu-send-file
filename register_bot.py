"""Register a Feishu PersonalAgent bot via the official mobile one-click OAuth flow."""

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from send_file import DEFAULT_PROFILE_ALIAS, FeishuError, ROOT, env_filename, is_default_profile, validate_profile_name


REGISTRATION_URL = "https://accounts.feishu.cn/oauth/v1/app/registration"
ALLOWED_VERIFY_HOSTS = frozenset({"open.feishu.cn", "accounts.feishu.cn"})
DEFAULT_POLL_INTERVAL = 5
MAX_POLL_INTERVAL = 30
DEFAULT_EXPIRE_SECONDS = 300
MAX_TRANSIENT_ERRORS = 5


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def validate_verification_url(uri: Any) -> str:
    if not isinstance(uri, str) or not uri.strip():
        raise FeishuError("飞书未返回有效的确认链接")
    cleaned = uri.strip()
    parsed = urlparse(cleaned)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in ALLOWED_VERIFY_HOSTS
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise FeishuError("飞书返回的确认链接域名不在允许范围内，已中止注册")
    return cleaned


def post_registration(session: requests.Session, data: dict[str, str], action_label: str) -> tuple[int, dict[str, Any]]:
    try:
        response = session.post(
            REGISTRATION_URL,
            data=data,
            timeout=(10, 30),
            allow_redirects=False,
        )
    except requests.Timeout:
        raise FeishuError(f"{action_label}超时，请检查网络连接") from None
    except requests.RequestException:
        raise FeishuError(f"{action_label}时发生网络请求错误，请检查网络连接") from None

    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return response.status_code, payload


def registration_init(session: requests.Session) -> None:
    status, payload = post_registration(session, {"action": "init"}, "初始化注册")
    if not 200 <= status < 300:
        raise FeishuError(f"初始化注册失败（HTTP {status}）")
    methods = payload.get("supported_auth_methods")
    if not isinstance(methods, list) or "client_secret" not in methods:
        raise FeishuError("飞书注册接口未声明支持 client_secret 认证方式")


def registration_begin(session: requests.Session) -> tuple[str, str, int, int]:
    status, payload = post_registration(
        session,
        {
            "action": "begin",
            "archetype": "PersonalAgent",
            "auth_method": "client_secret",
            "request_user_info": "open_id tenant_brand",
        },
        "发起注册",
    )
    if not 200 <= status < 300:
        err = payload.get("error")
        detail = f"HTTP {status}" + (f"，{err}" if isinstance(err, str) and err else "")
        raise FeishuError(f"发起注册失败（{detail}）")

    device_code = payload.get("device_code")
    if not isinstance(device_code, str) or not device_code.strip():
        raise FeishuError("飞书未返回有效的 device_code")

    verify_url = validate_verification_url(payload.get("verification_uri_complete"))

    raw_interval = payload.get("interval")
    interval = raw_interval if type(raw_interval) is int and raw_interval >= 1 else DEFAULT_POLL_INTERVAL

    raw_expire = payload.get("expire_in")
    if type(raw_expire) is not int or raw_expire <= 0:
        raw_expire = payload.get("expires_in")
    expire_seconds = raw_expire if type(raw_expire) is int and raw_expire > 0 else DEFAULT_EXPIRE_SECONDS

    return device_code.strip(), verify_url, interval, expire_seconds


def build_notify_command(message: str, notify_profile: str | None) -> list[str] | None:
    send_script = ROOT / "send_file.py"
    if not send_script.is_file():
        return None

    cmd = [sys.executable, str(send_script)]
    if notify_profile is not None:
        env_file = ROOT / env_filename(notify_profile)
        if not env_file.is_file():
            return None
        cmd.extend(["--profile", notify_profile])
    elif (ROOT / ".env").is_file():
        cmd.extend(["--profile", DEFAULT_PROFILE_ALIAS])
    cmd.extend(["text", message])
    return cmd


def notify_via_feishu(message: str, notify_profile: str | None) -> bool:
    cmd = build_notify_command(message, notify_profile)
    if cmd is None:
        return False

    try:
        result = subprocess.run(
            cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def build_notification_message(
    profile: str,
    bot_name: str | None,
    verify_url: str,
    expire_seconds: int,
) -> str:
    minutes = max(1, (expire_seconds + 59) // 60)
    lines = [f"正在为本机注册飞书机器人配置：{profile}（将写入 {env_filename(profile)}）"]
    if bot_name:
        lines.append(f"建议机器人名称：{bot_name}")
    lines.append(f"请在约 {minutes} 分钟内用手机飞书点击下方链接确认创建：")
    lines.append(verify_url)
    return "\n".join(lines)


def _clean_credential(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise FeishuError(f"飞书响应缺少有效的 {label}")
    cleaned = value.strip()
    if not cleaned or "\n" in cleaned or "\r" in cleaned:
        raise FeishuError(f"飞书响应中的 {label} 格式无效")
    return cleaned


def extract_credentials(payload: dict[str, Any]) -> tuple[str, str, str] | None:
    client_id = payload.get("client_id")
    client_secret = payload.get("client_secret")
    if not client_id and not client_secret:
        return None
    if not client_id or not client_secret:
        raise FeishuError("飞书响应仅包含部分应用凭证，已中止写入")

    user_info = payload.get("user_info")
    raw_open_id = user_info.get("open_id") if isinstance(user_info, dict) else None
    if not raw_open_id:
        raw_open_id = payload.get("open_id")

    return (
        _clean_credential(client_id, "client_id"),
        _clean_credential(client_secret, "client_secret"),
        _clean_credential(raw_open_id, "user_info.open_id"),
    )


def poll_for_credentials(
    session: requests.Session,
    device_code: str,
    interval: int,
    expire_seconds: int,
) -> tuple[str, str, str]:
    deadline = time.monotonic() + expire_seconds
    current_interval = max(1, interval)
    transient_errors = 0

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FeishuError("等待确认超时，注册链接已过期，请重新发起注册")
        time.sleep(min(current_interval, remaining))

        try:
            status, payload = post_registration(
                session,
                {"action": "poll", "device_code": device_code},
                "轮询注册状态",
            )
        except FeishuError:
            transient_errors += 1
            if transient_errors >= MAX_TRANSIENT_ERRORS:
                raise
            current_interval = min(MAX_POLL_INTERVAL, current_interval + 2)
            continue

        transient_errors = 0
        creds = extract_credentials(payload)
        if creds is not None:
            return creds

        error = payload.get("error")
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            server_interval = payload.get("interval")
            if type(server_interval) is int and server_interval > current_interval:
                current_interval = min(MAX_POLL_INTERVAL, server_interval)
            else:
                current_interval = min(MAX_POLL_INTERVAL, current_interval + 5)
            continue
        if error == "expired_token":
            raise FeishuError("注册链接已过期，请重新发起注册")
        if error == "access_denied":
            raise FeishuError("注册已在手机端取消或被拒绝")
        if status >= 500:
            transient_errors += 1
            if transient_errors >= MAX_TRANSIENT_ERRORS:
                raise FeishuError(f"轮询注册状态失败（HTTP {status}）")
            current_interval = min(MAX_POLL_INTERVAL, current_interval + 2)
            continue

        detail = f"HTTP {status}" + (f"，{error}" if isinstance(error, str) and error else "")
        raise FeishuError(f"轮询注册状态返回异常（{detail}）")


def atomic_write_env(target_path: Path, app_id: str, app_secret: str, open_id: str) -> None:
    content = (
        f"FEISHU_APP_ID={app_id}\n"
        f"FEISHU_APP_SECRET={app_secret}\n"
        f"FEISHU_OPEN_ID={open_id}\n"
    )
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target_path.parent,
            prefix=f".tmp.{target_path.name}.",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
        tmp_path = None
    except OSError:
        raise FeishuError(f"原子写入 {target_path.name} 失败，请检查目录权限") from None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _argparse_profile(value: str) -> str:
    try:
        return validate_profile_name(value)
    except FeishuError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="通过飞书官方手机端一键注册新机器人并写入 .env.<profile>")
    parser.add_argument(
        "--profile",
        required=True,
        type=_argparse_profile,
        metavar="NAME",
        help="目标配置名（1-40 位字母、数字、下划线或短横线，写入 .env.<NAME>）",
    )
    parser.add_argument(
        "--bot-name",
        default=None,
        help="在发给用户的确认提醒中附带的建议机器人名称",
    )
    parser.add_argument(
        "--notify-profile",
        type=_argparse_profile,
        default=None,
        metavar="NAME",
        help="用于发送确认链接的现有机器人 profile（默认使用根目录 .env）",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="不通过现有机器人发飞书，直接在终端输出确认链接",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="若目标 .env.<profile> 已存在，允许覆盖",
    )
    return parser.parse_args()


def main() -> int:
    configure_stdio()
    args = parse_args()
    if is_default_profile(args.profile):
        print(f"错误：profile 名称 {DEFAULT_PROFILE_ALIAS!r} 为保留名（不区分大小写），请使用其他名称", file=sys.stderr, flush=True)
        return 1
    filename = env_filename(args.profile)
    target_path = ROOT / filename

    try:
        if target_path.exists() and not args.overwrite:
            raise FeishuError(f"{filename} 已存在；如需覆盖请传入 --overwrite")

        with requests.Session() as session:
            registration_init(session)
            device_code, verify_url, interval, expire_seconds = registration_begin(session)
            message = build_notification_message(args.profile, args.bot_name, verify_url, expire_seconds)

            sent = False
            if not args.no_notify:
                sent = notify_via_feishu(message, args.notify_profile)

            if sent:
                name_hint = f"（建议命名：{args.bot_name}）" if args.bot_name else ""
                print(
                    f"已通过现有飞书机器人发送确认链接{name_hint}，请在手机飞书中点击确认，正在等待授权结果...",
                    flush=True,
                )
            else:
                print("当前未通过旧机器人发送通知，请在手机飞书中打开以下确认链接完成注册：", flush=True)
                if args.bot_name:
                    print(f"建议机器人名称：{args.bot_name}", flush=True)
                print(verify_url, flush=True)
                print("正在等待授权结果...", flush=True)

            app_id, app_secret, open_id = poll_for_credentials(
                session, device_code, interval, expire_seconds
            )
            atomic_write_env(target_path, app_id, app_secret, open_id)

        print(f"注册成功，凭证已原子写入 {filename}（未在输出中显示任何密钥）。", flush=True)
        return 0
    except KeyboardInterrupt:
        print("已取消注册。", file=sys.stderr, flush=True)
        return 130
    except FeishuError as exc:
        print(f"错误：{exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
