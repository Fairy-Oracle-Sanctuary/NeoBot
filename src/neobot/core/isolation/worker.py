#!/usr/bin/env python3
"""
进程隔离插件 Worker。

由父进程以 ``python -I -B worker.py`` 启动，不导入 neobot.core / config / 密钥环境，
只加载被隔离插件包，并通过 stdin/stdout 上的 JSON 行协议与父进程通信。

协议：
  ← {"type":"init","config":{...}}
  → {"type":"ready","handlers":[...],"hooks":{...},"manifest":{...}}
  ← {"id":N,"op":"invoke","handler":"cmd:0:foo","event":{...},"args":[...],"permission_granted":true}
  → {"id":N,"ok":true,"consumed":false,"actions":[...]}
  ← {"id":N,"op":"lifecycle","kind":"startup"}
  → {"id":N,"ok":true,"actions":[],"errors":[]}
  ← {"id":N,"op":"exit"}
  → {"id":N,"ok":true}

插件若直接 print 到 stdout 会被重定向到 stderr，避免污染协议。
"""
from __future__ import annotations

import asyncio
import contextvars
import enum
import importlib.util
import inspect
import json
import os
import sys
import traceback
import types

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from guard import ensure_audit_hook, plugin_scope  # noqa: E402
from policy import (  # noqa: E402
    IsolationLimits,
    IsolationPolicy,
    PluginCapabilityError,
    PluginIsolationError,
)

# 保存协议输出流，把用户代码的 stdout 重定向到 stderr
_PROTOCOL_OUT = sys.stdout
sys.stdout = sys.stderr
sys.__stdout__ = sys.stderr
_PROTOCOL_LOCK = None
try:
    import threading

    _PROTOCOL_LOCK = threading.Lock()
except Exception:  # pragma: no cover
    pass


def _send(payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=False, default=str)
    if _PROTOCOL_LOCK is not None:
        with _PROTOCOL_LOCK:
            _PROTOCOL_OUT.write(line + "\n")
            _PROTOCOL_OUT.flush()
    else:  # pragma: no cover
        _PROTOCOL_OUT.write(line + "\n")
        _PROTOCOL_OUT.flush()


# ── 动作收集 ────────────────────────────────────────────────────────

_actions: contextvars.ContextVar = contextvars.ContextVar("neobot_worker_actions", default=None)

# 父进程下发的插件独立配置（仅当前插件自己的配置）与插件名
_PLUGIN_SETTINGS: dict = {}
_WORKER_PLUGIN_NAME: str = ""


def _merge_worker_config(base, override):
    result = dict(base or {})
    for key, value in (override or {}).items():
        existing = result.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            result[key] = _merge_worker_config(existing, value)
        else:
            result[key] = value
    return result


def _record_action(action: dict) -> None:
    bucket = _actions.get()
    if bucket is None:
        raise RuntimeError("插件动作只能在处理器或生命周期钩子执行期间调用")
    bucket.append(action)


def _serialize_message(message) -> dict:
    if isinstance(message, MessageSegment):
        return {"type": "segment", "segment_type": message.type, "data": message.data}
    if isinstance(message, str):
        return {"type": "text", "text": message}
    if isinstance(message, (list, tuple)):
        return {"type": "list", "items": [_serialize_message(item) for item in message]}
    return {"type": "text", "text": str(message)}


# ── 轻量插件 API shim ───────────────────────────────────────────────

_HANDLERS: list = []
_HOOKS: dict = {"startup": [], "shutdown": []}
_MANIFEST: dict = {}


class MessageSegment:
    """进程隔离模式下的消息段替身（通过动作回传父进程发送）。"""

    def __init__(self, type: str, data: dict | None = None):
        self.type = type
        self.data = dict(data or {})

    @property
    def plain_text(self) -> str:
        return self.data.get("text", "") if self.type == "text" else ""

    @staticmethod
    def text(text: str) -> "MessageSegment":
        return MessageSegment("text", {"text": text})

    @staticmethod
    def image(file: str, *args, **kwargs) -> "MessageSegment":
        data = {"file": file}
        if kwargs.get("image_type"):
            data["type"] = kwargs["image_type"]
        return MessageSegment("image", data)

    @staticmethod
    def at(user_id, name: str | None = None) -> "MessageSegment":
        data = {"qq": str(user_id)}
        if name:
            data["name"] = name
        return MessageSegment("at", data)

    @staticmethod
    def face(id) -> "MessageSegment":
        return MessageSegment("face", {"id": str(id)})

    @staticmethod
    def record(file, *args, **kwargs) -> "MessageSegment":
        return MessageSegment("record", {"file": str(file)})

    @staticmethod
    def video(file, *args, **kwargs) -> "MessageSegment":
        return MessageSegment("video", {"file": str(file)})

    @staticmethod
    def file(file, *args, **kwargs) -> "MessageSegment":
        return MessageSegment("file", {"file": str(file)})

    @staticmethod
    def reply(id) -> "MessageSegment":
        return MessageSegment("reply", {"id": str(id)})

    def __str__(self) -> str:
        if self.type == "text":
            return self.data.get("text", "")
        params = ",".join(f"{k}={v}" for k, v in self.data.items())
        return f"[CQ:{self.type},{params}]" if params else f"[CQ:{self.type}]"

    def __add__(self, other):
        if isinstance(other, MessageSegment):
            return [self, other]
        if isinstance(other, str):
            return [self, MessageSegment.text(other)]
        if isinstance(other, list):
            return [self] + other
        return NotImplemented

    def __radd__(self, other):
        if isinstance(other, MessageSegment):
            return [other, self]
        if isinstance(other, str):
            return [MessageSegment.text(other), self]
        if isinstance(other, list):
            return other + [self]
        return NotImplemented


class _ProxyEvent:
    """传给隔离插件处理器的事件代理（只读快照 + reply 动作）。"""

    def __init__(self, data: dict):
        self._extra = {}
        for key, value in (data or {}).items():
            if isinstance(value, dict) and key == "sender":
                value = types.SimpleNamespace(**value)
            setattr(self, key, value)
        self._raw = data or {}

    async def reply(self, message, auto_escape: bool = False):
        _record_action({"kind": "reply", "message": _serialize_message(message)})

    def get(self, key: str, default=None):
        return self._extra.get(key, default)

    def set(self, key: str, value) -> None:
        self._extra[key] = value


class BotProxy:
    """进程隔离模式下的 Bot 代理：仅支持常用的发送方法。"""

    def __init__(self, self_id=0):
        self.self_id = self_id

    async def send(self, event, message):
        _record_action({"kind": "reply", "message": _serialize_message(message)})

    async def send_group_msg(self, group_id, message, **kwargs):
        _record_action(
            {
                "kind": "send_group",
                "group_id": group_id,
                "message": _serialize_message(message),
            }
        )

    async def send_private_msg(self, user_id, message, **kwargs):
        _record_action(
            {
                "kind": "send_private",
                "user_id": user_id,
                "message": _serialize_message(message),
            }
        )

    async def send_msg(self, message_type, message, **kwargs):
        if message_type == "group" and "group_id" in kwargs:
            await self.send_group_msg(kwargs["group_id"], message)
        elif "user_id" in kwargs:
            await self.send_private_msg(kwargs["user_id"], message)
        else:
            _record_action({"kind": "reply", "message": _serialize_message(message)})

    def __getattr__(self, name: str):
        raise AttributeError(
            f"进程隔离模式下 Bot 代理不支持 {name!r}；仅支持 send/send_group_msg/send_private_msg"
        )


class _EventPlaceholder:
    def __init__(self, *args, **kwargs):
        pass


class _Placeholder:
    """未知符号占位（避免仅用于类型注解的导入直接失败）。"""

    def __init__(self, *args, **kwargs):
        pass

    def __call__(self, *args, **kwargs):
        return _Placeholder()

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _Placeholder()


class _UnavailableService:
    """进程隔离模式下不可直接使用的核心服务/配置。"""

    __slots__ = ("_name",)

    def __init__(self, name: str):
        self._name = name

    def _deny(self, *args, **kwargs):
        raise PluginIsolationError(
            f"进程隔离模式下插件不能直接使用 {self._name!r}（核心服务与密钥仅在主进程可用）"
        )

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        self._deny()

    def __call__(self, *args, **kwargs):
        self._deny()


class _ShimLogger:
    def __init__(self, name: str = "Plugin"):
        self.name = name

    def _emit(self, level: str, message, *args, **kwargs) -> None:
        text = str(message)
        if args:
            try:
                text = text.format(*args)
            except Exception:
                text = text + " " + " ".join(str(a) for a in args)
        print(f"[{level}][{self.name}] {text}", file=sys.stderr, flush=True)

    def debug(self, message, *args, **kwargs):
        self._emit("DEBUG", message, *args, **kwargs)

    def info(self, message, *args, **kwargs):
        self._emit("INFO", message, *args, **kwargs)

    def success(self, message, *args, **kwargs):
        self._emit("SUCCESS", message, *args, **kwargs)

    def warning(self, message, *args, **kwargs):
        self._emit("WARNING", message, *args, **kwargs)

    warn = warning

    def error(self, message, *args, **kwargs):
        self._emit("ERROR", message, *args, **kwargs)

    def exception(self, message, *args, **kwargs):
        self._emit("ERROR", message, *args, **kwargs)
        print(traceback.format_exc(), file=sys.stderr, flush=True)


logger = _ShimLogger("Plugin")
ModuleLogger = _ShimLogger


class Permission(enum.Enum):
    """与框架 Permission 语义一致的轻量枚举（value 用于父进程重建）。"""

    USER = "user"
    OP = "op"
    ADMIN = "admin"


class PluginManifest:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)

    def to_dict(self):
        return dict(self.__dict__)


class PluginManifestError(ValueError):
    pass


API_VERSION = "1"


def define_plugin(
    name,
    description="",
    usage="",
    version="0.1.0",
    author="",
    api_version=API_VERSION,
    dependencies=None,
):
    if not isinstance(name, str) or not name:
        raise PluginManifestError("插件名不能为空")
    if api_version != API_VERSION:
        raise PluginManifestError(f"不支持的插件 API 契约版本: {api_version!r}")
    manifest = PluginManifest(
        name=name,
        description=description,
        usage=usage,
        version=version,
        author=author,
        api_version=api_version,
        dependencies=list(dependencies or []),
    )
    _MANIFEST.clear()
    _MANIFEST.update(manifest.to_dict())
    return manifest


def resolve_manifest(module):
    return getattr(module, "plugin_manifest", None)


def is_contract_plugin(module):
    return getattr(module, "plugin_manifest", None) is not None


def _permission_to_str(permission):
    if permission is None:
        return None
    if isinstance(permission, Permission):
        return permission.value
    return getattr(permission, "value", str(permission).lower())


def _register_handler(kind: str, func, meta: dict):
    hid = f"{kind}:{len(_HANDLERS)}:{getattr(func, '__name__', 'handler')}"
    _HANDLERS.append({"id": hid, "kind": kind, "func": func, "meta": meta})
    return func


def command(*names, permission=None, override_permission_check=False):
    def decorator(func):
        return _register_handler(
            "command",
            func,
            {
                "names": list(names),
                "permission": _permission_to_str(permission),
                "override_permission_check": bool(override_permission_check),
            },
        )

    return decorator


def platform_command(platforms, *names, permission=None, override_permission_check=False):
    if isinstance(platforms, str):
        platforms = [platforms]

    def decorator(func):
        return _register_handler(
            "platform_command",
            func,
            {
                "platforms": list(platforms),
                "names": list(names),
                "permission": _permission_to_str(permission),
                "override_permission_check": bool(override_permission_check),
            },
        )

    return decorator


def on_message(**kwargs):
    def decorator(func):
        return _register_handler(
            "on_message",
            func,
            {
                "priority": kwargs.get("priority", 10),
                "block": bool(kwargs.get("block", False)),
            },
        )

    return decorator


def platform_message(platforms, **kwargs):
    if isinstance(platforms, str):
        platforms = [platforms]

    def decorator(func):
        return _register_handler(
            "platform_message",
            func,
            {
                "platforms": list(platforms),
                "priority": kwargs.get("priority", 10),
                "block": bool(kwargs.get("block", False)),
            },
        )

    return decorator


def on_notice(notice_type=None):
    def decorator(func):
        return _register_handler("on_notice", func, {"notice_type": notice_type})

    return decorator


def on_request(request_type=None):
    def decorator(func):
        return _register_handler("on_request", func, {"request_type": request_type})

    return decorator


def on_startup(func):
    _HOOKS["startup"].append(func)
    return func


def on_shutdown(func):
    _HOOKS["shutdown"].append(func)
    return func


def _method_command(name, *aliases, permission=None, override_permission_check=False):
    def decorator(func):
        func._ro_command_meta = {
            "names": (name,) + aliases,
            "permission": permission,
            "override_permission_check": override_permission_check,
        }
        return func

    return decorator


class Plugin:
    """类风格插件基类（进程隔离模式简化实现）。"""

    def __init__(self):
        self._register_handlers()

    def _register_handlers(self):
        for _name, method in inspect.getmembers(self, predicate=inspect.ismethod):
            meta = getattr(method, "_ro_command_meta", None)
            if meta:
                command(
                    *meta["names"],
                    permission=meta.get("permission"),
                    override_permission_check=meta.get("override_permission_check", False),
                )(method)
            if getattr(method, "_ro_on_message_meta", None) is not None:
                on_message()(method)
            if getattr(method, "_ro_on_notice_meta", None) is not None:
                on_notice(getattr(method, "_ro_on_notice_meta", {}).get("notice_type"))(method)
            if getattr(method, "_ro_on_request_meta", None) is not None:
                on_request(getattr(method, "_ro_on_request_meta", {}).get("request_type"))(method)

    async def send(self, event, message):
        await event.reply(message)

    async def reply(self, event, message):
        await event.reply(message)


class SimplePlugin(Plugin):
    """简化插件基类（进程隔离模式：公共方法自动注册为指令）。"""

    def _register_handlers(self):
        super()._register_handlers()
        for name, method in inspect.getmembers(self, predicate=inspect.ismethod):
            if name.startswith("_") or name in ("send", "reply"):
                continue
            if any(
                hasattr(method, attr)
                for attr in (
                    "_ro_command_meta",
                    "_ro_on_message_meta",
                    "_ro_on_notice_meta",
                    "_ro_on_request_meta",
                )
            ):
                continue
            self._register_simple_command(name, method)

    def _register_simple_command(self, name, method):
        sig = inspect.signature(method)

        async def wrapper(event, args):
            params = list(sig.parameters.values())[1:]
            call_args = [event]
            for index, param in enumerate(params):
                if index < len(args):
                    value = args[index]
                    if param.annotation is int:
                        value = int(value)
                    elif param.annotation is float:
                        value = float(value)
                    call_args.append(value)
                elif param.default is not inspect.Parameter.empty:
                    call_args.append(param.default)
            result = await method(*call_args)
            if result is not None:
                await event.reply(str(result))

        wrapper.__name__ = name
        command(name)(wrapper)


def _make_module(name: str, attrs: dict | None = None, fallback=None):
    module = types.ModuleType(name)
    module.__path__ = []  # 允许作为包/子模块被导入
    for key, value in (attrs or {}).items():
        setattr(module, key, value)
    if fallback is not None:
        module.__getattr__ = fallback  # type: ignore[attr-defined]
    return module


def _placeholder_getattr(name: str):
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(name)
    return _Placeholder


_SERVICES = (
    "redis_manager",
    "image_manager",
    "bot_manager",
    "plugin_manager",
    "permission_manager",
    "message_bus",
    "download_to_local",
    "get_local_file_server",
    "run_in_thread_pool",
    "global_config",
    "input_validator",
)


def _install_plugin_api_shim() -> None:
    services_stub = {name: _UnavailableService(name) for name in _SERVICES if name != "run_in_thread_pool"}

    async def _run_in_thread_pool(sync_func, *args, **kwargs):
        return await asyncio.to_thread(sync_func, *args, **kwargs)

    services_stub["run_in_thread_pool"] = _run_in_thread_pool

    class _InputValidator:
        def validate_http_url(self, url, **kwargs):
            try:
                from urllib.parse import urlparse

                parsed = urlparse(str(url))
                return parsed.scheme in ("http", "https") and bool(parsed.hostname)
            except Exception:
                return False

        def validate_url(self, url, **kwargs):
            return self.validate_http_url(url)

    validator_stub = _InputValidator()

    decorators_mod = _make_module(
        "neobot.plugin_api.decorators",
        {
            "command": command,
            "platform_command": platform_command,
            "on_message": on_message,
            "platform_message": platform_message,
            "on_notice": on_notice,
            "on_request": on_request,
        },
    )
    lifecycle_mod = _make_module(
        "neobot.plugin_api.lifecycle",
        {"on_startup": on_startup, "on_shutdown": on_shutdown},
    )
    manifest_mod = _make_module(
        "neobot.plugin_api.manifest",
        {
            "API_VERSION": API_VERSION,
            "PluginManifest": PluginManifest,
            "PluginManifestError": PluginManifestError,
            "define_plugin": define_plugin,
            "resolve_manifest": resolve_manifest,
            "is_contract_plugin": is_contract_plugin,
        },
    )
    plugin_mod = _make_module(
        "neobot.plugin_api.plugin",
        {
            "Plugin": Plugin,
            "SimplePlugin": SimplePlugin,
            "command": _method_command,
            "on_message": lambda: (lambda fn: setattr(fn, "_ro_on_message_meta", {}) or fn),
            "on_notice": lambda notice_type=None: (
                lambda fn: setattr(fn, "_ro_on_notice_meta", {"notice_type": notice_type}) or fn
            ),
            "on_request": lambda request_type=None: (
                lambda fn: setattr(fn, "_ro_on_request_meta", {"request_type": request_type}) or fn
            ),
            "Permission": Permission,
        },
    )
    events_mod = _make_module(
        "neobot.plugin_api.events",
        {"MessageEvent": _ProxyEvent, "EventType": _Placeholder},
        fallback=_placeholder_getattr,
    )
    message_mod = _make_module(
        "neobot.plugin_api.message",
        {
            "MessageSegment": MessageSegment,
            "PlatformSegment": _Placeholder,
            "PlatformMessage": _Placeholder,
        },
    )
    permission_mod = _make_module("neobot.plugin_api.permission", {"Permission": Permission})
    logger_mod = _make_module(
        "neobot.plugin_api.logger", {"logger": logger, "ModuleLogger": ModuleLogger}
    )
    bot_mod = _make_module("neobot.plugin_api.bot", {"Bot": BotProxy})

    class _WorkerPluginConfig:
        __slots__ = ()

        def get(self, name, *, defaults=None, model=None):
            if name != _WORKER_PLUGIN_NAME:
                raise PluginIsolationError(
                    f"插件 {_WORKER_PLUGIN_NAME!r} 只能读取自身配置，禁止访问插件 {name!r} 的配置"
                )
            merged = _merge_worker_config(defaults or {}, _PLUGIN_SETTINGS)
            if model is None:
                return merged
            return model.model_validate(merged)

    plugin_config_stub = _WorkerPluginConfig()
    config_mod = _make_module(
        "neobot.plugin_api.config",
        {"global_config": services_stub["global_config"], "plugin_config": plugin_config_stub},
    )
    services_mod = _make_module("neobot.plugin_api.services", dict(services_stub))
    validator_mod = _make_module(
        "neobot.plugin_api.validator",
        {"input_validator": validator_stub, "InputValidator": _InputValidator},
    )
    mcc_mod = _make_module(
        "neobot.plugin_api.mcc",
        {
            "mcc": _UnavailableService("mcc"),
            "mcc_manager": _UnavailableService("mcc_manager"),
            "MccServiceClient": _Placeholder,
            "McpAdapter": _Placeholder,
            "McpAdapterManager": _Placeholder,
        },
        fallback=_placeholder_getattr,
    )

    api_attrs = {
        "API_VERSION": API_VERSION,
        "__version__": "1.0.0-isolated",
        "command": command,
        "platform_command": platform_command,
        "on_message": on_message,
        "platform_message": platform_message,
        "on_notice": on_notice,
        "on_request": on_request,
        "on_startup": on_startup,
        "on_shutdown": on_shutdown,
        "plugin_manifest": None,
        "PluginManifest": PluginManifest,
        "PluginManifestError": PluginManifestError,
        "define_plugin": define_plugin,
        "resolve_manifest": resolve_manifest,
        "MessageSegment": MessageSegment,
        "PlatformSegment": _Placeholder,
        "PlatformMessage": _Placeholder,
        "Bot": BotProxy,
        "Permission": Permission,
        "Plugin": Plugin,
        "SimplePlugin": SimplePlugin,
        "logger": logger,
        "ModuleLogger": ModuleLogger,
        "MessageEvent": _ProxyEvent,
        "input_validator": validator_stub,
        "InputValidator": _InputValidator,
    }
    api_attrs.update(services_stub)
    api_attrs["input_validator"] = validator_stub
    api_attrs["InputValidator"] = _InputValidator
    api_attrs["plugin_config"] = plugin_config_stub

    api_mod = _make_module("neobot.plugin_api", api_attrs, fallback=_placeholder_getattr)
    for sub in (
        decorators_mod,
        lifecycle_mod,
        manifest_mod,
        plugin_mod,
        events_mod,
        message_mod,
        permission_mod,
        logger_mod,
        bot_mod,
        config_mod,
        services_mod,
        validator_mod,
        mcc_mod,
    ):
        setattr(api_mod, sub.__name__.rsplit(".", 1)[-1], sub)
        sys.modules[sub.__name__] = sub
    sys.modules["neobot.plugin_api"] = api_mod

    neobot_pkg = _make_module("neobot")
    neobot_pkg.__version__ = "0.1.0"
    neobot_plugins = _make_module("neobot.plugins")
    neobot_pkg.plugins = neobot_plugins
    neobot_pkg.plugin_api = api_mod
    sys.modules["neobot"] = neobot_pkg
    sys.modules["neobot.plugins"] = neobot_plugins


# ── 资源限制与插件加载 ──────────────────────────────────────────────

def _apply_resource_limits(limits: IsolationLimits) -> None:
    try:
        import resource
    except ImportError:  # Windows / 非 POSIX
        return
    def _set(resource_id, value):
        try:
            soft, hard = resource.getrlimit(resource_id)
            target = value if hard == resource.RLIM_INFINITY else min(value, hard)
            resource.setrlimit(resource_id, (target, hard))
        except (ValueError, OSError):
            pass

    if hasattr(resource, "RLIMIT_CPU"):
        _set(resource.RLIMIT_CPU, max(1, int(limits.cpu_seconds)))
    if hasattr(resource, "RLIMIT_NOFILE"):
        _set(resource.RLIMIT_NOFILE, max(16, int(limits.open_files)))
    if hasattr(resource, "RLIMIT_FSIZE"):
        _set(resource.RLIMIT_FSIZE, 64 * 1024 * 1024)
    if hasattr(resource, "RLIMIT_AS") and limits.memory_mb >= 128:
        # 预留充足虚拟地址空间给 Python 运行时与共享库；限制恶意大内存分配
        _set(resource.RLIMIT_AS, int(limits.memory_mb) * 1024 * 1024)


def _load_plugin(config: dict, policy: IsolationPolicy):
    package_dir = os.path.realpath(config["package_dir"])
    entry = os.path.realpath(os.path.join(package_dir, config["entry"]))
    if os.path.commonpath([package_dir, entry]) != package_dir:
        raise PluginIsolationError("插件入口越出插件包目录")
    module_name = config["module_name"]
    _install_plugin_api_shim()
    sys.modules["neobot.plugins"].__path__ = [os.path.dirname(package_dir)]
    spec = importlib.util.spec_from_file_location(
        module_name, entry, submodule_search_locations=[package_dir]
    )
    if spec is None or spec.loader is None:
        raise PluginIsolationError(f"无法创建插件模块 spec: {entry}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    setattr(sys.modules["neobot.plugins"], config["plugin_name"], module)
    with plugin_scope(policy):
        spec.loader.exec_module(module)
    return module


def _build_event(data: dict) -> _ProxyEvent:
    return _ProxyEvent(data or {})


def _build_bot(event_data: dict) -> BotProxy:
    return BotProxy(self_id=(event_data or {}).get("self_id", 0) or 0)


def _call_handler(func, args: list, event_data: dict, permission_granted, loop):
    event = _build_event(event_data)
    bot = _build_bot(event_data)
    params = inspect.signature(func).parameters
    kwargs = {}
    if "bot" in params:
        kwargs["bot"] = bot
    if "event" in params:
        kwargs["event"] = event
    if "ctx" in params:
        kwargs["ctx"] = event
    if "args" in params:
        kwargs["args"] = list(args or [])
    if "permission_granted" in params and permission_granted is not None:
        kwargs["permission_granted"] = permission_granted
    actions: list = []
    token = _actions.set(actions)
    try:
        if asyncio.iscoroutinefunction(func):
            result = loop.run_until_complete(func(**kwargs))
        else:
            result = func(**kwargs)
            if inspect.isawaitable(result):
                result = loop.run_until_complete(result)
    finally:
        _actions.reset(token)
    return result is True, actions


def _call_hook(func, loop):
    actions: list = []
    token = _actions.set(actions)
    try:
        if asyncio.iscoroutinefunction(func):
            loop.run_until_complete(func())
        else:
            result = func()
            if inspect.isawaitable(result):
                loop.run_until_complete(result)
    finally:
        _actions.reset(token)
    return actions


def main() -> int:
    ensure_audit_hook()
    init_line = sys.stdin.readline()
    if not init_line:
        print("worker 未收到初始化配置", file=sys.stderr)
        return 2
    try:
        init = json.loads(init_line)
        config = init["config"]
    except Exception as exc:
        _send({"type": "error", "error": f"初始化配置非法: {exc}"})
        return 2

    try:
        policy = IsolationPolicy(
            plugin_name=config["plugin_name"],
            plugin_root=config["plugin_root"],
            data_dir=config["data_dir"],
            trust=config.get("trust", "low"),
            requested_permissions=tuple(config.get("requested_permissions", ())),
            capabilities=frozenset(config.get("capabilities", ())),
            isolation="process",
            limits=IsolationLimits.from_dict(config.get("limits")),
            read_roots=tuple(config.get("read_roots", ())),
            writable_roots=tuple(config.get("writable_roots", ())),
        )
        os.makedirs(policy.data_dir, mode=0o700, exist_ok=True)
        os.chdir(policy.plugin_root)
        _apply_resource_limits(policy.limits)
        global _PLUGIN_SETTINGS, _WORKER_PLUGIN_NAME
        _PLUGIN_SETTINGS = config.get("plugin_settings") or {}
        _WORKER_PLUGIN_NAME = config["plugin_name"]
        _load_plugin(config, policy)
    except Exception as exc:
        _send(
            {
                "type": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(),
            }
        )
        return 1

    handlers_meta = [
        {"id": item["id"], "kind": item["kind"], "meta": item["meta"]} for item in _HANDLERS
    ]
    hooks_meta = {
        "startup": [index for index in range(len(_HOOKS["startup"]))],
        "shutdown": [index for index in range(len(_HOOKS["shutdown"]))],
    }
    _send(
        {
            "type": "ready",
            "handlers": handlers_meta,
            "hooks": hooks_meta,
            "manifest": dict(_MANIFEST),
        }
    )

    handlers_by_id = {item["id"]: item for item in _HANDLERS}
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except Exception as exc:
            _send({"type": "error", "error": f"请求 JSON 非法: {exc}"})
            continue
        req_id = request.get("id")
        op = request.get("op")
        try:
            if op == "exit":
                _send({"id": req_id, "ok": True})
                break
            if op == "invoke":
                handler = handlers_by_id.get(request.get("handler"))
                if handler is None:
                    _send({"id": req_id, "ok": False, "error": "未知处理器"})
                    continue
                with plugin_scope(policy):
                    consumed, actions = _call_handler(
                        handler["func"],
                        request.get("args") or [],
                        request.get("event") or {},
                        request.get("permission_granted"),
                        loop,
                    )
                _send(
                    {
                        "id": req_id,
                        "ok": True,
                        "consumed": bool(consumed),
                        "actions": actions,
                    }
                )
            elif op == "lifecycle":
                kind = request.get("kind")
                hooks = _HOOKS.get(kind)
                if hooks is None:
                    _send({"id": req_id, "ok": False, "error": f"未知生命周期类型: {kind}"})
                    continue
                errors = []
                actions: list = []
                for hook in hooks:
                    try:
                        with plugin_scope(policy):
                            actions.extend(_call_hook(hook, loop))
                    except Exception as exc:
                        errors.append(f"{getattr(hook, '__name__', 'hook')}: {type(exc).__name__}: {exc}")
                        print(traceback.format_exc(), file=sys.stderr, flush=True)
                _send(
                    {
                        "id": req_id,
                        "ok": not errors,
                        "actions": actions,
                        "errors": errors,
                    }
                )
            else:
                _send({"id": req_id, "ok": False, "error": f"未知操作: {op}"})
        except PluginCapabilityError as exc:
            _send({"id": req_id, "ok": False, "error": str(exc), "denied": True})
        except Exception as exc:
            print(traceback.format_exc(), file=sys.stderr, flush=True)
            _send(
                {
                    "id": req_id,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    try:
        loop.close()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
