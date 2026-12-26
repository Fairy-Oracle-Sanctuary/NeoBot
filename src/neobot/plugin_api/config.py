"""
全局配置 —— 插件 API 契约 (plugin-api-v1)。

:data:`global_config` 为全局唯一的配置对象(``neobot.core.config_loader.Config``)。
插件读取 ``config.toml`` 中 [bot]、[platform] 等分节时使用。

外部插件处于隔离作用域时，读取令牌/密码等敏感字段需要 ``secrets`` 权限；
低信任度插件不能访问配置对象内部属性或调用其方法。
"""
from __future__ import annotations

from neobot.core.config_loader import global_config as _global_config
from neobot.core.isolation.service_guard import GuardedConfig

global_config = GuardedConfig(_global_config)

__all__ = ["global_config"]
