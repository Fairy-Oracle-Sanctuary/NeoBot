"""早报条目筛选、去重与正文排版。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from .config import local_now
from .feed import _normalize, one_line, parse_feed, titles_similar
from .models import (
    DEFAULT_LIMIT,
    FOOTER,
    FRESH_WINDOW,
    SHANGHAI,
    WEEKDAYS,
    NewsItem,
    NewsSource,
    Settings,
)


def _is_fresh(published: Optional[datetime], now: datetime) -> bool:
    if published is None:
        return True
    moment = published if published.tzinfo else published.replace(tzinfo=now.tzinfo or SHANGHAI)
    moment = moment.astimezone(now.tzinfo or SHANGHAI)
    if moment - now > timedelta(hours=6):
        return False
    return now - moment <= FRESH_WINDOW


def _sort_key(item: NewsItem) -> datetime:
    if item.published is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if item.published.tzinfo is None:
        return item.published.replace(tzinfo=timezone.utc)
    return item.published


def _select(buckets: dict[str, list[NewsItem]], settings: Settings) -> dict[str, list[NewsItem]]:
    limits = {
        "international": settings.max_items_international,
        "domestic": settings.max_items_domestic,
    }
    chosen = {"international": [], "domestic": []}
    seen: list[str] = []
    for category in ("international", "domestic"):
        ordered = sorted(buckets.get(category, []), key=_sort_key, reverse=True)
        for item in ordered:
            if len(chosen[category]) >= limits[category]:
                break
            if any(titles_similar(item.title, previous) for previous in seen):
                continue
            chosen[category].append(item)
            seen.append(item.title)
    return chosen


def header_line(day) -> str:
    return f"📰 卡尔戈洛早报 · {day.isoformat()} 周{WEEKDAYS[day.weekday()]}"


def _section_block(title: str, items: list[NewsItem]) -> str:
    if not items:
        return f"{title}\n暂无新条目。"
    lines = [title]
    for index, item in enumerate(items, 1):
        lines.append(f"{index}. {item.title}")
        summary = one_line(item.summary)
        if summary and _normalize(summary) != _normalize(item.title):
            lines.append(f"   {summary}")
        if item.link:
            credit = f"{item.source_name} {item.link}".strip()
            lines.append(f"   {credit}")
    return "\n".join(lines)


def render_digest(day, international: list[NewsItem], domestic: list[NewsItem], limit: int = DEFAULT_LIMIT) -> str:
    international = list(international)
    domestic = list(domestic)
    header = header_line(day)
    while True:
        parts = [
            header,
            _section_block("国际快讯", international),
            _section_block("时事新闻", domestic),
            FOOTER,
        ]
        text = "\n\n".join(parts)
        if len(text) <= limit or (not international and not domestic):
            if len(text) <= limit:
                return text
            return text[:limit]
        if domestic:
            domestic.pop()
        else:
            international.pop()


def assemble_digest(settings: Settings, payloads, now: datetime, limit: int = DEFAULT_LIMIT) -> Optional[str]:
    moment = local_now(now, settings.timezone)
    buckets = {"international": [], "domestic": []}
    for source, payload in payloads:
        if not isinstance(source, NewsSource) or source.category not in buckets:
            continue
        if isinstance(payload, Exception) or not isinstance(payload, str):
            continue
        for item in parse_feed(payload):
            if not _is_fresh(item.published, moment):
                continue
            buckets[source.category].append(
                NewsItem(item.title, item.link, item.summary, item.published, source.name)
            )
    chosen = _select(buckets, settings)
    if not chosen["international"] and not chosen["domestic"]:
        return None
    return render_digest(moment.date(), chosen["international"], chosen["domestic"], limit)


