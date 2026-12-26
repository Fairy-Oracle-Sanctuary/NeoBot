"""Twitter API 访问：复用 aiohttp 会话、获取推文、逐跳解析 t.co 短链。"""
from __future__ import annotations

import asyncio
import sys
from typing import Optional
from urllib.parse import urljoin

import aiohttp

from .constants import API_BASE, REQUEST_TIMEOUT, _USER_AGENT
from .state import logger

# 共享 aiohttp 会话
_session: Optional[aiohttp.ClientSession] = None


def _pkg():
    return sys.modules[__package__]


async def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            headers={
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
            },
            # 走系统代理环境变量（neobot 服务已注入 http_proxy 指向 mihomo）
            trust_env=True,
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
        )
    return _session


async def fetch_tweet(tweet_id: str) -> Optional[dict]:
    """
    通过 FixTweet API 获取推文数据。

    Returns:
        API 返回的完整 JSON；网络错误/非 JSON 响应返回 None。
    """
    url = f"{API_BASE}/status/{tweet_id}"
    try:
        session = await _pkg()._get_session()
        async with session.get(url) as response:
            try:
                return await response.json(content_type=None)
            except (ValueError, aiohttp.ClientError) as e:
                logger.error(f"[TwitterParser] API 响应解析失败: {type(e).__name__}: {e}")
                return None
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.error(f"[TwitterParser] 请求 FixTweet API 失败: {type(e).__name__}: {e}")
        return None
    except Exception as e:
        logger.error(f"[TwitterParser] 获取推文异常: {type(e).__name__}: {e}")
        return None


async def resolve_short_url(url: str) -> Optional[str]:
    """手动跟随 t.co 短链跳转（逐跳 SSRF 校验），返回最终 URL。"""
    try:
        pkg = _pkg()
        if not pkg.input_validator.validate_http_url(url, fail_closed_on_dns_error=True):
            logger.warning(f"[TwitterParser] 拒绝不安全的短链: {url[:120]}")
            return None
        session = await pkg._get_session()
        current_url = url
        max_redirects = 5
        for _ in range(max_redirects + 1):
            async with session.get(
                current_url,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        return None
                    next_url = urljoin(current_url, location)
                    if not pkg.input_validator.validate_http_url(
                        next_url, fail_closed_on_dns_error=True
                    ):
                        logger.warning(
                            f"[TwitterParser] 拒绝短链重定向到不安全地址: {next_url[:120]}"
                        )
                        return None
                    current_url = next_url
                    continue
                final_url = str(response.url)
                return final_url if final_url != url else None
        logger.warning(f"[TwitterParser] 短链重定向次数超过上限: {url[:120]}")
        return None
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.error(f"[TwitterParser] 短链解析失败: {type(e).__name__}: {e}")
        return None
    except Exception as e:
        logger.error(f"[TwitterParser] 短链解析异常: {type(e).__name__}: {e}")
        return None

