"""早报调度：定时推送、手动触发与后台轮询循环。"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime
from typing import Optional

from .config import in_send_window, load_settings, local_now
from .delivery import _default_sender, _feature_on, deliver
from .digest import assemble_digest
from .feed import fetch_text
from .models import _MISSING, SHANGHAI, NewsSource, Settings
from .state import (
    _redis_client,
    already_sent,
    claim_sent,
    cooldown_remaining,
    logger,
    mark_cooldown,
    release_sent,
    warn_once,
)


async def _load_payloads(settings: Settings, fetch):
    async def one(source: NewsSource):
        try:
            return await fetch(source.url, settings.request_timeout)
        except Exception as exc:
            return exc

    results = await asyncio.gather(*(one(source) for source in settings.sources))
    return list(zip(settings.sources, results))


async def scheduled_push(
    now: Optional[datetime] = None,
    fetch=None,
    sender=None,
    settings: Optional[Settings] = None,
    client=_MISSING,
    feature_enabled=None,
) -> int:
    """到点向仍开启早报的指定群发一条。返回实际发出的群数。"""
    settings = settings or load_settings()
    if not settings.enabled or not settings.groups:
        return 0
    moment = local_now(now, settings.timezone)
    if not in_send_window(moment, settings):
        return 0
    if client is _MISSING:
        client = _redis_client()
    sender = sender or _default_sender
    fetch = fetch or fetch_text

    pending = []
    for group_id in settings.groups:
        if not await _feature_on(feature_enabled, group_id):
            continue
        if await already_sent(client, moment.date(), group_id):
            continue
        pending.append(group_id)
    if not pending:
        return 0

    payloads = await _load_payloads(settings, fetch)
    text = assemble_digest(settings, payloads, moment)
    if text is None:
        warn_once(f"empty:{moment.date().isoformat()}", "[早报] 来源没有取到可用条目，这轮不发。")
        return 0

    sent = 0
    for group_id in pending:
        if not await claim_sent(client, moment.date(), group_id):
            continue
        try:
            ok = await sender(group_id, text, settings)
        except Exception as exc:
            logger.warning(f"[早报] 发到群 {group_id} 失败: {type(exc).__name__}")
            ok = False
        if not ok:
            await release_sent(client, moment.date(), group_id)
            continue
        await mark_cooldown(client, group_id, moment.timestamp(), settings.cooldown_seconds)
        sent += 1
        logger.info(f"[早报] 已送到群 {group_id}")
    return sent


async def manual_push(
    bot,
    event,
    now: Optional[datetime] = None,
    fetch=None,
    settings: Optional[Settings] = None,
    client=_MISSING,
    feature_enabled=None,
) -> None:
    group_id = getattr(event, "group_id", None)
    if not group_id:
        return
    group_id = int(group_id)
    settings = settings or load_settings()
    if not settings.enabled or group_id not in settings.groups:
        return
    if not await _feature_on(feature_enabled, group_id):
        await event.reply("这个群的早报关掉了。管理员可以用 /群管 开 早报。")
        return
    if client is _MISSING:
        client = _redis_client()
    moment = local_now(now, settings.timezone)
    remain = await cooldown_remaining(client, group_id, moment.timestamp(), settings.cooldown_seconds)
    if remain > 0:
        minutes = max(1, math.ceil(remain / 60))
        await event.reply(f"早报刚刚看过，约 {minutes} 分钟后再来哦。")
        return

    payloads = await _load_payloads(settings, fetch or fetch_text)
    text = assemble_digest(settings, payloads, moment)
    if text is None:
        warn_once(f"empty:{moment.date().isoformat()}", "[早报] 来源没有取到可用条目，这轮不发。")
        await event.reply("今天的早报暂时没取到，过一会儿再试试。")
        return
    mode = await deliver(bot, group_id, text, settings)
    if mode == "failed":
        await event.reply("早报没发出去，过一会儿再试。")
        return
    await mark_cooldown(client, group_id, moment.timestamp(), settings.cooldown_seconds)
    if in_send_window(moment, settings):
        await claim_sent(client, moment.date(), group_id)



async def scheduler_loop() -> None:
    await asyncio.sleep(8)
    while True:
        try:
            await scheduled_push()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            hour = datetime.now(SHANGHAI).strftime("%Y%m%d%H")
            warn_once(f"loop:{type(exc).__name__}:{hour}", f"[早报] 这一轮没有发出去: {exc}")
        await asyncio.sleep(30)
