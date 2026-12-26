"""配置字典的通用工具：深度合并与差异对比（供配置加载、插件配置与热重载使用）。"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    """递归合并两个字典，``override`` 优先；返回新字典，不修改入参。"""
    result: Dict[str, Any] = dict(base)
    for key, value in override.items():
        existing = result.get(key)
        if isinstance(existing, Mapping) and isinstance(value, Mapping):
            result[key] = deep_merge(existing, value)
        else:
            result[key] = value
    return result


def deep_diff(old: Any, new: Any, prefix: str = "") -> List[str]:
    """返回两个配置树之间发生变化的字段路径列表（如 ``redis.port``）。"""
    changed: List[str] = []
    if isinstance(old, Mapping) and isinstance(new, Mapping):
        keys = sorted(set(old) | set(new), key=str)
        for key in keys:
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in old or key not in new:
                changed.append(path)
            else:
                changed.extend(deep_diff(old[key], new[key], path))
        return changed
    if old != new:
        changed.append(prefix or "<root>")
    return changed
