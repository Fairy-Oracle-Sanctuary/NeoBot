"""
插件公共库（plugin support）。

供内置插件共享的、与具体业务无关的通用能力；不属于框架核心（core），
也不属于某个具体插件，避免各插件重复实现媒体处理、开关缓存等功能。
外部插件同样可以通过 ``neobot.plugin_support`` 使用这些无状态工具，
但进程隔离模式仅提供 ``neobot.plugin_api`` 契约，若需兼容隔离模式请在
manifest 中保持 ``inprocess`` 或自行实现等价逻辑。
"""
from __future__ import annotations

from .ffmpeg import (
    FFMPEG_SEMAPHORE_LIMIT,
    detect_vaapi,
    get_media_semaphore,
    is_ffmpeg_available,
    reset_ffmpeg_cache,
    run_ffmpeg,
)

__all__ = [
    "FFMPEG_SEMAPHORE_LIMIT",
    "detect_vaapi",
    "get_media_semaphore",
    "is_ffmpeg_available",
    "reset_ffmpeg_cache",
    "run_ffmpeg",
]
