"""E-Hentai 画廊 PDF 合成、本地中转与群文件上传。"""
from __future__ import annotations

import asyncio
from typing import List, Optional, Tuple

from neobot.models.events.message import MessageEvent
from neobot.plugin_api import get_local_file_server

from .api import _download_one_image, _get_session, collect_all_image_urls, fetch_comic_info
from .constants import _PDF_DOWNLOAD_CONCURRENCY
from .state import logger, reply_with_error_cooldown


def _build_pdf(images: List[bytes]) -> Optional[bytes]:
    """
    用 Pillow 把图片列表合成 PDF（内存中完成）。

    每张图片先转 RGB（去掉 alpha 通道），再追加到单页 PDF。
    图片解码失败时跳过该页（不中断整个画廊）。
    """
    from PIL import Image
    import io

    try:
        pages = []
        for idx, img_bytes in enumerate(images, 1):
            try:
                img = Image.open(io.BytesIO(img_bytes))
                if img.mode != "RGB":
                    img = img.convert("RGB")
                pages.append(img)
            except Exception as e:
                logger.debug(f"[EhentaiParser] 第 {idx} 张图片解码失败，跳过: {type(e).__name__}: {e}")
                continue

        if not pages:
            return None

        buf = io.BytesIO()
        pages[0].save(buf, format="PDF", save_all=True, append_images=pages[1:])
        return buf.getvalue()
    except Exception as e:
        logger.error(f"[EhentaiParser] PDF 合成失败: {type(e).__name__}: {e}")
        return None


def _sanitize_filename(name: str) -> str:
    """去除 Windows/QQ 文件名的非法字符并截断。"""
    import re as _re

    name = _re.sub(r'[\\/:*?"<>|\r\n]', "", name).strip()
    return name[:120] or "EH"


async def generate_pdf(comic_id: str, info: dict) -> Tuple[Optional[str], Optional[str]]:
    """
    生成画廊 PDF 并注册到本地文件服务器。

    Args:
        comic_id: 画廊 ID（gid_token）
        info: fetch_comic_info 返回的详情（含标题）

    Returns:
        (本地访问 URL, 文件名)；失败时返回 (None, 错误信息)
    """
    server = get_local_file_server()
    if server is None or server.site is None:
        logger.error("[EhentaiParser] 本地文件服务器未启用，无法中转 PDF")
        return None, "本地文件服务未启用"

    title = (info.get("name") or "").strip()
    page_count = info.get("page_count") or 0
    logger.info(f"[EhentaiParser] 开始收集图片: {comic_id} ({page_count} 页)")

    urls = await collect_all_image_urls(comic_id, info)
    if not urls:
        return None, "未能获取画廊图片列表"

    session = await _get_session()
    sem = asyncio.Semaphore(_PDF_DOWNLOAD_CONCURRENCY)
    tasks = [_download_one_image(session, u, sem) for u in urls]
    results = await asyncio.gather(*tasks)
    images = [b for b in results if b]

    if not images:
        return None, "图片下载全部失败"

    logger.info(f"[EhentaiParser] 图片下载完成: {len(images)}/{len(urls)}，开始合成 PDF")

    pdf_bytes = _build_pdf(images)
    if not pdf_bytes:
        return None, "PDF 合成失败"

    file_id = server._generate_file_id(f"eh://{comic_id}")
    dest = server.download_dir / file_id
    with open(dest, "wb") as f:
        f.write(pdf_bytes)

    server.file_map[file_id] = dest
    local_url = f"{server.base_url}/download?id={file_id}"
    filename = _build_pdf_filename(comic_id, title)
    logger.success(f"[EhentaiParser] PDF 已保存: {dest} ({dest.stat().st_size} bytes)")
    return local_url, filename


def _build_pdf_filename(comic_id: str, title: Optional[str]) -> str:
    """生成上传到群文件的 PDF 文件名：[<id>] <标题>.pdf"""
    if title:
        return f"[{comic_id}] {_sanitize_filename(title)}.pdf"
    return f"[{comic_id}].pdf"


async def upload_pdf(event: MessageEvent, local_url: str, filename: str) -> bool:
    """
    把 PDF 上传到目标群聊/私聊文件系统。

    file 传本地文件服务器的 URL（NapCat 会自行下载后上传），
    name 为展示文件名（[<id>] <标题>.pdf）。
    """
    group_id = getattr(event, "group_id", None)
    try:
        if group_id:
            await event.bot.call_api(
                "upload_group_file",
                {"group_id": group_id, "file": local_url, "name": filename},
            )
        else:
            await event.bot.call_api(
                "upload_private_file",
                {"user_id": event.user_id, "file": local_url, "name": filename},
            )
        return True
    except Exception as e:
        logger.error(f"[EhentaiParser] 上传 PDF 失败: {type(e).__name__}: {e}")
        return False


async def process_eh_pdf(event: MessageEvent, comic_id: str):
    """生成并发送画廊 PDF。"""
    # 先给用户即时反馈（图片收集 + 合成可能耗时较长）
    await event.reply(f"⏳ 正在生成 [{comic_id}] 的 PDF，可能需要几分钟…")

    info = await fetch_comic_info(comic_id)
    if not info:
        await reply_with_error_cooldown(event, "未能获取画廊信息，可能是链接不存在或服务异常。")
        return

    local_url, filename = await generate_pdf(comic_id, info)
    if not local_url or not filename:
        error_msg = filename or "生成失败"
        await reply_with_error_cooldown(event, f"E站 PDF 生成失败：{error_msg}")
        return

    ok = await upload_pdf(event, local_url, filename)
    if ok:
        title_part = f"《{(info.get('name') or '').strip()}》" if (info.get('name') or '').strip() else ""
        await event.reply(f"✅ [{comic_id}] {title_part} PDF 已发送到本群文件。")
    else:
        await reply_with_error_cooldown(event, "PDF 生成成功但上传失败，请稍后再试。")

