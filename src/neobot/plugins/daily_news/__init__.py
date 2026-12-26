"""每天早上的新闻早报（包结构入口：清单、生命周期与指令/群功能注册）。

目录说明：
- ``models.py``: 数据模型与常量
- ``config.py``: 配置读取与时间窗口
- ``feed.py``: RSS/Atom 抓取与解析
- ``digest.py``: 筛选、去重与排版
- ``state.py``: 运行期账本、冷却与 logger
- ``delivery.py``: 合并转发/文字投递
- ``scheduler.py``: 定时推送、手动触发与轮询循环
- ``__init__.py``: 插件清单、处理器/钩子注册与对外兼容导出
"""
from __future__ import annotations

import asyncio
from typing import Optional

from neobot.plugin_api import (
    define_plugin,
    on_shutdown,
    on_startup,
    platform_command,
)

from .config import (
    _clamp,
    _valid_zone,
    _zone,
    in_send_window,
    load_settings,
    local_now,
    parse_hhmm,
)
from .delivery import _default_sender, _feature_on, _forward_nodes, deliver
from .digest import (
    _is_fresh,
    _section_block,
    _select,
    _sort_key,
    assemble_digest,
    header_line,
    render_digest,
)
from .feed import (
    MAX_FEED_BYTES,
    MAX_REDIRECTS,
    _allowed_url,
    _local_name,
    fetch_text,
    one_line,
    parse_feed,
    parse_timestamp,
    strip_html,
    titles_similar,
)
from .models import (
    DEFAULT_LIMIT,
    DEFAULT_SOURCES,
    FOOTER,
    FRESH_WINDOW,
    SEND_WINDOW,
    SENT_TTL_SECONDS,
    SHANGHAI,
    SUMMARY_LIMIT,
    USER_AGENT,
    WEEKDAYS,
    NewsItem,
    NewsSource,
    Settings,
    _MISSING,
)
from .scheduler import _load_payloads, manual_push, scheduled_push, scheduler_loop
from .state import (
    _WARNED,
    _cooldown_key,
    _MEM_COOLDOWN,
    _MEM_SENT,
    _redis_client,
    _sent_key,
    already_sent,
    claim_sent,
    cooldown_remaining,
    logger,
    mark_cooldown,
    release_sent,
    reset_runtime_state,
    warn_once,
)

__all__ = [
    "DEFAULT_LIMIT",
    "DEFAULT_SOURCES",
    "FOOTER",
    "FRESH_WINDOW",
    "MAX_FEED_BYTES",
    "MAX_REDIRECTS",
    "NewsItem",
    "NewsSource",
    "SEND_WINDOW",
    "SENT_TTL_SECONDS",
    "SHANGHAI",
    "SUMMARY_LIMIT",
    "Settings",
    "USER_AGENT",
    "WEEKDAYS",
    "_MEM_COOLDOWN",
    "_MEM_SENT",
    "_MISSING",
    "_WARNED",
    "_allowed_url",
    "_clamp",
    "_cooldown_key",
    "_default_sender",
    "_feature_on",
    "_forward_nodes",
    "_is_fresh",
    "_load_payloads",
    "_local_name",
    "_redis_client",
    "_section_block",
    "_select",
    "_sent_key",
    "_sort_key",
    "_valid_zone",
    "_zone",
    "already_sent",
    "assemble_digest",
    "claim_sent",
    "cooldown_remaining",
    "deliver",
    "fetch_text",
    "handle_daily_news",
    "header_line",
    "in_send_window",
    "load_settings",
    "local_now",
    "logger",
    "manual_push",
    "mark_cooldown",
    "one_line",
    "parse_feed",
    "parse_hhmm",
    "parse_timestamp",
    "plugin_manifest",
    "release_sent",
    "render_digest",
    "reset_runtime_state",
    "scheduled_push",
    "start_daily_news",
    "stop_daily_news",
    "strip_html",
    "titles_similar",
    "warn_once",
]

plugin_manifest = define_plugin(
    name="daily_news",
    description="每天早上把国际快讯和时事新闻送到指定群",
    usage="/早报 - 查看今天的早报（仅配置里的指定群，大约 10 分钟一次）",
    version="0.1.0",
)

_task: Optional[asyncio.Task] = None


def _register_group_feature() -> None:
    try:
        from neobot.plugins import group_manage
    except Exception:
        return
    group_manage.FEATURES.setdefault("daily_news", "早报")
    group_manage.FEATURE_ALIASES.setdefault("早报", "daily_news")
    group_manage.FEATURE_ALIASES.setdefault("日报", "daily_news")


_register_group_feature()


@platform_command(["qq"], "早报")
async def handle_daily_news(bot, event, args):
    await manual_push(bot, event)


@on_startup
async def start_daily_news() -> None:
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(scheduler_loop())
    logger.info("[早报] 已开始留意早上八点")


@on_shutdown
async def stop_daily_news() -> None:
    global _task
    task = _task
    _task = None
    if task is not None:
        task.cancel()
