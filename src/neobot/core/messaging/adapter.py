"""
标准化平台适配器接口（Platform Adapter Contract）。

新增平台只需实现一个 :class:`PlatformAdapter` 子类并注册到
:data:`neobot.core.messaging.registry.adapter_registry`：

- 入站：适配器把平台消息转为 :class:`PlatformMessage`，调用
  :meth:`PlatformAdapter.dispatch_incoming`，框架自动发布到消息总线并用
  :class:`CommandContext` 分发给所有兼容插件；
- 出站：实现 :meth:`PlatformAdapter.send_segments`，接收平台无关消息段列表；
  基类 :meth:`PlatformAdapter.send` 负责把插件常用的字符串 / OneBot 消息段 /
  PlatformSegment 归一化，并按 :class:`AdapterCapabilities` 对不支持的能力做降级；
- 插件通过 ``@platform_command("*")`` / ``@platform_message("*")`` 注册后，
  无需任何修改即可在新平台上运行。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar, Dict, List, Optional, Tuple

from .conversion import normalize_outgoing_message, segments_to_text
from .message import MessageSegment as PlatformSegment


class AdapterError(Exception):
    """适配器相关错误基类。"""


class AdapterNotFoundError(AdapterError):
    """请求的平台适配器未注册。"""


class AdapterCapabilityError(AdapterError):
    """适配器不支持该 API 或能力。"""


@dataclass(frozen=True)
class AdapterCapabilities:
    """适配器能力声明；基类据此对不支持的消息类型做安全降级。"""

    supports_images: bool = True
    supports_files: bool = True
    supports_voice: bool = False
    supports_forward: bool = False
    supports_mentions: bool = True
    #: 单条消息最大字符数，0 表示不限制
    max_message_length: int = 0
    #: 支持的会话类型
    channel_types: Tuple[str, ...] = ("group", "private")


@dataclass
class OutboundTarget:
    """平台无关的发送目标。"""

    platform: str
    channel_id: Any
    channel_type: str = "group"  # group | private
    reply_to: Any = None
    metadata: Dict[str, Any] = field(default_factory=dict)


def adapt_segments_to_capabilities(
    segments: List[PlatformSegment],
    capabilities: AdapterCapabilities,
) -> List[PlatformSegment]:
    """按适配器能力降级消息段（例如不支持图片时转为 ``[图片: url]`` 纯文本）。"""
    adapted: List[PlatformSegment] = []
    for seg in segments:
        if seg.type == "image" and not capabilities.supports_images:
            target = seg.url or seg.filename
            adapted.append(PlatformSegment.text(f"[图片: {target}]" if target else "[图片]"))
        elif seg.type in ("video", "file") and not capabilities.supports_files:
            adapted.append(PlatformSegment.text(f"[{seg.type}: {seg.url or seg.filename}]"))
        elif seg.type == "record" and not capabilities.supports_voice:
            adapted.append(PlatformSegment.text("[语音消息]"))
        elif seg.type == "at" and not capabilities.supports_mentions:
            adapted.append(PlatformSegment.text(seg.text_content or "@user"))
        else:
            adapted.append(seg)

    limit = capabilities.max_message_length
    if limit and limit > 0:
        remaining = limit
        truncated: List[PlatformSegment] = []
        for seg in adapted:
            if remaining <= 0:
                break
            if seg.type == "text":
                text = seg.text_content[:remaining]
                if text:
                    truncated.append(PlatformSegment.text(text))
                    remaining -= len(text)
            else:
                truncated.append(seg)
                remaining -= len(segments_to_text([seg]))
        if truncated and len(segments_to_text(truncated)) >= limit:
            last = truncated[-1]
            if last.type == "text" and last.text_content:
                truncated[-1] = PlatformSegment.text(last.text_content[:-1] + "…")
        adapted = truncated
    return adapted


class AdapterBot:
    """OneBot 风格发送句柄，把发送请求统一转发给 :class:`PlatformAdapter`。

    提供插件常用的 ``send_group_msg`` / ``send_private_msg`` / ``send`` /
    ``call_api`` / ``build_forward_node`` / ``send_forwarded_messages``，
    使同一插件函数体可以在任意平台上运行。
    """

    def __init__(self, adapter: "PlatformAdapter"):
        self.adapter = adapter

    @property
    def self_id(self) -> Any:
        return self.adapter.self_id

    def _derive_target(self, event: Any) -> OutboundTarget:
        channel_type = getattr(event, "channel_type", None)
        if channel_type is None:
            message_type = getattr(event, "message_type", "group")
            channel_type = message_type if message_type in ("group", "private") else "group"
        group_id = getattr(event, "group_id", None)
        user_id = getattr(event, "user_id", None)
        if channel_type == "group" and group_id is not None:
            return OutboundTarget(self.adapter.platform, group_id, "group")
        return OutboundTarget(self.adapter.platform, user_id, "private")

    async def send_group_msg(self, group_id: Any, message: Any, auto_escape: bool = False):
        return await self.adapter.send(
            OutboundTarget(self.adapter.platform, group_id, "group"),
            message,
        )

    async def send_private_msg(self, user_id: Any, message: Any, auto_escape: bool = False):
        return await self.adapter.send(
            OutboundTarget(self.adapter.platform, user_id, "private"),
            message,
        )

    async def send(self, event: Any, message: Any, **kwargs):
        target = self._derive_target(event)
        return await self.adapter.send(target, message)

    async def call_api(self, action: str, params: Optional[Dict[str, Any]] = None, strict: bool = False):
        return await self.adapter.call_api(action, params or {})

    def build_forward_node(self, user_id: Any, nickname: str, message: Any) -> Dict[str, Any]:
        return {
            "type": "node",
            "data": {
                "uin": user_id,
                "name": nickname,
                "content": message,
            },
        }

    async def send_forwarded_messages(self, target: Any, nodes: List[Dict[str, Any]]):
        """通用合并转发降级：把节点内容展开为普通消息发送。"""
        if isinstance(target, (int, str)):
            outbound = OutboundTarget(self.adapter.platform, target, "group")
        else:
            outbound = self._derive_target(target)
        merged: List[PlatformSegment] = []
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            data = node.get("data") if isinstance(node.get("data"), dict) else node
            content = data.get("content", "") if isinstance(data, dict) else ""
            if merged:
                merged.append(PlatformSegment.text("\n"))
            merged.extend(normalize_outgoing_message(content))
        return await self.adapter.send(outbound, merged)


class PlatformAdapter(ABC):
    """平台适配器标准接口。"""

    platform: ClassVar[str] = ""
    display_name: ClassVar[str] = ""
    capabilities: ClassVar[AdapterCapabilities] = AdapterCapabilities()

    # ── 生命周期 ────────────────────────────────────────────────

    async def start(self) -> None:
        """启动适配器（子类可覆盖并调用 super）。"""
        self._adapter_running = True

    async def stop(self) -> None:
        """停止适配器并释放资源。"""
        self._adapter_running = False

    @property
    def is_running(self) -> bool:
        return bool(getattr(self, "_adapter_running", False))

    @property
    def self_id(self) -> Any:
        """平台上的机器人自身 ID（子类应覆盖）。"""
        return getattr(self, "_self_id", 0)

    # ── 出站 ────────────────────────────────────────────────────

    @abstractmethod
    async def send_segments(self, target: OutboundTarget, segments: List[PlatformSegment]) -> Any:
        """发送平台无关消息段；子类实现平台原生发送逻辑。"""

    async def send(self, target: OutboundTarget, message: Any) -> Any:
        """归一化消息、按能力降级后发送到目标会话。"""
        segments = normalize_outgoing_message(message)
        segments = adapt_segments_to_capabilities(segments, self.capabilities)
        if not segments:
            return None
        return await self.send_segments(target, segments)

    async def call_api(self, action: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """可选：提供平台对 OneBot 风格 API 的兼容实现。"""
        raise AdapterCapabilityError(
            f"平台 {self.platform!r} 不支持 API 调用: {action}"
        )

    # ── 入站 ────────────────────────────────────────────────────

    def make_bot(self) -> Any:
        """返回给插件的发送句柄；默认是平台无关的 :class:`AdapterBot`。"""
        return AdapterBot(self)

    def create_context(self, msg, *, sender_name: str = "", bot: Any = None):
        from .context import CommandContext

        return CommandContext.from_platform_message(
            msg,
            bot if bot is not None else self.make_bot(),
            sender_name=sender_name,
        )

    async def dispatch_incoming(self, msg, *, sender_name: str = "", bot: Any = None):
        """标准入站流程：构建上下文 → 发布消息总线 → 平台感知插件分发。"""
        ctx = self.create_context(msg, sender_name=sender_name, bot=bot)
        from .bus import message_bus

        await message_bus.publish_incoming(msg)
        from ..managers.command_manager import matcher

        await matcher.handle_platform_event(ctx)
        return ctx
