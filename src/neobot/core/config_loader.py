"""
配置加载模块

负责读取和解析 config.toml 配置文件，提供全局配置对象。
支持：
- 可选 ``config.d/*.toml`` 分文件覆盖（核心 / 平台 / 插件配置分离）；
- 环境变量覆盖敏感配置；
- 插件独立配置文件与默认值（:class:`PluginConfigStore`）；
- 配置热重载（:meth:`Config.reload`）与人性化校验错误信息。
"""
from __future__ import annotations

import asyncio
import inspect
import os
import stat
import tomllib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import ValidationError

from .config_models import (
    ConfigModel,
    NapCatWSModel,
    BotModel,
    RedisModel,
    DockerModel,
    CodePyModel,
    LinkCacheModel,
    ReminderModel,
    ChattyModel,
    BirthdayModel,
    ImageManagerModel,
    MySQLModel,
    ReverseWSModel,
    ThreadingModel,
    BilibiliModel,
    DouyinModel,
    JinmanModel,
    EhentaiModel,
    DivingFishModel,
    LocalFileServerModel,
    DiscordModel,
    TelegramModel,
    CrossPlatformModel,
    LoggingModel,
    McCAdapterModel,
    DailyModel,
    DiceModel,
    PokeModel,
    PollModel,
    CaptionModel,
    SaucenaoModel,
    E926Model,
    MusicModel,
    DailyCpModel,
    DailyNewsModel,
    PluginsModel,
)
from .config_utils import deep_diff, deep_merge
from .config_validation import collect_unknown_config_keys, format_validation_errors
from .plugin_config import PluginConfigStore
from .utils.env_loader import env_loader
from .utils.exceptions import ConfigError, ConfigNotFoundError, ConfigValidationError
from .utils.logger import (
    ModuleLogger,
    apply_logging_config,
    apply_retention_days,
    resolve_retention_days,
)

DEFAULT_CONFIG_FILE = "config.toml"
CONFIG_D_DIRNAME = "config.d"

#: 配置分节治理：每个配置节归属一个分组（供文档、校验工具与测试使用）
CONFIG_SECTION_GROUPS: Dict[str, Tuple[str, ...]] = {
    "core": ("bot", "logging", "threading", "image_manager", "link_cache", "plugins"),
    "platform": (
        "napcat_ws",
        "discord",
        "telegram",
        "reverse_ws",
        "local_file_server",
        "cross_platform",
        "mcc_adapter",
    ),
    "service": ("redis", "mysql", "docker", "code_py"),
    "plugin": (
        "daily",
        "daily_cp",
        "daily_news",
        "dice",
        "poke",
        "poll",
        "caption",
        "saucenao",
        "e926",
        "music",
        "birthday",
        "chatty",
        "reminder",
        "bilibili",
        "douyin",
        "jinman",
        "ehentai",
        "divingfish",
    ),
}

#: 这些配置节涉及连接/端口/服务生命周期，热重载后需要重启进程才能完全生效
RESTART_REQUIRED_SECTIONS = frozenset(
    {
        "napcat_ws",
        "redis",
        "mysql",
        "docker",
        "reverse_ws",
        "local_file_server",
        "discord",
        "telegram",
        "mcc_adapter",
    }
)


class Config:
    """
    配置加载类，负责读取和解析 config.toml 文件
    支持从环境变量覆盖敏感配置、config.d 覆盖、插件配置与热重载。
    """

    def __init__(self, file_path: Optional[str] = None):
        """
        初始化配置加载器

        :param file_path: 配置文件路径，默认读取 NEOBOT_CONFIG_FILE 或 "config.toml"
        """
        if file_path is None:
            file_path = os.environ.get("NEOBOT_CONFIG_FILE", DEFAULT_CONFIG_FILE)
        self.path = Path(file_path)
        self._model: ConfigModel
        self.logger = ModuleLogger("ConfigLoader")
        self._loaded_files: List[Path] = []
        self._warnings: List[str] = []
        self._reload_listeners: List[Callable[[Dict[str, Any]], Any]] = []
        self._plugin_config_store = PluginConfigStore(
            self.path.expanduser().resolve().parent / "plugins_config",
            logger=ModuleLogger("PluginConfig"),
        )
        env_loader.load()
        self.load()

    # ── 加载与重载 ──────────────────────────────────────────────

    def load(self):
        """
        加载并验证配置文件

        :raises ConfigNotFoundError: 如果配置文件不存在
        :raises ConfigValidationError: 如果配置格式不正确
        :raises ConfigError: 如果加载配置时发生其他错误
        """
        self._check_file_permissions()

        if not self.path.exists():
            self.logger.warning(f"配置文件 {self.path} 未找到，正在生成示例配置...")
            self._generate_example_config()
            self.logger.success(f"示例配置已生成: {self.path}")
            self.logger.info("请编辑配置文件后重新启动程序")

        try:
            self.logger.info(f"正在从 {self.path} 加载配置...")
            raw_config = self._read_raw_config()
            self._warnings = [
                f"配置 {self.path}: {message}"
                for message in collect_unknown_config_keys(raw_config, ConfigModel)
            ]
            for warning in self._warnings:
                self.logger.warning(warning)

            raw_config = self._override_with_env_vars(raw_config)
            model = ConfigModel(**raw_config)
        except ValidationError as e:
            details = format_validation_errors(e, config_path=str(self.path))
            validation_error = ConfigValidationError(message="\n".join(details))
            validation_error.original_error = e
            validation_error.details = details  # type: ignore[attr-defined]

            self.logger.error("配置验证失败，请按以下提示修正：")
            for line in details:
                self.logger.error(line)
            self.logger.log_custom_exception(validation_error)
            raise validation_error
        except tomllib.TOMLDecodeError as e:
            error = ConfigError(message=self._format_toml_error(e, self.path))
            error.original_error = e
            self.logger.error(error.message)
            self.logger.log_custom_exception(error)
            raise error
        except ConfigError as e:
            self.logger.error(str(e))
            self.logger.log_custom_exception(e)
            raise
        except Exception as e:
            error = ConfigError(message=f"加载配置文件时发生未知错误: {e}")
            error.original_error = e
            self.logger.exception(f"加载配置文件时发生未知错误: {error.message}")
            self.logger.log_custom_exception(error)
            raise error

        self._apply_model(model, apply_levels=False)
        self.logger.success("配置加载并验证成功！")

    def reload(self) -> Dict[str, Any]:
        """
        重新读取配置并原子切换；校验失败时保留旧配置并抛出 :class:`ConfigValidationError`。

        Returns:
            包含 ``changed``（变更字段路径）、``changed_sections``、
            ``restart_required``（需要重启才能生效的字段）与 ``warnings`` 的结果字典。
        """
        old_dump = self._model.model_dump()
        try:
            raw_config = self._read_raw_config()
            warnings = [
                f"配置 {self.path}: {message}"
                for message in collect_unknown_config_keys(raw_config, ConfigModel)
            ]
            raw_config = self._override_with_env_vars(raw_config)
            new_model = ConfigModel(**raw_config)
        except ValidationError as e:
            details = format_validation_errors(e, config_path=str(self.path))
            error = ConfigValidationError(message="\n".join(details))
            error.original_error = e
            error.details = details  # type: ignore[attr-defined]
            self.logger.error("配置热重载校验失败，继续使用旧配置：")
            for line in details:
                self.logger.error(line)
            raise error
        except tomllib.TOMLDecodeError as e:
            error = ConfigError(message=self._format_toml_error(e, self.path))
            error.original_error = e
            self.logger.error(f"配置热重载失败，继续使用旧配置：{error.message}")
            raise error
        except ConfigError as e:
            self.logger.error(f"配置热重载失败，继续使用旧配置：{e}")
            raise
        except Exception as e:
            error = ConfigError(message=f"配置热重载失败: {e}")
            error.original_error = e
            self.logger.error(str(error))
            raise error

        new_dump = new_model.model_dump()
        changed = deep_diff(old_dump, new_dump)
        changed_sections = sorted(
            {item.split(".", 1)[0].split("[", 1)[0] for item in changed if item}
        )
        self._warnings = warnings
        for warning in warnings:
            self.logger.warning(warning)
        self._apply_model(new_model, apply_levels=("logging" in changed_sections))

        restart_required = [
            item for item in changed if item.split(".", 1)[0] in RESTART_REQUIRED_SECTIONS
        ]
        result: Dict[str, Any] = {
            "changed": changed,
            "changed_sections": changed_sections,
            "restart_required": restart_required,
            "warnings": list(warnings),
        }
        if changed:
            self.logger.success(
                f"配置热重载成功，变更节: {', '.join(changed_sections) or '无'}"
            )
            if restart_required:
                self.logger.warning(
                    "以下配置变更需要重启进程才能完全生效: "
                    + ", ".join(restart_required)
                )
        else:
            self.logger.info("检测到配置更新，但生效内容无变化。")
        self._notify_reload(result)
        return result

    def _apply_model(self, model: ConfigModel, *, apply_levels: bool) -> None:
        self._model = model
        try:
            if apply_levels:
                apply_logging_config(
                    level=model.logging.level,
                    file_level=model.logging.file_level,
                    console_level=model.logging.console_level,
                    retention_days=model.logging.retention_days,
                )
            else:
                apply_retention_days(model.logging.retention_days)
        except Exception as exc:
            self.logger.warning(f"应用日志配置失败: {exc}")
        self._plugin_config_store.set_directory(self._resolve_plugin_config_dir(model))

    def _resolve_plugin_config_dir(self, model: ConfigModel) -> Path:
        raw = (model.plugins.config_dir or "plugins_config").strip()
        directory = Path(os.path.expanduser(raw))
        if not directory.is_absolute():
            directory = self.path.expanduser().resolve().parent / directory
        try:
            return directory.resolve()
        except OSError:
            return directory.absolute()

    def add_reload_listener(self, callback: Callable[[Dict[str, Any]], Any]) -> None:
        if callback not in self._reload_listeners:
            self._reload_listeners.append(callback)

    def remove_reload_listener(self, callback: Callable[[Dict[str, Any]], Any]) -> None:
        if callback in self._reload_listeners:
            self._reload_listeners.remove(callback)

    def _notify_reload(self, result: Dict[str, Any]) -> None:
        for callback in list(self._reload_listeners):
            try:
                returned = callback(result)
                if inspect.isawaitable(returned):
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(returned)
                    except RuntimeError:
                        close = getattr(returned, "close", None)
                        if callable(close):
                            close()
            except Exception as exc:
                self.logger.error(f"配置重载监听器执行失败: {type(exc).__name__}: {exc}")

    # ── 文件读取与权限检查 ──────────────────────────────────────

    @staticmethod
    def _format_toml_error(exc: tomllib.TOMLDecodeError, path: Path) -> str:
        line = getattr(exc, "lineno", None)
        column = getattr(exc, "colno", None)
        location = f"（第 {line} 行，第 {column} 列）" if line and column else ""
        return f"配置文件 {path} 存在 TOML 语法错误{location}: {exc}"

    def _read_raw_config(self) -> Dict[str, Any]:
        with open(self.path, "rb") as file:
            raw_config: Dict[str, Any] = tomllib.load(file)
        loaded_files = [self.path]
        config_d = self.path.parent / CONFIG_D_DIRNAME
        if config_d.is_dir():
            for extra_file in sorted(config_d.glob("*.toml")):
                if not extra_file.is_file():
                    continue
                self._warn_if_world_accessible(extra_file)
                try:
                    with open(extra_file, "rb") as file:
                        overlay = tomllib.load(file)
                except tomllib.TOMLDecodeError:
                    raise
                except OSError as exc:
                    raise ConfigError(
                        message=f"读取附加配置 {extra_file} 失败: {exc}"
                    ) from exc
                raw_config = deep_merge(raw_config, overlay)
                loaded_files.append(extra_file)
        self._loaded_files = loaded_files
        return raw_config

    def _warn_if_world_accessible(self, path: Path) -> None:
        try:
            mode = path.stat().st_mode
        except OSError as exc:
            self.logger.warning(f"检查文件权限失败 ({path}): {exc}")
            return
        if mode & stat.S_IWOTH:
            self.logger.error(f"配置文件 {path} 其他用户可写，存在严重安全风险！建议: chmod 600 {path}")
        elif mode & stat.S_IROTH:
            self.logger.warning(f"配置文件 {path} 其他用户可读，存在安全风险，建议: chmod 600 {path}")

    def _check_file_permissions(self):
        """
        检查配置文件权限

        确保配置文件不会被其他用户读取，保护敏感信息。
        """
        if self.path.exists():
            self._warn_if_world_accessible(self.path)

    def _override_with_env_vars(self, raw_config: dict) -> dict:
        """
        使用环境变量覆盖敏感配置

        Args:
            raw_config: 原始配置字典

        Returns:
            更新后的配置字典
        """
        # MySQL 配置
        if 'mysql' in raw_config:
            mysql_config = raw_config['mysql']
            mysql_config['host'] = env_loader.get('MYSQL_HOST', mysql_config.get('host', 'localhost'))
            mysql_config['port'] = env_loader.get_int('MYSQL_PORT', mysql_config.get('port', 3306))
            mysql_config['user'] = env_loader.get('MYSQL_USER', mysql_config.get('user', 'root'))
            mysql_config['password'] = env_loader.get('MYSQL_PASSWORD', mysql_config.get('password', ''))
            mysql_config['db'] = env_loader.get('MYSQL_DB', mysql_config.get('db', 'neobot'))
            mysql_config['ssl'] = env_loader.get_bool('MYSQL_SSL', mysql_config.get('ssl', False))
            mysql_config['ssl_ca'] = env_loader.get('MYSQL_SSL_CA', mysql_config.get('ssl_ca'))

        # Redis 配置
        if 'redis' in raw_config:
            redis_config = raw_config['redis']
            redis_config['host'] = env_loader.get('REDIS_HOST', redis_config.get('host', 'localhost'))
            redis_config['port'] = env_loader.get_int('REDIS_PORT', redis_config.get('port', 6379))
            redis_config['db'] = env_loader.get_int('REDIS_DB', redis_config.get('db', 0))
            redis_config['password'] = env_loader.get('REDIS_PASSWORD', redis_config.get('password', ''))
            redis_config['signing_secret'] = env_loader.get('REDIS_SIGNING_SECRET', redis_config.get('signing_secret', ''))
            redis_config['ssl'] = env_loader.get_bool('REDIS_SSL', redis_config.get('ssl', False))
            redis_config['ssl_ca_certs'] = env_loader.get('REDIS_SSL_CA_CERTS', redis_config.get('ssl_ca_certs'))
            redis_config['allow_unsigned_pubsub'] = env_loader.get_bool(
                'REDIS_ALLOW_UNSIGNED_PUBSUB',
                redis_config.get('allow_unsigned_pubsub', False),
            )

        # NapCat WebSocket 配置
        if 'napcat_ws' in raw_config:
            ws_config = raw_config['napcat_ws']
            ws_config['uri'] = env_loader.get('NAPCAT_WS_URI', ws_config.get('uri', 'ws://localhost:8080'))
            ws_config['token'] = env_loader.get('NAPCAT_WS_TOKEN', ws_config.get('token', ''))

        # Discord 配置
        if 'discord' in raw_config:
            discord_config = raw_config['discord']
            discord_config['token'] = env_loader.get('DISCORD_TOKEN', discord_config.get('token', ''))
            discord_config['proxy'] = env_loader.get('DISCORD_PROXY', discord_config.get('proxy'))

        # Telegram 配置
        if (
            'telegram' in raw_config
            or env_loader.get('TELEGRAM_TOKEN')
            or env_loader.get('TELEGRAM_PROXY')
            or env_loader.get('TELEGRAM_ENABLED') is not None
        ):
            tg_config = raw_config.setdefault('telegram', {})
            tg_config['enabled'] = env_loader.get_bool(
                'TELEGRAM_ENABLED', tg_config.get('enabled', False)
            )
            tg_config['token'] = env_loader.get('TELEGRAM_TOKEN', tg_config.get('token', ''))
            tg_config['proxy'] = env_loader.get('TELEGRAM_PROXY', tg_config.get('proxy'))

        # Bilibili 配置
        if 'bilibili' in raw_config:
            bili_config = raw_config['bilibili']
            bili_config['sessdata'] = env_loader.get('BILIBILI_SESSDATA', bili_config.get('sessdata'))
            bili_config['bili_jct'] = env_loader.get('BILIBILI_BILI_JCT', bili_config.get('bili_jct'))
            bili_config['buvid3'] = env_loader.get('BILIBILI_BUVID3', bili_config.get('buvid3'))
            bili_config['dedeuserid'] = env_loader.get('BILIBILI_DEDEUSERID', bili_config.get('dedeuserid'))

        # Douyin 配置
        if 'douyin' in raw_config:
            douyin_config = raw_config['douyin']
            douyin_config['api_key'] = env_loader.get('DOUYIN_API_KEY', douyin_config.get('api_key', ''))
            douyin_config['qzqi_api_key'] = env_loader.get('DOUYIN_QZQI_APIKEY', douyin_config.get('qzqi_api_key', ''))
            douyin_config['makuo_token'] = env_loader.get('DOUYIN_MAKUO_TOKEN', douyin_config.get('makuo_token', ''))

        # Docker 配置
        if 'docker' in raw_config:
            docker_config = raw_config['docker']
            docker_config['base_url'] = env_loader.get('DOCKER_BASE_URL', docker_config.get('base_url'))
            docker_config['tls_verify'] = env_loader.get_bool('DOCKER_TLS_VERIFY', docker_config.get('tls_verify', False))

        # 反向 WebSocket 配置
        if 'reverse_ws' in raw_config:
            reverse_config = raw_config['reverse_ws']
            reverse_config['enabled'] = env_loader.get_bool('REVERSE_WS_ENABLED', reverse_config.get('enabled', False))
            reverse_config['host'] = env_loader.get('REVERSE_WS_HOST', reverse_config.get('host', '127.0.0.1'))
            reverse_config['port'] = env_loader.get_int('REVERSE_WS_PORT', reverse_config.get('port', 3002))
            reverse_config['token'] = env_loader.get('REVERSE_WS_TOKEN', reverse_config.get('token'))

        # 本地文件服务器配置
        if 'local_file_server' in raw_config:
            server_config = raw_config['local_file_server']
            server_config['enabled'] = env_loader.get_bool('LOCAL_FILE_SERVER_ENABLED', server_config.get('enabled', False))
            server_config['host'] = env_loader.get('LOCAL_FILE_SERVER_HOST', server_config.get('host', '127.0.0.1'))
            server_config['port'] = env_loader.get_int('LOCAL_FILE_SERVER_PORT', server_config.get('port', 3003))
            server_config['base_url'] = env_loader.get('LOCAL_FILE_SERVER_BASE_URL', server_config.get('base_url', ''))

        # 外部插件包与插件配置目录
        if (
            'plugins' in raw_config
            or env_loader.get('NEOBOT_PLUGIN_DIRS')
            or env_loader.get('NEOBOT_PLUGIN_CONFIG_DIR')
        ):
            plugin_config = raw_config.setdefault('plugins', {})
            dirs_env = env_loader.get_list('NEOBOT_PLUGIN_DIRS', None)
            if dirs_env:
                plugin_config['dirs'] = dirs_env
            state_env = env_loader.get('NEOBOT_PLUGINS_STATE_FILE')
            if state_env:
                plugin_config['state_file'] = state_env
            config_dir_env = env_loader.get('NEOBOT_PLUGIN_CONFIG_DIR')
            if config_dir_env:
                plugin_config['config_dir'] = config_dir_env
            isolation_env = env_loader.get('NEOBOT_PLUGIN_ISOLATION')
            if isolation_env:
                plugin_config['default_isolation'] = isolation_env.strip().lower()
            require_env = env_loader.get_bool('NEOBOT_PLUGIN_REQUIRE_TRUST_APPROVAL', None)
            if require_env is not None:
                plugin_config['require_trust_approval'] = require_env
            timeout_env = env_loader.get('NEOBOT_PLUGIN_PROCESS_TIMEOUT')
            if timeout_env:
                try:
                    plugin_config['process_timeout_seconds'] = float(timeout_env)
                except (TypeError, ValueError):
                    pass
            memory_env = env_loader.get('NEOBOT_PLUGIN_PROCESS_MEMORY_MB')
            if memory_env:
                try:
                    plugin_config['process_memory_mb'] = int(memory_env)
                except (TypeError, ValueError):
                    pass

        # 日志配置（即使 config.toml 未写 [logging]，环境变量也要生效）
        log_env_present = any(
            env_loader.get(key) is not None
            for key in ('LOG_LEVEL', 'LOG_FILE_LEVEL', 'LOG_CONSOLE_LEVEL', 'LOG_RETENTION_DAYS')
        )
        if 'logging' in raw_config or log_env_present:
            log_config = raw_config.setdefault('logging', {})
            log_config['level'] = env_loader.get('LOG_LEVEL', log_config.get('level', 'INFO'))
            log_config['file_level'] = env_loader.get('LOG_FILE_LEVEL', log_config.get('file_level', 'INFO'))
            log_config['console_level'] = env_loader.get('LOG_CONSOLE_LEVEL', log_config.get('console_level', 'INFO'))
            raw_days = env_loader.get('LOG_RETENTION_DAYS')
            if raw_days:
                log_config['retention_days'] = resolve_retention_days(raw_days)

        return raw_config

    def _generate_example_config(self):
        """
        生成示例配置文件
        """
        example_path = Path("config.example.toml")

        if not example_path.exists():
            self.logger.error(f"示例配置文件 {example_path} 不存在，无法生成配置")
            raise ConfigNotFoundError(message=f"示例配置文件 {example_path} 不存在")

        content = example_path.read_text(encoding="utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(content, encoding="utf-8")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # ── 插件配置 ────────────────────────────────────────────────

    @property
    def plugin_config_dir(self) -> Path:
        """插件独立配置文件目录。"""
        return self._plugin_config_store.config_dir

    @property
    def plugin_config_store(self) -> PluginConfigStore:
        return self._plugin_config_store

    def get_plugin_config(
        self,
        name: str,
        *,
        defaults: Optional[Dict[str, Any]] = None,
        model: Optional[Any] = None,
    ) -> Any:
        """读取插件独立配置并与默认值合并（可选 Pydantic 模型校验）。"""
        return self._plugin_config_store.get(name, defaults=defaults, model=model)

    def get_plugin_config_raw(self, name: str) -> Dict[str, Any]:
        """读取插件独立配置文件原始内容（不合并默认值）。"""
        return self._plugin_config_store.read_raw(name)

    @property
    def warnings(self) -> List[str]:
        """最近一次加载/重载产生的非致命告警（如未知配置项）。"""
        return list(self._warnings)

    @property
    def loaded_files(self) -> List[Path]:
        """最近一次加载实际读取的配置文件列表（含 config.toml 与 config.d/*.toml）。"""
        return list(self._loaded_files)

    # 通过属性访问配置
    @property
    def napcat_ws(self) -> NapCatWSModel:
        """获取 NapCat WebSocket 配置"""
        return self._model.napcat_ws

    @property
    def bot(self) -> BotModel:
        """获取 Bot 基础配置"""
        return self._model.bot

    @property
    def daily(self) -> DailyModel:
        """获取每日小功能配置。"""
        return self._model.daily

    @property
    def dice(self) -> DiceModel:
        return self._model.dice

    @property
    def poke(self) -> PokeModel:
        return self._model.poke

    @property
    def poll(self) -> PollModel:
        return self._model.poll

    @property
    def caption(self) -> CaptionModel:
        return self._model.caption

    @property
    def saucenao(self) -> SaucenaoModel:
        return self._model.saucenao

    @property
    def e926(self) -> E926Model:
        return self._model.e926

    @property
    def music(self) -> MusicModel:
        return self._model.music

    @property
    def daily_cp(self) -> DailyCpModel:
        return self._model.daily_cp

    @property
    def daily_news(self) -> DailyNewsModel:
        """获取早报配置。未写 [daily_news] 时使用默认值（关闭）。"""
        return self._model.daily_news

    @property
    def redis(self) -> RedisModel:
        """获取 Redis 配置"""
        return self._model.redis

    @property
    def mysql(self) -> MySQLModel:
        """获取 MySQL 配置"""
        return self._model.mysql

    @property
    def docker(self) -> DockerModel:
        """获取 Docker 配置"""
        return self._model.docker

    @property
    def code_py(self) -> CodePyModel:
        """获取 /py 沙箱开关。默认关闭。"""
        return self._model.code_py

    @property
    def plugins(self) -> PluginsModel:
        """获取外部插件包配置。"""
        return self._model.plugins

    @property
    def link_cache(self) -> LinkCacheModel:
        """获取链接解析缓存配置。"""
        return self._model.link_cache

    @property
    def reminder(self) -> ReminderModel:
        """获取定时提醒的上限。"""
        return self._model.reminder

    @property
    def chatty(self) -> ChattyModel:
        """获取话痨榜的条数和保留天数。"""
        return self._model.chatty

    @property
    def birthday(self) -> BirthdayModel:
        """获取生日提醒的时刻和提前查看天数。"""
        return self._model.birthday

    @property
    def image_manager(self) -> ImageManagerModel:
        """获取图片生成管理器配置"""
        return self._model.image_manager

    @property
    def reverse_ws(self) -> ReverseWSModel:
        """获取反向 WebSocket 配置"""
        return self._model.reverse_ws

    @property
    def threading(self) -> ThreadingModel:
        """获取线程管理配置"""
        return self._model.threading

    @property
    def bilibili(self) -> BilibiliModel:
        """获取 Bilibili 配置"""
        return self._model.bilibili

    @property
    def local_file_server(self) -> LocalFileServerModel:
        """获取本地文件服务器配置"""
        return self._model.local_file_server

    @property
    def discord(self) -> DiscordModel:
        """获取 Discord 配置"""
        return self._model.discord

    @property
    def telegram(self) -> TelegramModel:
        """获取 Telegram 配置"""
        return self._model.telegram

    @property
    def cross_platform(self) -> CrossPlatformModel:
        """获取跨平台配置"""
        return self._model.cross_platform

    @property
    def logging(self) -> LoggingModel:
        """获取日志配置"""
        return self._model.logging

    @property
    def mcc_adapter(self) -> McCAdapterModel:
        """获取 MCC 适配器配置"""
        return self._model.mcc_adapter

    @property
    def douyin(self) -> DouyinModel:
        """获取抖音解析配置"""
        return self._model.douyin

    @property
    def jinman(self) -> JinmanModel:
        """获取禁漫天堂（JMComic）配置"""
        return self._model.jinman

    @property
    def divingfish(self) -> DivingFishModel:
        """获取水鱼查分器（diving-fish）配置"""
        return self._model.divingfish

    @property
    def ehentai(self) -> EhentaiModel:
        """获取 E-Hentai 解析配置"""
        return self._model.ehentai


# 实例化全局配置对象
global_config = Config()
