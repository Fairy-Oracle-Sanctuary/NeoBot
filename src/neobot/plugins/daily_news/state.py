"""早报运行期状态：logger、发送/冷却账本与告警去重。"""
from __future__ import annotations

from neobot.plugin_api import ModuleLogger, redis_manager

from .models import SENT_TTL_SECONDS

logger = ModuleLogger("DailyNews")

_MEM_SENT: set[str] = set()
_MEM_COOLDOWN: dict[int, float] = {}
_WARNED: set[str] = set()


def reset_runtime_state() -> None:
    """清掉进程内的发送记录。测试用，也方便热重载后重新计时。"""
    _MEM_SENT.clear()
    _MEM_COOLDOWN.clear()
    _WARNED.clear()


def warn_once(token: str, message: str) -> None:
    if token in _WARNED:
        return
    _WARNED.add(token)
    logger.warning(message)


def _sent_key(day, group_id: int) -> str:
    return f"neobot:daily_news:sent:{day.isoformat()}:{group_id}"


def _cooldown_key(group_id: int) -> str:
    return f"neobot:daily_news:cooldown:{group_id}"


def _redis_client():
    try:
        return redis_manager.redis
    except Exception:
        return getattr(redis_manager, "_redis", None)


async def already_sent(client, day, group_id: int) -> bool:
    key = _sent_key(day, group_id)
    if client is None:
        return key in _MEM_SENT
    try:
        return await client.get(key) is not None
    except Exception:
        return key in _MEM_SENT


async def claim_sent(client, day, group_id: int) -> bool:
    key = _sent_key(day, group_id)
    if client is None:
        if key in _MEM_SENT:
            return False
        _MEM_SENT.add(key)
        return True
    try:
        return bool(await client.set(key, "1", nx=True, ex=SENT_TTL_SECONDS))
    except Exception:
        if key in _MEM_SENT:
            return False
        _MEM_SENT.add(key)
        return True


async def release_sent(client, day, group_id: int) -> None:
    key = _sent_key(day, group_id)
    _MEM_SENT.discard(key)
    if client is None:
        return
    try:
        await client.delete(key)
    except Exception:
        return


async def cooldown_remaining(client, group_id: int, now_ts: float, seconds: int) -> float:
    if client is None:
        until = _MEM_COOLDOWN.get(group_id)
        if until is None:
            return 0.0
        return max(0.0, until - now_ts)
    try:
        raw = await client.get(_cooldown_key(group_id))
    except Exception:
        until = _MEM_COOLDOWN.get(group_id)
        return 0.0 if until is None else max(0.0, until - now_ts)
    if not raw:
        return 0.0
    try:
        last = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, seconds - (now_ts - last))


async def mark_cooldown(client, group_id: int, now_ts: float, seconds: int) -> None:
    _MEM_COOLDOWN[group_id] = now_ts + seconds
    if client is None:
        return
    try:
        await client.set(_cooldown_key(group_id), str(now_ts), ex=seconds + 30)
    except Exception:
        return
