"""
事件处理器模块

该模块定义了用于处理不同类型事件的处理器类。
每个处理器都负责注册和分发特定类型的事件。
"""
import inspect
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple, TYPE_CHECKING

if TYPE_CHECKING:
    from ..bot import Bot
from ..config_loader import global_config
from ..permission import Permission
from ..utils.executor import run_in_thread_pool
from ..utils.logger import logger, ModuleLogger
from ..managers.redis_manager import redis_manager
from neobot.core.managers.permission_manager import permission_manager
from .unknown_command import HintRateLimiter, suggest_command


def raw_message_text(event: Any) -> str:
    """取出原始消息文本。非字符串（例如测试里的 Mock）按空串处理，避免下标访问崩溃。"""
    raw = getattr(event, "raw_message", "")
    if isinstance(raw, str):
        return raw
    return ""


def raw_message_preview(event: Any, limit: int = 80) -> str:
    return raw_message_text(event)[:limit]


#: 平台通配符：注册到 ``"*"`` 的指令/消息处理器自动适用于所有平台（含未来新增适配器）
WILDCARD_PLATFORM = "*"


def normalize_platforms(platforms: Any) -> List[str]:
    """归一化平台声明；``None`` / ``""`` / ``"*"`` / ``"all"`` 均视为通配所有平台。"""
    if platforms is None:
        return [WILDCARD_PLATFORM]
    if isinstance(platforms, str):
        raw_items = [platforms]
    else:
        try:
            raw_items = list(platforms)
        except TypeError:
            raw_items = [platforms]
    if not raw_items:
        return [WILDCARD_PLATFORM]
    result: List[str] = []
    for item in raw_items:
        value = str(item).strip().lower()
        if value in ("", "*", "all", "any"):
            return [WILDCARD_PLATFORM]
        if value not in result:
            result.append(value)
    return result


class _PlatformCommandView(Mapping):
    """只读视图：按平台读取指令时自动合并通配符注册的指令。"""

    def __init__(self, raw: Dict[str, Dict[str, Dict]]):
        self._raw = raw

    def _merged(self, platform: str) -> Dict[str, Dict]:
        merged: Dict[str, Dict] = {}
        merged.update(self._raw.get("", {}))
        merged.update(self._raw.get(WILDCARD_PLATFORM, {}))
        merged.update(self._raw.get(platform, {}))
        return merged

    def __getitem__(self, platform: str) -> Dict[str, Dict]:
        key = str(platform)
        if key == WILDCARD_PLATFORM:
            return self._raw.get(WILDCARD_PLATFORM, {})
        if key not in self._raw and WILDCARD_PLATFORM not in self._raw and "" not in self._raw:
            raise KeyError(platform)
        return self._merged(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __iter__(self) -> Iterator[str]:
        return iter(self._raw)

    def __len__(self) -> int:
        return len(self._raw)


class _PlatformHandlerView(Mapping):
    """只读视图：按平台读取消息处理器时合并通配符处理器。"""

    def __init__(self, raw: Dict[str, List[Dict[str, Any]]]):
        self._raw = raw

    def __getitem__(self, platform: str) -> List[Dict[str, Any]]:
        key = str(platform)
        if key == WILDCARD_PLATFORM:
            return list(self._raw.get(WILDCARD_PLATFORM, []))
        if key not in self._raw and WILDCARD_PLATFORM not in self._raw and "" not in self._raw:
            raise KeyError(platform)
        return (
            list(self._raw.get("", []))
            + list(self._raw.get(WILDCARD_PLATFORM, []))
            + list(self._raw.get(key, []))
        )

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __iter__(self) -> Iterator[str]:
        return iter(self._raw)

    def __len__(self) -> int:
        return len(self._raw)


class BaseHandler(ABC):
    """
    事件处理器抽象基类
    """
    def __init__(self):
        self.handlers: List[Dict[str, Any]] = []

    @abstractmethod
    async def handle(self, bot: "Bot", event: Any):
        """
        处理事件
        """
        raise NotImplementedError

    async def _run_handler(
        self,
        func: Callable,
        bot: "Bot",
        event: Any,
        args: Optional[List[str]] = None,
        permission_granted: Optional[bool] = None
    ):
        """
        智能执行事件处理器，并注入所需参数
        """
        sig = inspect.signature(func)
        params = sig.parameters
        kwargs: Dict[str, Any] = {}

        if "bot" in params:
            kwargs["bot"] = bot
        if "event" in params:
            kwargs["event"] = event
        if "ctx" in params:
            kwargs["ctx"] = event
        if "args" in params and args is not None:
            kwargs["args"] = args
        if "permission_granted" in params and permission_granted is not None:
            kwargs["permission_granted"] = permission_granted

        if inspect.iscoroutinefunction(func):
            result = await func(**kwargs)
        else:
            # 如果是同步函数，则放入线程池执行
            result = await run_in_thread_pool(func, **kwargs)
        return result is True


class MessageHandler(BaseHandler):
    """
    消息事件处理器
    """
    def __init__(self, prefixes: Tuple[str, ...]):
        super().__init__()
        self.prefixes = prefixes
        self.commands: Dict[str, Dict] = {}
        self.message_handlers: List[Dict[str, Any]] = []
        # 平台感知分发（阶段 2/3）：platform -> handlers / commands
        # 内部存储原始桶（含通配符 "*"），对外通过只读视图按平台合并读取
        self._platform_handlers: Dict[str, List[Dict[str, Any]]] = {}
        self._platform_commands: Dict[str, Dict[str, Dict]] = {}
        self._hint_limiter = HintRateLimiter()

    @property
    def platform_handlers(self) -> Mapping:
        return _PlatformHandlerView(self._platform_handlers)

    @property
    def platform_commands(self) -> Mapping:
        return _PlatformCommandView(self._platform_commands)

    def clear(self):
        """
        清空所有已注册的消息和命令处理器
        """
        self.commands.clear()
        self.message_handlers.clear()
        self._platform_handlers.clear()
        self._platform_commands.clear()

    def unregister_by_plugin_name(self, plugin_name: str):
        """
        根据插件名卸载相关的消息和命令处理器
        """
        # 卸载命令
        commands_to_remove = [name for name, info in self.commands.items() if info["plugin_name"] == plugin_name]
        for name in commands_to_remove:
            del self.commands[name]
        
        # 卸载通用消息处理器
        self.message_handlers = [h for h in self.message_handlers if h["plugin_name"] != plugin_name]
        for platform in list(self._platform_handlers):
            self._platform_handlers[platform] = [
                h for h in self._platform_handlers[platform] if h["plugin_name"] != plugin_name
            ]
        for platform in list(self._platform_commands):
            self._platform_commands[platform] = {
                k: v for k, v in self._platform_commands[platform].items()
                if v.get("plugin_name") != plugin_name
            }

    def on_message(self, **kwargs) -> Callable:
        """
        注册通用消息处理器
        
        Args:
            priority: 处理器优先级，数值越小优先级越高，默认为 10
            block: 是否阻断后续处理器，默认为 False
        """
        priority = kwargs.get('priority', 10)
        block = kwargs.get('block', False)
        
        def decorator(func: Callable) -> Callable:
            module = inspect.getmodule(func)
            plugin_name = module.__name__ if module else "Unknown"
            self.message_handlers.append({
                "func": func, 
                "plugin_name": plugin_name,
                "priority": priority,
                "block": block
            })
            return func
        return decorator

    def command(
        self,
        *names: str,
        permission: Optional[Permission] = None,
        override_permission_check: bool = False
    ) -> Callable:
        """
        注册命令处理器
        """
        def decorator(func: Callable) -> Callable:
            module = inspect.getmodule(func)
            plugin_name = module.__name__ if module else "Unknown"
            for name in names:
                self.commands[name] = {
                    "func": func,
                    "permission": permission,
                    "override_permission_check": override_permission_check,
                    "plugin_name": plugin_name,
                }
            return func
        return decorator

    def register_platform_message(
        self,
        plugin_name: str,
        platforms: Any,
        func: Callable,
        *,
        priority: int = 10,
        block: bool = False,
    ) -> None:
        """注册平台感知通用消息处理器；支持通配符 ``"*"`` 表示所有平台。"""
        for platform in normalize_platforms(platforms):
            self._platform_handlers.setdefault(platform, []).append(
                {
                    "func": func,
                    "plugin_name": plugin_name,
                    "priority": priority,
                    "block": block,
                }
            )

    def register_platform_command(
        self,
        plugin_name: str,
        platforms: Any,
        names: List[str],
        func: Callable,
        *,
        permission: Optional[Permission] = None,
        override_permission_check: bool = False,
    ) -> None:
        """注册平台感知指令；支持通配符 ``"*"`` 表示所有平台（含未来新增适配器）。"""
        for platform in normalize_platforms(platforms):
            bucket = self._platform_commands.setdefault(platform, {})
            for name in names:
                bucket[name] = {
                    "func": func,
                    "permission": permission,
                    "override_permission_check": override_permission_check,
                    "plugin_name": plugin_name,
                }

    def iter_platform_command_entries(self) -> Iterator[Dict[str, Any]]:
        for bucket in self._platform_commands.values():
            yield from bucket.values()

    def iter_platform_handler_entries(self) -> Iterator[Dict[str, Any]]:
        for bucket in self._platform_handlers.values():
            yield from bucket

    def platform_message(self, platforms, **kwargs) -> Callable:
        """注册平台感知的通用消息处理器（CommandContext 分发）。"""
        priority = kwargs.get('priority', 10)
        block = kwargs.get('block', False)

        def decorator(func: Callable) -> Callable:
            module = inspect.getmodule(func)
            plugin_name = module.__name__ if module else "Unknown"
            self.register_platform_message(
                plugin_name, platforms, func, priority=priority, block=block
            )
            return func

        return decorator

    def platform_command(
        self,
        platforms,
        *names: str,
        permission: Optional[Permission] = None,
        override_permission_check: bool = False,
    ) -> Callable:
        """注册平台感知的指令（CommandContext 分发）。"""
        def decorator(func: Callable) -> Callable:
            module = inspect.getmodule(func)
            plugin_name = module.__name__ if module else "Unknown"
            self.register_platform_command(
                plugin_name,
                platforms,
                list(names),
                func,
                permission=permission,
                override_permission_check=override_permission_check,
            )
            return func

        return decorator

    def _merged_platform_handlers(self, platform: str) -> List[Dict[str, Any]]:
        """合并平台专属、通配符与旧全局处理器（去重并保持优先级）。"""
        handlers: List[Dict[str, Any]] = []
        seen = set()
        for key in (platform, WILDCARD_PLATFORM, ""):
            for handler in self._platform_handlers.get(key, []):
                ident = (
                    id(handler.get("func")),
                    handler.get("plugin_name"),
                    handler.get("priority", 10),
                    bool(handler.get("block", False)),
                )
                if ident in seen:
                    continue
                seen.add(ident)
                handlers.append(handler)
        handlers.sort(key=lambda h: h.get("priority", 10))
        return handlers

    def _find_platform_command(self, platform: str, command_name: str) -> Optional[Dict[str, Any]]:
        for key in (platform, WILDCARD_PLATFORM, ""):
            info = self._platform_commands.get(key, {}).get(command_name)
            if info:
                return info
        # 旧式 @command / matcher.command 注册的处理器也自动适用于所有平台
        return self.commands.get(command_name)

    async def handle(self, bot: "Bot", event: Any):
        """
        处理消息事件，分发给命令处理器或通用消息处理器
        """
        # 原子化地增加接收消息总数
        try:
            lua_script = "return redis.call('INCR', KEYS[1])"
            await redis_manager.execute_lua_script(
                script=lua_script,
                keys=["neobot:stats:messages_received"],
                args=[]
            )
        except Exception as e:
            logger.error(f"接收消息计数失败: {e}")

        # 按优先级排序消息处理器（旧注册 + QQ 平台注册 + 通配符注册合并，数值越小优先级越高）
        sorted_handlers = sorted(
            list(self.message_handlers) + self._merged_platform_handlers("qq"),
            key=lambda h: h.get("priority", 10),
        )
        dispatch_logger = ModuleLogger("EventDispatch")
        dispatch_logger.debug(f"[EventDispatch:TRACE] 开始分发消息事件: raw='{raw_message_preview(event)}', handlers={len(sorted_handlers)}")

        for handler_info in sorted_handlers:
            consumed = await self._run_handler(handler_info["func"], bot, event)
            handler_block = handler_info.get("block", False)
            dispatch_logger.debug(f"[EventDispatch:TRACE] handler 返回: consumed={consumed}, block={handler_block}")
            if consumed or handler_block:
                if handler_block and not consumed:
                    dispatch_logger.warning(
                        f"[EventDispatch] handler 阻断事件分发: plugin={handler_info['plugin_name']}, "
                        f"priority={handler_info.get('priority', 10)}, "
                        f"raw_message='{raw_message_preview(event)}'"
                    )
                return

        raw_text = raw_message_text(event).strip()
        if not raw_text:
            dispatch_logger.debug("[EventDispatch:TRACE] 无 raw_message，跳过命令匹配")
            return

        prefix_found = next((p for p in self.prefixes if raw_text.startswith(p)), None)

        if not prefix_found:
            dispatch_logger.debug(f"[EventDispatch:TRACE] 未匹配命令前缀，跳过: raw='{raw_text[:60]}'")
            return

        command_parts = raw_text[len(prefix_found):].split()
        if not command_parts:
            return

        command_name = command_parts[0]
        args = command_parts[1:]

        if command_name in self.commands:
            dispatch_logger.debug(f"[EventDispatch:TRACE] 匹配命令: /{command_name}, args={args}")
            command_info = self.commands[command_name]
            func = command_info["func"]
            permission = command_info.get("permission")
            override_check = command_info.get("override_permission_check", False)

            permission_granted = True
            if permission:
                permission_granted = await permission_manager.check_permission(
                    event.user_id, permission, platform="qq"
                )

            if not permission_granted and not override_check:
                permission_name = permission.name if isinstance(permission, Permission) else permission
                message_template = global_config.bot.permission_denied_message
                await bot.send(event, message_template.format(permission_name=permission_name))
                return

            # 在执行指令前，增加指令调用次数
            try:
                lua_script = "return redis.call('HINCRBY', KEYS[1], ARGV[1], 1)"
                await redis_manager.execute_lua_script(
                    script=lua_script,
                    keys=["neobot:command_stats"],
                    args=[command_name]
                )
            except Exception as e:
                logger.error(f"指令 /{command_name} 调用次数统计失败: {e}")

            await self._run_handler(
                func,
                bot,
                event,
                args=args,
                permission_granted=permission_granted
            )
        else:
            dispatch_logger.debug(f"[EventDispatch:TRACE] 命令未注册: /{command_name}")
            # 阶段 2/3：QQ 平台指令桥（含通配符注册的跨平台插件）
            if (
                self._platform_commands.get("qq")
                or self._platform_commands.get(WILDCARD_PLATFORM)
                or self._platform_commands.get("")
            ):
                from neobot.core.messaging.context import CommandContext
                ctx = CommandContext.from_onebot_event(event, bot)
                await self._dispatch_platform_commands(ctx)
            else:
                await self._maybe_unknown_hint(bot, event, command_name, platform="qq")

    async def handle_platform(self, ctx: Any):
        """
        平台感知分发：只运行该平台注册的消息处理器与指令。
        ctx 为 CommandContext（属性与 MessageEvent 兼容）。
        """
        dispatch_logger = ModuleLogger("EventDispatch")
        dispatch_logger.debug(
            f"[PlatformDispatch:TRACE] platform={getattr(ctx, 'platform', '?')}, "
            f"raw='{raw_message_preview(ctx)}'"
        )

        handlers = self._merged_platform_handlers(getattr(ctx, "platform", ""))
        for handler_info in handlers:
            consumed = await self._run_handler(handler_info["func"], ctx.bot, ctx)
            if consumed or handler_info.get("block", False):
                return

        raw_text = raw_message_text(ctx).strip()
        prefix_found = next((p for p in self.prefixes if raw_text.startswith(p)), None)
        if not prefix_found:
            return
        await self._dispatch_platform_commands(ctx, raw_text=raw_text, prefix_found=prefix_found)

    async def _dispatch_platform_commands(self, ctx: Any, raw_text: str = "", prefix_found: str = ""):
        """平台指令分发（command 名匹配 + 权限 + 执行）。"""
        dispatch_logger = ModuleLogger("EventDispatch")

        if not raw_text:
            raw_text = raw_message_text(ctx).strip()
        if not prefix_found:
            prefix_found = next((p for p in self.prefixes if raw_text.startswith(p)), None)
        if not prefix_found:
            return
        parts = raw_text[len(prefix_found):].split()
        if not parts:
            return
        command_name, args = parts[0], parts[1:]

        platform = getattr(ctx, "platform", "")
        command_info = self._find_platform_command(platform, command_name)
        if not command_info:
            dispatch_logger.debug(f"[PlatformDispatch] 平台 {platform} 未注册指令 /{command_name}")
            await self._maybe_unknown_hint(
                getattr(ctx, "bot", None),
                ctx,
                command_name,
                platform=platform or "qq",
            )
            return

        func = command_info["func"]
        permission = command_info.get("permission")
        override_check = command_info.get("override_permission_check", False)

        permission_granted = True
        if permission:
            permission_granted = await permission_manager.check_permission(
                ctx.user_id, permission, platform=platform or "qq"
            )

        if not permission_granted and not override_check:
            permission_name = permission.name if isinstance(permission, Permission) else permission
            template = global_config.bot.permission_denied_message
            await ctx.reply(template.format(permission_name=permission_name))
            return

        await self._run_handler(func, ctx.bot, ctx, args=args, permission_granted=permission_granted)

    def _known_command_names(self, platform: str) -> List[str]:
        names = set(self.commands)
        for key in (platform, WILDCARD_PLATFORM, ""):
            names.update(self._platform_commands.get(key, {}))
        return list(names)

    async def _maybe_unknown_hint(self, bot: Any, event: Any, command_name: str, platform: str = "qq") -> None:
        """接近已有指令时给一句提示；忽略名单或差得远则不说话。同一群有冷却。"""
        try:
            ignore = list(global_config.bot.unknown_command_ignore)
            interval = float(global_config.bot.unknown_command_hint_interval)
        except Exception:
            from .unknown_command import DEFAULT_IGNORE
            ignore = list(DEFAULT_IGNORE)
            interval = 60.0
        suggestion = suggest_command(command_name, self._known_command_names(platform), ignore)
        if not suggestion:
            return
        group_id = getattr(event, "group_id", None)
        if group_id:
            key = f"group:{group_id}"
        else:
            key = f"user:{getattr(event, 'user_id', 0)}"
        if not self._hint_limiter.allow(key, interval):
            return
        text = f"你是不是想用 /{suggestion} ？"
        reply = getattr(event, "reply", None)
        if reply is not None:
            await reply(text)
            return
        if bot is not None:
            await bot.send(event, text)


class NoticeHandler(BaseHandler):
    """
    通知事件处理器
    """
    def clear(self):
        self.handlers.clear()

    def unregister_by_plugin_name(self, plugin_name: str):
        """
        根据插件名卸载相关的通知处理器
        """
        self.handlers = [h for h in self.handlers if h["plugin_name"] != plugin_name]

    def register(self, notice_type: Optional[str] = None) -> Callable:
        """
        注册通知处理器
        """
        def decorator(func: Callable) -> Callable:
            module = inspect.getmodule(func)
            plugin_name = module.__name__ if module else "Unknown"
            self.handlers.append({"type": notice_type, "func": func, "plugin_name": plugin_name})
            return func
        return decorator

    async def handle(self, bot: "Bot", event: Any):
        """
        处理通知事件
        """
        for handler in self.handlers:
            if handler["type"] is None or handler["type"] == event.notice_type:
                await self._run_handler(handler["func"], bot, event)


class RequestHandler(BaseHandler):
    """
    请求事件处理器
    """
    def clear(self):
        self.handlers.clear()

    def unregister_by_plugin_name(self, plugin_name: str):
        """
        根据插件名卸载相关的请求处理器
        """
        self.handlers = [h for h in self.handlers if h["plugin_name"] != plugin_name]

    def register(self, request_type: Optional[str] = None) -> Callable:
        """
        注册请求处理器
        """
        def decorator(func: Callable) -> Callable:
            module = inspect.getmodule(func)
            plugin_name = module.__name__ if module else "Unknown"
            self.handlers.append({"type": request_type, "func": func, "plugin_name": plugin_name})
            return func
        return decorator

    async def handle(self, bot: "Bot", event: Any):
        """
        处理请求事件
        """
        for handler in self.handlers:
            if handler["type"] is None or handler["type"] == event.request_type:
                await self._run_handler(handler["func"], bot, event)
