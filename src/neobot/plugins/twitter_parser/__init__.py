# -*- coding: utf-8 -*-
"""推特/X 链接解析插件（包结构入口：事件处理与内容发送编排）。

目录说明：
- ``constants.py``: 常量与正则
- ``state.py``: 分作用域开关与错误提示冷却
- ``api.py``: FixTweet API 请求与 t.co 短链解析
- ``formatting.py``: 推文卡片/媒体提取等纯函数
- ``watermark.py``: ffmpeg 水印处理
- ``__init__.py``: 插件清单、事件/指令处理器与发送编排（兼容旧模块导出 API）

功能：
- 管理员通过 `/推特解析 开启|关闭|状态` 控制解析功能的开关（状态持久化到 Redis）
- 开启后自动解析群聊/私聊中的 twitter.com / x.com 推文链接（含 t.co 短链）
- `/推特 <链接>` 手动解析

数据源：FixTweet (fxtwitter) 公开 API，无需 API Key / SDK。
接口：GET https://api.fxtwitter.com/status/<tweet_id>
"""
import asyncio
import time
from typing import Dict, List

from neobot.plugin_api import (
    Permission,
    define_plugin,
    download_to_local,
    get_local_file_server,
    input_validator,
    platform_command,
    platform_message,
    redis_manager,
)
from neobot.models.events.message import MessageEvent
from neobot.models.message import MessageSegment
from neobot.plugin_support.ffmpeg import (
    detect_vaapi,
    get_media_semaphore,
    is_ffmpeg_available,
)

from .constants import (
    API_BASE,
    REQUEST_TIMEOUT,
    REDIS_KEY,
    STATUS_URL_RE,
    TCO_URL_RE,
    VAAPI_DEVICE,
    _ERROR_COOLDOWN_SECONDS,
    _FFMPEG_TIMEOUT,
    _MAX_ENABLED_SCOPES,
    _MAX_PROCESSED,
    _TWIMG_HEADERS,
    _USER_AGENT,
    _WATERMARK_TITLE_WORDS,
)
from .state import (
    _enabled_map,
    _error_reply_cooldown,
    _load_enabled,
    _scope_key,
    _set_enabled,
    is_enabled_for,
    logger,
    reply_with_error_cooldown,
)
from .formatting import (
    _build_tweet_card,
    _collect_media,
    _extract_share_text,
    _fmt_num,
    _format_created_at,
    _sender_identity,
)
from .api import (
    _get_session,
    fetch_tweet,
    resolve_short_url,
)
from .watermark import (
    _build_watermark_filter,
    _random_meta_time,
    _random_meta_title,
    _watermark_image,
    _watermark_video,
)

__all__ = [
    "API_BASE",
    "FFMPEG_AVAILABLE",
    "REDIS_KEY",
    "REQUEST_TIMEOUT",
    "STATUS_URL_RE",
    "TCO_URL_RE",
    "VAAPI_AVAILABLE",
    "VAAPI_DEVICE",
    "_ERROR_COOLDOWN_SECONDS",
    "_FFMPEG_TIMEOUT",
    "_MAX_ENABLED_SCOPES",
    "_MAX_PROCESSED",
    "_MEDIA_SEMAPHORE",
    "_TWIMG_HEADERS",
    "_USER_AGENT",
    "_WATERMARK_TITLE_WORDS",
    "_build_tweet_card",
    "_build_watermark_filter",
    "_collect_media",
    "_download_media_urls",
    "_enabled_map",
    "_random_meta_time",
    "_random_meta_title",
    "get_local_file_server",
    "input_validator",
    "redis_manager",
    "_error_reply_cooldown",
    "_extract_share_text",
    "_fmt_num",
    "_format_created_at",
    "_get_event_target",
    "_get_session",
    "_handle_tweet_url",
    "_is_duplicate_message",
    "_load_enabled",
    "_react_ok",
    "_scope_key",
    "_send_media",
    "_send_sensitive_media",
    "_send_tweet",
    "_sender_identity",
    "_set_enabled",
    "_watermark_image",
    "_watermark_video",
    "fetch_tweet",
    "handle_twitter_command",
    "handle_twitter_links",
    "handle_twitter_toggle",
    "is_enabled_for",
    "logger",
    "plugin_manifest",
    "process_tweet",
    "reply_with_error_cooldown",
    "resolve_short_url",
]

plugin_manifest = define_plugin(
    name="twitter_parser",
    description="解析 Twitter/X 链接（需管理员开启，数据源 fxtwitter 无需 API Key）",
    usage="/推特解析 开启|关闭|状态 （管理员）\n"
        "/推特 <链接> 手动解析\n"
        "开启后自动解析 twitter.com / x.com / t.co 链接",
)

# ffmpeg 可用性与 VAAPI 检测（公共库缓存探测结果）
FFMPEG_AVAILABLE = is_ffmpeg_available(
    logger=logger,
    missing_message="[TwitterParser] ffmpeg 未安装，视频将不带水印原样发送",
)
VAAPI_AVAILABLE = detect_vaapi(
    VAAPI_DEVICE,
    ffmpeg_available=FFMPEG_AVAILABLE,
    logger=logger,
    label="TwitterParser",
)
# 进程级共享媒体处理信号量（兼容旧属性名；实际由 run_ffmpeg 使用）
_MEDIA_SEMAPHORE = get_media_semaphore()

# 自动解析的消息去重（message_id -> 处理时间）
_processed_messages: Dict[int, float] = {}


async def _send_media(event: MessageEvent, photos: List[str], videos: List[str]):
    """
    下载富媒体并发送：图片/视频先由机器人下载到本地文件服务器，
    NapCat 只需从 127.0.0.1 拉取，不再依赖外网直连。
    下载失败时回退为原始链接（NapCat 侧代理可兜底）。
    """
    if photos:
        media_urls = await _download_media_urls(photos[:4], timeout=60)
        # 图片默认也打时间戳水印（与视频水印视觉对齐，改变文件指纹）。
        # 注意：必须传原始 twimg URL 而非本地中转 URL（download_file 的
        # SSRF 校验会拒绝 127.0.0.1 回环地址）；水印失败时回退本地 URL。
        watermarked = []
        for i, original_url in enumerate(photos[:4]):
            wm_url = await _watermark_image(original_url)
            watermarked.append(wm_url if wm_url else media_urls[i])
        image_segments = [MessageSegment.image(url) for url in watermarked]
        try:
            await event.reply(image_segments)
        except Exception as e:
            logger.error(f"[TwitterParser] 图片发送失败: {type(e).__name__}: {e}")
            await event.reply("图片发送失败，原图链接：\n" + "\n".join(photos[:4]))

    if videos:
        video_url = videos[0]
        try:
            # 先尝试 ffmpeg 水印处理（改变文件指纹）；失败则回退本地中转直链
            wm_url = await _watermark_video(video_url)
            if wm_url:
                logger.info(f"[TwitterParser] 视频已加水印: {wm_url}")
                video_url = wm_url
            else:
                local_url = await download_to_local(video_url, timeout=120, headers=_TWIMG_HEADERS)
                if local_url:
                    logger.info(f"[TwitterParser] 视频已下载到本地: {local_url}")
                    video_url = local_url
        except Exception as e:
            logger.error(f"[TwitterParser] 视频下载失败: {type(e).__name__}: {e}")
        try:
            await event.reply(MessageSegment.video(video_url))
        except Exception as e:
            logger.error(f"[TwitterParser] 视频发送失败: {type(e).__name__}: {e}")
            await event.reply("视频发送失败，直链：\n" + videos[0])


async def _download_media_urls(urls: List[str], timeout: int = 60) -> List[str]:
    """批量下载媒体到本地文件服务器；失败时回退原始链接。"""
    async def _download_one(url: str) -> str:
        try:
            local_url = await download_to_local(url, timeout=timeout, headers=_TWIMG_HEADERS)
            if local_url:
                logger.info(f"[TwitterParser] 媒体已下载到本地: {local_url}")
                return local_url
        except Exception as e:
            logger.error(f"[TwitterParser] 媒体下载失败: {type(e).__name__}: {e}")
        return url

    return await asyncio.gather(*(_download_one(u) for u in urls))


async def _send_tweet(event: MessageEvent, tweet: dict):
    """
    发送推文解析结果：
    - 解析文本作为独立消息直接发到群里（不放进合并转发/聊天记录）
    - 富媒体直发（与抖音解析一致）；敏感内容（possibly_sensitive）的富媒体
      包裹在合并转发（聊天记录）中发出来，避免敏感图/视频直接刷屏
    """
    share_text = _extract_share_text(event)
    photos, videos = _collect_media(tweet)
    sensitive = bool(tweet.get("possibly_sensitive"))

    # 平均解析时长（附加到卡片，来自 parse_stats）
    avg_line = ""
    try:
        from neobot.plugins.web_parser.parse_stats import average_parse, fmt_cost
        avg_ms = await average_parse("twitter")
        if avg_ms is not None:
            avg_line = f"\n📊 平均解析时长: {fmt_cost(avg_ms)}"
    except Exception:
        pass

    card = _build_tweet_card(tweet, avg_line=avg_line)
    if share_text:
        card = f"分享内容：{share_text}\n\n{card}"
    try:
        await event.reply(card)
    except Exception as e:
        logger.error(f"[TwitterParser] 文本卡片发送失败: {type(e).__name__}: {e}")

    if not photos and not videos:
        return
    if sensitive:
        await _send_sensitive_media(event, photos, videos)
    else:
        await _send_media(event, photos, videos)


async def _send_sensitive_media(event: MessageEvent, photos: List[str], videos: List[str]):
    """敏感内容的富媒体包裹在合并转发（聊天记录）中发送；失败时回退为直发。"""
    try:
        nodes = await _build_media_forward_nodes(event, photos, videos)
        if not nodes:
            await _send_media(event, photos, videos)
            return
        await event.bot.send_forwarded_messages(target=event, nodes=nodes)
        logger.info("[TwitterParser] 敏感内容富媒体已包裹在聊天记录中发送")
    except Exception as e:
        logger.error(f"[TwitterParser] 聊天记录发送敏感媒体失败，回退直发: {type(e).__name__}: {e}")
        await _send_media(event, photos, videos)




async def _build_media_forward_nodes(
    event: MessageEvent,
    photos: List[str],
    videos: List[str],
) -> List[dict]:
    """
    构建仅包含富媒体的合并转发（聊天记录）节点：
    - 每张推文图片一个节点
    - 末节点为推文视频
    QQ 号取触发解析的人；媒体先下载到本地文件服务器。
    """
    qq, nickname = _sender_identity(event)
    nodes: List[dict] = []

    photo_count = min(len(photos), 4)
    photo_urls = await _download_media_urls(photos[:4], timeout=60)
    # 与直发路径一致：图片默认打同款时间戳水印。
    # 必须传原始 twimg URL（SSRF 校验拒绝本地回环），失败回退本地 URL。
    watermarked_photos = []
    for i, original_url in enumerate(photos[:4]):
        wm_url = await _watermark_image(original_url)
        watermarked_photos.append(wm_url if wm_url else photo_urls[i])
    for i, url in enumerate(watermarked_photos, 1):
        try:
            nodes.append(
                event.bot.build_forward_node(
                    user_id=qq,
                    nickname=nickname,
                    message=[
                        MessageSegment.text(f"推文图片 {i}/{photo_count}：\n"),
                        MessageSegment.image(url),
                    ],
                )
            )
        except Exception as e:
            logger.warning(f"[TwitterParser] 聊天记录图片节点失败: {type(e).__name__}: {e}")

    if videos:
        video_url = videos[0]
        try:
            # 先尝试 ffmpeg 水印处理（改变文件指纹）；失败则回退本地中转直链
            wm_url = await _watermark_video(video_url)
            if wm_url:
                logger.info(f"[TwitterParser] 敏感视频已加水印: {wm_url}")
                video_url = wm_url
            else:
                local_url = await download_to_local(video_url, timeout=120, headers=_TWIMG_HEADERS)
                if local_url:
                    video_url = local_url
        except Exception as e:
            logger.error(f"[TwitterParser] 敏感视频下载失败: {type(e).__name__}: {e}")
        try:
            nodes.append(
                event.bot.build_forward_node(
                    user_id=qq,
                    nickname=nickname,
                    message=[
                        MessageSegment.text("推文视频：\n"),
                        MessageSegment.video(video_url),
                    ],
                )
            )
        except Exception as e:
            logger.warning(f"[TwitterParser] 聊天记录视频节点失败: {type(e).__name__}: {e}")

    return nodes


async def process_tweet(event: MessageEvent, tweet_id: str, *, use_dedupe: bool = True):
    """获取并发送推文解析结果（记录解析耗时，超 1s 提醒开发者）。"""
    from neobot.plugins.web_parser.link_cache import get_link_cache

    cache = get_link_cache()
    norm = cache.normalize(f"https://x.com/i/status/{tweet_id}")
    scope = cache.scope_for(event)
    if use_dedupe and await cache.seen(scope, norm):
        logger.info("[TwitterParser] 这条推文刚刚发过，先不重复解析")
        return

    cached = await cache.get(norm)
    start = time.monotonic()
    try:
        data = cached if cached is not None else await fetch_tweet(tweet_id)
    finally:
        if cached is None:
            cost_ms = (time.monotonic() - start) * 1000
            from neobot.plugins.web_parser.parse_stats import record_parse
            try:
                await record_parse("twitter", cost_ms)
            except Exception:
                pass
    if data is None:
        await reply_with_error_cooldown(event, "推特解析失败，请稍后再试。")
        return

    tweet = data.get("tweet")
    if data.get("code") != 200 or not tweet:
        message = (data.get("message") or "").strip()
        if not message or message.upper() in ("NOT_FOUND", "UNKNOWN"):
            message = "推文不存在或不可访问（可能已删除、私密或被限制）。"
        await reply_with_error_cooldown(event, f"推特解析失败：{message}")
        return

    # tombstone = 推文已不可用
    if isinstance(tweet, dict) and tweet.get("type") == "tombstone":
        reason = (tweet.get("message") or "该推文已不可用").strip()
        await reply_with_error_cooldown(event, f"推特解析失败：{reason}")
        return

    if cached is None:
        await cache.set(norm, data)
    await _send_tweet(event, tweet)
    if use_dedupe:
        await cache.mark(scope, norm)


def _is_duplicate_message(message_id: int) -> bool:
    """自动解析的消息去重（带容量上限）。"""
    now = time.monotonic()
    if len(_processed_messages) > _MAX_PROCESSED:
        # 清掉最旧的一半
        old_ids = sorted(_processed_messages, key=_processed_messages.get)[: _MAX_PROCESSED // 2]
        for mid in old_ids:
            del _processed_messages[mid]
    if message_id in _processed_messages:
        return True
    _processed_messages[message_id] = now
    return False


async def _handle_tweet_url(event: MessageEvent, url: str, *, use_dedupe: bool = True) -> bool:
    """解析单个推特链接，返回是否成功识别并处理。"""
    match = STATUS_URL_RE.search(url)
    if match:
        await process_tweet(event, match.group(1), use_dedupe=use_dedupe)
        return True

    tco_match = TCO_URL_RE.search(url)
    if tco_match:
        final_url = await resolve_short_url(tco_match.group(0))
        match = STATUS_URL_RE.search(final_url or "")
        if match:
            await process_tweet(event, match.group(1), use_dedupe=use_dedupe)
            return True

    return False


async def _react_ok(event: MessageEvent):
    """
    给收到的消息回应 OK 表情（NapCat 扩展 API set_msg_emoji_like）。

    仅群消息可靠；私聊或失败时静默跳过，不影响解析流程。
    """
    try:
        message_id = getattr(event, "message_id", None)
        if not message_id:
            return
        await event.bot.call_api(
            "set_msg_emoji_like",
            {"message_id": message_id, "emoji_id": 86},
        )
    except Exception as e:
        logger.debug(f"[TwitterParser] 表情回应失败: {type(e).__name__}: {e}")


# ── 事件处理 ─────────────────────────────────────────────────────

@platform_message(["qq", "discord"], priority=5, block=False)
async def handle_twitter_links(event: MessageEvent):
    """自动检测并解析 twitter.com / x.com / t.co 链接（需管理员开启）。"""
    try:
        if not await is_enabled_for(_scope_key(event)):
            return

        if _is_duplicate_message(event.message_id):
            return

        raw = event.raw_message or ""
        if STATUS_URL_RE.search(raw) or TCO_URL_RE.search(raw):
            await _react_ok(event)
            await _handle_tweet_url(event, raw)
    except Exception as e:
        logger.error(f"[TwitterParser] 自动解析异常: {type(e).__name__}: {e}")


@platform_command(["qq", "discord"], "推特", "twitter")
async def handle_twitter_command(bot, event: MessageEvent, args: list):
    """手动解析推特链接：/推特 <链接>"""
    if not await is_enabled_for(_scope_key(event)):
        await reply_with_error_cooldown(event, "推特解析未开启，请联系管理员使用 /推特解析 开启。")
        return

    url = " ".join(args).strip()
    if not url:
        await reply_with_error_cooldown(event, "用法：/推特 <推文链接>")
        return

    handled = await _handle_tweet_url(event, url, use_dedupe=False)
    if handled:
        await _react_ok(event)
    else:
        await reply_with_error_cooldown(event, "未能从链接中识别推文，请发送 twitter.com 或 x.com 的推文链接。")


@platform_command(["qq", "discord"], "推特解析", "twitter_parse", permission=Permission.ADMIN)
async def handle_twitter_toggle(bot, event: MessageEvent, args: list):
    """管理员开关推特解析：/推特解析 开启|关闭|状态"""
    sub = args[0].lower() if args else ""
    scope = _scope_key(event)

    if sub in ("开", "开启", "on", "enable", "1"):
        await _set_enabled(scope, True)
        await event.reply("✅ 推特解析已在本群开启，本群推特链接将自动解析。")
        return

    if sub in ("关", "关闭", "off", "disable", "0"):
        await _set_enabled(scope, False)
        await event.reply("⛔ 推特解析已在本群关闭。")
        return

    if sub in ("状态", "status", "?", "help"):
        state_text = "开启" if await is_enabled_for(scope) else "关闭"
        if scope.startswith("group:"):
            scope_label = f"群 {scope.split(':', 1)[1]}"
        elif scope.startswith("user:"):
            scope_label = f"私聊 {scope.split(':', 1)[1]}"
        else:
            scope_label = "全局"
        await event.reply(
            f"📊 推特解析当前状态（{scope_label}）：{state_text}\n"
            f"数据源：FixTweet API（无需 API Key）\n"
            f"用法：/推特解析 开启 | 关闭 | 状态\n"
            f"（开关按群独立，各群互不影响）"
        )
        return

    await event.reply(
        "用法：/推特解析 开启 | 关闭 | 状态\n"
        "（仅管理员可用）"
    )
