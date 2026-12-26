"""代码分层与可维护性约束测试（ROADMAP 三之 3.1）。

守护以下架构约定，防止重构退化：
1. core 不得依赖 adapters / plugins；
2. adapters 可依赖 core，但不得依赖 plugins（另见 test_core_plugin_boundary.py）；
3. plugin_support 公共库保持轻量，不得反向依赖 core / adapters / plugins；
4. 过大的单文件插件应拆分为包结构（当前主要解析插件均为包）；
5. 插件公共库 ffmpeg 能力缓存与共享信号量行为正确。
"""
from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "neobot"
PLUGINS_DIR = SRC / "plugins"


def _iter_py_files(directory: Path):
    for path in sorted(directory.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield path


def _iter_absolute_imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.module


def test_core_does_not_depend_on_adapters_or_plugins():
    offenders = []
    for path in _iter_py_files(SRC / "core"):
        for module in _iter_absolute_imports(path):
            if module == "neobot.adapters" or module.startswith("neobot.adapters."):
                offenders.append(f"{path.relative_to(ROOT)} -> {module}")
            if module == "neobot.plugins" or module.startswith("neobot.plugins."):
                offenders.append(f"{path.relative_to(ROOT)} -> {module}")
    assert offenders == []


def test_adapters_do_not_depend_on_plugins():
    offenders = []
    for path in _iter_py_files(SRC / "adapters"):
        for module in _iter_absolute_imports(path):
            if module == "neobot.plugins" or module.startswith("neobot.plugins."):
                offenders.append(f"{path.relative_to(ROOT)} -> {module}")
    assert offenders == []


def test_plugin_support_is_framework_agnostic():
    offenders = []
    for path in _iter_py_files(SRC / "plugin_support"):
        for module in _iter_absolute_imports(path):
            if module.startswith(("neobot.core", "neobot.adapters", "neobot.plugins")):
                offenders.append(f"{path.relative_to(ROOT)} -> {module}")
    assert offenders == []


def test_large_plugins_are_split_into_packages():
    for name in (
        "web_parser",
        "discord_cross",
        "twitter_parser",
        "daily_news",
        "ehentai_parser",
    ):
        package = PLUGINS_DIR / name
        assert package.is_dir(), f"{name} 应为包结构"
        assert (package / "__init__.py").is_file(), f"{name} 缺少 __init__.py"
        assert not (PLUGINS_DIR / f"{name}.py").exists(), f"{name} 仍存在同名单文件"

    # 单文件插件行数上限（约 600 行）；超过应拆分为包，避免再次出现巨型单文件
    oversized = []
    for path in sorted(PLUGINS_DIR.glob("*.py")):
        if path.name == "__init__.py":
            continue
        lines = path.read_text(encoding="utf-8").count("\n") + 1
        if lines > 600:
            oversized.append(f"{path.name}:{lines}")
    assert oversized == [], f"以下单文件插件过大，应拆分为包结构: {oversized}"


def test_split_plugin_packages_preserve_public_facade():
    twitter = importlib.import_module("neobot.plugins.twitter_parser")
    assert twitter.__file__.endswith("__init__.py")
    for name in (
        "plugin_manifest",
        "STATUS_URL_RE",
        "TCO_URL_RE",
        "_fmt_num",
        "_build_tweet_card",
        "_build_watermark_filter",
        "_watermark_video",
        "resolve_short_url",
        "process_tweet",
        "handle_twitter_links",
    ):
        assert hasattr(twitter, name), f"twitter_parser 缺少兼容导出 {name}"
    assert importlib.import_module("neobot.plugins.twitter_parser.watermark").run_ffmpeg

    daily_news = importlib.import_module("neobot.plugins.daily_news")
    assert daily_news.__file__.endswith("__init__.py")
    for name in (
        "plugin_manifest",
        "DEFAULT_SOURCES",
        "load_settings",
        "parse_feed",
        "fetch_text",
        "assemble_digest",
        "scheduled_push",
        "manual_push",
        "deliver",
        "in_send_window",
        "reset_runtime_state",
        "logger",
    ):
        assert hasattr(daily_news, name), f"daily_news 缺少兼容导出 {name}"

    ehentai = importlib.import_module("neobot.plugins.ehentai_parser")
    assert ehentai.__file__.endswith("__init__.py")
    for name in (
        "plugin_manifest",
        "extract_comic_id",
        "fetch_comic_info",
        "generate_pdf",
        "upload_pdf",
        "process_eh",
        "handle_eh_links",
    ):
        assert hasattr(ehentai, name), f"ehentai_parser 缺少兼容导出 {name}"


def test_plugin_support_ffmpeg_caches_probe_and_shares_semaphore(monkeypatch):
    from neobot.plugin_support import ffmpeg as support

    support.reset_ffmpeg_cache()
    calls = []

    def fake_run(cmd, timeout):
        calls.append(tuple(cmd))
        return object()

    monkeypatch.setattr(support, "_run_probe", fake_run)
    try:
        assert support.is_ffmpeg_available() is True
        assert support.is_ffmpeg_available() is True
        assert len(calls) == 1
        sem1 = support.get_media_semaphore()
        sem2 = support.get_media_semaphore()
        assert sem1 is sem2
    finally:
        support.reset_ffmpeg_cache()


@pytest.mark.asyncio
async def test_plugin_support_run_ffmpeg_uses_thread_and_timeout(monkeypatch):
    import asyncio
    import subprocess
    import threading

    from neobot.plugin_support import ffmpeg as support

    main_tid = threading.get_ident()
    seen = {}

    def fake_subprocess_run(cmd, capture_output, text, timeout):
        seen["cmd"] = cmd
        seen["tid"] = threading.get_ident()
        seen["timeout"] = timeout
        return subprocess.CompletedProcess(cmd, 0, "out", "err")

    monkeypatch.setattr(support.subprocess, "run", fake_subprocess_run)
    support.reset_ffmpeg_cache()
    result = await support.run_ffmpeg(["ffmpeg", "-version"], timeout=12)
    assert result.returncode == 0
    assert seen["cmd"] == ["ffmpeg", "-version"]
    assert seen["timeout"] == 12
    assert seen["tid"] != main_tid
    await asyncio.sleep(0)
