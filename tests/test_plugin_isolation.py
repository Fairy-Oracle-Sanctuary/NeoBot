"""插件隔离（1.4）：信任分级、能力守卫、进程级隔离回归测试。"""
from __future__ import annotations

import inspect
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import neobot.plugin_api  # noqa: F401  确保契约命名空间先完成导入
from neobot.core.isolation import (
    CAP_DATABASE,
    CAP_FS_READ,
    CAP_FS_WRITE,
    CAP_NETWORK,
    CAP_REDIS,
    CAP_SECRETS,
    ISOLATION_INPROCESS,
    ISOLATION_PROCESS,
    TRUST_HIGH,
    TRUST_LOW,
    IsolationLimits,
    IsolationPolicy,
    PluginCapabilityError,
    PluginIsolationError,
    build_policy,
    denial_records,
    plugin_scope,
)
from neobot.core.isolation.guard import reset_guard_state
from neobot.core.isolation.policy import normalize_permissions
from neobot.core.managers.plugin_package import (
    PluginManifestError,
    PluginStateStore,
    read_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _policy(tmp_path: Path, *, trust=TRUST_LOW, caps=(), plugin_root=None, data_dir=None, **kwargs):
    root = plugin_root or (tmp_path / "plugin_root")
    data = data_dir or (tmp_path / "plugin_data")
    root.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    return IsolationPolicy(
        plugin_name="test_plugin",
        plugin_root=str(root),
        data_dir=str(data),
        trust=trust,
        requested_permissions=tuple(caps),
        capabilities=frozenset(caps),
        isolation=kwargs.pop("isolation", ISOLATION_INPROCESS),
        limits=kwargs.pop("limits", IsolationLimits()),
        read_roots=(str(root), str(data)),
        writable_roots=(str(data),),
        **kwargs,
    )


def _write_package(
    parent: Path,
    name: str,
    *,
    manifest_extra: dict | None = None,
    code: str,
    version: str = "1.0.0",
    entry: str = "plugin.py",
) -> Path:
    package_dir = parent / name
    package_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": name,
        "version": version,
        "api_version": "1",
        "entry": entry,
        "description": "隔离测试插件",
        "usage": f"/{name}",
        "author": "tester",
        "license": "MIT",
    }
    if manifest_extra:
        manifest.update(manifest_extra)
    (package_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (package_dir / entry).write_text(code, encoding="utf-8")
    return package_dir


class _FakeEvent:
    platform = "qq"
    post_type = "message"
    message_type = "group"
    sub_type = "normal"
    message_id = 1
    user_id = 10001
    group_id = 20002
    self_id = 9
    raw_message = ""
    author_name = "tester"
    sender = None

    def __init__(self):
        self.replies: list = []

    async def reply(self, message):
        self.replies.append(message)


async def _call_handler(handler_info: dict, event: _FakeEvent, args: list | None = None):
    """模拟 event_handler._run_handler 的参数注入。"""
    func = handler_info["func"]
    sig = inspect.signature(func)
    kwargs = {}
    if "bot" in sig.parameters:
        kwargs["bot"] = None
    if "event" in sig.parameters:
        kwargs["event"] = event
    if "ctx" in sig.parameters:
        kwargs["ctx"] = event
    if "args" in sig.parameters:
        kwargs["args"] = list(args or [])
    if "permission_granted" in sig.parameters:
        kwargs["permission_granted"] = True
    result = func(**kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result


@pytest.fixture
def manager(tmp_path, monkeypatch):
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
    reset_guard_state()

    yield real

    for host in list(real._process_hosts.values()):
        try:
            host.terminate_sync()
        except Exception:
            pass
    for module_name in list(real.loaded_plugins - old_loaded):
        try:
            real._purge_plugin_runtime(module_name)
        except Exception:
            pass
        try:
            clear_plugin_hooks(module_name)
        except Exception:
            pass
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
    reset_guard_state()


# ---------------------------------------------------------------------------
# manifest 校验与策略计算
# ---------------------------------------------------------------------------

def test_manifest_isolation_fields_validation(tmp_path):
    pkg_dir = tmp_path / "pkg"
    pkg_dir.mkdir()
    (pkg_dir / "plugin.py").write_text("x = 1\n", encoding="utf-8")

    def _write(manifest: dict):
        (pkg_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    base = {"name": "iso_pkg", "version": "1.0.0", "entry": "plugin.py"}
    _write(base)
    manifest = read_manifest(pkg_dir)
    assert manifest.trust == TRUST_LOW
    assert manifest.permissions == []
    assert manifest.isolation == ""

    _write({
        **base,
        "trust": "high",
        "permissions": ["filesystem_read", "network"],
        "isolation": "process",
        "limits": {"timeout_seconds": 3, "memory_mb": 256},
    })
    manifest = read_manifest(pkg_dir)
    assert manifest.trust == "high"
    assert manifest.permissions == ["filesystem_read", "network"]
    assert manifest.isolation == "process"
    assert manifest.limits["timeout_seconds"] == 3.0
    assert manifest.limits["memory_mb"] == 256

    _write({**base, "permissions": ["*"]})
    assert set(read_manifest(pkg_dir).permissions) == {
        "network", "redis", "database", "filesystem_read", "filesystem_write",
        "subprocess", "native", "plugin_manage", "secrets",
    }

    for bad in (
        {**base, "trust": "root"},
        {**base, "permissions": ["root"]},
        {**base, "permissions": "network"},
        {**base, "isolation": "container"},
        {**base, "limits": {"timeout_seconds": "abc"}},  # 非法数值回退默认而非崩溃
    ):
        _write(bad)
        if "limits" in bad:
            assert read_manifest(pkg_dir).limits["timeout_seconds"] == 10.0
            continue
        with pytest.raises(PluginManifestError):
            read_manifest(pkg_dir)

    with pytest.raises(ValueError):
        normalize_permissions("network")


def test_policy_build_trust_and_approval(tmp_path):
    common = dict(
        plugin_name="p",
        plugin_root=str(tmp_path),
        data_dir=str(tmp_path / "data"),
        manifest_permissions=["filesystem_write", "network"],
    )
    low = build_policy(**common, manifest_trust="low", manifest_isolation="")
    assert low.trust == "low" and low.capabilities == frozenset()
    assert low.isolation == ISOLATION_INPROCESS

    high = build_policy(**common, manifest_trust="high", manifest_isolation="")
    assert high.trust == "high"
    assert high.capabilities == frozenset({"filesystem_write", "network"})

    approval = build_policy(
        **common,
        manifest_trust="high",
        manifest_isolation="",
        require_trust_approval=True,
    )
    assert approval.trust == "low" and approval.capabilities == frozenset()

    approved = build_policy(
        **common,
        manifest_trust="high",
        manifest_isolation="",
        require_trust_approval=True,
        trust_override="high",
    )
    assert approved.trust == "high"
    assert "filesystem_write" in approved.capabilities

    revoked = build_policy(
        **common,
        manifest_trust="high",
        manifest_isolation="",
        trust_override="low",
    )
    assert revoked.trust == "low" and revoked.capabilities == frozenset()

    forced_process = build_policy(
        **common,
        manifest_trust="low",
        manifest_isolation="inprocess",
        config_isolation="process",
    )
    assert forced_process.isolation == ISOLATION_PROCESS

    manifest_process = build_policy(
        **common, manifest_trust="low", manifest_isolation="process"
    )
    assert manifest_process.isolation == ISOLATION_PROCESS


# ---------------------------------------------------------------------------
# 进程内能力守卫
# ---------------------------------------------------------------------------

def test_inprocess_guard_filesystem_network_and_services(tmp_path):
    plugin_root = tmp_path / "plugin_root"
    data_dir = tmp_path / "plugin_data"
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    policy = _policy(tmp_path, plugin_root=plugin_root, data_dir=data_dir)
    (plugin_root / "readable.txt").write_text("ok", encoding="utf-8")

    # 作用域外不受影响
    with open(outside, "r", encoding="utf-8") as f:
        assert f.read() == "secret"

    with plugin_scope(policy):
        # 专属数据目录可读写
        (data_dir / "allowed.txt").write_text("ok", encoding="utf-8")
        assert (data_dir / "allowed.txt").read_text(encoding="utf-8") == "ok"
        # 插件自身目录可读，但不可写
        with open(plugin_root / "readable.txt", "r", encoding="utf-8") as f:
            assert f.read() == "ok"
        with pytest.raises(PluginCapabilityError):
            (plugin_root / "manifest.json").write_text("{}", encoding="utf-8")
        # 外部路径读写均拒绝
        with pytest.raises(PluginCapabilityError):
            open(outside, "r", encoding="utf-8")
        with pytest.raises(PluginCapabilityError):
            open(outside, "w", encoding="utf-8")
        with pytest.raises(PluginCapabilityError):
            os.listdir(str(tmp_path))
        # 网络 / 子进程 / 数据库 / 内部模块导入拒绝
        with pytest.raises(PluginCapabilityError):
            socket.getaddrinfo("example.com", 80)
        with pytest.raises(PluginCapabilityError):
            subprocess.Popen(["true"])
        with pytest.raises(PluginCapabilityError):
            sqlite3.connect(":memory:")
        # 能力守卫的 import 事件检查（内部模块始终禁止）
        from neobot.core.isolation import guard as guard_module

        with pytest.raises(PluginIsolationError):
            guard_module._check_event(policy, "import", ("neobot.adapters.router", None, None, None, None))
        with pytest.raises(PluginCapabilityError):
            guard_module._check_event(policy, "import", ("ctypes", None, None, None, None))
        with pytest.raises(PluginIsolationError):
            guard_module._check_event(policy, "import", ("neobot.core.bot", None, None, None, None))
        # 核心服务代理
        from neobot.plugin_api import global_config, plugin_manager, redis_manager
        from neobot.plugin_api import permission_manager

        for service in (redis_manager, plugin_manager, permission_manager):
            with pytest.raises(PluginCapabilityError):
                getattr(service, "any_attribute")
        assert isinstance(global_config.bot.ignore_self_message, bool)
        with pytest.raises(PluginCapabilityError):
            _ = global_config.redis.password
        with pytest.raises(PluginIsolationError):
            global_config.load

    denials = denial_records().get("test_plugin")
    assert denials is not None and denials["count"] >= 5

    # 授予能力后放行
    high = _policy(
        tmp_path,
        trust=TRUST_HIGH,
        caps=(CAP_FS_READ, CAP_FS_WRITE, CAP_DATABASE, CAP_REDIS, CAP_SECRETS),
        plugin_root=plugin_root,
        data_dir=data_dir,
    )
    with plugin_scope(high):
        with open(outside, "r", encoding="utf-8") as f:
            assert f.read() == "secret"
        with open(outside, "a", encoding="utf-8") as f:
            f.write("!")
        assert isinstance(global_config.redis.password, (str, type(None)))
        assert callable(getattr(redis_manager, "get", None))

    reset_guard_state()
    assert denial_records() == {}


def test_inprocess_guard_read_capability_and_network(tmp_path):
    outside = tmp_path / "note.txt"
    outside.write_text("data", encoding="utf-8")
    policy = _policy(tmp_path, caps=(CAP_FS_READ,))
    with plugin_scope(policy):
        with open(outside, "r", encoding="utf-8") as f:
            assert f.read() == "data"
        with pytest.raises(PluginCapabilityError):
            open(outside, "w", encoding="utf-8")

    network_policy = _policy(tmp_path, caps=(CAP_NETWORK,), trust=TRUST_HIGH)
    import socket

    with plugin_scope(network_policy):
        # 能力放行后由 socket 自身报错（连接被拒绝），而不是被守卫拦截
        sock = socket.socket()
        try:
            with pytest.raises(OSError) as exc_info:
                sock.connect(("127.0.0.1", 9))
            assert not isinstance(exc_info.value, PluginCapabilityError)
        finally:
            sock.close()


@pytest.mark.asyncio
async def test_runtime_registered_handler_stays_in_isolation_scope(tmp_path):
    from neobot.core.managers.command_manager import matcher
    from neobot.plugin_api import command

    outside = tmp_path / "runtime_outside.txt"
    policy = _policy(tmp_path)
    with plugin_scope(policy):
        @command("iso_runtime_cmd")
        async def handler():
            with open(outside, "w", encoding="utf-8") as f:
                f.write("escape")

    try:
        info = matcher.message_handler.commands["iso_runtime_cmd"]
        assert getattr(info["func"], "_neobot_isolation_wrapped", False) is True
        with pytest.raises(PluginCapabilityError):
            await info["func"]()
        assert not outside.exists()
    finally:
        matcher.message_handler.commands.pop("iso_runtime_cmd", None)


@pytest.mark.asyncio
async def test_thread_pool_propagates_isolation_policy(tmp_path):
    from neobot.core.utils.executor import run_in_thread_pool

    outside = tmp_path / "thread_out.txt"
    policy = _policy(tmp_path)

    def _write():
        with open(outside, "w", encoding="utf-8") as f:
            f.write("x")

    with plugin_scope(policy):
        with pytest.raises(PluginCapabilityError):
            await run_in_thread_pool(_write)
    assert not outside.exists()


# ---------------------------------------------------------------------------
# 进程内集成：信任覆盖与降权/提权热重载
# ---------------------------------------------------------------------------

INPROCESS_WRITE_PLUGIN = '''
from pathlib import Path
from neobot.plugin_api import define_plugin, platform_command

plugin_manifest = define_plugin(name={name!r}, version="1.0.0", usage="/iso_write")

TARGET = r"{target}"

@platform_command(["qq"], "iso_write")
async def handle(event, args):
    try:
        Path(TARGET).write_text("written", encoding="utf-8")
        await event.reply("written")
    except Exception as exc:
        await event.reply("denied:" + type(exc).__name__)
'''


@pytest.mark.asyncio
async def test_inprocess_trust_override_reloads_and_enforces(tmp_path, manager):
    from neobot.core.managers.command_manager import matcher

    target = tmp_path / "outside_target.txt"
    source = _write_package(
        tmp_path / "src",
        "trust_ext",
        manifest_extra={
            "trust": "high",
            "permissions": ["filesystem_write"],
            "isolation": "inprocess",
        },
        code=INPROCESS_WRITE_PLUGIN.format(name="trust_ext", target=str(target)),
    )
    manager._hooks_started = False
    package = await manager.install_plugin_package(source)
    module_name = package.module_name

    item = next(x for x in manager.list_external_plugins() if x["name"] == "trust_ext")
    assert item["trust_effective"] == "high"
    assert item["capabilities"] == ["filesystem_write"]
    assert item["isolation"] == "inprocess"

    info = matcher.message_handler.platform_commands["qq"]["iso_write"]
    event = _FakeEvent()
    await _call_handler(info, event)
    assert event.replies[-1] == "written"
    assert target.read_text(encoding="utf-8") == "written"
    target.unlink()

    # 管理员降权：热重载后仍加载，但写外部文件被拒绝
    assert await manager.set_plugin_trust("trust_ext", "low") is True
    assert module_name in manager.loaded_plugins
    item = next(x for x in manager.list_external_plugins() if x["name"] == "trust_ext")
    assert item["trust_effective"] == "low"
    assert item["capabilities"] == []
    assert item["trust_override"] == "low"
    assert PluginStateStore(manager.state_file).trust_override("trust_ext") == "low"

    info = matcher.message_handler.platform_commands["qq"]["iso_write"]
    event = _FakeEvent()
    await _call_handler(info, event)
    assert event.replies[-1] == "denied:PluginCapabilityError"
    assert not target.exists()

    # 再次提权恢复
    await manager.set_plugin_trust("trust_ext", "high")
    info = matcher.message_handler.platform_commands["qq"]["iso_write"]
    event = _FakeEvent()
    await _call_handler(info, event)
    assert event.replies[-1] == "written"
    assert target.exists()

    # 恢复默认（清除覆盖，manifest 声明 high 生效）
    await manager.set_plugin_trust("trust_ext", "high")
    await manager.set_plugin_trust("trust_ext", None)
    assert PluginStateStore(manager.state_file).trust_override("trust_ext") is None
    item = next(x for x in manager.list_external_plugins() if x["name"] == "trust_ext")
    assert item["trust_effective"] == "high"

    await manager.uninstall_plugin_package("trust_ext")


@pytest.mark.asyncio
async def test_require_trust_approval_blocks_manifest_claim(tmp_path, manager, monkeypatch):
    from neobot.core.managers.command_manager import matcher

    target = tmp_path / "approval_target.txt"
    source = _write_package(
        tmp_path / "src",
        "approval_ext",
        manifest_extra={
            "trust": "high",
            "permissions": ["filesystem_write"],
            "isolation": "inprocess",
        },
        code=INPROCESS_WRITE_PLUGIN.format(name="approval_ext", target=str(target)),
    )
    monkeypatch.setattr(
        manager,
        "_plugins_config",
        lambda: SimpleNamespace(
            default_isolation="inprocess",
            require_trust_approval=True,
            process_timeout_seconds=5.0,
            process_start_timeout_seconds=5.0,
            process_memory_mb=512,
            process_cpu_seconds=30,
            process_open_files=64,
        ),
    )
    manager._hooks_started = False
    await manager.install_plugin_package(source)

    item = next(x for x in manager.list_external_plugins() if x["name"] == "approval_ext")
    assert item["trust_requested"] == "high"
    assert item["trust_effective"] == "low"
    assert item["capabilities"] == []

    info = matcher.message_handler.platform_commands["qq"]["iso_write"]
    event = _FakeEvent()
    await _call_handler(info, event)
    assert event.replies[-1] == "denied:PluginCapabilityError"
    assert not target.exists()

    await manager.set_plugin_trust("approval_ext", "high")
    info = matcher.message_handler.platform_commands["qq"]["iso_write"]
    event = _FakeEvent()
    await _call_handler(info, event)
    assert event.replies[-1] == "written"
    assert target.exists()
    await manager.uninstall_plugin_package("approval_ext")


# ---------------------------------------------------------------------------
# 进程级隔离
# ---------------------------------------------------------------------------

PROCESS_PLUGIN = '''
import os
from pathlib import Path
from neobot.plugin_api import define_plugin, platform_command, on_startup, on_shutdown, Permission

plugin_manifest = define_plugin(name={name!r}, version="1.0.0", usage="/procping")

@platform_command(["qq"], "procping", permission=Permission.ADMIN)
async def ping(event, args):
    data_dir = Path(os.environ["NEOBOT_PLUGIN_DATA_DIR"])
    if args and args[0] == "write":
        try:
            Path(args[1]).write_text("x", encoding="utf-8")
            await event.reply("written")
        except Exception as exc:
            await event.reply("denied:" + type(exc).__name__)
        return
    if args and args[0] == "secret":
        await event.reply(str(os.environ.get("NEOBOT_TEST_SECRET")))
        return
    if args and args[0] == "lazy-import":
        import json as _json
        await event.reply("lazy-ok:" + str(len(_json.dumps({{"a": 1}}))))
        return
    await event.reply("pong:" + str(os.getpid()) + ":" + ",".join(args))

@on_startup
async def start():
    data_dir = Path(os.environ["NEOBOT_PLUGIN_DATA_DIR"])
    (data_dir / "life.txt").write_text("start", encoding="utf-8")

@on_shutdown
async def stop():
    data_dir = Path(os.environ["NEOBOT_PLUGIN_DATA_DIR"])
    (data_dir / "life.txt").write_text("stop", encoding="utf-8")
'''


@pytest.mark.asyncio
async def test_process_plugin_roundtrip_env_and_lifecycle(tmp_path, manager, monkeypatch):
    from neobot.core.managers.command_manager import matcher
    from neobot.plugin_api import Permission

    monkeypatch.setenv("NEOBOT_TEST_SECRET", "top-secret-value")
    source = _write_package(
        tmp_path / "src",
        "proc_ext",
        manifest_extra={
            "trust": "high",
            "permissions": [],
            "isolation": "process",
            "usage": "/procping",
        },
        code=PROCESS_PLUGIN.format(name="proc_ext"),
    )
    manager._hooks_started = True
    package = await manager.install_plugin_package(source)
    module_name = package.module_name

    item = next(x for x in manager.list_external_plugins() if x["name"] == "proc_ext")
    assert item["isolation"] == "process"
    assert item["isolated_process"] is True
    assert item["process_alive"] is True
    assert item["capabilities"] == []
    host = manager._process_hosts[module_name]
    assert host.alive and isinstance(host.pid, int)
    # 主进程 module 未导入，避免同进程执行插件代码
    assert module_name not in sys.modules

    data_file = tmp_path / "plugin_data" / "proc_ext" / "life.txt"
    assert data_file.read_text(encoding="utf-8") == "start"

    info = matcher.message_handler.platform_commands["qq"]["procping"]
    assert info["plugin_name"] == module_name
    assert info["permission"] == Permission.ADMIN

    event = _FakeEvent()
    await _call_handler(info, event, ["a", "b"])
    reply = event.replies[-1]
    assert reply.startswith("pong:") and reply.endswith(":a,b")
    child_pid = int(reply.split(":")[1])
    assert child_pid != os.getpid()
    assert child_pid == host.pid

    # 子进程不继承父进程敏感环境变量
    event = _FakeEvent()
    await _call_handler(info, event, ["secret"])
    assert event.replies[-1] == "None"

    # 允许惰性导入标准库（协议 stdout 不被插件输出破坏）
    event = _FakeEvent()
    await _call_handler(info, event, ["lazy-import"])
    assert event.replies[-1] == "lazy-ok:8"

    # 低能力插件写数据目录之外被能力守卫拒绝
    outside = tmp_path / "proc_outside.txt"
    event = _FakeEvent()
    await _call_handler(info, event, ["write", str(outside)])
    assert event.replies[-1] == "denied:PluginCapabilityError"
    assert not outside.exists()
    # 写专属数据目录允许多次（数据目录在策略白名单内）
    data_inside = tmp_path / "plugin_data" / "proc_ext" / "extra.txt"
    event = _FakeEvent()
    await _call_handler(info, event, ["write", str(data_inside)])
    assert event.replies[-1] == "written"
    assert data_inside.exists()

    # 禁用：调用关闭钩子并终止进程
    await manager.disable_plugin_package("proc_ext")
    assert module_name not in manager.loaded_plugins
    assert module_name not in manager._process_hosts
    assert not host.alive
    assert data_file.read_text(encoding="utf-8") == "stop"
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

    await manager.uninstall_plugin_package("proc_ext")


@pytest.mark.asyncio
async def test_process_plugin_crash_and_timeout_are_contained(tmp_path, manager):
    from neobot.core.managers.command_manager import matcher

    crash_code = '''
import os
from neobot.plugin_api import define_plugin, platform_command

plugin_manifest = define_plugin(name="crash_ext", version="1.0.0", usage="/crashcmd")

@platform_command(["qq"], "crashcmd")
async def boom(event, args):
    os._exit(7)
'''
    crash_src = _write_package(
        tmp_path / "src",
        "crash_ext",
        manifest_extra={"trust": "high", "isolation": "process"},
        code=crash_code,
    )
    manager._hooks_started = False
    package = await manager.install_plugin_package(crash_src)
    host = manager._process_hosts[package.module_name]
    info = matcher.message_handler.platform_commands["qq"]["crashcmd"]
    event = _FakeEvent()
    consumed = await _call_handler(info, event)
    assert consumed is False
    assert event.replies == []
    assert not host.alive
    # 主进程不受影响：禁用/卸载仍可正常执行
    await manager.disable_plugin_package("crash_ext")
    assert package.module_name not in manager._process_hosts
    await manager.uninstall_plugin_package("crash_ext")

    timeout_code = '''
import asyncio
from neobot.plugin_api import define_plugin, platform_command

plugin_manifest = define_plugin(name="slow_ext", version="1.0.0", usage="/slowcmd")

@platform_command(["qq"], "slowcmd")
async def slow(event, args):
    await asyncio.sleep(10)
    await event.reply("too-late")
'''
    slow_src = _write_package(
        tmp_path / "src",
        "slow_ext",
        manifest_extra={
            "trust": "high",
            "isolation": "process",
            "limits": {"timeout_seconds": 0.5},
        },
        code=timeout_code,
    )
    package = await manager.install_plugin_package(slow_src)
    host = manager._process_hosts[package.module_name]
    info = matcher.message_handler.platform_commands["qq"]["slowcmd"]
    start = time.monotonic()
    consumed = await _call_handler(info, _FakeEvent())
    elapsed = time.monotonic() - start
    assert consumed is False
    assert elapsed < 5.0
    assert not host.alive
    await manager.uninstall_plugin_package("slow_ext")


@pytest.mark.asyncio
async def test_process_plugin_update_rollback_and_success(tmp_path, manager):
    from neobot.core.managers.command_manager import matcher

    v1_code = '''
from neobot.plugin_api import define_plugin, platform_command

plugin_manifest = define_plugin(name="proc_upd", version="1.0.0", usage="/pupd")

@platform_command(["qq"], "pupd")
async def cmd(event, args):
    await event.reply("v1")
'''
    source_root = tmp_path / "src"
    v1_src = _write_package(
        source_root,
        "proc_upd",
        manifest_extra={"trust": "high", "isolation": "process"},
        code=v1_code,
    )
    manager._hooks_started = False
    package = await manager.install_plugin_package(v1_src)
    module_name = package.module_name
    first_host = manager._process_hosts[module_name]

    broken_v2 = _write_package(
        source_root / "v2",
        "proc_upd",
        version="2.0.0",
        manifest_extra={"trust": "high", "isolation": "process"},
        code="raise RuntimeError('broken v2 process')\n",
    )
    with pytest.raises(Exception):
        await manager.update_plugin_package("proc_upd", broken_v2)
    assert module_name in manager.loaded_plugins
    assert not first_host.alive
    new_host = manager._process_hosts[module_name]
    assert new_host is not first_host and new_host.alive
    info = matcher.message_handler.platform_commands["qq"]["pupd"]
    event = _FakeEvent()
    await _call_handler(info, event)
    assert event.replies[-1] == "v1"
    assert "broken v2 process" not in (tmp_path / "plugins" / "proc_upd" / "plugin.py").read_text(
        encoding="utf-8"
    )

    v3_code = v1_code.replace('version="1.0.0"', 'version="2.0.0"').replace('"v1"', '"v3"')
    v3 = _write_package(
        source_root / "v3",
        "proc_upd",
        version="2.0.0",
        manifest_extra={"trust": "high", "isolation": "process"},
        code=v3_code,
    )
    updated = await manager.update_plugin_package("proc_upd", v3)
    assert updated.manifest.version == "2.0.0"
    info = matcher.message_handler.platform_commands["qq"]["pupd"]
    event = _FakeEvent()
    await _call_handler(info, event)
    assert event.replies[-1] == "v3"
    await manager.uninstall_plugin_package("proc_upd")


# ---------------------------------------------------------------------------
# 状态持久化与 CLI
# ---------------------------------------------------------------------------

def test_state_store_trust_persistence_and_legacy_file(tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"version": 1, "disabled": ["old_ext"]}), encoding="utf-8")
    store = PluginStateStore(state_file)
    assert store.disabled() == {"old_ext"}
    assert store.trust_overrides() == {}
    assert store.is_disabled("old_ext")

    store.set_trust("a", "high")
    assert store.trust_override("a") == "high"
    store.set_trust("a", "low")
    assert store.trust_override("a") == "low"
    store.set_disabled("a", True)
    store.clear_disabled("a")
    assert not store.is_disabled("a")
    assert store.trust_override("a") == "low"

    store.remove("a")
    assert store.trust_override("a") is None
    with pytest.raises(ValueError):
        store.set_trust("a", "root")
    mode = os.stat(state_file).st_mode & 0o777
    assert mode == 0o600


def test_cli_trust_command(tmp_path):
    source = _write_package(
        tmp_path / "src",
        "cli_iso_ext",
        manifest_extra={"trust": "low", "permissions": ["network"], "isolation": "process"},
        code="x = 1\n",
    )
    root = tmp_path / "plugins"
    root.mkdir()
    shutil.copytree(source, root / "cli_iso_ext")
    state_file = tmp_path / "state.json"
    script = REPO_ROOT / "scripts" / "plugin_manager.py"

    def _run(*args):
        return subprocess.run(
            [sys.executable, str(script), "--dir", str(root), "--state-file", str(state_file), *args],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            timeout=30,
        )

    info = _run("info", "cli_iso_ext")
    assert info.returncode == 0
    payload = json.loads(info.stdout)
    assert payload["trust_effective"] == "low"
    assert payload["capabilities"] == []

    result = _run("trust", "cli_iso_ext", "high")
    assert result.returncode == 0, result.stderr
    assert PluginStateStore(state_file).trust_override("cli_iso_ext") == "high"

    info = _run("info", "cli_iso_ext")
    payload = json.loads(info.stdout)
    assert payload["trust_override"] == "high"
    assert payload["trust_effective"] == "high"
    assert payload["capabilities"] == ["network"]

    result = _run("trust", "cli_iso_ext", "default")
    assert result.returncode == 0
    assert PluginStateStore(state_file).trust_override("cli_iso_ext") is None


@pytest.mark.asyncio
async def test_process_plugin_reads_own_independent_config(tmp_path, manager, monkeypatch):
    from neobot.core.config_loader import global_config
    from neobot.core.managers.command_manager import matcher
    from neobot.core.plugin_config import PluginConfigStore

    store = PluginConfigStore(tmp_path / "plugin_config")
    store.config_dir.mkdir(parents=True, exist_ok=True)
    (store.config_dir / "proc_cfg.toml").write_text(
        'greeting = "from-proc-config"\n', encoding="utf-8"
    )
    monkeypatch.setattr(global_config, "_plugin_config_store", store)

    code = '''
from neobot.plugin_api import define_plugin, platform_command, plugin_config

plugin_manifest = define_plugin(name="proc_cfg", version="1.0.0", usage="/proccfg")

@platform_command(["qq"], "proccfg")
async def show(event, args):
    if args and args[0] == "other":
        try:
            plugin_config.get("other_plugin", defaults={})
            await event.reply("allowed")
        except Exception as exc:
            await event.reply(type(exc).__name__)
        return
    cfg = plugin_config.get("proc_cfg", defaults={"greeting": "default"})
    await event.reply(str(cfg.get("greeting")))
'''
    source = _write_package(
        tmp_path / "src",
        "proc_cfg",
        manifest_extra={"isolation": "process"},
        code=code,
    )
    manager._hooks_started = True
    await manager.install_plugin_package(source)
    try:
        info = matcher.message_handler.platform_commands["qq"]["proccfg"]
        event = _FakeEvent()
        await _call_handler(info, event)
        assert event.replies[-1] == "from-proc-config"

        event = _FakeEvent()
        await _call_handler(info, event, ["other"])
        assert event.replies[-1] == "PluginIsolationError"
    finally:
        if "neobot.plugins.proc_cfg" in manager.loaded_plugins:
            await manager.uninstall_plugin_package("proc_cfg")
