"""插件系统解耦（外部独立插件包 + 热插拔 + 回滚 + 完整性校验）回归测试。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from neobot.core.managers.plugin_package import (
    PluginDigestError,
    PluginDependencyError,
    PluginManifestError,
    PluginPackageConflictError,
    PluginPackageError,
    PluginStateStore,
    compute_package_digests,
    load_package,
    read_manifest,
    scan_packages,
    stage_package_source,
    verify_package_digests,
)
from neobot.core.utils.exceptions import PluginLoadError, PluginNotFoundError


REPO_ROOT = Path(__file__).resolve().parents[1]

PLUGIN_TEMPLATE = '''from pathlib import Path
from neobot.plugin_api import define_plugin, platform_command, on_startup, on_shutdown

plugin_manifest = define_plugin(name={name!r}, version={version!r}, usage="/{cmd}")

@platform_command(["qq"], "{cmd}")
async def handler(bot, event, args):
    await event.reply("ok")

@on_startup
async def start():
    Path({marker!r}).open("a", encoding="utf-8").write("start;")

@on_shutdown
async def stop():
    Path({marker!r}).open("a", encoding="utf-8").write("stop;")
'''


def _write_package(
    parent: Path,
    name: str,
    *,
    version: str = "1.0.0",
    cmd: str = "extcmd",
    marker: Path,
    manifest_extra: dict | None = None,
    code: str | None = None,
    entry: str = "plugin.py",
) -> Path:
    package_dir = parent / name
    package_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": name,
        "version": version,
        "api_version": "1",
        "entry": entry,
        "description": "测试外部插件",
        "usage": f"/{cmd}",
        "author": "tester",
        "license": "MIT",
        "trust": "high",
        "permissions": ["filesystem_write"],
    }
    if manifest_extra:
        manifest.update(manifest_extra)
    (package_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if code is None:
        code = PLUGIN_TEMPLATE.format(
            name=name, version=version, cmd=cmd, marker=str(marker)
        )
    (package_dir / entry).write_text(code, encoding="utf-8")
    return package_dir


@pytest.fixture
def manager(tmp_path):
    from neobot.core.managers.command_manager import matcher
    from neobot.core.managers.plugin_manager import plugin_manager as real
    from neobot.plugin_api.lifecycle import clear_plugin_hooks

    old_dirs = real._external_dirs_override
    old_state_file = real.state_file
    old_packages = dict(real.external_packages)
    old_loaded = set(real.loaded_plugins)
    old_meta = dict(matcher.plugins)
    old_hooks_started = real._hooks_started
    old_errors = list(real._external_errors)
    old_policies = dict(real._isolation_policies)
    old_hosts = dict(real._process_hosts)

    real.external_packages = {}
    real.state_file = tmp_path / "state.json"
    real.set_external_dirs([tmp_path / "plugins"])
    real._hooks_started = False
    real._external_errors = []
    real._isolation_policies = {}
    real._process_hosts = {}

    yield real

    for host in list(real._process_hosts.values()):
        try:
            host.terminate_sync()
        except Exception:
            pass
    for module_name in list(real.loaded_plugins - old_loaded):
        try:
            matcher.unload_plugin(module_name)
        except Exception:
            pass
        clear_plugin_hooks(module_name)
        for key in list(sys.modules):
            if key == module_name or key.startswith(module_name + "."):
                sys.modules.pop(key, None)
    real.loaded_plugins.clear()
    real.loaded_plugins.update(old_loaded)
    matcher.plugins.clear()
    matcher.plugins.update(old_meta)
    real.external_packages = old_packages
    real._external_dirs_override = old_dirs
    real.state_file = old_state_file
    real._hooks_started = old_hooks_started
    real._external_errors = old_errors
    real._isolation_policies = old_policies
    real._process_hosts = old_hosts


# ---------------------------------------------------------------------------
# manifest / 包扫描 / 摘要校验 / 安全解包
# ---------------------------------------------------------------------------

def test_manifest_validation(tmp_path):
    good = tmp_path / "good"
    good.mkdir()
    (good / "plugin.py").write_text("x = 1\n", encoding="utf-8")
    (good / "manifest.json").write_text(
        json.dumps({"name": "good_ext", "version": "1.2.3", "entry": "plugin.py"}),
        encoding="utf-8",
    )
    pkg = load_package(good)
    assert pkg.name == "good_ext"
    assert pkg.entry_path.name == "plugin.py"
    assert pkg.module_name == "neobot.plugins.good_ext"

    bad_cases = [
        {"name": "1bad", "version": "1.0.0", "entry": "plugin.py"},
        {"name": "ok", "version": "1.0", "entry": "plugin.py"},
        {"name": "ok", "version": "1.0.0", "entry": "../evil.py"},
        {"name": "ok", "version": "1.0.0", "entry": "plugin.py", "api_version": "2"},
    ]
    for index, manifest in enumerate(bad_cases):
        case_dir = tmp_path / f"bad{index}"
        case_dir.mkdir()
        (case_dir / "plugin.py").write_text("x = 1\n", encoding="utf-8")
        (case_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with pytest.raises(PluginManifestError):
            read_manifest(case_dir)


def test_scan_packages_ignores_hidden_and_reports_invalid(tmp_path):
    marker = tmp_path / "marker.txt"
    _write_package(tmp_path, "good_ext", marker=marker)
    hidden = tmp_path / ".staging-x"
    hidden.mkdir()
    (hidden / "manifest.json").write_text("{}", encoding="utf-8")
    bad = tmp_path / "bad_ext"
    bad.mkdir()
    (bad / "manifest.json").write_text('{"name": "bad ext"}', encoding="utf-8")

    packages, errors = scan_packages([tmp_path])
    assert set(packages) == {"good_ext"}
    assert any("bad_ext" in str(path) for path, _ in errors)


def test_digest_verification(tmp_path):
    marker = tmp_path / "marker.txt"
    root = tmp_path / "plugins"
    pkg_dir = _write_package(root, "digest_ext", marker=marker)
    digests = compute_package_digests(pkg_dir, "digest_ext/")
    verify_package_digests(pkg_dir, digests, "digest_ext")
    verify_package_digests(pkg_dir, compute_package_digests(pkg_dir), "digest_ext")

    tampered = dict(digests)
    key = next(iter(tampered))
    tampered[key] = "0" * 64
    with pytest.raises(PluginDigestError):
        verify_package_digests(pkg_dir, tampered, "digest_ext")

    incomplete = {k: v for k, v in digests.items() if not k.endswith("manifest.json")}
    with pytest.raises(PluginDigestError):
        verify_package_digests(pkg_dir, incomplete, "digest_ext")


def test_stage_rejects_symlink_and_zip_slip(tmp_path):
    root = tmp_path / "plugins"
    source = tmp_path / "symlink_src"
    marker = tmp_path / "m.txt"
    _write_package(source, "sym_ext", marker=marker)
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    os.symlink(secret, source / "sym_ext" / "link.txt")
    with pytest.raises(PluginPackageError):
        stage_package_source(source / "sym_ext", root)
    assert not list(root.glob(".staging-*"))

    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("manifest.json", "{}")
        zf.writestr("../escape.txt", "evil")
    with pytest.raises(PluginPackageError):
        stage_package_source(evil_zip, root)
    assert not (tmp_path / "escape.txt").exists()

    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("good_zip_ext/manifest.json", json.dumps({
            "name": "good_zip_ext", "version": "1.0.0", "entry": "plugin.py"
        }))
        zf.writestr("good_zip_ext/plugin.py", "x = 1\n")
    staged = stage_package_source(good_zip, root)
    try:
        assert (staged / "manifest.json").is_file()
        assert (staged / "plugin.py").is_file()
    finally:
        import shutil

        shutil.rmtree(staged, ignore_errors=True)


# ---------------------------------------------------------------------------
# 热插拔：安装 / 禁用 / 启用 / 卸载 / 热重载
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_install_disable_enable_uninstall_hotplug(tmp_path, manager):
    from neobot.core.managers.command_manager import matcher

    marker = tmp_path / "hooks.txt"
    source = _write_package(tmp_path / "src", "hot_ext", marker=marker)
    manager._hooks_started = True

    package = await manager.install_plugin_package(source)
    module_name = package.module_name
    assert package.root_dir == tmp_path / "plugins" / "hot_ext"
    assert module_name in manager.loaded_plugins
    assert module_name in sys.modules
    assert matcher.plugins[module_name]["version"] == "1.0.0"
    assert "extcmd" in matcher.message_handler.platform_commands["qq"]
    assert marker.read_text(encoding="utf-8") == "start;"
    assert manager.module_name_for_external_path(str(package.root_dir / "plugin.py")) == module_name

    listed = manager.list_external_plugins()
    assert listed[0]["name"] == "hot_ext" and listed[0]["loaded"] is True

    await manager.disable_plugin_package("hot_ext")
    assert module_name not in manager.loaded_plugins
    assert module_name not in sys.modules
    assert "extcmd" not in matcher.message_handler.platform_commands.get("qq", {})
    assert marker.read_text(encoding="utf-8").endswith("stop;")
    assert manager.list_external_plugins()[0]["disabled"] is True
    assert PluginStateStore(manager.state_file).is_disabled("hot_ext")

    await manager.enable_plugin_package("hot_ext")
    assert module_name in manager.loaded_plugins
    assert "extcmd" in matcher.message_handler.platform_commands["qq"]
    assert marker.read_text(encoding="utf-8").endswith("start;")
    assert not PluginStateStore(manager.state_file).is_disabled("hot_ext")

    assert await manager.uninstall_plugin_package("hot_ext") is True
    assert module_name not in manager.loaded_plugins
    assert not (tmp_path / "plugins" / "hot_ext").exists()
    assert "extcmd" not in matcher.message_handler.platform_commands.get("qq", {})
    with pytest.raises(PluginNotFoundError):
        await manager.uninstall_plugin_package("hot_ext")


@pytest.mark.asyncio
async def test_reload_external_plugin_picks_up_code_change(tmp_path, manager):
    from neobot.core.managers.command_manager import matcher

    marker = tmp_path / "hooks.txt"
    source = _write_package(tmp_path / "src", "reload_ext", marker=marker, cmd="oldcmd")
    package = await manager.install_plugin_package(source)
    plugin_file = package.root_dir / "plugin.py"
    plugin_file.write_text(
        plugin_file.read_text(encoding="utf-8").replace('"oldcmd"', '"newcmd"'),
        encoding="utf-8",
    )

    ok = await manager.reload_plugin_async(package.module_name)
    assert ok is True
    commands = matcher.message_handler.platform_commands["qq"]
    assert "newcmd" in commands and "oldcmd" not in commands


@pytest.mark.asyncio
async def test_reload_external_plugin_ignores_stale_bytecode(tmp_path, manager):
    """同一秒内改文件且长度不变（mtime/size 相同）时，重载仍须读到新代码。

    CPython 的 .pyc 有效性只看源文件 mtime（秒级）与大小；旧实现会把旧的
    字节码缓存当成有效缓存，导致热重载仍注册旧命令。
    """
    from neobot.core.managers.command_manager import matcher

    marker = tmp_path / "hooks.txt"
    source = _write_package(tmp_path / "src", "stale_ext", marker=marker, cmd="oldcmd")
    package = await manager.install_plugin_package(source)
    plugin_file = package.root_dir / "plugin.py"
    stat = plugin_file.stat()
    plugin_file.write_text(
        plugin_file.read_text(encoding="utf-8").replace('"oldcmd"', '"newcmd"'),
        encoding="utf-8",
    )
    assert plugin_file.stat().st_size == stat.st_size
    os.utime(plugin_file, (stat.st_atime, stat.st_mtime))

    ok = await manager.reload_plugin_async(package.module_name)
    assert ok is True
    commands = matcher.message_handler.platform_commands["qq"]
    assert "newcmd" in commands and "oldcmd" not in commands


# ---------------------------------------------------------------------------
# 更新成功与失败回滚
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_update_success_and_rollback_on_broken_package(tmp_path, manager):
    from neobot.core.managers.command_manager import matcher

    marker = tmp_path / "hooks.txt"
    src_root = tmp_path / "src"
    v1 = _write_package(src_root, "upd_ext", version="1.0.0", marker=marker, cmd="updcmd")
    manager._hooks_started = True
    package = await manager.install_plugin_package(v1)
    module_name = package.module_name
    assert matcher.plugins[module_name]["version"] == "1.0.0"

    v2 = _write_package(
        src_root / "v2",
        "upd_ext",
        version="2.0.0",
        marker=marker,
        cmd="updcmd2",
        code="raise RuntimeError('v2 broken')\n",
    )
    with pytest.raises(Exception):
        await manager.update_plugin_package("upd_ext", v2)
    # 回滚：旧版本仍加载且可用
    assert module_name in manager.loaded_plugins
    assert matcher.plugins[module_name]["version"] == "1.0.0"
    assert "updcmd" in matcher.message_handler.platform_commands["qq"]
    assert "v2 broken" not in (tmp_path / "plugins" / "upd_ext" / "plugin.py").read_text(encoding="utf-8")
    assert not list((tmp_path / "plugins").glob(".backup-*"))
    assert not list((tmp_path / "plugins").glob(".staging-*"))

    v3 = _write_package(
        src_root / "v3",
        "upd_ext",
        version="2.0.0",
        marker=marker,
        cmd="updcmd2",
    )
    updated = await manager.update_plugin_package("upd_ext", v3)
    assert updated.manifest.version == "2.0.0"
    assert matcher.plugins[module_name]["version"] == "2.0.0"
    assert "updcmd2" in matcher.message_handler.platform_commands["qq"]
    assert "updcmd" not in matcher.message_handler.platform_commands["qq"]


# ---------------------------------------------------------------------------
# 依赖、契约边界与冲突校验
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_dependencies_and_contract_and_conflicts(tmp_path, manager, monkeypatch):
    marker = tmp_path / "hooks.txt"
    missing_dep = _write_package(
        tmp_path / "src",
        "dep_missing_ext",
        marker=marker,
        manifest_extra={"dependencies": ["no_such_plugin"]},
    )
    with pytest.raises(PluginDependencyError):
        await manager.install_plugin_package(missing_dep)

    missing_py = _write_package(
        tmp_path / "src",
        "pydep_missing_ext",
        marker=marker,
        manifest_extra={"python_dependencies": ["definitely-not-a-real-dist-xyz"]},
    )
    with pytest.raises(PluginDependencyError):
        await manager.install_plugin_package(missing_py)

    violating = _write_package(
        tmp_path / "src",
        "bad_boundary_ext",
        marker=marker,
        code="import neobot.core.bot\n",
    )
    with pytest.raises(PluginLoadError):
        await manager.install_plugin_package(violating)
    assert not (tmp_path / "plugins" / "bad_boundary_ext").exists()
    assert "neobot.plugins.bad_boundary_ext" not in manager.loaded_plugins

    builtin_clash = _write_package(tmp_path / "src", "echo", marker=marker)
    with pytest.raises(PluginPackageConflictError):
        await manager.install_plugin_package(builtin_clash)

    good = _write_package(tmp_path / "src", "conflict_ext", marker=marker)
    await manager.install_plugin_package(good)
    with pytest.raises(PluginPackageConflictError):
        await manager.install_plugin_package(good)
    await manager.uninstall_plugin_package("conflict_ext")


@pytest.mark.asyncio
async def test_package_relative_import_and_recursive_boundary_check(tmp_path, manager):
    from neobot.core.managers.command_manager import matcher

    root = tmp_path / "src" / "pkg_ext"
    root.mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps({
            "name": "pkg_ext",
            "version": "1.0.0",
            "entry": "plugin.py",
            "usage": "/pkgcmd",
        }),
        encoding="utf-8",
    )
    (root / "helper.py").write_text("VALUE = 'ok'\n", encoding="utf-8")
    (root / "plugin.py").write_text(
        "from neobot.plugin_api import define_plugin, platform_command\n"
        "from .helper import VALUE\n"
        "plugin_manifest = define_plugin(name='pkg_ext', version='1.0.0', usage='/pkgcmd')\n"
        "@platform_command(['qq'], 'pkgcmd')\n"
        "async def h(bot, event, args):\n"
        "    await event.reply(VALUE)\n",
        encoding="utf-8",
    )
    package = await manager.install_plugin_package(root)
    assert package.module_name in manager.loaded_plugins
    assert "pkgcmd" in matcher.message_handler.platform_commands["qq"]
    await manager.uninstall_plugin_package("pkg_ext")

    # 子模块里的内部 import 也必须被契约边界检查拦截
    bad_root = tmp_path / "src" / "pkg_bad_ext"
    bad_root.mkdir(parents=True)
    (bad_root / "manifest.json").write_text(
        json.dumps({"name": "pkg_bad_ext", "version": "1.0.0", "entry": "plugin.py"}),
        encoding="utf-8",
    )
    (bad_root / "plugin.py").write_text("x = 1\n", encoding="utf-8")
    (bad_root / "helper.py").write_text("import neobot.adapters.router\n", encoding="utf-8")
    with pytest.raises(PluginLoadError):
        await manager.install_plugin_package(bad_root)
    assert not (tmp_path / "plugins" / "pkg_bad_ext").exists()


@pytest.mark.asyncio
async def test_scan_load_order_by_dependencies(tmp_path, manager):
    marker = tmp_path / "hooks.txt"
    root = tmp_path / "plugins"
    _write_package(root, "ext_base_xyz", marker=marker)
    _write_package(
        root,
        "ext_child_xyz",
        marker=marker,
        manifest_extra={"dependencies": ["ext_base_xyz"]},
    )
    manager._load_external_packages()
    assert "neobot.plugins.ext_base_xyz" in manager.loaded_plugins
    assert "neobot.plugins.ext_child_xyz" in manager.loaded_plugins


@pytest.mark.asyncio
async def test_sync_external_plugins_loads_new_and_unloads_removed(tmp_path, manager):
    from neobot.core.managers.command_manager import matcher

    marker = tmp_path / "hooks.txt"
    root = tmp_path / "plugins"
    _write_package(root, "sync_ext", marker=marker)
    await manager.sync_external_plugins()
    module_name = "neobot.plugins.sync_ext"
    assert module_name in manager.loaded_plugins
    assert "extcmd" in matcher.message_handler.platform_commands["qq"]

    import shutil

    shutil.rmtree(root / "sync_ext")
    await manager.sync_external_plugins()
    assert module_name not in manager.loaded_plugins
    assert "extcmd" not in matcher.message_handler.platform_commands.get("qq", {})


@pytest.mark.asyncio
async def test_disabled_plugin_skipped_on_startup_scan(tmp_path, manager):
    marker = tmp_path / "hooks.txt"
    root = tmp_path / "plugins"
    _write_package(root, "skip_ext", marker=marker)
    PluginStateStore(manager.state_file).set_disabled("skip_ext", True)
    manager._load_external_packages()
    assert "neobot.plugins.skip_ext" not in manager.loaded_plugins
    item = next(x for x in manager.list_external_plugins() if x["name"] == "skip_ext")
    assert item["disabled"] is True and item["loaded"] is False


# ---------------------------------------------------------------------------
# CLI 冒烟测试
# ---------------------------------------------------------------------------

def test_config_example_and_defaults_include_plugins_section():
    import tomllib

    from neobot.core.config_models import PluginsModel

    default = PluginsModel()
    assert default.dirs == ["plugins"]
    raw = tomllib.loads((REPO_ROOT / "config.example.toml").read_text(encoding="utf-8"))
    assert raw["plugins"]["dirs"] == ["plugins"]
    assert raw["plugins"]["state_file"] == ""


def test_cli_install_list_disable(tmp_path):
    marker = tmp_path / "hooks.txt"
    src = _write_package(tmp_path / "src", "cli_ext", marker=marker)
    ext_root = tmp_path / "plugins"
    state_file = tmp_path / "state.json"
    script = REPO_ROOT / "scripts" / "plugin_manager.py"
    base = [sys.executable, str(script), "--dir", str(ext_root), "--state-file", str(state_file)]

    install = subprocess.run(
        base + ["install", str(src)], cwd=str(REPO_ROOT), capture_output=True, text=True
    )
    assert install.returncode == 0, install.stderr
    assert (ext_root / "cli_ext" / "manifest.json").is_file()

    listed = subprocess.run(base + ["list"], cwd=str(REPO_ROOT), capture_output=True, text=True)
    assert listed.returncode == 0 and "cli_ext" in listed.stdout

    disable = subprocess.run(base + ["disable", "cli_ext"], cwd=str(REPO_ROOT), capture_output=True, text=True)
    assert disable.returncode == 0
    assert PluginStateStore(state_file).is_disabled("cli_ext")

    uninstall = subprocess.run(base + ["uninstall", "cli_ext"], cwd=str(REPO_ROOT), capture_output=True, text=True)
    assert uninstall.returncode == 0
    assert not (ext_root / "cli_ext").exists()
