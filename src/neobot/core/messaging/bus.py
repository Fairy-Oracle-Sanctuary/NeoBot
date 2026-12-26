# -*- coding: utf-8 -*-
"""
进程内消息总线：入站消息分发 / 出站发送通知。
适配器只做平台↔总线转换；转发/翻译/去重等业务逻辑订阅总线。
"""
import asyncio
from typing import Awaitable, Callable, Dict, List

from neobot.core.utils.logger import ModuleLogger

from .message import PlatformMessage

logger = ModuleLogger("MessageBus")

Handler = Callable[[PlatformMessage], Awaitable[None]]

# 单个订阅者最长处理时间，防止慢/挂起订阅者无限占用消息分发
DEFAULT_HANDLER_TIMEOUT = 30.0


class MessageBus:
    def __init__(self, handler_timeout: float = DEFAULT_HANDLER_TIMEOUT):
        self._incoming: Dict[str, List[Handler]] = {}
        self._outgoing: List[Handler] = []
        self._lock = asyncio.Lock()
        self.handler_timeout = handler_timeout

    def on_incoming(self, platform: str = "", key: str = None) -> Callable[[Handler], Handler]:
        """订阅某平台（或全部平台）的入站消息。

        key: 订阅唯一标识。热重载后以同 key 重新注册会自动替换旧订阅，
             避免 importlib.reload 重新执行模块顶层代码时订阅者无限累积。
        """

        def decorator(func: Handler) -> Handler:
            if key is not None:
                # 移除同 key 旧订阅（旧闭包按标识识别并丢弃）
                self._incoming.setdefault(platform, [])
                self._incoming[platform] = [
                    h for h in self._incoming[platform] if getattr(h, "_bus_key", None) != key
                ]
            setattr(func, "_bus_key", key)
            self._incoming.setdefault(platform, []).append(func)
            return func

        return decorator

    def on_outgoing(self, key: str = None) -> Callable[[Handler], Handler]:
        """订阅出站发送通知（适配器发送后触发）。

        key: 订阅唯一标识，同 key 重新注册自动替换旧订阅（热重载去重）。
        """

        def decorator(func: Handler) -> Handler:
            if key is not None:
                self._outgoing = [
                    h for h in self._outgoing if getattr(h, "_bus_key", None) != key
                ]
            setattr(func, "_bus_key", key)
            self._outgoing.append(func)
            return func

        return decorator

    async def _run_handler(self, handler: Handler, msg: PlatformMessage) -> None:
        """执行单个订阅者：独立超时 + 异常隔离，互不影响。"""
        name = getattr(handler, "__name__", repr(handler))
        try:
            await asyncio.wait_for(handler(msg), timeout=self.handler_timeout)
        except asyncio.TimeoutError:
            logger.error(f"消息总线订阅者处理超时({self.handler_timeout}s): {name}")
        except Exception as e:
            logger.error(f"消息总线订阅者异常({name}): {type(e).__name__}: {e}")

    async def publish_incoming(self, msg: PlatformMessage) -> None:
        """并发发布入站消息（错误与超时隔离，单个慢订阅者不阻塞其他订阅者）。"""
        handlers = list(self._incoming.get("", []))
        handlers += list(self._incoming.get(msg.platform, []))
        if not handlers:
            return
        await asyncio.gather(*(self._run_handler(h, msg) for h in handlers))

    async def publish_outgoing(self, msg: PlatformMessage) -> None:
        """并发发布出站发送通知（错误与超时隔离）。"""
        handlers = list(self._outgoing)
        if not handlers:
            return
        await asyncio.gather(*(self._run_handler(h, msg) for h in handlers))


message_bus = MessageBus()
