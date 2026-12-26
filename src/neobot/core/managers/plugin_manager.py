"""
插件管理器模块

负责扫描、加载和管理 `plugins` 目录下的所有插件。
"""
from __future__ import annotations

import functools
import importlib
import importlib.util
import inspect
import os
import pkgutil
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .command_manager import CommandManager

from ..utils.exceptions import SyncHandlerError, PluginLoadError, PluginReloadError, PluginNotFoundError
from ..utils.logger import logger, ModuleLogger
from ..utils.singleton import Singleton
from ..isolation.guard import clear_denials, plugin_scope
from ..isolation.policy import (
    ISOLATION_PROCESS,
    IsolationLimits,
    IsolationPolicy,
    build_policy,
)
from ..isolation.process_host import (
    ProcessPluginHost,
    apply_process_actions,
    serialize_event,
)
from .command_manager import matcher as command_manager
from .plugin_package import (
    PluginDependencyError,
    PluginManifestError,
    PluginPackage,
    PluginPackageConflictError,
    PluginPackageError,
    PluginStateStore,
    check_python_dependencies,
    load_package,
    scan_packages,
    stage_package_source,
    verify_package_digests,
)

# 注意:不要在本模块顶层 import neobot.plugin_api —— core 包早期初始化期间
# (api -> managers -> plugin_manager 链路)会触发 plugin_api -> core.bot -> core.api
# 的循环导入。检查器与 manifest 均为惰性 import(见 _check_contract_boundary / _store_manifest)。

# 确保logger在模块级别可见
__all__ = ['PluginManager', 'logger']


class PluginManager(Singleton):
    """
    插件管理器类
    """
    #: 慢插件告警阈值(秒)
    SLOW_PLUGIN_THRESHOLD = 0.2

    def __init__(self, command_manager: "CommandManager" | None = None) -> None:
        """
        初始化插件管理器

        :param command_manager: CommandManager 的实例
        """
        # 检查是否已经初始化
        if hasattr(self, '_initialized') and self._initialized:
            return
            
        # 只有首次初始化时才执行
        self._initialized = True
        
        # 始终创建 logger 和 loaded_plugins
        self.logger = ModuleLogger("PluginManager")
        self.loaded_plugins: Set[str] = set()
        # 旧式插件直接 import 内部模块的聚合记录 [(模块名, [违规模块...]), ...]
        self._legacy_import_violations: List[Tuple[str, List[str]]] = []
        # 插件加载耗时记录 [(模块名, 耗时秒)]，加载完成后汇总输出，慢插件告警
        self._load_timings: List[Tuple[str, float]] = []
        # ── 外部独立插件包（独立目录 + manifest.json） ──
        # 插件名 -> PluginPackage
        self.external_packages: Dict[str, PluginPackage] = {}
        # 测试/嵌入方可覆盖外部插件目录；None 表示从 global_config.plugins.dirs 读取
        self._external_dirs_override: Optional[List[Path]] = None
        # 状态文件路径覆盖；None 表示从配置/默认 data 目录解析
        self.state_file: Optional[Path] = None
        # 是否已经执行过 run_startup_hooks（用于运行期热插拔时决定是否立即拉起钩子）
        self._hooks_started: bool = False
        # 外部插件目录的性能计时/错误信息
        self._external_errors: List[Tuple[Path, str]] = []
        # 外部插件隔离策略：模块名 -> 生效策略
        self._isolation_policies: Dict[str, IsolationPolicy] = {}
        # 进程隔离宿主：模块名 -> ProcessPluginHost
        self._process_hosts: Dict[str, ProcessPluginHost] = {}

        if command_manager:
            self._command_manager = command_manager
        else:
            self._command_manager = None
            
    @property
    def command_manager(self):
        """
        获取命令管理器实例
        """
        if not hasattr(self, '_command_manager') or self._command_manager is None:
            raise AttributeError("'PluginManager' object has no attribute '_command_manager'")
        return self._command_manager

    # ------------------------------------------------------------------
    # 外部独立插件包：目录/状态/路径辅助
    # ------------------------------------------------------------------

    @staticmethod
    def _builtin_plugin_dir() -> Path:
        # 当前文件：src/neobot/core/managers/plugin_manager.py → src/neobot/plugins
        return Path(__file__).resolve().parents[2] / "plugins"

    def _builtin_module_names(self) -> Set[str]:
        names: Set[str] = set()
        plugin_dir = self._builtin_plugin_dir()
        if plugin_dir.is_dir():
            try:
                for _, module_name, _is_pkg in pkgutil.iter_modules([str(plugin_dir)]):
                    names.add(f"neobot.plugins.{module_name}")
            except OSError:
                pass
        return names

    def get_external_dirs(self) -> List[Path]:
        """返回配置的外部插件包目录列表（去重、保留顺序）。"""
        if self._external_dirs_override is not None:
            raw = [str(p) for p in self._external_dirs_override]
        else:
            try:
                from ..config_loader import global_config

                raw = list(getattr(global_config.plugins, "dirs", []) or [])
            except Exception:
                raw = ["plugins"]
        result: List[Path] = []
        for item in raw:
            if not str(item).strip():
                continue
            try:
                path = Path(str(item)).expanduser()
                if not path.is_absolute():
                    path = Path.cwd() / path
                path = path.resolve()
            except (OSError, RuntimeError):
                continue
            if path not in result:
                result.append(path)
        return result

    def set_external_dirs(self, dirs: Optional[List[Path]]) -> None:
        """覆盖外部插件目录（``None`` 恢复为读取配置）。"""
        self._external_dirs_override = None if dirs is None else [Path(d) for d in dirs]

    @staticmethod
    def _default_state_file() -> Path:
        return Path(__file__).resolve().parents[1] / "data" / "plugins_state.json"

    def _state_store(self) -> PluginStateStore:
        if self.state_file is not None:
            return PluginStateStore(Path(self.state_file))
        configured = ""
        try:
            from ..config_loader import global_config

            configured = str(getattr(global_config.plugins, "state_file", "") or "").strip()
        except Exception:
            configured = ""
        if configured:
            path = Path(configured).expanduser()
            if not path.is_absolute():
                path = Path.cwd() / path
            return PluginStateStore(path)
        return PluginStateStore(self._default_state_file())

    # ------------------------------------------------------------------
    # 外部独立插件包：隔离策略与信任治理
    # ------------------------------------------------------------------

    def _plugins_config(self):
        try:
            from ..config_loader import global_config

            return getattr(global_config, "plugins", None)
        except Exception:
            return None

    def _plugin_data_dir(self, package_name: str) -> Path:
        base = self._state_store().path.parent
        return base / "plugin_data" / package_name

    def _build_isolate_policy(self, package: PluginPackage) -> IsolationPolicy:
        """根据 manifest、管理员状态覆盖与全局配置计算外部插件生效隔离策略。"""
        cfg = self._plugins_config()
        manifest = package.manifest
        data_dir = self._plugin_data_dir(package.name)
        config_isolation = str(getattr(cfg, "default_isolation", "inprocess") or "inprocess")
        if config_isolation not in ("inprocess", "process"):
            config_isolation = "inprocess"
        require_approval = bool(getattr(cfg, "require_trust_approval", False))
        base_limits = {
            "timeout_seconds": float(getattr(cfg, "process_timeout_seconds", 10.0) or 10.0),
            "start_timeout_seconds": float(
                getattr(cfg, "process_start_timeout_seconds", 15.0) or 15.0
            ),
            "memory_mb": int(getattr(cfg, "process_memory_mb", 512) or 512),
            "cpu_seconds": int(getattr(cfg, "process_cpu_seconds", 30) or 30),
            "open_files": int(getattr(cfg, "process_open_files", 128) or 128),
        }
        merged_limits = dict(base_limits)
        merged_limits.update(manifest.limits or {})
        limits = IsolationLimits.from_dict(merged_limits)
        return build_policy(
            plugin_name=package.name,
            plugin_root=str(package.root_dir),
            data_dir=str(data_dir),
            manifest_trust=manifest.trust,
            manifest_permissions=manifest.permissions,
            manifest_isolation=manifest.isolation,
            trust_override=self._state_store().trust_override(package.name),
            require_trust_approval=require_approval,
            config_isolation=config_isolation,
            limits=limits,
        )

    @staticmethod
    def _parse_permission(raw: Any):
        if raw is None:
            return None
        from ..permission import Permission

        if isinstance(raw, Permission):
            return raw
        try:
            return Permission(raw)
        except Exception:
            return None

    @staticmethod
    def _scoped_handler(func, policy: IsolationPolicy):
        """为进程内外部插件处理器包上隔离作用域（保留原函数签名）。"""
        if getattr(func, "_neobot_isolation_wrapped", False):
            return func
        if inspect.iscoroutinefunction(func):
            @functools.wraps(func)
            async def async_wrapper(*args, **kwargs):
                with plugin_scope(policy):
                    return await func(*args, **kwargs)

            async_wrapper._neobot_isolation_wrapped = True  # type: ignore[attr-defined]
            return async_wrapper

        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs):
            with plugin_scope(policy):
                return func(*args, **kwargs)

        sync_wrapper._neobot_isolation_wrapped = True  # type: ignore[attr-defined]
        return sync_wrapper

    def _wrap_inprocess_plugin_handlers(self, module_name: str, policy: IsolationPolicy) -> None:
        """把已注册的进程内外部插件处理器统一包进能力守卫作用域。"""
        prefixes = (module_name, module_name + ".")
        mh = self.command_manager.message_handler

        def matches(owner: Any) -> bool:
            return isinstance(owner, str) and (
                owner == module_name or owner.startswith(prefixes[1])
            )

        def wrap_entry(entry: Dict[str, Any]) -> None:
            if isinstance(entry, dict) and matches(entry.get("plugin_name")):
                func = entry.get("func")
                if callable(func):
                    entry["func"] = self._scoped_handler(func, policy)

        for info in mh.commands.values():
            wrap_entry(info)
        for info in mh.message_handlers:
            wrap_entry(info)
        for info in mh.iter_platform_command_entries():
            wrap_entry(info)
        for info in mh.iter_platform_handler_entries():
            wrap_entry(info)
        for handler in (self.command_manager.notice_handler, self.command_manager.request_handler):
            for info in handler.handlers:
                wrap_entry(info)

    def _make_process_proxy(self, module_name: str, host: ProcessPluginHost, handler_id: str):
        plugin_logger = self.logger

        async def proxy(bot=None, event=None, args=None, permission_granted=None, ctx=None):
            target = event if event is not None else ctx
            try:
                result = await host.invoke(
                    handler_id,
                    serialize_event(target),
                    list(args or []),
                    permission_granted,
                )
            except Exception as exc:
                plugin_logger.error(f"隔离插件 {module_name} 执行失败: {type(exc).__name__}: {exc}")
                return False
            if not result.get("ok"):
                error = result.get("error") or "未知错误"
                plugin_logger.error(f"隔离插件 {module_name} 处理器执行出错: {error}")
                return False
            await apply_process_actions(result.get("actions"), target, bot, plugin_logger)
            return bool(result.get("consumed"))

        proxy._neobot_isolation_wrapped = True  # type: ignore[attr-defined]
        return proxy

    def _register_process_handlers(
        self, module_name: str, host: ProcessPluginHost, ready: Dict[str, Any]
    ) -> None:
        """把隔离进程暴露的处理器注册为父进程中的代理处理器。"""
        mh = self.command_manager.message_handler
        for item in ready.get("handlers") or []:
            kind = item.get("kind")
            meta = item.get("meta") or {}
            handler_id = item.get("id")
            if not handler_id or not kind:
                continue
            proxy = self._make_process_proxy(module_name, host, handler_id)
            if kind == "command":
                for name in meta.get("names") or []:
                    mh.commands[name] = {
                        "func": proxy,
                        "permission": self._parse_permission(meta.get("permission")),
                        "override_permission_check": bool(
                            meta.get("override_permission_check", False)
                        ),
                        "plugin_name": module_name,
                    }
            elif kind == "platform_command":
                mh.register_platform_command(
                    module_name,
                    meta.get("platforms") or [],
                    list(meta.get("names") or []),
                    proxy,
                    permission=self._parse_permission(meta.get("permission")),
                    override_permission_check=bool(
                        meta.get("override_permission_check", False)
                    ),
                )
            elif kind == "on_message":
                mh.message_handlers.append(
                    {
                        "func": proxy,
                        "plugin_name": module_name,
                        "priority": meta.get("priority", 10),
                        "block": bool(meta.get("block", False)),
                    }
                )
            elif kind == "platform_message":
                mh.register_platform_message(
                    module_name,
                    meta.get("platforms") or [],
                    proxy,
                    priority=meta.get("priority", 10),
                    block=bool(meta.get("block", False)),
                )
            elif kind == "on_notice":
                self.command_manager.notice_handler.handlers.append(
                    {
                        "type": meta.get("notice_type"),
                        "func": proxy,
                        "plugin_name": module_name,
                    }
                )
            elif kind == "on_request":
                self.command_manager.request_handler.handlers.append(
                    {
                        "type": meta.get("request_type"),
                        "func": proxy,
                        "plugin_name": module_name,
                    }
                )

    async def set_plugin_trust(self, name: str, trust: Optional[str]) -> bool:
        """设置/清除外部插件的信任级别覆盖并热重载（None 表示恢复 manifest 默认）。"""
        package = self.get_external_package(name)
        if package is None:
            raise PluginNotFoundError(plugin_name=name, message="未安装该外部插件")
        if trust not in (None, "low", "high"):
            raise ValueError(f"trust 必须是 'low'、'high' 或 None: {trust!r}")
        state = self._state_store()
        previous = state.trust_override(package.name)
        state.set_trust(package.name, trust)
        module_name = package.module_name
        if module_name not in self.loaded_plugins:
            return True
        try:
            await self._unload_external_runtime(package, invoke_hooks=True)
            self._load_external_package(package)
            if self._hooks_started:
                await self._invoke_lifecycle_hooks(module_name, "startup")
        except Exception:
            state.set_trust(package.name, previous)
            try:
                self._purge_plugin_runtime(module_name)
                self._load_external_package(package)
                if self._hooks_started:
                    await self._invoke_lifecycle_hooks(module_name, "startup")
            except Exception:
                self.logger.exception(f"恢复插件 {package.name} 原信任策略失败")
            raise
        self.logger.success(
            f"外部插件 {package.name} 信任级别已更新为 {trust or 'manifest 默认'}"
        )
        return True

    def _loaded_plugin_names(self) -> Set[str]:
        """当前已加载插件可被依赖引用的名字集合（模块 stem 与 manifest.name）。"""
        names = {module.rsplit(".", 1)[-1] for module in self.loaded_plugins}
        try:
            metas = getattr(self.command_manager, "plugins", {}) or {}
            for meta in metas.values():
                if isinstance(meta, dict) and meta.get("name"):
                    names.add(str(meta["name"]))
        except Exception:
            pass
        return names

    def _assert_dependencies_loaded(self, package: PluginPackage) -> None:
        loaded = self._loaded_plugin_names()
        missing = [
            dep
            for dep in package.manifest.dependencies
            if dep != package.name and dep not in loaded
        ]
        if missing:
            raise PluginDependencyError(
                f"插件 {package.name} 缺少已启用的依赖插件: {', '.join(missing)}"
            )

    def _remove_modules(self, module_name: str) -> None:
        existing = sys.modules.get(module_name)
        prefix = module_name + "."
        for key in list(sys.modules):
            if key == module_name or key.startswith(prefix):
                sys.modules.pop(key, None)
        parent_name, _, short = module_name.rpartition(".")
        parent = sys.modules.get(parent_name) if parent_name else None
        if parent is not None:
            current = getattr(parent, short, None)
            if current is not None and getattr(current, "__name__", "") == module_name:
                try:
                    delattr(parent, short)
                except Exception:
                    pass
        elif existing is not None:
            pass

    def _purge_plugin_runtime(self, module_name: str) -> None:
        """仅清理运行时注册状态（不调用生命周期关闭钩子）。"""
        host = self._process_hosts.pop(module_name, None)
        if host is not None:
            try:
                host.terminate_sync()
            except Exception:
                pass
        self._isolation_policies.pop(module_name, None)
        try:
            clear_denials(module_name.rsplit(".", 1)[-1])
        except Exception:
            pass
        try:
            self.command_manager.unload_plugin(module_name)
        except Exception:
            pass
        try:
            from ...plugin_api.lifecycle import clear_plugin_hooks

            clear_plugin_hooks(module_name)
        except Exception:
            pass
        self._remove_modules(module_name)
        self.loaded_plugins.discard(module_name)

    # ------------------------------------------------------------------
    # 外部独立插件包：加载/卸载
    # ------------------------------------------------------------------

    def _order_external_packages(
        self, packages: Dict[str, PluginPackage]
    ) -> Tuple[List[PluginPackage], Dict[str, str]]:
        """按 manifest.dependencies 做拓扑排序，返回 (可加载顺序, 被阻塞包的错误)。"""
        loaded = self._loaded_plugin_names()
        available_names = set(loaded) | set(packages) | {
            mod.rsplit(".", 1)[-1] for mod in self._builtin_module_names()
        }
        pending = dict(packages)
        ordered: List[PluginPackage] = []
        blocked: Dict[str, str] = {}
        while pending:
            progressed = False
            for name in sorted(list(pending)):
                package = pending[name]
                deps = [d for d in package.manifest.dependencies if d != name]
                unknown = [d for d in deps if d not in available_names]
                if unknown:
                    blocked[name] = f"缺少依赖插件: {', '.join(unknown)}"
                    pending.pop(name)
                    continue
                waiting = [d for d in deps if d not in loaded]
                if waiting:
                    continue
                ordered.append(package)
                loaded.add(name)
                pending.pop(name)
                progressed = True
            if not progressed:
                for name, package in pending.items():
                    deps = [d for d in package.manifest.dependencies if d != name]
                    blocked[name] = (
                        "循环依赖或依赖插件未启用: "
                        + ", ".join(d for d in deps if d not in loaded)
                    )
                break
        return ordered, blocked

    def _load_external_package(self, package: PluginPackage) -> None:
        """导入并加载一个外部插件包（同步，不负责启动钩子/关闭钩子）。"""
        # 预先完成契约命名空间导入：避免插件在隔离作用域内首次导入 plugin_api 时
        # 触发其内部 core 模块加载而被能力守卫误拦截
        import neobot.plugin_api  # noqa: F401

        from ...plugin_api._checker import scan_plugin_directory
        from ...plugin_api.manifest import resolve_manifest

        module_name = package.module_name
        violations = scan_plugin_directory(str(package.root_dir))
        if violations:
            raise PluginLoadError(
                plugin_name=module_name,
                message=(
                    f"外部插件 {package.name} 违反插件 API 契约: 直接 import 了内部模块 "
                    f"{violations}。插件只允许使用 neobot.plugin_api 命名空间。"
                ),
            )
        self.command_manager.unload_plugin(module_name)
        self._purge_plugin_runtime(module_name)
        policy = self._build_isolate_policy(package)
        if policy.isolation == ISOLATION_PROCESS:
            self._load_external_process(package, policy)
            return
        self._isolation_policies[module_name] = policy

        spec = importlib.util.spec_from_file_location(
            module_name,
            package.entry_path,
            submodule_search_locations=[str(package.root_dir)],
        )
        if spec is None or spec.loader is None:
            self._isolation_policies.pop(module_name, None)
            raise PluginLoadError(
                plugin_name=module_name,
                message=f"无法为插件入口创建模块 spec: {package.entry_path}",
            )
        module = importlib.util.module_from_spec(spec)
        parent = sys.modules.get("neobot.plugins")
        sys.modules[module_name] = module
        if parent is not None:
            try:
                setattr(parent, package.name, module)
            except Exception:
                pass
        try:
            # 热重载时清掉插件包内所有字节码缓存，避免同一秒内改文件且大小不变时
            # 被 importlib 误判为有效缓存（mtime 精度问题），读到旧代码。
            self._drop_package_bytecode(package.root_dir)
            with plugin_scope(policy):
                spec.loader.exec_module(module)
            declared = resolve_manifest(module)
            declared_name = getattr(declared, "name", None)
            if declared_name is None and isinstance(declared, dict):
                declared_name = declared.get("name")
            if declared_name and declared_name != package.name:
                raise PluginManifestError(
                    f"插件模块声明的 name={declared_name!r} 与 manifest.json 的 {package.name!r} 不一致"
                )
            if (
                hasattr(declared, "version")
                and getattr(declared, "version", None)
                and declared.version != package.manifest.version
            ):
                self.logger.warning(
                    f"外部插件 {package.name} 的模块版本 {declared.version} 与 manifest.json "
                    f"{package.manifest.version} 不一致，以 manifest.json 为准"
                )
        except PluginLoadError:
            self._purge_plugin_runtime(module_name)
            raise
        except Exception as exc:
            self._purge_plugin_runtime(module_name)
            raise PluginLoadError(
                plugin_name=module_name,
                message=f"外部插件 {package.name} 导入失败: {type(exc).__name__}: {exc}",
                original_error=exc,
            ) from exc

        try:
            self.command_manager.plugins[module_name] = package.stored_manifest()
        except Exception:
            pass
        self._wrap_inprocess_plugin_handlers(module_name, policy)
        self.loaded_plugins.add(module_name)
        self.external_packages[package.name] = package
        if policy.is_low_trust():
            self.logger.info(
                f"外部插件 {package.name} 以低信任模式运行（进程内能力守卫，"
                f"已授予权限: {', '.join(sorted(policy.capabilities)) or '无'}）"
            )

    def _drop_package_bytecode(self, root_dir: Path) -> None:
        """删除插件包内全部 ``__pycache__``，让重载读取源码而非旧 .pyc。

        导入机制只按源文件 mtime（秒级）与大小判断缓存有效性：热重载时同一秒内
        改文件且长度不变（如 ``oldcmd`` → ``newcmd``）会命中旧缓存。删掉整个包
        的缓存对入口与包内子模块都生效。
        """
        try:
            for cache_dir in Path(root_dir).rglob("__pycache__"):
                shutil.rmtree(cache_dir, ignore_errors=True)
        except OSError:
            pass

    def _load_external_process(self, package: PluginPackage, policy: IsolationPolicy) -> None:
        """在独立子进程中加载外部插件（进程级隔离）。"""
        module_name = package.module_name
        host = ProcessPluginHost(package.name, policy, package.manifest.entry, self.logger)
        try:
            ready = host.start()
            manifest_info = ready.get("manifest") or {}
            declared_name = manifest_info.get("name")
            if declared_name and declared_name != package.name:
                raise PluginManifestError(
                    f"插件模块声明的 name={declared_name!r} 与 manifest.json 的 {package.name!r} 不一致"
                )
            self._isolation_policies[module_name] = policy
            self._process_hosts[module_name] = host
            self._register_process_handlers(module_name, host, ready)
            try:
                self.command_manager.plugins[module_name] = package.stored_manifest()
            except Exception:
                pass
        except PluginLoadError:
            host.terminate_sync()
            self._isolation_policies.pop(module_name, None)
            self._process_hosts.pop(module_name, None)
            raise
        except Exception as exc:
            host.terminate_sync()
            self._isolation_policies.pop(module_name, None)
            self._process_hosts.pop(module_name, None)
            self.command_manager.unload_plugin(module_name)
            raise PluginLoadError(
                plugin_name=module_name,
                message=f"外部插件 {package.name} 进程隔离加载失败: {type(exc).__name__}: {exc}",
                original_error=exc,
            ) from exc
        self.loaded_plugins.add(module_name)
        self.external_packages[package.name] = package
        self.logger.info(
            f"外部插件 {package.name} 已在独立进程运行 (PID {host.pid}, "
            f"隔离模式=process, 信任={policy.trust}, "
            f"权限: {', '.join(sorted(policy.capabilities)) or '无'})"
        )

    def _load_external_packages(self) -> None:
        """扫描并加载外部插件目录中的独立插件包（启动时调用）。"""
        dirs = self.get_external_dirs()
        if not dirs:
            return
        packages, errors = scan_packages(dirs)
        if errors:
            self._external_errors = errors
            for path, message in errors:
                self.logger.error(f"外部插件包校验失败 {path}: {message}")
        if not packages:
            return

        state = self._state_store()
        builtin_modules = self._builtin_module_names()
        candidates: Dict[str, PluginPackage] = {}
        for name, package in packages.items():
            if package.module_name in builtin_modules:
                self.logger.error(
                    f"外部插件 {name} 与内置插件重名，已跳过（{package.root_dir}）"
                )
                continue
            self.external_packages[name] = package
            candidates[name] = package

        ordered, blocked = self._order_external_packages(candidates)
        for name, reason in blocked.items():
            self.logger.error(f"外部插件 {name} 无法加载: {reason}")

        for package in ordered:
            module_name = package.module_name
            if state.is_disabled(package.name):
                self.logger.info(f"外部插件 {package.name} 在禁用列表中，跳过加载")
                continue
            plugin_start = time.perf_counter()
            try:
                check_python_dependencies(package.manifest)
                self._assert_dependencies_loaded(package)
                self._load_external_package(package)
                elapsed = time.perf_counter() - plugin_start
                self._load_timings.append((module_name, elapsed))
                self.logger.success(
                    f"   [外部包] 成功加载: {package.name} v{package.manifest.version} "
                    f"(耗时 {elapsed * 1000:.0f}ms)"
                )
            except Exception as exc:
                error = PluginLoadError(
                    plugin_name=module_name,
                    message=str(exc),
                    original_error=exc,
                )
                self.logger.error(
                    f"   外部插件 {package.name} 加载失败: {exc} (跳过此插件)"
                )
                self.logger.log_custom_exception(error)

    async def _unload_external_runtime(self, package: PluginPackage, *, invoke_hooks: bool = True) -> None:
        """卸载外部插件运行时（关闭钩子 + 清理处理器/钩子/模块/隔离进程）。"""
        module_name = package.module_name
        if invoke_hooks and module_name in self.loaded_plugins:
            await self._invoke_lifecycle_hooks(module_name, "shutdown")
        host = self._process_hosts.get(module_name)
        if host is not None:
            try:
                await host.aclose()
            except Exception:
                host.terminate_sync()
            self._process_hosts.pop(module_name, None)
        self._purge_plugin_runtime(module_name)

    def get_external_package(self, name_or_module: str) -> Optional[PluginPackage]:
        """按插件名或模块名查找外部插件包（会尝试扫描当前外部目录）。"""
        package = self.external_packages.get(name_or_module)
        if package is not None:
            return package
        for candidate in self.external_packages.values():
            if candidate.module_name == name_or_module:
                return candidate
        scanned, errors = scan_packages(self.get_external_dirs())
        for path, message in errors:
            self.logger.warning(f"扫描外部插件 {path} 失败: {message}")
        for candidate in scanned.values():
            if candidate.name == name_or_module or candidate.module_name == name_or_module:
                self.external_packages.setdefault(candidate.name, candidate)
                return candidate
        return None

    def list_external_plugins(self) -> List[Dict[str, Any]]:
        """列出所有已安装的外部插件及其加载/禁用状态。"""
        scanned, errors = scan_packages(self.get_external_dirs())
        for path, message in errors:
            self.logger.warning(f"扫描外部插件 {path} 失败: {message}")
        merged: Dict[str, PluginPackage] = dict(self.external_packages)
        for name, package in scanned.items():
            if name not in merged or not merged[name].root_dir.exists():
                merged[name] = package
        disabled = self._state_store().disabled()
        trust_overrides = self._state_store().trust_overrides()
        result: List[Dict[str, Any]] = []
        for name in sorted(merged):
            package = merged[name]
            disabled_flag = name in disabled
            loaded = package.module_name in self.loaded_plugins
            try:
                policy = self._build_isolate_policy(package)
                trust_effective = policy.trust
                capabilities = sorted(policy.capabilities)
                isolation_mode = policy.isolation
            except Exception:
                trust_effective = package.manifest.trust
                capabilities = []
                isolation_mode = package.manifest.isolation or "inprocess"
            host = self._process_hosts.get(package.module_name)
            result.append(
                {
                    "name": package.name,
                    "version": package.manifest.version,
                    "description": package.manifest.description,
                    "author": package.manifest.author,
                    "license": package.manifest.license,
                    "api_version": package.manifest.api_version,
                    "entry": package.manifest.entry,
                    "dependencies": list(package.manifest.dependencies),
                    "python_dependencies": list(package.manifest.python_dependencies),
                    "root_dir": str(package.root_dir),
                    "module_name": package.module_name,
                    "loaded": loaded,
                    "enabled": not disabled_flag,
                    "disabled": disabled_flag,
                    "trust_requested": package.manifest.trust,
                    "trust_override": trust_overrides.get(package.name),
                    "trust_effective": trust_effective,
                    "permissions": list(package.manifest.permissions),
                    "capabilities": capabilities,
                    "isolation": isolation_mode,
                    "isolated_process": isolation_mode == ISOLATION_PROCESS,
                    "process_alive": bool(host is not None and host.alive),
                }
            )
        return result

    def module_name_for_external_path(self, src_path: str) -> Optional[str]:
        """把外部插件目录中的文件路径解析为其所属插件模块名（热重载用）。"""
        if not str(src_path).endswith(".py"):
            return None
        try:
            path = Path(src_path).resolve()
        except (OSError, RuntimeError):
            return None
        for package in self.external_packages.values():
            try:
                rel = path.relative_to(Path(package.root_dir).resolve())
            except (ValueError, OSError):
                continue
            if "__pycache__" in rel.parts:
                return None
            return package.module_name
        for root in self.get_external_dirs():
            try:
                rel = path.relative_to(root.resolve())
            except (ValueError, OSError):
                continue
            if len(rel.parts) < 2:
                continue
            top = rel.parts[0]
            if top.startswith(".") or top in ("__pycache__", ".git"):
                continue
            try:
                package = load_package(root / top)
            except PluginPackageError:
                continue
            self.external_packages.setdefault(package.name, package)
            return package.module_name
        return None

    # ------------------------------------------------------------------
    # 外部独立插件包：热插拔（安装/更新/卸载/启用/禁用/同步）
    # ------------------------------------------------------------------

    async def install_plugin_package(
        self,
        source: "str | Path",
        *,
        digests: Optional[Dict[str, str]] = None,
    ) -> PluginPackage:
        """从目录或 zip 安装外部插件包并热加载；失败自动回滚。"""
        roots = self.get_external_dirs()
        if not roots:
            raise PluginPackageError("未配置外部插件目录（[plugins].dirs）")
        root = roots[0]
        root.mkdir(parents=True, exist_ok=True)
        staging: Optional[Path] = stage_package_source(Path(source), root)
        try:
            staged_package = load_package(staging)
            if digests:
                verify_package_digests(staging, digests, staged_package.name)
            check_python_dependencies(staged_package.manifest)

            module_name = staged_package.module_name
            if module_name in self._builtin_module_names():
                raise PluginPackageConflictError(
                    f"插件名 {staged_package.name!r} 与内置插件冲突"
                )
            target = root / staged_package.name
            if target.exists() or staged_package.name in self.external_packages:
                raise PluginPackageConflictError(
                    f"外部插件 {staged_package.name!r} 已安装，请使用 update"
                )
            self._assert_dependencies_loaded(staged_package)

            staging.replace(target)
            staging = None
            final_package = load_package(target)
            self.external_packages[final_package.name] = final_package
            try:
                self._load_external_package(final_package)
            except Exception:
                self._purge_plugin_runtime(final_package.module_name)
                self.external_packages.pop(final_package.name, None)
                shutil.rmtree(target, ignore_errors=True)
                raise
            self._state_store().clear_disabled(final_package.name)
            if self._hooks_started:
                await self._invoke_lifecycle_hooks(final_package.module_name, "startup")
            self.logger.success(
                f"外部插件 {final_package.name} v{final_package.manifest.version} 安装成功"
            )
            return final_package
        finally:
            if staging is not None and staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

    async def update_plugin_package(
        self,
        name: str,
        source: "str | Path",
        *,
        digests: Optional[Dict[str, str]] = None,
    ) -> PluginPackage:
        """更新已安装外部插件；加载失败时自动回滚到旧版本并恢复运行。"""
        old_package = self.get_external_package(name)
        if old_package is None:
            raise PluginNotFoundError(
                plugin_name=name, message="未安装该外部插件"
            )
        root = old_package.root_dir.parent
        state = self._state_store()
        was_loaded = old_package.module_name in self.loaded_plugins
        should_load = was_loaded or not state.is_disabled(old_package.name)
        staging: Optional[Path] = stage_package_source(Path(source), root)
        backup: Optional[Path] = None
        swapped = False
        try:
            staged_package = load_package(staging)
            if staged_package.name != old_package.name:
                raise PluginPackageError(
                    f"更新包插件名 {staged_package.name!r} 与已安装插件 {old_package.name!r} 不一致"
                )
            if digests:
                verify_package_digests(staging, digests, staged_package.name)
            check_python_dependencies(staged_package.manifest)
            self._assert_dependencies_loaded(staged_package)

            if was_loaded:
                await self._invoke_lifecycle_hooks(old_package.module_name, "shutdown")
            self._purge_plugin_runtime(old_package.module_name)

            backup = root / f".backup-{old_package.name}-{time.time_ns()}"
            old_package.root_dir.replace(backup)
            try:
                staging.replace(old_package.root_dir)
                staging = None
                swapped = True
                final_package = load_package(old_package.root_dir)
                self.external_packages[final_package.name] = final_package
                if should_load:
                    self._load_external_package(final_package)
                if self._hooks_started and should_load:
                    await self._invoke_lifecycle_hooks(final_package.module_name, "startup")
            except Exception:
                # 回滚：清理半加载状态，恢复旧目录与旧运行时
                self._purge_plugin_runtime(f"neobot.plugins.{old_package.name}")
                if old_package.root_dir.exists():
                    shutil.rmtree(old_package.root_dir, ignore_errors=True)
                if backup.exists():
                    backup.replace(old_package.root_dir)
                    backup = None
                restored = load_package(old_package.root_dir)
                self.external_packages[restored.name] = restored
                if was_loaded or should_load:
                    try:
                        self._load_external_package(restored)
                        if self._hooks_started and was_loaded:
                            await self._invoke_lifecycle_hooks(restored.module_name, "startup")
                    except Exception as restore_exc:
                        self.logger.exception(
                            f"外部插件 {old_package.name} 回滚后重新加载失败: {restore_exc}"
                        )
                raise
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
                backup = None
            if should_load:
                state.clear_disabled(old_package.name)
            self.logger.success(
                f"外部插件 {old_package.name} 已更新到 v{final_package.manifest.version}"
            )
            return final_package
        finally:
            if staging is not None and staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            if backup is not None and backup.exists() and swapped:
                # 异常路径中若仍有 backup，恢复现场由上面的回滚逻辑处理；这里只清理孤立 staging
                pass

    async def uninstall_plugin_package(self, name: str) -> bool:
        """卸载外部插件：停止运行、移除注册状态、删除插件目录。"""
        package = self.get_external_package(name)
        if package is None:
            raise PluginNotFoundError(plugin_name=name, message="未安装该外部插件")
        was_loaded = package.module_name in self.loaded_plugins
        await self._unload_external_runtime(package)
        self.external_packages.pop(package.name, None)
        trash = package.root_dir.parent / f".trash-{package.name}-{time.time_ns()}"
        try:
            if package.root_dir.exists():
                package.root_dir.replace(trash)
            if trash.exists():
                shutil.rmtree(trash)
        except OSError as exc:
            if trash.exists() and not package.root_dir.exists():
                try:
                    trash.replace(package.root_dir)
                except OSError:
                    pass
            self.external_packages[package.name] = package
            if was_loaded:
                try:
                    self._load_external_package(package)
                except Exception:
                    pass
            raise PluginPackageError(f"删除插件目录失败: {exc}") from exc
        self._state_store().remove(package.name)
        self.logger.success(f"外部插件 {package.name} 已卸载")
        return True

    async def enable_plugin_package(self, name: str) -> bool:
        """启用并加载外部插件，持久化启用状态。"""
        package = self.get_external_package(name)
        if package is None:
            raise PluginNotFoundError(plugin_name=name, message="未安装该外部插件")
        state = self._state_store()
        if package.module_name in self.loaded_plugins:
            state.set_disabled(package.name, False)
            return True
        check_python_dependencies(package.manifest)
        self._assert_dependencies_loaded(package)
        try:
            self._load_external_package(package)
            if self._hooks_started:
                await self._invoke_lifecycle_hooks(package.module_name, "startup")
        except Exception:
            self._purge_plugin_runtime(package.module_name)
            state.set_disabled(package.name, True)
            raise
        state.set_disabled(package.name, False)
        self.logger.success(f"外部插件 {package.name} 已启用")
        return True

    async def disable_plugin_package(self, name: str) -> bool:
        """禁用外部插件：停止运行并保留文件，持久化禁用状态。"""
        package = self.get_external_package(name)
        if package is None:
            raise PluginNotFoundError(plugin_name=name, message="未安装该外部插件")
        await self._unload_external_runtime(package)
        self._state_store().set_disabled(package.name, True)
        self.logger.info(f"外部插件 {package.name} 已禁用")
        return True

    async def sync_external_plugins(self) -> None:
        """重新扫描外部目录：卸载被删除的插件，加载新增/仍启用但未运行的插件。"""
        scanned, errors = scan_packages(self.get_external_dirs())
        for path, message in errors:
            self.logger.error(f"外部插件包校验失败 {path}: {message}")
        for name, package in list(self.external_packages.items()):
            if name not in scanned:
                await self._unload_external_runtime(package)
                self.external_packages.pop(name, None)
        builtin_modules = self._builtin_module_names()
        state = self._state_store()
        for name, package in scanned.items():
            if package.module_name in builtin_modules:
                continue
            self.external_packages[name] = package
        to_load: Dict[str, PluginPackage] = {}
        for name, package in self.external_packages.items():
            if package.module_name in self.loaded_plugins:
                continue
            if state.is_disabled(name):
                continue
            to_load[name] = package
        ordered, blocked = self._order_external_packages(to_load)
        for name, reason in blocked.items():
            self.logger.error(f"外部插件 {name} 无法加载: {reason}")
        for package in ordered:
            try:
                check_python_dependencies(package.manifest)
                self._assert_dependencies_loaded(package)
                self._load_external_package(package)
                if self._hooks_started:
                    await self._invoke_lifecycle_hooks(package.module_name, "startup")
                self.logger.success(f"外部插件 {package.name} 已同步加载")
            except Exception as exc:
                self.logger.error(f"同步加载外部插件 {package.name} 失败: {exc}")

    def _check_contract_boundary(
        self, module_name: str, module: object
    ) -> List[str]:
        """
        对已加载插件做 import 边界检查(插件 API 契约)。

        - 新式契约插件(manifest 声明 api_version)违规 -> 抛 PluginLoadError 拒绝加载;
        - 旧式插件违规 -> 记入聚合告警,保持兼容继续加载。

        :return: 违规的内部模块路径列表(无违规时为空列表)。
        """
        from ...plugin_api._checker import scan_module_file
        from ...plugin_api.manifest import is_contract_plugin

        file_path = getattr(module, "__file__", None)
        violations = scan_module_file(file_path) if file_path else []

        if not violations:
            return []

        if is_contract_plugin(module):
            # 契约插件违规:卸载已注册的处理器并拒绝加载
            self.command_manager.unload_plugin(module_name)
            raise PluginLoadError(
                plugin_name=module_name,
                message=(
                    f"插件 {module_name} 违反插件 API 契约:直接 import 了内部模块 "
                    f"{violations}。插件只允许使用 neobot.plugin_api 命名空间,"
                    f"请参考 docs/plugin-api.md 迁移。"
                ),
            )

        self._legacy_import_violations.append((module_name, violations))
        return violations

    def _store_manifest(self, module_name: str, module: object) -> None:
        """解析插件清单并注册到 CommandManager(供 /help 等使用)。"""
        from ...plugin_api.manifest import resolve_manifest, to_stored_dict

        meta = resolve_manifest(module)
        stored = to_stored_dict(meta)
        if stored is not None:
            self.command_manager.plugins[module_name] = stored

    def _log_legacy_violations(self) -> None:
        """启动结束时聚合输出旧式插件的契约违规警告,避免逐条刷屏。"""
        if not self._legacy_import_violations:
            return
        names = sorted(name for name, _ in self._legacy_import_violations)
        self.logger.warning(
            f"{len(names)} 个插件仍直接 import 框架内部模块(neobot.core.* / "
            f"neobot.adapters.*): {names}。内部模块不保证 API 稳定,将在未来版本移除;"
            f"请迁移到 neobot.plugin_api 契约命名空间,见 docs/plugin-api.md。"
        )
        self.logger.debug(
            "契约违规明细: "
            + "; ".join(f"{n} -> {v}" for n, v in self._legacy_import_violations)
        )
        self._legacy_import_violations.clear()

    def load_all_plugins(self) -> None:
        """
        扫描并加载 `plugins` 目录下的所有插件。
        """
        # 使用 pathlib 获取更可靠的路径
        # 当前文件：src/neobot/core/managers/plugin_manager.py
        # 目标：src/neobot/plugins/
        current_dir = os.path.dirname(os.path.abspath(__file__))
        # 回退三级到项目根目录 (core/managers -> core -> neobot -> src)
        root_dir = os.path.dirname(os.path.dirname(os.path.dirname(current_dir)))
        plugin_dir = os.path.join(root_dir, "neobot", "plugins")
        
        # 使用完整的包名：neobot.plugins
        package_name = "neobot.plugins"

        # 无论后续是否提前 return,都先重置耗时记录,避免单例残留上次运行的旧数据
        self._load_timings = []

        if not os.path.exists(plugin_dir):
            self.logger.error(f"插件目录不存在：{plugin_dir}")
            self._load_external_packages()
            return

        self.logger.info(f"正在从 {package_name} 加载插件 (路径：{plugin_dir})...")

        total_start = time.perf_counter()

        for _, module_name, is_pkg in pkgutil.iter_modules([plugin_dir]):
            full_module_name = f"{package_name}.{module_name}"

            plugin_start = time.perf_counter()
            action = "加载"  # 初始化默认值
            try:
                if full_module_name in self.loaded_plugins:
                    self.command_manager.unload_plugin(full_module_name)
                    module = importlib.reload(sys.modules[full_module_name])
                    action = "重载"
                else:
                    module = importlib.import_module(full_module_name)
                    action = "加载"

                self._check_contract_boundary(full_module_name, module)
                self._store_manifest(full_module_name, module)

                self.loaded_plugins.add(full_module_name)

                type_str = "包" if is_pkg else "文件"
                elapsed = time.perf_counter() - plugin_start
                self._load_timings.append((full_module_name, elapsed))
                self.logger.success(
                    f"   [{type_str}] 成功{action}: {module_name} (耗时 {elapsed * 1000:.0f}ms)"
                )
            except SyncHandlerError as e:
                error = PluginLoadError(
                    plugin_name=module_name,
                    message=f"同步处理器错误: {str(e)}",
                    original_error=e
                )
                self.logger.error(f"   插件 {module_name} 加载失败: {error.message} (跳过此插件)")
                self.logger.log_custom_exception(error)
            except PluginLoadError as e:
                # 契约边界违规等加载期错误:单独记录,不吞成"未知错误"
                self.logger.error(f"   插件 {module_name} 加载失败: {e.message} (跳过此插件)")
                self.logger.log_custom_exception(e)
            except Exception as e:
                from ...plugin_api.manifest import PluginManifestError

                if isinstance(e, PluginManifestError):
                    # manifest 声明不合法:给出直接指向字段的错误信息
                    error = PluginLoadError(
                        plugin_name=module_name,
                        message=f"插件清单声明不合法: {str(e)}",
                        original_error=e
                    )
                else:
                    error = PluginLoadError(
                        plugin_name=module_name,
                        message=f"未知错误: {str(e)}",
                        original_error=e
                    )
                self.logger.exception(f"   加载插件 {module_name} 失败: {error.message}")
                self.logger.log_custom_exception(error)

        self._load_external_packages()
        self._log_legacy_violations()
        self._log_slow_plugins(total_elapsed=time.perf_counter() - total_start)

    def _log_slow_plugins(self, total_elapsed: float) -> None:
        """加载完成后输出总耗时；超过阈值的慢插件逐条告警。"""
        self.logger.info(f"插件加载完成：共 {len(self._load_timings)} 个成功，总耗时 {total_elapsed:.2f}s")
        if not self._load_timings:
            return
        slow = [(name, elapsed) for name, elapsed in self._load_timings if elapsed >= self.SLOW_PLUGIN_THRESHOLD]
        if not slow:
            return
        slow.sort(key=lambda x: -x[1])
        detail = ", ".join(f"{name} {elapsed * 1000:.0f}ms" for name, elapsed in slow)
        self.logger.warning(
            f"{len(slow)} 个插件加载耗时超过 {self.SLOW_PLUGIN_THRESHOLD:.2f}s，可能拖慢启动: {detail}"
        )

    def reload_plugin(self, full_module_name: str) -> bool:
        """
        精确重载单个插件。

        :return: 重载成功为 True；模块不存在或重载过程抛错为 False。
        """
        if full_module_name not in self.loaded_plugins:
            self.logger.warning(f"尝试重载一个未被加载的插件: {full_module_name}，将按首次加载处理。")

        external_package = self.get_external_package(full_module_name)
        if external_package is not None:
            if (
                external_package.module_name not in self.loaded_plugins
                and self._state_store().is_disabled(external_package.name)
            ):
                self.logger.info(f"外部插件 {external_package.name} 已禁用，跳过重载")
                return False
            try:
                self._load_external_package(external_package)
                self.logger.success(f"外部插件 {external_package.name} 已成功重载。")
                return True
            except Exception as e:
                error = PluginReloadError(
                    plugin_name=full_module_name,
                    message=f"外部插件重载失败: {e}",
                    original_error=e,
                )
                self._purge_plugin_runtime(full_module_name)
                self.logger.error(error.message)
                self.logger.log_custom_exception(error)
                return False

        if full_module_name not in sys.modules:
            reload_error = PluginNotFoundError(
                plugin_name=full_module_name,
                message="模块未在sys.modules中找到"
            )
            self.logger.error(f"重载失败: {reload_error.message}")
            self.logger.log_custom_exception(reload_error)
            return False

        try:
            self.command_manager.unload_plugin(full_module_name)
            module = importlib.reload(sys.modules[full_module_name])

            self._check_contract_boundary(full_module_name, module)
            self._store_manifest(full_module_name, module)

            self.logger.success(f"插件 {full_module_name} 已成功重载。")
            return True
        except SyncHandlerError as e:
            error = PluginReloadError(
                plugin_name=full_module_name,
                message=f"同步处理器错误: {str(e)}",
                original_error=e
            )
            self.logger.error(f"重载插件 {full_module_name} 失败: {error.message}")
            self.logger.log_custom_exception(error)
        except PluginLoadError as e:
            # 契约边界违规:重载被拒绝。清理残留状态,保持"未加载"一致性:
            # 处理器已由 unload_plugin 移除,这里同步移除 loaded_plugins 与 sys.modules,
            # 下次加载会走完整首次导入路径。
            self.loaded_plugins.discard(full_module_name)
            sys.modules.pop(full_module_name, None)
            self.logger.error(f"重载插件 {full_module_name} 失败: {e.message}")
            self.logger.log_custom_exception(e)
        except Exception as e:
            error = PluginReloadError(
                plugin_name=full_module_name,
                message=f"未知错误: {str(e)}",
                original_error=e
            )
            # 重载失败时统一清理残留状态（处理器可能已被 unload，避免 loaded_plugins 与运行态不一致）
            try:
                self.command_manager.unload_plugin(full_module_name)
            except Exception:
                pass
            self.loaded_plugins.discard(full_module_name)
            sys.modules.pop(full_module_name, None)
            self.logger.exception(f"重载插件 {full_module_name} 时发生错误: {error.message}")
            self.logger.log_custom_exception(error)
        return False

    def _owning_plugin(self, module_name: str) -> Optional[str]:
        """返回模块自身或包含它的已加载插件包名。"""
        if module_name in self.loaded_plugins:
            return module_name
        parts = module_name.split(".")
        for index in range(len(parts) - 1, 0, -1):
            parent = ".".join(parts[:index])
            if parent in self.loaded_plugins:
                return parent
        return None

    async def _invoke_lifecycle_hooks(self, module_name: str, kind: str) -> None:
        """调用某模块的启动或关闭钩子。单个钩子失败不影响其余钩子。"""
        label = "启动" if kind == "startup" else "关闭"
        host = self._process_hosts.get(module_name)
        if host is not None:
            try:
                errors = await host.lifecycle(kind)
            except Exception as e:
                self.logger.error(f"隔离插件 {module_name} {label}钩子执行失败: {e}")
                return
            for error in errors:
                self.logger.error(f"隔离插件 {module_name} {label}钩子失败: {error}")
            return

        from ...plugin_api.lifecycle import hooks_for

        policy = self._isolation_policies.get(module_name)
        for hook in hooks_for(module_name, kind):
            try:
                if policy is not None:
                    with plugin_scope(policy):
                        result = hook()
                        if inspect.isawaitable(result):
                            await result
                else:
                    result = hook()
                    if inspect.isawaitable(result):
                        await result
            except Exception as e:
                self.logger.exception(
                    f"插件 {module_name} {label}钩子 {getattr(hook, '__name__', hook)} 失败: {e}"
                )

    async def run_startup_hooks(self) -> None:
        """调用所有已加载插件的启动钩子。应在 Redis 初始化之后调用。"""
        for name in sorted(self.loaded_plugins):
            await self._invoke_lifecycle_hooks(name, "startup")
        self._hooks_started = True

    async def run_shutdown_hooks(self) -> None:
        """调用所有已加载插件的关闭钩子（进程退出时）。"""
        for name in sorted(self.loaded_plugins):
            await self._invoke_lifecycle_hooks(name, "shutdown")
        self._hooks_started = False

    async def reload_plugin_async(self, full_module_name: str) -> bool:
        """
        热重载插件，并在重载前后调用生命周期钩子。

        关闭钩子在 ``importlib.reload`` 之前执行，这样旧模块里的后台任务句柄还在。
        重载的是某个已加载插件包的子模块时，会重启该插件包的钩子
        （例如 discord_cross 的 Redis 订阅），子模块自身重载失败时仍会把包拉起来。
        被重载模块本身重载失败时，不再调用它的启动钩子。
        """
        parent = self._owning_plugin(full_module_name)
        restart_parent = parent is not None and parent != full_module_name
        if restart_parent and parent is not None:
            await self._invoke_lifecycle_hooks(parent, "shutdown")
        await self._invoke_lifecycle_hooks(full_module_name, "shutdown")

        ok = self.reload_plugin(full_module_name)

        if restart_parent and parent is not None:
            await self._invoke_lifecycle_hooks(parent, "startup")
        if ok:
            await self._invoke_lifecycle_hooks(full_module_name, "startup")
        else:
            self.logger.error(f"插件 {full_module_name} 重载失败，已跳过其启动钩子")
        return ok


plugin_manager = PluginManager(command_manager=command_manager)
