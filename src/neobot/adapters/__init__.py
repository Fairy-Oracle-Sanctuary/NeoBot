"""
NEO Bot Adapters Package

适配器模块，用于连接不同的平台（如 Discord）或提供调试接口（CLI）。
"""

try:
    from .discord_adapter import DiscordAdapter
except ImportError:
    DiscordAdapter = None  # Discord 依赖可能未安装，容错处理

try:
    from .telegram_adapter import TelegramAdapter
except ImportError:
    TelegramAdapter = None  # Telegram 依赖异常时容错

from neobot.core.messaging.adapter import (
    AdapterBot,
    AdapterCapabilities,
    AdapterError,
    OutboundTarget,
    PlatformAdapter,
)
from neobot.core.messaging.registry import AdapterRegistry, adapter_registry, register_adapter

from .cli_adapter import CLIAdapter, MockBot, CLIDebugger
from .onebot_adapter import OneBotAdapter

try:
    from .mcc_adapter import mcc as mcc_adapter
except ImportError:
    mcc_adapter = None  # MCC 适配器依赖异常时容错

__all__ = [
    "PlatformAdapter",
    "AdapterCapabilities",
    "AdapterBot",
    "AdapterError",
    "OutboundTarget",
    "AdapterRegistry",
    "adapter_registry",
    "register_adapter",
    "OneBotAdapter",
    "CLIAdapter",
    "DiscordAdapter",
    "TelegramAdapter",
    "MockBot",
    "CLIDebugger",
    "mcc_adapter",
]
