"""平台适配器注册表。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .adapter import (
    AdapterNotFoundError,
    OutboundTarget,
    PlatformAdapter,
)


class AdapterRegistry:
    """管理已注册的平台适配器，供跨平台发送与新平台接入使用。"""

    def __init__(self) -> None:
        self._adapters: Dict[str, PlatformAdapter] = {}

    @staticmethod
    def _normalize(platform: str) -> str:
        return str(platform or "").strip().lower()

    def register(
        self,
        adapter: PlatformAdapter,
        *,
        replace: bool = False,
    ) -> PlatformAdapter:
        if not isinstance(adapter, PlatformAdapter):
            raise TypeError("adapter 必须是 PlatformAdapter 实例")
        platform = self._normalize(getattr(adapter, "platform", ""))
        if not platform or platform == "*":
            raise ValueError("适配器必须声明具体的 platform 名称")
        if platform in self._adapters and not replace:
            raise ValueError(f"平台适配器已注册: {platform}")
        self._adapters[platform] = adapter
        return adapter

    def unregister(self, adapter_or_platform: Any) -> None:
        if isinstance(adapter_or_platform, str):
            self._adapters.pop(self._normalize(adapter_or_platform), None)
            return
        platform = self._normalize(getattr(adapter_or_platform, "platform", ""))
        if self._adapters.get(platform) is adapter_or_platform:
            self._adapters.pop(platform, None)

    def get(self, platform: str) -> Optional[PlatformAdapter]:
        return self._adapters.get(self._normalize(platform))

    def require(self, platform: str) -> PlatformAdapter:
        adapter = self.get(platform)
        if adapter is None:
            raise AdapterNotFoundError(f"平台适配器未注册: {platform}")
        return adapter

    def platforms(self) -> List[str]:
        return sorted(self._adapters)

    def capabilities(self, platform: str):
        return self.require(platform).capabilities

    def clear(self) -> None:
        self._adapters.clear()

    async def send(
        self,
        platform: str,
        channel_id: Any,
        message: Any,
        *,
        channel_type: str = "group",
        reply_to: Any = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """向指定平台发送消息（跨平台发送统一入口）。"""
        adapter = self.require(platform)
        target = OutboundTarget(
            platform=self._normalize(platform),
            channel_id=channel_id,
            channel_type=channel_type,
            reply_to=reply_to,
            metadata=dict(metadata or {}),
        )
        return await adapter.send(target, message)


adapter_registry = AdapterRegistry()


def register_adapter(adapter: PlatformAdapter, *, replace: bool = False) -> PlatformAdapter:
    """便捷函数：把适配器注册到全局注册表。"""
    return adapter_registry.register(adapter, replace=replace)
