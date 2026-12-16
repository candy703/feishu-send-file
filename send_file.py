"""Upload files and send messages through the Feishu bot REST API."""

import argparse
import ctypes
import json
import logging
import os
import re
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from dotenv import dotenv_values


ROOT = Path(__file__).resolve().parent
TOKEN_URL = "https://accounts.feishu.cn/oauth/v3/token"
IM_URL = "https://open.feishu.cn/open-apis/im/v1"
CONFIG_KEYS = ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_OPEN_ID")
PROFILE_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
DEFAULT_PROFILE_ALIAS = "default"
ANTIGRAVITY_ENV_KEYS = (
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_TRAJECTORY_ID",
    "ANTIGRAVITY_APP_DATA_DIR",
    "ANTIGRAVITY_LS_ADDRESS",
)
CODEX_ENV_KEYS = (
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "CODEX_SANDBOX",
    "CODEX_MANAGED_BY_NPM",
    "CODEX_MANAGED_BY_BUN",
    "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
)
MAX_FILE_SIZE = 30 * 1024 * 1024
FILE_TYPES = {
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "doc",
    ".xls": "xls",
    ".xlsx": "xls",
    ".ppt": "ppt",
    ".pptx": "ppt",
    ".mp4": "mp4",
}
TOKEN_REJECTION_CODES = {99991663, 99991665, 99991677}
ERROR_HINTS = {
    230013: "接收者超出机器人的可用范围，请检查应用的可用范围",
    234001: "文件上传参数无效，请检查文件格式和扩展名",
    234006: "文件超过飞书的大小上限",
    234007: "请检查应用是否已启用机器人能力",
    234010: "飞书拒绝空文件",
    99991672: "请检查应用权限是否已开通并发布",
    99992351: "请检查 FEISHU_OPEN_ID 是否属于当前飞书应用",
}


class FeishuError(Exception):
    """An error whose message is safe for the terminal and log."""


def validate_profile_name(profile: str) -> str:
    if not PROFILE_RE.fullmatch(profile):
        raise FeishuError("profile 名称仅允许 1-40 位字母、数字、下划线和短横线")
    return profile


def is_default_profile(profile: str | None) -> bool:
    return profile is None or profile.lower() == DEFAULT_PROFILE_ALIAS


def env_filename(profile: str | None) -> str:
    if is_default_profile(profile):
        return ".env"
    assert profile is not None
    validate_profile_name(profile)
    return f".env.{profile}"


def _detect_profile_from_windows_ancestors() -> str | None:
    if sys.platform != "win32":
        return None

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_int32),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_snapshot = kernel32.CreateToolhelp32Snapshot
        create_snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        create_snapshot.restype = ctypes.c_void_p

        process_first = kernel32.Process32FirstW
        process_first.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
        process_first.restype = ctypes.c_int

        process_next = kernel32.Process32NextW
        process_next.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
        process_next.restype = ctypes.c_int

        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int

        invalid_handle = ctypes.c_void_p(-1).value
        snapshot = create_snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        if not snapshot or snapshot == invalid_handle:
            return None

        processes: dict[int, tuple[int, str]] = {}
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = process_first(snapshot, ctypes.byref(entry))
            while ok:
                processes[entry.th32ProcessID] = (
                    entry.th32ParentProcessID,
                    entry.szExeFile.lower(),
                )
                ok = process_next(snapshot, ctypes.byref(entry))
        finally:
            close_handle(snapshot)
    except OSError:
        return None

    pid = os.getpid()
    seen: set[int] = set()
    for _ in range(16):
        if pid in seen or pid not in processes:
            break
        seen.add(pid)
        parent_pid, exe_name = processes[pid]
        if exe_name == "antigravity.exe":
            return "antigravity"
        if exe_name == "codex.exe" or exe_name.startswith("codex-"):
            return "codex"
        if not parent_pid or parent_pid == pid:
            break
        pid = parent_pid
    return None


def detect_caller_profile(env: dict[str, str] | None = None) -> str | None:
    environ = os.environ if env is None else env
    has_antigravity = any(environ.get(k) for k in ANTIGRAVITY_ENV_KEYS)
    has_codex = any(environ.get(k) for k in CODEX_ENV_KEYS)

    if has_antigravity and not has_codex:
        return "antigravity"
    if has_codex and not has_antigravity:
        return "codex"
    return _detect_profile_from_windows_ancestors()


def resolve_effective_profile(explicit_profile: str | None) -> str | None:
    if explicit_profile is not None:
        return None if is_default_profile(explicit_profile) else explicit_profile
    detected = detect_caller_profile()
    if detected is not None and (ROOT / f".env.{detected}").is_file():
        return detected
    return None


def is_protected_env_file(path: Path) -> bool:
    root_resolved = ROOT.resolve()
    resolved = path.resolve()
    name = resolved.name.lower()
    if os.path.normcase(str(resolved.parent)) == os.path.normcase(str(root_resolved)):
        if name == ".env" or name.startswith(".env."):
            return True
    try:
        for candidate in root_resolved.iterdir():
            cname = candidate.name.lower()
            if cname == ".env" or cname.startswith(".env."):
                try:
                    if os.path.samefile(resolved, candidate):
                        return True
                except OSError:
                    continue
    except OSError:
        pass
    return False


@dataclass(frozen=True, repr=False)
class Config:
    app_id: str
    app_secret: str
    open_id: str

    @classmethod
    def load(cls, profile: str | None = None) -> "Config":
        filename = env_filename(profile)
        env_path = ROOT / filename
        try:
            with env_path.open(encoding="utf-8-sig") as stream:
                values = dotenv_values(stream=stream, interpolate=False)
        except FileNotFoundError:
            raise FeishuError(f"项目目录缺少 {filename}") from None
        except (OSError, UnicodeError):
            raise FeishuError(f"无法读取项目目录的 {filename}，请检查权限和 UTF-8 编码") from None

        credentials = {key: (values.get(key) or "").strip() for key in CONFIG_KEYS}
        missing = [key for key, value in credentials.items() if not value]
        if missing:
            raise FeishuError(f"{filename} 缺少必填配置项 {', '.join(missing)}")
        return cls(*(credentials[key] for key in CONFIG_KEYS))


def response_json(response: requests.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def response_code(payload: dict[str, Any]) -> int | None:
    code = payload.get("code")
    return code if type(code) is int else None


def api_error(action: str, status: int, code: int | None, default_hint: str) -> FeishuError:
    detail = f"HTTP {status}"
    if code is not None:
        detail += f"，飞书错误码 {code}"
    hint = ERROR_HINTS.get(code, default_hint)
    return FeishuError(f"{action}失败（{detail}）。{hint}")


class FeishuClient:
    def __init__(self, config: Config, session: requests.Session) -> None:
        self.config = config
        self.session = session
        self._token: str | None = None
        self._refresh_at = 0.0

    def _post(self, action: str, url: str, **kwargs: Any) -> requests.Response:
        try:
            return self.session.post(url, timeout=(10, 120), allow_redirects=False, **kwargs)
        except requests.Timeout:
            raise FeishuError(f"{action}超时，飞书处理结果未知") from None
        except requests.RequestException:
            raise FeishuError(f"{action}时发生网络请求错误，请检查网络连接") from None

    def access_token(self) -> str:
        started = time.monotonic()
        if self._token is not None and started < self._refresh_at:
            return self._token

        response = self._post(
            "获取 Token",
            TOKEN_URL,
            json={
                "grant_type": "client_credentials",
                "client_id": self.config.app_id,
                "client_secret": self.config.app_secret,
            },
        )
        payload = response_json(response)
        code = response_code(payload)
        if not 200 <= response.status_code < 300 or ("code" in payload and code != 0):
            raise api_error("获取 Token", response.status_code, code, "请检查飞书应用凭证")

        token = payload.get("access_token")
        expires_in = payload.get("expires_in")
        if not isinstance(token, str) or not token.strip():
            raise FeishuError("获取 Token 失败，飞书响应缺少有效的 access_token")
        if type(expires_in) is not int or expires_in <= 0:
            raise FeishuError("获取 Token 失败，飞书响应缺少有效的 expires_in")

        buffer_seconds = min(60, expires_in / 10)
        self._token = token
        self._refresh_at = started + expires_in - buffer_seconds
        return token

    def _im_post(self, action: str, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        for attempt in range(2):
            response = self._post(
                action,
                f"{IM_URL}/{endpoint}",
                headers={"Authorization": f"Bearer {self.access_token()}"},
                **kwargs,
            )
            payload = response_json(response)
            code = response_code(payload)
            rejected = response.status_code == 401 or code in TOKEN_REJECTION_CODES
            if rejected:
                self._token = None
                if attempt == 0:
                    continue
            if 200 <= response.status_code < 300 and code == 0:
                return payload
            hint = "飞书拒绝访问凭证" if rejected else "请按飞书错误码排查"
            if not payload:
                hint = "飞书未返回可识别的 JSON 响应"
            raise api_error(action, response.status_code, code, hint)
        raise AssertionError("unreachable")

    def upload(self, path: Path) -> str:
        content = read_upload_file(path)
        payload = self._im_post(
            "上传文件",
            "files",
            data={"file_type": FILE_TYPES.get(path.suffix.lower(), "stream"), "file_name": path.name},
            files={"file": (path.name, content, "application/octet-stream")},
        )
        data = payload.get("data")
        file_key = data.get("file_key") if isinstance(data, dict) else None
        if not isinstance(file_key, str) or not file_key.strip():
            raise FeishuError("上传失败，飞书响应缺少有效的 data.file_key")
        return file_key

    def send_message(self, msg_type: str, content: dict[str, str]) -> str | None:
        action = "发送文件消息" if msg_type == "file" else "发送文本消息"
        payload = self._im_post(
            action,
            "messages",
            params={"receive_id_type": "open_id"},
            json={
                "receive_id": self.config.open_id,
                "msg_type": msg_type,
                "content": json.dumps(content, ensure_ascii=False),
            },
        )
        data = payload.get("data")
        message_id = data.get("message_id") if isinstance(data, dict) else None
        return message_id.strip() if isinstance(message_id, str) and message_id.strip() else None

    def add_reaction(self, message_id: str, emoji_type: str = "SaluteFace") -> None:
        cleaned_id = message_id.strip()
        if not cleaned_id or "/" in cleaned_id or "\\" in cleaned_id or ".." in cleaned_id:
            raise FeishuError("消息 ID 无效，无法添加表情回应")
        cleaned_emoji = emoji_type.strip()
        if not cleaned_emoji:
            raise FeishuError("表情类型不能为空")
        self._im_post(
            "添加消息表情回应",
            f"messages/{cleaned_id}/reactions",
            json={"reaction_type": {"emoji_type": cleaned_emoji}},
        )


def read_upload_file(path: Path) -> bytes:
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise FeishuError("仅支持常规文件，请检查路径是否为目录或特殊文件")
        if is_protected_env_file(path):
            raise FeishuError("项目的 .env 及 .env.* 含有飞书凭证，不能作为附件上传")
        if info.st_size > MAX_FILE_SIZE:
            raise FeishuError("文件超过 30 MB 上限")
        with path.open("rb") as stream:
            content = stream.read(MAX_FILE_SIZE + 1)
    except FileNotFoundError:
        raise FeishuError("文件不存在") from None
    except OSError:
        raise FeishuError("无法读取文件，请检查路径、权限或文件占用") from None

    if not content:
        raise FeishuError("文件为空")
    if len(content) > MAX_FILE_SIZE:
        raise FeishuError("文件超过 30 MB 上限")
    return content


def open_run_log() -> logging.FileHandler:
    try:
        log_dir = ROOT / "logs"
        log_dir.mkdir(exist_ok=True)
        handler = logging.FileHandler(log_dir / "send_file.log", encoding="utf-8")
    except OSError:
        raise FeishuError("无法写入 logs/send_file.log，请检查目录权限") from None
    handler.setFormatter(logging.Formatter("%(asctime)s %(process)d %(levelname)s %(message)s"))
    return handler


def send_batch(
    client: FeishuClient, paths: list[Path], message: str | None, log: logging.Logger
) -> int:
    succeeded = 0
    for index, path in enumerate(paths, start=1):
        label = f"[{index}/{len(paths)}] {(path.name or str(path))!r}"
        try:
            file_key = client.upload(path)
            client.send_message("file", {"file_key": file_key})
        except FeishuError as exc:
            print(f"{label} 失败。{exc}")
            log.error("文件 %d/%d 失败。%s", index, len(paths), exc)
        else:
            succeeded += 1
            print(f"{label} 已发送")
            log.info("文件 %d/%d 已发送", index, len(paths))

    summary = f"文件汇总：共 {len(paths)} 个，成功 {succeeded} 个，失败 {len(paths) - succeeded} 个"
    print(summary)
    log.info(summary)
    if message is not None:
        if not succeeded:
            log.info("全部文件失败，跳过附带说明")
            print("全部文件失败，已跳过附带说明")
        else:
            try:
                client.send_message("text", {"text": message})
            except FeishuError as exc:
                print(f"附带说明失败。{exc}", file=sys.stderr)
                log.error("附带说明失败。%s", exc)
                return 1
            print("附带说明已发送")
            log.info("附带说明已发送")
    return int(succeeded != len(paths))


def _argparse_profile(value: str) -> str:
    try:
        return validate_profile_name(value)
    except FeishuError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="通过飞书机器人向自己发送文件或文本")
    parser.add_argument(
        "--profile",
        dest="global_profile",
        type=_argparse_profile,
        default=None,
        metavar="NAME",
        help="指定凭证配置名（如 antigravity 对应 .env.antigravity；传入 default 强制读取 .env；不传时自动识别 Antigravity/Codex 并回退到 .env）",
    )
    sub_profile_parent = argparse.ArgumentParser(add_help=False)
    sub_profile_parent.add_argument(
        "--profile",
        dest="sub_profile",
        type=_argparse_profile,
        default=None,
        metavar="NAME",
        help="指定凭证配置名（如 antigravity 对应 .env.antigravity；传入 default 强制读取 .env；不传时自动识别 Antigravity/Codex 并回退到 .env）",
    )

    commands = parser.add_subparsers(dest="command", required=True)
    send = commands.add_parser("send", parents=[sub_profile_parent], help="按顺序发送一个或多个文件")
    send.add_argument("files", type=Path, nargs="+", metavar="FILE")
    send.add_argument("--message", help="文件发送完毕后追加一条说明")
    test = commands.add_parser("test", parents=[sub_profile_parent], help="向配置的接收者发送测试文本")
    test.add_argument("--message", default="AI文件助手测试消息", help="自定义测试文本")
    text = commands.add_parser("text", parents=[sub_profile_parent], help="向配置的接收者发送一条文本")
    text.add_argument("message", metavar="MESSAGE")
    check = commands.add_parser("check", parents=[sub_profile_parent], help="检查 .env 或 .env.<profile> 中的配置项")
    check.add_argument("--online", action="store_true", help="同时向飞书验证应用凭证")

    args = parser.parse_args()
    if args.global_profile and args.sub_profile and args.global_profile != args.sub_profile:
        parser.error("不能在子命令前后同时指定不同的 --profile")
    args.profile = args.sub_profile or args.global_profile

    message = getattr(args, "message", None)
    if message is not None and not message.strip():
        parser.error("消息文本不能为空")
    return args


def main() -> int:
    args = parse_args()
    log = logging.Logger("feishu_send_file")
    handler = None
    try:
        effective_profile = resolve_effective_profile(args.profile)
        filename = env_filename(effective_profile)
        config = Config.load(effective_profile)
        if args.command == "check" and not args.online:
            print(f"配置检查通过，{filename} 中的 3 个必填项已设置")
            return 0

        handler = open_run_log()
        log.addHandler(handler)
        profile_tag = effective_profile or "default"
        with requests.Session() as session:
            client = FeishuClient(config, session)
            if args.command == "check":
                client.access_token()
                print(f"配置检查通过，飞书 OAuth 认证成功（{filename}）")
                log.info("[%s] 飞书 OAuth 认证成功", profile_tag)
            elif args.command == "send":
                return send_batch(client, args.files, args.message, log)
            else:
                client.send_message("text", {"text": args.message})
                print("飞书文本消息已发送")
                log.info("[%s] 飞书文本消息已发送", profile_tag)
    except FeishuError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        if handler is not None:
            log.error("%s", exc)
        return 1
    finally:
        if handler is not None:
            log.removeHandler(handler)
            handler.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
