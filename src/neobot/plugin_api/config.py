"""
全局配置与插件独立配置 —— 插件 API 契约 (plugin-api-v1)。

- :data:`global_config`: 全局唯一的配置对象(``neobot.core.config_loader.Config``)，
  读取 ``config.toml`` 中 [bot]、[platform] 等分节；
- :data:`plugin_config`: 读取插件独立配置文件 ``plugins_config/<name>.toml``，
  支持 :meth:`get` 传入 ``defaults`` 或 Pydantic 模型提供默认值。

外部插件处于隔离作用域时：
- 读取全局配置中的令牌/密码等敏感字段需要 ``secrets`` 权限；
- 低信任度插件不能访问配置对象内部属性或调用其方法；
- ``plugin_config`` 仅允许读取自身插件的配置，跨插件读取会被拒绝。
"""
from __future__ import annotations

from neobot.core.config_loader import global_config as _global_config
from neobot.core.isolation.guard import current_policy
from neobot.core.isolation.policy import PluginIsolationError
from neobot.core.isolation.service_guard import GuardedConfig

global_config = GuardedConfig(_global_config)


class GuardedPluginConfig:
    """插件独立配置读取入口（隔离作用域内限制只能读取自身插件配置）。"""

    __slots__ = ()

    def get(self, name: str, *, defaults=None, model=None):
        policy = current_policy()
        if policy is not None and name != policy.plugin_name:
            raise PluginIsolationError(
                f"插件 {policy.plugin_name!r} 只能读取自身配置，禁止访问插件 {name!r} 的配置"
            )
        return _global_config.get_plugin_config(name, defaults=defaults, model=model)


plugin_config = GuardedPluginConfig()

__all__ = ["global_config", "plugin_config"]
