"""早报数据模型与常量（无 I/O，供配置/抓取/排版/调度共享）。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
FRESH_WINDOW = timedelta(hours=30)
SEND_WINDOW = timedelta(minutes=10)
SENT_TTL_SECONDS = 3 * 86400
SUMMARY_LIMIT = 56
DEFAULT_LIMIT = 1800
FOOTER = "今天先看到这里，慢慢看就好。"
WEEKDAYS = "一二三四五六日"
USER_AGENT = "NeoBot/1.0 (QQ group morning digest)"
_MISSING = object()


@dataclass(frozen=True)
class NewsSource:
    name: str
    url: str
    category: str


# 2026-11-12 实际抓过：这三条是当天的条目，而且能被解析。
# 人民网 world/politics 能打开，但停在 2025-06。
# 新华网 world/politics 能打开，但停在 2022，且没有日期。所以不放进默认列表。
DEFAULT_SOURCES = (
    NewsSource("中新网国际", "https://www.chinanews.com.cn/rss/world.xml", "international"),
    NewsSource("中新网国内", "https://www.chinanews.com.cn/rss/china.xml", "domestic"),
    NewsSource("中新网社会", "https://www.chinanews.com.cn/rss/society.xml", "domestic"),
)


@dataclass(frozen=True)
class Settings:
    enabled: bool
    groups: tuple[int, ...]
    time: str
    timezone: str
    max_items_international: int
    max_items_domestic: int
    sources: tuple[NewsSource, ...]
    request_timeout: int
    send_as_forward: bool
    cooldown_seconds: int


@dataclass
class NewsItem:
    title: str
    link: str
    summary: str
    published: Optional[datetime]
    source_name: str
