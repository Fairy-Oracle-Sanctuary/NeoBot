"""OneBot v11 (QQ) 适配器：把现有 WebSocket/Bot 封装为标准 PlatformAdapter。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from neobot.core.messaging.adapter import (
    AdapterCapabilities,
    OutboundTarget,
    PlatformAdapter,
)
from neobot.core.messaging.conversion import platform_segments_to_onebot
from neobot.core.messaging.message import MessageSegment as PlatformSegment
from neobot.core.messaging.registry import adapter_registry
from neobot.models.message import MessageSegment as OneBotMessageSegment


class OneBotAdapter(PlatformAdapter):
    """QQ（OneBot v11）平台适配器，复用现有 ``WS`` / ``Bot`` 实现。"""

    platform = "qq"
    display_name = "QQ (OneBot v11)"
    capabilities = AdapterCapabilities(
        supports_images=True,
        supports_files=True,
        supports_voice=True,
        supports_forward=True,
        supports_mentions=True,
    )

    def __init__(self, ws: Any, *, register: bool = True) -> None:
        super().__init__()
        self._ws = ws
        self._adapter_running = True
        if register:
            adapter_registry.register(self, replace=True)

    @property
    def self_id(self) -> Any:
        return getattr(self._ws, "self_id", 0) or 0

    @property
    def is_running(self) -> bool:
        return bool(self._adapter_running and getattr(self._ws, "bot", None) is not None)

    async def stop(self) -> None:
        self._adapter_running = False
        close = getattr(self._ws, "close", None)
        if callable(close):
            await close()

    def make_bot(self) -> Any:
        bot = getattr(self._ws, "bot", None)
        if bot is not None:
            return bot
        return super().make_bot()

    async def send_segments(
        self,
        target: OutboundTarget,
        segments: List[PlatformSegment],
    ) -> Any:
        message: Any = platform_segments_to_onebot(segments)
        if target.reply_to is not None:
            message = [
                OneBotMessageSegment(type="reply", data={"id": str(target.reply_to)}),
                *message,
            ]
        if target.channel_type == "private":
            action = "send_private_msg"
            params: Dict[str, Any] = {"user_id": target.channel_id, "message": message}
        else:
            action = "send_group_msg"
            params = {"group_id": target.channel_id, "message": message}
        if "no_mirror" in target.metadata:
            params["_no_mirror"] = bool(target.metadata.get("no_mirror"))
        return await self._ws.call_api(action, params)

    async def call_api(self, action: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return await self._ws.call_api(action, params or {})
