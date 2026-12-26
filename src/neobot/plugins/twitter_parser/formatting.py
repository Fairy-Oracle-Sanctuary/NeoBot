"""Twitter 推文格式化与媒体提取（纯函数，无 I/O）。"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from neobot.models.events.message import MessageEvent

from .constants import STATUS_URL_RE, TCO_URL_RE


def _fmt_num(value) -> str:
    """数字格式化为可读形式（1.2万）。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(n) < 10000:
        return str(n)
    return f"{n / 10000:.1f}万"


def _format_created_at(created_at: Optional[str]) -> str:
    """把 "Tue Feb 15 21:21:13 +0000 2022" 格式化为 "2022-02-15 21:21"。"""
    if not created_at:
        return ""
    try:
        dt = datetime.strptime(created_at.strip(), "%a %b %d %H:%M:%S %z %Y")
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return created_at


def _build_tweet_card(tweet: dict, avg_line: str = "") -> str:
    """构建推文文本卡片（avg_line: 平均解析时长行，可选）。"""
    author = tweet.get("author") or {}
    name = author.get("name") or "未知用户"
    screen_name = author.get("screen_name") or "unknown"
    text = (tweet.get("text") or "").strip() or "（无文字内容）"
    if len(text) > 500:
        text = text[:500] + "…"

    lines = [
        "🐦 推特解析",
        "━━━━━━━━━━━━━━━━",
        f"👤 {name} @{screen_name}",
        "━━━━━━━━━━━━━━━━",
        text,
    ]

    if tweet.get("possibly_sensitive"):
        lines.append("")
        lines.append("⚠️ 可能包含敏感内容")

    lines.append("━━━━━━━━━━━━━━━━")
    stats = []
    if tweet.get("likes") is not None:
        stats.append(f"❤️ {_fmt_num(tweet['likes'])}")
    if tweet.get("retweets") is not None:
        stats.append(f"🔁 {_fmt_num(tweet['retweets'])}")
    if tweet.get("replies") is not None:
        stats.append(f"💬 {_fmt_num(tweet['replies'])}")
    if tweet.get("views") is not None:
        stats.append(f"👀 {_fmt_num(tweet['views'])}")
    if stats:
        lines.append("  ".join(stats))

    created = _format_created_at(tweet.get("created_at"))
    if created:
        lines.append(f"🕐 {created} (UTC)")
    if avg_line:
        lines.append(avg_line.strip())
    if tweet.get("url"):
        lines.append(f"🔗 {tweet['url']}")
    return "\n".join(lines)


def _collect_media(tweet: dict) -> Tuple[List[str], List[str]]:
    """
    提取推文媒体。

    Returns:
        (图片URL列表, 视频URL列表)
    """
    media = tweet.get("media") or {}
    photos: List[str] = []
    videos: List[str] = []

    for item in media.get("all") or []:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type", "")
        url = item.get("url") or ""
        if not url:
            continue
        if item_type == "photo":
            photos.append(url)
        elif item_type in ("video", "gif"):
            videos.append(url)

    # 兼容旧版/缺失 all 字段的响应
    if not photos:
        photos = [
            p.get("url", "")
            for p in (media.get("photos") or [])
            if isinstance(p, dict) and p.get("url")
        ]
    if not videos:
        videos = [
            v.get("url", "")
            for v in (media.get("videos") or [])
            if isinstance(v, dict) and v.get("url")
        ]

    return photos, videos



def _extract_share_text(event: MessageEvent) -> str:
    """从触发解析的消息中提取分享文字（去掉链接与空白）。"""
    raw = event.raw_message or ""
    text = re.sub(STATUS_URL_RE, " ", raw)
    text = re.sub(TCO_URL_RE, " ", text)
    text = re.sub(r"https?://\S+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _sender_identity(event: MessageEvent) -> Tuple[int, str]:
    """聊天记录节点的身份：取触发解析的人的 QQ 号与昵称。"""
    qq = int(getattr(event, "user_id", 0) or 0)
    nickname = ""
    sender = getattr(event, "sender", None)
    if sender is not None:
        nickname = getattr(sender, "nickname", "") or ""
    return qq, (nickname or "推特解析")


