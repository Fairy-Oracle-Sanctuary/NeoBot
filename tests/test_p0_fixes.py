"""P0 稳定性与一致性修复回归测试。"""
from __future__ import annotations

import asyncio
import inspect
import stat
import threading
import types
from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# P0-1: 异步链路中的同步子进程改为 to_thread，并限制并发
# ---------------------------------------------------------------------------

def test_p0_media_subprocess_calls_are_offloaded():
    from neobot.plugin_support import ffmpeg as ffmpeg_support
    from neobot.plugins import twitter_parser
    from neobot.plugins.web_parser.parsers import bili, douyin

    # 公共媒体库统一使用 to_thread 在线程池执行同步 subprocess.run，并共享并发信号量
    helper_src = inspect.getsource(ffmpeg_support.run_ffmpeg)
    assert "asyncio.to_thread" in helper_src
    assert "subprocess.run" in helper_src
    sem_src = inspect.getsource(ffmpeg_support.get_media_semaphore)
    assert "asyncio.Semaphore" in sem_src

    # 各插件不再各自直接调用 subprocess.run，而是统一走公共库
    twitter_src = inspect.getsource(twitter_parser._watermark_video)
    twitter_img_src = inspect.getsource(twitter_parser._watermark_image)
    assert "run_ffmpeg(" in twitter_src
    assert "run_ffmpeg(" in twitter_img_src
    assert "subprocess.run(cmd" not in twitter_src
    assert "subprocess.run(cmd" not in twitter_img_src

    bili_src = inspect.getsource(bili.BiliParser._download_and_merge_m4s)
    assert "run_ffmpeg(" in bili_src
    assert "subprocess.run(ffmpeg_cmd" not in bili_src

    douyin_src = inspect.getsource(douyin.DouyinParser._merge_album_video_music)
    assert douyin_src.count("run_ffmpeg(") >= 5
    assert "subprocess.run(" not in douyin_src


@pytest.mark.asyncio
async def test_p0_node_estimator_async_runs_in_worker_thread(monkeypatch):
    import importlib.util
    from pathlib import Path

    module_path = (
        Path(__file__).resolve().parents[1]
        / "src" / "neobot" / "plugins" / "osu!_plugin" / "ts_oma" / "node_bridge.py"
    )
    spec = importlib.util.spec_from_file_location("p0_node_bridge", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    main_tid = threading.get_ident()
    worker_tids = []

    def fake_estimator(osu_text, speed_rate=1.0):
        worker_tids.append(threading.get_ident())
        return module.NodeEstimatorResult(star=2.5)

    monkeypatch.setattr(module, "run_mixed_estimator", fake_estimator)
    result = await module.run_mixed_estimator_async("osu file", speed_rate=1.2)
    assert result.star == 2.5
    assert worker_tids and worker_tids[0] != main_tid


# ---------------------------------------------------------------------------
# P0-2: PermissionManager 并发安全、0600 权限、Redis 原子替换
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_p0_permission_manager_concurrency_permissions_and_redis_atomic(tmp_path, monkeypatch):
    import importlib
    from neobot.core.permission import Permission

    module = importlib.import_module("neobot.core.managers.permission_manager")
    manager = module.permission_manager
    data_file = tmp_path / "permissions.json"
    monkeypatch.setattr(manager, "data_file", str(data_file))
    monkeypatch.setattr(manager, "_lock", None)

    transactions = []

    class FakePipeline:
        def __init__(self):
            self.commands = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def delete(self, *keys):
            self.commands.append(("delete", keys))

        def hset(self, key, field, value):
            self.commands.append(("hset", key, field, value))

        def sadd(self, key, *members):
            self.commands.append(("sadd", key, members))

        async def execute(self):
            transactions.append(self.commands)

    fake_redis = MagicMock()
    fake_redis.pipeline.side_effect = lambda transaction=True: FakePipeline()
    fake_redis.delete = MagicMock(side_effect=AssertionError("不应绕开事务单独 delete"))

    monkeypatch.setattr(module, "redis_manager", types.SimpleNamespace(redis=fake_redis))

    results = await asyncio.gather(
        manager.add_admin(1001),
        manager.add_admin(1002),
        manager.set_user_permission(2001, Permission.OP),
    )
    assert results[0] is True and results[1] is True

    # 并发写不丢更新
    import json
    saved = json.loads(data_file.read_text(encoding="utf-8"))
    assert saved["users"]["1001"] == Permission.ADMIN.value
    assert saved["users"]["1002"] == Permission.ADMIN.value
    assert saved["users"]["2001"] == Permission.OP.value

    # 文件权限仅当前用户可读写
    assert stat.S_IMODE(data_file.stat().st_mode) == 0o600

    # 每次同步都在单个事务里 delete + rebuild，无权限真空窗口
    assert len(transactions) == 3
    for commands in transactions:
        assert commands[0][0] == "delete"
        assert set(commands[0][1]) == {"neobot:permissions", "neobot:admins"}


# ---------------------------------------------------------------------------
# P0-3: Discord 不再污染全局代理环境；消息总线并发+超时；WS 事件背压
# ---------------------------------------------------------------------------

def test_p0_discord_adapter_does_not_mutate_process_proxy_env():
    from neobot.adapters import discord_adapter
    src = inspect.getsource(discord_adapter)
    assert 'os.environ["HTTP_PROXY"]' not in src
    assert 'os.environ["HTTPS_PROXY"]' not in src


@pytest.mark.asyncio
async def test_p0_message_bus_handlers_concurrent_and_timeout_isolated():
    from neobot.core.messaging.bus import MessageBus
    from neobot.core.messaging.message import PlatformMessage

    bus = MessageBus(handler_timeout=0.1)
    order = []

    async def slow(_msg):
        await asyncio.sleep(0.05)
        order.append("slow")

    async def fast(_msg):
        order.append("fast")

    async def boom(_msg):
        raise RuntimeError("subscriber failed")

    bus.on_incoming("qq", key="p0-slow")(slow)
    bus.on_incoming("qq", key="p0-fast")(fast)
    bus.on_incoming("qq", key="p0-boom")(boom)

    msg = PlatformMessage(
        platform="qq", channel_id=1, channel_type="group", message_id=None,
        author_id=1, author_name="u", content="hi",
    )
    await bus.publish_incoming(msg)
    assert order.index("fast") < order.index("slow")  # 并发执行，快订阅者不被慢的阻塞

    # 超时订阅者不会无限拖住发布
    async def hang(_msg):
        await asyncio.sleep(10)

    bus2 = MessageBus(handler_timeout=0.05)
    bus2.on_incoming("qq", key="p0-hang")(hang)
    await asyncio.wait_for(bus2.publish_incoming(msg), timeout=0.5)


@pytest.mark.asyncio
async def test_p0_ws_event_dispatch_bounded_concurrency():
    from neobot.core.ws import WS

    ws = object.__new__(WS)
    ws._event_semaphore = None
    ws._MAX_CONCURRENT_EVENTS = 2
    running = 0
    max_running = 0

    async def fake_on_event(data):
        nonlocal running, max_running
        running += 1
        max_running = max(max_running, running)
        await asyncio.sleep(0.02)
        running -= 1

    ws.on_event = fake_on_event
    await asyncio.gather(*(ws._handle_event_guarded({"i": i}) for i in range(6)))
    assert max_running <= 2
    assert max_running == 2

    src = inspect.getsource(WS._listen_loop)
    assert "_MAX_PENDING_EVENTS" in src
    assert "_handle_event_guarded" in src
