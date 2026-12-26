"""早报投递：合并转发/文字兜底、默认发送器与群功能开关检查。"""
from __future__ import annotations

from neobot.plugin_api import bot_manager

from .models import Settings
from .state import logger


def _forward_nodes(bot, text: str) -> list:
    parts = [part for part in text.split("\n\n") if part.strip()]
    user_id = int(getattr(bot, "self_id", 0) or 0)
    builder = getattr(bot, "build_forward_node", None)
    nodes = []
    for part in parts:
        if builder is not None:
            nodes.append(builder(user_id, "卡尔戈洛", part))
        else:
            nodes.append({
                "type": "node",
                "data": {"uin": user_id, "name": "卡尔戈洛", "content": part},
            })
    return nodes


async def deliver(bot, group_id: int, text: str, settings: Settings) -> str:
    """先尝试合并转发。失败就改发普通文字。两种都失败时返回 failed。"""
    if settings.send_as_forward:
        try:
            send_forward = getattr(bot, "send_group_forward_msg", None)
            if send_forward is None:
                raise RuntimeError("no forward api")
            await send_forward(group_id, _forward_nodes(bot, text))
            return "forward"
        except Exception as exc:
            logger.warning(f"[早报] 合并转发没发出去，改用文字: {type(exc).__name__}")
    try:
        await bot.send_group_msg(group_id, text)
    except Exception as exc:
        logger.warning(f"[早报] 文字也没发出去: {type(exc).__name__}")
        return "failed"
    return "text"


async def _default_sender(group_id: int, text: str, settings: Settings) -> bool:
    bots = bot_manager.get_all_bots()
    if not bots:
        logger.warning("[早报] 还没有连上的机器人，这轮先不发")
        return False
    return await deliver(bots[0], group_id, text, settings) != "failed"


async def _feature_on(feature_enabled, group_id: int) -> bool:
    if feature_enabled is None:
        from neobot.plugins.group_manage import is_feature_enabled
        feature_enabled = is_feature_enabled
    try:
        return bool(await feature_enabled(group_id))
    except Exception:
        return True

