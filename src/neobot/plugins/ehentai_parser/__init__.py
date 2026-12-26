# -*- coding: utf-8 -*-
"""E-Hentai / ExHentai 画廊解析插件（包结构入口：清单、指令与事件处理）。

目录说明：
- ``constants.py``: 常量与正则
- ``state.py``: 分作用域开关、错误冷却与消息去重
- ``config.py``: 配置读取
- ``api.py``: API 访问与受限并发图片下载
- ``pdf.py``: PDF 合成、本地中转与群文件上传
- ``__init__.py``: 插件清单、处理器与兼容导出
"""
from __future__ import annotations

from typing import Optional

from neobot.models.events.message import MessageEvent
from neobot.models.message import MessageSegment
from neobot.plugin_api import (
    Permission,
    define_plugin,
    platform_command,
    platform_message,
)

from .api import (
    _download_one_image,
    _get_session,
    collect_all_image_urls,
    fetch_comic_info,
    fetch_photo_chapter,
)
from .config import _get_config
from .constants import (
    DEFAULT_API_BASE,
    DEFAULT_TIMEOUT,
    EH_GALLERY_URL_RE,
    GID_TOKEN_RE,
    REDIS_KEY,
    _ERROR_COOLDOWN_SECONDS,
    _MAX_ENABLED_SCOPES,
    _MAX_PROCESSED,
    _PDF_DOWNLOAD_CONCURRENCY,
)
from .pdf import (
    _build_pdf,
    _build_pdf_filename,
    _sanitize_filename,
    generate_pdf,
    process_eh_pdf,
    upload_pdf,
)
from .state import (
    _enabled_map,
    _error_reply_cooldown,
    _get_event_target,
    _is_duplicate_message,
    _load_enabled,
    _processed_messages,
    _scope_key,
    _set_enabled,
    is_enabled_for,
    logger,
    reply_with_error_cooldown,
)

__all__ = [
    "DEFAULT_API_BASE",
    "DEFAULT_TIMEOUT",
    "EH_GALLERY_URL_RE",
    "GID_TOKEN_RE",
    "REDIS_KEY",
    "_ERROR_COOLDOWN_SECONDS",
    "_MAX_ENABLED_SCOPES",
    "_MAX_PROCESSED",
    "_PDF_DOWNLOAD_CONCURRENCY",
    "_build_pdf",
    "_build_pdf_filename",
    "_download_one_image",
    "_enabled_map",
    "_error_reply_cooldown",
    "_format_tags",
    "_get_config",
    "_get_event_target",
    "_get_session",
    "_is_duplicate_message",
    "_load_enabled",
    "_processed_messages",
    "_react_ok",
    "_sanitize_filename",
    "_scope_key",
    "_set_enabled",
    "collect_all_image_urls",
    "extract_comic_id",
    "fetch_comic_info",
    "fetch_photo_chapter",
    "generate_pdf",
    "handle_eh_command",
    "handle_eh_links",
    "handle_eh_pdf_command",
    "handle_eh_toggle",
    "is_enabled_for",
    "logger",
    "plugin_manifest",
    "process_eh",
    "process_eh_pdf",
    "reply_with_error_cooldown",
    "send_gallery_info",
    "upload_pdf",
]

plugin_manifest = define_plugin(
    name="ehentai_parser",
    description="E-Hentai / ExHentai 画廊链接解析与 PDF 生成（需管理员开启，自建 RESTful-ehentai-api 服务）",
    usage="/eh解析 开启|关闭|状态 （管理员）\n"
        "/eh <链接> 手动解析\n"
        "/ehpdf <链接或gid_token> 生成完整 PDF\n"
        "开启后自动解析 e-hentai.org / exhentai.org 画廊链接",
)

def extract_comic_id(text: str) -> Optional[str]:
    """
    从文本中提取 E-Hentai 画廊 ID（gid_token）。

    支持：
    - 完整链接：`https://e-hentai.org/g/3645215/4db836130d/`
    - gid_token：`3645215_4db836130d`

    Returns:
        画廊 ID 字符串（gid_token）；无法识别返回 None。
    """
    if not text:
        return None
    m = EH_GALLERY_URL_RE.search(text)
    if m:
        return f"{m.group(1)}_{m.group(2)}"
    m = GID_TOKEN_RE.match(text.strip())
    if m:
        return f"{m.group(1)}_{m.group(2)}"
    return None


def _format_tags(tags) -> str:
    """格式化标签：最多展示 12 个，逗号分隔。"""
    if not tags:
        return "无"
    return "、".join(str(t) for t in tags[:12])


async def send_gallery_info(event: MessageEvent, info: dict):
    """
    发送画廊信息（封面图 + 文本详情）。
    封面图发送失败时降级为纯文本。
    """
    name = (info.get("name") or "未知标题").strip()
    page_count = info.get("page_count", 0)
    rate = info.get("rate", 0)
    cover = (info.get("cover") or "").strip()
    tags_text = _format_tags(info.get("tags"))

    text_lines = [
        f"📖 {name}",
        f"页数: {page_count}  评分: {rate}",
        f"标签: {tags_text}",
        f"来源: https://e-hentai.org/g/{info.get('item_id', '')}",
    ]

    try:
        if cover:
            await event.reply(
                [
                    MessageSegment.image(cover),
                    MessageSegment.text("\n".join(text_lines)),
                ]
            )
            return
    except Exception as e:
        logger.warning(f"[EhentaiParser] 封面图发送失败，降级纯文本: {type(e).__name__}: {e}")

    await event.reply("\n".join(text_lines))


async def process_eh(event: MessageEvent, comic_id: str):
    """查询并发送画廊信息。"""
    info = await fetch_comic_info(comic_id)
    if not info:
        await reply_with_error_cooldown(event, "未能获取画廊信息，可能是链接不存在或服务异常。")
        return
    await send_gallery_info(event, info)


# ── 工具 ─────────────────────────────────────────────────────────



async def _react_ok(event: MessageEvent):
    """
    给收到的消息回应 OK 表情（NapCat 扩展 API set_msg_emoji_like）。
    仅群消息可靠；私聊或失败时静默跳过。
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
        logger.debug(f"[EhentaiParser] 表情回应失败: {type(e).__name__}: {e}")


@platform_message(["qq", "discord"], priority=5, block=False)
async def handle_eh_links(event: MessageEvent):
    """自动检测并解析 E-Hentai 画廊链接（需管理员开启）。"""
    try:
        if not await is_enabled_for(_scope_key(event)):
            return

        if _is_duplicate_message(event.message_id):
            return

        raw = event.raw_message or ""
        match = EH_GALLERY_URL_RE.search(raw)
        if match:
            await _react_ok(event)
            await process_eh(event, f"{match.group(1)}_{match.group(2)}")
    except Exception as e:
        logger.error(f"[EhentaiParser] 自动解析异常: {type(e).__name__}: {e}")


@platform_command(["qq", "discord"], "eh", "E站", "ehentai")
async def handle_eh_command(bot, event: MessageEvent, args: list):
    """手动解析：/eh <链接或 gid_token>"""
    if not await is_enabled_for(_scope_key(event)):
        await reply_with_error_cooldown(event, "E站解析未开启，请联系管理员使用 /eh解析 开启。")
        return

    text = " ".join(args).strip()
    if not text:
        await reply_with_error_cooldown(event, "用法：/eh <E-Hentai画廊链接或 gid_token>")
        return

    comic_id = extract_comic_id(text)
    if not comic_id:
        await reply_with_error_cooldown(
            event, "未能识别画廊链接，请发送 e-hentai.org / exhentai.org 的 /g/ 链接。"
        )
        return

    await process_eh(event, comic_id)


@platform_command(["qq", "discord"], "ehpdf", "E站pdf")
async def handle_eh_pdf_command(bot, event: MessageEvent, args: list):
    """生成完整 PDF：/ehpdf <链接或 gid_token>（参考 jmc 模式，上传到群文件）"""
    if not await is_enabled_for(_scope_key(event)):
        await reply_with_error_cooldown(event, "E站解析未开启，请联系管理员使用 /eh解析 开启。")
        return

    text = " ".join(args).strip()
    if not text:
        await reply_with_error_cooldown(event, "用法：/ehpdf <E-Hentai画廊链接或 gid_token>")
        return

    comic_id = extract_comic_id(text)
    if not comic_id:
        await reply_with_error_cooldown(
            event, "未能识别画廊链接，请发送 e-hentai.org / exhentai.org 的 /g/ 链接。"
        )
        return

    await process_eh_pdf(event, comic_id)


@platform_command(["qq", "discord"], "eh解析", "E站解析", permission=Permission.ADMIN)
async def handle_eh_toggle(bot, event: MessageEvent, args: list):
    """管理员开关 E站解析：/eh解析 开启|关闭|状态"""
    sub = args[0].lower() if args else ""
    scope = _scope_key(event)

    if sub in ("开", "开启", "on", "enable", "1"):
        await _set_enabled(scope, True)
        await event.reply("✅ E站解析已在本群开启，本群 E-Hentai 画廊链接将自动解析。")
        return

    if sub in ("关", "关闭", "off", "disable", "0"):
        await _set_enabled(scope, False)
        await event.reply("⛔ E站解析已在本群关闭。")
        return

    if sub in ("状态", "status", "?", "help"):
        api_base, _, _ = _get_config()
        state_text = "开启" if await is_enabled_for(scope) else "关闭"
        if scope.startswith("group:"):
            scope_label = f"群 {scope.split(':', 1)[1]}"
        elif scope.startswith("user:"):
            scope_label = f"私聊 {scope.split(':', 1)[1]}"
        else:
            scope_label = "全局"
        await event.reply(
            f"📊 E站解析当前状态（{scope_label}）：{state_text}\n"
            f"数据源：自建 RESTful-ehentai-api（{api_base}）\n"
            f"用法：/eh 链接 | /eh解析 开启 | 关闭 | 状态\n"
            f"（开关按群独立，各群互不影响）"
        )
        return

    await event.reply(
        "用法：/eh解析 开启 | 关闭 | 状态\n"
        "（仅管理员可用）"
    )
