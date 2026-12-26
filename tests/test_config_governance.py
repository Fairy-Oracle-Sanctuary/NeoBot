"""配置治理（ROADMAP 3.4）：分节、独立文件、热重载与人性化校验错误。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import BaseModel

from neobot.core.config_loader import (
    CONFIG_SECTION_GROUPS,
    Config,
)
from neobot.core.config_models import ConfigModel
from neobot.core.isolation import IsolationPolicy, plugin_scope
from neobot.core.isolation.policy import IsolationLimits, PluginIsolationError
from neobot.core.plugin_config import PluginConfigStore
from neobot.core.utils.exceptions import ConfigValidationError, PluginConfigError

ROOT = Path(__file__).resolve().parents[1]

BASE_CONFIG = '''
[napcat_ws]
uri = "ws://localhost:8080"

[bot]
command = ["/"]

[redis]
host = "localhost"
port = 6379
db = 0
password = ""

[mysql]
host = "localhost"
port = 3306
user = "root"
password = "secretpass"
db = "neobot"

[docker]
base_url = ""

[image_manager]
image_height = 1920
image_width = 1080

[reverse_ws]
enabled = false
host = "127.0.0.1"
port = 3002
'''


def _write_config(path: Path, extra: str = "", base: str = BASE_CONFIG) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(base + extra, encoding="utf-8")
    return path


# ── 1. 分节治理与 config.d ────────────────────────────────────


def test_section_groups_cover_every_config_section_once():
    grouped = []
    for names in CONFIG_SECTION_GROUPS.values():
        grouped.extend(names)
    assert len(grouped) == len(set(grouped)), "配置节不能归属多个分组"
    assert set(grouped) == set(ConfigModel.model_fields)


def test_example_config_loads_without_unknown_key_warnings():
    config = Config(str(ROOT / "config.example.toml"))
    assert config.warnings == []
    assert config.logging.level == "INFO"
    assert config.plugins.config_dir == "plugins_config"
    assert config.local_file_server.enabled is False


def test_config_d_overlay_and_env_precedence(tmp_path, monkeypatch):
    config_file = _write_config(
        tmp_path / "config.toml",
        extra='\n[plugins]\ndirs = ["a"]\nstate_file = "state.json"\n',
    )
    config_d = tmp_path / "config.d"
    config_d.mkdir()
    (config_d / "10-platform.toml").write_text(
        '[reverse_ws]\nport = 3999\n\n[plugins]\ndefault_isolation = "process"\n',
        encoding="utf-8",
    )
    (config_d / "20-plugin.toml").write_text(
        '[music]\napi_style = "netease_url"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("LOG_LEVEL", "WARNING")

    config = Config(str(config_file))
    # config.d 覆盖 config.toml，且深度合并保留 config.toml 中的其他字段
    assert config.reverse_ws.port == 3999
    assert config.music.api_style == "netease_url"
    assert config.plugins.dirs == ["a"]
    assert config.plugins.state_file == "state.json"
    assert config.plugins.default_isolation == "process"
    # 环境变量优先级高于 config.d
    assert config.logging.level == "WARNING"
    assert len(config.loaded_files) == 3

    monkeypatch.setenv("REVERSE_WS_PORT", "4000")
    config2 = Config(str(config_file))
    assert config2.reverse_ws.port == 4000


def test_env_config_file_and_plugin_config_dir(tmp_path, monkeypatch):
    custom = _write_config(tmp_path / "custom.toml")
    monkeypatch.setenv("NEOBOT_CONFIG_FILE", str(custom))
    monkeypatch.setenv("NEOBOT_PLUGIN_CONFIG_DIR", str(tmp_path / "my_plugin_conf"))
    config = Config()
    assert config.path == custom
    assert config.plugin_config_dir == (tmp_path / "my_plugin_conf").resolve()


def test_generated_example_config_has_restricted_permissions(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    target = tmp_path / "fresh" / "config.toml"
    config = Config(str(target))
    assert target.is_file()
    assert config.path == target
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o600


def test_safe_config_model_defaults():
    # 直接构造模型验证默认值，避免依赖全局文件
    from neobot.core.config_models import LocalFileServerModel, ReverseWSModel

    assert LocalFileServerModel().enabled is False
    assert LocalFileServerModel().host == "127.0.0.1"
    assert ReverseWSModel().host == "127.0.0.1"


# ── 2. 热重载与人性化错误 ────────────────────────────────────


def test_hot_reload_updates_config_and_reports_restart_required(tmp_path, monkeypatch):
    import importlib

    logger_module = importlib.import_module("neobot.core.utils.logger")

    config_file = _write_config(
        tmp_path / "config.toml",
        extra='\n[dice]\ncooldown_seconds = 3\n',
    )
    config = Config(str(config_file))
    listener_results = []
    config.add_reload_listener(listener_results.append)

    original_levels = (
        logger_module.LOG_LEVEL,
        logger_module.FILE_LEVEL,
        logger_module.CONSOLE_LEVEL,
    )
    try:
        _write_config(
            config_file,
            extra='\n[dice]\ncooldown_seconds = 9\n',
            base=BASE_CONFIG.replace("port = 6379", "port = 6380") + '\n[logging]\nlevel = "DEBUG"\n',
        )
        result = config.reload()

        assert config.dice.cooldown_seconds == 9
        assert config.redis.port == 6380
        assert config.logging.level == "DEBUG"
        assert "dice.cooldown_seconds" in result["changed"]
        assert "redis.port" in result["restart_required"]
        assert "dice" in result["changed_sections"]
        assert listener_results and listener_results[-1] == result
        assert logger_module.LOG_LEVEL == "DEBUG"
    finally:
        logger_module.apply_logging_config(
            level=original_levels[0],
            file_level=original_levels[1],
            console_level=original_levels[2],
            retention_days=7,
        )


def test_reload_validation_failure_keeps_old_config(tmp_path):
    config_file = _write_config(
        tmp_path / "config.toml",
        extra='\n[dice]\ncooldown_seconds = 3\n',
    )
    config = Config(str(config_file))
    config_file.write_text(BASE_CONFIG + '\n[dice]\ncooldown_seconds = "bad"\n', encoding="utf-8")

    with pytest.raises(ConfigValidationError) as exc_info:
        config.reload()

    assert config.dice.cooldown_seconds == 3
    message = str(exc_info.value)
    assert "[dice] cooldown_seconds" in message
    assert "应为整数" in message


def test_validation_errors_are_human_friendly_and_redact_secrets(tmp_path):
    bad_config = (
        BASE_CONFIG.replace("port = 6379", "port = 99999")
        .replace('password = "secretpass"', "password = 12345")
        + '\n[logging]\nlevel = "LOUD"\n\n[threading]\nmax_workers = 0\n'
    )
    config_file = tmp_path / "config.toml"
    config_file.write_text(bad_config, encoding="utf-8")

    with pytest.raises(ConfigValidationError) as exc_info:
        Config(str(config_file))

    error = exc_info.value
    details = getattr(error, "details", [])
    text = "\n".join(details)
    assert "[logging] level" in text
    assert "合法取值: TRACE / DEBUG / INFO / SUCCESS / WARNING / ERROR / CRITICAL" in text
    assert 'level = "INFO"' in text
    assert "[redis] port" in text
    assert "必须 <= 65535" in text
    assert "[threading] max_workers" in text
    assert "必须 >= 1" in text
    assert "[mysql] password" in text
    assert "***（已脱敏）" in text
    assert "secretpass" not in text
    assert "12345" not in text


def test_unknown_config_keys_warn_with_suggestion(tmp_path):
    config_file = _write_config(
        tmp_path / "config.toml",
        extra='\n[loggin]\nlevel = "INFO"\n\n[dice]\nmax_dicee = 1\n',
    )
    config = Config(str(config_file))
    warnings = "\n".join(config.warnings)
    assert "loggin" in warnings
    assert "logging" in warnings
    assert "dice.max_dicee" in warnings
    assert "max_dice" in warnings


# ── 3. 插件独立配置与默认值 ──────────────────────────────────


def test_plugin_config_defaults_merge_and_hot_refresh(tmp_path):
    store = PluginConfigStore(tmp_path / "plugins_config")
    config_path = store.path_for("demo_plugin")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        'greeting = "from-file"\n\n[nested]\na = 2\n',
        encoding="utf-8",
    )

    defaults = {
        "greeting": "default",
        "only_default": True,
        "nested": {"a": 1, "b": 3},
    }
    cfg = store.get("demo_plugin", defaults=defaults)
    assert cfg == {
        "greeting": "from-file",
        "only_default": True,
        "nested": {"a": 2, "b": 3},
    }

    # 修改文件后按 mtime 自动刷新，无需手动重载
    config_path.write_text('greeting = "updated"\n', encoding="utf-8")
    os.utime(config_path, (config_path.stat().st_atime, config_path.stat().st_mtime + 5))
    cfg2 = store.get("demo_plugin", defaults=defaults)
    assert cfg2["greeting"] == "updated"
    assert cfg2["nested"] == {"a": 1, "b": 3}


def test_plugin_config_pydantic_model_and_errors(tmp_path):
    class DemoConfig(BaseModel):
        greeting: str = "default"
        limit: int = 5

    store = PluginConfigStore(tmp_path / "plugins_config")
    path = store.path_for("model_plugin")
    path.parent.mkdir(parents=True, exist_ok=True)

    # 未写文件时使用模型默认值
    cfg = store.get("model_plugin", model=DemoConfig)
    assert isinstance(cfg, DemoConfig)
    assert cfg.greeting == "default" and cfg.limit == 5

    path.write_text('limit = "bad"\n', encoding="utf-8")
    with pytest.raises(PluginConfigError) as exc_info:
        store.get("model_plugin", model=DemoConfig)
    message = str(exc_info.value)
    assert "[model_plugin]" in message
    assert "limit" in message
    assert "应为整数" in message

    path.write_text("not = [valid\n", encoding="utf-8")
    with pytest.raises(PluginConfigError) as exc_info:
        store.get("model_plugin", model=DemoConfig)
    assert "TOML 语法错误" in str(exc_info.value)


def test_plugin_config_rejects_path_traversal_and_symlink_escape(tmp_path):
    config_dir = tmp_path / "plugins_config"
    config_dir.mkdir()
    store = PluginConfigStore(config_dir)

    for bad_name in ("../evil", "a/b", "", "1bad"):
        with pytest.raises(PluginConfigError):
            store.path_for(bad_name)

    outside = tmp_path / "outside.toml"
    outside.write_text('secret = "x"\n', encoding="utf-8")
    link = config_dir / "evil_link.toml"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台不支持创建符号链接")
    with pytest.raises(PluginConfigError):
        store.path_for("evil_link")


def test_plugin_config_api_scopes_external_plugins(tmp_path, monkeypatch):
    import importlib

    from neobot.plugin_api import plugin_config

    config_api = importlib.import_module("neobot.plugin_api.config")
    temp_config = Config(str(_write_config(tmp_path / "config.toml")))
    monkeypatch.setattr(config_api, "_global_config", temp_config)

    plugin_dir = tmp_path / "plugins_config"
    plugin_dir.mkdir(exist_ok=True)
    (plugin_dir / "demo_plugin.toml").write_text('greeting = "scoped"\n', encoding="utf-8")

    # 内置插件 / 非隔离作用域可直接读取
    assert plugin_config.get("demo_plugin", defaults={"greeting": "default"})["greeting"] == "scoped"

    policy = IsolationPolicy(
        plugin_name="demo_plugin",
        plugin_root=str(tmp_path / "pkg"),
        data_dir=str(tmp_path / "data"),
        limits=IsolationLimits(),
    )
    with plugin_scope(policy):
        assert (
            plugin_config.get("demo_plugin", defaults={"greeting": "default"})["greeting"]
            == "scoped"
        )
        with pytest.raises(PluginIsolationError):
            plugin_config.get("other_plugin", defaults={})
