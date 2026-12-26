"""模板插件的最小测试：可直接运行 `pytest examples/plugin_template/tests`。"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _find_repo_root(start: Path) -> Path | None:
    raw_candidates = [os.environ.get("NEOBOT_ROOT"), str(start), *(str(p) for p in start.parents)]
    for raw in raw_candidates:
        if not raw:
            continue
        candidate = Path(raw)
        if (candidate / "src" / "neobot" / "plugin_api").is_dir():
            return candidate
    return None


REPO_ROOT = _find_repo_root(PLUGIN_DIR)
if REPO_ROOT is not None:
    SRC_DIR = str(REPO_ROOT / "src")
    if SRC_DIR not in sys.path:
        sys.path.insert(0, SRC_DIR)

from neobot.plugin_api._checker import scan_plugin_directory  # noqa: E402


class _FakeEvent:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply(self, message) -> None:
        self.replies.append(str(message))


def _load_manifest() -> dict:
    return json.loads((PLUGIN_DIR / "manifest.json").read_text(encoding="utf-8"))


def _load_plugin(manifest: dict):
    entry = PLUGIN_DIR / manifest["entry"]
    spec = importlib.util.spec_from_file_location(
        f"neobot_plugin_test_{manifest['name']}", entry
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_manifest_and_contract():
    manifest = _load_manifest()
    assert manifest["api_version"] == "1"
    assert scan_plugin_directory(str(PLUGIN_DIR)) == []
    module = _load_plugin(manifest)
    assert module.plugin_manifest.name == manifest["name"]
    assert module.plugin_manifest.version == manifest["version"]


def test_command_handler_replies():
    module = _load_plugin(_load_manifest())
    event = _FakeEvent()
    asyncio.run(module.handle_command(event, []))
    assert event.replies == ["你好！"]
