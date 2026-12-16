"""Send a Feishu prompt and wait for the user's reply over an on-demand WebSocket relay."""

import argparse
import asyncio
import contextlib
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from send_file import (
    DEFAULT_PROFILE_ALIAS,
    FeishuClient,
    FeishuError,
    ROOT,
    Config,
    env_filename,
    resolve_effective_profile,
    validate_profile_name,
)


DEFAULT_TIMEOUT_SECONDS = 3600
DEFAULT_ACK_EMOJI = "SaluteFace"
BROKER_START_TIMEOUT_SECONDS = 25.0
BROKER_IDLE_GRACE_SECONDS = 3.0
BROKER_INITIAL_GRACE_SECONDS = 30.0
CLOCK_SKEW_TOLERANCE_MS = 5000
MAX_SEEN_EVENTS = 512
TIMEOUT_EXIT_CODE = 124


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def open_reply_log() -> logging.FileHandler:
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    handler = logging.FileHandler(log_dir / "wait_reply.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(process)d %(levelname)s %(message)s"))
    return handler


def broker_state_path(profile_tag: str) -> Path:
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    return log_dir / f"ws_broker_{profile_tag}.json"


def broker_lock_path(profile_tag: str) -> Path:
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    return log_dir / f"ws_broker_{profile_tag}.lock"


def parse_message_text(message_type: str | None, raw_content: str | None) -> str:
    msg_type = (message_type or "unknown").strip() or "unknown"
    if not raw_content:
        return f"[收到空内容消息: {msg_type}]"

    try:
        payload = json.loads(raw_content)
    except ValueError:
        return raw_content.strip()

    if not isinstance(payload, dict):
        return str(payload).strip()

    if msg_type == "text":
        text = payload.get("text")
        if isinstance(text, str):
            return text.strip()

    if msg_type == "post":
        lines: list[str] = []
        title = payload.get("title")
        if isinstance(title, str) and title.strip():
            lines.append(title.strip())
        body = payload.get("content")
        if isinstance(body, list):
            for paragraph in body:
                if not isinstance(paragraph, list):
                    continue
                parts: list[str] = []
                for node in paragraph:
                    if not isinstance(node, dict):
                        continue
                    tag = node.get("tag")
                    if tag in ("text", "a") and isinstance(node.get("text"), str):
                        parts.append(node["text"])
                    elif tag == "at" and isinstance(node.get("user_name"), str):
                        parts.append(f"@{node['user_name']}")
                line = "".join(parts).strip()
                if line:
                    lines.append(line)
        if lines:
            return "\n".join(lines)

    return f"[收到非文本消息: {msg_type}]"


def parse_create_time_ms(raw_value: Any) -> int | None:
    if type(raw_value) is int:
        return raw_value
    if isinstance(raw_value, str) and raw_value.strip().isdigit():
        return int(raw_value.strip())
    return None


@dataclass
class WaiterEntry:
    waiter_id: str
    writer: asyncio.StreamWriter
    prompt_message_id: str | None = None
    since_ms: int = 0
    registered: bool = False


class BrokerHub:
    """Routes incoming Feishu p2p messages from the owner to active local waiters."""

    def __init__(self, owner_open_id: str) -> None:
        self.owner_open_id = owner_open_id
        self.waiters: dict[str, WaiterEntry] = {}
        self.seen_keys: list[str] = []
        self.seen_set: set[str] = set()

    def _remember_event(self, key: str) -> bool:
        if key in self.seen_set:
            return False
        self.seen_set.add(key)
        self.seen_keys.append(key)
        if len(self.seen_keys) > MAX_SEEN_EVENTS:
            oldest = self.seen_keys.pop(0)
            self.seen_set.discard(oldest)
        return True

    def add_waiter(self, waiter: WaiterEntry) -> None:
        self.waiters[waiter.waiter_id] = waiter

    def remove_waiter(self, waiter_id: str) -> None:
        self.waiters.pop(waiter_id, None)

    def active_waiters(self) -> list[WaiterEntry]:
        return [w for w in self.waiters.values() if w.registered]

    def match_incoming(
        self,
        *,
        event_id: str | None,
        sender_open_id: str | None,
        sender_type: str | None,
        chat_type: str | None,
        message_id: str | None,
        parent_id: str | None,
        root_id: str | None,
        create_time_ms: int | None,
    ) -> tuple[str, WaiterEntry | None]:
        """Return ('matched', waiter), ('ambiguous', None), or ('ignored', None)."""
        if chat_type != "p2p":
            return "ignored", None
        if sender_type and sender_type != "user":
            return "ignored", None
        if sender_open_id != self.owner_open_id:
            return "ignored", None

        dedup_key = event_id or message_id
        if dedup_key and not self._remember_event(dedup_key):
            return "ignored", None

        active = self.active_waiters()
        if not active:
            return "ignored", None

        # Priority 1: explicit quote/reply match via parent_id or root_id
        reply_targets = {mid for mid in (parent_id, root_id) if mid}
        if reply_targets:
            for waiter in active:
                if waiter.prompt_message_id and waiter.prompt_message_id in reply_targets:
                    return "matched", waiter

        # Filter by timestamp (ignore stale replays older than waiter registration)
        eligible = [
            w for w in active
            if create_time_ms is None or create_time_ms >= (w.since_ms - CLOCK_SKEW_TOLERANCE_MS)
        ]
        if not eligible:
            return "ignored", None

        # Priority 2: single active waiter gets direct reply without needing quote
        if len(eligible) == 1:
            return "matched", eligible[0]

        # Priority 3: multiple active waiters without quote-reply -> ask user to quote
        return "ambiguous", None


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".tmp.{path.name}.",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def read_broker_state(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if type(data.get("port")) is not int or not isinstance(data.get("token"), str):
        return None
    return data


def remove_broker_state_if_owned(path: Path, token: str) -> None:
    current = read_broker_state(path)
    if current is not None and current.get("token") == token:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


@contextlib.contextmanager
def file_lock(lock_path: Path, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, str(os.getpid()).encode("ascii"))
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > 30.0:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                continue
            if time.monotonic() >= deadline:
                raise FeishuError("等待本地长连接锁超时，请稍后重试") from None
            time.sleep(0.1)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _send_ambiguous_hint(config: Config, count: int) -> None:
    hint = (
        f"当前有 {count} 个会话同时在等待回复，为避免串线，请长按「引用」对应的提问消息后再回复。"
    )
    try:
        with requests.Session() as session:
            FeishuClient(config, session).send_message("text", {"text": hint})
    except FeishuError:
        pass


def run_broker(profile: str | None, profile_tag: str, state_path: Path) -> int:
    # Lazy-import lark_oapi only in the broker process so normal CLI invocations stay fast.
    import lark_oapi as lark
    from lark_oapi.ws import client as lark_ws_client

    # Honor system/environment HTTP(S) proxy just like requests does (lark-oapi sets proxy=None).
    orig_ws_kwargs = lark_ws_client._ws_connect_kwargs

    def _ws_connect_kwargs_with_proxy(connection_headers=None):
        kw = orig_ws_kwargs(connection_headers)
        if "proxy" in kw:
            proxies = urllib.request.getproxies()
            proxy_url = proxies.get("https") or proxies.get("http")
            if proxy_url and not urllib.request.proxy_bypass("msg-frontier.feishu.cn"):
                kw["proxy"] = proxy_url
        return kw

    lark_ws_client._ws_connect_kwargs = _ws_connect_kwargs_with_proxy

    log = logging.Logger("feishu_wait_broker")
    handler = open_reply_log()
    log.addHandler(handler)
    token = secrets.token_hex(24)

    try:
        config = Config.load(profile)
    except FeishuError as exc:
        log.error("[%s] broker load config failed: %s", profile_tag, exc)
        handler.close()
        return 1

    loop = lark_ws_client.loop
    hub = BrokerHub(config.open_id)
    shutdown_event = asyncio.Event()
    idle_handle: asyncio.TimerHandle | None = None
    ever_had_waiter = False

    def cancel_idle_timer() -> None:
        nonlocal idle_handle
        if idle_handle is not None:
            idle_handle.cancel()
            idle_handle = None

    def schedule_idle_shutdown(delay: float) -> None:
        nonlocal idle_handle
        cancel_idle_timer()

        def _trigger() -> None:
            if not hub.waiters:
                shutdown_event.set()

        idle_handle = loop.call_later(delay, _trigger)

    async def send_json_line(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> bool:
        try:
            writer.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
            return True
        except OSError:
            return False

    def on_feishu_message(data: Any) -> None:
        header = getattr(data, "header", None)
        event = getattr(data, "event", None)
        sender = getattr(event, "sender", None)
        sender_id = getattr(sender, "sender_id", None)
        message = getattr(event, "message", None)
        if message is None:
            return

        event_id = getattr(header, "event_id", None)
        sender_open_id = getattr(sender_id, "open_id", None)
        sender_type = getattr(sender, "sender_type", None)
        chat_type = getattr(message, "chat_type", None)
        message_id = getattr(message, "message_id", None)
        parent_id = getattr(message, "parent_id", None)
        root_id = getattr(message, "root_id", None)
        create_time_ms = parse_create_time_ms(getattr(message, "create_time", None))
        message_type = getattr(message, "message_type", None)
        raw_content = getattr(message, "content", None)

        status, target = hub.match_incoming(
            event_id=event_id,
            sender_open_id=sender_open_id,
            sender_type=sender_type,
            chat_type=chat_type,
            message_id=message_id,
            parent_id=parent_id,
            root_id=root_id,
            create_time_ms=create_time_ms,
        )
        if status == "matched" and target is not None:
            reply_text = parse_message_text(message_type, raw_content)
            hub.remove_waiter(target.waiter_id)
            if not hub.waiters:
                schedule_idle_shutdown(BROKER_IDLE_GRACE_SECONDS)
            log.info("[%s] delivered reply to waiter %s", profile_tag, target.waiter_id)
            payload = {
                "type": "reply",
                "message_id": message_id or "",
                "parent_id": parent_id or "",
                "message_type": message_type or "text",
                "text": reply_text,
            }

            async def _deliver() -> None:
                await send_json_line(target.writer, payload)
                try:
                    target.writer.close()
                    await target.writer.wait_closed()
                except OSError:
                    pass

            loop.create_task(_deliver())
        elif status == "ambiguous":
            active_count = len(hub.active_waiters())
            log.info("[%s] ambiguous reply across %d waiters; prompting quote", profile_tag, active_count)
            loop.run_in_executor(None, _send_ambiguous_hint, config, active_count)

    async def handle_local_client(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        nonlocal ever_had_waiter
        waiter_id = secrets.token_hex(8)
        entry = WaiterEntry(waiter_id=waiter_id, writer=writer)
        authenticated = False
        try:
            raw_auth = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not raw_auth:
                return
            auth_msg = json.loads(raw_auth.decode("utf-8"))
            if not isinstance(auth_msg, dict) or auth_msg.get("type") != "auth":
                return
            if not secrets.compare_digest(str(auth_msg.get("token", "")), token):
                await send_json_line(writer, {"type": "error", "message": "unauthorized"})
                return

            authenticated = True
            ever_had_waiter = True
            cancel_idle_timer()
            hub.add_waiter(entry)
            if not await send_json_line(writer, {"type": "ready"}):
                return

            while True:
                raw_line = await reader.readline()
                if not raw_line:
                    break
                msg = json.loads(raw_line.decode("utf-8"))
                if not isinstance(msg, dict):
                    continue
                msg_type = msg.get("type")
                if msg_type == "register":
                    prompt_id = msg.get("prompt_message_id")
                    entry.prompt_message_id = prompt_id if isinstance(prompt_id, str) and prompt_id else None
                    since_ms = msg.get("since_ms")
                    entry.since_ms = since_ms if type(since_ms) is int else int(time.time() * 1000)
                    entry.registered = True
                    await send_json_line(writer, {"type": "registered"})
                elif msg_type == "ping":
                    await send_json_line(writer, {"type": "pong"})
        except (asyncio.TimeoutError, ValueError, OSError):
            pass
        finally:
            if authenticated:
                hub.remove_waiter(waiter_id)
                if not hub.waiters:
                    schedule_idle_shutdown(
                        BROKER_IDLE_GRACE_SECONDS if ever_had_waiter else BROKER_INITIAL_GRACE_SECONDS
                    )
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass

    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(on_feishu_message)
        .build()
    )
    ws_client = lark.ws.Client(
        config.app_id,
        config.app_secret,
        event_handler=event_handler,
        log_level=lark.LogLevel.ERROR,
        auto_reconnect=True,
    )

    async def _main_broker() -> int:
        server = await asyncio.start_server(handle_local_client, "127.0.0.1", 0)
        sockets = server.sockets
        if not sockets:
            server.close()
            await server.wait_closed()
            return 1
        port = sockets[0].getsockname()[1]

        ping_task: asyncio.Task[Any] | None = None
        try:
            await ws_client._connect()
            ping_task = loop.create_task(ws_client._ping_loop())
            atomic_write_json(state_path, {"pid": os.getpid(), "port": port, "token": token})
            log.info("[%s] broker started on 127.0.0.1:%d", profile_tag, port)
            schedule_idle_shutdown(BROKER_INITIAL_GRACE_SECONDS)
            await shutdown_event.wait()
            return 0
        except Exception as exc:
            log.error("[%s] broker error: %s", profile_tag, type(exc).__name__)
            return 1
        finally:
            cancel_idle_timer()
            remove_broker_state_if_owned(state_path, token)
            ws_client._auto_reconnect = False
            if ping_task is not None:
                ping_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await ping_task
            with contextlib.suppress(Exception):
                await ws_client._disconnect()
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()
            log.info("[%s] broker stopped cleanly", profile_tag)

    try:
        return loop.run_until_complete(_main_broker())
    finally:
        log.removeHandler(handler)
        handler.close()


class _LineSocket:
    """Line-buffered TCP socket reader that safely tolerates repeated socket.timeout."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._buf = bytearray()

    def send_json(self, payload: dict[str, Any], timeout: float = 10.0) -> None:
        self.sock.settimeout(timeout)
        self.sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))

    def readline(self, timeout: float) -> str | None:
        """Read one UTF-8 line within timeout seconds; raise TimeoutError on timeout, return None on EOF."""
        deadline = time.monotonic() + timeout
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                raw = bytes(self._buf[:nl])
                del self._buf[: nl + 1]
                return raw.decode("utf-8")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            self.sock.settimeout(min(remaining, 15.0))
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                if self._buf:
                    raw = bytes(self._buf)
                    self._buf.clear()
                    return raw.decode("utf-8")
                return None
            self._buf.extend(chunk)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.close()


def _try_connect_broker(state: dict[str, Any], timeout: float = 3.0) -> _LineSocket | None:
    conn: _LineSocket | None = None
    try:
        sock = socket.create_connection(("127.0.0.1", state["port"]), timeout=timeout)
        conn = _LineSocket(sock)
        conn.send_json({"type": "auth", "token": state["token"]}, timeout=timeout)
        line = conn.readline(timeout=timeout)
        if not line:
            conn.close()
            return None
        resp = json.loads(line)
        if isinstance(resp, dict) and resp.get("type") == "ready":
            return conn
        conn.close()
        return None
    except (OSError, TimeoutError, ValueError):
        if conn is not None:
            conn.close()
        return None


def connect_or_spawn_broker(profile: str | None, profile_tag: str) -> _LineSocket:
    state_path = broker_state_path(profile_tag)
    lock_path = broker_lock_path(profile_tag)

    # Fast path: connect to an already-running broker for this profile
    state = read_broker_state(state_path)
    if state is not None:
        conn = _try_connect_broker(state)
        if conn is not None:
            return conn

    # Synchronized broker spawn
    with file_lock(lock_path):
        state = read_broker_state(state_path)
        if state is not None:
            conn = _try_connect_broker(state)
            if conn is not None:
                return conn
            with contextlib.suppress(OSError):
                state_path.unlink(missing_ok=True)

        broker_python = sys.executable
        if sys.platform == "win32":
            candidate_pythonw = Path(sys.executable).with_name("pythonw.exe")
            if candidate_pythonw.is_file():
                broker_python = str(candidate_pythonw)

        cmd = [
            broker_python,
            str(Path(__file__).resolve()),
            "_broker",
            "--profile-tag",
            profile_tag,
            "--state-file",
            str(state_path),
        ]
        if profile is not None:
            cmd.extend(["--profile", profile])
        else:
            cmd.extend(["--profile", DEFAULT_PROFILE_ALIAS])

        popen_kwargs: dict[str, Any] = {
            "cwd": str(ROOT),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 0  # SW_HIDE
            popen_kwargs["startupinfo"] = startupinfo
            # Do NOT combine DETACHED_PROCESS with CREATE_NO_WINDOW (mutually exclusive in Win32).
            base_flags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
            try:
                proc = subprocess.Popen(cmd, creationflags=base_flags | breakaway, **popen_kwargs)
            except OSError:
                proc = subprocess.Popen(cmd, creationflags=base_flags, **popen_kwargs)
        else:
            popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)

        deadline = time.monotonic() + BROKER_START_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise FeishuError("无法建立飞书长连接，请检查应用凭证、网络及 logs/wait_reply.log")
            state = read_broker_state(state_path)
            if state is not None:
                conn = _try_connect_broker(state)
                if conn is not None:
                    return conn
            time.sleep(0.2)

        with contextlib.suppress(OSError):
            proc.terminate()
        raise FeishuError("建立飞书长连接超时，请检查网络连接及 logs/wait_reply.log")


def _ack_reply_message(
    client: FeishuClient,
    profile_tag: str,
    reply_message_id: str,
    ack_emoji: str | None,
) -> None:
    if not ack_emoji or not reply_message_id:
        return
    try:
        client.add_reaction(reply_message_id, ack_emoji)
    except FeishuError as exc:
        handler = None
        log = logging.Logger("feishu_wait_ack")
        try:
            handler = open_reply_log()
            log.addHandler(handler)
            log.warning("[%s] ack reaction (%s) failed: %s", profile_tag, ack_emoji, exc)
        except OSError:
            pass
        finally:
            if handler is not None:
                log.removeHandler(handler)
                handler.close()


def wait_for_reply(
    *,
    profile: str | None,
    profile_tag: str,
    prompt_text: str | None,
    reply_to: str | None,
    timeout_seconds: int,
    ack_emoji: str | None = DEFAULT_ACK_EMOJI,
) -> int:
    filename = env_filename(profile)
    config = Config.load(profile)

    conn = connect_or_spawn_broker(profile, profile_tag)
    try:
        with requests.Session() as session:
            client = FeishuClient(config, session)
            since_ms = int(time.time() * 1000)
            prompt_message_id = reply_to

            if prompt_text is not None:
                prompt_message_id = client.send_message("text", {"text": prompt_text})

            conn.send_json(
                {
                    "type": "register",
                    "prompt_message_id": prompt_message_id,
                    "since_ms": since_ms,
                },
                timeout=10.0,
            )
            try:
                ack_raw = conn.readline(timeout=10.0)
            except TimeoutError:
                raise FeishuError("本地长连接注册等待超时") from None
            if not ack_raw:
                raise FeishuError("本地长连接中继异常断开")
            ack = json.loads(ack_raw)
            if not isinstance(ack, dict) or ack.get("type") != "registered":
                raise FeishuError("本地长连接注册等待失败")

            if prompt_text is not None:
                print(
                    f"已发送飞书消息（{filename}），长连接已就绪，正在等待手机回复（超时 {timeout_seconds} 秒）...",
                    flush=True,
                )
            else:
                print(
                    f"飞书长连接已就绪（{filename}），正在等待手机回复（超时 {timeout_seconds} 秒）...",
                    flush=True,
                )

            deadline = time.monotonic() + timeout_seconds
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    print(f"等待飞书回复超时（{timeout_seconds} 秒内未收到回复）", file=sys.stderr, flush=True)
                    return TIMEOUT_EXIT_CODE
                try:
                    line = conn.readline(timeout=remaining)
                except TimeoutError:
                    print(f"等待飞书回复超时（{timeout_seconds} 秒内未收到回复）", file=sys.stderr, flush=True)
                    return TIMEOUT_EXIT_CODE
                if not line:
                    raise FeishuError("飞书长连接中继已断开，等待中止")
                msg = json.loads(line)
                if isinstance(msg, dict) and msg.get("type") == "reply":
                    reply_message_id = str(msg.get("message_id", "")).strip()
                    _ack_reply_message(client, profile_tag, reply_message_id, ack_emoji)
                    reply_text = str(msg.get("text", "")).strip()
                    print("收到飞书回复：", flush=True)
                    print(reply_text, flush=True)
                    return 0
    finally:
        conn.close()


def _argparse_profile(value: str) -> str:
    try:
        return validate_profile_name(value)
    except FeishuError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("超时时间必须是正整数（秒）") from None
    if parsed <= 0:
        raise argparse.ArgumentTypeError("超时时间必须大于 0")
    return parsed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="通过飞书长连接等待本人手机回复指令")
    parser.add_argument(
        "--profile",
        dest="global_profile",
        type=_argparse_profile,
        default=None,
        metavar="NAME",
        help="指定凭证配置名（不传时自动识别 Antigravity/Codex 并回退到 .env）",
    )
    sub_profile_parent = argparse.ArgumentParser(add_help=False)
    sub_profile_parent.add_argument(
        "--profile",
        dest="sub_profile",
        type=_argparse_profile,
        default=None,
        metavar="NAME",
        help="指定凭证配置名（不传时自动识别 Antigravity/Codex 并回退到 .env）",
    )

    commands = parser.add_subparsers(dest="command", required=True)

    ask = commands.add_parser("ask", parents=[sub_profile_parent], help="发送一条飞书提问并原地通过长连接等待回复")
    ask.add_argument("message", metavar="MESSAGE", help="发送给本人的提问或确认内容")
    ask.add_argument(
        "--timeout",
        type=_positive_int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"等待回复的最长秒数（默认 {DEFAULT_TIMEOUT_SECONDS} 秒）",
    )
    ask.add_argument(
        "--ack-emoji",
        default=DEFAULT_ACK_EMOJI,
        help=f"收到回复后自动贴上的飞书表情代码（默认 {DEFAULT_ACK_EMOJI}）",
    )
    ask.add_argument("--no-ack", action="store_true", help="收到回复后不贴已读表情回应")

    wait = commands.add_parser("wait", parents=[sub_profile_parent], help="不发新消息，直接通过长连接等待下一条回复")
    wait.add_argument("--reply-to", default=None, help="仅匹配引用该 message_id 的回复（单会话时可省略）")
    wait.add_argument(
        "--timeout",
        type=_positive_int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"等待回复的最长秒数（默认 {DEFAULT_TIMEOUT_SECONDS} 秒）",
    )
    wait.add_argument(
        "--ack-emoji",
        default=DEFAULT_ACK_EMOJI,
        help=f"收到回复后自动贴上的飞书表情代码（默认 {DEFAULT_ACK_EMOJI}）",
    )
    wait.add_argument("--no-ack", action="store_true", help="收到回复后不贴已读表情回应")

    broker = commands.add_parser("_broker", parents=[sub_profile_parent], help=argparse.SUPPRESS)
    broker.add_argument("--profile-tag", required=True)
    broker.add_argument("--state-file", type=Path, required=True)

    args = parser.parse_args()
    if args.global_profile and args.sub_profile and args.global_profile != args.sub_profile:
        parser.error("不能在子命令前后同时指定不同的 --profile")
    args.profile = args.sub_profile or args.global_profile

    if args.command == "ask" and not args.message.strip():
        parser.error("提问消息不能为空")
    return args


def main() -> int:
    configure_stdio()
    args = parse_args()
    try:
        effective_profile = resolve_effective_profile(args.profile)
        profile_tag = effective_profile or DEFAULT_PROFILE_ALIAS

        if args.command == "_broker":
            return run_broker(effective_profile, args.profile_tag, args.state_file)
        ack_emoji = None if args.no_ack else (args.ack_emoji.strip() or None)
        if args.command == "ask":
            return wait_for_reply(
                profile=effective_profile,
                profile_tag=profile_tag,
                prompt_text=args.message,
                reply_to=None,
                timeout_seconds=args.timeout,
                ack_emoji=ack_emoji,
            )
        return wait_for_reply(
            profile=effective_profile,
            profile_tag=profile_tag,
            prompt_text=None,
            reply_to=args.reply_to,
            timeout_seconds=args.timeout,
            ack_emoji=ack_emoji,
        )
    except KeyboardInterrupt:
        print("已取消等待。", file=sys.stderr, flush=True)
        return 130
    except FeishuError as exc:
        print(f"错误：{exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
