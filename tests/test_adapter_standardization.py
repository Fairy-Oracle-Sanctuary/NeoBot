"""平台适配器接口标准化回归测试（ROADMAP 4.1）。

核心验证：
- PlatformAdapter / AdapterRegistry / AdapterBot 标准契约；
- 通配符平台注册（"*"）：插件无需修改即可运行在任意新平台；
- 能力降级、旧式 @command 跨平台兼容、旧 platform_commands["qq"] 视图兼容；
- 现有 OneBot / CLI / Discord 适配器接入标准接口。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from neobot.core.handlers.event_handler import MessageHandler
from neobot.core.messaging.adapter import (
    AdapterBot,
    AdapterCapabilities,
    AdapterCapabilityError,
    OutboundTarget,
    PlatformAdapter,
)
from neobot.core.messaging.context import CommandContext
from neobot.core.messaging.conversion import (
    normalize_outgoing_message,
    platform_segments_to_onebot,
)
from neobot.core.messaging.message import (
    MessageSegment as PlatformSegment,
    PlatformMessage,
)
from neobot.core.messaging.registry import AdapterRegistry
from neobot.models.message import MessageSegment as OneBotMessageSegment

ROOT = Path(__file__).resolve().parents[1]


class DemoAdapter(PlatformAdapter):
    platform = "demo"
    display_name = "Demo Platform"
    capabilities = AdapterCapabilities(
        supports_images=False,
        supports_files=False,
        supports_voice=False,
        supports_mentions=False,
    )

    def __init__(self):
        self._self_id = 4242
        self.sent = []
        self.api_calls = []

    async def send_segments(self, target, segments):
        self.sent.append((target, segments))
        return {"ok": True, "index": len(self.sent)}

    async def call_api(self, action, params=None):
        self.api_calls.append((action, params or {}))
        return {"action": action}


class LongDemoAdapter(DemoAdapter):
    capabilities = AdapterCapabilities(max_message_length=5)


def _make_msg(text: str = "/ping", *, platform: str = "demo", channel_type: str = "group") -> PlatformMessage:
    return PlatformMessage(
        platform=platform,
        channel_id="room-1",
        channel_type=channel_type,
        message_id=1,
        author_id=10001,
        author_name="Alice",
        content=text,
        segments=[PlatformSegment.text(text)],
    )


# ── 1. 标准接口与能力降级 ────────────────────────────────────


def test_adapter_registry_register_send_and_unregister():
    registry = AdapterRegistry()
    adapter = DemoAdapter()
    registry.register(adapter)
    assert registry.get("demo") is adapter
    assert registry.platforms() == ["demo"]
    assert registry.capabilities("demo").supports_images is False

    with pytest.raises(ValueError):
        registry.register(DemoAdapter())
    replacement = DemoAdapter()
    registry.register(replacement, replace=True)
    assert registry.get("demo") is replacement

    result = asyncio.run(registry.send("demo", "room-1", "hello"))
    assert result["ok"] is True
    target, segments = replacement.sent[-1]
    assert isinstance(target, OutboundTarget)
    assert target.platform == "demo" and target.channel_id == "room-1"
    assert segments == [PlatformSegment.text("hello")]

    registry.unregister("demo")
    assert registry.get("demo") is None


@pytest.mark.asyncio
async def test_adapter_capabilities_degrade_unsupported_segments():
    adapter = DemoAdapter()
    result = await adapter.send(
        OutboundTarget("demo", "room-1"),
        [
            OneBotMessageSegment.image("https://example.com/a.png"),
            OneBotMessageSegment.text(" hi "),
            OneBotMessageSegment.at(123),
            OneBotMessageSegment.text("[CQ:at,qq=all]"),
        ],
    )
    assert result["ok"] is True
    _, segments = adapter.sent[-1]
    assert all(seg.type == "text" for seg in segments)
    texts = "".join(seg.text_content for seg in segments)
    assert "[图片: https://example.com/a.png]" in texts
    assert " hi " in texts
    assert "@123" in texts
    # CQ 文本仅作为普通文本，不会被适配层解析为消息段
    assert "[CQ:at,qq=all]" in texts

    long_adapter = LongDemoAdapter()
    await long_adapter.send(OutboundTarget("demo", "room-1"), "abcdefghij")
    _, truncated = long_adapter.sent[-1]
    assert len("".join(seg.text_content for seg in truncated)) <= 5


def test_conversion_helpers_roundtrip():
    from_onebot = normalize_outgoing_message(
        [OneBotMessageSegment.text("hi"), OneBotMessageSegment.image("https://x/y.png")]
    )
    assert [seg.type for seg in from_onebot] == ["text", "image"]
    assert from_onebot[1].url == "https://x/y.png"

    back = platform_segments_to_onebot(from_onebot)
    assert back[0].type == "text" and back[0].data["text"] == "hi"
    assert back[1].type == "image" and back[1].data["file"] == "https://x/y.png"


def test_context_from_platform_message_preserves_text_content():
    msg = _make_msg("hello")
    ctx = CommandContext.from_platform_message(msg, AdapterBot(DemoAdapter()))
    assert ctx.platform == "demo"
    assert ctx.message[0].type == "text"
    assert ctx.message[0].data["text"] == "hello"


# ── 2. 通配符插件注册与新平台免改动分发 ────────────────────


@pytest.mark.asyncio
async def test_wildcard_command_and_message_handler_run_on_new_platform():
    handler = MessageHandler(("/",))
    calls = []

    @handler.platform_command("*", "ping")
    async def handle_ping(event, args):
        calls.append(("cmd", event.platform, list(args)))
        await event.reply(f"pong {' '.join(args)}")

    @handler.platform_message("*", priority=1, block=False)
    async def observe(event):
        calls.append(("msg", event.platform, event.raw_message))

    adapter = DemoAdapter()
    msg = _make_msg("/ping hello")
    ctx = adapter.create_context(msg, sender_name="Alice")
    await handler.handle_platform(ctx)
    await adapter.send(OutboundTarget("demo", "room-1"), "manual")

    assert ("msg", "demo", "/ping hello") in calls
    assert ("cmd", "demo", ["hello"]) in calls
    # ctx.reply 通过 AdapterBot -> PlatformAdapter.send_segments 发送
    _, reply_segments = adapter.sent[0]
    assert "".join(seg.text_content for seg in reply_segments) == "pong hello"


@pytest.mark.asyncio
async def test_dispatch_incoming_standard_flow_reaches_plugin():
    """标准入站流程：PlatformMessage → 消息总线 → matcher 平台分发。"""
    from neobot.core.managers.command_manager import matcher

    handler = matcher.message_handler
    marker = "__adapter_demo_cmd__"

    async def handle_demo(event, args):
        await event.reply("demo-ok")

    handler.platform_command("*", marker)(handle_demo)
    try:
        adapter = DemoAdapter()
        await adapter.dispatch_incoming(_make_msg(f"/{marker}"))
        assert adapter.sent
        _, segments = adapter.sent[-1]
        assert "".join(seg.text_content for seg in segments) == "demo-ok"
    finally:
        handler.unregister_by_plugin_name(handle_demo.__module__)


@pytest.mark.asyncio
async def test_legacy_command_registration_falls_back_on_new_platform():
    handler = MessageHandler(("/",))
    invoked = []

    @handler.command("legacy")
    async def legacy(event, args):
        invoked.append(args)
        await event.reply("legacy-ok")

    adapter = DemoAdapter()
    ctx = adapter.create_context(_make_msg("/legacy 7"))
    await handler.handle_platform(ctx)
    assert invoked == [["7"]]
    _, segments = adapter.sent[-1]
    assert "".join(seg.text_content for seg in segments) == "legacy-ok"


def test_platform_command_view_merges_wildcard_and_prefers_specific():
    handler = MessageHandler(("/",))

    @handler.platform_command("*", "shared")
    async def wildcard(event, args):
        return None

    @handler.platform_command("qq", "shared")
    async def qq_specific(event, args):
        return None

    # 旧代码读取 platform_commands["qq"] 仍能看到通配符命令，且平台专属优先
    assert handler.platform_commands["qq"]["shared"]["func"] is qq_specific
    assert handler.platform_commands["discord"]["shared"]["func"] is wildcard
    assert "shared" in handler.platform_commands.get("demo", {})
    assert handler.platform_commands.get("unknown").get("shared")["func"] is wildcard


def test_repository_plugins_do_not_use_dual_platform_explicit_lists():
    plugin_root = ROOT / "src" / "neobot" / "plugins"
    offenders = []
    wildcard_files = 0
    for path in plugins_root_files(plugin_root):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if '["qq", "discord"]' in text or "['qq', 'discord']" in text:
            offenders.append(str(path.relative_to(plugin_root)))
        if 'platform_command("*"' in text or 'platform_message("*"' in text:
            wildcard_files += 1
    assert offenders == []
    assert wildcard_files >= 25


def plugins_root_files(root: Path):
    for path in root.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        yield path


# ── 3. 现有适配器接入标准接口 ────────────────────────────────


def test_existing_adapters_implement_standard_interface():
    from neobot.adapters.cli_adapter import CLIAdapter, MockBot
    from neobot.adapters.onebot_adapter import OneBotAdapter

    assert issubclass(CLIAdapter, PlatformAdapter)
    assert CLIAdapter.platform == "cli"
    cli_adapter = CLIAdapter(register=False)
    assert isinstance(cli_adapter.make_bot(), MockBot)

    fake_ws = object()
    onebot = OneBotAdapter(fake_ws, register=False)
    assert onebot.platform == "qq"
    assert issubclass(OneBotAdapter, PlatformAdapter)


def test_discord_adapter_implements_standard_interface():
    from neobot.adapters.discord_adapter import DiscordAdapter

    assert issubclass(DiscordAdapter, PlatformAdapter)
    assert DiscordAdapter.platform == "discord"
    assert DiscordAdapter.capabilities.supports_images is True
    assert hasattr(DiscordAdapter, "send_segments")
    assert hasattr(DiscordAdapter, "dispatch_incoming")


@pytest.mark.asyncio
async def test_onebot_adapter_sends_via_standard_interface():
    from neobot.adapters.onebot_adapter import OneBotAdapter

    class FakeWS:
        def __init__(self):
            self.calls = []
            self.bot = "real-bot"

        async def call_api(self, action, params=None):
            self.calls.append((action, params))
            return {"status": "ok"}

    ws = FakeWS()
    adapter = OneBotAdapter(ws, register=False)
    assert adapter.make_bot() == "real-bot"
    await adapter.send(
        OutboundTarget("qq", 12345, "group", reply_to="99", metadata={"no_mirror": True}),
        [PlatformSegment.text("hi"), PlatformSegment.image("https://x/a.png")],
    )
    action, params = ws.calls[-1]
    assert action == "send_group_msg"
    assert params["group_id"] == 12345
    assert params["_no_mirror"] is True
    types = [seg.type for seg in params["message"]]
    assert types[0] == "reply" and types[1] == "text" and types[2] == "image"

    await adapter.send(OutboundTarget("qq", 777, "private"), "dm")
    action, params = ws.calls[-1]
    assert action == "send_private_msg" and params["user_id"] == 777

    result = await adapter.call_api("get_login_info", {})
    assert result == {"status": "ok"}


@pytest.mark.asyncio
async def test_adapter_bot_fallback_and_call_api_error():
    adapter = DemoAdapter()
    bot = AdapterBot(adapter)
    assert bot.self_id == 4242
    await bot.send_group_msg("g1", "hello")
    await bot.send_private_msg("u1", "hi")
    assert adapter.sent[0][0].channel_type == "group"
    assert adapter.sent[1][0].channel_type == "private"
    await bot.call_api("demo_action", {"x": 1})
    assert adapter.api_calls[-1] == ("demo_action", {"x": 1})

    plain = object.__new__(DemoAdapter)
    with pytest.raises(AdapterCapabilityError):
        await PlatformAdapter.call_api(plain, "unsupported")


@pytest.mark.asyncio
async def test_adapter_bot_forward_fallback_flattens_nodes():
    adapter = DemoAdapter()
    bot = AdapterBot(adapter)
    node = bot.build_forward_node(1, "Alice", [OneBotMessageSegment.text("hello")])
    await bot.send_forwarded_messages(OutboundTarget("demo", "g1"), [node])
    _, segments = adapter.sent[-1]
    assert "".join(seg.text_content for seg in segments) == "hello"
