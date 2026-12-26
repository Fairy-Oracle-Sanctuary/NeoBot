"""低危安全风险修复（L-1 ~ L-5）回归测试。"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import asyncio
import hashlib
import inspect
import os
import stat
import tomllib

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_l1_no_hardcoded_makuo_token_and_params_encoding():
    """L-1: douyin.py 不再包含硬编码 makuo token，且使用 params 传递查询参数。"""
    douyin_py = REPO_ROOT / "src/neobot/plugins/web_parser/parsers/douyin.py"
    source = douyin_py.read_text(encoding="utf-8")
    assert "MeCWQQbYm-8jsbsyoWNEug" not in source
    assert "makuo_token" in source
    assert "https://api.xinyew.cn/api/douyinjx?url=" not in source
    assert "https://api.makuo.cc/api/get.video.douyin?token=" not in source


def test_l2_reverse_ws_uses_constant_time_compare():
    """L-2: reverse_ws_manager._check_auth 使用 hmac.compare_digest 防止时序侧信道。"""
    ws_py = REPO_ROOT / "src/neobot/core/managers/reverse_ws_manager.py"
    source = ws_py.read_text(encoding="utf-8")
    assert "hmac.compare_digest" in source
    assert 'if auth == f"Bearer {self.auth_token}":' not in source


def test_l2_forwarder_uses_sha256_not_md5():
    """L-2: discord_cross/forwarder.py 使用 sha256 替代 md5。"""
    fwd_py = REPO_ROOT / "src/neobot/plugins/discord_cross/forwarder.py"
    source = fwd_py.read_text(encoding="utf-8")
    assert "hashlib.md5" not in source
    assert "hashlib.sha256" in source

    from neobot.plugins.discord_cross.forwarder import CrossPlatformForwarder

    platform, channel_id, digest = CrossPlatformForwarder._key("qq", 12345, "hello")
    assert platform == "qq"
    assert channel_id == 12345
    assert digest == hashlib.sha256(b"hello").hexdigest()


def test_l3_daily_news_rejects_xml_doctype_and_entity():
    """L-3: daily_news.parse_feed 拒绝含 DOCTYPE / ENTITY 声明的 XML。"""
    from neobot.plugins.daily_news import parse_feed

    xxe_payload = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE lolz [<!ENTITY lol "lol">]>'
        '<rss><channel><item><title>&lol;</title></item></channel></rss>'
    )
    assert parse_feed(xxe_payload) == []

    valid_rss = (
        '<?xml version="1.0"?>'
        '<rss><channel><item><title>Normal News</title>'
        '<link>https://example.com/1</link></item></channel></rss>'
    )
    items = parse_feed(valid_rss)
    assert len(items) == 1
    assert items[0].title == "Normal News"


def test_l3_node_bridge_validates_speed_rate():
    """L-3: node_bridge.run_mixed_estimator 拒绝非法或越界的 speed_rate。"""
    import importlib.util

    bridge_path = REPO_ROOT / "src/neobot/plugins/osu!_plugin/ts_oma/node_bridge.py"
    spec = importlib.util.spec_from_file_location("node_bridge_under_test", bridge_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    for bad in (float("nan"), float("inf"), -1.0, 0.0, 99.0, "not-a-number"):
        res = module.run_mixed_estimator("", speed_rate=bad)
        assert res.error is not None


def test_l4_config_baseline_and_mysql_tls():
    """L-4: config.example.toml 默认日志级别为 INFO，MySQL 支持 TLS，Douyin 支持 makuo_token。"""
    with open(REPO_ROOT / "config.example.toml", "rb") as f:
        data = tomllib.load(f)

    assert data["logging"]["level"] == "INFO"
    assert data["logging"]["file_level"] == "INFO"
    assert data["mysql"]["ssl"] is False
    assert data["douyin"]["makuo_token"] == ""


def test_l4_env_loader_checks_permissions(tmp_path):
    """L-4: EnvLoader.load 在 .env 权限过宽时输出告警。"""
    if os.name == "nt":
        pytest.skip("POSIX file permissions only")

    from neobot.core.utils.env_loader import EnvLoader

    env_file = tmp_path / ".env"
    env_file.write_text("TEST_KEY=1\n", encoding="utf-8")
    os.chmod(env_file, 0o644)

    loader = EnvLoader(str(env_file))
    loader.logger = MagicMock()
    loader._check_file_permissions()
    loader.logger.warning.assert_called_once()

    os.chmod(env_file, 0o600)
    loader.logger.reset_mock()
    loader._check_file_permissions()
    loader.logger.warning.assert_not_called()
    loader.logger.error.assert_not_called()


def test_l5_ci_workflows_declare_least_privilege_permissions():
    """L-5: ci.yml 与 docker.yml 顶层声明最小权限 contents: read。"""
    for wf in ("ci.yml", "docker.yml"):
        content = (REPO_ROOT / ".github/workflows" / wf).read_text(encoding="utf-8")
        assert "permissions:\n  contents: read" in content


def test_l5_bili_login_masks_by_default():
    """L-5: bili_login.py 无语法/未定义变量缺陷且默认脱敏。"""
    bili_py = REPO_ROOT / "bili_login.py"
    source = bili_py.read_text(encoding="utf-8")
    assert "await print(" not in source
    assert "--show-secrets" in source
    assert "_mask(" in source
