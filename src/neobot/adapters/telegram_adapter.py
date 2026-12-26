# -*- coding: utf-8 -*-
"""
Telegram 适配器 (Telegram Adapter)

基于 Telegram Bot API (HTTP 长轮询 + `httpx.AsyncClient`) 实现
:class:`PlatformAdapter` 标准契约：
- 入站：通过 `getUpdates` 长轮询接收消息，转换为 :class:`PlatformMessage` 并调用
  :meth:`PlatformAdapter.dispatch_incoming`，使所有 ``@platform_command("*")`` /
  ``@platform_message("*")`` 插件无需修改即可运行在 Telegram 上；
- 出站：实现 :meth:`PlatformAdapter.send_segments`，将归一化后的消息段发送至
  Telegram 私聊、群组或超级群组；超长文本按上限自动分片而非截断；
- 安全：异常信息中的 Bot Token 统一脱敏；本地文件上传仅允许受控白名单目录且限制大小。
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from neobot.core.messaging.adapter import (
    AdapterCapabilities,
    AdapterCapabilityError,
    OutboundTarget,
    PlatformAdapter,
    adapt_segments_to_capabilities,
)
from neobot.core.messaging.conversion import normalize_outgoing_message
from neobot.core.messaging.message import (
    MessageSegment as PlatformSegment,
    PlatformMessage,
)
from neobot.core.messaging.registry import adapter_registry
from neobot.core.utils.logger import ModuleLogger

TELEGRAM_MAX_MESSAGE_LENGTH = 4096
#: 本地文件上传大小上限（与 router 的 base64 上限一致），防止内存放大
MAX_LOCAL_UPLOAD_BYTES = 8 * 1024 * 1024
_REDACTED = "<redacted>"
_API_METHODS = (
    "getMe",
    "sendMessage",
    "sendPhoto",
    "sendDocument",
    "sendVoice",
    "sendAudio",
    "sendVideo",
)


def _get_allowed_local_dirs() -> List[str]:
    """返回允许读取本地文件的受控白名单目录（均为 realpath）。"""
    dirs = [os.path.realpath(os.path.join(tempfile.gettempdir(), "neobot_images"))]
    try:
        from neobot.core.services.local_file_server import get_local_file_server

        server = get_local_file_server()
        if server is not None and getattr(server, "download_dir", None):
            dirs.append(os.path.realpath(str(server.download_dir)))
    except Exception:
        pass
    return dirs


def _is_safe_local_file(path_str: str) -> bool:
    """校验本地路径是否为白名单目录内的普通文件（防止任意文件读取与符号链接穿越）。"""
    if not path_str or "\x00" in path_str:
        return False
    try:
        resolved = os.path.realpath(path_str)
    except (OSError, ValueError):
        return False
    if not os.path.isfile(resolved):
        return False
    for allowed_dir in _get_allowed_local_dirs():
        try:
            if os.path.commonpath([resolved, allowed_dir]) == allowed_dir:
                return True
        except ValueError:
            continue
    return False


def _looks_like_local_path(value: str) -> bool:
    """粗判媒体引用是否像本地路径（用于被白名单拦截时记录告警）。"""
    if not value:
        return False
    if value.startswith("file://"):
        return True
    if os.path.isabs(value) or value.startswith(("./", "../", "~")):
        return True
    return os.sep in value


class TelegramAdapter(PlatformAdapter):
    """Telegram Bot API 平台适配器。"""

    platform = "telegram"
    display_name = "Telegram"
    capabilities = AdapterCapabilities(
        supports_images=True,
        supports_files=True,
        supports_voice=True,
        supports_forward=False,
        supports_mentions=True,
        max_message_length=TELEGRAM_MAX_MESSAGE_LENGTH,
        channel_types=("group", "private"),
    )

    def __init__(
        self,
        token: str,
        *,
        api_base_url: str = "https://api.telegram.org",
        proxy: Optional[str] = None,
        poll_timeout: int = 30,
        allowed_updates: Optional[List[str]] = None,
        register: bool = True,
        http_client: Optional[httpx.AsyncClient] = None,
    ):
        self.logger = ModuleLogger("TelegramAdapter")
        self.token = (token or "").strip()
        self.api_base_url = (api_base_url or "https://api.telegram.org").rstrip("/")
        self.proxy = proxy.strip() if isinstance(proxy, str) and proxy.strip() else None
        self._validate_proxy()
        self.poll_timeout = max(1, int(poll_timeout))
        self.allowed_updates = allowed_updates if allowed_updates is not None else ["message"]
        self._register = register

        self._owns_client = http_client is None
        self._client = http_client
        self._self_id: Optional[int] = self._parse_bot_id_from_token(self.token)
        self._bot_username: str = ""
        self._identity_loaded: bool = False
        self._offset: int = 0
        self._stop_event: Optional[asyncio.Event] = None
        self._poll_task: Optional[asyncio.Task] = None

    # ── 基础工具 ────────────────────────────────────────────────

    def _validate_proxy(self) -> None:
        """校验代理配置；SOCKS 代理依赖 httpx[socks]（socksio）。"""
        if not self.proxy:
            return
        scheme = urlparse(self.proxy).scheme.lower()
        if scheme.startswith("socks") and importlib.util.find_spec("socksio") is None:
            raise AdapterCapabilityError(
                "Telegram 使用 SOCKS 代理需要安装 httpx 的 SOCKS 依赖："
                'pip install "httpx[socks]"（缺少 socksio）'
            )

    def _redact(self, text: Any) -> str:
        """移除文本中的 Bot Token，避免随异常日志泄露。"""
        value = str(text)
        if self.token:
            value = value.replace(self.token, _REDACTED)
        return value

    @staticmethod
    def _parse_bot_id_from_token(token: str) -> Optional[int]:
        prefix = token.split(":", 1)[0].strip() if token else ""
        if prefix.isascii() and prefix.isdigit():
            return int(prefix)
        return None

    @staticmethod
    def _parse_message_id(value: Any) -> Optional[int]:
        """将消息引用 ID 解析为正整数；拒绝非 ASCII 数字、布尔值与负数。"""
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value > 0 else None
        if isinstance(value, str):
            text = value.strip()
            if text.isascii() and text.isdigit():
                number = int(text)
                return number if number > 0 else None
        return None

    @property
    def self_id(self) -> int:
        return self._self_id if self._self_id is not None else 0

    @property
    def bot_username(self) -> str:
        return self._bot_username

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            timeout = httpx.Timeout(
                connect=15.0,
                read=float(self.poll_timeout + 15),
                write=30.0,
                pool=10.0,
            )
            client_kwargs: Dict[str, Any] = {"timeout": timeout}
            if self.proxy:
                client_kwargs["proxy"] = self.proxy
            self._client = httpx.AsyncClient(**client_kwargs)
        return self._client

    def _api_url(self, method: str) -> str:
        return f"{self.api_base_url}/bot{self.token}/{method.lstrip('/')}"

    async def _request(
        self,
        method: str,
        *,
        data: Optional[Dict[str, Any]] = None,
        files: Optional[Dict[str, Any]] = None,
    ) -> Any:
        client = self._get_client()
        url = self._api_url(method)
        try:
            if files:
                response = await client.post(url, data=data or {}, files=files)
            else:
                response = await client.post(url, json=data or {})
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code if exc.response is not None else "?"
            detail = ""
            try:
                body = exc.response.json() if exc.response is not None else None
                if isinstance(body, dict):
                    detail = str(body.get("description") or "")
            except Exception:
                detail = ""
            message = f"Telegram API {method} HTTP {status} 错误"
            if detail:
                message += f": {detail}"
            raise RuntimeError(self._redact(message)) from None
        except httpx.HTTPError as exc:
            raise RuntimeError(
                self._redact(f"Telegram API {method} 请求失败: {exc}")
            ) from None
        except ValueError as exc:
            raise RuntimeError(
                self._redact(f"Telegram API {method} 响应解析失败: {exc}")
            ) from None

        if not isinstance(payload, dict) or not payload.get("ok"):
            desc = (
                payload.get("description", "unknown error")
                if isinstance(payload, dict)
                else str(payload)
            )
            raise RuntimeError(self._redact(f"Telegram API {method} 失败: {desc}"))
        return payload.get("result")

    # ── 生命周期 ────────────────────────────────────────────────

    async def _load_identity(self) -> None:
        """调用 getMe 获取机器人身份（失败时抛出异常，由调用方决定重试/告警）。"""
        me = await self._request("getMe")
        if isinstance(me, dict):
            if me.get("id") is not None:
                self._self_id = int(me["id"])
            self._bot_username = str(me.get("username") or "")
        self._identity_loaded = True
        self.logger.success(
            f"[TelegramAdapter] 已连接 Bot: @{self._bot_username or self._self_id} (id={self.self_id})"
        )

    async def start(self) -> None:
        """启动适配器并进入长轮询循环。"""
        if not self.token:
            raise ValueError("Telegram Bot Token 不能为空")
        await super().start()
        self._stop_event = asyncio.Event()
        if self._register:
            adapter_registry.register(self, replace=True)

        try:
            await self._load_identity()
        except Exception as exc:
            self.logger.warning(
                f"[TelegramAdapter] getMe 失败，将在轮询中重试: {self._redact(exc)}"
            )

        await self.poll_forever()

    def start_background(self) -> asyncio.Task:
        """在后台任务中启动适配器，并记录启动/运行期间的未捕获异常。"""
        if not self.token:
            raise ValueError("Telegram Bot Token 不能为空")
        if self._poll_task is not None and not self._poll_task.done():
            return self._poll_task
        task = asyncio.create_task(self.start(), name="telegram-adapter")
        self._poll_task = task

        def _on_done(done: asyncio.Task) -> None:
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                self.logger.error(
                    f"[TelegramAdapter] 后台任务异常退出: {self._redact(exc)}"
                )

        task.add_done_callback(_on_done)
        return task

    async def stop(self) -> None:
        """停止轮询并释放 HTTP 客户端与注册表项。"""
        await super().stop()
        if self._stop_event is not None:
            self._stop_event.set()
        if self._register and adapter_registry.get(self.platform) is self:
            adapter_registry.unregister(self.platform)
        task = self._poll_task
        self._poll_task = None
        if task is not None and task is not asyncio.current_task():
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self.logger.warning(
                    f"[TelegramAdapter] 轮询任务异常退出: {self._redact(exc)}"
                )
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def poll_once(self) -> int:
        """执行一次 getUpdates 并分发收到的更新，返回处理的更新数量。"""
        params: Dict[str, Any] = {
            "offset": self._offset,
            "timeout": self.poll_timeout,
            "allowed_updates": self.allowed_updates,
        }
        updates = await self._request("getUpdates", data=params)
        if not isinstance(updates, list):
            return 0

        handled = 0
        for update in updates:
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if (
                isinstance(update_id, int)
                and not isinstance(update_id, bool)
                and update_id >= self._offset
            ):
                self._offset = update_id + 1
            try:
                await self.handle_update(update)
                handled += 1
            except Exception as exc:
                self.logger.exception(
                    f"[TelegramAdapter] 处理 update 失败: {self._redact(exc)}"
                )
        return handled

    async def poll_forever(self) -> None:
        """持续长轮询；身份未就绪时先补取 getMe，异常按指数退避重试。"""
        backoff = 1.0
        stop_event = self._stop_event
        while self.is_running and (stop_event is None or not stop_event.is_set()):
            try:
                if not self._identity_loaded:
                    await self._load_identity()
                await self.poll_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.warning(
                    f"[TelegramAdapter] 轮询异常（{backoff:.0f}s 后重试）: {self._redact(exc)}"
                )
                if stop_event is None:
                    await asyncio.sleep(backoff)
                else:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                        break
                    except asyncio.TimeoutError:
                        pass
                backoff = min(backoff * 2.0, 30.0)

    # ── 入站消息转换与分发 ──────────────────────────────────────

    def _strip_bot_mention_from_command(self, text: str) -> str:
        """把 ``/cmd@bot_username args`` 规范化为 ``/cmd args``（支持任意空白分隔）。"""
        if not text.startswith("/") or not self._bot_username:
            return text
        match = re.match(r"^(\S+)([\s\S]*)$", text)
        if not match:
            return text
        head, tail = match.group(1), match.group(2)
        mention = f"@{self._bot_username}"
        if head.lower().endswith(mention.lower()):
            return head[: -len(mention)] + tail
        return text

    def update_to_platform_message(self, update: Dict[str, Any]) -> Optional[PlatformMessage]:
        """将 Telegram Update 对象转换为平台无关的 :class:`PlatformMessage`。"""
        message = update.get("message")
        if not isinstance(message, dict):
            return None

        sender = message.get("from")
        chat = message.get("chat")
        if not isinstance(sender, dict) or not isinstance(chat, dict):
            return None
        if sender.get("is_bot"):
            return None

        chat_type = str(chat.get("type") or "private")
        channel_type = "private" if chat_type == "private" else "group"
        channel_id = chat.get("id")
        author_id = sender.get("id")

        first_name = str(sender.get("first_name") or "").strip()
        last_name = str(sender.get("last_name") or "").strip()
        full_name = " ".join(part for part in (first_name, last_name) if part)
        author_name = full_name or str(sender.get("username") or author_id or "")

        raw_text = message.get("text")
        if raw_text is None:
            raw_text = message.get("caption") or ""
        normalized_text = self._strip_bot_mention_from_command(str(raw_text))

        segments: List[PlatformSegment] = []
        if normalized_text:
            segments.append(PlatformSegment.text(normalized_text))

        photos = message.get("photo")
        if isinstance(photos, list) and photos:
            largest = photos[-1]
            if isinstance(largest, dict) and largest.get("file_id"):
                segments.append(PlatformSegment.image(f"tg://file/{largest['file_id']}"))

        document = message.get("document")
        if isinstance(document, dict) and document.get("file_id"):
            segments.append(
                PlatformSegment(
                    type="file",
                    url=f"tg://file/{document['file_id']}",
                    filename=str(document.get("file_name") or ""),
                    extra={"file_id": document["file_id"]},
                )
            )

        voice = message.get("voice")
        if isinstance(voice, dict) and voice.get("file_id"):
            segments.append(
                PlatformSegment(
                    type="record",
                    url=f"tg://file/{voice['file_id']}",
                    extra={"file_id": voice["file_id"], "kind": "voice"},
                )
            )

        audio = message.get("audio")
        if isinstance(audio, dict) and audio.get("file_id"):
            segments.append(
                PlatformSegment(
                    type="record",
                    url=f"tg://file/{audio['file_id']}",
                    filename=str(audio.get("file_name") or ""),
                    extra={"file_id": audio["file_id"], "kind": "audio"},
                )
            )

        video = message.get("video")
        if isinstance(video, dict) and video.get("file_id"):
            segments.append(
                PlatformSegment(
                    type="video",
                    url=f"tg://file/{video['file_id']}",
                    filename=str(video.get("file_name") or ""),
                    extra={"file_id": video["file_id"]},
                )
            )

        reply_msg = message.get("reply_to_message")
        reply_to = reply_msg.get("message_id") if isinstance(reply_msg, dict) else None

        return PlatformMessage(
            platform=self.platform,
            channel_id=channel_id,
            channel_type=channel_type,
            message_id=message.get("message_id"),
            author_id=author_id,
            author_name=author_name,
            content=normalized_text,
            segments=segments,
            reply_to=reply_to,
            raw=update,
            metadata={
                "chat_type": chat_type,
                "chat_title": chat.get("title"),
                "username": sender.get("username"),
            },
        )

    async def handle_update(self, update: Dict[str, Any]) -> Any:
        """处理单条 Telegram Update 并派发给通用消息总线与插件系统。"""
        msg = self.update_to_platform_message(update)
        if msg is None:
            return None
        return await self.dispatch_incoming(msg, sender_name=msg.author_name)

    # ── 出站消息发送 ────────────────────────────────────────────

    @staticmethod
    def _is_http_url(value: str) -> bool:
        try:
            parsed = urlparse(value)
        except ValueError:
            return False
        return parsed.scheme in ("http", "https")

    def _extract_local_path(self, value: str) -> Optional[Path]:
        """解析白名单内且不超限的本地文件；非法时记录告警并返回 None。"""
        if not value or "\x00" in value:
            return None
        candidate = value[7:] if value.startswith("file://") else value
        if not _is_safe_local_file(candidate):
            if _looks_like_local_path(value):
                self.logger.warning(
                    f"[TelegramAdapter] 已拦截非法的本地文件读取请求: {value[:200]}"
                )
            return None
        try:
            resolved = Path(os.path.realpath(candidate))
            if resolved.stat().st_size > MAX_LOCAL_UPLOAD_BYTES:
                self.logger.warning(
                    f"[TelegramAdapter] 本地文件超过 {MAX_LOCAL_UPLOAD_BYTES} 字节上限，已拒绝: {resolved}"
                )
                return None
            return resolved
        except OSError as exc:
            self.logger.warning(f"[TelegramAdapter] 读取本地文件属性失败: {exc}")
            return None

    @staticmethod
    def _extract_tg_file_id(value: str) -> Optional[str]:
        if value.startswith("tg://file/"):
            return value[len("tg://file/") :]
        return None

    @staticmethod
    def _read_local_limited(path: Path) -> bytes:
        """限量读取本地文件（最多上限 + 1 字节），防止检查后被替换放大。"""
        with path.open("rb") as fp:
            data = fp.read(MAX_LOCAL_UPLOAD_BYTES + 1)
        if len(data) > MAX_LOCAL_UPLOAD_BYTES:
            raise ValueError(f"文件超过 {MAX_LOCAL_UPLOAD_BYTES} 字节上限")
        return data

    async def _send_media(
        self,
        chat_id: Any,
        method: str,
        field_name: str,
        seg: PlatformSegment,
        reply_to: Any = None,
    ) -> Any:
        media_ref = seg.url or seg.filename
        if not media_ref:
            return None

        params: Dict[str, Any] = {"chat_id": chat_id}
        reply_id = self._parse_message_id(reply_to)
        if reply_id is not None:
            params["reply_to_message_id"] = reply_id

        tg_file_id = self._extract_tg_file_id(media_ref)
        if tg_file_id:
            params[field_name] = tg_file_id
            return await self._request(method, data=params)

        if self._is_http_url(media_ref):
            params[field_name] = media_ref
            return await self._request(method, data=params)

        local_path = self._extract_local_path(media_ref)
        if local_path is not None:
            try:
                file_bytes = await asyncio.to_thread(self._read_local_limited, local_path)
            except (OSError, ValueError) as exc:
                self.logger.warning(f"[TelegramAdapter] 读取本地文件失败: {exc}")
            else:
                form_data = {k: str(v) for k, v in params.items()}
                files = {field_name: (seg.filename or local_path.name, file_bytes)}
                return await self._request(method, data=form_data, files=files)

        # 兜底：既非 URL 也非受控本地文件时降级为文本提示
        fallback: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": f"[{seg.type}: {media_ref}]",
        }
        if reply_id is not None:
            fallback["reply_to_message_id"] = reply_id
        return await self._request("sendMessage", data=fallback)

    async def send(self, target: OutboundTarget, message: Any) -> Any:
        """归一化并按能力降级后发送；长度由 send_segments 分片处理而非截断。"""
        segments = normalize_outgoing_message(message)
        if not segments:
            return None
        degrade_caps = replace(self.capabilities, max_message_length=0)
        segments = adapt_segments_to_capabilities(segments, degrade_caps)
        return await self.send_segments(target, segments)

    async def send_segments(self, target: OutboundTarget, segments: List[PlatformSegment]) -> Any:
        """发送平台无关消息段到 Telegram 目标会话。"""
        chat_id = target.channel_id
        pending_reply: List[Optional[int]] = [self._parse_message_id(target.reply_to)]
        text_buffer: List[str] = []
        last_result: Any = None

        def _take_reply() -> Optional[int]:
            """取走待引用的消息 ID，保证仅首条出站消息带引用。"""
            reply_id = pending_reply[0]
            pending_reply[0] = None
            return reply_id

        async def _flush_text() -> None:
            nonlocal last_result
            if not text_buffer:
                return
            combined = "".join(text_buffer)
            text_buffer.clear()
            if not combined:
                return
            for i in range(0, len(combined), TELEGRAM_MAX_MESSAGE_LENGTH):
                chunk = combined[i : i + TELEGRAM_MAX_MESSAGE_LENGTH]
                payload: Dict[str, Any] = {"chat_id": chat_id, "text": chunk}
                reply_id = _take_reply() if i == 0 else None
                if reply_id is not None:
                    payload["reply_to_message_id"] = reply_id
                last_result = await self._request("sendMessage", data=payload)

        for seg in segments:
            if seg.type == "text":
                text_buffer.append(seg.text_content)
            elif seg.type == "at":
                mention = seg.text_content.strip()
                extra = seg.extra or {}
                target_id = extra.get("target_id") or extra.get("user_id") or extra.get("qq")
                if not mention and target_id is not None:
                    mention = f"@{target_id}"
                elif mention and not mention.startswith("@"):
                    mention = f"@{mention}"
                text_buffer.append(mention or "@user")
            elif seg.type == "image":
                await _flush_text()
                last_result = await self._send_media(
                    chat_id, "sendPhoto", "photo", seg, reply_to=_take_reply()
                )
            elif seg.type == "video":
                await _flush_text()
                last_result = await self._send_media(
                    chat_id, "sendVideo", "video", seg, reply_to=_take_reply()
                )
            elif seg.type == "record":
                await _flush_text()
                is_audio = (seg.extra or {}).get("kind") == "audio"
                method, field = ("sendAudio", "audio") if is_audio else ("sendVoice", "voice")
                last_result = await self._send_media(
                    chat_id, method, field, seg, reply_to=_take_reply()
                )
            elif seg.type == "file":
                await _flush_text()
                last_result = await self._send_media(
                    chat_id, "sendDocument", "document", seg, reply_to=_take_reply()
                )
            else:
                if seg.text_content:
                    text_buffer.append(seg.text_content)

        await _flush_text()
        return last_result

    async def call_api(self, action: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """兼容常用 OneBot API 及原生 Telegram Bot API 方法调用。"""
        params = params or {}
        if action in ("send_group_msg", "send_private_msg"):
            field = "group_id" if action == "send_group_msg" else "user_id"
            channel_id = params.get(field)
            if channel_id is None or channel_id == "":
                raise ValueError(f"{action} 缺少目标参数 {field}")
            channel_type = "group" if action == "send_group_msg" else "private"
            return await self.send(
                OutboundTarget(self.platform, channel_id, channel_type),
                params.get("message", ""),
            )
        if action == "get_login_info":
            return {
                "user_id": self.self_id,
                "nickname": self._bot_username or self.display_name,
            }
        if action in _API_METHODS:
            return await self._request(action, data=params)
        raise AdapterCapabilityError(f"平台 {self.platform!r} 不支持 API 调用: {action}")
