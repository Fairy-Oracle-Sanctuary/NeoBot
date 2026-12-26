"""示例外部插件：复制整个目录到外部插件目录（如 plugins/hello_world/）即可加载。"""
from neobot.plugin_api import (
    MessageEvent,
    define_plugin,
    on_shutdown,
    on_startup,
    platform_command,
    plugin_config,
)

plugin_manifest = define_plugin(
    name="hello_world",
    description="一个示例外部插件",
    usage="/hello - 打招呼",
    version="1.0.0",
    author="your-name",
)


@platform_command(["qq", "discord"], "hello")
async def handle_command(event: MessageEvent, args: list[str]):
    # 插件独立配置：plugins_config/<插件名>.toml 中的键会覆盖这里的默认值
    cfg = plugin_config.get("hello_world", defaults={"greeting": "你好！"})
    await event.reply(str(cfg.get("greeting", "你好！")))


@on_startup
async def start():
    """后台任务初始化位置。"""


@on_shutdown
async def stop():
    """关闭并取消后台任务位置。"""
