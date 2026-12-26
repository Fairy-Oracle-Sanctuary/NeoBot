"""E-Hentai API 访问与图片下载（会话复用、章节遍历、受限并发）。"""
from __future__ import annotations

import asyncio
import math
from typing import List, Optional

import aiohttp

from .config import _get_config
from .state import logger

# 共享 aiohttp 会话
_session: Optional[aiohttp.ClientSession] = None


async def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _, timeout, _ = _get_config()
        _session = aiohttp.ClientSession(
            # 走系统代理环境变量（生产已注入 http_proxy 指向 mihomo）
            trust_env=True,
            timeout=aiohttp.ClientTimeout(total=timeout),
        )
    return _session


async def fetch_comic_info(comic_id: str) -> Optional[dict]:
    """
    获取画廊详情（标题/页数/评分/封面/标签）。

    Args:
        comic_id: 画廊 ID，格式 `gid_token`（如 3645215_4db836130d）

    Returns:
        画廊信息字典；失败返回 None。
    """
    api_base, _, cookie = _get_config()
    url = f"{api_base}/comic/{comic_id}"
    headers = {}
    if cookie:
        headers["Cookie"] = cookie
    try:
        session = await _get_session()
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as response:
            if response.status != 200:
                logger.error(f"[EhentaiParser] 获取画廊详情失败 HTTP {response.status}: {comic_id}")
                return None
            data = await response.json(content_type=None)
            if not data or not data.get("name"):
                return None
            return data
    except Exception as e:
        logger.error(f"[EhentaiParser] 获取画廊详情异常: {type(e).__name__}: {e}")
        return None


async def fetch_photo_chapter(comic_id: str, chapter: int) -> Optional[List[str]]:
    """
    获取画廊某一虚拟章节的图片代理 URL 列表。

    Args:
        comic_id: 画廊 ID（gid_token）
        chapter: 虚拟章节编号（从 1 开始，每 20 张一章）

    Returns:
        图片 URL 列表；失败返回 None。
    """
    api_base, _, cookie = _get_config()
    url = f"{api_base}/photo/{comic_id}/{chapter}"
    headers = {}
    if cookie:
        headers["Cookie"] = cookie
    try:
        session = await _get_session()
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as response:
            if response.status != 200:
                logger.error(f"[EhentaiParser] 获取章节图片失败 HTTP {response.status}: {comic_id}/{chapter}")
                return None
            data = await response.json(content_type=None)
            if not data or not data.get("images"):
                return None
            return [img.get("url", "") for img in data["images"] if img.get("url")]
    except Exception as e:
        logger.error(f"[EhentaiParser] 获取章节图片异常: {type(e).__name__}: {e}")
        return None


async def collect_all_image_urls(comic_id: str, info: dict) -> Optional[List[str]]:
    """
    遍历所有虚拟章节，收集画廊全部图片的代理 URL。

    Args:
        comic_id: 画廊 ID（gid_token）
        info: fetch_comic_info 返回的详情

    Returns:
        全部图片 URL 列表（按章节顺序）；失败返回 None。
    """
    page_count = info.get("page_count") or 0
    total_chapters = info.get("total_chapters") or max(1, math.ceil(page_count / 20))
    if total_chapters <= 0:
        return None

    urls: List[str] = []
    for chapter in range(1, total_chapters + 1):
        chapter_urls = await fetch_photo_chapter(comic_id, chapter)
        if chapter_urls:
            urls.extend(chapter_urls)
        else:
            logger.warning(f"[EhentaiParser] 章节 {chapter}/{total_chapters} 获取失败，跳过")
        # 章节间轻微间隔，避免压垮代理服务
        await asyncio.sleep(0.2)

    return urls or None


async def _download_one_image(session: aiohttp.ClientSession, url: str, sem: asyncio.Semaphore) -> Optional[bytes]:
    """下载单张图片（并发受限），失败返回 None。"""
    async with sem:
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as response:
                if response.status != 200:
                    return None
                return await response.read()
        except Exception as e:
            logger.debug(f"[EhentaiParser] 图片下载失败: {type(e).__name__}: {e}")
            return None


