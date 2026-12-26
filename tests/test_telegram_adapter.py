"""Telegram 平台适配器单元测试（ROADMAP 4.1）。

覆盖：
- TelegramAdapter 能力声明与配置治理接入；
- Update 解析与群聊 @bot_username 指令规范化；
- 出站文本分片、媒体（tg://file / URL / 本地文件）与能力降级；
- call_api 兼容与通配符跨平台插件零改动运行验证。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Tuple

from neobot.adapters.telegram_adapter import (
    TELEGRAM_MAX_MESSAGE_LENGTH,
    TelegramAdapter,
)
from neobot.core.config_loader import (
    CONFIG_SECTION_GROUPS,
    RESTART_REQUIRED_SECTIONS,
    Config,
)
from neobot.core.config_models import TelegramModel
from neobot.core.handlers.event_handler import MessageHandler
from neobot.core.messaging.adapter import OutboundTarget
from neobot.core.messaging.context import CommandContext
from neobot.core.messaging.message import MessageSegment as PlatformSegment
from neobot.core.messaging.registry import AdapterRegistry


def _make_adapter() -> Tuple[TelegramAdapter, List[Tuple[str, Dict[str, Any], Any]]]:
    adapter = TelegramAdapter(token="123456:TEST_TOKEN")
    adapter._self_id = 999000
    adapter._bot_username = "my_neobot"
    recorded: List[Tuple[str, Dict[str, Any], Any]] = []

    async def fake_request(method: str, data=None, files=None):
        recorded.append((method, dict(data or {}), files))
        return {"message_id": len(recorded)}

    adapter._request = fake_request  # type: ignore[method-assign]
    return adapter, recorded


def test_telegram_adapter_capabilities():
    adapter = TelegramAdapter(token="123:abc")
    assert adapter.platform == "telegram"
    assert adapter.display_name == "Telegram"
    assert adapter.capabilities.supports_images is True
    assert adapter.capabilities.supports_files is True
    assert adapter.capabilities.supports_voice is True
    assert adapter.capabilities.supports_forward is False
    assert adapter.capabilities.supports_mentions is True
    assert adapter.capabilities.max_message_length == TELEGRAM_MAX_MESSAGE_LENGTH
    assert adapter.capabilities.channel_types == ("group", "private")


def test_update_to_platform_message_private_and_group_normalization():
    adapter, _ = _make_adapter()

    private_update = {
        "update_id": 1,
        "message": {
            "message_id": 10,
            "from": {"id": 1001, "first_name": "Alice", "username": "alice"},
            "chat": {"id": 1001, "type": "private"},
            "text": "/ping hello",
        },
    }
    msg_private = adapter.update_to_platform_message(private_update)
    assert msg_private is not None
    assert msg_private.platform == "telegram"
    assert msg_private.channel_type == "private"
    assert msg_private.channel_id == 1001
    assert msg_private.author_id == 1001
    assert msg_private.author_name == "Alice"
    assert msg_private.content == "/ping hello"

    group_update = {
        "update_id": 2,
        "message": {
            "message_id": 20,
            "from": {"id": 1002, "first_name": "Bob", "last_name": "Lin", "username": "bob"},
            "chat": {"id": -1009988, "type": "supergroup", "title": "Dev Group"},
            "text": "/ping@my_neobot arg1 arg2",
            "reply_to_message": {"message_id": 19},
        },
    }
    msg_group = adapter.update_to_platform_message(group_update)
    assert msg_group is not None
    assert msg_group.channel_type == "group"
    assert msg_group.channel_id == -1009988
    assert msg_group.author_name == "Bob Lin"
    assert msg_group.content == "/ping arg1 arg2"
    assert msg_group.reply_to == 19
    assert msg_group.metadata["chat_title"] == "Dev Group"

    assert adapter.update_to_platform_message({"update_id": 3}) is None


def test_update_to_platform_message_media_segments():
    adapter, _ = _make_adapter()
    update = {
        "update_id": 4,
        "message": {
            "message_id": 30,
            "from": {"id": 1001, "first_name": "Alice"},
            "chat": {"id": 1001, "type": "private"},
            "caption": "check this",
            "photo": [
                {"file_id": "small_id", "width": 90},
                {"file_id": "large_id", "width": 800},
            ],
            "document": {"file_id": "doc_id", "file_name": "report.pdf"},
            "voice": {"file_id": "voice_id"},
        },
    }
    msg = adapter.update_to_platform_message(update)
    assert msg is not None
    assert msg.content == "check this"
    seg_types = [s.type for s in msg.segments]
    assert seg_types == ["text", "image", "file", "record"]
    assert msg.segments[1].url == "tg://file/large_id"
    assert msg.segments[2].url == "tg://file/doc_id"
    assert msg.segments[2].filename == "report.pdf"
    assert msg.segments[3].url == "tg://file/voice_id"


def test_send_chunking_media_and_capability_degradation(tmp_path: Path, monkeypatch):
    import neobot.adapters.telegram_adapter as tg_module

    allowed_dir = tmp_path / "allowed"
    outside_dir = tmp_path / "outside"
    allowed_dir.mkdir()
    outside_dir.mkdir()
    monkeypatch.setattr(
        tg_module, "_get_allowed_local_dirs", lambda: [str(allowed_dir.resolve())]
    )

    adapter, recorded = _make_adapter()
    target = OutboundTarget(platform="telegram", channel_id=-1009988, channel_type="group", reply_to=55)

    # 1. send_segments 对超长文本按 4096 切片，且仅首片带 reply_to_message_id
    long_text = "A" * (TELEGRAM_MAX_MESSAGE_LENGTH + 25)
    asyncio.run(adapter.send_segments(target, [PlatformSegment.text(long_text)]))
    assert len(recorded) == 2
    assert recorded[0][0] == "sendMessage"
    assert len(recorded[0][1]["text"]) == TELEGRAM_MAX_MESSAGE_LENGTH
    assert recorded[0][1]["reply_to_message_id"] == 55
    assert len(recorded[1][1]["text"]) == 25
    assert "reply_to_message_id" not in recorded[1][1]

    # 1b. adapter.send 标准路径同样分片发送而非截断，内容完整保留
    recorded.clear()
    asyncio.run(adapter.send(target, long_text))
    assert len(recorded) == 2
    assert recorded[0][1]["text"] + recorded[1][1]["text"] == long_text
    assert recorded[0][1]["reply_to_message_id"] == 55
    assert "reply_to_message_id" not in recorded[1][1]

    # 2. 媒体发送：tg://file / https URL / 白名单内本地文件 + forward 降级
    recorded.clear()
    local_img = allowed_dir / "pic.png"
    local_img.write_bytes(b"fake-png-bytes")
    segments = [
        PlatformSegment(type="at", text_content="alice"),
        PlatformSegment(type="text", text_content=" hello"),
        PlatformSegment(type="image", url="tg://file/abc123"),
        PlatformSegment(type="image", url="https://example.com/a.jpg"),
        PlatformSegment(type="file", url=str(local_img), filename="pic.png"),
        PlatformSegment(type="forward", text_content="转发内容"),
    ]
    asyncio.run(adapter.send(target, segments))
    methods = [m for m, _, _ in recorded]
    assert methods == ["sendMessage", "sendPhoto", "sendPhoto", "sendDocument", "sendMessage"]
    assert recorded[0][1]["text"] == "@alice hello"
    # 引用只出现在首条消息
    assert recorded[0][1]["reply_to_message_id"] == 55
    assert all("reply_to_message_id" not in data for _, data, _ in recorded[1:])
    assert recorded[1][1]["photo"] == "abc123"
    assert recorded[2][1]["photo"] == "https://example.com/a.jpg"
    assert recorded[3][2] is not None and "document" in recorded[3][2]
    assert "转发" in recorded[4][1]["text"]

    # 3. 白名单之外的本地文件被拦截，降级为文本提示而不是读取上传
    recorded.clear()
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("top-secret", encoding="utf-8")
    asyncio.run(
        adapter.send(target, [PlatformSegment(type="file", url=str(outside_file), filename="secret.txt")])
    )
    assert len(recorded) == 1
    assert recorded[0][0] == "sendMessage"
    assert recorded[0][2] is None
    assert outside_file.name in recorded[0][1]["text"]

    # 4. 超过大小上限的本地文件被拒绝上传
    recorded.clear()
    monkeypatch.setattr(tg_module, "MAX_LOCAL_UPLOAD_BYTES", 4)
    asyncio.run(
        adapter.send(target, [PlatformSegment(type="file", url=str(local_img), filename="pic.png")])
    )
    assert len(recorded) == 1
    assert recorded[0][0] == "sendMessage"
    assert recorded[0][2] is None


def test_mention_stripping_and_bot_filtering():
    adapter, _ = _make_adapter()
    base_msg = {
        "message_id": 1,
        "from": {"id": 1001, "first_name": "Alice"},
        "chat": {"id": -100, "type": "group"},
    }

    # 换行/制表符分隔同样能剥离 @bot_username
    msg = adapter.update_to_platform_message(
        {
            "update_id": 10,
            "message": {**base_msg, "text": "/ping@my_neobot\narg1\targ2"},
        }
    )
    assert msg is not None and msg.content == "/ping\narg1\targ2"

    # 明确 @ 其他机器人的指令保持不变
    msg = adapter.update_to_platform_message(
        {
            "update_id": 11,
            "message": {**base_msg, "text": "/ping@other_bot arg"},
        }
    )
    assert msg is not None and msg.content == "/ping@other_bot arg"

    # 机器人自身消息被过滤
    bot_update = {
        "update_id": 12,
        "message": {
            "message_id": 2,
            "from": {"id": 2002, "first_name": "Bot", "is_bot": True},
            "chat": {"id": -100, "type": "group"},
            "text": "hello",
        },
    }
    assert adapter.update_to_platform_message(bot_update) is None


def test_audio_voice_and_reply_edge_cases():
    adapter, recorded = _make_adapter()

    # audio 与 voice 入站分别标记 kind，出站走 sendAudio / sendVoice
    audio_update = {
        "update_id": 20,
        "message": {
            "message_id": 5,
            "from": {"id": 1001, "first_name": "Alice"},
            "chat": {"id": 1001, "type": "private"},
            "audio": {"file_id": "audio_id", "file_name": "song.mp3"},
        },
    }
    msg = adapter.update_to_platform_message(audio_update)
    assert msg is not None
    audio_seg = msg.segments[0]
    assert audio_seg.type == "record"
    assert audio_seg.extra["kind"] == "audio"

    asyncio.run(
        adapter.send(
            OutboundTarget("telegram", 1001, "private"),
            [
                PlatformSegment(type="record", url="tg://file/a1", extra={"kind": "audio"}),
                PlatformSegment(type="record", url="tg://file/v1", extra={"kind": "voice"}),
            ],
        )
    )
    assert [m for m, _, _ in recorded] == ["sendAudio", "sendVoice"]

    # 非 ASCII 数字或非法 reply_to 被忽略，不抛异常也不携带字段
    recorded.clear()
    asyncio.run(
        adapter.send(
            OutboundTarget("telegram", 1001, "private", reply_to="５５"),
            "hello",
        )
    )
    assert recorded[0][0] == "sendMessage"
    assert "reply_to_message_id" not in recorded[0][1]

    # call_api 缺少目标参数时抛出明确错误
    try:
        asyncio.run(adapter.call_api("send_group_msg", {"message": "x"}))
    except ValueError as exc:
        assert "group_id" in str(exc)
    else:
        raise AssertionError("应抛出 ValueError")

    try:
        asyncio.run(adapter.call_api("unknown_action", {}))
    except Exception as exc:
        assert "unknown_action" in str(exc)
    else:
        raise AssertionError("应抛出 AdapterCapabilityError")


def test_call_api_compatibility():
    adapter, recorded = _make_adapter()
    asyncio.run(adapter.call_api("send_private_msg", {"user_id": 1001, "message": "hi"}))
    asyncio.run(adapter.call_api("send_group_msg", {"group_id": -1002, "message": "group hi"}))
    asyncio.run(adapter.call_api("getMe", {}))
    assert [m for m, _, _ in recorded] == ["sendMessage", "sendMessage", "getMe"]
    assert recorded[0][1]["chat_id"] == 1001
    assert recorded[1][1]["chat_id"] == -1002


def test_wildcard_plugin_runs_on_telegram_without_modification():
    adapter, recorded = _make_adapter()
    registry = AdapterRegistry()
    registry.register(adapter)

    handler = MessageHandler(prefixes=["/"])
    seen: List[str] = []

    @handler.platform_command("*", "hello", "hi")
    async def on_hello(ctx: CommandContext, args: List[str]):
        seen.append(f"{ctx.platform}:{' '.join(args)}")
        await ctx.reply("world")

    async def run():
        msg = adapter.update_to_platform_message(
            {
                "update_id": 99,
                "message": {
                    "message_id": 77,
                    "from": {"id": 500, "first_name": "Tester"},
                    "chat": {"id": -900, "type": "group"},
                    "text": "/hello@my_neobot neobot",
                },
            }
        )
        assert msg is not None
        ctx = CommandContext.from_platform_message(
            msg,
            bot=registry.require("telegram").make_bot(),
            sender_name=msg.author_name,
        )
        await handler.handle_platform(ctx)

    asyncio.run(run())
    assert seen == ["telegram:neobot"]
    assert len(recorded) == 1
    assert recorded[0][0] == "sendMessage"
    assert recorded[0][1]["chat_id"] == -900
    assert recorded[0][1]["text"] == "world"


def test_telegram_config_governance(monkeypatch, tmp_path: Path):
    model = TelegramModel()
    assert model.enabled is False
    assert model.token == ""
    assert model.poll_timeout == 30
    assert model.api_base_url == "https://api.telegram.org"

    assert "telegram" in CONFIG_SECTION_GROUPS["platform"]
    assert "telegram" in RESTART_REQUIRED_SECTIONS

    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        "[napcat_ws]\nuri = \"ws://localhost:8080\"\n\n"
        "[bot]\ncommand = [\"/\"]\n\n"
        "[redis]\nhost = \"localhost\"\nport = 6379\ndb = 0\npassword = \"\"\n\n"
        "[mysql]\nhost = \"localhost\"\nport = 3306\nuser = \"root\"\npassword = \"secretpass\"\ndb = \"neobot\"\n\n"
        "[docker]\nbase_url = \"\"\n\n"
        "[image_manager]\nimage_height = 1920\nimage_width = 1080\n\n"
        "[reverse_ws]\nenabled = false\nhost = \"127.0.0.1\"\nport = 3002\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TELEGRAM_TOKEN", "999:ENV_TOKEN")
    monkeypatch.setenv("TELEGRAM_PROXY", "[suspicious link removed]")
    cfg = Config(file_path=str(cfg_file))
    assert cfg.telegram.token == "999:ENV_TOKEN"
    assert cfg.telegram.proxy == "[suspicious link removed]"
    # 仅设置 Token 不应隐式启用适配器
    assert cfg.telegram.enabled is False

    # TELEGRAM_ENABLED 显式启用
    monkeypatch.setenv("TELEGRAM_ENABLED", "true")
    cfg2 = Config(file_path=str(cfg_file))
    assert cfg2.telegram.enabled is True

    # TELEGRAM_ENABLED 可显式关闭配置文件中的 enabled=true
    cfg_file.write_text(cfg_file.read_text(encoding="utf-8") + '\n[telegram]\nenabled = true\ntoken = "file:token"\n', encoding="utf-8")
    monkeypatch.setenv("TELEGRAM_ENABLED", "false")
    cfg3 = Config(file_path=str(cfg_file))
    assert cfg3.telegram.enabled is False


def test_telegram_model_validation():
    from pydantic import ValidationError

    assert TelegramModel(poll_timeout=1, api_base_url="https://api.telegram.org/").api_base_url == "https://api.telegram.org"

    for bad in ({"poll_timeout": 0}, {"api_base_url": "ftp://example.com"}, {"api_base_url": ""}):
        try:
            TelegramModel(**bad)
        except ValidationError:
            pass
        else:
            raise AssertionError(f"应校验失败: {bad}")


def test_request_token_redaction_and_error_handling():
    import httpx

    adapter = TelegramAdapter(token="123456:TOP_SECRET", register=False)

    class FakeResponse:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, behavior):
            self.behavior = behavior
            self.closed = False

        async def post(self, url, json=None, data=None, files=None):
            return await self.behavior(url)

        async def aclose(self):
            self.closed = True

    # ok:false → RuntimeError
    async def case_api_error():
        async def behavior(url):
            return FakeResponse({"ok": False, "description": "bad 123456:TOP_SECRET request"})

        adapter._client = FakeClient(behavior)
        adapter._owns_client = False
        try:
            await adapter._request("getMe")
        except RuntimeError as exc:
            assert "TOP_SECRET" not in str(exc)
            assert "<redacted>" in str(exc)
        else:
            raise AssertionError("ok:false 应抛出 RuntimeError")

    # 网络异常中的 URL Token 必须脱敏
    async def case_http_error():
        async def behavior(url):
            request = httpx.Request("POST", url)
            raise httpx.ConnectError(f"connect failed: {url}", request=request)

        adapter._client = FakeClient(behavior)
        try:
            await adapter._request("getMe")
        except RuntimeError as exc:
            assert "TOP_SECRET" not in str(exc)
            assert "<redacted>" in str(exc)
        else:
            raise AssertionError("网络异常应抛出 RuntimeError")

    # HTTP 状态码异常同样脱敏
    async def case_status_error():
        async def behavior(url):
            request = httpx.Request("POST", url)
            response = httpx.Response(
                401, request=request, json={"ok": False, "description": "unauthorized"}
            )
            raise httpx.HTTPStatusError("401", request=request, response=response)

        adapter._client = FakeClient(behavior)
        try:
            await adapter._request("getMe")
        except RuntimeError as exc:
            assert "TOP_SECRET" not in str(exc)
            assert "401" in str(exc)
        else:
            raise AssertionError("HTTP 状态异常应抛出 RuntimeError")

    asyncio.run(case_api_error())
    asyncio.run(case_http_error())
    asyncio.run(case_status_error())


def test_lifecycle_start_background_and_identity_retry():
    from neobot.core.messaging.registry import adapter_registry as global_registry

    adapter = TelegramAdapter(token="123:abc")

    async def run():
        calls: List[str] = []
        closed = {"value": False}

        class FakeClient:
            async def aclose(self):
                closed["value"] = True

        adapter._client = FakeClient()

        async def fake_request(method, data=None, files=None):
            calls.append(method)
            if method == "getMe":
                if calls.count("getMe") == 1:
                    raise RuntimeError("temporary network error")
                return {"id": 42, "username": "retry_bot"}
            # getUpdates：第二次后停止轮询
            if calls.count("getUpdates") >= 2:
                adapter._adapter_running = False
            return []

        adapter._request = fake_request  # type: ignore[method-assign]

        task = adapter.start_background()
        assert task is adapter._poll_task
        assert adapter.start_background() is task  # 重复调用不重复创建
        await asyncio.wait_for(task, timeout=2.0)
        assert not adapter.is_running
        assert calls.count("getMe") == 2  # 首次失败后在轮询中重试
        assert adapter.bot_username == "retry_bot"
        assert adapter.self_id == 42

        await adapter.stop()
        assert global_registry.get("telegram") is None
        assert closed["value"] is True

    asyncio.run(run())


def test_poll_once_offset_and_handle_update_dispatch():
    adapter = TelegramAdapter(token="123:abc", register=False)
    seen: List[Dict[str, Any]] = []

    async def run():
        updates = [
            {"update_id": 100, "message": {"text": "bad"}},
            {"update_id": 101, "message": {"text": "ok"}},
        ]

        async def fake_request(method, data=None, files=None):
            assert method == "getUpdates"
            return updates

        async def fake_handle(update):
            if update["update_id"] == 100:
                raise RuntimeError("boom")
            seen.append(update)

        adapter._request = fake_request  # type: ignore[method-assign]
        adapter.handle_update = fake_handle  # type: ignore[method-assign]
        count = await adapter.poll_once()
        assert count == 1
        assert adapter._offset == 102
        assert [u["update_id"] for u in seen] == [101]

    asyncio.run(run())

    # handle_update → dispatch_incoming 端到端（重新建一个未被替换方法的适配器）
    adapter = TelegramAdapter(token="123:abc", register=False)
    dispatched: List[Any] = []

    async def fake_dispatch(msg, **kwargs):
        dispatched.append(msg)
        return "done"

    adapter.dispatch_incoming = fake_dispatch  # type: ignore[method-assign]
    update = {
        "update_id": 200,
        "message": {
            "message_id": 1,
            "from": {"id": 7, "first_name": "T"},
            "chat": {"id": 7, "type": "private"},
            "text": "hello",
        },
    }
    result = asyncio.run(adapter.handle_update(update))
    assert result == "done"
    assert len(dispatched) == 1 and dispatched[0].platform == "telegram"

    # 无效 update 不派发
    assert asyncio.run(adapter.handle_update({"update_id": 201})) is None


def test_cross_platform_permission_isolation():
    """同一数字 user_id 在 QQ 与 Telegram 上权限互不影响（防串号）。"""
    from neobot.core.managers.permission_manager import PermissionManager

    assert PermissionManager.permission_key(123456) == "123456"
    assert PermissionManager.permission_key(123456, "qq") == "123456"
    assert PermissionManager.permission_key(123456, "telegram") == "telegram:123456"
    assert PermissionManager.permission_key(123456, " Telegram ") == "telegram:123456"
    assert PermissionManager.permission_key(123456, "discord") == "discord:123456"


def test_socks_proxy_dependency_check():
    from neobot.core.messaging.adapter import AdapterCapabilityError

    try:
        TelegramAdapter(token="1:a", proxy="socks5://127.0.0.1:1080")
    except AdapterCapabilityError as exc:
        assert "socksio" in str(exc) or "httpx[socks]" in str(exc)
    except ImportError:
        # 已安装 socksio 的环境下由 httpx 处理代理初始化
        pass
    else:
        # 环境已安装 socksio，构造应成功
        pass
