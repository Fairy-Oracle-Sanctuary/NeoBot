"""
插件独立配置文件加载与默认值合并。

插件配置存放在 ``<config_dir>/<plugin_name>.toml``（默认目录为 ``config.toml`` 同级的
``plugins_config/``，可通过 ``[plugins] config_dir`` 或 ``NEOBOT_PLUGIN_CONFIG_DIR`` 覆盖）。
用户文件只写覆盖项，缺省值由插件传入的 ``defaults`` 字典或 Pydantic 模型提供。
"""
from __future__ import annotations

import re
import stat
import tomllib
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple, Type

from pydantic import BaseModel, ValidationError

from .config_utils import deep_merge
from .config_validation import format_validation_errors
from .utils.exceptions import PluginConfigError

_PLUGIN_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")


class PluginConfigStore:
    """按插件名读取独立配置文件，并与默认值合并、可选做 Pydantic 校验。"""

    def __init__(self, config_dir: Path, logger: Optional[Any] = None):
        self.config_dir = Path(config_dir)
        self.logger = logger
        self._cache: Dict[str, Tuple[Tuple[int, int], Dict[str, Any]]] = {}

    def set_directory(self, config_dir: Path) -> None:
        resolved = Path(config_dir)
        if resolved != self.config_dir:
            self.config_dir = resolved
            self._cache.clear()

    def path_for(self, name: str) -> Path:
        """返回插件配置文件的绝对路径，并拒绝非法插件名/路径穿越。"""
        if not isinstance(name, str) or not _PLUGIN_NAME_RE.match(name):
            raise PluginConfigError(
                plugin_name=str(name),
                message=(
                    f"插件配置名不合法: {name!r}（需为 1-64 位字母/数字/下划线/连字符，字母开头）"
                ),
                key=name if isinstance(name, str) else "",
            )
        base = self.config_dir.expanduser()
        try:
            base = base.resolve()
        except OSError:
            base = base.absolute()
        target = base / f"{name}.toml"
        if target.is_symlink():
            resolved = target.resolve()
            try:
                if resolved.parent != base:
                    raise PluginConfigError(
                        plugin_name=name,
                        message=f"插件配置文件不能是指向配置目录之外的符号链接: {target}",
                        key=name,
                    )
            except OSError as exc:
                raise PluginConfigError(
                    plugin_name=name,
                    message=f"无法解析插件配置文件路径: {exc}",
                    key=name,
                ) from exc
        return target

    def _check_permissions(self, path: Path, name: str) -> None:
        try:
            mode = path.stat().st_mode
        except OSError:
            return
        if mode & stat.S_IWOTH:
            message = f"插件配置文件 {path} 其他用户可写，存在安全风险，建议 chmod 600"
            if self.logger is not None:
                self.logger.error(f"[PluginConfig:{name}] {message}")
        elif mode & stat.S_IROTH:
            message = f"插件配置文件 {path} 其他用户可读，可能包含敏感配置，建议 chmod 600"
            if self.logger is not None:
                self.logger.warning(f"[PluginConfig:{name}] {message}")

    def _read_toml(self, name: str) -> Tuple[Dict[str, Any], Path]:
        path = self.path_for(name)
        try:
            stat_result = path.stat()
        except FileNotFoundError:
            self._cache.pop(name, None)
            return {}, path
        except OSError as exc:
            raise PluginConfigError(
                plugin_name=name,
                message=f"读取插件配置失败: {exc}",
                key=name,
            ) from exc

        signature = (stat_result.st_mtime_ns, stat_result.st_size)
        cached = self._cache.get(name)
        if cached is not None and cached[0] == signature:
            return dict(cached[1]), path

        self._check_permissions(path, name)
        try:
            text = path.read_text(encoding="utf-8")
            data = tomllib.loads(text)
        except (OSError, UnicodeDecodeError) as exc:
            raise PluginConfigError(
                plugin_name=name,
                message=f"读取插件配置失败 ({path}): {exc}",
                key=name,
            ) from exc
        except tomllib.TOMLDecodeError as exc:
            raise PluginConfigError(
                plugin_name=name,
                message=f"插件配置 TOML 语法错误 ({path}): {exc}",
                key=name,
            ) from exc
        if not isinstance(data, dict):
            raise PluginConfigError(
                plugin_name=name,
                message=f"插件配置顶层必须是表/对象 ({path})",
                key=name,
            )
        self._cache[name] = (signature, data)
        return dict(data), path

    def read_raw(self, name: str) -> Dict[str, Any]:
        """读取插件配置文件的原始数据（不合并默认值，不校验）。"""
        data, _ = self._read_toml(name)
        return data

    def get(
        self,
        name: str,
        *,
        defaults: Optional[Mapping[str, Any]] = None,
        model: Optional[Type[BaseModel]] = None,
    ) -> Any:
        """
        获取插件配置：``defaults`` / ``model`` 提供默认值，用户配置覆盖其后合并。

        - 未传 ``model`` 时返回合并后的 dict；
        - 传入 Pydantic ``BaseModel`` 子类时校验并返回模型实例。
        """
        if defaults is not None and not isinstance(defaults, Mapping):
            raise PluginConfigError(
                plugin_name=name,
                message="defaults 必须是 dict/Mapping",
                key=name,
            )
        if model is not None:
            if not (isinstance(model, type) and issubclass(model, BaseModel)):
                raise PluginConfigError(
                    plugin_name=name,
                    message="model 必须是 pydantic.BaseModel 子类",
                    key=name,
                )
        user_data, path = self._read_toml(name)
        merged = deep_merge(dict(defaults or {}), user_data)
        if model is None:
            return merged
        try:
            return model.model_validate(merged)
        except ValidationError as exc:
            details = format_validation_errors(
                exc, scope=f"插件 {name} 配置文件 {path}"
            )
            raise PluginConfigError(
                plugin_name=name,
                message="\n".join(details),
                key=name,
            ) from exc

    def clear_cache(self, name: Optional[str] = None) -> None:
        if name is None:
            self._cache.clear()
        else:
            self._cache.pop(name, None)

    def list_configs(self) -> list[str]:
        """列出配置目录下存在的插件配置名（不含扩展名）。"""
        base = self.config_dir
        if not base.is_dir():
            return []
        names: list[str] = []
        for child in sorted(base.iterdir()):
            if child.is_file() and child.suffix == ".toml":
                stem = child.stem
                if _PLUGIN_NAME_RE.match(stem):
                    names.append(stem)
        return names
