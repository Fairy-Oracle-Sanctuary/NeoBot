"""
插件 API 服务代理：在进程内隔离模式下按当前插件策略限制核心资源访问。

``plugin_api`` 导出的服务单例（redis_manager / plugin_manager / permission_manager /
global_config 等）统一包装为代理对象：
- 普通内置插件调用时没有活动策略，代理透明转发，行为不变；
- 外部插件处于隔离作用域时，缺少对应能力会抛出 :class:`PluginCapabilityError`。
"""
from __future__ import annotations

import functools
import inspect
import re
from typing import Any, Callable

from .guard import check_capability, current_policy
from .policy import (
    CAP_NETWORK,
    CAP_PLUGIN_MANAGE,
    CAP_REDIS,
    CAP_SECRETS,
    PluginIsolationError,
)

_SECRET_NAME_RE = re.compile(
    r"(password|passwd|token|secret|api[_-]?key|apikey|cookie|sessdata|"
    r"bili_jct|dedeuserid|private_key|access_key|access_token|refresh_token|"
    r"client_secret|service_token|auth)",
    re.IGNORECASE,
)


def _check(capability: str, action: str) -> None:
    check_capability(capability, action)


class GuardedService:
    """按能力守卫包装的服务单例代理。"""

    __slots__ = ("_target", "_capability", "_service_name")

    def __init__(self, target: Any, capability: str, service_name: str) -> None:
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_capability", capability)
        object.__setattr__(self, "_service_name", service_name)

    def _guard(self, action: str) -> None:
        _check(self._capability, f"访问 {self._service_name}（{action}）")

    def _get_attr(self, name: str) -> Any:
        self._guard(f"读取 {name}")
        target = object.__getattribute__(self, "_target")
        return getattr(target, name)

    @property
    def redis(self) -> Any:
        """兼容测试与常用调用对 ``redis_manager.redis`` 的属性访问."""
        return self._get_attr("redis")

    def __getattr__(self, name: str) -> Any:
        attr = self._get_attr(name)
        if not callable(attr):
            return attr

        if inspect.iscoroutinefunction(attr):
            @functools.wraps(attr)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                self._guard(f"调用 {name}")
                return await attr(*args, **kwargs)

            return async_wrapper

        @functools.wraps(attr)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self._guard(f"调用 {name}")
            return attr(*args, **kwargs)

        return wrapper

    def __setattr__(self, name: str, value: Any) -> None:
        if current_policy() is not None:
            raise PluginIsolationError("外部插件不允许修改框架服务对象")
        setattr(object.__getattribute__(self, "_target"), name, value)

    def __delattr__(self, name: str) -> None:
        if current_policy() is not None:
            raise PluginIsolationError("外部插件不允许修改框架服务对象")
        delattr(object.__getattribute__(self, "_target"), name)

    def __repr__(self) -> str:
        target = object.__getattribute__(self, "_target")
        return f"<GuardedService {type(target).__name__}>"


class GuardedConfig:
    """按能力限制敏感字段读取的配置代理。"""

    __slots__ = ("_target",)

    def __init__(self, target: Any) -> None:
        object.__setattr__(self, "_target", target)

    def _guard_field(self, name: str) -> None:
        if _SECRET_NAME_RE.search(name):
            _check(CAP_SECRETS, f"读取配置敏感字段 {name}")

    def __getattr__(self, name: str) -> Any:
        target = object.__getattribute__(self, "_target")
        policy = current_policy()
        if policy is None:
            return getattr(target, name)
        if name.startswith("_"):
            raise PluginIsolationError("外部插件不允许访问配置对象内部属性")
        self._guard_field(name)
        value = getattr(target, name)
        if callable(value):
            raise PluginIsolationError("外部插件不允许调用配置对象的方法")
        return _sanitize_config_value(value)

    def __setattr__(self, name: str, value: Any) -> None:
        if current_policy() is not None:
            raise PluginIsolationError("外部插件不允许修改全局配置")
        setattr(object.__getattribute__(self, "_target"), name, value)

    def __delattr__(self, name: str) -> None:
        if current_policy() is not None:
            raise PluginIsolationError("外部插件不允许修改全局配置")
        delattr(object.__getattribute__(self, "_target"), name)

    def __repr__(self) -> str:
        target = object.__getattribute__(self, "_target")
        return f"<GuardedConfig {type(target).__name__}>"


def _sanitize_config_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool, bytes)):
        return value
    if isinstance(value, (list, tuple)):
        return [_sanitize_config_value(item) for item in value]
    if isinstance(value, dict):
        result: dict = {}
        for key, item in value.items():
            key_str = str(key)
            if _SECRET_NAME_RE.search(key_str):
                _check(CAP_SECRETS, f"读取配置敏感字段 {key_str}")
            result[key] = _sanitize_config_value(item)
        return result
    if hasattr(value, "__dict__") or hasattr(value, "__fields__") or hasattr(value, "model_fields"):
        return GuardedConfig(value)
    # 其他对象（如 datetime）按原值返回
    return value


def guarded_callable(func: Callable, capability: str, action: str) -> Callable:
    """包装一个函数：外部插件作用域内需要指定能力。"""
    if inspect.iscoroutinefunction(func):
        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            if current_policy() is not None:
                _check(capability, action)
            return await func(*args, **kwargs)

        return async_wrapper

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if current_policy() is not None:
            _check(capability, action)
        return func(*args, **kwargs)

    return wrapper


def guard_redis_service(service: Any) -> GuardedService:
    return GuardedService(service, CAP_REDIS, "redis_manager")


def guard_plugin_manager(service: Any) -> GuardedService:
    return GuardedService(service, CAP_PLUGIN_MANAGE, "plugin_manager")


def guard_permission_manager(service: Any) -> GuardedService:
    return GuardedService(service, CAP_PLUGIN_MANAGE, "permission_manager")


def guard_download_function(func: Callable) -> Callable:
    return guarded_callable(func, CAP_NETWORK, "下载远程文件")
