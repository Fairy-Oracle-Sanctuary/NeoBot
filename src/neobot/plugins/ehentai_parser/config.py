"""E-Hentai 解析插件配置读取。"""
from __future__ import annotations

from typing import Tuple

from neobot.plugin_api import global_config

from .constants import DEFAULT_API_BASE, DEFAULT_TIMEOUT
from .state import logger


def _get_config() -> Tuple[str, int, str]:
    """
    读取 [ehentai] 配置块（延迟 import，避免模块加载时解析全局配置）。

    Returns:
        (api_base, timeout, cookie)
    """
    try:
        cfg = global_config.ehentai
        return (
            (cfg.api_base or DEFAULT_API_BASE).rstrip("/"),
            cfg.timeout or DEFAULT_TIMEOUT,
            (cfg.cookie or "").strip(),
        )
    except Exception as e:
        logger.debug(f"[EhentaiParser] 读取配置失败，使用默认值: {type(e).__name__}: {e}")
        return DEFAULT_API_BASE, DEFAULT_TIMEOUT, ""
