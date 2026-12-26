"""早报配置读取与时间窗口判断。"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from neobot.plugin_api import global_config

from .models import (
    DEFAULT_SOURCES,
    SEND_WINDOW,
    SHANGHAI,
    NewsSource,
    Settings,
)

_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def _clamp(value, low: int, high: int, fallback: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return min(high, max(low, number))


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "Asia/Shanghai")
    except Exception:
        return SHANGHAI


def load_settings(section=None) -> Settings:
    """从配置段读早报设置。sources 为空时用内置的中新网来源。"""
    if section is None:
        try:
            section = global_config.daily_news
        except Exception:
            section = None

    raw_groups = getattr(section, "groups", []) if section is not None else []
    groups = []
    for item in raw_groups or []:
        try:
            groups.append(int(item))
        except (TypeError, ValueError):
            continue

    sources = []
    for item in getattr(section, "sources", []) or []:
        url = str(getattr(item, "url", "") or "").strip()
        category = str(getattr(item, "category", "") or "").strip().lower()
        if not url or category not in ("international", "domestic"):
            continue
        name = str(getattr(item, "name", "") or "").strip()
        sources.append(NewsSource(name, url, category))
    if not sources:
        sources = list(DEFAULT_SOURCES)

    timezone_name = str(getattr(section, "timezone", "") or "Asia/Shanghai")
    if not _valid_zone(timezone_name):
        timezone_name = "Asia/Shanghai"

    return Settings(
        enabled=bool(getattr(section, "enabled", False)) if section is not None else False,
        groups=tuple(groups),
        time=str(getattr(section, "time", "") or "08:00"),
        timezone=timezone_name,
        max_items_international=_clamp(getattr(section, "max_items_international", 8), 1, 30, 8),
        max_items_domestic=_clamp(getattr(section, "max_items_domestic", 6), 1, 30, 6),
        sources=tuple(sources),
        request_timeout=_clamp(getattr(section, "request_timeout", 12), 3, 60, 12),
        send_as_forward=bool(getattr(section, "send_as_forward", True)),
        cooldown_seconds=_clamp(getattr(section, "manual_cooldown_seconds", 600), 30, 86400, 600),
    )


def _valid_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except Exception:
        return False


def local_now(now: Optional[datetime], timezone_name: str) -> datetime:
    zone = _zone(timezone_name)
    if now is None:
        return datetime.now(zone)
    if now.tzinfo is None:
        return now.replace(tzinfo=zone)
    return now.astimezone(zone)


def parse_hhmm(text: str) -> tuple[int, int]:
    matched = _TIME_RE.fullmatch((text or "").strip())
    if not matched:
        return 8, 0
    hour, minute = int(matched.group(1)), int(matched.group(2))
    if hour > 23 or minute > 59:
        return 8, 0
    return hour, minute


def in_send_window(now: datetime, settings: Settings) -> bool:
    moment = local_now(now, settings.timezone)
    hour, minute = parse_hhmm(settings.time)
    start = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return start <= moment < start + SEND_WINDOW


