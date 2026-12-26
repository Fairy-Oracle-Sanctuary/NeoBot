"""早报 RSS/Atom 抓取与解析（安全 HTTP、XML 防实体扩展、HTML 清洗）。"""
from __future__ import annotations

import html
import re
from datetime import datetime
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from typing import Optional
from urllib.parse import urljoin
from xml.etree import ElementTree

import aiohttp

from neobot.plugin_api import input_validator

from .models import NewsItem, SUMMARY_LIMIT, USER_AGENT
from .state import logger

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_XML_UNSAFE_DECL_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def strip_html(text: str) -> str:
    cleaned = _TAG_RE.sub(" ", text or "")
    cleaned = html.unescape(cleaned)
    cleaned = cleaned.replace("\xa0", " ").replace("\u3000", " ")
    return _WS_RE.sub(" ", cleaned).strip()


def one_line(text: str, limit: int = SUMMARY_LIMIT) -> str:
    cleaned = strip_html(text)
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit].rstrip() + "…"


def _normalize(title: str) -> str:
    return _PUNCT_RE.sub("", strip_html(title)).lower()


def titles_similar(left: str, right: str, threshold: float = 0.72) -> bool:
    a, b = _normalize(left), _normalize(right)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        short, long = sorted((a, b), key=len)
        if a == b or (len(short) >= 6 and len(short) / len(long) >= 0.6):
            return True
    return SequenceMatcher(None, a, b).ratio() >= threshold


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(element, name: str) -> str:
    for child in list(element):
        if _local_name(child.tag) == name:
            return "".join(child.itertext()).strip()
    return ""


def _link_of(element) -> str:
    for child in list(element):
        if _local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        if href:
            return href
        if child.text and child.text.strip():
            return child.text.strip()
    return ""


def parse_timestamp(text: str) -> Optional[datetime]:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
        if parsed is not None:
            return parsed
    except (TypeError, ValueError, IndexError, OverflowError):
        pass
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_feed(xml_text: str) -> list[NewsItem]:
    if not isinstance(xml_text, str) or "<" not in xml_text:
        return []
    if _XML_UNSAFE_DECL_RE.search(xml_text):
        logger.warning("RSS XML 包含 DOCTYPE/ENTITY 声明，已拒绝解析")
        return []
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return []
    items = []
    for element in root.iter():
        if _local_name(element.tag) not in ("item", "entry"):
            continue
        title = strip_html(_child_text(element, "title"))
        if not title:
            continue
        summary = (
            _child_text(element, "description")
            or _child_text(element, "summary")
            or _child_text(element, "content")
        )
        published = parse_timestamp(
            _child_text(element, "pubDate")
            or _child_text(element, "updated")
            or _child_text(element, "published")
        )
        items.append(NewsItem(title, _link_of(element), summary, published, ""))
    return items




MAX_REDIRECTS = 5
MAX_FEED_BYTES = 5 * 1024 * 1024  # 5 MiB


def _allowed_url(url: str) -> bool:
    return input_validator.validate_http_url(url)


async def fetch_text(url: str, timeout: int) -> str:
    if not input_validator.validate_http_url(url, fail_closed_on_dns_error=True):
        raise RuntimeError("unsupported or unsafe url")
    client_timeout = aiohttp.ClientTimeout(total=max(3, int(timeout)))
    headers = {"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/xml, text/xml, */*"}
    current_url = url
    async with aiohttp.ClientSession(timeout=client_timeout, headers=headers) as session:
        for _ in range(MAX_REDIRECTS + 1):
            async with session.get(current_url, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        raise RuntimeError("redirect without location")
                    next_url = urljoin(current_url, location)
                    if not input_validator.validate_http_url(next_url, fail_closed_on_dns_error=True):
                        raise RuntimeError("unsafe redirect target")
                    current_url = next_url
                    continue
                if response.status >= 400:
                    raise RuntimeError(f"http {response.status}")
                raw = await response.content.read(MAX_FEED_BYTES + 1)
                if len(raw) > MAX_FEED_BYTES:
                    raise RuntimeError("feed response too large")
                encoding = response.charset or "utf-8"
                return raw.decode(encoding, errors="replace")
        raise RuntimeError("too many redirects")
