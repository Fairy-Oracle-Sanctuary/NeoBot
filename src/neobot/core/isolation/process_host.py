"""
外部插件的进程级隔离宿主。

父进程只通过 stdin/stdout 上的 JSON 行协议与隔离 worker 通信：
- worker 不继承主进程的环境变量（密钥、配置等），仅保留最小运行环境；
- 每个插件运行在独立子进程中，可设置 CPU/内存/文件句柄/调用超时限制；
- 崩溃或超时只影响该插件进程，不会拖垮主进程；卸载/禁用/更新时终止进程组；
- 事件处理器在 worker 内执行，回复动作（reply/send/...）回传父进程后由真实
  Bot/事件对象发送。
"""
from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import json
import os
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, Optional

from ..utils.logger import ModuleLogger
from .policy import IsolationPolicy, PluginIsolationError

_WORKER_PATH = Path(__file__).with_name("worker.py")
_ACTIVE_HOSTS: set = set()
_ACTIVE_LOCK = threading.Lock()


def _terminate_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=1.0)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception:
            pass


@atexit.register
def _cleanup_all_hosts() -> None:
    with _ACTIVE_LOCK:
        hosts = list(_ACTIVE_HOSTS)
    for host in hosts:
        try:
            host.terminate_sync()
        except Exception:
            pass


class ProcessPluginHost:
    """管理一个隔离插件子进程及其协议请求。"""

    def __init__(
        self,
        package_name: str,
        policy: IsolationPolicy,
        entry: str,
        logger: Optional[ModuleLogger] = None,
    ):
        self.package_name = package_name
        self.policy = policy
        self.entry = entry
        self.logger = logger or ModuleLogger(f"PluginHost:{package_name}")
        self.proc: Optional[subprocess.Popen] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: Dict[int, concurrent.futures.Future] = {}
        self._next_id = 1
        self._ready_event = threading.Event()
        self._ready_info: Dict[str, Any] = {}
        self._start_error: Optional[str] = None
        self._dead = False
        self._stderr_tail: Deque[str] = deque(maxlen=80)
        self._closed = False

    # ── 子进程启动/停止 ────────────────────────────────────────────

    def _build_env(self) -> Dict[str, str]:
        env: Dict[str, str] = {}
        for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "SYSTEMROOT", "WINDIR"):
            value = os.environ.get(key)
            if value:
                env[key] = value
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["NEOBOT_PLUGIN_ISOLATED"] = "process"
        env["NEOBOT_PLUGIN_NAME"] = self.package_name
        env["NEOBOT_PLUGIN_DATA_DIR"] = self.policy.data_dir
        return env

    def _load_plugin_settings(self) -> Dict[str, Any]:
        """读取当前插件的独立配置文件（原始内容，不含默认值）。"""
        try:
            from ..config_loader import global_config

            data = global_config.get_plugin_config_raw(self.package_name)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def start(self) -> Dict[str, Any]:
        """启动 worker 并等待 ready 握手（同步阻塞，仅用于加载阶段）。"""
        if self.proc is not None:
            return self._ready_info
        os.makedirs(self.policy.data_dir, mode=0o700, exist_ok=True)
        popen_kwargs: Dict[str, Any] = {}
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-I", "-B", str(_WORKER_PATH)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                bufsize=1,
                cwd=str(self.policy.plugin_root),
                env=self._build_env(),
                **popen_kwargs,
            )
        except OSError as exc:
            raise PluginIsolationError(f"无法启动隔离插件进程: {exc}") from exc

        self._reader_thread = threading.Thread(
            target=self._reader_loop, name=f"plugin-host-{self.package_name}-out", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop, name=f"plugin-host-{self.package_name}-err", daemon=True
        )
        self._reader_thread.start()
        self._stderr_thread.start()
        with _ACTIVE_LOCK:
            _ACTIVE_HOSTS.add(self)

        config = {
            "package_dir": self.policy.plugin_root,
            "entry": self.entry,
            "plugin_name": self.package_name,
            "module_name": f"neobot.plugins.{self.package_name}",
            "plugin_root": self.policy.plugin_root,
            "data_dir": self.policy.data_dir,
            "trust": self.policy.trust,
            "requested_permissions": list(self.policy.requested_permissions),
            "capabilities": sorted(self.policy.capabilities),
            "limits": self.policy.limits.to_dict(),
            "read_roots": list(self.policy.read_roots),
            "writable_roots": list(self.policy.writable_roots),
            "plugin_settings": self._load_plugin_settings(),
        }
        self._write_raw({"type": "init", "config": config})
        timeout = max(0.5, float(self.policy.limits.start_timeout_seconds))
        if not self._ready_event.wait(timeout):
            stderr_tail = self.stderr_tail()
            self.terminate_sync()
            raise PluginIsolationError(
                f"隔离插件进程启动超时（{timeout:.1f}s）" + (f": {stderr_tail}" if stderr_tail else "")
            )
        if self._start_error:
            stderr_tail = self.stderr_tail()
            self.terminate_sync()
            detail = self._start_error
            if stderr_tail and stderr_tail not in detail:
                detail = f"{detail}\n{stderr_tail}"
            raise PluginIsolationError(f"隔离插件加载失败: {detail}")
        return self._ready_info

    def _write_raw(self, payload: Dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise PluginIsolationError("隔离插件进程未启动")
        line = json.dumps(payload, ensure_ascii=False, default=str)
        with self._write_lock:
            try:
                self.proc.stdin.write(line + "\n")
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise PluginIsolationError(f"向隔离插件进程写入失败: {exc}") from exc

    def _reader_loop(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    self._stderr_tail.append(f"[protocol] {line[:500]}")
                    continue
                if not isinstance(message, dict):
                    continue
                msg_type = message.get("type")
                if msg_type == "ready":
                    self._ready_info = message
                    self._ready_event.set()
                    continue
                if msg_type == "error" and "id" not in message:
                    detail = str(message.get("error") or "unknown error")
                    tb = message.get("traceback")
                    if tb:
                        detail = f"{detail}\n{tb}"
                    self._start_error = detail
                    self._ready_event.set()
                    continue
                req_id = message.get("id")
                if req_id is not None:
                    with self._pending_lock:
                        future = self._pending.pop(req_id, None)
                    if future is not None and not future.done():
                        future.set_result(message)
        except Exception as exc:  # pragma: no cover
            self._stderr_tail.append(f"[reader] {exc}")
        finally:
            self._mark_dead()

    def _stderr_loop(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for raw_line in proc.stderr:
                line = raw_line.rstrip("\n")
                if not line:
                    continue
                if len(line) > 2000:
                    line = line[:2000] + "...[truncated]"
                self._stderr_tail.append(line)
                try:
                    self.logger.debug(f"[{self.package_name}:worker] {line}")
                except Exception:
                    pass
        except Exception:  # pragma: no cover
            pass

    def _mark_dead(self) -> None:
        self._dead = True
        if not self._ready_event.is_set():
            self._start_error = self._start_error or "隔离插件进程提前退出"
            self._ready_event.set()
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(PluginIsolationError("隔离插件进程已退出"))

    def stderr_tail(self, limit: int = 20) -> str:
        lines = list(self._stderr_tail)[-limit:]
        return "\n".join(lines)

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and not self._dead

    @property
    def pid(self) -> Optional[int]:
        return self.proc.pid if self.proc is not None else None

    # ── 协议请求 ───────────────────────────────────────────────────

    def _request_sync(self, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        if self._closed:
            raise PluginIsolationError("隔离插件宿主已关闭")
        if self.proc is None or self.proc.poll() is not None:
            self._mark_dead()
            raise PluginIsolationError(f"隔离插件 {self.package_name} 进程未运行")
        with self._pending_lock:
            req_id = self._next_id
            self._next_id += 1
            future: concurrent.futures.Future = concurrent.futures.Future()
            self._pending[req_id] = future
        request = dict(payload)
        request["id"] = req_id
        try:
            self._write_raw(request)
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            self.logger.error(
                f"隔离插件 {self.package_name} 请求超时（{timeout:.1f}s），终止其进程"
            )
            self.terminate_sync()
            raise PluginIsolationError(
                f"隔离插件 {self.package_name} 执行超时（{timeout:.1f}s）"
            ) from None
        except PluginIsolationError:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise
        except Exception as exc:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            if isinstance(exc, PluginIsolationError):
                raise
            raise PluginIsolationError(f"隔离插件请求失败: {type(exc).__name__}: {exc}") from exc

    async def _request_async(self, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._request_sync, payload, timeout)

    async def invoke(
        self,
        handler_id: str,
        event_data: Dict[str, Any],
        args: list,
        permission_granted: Optional[bool] = None,
    ) -> Dict[str, Any]:
        payload = {
            "op": "invoke",
            "handler": handler_id,
            "event": event_data,
            "args": list(args or []),
            "permission_granted": permission_granted,
        }
        return await self._request_async(payload, self.policy.limits.timeout_seconds)

    async def lifecycle(self, kind: str) -> list:
        payload = {"op": "lifecycle", "kind": kind}
        timeout = self.policy.limits.timeout_seconds * 2
        result = await self._request_async(payload, timeout)
        errors = list(result.get("errors") or [])
        if not result.get("ok") and not errors:
            errors = [str(result.get("error") or "生命周期钩子执行失败")]
        return errors

    # ── 关闭 ───────────────────────────────────────────────────────

    def close_sync(self, timeout: float = 1.0) -> None:
        if self._closed:
            return
        proc = self.proc
        if proc is not None and proc.poll() is None and not self._dead:
            try:
                self._request_sync({"op": "exit"}, timeout)
            except Exception:
                pass
        self._closed = True
        try:
            if proc is not None and proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        if proc is not None:
            try:
                proc.wait(timeout=timeout)
            except Exception:
                _terminate_process(proc)
        self._mark_dead()
        with _ACTIVE_LOCK:
            _ACTIVE_HOSTS.discard(self)

    async def aclose(self, timeout: float = 1.0) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.close_sync, timeout)

    def terminate_sync(self) -> None:
        self._closed = True
        proc = self.proc
        if proc is not None:
            _terminate_process(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
        self._mark_dead()
        with _ACTIVE_LOCK:
            _ACTIVE_HOSTS.discard(self)


# ── 事件快照与动作应用 ──────────────────────────────────────────────

_EVENT_SCALAR_FIELDS = (
    "platform",
    "post_type",
    "message_type",
    "sub_type",
    "message_id",
    "user_id",
    "group_id",
    "self_id",
    "raw_message",
    "author_name",
    "notice_type",
    "request_type",
    "comment",
    "flag",
    "font",
)


def serialize_event(event: Any) -> Dict[str, Any]:
    """提取事件的 JSON 安全快照（不传递 Bot/上下文内部对象）。"""
    data: Dict[str, Any] = {}
    for field in _EVENT_SCALAR_FIELDS:
        value = getattr(event, field, None)
        if isinstance(value, (str, int, float, bool)) or value is None:
            data[field] = value
    sender = getattr(event, "sender", None)
    if sender is not None:
        sender_data = {}
        for field in ("user_id", "nickname", "card", "role"):
            value = getattr(sender, field, None)
            if isinstance(value, (str, int, float, bool)) or value is None:
                sender_data[field] = value
        data["sender"] = sender_data
    message = getattr(event, "message", None)
    if isinstance(message, list):
        parts = []
        for segment in message:
            seg_type = getattr(segment, "type", None)
            seg_data = getattr(segment, "data", None)
            if isinstance(seg_type, str):
                parts.append(
                    {
                        "type": seg_type,
                        "data": dict(seg_data) if isinstance(seg_data, dict) else {},
                    }
                )
        data["message"] = parts
    return data


def _decode_message(payload: Any, *, in_list: bool = False):
    from neobot.models.message import MessageSegment

    if payload is None:
        return ""
    if isinstance(payload, str):
        return MessageSegment.text(payload) if in_list else payload
    if not isinstance(payload, dict):
        return str(payload)
    kind = payload.get("type")
    if kind == "text":
        text = str(payload.get("text", ""))
        return MessageSegment.text(text) if in_list else text
    if kind == "segment":
        seg_type = str(payload.get("segment_type") or "text")
        data = payload.get("data")
        return MessageSegment(seg_type, dict(data) if isinstance(data, dict) else {})
    if kind == "list":
        result = []
        for item in payload.get("items") or []:
            decoded = _decode_message(item, in_list=True)
            if isinstance(decoded, list):
                result.extend(decoded)
            else:
                result.append(decoded)
        return result
    return str(payload)


async def apply_process_actions(
    actions: Any,
    event: Any,
    bot: Any,
    logger: Optional[ModuleLogger] = None,
) -> None:
    """把隔离插件回传的发送动作应用到真实事件/Bot 上。"""
    if not isinstance(actions, list):
        return
    for action in actions:
        if not isinstance(action, dict):
            continue
        kind = action.get("kind")
        try:
            message = _decode_message(action.get("message"))
            if kind in ("reply", "send"):
                reply = getattr(event, "reply", None)
                if callable(reply):
                    await reply(message)
                elif bot is not None and hasattr(bot, "send"):
                    await bot.send(event, message)
            elif kind == "send_group":
                group_id = action.get("group_id")
                if bot is not None and hasattr(bot, "send_group_msg"):
                    await bot.send_group_msg(group_id, message)
                elif callable(getattr(event, "reply", None)):
                    await event.reply(message)
            elif kind == "send_private":
                user_id = action.get("user_id")
                if bot is not None and hasattr(bot, "send_private_msg"):
                    await bot.send_private_msg(user_id, message)
                elif callable(getattr(event, "reply", None)):
                    await event.reply(message)
        except Exception as exc:
            if logger is not None:
                logger.error(f"应用隔离插件发送动作失败: {type(exc).__name__}: {exc}")
