# 适配器架构（平台适配器接口标准化）

> 状态：阶段 1（转发收敛）/ 阶段 2（消息总线 + CommandContext）/ 阶段 3（Discord 不再伪造 OneBot 事件）/ 阶段 4（适配器接口标准化 + 通配符平台注册）已完成。

## 1. 目标架构

以**平台无关消息层**为中心，所有平台适配器只负责“平台协议 ↔ 统一消息模型”的转换：

```
                    ┌──────────────────────────────────────────┐
                    │ 标准适配器接口 core/messaging/adapter.py  │
                    │ PlatformAdapter / AdapterCapabilities     │
                    │ AdapterBot / OutboundTarget               │
                    │ AdapterRegistry (:data:`adapter_registry`)│
                    └──────────────┬───────────────────────────┘
        ┌──────────────┬───────────┼───────────┬──────────────────┐
        ▼              ▼           ▼           ▼                  ▼
   OneBotAdapter  DiscordAdapter  CLIAdapter  新平台适配器     MCC 服务转发层
   (QQ, ws/bot)   (discord.py)   (调试控制台)  (Telegram/微信…)  (mcc-service)
        └──────────────┴───────────┴───────────┴──────────────────┘
                                   ▼
              平台无关消息层 core/messaging
              PlatformMessage / MessageBus / CommandContext
                                   ▼
              插件层（@platform_command("*") / @platform_message("*")）
```

约定：

- **适配器只做“平台 ↔ 总线”转换**：实现 `send_segments` 发送平台消息，入站构造 `PlatformMessage` 后调用 `dispatch_incoming`；不包含跨平台转发、翻译、去重等业务逻辑。
- **跨平台转发只有一个决策点**：`CrossPlatformForwarder`（去重 + 防环 + 映射）。
- **插件面向通配符平台编写**：跨平台插件使用 `"*"` 注册，新增平台只需实现适配器，插件无需修改。
- **平台差异由适配器吸收**：消息段归一化、能力降级（如平台不支持图片时自动降级为文本链接）、OneBot 风格发送句柄都由适配器层统一处理。

## 2. 核心组件

### 2.1 PlatformMessage（`core/messaging/message.py`）

跨平台统一消息模型，是消息总线的载荷：

| 字段 | 说明 |
|---|---|
| `platform` | `"qq"` / `"discord"` / `"cli"` / 新平台名 |
| `channel_id` / `channel_type` | 频道 ID；`"group"` / `"private"` |
| `message_id` / `author_id` / `author_name` | 消息与作者 |
| `content` | 纯文本 |
| `segments` | 平台无关消息段（text/image/video/record 等） |
| `reply_to` / `metadata` / `raw` | 引用、扩展元数据、平台原始对象 |

### 2.2 标准适配器接口（`core/messaging/adapter.py`）

核心类型：

| 类型 | 说明 |
|---|---|
| `AdapterCapabilities` | 能力声明：`supports_images` / `supports_files` / `supports_voice` / `supports_forward` / `supports_mentions` / `max_message_length` / `channel_types` |
| `OutboundTarget` | 平台无关发送目标：`platform` / `channel_id` / `channel_type` / `reply_to` / `metadata` |
| `PlatformAdapter` | 适配器抽象基类：`platform` / `display_name` / `capabilities`、`start` / `stop` / `is_running`、`send_segments`（抽象）、`send`、`call_api`、`make_bot`、`create_context`、`dispatch_incoming` |
| `AdapterBot` | OneBot 风格发送句柄：`send_group_msg` / `send_private_msg` / `send` / `call_api` / `send_forwarded_messages`，内部统一调用 `adapter.send` |
| `AdapterRegistry` | 适配器注册表：`register` / `unregister` / `get` / `require` / `platforms` / `capabilities` / `send`；全局单例 `adapter_registry` |

发送流程：

```
插件 event.reply / bot.send_group_msg
  → AdapterBot（OneBot 兼容句柄）
  → PlatformAdapter.send(target, message)
      ├─ normalize_outgoing_message: str / OneBot MessageSegment / PlatformSegment / dict / list → 平台无关消息段
      ├─ adapt_segments_to_capabilities: 按能力降级不支持的类型
      └─ send_segments(target, segments): 平台原生发送（由适配器实现）
```

入站流程（所有适配器共用）：

```python
msg = PlatformMessage(platform="telegram", channel_id=..., channel_type="group", ...)
await self.dispatch_incoming(msg, sender_name="Alice")
# 内部：构造 CommandContext → message_bus.publish_incoming(msg) → matcher.handle_platform_event(ctx)
```

### 2.3 MessageBus（`core/messaging/bus.py`）

进程内发布/订阅：

- `message_bus.on_incoming(platform)`：订阅入站消息（转发器等业务逻辑挂这里）
- `message_bus.publish_incoming(msg)`：适配器收到消息后发布
- `message_bus.on_outgoing(key=...)` / `publish_outgoing(msg)`：出站发送通知（QQ 群发送与 Discord 发送成功后发布；`metadata["no_mirror"]` 表示不要再镜像）
- 订阅者异常/超时互相隔离，不影响消息发送与其它订阅者

### 2.4 CommandContext（`core/messaging/context.py`）

平台感知的指令上下文，**属性与 OneBot `MessageEvent` 兼容**（`message_type` / `group_id` / `user_id` / `raw_message` / `message` / `reply` / `sender` / `platform`），插件函数体无需按平台分支：

- `CommandContext.from_onebot_event(event, bot)`：QQ 事件派生（兼容桥）
- `CommandContext.from_platform_message(msg, bot)`：所有平台消息派生
- `ctx.reply(message)`：通过当前适配器的 `AdapterBot` 发送回复
- `ctx.get(key)` / `ctx.set(key, value)`：透传扩展元数据

### 2.5 插件平台注册：专属平台与通配符

```python
# 仅 QQ 可用（平台专属功能，如群管理、生日提醒）
@platform_command("qq", "登记生日")
async def birthday_register(event, args): ...

# 所有平台可用（含未来新增适配器）——跨平台插件统一使用 "*"
@platform_command("*", "echo")
async def echo(event, args):
    await event.reply(" ".join(args))

@platform_message("*", priority=5, block=False)
async def handle_links(event): ...
```

- `platforms` 支持 `"*"`、`["*"]`、`"all"`、`None`，均视为通配所有平台；
- 查找顺序：**平台专属 → 通配符 `"*"` → 旧全局 `""`**，平台专属可覆盖通配符；
- 旧式 `@command` / `matcher.command` 注册的指令在所有平台也会作为兜底可用（推荐新插件使用 `platform_command("*")`）；
- 为兼容旧代码，`handler.platform_commands["qq"]` 等只读视图会自动合并通配符注册的指令。

### 2.6 新增平台只需实现适配器

以 Telegram 为例（仅示意适配层，不依赖插件改动）：

```python
from neobot.adapters import (
    AdapterCapabilities,
    OutboundTarget,
    PlatformAdapter,
    adapter_registry,
)
from neobot.core.messaging.message import PlatformMessage, MessageSegment as PlatformSegment


class TelegramAdapter(PlatformAdapter):
    platform = "telegram"
    display_name = "Telegram"
    capabilities = AdapterCapabilities(
        supports_images=True,
        supports_files=True,
        supports_voice=True,
        supports_forward=False,
        supports_mentions=True,
    )

    def __init__(self, token: str):
        self.client = ...  # 平台 SDK 客户端
        self._self_id = 0

    async def start(self):
        await super().start()
        # 连接平台

    async def stop(self):
        # 断开平台连接
        await super().stop()

    async def send_segments(self, target: OutboundTarget, segments):
        """把平台无关消息段转换为 Telegram 消息并发送。"""
        ...

    async def on_telegram_message(self, raw_message):
        """平台入站消息 → PlatformMessage → 标准分发。"""
        msg = PlatformMessage(
            platform="telegram",
            channel_id=raw_message.chat_id,
            channel_type="private" if raw_message.is_private else "group",
            message_id=raw_message.message_id,
            author_id=raw_message.from_user.id,
            author_name=raw_message.from_user.full_name,
            content=raw_message.text or "",
            segments=[PlatformSegment.text(raw_message.text or "")],
            raw=raw_message,
        )
        await self.dispatch_incoming(msg, sender_name=raw_message.from_user.full_name)


# 在启动流程/适配器包中注册即可
adapter_registry.register(TelegramAdapter(token="..."))
```

适配器实现完成后，所有使用 `@platform_command("*")` / `@platform_message("*")` 的插件（echo、天气、点歌、B 站/抖音/推特解析、水鱼查分、osu! 等）自动可在新平台使用，无需修改插件代码。

意图通过 `adapter_registry.send("telegram", chat_id, message)` 主动向某平台发送消息时，也统一走标准适配器能力降级与发送链路。

### 2.7 CrossPlatformForwarder（`plugins/discord_cross/forwarder.py`）

跨平台转发的唯一决策点：

- 映射：`CROSS_PLATFORM_MAP`（QQ 群 ↔ Discord 频道）
- 去重：TTL 30s，`(平台, 频道, 内容哈希)` 命中则跳过
- 防环：Discord→QQ 发送带 `_no_mirror=True`；Discord 适配器忽略自身 bot 消息；发送层只上报、不转发
- 订阅消息总线 `on_incoming` / `on_outgoing`，用户消息与机器人消息都由总线驱动

## 3. 当前已接入的标准适配器

| 适配器 | 位置 | 说明 |
|---|---|---|
| `OneBotAdapter` | `adapters/onebot_adapter.py` | QQ（OneBot v11）适配器，封装现有 `WS` / `Bot`，`send_segments` 走 `call_api`；支持 reply / `_no_mirror` |
| `DiscordAdapter` | `adapters/discord_adapter.py` | 继承 `PlatformAdapter` + `discord.Client`，入站走 `dispatch_incoming`，出站 `send_segments` 复用 `DiscordToOneBotConverter`（CQ 安全转换、附件/语音、出站通知） |
| `CLIAdapter` | `adapters/cli_adapter.py` | `platform="cli"`，终端调试平台适配器；`CLIDebugger` 通过标准入站/出站流程调试插件 |
| `TelegramAdapter` | `adapters/telegram_adapter.py` | `platform="telegram"`，基于 `httpx` 与 Telegram Bot API 长轮询（`getUpdates`）接入；支持私聊/群组、媒体/文本分段发送与 `@bot_username` 指令规范化；超长文本自动分片、异常 Token 脱敏、本地文件上传白名单/大小限制、`start_background()` 后台启动与 `getMe` 失败重试 |
| MCC 转发层 | `adapters/mcc_adapter/` | 服务连接/转发集成，不属于聊天消息平台，不注册为 `PlatformAdapter` |

## 4. 迁移状态

### 已完成

| 阶段 | 内容 | 位置 |
|---|---|---|
| 1 | 三处镜像收敛为转发器 + 统一去重防环 + 发送层去副作用 | `forwarder.py`、`ws.py`、`router.py` |
| 2 | 平台无关消息层（PlatformMessage / MessageBus / CommandContext） | `core/messaging/` |
| 2 | matcher 平台感知分发 + QQ 平台指令桥 | `command_manager.py`、`event_handler.py` |
| 3 | Discord 停止伪造 OneBot 事件，入站走消息总线 + CommandContext | `discord_adapter.py` |
| 3 | 插件迁移到平台感知注册 | `src/neobot/plugins/` |
| 4 | 标准适配器接口 `PlatformAdapter` / `AdapterCapabilities` / `AdapterBot` / `AdapterRegistry` | `core/messaging/adapter.py`、`registry.py`、`conversion.py` |
| 4 | OneBot / Discord / CLI 适配器接入标准接口并注册到 `adapter_registry` | `adapters/*.py`、`main.py` |
| 4 | 通配符平台注册：跨平台插件由 `["qq","discord"]` 迁移为 `"*"`（31 个插件文件） | `event_handler.py`、`src/neobot/plugins/` |
| 4 | 新增平台免改插件：标准入站分发 + 能力降级 + 旧 `platform_commands["qq"]` 兼容视图 | `tests/test_adapter_standardization.py` |

### 待办 / 后续

- 按需实现新的平台适配器（Telegram / 微信等）并注册到 `adapter_registry`
- QQ→DC 的发送仍走 Redis（`neobot_discord_send`）；可进一步收敛为总线出站
- `MessageHandler` 保留旧注册 API（`commands` / `message_handlers`）作为兼容，新插件一律使用 `platform_command("*")` / `platform_message("*")`
- 插件若调用 QQ 专属 API（`event.bot.call_api` 的 OneBot 扩展、`get_group_list` 等），仍属于平台能力依赖；通用插件应只用 `event.reply` / `event.bot.send*` / `message_bus`

## 5. 插件迁移指南

**新插件（全平台可用，推荐）**：

```python
from neobot.plugin_api import MessageEvent, platform_command

@platform_command("*", "示例")
async def example(event: MessageEvent, args: list[str]):
    await event.reply(f"来自 {getattr(event, 'platform', 'unknown')} 平台的指令")
```

**仅限某个平台**：

```python
@platform_command("qq", "群管")
async def qq_only(event, args): ...
```

**旧插件迁移**：

1. 将 `@platform_command(["qq", "discord"], ...)` 改为 `@platform_command("*", ...)`，即可自动支持所有当前与未来平台；
2. 仅依赖 `event.reply` / `event.bot.send_group_msg` / `event.bot.send_private_msg` / `event.bot.send`，不要直接调用 OneBot 专属 API；
3. 发送函数不得自行跨平台转发，应调用 `forwarder.notify_*` 或发布消息总线；
4. 需要按平台差异定制时，可通过 `getattr(event, "platform", "qq")` 判断，而不是拆成多个注册。

## 6. 标准适配器契约清单

- 声明唯一的 `platform` 名称（不与已有平台重复）与 `display_name`、`capabilities`；
- 实现 `send_segments(target, segments)`；平台不支持的消息类型由基类按能力降级；
- 入站必须调用 `dispatch_incoming(msg, sender_name=...)`，不要绕过消息总线/平台分发；
- 可选实现 `call_api` 提供一次性 OneBot 风格兼容 API，不支持时基类抛 `AdapterCapabilityError`；
- 生命周期 `start()` / `stop()` 可被外部管理；适配器需在启动时注册到 `adapter_registry`；
- 不能依赖特定插件；平台差异必须在适配器内吸收，保证插件函数体跨平台一致。
